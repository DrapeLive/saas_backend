from datetime import timedelta

from django.db import migrations
from django.utils import timezone


SEED = [
    ("free", "Free", 0, 0, 0, 1, 50, 100, 50, 10),
    ("starter", "Starter", 1999, 19990, 14, 3, 100, 500, 200, 50),
    ("professional", "Professional", 4999, 49990, 14, 10, 500, 2000, 1000, 200),
    ("enterprise", "Enterprise", 9999, 99990, 14, 0, 0, 0, 0, 1024),
]


def backfill(apps, schema_editor):
    Plan = apps.get_model("subscriptions", "Plan")
    Subscription = apps.get_model("subscriptions", "Subscription")
    Event = apps.get_model("subscriptions", "SubscriptionEvent")
    Company = apps.get_model("companies", "Company")
    Settings = apps.get_model("companies", "CompanySettings")
    today = timezone.localdate()

    for order, (tier, name, monthly, yearly, trial, agents, customers, products, orders, storage) in enumerate(SEED):
        advanced = tier in ("professional", "enterprise")
        enterprise = tier == "enterprise"
        Plan.objects.get_or_create(tier=tier, defaults={
            "name": name, "monthly_price": monthly, "yearly_price": yearly,
            "trial_days": trial, "max_agents": agents, "max_customers": customers,
            "max_products": products, "max_orders_per_month": orders, "storage_gb": storage,
            "display_order": order, "analytics_advanced": advanced,
            "whatsapp_enabled": advanced, "gst_verify_enabled": advanced,
            "offline_mode_enabled": advanced, "api_access_enabled": enterprise,
            "custom_domain_enabled": enterprise, "dedicated_support": enterprise,
        })

    free = Plan.objects.get(tier="free")
    starter = Plan.objects.get(tier="starter")
    for company in Company.objects.filter(is_deleted=False).select_related("subscription__plan").iterator():
        if company.subscription_id is None:
            if company.status == "active":
                sub = Subscription.objects.create(
                    plan=free, status="active", billing_cycle="monthly",
                    current_period_start=today,
                )
            elif company.status == "trial":
                trial_start = company.created_at.date()
                trial_end = trial_start + timedelta(days=starter.trial_days)
                sub = Subscription.objects.create(
                    plan=starter, status="trial" if trial_end > today else "expired",
                    billing_cycle="trial", trial_start=trial_start, trial_end=trial_end,
                    current_period_start=trial_start, current_period_end=trial_end,
                )
            else:
                continue
            company.subscription = sub
            Event.objects.create(subscription=sub, event_type="created", to_plan=sub.plan)
        else:
            sub = company.subscription
        plan = sub.plan
        if plan.tier == "free" and sub.status == "active" and sub.current_period_end:
            sub.current_period_end = None
            sub.save(update_fields=["current_period_end"])
        company.status = {"cancelled": "expired", "pending_payment": "expired"}.get(sub.status, sub.status)
        company.whatsapp_enabled = company.whatsapp_enabled and plan.whatsapp_enabled
        company.gst_verify_enabled = company.gst_verify_enabled and plan.gst_verify_enabled
        company.save(update_fields=["subscription", "status", "whatsapp_enabled", "gst_verify_enabled"])
        Settings.objects.update_or_create(company=company, defaults={
            "current_plan_tier": plan.tier, "current_plan_name": plan.name,
            "plan_max_agents": plan.max_agents, "plan_max_customers": plan.max_customers,
            "plan_max_products": plan.max_products, "plan_max_orders_per_month": plan.max_orders_per_month,
            "plan_storage_gb": plan.storage_gb, "analytics_advanced": plan.analytics_advanced,
            "offline_mode_enabled": plan.offline_mode_enabled, "api_access_enabled": plan.api_access_enabled,
            "custom_domain_enabled": plan.custom_domain_enabled, "dedicated_support": plan.dedicated_support,
        })


class Migration(migrations.Migration):
    dependencies = [
        ("subscriptions", "0004_remove_plan_tally_sync_enabled_and_more"),
        ("companies", "0006_remove_company_tally_company_and_more"),
    ]
    operations = [migrations.RunPython(backfill, migrations.RunPython.noop)]
