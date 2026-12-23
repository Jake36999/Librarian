"""What the agent was actually sent: a bounded, redacted, joinable delivery trace.

A tool result passes through four stages before the model sees it: the
result the tool returned (`original`), what the projection left of it (`projected`), what the
conversation view makes of it later (`history`) and what the provider request finally carries
(`outgoing`). Each stage is recorded with its size, a keyed fingerprint, the span of the
original that is visible, what was left out and a reason code, against a stable call identity:

    turn_id  - made when the turn starts, before any session exists
    call_id  - turn_id + ordinal of the tool call in the turn
    attempt  - how many times this provider call id has been run in the turn (retry, recovery)

Rows go to ``.librarian/runtime/delivery-trace-YYYYMMDD.jsonl`` (never a ``usage-*`` file, so no
spend or call count reads it). A row written before a session existed keeps ``session: ""``;
a ``join`` row records the session when it appears, so nothing is backdated and a reader
joins by turn.

The trace holds names, counts, codes and keyed fingerprints only: never an argument value, a
result body, an error detail or an exception message. Every write is optional: a failure to
write changes nothing a caller can see, and no decision about spend or permission reads this.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any

FILE_PREFIX = "delivery-trace-"
_TRANSPORT_TRACE: ContextVar[Any] = ContextVar("delivery_transport_trace", default=None)


def observe_transport(outcome: str, attempt: int, body: bytes | None) -> None:
    observer = _TRANSPORT_TRACE.get()
    if observer is not None:
        try:
            observer(outcome, attempt, body or b"")
        except Exception:                                       # noqa: BLE001 - diagnostics only
            pass
OUTCOMES = frozenset({"ok", "error", "refused", "not_run", "missing"})
_LOCK = threading.Lock()
_PROCESS_KEY = secrets.token_bytes(32)          # arguments in diagnostics, outside any Loop


def fingerprint(key: bytes, data: str) -> str:
    """A keyed fingerprint: equal inputs match within one key, and reveal nothing outside it."""
    return hmac.new(key, data.encode("utf-8", "replace"), hashlib.sha256).hexdigest()[:16]


# -- redaction ---------------------------------------------------------------------------------

_FRAME = re.compile(r'^\s+File "|^\s+\^+\s*$|^Traceback \(most recent call last\):|^\s*$')
_CHAIN = re.compile(r"^(During handling of the above exception|The above exception was)")
_EXC_LINE = re.compile(r"^((?:[A-Za-z_][\w.]*\.)?[A-Za-z_]\w*(?:Error|Exception|Warning|Exit|Interrupt|"
                       r"Refusal|Failure)?)(: (.*))?$")


def redact_arguments(arguments: Any, key: bytes = _PROCESS_KEY) -> str:
    """Argument names, types and sizes with a keyed fingerprint: enough to tell two calls
    apart and to find one again, never a value."""
    if not isinstance(arguments, dict):
        text = json.dumps(arguments, default=str, ensure_ascii=False)
        return f"<{type(arguments).__name__} {len(text)} chars fp={fingerprint(key, text)}>"
    parts = []
    for name in sorted(arguments, key=str):
        value = arguments[name]
        text = value if isinstance(value, str) else json.dumps(value, default=str,
                                                               ensure_ascii=False)
        parts.append(f"{fingerprint(key, str(name))}=<{type(value).__name__} {len(text)} chars "
                     f"fp={fingerprint(key, text)}>")
    return "{" + ", ".join(parts) + "}"


def redact_traceback(text: str, key: bytes = _PROCESS_KEY) -> str:
    """A traceback with every exception message replaced by its length and fingerprint.

    Frames (file, line, source) stay: they are the library's own code and are the point. The
    `Type: message` lines are where tool input ends up (`KeyError: 'secret'`, a path, a quoted
    value), so only the type survives.
    """
    out: list[str] = []
    for line in text.splitlines():
        if _FRAME.match(line) or _CHAIN.match(line) or line.startswith("    "):
            # An indented line is a frame's source line or a caret marker; one of those can
            # still quote a literal, which is code, not input.
            out.append(line)
            continue
        match = _EXC_LINE.match(line)
        if match:
            message = match.group(3)
            out.append(match.group(1) if message is None else
                       f"{match.group(1)}: <message {len(message)} chars fp={fingerprint(key, message)}>")
        else:       # a continuation of a multi-line message
            out.append(f"<message line {len(line)} chars fp={fingerprint(key, line)}>")
    return "\n".join(out)


# -- the recorder ------------------------------------------------------------------------------

def _folder(vault: Any):
    from .usage_log import UsageLog
    return UsageLog(vault).folder()


def write_row(vault: Any, row: dict[str, Any]) -> bool:
    """Append one row. Never raises: the trace is diagnostics, not a dependency."""
    try:
        folder = _folder(vault)
        folder.mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone.utc)
        line = {"ts": now.isoformat(timespec="seconds"), **row}
        data = json.dumps(line, separators=(",", ":"), ensure_ascii=False) + "\n"
        with _LOCK, open(folder / f"{FILE_PREFIX}{now.strftime('%Y%m%d')}.jsonl", "a",
                         encoding="utf-8") as handle:
            handle.write(data)
        return True
    except Exception:                         # noqa: BLE001 - optional diagnostics
        return False


class DeliveryTrace:
    """One Loop's trace bookkeeping. Holds no authority: it only observes and writes."""

    def __init__(self, vault: Any):
        self.vault = vault
        self.key = secrets.token_bytes(16)
        self.key_id = hashlib.sha256(self.key).hexdigest()[:6]
        self.turn_id = ""
        self.session_known = ""                 # the session last joined to the current turn
        self._ordinal = 0
        self._attempts: dict[tuple[str, str], int] = {}
        self._calls: dict[str, dict[str, Any]] = {}      # call_id -> {turn_id, tool, attempt, ...}
        self._history_seen: set[tuple[str, str]] = set()
        self._outgoing_seen: dict[str, tuple[str, bool]] = {}
        self.failed_writes = 0
        self._pending: list[tuple[str, str]] = []       # proposed in this step, not yet begun

    # -- helpers -----------------------------------------------------------------------------
    def fp(self, text: str) -> str:
        return fingerprint(self.key, text)

    @contextmanager
    def track_transport(self, messages: list[dict[str, Any]]):
        invocation_id = secrets.token_hex(12)
        request_sequence = 0
        prepared = [(m.get("tool_call_id"), m.get("content"), m.get("_delivery_call_id"))
                    for m in messages if m.get("role") == "tool"]

        def record(outcome: str, attempt: int, body: bytes) -> None:
            nonlocal request_sequence
            if outcome == "rendered":
                request_sequence += 1
            text = body.decode("utf-8")
            row = {"t": "transport", "stage": "transport", "turn_id": self.turn_id,
                   "invocation_id": invocation_id, "attempt": attempt, "request_sequence": request_sequence,
                   "outcome": outcome, "prepared_call_ids": [call for _, _, call in prepared if call],
                   "wire_bytes": len(body), "wire_fp": self.fp(text)}
            if outcome == "attempted" and prepared and text:
                wire = self._wire_results(json.loads(text))
                results = self._attribute_wire(prepared, wire)
                row["wire_attribution"] = results
                row["wire_calls"] = [result for result in results if result["outcome"] == "exact"]
            self._write(row)

        token = _TRANSPORT_TRACE.set(record)
        try:
            yield
        finally:
            _TRANSPORT_TRACE.reset(token)

    @staticmethod
    def _wire_results(body: Any) -> list[tuple[str, str]] | None:
        """Extract exact results in renderer order from OpenAI and Anthropic bodies."""
        results = []
        if not isinstance(body, dict) or not isinstance(body.get("messages"), list):
            return None
        for message in body["messages"]:
            if not isinstance(message, dict):
                return None
            if message.get("role") == "tool":
                results.append((message.get("tool_call_id"), message.get("content")))
            elif message.get("role") == "user" and isinstance(message.get("content"), list):
                results.extend((block.get("tool_use_id"), block.get("content"))
                               for block in message["content"] if isinstance(block, dict)
                               and block.get("type") == "tool_result")
        return results

    def _attribute_wire(self, prepared, wire):
        results = []
        exact_indices = []
        claimed = set()
        if wire is not None:
            claimed = {i for i, pair in enumerate(wire) if wire.count(pair) == 1
                       and sum((pid, value) == pair for pid, value, _ in prepared) == 1}
        for index, (provider_id, content, call) in enumerate(prepared):
            if not call:
                continue
            row = {"call_id": call, "outcome": "unsupported"}
            if wire is not None:
                matches = [i for i, pair in enumerate(wire) if pair == (provider_id, content)]
                same_id = [pair for i, pair in enumerate(wire) if i not in claimed and pair[0] == provider_id]
                copies = sum((pid, value) == (provider_id, content) for pid, value, _ in prepared)
                id_count = sum(pid == provider_id for pid, _, _ in prepared)
                if len(matches) == copies == 1 and isinstance(content, str):
                    exact_indices.append((index, matches[0], row))
                    row.update(outcome="exact", chars=len(content), fp=self.fp(content))
                elif matches or (same_id and (id_count > 1 or len(same_id) > 1)):
                    row["outcome"] = "ambiguous"
                elif same_id:
                    row["outcome"] = "transformed"
                else:
                    row["outcome"] = "omitted"
            results.append(row)
        for index, wire_index, row in exact_indices:
            if any((other < index) != (position < wire_index)
                   for other, position, _ in exact_indices if other != index):
                row["reordered"] = True
        return results

    def _write(self, row: dict[str, Any]) -> None:
        try:
            if not write_row(self.vault, {"key_id": self.key_id, **row}):
                self.failed_writes += 1
        except Exception:                     # noqa: BLE001
            self.failed_writes += 1

    # -- turn and session identity -----------------------------------------------------------
    def begin_turn(self, turn_id: str, session: str, *, retry: bool = False) -> None:
        try:
            self.turn_id, self.session_known, self._ordinal = turn_id, "", 0
            self._write({"t": "turn", "turn_id": turn_id, "session": session or "",
                         "retry": bool(retry)})
            if session:
                self.join(session)
        except Exception:                     # noqa: BLE001
            pass

    def join(self, session: str) -> None:
        """A session appeared (or changed) during the turn. Earlier rows stay as written."""
        try:
            if session and session != self.session_known and self.turn_id:
                self.session_known = session
                self._write({"t": "join", "turn_id": self.turn_id, "session": session})
        except Exception:                     # noqa: BLE001
            pass

    # -- one call ----------------------------------------------------------------------------
    def expect(self, calls: Any) -> None:
        """The calls the model proposed in one step: each must begin or be named not_run."""
        try:
            self._pending = [(str(c.id), str(c.name)) for c in calls]
        except Exception:                     # noqa: BLE001
            self._pending = []

    def not_run_pending(self, reason: str) -> None:
        pending, self._pending = self._pending, []
        for provider_id, tool in pending:
            self.not_run(provider_id, tool, reason)

    def begin_call(self, provider_call_id: str, tool: str, arguments: Any, *,
                   recovery: bool = False) -> dict[str, Any]:
        """Register a call about to run: its stable id and attempt number."""
        state: dict[str, Any] = {"call_id": "", "attempt": 0, "stages": {}}
        pending = (str(provider_call_id), str(tool))
        if pending in self._pending:
            self._pending.remove(pending)
        try:
            self._ordinal += 1
            attempt = self._attempts.get((self.turn_id, provider_call_id), 0) + 1
            self._attempts[(self.turn_id, provider_call_id)] = attempt
            call_id = f"{self.turn_id}:c{self._ordinal}"
            text = json.dumps(arguments, default=str, ensure_ascii=False, sort_keys=True)
            from .registry import REGISTRY
            state.update(call_id=call_id, attempt=attempt, turn_id=self.turn_id,
                         tool=tool if tool in REGISTRY else "unknown_tool",
                         provider_call_id=self.fp(str(provider_call_id)), recovery=recovery,
                         args={"keys": sorted(self.fp(str(k)) for k in arguments)[:32]
                               if isinstance(arguments, dict) else [],
                               "chars": len(text), "fp": self.fp(text)},
                         done=False)
            self._calls[call_id] = state
        except Exception:                     # noqa: BLE001
            pass
        return state

    def stage(self, state: dict[str, Any], name: str, value: Any, *, kind: str,
              visible: list[int] | None = None, omissions: list[str] | None = None,
              reason: str = "") -> None:
        """Record one stage of a call from the value that stage actually produced."""
        try:
            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False,
                                                                   default=str)
            entry: dict[str, Any] = {"chars": len(text), "fp": self.fp(text), "kind": kind}
            if visible is not None:
                entry["visible"] = visible
            if omissions:
                entry["omissions"] = omissions
            if reason:
                entry["reason"] = reason
            state["stages"][name] = entry
        except Exception:                     # noqa: BLE001
            pass

    def finish_call(self, state: dict[str, Any], result: Any = None, *, outcome: str = "",
                    reason: str = "") -> None:
        """One outcome row per attempted call. `result` gives the outcome and its code."""
        try:
            if not state.get("call_id") or state.get("done"):
                return
            code = ""
            if isinstance(result, dict):
                if "refused" in result:
                    outcome = "refused"
                    code = "PERMISSION_DENIED" if result.get("refused") == "PERMISSION_DENIED" else "refusal"
                elif "error" in result or result.get("is_error"):
                    outcome = "error"
                    value = result.get("error")
                    code = value if isinstance(value, str) and value in {
                        "failed", "invalid_arguments", "result_too_large", "operation_completion_uncertain",
                    } else "tool_error"
                else:
                    outcome = outcome or "ok"
            outcome = outcome if outcome in OUTCOMES else "missing"
            state["done"] = True
            row = {"t": "call", "turn_id": state["turn_id"], "call_id": state["call_id"],
                   "attempt": state["attempt"], "provider_call_id": state["provider_call_id"],
                   "tool": state["tool"], "session": self.session_known, "outcome": outcome,
                   "args": state["args"], "stages": state["stages"]}
            if code:
                row["code"] = code
            if reason:
                row["reason"] = reason
            if state.get("recovery"):
                row["recovery"] = True
            self._write(row)
        except Exception:                     # noqa: BLE001
            pass

    def sweep(self, reason: str) -> None:
        """Every call that began but never got an outcome gets an explicit missing one."""
        try:
            self.not_run_pending(reason)
            for state in list(self._calls.values()):
                if state.get("turn_id") == self.turn_id and not state.get("done"):
                    self.finish_call(state, None, outcome="missing", reason=reason)
        except Exception:                     # noqa: BLE001
            pass

    def not_run(self, provider_call_id: str, tool: str, reason: str) -> None:
        """A call the model proposed that was never started (cancel, stop): an explicit outcome."""
        try:
            state = self.begin_call(provider_call_id, tool, {})
            self.finish_call(state, None, outcome="not_run", reason=reason)
        except Exception:                     # noqa: BLE001
            pass

    # -- later stages ------------------------------------------------------------------------
    def history(self, call_id: str | None, before: int, after: int, kind: str) -> None:
        try:
            if not call_id or (call_id, kind) in self._history_seen:
                return
            self._history_seen.add((call_id, kind))
            self._write({"t": "history", "turn_id": self.turn_id, "call_id": call_id,
                         "stage": "history", "chars_before": before, "chars_after": after,
                         "kind": kind})
        except Exception:                     # noqa: BLE001
            pass

    def outgoing(self, step: int, sent_ids: dict[str, str], dropped_ids: set[str]) -> None:
        """Record the fitted invocation input. Transport delivery is a separate boundary."""
        try:
            for call_id, content in sent_ids.items():
                fp = self.fp(content)
                if call_id in self._calls and self._outgoing_seen.get(call_id) != (fp, True):
                    self._outgoing_seen[call_id] = (fp, True)
                    self._write({"t": "outgoing", "turn_id": self.turn_id, "call_id": call_id,
                                 "stage": "outgoing", "step": step, "chars": len(content), "fp": fp, "boundary": "prepared",
                                 "present": True})
            for call_id in dropped_ids:
                if call_id in self._calls and self._outgoing_seen.get(call_id) != ("", False):
                    self._outgoing_seen[call_id] = ("", False)
                    self._write({"t": "outgoing", "turn_id": self.turn_id, "call_id": call_id,
                                 "stage": "outgoing", "step": step, "chars": 0,
                                 "present": False, "boundary": "prepared", "reason": "context_round_trimmed"})
        except Exception:                     # noqa: BLE001
            pass


# -- reading -----------------------------------------------------------------------------------

def read_trace(vault: Any, *, session: str = "", turn_id: str = "", days: int = 31
               ) -> list[dict[str, Any]]:
    """Trace rows with their session resolved by joining on the turn.

    `session` on a row stays as written (never backdated); `joined_session` is what a `join`
    row says for that turn, whenever it was written. Filter by either session or turn.
    """
    from datetime import timedelta
    rows: list[dict[str, Any]] = []
    try:
        folder = _folder(vault)
        oldest = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y%m%d")
        for path in sorted(folder.glob(f"{FILE_PREFIX}*.jsonl")):
            if path.stem.removeprefix(FILE_PREFIX) < oldest:
                continue
            for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    row = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    rows.append(row)
    except Exception:                         # noqa: BLE001
        return []
    joined: dict[str, str] = {}
    for row in rows:
        if row.get("t") == "join" and row.get("turn_id"):
            joined[row["turn_id"]] = row.get("session", "")
        elif row.get("t") == "turn" and row.get("session"):
            joined.setdefault(row["turn_id"], row["session"])
    out = []
    for row in rows:
        tid = row.get("turn_id", "")
        resolved = row.get("session") or joined.get(tid, "")
        if session and resolved != session:
            continue
        if turn_id and tid != turn_id:
            continue
        if row.get("t") == "outgoing" and "boundary" not in row:
            row = {**row, "boundary": "legacy_unverified"}
        out.append({**row, "joined_session": resolved})
    return out
