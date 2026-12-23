"""Staging: the airlock between what a machine produced and the vault.

Three kinds of item wait here (offering drafts wait in `staging/offerings/`
and are promoted from their session):

- `source`: a described source, not yet a note. Accepted, it goes through the
  six-step promotion job and becomes a Source note.
- `lens`: a reasoning stance drawn from a passage. Accepted, it goes to the
  agent-side lens store, not into the notes.
- `concept`: a term or pattern seen across several sources (`concepts.py`),
  its usages quoted from evidence. Accepted, it becomes a Concept note - but
  never with a machine-drafted Definition: that section is a person's own
  words, given at accept time (`fields["definition"]`), the one part of a
  concept note this catalogue's evidence-first discipline cannot itself
  supply. `promote.py`'s own linking step (M4b's other half) then finds it by
  name or alias for future sources.

**Assisted review** runs two clerk tasks, kept apart on purpose:
- a *framed* fit judgement (does the evidence show it doing what the need
  describes?), run only when the item was found against a need, with the
  verified quote shown beside the evidence it came from;
- an *unframed* Bottom Line draft, from the evidence alone, so the sentence a
  reader acts on is never written toward the project that found it.

**Who accepts** (`INTERPRETATION_IS_NOT_MACHINE_WORK`, `PERSON_CONFIRMS`):
under `promotion.mode = "person"` only a person (the curate tier) accepts; under
`"agent"` an agent may, using the unframed draft. A sensitive item is accepted
by a person only, whatever the setting (`SENSITIVITY_REVIEW`). A rejection is
never deleted: it moves to quarantine with its reason.
"""
from __future__ import annotations

import json
import hashlib
import os
import re
import threading
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from . import clerk, notes
from .coordination import atomic_write_text
from .file_access import change_time_ns, file_access, read_text, scan_json_witnesses
from .lenses import LensStore
from .promote import Draft, PromotionInterruptedError, promote
from .rules import Refusal
from .search import Engine
from .vault import Vault, now_iso

KINDS = ("source", "lens", "concept", "topic", "import", "model_expectation", "folder")

# Per staging folder: {file name: ((mtime_ns, size, change_ns, ino), summary)}. Counting and the index's folder
# gate read summaries; a file is parsed again only when its size, inode, modification time, or NTFS change time
# differs (persisted under .librarian/derived/staging-summaries/ and re-validated against live directory witnesses).
_SUMMARY_KEYS = frozenset({"id", "kind", "status", "inherited", "sensitivity",
                           "decided", "path", "source_root", "decision_record"})
_SUMMARIES: dict[str, dict[str, tuple[tuple[int, int, int, int], dict[str, Any]]]] = {}
_SUMMARIES_LOCK = threading.Lock()


def _summary(item: dict[str, Any]) -> dict[str, Any]:
    sensitivity = item.get("sensitivity")
    if isinstance(sensitivity, dict):           # folder cards keep the clerk's record;
        # only a completed check that asks for review counts as sensitive
        sensitivity = "review_required" if sensitivity.get("sensitivity") == "review_required" else "normal"
    return dict(id=item.get("id"), kind=item["kind"], status=item["status"],
                inherited=bool(item.get("inherited")), sensitivity=sensitivity,
                decided=bool(item.get("decision")), path=item.get("path"),
                source_root=item.get("source_root"),
                # What a folder decides for files under it, read by decision_for on every access
                # check: the pending decision of a card being applied, else its decision.
                decision_record=(item.get("pending_decision") or item.get("decision")) if item.get("kind") == "folder" else None)
# One lifecycle for a source:
# queued (a reference, not yet fetched) -> staged (captured and described) -> approved
# (a person approved spending processing on it) -> processing (in a batch a person
# started) -> enriched (every stage complete) or partial (the batch finished, but a stage
# is unfinished: text it could not read, a clerk that did not answer) -> accepted (a
# library note). rejected, deferred and failed keep their reason. Approving is not
# accepting: nothing is published until the separate accept, and every accepted note
# records how much of the source was read (`coverage_of`).
STATUSES = ("queued", "staged", "approved", "processing", "enriched", "partial",
            "accepted", "rejected", "deferred", "failed")
DECIDABLE = {"accept": ("staged", "deferred", "approved", "enriched", "partial"),
             # partial or failed: run the batch again; finished stages are not repeated. enriched:
             # the same, for a stage added after it was read (2026-11-16: paper publication)
             "approve": ("staged", "deferred", "failed", "partial", "enriched"),
             "reject": ("staged", "deferred", "approved", "enriched", "partial", "failed"),
             "defer": ("staged", "approved", "enriched", "partial")}
CAPTURED = ("accepted as captured: only what intake fetched was read (a page's text, a "
            "file's opening, a repository's README and tree), not the whole source")


def _acceptance_review(oldest_days: int | None) -> dict[str, Any]:
    """When read work waiting for acceptance is due for a decision (standard/tickets.yaml)."""
    from .tickets import routing
    days = (routing()["classes"].get("partial_or_unmet") or {}).get("review_days")
    if days is None or oldest_days is None:
        return {}
    return {"review_days": days, "overdue": oldest_days > days}


def item_fingerprint(item: dict[str, Any]) -> str:
    """Stable digest of a staged JSON record for decision freshness checks."""
    encoded = json.dumps(item, sort_keys=True, ensure_ascii=False,
                         separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def coverage_of(item: dict[str, Any]) -> tuple[str, list[str]]:
    """How much of a source was read when it is accepted, and what was not examined - kept
    on its note: `full`, `partial n/m`, or `captured` for a source
    accepted without being ingested ("Accept as captured")."""
    proc = item.get("processing") or {}
    by_ocr = " (text by OCR)" if item.get("ocr") else ""
    if item.get("status") in ("enriched", "partial") and proc:
        return str(proc.get("coverage") or "partial") + by_ocr, \
            list(proc.get("not_examined") or [])
    q = (item.get("intake") or {}).get("quality") or {}
    flagged = [f"capture: {q['reason']}"] if q.get("verdict") in (
        "needs_ocr", "js_shell", "partial", "no_access_point") else []
    from .deep_read import progress
    read = progress(item)
    chunks, done = read["chunks"], read["read"]
    if read["stale"]:                       # MF-013: count-only progress shows no text read
        return "captured", [CAPTURED, f"read: {read['stale']}"] + flagged
    if chunks and done >= chunks:
        return "full", ["not reviewed in a batch: the Bottom Line is from capture or a person"
                        ] + flagged
    if chunks:
        return f"partial {done}/{chunks}", [f"read: {chunks - done} of {chunks} parts not "
                                            f"read"] + flagged
    return "captured", [CAPTURED] + flagged


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")[:60] or "item"


@dataclass
class StagingStore:
    vault: Vault

    @property
    def root(self) -> Path:
        return self.vault.work("staging")

    def folder(self, kind: str) -> Path:
        if kind not in KINDS:
            raise TypeError(f"staging kind {kind!r} is not one of {KINDS}")
        return self.root / kind

    @staticmethod
    def _item_id(item_id: str) -> str:
        if not isinstance(item_id, str) or not item_id or len(item_id) > 200 or \
                item_id.startswith(".") or item_id.endswith((".", " ")) or \
                any(char in item_id for char in "/\\:\x00"):
            raise TypeError("a staged item id is a plain filename, not a path")
        return item_id

    def path(self, item_id: str) -> Path:
        item_id = self._item_id(item_id)
        for kind in KINDS:
            candidate = self.folder(kind) / f"{item_id}.json"
            if candidate.exists():
                return candidate
        raise TypeError(f"no staged item {item_id!r}")

    def load(self, item_id: str) -> dict[str, Any]:
        path = self.path(item_id)
        return self._load_path(path, item_id, path.parent.name)

    def load_kind(self, kind: str, item_id: str) -> dict[str, Any]:
        """Read a known kind directly, preserving identity checks and file exclusion."""
        item_id = self._item_id(item_id)
        return self._load_path(self.folder(kind) / f"{item_id}.json", item_id, kind)

    def _load_path(self, path: Path, item_id: str, kind: str) -> dict[str, Any]:
        item = json.loads(read_text(path, encoding="utf-8"))
        self.validate_item(item, item_id, kind)
        return item

    @staticmethod
    def validate_item(item: Any, item_id: str, kind: str) -> None:
        if not isinstance(item, dict) or item.get("id") != item_id or item.get("kind") != kind:
            raise TypeError("staged item identity does not match its file")

    def save(self, item: dict[str, Any]) -> None:
        self._item_id(item["id"])
        folder = self.folder(item["kind"])
        folder.mkdir(parents=True, exist_ok=True)
        dest = folder / f"{item['id']}.json"
        atomic_write_text(dest, json.dumps(item, ensure_ascii=False, indent=1))
        self._record_saved_summary(item["kind"], dest, item)

    def _derived_summaries_path(self, kind: str) -> Path:
        return self.vault.librarian / "derived" / "staging-summaries" / f"{kind}.json"

    def _derived_delta_path(self, kind: str) -> Path:
        return self.vault.librarian / "derived" / "staging-summaries" / f"{kind}.delta.jsonl"

    @staticmethod
    def _valid_cached_entry(name: str, kind: str, sig: Any, row: Any) -> tuple[tuple[int, int, int, int], dict[str, Any]] | None:
        if (not isinstance(name, str) or not name.endswith(".json")
                or not isinstance(sig, (list, tuple)) or len(sig) != 4
                or not all(type(x) is int for x in sig)
                or not isinstance(row, dict)
                or not _SUMMARY_KEYS.issubset(row)
                or row.get("id") != name[:-5]
                or row.get("kind") != kind):
            return None
        return ((sig[0], sig[1], sig[2], sig[3]), row)

    def _load_persisted_summaries(self, kind: str, folder_key: str) -> tuple[dict[str, tuple[tuple[int, int, int, int], dict[str, Any]]], bool, int]:
        derived_path = self._derived_summaries_path(kind)
        delta_path = self._derived_delta_path(kind)
        if not derived_path.is_file():
            return {}, False, 0
        with file_access(derived_path):
            if not derived_path.is_file():
                return {}, False, 0
            try:
                data = json.loads(derived_path.read_text(encoding="utf-8"))
                if (not isinstance(data, dict) or data.get("schema") != 2
                        or data.get("folder") != folder_key
                        or not isinstance(data.get("entries"), dict)):
                    return {}, False, 0
                out: dict[str, tuple[tuple[int, int, int, int], dict[str, Any]]] = {}
                for name, entry in data["entries"].items():
                    if not isinstance(entry, list) or len(entry) != 2:
                        return {}, False, 0
                    parsed = self._valid_cached_entry(name, kind, entry[0], entry[1])
                    if parsed is None:
                        return {}, False, 0
                    out[name] = parsed
            except (OSError, ValueError, TypeError):
                return {}, False, 0
            delta_lines = 0
            if delta_path.is_file():
                try:
                    raw_lines = delta_path.read_text(encoding="utf-8").splitlines()
                    for raw in raw_lines:
                        if not raw.strip():
                            continue
                        delta_lines += 1
                        op = json.loads(raw)
                        if not isinstance(op, list) or not op:
                            return out, True, 1 << 30
                        if op[0] == "put" and len(op) == 4:
                            parsed = self._valid_cached_entry(op[1], kind, op[2], op[3])
                            if parsed is None:
                                return out, True, 1 << 30
                            out[op[1]] = parsed
                        elif op[0] == "del" and len(op) == 2 and isinstance(op[1], str):
                            out.pop(op[1], None)
                        else:
                            return out, True, 1 << 30
                except (OSError, ValueError, TypeError):
                    return out, True, 1 << 30
            return out, True, delta_lines

    def _persist_summaries(self, kind: str, folder_key: str,
                           cache: dict[str, tuple[tuple[int, int, int, int], dict[str, Any]]]) -> None:
        if any(row.get("id") != name[:-5] or row.get("kind") != kind for name, (_, row) in cache.items()):
            return
        derived_path = self._derived_summaries_path(kind)
        delta_path = self._derived_delta_path(kind)
        try:
            derived_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "schema": 2,
                "folder": folder_key,
                "entries": {name: [list(sig), row] for name, (sig, row) in cache.items()},
            }
            with file_access(derived_path):
                atomic_write_text(derived_path, json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
                delta_path.unlink(missing_ok=True)
        except OSError:
            pass

    def _record_saved_summary(self, kind: str, dest: Path, item: dict[str, Any]) -> None:
        folder = dest.parent
        key = os.path.normcase(str(folder.resolve()))
        with _SUMMARIES_LOCK:
            mem_present = key in _SUMMARIES
        derived_path = self._derived_summaries_path(kind)
        delta_path = self._derived_delta_path(kind)
        if not mem_present and not derived_path.is_file():
            return
        try:
            st = dest.stat()
            sig = (st.st_mtime_ns, st.st_size, change_time_ns(dest, st), st.st_ino)
        except OSError:
            return
        row = _summary(item)
        if mem_present:
            with _SUMMARIES_LOCK:
                if key in _SUMMARIES:
                    _SUMMARIES[key][dest.name] = (sig, row)
        if derived_path.is_file() and row.get("id") == dest.stem and row.get("kind") == kind:
            try:
                with file_access(derived_path):
                    if derived_path.is_file():
                        with delta_path.open("a", encoding="utf-8") as handle:
                            handle.write(json.dumps(["put", dest.name, list(sig), row],
                                                    ensure_ascii=False, separators=(",", ":")) + "\n")
            except OSError:
                pass

    def _record_deleted_summary(self, kind: str, item_id: str) -> None:
        folder = self.folder(kind)
        key = os.path.normcase(str(folder.resolve()))
        name = f"{item_id}.json"
        with _SUMMARIES_LOCK:
            mem_present = key in _SUMMARIES
            if mem_present:
                _SUMMARIES[key].pop(name, None)
        derived_path = self._derived_summaries_path(kind)
        delta_path = self._derived_delta_path(kind)
        if derived_path.is_file():
            try:
                with file_access(derived_path):
                    if derived_path.is_file():
                        with delta_path.open("a", encoding="utf-8") as handle:
                            handle.write(json.dumps(["del", name], separators=(",", ":")) + "\n")
            except OSError:
                pass

    def add(self, item: dict[str, Any]) -> dict[str, Any]:
        item.setdefault("status", "staged")
        item.setdefault("created_at", now_iso())
        item.setdefault("sensitivity", "normal")
        item.setdefault("history", [])
        self.save(item)
        return item

    def items(self, kind: str = "", status: str = "") -> Iterable[dict[str, Any]]:
        for k in ([kind] if kind else KINDS):
            folder = self.folder(k)
            if not folder.is_dir():
                continue
            for path in sorted(folder.glob("*.json")):
                item = json.loads(read_text(path, encoding="utf-8"))
                if not status or item.get("status") == status:
                    yield item

    def summaries(self, kind: str, *, observed: dict[str, tuple[int, int, int, int]] | None = None) -> list[dict[str, Any]]:
        """Small summaries in filename order, reusing unchanged parsed cards.

        ``observed`` is an internal, caller-validated population scan. Callers
        supplying it must independently check that population again after use;
        ordinary callers scan the directory here.
        """
        folder = self.folder(kind)
        if not folder.is_dir():
            key = os.path.normcase(str(folder.resolve()))
            with _SUMMARIES_LOCK:
                _SUMMARIES.pop(key, None)
            return []
        key = os.path.normcase(str(folder.resolve()))
        with _SUMMARIES_LOCK:
            raw_cache = _SUMMARIES.get(key)
            cache = dict(raw_cache) if raw_cache is not None else None
        on_disk = cache is not None
        delta_lines = 0
        if cache is None:
            cache, on_disk, delta_lines = self._load_persisted_summaries(kind, key)
        if observed is None:
            observed = {
                name: (mtime_ns, size, change_ns, ino)
                for name, size, mtime_ns, change_ns, ino in scan_json_witnesses(folder, strict_regular=False)
            }
        fresh: dict[str, tuple[tuple[int, int, int, int], dict[str, Any]]] = {}
        dirty = (not on_disk and bool(observed)) or set(cache) != set(observed) or delta_lines >= 32
        for name, signature in observed.items():
            hit = cache.get(name)
            if hit is None or hit[0] != signature:
                dirty = True
                item = json.loads(read_text(folder / name, encoding="utf-8"))
                hit = (signature, _summary(item))
            fresh[name] = hit
        with _SUMMARIES_LOCK:
            _SUMMARIES[key] = fresh
        if dirty:
            self._persist_summaries(kind, key, fresh)
        return [fresh[name][1] for name in sorted(fresh)]

    def awaiting_acceptance(self, sample: int = 5) -> dict[str, Any]:
        """Sources read in full or in part and accepted by no one yet (OP1, W7, 2026-11-21).

        The 19-20 November ingestion read 96 papers to `enriched` and left them there: nothing
        said the last step, accepting them, was still owed, so a research session found only
        catalogue cards. This is what the agenda, `batch_status` and the Lead's context say."""
        waiting = [s for s in self.summaries("source") if s["status"] in ("enriched", "partial")]
        if not waiting:
            return {"count": 0}
        folder = self.folder("source")
        ages = []
        for s in waiting:
            try:
                ages.append((folder / f"{s['id']}.json").stat().st_mtime)
            except OSError:
                pass
        mode = str(self.vault.setting("promotion", "mode") or "person")
        oldest = (max(0, int((datetime.now(timezone.utc).timestamp() - min(ages)) // 86400))
                  if ages else None)
        return {"count": len(waiting),
                "enriched": sum(1 for s in waiting if s["status"] == "enriched"),
                "partial": sum(1 for s in waiting if s["status"] == "partial"),
                "oldest_days": oldest,
                "sample": [s["id"] for s in waiting[:sample]],
                "decides": "a person" if mode != "agent" else "a person, or an agent under this "
                                                              "library's agent promotion mode",
                # An owner and a review date (M3): read work no longer waits
                # with no one named and no date. The review period is the partial class's.
                "owner": "owner" if mode != "agent" else "owner, or an agent under the agent policy",
                **_acceptance_review(oldest),
                "next": "staging_decide(item_ids=[...], decision='accept'): they are not in the "
                        "library until accepted"}

    def waiting_in_queue(self) -> dict[str, Any]:
        """References queued for capture that nobody has run yet (M5): a queue
        nobody drains used to say nothing. Its owner and review date come from the same rule as
        read work waiting for acceptance."""
        waiting = [s for s in self.summaries("source") if s["status"] == "queued"]
        if not waiting:
            return {"count": 0}
        folder = self.folder("source")
        ages = []
        for s in waiting:
            try:
                ages.append((folder / f"{s['id']}.json").stat().st_mtime)
            except OSError:
                pass
        oldest = (max(0, int((datetime.now(timezone.utc).timestamp() - min(ages)) // 86400))
                  if ages else None)
        return {"count": len(waiting), "oldest_days": oldest, "owner": "lead",
                "next": "intake_run (or the run-queue workflow) captures them; nothing reads them until then",
                **_acceptance_review(oldest)}

    def counts(self) -> dict[str, dict[str, int]]:
        out: dict[str, dict[str, int]] = {}
        for kind in KINDS:
            for item in self.summaries(kind):
                bucket = out.setdefault(item["kind"], {})
                status = item["status"]
                # A folder card whose suggestion is inherited is covered by its parent's decision:
                # counted apart, so "waiting for review" means folders that need a look.
                if item["kind"] == "folder" and status == "staged" and item["inherited"]:
                    status = "covered"
                bucket[status] = bucket.get(status, 0) + 1
                sensitivity = item["sensitivity"]
                if sensitivity not in ("normal", None) and status == "staged":
                    bucket["sensitive_waiting"] = bucket.get("sensitive_waiting", 0) + 1
        return out

    def quarantine_path(self, item_id: str) -> Path:
        """Choose a new quarantine record without replacing an older rejection."""
        item_id = self._item_id(item_id)
        folder = self.vault.work("quarantine") / "staging"
        candidate = folder / f"{item_id}.json"
        suffix = 2
        while candidate.exists():
            candidate = folder / f"{item_id} ({suffix}).json"
            suffix += 1
        return candidate

    def delete(self, item_id: str) -> None:
        """Remove a staged card and drop its derived summary entry."""
        src = self.path(item_id)
        kind = src.parent.name
        src.unlink()
        self._record_deleted_summary(kind, self._item_id(item_id))

    def quarantine(self, item: dict[str, Any], reason: str, *, target: Path | None = None) -> str:
        folder = self.vault.work("quarantine") / "staging"
        target = target or self.quarantine_path(item["id"])
        if target.parent != folder or target.exists():
            raise TypeError("the prepared quarantine record is no longer available")
        folder.mkdir(parents=True, exist_ok=True)
        atomic_write_text(target,
                          json.dumps({**item, "quarantined_at": now_iso(), "reason": reason},
                                     ensure_ascii=False, indent=1))
        self.delete(item["id"])
        return target.relative_to(self.vault.root).as_posix()


# ---------------------------------------------------------------- reviewing

def evidence_text(item: dict[str, Any]) -> str:
    if item.get("evidence_text"):
        return item["evidence_text"]
    parts = [f"{h}:\n{t}" for h, t in (item.get("sections") or {}).items() if t]
    return "\n\n".join(parts)


def review(store: StagingStore, item_id: str, endpoint: clerk.Endpoint | None,
           need: str = "", disqualifiers: list[str] | None = None) -> dict[str, Any]:
    """The assisted review: the unframed draft always, the framed fit judgement
    only when there is a need to judge against. Stored on the item."""
    item = store.load(item_id)
    if item.get("promotion_progress"):
        raise TypeError("finish or reconcile interrupted acceptance before requesting another draft")
    if item["kind"] == "model_expectation":
        from .model_expectation_authoring import review as review_expectation
        return review_expectation(store, item_id)
    if item["kind"] == "lens":
        return {"id": item_id, "kind": item["kind"], "note": "lenses are reviewed by reading "
                "the proposal and its source_quote; there is nothing to draft"}
    if item["kind"] == "concept":
        return {"id": item_id, "kind": item["kind"], "note": "a concept is reviewed by reading "
                "its usages; its Definition is a person's own words, given at accept "
                "(fields={'definition': ...}), never drafted here"}
    text = evidence_text(item)
    tasks = [clerk.bottom_line(text), clerk.sensitivity(text)]
    if need:
        tasks.append(clerk.fit(text, need, disqualifiers or []))
    results = clerk.run(tasks, endpoint, store.vault.work("queue") / "clerk")
    draft, sensitive = results[0], results[1]
    out: dict[str, Any] = {"reviewed_at": now_iso(),
                           "draft": {"status": draft.status, **draft.value,
                                     "dropped": draft.dropped, "model": draft.model,
                                     # why it waits (e.g. the route is not yet qualified for the
                                     # Clerk), so a page need not guess "no clerk model"
                                     **({"reason": draft.problems}
                                        if draft.status == "queued" and draft.problems else {})}}
    if sensitive.ok and sensitive.value.get("sensitivity") == "review_required":
        item["sensitivity"] = "review"
        out["sensitivity"] = sensitive.value.get("reason", "")
    if need:
        fit_result = results[2]
        quote = fit_result.value.get("evidence_quote", "")
        out["fit"] = {"status": fit_result.status, **fit_result.value,
                      "need": need, "quote_context": _context(text, quote)}
    item["review"] = out
    store.save(item)
    return {"id": item_id, **out}


def _context(text: str, quote: str, width: int = 160) -> str:
    """The quote shown beside the evidence around it, so a reader can check it."""
    if not quote:
        return ""
    at = clerk.normal(text).find(clerk.normal(quote))
    flat = " ".join(text.split())
    if at < 0:
        return ""
    start = max(0, at - width)
    return ("..." if start else "") + flat[start:at + len(quote) + width] + "..."


# ---------------------------------------------------------------- deciding

def decide(store: StagingStore, engine: Engine | None, item_ids: list[str], decision: str,
           reason: str = "", bottom_line: str = "", what_it_solves: str = "",
           decided_by: str = "person", session: str = "",
           fields: dict[str, Any] | None = None, *,
           index_call: Callable | None = None, topic_plan: dict | None = None, source_plan: dict | None = None,
           source_batch: dict | None = None, mixed_batch: dict | None = None,
           rejection_plan: dict | None = None, document_leases=None,
           defer_embedding: bool = False) -> list[dict[str, Any]]:
    """Accept, reject or defer, one item or a batch. Each item's outcome is
    reported on its own; one refusal does not stop the batch.

    `fields` corrects or fills in what the item was staged with - a person's
    own read of `best_for` and `suggested_tier` on a model, say, after the
    clerk's first guess, the same way `bottom_line` corrects its draft. Every
    key must already be a field of that item's kind, and a closed one must be
    one of its permitted values: it is checked here, before the note exists,
    not left for the findability check to notice afterwards."""
    if decision not in DECIDABLE:
        raise TypeError("decision is accept, approve, reject or defer")
    if decision in ("reject", "defer") and not reason.strip():
        raise TypeError(f"a {decision} needs its reason")
    if fields and len(item_ids) > 1:
        raise TypeError("a batch accept cannot share one set of field corrections; accept "
                        "items one at a time with their own")
    if index_call is not None:
        index_call(lambda current: None)  # Fail before mutations if Core closed.
    elif engine is None:
        raise TypeError("decide requires an Engine or callback-only index access")
    mode = str(store.vault.setting("promotion", "mode") or "person")
    from . import taxonomy
    out = []
    batch_guard = None
    interrupted_paths = set()
    batch_plan = mixed_batch if mixed_batch is not None else source_batch
    if batch_plan is not None:
        from .promote import PromotionGuard
        batch_guard = PromotionGuard(store.vault, batch_plan, document_leases)
    for item_id in item_ids:
        start = len(batch_guard.completed) if batch_guard is not None else 0
        try:
            item_plan = None
            if mixed_batch is not None:
                if item_id not in mixed_batch["plans"]:
                    raise TypeError(f"no staged item {item_id!r}")
                item_plan = _mixed_item_plan(store, item_id, mixed_batch, batch_guard, decided_by, index_call, interrupted_paths)
            out.append(_decide_one(store, engine, item_id, decision, reason, bottom_line,
                                   what_it_solves, decided_by, session, mode,
                                   batch=len(item_ids) > 1, fields=fields or {}, index_call=index_call,
                                   topic_plan=(item_plan if item_plan and item_plan.get("operation") == "topic" else topic_plan),
                                   source_plan=(item_plan if item_plan and item_plan.get("operation") == "new_source" else
                                                source_batch["plans"].get(item_id) if source_batch is not None else source_plan),
                                   source_guard=batch_guard, write_guard=batch_guard if mixed_batch is not None else None,
                                   rejection_plan=(rejection_plan or {}).get(item_id),
                                   document_leases=document_leases,
                                   defer_embedding=defer_embedding))
        except Refusal as refusal:
            if (topic_plan is not None or source_plan is not None or batch_plan is not None) and refusal.code == "DOCUMENT_ACTIVE":
                if batch_guard is not None:
                    refusal.extra.update(completed_paths=list(dict.fromkeys(batch_guard.completed)),
                                         completed_results=out,
                                         next_action="Review completed writes and any unrecorded session handoffs before accepting remaining items.")
                raise  # Surface a Core checkpoint, not a hidden per-item conflict.
            out.append({"id": item_id, "refused": refusal.code, "detail": refusal.detail,
                        **({"completed_paths": refusal.extra["completed_paths"]}
                           if refusal.extra.get("completed_paths") else {})})
        except TypeError as exc:
            out.append({"id": item_id, "error": str(exc)})
        except (PromotionInterruptedError, taxonomy.TaxonomyInterruptedError) as exc:
            if isinstance(exc, taxonomy.TaxonomyInterruptedError) and mixed_batch is None:
                raise  # Preserve the established single-topic API failure shape.
            out.append({"id": item_id, "error": str(exc) if isinstance(exc, PromotionInterruptedError)
                        else f"topic acceptance interrupted ({type(exc.__cause__ or exc).__name__}); inspect completed writes",
                        "completed_paths": exc.completed_paths,
                        "next_action": "Reload the staged item, inspect completed work, then explicitly finish or reconcile it."})
        except Exception as exc:
            if batch_plan is None:
                raise
            # A stopped Core/service or failed admission must not hide earlier
            # committed decisions, attempt later items, or leak provider text.
            out.append({"id": item_id, "error": f"acceptance batch interrupted ({type(exc).__name__})",
                        "completed_paths": list(dict.fromkeys(batch_guard.completed))})
            for remaining in item_ids[len(out):]:
                out.append({"id": remaining, "error": "not run: acceptance batch interrupted; review before trying again"})
            break
        finally:
            if mixed_batch is not None and out and out[-1].get("id") == item_id and out[-1].get("status") != "accepted":
                primary = mixed_batch["plans"].get(item_id, {}).get("path")
                if primary and primary in batch_guard.completed[start:]:
                    interrupted_paths.add(primary)
    return out


def preview(store: StagingStore, engine: Engine, item_id: str, decided_by: str,
            bottom_line: str = "", what_it_solves: str = "",
            fields: dict[str, Any] | None = None) -> dict[str, Any]:
    """An accept, rehearsed (V1's promote --dry-run): every check the real accept makes, and
    what it would write - path, coverage, sections - with nothing written or moved."""
    from . import dik
    item = store.load(item_id)
    problems: list[str] = []
    mode = str(store.vault.setting("promotion", "mode") or "person")
    if item["status"] not in DECIDABLE["accept"]:
        problems.append(f"it is {item['status']}: not acceptable from there")
    if item.get("sensitivity") != "normal" and decided_by != "person":
        problems.append("marked sensitive: only a person accepts it")
    if mode != "agent" and decided_by != "person":
        problems.append(f"promotion.mode is {mode!r}: a person accepts")
    if item["kind"] != "source":
        return {"id": item_id, "kind": item["kind"], "would": "accept", "problems": problems}
    if item.get("revision_of"):
        target = store.vault.safe_relative(str(item["revision_of"]))
        if not target.is_file():
            problems.append("the accepted source note no longer exists")
        elif notes.load(target).frontmatter.get("type") != "source":
            problems.append("a staged source revision must target a source note")
        return {"id": item_id, "would": "merge", "ok": not problems, "problems": problems,
                "path": str(item["revision_of"]),
                "sections": [heading for heading in REVISED_SECTIONS if (item.get("sections") or {}).get(heading)]}
    draft = (item.get("review") or {}).get("draft") or {}
    if not bottom_line and draft.get("status") != "ok":
        problems.append("no reviewed draft and no bottom_line given")
    for name, value in (fields or {}).items():
        try:
            _check_field_override(engine.index.model, item.get("source_kind", ""), name, value,
                                  store.vault.topics())
        except TypeError as exc:
            problems.append(str(exc))
    name = notes.safe_name(item["name"])
    kind = item.get("source_kind", "repository")
    from .promote import name_conflicts
    origin = markdown_original(store.vault, item)
    if name_conflicts(engine.index, name, origin=origin):
        problems.append(f"a note named {name!r} already exists (UNIQUE_NOTE_NAMES)")
    if kind not in engine.index.model.kinds:
        problems.append(f"source kind {kind!r} is not in the content model")
    coverage, not_examined = coverage_of(item)
    record = dik.load(store.vault, item["name"])
    sections = sorted({*(item.get("sections") or {}), *dik.sections(record)})
    return {"id": item_id, "would": "accept", "ok": not problems, "problems": problems,
            "path": f"Sources/{kind}/{name}.md", "coverage": coverage,
            "not_examined": not_examined, "sections": sections,
            **({"file": origin or f"Sources/{kind}/files/{Path(item['file']).name}"}
               if item.get("file") else {})}


def markdown_original(vault, item) -> str:
    """The staged item's `file` when it is an in-vault Markdown note outside hidden folders
    (an Inbox dossier, say): that note is the thing being accepted, so the Source names it in
    place rather than copying a second `.md` of the same name into `files/` (R5, 2026-12-09)."""
    raw = str(item.get("file") or "")
    if not raw.lower().endswith(".md"):
        return ""
    try:
        path = _attachment_path(vault, raw)
    except (TypeError, ValueError):
        return ""
    root = vault.root.resolve()
    if not path.is_file() or not path.resolve().is_relative_to(root):
        return ""
    rel = path.resolve().relative_to(root).as_posix()
    return "" if any(part.startswith(".") for part in rel.split("/")) else rel


def _check_field_override(model, kind: str, name: str, value: Any,
                          topics: list[str] | None = None) -> None:
    known = model.fields_for("source", kind)
    if name not in known:
        raise TypeError(f"{name!r} is not a field of source/{kind}; known: {sorted(known)}")
    if name == "primary_topic" and topics is not None and value not in topics:
        raise TypeError(f"primary_topic={value!r} is not an accepted topic {topics}; a person "
                        f"accepts a topic by adding its row to About/Topics.md")
    permitted = model.axes_for("source", kind).get(name)
    if permitted:
        for item in value if isinstance(value, list) else [value]:
            if item not in permitted:
                raise TypeError(f"{name}={item!r} is not one of {permitted}")


def _source_draft(store, item, bottom_line, what_it_solves, decided_by, session,
                  fields, batch, index_call):
    """Resolve the approved prose/metadata without moving attachments."""
    from . import dik
    from .source_review import check as check_source_review
    check_source_review(store.vault,item,decided_by)
    review = ((item.get("promotion_progress") or {}).get("review") or
              (item.get("review") or {}).get("draft") or {})
    merged = dict(item.get("fields") or {})
    def validate(engine):
        kind = item.get("source_kind", "repository")
        if kind not in engine.index.model.kinds or not re.fullmatch(r"[a-z0-9_-]+", kind):
            raise TypeError("source kind is not in the vault content model")
        for key, value in (fields or {}).items():
            _check_field_override(engine.index.model, kind, key, value, store.vault.topics())
    index_call(validate)
    merged.update(fields or {})
    if batch and (bottom_line or what_it_solves):
        raise TypeError("a batch accept cannot share one Bottom Line; accept items one at a time")
    if not bottom_line:
        if review.get("status") != "ok":
            raise TypeError(f"{item['id']} has no reviewed draft: run staging_review, or give bottom_line and what_it_solves")
        bottom_line, what_it_solves = review.get("bottom_line", ""), review.get("what_it_solves", "")
        if not item.get("promotion_progress"):
            merged["drafted_by"] = review.get("model") or "clerk"
    coverage, not_examined = coverage_of(item)
    merged.setdefault("coverage", coverage)
    record = dik.load(store.vault, item["name"])
    sections = {**(item.get("sections") or {}), **dik.sections(record)} if record else dict(item.get("sections") or {})
    if record:
        merged.setdefault("dik", dik.path_for(store.vault, item["name"]).relative_to(store.vault.root).as_posix())
    if item.get("ocr"):
        o = item["ocr"]
        merged.setdefault("text_origin", f"OCR by {o.get('model')}: {o.get('read')} of {o.get('needed')} image-only pages")
    if not_examined:
        merged.setdefault("not_examined", not_examined)
    # A Source note and its graph paper are linked by the publication's receipt, not by a title
    # derived each time (M5): a renamed note keeps its paper.
    published = ((item.get("processing") or {}).get("publication") or {})
    if published.get("cite_as"):
        merged.setdefault("graph_paper", published["cite_as"])
    return Draft(name=item["name"], kind=item.get("source_kind", "repository"),
        title=item.get("title", item["name"]), canonical_url=item.get("canonical_url", ""),
        bottom_line=bottom_line, what_it_solves=what_it_solves or bottom_line,
        fields=merged, sections=sections, evidence=item.get("evidence") or [],
        topic=item.get("topic") or "Unfiled", attested_by=decided_by, session=session,
        captured_at=item.get("captured_at") or str(item.get("created_at") or "")[:10]), coverage


def _attachment_path(vault: Vault, rel: str) -> Path:
    from .coordination import operation_path
    from .conversions import ConversionStore, is_conversion
    normalized = str(rel).replace("\\", "/")
    if is_conversion(vault, normalized):
        return ConversionStore(vault).checked_path(normalized)
    if normalized.startswith(".librarian/staging/files/"):
        path = operation_path(vault, normalized)
        if not path.is_relative_to(vault.work("staging") / "files"):
            raise TypeError("hidden attachments must remain inside staging/files")
        return path
    from .file_access import connected_read_path
    path = (connected_read_path(vault, normalized) if Path(normalized).is_absolute()
            else vault.safe_relative(normalized))
    if not path.is_relative_to(vault.root.resolve()):
        return path
    if any(part.startswith(".") for part in path.relative_to(vault.root).parts):
        raise TypeError("visible attachments cannot resolve into hidden vault state")
    return path


def prepare_source(store, item, bottom_line, what_it_solves, decided_by, session,
                   fields, index_call, *, reserved_destinations=(), destinations=None) -> dict:
    """Single-source pre-approval preparation; originals are never relocated."""
    from . import dik, promote as promotion
    from .coordination import MISSING, fingerprint, fingerprint_bytes, operation_path
    if item["status"] not in DECIDABLE["accept"] or item.get("revision_of"):
        raise TypeError("this is not a new source awaiting acceptance")
    if item.get("sensitivity") != "normal" and decided_by != "person":
        raise Refusal("SENSITIVITY_REVIEW", "only a person accepts a sensitive source")
    mode = str(store.vault.setting("promotion", "mode") or "person")
    if mode != "agent" and decided_by != "person":
        raise Refusal("PERSON_CONFIRMS", f"promotion.mode is {mode!r}: a person accepts this staged source")
    progress = item.get("promotion_progress") or {}
    if not isinstance(progress, dict) or (progress and (
            not isinstance(progress.get("source"), dict) or
            not isinstance(progress.get("copies"), list) or
            any(not isinstance(c, dict) or not all(isinstance(c.get(k), str)
                for k in ("key", "source", "destination", "fingerprint"))
                for c in progress["copies"]))):
        raise TypeError("invalid interrupted promotion record; inspect it before continuing")
    if progress and decided_by != "person":
        raise Refusal("PERSON_CONFIRMS", "a person reviews interrupted source promotion before continuing")
    state_path = store.path(item["id"])
    raw = state_path.read_bytes()
    if json.loads(raw) != item:
        raise Refusal("DOCUMENT_ACTIVE", "the staged source changed during preparation")
    state = state_path.relative_to(store.vault.root).as_posix()
    data_path = dik.path_for(store.vault, item["name"])
    data_stamp = fingerprint(data_path)
    draft, coverage = _source_draft(store, item, bottom_line, what_it_solves, decided_by,
                                     progress.get("session", session),
                                     fields, False, index_call)
    copies, reserved, retained = [], set(reserved_destinations), []
    for key in ("file", "clean_file"):
        if not item.get(key):
            continue
        source = _attachment_path(store.vault, item[key])
        rel = (source.relative_to(store.vault.root).as_posix() if source.is_relative_to(store.vault.root) else source.as_posix())
        if not source.is_file():
            raise TypeError(f"attachment is missing: {rel}")
        if key == "file" and rel == markdown_original(store.vault, item):
            draft.fields["file"] = rel                  # the note itself, named in place (R5)
            continue
        if key == "file" and not source.is_relative_to(store.vault.root.resolve()):
            # A file in an attached project folder is the owner's original, read where it is
            # through client access: the note names it in place and nothing is copied into the
            # vault (2026-11-17: copying sent the outside path to the vault writer, which cannot
            # observe it, so no attached source could ever be accepted).
            draft.fields["file"] = rel
            continue
        stamp = fingerprint(source)
        from .conversions import is_conversion
        if key == 'clean_file' and is_conversion(store.vault, rel):
            draft.fields['file_markdown'] = rel
            retained.append((rel, stamp))
            continue
        if key == 'clean_file':
            raise Refusal('PERSON_CONFIRMS', 'Migrate this recorded legacy conversion with '
                          'scripts/migrate_conversions.py before acceptance; generated text stays hidden')
        prior = next((c for c in progress.get("copies", []) if c.get("key") == key), None)
        if prior:
            target = store.vault.safe_relative(prior["destination"])
            folder = store.vault.root / "Sources" / draft.kind / "files"
            if target.parent != folder:
                raise TypeError("retained attachment copies must remain in the source kind's files folder")
            if (prior.get("source") != rel or prior.get("fingerprint") != stamp
                    or (target.exists() and fingerprint(target) != stamp)):
                raise Refusal("DOCUMENT_ACTIVE", "an interrupted attachment or retained copy changed; inspect before continuing")
        elif destinations is not None and key in destinations:
            target = store.vault.safe_relative(destinations[key])
            if target.parent != store.vault.root / "Sources" / draft.kind / "files" or target.exists():
                raise Refusal("DOCUMENT_ACTIVE", "the approved attachment destination is no longer available")
        else:
            folder = store.vault.root / "Sources" / draft.kind / "files"
            base = source.name if key == "file" or not copies else Path(copies[0]["destination"]).stem + " (clean text).md"
            target = folder / base
            n = 2
            while target.exists() or target.as_posix().casefold() in reserved:
                target = folder / f"{Path(base).stem} ({n}){Path(base).suffix}"
                n += 1
        dest = target.relative_to(store.vault.root).as_posix()
        # Reject redirects before either a source or an attachment is written.
        if operation_path(store.vault, dest) != target:
            raise TypeError("attachment destination redirects through a link")
        if target.as_posix().casefold() in reserved:
            raise TypeError("attachment targets collide")
        reserved.add(target.as_posix().casefold())
        copies.append({"key": key, "source": rel, "destination": dest, "fingerprint": stamp,
                       "before": fingerprint(target)})
        draft.fields["file" if key == "file" else "file_markdown"] = dest
    requested = asdict(draft)
    requested.pop("attested_by")  # Explicit human resumption may attest prior agent work.
    request_hash = hashlib.sha256(json.dumps(requested, sort_keys=True, default=str).encode()).hexdigest()
    if progress and (progress.get("version") != 1 or progress.get("request_hash") != request_hash):
        raise Refusal("DOCUMENT_ACTIVE", "approved source content changed since interruption; use source revision review rather than replacing it")
    resume = progress.get("source") if progress.get("source", {}).get("fingerprint") not in (None, MISSING) else None
    plan = promotion.prepare(store.vault, draft, index_call, resume=resume,
                             origin=markdown_original(store.vault, item))
    plan.update(item_id=item["id"], coverage=coverage, request_hash=request_hash, copies=copies,
                state_path=state, retained_conversions=[rel for rel, _ in retained])
    plan["targets"].extend([state, *[c["destination"] for c in copies]])
    plan["observed"].extend([*retained, (state, fingerprint_bytes(raw)),
        (data_path.relative_to(store.vault.root).as_posix(), data_stamp)])
    for copy in copies:
        plan["observed"].extend([(copy["source"], copy["fingerprint"]), (copy["destination"], copy["before"])])
    if len(dict(plan["observed"])) > 200:
        raise TypeError("source acceptance exceeds the 200-file recovery bound")
    return plan


def prepare_source_batch(store, items: list[dict], decided_by: str, session: str,
                         index_call, item_fields: dict | None = None) -> dict:
    """One bounded source-only acceptance inventory, prepared before approval.

    A shared guard advances only hashes of our own durable writes, never a
    fresh fingerprint of arbitrary content after a prior item. Source plans
    still render current generated backlinks/views on the Core SQL worker.
    """
    targets, observed, plans, reserved, names = [], {}, {}, set(), set()
    for item in items:
        item_id = item["id"]
        if item_id in plans:
            continue  # The second decision still reports "already accepted".
        try:
            if item.get("promotion_progress"):
                raise TypeError("review and finish interrupted source acceptance one item at a time")
            # Each item's own field corrections (`item_fields`, 2026-11-19): 49 papers each with
            # their own topic were refused as a batch and had to be sent one call at a time.
            plan = prepare_source(store, item, "", "", decided_by,
                str((item.get("found_for") or {}).get("session") or session or ""),
                dict((item_fields or {}).get(item_id) or {}), index_call,
                reserved_destinations=reserved)
            if plan["name"].casefold() in names:
                raise Refusal("UNIQUE_NOTE_NAMES", "another source in this batch has the same destination; accept it separately")
        except (Refusal, TypeError) as exc:
            plans[item_id] = {"item_id": item_id,
                "error": exc.detail if isinstance(exc, Refusal) else str(exc),
                **({"refused": exc.code} if isinstance(exc, Refusal) else {})}
            continue
        for path, stamp in plan["observed"]:
            if path in observed and observed[path] != stamp:
                raise Refusal("DOCUMENT_ACTIVE", "a shared source-batch dependency changed during preparation")
            observed[path] = stamp
        names.add(plan["name"].casefold())
        reserved.update((store.vault.root / c["destination"]).as_posix().casefold() for c in plan["copies"])
        targets.extend(plan["targets"])
        plans[item_id] = plan
    if len(observed) > 200:
        raise TypeError("source batch exceeds the 200-file recovery bound; accept it in smaller groups")
    return {"operation": "new_sources", "plans": plans,
            "targets": list(dict.fromkeys(targets)), "observed": list(observed.items())}


def prepare_mixed_batch(store, items: list[dict], decided_by: str, session: str, index_call) -> dict:
    """Pre-approved footprint for ordered, guarded mixed-kind decisions.

    Replanning may use our earlier durable writes, but cannot add a file to
    this footprint. Unknown later dependencies require another review.
    """
    from . import taxonomy, promote as promotion, schema
    from .coordination import fingerprint, operation_path
    sources = prepare_source_batch(store, [i for i in items if i["kind"] == "source" and not i.get("revision_of")],
                                   decided_by, session, index_call)
    plans, targets, observed = dict(sources["plans"]), set(sources["targets"]), dict(sources["observed"])
    def observe(rel, stamp=None, *, write=False):
        path = operation_path(store.vault, rel)
        if path.relative_to(store.vault.root).as_posix() != rel:
            raise TypeError("batch paths cannot redirect through links")
        current = fingerprint(path) if stamp is None else stamp
        if rel in observed and observed[rel] != current:
            raise Refusal("DOCUMENT_ACTIVE", "a shared mixed-batch dependency changed during preparation")
        observed[rel] = current
        if write:
            targets.add(rel)
    for rel in (schema.MODEL_PATH.as_posix(), "About/Topics.md", ".librarian/config.toml", ".librarian/agents/routes.json"):
        observe(rel)
    future = {p["name"].casefold(): (p["path"], p["topic"]) for p in plans.values() if not p.get("error")}
    for item in items:
        state = store.path(item["id"]).relative_to(store.vault.root).as_posix()
        observe(state, write=True)
        if item["id"] in plans:
            continue
        try:
            if item["status"] not in DECIDABLE["accept"]:
                raise TypeError(f"{item['id']} is {item['status']}: not awaiting acceptance")
            if item.get("sensitivity") != "normal" and decided_by != "person":
                raise Refusal("SENSITIVITY_REVIEW", "only a person accepts sensitive items")
            if str(store.vault.setting("promotion", "mode") or "person") != "agent" and decided_by != "person":
                raise Refusal("PERSON_CONFIRMS", "a person accepts these staged items")
            if item["kind"] == "topic":
                if decided_by != "person":
                    raise Refusal("PERSON_CONFIRMS", "a person accepts taxonomy changes")
                if item.get("acceptance_progress"):
                    raise TypeError("review and finish interrupted topic acceptance one item at a time")
                plan = taxonomy.prepare_accept(store.vault, None, item, {}, index_call=index_call)
            elif item.get("revision_of") or item["kind"] == "import":
                rel = str(item.get("revision_of") or item["target"])
                path = store.vault.safe_relative(rel)
                rel = path.relative_to(store.vault.root).as_posix()
                if not item.get("revision_of") and path.exists():
                    raise TypeError(f"{rel} already exists: review the collision before importing")
                observe(rel, write=True)
                plan = {"operation": "revision" if item.get("revision_of") else "import", "path": rel, "targets": [rel]}
                if item["kind"] == "import" and (item.get("frontmatter") or {}).get("type") == "source":
                    future[path.stem.casefold()] = (rel, str(item["frontmatter"].get("primary_topic") or "Unfiled"))
            elif item["kind"] == "concept":
                raise TypeError("a concept needs its own person-authored definition; accept it individually")
            else:
                plan = {"operation": "lens"}  # Its separate store retains its normal writer path.
            plans[item["id"]] = plan
            for rel, stamp in plan.get("observed", []):
                observe(rel, stamp)
            for rel in plan.get("targets", []):
                targets.add(rel)
        except (Refusal, TypeError) as exc:
            plans[item["id"]] = {"error": exc.detail if isinstance(exc, Refusal) else str(exc),
                **({"refused": exc.code} if isinstance(exc, Refusal) else {})}
    # A later topic can refile a source/import accepted earlier in this same
    # call. Admit its known future path and old generated view before approval.
    for item in items:
        plan = plans[item["id"]]
        if plan.get("operation") == "topic":
            for member in item.get("members", []):
                candidate = future.get(str(member).casefold())
                if candidate:
                    observe(candidate[0], write=True)
                    observe(promotion.topic_index_path(store.vault, candidate[1]).relative_to(store.vault.root).as_posix(), write=True)
    if len(observed) > 200 or len(targets) > 200:
        raise TypeError("mixed acceptance exceeds the 200-file recovery bound; accept smaller groups")
    return {"operation": "mixed_acceptance", "plans": plans, "targets": sorted(targets),
            "observed": list(observed.items()), "session": session}


def _mixed_item_plan(store, item_id, batch, guard, decided_by, index_call, interrupted_paths):
    """Refresh derived text only inside the approved, hash-checked footprint."""
    from . import taxonomy
    guard.check()
    item = store.load(item_id)
    original = batch["plans"][item_id]
    if original.get("error"):
        if original.get("refused"):
            raise Refusal(original["refused"], original["error"])
        raise TypeError(original["error"])
    if item["kind"] == "source" and not item.get("revision_of"):
        fresh = prepare_source(store, item, "", "", decided_by,
            str((item.get("found_for") or {}).get("session") or batch["session"] or ""), {}, index_call,
            destinations={c["key"]: c["destination"] for c in original["copies"]})
        if fresh["request_hash"] != original["request_hash"]:
            raise Refusal("DOCUMENT_ACTIVE", "the approved source content changed during mixed acceptance")
    elif item["kind"] == "topic":
        fresh = taxonomy.prepare_accept(store.vault, None, item, {}, index_call=index_call)
        if fresh["request"] != original["request"] or fresh["topic_row"] != original["topic_row"]:
            raise Refusal("DOCUMENT_ACTIVE", "the approved topic request changed during mixed acceptance")
    else:
        fresh = original
    guard.check()
    if interrupted_paths.intersection(fresh.get("targets", [])):
        raise TypeError("a target has interrupted work from an earlier item; review and finish it individually before modifying it")
    if not set(fresh.get("targets", [])).issubset(guard.targets):
        raise Refusal("DOCUMENT_ACTIVE", "mixed acceptance needs undeclared write targets; review a new plan")
    if any(path not in guard.expected or guard.expected[path] != stamp for path, stamp in fresh.get("observed", [])):
        raise Refusal("DOCUMENT_ACTIVE", "mixed acceptance needs an unreviewed dependency; review a new plan")
    return fresh


def _save_decision(store, item, guard=None):
    if guard is None:
        store.save(item)
    else:
        rel = store.path(item["id"]).relative_to(store.vault.root).as_posix()
        guard.write(rel, json.dumps(item, ensure_ascii=False, indent=1))
    from .source_review import complete as complete_source_review
    complete_source_review(store.vault,item)


def _accept_prepared_source(store, item, plan, index_call, leases, entry, guard=None,
                            defer_embedding: bool = False):
    from . import promote as promotion
    from .coordination import fingerprint, operation_path
    if plan.get("error"):
        if plan.get("refused"):
            raise Refusal(plan["refused"], plan["error"])
        raise TypeError(plan["error"])
    if plan.get("item_id") != item["id"]:
        raise TypeError("source acceptance requires its own prepared plan")
    index_call(lambda current: None)  # Each item checks Core admission before copying.
    guard = guard or promotion.PromotionGuard(store.vault, plan, leases)
    start = len(guard.completed)
    try:
        for copy in plan["copies"]:
            guard.copy(copy["source"], copy["destination"])
        report = promotion.apply(store.vault, Draft(**plan["draft"]), plan, index_call,
                                 leases=leases, guard=guard,
                                 defer_embedding=defer_embedding)
        item.update(status="accepted", accepted_to=report.path, promotion=report.to_dict(),
                    sections=plan["draft"]["sections"],
                    attachment_copies=[{k: c[k] for k in ("key", "source", "destination", "fingerprint")} for c in plan["copies"]])
        for copy in plan["copies"]:
            item[copy["key"]] = copy["destination"]
        if item.get("promotion_progress"):
            item["promotion_progress"]["completed_at"] = now_iso()
        item["history"].append(entry)
        # This is the second and final full attachment check: immediately
        # before publishing the accepted staging state. Intermediate source
        # and view writes use the guard's lighter text-dependency check.
        guard.write(plan["state_path"], json.dumps(item, ensure_ascii=False, indent=1),
                    include_attachments=True)
        return {"id": item["id"], "status": "accepted", "coverage": plan["coverage"], "promotion": report.to_dict(),
                "originals_retained": [*[c["source"] for c in plan["copies"]],
                                       *plan.get('retained_conversions', [])],
                **({"_embedding": {"item_id": item["id"], "name": report.note,
                    "path": report.path, "fingerprint": report.publication_fingerprint,
                    "attention": report.embedding_attention_pending}}
                   if report.embedding_pending else {})}
    except Exception as exc:
        completed = list(dict.fromkeys(guard.completed[start:]))
        state = plan["state_path"]
        if completed and fingerprint(operation_path(store.vault, state)) == guard.expected[state]:
            fresh = store.load(item["id"])
            fresh["promotion_progress"] = {"version": 1, "request_hash": plan["request_hash"],
                "source": {"path": plan["path"], "fingerprint": guard.expected[plan["path"]], "linked": plan["linked"]},
                "copies": [{k: c[k] for k in ("key", "source", "destination", "fingerprint")} for c in plan["copies"]],
                "completed_paths": completed, "at": now_iso(), "session": plan["draft"]["session"],
                "review": {"status": "ok", "bottom_line": plan["draft"]["bottom_line"],
                           "model": plan["draft"]["fields"].get("drafted_by", ""),
                           "what_it_solves": plan["draft"]["what_it_solves"]}}
            fresh["fields"], fresh["sections"] = plan["draft"]["fields"], plan["draft"]["sections"]
            fresh.setdefault("history", []).append({**entry, "decision": "partial_accept", "completed_paths": completed})
            try:
                # Recording progress must not overwrite an outside staged edit.
                # Other conflicted documents need not be rewritten or rebased.
                text = json.dumps(fresh, ensure_ascii=False, indent=1)
                guard.record_progress(state, text)
            except OSError:
                pass  # Existing durable operation recovery covers ambiguous persistence.
        if isinstance(exc, Refusal):
            exc.extra["completed_paths"] = completed
            raise
        if isinstance(exc, promotion.PromotionInterruptedError):
            raise promotion.PromotionInterruptedError(exc, completed) from exc
        raise promotion.PromotionInterruptedError(exc, completed) from exc


def _decide_one(store, engine, item_id, decision, reason, bottom_line, what_it_solves,
                decided_by, session, mode, batch, fields: dict[str, Any] | None = None,
                index_call: Callable | None = None, topic_plan: dict | None = None, source_plan: dict | None = None,
                source_guard=None,
                write_guard=None,
                rejection_plan: dict | None = None,
                document_leases=None,
                defer_embedding: bool = False
                ) -> dict[str, Any]:
    item = store.load(item_id)
    if item["status"] == "queued":
        raise TypeError(f"{item_id} is queued for capture, not yet fetched: intake_run "
                        f"captures it, queue_remove drops it")
    if item['kind'] == 'folder':
        raise Refusal('PERSON_CONFIRMS', 'folder decisions require the Folders review with a fresh folder fingerprint')
    if item["status"] == "processing":
        raise TypeError(f"{item_id} is in batch {item.get('batch', '?')}: decide it once the "
                        f"batch has enriched it")
    if item["status"] == "failed" and item.get("ref") and decision != "reject":
        raise TypeError(f"{item_id} is a capture that failed ({item.get('failure', {})}): "
                        f"queue_retry it, or reject it")
    if item["status"] not in DECIDABLE[decision]:
        raise TypeError(f"{item_id} is already {item['status']}")
    if decision in ("reject", "accept") and item.get("kind") == "source":
        from .source_review import check as check_source_review
        check_source_review(store.vault,item,decided_by,decision)
    entry = {"decision": decision, "by": decided_by, "at": now_iso(), "reason": reason}
    if item.get("revision_of"):
        if decision == "approve":
            raise TypeError(f"{item_id} is a revision of an accepted note: accept or reject it")
        if decision == "accept" and item.get("sensitivity") != "normal" and decided_by != "person":
            raise Refusal("SENSITIVITY_REVIEW", "only a person accepts a sensitive source revision")
        return _decide_revision(store, engine, item, decision, entry, decided_by, mode,
                                index_call=index_call, guard=write_guard)
    if decision == "reject":
        item["status"] = "rejected"
        item["history"].append(entry)
        target = None
        if rejection_plan is not None:
            if rejection_plan.get("item_id") != item_id:
                raise TypeError("a rejection requires its own prepared quarantine plan")
            from .coordination import operation_path
            target = operation_path(store.vault, rejection_plan["quarantine"])
        retained = [str(item[key]) for key in ("file", "clean_file") if item.get(key)]
        quarantined_to = store.quarantine(item, reason, target=target)
        from .source_review import complete as complete_source_review
        complete_source_review(store.vault, item)
        return {"id": item_id, "status": "rejected", "quarantined": True,
                "quarantined_to": quarantined_to, "originals_retained": retained}
    if decision == "defer":
        item["status"] = "deferred"
        item["history"].append(entry)
        store.save(item)
        return {"id": item_id, "status": "deferred"}

    # approve or accept: the same people may do either
    if item.get("sensitivity") != "normal" and decided_by != "person":
        raise Refusal("SENSITIVITY_REVIEW", f"{item_id} is marked sensitive; a person "
                                            f"accepts it, whatever the promotion setting")
    if mode != "agent" and decided_by != "person":
        raise Refusal("PERSON_CONFIRMS", f"this vault's promotion.mode is {mode!r}: a "
                                         f"person accepts staged items")
    if decision == "accept" and item["kind"] == "source" and decided_by != "person" \
            and not item.get("revision_of") \
            and not item.get("promotion_progress"):  # a revision, or an interrupted acceptance, has its own rule
        # The accept stage's entry receipt (standard/stages.yaml, M1b): an agent's
        # acceptance of a source the batch has not read is recorded on the decision, and refused
        # only once `acceptance.enforce: refuse` is set. Report first: nothing an agent could do
        # before is taken away, and the note's coverage still says `captured`.
        from . import stages
        contract = stages.load()
        if item.get("status") not in contract.agent_entry:
            if contract.acceptance_enforce == "refuse":
                raise Refusal("SOURCE_NOT_ENRICHED",
                              f"{item_id} is {item.get('status')!r}; an agent accepts a source once it is "
                              f"{' or '.join(sorted(contract.agent_entry))}: approve it for the batch, or "
                              f"leave accepting it as captured to a person")
            entry["entry_receipt"] = (f"accepted by an agent while {item.get('status')!r}, before the "
                                      f"batch read it (standard/stages.yaml acceptance)")
    if decision == "accept" and item["kind"] == "source" and not item.get("revision_of"):
        # The note compared with its evidence before it is accepted (M4): a number
        # the Bottom Line states about the source that its own evidence contradicts is recorded on
        # the decision. Report first: the acceptance goes ahead, as before.
        try:
            from . import provenance
            draft = (item.get("review") or {}).get("draft") or {}
            sections = {"Bottom Line": bottom_line or str(draft.get("bottom_line") or ""),
                        "What It Solves": what_it_solves or str(draft.get("what_it_solves") or "")}
            contradicted = [c for c in provenance.check_sections(
                store.vault, sections, {"evidence": list(item.get("evidence") or [])})
                if c.get("outcome") == "contradicted"]
            if contradicted:
                entry["provenance"] = [{"claim": c["claim"][:200], "stated": c["stated"],
                                        "recorded": c.get("recorded")} for c in contradicted[:10]]
        except Exception:                    # noqa: BLE001 - a check never blocks the decision
            pass
    if decision == "approve":
        if item.get("promotion_progress"):
            raise TypeError("review and finish interrupted acceptance, or defer/reject it; do not re-ingest partial writes")
        if item["kind"] != "source":
            raise TypeError(f"{item_id} is a {item['kind']}: only a source is approved for "
                            f"ingestion; accept or reject it")
        item.update(status="approved", approved={"by": decided_by, "at": entry["at"]})
        item["history"].append(entry)
        store.save(item)
        return {"id": item_id, "status": "approved",
                "next": "waiting for a person to begin the approved batch (Staging)"}
    if item["kind"] == "topic":
        # A person may rename it or say what belongs (`fields`); `refile: false` accepts
        # the topic without filing the proposed members under it.
        from . import taxonomy
        try:
            done = taxonomy.accept(store.vault, engine, item, decided_by, fields or {},
                                   index_call=index_call, prepared=topic_plan, leases=document_leases, guard=write_guard)
        except (Refusal, taxonomy.TaxonomyInterruptedError) as exc:
            completed = exc.extra.get("completed_paths", []) if isinstance(exc, Refusal) else exc.completed_paths
            if topic_plan is not None and (topic_plan["taxonomy_path"] in completed or item.get("acceptance_progress")):
                request = topic_plan["request"]
                prior = item.get("acceptance_progress") or {}
                item["acceptance_progress"] = {"version": 1, "topic": topic_plan["result"]["topic"],
                    "row": topic_plan["topic_row"], "request": request, "at": now_iso(),
                    "completed_paths": list(dict.fromkeys([*prior.get("completed_paths", []), *completed]))}
                # Retain the person's approved wording for the next explicit review.
                item.update(name=request["name"], what_belongs=request["what_belongs"], aliases=request["aliases"])
                item["history"].append({**entry, "decision": "partial_accept", "completed_paths": completed})
                if write_guard is None:
                    store.save(item)
                else:
                    rel = store.path(item["id"]).relative_to(store.vault.root).as_posix()
                    # A conflicting editor's staged record must remain intact.
                    from .coordination import fingerprint, operation_path
                    if fingerprint(operation_path(store.vault, rel)) == write_guard.expected[rel]:
                        write_guard.record_progress(rel, json.dumps(item, ensure_ascii=False, indent=1))
            raise
        item.update(status="accepted", accepted_to=f"About/Topics.md#{done['topic']}")
        if item.get("acceptance_progress"):
            item["acceptance_progress"]["completed_at"] = now_iso()
        item["history"].append(entry)
        _save_decision(store, item, write_guard)
        return {"id": item_id, "status": "accepted", **done}
    if item["kind"] == "lens":
        # A person may reword the stance or say when it applies before
        # accepting (`lenses.EDITABLE`); the quotes are never editable.
        lens_id = LensStore(store.vault).accept(item, decided_by, origin=f"staging:{item_id}",
                                                edits=fields)
        item.update(status="accepted", accepted_to=f"lenses.sqlite#{lens_id}")
        item["history"].append(entry)
        _save_decision(store, item, write_guard)
        return {"id": item_id, "status": "accepted", "lens": lens_id}

    if item["kind"] == "import":
        target = store.vault.safe_relative(item["target"])
        if target.exists():
            raise TypeError(f"{item['target']} already exists: reject this import, or move "
                            f"that note first")
        target.parent.mkdir(parents=True, exist_ok=True)
        front = {**item.get("frontmatter", {}), "evidence": [e["id"] for e in item["evidence"]],
                 "accepted_by": decided_by}
        text = notes.render(front, item.get("body", ""))
        if write_guard is None:
            atomic_write_text(target, text)
        else:
            write_guard.write(target.relative_to(store.vault.root).as_posix(), text)
        _upsert(engine, target, index_call)
        item.update(status="accepted", accepted_to=item["target"])
        item["history"].append(entry)
        _save_decision(store, item, write_guard)
        return {"id": item_id, "status": "accepted", "path": item["target"]}

    if item["kind"] == "concept":
        given = fields or {}
        definition = str(given.get("definition", "")).strip()
        if not definition:
            raise TypeError("a concept needs fields={'definition': ...}: a person's own "
                            "words - nothing here drafts one")
        concept_kind = str(given.get("concept_kind") or "term")
        if concept_kind not in ("term", "pattern"):
            raise TypeError("concept_kind is 'term' or 'pattern'")
        path = _write_concept(store.vault, engine, item, concept_kind, definition,
                              given.get("aliases") or [], given.get("related") or [], index_call=index_call, guard=write_guard)
        item.update(status="accepted", accepted_to=path)
        item["history"].append(entry)
        _save_decision(store, item, write_guard)
        return {"id": item_id, "status": "accepted", "path": path}

    if source_plan is not None:
        return _accept_prepared_source(store, item, source_plan, index_call, document_leases,
                                       entry, source_guard, defer_embedding)
    if item.get("promotion_progress"):
        raise TypeError("review and finish interrupted source acceptance one item at a time")
    draft, coverage = _source_draft(store, item, bottom_line, what_it_solves, decided_by, session,
                                    fields, batch, lambda fn: fn(engine))
    item["sections"] = draft.sections
    if item.get("file"):
        kind = item.get("source_kind", "document")
        draft.fields["file"] = _move_file(store.vault, item,
                                    store.vault.root / "Sources" / kind / "files")
        if item.get("clean_file"):
            draft.fields["file_markdown"] = item["clean_file"]
    report = promote(store.vault, engine, draft)
    item.update(status="accepted", accepted_to=report.path, promotion=report.to_dict())
    item["history"].append(entry)
    store.save(item)
    return {"id": item_id, "status": "accepted", "coverage": coverage,
            "promotion": report.to_dict()}


REVISED_SECTIONS = ("Claims", "Evidence & Limits", "Reading Notes",
                    # a D/I/K rebuild of an accepted note (dik_rebuild, 2026-10-01)
                    "Components", "How It Fits Together", "Chapters", "How The Chapters Relate")


def compose_revision(store, item: dict[str, Any]) -> dict[str, Any]:
    """What accepting a staged revision writes, composed without writing it (MF-027b).

    Accepting the revision writes exactly `composed`, and staging_show's preview shows
    exactly this too: one composition, not a browser approximation. `current` and
    `fingerprint` are the accepted note's bytes as read."""
    from .coordination import fingerprint_bytes
    path = store.vault.safe_relative(str(item["revision_of"]))
    if not path.is_file():
        raise TypeError(f"{item['revision_of']} no longer exists")
    raw = path.read_bytes()
    note = notes.load(path)
    if note.frontmatter.get("type") != "source":
        raise TypeError("a staged source revision must target a source note")
    if item.get('revision_kind') == 'model_card':
        from .model_cards import compose_refresh
        fm, body, previous = compose_refresh(store, item, note, raw)
        return {'path': path, 'rel': path.relative_to(store.vault.root).as_posix(),
                'current': raw.decode('utf-8', 'replace'), 'fingerprint': fingerprint_bytes(raw),
                'composed': notes.render(fm, body), 'merged': list(previous), 'previous': previous,
                'set_on_accept': ['owner_card_sha256', 'field_authorship', 'section_authorship']}
    body = note.body
    previous: dict[str, str] = {}
    merged = []
    from .promote import SECTION_ORIGIN
    for heading in REVISED_SECTIONS:
        text = (item.get("sections") or {}).get(heading)
        if not text:
            continue
        previous[heading] = note.sections().get(heading, "")
        if heading in SECTION_ORIGIN and not text.lstrip().startswith("*Origin:"):
            text = f"*Origin: {SECTION_ORIGIN[heading]}.*\n\n{text}"
        body = notes.with_section(body, heading, text)
        merged.append(heading)
    if item.get("revision_kind") == "dik":
        note.frontmatter["dik"] = item.get("dik", "")
        stamped = []
    else:
        note.frontmatter["deep_read"] = now_iso()[:10]
        stamped = ["deep_read"]
    return {"path": path, "rel": path.relative_to(store.vault.root).as_posix(),
            "current": raw.decode("utf-8", "replace"), "fingerprint": fingerprint_bytes(raw),
            "composed": notes.render(note.frontmatter, body), "merged": merged,
            "previous": previous, "set_on_accept": stamped}


def _decide_revision(store, engine, item: dict[str, Any], decision: str, entry: dict[str, Any],
                     decided_by: str, mode: str, *, index_call: Callable | None = None, guard=None) -> dict[str, Any]:
    """A deep read of an *accepted* source is staged as a
    revision, never written straight into the person's note. Accepting it
    merges the sections the deep read rebuilt (what the text claims, and its
    stated limits, each with pages) into the accepted note, keeping each
    section's previous text on this item so the merge can be undone by hand.
    Rejecting or deferring only closes it: the file belongs to the accepted
    note, so nothing is moved to quarantine."""
    if decision in ("reject", "defer"):
        item["status"] = "rejected" if decision == "reject" else "deferred"
        item["history"].append(entry)
        store.save(item)
        return {"id": item["id"], "status": item["status"]}
    if item.get('revision_kind') == 'model_card' and decided_by != 'person':
        raise Refusal('PERSON_CONFIRMS', 'A person accepts changed owner model metadata')
    if mode != "agent" and decided_by != "person":
        raise Refusal("PERSON_CONFIRMS", "a revision rewrites sections of an accepted note: a "
                                         "person accepts it")
    composed = compose_revision(store, item)
    path, text = composed["path"], composed["composed"]
    previous, merged = composed["previous"], composed["merged"]
    if guard is None:
        atomic_write_text(path, text)
    else:
        guard.write(path.relative_to(store.vault.root).as_posix(), text)
    _upsert(engine, path, index_call)
    item.update(status="accepted", accepted_to=item["revision_of"], merged=merged,
                previous_sections=previous)
    item["history"].append(entry)
    _save_decision(store, item, guard)
    return {"id": item["id"], "status": "accepted", "merged_into": item["revision_of"],
            "sections": merged}


def _move_file(vault: Vault, item: dict[str, Any], folder: Path) -> str:
    """Retain the original and copy its attachment; generated work stays hidden."""
    import shutil
    from .conversions import is_conversion
    source = _attachment_path(vault, item["file"])
    if not source.is_file():
        return item["file"]
    if item.get('clean_file') and not is_conversion(vault, item['clean_file']):
        from .conversions import migrate_confirmed
        migrated = migrate_confirmed(vault, item['file'], item['clean_file'], apply=True)
        item['clean_file'] = migrated['path']
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / source.name
    n = 2
    while target.exists():
        target = folder / f"{source.stem} ({n}){source.suffix}"
        n += 1
    shutil.copy2(source, target)
    item["file"] = target.relative_to(vault.root).as_posix()
    return item["file"]


def _upsert(engine: Engine | None, path: Path, index_call: Callable | None) -> None:
    if index_call is not None:
        index_call(lambda current: current.index.upsert(path))
    else:
        engine.index.upsert(path)


def _write_concept(vault: Vault, engine: Engine | None, item: dict[str, Any], concept_kind: str,
                   definition: str, aliases: list[str], related: list[str], *,
                   index_call: Callable | None = None, guard=None) -> str:
    """The Concept note itself: Usages is what the candidate already had
    (quoted, from evidence); Definition is the person's own words, just
    given at accept - the one section this module never drafts."""
    safe = notes.safe_name(item["name"])
    path = vault.root / "Concepts" / f"{safe}.md"
    if path.exists():
        raise TypeError(f"a concept note already exists at "
                        f"{path.relative_to(vault.root)}; accept as an alias there instead")
    fm: dict[str, Any] = {"type": "concept", "concept_kind": concept_kind, "status": "active"}
    if aliases:
        fm["aliases"] = list(aliases)
    if related:
        fm["related"] = list(related)
    usages = "\n".join(f"- {u['sentence']} ({u['source']})" for u in item.get("usages") or [])
    extra = list(((item.get("imported") or {}).get("sections") or {}).items())
    body = notes.compose(safe, [
        ("Definition", definition),
        ("Usages", usages or "None recorded."),
        ("Related", "\n".join(f"- [[{r}]]" for r in related) or ""), *extra])
    if item.get("imported_from"):
        fm.update(imported_from="V1", v1_path=item["imported_from"].get("path", ""),
                  evidence=[e["id"] for e in item.get("evidence") or []])
    path.parent.mkdir(parents=True, exist_ok=True)
    text = notes.render(fm, body)
    if guard is None:
        atomic_write_text(path, text)
    else:
        guard.write(path.relative_to(vault.root).as_posix(), text)
    _upsert(engine, path, index_call)
    return f"Concepts/{safe}.md"


def summary(item: dict[str, Any]) -> dict[str, Any]:
    """A row for a review list: enough to choose what to open."""
    row = {"id": item["id"], "kind": item["kind"], "status": item["status"],
           "sensitivity": item.get("sensitivity", "normal"),
           **({"from_v1": item["imported_from"]["path"]} if item.get("imported_from") else {})}
    if item["kind"] == "source":
        # `draft` names the draft's state ("ok", "needs_review", ... or "none"): `drafted` alone read
        # a draft that needs a person's review as no draft at all (F-R3-29, 2026-12-17).
        draft = (item.get("review") or {}).get("draft") or {}
        row.update(name=item["name"], topic=item.get("topic", ""),
                   source_kind=item.get("source_kind", ""),
                   reviewed=bool(item.get("review")),
                   drafted=draft.get("status") == "ok",
                   draft=str(draft.get("status") or "none"),
                   fit=((item.get("review") or {}).get("fit") or {}).get("recommendation", ""))
        # What was read and what deciding it does, from the capture's own record: without these a
        # list answered "what would deciding it do" by guessing (F-R3-29, 2026-12-17).
        quality = (item.get("intake") or {}).get("quality") or {}
        if isinstance(quality, dict) and quality.get("verdict"):
            row.update(captured=str(quality["verdict"]), captured_reason=str(quality.get("reason") or ""),
                       next=str(quality.get("next") or ""))
        if item.get("deep_read"):
            from .deep_read import progress
            read = progress(item)
            row["deep_read"] = f"{read['read']}/{read['chunks']}" + \
                (", earlier progress stale" if read["stale"] else "")
        for key in ("ref", "note", "requested_by", "failure", "batch", "processing"):
            if item.get(key):
                row[key] = item[key]
    elif item["kind"] == "concept":
        row.update(name=item.get("name", ""), sources=len(item.get("sources") or []),
                   usages=len(item.get("usages") or []))
    elif item["kind"] == "import":                 # V1's Applications and branch offerings
        row.update(name=item.get("name", ""), target=item.get("target", ""))
    elif item["kind"] == "topic":
        row.update(name=item.get("name", ""), what_belongs=item.get("what_belongs", ""),
                   examples=(item.get("members") or [])[:5],
                   coverage=item.get("coverage", {}), aliases=item.get("aliases", []),
                   **({"duplicate_of": item["duplicate_of"]} if item.get("duplicate_of") else {}))
    elif item["kind"] == "model_expectation":
        row.update(name=item.get("name", ""), source_item_id=item.get("source_item_id", ""),
                   source_evidence_id=item.get("source_evidence_id", ""))
    else:
        row.update(name=item.get("name", ""), source=item.get("source", ""),
                   locator=item.get("locator", ""),
                   quotes=len(item.get("quotes") or []) or (1 if item.get("source_quote") else 0))
    return row


def show(item: dict[str, Any]) -> dict[str, Any]:
    out = dict(item)
    if item["kind"] == "source":
        out["evidence_text"] = evidence_text(item)[:6000]
    return out


def note_exists(engine: Engine, name: str) -> bool:
    return engine.index.note_row(notes.safe_name(name)) is not None
