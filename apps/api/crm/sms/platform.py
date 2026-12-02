"""The platform's own Twilio account (like a reseller phone service).

A platform administrator saves the account in the platform panel and gives numbers bought in it to
workspaces. Texts from those numbers go out through this account and are charged to the
workspace's wallet; replies and delivery reports come back on one platform callback address and
are routed to the workspace that holds the number.
"""

from __future__ import annotations

import hmac
import uuid
from dataclasses import dataclass

from django.conf import settings
from django.db import transaction

from audit.actors import Actor
from audit.services import record_event
from core import tenancy, vault
from core.errors import ConflictError, NotFoundError, PermissionDeniedError, ValidationFailedError
from crm.common.normalize import InvalidValueError, normalise_phone
from crm.consent.models import Channel
from crm.inbox.models import ChannelAccount
from crm.sms import services
from crm.sms.models import PlatformSmsNumber, PlatformTwilioSettings
from crm.sms.twilio_client import TwilioClient, expected_signature

PROVIDER = "twilio_platform"
CALLBACK_PATH = "/api/v1/crm-public/sms/platform"
SID_LIMIT = 64
ACTIVE = "active"


@dataclass(frozen=True)
class PlatformTwilio:
    enabled: bool
    account_sid: str
    auth_token: str

    @property
    def ready(self) -> bool:
        return self.enabled and bool(self.account_sid and self.auth_token)


def _row() -> PlatformTwilioSettings | None:
    return PlatformTwilioSettings.objects.order_by("created_at").first()


def _aad(row: PlatformTwilioSettings) -> bytes:
    return f"crm.sms.platform:{row.pk}:token".encode()


def _token(row: PlatformTwilioSettings) -> str:
    if not bytes(row.token_ciphertext):
        return ""
    sealed = vault.SealedSecret(
        ciphertext=bytes(row.token_ciphertext),
        nonce=bytes(row.token_nonce),
        wrapped_key=bytes(row.token_wrapped_key),
        wrapped_key_nonce=bytes(row.token_wrapped_key_nonce),
        key_version=row.token_key_version,
    )
    return vault.open_secret(sealed, aad=_aad(row)).decode()


def current() -> PlatformTwilio:
    row = _row()
    if row is None:
        return PlatformTwilio(False, "", "")
    return PlatformTwilio(row.enabled, row.account_sid, _token(row))


def client(config: PlatformTwilio | None = None) -> TwilioClient:
    config = config or current()
    transport = services.transport_factory() if services.transport_factory else None
    return TwilioClient(config.account_sid, config.auth_token, transport=transport)


def callback_url(kind: str) -> str:
    return f"{settings.PUBLIC_BASE_URL.rstrip('/')}{CALLBACK_PATH}/{kind}"


def save(
    *, admin_id: uuid.UUID, enabled: bool | None, account_sid: str | None, auth_token: str | None
) -> None:
    """Apply the fields given; a token of "" removes it. New credentials must work first."""
    row = _row() or PlatformTwilioSettings()
    sid = account_sid.strip() if account_sid is not None else row.account_sid
    if account_sid is not None and (not sid or len(sid) > SID_LIMIT):
        raise ValidationFailedError("invalid sid", errors={"account_sid": "invalid_value"})
    token = auth_token.strip() if auth_token is not None else _token(row)
    if (account_sid is not None or auth_token) and sid and token:
        problem = client(PlatformTwilio(True, sid, token)).check()
        if problem:
            raise ValidationFailedError("twilio check failed", errors={"auth_token": problem})
    with transaction.atomic():
        row.account_sid = sid
        if enabled is not None:
            row.enabled = enabled
        if auth_token is not None:
            if token:
                sealed = vault.seal(token.encode(), aad=_aad(row))
                row.token_ciphertext, row.token_nonce = sealed.ciphertext, sealed.nonce
                row.token_wrapped_key = sealed.wrapped_key
                row.token_wrapped_key_nonce = sealed.wrapped_key_nonce
                row.token_key_version = sealed.key_version
            else:
                row.token_ciphertext = row.token_nonce = b""
                row.token_wrapped_key = row.token_wrapped_key_nonce = b""
                row.token_key_version = ""
        row.updated_by_id = admin_id
        row.save()
        record_event(
            action="platform.twilio_updated",
            actor=Actor.human(admin_id),
            target_type="platform_twilio_settings",
            target_id=row.pk,
            after={"enabled": row.enabled, "token_changed": auth_token is not None},
        )


# ---- numbers ----------------------------------------------------------------------------------


def _holder(number: str) -> PlatformSmsNumber | None:
    """Which workspace holds a platform number (a platform-level lookup, no tenant rows)."""
    return PlatformSmsNumber.objects.filter(number=number).first()


def numbers_of(workspace_id: uuid.UUID) -> list[ChannelAccount]:
    with tenancy.use_workspace(workspace_id):
        return list(
            ChannelAccount.objects.for_workspace(workspace_id)
            .filter(channel=Channel.SMS, provider=PROVIDER, status=ACTIVE)
            .order_by("created_at")
        )


def assign_number(
    *, admin_id: uuid.UUID, workspace_id: uuid.UUID, number: str, label: str = ""
) -> ChannelAccount:
    """Give a number from the platform account to one workspace (never two at once)."""
    try:
        e164 = normalise_phone(number)
    except InvalidValueError as exc:
        raise ValidationFailedError("invalid number", errors={"number": str(exc)}) from exc
    if _holder(e164) is not None:
        raise ConflictError("number_taken")
    with tenancy.use_workspace(workspace_id), transaction.atomic():
        row = (
            ChannelAccount.objects.for_workspace(workspace_id)
            .filter(channel=Channel.SMS, external_id=e164)
            .first()
        )
        if row is None:
            row = ChannelAccount(workspace_id=workspace_id, channel=Channel.SMS, external_id=e164)
        row.provider = PROVIDER
        row.status = ACTIVE
        row.display_name = label[:200]
        row.save()
        PlatformSmsNumber.objects.create(number=e164, workspace_id=workspace_id, account_id=row.pk)
        record_event(
            action="platform.sms_number_assigned",
            actor=Actor.human(admin_id),
            target_type="channel_account",
            target_id=row.pk,
            workspace_id=workspace_id,
            after={"number": e164},
        )
    return row


def release_number(*, admin_id: uuid.UUID, workspace_id: uuid.UUID, account_id: uuid.UUID) -> None:
    with tenancy.use_workspace(workspace_id), transaction.atomic():
        row = (
            ChannelAccount.objects.for_workspace(workspace_id)
            .filter(pk=account_id, provider=PROVIDER)
            .first()
        )
        if row is None:
            raise NotFoundError("not found")
        row.status = "disabled"
        row.save(update_fields=["status", "updated_at"])
        PlatformSmsNumber.objects.filter(account_id=row.pk).delete()
        record_event(
            action="platform.sms_number_released",
            actor=Actor.human(admin_id),
            target_type="channel_account",
            target_id=row.pk,
            workspace_id=workspace_id,
        )


def route(kind: str, signature: str, params: dict[str, str]) -> uuid.UUID:
    """Check a platform callback and return the workspace it belongs to."""
    config = current()
    if not config.auth_token:
        raise PermissionDeniedError("bad signature")
    expected = expected_signature(config.auth_token, callback_url(kind), params)
    if not hmac.compare_digest(expected, signature):
        raise PermissionDeniedError("bad signature")
    # Replies arrive *to* our number; delivery reports are *from* it.
    number = params.get("To" if kind == "inbound" else "From", "")
    holder = _holder(number)
    if holder is None:
        raise NotFoundError("not found")
    return holder.workspace_id
