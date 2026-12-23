"""Part 2.1: the pane's person-only routes for a project's files (read-only code viewer).

The pane could not reach project files at all. These routes give it the same view `read_project`
gives a Lead, with the same boundary: only a folder a person allowed (Settings -> Projects), never
version-control or sidecar state, never credentials, never outside the root, bounded in size, and
text only.
"""
from __future__ import annotations

import os
import urllib.parse

import pytest

from resource_librarian import projects

from test_app import served  # noqa: F401  (fixture)


def _q(**kw) -> str:
    return urllib.parse.urlencode(kw)


@pytest.fixture
def repo(served, tmp_path):
    app, client, _model = served
    root = tmp_path / "toy"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (root / "pkg" / "crlf.ts").write_bytes(b"const a = 1;\r\nconst b = 2;\r\n")
    (root / "README.md").write_text("# toy\n", encoding="utf-8")
    (root / ".gitignore").write_text("dist/\n", encoding="utf-8")
    (root / ".env").write_text("API_KEY=FAKE\n", encoding="utf-8")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("[remote]\nurl = https://u:tok@example.com/r.git\n", encoding="utf-8")
    (root / "node_modules" / "dep").mkdir(parents=True)
    (root / "node_modules" / "dep" / "index.js").write_text("x\n", encoding="utf-8")
    (root / "blob.bin").write_bytes(b"\x00\x01\x02binary")
    (root / "big.txt").write_text("x" * 2_100_000, encoding="utf-8")
    projects.set_enabled(app.vault, True)
    entry = projects.add_root(app.vault, str(root), project="Toy")
    return client, entry["id"], root


def test_a_file_comes_back_with_its_language_and_counts(repo):
    client, rid, _ = repo
    status, body = client.get("/api/project/file?" + _q(root=rid, path="pkg/calc.py"))
    assert status == 200, body
    assert body["language"] == "python" and body["lines"] == 2 and body["size"] > 0
    assert body["text"].startswith("def add") and body["binary"] is False
    assert body["path"] == "pkg/calc.py" and body["name"] == "calc.py" and body["revision"]


def test_crlf_text_is_normalised_for_display(repo):
    client, rid, _ = repo
    status, body = client.get("/api/project/file?" + _q(root=rid, path="pkg/crlf.ts"))
    assert status == 200 and "\r" not in body["text"] and body["language"] == "typescript"
    assert body["lines"] == 2 and "CRLF" in body["encoding_note"]


def test_the_listing_hides_dotfiles_credentials_and_heavy_folders(repo):
    client, rid, _ = repo
    status, body = client.get("/api/project/files?" + _q(root=rid))
    assert status == 200, body
    names = {e["name"] for e in body["entries"]}
    assert {"pkg", "README.md", "blob.bin"} <= names
    assert not names & {".git", ".env", ".gitignore", "node_modules"}
    status, inner = client.get("/api/project/files?" + _q(root=rid, dir="pkg"))
    assert {e["name"] for e in inner["entries"]} == {"calc.py", "crlf.ts"}
    assert all(e["kind"] in ("dir", "file") for e in body["entries"])


@pytest.mark.parametrize("path", [".git/config", ".git/HEAD", ".env", "librarian-app/manifest.json",
                                  "../outside.txt", "pkg/../../outside.txt"])
def test_the_boundary_refuses_with_403(repo, path):
    client, rid, _ = repo
    status, body = client.get("/api/project/file?" + _q(root=rid, path=path))
    assert status in (403, 404), (path, status, body)
    assert "tok@" not in str(body) and "FAKE" not in str(body)
    if path in (".git/config", ".env"):
        assert status == 403


def test_binary_and_oversize_files_get_readable_errors(repo):
    client, rid, _ = repo
    assert client.get("/api/project/file?" + _q(root=rid, path="blob.bin"))[0] == 415
    assert client.get("/api/project/file?" + _q(root=rid, path="big.txt"))[0] == 413
    assert client.get("/api/project/file?" + _q(root=rid, path="pkg/missing.py"))[0] == 404


def test_an_unknown_root_or_access_off_is_refused(repo, served):
    app, client, _m = served
    _, rid, _ = repo
    assert client.get("/api/project/file?" + _q(root="nope", path="README.md"))[0] in (403, 404)
    projects.set_enabled(app.vault, False)
    assert client.get("/api/project/file?" + _q(root=rid, path="README.md"))[0] == 403
    assert client.get("/api/project/files?" + _q(root=rid))[0] == 403


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_a_symlink_out_of_the_root_is_refused(repo, tmp_path):
    client, rid, root = repo
    outside = tmp_path / "outside.txt"
    outside.write_text("secret\n", encoding="utf-8")
    (root / "link.txt").symlink_to(outside)
    assert client.get("/api/project/file?" + _q(root=rid, path="link.txt"))[0] in (403, 404)


def test_every_read_is_logged_in_the_project_sidecar(repo):
    client, rid, root = repo
    client.get("/api/project/file?" + _q(root=rid, path="pkg/calc.py"))
    log = (root / "librarian-app" / "logs" / "access.jsonl").read_text(encoding="utf-8")
    assert "pkg/calc.py" in log and '"pane"' in log


def test_a_vault_script_reports_language_lines_and_clean_endings(served):
    app, client, _m = served
    (app.vault.root / "Notes").mkdir(exist_ok=True)
    (app.vault.root / "Notes" / "tally.py").write_bytes(b"x = 1\r\ny = 2\r\n")
    status, body = client.get("/api/file?path=Notes/tally.py")
    assert status == 200 and body["script"] == "python" and body["language"] == "python"
    assert body["lines"] == 2 and "\r" not in body["text"] and "CRLF" in body["encoding_note"]
    (app.vault.root / "Notes" / "blob.py").write_bytes(b"\x00\x01")
    assert client.get("/api/file?path=Notes/blob.py")[0] == 415


def test_allowing_edits_on_a_read_only_folder_is_a_refusal_not_a_server_error(served, tmp_path):
    """Campaign A: ticking Allow edits on a folder added while folder review is on came back 500."""
    app, client, _model = served
    root = tmp_path / "attached"
    root.mkdir()
    projects.set_enabled(app.vault, True)
    entry = projects.add_root(app.vault, str(root), project="Attached")
    data = projects.state(app.vault)
    for item in data["roots"]:
        if item["id"] == entry["id"]:
            item["access"] = "read_only"        # what add_root records for an attached source
    projects._save(app.vault, data)
    status, body = client.post("/api/projects/writes", {"id": entry["id"], "allowed": True})
    assert status == 403, body
    assert "FOLDER_READ_ONLY" in str(body) and "folder review" in str(body)
    assert projects.state(app.vault)["roots"][0].get("writes") in (False, None)
