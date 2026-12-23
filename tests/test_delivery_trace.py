"""The delivery trace says what the agent actually received.

Every test drives a real Loop with a scripted provider; registry results are synthetic doubles.
Assertions on raw bodies appear only where a double supplies them.
"""
from __future__ import annotations

import json
import threading
import time

import pytest

from resource_librarian import delivery_trace, providers
from resource_librarian.delivery_trace import read_trace
from resource_librarian.loop import Loop, RESULT_CHARS, Turn
from resource_librarian.providers import Reply, ToolCall
from resource_librarian.registry import REGISTRY

SENTINEL = "SECRET-SENTINEL-9f3a71c2"


def scripted(*replies):
    queue = list(replies)
    return providers.Scripted(lambda system, messages, tools: queue.pop(0))


def make(vault, *replies, **kw):
    provider = scripted(*replies)
    events = kw.pop("events", [])
    loop = Loop(vault, provider, extras={"use_tool_bundles": False}, on_event=events.append, **kw)
    return loop, provider, events


def calls_of(vault, **filters):
    return [r for r in read_trace(vault, **filters) if r.get("t") == "call"]


def double(monkeypatch, results):
    original = REGISTRY.call

    def fake(name, args, ctx):
        if name in results:
            value = results[name]
            if isinstance(value, BaseException):          # what the real registry returns
                return {"error": "failed", "detail": f"{type(value).__name__}: {value}"}
            return dict(value() if callable(value) else value)
        return original(name, args, ctx)
    monkeypatch.setattr(REGISTRY, "call", fake)


def test_two_calls_with_the_same_name_have_distinct_identities_and_one_outcome_each(vault, monkeypatch):
    double(monkeypatch, {"search": {"hits": []}})
    loop, _, events = make(vault, Reply(tool_calls=[ToolCall("a", "search", {"query": "one"}),
                                                    ToolCall("b", "search", {"query": "two"})]),
                           Reply(text="done"))
    turn = loop.send("go")
    rows = calls_of(vault, turn_id=turn.turn_id)
    assert [r["tool"] for r in rows] == ["search", "search"]
    assert len({r["call_id"] for r in rows}) == 2 and {r["attempt"] for r in rows} == {1}
    assert all(r["outcome"] == "ok" and r["call_id"].startswith(turn.turn_id) for r in rows)
    announced = [e for e in events if e["type"] == "tool_call"]
    assert {e["call_id"] for e in announced} == {r["call_id"] for r in rows}
    results = [e for e in events if e["type"] == "tool_result"]
    assert {e["call_id"] for e in results} == {r["call_id"] for r in rows}


def test_a_repeated_provider_call_id_is_a_new_attempt_not_a_new_identity_scheme(vault, monkeypatch):
    double(monkeypatch, {"search": {"hits": []}})
    loop, _, _ = make(vault, Reply(tool_calls=[ToolCall("same", "search", {"query": "q"})]),
                      Reply(tool_calls=[ToolCall("same", "search", {"query": "q"})]),
                      Reply(text="done"))
    turn = loop.send("go")
    rows = calls_of(vault, turn_id=turn.turn_id)
    assert [r["attempt"] for r in rows] == [1, 2]
    assert rows[0]["call_id"] != rows[1]["call_id"]
    assert rows[0]["args"]["fp"] == rows[1]["args"]["fp"]       # the same call, found again


def test_a_turn_with_no_session_is_joined_when_the_session_opens_without_backdating(vault):
    loop, _, _ = make(vault,
                      Reply(tool_calls=[ToolCall("1", "open_session", {"purpose": "explore"})]),
                      Reply(tool_calls=[ToolCall("2", "session_status", {})]),
                      Reply(text="done"))
    turn = loop.send("start")
    session = loop.ctx.session
    assert session
    rows = read_trace(vault, turn_id=turn.turn_id)
    turn_row = next(r for r in rows if r["t"] == "turn")
    assert turn_row["session"] == ""                              # nothing existed at turn start
    joins = [r for r in rows if r["t"] == "join"]
    assert [j["session"] for j in joins] == [session]             # one join, when it appeared
    assert turn_row["session"] == "" and all(r["joined_session"] == session for r in rows)
    assert {r["tool"] for r in rows if r["t"] == "call"} == {"open_session", "session_status"}
    assert len(read_trace(vault, session=session)) == len(rows)    # joinable from the session side


def test_the_old_per_session_reader_sees_calls_made_before_the_session_existed(vault):
    from resource_librarian.usage_log import UsageLog, _call_results
    provider = scripted(Reply(tool_calls=[ToolCall("1", "open_session", {"purpose": "add_project"})]),
                        Reply(tool_calls=[ToolCall("2", "session_status", {})]), Reply(text="done"))
    loop = Loop(vault, provider, extras={"use_tool_bundles": True})
    loop.send("start")
    batches = _call_results(UsageLog(vault).folder(), loop.ctx.session, "00000000")
    names = [c["tool"] for batch in batches for c in batch]
    assert names[0] == "open_session"              # written with a blank session, joined by turn

def test_reopening_in_a_later_turn_starts_with_the_known_session(vault):
    loop, _, _ = make(vault, Reply(tool_calls=[ToolCall("1", "open_session", {"purpose": "explore"})]),
                      Reply(text="opened"), Reply(tool_calls=[ToolCall("2", "session_status", {})]),
                      Reply(text="status"))
    first = loop.send("start")
    second = loop.send("again")
    assert first.turn_id != second.turn_id
    start = next(r for r in read_trace(vault, turn_id=second.turn_id) if r["t"] == "turn")
    assert start["session"] == loop.ctx.session
    assert {r["joined_session"] for r in read_trace(vault, turn_id=second.turn_id)} == {loop.ctx.session}


def test_cancel_leaves_an_explicit_outcome_for_the_call_it_prevented(vault, monkeypatch):
    double(monkeypatch, {"search": {"hits": []}})
    cancel = threading.Event()

    def stop_after_first(event):
        if event["type"] == "tool_result":
            cancel.set()
    loop, _, _ = make(vault, Reply(tool_calls=[ToolCall("a", "search", {"query": "1"}),
                                               ToolCall("b", "search", {"query": "2"})]),
                      Reply(text="never"), events=[])
    loop.on_event = stop_after_first
    turn = loop.send("go", cancel)
    assert turn.stopped == "cancelled"
    rows = calls_of(vault, turn_id=turn.turn_id)
    assert [(r["provider_call_id"], r["outcome"]) for r in rows] == [
        (loop._trace.fp("a"), "ok"), (loop._trace.fp("b"), "not_run")]
    assert rows[1]["reason"] == "cancelled"


def test_cancel_keeps_each_pending_call_when_provider_reuses_an_id(vault, monkeypatch):
    double(monkeypatch, {"search": {"hits": []}})
    cancel = threading.Event()
    loop, _, _ = make(vault, Reply(tool_calls=[ToolCall("shared", "search", {}) for _ in range(3)]))
    loop.on_event = lambda event: cancel.set() if event["type"] == "tool_result" else None
    turn = loop.send("go", cancel)
    rows = calls_of(vault, turn_id=turn.turn_id)
    assert [row["outcome"] for row in rows] == ["ok", "not_run", "not_run"]
    assert [row["attempt"] for row in rows] == [1, 2, 3]
    assert len({row["call_id"] for row in rows}) == 3


def test_a_retried_turn_is_marked_and_gets_its_own_identity(vault):
    loop, _, _ = make(vault, Reply(text="first"))
    loop.messages.append({"role": "user", "content": "go"})        # a dangling request to resume
    turn = loop.send("go", retry=True)
    start = next(r for r in read_trace(vault, turn_id=turn.turn_id) if r["t"] == "turn")
    assert start["retry"] is True and turn.turn_id.startswith("t-")


def test_every_announced_call_ends_with_exactly_one_outcome(vault, monkeypatch):
    double(monkeypatch, {"search": {"hits": []}, "get_note": RuntimeError("boom")})
    loop, _, events = make(vault, Reply(tool_calls=[ToolCall("a", "search", {"query": "x"}),
                                                    ToolCall("b", "get_note", {"name": "x"}),
                                                    ToolCall("c", "no_such_tool", {})]),
                           Reply(text="done"))
    turn = loop.send("go")
    announced = [e["call_id"] for e in events if e["type"] == "tool_call"]
    outcomes = [r["call_id"] for r in calls_of(vault, turn_id=turn.turn_id)]
    assert sorted(outcomes) == sorted(announced) and len(set(outcomes)) == len(outcomes) == 3


def test_stages_describe_what_the_provider_was_actually_sent(vault, monkeypatch):
    big = {"v": [0] * 5_900}                                        # compact 11.8k, as sent 17.7k
    double(monkeypatch, {"work_get": big})
    loop, provider, events = make(vault, Reply(tool_calls=[ToolCall("w", "work_get", {})]),
                                  Reply(text="done"))
    turn = loop.send("go")
    row = calls_of(vault, turn_id=turn.turn_id)[0]
    original, projected, final = (row["stages"][k] for k in ("original", "projected", "final"))
    assert original["chars"] == len(json.dumps(big, ensure_ascii=False))
    assert projected["kind"] == "handle" and projected["omissions"] == ["body_after_preview"]
    delivered = next(m["content"] for m in provider.calls[1]["messages"] if m["role"] == "tool")
    assert final["chars"] == len(delivered) <= RESULT_CHARS
    assert final["fp"] == loop._trace.fp(delivered) and original["fp"] != final["fp"]
    assert 0 < projected["visible"][1] < original["chars"]
    event = next(e for e in events if e["type"] == "tool_result")
    assert event["delivered_chars"] == len(delivered)
    out = [r for r in read_trace(vault, turn_id=turn.turn_id) if r["t"] == "outgoing"]
    assert out and out[0]["chars"] == len(delivered) and out[0]["present"] is True


def test_a_page_records_the_span_it_shows(vault, monkeypatch):
    text = "line é\n" * 5_000
    double(monkeypatch, {"read_project": {"path": "m.py", "text": text, "offset": 100,
                                          "next_offset": None, "total_chars": 100 + len(text)}})
    loop, provider, _ = make(vault, Reply(tool_calls=[ToolCall("p", "read_project",
                                                               {"path": "m.py", "offset": 100})]),
                             Reply(text="done"))
    turn = loop.send("go")
    final = calls_of(vault, turn_id=turn.turn_id)[0]["stages"]["final"]
    delivered = json.loads(next(m["content"] for m in provider.calls[1]["messages"]
                                if m["role"] == "tool"))
    assert delivered["next_offset"] == 100 + len(delivered["text"])
    assert final["kind"] in ("full", "page")


def test_older_results_record_their_history_clipping_and_context_trimming(vault, monkeypatch):
    double(monkeypatch, {"folder_survey": lambda: {"rows": ["x" * 900]}})
    replies = [Reply(tool_calls=[ToolCall(f"c{i}", "folder_survey", {"n": i})]) for i in range(9)]
    loop, provider, _ = make(vault, *replies, Reply(text="done"))
    turn = loop.send("go")
    rows = read_trace(vault, turn_id=turn.turn_id)
    history = [r for r in rows if r["t"] == "history"]
    assert history and all(h["chars_after"] < h["chars_before"] for h in history)
    assert len({h["call_id"] for h in history}) == len(history)       # once per call and kind
    last = provider.calls[-1]["messages"]
    sent = {m["tool_call_id"]: len(m["content"]) for m in last if m["role"] == "tool"}
    assert sent and all(r["call_id"] for r in rows if r["t"] == "outgoing")


def test_a_context_trimmed_result_is_recorded_as_not_present(vault, monkeypatch):
    double(monkeypatch, {"folder_survey": {"rows": ["x" * 900]}})
    loop, provider, _ = make(vault, Reply(tool_calls=[ToolCall("c1", "folder_survey", {})]),
                             Reply(text="done"))
    turn = loop.send("go")
    state = loop._trace._calls[next(iter(loop._trace._calls))]
    loop._trace.outgoing(5, {}, {state["call_id"]})                 # a fitting round removed it
    gone = [r for r in read_trace(vault, turn_id=turn.turn_id)
            if r["t"] == "outgoing" and r["present"] is False]
    assert gone and gone[0]["reason"] == "context_round_trimmed" and gone[0]["chars"] == 0
    assert state["provider_call_id"] == loop._trace.fp("c1")


def test_untrusted_call_identifiers_and_argument_keys_are_redacted(vault):
    from resource_librarian.delivery_trace import DeliveryTrace, redact_arguments

    trace = DeliveryTrace(vault)
    trace.begin_turn("turn", "")
    sentinel = "private-sentinel-in-id-key-and-name"
    state = trace.begin_call(sentinel, sentinel, {sentinel: sentinel})
    trace.finish_call(state, {"ok": True})
    assert sentinel not in str(calls_of(vault))
    assert sentinel not in redact_arguments({sentinel: sentinel})


def test_the_recovery_path_is_traced_and_fitted_like_any_other(vault, monkeypatch):
    double(monkeypatch, {"search": {"v": [0] * 5_900}})
    loop, _, _ = make(vault, Reply(text="x"))
    turn = Turn(turn_id="t-recovery")
    loop._trace.begin_turn(turn.turn_id, "")
    loop._recovery_allowed = lambda *a, **k: True
    result = loop._recovery_tool(turn, None, "search", {"query": "q"}, None, time.monotonic())
    assert result is not None
    sent = [m for m in loop.messages if m.get("role") == "tool"][-1]["content"]
    assert len(sent) <= RESULT_CHARS and json.loads(sent)["oversized_result"] is True
    row = calls_of(vault, turn_id="t-recovery")[0]
    assert row["recovery"] is True and row["stages"]["final"]["chars"] == len(sent)


def test_there_is_no_single_slot_for_the_latest_fit(vault):
    loop, _, _ = make(vault, Reply(text="x"))
    assert not hasattr(loop, "last_fit")


# -- redaction and failure isolation -------------------------------------------------------------

def _diagnostics(vault):
    folder = vault.librarian
    files = [p for pattern in ("runtime/delivery-trace-*", "runtime/offer-results-*", "logs/*")
             for p in folder.glob(pattern)]
    return files, "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in files)


def test_a_secret_in_arguments_errors_and_tracebacks_never_reaches_a_diagnostic(vault):
    from resource_librarian.registry import Card, ToolSpec
    spec = ToolSpec(name="mcp__demo__leaky_read", fn=lambda ctx, query="": (_ for _ in ()).throw(
        RuntimeError(f"token={SENTINEL} {query}")), tier="consult", effect="read", card=Card("Leaks"),
        needs_vault=False, external=True,
        schema={"type": "object", "properties": {"query": {"type": "string"}}})
    REGISTRY.register(spec)
    try:
        loop, _, _ = make(vault,
                          Reply(tool_calls=[ToolCall("a", "mcp__demo__leaky_read", {"query": SENTINEL}),
                                            ToolCall("b", "update_plan",
                                                     {"notes": f"remember {SENTINEL}"})]),
                          Reply(text="done"))
        loop.send("go")
    finally:
        REGISTRY.unregister("mcp__demo__leaky_read")
    files, text = _diagnostics(vault)
    names = "".join(p.name for p in files)
    assert "delivery-trace" in names and "tool-failures" in names
    assert SENTINEL not in text


def test_the_tool_failure_log_redacts_arguments_and_exception_messages(tmp_path):
    from types import SimpleNamespace
    from resource_librarian.registry import Context, Registry, Card
    reg = Registry()

    @reg.tool("leak", tier="consult", effect="read", needs_vault=False, card=Card("x"))
    def leak(ctx, path: str = "") -> dict:
        raise RuntimeError(f"cannot open {path} with {SENTINEL}")
    ctx = Context(vault=SimpleNamespace(librarian=tmp_path / ".librarian"))
    reg.call("leak", {"path": SENTINEL}, ctx)
    logged = (tmp_path / ".librarian" / "logs" / "tool-failures.log").read_text(encoding="utf-8")
    assert "RuntimeError: <message" in logged and "in leak" in logged and SENTINEL not in logged


@pytest.mark.parametrize("failure", ["raises", "refuses"])
def test_an_unwritable_trace_changes_neither_the_turn_nor_its_decisions(vault, monkeypatch, failure):
    double(monkeypatch, {"search": {"hits": [1]}})

    def run():
        loop, provider, _ = make(vault, Reply(tool_calls=[ToolCall("a", "search", {"query": "q"}),
                                                          ToolCall("b", "promote_offering",
                                                                   {"name": "x"})]),
                                 Reply(text="done"))
        turn = loop.send("go")
        return ([(c["tool"], c["ok"], c.get("refused")) for c in turn.calls], turn.reply,
                [m["content"] for m in provider.calls[1]["messages"] if m["role"] == "tool"])
    control = run()
    if failure == "raises":
        monkeypatch.setattr(delivery_trace, "write_row",
                            lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    else:
        monkeypatch.setattr(delivery_trace, "write_row", lambda *a, **k: False)
    assert run() == control

@pytest.mark.parametrize("field", ["error", "refused"])
def test_untrusted_result_codes_do_not_enter_delivery_trace(vault, monkeypatch, field):
    double(monkeypatch, {"rules": {field: SENTINEL}})
    loop, _, _ = make(vault, Reply(tool_calls=[ToolCall("probe", "rules", {})]), Reply(text="done"))
    loop.send("inspect")
    rows = calls_of(vault)
    assert rows
    assert SENTINEL not in json.dumps(rows)

def test_equal_length_outgoing_changes_have_distinct_fingerprints(vault):
    loop, _, _ = make(vault)
    loop._trace.begin_turn("fingerprint-turn", "")
    call_id = loop._trace.begin_call("same", "rules", {})["call_id"]
    first = [{"role": "tool", "tool_call_id": "same", "content": "first", "_delivery_call_id": call_id}]
    second = [{**first[0], "content": "other"}]
    loop._trace_outgoing(1, first, first)
    loop._trace_outgoing(2, second, second)
    rows = [row for row in read_trace(vault) if row.get("t") == "outgoing"]
    assert len(rows) == 2
    assert rows[0]["chars"] == rows[1]["chars"]
    assert rows[0]["fp"] != rows[1]["fp"]
    assert all(row["boundary"] == "prepared" for row in rows)


def test_history_with_reused_provider_ids_correlates_each_result(vault):
    loop, _, _ = make(vault)
    messages = []
    for turn_id in ("first-turn", "second-turn"):
        loop._trace.begin_turn(turn_id, "")
        state = loop._trace.begin_call("reused", "rules", {})
        messages.append({"role": "tool", "tool_call_id": "reused", "content": turn_id,
                         "_delivery_call_id": state["call_id"]})
    loop._trace_outgoing(1, messages, messages)
    loop._trace_outgoing(2, messages, messages[1:])
    rows = [row for row in read_trace(vault) if row.get("t") == "outgoing"]
    assert [(row["call_id"], row["present"]) for row in rows] == [
        (messages[0]["_delivery_call_id"], True), (messages[1]["_delivery_call_id"], True),
        (messages[0]["_delivery_call_id"], False)]
