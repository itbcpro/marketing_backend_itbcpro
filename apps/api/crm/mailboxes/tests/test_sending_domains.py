"""Each workspace sends platform mail from its own verified domain; marketing waits for one.

Mailgun is a fake on a mock transport: no real provider is called.
"""

import hashlib
import hmac
import json
import time

import httpx
import pytest
from django.test import Client

from audit.actors import Actor
from conftest import PASSWORD, make_user
from core.errors import ConflictError, ValidationFailedError
from crm.channels.default_email import default_email_adapter
from crm.consent import services as consent
from crm.contacts import services as contacts
from crm.inbox.models import Message
from crm.mailboxes import http, mailgun, sending_domains
from crm.mailboxes.models import SendingDomain
from crm.sending import gateway, registry
from identity.models import User
from workspaces.models import Role
from workspaces.services import create_workspace

pytestmark = pytest.mark.django_db
JSON = "application/json"
WEBHOOK_KEY = "mg-webhook-key-123"
ACTOR = Actor.system("test")
URL = "/api/v1/crm/email/sending-domain"


class FakeMailgun:
    def __init__(self):
        self.calls: list[tuple[str, str, str]] = []
        self.active = False

    def _domain(self, name):
        state = "active" if self.active else "unverified"
        valid = "valid" if self.active else "unknown"
        return {
            "domain": {"name": name, "state": state},
            "sending_dns_records": [
                {
                    "record_type": "TXT",
                    "name": name,
                    "value": "v=spf1 include:mailgun.org ~all",
                    "valid": valid,
                },
                {
                    "record_type": "TXT",
                    "name": f"k1._domainkey.{name}",
                    "value": "k=rsa; p=AB",
                    "valid": valid,
                },
            ],
            "receiving_dns_records": [
                {
                    "record_type": "MX",
                    "name": name,
                    "value": "mxa.mailgun.org",
                    "priority": "10",
                    "valid": valid,
                },
            ],
        }

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append((request.method, path, request.content.decode("utf-8", "replace")))
        if path == "/v3/domains" and request.method == "POST":
            name = dict(httpx.QueryParams(request.content.decode()))["name"]
            return httpx.Response(200, json=self._domain(name))
        if path.endswith("/verify"):
            return httpx.Response(200, json=self._domain(path.split("/")[3]))
        if "/webhooks" in path or request.method == "DELETE":
            return httpx.Response(200, json={})
        if path.endswith("/messages.mime"):
            return httpx.Response(200, json={"id": "<mg-1>", "message": "Queued"})
        return httpx.Response(404, json={})


@pytest.fixture
def fake(monkeypatch):
    server = FakeMailgun()
    monkeypatch.setattr(http, "client", lambda: httpx.Client(transport=httpx.MockTransport(server)))
    return server


@pytest.fixture
def platform_mailgun(db, fake):
    admin = User.objects.create_superuser("root@example.com", PASSWORD)
    mailgun.save(
        admin_id=admin.pk,
        changes={
            "enabled": True,
            "region": "us",
            "domain": "mg.platform.test",
            "from_email": "postmaster@mg.platform.test",
            "from_name": "Platform",
            "api_key": "key-1",
            "webhook_key": WEBHOOK_KEY,
        },
    )
    registry.register("email", default_email_adapter)
    yield
    registry.register("email", default_email_adapter)


@pytest.fixture(autouse=True)
def _commit_hooks(monkeypatch):
    from django.db import transaction

    monkeypatch.setattr(transaction, "on_commit", lambda func, *a, **k: func())


def person(workspace, purpose="marketing"):
    c = contacts.create_contact(
        workspace_id=workspace.pk, actor=ACTOR, data={"email": "bob@example.com"}
    )
    consent.record(
        workspace_id=workspace.pk,
        actor=ACTOR,
        contact_id=c.pk,
        channel="email",
        purpose=purpose,
        status="opted_in",
        source="form",
    )
    return c


def mail(workspace, contact, purpose):
    return gateway.send(
        workspace_id=workspace.pk,
        actor=ACTOR,
        contact_id=contact.pk,
        channel="email",
        body="Hello",
        subject="Hi",
        purpose=purpose,
    )


def test_marketing_through_the_platform_waits_for_the_workspaces_own_domain(
    workspace, platform_mailgun, fake
):
    bob = person(workspace)
    held = mail(workspace, bob, "marketing")
    assert held.blocked and held.reason == "sending_domain_required"
    service = mail(workspace, bob, "transactional")  # service mail still goes out
    assert Message.objects.get(pk=service.message.pk).status == "sent"


def test_adding_and_verifying_a_domain_then_sending_from_it(workspace, platform_mailgun, fake):
    row = sending_domains.add(
        workspace_id=workspace.pk, actor=ACTOR, domain="Mail.Acme.test", local_part="News"
    )
    assert (row.domain, row.local_part, row.status) == ("mail.acme.test", "news", "pending")
    assert {r["kind"] for r in row.records} == {"TXT"}  # never MX: inbound mail stays put
    assert sending_domains.verified_sender(workspace.pk) is None
    fake.active = True
    row = sending_domains.check(workspace_id=workspace.pk)
    assert row.status == "verified" and all(r["valid"] for r in row.records)
    hooks = [c for c in fake.calls if "/webhooks" in c[1]]
    assert {c[2].split("&")[0] for c in hooks} == {
        "id=delivered",
        "id=permanent_fail",
        "id=complained",
    }
    bob = person(workspace)
    outcome = mail(workspace, bob, "marketing")
    assert Message.objects.get(pk=outcome.message.pk).status == "sent"
    sent = [c for c in fake.calls if c[1].endswith("/messages.mime")][-1]
    assert sent[1] == "/v3/mail.acme.test/messages.mime"
    assert "Acme Marketing <news@mail.acme.test>" in sent[2]


def test_mailgun_reports_delivery_back_to_the_message(workspace, platform_mailgun, fake):
    bob = person(workspace, purpose="transactional")
    message = Message.objects.get(pk=mail(workspace, bob, "transactional").message.pk)
    stamp, token = str(int(time.time())), "t1"
    signature = hmac.new(WEBHOOK_KEY.encode(), f"{stamp}{token}".encode(), hashlib.sha256)
    payload = {
        "signature": {"timestamp": stamp, "token": token, "signature": signature.hexdigest()},
        "event-data": {
            "event": "delivered",
            "timestamp": time.time(),
            "message": {"headers": {"message-id": message.provider_message_id.strip("<>")}},
            "user-variables": {"workspace_id": str(workspace.pk)},
        },
    }
    response = Client().post("/api/v1/crm-public/mailgun/events", json.dumps(payload), JSON)
    assert response.status_code == 200
    message.refresh_from_db()
    assert message.status == "delivered"


def test_bad_domains_are_refused_and_a_domain_has_one_owner(
    workspace, owner, platform_mailgun, fake
):
    for bad in ("not a domain", "mg.platform.test", "x.mg.platform.test"):
        with pytest.raises(ValidationFailedError):
            sending_domains.add(workspace_id=workspace.pk, actor=ACTOR, domain=bad, local_part="a")
    sending_domains.add(workspace_id=workspace.pk, actor=ACTOR, domain="acme.test", local_part="a")
    with pytest.raises(ConflictError):  # one per workspace
        sending_domains.add(workspace_id=workspace.pk, actor=ACTOR, domain="b.test", local_part="a")
    other = create_workspace(name="Other Co", owner=owner)
    with pytest.raises(ConflictError):  # and never someone else's
        sending_domains.add(workspace_id=other.pk, actor=ACTOR, domain="acme.test", local_part="a")


def test_removing_the_domain_stops_sending_from_it(workspace, platform_mailgun, fake):
    fake.active = True
    sending_domains.add(workspace_id=workspace.pk, actor=ACTOR, domain="acme.test", local_part="a")
    sending_domains.remove(workspace_id=workspace.pk, actor=ACTOR)
    assert ("DELETE", "/v3/domains/acme.test", "") in fake.calls
    assert not SendingDomain.objects.exists()
    assert sending_domains.verified_sender(workspace.pk) is None


def test_api_for_channel_managers_and_per_workspace(workspace, owner, platform_mailgun, fake):
    client = Client()
    client.force_login(owner)
    mine = {"HTTP_X_WORKSPACE_ID": str(workspace.pk)}
    assert client.get(URL, **mine).json() == {"domain": None, "required": True}
    body = {"domain": "mail.acme.test", "local_part": "hello"}
    added = client.post(URL, json.dumps(body), JSON, **mine)
    assert added.status_code == 201 and added.json()["domain"]["address"] == "hello@mail.acme.test"
    fake.active = True
    checked = client.post(f"{URL}/check", **mine).json()
    assert checked["domain"]["status"] == "verified" and checked["required"] is False
    renamed = client.patch(URL, json.dumps({"local_part": "news"}), JSON, **mine).json()
    assert renamed["domain"]["address"] == "news@mail.acme.test"
    sender = Client()
    sender.force_login(make_user("rep@example.com", workspace, Role.EDITOR))
    assert sender.post(URL, json.dumps(body), JSON, **mine).status_code == 403
    other = create_workspace(name="Other Co", owner=owner)
    theirs = client.get(URL, HTTP_X_WORKSPACE_ID=str(other.pk)).json()
    assert theirs == {"domain": None, "required": True}


@pytest.mark.parametrize("status", [401, 403])
def test_a_key_that_may_not_manage_domains_is_explained(
    workspace, platform_mailgun, monkeypatch, status
):
    monkeypatch.setattr(
        http,
        "client",
        lambda: httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(status))),
    )
    with pytest.raises(ValidationFailedError) as caught:
        sending_domains.add(
            workspace_id=workspace.pk, actor=ACTOR, domain="acme.test", local_part="a"
        )
    assert caught.value.params["errors"] == {"domain": "mailgun_domains_refused"}
    assert not SendingDomain.objects.exists()
