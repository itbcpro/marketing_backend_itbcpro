"""When people signed in: read from the audit log (each password or second-factor sign-in writes
``auth.login``) and from their browser sessions (``last_seen_at``)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from django.db.models import Count, Max

from audit.models import AuditEvent
from identity.models import SessionRecord

LOGIN = "auth.login"
HUMAN = "human"


@dataclass(frozen=True)
class SignIns:
    count: int  # sign-ins in the period
    last_sign_in_at: datetime | None  # the latest ever
    last_seen_at: datetime | None  # the last time any of their sessions was used


def sign_ins(user_ids: list[str], since: datetime, until: datetime) -> dict[str, SignIns]:
    if not user_ids:
        return {}
    logins = AuditEvent.objects.filter(action=LOGIN, actor_type=HUMAN, actor_id__in=user_ids)
    in_period = dict(
        logins.filter(occurred_at__gte=since, occurred_at__lt=until)
        .values("actor_id")
        .annotate(count=Count("id"))
        .values_list("actor_id", "count")
    )
    last_login = dict(
        logins.values("actor_id").annotate(last=Max("occurred_at")).values_list("actor_id", "last")
    )
    seen = {
        str(user_id): last
        for user_id, last in SessionRecord.objects.filter(user_id__in=user_ids)
        .values("user_id")
        .annotate(last=Max("last_seen_at"))
        .values_list("user_id", "last")
    }
    return {
        uid: SignIns(
            count=int(in_period.get(uid, 0)),
            last_sign_in_at=last_login.get(uid),
            last_seen_at=seen.get(uid),
        )
        for uid in user_ids
    }
