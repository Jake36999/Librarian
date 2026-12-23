"""Key-safe DeepInfra media router with MF-019 cross-process spend cap enforcement.

Librarian Core acts strictly as the credential holder, contract validator, host
concurrency gate, and spend-cap ledger for external media-generation workflows
(`tts`, `music`, `video`, `video_processing`).  API keys are read only inside
this process from `route.key_env` and never returned, logged, or accepted from
callers.  Video orchestration and FFmpeg assembly live outside this module.
"""
from __future__ import annotations

import base64
import binascii
import contextlib
import hashlib
import http.client
import ipaddress
import json
import math
import mimetypes
import os
import re
import secrets
import socket
import struct
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path
from typing import Any, Callable, Mapping

from . import service_routes
from .providers import ProviderError
from .service_adapters import (
    MediaRequest,
    ServiceBinding,
    ServiceContractError,
    estimate_media_cost,
    music_request,
    parse_media_response,
    registry as service_registry,
    require_binding,
    tts_request,
    video_processing_request,
    video_request,
)
from .vault import Vault, jsonl_lines, now_iso

DEFAULT_CAP_USD = 5.00
LOCK_SECONDS = 10.0
BUSY_RETRIES = (2.0, 5.0, 10.0)
MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024
MAX_UPLOAD_BYTES = 256 * 1024 * 1024
MAX_REDIRECTS = 5
TIMEOUTS = {
    "tts": 120.0,
    "music": 300.0,
    "video": 600.0,
    "video_processing": 600.0,
}
AUDIO_EXT = {
    "audio/mp3": "mp3",
    "audio/mpeg": "mp3",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/ogg": "ogg",
    "audio/flac": "flac",
    "audio/opus": "opus",
}
_SAFE_AUDIO_EXTS = frozenset({"mp3", "wav", "ogg", "flac", "opus"})
_SAFE_VIDEO_EXTS = frozenset({"mp4", "webm", "mov", "mkv"})
_SAFE_STEM = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")
_WINDOWS_RESERVED_STEMS = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})


class MediaRouterError(RuntimeError):
    """A media call could not be completed or its charge status is unknown."""


class MediaNotSent(MediaRouterError):
    """The request was guaranteed not to have been charged (safe to release)."""


class MediaOutcomeUncertain(MediaRouterError):
    """Dispatch or a durable transition may have completed; reconcile before retrying."""

    code = "media_outcome_uncertain"

    def __init__(self, reservation_id: str, transition: str) -> None:
        self.reservation_id = reservation_id
        self.transition = transition
        self.effect_uncertain = True
        self.retryable = False
        super().__init__(f"media {transition} for reservation {reservation_id} is unconfirmed; "
                         "reconcile before retrying")


class MediaReplayUnavailable(MediaOutcomeUncertain):
    """The prior effect is accounted, but its generated result cannot be replayed."""

    code = "media_replay_result_unavailable"

    def __init__(self, reservation_id: str, transition: str) -> None:
        super().__init__(reservation_id, transition)
        self.effect_uncertain = False


class MediaTransitionConflict(MediaRouterError):
    code = "media_transition_conflict"

    def __init__(self, reservation_id: str, requested: str, recorded: str) -> None:
        self.reservation_id = reservation_id
        self.transition = requested
        self.recorded_transition = recorded
        super().__init__(f"media {requested} conflicts with recorded {recorded} "
                         f"for reservation {reservation_id}")


# ------------------------------------------------------------------ numeric & path safety

def _finite_nonneg(value: Any, label: str, *, err_cls: type[Exception] = MediaNotSent) -> float:
    if isinstance(value, bool):
        raise err_cls(f"{label} must be a finite non-negative number, not bool")
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise err_cls(f"{label} must be a finite non-negative number") from exc
    if not math.isfinite(num) or num < 0.0:
        raise err_cls(f"{label} must be a finite non-negative number")
    return num


def _scrub(text: str, secret: str) -> str:
    if secret and secret in text:
        return text.replace(secret, "[REDACTED]")
    return text


def _restricted_roots(vault: Vault | None) -> tuple[Path, ...]:
    from .keys import config_dir
    roots = [config_dir().expanduser().resolve()]
    if vault is not None:
        roots.append((vault.root / ".librarian").expanduser().resolve())
    return tuple(roots)


def _is_under_any(target: Path, roots: tuple[Path, ...]) -> bool:
    for root in roots:
        if target == root or target.is_relative_to(root):
            return True
    return False


def _validate_output_dir(output_dir: str | Path, vault: Vault) -> Path:
    raw = str(output_dir or "").strip()
    if not raw or "\x00" in raw:
        raise MediaNotSent("output_dir must be a valid non-empty directory path")
    resolved = Path(raw).expanduser().resolve()
    if resolved.exists() and not resolved.is_dir():
        raise MediaNotSent(f"output_dir points to an existing non-directory file: {resolved}")
    if _is_under_any(resolved, _restricted_roots(vault)):
        raise MediaNotSent("output_dir cannot target Librarian config or vault state directories")
    return resolved


def _validate_upload_file(key: str, raw_path: str, vault: Vault | None) -> Path:
    if not raw_path or "\x00" in raw_path:
        raise MediaNotSent(f"input file path for {key!r} is invalid")
    fpath = Path(raw_path).expanduser().resolve()
    if _is_under_any(fpath, _restricted_roots(vault)):
        raise MediaNotSent(f"input file for {key!r} is inside a restricted config/vault directory")
    if not fpath.is_file():
        raise MediaNotSent(f"input file for {key!r} not found: {fpath}")
    size = fpath.stat().st_size
    if size > MAX_UPLOAD_BYTES:
        raise MediaNotSent(f"input file for {key!r} exceeds {MAX_UPLOAD_BYTES} byte upload limit")
    return fpath


def _safe_header_token(value: str) -> str:
    return re.sub(r'["\r\n\x00\\]', "_", str(value))


# ------------------------------------------------------------------ spend cap

def ledger_path() -> Path:
    from .keys import config_dir
    return config_dir() / "media-spend.jsonl"


def cap_usd(vault: Vault | None = None) -> float:
    raw = vault.setting("media", "cap_usd") if vault is not None else None
    if raw is None or raw == "":
        return DEFAULT_CAP_USD
    if isinstance(raw, bool):
        return DEFAULT_CAP_USD
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_CAP_USD
    if not math.isfinite(value) or value < 0.0:
        return DEFAULT_CAP_USD
    return value


def _entries() -> list[dict[str, Any]]:
    path = ledger_path()
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in jsonl_lines(path.read_text(encoding="utf-8"))
        if line.strip()
    ]


def _ledger_amount(raw: Any) -> float:
    if isinstance(raw, bool):
        raise MediaRouterError("corrupt media spend ledger entry (bool amount)")
    val = float(raw or 0.0)
    if not math.isfinite(val) or val < 0.0:
        raise MediaRouterError("corrupt media spend ledger entry (non-finite or negative amount)")
    return val


def committed(entries: list[dict[str, Any]], *, vault: Vault | None = None) -> float:
    from .usage_log import vault_spend_key

    vkey = vault_spend_key(vault) if vault is not None else None
    total, reserved, settled, released = 0.0, {}, {}, set()
    for entry in entries:
        if vkey is not None and entry.get("vault") and entry.get("vault") != vkey:
            continue
        kind = entry.get("type", "charge")
        rid = str(entry.get("id") or "")
        if kind == "charge":
            total += _ledger_amount(entry.get("cost_usd"))
        elif kind == "reserve":
            reserved[rid] = _ledger_amount(entry.get("amount"))
        elif kind == "settle" and rid not in settled and rid not in released:
            settled[rid] = _ledger_amount(entry.get("cost_usd"))
        elif kind == "reconcile" and entry.get("disposition") == "charged":
            settled[rid] = _ledger_amount(entry.get("cost_usd"))
        elif kind == "reconcile" and entry.get("disposition") == "not_sent" and rid not in settled:
            released.add(rid)
        elif kind == "reconcile" and entry.get("disposition") == "not_sent":
            settled.pop(rid, None)
            released.add(rid)
        elif kind == "release" and rid not in settled:
            released.add(rid)
    open_ = sum(
        amount for rid, amount in reserved.items()
        if rid not in settled and rid not in released
    )
    return total + sum(settled.values()) + open_


def spent(*, vault: Vault | None = None) -> float:
    with _ledger():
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
        raise MediaOutcomeUncertain(str(entry.get("id") or ""),
                                    str(entry.get("type") or "append")) from exc


def _confirm_existing(rid: str, transition: str) -> None:
    try:
        with ledger_path().open("r+b") as handle:
            os.fsync(handle.fileno())
    except OSError as exc:
        raise MediaOutcomeUncertain(rid, transition) from exc


@contextlib.contextmanager
def _ledger() -> Any:
    from .coordination import FileLockTimeout, exclusive_file_lock
    try:
        with exclusive_file_lock(ledger_path().with_suffix(".lock"), timeout=LOCK_SECONDS):
            yield
    except FileLockTimeout as exc:
        raise MediaNotSent(
            "the media spend ledger is busy in another process; try again in a moment"
        ) from exc


def reserve(amount: float, service: str, model: str, *, limit: float, vault: Vault | None = None,
            session: str = "", request_key: str = "",
            request_fingerprint: str = "") -> tuple[str, float]:
    from .usage_log import BudgetCeilingError, external_budget_guard, vault_spend_key

    amt = _finite_nonneg(amount, "estimate_usd", err_cls=MediaNotSent)
    lim = _finite_nonneg(limit, "cap_usd", err_cls=MediaNotSent)
    vkey = vault_spend_key(vault) if vault is not None else ""
    try:
        guard = external_budget_guard(vault, amt, kind="media")
    except Exception:
        guard = contextlib.nullcontext()
    try:
        with guard:
            with _ledger():
                rows = _entries()
                if request_key:
                    previous = next((row for row in reversed(rows)
                                     if row.get("type") == "reserve"
                                     and row.get("request_key") == request_key), None)
                    if previous is not None:
                        prior_id = str(previous.get("id") or "")
                        if previous.get("request_fingerprint") != request_fingerprint:
                            raise MediaTransitionConflict(prior_id, "reserve", "different request")
                        terminal = next((row for row in reversed(rows)
                                         if row.get("id") == prior_id
                                         and row.get("type") in {"settle", "release", "reconcile"}), None)
                        if terminal is None:
                            raise MediaOutcomeUncertain(prior_id, "reserve")
                        released = (terminal.get("type") == "release"
                                    or terminal.get("type") == "reconcile"
                                    and terminal.get("disposition") == "not_sent")
                        if not released:
                            _confirm_existing(prior_id, str(terminal.get("type")))
                            raise MediaReplayUnavailable(prior_id, str(terminal.get("type")))
                so_far = committed(rows, vault=vault)
                if not math.isfinite(so_far) or so_far < 0.0:
                    raise MediaNotSent("media spend ledger is in an invalid state; refusing to spend")
                if so_far + amt > lim + 1e-12:
                    raise MediaNotSent(
                        f"media router has spent ${so_far:.4f} of its ${lim:.2f} cap; "
                        f"this call is estimated at ${amt:.4f}"
                    )
                rid = secrets.token_hex(8)
                entry = {
                    "type": "reserve", "id": rid, "amount": round(amt, 6),
                    "service": service, "model": model,
                }
                if vkey:
                    entry["vault"] = vkey
                if session:
                    entry["session"] = str(session)[:160]
                if request_key:
                    entry["request_key"] = request_key
                    entry["request_fingerprint"] = request_fingerprint
                _append(entry)
    except BudgetCeilingError as exc:
        raise MediaNotSent(str(exc)) from exc
    return rid, so_far


def _close(rid: str, entry: dict[str, Any], *, vault: Vault | None = None) -> bool:
    from .usage_log import ReservationTransitionConflict, vault_spend_key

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
                    raise MediaTransitionConflict(rid, str(entry.get("type")), "reconcile")
                _confirm_existing(rid, "reconcile")
                return False
            same = (terminal.get("type") == entry.get("type")
                    and all(terminal.get(key) == value for key, value in entry.items()
                            if key != "type"))
            if not same:
                raise MediaTransitionConflict(rid, str(entry.get("type")),
                                              str(terminal.get("type")))
            _confirm_existing(rid, str(terminal.get("type")))
            return False
        if not reserved:
            raise MediaOutcomeUncertain(rid, str(entry.get("type") or "close"))
        row_out = {**entry, "id": rid}
        for key in ("request_key", "request_fingerprint"):
            if reserved.get(key):
                row_out[key] = reserved[key]
        if vkey:
            row_out["vault"] = vkey
        if reserved.get("session"):
            row_out["session"] = reserved["session"]
        row_out["receipt"] = _receipt(rid, reserved, entry)
        _append(row_out)
    return True


_REVIEW_SERVICES = frozenset({"vision", "stt", "voice"})


def _receipt(rid: str, reserved: dict[str, Any], entry: dict[str, Any]) -> dict[str, Any]:
    """The contract-3 receipt for a settle or release row of this ledger."""
    from .usage_log import invocation_receipt
    charged = (entry.get("type") == "settle"
               or entry.get("type") == "reconcile" and entry.get("disposition") == "charged")
    outcome = str(entry.get("outcome") or
                  entry.get("disposition") or ("released" if not charged else ""))
    if outcome == "not_sent":
        outcome = "released"
    service = str(reserved.get("service") or "")
    return invocation_receipt(
        owner="review_router" if service in _REVIEW_SERVICES else "media_router",
        outcome=outcome,
        delivery=("delivered" if outcome == "charged" else "unknown") if charged else "not_sent",
        session=str(reserved.get("session") or ""), reservation_id=rid,
        cost_unit=service, estimated_usd=reserved.get("amount"),
        actual_usd=entry.get("cost_usd") if charged else 0.0,
        error=(None if outcome in ("charged", "released") else
               {"category": "delivery_unknown" if charged else "released",
                "detail": str(entry.get("why") or outcome)}),
        review_outcome=(("returned" if outcome == "charged" else "no_verdict")
                        if service in _REVIEW_SERVICES else ""))


def settle(rid: str, cost: float, outcome: str = "charged", *, vault: Vault | None = None,
           recovery_binding_sha256: str = "") -> bool:
    amt = _finite_nonneg(cost, "cost_usd", err_cls=MediaRouterError)
    entry: dict[str, Any] = {
        "type": "settle", "cost_usd": round(amt, 6), "outcome": outcome,
    }
    if recovery_binding_sha256:
        if not re.fullmatch(r"[0-9a-f]{64}", recovery_binding_sha256):
            raise MediaRouterError("invalid paid-output recovery binding")
        entry["recovery_binding_sha256"] = recovery_binding_sha256
    return _close_dispatch_after_financial(
        rid, entry, vault=vault)


def _video_recovery_binding(receipt: Mapping[str, Any], *, vault: Vault) -> str:
    """Bind recovery metadata to one vault reservation without storing signed URLs in the ledger."""
    from .usage_log import vault_spend_key

    urls = receipt.get("source_urls")
    if (not isinstance(urls, list) or not urls
            or any(not isinstance(url, str) or not url.startswith("https://") for url in urls)):
        raise MediaRouterError("paid video output has no valid recovery source")
    identity = {
        "reservation_id": str(receipt.get("reservation_id") or ""),
        "vault": vault_spend_key(vault),
        "request_key": str(receipt.get("request_key") or ""),
        "request_fingerprint": str(receipt.get("request_fingerprint") or ""),
        "service": str(receipt.get("service") or ""),
        "model": str(receipt.get("model") or ""),
        "provider_request_id": str(receipt.get("provider_request_id") or ""),
        "media_kind": str(receipt.get("media_kind") or ""),
        "output_format": str(receipt.get("output_format") or ""),
        "source_urls": urls,
        "cost_usd": round(_finite_nonneg(receipt.get("cost_usd"), "cost_usd",
                                           err_cls=MediaRouterError), 6),
        "estimate_usd": round(_finite_nonneg(receipt.get("estimate_usd"), "estimate_usd",
                                              err_cls=MediaRouterError), 6),
    }
    if not identity["reservation_id"] or identity["media_kind"] != "video":
        raise MediaRouterError("paid video recovery identity is incomplete")
    return hashlib.sha256(json.dumps(
        identity, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")).hexdigest()


def _record_provider_result(rid: str, binding: str, cost: float, *, vault: Vault) -> None:
    """Retain provider-result correlation in the existing media ledger."""
    from .usage_log import vault_spend_key

    vkey = vault_spend_key(vault)
    with _ledger():
        rows = _entries()
        reserves = [row for row in rows if row.get("id") == rid and row.get("type") == "reserve"]
        if len(reserves) != 1 or reserves[0].get("vault") != vkey:
            raise MediaTransitionConflict(rid, "provider_result", "reservation or vault mismatch")
        reserve_row = reserves[0]
        if not any(row.get("id") == rid and row.get("type") == "dispatch" for row in rows):
            raise MediaTransitionConflict(rid, "provider_result", "dispatch missing")
        found = [row for row in rows if row.get("id") == rid and row.get("type") == "provider_result"]
        amount = round(_finite_nonneg(cost, "cost_usd", err_cls=MediaRouterError), 6)
        if found:
            if any(row.get("binding_sha256") != binding or row.get("cost_usd") != amount
                   for row in found):
                raise MediaTransitionConflict(rid, "provider_result", "different provider result")
            _confirm_existing(rid, "provider_result")
            return
        entry: dict[str, Any] = {
            "type": "provider_result", "id": rid, "binding_sha256": binding,
            "cost_usd": amount,
        }
        for key in ("vault", "request_key", "request_fingerprint", "service", "model", "session"):
            if reserve_row.get(key):
                entry[key] = reserve_row[key]
        _append(entry)


def _video_recovery_evidence(receipt: Mapping[str, Any], *, vault: Vault,
                             request_key: str, request_fingerprint: str,
                             service: str, model: str) -> tuple[str, dict[int, str]]:
    rid = str(receipt.get("reservation_id") or "")
    binding = _video_recovery_binding(receipt, vault=vault)
    if (receipt.get("request_key") != request_key
            or receipt.get("request_fingerprint") != request_fingerprint
            or receipt.get("service") != service or receipt.get("model") != model):
        raise MediaTransitionConflict(rid, "receipt", "different request")
    from .financial_outcomes import terminal_outcome
    from .usage_log import vault_spend_key

    vkey = vault_spend_key(vault)
    with _ledger():
        rows = _entries()
        reserves = [row for row in rows if row.get("id") == rid and row.get("type") == "reserve"]
        if len(reserves) != 1:
            raise MediaTransitionConflict(rid, "receipt", "reservation missing or duplicated")
        reserve_row = reserves[0]
        if (reserve_row.get("vault") != vkey
                or reserve_row.get("request_key") != request_key
                or reserve_row.get("request_fingerprint") != request_fingerprint
                or reserve_row.get("service") != service or reserve_row.get("model") != model):
            raise MediaTransitionConflict(rid, "receipt", "vault or reservation identity mismatch")
        terminals = [row for row in rows if row.get("id") == rid
                     and row.get("type") in {"settle", "release", "reconcile"}]
        if not terminals:
            raise MediaTransitionConflict(rid, "receipt", "financial terminal is not confirmed")
        terminal = terminals[-1]
        disposition, amount = terminal_outcome(terminal, "cost_usd")
        expected_cost = round(_finite_nonneg(receipt.get("cost_usd"), "cost_usd",
                                              err_cls=MediaRouterError), 6)
        expected_estimate = round(_finite_nonneg(receipt.get("estimate_usd"), "estimate_usd",
                                                  err_cls=MediaRouterError), 6)
        reserved_estimate = round(_finite_nonneg(reserve_row.get("amount"), "estimate_usd",
                                                  err_cls=MediaRouterError), 6)
        if expected_estimate != reserved_estimate:
            raise MediaTransitionConflict(rid, "receipt", "reservation estimate mismatch")
        if disposition != "charged" or amount is None or round(float(amount), 6) != expected_cost:
            raise MediaTransitionConflict(rid, "receipt", "financial disposition mismatch")
        if terminal.get("vault") != vkey or terminal.get("recovery_binding_sha256") != binding:
            raise MediaTransitionConflict(rid, "receipt", "financial binding mismatch")
        provider_results = [row for row in rows if row.get("id") == rid
                            and row.get("type") == "provider_result"]
        if any(row.get("binding_sha256") != binding or
               round(float(row.get("cost_usd") or 0.0), 6) != expected_cost
               for row in provider_results):
            raise MediaTransitionConflict(rid, "receipt", "provider result mismatch")
        outputs: dict[int, str] = {}
        for row in rows:
            if row.get("id") != rid or row.get("type") != "video_output":
                continue
            if row.get("binding_sha256") != binding:
                raise MediaTransitionConflict(rid, "receipt", "output binding mismatch")
            index = row.get("index")
            digest = row.get("sha256")
            if (not isinstance(index, int) or isinstance(index, bool) or index < 0
                    or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
                raise MediaRouterError("stored paid video output evidence is malformed")
            if index in outputs and outputs[index] != digest:
                raise MediaTransitionConflict(rid, "receipt", "contradictory output evidence")
            outputs[index] = digest
        _confirm_existing(rid, str(terminal.get("type") or "settle"))
        return binding, outputs


def _record_video_output(rid: str, index: int, digest: str, binding: str, *,
                         vault: Vault) -> None:
    from .usage_log import vault_spend_key

    if index < 0 or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise MediaRouterError("invalid paid video output evidence")
    vkey = vault_spend_key(vault)
    with _ledger():
        rows = _entries()
        reserves = [row for row in rows if row.get("id") == rid and row.get("type") == "reserve"]
        terminals = [row for row in rows if row.get("id") == rid
                     and row.get("type") in {"settle", "reconcile"}]
        if (len(reserves) != 1 or reserves[0].get("vault") != vkey or not terminals
                or terminals[-1].get("recovery_binding_sha256") != binding):
            raise MediaTransitionConflict(rid, "video_output", "financial binding missing")
        found = [row for row in rows if row.get("id") == rid
                 and row.get("type") == "video_output" and row.get("index") == index]
        if found:
            if any(row.get("binding_sha256") != binding or row.get("sha256") != digest
                   for row in found):
                raise MediaTransitionConflict(rid, "video_output", "different output bytes")
            _confirm_existing(rid, "video_output")
            return
        _append({"type": "video_output", "id": rid, "vault": vkey,
                 "index": index, "sha256": digest, "binding_sha256": binding})


def release(rid: str, why: str, *, vault: Vault | None = None) -> bool:
    return _close_dispatch_after_financial(
        rid, {"type": "release", "why": str(why)[:200]}, vault=vault)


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
                forget_current("media:" + (vault_spend_key(vault) if vault is not None else ""), rid)


def mark_dispatched(rid: str, *, vault: Vault | None = None) -> bool:
    """Durably claim the provider boundary using the media ledger owner."""
    from .operation_liveness import current_owner, remember_finished, remember_started
    from .usage_log import vault_spend_key

    vkey = vault_spend_key(vault) if vault is not None else ""
    scope = "media:" + vkey
    with _ledger():
        rows = _entries()
        reserve_row = next((row for row in reversed(rows)
                            if row.get("id") == rid and row.get("type") == "reserve"), None)
        terminal = next((row for row in reversed(rows)
                         if row.get("id") == rid
                         and row.get("type") in {"settle", "release", "reconcile"}), None)
        if reserve_row is None or (reserve_row.get("vault") and reserve_row.get("vault") != vkey):
            raise MediaTransitionConflict(rid, "dispatch", "missing")
        if terminal is not None:
            raise MediaTransitionConflict(rid, "dispatch", str(terminal.get("type")))
        if any(row.get("id") == rid and row.get("type") == "reconcile_note" for row in rows):
            raise MediaTransitionConflict(rid, "dispatch", "reconciliation already recorded")
        prior = next((row for row in reversed(rows)
                      if row.get("id") == rid and row.get("type") == "dispatch"), None)
        if prior is not None:
            owner = current_owner()
            if (int(prior.get("pid") or -1) == owner["pid"]
                    and prior.get("process_start") == owner.get("process_start")):
                try:
                    _confirm_existing(rid, "dispatch")
                except MediaOutcomeUncertain as exc:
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
            # The provider callback has not started if this durable claim failed.
            remember_finished(scope, rid, owner)
            raise
        remember_started(scope, rid, owner)
        return True


def mark_dispatch_finished(rid: str, *, vault: Vault | None = None) -> bool:
    from .operation_liveness import current_owner, finish_current, remember_finished
    from .usage_log import vault_spend_key

    vkey = vault_spend_key(vault) if vault is not None else ""
    scope = "media:" + vkey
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
            raise MediaTransitionConflict(rid, "dispatch_finished", "wrong vault")
        if (int(dispatch.get("pid") or -1) != owner["pid"]
                or dispatch.get("process_start") != owner.get("process_start")):
            raise MediaTransitionConflict(rid, "dispatch_finished", "not the owner")
        remember_finished(scope, rid, dispatch)
        try:
            _append({"type": "dispatch_finished", "id": rid})
        except BaseException:
            raise
        return True


def reconcile(rid: str, disposition: str, cost: float | None, *, evidence: str,
              authorized_by: str, vault: Vault | None = None) -> bool:
    """Record a person's durable resolution through the media reservation owner."""
    if disposition not in {"charged", "not_sent", "unknown"}:
        raise MediaRouterError("financial disposition must be charged, not_sent or unknown")
    amount = (round(_finite_nonneg(cost, "cost_usd", err_cls=MediaRouterError), 6)
              if disposition == "charged" else 0.0 if disposition == "not_sent" else None)
    proof = str(evidence or "").strip()
    actor = str(authorized_by or "").strip()
    if not proof or len(proof) > 4000 or not actor:
        raise MediaRouterError("person evidence and an authorization identity are required")
    evidence_hash = hashlib.sha256(proof.encode("utf-8")).hexdigest()
    reconciliation_id = hashlib.sha256(json.dumps(
        [rid, disposition, amount, evidence_hash], separators=(",", ":")
    ).encode("utf-8")).hexdigest()
    from .usage_log import vault_spend_key

    vkey = vault_spend_key(vault) if vault is not None else ""
    with _ledger():
        rows = _entries()
        reserve_row = next((row for row in reversed(rows)
                            if row.get("id") == rid and row.get("type") == "reserve"), None)
        terminal = next((row for row in reversed(rows)
                         if row.get("id") == rid
                         and row.get("type") in {"settle", "release", "reconcile"}), None)
        if reserve_row is None or (reserve_row.get("vault") and reserve_row.get("vault") != vkey):
            raise MediaTransitionConflict(rid, "reconcile", "missing")
        dispatch = next((row for row in reversed(rows)
                         if row.get("id") == rid and row.get("type") == "dispatch"), None)
        provider_result = next((row for row in reversed(rows)
                                if row.get("id") == rid and row.get("type") == "provider_result"), None)
        if provider_result is not None:
            recorded_cost = round(_finite_nonneg(provider_result.get("cost_usd"), "cost_usd",
                                                  err_cls=MediaRouterError), 6)
            if disposition == "not_sent" or disposition == "charged" and amount != recorded_cost:
                raise MediaTransitionConflict(rid, "reconcile", "provider result is already recorded")
        if dispatch is not None and terminal is None:
            from .operation_liveness import dispatch_is_active
            if dispatch_is_active(rows, "media:" + vkey, rid):
                raise MediaTransitionConflict(rid, "reconcile", "provider operation is active")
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
                    forget_current("media:" + vkey, rid)
                return False
            raise MediaTransitionConflict(rid, "reconcile", "reconciled")
        if terminal is not None:
            from .financial_outcomes import terminal_outcome
            prior, prior_cost = terminal_outcome(terminal, "cost_usd")
            if prior != "unknown" and (prior != disposition or
                    prior == "charged" and float(prior_cost) != float(amount)):
                raise MediaTransitionConflict(rid, "reconcile", str(terminal.get("type")))
            _confirm_existing(rid, str(terminal.get("type") or "reconcile"))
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
        if provider_result is not None and disposition == "charged":
            row["recovery_binding_sha256"] = provider_result.get("binding_sha256", "")
        if disposition != "unknown":
            row["outcome"] = "charged" if disposition == "charged" else "released"
            row["receipt"] = _receipt(rid, reserve_row, row)
        _append(row)
        if disposition != "unknown":
            from .operation_liveness import forget_current
            forget_current("media:" + vkey, rid)
        return True


# ------------------------------------------------------------------ transport

def _encode_multipart(fields: Mapping[str, Any], files: Mapping[str, str],
                      *, vault: Vault | None = None,
                      upload_manifest: list[dict[str, Any]] | None = None) -> tuple[str, bytes]:
    boundary = f"----LibrarianMedia{secrets.token_hex(12)}"
    chunks: list[bytes] = []
    for key, value in fields.items():
        if value is None:
            continue
        if isinstance(value, bool):
            encoded = "true" if value else "false"
        elif isinstance(value, (dict, list)):
            encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
        else:
            encoded = str(value)
        safe_key = _safe_header_token(key)
        chunks.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{safe_key}"\r\n\r\n'
            f"{encoded}\r\n".encode("utf-8")
        )
    for key, raw_path in files.items():
        fpath = _validate_upload_file(key, raw_path, vault)
        ctype = mimetypes.guess_type(fpath.name)[0] or "application/octet-stream"
        data = fpath.read_bytes()
        safe_key = _safe_header_token(key)
        safe_name = _safe_header_token(fpath.name)
        if upload_manifest is not None:
            upload_manifest.append({"field": safe_key, "filename": safe_name,
                                    "content_type": ctype, "size": len(data),
                                    "sha256": hashlib.sha256(data).hexdigest()})
        chunks.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{safe_key}"; filename="{safe_name}"\r\n'
            f"Content-Type: {ctype}\r\n\r\n".encode("utf-8")
        )
        chunks.append(data)
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return f"multipart/form-data; boundary={boundary}", b"".join(chunks)


def _send_http(url: str, content_type: str, body: bytes, key: str, timeout: float,
               sleep: Callable[[float], None] | None = None) -> dict[str, Any]:
    pauses = list(BUSY_RETRIES)
    while True:
        req = urllib.request.Request(
            url, data=body, method="POST",
            headers={"Authorization": f"Bearer {key}", "Content-Type": content_type},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw_text = resp.read().decode("utf-8")
            return json.loads(raw_text)
        except urllib.error.HTTPError as exc:
            detail = _scrub(exc.read().decode("utf-8", "replace")[:400], key)
            if exc.code in (429, 503) and pauses:
                (sleep or time.sleep)(pauses.pop(0))
                continue
            err_cls = MediaNotSent if exc.code < 500 or exc.code in (429, 503) else MediaRouterError
            raise err_cls(f"DeepInfra HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            err_cls = MediaNotSent if isinstance(exc.reason, (ConnectionRefusedError, socket.gaierror)) else MediaRouterError
            raise err_cls(f"DeepInfra request failed: {_scrub(str(exc.reason), key)}") from exc
        except (TimeoutError, ConnectionError, http.client.HTTPException) as exc:
            raise MediaRouterError(f"DeepInfra request timed out or dropped: {_scrub(str(exc), key)}") from exc
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise MediaRouterError(f"DeepInfra returned malformed JSON: {exc}") from exc


def _check_public_ip(addr: str, host: str) -> None:
    ip = ipaddress.ip_address(addr.split("%", 1)[0])
    if (
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        raise MediaRouterError(f"blocked unsafe remote address for download host {host!r}")


def _validate_remote_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise MediaRouterError(f"unsafe media download URL scheme or host: {parsed.scheme!r} (only https:// allowed)")
    host = parsed.hostname
    try:
        _check_public_ip(host, host)
        return url
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise MediaRouterError(f"could not resolve media download host {host!r}: {exc}") from exc
    if not infos:
        raise MediaRouterError(f"media download host {host!r} resolved to no addresses")
    for _, _, _, _, sockaddr in infos:
        _check_public_ip(str(sockaddr[0]), host)
    return url


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, max_redirects: int = MAX_REDIRECTS) -> None:
        self._max_redirects = max_redirects
        self._count = 0

    def redirect_request(self, req: urllib.request.Request, fp: Any, code: int, msg: str,
                         headers: Any, newurl: str) -> urllib.request.Request | None:
        self._count += 1
        if self._count > self._max_redirects:
            raise MediaRouterError("media download exceeded maximum redirect hops")
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        _validate_remote_url(resolved)
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _download_bytes(url: str, timeout: float = 180.0, *, max_bytes: int = MAX_DOWNLOAD_BYTES) -> bytes:
    if url.startswith("data:"):
        head, sep, payload = url.partition(",")
        if not sep:
            raise MediaRouterError("malformed data: URI in provider media output (missing comma)")
        try:
            raw = base64.b64decode(re.sub(r"\s+", "", payload), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise MediaRouterError(f"invalid base64 data URI in media output: {exc}") from exc
        if not raw:
            raise MediaRouterError("provider returned an empty data: media payload")
        if len(raw) > max_bytes:
            raise MediaRouterError(f"provider media payload exceeds {max_bytes} byte limit")
        return raw

    _validate_remote_url(url)
    opener = urllib.request.build_opener(_SafeRedirectHandler())
    req = urllib.request.Request(url, method="GET")
    try:
        with opener.open(req, timeout=timeout) as resp:
            chunks: list[bytes] = []
            total = 0
            while True:
                piece = resp.read(65536)
                if not piece:
                    break
                total += len(piece)
                if total > max_bytes:
                    raise MediaRouterError(f"media download exceeded {max_bytes} byte limit")
                chunks.append(piece)
            return b"".join(chunks)
    except MediaRouterError:
        raise
    except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
        raise MediaRouterError(f"failed to download media output from provider: {exc}") from exc


def _wav_wrap(pcm: bytes, rate: int, channels: int = 1, width: int = 2) -> bytes:
    size = len(pcm)
    return (
        b"RIFF" + struct.pack("<I", 36 + size) + b"WAVEfmt "
        + struct.pack("<IHHIIHH", 16, 1, channels, rate, rate * channels * width,
                      channels * width, width * 8)
        + b"data" + struct.pack("<I", size) + pcm
    )


def _decode_audio(audio_data: str, default_ext: str = "mp3") -> tuple[str, bytes]:
    if audio_data.startswith("data:"):
        head, sep, b64 = audio_data.partition(",")
        if not sep:
            raise MediaRouterError("malformed audio data: URI (missing comma)")
        try:
            raw = base64.b64decode(re.sub(r"\s+", "", b64), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise MediaRouterError(f"invalid base64 audio payload: {exc}") from exc
        if not raw:
            raise MediaRouterError("provider returned an empty audio payload")
        parts = [p.strip() for p in head[len("data:"):].split(";")]
        mime = parts[0].lower()
        if mime in ("audio/pcm", "audio/l16", "audio/raw"):
            rate = 24000
            for part in parts[1:]:
                if part.lower().startswith("rate="):
                    try:
                        rate = int(part.split("=", 1)[1].strip())
                    except ValueError as exc:
                        raise MediaRouterError(f"invalid PCM sample rate {part!r}") from exc
                    if rate <= 0:
                        raise MediaRouterError(f"invalid PCM sample rate {rate}")
            return "wav", _wav_wrap(raw, rate)
        ext = AUDIO_EXT.get(mime, (default_ext or "mp3").lstrip(".").lower())
        if ext not in _SAFE_AUDIO_EXTS:
            raise MediaRouterError(f"unsafe or unsupported audio output_format {ext!r}")
        return ext, raw

    try:
        raw = base64.b64decode(re.sub(r"\s+", "", audio_data), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise MediaRouterError(f"invalid base64 audio payload: {exc}") from exc
    if not raw:
        raise MediaRouterError("provider returned an empty audio payload")
    ext = (default_ext or "mp3").lstrip(".").lower()
    if ext == "pcm":
        return "wav", _wav_wrap(raw, 24000)
    if ext not in _SAFE_AUDIO_EXTS:
        raise MediaRouterError(f"unsafe or unsupported audio output_format {ext!r}")
    return ext, raw


def _safe_stem(stem: str, service: str) -> str:
    if not stem:
        return f"{service}_{secrets.token_hex(6)}"
    if not _SAFE_STEM.fullmatch(stem) or ".." in stem or stem.endswith((".", " ")):
        raise MediaNotSent(f"invalid filename_stem {stem!r}; use alphanumerics, '-', '_', '.' only")
    if stem.split(".", 1)[0].upper() in _WINDOWS_RESERVED_STEMS:
        raise MediaNotSent(f"invalid filename_stem {stem!r}; Windows reserved device name")
    return stem


def _request_receipt_path(out_root: Path, request_key: str) -> Path:
    return out_root / f".librarian-media-{request_key}.receipt.json"


def _write_request_receipt(path: Path, receipt: dict[str, Any], *, replace: bool = False) -> None:
    from .coordination import atomic_write_text

    atomic_write_text(
        path, json.dumps(receipt, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        durable_create=not replace, durable_replace=replace,
    )


def _recover_video_receipt(
        out_root: Path, *, receipt: dict[str, Any], request_key: str,
        request_fingerprint: str, service: str, model: str, stem: str,
        download: Callable[[str, float], bytes] | None, vault: Vault) -> dict[str, Any]:
    """Finish a paid video download from the receipt for the same immutable request."""
    rid = str(receipt.get("reservation_id") or "")
    if receipt.get("media_kind") != "video":
        raise MediaRouterError("stored media request receipt has an unsupported output kind")
    extension = str(receipt.get("output_format") or "").lstrip(".").lower()
    urls = receipt.get("source_urls")
    if (extension not in _SAFE_VIDEO_EXTS or not isinstance(urls, list) or not urls
            or any(not isinstance(url, str) or not url.startswith("https://") for url in urls)):
        raise MediaRouterError(
            "stored paid media receipt is incomplete; preserve it and do not re-run the paid call")
    binding, verified_outputs = _video_recovery_evidence(
        receipt, vault=vault, request_key=request_key,
        request_fingerprint=request_fingerprint, service=service, model=model)
    output_hashes = receipt.get("output_sha256")
    if not isinstance(output_hashes, list) or len(output_hashes) > len(urls):
        raise MediaTransitionConflict(rid, "receipt", "malformed output hash list")
    for index, digest in enumerate(output_hashes):
        if digest == "":
            continue
        if (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or verified_outputs.get(index) != digest):
            raise MediaTransitionConflict(rid, "receipt", "output hash is not ledger-confirmed")
    output_hashes = list(output_hashes)
    written: list[str] = []
    from .coordination import atomic_write_bytes

    for index, url in enumerate(urls):
        suffix = "" if len(urls) == 1 else f"_{index + 1}"
        destination = (out_root / f"{stem}{suffix}.{extension}").resolve()
        if not destination.is_relative_to(out_root):
            raise MediaRouterError("resolved output path escaped output_dir")
        expected = verified_outputs.get(index, "")
        if destination.exists():
            if not destination.is_file() or not expected:
                raise MediaTransitionConflict(rid, "output", "occupied destination has no matching evidence")
            try:
                actual = hashlib.sha256(destination.read_bytes()).hexdigest()
            except OSError:
                actual = ""
            if actual == expected:
                while len(output_hashes) <= index:
                    output_hashes.append("")
                output_hashes[index] = expected
                receipt["output_sha256"] = output_hashes
                if request_key:
                    _write_request_receipt(
                        _request_receipt_path(out_root, request_key), receipt, replace=True)
                written.append(str(destination))
                continue
            raise MediaTransitionConflict(rid, "output", "destination differs from confirmed paid bytes")

        try:
            raw_bytes = (download or _download_bytes)(url, 180.0)
        except Exception as exc:
            raise MediaRouterError(
                f"download recovery failed after the call was charged; the paid request receipt "
                f"is retained and no provider request was sent ({type(exc).__name__})") from exc
        if not isinstance(raw_bytes, bytes) or not raw_bytes:
            raise MediaRouterError("download recovery returned no media bytes; no provider request was sent")
        digest = hashlib.sha256(raw_bytes).hexdigest()
        if expected and digest != expected:
            raise MediaTransitionConflict(rid, "output", "download differs from confirmed paid bytes")
        if not expected:
            _record_video_output(rid, index, digest, binding, vault=vault)
            verified_outputs[index] = digest
        try:
            atomic_write_bytes(destination, raw_bytes, durable_create=True)
        except FileExistsError as exc:
            try:
                actual = hashlib.sha256(destination.read_bytes()).hexdigest()
            except OSError:
                actual = ""
            if actual != digest:
                raise MediaTransitionConflict(
                    rid, "output", "destination was created with different bytes") from exc
        except Exception as exc:
            from .coordination import DurableWriteUncertain
            if isinstance(exc, DurableWriteUncertain):
                raise MediaOutcomeUncertain(rid, "output_publication") from exc
            raise
        while len(output_hashes) <= index:
            output_hashes.append("")
        output_hashes[index] = digest
        receipt["output_sha256"] = output_hashes
        _write_request_receipt(
            _request_receipt_path(out_root, request_key), receipt, replace=True)
        written.append(str(destination))

    return {
        "service": service,
        "model": model,
        "media_kind": "video",
        "output_format": extension,
        "primary_path": written[0],
        "output_paths": written,
        "source_urls": list(urls),
        "duration_seconds": receipt.get("duration_seconds"),
        "words": list(receipt.get("words") or []),
        "request_id": str(receipt.get("provider_request_id") or ""),
        "estimate_usd": float(receipt.get("estimate_usd") or 0.0),
        "cost_usd": float(receipt.get("cost_usd") or 0.0),
        "spent_usd": spent(vault=vault),
        "cap_usd": cap_usd(vault),
        "recovered_paid_output": True,
    }


def _build_request(service: str, model: str, params: Mapping[str, Any],
                   files: Mapping[str, str] | None = None
                   ) -> tuple[MediaRequest, ServiceBinding, dict[str, Any]]:
    kind = str(service or "").strip().casefold()
    args = dict(params or {})
    clean_files = {str(k): str(v) for k, v in (files or {}).items() if v}
    if kind == "tts":
        if clean_files:
            raise ServiceContractError("tts uses application/json and does not accept multipart files")
        text = str(args.pop("text", "") or args.pop("input", "") or "")
        if not text:
            raise ServiceContractError("tts requires non-empty 'text' (or 'input')")
        selected_pre = require_binding("tts", "deepinfra", model)
        contract = selected_pre.expectation
        assert contract is not None
        allowed_set = frozenset(contract.allowed_params)
        voice = ""
        # Preserve distinct `voice` vs `voice_id` when both are declared (e.g. Qwen3-TTS, HiggsAudioV2.5).
        if "voice" in args and (contract.voice_field == "voice" or "voice" not in allowed_set):
            voice = str(args.pop("voice") or "")
        elif "preset_voice" in args and (contract.voice_field == "preset_voice" or "preset_voice" not in allowed_set):
            voice = str(args.pop("preset_voice") or "")
        elif contract.voice_field and contract.voice_field in args:
            voice = str(args.pop(contract.voice_field) or "")
        out_fmt = str(args.pop("output_format", "") or args.pop("response_format", "") or "")
        body, selected = tts_request("deepinfra", model, text, voice=voice,
                                     output_format=out_fmt, extra=args or None)
        req = MediaRequest("tts", "deepinfra", selected.model_id, "application/json", body, {})
        return req, selected, {**body, "_text": text}
    if kind == "music":
        if clean_files:
            raise ServiceContractError("music uses application/json and does not accept multipart files")
        prompt = str(args.pop("prompt", "") or "")
        req, selected = music_request("deepinfra", model, prompt, params=args or None)
        return req, selected, dict(req.fields)
    if kind == "video":
        prompt = str(args.pop("prompt", "") or "")
        req, selected = video_request("deepinfra", model, prompt, params=args or None, files=clean_files or None)
        return req, selected, dict(req.fields)
    if kind == "video_processing":
        selected_pre = require_binding("video_processing", "deepinfra", model)
        contract = selected_pre.expectation
        assert contract is not None
        in_field = contract.input_field or "video"
        extra_file_keys = sorted(set(clean_files) - {in_field})
        if extra_file_keys:
            raise ServiceContractError(
                f"{model} does not accept multipart file field(s): {', '.join(extra_file_keys)}")
        if clean_files and (contract.content_type or "application/json") != "multipart/form-data":
            raise ServiceContractError(
                f"{model} uses {contract.content_type or 'application/json'} and does not accept multipart files")
        video = str(args.pop(in_field, "") or args.pop("video", "") or "")
        if video and in_field in clean_files:
            raise ServiceContractError(f"{model} {in_field!r} cannot appear in both params and files")
        if not video and in_field in clean_files:
            video = clean_files[in_field]
        est_args = dict(args)
        req, selected = video_processing_request("deepinfra", model, video, params=args or None)
        return req, selected, {**req.fields, **est_args}
    raise ServiceContractError(f"unsupported media service {service!r}")


# ------------------------------------------------------------------ public API

def list_models(vault: Vault | None = None, *, service: str = "",
                today: date | None = None) -> dict[str, Any]:
    """List reviewed/observed DeepInfra media contracts and current spend cap."""
    wanted = str(service or "").strip().casefold()
    allowed_kinds = service_routes.ALL_MEDIA_SERVICES
    if wanted and wanted not in allowed_kinds:
        raise MediaNotSent(f"service must be one of {', '.join(allowed_kinds)}")
    models = []
    for row in service_registry().records:
        if row.provider != "deepinfra" or row.status == "deprecated":
            continue
        if row.service not in allowed_kinds:
            continue
        if wanted and row.service != wanted:
            continue
        models.append({
            "id": row.id,
            "service": row.service,
            "model_id": row.model_id,
            "status": row.status,
            "content_type": row.content_type or "application/json",
            "input_field": row.input_field,
            "price_unit": row.price_unit or ("per_million_chars" if row.service == "tts" else "per_second"),
            "price_per_million": row.price_per_million,
            "price_estimate_usd": row.price_estimate_usd,
            "price_current": row.price_is_current(today),
            "price_expires_on": row.price_expires_on,
            "default_duration_s": row.default_duration_s,
            "max_input_chars": row.max_input_chars,
            "required_params": list(row.required_params),
            "allowed_params": list(row.allowed_params),
            "source_url": row.source_url,
        })
    return {
        "models": models,
        "count": len(models),
        "spent_usd": round(spent(vault=vault), 6),
        "cap_usd": cap_usd(vault),
    }


def estimate(vault: Vault, *, service: str, model: str,
             params: Mapping[str, Any] | None = None,
             files: Mapping[str, str] | None = None,
             today: date | None = None) -> dict[str, Any]:
    """Validate request contract and compute conservative pre-flight USD estimate."""
    try:
        req, selected, est_params = _build_request(service, model, params or {}, files)
        est_usd = estimate_media_cost(
            selected, est_params, text=str(est_params.get("_text") or ""), today=today,
        )
    except ServiceContractError as exc:
        raise MediaNotSent(str(exc)) from exc
    so_far = spent(vault=vault)
    limit = cap_usd(vault)
    return {
        "service": req.service,
        "provider": req.provider,
        "model": req.model_id,
        "status": selected.status,
        "content_type": req.content_type,
        "estimate_usd": round(est_usd, 6),
        "spent_usd": round(so_far, 6),
        "cap_usd": limit,
        "remaining_usd": round(max(0.0, limit - so_far), 6),
        "within_cap": (so_far + est_usd) <= limit + 1e-12,
    }


def invoke(vault: Vault, *, service: str, model: str,
           params: Mapping[str, Any] | None = None,
           files: Mapping[str, str] | None = None,
           output_dir: str | Path,
           filename_stem: str = "",
           max_cost_usd: float | None = None,
           request_id: str = "",
           send: Callable[[str, str, bytes, str, float], dict[str, Any]] | None = None,
           download: Callable[[str, float], bytes] | None = None,
           today: date | None = None) -> dict[str, Any]:
    """Execute one contract-validated media generation call through Librarian Core."""
    stem = _safe_stem(filename_stem, service)
    out_root = _validate_output_dir(output_dir, vault)
    if max_cost_usd is not None:
        max_cost_val: float | None = _finite_nonneg(max_cost_usd, "max_cost_usd", err_cls=MediaNotSent)
    else:
        max_cost_val = None

    try:
        req, selected, est_params = _build_request(service, model, params or {}, files)
        est_usd = _finite_nonneg(
            estimate_media_cost(selected, est_params, text=str(est_params.get("_text") or ""), today=today),
            "estimate_usd", err_cls=MediaNotSent,
        )
    except ServiceContractError as exc:
        raise MediaNotSent(str(exc)) from exc

    # Encode payload & verify local input files (existence, size, restricted paths) BEFORE reserving money.
    upload_manifest: list[dict[str, Any]] = []
    if req.content_type == "multipart/form-data":
        wire_ctype, wire_body = _encode_multipart(
            req.fields, req.files, vault=vault, upload_manifest=upload_manifest)
    else:
        wire_ctype = "application/json"
        try:
            wire_body = json.dumps(req.fields, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise MediaNotSent(f"request payload is not valid JSON: {exc}") from exc

    request_key = request_fingerprint = ""
    if request_id:
        request_fingerprint = hashlib.sha256(json.dumps(
            {"service": req.service, "model": req.model_id, "fields": req.fields,
             "uploads": upload_manifest},
            sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
        ).encode("utf-8")).hexdigest()
        request_key = hashlib.sha256(("media|" + str(request_id)).encode("utf-8")).hexdigest()

    if request_key:
        request_receipt_path = _request_receipt_path(out_root, request_key)
        if request_receipt_path.exists():
            try:
                request_receipt = json.loads(request_receipt_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise MediaRouterError(
                    "the prior paid media receipt cannot be read; preserve it and do not re-run "
                    "the paid call") from exc
            if not isinstance(request_receipt, dict):
                raise MediaRouterError(
                    "the prior paid media receipt is malformed; preserve it and do not re-run "
                    "the paid call")
            recovery_stem = stem
            if not filename_stem:
                stored_stem = request_receipt.get("output_stem")
                if isinstance(stored_stem, str) and stored_stem:
                    recovery_stem = _safe_stem(stored_stem, req.service)
            return _recover_video_receipt(
                out_root, receipt=request_receipt, request_key=request_key,
                request_fingerprint=request_fingerprint, service=req.service,
                model=req.model_id, stem=recovery_stem, download=download, vault=vault)

    if max_cost_val is not None and est_usd > max_cost_val + 1e-12:
        raise MediaNotSent(
            f"estimated cost ${est_usd:.4f} exceeds per-call max_cost_usd (${max_cost_val:.4f})"
        )

    # Validate route & key presence BEFORE reserving money.
    try:
        route = service_routes.resolve_media_host(vault, req.service, req.model_id)
    except service_routes.ServiceRouteError as exc:
        raise MediaNotSent(str(exc)) from exc
    key = os.environ.get(route.key_env, "")
    if not key:
        raise MediaNotSent(f"{route.key_env} is not set in Librarian Core (Settings -> Connections)")

    limit = cap_usd(vault)
    rid, so_far = reserve(est_usd, req.service, req.model_id, limit=limit, vault=vault,
                          request_key=request_key, request_fingerprint=request_fingerprint)
    timeout = TIMEOUTS.get(req.service, 300.0)
    dispatched = False
    dispatch_claimed = False
    try:
        def _call() -> dict[str, Any]:
            nonlocal dispatched, dispatch_claimed
            if mark_dispatched(rid, vault=vault) is not True:
                from .usage_log import DispatchAlreadyClaimed
                raise DispatchAlreadyClaimed(rid, "dispatch", "claim not acquired")
            dispatch_claimed = True
            dispatched = True
            url = f"{route.native_base()}/{req.model_id}"
            return (send or _send_http)(url, wire_ctype, wire_body, key, timeout)

        raw_out = service_routes.run_media(vault, route, _call)
    except BaseException as exc:
        from .usage_log import dispatch_claim_not_acquired
        if dispatch_claim_not_acquired(exc):
            raise
        clean_msg = _scrub(f"{type(exc).__name__}: {exc}", key)
        if dispatch_claimed and not dispatched:
            try:
                settle(rid, est_usd, outcome="unknown", vault=vault)
            finally:
                from .operation_liveness import finish_preserving_error
                finish_preserving_error(lambda: mark_dispatch_finished(rid, vault=vault))
            raise MediaOutcomeUncertain(rid, "dispatch") from exc
        if isinstance(exc, MediaNotSent) or not dispatched:
            try:
                release(rid, clean_msg, vault=vault)
            finally:
                if dispatch_claimed:
                    from .operation_liveness import finish_preserving_error
                    finish_preserving_error(lambda: mark_dispatch_finished(rid, vault=vault))
                    dispatch_claimed = False
        else:
            try:
                settle(rid, est_usd, outcome="unknown", vault=vault)
            finally:
                from .operation_liveness import finish_preserving_error
                finish_preserving_error(lambda: mark_dispatch_finished(rid, vault=vault))
            raise MediaOutcomeUncertain(rid, "dispatch") from exc
        if isinstance(exc, (service_routes.ServiceRouteError, ProviderError)):
            raise (MediaNotSent if not dispatched else MediaRouterError)(_scrub(str(exc), key)) from exc
        if isinstance(exc, MediaNotSent):
            raise MediaNotSent(_scrub(str(exc), key)) from exc
        if isinstance(exc, MediaRouterError):
            raise MediaRouterError(_scrub(str(exc), key)) from exc
        raise

    try:
        parsed = parse_media_response(selected, raw_out)
    except ServiceContractError as exc:
        # Only settle below est_usd on an explicit terminal provider failure with a valid non-negative cost.
        # On schema drift or ambiguous non-terminal responses, retain est_usd liability (MF-019).
        terminal = False
        explicit_cost: float | None = None
        if isinstance(raw_out, Mapping):
            st = str(raw_out.get("status") or "").strip().upper()
            inf = raw_out.get("inference_status") if isinstance(raw_out.get("inference_status"), Mapping) else {}
            ist = str(inf.get("status") or "").strip().upper()
            terminal = st in {"ERROR", "FAILED", "CANCELLED"} or ist == "FAILED"
            rc = inf.get("cost")
            if isinstance(rc, (int, float)) and not isinstance(rc, bool):
                cv = float(rc)
                if math.isfinite(cv) and cv >= 0.0:
                    explicit_cost = cv
        try:
            if terminal and explicit_cost is not None:
                settle(rid, explicit_cost, outcome="provider_error")
            else:
                settle(rid, est_usd, outcome="unknown")
        finally:
            if dispatch_claimed:
                from .operation_liveness import finish_preserving_error
                finish_preserving_error(lambda: mark_dispatch_finished(rid, vault=vault))
        raise MediaRouterError(str(exc)) from exc

    actual_cost = parsed.cost_usd if parsed.cost_usd is not None else est_usd
    out_root.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    receipt: Path | None = None
    receipt_data: dict[str, Any] | None = None
    video_binding = ""
    receipt_write_error: Exception | None = None
    if parsed.media_kind == "video":
        ext = (parsed.output_format or "mp4").lstrip(".").lower()
        if ext not in _SAFE_VIDEO_EXTS:
            try:
                settle(rid, actual_cost, outcome="charged", vault=vault)
            finally:
                if dispatch_claimed:
                    from .operation_liveness import finish_preserving_error
                    finish_preserving_error(lambda: mark_dispatch_finished(rid, vault=vault))
            raise MediaRouterError(f"unsafe or unsupported video output_format {parsed.output_format!r}")
        receipt_data = {
            "service": req.service,
            "model": req.model_id,
            "request_id": parsed.request_id,
            "provider_request_id": parsed.request_id,
            "reservation_id": rid,
            "request_key": request_key,
            "request_fingerprint": request_fingerprint,
            "media_kind": "video",
            "output_format": ext,
            "output_stem": stem,
            "cost_usd": round(actual_cost, 6),
            "estimate_usd": round(est_usd, 6),
            "duration_seconds": parsed.duration_seconds,
            "words": list(parsed.words),
            "seed": parsed.seed,
            "source_urls": [u for u in parsed.urls if u.startswith("https://")],
            "output_sha256": [],
        }
        video_binding = _video_recovery_binding(receipt_data, vault=vault)
        if request_key:
            receipt = _request_receipt_path(out_root, request_key)
            try:
                # A receipt can precede settlement; recovery requires the
                # matching confirmed charged terminal before it can act.
                _write_request_receipt(receipt, receipt_data)
            except Exception as exc:
                receipt_write_error = exc
        try:
            _record_provider_result(rid, video_binding, actual_cost, vault=vault)
        except Exception:
            # The settlement row below records the same provider/output binding.
            # It remains the authoritative recovery proof if this optional event
            # confirmation failed after the provider returned.
            pass

    try:
        settle(rid, actual_cost, outcome="charged", vault=vault,
               recovery_binding_sha256=video_binding)
    finally:
        if dispatch_claimed:
            from .operation_liveness import finish_preserving_error
            finish_preserving_error(lambda: mark_dispatch_finished(rid, vault=vault))

    if receipt_write_error is not None:
        raise MediaRouterError(
            f"the call was charged (${actual_cost:.4f}) but its durable recovery receipt "
            f"could not be confirmed; do not re-run the paid call "
            f"({type(receipt_write_error).__name__})") from receipt_write_error

    if parsed.media_kind == "audio":
        req_fmt = str(req.fields.get("output_format") or req.fields.get("response_format") or "mp3")
        ext, raw_bytes = _decode_audio(parsed.audio_data, parsed.output_format or req_fmt)
        dest = (out_root / f"{stem}.{ext}").resolve()
        if not dest.is_relative_to(out_root):
            raise MediaRouterError("resolved output path escaped output_dir")
        dest.write_bytes(raw_bytes)
        written.append(str(dest))
    else:
        assert receipt_data is not None
        ext = str(receipt_data["output_format"])
        compat_receipt = out_root / f"{stem}.receipt.json"
        try:
            compat_receipt.write_text(json.dumps(receipt_data, indent=2) + "\n", encoding="utf-8")
        except OSError as exc:
            raise MediaRouterError(
                f"the call was charged (${actual_cost:.4f}) and the durable request receipt is "
                f"available for recovery, but the compatibility receipt could not be written; "
                f"do not re-run the paid call ({type(exc).__name__})") from exc
        for idx, url in enumerate(parsed.urls):
            suffix = "" if len(parsed.urls) == 1 else f"_{idx + 1}"
            dest = (out_root / f"{stem}{suffix}.{ext}").resolve()
            if not dest.is_relative_to(out_root):
                raise MediaRouterError("resolved output path escaped output_dir")
            if dest.exists():
                raise MediaTransitionConflict(rid, "output", "destination is already occupied")
            try:
                raw_bytes = (download or _download_bytes)(url, 180.0)
            except Exception as exc:
                raise MediaRouterError(
                    f"download failed after the call was charged (${actual_cost:.4f}); "
                    f"the paid request receipt is retained and do not re-run the paid call "
                    f"({type(exc).__name__})") from exc
            if not isinstance(raw_bytes, bytes) or not raw_bytes:
                raise MediaRouterError("download returned no paid media bytes; receipt is retained")
            digest = hashlib.sha256(raw_bytes).hexdigest()
            _record_video_output(rid, idx, digest, video_binding, vault=vault)
            from .coordination import atomic_write_bytes
            try:
                atomic_write_bytes(dest, raw_bytes, durable_create=True)
            except FileExistsError as exc:
                try:
                    actual = hashlib.sha256(dest.read_bytes()).hexdigest()
                except OSError:
                    actual = ""
                if actual != digest:
                    raise MediaTransitionConflict(
                        rid, "output", "destination was concurrently created with different bytes") from exc
            except Exception as exc:
                from .coordination import DurableWriteUncertain
                if isinstance(exc, DurableWriteUncertain):
                    raise MediaOutcomeUncertain(rid, "output_publication") from exc
                raise
            if request_key:
                while len(receipt_data["output_sha256"]) <= idx:
                    receipt_data["output_sha256"].append("")
                receipt_data["output_sha256"][idx] = digest
                _write_request_receipt(
                    _request_receipt_path(out_root, request_key), receipt_data, replace=True)
            written.append(str(dest))

    return {
        "service": req.service,
        "model": req.model_id,
        "media_kind": parsed.media_kind,
        "output_format": Path(written[0]).suffix.lstrip("."),
        "primary_path": written[0],
        "output_paths": written,
        "source_urls": [u for u in parsed.urls if u.startswith("https://")],
        "duration_seconds": parsed.duration_seconds,
        "seed": parsed.seed,
        "words": list(parsed.words),
        "request_id": parsed.request_id,
        "estimate_usd": round(est_usd, 6),
        "cost_usd": round(actual_cost, 6),
        "spent_usd": round(so_far + actual_cost, 6),
        "cap_usd": limit,
    }
