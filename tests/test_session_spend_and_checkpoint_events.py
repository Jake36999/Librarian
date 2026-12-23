"""R7: spend is attributed to the chat session that made it, and the
chat Loop's checkpoints reach the UI as checkpoint_created events."""
from __future__ import annotations

import pytest

from resource_librarian import providers, usage_log
from resource_librarian.app import App
from resource_librarian.keys import KeyStore
from resource_librarian.model_invocation import (InvocationPayload, InvocationRuntime,
                                                 InvocationScope, TaskContract)
from resource_librarian.providers import Reply


def _invoke(vault, log, session, cost):
    runtime = InvocationRuntime(trace_sink=log.record, budget_vault=vault,
                                cost_estimator=lambda _p, _pl: 0.01)
    payload = InvocationPayload.from_legacy("sys", [{"role": "user", "content": "hi"}], [])
    scope = InvocationScope(role="lead", task=TaskContract(id="t", kind="chat"), session_id=session)

    class Priced(providers.Scripted):
        def chat(self, system, messages, tools, max_tokens=4096, temperature=None):
            return Reply(text="ok", model="scripted",
                         usage={"prompt_tokens": 10, "completion_tokens": 5, "estimated_cost_usd": cost})

    runtime.invoke(Priced(lambda s, m, t: Reply(text="ok")), payload, scope=scope)


def test_usage_rows_carry_the_session_and_totals_are_per_session(vault):
    vault.set_setting("budget", "ceiling_usd", 1.0)
    log = usage_log.UsageLog(vault)
    _invoke(vault, log, "s-one", 0.003)
    _invoke(vault, log, "s-one", 0.004)
    _invoke(vault, log, "s-two", 0.010)
    one = usage_log.session_totals(vault, "s-one")
    assert one["calls"] == 2 and one["spent_usd"] == pytest.approx(0.007)
    assert usage_log.session_totals(vault, "s-two")["spent_usd"] == pytest.approx(0.010)
    assert usage_log.session_totals(vault, "")["calls"] == 0


def test_budget_status_adds_the_session_block_only_when_asked(vault):
    vault.set_setting("budget", "ceiling_usd", 1.0)
    _invoke(vault, usage_log.UsageLog(vault), "s-one", 0.002)
    app = App(vault, token="tok", keys=KeyStore(use_keyring=False), broker_timeout=5, host_managed=False)
    try:
        assert "session" not in app.budget_status()
        status = app.budget_status("s-one")
        assert status["session"]["spent_usd"] == pytest.approx(0.002)
        assert status["committed_usd"] == pytest.approx(0.002)
    finally:
        app.close_runtime()


def test_a_chat_tool_result_with_a_checkpoint_announces_it(vault, monkeypatch):
    app = App(vault, token="tok", keys=KeyStore(use_keyring=False), broker_timeout=5, host_managed=False)
    try:
        published = []
        monkeypatch.setattr(app.hub, "publish", published.append)
        checkpoint = {"id": "cp-1", "type": "macro_expansion"}
        app._chat_event({"type": "tool_result", "tool": "macro_run",
                         "result": {"status": "awaiting_checkpoint", "checkpoint": checkpoint}})
        app._chat_event({"type": "tool_result", "tool": "search", "result": {"hits": []}})
        types = [e["type"] for e in published]
        assert types == ["tool_result", "checkpoint_created", "tool_result"]
        assert published[1]["checkpoint"] == checkpoint
    finally:
        app.close_runtime()
