from walks import library
from resource_librarian.oracle import resolved_model, independence


def test_browser_demo_fixture_starts_without_chat_or_reviewer_roles(tmp_path):
    vault = library(tmp_path / "demo", review_roles=False)
    assert resolved_model(vault, "lead") == ""
    assert resolved_model(vault, "oracle") == ""


def test_research_walk_still_seeds_an_independent_reviewer(tmp_path):
    vault = library(tmp_path / "walk")
    assert independence(vault, "lead", "oracle")["status"] == "independent"
