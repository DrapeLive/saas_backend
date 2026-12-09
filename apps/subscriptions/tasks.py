from celery import shared_task
from django.db import transaction
from django.db.models import Q
from django.utils.timezone import localdate

from apps.subscriptions.models import (
    Subscription,
    SubscriptionEvent,
    SubscriptionStatus,
)
from apps.subscriptions.services import (
    effective_status,
    lock_subscription,
    set_subscription_status,
)

S = SubscriptionStatus
EVENTS = {
    S.GRACE: SubscriptionEvent.EventType.GRACE,
    S.EXPIRED: SubscriptionEvent.EventType.EXPIRED,
    S.CANCELLED: SubscriptionEvent.EventType.CANCELLED,
}


@shared_task
def transition_expired_subscriptions():
    today = localdate()
    due = Subscription.objects.filter(
        Q(status__in=(S.TRIAL, S.ACTIVE), current_period_end__lte=today)
        | Q(status=S.TRIAL, trial_end__lte=today)
        | Q(status=S.GRACE, grace_period_end__lte=today),
        company__is_deleted=False,
    ).values_list("pk", flat=True)
    count = 0
    for pk in due.iterator():
        with transaction.atomic():
            subscription = lock_subscription(pk)
            if subscription is None:
                continue
            target = effective_status(subscription, today)
            if target == subscription.status:
                continue
            set_subscription_status(subscription, target, today=today)
            SubscriptionEvent.objects.create(
                subscription=subscription,
                event_type=EVENTS[target],
            )
            count += 1
    return count
