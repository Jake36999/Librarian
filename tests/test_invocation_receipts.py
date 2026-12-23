"""Contract 3, the unified invocation receipt, and the pack prices behind it: every paid call's ledger row carries one receipt shape, each call is counted once,
a chat thread's totals read all three ledgers, and embedding/STT prices come from the reviewed
service pack instead of fixed tables."""
from __future__ import annotations

import json
from datetime import date

import pytest

from resource_librarian import media_router, review_router, service_adapters, tts, usage_log


def _usage_rows(vault):
    rows = []
    for path in sorted(usage_log.UsageLog(vault).folder().glob("usage-*.jsonl")):
        rows += [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    return rows


def _media_rows():
    return [json.loads(line) for line in
            media_router.ledger_path().read_text(encoding="utf-8").splitlines()]


def test_receipt_shape_is_validated():
    receipt = usage_log.invocation_receipt(owner="direct", outcome="ok", delivery="delivered",
                                           reservation_id="r1", estimated_usd=0.02,
                                           actual_usd=0.01, request_id="unavailable")
    assert receipt["owner"] == "direct" and receipt["reservation_id"] == "r1"
    assert receipt["estimated_usd"] == 0.02 and receipt["actual_usd"] == 0.01
    assert "request_id" not in receipt and len(receipt["receipt_id"]) == 16
    with pytest.raises(ValueError):
        usage_log.invocation_receipt(owner="somebody", outcome="ok", delivery="delivered")
    with pytest.raises(ValueError):
        usage_log.invocation_receipt(owner="direct", outcome="ok", delivery="maybe")


def test_direct_call_row_carries_its_reservation_and_counts_once(vault):
    vault.set_setting("budget", "ceiling_usd", 1.0)
    res = usage_log.reserve_budget(vault, estimate_usd=0.03, role="embeddings", task="embed")
    usage_log.record_call(vault, role="embeddings", task="embed", model="m", usd=0.01,
                          session="thread-1", reservation=res, cost_unit="input_tokens",
                          cost_quantity=120)
    usage_log.settle_budget(vault, res["id"], actual_usd=0.01, outcome="charged")
    (row,) = _usage_rows(vault)
    receipt = row["receipt"]
    assert receipt["owner"] == "direct" and receipt["delivery"] == "delivered"
    assert receipt["reservation_id"] == res["id"] and receipt["estimated_usd"] == 0.03
    assert receipt["cost_unit"] == "input_tokens" and receipt["cost_quantity"] == 120
    assert usage_log.budget_details(vault)["committed_usd"] == pytest.approx(0.01)


def test_runtime_row_receipt_names_owner_attempt_and_reservation(vault):
    log = usage_log.UsageLog(vault)
    row = {"plan": {"scope": {"role": "lead", "task_kind": "work", "task_id": "work_abc",
                              "phase": "implement", "session_id": "thread-2"},
                    "route": {"host_id": "deepinfra", "endpoint_fingerprint": "ep1",
                              "requested_model": "m"}},
           "result": {"outcome": "failed", "failure": {"category": "credentials"},
                      "telemetry": {"usage": {"prompt_tokens": 10, "completion_tokens": 2},
                                    "request_id": "unavailable"}},
           "reservation": {"id": "res9", "estimate_usd": 0.004}}
    log.record(row)
    receipt = _usage_rows(vault)[-1]["receipt"]
    assert receipt["owner"] == "work_service" and receipt["attempt"] == "implement"
    assert receipt["delivery"] == "not_sent" and receipt["reservation_id"] == "res9"
    assert receipt["route_fingerprint"] == "ep1" and receipt["session"] == "thread-2"


def test_media_settle_and_release_rows_carry_receipts(vault):
    rid, _ = media_router.reserve(0.05, "video", "m", limit=5.0, vault=vault, session="thread-3")
    media_router.settle(rid, 0.04, vault=vault)
    rid2, _ = media_router.reserve(0.02, "stt", "m", limit=5.0, vault=vault)
    media_router.release(rid2, "credentials", vault=vault)
    settle, release = [r for r in _media_rows() if r["type"] in ("settle", "release")]
    assert settle["receipt"]["owner"] == "media_router"
    assert settle["receipt"]["delivery"] == "delivered" and settle["receipt"]["actual_usd"] == 0.04
    assert settle["receipt"]["estimated_usd"] == 0.05 and settle["session"] == "thread-3"
    assert release["receipt"]["owner"] == "review_router"
    assert release["receipt"]["delivery"] == "not_sent" and release["receipt"]["actual_usd"] == 0.0


def test_session_totals_read_every_ledger_and_count_each_call_once(vault):
    usage_log.record_call(vault, role="stt", task="transcribe", model="m", usd=0.01,
                          session="thread-4")
    rid, _ = media_router.reserve(0.05, "video", "m", limit=5.0, vault=vault, session="thread-4")
    media_router.settle(rid, 0.04, vault=vault)
    tid, _ = tts.reserve(0.002, 100, "m", "message", vault=vault, session="thread-4")
    tts.settle(tid, 0.002, vault=vault)
    other, _ = media_router.reserve(0.05, "video", "m", limit=5.0, vault=vault, session="other")
    media_router.settle(other, 0.05, vault=vault)
    totals = usage_log.session_totals(vault, "thread-4")
    assert totals["calls"] == 3
    assert totals["by_ledger"] == {"usage_log": 0.01, "media": 0.04, "tts": 0.002}
    assert totals["spent_usd"] == pytest.approx(0.052)
    # The library-wide total counts the same calls once each, plus the other thread's.
    assert usage_log.budget_details(vault)["spent_usd"] == pytest.approx(0.102)


def test_embedding_prices_come_from_the_pack():
    selected = service_adapters.binding("embeddings", "deepinfra", "BAAI/bge-m3")
    assert selected.expectation.price_source.startswith("deepinfra-openai-models-listing")
    # 3,000 characters -> 1,000 tokens at $0.01 per million.
    assert service_adapters.estimate_media_cost(selected, {"input_chars": 3000},
                                                today=date(2026, 12, 10)) == pytest.approx(1e-5)
    local = service_adapters.binding("embeddings", "local", "text-embedding-nomic-embed-text-v1.5")
    assert service_adapters.estimate_media_cost(local, {"input_chars": 3000}) == 0.0
    unpriced = service_adapters.binding("embeddings", "deepinfra", "google/embeddinggemma-300m")
    with pytest.raises(service_adapters.ServiceContractError):
        service_adapters.estimate_media_cost(unpriced, {"input_chars": 3000})


def test_both_transcription_paths_share_one_price():
    assert review_router.stt_price_per_second("openai/whisper-large-v3-turbo") == pytest.approx(3.33e-6)
    assert review_router.stt_price_per_second("mistralai/Voxtral-Mini-3B-2507") == pytest.approx(1.66667e-5)
    assert not hasattr(review_router, "STT_PRICES")
    estimate = review_router.stt_estimate("Qwen/Qwen3-ASR-0.6B", audio_bytes=160_000,
                                          duration_hint_s=0)
    assert estimate == pytest.approx(10 * 3.33e-6)
    with pytest.raises(media_router.MediaNotSent):
        review_router.stt_price_per_second("someone/unreviewed-asr")


def test_tts_cap_is_per_library(vault):
    assert tts.cap_usd(vault) == tts.CAP_USD
    vault.set_setting("tts", "cap_usd", 0.5)
    assert tts.cap_usd(vault) == 0.5
    tts.reserve(0.4, 100, "m", "message", vault=vault)
    with pytest.raises(tts.TtsNotSent, match=r"\$0\.50"):
        tts.reserve(0.2, 100, "m", "message", vault=vault)
    vault.set_setting("tts", "cap_usd", "nonsense")
    assert tts.cap_usd(vault) == tts.CAP_USD


# --- contract 2: the capability-offer trace is kept with the usage row ----------------------

def test_offer_trace_is_persisted_bounded_and_read_back(vault):
    log = usage_log.UsageLog(vault)
    offered = [f"tool_{i:03d}" for i in range(120)]
    log.record({"plan": {"scope": {"role": "lead", "task_kind": "chat", "session_id": "thread-5"},
                         "route": {"host_id": "h", "requested_model": "m"}},
                "result": {"outcome": "tool_calls", "telemetry": {"usage": "unavailable"},
                           "tool_calls": [{"name": "tool_001"}, {"name": "not_offered"}]},
                "capability_offer_trace": {
                    "bundle_id": "search", "offered": offered[:40], "offered_count": 40,
                    "omitted_count": 3, "omitted_by_reason": {"external_capped": 3},
                    "omitted_sample": [{"tool": "x", "reason": "y"}] * 25,
                    "external_offered": ["mcp__demo__lookup"], "external_omitted": 3}})
    log.record({"plan": {"scope": {"role": "lead", "session_id": "thread-5"}},
                "result": {"outcome": "completed", "telemetry": {"usage": "unavailable"}},
                "capability_offer_trace": {"bundle_id": "read", "offered": offered,
                                           "offered_count": 120}})
    history = usage_log.offer_history(vault, "thread-5")
    first, second = history["offers"]
    assert first["offer"]["bundle_id"] == "search" and first["offer"]["called"] == ["tool_001", "not_offered"]
    assert first["offer"]["called_not_offered"] == ["not_offered"]
    assert first["offer"]["external_omitted"] == 3 and "omitted_sample" not in first["offer"]
    assert len(second["offer"]["offered"]) == usage_log.MAX_OFFER_NAMES
    assert second["offer"]["offered_count"] == 120
    assert usage_log.offer_history(vault, "other")["offers"] == []


def test_diagnostics_offer_route(vault):
    import threading
    from resource_librarian.app import App, build
    from resource_librarian.keys import KeyStore
    from test_app import Client
    usage_log.UsageLog(vault).record({
        "plan": {"scope": {"role": "lead", "session_id": "thread-6"}},
        "result": {"outcome": "completed", "telemetry": {"usage": "unavailable"}},
        "capability_offer_trace": {"bundle_id": "map", "offered": ["search"], "offered_count": 1}})
    app = App(vault, token="offer-tok", keys=KeyStore(use_keyring=False), broker_timeout=5,
              host_managed=False)
    server = build(app)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        status, body = Client(server, "offer-tok").get("/api/diagnostics/offer?session=thread-6")
        assert status == 200 and body["offers"][0]["offer"]["bundle_id"] == "map"
    finally:
        server.shutdown()
        app.close_runtime()


def test_receipt_carries_parent_cancel_error_envelope_and_review_outcome():
    receipt = usage_log.invocation_receipt(
        owner="invocation_runtime", outcome="provider_error", delivery="unknown",
        parent="work_abc", cancelled=True, review_outcome="no_verdict",
        error={"category": "provider_timeout", "retryable": True, "detail": "x " * 300})
    assert receipt["parent"] == "work_abc" and receipt["cancelled"] is True
    assert receipt["error"]["category"] == "provider_timeout" and receipt["error"]["retryable"] is True
    assert len(receipt["error"]["detail"]) <= 200
    assert receipt["review_outcome"] == "no_verdict"
    plain = usage_log.invocation_receipt(owner="direct", outcome="ok", delivery="delivered")
    assert not {"parent", "cancelled", "error", "review_outcome"} & set(plain)
    with pytest.raises(ValueError):
        usage_log.invocation_receipt(owner="direct", outcome="ok", delivery="delivered",
                                     review_outcome="approved")


def test_runtime_receipt_maps_failure_and_review_task(vault):
    log = usage_log.UsageLog(vault)
    log.record({"plan": {"scope": {"role": "oracle", "task_kind": "review", "session_id": "t-9",
                                   "task_id": "work_123"}},
                "result": {"outcome": "failed", "telemetry": {"usage": "unavailable"},
                           "failure": {"category": "provider_timeout", "retryable": True,
                                       "message": "the provider did not answer in time"}}})
    log.record({"plan": {"scope": {"role": "oracle", "task_kind": "review", "session_id": "t-9"}},
                "result": {"outcome": "completed", "telemetry": {"usage": "unavailable"}}})
    lines = [json.loads(l) for l in log.today_path().read_text(encoding="utf-8").splitlines()]
    failed, ok = lines[-2]["receipt"], lines[-1]["receipt"]
    assert failed["error"] == {"category": "provider_timeout", "retryable": True,
                               "detail": "the provider did not answer in time"}
    assert failed["parent"] == "work_123" and failed["review_outcome"] == "no_verdict"
    assert ok["review_outcome"] == "returned" and "error" not in ok


def test_offer_history_attaches_callable_and_result_states(vault):
    log = usage_log.UsageLog(vault)
    log.record({"plan": {"scope": {"role": "lead", "session_id": "thread-r"}},
                "result": {"outcome": "tool_calls", "telemetry": {"usage": "unavailable"},
                           "tool_calls": [{"name": "search"}, {"name": "write_note"}]},
                "capability_offer_trace": {"bundle_id": "map", "offered": ["search", "write_note"],
                                           "offered_count": 2}})
    usage_log.record_call_results(vault, "thread-r", [{"tool": "search", "result": "ok"}])
    usage_log.record_call_results(vault, "thread-r", [{"tool": "write_note", "result": "refused",
                                                       "refused": "phase_closed"}])
    usage_log.record_call_results(vault, "thread-r", [{"tool": "x", "result": "bogus"}])
    offer = usage_log.offer_history(vault, "thread-r")["offers"][0]["offer"]
    assert offer["results"] == [
        {"tool": "search", "callable": True, "result": "ok"},
        {"tool": "write_note", "callable": False, "result": "refused", "refused": "phase_closed"}]
    assert usage_log.spent_usd(vault) == 0.0
    summary = usage_log.UsageLog(vault).summary()
    assert sum(v["calls"] for v in summary.values()) == 1   # result rows are not calls
