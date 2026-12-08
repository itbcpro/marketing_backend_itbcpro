"""Everything an external AI agent can call (ADR 0011). Adding a route widens its reach."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any

from django.conf import settings
from django.http import HttpRequest
from ninja import Router, Schema
from ninja.security import HttpBearer
from pydantic import ConfigDict

from crm.agent_access import services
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


class AgentDealPatch(Schema):
    model_config = ConfigDict(extra="forbid")

    priority: str | None = None
    tags: list[str] | None = None
    expected_close_date: date | None = None


class AgentMoveIn(Schema):
    model_config = ConfigDict(extra="forbid")

    stage_id: uuid.UUID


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
    )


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
