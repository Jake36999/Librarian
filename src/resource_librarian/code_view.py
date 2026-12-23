"""Reading a project's files for the pane's code viewer (read-only, person-only).

The same boundary `read_project` gives a Lead, for the person's own pane: a folder only where a
person allowed it (Settings -> Projects), never version-control or sidecar state, never credentials,
nothing outside the root (a symlink out is refused), text only, bounded in size. Every read is
logged in the project's sidecar. Nothing here writes.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from . import projects
from .credentials import credential_path
from .rules import Refusal
from .structure import SKIP_DIRS

MAX_FILE_BYTES = 2_000_000
MAX_LIST_ENTRIES = 5_000
STRUCTURAL = frozenset({".git", ".hg", ".svn", ".librarian", "librarian-app"})

SUFFIX_LANGUAGE = {
    ".py": "python", ".pyi": "python", ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".jsx": "javascript", ".ts": "typescript", ".tsx": "typescript", ".json": "json", ".jsonc": "json",
    ".yaml": "yaml", ".yml": "yaml", ".toml": "toml", ".ini": "ini", ".cfg": "ini",
    ".md": "markdown", ".markdown": "markdown", ".rst": "text", ".txt": "text",
    ".sh": "shell", ".bash": "shell", ".zsh": "shell", ".ps1": "powershell", ".bat": "batch",
    ".css": "css", ".scss": "css", ".html": "html", ".htm": "html", ".xml": "xml", ".svg": "xml",
    ".sql": "sql", ".rs": "rust", ".go": "go", ".java": "java", ".kt": "kotlin", ".rb": "ruby",
    ".c": "c", ".h": "c", ".cc": "cpp", ".cpp": "cpp", ".hpp": "cpp", ".cs": "csharp",
    ".php": "php", ".swift": "swift", ".lua": "lua", ".r": "r", ".csv": "text", ".lock": "text",
}
NAME_LANGUAGE = {"makefile": "makefile", "dockerfile": "dockerfile", "license": "text",
                 ".gitignore": "text", ".env.example": "shell"}


def language_for(name: str) -> str:
    base = Path(name).name
    return NAME_LANGUAGE.get(base.lower()) or SUFFIX_LANGUAGE.get(Path(base).suffix.lower(), "text")


class CodeViewError(Exception):
    """An HTTP-shaped refusal: (status, message)."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


def _root(vault, root_id: str) -> tuple[dict[str, Any], Path]:
    data = projects.state(vault)
    if not data["enabled"]:
        raise CodeViewError(403, "project access is off for this library: turn it on in Settings -> Projects")
    entry = next((r for r in data["roots"] if r["id"] == root_id or r["path"] == root_id), None)
    if entry is None:
        raise CodeViewError(404, "no such project folder: add it in Settings -> Projects")
    root = Path(entry["path"])
    if not root.is_dir():
        raise CodeViewError(404, f"{root} has moved or gone: reselect it in Settings -> Projects")
    return entry, root.resolve()


def _parts(rel: str) -> list[str]:
    parts = [p for p in str(rel or "").replace("\\", "/").split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        raise CodeViewError(403, "that path leaves the project folder")
    return parts


def _guard(root: Path, parts: list[str], target: Path) -> None:
    if credential_path(target) or credential_path("/".join(parts)):
        raise CodeViewError(403, "credential and secret paths are never shown")
    if any(p in STRUCTURAL for p in parts):
        raise CodeViewError(403, "version-control and library state is not shown here")
    resolved = target.resolve()
    if resolved != root and root not in resolved.parents:
        raise CodeViewError(403, "that path leaves the project folder")


def list_dir(vault, root_id: str, rel: str = "") -> dict[str, Any]:
    entry, root = _root(vault, root_id)
    parts = _parts(rel)
    folder = root.joinpath(*parts)
    _guard(root, parts, folder)
    if not folder.is_dir():
        raise CodeViewError(404, f"no folder {rel!r} in this project")
    entries: list[dict[str, Any]] = []
    for child in sorted(folder.iterdir(), key=lambda c: (not c.is_dir(), c.name.lower())):
        name = child.name
        if name.startswith(".") or name in SKIP_DIRS or name in STRUCTURAL or credential_path(child):
            continue
        if child.is_symlink():
            continue
        relative = "/".join([*parts, name])
        if child.is_dir():
            entries.append({"name": name, "kind": "dir", "path": relative})
        elif child.is_file():
            entries.append({"name": name, "kind": "file", "path": relative,
                            "language": language_for(name), "size": child.stat().st_size})
        if len(entries) >= MAX_LIST_ENTRIES:
            break
    return {"root": entry["id"], "project": entry.get("project", ""), "dir": "/".join(parts),
            "entries": entries, "truncated": len(entries) >= MAX_LIST_ENTRIES}


def read_file(vault, root_id: str, rel: str) -> dict[str, Any]:
    entry, root = _root(vault, root_id)
    parts = _parts(rel)
    if not parts:
        raise CodeViewError(404, "name a file")
    target = root.joinpath(*parts)
    _guard(root, parts, target)
    if target.is_symlink():
        raise CodeViewError(403, "that path leaves the project folder")
    if not target.is_file():
        raise CodeViewError(404, f"no file {rel!r} in this project")
    size = target.stat().st_size
    if size > MAX_FILE_BYTES:
        raise CodeViewError(413, "that file is too large to show here")
    raw = target.read_bytes()
    if b"\x00" in raw[:8192]:
        raise CodeViewError(415, "that is a binary file: it is not shown as text")
    text = raw.decode("utf-8", errors="replace")
    notes = []
    if "\r\n" in text:
        notes.append("CRLF line endings shown as LF")
        text = text.replace("\r\n", "\n")
    if "�" in text:
        notes.append("some bytes were not valid UTF-8")
    clean = "/".join(parts)
    projects.log(root, {"event": "read", "path": clean, "source": "pane"}, vault=vault)
    return {"root": entry["id"], "project": entry.get("project", ""), "path": clean,
            "name": target.name, "language": language_for(target.name), "size": size,
            "lines": text.count("\n") + (0 if text.endswith("\n") or not text else 1),
            "text": text, "binary": False, "encoding_note": "; ".join(notes),
            "revision": projects.revision(root), "modified": round(target.stat().st_mtime)}
