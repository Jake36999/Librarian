"""Tests for deterministic build identity stamping and installed code stamps (FND-01)."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import re
from pathlib import Path

import pytest

from resource_librarian import __version__
import resource_librarian.app as app_module
from resource_librarian.app import App
from resource_librarian.keys import KeyStore


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("write_build_info", ROOT / "scripts" / "write_build_info.py")
assert SPEC is not None and SPEC.loader is not None
build_info_mod = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(build_info_mod)
needs_git = pytest.mark.skipif(not (ROOT / ".git").exists(), reason="needs a Git checkout")


def test_write_build_info_is_deterministic_with_source_date_epoch(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    (repo / "src" / "resource_librarian" / "ui").mkdir(parents=True)
    (repo / "src" / "resource_librarian" / "standard").mkdir(parents=True)
    (repo / "VERSION").write_text("3.0.0\n", encoding="utf-8")
    js_bytes = b"console.log('librarian');\n"
    css_bytes = b"body { color: #111; }\n"
    (repo / "src" / "resource_librarian" / "ui" / "app.js").write_bytes(js_bytes)
    (repo / "src" / "resource_librarian" / "ui" / "app.css").write_bytes(css_bytes)
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1733500000")

    first = build_info_mod.write_build_info(repo).read_bytes()
    second = build_info_mod.write_build_info(repo).read_bytes()
    assert first == second

    payload = json.loads(first.decode("utf-8"))
    assert payload["version"] == "3.0.0"
    assert payload["built_at_epoch"] == 1733500000
    assert payload["ui_js_sha256"] == hashlib.sha256(js_bytes).hexdigest()
    assert payload["ui_css_sha256"] == hashlib.sha256(css_bytes).hexdigest()
    assert payload["ui_build_id"] == f"3.0.0-{payload['commit']}"


@needs_git
def test_write_build_info_matches_live_git_commit_and_tree(monkeypatch) -> None:
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1733500000")
    payload = build_info_mod.build_info(ROOT)
    assert payload["version"] == __version__
    assert re.fullmatch(r"[0-9a-f]{12}", str(payload["commit"]))
    assert re.fullmatch(r"[0-9a-f]{12}", str(payload["tree"]))
    assert payload["ui_build_id"] == f"{__version__}-{payload['commit']}"
    assert re.fullmatch(r"[0-9a-f]{64}", str(payload["ui_js_sha256"]))
    assert re.fullmatch(r"[0-9a-f]{64}", str(payload["ui_css_sha256"]))


def test_installed_app_code_stamp_and_meta_use_embedded_build_info(vault, tmp_path: Path, monkeypatch) -> None:
    app = App(vault, token="build-id-tok", keys=KeyStore(use_keyring=False), host_managed=False)
    fake_site = tmp_path / "venv" / "Lib" / "site-packages" / "resource_librarian" / "app.py"
    fake_site.parent.mkdir(parents=True)
    fake_site.write_text("# installed placeholder\n", encoding="utf-8")

    stamped = {
        "version": __version__,
        "commit": "abcdef012345",
        "tree": "1234567890ab",
        "built_at_epoch": 1733500000,
        "ui_js_sha256": "a" * 64,
        "ui_css_sha256": "b" * 64,
        "ui_build_id": f"{__version__}-abcdef012345",
    }
    monkeypatch.setattr(app_module, "__file__", str(fake_site))
    monkeypatch.setattr(app_module, "_load_build_info", lambda: dict(stamped))

    stamp = app._code_stamp()
    assert stamp["source_tree"] == "installed"
    assert stamp["commit"] == "abcdef012345"
    assert stamp["commit"] != "no-git"
    assert stamp["tree"] == "1234567890ab"
    assert stamp["built_at_epoch"] == 1733500000
    assert stamp["ui_js_sha256"] == "a" * 64
    assert stamp["ui_build_id"] == f"{__version__}-abcdef012345"

    meta = app.meta()
    assert meta["ui_build_id"] == f"{__version__}-abcdef012345"
    assert meta["commit"] == "abcdef012345"
    assert meta["source_tree"] == "installed"
    assert meta["build_info"] == stamp


def test_every_tool_module_imports() -> None:
    """REX-12: tool modules import one by one; none may fail in a release."""
    from resource_librarian import tools
    assert tools.IMPORT_ERRORS == {}


def test_installed_stamp_carries_the_build_time_dirty_flag(tmp_path: Path) -> None:
    from resource_librarian.build_identity import code_stamp
    fake = tmp_path / "venv" / "Lib" / "site-packages" / "resource_librarian" / "app.py"
    stamp = code_stamp(fake, {"commit": "abcdef012345", "tree": "1234567890ab", "dirty": False})
    assert stamp["source_tree"] == "installed" and stamp["dirty"] is False
    older = code_stamp(fake, {"commit": "abcdef012345"})
    assert older["dirty"] is None                   # a wheel stamped before the flag existed


@needs_git
def test_write_build_info_records_the_dirty_flag(monkeypatch) -> None:
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1733500000")
    payload = build_info_mod.build_info(ROOT)
    assert payload["dirty"] in (True, False)


def test_cli_version_and_identity(capsys) -> None:
    from resource_librarian import cli
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["--version"])
    assert exit_info.value.code == 0
    line = capsys.readouterr().out.strip()
    assert line.startswith(f"resource-librarian {__version__}, commit ")
    assert cli.main(["identity"]) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["version"] == __version__ and record["tool_import_errors"] == {}
    assert "protocol_version" in record and "dirty" in record
    assert "Librarian V2" not in cli.build_parser().description
