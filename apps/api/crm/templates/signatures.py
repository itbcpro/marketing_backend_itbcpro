"""Email signatures: written once, chosen wherever an email is written.

Composing one message, campaigns and automations all keep only a signature's id; the text is
rendered with the recipient's merge fields at send time by :func:`crm.templates.services`.
"""

from __future__ import annotations

import uuid
from typing import Any

from django.db import IntegrityError, transaction
from django.utils import timezone

from audit.actors import Actor
from audit.services import record_event
from core.errors import ConflictError, NotFoundError, ValidationFailedError
from crm.templates import signature_html
from crm.templates.models import EmailSignature

NAME_LIMIT = 120
BODY_LIMIT = 5_000
HTML_LIMIT = 30_000


def list_signatures(workspace_id: uuid.UUID) -> list[EmailSignature]:
    return list(EmailSignature.objects.for_workspace(workspace_id).filter(archived_at__isnull=True))


def find(workspace_id: uuid.UUID, signature_id: uuid.UUID) -> EmailSignature:
    """Any signature of the workspace. A removed one still resolves, so that an automation or a
    scheduled campaign that already names it keeps signing the way it was set up."""
    row = EmailSignature.objects.for_workspace(workspace_id).filter(pk=signature_id).first()
    if row is None:
        raise NotFoundError("signature not found")
    return row


def get(workspace_id: uuid.UUID, signature_id: uuid.UUID) -> EmailSignature:
    """A signature that may still be chosen."""
    row = find(workspace_id, signature_id)
    if row.archived_at is not None:
        raise NotFoundError("signature not found")
    return row


def clean(name: str, body: str, html: str = "") -> dict[str, str]:
    """The values to store. A designed signature gets its plain text from its design."""
    errors: dict[str, str] = {}
    if not name.strip() or len(name.strip()) > NAME_LIMIT:
        errors["name"] = "required" if not name.strip() else "too_long"
    if len(html) > HTML_LIMIT:
        errors["html"] = "too_long"
    elif html.strip():
        html, body = signature_html.clean(html)
        if not body and "<img" not in html:
            errors["html"] = "required"
    elif not body.strip():
        errors["body"] = "required"
    if len(body) > BODY_LIMIT:
        errors["body"] = "too_long"
    if errors:
        raise ValidationFailedError("invalid signature", errors=errors)
    return {"name": name.strip(), "body": body.rstrip(), "html": html.strip()}


def save(
    *,
    workspace_id: uuid.UUID,
    actor: Actor,
    values: dict[str, Any],
    is_default: bool,
    signature_id: uuid.UUID | None = None,
) -> EmailSignature:
    """Create or replace a signature. At most one is the default the writer starts with."""
    row = (
        get(workspace_id, signature_id)
        if signature_id
        else EmailSignature(workspace_id=workspace_id)
    )
    try:
        with transaction.atomic():
            if is_default:
                EmailSignature.objects.for_workspace(workspace_id).filter(is_default=True).exclude(
                    pk=row.pk
                ).update(is_default=False)
            row.name, row.body, row.html = values["name"], values["body"], values["html"]
            row.is_default = is_default
            row.save()
            record_event(
                action="crm.signature.updated" if signature_id else "crm.signature.created",
                actor=actor,
                workspace_id=workspace_id,
                target_type="crm_signature",
                target_id=row.pk,
            )
    except IntegrityError as exc:
        raise ConflictError("signature name exists", errors={"name": "duplicate"}) from exc
    return row


def archive(*, workspace_id: uuid.UUID, actor: Actor, signature_id: uuid.UUID) -> None:
    row = get(workspace_id, signature_id)
    row.archived_at = timezone.now()
    row.is_default = False
    row.save(update_fields=["archived_at", "is_default", "updated_at"])
    record_event(
        action="crm.signature.archived",
        actor=actor,
        workspace_id=workspace_id,
        target_type="crm_signature",
        target_id=row.pk,
    )
