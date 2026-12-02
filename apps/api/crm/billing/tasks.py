"""The monthly invoice run."""

from __future__ import annotations

from typing import Any

from core.tasks import reliable_task
from crm.billing import payments, services

QUEUE = "low"


@reliable_task("crm.billing.generate_invoices", queue=QUEUE)
def generate_invoices(self: Any) -> int:
    """Invoice the month that just ended. Safe to run every day: each month is made once."""
    return services.generate_all()


@reliable_task("crm.billing.recharge_wallets", queue=QUEUE)
def recharge_wallets(self: Any) -> int:
    """Top up every wallet whose auto-recharge rule says so. Runs every minute."""
    done = 0
    for organization_id in payments.organizations_to_recharge():
        if payments.recharge_if_needed(organization_id) is not None:
            done += 1
    return done
