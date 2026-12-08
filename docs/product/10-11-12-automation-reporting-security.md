# Modules: Automation, reporting, security
Status: draft   Owner: Ahmad   Phases: 7, 8   Source: ghl-spec sections 11, 14; playbook section 10

## Automation (phase 7)
Workflows with versions; a data-driven trigger registry (one class per trigger) and action registry; durable scheduled steps and event waits; stop on reply; quiet hours; execution log per contact. Every send goes through the gateway; agents reach workflows only through `ProposedAction`.
Acceptance: a contact enrolled twice with re-entry off runs once; a wait step survives a worker restart; a failed step retries with backoff then lands in the dead-letter table.

### Email when an opportunity is created
The `opportunity_created` trigger is bound to one pipeline; deals brought in by an import do not start it. The `send_message` step takes subject, body, `{{opportunity.*}}` merge fields, CC, sender and signature. The email may instead be designed (`html`): it is rebuilt from the same allow-list as signatures, its plain-text part is derived from it, and a link may be a merge field, checked again once filled. Every new opportunity counts on its own, but one contact does not start the same automation twice within its `repeat_gap_hours` (default `APP_CRM_WORKFLOW_REPEAT_GAP_HOURS`, 24); the skip is kept in the history. Other triggers and manual adds follow the "enter again" setting.

Shared by composing, replies, campaigns and automations: signatures (`/crm/email/signatures`), the sender list (`/crm/email/senders`). CC is for transactional email only, at most `APP_CRM_EMAIL_CC_MAX` addresses; suppressed addresses are left out, and a copied message carries no one-click unsubscribe header. Campaigns take a signature and a sender, not CC. A message with copies is rated as one message.

A signature can be designed as HTML. The server rebuilds it from an allow-list of tags, attributes and styles, derives the plain-text part from it, and escapes merge values placed in it. Logos are uploaded to `/crm/email/signature-images`, re-encoded (limits `APP_CRM_SIGNATURE_IMAGE_*`) and served without sign-in from `/crm-public/signature-images/{token}`, because recipients' mail programs load them; those links do not expire.

## Reporting (phase 8)
Event-fed analytics tables: first response time, delivery by channel and error, pipeline value and conversion, attribution by source, agent performance. Stage and status histories are stored, not only current values.
Acceptance: first response time is computed when the first outbound after an inbound is written.

## Security (cross-cutting)
- Tenant isolation: RLS plus a cross-tenant test for every endpoint.
- Secrets in the vault only; webhooks verify signatures and replay windows; raw payloads archived with retention.
- No message content or PII in logs; erasure removes data across messages, files and activity.
- Rate limits per user, token and tenant; idempotency keys on every unsafe POST that sends or charges.
- CI gates: lint, types, import contracts, migrations check, OpenAPI and event-schema drift, secret scan, dependency audit.
Acceptance: the cross-tenant suite runs in CI and fails on any leak.
