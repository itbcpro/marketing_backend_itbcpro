"""Stripe's webhook. The Stripe-Signature header, checked with the platform's secret, is the
only credential."""

from __future__ import annotations

from django.http import HttpRequest
from ninja import Router, Status
from ninja.throttling import BaseThrottle

from core.errors import PermissionDeniedError
from crm.billing import payments, stripe
from crm.common.throttles import WebhookThrottle

router = Router(tags=["crm-public"], auth=None)
THROTTLE: list[BaseThrottle] = [WebhookThrottle("600/m")]
SIGNATURE_HEADER = "Stripe-Signature"


@router.post(
    "/stripe/webhook",
    response={200: None},
    throttle=THROTTLE,
    operation_id="crm_public_stripe_webhook",
)
def receive(request: HttpRequest) -> Status[None]:
    try:
        payments.handle_event(request.body, request.headers.get(SIGNATURE_HEADER, ""))
    except stripe.StripeError as exc:
        raise PermissionDeniedError("bad signature") from exc
    return Status(200, None)
