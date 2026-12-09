import json
import logging

import firebase_admin
from django.conf import settings
from firebase_admin import credentials, exceptions, messaging

from apps.notifications.models import FCMDevice

logger = logging.getLogger(__name__)


def _firebase_app():
    try:
        return firebase_admin.get_app()
    except ValueError:
        credential = (
            settings.FIREBASE_CREDENTIALS_JSON or settings.FIREBASE_CREDENTIALS_PATH
        )
        if not credential:
            logger.warning("FCM delivery unavailable: Firebase credentials are missing")
            return None
        if settings.FIREBASE_CREDENTIALS_JSON:
            credential = json.loads(credential)
        return firebase_admin.initialize_app(credentials.Certificate(credential))


def deliver_push(tokens, title, body, data):
    """Return tokens with retryable failures from this FCM batch."""
    app = _firebase_app()
    if app is None:
        return []
    try:
        response = messaging.send_each_for_multicast(
            messaging.MulticastMessage(
                notification=messaging.Notification(title=title, body=body),
                data=data,
                tokens=tokens,
            ),
            app=app,
        )
    except (
        exceptions.UnavailableError,
        exceptions.InternalError,
        exceptions.ResourceExhaustedError,
    ):
        return tokens

    retry = []
    expired = []
    for token, result in zip(tokens, response.responses):
        error = result.exception
        if isinstance(error, messaging.UnregisteredError):
            expired.append(token)
        elif isinstance(
            error,
            (
                exceptions.UnavailableError,
                exceptions.InternalError,
                exceptions.ResourceExhaustedError,
            ),
        ):
            retry.append(token)
        elif error is not None:
            logger.warning("FCM rejected an order push (%s)", type(error).__name__)
    if expired:
        FCMDevice.objects.filter(fcm_token__in=expired).update(is_active=False)
    return retry
