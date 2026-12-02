"""Invoices of an organization: the plan fee plus the usage of the month."""

from __future__ import annotations

from django.conf import settings
from django.db import models
from django.db.models import Q

from core.models import BaseModel


class InvoiceStatus(models.TextChoices):
    ISSUED = "issued"
    PAID = "paid"
    VOID = "void"


class Invoice(BaseModel):
    organization = models.ForeignKey(
        "workspaces.Organization", on_delete=models.PROTECT, related_name="invoices"
    )
    number = models.CharField(max_length=40, unique=True)
    period_start = models.DateField()
    period_end = models.DateField()  # the last day of the period, inclusive
    currency = models.CharField(max_length=3)
    plan_key = models.CharField(max_length=50)
    plan_fee_micros = models.BigIntegerField(default=0)
    usage_micros = models.BigIntegerField(default=0)
    # What is still owed: usage on a prepaid wallet was paid when the wallet was topped up.
    amount_due_micros = models.BigIntegerField(default=0)
    # [{"kind": "plan"|"usage", "channel": str, "units": int, "amount_micros": int}]
    lines = models.JSONField(default=list)
    status = models.CharField(
        max_length=10, choices=InvoiceStatus.choices, default=InvoiceStatus.ISSUED
    )
    paid_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "period_start"], name="uniq_invoice_period"
            ),
            models.CheckConstraint(
                condition=Q(status__in=[s.value for s in InvoiceStatus]),
                name="invoice_status_valid",
            ),
            models.CheckConstraint(condition=Q(amount_due_micros__gte=0), name="invoice_due_ok"),
        ]
        ordering = ["-period_start"]


class PlatformStripeSettings(BaseModel):
    """The platform's Stripe account, edited in the platform panel. One row.

    The secret key and the webhook signing secret are sealed together by the vault as one JSON
    document and are never returned.
    """

    enabled = models.BooleanField(default=False)
    publishable_key = models.CharField(max_length=200, blank=True, default="")
    secrets_ciphertext = models.BinaryField(default=b"")
    secrets_nonce = models.BinaryField(default=b"")
    secrets_wrapped_key = models.BinaryField(default=b"")
    secrets_wrapped_key_nonce = models.BinaryField(default=b"")
    secrets_key_version = models.CharField(max_length=20, blank=True, default="")
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )


class BillingProfile(BaseModel):
    """How an organization pays: its Stripe customer, saved card and auto-recharge rule."""

    organization = models.OneToOneField(
        "workspaces.Organization", on_delete=models.CASCADE, related_name="billing_profile"
    )
    stripe_customer_id = models.CharField(max_length=100, blank=True, default="")
    payment_method_id = models.CharField(max_length=100, blank=True, default="")
    card_brand = models.CharField(max_length=30, blank=True, default="")
    card_last4 = models.CharField(max_length=4, blank=True, default="")
    auto_recharge = models.BooleanField(default=False)
    recharge_below_micros = models.BigIntegerField(default=0)
    recharge_amount_micros = models.BigIntegerField(default=0)
    recharge_error = models.CharField(max_length=60, blank=True, default="")

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(recharge_below_micros__gte=0) & Q(recharge_amount_micros__gte=0),
                name="recharge_non_negative",
            )
        ]


class PaymentKind(models.TextChoices):
    MANUAL = "manual"  # the customer paid on a Stripe checkout page
    AUTO = "auto"  # charged to the saved card because the balance fell below the threshold


class PaymentStatus(models.TextChoices):
    PENDING = "pending"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class Payment(BaseModel):
    """One attempt to add money to a wallet. The Stripe id makes crediting happen once."""

    organization = models.ForeignKey(
        "workspaces.Organization", on_delete=models.PROTECT, related_name="payments"
    )
    kind = models.CharField(max_length=10, choices=PaymentKind.choices)
    status = models.CharField(
        max_length=10, choices=PaymentStatus.choices, default=PaymentStatus.PENDING
    )
    amount_micros = models.BigIntegerField()
    currency = models.CharField(max_length=3)
    stripe_id = models.CharField(max_length=120, unique=True)
    error = models.CharField(max_length=60, blank=True, default="")

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(amount_micros__gt=0), name="payment_positive")
        ]
        ordering = ["-created_at"]
