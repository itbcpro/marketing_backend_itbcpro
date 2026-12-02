"""SMS and MMS through the workspace's own Twilio account, or the platform's for numbers the
platform gave the workspace (those are charged to its wallet)."""

from __future__ import annotations

from crm.consent.models import Channel
from crm.inbox import services as inbox
from crm.sending.ports import (
    Capabilities,
    OutboundRequest,
    PermanentAdapterError,
    RetryableAdapterError,
    SendResult,
)
from crm.sms import errors, platform
from crm.sms import services as sms

MAX_BODY = 1600  # Twilio's limit for one message, however many segments it needs.


class TwilioSmsAdapter:
    channel: str = Channel.SMS
    capabilities: Capabilities = Capabilities(max_body_length=MAX_BODY, supports_attachments=True)

    def send(self, request: OutboundRequest) -> SendResult:
        sender = request.from_address
        account = (
            inbox.find_account(request.workspace_id, Channel.SMS, sender)
            if sender
            else inbox.default_sender(request.workspace_id, Channel.SMS)
        )
        sender = sender or (account.external_id if account else "")
        if not sender:
            # Nothing to send from: say first that no account is connected, if that is the case.
            try:
                sms.get_credential(request.workspace_id)
            except Exception as exc:
                raise PermanentAdapterError(errors.NO_CREDENTIALS) from exc
            raise PermanentAdapterError(errors.NO_SENDER)
        if account is not None and account.provider == platform.PROVIDER:
            config = platform.current()
            if not config.ready:
                raise PermanentAdapterError(errors.NO_CREDENTIALS)
            client, callback = platform.client(config), platform.callback_url("status")
        else:
            try:
                credential = sms.get_credential(request.workspace_id)
            except Exception as exc:  # no account connected is not retryable
                raise PermanentAdapterError(errors.NO_CREDENTIALS) from exc
            client, callback = sms.client_for(credential), sms.callback_url(credential, "status")
        media = [str(a["url"]) for a in request.attachments if a.get("url")]
        try:
            sent = client.send(
                sender=sender,
                to=request.to,
                body=request.body,
                media_urls=media,
                # The same message always carries the same token, so a retry never sends twice.
                idempotency_key=str(request.message_id),
                status_callback=callback,
            )
        except sms.SmsSendError as exc:
            if exc.retryable:
                raise RetryableAdapterError(exc.code) from exc
            raise PermanentAdapterError(exc.code) from exc
        return SendResult(provider_message_id=sent.provider_message_id)
