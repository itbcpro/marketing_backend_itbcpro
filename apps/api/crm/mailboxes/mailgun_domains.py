"""Mailgun's domain API: each workspace sends campaigns from its own verified domain, so one
workspace's reputation never spills onto another's.

Only the calls the sending-domain feature needs: add a domain, read its DNS records, ask Mailgun to
check them, point its event webhooks at us, and remove it. The platform API key is used for all.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from crm.mailboxes import http, mailgun

SERVER_ERROR = 500
TOO_MANY = 429
ACTIVE = "active"
# The Mailgun webhook kinds that feed delivery, bounce and complaint back to the workspace.
WEBHOOK_KINDS = ("delivered", "permanent_fail", "complained")


@dataclass(frozen=True)
class DnsRecord:
    kind: str  # TXT, CNAME or MX
    name: str
    value: str
    priority: str
    valid: bool


@dataclass(frozen=True)
class DomainState:
    active: bool
    records: list[DnsRecord]


def _base(config: mailgun.MailgunConfig) -> str:
    return f"{mailgun.REGIONS[config.region]}/v3"


def _call(
    config: mailgun.MailgunConfig,
    method: str,
    path: str,
    data: dict[str, str] | None = None,
) -> httpx.Response:
    if not config.api_key:
        raise mailgun.MailgunError("mailgun_not_configured", retryable=False)
    try:
        with http.client() as client:
            response = client.request(
                method, f"{_base(config)}{path}", auth=("api", config.api_key), data=data
            )
    except httpx.HTTPError as exc:
        raise mailgun.MailgunError("email_unavailable", retryable=True) from exc
    status = response.status_code
    # A key that sends mail but may not manage domains (a domain sending key) is refused here,
    # as is an account whose plan allows no more domains. Both need the administrator.
    if status in {httpx.codes.UNAUTHORIZED, httpx.codes.FORBIDDEN}:
        raise mailgun.MailgunError("mailgun_domains_refused", retryable=False)
    if status == TOO_MANY or status >= SERVER_ERROR:
        raise mailgun.MailgunError("email_unavailable", retryable=True)
    return response


def _state(body: dict[str, Any]) -> DomainState:
    records = [
        DnsRecord(
            kind=str(r.get("record_type", "")),
            name=str(r.get("name", "")),
            value=str(r.get("value", "")),
            priority=str(r.get("priority", "") or ""),
            valid=str(r.get("valid", "")) == "valid",
        )
        # Only the sending records: receiving (MX) records would take over the domain's inbound
        # mail, and campaigns never need them.
        for r in body.get("sending_dns_records") or []
    ]
    domain = body.get("domain") or {}
    return DomainState(active=str(domain.get("state", "")) == ACTIVE, records=records)


def create(config: mailgun.MailgunConfig, name: str) -> DomainState:
    """Add the domain to the platform's Mailgun account (or read it if it is there already)."""
    response = _call(config, "POST", "/domains", {"name": name})
    if response.status_code == httpx.codes.OK:
        return _state(response.json())
    existing = _call(config, "GET", f"/domains/{name}")
    if existing.status_code == httpx.codes.OK:
        return _state(existing.json())
    raise mailgun.MailgunError("domain_rejected", retryable=False)


def verify(config: mailgun.MailgunConfig, name: str) -> DomainState:
    """Ask Mailgun to look the DNS records up again."""
    response = _call(config, "PUT", f"/domains/{name}/verify")
    if response.status_code != httpx.codes.OK:
        raise mailgun.MailgunError("domain_rejected", retryable=False)
    return _state(response.json())


def point_webhooks(config: mailgun.MailgunConfig, name: str, url: str) -> None:
    """Send delivery, bounce and complaint events for this domain to our endpoint."""
    for kind in WEBHOOK_KINDS:
        created = _call(config, "POST", f"/domains/{name}/webhooks", {"id": kind, "url": url})
        if created.status_code == httpx.codes.OK:
            continue
        # Already set (perhaps to an old address): replace it.
        _call(config, "PUT", f"/domains/{name}/webhooks/{kind}", {"url": url})


def remove(config: mailgun.MailgunConfig, name: str) -> None:
    """Delete the domain from Mailgun. A domain that is already gone is fine."""
    _call(config, "DELETE", f"/domains/{name}")
