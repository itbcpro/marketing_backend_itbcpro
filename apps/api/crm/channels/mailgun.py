"""Email sent through the platform's Mailgun account, for workspaces without a mailbox."""

from __future__ import annotations

import dataclasses
import json
from email.utils import formataddr

from crm.channels import mime
from crm.consent.models import Channel
from crm.mailboxes import mailgun, sender, sending_domains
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
        # A workspace with its own verified domain sends from it, keeping its own reputation.
        own = sending_domains.verified_sender(request.workspace_id)
        if own is not None:
            config = dataclasses.replace(config, domain=own.domain, from_email=own.address)
        # Each workspace's mail carries its own name, and replies go where the workspace chose.
        who = sender.identity(request.workspace_id)
        name = who.from_name or config.from_name
        from_email = formataddr((name, config.from_email)) if name else config.from_email
        # Mailgun hands these back on bounce and complaint events, so they reach the workspace.
        variables = json.dumps(
            {"workspace_id": str(request.workspace_id), "message_id": str(request.message_id)}
        )
        mail, message_id = mime.build(
            request,
            from_email=from_email,
            domain=config.domain,
            reply_to=who.reply_to,
            extra_headers={"X-Mailgun-Variables": variables},
        )
        try:
            mailgun.send_mime(config, to=[request.to, *request.cc], raw=mail.message().as_bytes())
        except mailgun.MailgunError as exc:
            if exc.retryable:
                raise RetryableAdapterError(exc.code) from exc
            raise PermanentAdapterError(exc.code) from exc
        # Our own Message-ID is kept, so replies and bounces thread onto this message.
        return SendResult(provider_message_id=message_id)
