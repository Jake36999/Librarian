"""Staging -> Offerings (Test Report A2 b): a person reads a staged offering before
deciding on it, and decides from there - answering the session's own question when it
asked one, and still able to when the session has moved on or closed."""
import json
import threading
import urllib.request

import pytest

from resource_librarian.app import App, build
from resource_librarian.keys import KeyStore
from resource_librarian.registry import REGISTRY, Context
from resource_librarian.session import SessionStore
from resource_librarian.tools.sessions import (decide_offering, staged_offering,
                                               staged_offerings)

from test_review_gate import SUMMARY, to_synthesise
from test_sessions import OSQUERY_LINE, Model, enable_oracle, library  # noqa: F401  (fixture)


def drafted(library):
    m = Model(library)
    m.ctx.extras["oracle"] = enable_oracle(library)
    to_synthesise(m)
    out = m.ok("draft_offering", title="Host Watch Starter", summary=SUMMARY, claims=[
        {"text": "osquery queries the OS with SQL", "source": "osquery", "quote": OSQUERY_LINE}])
    return m, out["offering"]


def person(library):
    return Context(tier="curate", vault=library, extras={"caller_kind": "person"})


def test_a_staged_draft_is_listed_and_shown_in_full(library):
    m, offering = drafted(library)
    [row] = staged_offerings(library)
    assert row["offering"] == offering and row["status"] == "staged"
    assert row["claims"] == 1 and row["session"] == m.ctx.session and not row["question"]
    shown = staged_offering(library, offering)
    assert OSQUERY_LINE in shown["text"] and "## Claims" in shown["text"]
    asked = m.ok("promote_offering", offering=offering)
    assert staged_offerings(library)[0]["question"] == asked["question_id"]


def test_promote_answers_the_sessions_question_and_moves_the_draft(library):
    m, offering = drafted(library)
    asked = m.ok("promote_offering", offering=offering)
    out = decide_offering(person(library), offering, "promote")
    assert out["promoted"] == "Offerings/Host Watch/Host Watch Starter.md"
    assert out["by"] == "person" and out["findable"]
    assert staged_offerings(library) == []
    session = SessionStore(library).load(m.ctx.session)
    assert session.answered("confirm", offering)["answer"] == "yes"
    assert [o["status"] for o in session.offerings] == ["promoted"]
    assert not any(q["id"] == asked["question_id"] for q in session.open_questions())


def test_a_draft_left_staged_by_a_closed_session_can_still_be_promoted(library):
    """M0 pass 3's T2 run 3: the session ended with its draft still in staging."""
    m, offering = drafted(library)
    SessionStore(library).append(m.ctx.session, {"type": "closed"})
    assert staged_offerings(library)[0]["session_status"] == "closed"
    out = decide_offering(person(library), offering, "promote")
    assert out["promoted"].endswith("Host Watch Starter.md")
    assert (library.root / out["promoted"]).is_file()


def test_decline_keeps_the_draft_and_the_agent_cannot_promote_it_after(library):
    m, offering = drafted(library)
    out = decide_offering(person(library), offering, "decline")
    assert out["declined"] == offering
    [row] = staged_offerings(library)
    assert row["status"] == "declined"
    # F-R3-14: the refusal names the decline rather than "no staged offering"
    assert "person declined" in m("promote_offering", offering=offering)["detail"]
    # the person may change their mind
    assert decide_offering(person(library), offering, "promote")["promoted"]


def test_a_decision_is_promote_or_decline_and_names_a_staged_draft(library):
    _, offering = drafted(library)
    with pytest.raises(TypeError):
        decide_offering(person(library), offering, "maybe")
    with pytest.raises(TypeError, match="no staged offering"):
        decide_offering(person(library), "nothing-here", "promote")


def test_the_view_over_the_local_api(library, tmp_path, monkeypatch):
    monkeypatch.setenv("LIBRARIAN_CONFIG_DIR", str(tmp_path / "config"))
    _, offering = drafted(library)
    app = App(library, token="t", keys=KeyStore(use_keyring=False))
    server = build(app)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    def call(path, body=None):
        req = urllib.request.Request(base + path, method="POST" if body else "GET",
                                     data=json.dumps(body).encode() if body else None,
                                     headers={"X-Librarian-Token": "t",
                                              "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as response:
            return json.loads(response.read())
    try:
        assert [r["offering"] for r in call("/api/offerings/staged")["offerings"]] == [offering]
        assert OSQUERY_LINE in call(f"/api/offerings/staged?id={offering}")["text"]
        out = call("/api/offerings/decide", {"id": offering, "decision": "promote"})
        assert out["promoted"] and call("/api/offerings/staged")["offerings"] == []
        assert "error" in call("/api/offerings/decide", {"id": offering, "decision": "promote"})
    finally:
        server.shutdown()
        server.server_close()
        if app.mcp is not None:
            app.mcp.stop()


def test_promote_offering_by_the_agent_is_unchanged(library):
    m, offering = drafted(library)
    asked = m.ok("promote_offering", offering=offering)
    REGISTRY.call("answer", {"question_id": asked["question_id"], "answer": "yes"},
                  Context(tier="curate", vault=library, session=m.ctx.session))
    promoted = m.ok("promote_offering", offering=offering)
    assert promoted["by"] == "person" and promoted["findable"]


def test_declared_agent_cannot_use_the_person_offering_decision(library):
    from resource_librarian.rules import Refusal
    _, offering = drafted(library)
    ctx = Context(tier="curate", vault=library,
                  extras={"caller_kind": "person", "actor": {"kind": "agent"}})
    with pytest.raises(Refusal, match="PERSON_CONFIRMS"):
        decide_offering(ctx, offering, "promote")
    assert staged_offerings(library)[0]["status"] == "staged"


def test_an_answered_promotion_question_says_to_call_again(library):
    """F-B4-37: asked in the app, promote_offering returns once the
    person answers, still "promoted": False because that call only asked. The Lead read it
    as a failed promotion after a "yes". The result now says the next call promotes."""
    m, offering = drafted(library)
    asked = m.ok("promote_offering", offering=offering)
    assert asked["promoted"] is False
    assert f"promote_offering(offering={offering!r}) again" in asked["next"]
    # Use the same person-only answer tool as the app: it records the
    # authoritative curate tier needed by the exact-draft confirmation.
    REGISTRY.call("answer", {"question_id": asked["question_id"], "answer": "yes"},
                  Context(tier="curate", vault=library, session=m.ctx.session))
    again = m.ok("promote_offering", offering=offering)
    assert again["promoted"] == "Offerings/Host Watch/Host Watch Starter.md"


def test_the_live_wait_carries_the_call_again_instruction(library):
    """The app's PersonWait merges the ask's refresh after the answer, so the instruction
    survives the wait the live run went through."""
    from resource_librarian.tools.sessions import PersonWait
    m, offering = drafted(library)
    m.ctx.extras["waiters"] = None
    asked = m.ok("promote_offering", offering=offering)
    finished = PersonWait.__new__(PersonWait)
    finished.ctx, finished.asked = m.ctx, {k: asked[k] for k in
                                           ("question_id", "question", "options", "kind")}
    finished.refresh = lambda: {"next": asked["next"]}

    class Answered:
        timeout = 1.0

        def wait(self, *a, **k):
            return "yes"
    finished.waiters, finished.key, finished.done = Answered(), "k", None
    out = finished.finish({**asked, "needs_person": True})
    assert out["answer"] == "yes" and out["promoted"] is False
    assert "again" in out["next"]


def test_a_denied_promotion_is_the_persons_no_and_closes_the_gate_item(library):
    """F-B4-40: a person denied promoting an offering at the
    permission prompt; the lead asked again twice and the synthesise gate kept the offering
    as open work, so the thread could only be parked. The denial now declines it: the gate
    and the lead stop asking, and the person can still promote it from Staging."""
    from resource_librarian.session import _gate_synthesise, after_call
    m, offering = drafted(library)
    store = SessionStore(library)
    assert any(offering in item for item in _gate_synthesise(store.load(m.ctx.session), None))
    after_call("promote_offering", {"offering": offering},
               {"error": "refused", "refused": "PERMISSION_DENIED",
                "detail": "promote_offering: denied by a person"}, m.ctx)
    session = store.load(m.ctx.session)
    assert not any(offering in item for item in _gate_synthesise(session, None))
    # F-R3-8: nor does the gate ask for the declined brief's offering to be drafted again
    assert _gate_synthesise(session, None) == []
    assert m("promote_offering", offering=offering)["error"]
    out = decide_offering(person(library), offering, "promote")
    assert out["promoted"] == "Offerings/Host Watch/Host Watch Starter.md"


def test_a_denial_by_the_mode_is_not_the_persons_no(library):
    from resource_librarian.session import _gate_synthesise, after_call
    m, offering = drafted(library)
    after_call("promote_offering", {"offering": offering},
               {"error": "refused", "refused": "PERMISSION_DENIED",
                "detail": "Plan mode proposes and does not write"}, m.ctx)
    session = SessionStore(library).load(m.ctx.session)
    assert any(offering in item for item in _gate_synthesise(session, None))


def test_a_persons_no_to_the_promotion_question_settles_the_brief(library):
    """F-R3-8: the person answered "no" to promoting an offering; the
    lead re-called promote_offering to act on it and the synthesise gate then asked it to
    draft that brief's offering again, re-staging what the person had declined, so the
    thread could only be parked. The person's answer settles the brief."""
    from resource_librarian.session import _gate_synthesise
    m, offering = drafted(library)
    SessionStore(library).append(m.ctx.session, {"type": "offering", "id": offering,
                                                 "status": "declined"})
    session = SessionStore(library).load(m.ctx.session)
    assert _gate_synthesise(session, None) == []


def test_a_no_given_inside_the_promotion_call_declines_the_offering(library):
    """F-R3-14: in the app the promotion call waits for the person and
    returns with their answer. After a "no" the decline was recorded only if the lead called
    promote_offering again; the lead instead asked the person a second time, because the
    gate still listed the offering as work to promote. The answer now declines it, and a
    later call says so instead of offering to ask again."""
    from resource_librarian.session import _gate_synthesise, after_call
    m, offering = drafted(library)
    store = SessionStore(library)
    out = after_call("promote_offering", {"offering": offering},
                     {"promoted": False, "question_id": "q1", "answer": "no",
                      "question": "Promote?"}, m.ctx)
    assert out["declined_by_person"] is True and "Staging" in out["next"]
    session = store.load(m.ctx.session)
    assert not any(offering in item for item in _gate_synthesise(session, None))
    again = m("promote_offering", offering=offering)
    assert "declined" in again["detail"], again


def test_a_yes_given_inside_the_promotion_call_does_not_decline(library):
    from resource_librarian.session import _gate_synthesise, after_call
    m, offering = drafted(library)
    out = after_call("promote_offering", {"offering": offering},
                     {"promoted": False, "question_id": "q1", "answer": "yes",
                      "question": "Promote?"}, m.ctx)
    assert "declined_by_person" not in out
    session = SessionStore(library).load(m.ctx.session)
    assert any(offering in item for item in _gate_synthesise(session, None))


def test_a_typed_person_denial_declines_without_reading_the_english_and_a_settled_decline_is_not_asked_again(library):
    """The decline is recognised from the typed cause (old events keep the
    wording fallback), a mode denial with a typed cause is not the person's no, and a settled
    decline is refused at the gate for the model but never for the person."""
    from resource_librarian.session import after_call
    m, offering = drafted(library)
    after_call("promote_offering", {"offering": offering},
               {"error": "refused", "refused": "PERMISSION_DENIED", "cause": "policy_denied",
                "actor": "mode:plan", "detail": "denied by a person (misleading words)"}, m.ctx)
    assert not any(o.get("status") == "declined" for o in SessionStore(library).load(m.ctx.session).offerings)
    after_call("promote_offering", {"offering": offering},
               {"error": "refused", "refused": "PERMISSION_DENIED", "cause": "person_denied",
                "actor": "person", "detail": "wording changed or translated"}, m.ctx)
    assert any(o.get("id") == offering and o.get("status") == "declined"
               for o in SessionStore(library).load(m.ctx.session).offerings)
    again = m("promote_offering", offering=offering)
    assert again.get("cause") == "settled_decline" or "declined" in str(again), again
    out = decide_offering(person(library), offering, "promote")           # the person may reconsider
    assert out["promoted"]
