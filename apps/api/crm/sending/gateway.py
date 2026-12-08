"""The send gateway: the only way a message leaves the CRM (ADR 0010).

Inbox replies, bulk sends, workflows, the API and AI agents all call ``send``. Every check lives
here so no path can skip one. A blocked message is stored with its reason, never silently dropped.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from audit.actors import Actor
from audit.models import ActorType
from core.errors import ValidationFailedError
from crm.common.normalize import InvalidValueError, normalise_email
from crm.consent import services as consent
from crm.consent.models import Channel, Purpose
from crm.contacts import services as contacts
from crm.contacts.models import Contact
from crm.inbox import services as inbox
from crm.inbox.models import ChannelAccount, Conversation, Direction, Message, MessageStatus
from crm.mailboxes import services as mailboxes
from crm.plans import services as plans
from crm.sending import domains, registry, suppression
from crm.sending.models import SuppressionReason
from crm.sending.rules import ADDRESS_IDENTITY, REPLY_WINDOWS, TAG_WINDOWS, Block
from crm.sending.tasks import deliver
from crm.usage import rating
from crm.usage import services as usage
from crm.usage.units import category_of
from workspaces.models import Workspace

RATE_WINDOW = timedelta(minutes=1)
TEMPLATE_KIND = "template"  # an attachment of this kind marks a pre-approved template send
TAG_KIND = "tag"  # an attachment of this kind carries a Messenger message tag
CC_OPTION = "cc"  # message option: the copy addresses of an email


@dataclass(frozen=True)
class SendOutcome:
    message: Message
    blocked: bool
    reason: str = ""


def _month_start() -> Any:
    return timezone.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _outbound(workspace_id: uuid.UUID) -> Any:
    return (
        Message.objects.for_workspace(workspace_id)
        .filter(direction=Direction.OUTBOUND)
        .exclude(status=MessageStatus.BLOCKED)
    )


def _window_open(
    workspace_id: uuid.UUID, contact: Contact, channel: str, tagged: bool = False
) -> bool:
    window = (TAG_WINDOWS if tagged else REPLY_WINDOWS).get(channel, REPLY_WINDOWS.get(channel))
    if window is None:
        return True
    last = (
        Conversation.objects.for_workspace(workspace_id)
        .filter(contact=contact)
        .values_list("last_inbound_at", flat=True)
        .first()
    )
    return bool(last and timezone.now() - last < window)


@dataclass(frozen=True)
class Check:
    """Everything a rule may look at when deciding whether a send is allowed."""

    workspace_id: uuid.UUID
    contact: Contact
    channel: str
    purpose: str
    body: str
    actor: Actor
    approved: bool
    channel_account_id: uuid.UUID | None = None
    template: bool = False
    tagged: bool = False
    category: str = ""


def _kill_switch(c: Check) -> str:
    paused = Workspace.objects.filter(pk=c.workspace_id, writes_paused=True).exists()
    return Block.KILL_SWITCH if paused else ""


def _approval(c: Check) -> str:
    return Block.APPROVAL_REQUIRED if c.actor.type == ActorType.AGENT and not c.approved else ""


def _channel_and_body(c: Check) -> str:
    adapter = registry.adapter_for(c.channel)
    if adapter is None or c.channel not in ADDRESS_IDENTITY:
        return Block.NO_CHANNEL
    too_long = len(c.body) > adapter.capabilities.max_body_length
    return Block.INVALID_BODY if not c.body.strip() or too_long else ""


def _mailbox(c: Check) -> str:
    """A connected mailbox must be switched on, working and under its daily limit."""
    if c.channel != Channel.EMAIL or c.channel_account_id is None:
        return ""
    reason = mailboxes.block_reason(c.workspace_id, c.channel_account_id)
    return {
        "mailbox_unavailable": Block.MAILBOX_UNAVAILABLE,
        "mailbox_limit": Block.MAILBOX_LIMIT,
    }.get(reason or "", "")


def _sender_domain(c: Check) -> str:
    """Mail may leave only from a domain whose DNS has been verified (a mailbox proved itself)."""
    if c.channel != Channel.EMAIL or c.channel_account_id is None:
        return ""
    account = (
        ChannelAccount.objects.for_workspace(c.workspace_id).filter(pk=c.channel_account_id).first()
    )
    if account is None:
        return Block.NO_CHANNEL
    if account.provider == "mailbox":
        return ""
    domain = account.external_id.rsplit("@", 1)[-1]
    return "" if domains.is_verified(c.workspace_id, domain) else Block.DOMAIN_UNVERIFIED


def _address(c: Check) -> str:
    found = contacts.identity_value(c.workspace_id, c.contact.pk, ADDRESS_IDENTITY[c.channel])
    return "" if found else Block.NO_ADDRESS


def _listed(c: Check) -> str:
    address = contacts.identity_value(c.workspace_id, c.contact.pk, ADDRESS_IDENTITY[c.channel])
    return suppression.reason_for(c.workspace_id, c.channel, address)


def _suppressed(c: Check) -> str:
    listed = _listed(c)
    return Block.SUPPRESSED if listed and listed != SuppressionReason.UNSUBSCRIBED else ""


def _unsubscribed(c: Check) -> str:
    """After an unsubscribe only a person writing a service email by hand may still reach them."""
    if c.actor.type == ActorType.HUMAN and c.purpose == Purpose.TRANSACTIONAL:
        return ""
    refused = _listed(c) == SuppressionReason.UNSUBSCRIBED or (
        c.channel == Channel.EMAIL
        and consent.has_opted_out(c.workspace_id, c.contact.pk, c.channel)
    )
    return Block.UNSUBSCRIBED if refused else ""


def _consent(c: Check) -> str:
    decision = consent.decide(
        workspace_id=c.workspace_id, contact_id=c.contact.pk, channel=c.channel, purpose=c.purpose
    )
    return decision.reason if not decision.allowed else ""


def _window(c: Check) -> str:
    """Approved templates may open a conversation; free text only inside the reply window."""
    if c.template or _window_open(c.workspace_id, c.contact, c.channel, c.tagged):
        return ""
    return Block.WINDOW_CLOSED


def _plan_limit(c: Check) -> str:
    cap = plans.limit_for(c.workspace_id, plans.MESSAGES)
    if cap is None:
        return ""
    used = _outbound(c.workspace_id).filter(created_at__gte=_month_start()).count()
    return Block.LIMIT_REACHED if used >= cap else ""


def _platform_domain(c: Check) -> str:
    """Marketing mail through the platform leaves only from the workspace's own verified domain:
    on a shared domain one workspace's complaints would send everyone's mail to spam."""
    if c.channel != Channel.EMAIL or c.purpose != Purpose.MARKETING or c.channel_account_id:
        return ""
    return (
        Block.SENDING_DOMAIN_REQUIRED if mailboxes.platform_needs_own_domain(c.workspace_id) else ""
    )


def _money(c: Check) -> str:
    """Prepaid wallets must cover the message; an optional daily cap limits spend."""
    country = rating.country_of(c.contact.phone, c.contact.country)
    _, _, price, _ = usage.quote(
        workspace_id=c.workspace_id,
        channel=c.channel,
        body=c.body,
        country=country,
        category=c.category,
        channel_account_id=c.channel_account_id,
    )
    if not usage.can_afford(workspace_id=c.workspace_id, price_micros=price):
        return Block.INSUFFICIENT_FUNDS
    cap = usage.daily_spend_cap(c.workspace_id)
    if cap is not None and usage.spent_today(c.workspace_id) + price > cap:
        return Block.SPEND_CAP
    return ""


def _rate(c: Check) -> str:
    recent = _outbound(c.workspace_id).filter(
        channel=c.channel, created_at__gte=timezone.now() - RATE_WINDOW
    )
    return Block.RATE_LIMITED if recent.count() >= settings.CRM_SEND_PER_MINUTE else ""


def clean_cc(cc: list[str] | None) -> list[str]:
    """Copy addresses as they will be sent: valid, lower case, each once, within the limit."""
    found: list[str] = []
    for raw in cc or []:
        if not raw.strip():
            continue
        try:
            address = normalise_email(raw)
        except InvalidValueError as exc:
            raise ValidationFailedError("invalid cc", errors={CC_OPTION: "invalid_email"}) from exc
        if address not in found:
            found.append(address)
    if len(found) > settings.CRM_EMAIL_CC_MAX:
        raise ValidationFailedError("too many cc", errors={CC_OPTION: "too_many"})
    return found


def _copies(
    workspace_id: uuid.UUID, contact_id: uuid.UUID, channel: str, purpose: str, cc: list[str]
) -> list[str]:
    """The copy addresses this send may reach. Only one-to-one mail may carry copies: a copy on
    marketing would get one for every recipient, with that person's unsubscribe link."""
    if not cc:
        return []
    if channel != Channel.EMAIL or purpose != Purpose.TRANSACTIONAL:
        raise ValidationFailedError("cc not allowed", errors={CC_OPTION: "transactional_only"})
    own = contacts.identity_value(workspace_id, contact_id, ADDRESS_IDENTITY[channel])
    return [a for a in cc if a != own and not suppression.is_suppressed(workspace_id, channel, a)]


def with_opt_out_line(channel: str, purpose: str, body: str) -> str:
    """Marketing texts must say how to stop them; add the configured line when it is missing."""
    line = str(settings.CRM_SMS_OPT_OUT_TEXT).strip()
    if channel != Channel.SMS or purpose != Purpose.MARKETING or not line:
        return body
    # The keyword is the capitalised word of the line ("STOP"); a body that names it is fine.
    keyword = next((w for w in line.split() if w.isupper() and len(w) > 1), line)
    if re.search(rf"\b{re.escape(keyword)}\b", body, flags=re.IGNORECASE):
        return body
    return f"{body.rstrip()}\n{line}"


# Order matters: cheap and absolute rules first, counters last.
CHECKS: tuple[Callable[[Check], str], ...] = (
    _kill_switch,
    _approval,
    _channel_and_body,
    _mailbox,
    _sender_domain,
    _platform_domain,
    _address,
    _suppressed,
    _consent,
    _unsubscribed,
    _window,
    _plan_limit,
    _money,
    _rate,
)


def evaluate(
    *,
    workspace_id: uuid.UUID,
    contact: Contact,
    channel: str,
    purpose: str,
    body: str,
    actor: Actor,
    approved: bool,
    channel_account_id: uuid.UUID | None = None,
    template: bool = False,
    tagged: bool = False,
    category: str = "",
) -> str:
    """The reason this send must not happen, or an empty string when it may."""
    check = Check(
        workspace_id,
        contact,
        channel,
        purpose,
        body,
        actor,
        approved,
        channel_account_id,
        template,
        tagged,
        category,
    )
    return next((reason for rule in CHECKS if (reason := rule(check))), "")


def send(
    *,
    workspace_id: uuid.UUID,
    actor: Actor,
    contact_id: uuid.UUID,
    channel: str,
    body: str,
    subject: str = "",
    purpose: str = Purpose.TRANSACTIONAL,
    attachments: list[dict[str, Any]] | None = None,
    channel_account_id: uuid.UUID | None = None,
    idempotency_key: str = "",
    approved: bool = False,
    options: dict[str, Any] | None = None,
    cc: list[str] | None = None,
    own_mailbox: bool = True,
) -> SendOutcome:
    """Check, record and queue one message. Safe to call again with the same idempotency key.

    ``approved`` is set only by the action layer after a person approved an agent's message.
    ``own_mailbox`` is off when a person chose the workspace's default sender on purpose.
    """
    if idempotency_key:
        previous = (
            Message.objects.for_workspace(workspace_id)
            .filter(idempotency_key=idempotency_key)
            .first()
        )
        if previous is not None:
            return SendOutcome(
                previous, previous.status == MessageStatus.BLOCKED, previous.error_code
            )
    if channel not in Channel.values or purpose not in Purpose.values:
        raise ValidationFailedError(
            "invalid channel or purpose", errors={"channel": "invalid_value"}
        )
    contact = contacts.get_contact(workspace_id, contact_id)
    if (
        own_mailbox
        and channel == Channel.EMAIL
        and channel_account_id is None
        and actor.type == ActorType.HUMAN
    ):
        # A person writing by hand sends from their own connected mailbox when they have one.
        channel_account_id = mailboxes.sender_for(workspace_id, uuid.UUID(actor.id))
    if channel == Channel.SMS and channel_account_id is None:
        # Record which number sends it: a platform number is charged, the workspace's own is not.
        default = inbox.default_sender(workspace_id, Channel.SMS)
        channel_account_id = default.pk if default else None
    body = with_opt_out_line(channel, purpose, body)
    copies = _copies(workspace_id, contact.pk, channel, purpose, clean_cc(cc))
    if copies:
        options = {**(options or {}), CC_OPTION: copies}
    kinds = {a.get("kind") for a in attachments or []}
    reason = evaluate(
        workspace_id=workspace_id,
        contact=contact,
        channel=channel,
        purpose=purpose,
        body=body,
        actor=actor,
        approved=approved,
        channel_account_id=channel_account_id,
        template=TEMPLATE_KIND in kinds,
        tagged=TAG_KIND in kinds,
        category=category_of(channel, attachments),
    )
    if channel_account_id is not None and not inbox.has_account(workspace_id, channel_account_id):
        # A removed (or foreign) sender is never written to the message, nor swapped for another.
        reason, channel_account_id = reason or Block.NO_CHANNEL, None
    with transaction.atomic():
        message = inbox.create_outbound(
            workspace_id=workspace_id,
            actor=actor,
            contact=contact,
            channel=channel,
            body=body,
            subject=subject,
            attachments=attachments,
            channel_account_id=channel_account_id,
            status=MessageStatus.BLOCKED if reason else MessageStatus.PENDING,
            error_code=reason,
            idempotency_key=idempotency_key,
            options=options,
        )
        if not reason:
            transaction.on_commit(
                lambda: deliver.delay(workspace_id=str(workspace_id), message_id=str(message.pk))
            )
    return SendOutcome(message, bool(reason), reason)
