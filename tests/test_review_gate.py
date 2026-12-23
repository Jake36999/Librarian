"""The review gate on an offering's claims. A
reviewer sees one claim, its quote and the passage around it - never the draft -
and a `fails` counts only with a counter-quote from that passage. A challenge
goes back to the lead model; a claim it keeps anyway waits for a person."""
import json

import pytest

from resource_librarian import clerk, notes
from resource_librarian.vault import render_config

from test_sessions import OSQUERY_LINE, Model, enable_oracle, library  # noqa: F401  (fixture)

CLAIM = {"text": "osquery lets you query the operating system with SQL", "source": "osquery",
         "quote": OSQUERY_LINE}
SUMMARY = "Start with osquery; UNIQUE-SUMMARY-MARKER."


def reviewing(vault, mode="agent"):
    config = vault.config()
    config.setdefault("clerk", {})["review_offerings"] = True
    config["promotion"]["mode"] = mode
    vault.config_path.write_text(render_config(config))


def with_oracle(m, endpoint):
    m.ctx.extras["oracle"] = enable_oracle(m.ctx.vault, endpoint)
    return endpoint


def to_synthesise(m):
    m.ok("open_session", purpose="add_project")
    m.ok("create_project", name="Host Watch", stage="planning", summary="Watch our hosts.",
         disqualifiers=["requires a GPU"])
    m.ok("advance")
    m.ok("update_plan", fields={"ingested": "none"})
    m.ok("advance")
    m.ok("search", query="operating system state", intent="orient")
    m.ok("update_plan", fields={"map": "host tooling"})
    m.ok("advance")
    m.ok("open_brief", need="query operating system state as a database")
    if m.ok("advance")["moved"] == "search":
        m.run_rounds(["operating system state database"], brief="B1")
        m.ok("advance")
    else:
        m.ok("add_candidate", source="osquery", brief="B1")
    m.decide_all(keep={"osquery"})
    m.ok("record_assumptions", assumptions=[])
    m.ok("advance")
    m.ok("record_synthesis", outcome="offering", together="osquery alone covers the need",
         unknowns="fleet scale", open_first="osquery")


def reviewer(verdict, counter=""):
    def answer(payload):
        if payload["task"] != "review":
            return {}
        return {"verdict": verdict, "counter_quote": counter, "reason": "checked"}
    return clerk.Scripted(answer)


def test_a_claim_the_passage_supports_is_staged_with_the_review_recorded(library):
    reviewing(library)
    m = Model(library)
    endpoint = with_oracle(m, reviewer("holds"))
    to_synthesise(m)
    out = m.ok("draft_offering", title="Host Watch Starter", summary=SUMMARY, claims=[CLAIM])
    note = notes.load(library.root / out["staged"])
    assert note.frontmatter["review"]["holds"] == 1
    assert note.frontmatter["review"]["challenged_kept"] == 0
    asked = [p for p in endpoint.payloads if p["task"] == "review"]
    assert len(asked) == 1 and OSQUERY_LINE in asked[0]["user"]
    # Never the draft: the reviewer sees the claim and its passage, not the summary.
    assert "UNIQUE-SUMMARY-MARKER" not in asked[0]["user"]
    assert "fleet scale" not in asked[0]["user"]


def test_a_challenge_goes_back_to_the_lead_model_with_the_passages_words(library):
    reviewing(library)
    m = Model(library)
    with_oracle(m, reviewer("fails", counter=OSQUERY_LINE[:40]))
    to_synthesise(m)
    out = m("draft_offering", title="Host Watch Starter", summary=SUMMARY, claims=[CLAIM])
    assert out["refused"] == "REVIEW_CHALLENGED"
    assert OSQUERY_LINE[:40] in out["detail"] and "rebuttal" in out["detail"]


def test_a_kept_challenge_is_shown_and_only_a_person_promotes_it(library):
    reviewing(library, mode="agent")                     # even where agents may promote
    m = Model(library)
    with_oracle(m, reviewer("fails", counter=OSQUERY_LINE[:40]))
    to_synthesise(m)
    kept = {**CLAIM, "rebuttal": "the claim restates the passage in other words"}
    out = m.ok("draft_offering", title="Host Watch Starter", summary=SUMMARY, claims=[kept])
    body = (library.root / out["staged"]).read_text(encoding="utf-8")
    assert "⚑ Challenged by review" in body and "Kept because: the claim restates" in body
    promoted = m.ok("promote_offering", offering=out["offering"])
    assert promoted["promoted"] is False and promoted["question_id"]


def test_an_unreadable_claim_is_sent_back_even_with_a_rebuttal(library):
    """2026-11-20: an insight report was staged with a word-salad claim over a verbatim quote."""
    reviewing(library)
    m = Model(library)
    endpoint = with_oracle(m, reviewer("unreadable"))
    to_synthesise(m)
    garbled = {**CLAIM, "text": "framing two-step say plus merge across as can score before",
               "rebuttal": "it is fine"}
    out = m("draft_offering", title="Host Watch Starter", summary=SUMMARY, claims=[garbled])
    assert out["refused"] == "REVIEW_CHALLENGED" and "not a readable sentence" in out["detail"]
    assert not list((library.librarian / "staging" / "offerings").glob("*.md"))
    asked = [p for p in endpoint.payloads if p["task"] == "review"][0]
    assert "'unreadable'" in asked["user"] or "'unreadable'" in asked.get("system", "")


def test_a_review_that_did_not_complete_says_why(library):
    """D6: an incomplete Oracle review says why and holds the offering unstaged."""
    reviewing(library)
    m = Model(library)
    with_oracle(m, clerk.Scripted(lambda payload: {"verdict": "maybe"}
                                  if payload["task"] == "review" else {}))
    to_synthesise(m)
    out = m("draft_offering", title="Host Watch Starter", summary=SUMMARY, claims=[CLAIM])
    assert out["refused"] == "CLAIM_REVIEW_HELD"
    assert not list((library.librarian / "staging" / "offerings").glob("*.md"))
    status = m.ok("session_status")
    events = [e for e in SessionStoreEvents(library, m.ctx.session) if e.get("type") == "review"]
    verdict = events[-1]["verdicts"][0]
    assert verdict["verdict"] == "unchecked" and verdict["reason"].startswith("[review not completed")
    assert status["phase"] == "synthesise"


def SessionStoreEvents(vault, session):
    import json
    path = vault.librarian / "sessions" / f"{session}.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def test_a_fails_without_a_counter_quote_from_the_passage_is_not_counted(library):
    reviewing(library)
    m = Model(library)
    with_oracle(m, reviewer("fails", counter="words that are nowhere in the passage"))
    to_synthesise(m)
    out = m("draft_offering", title="Host Watch Starter", summary=SUMMARY, claims=[CLAIM])
    assert out["refused"] == "CLAIM_REVIEW_HELD"
    events = [e for e in SessionStoreEvents(library, m.ctx.session) if e.get("type") == "review"]
    assert events[-1]["verdicts"][0]["verdict"] == "unchecked"


def test_claim_review_stays_always_on_even_when_config_opt_in_is_off(library):
    """D6: claim review on offerings is always on, regardless of [clerk] review_offerings."""
    m = Model(library)
    endpoint = with_oracle(m, reviewer("fails", counter=OSQUERY_LINE[:40]))
    to_synthesise(m)
    out = m("draft_offering", title="Host Watch Starter", summary=SUMMARY, claims=[CLAIM])
    assert out["refused"] == "REVIEW_CHALLENGED"
    assert [p for p in endpoint.payloads if p["task"] == "review"]


def test_oracle_reviews_offering_summary_and_final_verdict_against_original_excerpts(library):
    from resource_librarian import research_verdict

    reviewing(library)
    library.set_setting("clerk", "review_final_verdicts", True)
    model = Model(library)
    verdict_requests = []

    def checker(payload):
        if payload["task"] == "review":
            return {"verdict": "holds", "reason": "The original passage supports this claim."}
        if payload["task"] == "research_verdict":
            verdict_requests.append(payload["user"])
            assert OSQUERY_LINE in payload["user"]
            assert "workload" in payload["user"] and "original_excerpt" in payload["user"]
            if "applies to every possible workload" in payload["user"]:
                return {"verdict": "revise", "reason": "The source does not establish this for all workloads."}
            return {"verdict": "holds", "reason": "The conclusion preserves the source conditions."}
        return {}

    with_oracle(model, clerk.Scripted(checker))
    to_synthesise(model)
    denied = model("draft_offering", title="Unsupported scope",
                   summary="The result applies to every possible workload.", claims=[CLAIM])
    assert denied.get("refused") == "RESEARCH_VERDICT_HELD", denied
    assert len(verdict_requests) == 1
    staged = model.ok("draft_offering", title="Supported scope", summary=SUMMARY, claims=[CLAIM])
    note = notes.load(library.root / staged["staged"])
    assert note.frontmatter["summary_review"]["verdict"] == "holds"
    verifiable = research_verdict.final_reply(model.ctx, "SQL can query operating system state.")
    assert verifiable["verdict"] == "holds"
    bad = research_verdict.final_reply(model.ctx, "The result applies to every possible workload.")
    assert bad["verdict"] == "revise" and len(verdict_requests) == 4


def test_a_conclusion_the_oracle_could_not_check_goes_to_the_person(library):
    """F-R3-10: when the verdict Oracle gave no verdict (it ran out of
    output), the draft was refused as RESEARCH_VERDICT_HELD and the brief had no way
    forward. It now stages, says on its face that the conclusion was not checked, and
    promotes only on the person's explicit answer - even in agent promotion mode. A
    verdict the Oracle did give ("revise") still holds the draft."""
    reviewing(library, mode="agent")
    library.set_setting("clerk", "review_final_verdicts", True)
    model = Model(library)
    answers = {"verdict": {}}

    def checker(payload):
        if payload["task"] == "review":
            return {"verdict": "holds", "reason": "The original passage supports this claim."}
        if payload["task"] == "research_verdict":
            return answers["verdict"]        # {}: no verdict at all, as when the Oracle ran out
        return {}

    with_oracle(model, clerk.Scripted(checker))
    to_synthesise(model)
    staged = model.ok("draft_offering", title="Unchecked conclusion", summary=SUMMARY, claims=[CLAIM])
    note = notes.load(library.root / staged["staged"])
    assert note.frontmatter["summary_review"]["incomplete"] is True
    assert "did not complete" in note.body and "A person decides" in note.body
    record = model.ok("session_status")
    waiting = model.ok("promote_offering", offering=staged["offering"])
    assert waiting.get("promoted") is not True, waiting
    from resource_librarian.session import SessionStore
    session = SessionStore(library).load(model.ctx.session)
    assert next(o for o in session.offerings if o["id"] == staged["offering"])["verdict_unreviewed"] is True
    assert any(q["kind"] == "confirm" and q.get("ref") == staged["offering"] for q in session.open_questions())
    assert record

    answers["verdict"] = {"verdict": "revise", "reason": "The source does not establish this."}
    denied = model("draft_offering", title="Judged conclusion", summary=SUMMARY + " v2", claims=[CLAIM])
    assert denied.get("refused") == "RESEARCH_VERDICT_HELD", denied


def test_an_unconfirmed_final_answer_is_flagged_not_replaced():
    """F-R3-11: with 'Check research conclusions' on, a final answer the
    review could not take (past its scope) was replaced by the review's one-line reason,
    so the person never saw the answer. It is kept, under a flag that says why."""
    from resource_librarian import research_verdict
    answer = "Component 3: not established for steady traffic. " * 200
    shown = research_verdict.flag_reply(answer, {
        "verdict": "insufficient", "reason": "The exact verdict and its source excerpts could not fit the review scope."})
    assert shown.startswith("⚑ The independent review could not confirm")
    assert "could not fit the review scope" in shown and shown.endswith(answer)
    disputed = research_verdict.flag_reply("C3 is contradicted.", {"verdict": "revise", "reason": "S6 is burst only."})
    assert disputed.startswith("⚑ The independent review disputes") and "S6 is burst only." in disputed
    import inspect
    from resource_librarian import loop
    assert "research_verdict.flag_reply(reply.text, verdict)" in inspect.getsource(loop)


def test_the_verdict_review_judges_a_not_established_verdict_not_the_library(library):
    """F-R3-13: the Oracle agreed that "the library does not establish
    this for steady traffic" was right, yet answered 'insufficient', because the instruction
    said 'insufficient' means the excerpts do not establish the verdict - and a verdict about
    absence is never 'established' by an excerpt. The correct verdict was held. The
    instruction now says such a verdict holds when the excerpts indeed do not measure it."""
    reviewing(library)
    library.set_setting("clerk", "review_final_verdicts", True)
    model = Model(library)
    seen = []

    def checker(payload):
        if payload["task"] == "review":
            return {"verdict": "holds", "reason": "The original passage supports this claim."}
        if payload["task"] == "research_verdict":
            seen.append(json.dumps(payload, ensure_ascii=False))
            return {"verdict": "holds", "reason": "No excerpt measures it, so not established is right."}
        return {}

    with_oracle(model, clerk.Scripted(checker))
    to_synthesise(model)
    model.ok("draft_offering", title="Not established", claims=[CLAIM],
             summary="The library does not establish this for steady traffic: no source measures it.")
    assert seen
    instruction = seen[-1]
    assert "does not establish something holds when the excerpts indeed do not measure it" in instruction
    assert "only if the supplied excerpts cannot show whether the verdict as written is right" in instruction


def test_the_final_reply_is_still_reviewed_after_the_person_declines_every_offering(library):
    """F-R3-28: the final reply's verdict review took its evidence only
    from staged or promoted offerings. When the person declined every draft - exactly when the
    drafts were wrong - the review had "no independently reviewed offering evidence" and the
    reply reached the person unchecked ("a defining pattern of real agent workloads"). A declined
    offering's checked source excerpts still serve as evidence; nothing is promoted by it."""
    from resource_librarian import research_verdict
    from resource_librarian.tools.sessions import decide_offering

    reviewing(library, mode="person")
    library.set_setting("clerk", "review_final_verdicts", True)
    model = Model(library)
    seen = []

    def checker(payload):
        if payload["task"] == "review":
            return {"verdict": "holds", "reason": "The original passage supports this claim."}
        if payload["task"] == "research_verdict":
            seen.append(payload["user"])
            if "applies to every possible workload" in payload["user"]:
                return {"verdict": "revise", "reason": "The source does not establish this for all workloads."}
            return {"verdict": "holds", "reason": "The conclusion preserves the source conditions."}
        return {}

    with_oracle(model, clerk.Scripted(checker))
    to_synthesise(model)
    staged = model.ok("draft_offering", title="Supported scope", summary=SUMMARY, claims=[CLAIM])
    offering = staged["staged"].rsplit("/", 1)[-1][:-3]
    from resource_librarian.registry import Context
    as_person = Context(tier="curate", vault=library, extras={"caller_kind": "person"})
    assert decide_offering(as_person, offering, "decline")["declined"] == offering

    bad = research_verdict.final_reply(model.ctx, "The result applies to every possible workload.")
    assert bad["verdict"] == "revise", bad
    assert OSQUERY_LINE in seen[-1]                 # the declined draft's checked source excerpt
    fine = research_verdict.final_reply(model.ctx, "SQL can query operating system state.")
    assert fine["verdict"] == "holds"
    assert not (library.root / "Offerings").exists() or not any((library.root / "Offerings").rglob("*.md"))


def test_every_non_judgement_outcome_names_its_cause_apart_from_the_prose():
    """Disabled, scope, route, independence and incomplete are separate
    machine-readable causes, so no consumer has to read the reason sentence to tell them apart."""
    import json
    from types import SimpleNamespace
    from resource_librarian import research_verdict as rv

    ctx = SimpleNamespace(extras={}, vault=None)

    def src(n):
        return [{"quote": f"q{i}", "original_excerpt": f"q{i}"} for i in range(n)]

    assert rv.review(ctx, {"reply": "x"}, [])["cause"] == "scope_exceeded"
    assert rv.review(ctx, {"reply": "x"}, src(rv.MAX_CLAIMS + 1))["cause"] == "scope_exceeded"
    assert rv.review(ctx, {"reply": "x"}, src(rv.MAX_CLAIMS))["cause"] == "oracle_unavailable"
    # The serialized text boundary: exactly MAX_TEXT fits, one more does not.
    base = len(json.dumps({"reply": ""}, ensure_ascii=False, sort_keys=True))
    fits = {"reply": "x" * (rv.MAX_TEXT - base)}
    assert len(json.dumps(fits, ensure_ascii=False, sort_keys=True)) == rv.MAX_TEXT
    assert rv.review(ctx, fits, src(1))["cause"] == "oracle_unavailable"
    over = {"reply": "x" * (rv.MAX_TEXT - base + 1)}
    assert rv.review(ctx, over, src(1))["cause"] == "scope_exceeded"
    # The serialized evidence boundary, the same way.
    def evidence_of(pad):
        return [{"quote": "q", "original_excerpt": "q" + "e" * pad}]
    zero = len(json.dumps(evidence_of(0), ensure_ascii=False, sort_keys=True))
    assert rv.review(ctx, {"reply": "x"}, evidence_of(rv.MAX_EVIDENCE - zero))["cause"] == "oracle_unavailable"
    assert rv.review(ctx, {"reply": "x"}, evidence_of(rv.MAX_EVIDENCE - zero + 1))["cause"] == "scope_exceeded"
    # A scope refusal is a distinct, non-incomplete outcome: it holds, it is not sent to a person as flagged.
    assert "incomplete" not in rv.review(ctx, {"reply": "x"}, [])
