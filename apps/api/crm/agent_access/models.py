"""Credentials that let an external AI agent work on one pipeline (ADR 0011)."""

from __future__ import annotations

from django.conf import settings
from django.db import models

from core.models import TenantManager, TenantModel


class AgentToken(TenantModel):
    """Only the SHA-256 of the secret part is stored."""

    name = models.CharField(max_length=100)
    pipeline = models.ForeignKey(
        "crm_pipelines.Pipeline", on_delete=models.CASCADE, related_name="+"
    )
    token_hash = models.CharField(max_length=64, unique=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+"
    )
    expires_at = models.DateTimeField()
    last_used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    allow_email = models.BooleanField(default=False)
    allow_contact_edit = models.BooleanField(default=False)
    allow_notes_read = models.BooleanField(default=False)
    signature_id = models.UUIDField(null=True, blank=True)
    channel_account_id = models.UUIDField(null=True, blank=True)

    objects = TenantManager["AgentToken"]()

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        # The rate throttle keys on this text, so it must be unique per token.
        return f"agent-token:{self.pk}"
