"""Email sent through the platform's Mailgun account, for workspaces without a mailbox."""

from __future__ import annotations

from email.utils import formataddr

from crm.channels import mime
from crm.consent.models import Channel
from crm.mailboxes import mailgun
from crm.sending.ports import (
    Capabilities,
    OutboundRequest,
    PermanentAdapterError,
    RetryableAdapterError,
    SendResult,
)

MAX_BODY = 200_000


class MailgunAdapter:
    channel: str = Channel.EMAIL
    capabilities: Capabilities = Capabilities(max_body_length=MAX_BODY, supports_subject=True)

    def __init__(self, config: mailgun.MailgunConfig) -> None:
        self._config = config

    def send(self, request: OutboundRequest) -> SendResult:
        config = self._config
        sender = (
            formataddr((config.from_name, config.from_email))
            if config.from_name
            else config.from_email
        )
        mail, message_id = mime.build(request, from_email=sender, domain=config.domain)
        try:
            mailgun.send_mime(config, to=request.to, raw=mail.message().as_bytes())
        except mailgun.MailgunError as exc:
            if exc.retryable:
                raise RetryableAdapterError(exc.code) from exc
            raise PermanentAdapterError(exc.code) from exc
        # Our own Message-ID is kept, so replies and bounces thread onto this message.
        return SendResult(provider_message_id=message_id)
