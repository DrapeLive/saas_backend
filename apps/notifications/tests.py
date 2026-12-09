from unittest.mock import patch

from django.test import TestCase

from apps.accounts.models import RoleType, User
from apps.companies.models import Company
from apps.notifications.models import FCMDevice
from apps.notifications.tasks import send_order_push


class OrderPushTests(TestCase):
    def test_selects_only_active_devices_of_order_company(self):
        company = Company.objects.create(
            name="First", slug="first", contact_email="a@example.com"
        )
        other = Company.objects.create(
            name="Second", slug="second", contact_email="b@example.com"
        )
        fixtures = [
            ("admin", company, RoleType.ADMIN, True),
            ("second-device", company, RoleType.ADMIN, True),
            ("inactive-device", company, RoleType.ADMIN, False),
            ("subadmin", company, RoleType.SUB_ADMIN, True),
            ("other-company", other, RoleType.ADMIN, True),
            ("super", None, RoleType.SUPER_ADMIN, True),
        ]
        main_admin = None
        for token, tenant, role, active in fixtures:
            user = (
                main_admin
                if token in ("second-device", "inactive-device")
                else User.objects.create(
                    email=f"{token}@example.com",
                    company=tenant,
                    role=role,
                )
            )
            if token == "admin":
                main_admin = user
            FCMDevice.objects.create(
                user=user, device_id=token, fcm_token=token, is_active=active
            )
        with patch("apps.notifications.tasks.deliver_push", return_value=[]) as deliver:
            send_order_push(str(company.pk), "order-id", "ORD-12")
        args = deliver.call_args.args
        self.assertCountEqual(args[0], ["admin", "second-device", "subadmin"])
        self.assertEqual(args[3]["company_id"], str(company.pk))
        self.assertEqual(args[3]["order_id"], "order-id")
