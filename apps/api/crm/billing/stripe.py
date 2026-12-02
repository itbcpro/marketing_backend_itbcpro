"""The platform's Stripe account: its keys (sealed, from the platform panel) and the few API calls
the wallet needs. Plain HTTPS with form bodies, no SDK; tests replace :func:`client`.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx
from django.conf import settings
from django.db import transaction

from audit.actors import Actor
from audit.services import record_event
from core import vault
from core.errors import ValidationFailedError
from crm.billing.models import PlatformStripeSettings

API = "https://api.stripe.com/v1"
TIMEOUT_SECONDS = 20
KEY_LIMIT = 300
SECRET_PREFIXES = ("sk_", "rk_")
PUBLISHABLE_PREFIX = "pk_"
WEBHOOK_PREFIX = "whsec_"
SERVER_ERROR = 500
TOO_MANY = 429
BAD_REQUEST = 400
MICROS_PER_CENT = 10_000


@dataclass(frozen=True)
class StripeConfig:
    enabled: bool
    publishable_key: str
    secret_key: str
    webhook_secret: str

    @property
    def ready(self) -> bool:
        return self.enabled and bool(self.secret_key and self.webhook_secret)


class StripeError(Exception):
    """Stripe refused or could not be reached. ``code`` is safe to show; never the raw message."""

    def __init__(
        self, code: str, *, retryable: bool = False, payment_intent: object = None
    ) -> None:
        super().__init__(code)
        self.code = code
        self.retryable = retryable
        self.payment_intent = payment_intent


def client() -> httpx.Client:
    return httpx.Client(timeout=TIMEOUT_SECONDS, follow_redirects=False)


# ---- settings ---------------------------------------------------------------------------------


def _aad(row: PlatformStripeSettings) -> bytes:
    return f"crm.billing.stripe:{row.pk}:secrets".encode()


def _row() -> PlatformStripeSettings | None:
    return PlatformStripeSettings.objects.order_by("created_at").first()


def _open(row: PlatformStripeSettings) -> dict[str, str]:
    if not bytes(row.secrets_ciphertext):
        return {}
    sealed = vault.SealedSecret(
        ciphertext=bytes(row.secrets_ciphertext),
        nonce=bytes(row.secrets_nonce),
        wrapped_key=bytes(row.secrets_wrapped_key),
        wrapped_key_nonce=bytes(row.secrets_wrapped_key_nonce),
        key_version=row.secrets_key_version,
    )
    data = json.loads(vault.open_secret(sealed, aad=_aad(row)))
    return {k: str(v) for k, v in data.items() if v}


def _seal(row: PlatformStripeSettings, secrets: dict[str, str]) -> None:
    kept = {k: v for k, v in secrets.items() if v}
    if not kept:
        row.secrets_ciphertext = row.secrets_nonce = b""
        row.secrets_wrapped_key = row.secrets_wrapped_key_nonce = b""
        row.secrets_key_version = ""
        return
    sealed = vault.seal(json.dumps(kept).encode(), aad=_aad(row))
    row.secrets_ciphertext = sealed.ciphertext
    row.secrets_nonce = sealed.nonce
    row.secrets_wrapped_key = sealed.wrapped_key
    row.secrets_wrapped_key_nonce = sealed.wrapped_key_nonce
    row.secrets_key_version = sealed.key_version


def current() -> StripeConfig:
    row = _row()
    if row is None:
        return StripeConfig(False, "", "", "")
    secrets = _open(row)
    return StripeConfig(
        enabled=row.enabled,
        publishable_key=row.publishable_key,
        secret_key=secrets.get("secret_key", ""),
        webhook_secret=secrets.get("webhook_secret", ""),
    )


def secrets_set() -> dict[str, bool]:
    row = _row()
    secrets = _open(row) if row else {}
    return {"secret_key": "secret_key" in secrets, "webhook_secret": "webhook_secret" in secrets}


def _check_prefix(
    errors: dict[str, str], field: str, value: str, prefixes: tuple[str, ...]
) -> None:
    if value and (len(value) > KEY_LIMIT or not value.startswith(prefixes)):
        errors[field] = "invalid_key"


def save(*, admin_id: uuid.UUID, changes: dict[str, Any]) -> None:
    """Apply the fields given. A secret of None is kept; "" removes it."""
    errors: dict[str, str] = {}
    publishable = changes.get("publishable_key")
    if publishable is not None:
        _check_prefix(errors, "publishable_key", str(publishable).strip(), (PUBLISHABLE_PREFIX,))
    for field, prefixes in (("secret_key", SECRET_PREFIXES), ("webhook_secret", (WEBHOOK_PREFIX,))):
        if changes.get(field) is not None:
            _check_prefix(errors, field, str(changes[field]).strip(), prefixes)
    if errors:
        raise ValidationFailedError("invalid stripe settings", errors=errors)
    with transaction.atomic():
        row = PlatformStripeSettings.objects.select_for_update().order_by("created_at").first()
        row = row or PlatformStripeSettings()
        touched: list[str] = []
        if changes.get("enabled") is not None:
            row.enabled = bool(changes["enabled"])
            touched.append("enabled")
        if publishable is not None:
            row.publishable_key = str(publishable).strip()
            touched.append("publishable_key")
        secrets = _open(row)
        for field in ("secret_key", "webhook_secret"):
            if changes.get(field) is not None:
                secrets[field] = str(changes[field]).strip()
                touched.append(field)
        _seal(row, secrets)
        row.updated_by_id = admin_id
        row.save()
        record_event(
            action="platform.stripe_updated",
            actor=Actor.human(admin_id),
            target_type="platform_stripe_settings",
            target_id=row.pk,
            after={"fields": sorted(touched)},
        )


# ---- API calls --------------------------------------------------------------------------------


def to_cents(micros: int) -> int:
    return micros // MICROS_PER_CENT


def _flatten(data: dict[str, Any], prefix: str = "") -> list[tuple[str, str]]:
    """Stripe's form encoding: nested keys as a[b][c], lists as a[0]."""
    out: list[tuple[str, str]] = []
    for key, value in data.items():
        name = f"{prefix}[{key}]" if prefix else key
        if isinstance(value, dict):
            out.extend(_flatten(value, name))
        elif isinstance(value, list):
            for index, item in enumerate(value):
                if isinstance(item, dict):
                    out.extend(_flatten(item, f"{name}[{index}]"))
                else:
                    out.append((f"{name}[{index}]", str(item)))
        elif isinstance(value, bool):
            out.append((name, "true" if value else "false"))
        elif value is not None:
            out.append((name, str(value)))
    return out


def _call(
    config: StripeConfig,
    method: str,
    path: str,
    data: dict[str, Any] | None = None,
    *,
    idempotency_key: str = "",
) -> dict[str, Any]:
    if not config.secret_key:
        raise StripeError("stripe_not_configured")
    headers = {"Authorization": f"Bearer {config.secret_key}"}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    pairs = _flatten(data or {})
    try:
        with client() as http:
            if method == "POST":
                headers["Content-Type"] = "application/x-www-form-urlencoded"
                response = http.post(f"{API}{path}", headers=headers, content=urlencode(pairs))
            else:
                response = http.get(f"{API}{path}?{urlencode(pairs)}", headers=headers)
    except httpx.HTTPError as exc:
        raise StripeError("stripe_unreachable", retryable=True) from exc
    if response.status_code in (401, 403):
        raise StripeError("stripe_unauthorised")
    body: dict[str, Any] = response.json() if response.content else {}
    if response.status_code >= SERVER_ERROR or response.status_code == TOO_MANY:
        raise StripeError("stripe_unreachable", retryable=True)
    if response.status_code >= BAD_REQUEST:
        error = body.get("error") or {}
        code = str(error.get("decline_code") or error.get("code") or "card_declined")
        # A failed off-session charge still returns the payment intent; keep it for the record.
        raise StripeError(code[:60], payment_intent=error.get("payment_intent"))
    return body


def check(config: StripeConfig) -> str:
    """Empty when the secret key works, otherwise a problem code."""
    try:
        _call(config, "GET", "/balance")
    except StripeError as exc:
        return exc.code
    return ""


def create_customer(config: StripeConfig, *, name: str, organization_id: str) -> str:
    body = _call(
        config,
        "POST",
        "/customers",
        {"name": name[:200], "metadata": {"organization_id": organization_id}},
        idempotency_key=f"customer:{organization_id}",
    )
    return str(body["id"])


def create_checkout(
    config: StripeConfig,
    *,
    customer: str,
    amount_micros: int,
    currency: str,
    product_name: str,
    success_url: str,
    cancel_url: str,
    metadata: dict[str, str],
) -> tuple[str, str]:
    """A hosted payment page for one top-up that also saves the card for later. (id, url)."""
    body = _call(
        config,
        "POST",
        "/checkout/sessions",
        {
            "mode": "payment",
            "customer": customer,
            "success_url": success_url,
            "cancel_url": cancel_url,
            "metadata": metadata,
            "line_items": [
                {
                    "quantity": 1,
                    "price_data": {
                        "currency": currency.lower(),
                        "unit_amount": to_cents(amount_micros),
                        "product_data": {"name": product_name},
                    },
                }
            ],
            "payment_intent_data": {"setup_future_usage": "off_session", "metadata": metadata},
        },
    )
    return str(body["id"]), str(body["url"])


def payment_method_of(config: StripeConfig, payment_intent_id: str) -> dict[str, str]:
    """The card a payment intent was paid with: id, brand and last four digits."""
    body = _call(
        config, "GET", f"/payment_intents/{payment_intent_id}", {"expand": ["payment_method"]}
    )
    method = body.get("payment_method") or {}
    card = method.get("card") or {} if isinstance(method, dict) else {}
    return {
        "id": str(method.get("id", "")) if isinstance(method, dict) else str(method),
        "brand": str(card.get("brand", "")),
        "last4": str(card.get("last4", "")),
    }


def charge_saved_card(
    config: StripeConfig,
    *,
    customer: str,
    payment_method: str,
    amount_micros: int,
    currency: str,
    metadata: dict[str, str],
    idempotency_key: str,
) -> dict[str, Any]:
    """Charge the saved card without the customer present. Returns the payment intent."""
    return _call(
        config,
        "POST",
        "/payment_intents",
        {
            "amount": to_cents(amount_micros),
            "currency": currency.lower(),
            "customer": customer,
            "payment_method": payment_method,
            "off_session": True,
            "confirm": True,
            "metadata": metadata,
        },
        idempotency_key=idempotency_key,
    )


def verify(body: bytes, header: str, secret: str) -> dict[str, Any]:
    """Check a webhook's Stripe-Signature header and return the event. Raises StripeError."""
    try:
        parts = dict(item.split("=", 1) for item in header.split(",") if "=" in item)
        stamp = int(parts["t"])
        given = [v for k, v in (i.split("=", 1) for i in header.split(",")) if k == "v1"]
    except (KeyError, ValueError) as exc:
        raise StripeError("bad_signature") from exc
    if abs(time.time() - stamp) > settings.CRM_WEBHOOK_TOLERANCE_SECONDS:
        raise StripeError("bad_signature")
    expected = hmac.new(secret.encode(), f"{stamp}.".encode() + body, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, g) for g in given):
        raise StripeError("bad_signature")
    try:
        return dict(json.loads(body))
    except ValueError as exc:
        raise StripeError("bad_payload") from exc
