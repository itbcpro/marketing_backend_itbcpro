"""The images recipients' mail programs load from signatures."""

from __future__ import annotations

from django.http import HttpRequest, HttpResponse
from ninja import Router
from ninja.throttling import BaseThrottle

from crm.common.throttles import PublicLinkThrottle
from crm.templates import signature_images

router = Router(tags=["crm-public"], auth=None)
THROTTLE: list[BaseThrottle] = [PublicLinkThrottle("600/m")]


@router.get(
    "/signature-images/{token}",
    throttle=THROTTLE,
    operation_id="crm_public_signature_image",
    include_in_schema=False,
)
def signature_image(request: HttpRequest, token: str) -> HttpResponse:
    content, content_type = signature_images.read(token)
    response = HttpResponse(content, content_type=content_type)
    response["Cache-Control"] = "public, max-age=604800"
    response["X-Content-Type-Options"] = "nosniff"
    return response
