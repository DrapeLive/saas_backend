from datetime import timedelta
from unittest.mock import patch

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from django.utils.timezone import localdate
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from apps.accounts.models import RoleType, User
from apps.companies.models import Company
from apps.customers.models import CustomerProfile
from apps.subscriptions.models import Plan, SubscriptionEvent, SubscriptionPayment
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
        response = self.admin.get("/api/my-subscription/")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.data["code"], "SUBSCRIPTION_REQUIRED")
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

    def assign_first_plan(self, tier, billing_cycle=None):
        plan = Plan.objects.get(tier=tier)
        payload = {"company_id": str(self.company.pk), "plan_id": str(plan.pk)}
        if billing_cycle:
            payload["billing_cycle"] = billing_cycle
        response = self.super_client.post("/api/subscriptions/", payload, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.company.refresh_from_db()
        return self.company.subscription

    def test_paid_assignment_starts_the_selected_period(self):
        sub = self.assign_first_plan("starter", "yearly")
        self.assertEqual(sub.lifecycle_status, "active")
        self.assertEqual(sub.current_period_start, localdate())
        self.assertEqual(sub.current_period_end, localdate() + timedelta(days=365))
        self.assertEqual(sub.price_paid, 0)
        self.assertEqual(self.company.status, "active")
        self.assertEqual(self.company.settings.current_plan_tier, "starter")
        self.assertFalse(SubscriptionPayment.objects.filter(subscription=sub).exists())

    def test_free_to_starter_is_immediate_and_payment_renews_once(self):
        sub = self.assign_first_plan("free")
        self.assertEqual(sub.billing_cycle, "monthly")
        self.assertIsNone(sub.current_period_end)
        starter = Plan.objects.get(tier="starter")
        url = f"/api/subscriptions/{sub.pk}/upgrade/"
        payload = {"plan_id": str(starter.pk), "billing_cycle": "monthly"}
        self.assertEqual(self.admin.post(url, payload, format="json").status_code, 403)
        response = self.super_client.post(url, payload, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["lifecycle_status"], "active")
        self.assertEqual(response.data["plan"]["tier"], "starter")
        first_end = localdate() + timedelta(days=30)
        sub.refresh_from_db()
        self.assertEqual(sub.current_period_end, first_end)
        self.assertEqual(sub.price_paid, 0)
        with patch("apps.subscriptions.services.timezone.localdate", return_value=localdate() + timedelta(days=1)):
            self.assertEqual(self.super_client.post(url, payload, format="json").status_code, 200)
        sub.refresh_from_db()
        self.assertEqual(sub.current_period_end, first_end)
        self.assertEqual(sub.events.filter(event_type=SubscriptionEvent.EventType.UPGRADED).count(), 1)

        payment = self.payment(sub, key="starter-renewal")
        confirm = f"/api/subscription-payments/{payment}/confirm/"
        self.assertEqual(self.super_client.post(confirm).status_code, 200)
        self.assertEqual(self.super_client.post(confirm).status_code, 200)
        sub.refresh_from_db()
        self.assertEqual(sub.current_period_end, first_end + timedelta(days=30))

    def test_cancelled_or_expired_paid_subscription_requires_renewal(self):
        for previous in ("cancelled", "expired"):
            with self.subTest(previous=previous):
                sub = self.company.subscription or self.assign_first_plan("starter")
                sub.status = previous
                sub.save(update_fields=["status"])
                response = self.super_client.post(f"/api/subscriptions/{sub.pk}/reactivate/")
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.data["code"], "RENEWAL_REQUIRED")
                sub.refresh_from_db()
                self.assertEqual(sub.status, previous)

                payment_id = self.payment(sub, key=f"renew-{previous}")
                confirm = f"/api/subscription-payments/{payment_id}/confirm/"
                self.assertEqual(self.super_client.post(confirm).status_code, 200)
                sub.refresh_from_db()
                self.assertEqual(sub.lifecycle_status, "active")

    def test_reactivates_by_explicit_plan_assignment(self):
        sub = self.assign_first_plan("starter")
        self.assertEqual(self.super_client.post(f"/api/subscriptions/{sub.pk}/cancel/", {"at_period_end": False}).status_code, 200)
        response = self.super_client.post(f"/api/subscriptions/{sub.pk}/upgrade/", {
            "plan_id": str(sub.plan_id), "billing_cycle": "monthly",
        })
        self.assertEqual(response.status_code, 200, response.data)
        sub.refresh_from_db()
        self.assertEqual(sub.lifecycle_status, "active")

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


class ImmediateAssignmentMigrationTests(TransactionTestCase):
    def test_moves_legacy_subscriptions_to_supported_states(self):
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        old = [("subscriptions", "0005_backfill_company_subscriptions")]
        executor.migrate(old)
        apps = executor.loader.project_state(old).apps
        plan_model = apps.get_model("subscriptions", "Plan")
        subscription_model = apps.get_model("subscriptions", "Subscription")
        event_model = apps.get_model("subscriptions", "SubscriptionEvent")
        payment_model = apps.get_model("subscriptions", "SubscriptionPayment")
        company_model = apps.get_model("companies", "Company")
        free = plan_model.objects.get(tier="free")
        starter = plan_model.objects.get(tier="starter")

        def company(slug, company_status, **subscription_fields):
            sub = subscription_model.objects.create(**subscription_fields)
            return company_model.objects.create(
                name=slug, slug=slug, status=company_status,
                contact_email=f"{slug}@example.com", subscription=sub,
            )

        queued = company("queued", "active", plan=free, billing_cycle="monthly",
                         status="active", pending_plan=starter, pending_billing_cycle="yearly",
                         pending_discount_pct=10)
        payment_pk = payment_model.objects.create(
            subscription=queued.subscription, payment_method="manual",
            amount=17991, idempotency_key="payment-to-preserve",
        ).pk
        first = company("first", "expired", plan=starter, billing_cycle="monthly",
                        status="pending_payment")
        reactivation = company("unpaid", "expired", plan=starter, billing_cycle="monthly",
                               status="pending_payment", current_period_end=localdate())
        event_model.objects.create(subscription=reactivation.subscription, event_type="cancelled")
        event_model.objects.create(subscription=reactivation.subscription, event_type="reactivated")
        suspended = company("suspended", "suspended", plan=free, billing_cycle="monthly",
                            status="suspended", suspended_from_status="pending_payment",
                            pending_plan=starter, pending_billing_cycle="monthly")

        MigrationExecutor(connection).migrate(latest)

        queued = Company.objects.get(pk=queued.pk)
        self.assertEqual(queued.subscription.plan.tier, "starter")
        self.assertEqual(queued.subscription.discount_pct, 10)
        self.assertEqual(queued.subscription.current_period_end, localdate() + timedelta(days=365))
        self.assertEqual(queued.settings.current_plan_tier, "starter")
        self.assertEqual(SubscriptionPayment.objects.get(pk=payment_pk).status, "pending")
        first = Company.objects.get(pk=first.pk)
        self.assertEqual(first.status, "active")
        self.assertEqual(first.subscription.current_period_end, localdate() + timedelta(days=30))
        reactivation = Company.objects.get(pk=reactivation.pk)
        self.assertEqual(reactivation.subscription.status, "cancelled")
        suspended = Company.objects.get(pk=suspended.pk)
        self.assertEqual(suspended.subscription.status, "suspended")
        self.assertEqual(suspended.subscription.suspended_from_status, "expired")
        self.assertEqual(suspended.subscription.plan.tier, "free")
