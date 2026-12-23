"""The permission envelope, asked once.

Every action declares the permissions it needs, so the permissions of any workflow, pipeline or
sprint built from actions are known before it runs and can be asked for at one gate. A process's manifest (manifests.py) names every write it
can make, so an agent asks once, before the run, for all of them; the person answers once, and the
Broker grants each tool for the session, exactly as "allow for this session" grants one. Before
this, every Geo-Grapher tool was asked once per session and an always-ask macro waited 600 s each
time.

What is never inside an envelope, because the Broker checks it first: a tool set to Deny or Ask, Plan
mode, the always-ask tools (project_edit, sandbox_output), and every decision reserved for a person
(promotion, sensitivity, spending), which are refusals of their own, not permission prompts. A call
outside the envelope is asked as before. The envelope is recorded in the session's log.
"""
from __future__ import annotations

from typing import Any

from ..registry import REGISTRY, Card, Context, tool
from ..rules import Refusal


@tool("request_envelope", tier="consult", effect="read",
      returns=("outcome", "tools", "excluded", "reason", "next"),
      card=Card("Ask the person once for every write a process will make, so its run is not "
                "stopped by a permission prompt at each step",
                "before running a workflow or pipeline (or a known set of tools) in Ask mode",
                "Name a process (its manifest gives the writes) and/or tools. One answer grants each "
                "for this session. Tools set to Deny or Ask, Plan mode and always-ask tools stay "
                "outside; reserved decisions are refusals, never permissions. Needs a session"))
def request_envelope(ctx: Context, process: str = "", tools: list[str] | None = None) -> dict:
    if not ctx.session:
        raise TypeError("an envelope is for a session: open_session first")
    wanted: dict[str, str] = {}
    preview: dict[str, Any] = {}
    if process:
        from .. import manifests
        from .workflows import _library
        manifest = manifests.compile_process(process, _library(ctx))
        scope = manifest.get("scope_adjudication")
        predicted = set(scope["predicted"]) if scope is not None else None
        wanted.update({a["action"]: a["effect"] for a in manifest["actions"]
                       if a.get("declared") and a["effect"] != "read"
                       and (predicted is None or a["action"] in predicted)})
        preview.update(process=process, manifest_digest=manifest["digest"],
                       changes=manifest["rollup"]["changes"],
                       open_world=manifest["rollup"]["open_world"])
    for name in tools or []:
        if name not in REGISTRY:
            raise TypeError(f"{name!r} is not a registered action")
        spec = REGISTRY.get(name)
        if spec.effect != "read":
            wanted[name] = spec.effect
    if not wanted:
        return {"outcome": "not needed", "tools": [], "excluded": {},
                "reason": "nothing named writes, and reads are never asked"}
    broker = ctx.extras.get("broker")
    if broker is None:
        return {"outcome": "not needed", "tools": sorted(wanted), "excluded": {},
                "reason": "this surface's calls are the person's own and are not asked"}
    label = f"the {process} run" if process else "these tools"
    out = broker.envelope(ctx.session, wanted, label, ctx, preview={**preview, "tools": sorted(wanted)})
    if ctx.vault is not None:
        from ..session import SessionStore
        SessionStore(ctx.vault).append(ctx.session, {
            "type": "envelope", "process": process, "tools": out["tools"],
            "excluded": out["excluded"], "outcome": out["outcome"],
            **({"manifest_digest": preview["manifest_digest"]} if "manifest_digest" in preview else {})})
    return {**out, "next": "run the process: its granted writes are not asked again in this session; "
                           "a call outside the prediction follows the pinned process scope gate"}


@tool("grant_commission", tier="curate", effect="vault_write", scope="library",
      returns=("commission_id", "process", "allowed_tools", "permitted_decisions", "expires_at"),
      card=Card("Grant a tier-0 overseer one bounded process run in this library",
                "the person has reviewed the exact process, inputs, decisions and limits",
                "Person-only. Issues a short-lived Core capability bound to this library and process. "
                "The caller label is audit attribution, never authentication. Sensitivity, promotion "
                "mode and other reserved decisions stay with the person."))
def grant_commission(ctx: Context, process: str, inputs: dict, permitted_decisions: list[str],
                     expires_at: str, step_budget: int = 0, spend_ceiling_usd: float = 0.0,
                     caller_kind: str = "mcp", caller_label: str = "Tier 0 overseer",
                     folder_root: str = "") -> dict:
    if process == "work-ticket":
        from ..commissions import CommissionStore, process_manifest_digest
        from ..work_service import CONTRACT
        from ..work_context import SOURCE_TOOLS
        from ..work_service import WorkService
        wanted = set(CONTRACT["tools"]) | SOURCE_TOOLS | {
            "work_get", "work_list", "work_events", "work_update", "read_result"}
        ticket = WorkService(ctx.vault).get(str(inputs.get("ticket_id", "")))
        for source in ticket["spec"]["sources"]:
            name = source.get("tool", "read_file")
            if name in REGISTRY and REGISTRY.get(name).effect == "read":
                wanted.add(name)
        if ticket["spec"].get("execution_path") == "dag":
            server = ticket["spec"]["tasks"]["plan"].get("server", "")
            for suffix in ("list_graphs", "compile_task_packet", "paper_get_section"):
                name = f"mcp__{server}__{suffix}"
                if name in REGISTRY and REGISTRY.get(name).effect == "read":
                    wanted.add(name)
        return CommissionStore(ctx.vault).create(ctx, process=process, inputs=inputs,
            permitted_decisions=permitted_decisions,
            allowed_tools=sorted(wanted),
            expires_at=expires_at, step_budget=step_budget or 100,
            spend_ceiling_usd=spend_ceiling_usd, caller_kind=caller_kind, caller_label=caller_label,
            manifest_digest=process_manifest_digest(ctx, process))
    from .. import manifests
    from ..commissions import CommissionStore, process_manifest_digest, process_tool_closure
    from .workflows import _library
    library = _library(ctx)
    definition = library.get(process)
    if not library.is_accepted(definition):
        raise Refusal("COMMISSION_PROCESS", "accept the process before granting it to an agent")
    manifest = manifests.compile_process(process, library)
    if manifest["rollup"]["undeclared"]:
        raise Refusal("COMMISSION_PROCESS", "the process has undeclared actions")
    broker = ctx.extras.get("broker_settings") or {}
    from ..broker import ALWAYS_ASK
    blocked = set(ALWAYS_ASK) | {n for n, setting in broker.items() if setting == "deny"}
    include_batch_stages = "start_batch" in set(str(v) for v in permitted_decisions)
    tools_wanted = set(process_tool_closure(manifest, include_batch_stages=include_batch_stages))
    tools_wanted.add(f"run_{definition.kind}")
    decisions = set(str(v) for v in permitted_decisions)
    if "repair_ticket" in decisions:
        tools_wanted.add("repair_ticket")
    if "start_batch" in decisions:
        tools_wanted.add("process_approved")
    if decisions & {"approve_staged_sources", "accept_sources"}:
        tools_wanted.add("staging_decide")
    if "accept_sources" in decisions:
        tools_wanted.update({"commission_question", "commission_answer"})
    requested_folder = folder_root or str(inputs.get("path") or "")
    if requested_folder:
        # A person may commission a connected folder outside the vault. Pin
        # the exact resolved path from
        # the already-reviewed process input; do not treat it as a vault
        # destination or allow the execution to substitute another root.
        from pathlib import Path
        path = Path(requested_folder).expanduser()
        if not path.is_absolute():
            path = ctx.vault.root / path
        path = path.resolve()
        if not path.is_dir():
            raise Refusal("COMMISSION_FOLDER", "the commissioned folder must exist and be a directory")
        requested_folder = str(path)
    limit = step_budget or max(1, int(manifest["rollup"]["actions"]) + 1)
    denied_required = sorted(blocked & tools_wanted)
    if denied_required:
        raise Refusal("COMMISSION_BROKER_BLOCKED",
                      f"the person has denied or reserved required action(s): {', '.join(denied_required)}")
    created = CommissionStore(ctx.vault).create(
        ctx, process=process, inputs=inputs, permitted_decisions=sorted(decisions),
        allowed_tools=sorted(tools_wanted), expires_at=expires_at, step_budget=limit,
        spend_ceiling_usd=spend_ceiling_usd, caller_kind=caller_kind,
        caller_label=caller_label, folder_root=requested_folder,
        manifest_digest=process_manifest_digest(
            ctx, process, include_batch_stages=include_batch_stages))
    return {**created, "inputs_digest": created["inputs_digest"],
            "excluded_tools": sorted({row["action"] for row in manifest["actions"]
                                       if row.get("declared") and row.get("effect") != "read"
                                       and row["action"] not in tools_wanted}),
            "next": "pass the commission_id to the named tier-0 overseer and run this exact process and inputs"}


@tool("list_commissions", tier="consult", effect="read",
      returns=("commissions",),
      card=Card("List this library's commission status and scope without revealing capability tokens",
                "checking whether an overseen run is active or handed over"))
def list_commissions(ctx: Context) -> dict:
    from ..commissions import CommissionStore
    return {"commissions": CommissionStore(ctx.vault).list()}


@tool("revoke_commission", tier="curate", effect="vault_write", scope="library",
      returns=("status", "commission_ref"),
      card=Card("Revoke a tier-0 commission immediately",
                "the person withdraws an earlier grant",
                "Person-only. The capability becomes unusable for all subsequent calls."))
def revoke_commission(ctx: Context, commission_id: str, reason: str = "") -> dict:
    from ..commissions import CommissionStore
    return CommissionStore(ctx.vault).revoke(ctx, commission_id, reason=reason)


def _commission_candidates(ctx: Context, record: dict) -> tuple[list[dict], list[dict]]:
    from pathlib import Path
    from ..staging import StagingStore, item_fingerprint
    store = StagingStore(ctx.vault)
    folder = Path(record.get("folder_root") or "").resolve() if record.get("folder_root") else None
    ready, held = [], []
    for item in store.items(kind="source"):
        if item.get("status") not in ("enriched", "partial"):
            continue
        if folder is not None:
            source_root = item.get("source_root") or item.get("file") or \
                (item.get("fields") or {}).get("file")
            if not isinstance(source_root, str) or not source_root:
                continue
            resolved = Path(str(source_root)).resolve()
            if resolved != folder and not resolved.is_relative_to(folder):
                continue
        summary = {"id": item["id"], "name": item.get("name", ""),
                   "status": item.get("status", ""),
                   "coverage": (item.get("review") or {}).get("coverage", ""),
                   "sensitivity": item.get("sensitivity", "normal"),
                   "source_root": item.get("source_root", ""),
                   "content_digest": item_fingerprint(item)}
        if item.get("sensitivity") == "review":
            held.append(summary)
        else:
            ready.append(summary)
    return ready, held


def _commission_question_id(commission_ref: str, ready: list[dict], held: list[dict]) -> str:
    """Bind an answer to the complete visible decision packet, not only item IDs."""
    import hashlib
    import json
    packet = json.dumps({"ready": ready, "reserved": held}, sort_keys=True,
                        separators=(",", ":"), ensure_ascii=False)
    return "cq_" + hashlib.sha256(
        f"{commission_ref}\n{packet}".encode("utf-8")).hexdigest()[:24]


@tool("commission_question", tier="consult", effect="read",
      returns=("question_id", "items", "reserved", "next"),
      card=Card("Gather the commissioned run's ready sources into one question for the tier-0 overseer",
                "the commissioned batch has finished and the overseer is ready to accept or defer sources",
                "Reads only enriched or partial sources within the commission's folder scope; sensitive "
                "sources remain reserved for the Owner"))
def commission_question(ctx: Context, commission_id: str) -> dict:
    from ..commissions import CommissionStore
    store = CommissionStore(ctx.vault)
    record = store.authorize(ctx, tool="commission_question")
    if not record.get("process"):
        raise Refusal("COMMISSION_PROCESS", "the commission has no pinned process")
    ready, held = _commission_candidates(ctx, record)
    question_id = _commission_question_id(record["commission_ref"], ready, held)
    return {"question_id": question_id,
            "status": "open" if ready else "no_delegable_decisions",
            "process": record["process"], "items": ready, "reserved": held,
            "prompt": (f"Review {len(ready)} source(s) ready for acceptance in one response; "
                       f"{len(held)} sensitive source(s) remain on the Owner's agenda."),
            "next": ("commission_answer(commission_id, question_id, accept_ids, defer_ids)"
                     if ready else "do not answer an empty packet; hand reserved items to the Owner")}


@tool("commission_answer", tier="contribute", effect="vault_write", scope="library",
      orchestrates=True,
      returns=("accepted", "deferred", "handover", "reserved"),
      card=Card("Apply the tier-0 overseer's one consolidated answer to a commissioned ingestion",
                "the overseer reviewed the current commissioned question",
                "Only the person's granted accept_sources decision applies. Sensitive sources and "
                "promotion.mode='person' remain reserved for the Owner."))
def commission_answer(ctx: Context, commission_id: str, question_id: str,
                      accept_ids: list[str], defer_ids: list[str] | None = None) -> dict:
    from ..commissions import CommissionStore
    store = CommissionStore(ctx.vault)
    record = store.authorize(ctx, decision="accept_sources", tool="commission_answer")
    ready, held = _commission_candidates(ctx, record)
    if not ready:
        raise Refusal("COMMISSION_NO_DELEGABLE_DECISIONS",
                      "there are no eligible sources to accept or defer; do not close the handover")
    current_id = _commission_question_id(record["commission_ref"], ready, held)
    if question_id != current_id:
        raise Refusal("COMMISSION_QUESTION_STALE", "sources changed; retrieve the consolidated question again")
    accepted = list(dict.fromkeys(str(v) for v in accept_ids))
    deferred = list(dict.fromkeys(str(v) for v in (defer_ids or [])))
    if set(accepted) & set(deferred):
        raise TypeError("a source cannot be both accepted and deferred")
    available = {str(item["id"]) for item in ready}
    if (set(accepted) | set(deferred)) - available:
        raise Refusal("COMMISSION_SCOPE", "the answer includes a source outside this question")
    if set(accepted) | set(deferred) != available:
        raise TypeError("account for every source in the consolidated question as accept or defer")
    if accepted:
        if str(ctx.vault.setting("promotion", "mode") or "person") != "agent":
            raise Refusal("PERSON_CONFIRMS", "promotion.mode is 'person'; the Owner must accept these sources")
        expected_item_digests = {str(row["id"]): str(row["content_digest"])
                                 for row in ready if str(row["id"]) in set(accepted)}
        result = REGISTRY.call("staging_decide", {
            "item_ids": accepted, "decision": "accept",
            "reason": f"commission {record['commission_ref']}",
            "expected_item_digests": expected_item_digests}, ctx)
        if result.get("error") or result.get("refused"):
            applied = [str(row.get("id")) for row in result.get("results", [])
                       if row.get("status") == "accepted"]
            return {"accepted": applied, "deferred": deferred, "staging": result,
                    "handover": "open", "reserved": held}
        applied = [str(row.get("id")) for row in result.get("results", [])
                   if row.get("status") == "accepted"]
        if set(applied) != set(accepted):
            return {"accepted": applied, "deferred": deferred, "staging": result,
                    "handover": "open", "reserved": held}
    summary = {"accepted": len(accepted), "deferred": len(deferred),
               "reserved": len(held), "commission_ref": record["commission_ref"]}
    handover = store.handover(commission_id, summary=summary)
    return {"accepted": accepted, "deferred": deferred, "handover": handover["handover"],
            "reserved": held}
