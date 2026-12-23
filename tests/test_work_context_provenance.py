"""Context packages preserve the identity of each approved read surface."""
from __future__ import annotations

import hashlib
import json
import subprocess

from resource_librarian import tools  # noqa: F401
from resource_librarian.projects import add_root, file_dirty, revision, set_enabled
from resource_librarian.registry import Card, Context, REGISTRY, ToolSpec
from resource_librarian.work_context import Artifacts, assemble


def person(vault):
    return Context(tier="curate", vault=vault, extras={"caller_kind": "person"})


def test_project_revision_and_dirty_state_support_linked_worktrees(tmp_path):
    source = tmp_path / "repository"
    source.mkdir()
    tracked = source / "source.txt"
    tracked.write_text("committed\n", encoding="utf-8")
    subprocess.run(["git", "init", "--quiet", str(source)], check=True)
    subprocess.run(["git", "-C", str(source), "config", "user.name", "Scratch"], check=True)
    subprocess.run(["git", "-C", str(source), "config", "user.email",
                    "scratch@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(source), "add", "source.txt"], check=True)
    subprocess.run(["git", "-C", str(source), "commit", "--quiet", "-m", "baseline"], check=True)
    linked = tmp_path / "linked-worktree"
    subprocess.run(["git", "-C", str(source), "worktree", "add", "--quiet", "--detach",
                    str(linked), "HEAD"], check=True)
    assert (linked / ".git").is_file()
    head = subprocess.check_output(["git", "-C", str(linked), "rev-parse", "HEAD"], text=True).strip()

    assert revision(linked) == head
    assert file_dirty(linked, "source.txt") is False
    (linked / "source.txt").write_text("modified in linked worktree\n", encoding="utf-8")
    assert file_dirty(linked, "source.txt") is True


def test_context_binds_note_and_dirty_project_to_current_source_identity(vault, tmp_path):
    ctx = person(vault)
    note_path = vault.root / "About" / "Rules.md"
    note = REGISTRY.call("get_note", {"name": "Rules"}, ctx)
    assert note["found"] and note["revision"]

    project_root = tmp_path / "scratch-project"
    project_root.mkdir()
    source = project_root / "evidence.txt"
    source.write_text("Committed baseline.\n", encoding="utf-8")
    subprocess.run(["git", "init", "--quiet", str(project_root)], check=True)
    subprocess.run(["git", "-C", str(project_root), "config", "user.name", "Scratch"], check=True)
    subprocess.run(["git", "-C", str(project_root), "config", "user.email",
                    "scratch@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(project_root), "add", "evidence.txt"], check=True)
    subprocess.run(["git", "-C", str(project_root), "commit", "--quiet", "-m", "baseline"], check=True)
    head = revision(project_root)
    source.write_text("Current uncommitted evidence.\n", encoding="utf-8")

    set_enabled(vault, True)
    add_root(vault, str(project_root), project="Scratch Project")
    project_note = vault.root / "Projects" / "Scratch Project.md"
    project_note.parent.mkdir(parents=True, exist_ok=True)
    project_note.write_text(
        "---\ntype: project\nstatus: active\nrepository: " + json.dumps(str(project_root)) +
        "\n---\n\n## Summary\nScratch provenance fixture.\n", encoding="utf-8")
    current_bytes = source.read_bytes()
    project_read = REGISTRY.call("read_project", {
        "project": "Scratch Project", "path": "evidence.txt"}, ctx)
    assert project_read["sha256"] == hashlib.sha256(current_bytes).hexdigest()
    assert project_read["revision"] == head and project_read["dirty"] is True

    package = assemble(ctx, [
        {"id": "note", "reason": "answer from this library note", "tool": "get_note",
         "arguments": {"name": "Rules"}},
        {"id": "project", "reason": "inspect current project evidence", "tool": "read_project",
         "arguments": {"project": "Scratch Project", "path": "evidence.txt"}},
    ])
    entries = {item["id"]: item for item in package["sources"]}
    assert entries["note"]["revision"] == note["revision"]
    assert entries["note"]["original_sha256"] == hashlib.sha256(note_path.read_bytes()).hexdigest()
    assert entries["project"]["revision"] == head
    assert entries["project"]["original_sha256"] == hashlib.sha256(current_bytes).hexdigest()
    assert entries["project"]["dirty"] is True
    assert entries["project"]["locator"] == "evidence.txt"

    stored = Artifacts(vault).get(package["reference"])
    assert stored["manifest_sha256"] == package["manifest_sha256"]
    assert stored["sources"][1]["original_sha256"] == entries["project"]["original_sha256"]
    assert file_dirty(project_root, "evidence.txt") is True

    repeated = assemble(ctx, [
        {"id": "note", "reason": "answer from this library note", "tool": "get_note",
         "arguments": {"name": "Rules"}},
        {"id": "project", "reason": "inspect current project evidence", "tool": "read_project",
         "arguments": {"project": "Scratch Project", "path": "evidence.txt"}},
    ])
    assert repeated["reused"] is True
    source.write_text("Changed uncommitted evidence.\n", encoding="utf-8")
    changed = assemble(ctx, [
        {"id": "note", "reason": "answer from this library note", "tool": "get_note",
         "arguments": {"name": "Rules"}},
        {"id": "project", "reason": "inspect current project evidence", "tool": "read_project",
         "arguments": {"project": "Scratch Project", "path": "evidence.txt"}},
    ])
    assert changed["reused"] is False
    assert changed["reuse_key"] != package["reuse_key"]


def test_context_records_geo_snapshot_and_required_anchor_omission(vault):
    def packet(ctx, anchors: list[str] = ()):
        return {"snapshot_id": "synthetic-snapshot-01",
                "anchors": [{"ref": "entity-1", "text": "Synthetic evidence."}]}

    name = "mcp__test__compile_task_packet"
    REGISTRY.register(ToolSpec(name=name, fn=packet, tier="consult", effect="read",
                               card=Card("Compile synthetic packet"), external=True,
                               needs_vault=False))
    try:
        package = assemble(person(vault), [
            {"id": "geo", "reason": "include indexed anchor", "tool": name,
             "arguments": {"anchors": ["entity-1"]}},
            {"id": "missing", "reason": "required anchor must be present", "tool": name,
             "arguments": {"anchors": ["missing-entity"]}},
            {"id": "missing-file", "reason": "required source must be retrievable",
             "tool": "read_file", "arguments": {"path": "not-present.txt"}},
        ])
        entries = {item["id"]: item for item in package["sources"]}
        assert entries["geo"]["status"] == "supplied"
        assert entries["geo"]["snapshot"] == "synthetic-snapshot-01"
        assert entries["missing"]["status"] == "missing"
        assert "missing-entity" in entries["missing"]["gap"]
        assert entries["missing-file"]["status"] == "missing"
        assert "not-present.txt" in entries["missing-file"]["gap"]
        assert package["required_gaps"] == ["missing", "missing-file"]
        assert Artifacts(vault).get(package["reference"])["sources"][0]["snapshot"] == \
            "synthetic-snapshot-01"
    finally:
        REGISTRY.unregister(name)


def test_a_long_project_file_is_assembled_whole_not_cut(vault, tmp_path):
    """A work ticket's read_project source was cut at 20,000 characters
    and assembled as if it were the whole file; it is now paged to the end."""
    ctx = person(vault)
    project_root = tmp_path / "long-project"
    project_root.mkdir()
    body = "".join(f"row {i:06d}\n" for i in range(5000))                # 55,000 characters
    (project_root / "long.txt").write_text(body, encoding="utf-8", newline="\n")
    subprocess.run(["git", "init", "--quiet", str(project_root)], check=True)
    subprocess.run(["git", "-C", str(project_root), "config", "user.name", "Scratch"], check=True)
    subprocess.run(["git", "-C", str(project_root), "config", "user.email",
                    "scratch@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(project_root), "add", "long.txt"], check=True)
    subprocess.run(["git", "-C", str(project_root), "commit", "--quiet", "-m", "baseline"], check=True)
    set_enabled(vault, True)
    add_root(vault, str(project_root), project="Long Project")
    note = vault.root / "Projects" / "Long Project.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("---\ntype: project\nstatus: active\nrepository: " + json.dumps(str(project_root)) +
                    "\n---\n\n## Summary\nLong file fixture.\n", encoding="utf-8")
    package = assemble(ctx, [
        {"id": "long", "reason": "the whole file", "tool": "read_project",
         "arguments": {"project": "Long Project", "path": "long.txt"}}])
    (entry,) = [s for s in package["sources"] if s["id"] == "long"]
    assert entry["status"] == "supplied", entry.get("gap")
    assert entry["text"] == body
    assert entry["original_sha256"] == hashlib.sha256(body.encode("utf-8")).hexdigest()


def test_a_refused_source_read_keeps_the_tools_own_reason(vault, tmp_path):
    """F-R3-16: a work source {project, revision} for read_project (which takes no
    revision) was reported only as "source read refused or unavailable", so neither the person nor
    the Lead could see what to change. The gap now carries the tool's own refusal."""
    ctx = person(vault)
    project_root = tmp_path / "gap-project"
    project_root.mkdir()
    (project_root / "a.txt").write_text("a\n", encoding="utf-8")
    subprocess.run(["git", "init", "--quiet", str(project_root)], check=True)
    set_enabled(vault, True)
    add_root(vault, str(project_root), project="Gap Project")
    package = assemble(ctx, [
        {"id": "repo", "reason": "the repository", "tool": "read_project",
         "arguments": {"project": "Gap Project", "revision": "abc123"}}])
    (entry,) = package["sources"]
    assert entry["status"] == "missing" and package["required_gaps"] == ["repo"]
    assert entry["gap"].startswith("source read refused or unavailable: "), entry["gap"]
    assert "revision" in entry["gap"], entry["gap"]


def test_a_gap_keeps_its_code_and_a_remedy_placed_after_a_long_prefix():
    """The structured cause is outside the clipped text, and a long
    detail keeps its end, where the remedy is."""
    from resource_librarian.work_context import GAP_REASON_CHARS, _gap_reason
    detail = "the read failed because " + "context " * 80 + "Remedy: pass project and path, not revision."
    out = _gap_reason({"refused": "PROJECT_AMBIGUOUS", "detail": detail})
    assert out.startswith("source read refused or unavailable: the read failed")
    assert "Remedy: pass project and path, not revision." in out
    assert out.endswith("[code: PROJECT_AMBIGUOUS]") and " ... " in out
    assert len(out) <= len("source read refused or unavailable: ") + GAP_REASON_CHARS + len(" [code: PROJECT_AMBIGUOUS]")
    short = _gap_reason({"error": "failed", "detail": "no file"})
    assert short == "source read refused or unavailable: no file [code: failed]"
    assert _gap_reason(None) == "source read refused or unavailable"
