"""Platform panel: the platform's Twilio account and the numbers it gives to workspaces.

Reachable only by a platform administrator signed in with a session that completed MFA; everyone
else gets "not found". The auth token can be set or cleared here but is never returned.
"""

from __future__ import annotations

import uuid

from django.http import HttpRequest
from ninja import Router, Schema, Status

from core.errors import NotFoundError
from crm.sms import platform
from identity.authentication import EnrolledSessionAuth
from identity.models import User
from workspaces.models import Workspace

router = Router(tags=["platform"], auth=EnrolledSessionAuth())


class PlatformTwilioOut(Schema):
    enabled: bool
    ready: bool
    account_sid: str
    token_set: bool
    inbound_url: str
    status_url: str


class PlatformTwilioIn(Schema):
    """Fields left out are unchanged. A token of "" removes it."""

    enabled: bool | None = None
    account_sid: str | None = None
    auth_token: str | None = None


class PlatformNumberOut(Schema):
    id: uuid.UUID
    number: str
    label: str


class PlatformNumberIn(Schema):
    number: str
    label: str = ""


def _admin(request: HttpRequest) -> User:
    user = request.auth  # type: ignore[attr-defined]
    if not isinstance(user, User) or not (user.is_superuser and user.is_active):
        raise NotFoundError("not found")
    return user


def _out() -> PlatformTwilioOut:
    config = platform.current()
    return PlatformTwilioOut(
        enabled=config.enabled,
        ready=config.ready,
        account_sid=config.account_sid,
        token_set=bool(config.auth_token),
        inbound_url=platform.callback_url("inbound"),
        status_url=platform.callback_url("status"),
    )


def _workspace(workspace_id: uuid.UUID) -> uuid.UUID:
    if not Workspace.objects.filter(pk=workspace_id).exists():
        raise NotFoundError("not found")
    return workspace_id


@router.get("/twilio", response=PlatformTwilioOut, operation_id="platform_twilio_get")
def get_twilio(request: HttpRequest) -> PlatformTwilioOut:
    _admin(request)
    return _out()


@router.put("/twilio", response=PlatformTwilioOut, operation_id="platform_twilio_put")
def put_twilio(request: HttpRequest, payload: PlatformTwilioIn) -> PlatformTwilioOut:
    admin = _admin(request)
    platform.save(
        admin_id=admin.pk,
        enabled=payload.enabled,
        account_sid=payload.account_sid,
        auth_token=payload.auth_token,
    )
    return _out()


@router.get(
    "/tenants/{workspace_id}/sms-numbers",
    response=list[PlatformNumberOut],
    operation_id="platform_sms_numbers",
)
def list_numbers(request: HttpRequest, workspace_id: uuid.UUID) -> list[PlatformNumberOut]:
    _admin(request)
    rows = platform.numbers_of(_workspace(workspace_id))
    return [PlatformNumberOut(id=r.pk, number=r.external_id, label=r.display_name) for r in rows]


@router.post(
    "/tenants/{workspace_id}/sms-numbers",
    response={201: PlatformNumberOut},
    operation_id="platform_sms_number_assign",
)
def assign_number(
    request: HttpRequest, workspace_id: uuid.UUID, payload: PlatformNumberIn
) -> Status[PlatformNumberOut]:
    admin = _admin(request)
    row = platform.assign_number(
        admin_id=admin.pk,
        workspace_id=_workspace(workspace_id),
        number=payload.number,
        label=payload.label,
    )
    return Status(201, PlatformNumberOut(id=row.pk, number=row.external_id, label=row.display_name))


@router.delete(
    "/tenants/{workspace_id}/sms-numbers/{account_id}",
    response={204: None},
    operation_id="platform_sms_number_release",
)
def release_number(
    request: HttpRequest, workspace_id: uuid.UUID, account_id: uuid.UUID
) -> Status[None]:
    admin = _admin(request)
    platform.release_number(
        admin_id=admin.pk, workspace_id=_workspace(workspace_id), account_id=account_id
    )
    return Status(204, None)
