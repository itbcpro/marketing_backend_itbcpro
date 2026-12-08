# CRM-10 - Narrow CRM access for an external AI agent

Decision: `docs/adr/0011-agent-access-tokens.md`.

## Acceptance
- [x] Agent token bound to one workspace and one pipeline, hashed, expiring, revocable, with RLS
- [x] `/api/v1/crm-agent`: read pipeline and deals, edit allowed fields, move stage; nothing else
- [x] The token is refused everywhere else in the API
- [x] Changes audited with before and after values; hourly and daily write caps
- [x] Admin endpoints to create, list and revoke tokens
- [x] Tests, including cross-tenant and cross-pipeline; OpenAPI regenerated

## Later
- Web screen to manage tokens
- Human approval for agent stage moves
