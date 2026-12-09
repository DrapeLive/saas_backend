from typing import ClassVar

from django.db import models


class SyncHead(models.Model):
    company = models.OneToOneField(
        "companies.Company", on_delete=models.CASCADE, primary_key=True
    )
    sequence = models.PositiveBigIntegerField(default=0)
    retained_after = models.PositiveBigIntegerField(default=0)


class SyncChange(models.Model):
    # Store only identifiers and the old/new category or agent visibility.
    # Keep tombstones even after the source record has been deleted.
    company_id = models.UUIDField()
    resource = models.CharField(max_length=24)
    object_id = models.UUIDField()
    visibility = models.UUIDField(null=True)
    sequence = models.PositiveBigIntegerField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes: ClassVar = [
            models.Index(fields=["company_id", "sequence", "id"]),
            models.Index(fields=["created_at"]),
        ]
