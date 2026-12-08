"""Message templates and snippets."""

from __future__ import annotations

import uuid
from datetime import datetime

from django.http import HttpRequest
from ninja import File, Router, Schema, Status
from ninja.files import UploadedFile

from audit.actors import Actor
from crm.contacts import services as contacts
from crm.templates import services
from crm.templates.models import EmailSignature, MessageTemplate, TemplateKind
from identity.authentication import api_auth
from workspaces.deps import resolve_workspace
from workspaces.permissions import Permission

router = Router(tags=["crm-templates"], auth=api_auth)


class TemplateIn(Schema):
    name: str
    body: str
    kind: str = TemplateKind.TEMPLATE
    channel: str = ""
    subject: str = ""


class TemplatePatch(Schema):
    name: str | None = None
    body: str | None = None
    kind: str | None = None
    channel: str | None = None
    subject: str | None = None


class TemplateOut(Schema):
    id: uuid.UUID
    name: str
    kind: str
    channel: str
    subject: str
    body: str
    created_at: datetime
    updated_at: datetime


class PreviewIn(Schema):
    contact_id: uuid.UUID
    subject: str | None = None
    body: str | None = None


class PreviewOut(Schema):
    subject: str
    body: str


class FieldsOut(Schema):
    namespaces: dict[str, list[str]]


def _out(row: MessageTemplate) -> TemplateOut:
    return TemplateOut.model_validate(row, from_attributes=True)


@router.get("/templates", response=list[TemplateOut], operation_id="crm_templates_list")
def list_templates(
    request: HttpRequest, kind: str | None = None, channel: str | None = None
) -> list[TemplateOut]:
    membership = resolve_workspace(request, Permission.CRM_VIEW)
    rows = services.list_templates(membership.workspace_id, kind=kind, channel=channel)
    return [_out(r) for r in rows]


@router.get("/template-fields", response=FieldsOut, operation_id="crm_template_fields")
def merge_fields(request: HttpRequest, deal: bool = False) -> FieldsOut:
    """Every merge field the workspace can use, for the editor's picker."""
    membership = resolve_workspace(request, Permission.CRM_VIEW)
    known = services.known_keys(membership.workspace_id, deal=deal)
    return FieldsOut(namespaces={ns: sorted(keys) for ns, keys in known.items()})


@router.post("/templates", response={201: TemplateOut}, operation_id="crm_templates_create")
def create_template(request: HttpRequest, payload: TemplateIn) -> Status[TemplateOut]:
    membership = resolve_workspace(request, Permission.CRM_EDIT)
    row = services.create(
        workspace_id=membership.workspace_id,
        actor=Actor.human(membership.user_id),
        **payload.model_dump(),
    )
    return Status(201, _out(row))


@router.get("/templates/{template_id}", response=TemplateOut, operation_id="crm_templates_get")
def get_template(request: HttpRequest, template_id: uuid.UUID) -> TemplateOut:
    membership = resolve_workspace(request, Permission.CRM_VIEW)
    return _out(services.get(membership.workspace_id, template_id))


@router.patch("/templates/{template_id}", response=TemplateOut, operation_id="crm_templates_update")
def update_template(
    request: HttpRequest, template_id: uuid.UUID, payload: TemplatePatch
) -> TemplateOut:
    membership = resolve_workspace(request, Permission.CRM_EDIT)
    row = services.update(
        workspace_id=membership.workspace_id,
        actor=Actor.human(membership.user_id),
        template_id=template_id,
        data=payload.model_dump(exclude_unset=True, exclude_none=True),
    )
    return _out(row)


@router.delete(
    "/templates/{template_id}", response={204: None}, operation_id="crm_templates_archive"
)
def archive_template(request: HttpRequest, template_id: uuid.UUID) -> Status[None]:
    membership = resolve_workspace(request, Permission.CRM_EDIT)
    services.archive(
        workspace_id=membership.workspace_id,
        actor=Actor.human(membership.user_id),
        template_id=template_id,
    )
    return Status(204, None)


@router.post(
    "/templates/{template_id}/preview", response=PreviewOut, operation_id="crm_templates_preview"
)
def preview(request: HttpRequest, template_id: uuid.UUID, payload: PreviewIn) -> PreviewOut:
    """Render with a real contact's data (the contact must be visible to the caller)."""
    membership = resolve_workspace(request, Permission.CRM_VIEW)
    contacts.get_visible_contact(membership, payload.contact_id)
    row = services.get(membership.workspace_id, template_id)
    rendered = services.render_text(
        membership.workspace_id,
        payload.contact_id,
        subject=row.subject if payload.subject is None else payload.subject,
        body=row.body if payload.body is None else payload.body,
    )
    return PreviewOut(subject=rendered.subject, body=rendered.body)


class SignatureIn(Schema):
    name: str
    body: str = ""  # plain text; ignored when html is given
    html: str = ""
    is_default: bool = False


class SignatureOut(Schema):
    id: uuid.UUID
    name: str
    body: str
    html: str
    is_default: bool


class SignatureImageOut(Schema):
    url: str
    width: int
    height: int


def _signature(row: EmailSignature) -> SignatureOut:
    return SignatureOut.model_validate(row, from_attributes=True)


@router.get("/email/signatures", response=list[SignatureOut], operation_id="crm_signatures_list")
def list_signatures(request: HttpRequest) -> list[SignatureOut]:
    membership = resolve_workspace(request, Permission.CRM_VIEW)
    return [_signature(r) for r in services.list_signatures(membership.workspace_id)]


@router.post(
    "/email/signatures", response={201: SignatureOut}, operation_id="crm_signatures_create"
)
def create_signature(request: HttpRequest, payload: SignatureIn) -> Status[SignatureOut]:
    membership = resolve_workspace(request, Permission.CRM_EDIT)
    row = services.save_signature(
        workspace_id=membership.workspace_id,
        actor=Actor.human(membership.user_id),
        **payload.model_dump(),
    )
    return Status(201, _signature(row))


@router.post(
    "/email/signature-images",
    response={201: SignatureImageOut},
    operation_id="crm_signature_image_upload",
)
def upload_signature_image(
    request: HttpRequest, file: File[UploadedFile]
) -> Status[SignatureImageOut]:
    membership = resolve_workspace(request, Permission.CRM_EDIT)
    row = services.upload_signature_image(
        workspace_id=membership.workspace_id,
        actor=Actor.human(membership.user_id),
        data=file.read(),
    )
    url = services.signature_image_url(row)
    return Status(201, SignatureImageOut(url=url, width=row.width, height=row.height))


@router.put(
    "/email/signatures/{signature_id}",
    response=SignatureOut,
    operation_id="crm_signatures_update",
)
def update_signature(
    request: HttpRequest, signature_id: uuid.UUID, payload: SignatureIn
) -> SignatureOut:
    membership = resolve_workspace(request, Permission.CRM_EDIT)
    row = services.save_signature(
        workspace_id=membership.workspace_id,
        actor=Actor.human(membership.user_id),
        signature_id=signature_id,
        **payload.model_dump(),
    )
    return _signature(row)


@router.delete(
    "/email/signatures/{signature_id}",
    response={204: None},
    operation_id="crm_signatures_archive",
)
def archive_signature(request: HttpRequest, signature_id: uuid.UUID) -> Status[None]:
    membership = resolve_workspace(request, Permission.CRM_EDIT)
    services.archive_signature(
        workspace_id=membership.workspace_id,
        actor=Actor.human(membership.user_id),
        signature_id=signature_id,
    )
    return Status(204, None)
