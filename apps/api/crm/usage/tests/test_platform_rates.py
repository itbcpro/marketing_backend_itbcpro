"""The platform panel keeps the price list; only a platform administrator can read or add to it."""

import json
from datetime import UTC, datetime

import pytest
from django.test import Client

from audit.models import AuditEvent
from conftest import PASSWORD, make_user
from crm.usage.models import RateCard
from identity.models import User

pytestmark = pytest.mark.django_db
URL = "/api/v1/platform/rates"
JSON = "application/json"


@pytest.fixture(autouse=True)
def mfa_done(monkeypatch):
    monkeypatch.setattr("identity.mfa.mfa_enabled", lambda user: True)


@pytest.fixture
def admin(db):
    client = Client()
    client.force_login(User.objects.create_superuser("root@example.com", PASSWORD))
    return client


def add(client, **body):
    return client.post(URL, json.dumps(body), content_type=JSON)


def test_a_new_price_is_a_new_row_and_only_the_newest_is_in_force(admin, settings):
    settings.CRM_WALLET_CURRENCY = "CAD"
    old = {"channel": "email", "price_micros": 1_000, "cost_micros": 700}
    assert add(admin, **old, effective_from="2020-01-01T00:00:00Z").status_code == 200
    body = add(admin, channel="email", price_micros=1_500, cost_micros=1_300).json()
    assert body["currency"] == "CAD" and "email" in body["channels"]
    rows = [(r["price_micros"], r["in_force"], r["currency"]) for r in body["rates"]]
    assert rows == [(1_500, True, "CAD"), (1_000, False, "CAD")]
    assert AuditEvent.objects.filter(action="platform.rate_added").count() == 2


def test_bad_input_is_refused(admin):
    assert add(admin, channel="pigeon", price_micros=1, cost_micros=1).status_code == 422
    assert add(admin, channel="email", price_micros=-1, cost_micros=1).status_code == 422
    moment = datetime(2021, 1, 1, tzinfo=UTC).isoformat()
    first = add(admin, channel="sms", price_micros=1, cost_micros=1, effective_from=moment)
    again = add(admin, channel="sms", price_micros=2, cost_micros=1, effective_from=moment)
    assert (first.status_code, again.status_code) == (200, 422)
    assert RateCard.objects.count() == 1


def test_everyone_else_gets_not_found(db):
    client = Client()
    assert client.get(URL).status_code in (401, 404)
    user = make_user("staff@example.com")
    client.force_login(user)
    assert client.get(URL).status_code == 404
    assert add(client, channel="email", price_micros=1, cost_micros=1).status_code == 404
    assert RateCard.objects.count() == 0
