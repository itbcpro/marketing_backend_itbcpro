"""An agent proposes email; a person decides; the gateway still has the last word."""

import json
from typing import Any

import pytest
from django.db import transaction
from django.test import Client

from actions import services as actions
from actions.models import ProposedAction
from audit.actors import Actor
from core.errors import ValidationFailedError
from crm.agent_access import services
from crm.agent_access.tests.test_agent_access import build
from crm.channels.default_email import default_email_adapter
from crm.channels.fake import FakeAdapter
from crm.consent import services as consent
from crm.sending import registry
from crm.templates import services as templates

pytestmark = pytest.mark.django_db
SYSTEM = Actor.system("test")
EMAIL = {"subject": "A question", "body": "Hello Ada, could we talk?"}


@pytest.fixture(autouse=True)
def mail(monkeypatch: Any) -> Any:
    """A fake mail server, and commit hooks that run at once."""
    monkeypatch.setattr(transaction, "on_commit", lambda func, *a, **k: func())
    fake = FakeAdapter("email")
    registry.register("email", lambda: fake)
    yield fake
    registry.unregister("email")
    registry.register("email", default_email_adapter)


def signature(workspace: Any, body: str, name: str = "Angela") -> Any:
    return templates.save_signature(workspace_id=workspace.pk, actor=SYSTEM, name=name, body=body)


@pytest.fixture
def setup(workspace: Any, owner: Any) -> dict[str, Any]:
    pipeline, deal = build(workspace, "Sales")
    _, other_deal = build(workspace, "Private")
    signed = signature(workspace, "Angela\nUnsubscribe: {{system.unsubscribe_url}}")
    token, secret = services.create_token(
        workspace.pk,
        owner.pk,
        name="ai",
        pipeline_id=pipeline.pk,
        allow_email=True,
        signature_id=signed.pk,
    )
    return {
        "deal": deal,
        "other": other_deal,
        "token": token,
        "secret": secret,
        "pipeline": pipeline,
    }


def allow(workspace: Any, contact_id: Any) -> None:
    consent.record(
        workspace_id=workspace.pk,
        actor=SYSTEM,
        contact_id=contact_id,
        channel="email",
        purpose="marketing",
        status="opted_in",
        source="form",
    )


def call(secret: str, method: str, path: str, body: Any = None) -> Any:
    return getattr(Client(), method)(
        f"/api/v1/crm-agent{path}",
        data=json.dumps(body) if body is not None else None,
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {secret}",
    )


def propose(setup: dict[str, Any], deal: str = "deal", body: Any = None) -> Any:
    return call(setup["secret"], "post", f"/deals/{setup[deal].pk}/emails", body or EMAIL)


def test_nothing_is_sent_until_a_person_approves(workspace, owner, setup, mail):
    allow(workspace, setup["deal"].contact_id)
    made = propose(setup)
    assert made.status_code == 202, made.content
    assert made.json()["status"] == "waiting_for_approval"
    assert mail.sent == []
    assert propose(setup).json()["id"] == made.json()["id"]  # a retry queues nothing new
    assert propose(setup, body={**EMAIL, "subject": "Another"}).status_code == 409

    actions.approve(workspace_id=workspace.pk, action_id=made.json()["id"], user=owner)
    (request,) = mail.sent
    assert request.subject == "A question"
    assert request.body.startswith(EMAIL["body"]) and "/unsubscribe/" in request.body
    status = call(setup["secret"], "get", f"/emails/{made.json()['id']}").json()
    assert status["status"] == "sent"


def test_without_consent_or_after_unsubscribing_it_is_refused(workspace, owner, setup, mail):
    refused = propose(setup)
    assert refused.status_code == 422 and "no_consent" in refused.content.decode()
    allow(workspace, setup["deal"].contact_id)
    made = propose(setup).json()
    consent.do_not_disturb(
        workspace_id=workspace.pk, actor=SYSTEM, contact_id=setup["deal"].contact_id
    )
    actions.approve(workspace_id=workspace.pk, action_id=made["id"], user=owner)
    assert mail.sent == []
    after = call(setup["secret"], "get", f"/emails/{made['id']}").json()
    assert after["status"] == "not_sent" and after["reason"]


def test_other_pipelines_other_tokens_and_merge_fields_are_refused(workspace, owner, setup):
    allow(workspace, setup["deal"].contact_id)
    assert propose(setup, "other").status_code == 404
    assert propose(setup, body={**EMAIL, "body": "{{contact.email}}"}).status_code == 422
    assert propose(setup, body={**EMAIL, "to": "x@y.test"}).status_code == 422
    _, plain = services.create_token(
        workspace.pk, owner.pk, name="read", pipeline_id=setup["pipeline"].pk
    )
    path = f"/deals/{setup['deal'].pk}/emails"
    assert call(plain, "post", path, EMAIL).status_code == 403


def test_a_revoked_token_stops_what_is_still_waiting(workspace, owner, setup, mail):
    allow(workspace, setup["deal"].contact_id)
    made = propose(setup).json()
    services.revoke_token(workspace.pk, owner.pk, setup["token"].pk)
    actions.approve(workspace_id=workspace.pk, action_id=made["id"], user=owner)
    assert mail.sent == []
    assert ProposedAction.objects.get(pk=made["id"]).status == "failed_final"


def test_an_approver_cannot_change_the_recipient(workspace, owner, setup, mail):
    allow(workspace, setup["deal"].contact_id)
    made = ProposedAction.objects.get(pk=propose(setup).json()["id"])
    edits = {**made.payload, "contact_id": str(setup["other"].contact_id), "body": "Edited"}
    actions.approve(workspace_id=workspace.pk, action_id=made.pk, user=owner, edits=edits)
    (request,) = mail.sent
    assert request.to == "sales@x.test" and request.body.startswith("Edited")


def test_email_needs_a_signature_with_an_unsubscribe_link(workspace, owner, setup):
    bare = signature(workspace, "Angela", name="Bare")
    for signature_id in (None, bare.pk):
        with pytest.raises(ValidationFailedError):
            services.create_token(
                workspace.pk,
                owner.pk,
                name="ai",
                pipeline_id=setup["pipeline"].pk,
                allow_email=True,
                signature_id=signature_id,
            )
