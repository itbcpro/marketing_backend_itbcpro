"""An agent may read notes about the deals of its own pipeline, and nothing else."""

from datetime import timedelta
from typing import Any

import pytest
from django.utils import timezone

from audit.actors import Actor
from crm.activity import services as activity
from crm.activity.models import Note
from crm.agent_access import services
from crm.agent_access.tests.test_agent_access import build, call
from workspaces.services import create_workspace

pytestmark = pytest.mark.django_db
SYSTEM = Actor.system("test")


def note(workspace: Any, deal: Any, body: str, actor: Actor = SYSTEM) -> Any:
    return activity.add_note(
        workspace_id=workspace.pk,
        actor=actor,
        contact_id=deal.contact_id,
        opportunity_id=deal.pk,
        body=body,
    )


@pytest.fixture
def setup(workspace: Any, owner: Any) -> dict[str, Any]:
    pipeline, deal = build(workspace, "Sales")
    _, other = build(workspace, "Private")
    _, secret = services.create_token(
        workspace.pk, owner.pk, name="ai", pipeline_id=pipeline.pk, allow_notes_read=True
    )
    return {"deal": deal, "other": other, "secret": secret, "pipeline": pipeline}


def read(setup: dict[str, Any], path: str) -> Any:
    return call(setup["secret"], "get", f"/crm-agent{path}")


def test_reads_notes_of_a_deal_in_order_with_the_author(workspace, owner, setup):
    note(workspace, setup["deal"], "first")
    note(workspace, setup["deal"], "second", Actor.human(owner.pk))
    rows = read(setup, f"/deals/{setup['deal'].pk}/notes").json()
    assert [r["body"] for r in rows] == ["first", "second"]
    assert [r["author_name"] for r in rows] == ["System", owner.full_name]
    assert set(rows[0]) == {"id", "deal_id", "created_at", "author_name", "body"}


def test_since_and_the_pipeline_wide_list(workspace, setup):
    old = note(workspace, setup["deal"], "old")
    Note.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=3))
    note(workspace, setup["deal"], "new")
    since = (timezone.now() - timedelta(days=1)).isoformat().replace("+00:00", "Z")
    rows = read(setup, f"/notes?since={since}").json()
    assert [r["body"] for r in rows] == ["new"]
    assert len(read(setup, "/notes?limit=1").json()) == 1


def test_notes_on_the_contact_come_with_the_deal(workspace, owner, setup):
    activity.add_note(
        workspace_id=workspace.pk,
        actor=Actor.human(owner.pk),
        contact_id=setup["deal"].contact_id,
        body="written on the contact page",
    )
    deal_id = str(setup["deal"].pk)
    for path in (f"/deals/{deal_id}/notes", "/notes"):
        rows = read(setup, path).json()
        assert [(r["body"], r["deal_id"], r["author_name"]) for r in rows] == [
            ("written on the contact page", deal_id, owner.full_name)
        ]


def test_other_pipelines_stay_out(workspace, setup):
    note(workspace, setup["other"], "private")
    activity.add_note(
        workspace_id=workspace.pk,
        actor=SYSTEM,
        contact_id=setup["other"].contact_id,
        body="their contact",
    )
    assert read(setup, "/notes").json() == []
    assert read(setup, f"/deals/{setup['other'].pk}/notes").status_code == 404


def test_needs_the_permission(workspace, owner, setup):
    _, plain = services.create_token(
        workspace.pk, owner.pk, name="plain", pipeline_id=setup["pipeline"].pk
    )
    setup["secret"] = plain
    note(workspace, setup["deal"], "x")
    assert read(setup, "/notes").status_code == 403
    assert read(setup, f"/deals/{setup['deal'].pk}/notes").status_code == 403


def test_cross_tenant(owner, setup):
    other = create_workspace(name="Other Co", owner=owner)
    _, foreign = build(other, "Theirs")
    note(other, foreign, "theirs")
    assert read(setup, "/notes").json() == []
    assert read(setup, f"/deals/{foreign.pk}/notes").status_code == 404
