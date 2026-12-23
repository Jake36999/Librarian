"""Core-bound review receipts; source labels are not verification authority."""
import json
from pathlib import Path
from dataclasses import replace

import pytest

from resource_librarian import notes
from resource_librarian.rules import Refusal
from resource_librarian.registry import Context
from resource_librarian.role_routes import RoleRouteStore, RoleRouteBinding
from resource_librarian import verification_receipts as receipts
from test_sessions import Model, library
from test_review_gate import CLAIM, SUMMARY, to_synthesise, with_oracle, reviewer


def drafted(library):
    model = Model(library)
    with_oracle(model, reviewer("holds"))
    to_synthesise(model)
    result = model.ok("draft_offering", title="Receipt fixture", summary=SUMMARY, claims=[CLAIM])
    return model, result, library.root / result["staged"]


def test_genuine_core_receipt_validates_supported_draft(library):
    m, out, path = drafted(library)
    assert receipts.validate(m.ctx, path)["supported"] is True
    assert receipts.verified_offering(m.ctx, {"offering": out["offering"]}) is True


def test_frontmatter_counts_do_not_create_a_core_receipt(library):
    path = library.work("staging") / "offerings/fake.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(notes.render({"review": {"holds": 1, "independence": "independent"}}, "fabricated"), encoding="utf-8")
    with pytest.raises(Refusal, match="REVIEW_RECEIPT_REQUIRED"):
        receipts.validate(Context(vault=library, session="fixture"), path)


def test_draft_mutation_invalidates_receipt_even_with_unchanged_positive_counts(library):
    m, out, path = drafted(library)
    path.write_text(path.read_text(encoding="utf-8") + "\nAn unchecked new assertion.\n", encoding="utf-8")
    with pytest.raises(Refusal, match="REVIEW_RECEIPT_STALE"):
        receipts.validate(m.ctx, path)
    assert receipts.verified_offering(m.ctx, {"offering": out["offering"]}) is False


def test_source_passage_drift_invalidates_receipt(library):
    m, _, path = drafted(library)
    source = next((library.root / "Sources").rglob("osquery.md"))
    source.write_text(source.read_text(encoding="utf-8").replace(CLAIM["quote"], "The source was revised and no longer says this."), encoding="utf-8")
    with pytest.raises(Refusal, match="REVIEW_RECEIPT_STALE"):
        receipts.validate(m.ctx, path)


def test_changed_oracle_binding_cannot_reuse_prior_receipt(library):
    m, _, path = drafted(library)
    routes = RoleRouteStore(library).raw()
    routes["oracle"] = replace(routes["oracle"], model_id="fixture/new-reviewer")
    RoleRouteStore(library).save(routes)
    with pytest.raises(Refusal, match="REVIEW_RECEIPT_STALE"):
        receipts.validate(m.ctx, path)


def test_receipt_cannot_be_replayed_in_another_session(library):
    m, _, path = drafted(library)
    with pytest.raises(Refusal, match="REVIEW_RECEIPT_SCOPE"):
        receipts.validate(replace(m.ctx, session="different-session"), path)


def test_source_authorship_label_does_not_change_supported_verdict(library):
    m, _, path = drafted(library)
    before = receipts.validate(m.ctx, path)
    source = next((library.root / "Sources").rglob("osquery.md"))
    source_note = notes.load(source)
    source_note.frontmatter["authorship"] = "third_party"
    source_note.frontmatter["licence_status"] = "unlicensed"
    source.write_text(notes.render(source_note.frontmatter, source_note.body), encoding="utf-8")
    after = receipts.validate(m.ctx, path)
    assert before["supported"] is after["supported"] is True


def test_non_scripted_reviewer_cannot_claim_a_different_model(library):
    m, _, path = drafted(library)
    valid = receipts.validate(m.ctx, path)
    ctx = replace(m.ctx, extras={**m.ctx.extras, "oracle": object()})
    changed = [dict(v, model="different/fake-oracle") for v in valid["review"]]
    with pytest.raises(Refusal, match="REVIEW_RECEIPT_INVALID"):
        receipts.issue(ctx, path, valid["claims"], changed)


def test_challenged_receipt_is_not_a_verified_promotion_capability(library):
    m = Model(library)
    with_oracle(m, reviewer("fails", counter=CLAIM["quote"][:40]))
    to_synthesise(m)
    out = m.ok("draft_offering", title="Challenged receipt", summary=SUMMARY,
               claims=[{**CLAIM, "rebuttal": "Keep the stated limitation visible for the person."}])
    path = library.root / out["staged"]
    assert receipts.validate(m.ctx, path, require_supported=False)["supported"] is False
    assert receipts.verified_offering(m.ctx, {"offering": out["offering"]}) is False
    with pytest.raises(Refusal, match="REVIEW_RECEIPT_CHALLENGED"):
        receipts.validate(m.ctx, path)


def test_source_changed_during_oracle_call_cannot_be_certified(library):
    from resource_librarian import clerk
    m = Model(library)
    source = next((library.root / "Sources").rglob("osquery.md"))
    def verdict(payload):
        if payload["task"] == "review":
            source.write_text(source.read_text(encoding="utf-8") + "\nMaterial context added during review.\n", encoding="utf-8")
            return {"verdict": "holds", "counter_quote": "", "reason": "reviewed previous bytes"}
        return {}
    with_oracle(m, clerk.Scripted(verdict))
    to_synthesise(m)
    result = m("draft_offering", title="Concurrent evidence", summary=SUMMARY, claims=[CLAIM])
    assert result.get("refused") == "REVIEW_RECEIPT_STALE", result
    assert not m.ok("session_status")["offerings"]


def test_declared_agent_cannot_answer_a_reserved_person_question(library):
    from resource_librarian.registry import REGISTRY
    from resource_librarian.session import SessionStore
    m = Model(library)
    m.ok("open_session", purpose="explore", question="review")
    SessionStore(library).append(m.ctx.session, {"type": "question", "id": "q1",
        "kind": "confirm", "ref": "fixture", "question": "Person decision", "options": ["yes", "no"]})
    impostor = replace(m.ctx, tier="curate", extras={"caller_kind": "person", "actor": {"kind": "agent"}})
    result = REGISTRY.call("answer", {"question_id": "q1", "answer": "yes"}, impostor)
    assert result.get("refused") == "PERSON_CONFIRMS", result
    assert SessionStore(library).load(m.ctx.session).questions[-1].get("answer") is None


@pytest.mark.parametrize("rewrite_verdict", ["holds", "fails"])
def test_receipt_covers_the_actual_scribe_claim_or_retains_reviewed_original(library, monkeypatch, rewrite_verdict):
    from resource_librarian import clerk, scribe
    seen = []
    rewritten = "A rewritten osquery statement about SQL."
    def review(payload):
        seen.append(payload["user"])
        is_rewrite = rewritten in payload["user"]
        verdict = rewrite_verdict if is_rewrite else "holds"
        return {"verdict": verdict, "counter_quote": CLAIM["quote"] if verdict == "fails" else "",
                "reason": "reviewed the actual sentence"}
    m = Model(library)
    with_oracle(m, clerk.Scripted(review))
    to_synthesise(m)
    monkeypatch.setattr(scribe, "compose", lambda brief, endpoint: {
        "sections": dict(brief.points), "claims": [rewritten], "composed_by": "fixture", "kept_as_given": []})
    out = m.ok("draft_offering", title="Reviewed rewrite", summary=SUMMARY, claims=[CLAIM])
    path = library.root / out["staged"]
    receipt = receipts.validate(m.ctx, path)
    expected = rewritten if rewrite_verdict == "holds" else CLAIM["text"]
    assert receipt["claims"][0]["text"] == expected
    assert f"1. {expected}" in path.read_text(encoding="utf-8")
    assert any(rewritten in payload for payload in seen)
    assert receipt["supported"] is True

def test_offering_display_title_preserves_punctuation_and_has_distinct_safe_intent(library):
    from resource_librarian.tools.sessions import _promote_offering_intent

    model = Model(library)
    with_oracle(model, reviewer("holds"))
    to_synthesise(model)
    first_title = "Vendor Result: 62% \u2014 steady?"
    second_title = "Vendor Result: 62% \u2014 steady!"
    first = model.ok("draft_offering", title=first_title, summary=SUMMARY, claims=[CLAIM])
    second = model.ok("draft_offering", title=second_title, summary=SUMMARY, claims=[CLAIM])
    assert first["offering"] != second["offering"]
    assert notes.load(library.root / first["staged"]).frontmatter["title"] == first_title
    assert notes.load(library.root / second["staged"]).frontmatter["title"] == second_title
    left = _promote_offering_intent(model.ctx, first).targets[0]
    right = _promote_offering_intent(model.ctx, second).targets[0]
    assert left != right
    assert all(symbol not in Path(left).name for symbol in ":?%\u2014")


def test_person_offering_gate_saves_one_exact_confirmation_without_broker_prompt(library):
    from resource_librarian.broker import Broker

    model, staged, path = drafted(library)
    broker = Broker("ask", timeout=0.1)
    broker_events = []
    broker.subscribe(broker_events.append)
    model.ctx.extras["broker"] = broker
    args = {"offering": staged["offering"]}
    first = model.ok("promote_offering", **args)
    assert first["needs_person"] and path.is_file()
    model.person(first["question_id"], "yes")
    promoted = model.ok("promote_offering", **args)
    assert promoted["promoted"] and not path.exists()
    assert not [event for event in broker_events if event["type"] == "permission_request"]


def test_modified_offering_cannot_reuse_the_previous_person_answer(library):
    model, staged, path = drafted(library)
    args = {"offering": staged["offering"]}
    first = model.ok("promote_offering", **args)
    model.person(first["question_id"], "yes")
    path.write_text(path.read_text(encoding="utf-8") + "\nchanged", encoding="utf-8")
    second = model.ok("promote_offering", **args)
    assert second["needs_person"] and second["question_id"] != first["question_id"]
    assert path.is_file()


def test_quantity_binding_records_exact_mismatches_and_leaves_meaning_unjudged():
    """Golden pairs for comparator, unit and absent-number mismatches; matching
    pairs and quantity-free claims bind cleanly, so nothing is falsely held."""
    from resource_librarian.verification_receipts import quantity_binding as bind

    def reasons(claim, quote):
        return [m["reason"] for m in bind(claim, quote)["mismatches"]]
    assert reasons("The pool failed beyond 96K entries", "The pool held at 96K entries") == ["comparator_differs"]
    assert reasons("It is stable at 32K", "It is stable up to 32K") == ["comparator_differs"]
    assert reasons("Latency was 40 ms", "Latency was 40 s") == ["unit_differs"]
    assert reasons("Prevalence was 12%", "The paper reports 9% prevalence") == ["number_not_in_quote"]
    assert reasons("Preserved the superblock in 120 trials", "preserved ... in 120 of 120 trials") == []
    assert reasons("It stays stable up to 32K", "stable up to 32K tokens") == []
    assert reasons("Power-fail capacitors help", "Power-fail capacitors preserved it") == []
    clean = bind("It is stable at 32K", "stable at 32K")
    assert clean["needs_review"] is False and clean["semantics"] == "not judged here"
    # Identical numbers under swapped labels are NOT decided here: that is the reviewer's judgement.
    assert reasons("Alpha reached 90%", "Beta reached 90%") == []
