"""One media file from an allowed project folder, for the pane and for plugins.

Any image, video or audio file inside a project folder the person attached can be shown or
played in the pane, seeking with a single byte range.

- The project folder is resolved, and the path checked, by code_view's own guards: no
  credential or secret paths, no version-control or library state, no symlinks, nothing
  outside the folder.
- Only the types in MEDIA_TYPES are served. No SVG and no PDF: both can carry script.
- The route serves it inline and never runs it: the type is from the allow-list, `nosniff`
  stops a browser guessing another, and a sandbox CSP limits it to display.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from . import projects
from .code_view import CodeViewError, _guard, _parts, _root

MAX_MEDIA_BYTES = 4_000_000_000
# What the pane may play or show inline. No SVG and no PDF: both can carry script.
MEDIA_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
               ".gif": "image/gif", ".mp4": "video/mp4", ".webm": "video/webm", ".mp3": "audio/mpeg",
               ".wav": "audio/wav", ".ogg": "audio/ogg"}
_RANGE = re.compile(r"bytes=(\d*)-(\d*)")


def media_file(vault: Any, root_id: str, rel: str) -> tuple[Path, str, int]:
    """(file, content type, size) for one allowed media file inside an attached project folder."""
    _entry, root = _root(vault, root_id)
    parts = _parts(rel)
    if not parts:
        raise CodeViewError(404, "name a file")
    target = root.joinpath(*parts)
    _guard(root, parts, target)
    kind = MEDIA_TYPES.get(target.suffix.lower())
    if kind is None:
        raise CodeViewError(415, "only png, jpg, webp, gif, mp4, webm, mp3, wav and ogg files are shown here")
    if target.is_symlink():
        raise CodeViewError(403, "that path leaves the project folder")
    if not target.is_file():
        raise CodeViewError(404, f"no file {rel!r} in this project")
    size = target.stat().st_size
    if size > MAX_MEDIA_BYTES:
        raise CodeViewError(413, "that file is too large to play here")
    projects.log(root, {"event": "read", "path": "/".join(parts), "source": "pane-media"}, vault=vault)
    return target, kind, size


def byte_range(header: str, size: int) -> tuple[int, int] | None:
    """(first, last) byte for a single `Range: bytes=a-b` header; None to send the whole file.
    A header that is not a single simple range is ignored (the whole file is sent), as HTTP allows."""
    match = _RANGE.fullmatch((header or "").strip())
    if not match or (not match.group(1) and not match.group(2)):
        return None
    if not match.group(1):                            # the last N bytes
        count = int(match.group(2))
        first, last = max(size - count, 0), size - 1
    else:
        first = int(match.group(1))
        last = min(int(match.group(2)), size - 1) if match.group(2) else size - 1
    if size == 0 or first >= size or first > last:
        raise CodeViewError(416, "that byte range is outside the file")
    return first, last
