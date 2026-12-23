"""staging_list counts from cached summaries and reads only the page in full (2026-11-18)."""
from resource_librarian import staging, tools  # noqa: F401
from resource_librarian.init import init
from resource_librarian.registry import REGISTRY, Context
from resource_librarian.vault import Vault


def test_a_page_reads_only_its_own_items(tmp_path, monkeypatch):
    init(tmp_path / "lib"); vault = Vault(tmp_path / "lib")
    store = staging.StagingStore(vault)
    for n in range(30):
        store.add({"id": f"src-{n:02d}", "kind": "source", "name": f"Source {n}", "evidence": []})
    loads = []
    real = staging.StagingStore.load
    monkeypatch.setattr(staging.StagingStore, "load", lambda self, i: loads.append(i) or real(self, i))
    out = REGISTRY.call("staging_list", {"kind": "source", "status": "staged", "limit": 5, "offset": 10},
                        Context(tier="consult", vault=vault))
    assert out["total"] == 30 and [i["id"] for i in out["items"]] == [f"src-{n:02d}" for n in range(10, 15)]
    assert len(set(loads)) <= 5                       # only the page's items were read in full


def test_a_row_says_whether_a_draft_exists_and_what_kind_of_source_it_is(tmp_path):
    """F-R3-29 (r3 chat, 17 Dec): `drafted` was true only for a draft whose status is "ok", so a
    draft that needs review read as no draft at all, and the Lead told the person a draft had to be
    generated first. The row also lacked the source's kind, so a repository was called a paper."""
    init(tmp_path / "lib"); vault = Vault(tmp_path / "lib")
    store = staging.StagingStore(vault)
    store.add({"id": "repo", "kind": "source", "name": "Repo", "evidence": [], "source_kind": "repository",
               "review": {"draft": {"status": "ok", "bottom_line": "b"}}})
    store.add({"id": "page", "kind": "source", "name": "Page", "evidence": [], "source_kind": "page",
               "review": {"draft": {"status": "needs_review", "bottom_line": "b"}},
               "intake": {"quality": {"verdict": "metadata_only", "reason": "the abstract was read",
                                      "next": "the approved batch fetches the PDF"}}})
    store.add({"id": "bare", "kind": "source", "name": "Bare", "evidence": []})
    listed = REGISTRY.call("staging_list", {"kind": "source"}, Context(tier="consult", vault=vault))
    rows = {r["id"]: r for r in listed["items"]}
    # What deciding does is said with the list: approval is not acceptance.
    assert "only an accepted item joins the library" in listed["deciding"]
    assert "needs_review" in listed["deciding"]
    assert (rows["repo"]["draft"], rows["repo"]["drafted"], rows["repo"]["source_kind"]) == ("ok", True, "repository")
    assert (rows["page"]["draft"], rows["page"]["drafted"], rows["page"]["source_kind"]) == ("needs_review", False, "page")
    assert rows["bare"]["draft"] == "none" and rows["bare"]["drafted"] is False
    # What was captured and what deciding it does come from the capture's record, not a guess.
    assert (rows["page"]["captured"], rows["page"]["captured_reason"], rows["page"]["next"]) == \
        ("metadata_only", "the abstract was read", "the approved batch fetches the PDF")
    assert "captured" not in rows["bare"]


def test_the_decide_card_says_the_batch_reads_what_was_captured():
    """Three times the Lead said approving a
    repository's capture makes the batch read "all source files" / "deeper into the codebase",
    while the record says the batch reads what was captured (README and file tree). The
    staging_decide card still said "(read in full, ...)", the phrase B7 removed from capture."""
    card = REGISTRY.get("staging_decide").card
    text = f"{card.purpose} {card.use_when} {card.note}"
    assert "read in full" not in text
    assert "what was captured" in text and "README and file tree" in text
    assert "back for acceptance" in text
