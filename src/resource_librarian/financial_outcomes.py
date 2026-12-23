"""Shared interpretation of durable reservation terminal rows."""
from __future__ import annotations

from typing import Any


def terminal_outcome(row: dict[str, Any], amount_key: str) -> tuple[str, Any]:
    """Return charged/not-sent/unknown without treating provider errors as free.

    Explicit terminal provider failures with a known actual amount are charged outcomes.
    Unknown rows and legacy settlements without a known amount retain liability.
    """
    kind = row.get("type")
    if kind == "release":
        return "not_sent", 0.0
    if kind == "reconcile":
        return str(row.get("disposition") or "unknown"), row.get(
            "cost_usd", row.get("actual_usd"))
    if kind == "settle":
        outcome = str(row.get("outcome") or "charged")
        amount = row.get(amount_key)
        if outcome in {"charged", "provider_error"} and amount is not None:
            return "charged", amount
    return "unknown", None
