"""Platform panel: the price list tenants are charged from (one row per unit, per channel).

Reachable only by a platform administrator signed in with a session that completed MFA; everyone
else gets "not found". Rows are never edited: a new price is a new row from a later date.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from django.conf import settings
from django.db import IntegrityError, transaction
from django.http import HttpRequest
from django.utils import timezone
from ninja import Field, Router, Schema

from audit.actors import Actor
from audit.services import record_event
from core.errors import NotFoundError, ValidationFailedError
from crm.consent.models import Channel
from crm.usage import rating
from crm.usage.models import RateCard
from identity.authentication import EnrolledSessionAuth
from identity.models import User

router = Router(tags=["platform"], auth=EnrolledSessionAuth())


class PlatformRateOut(Schema):
    id: str
    channel: str
    country: str
    category: str
    currency: str
    cost_micros: int
    price_micros: int
    effective_from: datetime
    in_force: bool


class PlatformRatesOut(Schema):
    currency: str
    channels: list[str]
    rates: list[PlatformRateOut]


class PlatformRateIn(Schema):
    channel: str
    price_micros: int = Field(ge=0)
    cost_micros: int = Field(ge=0)
    country: str = Field(default="", max_length=2)
    category: str = Field(default="", max_length=30)
    effective_from: datetime | None = None


def _admin(request: HttpRequest) -> User:
    user = request.auth  # type: ignore[attr-defined]
    if not isinstance(user, User) or not (user.is_superuser and user.is_active):
        raise NotFoundError("not found")
    return user


def _in_force(currency: str) -> set[uuid.UUID]:
    """The row each channel, country and category is charged at right now."""
    now, ids = timezone.now(), set[uuid.UUID]()
    keys = RateCard.objects.filter(currency=currency).values_list("channel", "country", "category")
    for channel, country, category in set(keys):
        row = rating.find_rate(
            channel=channel, currency=currency, at=now, country=country, category=category
        )
        if row is not None and (row.country, row.category) == (country, category):
            ids.add(row.pk)
    return ids


def _out() -> PlatformRatesOut:
    currency = str(settings.CRM_WALLET_CURRENCY)
    current = _in_force(currency)
    rows = RateCard.objects.filter(currency=currency).order_by(
        "channel", "country", "category", "-effective_from"
    )
    return PlatformRatesOut(
        currency=currency,
        channels=list(Channel.values),
        rates=[
            PlatformRateOut(
                id=str(r.pk),
                channel=r.channel,
                country=r.country,
                category=r.category,
                currency=r.currency,
                cost_micros=r.cost_micros,
                price_micros=r.price_micros,
                effective_from=r.effective_from,
                in_force=r.pk in current,
            )
            for r in rows
        ],
    )


@router.get("/rates", response=PlatformRatesOut, operation_id="platform_rates_list")
def list_rates(request: HttpRequest) -> PlatformRatesOut:
    _admin(request)
    return _out()


@router.post("/rates", response=PlatformRatesOut, operation_id="platform_rates_add")
def add_rate(request: HttpRequest, payload: PlatformRateIn) -> PlatformRatesOut:
    admin = _admin(request)
    if payload.channel not in Channel.values:
        raise ValidationFailedError(errors={"channel": "unknown_channel"})
    moment = payload.effective_from or timezone.now()
    if timezone.is_naive(moment):
        moment = timezone.make_aware(moment)
    try:
        with transaction.atomic():
            row = RateCard.objects.create(
                channel=payload.channel,
                country=payload.country.upper(),
                category=payload.category,
                currency=str(settings.CRM_WALLET_CURRENCY),
                cost_micros=payload.cost_micros,
                price_micros=payload.price_micros,
                effective_from=moment,
            )
            record_event(
                action="platform.rate_added",
                actor=Actor.human(admin.pk),
                target_type="rate_card",
                target_id=row.pk,
                after={
                    "channel": row.channel,
                    "price_micros": row.price_micros,
                    "cost_micros": row.cost_micros,
                },
            )
    except IntegrityError as exc:
        raise ValidationFailedError(errors={"effective_from": "rate_exists"}) from exc
    return _out()
