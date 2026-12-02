"""The team report: sign-ins, what each person did, and the deals they hold."""

from datetime import timedelta

import pytest
from django.test import Client
from django.utils import timezone

from audit.actors import Actor
from audit.outbox import dispatch_batch
from audit.services import record_event
from conftest import make_user
from crm.activity import services as activity
from crm.contacts import services as contacts
from crm.pipelines import services as pipelines
from crm.pipelines.models import Opportunity
from crm.reports import team
from workspaces.models import Role
from workspaces.services import create_workspace

pytestmark = pytest.mark.django_db
SYSTEM = Actor.system("import")


@pytest.fixture
def rep(workspace):
    user = make_user("rep@example.com", workspace, Role.EDITOR)
    user.full_name = "Rita Rep"
    user.save()
    return user


@pytest.fixture
def sales(workspace):
    return pipelines.create_pipeline(workspace.pk, name="Sales", stages=[("New", 10), ("Won", 100)])


def window():
    now = timezone.now()
    return now - timedelta(days=1), now + timedelta(days=1)


def deal(workspace, sales, actor, owner, name="Deal"):
    person = contacts.create_contact(
        workspace_id=workspace.pk, actor=actor, data={"first_name": name, "email": f"{name}@x.test"}
    )
    return pipelines.create_opportunity(
        workspace.pk,
        actor,
        contact_id=person.pk,
        pipeline_id=sales.pk,
        name=name,
        value_micros=5_000_000,
        assigned_to=owner.pk,
    )


def row(report, user):
    return next(p for p in report["people"] if p.user_id == str(user.pk))


def test_counts_sign_ins_actions_and_held_deals_per_person(workspace, owner, rep, sales):
    me = Actor.human(rep.pk)
    record_event(action="auth.login", actor=me, target_type="user", target_id=rep.pk)
    record_event(action="auth.login", actor=me, target_type="user", target_id=rep.pk)
    first = deal(workspace, sales, me, rep, "Acme")
    deal(workspace, sales, me, rep, "Globex")
    deal(workspace, sales, SYSTEM, rep, "Imported")  # an import is nobody's work
    activity.add_note(workspace_id=workspace.pk, actor=me, contact_id=first.contact_id, body="Call")
    pipelines.move_opportunity(workspace.pk, me, first, sales.stages.order_by("position")[1].pk)
    dispatch_batch()
    since, until = window()
    report = team.team(workspace.pk, since, until)
    rita = row(report, rep)
    assert (rita.sign_ins, rita.deals_created, rita.contacts_created) == (2, 2, 2)
    assert (rita.notes, rita.stage_moves, rita.follow_ups) == (1, 1, 2)
    assert (rita.open_deals, rita.open_value_micros) == (3, 15_000_000)
    assert [p["name"] for p in rita.pipelines] == ["Sales"]
    assert rita.last_action and rita.last_action_at is not None
    assert rita.last_sign_in_at is not None and rita.name == "Rita Rep"
    boss = row(report, owner)
    assert (boss.sign_ins, boss.deals_created, boss.open_deals) == (0, 0, 0)
    assert report["totals"]["signed_in"] == 1 and report["totals"]["deals_created"] == 2


def test_a_persons_deals_show_age_stage_and_the_latest_event(workspace, rep, sales):
    me = Actor.human(rep.pk)
    first = deal(workspace, sales, me, rep, "Acme")
    activity.add_note(workspace_id=workspace.pk, actor=me, contact_id=first.contact_id, body="Hi")
    dispatch_batch()
    old = timezone.now() - timedelta(days=40)
    Opportunity.objects.filter(pk=first.pk).update(created_at=old, last_stage_change_at=old)
    (only,) = team.deals(workspace.pk, rep.pk)
    assert (only.name, only.pipeline, only.stage) == ("Acme", "Sales", "New")
    assert only.days_open == 40 and only.days_in_stage == 40 and only.stale is True
    assert only.last_event == "note.added" and only.last_event_by == "Rita Rep"
    assert team.deals(workspace.pk, rep.pk, status="won") == []


def test_api_needs_the_reports_permission_and_stays_in_its_workspace(workspace, owner, rep, sales):
    deal(workspace, sales, Actor.human(rep.pk), rep, "Acme")
    dispatch_batch()
    client = Client()
    client.force_login(owner)
    mine = {"HTTP_X_WORKSPACE_ID": str(workspace.pk)}
    body = client.get("/api/v1/crm/reports/team", **mine).json()
    assert body["totals"]["deals_created"] == 1
    assert {p["email"] for p in body["people"]} == {owner.email, rep.email}
    listed = client.get(f"/api/v1/crm/reports/team/{rep.pk}/deals", **mine).json()
    assert [d["name"] for d in listed] == ["Acme"]
    assert (
        client.get(f"/api/v1/crm/reports/team/{rep.pk}/deals?status=bogus", **mine).status_code
        == 422
    )
    viewer = Client()
    viewer.force_login(make_user("v@example.com", workspace, Role.VIEWER))
    assert viewer.get("/api/v1/crm/reports/team", **mine).status_code == 403
    other = create_workspace(name="Other Co", owner=owner)
    theirs = client.get("/api/v1/crm/reports/team", HTTP_X_WORKSPACE_ID=str(other.pk)).json()
    assert theirs["totals"]["deals_created"] == 0
    assert (
        client.get(
            f"/api/v1/crm/reports/team/{rep.pk}/deals", HTTP_X_WORKSPACE_ID=str(other.pk)
        ).json()
        == []
    )
