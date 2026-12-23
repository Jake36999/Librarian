"""Staged record reads share the existing short IO guard with atomic replacement."""
import json
import threading
from pathlib import Path

import pytest

from resource_librarian import coordination
from resource_librarian.file_access import file_access
from resource_librarian.staging import StagingStore


def _read(store, reader):
    if reader == "load":
        return [store.load("target")]
    if reader == "items":
        return list(store.items("source", status="enriched"))
    return store.summaries("source")


@pytest.mark.parametrize("reader", ["load", "items", "summaries"])
def test_staging_reader_waits_for_same_path_replacement_without_blocking_other_path(vault, monkeypatch, reader):
    store = StagingStore(vault)
    store.add({"id": "target", "kind": "source", "status": "approved"})
    path = store.path("target")
    entered, release, started, finished = (threading.Event() for _ in range(4))
    actual_replace = coordination.replace_file
    actual_read = Path.read_text
    results, failures = [], []

    def held_replace(source, destination):
        if destination == path:
            entered.set()
            assert release.wait(5), "replacement was not released"
        return actual_replace(source, destination)

    def windows_read(target, *args, **kwargs):
        # Deterministically emulate the Windows reader failure observed while
        # another Core thread owns the final replacement syscall.
        if target == path and entered.is_set() and not release.is_set():
            raise PermissionError(13, "replacement in progress", str(target))
        return actual_read(target, *args, **kwargs)

    monkeypatch.setattr(coordination, "replace_file", held_replace)
    monkeypatch.setattr(Path, "read_text", windows_read)

    def writer():
        try:
            store.save({"id": "target", "kind": "source", "status": "enriched"})
        except BaseException as exc:
            failures.append(exc)

    def read():
        started.set()
        try:
            results.extend(_read(store, reader))
        except BaseException as exc:
            failures.append(exc)
        finally:
            finished.set()

    write_thread = threading.Thread(target=writer)
    read_thread = threading.Thread(target=read)
    write_thread.start()
    try:
        assert entered.wait(3)
        read_thread.start()
        assert started.wait(3)
        premature = finished.wait(0.15)
        # This is per-file IO exclusion, never a whole-store lock.
        store.add({"id": "unrelated", "kind": "source", "status": "staged"})
        assert store.load("unrelated")["status"] == "staged"
    finally:
        release.set()
        write_thread.join(5)
        if read_thread.ident is not None:
            read_thread.join(5)
    assert not write_thread.is_alive() and not read_thread.is_alive()
    assert not failures, failures
    assert not premature, "reader overlapped same-path replacement"
    assert any(item["id"] == "target" and item["status"] == "enriched" for item in results)


@pytest.mark.parametrize("reader", ["load", "items", "summaries"])
@pytest.mark.parametrize("failure", ["permission", "malformed"])
def test_staging_read_errors_remain_visible(vault, monkeypatch, reader, failure):
    store = StagingStore(vault)
    store.add({"id": "target", "kind": "source", "status": "enriched"})
    path = store.path("target")
    if failure == "malformed":
        path.write_text("{invalid", encoding="utf-8")
        expected = json.JSONDecodeError
    else:
        original = Path.read_text
        def denied(target, *args, **kwargs):
            if target == path:
                raise PermissionError(13, "permanently denied", str(target))
            return original(target, *args, **kwargs)
        monkeypatch.setattr(Path, "read_text", denied)
        expected = PermissionError
    with pytest.raises(expected):
        _read(store, reader)


def test_staging_reader_order_status_and_reentrant_guard_are_preserved(vault):
    store = StagingStore(vault)
    for item_id, status in [("z-last", "staged"), ("a-first", "enriched"), ("target", "enriched")]:
        store.add({"id": item_id, "kind": "source", "status": status})
    assert [row["id"] for row in store.items("source")] == ["a-first", "target", "z-last"]
    assert [row["id"] for row in store.items("source", "enriched")] == ["a-first", "target"]
    assert [row["id"] for row in store.summaries("source")] == ["a-first", "target", "z-last"]
    with file_access(store.path("target")):
        assert store.load("target")["status"] == "enriched"
