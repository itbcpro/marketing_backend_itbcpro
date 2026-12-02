"""Paying into the prepaid wallet with Stripe: a checkout page, a saved card and auto-recharge.

Money reaches the wallet only from Stripe's signed webhook or from a charge Stripe confirmed, and
each Stripe id is credited once (the wallet ledger reference is ``stripe:<id>``).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from django.conf import settings
from django.db import transaction

from audit.actors import Actor
from audit.services import record_event
from core.errors import ValidationFailedError
from crm.billing import stripe
from crm.billing.models import BillingProfile, Payment, PaymentKind, PaymentStatus
from crm.usage import services as usage
from workspaces.models import Organization

CHECKOUT_DONE = "checkout.session.completed"
INTENT_SUCCEEDED = "payment_intent.succeeded"
INTENT_FAILED = "payment_intent.payment_failed"
SUCCEEDED = "succeeded"
PAID = "paid"
SYSTEM = Actor.system("wallet-recharge")


@dataclass(frozen=True)
class RechargeRule:
    enabled: bool
    below_micros: int
    amount_micros: int


def profile_of(organization: Organization) -> BillingProfile:
    profile, _ = BillingProfile.objects.get_or_create(organization=organization)
    return profile


def _limits_error(field: str, amount: int) -> dict[str, str]:
    low, high = settings.CRM_WALLET_MIN_TOPUP_MICROS, settings.CRM_WALLET_MAX_TOPUP_MICROS
    return {} if low <= amount <= high else {field: "amount_out_of_range"}


def save_rule(
    organization: Organization, *, actor: Actor, rule: RechargeRule, low_balance_micros: int
) -> BillingProfile:
    """The tenant's own settings: when to recharge, by how much, and when to warn."""
    errors: dict[str, str] = {}
    if rule.enabled:
        errors |= _limits_error("recharge_amount_micros", rule.amount_micros)
        if rule.below_micros <= 0:
            errors["recharge_below_micros"] = "must_be_positive"
    if low_balance_micros < 0:
        errors["low_balance_micros"] = "must_be_positive"
    if errors:
        raise ValidationFailedError("invalid recharge rule", errors=errors)
    with transaction.atomic():
        profile = profile_of(organization)
        if rule.enabled and not profile.payment_method_id:
            raise ValidationFailedError("no card", errors={"auto_recharge": "card_required"})
        profile.auto_recharge = rule.enabled
        profile.recharge_below_micros = max(rule.below_micros, 0)
        profile.recharge_amount_micros = max(rule.amount_micros, 0)
        if rule.enabled:
            profile.recharge_error = ""
        profile.save()
        usage.set_low_balance(organization, low_balance_micros)
        record_event(
            action="crm.wallet.rule_updated",
            actor=actor,
            target_type="organization",
            target_id=organization.pk,
            after={
                "auto_recharge": rule.enabled,
                "recharge_below_micros": profile.recharge_below_micros,
                "recharge_amount_micros": profile.recharge_amount_micros,
                "low_balance_micros": low_balance_micros,
            },
        )
    return profile


def _customer(config: stripe.StripeConfig, organization: Organization) -> str:
    profile = profile_of(organization)
    if not profile.stripe_customer_id:
        profile.stripe_customer_id = stripe.create_customer(
            config, name=organization.name, organization_id=str(organization.pk)
        )
        profile.save(update_fields=["stripe_customer_id", "updated_at"])
    return profile.stripe_customer_id


def _ready() -> stripe.StripeConfig:
    config = stripe.current()
    if not config.ready:
        raise ValidationFailedError("payments off", errors={"payments": "payments_unavailable"})
    return config


def start_checkout(organization: Organization, *, actor: Actor, amount_micros: int) -> str:
    """Open a Stripe payment page for a top-up. Returns its address."""
    if errors := _limits_error("amount_micros", amount_micros):
        raise ValidationFailedError("invalid amount", errors=errors)
    config = _ready()
    currency = usage.wallet_currency()
    back = f"{settings.WEB_BASE_URL.rstrip('/')}{settings.CRM_WALLET_RETURN_PATH}"
    try:
        session_id, url = stripe.create_checkout(
            config,
            customer=_customer(config, organization),
            amount_micros=amount_micros,
            currency=currency,
            product_name=settings.CRM_WALLET_PRODUCT_NAME,
            success_url=f"{back}?paid=1",
            cancel_url=f"{back}?cancelled=1",
            metadata={"organization_id": str(organization.pk), "kind": PaymentKind.MANUAL},
        )
    except stripe.StripeError as exc:
        raise ValidationFailedError("stripe refused", errors={"payments": exc.code}) from exc
    Payment.objects.create(
        organization=organization,
        kind=PaymentKind.MANUAL,
        amount_micros=amount_micros,
        currency=currency,
        stripe_id=session_id,
    )
    record_event(
        action="crm.wallet.checkout_started",
        actor=actor,
        target_type="organization",
        target_id=organization.pk,
        after={"amount_micros": amount_micros},
    )
    return url


def _credit(payment: Payment) -> None:
    """Mark a payment paid and put its amount in the wallet, once."""
    with transaction.atomic():
        payment = Payment.objects.select_for_update().get(pk=payment.pk)
        usage.top_up(
            payment.organization,
            amount_micros=payment.amount_micros,
            reference=f"stripe:{payment.stripe_id}",
            note=f"Stripe {payment.kind} top-up",
        )
        if payment.status != PaymentStatus.SUCCEEDED:
            payment.status = PaymentStatus.SUCCEEDED
            payment.error = ""
            payment.save(update_fields=["status", "error", "updated_at"])


def _save_card(config: stripe.StripeConfig, organization: Organization, intent_id: str) -> None:
    try:
        card = stripe.payment_method_of(config, intent_id)
    except stripe.StripeError:
        return  # the money is in; the card can be saved on the next payment
    if not card["id"]:
        return
    profile = profile_of(organization)
    profile.payment_method_id = card["id"]
    profile.card_brand = card["brand"][:30]
    profile.card_last4 = card["last4"][:4]
    profile.recharge_error = ""
    profile.save()


def handle_event(body: bytes, signature: str) -> None:
    """Apply one Stripe webhook. Unknown or unrelated events are ignored."""
    config = stripe.current()
    if not config.webhook_secret:
        raise stripe.StripeError("stripe_not_configured")
    event = stripe.verify(body, signature, config.webhook_secret)
    kind = str(event.get("type", ""))
    data: dict[str, Any] = (event.get("data") or {}).get("object") or {}
    if kind == CHECKOUT_DONE:
        payment = Payment.objects.filter(stripe_id=str(data.get("id", ""))).first()
        if payment is None or data.get("payment_status") != PAID:
            return
        _credit(payment)
        if data.get("payment_intent"):
            _save_card(config, payment.organization, str(data["payment_intent"]))
    elif kind in (INTENT_SUCCEEDED, INTENT_FAILED):
        payment = Payment.objects.filter(stripe_id=str(data.get("id", ""))).first()
        if payment is None:
            return
        if kind == INTENT_SUCCEEDED:
            _credit(payment)
        else:
            error = (data.get("last_payment_error") or {}).get("code") or "card_declined"
            _fail(payment, str(error))


def _fail(payment: Payment, code: str) -> None:
    with transaction.atomic():
        payment = Payment.objects.select_for_update().get(pk=payment.pk)
        if payment.status == PaymentStatus.SUCCEEDED:
            return
        payment.status = PaymentStatus.FAILED
        payment.error = code[:60]
        payment.save(update_fields=["status", "error", "updated_at"])
        profile = profile_of(payment.organization)
        profile.recharge_error = code[:60]
        profile.save(update_fields=["recharge_error", "updated_at"])


def recharge_if_needed(organization_id: uuid.UUID) -> Payment | None:
    """Charge the saved card when auto-recharge is on and the balance fell below the threshold.

    The profile row stays locked while Stripe is asked, so two workers never charge twice; a
    failed attempt switches nothing off but is shown to the tenant and is not retried until the
    tenant saves the rule or a card again.
    """
    config = stripe.current()
    if not config.ready:
        return None
    with transaction.atomic():
        profile = (
            BillingProfile.objects.select_for_update()
            .select_related("organization")
            .filter(organization_id=organization_id)
            .first()
        )
        if (
            profile is None
            or not profile.auto_recharge
            or not profile.payment_method_id
            or profile.recharge_error
            or profile.recharge_amount_micros <= 0
        ):
            return None
        wallet = usage.wallet_for(profile.organization)
        if wallet.balance_micros >= profile.recharge_below_micros:
            return None
        if Payment.objects.filter(
            organization_id=organization_id,
            kind=PaymentKind.AUTO,
            status=PaymentStatus.PENDING,
        ).exists():
            return None
        # One attempt per balance level: a retry after a crash reuses Stripe's idempotency key.
        key = f"recharge:{organization_id}:{wallet.balance_micros}:{wallet.updated_at.isoformat()}"
        metadata = {"organization_id": str(organization_id), "kind": PaymentKind.AUTO}
        try:
            intent = stripe.charge_saved_card(
                config,
                customer=profile.stripe_customer_id,
                payment_method=profile.payment_method_id,
                amount_micros=profile.recharge_amount_micros,
                currency=wallet.currency,
                metadata=metadata,
                idempotency_key=key,
            )
        except stripe.StripeError as exc:
            if exc.retryable:
                raise
            profile.recharge_error = exc.code
            profile.save(update_fields=["recharge_error", "updated_at"])
            intent_id = exc.payment_intent
            if isinstance(intent_id, dict) and intent_id.get("id"):
                Payment.objects.get_or_create(
                    stripe_id=str(intent_id["id"]),
                    defaults={
                        "organization": profile.organization,
                        "kind": PaymentKind.AUTO,
                        "status": PaymentStatus.FAILED,
                        "amount_micros": profile.recharge_amount_micros,
                        "currency": wallet.currency,
                        "error": exc.code,
                    },
                )
            return None
        payment, _ = Payment.objects.get_or_create(
            stripe_id=str(intent["id"]),
            defaults={
                "organization": profile.organization,
                "kind": PaymentKind.AUTO,
                "amount_micros": profile.recharge_amount_micros,
                "currency": wallet.currency,
            },
        )
    if intent.get("status") == SUCCEEDED:
        _credit(payment)
    elif intent.get("status") in ("requires_action", "requires_payment_method", "canceled"):
        _fail(payment, str(intent.get("status")))
    payment.refresh_from_db()
    return payment


def organizations_to_recharge() -> list[uuid.UUID]:
    """Organizations whose rule is on and whose balance is under their threshold."""
    rows = BillingProfile.objects.filter(
        auto_recharge=True, recharge_error="", payment_method_id__gt=""
    ).select_related("organization")
    return [
        p.organization_id
        for p in rows
        if usage.wallet_for(p.organization).balance_micros < p.recharge_below_micros
    ]


def remove_card(organization: Organization, *, actor: Actor) -> None:
    with transaction.atomic():
        profile = profile_of(organization)
        profile.payment_method_id = profile.card_brand = profile.card_last4 = ""
        profile.auto_recharge = False
        profile.save()
        record_event(
            action="crm.wallet.card_removed",
            actor=actor,
            target_type="organization",
            target_id=organization.pk,
        )
