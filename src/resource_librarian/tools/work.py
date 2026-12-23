"""One registered work interface for agents, CLI and the future visual board."""
from ..registry import Card, Context, tool
from ..work_service import WorkService
from ..work_ledger import WorkError


@tool("work_contract", tier="consult", effect="read", needs_vault=False,
      card=Card("Read the versioned work specification and supported execution profiles",
                "constructing a development or research assignment",
                "Pass max_chars and follow next_offset to assemble the complete JSON contract in parts"))
def work_contract(ctx: Context, offset: int = 0, max_chars: int = 0) -> dict:
    from ..work_service import specification_schema, PROFILES
    contract = {"schema_version": 1, "spec_schema": specification_schema(), "profiles": PROFILES,
            "commission_process": "work-ticket", "commission_inputs": ["ticket_id", "spec_sha256"],
            "idempotency": "principal and operation for create; ticket and operation thereafter; never a session"}
    if not offset and not max_chars:
        return contract
    import json
    from ..work_context import page_fields
    if offset < 0 or not 1 <= max_chars <= 16000:
        raise TypeError("To page the contract, supply a non-negative offset and max_chars in 1..16000")
    text = json.dumps(contract, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    part = page_fields(text, offset, max_chars, what="work contract", remedy_tool="work_contract")
    if "omission" in part and part["truncated"]:
        part["omission"]["remedy"] = "Call work_contract with offset=next_offset and the same max_chars"
    return {"schema_version": 1, **part}


def service(ctx: Context) -> WorkService:
    value = ctx.extras.get("work_service")
    return value if isinstance(value, WorkService) else WorkService(ctx.vault)


@tool("work_create", tier="contribute", effect="write", scope="library",
      card=Card("Create a durable work assignment without starting paid work", "development or research needs an owned specification"))
def work_create(ctx: Context, spec: dict, request_key: str) -> dict:
    return service(ctx).create(ctx, spec, request_key)


@tool("work_update", tier="contribute", effect="write", scope="library",
      card=Card("Revise work and invalidate its previous approval", "the specification or permitted outcome changes"))
def work_update(ctx: Context, ticket_id: str, version: int, changes: dict, request_key: str,
                commission_id: str = "") -> dict:
    return service(ctx).update(ctx, ticket_id, version, changes, request_key)


@tool("work_prepare", tier="contribute", effect="write", scope="library",
      card=Card("Assemble source-bound context and obtain a bounded Lead proposal",
                "a draft has a planning mandate and budget",
                "An optional primary_routes selection uses qualified routes the pinned ticket already lists. "
                "An agent needs an explicit select_work_route decision in its Work commission."))
def work_prepare(ctx: Context, ticket_id: str, version: int, request_key: str,
                 commission_id: str = "", primary_routes: dict | None = None) -> dict:
    return service(ctx).prepare(ctx, ticket_id, version, request_key, primary_routes)


@tool("work_approve", tier="contribute", effect="write", scope="library",
      card=Card("Approve an exact work proposal and queue its autonomous execution", "the owner or commissioned agent reviewed the pinned plan"))
def work_approve(ctx: Context, ticket_id: str, version: int, proposal_sha256: str,
                 request_key: str, commission_id: str = "") -> dict:
    return service(ctx).approve(ctx, ticket_id, version, proposal_sha256, request_key)


@tool("work_get", tier="consult", effect="read",
      card=Card("Read one work ticket, its version, next action and evidence references", "checking progress before a decision"))
def work_get(ctx: Context, ticket_id: str) -> dict:
    return service(ctx).get(ticket_id)


@tool("work_list", tier="consult", effect="read",
      card=Card("List this library's work tickets", "finding queued, blocked or completed assignments"))
def work_list(ctx: Context, status: str = "", after: str = "", limit: int = 50) -> dict:
    return service(ctx).list(status, after, limit)


@tool("work_events", tier="consult", effect="read",
      card=Card("Read durable work updates after a cursor", "collecting progress without rereading complete logs"))
def work_events(ctx: Context, ticket_id: str = "", after: int = 0, limit: int = 100) -> dict:
    return service(ctx).ledger.events(ticket_id, after, limit)


@tool("work_cancel", tier="contribute", effect="write", scope="library",
      card=Card("Request cancellation and retain partial evidence", "stopping a ticket under its existing mandate"))
def work_cancel(ctx: Context, ticket_id: str, version: int, reason: str, request_key: str,
                commission_id: str = "") -> dict:
    return service(ctx).cancel(ctx, ticket_id, version, reason, request_key)


@tool("work_reconcile", tier="curate", effect="write", scope="library",
      card=Card("Make a damaged, rewound or copied work ledger writable again; quarantine its damaged tail and withdraw unprovable approvals",
                "work_list reports an integrity problem and every work change is refused"))
def work_reconcile(ctx: Context, reason: str) -> dict:
    return service(ctx).reconcile(ctx, reason)


@tool("work_reconciliation_evidence", tier="curate", effect="write", scope="library",
      card=Card("Record person-supplied evidence for settling a blocked Work attempt",
                "an unsettled attempt has a provider receipt or known delivery outcome",
                "Captures evidence only; changes no status and starts no work"))
def work_reconciliation_evidence(ctx: Context, ticket_id: str, version: int, attempt_id: str,
                                 evidence_text: str) -> dict:
    return service(ctx).record_reconciliation_evidence(ctx, ticket_id, version, attempt_id, evidence_text)


@tool("work_resume", tier="contribute", effect="write", scope="library",
      card=Card("Resume approved work after resolving its named blocker", "authority and evidence remain valid after a pause"))
def work_resume(ctx: Context, ticket_id: str, version: int, resolution: str, request_key: str,
                commission_id: str = "", reconciliation: list[dict] | None = None) -> dict:
    return service(ctx).resume(ctx, ticket_id, version, resolution, request_key, reconciliation)


@tool("set_structured_output", tier="curate", effect="write", scope="library",
      card=Card("Choose whether a work role's reply is requested as a JSON object: required, preferred or off",
                "a role keeps failing on fenced or prose replies, or a model refuses JSON mode",
                "Writes [structured_output] in the library's config and returns the old and new value; "
                "the reviewed model record still decides whether a route is sent the request"))
def set_structured_output(ctx: Context, role: str, mode: str) -> dict:
    from ..reply_format import checked_structured_output_mode, structured_output_mode
    role = str(role or "").strip().casefold()
    if not role or not role.replace("_", "").isalnum():
        raise WorkError("role is a role name such as clerk, oracle, repair or research_helper")
    new = checked_structured_output_mode(mode, "mode")
    old = structured_output_mode(ctx.vault.config(), role)
    ctx.vault.set_setting("structured_output", role, new)
    return {"role": role, "old": old, "new": new}
