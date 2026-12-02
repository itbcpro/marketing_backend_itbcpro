"""Platform panel: the Stripe account wallets are paid into.

Reachable only by a platform administrator signed in with a session that completed MFA; everyone
else gets "not found". Secrets can be set or cleared here but are never returned.
"""

from __future__ import annotations

from django.conf import settings
from django.http import HttpRequest
from ninja import Router, Schema

from core.errors import NotFoundError
from crm.billing import stripe
from identity.authentication import EnrolledSessionAuth
from identity.models import User

router = Router(tags=["platform"], auth=EnrolledSessionAuth())
WEBHOOK_PATH = "/api/v1/crm-public/stripe/webhook"


class StripeSettingsOut(Schema):
    enabled: bool
    ready: bool
    publishable_key: str
    secret_key_set: bool
    webhook_secret_set: bool
    webhook_url: str
    events: list[str]


class StripeSettingsIn(Schema):
    """Fields left out are unchanged. A secret of "" removes it."""

    enabled: bool | None = None
    publishable_key: str | None = None
    secret_key: str | None = None
    webhook_secret: str | None = None


class StripeCheckOut(Schema):
    ok: bool
    code: str


def _admin(request: HttpRequest) -> User:
    user = request.auth  # type: ignore[attr-defined]
    if not isinstance(user, User) or not (user.is_superuser and user.is_active):
        raise NotFoundError("not found")
    return user


def _out() -> StripeSettingsOut:
    config, secrets = stripe.current(), stripe.secrets_set()
    return StripeSettingsOut(
        enabled=config.enabled,
        ready=config.ready,
        publishable_key=config.publishable_key,
        secret_key_set=secrets["secret_key"],
        webhook_secret_set=secrets["webhook_secret"],
        webhook_url=f"{settings.PUBLIC_BASE_URL.rstrip('/')}{WEBHOOK_PATH}",
        events=[
            "checkout.session.completed",
            "payment_intent.succeeded",
            "payment_intent.payment_failed",
        ],
    )


@router.get("/stripe", response=StripeSettingsOut, operation_id="platform_stripe_get")
def get_stripe(request: HttpRequest) -> StripeSettingsOut:
    _admin(request)
    return _out()


@router.put("/stripe", response=StripeSettingsOut, operation_id="platform_stripe_put")
def put_stripe(request: HttpRequest, payload: StripeSettingsIn) -> StripeSettingsOut:
    admin = _admin(request)
    stripe.save(admin_id=admin.pk, changes=payload.dict(exclude_none=True))
    return _out()


@router.post("/stripe/check", response=StripeCheckOut, operation_id="platform_stripe_check")
def check_stripe(request: HttpRequest) -> StripeCheckOut:
    _admin(request)
    code = stripe.check(stripe.current())
    return StripeCheckOut(ok=not code, code=code)
