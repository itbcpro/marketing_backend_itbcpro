# ADR 0011 - Narrow CRM access for external AI agents

Status: accepted (2026-12-08). Extends ADR 0003 and ADR 0009.

## Context
A customer wants an external AI to read and edit the deals of one pipeline, and never delete. Machine
`ApiToken`s act as a user: they reach every workspace and every endpoint that user can, including deletes.

## Decision
- A separate credential, the agent token, bound to one workspace and one pipeline. It expires and can be
  revoked. Only a SHA-256 of the secret is stored. The table has row level security; the workspace id is part
  of the token so the lookup runs inside that workspace.
- A separate router, `/api/v1/crm-agent`, is the only thing that accepts it. Default deny: there is no delete,
  create, bulk, status, assignment, pipeline-structure or messaging route.
- Editable fields come from `CRM_AGENT_EDITABLE_FIELDS` (priority, tags, expected close date). Unknown body
  fields are rejected. Stage moves stay inside the token's pipeline.
- Responses carry no contact data, owner, source or custom fields.
- Every change is written to the audit log with before and after values and counts against hourly and daily
  caps per token.
- Only a signed-in member with `crm_manage_settings` can create or revoke tokens, and a token stops working
  when its creator loses that permission. `CRM_AGENT_ACCESS_ENABLED=false` turns the whole surface off.

## Accepted risk
A stage move publishes `crm.opportunity.stage_changed` like a human move, so automations listening to it run
and may message the customer. Human approval of agent moves is deferred by product decision.

## Consequences
CRM text read by an agent is untrusted input to it; the limits above are enforced by the server, not by the
agent's instructions.
