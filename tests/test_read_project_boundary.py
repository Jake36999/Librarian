"""F-03 / F-04: read_project must not read version-control state and must not walk the world.

F-03: ``read_project(".git/config")`` returned the file verbatim; a remote URL there can carry a
credential. The owner's rule (tests/test_project_file_reads.py) is that ordinary dotfiles such as
.github and .gitignore stay readable, so only structural state is refused.
F-04: the no-path listing ran ``rglob("*")`` over .venv and node_modules before filtering, which
took minutes on a real checkout.
"""
from __future__ import annotations

import os
import time

from resource_librarian import projects
from resource_librarian.registry import REGISTRY

from test_app import served  # noqa: F401  (fixture)
from test_projects import codebase, session  # noqa: F401  (fixtures and helper)


def _ready(vault, codebase):
    c = session(vault, codebase)
    projects.set_enabled(vault, True)
    projects.add_root(vault, str(codebase), project="HostWatch")
    return c


def _failed(out) -> bool:
    return bool(out.get("refused") or out.get("error") or out.get("error_detail"))


def test_git_state_is_refused_but_ordinary_dotfiles_are_readable(vault, codebase):
    (codebase / ".git" / "config").write_text("[remote]\nurl = https://user:token@example.com/r.git\n")
    (codebase / ".gitignore").write_text("build/\n")
    (codebase / ".github").mkdir()
    (codebase / ".github" / "ci.yml").write_text("name: ci\n")
    c = _ready(vault, codebase)
    for secret in (".git/config", ".git/HEAD", ".git/refs/heads/main", "./.git/config", "hostwatch/../.git/config"):
        out = REGISTRY.call("read_project", {"path": secret}, c)
        assert _failed(out), (secret, out)
        assert "token" not in str(out), (secret, out)
    for ok in (".gitignore", ".github/ci.yml", "hostwatch/core.py"):
        out = REGISTRY.call("read_project", {"path": ok}, c)
        assert not _failed(out) and out["text"].strip(), (ok, out)


def test_the_sidecar_is_not_a_project_file(vault, codebase):
    c = _ready(vault, codebase)
    out = REGISTRY.call("read_project", {"path": "librarian-app/manifest.json"}, c)
    assert _failed(out), out


def test_the_listing_prunes_heavy_directories_before_descending(vault, codebase, monkeypatch):
    for heavy in ("node_modules/pkg/lib", ".venv/Lib/site-packages/x", "dist", "build", "__pycache__"):
        d = codebase / heavy
        d.mkdir(parents=True)
        for i in range(30):
            (d / f"f{i}.py").write_text("x = 1\n")
    c = _ready(vault, codebase)
    visited: list[str] = []
    real_walk = os.walk

    def recording_walk(top, *args, **kwargs):
        for current, dirs, names in real_walk(top, *args, **kwargs):
            visited.append(str(current).replace("\\", "/"))
            yield current, dirs, names

    monkeypatch.setattr(os, "walk", recording_walk)
    started = time.monotonic()
    out = REGISTRY.call("read_project", {}, c)
    assert time.monotonic() - started < 5
    assert "hostwatch/core.py" in out["files"]
    assert not [f for f in out["files"] if f.split("/")[0] in {"node_modules", ".venv", "dist", "build", "__pycache__"}]
    descended = [v for v in visited if any(f"/{h}" in v for h in ("node_modules", ".venv", "dist", "build", "__pycache__"))]
    assert not descended, descended


def test_a_project_without_git_gets_a_revision_without_walking_node_modules(tmp_path, monkeypatch):
    root = tmp_path / "plain"
    (root / "src").mkdir(parents=True)
    (root / "src" / "a.py").write_text("a = 1\n")
    (root / "node_modules" / "deep").mkdir(parents=True)
    (root / "node_modules" / "deep" / "b.js").write_text("b\n")
    visited: list[str] = []
    real_walk = os.walk

    def recording_walk(top, *args, **kwargs):
        for current, dirs, names in real_walk(top, *args, **kwargs):
            visited.append(str(current).replace("\\", "/"))
            yield current, dirs, names

    monkeypatch.setattr(os, "walk", recording_walk)
    rev = projects.revision(root)
    assert rev.startswith("listing-")
    assert not any("node_modules" in v for v in visited), visited
    (root / "src" / "c.py").write_text("c = 2\n")
    assert projects.revision(root) != rev              # the digest still follows the file set


def test_a_credential_path_on_the_file_routes_is_a_403_not_a_500(served):
    """K2: Vault.safe_relative raises ValueError(CREDENTIAL_REFUSED); the route must answer 403."""
    _app, client, _model = served
    for path in (".env", "Notes/.env", "secrets/id_rsa"):
        status, body = client.get(f"/api/file?path={path}")
        assert status == 403, (path, status, body)
        assert "credential" in str(body).lower(), (path, body)
    assert client.get("/api/files?dir=Notes/.env")[0] == 403


def test_a_long_file_is_paged_and_the_cut_is_recorded(vault, codebase):
    """Contract 4: read_project used to cut a file at 20,000 characters
    with only truncated=True; now each part says what it holds and where the next starts."""
    from resource_librarian.tools.sessions import MAX_PROJECT_FILE
    body = "".join(f"line {i:06d}\n" for i in range(4000))             # 48,000 characters
    (codebase / "big.txt").write_text(body, encoding="utf-8", newline="\n")
    c = _ready(vault, codebase)
    parts, offset = [], 0
    while offset is not None:
        out = REGISTRY.call("read_project", {"path": "big.txt", "offset": offset}, c)
        assert not _failed(out), out
        assert out["total_chars"] == len(body)
        parts.append(out["text"])
        if out["next_offset"] is not None:
            assert out["truncated"] and out["omission"]["kind"] == "paged"
            # The part holds at most MAX_PROJECT_FILE characters; the read allocation may clip it
            # further, and then next_offset follows the clip so nothing is skipped.
            assert out["omission"]["shown"] == [offset, out["next_offset"]]
            assert out["next_offset"] - offset == len(out["text"]) <= MAX_PROJECT_FILE
        offset = out["next_offset"]
    assert "".join(parts) == body and len(parts) >= 3
    short = REGISTRY.call("read_project", {"path": "hostwatch/core.py"}, c)
    assert short["next_offset"] is None and "omission" not in short
    past = REGISTRY.call("read_project", {"path": "big.txt", "offset": len(body) + 5}, c)
    assert _failed(past)
