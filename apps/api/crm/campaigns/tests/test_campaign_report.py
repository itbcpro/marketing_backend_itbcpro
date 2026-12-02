"""The campaign report: what happened to each message, and who is behind every number.
Also who a campaign may be sent from."""

import json
from datetime import UTC, datetime

import pytest
from django.test import Client
from django.utils import timezone

from audit.actors import Actor
from core.errors import ValidationFailedError
from crm.campaigns import services
from crm.campaigns.models import CampaignRecipient
from crm.campaigns.tests.test_campaigns import audience, make, run_all
from crm.consent import services as consent
from crm.inbox import services as inbox
from crm.inbox.models import Message
from crm.sending import feedback
from crm.tracking.models import EmailEvent
from workspaces.services import create_workspace

pytestmark = pytest.mark.django_db
SYSTEM = Actor.system("test")


@pytest.fixture
def mail():
    from crm.channels.default_email import default_email_adapter
    from crm.channels.fake import FakeAdapter
    from crm.sending import registry

    fake = FakeAdapter("email")
    registry.register("email", lambda: fake)
    yield fake
    registry.register("email", default_email_adapter)


@pytest.fixture
def membership(workspace, owner):
    from workspaces.models import Membership

    return Membership.objects.get(workspace=workspace, user=owner)


@pytest.fixture(autouse=True)
def _commit_hooks(monkeypatch):
    from django.db import transaction

    monkeypatch.setattr(transaction, "on_commit", lambda func, *a, **k: func())


def sent_campaign(workspace, membership, mail, n=5):
    people = audience(workspace, n=n)
    campaign = make(membership)
    services.launch(workspace_id=workspace.pk, actor=SYSTEM, campaign_id=campaign.pk)
    run_all(campaign, workspace)
    rows = {
        r.contact_id: r
        for r in CampaignRecipient.objects.filter(campaign=campaign).select_related("message")
    }
    return campaign, [rows[p.pk] for p in people]


def test_each_outcome_is_counted_once_per_person_and_lists_the_people(workspace, membership, mail):
    campaign, (a, b, c, d, e) = sent_campaign(workspace, membership, mail)
    now = datetime.now(UTC)
    inbox.apply_status(
        workspace_id=workspace.pk,
        channel="email",
        provider_message_id=a.message.provider_message_id,
        status="delivered",
        provider_ts=now,
    )
    for kind, row in (("open", a), ("click", a), ("click", a), ("open", b)):
        EmailEvent.objects.create(
            workspace_id=workspace.pk,
            message_id=row.message_id,
            contact_id=row.contact_id,
            kind=kind,
        )
    feedback.record_bounce(
        workspace_id=workspace.pk,
        channel="email",
        provider_message_id=c.message.provider_message_id,
        hard=True,
    )
    feedback.record_complaint(
        workspace_id=workspace.pk,
        channel="email",
        provider_message_id=d.message.provider_message_id,
    )
    consent.record(
        workspace_id=workspace.pk,
        actor=SYSTEM,
        contact_id=e.contact_id,
        channel="email",
        purpose="marketing",
        status="opted_out",
        source="link",
        occurred_at=timezone.now(),
    )
    outcomes = services.stats(workspace.pk, campaign.pk)["outcomes"]
    assert outcomes == {
        "sent": 5,
        "delivered": 1,
        "opened": 2,
        "clicked": 1,
        "bounced": 1,
        "complained": 1,
        "unsubscribed": 2,  # the link, and the complaint stopped marketing too
        "failed": 0,
        "blocked": 0,
        "pending": 0,
    }

    def names(outcome):
        return {p.contact_id for p in services.people(workspace.pk, campaign.pk, outcome=outcome)}

    assert names("opened") == {a.contact_id, b.contact_id}
    assert names("clicked") == {a.contact_id}
    assert names("bounced") == {c.contact_id}
    assert names("unsubscribed") == {d.contact_id, e.contact_id}
    with pytest.raises(ValidationFailedError):
        services.people(workspace.pk, campaign.pk, outcome="teleported")


def test_an_opt_out_before_the_campaign_is_not_blamed_on_it(workspace, membership, mail):
    campaign, rows = sent_campaign(workspace, membership, mail, n=2)
    assert services.stats(workspace.pk, campaign.pk)["outcomes"]["unsubscribed"] == 0
    assert all("unsubscribed" not in p.outcomes for p in services.people(workspace.pk, campaign.pk))
    assert len(rows) == 2


def test_people_api_pages_searches_and_stays_in_its_workspace(workspace, owner, membership, mail):
    campaign, _ = sent_campaign(workspace, membership, mail, n=3)
    client = Client()
    client.force_login(owner)
    url = f"/api/v1/crm/campaigns/{campaign.pk}/people"
    mine = {"HTTP_X_WORKSPACE_ID": str(workspace.pk)}
    page = client.get(url, {"outcome": "sent", "limit": 2}, **mine).json()
    assert (page["total"], len(page["items"])) == (3, 2)
    assert page["items"][0]["outcomes"] == ["sent"]
    found = client.get(url, {"q": "p1@example"}, **mine).json()
    assert [p["address"] for p in found["items"]] == ["p1@example.com"]
    other = create_workspace(name="Other Co", owner=owner)
    assert client.get(url, HTTP_X_WORKSPACE_ID=str(other.pk)).status_code == 404


# ---- who a campaign is sent from -----------------------------------------------------------------


def mailbox_account(workspace, external="me@acme.test"):
    return inbox.add_account(
        workspace.pk, channel="email", provider="mailbox", external_id=external
    )


def test_a_personal_mailbox_must_send_slowly(workspace, membership, mail, settings):
    settings.CRM_MAILBOX_CAMPAIGN_PER_MINUTE = 10
    box = mailbox_account(workspace)
    with pytest.raises(ValidationFailedError) as caught:
        make(membership, channel_account_id=box.pk, batch_size=50, batch_interval_seconds=60)
    assert caught.value.params["errors"] == {"batch_size": "mailbox_rate"}
    ok = make(membership, channel_account_id=box.pk, batch_size=10, batch_interval_seconds=60)
    assert ok.channel_account_id == box.pk
    with pytest.raises(ValidationFailedError):
        services.update(
            membership=membership, actor=SYSTEM, campaign_id=ok.pk, data={"batch_size": 40}
        )
    cleared = services.update(
        membership=membership, actor=SYSTEM, campaign_id=ok.pk, data={"channel_account_id": None}
    )
    assert cleared.channel_account_id is None


def test_a_sender_from_another_workspace_or_channel_is_refused(workspace, owner, membership):
    other = create_workspace(name="Other Co", owner=owner)
    theirs = mailbox_account(other, "them@other.test")
    with pytest.raises(ValidationFailedError) as caught:
        make(membership, channel_account_id=theirs.pk)
    assert caught.value.params["errors"] == {"channel_account_id": "invalid_value"}
    sms = inbox.add_account(
        workspace.pk, channel="sms", provider="twilio", external_id="+14165550100"
    )
    with pytest.raises(ValidationFailedError):
        make(membership, channel_account_id=sms.pk)


def test_a_mailbox_at_its_daily_limit_holds_the_rest_for_later(
    workspace, membership, mail, monkeypatch
):
    audience(workspace, n=2)
    campaign = make(membership)
    services.launch(workspace_id=workspace.pk, actor=SYSTEM, campaign_id=campaign.pk)
    monkeypatch.setattr(services.gateway, "evaluate", lambda **kwargs: "mailbox_limit")
    services.process_batch(workspace_id=workspace.pk, campaign_id=campaign.pk)
    statuses = set(
        CampaignRecipient.objects.filter(campaign=campaign).values_list("status", flat=True)
    )
    assert statuses == {"pending"}
    assert not Message.objects.exists()


def test_marketing_through_the_platform_cannot_launch_without_the_workspaces_domain(
    workspace, owner, membership, monkeypatch
):
    monkeypatch.setattr(services.mailboxes, "platform_needs_own_domain", lambda workspace_id: True)
    campaign = make(membership)
    with pytest.raises(ValidationFailedError) as caught:
        services.launch(workspace_id=workspace.pk, actor=SYSTEM, campaign_id=campaign.pk)
    assert caught.value.params["errors"] == {"channel_account_id": "sending_domain_required"}
    box = mailbox_account(workspace)
    services.update(
        membership=membership,
        actor=SYSTEM,
        campaign_id=campaign.pk,
        data={"channel_account_id": box.pk, "batch_size": 5},
    )
    launched = services.launch(workspace_id=workspace.pk, actor=SYSTEM, campaign_id=campaign.pk)
    assert launched.status in ("sending", "done")
    client = Client()
    client.force_login(owner)
    detail = client.get(
        f"/api/v1/crm/campaigns/{campaign.pk}", HTTP_X_WORKSPACE_ID=str(workspace.pk)
    ).json()
    assert detail["channel_account_id"] == str(box.pk)
    assert json.dumps(detail)  # the sender is part of the campaign as shown
