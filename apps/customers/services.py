import json
import re
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from django.conf import settings

from apps.customers.models import GstStatus
from apps.subscriptions.entitlements import EntitlementError


def lookup_gstin(gstin):
    gstin = gstin.strip().upper()
    if not re.fullmatch(r"[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][A-Z0-9]Z[A-Z0-9]", gstin):
        raise EntitlementError("GST_INVALID", "Enter a valid GSTIN.", status_code=400)
    if not settings.GSTIN_API_KEY:
        raise EntitlementError(
            "GST_UNAVAILABLE", "GST verification is not configured.", status_code=503
        )
    request = Request(
        f"https://www.gstinapi.in/v1/gstin/{gstin}",
        headers={"Accept": "application/json", "x-api-key": settings.GSTIN_API_KEY},
    )
    try:
        with urlopen(request, timeout=8) as response:
            body = json.load(response)
    except HTTPError as error:
        if error.code in (400, 404, 422):
            raise EntitlementError(
                "GST_NOT_FOUND", "No GST details were found.", status_code=404
            ) from error
        raise EntitlementError(
            "GST_UNAVAILABLE",
            "GST verification is unavailable. Try again later.",
            status_code=503,
        ) from error
    except (URLError, TimeoutError, ValueError) as error:
        raise EntitlementError(
            "GST_UNAVAILABLE",
            "GST verification is unavailable. Try again later.",
            status_code=503,
        ) from error
    if (
        not isinstance(body, dict)
        or body.get("success") is not True
        or not isinstance(body.get("data"), dict)
    ):
        raise EntitlementError(
            "GST_NOT_FOUND", "No GST details were found.", status_code=404
        )
    return body


def verify_gstin(gstin, *, strict=False):
    try:
        data = lookup_gstin(gstin)["data"]
    except EntitlementError:
        if strict:
            raise
        return {"valid": False, "status": GstStatus.UNVERIFIED}
    status = str(data.get("sts") or data.get("status") or "").lower()
    return {
        "valid": status == "active",
        "legal_name": data.get("lgnm") or data.get("legal_name") or "",
        "status": GstStatus.ACTIVE if status == "active" else GstStatus.UNVERIFIED,
        "type": data.get("dty") or data.get("taxpayer_type") or "",
        "message": "",
    }
