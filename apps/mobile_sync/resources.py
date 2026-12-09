from datetime import timedelta
from decimal import Decimal
from functools import cached_property

from django.db.models import DecimalField, Q, Sum, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from apps.accounts.models import RoleType, SubAdminProfile
from apps.agents.serializers import AgentMembershipSerializer
from apps.agents.views import AgentMembershipViewSet
from apps.customers.models import CustomerProfile
from apps.customers.serializers import CustomerSerializer
from apps.orders.models import Order
from apps.orders.serializers import OrderDetailSerializer, OrderListSerializer
from apps.products.models import Category, Product, SizeChart
from apps.products.serializers import (
    CategorySerializer,
    ProductDetailSerializer,
    SizeChartSerializer,
)
from apps.sub_admin.serializers import SubAdminDetailSerializer
from apps.sub_admin.services import (
    get_effective_permission_map,
    get_subadmin_restricted_agent_ids,
    get_subadmin_restricted_category_ids,
)

from .media import prepare_media

ORDER_DAYS = 90
TERMINAL = ("delivered", "cancelled")
RESOURCES = (
    "categories",
    "size_charts",
    "products",
    "customers",
    "orders",
    "agents",
    "subadmins",
)


class Scope:
    def __init__(self, request):
        self.request = request
        self.company = request.company
        self.user = request.user
        self.role = request.user.role
        permissions = (
            get_effective_permission_map(self.user)
            if self.role == RoleType.SUB_ADMIN
            else []
        )
        self.modules = {rule["module"] for rule in permissions if rule["can_view"]}
        self.agents = (
            get_subadmin_restricted_agent_ids(self.user)
            if self.role == RoleType.SUB_ADMIN
            else set()
        )
        self.categories = (
            get_subadmin_restricted_category_ids(self.user)
            if self.role == RoleType.SUB_ADMIN
            else set()
        )
        profile = (
            getattr(self.user, "agent_profile", None)
            if self.role == RoleType.AGENT
            else None
        )
        self.agent_id = profile.pk if profile else None

    @cached_property
    def kinds(self):
        visible = []
        for resource in RESOURCES:
            if resource == "subadmins" and self.role != RoleType.ADMIN:
                continue
            if resource == "agents" and self.role == RoleType.AGENT:
                continue
            if resource == "size_charts" and self.categories:
                # The current size chart list has no category scope. Keep those
                # subadmins on the existing API rather than replicating every chart.
                continue
            module = (
                "products" if resource in ("categories", "size_charts") else resource
            )
            if self.role == RoleType.SUB_ADMIN and module not in self.modules:
                continue
            visible.append(resource)
        return visible

    @staticmethod
    def key_field(resource):
        return "user_id" if resource == "subadmins" else "pk"

    def permits_change(self, change):
        if change.resource not in self.kinds:
            return False
        if self.role == RoleType.AGENT and change.resource == "orders":
            return self.agent_id is not None and change.visibility == self.agent_id
        if self.agents and change.resource in ("orders", "agents", "customers"):
            return change.visibility in self.agents
        if self.categories and change.resource in ("products", "categories"):
            return change.visibility in self.categories
        return True

    def queryset(self, resource):
        if resource == "products":
            rows = (
                Product.objects.filter(company=self.company, is_deleted=False)
                .select_related("category", "size_chart")
                .prefetch_related("color_variants__sizes")
            )
            return (
                rows.filter(category_id__in=self.categories)
                if self.categories
                else rows
            )
        if resource == "categories":
            rows = Category.objects.filter(company=self.company, is_deleted=False)
            return rows.filter(pk__in=self.categories) if self.categories else rows
        if resource == "size_charts":
            return SizeChart.objects.filter(company=self.company)
        if resource == "customers":
            rows = (
                CustomerProfile.objects.filter(company=self.company)
                .select_related("assigned_agent__user", "user")
                .prefetch_related("documents")
                .annotate(
                    computed_total_outstanding=Coalesce(
                        Sum(
                            "invoices__amount_due",
                            filter=Q(invoices__status__in=("issued", "partial"))
                            & ~Q(invoices__invoice_type="purchase_order"),
                        ),
                        Value(Decimal("0.00")),
                        output_field=DecimalField(),
                    )
                )
            )
            return (
                rows.filter(assigned_agent_id__in=self.agents) if self.agents else rows
            )
        if resource == "orders":
            cutoff = timezone.now() - timedelta(days=ORDER_DAYS)
            rows = (
                Order.objects.filter(company=self.company)
                .exclude(status="draft")
                .filter(
                    ~Q(status__in=TERMINAL)
                    | Q(status="delivered", delivered_at__gte=cutoff)
                    | Q(status="cancelled", cancelled_at__gte=cutoff)
                    | Q(
                        status="delivered",
                        delivered_at__isnull=True,
                        updated_at__gte=cutoff,
                    )
                    | Q(
                        status="cancelled",
                        cancelled_at__isnull=True,
                        updated_at__gte=cutoff,
                    )
                )
                .select_related("customer", "agent__user", "approved_by", "company")
                .prefetch_related(
                    "items__variant_size__color_variant__product__size_chart",
                    "status_history",
                    "signature",
                    "invoices",
                )
            )
            if self.role == RoleType.AGENT:
                return (
                    rows.filter(agent_id=self.agent_id)
                    if self.agent_id
                    else rows.none()
                )
            return rows.filter(agent_id__in=self.agents) if self.agents else rows
        if resource == "agents":
            rows = (
                AgentMembershipViewSet()
                .get_queryset()
                .filter(company=self.company)
                .annotate(**AgentMembershipViewSet._agent_stats_annotations())
            )
            return rows.filter(agent_id__in=self.agents) if self.agents else rows
        if resource == "subadmins":
            return (
                SubAdminProfile.objects.filter(
                    user__company=self.company, user__role="subadmin"
                )
                .select_related("user", "role_template")
                .prefetch_related(
                    "module_permissions",
                    "role_template__module_permissions",
                    "restricted_agents",
                    "restricted_categories",
                )
            )
        raise ValueError(resource)

    def entry(self, resource, obj):
        serializer = {
            "categories": CategorySerializer,
            "size_charts": SizeChartSerializer,
            "products": ProductDetailSerializer,
            "customers": CustomerSerializer,
            "orders": OrderDetailSerializer,
            "agents": AgentMembershipSerializer,
            "subadmins": SubAdminDetailSerializer,
        }[resource]
        context = {
            "request": self.request,
            "company": self.company,
            "mobile_sync": True,
        }
        detail = dict(serializer(obj, context=context).data)
        summary = (
            dict(OrderListSerializer(obj, context=context).data)
            if resource == "orders"
            else None
        )
        prepare_media(self, resource, obj, detail, summary)
        expiry = None
        if resource == "orders" and obj.status in TERMINAL:
            ended = obj.delivered_at if obj.status == "delivered" else obj.cancelled_at
            expiry = (ended or obj.updated_at) + timedelta(days=ORDER_DAYS)
        return {
            "resource": resource,
            "id": str(getattr(obj, self.key_field(resource))),
            "data": detail,
            **({"summary": summary} if summary is not None else {}),
            **({"expires_at": expiry.isoformat()} if expiry else {}),
        }
