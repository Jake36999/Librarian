"""Conservative process-instance checks for in-flight paid operations.

The operation identity is recorded in the existing reservation owner ledger. It is not a
lease and is never expired by time: a live owner blocks administrative reconciliation, while
an absent owner leaves the existing liability for evidence-backed person recovery.
"""
from __future__ import annotations

import os
import sys
import threading
from pathlib import Path
from typing import Any

from . import process_identity

# A finish-marker write can fail after the provider operation has already returned. Keep
# that completed fact in this process so the authenticated Core recovery route can reconcile
# the still-open financial liability. Other processes remain conservative while this Core
# process is alive. Successful durable finish rows need no in-memory entry.
_finished_here: set[tuple[str, str, int, str | None]] = set()
_started_here: set[tuple[str, str, int, str | None]] = set()
_state_lock = threading.Lock()


def current_owner() -> dict[str, Any]:
    """Use the shared platform process identity for new dispatch records."""
    return process_identity.current_identity()


def _scope_key(scope: Any) -> str:
    try:
        return os.path.normcase(str(Path(os.fspath(scope)).resolve(strict=False)))
    except (TypeError, ValueError, OSError):
        return os.path.normcase(os.path.abspath(str(scope)))


def _local_key(scope: Any, reservation_id: Any, owner: dict[str, Any]) -> tuple[str, str, int, str | None]:
    return (_scope_key(scope), str(reservation_id), int(owner.get("pid") or 0),
            str(owner["process_start"]) if owner.get("process_start") is not None else None)


def remember_finished(scope: Any, reservation_id: Any, owner: dict[str, Any]) -> None:
    """Record local completion before attempting its durable event append."""
    key = _local_key(scope, reservation_id, owner)
    with _state_lock:
        _started_here.discard(key)
        _finished_here.add(key)


def remember_started(scope: Any, reservation_id: Any, owner: dict[str, Any]) -> None:
    """Track only a dispatch claim whose durable owner append returned successfully."""
    key = _local_key(scope, reservation_id, owner)
    with _state_lock:
        _started_here.add(key)


def finish_current(scope: Any, reservation_id: Any, owner: dict[str, Any]) -> None:
    """Save local completion before finish-marker ledger I/O can fail."""
    key = _local_key(scope, reservation_id, owner)
    with _state_lock:
        if key in _started_here:
            _started_here.discard(key)
            _finished_here.add(key)


def forget_finished(scope: Any, reservation_id: Any, owner: dict[str, Any]) -> None:
    """Drop the local fallback after a durable dispatch_finished row is confirmed."""
    key = _local_key(scope, reservation_id, owner)
    with _state_lock:
        _started_here.discard(key)
        _finished_here.discard(key)


def forget_current(scope: Any, reservation_id: Any) -> None:
    """Clear this process's fallback after a durable financial terminal transition."""
    forget_finished(scope, reservation_id, current_owner())


def finish_preserving_error(finish) -> None:
    """Try to persist completion without replacing a provider/financial exception.

    Callers keep the reservation open or terminal according to the financial owner. A
    failed completion append leaves the local completion witness above for same-Core
    person recovery; it never clears liability.
    """
    preserve_active_error = sys.exc_info()[0] is not None
    try:
        finish()
    except BaseException:
        # Keep cancellation and provider/financial failures primary, but expose a finish
        # failure after an otherwise successful path so callers can surface uncertainty.
        if not preserve_active_error:
            raise


def run_dispatch(begin, finish, operation):
    """Run one provider operation only after this caller acquired its claim."""
    if begin() is False:
        raise RuntimeError("provider dispatch claim was already owned")
    try:
        return operation()
    finally:
        finish_preserving_error(finish)


def _same_process_token(recorded: str | None, actual: str | None) -> bool:
    if recorded is None or actual is None:
        return recorded is actual
    if recorded == actual:
        return True
    # operation_liveness originally wrote the raw FILETIME/start ticks. Accept those
    # records while new records use process_identity's namespaced token.
    return actual.rpartition(":")[2] == recorded


def is_active(owner: Any, scope: Any = None, reservation_id: Any = None) -> bool:
    """Fail closed unless the persisted process is gone or this Core saw completion."""
    if not isinstance(owner, dict):
        return True
    try:
        pid = int(owner.get("pid"))
        if pid <= 0:
            return True
    except (TypeError, ValueError):
        return True
    recorded = owner.get("process_start")
    if scope is not None and reservation_id is not None and pid == os.getpid():
        actual = process_identity.process_start(pid)
        if _same_process_token(str(recorded) if recorded is not None else None, actual):
            local_key = _local_key(scope, reservation_id, owner)
            with _state_lock:
                if local_key in _finished_here:
                    return False

    if os.name == "nt":
        # Use the established Windows owner (including access-denied and reboot rules).
        if isinstance(recorded, str) and recorded and not recorded.startswith("win:"):
            if not process_identity.is_alive(pid):
                return False
            actual = process_identity.process_start(pid)
            return actual is None or _same_process_token(recorded, actual)
        return process_identity.is_alive(pid, recorded if isinstance(recorded, str) else None)

    # Keep this module's stricter fail-closed handling for unexpected signal errors while
    # reusing the shared process-start identity format and PID-reuse checks.
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OSError):
        return True
    if not isinstance(recorded, str) or not recorded:
        return True
    actual = process_identity.process_start(pid)
    return actual is None or _same_process_token(recorded, actual)


def dispatch_is_active(rows: Any, scope: Any, reservation_id: Any) -> bool:
    """Check whether the latest durable dispatch lifecycle still has its operation owner.

    A durable ``dispatch_finished`` event explicitly hands an unresolved outcome to
    person reconciliation. It does not authorize another provider dispatch; callers keep
    that separate replay guard in the reservation owner.
    """
    events = [row for row in rows if isinstance(row, dict)
              and str(row.get("id") or "") == str(reservation_id)
              and row.get("type") in {"dispatch", "dispatch_finished"}]
    latest = events[-1] if events else None
    if latest is None or latest.get("type") != "dispatch":
        return False
    return is_active(latest, scope, reservation_id)
