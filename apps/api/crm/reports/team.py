"""Team performance: what each person in the workspace did in a period, and the deals they hold.

Every number comes from records that already exist: sign-ins from the audit log, actions from the
contact timeline (written for every change a person makes), messages from the inbox and deals
from the pipelines. Imports and automations are not people, so they never count for anyone.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from django.utils import timezone

from crm.activity import services as activity
from crm.inbox import services as inbox
from crm.pipelines import services as pipelines
from identity.sign_ins import sign_ins
from workspaces.models import Membership

SECONDS_PER_DAY = 86_400

# Timeline kinds counted for each column of the report.
CREATED_DEALS = "opportunity.created"
CREATED_CONTACTS = "contact.created"
STAGE_MOVES = "opportunity.stage_changed"
NOTES = "note.added"
TASKS_DONE = "task.completed"
CALLS = "call.completed"
MEETINGS = "appointment.booked"
# What counts as following up with a customer.
FOLLOW_UP_KINDS = (STAGE_MOVES, NOTES, TASKS_DONE, CALLS, MEETINGS)


@dataclass
class Person:
    user_id: str
    name: str
    email: str
    role: str
    sign_ins: int = 0
    last_sign_in_at: datetime | None = None
    last_seen_at: datetime | None = None
    deals_created: int = 0
    contacts_created: int = 0
    stage_moves: int = 0
    notes: int = 0
    tasks_done: int = 0
    calls: int = 0
    meetings: int = 0
    messages_sent: int = 0
    follow_ups: int = 0
    deals_won: int = 0
    won_value_micros: int = 0
    deals_lost: int = 0
    open_deals: int = 0
    open_value_micros: int = 0
    stale_deals: int = 0
    oldest_open_days: int | None = None
    pipelines: list[dict[str, Any]] = field(default_factory=list)
    last_action: str = ""
    last_action_at: datetime | None = None


def _days_since(moment: datetime | None, now: datetime) -> int | None:
    return (
        None if moment is None else max(int((now - moment).total_seconds() // SECONDS_PER_DAY), 0)
    )


def team(
    workspace_id: uuid.UUID,
    since: datetime,
    until: datetime,
    *,
    pipeline_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    now = timezone.now()
    members = list(
        Membership.objects.filter(workspace_id=workspace_id)
        .select_related("user")
        .order_by("user__full_name", "user__email")
    )
    ids = [str(m.user_id) for m in members]
    actions = activity.actions_by_actor(workspace_id, since, until)
    sent = inbox.messages_by_sender(workspace_id, since, until)
    won = pipelines.won_by_owner(workspace_id, since, until)
    lost = pipelines.lost_by_owner(workspace_id, since, until)
    holding = pipelines.open_by_owner(workspace_id, pipeline_id)
    stale = pipelines.stale_by_owner(workspace_id, pipeline_id)
    last = activity.last_action_by_actor(workspace_id, ids)
    logins = sign_ins(ids, since, until)

    people: list[Person] = []
    for member in members:
        key = str(member.user_id)
        did = actions.get(key, {})
        held = holding.get(key, {"count": 0, "value_micros": 0, "pipelines": []})
        login = logins.get(key)
        oldest = min(
            (p["oldest_opened_at"] for p in held["pipelines"] if p["oldest_opened_at"]),
            default=None,
        )
        person = Person(
            user_id=key,
            name=member.user.full_name or member.user.email,
            email=member.user.email,
            role=member.role,
            sign_ins=login.count if login else 0,
            last_sign_in_at=login.last_sign_in_at if login else None,
            last_seen_at=login.last_seen_at if login else None,
            deals_created=did.get(CREATED_DEALS, 0),
            contacts_created=did.get(CREATED_CONTACTS, 0),
            stage_moves=did.get(STAGE_MOVES, 0),
            notes=did.get(NOTES, 0),
            tasks_done=did.get(TASKS_DONE, 0),
            calls=did.get(CALLS, 0),
            meetings=did.get(MEETINGS, 0),
            messages_sent=sent.get(key, 0),
            deals_won=int(won.get(key, {}).get("count", 0)),
            won_value_micros=int(won.get(key, {}).get("value_micros", 0)),
            deals_lost=lost.get(key, 0),
            open_deals=int(held["count"]),
            open_value_micros=int(held["value_micros"]),
            stale_deals=stale.get(key, 0),
            oldest_open_days=_days_since(oldest, now),
            pipelines=[
                {k: v for k, v in p.items() if k != "oldest_opened_at"} for p in held["pipelines"]
            ],
        )
        person.follow_ups = sum(did.get(kind, 0) for kind in FOLLOW_UP_KINDS) + person.messages_sent
        if key in last:
            person.last_action, person.last_action_at = last[key].kind, last[key].occurred_at
        people.append(person)

    totals = {
        "people": len(people),
        "signed_in": sum(1 for p in people if p.sign_ins > 0),
        "deals_created": sum(p.deals_created for p in people),
        "contacts_created": sum(p.contacts_created for p in people),
        "follow_ups": sum(p.follow_ups for p in people),
        "messages_sent": sum(p.messages_sent for p in people),
        "deals_won": sum(p.deals_won for p in people),
        "won_value_micros": sum(p.won_value_micros for p in people),
        "open_deals": sum(p.open_deals for p in people),
        "stale_deals": sum(p.stale_deals for p in people),
    }
    return {"since": since, "until": until, "totals": totals, "people": people}


@dataclass(frozen=True)
class DealRow:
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


def deals(
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    *,
    pipeline_id: uuid.UUID | None = None,
    status: str = "open",
) -> list[DealRow]:
    """One person's deals with how long they have been open and the latest thing that happened."""
    now = timezone.now()
    rows, stale = pipelines.deals_of_owner(
        workspace_id, user_id, pipeline_id=pipeline_id, status=status
    )
    latest = activity.last_activity_for_contacts(workspace_id, [r.contact_id for r in rows])
    names = {
        str(m.user_id): m.user.full_name or m.user.email
        for m in Membership.objects.filter(workspace_id=workspace_id).select_related("user")
    }
    out = []
    for row in rows:
        event = latest.get(str(row.contact_id))
        out.append(
            DealRow(
                id=row.pk,
                name=row.name,
                contact_id=row.contact_id,
                contact_name=row.contact.full_name,
                pipeline=row.pipeline.name,
                stage=row.stage.name,
                status=row.status,
                value_micros=row.value_micros,
                currency=row.currency,
                opened_at=row.created_at,
                days_open=_days_since(row.created_at, now) or 0,
                days_in_stage=_days_since(row.last_stage_change_at, now) or 0,
                stale=row.pk in stale,
                last_event=event.kind if event else "",
                last_event_at=event.occurred_at if event else None,
                last_event_by=(
                    names.get(event.actor_id, "")
                    if event and event.actor_type == "human"
                    else (event.actor_type if event else "")
                ),
            )
        )
    return out
