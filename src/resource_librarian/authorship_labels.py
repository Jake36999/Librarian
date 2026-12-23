"""A person's claim on a file's authorship label.

Authorship is a provenance label, never a gate: a file with no folder decision, root or note is
`third_party`, the standard default, and published like any other. A person can change the label
(claim a file as their own, or hand it back); that is recorded here, in the file's own history, and
nothing else is edited: originals are never touched, and conversion evidence is content-addressed,
so a new label makes a new origin record beside the old one.

The store maps a file's resolved path to its current label and a history of changes. Only a
person writes it (the `source_label` tool refuses an agent). Reads are open: `_native_authorship`
consults it first for a file no folder decision governs.
"""
from __future__ import annotations

import contextlib
import json
import os
import threading
from pathlib import Path
from typing import Any

from .coordination import atomic_write_text
from .vault import now_iso

LABELS = ("owner_created", "third_party")


def _key(path: str | Path) -> str:
    from .coordination import resolved
    return os.path.normcase(str(resolved(path)))


def _file(vault: Any) -> Path:
    return vault.librarian / "authorship-labels.json"


def _load(vault: Any) -> dict[str, Any]:
    path = _file(vault)
    if not path.is_file():
        return {"version": 1, "files": {}}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("files"), dict):
        raise ValueError("unsupported authorship label file; retain it and inspect")
    return data


_LABEL_SNAPSHOT = threading.local()


@contextlib.contextmanager
def label_snapshot(vault: Any):
    """Hold one vault's labels for a result walk, like its folder decisions."""
    previous = getattr(_LABEL_SNAPSHOT, "held", None)
    try:
        try:
            files = _load(vault)["files"]
        except (ValueError, OSError):
            files = {}
        _LABEL_SNAPSHOT.held = (str(vault.root), files)
        yield
    finally:
        _LABEL_SNAPSHOT.held = previous


def label_for(vault: Any, path: str | Path) -> str | None:
    """The person's label for this file, or None when nobody changed it."""
    try:
        held = getattr(_LABEL_SNAPSHOT, "held", None)
        files = held[1] if held and held[0] == str(vault.root) else _load(vault)["files"]
        row = files.get(_key(path)) if files else None
    except (ValueError, OSError):
        return None
    return row.get("label") if isinstance(row, dict) and row.get("label") in LABELS else None


def history_for(vault: Any, path: str | Path) -> list[dict[str, Any]]:
    try:
        row = _load(vault)["files"].get(_key(path)) or {}
    except (ValueError, OSError):
        return []
    return list(row.get("history") or []) if isinstance(row, dict) else []


def record(vault: Any, path: str | Path, previous: str, label: str, *, by: str = "person",
           reason: str = "", published_before: dict[str, Any] | None = None) -> dict[str, Any]:
    """Set the label and append the change to the file's history. Returns the history entry."""
    if label not in LABELS:
        raise ValueError(f"the label is one of {LABELS}")
    data = _load(vault)
    row = data["files"].setdefault(_key(path), {"path": Path(path).resolve().as_posix(), "history": []})
    if not isinstance(row, dict) or not isinstance(row.get("history"), list):
        raise ValueError("unsupported authorship label entry; retain it and inspect")
    entry = {"at": now_iso(), "by": by, "from": previous, "to": label, "reason": reason[:300]}
    if published_before:
        entry["previously_published"] = published_before
    row["label"] = label
    row["history"].append(entry)
    atomic_write_text(_file(vault), json.dumps(data, indent=1, ensure_ascii=False))
    return entry
