# apps/subscriptions/views.py

from datetime import timedelta
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.utils.timezone import localdate, now
from drf_spectacular.utils import (
    OpenApiParameter,
    OpenApiTypes,
    extend_schema,
    extend_schema_view,
)
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.viewsets import GenericViewSet

from apps.accounts.authentication import CustomJWTAuthentication
from apps.accounts.permissions import IsAdmin, IsSuperAdmin
from apps.companies.models import Company
from apps.core.openapi import RESPONSE_400, RESPONSE_404
from apps.subscriptions.models import (
    BillingCycle,
    Plan,
    PlanTier,
    Subscription,
    SubscriptionEvent,
    SubscriptionStatus,
    SubscriptionPayment,
    UsageSnapshot,
)
from apps.subscriptions.serializers import (
    PlanCreateUpdateSerializer,
    PlanListSerializer,
    PlanToggleResponseSerializer,
    SeedPlansResponseSerializer,
    SubscriptionCancelSerializer,
    SubscriptionCreateSerializer,
    SubscriptionDetailSerializer,
    SubscriptionEventSerializer,
    SubscriptionExtendSerializer,
    SubscriptionListSerializer,
    SubscriptionPaymentCreateSerializer,
    SubscriptionPaymentDetailSerializer,
    SubscriptionPaymentListSerializer,
    SubscriptionPaymentStatusSerializer,
    SubscriptionUpgradeSerializer,
    UsageSnapshotSerializer,
)
from apps.subscriptions.services import (
    PUBLIC_STATUS,
    attach_subscription,
    effective_status,
    lock_subscription,
    payment_quote,
    resume_subscription,
    set_subscription_status,
    renew_from_payment,
    sync_company_from_subscription,
)

# ─────────────────────────────────────────────────────────────────
# PLAN VIEWSET  (SuperAdmin only)
# ─────────────────────────────────────────────────────────────────


@extend_schema_view(
    list=extend_schema(
        tags=["Plans"],
        summary="List pricing plans",
        description=(
            "Super-admin only. Lists every plan tier with its feature flags, "
            "pricing and the number of active/trial subscriptions on it."
        ),
        responses={200: PlanListSerializer(many=True)},
    ),
    create=extend_schema(
        tags=["Plans"],
        summary="Create pricing plan",
        description="Super-admin only. Creates a new plan tier with pricing and feature flags.",
        responses={201: PlanListSerializer, 400: RESPONSE_400},
    ),
    retrieve=extend_schema(
        tags=["Plans"],
        summary="Get plan details",
        responses={200: PlanListSerializer, 404: RESPONSE_404},
    ),
    partial_update=extend_schema(
        tags=["Plans"],
        summary="Update pricing plan",
        responses={200: PlanListSerializer, 400: RESPONSE_400, 404: RESPONSE_404},
    ),
    toggle_active=extend_schema(
        tags=["Plans"],
        summary="Enable / disable plan",
        description=(
            "Flips `is_active`. Deactivation is blocked while active or trial "
            "subscriptions remain on the plan — migrate those companies first."
        ),
        request=None,
        responses={
            200: PlanToggleResponseSerializer,
            400: RESPONSE_400,
            404: RESPONSE_404,
        },
    ),
    seed_defaults=extend_schema(
        tags=["Plans"],
        summary="Seed default tiers",
        description=(
            "Idempotently creates the three built-in tiers (Starter / "
            "Professional / Enterprise) if they are missing."
        ),
        request=None,
        responses={200: SeedPlansResponseSerializer},
    ),
)
class PlanViewSet(GenericViewSet):
    """
    SuperAdmin manages the 3 pricing tiers and their feature flags.
    Plans are global (not company-scoped).
    """

    authentication_classes = (CustomJWTAuthentication,)
    permission_classes = (IsSuperAdmin,)

    def get_serializer_class(self):
        if self.action in ("create", "partial_update"):
            return PlanCreateUpdateSerializer
        return PlanListSerializer

    def _get_plan(self, pk):
        try:
            return Plan.objects.get(pk=pk)
        except Plan.DoesNotExist:
            return None

    # GET /api/plans/
    def list(self, request):
        qs = Plan.objects.all().order_by("display_order")
        return Response(PlanListSerializer(qs, many=True).data)

    # GET /api/plans/<pk>/
    def retrieve(self, request, pk=None):
        plan = self._get_plan(pk)
        if not plan:
            return Response(
                {"detail": "Plan not found."}, status=status.HTTP_404_NOT_FOUND
            )
        return Response(PlanListSerializer(plan).data)

    # POST /api/plans/
    @transaction.atomic
    def create(self, request):
        serializer = PlanCreateUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        if Plan.objects.filter(tier=serializer.validated_data["tier"]).exists():
            return Response(
                {
                    "detail": f"A plan with tier '{serializer.validated_data['tier']}' already exists."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        plan = serializer.save()
        return Response(PlanListSerializer(plan).data, status=status.HTTP_201_CREATED)

    # PATCH /api/plans/<pk>/
    @transaction.atomic
    def partial_update(self, request, pk=None):
        plan = self._get_plan(pk)
        if not plan:
            return Response(
                {"detail": "Plan not found."}, status=status.HTTP_404_NOT_FOUND
            )

        serializer = PlanCreateUpdateSerializer(plan, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        from apps.companies.services import apply_plan_to_company

        for company in Company.objects.filter(subscription__plan=plan, is_deleted=False).select_for_update(of=("self",)):
            apply_plan_to_company(company, plan)
        # Bug #1 fix: use serializer.instance (updated object), not the stale local variable
        return Response(PlanListSerializer(serializer.instance).data)

    # POST /api/plans/<pk>/toggle-active/
    @action(detail=True, methods=["post"], url_path="toggle-active")
    def toggle_active(self, request, pk=None):
        plan = self._get_plan(pk)
        if not plan:
            return Response(
                {"detail": "Plan not found."}, status=status.HTTP_404_NOT_FOUND
            )

        # Prevent deactivating a plan that has active subscriptions
        if plan.is_active:
            active_count = plan.subscriptions.filter(
                status__in=[SubscriptionStatus.ACTIVE, SubscriptionStatus.TRIAL, SubscriptionStatus.GRACE]
            ).count()
            if active_count > 0:
                return Response(
                    {
                        "detail": (
                            f"Cannot deactivate plan '{plan.name}' — "
                            f"{active_count} active subscription(s) are on this plan. "
                            "Migrate companies to another plan first."
                        )
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

        plan.is_active = not plan.is_active
        plan.save(update_fields=["is_active"])
        return Response(
            {
                "id": str(plan.id),
                "tier": plan.tier,
                "name": plan.name,
                "is_active": plan.is_active,
                "detail": f"Plan '{plan.name}' {'activated' if plan.is_active else 'deactivated'}.",
            }
        )

    # POST /api/plans/seed-defaults/
    # Bug #7 fix: @transaction.atomic was bypassed by @action wrapping it.
    # Use a context manager inside the method body instead.
    @action(detail=False, methods=["post"], url_path="seed-defaults")
    def seed_defaults(self, request):
        """
        Seeds the default tiers (Free, Starter, Professional and Enterprise)
        if they don't already exist. Safe to call multiple times.
        """
        created = []
        with transaction.atomic():
            for defaults in Plan.get_defaults():
                _, was_created = Plan.objects.get_or_create(
                    tier=defaults["tier"], defaults=defaults
                )
                if was_created:
                    created.append(defaults["tier"])

        return Response(
            {
                "created": created,
                "detail": (
                    f"{len(created)} plan(s) seeded."
                    if created
                    else "All default plans already exist."
                ),
            }
        )


# ─────────────────────────────────────────────────────────────────
# SUBSCRIPTION VIEWSET  (SuperAdmin manages; Admin reads own)
# ─────────────────────────────────────────────────────────────────


@extend_schema_view(
    list=extend_schema(
        tags=["Subscriptions"],
        summary="List subscriptions",
        description=(
            "Super-admin only. Lists all tenant subscriptions, newest first, "
            "optionally filtered by `status` and `tier`."
        ),
        parameters=[
            OpenApiParameter(
                "status",
                OpenApiTypes.STR,
                OpenApiParameter.QUERY,
                enum=SubscriptionStatus.values,  # type: ignore
                description="Filter by subscription status.",
                required=False,
            ),
            OpenApiParameter(
                "tier",
                OpenApiTypes.STR,
                OpenApiParameter.QUERY,
                enum=PlanTier.values,  # type: ignore
                description="Filter by plan tier.",
                required=False,
            ),
        ],
        responses={200: SubscriptionListSerializer(many=True)},
    ),
    create=extend_schema(
        tags=["Subscriptions"],
        summary="Create subscription for a company",
        responses={201: SubscriptionDetailSerializer, 400: RESPONSE_400},
    ),
    retrieve=extend_schema(
        tags=["Subscriptions"],
        summary="Get subscription details",
        responses={200: SubscriptionDetailSerializer, 404: RESPONSE_404},
    ),
    upgrade=extend_schema(
        tags=["Subscriptions"],
        summary="Upgrade or downgrade plan",
        description=(
            "Records a paid change for payment confirmation or applies the Free plan immediately."
        ),
        request=SubscriptionUpgradeSerializer,
        responses={
            200: SubscriptionDetailSerializer,
            400: RESPONSE_400,
            404: RESPONSE_404,
        },
    ),
    extend=extend_schema(
        tags=["Subscriptions"],
        summary="Extend subscription period",
        description=(
            "Extends an open trial, paid period or grace period."
        ),
        request=SubscriptionExtendSerializer,
        responses={
            200: SubscriptionDetailSerializer,
            400: RESPONSE_400,
            404: RESPONSE_404,
        },
    ),
    cancel=extend_schema(
        tags=["Subscriptions"],
        summary="Cancel subscription",
        description="Cancels immediately or at the end of the current paid period.",
        request=SubscriptionCancelSerializer,
        responses={
            200: SubscriptionDetailSerializer,
            400: RESPONSE_400,
            404: RESPONSE_404,
        },
    ),
    reactivate=extend_schema(
        tags=["Subscriptions"],
        summary="Reactivate subscription",
        description=(
            "Undoes scheduled cancellation or restores a subscription where eligible. "
            "A paid period that has expired requires payment to resume."
        ),
        request=None,
        responses={
            200: SubscriptionDetailSerializer,
            400: RESPONSE_400,
            404: RESPONSE_404,
        },
    ),
    events=extend_schema(
        tags=["Subscriptions"],
        summary="Subscription event history",
        description="Immutable audit history of the subscription, newest first.",
        responses={200: SubscriptionEventSerializer(many=True), 404: RESPONSE_404},
    ),
    usage=extend_schema(
        tags=["Subscriptions"],
        summary="Subscription usage snapshots",
        responses={200: UsageSnapshotSerializer(many=True), 404: RESPONSE_404},
    ),
)
class SubscriptionViewSet(GenericViewSet):
    authentication_classes = (CustomJWTAuthentication,)
    permission_classes = (IsSuperAdmin,)

    def get_serializer_class(self):
        return {
            "create": SubscriptionCreateSerializer,
            "upgrade": SubscriptionUpgradeSerializer,
            "extend": SubscriptionExtendSerializer,
        }.get(self.action, SubscriptionDetailSerializer)

    def _get_subscription(self, pk):
        try:
            return (
                Subscription.objects.select_related("plan")
                .prefetch_related("events", "usage_snapshots")
                .get(pk=pk)
            )
        except Subscription.DoesNotExist:
            return None

    # GET /api/subscriptions/
    def list(self, request):
        qs = Subscription.objects.filter(company__is_deleted=False).select_related("plan", "company").order_by(
            "-created_at"
        )

        status_f = request.query_params.get("status")
        tier_f = request.query_params.get("tier")

        if status_f:
            status_f = next((key for key, value in PUBLIC_STATUS.items() if value == status_f), status_f)
            matching = [sub for sub in qs if effective_status(sub) == status_f]
            return Response(SubscriptionListSerializer(
                [sub for sub in matching if not tier_f or sub.plan.tier == tier_f], many=True
            ).data)
        if tier_f:
            qs = qs.filter(plan__tier=tier_f)

        return Response(SubscriptionListSerializer(qs, many=True).data)

    # POST /api/subscriptions/
    @transaction.atomic
    def create(self, request):
        serializer = SubscriptionCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        company = serializer.context["company"]
        company = Company.objects.select_for_update().get(pk=company.pk)
        if company.subscription_id:
            return Response(
                {"detail": "This company already has a subscription."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        plan = serializer.context["plan"]
        billing_cycle = serializer.validated_data["billing_cycle"]

        subscription = attach_subscription(company, plan, billing_cycle, request.user)

        return Response(
            SubscriptionDetailSerializer(subscription).data,
            status=status.HTTP_201_CREATED,
        )

    # GET /api/subscriptions/<pk>/
    def retrieve(self, request, pk=None):
        subscription = self._get_subscription(pk)
        if not subscription:
            return Response(
                {"detail": "Subscription not found."}, status=status.HTTP_404_NOT_FOUND
            )
        return Response(SubscriptionDetailSerializer(subscription).data)

    # POST /api/subscriptions/<pk>/upgrade/
    @action(detail=True, methods=["post"], url_path="upgrade")
    @transaction.atomic
    def upgrade(self, request, pk=None):
        subscription = lock_subscription(pk)
        if subscription is None:
            return Response({"detail": "Subscription not found."}, status=404)
        serializer = SubscriptionUpgradeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        plan = Plan.objects.get(id=data["plan_id"], is_active=True)
        previous_plan = subscription.plan
        if subscription.status == SubscriptionStatus.SUSPENDED:
            return Response({"detail": "Resume the company before changing its plan."}, status=409)
        if subscription.cancel_at_period_end:
            return Response({"detail": "Undo the scheduled cancellation before changing plans."}, status=409)

        if plan.tier == PlanTier.FREE:
            subscription.plan = plan
            subscription.billing_cycle = data["billing_cycle"]
            subscription.price_paid = Decimal(0)
            subscription.discount_pct = Decimal(0)
            subscription.pending_plan = None
            subscription.pending_billing_cycle = ""
            set_subscription_status(subscription, SubscriptionStatus.ACTIVE, today=localdate())
            sync_company_from_subscription(subscription, refresh_plan=True)
            event = SubscriptionEvent.EventType.DOWNGRADED
        else:
            subscription.pending_plan = plan
            subscription.pending_billing_cycle = data["billing_cycle"]
            subscription.pending_discount_pct = data["discount_pct"]
            subscription.save()
            event = SubscriptionEvent.EventType.PLAN_PENDING

        SubscriptionEvent.objects.create(
            subscription=subscription, event_type=event,
            from_plan=previous_plan, to_plan=plan, performed_by=request.user,
            notes=data.get("notes", ""),
        )
        return Response(SubscriptionDetailSerializer(subscription).data)

    # POST /api/subscriptions/<pk>/extend/
    @action(detail=True, methods=["post"], url_path="extend")
    @transaction.atomic
    def extend(self, request, pk=None):
        subscription = lock_subscription(pk)
        if subscription is None:
            return Response({"detail": "Subscription not found."}, status=404)
        serializer = SubscriptionExtendSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if effective_status(subscription) not in (
            SubscriptionStatus.TRIAL, SubscriptionStatus.ACTIVE, SubscriptionStatus.GRACE
        ) or subscription.current_period_end is None or subscription.cancel_at_period_end:
            return Response({"detail": "This subscription has no extendable period."}, status=409)
        data = serializer.validated_data
        today = localdate()
        subscription.current_period_end = max(today, subscription.current_period_end) + timedelta(
            days=data["extend_days"]
        )
        target = SubscriptionStatus.ACTIVE
        if subscription.status == SubscriptionStatus.TRIAL:
            target = SubscriptionStatus.TRIAL
            subscription.trial_end = subscription.current_period_end
        set_subscription_status(subscription, target, today=today)
        SubscriptionEvent.objects.create(
            subscription=subscription, event_type=SubscriptionEvent.EventType.EXTENDED,
            performed_by=request.user, notes=data.get("notes", ""),
            metadata={"extend_days": data["extend_days"]},
        )
        return Response(SubscriptionDetailSerializer(subscription).data)

    @action(detail=True, methods=["post"], url_path="cancel")
    @transaction.atomic
    def cancel(self, request, pk=None):
        subscription = lock_subscription(pk)
        if subscription is None:
            return Response({"detail": "Subscription not found."}, status=404)
        serializer = SubscriptionCancelSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        current = effective_status(subscription)
        if subscription.status == SubscriptionStatus.CANCELLED:
            return Response(SubscriptionDetailSerializer(subscription).data)
        if data["at_period_end"]:
            if current != SubscriptionStatus.ACTIVE or not subscription.current_period_end:
                return Response({"detail": "Only an active subscription with a paid period can be scheduled."}, status=409)
            if subscription.cancel_at_period_end:
                return Response(SubscriptionDetailSerializer(subscription).data)
            subscription.cancel_at_period_end = True
            subscription.save(update_fields=["cancel_at_period_end", "updated_at"])
            event = SubscriptionEvent.EventType.CANCEL_SCHEDULED
        else:
            set_subscription_status(subscription, SubscriptionStatus.CANCELLED, today=localdate())
            event = SubscriptionEvent.EventType.CANCELLED
        SubscriptionEvent.objects.create(
            subscription=subscription, event_type=event, performed_by=request.user,
            notes=data.get("notes", ""),
        )
        return Response(SubscriptionDetailSerializer(subscription).data)

    @action(detail=True, methods=["post"], url_path="reactivate")
    @transaction.atomic
    def reactivate(self, request, pk=None):
        subscription = lock_subscription(pk)
        if subscription is None:
            return Response({"detail": "Subscription not found."}, status=404)
        current = effective_status(subscription)
        today = localdate()
        if subscription.cancel_at_period_end and current == SubscriptionStatus.ACTIVE:
            subscription.cancel_at_period_end = False
            subscription.save(update_fields=["cancel_at_period_end", "updated_at"])
            event = SubscriptionEvent.EventType.CANCEL_REVOKED
        elif current == SubscriptionStatus.SUSPENDED:
            resume_subscription(subscription, today)
            event = SubscriptionEvent.EventType.REACTIVATED
        elif current in (SubscriptionStatus.CANCELLED, SubscriptionStatus.EXPIRED):
            subscription.cancel_at_period_end = False
            subscription.cancelled_at = None
            target = SubscriptionStatus.PENDING_PAYMENT
            if subscription.plan.tier == PlanTier.FREE:
                target = SubscriptionStatus.ACTIVE
            elif subscription.current_period_end and today < subscription.current_period_end:
                target = SubscriptionStatus.TRIAL if subscription.billing_cycle == BillingCycle.TRIAL else SubscriptionStatus.ACTIVE
            set_subscription_status(subscription, target, today=today)
            event = SubscriptionEvent.EventType.REACTIVATED
        else:
            return Response({"detail": "This subscription cannot be reactivated."}, status=409)
        SubscriptionEvent.objects.create(
            subscription=subscription, event_type=event, performed_by=request.user,
        )
        return Response(SubscriptionDetailSerializer(subscription).data)

    # GET /api/subscriptions/<pk>/events/
    @action(detail=True, methods=["get"], url_path="events")
    def events(self, request, pk=None):
        """Full immutable event history for a subscription."""
        subscription = self._get_subscription(pk)
        if not subscription:
            return Response(
                {"detail": "Subscription not found."}, status=status.HTTP_404_NOT_FOUND
            )

        events = (
            SubscriptionEvent.objects.filter(subscription=subscription)
            .select_related("from_plan", "to_plan", "performed_by")
            .order_by("-created_at")
        )

        return Response(SubscriptionEventSerializer(events, many=True).data)

    # GET /api/subscriptions/<pk>/usage/
    @action(detail=True, methods=["get"], url_path="usage")
    def usage(self, request, pk=None):
        """Monthly usage snapshots for a subscription (newest first)."""
        subscription = self._get_subscription(pk)
        if not subscription:
            return Response(
                {"detail": "Subscription not found."}, status=status.HTTP_404_NOT_FOUND
            )

        snapshots = UsageSnapshot.objects.filter(subscription=subscription).order_by(
            "-snapshot_month"
        )

        return Response(UsageSnapshotSerializer(snapshots, many=True).data)


class SubscriptionPaymentViewSet(GenericViewSet):
    authentication_classes = (CustomJWTAuthentication,)
    permission_classes = (IsSuperAdmin,)

    def get_serializer_class(self):
        if self.action == "create":
            return SubscriptionPaymentCreateSerializer
        if self.action in ("confirm", "fail", "refund"):
            return SubscriptionPaymentStatusSerializer
        if self.action == "list":
            return SubscriptionPaymentListSerializer
        return SubscriptionPaymentDetailSerializer

    def _get_payment(self, pk, *, lock=False):
        from apps.subscriptions.models import SubscriptionPayment

        try:
            qs = SubscriptionPayment.objects.select_related(
                "subscription__company", "subscription__plan", "recorded_by"
            ).filter(subscription__company__is_deleted=False)
            if lock:
                qs = qs.select_for_update(of=("self",))
            return qs.get(pk=pk)
        except SubscriptionPayment.DoesNotExist:
            return None

    def list(self, request):
        from apps.subscriptions.models import SubscriptionPayment

        qs = SubscriptionPayment.objects.select_related(
            "subscription__company", "recorded_by"
        )
        status_filter = request.query_params.get("status")
        subscription_id = request.query_params.get("subscription_id")
        if status_filter:
            qs = qs.filter(status=status_filter)
        if subscription_id:
            qs = qs.filter(subscription_id=subscription_id)
        return Response(SubscriptionPaymentListSerializer(qs, many=True).data)

    @transaction.atomic
    def create(self, request):
        serializer = SubscriptionPaymentCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        subscription = lock_subscription(data["subscription"].pk)
        if subscription is None:
            return Response({"detail": "Subscription not found."}, status=404)
        existing = SubscriptionPayment.objects.filter(idempotency_key=data["idempotency_key"]).first()
        if existing:
            if (
                existing.subscription_id != subscription.id
                or existing.amount != data["amount"]
                or existing.currency != data.get("currency", "INR")
                or existing.payment_method != data["payment_method"]
                or existing.provider != data.get("provider", "")
                or existing.provider_payment_id != data.get("provider_payment_id", "")
            ):
                return Response({"detail": "This payment key is already in use."}, status=409)
            return Response(SubscriptionPaymentDetailSerializer(existing).data)
        if effective_status(subscription) in (
            SubscriptionStatus.CANCELLED, SubscriptionStatus.SUSPENDED
        ) or subscription.cancel_at_period_end:
            return Response({"detail": "This subscription cannot accept a payment."}, status=409)
        if (subscription.pending_plan or subscription.plan).tier == PlanTier.FREE:
            return Response({"detail": "The Free plan does not require payment."}, status=400)
        quote = payment_quote(subscription)
        if data["amount"] != Decimal(quote["amount"]):
            return Response({"amount": [f"The amount due is {quote['amount']} INR."]}, status=400)
        try:
            with transaction.atomic():
                payment = serializer.save(recorded_by=request.user, billing_quote=quote)
        except IntegrityError:
            return Response({"detail": "This payment key is already in use."}, status=409)
        return Response(
            SubscriptionPaymentDetailSerializer(payment).data,
            status=status.HTTP_201_CREATED,
        )

    def retrieve(self, request, pk=None):
        payment = self._get_payment(pk)
        if not payment:
            return Response(
                {"detail": "Payment not found."}, status=status.HTTP_404_NOT_FOUND
            )
        return Response(SubscriptionPaymentDetailSerializer(payment).data)

    @action(detail=True, methods=["post"], url_path="confirm")
    @transaction.atomic
    def confirm(self, request, pk=None):
        from apps.subscriptions.models import SubscriptionPaymentStatus as PaymentStatus

        payment = self._get_payment(pk)
        subscription = lock_subscription(payment.subscription_id) if payment else None
        if subscription is None:
            return Response({"detail": "Payment not found."}, status=404)
        payment = self._get_payment(pk, lock=True)
        if payment.status == PaymentStatus.SUCCEEDED:
            return Response(SubscriptionPaymentDetailSerializer(payment).data)
        if payment.status != PaymentStatus.PENDING:
            return Response({"detail": "Only pending payments can be confirmed."}, status=409)
        current_quote = payment_quote(subscription)
        if (
            effective_status(subscription) in (SubscriptionStatus.CANCELLED, SubscriptionStatus.SUSPENDED)
            or subscription.cancel_at_period_end
            or (payment.billing_quote and payment.billing_quote != current_quote)
            or payment.amount != Decimal(current_quote["amount"])
            or payment.currency != "INR"
        ):
            return Response({"detail": "The payment no longer matches the eligible plan or amount."}, status=409)

        payment.status = PaymentStatus.SUCCEEDED
        payment.paid_at = now()
        payment.notes = request.data.get("notes", payment.notes)
        payment.billing_quote = current_quote
        payment.save(update_fields=["status", "paid_at", "notes", "billing_quote", "updated_at"])
        previous_plan = subscription.plan
        renew_from_payment(subscription, payment, current_quote)
        SubscriptionEvent.objects.create(
            subscription=subscription, event_type=SubscriptionEvent.EventType.RENEWED,
            performed_by=request.user, from_plan=previous_plan, to_plan=subscription.plan,
            notes=payment.notes,
            metadata={"payment_id": str(payment.id), "amount": str(payment.amount)},
        )
        return Response(SubscriptionPaymentDetailSerializer(payment).data)

    @action(detail=True, methods=["post"], url_path="fail")
    @transaction.atomic
    def fail(self, request, pk=None):
        return self._set_terminal_status(
            request, pk, "failed", "Only pending payments can be failed."
        )

    @action(detail=True, methods=["post"], url_path="refund")
    @transaction.atomic
    def refund(self, request, pk=None):
        return self._set_terminal_status(
            request, pk, "Only succeeded payments can be refunded.", "refunded"
        )

    def _set_terminal_status(
        self, request, pk, default_message, target_status=None
    ):
        from apps.subscriptions.models import SubscriptionPaymentStatus

        payment = self._get_payment(pk, lock=True)
        if not payment:
            return Response(
                {"detail": "Payment not found."}, status=status.HTTP_404_NOT_FOUND
            )
        target_status = target_status or "failed"
        allowed = (
            SubscriptionPaymentStatus.PENDING
            if target_status == "failed"
            else SubscriptionPaymentStatus.SUCCEEDED
        )
        if payment.status != allowed:
            return Response(
                {"detail": default_message}, status=status.HTTP_409_CONFLICT
            )
        payment.status = target_status
        payment.notes = request.data.get("notes", payment.notes)
        payment.save(update_fields=["status", "notes", "updated_at"])
        return Response(SubscriptionPaymentDetailSerializer(payment).data)


# ─────────────────────────────────────────────────────────────────
# COMPANY SELF-SERVICE  (Admin reads own subscription)
# ─────────────────────────────────────────────────────────────────


@extend_schema_view(
    list=extend_schema(
        tags=["Subscriptions"],
        summary="My company's subscription",
        description="Read-only. Returns the caller's own company subscription",
        responses={200: SubscriptionDetailSerializer, 404: RESPONSE_404},
    ),
    usage=extend_schema(
        tags=["Subscriptions"],
        summary="My subscription usage",
        responses={200: UsageSnapshotSerializer(many=True), 404: RESPONSE_404},
    ),
    available_plans=extend_schema(
        tags=["Subscriptions"],
        summary="Available plans for upgrade",
        description="All active plans for the pricing / upgrade page.",
        responses={200: PlanListSerializer(many=True)},
    ),
)
class MySubscriptionViewSet(GenericViewSet):
    """
    Admin-facing read-only subscription view.
    Returns the current company's own subscription — no SuperAdmin required.
    """

    authentication_classes = (CustomJWTAuthentication,)
    permission_classes = (IsAdmin,)

    def get_serializer_class(self):
        if self.action == "available_plans":
            return PlanListSerializer
        return SubscriptionDetailSerializer

    def _get_subscription(self, request):
        company = getattr(request.user, "company", None)
        if not company or not company.subscription_id:
            return None
        return company.subscription

    # GET /api/my-subscription/
    def list(self, request):
        subscription = self._get_subscription(request)
        if not subscription and request.user.company and request.user.company.status == "pending":
            return Response({"status": "pending", "lifecycle_status": "pending"})
        if not subscription:
            return Response(
                {"detail": "No subscription found for your company."},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(SubscriptionDetailSerializer(subscription).data)

    # GET /api/my-subscription/usage/
    @action(detail=False, methods=["get"], url_path="usage")
    def usage(self, request):
        """Usage snapshots for the current company's subscription."""
        subscription = self._get_subscription(request)
        if not subscription:
            return Response(
                {"detail": "No subscription found for your company."},
                status=status.HTTP_404_NOT_FOUND,
            )
        snapshots = UsageSnapshot.objects.filter(subscription=subscription).order_by(
            "-snapshot_month"
        )
        return Response(UsageSnapshotSerializer(snapshots, many=True).data)

    # GET /api/my-subscription/plans/
    @action(detail=False, methods=["get"], url_path="plans")
    def available_plans(self, request):
        """
        Returns all active plans for the pricing / upgrade page.
        Available to any authenticated Admin — no SuperAdmin required.
        """
        qs = Plan.objects.filter(is_active=True).order_by("display_order")
        return Response(PlanListSerializer(qs, many=True).data)
