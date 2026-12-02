"""Mailgun set up in the platform panel becomes the sender for mail that has no mailbox of its own."""

import json

import httpx
import pytest
from django.db import connection
from django.test import Client

from audit.actors import Actor
from audit.models import AuditEvent
from conftest import PASSWORD, make_user
from crm.channels.default_email import default_email_adapter
from crm.channels.email_smtp import SmtpEmailAdapter
from crm.channels.mailgun import MailgunAdapter
from crm.consent import services as consent
from crm.contacts import services as contacts
from crm.inbox.models import Message
from crm.mailboxes import http, mailgun
from crm.mailboxes.models import PlatformMailgunSettings
from crm.sending import gateway, registry
from identity.models import User
from workspaces.models import Role

pytestmark = pytest.mark.django_db
URL = "/api/v1/platform/mailgun"
JSON = "application/json"
KEY = "key-test-value-123"
FULL = {
    "enabled": True,
    "region": "us",
    "domain": "mg.example.test",
    "from_email": "postmaster@mg.example.test",
    "from_name": "Example CRM",
    "api_key": KEY,
}


@pytest.fixture(autouse=True)
def mfa_done(monkeypatch):
    monkeypatch.setattr("identity.mfa.mfa_enabled", lambda user: True)


@pytest.fixture(autouse=True)
def real_default_sender():
    registry.register("email", default_email_adapter)
    yield
    registry.register("email", default_email_adapter)


@pytest.fixture
def admin(db):
    client = Client()
    client.force_login(User.objects.create_superuser("root@example.com", PASSWORD))
    return client


class Fake:
    def __init__(self, status=200):
        self.calls: list[httpx.Request] = []
        self.status = status

    def __call__(self, request):
        self.calls.append(request)
        return httpx.Response(
            self.status, json={"id": "<mg-1@mg.example.test>", "message": "Queued"}
        )


@pytest.fixture
def fake(monkeypatch):
    server = Fake()
    monkeypatch.setattr(http, "client", lambda: httpx.Client(transport=httpx.MockTransport(server)))
    return server


def put(client, **body):
    return client.put(URL, json.dumps(body), content_type=JSON)


def test_saving_keeps_the_key_sealed_and_never_returns_it(admin):
    response = put(admin, **FULL)
    assert response.status_code == 200, response.content
    body = response.json()
    assert body == {
        **{k: v for k, v in FULL.items() if k != "api_key"},
        "ready": True,
        "api_key_set": True,
    }
    assert KEY not in response.content.decode() and KEY not in admin.get(URL).content.decode()
    with connection.cursor() as cursor:
        cursor.execute("SELECT api_key_ciphertext FROM crm_mailboxes_platformmailgunsettings")
        assert KEY.encode() not in bytes(cursor.fetchone()[0])
    assert mailgun.current().api_key == KEY
    event = AuditEvent.objects.get(action="platform.mailgun_updated")
    assert "api_key" in event.after["fields"] and KEY not in json.dumps(event.after)


@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        ("region", "mars", "invalid_value"),
        ("domain", "not a domain", "invalid_domain"),
        ("from_email", "nobody", "invalid_email"),
        ("from_email", "boss@other.test", "domain_mismatch"),
    ],
)
def test_bad_settings_are_refused(admin, field, value, code):
    response = put(admin, **{**FULL, field: value})
    assert response.status_code == 422
    assert any(e["type"] == code for e in response.json()["errors"])
    assert not PlatformMailgunSettings.objects.exists()


def test_a_sender_on_the_parent_domain_is_allowed(admin):
    assert put(admin, **{**FULL, "from_email": "hello@example.test"}).status_code == 200


def test_the_key_is_kept_when_left_out_and_removed_with_an_empty_value(admin):
    put(admin, **FULL)
    assert put(admin, from_name="Other").json()["api_key_set"] is True
    cleared = put(admin, api_key="").json()
    assert cleared["api_key_set"] is False and cleared["ready"] is False


def test_mailgun_is_the_default_sender_only_when_ready(admin):
    assert isinstance(default_email_adapter(), SmtpEmailAdapter)
    put(admin, **FULL)
    assert isinstance(default_email_adapter(), MailgunAdapter)
    put(admin, enabled=False)
    assert isinstance(default_email_adapter(), SmtpEmailAdapter)


def test_mail_without_a_mailbox_goes_out_through_mailgun(admin, workspace, fake):
    put(admin, **FULL)
    person = contacts.create_contact(
        workspace_id=workspace.pk, actor=Actor.system("t"), data={"email": "bob@example.com"}
    )
    consent.record(
        workspace_id=workspace.pk,
        actor=Actor.system("t"),
        contact_id=person.pk,
        channel="email",
        purpose="marketing",
        status="opted_in",
        source="form",
    )
    outcome = gateway.send(
        workspace_id=workspace.pk,
        actor=Actor.system("t"),
        contact_id=person.pk,
        channel="email",
        body="Hello Bob",
        subject="Hi",
        purpose="transactional",
    )
    message = Message.objects.get(pk=outcome.message.pk)
    assert message.status == "sent", message.error_code
    (call,) = fake.calls
    assert str(call.url) == "https://api.mailgun.net/v3/mg.example.test/messages.mime"
    assert call.headers["Authorization"].startswith("Basic ")
    raw = call.content.decode("utf-8", "replace")
    assert "Example CRM <postmaster@mg.example.test>" in raw and "bob@example.com" in raw
    assert "Hello Bob" in raw


def test_the_eu_region_uses_mailguns_eu_host(admin, fake):
    put(admin, **{**FULL, "region": "eu"})
    mailgun.send_mime(mailgun.current(), to="a@b.test", raw=b"Subject: x\r\n\r\nx")
    assert str(fake.calls[0].url).startswith("https://api.eu.mailgun.net/v3/")


@pytest.mark.parametrize(
    ("status", "code", "retry"),
    [
        (401, "mailgun_unauthorised", False),
        (400, "email_rejected", False),
        (429, "email_unavailable", True),
        (502, "email_unavailable", True),
    ],
)
def test_mailgun_answers_are_mapped(admin, monkeypatch, status, code, retry):
    put(admin, **FULL)
    monkeypatch.setattr(
        http, "client", lambda: httpx.Client(transport=httpx.MockTransport(Fake(status)))
    )
    with pytest.raises(mailgun.MailgunError) as caught:
        mailgun.send_mime(mailgun.current(), to="a@b.test", raw=b"x")
    assert (caught.value.code, caught.value.retryable) == (code, retry)


def test_the_panel_sends_a_test_message(admin, fake):
    put(admin, **FULL)
    ok = admin.post(f"{URL}/test", json.dumps({"to": "me@example.com"}), content_type=JSON)
    assert ok.json() == {"ok": True, "code": ""} and len(fake.calls) == 1
    bad = admin.post(f"{URL}/test", json.dumps({"to": "nope"}), content_type=JSON)
    assert bad.status_code == 422
    put(admin, enabled=False)
    off = admin.post(f"{URL}/test", json.dumps({"to": "me@example.com"}), content_type=JSON)
    assert off.json() == {"ok": False, "code": "mailgun_not_configured"}


def test_only_a_platform_administrator_may_use_it(workspace, owner):
    for user in (owner, make_user("viewer@example.com", workspace, Role.VIEWER)):
        client = Client()
        client.force_login(user)
        assert client.get(URL).status_code == 404
        assert put(client, **FULL).status_code == 404
        assert (
            client.post(
                f"{URL}/test", json.dumps({"to": "a@b.test"}), content_type=JSON
            ).status_code
            == 404
        )
    assert not PlatformMailgunSettings.objects.exists()
