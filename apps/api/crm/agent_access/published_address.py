"""Implied consent for an address its owner published (CASL), confirmed by the approver.

The evidence is the page the address was taken from, kept in a contact field. Whoever approves
the email confirms it: the page shows no refusal of commercial mail and the message concerns the
person's work. An opt-out or a listed address always wins.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from urllib.parse import urlsplit

from django.conf import settings
from django.utils import timezone

from audit.actors import Actor
from crm.consent import services as consent
from crm.consent.models import Channel, Purpose, Source, Status
from crm.contacts.models import Contact
from crm.fields import services as fields
from crm.fields.models import ObjectType
from crm.sending import suppression

KIND = "published_address"
DAYS_PER_MONTH = 30


def source_of(workspace_id: uuid.UUID, contact: Contact) -> str:
    """The published page that would justify writing to this contact, or an empty string.

    Only for a contact nothing is known about yet: any earlier answer, including an expired
    one, is left to a person on the Consent tab.
    """
    if not consent.implied_months(workspace_id, KIND) or not contact.email:
        return ""
    if suppression.is_suppressed(workspace_id, Channel.EMAIL, contact.email):
        return ""
    if consent.has_opted_out(workspace_id, contact.pk, Channel.EMAIL):
        return ""
    if any(
        s.channel == Channel.EMAIL and s.purpose == Purpose.MARKETING
        for s in consent.states_of(workspace_id, contact.pk)
    ):
        return ""
    values = fields.get_values(workspace_id, ObjectType.CONTACT, [contact.pk])
    url = str(values.get(contact.pk, {}).get(settings.CRM_AGENT_CONSENT_URL_FIELD, "")).strip()
    parts = urlsplit(url)
    return url if parts.scheme in ("http", "https") and "." in parts.netloc else ""


def record(
    workspace_id: uuid.UUID,
    contact: Contact,
    *,
    approver_id: uuid.UUID,
    source_url: str,
    action_id: uuid.UUID,
) -> None:
    months = consent.implied_months(workspace_id, KIND)
    consent.record(
        workspace_id=workspace_id,
        actor=Actor.human(approver_id),
        contact_id=contact.pk,
        channel=Channel.EMAIL,
        purpose=Purpose.MARKETING,
        status=Status.OPTED_IN,
        source=Source.MANUAL,
        evidence={"basis": KIND, "source_url": source_url, "action_id": str(action_id)},
        expires_at=timezone.now() + timedelta(days=months * DAYS_PER_MONTH),
    )
