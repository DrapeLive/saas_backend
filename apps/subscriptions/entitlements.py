from django.core.files.uploadedfile import UploadedFile
from django.utils import timezone
from rest_framework.exceptions import APIException

from apps.companies.models import Company
from apps.subscriptions.models import SubscriptionStatus
from apps.subscriptions.services import effective_status

GIB = 1024**3
S = SubscriptionStatus
USABLE = (S.TRIAL, S.ACTIVE, S.GRACE)


class EntitlementError(APIException):
    status_code = 403

    def __init__(self, code, message, *, metric=None, limit=None, status_code=403):
        self.status_code = status_code
        self.detail = {"code": code, "detail": message}
        if metric is not None:
            self.detail.update(metric=metric, limit=limit)


def require_company_access(company, *, write=False):
    if company.is_deleted:
        raise EntitlementError("COMPANY_UNAVAILABLE", "This company is unavailable.")
    if not company.subscription_id:
        if company.status in ("pending", "suspended") or write:
            raise EntitlementError(
                "SUBSCRIPTION_REQUIRED", "This company needs an approved subscription."
            )
        return
    state = effective_status(company.subscription)
    if state == S.SUSPENDED or (write and state not in USABLE):
        raise EntitlementError(
            "SUBSCRIPTION_INACTIVE",
            "Contact your company admin to restore subscription access.",
        )


def has_feature(company, name):
    return bool(
        company
        and company.subscription_id
        and company.subscription.is_usable
        and getattr(company.subscription.plan, name)
    )


def require_feature(company, name, label):
    if not has_feature(company, name):
        raise EntitlementError(
            "FEATURE_NOT_INCLUDED", f"{label} is unavailable on your current plan."
        )


def usage_queryset(company, metric):
    from django.db.models import Q

    from apps.agents.models import AgentCompanyMembership
    from apps.customers.models import CustomerProfile
    from apps.orders.models import Order, OrderStatus
    from apps.products.models import Product

    if metric == "agents":
        return AgentCompanyMembership.objects.filter(company=company, status="active")
    if metric == "customers":
        return CustomerProfile.objects.filter(company=company)
    if metric == "products":
        return Product.objects.filter(company=company, is_deleted=False)
    month_start = timezone.localdate().replace(day=1)
    return (
        Order.objects.filter(company=company)
        .filter(
            Q(submitted_at__date__gte=month_start)
            | Q(submitted_at__isnull=True, created_at__date__gte=month_start)
        )
        .exclude(status=OrderStatus.DRAFT)
    )


def _lock_company(company):
    return (
        Company.objects.select_for_update(of=("self",))
        .select_related("subscription__plan")
        .get(pk=company.pk)
    )


def require_capacity(company, metric):
    company = _lock_company(company)
    require_company_access(company, write=True)
    settings_field = "max_orders_per_month" if metric == "orders" else f"max_{metric}"
    limit = getattr(company.subscription.plan, settings_field)
    if limit and usage_queryset(company, metric).count() >= limit:
        raise EntitlementError(
            "PLAN_LIMIT_REACHED",
            f"Your plan limit for {metric} has been reached.",
            metric=metric,
            limit=limit,
        )


def _storage_fields(company):
    from apps.customers.models import CustomerDocument
    from apps.orders.models import OrderSignature
    from apps.payments.models import Payment
    from apps.products.models import ColorVariant

    yield company.logo
    yield from (
        row.image
        for row in ColorVariant.objects.filter(product__company=company)
        .exclude(image="")
        .only("image")
        .iterator()
    )
    yield from (
        row.file
        for row in CustomerDocument.objects.filter(customer__company=company)
        .only("file")
        .iterator()
    )
    yield from (
        row.receipt_file
        for row in Payment.objects.filter(company=company)
        .exclude(receipt_file="")
        .only("receipt_file")
        .iterator()
    )
    yield from (
        row.signature_image
        for row in OrderSignature.objects.filter(order__company=company)
        .only("signature_image")
        .iterator()
    )


def _file_size(field):
    if not field:
        return 0
    try:
        return field.size
    except FileNotFoundError:
        return 0
    except Exception as error:
        if getattr(error, "response", {}).get("Error", {}).get("Code") in (
            "404",
            "NoSuchKey",
            "NotFound",
        ):
            return 0
        raise


def storage_bytes(company):
    return sum(_file_size(field) for field in _storage_fields(company))


def _uploads(data):
    if isinstance(data, UploadedFile):
        yield data
    elif isinstance(data, dict):
        for value in data.values():
            yield from _uploads(value)
    elif isinstance(data, (list, tuple)):
        for value in data:
            yield from _uploads(value)


def require_upload_capacity(company, data, *, replaced=None):
    uploads = list(_uploads(data))
    if not uploads:
        return
    company = _lock_company(company)
    if not company.subscription_id:
        raise EntitlementError(
            "SUBSCRIPTION_REQUIRED", "A plan is required before uploading files."
        )
    limit = company.subscription.plan.storage_gb
    if not limit:
        return
    try:
        if replaced and replaced.instance.pk:
            name = replaced.field.name
            current = (
                type(replaced.instance).objects.only(name).get(pk=replaced.instance.pk)
            )
            replaced = getattr(current, name)
        used = storage_bytes(company) - _file_size(replaced)
    except Exception as error:
        raise EntitlementError(
            "STORAGE_USAGE_UNAVAILABLE",
            "Storage usage could not be checked. Try again.",
            status_code=503,
        ) from error
    if used + sum(upload.size for upload in uploads) > limit * GIB:
        raise EntitlementError(
            "PLAN_LIMIT_REACHED",
            "Your plan storage limit has been reached.",
            metric="storage",
            limit=limit,
        )


def live_usage(subscription):
    company = getattr(subscription, "company", None)
    if company is None:
        return []
    plan = subscription.plan
    usage = [
        {
            "metric": metric,
            "used": usage_queryset(company, metric).count(),
            "limit": getattr(plan, field),
        }
        for metric, field in [
            ("agents", "max_agents"),
            ("customers", "max_customers"),
            ("products", "max_products"),
            ("orders", "max_orders_per_month"),
        ]
    ]
    try:
        used_gib = round(storage_bytes(company) / GIB, 4)
    except Exception:
        used_gib = None
    usage.append({"metric": "storage", "used": used_gib, "limit": plan.storage_gb})
    return usage
