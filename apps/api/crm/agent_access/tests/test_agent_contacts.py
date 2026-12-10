"""An agent may correct the contact of its own pipeline's deals, and never erase anything."""

from typing import Any

import pytest

from audit.actors import Actor
from audit.models import AuditEvent
from crm.activity.models import Note
from crm.agent_access import contact_edits, services
from crm.agent_access.tests.test_agent_access import build, call
from crm.contacts import services as contacts
from crm.fields import services as custom
from workspaces.services import create_workspace

pytestmark = pytest.mark.django_db
SYSTEM = Actor.system("test")


@pytest.fixture
def setup(workspace: Any, owner: Any) -> dict[str, Any]:
    custom.create_definition(
        workspace_id=workspace.pk,
        actor=SYSTEM,
        object_type="contact",
        key="source_url",
        label="Source URL",
        field_type="text",
    )
    pipeline, deal = build(workspace, "Sales")
    _, other_deal = build(workspace, "Private")
    _, secret = services.create_token(
        workspace.pk, owner.pk, name="ai", pipeline_id=pipeline.pk, allow_contact_edit=True
    )
    return {"deal": deal, "other": other_deal, "secret": secret, "pipeline": pipeline}


def contact_call(setup: dict[str, Any], method: str, body: Any = None, deal: str = "deal") -> Any:
    path = f"/crm-agent/deals/{setup[deal].pk}/contact"
    return call(setup["secret"], method, path, body)


def person(workspace: Any, setup: dict[str, Any]) -> Any:
    return contacts.get_contact(workspace.pk, setup["deal"].contact_id)


def test_changes_are_applied_and_the_old_value_is_kept(workspace, setup):
    body = {"email": "New@x.test", "city": "Toronto", "first_name": "Ada"}
    response = contact_call(setup, "patch", body)
    assert response.status_code == 200, response.content
    assert response.json()["email"] == "new@x.test"
    assert person(workspace, setup).city == "Toronto"
    note = Note.objects.get(opportunity_id=setup["deal"].pk)
    assert "email: sales@x.test -> new@x.test" in note.body
    assert "first_name" not in note.body
    logged = AuditEvent.objects.get(action=contact_edits.UPDATED)
    assert logged.after == {"changed": ["city", "email"]}


@pytest.mark.parametrize(
    "body",
    [{"email": ""}, {"city": None}, {"owner": "x"}, {"assigned_to": None}, {"tags": ["a"]}],
)
def test_nothing_can_be_cleared_or_widened(workspace, setup, body):
    assert contact_call(setup, "patch", body).status_code == 422
    assert person(workspace, setup).email == "sales@x.test"


def test_cannot_take_another_contacts_address(workspace, setup):
    assert contact_call(setup, "patch", {"email": "private@x.test"}).status_code == 409
    assert person(workspace, setup).email == "sales@x.test"
    assert not Note.objects.exists()


def test_published_page_is_added_once_only(setup):
    first = {"custom": {"source_url": "https://a.test/contact"}}
    assert contact_call(setup, "patch", first).status_code == 200
    second = {"custom": {"source_url": "https://b.test"}}
    assert contact_call(setup, "patch", second).status_code == 422
    assert contact_call(setup, "get").json()["custom"] == first["custom"]


def test_needs_the_permission_and_stays_in_its_pipeline(workspace, owner, setup):
    assert contact_call(setup, "get", deal="other").status_code == 404
    assert contact_call(setup, "patch", {"city": "x"}, deal="other").status_code == 404
    _, plain = services.create_token(
        workspace.pk, owner.pk, name="plain", pipeline_id=setup["pipeline"].pk
    )
    setup["secret"] = plain
    assert contact_call(setup, "get").status_code == 403
    assert contact_call(setup, "patch", {"city": "x"}).status_code == 403


def test_cross_tenant(owner, setup):
    other = create_workspace(name="Other Co", owner=owner)
    _, setup["foreign"] = build(other, "Theirs")
    assert contact_call(setup, "get", deal="foreign").status_code == 404
    assert contact_call(setup, "patch", {"city": "x"}, deal="foreign").status_code == 404
