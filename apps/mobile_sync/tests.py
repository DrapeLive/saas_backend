from datetime import timedelta
from io import BytesIO
from unittest.mock import patch
from urllib.parse import urlsplit

from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from django.utils import timezone
from PIL import Image
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from apps.accounts.models import RoleType, SubAdminPermission, SubAdminProfile, User
from apps.agents.models import AgentCompanyMembership, AgentProfile
from apps.companies.models import Company
from apps.customers.models import CustomerProfile
from apps.orders.models import Order
from apps.products.models import Category, ColorVariant, Product

from .journal import prune, publish
from .models import SyncChange, SyncHead
from .tasks import create_thumbnail

BOOTSTRAP = "/api/mobile-sync/bootstrap/"
CHANGES = "/api/mobile-sync/changes/"


@override_settings(MOBILE_SYNC_ENABLED=True)
class MobileSyncTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.company = Company.objects.create(
            name="Sync", slug="sync", contact_email="a@example.com", status="active"
        )
        cls.other = Company.objects.create(
            name="Other", slug="other", contact_email="b@example.com", status="active"
        )
        cls.admin = User.objects.create(
            email="admin@example.com", company=cls.company, role=RoleType.ADMIN
        )
        cls.user = User.objects.create(email="agent@example.com", role=RoleType.AGENT)
        cls.agent = AgentProfile.objects.create(user=cls.user)
        cls.membership = AgentCompanyMembership.objects.create(
            company=cls.company, agent=cls.agent, status="active"
        )
        cls.category = Category.objects.create(company=cls.company, name="Catalog")
        cls.product = Product.objects.create(
            company=cls.company, name="Product", category=cls.category
        )
        cls.customer = CustomerProfile.objects.create(
            company=cls.company, legal_name="Customer", assigned_agent=cls.agent
        )
        cls.order = Order.objects.create(
            company=cls.company,
            agent=cls.agent,
            customer=cls.customer,
            order_number="001",
        )

    def client_for(self, user, company=None):
        token = AccessToken.for_user(user)
        if company:
            token["company_id"] = str(company.pk)
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        return client

    def bootstrap(self, client):
        records = []
        cursor = None
        for _ in range(20):
            response = client.get(BOOTSTRAP, {"cursor": cursor} if cursor else {})
            self.assertEqual(response.status_code, 200, response.data)
            records.extend(response.data["records"])
            cursor = response.data.get("next_cursor")
            if cursor is None:
                return records, response.data["cursor"]
        self.fail("Bootstrap did not finish")

    def dirty(self, resource, pk, visibility=None):
        return SyncChange.objects.create(
            company_id=self.company.pk,
            resource=resource,
            object_id=pk,
            visibility=visibility,
        )

    @patch("apps.mobile_sync.views.PAGE_SIZE", 2)
    def test_agent_snapshot_paginates_and_scopes_orders_and_company(self):
        Order.objects.create(
            company=self.company, customer=self.customer, order_number="002"
        )
        Order.objects.create(
            company=self.company,
            agent=self.agent,
            customer=self.customer,
            order_number="003",
            status="delivered",
            delivered_at=timezone.now() - timedelta(days=91),
        )
        Order.objects.create(
            company=self.company,
            agent=self.agent,
            customer=self.customer,
            order_number="004",
            status="draft",
        )
        CustomerProfile.objects.create(company=self.other, legal_name="Other customer")
        records, cursor = self.bootstrap(self.client_for(self.user, self.company))
        self.assertCountEqual(
            [r["resource"] for r in records],
            ["categories", "products", "customers", "orders"],
        )
        self.assertEqual(
            next(r for r in records if r["resource"] == "orders")["id"],
            str(self.order.pk),
        )
        response = self.client_for(self.user, self.company).get(
            CHANGES, {"cursor": cursor}
        )
        self.assertEqual(response.data["records"], [])
        self.assertFalse(response.data["has_more"])
        self.assertIn("offline_read_until", response.data)

    def test_staff_changes_are_upserts_or_tombstones_and_retryable(self):
        client = self.client_for(self.admin)
        _, cursor = self.bootstrap(client)
        Product.objects.filter(pk=self.product.pk).update(name="Updated")
        self.dirty("products", self.product.pk, self.category.pk)
        pk = self.customer.pk
        CustomerProfile.objects.filter(pk=pk).update(legal_name="Renamed")
        self.dirty("customers", pk, self.agent.pk)
        order_id = self.order.pk
        self.dirty("orders", order_id, self.agent.pk)
        self.order.delete()
        for _ in range(2):
            response = client.get(CHANGES, {"cursor": cursor})
            self.assertEqual(response.status_code, 200, response.data)
            records = {r["resource"]: r["data"] for r in response.data["records"]}
            self.assertEqual(records["products"]["name"], "Updated")
            self.assertEqual(records["customers"]["legal_name"], "Renamed")
            self.assertEqual(
                response.data["removed"], [{"resource": "orders", "id": str(order_id)}]
            )
            self.assertFalse(response.data["has_more"])

    def test_subadmin_replication_uses_public_user_id(self):
        staff = User.objects.create(
            email="staff@example.com", role=RoleType.SUB_ADMIN, company=self.company
        )
        profile, _ = SubAdminProfile.objects.get_or_create(user=staff)
        self.assertNotEqual(profile.pk, staff.pk)
        client = self.client_for(self.admin)
        records, cursor = self.bootstrap(client)
        self.assertEqual(
            [r["id"] for r in records if r["resource"] == "subadmins"], [str(staff.pk)]
        )
        self.dirty("subadmins", staff.pk)
        response = client.get(CHANGES, {"cursor": cursor})
        self.assertEqual([r["id"] for r in response.data["records"]], [str(staff.pk)])

    def test_agent_membership_revocation_and_cursor_replay(self):
        client = self.client_for(self.user, self.company)
        _, cursor = self.bootstrap(client)
        wrong_user = self.client_for(self.admin).get(CHANGES, {"cursor": cursor})
        self.assertTrue(wrong_user.data["reset_required"])
        self.membership.status = "suspended"
        self.membership.save(update_fields=["status"])
        response = client.get(CHANGES, {"cursor": cursor})
        self.assertIn(response.status_code, (401, 403))

    def test_cursor_below_retention_floor_requires_snapshot(self):
        client = self.client_for(self.admin)
        _, cursor = self.bootstrap(client)
        row = self.dirty("products", self.product.pk, self.category.pk)
        SyncChange.objects.filter(pk=row.pk).update(
            created_at=timezone.now() - timedelta(days=31)
        )
        publish(self.company.pk)
        prune(self.company.pk)
        self.assertEqual(SyncHead.objects.get(company=self.company).retained_after, 1)
        response = client.get(CHANGES, {"cursor": cursor})
        self.assertTrue(response.data["reset_required"])

    def test_reassigning_customer_removes_it_from_restricted_subadmin(self):
        staff = User.objects.create(
            email="restricted@example.com",
            role=RoleType.SUB_ADMIN,
            company=self.company,
        )
        profile, _ = SubAdminProfile.objects.get_or_create(user=staff)
        SubAdminPermission.objects.create(
            sub_admin=profile, module="customers", can_view=True
        )
        profile.restricted_agents.add(self.agent)
        client = self.client_for(staff)
        records, cursor = self.bootstrap(client)
        self.assertEqual([r["id"] for r in records], [str(self.customer.pk)])

        self.dirty("customers", self.customer.pk, self.agent.pk)
        CustomerProfile.objects.filter(pk=self.customer.pk).update(assigned_agent=None)
        self.dirty("customers", self.customer.pk)
        response = client.get(CHANGES, {"cursor": cursor})
        self.assertEqual(
            response.data["removed"],
            [{"resource": "customers", "id": str(self.customer.pk)}],
        )
        self.assertEqual(
            client.get(f"/api/customers/{self.customer.pk}/").status_code, 404
        )

        profile.restricted_agents.clear()
        response = client.get(CHANGES, {"cursor": response.data["cursor"]})
        self.assertTrue(response.data["reset_required"])

    def test_media_requires_current_tenant_access_and_creates_a_thumbnail(self):
        image = BytesIO()
        Image.new("RGB", (600, 400), "blue").save(image, format="PNG")
        variant = ColorVariant.objects.create(product=self.product, color_name="Blue")
        variant.image.save("mobile-sync-test.png", ContentFile(image.getvalue()))
        client = self.client_for(self.admin)
        records, _ = self.bootstrap(client)
        product = next(
            record["data"] for record in records if record["resource"] == "products"
        )
        path = urlsplit(product["color_variants"][0]["image"]).path

        other_admin = User.objects.create(
            email="other@example.com", company=self.other, role=RoleType.ADMIN
        )
        self.assertEqual(self.client_for(other_admin).get(path).status_code, 404)
        with patch(
            "apps.mobile_sync.tasks.request_thumbnail", return_value=True
        ) as enqueue:
            self.assertEqual(client.get(path, {"size": "thumb"}).status_code, 202)
        enqueue.assert_called_once_with(variant.image.name)

        create_thumbnail(variant.image.name)
        response = client.get(path, {"size": "thumb"})
        self.assertEqual(response.status_code, 200)
        with Image.open(BytesIO(b"".join(response.streaming_content))) as thumbnail:
            self.assertEqual(thumbnail.size, (320, 213))
