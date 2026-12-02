"""Paying into the wallet with Stripe: checkout, webhook, saved card and auto-recharge.

Stripe is never called: a fake answers on a mock transport, and webhooks are signed here.
"""

import hashlib
import hmac
import json
import time

import httpx
import pytest
from django.test import Client

from audit.actors import Actor
from conftest import make_user
from core.errors import ValidationFailedError
from crm.billing import payments, stripe
from crm.billing.models import BillingProfile, Payment
from crm.usage import wallet
from identity.models import User
from workspaces.models import Role
from workspaces.services import create_workspace

pytestmark = pytest.mark.django_db
WHSEC = "whsec_test_secret"
ADMIN = Actor.system("test")
HOOK = "/api/v1/crm-public/stripe/webhook"


class FakeStripe:
    def __init__(self):
        self.calls: list[tuple[str, str, dict]] = []
        self.charge_status = "succeeded"
        self.decline = ""

    def __call__(self, request: httpx.Request) -> httpx.Response:  # noqa: PLR0911
        form = dict(httpx.QueryParams(request.content.decode())) if request.content else {}
        self.calls.append((request.method, request.url.path, form))
        path = request.url.path
        if path == "/v1/customers":
            return httpx.Response(200, json={"id": "cus_1"})
        if path == "/v1/checkout/sessions":
            return httpx.Response(200, json={"id": "cs_1", "url": "https://checkout.test/cs_1"})
        if path.startswith("/v1/payment_intents/"):
            card = {"brand": "visa", "last4": "4242"}
            return httpx.Response(200, json={"payment_method": {"id": "pm_1", "card": card}})
        if path == "/v1/payment_intents":
            if self.decline:
                error = {"code": "card_declined", "payment_intent": {"id": "pi_bad"}}
                return httpx.Response(402, json={"error": error})
            return httpx.Response(200, json={"id": "pi_1", "status": self.charge_status})
        if path == "/v1/balance":
            return httpx.Response(200, json={"available": []})
        return httpx.Response(404, json={})


@pytest.fixture
def fake(monkeypatch, db):
    server = FakeStripe()
    monkeypatch.setattr(
        stripe, "client", lambda: httpx.Client(transport=httpx.MockTransport(server))
    )
    admin = User.objects.create_superuser("root@example.com", "x-Password-123")
    stripe.save(
        admin_id=admin.pk,
        changes={"enabled": True, "secret_key": "sk_test_1", "webhook_secret": WHSEC},
    )
    return server


@pytest.fixture
def org(workspace):
    return workspace.organization


def signed(event: dict) -> tuple[bytes, str]:
    body = json.dumps(event).encode()
    stamp = int(time.time())
    digest = hmac.new(WHSEC.encode(), f"{stamp}.".encode() + body, hashlib.sha256).hexdigest()
    return body, f"t={stamp},v1={digest}"


def post_hook(event: dict, signature: str | None = None):
    body, header = signed(event)
    return Client().post(
        HOOK, body, content_type="application/json", HTTP_STRIPE_SIGNATURE=signature or header
    )


def paid_checkout():
    return {
        "type": "checkout.session.completed",
        "data": {"object": {"id": "cs_1", "payment_status": "paid", "payment_intent": "pi_c"}},
    }


def test_checkout_then_webhook_credits_once_and_saves_the_card(fake, org):
    url = payments.start_checkout(org, actor=ADMIN, amount_micros=500_000_000)
    assert url == "https://checkout.test/cs_1"
    session = next(form for m, p, form in fake.calls if p == "/v1/checkout/sessions")
    assert session["line_items[0][price_data][unit_amount]"] == "50000"  # cents
    assert session["payment_intent_data[setup_future_usage]"] == "off_session"
    assert wallet.get_wallet(org).balance_micros == 0  # nothing until Stripe says it was paid
    assert post_hook(paid_checkout()).status_code == 200
    assert post_hook(paid_checkout()).status_code == 200  # Stripe retries; credited once
    assert wallet.get_wallet(org).balance_micros == 500_000_000
    assert Payment.objects.get(stripe_id="cs_1").status == "succeeded"
    profile = BillingProfile.objects.get(organization=org)
    assert (profile.payment_method_id, profile.card_last4) == ("pm_1", "4242")


def test_a_forged_or_unknown_webhook_changes_nothing(fake, org):
    payments.start_checkout(org, actor=ADMIN, amount_micros=500_000_000)
    assert post_hook(paid_checkout(), signature="t=1,v1=deadbeef").status_code == 403
    unknown = {"type": "checkout.session.completed", "data": {"object": {"id": "cs_other"}}}
    assert post_hook(unknown).status_code == 200
    assert wallet.get_wallet(org).balance_micros == 0


def test_amounts_outside_the_limits_are_refused(fake, org):
    with pytest.raises(ValidationFailedError):
        payments.start_checkout(org, actor=ADMIN, amount_micros=1_000_000)  # below the minimum


def with_card(org, *, below=50_000_000, amount=500_000_000):
    BillingProfile.objects.update_or_create(
        organization=org,
        defaults={"stripe_customer_id": "cus_1", "payment_method_id": "pm_1", "card_last4": "4242"},
    )
    return payments.save_rule(
        org,
        actor=ADMIN,
        rule=payments.RechargeRule(enabled=True, below_micros=below, amount_micros=amount),
        low_balance_micros=0,
    )


def test_auto_recharge_charges_the_saved_card_when_the_balance_falls_below(fake, org):
    with_card(org)
    wallet.top_up(org, amount_micros=60_000_000, reference="seed")
    assert payments.recharge_if_needed(org.pk) is None  # 60 is not below 50
    wallet.debit(org, amount_micros=20_000_000, reference="use", workspace_id=None)
    assert payments.organizations_to_recharge() == [org.pk]
    payment = payments.recharge_if_needed(org.pk)
    assert payment is not None and payment.status == "succeeded"
    assert wallet.get_wallet(org).balance_micros == 540_000_000
    charge = next(form for m, p, form in fake.calls if p == "/v1/payment_intents")
    assert (charge["off_session"], charge["amount"], charge["payment_method"]) == (
        "true",
        "50000",
        "pm_1",
    )
    assert payments.recharge_if_needed(org.pk) is None  # back above the threshold
    # The webhook for the same charge arrives later and adds nothing.
    event = {"type": "payment_intent.succeeded", "data": {"object": {"id": "pi_1"}}}
    assert post_hook(event).status_code == 200
    assert wallet.get_wallet(org).balance_micros == 540_000_000


def test_a_declined_card_stops_auto_recharge_and_tells_the_tenant(fake, org):
    with_card(org)
    fake.decline = "card_declined"
    assert payments.recharge_if_needed(org.pk) is None
    profile = BillingProfile.objects.get(organization=org)
    assert profile.recharge_error == "card_declined"
    assert Payment.objects.get(stripe_id="pi_bad").status == "failed"
    calls = len(fake.calls)
    assert payments.recharge_if_needed(org.pk) is None and len(fake.calls) == calls  # no retry
    assert payments.organizations_to_recharge() == []


def test_auto_recharge_needs_a_card(fake, org):
    with pytest.raises(ValidationFailedError):
        payments.save_rule(
            org,
            actor=ADMIN,
            rule=payments.RechargeRule(enabled=True, below_micros=1, amount_micros=500_000_000),
            low_balance_micros=0,
        )


def test_wallet_api_for_billing_managers_only_and_per_organization(
    fake, workspace, owner, settings
):
    settings.CRM_DEFAULT_BILLING_MODE = "prepaid"  # the shipped default
    client = Client()
    client.force_login(owner)
    headers = {"HTTP_X_WORKSPACE_ID": str(workspace.pk)}
    body = client.get("/api/v1/crm/wallet/settings", **headers).json()
    assert body["payments_ready"] is True and body["billing_mode"] == "prepaid"
    with_card(workspace.organization)
    rule = {
        "auto_recharge": True,
        "recharge_below_micros": 100_000_000,
        "recharge_amount_micros": 500_000_000,
        "low_balance_micros": 150_000_000,
    }
    saved = client.put(
        "/api/v1/crm/wallet/settings", json.dumps(rule), content_type="application/json", **headers
    ).json()
    assert (saved["recharge_below_micros"], saved["low_balance_micros"]) == (
        100_000_000,
        150_000_000,
    )
    viewer = make_user("viewer@example.com", workspace, Role.VIEWER)
    other = Client()
    other.force_login(viewer)
    assert other.get("/api/v1/crm/wallet/settings", **headers).status_code in (403, 404)
    # Someone from another organization cannot see or change this one.
    stranger = make_user("stranger@example.com")
    elsewhere = create_workspace(name="Other", owner=stranger)
    outsider = Client()
    outsider.force_login(stranger)
    # Not a member: indistinguishable from an unknown workspace.
    assert outsider.get("/api/v1/crm/wallet/settings", **headers).status_code in (403, 404, 422)
    mine = outsider.get("/api/v1/crm/wallet/settings", HTTP_X_WORKSPACE_ID=str(elsewhere.pk)).json()
    assert mine["auto_recharge"] is False and mine["card_last4"] == ""


def test_platform_stripe_settings_never_return_secrets(fake, monkeypatch):
    client = Client()
    client.force_login(User.objects.get(email="root@example.com"))
    monkeypatch.setattr("identity.mfa.mfa_enabled", lambda user: True)
    if True:
        body = client.get("/api/v1/platform/stripe").json()
        assert body["ready"] is True and body["secret_key_set"] and body["webhook_secret_set"]
        assert "sk_test_1" not in json.dumps(body) and WHSEC not in json.dumps(body)
        bad = client.put(
            "/api/v1/platform/stripe",
            json.dumps({"secret_key": "nope"}),
            content_type="application/json",
        )
        assert bad.status_code == 422
        assert client.post("/api/v1/platform/stripe/check").json() == {"ok": True, "code": ""}
