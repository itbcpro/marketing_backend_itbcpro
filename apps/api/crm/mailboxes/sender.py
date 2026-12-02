"""How a workspace's mail looks when it leaves through the platform's Mailgun account."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from django.db import transaction

from audit.actors import Actor
from audit.services import record_event
from core.errors import ValidationFailedError
from crm.common.normalize import InvalidValueError, normalise_email
from crm.mailboxes.models import WorkspaceSender
from workspaces.models import Workspace

NAME_LIMIT = 100


@dataclass(frozen=True)
class SenderIdentity:
    from_name: str  # what the workspace chose, else its own name
    reply_to: str  # "" means replies go to the sending address
    custom_name: str  # what the workspace typed ("" when it uses its own name)


def identity(workspace_id: uuid.UUID) -> SenderIdentity:
    row = WorkspaceSender.objects.for_workspace(workspace_id).first()
    name = row.from_name if row else ""
    fallback = Workspace.objects.filter(pk=workspace_id).values_list("name", flat=True).first()
    return SenderIdentity(
        from_name=name or str(fallback or ""),
        reply_to=row.reply_to_email if row else "",
        custom_name=name,
    )


def save(*, workspace_id: uuid.UUID, actor: Actor, from_name: str, reply_to: str) -> None:
    name = " ".join(from_name.split())[:NAME_LIMIT]
    address = ""
    if reply_to.strip():
        try:
            address = normalise_email(reply_to)
        except InvalidValueError as exc:
            raise ValidationFailedError(
                "invalid reply-to", errors={"reply_to_email": "invalid_email"}
            ) from exc
    with transaction.atomic():
        row, _ = WorkspaceSender.objects.for_workspace(workspace_id).get_or_create(
            workspace_id=workspace_id
        )
        row.from_name = name
        row.reply_to_email = address
        row.save()
        record_event(
            action="crm.email.sender_updated",
            actor=actor,
            target_type="workspace_sender",
            target_id=row.pk,
            after={"from_name": name, "reply_to_set": bool(address)},
        )
