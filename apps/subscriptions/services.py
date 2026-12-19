from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.utils import timezone

from apps.companies.models import Company, CompanyStatus
from apps.companies.services import apply_plan_to_company
from apps.subscriptions.models import (
    BillingCycle,
    Plan,
    PlanTier,
    Subscription,
    SubscriptionEvent,
    SubscriptionStatus,
)

S = SubscriptionStatus
GRACE_DAYS = 7
PUBLIC_STATUS = {S.TRIAL: "trialing", S.GRACE: "past_due", S.CANCELLED: "canceled"}
COMPANY_STATUS = {
    S.TRIAL: CompanyStatus.TRIAL,
    S.ACTIVE: CompanyStatus.ACTIVE,
    S.GRACE: CompanyStatus.GRACE,
    S.EXPIRED: CompanyStatus.EXPIRED,
    S.CANCELLED: CompanyStatus.EXPIRED,
    S.SUSPENDED: CompanyStatus.SUSPENDED,
}


def effective_status(subscription, today=None):
    today = today or timezone.localdate()
    current = subscription.status
    end = subscription.current_period_end
    if current == S.TRIAL and (subscription.trial_end or end):
        return S.EXPIRED if today >= (subscription.trial_end or end) else current
    if current == S.ACTIVE and end and today >= end:
        if subscription.cancel_at_period_end:
            return S.CANCELLED
        return S.EXPIRED if today >= end + timedelta(days=GRACE_DAYS) else S.GRACE
    if (
        current == S.GRACE
        and subscription.grace_period_end
        and today >= subscription.grace_period_end
    ):
        return S.EXPIRED
    return current


def sync_company_from_subscription(subscription):
    company = subscription.company
    company.status = COMPANY_STATUS[subscription.status]
    company.save(update_fields=["status", "updated_at"])


def lock_subscription(subscription_id):
    company = (
        Company.objects.select_for_update()
        .filter(subscription_id=subscription_id, is_deleted=False)
        .first()
    )
    if company is None:
        return None
    subscription = (
        Subscription.objects.select_for_update(of=("self",))
        .select_related("plan")
        .get(pk=subscription_id)
    )
    subscription.company = company
    return subscription


def set_subscription_status(subscription, status, *, today, reset_period=False):
    old = subscription.status
    subscription.status = status
    if status == S.TRIAL:
        if reset_period or subscription.trial_end is None:
            subscription.trial_start = today
            subscription.trial_end = today + timedelta(
                days=subscription.plan.trial_days
            )
        subscription.current_period_start = subscription.trial_start
        subscription.current_period_end = subscription.trial_end
    elif status == S.ACTIVE:
        if subscription.plan.tier == PlanTier.FREE:
            if reset_period or subscription.current_period_start is None:
                subscription.current_period_start = today
            subscription.current_period_end = None
        elif reset_period:
            subscription.current_period_start = today
            subscription.current_period_end = today + timedelta(
                days=subscription.cycle_days
            )
    elif status == S.GRACE:
        end = subscription.current_period_end or today
        subscription.grace_period_end = end + timedelta(days=GRACE_DAYS)
    elif status == S.SUSPENDED and old != S.SUSPENDED:
        subscription.suspended_from_status = old
    elif status == S.CANCELLED:
        subscription.cancelled_at = subscription.cancelled_at or timezone.now()
        subscription.cancel_at_period_end = False

    if status not in (S.GRACE, S.SUSPENDED):
        subscription.grace_period_end = None
    if status in (S.TRIAL, S.ACTIVE, S.GRACE):
        subscription.cancelled_at = None
    subscription.save()
    sync_company_from_subscription(subscription)
    return subscription


def resume_subscription(subscription, today):
    subscription.status = subscription.suspended_from_status or S.EXPIRED
    subscription.suspended_from_status = ""
    return set_subscription_status(
        subscription, effective_status(subscription, today), today=today
    )


@transaction.atomic
def transition_subscription(subscription_id, status, *, today, reset_period=False):
    subscription = lock_subscription(subscription_id)
    if subscription is None:
        raise Subscription.DoesNotExist
    return set_subscription_status(
        subscription, status, today=today, reset_period=reset_period
    )


def attach_subscription(company, plan, billing_cycle, performed_by):
    state = S.TRIAL if billing_cycle == BillingCycle.TRIAL else S.ACTIVE

    subscription = Subscription.objects.create(
        plan=plan,
        billing_cycle=billing_cycle,
        status=state,
    )
    company.subscription = subscription
    company.save(update_fields=["subscription"])
    subscription.company = company
    set_subscription_status(
        subscription, state, today=timezone.localdate(), reset_period=True
    )
    apply_plan_to_company(company, plan)
    SubscriptionEvent.objects.create(
        subscription=subscription,
        event_type=SubscriptionEvent.EventType.CREATED,
        performed_by=performed_by,
        to_plan=plan,
    )
    return subscription


def assign_plan(subscription, plan, billing_cycle, discount, *, performed_by, notes):
    today = timezone.localdate()
    previous_plan = subscription.plan
    previous_status = effective_status(subscription, today)
    change_plan = previous_plan.pk != plan.pk
    change_cycle = subscription.billing_cycle != billing_cycle
    discount = Decimal(0) if plan.tier == PlanTier.FREE else discount
    reset_period = change_plan or change_cycle or previous_status != S.ACTIVE
    if not reset_period and subscription.discount_pct == discount and not notes:
        return subscription

    subscription.plan = plan
    subscription.billing_cycle = billing_cycle
    subscription.discount_pct = discount
    subscription.cancel_at_period_end = False
    if reset_period:
        subscription.price_paid = Decimal(0)
    set_subscription_status(subscription, S.ACTIVE, today=today, reset_period=reset_period)
    if change_plan:
        apply_plan_to_company(subscription.company, plan)

    events = SubscriptionEvent.EventType
    if change_plan:
        tiers = PlanTier.values
        event = events.UPGRADED if tiers.index(plan.tier) > tiers.index(previous_plan.tier) else events.DOWNGRADED
    elif previous_status != S.ACTIVE:
        event = events.REACTIVATED
    else:
        event = events.BILLING_UPDATED
    SubscriptionEvent.objects.create(
        subscription=subscription,
        event_type=event,
        from_plan=previous_plan,
        to_plan=plan,
        performed_by=performed_by,
        notes=notes,
    )
    return subscription


def approve_company(company, performed_by):
    plan = Plan.objects.filter(
        tier=PlanTier.STARTER, is_active=True, trial_days__gt=0
    ).first()
    if plan is None:
        return None
    return attach_subscription(company, plan, BillingCycle.TRIAL, performed_by)


def payment_quote(subscription):
    plan = subscription.plan
    cycle = subscription.billing_cycle
    if cycle == BillingCycle.TRIAL:
        cycle = BillingCycle.MONTHLY
    discount = subscription.discount_pct
    base = plan.yearly_price if cycle == BillingCycle.YEARLY else plan.monthly_price
    amount = (base * (1 - discount / Decimal(100))).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    return {
        "plan_id": str(plan.pk),
        "billing_cycle": cycle,
        "discount_pct": str(discount),
        "amount": str(amount),
    }


def can_renew(subscription):
    state = effective_status(subscription)
    return (
        subscription.plan.tier != PlanTier.FREE
        and state != S.SUSPENDED
        and (not subscription.cancel_at_period_end or state == S.CANCELLED)
    )


def renew_from_payment(subscription, payment, quote):
    today = timezone.localdate()
    old_status = effective_status(subscription, today)
    same_plan = (
        str(subscription.plan_id) == quote["plan_id"]
        and subscription.billing_cycle == quote["billing_cycle"]
    )
    start = (
        max(subscription.current_period_end or today, today)
        if same_plan and old_status == S.ACTIVE
        else today
    )
    subscription.billing_cycle = quote["billing_cycle"]
    subscription.price_paid = payment.amount
    subscription.current_period_start = (
        subscription.current_period_start or today if start > today else today
    )
    subscription.current_period_end = start + timedelta(days=subscription.cycle_days)
    subscription.cancel_at_period_end = False
    set_subscription_status(subscription, S.ACTIVE, today=today)
    apply_plan_to_company(subscription.company, subscription.plan)
