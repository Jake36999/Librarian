"""Machine-readable identities for effects that may already have completed."""
from __future__ import annotations

from typing import Any


def effect_uncertainty(exc: Exception) -> dict[str, Any] | None:
    """Return a bounded reconciliation identity for known durable/effect uncertainty."""
    from .commissions import CommissionSettlementUncertain
    from .coordination import OperationCompletionUncertain
    from .usage_log import (ReservationAlreadyExists, ReservationDurabilityUncertain,
                            ReservationTransitionConflict)
    from .work_ledger import WorkEffectUncertain

    if isinstance(exc, OperationCompletionUncertain):
        return {"error": "operation_completion_uncertain", "effect_uncertain": True,
                "operation_id": str(exc.operation_id)}
    if isinstance(exc, CommissionSettlementUncertain):
        return {"error": exc.code, "effect_uncertain": True,
                "request_id": str(exc.request_id), "transition": str(exc.transition)}
    if isinstance(exc, WorkEffectUncertain):
        return {"error": exc.code, "effect_uncertain": True,
                "reconciliation": dict(exc.effect_uncertainty)}
    if isinstance(exc, (ReservationAlreadyExists, ReservationDurabilityUncertain,
                        ReservationTransitionConflict)):
        return {"error": exc.code, "effect_uncertain": True,
                "reservation_id": str(exc.reservation_id), "transition": str(exc.transition)}
    return None
