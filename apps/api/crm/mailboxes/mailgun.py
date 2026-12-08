"""Mailgun as the platform's own sender, set up in the platform panel.

When a workspace has no mailbox of its own (or its mailbox is broken), mail written in the CRM goes
out through this Mailgun account. The API key is sealed by the vault and never returned; the API
host is one of Mailgun's two regions, never an address someone typed, so the key cannot be sent
elsewhere.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Any

import httpx
from django.db import transaction

from audit.actors import Actor
from audit.services import record_event
from core import vault
from core.errors import ValidationFailedError
from crm.common.normalize import InvalidValueError, normalise_email
from crm.mailboxes import http
from crm.mailboxes.models import PlatformMailgunSettings

REGIONS = {"us": "https://api.mailgun.net", "eu": "https://api.eu.mailgun.net"}
DOMAIN_PATTERN = re.compile(r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
NAME_LIMIT = 100
KEY_LIMIT = 200
SERVER_ERROR = 500
TOO_MANY = 429


@dataclass(frozen=True)
class MailgunConfig:
    enabled: bool
    region: str
    domain: str
    from_email: str
    from_name: str
    api_key: str

    @property
    def ready(self) -> bool:
        return self.enabled and bool(self.api_key and self.domain and self.from_email)

    @property
    def endpoint(self) -> str:
        return f"{REGIONS[self.region]}/v3/{self.domain}/messages.mime"


class MailgunError(Exception):
    """Mailgun refused or could not be reached. ``retryable`` says whether to try again later."""

    def __init__(self, code: str, *, retryable: bool) -> None:
        super().__init__(code)
        self.code = code
        self.retryable = retryable


def _aad(row: PlatformMailgunSettings, field: str = "api_key") -> bytes:
    return f"crm.mailbox.mailgun:{row.pk}:{field}".encode()


def _row() -> PlatformMailgunSettings | None:
    return PlatformMailgunSettings.objects.order_by("created_at").first()


def _open_field(row: PlatformMailgunSettings, field: str) -> str:
    if not bytes(getattr(row, f"{field}_ciphertext")):
        return ""
    sealed = vault.SealedSecret(
        ciphertext=bytes(getattr(row, f"{field}_ciphertext")),
        nonce=bytes(getattr(row, f"{field}_nonce")),
        wrapped_key=bytes(getattr(row, f"{field}_wrapped_key")),
        wrapped_key_nonce=bytes(getattr(row, f"{field}_wrapped_key_nonce")),
        key_version=getattr(row, f"{field}_key_version"),
    )
    return vault.open_secret(sealed, aad=_aad(row, field)).decode()


def _seal_field(row: PlatformMailgunSettings, field: str, value: str) -> None:
    if not value:
        for part in ("ciphertext", "nonce", "wrapped_key", "wrapped_key_nonce"):
            setattr(row, f"{field}_{part}", b"")
        setattr(row, f"{field}_key_version", "")
        return
    sealed = vault.seal(value.encode(), aad=_aad(row, field))
    setattr(row, f"{field}_ciphertext", sealed.ciphertext)
    setattr(row, f"{field}_nonce", sealed.nonce)
    setattr(row, f"{field}_wrapped_key", sealed.wrapped_key)
    setattr(row, f"{field}_wrapped_key_nonce", sealed.wrapped_key_nonce)
    setattr(row, f"{field}_key_version", sealed.key_version)


def _open_key(row: PlatformMailgunSettings) -> str:
    return _open_field(row, "api_key")


def _seal_key(row: PlatformMailgunSettings, value: str) -> None:
    _seal_field(row, "api_key", value)


def webhook_key() -> str:
    """The key Mailgun signs its event webhooks with ("" when not saved)."""
    row = _row()
    return _open_field(row, "webhook_key") if row else ""


def current() -> MailgunConfig:
    row = _row()
    if row is None:
        return MailgunConfig(False, "us", "", "", "", "")
    return MailgunConfig(
        enabled=row.enabled,
        region=row.region,
        domain=row.domain,
        from_email=row.from_email,
        from_name=row.from_name,
        api_key=_open_key(row),
    )


def key_is_set() -> bool:
    row = _row()
    return row is not None and bool(bytes(row.api_key_ciphertext))


def _sender(raw: str, domain: str) -> tuple[str, str]:
    """The cleaned sender address and a problem code ("" when fine).

    The sender must belong to the Mailgun domain (or the domain it is a subdomain of), otherwise
    receivers fail the message on SPF and DMARC.
    """
    text = raw.strip()
    if not text:
        return "", ""
    try:
        address = normalise_email(text)
    except InvalidValueError:
        return "", "invalid_email"
    host = address.rsplit("@", 1)[-1]
    if domain and not (host == domain or domain.endswith(f".{host}")):
        return address, "domain_mismatch"
    return address, ""


def _clean(changes: dict[str, Any], domain_now: str) -> dict[str, Any]:
    errors: dict[str, str] = {}
    out: dict[str, Any] = {}
    if changes.get("region") is not None:
        if changes["region"] not in REGIONS:
            errors["region"] = "invalid_value"
        out["region"] = changes["region"]
    if changes.get("domain") is not None:
        domain = str(changes["domain"]).strip().lower().rstrip(".")
        if domain and not DOMAIN_PATTERN.match(domain):
            errors["domain"] = "invalid_domain"
        out["domain"] = domain
    if changes.get("from_name") is not None:
        out["from_name"] = " ".join(str(changes["from_name"]).split())[:NAME_LIMIT]
    if changes.get("enabled") is not None:
        out["enabled"] = bool(changes["enabled"])
    if changes.get("from_email") is not None:
        address, problem = _sender(str(changes["from_email"]), out.get("domain", domain_now))
        if problem:
            errors["from_email"] = problem
        out["from_email"] = address
    if errors:
        raise ValidationFailedError("invalid mailgun settings", errors=errors)
    return out


def save(*, admin_id: uuid.UUID, changes: dict[str, Any]) -> None:
    """Apply the fields given. An API key of None is kept; "" removes it."""
    for secret in ("api_key", "webhook_key"):
        if changes.get(secret) is not None and len(str(changes[secret])) > KEY_LIMIT:
            raise ValidationFailedError(
                "invalid mailgun settings", errors={secret: "invalid_value"}
            )
    with transaction.atomic():
        row = PlatformMailgunSettings.objects.select_for_update().order_by("created_at").first()
        row = row or PlatformMailgunSettings()
        cleaned = _clean(changes, row.domain)
        for field, value in cleaned.items():
            setattr(row, field, value)
        touched = list(cleaned)
        if changes.get("api_key") is not None:
            _seal_key(row, str(changes["api_key"]).strip())
            touched.append("api_key")
        if changes.get("webhook_key") is not None:
            _seal_field(row, "webhook_key", str(changes["webhook_key"]).strip())
            touched.append("webhook_key")
        row.updated_by_id = admin_id
        row.save()
        record_event(
            action="platform.mailgun_updated",
            actor=Actor.human(admin_id),
            target_type="platform_mailgun_settings",
            target_id=row.pk,
            after={"fields": sorted(touched)},
        )


def send_mime(config: MailgunConfig, *, to: str | list[str], raw: bytes) -> str:
    """Hand one ready MIME message to Mailgun. Returns Mailgun's id for it."""
    if not config.ready:
        raise MailgunError("mailgun_not_configured", retryable=False)
    try:
        with http.client() as client:
            response = client.post(
                config.endpoint,
                auth=("api", config.api_key),
                data={"to": to},
                files={"message": ("message.mime", raw, "message/rfc822")},
            )
    except httpx.HTTPError as exc:
        raise MailgunError("email_unavailable", retryable=True) from exc
    status = response.status_code
    if status in {httpx.codes.UNAUTHORIZED, httpx.codes.FORBIDDEN}:
        raise MailgunError("mailgun_unauthorised", retryable=False)
    if status == TOO_MANY or status >= SERVER_ERROR:
        raise MailgunError("email_unavailable", retryable=True)
    if status != httpx.codes.OK:
        raise MailgunError("email_rejected", retryable=False)
    return str(response.json().get("id", ""))
