"""What an agent token is, and the only things it may do to a pipeline."""

from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import date, timedelta
from typing import Any

from django.conf import settings
from django.db import transaction
from django.db.models import QuerySet
from django.utils import timezone

from audit import services as audit
from audit.actors import Actor
from core import tenancy
from core.errors import (
    ConflictError,
    DomainError,
    ErrorCode,
    NotFoundError,
    PermissionDeniedError,
    ValidationFailedError,
)
from crm.agent_access.models import AgentToken
from crm.fields import templating
from crm.inbox import services as inbox
from crm.pipelines import services as pipelines
from crm.templates import services as templates
from workspaces.models import Membership
from workspaces.permissions import Permission, role_allows

TOKEN_PREFIX = "itbai"  # noqa: S105 - public identifier, not a secret
LAST_USED_GRANULARITY = timedelta(minutes=5)
UPDATED = "crm.agent.deal_updated"
MOVED = "crm.agent.deal_moved"


class WriteLimitError(DomainError):
    code = ErrorCode.RATE_LIMITED
    http_status = 429


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


# ---- tokens ---------------------------------------------------------------------------


def create_token(
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    *,
    name: str,
    pipeline_id: uuid.UUID,
    expires_in_days: int | None = None,
    allow_email: bool = False,
    signature_id: uuid.UUID | None = None,
    channel_account_id: uuid.UUID | None = None,
    allow_contact_edit: bool = False,
    allow_notes_read: bool = False,
) -> tuple[AgentToken, str]:
    """Create a token and return it with the plaintext value, which is shown only once."""
    days = settings.CRM_AGENT_TOKEN_DEFAULT_DAYS if expires_in_days is None else expires_in_days
    if not 1 <= days <= settings.CRM_AGENT_TOKEN_MAX_DAYS:
        raise ValidationFailedError("invalid_expiry")
    if not name.strip():
        raise ValidationFailedError("name_required")
    pipeline = pipelines.get_pipeline(workspace_id, pipeline_id)
    if pipeline.archived_at is not None:
        raise ConflictError("pipeline is archived")
    if allow_email:
        _check_sender(workspace_id, signature_id, channel_account_id)
    secret = secrets.token_urlsafe(32)
    with transaction.atomic():
        token = AgentToken.objects.create(
            workspace_id=workspace_id,
            name=name.strip()[:100],
            pipeline_id=pipeline.pk,
            token_hash=_hash(secret),
            created_by_id=user_id,
            expires_at=timezone.now() + timedelta(days=days),
            allow_email=allow_email,
            signature_id=signature_id if allow_email else None,
            channel_account_id=channel_account_id if allow_email else None,
            allow_contact_edit=allow_contact_edit,
            allow_notes_read=allow_notes_read,
        )
        audit.record_event(
            action="crm.agent.token_created",
            actor=Actor.human(user_id),
            workspace_id=workspace_id,
            target_type="agent_token",
            target_id=token.pk,
            after={
                "name": token.name,
                "pipeline_id": str(pipeline.pk),
                "days": days,
                "allow_email": allow_email,
                "allow_contact_edit": allow_contact_edit,
                "allow_notes_read": allow_notes_read,
            },
        )
    return token, f"{TOKEN_PREFIX}_{workspace_id.hex}_{secret}"


def _check_sender(
    workspace_id: uuid.UUID,
    signature_id: uuid.UUID | None,
    channel_account_id: uuid.UUID | None,
) -> None:
    """Agent email always carries a signature that holds a visible unsubscribe link."""
    if signature_id is None:
        raise ValidationFailedError("signature_required")
    signature = templates.get_signature(workspace_id, signature_id)
    parts = [signature.body, *([signature.html] if signature.html else [])]
    if any(("system", "unsubscribe_url") not in templating.referenced_keys(p) for p in parts):
        raise ValidationFailedError("signature_needs_unsubscribe_link")
    if channel_account_id and not inbox.has_account(workspace_id, channel_account_id):
        raise ValidationFailedError("unknown_sender")


def list_tokens(workspace_id: uuid.UUID) -> QuerySet[AgentToken]:
    return AgentToken.objects.for_workspace(workspace_id)


def revoke_token(workspace_id: uuid.UUID, user_id: uuid.UUID, token_id: uuid.UUID) -> None:
    with transaction.atomic():
        updated = (
            list_tokens(workspace_id)
            .filter(pk=token_id, revoked_at__isnull=True)
            .update(revoked_at=timezone.now())
        )
        if not updated:
            raise NotFoundError("token not found")
        audit.record_event(
            action="crm.agent.token_revoked",
            actor=Actor.human(user_id),
            workspace_id=workspace_id,
            target_type="agent_token",
            target_id=token_id,
        )


def authenticate(raw: str) -> AgentToken | None:
    """The live token behind a bearer value; on success its workspace is entered."""
    parts = raw.split("_", 2)
    if not settings.CRM_AGENT_ACCESS_ENABLED or len(parts) != 3 or parts[0] != TOKEN_PREFIX:  # noqa: PLR2004
        return None
    try:
        workspace_id = uuid.UUID(hex=parts[1])
    except ValueError:
        return None
    tenancy.activate(workspace_id)
    now = timezone.now()
    token = (
        list_tokens(workspace_id)
        .filter(token_hash=_hash(parts[2]), revoked_at__isnull=True, expires_at__gt=now)
        .first()
    )
    if token is None or not _creator_still_allowed(token):
        tenancy.clear()
        return None
    if token.last_used_at is None or now - token.last_used_at > LAST_USED_GRANULARITY:
        list_tokens(workspace_id).filter(pk=token.pk).update(last_used_at=now)
    return token


def live_token(workspace_id: uuid.UUID, token_id: uuid.UUID) -> AgentToken | None:
    """The token, if it could still be used right now."""
    token = (
        list_tokens(workspace_id)
        .filter(pk=token_id, revoked_at__isnull=True, expires_at__gt=timezone.now())
        .first()
    )
    if token is None or not settings.CRM_AGENT_ACCESS_ENABLED:
        return None
    return token if _creator_still_allowed(token) else None


def lock(token: AgentToken) -> None:
    """Hold the token row until the transaction ends, so parallel calls cannot beat a cap."""
    list_tokens(token.workspace_id).select_for_update().get(pk=token.pk)


def _creator_still_allowed(token: AgentToken) -> bool:
    membership = Membership.objects.filter(
        workspace_id=token.workspace_id, user_id=token.created_by_id, user__is_active=True
    ).first()
    return membership is not None and role_allows(membership.role, Permission.CRM_MANAGE_SETTINGS)


# ---- what a token may do --------------------------------------------------------------


def pipeline_of(token: AgentToken) -> Any:
    pipeline = pipelines.get_pipeline(token.workspace_id, token.pipeline_id)
    if pipeline.archived_at is not None:
        raise PermissionDeniedError()
    return pipeline


def deals_of(token: AgentToken, *, stage_id: uuid.UUID | None, status: str | None) -> Any:
    pipeline = pipeline_of(token)
    return pipelines.list_opportunities(
        token.workspace_id, pipeline_id=pipeline.pk, stage_id=stage_id, status=status
    )


def get_deal(token: AgentToken, deal_id: uuid.UUID) -> Any:
    """A deal of another pipeline looks exactly like one that does not exist."""
    pipeline_of(token)
    deal = pipelines.get_opportunity(token.workspace_id, deal_id)
    if deal.pipeline_id != token.pipeline_id:
        raise NotFoundError("opportunity not found")
    return deal


def team_of(token: AgentToken) -> list[Any]:
    """The people a deal may be assigned to."""
    rows = Membership.objects.filter(workspace_id=token.workspace_id).select_related("user")
    return sorted(rows, key=lambda m: (m.user.full_name or "").lower())


def update_deal(token: AgentToken, deal_id: uuid.UUID, changes: dict[str, Any]) -> Any:
    changes = dict(changes)
    assign = "assigned_to" in changes
    assignee = changes.pop("assigned_to", None)
    if assign and assignee is None:
        raise ValidationFailedError(
            "a deal cannot be unassigned", errors={"assigned_to": "cannot_clear"}
        )
    refused = set(changes) - set(settings.CRM_AGENT_EDITABLE_FIELDS)
    if refused:
        raise ValidationFailedError(
            "field_not_editable", errors=dict.fromkeys(sorted(refused), "not_editable")
        )
    with transaction.atomic():
        reserve_write(token)
        deal = get_deal(token, deal_id)
        before = {key: _plain(getattr(deal, key)) for key in changes}
        if changes:
            deal = pipelines.update_opportunity(
                token.workspace_id, actor_of(token), deal, **changes
            )
        if assign:
            before["assigned_to"] = _plain(deal.assigned_to_id)
            deal = pipelines.assign_opportunity(token.workspace_id, actor_of(token), deal, assignee)
        after = {key: _plain(getattr(deal, key)) for key in before if key != "assigned_to"}
        if assign:
            after["assigned_to"] = _plain(deal.assigned_to_id)
        if before != after:
            _record(token, UPDATED, deal.pk, before, after)
    return deal


def move_deal(token: AgentToken, deal_id: uuid.UUID, stage_id: uuid.UUID) -> Any:
    with transaction.atomic():
        reserve_write(token)
        deal = get_deal(token, deal_id)
        previous = deal.stage_id
        deal = pipelines.move_opportunity(token.workspace_id, actor_of(token), deal, stage_id)
        if deal.stage_id != previous:
            _record(
                token,
                MOVED,
                deal.pk,
                {"stage_id": str(previous)},
                {"stage_id": str(deal.stage_id)},
            )
    return deal


def actor_of(token: AgentToken) -> Actor:
    return Actor.agent(str(token))


def reserve_write(token: AgentToken) -> None:
    """Refuse a write over the caps. Locking the token row keeps parallel calls honest."""
    lock(token)
    now = timezone.now()
    for window, limit in (
        (timedelta(hours=1), settings.CRM_AGENT_WRITES_PER_HOUR),
        (timedelta(days=1), settings.CRM_AGENT_WRITES_PER_DAY),
    ):
        if audit.count_by_actor(token.workspace_id, actor_of(token), since=now - window) >= limit:
            raise WriteLimitError()


def _record(
    token: AgentToken,
    action: str,
    deal_id: uuid.UUID,
    before: dict[str, Any],
    after: dict[str, Any],
) -> None:
    audit.record_event(
        action=action,
        actor=actor_of(token),
        workspace_id=token.workspace_id,
        target_type="opportunity",
        target_id=deal_id,
        before=before,
        after=after,
    )


def _plain(value: Any) -> Any:
    if isinstance(value, uuid.UUID):
        return str(value)
    return value.isoformat() if isinstance(value, date) else value
