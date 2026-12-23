"""Authoritative, append-only work transactions; SQLite is disposable.

No reducer executes work. The runtime watermark is deliberately outside Git:
restoring an older vault cannot refund a reservation or resurrect an approval.
"""
from __future__ import annotations

from contextlib import contextmanager, closing
import copy
import hashlib
import json
import os
from pathlib import Path
import secrets
import sqlite3
import threading
from typing import Any, Callable

from .coordination import atomic_write_text, exclusive_file_lock
from .vault import now_iso


class WorkError(ValueError):
    """A work request cannot safely proceed."""


class WorkEffectUncertain(WorkError):
    """A delegated effect needs owner reconciliation before Work can retry."""

    code = "work_effect_uncertain"

    def __init__(self, effect: dict[str, Any]) -> None:
        self.effect_uncertainty = {"code": self.code, "state": "unresolved",
                                   "effect_uncertain": True, **dict(effect)}
        super().__init__("WORK_EFFECT_UNCERTAIN: delegated effect requires reconciliation")


_LOCKS: dict[str, threading.RLock] = {}
_LOCK_GUARD = threading.Lock()
_HELD = threading.local()


def canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False)


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


class WorkLedger:
    def __init__(self, vault: Any):
        self.vault = vault
        self.root = vault.librarian / "work"
        self.path = self.root / "events.jsonl"
        self.runtime = vault.librarian / "runtime" / "work"
        self.watermark = self.runtime / "watermark.json"
        self.index = vault.derived / "work.sqlite"
        self._signature = None
        self._snapshot_cache = None
        with _LOCK_GUARD:
            self._lock = _LOCKS.setdefault(str(vault.root.resolve()).casefold(), threading.RLock())

    @contextmanager
    def freeze(self):
        """Also held by vault_commit from staging through commit."""
        with self._lock:
            held = getattr(_HELD, "roots", set())
            key = str(self.path.resolve()).casefold()
            if key in held:
                yield
                return
            with exclusive_file_lock(self.vault.derived / "work-writer.lock"):
                _HELD.roots = held | {key}
                try:
                    yield
                finally:
                    _HELD.roots = held

    def _read(self) -> tuple[list[dict], dict, str]:
        """The longest valid prefix, its reduced state, and the integrity problem if any.

        Reads keep working on a damaged or rewound ledger (the problem travels with
        every read result); every mutation refuses until ``reconcile``."""
        raw = self.path.read_bytes() if self.path.exists() else b""
        rows, previous, tickets, requests = [], "", {}, {}
        problem, valid_bytes, offset = "", 0, 0
        lines = raw.split(b"\n")
        complete, tail = lines[:-1], lines[-1]
        for line in complete:
            try:
                row = json.loads(line)
                claimed = row.pop("sha256")
                if (row["sequence"] != len(rows) + 1 or row["previous"] != previous
                        or digest(row) != claimed or row["schema_version"] != 1):
                    raise ValueError("sequence or digest mismatch")
                row["sha256"] = claimed
                for event in row["events"]:
                    if event["type"] == "ticket":
                        tickets[event["ticket"]["id"]] = event["ticket"]
                    elif event["type"] == "request":
                        requests[event["key"]] = event
            except (ValueError, KeyError, TypeError, UnicodeError):
                problem = "WORK_LEDGER_INTEGRITY: invalid record; history retained; reconcile before mutation"
                break
            previous = claimed
            rows.append(row)
            offset += len(line) + 1
            valid_bytes = offset
        if not problem and tail:
            problem = "WORK_LEDGER_INTEGRITY: incomplete tail retained; reconcile before mutation"
        if not problem:
            if self.watermark.exists():
                try:
                    mark = json.loads(self.watermark.read_text(encoding="utf-8"))
                    seq = mark["sequence"]
                    if seq > len(rows) or (seq and rows[seq - 1]["sha256"] != mark["sha256"]):
                        problem = "WORK_LEDGER_REWOUND: reconcile external effects and authority before resuming"
                except (ValueError, KeyError, TypeError):
                    problem = "WORK_LEDGER_UNANCHORED: the runtime checkpoint is unreadable; reconcile"
            elif rows:
                problem = ("WORK_LEDGER_UNANCHORED: no runtime checkpoint for this history "
                           "(restored or copied vault); reconcile before mutation")
        self._valid_bytes = valid_bytes
        return rows, {"tickets": tickets, "requests": requests}, problem

    def read(self) -> dict:
        with self.freeze():
            rows, state, problem = self._snapshot()
            self._ensure_index(rows, state)
            return {**copy.deepcopy(state), "integrity": problem}

    @property
    def problem(self) -> str:
        with self.freeze():
            return self._snapshot()[2]

    def _snapshot(self):
        def stamp(path):
            stat = path.stat() if path.exists() else None
            return (stat.st_ino, stat.st_size, stat.st_mtime_ns) if stat else None
        signature = stamp(self.path), stamp(self.watermark)
        if signature != self._signature or self._snapshot_cache is None:
            self._snapshot_cache = self._read()
            self._signature = signature
        return self._snapshot_cache

    def _ensure_index(self, rows, state):
        try:
            self._index(rows, state)
        except sqlite3.DatabaseError:
            if self.index.is_symlink():
                raise WorkError("derived work index must not be a symlink")
            self.index.unlink(missing_ok=True)
            self._index(rows, state)

    def query(self, *, ticket_id: str = "", status: str = "", after: str = "", limit: int = 100) -> list[dict]:
        with self.freeze():
            rows, state, _ = self._snapshot()
            self._ensure_index(rows, state)
            if ticket_id:
                # Authority is always reduced from the log, never supplied by SQLite.
                value = state["tickets"].get(ticket_id)
                return [copy.deepcopy(value)] if value is not None else []
            with closing(sqlite3.connect(self.index)) as db:
                values = db.execute("SELECT value FROM tickets WHERE (?='' OR id=?) "
                    "AND (?='' OR status=?) AND id>? ORDER BY id LIMIT ?",
                    (ticket_id, ticket_id, status, status, after, max(1, min(limit, 101)))).fetchall()
            decoded = [json.loads(value[0]) for value in values]
            if any(canonical(value) != canonical(state["tickets"].get(value.get("id"))) for value in decoded):
                raise WorkError("WORK_INDEX_INTEGRITY: rebuild the disposable work index")
            return decoded

    def transact(self, namespace: str, request_key: str, arguments: dict,
                 change: Callable[[dict], tuple[dict, list[dict]]], *,
                 return_created: bool = False) -> dict | tuple[dict, bool]:
        """Durably commit state and deduplication together, before any side effect."""
        if not request_key or len(request_key) > 200:
            raise WorkError("a nonempty request_key of at most 200 characters is required")
        key = digest([namespace, request_key])
        fingerprint = digest(arguments)
        with self.freeze():
            rows, state, problem = self._read()
            if problem:
                raise WorkError(problem)
            old = state["requests"].get(key)
            if old:
                if old["arguments_sha256"] != fingerprint:
                    raise WorkError("WORK_REQUEST_CONFLICT: request key was used with different arguments")
                result = copy.deepcopy(old["result"])
                return (result, False) if return_created else result
            result, events = change(copy.deepcopy(state))
            events.append({"type": "request", "key": key, "arguments_sha256": fingerprint,
                           "result": result})
            row = {"schema_version": 1, "sequence": len(rows) + 1,
                   "transaction_id": secrets.token_hex(16), "at": now_iso(),
                   "previous": rows[-1]["sha256"] if rows else "", "events": events}
            row["sha256"] = digest(row)
            self._ignore_runtime()
            self.root.mkdir(parents=True, exist_ok=True)
            with self.path.open("ab") as handle:
                handle.write((canonical(row) + "\n").encode("utf-8"))
                handle.flush()
                os.fsync(handle.fileno())
            atomic_write_text(self.watermark, canonical({"sequence": row["sequence"],
                                                        "sha256": row["sha256"]}))
            # Cache failure never undoes a committed transaction. Read/retry replays it.
            result = copy.deepcopy(result)
            return (result, True) if return_created else result

    def reconcile(self, by: str, reason: str) -> dict:
        """Make a damaged, rewound or unanchored ledger writable again, visibly.

        A damaged suffix is moved byte for byte to ``work/quarantine/`` and the file is
        cut back to its valid prefix. After a rewind or an unknown checkpoint, nothing in
        the surviving history may reactivate authority: approvals are withdrawn and
        unfinished tickets become blocked, so each needs a fresh decision. The
        reconciliation is itself a ledger transaction, then the checkpoint is re-anchored."""
        with self.freeze():
            rows, state, problem = self._read()
            if not problem:
                return {"reconciled": False, "detail": "the ledger is intact"}
            raw = self.path.read_bytes() if self.path.exists() else b""
            quarantined = ""
            damaged = raw[self._valid_bytes:]
            if damaged:
                folder = self.root / "quarantine"
                folder.mkdir(parents=True, exist_ok=True)
                name = now_iso().replace(":", "") + "-" + hashlib.sha256(damaged).hexdigest()[:16] + ".bin"
                (folder / name).write_bytes(damaged)
                atomic_write_text(self.path, raw[:self._valid_bytes].decode("utf-8"))
                quarantined = (folder / name).relative_to(self.vault.root).as_posix()
            prior = None
            if self.watermark.exists():
                try:
                    prior = json.loads(self.watermark.read_text(encoding="utf-8"))
                except ValueError:
                    prior = {"unreadable": True}
            withdrawn = []
            events: list[dict] = []
            # Only a cut that loses nothing the checkpoint acknowledged keeps authority.
            anchored = (problem.startswith("WORK_LEDGER_INTEGRITY") and isinstance(prior, dict)
                        and isinstance(prior.get("sequence"), int) and prior["sequence"] <= len(rows)
                        and (prior["sequence"] == 0 or
                             rows[prior["sequence"] - 1]["sha256"] == prior.get("sha256")))
            if not anchored:
                for ticket in state["tickets"].values():
                    if ticket["status"] in {"completed", "cancelled", "failed"}:
                        continue
                    if ticket.get("approval") or ticket["status"] in {"queued", "running", "validating",
                                                                       "planning", "awaiting_approval"}:
                        ticket = copy.deepcopy(ticket)
                        ticket.update(status="blocked", approval=None, intent_key=None,
                                      reason="ledger reconciled after " + problem.split(":")[0] +
                                             "; review and approve again")
                        ticket["version"] += 1
                        ticket["updated_at"] = now_iso()
                        events.append({"type": "ticket", "ticket": ticket})
                        withdrawn.append(ticket["id"])
            events.append({"type": "ledger_reconciled", "problem": problem, "by": by, "reason": reason[:500],
                           "quarantined": quarantined, "prior_checkpoint": prior,
                           "valid_sequence": len(rows), "withdrawn": withdrawn})
            row = {"schema_version": 1, "sequence": len(rows) + 1,
                   "transaction_id": secrets.token_hex(16), "at": now_iso(),
                   "previous": rows[-1]["sha256"] if rows else "", "events": events}
            row["sha256"] = digest(row)
            self._ignore_runtime()
            self.root.mkdir(parents=True, exist_ok=True)
            with self.path.open("ab") as handle:
                handle.write((canonical(row) + "\n").encode("utf-8"))
                handle.flush()
                os.fsync(handle.fileno())
            atomic_write_text(self.watermark, canonical({"sequence": row["sequence"], "sha256": row["sha256"]}))
            self._snapshot_cache = None
            return {"reconciled": True, "problem": problem, "quarantined": quarantined,
                    "withdrawn": withdrawn, "sequence": row["sequence"]}

    def _ignore_runtime(self) -> None:
        path = self.vault.librarian / ".gitignore"
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        required = ["/runtime/", "/derived/", "/work/private/", "/work/worktrees/"]
        missing = [p for p in required if p not in text.splitlines()]
        if missing:
            atomic_write_text(path, text.rstrip("\n") + "\n" + "\n".join(missing) + "\n")

    def _index(self, rows: list[dict], state: dict) -> None:
        if self.index.is_symlink():
            raise WorkError("derived work index must not be a symlink")
        self.index.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.index)) as db, db:
            columns = [row[1] for row in db.execute("PRAGMA table_info(tickets)")]
            if columns and columns != ["id", "status", "value"]:
                db.execute("DROP TABLE tickets")
                db.execute("DROP TABLE IF EXISTS metadata")
            db.execute("CREATE TABLE IF NOT EXISTS tickets(id TEXT PRIMARY KEY, status TEXT NOT NULL, value TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY, value TEXT)")
            tip = rows[-1]["sha256"] if rows else ""
            old = db.execute("SELECT value FROM metadata WHERE key='tip'").fetchone()
            if old and old[0] == tip:
                return
            db.execute("DELETE FROM tickets")
            db.executemany("INSERT INTO tickets VALUES (?, ?, ?)",
                           [(k, v["status"], canonical(v)) for k, v in state["tickets"].items()])
            db.execute("INSERT OR REPLACE INTO metadata VALUES ('tip', ?)", (tip,))

    def events(self, ticket_id: str = "", after: int = 0, limit: int = 100) -> dict:
        with self.freeze():
            rows, _, problem = self._snapshot()
            selected = []
            cursor = min(len(rows), max(0, after))
            for row in rows:
                if row["sequence"] <= cursor:
                    continue
                cursor = row["sequence"]
                events = [e for e in row["events"] if e["type"] != "request" and
                          (not ticket_id or e.get("ticket_id", e.get("ticket", {}).get("id")) == ticket_id)]
                if events:
                    selected.append({"sequence": cursor, "at": row["at"], "events": events})
                if len(selected) >= max(1, min(limit, 200)):
                    break
            return copy.deepcopy({"events": selected, "cursor": cursor,
                                  **({"integrity": problem} if problem else {})})
