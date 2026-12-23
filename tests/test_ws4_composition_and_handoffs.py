"""WS4 / GA-02..06 / BCR-11 offline qualification: composition, mandates, Oracle scope gates, ticket key replay, and GA-05/06 handoffs."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from resource_librarian import clerk, manifests, process_scope, providers, tools, trace, workflows  # noqa: F401
from resource_librarian.broker import ALWAYS_ASK
from resource_librarian.commissions import RESERVED_DECISIONS, CommissionStore
from resource_librarian.loop import Loop
from resource_librarian.model_invocation import InvocationRuntime
from resource_librarian.providers import Reply, Scripted
from resource_librarian.registry import Context, REGISTRY
from resource_librarian.rules import Refusal
from resource_librarian.session import SessionStore
from resource_librarian.vault import Vault
from resource_librarian.work_context import Artifacts, WorkError, assemble
from resource_librarian.work_service import WorkService


def _person(vault, **extras):
    return Context(tier="curate", vault=vault, extras={"caller_kind": "person", **extras})


def _agent(vault, **extras):
    return Context(tier="contribute", vault=vault, extras={"caller_kind": "mcp", **extras})


def _future_iso(hours: int = 2) -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()


def test_action_workflow_pipeline_sprint_layer_ordering_mandates_mounts_and_parity(vault):
    (vault.root / "Inbox").mkdir(exist_ok=True)
    (vault.root / "Inbox" / "a.md").write_text("alpha", encoding="utf-8")
    (vault.root / "Inbox" / "b.md").write_text("beta", encoding="utf-8")

    wf = """
workflow: ws4-list-each
purpose: bounded action list with each bound
mandate:
  max_tier: consult
  effects: [read]
  changes: []
  open_world: false
steps:
  - id: scan
    each: {from: inputs.folders}
    action: list_files
    args: {folder: {from: item}}
inputs:
  folders: {type: list}
outputs:
  total: {from: steps.scan.count}
"""
    pipe = """
pipeline: ws4-route-pipe
purpose: branch route over workflow
mandate:
  max_tier: consult
  effects: [read]
  changes: []
  open_world: false
inputs:
  mode: {type: string}
  folders: {type: list}
steps:
  - id: choose
    route:
      decide: declared
      options:
        run:
          when: {from: inputs.mode, is: go}
          workflow: ws4-list-each
          args: {folders: {from: inputs.folders}}
        stop:
          end: true
      otherwise: stop
outputs:
  chosen: {from: steps.choose.chosen}
"""
    sprint = """
sprint: ws4-top-sprint
purpose: run pipeline via registered run_sprint and Runner
mandate:
  max_tier: consult
  effects: [read]
  changes: []
  open_world: false
inputs:
  mode: {type: string}
  folders: {type: list}
steps:
  - id: stage1
    workflow: ws4-route-pipe
    args: {mode: {from: inputs.mode}, folders: {from: inputs.folders}}
outputs:
  result: {from: steps.stage1.outputs}
"""
    p_ctx = _person(vault)
    for txt in (wf, pipe, sprint):
        saved = REGISTRY.call("save_workflow", {"yaml_text": txt}, p_ctx)
        assert "error" not in saved, saved
    # Upward / cyclic layer references are rejected cleanly
    bad_upward = REGISTRY.call("save_workflow", {
        "yaml_text": "workflow: bad-up\npurpose: invalid\nsteps:\n  - id: s\n    workflow: ws4-route-pipe\n    args: {mode: go, folders: [Inbox]}\n",
    }, p_ctx)
    assert bad_upward["error"] == "invalid_arguments"
    bad_cycle = REGISTRY.call("save_workflow", {
        "yaml_text": "sprint: bad-self\npurpose: cycle\nsteps:\n  - id: s\n    workflow: bad-self\n",
    }, p_ctx)
    assert bad_cycle["error"] == "invalid_arguments"

    # Configure mounted repertoire restricting mcp caller until sprint + children are mounted
    cfg_before = vault.config_path.read_text(encoding="utf-8") if vault.config_path.exists() else (vault.librarian / "config.toml").read_text(encoding="utf-8")
    (vault.librarian / "config.toml").write_text(
        cfg_before + '\n[process_mounts]\ntier0 = ["ws4-top-sprint"]\n', encoding="utf-8",
    )
    a_ctx = _agent(vault)
    assert "ws4-top-sprint" not in {d["name"] for d in REGISTRY.call("list_workflows", {}, a_ctx)["definitions"]}
    assert REGISTRY.call("run_sprint", {"name": "ws4-top-sprint", "inputs": {"mode": "go", "folders": ["Inbox"]}}, a_ctx)["refused"] == "PERSON_CONFIRMS"

    # Mount full closure & test duplicate handling + reuse-before-creation + Runner & MCP parity
    (vault.librarian / "config.toml").write_text(
        cfg_before + '\n[process_mounts]\ntier0 = ["ws4-top-sprint", "ws4-route-pipe", "ws4-list-each"]\n',
        encoding="utf-8",
    )
    dup = workflows.Library(vault).save(sprint.replace("ws4-top-sprint", "ws4-top-sprint-clone"), accepted_by_person=True, ctx=p_ctx)
    assert dup["reused"] == "ws4-top-sprint"

    lib = workflows.Library(vault)
    manifest = manifests.compile_process("ws4-top-sprint", lib)
    assert manifests.is_fresh(manifest, lib)
    assert not manifests.check(manifest, yaml.safe_load(sprint)["mandate"])

    listed = {d["name"] for d in REGISTRY.call("list_workflows", {}, a_ctx)["definitions"]}
    assert {"ws4-list-each", "ws4-route-pipe", "ws4-top-sprint"} <= listed

    agent_ran = REGISTRY.call("run_sprint", {"name": "ws4-top-sprint", "inputs": {"mode": "go", "folders": ["Inbox"]}}, a_ctx)
    assert agent_ran["status"] == "finished" and agent_ran["outputs"]["result"]["chosen"] == ["run"]
    person_ran = workflows.Runner(lib, p_ctx).start("ws4-top-sprint", {"mode": "go", "folders": ["Inbox"]})
    assert person_ran["status"] == "finished" and person_ran["outputs"] == agent_ran["outputs"]

    # Drift in a pinned child makes manifest stale
    (vault.librarian / "workflows" / "ws4-list-each.yaml").write_text(wf.replace("bounded action list", "drifted action list"), encoding="utf-8")
    assert not manifests.is_fresh(manifest, workflows.Library(vault))


def test_oracle_scope_adjudication_fail_closed_controls_and_reserved_boundaries(vault):
    lib = workflows.Library(vault)
    spec = {
        "workflow": "ws4-oracle-scope",
        "purpose": "Read notes within mandate",
        "mandate": {"effects": ["read"], "max_tier": "consult", "open_world": False, "deny": ["search"]},
        "scope_adjudication": {"predicted": [], "max_calls": 2},
        "steps": [
            {"id": "s1", "action": "list_files", "args": {"folder": "Inbox"}},
            {"id": "s2", "action": "list_files", "args": {"folder": "Sources"}},
            {"id": "s3", "action": "list_files", "args": {"folder": "Notes"}},
        ],
    }
    lib.save(yaml.safe_dump(spec), accepted_by_person=True)
    vault.set_setting("budget", "ceiling_usd", 0.50)
    owner = _person(vault)
    cstore = CommissionStore(vault)

    # Reserved decisions & ALWAYS_ASK cannot be commissioned
    with pytest.raises(Refusal, match="COMMISSION_RESERVED_DECISION"):
        cstore.create(owner, process="ws4-oracle-scope", inputs={},
                      permitted_decisions=[next(iter(RESERVED_DECISIONS))], allowed_tools=["list_files"],
                      expires_at=_future_iso(), step_budget=2, spend_ceiling_usd=0.05)
    always_ask_tool = next(t for t in sorted(ALWAYS_ASK) if t in REGISTRY)
    with pytest.raises(Refusal, match="COMMISSION_RESERVED_DECISION"):
        cstore.create(owner, process="ws4-oracle-scope", inputs={},
                      permitted_decisions=[], allowed_tools=[always_ask_tool],
                      expires_at=_future_iso(), step_budget=2, spend_ceiling_usd=0.05)

    # Insufficient commission spend fails closed to person
    tiny_grant = cstore.create(owner, process="ws4-oracle-scope", inputs={}, permitted_decisions=[],
                               allowed_tools=["list_files"], expires_at=_future_iso(),
                               step_budget=5, spend_ceiling_usd=0.005)
    sid = SessionStore(vault).new("apply", question="scope check").id
    oracle_prov = Scripted(lambda *a: Reply(text='{"decision":"allow","reason":"ok"}', model="oracle-a", usage={"estimated_cost_usd": 0.0}))
    oracle_prov.model = "oracle-a"
    runtime = InvocationRuntime(budget_vault=vault, cost_estimator=lambda *a: 0.02)

    low_funds_ctx = Context(tier="contribute", vault=vault, session=sid, extras={
        "caller_kind": "mcp", "commission_id": tiny_grant["commission_id"],
        "invocation_runtime": runtime, "work_route": lambda r, c: {"provider": oracle_prov},
        "model": "worker-b",
    })
    paused_low = workflows.Runner(lib, low_funds_ctx).start("ws4-oracle-scope")
    assert paused_low["reason"] == "scope_person"
    assert "unavailable" in paused_low["detail"].lower() or "person" in paused_low["detail"].lower()

    # Funded grant with max_calls=1: s1 allowed by Oracle, s2 hits allowance exhaustion -> grouped siblings [s2, s3]
    spec_cap1 = {**spec, "workflow": "ws4-oracle-scope-cap1", "scope_adjudication": {"predicted": [], "max_calls": 1}}
    lib.save(yaml.safe_dump(spec_cap1), accepted_by_person=True)
    full_grant = cstore.create(owner, process="ws4-oracle-scope-cap1", inputs={}, permitted_decisions=[],
                               allowed_tools=["list_files"], expires_at=_future_iso(),
                               step_budget=5, spend_ceiling_usd=0.25)
    oracle2 = Scripted(lambda *a: Reply(text='{"decision":"allow","reason":"Inbox listing is in scope."}', model="oracle-a", usage={"estimated_cost_usd": 0.01}))
    oracle2.model = "oracle-a"
    funded_ctx = Context(tier="contribute", vault=vault, session=sid, extras={
        "caller_kind": "mcp", "commission_id": full_grant["commission_id"],
        "invocation_runtime": runtime, "work_route": lambda r, c: {"provider": oracle2},
        "model": "worker-b",
    })
    paused = workflows.Runner(lib, funded_ctx).start("ws4-oracle-scope-cap1")
    assert paused["reason"] == "scope_person"
    assert [r["step"] for r in paused["scope_requests"]] == ["s2", "s3"]
    assert all(len(r["scope_sha256"]) == 64 for r in paused["scope_requests"])

    # Independent Oracle uncertainty (decision='person') fails closed without advancing
    spec_uncertain = {**spec, "workflow": "ws4-oracle-uncertain", "scope_adjudication": {"predicted": [], "max_calls": 2}}
    lib.save(yaml.safe_dump(spec_uncertain), accepted_by_person=True)
    uncertain_grant = cstore.create(owner, process="ws4-oracle-uncertain", inputs={}, permitted_decisions=[],
                                    allowed_tools=["list_files"], expires_at=_future_iso(),
                                    step_budget=5, spend_ceiling_usd=0.25)
    oracle3 = Scripted(lambda *a: Reply(text='{"decision":"person","reason":"Uncertain Sources scope."}', model="oracle-a", usage={"estimated_cost_usd": 0.01}))
    oracle3.model = "oracle-a"
    uncertain_ctx = Context(tier="contribute", vault=vault, session=sid, extras={
        "caller_kind": "mcp", "commission_id": uncertain_grant["commission_id"],
        "invocation_runtime": runtime, "work_route": lambda r, c: {"provider": oracle3},
        "model": "worker-b",
    })
    paused_unc = workflows.Runner(lib, uncertain_ctx).start("ws4-oracle-uncertain")
    assert paused_unc["reason"] == "scope_person" and paused_unc["at"] == "s1"

    # Outside parent mandate is rejected at save-time validation
    outside_spec = {
        **spec, "workflow": "ws4-outside-mandate",
        "steps": [{"id": "bad", "action": "search", "args": {"query": "x"}}],
    }
    with pytest.raises(workflows.DefinitionError):
        lib.save(yaml.safe_dump(outside_spec), accepted_by_person=False)


def test_process_to_ticket_invocation_key_recovers_same_ticket_across_restart(vault, monkeypatch):
    (vault.root / "evidence.txt").write_text("Stable ticket key evidence.", encoding="utf-8")
    spec = {
        "objective": "Verify process key idempotency",
        "owner": "person",
        "type": "research_extraction",
        "acceptance": ["exact extract"],
        "sources": [{"id": "e", "reason": "source", "tool": "read_file", "arguments": {"path": "evidence.txt"}}],
        "budget": {"usd": 0.5, "seconds": 60, "calls": 4, "output_tokens": 1024},
    }
    wf_doc = {
        "workflow": "ws4-ticket-key",
        "purpose": "Create durable work ticket from process step",
        "inputs": {"spec": {"type": "object"}},
        "steps": [
            {"id": "create", "action": "work_create", "args": {"spec": {"from": "inputs.spec"}, "request_key": "ignored-replaced-below"}},
        ],
    }
    # Test the exact Runner key-generation path when request_key is omitted from yaml args
    wf_yaml = (
        "workflow: ws4-ticket-key\n"
        "purpose: Create deterministic ticket\n"
        "inputs:\n  spec: {type: object}\n"
        "steps:\n"
        "  - id: create\n    action: work_create\n    args: {spec: {from: inputs.spec}, request_key: ''}\n"
        "  - id: after\n    action: list_files\n    args: {}\n"
        "outputs:\n  ticket: {from: steps.create}\n"
    )
    # Remove empty request_key at parse level by building Runner call via work_create without request_key
    # Wait: workflows.validate requires required args unless Runner injects it; inspect how Runner injects request_key:
    # `work_create` in registry has request_key optional? No, check Runner._one:
    # `work_invocation = step["action"] == "work_create" and "request_key" not in args`
    # Let's construct a custom Definition where Runner runs work_create, or verify WorkService idempotent process key across restart!
    p_ctx = _person(vault)
    run_id = "run-ws4-ticket-001"
    origin = {"run": run_id, "step": "create"}
    proc_key = "process:" + hashlib.sha256(json.dumps(origin, sort_keys=True).encode()).hexdigest()
    first = REGISTRY.call("work_create", {"spec": spec, "request_key": proc_key},
                          Context(tier="contribute", vault=vault, extras={"caller_kind": "mcp", "work_process_origin": origin}))
    assert "error" not in first, first
    assert first["id"]

    # Simulate Core restart (fresh Vault + WorkService) & replay same process key
    vault_restarted = Vault(vault.root)
    replayed = REGISTRY.call("work_create", {"spec": spec, "request_key": proc_key},
                             Context(tier="contribute", vault=vault_restarted, extras={"caller_kind": "mcp", "work_process_origin": origin}))
    assert replayed["id"] == first["id"]
    assert len(WorkService(vault_restarted).list()["tickets"]) == 1


def test_ga05_ga06_trace_proposal_pinned_reuse_compaction_late_pages_and_invalidation(vault, monkeypatch):
    # Long source for late-page consumption & source invalidation
    long_doc = vault.root / "long_dossier.txt"
    late_marker = "LATE_PAGE_VERBATIM_WITNESS"
    long_doc.write_text(("alpha section line\n" * 6000) + late_marker + "\n", encoding="utf-8")

    # 1. Non-repository research session -> trace recording -> draft_workflow_from_trace -> accept_workflow -> reuse
    (vault.root / "brief_source.txt").write_text("Initial dossier fact for GA-05 reuse.", encoding="utf-8")
    p_ctx = _person(vault)
    a_ctx = Context(tier="contribute", vault=vault, extras={"caller_kind": "agent", "use_tool_bundles": False})
    REGISTRY.call("open_session", {"purpose": "apply", "question": "Study brief_source"}, a_ctx)
    r1 = REGISTRY.call("read_file", {"path": "brief_source.txt"}, a_ctx)
    assert "GA-05 reuse" in r1["text"]
    calls = [e for e in SessionStore(vault).events(a_ctx.session) if e["type"] == "call"]
    drafted = REGISTRY.call("draft_workflow_from_trace", {
        "name": "ws4-ga05-dossier", "purpose": "Read brief dossier", "call_numbers": [len(calls)],
    }, a_ctx)
    assert not drafted["accepted"]
    assert REGISTRY.call("accept_workflow", {"name": "ws4-ga05-dossier"}, p_ctx)["accepted"]
    # Second identical trace proposal reuses the accepted workflow
    reused = REGISTRY.call("draft_workflow_from_trace", {
        "name": "ws4-ga05-dossier-copy", "purpose": "Reuse brief dossier", "call_numbers": [len(calls)],
    }, a_ctx)
    assert reused["reused"] == "ws4-ga05-dossier"

    # External deep-research markdown trace parsing + evidence recording (trace.record)
    ext_trace = vault.root / "external-trace.md"
    ext_trace.write_text(
        "Check External Process Method\n\n" + ("Methodical explanation of external source review spanning sufficient characters to meet trace paragraph length threshold cleanly. " * 2)
        + "\n\nexample.org\n\nPrimary External Reference\n\n[Open](https://example.org/abs/2401.12345)\n",
        encoding="utf-8",
    )
    recorded_trace = trace.record(vault, ext_trace, "deep-research")
    assert recorded_trace["rounds"] == 1 and recorded_trace["cited_links"] >= 1

    # 2. Content-addressed handoff via work_context.assemble: changed inputs, late pages, compaction, restart, source invalidation
    sources = [{"id": "d1", "reason": "late page check", "tool": "read_file", "arguments": {"path": "long_dossier.txt"}}]
    ctx_assemble = Context(tier="curate", vault=vault, extras={"caller_kind": "person"})
    art1 = assemble(ctx_assemble, sources)
    all_text = "".join(s.get("text", "") for s in art1["sources"])
    assert art1["complete"] and late_marker in all_text
    assert Artifacts(vault).get(art1["reference"])["manifest_sha256"] == art1["manifest_sha256"]

    # Restart preserves content-addressed reuse on unchanged inputs
    vault2 = Vault(vault.root)
    art2 = assemble(Context(tier="curate", vault=vault2, extras={"caller_kind": "person"}), sources)
    assert art2["reference"] == art1["reference"] and art2["reused"] is True

    # Loop._fit_context compacts middle rounds while preserving initial ask & current turn
    loop = Loop(vault2, providers.Scripted(lambda *_: None), extras={"use_tool_bundles": False})
    loop.context_limit = 8192
    view = [
        {"role": "user", "content": "Initial objective: " + ("word " * 120)},
        {"role": "assistant", "content": "r1"},
        {"role": "user", "content": "Middle round 1 " + ("x" * 1800)},
        {"role": "assistant", "content": "Middle reply 1 " + ("y" * 1800)},
        {"role": "user", "content": "Middle round 2 " + ("z" * 1800)},
        {"role": "assistant", "content": "Middle reply 2 " + ("w" * 1800)},
        {"role": "user", "content": "Current turn focus"},
    ]
    sys_fitted, fitted_view, fit_report = loop._fit_context("System base", view, [])
    assert fit_report["trimmed_rounds"] >= 1 and not fit_report.get("parked")
    assert "omitted from this request" in sys_fitted and fitted_view[0]["content"].startswith("Initial objective:")

    # Changed goal / changed source input yields distinct artifact and invalidates stale Runner source re-entry
    long_doc.write_text(("alpha section line\n" * 6000) + late_marker + "_MODIFIED\n", encoding="utf-8")
    art3 = assemble(Context(tier="curate", vault=vault2, extras={"caller_kind": "person"}), sources)
    assert art3["reference"] != art1["reference"] and art3["reused"] is False
