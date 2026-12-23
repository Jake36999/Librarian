"""Controller primitives, packaged independently of the development scripts."""
import hashlib
import json
import re
from pathlib import Path
from ..coordination import atomic_write_text

MAX_OUTPUT_TOKENS = 16384
SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"(?i)\b(?:api[_-]?key|access[_-]?token|secret[_-]?key|password)\b\s*[:=]\s*['\"][^'\"\r\n]{12,}['\"]"),
)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def atomic_json(path: Path, value) -> None:
    atomic_write_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def atomic_text(path: Path, value: str) -> None:
    atomic_write_text(path, value)
