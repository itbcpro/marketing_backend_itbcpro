"""The sender for mail that does not leave from a person's own mailbox.

Mailgun when the platform administrator has set it up and switched it on; otherwise the deployment's
own mail backend. Chosen at every send, so a change in the platform panel takes effect at once.
"""

from __future__ import annotations

from crm.channels.email_smtp import SmtpEmailAdapter
from crm.channels.mailgun import MailgunAdapter
from crm.mailboxes import mailgun
from crm.sending.ports import ChannelAdapter


def default_email_adapter() -> ChannelAdapter:
    config = mailgun.current()
    return MailgunAdapter(config) if config.ready else SmtpEmailAdapter()
