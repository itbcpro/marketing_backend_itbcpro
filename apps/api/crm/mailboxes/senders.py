"""The senders an email can leave from: one list for composing, campaigns and automations."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from django.conf import settings

from core.errors import NotFoundError
from crm.consent.models import Channel
from crm.inbox import services as inbox
from crm.mailboxes import mailgun, sender, sending_domains, services
from crm.mailboxes.models import MailboxStatus
from workspaces.models import Membership

DEFAULT, MAILBOX, DOMAIN = "default", "mailbox", "domain"


@dataclass(frozen=True)
class SenderOption:
    account_id: uuid.UUID | None  # None is the workspace's default sender
    kind: str
    email: str
    name: str
    mine: bool
    available: bool


def _default(workspace_id: uuid.UUID) -> SenderOption:
    config = mailgun.current()
    address, name = str(settings.DEFAULT_FROM_EMAIL), ""
    if config.ready:
        own = sending_domains.verified_sender(workspace_id)
        address = own.address if own else config.from_email
        name = sender.identity(workspace_id).from_name or config.from_name
    return SenderOption(None, DEFAULT, address, name, False, True)


def options(membership: Membership) -> list[SenderOption]:
    """The default sender, the mailboxes this person may use, then other added senders."""
    workspace_id = membership.workspace_id
    found = [_default(workspace_id)]
    for box in services.visible(membership):
        if box.account_id is None:
            continue
        found.append(
            SenderOption(
                box.account_id,
                MAILBOX,
                box.email,
                box.display_name,
                box.owner_id == membership.user_id,
                box.status == MailboxStatus.CONNECTED,
            )
        )
    found += [
        SenderOption(a.pk, DOMAIN, a.external_id, a.display_name, False, a.status == "active")
        for a in inbox.list_accounts(workspace_id, Channel.EMAIL)
        if not services.is_mailbox_account(a)
    ]
    return found


def ensure_usable(membership: Membership, account_id: uuid.UUID) -> None:
    """Refuse a sender this person may not write from, including a colleague's own mailbox."""
    if all(option.account_id != account_id for option in options(membership)):
        raise NotFoundError("sender not found")
