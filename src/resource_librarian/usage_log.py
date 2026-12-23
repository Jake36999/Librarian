"""A durable, compact record of every model call's usage and spend reservations.

The Core's InvocationRuntime emits a bounded trace row per call: role, task, models,
outcome, elapsed time and normalised token usage. It never carries prompts, source text
or hidden reasoning. This writes the useful part of each row to
``.librarian/runtime/usage-YYYYMMDD.jsonl`` and tracks atomic cross-process pre-flight
reservations in ``.librarian/runtime/budget-reservations.jsonl``.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import secrets
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

_WRITE = threading.Lock()
_CACHE_LOCK = threading.Lock()
_LOCK_TIMEOUT = 10.0
_EPS = 1e-12

# Per-vault incremental byte-offset cache for ``usage-*.jsonl`` so callers holding
# ``_spend_lock`` do not re-parse full historical ledgers twice per check.
# Maps resolved runtime folder str -> {"cleanup_prices": tuple|None, "files": {path_str: (offset, spent, unpriced)}}
_USAGE_SCAN_CACHE: dict[str, dict[str, Any]] = {}


class BudgetCeilingError(ValueError):
    """Raised when a pre-flight spend reservation would reach or exceed ``[budget] ceiling_usd``."""


class UnpricedModelError(ValueError):
    """Raised when a paid call has no usable input and output price card."""


def vault_spend_key(vault: Any) -> str:
    """Stable per-vault identifier used to tag entries in shared media/TTS ledgers."""
    root = getattr(vault, "root", vault)
    return hashlib.sha256(str(Path(root).resolve()).casefold().encode("utf-8")).hexdigest()[:16]


def reservation_ledger_path(vault: Any) -> Path:
    return vault.librarian / "runtime" / "budget-reservations.jsonl"


@contextlib.contextmanager
def _spend_lock(vault: Any):
    from .coordination import exclusive_file_lock

    lock_path = reservation_ledger_path(vault).with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with _WRITE:
        with exclusive_file_lock(lock_path, timeout=_LOCK_TIMEOUT):
            yield


def _finite_nonneg(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite non-negative number")
    out = float(value)
    if not math.isfinite(out) or out < 0.0:
        raise ValueError(f"{name} must be a finite non-negative number")
    return out


def _read_reservation_entries(vault: Any) -> list[dict[str, Any]]:
    path = reservation_ledger_path(vault)
    if not path.is_file():
        return []
    entries: list[dict[str, Any]] = []
    for text in path.read_text(encoding="utf-8").splitlines():
        if not text.strip():
            continue
        try:
            row = json.loads(text)
        except ValueError:
            continue
        if isinstance(row, dict):
            entries.append(row)
    return entries


def _reservation_totals_unlocked(vault: Any) -> tuple[float, float]:
    """Return ``(open_reserved_usd, unknown_liability_usd)`` from ``budget-reservations.jsonl``."""
    reserved: dict[str, float] = {}
    settled: dict[str, float] = {}
    receipt_costs: dict[str, float] = {}
    missing_costs: dict[str, float] = {}
    released: set[str] = set()
    for row in _read_reservation_entries(vault):
        kind = row.get("type")
        rid = str(row.get("id") or "")
        if not rid:
            continue
        if kind == "reserve":
            reserved[rid] = float(row.get("amount") or 0.0)
        elif kind == "settle" and rid not in settled and rid not in released:
            settled[rid] = float(row.get("liability_usd") or 0.0)
            if row.get("accounted_actual") and row.get("outcome") == "charged":
                missing_costs[rid] = float(row.get("actual_usd") or 0.0)
        elif kind == "release" and rid not in settled:
            released.add(rid)
        elif kind == "reconcile" and rid in reserved:
            settled[rid] = 0.0
            missing_costs[rid] = float(row["liability_usd"])
    open_reserved = sum(amt for rid, amt in reserved.items() if rid not in settled and rid not in released)
    if missing_costs:
        _scan_usage_totals_unlocked(vault, receipt_costs=receipt_costs)
    unknown_liability = sum(settled.values()) + sum(
        max(0.0, amount - receipt_costs.get(rid, 0.0)) for rid, amount in missing_costs.items()
    )
    return round(open_reserved, 8), round(unknown_liability, 8)


class ReservationDurabilityUncertain(OSError):
    """A reservation transition may already be present; reconcile by ID."""

    code = "reservation_durability_uncertain"

    def __init__(self, reservation_id: str, transition: str) -> None:
        self.reservation_id = reservation_id
        self.transition = transition
        super().__init__(f"budget {transition} for {reservation_id} is unconfirmed; reconcile before retrying")


class ReservationTransitionConflict(ValueError):
    """The requested transition contradicts the authoritative ledger."""

    code = "reservation_transition_conflict"

    def __init__(self, reservation_id: str, requested: str, recorded: str) -> None:
        self.reservation_id = reservation_id
        self.transition = requested
        self.recorded_transition = recorded
        super().__init__(f"budget {requested} conflicts with recorded {recorded} for {reservation_id}")


class DispatchAlreadyClaimed(ReservationTransitionConflict):
    """Another caller owns this attempt's one permitted provider dispatch."""


class DispatchClaimAcquisitionUncertain(OSError):
    """The acquisition error itself could not carry its non-owner state."""

    code = "dispatch_claim_acquisition_uncertain"

    def __init__(self, reservation_id: str, cause: BaseException) -> None:
        self.reservation_id = reservation_id
        self.transition = "dispatch"
        self.dispatch_claim_attempted = True
        self.dispatch_claim_acquired = None
        super().__init__(f"dispatch claim for {reservation_id} is unconfirmed: {type(cause).__name__}")


def dispatch_claim_not_acquired(exc: BaseException) -> bool:
    """Whether this caller lacks positive authority to mutate a reservation after claim.

    Once the shared claim owner has been entered, any raised acquisition error means the
    caller did not receive a positive ownership result. The durable row may be absent,
    visible-but-unconfirmed, or owned by another live caller. Consumers must not release,
    settle or finish that reservation from generic failure cleanup. Errors before the
    claim owner is called retain their existing pre-dispatch release behavior.
    """
    acquired = getattr(exc, "dispatch_claim_acquired", None)
    return (isinstance(exc, DispatchAlreadyClaimed) or acquired is False
            or (getattr(exc, "dispatch_claim_attempted", False) is True and acquired is not True))


def _reservation_history(vault: Any, rid: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    reserve = terminal = None
    for row in _read_reservation_entries(vault):
        if row.get("id") == rid:
            if row.get("type") == "reserve":
                reserve = row
            elif row.get("type") in {"settle", "release", "reconcile"}:
                terminal = row
    return reserve, terminal


def _dispatch_record(rows: list[dict[str, Any]], rid: str) -> dict[str, Any] | None:
    return next((row for row in reversed(rows)
                 if row.get("id") == rid and row.get("type") == "dispatch"), None)


def _dispatch_owner(rows: list[dict[str, Any]], rid: str) -> dict[str, Any] | None:
    dispatch = None
    for row in rows:
        if row.get("id") != rid:
            continue
        if row.get("type") in {"settle", "release", "reconcile"}:
            return None
        if row.get("type") == "dispatch":
            dispatch = row
    return dispatch


def _dispatch_active(vault: Any, rows: list[dict[str, Any]], rid: str) -> bool:
    from .operation_liveness import dispatch_is_active
    return _dispatch_owner(rows, rid) is not None and dispatch_is_active(
        rows, vault_spend_key(vault), rid)


def _confirm_matching_transition(vault: Any, entry: dict[str, Any], recorded: dict[str, Any]) -> None:
    ignored = {"ts", "why"}
    current = {key: value for key, value in entry.items() if key not in ignored}
    previous = {key: value for key, value in recorded.items() if key not in ignored}
    if current != previous:
        raise ReservationTransitionConflict(entry["id"], entry["type"], recorded["type"])
    _confirm_reservation_unlocked(vault, entry["id"], entry["type"])


class ReservationAlreadyExists(BudgetCeilingError):
    """An existing attempt must be reconciled or reused before another dispatch."""

    code = "reservation_already_exists"
    transition = "reserve"

    def __init__(self, reservation_id: str, *, matched_refs: Sequence[str] = ()) -> None:
        self.reservation_id = reservation_id
        self.matched_refs = tuple(str(value) for value in matched_refs if value)
        self.effect_uncertain = True
        self.retryable = False
        super().__init__(f"budget attempt already has reservation {reservation_id}; reconcile before retrying")


def _confirm_reservation_unlocked(vault: Any, rid: str, transition: str) -> None:
    # A prior writer may have flushed this row and then failed to sync it.
    try:
        with open(reservation_ledger_path(vault), "r+b") as handle:
            os.fsync(handle.fileno())
    except OSError as exc:
        raise ReservationDurabilityUncertain(rid, transition) from exc


def _append_reservation_unlocked(vault: Any, entry: dict[str, Any]) -> None:
    path = reservation_ledger_path(vault)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(entry, separators=(",", ":")) + "\n"
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        raise ReservationDurabilityUncertain(entry["id"], entry["type"]) from exc


def _ceiling_value(vault: Any, ceiling_usd: float | None = None) -> float | None:
    raw = ceiling_usd if ceiling_usd is not None else vault.setting("budget", "ceiling_usd")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = float(raw)
        if math.isfinite(val):
            return val
    return None


def _cleanup_prices(vault: Any) -> tuple[float, float] | None:
    pin = vault.setting("budget", "cleanup_usd_per_mtok_in")
    pout = vault.setting("budget", "cleanup_usd_per_mtok_out")
    if (
        isinstance(pin, (int, float))
        and not isinstance(pin, bool)
        and isinstance(pout, (int, float))
        and not isinstance(pout, bool)
        and math.isfinite(float(pin))
        and math.isfinite(float(pout))
        and float(pin) >= 0.0
        and float(pout) >= 0.0
    ):
        return float(pin), float(pout)
    return None


def _scan_usage_totals_unlocked(
    vault: Any, *, receipt_costs: dict[str, float] | None = None,
) -> tuple[float, int]:
    """Incrementally scan ``usage-*.jsonl`` for ``(spent_usd, unpriced_calls)``."""
    folder = UsageLog(vault).folder()
    if not folder.is_dir():
        return 0.0, 0
    cleanup = _cleanup_prices(vault)
    cache_key = str(folder.resolve())
    paths = sorted(folder.glob("usage-*.jsonl"))

    with _CACHE_LOCK:
        entry = _USAGE_SCAN_CACHE.get(cache_key)
        if entry is None or entry.get("cleanup") != cleanup:
            entry = {"cleanup": cleanup, "files": {}}
            _USAGE_SCAN_CACHE[cache_key] = entry
        files_cache: dict[str, list[Any]] = entry["files"]

        present = {str(p.resolve()) for p in paths}
        for stale_key in [k for k in files_cache if k not in present]:
            del files_cache[stale_key]

        total_spent = 0.0
        total_unpriced = 0
        for path in paths:
            pkey = str(path.resolve())
            try:
                size = path.stat().st_size
            except OSError:
                continue
            state = files_cache.get(pkey)
            if state is None or size < int(state[0]):
                state = [0, 0.0, 0, {}]
                files_cache[pkey] = state
            offset = int(state[0])
            if size > offset:
                try:
                    with open(path, "rb") as handle:
                        handle.seek(offset)
                        chunk = handle.read(size - offset)
                except OSError:
                    chunk = b""
                complete = chunk.rfind(b"\n") + 1
                # If file ends without trailing newline and wasn't modified concurrently, still inspect tail
                # only when caller just wrote an atomic line (complete covers newline-terminated lines).
                if complete > 0:
                    fspent = float(state[1])
                    funpriced = int(state[2])
                    for text in chunk[:complete].decode("utf-8", "replace").splitlines():
                        if not text.strip():
                            continue
                        try:
                            line = json.loads(text)
                        except ValueError:
                            continue
                        if not isinstance(line, dict):
                            continue
                        usd = line.get("usd")
                        if isinstance(usd, (int, float)) and not isinstance(usd, bool):
                            fspent += float(usd)
                            receipt = line.get("receipt")
                            if isinstance(receipt, dict) and isinstance(receipt.get("reservation_id"), str):
                                rid = receipt["reservation_id"]
                                state[3][rid] = max(state[3].get(rid, 0.0), float(usd))
                        elif line.get("role") == "cleanup" and cleanup is not None:
                            fspent += (
                                (line.get("in") or 0) * cleanup[0]
                                + (line.get("out") or 0) * cleanup[1]
                            ) / 1e6
                        elif line.get("in"):
                            funpriced += 1
                    state[0] = offset + complete
                    state[1] = fspent
                    state[2] = funpriced
            total_spent += float(state[1])
            total_unpriced += int(state[2])
            if receipt_costs is not None:
                for rid, amount in state[3].items():
                    receipt_costs[rid] = max(receipt_costs.get(rid, 0.0), amount)
        return total_spent, total_unpriced


def _spent_usd_unlocked(vault: Any) -> float:
    spent, _ = _scan_usage_totals_unlocked(vault)
    return spent


def _catalog_rate_card(model: str) -> tuple[float, float] | None:
    """Resolve ``(usd_per_mtok_in, usd_per_mtok_out)`` from live model metadata."""
    clean = str(model or "").strip()
    if not clean:
        return None
    if ":" in clean and clean.split(":", 1)[0].lower() in ("deepinfra", "openai", "anthropic"):
        clean = clean.split(":", 1)[1].strip()

    from . import deepinfra_api

    live = deepinfra_api.cached_model_pricing(clean)
    if live is not None:
        return _extract_rate_pair(live)
    return None


def _extract_rate_pair(rate_card: dict[str, Any] | None) -> tuple[float, float] | None:
    if not isinstance(rate_card, dict):
        return None
    pin = rate_card.get(
        "usd_per_mtok_in",
        rate_card.get("input_per_1m", rate_card.get("price_input_per_1m")),
    )
    pout = rate_card.get(
        "usd_per_mtok_out",
        rate_card.get("output_per_1m", rate_card.get("price_output_per_1m")),
    )
    if (
        isinstance(pin, (int, float))
        and not isinstance(pin, bool)
        and isinstance(pout, (int, float))
        and not isinstance(pout, bool)
        and math.isfinite(float(pin))
        and math.isfinite(float(pout))
        and float(pin) >= 0.0
        and float(pout) >= 0.0
    ):
        return float(pin), float(pout)
    return None


def estimate_call_usd(
    vault: Any,
    *,
    role: str = "",
    model: str = "",
    input_chars: int = 0,
    tool_chars: int = 0,
    max_tokens: int = 0,
    rate_card: dict[str, Any] | None = None,
    provider: str = "",
    attempts: int = 1,
) -> float:
    """Reserve input/output volume at a known price; refuse unpriced paid calls."""
    in_chars = _finite_nonneg(input_chars, "input_chars")
    tool_size = _finite_nonneg(tool_chars, "tool_chars")
    output_tokens = _finite_nonneg(max_tokens, "max_tokens")
    attempts_value = _finite_nonneg(attempts, "attempts")
    call_attempts = int(attempts_value)
    if call_attempts < 1 or attempts_value != call_attempts:
        raise ValueError("attempts must be at least one")

    provider_name = str(provider or "").casefold().replace("_", "-")
    is_deepinfra = provider_name in {"deepinfra", "preset-deepinfra"}
    pair = _extract_rate_pair(rate_card)
    if pair is None:
        pair = _catalog_rate_card(model)
    if pair is None and role == "cleanup" and vault is not None and not is_deepinfra:
        pair = _cleanup_prices(vault)

    if pair is None:
        route = f" on {provider}" if provider else ""
        raise UnpricedModelError(
            f"cannot reserve a paid call for {model or 'unknown model'}{route}: "
            "a complete current input/output price is unavailable"
        )

    # One token per three characters errs high for text. Tool definitions receive
    # an additional 25% allowance because JSON schemas can tokenize densely.
    from .token_estimate import CHARS_PER_TOKEN, text_tokens, with_tool_headroom
    input_tokens = text_tokens(in_chars)
    tool_tokens = with_tool_headroom(math.ceil(tool_size / CHARS_PER_TOKEN))
    total_input_tokens = input_tokens + tool_tokens
    unrounded = (
        total_input_tokens * pair[0] + output_tokens * pair[1]
    ) * call_attempts / 1_000_000.0
    # Round up to a ledger precision of $0.00000001; never round a reservation down.
    return math.ceil(unrounded * 100_000_000) / 100_000_000


def _external_ledgers_unlocked(vault: Any, *, strict: bool = True) -> dict[str, Any]:
    """Read per-vault committed spend from shared ``media-spend.jsonl`` and ``tts-spend.jsonl``.

    ``strict`` (paid-call gates) raises when a ledger cannot be read. Status readers pass
    ``strict=False`` and get the readable totals plus ``unreadable``: a status page reports a
    broken ledger instead of failing with it, and still shows the ceiling as reached."""
    # N2 (2026-12-09): a ledger that does not exist yet is $0 (`_entries` returns []), but one
    # that cannot be read or parsed fails closed - it was counted as $0, so a corrupt or locked
    # ledger let paid calls through the library ceiling.
    # N3: rows with no vault tag count here as they do against every vault's media/TTS cap
    # (`committed(..., vault=)`), instead of against no library's ceiling.
    from . import media_router, tts

    totals: dict[str, Any] = {"unreadable": [], "untagged_usd": 0.0}
    for label, ledger in (("media", media_router), ("tts", tts)):
        try:
            with ledger._ledger():
                entries = ledger._entries()
                totals[label] = round(ledger.committed(entries, vault=vault), 8)
                # Shown, not subtracted: rows from before ledgers carried a library tag.
                totals["untagged_usd"] = round(totals["untagged_usd"] + ledger.committed(
                    [e for e in entries if not e.get("vault")]), 8)
        except Exception as exc:                                   # noqa: BLE001
            if strict:
                raise BudgetCeilingError(
                    f"the {label} spend ledger could not be read ({type(exc).__name__}: "
                    f"{str(exc)[:160]}); paid calls stop until it is repaired") from exc
            totals[label] = 0.0
            totals["unreadable"].append(f"{label}: {type(exc).__name__}: {str(exc)[:120]}")
    return totals


def _committed_total_unlocked(vault: Any) -> float:
    spent = _spent_usd_unlocked(vault)
    open_reserved, unknown_liability = _reservation_totals_unlocked(vault)
    external = _external_ledgers_unlocked(vault)
    return round(spent + open_reserved + unknown_liability + external["media"] + external["tts"], 8)


@contextlib.contextmanager
def external_budget_guard(vault: Any, estimate_usd: float, *, kind: str = "media"):
    """Enforce ``[budget] ceiling_usd`` around shared media/TTS ledger reservations without ABBA lock inversion."""
    if vault is None:
        yield
        return
    estimate = _finite_nonneg(estimate_usd, "estimate_usd")
    with _spend_lock(vault):
        ceiling = _ceiling_value(vault)
        if ceiling is not None:
            committed = _committed_total_unlocked(vault)
            if committed >= ceiling - _EPS or committed + estimate > ceiling + _EPS:
                raise BudgetCeilingError(
                    f"the library's budget ceiling (${ceiling:.4f}) would be exceeded "
                    f"by {kind} (committed=${committed:.4f}, estimate=${estimate:.4f}); "
                    "raise [budget] ceiling_usd to continue"
                )
        yield


def reserve_budget(
    vault: Any,
    *,
    estimate_usd: float,
    role: str,
    task: str,
    model: str = "",
    host: str = "",
    ceiling_usd: float | None = None,
    ref: str = "",
    ref_aliases: Sequence[str] = (),
    allow_confirmed_no_charge_retry: bool = False,
    allow_authorized_charged_retry: bool = False,
) -> dict[str, Any]:
    """Atomically reserve ``estimate_usd`` against ``[budget] ceiling_usd`` under cross-process lock.

    ``ref`` names the caller's own record of the call (``work:<ticket>:<attempt>``), so a person's
    reconciliation of an interrupted call can close this reservation (F-R3-18).
    Reuse is opt-in: callers may permit a new attempt after a confirmed no-charge result, or
    after a separately authorized charged retry. Open and unknown outcomes remain blockers."""
    estimate = _finite_nonneg(estimate_usd, "estimate_usd")
    ref = str(ref)[:200] if ref else ""
    aliases = tuple(dict.fromkeys(str(value)[:200] for value in ref_aliases if str(value)))
    with _spend_lock(vault):
        if ref or aliases:
            requested_refs = {value.casefold() for value in (ref, *aliases) if value}
            rows = _read_reservation_entries(vault)
            terminals = {
                str(row.get("id") or ""): row for row in rows
                if row.get("type") in {"settle", "release", "reconcile"}
            }
            for row in rows:
                if row.get("type") != "reserve":
                    continue
                prior_refs = {str(row.get("ref") or "").casefold()}
                prior_aliases = row.get("ref_aliases")
                if isinstance(prior_aliases, (list, tuple)):
                    prior_refs.update(str(value).casefold() for value in prior_aliases)
                matched_refs = requested_refs & prior_refs
                if not matched_refs:
                    continue
                terminal = terminals.get(str(row.get("id") or ""))
                no_charge = bool(
                    terminal and (
                        terminal.get("type") == "release"
                        or terminal.get("type") == "reconcile"
                        and terminal.get("disposition") == "not_sent"
                    )
                )
                charged = bool(
                    terminal and (
                        terminal.get("type") == "settle"
                        and terminal.get("outcome") == "charged"
                        or terminal.get("type") == "reconcile"
                        and terminal.get("disposition") == "charged"
                    )
                )
                if no_charge and allow_confirmed_no_charge_retry:
                    continue
                if charged and allow_authorized_charged_retry:
                    continue
                raise ReservationAlreadyExists(
                    str(row["id"]), matched_refs=tuple(sorted(matched_refs)))
        ceiling = _ceiling_value(vault, ceiling_usd)
        spent = _spent_usd_unlocked(vault)
        open_reserved, unknown_liability = _reservation_totals_unlocked(vault)
        external = _external_ledgers_unlocked(vault)
        committed = spent + open_reserved + unknown_liability + external["media"] + external["tts"]
        if ceiling is not None:
            if committed >= ceiling - _EPS or committed + estimate > ceiling + _EPS:
                raise BudgetCeilingError(
                    f"the library's budget ceiling (${ceiling:.4f}) would be exceeded "
                    f"(committed=${committed:.4f}, estimate=${estimate:.4f}); raise [budget] ceiling_usd to continue"
                )
        rid = secrets.token_hex(8)
        _append_reservation_unlocked(
            vault,
            {
                "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "type": "reserve",
                "id": rid,
                "amount": round(estimate, 8),
                "role": role,
                "task": task,
                "model": model,
                "host": host,
                **({"ref": ref} if ref else {}),
                **({"ref_aliases": list(aliases)} if aliases else {}),
            },
        )
        return {
            "id": rid,
            "estimate_usd": round(estimate, 8),
            "committed_before_usd": round(committed, 8),
            "ceiling_usd": ceiling,
        }


def _settle_budget(
    vault: Any,
    rid: str,
    *,
    actual_usd: float | None = None,
    outcome: str = "charged",
    request_id: str = "",
    liability_usd: float | None = None,
    accounted_actual: bool = False,
) -> bool:
    """Close a spend reservation once. ``charged`` with ``actual_usd`` clears liability (that cost
    is in the usage log, recorded by the caller with the same value). ``charged`` with no actual
    cost keeps the reserved estimate as liability: the provider charged an amount the usage log
    does not hold, so releasing it as $0 would let spend slip past the ceiling (N1, 2026-12-09).
    Any other outcome (e.g. ``unknown``) also retains the reserved liability."""
    if not rid:
        return False
    actual = _finite_nonneg(actual_usd, "actual_usd") if actual_usd is not None else None
    with _spend_lock(vault):
        reserve, terminal = _reservation_history(vault, rid)
        if reserve is None:
            raise ReservationTransitionConflict(rid, "settle", "missing")
        reserved_amt = float(reserve.get("amount") or 0.0)
        liability = 0.0 if outcome == "charged" and actual is not None else reserved_amt
        if liability_usd is not None:
            # A person confirmed a cost the usage log does not hold: it stays committed.
            liability = _finite_nonneg(liability_usd, "liability_usd")
        entry: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "type": "settle",
            "id": rid,
            "outcome": outcome,
            "liability_usd": round(liability, 8),
        }
        if actual is not None:
            entry["actual_usd"] = round(actual, 8)
        if accounted_actual and actual is not None and outcome == "charged":
            # Preserve the charge if the corresponding optional usage receipt is absent.
            entry["accounted_actual"] = True
        if request_id and request_id != "unavailable":
            entry["request_id"] = request_id
        if terminal is not None:
            _confirm_matching_transition(vault, entry, terminal)
            return False
        _append_reservation_unlocked(vault, entry)
        return True


def _finish_budget_dispatch(vault: Any, rid: str, *, terminal_confirmed: bool) -> None:
    if not rid:
        return
    from .operation_liveness import finish_preserving_error, forget_current
    try:
        finish_preserving_error(lambda: mark_budget_dispatch_finished(vault, rid))
    finally:
        if terminal_confirmed:
            forget_current(vault_spend_key(vault), rid)


def settle_budget(
    vault: Any,
    rid: str,
    *,
    actual_usd: float | None = None,
    outcome: str = "charged",
    request_id: str = "",
    liability_usd: float | None = None,
    accounted_actual: bool = False,
) -> bool:
    """Persist the financial result, then close the matching dispatch lifecycle."""
    confirmed = False
    try:
        result = _settle_budget(
            vault, rid, actual_usd=actual_usd, outcome=outcome, request_id=request_id,
            liability_usd=liability_usd, accounted_actual=accounted_actual,
        )
        confirmed = True
        return result
    finally:
        _finish_budget_dispatch(vault, rid, terminal_confirmed=confirmed)


def _mark_budget_dispatched_once(vault: Any, rid: str) -> bool:
    """Durably claim dispatch immediately before entering a paid provider call.

    Administrative recovery and this claim serialize on the same spend owner. Whichever
    transition wins prevents the other from authorizing a conflicting effect.
    """
    from .operation_liveness import current_owner, remember_finished, remember_started

    with _spend_lock(vault):
        rows = _read_reservation_entries(vault)
        reserve, terminal = _reservation_history(vault, rid)
        if reserve is None:
            raise ReservationTransitionConflict(rid, "dispatch", "missing")
        if terminal is not None:
            raise ReservationTransitionConflict(rid, "dispatch", str(terminal.get("type")))
        if any(row.get("id") == rid and row.get("type") == "reconcile_note" for row in rows):
            raise ReservationTransitionConflict(rid, "dispatch", "reconciliation already recorded")
        prior = _dispatch_owner(rows, rid)
        if prior is not None:
            owner = current_owner()
            if (int(prior.get("pid") or -1) == owner["pid"]
                    and prior.get("process_start") == owner.get("process_start")):
                try:
                    _confirm_reservation_unlocked(vault, rid, "dispatch")
                except ReservationDurabilityUncertain as exc:
                    # The existing row belongs to the first caller. A failed readback
                    # confirmation does not transfer its reservation to this claimant.
                    exc.dispatch_claim_acquired = False
                    raise
                raise DispatchAlreadyClaimed(rid, "dispatch", "already claimed by this process")
            raise DispatchAlreadyClaimed(rid, "dispatch", "already claimed")
        owner = current_owner()
        try:
            _append_reservation_unlocked(vault, {
                "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "type": "dispatch", "id": rid, **owner,
            })
        except BaseException:
            # The write may be visible despite a failed flush. This call has not yet
            # entered the provider, so same-Core recovery can safely close the window.
            remember_finished(vault_spend_key(vault), rid, owner)
            raise
        scope = vault_spend_key(vault)
        try:
            remember_started(scope, rid, owner)
        except BaseException as exc:
            # The durable claim is ours, but the provider callback has not run because
            # this function has not returned. Preserve that fact for same-Core recovery
            # without writing a provider-completion event or clearing financial liability.
            try:
                remember_finished(scope, rid, owner)
            except BaseException as finish_error:
                try:
                    exc.add_note(f"local dispatch completion bookkeeping also failed: "
                                 f"{type(finish_error).__name__}")
                except BaseException:
                    pass
            raise
        return True


def mark_budget_dispatched(vault: Any, rid: str) -> bool:
    """Return a positive claim only after durable ownership and local bookkeeping.

    Every exception from lock acquisition, ledger read, duplicate confirmation, claim
    persistence or local owner registration carries the same tri-state contract:
    ``True`` is returned only for a complete acquisition; ``False`` means refused; and
    ``None`` means acquisition may have had a visible effect but was not confirmed. The
    latter two states do not authorize caller cleanup against the reservation.
    """
    try:
        return _mark_budget_dispatched_once(vault, rid)
    except BaseException as exc:
        try:
            exc.dispatch_claim_attempted = True
            if not hasattr(exc, "dispatch_claim_acquired"):
                exc.dispatch_claim_acquired = None
        except BaseException as annotation_error:
            raise DispatchClaimAcquisitionUncertain(rid, annotation_error) from exc
        raise


def mark_budget_dispatch_finished(vault: Any, rid: str) -> bool:
    """Record provider return after the financial owner commits or hands off its outcome."""
    from .operation_liveness import current_owner, finish_current, remember_finished

    scope = vault_spend_key(vault)
    owner = current_owner()
    finish_current(scope, rid, owner)
    with _spend_lock(vault):
        rows = _read_reservation_entries(vault)
        latest = next((row for row in reversed(rows) if row.get("id") == rid
                       and row.get("type") in {"dispatch", "dispatch_finished"}), None)
        if latest is not None and latest.get("type") == "dispatch_finished":
            return False
        dispatch = _dispatch_record(rows, rid)
        if dispatch is None:
            return False
        if (int(dispatch.get("pid") or -1) != owner["pid"]
                or dispatch.get("process_start") != owner.get("process_start")):
            raise ReservationTransitionConflict(rid, "dispatch_finished", "not the owner")
        remember_finished(scope, rid, dispatch)
        _append_reservation_unlocked(vault, {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "type": "dispatch_finished", "id": rid,
        })
        return True


def run_budget_dispatch(vault: Any, rid: str, operation):
    """Acquire the unique durable dispatch claim and run the provider callback.

    The marker remains owned until settle_budget or release_budget confirms a terminal
    financial transition, or records a failed transition for same-process recovery.
    """
    if mark_budget_dispatched(vault, rid) is not True:
        raise DispatchAlreadyClaimed(rid, "dispatch", "claim not acquired")
    return operation()


def open_reservation_for(vault: Any, ref: str) -> str:
    """The id of the still-open reservation tagged ``ref`` (case ignored), or ``""``."""
    if not ref:
        return ""
    want = str(ref).casefold()
    with _spend_lock(vault):
        found, closed = "", set()
        for row in _read_reservation_entries(vault):
            if row.get("type") in ("settle", "release", "reconcile"):
                closed.add(row.get("id"))
            elif row.get("type") == "reserve" and str(row.get("ref") or "").casefold() == want:
                found = str(row.get("id") or "")
        return "" if found in closed else found


def reservation_id_for_work_ref(vault: Any, ref: str) -> str:
    """Return the unique durable reservation bound to a Work attempt reference.

    The reservation identifier is generated independently from the Work reference. Keep
    that distinction explicit when validating person reconciliation evidence.
    """
    if not ref:
        return ""
    want = str(ref).casefold()
    with _spend_lock(vault):
        ids = {str(row.get("id") or "") for row in _read_reservation_entries(vault)
               if row.get("type") == "reserve"
               and str(row.get("ref") or "").casefold() == want}
    ids.discard("")
    if len(ids) > 1:
        raise BudgetCeilingError("multiple reservations match the Work attempt")
    return next(iter(ids), "")


def _release_budget(vault: Any, rid: str, *, why: str = "") -> bool:
    """Release a reservation when the request certainly did not reach or charge the provider."""
    if not rid:
        return False
    with _spend_lock(vault):
        reserve, terminal = _reservation_history(vault, rid)
        if reserve is None:
            raise ReservationTransitionConflict(rid, "release", "missing")
        entry: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "type": "release",
            "id": rid,
        }
        if why:
            entry["why"] = str(why)[:200]
        if terminal is not None:
            _confirm_matching_transition(vault, entry, terminal)
            return False
        _append_reservation_unlocked(vault, entry)
        return True


def release_budget(vault: Any, rid: str, *, why: str = "") -> bool:
    """Persist a confirmed no-charge release and then close dispatch ownership."""
    confirmed = False
    try:
        result = _release_budget(vault, rid, why=why)
        confirmed = True
        return result
    finally:
        _finish_budget_dispatch(vault, rid, terminal_confirmed=confirmed)


def reconcile_work_reservation(vault: Any, ref: str, disposition: str, cost: float) -> None:
    """Apply an already authorized Work decision to the stable attempt reference."""
    amount = round(_finite_nonneg(cost, "cost_usd"), 8)
    if disposition not in {"not_sent", "settled"} or (disposition == "not_sent" and amount):
        raise ValueError("invalid Work budget reconciliation")
    with _spend_lock(vault):
        rows = _read_reservation_entries(vault)
        ids = {row["id"] for row in rows if row.get("type") == "reserve"
               and str(row.get("ref") or "").casefold() == ref.casefold()}
        if not ids:
            return  # Per-ticket accounting can exist without a Core reservation.
        if len(ids) != 1:
            raise BudgetCeilingError("multiple reservations match the Work attempt")
        rid = ids.pop()
        if _dispatch_active(vault, rows, rid):
            raise ReservationTransitionConflict(rid, "reconcile", "provider operation is active")
        terminal = next((row for row in reversed(rows) if row.get("id") == rid
                         and row.get("type") in {"settle", "release", "reconcile"}), None)
        if terminal and terminal.get("outcome") != "unknown":
            kind = terminal["type"]
            compatible = (
                (kind == "reconcile" and terminal.get("disposition") == disposition
                 and terminal.get("liability_usd") == amount)
                or (kind == "release" and disposition == "not_sent")
                or (kind == "settle" and disposition == "settled"
                    and terminal.get("actual_usd") == amount)
            )
            if not compatible:
                raise ReservationTransitionConflict(rid, "reconcile", kind)
            _confirm_reservation_unlocked(vault, rid, kind)
            from .operation_liveness import forget_current
            forget_current(vault_spend_key(vault), rid)
            return
        _append_reservation_unlocked(vault, {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "type": "reconcile",
            "id": rid,
            "disposition": disposition,
            "liability_usd": amount,
        })
        from .operation_liveness import forget_current
        forget_current(vault_spend_key(vault), rid)


def reconcile_budget(vault: Any, rid: str, disposition: str, cost: float | None, *,
                     evidence: str, authorized_by: str) -> bool:
    """Durably record a person's evidence-backed outcome for one direct Core reservation.

    ``unknown`` is an observation only: it adds durable evidence and leaves the original
    reservation or unknown liability open. A later person decision may resolve it. Work
    references remain owned by WorkService and are refused here.
    """
    if disposition not in {"charged", "not_sent", "unknown"}:
        raise ValueError("financial disposition must be charged, not_sent or unknown")
    clean_evidence = str(evidence or "").strip()
    actor = str(authorized_by or "").strip()
    if not clean_evidence or len(clean_evidence) > 4000 or not actor:
        raise ValueError("person evidence and an authorization identity are required")
    amount = (_finite_nonneg(cost, "cost_usd") if disposition == "charged" else
              0.0 if disposition == "not_sent" else None)
    evidence_hash = hashlib.sha256(clean_evidence.encode("utf-8")).hexdigest()
    identity = hashlib.sha256(json.dumps(
        [rid, disposition, amount, evidence_hash], separators=(",", ":"),
    ).encode("utf-8")).hexdigest()
    with _spend_lock(vault):
        rows = _read_reservation_entries(vault)
        reserve, terminal = _reservation_history(vault, rid)
        if reserve is None:
            raise ReservationTransitionConflict(rid, "reconcile", "missing")
        if str(reserve.get("ref") or "").casefold().startswith("work:"):
            raise ReservationTransitionConflict(rid, "reconcile", "Work-owned")
        if _dispatch_active(vault, rows, rid):
            raise ReservationTransitionConflict(rid, "reconcile", "provider operation is active")
        prior_observation = next((row for row in reversed(rows)
                                  if row.get("type") == "reconcile_note"
                                  and row.get("id") == rid
                                  and row.get("reconciliation_id") == identity), None)
        if disposition == "unknown" and prior_observation is not None:
            _confirm_reservation_unlocked(vault, rid, "reconcile_note")
            return False
        if terminal is not None and terminal.get("type") == "reconcile":
            if (terminal.get("disposition") == disposition
                    and terminal.get("cost_usd") == amount
                    and terminal.get("reconciliation_id") == identity):
                _confirm_reservation_unlocked(vault, rid, "reconcile")
                if disposition != "unknown":
                    from .operation_liveness import forget_current
                    forget_current(vault_spend_key(vault), rid)
                return False
            raise ReservationTransitionConflict(rid, "reconcile", "reconciled")
        if terminal is not None:
            from .financial_outcomes import terminal_outcome
            prior, prior_cost = terminal_outcome(terminal, "actual_usd")
            if prior != "unknown" and (prior != disposition or
                    (prior == "charged" and round(float(prior_cost), 8) != round(float(amount), 8))):
                raise ReservationTransitionConflict(rid, "reconcile", str(terminal.get("type")))
            _confirm_reservation_unlocked(vault, rid, str(terminal.get("type") or "reconcile"))
        row = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "type": "reconcile_note" if disposition == "unknown" else "reconcile",
            "id": rid,
            "disposition": disposition,
            "liability_usd": (float(reserve.get("amount") or 0.0) if disposition == "unknown"
                              else amount),
            "evidence": clean_evidence,
            "evidence_sha256": evidence_hash,
            "authorized_by": actor,
            "reconciliation_id": identity,
        }
        if amount is not None:
            row["cost_usd"] = amount
        _append_reservation_unlocked(vault, row)
        if disposition != "unknown":
            from .operation_liveness import forget_current
            forget_current(vault_spend_key(vault), rid)
        return True


def committed_usd(vault: Any) -> float:
    """Spent dollars plus open reservations and retained unknown-outcome liabilities across all ledgers."""
    with _spend_lock(vault):
        spent = _spent_usd_unlocked(vault)
        open_reserved, unknown_liability = _reservation_totals_unlocked(vault)
        external = _external_ledgers_unlocked(vault)
        return round(spent + open_reserved + unknown_liability + external["media"] + external["tts"], 8)


# A provider failure of these kinds happens before the request is accepted: nothing was sent
# that could be charged (the runtime releases the reservation for the same set).
_NOT_SENT_FAILURES = frozenset({"credentials", "route_configuration", "local_environment",
                                "provider_rejected", "provider_rate_limited"})


def _runtime_receipt(row: dict[str, Any], line: dict[str, Any]) -> dict[str, Any]:
    """The receipt for an InvocationRuntime row (the chat loop, work tickets, agents)."""
    plan = row.get("plan") or {}
    result = row.get("result") or {}
    route = plan.get("route") or {}
    outcome = str(result.get("outcome") or "")
    category = str((result.get("failure") or {}).get("category") or "")
    if outcome in ("completed", "tool_calls"):
        delivery = "delivered"
    elif category in _NOT_SENT_FAILURES:
        delivery = "not_sent"
    else:
        delivery = "unknown"
    reservation = row.get("reservation") or {}
    tokens = sum(v for v in (line.get("in"), line.get("out")) if isinstance(v, int))
    failure = result.get("failure") if isinstance(result.get("failure"), dict) else {}
    error = ({"category": category, "retryable": failure.get("retryable"),
              "detail": failure.get("message", "")} if category else None)
    if outcome == "cancelled" and not error:
        error = {"category": "cancelled", "retryable": False}
    task = str((plan.get("scope") or {}).get("task_kind") or "")
    review = ("returned" if delivery == "delivered" else "no_verdict") if task == "review" else ""
    return invocation_receipt(
        owner="work_service" if line.get("work_ticket_id") else "invocation_runtime",
        outcome=outcome, delivery=delivery, session=line.get("session", ""),
        attempt=line.get("attempt_id", ""),
        route_fingerprint=route.get("endpoint_fingerprint", ""),
        reservation_id=reservation.get("id", ""), cost_unit="tokens",
        cost_quantity=tokens if line.get("in") is not None else None,
        estimated_usd=reservation.get("estimate_usd"), actual_usd=line.get("usd"),
        request_id=line.get("request_id", ""), parent=line.get("work_ticket_id", ""),
        cancelled=outcome == "cancelled", error=error, review_outcome=review)


MAX_OFFER_NAMES = 80


def _bounded_offer(trace: Any, result: dict[str, Any]) -> dict[str, Any]:
    """The capability-offer trace kept with a usage row (contract 2): which
    tools were offered and why others were not, and which the model then
    called - so "why could the model not reach X" is answerable after the fact. Bounded: names
    and counts only, never arguments or results."""
    if not isinstance(trace, dict) or not trace:
        return {}
    offered = [str(n) for n in (trace.get("offered") or [])][:MAX_OFFER_NAMES]
    out: dict[str, Any] = {
        "bundle_id": str(trace.get("bundle_id") or ""),
        "offered": offered,
        "offered_count": int(trace.get("offered_count") or len(offered)),
        "omitted_count": int(trace.get("omitted_count") or 0),
        "omitted_by_reason": {str(k): int(v) for k, v in
                              dict(trace.get("omitted_by_reason") or {}).items()},
    }
    for key in ("fallback", "external_omitted"):
        if trace.get(key):
            out[key] = trace[key]
    if trace.get("external_offered"):
        out["external_offered"] = [str(n) for n in trace["external_offered"]][:16]
    called = [str(c.get("name") or "") for c in (result.get("tool_calls") or [])
              if isinstance(c, dict)]
    if called:
        out["called"] = called[:32]
        offered_set = set(offered)
        if len(offered) == out["offered_count"]:
            outside = [name for name in called if name not in offered_set]
            if outside:
                out["called_not_offered"] = outside
    return out


CALL_STATES = frozenset({"ok", "error", "refused"})


def record_call_results(vault: Any, session: str, calls: list[dict[str, Any]]) -> None:
    """The callable/result states of the tool calls one offered reply made (contract 2).

    Written after the loop ran the calls, to ``offer-results-*.jsonl`` beside the usage log
    (never a ``usage-*`` file, so no spend or call count reads it). ``callable`` is whether the
    Core admitted the call; ``result`` is ``ok``, ``error`` or ``refused`` with the rule code.
    Bounded: tool names and codes only, never arguments or results."""
    wanted = str(session or "").strip()
    rows = []
    for call in calls[:32]:
        state = str(call.get("result") or "")
        if state not in CALL_STATES:
            continue
        row = {"tool": str(call.get("tool") or "")[:120], "callable": state != "refused",
               "result": state}
        for key in ("turn_id", "call_id"):        # Joinable without a session
            if call.get(key):
                row[key] = str(call[key])[:80]
        if call.get("refused"):
            row["refused"] = str(call["refused"])[:80]
        rows.append(row)
    # A blank session no longer drops the batch: the rows carry turn_id/call_id, and the delivery
    # trace joins the session when one appears. Old readers match on `session` and skip it.
    if not rows or (not wanted and not any(r.get("turn_id") for r in rows)):
        return
    try:
        folder = UsageLog(vault).folder()
        folder.mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone.utc)
        line = {"ts": now.isoformat(timespec="seconds"), "session": wanted[:160], "calls": rows}
        with open(folder / f"offer-results-{now.strftime('%Y%m%d')}.jsonl", "a",
                  encoding="utf-8") as handle:
            handle.write(json.dumps(line, separators=(",", ":")) + chr(10))
    except Exception:                    # noqa: BLE001 - diagnostics never break a turn
        pass


def _joined_turns(folder: Path, wanted: str, oldest: str) -> set[str]:
    """Turns whose delivery trace says they belong to `wanted` (a session that opened mid-turn)."""
    from .delivery_trace import FILE_PREFIX
    turns: set[str] = set()
    for path in sorted(folder.glob(f"{FILE_PREFIX}*.jsonl")):
        if path.stem.removeprefix(FILE_PREFIX) < oldest:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for raw in text.splitlines():
            try:
                line = json.loads(raw)
            except ValueError:
                continue
            if isinstance(line, dict) and line.get("t") in ("join", "turn") \
                    and line.get("session") == wanted and line.get("turn_id"):
                turns.add(str(line["turn_id"]))
    return turns


def _call_results(folder: Path, wanted: str, oldest: str) -> list[list[dict[str, Any]]]:
    batches: list[list[dict[str, Any]]] = []
    joined = _joined_turns(folder, wanted, oldest)
    for path in sorted(folder.glob("offer-results-*.jsonl")):
        if path.stem.removeprefix("offer-results-") < oldest:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for raw in text.splitlines():
            try:
                line = json.loads(raw)
            except ValueError:
                continue
            if isinstance(line, dict) and (line.get("session") == wanted or (
                    not line.get("session") and any(
                        c.get("turn_id") in joined for c in line.get("calls") or []
                        if isinstance(c, dict)))):
                batches.append([c for c in line.get("calls") or [] if isinstance(c, dict)])
    return batches


def _attach_results(rows: list[dict[str, Any]], batches: list[list[dict[str, Any]]]) -> None:
    """Pair each offered reply's called tools with the recorded call states, in order. A reply
    whose run stopped early (cancel, stall) gets the states it has; a state whose tool name
    does not match the next called name is left out rather than guessed."""
    queue = [call for batch in batches for call in batch]
    for row in rows:
        results = []
        for name in row["offer"].get("called") or []:
            if not queue or queue[0].get("tool") != name:
                break
            results.append(queue.pop(0))
        if results:
            row["offer"] = {**row["offer"], "results": results}


def offer_history(vault: Any, session: str, *, limit: int = 20, days: int = 31) -> dict[str, Any]:
    """The most recent capability offers made to one chat thread, newest last (contract 2)."""
    wanted = str(session or "").strip()
    out: dict[str, Any] = {"session": wanted, "offers": [], "window_days": days}
    folder = UsageLog(vault).folder()
    if not wanted or not folder.is_dir():
        return out
    oldest = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y%m%d")
    rows: list[dict[str, Any]] = []
    for path in sorted(folder.glob("usage-*.jsonl")):
        if path.stem.removeprefix("usage-") < oldest:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for raw in text.splitlines():
            try:
                line = json.loads(raw)
            except ValueError:
                continue
            if isinstance(line, dict) and line.get("session") == wanted and line.get("offer"):
                rows.append({"ts": line.get("ts"), "role": line.get("role"),
                             "model": line.get("model"), "outcome": line.get("outcome"),
                             "offer": line["offer"]})
    _attach_results(rows, _call_results(folder, wanted, oldest))
    out["offers"] = rows[-max(1, min(int(limit), 200)):]
    return out


class UsageLog:
    def __init__(self, vault: Any):
        self.vault = vault
        self._lock = threading.Lock()
        self._read: dict[str, int] = {}          # usage file -> bytes already counted
        self._spent = 0.0

    def spent(self) -> float:
        """Dollars spent, as `spent_usd` counts them, reading only what was appended since the last
        call: cheap enough to check before every model call (M5), whoever wrote the line."""
        price_in = self.vault.setting("budget", "cleanup_usd_per_mtok_in")
        price_out = self.vault.setting("budget", "cleanup_usd_per_mtok_out")
        priced = isinstance(price_in, (int, float)) and isinstance(price_out, (int, float))
        with self._lock:
            for path in sorted(self.folder().glob("usage-*.jsonl")):
                key, size = str(path), path.stat().st_size
                start = self._read.get(key, 0)
                if size <= start:
                    continue
                with open(path, "rb") as handle:
                    handle.seek(start)
                    chunk = handle.read(size - start)
                complete = chunk.rfind(b"\n") + 1          # a half-written last line waits
                for text in chunk[:complete].decode("utf-8", "replace").splitlines():
                    try:
                        line = json.loads(text)
                    except ValueError:
                        continue
                    if isinstance(line.get("usd"), (int, float)):
                        self._spent += line["usd"]
                    elif line.get("role") == "cleanup" and priced:
                        self._spent += ((line.get("in") or 0) * price_in + (line.get("out") or 0) * price_out) / 1e6
                self._read[key] = start + complete
            return self._spent

    def over_ceiling(self) -> bool:
        """Whether the library's own ceiling (`[budget] ceiling_usd`) is reached."""
        ceiling = _ceiling_value(self.vault)
        if ceiling is None:
            return False
        try:
            return committed_usd(self.vault) >= ceiling - _EPS
        except BudgetCeilingError:
            return True                       # an unreadable spend ledger stops paid calls
        except OSError:
            return False

    def folder(self) -> Path:
        return self.vault.librarian / "runtime"

    def today_path(self) -> Path:
        return self.folder() / f"usage-{datetime.now(timezone.utc):%Y%m%d}.jsonl"

    @staticmethod
    def _tokens(usage: Any) -> tuple[int | None, int | None]:
        if not isinstance(usage, dict):
            return None, None            # "unavailable": unknown, never counted as zero
        pick = lambda *names: next((usage[n] for n in names if isinstance(usage.get(n), int)), None)
        return pick("prompt_tokens", "input_tokens"), pick("completion_tokens", "output_tokens")

    def record(self, row: dict[str, Any]) -> None:
        try:
            plan = row.get("plan") or {}
            result = row.get("result") or {}
            scope = plan.get("scope") or {}
            telemetry = result.get("telemetry") or {}
            usage = telemetry.get("usage")
            tokens_in, tokens_out = self._tokens(usage)
            line = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "role": scope.get("role", ""), "task": scope.get("task_kind", ""),
                    "host": (plan.get("route") or {}).get("host_id", ""),
                    "model": result.get("observed_model") or result.get("requested_model")
                    or (plan.get("route") or {}).get("requested_model", ""),
                    "outcome": result.get("outcome", ""), "ms": result.get("elapsed_ms"),
                    "in": tokens_in, "out": tokens_out}
            req_id = str(telemetry.get("request_id") or "").strip()
            if req_id and req_id != "unavailable":
                line["request_id"] = req_id
            if scope.get("task_id") and str(scope["task_id"]).startswith("work_"):
                line["work_ticket_id"] = scope["task_id"]
            if scope.get("phase"):
                line["attempt_id"] = scope["phase"]
            if scope.get("session_id"):
                line["session"] = str(scope["session_id"])[:160]
            if result.get("effective_request"):
                line["effective_request"] = result["effective_request"]
            if isinstance(usage, dict):
                for key in ("cached_tokens", "service_tier"):
                    if key in usage:
                        line[key] = usage[key]
            think = usage.get("reasoning_tokens") if isinstance(usage, dict) else None
            if isinstance(think, int) and not isinstance(think, bool):
                line["think"] = think          # inside "out", not on top of it
            else:
                guess = usage.get("reasoning_tokens_estimated") if isinstance(usage, dict) else None
                if isinstance(guess, int) and not isinstance(guess, bool):
                    line["think_est"] = guess  # chars / 4 of returned reasoning; not a count
            cost = usage.get("estimated_cost_usd") if isinstance(usage, dict) else None
            if isinstance(cost, (int, float)) and not isinstance(cost, bool):
                line["usd"] = round(float(cost), 6)
            line["receipt"] = _runtime_receipt(row, line)
            offer = _bounded_offer(row.get("capability_offer_trace"), result)
            if offer:
                line["offer"] = offer
            text = json.dumps(line, separators=(",", ":"))
            with _spend_lock(self.vault):
                with self._lock:
                    self.folder().mkdir(parents=True, exist_ok=True)
                    with open(self.today_path(), "a", encoding="utf-8") as handle:
                        handle.write(text + "\n")
                        handle.flush()
        except Exception:                # noqa: BLE001 - diagnostics never break a model call
            pass

    def summary(self) -> dict[str, dict[str, int]]:
        """Calls and tokens per `role|model` across every day's file."""
        totals: dict[str, dict[str, int]] = {}
        for path in sorted(self.folder().glob("usage-*.jsonl")):
            for text in path.read_text(encoding="utf-8").splitlines():
                try:
                    line = json.loads(text)
                except ValueError:
                    continue
                entry = totals.setdefault(f"{line.get('role', '')}|{line.get('model', '')}",
                                          {"calls": 0, "in": 0, "out": 0, "unknown": 0})
                entry["calls"] += 1
                if line.get("in") is None:
                    entry["unknown"] += 1
                else:
                    entry["in"] += line["in"]; entry["out"] += line.get("out") or 0
        return totals


RECEIPT_OWNERS = frozenset({"invocation_runtime", "work_service", "direct",
                            "media_router", "review_router", "tts"})
DELIVERY = frozenset({"delivered", "not_sent", "unknown"})
REVIEW_OUTCOMES = frozenset({"returned", "no_verdict"})


def _usd_or_none(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return round(float(value), 8)


def invocation_receipt(*, owner: str, outcome: str, delivery: str, session: str = "",
                       attempt: str = "", route_fingerprint: str = "", reservation_id: str = "",
                       cost_unit: str = "", cost_quantity: float | None = None,
                       estimated_usd: float | None = None, actual_usd: float | None = None,
                       request_id: str = "", receipt_id: str = "", parent: str = "",
                       cancelled: bool = False, error: dict[str, Any] | None = None,
                       review_outcome: str = "") -> dict[str, Any]:
    """One paid call's receipt, the same shape in every ledger.

    Each dispatch owner writes it into its own ledger row (usage log, media, TTS); nothing is
    written twice, so `budget_details` and `session_totals` can read all three ledgers and
    count each call once. ``delivery``: ``delivered`` (a reply came back), ``not_sent`` (the
    request certainly never left), ``unknown`` (it may have been charged).

    ``parent`` names the task the call served (a work ticket). ``error`` is the bounded error
    envelope of a failed call: ``category``, ``retryable`` and a safe ``detail``, never a
    provider body or a key. ``review_outcome`` says whether a review call returned a reply
    (``returned``) or none (``no_verdict``); claim verdicts stay with the offering receipt."""
    if owner not in RECEIPT_OWNERS:
        raise ValueError(f"unknown receipt owner {owner!r}")
    if delivery not in DELIVERY:
        raise ValueError(f"unknown delivery {delivery!r}")
    receipt: dict[str, Any] = {"receipt_id": str(receipt_id or secrets.token_hex(8))[:40],
                               "owner": owner, "outcome": str(outcome or "")[:40],
                               "delivery": delivery}
    for key, value, limit in (("session", session, 160), ("attempt", attempt, 120),
                              ("route_fingerprint", route_fingerprint, 160),
                              ("reservation_id", reservation_id, 40),
                              ("cost_unit", cost_unit, 40), ("request_id", request_id, 160)):
        text = str(value or "").strip()
        if text and text != "unavailable":
            receipt[key] = text[:limit]
    quantity = _usd_or_none(cost_quantity)
    if quantity is not None:
        receipt["cost_quantity"] = quantity
    for key, value in (("estimated_usd", estimated_usd), ("actual_usd", actual_usd)):
        amount = _usd_or_none(value)
        if amount is not None:
            receipt[key] = amount
    if str(parent or "").strip():
        receipt["parent"] = str(parent).strip()[:120]
    if cancelled:
        receipt["cancelled"] = True
    if isinstance(error, dict) and (error.get("category") or error.get("detail")):
        envelope: dict[str, Any] = {"category": str(error.get("category") or "unknown")[:60]}
        if isinstance(error.get("retryable"), bool):
            envelope["retryable"] = error["retryable"]
        detail = " ".join(str(error.get("detail") or "").split())
        if detail:
            envelope["detail"] = detail[:200]
        receipt["error"] = envelope
    if review_outcome:
        if review_outcome not in REVIEW_OUTCOMES:
            raise ValueError(f"unknown review outcome {review_outcome!r}")
        receipt["review_outcome"] = review_outcome
    return receipt


def record_call(vault: Any, *, role: str, task: str, model: str = "", host: str = "",
                tokens_in: int | None = None, tokens_out: int | None = None,
                usd: float | None = None, outcome: str = "ok", request_id: str = "",
                session: str = "", reservation: dict[str, Any] | None = None,
                cost_unit: str = "", cost_quantity: float | None = None) -> None:
    """One paid call made outside InvocationRuntime: tokens and dollar cost, with its receipt."""
    try:
        line = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "role": role,
                "task": task, "host": host, "model": model, "outcome": outcome, "ms": None,
                "in": tokens_in, "out": tokens_out}
        if usd is not None:
            line["usd"] = round(float(usd), 6)
        req_id = str(request_id or "").strip()
        if req_id and req_id != "unavailable":
            line["request_id"] = req_id
        if session:
            line["session"] = str(session)[:160]
        line["receipt"] = invocation_receipt(
            owner="direct", outcome=outcome, delivery="delivered" if outcome == "ok" else "unknown",
            session=session, reservation_id=(reservation or {}).get("id", ""),
            cost_unit=cost_unit, cost_quantity=cost_quantity,
            estimated_usd=(reservation or {}).get("estimate_usd"), actual_usd=usd,
            request_id=req_id)
        log = UsageLog(vault)
        with _spend_lock(vault):
            log.folder().mkdir(parents=True, exist_ok=True)
            with open(log.today_path(), "a", encoding="utf-8") as handle:
                handle.write(json.dumps(line, separators=(",", ":")) + chr(10))
                handle.flush()
    except Exception:                    # noqa: BLE001 - diagnostics never break a model call
        pass


def spent_usd(vault: Any) -> float:
    """Dollars known to be spent: reported costs plus priced cleanup tokens (and per-vault media/TTS)."""
    with _spend_lock(vault):
        usage_spent = _spent_usd_unlocked(vault)
        external = _external_ledgers_unlocked(vault, strict=False)
        return round(usage_spent + external["media"] + external["tts"], 8)


def session_totals(vault: Any, session: str, *, days: int = 31) -> dict[str, Any]:
    """Calls and priced spend attributed to one chat session (R7, 2026-12-09), from the usage
    rows of the last ``days`` days. Rows written before sessions were recorded are not counted;
    the library-wide totals stay in ``budget_details``."""
    wanted = str(session or "").strip()
    out: dict[str, Any] = {"session": wanted, "calls": 0, "spent_usd": 0.0, "unpriced_calls": 0,
                           "window_days": days}
    if not wanted:
        return out
    folder = UsageLog(vault).folder()
    if not folder.is_dir():
        return out
    oldest = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y%m%d")
    for path in sorted(folder.glob("usage-*.jsonl")):
        if path.stem.removeprefix("usage-") < oldest:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for raw in text.splitlines():
            try:
                line = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(line, dict) or line.get("session") != wanted:
                continue
            out["calls"] += 1
            usd = line.get("usd")
            if isinstance(usd, (int, float)) and not isinstance(usd, bool):
                out["spent_usd"] += float(usd)
            elif line.get("in"):
                out["unpriced_calls"] += 1
    usage_spent = round(out["spent_usd"], 8)
    # Contract 3: the shared media and TTS ledgers carry the session on
    # rows whose caller knew it; each settled call is counted once, from its own ledger.
    by_ledger = {"usage_log": usage_spent}
    oldest_iso = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    from . import media_router, tts
    for label, ledger in (("media", media_router), ("tts", tts)):
        total = 0.0
        try:
            with ledger._ledger():
                entries = ledger._entries()
        except Exception as exc:                               # noqa: BLE001 - a status read
            out.setdefault("ledger_unreadable", []).append(f"{label}: {type(exc).__name__}")
            entries = []
        for entry in entries:
            if entry.get("session") != wanted or entry.get("type") != "settle":
                continue
            if str(entry.get("t") or "") < oldest_iso:
                continue
            amount = _usd_or_none(entry.get("cost_usd"))
            out["calls"] += 1
            total += amount or 0.0
        by_ledger[label] = round(total, 8)
    out["spent_usd"] = round(sum(by_ledger.values()), 8)
    out["by_ledger"] = by_ledger
    return out


def budget_details(vault: Any) -> dict[str, Any]:
    """Full atomic spend breakdown including in-flight reservations, unknown liabilities, and all ledgers."""
    with _spend_lock(vault):
        ceiling = _ceiling_value(vault)
        usage_spent, unpriced = _scan_usage_totals_unlocked(vault)
        open_reserved, unknown_liability = _reservation_totals_unlocked(vault)
        external = _external_ledgers_unlocked(vault, strict=False)
        usage_committed = round(usage_spent + open_reserved + unknown_liability, 8)
        spent_total = round(usage_spent + external["media"] + external["tts"], 8)
        committed = round(usage_committed + external["media"] + external["tts"], 8)
        remaining = max(0.0, round(ceiling - committed, 6)) if ceiling is not None else None
        over = ceiling is not None and committed >= ceiling - _EPS
        if external["unreadable"] and ceiling is not None:
            over, remaining = True, 0.0        # paid calls are stopped until the ledger is repaired
        return {
            "ledger_unreadable": external["unreadable"],
            # Media/TTS spend recorded before rows carried a library tag; it counts against
            # every library's ceiling (N3). Reported so a person can see where it comes from.
            "shared_untagged_usd": external["untagged_usd"],
            "ceiling_usd": ceiling,
            "spent_usd": spent_total,
            "reserved_usd": open_reserved,
            "unknown_liability_usd": unknown_liability,
            "committed_usd": committed,
            "remaining_usd": remaining,
            "over": over,
            "unpriced_calls": unpriced,
            "by_ledger": {
                "usage_log": usage_committed,
                "media": external["media"],
                "tts": external["tts"],
            },
        }


def budget(vault: Any) -> dict[str, Any]:
    """The library's spend against its optional ceiling (`[budget] ceiling_usd`)."""
    details = budget_details(vault)
    return {
        "ceiling_usd": details["ceiling_usd"],
        "spent_usd": details["spent_usd"],
        "over": details["over"],
        "unpriced_calls": details["unpriced_calls"],
    }


def unpriced_calls(vault: Any) -> int:
    """Successful calls the ceiling cannot price: tokens but no reported cost."""
    with _spend_lock(vault):
        _, unpriced = _scan_usage_totals_unlocked(vault)
        return unpriced
