"""Platform panel: register the Google and Microsoft apps that mailbox sign-in uses.

Reachable only by a platform administrator signed in with a session that completed MFA; everyone
else gets "not found". Secrets can be set or cleared here but are never returned.
"""

from __future__ import annotations

from email.message import EmailMessage
from email.utils import formataddr

from django.conf import settings
from django.http import HttpRequest
from ninja import Router, Schema

from core.errors import NotFoundError, ValidationFailedError
from crm.common.normalize import InvalidValueError, normalise_email
from crm.mailboxes import mailgun, mailgun_domains, mailgun_events, platform_config
from identity.authentication import EnrolledSessionAuth
from identity.models import User

router = Router(tags=["platform"], auth=EnrolledSessionAuth())
# The Mailgun webhook types to point at the events address of the platform's own domain;
# workspace domains get theirs set automatically when they are verified.
MAILGUN_EVENTS = mailgun_domains.WEBHOOK_KINDS
# The wording of the test message lives here because only a platform administrator ever sees it.
TEST_SUBJECT = "Mailgun test from the platform panel"
TEST_BODY = "This message confirms that the platform can send email through Mailgun."


class ProviderOut(Schema):
    client_id: str
    secret_set: bool
    source: str


class MailboxOAuthOut(Schema):
    google: ProviderOut
    microsoft: ProviderOut
    microsoft_tenant: str
    redirect_uri: str
    return_url: str
    # What is actually in force, including values that come from the environment.
    effective_redirect_uri: str
    effective_return_url: str


class MailboxOAuthIn(Schema):
    """Fields left out are unchanged. A secret of "" clears it; a text field of "" falls back."""

    google_client_id: str | None = None
    google_client_secret: str | None = None
    microsoft_client_id: str | None = None
    microsoft_client_secret: str | None = None
    microsoft_tenant: str | None = None
    redirect_uri: str | None = None
    return_url: str | None = None


def _admin(request: HttpRequest) -> User:
    user = request.auth  # type: ignore[attr-defined]
    if not isinstance(user, User) or not (user.is_superuser and user.is_active):
        raise NotFoundError("not found")
    return user


def _out() -> MailboxOAuthOut:
    stored, now = platform_config.stored_values(), platform_config.current()
    return MailboxOAuthOut(
        google=ProviderOut(
            client_id=now.google_client_id,
            secret_set=platform_config.secret_is_set("google"),
            source=platform_config.source_of("google"),
        ),
        microsoft=ProviderOut(
            client_id=now.microsoft_client_id,
            secret_set=platform_config.secret_is_set("microsoft"),
            source=platform_config.source_of("microsoft"),
        ),
        microsoft_tenant=stored["microsoft_tenant"],
        redirect_uri=stored["redirect_uri"],
        return_url=stored["return_url"],
        effective_redirect_uri=now.redirect_uri,
        effective_return_url=now.return_url,
    )


@router.get("/mailbox-oauth", response=MailboxOAuthOut, operation_id="platform_mailbox_oauth")
def get_settings(request: HttpRequest) -> MailboxOAuthOut:
    _admin(request)
    return _out()


@router.put("/mailbox-oauth", response=MailboxOAuthOut, operation_id="platform_mailbox_oauth_save")
def save_settings(request: HttpRequest, payload: MailboxOAuthIn) -> MailboxOAuthOut:
    admin = _admin(request)
    platform_config.save(admin_id=admin.pk, changes=payload.model_dump(exclude_unset=True))
    return _out()


# ---- Mailgun: the platform's own sender --------------------------------------------------------


class MailgunOut(Schema):
    enabled: bool
    ready: bool
    region: str
    domain: str
    from_email: str
    from_name: str
    api_key_set: bool
    webhook_key_set: bool
    webhook_url: str
    webhook_events: list[str]


class MailgunIn(Schema):
    """Fields left out are unchanged. An API key of "" removes it; it is never returned."""

    enabled: bool | None = None
    region: str | None = None
    domain: str | None = None
    from_email: str | None = None
    from_name: str | None = None
    api_key: str | None = None
    webhook_key: str | None = None


class MailgunTestIn(Schema):
    to: str


class MailgunTestOut(Schema):
    ok: bool
    code: str


def _mailgun_out() -> MailgunOut:
    config = mailgun.current()
    return MailgunOut(
        enabled=config.enabled,
        ready=config.ready,
        region=config.region,
        domain=config.domain,
        from_email=config.from_email,
        from_name=config.from_name,
        api_key_set=mailgun.key_is_set(),
        webhook_key_set=bool(mailgun.webhook_key()),
        webhook_url=f"{settings.PUBLIC_BASE_URL.rstrip('/')}{mailgun_events.EVENTS_PATH}",
        webhook_events=list(MAILGUN_EVENTS),
    )


@router.get("/mailgun", response=MailgunOut, operation_id="platform_mailgun")
def get_mailgun(request: HttpRequest) -> MailgunOut:
    _admin(request)
    return _mailgun_out()


@router.put("/mailgun", response=MailgunOut, operation_id="platform_mailgun_save")
def save_mailgun(request: HttpRequest, payload: MailgunIn) -> MailgunOut:
    admin = _admin(request)
    mailgun.save(admin_id=admin.pk, changes=payload.model_dump(exclude_unset=True))
    return _mailgun_out()


@router.post("/mailgun/test", response=MailgunTestOut, operation_id="platform_mailgun_test")
def test_mailgun(request: HttpRequest, payload: MailgunTestIn) -> MailgunTestOut:
    """Send one short message through Mailgun with the saved settings."""
    _admin(request)
    try:
        to = normalise_email(payload.to)
    except InvalidValueError as exc:
        raise ValidationFailedError("invalid email", errors={"to": "invalid_email"}) from exc
    config = mailgun.current()
    message = EmailMessage()
    message["From"] = (
        formataddr((config.from_name, config.from_email)) if config.from_name else config.from_email
    )
    message["To"] = to
    message["Subject"] = TEST_SUBJECT
    message.set_content(TEST_BODY)
    try:
        mailgun.send_mime(config, to=to, raw=bytes(message))
    except mailgun.MailgunError as exc:
        return MailgunTestOut(ok=False, code=exc.code)
    return MailgunTestOut(ok=True, code="")
