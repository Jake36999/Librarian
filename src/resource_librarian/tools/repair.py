"""Supervised repair tools (M6 / Track D).

Kept separate from `@tool("doctor")` (the read-only install/vault diagnostic in tools/core.py)
so existing callers and diagnostics remain unchanged.
"""
from __future__ import annotations

from typing import Any

from .. import repair, workflows
from ..registry import Card, Context, tool


@tool("repair_remedies", tier="consult", effect="read", returns=("remedies",),
      card=Card("List the catalogued remedies, their trigger classes, bounds and compensations",
                "checking whether an open ticket has an accepted mapped remedy"))
def repair_remedies(ctx: Context) -> dict[str, Any]:
    return {"remedies": repair.list_remedies()}


@tool("repair_install_remedy", tier="contribute", effect="write", scope="library",
      returns=("installed", "accepted", "status", "digest", "manifest_digest"),
      card=Card("Save a remedy workflow into the vault; acceptance stays gated on the Owner",
                "proposing or installing a vault remedy workflow",
                "Without Owner approval (curate person or resolved operation_recovery checkpoint), "
                "the draft stays unaccepted and cannot be executed"))
def repair_install_remedy(ctx: Context, yaml_text: str) -> dict[str, Any]:
    try:
        return repair.install_remedy_workflow(ctx, yaml_text)
    except (workflows.DefinitionError, ValueError, TypeError) as exc:
        raise TypeError(str(exc)) from exc


@tool("repair_ticket", tier="contribute", effect="write", scope="library",
      returns=("status", "ticket_status"),
      card=Card("Run a bounded, Owner-approved (or commissioned) remedy for an open ticket with "
                "separate Oracle pre/post verification before closure",
                "repairing a mapped ticket such as R5 mapped_shortfall findability",
                "Refuses out-of-radius remedies, unapproved runs, and Oracle model collisions; "
                "failed rechecks leave the ticket open with shown-never-run compensation"))
def repair_ticket(ctx: Context, ticket_id: str, mandate: dict[str, Any] | None = None) -> dict[str, Any]:
    try:
        return repair.run_ticket_repair(
            ctx,
            ticket_id,
            mandate=mandate,
        )
    except (KeyError, ValueError) as exc:
        raise TypeError(str(exc).strip("'\"")) from exc
