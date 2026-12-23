"""Cross-process atomic spend reservation and ceiling enforcement tests (FND-26)."""
from __future__ import annotations

import concurrent.futures
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from resource_librarian import pdf_markdown, providers, tools, usage_log  # noqa: F401
from resource_librarian.model_invocation import InvocationPayload, InvocationRuntime, InvocationScope, TaskContract
from resource_librarian.providers import ProviderError, Reply
from resource_librarian.registry import REGISTRY, Context
from resource_librarian.vault import Vault

from conftest import pdf_bytes


class _AppendFailure:
    """Fail one append boundary while leaving the real file object otherwise intact."""

    def __init__(self, handle, boundary: str) -> None:
        self.handle = handle
        self.boundary = boundary

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return self.handle.__exit__(*args)

    def write(self, value):
        if self.boundary == "write":
            raise OSError("injected reservation write failure")
        return self.handle.write(value)

    def flush(self):
        self.handle.flush()
        if self.boundary == "flush":
            raise OSError("injected reservation flush failure")

    def __getattr__(self, name):
        return getattr(self.handle, name)


def test_multithread_race_never_exceeds_ceiling(vault) -> None:
    vault.set_setting("budget", "ceiling_usd", 0.05)
    barrier = threading.Barrier(8)
    admitted: list[dict] = []
    refused: list[Exception] = []
    guard = threading.Lock()

    def worker() -> None:
        barrier.wait()
        try:
            res = usage_log.reserve_budget(vault, estimate_usd=0.02, role="lead", task="race")
            with guard:
                admitted.append(res)
        except usage_log.BudgetCeilingError as exc:
            with guard:
                refused.append(exc)

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _: worker(), range(8)))

    assert len(admitted) == 2
    assert len(refused) == 6
    details = usage_log.budget_details(vault)
    assert details["reserved_usd"] == pytest.approx(0.04)
    assert details["committed_usd"] <= 0.05


def test_multiprocess_race_never_exceeds_ceiling(vault) -> None:
    vault.set_setting("budget", "ceiling_usd", 0.05)
    src_root = Path(__file__).resolve().parents[1] / "src"
    code = (
        "import json, sys\n"
        f"sys.path.insert(0, {str(src_root)!r})\n"
        "from resource_librarian import usage_log\n"
        "from resource_librarian.vault import Vault\n"
        f"v = Vault({str(vault.root)!r})\n"
        "ok = 0\n"
        "for _ in range(4):\n"
        "    try:\n"
        "        usage_log.reserve_budget(v, estimate_usd=0.02, role='lead', task='mp-race')\n"
        "        ok += 1\n"
        "    except usage_log.BudgetCeilingError:\n"
        "        pass\n"
        "print(json.dumps({'ok': ok}))\n"
    )
    procs = [subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
             for _ in range(2)]
    admitted = 0
    for proc in procs:
        out, err = proc.communicate(timeout=20)
        assert proc.returncode == 0, err
        admitted += json.loads(out.strip())["ok"]

    assert admitted == 2
    details = usage_log.budget_details(vault)
    assert details["reserved_usd"] == pytest.approx(0.04)
    assert details["committed_usd"] <= 0.05


def test_unknown_outcome_retains_liability_while_credentials_release(vault) -> None:
    vault.set_setting("budget", "ceiling_usd", 0.03)
    first = usage_log.reserve_budget(vault, estimate_usd=0.02, role="lead", task="timeout")
    assert usage_log.settle_budget(vault, first["id"], outcome="unknown") is True
    # Retried settle/release cannot double-close.
    with pytest.raises(usage_log.ReservationTransitionConflict):
        usage_log.release_budget(vault, first["id"], why="late")

    details = usage_log.budget_details(vault)
    assert details["reserved_usd"] == 0.0
    assert details["unknown_liability_usd"] == pytest.approx(0.02)
    assert details["committed_usd"] == pytest.approx(0.02)

    with pytest.raises(usage_log.BudgetCeilingError):
        usage_log.reserve_budget(vault, estimate_usd=0.02, role="lead", task="retry")

    second = usage_log.reserve_budget(vault, estimate_usd=0.01, role="lead", task="bad-key")
    assert usage_log.release_budget(vault, second["id"], why="credentials") is True
    assert usage_log.budget_details(vault)["committed_usd"] == pytest.approx(0.02)
    third = usage_log.reserve_budget(vault, estimate_usd=0.01, role="lead", task="after-release")
    assert third["id"] != second["id"]


def test_concurrent_ocr_and_cleanup_respect_ceiling(vault, monkeypatch) -> None:
    (vault.root / "Inbox").mkdir(exist_ok=True)
    (vault.root / "Inbox" / "scan.pdf").write_bytes(pdf_bytes([[], [], [], [], [], []]))
    vault.set_setting("budget", "ceiling_usd", 0.0025)

    class ConcurrentReader:
        name = "fake:ocr"
        provider = "test-provider"
        rate_card = {"price_input_per_1m": 0.1, "price_output_per_1m": 0.1}
        concurrency = 4
        last_response = {}

        def page_text(self, png):
            time.sleep(0.02)
            self.last_response = {
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "estimated_cost": 0.001},
                "request_id": "req-ocr-123",
            }
            return "scanned page text"

    ctx = Context(tier="curate", vault=vault, extras={"ocr_endpoint": ConcurrentReader()})
    out = REGISTRY.call("ocr_pdf", {"file": "Inbox/scan.pdf"}, ctx)
    assert out["read"] <= 4
    assert usage_log.committed_usd(vault) <= 0.005  # at most the concurrency window initially reserved under ceiling
    rows = [json.loads(line) for p in (vault.librarian / "runtime").glob("usage-*.jsonl")
            for line in p.read_text(encoding="utf-8").splitlines()]
    assert any(r.get("request_id") == "req-ocr-123" for r in rows)

    vault.set_setting("budget", "ceiling_usd", 0.001)
    vault.set_setting("budget", "cleanup_usd_per_mtok_in", 100.0)
    vault.set_setting("budget", "cleanup_usd_per_mtok_out", 100.0)
    monkeypatch.setattr(
        "resource_librarian.deepinfra_api.model_pricing",
        lambda model: {
            "ok": True,
            "model": model,
            "usd_per_mtok_in": 0.1,
            "usd_per_mtok_out": 0.1,
        },
    )
    (vault.root / "Inbox" / "clean.pdf").write_bytes(pdf_bytes([["word " * 1600]]))

    class CleanEndpoint:
        def chat(self, system, messages, tools, max_tokens=0):
            return Reply(text="# cleaned", usage={"input_tokens": 100, "output_tokens": 50, "estimated_cost": 0.002})

    res = REGISTRY.call("pdf_to_markdown", {"file": "Inbox/clean.pdf"}, Context(
        tier="curate", vault=vault, extras={"pdf_endpoint": CleanEndpoint()}
    ))
    assert "error" in res and "budget" in str(res.get("detail", "")).lower()


def test_cleanup_known_actual_survives_optional_receipt_failure_without_double_count(
        vault, monkeypatch):
    from resource_librarian.tools.pdf import pdf_to_markdown_tool

    (vault.root / "Inbox").mkdir(exist_ok=True)
    (vault.root / "Inbox" / "clean-recovery.pdf").write_bytes(pdf_bytes([["Words to clean."]]))
    vault.set_setting("budget", "ceiling_usd", 1.0)
    monkeypatch.setattr("resource_librarian.deepinfra_api.model_pricing", lambda model: {
        "ok": True, "model": model, "usd_per_mtok_in": 0.1, "usd_per_mtok_out": 0.1,
    })

    class CleanEndpoint:
        def chat(self, system, messages, tools, max_tokens=0):
            reply = Reply(text="# Cleaned", usage={"input_tokens": 100, "output_tokens": 50,
                                                   "estimated_cost": 0.002})
            reply.request_id = "cleanup-actual-1"
            return reply

    real_usage_log = usage_log.UsageLog

    class BrokenReceiptStore(real_usage_log):
        def today_path(self):
            raise OSError("optional cleanup receipt could not be synchronized")

    with monkeypatch.context() as failing_receipt:
        failing_receipt.setattr(usage_log, "UsageLog", BrokenReceiptStore)
        out = pdf_to_markdown_tool(
            Context(tier="curate", vault=vault, extras={"pdf_endpoint": CleanEndpoint()}),
            "Inbox/clean-recovery.pdf")
    assert out["path"]
    rows = usage_log._read_reservation_entries(vault)
    reservation = next(row for row in rows if row.get("type") == "reserve"
                       and row.get("task") == "pdf_to_markdown")
    settlement = next(row for row in rows if row.get("id") == reservation["id"]
                      and row.get("type") == "settle")
    assert settlement["accounted_actual"] is True
    assert usage_log.committed_usd(vault) == pytest.approx(0.002)

    usage_log.record_call(vault, role="cleanup", task="pdf_to_markdown", model=reservation["model"],
                          tokens_in=100, tokens_out=50, usd=0.002,
                          request_id="cleanup-actual-1", reservation=reservation)
    assert usage_log.committed_usd(Vault(vault.root)) == pytest.approx(0.002)


def test_ocr_usage_receipt_is_bound_to_its_reservation_when_optional_write_fails(
        vault, monkeypatch):
    from resource_librarian import ocr

    (vault.root / "Inbox").mkdir(exist_ok=True)
    (vault.root / "Inbox" / "ocr-recovery.pdf").write_bytes(pdf_bytes([[]]))
    vault.set_setting("budget", "ceiling_usd", 1.0)
    monkeypatch.setattr(ocr, "render_page", lambda *_args: b"png")

    class Reader:
        name = "fake:ocr"
        provider = "test-provider"
        rate_card = {"price_input_per_1m": 0.1, "price_output_per_1m": 0.1}
        concurrency = 1
        last_response = {}

        def page_text(self, _png):
            self.last_response = {"usage": {"prompt_tokens": 20, "completion_tokens": 10,
                                             "estimated_cost": 0.001},
                                  "request_id": "ocr-actual-1"}
            return "Recognized text."

    real_usage_log = usage_log.UsageLog

    class BrokenReceiptStore(real_usage_log):
        def today_path(self):
            raise OSError("optional OCR receipt could not be synchronized")

    with monkeypatch.context() as failing_receipt:
        failing_receipt.setattr(usage_log, "UsageLog", BrokenReceiptStore)
        from resource_librarian.tools.pdf import ocr_pdf_tool
        out = ocr_pdf_tool(
            Context(tier="curate", vault=vault, extras={"ocr_endpoint": Reader()}),
            "Inbox/ocr-recovery.pdf")
    assert out["read"] == 1
    rows = usage_log._read_reservation_entries(vault)
    reservation = next(row for row in rows if row.get("type") == "reserve" and row.get("role") == "ocr")
    settlement = next(row for row in rows if row.get("id") == reservation["id"]
                      and row.get("type") == "settle")
    assert settlement["accounted_actual"] is True
    assert usage_log.committed_usd(vault) == pytest.approx(0.001)

    usage_log.record_call(vault, role="ocr", task="page", model="fake:ocr", tokens_in=20,
                          tokens_out=10, usd=0.001, request_id="ocr-actual-1",
                          reservation={"id": reservation["id"]})
    assert usage_log.committed_usd(Vault(vault.root)) == pytest.approx(0.001)


def test_invocation_runtime_reserves_settles_releases_and_records_request_id(vault) -> None:
    vault.set_setting("budget", "ceiling_usd", 0.025)
    log = usage_log.UsageLog(vault)
    runtime = InvocationRuntime(
        trace_sink=log.record,
        budget_vault=vault,
        cost_estimator=lambda _plan, _payload: 0.015,
    )
    payload = InvocationPayload.from_legacy("sys", [{"role": "user", "content": "hi"}], [])
    scope = InvocationScope(role="lead", task=TaskContract(id="t1", kind="chat"))

    class GoodProvider(providers.Scripted):
        def chat(self, system, messages, tools, max_tokens=4096, temperature=None):
            reply = Reply(text="ok", model="scripted", usage={"prompt_tokens": 10, "completion_tokens": 5, "estimated_cost_usd": 0.01})
            reply.request_id = "req-good-001"
            return reply

    out = runtime.invoke(GoodProvider(lambda s, m, t: Reply(text="ok")), payload, scope=scope)
    assert out.text == "ok"
    assert usage_log.committed_usd(vault) == pytest.approx(0.01)

    class AuthFailProvider(providers.Scripted):
        def chat(self, system, messages, tools, max_tokens=4096, temperature=None):
            raise ProviderError("HTTP 401 unauthorized api key", category="credentials")

    with pytest.raises(ProviderError):
        runtime.invoke(AuthFailProvider(lambda s, m, t: Reply(text="no")), payload, scope=scope)
    # Released cleanly, so committed stays 0.01
    assert usage_log.committed_usd(vault) == pytest.approx(0.01)

    class TimeoutProvider(providers.Scripted):
        def chat(self, system, messages, tools, max_tokens=4096, temperature=None):
            raise ProviderError("timed out after request sent", category="provider_transient")

    with pytest.raises(ProviderError):
        runtime.invoke(TimeoutProvider(lambda s, m, t: Reply(text="no")), payload, scope=scope)
    # 0.01 spent + 0.015 unknown liability = 0.025 (at ceiling)
    assert usage_log.budget_details(vault)["unknown_liability_usd"] == pytest.approx(0.015)
    assert usage_log.committed_usd(vault) == pytest.approx(0.025)

    with pytest.raises(usage_log.BudgetCeilingError):
        runtime.invoke(GoodProvider(lambda s, m, t: Reply(text="ok")), payload, scope=scope)

    rows = [json.loads(line) for line in log.today_path().read_text(encoding="utf-8").splitlines()]
    assert rows[0]["request_id"] == "req-good-001"


def test_mismatch_does_not_double_count_and_per_vault_media_tts_unification(vault, tmp_path, monkeypatch) -> None:
    from resource_librarian import media_router, service_routes, stt, tts
    from resource_librarian.init import init
    from resource_librarian.vault import Vault

    monkeypatch.setenv("LIBRARIAN_CONFIG_DIR", str(tmp_path / "cfg"))
    vault.set_setting("budget", "ceiling_usd", 0.50)
    init(tmp_path / "vault_b")
    vault_b = Vault(tmp_path / "vault_b")
    vault_b.set_setting("media", "cap_usd", 0.05)

    # 1) ModelIdentityMismatchError with reported cost must settle as charged (zero double-counting).
    log = usage_log.UsageLog(vault)
    runtime = InvocationRuntime(trace_sink=log.record, budget_vault=vault, cost_estimator=lambda _p, _pl: 0.02)
    payload = InvocationPayload.from_legacy("sys", [{"role": "user", "content": "hi"}], [])
    scope = InvocationScope(role="lead", task=TaskContract(id="m1", kind="chat"))

    class MismatchPriced(providers.Scripted):
        def chat(self, system, messages, tools, max_tokens=4096, temperature=None):
            return Reply(
                text="wrong",
                model="other-model",
                usage={"prompt_tokens": 10, "completion_tokens": 5, "estimated_cost_usd": 0.015},
            )

    from resource_librarian.model_invocation import ModelIdentityMismatchError
    mp = MismatchPriced(lambda s, m, t: Reply(text="ok"))
    mp.model = "expected-model"
    with pytest.raises(ModelIdentityMismatchError):
        runtime.invoke(mp, payload, scope=scope)
    det = usage_log.budget_details(vault)
    assert det["unknown_liability_usd"] == 0.0
    assert det["spent_usd"] == pytest.approx(0.015)

    # 2) Media spend on vault A isolates vault B's media cap and rolls into vault A's unified budget.
    rid_m, _ = media_router.reserve(0.04, "video", "m-vid", limit=0.05, vault=vault)
    media_router.settle(rid_m, 0.04, outcome="charged", vault=vault)
    assert media_router.spent(vault=vault) == pytest.approx(0.04)
    assert media_router.spent(vault=vault_b) == pytest.approx(0.0)
    rid_b, _ = media_router.reserve(0.04, "video", "m-vid", limit=0.05, vault=vault_b)
    media_router.settle(rid_b, 0.04, outcome="charged", vault=vault_b)

    # 3) TTS spend counts toward the vault's unified ledger without bleeding into vault_b.
    rid_t, _ = tts.reserve(0.02, 500, "hexgrad/Kokoro-82M", "message", vault=vault)
    tts.settle(rid_t, 0.02, outcome="charged", vault=vault)
    det_after = usage_log.budget_details(vault)
    assert det_after["by_ledger"]["media"] == pytest.approx(0.04)
    assert det_after["by_ledger"]["tts"] == pytest.approx(0.02)
    assert det_after["committed_usd"] == pytest.approx(0.075)

    # 4) STT pre-flight ceiling enforcement refuses calls over [budget] ceiling_usd.
    vault.set_setting("services", "stt", "deepinfra:openai/whisper-large-v3-turbo")
    vault.set_setting("budget", "ceiling_usd", 0.075)
    monkeypatch.setenv("DEEPINFRA_API_KEY", "test-stt-key")
    with pytest.raises(stt.SttError, match="budget ceiling"):
        stt.transcribe(vault, b"0" * 160_000, post=lambda *a: {"text": "never"})


def test_app_estimate_invocation_cost_resolves_role_route_binding_model_id(vault, monkeypatch) -> None:
    import types
    from resource_librarian import deepinfra_api
    from resource_librarian.app import App
    from resource_librarian.keys import KeyStore
    from resource_librarian.role_routes import RoleRouteBinding

    binding = RoleRouteBinding(
        role="lead",
        host_id="preset-deepinfra",
        model_id="XiaomiMiMo/MiMo-V2.6-Flash",
        protocol="openai",
    )
    monkeypatch.setattr(
        deepinfra_api,
        "model_pricing",
        lambda model: ({"ok": True, "usd_per_mtok_in": 0.14, "usd_per_mtok_out": 0.28}
                       if model == "XiaomiMiMo/MiMo-V2.6-Flash"
                       else {"ok": False, "error": f"unpriced {model!r}"}),
    )
    app = App(vault, token="est-tok", keys=KeyStore(use_keyring=False), broker_timeout=5, host_managed=False)
    try:
        app.role_routes.save({"lead": binding})
        plan = types.SimpleNamespace(
            role="lead",
            host_id="preset-deepinfra",
            model_id="XiaomiMiMo/MiMo-V2.6-Flash",
        )
        payload = InvocationPayload(
            system="You are a careful research lead.",
            messages=[{"role": "user", "content": "Analyze S1..S6."}],
            tools=[],
            max_tokens=1000,
        )
        seen = {}
        real = usage_log.estimate_call_usd

        def spy(*args, **kwargs):
            seen.update(kwargs)
            return real(*args, **kwargs)

        monkeypatch.setattr(usage_log, "estimate_call_usd", spy)
        est = app._estimate_invocation_cost(plan, payload)
        # N12 (2026-12-09): exact, not "> $0.00028". The route binding's model id is priced at
        # its live rates, and the reservation is chars/3 input (rounded up) plus a 25% tool
        # allowance at $0.14/M and max_tokens output at $0.28/M, rounded up to $1e-8.
        import math
        assert seen["model"] == "XiaomiMiMo/MiMo-V2.6-Flash"
        assert seen["rate_card"] == {"price_input_per_1m": 0.14, "price_output_per_1m": 0.28}
        assert seen["max_tokens"] == 1000
        assert seen["input_chars"] >= len(payload.system) + len("Analyze S1..S6.")
        tokens_in = (math.ceil(seen["input_chars"] / 3.0)
                     + math.ceil(math.ceil(seen["tool_chars"] / 3.0) * 1.25))
        expected = math.ceil((tokens_in * 0.14 + 1000 * 0.28) * 100) / 100_000_000
        assert est == pytest.approx(expected, abs=1e-12)
    finally:
        app.close_runtime()


def test_a_work_call_tags_its_reservation_with_ticket_and_attempt(vault) -> None:
    """F-R3-18: a work call's reservation names its ticket and attempt, so the
    person's reconciliation of an interrupted call can close it."""
    vault.set_setting("budget", "ceiling_usd", 1.0)
    runtime = InvocationRuntime(budget_vault=vault, cost_estimator=lambda _plan, _payload: 0.01)
    payload = InvocationPayload.from_legacy("sys", [{"role": "user", "content": "hi"}], [])
    scope = InvocationScope(role="clerk", task=TaskContract(id="work_abc", kind="work"),
                            session_id="work_abc", phase="attempt_123")

    class Hangs(providers.Scripted):
        def chat(self, system, messages, tools, max_tokens=4096, temperature=None):
            assert usage_log.open_reservation_for(vault, "work:work_abc:attempt_123")
            return Reply(text="ok", model="scripted", usage={"estimated_cost_usd": 0.002})

    runtime.invoke(Hangs(lambda s, m, t: Reply(text="ok")), payload, scope=scope)
    rows = [json.loads(x) for x in usage_log.reservation_ledger_path(vault).read_text(encoding="utf-8").splitlines()]
    assert rows[0]["ref"] == "work:work_abc:attempt_123"
    assert usage_log.open_reservation_for(vault, "work:work_abc:attempt_123") == ""

def test_work_attempt_cannot_dispatch_again_after_visible_unconfirmed_settlement(vault, monkeypatch):
    vault.set_setting("budget", "ceiling_usd", 1.0)
    runtime = InvocationRuntime(budget_vault=vault, cost_estimator=lambda _plan, _payload: 0.01)
    payload = InvocationPayload.from_legacy("sys", [], [])
    scope = InvocationScope(role="clerk", task=TaskContract(id="work_replay", kind="work"),
                            phase="attempt_replay")
    calls = 0
    sync = usage_log.os.fsync

    def complete(*args):
        nonlocal calls
        calls += 1

        def fail_sync(_fd):
            raise OSError("settlement sync interrupted")

        monkeypatch.setattr(usage_log.os, "fsync", fail_sync)
        return Reply(text="ok", model="scripted", usage={"estimated_cost_usd": 0.002})

    provider = providers.Scripted(complete)
    with pytest.raises(usage_log.ReservationDurabilityUncertain) as error:
        runtime.invoke(provider, payload, scope=scope)
    rid = error.value.reservation_id
    assert error.value.transition == "settle"
    with pytest.raises(usage_log.ReservationDurabilityUncertain):
        usage_log.settle_budget(vault, rid, actual_usd=0.002, accounted_actual=True)
    monkeypatch.setattr(usage_log.os, "fsync", sync)
    assert not usage_log.settle_budget(vault, rid, actual_usd=0.002, accounted_actual=True)
    assert not usage_log.settle_budget(vault, rid, actual_usd=0.002, accounted_actual=True)

    restarted = InvocationRuntime(budget_vault=vault, cost_estimator=lambda _plan, _payload: 0.01)
    with pytest.raises(usage_log.ReservationAlreadyExists) as replay:
        restarted.invoke(provider, payload, scope=scope)
    assert replay.value.reservation_id == rid
    assert calls == 1
    assert usage_log.committed_usd(vault) == pytest.approx(0.002)
    rows = usage_log._read_reservation_entries(vault)
    assert [row["type"] for row in rows if row["id"] == rid] == [
        "reserve", "dispatch", "settle", "dispatch_finished",
    ]


@pytest.mark.parametrize("boundary", ["write", "flush", "fsync"])
def test_reservation_append_boundary_failure_prevents_provider_dispatch(vault, monkeypatch, boundary):
    """The real reservation owner must stop before transport at every mandatory append boundary."""
    import builtins

    vault.set_setting("budget", "ceiling_usd", 1.0)
    runtime = InvocationRuntime(budget_vault=vault, cost_estimator=lambda _plan, _payload: 0.01)
    payload = InvocationPayload.from_legacy("sys", [], [])
    scope = InvocationScope(role="clerk", task=TaskContract(id="boundary-reserve", kind="work"),
                            phase=f"attempt-{boundary}")
    calls = []
    provider = providers.Scripted(lambda *_: calls.append("sent") or Reply(text="unexpected"))
    path = usage_log.reservation_ledger_path(vault).resolve()

    if boundary == "fsync":
        monkeypatch.setattr(usage_log.os, "fsync", lambda _fd: (_ for _ in ()).throw(
            OSError("injected reservation fsync failure")))
    else:
        real_open = builtins.open

        def failing_open(file, mode="r", *args, **kwargs):
            handle = real_open(file, mode, *args, **kwargs)
            if Path(file).resolve() == path and mode == "a":
                return _AppendFailure(handle, boundary)
            return handle

        monkeypatch.setattr(usage_log, "open", failing_open, raising=False)

    with pytest.raises(usage_log.ReservationDurabilityUncertain) as uncertain:
        runtime.invoke(provider, payload, scope=scope)

    assert uncertain.value.transition == "reserve"
    assert uncertain.value.reservation_id
    assert calls == []
    matching = [row for row in usage_log._read_reservation_entries(vault)
                if row.get("id") == uncertain.value.reservation_id]
    assert len(matching) <= 1
    if boundary in {"flush", "fsync"}:
        assert matching and matching[0]["type"] == "reserve"


@pytest.mark.parametrize("boundary", ["write", "flush", "fsync", "local_bookkeeping"])
def test_dispatch_claim_failure_never_enters_provider_or_grants_cleanup_authority(
        vault, monkeypatch, boundary):
    import builtins
    from resource_librarian.operation_liveness import dispatch_is_active

    vault.set_setting("budget", "ceiling_usd", 1.0)
    rid = usage_log.reserve_budget(vault, estimate_usd=0.01, role="lead",
                                   task="dispatch-claim-boundary")["id"]
    calls = []
    path = usage_log.reservation_ledger_path(vault).resolve()

    if boundary == "fsync":
        monkeypatch.setattr(usage_log.os, "fsync", lambda _fd: (_ for _ in ()).throw(
            OSError("injected dispatch claim fsync failure")))
    elif boundary in {"write", "flush"}:
        real_open = builtins.open

        def failing_open(file, mode="r", *args, **kwargs):
            handle = real_open(file, mode, *args, **kwargs)
            if Path(file).resolve() == path and mode == "a":
                return _AppendFailure(handle, boundary)
            return handle

        monkeypatch.setattr(usage_log, "open", failing_open, raising=False)
    else:
        from resource_librarian import operation_liveness
        monkeypatch.setattr(operation_liveness, "remember_started",
                            lambda *_args: (_ for _ in ()).throw(
                                OSError("injected local dispatch bookkeeping failure")))

    with pytest.raises(OSError) as error:
        usage_log.run_budget_dispatch(vault, rid, lambda: calls.append("provider entered"))

    assert calls == []
    assert usage_log.dispatch_claim_not_acquired(error.value) is True
    rows = [row for row in usage_log._read_reservation_entries(vault) if row.get("id") == rid]
    assert rows[0]["type"] == "reserve"
    assert all(row["type"] in {"reserve", "dispatch"} for row in rows)
    if boundary in {"flush", "fsync", "local_bookkeeping"}:
        assert [row["type"] for row in rows] == ["reserve", "dispatch"]
    assert dispatch_is_active(rows, usage_log.vault_spend_key(vault), rid) is False


def test_visible_unconfirmed_release_can_be_confirmed_without_duplicate_transition(vault, monkeypatch):
    rid = usage_log.reserve_budget(vault, estimate_usd=0.01, role="lead", task="chat")["id"]
    sync = usage_log.os.fsync

    def fail_sync(_fd):
        raise OSError("release sync interrupted")

    monkeypatch.setattr(usage_log.os, "fsync", fail_sync)
    with pytest.raises(usage_log.ReservationDurabilityUncertain) as error:
        usage_log.release_budget(vault, rid, why="credentials")
    assert error.value.transition == "release"
    assert error.value.reservation_id == rid
    with pytest.raises(usage_log.ReservationDurabilityUncertain):
        usage_log.release_budget(vault, rid, why="credentials")

    monkeypatch.setattr(usage_log.os, "fsync", sync)
    assert not usage_log.release_budget(vault, rid, why="credentials")
    assert not usage_log.release_budget(vault, rid, why="credentials")
    rows = usage_log._read_reservation_entries(vault)
    assert [row["type"] for row in rows if row["id"] == rid] == ["reserve", "release"]


def test_reservation_replay_cannot_change_recorded_outcome(vault):
    charged = usage_log.reserve_budget(vault, estimate_usd=0.03, role="lead", task="chat")["id"]
    assert usage_log.settle_budget(vault, charged, actual_usd=0.02, request_id="one",
                                  accounted_actual=True)
    assert not usage_log.settle_budget(vault, charged, actual_usd=0.02, request_id="one",
                                      accounted_actual=True)
    with pytest.raises(usage_log.ReservationTransitionConflict):
        usage_log.settle_budget(vault, charged, actual_usd=0.03, request_id="one",
                                accounted_actual=True)
    with pytest.raises(usage_log.ReservationTransitionConflict):
        usage_log.release_budget(vault, charged)
    released = usage_log.reserve_budget(vault, estimate_usd=0.03, role="lead", task="chat")["id"]
    assert usage_log.release_budget(vault, released, why="credentials")
    assert not usage_log.release_budget(vault, released, why="credentials")
    with pytest.raises(usage_log.ReservationTransitionConflict):
        usage_log.settle_budget(vault, released, actual_usd=0.02)
    assert usage_log.committed_usd(vault) == pytest.approx(0.02)


def test_vector_search_does_not_hide_uncertain_embedding_spend(monkeypatch):
    pytest.importorskip("numpy")
    from resource_librarian.embed import VectorSearch

    search = VectorSearch.__new__(VectorSearch)
    search.hosted = False
    search.encode = object()

    def failed_sync():
        raise usage_log.ReservationDurabilityUncertain("embed-reservation", "settle")

    monkeypatch.setattr(search, "sync", failed_sync)
    with pytest.raises(usage_log.ReservationDurabilityUncertain) as error:
        search.search("fixture query")
    assert error.value.reservation_id == "embed-reservation"
