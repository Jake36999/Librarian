"""An interrupted archive move is recoverable.

Failures are injected at each effect boundary of `archive_note` (destination write, source
removal, index update, event append). After every one, the person's original bytes survive
somewhere, a retry (twice, as after two restarts) ends with exactly one archived and indexed note,
and nothing unrelated is overwritten or announced twice.
"""
from __future__ import annotations

import pathlib

import pytest

from resource_librarian import notes, tools  # noqa: F401  (registers tools)
from resource_librarian.registry import REGISTRY, Context
from resource_librarian.tools import authoring

BODY = "Original bytes that must survive every interruption.\n\nSecond paragraph."


def ctx_for(vault, session=True):
    ctx = Context(tier="contribute", vault=vault)
    if session:
        ctx.session = REGISTRY.call("open_session", {"purpose": "explore", "question": "q"},
                                    ctx)["opened"]
    return ctx


def archive(ctx, name="Old Plan"):
    return REGISTRY.call("archive_note", {"note": name, "reason": "superseded"}, ctx)


def make_note(vault, ctx, name="Old Plan"):
    out = REGISTRY.call("write_note", {"folder": "Notes", "name": name, "body": BODY}, ctx)
    assert out["written"] == f"Notes/{name}.md"
    return vault.root / out["written"]


def write_events(ctx, rel):
    from resource_librarian.tools.sessions import _store
    return [e for e in _store(ctx).events(ctx.session)
            if e.get("type") == "write" and e.get("tool") == "archive_note" and e.get("path") == rel]


def indexed_paths(ctx, name):
    """The paths the derived index holds for this note name (its own `note` table)."""
    from resource_librarian.tools.library import with_index
    return set(with_index(ctx, lambda index: [row[0] for row in index.conn.execute(
        "SELECT path FROM note WHERE name = ?", (name,)).fetchall()]))


def converge(ctx, vault, name="Old Plan"):
    """Two retries, as after two restarts."""
    for _ in range(2):
        out = archive(ctx, name)
        assert "archived" in out or out.get("error") == "invalid_arguments", out
    return vault.root / "Archive" / "Notes" / f"{name}.md"


def surviving_bytes(vault, name="Old Plan"):
    for rel in (f"Notes/{name}.md", f"Archive/Notes/{name}.md"):
        path = vault.root / rel
        if path.is_file() and BODY in notes.load(path).body:
            return True
    return False


def test_the_uninterrupted_move_still_works_and_records_one_event(vault):
    ctx = ctx_for(vault)
    make_note(vault, ctx)
    out = archive(ctx)
    assert out["archived"] == "Archive/Notes/Old Plan.md"
    assert not (vault.root / "Notes" / "Old Plan.md").exists()
    assert len(write_events(ctx, out["archived"])) == 1


def test_a_failed_destination_write_leaves_the_original_untouched(vault, monkeypatch):
    ctx = ctx_for(vault)
    source = make_note(vault, ctx)
    before = source.read_bytes()
    real = authoring.atomic_write_text
    monkeypatch.setattr(authoring, "atomic_write_text",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    assert archive(ctx)["error"] == "failed"
    assert source.read_bytes() == before and not list((vault.root / "Archive").rglob("*.md"))
    monkeypatch.setattr(authoring, "atomic_write_text", real)
    dest = converge(ctx, vault)
    assert dest.is_file() and not source.exists() and len(write_events(ctx, "Archive/Notes/Old Plan.md")) == 1


@pytest.mark.parametrize("boundary", ["temporary_write", "flush", "sync", "publish"])
def test_archive_preserves_source_when_destination_durability_fails(vault, monkeypatch, boundary):
    from contextlib import contextmanager
    from resource_librarian import coordination

    ctx = ctx_for(vault)
    source = make_note(vault, ctx)
    original = source.read_bytes()

    def fail(*args):
        raise OSError(f"simulated destination {boundary} failure")

    real_open = pathlib.Path.open

    @contextmanager
    def faulty_temp(path, *args, **kwargs):
        with real_open(path, *args, **kwargs) as handle:
            if path.parent == vault.root / "Archive/Notes" and path.suffix == ".tmp":
                if boundary == "temporary_write":
                    handle.write = fail
                else:
                    handle.flush = fail
            yield handle

    with monkeypatch.context() as patch:
        if boundary == "sync":
            patch.setattr(coordination.os, "fsync", fail)
        elif boundary == "publish":
            patch.setattr(coordination, "_publish_new_file", fail)
        else:
            patch.setattr(pathlib.Path, "open", faulty_temp)
        assert "archived" not in archive(ctx)

    assert source.read_bytes() == original
    assert not (vault.root / "Archive/Notes/Old Plan.md").exists()


def test_archive_preserves_an_independent_destination_created_at_publication(vault, monkeypatch):
    from resource_librarian import coordination

    ctx = ctx_for(vault)
    source = make_note(vault, ctx)
    original = source.read_bytes()
    publish = coordination._publish_new_file

    def competing_publish(temp, path):
        path.write_bytes(b"independent archive")
        publish(temp, path)

    monkeypatch.setattr(coordination, "_publish_new_file", competing_publish)
    result = archive(ctx)
    assert result["refused"] == "ARCHIVE_RECOVERY_CONFLICT"
    assert source.read_bytes() == original
    assert (vault.root / "Archive/Notes/Old Plan.md").read_bytes() == b"independent archive"


def test_archive_preserves_both_files_when_destination_validation_fails(vault, monkeypatch):
    ctx = ctx_for(vault)
    source = make_note(vault, ctx)
    original = source.read_bytes()
    monkeypatch.setattr(authoring, "_own_archive_copy", lambda *args: False)

    assert archive(ctx)["error"] == "failed"
    assert source.read_bytes() == original
    assert BODY in notes.load(vault.root / "Archive/Notes/Old Plan.md").body
    assert not write_events(ctx, "Archive/Notes/Old Plan.md")


def test_a_locked_source_leaves_both_copies_and_unjournaled_retry_refuses(vault, monkeypatch):
    ctx = ctx_for(vault)
    source = make_note(vault, ctx)
    real_unlink = authoring.unlink_archive_source

    def locked(self, *a, **k):
        if self == source:
            raise PermissionError("locked by another program")
        return real_unlink(self, *a, **k)
    monkeypatch.setattr(authoring, "unlink_archive_source", locked)
    assert archive(ctx)["error"] == "failed"
    assert source.is_file() and (vault.root / "Archive/Notes/Old Plan.md").is_file()
    assert surviving_bytes(vault) and not write_events(ctx, "Archive/Notes/Old Plan.md")
    monkeypatch.setattr(authoring, "unlink_archive_source", real_unlink)
    dest = vault.root / "Archive/Notes/Old Plan.md"
    assert archive(ctx)["refused"] == "ARCHIVE_RECOVERY_CONFLICT"
    assert source.is_file() and BODY in notes.load(dest).body
    assert not write_events(ctx, "Archive/Notes/Old Plan.md")


def test_a_pre_existing_unrelated_destination_is_never_overwritten(vault):
    ctx = ctx_for(vault)
    source = make_note(vault, ctx)
    dest = vault.root / "Archive" / "Notes" / "Old Plan.md"
    dest.parent.mkdir(parents=True)
    dest.write_text("---\ntype: note\n---\nSomeone else's archived note.\n", encoding="utf-8")
    kept = dest.read_bytes()
    out = archive(ctx)
    assert "archived" not in out and out.get("error") or out.get("refused")
    assert dest.read_bytes() == kept and BODY in notes.load(source).body
    assert not write_events(ctx, "Archive/Notes/Old Plan.md")


def test_a_destination_that_looks_like_it_but_has_other_text_is_a_conflict(vault):
    ctx = ctx_for(vault)
    source = make_note(vault, ctx)
    dest = vault.root / "Archive" / "Notes" / "Old Plan.md"
    dest.parent.mkdir(parents=True)
    dest.write_text("---\ntype: note\narchived_from: Notes/Old Plan.md\n---\nDifferent text.\n",
                    encoding="utf-8")
    kept = dest.read_bytes()
    out = archive(ctx)
    assert "archived" not in out
    assert dest.read_bytes() == kept and source.is_file()


@pytest.mark.parametrize("boundary", ["upsert_copy", "remove_source_row", "event"])
def test_failures_after_the_copy_converge_to_one_indexed_archived_note(vault, monkeypatch, boundary):
    ctx = ctx_for(vault)
    source = make_note(vault, ctx)
    real_with_index = authoring.with_index
    calls = {"n": 0}

    def flaky(c, fn):
        calls["n"] += 1
        want = {"upsert_copy": 1, "remove_source_row": 2}.get(boundary, 0)
        if calls["n"] == want:
            raise OSError("index unavailable")
        return real_with_index(c, fn)
    real_record = authoring._record
    if boundary == "event":
        monkeypatch.setattr(authoring, "_record",
                            lambda *a, **k: (_ for _ in ()).throw(OSError("log unavailable")))
    else:
        monkeypatch.setattr(authoring, "with_index", flaky)
    first = archive(ctx)
    assert first.get("error") == "failed" and surviving_bytes(vault)
    monkeypatch.setattr(authoring, "with_index", real_with_index)
    monkeypatch.setattr(authoring, "_record", real_record)
    dest = vault.root / "Archive/Notes/Old Plan.md"
    if source.exists():
        assert archive(ctx)["refused"] == "ARCHIVE_RECOVERY_CONFLICT"
        assert BODY in notes.load(source).body and BODY in notes.load(dest).body
        return
    else:
        # The move was complete in files; only derived state was behind. The next sync repairs it.
        from resource_librarian.tools.library import IndexGateway
        IndexGateway(ctx).run(lambda engine: None)
    assert dest.is_file() and not source.exists() and BODY in notes.load(dest).body
    paths = indexed_paths(ctx, "Old Plan")
    assert "Archive/Notes/Old Plan.md" in paths and "Notes/Old Plan.md" not in paths
    assert len(write_events(ctx, "Archive/Notes/Old Plan.md")) <= 1


def test_an_already_archived_note_is_not_archived_twice(vault):
    ctx = ctx_for(vault)
    make_note(vault, ctx)
    archive(ctx)
    again = archive(ctx)
    assert "archived" not in again
    assert len(write_events(ctx, "Archive/Notes/Old Plan.md")) == 1

def test_archive_retry_preserves_source_metadata_changed_after_copy(vault, monkeypatch):
    ctx = ctx_for(vault)
    source = make_note(vault, ctx)
    dest = vault.root / "Archive/Notes/Old Plan.md"
    unlink = authoring.unlink_archive_source

    def locked(path, *args, **kwargs):
        if path == source:
            raise PermissionError("locked")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(authoring, "unlink_archive_source", locked)
        assert archive(ctx)["error"] == "failed"
    archived_bytes = dest.read_bytes()
    original = notes.load(source)
    source.write_text(notes.render({**original.frontmatter, "description": "new metadata"},
                                   original.body), encoding="utf-8")
    changed_bytes = source.read_bytes()

    assert "archived" not in archive(ctx)
    assert source.read_bytes() == changed_bytes
    assert dest.read_bytes() == archived_bytes
    assert not write_events(ctx, "Archive/Notes/Old Plan.md")

def test_archive_retry_refuses_changed_archive_reason(vault, monkeypatch):
    ctx = ctx_for(vault)
    source = make_note(vault, ctx)
    dest = vault.root / "Archive/Notes/Old Plan.md"
    unlink = authoring.unlink_archive_source

    def locked(path, *args, **kwargs):
        if path == source:
            raise PermissionError("locked")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(authoring, "unlink_archive_source", locked)
        assert archive(ctx)["error"] == "failed"
    archived = notes.load(dest)
    dest.write_text(notes.render({**archived.frontmatter, "archived_reason": "unrelated"},
                                 archived.body), encoding="utf-8")
    source_bytes, destination_bytes = source.read_bytes(), dest.read_bytes()
    result = archive(ctx)
    assert result.get("refused") == "ARCHIVE_RECOVERY_CONFLICT"
    assert source.read_bytes() == source_bytes
    assert dest.read_bytes() == destination_bytes

def test_archive_does_not_unlink_after_destination_substitution(vault, monkeypatch):
    ctx = ctx_for(vault)
    source = make_note(vault, ctx)
    original = source.read_bytes()
    destination = vault.root / "Archive/Notes/Old Plan.md"
    with_index = authoring.with_index

    def substitute(c, callback):
        result = with_index(c, callback)
        if destination.is_file():
            destination.write_text("independently replaced archive", encoding="utf-8")
        return result

    monkeypatch.setattr(authoring, "with_index", substitute)
    result = archive(ctx)
    assert result.get("refused") == "ARCHIVE_RECOVERY_CONFLICT"
    assert source.read_bytes() == original
    assert destination.read_text(encoding="utf-8") == "independently replaced archive"

@pytest.mark.parametrize(("journaled", "boundary"), [(False, "unlink"), (True, "unlink"),
                                                   (True, "published_without_confirmation"),
                                                   (True, "after_unlink"), (True, "before_event"),
                                                   (True, "after_unlink_substitute_before_index"),
                                                   (True, "after_unlink_substitute_before_session"),
                                                   (True, "before_event_sync"), (True, "before_journal_done"),
                                                   (True, "retained_custody"),
                                                   (True, "posix_unconfirmed_empty"),
                                                   (True, "posix_confirmed_empty")])
def test_archive_retry_after_process_exit_preserves_one_copy_and_event(vault, journaled, boundary):
    import json
    import os
    import subprocess
    import sys

    if boundary.startswith("posix_") and os.name == "nt":
        pytest.skip("POSIX archive custody")
    ctx = ctx_for(vault)
    source = make_note(vault, ctx)
    destination = vault.root / "Archive/Notes/Old Plan.md"
    script = """
import json
import os
import sys
from pathlib import Path
from resource_librarian import coordination, session, tools
from resource_librarian.file_access import archive_removal_slot
from resource_librarian.tools import authoring
from resource_librarian.coordination import VaultWriter
from resource_librarian.index import IndexService
from resource_librarian.registry import Context, REGISTRY
from resource_librarian.vault import Vault

vault = Vault(Path(sys.argv[1]))
context = Context(tier="contribute", vault=vault, session=sys.argv[2])
writer = VaultWriter(vault) if sys.argv[4] == "journaled" else None
index = IndexService(vault) if writer is not None else None
if writer is not None:
    context.extras["vault_writer"] = writer
    context.extras["index_service"] = index
if sys.argv[3] in ("unlink", "after_unlink", "after_unlink_substitute_before_index",
                   "after_unlink_substitute_before_session"):
    unlink = authoring.unlink_archive_source
    source = vault.root / "Notes/Old Plan.md"
    def exit_before_unlink(path, *args, **kwargs):
        if path == source:
            if sys.argv[3] in ("after_unlink", "after_unlink_substitute_before_index",
                               "after_unlink_substitute_before_session"):
                unlink(path, *args, **kwargs)
            os._exit(73)
        return unlink(path, *args, **kwargs)
    authoring.unlink_archive_source = exit_before_unlink
elif sys.argv[3] == "substitute_before_index":
    real_with_index = authoring.with_index
    replaced = {"done": False}
    def substitute(c, callback):
        if not replaced["done"]:
            destination = vault.root / "Archive/Notes/Old Plan.md"
            external = destination.with_suffix(".external")
            external.write_text("independently replaced archive", encoding="utf-8")
            os.replace(external, destination)
            replaced["done"] = True
        return real_with_index(c, callback)
    authoring.with_index = substitute
elif sys.argv[3] == "during_reconcile":
    real_with_index = authoring.with_index
    reconciled = {"count": 0}
    def exit_after_first_index_repair(c, callback):
        result = real_with_index(c, callback)
        reconciled["count"] += 1
        if reconciled["count"] == 1:
            os._exit(73)
        return result
    authoring.with_index = exit_after_first_index_repair
elif sys.argv[3] == "substitute_before_event":
    real_record = authoring._record
    replaced = {"done": False}
    def substitute_record(c, tool_name, rel, operation_id="", **kwargs):
        if tool_name == "archive_note" and not replaced["done"]:
            destination = vault.root / "Archive/Notes/Old Plan.md"
            external = destination.with_suffix(".external")
            external.write_text("independently replaced before confirmation", encoding="utf-8")
            os.replace(external, destination)
            replaced["done"] = True
        return real_record(c, tool_name, rel, operation_id, **kwargs)
    authoring._record = substitute_record
elif sys.argv[3] == "published_without_confirmation":
    publish = coordination._publish_new_file
    def exit_after_publication(temp, destination):
        publish(temp, destination)
        os._exit(73)
    coordination._publish_new_file = exit_after_publication
elif sys.argv[3] == "before_event":
    record = authoring._record
    def exit_before_event(*args, **kwargs):
        if args[1] == "archive_note":
            os._exit(73)
        return record(*args, **kwargs)
    authoring._record = exit_before_event
elif sys.argv[3] == "before_event_sync":
    write_event = session._write_event_locked
    def stop_before_sync(path, event, **kwargs):
        if event.get("tool") == "archive_note":
            os.fsync = lambda fd: os._exit(73)
        return write_event(path, event, **kwargs)
    session._write_event_locked = stop_before_sync
elif sys.argv[3] == "before_journal_done":
    record = writer._record
    def exit_before_done(op):
        if op.archive and op.status == "done":
            os._exit(73)
        return record(op)
    writer._record = exit_before_done
elif sys.argv[3] == "retained_custody":
    def preserve_source_then_exit(path, snapshot, **kwargs):
        slot = archive_removal_slot(path)
        slot.parent.mkdir()
        path.rename(slot)
        os._exit(73)
    authoring.unlink_archive_source = preserve_source_then_exit
elif sys.argv[3] in ("posix_unconfirmed_empty", "posix_confirmed_empty"):
    record = writer.record_archive_intent
    def exit_at_removal_confirmation(intent):
        if intent.get("removal") == "confirmed":
            if sys.argv[3] == "posix_confirmed_empty":
                record(intent)
            os._exit(73)
        record(intent)
    writer.record_archive_intent = exit_at_removal_confirmation
try:
    arguments = {"note": "Old Plan", "reason": "superseded"}
    if sys.argv[3] == "race_reconcile":
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        start = Barrier(2)
        def retry(_):
            caller = Context(tier=context.tier, vault=vault, session=context.session, extras=dict(context.extras))
            start.wait(timeout=5)
            return REGISTRY.call("archive_note", arguments, caller)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(retry, range(2)))
        completed = [result for result in results if "archived" in result]
        assert len(completed) == 1, results
        result = completed[0]
    else:
        result = REGISTRY.call("archive_note", arguments, context)
    if writer is not None:
        result["pending_operation_ids"] = [row["operation_id"] for row in writer.interrupted_operations()]
finally:
    if writer is not None:
        writer.close()
        index.close()
print(json.dumps(result))
"""
    def run(mode):
        return subprocess.run([sys.executable, "-B", "-c", script, str(vault.root), ctx.session, mode,
                               "journaled" if journaled else "direct"],
                              capture_output=True, text=True, timeout=25)

    interrupted = run(boundary)
    assert interrupted.returncode == 73, (interrupted.stdout, interrupted.stderr)
    assert source.is_file() == (boundary in {"unlink", "published_without_confirmation"})
    assert destination.is_file()
    archived_bytes = destination.read_bytes()
    if boundary in {"retained_custody", "posix_unconfirmed_empty", "posix_confirmed_empty"}:
        from resource_librarian.file_access import archive_removal_slot

        slot = archive_removal_slot(source)
        if boundary == "posix_confirmed_empty":
            assert slot.parent.is_dir() and not slot.exists()
        else:
            captured = slot.read_bytes() if boundary == "retained_custody" else None
            for _ in range(2):
                retry = run("retry")
                assert retry.returncode == 0, retry.stderr
                assert json.loads(retry.stdout)["refused"] == "ARCHIVE_RECOVERY_CONFLICT"
                assert slot.parent.is_dir()
                assert (slot.read_bytes() if slot.exists() else None) == captured
                assert destination.read_bytes() == archived_bytes
            assert not write_events(ctx, "Archive/Notes/Old Plan.md")
            return
    if boundary == "published_without_confirmation" or not journaled:
        source_bytes = source.read_bytes()
        for _ in range(2):
            retry = run("retry")
            assert retry.returncode == 0, retry.stderr
            assert json.loads(retry.stdout)["refused"] == "ARCHIVE_RECOVERY_CONFLICT"
            assert source.read_bytes() == source_bytes and destination.read_bytes() == archived_bytes
        assert not write_events(ctx, "Archive/Notes/Old Plan.md")
        return
    if boundary == "after_unlink":
        interrupted_reconcile = run("during_reconcile")
        assert interrupted_reconcile.returncode == 73, interrupted_reconcile.stdout
        assert not write_events(ctx, "Archive/Notes/Old Plan.md")
    if boundary == "after_unlink_substitute_before_index":
        replacement = run("substitute_before_index")
        assert replacement.returncode == 0, replacement.stderr
        result = json.loads(replacement.stdout)
        assert result.get("refused") == "ARCHIVE_RECOVERY_CONFLICT", result
        assert not source.exists()
        assert destination.read_text(encoding="utf-8") == "independently replaced archive"
        assert not write_events(ctx, "Archive/Notes/Old Plan.md")
        return
    if boundary == "after_unlink_substitute_before_session":
        replacement = run("substitute_before_event")
        assert replacement.returncode == 0, replacement.stderr
        result = json.loads(replacement.stdout)
        assert result.get("refused") == "ARCHIVE_RECOVERY_CONFLICT", result
        assert not source.exists()
        assert destination.read_text(encoding="utf-8") == "independently replaced before confirmation"
        assert not write_events(ctx, "Archive/Notes/Old Plan.md")
        return
    retry = run("race_reconcile" if boundary == "after_unlink" else "retry")
    assert retry.returncode == 0, retry.stderr
    assert json.loads(retry.stdout)["archived"] == "Archive/Notes/Old Plan.md"
    second = run("retry")
    assert second.returncode == 0, second.stderr
    assert "archived" not in json.loads(second.stdout)
    assert not source.exists() and destination.read_bytes() == archived_bytes
    assert indexed_paths(ctx, "Old Plan") == {"Archive/Notes/Old Plan.md"}
    events = write_events(ctx, "Archive/Notes/Old Plan.md")
    assert len(events) == 1
    if journaled:
        journal = vault.librarian / "runtime" / "operations.jsonl"
        rows = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
        origin = next(row for row in rows if row.get("archive", {}).get("removal") == "authorized")
        assert events[0]["operation_id"] == origin["id"]
        assert any(row["status"] == "done" and row.get("archive") == origin["archive"] for row in rows)
        assert origin["id"] not in json.loads(second.stdout)["pending_operation_ids"]


def test_journaled_archive_preserves_a_byte_identical_recreated_source(vault, monkeypatch):
    from resource_librarian.coordination import VaultWriter
    from resource_librarian.index import IndexService

    ctx = ctx_for(vault)
    source = make_note(vault, ctx)
    original = source.read_bytes()
    dest = vault.root / "Archive/Notes/Old Plan.md"
    unlink = authoring.unlink_archive_source

    def locked(path, *args, **kwargs):
        if path == source:
            raise PermissionError("simulated locked source")
        return unlink(path, *args, **kwargs)

    writer = VaultWriter(vault)
    index = IndexService(vault)
    ctx.extras["vault_writer"] = writer
    ctx.extras["index_service"] = index
    try:
        with monkeypatch.context() as patch:
            patch.setattr(authoring, "unlink_archive_source", locked)
            assert archive(ctx)["error"] == "failed"
        archive_bytes = dest.read_bytes()
        source.rename(source.with_suffix(".original"))
        source.write_bytes(original)
        assert archive(ctx)["refused"] == "ARCHIVE_RECOVERY_CONFLICT"
        assert source.read_bytes() == original and dest.read_bytes() == archive_bytes
        assert not write_events(ctx, "Archive/Notes/Old Plan.md")
    finally:
        writer.close()
        index.close()


def test_journaled_archive_event_failure_reports_uncertain_effect(vault, monkeypatch):
    import json
    from resource_librarian import session
    from resource_librarian.coordination import VaultWriter
    from resource_librarian.index import IndexService
    from resource_librarian.tools.sessions import _store

    ctx = ctx_for(vault)
    source = make_note(vault, ctx)
    dest = vault.root / "Archive/Notes/Old Plan.md"

    def fail_sync(fd):
        raise OSError("simulated archive event failure")

    write_event = session._write_event_locked

    def fail_archive_sync(path, event, *, require_sync=False):
        if event.get("tool") != "archive_note":
            return write_event(path, event, require_sync=require_sync)
        with monkeypatch.context() as patch:
            patch.setattr(session.os, "fsync", fail_sync)
            return write_event(path, event, require_sync=require_sync)

    monkeypatch.setattr(session, "_write_event_locked", fail_archive_sync)
    writer = VaultWriter(vault)
    index = IndexService(vault)
    ctx.extras.update(vault_writer=writer, index_service=index)
    try:
        result = archive(ctx)
        assert result["error"] == "operation_completion_uncertain" and result["effect_uncertain"]
        rows = [json.loads(line) for line in writer.log_path.read_text(encoding="utf-8").splitlines()]
        original = next(row for row in rows if row.get("archive", {}).get("publication") == "confirmed")
        assert result["operation_id"] == original["id"]
        assert not source.exists() and BODY in notes.load(dest).body
        _store(ctx).append_archive_event(ctx.session, "Archive/Notes/Old Plan.md", original["id"])
        assert len(write_events(ctx, "Archive/Notes/Old Plan.md")) == 1
    finally:
        writer.close()
        index.close()


def test_archive_session_callback_reenters_core_writer_before_competing_write(vault, monkeypatch):
    """The real Core callback runs inline under the active writer and serializes a queued write."""
    import threading
    import time

    from resource_librarian import session
    from resource_librarian.coordination import VaultWriter
    from resource_librarian.index import IndexService

    ctx = ctx_for(vault)
    make_note(vault, ctx)
    writer = VaultWriter(vault)
    index = IndexService(vault)
    ctx.extras.update(vault_writer=writer, index_service=index)
    entered, release, queued, completed = (threading.Event() for _ in range(4))
    archive_result = []
    errors = []
    write_event = session._write_event_locked

    def gated_write(path, event, *, require_sync=False):
        if event.get("tool") == "archive_note":
            entered.set()
            if not release.wait(5):
                raise TimeoutError("test did not release archive session append")
        return write_event(path, event, require_sync=require_sync)

    monkeypatch.setattr(session, "_write_event_locked", gated_write)
    session.attach_core_writer(vault, writer)

    def do_archive():
        try:
            archive_result.append(archive(ctx))
        except BaseException as exc:
            errors.append(exc)

    def competing_write():
        queued.set()
        try:
            writer.submit(lambda: completed.set(), caller="archive-callback-contention")
        except BaseException as exc:
            errors.append(exc)

    first = threading.Thread(target=do_archive)
    second = threading.Thread(target=competing_write)
    try:
        first.start()
        assert entered.wait(5), "archive did not reach the active Core session callback"
        second.start()
        assert queued.wait(5)
        deadline = time.monotonic() + 5
        while writer._queue.qsize() == 0 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert writer._queue.qsize() == 1
        assert not completed.is_set()
        release.set()
        first.join(10)
        second.join(10)
        assert not first.is_alive() and not second.is_alive()
        assert not errors
        assert archive_result[0]["archived"] == "Archive/Notes/Old Plan.md"
        assert completed.is_set()
        assert len(write_events(ctx, "Archive/Notes/Old Plan.md")) == 1
    finally:
        release.set()
        if first.is_alive():
            first.join(10)
        if second.is_alive():
            second.join(10)
        writer.close()
        session.detach_core_writer(vault, writer)
        index.close()


def test_archive_index_wait_keeps_competing_writer_serialized(vault, monkeypatch):
    """The archive's real index-worker wait stays inside one serialized Core operation."""
    import threading
    import time

    from resource_librarian.coordination import VaultWriter
    from resource_librarian.index import IndexService

    ctx = ctx_for(vault)
    source = make_note(vault, ctx)
    destination = vault.root / "Archive/Notes/Old Plan.md"
    writer = VaultWriter(vault)
    index = IndexService(vault)
    ctx.extras.update(vault_writer=writer, index_service=index)
    entered_index, release_index, contender_started, contender_done = (
        threading.Event() for _ in range(4)
    )
    errors = []
    archive_results = []
    real_upsert = index._index.upsert

    def gated_upsert(path, *args, **kwargs):
        if path == destination:
            entered_index.set()
            if not release_index.wait(5):
                raise TimeoutError("test did not release archive index upsert")
        return real_upsert(path, *args, **kwargs)

    index._index.upsert = gated_upsert

    def do_archive():
        try:
            archive_results.append(archive(ctx))
        except BaseException as exc:
            errors.append(exc)

    def competing_write():
        contender_started.set()
        try:
            writer.submit(lambda: contender_done.set(), caller="archive-index-contention")
        except BaseException as exc:
            errors.append(exc)

    first = threading.Thread(target=do_archive)
    second = threading.Thread(target=competing_write)
    try:
        first.start()
        assert entered_index.wait(5), "archive did not reach the Core index worker"
        second.start()
        assert contender_started.wait(5)
        deadline = time.monotonic() + 5
        while writer._queue.qsize() == 0 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert writer._queue.qsize() == 1
        assert not contender_done.is_set()
        release_index.set()
        first.join(10)
        second.join(10)
        assert not first.is_alive() and not second.is_alive()
        assert not errors
        assert archive_results[0]["archived"] == "Archive/Notes/Old Plan.md"
        assert not source.exists() and destination.is_file()
        assert contender_done.is_set()
    finally:
        release_index.set()
        if first.is_alive():
            first.join(10)
        if second.is_alive():
            second.join(10)
        writer.close()
        index.close()


def test_independently_replaced_source_survives_guarded_removal(vault, monkeypatch):
    import subprocess
    import sys
    from resource_librarian.coordination import VaultWriter
    from resource_librarian.index import IndexService

    ctx = ctx_for(vault)
    source = make_note(vault, ctx)
    original = source.read_bytes()
    replacement = source.with_suffix(".replacement")
    replacement.write_bytes(original)
    unlink = authoring.unlink_archive_source

    def replace_before_removal(path, snapshot):
        subprocess.run([sys.executable, "-B", "-c", "import os,sys; os.replace(sys.argv[1], sys.argv[2])",
                        str(replacement), str(path)], check=True, timeout=15)
        return unlink(path, snapshot)

    monkeypatch.setattr(authoring, "unlink_archive_source", replace_before_removal)
    writer = VaultWriter(vault)
    index = IndexService(vault)
    ctx.extras.update(vault_writer=writer, index_service=index)
    try:
        result = archive(ctx)
        assert result["refused"] == "ARCHIVE_RECOVERY_CONFLICT"
        assert source.read_bytes() == original
        assert (vault.root / "Archive/Notes/Old Plan.md").is_file()
        assert not write_events(ctx, "Archive/Notes/Old Plan.md")
    finally:
        writer.close()
        index.close()


def test_posix_source_replacement_after_inode_open_survives_guarded_removal(vault, monkeypatch):
    import os
    import subprocess
    import sys

    if os.name == "nt":
        pytest.skip("POSIX rename-and-verify custody")

    from resource_librarian import file_access
    from resource_librarian.coordination import VaultWriter
    from resource_librarian.index import IndexService

    ctx = ctx_for(vault)
    source = make_note(vault, ctx)
    replacement = source.with_suffix(".replacement")
    replacement_bytes = b"independent replacement after source inode was opened\n"
    replacement.write_bytes(replacement_bytes)
    destination = vault.root / "Archive/Notes/Old Plan.md"
    unlink = authoring.unlink_archive_source
    real_open = os.open
    armed = {"value": False, "replaced": False}

    def replace_after_open(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if (
            armed["value"] and not armed["replaced"]
            and isinstance(path, (str, bytes, os.PathLike))
            and Path(path) == source and flags & getattr(os, "O_NOFOLLOW", 0)
        ):
            armed["replaced"] = True
            subprocess.run(
                [sys.executable, "-B", "-c", "import os,sys; os.replace(sys.argv[1], sys.argv[2])",
                 str(replacement), str(source)], check=True, timeout=15,
            )
        return fd

    def guarded(path, snapshot, **kwargs):
        if path == source:
            armed["value"] = True
        return unlink(path, snapshot, **kwargs)

    monkeypatch.setattr(file_access.os, "open", replace_after_open)
    monkeypatch.setattr(authoring, "unlink_archive_source", guarded)
    writer = VaultWriter(vault)
    index = IndexService(vault)
    ctx.extras.update(vault_writer=writer, index_service=index)
    try:
        result = archive(ctx)
        assert armed["replaced"]
        assert result.get("refused") == "ARCHIVE_RECOVERY_CONFLICT", result
        assert source.read_bytes() == replacement_bytes
        assert not replacement.exists()
        assert BODY in notes.load(destination).body
        assert not write_events(ctx, "Archive/Notes/Old Plan.md")
    finally:
        writer.close()
        index.close()
