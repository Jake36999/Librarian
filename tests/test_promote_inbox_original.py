"""R5: accepting a staged source whose own original is an
in-vault Markdown note of the same name (an Inbox dossier) must not be refused as
UNIQUE_NOTE_NAMES, must leave the library with one resolvable note of that name, and must
still refuse a genuine collision with an unrelated note."""
import pytest

from resource_librarian import notes, staging
from resource_librarian.app import App
from resource_librarian.keys import KeyStore

from conftest import add_source, write_note

NAME = "Dossier X"


def _item(file_rel):
    return {"id": "dossier-x", "kind": "source", "name": NAME, "source_kind": "document",
            "title": "Dossier X", "canonical_url": "unknown", "file": file_rel,
            "review": {"draft": {"status": "ok",
                                 "bottom_line": "Dossier X records the measured cache behaviour.",
                                 "what_it_solves": "Evidence for the cache sizing decision.",
                                 "model": "fixture-clerk"}},
            "sections": {"Claims": "The cache hit rate rose to 91 percent after resizing."},
            "evidence": []}


@pytest.fixture
def core(vault):
    for n in range(4):
        add_source(vault.root, f"other-{n}", f"An unrelated topic {n}.")
    write_note(vault.root, f"Inbox/{NAME}.md", "", "# Dossier X\n\n"
               "The cache hit rate rose to 91 percent after resizing.\n")
    app = App(vault, coordinate=True, keys=KeyStore(use_keyring=False), broker_timeout=5)
    app.set_mode("auto")
    try:
        yield app
    finally:
        app.close_runtime()


def _accept(core):
    return core.person_call("staging_decide", {"item_ids": ["dossier-x"], "decision": "accept"})


def _index_rows(core, name):
    return core.index_service.run(lambda ix: [dict(r) for r in ix.conn.execute(
        "SELECT path, shape FROM note WHERE name_lower = ?", (name.lower(),))])


def test_inbox_original_of_the_same_name_is_accepted_and_resolves_to_the_source(core):
    staging.StagingStore(core.vault).add(_item(f"Inbox/{NAME}.md"))
    preview = core.person_call("staging_preview", {"item_id": "dossier-x", "decision": "accept"})
    assert not any("UNIQUE_NOTE_NAMES" in p for p in preview.get("problems", [])), preview
    out = _accept(core)
    assert out["accepted"] == 1, out["results"]
    assert (core.vault.root / "Inbox" / f"{NAME}.md").is_file()          # original retained
    source = core.vault.root / "Sources/document" / f"{NAME}.md"
    assert notes.load(source).frontmatter["type"] == "source"
    stats = core.index_service.run(lambda ix: ix.stats())
    assert stats["duplicate_names"] == [], _index_rows(core, NAME)
    got = core.person_call("get_note", {"name": NAME})
    assert got.get("path") == f"Sources/document/{NAME}.md", got
    quote = core.person_call("check_quote", {"source": f"Sources/document/{NAME}.md",
                                             "quote": "cache hit rate rose to 91 percent"})
    assert quote.get("found") is True, quote


def test_an_unrelated_note_of_the_same_name_is_still_refused(core):
    write_note(core.vault.root, f"Notes/{NAME}.md", "", "# Someone else's note\n")
    other = core.vault.root / "Project/dossier.md"
    other.parent.mkdir(parents=True, exist_ok=True)
    other.write_text("# Dossier\n\nThe cache hit rate rose.\n", encoding="utf-8")
    staging.StagingStore(core.vault).add(_item("Project/dossier.md"))
    out = _accept(core)
    assert out["results"][0].get("refused") == "UNIQUE_NOTE_NAMES", out["results"]


def test_inbox_original_does_not_hide_an_existing_source_of_that_name(core):
    add_source(core.vault.root, NAME, "An existing source with the same name.")
    staging.StagingStore(core.vault).add(_item(f"Inbox/{NAME}.md"))
    out = _accept(core)
    assert out["results"][0].get("refused") == "UNIQUE_NOTE_NAMES", out["results"]


def test_approving_the_inbox_original_for_a_full_read_passes_validation(core):
    """"Approve for ingestion" on an Inbox dossier failed at the batch's
    validate stage as "already in the library: Inbox/<its own file>". It now uses the same
    exemption as acceptance, and still fails on an unrelated note of that name."""
    from resource_librarian.batch import _validate
    from resource_librarian.registry import Context
    ctx = Context(tier="curate", vault=core.vault, extras={"caller_kind": "person"})
    item = {**_item(f"Inbox/{NAME}.md"), "evidence": [{"quote": "x"}]}
    assert _validate(ctx, item)["status"] == "complete"
    write_note(core.vault.root, f"Notes/{NAME}.md", "", "# Someone else's note\n")
    core.index_service.run(lambda ix: ix.refresh())
    out = _validate(ctx, item)
    assert out["status"] == "failed" and "Notes/" in out["reason"]
