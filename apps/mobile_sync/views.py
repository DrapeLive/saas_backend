import base64
import json
from collections import defaultdict
from datetime import timedelta
from hashlib import sha256
from uuid import UUID

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.db import connection
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.gzip import gzip_page
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from rest_framework.views import APIView

from apps.accounts.authentication import CustomJWTAuthentication
from apps.accounts.models import RoleType

from .journal import publish
from .media import resolve_media
from .models import SyncChange, SyncHead
from .resources import Scope

PAGE_SIZE = 60
LEASE_DAYS = 7


def cipher():
    digest = sha256(f"lable:mobile:v1:{settings.SECRET_KEY}".encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encode(state):
    return cipher().encrypt(json.dumps(state, separators=(",", ":")).encode()).decode()


def decode(raw):
    try:
        return json.loads(cipher().decrypt(raw.encode(), ttl=32 * 86400))
    except (InvalidToken, ValueError, TypeError):
        return {}


def fingerprint(scope):
    definition = [
        scope.user.pk,
        scope.company.pk,
        scope.role,
        scope.agent_id,
        scope.kinds,
        sorted(scope.agents),
        sorted(scope.categories),
    ]
    return sha256(json.dumps(definition, default=str).encode()).hexdigest()


def state_response(scope, **data):
    now = timezone.now()
    return Response(
        {
            "server_time": now.isoformat(),
            "offline_read_until": (now + timedelta(days=LEASE_DAYS)).isoformat(),
            "resources": scope.kinds,
            "company_id": str(scope.company.pk),
            "role": scope.role,
            **data,
        },
        headers={"Cache-Control": "private, no-store"},
    )


class SyncView(APIView):
    authentication_classes = (CustomJWTAuthentication,)
    permission_classes = (IsAuthenticated,)

    def scope(self, request):
        if not settings.MOBILE_SYNC_ENABLED or (
            connection.vendor != "postgresql" and not settings.TESTING
        ):
            raise NotFound()
        if not request.company or request.user.role not in (
            RoleType.ADMIN,
            RoleType.SUB_ADMIN,
            RoleType.AGENT,
        ):
            raise PermissionDenied("Select a company to sync.")
        if request.company.status == "pending":
            raise PermissionDenied("Company approval is pending.")
        if request.user.role == RoleType.AGENT and not getattr(
            request.user, "agent_profile", None
        ):
            raise PermissionDenied("An active agent membership is required.")
        return Scope(request)


@method_decorator(gzip_page, name="dispatch")
class BootstrapView(SyncView):
    def get(self, request):
        scope = self.scope(request)
        identity = fingerprint(scope)
        cursor = request.query_params.get("cursor")
        if cursor:
            state = decode(cursor)
            if state.get("scope") != identity or state.get("phase") != "bootstrap":
                return state_response(scope, reset_required=True)
        else:
            publish(scope.company.pk)
            sequence = (
                SyncHead.objects.filter(company=scope.company)
                .values_list("sequence", flat=True)
                .first()
                or 0
            )
            state = {
                "scope": identity,
                "phase": "bootstrap",
                "seq": sequence,
                "kind": 0,
                "after": None,
            }

        entries = []
        for index in range(state["kind"], len(scope.kinds)):
            resource = scope.kinds[index]
            key = scope.key_field(resource)
            qs = scope.queryset(resource).order_by(key)
            if state["after"]:
                qs = qs.filter(**{f"{key}__gt": UUID(state["after"])})
            remaining = PAGE_SIZE - len(entries)
            records = list(qs[: remaining + 1])
            entries.extend(scope.entry(resource, row) for row in records[:remaining])
            if len(records) > remaining:
                state.update(
                    kind=index,
                    after=str(getattr(records[remaining - 1], key))
                    if remaining
                    else state["after"],
                )
                return state_response(scope, records=entries, next_cursor=encode(state))
            state["after"] = None
            if len(entries) == PAGE_SIZE and index + 1 < len(scope.kinds):
                state["kind"] = index + 1
                return state_response(scope, records=entries, next_cursor=encode(state))
        return state_response(
            scope,
            records=entries,
            cursor=encode(
                {
                    "scope": identity,
                    "phase": "changes",
                    "seq": state["seq"],
                }
            ),
        )


@method_decorator(gzip_page, name="dispatch")
class ChangesView(SyncView):
    def get(self, request):
        scope = self.scope(request)
        identity = fingerprint(scope)
        state = decode(request.query_params.get("cursor", ""))
        if state.get("scope") != identity or state.get("phase") != "changes":
            return state_response(scope, reset_required=True)

        publish(scope.company.pk)
        head = SyncHead.objects.filter(company=scope.company).first()
        after = state["seq"]
        if head and after < head.retained_after:
            return state_response(scope, reset_required=True)
        target = state.get("target", head.sequence if head else 0)
        changes = list(
            SyncChange.objects.filter(
                company_id=scope.company.pk,
                sequence__gt=after,
                sequence__lte=target,
            ).order_by("sequence")[: PAGE_SIZE + 1]
        )
        more = len(changes) > PAGE_SIZE
        rows = defaultdict(set)
        for change in changes[:PAGE_SIZE]:
            if scope.permits_change(change):
                rows[change.resource].add(change.object_id)
        entries, removed = [], []
        for resource, ids in rows.items():
            key = scope.key_field(resource)
            for row in scope.queryset(resource).filter(**{f"{key}__in": ids}):
                entries.append(scope.entry(resource, row))
                ids.remove(getattr(row, key))
            removed.extend({"resource": resource, "id": str(pk)} for pk in sorted(ids))
        cursor = {"scope": identity, "phase": "changes", "seq": target}
        if more:
            cursor.update(seq=changes[PAGE_SIZE - 1].sequence, target=target)
        return state_response(
            scope,
            records=entries,
            removed=removed,
            cursor=encode(cursor),
            has_more=more,
        )


class MediaRateThrottle(UserRateThrottle):
    scope = "mobile_media"
    rate = "240/minute"


class MediaView(SyncView):
    throttle_classes = () if settings.TESTING else (MediaRateThrottle,)

    def get(self, request, token):
        scope = self.scope(request)
        result = resolve_media(
            scope, token, request.query_params.get("size") == "thumb"
        )
        if result is None:
            return Response(
                status=202,
                headers={"Retry-After": "15", "Cache-Control": "private, no-store"},
            )
        result["Cache-Control"] = "private, no-store"
        return result
