from uuid import UUID

from rest_framework.exceptions import AuthenticationFailed
from rest_framework.permissions import SAFE_METHODS
from rest_framework_simplejwt.authentication import JWTAuthentication

from apps.accounts.models import RoleType


class CustomJWTAuthentication(JWTAuthentication):
    def get_user(self, validated_token):
        user = super().get_user(validated_token)
        if not user.is_active:
            raise AuthenticationFailed("User account is disabled.")
        return user

    def authenticate(self, request):
        result = super().authenticate(request)
        if result is None:
            return None

        from apps.agents.models import AgentCompanyMembership
        from apps.companies.models import Company
        from apps.subscriptions.entitlements import require_company_access

        user, validated_token = result
        company_id = user.company_id
        route = getattr(request, "resolver_match", None)
        url_name = route.url_name if route else ""
        unscoped = url_name.startswith(("auth-", "fcm-device-", "my-subscription"))
        if user.role == RoleType.AGENT:
            company_id = validated_token.get("company_id") or request.headers.get(
                "X-Company-Id"
            )
            if company_id:
                try:
                    company_id = UUID(str(company_id))
                except ValueError as error:
                    raise AuthenticationFailed("Invalid company context.") from error
            if (
                company_id
                and not AgentCompanyMembership.objects.filter(
                    agent__user=user,
                    company_id=company_id,
                    status="active",
                ).exists()
            ):
                if not unscoped:
                    raise AuthenticationFailed(
                        "Your company membership is no longer active."
                    )
                company_id = None

        request.company = (
            Company.objects.select_related("subscription__plan")
            .filter(pk=company_id)
            .first()
            if company_id
            else None
        )
        if request.company and user.role != RoleType.SUPER_ADMIN and not unscoped:
            require_company_access(
                request.company, write=request.method not in SAFE_METHODS
            )
        request.jwt_token = validated_token
        return result
