"""Doctor remedy R6: a role's model that cannot do the live work is re-qualified and swapped.

The failure (2026-12-04): a model passed qualification, then could not do the live work in the
format or time the work uses - the Clerk sent patches with no diff header or base hashes (0 of 12),
the Doctor timed out and invented context lines. Qualification had probed a different reply format.
The rule: the model registry and the adapter exist so a model can be swapped when it is
identified as not suitable. This module does
that as Core actions, under the supervised repair loop (repair.py).

Three pieces, none of which decides policy:

* `suitability_findings` reads one ended work ticket and says whether the live work shows the
  pattern (format refusals, repeated role timeouts, repeated over-limit output). WorkService opens
  an `unsuitable_role_model` ticket from it, once per `role:<role>:<model>`.
* `requalify` walks the configured candidates for the role, in order, under the action's USD
  ceiling and the enclosing WorkService call, time and cancellation limits: an L1 screen, then the
  role's work-role probes (work_qualification.run_work_probes), in the reply format the work uses.
  It stops at the first candidate the Core rates screened or better that passes all three probes.
  It changes no route.
* `assign` sets the role's route through the Core's `set_role_route`, only on that model's own
  passing runs for that role, never the Lead (set_lead is the person's), and returns the previous
  route so the compensation can be shown (never run).

Assignments stay revisable (assign, not bind): nothing here removes a model from the registry.
"""
from __future__ import annotations

from contextlib import contextmanager
from threading import local
from typing import Any, Callable

from .work_ledger import WorkError
from .work_qualification import CONTRACT, PROBED, format_failure, run_work_probes

HOST_ID = "preset-deepinfra"
# Roles a remedy may re-route. The Lead is the person's (set_lead); the Scribe is not a work role.
ROLES = ("clerk", "repair", "oracle", "research_helper")
DEFAULT_CANDIDATES = {
    "clerk": ["deepseek-ai/DeepSeek-V4-Pro", "Qwen/Qwen3-Coder-480B-A35B-Instruct-Turbo"],
    "repair": ["Qwen/Qwen3-Coder-480B-A35B-Instruct-Turbo", "deepseek-ai/DeepSeek-V4-Pro"],
    "oracle": ["Qwen/Qwen3-235B-A22B-Instruct-2507", "openai/gpt-oss-120b", "XiaomiMiMo/MiMo-V2.6-Pro"],
    "research_helper": ["google/gemma-4-26B-A4B-it"],
}
DEFAULT_BUDGET_USD = 0.50
MAX_BUDGET_USD = 2.0                     # the trial script's own hard cap
MAX_CANDIDATES = 3
L1_RESERVE_USD = 0.05                    # what one L1 screen (two calls) may cost, before it runs
PROBE_RESERVE_USD = 0.15                 # the trial script's per-probe reservation
PATTERNS = ("format", "timeout", "output_over_limit")
MIN_FORMAT_REPLIES = 2                   # one bad reply is a bad reply, not a pattern
MIN_REPEATS = 2                          # timeouts or over-limit replies per role and model

# A stop for the budget, the commission, the person's authority or a cancel is not evidence about
# the model; only the work's own refused result is (WORK_RESULT_REPAIRS_EXHAUSTED, a rejection).
NOT_EVIDENCE = ("WORK_TIME_BUDGET", "WORK_REPAIR_BUDGET", "WORK_PROFILE_", "WORK_COMMISSION", "WORK_AUTHORITY",
                "WORK_CANCEL", "WORK_BUDGET", "WORK_PAID_CALLS", "WORK_RECONCIL", "WORK_BOUNDARY",
                "PERMISSION_", "TIER_", "COMMISSION_", "CANCEL")
FORMAT_CODES = ("WORK_RESULT_REPAIRS_EXHAUSTED", "WORK_CONTROLLER_REJECTED")


def normal(model: Any) -> str:
    """A model id as the independence rules compare it (oracle.resolved_model)."""
    model = str(model or "").strip().casefold()
    return model.rsplit("/", 1)[-1] if "/" in model else model


def scope_for(role: str, model: str) -> str:
    return f"role:{role}:{model}"


def parse_scope(scope: str) -> tuple[str, str]:
    """`role:<role>:<model>` -> (role, model); a model id may itself contain `:`."""
    parts = str(scope or "").split(":", 2)
    if len(parts) != 3 or parts[0] != "role" or not parts[1] or not parts[2]:
        raise ValueError(f"scope {scope!r} is not role:<role>:<model>")
    return parts[1], parts[2]


def is_timeout(error: BaseException) -> bool:
    text = str(error).casefold()
    return "did not answer within" in text or "timed out" in text or "timeout" in text


# -- raising the ticket -------------------------------------------------------------

def suitability_findings(ticket: dict, error: str, *, text_of: Callable[[str], str]) -> list[dict]:
    """Which (role, model) pairs the ended ticket's attempts show cannot do the work.

    `error` is the ticket's end reason ('' for completed work); `text_of(ref)` reads a stored reply.
    Returns one finding per pair: role, model, pattern, counts and the evidence (ticket id, attempt
    ids, failure codes). Never for a budget, authority or cancellation stop."""
    if (ticket.get("cancel_requested") or ticket.get("status") == "cancelled"
            or str(error or "").startswith(NOT_EVIDENCE)):
        return []
    generation = ticket.get("generation", 1)
    attempts = [a for a in ticket.get("attempts", []) if a.get("generation", 1) == generation
                and a.get("role") in ROLES and a.get("model") and not a.get("model_mismatch")]
    stopped_by_policy = str(error or "").startswith(NOT_EVIDENCE)
    implementation = (ticket.get("spec") or {}).get("type") == "implementation"
    findings: list[dict] = []
    pairs = sorted({(a["role"], a["model"]) for a in attempts})
    for role, model in pairs:
        mine = [a for a in attempts if (a["role"], a["model"]) == (role, model)]
        evidence = {"ticket_id": ticket.get("id", ""), "role": role, "model": model}
        # 1. The refused result: every reply this role sent failed the format check.
        if (str(error or "").startswith(FORMAT_CODES) and role in {"clerk", "repair", "research_helper"}
                and not stopped_by_policy):
            replies = [a for a in mine if a.get("status") == "settled" and a.get("response_ref")]
            refused = []
            for a in replies:
                if a.get("reply_refused") == "format":
                    refused.append(a)
                    continue
                if a.get("reply_refused") == "substance":
                    continue
                try:
                    text = str(text_of(a["response_ref"]) or "")
                except Exception:                      # noqa: BLE001 - unreadable evidence is not evidence
                    continue
                if format_failure(role, text, patch=implementation and role in {"clerk", "repair"}):
                    refused.append(a)
            # The last refused round has no later round to mark it; the end reason carries it.
            if (replies and replies[-1] not in refused and "The reply could not be used" in str(error)
                    and not replies[-1].get("reply_refused")):
                refused.append(replies[-1])
            if len(replies) >= MIN_FORMAT_REPLIES and len(refused) == len(replies):
                findings.append({**evidence, "pattern": "format", "replies": len(replies), "refused": len(refused),
                                 "attempt_ids": [a["id"] for a in refused],
                                 "failure_codes": sorted({str(error).split(":", 1)[0]})})
        # 2. The role's own timeout ended two or more attempts, still uncertain.
        late = [a for a in mine if a.get("timed_out") and a.get("status") == "uncertain"
                and not a.get("timeout_bounded_by_ticket")]
        if len(late) >= MIN_REPEATS:
            findings.append({**evidence, "pattern": "timeout", "timeouts": len(late),
                             "attempt_ids": [a["id"] for a in late],
                             "failure_codes": sorted({str(a.get("failure") or "timeout") for a in late}),
                             "timeout_seconds": sorted({(a.get("effective_request") or {}).get("role_timeout_seconds")
                                                        for a in late} - {None})})
        # 3. The route emitted more than the request allowed, on two or more attempts (H3).
        over = [a for a in mine if a.get("output_over_limit")]
        if len(over) >= MIN_REPEATS:
            findings.append({**evidence, "pattern": "output_over_limit", "over_limit": len(over),
                             "attempt_ids": [a["id"] for a in over],
                             "failure_codes": ["provider_output_over_limit"]})
    return findings


def finding_summary(finding: dict) -> str:
    counts = {"format": "replies refused for format", "timeout": "attempts ended on the role's timeout",
              "output_over_limit": "attempts over the output limit"}
    number = finding.get("refused") or finding.get("timeouts") or finding.get("over_limit") or 0
    return (f"{finding['role']} on {finding['model']}: {number} {counts[finding['pattern']]} "
            f"in ticket {finding['ticket_id']}")[:500]


# -- the candidates -----------------------------------------------------------------

def candidates_for(config: dict, role: str) -> list[str]:
    """The role's candidate models, in order: `[role_candidates]` in the library's config, else the
    pilot's evidence-backed defaults."""
    section = (config or {}).get("role_candidates")
    chosen = section.get(role) if isinstance(section, dict) else None
    if isinstance(chosen, str):
        chosen = [chosen]
    if not isinstance(chosen, list) or not any(str(m).strip() for m in chosen):
        chosen = DEFAULT_CANDIDATES.get(role, [])
    seen, out = set(), []
    for model in chosen:
        model = str(model).strip()
        if model and model.casefold() not in seen:
            seen.add(model.casefold())
            out.append(model)
    return out


# The roles a model for `role` must differ from: the Oracle from every contributor, the Doctor from
# the worker, and a contributor from the Oracle (work_service._fallback_route states the same rules).
INDEPENDENT_OF = {"oracle": ("clerk", "repair", "research_helper"), "repair": ("clerk", "oracle"),
                  "clerk": ("repair", "oracle"), "research_helper": ("oracle",)}


def independence_conflict(vault: Any, role: str, model: str) -> str:
    """Why `model` may not be this role's, by resolved model id (oracle.resolved_model), or ''."""
    from .oracle import resolved_model
    for other in INDEPENDENT_OF.get(role, ()):
        if resolved_model(vault, other) and resolved_model(vault, other) == normal(model):
            return f"{model} is the {other}'s model; the {role} must differ"
    return ""


def route_problems(vault: Any, role: str) -> list[str]:
    """The independence rules, checked on the role's *current* assignment (the post-repair check)."""
    from .oracle import resolved_model
    own = resolved_model(vault, role)
    if not own:
        return [f"the {role} has no assignment"]
    return [f"the {role} and the {other} resolve to one model ({own})"
            for other in INDEPENDENT_OF.get(role, ()) if resolved_model(vault, other) == own]


def _states() -> tuple:
    from .hosts import QUALIFICATION_STATES
    return QUALIFICATION_STATES


def rating(app: Any, host_id: str, model: str, role: str) -> str:
    q = app.qualifications.get(host_id, model, role)
    return q.status if q else ""


def rated_at_least_screened(app: Any, host_id: str, model: str, role: str) -> bool:
    status = rating(app, host_id, model, role)
    states = _states()
    return bool(status) and status in states and states.index(status) >= states.index("screened")


def _run_id(run: Any) -> str:
    return str(run.get("id") if isinstance(run, dict) else getattr(run, "id", "") or "")


class R6InvocationBudget:
    """R6's provider calls, accounted by the library's existing WorkService ledger."""

    def __init__(self, app: Any, ctx: Any, *, usd: float, seconds: float, calls: int):
        from .work_service import WorkInvocationRuntime
        self.app, self.ctx = app, ctx
        self.service = app._work_service()
        self.ticket_id = self.service.create_invocation_budget(
            ctx, purpose="R6 role requalification provider-call budget", usd=usd,
            seconds=seconds, calls=calls, output_tokens=4096)
        self.usd, self.seconds, self.calls = float(usd), float(seconds), int(calls)
        self._route = local()
        self.runtime = WorkInvocationRuntime(
            self.service, self.ticket_id, ctx, app.invocation_runtime, self._route_for)

    @contextmanager
    def candidate(self, role: str, host_id: str, model: str):
        previous = getattr(self._route, "candidate", None)
        self._route.candidate = (role, host_id, model)
        try:
            yield
        finally:
            self._route.candidate = previous

    def _route_for(self, role: str, provider: Any, payload: Any) -> dict:
        from .providers import provider_timeout, role_timeout_for, with_timeout
        profile = self.app.profiles.get(role)
        selected = getattr(self._route, "candidate", None)
        if selected and selected[0] == role:
            _, host_id, model = selected
            route = {"host_id": host_id, "provider": host_id, "model": model}
        else:
            binding_role = self.app._profile_binding_role(profile)
            route = self.app._role_choice(binding_role)
            if not route:
                raise WorkError("WORK_ROUTE_REQUIRED: no configured route for " + role)
            route = dict(route)
        seconds = role_timeout_for(self.app.vault.config(), role)
        if seconds:
            provider = with_timeout(provider, seconds)
        rate_card = self.app._route_rate_card(route, profile)
        if not rate_card:
            raise WorkError("WORK_ROUTE_REQUIRED: no auditable prices for " + role)
        context_tokens = self.app._route_context_limit(route, profile)
        return {"provider": provider, "profile": profile, "rate_card": rate_card,
                "context_tokens": context_tokens, "output_tokens": payload.max_tokens,
                "timeout_seconds": provider_timeout(provider)}

    def spent_and_reserved(self) -> float:
        usage = self.service.get(self.ticket_id)["usage"]
        return float(usage["spent_usd"]) + float(usage["reserved_usd"])

    def finish(self, *, status: str, reason: str = "") -> None:
        self.service.finish_invocation_budget(self.ticket_id, status=status, reason=reason)


def _l1_screen(app: Any, host_id: str, model: str, role: str,
               call_budget: R6InvocationBudget | None = None) -> dict:
    """The L0 then L1 screen, as the trial script does it; the outcome and the L1 run id."""
    app.run_qualification(host_id, model, role, level="L0")
    if call_budget is None:
        result = app.run_qualification(host_id, model, role, level="L1", confirm_spend=True)
    else:
        with call_budget.candidate(role, host_id, model):
            result = app.run_qualification(host_id, model, role, level="L1",
                                           approved_mandate=True,
                                           invocation_runtime=call_budget.runtime)
    run = (result or {}).get("run") or {}
    outcome = run.get("outcome") if isinstance(run, dict) else getattr(run, "outcome", "")
    return {"passed": outcome == "pass", "run": _run_id(run)}


# -- role_requalify -----------------------------------------------------------------

def requalify(app: Any, role: str, failing_model: str, budget_usd: float, *, host_id: str = HOST_ID,
              screen: Callable[[str], dict] | None = None, probes: Callable[[str], dict] | None = None,
              spent: Callable[[], float] | None = None,
              call_budget: R6InvocationBudget | None = None) -> dict:
    """Find a replacement model for `role`; change nothing.

    ``screen(model)`` and ``probes(model)`` default to the Core's L1 screen and the work-role
    probes; a test injects fakes (no network). ``spent`` reads the library's cumulative spend."""
    role = str(role or "").strip()
    if role == "lead":
        raise WorkError("WORK_ROLE_LEAD: the Lead is the person's (set_lead); a remedy never changes it")
    if role not in ROLES:
        raise WorkError(f"WORK_ROLE: role is one of {', '.join(ROLES)}")
    try:
        budget = float(budget_usd)
    except (TypeError, ValueError):
        raise WorkError("WORK_BUDGET: budget_usd is a number of dollars") from None
    if not 0 < budget <= MAX_BUDGET_USD:
        raise WorkError(f"WORK_BUDGET: budget_usd is above zero and at most {MAX_BUDGET_USD}")
    if call_budget is not None:
        budget = min(budget, call_budget.usd)
    spent = spent or (call_budget.spent_and_reserved if call_budget is not None
                      else lambda: app.usage_log.spent())
    before = spent()
    used = lambda: round(spent() - before, 6)
    screen = screen or (lambda model: _l1_screen(app, host_id, model, role, call_budget))
    if probes is None and call_budget is not None:
        def probes(model):
            with call_budget.candidate(role, host_id, model):
                return run_work_probes(app, role, model, host_id=host_id,
                    invocation_runtime=call_budget.runtime,
                    stop=lambda: "WORK_BUDGET_EXHAUSTED" if used() >= budget else "")
    elif probes is None:
        probes = lambda model: run_work_probes(
            app, role, model, host_id=host_id,
            stop=lambda: "budget" if used() + PROBE_RESERVE_USD > budget else "")
    report: dict[str, Any] = {"role": role, "failing_model": failing_model, "found": False,
                              "proposed_model": "", "evidence_runs": [], "l1_run": "", "rated": "",
                              "budget_usd": budget, "candidates": [], "reason": ""}
    tried = 0
    for model in candidates_for(app.vault.config(), role):
        row: dict[str, Any] = {"model": model}
        report["candidates"].append(row)
        if normal(model) == normal(failing_model):
            row.update(outcome="skipped", reason="the failing model")
            continue
        below = rating(app, host_id, model, role)
        if below and below in _states() and _states().index(below) < _states().index("screened"):
            row.update(outcome="skipped", reason=f"the Core rates it {below} for {role}")
            continue
        conflict = independence_conflict(app.vault, role, model)
        if conflict:
            row.update(outcome="skipped", reason=conflict)
            continue
        if tried >= MAX_CANDIDATES:
            row.update(outcome="skipped", reason=f"only {MAX_CANDIDATES} candidates are tried")
            continue
        if ((call_budget is None and used() + L1_RESERVE_USD > budget)
                or (call_budget is not None and used() >= budget)):
            row.update(outcome="stopped", reason="budget")
            report["reason"] = ("WORK_BUDGET_EXHAUSTED: " if call_budget is not None else "") + \
                f"budget ${budget:.2f} reached before {model} could be screened"
            break
        tried += 1
        screened = screen(model)
        row["l1_run"] = screened.get("run", "")
        if not screened.get("passed"):
            row.update(outcome="failed_l1", reason="the L1 screen did not pass")
            continue
        if role not in PROBED:
            result = {"passed": True, "passing_runs": [screened.get("run", "")], "diagnosis": "", "stopped": ""}
        else:
            result = probes(model)
        if result.get("stopped"):
            row.update(outcome="stopped", reason=str(result["stopped"]), spent_usd=used())
            report["reason"] = (str(result["stopped"]) + ": " if str(result["stopped"]).startswith("WORK_") else "") + \
                f"budget ${budget:.2f} reached while probing {model}"
            break
        if not result.get("passed"):
            row.update(outcome="failed_probes", reason=str(result.get("diagnosis") or "probes did not all pass"),
                       runs=list(result.get("runs") or []))
            continue
        if not rated_at_least_screened(app, host_id, model, role):
            row.update(outcome="not_rated", reason=f"the Core rates it {rating(app, host_id, model, role) or 'unrated'}"
                                                   " after the probes; screened is the least")
            continue
        row.update(outcome="passed", runs=list(result.get("passing_runs") or []))
        report.update(found=True, proposed_model=model, evidence_runs=list(result.get("passing_runs") or []),
                      l1_run=screened.get("run", ""), rated=rating(app, host_id, model, role))
        break
    report["spent_usd"] = used()
    if not report["found"] and not report["reason"]:
        report["reason"] = ("no candidate: " + "; ".join(
            f"{c['model']}: {c.get('reason') or c.get('outcome')}" for c in report["candidates"])) if report[
            "candidates"] else f"no candidates are configured for {role} ([role_candidates])"
    return report


# -- role_assign --------------------------------------------------------------------

def assign(app: Any, role: str, model: str, evidence_runs: list, *, host_id: str = HOST_ID,
           defer: bool = False) -> dict:
    """Set `role`'s route to `model` on that model's own passing runs; return the previous route.

    Refuses the Lead, any role a remedy may not change, evidence that is not this model's passing
    runs for this role (for the probed roles: three L2 work-role runs, repeats 1-3, at the role's
    effort and the current fingerprints), and a model that would break independence. ``defer``
    validates and returns the assignment proposal without changing the route, for R6's
    pre-commit Oracle check."""
    role, model = str(role or "").strip(), str(model or "").strip()
    if role == "lead":
        raise WorkError("WORK_ROLE_LEAD: the Lead is the person's (set_lead); a remedy never changes it")
    if role not in ROLES:
        raise WorkError(f"WORK_ROLE: role is one of {', '.join(ROLES)}")
    if not model:
        raise WorkError("WORK_ASSIGN: a model is required")
    ids = [str(i) for i in (evidence_runs or []) if str(i).strip()]
    runs = {r.id: r for r in app.qualifications.runs_for(host_id, model, role)}
    foreign = [i for i in ids if i not in runs]
    if not ids or foreign:
        raise WorkError(f"WORK_ASSIGN_EVIDENCE: {foreign or 'no evidence runs'} are not {model}'s runs for {role}")
    failing = [i for i in ids if runs[i].outcome != "pass"]
    if failing:
        raise WorkError(f"WORK_ASSIGN_EVIDENCE: runs {failing} did not pass")
    if role in PROBED:
        from .providers import reasoning_effort_for
        fps = app._qualification_fingerprints(host_id, model, role)
        effort = reasoning_effort_for(app.vault.config(), role, model)
        usable = [runs[i] for i in ids if runs[i].level == "L2" and runs[i].scenario == CONTRACT
                  and runs[i].compatibility_fingerprint == fps["compatibility"]
                  and runs[i].behavior_fingerprint == fps["behavior"]
                  and (runs[i].probe_validation or {}).get("configured_effort", "") == effort]
        if len(usable) != len(ids) or {r.probe_validation.get("repeat") for r in usable} < {1, 2, 3}:
            raise WorkError(f"WORK_ASSIGN_EVIDENCE: {role} needs the model's three passing current work-role "
                            f"probes at effort {effort or 'default'}")
    elif not any(runs[i].level == "L1" for i in ids):
        raise WorkError(f"WORK_ASSIGN_EVIDENCE: {role} needs the model's passing L1 run")
    conflict = independence_conflict(app.vault, role, model)
    if conflict:
        raise WorkError("WORK_ASSIGN_INDEPENDENCE: " + conflict)
    previous_binding = app.role_routes.raw().get(role)
    previous = None
    if previous_binding is not None:
        previous = {"host_id": getattr(previous_binding, "host_id", ""), "model": getattr(previous_binding, "model_id", ""),
                    "inherits_from": getattr(previous_binding, "inherits_from", "") or ""}
    restore = ({"role": role, "route": {"host_id": previous["host_id"], "model": previous["model"]}}
               if previous and previous["model"] and not previous["inherits_from"]
               else {"role": role, "route": None} if previous is None else None)
    compensation = ({"tool": "set_role_route", "arguments": restore} if restore else
                    {"tool": "set_role_route", "arguments": None,
                     "note": "the previous route was inherited; restore the inheritance by hand"})
    if defer:
        return {"role": role, "model": model, "assigned": False, "deferred": True,
                "evidence_runs": ids, "previous": previous, "compensation": compensation, "warnings": []}
    outcome = app.set_role_route(role, {"host_id": host_id, "model": model})
    return {"role": role, "model": model, "assigned": True, "evidence_runs": ids,
            "previous": previous,
            "compensation": compensation,
            "warnings": list((outcome or {}).get("warnings") or []) if isinstance(outcome, dict) else []}


# -- the repair loop's Oracle evidence (repair.py) ---------------------------------

def ticket_evidence_check(ticket: dict) -> dict:
    """Pre-check evidence, deterministic: the ticket's own evidence names a role, a model, a known
    pattern, and the attempts it came from. The Oracle then reads the same payload."""
    evidence = ticket.get("evidence") or {}
    problems = []
    try:
        role, model = parse_scope(ticket.get("scope", ""))
    except ValueError as exc:
        return {"ok": False, "problems": [str(exc)]}
    findings = [f for f in evidence.get("findings", []) if isinstance(f, dict)]
    if role not in ROLES:
        problems.append(f"{role!r} is not a role a remedy may change")
    if not findings or any(f.get("pattern") not in PATTERNS for f in findings):
        problems.append("the ticket names no format, timeout or output-limit pattern")
    if not any(f.get("attempt_ids") for f in findings):
        problems.append("the ticket names no attempts as evidence")
    return {"ok": not problems, "problems": problems, "role": role, "model": model,
            "patterns": sorted({f.get("pattern") for f in findings})}


def post_route_check(app: Any, vault: Any, role: str, failing_model: str, *, host_id: str = HOST_ID,
                     candidate: dict[str, Any] | None = None) -> dict:
    """Post-check a candidate before commit, or the current route after an ordinary assignment."""
    from .oracle import resolved_model
    problems: list[str] = []
    current = resolved_model(vault, role)
    if candidate:
        model = str(candidate.get("model") or "")
        candidate_host = str(candidate.get("host_id") or host_id)
        if not model:
            problems.append("the proposed route has no model")
        elif normal(model) == normal(failing_model):
            problems.append(f"the proposed {role} route is still the failing model")
        conflict = independence_conflict(vault, role, model)
        if conflict:
            problems.append(conflict)
    else:
        if not current:
            problems.append(f"the {role} has no assignment")
        elif current == normal(failing_model):
            problems.append(f"the {role} still resolves to the failing model")
        candidate_host, model = "", ""
    binding = None
    try:
        from .role_routes import RoleRouteStore
        binding = RoleRouteStore(vault).resolve(role)
    except Exception:                                   # noqa: BLE001
        problems.append(f"the {role} route cannot be read")
    evidence: dict[str, Any] = {}
    if app is not None and (candidate or binding is not None):
        model = model if candidate else binding.model_id
        route_host = candidate_host if candidate else (binding.host_id or host_id)
        runs = app.qualifications.runs_for(route_host, model, role)
        passing = [r for r in runs if r.outcome == "pass"]
        evidence = {"model": model, "passing_runs": [r.id for r in passing],
                    "failed_runs": [r.id for r in runs if r.outcome != "pass"]}
        if candidate:
            expected = {str(value) for value in candidate.get("evidence_runs") or []}
            evidence["candidate_evidence_runs"] = sorted(expected)
            known = {r.id: r for r in runs}
            if not expected or any(value not in known or known[value].outcome != "pass" for value in expected):
                problems.append("the proposed route's evidence runs are missing or not passing")
        if role in PROBED:
            from .providers import reasoning_effort_for
            effort = reasoning_effort_for(app.vault.config(), role, model)
            fps = app._qualification_fingerprints(route_host, model, role)
            work = [r for r in runs if r.level == "L2" and r.scenario == CONTRACT
                    and r.compatibility_fingerprint == fps["compatibility"]
                    and r.behavior_fingerprint == fps["behavior"]
                    and (r.probe_validation or {}).get("configured_effort", "") == effort]
            evidence["work_role_runs"] = [r.id for r in work]
            if (len(work) < 3 or any(r.outcome != "pass" for r in work)
                    or not {1, 2, 3} <= {r.probe_validation.get("repeat") for r in work}):
                problems.append(f"{model} has no three passing current work-role probes for {role}")
        elif not passing:
            problems.append(f"{model} has no passing qualification run for {role}")
        if not rated_at_least_screened(app, route_host, model, role):
            problems.append(f"the Core rates {model} below screened for {role}")
    elif app is None:
        problems.append("no qualification store is available to check the new route")
    if not candidate:
        problems += [p for p in route_problems(vault, role) if "no assignment" not in p]
    return {"ok": not problems, "problems": problems, "role": role, "failing_model": failing_model,
            "current_model": current, "candidate_model": model if candidate else "", "evidence": evidence}
