"""The Core keeps a durable, compact record of every model call's usage.

The pilot's spend could not be audited: the Core kept no per-call record, so the shared pool ledger
never saw it. Rows hold role, models, outcome and tokens, never prompts or hidden reasoning.
"""
import json

import pytest

from resource_librarian.init import init
from resource_librarian.vault import Vault

ROW = {"plan": {"plan_id": "p1", "route": {"host_id": "preset-deepinfra", "requested_model": "google/gemma-4-26B-A4B-it"},
                "scope": {"role": "clerk", "task_kind": "claims", "task_id": "t1"}, "max_output_tokens": 500},
       "compatibility": {"accepted": True}, "result": {
           "requested_model": "google/gemma-4-26B-A4B-it", "observed_model": "google/gemma-4-26B-A4B-it",
           "outcome": "ok", "elapsed_ms": 1234,
           "telemetry": {"usage": {"prompt_tokens": 1500, "completion_tokens": 300, "total_tokens": 1800}}}}


def test_rows_are_compact_and_carry_no_prompt_text(tmp_path):
    from resource_librarian.usage_log import UsageLog
    vault = Vault(tmp_path / "lib"); init(vault.root, name="lib")
    log = UsageLog(vault)
    log.record(ROW)
    rows = [json.loads(line) for line in log.today_path().read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1
    row = rows[0]
    assert row["role"] == "clerk" and row["task"] == "claims" and row["host"] == "preset-deepinfra"
    assert row["model"] == "google/gemma-4-26B-A4B-it" and row["outcome"] == "ok" and row["ms"] == 1234
    assert (row["in"], row["out"]) == (1500, 300) and row["ts"]
    assert len(json.dumps(row)) < 400


def test_unavailable_usage_is_recorded_as_unknown_not_zero(tmp_path):
    from resource_librarian.usage_log import UsageLog
    vault = Vault(tmp_path / "lib"); init(vault.root, name="lib")
    bad = json.loads(json.dumps(ROW)); bad["result"]["telemetry"]["usage"] = "unavailable"
    UsageLog(vault).record(bad)
    row = json.loads(UsageLog(vault).today_path().read_text(encoding="utf-8").splitlines()[0])
    assert row["in"] is None and row["out"] is None


def test_summary_totals_tokens_by_model_and_role(tmp_path):
    from resource_librarian.usage_log import UsageLog
    vault = Vault(tmp_path / "lib"); init(vault.root, name="lib")
    log = UsageLog(vault)
    for _ in range(3):
        log.record(ROW)
    total = log.summary()
    key = "clerk|google/gemma-4-26B-A4B-it"
    assert total[key] == {"calls": 3, "in": 4500, "out": 900, "unknown": 0}


def test_a_failing_log_never_breaks_a_model_call(tmp_path):
    from resource_librarian.usage_log import UsageLog
    vault = Vault(tmp_path / "lib"); init(vault.root, name="lib")
    log = UsageLog(vault)
    log.record({"not": "a trace row"})              # must not raise


def test_the_core_wires_its_runtime_to_the_vault_log(tmp_path):
    from resource_librarian.app import App
    from resource_librarian.keys import KeyStore
    vault = Vault(tmp_path / "lib"); init(vault.root, name="lib")
    app = App(vault, token="t", keys=KeyStore(use_keyring=False))
    try:
        assert callable(app.invocation_runtime.trace_sink)
        app.invocation_runtime.trace_sink(ROW)
        assert list((vault.librarian / "runtime").glob("usage-*.jsonl"))
    finally:
        app.close_runtime()


# -- spend: OCR and cleanup calls, and a library ceiling ---------------------------------------

def test_record_call_adds_a_priced_row_and_spent_sums_it(vault):
    from resource_librarian import usage_log
    usage_log.record_call(vault, role="ocr", task="page", model="m", tokens_in=100, tokens_out=50, usd=0.003)
    usage_log.record_call(vault, role="ocr", task="page", model="m", usd=0.002)
    assert usage_log.spent_usd(vault) == pytest.approx(0.005)


def test_unpriced_tokens_are_priced_only_by_a_library_setting(vault):
    from resource_librarian import usage_log
    usage_log.record_call(vault, role="cleanup", task="pdf_to_markdown", model="m", tokens_in=1_000_000, tokens_out=500_000)
    assert usage_log.spent_usd(vault) == 0.0                           # unknown, never guessed
    vault.set_setting("budget", "cleanup_usd_per_mtok_in", 0.2)
    vault.set_setting("budget", "cleanup_usd_per_mtok_out", 0.8)
    assert usage_log.spent_usd(vault) == pytest.approx(0.2 + 0.4)


def test_call_reservation_uses_input_output_prices_and_tool_headroom(vault):
    from resource_librarian import usage_log

    estimate = usage_log.estimate_call_usd(
        vault,
        model="priced-model",
        input_chars=300,
        tool_chars=90,
        max_tokens=50,
        rate_card={"price_input_per_1m": 0.4, "price_output_per_1m": 2.0},
    )
    # 100 estimated input tokens + 38 tool tokens with 25% headroom; 50 output tokens.
    assert estimate == pytest.approx((138 * 0.4 + 50 * 2.0) / 1_000_000)

    two_attempts = usage_log.estimate_call_usd(
        vault,
        model="priced-model",
        input_chars=300,
        max_tokens=50,
        attempts=2,
        rate_card={"price_input_per_1m": 0.4, "price_output_per_1m": 2.0},
    )
    assert two_attempts == pytest.approx(2 * (100 * 0.4 + 50 * 2.0) / 1_000_000)


def test_call_reservation_refuses_a_model_without_both_prices(vault):
    from resource_librarian import usage_log

    with pytest.raises(usage_log.UnpricedModelError, match="complete current input/output price"):
        usage_log.estimate_call_usd(
            vault, model="unpriced-model", input_chars=1_000, max_tokens=100
        )


def test_budgeted_invocation_refuses_unpriced_model_before_provider_call(vault):
    from resource_librarian import usage_log
    from resource_librarian.model_invocation import (
        InvocationPayload,
        InvocationRuntime,
        InvocationScope,
        TaskContract,
    )
    from resource_librarian.providers import Reply, Scripted

    vault.set_setting("budget", "ceiling_usd", 1.0)

    class CountingProvider(Scripted):
        def __init__(self):
            super().__init__(lambda _system, _messages, _tools: Reply(text="should not run"))
            self.name = "unknown-provider"
            self.model = "not-in-live-catalogue"
            self.calls = 0

        def chat(self, system, messages, tools, max_tokens=4096, temperature=None):
            self.calls += 1
            return Reply(text="should not run")

    provider = CountingProvider()
    runtime = InvocationRuntime(budget_vault=vault)
    payload = InvocationPayload.from_legacy(
        "system", [{"role": "user", "content": "hello"}], [], max_tokens=32
    )
    scope = InvocationScope(role="lead", task=TaskContract(id="unpriced", kind="chat"))

    with pytest.raises(usage_log.UnpricedModelError):
        runtime.invoke(provider, payload, scope=scope)
    assert provider.calls == 0


def test_the_ceiling_is_a_library_setting_and_blocks_when_reached(vault):
    from resource_librarian import usage_log
    assert usage_log.budget(vault) == {"ceiling_usd": None, "spent_usd": 0.0, "over": False, "unpriced_calls": 0}
    vault.set_setting("budget", "ceiling_usd", 0.004)
    usage_log.record_call(vault, role="ocr", task="page", model="m", usd=0.003)
    assert usage_log.budget(vault)["over"] is False
    usage_log.record_call(vault, role="ocr", task="page", model="m", usd=0.002)
    state = usage_log.budget(vault)
    assert state["over"] is True and state["ceiling_usd"] == 0.004


def test_ocr_pages_are_recorded_and_stop_at_the_ceiling(vault, tmp_path):
    from resource_librarian import clerk, ocr, tools  # noqa: F401
    from resource_librarian import usage_log
    from resource_librarian.registry import REGISTRY, Context
    from conftest import pdf_bytes
    (vault.root / "Inbox").mkdir(exist_ok=True)
    (vault.root / "Inbox" / "scan.pdf").write_bytes(pdf_bytes([[], [], [], []]))
    vault.set_setting("budget", "ceiling_usd", 0.0035)

    class Reader:
        name = "fake:ocr"
        provider = "test-provider"
        rate_card = {"price_input_per_1m": 0.1, "price_output_per_1m": 0.1}
        concurrency = 1
        last_response = {}
        def page_text(self, png):
            self.last_response = {"usage": {"prompt_tokens": 10, "completion_tokens": 5, "estimated_cost": 0.002}}
            return "a page"
    ctx = Context(tier="curate", vault=vault, extras={"ocr_endpoint": Reader()})
    out = REGISTRY.call("ocr_pdf", {"file": "Inbox/scan.pdf"}, ctx)
    assert out["read"] == 1                                            # second conservative page reservation is blocked
    assert any("budget" in str(e.get("error", "")).lower() for e in out["errors"])
    assert usage_log.spent_usd(vault) == pytest.approx(0.002)


def test_cleanup_calls_are_recorded_with_their_tokens(vault):
    from resource_librarian import pdf_markdown, tools, usage_log  # noqa: F401
    from resource_librarian.providers import Reply
    from resource_librarian.registry import REGISTRY, Context
    from conftest import pdf_bytes
    (vault.root / "Inbox").mkdir(exist_ok=True)
    (vault.root / "Inbox" / "t.pdf").write_bytes(pdf_bytes([["A page of real text."]]))

    class Endpoint:
        def chat(self, system, messages, tools, max_tokens=0):
            return Reply(text="# cleaned", usage={"input_tokens": 120, "output_tokens": 30,
                                                   "estimated_cost": 0.0004})
    ctx = Context(tier="curate", vault=vault, extras={"pdf_endpoint": Endpoint()})
    out = REGISTRY.call("pdf_to_markdown", {"file": "Inbox/t.pdf"}, ctx)
    assert "error" not in out, out
    rows = [json.loads(t) for p in (vault.librarian / "runtime").glob("usage-*.jsonl")
            for t in p.read_text().splitlines()]
    assert [(r["role"], r["in"], r["out"]) for r in rows] == [("cleanup", 120, 30)]
    assert rows[0]["usd"] == pytest.approx(0.0004)              # the provider's own figure is counted


def test_cleanup_refuses_over_the_ceiling(vault):
    from resource_librarian import tools, usage_log  # noqa: F401
    from resource_librarian.registry import REGISTRY, Context
    from conftest import pdf_bytes
    (vault.root / "Inbox").mkdir(exist_ok=True)
    (vault.root / "Inbox" / "u.pdf").write_bytes(pdf_bytes([["A page of real text."]]))
    vault.set_setting("budget", "ceiling_usd", 0.001)
    usage_log.record_call(vault, role="ocr", task="page", model="m", usd=0.002)
    out = REGISTRY.call("pdf_to_markdown", {"file": "Inbox/u.pdf"}, Context(tier="curate", vault=vault, extras={}))
    assert "error" in out and "budget" in str(out.get("detail", "")).lower()


# --- Clerk and lead spend reach the ceiling (run until the funds are spent) ---

def test_provider_reported_cost_survives_both_normalisations():
    from resource_librarian import providers
    once = providers._safe_usage({"prompt_tokens": 10, "completion_tokens": 5, "estimated_cost": 0.00042})
    assert once["estimated_cost_usd"] == pytest.approx(0.00042)
    assert providers._safe_usage(once)["estimated_cost_usd"] == pytest.approx(0.00042)
    assert "estimated_cost_usd" not in providers._safe_usage({"prompt_tokens": 1, "estimated_cost": True})
    assert "estimated_cost_usd" not in providers._safe_usage({"prompt_tokens": 1, "estimated_cost": -1})


def test_reasoning_tokens_are_kept_and_logged_when_the_provider_reports_them(vault):
    """2026-12-03: a model step took 8-40 s and the log could not say whether it was thinking or writing."""
    import copy
    from resource_librarian import providers, usage_log
    nested = providers._safe_usage({"prompt_tokens": 10, "completion_tokens": 50,
                                    "completion_tokens_details": {"reasoning_tokens": 40}})
    assert nested["reasoning_tokens"] == 40
    assert providers._safe_usage({"prompt_tokens": 1, "reasoning_tokens": 7})["reasoning_tokens"] == 7
    assert providers._safe_usage(nested)["reasoning_tokens"] == 40          # survives a second pass
    for bad in (True, -3, "9"):
        assert "reasoning_tokens" not in providers._safe_usage({"prompt_tokens": 1, "reasoning_tokens": bad})
    row = copy.deepcopy(ROW)
    row["result"]["telemetry"]["usage"]["reasoning_tokens"] = 120
    log = usage_log.UsageLog(vault)
    log.record(row)
    log.record(ROW)
    lines = [json.loads(t) for t in log.today_path().read_text(encoding="utf-8").splitlines()]
    assert lines[0]["think"] == 120 and "think" not in lines[1]


def test_a_runtime_row_with_a_reported_cost_counts_toward_the_ceiling(vault):
    import copy
    from resource_librarian import usage_log
    row = copy.deepcopy(ROW)
    row["result"]["telemetry"]["usage"]["estimated_cost_usd"] = 0.0021
    usage_log.UsageLog(vault).record(row)
    usage_log.UsageLog(vault).record(ROW)                       # no cost reported: visible, not guessed
    state = usage_log.budget(vault)
    assert state["spent_usd"] == pytest.approx(0.0021) and state["unpriced_calls"] == 1


def test_intake_run_stops_at_the_ceiling_and_leaves_the_rest_queued(vault, monkeypatch):
    from resource_librarian import intake, usage_log
    from resource_librarian.registry import Context
    from resource_librarian.tools.intake import intake_run
    monkeypatch.setattr(intake, "pending", lambda v, *a: [{"id": "q1", "ref": "x"}])
    def never(*a, **k):
        raise AssertionError("no paid intake past the ceiling")
    monkeypatch.setattr(intake, "ingest", never)
    vault.set_setting("budget", "ceiling_usd", 0.001)
    usage_log.record_call(vault, role="clerk", task="describe", model="m", usd=0.002)
    out = intake_run(Context(tier="contribute", vault=vault), limit=5)
    assert out["processed"] == 0 and out["stopped"] == "budget_ceiling" and out["still_waiting"] == 1

def test_unconfirmed_reservation_stops_before_provider_dispatch(vault, monkeypatch):
    from resource_librarian import usage_log
    from resource_librarian.model_invocation import (
        InvocationPayload, InvocationRuntime, InvocationScope, TaskContract,
    )
    from resource_librarian.providers import Reply, Scripted

    vault.set_setting("budget", "ceiling_usd", 1.0)
    monkeypatch.setattr(usage_log, "estimate_call_usd", lambda *args, **kwargs: 0.1)
    calls = []
    provider = Scripted(lambda *args: calls.append("called") or Reply(text="unexpected"))
    runtime = InvocationRuntime(budget_vault=vault)
    payload = InvocationPayload.from_legacy("system", [], [], max_tokens=32)
    scope = InvocationScope(role="lead", task=TaskContract(id="uncertain-reserve", kind="chat"))

    def fail_sync(fd):
        raise OSError("simulated reservation sync failure")

    monkeypatch.setattr(usage_log.os, "fsync", fail_sync)
    with pytest.raises(OSError, match="reconcile"):
        runtime.invoke(provider, payload, scope=scope)
    assert calls == []
