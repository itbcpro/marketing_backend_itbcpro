"""Reusable message templates and short snippets, with merge fields."""

from __future__ import annotations

from django.conf import settings
from django.db import models
from django.db.models import Q

from core.models import TenantManager, TenantModel


class TemplateKind(models.TextChoices):
    TEMPLATE = "template"
    SNIPPET = "snippet"


class MessageTemplate(TenantModel):
    """A template (a full message) or a snippet (a short canned reply) for one channel or all."""

    name = models.CharField(max_length=120)
    kind = models.CharField(
        max_length=10, choices=TemplateKind.choices, default=TemplateKind.TEMPLATE
    )
    channel = models.CharField(max_length=20, blank=True, default="")  # empty means any channel
    subject = models.CharField(max_length=300, blank=True, default="")
    body = models.TextField()
    archived_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+"
    )

    objects = TenantManager["MessageTemplate"]()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["workspace", "name"],
                condition=Q(archived_at__isnull=True),
                name="uniq_template_name",
            ),
            models.CheckConstraint(
                condition=Q(kind__in=[k.value for k in TemplateKind]), name="template_kind_valid"
            ),
        ]
        ordering = ["name"]


class EmailSignature(TenantModel):
    """A sign-off added under an email when it is sent; may use merge fields."""

    name = models.CharField(max_length=120)
    body = models.TextField()  # the plain-text form
    html = models.TextField(blank=True, default="")  # the designed form; empty for text only
    is_default = models.BooleanField(default=False)
    archived_at = models.DateTimeField(null=True, blank=True)

    objects = TenantManager["EmailSignature"]()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["workspace", "name"],
                condition=Q(archived_at__isnull=True),
                name="uniq_signature_name",
            ),
            models.UniqueConstraint(
                fields=["workspace"],
                condition=Q(is_default=True),
                name="uniq_default_signature",
            ),
        ]
        ordering = ["name"]


class SignatureImage(TenantModel):
    """A logo or photo shown inside signatures. Kept even when unused: sent mail links to it."""

    content = models.BinaryField()
    content_type = models.CharField(max_length=40)
    width = models.PositiveIntegerField()
    height = models.PositiveIntegerField()

    objects = TenantManager["SignatureImage"]()
