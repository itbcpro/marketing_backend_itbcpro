"""Admin endpoints for agent tokens. Machine API tokens are deliberately not accepted."""

from __future__ import annotations

import uuid
from datetime import datetime

from django.http import HttpRequest
from ninja import Router, Schema, Status

from crm.agent_access import services
from crm.agent_access.models import AgentToken
from identity.authentication import EnrolledSessionAuth, JwtAuth
from workspaces.deps import resolve_workspace
from workspaces.permissions import Permission

router = Router(tags=["crm-agent-tokens"], auth=[EnrolledSessionAuth(), JwtAuth()])


class AgentTokenIn(Schema):
    name: str
    pipeline_id: uuid.UUID
    expires_in_days: int | None = None
    allow_email: bool = False
    signature_id: uuid.UUID | None = None
    channel_account_id: uuid.UUID | None = None
    allow_contact_edit: bool = False
    allow_notes_read: bool = False


class AgentTokenOut(Schema):
    id: uuid.UUID
    name: str
    pipeline_id: uuid.UUID
    created_at: datetime
    expires_at: datetime
    last_used_at: datetime | None
    revoked_at: datetime | None
    allow_email: bool
    allow_contact_edit: bool
    allow_notes_read: bool


class AgentTokenCreatedOut(Schema):
    token: AgentTokenOut
    secret: str


def _out(row: AgentToken) -> AgentTokenOut:
    return AgentTokenOut.model_validate(row, from_attributes=True)


@router.get("/agent-tokens", response=list[AgentTokenOut], operation_id="crm_agent_tokens_list")
def list_tokens(request: HttpRequest) -> list[AgentTokenOut]:
    membership = resolve_workspace(request, Permission.CRM_MANAGE_SETTINGS)
    return [_out(t) for t in services.list_tokens(membership.workspace_id)]


@router.post(
    "/agent-tokens", response={201: AgentTokenCreatedOut}, operation_id="crm_agent_tokens_create"
)
def create_token(request: HttpRequest, payload: AgentTokenIn) -> Status[AgentTokenCreatedOut]:
    membership = resolve_workspace(request, Permission.CRM_MANAGE_SETTINGS)
    row, secret = services.create_token(
        membership.workspace_id, membership.user_id, **payload.model_dump()
    )
    return Status(201, AgentTokenCreatedOut(token=_out(row), secret=secret))


@router.delete(
    "/agent-tokens/{token_id}", response={204: None}, operation_id="crm_agent_tokens_revoke"
)
def revoke_token(request: HttpRequest, token_id: uuid.UUID) -> Status[None]:
    membership = resolve_workspace(request, Permission.CRM_MANAGE_SETTINGS)
    services.revoke_token(membership.workspace_id, membership.user_id, token_id)
    return Status(204, None)
