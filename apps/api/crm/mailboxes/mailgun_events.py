"""Mailgun's event webhooks for mail sent through the platform account: deliveries, hard bounces
and spam complaints go to the workspace that sent the message.

Each message carries the workspace in ``X-Mailgun-Variables`` (set when it is sent), and Mailgun
signs every event with the webhook signing key saved in the platform panel.
"""

from __future__ import annotations

import hashlib
import hmac
import time
import uuid
from datetime import UTC, datetime
from typing import Any

from django.conf import settings

from core import tenancy
from core.errors import PermissionDeniedError
from crm.consent.models import Channel
from crm.inbox import services as inbox
from crm.mailboxes import mailgun
from crm.sending import services as sending

EVENTS_PATH = "/api/v1/crm-public/mailgun/events"
DELIVERED = "delivered"
FAILED = "failed"
COMPLAINED = "complained"
PERMANENT = "permanent"
WORKSPACE_VARIABLE = "workspace_id"


def _verify(signature: dict[str, Any]) -> None:
    key = mailgun.webhook_key()
    try:
        stamp = str(signature["timestamp"])
        token = str(signature["token"])
        given = str(signature["signature"])
        moment = int(stamp)
    except (KeyError, TypeError, ValueError) as exc:
        raise PermissionDeniedError("bad signature") from exc
    if not key or abs(time.time() - moment) > settings.CRM_WEBHOOK_TOLERANCE_SECONDS:
        raise PermissionDeniedError("bad signature")
    expected = hmac.new(key.encode(), f"{stamp}{token}".encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, given):
        raise PermissionDeniedError("bad signature")


def _message_ids(data: dict[str, Any]) -> list[str]:
    raw = str(((data.get("message") or {}).get("headers") or {}).get("message-id", "")).strip()
    bare = raw.strip("<>")
    return [f"<{bare}>", bare] if bare else []


def _moment(data: dict[str, Any]) -> datetime:
    try:
        return datetime.fromtimestamp(float(data.get("timestamp", "")), tz=UTC)
    except TypeError, ValueError:
        return datetime.now(UTC)


def handle(payload: dict[str, Any]) -> str:
    """Apply one event. Returns what was done ("" when the event is not ours to act on)."""
    _verify(payload.get("signature") or {})
    data: dict[str, Any] = payload.get("event-data") or {}
    event = str(data.get("event", ""))
    variables = data.get("user-variables") or {}
    try:
        workspace_id = uuid.UUID(str(variables.get(WORKSPACE_VARIABLE, "")))
    except ValueError:
        return ""
    recipient = str(data.get("recipient", "")).strip().lower()
    with tenancy.use_workspace(workspace_id):
        for provider_id in _message_ids(data):
            if inbox.is_copy_recipient(workspace_id, provider_id, recipient):
                return ""
            if event == DELIVERED:
                found = inbox.apply_status(
                    workspace_id=workspace_id,
                    channel=Channel.EMAIL,
                    provider_message_id=provider_id,
                    status="delivered",
                    provider_ts=_moment(data),
                )
                if found is not None:
                    return "delivered"
            elif event == FAILED and data.get("severity") == PERMANENT:
                found = sending.record_bounce(
                    workspace_id=workspace_id,
                    channel=Channel.EMAIL,
                    provider_message_id=provider_id,
                    hard=True,
                )
                if found is not None:
                    return "bounce"
            elif event == COMPLAINED:
                found = sending.record_complaint(
                    workspace_id=workspace_id,
                    channel=Channel.EMAIL,
                    provider_message_id=provider_id,
                )
                if found is not None:
                    return "complaint"
    return ""
