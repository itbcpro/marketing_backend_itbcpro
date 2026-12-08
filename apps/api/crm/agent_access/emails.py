"""Email an agent may propose. Nothing leaves until a person approves it (ADR 0011).

The agent chooses a deal, a subject and a text. The recipient, sender, signature and purpose are
decided here, and the send gateway still applies consent, unsubscribes and limits.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from pydantic import BaseModel, Field, field_validator

from actions import services as actions
from actions.models import ActionStatus, ProposedAction, RiskClass
from actions.registry import ActionKind, register_action_kind
from audit.actors import Actor
from core import tenancy
from core.errors import ConflictError, NotFoundError, PermissionDeniedError, ValidationFailedError
from crm.agent_access import published_address, services
from crm.agent_access.models import AgentToken
from crm.consent import services as consent
from crm.consent.models import Channel, Purpose
from crm.contacts import services as contacts
from crm.inbox.models import Message
from crm.sending import services as sending
from crm.templates import services as templates

KIND = "crm.email.send"
SUBJECT_LIMIT = 200
BODY_LIMIT = 5000
OPEN = (
    ActionStatus.AWAITING_APPROVAL,
    ActionStatus.APPROVED,
    ActionStatus.EXECUTING,
    ActionStatus.FAILED_RETRYABLE,
)


class EmailNotSentError(Exception):
    """The approved email may not leave; the text is the machine reason."""


class AgentEmail(BaseModel):
    token_id: uuid.UUID
    deal_id: uuid.UUID
    contact_id: uuid.UUID
    subject: str = Field(min_length=1, max_length=SUBJECT_LIMIT)
    body: str = Field(min_length=1, max_length=BODY_LIMIT)

    @field_validator("subject", "body")
    @classmethod
    def plain_text(cls, value: str) -> str:
        text = value.strip()
        if not text or "{{" in text:
            raise ValueError("must be plain text without merge fields")
        return text

    @field_validator("subject")
    @classmethod
    def one_line(cls, value: str) -> str:
        if "\n" in value or "\r" in value:
            raise ValueError("must be one line")
        return value


def propose(token: AgentToken, deal_id: uuid.UUID, subject: str, body: str) -> ProposedAction:
    """Queue an email for approval. The same text to the same person is only ever queued once."""
    _require_email(token)
    deal = services.get_deal(token, deal_id)
    workspace_id = token.workspace_id
    contact = contacts.get_contact(workspace_id, deal.contact_id)
    digest = hashlib.sha256(f"{contact.pk}|{subject.strip()}|{body.strip()}".encode()).hexdigest()
    key = f"agent-email-{digest[:40]}"
    queued = ProposedAction.objects.filter(workspace_id=workspace_id, kind=KIND)
    with transaction.atomic():
        services.lock(token)
        existing = queued.filter(idempotency_key=key).first()
        if existing is not None:
            return existing
        if queued.filter(payload__contact_id=str(contact.pk), status__in=OPEN).exists():
            raise ConflictError("an email to this contact is already waiting")
        since = timezone.now() - timedelta(days=1)
        used = queued.filter(requested_by=str(token), created_at__gte=since).count()
        if used >= settings.CRM_AGENT_EMAILS_PER_DAY:
            raise services.WriteLimitError()
        reason = sending.evaluate(
            workspace_id=workspace_id,
            contact=contact,
            channel=Channel.EMAIL,
            purpose=Purpose.MARKETING,
            body=body,
            actor=Actor.agent(str(token)),
            approved=True,
            channel_account_id=token.channel_account_id,
        )
        # No answer yet but a published page: the approver decides, and approving records it.
        published = reason == consent.Reason.NO_CONSENT and published_address.source_of(
            workspace_id, contact
        )
        if reason and not published:
            raise ValidationFailedError("email_not_allowed", errors={"email": reason})
        return actions.propose(
            workspace_id=workspace_id,
            kind=KIND,
            payload={
                "token_id": str(token.pk),
                "deal_id": str(deal.pk),
                "contact_id": str(contact.pk),
                "subject": subject,
                "body": body,
            },
            requested_by=str(token),
            # Written by an agent that reads outside pages: never approved automatically.
            tainted=True,
            summary=f"Email to {contact.email}: {subject.strip()}",
            idempotency_key=key,
        )


def of_deal(token: AgentToken, deal_id: uuid.UUID) -> list[ProposedAction]:
    _require_email(token)
    services.get_deal(token, deal_id)
    return list(
        ProposedAction.objects.filter(
            workspace_id=token.workspace_id, kind=KIND, payload__deal_id=str(deal_id)
        ).order_by("-created_at")
    )


def get(token: AgentToken, email_id: uuid.UUID) -> ProposedAction:
    _require_email(token)
    row = ProposedAction.objects.filter(
        workspace_id=token.workspace_id, kind=KIND, pk=email_id
    ).first()
    if row is None:
        raise NotFoundError("email not found")
    services.get_deal(token, uuid.UUID(str(row.payload["deal_id"])))
    return row


def outcome(action: ProposedAction) -> tuple[str, str]:
    """(status, reason) as the agent sees it."""
    status = ActionStatus(action.status)
    rejected = " ".join(x for x in (action.decision_reason, action.decision_note) if x)
    decided = {
        ActionStatus.AWAITING_APPROVAL: ("waiting_for_approval", ""),
        ActionStatus.REJECTED: ("rejected", rejected),
        ActionStatus.EXPIRED: ("expired", ""),
        ActionStatus.POLICY_BLOCKED: ("policy_blocked", ""),
        ActionStatus.FAILED_FINAL: ("not_sent", action.error.partition(": ")[2]),
    }
    if status in decided:
        return decided[status]
    message_id = (action.result or {}).get("message_id")
    rows = Message.objects.for_workspace(action.workspace_id)
    message = rows.filter(pk=message_id).first() if message_id else None
    return (str(message.status), message.error_code) if message else ("approved", "")


def _require_email(token: AgentToken) -> None:
    if not token.allow_email:
        raise PermissionDeniedError()


# ---- the approved action -----------------------------------------------------------------


def _preview(action: ProposedAction) -> tuple[None, dict[str, Any]]:
    contact = contacts.get_contact(action.workspace_id, uuid.UUID(action.payload["contact_id"]))
    token = services.list_tokens(action.workspace_id).get(pk=action.payload["token_id"])
    if token.signature_id is None:
        raise PermissionDeniedError()
    signature = templates.get_signature(action.workspace_id, token.signature_id)
    name = f"{contact.first_name} {contact.last_name}".strip()
    return None, {
        "to": contact.email,
        "name": name,
        "signature": signature.name,
        # Set only when approving will record consent from this page.
        "source_url": published_address.source_of(action.workspace_id, contact),
    }


def _send(action: ProposedAction) -> dict[str, Any]:
    # Only the words may be edited by the approver; who gets them is fixed at proposal time.
    asked, words = action.payload, action.effective_payload
    workspace_id = action.workspace_id
    with tenancy.use_workspace(workspace_id):
        token = services.live_token(workspace_id, uuid.UUID(str(asked["token_id"])))
        if token is None or not token.allow_email or token.signature_id is None:
            raise EmailNotSentError("token_no_longer_valid")
        contact = contacts.get_contact(workspace_id, uuid.UUID(str(asked["contact_id"])))
        if contact.email != (action.after or {}).get("to"):
            raise EmailNotSentError("recipient_changed")
        _record_published_consent(action, contact)
        signed = templates.sign(workspace_id, contact.pk, str(words["body"]), token.signature_id)
        sent = sending.send(
            workspace_id=workspace_id,
            actor=Actor.agent(action.requested_by),
            contact_id=contact.pk,
            channel=Channel.EMAIL,
            subject=str(words["subject"]),
            body=signed.body,
            # Outreach is marketing, so consent and unsubscribes always apply.
            purpose=Purpose.MARKETING,
            channel_account_id=token.channel_account_id,
            options=signed.options,
            idempotency_key=f"agent-email:{action.pk}",
            approved=True,
            own_mailbox=False,
        )
        if sent.blocked:
            raise EmailNotSentError(sent.reason)
        return {"message_id": str(sent.message.pk)}


def _record_published_consent(action: ProposedAction, contact: Any) -> None:
    """Only from the very page the approver was shown, and only in a person's name."""
    shown = str((action.after or {}).get("source_url", ""))
    if not shown or action.decided_by_id is None:
        return
    if published_address.source_of(action.workspace_id, contact) == shown:
        published_address.record(
            action.workspace_id,
            contact,
            approver_id=action.decided_by_id,
            source_url=shown,
            action_id=action.pk,
        )


def register_action_kinds() -> None:
    register_action_kind(
        ActionKind(
            kind=KIND,
            payload_model=AgentEmail,
            risk=RiskClass.R2,
            executor=_send,
            preview=_preview,
            description="Send one email written by an agent to the contact of a deal.",
        )
    )
