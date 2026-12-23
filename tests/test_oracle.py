"""Review kept apart from the work.

The Oracle must resolve independently of the Lead for generated research offerings.
Missing, colliding or incomplete reviewers hold those offerings without Clerk fallback.
Source ingestion and Source-note acceptance do not require an assigned Oracle.
"""
from __future__ import annotations

from resource_librarian import clerk, notes
from resource_librarian.oracle import independence
from resource_librarian.role_routes import CHAT_ROLES, RoleRouteBinding, RoleRouteStore
from resource_librarian.tickets import TicketStore

from test_review_gate import CLAIM, SUMMARY, reviewer, reviewing, to_synthesise
from test_sessions import Model, library  # noqa: F401  (fixture)


def assign(vault, **models):
    rows = RoleRouteStore(vault).raw()
    for role, model in models.items():
        rows[role] = RoleRouteBinding(role=role, host_id="preset-deepinfra", model_id=model,
                                      protocol="openai_chat", source="explicit")
    RoleRouteStore(vault).save(rows)


def test_the_oracle_and_repair_roles_are_slots_of_their_own():
    assert "oracle" in CHAT_ROLES and "repair" in CHAT_ROLES


def test_independence_compares_the_resolved_model_not_the_route(library):
    assert independence(library, "lead", "oracle")["status"] == "unassigned"
    assign(library, lead="zai-org/GLM-5.3", oracle="other-host/glm-5.3")
    assert independence(library, "lead", "oracle")["status"] == "same_model"
    assign(library, oracle="google/gemma-4-26B-A4B-it")
    assert independence(library, "lead", "oracle")["status"] == "independent"


def test_without_an_oracle_fails_closed_with_no_clerk_fallback(library):
    """D6: without an assigned Oracle, claim review fails closed and never falls back to Clerk."""
    m = Model(library)
    worker_clerk = reviewer("holds")
    m.ctx.extras["clerk"] = worker_clerk
    to_synthesise(m)
    out = m("draft_offering", title="Host Watch Starter", summary=SUMMARY, claims=[CLAIM])
    assert out["refused"] == "ORACLE_UNAVAILABLE"
    assert "Assign an available Oracle model different from the Lead" in out["detail"]
    assert not [p for p in worker_clerk.payloads if p["task"] == "review"]
    assert not list((library.librarian / "staging" / "offerings").glob("*.md"))
    assert (library.root / out["held_path"]).is_file()
    classes = {t["class"]: t for t in TicketStore(library).all(open_only=True)}
    assert "oracle_unavailable" in classes and classes["oracle_unavailable"]["owner"] == "owner"
    assert "held_claim" in classes and classes["held_claim"]["scope"].endswith("/claim:1")


def test_an_independent_oracle_reviews_the_claims_instead_of_the_clerk(library):
    reviewing(library)
    assign(library, lead="zai-org/GLM-5.3", oracle="google/gemma-4-26B-A4B-it")
    m = Model(library)
    worker_clerk, oracle = reviewer("holds"), reviewer("holds")
    m.ctx.extras["clerk"], m.ctx.extras["oracle"] = worker_clerk, oracle
    to_synthesise(m)
    out = m.ok("draft_offering", title="Host Watch Starter", summary=SUMMARY, claims=[CLAIM])
    review = notes.load(library.root / out["staged"]).frontmatter["review"]
    assert review["reviewer"] == "oracle" and review["independence"] == "independent"
    assert [p for p in oracle.payloads if p["task"] == "review"]
    assert not [p for p in worker_clerk.payloads if p["task"] == "review"]


def test_an_oracle_on_the_leads_own_model_fails_closed_with_no_clerk_fallback(library):
    """D6: an Oracle on the Lead's model is rejected and never falls back to Clerk."""
    reviewing(library)
    assign(library, lead="zai-org/GLM-5.3", oracle="zai-org/GLM-5.3")
    m = Model(library)
    worker_clerk, oracle = reviewer("holds"), reviewer("holds")
    m.ctx.extras["clerk"], m.ctx.extras["oracle"] = worker_clerk, oracle
    to_synthesise(m)
    out = m("draft_offering", title="Host Watch Starter", summary=SUMMARY, claims=[CLAIM])
    assert out["refused"] == "ORACLE_UNAVAILABLE"
    assert "Assign an available Oracle model different from the Lead" in out["detail"]
    assert not [p for p in oracle.payloads if p["task"] == "review"]
    assert not [p for p in worker_clerk.payloads if p["task"] == "review"]
    assert not list((library.librarian / "staging" / "offerings").glob("*.md"))
    classes = {t["class"]: t for t in TicketStore(library).all(open_only=True)}
    assert classes["oracle_unavailable"]["owner"] == "owner"
    assert classes["held_claim"]["owner"] == "lead"


def test_a_claim_no_review_completed_is_held_not_staged(library):
    """D6: an incomplete review holds the claim/offering unstaged and opens a held_claim ticket."""
    reviewing(library)
    assign(library, lead="zai-org/GLM-5.3", oracle="google/gemma-4-26B-A4B-it")
    m = Model(library)
    m.ctx.extras["oracle"] = clerk.Scripted(lambda payload: {"verdict": "maybe"}
                                            if payload["task"] == "review" else {})
    to_synthesise(m)
    out = m("draft_offering", title="Host Watch Starter", summary=SUMMARY, claims=[CLAIM])
    assert out["refused"] == "CLAIM_REVIEW_HELD"
    assert not list((library.librarian / "staging" / "offerings").glob("*.md"))
    assert (library.root / out["held_path"]).is_file()
    [ticket] = TicketStore(library).all(open_only=True)
    assert ticket["class"] == "held_claim" and ticket["owner"] == "lead"
    assert ticket["scope"].endswith("/claim:1")


def test_a_picker_change_keeps_the_oracles_own_assignment(vault):
    from resource_librarian.app import App
    from resource_librarian.keys import KeyStore
    app = App(vault, coordinate=True, keys=KeyStore(use_keyring=False), broker_timeout=5)
    try:
        assign(vault, oracle="google/gemma-4-26B-A4B-it")
        rows = app._chat_bindings_for_tiers([{"provider": "deepinfra", "model": "zai-org/GLM-5.3"}])
        assert rows["oracle"].model_id == "google/gemma-4-26B-A4B-it"
    finally:
        app.close_runtime()
