from importlib import import_module

import pytest
from django.apps import apps

from audit.actors import Actor
from conftest import make_user
from crm.consent import services as consent
from crm.contacts import services as contacts
from crm.sending import gateway, suppression
from crm.sending.models import Suppression
from workspaces.services import create_workspace

pytestmark = pytest.mark.django_db
SYSTEM = Actor.system("test")
EMAIL = "ada@example.com"


@pytest.fixture
def owner():
    return make_user("owner@example.com")


@pytest.fixture
def workspace(owner):
    return create_workspace(name="Acme", owner=owner)


def new_contact(workspace):
    return contacts.create_contact(workspace_id=workspace.pk, actor=SYSTEM, data={"email": EMAIL})


def opt_out(workspace, contact):
    consent.record(
        workspace_id=workspace.pk,
        actor=SYSTEM,
        contact_id=contact.pk,
        channel="email",
        purpose="marketing",
        status="opted_out",
        source="link",
    )


def reason(workspace, contact, actor, purpose="transactional"):
    return gateway.send(
        workspace_id=workspace.pk,
        actor=actor,
        contact_id=contact.pk,
        channel="email",
        subject="Hi",
        body="Hello",
        purpose=purpose,
        approved=True,
        own_mailbox=False,
    ).reason


def test_automation_and_ai_cannot_reach_an_unsubscribed_person(workspace, owner):
    contact = new_contact(workspace)
    opt_out(workspace, contact)
    assert reason(workspace, contact, SYSTEM) == "unsubscribed"
    assert reason(workspace, contact, Actor.agent("bot")) == "unsubscribed"
    assert reason(workspace, contact, SYSTEM, "marketing") == "opted_out"
    assert reason(workspace, contact, Actor.human(owner.pk)) == ""


def test_the_block_follows_the_address_to_a_new_contact_record(workspace, owner):
    first = new_contact(workspace)
    opt_out(workspace, first)
    contacts.delete_contact(workspace_id=workspace.pk, actor=SYSTEM, contact_id=first.pk)
    again = new_contact(workspace)
    assert reason(workspace, again, SYSTEM) == "unsubscribed"
    assert reason(workspace, again, Actor.human(owner.pk), "marketing") != ""


def test_do_not_disturb_lists_the_address_once(workspace):
    contact = new_contact(workspace)
    consent.do_not_disturb(workspace_id=workspace.pk, actor=SYSTEM, contact_id=contact.pk)
    row = Suppression.objects.for_workspace(workspace.pk).get()
    assert (row.channel, row.address, row.reason) == ("email", EMAIL, "unsubscribed")


def test_another_workspace_is_not_affected(workspace, owner):
    opt_out(workspace, new_contact(workspace))
    other = create_workspace(name="Other", owner=owner)
    assert suppression.reason_for(other.pk, "email", EMAIL) == ""
    assert reason(other, new_contact(other), SYSTEM) != "unsubscribed"


def test_the_migration_lists_people_who_opted_out_before(workspace):
    opt_out(workspace, new_contact(workspace))
    Suppression.objects.for_workspace(workspace.pk).delete()
    migration = import_module("crm.sending.migrations.0004_list_past_opt_outs")
    migration.forwards(apps, None)
    assert suppression.reason_for(workspace.pk, "email", EMAIL) == "unsubscribed"
    migration.backwards(apps, None)
    assert suppression.reason_for(workspace.pk, "email", EMAIL) == ""
