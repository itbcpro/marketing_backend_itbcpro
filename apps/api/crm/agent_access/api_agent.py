"""Everything an external AI agent can call (ADR 0011). Adding a route widens its reach."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any

from django.conf import settings
from django.http import HttpRequest
from ninja import Router, Schema, Status
from ninja.security import HttpBearer
from pydantic import ConfigDict, Field

from crm.agent_access import contact_edits, emails, notes, services
from crm.agent_access.models import AgentToken

MAX_PAGE = 200


class AgentAuth(HttpBearer):
    def authenticate(self, request: HttpRequest, token: str) -> AgentToken | None:
        return services.authenticate(token)


router = Router(tags=["crm-agent"], auth=AgentAuth())


class AgentStageOut(Schema):
    id: uuid.UUID
    name: str
    position: int


class AgentPipelineOut(Schema):
    id: uuid.UUID
    name: str
    stages: list[AgentStageOut]
    editable_fields: list[str]
    can_propose_email: bool
    can_edit_contacts: bool
    can_read_notes: bool


class AgentDealOut(Schema):
    """No contact, owner, source or custom fields: the agent gets only what it needs."""

    id: uuid.UUID
    name: str
    stage_id: uuid.UUID
    status: str
    priority: str
    tags: list[str]
    expected_close_date: date | None
    value_micros: int
    currency: str
    last_stage_change_at: datetime
    created_at: datetime
    assigned_to: uuid.UUID | None = Field(default=None, validation_alias="assigned_to_id")


class AgentPersonOut(Schema):
    id: uuid.UUID
    name: str


class AgentDealPatch(Schema):
    model_config = ConfigDict(extra="forbid")

    priority: str | None = None
    tags: list[str] | None = None
    expected_close_date: date | None = None
    assigned_to: uuid.UUID | None = None


class AgentMoveIn(Schema):
    model_config = ConfigDict(extra="forbid")

    stage_id: uuid.UUID


class AgentContactPatch(Schema):
    model_config = ConfigDict(extra="forbid")

    first_name: str | None = None
    last_name: str | None = None
    email: str | None = None
    phone: str | None = None
    address: str | None = None
    city: str | None = None
    state: str | None = None
    postal_code: str | None = None
    country: str | None = None
    custom: dict[str, Any] | None = None


class AgentContactOut(Schema):
    first_name: str
    last_name: str
    email: str
    phone: str
    address: str
    city: str
    state: str
    postal_code: str
    country: str
    custom: dict[str, Any]
    custom_keys: list[str]


class AgentNoteOut(Schema):
    id: uuid.UUID
    deal_id: uuid.UUID
    created_at: datetime
    author_name: str
    body: str


class AgentEmailIn(Schema):
    model_config = ConfigDict(extra="forbid")

    subject: str
    body: str


class AgentEmailOut(Schema):
    id: uuid.UUID
    deal_id: uuid.UUID
    subject: str
    body: str
    status: str
    reason: str
    created_at: datetime


def _email(row: Any) -> AgentEmailOut:
    words = row.effective_payload
    status, reason = emails.outcome(row)
    return AgentEmailOut(
        id=row.pk,
        deal_id=words["deal_id"],
        subject=words["subject"],
        body=words["body"],
        status=status,
        reason=reason,
        created_at=row.created_at,
    )


def _token(request: HttpRequest) -> AgentToken:
    token: AgentToken = request.auth  # type: ignore[attr-defined]
    return token


def _deal(row: Any) -> AgentDealOut:
    return AgentDealOut.model_validate(row, from_attributes=True)


@router.get("/pipeline", response=AgentPipelineOut, operation_id="crm_agent_pipeline")
def pipeline(request: HttpRequest) -> AgentPipelineOut:
    row = services.pipeline_of(_token(request))
    return AgentPipelineOut(
        id=row.pk,
        name=row.name,
        stages=[AgentStageOut(id=s.pk, name=s.name, position=s.position) for s in row.stages.all()],
        editable_fields=list(settings.CRM_AGENT_EDITABLE_FIELDS),
        can_propose_email=_token(request).allow_email,
        can_edit_contacts=_token(request).allow_contact_edit,
        can_read_notes=_token(request).allow_notes_read,
    )


@router.get("/team", response=list[AgentPersonOut], operation_id="crm_agent_team")
def team(request: HttpRequest) -> list[AgentPersonOut]:
    """The people a deal can be assigned to."""
    return [
        AgentPersonOut(id=m.user_id, name=m.user.full_name or m.user.email)
        for m in services.team_of(_token(request))
    ]


@router.get("/deals", response=list[AgentDealOut], operation_id="crm_agent_deals_list")
def list_deals(
    request: HttpRequest,
    stage_id: uuid.UUID | None = None,
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[AgentDealOut]:
    rows = services.deals_of(_token(request), stage_id=stage_id, status=status)
    start = max(0, offset)
    return [_deal(r) for r in rows[start : start + max(1, min(limit, MAX_PAGE))]]


@router.get("/deals/{deal_id}", response=AgentDealOut, operation_id="crm_agent_deals_get")
def get_deal(request: HttpRequest, deal_id: uuid.UUID) -> AgentDealOut:
    return _deal(services.get_deal(_token(request), deal_id))


@router.patch("/deals/{deal_id}", response=AgentDealOut, operation_id="crm_agent_deals_update")
def update_deal(request: HttpRequest, deal_id: uuid.UUID, payload: AgentDealPatch) -> AgentDealOut:
    changes = payload.model_dump(exclude_unset=True)
    return _deal(services.update_deal(_token(request), deal_id, changes))


@router.post("/deals/{deal_id}/move", response=AgentDealOut, operation_id="crm_agent_deals_move")
def move_deal(request: HttpRequest, deal_id: uuid.UUID, payload: AgentMoveIn) -> AgentDealOut:
    return _deal(services.move_deal(_token(request), deal_id, payload.stage_id))


@router.get(
    "/deals/{deal_id}/notes", response=list[AgentNoteOut], operation_id="crm_agent_notes_of_deal"
)
def deal_notes(
    request: HttpRequest,
    deal_id: uuid.UUID,
    since: datetime | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[AgentNoteOut]:
    rows = notes.of_deal(_token(request), deal_id, since=since, limit=limit, offset=offset)
    return [AgentNoteOut(**row) for row in rows]


@router.get("/notes", response=list[AgentNoteOut], operation_id="crm_agent_notes_of_pipeline")
def pipeline_notes(
    request: HttpRequest, since: datetime | None = None, limit: int = 50, offset: int = 0
) -> list[AgentNoteOut]:
    rows = notes.of_pipeline(_token(request), since=since, limit=limit, offset=offset)
    return [AgentNoteOut(**row) for row in rows]


@router.get(
    "/deals/{deal_id}/contact", response=AgentContactOut, operation_id="crm_agent_contacts_get"
)
def get_contact(request: HttpRequest, deal_id: uuid.UUID) -> AgentContactOut:
    return AgentContactOut(**contact_edits.read(_token(request), deal_id))


@router.patch(
    "/deals/{deal_id}/contact",
    response=AgentContactOut,
    operation_id="crm_agent_contacts_update",
)
def update_contact(
    request: HttpRequest, deal_id: uuid.UUID, payload: AgentContactPatch
) -> AgentContactOut:
    changes = payload.model_dump(exclude_unset=True)
    return AgentContactOut(**contact_edits.update(_token(request), deal_id, changes))


@router.post(
    "/deals/{deal_id}/emails",
    response={202: AgentEmailOut},
    operation_id="crm_agent_emails_propose",
)
def propose_email(
    request: HttpRequest, deal_id: uuid.UUID, payload: AgentEmailIn
) -> Status[AgentEmailOut]:
    row = emails.propose(_token(request), deal_id, payload.subject, payload.body)
    return Status(202, _email(row))


@router.get(
    "/deals/{deal_id}/emails", response=list[AgentEmailOut], operation_id="crm_agent_emails_list"
)
def list_emails(request: HttpRequest, deal_id: uuid.UUID) -> list[AgentEmailOut]:
    return [_email(r) for r in emails.of_deal(_token(request), deal_id)]


@router.get("/emails/{email_id}", response=AgentEmailOut, operation_id="crm_agent_emails_get")
def get_email(request: HttpRequest, email_id: uuid.UUID) -> AgentEmailOut:
    return _email(emails.get(_token(request), email_id))
