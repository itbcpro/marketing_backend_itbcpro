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
  create, bulk, status, assignment or pipeline-structure route, and no route that sends a message by itself.
- Editable fields come from `CRM_AGENT_EDITABLE_FIELDS` (priority, tags, expected close date). Unknown body
  fields are rejected. Stage moves stay inside the token's pipeline.
- Deal responses carry no contact data, owner, source or custom fields.
- Every change is written to the audit log with before and after values and counts against hourly and daily
  caps per token.
- Only a signed-in member with `crm_manage_settings` can create or revoke tokens, and a token stops working
  when its creator loses that permission. `CRM_AGENT_ACCESS_ENABLED=false` turns the whole surface off.

## Email, with a person in the loop
- Off by default per token. A token with email needs a signature that holds a visible unsubscribe link.
- The agent proposes a subject and plain text for the contact of a deal. It cannot choose the address,
  sender, signature, copies or attachments.
- Each proposal is the action `crm.email.send` (R2), marked tainted so no autonomy grant approves it.
  A revoked or expired token also stops emails that are still waiting.
- It is always sent as marketing through `crm.sending.gateway`, so consent and unsubscribes apply.
- One waiting email per contact; `CRM_AGENT_EMAILS_PER_DAY` proposals per token.

## Contact corrections
- Off by default per token. Reaches only the contact of a deal in the token's pipeline.
- Name, email, phone, address and custom fields can be set or replaced, never cleared. Owner, tags,
  consent, unsubscribes and suppression are not reachable. Another contact's address is refused.
- The values replaced are kept in a note on the deal; the audit log holds field names only. A published
  page (`CRM_AGENT_CONSENT_URL_FIELD`) can be added but not replaced.
- Accepted: contact data reaches the external AI, the change shows on every deal of that contact, and
  consent recorded on the contact stays after its email is replaced.

## Reading notes
- Off by default per token. Read only: notes about a deal of the token's pipeline, oldest first, with
  `since` and paging, on one deal or the whole pipeline. The notes on the contact of such a deal are included.
- Accepted: notes hold private team text and the old values replaced by contact corrections, all of it
  reaches the external AI, and text in a note can be an attempt to instruct it. It cannot approve mail.

## Implied consent from a published address
A contact with no consent answer and a web page in `CRM_AGENT_CONSENT_URL_FIELD` may be proposed an
email where the law profile allows `published_address` (Canada, 6 months). Nothing is recorded until a
person approves; the approval screen states what they confirm and links the page. The ledger entry holds
the page and the approver. An opt-out, a listed address or any earlier answer prevents it.

## Unsubscribes
Every email opt-out also lists the address as `unsubscribed`. From then on only a person writing a
service (transactional) email by hand can reach it; automations and agents cannot, even after the
contact record is deleted and recreated. Removing the entry is a human, audited action.

## Accepted risk
A stage move publishes `crm.opportunity.stage_changed` like a human move, so automations listening to it run
and may message the customer. Human approval of agent moves is deferred by product decision.

## Consequences
CRM text read by an agent is untrusted input to it; the limits above are enforced by the server, not by the
agent's instructions.
