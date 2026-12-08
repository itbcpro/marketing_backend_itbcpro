"""Send a message from the inbox."""

from __future__ import annotations

import uuid
from datetime import datetime

from django.http import HttpRequest
from ninja import Router, Schema, Status

from audit.actors import Actor
from core.errors import NotFoundError
from crm.consent.models import Channel, Purpose
from crm.contacts import services as contacts
from crm.inbox.selectors import visible
from crm.mailboxes import senders
from crm.sending import dns_health, domains, registry, suppression
from crm.sending.dns import SystemResolver
from crm.sending.gateway import send
from crm.sending.models import DomainRecord, SendingDomain, Suppression
from crm.templates import services as templates
from identity.authentication import api_auth
from workspaces.deps import resolve_workspace
from workspaces.models import Membership
from workspaces.permissions import Permission

router = Router(tags=["crm-sending"], auth=api_auth)


class SendIn(Schema):
    channel: str
    body: str
    subject: str = ""
    purpose: str = Purpose.TRANSACTIONAL
    idempotency_key: str = ""
    # Email only.
    cc: list[str] = []
    channel_account_id: uuid.UUID | None = None
    default_sender: bool = False  # the workspace sender, even when the writer has a mailbox
    signature_id: uuid.UUID | None = None


class SendOut(Schema):
    message_id: uuid.UUID
    status: str
    blocked: bool
    reason: str
    created_at: datetime


def _send(membership: Membership, contact_id: uuid.UUID, payload: SendIn) -> Status[SendOut]:
    data = payload.model_dump(exclude={"signature_id", "default_sender"})
    if payload.channel == Channel.EMAIL:
        if payload.channel_account_id:
            senders.ensure_usable(membership, payload.channel_account_id)
        data["own_mailbox"] = not payload.default_sender
        signed = templates.sign(
            membership.workspace_id, contact_id, payload.body, payload.signature_id
        )
        data["body"], data["options"] = signed.body, signed.options
    else:
        data["channel_account_id"] = None
    outcome = send(
        workspace_id=membership.workspace_id,
        actor=Actor.human(membership.user_id),
        contact_id=contact_id,
        **data,
    )
    message = outcome.message
    return Status(
        201,
        SendOut(
            message_id=message.pk,
            status=message.status,
            blocked=outcome.blocked,
            reason=outcome.reason,
            created_at=message.created_at,
        ),
    )


@router.post(
    "/inbox/conversations/{conversation_id}/send",
    response={201: SendOut},
    operation_id="crm_inbox_send",
)
def send_reply(
    request: HttpRequest, conversation_id: uuid.UUID, payload: SendIn
) -> Status[SendOut]:
    """Reply on one channel. A blocked reply is stored and returned with its reason (201)."""
    membership = resolve_workspace(request, Permission.CRM_SEND)
    conversation = visible(membership).filter(pk=conversation_id).first()
    if conversation is None:
        raise NotFoundError("conversation not found")
    return _send(membership, conversation.contact_id, payload)


@router.post(
    "/inbox/contacts/{contact_id}/send",
    response={201: SendOut},
    operation_id="crm_inbox_send_to_contact",
)
def send_to_contact(
    request: HttpRequest, contact_id: uuid.UUID, payload: SendIn
) -> Status[SendOut]:
    """Write to a contact who may have no conversation yet; the first send starts one.

    Goes through the same gateway as a reply, so consent, suppression, the sender's own mailbox and
    its daily limit all apply. A blocked message is stored and returned with its reason (201).
    """
    membership = resolve_workspace(request, Permission.CRM_SEND)
    contact = contacts.get_visible_contact(membership, contact_id)
    return _send(membership, contact.pk, payload)


@router.get("/inbox/channels", response=list[str], operation_id="crm_inbox_channels")
def available_channels(request: HttpRequest) -> list[str]:
    """Channels that can currently send in this deployment."""
    resolve_workspace(request, Permission.CRM_VIEW)
    return registry.channels()


class SuppressionIn(Schema):
    channel: str = "email"
    address: str
    note: str = ""


class SuppressionOut(Schema):
    id: uuid.UUID
    channel: str
    address: str
    reason: str
    note: str
    created_at: datetime


@router.get("/suppressions", response=list[SuppressionOut], operation_id="crm_suppressions_list")
def list_suppressions(request: HttpRequest) -> list[SuppressionOut]:
    membership = resolve_workspace(request, Permission.CRM_VIEW)
    rows = Suppression.objects.for_workspace(membership.workspace_id).order_by("-created_at")
    return [SuppressionOut.model_validate(r, from_attributes=True) for r in rows]


@router.post("/suppressions", response={201: SuppressionOut}, operation_id="crm_suppressions_add")
def add_suppression(request: HttpRequest, payload: SuppressionIn) -> Status[SuppressionOut]:
    membership = resolve_workspace(request, Permission.CRM_MANAGE_SETTINGS)
    row, _ = suppression.suppress(
        workspace_id=membership.workspace_id,
        actor=Actor.human(membership.user_id),
        channel=payload.channel,
        address=payload.address,
        reason="manual",
        note=payload.note,
    )
    return Status(201, SuppressionOut.model_validate(row, from_attributes=True))


@router.delete(
    "/suppressions/{suppression_id}", response={204: None}, operation_id="crm_suppressions_remove"
)
def remove_suppression(request: HttpRequest, suppression_id: uuid.UUID) -> Status[None]:
    membership = resolve_workspace(request, Permission.CRM_MANAGE_SETTINGS)
    suppression.remove(
        workspace_id=membership.workspace_id,
        actor=Actor.human(membership.user_id),
        suppression_id=suppression_id,
    )
    return Status(204, None)


class DomainIn(Schema):
    domain: str


class RecordOut(Schema):
    id: uuid.UUID
    purpose: str
    record_type: str
    name: str
    value: str
    priority: int | None
    required: bool
    status: str
    observed: str
    checked_at: datetime | None


class DomainOut(Schema):
    id: uuid.UUID
    domain: str
    status: str
    verified_at: datetime | None
    last_checked_at: datetime | None
    records: list[RecordOut]


def _domain_out(row: SendingDomain) -> DomainOut:
    records = DomainRecord.objects.filter(domain=row)
    return DomainOut(
        id=row.pk,
        domain=row.domain,
        status=row.status,
        verified_at=row.verified_at,
        last_checked_at=row.last_checked_at,
        records=[RecordOut.model_validate(r, from_attributes=True) for r in records],
    )


@router.get("/email/domains", response=list[DomainOut], operation_id="crm_domains_list")
def list_domains(request: HttpRequest) -> list[DomainOut]:
    membership = resolve_workspace(request, Permission.CRM_VIEW)
    rows = SendingDomain.objects.for_workspace(membership.workspace_id).order_by("domain")
    return [_domain_out(r) for r in rows]


@router.post("/email/domains", response={201: DomainOut}, operation_id="crm_domains_add")
def add_domain(request: HttpRequest, payload: DomainIn) -> Status[DomainOut]:
    membership = resolve_workspace(request, Permission.CRM_MANAGE_CHANNELS)
    row = domains.add_domain(
        workspace_id=membership.workspace_id,
        actor=Actor.human(membership.user_id),
        domain=payload.domain,
    )
    return Status(201, _domain_out(row))


@router.post(
    "/email/domains/{domain_id}/verify", response=DomainOut, operation_id="crm_domains_verify"
)
def verify_domain(request: HttpRequest, domain_id: uuid.UUID) -> DomainOut:
    membership = resolve_workspace(request, Permission.CRM_MANAGE_CHANNELS)
    row = domains.verify(workspace_id=membership.workspace_id, domain_id=domain_id)
    return _domain_out(row)


@router.delete(
    "/email/domains/{domain_id}", response={204: None}, operation_id="crm_domains_remove"
)
def remove_domain(request: HttpRequest, domain_id: uuid.UUID) -> Status[None]:
    membership = resolve_workspace(request, Permission.CRM_MANAGE_CHANNELS)
    domains.delete_domain(
        workspace_id=membership.workspace_id,
        actor=Actor.human(membership.user_id),
        domain_id=domain_id,
    )
    return Status(204, None)


# ---- mail authentication health ----------------------------------------------------------


class DnsHealthIn(Schema):
    domain: str
    selectors: list[str] = []


class FindingOut(Schema):
    check: str
    severity: str
    code: str
    params: dict[str, str]
    observed: str


class DnsHealthOut(Schema):
    domain: str
    status: str
    findings: list[FindingOut]


@router.post("/email/dns-health", response=DnsHealthOut, operation_id="crm_email_dns_health")
def dns_health_check(request: HttpRequest, payload: DnsHealthIn) -> DnsHealthOut:
    """Judge the SPF, DKIM and DMARC a domain publishes, with a code and fix hint per problem."""
    resolve_workspace(request, Permission.CRM_MANAGE_CHANNELS)
    domain = domains.normalise(payload.domain)
    report = dns_health.check_domain(domain, SystemResolver(), payload.selectors)
    return DnsHealthOut(
        domain=domain,
        status=report.status,
        findings=[FindingOut.model_validate(f, from_attributes=True) for f in report.findings],
    )
