"""The agent token reads and edits one pipeline, and can do nothing else."""

import json
import uuid
from datetime import timedelta
from typing import Any

import pytest
from django.test import Client
from django.utils import timezone

from audit.actors import Actor
from audit.models import AuditEvent
from conftest import make_user
from crm.agent_access import services
from crm.agent_access.models import AgentToken
from crm.contacts import services as contacts
from crm.pipelines import services as pipelines
from workspaces.models import Membership, Role
from workspaces.services import create_workspace

pytestmark = pytest.mark.django_db
SYSTEM = Actor.system("test")
STAGES = [("New", 10), ("Won it", 90)]


def build(workspace: Any, name: str) -> tuple[Any, Any]:
    pipeline = pipelines.create_pipeline(workspace.pk, name=name, stages=STAGES)
    person = contacts.create_contact(
        workspace_id=workspace.pk,
        actor=SYSTEM,
        data={"first_name": "Ada", "email": f"{name.lower()}@x.test"},
    )
    deal = pipelines.create_opportunity(
        workspace.pk, SYSTEM, contact_id=person.pk, pipeline_id=pipeline.pk, name=f"{name} deal"
    )
    return pipeline, deal


@pytest.fixture
def setup(workspace: Any, owner: Any) -> dict[str, Any]:
    pipeline, deal = build(workspace, "Sales")
    other_pipeline, other_deal = build(workspace, "Private")
    token, secret = services.create_token(
        workspace.pk, owner.pk, name="ai", pipeline_id=pipeline.pk
    )
    return {
        "pipeline": pipeline,
        "deal": deal,
        "other_pipeline": other_pipeline,
        "other_deal": other_deal,
        "token": token,
        "secret": secret,
    }


def call(secret: str, method: str, path: str, body: Any = None, **extra: Any) -> Any:
    kwargs: dict[str, Any] = {"HTTP_AUTHORIZATION": f"Bearer {secret}", **extra}
    if body is not None:
        kwargs |= {"data": json.dumps(body), "content_type": "application/json"}
    return getattr(Client(), method)(f"/api/v1{path}", **kwargs)


def agent(setup: dict[str, Any], method: str, path: str, body: Any = None) -> Any:
    return call(setup["secret"], method, f"/crm-agent{path}", body)


def test_reads_only_its_own_pipeline_without_contact_data(setup: dict[str, Any]) -> None:
    assert agent(setup, "get", "/pipeline").json()["name"] == "Sales"
    rows = agent(setup, "get", "/deals").json()
    assert [r["name"] for r in rows] == ["Sales deal"]
    assert not {"contact_id", "contact_name", "custom"} & set(rows[0])
    assert agent(setup, "get", f"/deals/{setup['other_deal'].pk}").status_code == 404


def test_edits_allowed_fields_and_audits_before_and_after(setup: dict[str, Any]) -> None:
    path = f"/deals/{setup['deal'].pk}"
    body = {"priority": "high", "tags": ["hot"], "expected_close_date": "2030-01-02"}
    assert agent(setup, "patch", path, body).status_code == 200
    event = AuditEvent.objects.get(action=services.UPDATED)
    assert event.actor_type == "agent"
    assert event.before == {"priority": "normal", "tags": [], "expected_close_date": None}
    assert event.after == body


def test_assigns_a_deal_to_a_team_member(setup: dict[str, Any], owner: Any) -> None:
    team = call(setup["secret"], "get", "/crm-agent/team").json()
    assert [p["id"] for p in team] == [str(owner.pk)]
    deal = setup["deal"]
    body = {"assigned_to": str(owner.pk), "tags": ["x"]}
    done = call(setup["secret"], "patch", f"/crm-agent/deals/{deal.pk}", body)
    assert done.status_code == 200, done.content
    assert done.json()["assigned_to"] == str(owner.pk)
    deal.refresh_from_db()
    assert deal.assigned_to_id == owner.pk


def test_assignment_needs_a_member_and_cannot_be_cleared(setup: dict[str, Any]) -> None:
    path = f"/crm-agent/deals/{setup['deal'].pk}"
    stranger = call(setup["secret"], "patch", path, {"assigned_to": str(uuid.uuid4())})
    assert stranger.status_code == 422
    cleared = call(setup["secret"], "patch", path, {"assigned_to": None})
    assert cleared.status_code == 422


def test_other_fields_are_refused(setup: dict[str, Any], settings: Any) -> None:
    path = f"/deals/{setup['deal'].pk}"
    for body in ({"value_micros": 1}, {"name": "x"}, {"status": "won"}, {"custom": {}}):
        assert agent(setup, "patch", path, body).status_code == 422, body
    settings.CRM_AGENT_EDITABLE_FIELDS = ["tags"]
    assert agent(setup, "patch", path, {"priority": "high"}).status_code == 422
    setup["deal"].refresh_from_db()
    assert (setup["deal"].priority, setup["deal"].value_micros) == ("normal", 0)


def test_moves_inside_the_pipeline_only(setup: dict[str, Any]) -> None:
    path = f"/deals/{setup['deal'].pk}/move"
    foreign = setup["other_pipeline"].stages.first()
    assert agent(setup, "post", path, {"stage_id": str(foreign.pk)}).status_code == 422
    target = setup["pipeline"].stages.get(name="Won it")
    assert agent(setup, "post", path, {"stage_id": str(target.pk)}).status_code == 200
    assert AuditEvent.objects.get(action=services.MOVED).after == {"stage_id": str(target.pk)}


def test_cannot_touch_deals_of_another_pipeline(setup: dict[str, Any]) -> None:
    path = f"/deals/{setup['other_deal'].pk}"
    stage = str(setup["pipeline"].stages.first().pk)
    assert agent(setup, "patch", path, {"priority": "high"}).status_code == 404
    assert agent(setup, "post", f"{path}/move", {"stage_id": stage}).status_code == 404


def test_cannot_delete_or_use_the_rest_of_the_api(setup: dict[str, Any], workspace: Any) -> None:
    deal = setup["deal"].pk
    assert agent(setup, "delete", f"/deals/{deal}").status_code == 405
    header = {"HTTP_X_WORKSPACE_ID": str(workspace.pk)}
    for method, path in (
        ("get", "/crm/opportunities"),
        ("delete", f"/crm/opportunities/{deal}"),
        ("get", "/crm/contacts"),
        ("get", "/crm/agent-tokens"),
    ):
        response = call(setup["secret"], method, path, **header)
        assert response.status_code in (401, 403), path


def test_cross_tenant(setup: dict[str, Any], owner: Any) -> None:
    other = create_workspace(name="Other Co", owner=owner)
    _, foreign = build(other, "Theirs")
    assert agent(setup, "get", f"/deals/{foreign.pk}").status_code == 404
    swapped = setup["secret"].replace(setup["token"].workspace_id.hex, other.pk.hex)
    assert call(swapped, "get", "/crm-agent/pipeline").status_code == 401


@pytest.mark.parametrize("reason", ["revoked", "expired", "creator_demoted", "switched_off"])
def test_dead_tokens_are_refused(
    setup: dict[str, Any], workspace: Any, owner: Any, settings: Any, reason: str
) -> None:
    token = setup["token"]
    if reason == "revoked":
        services.revoke_token(workspace.pk, owner.pk, token.pk)
    elif reason == "expired":
        AgentToken.objects.filter(pk=token.pk).update(expires_at=timezone.now() - timedelta(1))
    elif reason == "creator_demoted":
        Membership.objects.filter(workspace=workspace, user=owner).update(role=Role.EDITOR)
    else:
        settings.CRM_AGENT_ACCESS_ENABLED = False
    assert agent(setup, "get", "/pipeline").status_code == 401


def test_write_cap(setup: dict[str, Any], settings: Any) -> None:
    settings.CRM_AGENT_WRITES_PER_HOUR = 1
    path = f"/deals/{setup['deal'].pk}"
    assert agent(setup, "patch", path, {"priority": "high"}).status_code == 200
    assert agent(setup, "patch", path, {"priority": "low"}).status_code == 429
    assert agent(setup, "get", path).json()["priority"] == "high"


def test_admin_endpoints(workspace: Any, owner: Any, setup: dict[str, Any]) -> None:
    header = {"HTTP_X_WORKSPACE_ID": str(workspace.pk)}
    admin = Client()
    admin.force_login(owner)
    made = admin.post(
        "/api/v1/crm/agent-tokens",
        data=json.dumps({"name": "n8n", "pipeline_id": str(setup["pipeline"].pk)}),
        content_type="application/json",
        **header,
    )
    assert made.status_code == 201
    assert made.json()["secret"].startswith("itbai_")
    listed = admin.get("/api/v1/crm/agent-tokens", **header)
    assert "secret" not in listed.content.decode()
    token_id = made.json()["token"]["id"]
    editor = Client()
    editor.force_login(make_user("editor@example.com", workspace, Role.EDITOR))
    assert editor.get("/api/v1/crm/agent-tokens", **header).status_code == 403
    path = f"/api/v1/crm/agent-tokens/{token_id}"
    assert admin.delete(path, **header).status_code == 204
    other = create_workspace(name="Other Co", owner=owner)
    foreign = admin.delete(
        f"/api/v1/crm/agent-tokens/{setup['token'].pk}", HTTP_X_WORKSPACE_ID=str(other.pk)
    )
    assert foreign.status_code == 404
