import logging

from celery import shared_task
from django.conf import settings

from apps.accounts.models import RoleType
from apps.notifications.fcm_service import deliver_push
from apps.notifications.models import FCMDevice

logger = logging.getLogger(__name__)


def queue_order_push(company_id, order_id, order_number):
    try:
        send_order_push.delay(company_id, order_id, order_number)
    except Exception:
        logger.exception("Could not queue push for order %s", order_id)
        try:
            send_order_push.apply(args=(company_id, order_id, order_number), throw=True)
        except Exception:
            logger.exception("Could not deliver fallback push for order %s", order_id)


@shared_task(bind=True, max_retries=3)
def send_order_push(self, company_id, order_id, order_number, failed_tokens=None):
    if not settings.NOTIFICATIONS_PUSH_ENABLED:
        return
    devices = FCMDevice.objects.filter(
        is_active=True,
        user__company_id=company_id,
        user__company__is_deleted=False,
        user__role__in=(RoleType.ADMIN, RoleType.SUB_ADMIN),
        user__is_active=True,
    )
    if failed_tokens is not None:
        devices = devices.filter(fcm_token__in=failed_tokens)
    tokens = list(
        devices.exclude(fcm_token="").values_list("fcm_token", flat=True).distinct()
    )
    retry = []
    data = {
        "type": "order_submitted",
        "company_id": company_id,
        "order_id": order_id,
        "order_number": order_number,
    }
    for start in range(0, len(tokens), 500):
        retry.extend(
            deliver_push(
                tokens[start : start + 500],
                "New order",
                f"Order {order_number} was submitted.",
                data,
            )
        )
    if retry:
        raise self.retry(
            args=(company_id, order_id, order_number, retry),
            countdown=30 * 2**self.request.retries,
        )
