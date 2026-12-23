"""Supervised repair loop end-to-end tests in an isolated scratch vault (M6 / Track D D3)."""
from __future__ import annotations

import hashlib
import json
import sys
from types import ModuleType

import pytest

from resource_librarian import promote, repair, tools, workflows  # noqa: F401
from resource_librarian.checkpoints import CheckpointStore
from resource_librarian.index import Index, IndexService
from resource_librarian.registry import REGISTRY, Context
from resource_librarian.role_routes import RoleRouteBinding, RoleRouteStore
from resource_librarian.staging import StagingStore
from resource_librarian.tickets import TicketStore

from conftest import add_source


def _person(vault, **extras):
    return Context(tier="curate", vault=vault, extras={"caller_kind": "person", **extras})


def _agent(vault, **extras):
    return Context(tier="contribute", vault=vault, extras=extras)


def _tier_a_oracle(payload):
    return {"verdict": "pass" if payload["tier_a"]["ok"] else "fail",
            "reason": "explicit deterministic test reviewer", "model": payload["oracle_model"]}


class _TierAOracleEndpoint:
    """Zero-cost stand-in for the configured Oracle endpoint in tests."""
    def complete(self, payload, _repair=""):
        evidence = json.loads(payload["user"].split("Evidence:\n", 1)[1])
        return json.dumps({"verdict": "pass" if evidence["tier_a"]["ok"] else "fail",
                           "reason": "explicit deterministic test reviewer"}), "qwen3.5-397b-a17b"


@pytest.fixture
def svc(vault):
    service = IndexService(vault)
    try:
        yield service
    finally:
        service.close()


def _assign_roles(vault, *, repair_model="deepseek-ai/DeepSeek-V4-Pro",
                  oracle_model="Qwen/Qwen3.5-397B-A17B"):
    rows = RoleRouteStore(vault).raw()
    if repair_model:
        rows["repair"] = RoleRouteBinding(
            role="repair", host_id="preset-deepinfra", model_id=repair_model,
            protocol="openai_chat", source="explicit",
        )
    if oracle_model:
        rows["oracle"] = RoleRouteBinding(
            role="oracle", host_id="preset-deepinfra", model_id=oracle_model,
            protocol="openai_chat", source="explicit",
        )
    RoleRouteStore(vault).save(rows)


def _approve_ticket(vault, ticket):
    remedy = repair.match_remedy(ticket)
    manifest = repair.assess_blast_radius(vault, remedy)["manifest"]
    scope = f"remedy:{remedy['id']}:{ticket['id']}:{manifest['digest']}"
    checkpoints = CheckpointStore(vault)
    cp = checkpoints.ensure(
        "operation_recovery", scope,
        evidence={"ticket_id": ticket["id"], "remedy_id": remedy["id"],
                  "workflow": remedy["workflow"], "manifest_digest": manifest["digest"],
                  "changes": manifest["rollup"]["changes"]},
        choices=["approve", "decline"], requester="doctor",
    )
    checkpoints.resolve(cp["id"], "approve")
    return cp["id"]


def _change_checkpoint_evidence(vault, checkpoint_id, key, value):
    path = CheckpointStore(vault).path
    data = json.loads(path.read_text(encoding="utf-8"))
    for row in data["checkpoints"]:
        if row["id"] == checkpoint_id:
            row["evidence"][key] = value
            break
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _seed_linked_source(vault, name="Indexed Note", bottom="Deterministic AST graph indexing for Python modules."):
    note_path = add_source(vault.root, name, bottom, solves="Tracks module symbol boundaries cleanly.")
    master = vault.root / "Indexes" / "Master Index.md"
    master.write_text(master.read_text(encoding="utf-8") + f"\n- [[{name}]]\n", encoding="utf-8")
    idx = Index(vault)
    try:
        idx.rebuild()
    finally:
        idx.close()
    return note_path


def test_r5_supervised_repair_loop_end_to_end_in_scratch_vault(vault, svc):
    """Seed defect -> separate Oracle fails -> Owner-approved R5 runs -> separate Oracle passes -> closed."""
    _assign_roles(vault)
    note_path = _seed_linked_source(vault, name="Repair Target Note")
    before_bytes = note_path.read_bytes()
    before_sha = hashlib.sha256(before_bytes).hexdigest()

    # Seed findability defect: remove note row from derived index without touching the note file.
    idx = Index(vault)
    try:
        idx.conn.execute("DELETE FROM note WHERE name = ?", ("Repair Target Note",))
        idx.conn.commit()
    finally:
        idx.close()

    ticket = TicketStore(vault).ensure(
        "mapped_shortfall",
        "findability:Repair Target Note",
        summary="Repair Target Note is not findable in search",
        evidence={"note": "Repair Target Note"},
        opened_by="acceptance",
    )

    mcp_ctx = _agent(vault, caller_kind="mcp", caller="mcp", index_service=svc)

    # Without Owner approval, supervised run holds and leaves ticket open + index unrepaired.
    hold = REGISTRY.call("repair_ticket", {"ticket_id": ticket["id"]}, mcp_ctx)
    assert hold["status"] == "awaiting_owner_approval"
    assert hold["ticket_status"] == "open"
    cp_id = hold["authority"]["checkpoint"]["id"]
    assert TicketStore(vault).get(ticket["id"])["status"] == "open"

    # Simulate Owner approving the pending operation_recovery checkpoint.
    CheckpointStore(vault).resolve(cp_id, "approve")

    oracle_calls = []

    def separate_oracle(payload):
        oracle_calls.append(payload)
        assert payload["oracle_model"] != payload["worker_model"]
        assert payload["oracle_model"] == "qwen3.5-397b-a17b"
        assert payload["worker_model"] == "deepseek-v4-pro"
        return {
            "verdict": "pass" if payload["tier_a"]["ok"] else "fail",
            "reason": f"phase={payload['phase']} ok={payload['tier_a']['ok']}",
            "model": payload["oracle_model"],
        }

    result = repair.run_ticket_repair(
        mcp_ctx,
        ticket["id"],
        oracle_judge=separate_oracle,
    )

    assert result["status"] == "repaired_and_closed"
    assert result["ticket_status"] == "closed"
    assert [c["phase"] for c in oracle_calls] == ["pre", "post"]
    assert result["pre_check"]["ok"] is False
    assert "the note is not in the index" in result["pre_check"]["tier_a"]["missed"]
    assert result["post_check"]["ok"] is True
    assert result["post_check"]["tier_a"]["missed"] == []
    assert result["post_check"]["tier_b"]["verdict"] == "pass"

    # Note was never modified by the remedy.
    assert note_path.read_bytes() == before_bytes
    assert hashlib.sha256(note_path.read_bytes()).hexdigest() == before_sha

    closed = TicketStore(vault).get(ticket["id"])
    assert closed["status"] == "closed"
    assert closed["history"][-1]["event"] == "closed"
    assert closed["history"][-1]["by"] == "oracle"
    assert any(h["by"] == "repair" for h in closed["history"])


def test_r5_resolves_item_id_scope_from_staging_decide(vault):
    """Tickets opened by tools/staging.py use findability:<item_id> and evidence={'item': item_id}."""
    _assign_roles(vault)
    _seed_linked_source(vault, name="Staged Repair Note")
    StagingStore(vault).add({
        "id": "src-99",
        "kind": "source",
        "name": "Staged Repair Note",
        "status": "accepted",
        "accepted_to": "Sources/repository/Staged Repair Note.md",
    })
    idx = Index(vault)
    try:
        idx.conn.execute("DELETE FROM note WHERE name = ?", ("Staged Repair Note",))
        idx.conn.commit()
    finally:
        idx.close()

    ticket = TicketStore(vault).ensure(
        "mapped_shortfall",
        "findability:src-99",
        summary="src-99 was accepted but is not findable in search",
        evidence={"item": "src-99"},
        opened_by="acceptance",
    )
    _approve_ticket(vault, ticket)
    out = REGISTRY.call("repair_ticket", {"ticket_id": ticket["id"]},
                        _agent(vault, oracle=_TierAOracleEndpoint()))
    assert out["status"] == "repaired_and_closed"
    assert TicketStore(vault).get(ticket["id"])["status"] == "closed"


def test_failed_recheck_does_not_close_ticket_and_shows_compensation(vault):
    """When post-repair separate Oracle check fails, ticket stays OPEN and compensation is shown, never run."""
    _assign_roles(vault)
    # Seed a note with NO inbound Master Index or Topic link: reindex cannot fabricate a link!
    note_path = add_source(
        vault.root,
        "Unlinked Source Note",
        "Independent capability note without any inbound index link.",
    )
    before_bytes = note_path.read_bytes()
    idx = Index(vault)
    try:
        idx.rebuild()
    finally:
        idx.close()

    ticket = TicketStore(vault).ensure(
        "mapped_shortfall",
        "findability:Unlinked Source Note",
        evidence={"note": "Unlinked Source Note"},
        opened_by="oracle",
    )
    _approve_ticket(vault, ticket)
    out = repair.run_ticket_repair(_agent(vault), ticket["id"], oracle_judge=_tier_a_oracle)
    assert out["status"] == "recheck_failed"
    assert out["ticket_status"] == "open"
    assert out["auto_rollback"] is False
    assert "derived and disposable" in out["compensation"]
    assert "no index note links to it" in out["post_check"]["tier_a"]["missed"]
    assert note_path.read_bytes() == before_bytes

    still_open = TicketStore(vault).get(ticket["id"])
    assert still_open["status"] == "open"
    assert still_open["owner"] == "owner"
    assert out["escalation_ticket"]["class"] == "recheck_failed"
    assert out["escalation_ticket"]["owner"] == "owner"


def test_failed_tier_b_oracle_rejection_keeps_ticket_open(vault):
    _assign_roles(vault)
    _seed_linked_source(vault, name="Tier B Rejected Note")
    idx = Index(vault)
    try:
        idx.conn.execute("DELETE FROM note WHERE name = ?", ("Tier B Rejected Note",))
        idx.conn.commit()
    finally:
        idx.close()

    ticket = TicketStore(vault).ensure(
        "mapped_shortfall",
        "findability:Tier B Rejected Note",
        evidence={"note": "Tier B Rejected Note"},
    )

    def rejecting_oracle(payload):
        if payload["phase"] == "post":
            return {"verdict": "fail", "reason": "oracle rejected search ranking", "model": payload["oracle_model"]}
        return {"verdict": "pass", "reason": "pre", "model": payload["oracle_model"]}

    _approve_ticket(vault, ticket)
    out = repair.run_ticket_repair(_agent(vault), ticket["id"], oracle_judge=rejecting_oracle)
    assert out["status"] == "recheck_failed"
    assert out["ticket_status"] == "open"
    assert TicketStore(vault).get(ticket["id"])["status"] == "open"


def test_oracle_collision_or_unassigned_fails_closed(vault):
    # Collision: same model on repair and oracle.
    _assign_roles(vault, repair_model="zai-org/GLM-5.3", oracle_model="other-host/glm-5.3")
    _seed_linked_source(vault, name="Collision Note")
    ticket = TicketStore(vault).ensure(
        "mapped_shortfall", "findability:Collision Note", evidence={"note": "Collision Note"},
    )
    _approve_ticket(vault, ticket)
    out = repair.run_ticket_repair(_agent(vault), ticket["id"], oracle_judge=_tier_a_oracle)
    assert out["status"] == "oracle_unavailable"
    assert out["ticket_status"] == "open"
    assert out["escalation_ticket"]["class"] == "oracle_unavailable"
    assert TicketStore(vault).get(ticket["id"])["status"] == "open"


def test_production_oracle_endpoint_is_invoked_and_required_for_closure(vault):
    _assign_roles(vault)
    _seed_linked_source(vault, name="Live Oracle Endpoint Note")
    idx = Index(vault)
    try:
        idx.conn.execute("DELETE FROM note WHERE name = ?", ("Live Oracle Endpoint Note",))
        idx.conn.commit()
    finally:
        idx.close()
    ticket = TicketStore(vault).ensure(
        "mapped_shortfall", "findability:Live Oracle Endpoint Note",
        evidence={"note": "Live Oracle Endpoint Note"},
    )
    _approve_ticket(vault, ticket)

    class OracleEndpoint:
        def __init__(self):
            self.payloads = []

        def complete(self, payload, _repair=""):
            self.payloads.append(payload)
            assert payload["task"] == "repair_oracle_check"
            evidence = json.loads(payload["user"].split("Evidence:\n", 1)[1])
            return json.dumps({"verdict": "pass" if evidence["tier_a"]["ok"] else "fail",
                               "reason": "independent endpoint check"}), "qwen3.5-397b-a17b"

    oracle = OracleEndpoint()
    ctx = _agent(vault, oracle=oracle)
    out = repair.run_ticket_repair(ctx, ticket["id"])
    assert out["status"] == "repaired_and_closed"
    assert len(oracle.payloads) == 2
    assert [json.loads(p["user"].split("Evidence:\n", 1)[1])["phase"]
            for p in oracle.payloads] == ["pre", "post"]
    assert out["pre_check"]["tier_b"]["mode"] == "oracle_endpoint"
    assert out["post_check"]["tier_b"]["mode"] == "oracle_endpoint"


def test_missing_live_oracle_endpoint_does_not_substitute_tier_a(vault):
    _assign_roles(vault)
    _seed_linked_source(vault, name="Missing Oracle Endpoint Note")
    idx = Index(vault)
    try:
        idx.conn.execute("DELETE FROM note WHERE name = ?", ("Missing Oracle Endpoint Note",))
        idx.conn.commit()
    finally:
        idx.close()
    ticket = TicketStore(vault).ensure(
        "mapped_shortfall", "findability:Missing Oracle Endpoint Note",
        evidence={"note": "Missing Oracle Endpoint Note"},
    )
    _approve_ticket(vault, ticket)
    out = repair.run_ticket_repair(_agent(vault), ticket["id"])
    assert out["status"] == "oracle_unavailable"
    assert out["ticket_status"] == "open"
    assert out["escalation_ticket"]["class"] == "oracle_unavailable"
    assert TicketStore(vault).get(ticket["id"])["status"] == "open"


def test_supervised_remedy_installation_gated_on_owner_approval(vault):
    yaml_text = """workflow: custom-reindex
purpose: custom index refresh remedy
inputs:
  rebuild: {type: boolean, default: false}
steps:
  - id: reindex
    action: index
    args: {rebuild: {from: inputs.rebuild}}
outputs:
  rebuilt: {from: steps.reindex.rebuilt}
"""
    forged = REGISTRY.call(
        "repair_install_remedy", {"yaml_text": yaml_text, "owner_approved": True}, _agent(vault),
    )
    assert "error" in forged
    assert not (vault.librarian / "workflows" / "custom-reindex.yaml").exists()

    # Agent save stays unaccepted and creates an operation_recovery checkpoint.
    pending = REGISTRY.call("repair_install_remedy", {"yaml_text": yaml_text}, _agent(vault))
    assert pending["installed"] is True
    assert pending["accepted"] is False
    assert pending["status"] == "awaiting_owner_approval"
    assert workflows.Library(vault).is_accepted(workflows.Library(vault).get("custom-reindex")) is False

    # Unaccepted workflow fails blast-radius/acceptance gate.
    assessment = repair.assess_blast_radius(vault, {"id": "custom", "workflow": "custom-reindex", "mandate": {}})
    assert assessment["within_radius"] is False
    assert any("not accepted" in v for v in assessment["violations"])

    # Simulate Owner approving installation checkpoint, then install completes as accepted.
    CheckpointStore(vault).resolve(pending["checkpoint"]["id"], "approve")
    accepted = REGISTRY.call("repair_install_remedy", {"yaml_text": yaml_text}, _agent(vault))
    assert accepted["accepted"] is True
    assert accepted["status"] == "accepted"
    assert workflows.Library(vault).is_accepted(workflows.Library(vault).get("custom-reindex")) is True


def test_outside_blast_radius_escalates_to_owner_without_running(vault):
    _assign_roles(vault)
    _seed_linked_source(vault, name="Radius Note")
    ticket = TicketStore(vault).ensure(
        "mapped_shortfall", "findability:Radius Note", evidence={"note": "Radius Note"},
    )
    out = REGISTRY.call(
        "repair_ticket",
        {"ticket_id": ticket["id"], "mandate": {"changes": ["staging"]}},
        _agent(vault),
    )
    assert out["status"] == "outside_radius"
    assert out["ticket_status"] == "open"
    assert out["escalation_ticket"]["class"] == "radius_exceeds_mandate"
    assert TicketStore(vault).get(ticket["id"])["owner"] == "owner"


def test_unmapped_failure_drafts_only_and_never_installs_or_runs(vault):
    ticket = TicketStore(vault).ensure("unmapped_failure", "batch:unknown-shape", summary="unmapped defect")
    draft = """workflow: draft-unmapped-check
purpose: read-only draft for unmapped defect
steps:
  - id: check
    action: index_status
"""
    out = repair.run_ticket_repair(_agent(vault), ticket["id"], draft_yaml=draft)
    assert out["status"] == "unmapped"
    assert out["installed"] is False
    assert out["executed"] is False
    assert out["ticket_status"] == "open"
    lib = workflows.Library(vault)
    assert lib.is_accepted(lib.get("draft-unmapped-check")) is False
    assert TicketStore(vault).get(ticket["id"])["owner"] == "lead"


def test_internal_doctor_failure_raises_critical_ticket(vault, monkeypatch):
    _assign_roles(vault)
    _seed_linked_source(vault, name="Critical Fault Note")
    ticket = TicketStore(vault).ensure(
        "mapped_shortfall", "findability:Critical Fault Note", evidence={"note": "Critical Fault Note"},
    )

    def boom(*_args, **_kwargs):
        raise RuntimeError("simulated internal doctor crash")

    monkeypatch.setattr(repair.workflows.Runner, "start", boom)
    _approve_ticket(vault, ticket)
    out = repair.run_ticket_repair(_agent(vault), ticket["id"], oracle_judge=_tier_a_oracle)
    assert out["status"] == "critical_error"
    assert out["ticket_status"] == "open"
    assert out["critical_ticket"]["class"] == "critical"
    assert out["critical_ticket"]["owner"] == "owner"
    assert TicketStore(vault).get(ticket["id"])["status"] == "open"


def test_caller_cannot_forge_commission_to_run_repair(vault):
    _assign_roles(vault)
    _seed_linked_source(vault, name="Commissioned Note")
    idx = Index(vault)
    try:
        idx.conn.execute("DELETE FROM note WHERE name = ?", ("Commissioned Note",))
        idx.conn.commit()
    finally:
        idx.close()

    ticket = TicketStore(vault).ensure(
        "mapped_shortfall", "findability:Commissioned Note", evidence={"note": "Commissioned Note"},
    )
    forged_values = (
        {"owner_approved": True},
        {"commission": {
            "commissioned_by": "tier0", "scope": "findability:",
            "granted_decisions": ["run_mapped_remedy"], "allowed_changes": ["indexes"],
            "allowed_remedies": ["R5"],
        }},
    )
    for forged in forged_values:
        out = REGISTRY.call("repair_ticket", {"ticket_id": ticket["id"], **forged}, _agent(vault))
        assert out.get("status") != "repaired_and_closed"
        assert "error" in out or out.get("status") == "awaiting_owner_approval"
    assert TicketStore(vault).get(ticket["id"])["status"] == "open"


def test_approved_checkpoint_evidence_must_match_ticket_and_manifest(vault):
    _assign_roles(vault)
    _seed_linked_source(vault, name="Checkpoint Binding Note")
    ticket = TicketStore(vault).ensure(
        "mapped_shortfall", "findability:Checkpoint Binding Note",
        evidence={"note": "Checkpoint Binding Note"},
    )
    checkpoint_id = _approve_ticket(vault, ticket)
    _change_checkpoint_evidence(vault, checkpoint_id, "ticket_id", "different-ticket")
    out = repair.run_ticket_repair(_agent(vault), ticket["id"])
    assert out["status"] == "owner_checkpoint_mismatch"
    assert out["ticket_status"] == "open"
    assert TicketStore(vault).get(ticket["id"])["status"] == "open"


def test_track_c_commission_adapter_uses_core_store_and_exact_scope(vault, monkeypatch):
    _assign_roles(vault)
    note_path = _seed_linked_source(vault, name="Core Commission Note")
    idx = Index(vault)
    try:
        idx.conn.execute("DELETE FROM note WHERE name = ?", ("Core Commission Note",))
        idx.conn.commit()
    finally:
        idx.close()
    ticket = TicketStore(vault).ensure(
        "mapped_shortfall", "findability:Core Commission Note",
        evidence={"note": "Core Commission Note"},
    )
    remedy = repair.match_remedy(ticket)
    manifest = repair.assess_blast_radius(vault, remedy)["manifest"]
    seen = {}
    consumed = []

    class StubCommissionStore:
        def __init__(self, _vault):
            pass

        def authorize(self, ctx, **kwargs):
            seen.update(kwargs)
            assert ctx.extras["commission_id"] == "cmt_" + "a" * 64
            return {"manifest_digest": manifest["digest"], "steps_used": 0,
                    "commission_ref": "a" * 16}

        def consume(self, commission_id, **kwargs):
            consumed.append((commission_id, kwargs))

    module = ModuleType("resource_librarian.commissions")
    module.CommissionStore = StubCommissionStore
    module.process_manifest_digest = lambda *_: manifest["digest"]
    monkeypatch.setitem(sys.modules, "resource_librarian.commissions", module)
    ctx = _agent(vault, commission_id="cmt_" + "a" * 64, session="session-1")

    out = repair.resolve_authority(vault, ctx, ticket, remedy, manifest,
                                   note_name="Core Commission Note", note_path=note_path)

    inputs = {"workflow_inputs": dict(remedy.get("workflow_inputs") or {}),
              "ticket_id": ticket["id"], "note": "Core Commission Note"}
    expected_inputs_digest = hashlib.sha256(json.dumps(
        inputs, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")).hexdigest()
    assert seen == {
        "decision": "repair_ticket", "tool": "repair_ticket",
        "process": remedy["workflow"], "inputs_digest": expected_inputs_digest,
        "folder_root": str(note_path.parent),
    }
    assert consumed == []  # Registry owns commission step reservation
    assert out["authorized"] is True
    assert out["mode"] == "commission"


def test_commission_manifest_mismatch_fails_closed(vault, monkeypatch):
    _assign_roles(vault)
    _seed_linked_source(vault, name="Wrong Commission Manifest")
    ticket = TicketStore(vault).ensure(
        "mapped_shortfall", "findability:Wrong Commission Manifest",
        evidence={"note": "Wrong Commission Manifest"},
    )

    class WrongManifestStore:
        def __init__(self, _vault):
            pass

        def authorize(self, _ctx, **_kwargs):
            return {"manifest_digest": "wrong"}

        def consume(self, *_args, **_kwargs):
            pytest.fail("a mismatched commission must not consume steps")

    module = ModuleType("resource_librarian.commissions")
    module.CommissionStore = WrongManifestStore
    module.process_manifest_digest = lambda *_: "expected"
    monkeypatch.setitem(sys.modules, "resource_librarian.commissions", module)
    out = repair.run_ticket_repair(
        _agent(vault, commission_id="cmt_" + "b" * 64), ticket["id"],
    )
    assert out["status"] == "commission_refused"
    assert out["ticket_status"] == "open"
    assert TicketStore(vault).get(ticket["id"])["status"] == "open"


def test_existing_doctor_install_check_remains_intact(vault):
    out = REGISTRY.call("doctor", {}, _agent(vault))
    assert "ok" in out and "checks" in out
    assert any(c["name"] == "vault" for c in out["checks"])


@pytest.mark.parametrize("wrong_ticket", [False, True])
def test_real_registered_commission_repairs_with_one_admission_step(vault, svc, wrong_ticket):
    from datetime import datetime, timedelta, timezone
    from resource_librarian.commissions import CommissionStore
    _assign_roles(vault)
    note_path = _seed_linked_source(vault, name="Real Commission Note")
    ticket = TicketStore(vault).ensure("mapped_shortfall", "findability:Real Commission Note",
                                      evidence={"note": "Real Commission Note"})
    remedy = repair.match_remedy(ticket)
    inputs = {"workflow_inputs": dict(remedy.get("workflow_inputs") or {}),
              "ticket_id": ticket["id"], "note": "Real Commission Note"}
    person = Context(tier="curate", vault=vault, extras={"caller_kind": "person"})
    grant = REGISTRY.call("grant_commission", {
        "process": remedy["workflow"], "inputs": inputs,
        "permitted_decisions": ["repair_ticket"],
        "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        "step_budget": 4, "spend_ceiling_usd": 0.0, "folder_root": str(note_path.parent)}, person)
    assert "commission_id" in grant, grant
    assert "repair_ticket" in grant["allowed_tools"]
    idx = Index(vault)
    try:
        idx.conn.execute("DELETE FROM note WHERE name=?", ("Real Commission Note",))
        idx.conn.commit()
    finally:
        idx.close()
    ctx = Context(tier="contribute", vault=vault, extras={"caller_kind": "mcp",
                  "commission_id": grant["commission_id"], "index_service": svc,
                  "oracle": _TierAOracleEndpoint()})
    # A real session is required for the capability's first binding.
    opened = REGISTRY.call("open_session", {"purpose": "apply"}, person)
    ctx.session = opened["session"]["session"] if isinstance(opened.get("session"), dict) else opened["session"]
    if wrong_ticket:
        other = TicketStore(vault).ensure("mapped_shortfall", "findability:Other Real Ticket",
                                          evidence={"note": "Real Commission Note"})
        out = REGISTRY.call("repair_ticket", {"ticket_id": other["id"]}, ctx)
        assert out.get("status") == "commission_refused", out
        assert TicketStore(vault).get(other["id"])["status"] == "open"
        assert CommissionStore(vault).list()[0]["steps_used"] == 1
        return
    out = REGISTRY.call("repair_ticket", {"ticket_id": ticket["id"]}, ctx)
    assert out.get("status") == "repaired_and_closed", out
    assert CommissionStore(vault).list()[0]["steps_used"] == 2  # repair + declared index action
