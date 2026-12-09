from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from .models import SyncChange, SyncHead

PUBLISH_BATCH = 512
RETENTION_DAYS = 30


def publish(company_id):
    # Never use a source transaction's auto-increment ID as the client cursor.
    # Two writers can commit in a different order than they allocated IDs.
    if not SyncChange.objects.filter(
        company_id=company_id, sequence__isnull=True
    ).exists():
        return
    with transaction.atomic():
        head, _ = SyncHead.objects.select_for_update().get_or_create(
            company_id=company_id
        )
        batch = list(
            SyncChange.objects.filter(
                company_id=company_id,
                sequence__isnull=True,
            ).order_by("id")[:PUBLISH_BATCH]
        )
        for change in batch:
            head.sequence += 1
            change.sequence = head.sequence
        if batch:
            SyncChange.objects.bulk_update(batch, ["sequence"])
            head.save(update_fields=["sequence"])


def prune(company_id):
    with transaction.atomic():
        head = SyncHead.objects.select_for_update().get(company_id=company_id)
        last = (
            SyncChange.objects.filter(
                company_id=company_id,
                sequence__isnull=False,
                created_at__lt=timezone.now() - timedelta(days=RETENTION_DAYS),
            )
            .order_by("-sequence")
            .values_list("sequence", flat=True)
            .first()
        )
        if last is not None:
            SyncChange.objects.filter(
                company_id=company_id, sequence__lte=last
            ).delete()
            head.retained_after = last
            head.save(update_fields=["retained_after"])
