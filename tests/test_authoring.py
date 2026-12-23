"""R1 (2026-09-30): the librarian writes its own notes - in Notes/ and
Projects/<p>/ only, never over a person's edits, always with the path - and can look at a
page or file before keeping it."""
from resource_librarian import intake, notes, tools  # noqa: F401  (registers tools)
from resource_librarian.broker import Broker
from resource_librarian.registry import REGISTRY, Context

from conftest import add_source, write_note


def call(vault, tool_name, /, tier="contribute", **args):
    return REGISTRY.call(tool_name, args, Context(tier=tier, vault=vault))


def a_project(vault, name="Demo"):
    return call(vault, "create_project", name=name, stage="planning", summary="A course.",
                pursuit_kind="course")


def test_a_note_is_written_indexed_and_findable_and_its_path_returned(vault):
    out = call(vault, "write_note", folder="Notes", name="Agile Study Plan",
               body="Day 1: read the Scrum Guide.")
    assert out["written"] == "Notes/Agile Study Plan.md" and out["created"] and out["findable"]
    note = notes.load(vault.root / out["written"])
    assert note.frontmatter["type"] == "note" and note.frontmatter["written_by"] == "librarian"
    found = call(vault, "search", query="Agile Study Plan", intent="orient")
    assert "error" not in found


def test_only_notes_and_project_folders_are_writable(vault):
    for folder in ("Sources", "Concepts/x", "Offerings", "About", ".librarian", "../outside",
                   "Projects/No Such Project"):
        out = call(vault, "write_note", folder=folder, name="x", body="y")
        assert out["error"] == "invalid_arguments", folder
    a_project(vault)
    assert call(vault, "write_note", folder="Projects/Demo", name="Week 1", body="b")["written"] \
        == "Projects/Demo/Week 1.md"


def test_an_existing_note_is_not_overwritten_without_replace(vault):
    first = call(vault, "write_note", folder="Notes", name="Plan", body="first")
    again = call(vault, "write_note", folder="Notes", name="Plan", body="second")
    assert again["error"] == "invalid_arguments" and "mode='replace'" in again["detail"]
    replaced = call(vault, "write_note", folder="Notes", name="Plan", body="second",
                    mode="replace", revision=first["revision"])
    assert not replaced["created"] and "+second" in replaced["diff"].replace(" ", "")


def test_a_note_a_person_edited_is_never_replaced(vault):
    out = call(vault, "write_note", folder="Notes", name="Plan", body="first")
    path = vault.root / out["written"]
    path.write_text(path.read_text(encoding="utf-8") + "\nMy own addition.\n", encoding="utf-8")
    stale = call(vault, "write_note", folder="Notes", name="Plan", body="new", mode="replace",
                 revision=out["revision"])
    assert stale["refused"] == "DOCUMENT_ACTIVE"               # changed since it was read
    read = call(vault, "get_note", name="Plan")
    refused = call(vault, "write_note", folder="Notes", name="Plan", body="new", mode="replace",
                   revision=read["revision"])
    assert refused["refused"] == "PERSON_CONFIRMS"
    assert "My own addition." in path.read_text(encoding="utf-8")


def test_a_name_used_elsewhere_in_the_vault_is_refused(vault):
    add_source(vault.root, "osquery", "Exposes the OS as SQL tables.")
    out = call(vault, "write_note", folder="Notes", name="osquery", body="x")
    assert out["error"] == "invalid_arguments" and "Sources/" in out["detail"]


def test_reserved_and_empty_names_are_refused(vault):
    for name in ("CON", "nul.md", "///"):
        assert call(vault, "write_note", folder="Notes", name=name, body="x")["error"] \
            == "invalid_arguments", name


def test_writes_wait_for_the_broker_in_the_core(vault):
    broker = Broker(mode="plan")                          # plan mode never writes
    out = REGISTRY.call("write_note", {"folder": "Notes", "name": "P", "body": "b"},
                        Context(tier="contribute", vault=vault, extras={"broker": broker}))
    assert out["refused"] == "PERMISSION_DENIED"
    assert not (vault.root / "Notes" / "P.md").exists()


def test_edit_appends_or_replaces_a_section_and_sets_fields(vault):
    written = call(vault, "write_note", folder="Notes", name="Plan",
                   body="# Plan\n\n## Monday\nRead.\n")
    out = call(vault, "edit_note", note="[[Plan]]", section="Monday", text="Then practise.",
               revision=written["revision"])
    assert "+Then practise." in out["diff"]
    again = call(vault, "edit_note", note="Plan", section="Tuesday", text="Stand-up.",
                 mode="replace", fields={"aliases": ["Study plan"]}, revision=out["revision"])
    note = notes.load(vault.root / "Notes" / "Plan.md")
    assert "Stand-up." in note.body and note.frontmatter["aliases"] == ["Study plan"]
    # still the librarian's own, unedited by a person: replace is still allowed
    assert "written" in call(vault, "write_note", folder="Notes", name="Plan", body="x",
                             mode="replace", revision=again["revision"])


def test_edit_refuses_typed_library_notes_and_protected_fields(vault):
    add_source(vault.root, "osquery", "Exposes the OS as SQL tables.")
    assert call(vault, "edit_note", note="osquery", section="Bottom Line",
                text="x")["error"] == "invalid_arguments"
    written = call(vault, "write_note", folder="Notes", name="Plan", body="b")
    assert call(vault, "edit_note", note="Plan", fields={"written_by": "person"},
                revision=written["revision"])["error"] == "invalid_arguments"


def test_update_project_changes_stage_goal_and_disqualifiers(vault):
    a_project(vault)
    out = call(vault, "update_project", name="Demo", stage="Active", goal="Pass year one.",
               disqualifiers=["paywalled"],
               revision=call(vault, "get_note", name="Demo")["revision"])
    note = notes.load(vault.root / "Projects" / "Demo.md")
    assert note.frontmatter["stage"] == "active" and note.frontmatter["disqualifiers"] == \
        ["paywalled"]
    assert "Pass year one." in note.sections()["Goal"] and out["diff"]
    assert call(vault, "update_project", name="Nope", stage="active")["error"] == \
        "invalid_arguments"


def test_archive_moves_a_note_and_keeps_it(vault):
    call(vault, "write_note", folder="Notes", name="Old Plan", body="b")
    out = call(vault, "archive_note", note="Old Plan", reason="superseded")
    assert out["archived"] == "Archive/Notes/Old Plan.md"
    assert not (vault.root / "Notes" / "Old Plan.md").exists()
    assert notes.load(vault.root / out["archived"]).frontmatter["archived_reason"] == "superseded"
    add_source(vault.root, "osquery", "Exposes the OS as SQL tables.")
    assert call(vault, "archive_note", note="osquery", reason="r")["error"] == \
        "invalid_arguments"                               # the person archives sources
    assert "archived" in call(vault, "archive_note", tier="curate", note="osquery", reason="r")


def test_read_url_reads_without_keeping(vault):
    page = ("<html><head><title>Scrum Guide</title></head><body><p>Scrum is a lightweight "
            "framework.</p></body></html>")
    out = REGISTRY.call("read_url", {"url": "https://scrumguides.org/"},
                        Context(tier="consult", vault=vault, extras={
                            "fetcher": intake.Replay({"https://scrumguides.org/": page})}))
    assert out["title"] == "Scrum Guide" and "lightweight framework" in out["text"]
    assert not (vault.librarian / "evidence").exists() or not list(
        (vault.librarian / "evidence").rglob("*.json"))
    assert call(vault, "read_url", url="Inbox/x.docx")["error"] == "invalid_arguments"


def test_read_file_and_list_files_stay_inside_the_vault(vault):
    import json
    from resource_librarian.content_roots import manifest_path
    # Explicitly own fixture material; unclassified/third-party reads have S4 tests.
    manifest_path(vault.root).write_text(json.dumps({'version': 1,
        'roots': [{'path': 'Inbox', 'authorship': 'owner_created'}]}), encoding='utf-8')
    (vault.root / "Inbox").mkdir(exist_ok=True)
    (vault.root / "Inbox" / "lab.txt").write_text("Lab 1: install Thunkable.", encoding="utf-8")
    listed = call(vault, "list_files", folder="Inbox")
    assert {"name": "lab.txt", "kind": "file", "bytes": 25} in listed["entries"]
    got = call(vault, "read_file", path="Inbox/lab.txt")
    assert got["text"] == "Lab 1: install Thunkable." and got["pages"] == 1
    for bad in ("../secret.txt", ".librarian/config.toml"):
        assert call(vault, "read_file", path=bad)["error"] == "invalid_arguments", bad


def test_check_notes_reports_broken_links_and_orphaned_sources(vault):
    add_source(vault.root, "osquery", "Exposes the OS as SQL tables.")
    write_note(vault.root, "Notes/Plan.md", "type: note", "See [[No Such Note]] and [[osquery]].\n")
    out = call(vault, "check_notes", tier="consult", limit=200)
    checks = {(v["check"], v["note"]) for v in out["violations"]}
    assert ("wikilinks_resolve", "Plan") in checks
    assert ("orphan_notes", "osquery") not in checks     # Plan links to it


def test_run_list_is_empty_before_any_run(vault):
    out = call(vault, "run_list", tier="consult")
    assert out['runs'] == []
    assert out['access']['sources']


def test_a_write_inside_a_session_is_listed_with_its_path_in_any_phase(vault):
    ctx = Context(tier="contribute", vault=vault)
    REGISTRY.call("open_session", {"purpose": "explore", "question": "agile"}, ctx)
    out = REGISTRY.call("write_note", {"folder": "Notes", "name": "Agile Plan", "body": "b"}, ctx)
    assert out["path"] == "Notes/Agile Plan.md", out                # the chat links `path`
    status = REGISTRY.call("session_status", {}, ctx)
    assert status["phase"] == "frame"
    assert {"tool": "write_note", "path": "Notes/Agile Plan.md"}.items() <= \
        [w for w in status["writes"] if w["tool"] == "write_note"][0].items()


def test_a_note_naming_its_sources_cannot_carry_a_quotation_they_do_not_hold(vault):
    """LH-2 (2026-12-10): a synthesis note said every quotation was checked; one read
    "supercapacitors preserved ..." where the source says "power-fail capacitors"."""
    add_source(vault.root, "Field Dossier",
               "Power-fail capacitors preserved the ring-buffer superblock in 120 of 120 trials.")
    related = {"related": ["Sources/repository/Field Dossier.md"]}
    bad = call(vault, "write_note", folder="Notes", name="Synthesis", frontmatter=related,
               body='The source says "supercapacitors preserved the ring-buffer superblock in '
                    '120 of 120 trials" - a short "false friend" is not checked.')
    assert bad["error"] == "invalid_arguments" and "supercapacitors" in bad["detail"]
    assert "power-fail capacitors" in bad["detail"].lower()      # what to quote instead
    assert not (vault.root / "Notes" / "Synthesis.md").exists()
    good = call(vault, "write_note", folder="Notes", name="Synthesis", frontmatter=related,
                body='The source says "power-fail capacitors preserved the ring-buffer '
                     'superblock in 120 of 120 trials" - my reading: hold-up works. '
                     '`"code with six words in it here"` is not a quotation.')
    assert good["written"] == "Notes/Synthesis.md"
    added = call(vault, "edit_note", note="Synthesis", section="More",
                 text='It "kept every committed frame through each brownout test run".',
                 revision=good["revision"])
    assert added["error"] == "invalid_arguments" and "kept every committed" in added["detail"]


def test_a_note_naming_no_source_quotes_freely(vault):
    out = call(vault, "write_note", folder="Notes", name="Plan",
               body='The person said "read the Scrum Guide before the first sprint starts".')
    assert out["written"] == "Notes/Plan.md"


def test_a_note_cannot_quote_the_summary_card_of_a_backed_source(vault):
    """LH-2 attempt 3: card-only lines were quoted while the note said they were
    paraphrased - a note quotes the source's passages, as a draft does."""
    from resource_librarian.evidence import EvidenceStore
    ev = EvidenceStore(vault).put("pdf_text", "https://example.org/backed",
                                  {"text": "Measured latency dropped from 40ms to 12ms in bench."})
    add_source(vault.root, "Backed Paper",
               "Card-only summary paraphrase claiming zero latency everywhere.",
               "Fast inference.", extra_fm=f"kind: paper\nevidence: ['{ev.id}']")
    related = {"related": ["[[Backed Paper]]"]}
    card = call(vault, "write_note", folder="Notes", name="Latency", frontmatter=related,
                body='It says "card-only summary paraphrase claiming zero latency everywhere".')
    assert card["error"] == "invalid_arguments" and "card-only" in card["detail"]
    ok = call(vault, "write_note", folder="Notes", name="Latency", frontmatter=related,
              body='It says "measured latency dropped from 40ms to 12ms in bench".')
    assert ok["written"] == "Notes/Latency.md"


def test_a_source_linked_only_in_the_body_is_held_to_its_words(vault):
    """LH-2 attempt 4: the Source was linked in the body, not in `related`, and its
    summary card was quoted as "the source states"."""
    from resource_librarian.evidence import EvidenceStore
    ev = EvidenceStore(vault).put("pdf_text", "https://example.org/backed2",
                                  {"text": "Measured latency dropped from 40ms to 12ms in bench."})
    add_source(vault.root, "Backed Paper",
               "Card-only summary paraphrase claiming zero latency everywhere.",
               "Fast inference.", extra_fm=f"kind: paper\nevidence: ['{ev.id}']")
    card = call(vault, "write_note", folder="Notes", name="Brief",
                body='[[Sources/repository/Backed Paper|Backed Paper]] says "card-only summary '
                     'paraphrase claiming zero latency everywhere".')
    assert card["error"] == "invalid_arguments" and "card-only" in card["detail"]
    call(vault, "write_note", folder="Notes", name="Older Draft Of The Latency Brief",
         body="An older line that someone wrote down here once.")
    ok = call(vault, "write_note", folder="Notes", name="Brief",
              body='[[Backed Paper]] says "measured latency dropped from 40ms to 12ms in bench"; '
                   'the older note "Older Draft Of The Latency Brief" said "an older line that '
                   'someone wrote down here once" ([[Older Draft Of The Latency Brief]]).')
    assert ok["written"] == "Notes/Brief.md", ok


def test_a_card_line_repeated_in_a_linked_note_is_still_the_card(vault):
    """LH-2 attempt 5: card lines quoted by an older linked note passed as that note's."""
    from resource_librarian.evidence import EvidenceStore
    ev = EvidenceStore(vault).put("pdf_text", "https://example.org/backed3",
                                  {"text": "Measured latency dropped from 40ms to 12ms in bench."})
    add_source(vault.root, "Backed Paper",
               "Card-only summary paraphrase claiming zero latency everywhere.",
               "Fast inference.", extra_fm=f"kind: paper\nevidence: ['{ev.id}']")
    call(vault, "write_note", folder="Notes", name="Old Brief",
         body="Earlier: card-only summary paraphrase claiming zero latency everywhere.")
    out = call(vault, "write_note", folder="Notes", name="New Brief",
               body='[[Backed Paper]] and [[Old Brief]]: "card-only summary paraphrase '
                    'claiming zero latency everywhere".')
    assert out["error"] == "invalid_arguments" and "card-only" in out["detail"]


def test_a_quotation_beside_the_wrong_source_is_refused_even_when_another_holds_it(vault):
    """Swapped labels with identical quote sets. The words are in
    Source B, the sentence attributes them to Source A: the named-set check passed this."""
    add_source(vault.root, "Paper Alpha", "Alpha measured the cache hit rate at ninety percent overall.")
    add_source(vault.root, "Paper Beta", "Beta measured the cache hit rate at forty percent overall.")
    related = {"related": ["Paper Alpha", "Paper Beta"]}
    swapped = call(vault, "write_note", folder="Notes", name="Swap", frontmatter=related,
                   body='[[Paper Alpha]] says "beta measured the cache hit rate at forty percent overall".')
    assert swapped["error"] == "invalid_arguments", swapped
    assert "Paper Beta" in swapped["detail"] and "Paper Alpha" in swapped["detail"]
    right = call(vault, "write_note", folder="Notes", name="Swap", frontmatter=related,
                 body='[[Paper Beta]] says "beta measured the cache hit rate at forty percent overall".')
    assert right["written"] == "Notes/Swap.md", right


def test_a_quotation_with_two_sources_beside_it_is_not_guessed_at(vault):
    """Ambiguous placement is not a mismatch: no false refusal where the attribution is unclear."""
    add_source(vault.root, "Paper Alpha", "Alpha measured the cache hit rate at ninety percent overall.")
    add_source(vault.root, "Paper Beta", "Beta measured the cache hit rate at forty percent overall.")
    out = call(vault, "write_note", folder="Notes", name="Both",
               frontmatter={"related": ["Paper Alpha", "Paper Beta"]},
               body='[[Paper Alpha]] and [[Paper Beta]] differ: "beta measured the cache hit rate '
                    'at forty percent overall".')
    assert out["written"] == "Notes/Both.md", out
    plain = call(vault, "write_note", folder="Notes", name="Plain",
                 frontmatter={"related": ["Paper Alpha", "Paper Beta"]},
                 body='One paper reported "beta measured the cache hit rate at forty percent overall".')
    assert plain["written"] == "Notes/Plain.md", plain
