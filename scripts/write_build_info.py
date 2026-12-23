"""Stamp deterministic build identity metadata for packaged wheels (FND-01)."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

_HEX_PREFIX = re.compile(r"^[0-9a-f]{12,40}$")


def _git_hex(root: Path, *args: str) -> str:
    try:
        out = subprocess.check_output(
            ["git", "-C", str(root), *args],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        ).strip().lower()
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    if _HEX_PREFIX.match(out):
        return out[:12]
    return "unknown"


def _git_dirty(root: Path) -> bool | None:
    """Whether tracked files differ from HEAD at stamp time (None: git unavailable)."""
    try:
        out = subprocess.check_output(
            ["git", "-C", str(root), "status", "--porcelain", "--untracked-files=no"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return bool(out.strip())


def _built_at_epoch(root: Path) -> int:
    raw_epoch = os.environ.get("SOURCE_DATE_EPOCH", "").strip()
    if raw_epoch.isdigit():
        return int(raw_epoch)
    try:
        out = subprocess.check_output(
            ["git", "-C", str(root), "log", "-1", "--format=%ct"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        ).strip()
        if out.isdigit():
            return int(out)
    except (OSError, subprocess.SubprocessError):
        pass
    return 0


def _sha256_file(path: Path) -> str:
    if not path.is_file():
        return ""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build_info(root: Path) -> dict[str, object]:
    root = root.resolve()
    version = (root / "VERSION").read_text(encoding="utf-8").strip()
    commit = _git_hex(root, "rev-parse", "--verify", "HEAD")
    tree = _git_hex(root, "rev-parse", "--verify", "HEAD^{tree}")
    ui_dir = root / "src" / "resource_librarian" / "ui"
    return {
        "built_at_epoch": _built_at_epoch(root),
        "commit": commit,
        "dirty": _git_dirty(root),
        "tree": tree,
        "ui_build_id": f"{version}-{commit}",
        "ui_css_sha256": _sha256_file(ui_dir / "app.css"),
        "ui_js_sha256": _sha256_file(ui_dir / "app.js"),
        "version": version,
    }


def write_build_info(root: Path) -> Path:
    root = root.resolve()
    target = root / "src" / "resource_librarian" / "standard" / "build_info.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = build_info(root)
    target.write_bytes((json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write packaged build identity metadata.")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args(argv)
    out = write_build_info(args.root)
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
