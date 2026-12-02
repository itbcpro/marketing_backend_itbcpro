"""The tenant's wallet: add funds with Stripe, keep a card, and set the auto-recharge rule."""

from __future__ import annotations

import uuid
from datetime import datetime

from django.conf import settings
from django.http import HttpRequest
from ninja import Field, Router, Schema, Status

from audit.actors import Actor
from crm.billing import payments, stripe
from crm.billing.models import Payment
from crm.usage import services as usage
from identity.authentication import api_auth
from workspaces.deps import resolve_workspace
from workspaces.models import Organization, Workspace
from workspaces.permissions import Permission

router = Router(tags=["crm-billing"], auth=api_auth)
RECENT_PAYMENTS = 20


class WalletPaymentOut(Schema):
    id: uuid.UUID
    kind: str
    status: str
    amount_micros: int
    currency: str
    error: str
    created_at: datetime


class WalletSettingsOut(Schema):
    payments_ready: bool
    currency: str
    balance_micros: int
    billing_mode: str
    low_balance_micros: int
    card_brand: str
    card_last4: str
    auto_recharge: bool
    recharge_below_micros: int
    recharge_amount_micros: int
    recharge_error: str
    min_topup_micros: int
    max_topup_micros: int
    payments: list[WalletPaymentOut]


class WalletRuleIn(Schema):
    auto_recharge: bool
    recharge_below_micros: int = Field(ge=0)
    recharge_amount_micros: int = Field(ge=0)
    low_balance_micros: int = Field(ge=0)


class WalletCheckoutIn(Schema):
    amount_micros: int = Field(gt=0)


class WalletCheckoutOut(Schema):
    url: str


def _organization(request: HttpRequest) -> tuple[Organization, Actor]:
    membership = resolve_workspace(request, Permission.MANAGE_BILLING)
    workspace = Workspace.objects.select_related("organization").get(pk=membership.workspace_id)
    return workspace.organization, Actor.human(membership.user_id)


def _out(organization: Organization) -> WalletSettingsOut:
    profile = payments.profile_of(organization)
    wallet = usage.wallet_for(organization)
    rows = Payment.objects.filter(organization=organization)[:RECENT_PAYMENTS]
    return WalletSettingsOut(
        payments_ready=stripe.current().ready,
        currency=wallet.currency,
        balance_micros=wallet.balance_micros,
        billing_mode=usage.billing_mode_of(organization),
        low_balance_micros=wallet.low_balance_micros,
        card_brand=profile.card_brand,
        card_last4=profile.card_last4,
        auto_recharge=profile.auto_recharge,
        recharge_below_micros=profile.recharge_below_micros,
        recharge_amount_micros=profile.recharge_amount_micros,
        recharge_error=profile.recharge_error,
        min_topup_micros=settings.CRM_WALLET_MIN_TOPUP_MICROS,
        max_topup_micros=settings.CRM_WALLET_MAX_TOPUP_MICROS,
        payments=[
            WalletPaymentOut(
                id=p.pk,
                kind=p.kind,
                status=p.status,
                amount_micros=p.amount_micros,
                currency=p.currency,
                error=p.error,
                created_at=p.created_at,
            )
            for p in rows
        ],
    )


@router.get("/wallet/settings", response=WalletSettingsOut, operation_id="crm_wallet_settings")
def get_settings(request: HttpRequest) -> WalletSettingsOut:
    organization, _ = _organization(request)
    return _out(organization)


@router.put("/wallet/settings", response=WalletSettingsOut, operation_id="crm_wallet_rule")
def put_rule(request: HttpRequest, payload: WalletRuleIn) -> WalletSettingsOut:
    organization, actor = _organization(request)
    payments.save_rule(
        organization,
        actor=actor,
        rule=payments.RechargeRule(
            enabled=payload.auto_recharge,
            below_micros=payload.recharge_below_micros,
            amount_micros=payload.recharge_amount_micros,
        ),
        low_balance_micros=payload.low_balance_micros,
    )
    return _out(organization)


@router.post("/wallet/checkout", response=WalletCheckoutOut, operation_id="crm_wallet_checkout")
def checkout(request: HttpRequest, payload: WalletCheckoutIn) -> WalletCheckoutOut:
    organization, actor = _organization(request)
    return WalletCheckoutOut(
        url=payments.start_checkout(organization, actor=actor, amount_micros=payload.amount_micros)
    )


@router.delete("/wallet/card", response={204: None}, operation_id="crm_wallet_remove_card")
def remove_card(request: HttpRequest) -> Status[None]:
    organization, actor = _organization(request)
    payments.remove_card(organization, actor=actor)
    return Status(204, None)
