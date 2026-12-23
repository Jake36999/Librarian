"""A brief's corpus written the way a lead writes it resolves, or says it does not
(F-B4-39)."""
from resource_librarian.session import normalize_corpus

from conftest import add_source
from test_sessions import Model, enable_oracle, library  # noqa: F401  (fixture)
from test_track_e_m7 import _walk_to_need


def test_entries_joined_by_semicolons_or_lines_are_separate():
    spec = normalize_corpus("Sources/Research/S1-KV.md; Sources/Research/S2-Counter.md\nosquery")
    assert spec["folders"] == ["Sources/Research/S1-KV.md", "Sources/Research/S2-Counter.md"]
    assert spec["sources"] == ["osquery"]


def test_a_comma_stays_inside_a_paper_name():
    spec = normalize_corpus("Liu, 2024 - KIVI A Tuning-Free Asymmetric 2bit Quantization")
    assert spec["sources"] == ["Liu, 2024 - KIVI A Tuning-Free Asymmetric 2bit Quantization"]


def test_two_note_paths_in_one_string_put_both_notes_in_the_corpus(library):
    add_source(library.root, "Corpus Paper", "Sparse kernel state indexing in SQL.",
               kind_folder="papers")
    m = Model(library)
    m.ctx.extras["oracle"] = enable_oracle(library)
    _walk_to_need(m, question="host state indexing")
    opened = m.ok("open_brief", need="kernel state indexing with SQL",
                  disqualifiers=["requires a GPU"],
                  corpus="Sources/papers/Corpus Paper.md; Sources/osquery.md")
    assert "Corpus Paper" in opened["already_held"]
    assert "corpus_warning" not in opened


def test_a_prose_corpus_that_matches_nothing_is_flagged_when_the_brief_opens(library):
    m = Model(library)
    m.ctx.extras["oracle"] = enable_oracle(library)
    _walk_to_need(m, question="host state indexing")
    opened = m.ok("open_brief", need="kernel state indexing with SQL",
                  disqualifiers=["requires a GPU"],
                  corpus="serving research notes and paper sources in Sources/")
    assert opened["already_held"] == []
    assert "matched this corpus" in opened["corpus_warning"]
    assert opened["brief_opened"] is False
    assert "brief" not in opened


def test_the_review_task_leaves_room_for_a_reasoning_oracle():
    """F-B4-38: live reviews by a reasoning Oracle ran to 2524 output
    tokens; at 1500 (+1024 reserve) six of ~45 returned nothing and held their claims."""
    from resource_librarian.clerk import KINDS
    assert KINDS["review"].max_tokens >= 3000


def test_the_research_verdict_review_leaves_room_for_a_reasoning_oracle():
    """F-R3-9: the summary-verdict review ran at 1600 (+1024 reserve);
    the reasoning Oracle spent all 2624 on thinking and the verdict came back
    'insufficient', so no offering could stage with the setting on."""
    from resource_librarian.clerk import KINDS
    from resource_librarian.research_verdict import KIND
    assert KINDS["review"].max_tokens >= 6000     # r3: 3 of 28 ran out at 3000 (+1024)
    assert KIND.max_tokens >= 8000                 # r3: ran out at 1600 and at 3000 (+1024)
    # ... and a full answer still fits the 120 s endpoint timeout at ~100 tokens/s.
    assert KIND.max_tokens + 1024 <= 100 * 120


def test_the_oracle_profile_does_not_clamp_its_review_budgets():
    """F-R3-9: the Oracle profile's output_budget (4096 default) clamped every
    review to 5120 on the wire, so the kinds' larger budgets never took effect."""
    from resource_librarian.agent_runtime import DEFAULT_PROFILES
    from resource_librarian.clerk import KINDS
    from resource_librarian.research_verdict import KIND
    budget = DEFAULT_PROFILES["oracle"].validate().output_budget
    assert budget >= KINDS["review"].max_tokens
    assert budget >= KIND.max_tokens
