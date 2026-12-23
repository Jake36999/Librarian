"""Remedy R6's two actions (the Doctor's re-qualification of a role's model).

`role_requalify` makes budgeted calls to the Core's configured provider routes; `role_assign` changes
one non-Lead role's route on the model's own passing runs. Both stay within the remedy's manifest
and authority: requalification changes no route, and assignment makes no provider call.
The App is reached through `ctx.extras["role_app"]`, set by the Core; without it they refuse.
"""
from __future__ import annotations

from typing import Any

from .. import role_requalify
from ..registry import Card, Context, tool
from ..work_ledger import WorkError


def _app(ctx: Context) -> Any:
    app = ctx.extras.get("role_app")
    if app is None:
        raise WorkError("WORK_CORE_REQUIRED: role re-qualification needs the running Core's route store")
    return app


@tool("role_requalify", tier="contribute", effect="write", scope="library", open_world=True,
      returns=("found", "proposed_model", "evidence_runs", "reason"),
      card=Card("Qualify replacement candidates for a role whose model cannot do the live work, under a USD ceiling",
                "remedy R6: a role's model failed in the work's reply format or time",
                "Tries the configured [role_candidates] in order (at most three): an L1 screen, then three "
                "work-role probes in the work's reply format. Skips the failing model, anything the Core rates "
                "below screened, and any model that would break independence. Changes no route."))
def role_requalify_tool(ctx: Context, role: str, failing_model: str, budget_usd: float = role_requalify.DEFAULT_BUDGET_USD) -> dict:
    app = _app(ctx)
    call_budget = ctx.extras.get("r6_call_budget")
    if getattr(app, "invocation_runtime", None) is not None and call_budget is None:
        raise WorkError("WORK_BUDGET_CONTEXT_REQUIRED: R6 calls require the authorized WorkService budget")
    return role_requalify.requalify(app, role, failing_model, budget_usd, call_budget=call_budget)


@tool("role_assign", tier="curate", effect="write", scope="library",
      returns=("assigned", "deferred", "role", "model", "previous", "compensation"),
      card=Card("Assign a qualified model to one work role on its own passing evidence; never the Lead",
                "remedy R6 found a candidate whose probes passed",
                "Normally sets the role's route through set_role_route. With defer=true, validates and returns the "
                "proposal without changing the route so R6 can run its independent post-check first. Refuses the "
                "Lead, evidence that is not this model's passing runs for this role, and a model that would break "
                "independence. Returns the previous route and the exact set_role_route call that restores it "
                "(shown, never run)."))
def role_assign_tool(ctx: Context, role: str, model: str, evidence_runs: list[str],
                     defer: bool = False) -> dict:
    if (ctx.extras.get("r6_call_budget") is not None and not defer
            and not ctx.extras.get("r6_post_check_passed")):
        raise WorkError("WORK_POSTCHECK_REQUIRED: R6 route assignment must follow the Oracle post-check")
    return role_requalify.assign(_app(ctx), role, model, evidence_runs, defer=defer)
