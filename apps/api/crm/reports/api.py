"""Reports. Aggregates only; they need the reports permission and never expose message text."""

from __future__ import annotations

import uuid
from datetime import datetime

from django.http import HttpRequest
from ninja import Router, Schema

from core.errors import ValidationFailedError
from crm.reports import queries, team
from identity.authentication import api_auth
from workspaces.deps import resolve_workspace
from workspaces.permissions import Permission

router = Router(tags=["crm-reports"], auth=api_auth)


class ReportSpeed(Schema):
    count: int
    median_seconds: int | None
    p90_seconds: int | None
    average_seconds: int | None


class ReportSpeedByResponder(ReportSpeed):
    responder_type: str


class ReportSpeedByChannel(ReportSpeed):
    channel: str


class ReportResponseTime(ReportSpeed):
    waiting_now: int
    by_responder: list[ReportSpeedByResponder]
    by_channel: list[ReportSpeedByChannel]


class ReportDeliveryError(Schema):
    code: str
    count: int


class ReportDelivery(Schema):
    channel: str
    statuses: dict[str, int]
    delivery_rate: float | None
    errors: list[ReportDeliveryError]


class ReportStage(Schema):
    stage_id: uuid.UUID
    name: str
    open_count: int
    open_value_micros: int
    entered: int


class ReportPipeline(Schema):
    pipeline_id: uuid.UUID
    name: str
    stages: list[ReportStage]
    won: int
    won_value_micros: int
    lost: int
    avg_days_to_win: float | None


class ReportSource(Schema):
    source: str
    contacts: int
    won_value_micros: int


class ReportCampaign(Schema):
    campaign_id: str
    contacts: int


class ReportAttribution(Schema):
    sources: list[ReportSource]
    campaigns: list[ReportCampaign]


class ReportAgent(Schema):
    user_id: str
    name: str
    messages_sent: int
    tasks_completed: int
    deals_won: int
    won_value_micros: int
    median_first_response_seconds: int | None


def _scope(
    request: HttpRequest, since: datetime | None, until: datetime | None
) -> tuple[uuid.UUID, datetime, datetime]:
    membership = resolve_workspace(request, Permission.CRM_VIEW_REPORTS)
    start, end = queries.period(since, until)
    return membership.workspace_id, start, end


@router.get(
    "/reports/response-time", response=ReportResponseTime, operation_id="crm_report_response_time"
)
def response_time(
    request: HttpRequest, since: datetime | None = None, until: datetime | None = None
) -> dict[str, object]:
    workspace_id, start, end = _scope(request, since, until)
    return queries.response_time(workspace_id, start, end)


@router.get("/reports/delivery", response=list[ReportDelivery], operation_id="crm_report_delivery")
def delivery(
    request: HttpRequest, since: datetime | None = None, until: datetime | None = None
) -> list[dict[str, object]]:
    workspace_id, start, end = _scope(request, since, until)
    return queries.delivery(workspace_id, start, end)


@router.get("/reports/pipeline", response=list[ReportPipeline], operation_id="crm_report_pipeline")
def pipeline(
    request: HttpRequest, since: datetime | None = None, until: datetime | None = None
) -> list[dict[str, object]]:
    workspace_id, start, end = _scope(request, since, until)
    return queries.pipeline(workspace_id, start, end)


@router.get(
    "/reports/attribution", response=ReportAttribution, operation_id="crm_report_attribution"
)
def attribution(
    request: HttpRequest, since: datetime | None = None, until: datetime | None = None
) -> dict[str, object]:
    workspace_id, start, end = _scope(request, since, until)
    return queries.attribution(workspace_id, start, end)


@router.get("/reports/agents", response=list[ReportAgent], operation_id="crm_report_agents")
def agents(
    request: HttpRequest, since: datetime | None = None, until: datetime | None = None
) -> list[dict[str, object]]:
    workspace_id, start, end = _scope(request, since, until)
    return queries.agents(workspace_id, start, end)


class TeamPipelineOut(Schema):
    pipeline_id: str
    name: str
    count: int
    value_micros: int


class TeamPersonOut(Schema):
    user_id: str
    name: str
    email: str
    role: str
    sign_ins: int
    last_sign_in_at: datetime | None
    last_seen_at: datetime | None
    deals_created: int
    contacts_created: int
    stage_moves: int
    notes: int
    tasks_done: int
    calls: int
    meetings: int
    messages_sent: int
    follow_ups: int
    deals_won: int
    won_value_micros: int
    deals_lost: int
    open_deals: int
    open_value_micros: int
    stale_deals: int
    oldest_open_days: int | None
    pipelines: list[TeamPipelineOut]
    last_action: str
    last_action_at: datetime | None


class TeamTotalsOut(Schema):
    people: int
    signed_in: int
    deals_created: int
    contacts_created: int
    follow_ups: int
    messages_sent: int
    deals_won: int
    won_value_micros: int
    open_deals: int
    stale_deals: int


class TeamReportOut(Schema):
    since: datetime
    until: datetime
    totals: TeamTotalsOut
    people: list[TeamPersonOut]


class TeamDealOut(Schema):
    id: uuid.UUID
    name: str
    contact_id: uuid.UUID
    contact_name: str
    pipeline: str
    stage: str
    status: str
    value_micros: int
    currency: str
    opened_at: datetime
    days_open: int
    days_in_stage: int
    stale: bool
    last_event: str
    last_event_at: datetime | None
    last_event_by: str


@router.get("/reports/team", response=TeamReportOut, operation_id="crm_report_team")
def team_report(
    request: HttpRequest,
    since: datetime | None = None,
    until: datetime | None = None,
    pipeline_id: uuid.UUID | None = None,
) -> dict[str, object]:
    """What each person did in the period, and the deals they hold now."""
    workspace_id, start, end = _scope(request, since, until)
    return team.team(workspace_id, start, end, pipeline_id=pipeline_id)


@router.get(
    "/reports/team/{user_id}/deals",
    response=list[TeamDealOut],
    operation_id="crm_report_team_deals",
)
def team_deals(
    request: HttpRequest,
    user_id: uuid.UUID,
    pipeline_id: uuid.UUID | None = None,
    status: str = "open",
) -> list[team.DealRow]:
    """One person's deals: how long each has been open and the latest thing that happened."""
    membership = resolve_workspace(request, Permission.CRM_VIEW_REPORTS)
    if status not in ("open", "won", "lost", "abandoned", ""):
        raise ValidationFailedError("invalid status", errors={"status": "invalid_value"})
    return team.deals(membership.workspace_id, user_id, pipeline_id=pipeline_id, status=status)
