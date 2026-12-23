"""Text to speech: service slot 5 (R17), with two modes and a $2 cap.

One pipeline, two ways in:

- **Mode A, a message.** The speaker button under a reply reads that reply aloud.
- **Mode B, a document.** The speaker button beside the pane's ⋮ ("Read this document")
  reads the open note or file.

Either way the text is made speakable (frontmatter, code blocks, link and table syntax and
Markdown markers dropped), cut into chunks of whole sentences up to CHUNK_CHARS - the size
the model reads quickly, so the first words play while the rest is still to come - and each
chunk is spoken only when it is about to be played. Stopping costs nothing further.

The model is `[services] tts` (default Kokoro-82M on DeepInfra; `PRICES` is a compatibility
view of the evidence-backed service register). Each chunk's audio is kept by a digest of
model, voice and text, so reading a thing again costs nothing. Spend is kept in the app's
own `tts-spend.jsonl` - across libraries - and a chunk that would take it past `CAP_USD`
($2.00, the owner's limit) is refused before anything is sent; the actual cost each call
reports is what is recorded.

The cap holds across threads and across every Core of this person (MF-019).
Under one cross-process lock, a chunk *reserves* its estimate before it is
sent, and nothing that would pass the cap, counting other in-flight
reservations, is admitted. Afterwards the reservation settles exactly once:
- at the cost the call reported;
- released, when the request certainly was not charged (refused before it was
  sent, a 4xx, the model busy after its retries);
- kept as a liability, when the outcome is unknown (a timeout, a dropped
  connection, a 5xx, a result that arrived after the route changed).

Asking again after an unknown outcome is a new reservation, so a retry is
charged too. Speech to text has no reviewed prices, so it has no cap here.
"""
from __future__ import annotations

import math
import base64
import contextlib
import hashlib
import json
import os
import re
import secrets
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from .service_adapters import (ServiceContractError, binding as service_binding,
                               registry as service_registry, tts_request)
from .vault import Vault, jsonl_lines, now_iso
from . import service_routes
from .providers import ProviderError

DEFAULT = "deepinfra:hexgrad/Kokoro-82M"
VOICE = "af_bella"
CAP_USD = 2.00
CHUNK_CHARS = 1200
# $ per million characters.  Keep these public compatibility constants for the
# settings picker, but derive their values from the reviewed service pack.  The
# runtime additionally requires a current price-evidence expiry before it makes
# a paid request, so this static view alone can never bypass the spend cap.
PRICES = {
    row.model_id: float(row.price_per_million)
    for row in service_registry().records
    if (
        row.service == "tts"
        and row.provider == "deepinfra"
        and row.status != "deprecated"
        and not row.voice_required
        and (row.max_input_chars == 0 or row.max_input_chars >= CHUNK_CHARS)
        and row.price_per_million is not None
    )
}
BASE = "https://api.deepinfra.com/v1/inference"
# Retained for compatibility with integrations that inspect this public map.
# Request rendering itself is now owned by the typed service adapter.
INPUT_FIELD = {
    row.model_id: row.input_field
    for row in service_registry().records
    if (
        row.service == "tts"
        and row.provider == "deepinfra"
        and row.status != "deprecated"
        and row.input_field != "text"
    )
}
AUDIO_EXT = {"audio/mp3": "mp3", "audio/mpeg": "mp3", "audio/wav": "wav", "audio/x-wav": "wav",
             "audio/ogg": "ogg", "audio/flac": "flac", "audio/opus": "opus"}


class TtsError(RuntimeError):
    """Said to the person as it is: no model, an unknown price, the cap, or the call failed."""


class TtsNotSent(TtsError):
    """The request certainly was not charged: refused before or by the provider."""


class TtsOutcomeUncertain(TtsError):
    """A durable reservation transition was not confirmed; never repeat its request."""

    code = "tts_outcome_uncertain"

    def __init__(self, reservation_id: str, transition: str) -> None:
        self.reservation_id = reservation_id
        self.transition = transition
        self.effect_uncertain = True
        self.retryable = False
        super().__init__(f"speech {transition} for reservation {reservation_id} is unconfirmed; "
                         "reconcile before retrying")


class TtsReplayUnavailable(TtsOutcomeUncertain):
    """A prior request is accounted, but its audio result is not available to replay."""

    code = "tts_replay_result_unavailable"

    def __init__(self, reservation_id: str, transition: str) -> None:
        super().__init__(reservation_id, transition)
        self.effect_uncertain = False


class TtsRequestConflict(TtsOutcomeUncertain):
    """A durable logical request ID was reused with different input semantics."""

    code = "tts_request_conflict"


class TtsCostUnknown(TtsOutcomeUncertain):
    """A response arrived without a safe finite cost; the reservation stays charged."""

    code = "tts_cost_unknown"

    def __init__(self, reservation_id: str) -> None:
        super().__init__(reservation_id, "settle")
        self.args = (f"speech response for reservation {reservation_id} has no valid finite cost; "
                     "the original estimate remains a liability",)


def _finite_nonneg(value: Any, label: str) -> float:
    if isinstance(value, bool):
        raise TtsNotSent(f"{label} must be a finite non-negative number")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise TtsNotSent(f"{label} must be a finite non-negative number") from exc
    if not math.isfinite(number) or number < 0.0:
        raise TtsNotSent(f"{label} must be a finite non-negative number")
    return number


def choice(vault: Vault) -> dict[str, str]:
    route = service_routes.resolve(vault, "tts")
    return route.choice() if route else {}


# ------------------------------------------------------------------ the text

def speakable(text: str) -> str:
    """What is worth hearing: no frontmatter, code, tables or Markdown markers."""
    text = re.sub(r"\A---\n.*?\n---\n", "", text, flags=re.S)
    text = re.sub(r"```.*?```", " (a code block, not read aloud) ", text, flags=re.S)
    text = re.sub(r"^\|.*\|\s*$", "", text, flags=re.M)               # table rows
    text = re.sub(r"\[\[([^\]|]+)\|([^\]]+)\]\]", r"\2", text)       # [[note|label]]
    text = re.sub(r"\[\[([^\]#|]+)(#[^\]]*)?\]\]", lambda m: m.group(1).rsplit("/", 1)[-1], text)
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)           # [text](url), images
    text = re.sub(r"https?://\S+", " a link ", text)
    text = re.sub(r"^\s{0,3}#{1,6}\s*", "", text, flags=re.M)        # headings
    text = re.sub(r"^\s*([-*+]|\d+\.)\s+", "", text, flags=re.M)     # list markers
    text = re.sub(r"^\s*>\s?", "", text, flags=re.M)                 # quotes
    text = re.sub(r"[*_`~]{1,3}", "", text)
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n{2,}", "\n\n", text).strip()


def chunks(text: str, size: int = CHUNK_CHARS) -> list[str]:
    """Whole sentences packed up to `size`; a longer sentence is cut at a space."""
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n{2,}", text) if s.strip()]
    out: list[str] = []
    current = ""
    for sentence in sentences:
        while len(sentence) > size:
            cut = sentence.rfind(" ", 0, size)
            cut = cut if cut > size // 2 else size
            if current:
                out.append(current)
                current = ""
            out.append(sentence[:cut].strip())
            sentence = sentence[cut:].strip()
        if current and len(current) + 1 + len(sentence) > size:
            out.append(current)
            current = sentence
        else:
            current = f"{current} {sentence}".strip()
    if current:
        out.append(current)
    return out


# ------------------------------------------------------------------ the money

LOCK_SECONDS = 10.0


def ledger_path() -> Path:
    from .keys import config_dir
    return config_dir() / "tts-spend.jsonl"


def _entries() -> list[dict[str, Any]]:
    path = ledger_path()
    if not path.is_file():
        return []
    return [json.loads(line) for line in jsonl_lines(path.read_text(encoding="utf-8"))
            if line.strip()]


def committed(entries: list[dict[str, Any]], *, vault: Vault | None = None) -> float:
    """What counts against the cap: every charge, plus every reservation not yet
    settled or released. A reservation whose outcome is unknown keeps counting."""
    from .usage_log import vault_spend_key

    vkey = vault_spend_key(vault) if vault is not None else None
    total, reserved, settled, released = 0.0, {}, {}, set()
    for entry in entries:
        if vkey is not None and entry.get("vault") and entry.get("vault") != vkey:
            continue
        kind = entry.get("type", "charge")              # a line from before MF-019
        rid = str(entry.get("id") or "")
        if kind == "charge":
            total += _finite_nonneg(entry.get("cost_usd") or 0.0, "ledger charge")
        elif kind == "reserve":
            reserved[rid] = _finite_nonneg(entry.get("amount") or 0.0, "ledger reservation")
        elif kind == "settle" and rid not in settled and rid not in released:
            settled[rid] = _finite_nonneg(entry.get("cost_usd") or 0.0, "ledger settlement")
        elif kind == "reconcile" and entry.get("disposition") == "charged":
            settled[rid] = _finite_nonneg(entry.get("cost_usd") or 0.0, "ledger reconciliation")
        elif kind == "reconcile" and entry.get("disposition") == "not_sent" and rid not in settled:
            released.add(rid)
        elif kind == "reconcile" and entry.get("disposition") == "not_sent":
            settled.pop(rid, None)
            released.add(rid)
        elif kind == "release" and rid not in settled:
            released.add(rid)
    open_ = sum(amount for rid, amount in reserved.items()
                if rid not in settled and rid not in released)
    return total + sum(settled.values()) + open_


def spent(*, vault: Vault | None = None) -> float:
    return committed(_entries(), vault=vault)


def _append(entry: dict[str, Any]) -> None:
    path = ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"t": now_iso(), **entry}, allow_nan=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        raise TtsOutcomeUncertain(str(entry.get("id") or ""),
                                  str(entry.get("type") or "append")) from exc


def _confirm_existing(rid: str, transition: str) -> None:
    try:
        with ledger_path().open("r+b") as handle:
            os.fsync(handle.fileno())
    except OSError as exc:
        raise TtsOutcomeUncertain(rid, transition) from exc


@contextlib.contextmanager
def _ledger() -> Any:
    from .coordination import FileLockTimeout, exclusive_file_lock
    try:
        with exclusive_file_lock(ledger_path().with_suffix(".lock"), timeout=LOCK_SECONDS):
            yield
    except FileLockTimeout as exc:
        raise TtsNotSent("the speech spend ledger is busy in another window or library; "
                         "try again in a moment") from exc


def cap_usd(vault: Vault | None = None) -> float:
    """This library's text-to-speech cap: `[tts] cap_usd`, else `CAP_USD`.

    The ledger is shared, but each library counts only its own rows (and untagged ones), so
    the cap is per library; this makes its size per library too, as `[media] cap_usd` is."""
    raw = vault.setting("tts", "cap_usd") if vault is not None else None
    if raw is None or raw == "" or isinstance(raw, bool):
        return CAP_USD
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return CAP_USD
    if not math.isfinite(value) or value < 0.0:
        return CAP_USD
    return value


def reserve(amount: float, chars: int, model: str, mode: str, *, vault: Vault | None = None,
            session: str = "", request_key: str = "",
            request_fingerprint: str = "", legacy_request_key: str = "") -> tuple[str, float]:
    """Hold `amount` against the cap before sending; refused if it would not fit."""
    from .usage_log import BudgetCeilingError, external_budget_guard, vault_spend_key

    amount = _finite_nonneg(amount, "reservation amount")
    vkey = vault_spend_key(vault) if vault is not None else ""
    try:
        with external_budget_guard(vault, amount, kind="tts"):
            with _ledger():
                rows = _entries()
                if request_key:
                    previous = next((row for row in reversed(rows)
                                     if row.get("type") == "reserve"
                                     and (row.get("request_key") == request_key
                                          or (legacy_request_key and (
                                              row.get("request_key") == legacy_request_key
                                              or row.get("legacy_request_key") == legacy_request_key)))), None)
                    if previous is not None:
                        prior_id = str(previous.get("id") or "")
                        legacy_exact = (legacy_request_key
                                        and previous.get("request_key") == legacy_request_key
                                        and not previous.get("request_fingerprint"))
                        if (request_fingerprint and not legacy_exact
                                and previous.get("request_fingerprint") != request_fingerprint):
                            raise TtsRequestConflict(prior_id, "different request input")
                        terminal = next((row for row in reversed(rows)
                                         if row.get("id") == prior_id
                                         and row.get("type") in {"settle", "release", "reconcile"}), None)
                        if terminal is None:
                            raise TtsOutcomeUncertain(prior_id, "reserve")
                        released = (terminal.get("type") == "release"
                                    or terminal.get("type") == "reconcile"
                                    and terminal.get("disposition") == "not_sent")
                        if not released:
                            _confirm_existing(prior_id, str(terminal.get("type")))
                            raise TtsReplayUnavailable(prior_id, str(terminal.get("type")))
                so_far = committed(rows, vault=vault)
                limit = cap_usd(vault)
                if so_far + amount > limit:
                    raise TtsNotSent(f"text to speech has spent ${so_far:.2f} of its ${limit:.2f} "
                                     f"cap; this part would cost ${amount:.4f}")
                rid = secrets.token_hex(8)
                entry = {"type": "reserve", "id": rid, "amount": amount, "chars": chars,
                         "model": model, "mode": mode}
                if request_key:
                    entry["request_key"] = request_key
                    entry["request_fingerprint"] = request_fingerprint
                    if legacy_request_key:
                        entry["legacy_request_key"] = legacy_request_key
                if vkey:
                    entry["vault"] = vkey
                if session:
                    entry["session"] = str(session)[:160]
                _append(entry)
    except BudgetCeilingError as exc:
        raise TtsNotSent(str(exc)) from exc
    return rid, so_far


def _close(rid: str, entry: dict[str, Any], *, vault: Vault | None = None) -> bool:
    """Settle or release a reservation, once; a second close changes nothing."""
    from .usage_log import vault_spend_key

    vkey = vault_spend_key(vault) if vault is not None else ""
    reserved: dict[str, Any] = {}
    with _ledger():
        rows = _entries()
        terminal = None
        for row in rows:
            if row.get("id") == rid:
                if row.get("type") in ("settle", "release", "reconcile"):
                    terminal = row
                if row.get("type") == "reserve":
                    reserved = row
                if not vkey and row.get("vault"):
                    vkey = str(row["vault"])
        if terminal is not None:
            if terminal.get("type") == "reconcile":
                same = ((entry.get("type") == "settle"
                         and terminal.get("disposition") == "charged"
                         and terminal.get("cost_usd") == entry.get("cost_usd"))
                        or (entry.get("type") == "release"
                            and terminal.get("disposition") == "not_sent"))
                if not same:
                    from .usage_log import ReservationTransitionConflict
                    raise ReservationTransitionConflict(rid, str(entry.get("type")), "reconcile")
                _confirm_existing(rid, "reconcile")
                return False
            same = (terminal.get("type") == entry.get("type")
                    and all(terminal.get(key) == value for key, value in entry.items()
                            if key != "type"))
            if not same:
                from .usage_log import ReservationTransitionConflict
                raise ReservationTransitionConflict(rid, str(entry.get("type")),
                                                    str(terminal.get("type")))
            _confirm_existing(rid, str(terminal.get("type")))
            return False
        if not reserved:
            raise TtsOutcomeUncertain(rid, str(entry.get("type") or "close"))
        row_out = {**entry, "id": rid}
        for key in ("request_key", "request_fingerprint", "legacy_request_key"):
            if reserved.get(key):
                row_out[key] = reserved[key]
        if vkey:
            row_out["vault"] = vkey
        if reserved.get("session"):
            row_out["session"] = reserved["session"]
        row_out["receipt"] = _receipt(rid, reserved, entry)
        _append(row_out)
    return True


def _receipt(rid: str, reserved: dict[str, Any], entry: dict[str, Any]) -> dict[str, Any]:
    """The contract-3 receipt for a settle or release row of this ledger."""
    from .usage_log import invocation_receipt
    charged = (entry.get("type") == "settle"
               or entry.get("type") == "reconcile" and entry.get("disposition") == "charged")
    outcome = str(entry.get("outcome") or entry.get("disposition")
                  or ("released" if not charged else ""))
    if outcome == "not_sent":
        outcome = "released"
    return invocation_receipt(
        owner="tts", outcome=outcome,
        delivery=("delivered" if outcome == "charged" else "unknown") if charged else "not_sent",
        session=str(reserved.get("session") or ""), reservation_id=rid,
        cost_unit="characters", cost_quantity=reserved.get("chars"),
        estimated_usd=reserved.get("amount"),
        actual_usd=entry.get("cost_usd") if charged else 0.0,
        error=(None if outcome in ("charged", "released") else
               {"category": "delivery_unknown", "detail": outcome}))


def settle(rid: str, cost: float, outcome: str = "charged", *, vault: Vault | None = None) -> bool:
    amount = _finite_nonneg(cost, "settlement cost")
    return _close_dispatch_after_financial(
        rid, {"type": "settle", "cost_usd": amount, "outcome": outcome}, vault=vault)


def release(rid: str, why: str, *, vault: Vault | None = None) -> bool:
    return _close_dispatch_after_financial(
        rid, {"type": "release", "why": why[:200]}, vault=vault)


def _close_dispatch_after_financial(rid: str, entry: dict[str, Any], *,
                                    vault: Vault | None) -> bool:
    from .operation_liveness import finish_preserving_error, forget_current
    from .usage_log import vault_spend_key

    confirmed = False
    try:
        result = _close(rid, entry, vault=vault)
        confirmed = True
        return result
    finally:
        try:
            finish_preserving_error(lambda: mark_dispatch_finished(rid, vault=vault))
        finally:
            if confirmed:
                forget_current("tts:" + (vault_spend_key(vault) if vault is not None else ""), rid)


def mark_dispatched(rid: str, *, vault: Vault | None = None) -> bool:
    """Durably claim the provider boundary using the TTS ledger owner."""
    from .operation_liveness import current_owner, remember_finished, remember_started
    from .usage_log import vault_spend_key

    vkey = vault_spend_key(vault) if vault is not None else ""
    scope = "tts:" + vkey
    with _ledger():
        rows = _entries()
        reserve_row = next((row for row in reversed(rows)
                            if row.get("id") == rid and row.get("type") == "reserve"), None)
        terminal = next((row for row in reversed(rows)
                         if row.get("id") == rid
                         and row.get("type") in {"settle", "release", "reconcile"}), None)
        if reserve_row is None or (reserve_row.get("vault") and reserve_row.get("vault") != vkey):
            raise TtsError("the speech reservation is unavailable for dispatch")
        if terminal is not None:
            from .usage_log import ReservationTransitionConflict
            raise ReservationTransitionConflict(rid, "dispatch", str(terminal.get("type")))
        if any(row.get("id") == rid and row.get("type") == "reconcile_note" for row in rows):
            from .usage_log import ReservationTransitionConflict
            raise ReservationTransitionConflict(rid, "dispatch", "reconciliation already recorded")
        prior = next((row for row in reversed(rows)
                      if row.get("id") == rid and row.get("type") == "dispatch"), None)
        if prior is not None:
            owner = current_owner()
            if (int(prior.get("pid") or -1) == owner["pid"]
                    and prior.get("process_start") == owner.get("process_start")):
                try:
                    _confirm_existing(rid, "dispatch")
                except TtsOutcomeUncertain as exc:
                    exc.dispatch_claim_acquired = False
                    raise
                from .usage_log import DispatchAlreadyClaimed
                raise DispatchAlreadyClaimed(rid, "dispatch", "already claimed by this process")
            from .usage_log import DispatchAlreadyClaimed
            raise DispatchAlreadyClaimed(rid, "dispatch", "already claimed")
        owner = current_owner()
        try:
            _append({"type": "dispatch", "id": rid, **owner,
                     **({"vault": reserve_row["vault"]} if reserve_row.get("vault") else {})})
        except BaseException:
            # No provider call follows a failed dispatch claim. A visible partial marker
            # must not strand this same Core process as an active caller.
            remember_finished(scope, rid, owner)
            raise
        remember_started(scope, rid, owner)
        return True


def mark_dispatch_finished(rid: str, *, vault: Vault | None = None) -> bool:
    from .operation_liveness import current_owner, finish_current, remember_finished
    from .usage_log import vault_spend_key

    vkey = vault_spend_key(vault) if vault is not None else ""
    scope = "tts:" + vkey
    owner = current_owner()
    finish_current(scope, rid, owner)
    with _ledger():
        rows = _entries()
        dispatch = next((row for row in reversed(rows)
                         if row.get("id") == rid
                         and row.get("type") in {"dispatch", "dispatch_finished"}), None)
        if dispatch is None or dispatch.get("type") == "dispatch_finished":
            return False
        if dispatch.get("vault") and dispatch.get("vault") != vkey:
            from .usage_log import ReservationTransitionConflict
            raise ReservationTransitionConflict(rid, "dispatch_finished", "wrong vault")
        if (int(dispatch.get("pid") or -1) != owner["pid"]
                or dispatch.get("process_start") != owner.get("process_start")):
            from .usage_log import ReservationTransitionConflict
            raise ReservationTransitionConflict(rid, "dispatch_finished", "not the owner")
        remember_finished(scope, rid, dispatch)
        try:
            _append({"type": "dispatch_finished", "id": rid})
        except BaseException:
            raise
        return True


def reconcile(rid: str, disposition: str, cost: float | None, *, evidence: str,
              authorized_by: str, vault: Vault | None = None) -> bool:
    """Record a person's durable resolution through the TTS reservation owner."""
    if disposition not in {"charged", "not_sent", "unknown"}:
        raise TtsError("financial disposition must be charged, not_sent or unknown")
    amount = (_finite_nonneg(cost, "reconciliation cost")
              if disposition == "charged" else 0.0 if disposition == "not_sent" else None)
    proof = str(evidence or "").strip()
    actor = str(authorized_by or "").strip()
    if not proof or len(proof) > 4000 or not actor:
        raise TtsError("person evidence and an authorization identity are required")
    evidence_hash = hashlib.sha256(proof.encode("utf-8")).hexdigest()
    reconciliation_id = hashlib.sha256(json.dumps(
        [rid, disposition, amount, evidence_hash], separators=(",", ":")
    ).encode("utf-8")).hexdigest()
    from .usage_log import ReservationTransitionConflict, vault_spend_key

    vkey = vault_spend_key(vault) if vault is not None else ""
    with _ledger():
        rows = _entries()
        reserve_row = next((row for row in reversed(rows)
                            if row.get("id") == rid and row.get("type") == "reserve"), None)
        terminal = next((row for row in reversed(rows)
                         if row.get("id") == rid
                         and row.get("type") in {"settle", "release", "reconcile"}), None)
        if reserve_row is None or (reserve_row.get("vault") and reserve_row.get("vault") != vkey):
            raise ReservationTransitionConflict(rid, "reconcile", "missing")
        dispatch = next((row for row in reversed(rows)
                         if row.get("id") == rid and row.get("type") == "dispatch"), None)
        if dispatch is not None and terminal is None:
            from .operation_liveness import dispatch_is_active
            if dispatch_is_active(rows, "tts:" + vkey, rid):
                raise ReservationTransitionConflict(rid, "reconcile", "provider operation is active")
        observation = next((row for row in reversed(rows)
                            if row.get("type") == "reconcile_note"
                            and row.get("id") == rid
                            and row.get("reconciliation_id") == reconciliation_id), None)
        if disposition == "unknown" and observation is not None:
            _confirm_existing(rid, "reconcile_note")
            return False
        if terminal is not None and terminal.get("type") == "reconcile":
            if (terminal.get("disposition") == disposition
                    and terminal.get("cost_usd") == amount
                    and terminal.get("reconciliation_id") == reconciliation_id):
                _confirm_existing(rid, "reconcile")
                if disposition != "unknown":
                    from .operation_liveness import forget_current
                    forget_current("tts:" + vkey, rid)
                return False
            raise ReservationTransitionConflict(rid, "reconcile", "reconciled")
        if terminal is not None:
            from .financial_outcomes import terminal_outcome
            prior, prior_cost = terminal_outcome(terminal, "cost_usd")
            if prior != "unknown" and (prior != disposition or
                    prior == "charged" and float(prior_cost) != float(amount)):
                raise ReservationTransitionConflict(rid, "reconcile", str(terminal.get("type")))
            _confirm_existing(rid, str(terminal.get("type") or "reconcile"))
        observation = next((row for row in reversed(rows)
                            if row.get("type") == "reconcile_note"
                            and row.get("id") == rid
                            and row.get("reconciliation_id") == reconciliation_id), None)
        if disposition == "unknown" and observation is not None:
            _confirm_existing(rid, "reconcile_note")
            return False
        row = {"type": "reconcile_note" if disposition == "unknown" else "reconcile",
               "id": rid, "disposition": disposition, "cost_usd": amount,
               "evidence": proof, "evidence_sha256": evidence_hash,
               "authorized_by": actor, "reconciliation_id": reconciliation_id}
        if disposition == "unknown":
            row.pop("cost_usd")
        if reserve_row.get("vault"):
            row["vault"] = reserve_row["vault"]
        if reserve_row.get("session"):
            row["session"] = reserve_row["session"]
        if disposition != "unknown":
            row["outcome"] = "charged" if disposition == "charged" else "released"
            row["receipt"] = _receipt(rid, reserve_row, row)
        _append(row)
        if disposition != "unknown":
            from .operation_liveness import forget_current
            forget_current("tts:" + vkey, rid)
        return True


def estimate(text: str, model: str) -> float:
    try:
        selected = service_binding("tts", "deepinfra", model)
    except ServiceContractError as exc:
        raise TtsError(str(exc)) from exc
    contract = selected.expectation
    if contract is None or contract.price_per_million is None:
        raise TtsError(f"no price is known for {model!r}, so the ${CAP_USD:.2f} cap could not "
                       f"hold: choose a model listed in tts.PRICES")
    if not contract.price_is_current():
        raise TtsError(f"price evidence for {model!r} is stale, so the ${CAP_USD:.2f} cap "
                       "cannot safely hold: refresh the service expectation pack")
    return len(text) * float(contract.price_per_million) / 1_000_000


# ------------------------------------------------------------------ the audio

def _wav(pcm: bytes, rate: int, channels: int = 1, width: int = 2) -> bytes:
    """Raw little-endian PCM wrapped in a WAV header, so a browser can play it."""
    import struct
    size = len(pcm)
    return (b"RIFF" + struct.pack("<I", 36 + size) + b"WAVEfmt " +
            struct.pack("<IHHIIHH", 16, 1, channels, rate, rate * channels * width,
                        channels * width, width * 8) + b"data" + struct.pack("<I", size) + pcm)


def _playable(audio: str) -> tuple[str, bytes]:
    """A model's `data:audio/...;base64,...` as (mime type, bytes) a browser plays."""
    head, _, data = audio.partition(",")
    raw = base64.b64decode(data)
    params = head[len("data:"):].split(";")
    mime = params[0].lower()
    if mime in ("audio/pcm", "audio/l16", "audio/raw"):
        rate = next((int(p.split("=", 1)[1]) for p in params[1:] if p.startswith("rate=")),
                    24000)
        return "audio/wav", _wav(raw, rate)
    return mime, raw


def _data_uri(mime: str, raw: bytes) -> str:
    return f"data:{mime};base64," + base64.b64encode(raw).decode()


# ------------------------------------------------------------------ the call

# DeepInfra answers 429 "Model busy, retry later" when a shared model is saturated (seen on
# Kokoro, 2026-10-01): retried after these pauses before the person is told.
BUSY_RETRIES = (2.0, 5.0, 10.0)


def _post(url: str, body: dict[str, Any], key: str,
          sleep: Callable[[float], None] | None = None) -> dict[str, Any]:
    import time
    pauses = list(BUSY_RETRIES)
    while True:
        request = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"),
                                         method="POST",
                                         headers={"Authorization": f"Bearer {key}",
                                                  "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            if exc.code in (429, 503):
                if pauses:
                    (sleep or time.sleep)(pauses.pop(0))
                    continue
                raise TtsNotSent(f"the speech model is busy at DeepInfra (HTTP {exc.code}, "
                                 f"tried {len(BUSY_RETRIES) + 1} times): try again in a minute, "
                                 f"or choose another speech model in Settings -> Connections, "
                                 f"slot 5") from exc
            # A 4xx is a refusal of the request; a 5xx may have done the work.
            error = TtsNotSent if exc.code < 500 else TtsError
            raise error(f"HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            import socket
            # Refused or unresolved: nothing reached the model. Anything else
            # (a reset, a timeout) may have, so its outcome is unknown.
            error = TtsNotSent if isinstance(exc.reason, (ConnectionRefusedError, socket.gaierror)) \
                else TtsError
            raise error(f"the speech model is not reachable: {exc}") from exc
        except (TimeoutError, ConnectionError) as exc:
            raise TtsError(f"the speech model is not reachable: {exc}") from exc


def speak(vault: Vault, text: str, mode: str = "message",
          post: Callable[[str, dict[str, Any], str], dict[str, Any]] | None = None, *,
          request_id: str = ""
          ) -> dict[str, Any]:
    """One chunk, spoken: its audio as a data URI, what it cost, and the spend so far."""
    chosen = choice(vault)
    if not chosen:
        raise TtsError("no text-to-speech model is chosen (Settings -> Connections, slot 5)")
    if chosen["provider"] != "deepinfra":
        raise TtsError("text to speech runs on DeepInfra's inference API")
    model = chosen["model"]
    try:
        body, _selected = tts_request(chosen["provider"], model, text)
    except ServiceContractError as exc:
        if "no reviewed tts adapter contract" in str(exc):
            raise TtsError(f"no price is known for {model!r}, and it has no reviewed TTS "
                           "adapter contract") from exc
        raise TtsError(str(exc)) from exc
    voice = str(body.get("preset_voice") or "")
    request_fingerprint = hashlib.sha256(f"{model}|{voice}|{text}".encode("utf-8")).hexdigest()
    digest = request_fingerprint[:24]
    request_key = (hashlib.sha256(f"tts|{request_id}".encode("utf-8")).hexdigest()
                   if request_id else "")
    legacy_request_key = (hashlib.sha256(f"tts|{request_id}|{digest}".encode("utf-8")).hexdigest()
                          if request_id else "")
    folder = vault.derived / "tts"
    # One chunk asked for twice at once (a replay while it is still being
    # spoken) is sent once: the second waits, then plays the cached audio.
    with _chunk_lock(f"{folder}|{digest}"):
        if request_key:
            _assert_request_identity(request_key, request_fingerprint, legacy_request_key)
        cached = _cached(folder, digest, vault=vault)
        if cached is not None:
            return cached
        return _speak_once(vault, text, mode, model, body, folder, digest, post,
                           request_key, request_fingerprint if request_id else "",
                           legacy_request_key)


_chunk_locks: dict[str, threading.Lock] = {}
_chunk_locks_guard = threading.Lock()


def _assert_request_identity(request_key: str, request_fingerprint: str,
                             legacy_request_key: str = "") -> None:
    """Check stable caller identity before a content-cache hit can bypass the ledger."""
    with _ledger():
        previous = next((row for row in reversed(_entries())
                         if row.get("type") == "reserve"
                         and (row.get("request_key") == request_key
                              or (legacy_request_key and (
                                  row.get("request_key") == legacy_request_key
                                  or row.get("legacy_request_key") == legacy_request_key)))), None)
        legacy_exact = (previous is not None and legacy_request_key
                        and previous.get("request_key") == legacy_request_key
                        and not previous.get("request_fingerprint"))
        if (previous is not None and not legacy_exact
                and previous.get("request_fingerprint") != request_fingerprint):
            raise TtsRequestConflict(str(previous.get("id") or ""), "different request input")


@contextlib.contextmanager
def _chunk_lock(key: str) -> Any:
    with _chunk_locks_guard:
        lock = _chunk_locks.setdefault(key, threading.Lock())
    with lock:
        yield


def _cached(folder: Path, digest: str, *, vault: Vault | None = None) -> dict[str, Any] | None:
    for ext, mime in (("mp3", "audio/mp3"), ("wav", "audio/wav"), ("ogg", "audio/ogg"),
                      ("flac", "audio/flac"), ("opus", "audio/opus")):
        cache = folder / f"{digest}.{ext}"
        if cache.is_file():
            return {"audio": _data_uri(mime, cache.read_bytes()), "cost_usd": 0.0,
                    "cached": True, "spent_usd": round(spent(vault=vault), 6), "cap_usd": cap_usd(vault)}
    return None


def _speak_once(vault: Vault, text: str, mode: str, model: str, body: dict[str, Any],
                folder: Path, digest: str, post: Callable[..., dict[str, Any]] | None,
                request_key: str, request_fingerprint: str = "",
                legacy_request_key: str = ""
                ) -> dict[str, Any]:
    cost = estimate(text, model)
    rid, so_far = reserve(cost, len(text), model, mode, vault=vault,
                          request_key=request_key, request_fingerprint=request_fingerprint,
                          legacy_request_key=legacy_request_key)
    sent = False
    dispatch_claimed = False
    try:
        route = service_routes.resolve(vault, "tts", validate=True)
        if route is None or route.model != model:
            raise service_routes.ServiceRouteError("speech assignment changed; restart the operation")
        key = os.environ.get(route.key_env, "")
        if not key:
            raise TtsNotSent(f"{route.key_env} is not set (Settings -> Connections)")

        def send() -> dict[str, Any]:
            nonlocal sent, dispatch_claimed
            if mark_dispatched(rid, vault=vault) is not True:
                from .usage_log import DispatchAlreadyClaimed
                raise DispatchAlreadyClaimed(rid, "dispatch", "claim not acquired")
            dispatch_claimed = True
            sent = True
            return (post or _post)(f"{route.native_base()}/{model}", body, key)

        out = service_routes.run(vault, route, send)
    except BaseException as exc:
        from .usage_log import dispatch_claim_not_acquired
        if dispatch_claim_not_acquired(exc):
            raise
        # Released only when the request certainly cost nothing; otherwise the
        # reservation stays as a liability (a timeout, a reset, a late result).
        if dispatch_claimed and not sent:
            try:
                settle(rid, cost, outcome="unknown", vault=vault)
            finally:
                from .operation_liveness import finish_preserving_error
                finish_preserving_error(lambda: mark_dispatch_finished(rid, vault=vault))
            raise TtsOutcomeUncertain(rid, "dispatch") from exc
        if isinstance(exc, TtsNotSent) or not sent:
            try:
                release(rid, f"{type(exc).__name__}: {exc}", vault=vault)
            finally:
                if dispatch_claimed:
                    from .operation_liveness import finish_preserving_error
                    finish_preserving_error(lambda: mark_dispatch_finished(rid, vault=vault))
                    dispatch_claimed = False
        else:
            try:
                settle(rid, cost, outcome="unknown", vault=vault)
            finally:
                from .operation_liveness import finish_preserving_error
                finish_preserving_error(lambda: mark_dispatch_finished(rid, vault=vault))
            raise TtsOutcomeUncertain(rid, "dispatch") from exc
        if isinstance(exc, (service_routes.ServiceRouteError, ProviderError)):
            raise TtsError(str(exc)) from exc
        raise
    # A result came back, so the work was done: its cost is owed from here on,
    # whatever the audio turns out to be. Invalid usage keeps the full estimate
    # as an unknown-outcome liability and cannot poison later cap arithmetic.
    inf = out.get("inference_status") if isinstance(out, dict) else None
    raw_actual = inf.get("cost") if isinstance(inf, dict) else None
    try:
        actual = cost if raw_actual is None else _finite_nonneg(raw_actual, "provider cost")
    except TtsNotSent as exc:
        try:
            settle(rid, cost, outcome="unknown", vault=vault)
        finally:
            if dispatch_claimed:
                from .operation_liveness import finish_preserving_error
                finish_preserving_error(lambda: mark_dispatch_finished(rid, vault=vault))
        raise TtsCostUnknown(rid) from exc
    try:
        settle(rid, actual, vault=vault)
    finally:
        if dispatch_claimed:
            from .operation_liveness import finish_preserving_error
            finish_preserving_error(lambda: mark_dispatch_finished(rid, vault=vault))
    audio = str(out.get("audio") or "")
    if not audio.startswith("data:audio"):
        raise TtsError(f"the model returned no audio ({str(out)[:200]})")
    mime, raw = _playable(audio)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{digest}.{AUDIO_EXT.get(mime, 'bin')}").write_bytes(raw)
    return {"audio": _data_uri(mime, raw), "cost_usd": actual, "cached": False,
            "spent_usd": round(so_far + actual, 6), "cap_usd": cap_usd(vault)}


def plan(text: str, model: str = "") -> dict[str, Any]:
    """What reading `text` would take: its chunks, characters and the most it could cost."""
    parts = chunks(speakable(text))
    chars = sum(len(p) for p in parts)
    price = PRICES.get(model or DEFAULT.split(":", 1)[1])
    return {"chunks": parts, "chars": chars,
            "estimate_usd": round(chars * price / 1_000_000, 6) if price is not None else None,
            "spent_usd": round(spent(), 6), "cap_usd": CAP_USD}
