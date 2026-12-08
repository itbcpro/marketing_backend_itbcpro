"""A new deal in a chosen pipeline writes to the customer: CC, sender, signature, merge fields."""

import json
import uuid
from datetime import timedelta

import pytest
from django.test import Client
from django.utils import timezone

from audit.actors import Actor
from audit.outbox import dispatch_batch
from conftest import make_user
from core.errors import ValidationFailedError
from crm.channels import mime
from crm.channels.fake import FakeAdapter
from crm.contacts import services as contacts
from crm.inbox import services as inbox
from crm.inbox.models import Message
from crm.pipelines import services as pipelines
from crm.sending import gateway, registry, suppression
from crm.sending.models import SuppressionReason
from crm.sending.ports import OutboundRequest
from crm.templates import services as templates
from crm.workflows import definitions, engine
from crm.workflows.models import Enrollment
from workspaces.models import Role
from workspaces.services import create_workspace

pytestmark = pytest.mark.django_db
SYSTEM = Actor.system("test")


@pytest.fixture
def person(workspace):
    return contacts.create_contact(
        workspace_id=workspace.pk,
        actor=SYSTEM,
        data={"first_name": "Ada", "email": "ada@example.com"},
    )


@pytest.fixture
def fake_email():
    adapter = FakeAdapter("email")
    registry.register("email", lambda: adapter)
    return adapter


@pytest.fixture
def pipeline(workspace):
    return pipelines.create_pipeline(workspace.pk, name="MSP Leads", stages=[("New", 10)])


def sign_off(workspace, name="Sales", body="Regards,\nThe team", **extra):
    return templates.save_signature(
        workspace_id=workspace.pk, actor=SYSTEM, name=name, body=body, **extra
    )


def flow(workspace, pipeline_id, **config):
    config = {
        "channel": "email",
        "subject": "About {{opportunity.name}}",
        "body": "Hi {{contact.first_name}}, you are in {{opportunity.pipeline}}.",
        **config,
    }
    return {
        "trigger": {"type": "opportunity_created", "config": {"pipeline_id": str(pipeline_id)}},
        "start": "mail",
        "steps": [{"id": "mail", "type": "send_message", "config": config}],
    }


def publish(workspace, body):
    workflow = definitions.create_workflow(workspace.pk, name=f"Flow {uuid.uuid4()}")
    definitions.save_draft(workspace.pk, workflow.pk, body)
    return definitions.publish(workspace.pk, workflow.pk)


def new_deal(workspace, person, pipeline, **extra):
    deal = pipelines.create_opportunity(
        workspace.pk,
        Actor.system("lead-intake"),
        contact_id=person.pk,
        pipeline_id=pipeline.pk,
        name="Network audit",
        **extra,
    )
    dispatch_batch()
    return deal


def run_all():
    for row in Enrollment.objects.all():
        engine.run(row.workspace_id, row.pk)


def test_a_new_deal_sends_the_email_with_copies_and_signature(
    workspace, person, pipeline, fake_email, django_capture_on_commit_callbacks
):
    signature = sign_off(workspace, body="Regards, {{contact.first_name}}'s team")
    publish(
        workspace,
        flow(
            workspace,
            pipeline.pk,
            cc=["Boss@Example.com", "boss@example.com", "ada@example.com"],
            signature_id=str(signature.pk),
        ),
    )
    with django_capture_on_commit_callbacks(execute=True):
        new_deal(workspace, person, pipeline)
        run_all()
    message = Message.objects.get()
    assert message.subject == "About Network audit"
    assert message.body == "Hi Ada, you are in MSP Leads.\n\nRegards, Ada's team"
    assert message.cc == ["boss@example.com"]  # once, and never the contact again
    for sent in fake_email.sent:
        assert sent.cc == ["boss@example.com"] and sent.unsubscribe_url == ""


def test_other_pipelines_and_imported_deals_send_nothing(workspace, person, pipeline):
    other = pipelines.create_pipeline(workspace.pk, name="Other", stages=[("New", 10)])
    publish(workspace, flow(workspace, pipeline.pk))
    new_deal(workspace, person, other)
    new_deal(workspace, person, pipeline, imported=True)
    assert not Enrollment.objects.exists()


@pytest.mark.parametrize(
    ("config", "field"),
    [
        ({"cc": ["not-an-address"]}, "cc"),
        ({"cc": [f"p{i}@example.com" for i in range(20)]}, "cc"),
        ({"cc": ["a@example.com"], "purpose": "marketing"}, "cc"),
        ({"channel": "sms", "cc": ["a@example.com"]}, "cc"),
        ({"signature_id": str(uuid.uuid4())}, "signature_id"),
        ({"channel_account_id": str(uuid.uuid4())}, "channel_account_id"),
        ({"body": "{{opportunity.nope}}"}, "body"),
    ],
)
def test_settings_that_cannot_work_are_refused(workspace, pipeline, config, field):
    with pytest.raises(ValidationFailedError) as caught:
        publish(workspace, flow(workspace, pipeline.pk, **config))
    assert f"steps.mail.config.{field}" in caught.value.params["errors"]


def test_another_workspaces_records_cannot_be_named(workspace, owner, pipeline):
    other = create_workspace(name="Other Co", owner=owner)
    theirs = sign_off(other)
    sender = inbox.add_account(other.pk, channel="email", provider="smtp", external_id="x@o.test")
    with pytest.raises(ValidationFailedError) as caught:
        publish(
            other,
            flow(other, pipeline.pk),  # the pipeline belongs to the first workspace
        )
    assert "trigger.config.pipeline_id" in caught.value.params["errors"]
    with pytest.raises(ValidationFailedError) as caught:
        publish(
            workspace,
            flow(
                workspace,
                pipeline.pk,
                signature_id=str(theirs.pk),
                channel_account_id=str(sender.pk),
            ),
        )
    assert set(caught.value.params["errors"]) == {
        "steps.mail.config.signature_id",
        "steps.mail.config.channel_account_id",
    }


def test_the_gateway_never_records_a_foreign_sender(workspace, owner, person):
    other = create_workspace(name="Other Co", owner=owner)
    theirs = inbox.add_account(other.pk, channel="email", provider="smtp", external_id="x@o.test")
    outcome = gateway.send(
        workspace_id=workspace.pk,
        actor=SYSTEM,
        contact_id=person.pk,
        channel="email",
        body="Hi",
        channel_account_id=theirs.pk,
    )
    assert outcome.blocked and outcome.message.channel_account_id is None


def test_a_suppressed_copy_address_is_left_out(workspace, person, fake_email):
    suppression.suppress(
        workspace_id=workspace.pk,
        actor=SYSTEM,
        channel="email",
        address="no@example.com",
        reason=SuppressionReason.HARD_BOUNCE,
    )
    outcome = gateway.send(
        workspace_id=workspace.pk,
        actor=SYSTEM,
        contact_id=person.pk,
        channel="email",
        body="Hi",
        cc=["no@example.com", "yes@example.com"],
    )
    assert outcome.message.cc == ["yes@example.com"]
    outcome.message.provider_message_id = "<m1@x>"
    outcome.message.save()
    assert inbox.is_copy_recipient(workspace.pk, "<m1@x>", "yes@example.com")
    assert not inbox.is_copy_recipient(workspace.pk, "<m1@x>", "ada@example.com")


def test_the_mail_carries_the_copy_header():
    request = OutboundRequest(
        workspace_id=uuid.uuid4(),
        message_id=uuid.uuid4(),
        channel="email",
        to="a@example.com",
        body="Hi",
        cc=["b@example.com"],
    )
    mail, _ = mime.build(request, from_email="s@example.com", domain="example.com")
    assert mail.message()["Cc"] == "b@example.com"
    assert mail.recipients() == ["a@example.com", "b@example.com"]


# ---- API --------------------------------------------------------------------------------------


def api(client: Client, method, path, ws, body=None):
    return getattr(client, method)(
        f"/api/v1/crm{path}",
        data=json.dumps(body) if body is not None else None,
        content_type="application/json",
        headers={"X-Workspace-ID": str(ws.pk)},
    )


def logged(user):
    client = Client()
    client.force_login(user)
    return client


def test_signature_api_and_tenants(workspace, owner):
    admin = logged(owner)
    first = api(
        admin,
        "post",
        "/email/signatures",
        workspace,
        {"name": "A", "body": "Best", "is_default": True},
    )
    assert first.status_code == 201, first.content
    second = api(
        admin,
        "post",
        "/email/signatures",
        workspace,
        {"name": "B", "body": "Cheers", "is_default": True},
    ).json()
    listed = api(admin, "get", "/email/signatures", workspace).json()
    assert [(s["name"], s["is_default"]) for s in listed] == [("A", False), ("B", True)]
    bad = api(
        admin, "post", "/email/signatures", workspace, {"name": "C", "body": "{{contact.nope}}"}
    )
    assert bad.status_code == 422
    viewer = logged(make_user("v@example.com", workspace, Role.VIEWER))
    assert api(viewer, "get", "/email/signatures", workspace).status_code == 200
    assert api(viewer, "delete", f"/email/signatures/{second['id']}", workspace).status_code == 403
    other = create_workspace(name="Other Co", owner=owner)
    assert api(admin, "get", "/email/signatures", other).json() == []
    path = f"/email/signatures/{second['id']}"
    assert api(admin, "put", path, other, {"name": "B", "body": "x"}).status_code == 404
    assert api(admin, "delete", path, other).status_code == 404
    assert api(admin, "delete", path, workspace).status_code == 204


def test_senders_and_compose_stay_inside_the_workspace(workspace, owner, person, fake_email):
    admin = logged(owner)
    other = create_workspace(name="Other Co", owner=owner)
    theirs = inbox.add_account(other.pk, channel="email", provider="smtp", external_id="x@o.test")
    listed = api(admin, "get", "/email/senders", workspace).json()
    assert [row["kind"] for row in listed] == ["default"]
    assert len(api(admin, "get", "/email/senders", other).json()) == 2

    path = f"/inbox/contacts/{person.pk}/send"
    message = {"channel": "email", "subject": "Hi", "body": "Hello"}
    for extra in (
        {"channel_account_id": str(theirs.pk)},
        {"signature_id": str(sign_off(other).pk)},
    ):
        assert api(admin, "post", path, workspace, {**message, **extra}).status_code == 404
    sent = api(
        admin,
        "post",
        path,
        workspace,
        {**message, "cc": ["c@example.com"], "signature_id": str(sign_off(workspace).pk)},
    )
    assert sent.status_code == 201, sent.content
    stored = Message.objects.get(pk=sent.json()["message_id"])
    assert stored.cc == ["c@example.com"] and stored.body.endswith("Regards,\nThe team")


def test_campaigns_take_only_their_own_signature(workspace, owner):
    admin = logged(owner)
    other = create_workspace(name="Other Co", owner=owner)
    draft = {
        "name": "News",
        "channel": "email",
        "subject": "S",
        "body": "B {{system.unsubscribe_url}}",
    }
    foreign = {**draft, "signature_id": str(sign_off(other).pk)}
    assert api(admin, "post", "/campaigns", workspace, foreign).status_code == 404
    mine = str(sign_off(workspace).pk)
    made = api(admin, "post", "/campaigns", workspace, {**draft, "signature_id": mine})
    assert made.status_code == 201, made.content
    assert made.json()["signature_id"] == mine


def test_a_designed_message_is_cleaned_filled_and_sent(workspace, person, pipeline, fake_email):
    design = (
        "<div>Hi <b>{{contact.first_name}}</b><script>alert(1)</script></div>"
        '<a href="https://book.example.test" style="padding: 8px">Book Appointment</a>'
    )
    publish(workspace, flow(workspace, pipeline.pk, subject="Hello", body="", html=design))
    new_deal(workspace, person, pipeline)
    run_all()
    message = Message.objects.for_workspace(workspace.pk).get()
    page = message.options["body_html"]
    assert "script" not in page and "alert" not in page
    assert f"<b>{person.first_name}</b>" in page
    assert 'href="https://book.example.test"' in page
    assert "Book Appointment (https://book.example.test)" in message.body
    assert "<" not in message.body
    assert message.html == page  # what the conversation shows


def test_a_link_taken_from_a_field_must_still_be_safe(workspace, person):
    contacts.update_contact(
        workspace_id=workspace.pk,
        actor=Actor.system("test"),
        contact_id=person.pk,
        data={"first_name": "javascript:alert(1)"},
    )
    rendered = templates.render_text(
        workspace.pk,
        person.pk,
        subject="",
        body="",
        html='<a href="{{contact.first_name}}">Book</a>',
    )
    assert "javascript" not in rendered.options["body_html"]


def test_a_designed_message_is_email_only_and_checks_fields(workspace, pipeline):
    for config in (
        {"channel": "sms", "html": "<b>x</b>"},
        {"html": "<b>{{contact.nope}}</b>"},
    ):
        with pytest.raises(ValidationFailedError):
            publish(workspace, flow(workspace, pipeline.pk, **config))


def test_the_shown_form_of_an_email_keeps_the_signature_design():
    plain = Message(body="Hi", options={})
    assert plain.html == ""
    signed = Message(
        body="Hi <you>\nthere\n\nAngela",
        options={"signature_html": "<b>Angela</b>", "signature_text": "Angela"},
    )
    assert signed.html == "Hi &lt;you&gt;<br>there<br><br><b>Angela</b>"


def test_history_names_the_person(workspace, owner, person, pipeline):
    workflow = publish(workspace, flow(workspace, pipeline.pk))
    new_deal(workspace, person, pipeline)
    path = f"/workflows/{workflow.pk}/enrollments"
    response = api(logged(owner), "get", path, workspace)
    assert [row["contact_name"] for row in response.json()] == [str(person)]


def history(workflow):
    rows = Enrollment.objects.filter(workflow=workflow).order_by("created_at", "id")
    return [row.exit_reason for row in rows]


def age(workflow, hours):
    Enrollment.objects.filter(workflow=workflow).update(
        created_at=timezone.now() - timedelta(hours=hours)
    )


def test_each_new_lead_counts_but_not_twice_within_the_gap(workspace, person, pipeline, fake_email):
    workflow = publish(workspace, flow(workspace, pipeline.pk))
    new_deal(workspace, person, pipeline)
    run_all()
    new_deal(workspace, person, pipeline)  # a second job a moment later
    run_all()
    assert Message.objects.for_workspace(workspace.pk).count() == 1
    assert history(workflow) == ["", "recent_lead"]

    age(workflow, 25)
    new_deal(workspace, person, pipeline)
    run_all()
    assert Message.objects.for_workspace(workspace.pk).count() == 2


def test_the_gap_is_a_setting_of_the_automation(workspace, owner, person, pipeline, fake_email):
    workflow = publish(workspace, flow(workspace, pipeline.pk))
    path = f"/workflows/{workflow.pk}"
    client = logged(owner)
    assert api(client, "patch", path, workspace, {"repeat_gap_hours": -1}).status_code == 422
    changed = api(client, "patch", path, workspace, {"repeat_gap_hours": 0})
    assert changed.json()["repeat_gap_hours"] == 0
    for _ in range(2):
        new_deal(workspace, person, pipeline)
        run_all()
    assert Message.objects.for_workspace(workspace.pk).count() == 2
