"""A workspace's own sending domain in the platform's Mailgun account.

The workspace adds a domain it owns (a subdomain such as ``mail.acme.com`` is best), publishes the
DNS records Mailgun asks for, and checks them here. Once verified, mail through the platform leaves
from ``<local_part>@<domain>``; until then marketing mail through the platform is held back (see
the send gateway), because a shared domain would let one workspace ruin delivery for all.
"""

from __future__ import annotations

import contextlib
import re
import uuid
from dataclasses import asdict, dataclass

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from audit.actors import Actor
from audit.services import record_event
from core.errors import ConflictError, NotFoundError, ValidationFailedError
from crm.mailboxes import mailgun, mailgun_domains
from crm.mailboxes.mailgun_events import EVENTS_PATH
from crm.mailboxes.models import SendingDomain, SendingDomainStatus

LOCAL_PART = re.compile(r"^[a-z0-9](?:[a-z0-9._+-]{0,62}[a-z0-9])?$")


@dataclass(frozen=True)
class VerifiedSender:
    domain: str
    address: str


def _clean_domain(raw: str) -> str:
    name = raw.strip().lower().rstrip(".")
    if not mailgun.DOMAIN_PATTERN.match(name):
        raise ValidationFailedError("invalid domain", errors={"domain": "invalid_domain"})
    platform = mailgun.current().domain
    if platform and (name == platform or name.endswith(f".{platform}")):
        raise ValidationFailedError("platform domain", errors={"domain": "platform_domain"})
    return name


def _clean_local(raw: str) -> str:
    local = raw.strip().lower()
    if not LOCAL_PART.match(local):
        raise ValidationFailedError("invalid sender", errors={"local_part": "invalid_value"})
    return local


def _config() -> mailgun.MailgunConfig:
    config = mailgun.current()
    if not config.api_key:
        raise ValidationFailedError("mailgun off", errors={"domain": "mailgun_not_configured"})
    return config


def _fail(exc: mailgun.MailgunError) -> ValidationFailedError:
    return ValidationFailedError("mailgun refused", errors={"domain": exc.code})


def _store(row: SendingDomain, state: mailgun_domains.DomainState) -> None:
    row.records = [asdict(r) for r in state.records]
    row.checked_at = timezone.now()
    if state.active and row.status != SendingDomainStatus.VERIFIED:
        row.status = SendingDomainStatus.VERIFIED
        row.verified_at = row.checked_at


def webhook_url() -> str:
    return f"{settings.PUBLIC_BASE_URL.rstrip('/')}{EVENTS_PATH}"


def get(workspace_id: uuid.UUID) -> SendingDomain | None:
    return SendingDomain.objects.for_workspace(workspace_id).first()


def add(*, workspace_id: uuid.UUID, actor: Actor, domain: str, local_part: str) -> SendingDomain:
    """Add the workspace's domain to Mailgun. One domain per workspace; replace by removing."""
    name, local = _clean_domain(domain), _clean_local(local_part)
    if get(workspace_id) is not None:
        raise ConflictError("domain_exists")
    if SendingDomain.objects.filter(domain=name).exists():  # sees only this workspace's rows
        raise ConflictError("domain_exists")
    config = _config()
    try:
        state = mailgun_domains.create(config, name)
    except mailgun.MailgunError as exc:
        raise _fail(exc) from exc
    row = SendingDomain(workspace_id=workspace_id, domain=name, local_part=local)
    _store(row, state)
    try:
        with transaction.atomic():
            row.save()
    except IntegrityError as exc:  # another workspace already holds this domain
        raise ConflictError("domain_taken") from exc
    if row.status == SendingDomainStatus.VERIFIED:
        _point(config, row)
    record_event(
        action="crm.email.sending_domain_added",
        actor=actor,
        workspace_id=workspace_id,
        target_type="sending_domain",
        target_id=row.pk,
        after={"domain": name},
    )
    return row


def _point(config: mailgun.MailgunConfig, row: SendingDomain) -> None:
    # The domain still sends if this fails; the next check tries the webhooks again.
    with contextlib.suppress(mailgun.MailgunError):
        mailgun_domains.point_webhooks(config, row.domain, webhook_url())


def check(*, workspace_id: uuid.UUID) -> SendingDomain:
    """Ask Mailgun to look the DNS records up now."""
    row = get(workspace_id)
    if row is None:
        raise NotFoundError("no sending domain")
    config = _config()
    try:
        state = mailgun_domains.verify(config, row.domain)
    except mailgun.MailgunError as exc:
        raise _fail(exc) from exc
    _store(row, state)
    row.save()
    if row.status == SendingDomainStatus.VERIFIED:
        _point(config, row)
    return row


def set_local_part(*, workspace_id: uuid.UUID, actor: Actor, local_part: str) -> SendingDomain:
    row = get(workspace_id)
    if row is None:
        raise NotFoundError("no sending domain")
    row.local_part = _clean_local(local_part)
    row.save(update_fields=["local_part", "updated_at"])
    record_event(
        action="crm.email.sending_domain_updated",
        actor=actor,
        workspace_id=workspace_id,
        target_type="sending_domain",
        target_id=row.pk,
        after={"local_part": row.local_part},
    )
    return row


def remove(*, workspace_id: uuid.UUID, actor: Actor) -> None:
    row = get(workspace_id)
    if row is None:
        raise NotFoundError("no sending domain")
    config = mailgun.current()
    if config.api_key:
        # Removing it here matters most: mail stops leaving from it at once.
        with contextlib.suppress(mailgun.MailgunError):
            mailgun_domains.remove(config, row.domain)
    record_event(
        action="crm.email.sending_domain_removed",
        actor=actor,
        workspace_id=workspace_id,
        target_type="sending_domain",
        target_id=row.pk,
        before={"domain": row.domain},
    )
    row.delete()


def verified_sender(workspace_id: uuid.UUID) -> VerifiedSender | None:
    """The workspace's own verified sender, if it has one."""
    row = (
        SendingDomain.objects.for_workspace(workspace_id)
        .filter(status=SendingDomainStatus.VERIFIED)
        .first()
    )
    if row is None:
        return None
    return VerifiedSender(domain=row.domain, address=f"{row.local_part}@{row.domain}")
