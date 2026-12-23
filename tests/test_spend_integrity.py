"""Spend-cap integrity fixes: N1 charged-without-cost
keeps its liability, N2 unreadable side ledgers fail closed, N3 untagged media rows count
against the library ceiling, N4 OCR never leaks in-flight reservations."""
from __future__ import annotations

import json
import types

import pytest

from resource_librarian import media_router, ocr, providers, usage_log
from resource_librarian.model_invocation import (InvocationPayload, InvocationRuntime,
                                                 InvocationScope, TaskContract)
from resource_librarian.providers import Reply


# --- N1 ------------------------------------------------------------------------------

def test_charged_without_actual_cost_keeps_the_reservation_as_liability(vault):
    vault.set_setting("budget", "ceiling_usd", 1.0)
    res = usage_log.reserve_budget(vault, estimate_usd=0.03, role="lead", task="t")
    assert usage_log.settle_budget(vault, res["id"], outcome="charged") is True
    details = usage_log.budget_details(vault)
    assert details["reserved_usd"] == 0.0
    assert details["committed_usd"] == pytest.approx(0.03)


def test_charged_with_actual_cost_clears_liability_and_counts_the_cost_once(vault):
    vault.set_setting("budget", "ceiling_usd", 1.0)
    res = usage_log.reserve_budget(vault, estimate_usd=0.03, role="ocr", task="page")
    usage_log.record_call(vault, role="ocr", task="page", tokens_in=10, tokens_out=5, usd=0.004)
    usage_log.settle_budget(vault, res["id"], actual_usd=0.004, outcome="charged")
    assert usage_log.budget_details(vault)["committed_usd"] == pytest.approx(0.004)


def test_priced_cleanup_row_without_cost_is_counted_once(vault):
    """The scan prices a cleanup row from the cleanup rates; the settle uses that same figure."""
    vault.set_setting("budget", "ceiling_usd", 1.0)
    vault.set_setting("budget", "cleanup_usd_per_mtok_in", 1.0)
    vault.set_setting("budget", "cleanup_usd_per_mtok_out", 2.0)
    res = usage_log.reserve_budget(vault, estimate_usd=0.05, role="cleanup", task="pdf_to_markdown")
    usage_log.record_call(vault, role="cleanup", task="pdf_to_markdown", tokens_in=1000,
                          tokens_out=500, usd=None)
    priced = (1000 * 1.0 + 500 * 2.0) / 1e6
    usage_log.settle_budget(vault, res["id"], actual_usd=priced, outcome="charged")
    assert usage_log.budget_details(vault)["committed_usd"] == pytest.approx(priced)


def test_invocation_without_reported_cost_holds_the_estimate(vault):
    vault.set_setting("budget", "ceiling_usd", 0.05)
    log = usage_log.UsageLog(vault)
    runtime = InvocationRuntime(trace_sink=log.record, budget_vault=vault,
                                cost_estimator=lambda _plan, _payload: 0.02)
    payload = InvocationPayload.from_legacy("sys", [{"role": "user", "content": "hi"}], [])
    scope = InvocationScope(role="lead", task=TaskContract(id="n1", kind="chat"))

    class NoCost(providers.Scripted):
        def chat(self, system, messages, tools, max_tokens=4096, temperature=None):
            return Reply(text="ok", model="scripted",
                         usage={"prompt_tokens": 10, "completion_tokens": 5})

    runtime.invoke(NoCost(lambda s, m, t: Reply(text="ok")), payload, scope=scope)
    runtime.invoke(NoCost(lambda s, m, t: Reply(text="ok")), payload, scope=scope)
    assert usage_log.committed_usd(vault) == pytest.approx(0.04)
    # Before N1 both settles released to $0 and this third call went through.
    with pytest.raises(usage_log.BudgetCeilingError):
        runtime.invoke(NoCost(lambda s, m, t: Reply(text="ok")), payload, scope=scope)


# --- N2 / N3 --------------------------------------------------------------------------

def test_missing_side_ledgers_count_as_zero(vault):
    vault.set_setting("budget", "ceiling_usd", 0.10)
    assert not media_router.ledger_path().exists()
    res = usage_log.reserve_budget(vault, estimate_usd=0.05, role="lead", task="fresh")
    assert res["committed_before_usd"] == 0.0


def test_corrupt_media_ledger_fails_closed(vault):
    vault.set_setting("budget", "ceiling_usd", 0.10)
    path = media_router.ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"type": "charge", "cost_usd": 0.01}\n{not json\n', encoding="utf-8")
    with pytest.raises(usage_log.BudgetCeilingError, match="media spend ledger could not be read"):
        usage_log.reserve_budget(vault, estimate_usd=0.01, role="lead", task="blocked")


def test_untagged_media_row_counts_against_the_library_ceiling(vault):
    vault.set_setting("budget", "ceiling_usd", 0.10)
    path = media_router.ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"type": "charge", "cost_usd": 0.08, "service": "video",
                                "model": "m"}) + "\n", encoding="utf-8")
    details = usage_log.budget_details(vault)
    assert details["by_ledger"]["media"] == pytest.approx(0.08)
    assert details["shared_untagged_usd"] == pytest.approx(0.08)
    with pytest.raises(usage_log.BudgetCeilingError):
        usage_log.reserve_budget(vault, estimate_usd=0.05, role="lead", task="over")


def test_status_reports_an_unreadable_ledger_and_stays_closed(vault):
    """N2 refined (2026-12-10): the status readers report a broken side ledger instead of
    raising, show the ceiling as reached, and the paid-call gate still refuses."""
    vault.set_setting("budget", "ceiling_usd", 0.10)
    path = media_router.ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{not json\n', encoding="utf-8")
    details = usage_log.budget_details(vault)
    assert details["ledger_unreadable"] and details["ledger_unreadable"][0].startswith("media:")
    assert details["over"] is True and details["remaining_usd"] == 0.0
    assert usage_log.spent_usd(vault) == 0.0
    assert usage_log.UsageLog(vault).over_ceiling() is True
    with pytest.raises(usage_log.BudgetCeilingError):
        usage_log.committed_usd(vault)


# --- N4 -------------------------------------------------------------------------------

def test_ocr_settles_in_flight_pages_when_a_later_reservation_fails(vault, tmp_path, monkeypatch):
    monkeypatch.setattr(ocr, "render_page", lambda path, i: b"png")
    extracted = types.SimpleNamespace(error="", pages=["", "", ""])
    finished = []

    class Reader:
        concurrency = 1
        last_response = {}

        def page_text(self, png):
            return "text"

    def reserve(i, png):
        if i == 1:
            raise usage_log.UnpricedModelError("price vanished mid-run")
        return {"id": f"r{i}"}

    def finish(i, token, metadata, exc):
        finished.append((i, token["id"], exc is None))

    with pytest.raises(usage_log.UnpricedModelError):
        ocr.read_pdf(vault, tmp_path / "x.pdf", Reader(), extracted=extracted,
                     reserve_page=reserve, finish_page=finish)
    assert finished == [(0, "r0", True)]


def test_ocr_page_callback_type_error_is_not_retried(vault, tmp_path, monkeypatch):
    monkeypatch.setattr(ocr, "render_page", lambda path, i: b"png")
    extracted = types.SimpleNamespace(error="", pages=[""])
    calls = []

    class Reader:
        concurrency = 1
        last_response = {}

        def page_text(self, png):
            return "text"

    def on_page(i, value, meta=None):
        calls.append(i)
        raise TypeError("a bug inside the callback")

    with pytest.raises(TypeError):
        ocr.read_pdf(vault, tmp_path / "x.pdf", Reader(), extracted=extracted, on_page=on_page)
    assert calls == [0]
