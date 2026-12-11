"""Notes about the deals of a token's pipeline, read only (ADR 0011).

Notes written about a deal of that pipeline, and the notes on the contact of such a deal. A
contact's note is reported against the deal asked for, or for the whole pipeline against the
contact's newest deal there.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from core.errors import PermissionDeniedError
from crm.activity import services as activity
from crm.agent_access import services
from crm.agent_access.models import AgentToken
from workspaces.models import Membership

MAX_PAGE = 200
NO_AUTHOR = "System"


def _allowed(token: AgentToken) -> None:
    if not token.allow_notes_read:
        raise PermissionDeniedError()


def _named(
    token: AgentToken, rows: list[Any], deal_of_contact: dict[uuid.UUID, uuid.UUID]
) -> list[dict[str, Any]]:
    ids = {n.author_id for n in rows if n.author_id}
    people = Membership.objects.filter(workspace_id=token.workspace_id, user_id__in=ids)
    names = {m.user_id: m.user.full_name for m in people.select_related("user")}
    return [
        {
            "id": n.pk,
            "deal_id": n.opportunity_id or deal_of_contact[n.contact_id],
            "created_at": n.created_at,
            "author_name": names.get(n.author_id, NO_AUTHOR),
            "body": n.body,
        }
        for n in rows
    ]


def of_deal(
    token: AgentToken, deal_id: uuid.UUID, *, since: datetime | None, limit: int, offset: int
) -> list[dict[str, Any]]:
    _allowed(token)
    deal = services.get_deal(token, deal_id)
    rows = activity.deal_notes(
        token.workspace_id,
        [deal.pk],
        [deal.contact_id],
        since=since,
        limit=max(1, min(limit, MAX_PAGE)),
        offset=max(0, offset),
    )
    return _named(token, rows, {deal.contact_id: deal.pk})


def of_pipeline(
    token: AgentToken, *, since: datetime | None, limit: int, offset: int
) -> list[dict[str, Any]]:
    _allowed(token)
    deals = services.deals_of(token, stage_id=None, status=None)
    newest = {c: pk for pk, c in deals.order_by("created_at").values_list("pk", "contact_id")}
    rows = activity.deal_notes(
        token.workspace_id,
        deals.values("pk"),
        list(newest),
        since=since,
        limit=max(1, min(limit, MAX_PAGE)),
        offset=max(0, offset),
    )
    return _named(token, rows, newest)
