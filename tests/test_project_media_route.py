"""One media file of an attached project folder, with byte ranges.

What it checks: the allow-list (no SVG, no PDF),
code_view's boundary guards, single byte ranges (206/416), and a response that is only
ever displayed (nosniff, sandbox CSP)."""
from __future__ import annotations

import os
import urllib.error
import urllib.parse
import urllib.request

import pytest

from resource_librarian import projects
from resource_librarian.media_view import byte_range
from resource_librarian.code_view import CodeViewError

from test_app import served  # noqa: F401  (fixture)

VIDEO = bytes(range(256)) * 40          # 10,240 bytes


def _get(client, root, path, headers=None, token=True):
    query = urllib.parse.urlencode({"root": root, "path": path})
    head = {**({"X-Librarian-Token": client.token} if token else {}), **(headers or {})}
    req = urllib.request.Request(f"{client.base}/api/project/media?{query}", headers=head)
    try:
        with urllib.request.urlopen(req, timeout=30) as reply:
            return reply.status, dict(reply.headers), reply.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


@pytest.fixture
def repo(served, tmp_path):
    app, client, _model = served
    root = tmp_path / "toy"
    (root / "media").mkdir(parents=True)
    (root / "media" / "clip.mp4").write_bytes(VIDEO)
    (root / "media" / "frame.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    (root / "media" / "logo.svg").write_text("<svg onload='alert(1)'/>", encoding="utf-8")
    (root / "media" / "paper.pdf").write_bytes(b"%PDF-1.7\n")
    (root / ".git").mkdir()
    (root / ".git" / "shot.png").write_bytes(b"\x89PNG")
    (root / "secrets").mkdir()
    (root / ".env").write_text("API_KEY=FAKE\n", encoding="utf-8")
    outside = tmp_path / "outside.mp4"
    outside.write_bytes(b"outside")
    projects.set_enabled(app.vault, True)
    entry = projects.add_root(app.vault, str(root), project="Toy")
    return client, entry["id"], root, outside


def test_a_media_file_is_served_whole_and_only_for_display(repo):
    client, rid, _root, _ = repo
    status, head, body = _get(client, rid, "media/clip.mp4")
    assert status == 200 and body == VIDEO
    assert head["Content-Type"] == "video/mp4" and head["Accept-Ranges"] == "bytes"
    assert head["X-Content-Type-Options"] == "nosniff"
    assert head["Content-Security-Policy"] == "sandbox; default-src 'none'"
    assert head["Cache-Control"] == "no-store"


def test_a_byte_range_seeks(repo):
    client, rid, _root, _ = repo
    status, head, body = _get(client, rid, "media/clip.mp4", {"Range": "bytes=100-199"})
    assert status == 206 and body == VIDEO[100:200]
    assert head["Content-Range"] == f"bytes 100-199/{len(VIDEO)}"
    status, head, body = _get(client, rid, "media/clip.mp4", {"Range": "bytes=-16"})
    assert status == 206 and body == VIDEO[-16:]
    status, head, _ = _get(client, rid, "media/clip.mp4", {"Range": f"bytes={len(VIDEO)}-"})
    assert status == 416 and head["Content-Range"] == f"bytes */{len(VIDEO)}"
    status, _head, body = _get(client, rid, "media/clip.mp4", {"Range": "bytes=0-1,5-9"})
    assert status == 200 and body == VIDEO          # not a single simple range: the whole file


@pytest.mark.parametrize("path,code", [
    ("media/logo.svg", 415), ("media/paper.pdf", 415),       # both can carry script
    (".git/shot.png", 403), (".env", 403),                   # library/VCS state, credentials
    ("../outside.mp4", 403), ("media/missing.mp4", 404), ("", 404),
])
def test_the_boundary_holds(repo, path, code):
    client, rid, _root, _ = repo
    status, _head, _body = _get(client, rid, path)
    assert status == code, path


def test_a_symlink_out_of_the_folder_is_refused(repo):
    client, rid, root, outside = repo
    link = root / "media" / "link.mp4"
    try:
        os.symlink(outside, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available to this user")
    status, _head, _body = _get(client, rid, "media/link.mp4")
    assert status == 403


def test_the_route_needs_the_owner_token(repo):
    client, rid, _root, _ = repo
    status, _head, _body = _get(client, rid, "media/clip.mp4", token=False)
    assert status in {401, 403}


def test_byte_range_parsing():
    assert byte_range("", 10) is None and byte_range("bytes=-", 10) is None
    assert byte_range("bytes=2-", 10) == (2, 9) and byte_range("bytes=2-99", 10) == (2, 9)
    assert byte_range("bytes=-3", 10) == (7, 9) and byte_range("bytes=-30", 10) == (0, 9)
    for bad in ("bytes=10-", "bytes=5-2", "bytes=-0"):
        with pytest.raises(CodeViewError):
            byte_range(bad, 10)
    with pytest.raises(CodeViewError):
        byte_range("bytes=0-", 0)
