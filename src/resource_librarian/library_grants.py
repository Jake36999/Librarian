"""Strict Gold/Silver read-only cross-library grants and Core ``check_quote``."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import notes
from .coordination import atomic_write_text
from .credentials import refuse_credentials
from .vault import Vault, now_iso

GRANT_SCOPE_GOLD_SILVER_RO = "gold_silver_readonly"
ALLOWED_GRANT_TOOLS = frozenset(
    {"check_quote", "search", "list_files", "read_source_section", "verify_source_pages"}
)
ALLOWED_GRANT_ACTIONS = frozenset({"check_quote", "search", "read_source"})
BLOCKED_PREFIXES = (
    "offerings/",
    "reports/",
    "applications/",
    "projects/",
    "about/",
    "staging/",
    "09-applications/",
    ".librarian/",
    ".git/",
    ".obsidian/",
)
ALLOWED_TIERS = frozenset({"gold", "silver"})
DENIED_TIERS = frozenset({"bronze", "unverified", "third_party_unaccepted"})
DENIED_STATUSES = frozenset({"draft", "staged", "rejected", "pending", "stub"})
CONVERSION_PREFIX = ".librarian/conversions/"


def _norm_rel(rel_path: str) -> str:
    return str(rel_path or "").replace("\\", "/").lstrip("/")


def _is_blocked_prefix(norm: str) -> bool:
    low = norm.casefold()
    if low.startswith(CONVERSION_PREFIX):
        return False
    if any(low.startswith(prefix) for prefix in BLOCKED_PREFIXES):
        return True
    parts = [part for part in low.split("/") if part]
    return any(part.startswith(".") for part in parts)


def _normalize_text(text: str) -> str:
    cleaned = text.replace("\u00ad", "").replace("\r\n", "\n").replace("\r", "\n")
    return " ".join(cleaned.split())


def _safe_excerpt(text: str, start: int, end: int, max_context_chars: int) -> str:
    half = max(0, int(max_context_chars)) // 2
    lo = max(0, start - half)
    hi = min(len(text), end + half)
    excerpt = text[lo:hi]
    if lo > 0:
        excerpt = "…" + excerpt
    if hi < len(text):
        excerpt = excerpt + "…"
    return excerpt


class LibraryGrantStore:
    """Durable store for cross-library Gold/Silver read-only grants."""

    def __init__(self, vault: Vault) -> None:
        self.vault = vault
        self.path = vault.librarian / "library-grants.json"

    def _load(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        rows = data.get("grants") if isinstance(data, dict) else data
        return list(rows) if isinstance(rows, list) else []

    def _save(self, grants: list[dict[str, Any]]) -> None:
        payload = {"schema_version": 1, "grants": grants}
        atomic_write_text(self.path, json.dumps(payload, indent=2, sort_keys=True))

    def list(self) -> list[dict[str, Any]]:
        return self._load()

    def get(self, grant_id: str) -> dict[str, Any] | None:
        wanted = str(grant_id or "").strip()
        for row in self._load():
            if row.get("id") == wanted:
                return row
        return None

    def create(
        self,
        grantee: str,
        *,
        scope: str = GRANT_SCOPE_GOLD_SILVER_RO,
        label: str = "",
    ) -> dict[str, Any]:
        clean_grantee = str(grantee or "").strip()
        if not clean_grantee:
            raise ValueError("grantee is required")
        if scope != GRANT_SCOPE_GOLD_SILVER_RO:
            raise ValueError(f"unsupported grant scope: {scope!r}")
        grant_token = "lgt_" + secrets.token_urlsafe(24)
        token_sha256 = hashlib.sha256(grant_token.encode("utf-8")).hexdigest()
        grants = self._load()
        record = {
            "id": "grant_" + secrets.token_hex(8),
            "grantee": clean_grantee,
            "scope": scope,
            "label": str(label or clean_grantee).strip(),
            "created_at": now_iso(),
            "revoked_at": "",
            "active": True,
            "token_sha256": token_sha256,
        }
        grants.append(record)
        self._save(grants)
        return {**record, "grant_token": grant_token}

    def authenticate_token(self, token: str) -> dict[str, Any] | None:
        clean = str(token or "").strip()
        if not clean:
            return None
        token_digest = hashlib.sha256(clean.encode("utf-8")).hexdigest()
        for row in self._load():
            stored = str(row.get("token_sha256") or "")
            if not stored:
                continue
            if secrets.compare_digest(stored, token_digest):
                if not row.get("active") or row.get("revoked_at"):
                    return None
                if row.get("scope") != GRANT_SCOPE_GOLD_SILVER_RO:
                    return None
                if _expired(row):
                    return None
                return dict(row)
        return None

    def revoke(self, grant_id: str) -> dict[str, Any]:
        wanted = str(grant_id or "").strip()
        grants = self._load()
        for row in grants:
            if row.get("id") == wanted:
                row["active"] = False
                row["revoked_at"] = row.get("revoked_at") or now_iso()
                self._save(grants)
                return row
        raise LookupError(f"unknown grant {grant_id!r}")

    def require_active(self, grant_id: str) -> dict[str, Any]:
        grant = self.get(grant_id)
        if not grant or not grant.get("active") or grant.get("revoked_at"):
            raise PermissionError("GRANT_INACTIVE: a valid active library grant is required")
        if _expired(grant):
            # N7 (2026-12-09): the token lookup honoured expires_at; a grant id did not.
            raise PermissionError("GRANT_EXPIRED: this library grant has expired")
        if grant.get("scope") != GRANT_SCOPE_GOLD_SILVER_RO:
            raise PermissionError("GRANT_SCOPE_INVALID: unsupported cross-library grant scope")
        return grant


def _expired(row: dict[str, Any]) -> bool:
    """True when the grant's ``expires_at`` has passed or cannot be read (fail closed)."""
    expires_at = str(row.get("expires_at") or "").strip()
    if not expires_at:
        return False
    try:
        exp = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    except ValueError:
        return True
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    return exp <= datetime.now(timezone.utc)


def check_tool_allowed(grant: dict[str, Any], tool_name: str) -> None:
    """Enforce read-only tool allow-list on cross-library grants."""
    if not grant or not grant.get("active") or grant.get("revoked_at"):
        raise PermissionError("GRANT_INACTIVE: grant is not active")
    if str(tool_name or "") not in ALLOWED_GRANT_TOOLS:
        raise PermissionError(
            f"GRANT_WRITE_FORBIDDEN: tool {tool_name!r} is not permitted under {GRANT_SCOPE_GOLD_SILVER_RO}"
        )


def _conversion_tier(vault: Vault, rel_norm: str) -> tuple[bool, str, str] | None:
    index_path = vault.librarian / "conversions" / "index.json"
    if not index_path.is_file():
        return (False, "unmapped_conversion", "generated")
    try:
        data = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return (False, "unreadable_conversion_index", "generated")
    items = (data.get("items") or {}) if isinstance(data, dict) else {}
    for entry in items.values():
        conv_rel = _norm_rel(str(entry.get("path") or ""))
        if conv_rel == rel_norm:
            if entry.get("errors"):
                return (False, "incomplete_conversion", "generated")
            orig = str(entry.get("source") or entry.get("original") or "").strip()
            if orig:
                try:
                    orig_path = Path(orig)
                    orig_rel = (
                        orig_path.resolve().relative_to(vault.root.resolve()).as_posix()
                        if orig_path.is_absolute()
                        else _norm_rel(orig)
                    )
                    allowed, tier, authorship = source_tier(vault, orig_rel)
                    if allowed:
                        return (True, tier, authorship)
                except (OSError, ValueError):
                    pass
            tier = str(entry.get("tier") or entry.get("grade") or "").strip().lower()
            if tier in ALLOWED_TIERS:
                return (True, tier, str(entry.get("authorship") or "generated"))
            return (False, tier or "unaccepted_conversion", "generated")
    return (False, "unmapped_conversion", "generated")


def _safe_vault_target(vault: Vault, rel_or_path: str) -> tuple[Path, str]:
    raw = str(rel_or_path or "").strip()
    if not raw:
        raise ValueError("source path is required")
    refuse_credentials(raw)
    root = vault.root.resolve()
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = root / raw
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root):
        raise PermissionError("GRANT_PATH_ESCAPE: source escapes the library root")
    refuse_credentials(resolved)
    rel = resolved.relative_to(root).as_posix()
    return resolved, rel


def source_tier(vault: Vault, rel_path: str) -> tuple[bool, str, str]:
    """Return ``(allowed, tier_or_reason, authorship)`` under strict Gold/Silver read-only rules."""
    target, norm = _safe_vault_target(vault, rel_path)
    low = norm.casefold()
    if low.startswith(CONVERSION_PREFIX):
        conv_check = _conversion_tier(vault, norm)
        assert conv_check is not None
        return conv_check
    if _is_blocked_prefix(norm):
        return (False, "blocked_prefix", "unknown")

    if not target.is_file():
        return (False, "missing", "unknown")

    # Frontmatter that cannot be read is a refusal, never an unmarked note: under Sources/ an
    # empty frontmatter reads as Silver, so a malformed Bronze/draft note was granted (2026-12-09).
    fm: dict[str, Any] = {}
    note_path = None
    if target.suffix.lower() in {".md", ".markdown"}:
        note_path = target
    elif low.startswith("sources/"):
        # Attachment referenced directly under Sources/ (e.g. PDF): look for sibling or Sources note.
        sibling_md = target.with_suffix(".md")
        if sibling_md.is_file():
            note_path = sibling_md
    if note_path is not None:
        try:
            loaded = notes.load(note_path)
        except Exception:
            return (False, "frontmatter_unreadable", "unknown")
        if getattr(loaded, "parse_error", ""):
            return (False, "frontmatter_unreadable", "unknown")
        fm = dict(loaded.frontmatter or {})

    status = str(fm.get("status") or "").strip().lower()
    raw_tier = str(
        fm.get("tier") or fm.get("grade") or fm.get("quality") or fm.get("evidence_tier") or ""
    ).strip().lower()
    authorship = str(fm.get("authorship") or ("third_party" if low.startswith("sources/") else "owner_created"))

    if status in DENIED_STATUSES:
        return (False, f"status:{status}", authorship)
    if raw_tier in DENIED_TIERS:
        return (False, raw_tier, authorship)
    if raw_tier in ALLOWED_TIERS:
        return (True, raw_tier, authorship)

    # Accepted notes under Sources/ without an explicit Bronze/draft/stub marker qualify as Silver.
    if low.startswith("sources/"):
        note_type = str(fm.get("type") or "").strip().lower()
        if fm and note_type not in ("", "source"):
            return (False, f"type:{note_type}", authorship)
        return (True, "silver", authorship)

    return (False, raw_tier or "outside_sources_or_tier", authorship)


def _locate_in_markdown(
    text: str,
    quote: str,
    *,
    normalize_whitespace: bool,
    max_context_chars: int,
) -> tuple[bool, bool, str, dict[str, Any], str]:
    idx = text.find(quote)
    if idx >= 0:
        line_start = text.count("\n", 0, idx) + 1
        line_end = line_start + text[idx : idx + len(quote)].count("\n")
        heading = ""
        for line in reversed(text[:idx].splitlines()):
            if line.lstrip().startswith("#"):
                heading = line.strip()
                break
        return (
            True,
            True,
            "exact",
            {"line_start": line_start, "line_end": line_end, **({"section": heading} if heading else {})},
            _safe_excerpt(text, idx, idx + len(quote), max_context_chars),
        )
    if not normalize_whitespace:
        return (False, False, "none", {}, "")

    norm_quote = _normalize_text(quote)
    if not norm_quote:
        return (False, False, "none", {}, "")
    # Single-pass O(N) normalization tracking each normalized char back to its 1-based source line.
    cleaned = text.replace("\u00ad", "").replace("\r\n", "\n").replace("\r", "\n")
    norm_chars: list[str] = []
    norm_lines: list[int] = []
    line_no = 1
    in_ws = False
    started = False
    for ch in cleaned:
        if ch.isspace():
            if ch == "\n":
                line_no += 1
            if started:
                in_ws = True
        else:
            if in_ws:
                norm_chars.append(" ")
                norm_lines.append(line_no)
                in_ws = False
            norm_chars.append(ch)
            norm_lines.append(line_no)
            started = True
    joined_all = "".join(norm_chars)
    pos = joined_all.find(norm_quote)
    if pos < 0:
        return (False, False, "none", {}, "")
    end_pos = pos + len(norm_quote) - 1
    line_start = norm_lines[pos]
    line_end = norm_lines[end_pos]
    lines = cleaned.split("\n")
    heading = ""
    for line in reversed(lines[:line_start]):
        if line.lstrip().startswith("#"):
            heading = line.strip()
            break
    return (
        True,
        False,
        "normalized",
        {"line_start": line_start, "line_end": line_end, **({"section": heading} if heading else {})},
        _safe_excerpt(joined_all, pos, pos + len(norm_quote), max_context_chars),
    )


def _locate_in_pdf(
    target: Path,
    quote: str,
    *,
    normalize_whitespace: bool,
    max_context_chars: int,
) -> tuple[bool, bool, str, dict[str, Any], str]:
    from pypdf import PdfReader

    norm_quote = _normalize_text(quote)
    with target.open("rb") as handle:
        reader = PdfReader(handle)
        for page_num, page in enumerate(reader.pages, start=1):
            page_text = page.extract_text() or ""
            idx = page_text.find(quote)
            if idx >= 0:
                return (
                    True,
                    True,
                    "exact",
                    {"page": page_num},
                    _safe_excerpt(page_text, idx, idx + len(quote), max_context_chars),
                )
            if normalize_whitespace and norm_quote:
                norm_page = _normalize_text(page_text)
                nidx = norm_page.find(norm_quote)
                if nidx >= 0:
                    return (
                        True,
                        False,
                        "normalized",
                        {"page": page_num},
                        _safe_excerpt(norm_page, nidx, nidx + len(norm_quote), max_context_chars),
                    )
    return (False, False, "none", {}, "")


def _resolve_source_file(vault: Vault, source: str) -> tuple[Path, str]:
    raw = str(source or "").strip()
    if not raw:
        raise ValueError("source is required")
    try:
        refuse_credentials(raw)
    except ValueError as exc:
        raise PermissionError(str(exc)) from exc
    root = vault.root.resolve()
    direct = Path(raw)
    if not direct.is_absolute():
        direct = root / raw
    resolved = direct.resolve()
    if not resolved.is_relative_to(root):
        raise PermissionError("GRANT_PATH_ESCAPE: source escapes the library root")
    try:
        refuse_credentials(resolved)
    except ValueError as exc:
        raise PermissionError(str(exc)) from exc
    if resolved.is_file():
        return resolved, resolved.relative_to(root).as_posix()
    # Check Sources/<name>.md or note lookup if stem/name was given.
    candidates = [
        root / "Sources" / (raw if raw.lower().endswith(".md") else f"{raw}.md"),
        root / (raw if raw.lower().endswith(".md") else f"{raw}.md"),
    ]
    for cand in candidates:
        cand_resolved = cand.resolve()
        if not cand_resolved.is_relative_to(root):
            raise PermissionError("GRANT_PATH_ESCAPE: source escapes the library root")
        if cand_resolved.is_file():
            return cand_resolved, cand_resolved.relative_to(root).as_posix()
    raise FileNotFoundError(f"source not found: {source!r}")


def check_quote_in_vault(
    vault: Vault,
    source: str,
    quote: str,
    *,
    normalize_whitespace: bool = True,
    max_context_chars: int = 180,
    grant_id: str = "",
) -> dict[str, Any]:
    """Verify verbatim/normalized quote presence locally inside ``vault`` without READ_ROUTE_REQUIRED."""
    clean_quote = str(quote or "")
    if not clean_quote.strip():
        raise ValueError("quote must be non-empty")
    if len(clean_quote) > 4000:
        raise ValueError("quote exceeds maximum length of 4000 characters")
    max_context_chars = max(40, min(int(max_context_chars), 400))

    grant_scope = ""
    if grant_id:
        grant = LibraryGrantStore(vault).require_active(grant_id)
        check_tool_allowed(grant, "check_quote")
        grant_scope = str(grant.get("scope") or GRANT_SCOPE_GOLD_SILVER_RO)

    target, rel = _resolve_source_file(vault, source)
    refuse_credentials(target)

    allowed, tier_or_reason, authorship = source_tier(vault, rel)
    if grant_id and not allowed:
        raise PermissionError(
            f"GRANT_SOURCE_REFUSED: {rel!r} is not accessible under {GRANT_SCOPE_GOLD_SILVER_RO} ({tier_or_reason})"
        )

    raw_bytes = target.read_bytes()
    source_sha256 = hashlib.sha256(raw_bytes).hexdigest()

    if target.suffix.lower() == ".pdf":
        found, exact, match_mode, locator, excerpt = _locate_in_pdf(
            target,
            clean_quote,
            normalize_whitespace=normalize_whitespace,
            max_context_chars=max_context_chars,
        )
    else:
        text = raw_bytes.decode("utf-8", errors="replace")
        found, exact, match_mode, locator, excerpt = _locate_in_markdown(
            text,
            clean_quote,
            normalize_whitespace=normalize_whitespace,
            max_context_chars=max_context_chars,
        )

    return {
        "found": found,
        "exact": exact,
        "match_mode": match_mode,
        "locator": locator,
        "excerpt": excerpt,
        "source_path": rel,
        "source_sha256": source_sha256,
        "authorship": authorship,
        "tier": tier_or_reason if allowed else "",
        "grant_scope": grant_scope,
    }


def granted_read(
    vault: Vault,
    grant_id: str,
    *,
    action: str,
    path: str = "",
    query: str = "",
    quote: str = "",
    normalize_whitespace: bool = True,
    search_fn: Callable[[str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Execute a strict Gold/Silver read-only cross-library action under ``grant_id``."""
    grant = LibraryGrantStore(vault).require_active(grant_id)
    act = str(action or "").strip()
    if act not in ALLOWED_GRANT_ACTIONS:
        raise PermissionError(
            f"GRANT_WRITE_FORBIDDEN: action {act!r} is not allowed under {GRANT_SCOPE_GOLD_SILVER_RO}"
        )

    if act == "check_quote":
        check_tool_allowed(grant, "check_quote")
        return check_quote_in_vault(
            vault,
            path,
            quote,
            normalize_whitespace=normalize_whitespace,
            grant_id=grant_id,
        )

    if act == "read_source":
        check_tool_allowed(grant, "read_source_section")
        target, rel = _resolve_source_file(vault, path)
        allowed, tier_or_reason, authorship = source_tier(vault, rel)
        if not allowed:
            raise PermissionError(
                f"GRANT_SOURCE_REFUSED: {rel!r} is not accessible under {GRANT_SCOPE_GOLD_SILVER_RO} ({tier_or_reason})"
            )
        if target.suffix.lower() == ".pdf":
            raise PermissionError(
                "GRANT_RAW_PDF_REFUSED: use check_quote to verify passages in PDF originals"
            )
        raw = target.read_bytes()
        text = raw.decode("utf-8", errors="replace")
        truncated = len(text) > 20_000
        return {
            "path": rel,
            "tier": tier_or_reason,
            "authorship": authorship,
            "sha256": hashlib.sha256(raw).hexdigest(),
            "text": text[:20_000],
            "truncated": truncated,
            "grant_scope": grant["scope"],
        }

    # act == "search"
    check_tool_allowed(grant, "search")
    if search_fn is not None:
        raw_search = search_fn(str(query or ""))
    else:
        from .index import IndexService
        from .search import Engine, search as run_search

        svc = IndexService(vault)
        try:
            def _run(idx: Any) -> dict[str, Any]:
                idx.refresh()
                return run_search(Engine(idx, vault.config()["heuristics"]), str(query or "")).to_dict()

            raw_search = svc.run(_run)
        finally:
            svc.close()
    if hasattr(raw_search, "to_dict"):
        raw_search = raw_search.to_dict()

    kept: list[dict[str, Any]] = []
    filtered_out = 0
    for row in raw_search.get("results") or []:
        fields = row.get("fields") or {}
        rel = _norm_rel(str(fields.get("path") or row.get("path") or ""))
        if not rel:
            filtered_out += 1
            continue
        allowed, tier, authorship = source_tier(vault, rel)
        if not allowed:
            filtered_out += 1
            continue
        kept.append({**row, "grant_tier": tier, "authorship": authorship})

    return {
        "query": str(query or ""),
        "results": kept,
        "filtered_out": filtered_out,
        "grant_scope": grant["scope"],
    }
