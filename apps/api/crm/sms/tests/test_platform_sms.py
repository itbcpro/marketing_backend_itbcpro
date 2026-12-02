"""Numbers of the platform's own Twilio account: sent through it, charged to the wallet, and their
replies routed back to the workspace that holds them. Twilio is the simulator, never the real API.
"""

import json
from datetime import UTC, datetime

import pytest
from django.test import Client

from audit.actors import Actor
from audit.outbox import dispatch_batch
from conftest import PASSWORD
from core.errors import ConflictError
from crm.channels.twilio_sms import TwilioSmsAdapter
from crm.consent import services as consent
from crm.contacts import services as contacts
from crm.inbox import services as inbox
from crm.inbox.models import Message
from crm.sending import gateway, registry
from crm.sms import platform, services
from crm.sms.simulator import SimulatedTwilio
from crm.sms.twilio_client import expected_signature
from crm.usage import wallet
from crm.usage.models import RateCard, UsageRecord
from identity.models import User
from workspaces.services import create_workspace

pytestmark = pytest.mark.django_db
SYSTEM = Actor.system("test")
PLATFORM_NUMBER = "+14165550123"
OWN_NUMBER = "+14165550100"
TOKEN = "platform-token"


@pytest.fixture
def twilio(monkeypatch):
    sim = SimulatedTwilio()
    monkeypatch.setattr(services, "transport_factory", sim.transport)
    registry.register("sms", TwilioSmsAdapter)
    return sim


@pytest.fixture
def admin(db):
    return User.objects.create_superuser("root@example.com", PASSWORD)


@pytest.fixture
def platform_ready(admin, twilio):
    platform.save(admin_id=admin.pk, enabled=True, account_sid="ACplatform", auth_token=TOKEN)


@pytest.fixture
def person(workspace):
    c = contacts.create_contact(
        workspace_id=workspace.pk, actor=SYSTEM, data={"phone": "+1 416 555 0111"}
    )
    for purpose in ("marketing", "transactional"):
        consent.record(
            workspace_id=workspace.pk,
            actor=SYSTEM,
            contact_id=c.pk,
            channel="sms",
            purpose=purpose,
            status="opted_in",
            source="form",
        )
    return c


@pytest.fixture(autouse=True)
def _rated(settings, monkeypatch):
    from django.db import transaction

    monkeypatch.setattr(transaction, "on_commit", lambda func, *a, **k: func())
    settings.CRM_DEFAULT_BILLING_MODE = "prepaid"
    RateCard.objects.create(
        channel="sms",
        currency=settings.CRM_WALLET_CURRENCY,
        cost_micros=8_000,
        price_micros=15_000,
        effective_from=datetime(2020, 1, 1, tzinfo=UTC),
    )


def text(workspace, person, body="Hello there", purpose="transactional"):
    return gateway.send(
        workspace_id=workspace.pk,
        actor=SYSTEM,
        contact_id=person.pk,
        channel="sms",
        body=body,
        purpose=purpose,
    )


def test_a_platform_number_sends_through_the_platform_and_is_charged(
    workspace, person, admin, platform_ready, twilio
):
    platform.assign_number(admin_id=admin.pk, workspace_id=workspace.pk, number=PLATFORM_NUMBER)
    blocked = text(workspace, person)
    assert blocked.reason == "insufficient_funds"  # prepaid and the wallet is empty
    wallet.top_up(workspace.organization, amount_micros=1_000_000, reference="seed")
    outcome = text(workspace, person, body="Again")
    message = Message.objects.get(pk=outcome.message.pk)
    assert message.status == "sent", message.error_code
    sent = twilio.messages[-1]
    assert sent["From"] == [PLATFORM_NUMBER]
    assert sent["StatusCallback"] == [platform.callback_url("status")]
    dispatch_batch()
    assert UsageRecord.objects.get(message=message).price_micros == 15_000
    assert wallet.get_wallet(workspace.organization).balance_micros == 985_000


def test_the_workspaces_own_twilio_number_is_free(workspace, person, twilio):
    services.connect(workspace.pk, account_sid="AC123", auth_token="own-token")
    inbox.add_account(workspace.pk, channel="sms", provider="twilio", external_id=OWN_NUMBER)
    outcome = text(workspace, person)  # prepaid with an empty wallet, yet allowed
    message = Message.objects.get(pk=outcome.message.pk)
    assert message.status == "sent", message.error_code
    dispatch_batch()
    assert UsageRecord.objects.get(message=message).price_micros == 0


def test_marketing_texts_always_say_how_to_stop(workspace, person, twilio):
    services.connect(workspace.pk, account_sid="AC123", auth_token="own-token")
    inbox.add_account(workspace.pk, channel="sms", provider="twilio", external_id=OWN_NUMBER)
    added = text(workspace, person, body="Sale today", purpose="marketing")
    assert Message.objects.get(pk=added.message.pk).body == "Sale today\nReply STOP to opt out."
    kept = text(workspace, person, body="Sale. Text stop to quit", purpose="marketing")
    assert Message.objects.get(pk=kept.message.pk).body == "Sale. Text stop to quit"
    service = text(workspace, person, body="Your code is 1234")
    assert Message.objects.get(pk=service.message.pk).body == "Your code is 1234"


def _post(kind, params, *, token=TOKEN, signature=None):
    url = platform.callback_url(kind)
    sig = signature if signature is not None else expected_signature(token, url, params)
    return Client().post(
        f"/api/v1/crm-public/sms/platform/{kind}", data=params, HTTP_X_TWILIO_SIGNATURE=sig
    )


def test_replies_to_a_platform_number_reach_the_workspace_holding_it(
    workspace, owner, admin, platform_ready
):
    other = create_workspace(name="Other Co", owner=owner)
    platform.assign_number(admin_id=admin.pk, workspace_id=workspace.pk, number=PLATFORM_NUMBER)
    params = {"MessageSid": "SMp1", "From": "+14165550199", "To": PLATFORM_NUMBER, "Body": "Hi"}
    assert _post("inbound", params, token="wrong").status_code == 403
    assert _post("inbound", params).status_code == 200
    row = Message.objects.get(provider_message_id="SMp1")
    assert row.workspace_id == workspace.pk and row.workspace_id != other.pk
    stop = {"MessageSid": "SMp2", "From": "+14165550199", "To": PLATFORM_NUMBER, "Body": "STOP"}
    assert _post("inbound", stop).status_code == 200
    unknown = {**params, "MessageSid": "SMp3", "To": "+14165550999"}
    assert _post("inbound", unknown).status_code == 404


def test_a_number_belongs_to_one_workspace_at_a_time(workspace, owner, admin, platform_ready):
    other = create_workspace(name="Other Co", owner=owner)
    row = platform.assign_number(
        admin_id=admin.pk, workspace_id=workspace.pk, number=PLATFORM_NUMBER
    )
    with pytest.raises(ConflictError):
        platform.assign_number(admin_id=admin.pk, workspace_id=other.pk, number=PLATFORM_NUMBER)
    platform.release_number(admin_id=admin.pk, workspace_id=workspace.pk, account_id=row.pk)
    platform.assign_number(admin_id=admin.pk, workspace_id=other.pk, number=PLATFORM_NUMBER)
    assert [n.external_id for n in platform.numbers_of(other.pk)] == [PLATFORM_NUMBER]
    assert platform.numbers_of(workspace.pk) == []


def test_platform_twilio_panel_for_administrators_only(
    workspace, owner, admin, twilio, monkeypatch
):
    monkeypatch.setattr("identity.mfa.mfa_enabled", lambda user: True)
    client = Client()
    client.force_login(admin)
    body = {"enabled": True, "account_sid": "ACplatform", "auth_token": TOKEN}
    saved = client.put("/api/v1/platform/twilio", json.dumps(body), content_type="application/json")
    assert saved.status_code == 200 and saved.json()["ready"] is True
    assert TOKEN not in saved.content.decode()
    added = client.post(
        f"/api/v1/platform/tenants/{workspace.pk}/sms-numbers",
        json.dumps({"number": "416-555-0123", "label": "Main"}),
        content_type="application/json",
    )
    assert added.status_code == 201 and added.json()["number"] == PLATFORM_NUMBER
    tenant = Client()
    tenant.force_login(owner)
    assert tenant.get("/api/v1/platform/twilio").status_code == 404
    assert tenant.get(f"/api/v1/platform/tenants/{workspace.pk}/sms-numbers").status_code == 404
