from datetime import timedelta
from decimal import Decimal
from typing import ClassVar

from django.db import migrations, models
from django.db.models import Q
from django.utils import timezone

PLAN_TIERS = ("free", "starter", "professional", "enterprise")
PLAN_SETTINGS = {
    "current_plan_tier": "tier",
    "current_plan_name": "name",
    "plan_max_agents": "max_agents",
    "plan_max_customers": "max_customers",
    "plan_max_products": "max_products",
    "plan_max_orders_per_month": "max_orders_per_month",
    "plan_storage_gb": "storage_gb",
    "analytics_advanced": "analytics_advanced",
    "offline_mode_enabled": "offline_mode_enabled",
    "api_access_enabled": "api_access_enabled",
    "custom_domain_enabled": "custom_domain_enabled",
    "dedicated_support": "dedicated_support",
}


def activate_assignments(apps, schema_editor):
    db = schema_editor.connection.alias
    subscriptions = apps.get_model("subscriptions", "Subscription").objects.using(db)
    events = apps.get_model("subscriptions", "SubscriptionEvent").objects.using(db)
    companies = apps.get_model("companies", "Company").objects.using(db)
    settings = apps.get_model("companies", "CompanySettings").objects.using(db)
    today = timezone.localdate()
    affected = subscriptions.filter(
        Q(status="pending_payment") | Q(pending_plan__isnull=False)
    ).select_related("plan", "pending_plan")

    for sub in affected.iterator():
        history = events.filter(subscription_id=sub.pk)
        company = companies.filter(subscription_id=sub.pk, is_deleted=False).first()
        pending_plan = sub.pending_plan
        eligible = (
            company is not None
            and company.status != "suspended"
            and sub.status not in ("cancelled", "suspended")
            and not sub.cancel_at_period_end
        )
        if sub.status == "pending_payment":
            last_reactivation = history.filter(event_type="reactivated").first()
            if (
                last_reactivation
                and not history.filter(
                    event_type="plan_pending",
                    created_at__gt=last_reactivation.created_at,
                ).exists()
            ):
                eligible = False
        if pending_plan and pending_plan.is_active and eligible:
            plan = pending_plan
            cycle = sub.pending_billing_cycle or sub.billing_cycle
            discount = sub.pending_discount_pct
        elif (
            sub.status == "pending_payment"
            and sub.current_period_end is None
            and sub.plan.is_active
            and eligible
        ):
            plan, cycle, discount = sub.plan, sub.billing_cycle, sub.discount_pct
        else:
            if sub.status == "pending_payment":
                terminal_event = (
                    history.filter(event_type__in=("cancelled", "expired"))
                    .values_list("event_type", flat=True)
                    .first()
                )
                sub.status = terminal_event or "expired"
                sub.save(using=db, update_fields=["status"])
                if company and company.status != "suspended":
                    companies.filter(pk=company.pk).update(status="expired")
            continue

        old_plan = sub.plan
        if cycle == "trial":
            cycle = "monthly"
        same_period = (
            sub.status == "active"
            and (sub.current_period_end is None or sub.current_period_end > today)
            and old_plan.pk == plan.pk
            and sub.billing_cycle == cycle
        )
        if not same_period:
            sub.current_period_start = today
            days = 365 if cycle == "yearly" else 30
            sub.current_period_end = (
                None if plan.tier == "free" else today + timedelta(days=days)
            )
            sub.price_paid = Decimal(0)
        sub.plan = plan
        sub.billing_cycle = cycle
        sub.discount_pct = Decimal(0) if plan.tier == "free" else discount
        sub.status = "active"
        sub.grace_period_end = None
        sub.cancelled_at = None
        sub.save(
            using=db,
            update_fields=[
                "plan",
                "billing_cycle",
                "discount_pct",
                "status",
                "current_period_start",
                "current_period_end",
                "price_paid",
                "grace_period_end",
                "cancelled_at",
            ],
        )
        companies.filter(pk=company.pk).update(
            status="active",
            whatsapp_enabled=plan.whatsapp_enabled,
            gst_verify_enabled=plan.gst_verify_enabled,
        )
        settings.update_or_create(
            company_id=company.pk,
            defaults={
                field: getattr(plan, source) for field, source in PLAN_SETTINGS.items()
            },
        )
        event_type = "billing_updated" if same_period else "reactivated"
        if old_plan.pk != plan.pk:
            event_type = (
                "upgraded"
                if PLAN_TIERS.index(plan.tier) > PLAN_TIERS.index(old_plan.tier)
                else "downgraded"
            )
        events.create(
            subscription_id=sub.pk,
            event_type=event_type,
            from_plan_id=old_plan.pk,
            to_plan_id=plan.pk,
            notes="Applied during the migration to immediate plan assignment.",
        )

    subscriptions.filter(suspended_from_status="pending_payment").update(
        suspended_from_status="expired"
    )


class Migration(migrations.Migration):
    dependencies: ClassVar = [("subscriptions", "0005_backfill_company_subscriptions")]

    operations: ClassVar = [
        migrations.RunPython(activate_assignments, migrations.RunPython.noop),
        migrations.RemoveField(model_name="subscription", name="pending_plan"),
        migrations.RemoveField(model_name="subscription", name="pending_billing_cycle"),
        migrations.RemoveField(model_name="subscription", name="pending_discount_pct"),
        migrations.AlterField(
            model_name="subscription",
            name="status",
            field=models.CharField(
                choices=[
                    ("trial", "Trial"),
                    ("active", "Active"),
                    ("grace", "Grace Period"),
                    ("expired", "Expired"),
                    ("cancelled", "Cancelled"),
                    ("suspended", "Suspended"),
                ],
                default="trial",
                max_length=15,
            ),
        ),
        migrations.AlterField(
            model_name="subscriptionevent",
            name="event_type",
            field=models.CharField(
                choices=[
                    ("created", "Created"),
                    ("upgraded", "Upgraded"),
                    ("downgraded", "Downgraded"),
                    ("renewed", "Renewed"),
                    ("suspended", "Suspended"),
                    ("grace", "Grace Period Started"),
                    ("expired", "Expired"),
                    ("cancelled", "Cancelled"),
                    ("extended", "Extended (Manual)"),
                    ("reactivated", "Reactivated"),
                    ("cancel_scheduled", "Cancellation scheduled"),
                    ("cancel_revoked", "Cancellation revoked"),
                    ("plan_pending", "Historical plan change request"),
                    ("billing_updated", "Billing terms updated"),
                ],
                max_length=20,
            ),
        ),
    ]
