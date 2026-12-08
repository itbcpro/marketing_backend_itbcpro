"""Template use cases and rendering (public surface of the module)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from html import escape
from typing import Any

from django.db import IntegrityError, transaction
from django.utils import timezone

from audit.actors import Actor
from audit.services import record_event
from core.errors import ConflictError, NotFoundError, ValidationFailedError
from crm.consent.models import Channel
from crm.contacts import services as contacts
from crm.fields import services as fields
from crm.fields import templating
from crm.pipelines import services as pipelines
from crm.sending import unsubscribe
from crm.templates import signature_html, signature_images, signatures
from crm.templates.models import EmailSignature, MessageTemplate, TemplateKind

NAME_LIMIT = 120
SUBJECT_LIMIT = 300
BODY_LIMIT = 50_000
CONTACT_KEYS = (
    "first_name",
    "last_name",
    "full_name",
    "email",
    "phone",
    "city",
    "state",
    "postal_code",
    "country",
    "source",
    "contact_type",
)
COMPANY_KEYS = ("name", "email", "phone", "website")
OPPORTUNITY = "opportunity"
OPPORTUNITY_KEYS = (
    "name",
    "value",
    "currency",
    "stage",
    "pipeline",
    "source",
    "expected_close_date",
    "owner_name",
)
MICROS = 1_000_000
# Message options read at delivery (see crm.sending.delivery).
SIGNATURE_HTML = "signature_html"
SIGNATURE_TEXT = "signature_text"
MESSAGE_HTML = "body_html"  # the whole designed email, signature included
SYSTEM_KEYS = ("unsubscribe_url",)
NAMESPACES = ("contact", "company", "workspace_values", "system", OPPORTUNITY)


@dataclass(frozen=True)
class Rendered:
    subject: str
    body: str
    # Send options carrying the designed signature, for the gateway.
    options: dict[str, str] = field(default_factory=dict)


def _text(value: Any) -> str:
    """How a stored value reads inside a sentence."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, list):
        return ", ".join(str(v) for v in value)
    if isinstance(value, dict):
        return f"{value.get('amount', '')} {value.get('currency', '')}".strip()
    return str(value)


def known_keys(workspace_id: uuid.UUID, *, deal: bool = False) -> dict[str, set[str]]:
    """Every merge field the workspace can use right now, by namespace.

    ``deal`` adds the opportunity fields, which only mean something where a deal is known.
    """
    custom = {d.key for d in fields.list_definitions(workspace_id, "contact")}
    known = {
        "contact": {*CONTACT_KEYS, *custom},
        "company": set(COMPANY_KEYS),
        "workspace_values": set(fields.workspace_values(workspace_id)),
        "system": set(SYSTEM_KEYS),
    }
    if deal:
        own = {d.key for d in fields.list_definitions(workspace_id, OPPORTUNITY)}
        known[OPPORTUNITY] = {*OPPORTUNITY_KEYS, *own}
    return known


def check_references(workspace_id: uuid.UUID, *texts: str, deal: bool = False) -> dict[str, str]:
    """Merge fields used in the texts that do not exist, as ``{"ns.key": "unknown_key"}``."""
    known = known_keys(workspace_id, deal=deal)
    problems: dict[str, str] = {}
    for text in texts:
        for namespace, key in templating.referenced_keys(text):
            if key not in known.get(namespace, set()):
                problems[f"{namespace}.{key}"] = (
                    "unknown_namespace" if namespace not in known else "unknown_key"
                )
    return problems


def build_context(workspace_id: uuid.UUID, contact_id: uuid.UUID) -> dict[str, dict[str, Any]]:
    contact = contacts.get_contact(workspace_id, contact_id)
    item = contacts.serialise_contacts(workspace_id, [contact])[0]
    company: dict[str, Any] = {}
    if contact.company_id:
        found = contacts.get_company(workspace_id, contact.company_id)
        company = {key: getattr(found, key) for key in COMPANY_KEYS}
    return {
        "contact": {
            **{key: _text(item.get(key)) for key in CONTACT_KEYS},
            **{key: _text(value) for key, value in item["custom"].items()},
        },
        "company": company,
        "workspace_values": fields.workspace_values(workspace_id),
        "system": {"unsubscribe_url": unsubscribe.page_url_for(workspace_id, contact_id)},
    }


def _deal_context(
    workspace_id: uuid.UUID, contact_id: uuid.UUID, opportunity_id: uuid.UUID
) -> dict[str, str]:
    try:
        deal = pipelines.get_opportunity(workspace_id, opportunity_id)
    except NotFoundError:
        return {}  # deleted since the automation started: its fields read as empty
    if deal.contact_id != contact_id:
        return {}
    custom = fields.get_values(workspace_id, OPPORTUNITY, [deal.pk]).get(deal.pk, {})
    owner = deal.assigned_to
    return {
        **{key: _text(value) for key, value in custom.items()},
        "name": deal.name,
        "value": f"{deal.value_micros / MICROS:,.2f}",
        "currency": deal.currency,
        "stage": deal.stage.name,
        "pipeline": deal.pipeline.name,
        "source": deal.source,
        "expected_close_date": _text(deal.expected_close_date),
        "owner_name": owner.full_name if owner else "",
    }


def _signed(
    workspace_id: uuid.UUID,
    body: str,
    context: dict[str, dict[str, Any]],
    signature_id: uuid.UUID | None,
) -> tuple[str, dict[str, str]]:
    """The text with the signature under it, and the options that carry its designed form."""
    if signature_id is None:
        return body, {}
    signature = signatures.find(workspace_id, signature_id)
    text = templating.render(signature.body, context)
    options = {}
    if signature.html:
        options = {
            SIGNATURE_HTML: templating.render(signature.html, context, html=True),
            SIGNATURE_TEXT: text,
        }
    return f"{body.rstrip()}\n\n{text}", options


def render_text(
    workspace_id: uuid.UUID,
    contact_id: uuid.UUID,
    *,
    subject: str,
    body: str,
    opportunity_id: uuid.UUID | None = None,
    signature_id: uuid.UUID | None = None,
    html: str = "",
) -> Rendered:
    """Fill the merge fields for one recipient and put the chosen signature underneath.

    ``html`` is a designed message: it replaces ``body``, which is then derived from it.
    """
    context = build_context(workspace_id, contact_id)
    if opportunity_id is not None:
        context[OPPORTUNITY] = _deal_context(workspace_id, contact_id, opportunity_id)
    page, written = "", templating.render(body, context)
    if html:
        safe = signature_html.clean(html)[0]
        # Cleaned again after filling: a link taken from a field must still be a safe one.
        page, written = signature_html.clean(templating.render(safe, context, html=True))
    text, options = _signed(workspace_id, written, context, signature_id)
    if page:
        plain = text.removeprefix(written.rstrip()).strip()
        sign_off = options.get(SIGNATURE_HTML) or escape(plain).replace("\n", "<br>")
        options = {MESSAGE_HTML: f"{page}<br><br>{sign_off}" if sign_off else page}
    return Rendered(templating.render(subject, context), text, options)


def sign(
    workspace_id: uuid.UUID, contact_id: uuid.UUID, body: str, signature_id: uuid.UUID | None
) -> Rendered:
    """Add a signature under a message a person has already written out (merge fields in the
    message itself are left as typed)."""
    if signature_id is None:
        return Rendered("", body)
    signatures.get(workspace_id, signature_id)
    context = build_context(workspace_id, contact_id)
    text, options = _signed(workspace_id, body, context, signature_id)
    return Rendered("", text, options)


# ---- signatures (see crm.templates.signatures) --------------------------------------------

list_signatures = signatures.list_signatures
get_signature = signatures.get
archive_signature = signatures.archive
upload_signature_image = signature_images.upload
signature_image_url = signature_images.url_of


def save_signature(
    *,
    workspace_id: uuid.UUID,
    actor: Actor,
    name: str,
    body: str,
    html: str = "",
    is_default: bool = False,
    signature_id: uuid.UUID | None = None,
) -> EmailSignature:
    values = signatures.clean(name, body, html)
    problems = check_references(workspace_id, values["body"], values["html"])
    if problems:
        raise ValidationFailedError("unknown merge fields", errors=problems)
    return signatures.save(
        workspace_id=workspace_id,
        actor=actor,
        values=values,
        is_default=is_default,
        signature_id=signature_id,
    )


def _clean(
    workspace_id: uuid.UUID, *, name: str, kind: str, channel: str, subject: str, body: str
) -> dict[str, str]:
    errors: dict[str, str] = {}
    if not name.strip() or len(name.strip()) > NAME_LIMIT:
        errors["name"] = "required" if not name.strip() else "too_long"
    if kind not in TemplateKind.values:
        errors["kind"] = "invalid_value"
    if channel and channel not in Channel.values:
        errors["channel"] = "invalid_value"
    if len(subject) > SUBJECT_LIMIT:
        errors["subject"] = "too_long"
    if not body.strip() or len(body) > BODY_LIMIT:
        errors["body"] = "required" if not body.strip() else "too_long"
    if errors:
        raise ValidationFailedError("invalid template", errors=errors)
    # A template may speak about a deal; it reads empty where none is known.
    problems = check_references(workspace_id, subject, body, deal=True)
    if problems:
        raise ValidationFailedError("unknown merge fields", errors=problems)
    return {
        "name": name.strip(),
        "kind": kind,
        "channel": channel,
        "subject": subject.strip(),
        "body": body,
    }


def create(
    *,
    workspace_id: uuid.UUID,
    actor: Actor,
    name: str,
    body: str,
    kind: str = TemplateKind.TEMPLATE,
    channel: str = "",
    subject: str = "",
) -> MessageTemplate:
    clean = _clean(workspace_id, name=name, kind=kind, channel=channel, subject=subject, body=body)
    try:
        with transaction.atomic():
            row = MessageTemplate.objects.create(
                workspace_id=workspace_id,
                created_by_id=uuid.UUID(actor.id) if actor.type == "human" else None,
                **clean,
            )
            record_event(
                action="crm.template.created",
                actor=actor,
                workspace_id=workspace_id,
                target_type="crm_template",
                target_id=row.pk,
            )
    except IntegrityError as exc:
        raise ConflictError("template name exists", errors={"name": "duplicate"}) from exc
    return row


def get(workspace_id: uuid.UUID, template_id: uuid.UUID) -> MessageTemplate:
    found = MessageTemplate.objects.for_workspace(workspace_id).filter(pk=template_id).first()
    if found is None:
        raise NotFoundError("template not found")
    return found


def update(
    *, workspace_id: uuid.UUID, actor: Actor, template_id: uuid.UUID, data: dict[str, Any]
) -> MessageTemplate:
    row = get(workspace_id, template_id)
    merged = {
        "name": row.name,
        "kind": row.kind,
        "channel": row.channel,
        "subject": row.subject,
        "body": row.body,
        **data,
    }
    clean = _clean(workspace_id, **merged)
    try:
        with transaction.atomic():
            for key, value in clean.items():
                setattr(row, key, value)
            row.save()
            record_event(
                action="crm.template.updated",
                actor=actor,
                workspace_id=workspace_id,
                target_type="crm_template",
                target_id=row.pk,
            )
    except IntegrityError as exc:
        raise ConflictError("template name exists", errors={"name": "duplicate"}) from exc
    return row


def archive(*, workspace_id: uuid.UUID, actor: Actor, template_id: uuid.UUID) -> None:
    row = get(workspace_id, template_id)
    row.archived_at = timezone.now()
    row.save(update_fields=["archived_at", "updated_at"])
    record_event(
        action="crm.template.archived",
        actor=actor,
        workspace_id=workspace_id,
        target_type="crm_template",
        target_id=row.pk,
    )


def list_templates(
    workspace_id: uuid.UUID, *, kind: str | None = None, channel: str | None = None
) -> list[MessageTemplate]:
    rows = MessageTemplate.objects.for_workspace(workspace_id).filter(archived_at__isnull=True)
    if kind:
        rows = rows.filter(kind=kind)
    if channel:
        rows = rows.filter(channel__in=[channel, ""])
    return list(rows)


def render(*, workspace_id: uuid.UUID, template_id: uuid.UUID, contact_id: uuid.UUID) -> Rendered:
    row = get(workspace_id, template_id)
    return render_text(workspace_id, contact_id, subject=row.subject, body=row.body)
