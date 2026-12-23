import json
import threading
import time

import pytest

from resource_librarian import tools  # noqa: F401
from resource_librarian.broker import Broker
from resource_librarian.registry import REGISTRY, Context
from resource_librarian.session import SessionStore

from conftest import add_source


@pytest.fixture
def library(vault):
    add_source(vault.root, "osquery", "Query operating system state with SQL.")
    return vault


def ctx(vault, broker, session=""):
    return Context(tier="contribute", vault=vault, session=session or None,
                   extras={"broker": broker})


def to_find(c):
    REGISTRY.call("open_session", {"purpose": "apply"}, c)
    REGISTRY.call("update_plan", {"fields": {"question": "q"}}, c)
    assert REGISTRY.call("advance", {}, c)["moved"] == "find"


def call_in_thread(name, args, context):
    box = {}
    thread = threading.Thread(target=lambda: box.update(REGISTRY.call(name, args, context)))
    thread.start()
    return thread, box


def wait_for_pending(broker, n=1):
    for _ in range(200):
        if len(broker.pending()) >= n:
            return broker.pending()
        time.sleep(0.01)
    raise AssertionError("no pending request appeared")


def test_reads_are_never_asked(library):
    broker = Broker("ask")
    assert REGISTRY.call("search", {"query": "osquery"}, ctx(library, broker))["results"]
    assert broker.pending() == []


def test_plan_mode_denies_writes_but_lets_the_model_plan(library):
    broker = Broker("plan")
    c = ctx(library, broker)
    assert REGISTRY.call("open_session", {"purpose": "explore", "question": "q"}, c)["opened"]
    assert "error" not in REGISTRY.call("update_plan", {"fields": {"notes": "n"}}, c)
    denied = REGISTRY.call("queue_source", {"ref": "a/b"}, c)
    assert denied["refused"] == "PERMISSION_DENIED" and "Plan mode" in denied["detail"]


def test_ask_waits_for_a_person_and_the_listener_hears(library):
    broker = Broker("ask")
    heard = []
    broker.subscribe(heard.append)
    thread, box = call_in_thread("queue_source", {"ref": "a/b"}, ctx(library, broker))
    request = wait_for_pending(broker)[0]
    assert request["tool"] == "queue_source" and request["arguments"]["ref"] == "a/b"
    assert heard[0]["type"] == "permission_request"
    broker.answer(request["id"], "allow_once")
    thread.join(5)
    assert box["waiting"] == 1
    assert [e["type"] for e in heard] == ["permission_request", "permission_decided"]


def test_work_create_stays_behind_ask_and_creates_only_a_draft(vault):
    """Offering ticket intake to the Lead must not bypass the normal write checkpoint."""
    from resource_librarian.work_service import WorkService

    broker = Broker("ask")
    service = WorkService(vault)
    c = Context(tier="contribute", vault=vault,
                extras={"broker": broker, "work_service": service})
    spec = {"objective": "Collect one fixture extract", "owner": "person",
            "type": "research_extraction", "acceptance": ["one supported extract"],
            "sources": [{"id": "fixture", "reason": "exercise draft intake",
                         "tool": "read_file", "arguments": {"path": "evidence.txt"}}],
            "budget": {"usd": 1, "seconds": 60, "calls": 1, "output_tokens": 256}}

    thread, denied = call_in_thread("work_create", {"spec": spec, "request_key": "ask-denied"}, c)
    request = wait_for_pending(broker)[0]
    assert request["tool"] == "work_create"
    assert service.list()["tickets"] == []
    broker.answer(request["id"], "deny")
    thread.join(5)
    assert not thread.is_alive()
    assert denied["refused"] == "PERMISSION_DENIED"
    assert service.list()["tickets"] == []

    thread, allowed = call_in_thread("work_create", {"spec": spec, "request_key": "ask-allowed"}, c)
    request = wait_for_pending(broker)[0]
    broker.answer(request["id"], "allow_once")
    thread.join(5)
    assert not thread.is_alive()
    assert allowed["status"] == "draft"
    assert allowed["usage"] == {"spent_usd": 0.0, "reserved_usd": 0.0, "calls": 0}
    assert service.list()["tickets"][0]["status"] == "draft"


def test_mode_switch_releases_waiting_actions_without_resubmission(library):
    """M5 acceptance: a mode switch releases or denies a waiting action."""
    broker = Broker("ask")
    c = ctx(library, broker)
    first, box1 = call_in_thread("queue_source", {"ref": "a/one"}, c)
    second, box2 = call_in_thread("queue_source", {"ref": "a/two"}, c)
    wait_for_pending(broker, 2)
    switched = broker.set_mode("auto")
    first.join(5)
    second.join(5)
    assert len(switched["released"]) == 2 and "error" not in box1 and "error" not in box2
    broker.set_mode("ask")
    third, box3 = call_in_thread("queue_source", {"ref": "a/three"}, c)
    wait_for_pending(broker)
    assert broker.set_mode("plan")["denied"]
    third.join(5)
    assert box3["refused"] == "PERMISSION_DENIED" and "switch to plan" in box3["detail"]


def test_allow_for_session_and_tool_settings(library):
    broker = Broker("ask")
    c = ctx(library, broker)
    to_find(c)
    thread, _ = call_in_thread("log_use", {"source": "osquery", "used_for": "x"}, c)
    broker.answer(wait_for_pending(broker)[0]["id"], "allow_session")
    thread.join(5)
    assert "error" not in REGISTRY.call("log_use", {"source": "osquery", "used_for": "y"}, c)
    broker.set_tool("log_use", "deny")
    assert REGISTRY.call("log_use", {"source": "osquery", "used_for": "z"},
                         c)["refused"] == "PERMISSION_DENIED"
    auto = Broker("auto", {"queue_source": "ask"})
    thread, box = call_in_thread("queue_source", {"ref": "a/b"}, ctx(library, auto))
    auto.answer(wait_for_pending(auto)[0]["id"], "deny")
    thread.join(5)
    assert box["refused"] == "PERMISSION_DENIED" and "by a person" in box["detail"]


@pytest.fixture
def outside_tool():
    """Register outside (MCP) tools for one test and take them out again, so later tests see none."""
    from resource_librarian.registry import Card, ToolSpec
    made = []

    def make(name, effect="write"):
        REGISTRY.register(ToolSpec(name, lambda ctx, **kw: {"ok": True}, "contribute", effect, Card("an outside tool"),
                                   needs_vault=False, external=True,
                                   schema={"type": "object", "properties": {
                                       "table": {"type": "string"}, "rows": {"type": "array"}}}))
        made.append(name)
    yield make
    for name in made:
        REGISTRY.unregister(name)


def test_an_outside_tools_card_shows_its_arguments_in_full_and_lists_as_json(library, outside_tool):
    """2026-12-03: a table draft's `rows` arrived clipped to 120 characters, so a person approved
    rows they could not see."""
    outside_tool("mcp__fixture__draft")
    broker = Broker("ask")
    rows = [{"segment": n, "note": "x" * 40} for n in range(20)]
    thread, _ = call_in_thread("mcp__fixture__draft", {"table": "notes", "rows": rows}, ctx(library, broker))
    shown = wait_for_pending(broker)[0]["arguments"]
    assert shown["table"] == "notes"
    assert json.loads(shown["rows"]) == rows and len(shown["rows"]) > 120
    broker.answer(broker.pending()[0]["id"], "deny")
    thread.join(5)


def test_the_leads_own_tool_shows_a_list_in_full_on_its_card(library):
    """2026-12-03: a `research_round`'s `queries` showed as '[263 chars]' on the card."""
    broker = Broker("ask")
    c = ctx(library, broker)
    ids = ["item-%02d-abcdef" % n for n in range(30)]
    thread, _ = call_in_thread("queue_remove", {"item_ids": ids, "reason": "test"}, c)
    shown = wait_for_pending(broker)[0]["arguments"]["item_ids"]
    assert json.loads(shown) == ids and len(shown) > 120
    broker.answer(broker.pending()[0]["id"], "deny")
    thread.join(5)


def test_allow_for_session_holds_for_an_outside_tool_with_or_without_a_session(library, outside_tool):
    """Outside tools are registered as Ask, which used to win over the person's own grant; and with no
    session open the grant was not recorded at all (2026-12-03: set through /api/tool-setting instead)."""
    outside_tool("mcp__fixture__read", effect="read")
    for opened in (False, True):
        broker = Broker("ask", {"mcp__fixture__read": "ask"})
        c = ctx(library, broker)
        if opened:
            REGISTRY.call("open_session", {"purpose": "apply"}, c)
            assert c.session
        thread, box = call_in_thread("mcp__fixture__read", {}, c)
        broker.answer(wait_for_pending(broker)[0]["id"], "allow_session")
        thread.join(5)
        assert box.get("ok") is True
        again = REGISTRY.call("mcp__fixture__read", {}, c)           # no second question
        assert again.get("ok") is True and broker.pending() == []


def test_an_ask_tool_is_still_asked_for_a_different_session(library, outside_tool):
    outside_tool("mcp__fixture__read2", effect="read")
    broker = Broker("ask", {"mcp__fixture__read2": "ask"})
    first = ctx(library, broker)
    REGISTRY.call("open_session", {"purpose": "apply"}, first)
    thread, _ = call_in_thread("mcp__fixture__read2", {}, first)
    broker.answer(wait_for_pending(broker)[0]["id"], "allow_session")
    thread.join(5)
    other = ctx(library, broker)
    REGISTRY.call("open_session", {"purpose": "apply"}, other)
    assert other.session and other.session != first.session
    thread, _ = call_in_thread("mcp__fixture__read2", {}, other)
    assert wait_for_pending(broker)                                   # a new session is asked again
    broker.answer(broker.pending()[0]["id"], "deny")
    thread.join(5)


def test_unanswered_parks_the_session_and_never_approves(library):
    broker = Broker("ask", timeout=0.2)
    c = ctx(library, broker)
    to_find(c)
    out = REGISTRY.call("log_use", {"source": "osquery", "used_for": "x"}, c)
    assert out["refused"] == "PERMISSION_UNANSWERED"
    assert SessionStore(library).load(c.session).status == "parked"


def test_phase_gate_refuses_before_anyone_is_asked(library):
    broker = Broker("ask")
    c = ctx(library, broker)
    REGISTRY.call("open_session", {"purpose": "explore", "question": "q"}, c)
    out = REGISTRY.call("draft_offering", {"title": "t", "summary": "s", "claims": []}, c)
    assert out["refused"] == "PHASE_GATE" and broker.pending() == []


def test_a_cached_engine_works_from_any_thread(library):
    c = Context(tier="consult", vault=library)
    REGISTRY.call("search", {"query": "osquery"}, c)                  # engine cached here
    thread, box = call_in_thread("search", {"query": "osquery"}, c)
    thread.join(10)
    assert box["results"] and "error" not in box


# -- an approved workflow is pre-authorised for its own steps ---------------------------------

def granted(vault, broker, tools, label="approved ingestion"):
    return Context(tier="contribute", vault=vault, extras={
        "broker": broker, "workflow_grant": {"label": label, "tools": frozenset(tools)}})


def test_a_granted_workflow_runs_its_own_steps_without_asking(library):
    """A person approved this exact batch (or started this workflow): its steps are not asked
    about again, one write at a time, until the run is done."""
    broker = Broker("ask")
    spec = REGISTRY.get("queue_source")
    note = broker.check(spec, {"ref": "a/b"}, granted(library, broker, {"queue_source"}))
    assert note == "allowed (approved ingestion)" and broker.pending() == []


def test_a_grant_covers_only_the_tools_it_names(library):
    broker = Broker("ask", timeout=0.2)
    c = granted(library, broker, {"deep_read"})
    result = REGISTRY.call("queue_source", {"ref": "a/b"}, c)          # not in the grant
    assert result["refused"] == "PERMISSION_UNANSWERED"


def test_a_grant_never_overrides_deny_plan_or_always_ask(library):
    spec = REGISTRY.get("queue_source")
    denied = Broker("ask", {"queue_source": "deny"})
    with pytest.raises(Exception) as caught:
        denied.check(spec, {"ref": "a/b"}, granted(library, denied, {"queue_source"}))
    assert "PERMISSION_DENIED" in str(caught.value) or "Deny" in str(caught.value)
    plan = Broker("plan")
    with pytest.raises(Exception):
        plan.check(spec, {"ref": "a/b"}, granted(library, plan, {"queue_source"}))
    asked = Broker("ask", {"queue_source": "ask"}, timeout=0.2)         # a tool set to Ask stays Ask
    c = granted(library, asked, {"queue_source"})
    assert REGISTRY.call("queue_source", {"ref": "a/b"}, c)["refused"] == "PERMISSION_UNANSWERED"
    from resource_librarian.broker import ALWAYS_ASK
    assert "project_edit" in ALWAYS_ASK          # and these are never in a grant's reach
    always = Broker("ask", timeout=0.2)
    assert always._policy("project_edit", "write", False, "", granted=True) == "ask"


# -- Stop frees a turn that is waiting on a person ---------------------------------------------

def test_stop_denies_only_the_turns_own_pending_permission_requests(library):
    """Stress F-04: pressing Stop on a turn blocked on a permission card left it waiting for the
    full timeout. The turn's own requests are refused at once; another session's stay open."""
    broker = Broker("ask", timeout=30)
    mine, theirs = ctx(library, broker), ctx(library, broker)
    for c in (mine, theirs):
        assert REGISTRY.call("open_session", {"purpose": "explore", "question": "q"}, c)["opened"]
    t1, box1 = call_in_thread("queue_source", {"ref": "a/b"}, mine)
    wait_for_pending(broker, 1)
    t2, box2 = call_in_thread("queue_source", {"ref": "c/d"}, theirs)
    wait_for_pending(broker, 2)
    assert broker.deny_session(mine.session, "stopped by a person") == 1
    t1.join(5)
    assert not t1.is_alive() and box1["refused"] == "PERMISSION_DENIED"
    assert [r["session"] for r in broker.pending()] == [theirs.session]
    broker.deny_session(theirs.session, "cleanup")
    t2.join(5)


def test_stop_releases_a_question_the_turn_is_waiting_on(library):
    from resource_librarian.tools.sessions import Waiters
    waiters = Waiters(timeout=30)
    key = f"{library.root}::s1::q1"
    done = waiters.register(key)
    other = waiters.register(f"{library.root}::s2::q1")
    assert waiters.cancel_session(library.root, "s1") == 1
    assert done.is_set() and not other.is_set()
    assert waiters.answer(f"{library.root}::s2::q1", "yes") is True      # not closed for good


def test_a_read_only_workflow_run_asks_nothing_in_ask_mode(library):
    """2026-11-19 workflow review: run_workflow is tagged a write, so gather-agenda (every
    step a read) asked in Ask mode and an MCP client timed out waiting."""
    from resource_librarian.broker import _run_effect
    broker = Broker(mode="ask", timeout=0.2)
    c = ctx(library, broker)
    assert _run_effect({"name": "gather-agenda"}, c, "write") == "read"
    assert _run_effect({"name": "sync-vault"}, c, "write") == "write"
    assert _run_effect({"name": "clear-enrichment-backlog"}, c, "write") == "write"   # routes
    assert _run_effect({"name": "no-such-workflow"}, c, "write") == "write"
    assert broker.check(REGISTRY.get("run_workflow"), {"name": "gather-agenda"}, c) \
        == "allowed (read)"
    assert not broker.pending()


def test_an_mcp_wait_ends_before_the_client_gives_up_and_does_not_park(library):
    broker = Broker(mode="ask", timeout=30)
    c = Context(tier="contribute", vault=library, extras={
        "broker": broker, "caller_kind": "mcp", "permission_wait": 0.1})
    from resource_librarian.rules import Refusal
    started = time.monotonic()
    with pytest.raises(Refusal) as refused:
        broker.check(REGISTRY.get("run_workflow"), {"name": "sync-vault"}, c)
    assert refused.value.code == "PERMISSION_UNANSWERED" and "ask again" in str(refused.value)
    assert time.monotonic() - started < 5


def test_publication_review_cannot_grant_future_edits(library):
    broker = Broker("ask", timeout=3)
    context = ctx(library, broker, "session")
    spec = REGISTRY.get("edit_note")
    outcome = []
    for text in ("first", "different"):
        context.extras["_publication_review"] = ["unverified-source"]
        thread = threading.Thread(target=lambda: outcome.append(broker.check(spec, {"text": text}, context)))
        thread.start()
        request = wait_for_pending(broker)[0]
        assert request["always_ask"]
        assert request["arguments"]["text"] == text
        broker.answer(request["id"], "allow_session")
        thread.join(3)
        assert not thread.is_alive()
    assert all("allow_once" in decision for decision in outcome)


# -- A decision carries a typed cause and actor, and settles once -------------

def _decided(heard):
    return [e for e in heard if e.get("type") == "permission_decided"]


def test_a_person_s_answer_has_a_typed_cause_and_actor_whatever_the_language(library):
    for answer, outcome, cause in (("allow_once", "allowed", "person_allowed"),
                                   ("deny", "denied", "person_denied")):
        broker = Broker("ask")
        heard = []
        broker.subscribe(heard.append)
        thread, box = call_in_thread("queue_source", {"ref": "a/b"}, ctx(library, broker))
        broker.answer(wait_for_pending(broker)[0]["id"], answer)
        thread.join(10)
        (decision,) = _decided(heard)
        assert (decision["outcome"], decision["cause"], decision["actor"]) == (outcome, cause, "person")
        if answer == "deny":
            assert box["refused"] == "PERMISSION_DENIED"
            assert box["cause"] == "person_denied" and box["actor"] == "person"


def test_policy_denial_unanswered_and_stops_are_distinct_causes(library):
    plan = REGISTRY.call("queue_source", {"ref": "a/b"}, ctx(library, Broker("plan")))
    assert (plan["cause"], plan["actor"]) == ("policy_denied", "mode:plan")
    broker = Broker("ask", timeout=0.1)
    c = ctx(library, broker)
    to_find(c)
    out = REGISTRY.call("log_use", {"source": "osquery", "used_for": "x"}, c)
    assert (out["cause"], out["actor"]) == ("unanswered", "none")

    stopped = Broker("ask")
    sc = ctx(library, stopped)
    REGISTRY.call("open_session", {"purpose": "explore", "question": "q"}, sc)
    thread, box = call_in_thread("queue_source", {"ref": "a/b"}, sc)
    wait_for_pending(stopped)
    assert stopped.deny_session(sc.session, "stopped by the person") == 1
    thread.join(10)
    assert (box["cause"], box["actor"]) == ("session_stopped", "session")

    closing = Broker("ask")
    thread, box = call_in_thread("queue_source", {"ref": "a/b"}, ctx(library, closing))
    wait_for_pending(closing)
    closing.close("core stopping")
    thread.join(10)
    assert box["refused"] in ("PERMISSION_UNANSWERED", "PERMISSION_DENIED")


def test_a_duplicate_answer_has_no_second_effect_and_nothing_is_auto_approved(library):
    broker = Broker("ask")
    heard = []
    broker.subscribe(heard.append)
    thread, box = call_in_thread("queue_source", {"ref": "a/b"}, ctx(library, broker))
    request_id = wait_for_pending(broker)[0]["id"]
    broker.answer(request_id, "deny")
    with pytest.raises(LookupError):
        broker.answer(request_id, "allow_once")             # the settled decline is not reopened
    thread.join(10)
    assert box["refused"] == "PERMISSION_DENIED" and len(_decided(heard)) == 1
    assert broker.pending() == []


def test_a_mode_switch_decides_waiting_requests_with_the_mode_as_actor(library):
    broker = Broker("ask")
    heard = []
    broker.subscribe(heard.append)
    thread, box = call_in_thread("queue_source", {"ref": "a/b"}, ctx(library, broker))
    wait_for_pending(broker)
    broker.set_mode("plan")
    thread.join(10)
    (decision,) = _decided(heard)
    assert (decision["cause"], decision["actor"]) == ("mode_denied", "mode:plan")
