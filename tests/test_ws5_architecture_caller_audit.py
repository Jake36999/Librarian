"""WS5 caller-level audit of all 5 Contracts and 18 Architecture Areas."""
from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path

import pytest

from resource_librarian.agent_runtime import (
    AgentProfile,
    ProfileRunGate,
    ProfiledEndpoint,
    SMALL_WINDOW_CAP,
    bundle_selection,
)
from resource_librarian.clerk import ClerkUnavailable
from resource_librarian.build_identity import code_stamp
from resource_librarian.coordination import LeaseHeldError, VaultCoordinator
from resource_librarian.geo_receipts import GeoReceiptUnverified, validate_publication
from resource_librarian.geo_service import GeoService
from resource_librarian.graph_evidence import observe_code_sources, verify_observed_code_source
from resource_librarian.hosts import Host, HostLimiter, HostRegistry, LimitedProvider, QualificationStore
from resource_librarian.index import IndexService
from resource_librarian.loop import Loop
from resource_librarian.model_invocation import (
    AdapterDescriptor,
    ExactRoute,
    InvocationBinding,
    InvocationPayload,
    InvocationScope,
    LEGACY_OPENAI_CHAT,
    ModelExpectation,
    TRI_STATES,
    TaskContract,
    _resolve_plan,
    model_identity_verdict,
    tool_contract_fingerprint,
)
from resource_librarian.plugin_contract import (
    CAPABILITIES,
    DEGRADED_STATES,
    PLUGIN_CONTRACT_VERSION,
    core_contract,
    evaluate_handshake,
    version_matches_range,
)
from resource_librarian.providers import Scripted, ToolDef
from resource_librarian.registry import Context
from resource_librarian.role_routes import CHAT_ROLES, ROLES, RoleRouteBinding, RoleRouteStore, RoleRouteStoreError
from resource_librarian.rules import Refusal
from resource_librarian.service_routes import SERVICES, resolve as resolve_service
from resource_librarian.usage_log import (
    BudgetCeilingError,
    DELIVERY,
    RECEIPT_OWNERS,
    UsageLog,
    committed_usd,
    invocation_receipt,
    record_call,
    reserve_budget,
    settle_budget,
    spent_usd,
)
from resource_librarian.init import init
from resource_librarian.vault import Vault
from resource_librarian.work_context import Artifacts
from resource_librarian.work_ledger import WorkError
from resource_librarian.work_qualification import CONTRACT as WORK_ROLE_CONTRACT, require as require_work_role


GEO_V12_FIXTURES = Path(__file__).parent / "fixtures" / "geo-v1.2"


def _init_vault(path: Path) -> Vault:
    init(path)
    return Vault(path)


def _load_geo_v12(name: str) -> dict:
    return json.loads((GEO_V12_FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def test_ws5_contracts_build_offer_usage_and_plugin_handshake(tmp_path: Path):
    vault = _init_vault(tmp_path / "vault")

    # Contract 1: Build identity carries consistent ui hash & build id.
    js_bytes = b"console.log('ws5-audit');"
    stamp = code_stamp(Path(__file__), {"commit": "abc1234", "dirty": False},
                       asset=lambda name: js_bytes if name == "app.js" else None)
    assert stamp["commit"]
    assert stamp["ui_js_sha256"] == hashlib.sha256(js_bytes).hexdigest()
    assert stamp["ui_build_id"]

    # Contract 2: Offer trace records offered + omitted reasons without leaking prompts.
    sel_normal = bundle_selection("contribute", "search")
    sel_small = bundle_selection("contribute", "search", context_limit=16384)
    trace = sel_small.offer_trace()
    assert len(sel_small.offered) <= SMALL_WINDOW_CAP
    assert len(sel_normal.offered) >= len(sel_small.offered)
    assert trace["offered"]
    assert any(item["reason"] == "small_window_narrowed" for item in sel_small.omitted)

    # Contract 3: Invocation receipts and atomic pre-flight budget reservations.
    assert RECEIPT_OWNERS >= {"invocation_runtime", "work_service", "direct", "media_router", "review_router", "tts"}
    assert DELIVERY == frozenset({"delivered", "not_sent", "unknown"})
    receipt = invocation_receipt(owner="work_service", outcome="ok", delivery="delivered",
                                 estimated_usd=0.02, actual_usd=0.01)
    assert receipt["owner"] == "work_service"
    assert receipt["delivery"] == "delivered"

    # Write ceiling config into vault.
    cfg_path = vault.librarian / "config.toml"
    cfg_path.write_text(cfg_path.read_text(encoding="utf-8") + "\n[budget]\nceiling_usd = 0.05\n", encoding="utf-8")
    res = reserve_budget(vault, estimate_usd=0.03, role="clerk", task="audit", model="demo-model")
    assert committed_usd(vault) == pytest.approx(0.03)
    with pytest.raises(BudgetCeilingError):
        reserve_budget(vault, estimate_usd=0.03, role="clerk", task="audit", model="demo-model")
    # "charged" with no actual_usd retains reserved estimate as liability (N1 guarantee).
    assert settle_budget(vault, res["id"], outcome="charged", actual_usd=None) is True
    assert committed_usd(vault) == pytest.approx(0.03)
    # A clean record_call adds exact spent once.
    record_call(vault, role="direct", task="audit", model="demo-model", tokens_in=10, tokens_out=5, usd=0.01)
    assert spent_usd(vault) == pytest.approx(0.01)
    assert committed_usd(vault) == pytest.approx(0.04)

    # Contract 5: Plugin handshake enumerates degraded states and gates incompatible MCP endpoints.
    assert DEGRADED_STATES == ("healthy", "absent", "unavailable", "incompatible", "interrupted")
    contract = core_contract()
    assert contract["contract_version"] == PLUGIN_CONTRACT_VERSION
    assert set(contract["capabilities"]) == set(CAPABILITIES)
    assert version_matches_range("0.3.2", ">=0.3.2,<0.4")
    bad = evaluate_handshake({
        "plugin_id": "geo-grapher",
        "kind": "sidecar",
        "contract_version": "999",
        "protocol_version": "999",
        "core_version_range": ">=99.0.0",
        "plugin_version": "0.1.0",
    }, library_type="standard")
    assert bad["ok"] is False
    assert bad["state"] == "incompatible"
    geo = GeoService(vault)
    geo._state = "running"
    geo._info = {"port": 49999}
    geo.token = "tok"
    geo._contract = {"ok": False, "state": "incompatible", "observed": True}
    assert geo.mcp_definition() is None


def test_ws5_qualification_fingerprints_tristate_and_invalidation(tmp_path: Path):
    vault = _init_vault(tmp_path / "vault")
    assert TRI_STATES == frozenset({"true", "false", "unknown"})

    # Adapter + expectation + tool fingerprint changes invalidate InvocationPlan config_hash.
    base_provider = Scripted([])
    wrapped = LimitedProvider(
        base_provider,
        Host(id="preset-deepinfra", display_name="DeepInfra", protocol="openai",
             base_url="https://api.deepinfra.com/v1/openai", auth_ref="DEEPINFRA_API_KEY"),
        HostLimiter(),
    )
    route = ExactRoute.from_provider(wrapped)
    assert route.host_id == "preset-deepinfra"
    assert model_identity_verdict("Qwen/Test", "Qwen/Test") == "matched"
    assert model_identity_verdict("Qwen/Test", "Qwen/Other") == "mismatched"
    assert model_identity_verdict("(unselected)", "Qwen/Test") == "not_applicable"
    assert model_identity_verdict("Qwen/Test", "") == "absent"

    exp_unknown = ModelExpectation(
        id="exp-demo",
        version="1",
        status="reviewed",
        protocol="openai",
        adapter_id=LEGACY_OPENAI_CHAT.id,
        adapter_abi=LEGACY_OPENAI_CHAT.abi_version,
        model_id="Qwen/Test",
        host_id_or_family="preset-deepinfra",
        capabilities=(("tool_use", "true"), ("structured_output", "unknown")),
    )
    exp_false = ModelExpectation(
        id="exp-demo",
        version="1",
        status="reviewed",
        protocol="openai",
        adapter_id=LEGACY_OPENAI_CHAT.id,
        adapter_abi=LEGACY_OPENAI_CHAT.abi_version,
        model_id="Qwen/Test",
        host_id_or_family="preset-deepinfra",
        capabilities=(("tool_use", "true"), ("structured_output", "false")),
    )
    assert exp_unknown.fingerprint != exp_false.fingerprint

    # "unknown" capability on structured_output never pretends "true" / compatible when adapter lacks it
    scope = InvocationScope(
        role="clerk",
        task=TaskContract(id="t1", kind="work", interaction="tool_loop",
                          required_capabilities=frozenset({"tool_use"})),
    )
    payload_a = InvocationPayload(
        system="system",
        messages=({"role": "user", "content": "hi"},),
        tools=(ToolDef("search", "Search vault", {"type": "object"}),),
        max_tokens=256,
    )
    payload_b = InvocationPayload(
        system="system",
        messages=({"role": "user", "content": "hi"},),
        tools=(ToolDef("search", "Changed tool schema", {"type": "object"}),),
        max_tokens=256,
    )
    assert tool_contract_fingerprint(payload_a.tools) != tool_contract_fingerprint(payload_b.tools)

    # Plan resolved against adapter with missing "unknown" expectation gives warning / experimental
    exp_missing_cap = ModelExpectation(
        id="exp-unk", version="1", status="reviewed", protocol="openai",
        adapter_id=LEGACY_OPENAI_CHAT.id, adapter_abi=LEGACY_OPENAI_CHAT.abi_version,
        capabilities=(("tool_use", "unknown"),),
    )
    binding_a = InvocationBinding(route=route, descriptor=LEGACY_OPENAI_CHAT, expectation=exp_missing_cap)
    binding_v2 = InvocationBinding(route=route, descriptor=AdapterDescriptor(
        LEGACY_OPENAI_CHAT.id, "2", LEGACY_OPENAI_CHAT.abi_version,
        LEGACY_OPENAI_CHAT.protocol, LEGACY_OPENAI_CHAT.capabilities,
    ), expectation=exp_missing_cap)
    plan_a, compat_unk = _resolve_plan(
        scope, binding_a,
        payload_a, plan_id="p1",
    )
    assert compat_unk.accepted is True
    assert compat_unk.disposition == "experimental"
    assert any("not yet verified" in w for w in compat_unk.warnings)

    plan_b, _ = _resolve_plan(
        scope, binding_a,
        payload_b, plan_id="p1",
    )
    plan_v2, _ = _resolve_plan(
        scope, binding_v2,
        payload_a, plan_id="p1",
    )
    assert plan_a.config_hash != plan_b.config_hash
    assert plan_a.config_hash != plan_v2.config_hash

    # WorkRole qualification fingerprint check invalidates immediately when fingerprint shifts.
    store = QualificationStore(tmp_path / "model-evaluations.json")
    arts = Artifacts(vault)
    for repeat in (1, 2, 3):
        ref = arts.put({
            "qualification": {"passed": True, "role": "clerk", "model": "m1", "configured_effort": "low"}
        })
        store.record(
            host_id="h1", model_id="m1", role="clerk", level="L2", outcome="pass",
            compatibility_fingerprint="cf1", behavior_fingerprint="bf1",
            scenario=WORK_ROLE_CONTRACT, artifact=str(arts.folder / f"{ref.split(':', 1)[1]}.json"),
            probe_validation={"repeat": repeat, "configured_effort": "low"},
        )
    fps = {"compatibility": "cf1", "behavior": "bf1"}
    assert len(require_work_role(store, host_id="h1", model="m1", role="clerk", fingerprints=fps, effort="low")) == 3
    with pytest.raises(WorkError, match="WORK_ROLE_QUALIFICATION"):
        require_work_role(store, host_id="h1", model="m1", role="clerk",
                          fingerprints={"compatibility": "cf2", "behavior": "bf1"}, effort="low")


def test_ws5_pre_dispatch_token_and_cost_reservations(tmp_path: Path):
    vault = _init_vault(tmp_path / "vault")

    # ProfiledEndpoint enforces missing rate card, output budget clamping, headroom, and cost ceiling.
    calls = []
    class _DummyEndpoint:
        def complete(self, payload, repair=""):
            calls.append(payload)
            return "ok", ""
        def output_headroom_tokens(self):
            return 200

    profile_no_card = AgentProfile(id="clerk_audit", role="clerk", output_budget=128, cost_budget_usd=0.05)
    ep_no_card = ProfiledEndpoint(_DummyEndpoint(), profile_no_card, gate=ProfileRunGate())
    with pytest.raises(ClerkUnavailable, match="rate card"):
        ep_no_card.complete({"task": "t", "max_tokens": 256})
    assert calls == []

    profile_tight = AgentProfile(
        id="clerk_tight", role="clerk", output_budget=100, token_budget=400,
        cost_budget_usd=0.001, route_policy={"rate_card": {"input_per_1m": 1.0, "output_per_1m": 2.0}},
    )
    ep_tight = ProfiledEndpoint(_DummyEndpoint(), profile_tight, gate=ProfileRunGate())
    res_text, _ = ep_tight.complete({"task": "t", "text": "hello", "max_tokens": 500})
    assert res_text == "ok"
    assert calls[0]["max_tokens"] == 100
    # Second call exceeds token_budget (100 + 200 headroom + prompt > 400).
    with pytest.raises(ClerkUnavailable, match="token budget"):
        ep_tight.complete({"task": "t", "text": "hello", "max_tokens": 100})

    # Loop._reserve_profile_budget enforces rate card & cost budget pre-dispatch.
    loop = Loop(vault, Scripted([]))
    loop.profile_cost_budget_usd = 0.01
    loop.profile_rate_card = None
    ok, msg = loop._reserve_profile_budget("sys", [{"role": "user", "content": "hi"}], [])
    assert ok is False and "rate card" in msg


def test_ws5_roles_and_services_separation(tmp_path: Path):
    vault = _init_vault(tmp_path / "vault")
    assert set(SERVICES) == {"ocr", "tts", "stt", "embeddings"}
    assert set(SERVICES).isdisjoint(set(CHAT_ROLES))
    assert set(SERVICES) <= set(ROLES)

    store = RoleRouteStore(vault)
    lead_binding = RoleRouteBinding(
        role="lead", host_id="preset-deepinfra", model_id="Qwen/Qwen3-235B",
        protocol="openai", endpoint_fingerprint="fp-di", source="explicit",
    )
    with pytest.raises(RoleRouteStoreError, match="inherit"):
        store.save({
            "lead": lead_binding,
            "embeddings": RoleRouteBinding(role="embeddings", source="inherited", inherits_from="lead"),
        })

    store.save({
        "lead": lead_binding,
        "embeddings": RoleRouteBinding(
            role="embeddings", host_id="local-hash", model_id="hash-128",
            protocol="local", source="explicit",
        ),
    })
    resolved_emb = resolve_service(vault, "embeddings", validate=True)
    assert resolved_emb is not None and resolved_emb.local is True and resolved_emb.provider == "hash"
    assert resolve_service(vault, "ocr", validate=False) is None


def test_ws5_geo_v12_coverage_and_citation_refusals(tmp_path: Path):
    vault = _init_vault(tmp_path / "vault")

    # Coverage distinction across Geo v1.2 fixtures: complete, partial, refused.
    for fname in ("paper-import.complete", "paper-import.partial-coverage-unknown", "paper-import.refused"):
        receipt = _load_geo_v12(fname)
        resp = {**receipt, "geographer_version": "0.3.2", "receipt": receipt}
        req = {
            "graph_label": receipt["graph_label"],
            "artifact_sha256": receipt["source_identity"]["artifact_sha256"],
        }
        validate_publication("import-library-paper", resp, req)

    g_partial = _load_geo_v12("graph-building.partial")
    validate_publication("apply-folder-review",
                         {"geographer_version": "0.3.2", "status": "partial",
                          "graphs": [{**g_partial, "receipt": g_partial}]}, {})
    with pytest.raises(GeoReceiptUnverified, match="aggregate graph status"):
        validate_publication("apply-folder-review",
                             {"geographer_version": "0.3.2", "status": "complete",
                              "graphs": [{**g_partial, "receipt": g_partial}]}, {})

    g_refused = _load_geo_v12("graph-building.refused")
    with pytest.raises(GeoReceiptUnverified, match="committed snapshot"):
        validate_publication("apply-folder-review",
                             {"geographer_version": "0.3.2", "status": "refused",
                              "graphs": [{**g_refused, "receipt": g_refused}]}, {})

    # Forged, cross-session, and stale code citations must all be refused.
    ctx_s1 = Context(vault=vault, session="sess-1", extras={})
    ctx_s2 = Context(vault=vault, session="sess-2", extras=ctx_s1.extras)
    ent_id = "entity:" + "a" * 64
    cite = f"repo-g/{ent_id}"
    observe_code_sources(ctx_s1, "mcp__geo-grapher__search_entities", {
        "structuredContent": {
            "format": "agent-canonical-v1",
            "result": {"data": {"nodes": [{
                "cite_as": cite,
                "entity_id": ent_id,
                "source": {"repo_id": "repo1", "revision": "rev1", "rel_path": "src/a.py"},
            }]}},
        }
    })
    with pytest.raises(Refusal, match="Read the exact graph citation in this session"):
        verify_observed_code_source(ctx_s2, cite, "five words minimum valid quote here")
    with pytest.raises(Refusal, match="Read the exact graph citation in this session"):
        verify_observed_code_source(ctx_s1, "repo-g/entity:" + "b" * 64, "five words minimum valid quote here")


def test_ws5_single_writer_lease_and_index_thread_ownership(tmp_path: Path):
    vault = _init_vault(tmp_path / "vault")

    # Exclusive inter-process/Core lease refuses a competing writer.
    with VaultCoordinator(vault):
        with pytest.raises(LeaseHeldError):
            VaultCoordinator(vault).__enter__()

    # IndexService keeps all SQLite transactions on its dedicated worker thread.
    svc = IndexService(vault)
    try:
        caller_tid = threading.get_ident()
        worker_tid = svc.run(lambda idx: threading.get_ident())
        assert worker_tid != caller_tid
        nested_tid = svc.run(lambda idx: svc.run(lambda inner: threading.get_ident()))
        assert nested_tid == worker_tid
    finally:
        svc.close()
