"""Provider credentials of a workspace's SMS account. Sender numbers are ``ChannelAccount`` rows."""

from __future__ import annotations

from django.conf import settings
from django.db import models

from core.models import BaseModel, TenantManager, TenantModel


class SmsProvider(models.TextChoices):
    TWILIO = "twilio"


class SmsCredential(TenantModel):
    """One provider account per workspace. The auth token is sealed by ``core.vault``."""

    provider = models.CharField(max_length=20, choices=SmsProvider.choices)
    account_sid = models.CharField(max_length=64)
    # Public id used in webhook URLs, so callbacks can be routed before anything is trusted.
    public_id = models.CharField(max_length=80, unique=True)
    token_ciphertext = models.BinaryField()
    token_nonce = models.BinaryField()
    token_wrapped_key = models.BinaryField()
    token_wrapped_key_nonce = models.BinaryField()
    token_key_version = models.CharField(max_length=20)
    is_active = models.BooleanField(default=True)

    objects = TenantManager["SmsCredential"]()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["workspace", "provider"], name="uniq_sms_credential")
        ]


class PlatformTwilioSettings(BaseModel):
    """The platform's own Twilio account, edited in the platform panel. One row.

    Numbers bought in this account are handed to workspaces that have no Twilio account of their
    own; texts sent from them are charged to the workspace wallet. The token is sealed.
    """

    enabled = models.BooleanField(default=False)
    account_sid = models.CharField(max_length=64, blank=True, default="")
    token_ciphertext = models.BinaryField(default=b"")
    token_nonce = models.BinaryField(default=b"")
    token_wrapped_key = models.BinaryField(default=b"")
    token_wrapped_key_nonce = models.BinaryField(default=b"")
    token_key_version = models.CharField(max_length=20, blank=True, default="")
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )


class PlatformSmsNumber(BaseModel):
    """Which workspace holds each number of the platform's Twilio account.

    Platform-level on purpose: callbacks for these numbers arrive before any workspace is known,
    and workspace tables are only readable inside their workspace.
    """

    number = models.CharField(max_length=20, unique=True)
    workspace = models.ForeignKey(
        "workspaces.Workspace", on_delete=models.CASCADE, related_name="+"
    )
    account_id = models.UUIDField()
