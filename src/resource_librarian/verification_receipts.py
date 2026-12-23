"""Core-private offering verification receipts; frontmatter is never authority.

A receipt is issued only by draft_offering after quote/reviewer checks. Promotion
revalidates the complete staged bytes, source passages and reviewer route. Source
acceptance and authorship labels are intentionally absent from the verdict test.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
from pathlib import Path
from typing import Any

from .coordination import atomic_write_text
from .file_access import read_text, read_bytes
from .rules import Refusal
from .tickets import lock_for


def _digest(value: Any) -> str:
    raw = value if isinstance(value, bytes) else json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _path(ctx, path) -> tuple[Path, str]:
    target = Path(path).resolve()
    root = (ctx.vault.work("staging") / "offerings").resolve()
    if target.parent != root or target.suffix != ".md":
        raise Refusal("REVIEW_RECEIPT_SCOPE", "verification is bound to one staged offering file")
    return target, target.relative_to(ctx.vault.root.resolve()).as_posix()


def _route(ctx) -> dict:
    from .oracle import independence
    from .role_routes import RoleRouteStore
    check = independence(ctx.vault, "lead", "oracle")
    if check["status"] != "independent":
        raise Refusal("REVIEW_RECEIPT_STALE", "the current Oracle assignment is not independent")
    route = RoleRouteStore(ctx.vault).resolve("oracle")
    if route is None:
        raise Refusal("REVIEW_RECEIPT_STALE", "the Oracle route is not assigned")
    return {k: v for k, v in route.public().items() if k != "updated_at"}


def _source_snapshot(ctx, claim: dict) -> dict:
    from . import graph_evidence
    from .tools.sessions import _quote_source
    from .tools.library import IndexGateway
    if graph_evidence.is_code_handle(claim["source"]):
        found = graph_evidence.resolve_code_entity(ctx, claim["source"], claim["quote"])
        return {"text_digest": _digest(found["text"]), "entity": {k: found[k] for k in
            ("graph", "entity_id", "repo_id", "revision", "rel_path", "start_line", "end_line")}}
    location, passage = IndexGateway(ctx).run(lambda engine: _quote_source(ctx, engine, claim["source"], claim["quote"]))
    if not location or not passage:
        raise Refusal("REVIEW_RECEIPT_STALE", "the reviewed source passage is unavailable or its quote changed")
    if location.startswith("note:"):
        from .notes import parse
        _frontmatter, passage, _error = parse(passage)
    from .clerk import locate
    if locate(claim["quote"], passage) < 0:
        raise Refusal("REVIEW_RECEIPT_STALE", "the quote is not in the source passage")
    # Locator is retained in the receipt for audit; a legitimate acceptance may
    # move the same bytes. Trust follows the source passage, not its staging slot.
    return {"text_digest": _digest(passage)}


_COMPARATORS = (
    ("beyond", r"beyond|above|over|more than|greater than|exceed(?:s|ing)?|longer than"),
    ("below", r"below|under|less than|fewer than|shorter than"),
    ("up_to", r"up to|at most|no more than|within|not exceeding"),
    ("at_least", r"at least|no fewer than|minimum of"),
    ("at", r"at|exactly"),
)
_QUANTITY = re.compile(
    r"(?:(?P<cmp>" + "|".join(p for _, p in _COMPARATORS) + r")\s+)?"
    r"(?P<num>\d[\d,]*(?:\.\d+)?)\s*(?P<unit>%|[kKmMgGtT]i?[bB]?|ms|us|s|sec|seconds?|minutes?|hours?|days?|"
    r"percent|trials?|iops|mb/s|gb/s|[a-z]{3,12})?\b", re.I)


def _quantities(text: str) -> list[dict]:
    out = []
    for m in _QUANTITY.finditer(text or ""):
        cmp_word = (m.group("cmp") or "").lower()
        kind = next((name for name, pat in _COMPARATORS if cmp_word and re.fullmatch(pat, cmp_word)), "")
        unit = (m.group("unit") or "").lower().replace("percent", "%")
        out.append({"number": m.group("num").replace(",", ""), "unit": unit, "comparator": kind})
    return out


def quantity_binding(claim_text: str, quote: str) -> dict:
    """Which of the claim's quantities the quoted passage binds, and which it does not.
    Structural only: a number absent from the quote, the same number under another
    unit, or the same number under a contradictory comparator (beyond vs at/up to) is recorded as a
    mismatch for the independent reviewer or the person. It never judges meaning, and a claim with
    no quantity has nothing to bind."""
    wanted, held = _quantities(claim_text), _quantities(quote)
    mismatches = []
    for q in wanted:
        same = [h for h in held if h["number"] == q["number"]]
        if not same:
            mismatches.append({**q, "reason": "number_not_in_quote"})
        elif q["unit"] and not any(h["unit"] == q["unit"] for h in same):
            mismatches.append({**q, "reason": "unit_differs"})
        elif q["comparator"] and not any(
                h["comparator"] in {q["comparator"], ""} for h in same if h["unit"] == q["unit"] or not q["unit"]):
            mismatches.append({**q, "reason": "comparator_differs"})
    return {"quantities": wanted, "mismatches": mismatches, "needs_review": bool(mismatches),
            "semantics": "not judged here"}


def _ledger(ctx) -> Path:
    return ctx.vault.librarian / "verification" / "offering-receipts.json"


def _load(path: Path) -> dict:
    if not path.exists():
        return {"schema": 1, "records": {}, "active": {}}
    try:
        value = json.loads(read_text(path, encoding="utf-8"))
        if value.get("schema") != 1 or not isinstance(value.get("records"), dict) or not isinstance(value.get("active"), dict):
            raise ValueError("invalid receipt ledger")
        return value
    except (ValueError, OSError) as exc:
        raise Refusal("REVIEW_RECEIPT_INVALID", "Core verification receipt ledger is unreadable") from exc


def issue(ctx, path, claims: list[dict], review: list[dict]) -> dict:
    """Bind a completed independent review to exact bytes and source evidence."""
    target, relative = _path(ctx, path)
    if not ctx.session or not claims or len(claims) != len(review):
        raise Refusal("REVIEW_RECEIPT_INVALID", "a complete session-bound claim review is required")
    route = _route(ctx)
    for verdict in review:
        who = verdict.get("reviewer") or {}
        if who.get("role") != "oracle" or who.get("status") != "independent" or verdict.get("verdict") not in {"holds", "fails", "unreadable"}:
            raise Refusal("REVIEW_RECEIPT_INVALID", "the complete independent Oracle verdict is required")
        # Scripted is a Core test/replay Endpoint, never a caller-provided label.
        from .clerk import Scripted
        reported = str(verdict.get("model") or "").casefold().rsplit("/", 1)[-1]
        assigned = str(route.get("model_id") or "").casefold().rsplit("/", 1)[-1]
        if not reported or (reported != assigned and not isinstance(ctx.extras.get("oracle"), Scripted)):
            raise Refusal("REVIEW_RECEIPT_INVALID", "the reviewer returned a model different from its assigned route")
    bound = []
    for c in claims:
        snapshot = _source_snapshot(ctx, c)
        if c.get("_reviewed_text_digest") != snapshot["text_digest"] or c.get("_reviewed_route") != route:
            raise Refusal("REVIEW_RECEIPT_STALE", "source evidence or reviewer route changed during review")
        bound.append({"text": c["text"], "source": c["source"], "quote": c["quote"],
                      "source_locator": c.get("source_locator", c.get("found_in", "")),
                      "snapshot": snapshot,
                      "binding": quantity_binding(c["text"], c["quote"]),
                      "verdict_excerpt": c.get("_reviewed_window", "")})
    record = {"receipt_id": "rv_" + secrets.token_hex(24), "session": str(ctx.session),
              "path": relative, "draft_digest": _digest(read_bytes(target)), "claims": bound,
              "review": review, "reviewer_route": route,
              "supported": all(v["verdict"] == "holds" for v in review) and not any(c.get("challenge") for c in claims)}
    ledger = _ledger(ctx)
    with lock_for(ledger):
        data = _load(ledger)
        key = _digest([str(ctx.session), relative])
        data["records"][record["receipt_id"]] = record
        data["active"][key] = record["receipt_id"]
        atomic_write_text(ledger, json.dumps(data, ensure_ascii=False, sort_keys=True))
    return record


def validate(ctx, path, *, require_supported: bool = True) -> dict:
    """Recheck a Core-issued receipt; any drift requires a fresh review."""
    target, relative = _path(ctx, path)
    ledger = _ledger(ctx)
    with lock_for(ledger):
        data = _load(ledger)
        reference = data["active"].get(_digest([str(ctx.session), relative]))
        record = data["records"].get(reference) if reference else None
        if record is None:
            # Distinguish replay of another session's existing receipt.
            if any(r.get("path") == relative for r in data["records"].values()):
                raise Refusal("REVIEW_RECEIPT_SCOPE", "the offering receipt belongs to another session")
            raise Refusal("REVIEW_RECEIPT_REQUIRED", "generate a fresh independently reviewed offering before promotion")
        if record.get("session") != str(ctx.session) or record.get("path") != relative:
            raise Refusal("REVIEW_RECEIPT_SCOPE", "the offering does not match its Core receipt")
        draft_bytes = read_bytes(target) if target.is_file() else None
        if draft_bytes is None or _digest(draft_bytes) != record.get("draft_digest"):
            raise Refusal("REVIEW_RECEIPT_STALE", "the staged offering changed after review")
        if _route(ctx) != record.get("reviewer_route"):
            raise Refusal("REVIEW_RECEIPT_STALE", "the Oracle binding changed after review")
        try:
            for claim in record["claims"]:
                if _source_snapshot(ctx, claim) != claim["snapshot"]:
                    raise Refusal("REVIEW_RECEIPT_STALE", "source evidence changed after review")
        except (OSError, TypeError, ValueError, KeyError) as exc:
            raise Refusal("REVIEW_RECEIPT_STALE", "reviewed source evidence is no longer available") from exc
        if require_supported and record.get("supported") is not True:
            raise Refusal("REVIEW_RECEIPT_CHALLENGED", "a challenged offering needs the person's explicit decision")
        return {**record, "verified_draft_text": draft_bytes.decode("utf-8")}


def verified_offering(ctx, arguments: dict) -> bool:
    """Core gate predicate for one current staged, fully supported offering."""
    from .session import SessionStore
    try:
        session = SessionStore(ctx.vault).load(ctx.session)
        offering = str(arguments.get("offering") or "")
        record = next((r for r in session.offerings if r["id"] == offering and r.get("status") == "staged"), None)
        if not record:
            return False
        return validate(ctx, ctx.vault.root / record["path"])["supported"] is True
    except (Refusal, OSError, TypeError, ValueError, KeyError):
        return False


def offering_uses_person_gate(ctx, arguments: dict) -> bool:
    """The exact staged offering has its own mandatory confirmation path."""
    if not ctx.session or ctx.vault is None:
        return False
    from .session import SessionStore

    session = SessionStore(ctx.vault).load(ctx.session)
    offering = arguments.get("offering")
    record = next((row for row in session.offerings
                   if row["id"] == offering and row.get("status") == "staged"), None)
    if not record:
        return False
    return bool(record.get("challenged") or record.get("verdict_unreviewed")
                or ctx.vault.setting("promotion", "mode") != "agent")


def remember_person_question(ctx, path, question_id: str, draft_digest: str) -> None:
    """Pin the bytes shown by a legacy/challenged offering confirmation."""
    _target, relative = _path(ctx, path)
    ledger = _ledger(ctx)
    with lock_for(ledger):
        data = _load(ledger)
        data.setdefault("person_questions", {})[_digest([str(ctx.session), relative, question_id])] = draft_digest
        atomic_write_text(ledger, json.dumps(data, ensure_ascii=False, sort_keys=True))


def current_person_answer(ctx, path, answer: dict | None, *, draft_bytes: bytes | None = None) -> bool:
    if not answer or answer.get("answered_by") != "curate" or str(answer.get("answer", "")).lower() not in {"yes", "y", "promote"}:
        return False
    target, relative = _path(ctx, path)
    with lock_for(_ledger(ctx)):
        data = _load(_ledger(ctx))
        expected = data.get("person_questions", {}).get(_digest([str(ctx.session), relative, answer.get("id")]))
        if not expected or not target.is_file():
            return False
        return expected == _digest(read_bytes(target) if draft_bytes is None else draft_bytes)


def verdict_evidence(ctx, offering: dict) -> list[dict]:
    """Resolve a claim receipt even after its offering entered the catalogue."""
    offer_id = str(offering["id"])
    staged = ctx.vault.work("staging") / "offerings" / f"{offer_id}.md"
    _, relative = _path(ctx, staged)
    ledger = _ledger(ctx)
    with lock_for(ledger):
        data = _load(ledger)
        reference = data["active"].get(_digest([str(ctx.session), relative]))
        record = data["records"].get(reference)
    if not record or record.get("session") != str(ctx.session) or record.get("path") != relative:
        raise Refusal("REVIEW_RECEIPT_REQUIRED", "The offering has no receipt for this session.")
    if record.get("reviewer_route") != _route(ctx):
        raise Refusal("REVIEW_RECEIPT_STALE", "The qualifications or Oracle assignment changed.")
    if offering.get("status") == "staged" and _digest(read_bytes(staged)) != record.get("draft_digest"):
        raise Refusal("REVIEW_RECEIPT_STALE", "The reviewed staged offering changed.")
    excerpts = []
    for claim in record["claims"]:
        if _source_snapshot(ctx, claim) != claim["snapshot"]:
            raise Refusal("REVIEW_RECEIPT_STALE", "The original source has changed.")
        excerpts.append({"source": claim["source"], "locator": claim["source_locator"],
                         "claim": claim["text"], "quote": claim["quote"],
                         "original_excerpt": claim.get("verdict_excerpt", "")})
    return excerpts
