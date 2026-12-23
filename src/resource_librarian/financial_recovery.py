"""Person-only discovery and reconciliation for interrupted paid-operation reservations.

This module is deliberately not registered as an agent tool. The terminal management command
uses it with a person Context; each decision is committed by the existing ledger owner.
"""
from __future__ import annotations

import math
from typing import Any

from .access import person
from .registry import Context


class FinancialRecoveryError(ValueError):
    """A person recovery request is invalid or names an unavailable reservation."""


def _require_person(ctx: Context) -> None:
    if ctx.tier != "curate" or not person(ctx):
        raise FinancialRecoveryError("paid-operation reconciliation is available to a person at the terminal")


def _core_rows(vault: Any) -> list[dict[str, Any]]:
    from . import usage_log
    from .financial_outcomes import terminal_outcome

    with usage_log._spend_lock(vault):
        rows = usage_log._read_reservation_entries(vault)
    reserves: dict[str, dict[str, Any]] = {}
    terminals: dict[str, dict[str, Any]] = {}
    notes: dict[str, dict[str, Any]] = {}
    dispatches: dict[str, dict[str, Any]] = {}
    for row in rows:
        rid = str(row.get("id") or "")
        if not rid:
            continue
        if row.get("type") == "reserve":
            reserves[rid] = row
        elif row.get("type") in {"settle", "release", "reconcile"}:
            terminals[rid] = row
        elif row.get("type") == "reconcile_note":
            notes[rid] = row
        elif row.get("type") == "dispatch":
            dispatches[rid] = row
    out = []
    for rid, reserve in reserves.items():
        terminal = terminals.get(rid)
        note = notes.get(rid)
        dispatch = dispatches.get(rid)
        from .operation_liveness import dispatch_is_active
        operation_active = bool(dispatch and terminal is None
                                and dispatch_is_active(rows, usage_log.vault_spend_key(vault), rid))
        if terminal is None:
            if operation_active:
                state, disposition, actual = "active", "unknown", None
            elif dispatch is not None:
                state, disposition, actual = "unknown", "unknown", None
            elif note is not None and note.get("disposition") == "unknown":
                state, disposition, actual = "unknown", "unknown", None
            else:
                state, disposition, actual = "open", "", None
        elif terminal.get("type") == "reconcile":
            disposition, actual = terminal_outcome(terminal, "actual_usd")
            state = "reconciled_" + disposition
        else:
            disposition, actual = terminal_outcome(terminal, "actual_usd")
            state = disposition
        ref = str(reserve.get("ref") or "")
        out.append({"owner": "core", "reservation_id": rid, "role": reserve.get("role", ""),
                    "task": reserve.get("task", ""), "model": reserve.get("model", ""),
                    "estimate_usd": float(reserve.get("amount") or 0.0), "state": state,
                    "disposition": disposition, "cost_usd": actual,
                    "work_owned": ref.casefold().startswith("work:"),
                    "operation_active": operation_active,
                    "reconciliation_id": (terminal or note or {}).get("reconciliation_id", "")})
    return out


def _external_rows(owner: str, vault: Any) -> list[dict[str, Any]]:
    from . import media_router, tts, usage_log
    from .financial_outcomes import terminal_outcome

    ledger = tts if owner == "tts" else media_router
    with ledger._ledger():
        rows = ledger._entries()
    vkey = usage_log.vault_spend_key(vault)
    reserves: dict[str, dict[str, Any]] = {}
    terminals: dict[str, dict[str, Any]] = {}
    notes: dict[str, dict[str, Any]] = {}
    dispatches: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row.get("vault") and row.get("vault") != vkey:
            continue
        rid = str(row.get("id") or "")
        if not rid:
            continue
        if row.get("type") == "reserve":
            reserves[rid] = row
        elif row.get("type") in {"settle", "release", "reconcile"}:
            terminals[rid] = row
        elif row.get("type") == "reconcile_note":
            notes[rid] = row
        elif row.get("type") == "dispatch":
            dispatches[rid] = row
    out = []
    for rid, reserve in reserves.items():
        terminal = terminals.get(rid)
        note = notes.get(rid)
        dispatch = dispatches.get(rid)
        from .operation_liveness import dispatch_is_active
        scope = ("tts:" if owner == "tts" else "media:") + vkey
        operation_active = bool(dispatch and terminal is None
                                and dispatch_is_active(rows, scope, rid))
        if terminal is None:
            if operation_active:
                state, disposition, actual = "active", "unknown", None
            elif dispatch is not None:
                state, disposition, actual = "unknown", "unknown", None
            elif note is not None and note.get("disposition") == "unknown":
                state, disposition, actual = "unknown", "unknown", None
            else:
                state, disposition, actual = "open", "", None
        elif terminal.get("type") == "reconcile":
            disposition, actual = terminal_outcome(terminal, "cost_usd")
            state = "reconciled_" + disposition
        else:
            disposition, actual = terminal_outcome(terminal, "cost_usd")
            state = disposition
        out.append({"owner": owner, "reservation_id": rid,
                    "service": reserve.get("service", "tts" if owner == "tts" else ""),
                    "model": reserve.get("model", ""),
                    "estimate_usd": float(reserve.get("amount") or 0.0), "state": state,
                    "disposition": disposition, "cost_usd": actual,
                    "operation_active": operation_active,
                    "legacy_shared": not bool(reserve.get("vault")),
                    "reconciliation_id": (terminal or note or {}).get("reconciliation_id", "")})
    return out


def list_recoveries(ctx: Context) -> dict[str, Any]:
    """List reservation identities and current owner states for the selected library."""
    _require_person(ctx)
    rows = (_core_rows(ctx.vault) + _external_rows("tts", ctx.vault)
            + _external_rows("media", ctx.vault))
    rows.sort(key=lambda row: (row["owner"], row["reservation_id"]))
    return {"reservations": rows, "count": len(rows), "owners": ["core", "tts", "media"]}


def resolve(ctx: Context, owner: str, reservation_id: str, disposition: str,
            evidence: str, cost_usd: float | None = None) -> dict[str, Any]:
    """Record an evidence-backed person outcome through the named financial owner."""
    _require_person(ctx)
    if owner not in {"core", "tts", "media"}:
        raise FinancialRecoveryError("owner must be core, tts or media")
    rid = str(reservation_id or "").strip()
    proof = str(evidence or "").strip()
    if not rid or len(rid) > 80:
        raise FinancialRecoveryError("provide the original reservation ID")
    if not proof or len(proof) > 4000:
        raise FinancialRecoveryError("provide person evidence in up to 4000 characters")
    if disposition not in {"charged", "not_sent", "unknown"}:
        raise FinancialRecoveryError("outcome must be charged, not_sent or unknown")
    if disposition == "charged":
        if (isinstance(cost_usd, bool) or not isinstance(cost_usd, (int, float))
                or not math.isfinite(float(cost_usd)) or float(cost_usd) < 0.0):
            raise FinancialRecoveryError("a confirmed charge requires its finite non-negative actual cost")
    if disposition != "charged" and cost_usd not in (None, 0, 0.0):
        raise FinancialRecoveryError("only a charged outcome may include a cost")
    actor = str(ctx.extras.get("authenticated_principal") or "local-person")[:160]
    if owner == "core":
        from .usage_log import reconcile_budget
        changed = reconcile_budget(ctx.vault, rid, disposition, cost_usd,
                                   evidence=proof, authorized_by=actor)
    elif owner == "tts":
        from .tts import reconcile
        changed = reconcile(rid, disposition, cost_usd, evidence=proof,
                            authorized_by=actor, vault=ctx.vault)
    else:
        from .media_router import reconcile
        changed = reconcile(rid, disposition, cost_usd, evidence=proof,
                            authorized_by=actor, vault=ctx.vault)
    return {"owner": owner, "reservation_id": rid, "disposition": disposition,
            "cost_usd": cost_usd if disposition == "charged" else None,
            "reconciliation_recorded": bool(changed), "replayed": not bool(changed)}
