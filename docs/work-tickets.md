# Work tickets: shared service contract

The Core owns work execution. MCP, the command line and the board call the registered
`work_*` tools; none should implement a second scheduler or write the ledger directly.
`work_contract` returns schema version 1 and the authoritative specification schema.
The installed schema is `standard/work-spec.schema.json`.

## Operations and authority

Create with an objective, owner, type, acceptance criteria, explicit source selections
and budget. Sources can use current filesystem text, Librarian reads or allowed
Geo-Grapher packets. Source availability, provenance and context coverage are recorded;
an indexed source is evidence about its recorded snapshot, not proof of the current file.

1. `work_create(spec, request_key)` stores a draft without paid work.
2. A person grants a `work-ticket` commission using `grant_commission`, pinning
   `inputs = {ticket_id, spec_sha256}`. Obtain the digest from the ticket's exact
   specification using canonical sorted JSON and SHA-256, as the service does.
   A normal person call can also prepare and approve directly.
3. `work_prepare(ticket_id, version, request_key, commission_id)` assembles context,
   checks route readiness and requests the Lead proposal. Fetch the current ticket
   with `work_get`; do not approve until it reaches `awaiting_approval`.
4. `work_approve(ticket_id, version, proposal_sha256, request_key, commission_id)`
   approves the exact proposal and queues execution. The proposal digest is returned
   by `work_get`. Do not reconstruct or substitute it.
5. Follow `work_get`, paginated `work_list`, and `work_events`. Read proposal, context,
   intermediate findings and results through `read_result(handle=reference)`.

Always use the latest ticket version and a fresh unique request key for a new mutation.
Keep that key with the request for retries. Retry the same logical
request with its original request key and original arguments; reconnecting does not
create a new request. Create keys are scoped by library, principal and operation;
later mutation keys are scoped by ticket and operation, never an MCP session.
Where a transport supplies no authenticated principal, the stable caller kind and
commission identify it; avoid generic create keys shared by multiple agents.

A commission grants only its bounded process and spending ceiling. It does not
configure or qualify missing models, bypass denied tools or confer person-only powers.
`work_reconcile` is person-only and is not advertised to MCP agents. An agent's
`work_resume` cannot reconcile uncertain provider effects by asserting a cost.

## Lifecycle and UI behavior

Open **Staging → Work** in the library window. The board groups tickets into
Planning, Awaiting approval, Active (including queued work), Needs attention and
Finished. Open a tile for its acceptance criteria, plan, budget, blocker and evidence.
Ask Librarian to create assignments through the existing work tools. Columns reflect
the service's lifecycle; moving a tile is not a substitute for approval or execution.
Selecting Work gives the board the document pane's space; the document pane can
still be reopened alongside it and retains its own Work view. Narrow windows wrap
the columns. Refresh brings in agent updates without interrupting an open review.

| State | Meaning and action |
| --- | --- |
| `draft` | Stored; prepare under a valid planning mandate. |
| `planning` | Context/proposal preparation, or revised specification awaiting preparation. |
| `awaiting_approval` | Show the current proposal, context and limits for review. |
| `queued`, `running`, `validating` | Approved bounded work; follow progress. |
| `blocked` | Show the recorded reason and retained evidence; resolve before resuming. |
| `completed` | Show the actual outcome and evidence, not merely the requested target. |
| `failed` | Work was rejected or exhausted its permitted repairs; show the reason. |
| `cancelled` | Cancellation acknowledged; retain partial evidence and accounting. |

`work_update` invalidates approval and returns work to planning. An update while an
executor is active requests cancellation and records the pending specification until
the executor reaches its boundary. `work_cancel` similarly exposes cancellation
requested separately from cancellation acknowledged.

Keep outcome separate from status: `candidate` is not `landed`. A moved target,
conflict or dirty landing checkout blocks landing while retaining the candidate and
outcome `candidate`. Research outcomes include `verified_extracts` and
`supported_synthesis`; code review and drafting have their own declared outcomes.

`work_events(ticket_id, after, limit)` returns durable events and a cursor. Keep the
returned cursor and request subsequent events after it. `work_list` uses its separate
`next_cursor` for pagination. The Core's existing `/api/events` stream emits
`work_changed`, `work_integrity` and `work_reconciled` notifications; use these as
refresh hints and read authoritative ticket state through the registered tools.
Follow `read_result`'s `next_offset` until `complete`; retrieval rechecks current
source access. A durable result reference does not grant new source authority.

Display route/qualification failures as unavailable or blocked, with their recorded
reason. Automated-provider test success does not establish live-model reliability.
Show actual spend, reservations and uncertain attempts distinctly; an unknown cost
must never be displayed as a proven zero.

## MCP discovery

`GET /api/mcp/tools?tier=consult|contribute` requires the active Core's token and a
loopback host, just like the existing Core API. The response contains `tier` and
`tools`, using MCP wire descriptors (`name`, `description`, `inputSchema`,
`annotations`, `_meta`). Higher requested tiers are capped at `contribute`; invalid
tiers return HTTP 400. The person's existing `/api/tools` interface is unchanged.

The stdio adapter requests this inventory on every `tools/list`, so connected tools
come from the same Core that executes calls. Supporting tools retain their existing
names and schemas. Clients must refresh their list after connection changes; this
version does not add server-initiated list-change notifications. If discovery cannot
reach the Core, it lists built-ins only and emits an explicit stderr diagnostic.
It never caches connected tools across libraries or opens a local execution service.
