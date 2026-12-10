"""The contact behind a deal, as an agent may read and correct it (ADR 0011).

A value can be set or replaced, never cleared. What it replaced is written to a note on the deal,
so a person can put it back. Consent, unsubscribes and suppression are out of reach.
"""

from __future__ import annotations

import uuid
from typing import Any

from django.conf import settings
from django.db import transaction

from audit import services as audit
from core.errors import PermissionDeniedError, ValidationFailedError
from crm.activity import services as activity
from crm.agent_access import services
from crm.agent_access.models import AgentToken
from crm.contacts import services as contacts
from crm.fields import services as fields

FIELDS = (
    "first_name",
    "last_name",
    "email",
    "phone",
    "address",
    "city",
    "state",
    "postal_code",
    "country",
)
UPDATED = "crm.agent.contact_updated"
NOTE = 'AI access "{token}" changed this contact. Before and after:\n{lines}'
LINE = "{field}: {before} -> {after}"
EMPTY = "(empty)"
SHOWN_LIMIT = 300


def read(token: AgentToken, deal_id: uuid.UUID) -> dict[str, Any]:
    contact = _contact(token, deal_id)
    workspace_id = token.workspace_id
    return {
        **{name: getattr(contact, name) for name in FIELDS},
        "custom": _custom(workspace_id, contact.pk),
        "custom_keys": [d.key for d in fields.list_definitions(workspace_id, "contact")],
    }


def update(token: AgentToken, deal_id: uuid.UUID, changes: dict[str, Any]) -> dict[str, Any]:
    custom = changes.pop("custom", None) or {}
    empty = [k for k, v in {**changes, **custom}.items() if v is None or not str(v).strip()]
    if empty:
        raise ValidationFailedError(
            "a value cannot be cleared", errors=dict.fromkeys(sorted(empty), "cannot_clear")
        )
    workspace_id = token.workspace_id
    with transaction.atomic():
        services.reserve_write(token)
        contact = _contact(token, deal_id)
        before = {name: getattr(contact, name) for name in changes}
        old_custom = _custom(workspace_id, contact.pk)
        _keep_published_page(old_custom, custom)
        contact = contacts.update_contact(
            workspace_id=workspace_id,
            actor=services.actor_of(token),
            contact_id=contact.pk,
            data={**changes, "custom": custom},
        )
        new_custom = _custom(workspace_id, contact.pk)
        diff = [(k, before[k], getattr(contact, k)) for k in changes]
        diff += [(k, old_custom.get(k), new_custom.get(k)) for k in custom]
        diff = [row for row in diff if row[1] != row[2]]
        if diff:
            _remember(token, deal_id, contact.pk, diff)
    return read(token, deal_id)


def _contact(token: AgentToken, deal_id: uuid.UUID) -> Any:
    if not token.allow_contact_edit:
        raise PermissionDeniedError()
    deal = services.get_deal(token, deal_id)
    return contacts.get_contact(token.workspace_id, deal.contact_id)


def _custom(workspace_id: uuid.UUID, contact_id: uuid.UUID) -> dict[str, Any]:
    return fields.get_values(workspace_id, "contact", [contact_id]).get(contact_id, {})


def _keep_published_page(current: dict[str, Any], wanted: dict[str, Any]) -> None:
    """The page an address was found on is the evidence for emailing it: add it once only."""
    key = settings.CRM_AGENT_CONSENT_URL_FIELD
    if key in wanted and current.get(key) and wanted[key] != current[key]:
        raise ValidationFailedError("published page is already set", errors={key: "locked"})


def _remember(
    token: AgentToken,
    deal_id: uuid.UUID,
    contact_id: uuid.UUID,
    diff: list[tuple[str, Any, Any]],
) -> None:
    def shown(value: Any) -> str:
        return EMPTY if value in (None, "") else str(value)[:SHOWN_LIMIT]

    lines = [LINE.format(field=k, before=shown(a), after=shown(b)) for k, a, b in diff]
    actor = services.actor_of(token)
    activity.add_note(
        workspace_id=token.workspace_id,
        actor=actor,
        contact_id=contact_id,
        opportunity_id=deal_id,
        body=NOTE.format(token=token.name, lines="\n".join(lines)),
    )
    # Field names only: the audit log never holds personal details.
    audit.record_event(
        action=UPDATED,
        actor=actor,
        workspace_id=token.workspace_id,
        target_type="crm_contact",
        target_id=contact_id,
        after={"changed": sorted(k for k, _, _ in diff)},
    )
