from decimal import Decimal
from typing import ClassVar

from django.utils import timezone
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.subscriptions.models import (
    BillingCycle,
    Plan,
    PlanTier,
    Subscription,
    SubscriptionEvent,
    SubscriptionPayment,
    SubscriptionStatus,
    UsageSnapshot,
)


class PlanListSerializer(serializers.ModelSerializer):
    active_subscription_count = serializers.SerializerMethodField()

    class Meta:
        model = Plan
        fields: ClassVar[list[str]] = [
            "id",
            "tier",
            "name",
            "description",
            "monthly_price",
            "yearly_price",
            "trial_days",
            "max_agents",
            "max_customers",
            "max_products",
            "max_orders_per_month",
            "storage_gb",
            "whatsapp_enabled",
            "gst_verify_enabled",
            "analytics_advanced",
            "offline_mode_enabled",
            "api_access_enabled",
            "custom_domain_enabled",
            "dedicated_support",
            "is_active",
            "display_order",
            "active_subscription_count",
        ]

    @extend_schema_field(serializers.IntegerField())
    def get_active_subscription_count(self, obj):
        return obj.subscriptions.filter(
            status__in=[SubscriptionStatus.ACTIVE, SubscriptionStatus.TRIAL]
        ).count()


class PlanCreateUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = Plan
        fields: ClassVar[list[str]] = [
            "tier",
            "name",
            "description",
            "monthly_price",
            "yearly_price",
            "trial_days",
            "max_agents",
            "max_customers",
            "max_products",
            "max_orders_per_month",
            "storage_gb",
            "whatsapp_enabled",
            "gst_verify_enabled",
            "analytics_advanced",
            "offline_mode_enabled",
            "api_access_enabled",
            "custom_domain_enabled",
            "dedicated_support",
            "is_active",
            "display_order",
        ]

    def validate_monthly_price(self, value):
        if value < 0:
            raise serializers.ValidationError("Price cannot be negative.")
        return value

    def validate_yearly_price(self, value):
        if value < 0:
            raise serializers.ValidationError("Price cannot be negative.")
        return value

    def validate(self, attrs):
        # Bug #6 fix: on PATCH, only one price may be provided. Fall back to the
        # instance's current value rather than 0 so the discount check is not silently skipped.
        instance = self.instance
        monthly = attrs.get(
            "monthly_price", getattr(instance, "monthly_price", 0) if instance else 0
        )
        yearly = attrs.get(
            "yearly_price", getattr(instance, "yearly_price", 0) if instance else 0
        )
        if yearly > 0 and monthly > 0 and yearly >= monthly * 12:
            raise serializers.ValidationError(
                {
                    "yearly_price": "Yearly price should be less than 12\u00d7 the monthly price (discount expected)."
                }
            )
        return attrs


class SubscriptionEventSerializer(serializers.ModelSerializer):
    performed_by_name = serializers.CharField(
        source="performed_by.full_name", read_only=True, default=None
    )
    from_plan_name = serializers.CharField(
        source="from_plan.name", read_only=True, default=None
    )
    to_plan_name = serializers.CharField(
        source="to_plan.name", read_only=True, default=None
    )

    class Meta:
        model = SubscriptionEvent
        fields: ClassVar[list[str]] = [
            "id",
            "event_type",
            "from_plan_name",
            "to_plan_name",
            "performed_by_name",
            "notes",
            "metadata",
            "created_at",
        ]


class UsageSnapshotSerializer(serializers.ModelSerializer):
    class Meta:
        model = UsageSnapshot
        fields: ClassVar[list[str]] = [
            "id",
            "snapshot_month",
            "agent_count",
            "customer_count",
            "product_count",
            "order_count",
            "storage_used_mb",
        ]


class SubscriptionPaymentListSerializer(serializers.ModelSerializer):
    subscription_id = serializers.UUIDField(source="subscription.id", read_only=True)
    company_name = serializers.CharField(
        source="subscription.company.name", read_only=True
    )

    class Meta:
        model = SubscriptionPayment
        fields: ClassVar[list[str]] = [
            "id",
            "subscription_id",
            "company_name",
            "amount",
            "currency",
            "status",
            "payment_method",
            "provider",
            "provider_payment_id",
            "idempotency_key",
            "paid_at",
            "created_at",
        ]


class SubscriptionPaymentDetailSerializer(SubscriptionPaymentListSerializer):
    class Meta(SubscriptionPaymentListSerializer.Meta):
        fields: ClassVar[list[str]] = SubscriptionPaymentListSerializer.Meta.fields + [
            "notes",
            "recorded_by",
            "updated_at",
        ]


class SubscriptionPaymentCreateSerializer(serializers.ModelSerializer):
    idempotency_key = serializers.CharField(max_length=100)

    class Meta:
        model = SubscriptionPayment
        fields: ClassVar[list[str]] = [
            "subscription",
            "amount",
            "currency",
            "payment_method",
            "provider",
            "provider_payment_id",
            "idempotency_key",
            "notes",
        ]

    def validate_amount(self, value):
        if value < 0:
            raise serializers.ValidationError("Payment amount cannot be negative.")
        return value

    def validate_currency(self, value):
        if value.upper() != "INR":
            raise serializers.ValidationError(
                "Subscription payments are recorded in INR."
            )
        return "INR"


class SubscriptionPaymentStatusSerializer(serializers.Serializer):
    notes = serializers.CharField(required=False, allow_blank=True)


class SubscriptionCancelSerializer(serializers.Serializer):
    at_period_end = serializers.BooleanField(default=False)
    notes = serializers.CharField(required=False, allow_blank=True)


class SubscriptionListSerializer(serializers.ModelSerializer):
    plan_name = serializers.CharField(source="plan.name", read_only=True)
    plan_tier = serializers.CharField(source="plan.tier", read_only=True)
    company_name = serializers.SerializerMethodField()

    class Meta:
        model = Subscription
        fields: ClassVar[list[str]] = [
            "id",
            "company_name",
            "plan_name",
            "plan_tier",
            "billing_cycle",
            "status",
            "lifecycle_status",
            "cancel_at_period_end",
            "trial_end",
            "current_period_end",
            "price_paid",
        ]

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_company_name(self, obj):
        company = getattr(obj, "company", None)
        return company.name if company else None


class SubscriptionDetailSerializer(serializers.ModelSerializer):
    company_name = serializers.CharField(
        source="company.name", read_only=True, default=""
    )
    pending_plan = PlanListSerializer(read_only=True)
    live_usage = serializers.SerializerMethodField()
    grace_period_end = serializers.SerializerMethodField()
    amount_due = serializers.SerializerMethodField()
    feature_availability = serializers.SerializerMethodField()

    def get_grace_period_end(self, obj) -> str | None:
        from datetime import timedelta
        from apps.subscriptions.services import GRACE_DAYS

        end = obj.grace_period_end
        if (
            end is None
            and obj.lifecycle_status == "past_due"
            and obj.current_period_end
        ):
            end = obj.current_period_end + timedelta(days=GRACE_DAYS)
        return end.isoformat() if end else None

    def get_live_usage(self, obj) -> list[dict]:
        from apps.subscriptions.entitlements import live_usage

        return live_usage(obj)

    def get_amount_due(self, obj) -> str:
        from apps.subscriptions.services import payment_quote

        return payment_quote(obj)["amount"]

    def get_feature_availability(self, obj) -> dict:
        from django.conf import settings

        return {
            "whatsapp_enabled": False,
            "gst_verify_enabled": bool(settings.GSTIN_API_KEY),
            "analytics_advanced": True,
            "offline_mode_enabled": True,
            "api_access_enabled": False,
            "custom_domain_enabled": False,
            "dedicated_support": False,
        }

    plan = PlanListSerializer(read_only=True)
    events = SubscriptionEventSerializer(many=True, read_only=True)
    usage = UsageSnapshotSerializer(source="usage_snapshots", many=True, read_only=True)
    days_remaining = serializers.SerializerMethodField()
    is_usable = serializers.BooleanField(read_only=True)

    class Meta:
        model = Subscription
        fields: ClassVar[list[str]] = [
            "id",
            "plan",
            "company_name",
            "pending_plan",
            "pending_billing_cycle",
            "amount_due",
            "feature_availability",
            "live_usage",
            "billing_cycle",
            "status",
            "lifecycle_status",
            "cancel_at_period_end",
            "trial_start",
            "trial_end",
            "current_period_start",
            "current_period_end",
            "grace_period_end",
            "cancelled_at",
            "price_paid",
            "discount_pct",
            "engagement_score",
            "notes",
            "days_remaining",
            "is_usable",
            "events",
            "usage",
        ]

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_days_remaining(self, obj):
        end = obj.current_period_end
        if obj.lifecycle_status == "past_due":
            from apps.subscriptions.services import GRACE_DAYS
            from datetime import timedelta

            end = obj.grace_period_end or end + timedelta(days=GRACE_DAYS)
        if end:
            delta = end - timezone.localdate()
            return max(0, delta.days)
        return None


class SubscriptionUpgradeSerializer(serializers.Serializer):
    plan_id = serializers.UUIDField()
    billing_cycle = serializers.ChoiceField(choices=BillingCycle.choices)
    discount_pct = serializers.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal(0),
        min_value=0,
        max_value=100,
    )
    notes = serializers.CharField(required=False, allow_blank=True)

    def validate_billing_cycle(self, value):
        if value == BillingCycle.TRIAL:
            raise serializers.ValidationError(
                "Use monthly or yearly billing when changing an existing subscription."
            )
        return value

    def validate_plan_id(self, value):
        if not Plan.objects.filter(id=value, is_active=True).exists():
            raise serializers.ValidationError("Plan not found or inactive.")
        return value


class SubscriptionExtendSerializer(serializers.Serializer):
    extend_days = serializers.IntegerField(min_value=1, max_value=365)
    notes = serializers.CharField(required=False, allow_blank=True)


class SubscriptionCreateSerializer(serializers.Serializer):
    company_id = serializers.UUIDField()
    plan_id = serializers.UUIDField()
    billing_cycle = serializers.ChoiceField(
        choices=BillingCycle.choices, default=BillingCycle.TRIAL
    )

    def validate_company_id(self, value):
        from apps.companies.models import Company

        try:
            company = Company.objects.get(pk=value)
        except Company.DoesNotExist:
            raise serializers.ValidationError("Company not found.")

        if company.subscription_id:
            raise serializers.ValidationError(
                "This company already has a subscription."
            )

        self.context["company"] = company
        return value

    def validate_plan_id(self, value):
        try:
            plan = Plan.objects.get(pk=value, is_active=True)
        except Plan.DoesNotExist:
            raise serializers.ValidationError("Plan not found or inactive.")

        self.context["plan"] = plan
        return value

    def validate(self, attrs):
        if (
            attrs.get("billing_cycle") == BillingCycle.TRIAL
            and self.context["plan"].trial_days <= 0
        ):
            raise serializers.ValidationError(
                {"billing_cycle": "The selected plan does not provide a trial."}
            )
        return attrs


class PlanToggleResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    tier = serializers.ChoiceField(choices=PlanTier.choices)  # type: ignore
    name = serializers.CharField()
    is_active = serializers.BooleanField()
    detail = serializers.CharField()


class SeedPlansResponseSerializer(serializers.Serializer):
    created = serializers.ListField(child=serializers.CharField())
    detail = serializers.CharField()
