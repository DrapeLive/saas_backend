from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils.timezone import localdate
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from apps.accounts.models import RoleType, User
from apps.companies.models import Company
from apps.customers.models import CustomerProfile
from apps.subscriptions.models import Plan, SubscriptionEvent
from apps.subscriptions.tasks import transition_expired_subscriptions


class SubscriptionWorkflowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.company = Company.objects.create(
            name="Trial Company",
            slug="trial-company",
            contact_email="office@example.com",
            status="pending",
        )
        cls.owner = User.objects.create_user(
            email="office@example.com",
            password="pass",
            role=RoleType.ADMIN,
            company=cls.company,
        )
        cls.superadmin = User.objects.create_user(
            email="super@example.com",
            password="pass",
            role=RoleType.SUPER_ADMIN,
        )

    def setUp(self):
        self.admin = self.authenticated(self.owner)
        self.super_client = self.authenticated(self.superadmin)

    @staticmethod
    def authenticated(user):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(user)}")
        return client

    def approve(self):
        response = self.super_client.post(
            f"/api/super-admin/companies/{self.company.pk}/status",
            {"status": "trial"},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.company.refresh_from_db()
        return self.company.subscription

    def payment(self, sub, *, amount="1999.00", key="trial-activation"):
        response = self.super_client.post(
            "/api/subscription-payments/",
            {
                "subscription": str(sub.pk),
                "amount": amount,
                "currency": "INR",
                "payment_method": "bank_transfer",
                "provider": "manual",
                "idempotency_key": key,
            },
            format="json",
        )
        self.assertIn(response.status_code, (200, 201), response.data)
        return response.data["id"]

    def confirmed_subscription(self):
        sub = self.approve()
        payment = self.payment(sub)
        response = self.super_client.post(
            f"/api/subscription-payments/{payment}/confirm/"
        )
        self.assertEqual(response.status_code, 200, response.data)
        sub.refresh_from_db()
        return sub

    def test_pending_company_approval_and_trial_conversion(self):
        self.assertEqual(
            self.admin.get("/api/my-subscription/").data["lifecycle_status"], "pending"
        )
        sub = self.approve()
        self.assertEqual(self.approve().pk, sub.pk)
        self.assertEqual(sub.lifecycle_status, "trialing")
        payment_id = self.payment(sub)
        self.assertEqual(self.payment(sub), payment_id)
        url = f"/api/subscription-payments/{payment_id}/confirm/"
        self.assertEqual(self.super_client.post(url).status_code, 200)
        sub.refresh_from_db()
        self.assertEqual(sub.lifecycle_status, "active")
        first_end = sub.current_period_end
        self.assertEqual(self.super_client.post(url).status_code, 200)
        sub.refresh_from_db()
        self.assertEqual(sub.current_period_end, first_end)
        self.assertEqual(
            sub.events.filter(event_type=SubscriptionEvent.EventType.RENEWED).count(), 1
        )

    def test_grace_and_expiry_without_worker_delay(self):
        sub = self.confirmed_subscription()
        sub.current_period_end = localdate()
        sub.save(update_fields=["current_period_end"])
        detail = self.admin.get("/api/my-subscription/")
        self.assertEqual(detail.data["lifecycle_status"], "past_due")
        self.assertTrue(detail.data["is_usable"])
        self.assertEqual(transition_expired_subscriptions(), 1)
        sub.refresh_from_db()
        self.assertEqual(sub.grace_period_end, localdate() + timedelta(days=7))
        with patch(
            "apps.subscriptions.services.timezone.localdate",
            return_value=sub.grace_period_end,
        ):
            response = self.admin.post(
                "/api/customers/", {"trade_name": "Denied"}, format="json"
            )
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.data["code"], "SUBSCRIPTION_INACTIVE")
            self.assertEqual(self.admin.get("/api/customers/").status_code, 200)

    def test_schedule_cancel_undo_and_due_date(self):
        sub = self.confirmed_subscription()
        cancel = f"/api/subscriptions/{sub.pk}/cancel/"
        reactivate = f"/api/subscriptions/{sub.pk}/reactivate/"
        self.assertEqual(
            self.super_client.post(cancel, {"at_period_end": True}).status_code, 200
        )
        self.assertEqual(self.super_client.post(reactivate).status_code, 200)
        self.assertFalse(
            self.admin.get("/api/my-subscription/").data["cancel_at_period_end"]
        )
        self.assertEqual(
            self.super_client.post(cancel, {"at_period_end": True}).status_code, 200
        )
        sub.current_period_end = localdate()
        sub.save(update_fields=["current_period_end"])
        self.assertEqual(transition_expired_subscriptions(), 1)
        self.assertEqual(
            self.admin.get("/api/my-subscription/").data["lifecycle_status"], "canceled"
        )

    def test_plan_change_requires_payment_and_respects_roles(self):
        sub = self.confirmed_subscription()
        pro = Plan.objects.get(tier="professional")
        url = f"/api/subscriptions/{sub.pk}/upgrade/"
        payload = {"plan_id": str(pro.pk), "billing_cycle": "monthly"}
        self.assertEqual(self.admin.post(url, payload, format="json").status_code, 403)
        response = self.super_client.post(url, payload, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["plan"]["tier"], "starter")
        self.assertEqual(response.data["pending_plan"]["tier"], "professional")
        payment = self.payment(sub, amount="4999.00", key="upgrade-payment")
        self.assertEqual(
            self.super_client.post(
                f"/api/subscription-payments/{payment}/confirm/"
            ).status_code,
            200,
        )
        sub.refresh_from_db()
        self.assertEqual(sub.plan_id, pro.pk)

    def test_customer_quota_and_usage(self):
        sub = self.approve()
        sub.plan.max_customers = 1
        sub.plan.save(update_fields=["max_customers"])
        CustomerProfile.objects.create(
            company=self.company, trade_name="Existing", phone="1112223333"
        )
        response = self.admin.post(
            "/api/customers/",
            {
                "trade_name": "Second Customer",
                "phone": "9999999999",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 403, response.data)
        self.assertEqual(response.data["code"], "PLAN_LIMIT_REACHED")
        usage = self.admin.get("/api/my-subscription/").data["live_usage"]
        self.assertIn({"metric": "customers", "used": 1, "limit": 1}, usage)

    def test_super_admin_dashboard_company_actions_and_impersonation(self):
        self.assertEqual(self.admin.get("/api/super-admin/dashboard").status_code, 403)
        self.assertEqual(
            self.super_client.get("/api/super-admin/dashboard").status_code, 200
        )
        company_url = f"/api/super-admin/companies/{self.company.pk}"
        self.assertEqual(
            self.super_client.get("/api/super-admin/companies").status_code, 200
        )
        self.assertEqual(self.super_client.get(company_url).status_code, 200)
        self.approve()
        response = self.super_client.patch(
            company_url, {"tagline": "Updated"}, format="json"
        )
        self.assertEqual(response.status_code, 200, response.data)
        response = self.super_client.post(
            f"{company_url}/extend-trial", {"days": 2}, format="json"
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            self.super_client.post(f"{company_url}/suspend").status_code, 200
        )
        self.assertEqual(self.super_client.get(company_url).data["status"], "suspended")
        self.assertEqual(
            self.super_client.post(f"{company_url}/activate").status_code, 200
        )
        self.assertEqual(self.super_client.get(company_url).data["status"], "trial")
        response = self.super_client.post(f"{company_url}/impersonate")
        self.assertEqual(response.status_code, 200, response.data)
        token = AccessToken(response.data["access"])
        self.assertEqual(token["exp"] - token["iat"], response.data["expires_in"])
        self.assertEqual(token["role"], "admin")
        impersonated = APIClient()
        impersonated.credentials(HTTP_AUTHORIZATION=f"Bearer {response.data['access']}")
        self.assertEqual(
            impersonated.get("/api/auth/me").data["email"], self.owner.email
        )
        self.assertEqual(
            impersonated.get("/api/super-admin/dashboard").status_code, 403
        )

    def test_plan_feature_fields_round_trip(self):
        plan = Plan.objects.get(tier="starter")
        path = f"/api/plans/{plan.pk}/"
        self.assertEqual(self.admin.get(path).status_code, 403)
        response = self.super_client.patch(
            path, {"analytics_advanced": True}, format="json"
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIs(response.data["analytics_advanced"], True)
        sub = self.approve()
        self.assertIs(Plan.objects.get(pk=sub.plan_id).analytics_advanced, True)
        self.assertEqual(
            self.super_client.post(f"{path}toggle-active/").status_code, 400
        )
