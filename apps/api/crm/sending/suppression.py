"""Suppression list: addresses that bounced hard, complained, or were blocked by hand."""

from __future__ import annotations

import uuid

from audit.actors import Actor
from audit.services import record_event
from core.errors import NotFoundError, ValidationFailedError
from crm.common.normalize import InvalidValueError, normalise_email
from crm.contacts.models import Contact
from crm.sending.models import Suppression, SuppressionReason

EMAIL = "email"


def _clean(channel: str, address: str) -> str:
    if channel != EMAIL:
        return address.strip()
    try:
        return normalise_email(address)
    except InvalidValueError as exc:
        raise ValidationFailedError("invalid address", errors={"address": str(exc)}) from exc


def suppress(
    *,
    workspace_id: uuid.UUID,
    actor: Actor,
    channel: str,
    address: str,
    reason: str,
    note: str = "",
) -> tuple[Suppression, bool]:
    """Add an address. Adding one that is already listed keeps the first reason."""
    if reason not in SuppressionReason.values:
        raise ValidationFailedError("invalid reason", errors={"reason": "invalid_value"})
    clean = _clean(channel, address)
    row, created = Suppression.objects.get_or_create(
        workspace_id=workspace_id,
        channel=channel,
        address=clean,
        defaults={"reason": reason, "note": note[:300]},
    )
    if created:
        record_event(
            action="crm.suppression.added",
            actor=actor,
            workspace_id=workspace_id,
            target_type="crm_suppression",
            target_id=row.pk,
            after={"channel": channel, "reason": reason},
        )
    return row, created


def reason_for(workspace_id: uuid.UUID, channel: str, address: str) -> str:
    """Why the address is listed, or an empty string when it is not."""
    row = (
        Suppression.objects.for_workspace(workspace_id)
        .filter(
            channel=channel,
            address=address.strip().lower() if channel == EMAIL else address.strip(),
        )
        .first()
    )
    return row.reason if row else ""


def is_suppressed(workspace_id: uuid.UUID, channel: str, address: str) -> bool:
    return bool(reason_for(workspace_id, channel, address))


def block_on_opt_out(contact: Contact, actor: Actor, channel: str) -> None:
    """List the address itself, so the opt-out outlives the contact record it was made on."""
    if channel != EMAIL or not contact.email:
        return
    suppress(
        workspace_id=contact.workspace_id,
        actor=actor,
        channel=EMAIL,
        address=contact.email,
        reason=SuppressionReason.UNSUBSCRIBED,
    )


def remove(*, workspace_id: uuid.UUID, actor: Actor, suppression_id: uuid.UUID) -> None:
    row = Suppression.objects.for_workspace(workspace_id).filter(pk=suppression_id).first()
    if row is None:
        raise NotFoundError("suppression not found")
    row.delete()
    record_event(
        action="crm.suppression.removed",
        actor=actor,
        workspace_id=workspace_id,
        target_type="crm_suppression",
        target_id=suppression_id,
    )
