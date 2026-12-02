"""Read-only aggregates over tasks, for reports."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

from django.db.models import Count

from crm.activity.models import Activity, Task, TaskStatus


def tasks_completed_by_user(
    workspace_id: uuid.UUID, since: datetime, until: datetime
) -> dict[str, int]:
    rows = (
        Task.objects.for_workspace(workspace_id)
        .filter(status=TaskStatus.COMPLETE, completed_at__gte=since, completed_at__lt=until)
        .exclude(completed_by__isnull=True)
        .values("completed_by_id")
        .annotate(count=Count("id"))
    )
    return {str(r["completed_by_id"]): int(r["count"]) for r in rows}


HUMAN = "human"


@dataclass(frozen=True)
class LastAction:
    kind: str
    occurred_at: datetime
    actor_type: str
    actor_id: str
    data: dict[str, object]


def actions_by_actor(
    workspace_id: uuid.UUID, since: datetime, until: datetime
) -> dict[str, dict[str, int]]:
    """How many of each kind of thing every person did in the period (timeline entries)."""
    rows = (
        Activity.objects.for_workspace(workspace_id)
        .filter(actor_type=HUMAN, occurred_at__gte=since, occurred_at__lt=until)
        .values("actor_id", "kind")
        .annotate(count=Count("id"))
    )
    out: dict[str, dict[str, int]] = {}
    for row in rows:
        out.setdefault(str(row["actor_id"]), {})[str(row["kind"])] = int(row["count"])
    return out


def _latest(rows: object, key: str) -> dict[str, LastAction]:
    out: dict[str, LastAction] = {}
    for row in rows:  # type: ignore[attr-defined]
        out[str(getattr(row, key))] = LastAction(
            kind=row.kind,
            occurred_at=row.occurred_at,
            actor_type=row.actor_type,
            actor_id=row.actor_id,
            data=dict(row.data),
        )
    return out


def last_action_by_actor(workspace_id: uuid.UUID, user_ids: list[str]) -> dict[str, LastAction]:
    """The most recent thing each person did in the workspace, ever."""
    rows = (
        Activity.objects.for_workspace(workspace_id)
        .filter(actor_type=HUMAN, actor_id__in=user_ids)
        .order_by("actor_id", "-occurred_at")
        .distinct("actor_id")
    )
    return _latest(rows, "actor_id")


def last_activity_for_contacts(
    workspace_id: uuid.UUID, contact_ids: list[uuid.UUID]
) -> dict[str, LastAction]:
    """The most recent thing that happened with each contact, by anyone."""
    rows = (
        Activity.objects.for_workspace(workspace_id)
        .filter(contact_id__in=contact_ids)
        .order_by("contact_id", "-occurred_at")
        .distinct("contact_id")
    )
    return _latest(rows, "contact_id")
