"""WS2 qualification: concurrent reads during detach, cleanup journal recovery, and disjoint accounting."""
from __future__ import annotations

import hashlib
import json
import threading

import pytest

from resource_librarian import content_roots
from resource_librarian.folder_review import FolderReview
from resource_librarian.staging import StagingStore
from test_app import served  # noqa: F401
from test_folder_rollup_and_scale import _prepared_noise


def test_concurrent_reads_and_search_during_content_root_detach(served, tmp_path):
    app, client, _ = served
    root = tmp_path / "attached-concurrent"
    root.mkdir()
    target = root / "doc.md"
    target.write_text("# Concurrent\nAttached root content for detach concurrency test.\n", encoding="utf8")
    sibling = tmp_path / "sibling-root"
    sibling.mkdir()
    (sibling / "keep.md").write_text("# Sibling\nRetained sibling root.\n", encoding="utf8")

    manifest = content_roots.manifest_path(app.vault.root)
    manifest.write_text(json.dumps({
        "version": 1,
        "mode": "create",
        "roots": [
            {"path": ".", "access": "read_write"},
            {"path": str(root), "attached": True, "access": "read_only"},
            {"path": str(sibling), "attached": True, "access": "read_only"},
        ],
        "excludes": [],
    }), encoding="utf8")
    app.index_service.refresh()

    plan = client.post("/api/content-roots/detach/preview", {"root": str(root)})[1]
    errors: list[BaseException] = []
    stop = threading.Event()

    def reader_worker():
        try:
            while not stop.is_set():
                s, body = client.post("/api/tool/search", {"arguments": {"query": "Attached"}})
                assert s in (200, 409, 503), (s, body)
                assert content_roots.resolve_read_path(app.vault, sibling / "keep.md") == (sibling / "keep.md").resolve()
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=reader_worker) for _ in range(4)]
    for t in threads:
        t.start()
    try:
        status, done = client.post(
            "/api/content-roots/detach/apply",
            {"root": str(root), "fingerprint": plan["manifest_fingerprint"]},
        )
    finally:
        stop.set()
        for t in threads:
            t.join(timeout=5)

    assert not errors, errors
    assert status == 200 and done["applied"] and done["index_state"] == "refreshed"
    with pytest.raises(TypeError, match="outside the library"):
        content_roots.resolve_read_path(app.vault, target)
    assert target.read_text(encoding="utf8").startswith("# Concurrent")


def test_folder_cleanup_interruption_recovery_conflict_refusal_and_disjoint_accounting(vault):
    store = StagingStore(vault)
    folder_dir = store.folder("folder")
    candidate_ids = []
    original_bytes: dict[str, bytes] = {}
    for idx in range(3):
        card = _prepared_noise(f"cand-{idx}")
        store.add(card)
        candidate_ids.append(card["id"])
        original_bytes[card["id"]] = (folder_dir / f"{card['id']}.json").read_bytes()

    preserved = _prepared_noise("decided-keep", inherited=False, suggested_purpose="research-docs")
    preserved["history"] = [{"decision": "accept", "at": "2026-12-10T00:00:00Z"}]
    store.add(preserved)

    review = _prepared_noise("genuine-review", inherited=False, suggested_purpose="third-party")
    review["ambiguous"] = True
    store.add(review)

    service = FolderReview(vault)
    preview = service.prune_legacy_noise(dry_run=True)
    buckets = preview["buckets"]
    assert buckets == {
        "candidates": 3,
        "preserved_by_decision_or_history": 1,
        "active_genuine_review": 1,
        "malformed": 0,
    }
    assert sum(buckets.values()) == preview["total"] == 5

    # Simulate partial crash: journal written first, only first 2 of 3 cards moved to quarantine.
    journal_name = "folder-prune-" + ("a" * 32)
    qdir = vault.librarian / "quarantine" / journal_name
    qdir.mkdir(parents=True)
    manifest_rows = [
        {
            "id": cid,
            "from": (folder_dir / f"{cid}.json").relative_to(vault.root).as_posix(),
            "sha256": hashlib.sha256(original_bytes[cid]).hexdigest(),
        }
        for cid in candidate_ids
    ]
    (qdir / "manifest.json").write_text(json.dumps({"version": 1, "cards": manifest_rows}), encoding="utf8")
    for cid in candidate_ids[:2]:
        (folder_dir / f"{cid}.json").rename(qdir / f"{cid}.json")

    partial_restore = service.restore_legacy_noise(journal_name)
    assert partial_restore["restored"] == 2
    for cid in candidate_ids:
        assert (folder_dir / f"{cid}.json").read_bytes() == original_bytes[cid]

    # Full cleanup -> stale preview refusal -> conflict refusal -> exact restore.
    fresh_preview = service.prune_legacy_noise(dry_run=True)
    applied = service.prune_legacy_noise(dry_run=False, fingerprint=fresh_preview["fingerprint"])
    full_journal = applied["quarantine"].rsplit("/", 1)[-1]
    assert applied["removed"] == 3

    with pytest.raises(ValueError, match="FOLDER_PRUNE_PLAN_STALE"):
        service.prune_legacy_noise(dry_run=False, fingerprint=fresh_preview["fingerprint"])

    conflict_target = folder_dir / f"{candidate_ids[0]}.json"
    conflict_target.write_text('{"conflict": true}', encoding="utf8")
    with pytest.raises(ValueError, match="conflicting or missing card"):
        service.restore_legacy_noise(full_journal)
    assert conflict_target.read_text(encoding="utf8") == '{"conflict": true}'

    conflict_target.unlink()
    restored = service.restore_legacy_noise(full_journal)
    assert restored["restored"] == 3
    for cid in candidate_ids:
        assert (folder_dir / f"{cid}.json").read_bytes() == original_bytes[cid]
