import logging
from datetime import timedelta

from celery import shared_task
from django.conf import settings
from django.utils import timezone

from apps.companies.models import Company

from .journal import RETENTION_DAYS, prune, publish
from .models import SyncChange, SyncHead


@shared_task(ignore_result=True)
def publish_mobile_changes():
    if not settings.MOBILE_SYNC_ENABLED:
        return
    companies = (
        SyncChange.objects.filter(
            sequence__isnull=True, company_id__in=Company.objects.values("pk")
        )
        .order_by()
        .values_list("company_id", flat=True)
        .distinct()
    )
    for company_id in companies.iterator():
        publish(company_id)


@shared_task(ignore_result=True)
def prune_mobile_changes():
    cutoff = timezone.now() - timedelta(days=RETENTION_DAYS)
    companies = Company.objects.values("pk")
    SyncChange.objects.filter(created_at__lt=cutoff).exclude(
        company_id__in=companies
    ).delete()
    # Bound the backlog during a staged rollout when no devices use the feed.
    if not settings.MOBILE_SYNC_ENABLED and not SyncHead.objects.exists():
        SyncChange.objects.filter(sequence__isnull=True, created_at__lt=cutoff).delete()
    for company_id in SyncHead.objects.values_list("company_id", flat=True).iterator():
        prune(company_id)


def request_thumbnail(name):
    from django.core.cache import caches

    from .media import version

    try:
        key = f"thumbnail:{version(name)}"
        cache = caches["mobile_sync"]
        if cache.add(key, True, timeout=60):
            try:
                create_thumbnail.apply_async(args=(name,), retry=False)
            except Exception:
                cache.delete(key)
                raise
        return True
    except Exception:
        logging.getLogger(__name__).warning(
            "Could not schedule a mobile thumbnail", exc_info=True
        )
        return False


@shared_task(ignore_result=True)
def create_thumbnail(name):
    from io import BytesIO

    from django.core.files.base import ContentFile
    from django.core.files.storage import default_storage
    from PIL import Image, ImageOps, UnidentifiedImageError

    from .media import thumbnail_name

    target = thumbnail_name(name)
    if default_storage.exists(target):
        return
    try:
        with default_storage.open(name, "rb") as source, Image.open(source) as image:
            image = ImageOps.exif_transpose(image)
            image.thumbnail((320, 320))
            output = BytesIO()
            image.convert("RGB").save(output, "WEBP", quality=78)
    except (FileNotFoundError, UnidentifiedImageError, Image.DecompressionBombError):
        return
    default_storage.save(target, ContentFile(output.getvalue()))
