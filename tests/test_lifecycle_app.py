"""Owner-only lifecycle controls use the Core writer and exact previews."""
import json

import pytest

from resource_librarian import content_roots
from resource_librarian.staging import StagingStore
from test_app import served  # noqa: F401
from test_folder_rollup_and_scale import _prepared_noise


def test_content_detach_app_uses_exact_preview_and_preserves_symlink(served, tmp_path):
    app, client, _ = served
    target = tmp_path / "target"
    target.mkdir()
    note = target / "source.md"
    note.write_bytes(b"keep exact bytes")
    link = tmp_path / "attached-link"
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"directory symlinks unavailable: {exc}")
    links = []
    for index in range(25):
        backing = tmp_path / f"backing-{index}"
        backing.mkdir()
        (backing / "retained.md").write_bytes(f"target {index}".encode())
        nested = target / f"link-{index}"
        nested.symlink_to(backing, target_is_directory=True)
        links.append((nested, backing))
    sibling = tmp_path / "sibling"
    sibling.mkdir()
    rows = [{"path": ".", "access": "read_write"},
            {"path": str(link), "attached": True, "access": "read_only"},
            {"path": str(sibling), "attached": True, "access": "read_only"}]
    manifest = content_roots.manifest_path(app.vault.root)
    manifest.write_text(json.dumps({"version": 1, "mode": "create", "roots": rows, "excludes": []}), encoding="utf8")
    assert client.get("/api/content-roots", token=False)[0] == 403
    assert len(client.get("/api/content-roots")[1]["roots"]) == 2
    status, plan = client.post("/api/content-roots/detach/preview", {"root": str(link)})
    assert status == 200
    assert client.post("/api/content-roots/detach/apply", {"root": str(link), "fingerprint": "stale"})[0] == 409
    status, result = client.post("/api/content-roots/detach/apply", {
        "root": str(link), "fingerprint": plan["manifest_fingerprint"]})
    assert status == 200 and result["applied"] and result["index_state"] == "refreshed"
    assert content_roots.load(app.vault.root)["roots"] == [rows[0], rows[2]]
    assert link.is_symlink() and note.read_bytes() == b"keep exact bytes"
    assert all(nested.is_symlink() and (backing / "retained.md").is_file() for nested, backing in links)
    with pytest.raises(TypeError, match="outside the library"):
        content_roots.resolve_read_path(app.vault, note)
    assert content_roots.resolve_read_path(app.vault, sibling) == sibling.resolve()


def test_folder_prune_app_preview_apply_restore_and_unqualified_hold(served):
    app, client, _ = served
    store = StagingStore(app.vault)
    store.add(_prepared_noise("candidate"))
    store.add(_prepared_noise("unknown", inherited=False, suggested_purpose="own-current"))
    status, preview = client.post("/api/folders/prune/preview")
    assert status == 200 and preview["unqualified_ids"] == ["unknown"]
    assert preview["reason_by_id"]["unknown"].startswith("retained")
    assert client.post("/api/folders/prune/apply", {"fingerprint": preview["fingerprint"]})[0] == 409
    card = store.load("unknown")
    card["ambiguous"] = True
    store.save(card)
    preview = client.post("/api/folders/prune/preview")[1]
    assert preview["qualification_complete"]
    status, applied = client.post("/api/folders/prune/apply", {"fingerprint": preview["fingerprint"]})
    assert status == 200 and applied["removed"] == 1
    journal = applied["quarantine"].rsplit("/", 1)[-1]
    status, restored = client.post("/api/folders/prune/restore", {"journal": journal})
    assert status == 200 and restored["restored"] == 1
    assert store.load("candidate")["id"] == "candidate"


def test_coordinated_core_applies_detach_and_cleanup_with_its_writer(vault, tmp_path):
    from resource_librarian.app import App
    from resource_librarian.keys import KeyStore
    root = tmp_path / "attached"
    root.mkdir()
    (root / "source.md").write_text("keep", encoding="utf8")
    manifest = content_roots.manifest_path(vault.root)
    manifest.write_text(json.dumps({"version": 1, "mode": "create", "roots": [
        {"path": ".", "access": "read_write"},
        {"path": str(root), "attached": True, "access": "read_only",
         "authorship": "owner_created", "purpose": "own-docs"}], "excludes": []}), encoding="utf8")
    store = StagingStore(vault)
    store.add(_prepared_noise("candidate"))
    app = App(vault, coordinate=True, keys=KeyStore(use_keyring=False))
    try:
        watcher_before = app.watcher.health()["scope"]["roots"]
        app.index_service.refresh()
        note_key = (root / "source.md").resolve().as_posix()
        assert app.index_service.run(lambda idx: note_key in idx._indexed_metadata())
        plan = app.preview_content_detach(str(root))
        done = app.apply_content_detach(str(root), plan["manifest_fingerprint"])
        assert done["applied"] and done["index_state"] == "refreshed"
        assert not app.index_service.run(lambda idx: note_key in idx._indexed_metadata())
        assert app.watcher.health()["scope"]["roots"] == watcher_before
        assert (root / "source.md").read_text(encoding="utf8") == "keep"
        preview = app.preview_folder_prune()
        moved = app.apply_folder_prune(preview["fingerprint"])
        assert moved["removed"] == 1
        journal = moved["quarantine"].rsplit("/", 1)[-1]
        assert app.restore_folder_prune(journal)["restored"] == 1
    finally:
        app.close_runtime()


def test_detach_does_not_silently_remove_independent_project_access(served, tmp_path):
    from resource_librarian import projects
    app, client, _ = served
    root = tmp_path / "project"
    root.mkdir()
    note = root / "source.md"
    note.write_text("independent", encoding="utf8")
    projects.set_enabled(app.vault, True)
    projects.add_root(app.vault, str(root), project="Independent")
    content_roots.manifest_path(app.vault.root).write_text(json.dumps({
        "version": 1, "mode": "create", "roots": [
            {"path": ".", "access": "read_write"},
            {"path": str(root), "attached": True, "access": "read_only"}],
        "excludes": []}), encoding="utf8")
    preview = client.post("/api/content-roots/detach/preview", {"root": str(root)})[1]
    status, done = client.post("/api/content-roots/detach/apply", {
        "root": str(root), "fingerprint": preview["manifest_fingerprint"]})
    assert status == 200 and done["applied"]
    assert content_roots.resolve_read_path(app.vault, note) == note.resolve()
    assert projects.state(app.vault)["roots"][0]["path"] == str(root)


def test_detach_refresh_failure_invalidates_recent_index(served, tmp_path, monkeypatch):
    from resource_librarian.registry import Context
    from resource_librarian.tools.library import _refreshed_recently
    from resource_librarian.vault import render_config
    import time
    app, client, _ = served
    root = tmp_path / "external"
    root.mkdir()
    content_roots.manifest_path(app.vault.root).write_text(json.dumps({
        "version": 1, "mode": "create", "roots": [
            {"path": ".", "access": "read_write"},
            {"path": str(root), "attached": True, "access": "read_only"}], "excludes": []}), encoding="utf8")
    config = app.vault.config()
    config.setdefault("search", {})["refresh_seconds"] = 3600
    app.vault.config_path.write_text(render_config(config), encoding="utf8")
    from resource_librarian.index import refresh_scope_token
    def mark_recent(idx):
        idx._refreshed_at = time.monotonic()
        idx._refreshed_scope = refresh_scope_token(app.vault)
    app.index_service.run(mark_recent)
    ctx = Context(vault=app.vault)
    assert _refreshed_recently(ctx, app.index_service._index)
    preview = client.post("/api/content-roots/detach/preview", {"root": str(root)})[1]
    monkeypatch.setattr(app.index_service, "refresh", lambda: (_ for _ in ()).throw(OSError("fixture")))
    status, done = client.post("/api/content-roots/detach/apply", {
        "root": str(root), "fingerprint": preview["manifest_fingerprint"]})
    assert status == 200 and done["index_state"] == "refresh_required: OSError"
    assert not _refreshed_recently(ctx, app.index_service._index)
    status, result = client.post("/api/tool/search", {"arguments": {"query": "external"}})
    assert status != 200 or result.get("error"), result


def test_recent_index_is_not_reused_after_external_manifest_change(vault, tmp_path):
    from resource_librarian.index import Index, refresh_scope_token
    from resource_librarian.registry import Context
    from resource_librarian.tools.library import _refreshed_recently
    from resource_librarian.vault import render_config
    import time
    config = vault.config()
    config.setdefault("search", {})["refresh_seconds"] = 3600
    vault.config_path.write_text(render_config(config), encoding="utf8")
    index = Index(vault)
    try:
        index._refreshed_at = time.monotonic()
        index._refreshed_scope = refresh_scope_token(vault)
        assert _refreshed_recently(Context(vault=vault), index)
        content_roots.manifest_path(vault.root).write_text(json.dumps({
            "version": 1, "mode": "create", "roots": [{"path": ".", "access": "read_write"}],
            "excludes": []}), encoding="utf8")
        assert not _refreshed_recently(Context(vault=vault), index)
    finally:
        index.close()
