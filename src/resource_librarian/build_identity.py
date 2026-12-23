"""Which code is running: one build-identity record for the app, the CLI and MCP (FND-01).

An installed wheel carries ``standard/build_info.json`` (stamped by
``scripts/write_build_info.py`` at build time). A source checkout asks git. Every surface
reports the same record, so a person or an agent can tell which commit, tree and UI assets
a Core serves, and whether a source checkout had uncommitted changes (architecture-map
contract 1).
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
from importlib import resources
from pathlib import Path
from typing import Any, Callable

from . import __version__


def load_build_info() -> dict[str, Any]:
    """Read wheel-embedded build identity from ``standard/build_info.json`` if present."""
    try:
        path = resources.files("resource_librarian").joinpath("standard", "build_info.json")
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, ModuleNotFoundError, OSError, ValueError):
        return {}


def _git(cwd: Path, *args: str) -> str | None:
    try:
        result = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True,
                                text=True, timeout=5)
    except Exception:                                               # noqa: BLE001
        return None
    return result.stdout if result.returncode == 0 else None


def code_stamp(module_path: Path, build_info: dict[str, Any],
               asset: Callable[[str], bytes | None] | None = None) -> dict[str, Any]:
    """The identity record for code loaded from ``module_path`` (any module of the package)."""
    module_path = Path(module_path).resolve()
    source_tree = "src" if "src" in module_path.parts else "installed"
    stamped_commit = str(build_info.get("commit") or "").strip()
    commit_hash = ""
    dirty: bool | None = None
    if source_tree == "installed" and stamped_commit and stamped_commit != "unknown":
        commit_hash = stamped_commit
        if isinstance(build_info.get("dirty"), bool):
            dirty = build_info["dirty"]
    else:
        head = _git(module_path.parent, "rev-parse", "--short", "HEAD")
        if head and head.strip():
            commit_hash = head.strip()
            status = _git(module_path.parent, "status", "--porcelain", "--untracked-files=no")
            dirty = None if status is None else bool(status.strip())
        else:
            head_path = module_path.parents[2] / ".git" / "HEAD"
            try:
                if head_path.is_file():
                    head_content = head_path.read_text(encoding="utf-8").strip()
                    if head_content.startswith("ref: "):
                        ref_path = head_path.parent / head_content[5:]
                        commit_hash = (ref_path.read_text(encoding="utf-8").strip()[:7]
                                       if ref_path.is_file() else "unknown-ref")
                    else:
                        commit_hash = head_content[:7]
                elif stamped_commit and stamped_commit != "unknown":
                    commit_hash = stamped_commit
                else:
                    commit_hash = "no-git"
            except OSError:
                commit_hash = stamped_commit if stamped_commit not in ("", "unknown") else "no-git"

    ui_js_sha256 = str(build_info.get("ui_js_sha256") or "")
    if not ui_js_sha256 and asset is not None:
        raw_js = asset("app.js")
        if raw_js is not None:
            ui_js_sha256 = hashlib.sha256(raw_js).hexdigest()
    ui_build_id = str(build_info.get("ui_build_id") or "")
    if not ui_build_id:
        if re.fullmatch(r"[0-9a-f]{7,40}", commit_hash):
            ui_build_id = f"{__version__}-{commit_hash}"
        else:
            ui_build_id = "development" if __version__.endswith(".dev0") else __version__

    stamp: dict[str, Any] = {
        "version": __version__,
        "commit": commit_hash,
        "module": str(module_path),
        "source_tree": source_tree,
        "ui_build_id": ui_build_id,
        # True: uncommitted tracked changes; None: not known (no git, or an older wheel).
        "dirty": dirty,
    }
    if ui_js_sha256:
        stamp["ui_js_sha256"] = ui_js_sha256
    if build_info.get("ui_css_sha256"):
        stamp["ui_css_sha256"] = str(build_info["ui_css_sha256"])
    if build_info.get("tree"):
        stamp["tree"] = str(build_info["tree"])
    if isinstance(build_info.get("built_at_epoch"), int):
        stamp["built_at_epoch"] = build_info["built_at_epoch"]
    return stamp


_CACHED: dict[str, Any] | None = None


def identity() -> dict[str, Any]:
    """The running package's identity record (cached per process), plus the protocol version."""
    global _CACHED
    if _CACHED is None:
        from . import PROTOCOL_VERSION
        stamp = code_stamp(Path(__file__), load_build_info())
        stamp["protocol_version"] = PROTOCOL_VERSION
        _CACHED = stamp
    return dict(_CACHED)


def describe(stamp: dict[str, Any] | None = None) -> str:
    """One line for ``--version``: version, commit, tree, and whether it was dirty."""
    stamp = stamp or identity()
    parts = [f"resource-librarian {stamp.get('version')}", f"commit {stamp.get('commit') or '?'}"]
    if stamp.get("tree"):
        parts.append(f"tree {stamp['tree']}")
    parts.append(stamp.get("source_tree") or "?")
    if stamp.get("dirty") is True:
        parts.append("uncommitted changes")
    return ", ".join(parts)
