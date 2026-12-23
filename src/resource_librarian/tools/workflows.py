"""Workflows and pipelines as tools: list, validate, save, accept, run."""
from __future__ import annotations

from dataclasses import replace

from .. import clerk, workflows
from ..registry import REGISTRY, Card, Context, tool
from ..rules import Refusal


def _library(ctx: Context) -> workflows.Library:
    return workflows.Library(ctx.vault)


def _router(ctx: Context) -> workflows.Router:
    """A surface's router, else a `[routing]` model in config.toml, else the Clerk this
    library reads with (the one chosen in Settings, then `[clerk]`, then a fallback).
    2026-11-19 (WF-D4): the Settings Clerk was never read here, so every reasoned
    pipeline started from the app paused with "no routing model is configured"."""
    if "router" in ctx.extras:
        return ctx.extras["router"]
    routing = ctx.vault.config().get("routing") or {}
    endpoint = None
    if routing.get("provider"):
        try:
            endpoint = clerk.from_config(routing)
        except clerk.ClerkUnavailable:
            endpoint = None
        # Metered like the library's Clerk (clerk_endpoint binds the same runtime).
        clerk.bind_invocation_runtime(endpoint, ctx.extras.get("invocation_runtime"), "clerk")
    if endpoint is None:
        from .staging import clerk_endpoint
        try:
            endpoint = clerk_endpoint(ctx)
        except clerk.ClerkUnavailable:
            endpoint = None
    return workflows.Router(endpoint)


@tool("list_workflows", tier="consult", effect="read", returns=("definitions",),
      card=Card("The workflows and pipelines this vault can run: the standard set and its own",
                "choosing automated work to run"))
def list_workflows(ctx: Context) -> dict:
    library = _library(ctx)
    out = []
    ordered = sorted(library.all().values(), key=lambda definition: (
        workflows.PROCESS_KINDS.index(definition.kind), definition.name))
    for d in ordered:
        if not library.can_discover(ctx, d):
            continue
        report = workflows.validate(d, library)
        out.append({"name": d.name, "kind": d.kind, "origin": d.origin,
                    "purpose": d.data.get("purpose", ""), "tier": report["tier"],
                    "valid": report["valid"], "accepted": library.is_accepted(d),
                    "inputs": d.data.get("inputs") or {}})
    return {"definitions": out}


@tool("process_manifest", tier="consult", effect="read",
      returns=("manifest", "valid", "problems", "suitable", "unsuitable"),
      card=Card("A workflow or pipeline's manifest: its components, every action it can take with "
                "each action's tier, effect and the state it can change, and a roll-up; with a "
                "parent's mandate, whether the process is suitable for it",
                "before composing a process into a parent, or approving what a run may do",
                "Compiled from the definition and the registry, never written by hand. Its digest "
                "covers every action's implementation, so a changed action makes it stale. A mandate "
                "is {max_tier, effects, changes, open_world, deny, parent_layer}"))
def process_manifest(ctx: Context, name: str, mandate: dict | None = None) -> dict:
    from .. import manifests
    library = _library(ctx)
    if not library.can_discover(ctx, library.get(name)):
        raise Refusal("PERSON_CONFIRMS", "the process is outside the accepted repertoire mount")
    manifest = manifests.compile_process(name, library)
    problems = manifests.problems_in(manifest)
    out = {"manifest": manifest, "valid": not problems, "problems": problems}
    if mandate is not None:
        unsuitable = manifests.check(manifest, mandate)
        out.update(suitable=not unsuitable, unsuitable=unsuitable)
    return out


@tool("show_workflow", tier="consult", effect="read",
      card=Card("One workflow or pipeline: its YAML and its validation", "before running it"))
def show_workflow(ctx: Context, name: str) -> dict:
    library = _library(ctx)
    d = library.get(name)
    if not library.can_discover(ctx, d):
        raise Refusal("PERSON_CONFIRMS", "the process is outside the accepted repertoire mount")
    return {"name": d.name, "kind": d.kind, "origin": d.origin, "yaml": d.text,
            "accepted": library.is_accepted(d), **workflows.validate(d, library)}


@tool("validate_workflow", tier="consult", effect="read",
      card=Card("Check a workflow or pipeline definition without saving it",
                "drafting a new definition", "Lists every problem at once"))
def validate_workflow(ctx: Context, yaml_text: str) -> dict:
    return workflows.validate(workflows.parse(yaml_text), _library(ctx))


@tool("save_workflow", tier="contribute", effect="write", scope="library",
      card=Card("Save a workflow or pipeline into this vault",
                "a definition validates and should be kept",
                "Refused unless valid. Saved by an agent it waits for a person's acceptance "
                "before anything but a person may run it"))
def save_workflow(ctx: Context, yaml_text: str) -> dict:
    can_accept = (ctx.tier == "curate" and ctx.extras.get("caller_kind") in {None, "person"}
                  and not ctx.extras.get("actor"))
    return _library(ctx).save(yaml_text, accepted_by_person=can_accept, ctx=ctx)


ELIGIBLE_HEAD, ELIGIBLE_TAIL = 8, 24


def _eligible_reads(calls: list[dict], allowed: set[str]) -> str:
    """The successful source reads of a trace, each with its original call number.

    The first eight and the last twenty-four are shown when there are more than that, with the
    total and the numbers elided, so a read from early in a long trace stays selectable. Each row
    carries the length of its arguments and a short trace digest, so reads that share their first
    90 characters can still be told apart. The call number is the position in the whole trace."""
    import json
    rows = []
    for number, event in enumerate(calls, 1):
        if event.get("ok") and event.get("tool") in allowed:
            shown = json.dumps(event.get("args", {}), ensure_ascii=False)
            more = f"+{len(shown) - 90} more chars" if len(shown) > 90 else "complete"
            rows.append((number, f"{number} {event['tool']}({shown[:90]}) [{more}] #{str(event.get('h', ''))[:8]}"))
    if not rows:
        return "this trace has no successful source reads yet"
    if len(rows) > ELIGIBLE_HEAD + ELIGIBLE_TAIL:
        hidden = rows[ELIGIBLE_HEAD:-ELIGIBLE_TAIL]
        gap = f"... {len(hidden)} more eligible reads, calls {hidden[0][0]}-{hidden[-1][0]}, not listed ..."
        shown_rows = [r[1] for r in rows[:ELIGIBLE_HEAD]] + [gap] + [r[1] for r in rows[-ELIGIBLE_TAIL:]]
    else:
        shown_rows = [r[1] for r in rows]
    return "eligible reads in this trace: " + "; ".join(shown_rows) + f" (of {len(rows)} eligible)"

@tool("draft_workflow_from_trace", tier="contribute", effect="write", scope="library",
      card=Card("Draft a reusable workflow from successful reads in this session",
                "reusing a source-review or co-work procedure",
                "Select chronological call numbers from the session trace; call it with call_numbers=[] "
                "to list this session's eligible reads and their numbers. Values become named workflow "
                "inputs. The resulting definition still needs the person's acceptance."))
def draft_workflow_from_trace(ctx: Context, name: str, purpose: str, call_numbers: list[int]) -> dict:
    from ..session import SessionStore, verify_chain
    from ..vault import jsonl_lines
    from ..work_context import Artifacts, sha
    import json
    import yaml

    if not ctx.session:
        raise Refusal("SESSION_REQUIRED", "open a session with the source trace first")
    path = SessionStore(ctx.vault).path(ctx.session)
    raw = path.read_text(encoding="utf-8")
    lines = jsonl_lines(raw)
    problem = verify_chain(lines)
    if problem:
        raise TypeError(f"cannot propose from a broken session trace: {problem}")
    calls = [event for line in lines if line.strip() for event in (json.loads(line),)
             if event.get("type") == "call"]
    allowed = {"get_note", "read_file", "read_project", "read_source_file", "search", "check_quote"}

    # F-R3-22: the numbers are positions in the session trace, and no
    # tool showed them, so the Lead guessed and was refused. An empty or wrong selection
    # now comes back with the eligible reads and their numbers.
    def eligible() -> str:
        return _eligible_reads(calls, allowed)

    if not call_numbers:
        return {"eligible": eligible(), "next": "call again with the call_numbers to keep"}
    if (len(call_numbers) > 8 or call_numbers != sorted(set(call_numbers)) or call_numbers[0] < 1):
        raise TypeError("choose one to eight distinct chronological call numbers; " + eligible())
    if call_numbers[-1] > len(calls):
        raise TypeError("a selected call is outside this session trace; " + eligible())
    input_types = {"string": "string", "integer": "integer", "boolean": "boolean",
                   "number": "number", "array": "list", "object": "object"}
    inputs, steps, receipts = {}, [], []
    for index, number in enumerate(call_numbers, 1):
        event = calls[number - 1]
        action = event.get("tool")
        if not event.get("ok") or action not in allowed or action not in REGISTRY:
            raise TypeError(f"call {number} is not a supported successful source read; {eligible()}")
        spec = REGISTRY.get(action)
        if spec.effect != "read":
            raise TypeError(f"call {number} can no longer run as a read")
        schema = spec.json_schema()
        names = set(event.get("args", {})) | set(schema.get("required", ()))
        args = {}
        for key in sorted(names):
            kind = schema["properties"].get(key, {}).get("type")
            if not isinstance(kind, str) or kind not in input_types:
                raise TypeError(f"call {number} argument {key!r} cannot become a typed input")
            parameter = f"step{index}_{key}"
            inputs[parameter] = {"type": input_types[kind]}
            args[key] = {"from": f"inputs.{parameter}"}
        steps.append({"id": f"step{index}", "action": action, "args": args})
        receipts.append({"call": number, "action": action, "event_hash": event.get("h", "")})
    definition = {"workflow": name, "purpose": purpose, "inputs": inputs, "steps": steps,
                  "mandate": {"effects": ["read"], "max_tier": "contribute"},
                  "handoff": True, "outputs": {"result": {"from": f"steps.step{len(steps)}"}}}
    library = _library(ctx)
    if name in library.all():
        raise TypeError("choose a new name for this trace proposal")
    text = yaml.safe_dump(definition, sort_keys=False, allow_unicode=True)
    accepted = next((row for row in library.all().values()
                     if row.kind == "workflow" and library.is_accepted(row) and library.can_discover(ctx, row)
                     and all(row.data.get(key) == definition[key]
                             for key in ("inputs", "steps", "mandate", "handoff", "outputs"))), None)
    saved = {"reused": accepted.name, "kind": accepted.kind, "accepted": True} if accepted else (
        library.save(text, accepted_by_person=False, ctx=ctx))
    reference = Artifacts(ctx.vault).put({"kind": "process_trace_proposal", "schema_version": 1,
        "source_session": ctx.session, "trace_sha256": sha(raw.encode("utf-8")),
        "selected_calls": receipts, "proposal_digest": workflows.parse(text).digest,
        "process": saved.get("reused", name)})
    next_step = ("Use the accepted workflow." if saved.get("reused") else
                 "Report these typed inputs and steps as given; a person accepts the saved workflow.")
    # F-R3-24: the result told the Lead to review the typed inputs but
    # carried none, and it reported invented input names. It now carries them.
    return {**saved, "source_trace": reference,
            "inputs": {key: value["type"] for key, value in inputs.items()},
            "steps": [{"step": step["id"], "action": step["action"], "from_call": receipt["call"]}
                      for step, receipt in zip(steps, receipts)],
            "next": next_step}


@tool("accept_workflow", tier="curate", effect="write", scope="library",
      card=Card("Accept a saved workflow or pipeline so it may run unattended",
                "you have read it",
                "Person-only: an accepted workflow runs without anyone watching each step, so "
                "only a person who has read it may accept it. Tied to its exact text; an edit "
                "revokes it"))
def accept_workflow(ctx: Context, name: str) -> dict:
    if ctx.extras.get("caller_kind") not in {None, "person"} or ctx.extras.get("actor"):
        raise Refusal("PERSON_CONFIRMS", "only the person may accept a process")
    return _library(ctx).accept(name)


def _run(ctx: Context, name: str, inputs: dict | None, kind: str) -> dict:
    library = _library(ctx)
    d = library.get(name)
    if d.kind != kind:
        raise TypeError(f"{name!r} is a {d.kind}; use run_{d.kind}")
    commission_id = str(ctx.extras.get("commission_id") or "")
    if commission_id:
        from ..commissions import CommissionStore, inputs_digest
        tool_name = f"run_{kind}"
        authorized = CommissionStore(ctx.vault).authorize(
            ctx, tool=tool_name, process=name, inputs_digest=inputs_digest(inputs or {}))
        ctx = replace(ctx, extras={**ctx.extras, "commission_process": name,
                                   "commission_inputs_digest": authorized["inputs_digest"]})
    # A pipeline or workflow is an audited definition (a shipped one, or one a person accepted): its steps
    # are the sanctioned expansion of this one call, so the turn's task-sized tool bundle does not apply to
    # them, as it does not to a macro's inner calls. Each step still passes the registry: tier, permissions,
    # taint and the session's gates. Without this, `ingest-folder` was refused at its first step
    # (TOOL_BUNDLE_REFUSED on folder_accept_policy and folder_queue_accepted).
    ctx = replace(ctx, extras={**ctx.extras,
                               "macro_expansion_depth": int(ctx.extras.get("macro_expansion_depth") or 0) + 1})
    runner = workflows.Runner(library, ctx, _router(ctx),
                              require_accepted=ctx.tier != "curate")
    return runner.start(name, inputs or {})


@tool("run_workflow", tier="consult", effect="write", scope="session", open_world=True,
      orchestrates=True,
      returns=("run", "status", "outputs", "steps"),
      card=Card("Run a workflow: a standard set of actions, with no model",
                "a known sequence of actions should happen",
                "Each step runs with the caller's own tier and the session's gates"))
def run_workflow(ctx: Context, name: str, inputs: dict | None = None,
                 commission_id: str = "") -> dict:
    if commission_id:
        ctx = replace(ctx, extras={**ctx.extras, "commission_id": commission_id})
    return _run(ctx, name, inputs, "workflow")


@tool("run_pipeline", tier="consult", effect="write", scope="session", open_world=True,
      orchestrates=True,
      returns=("run", "status", "outputs", "steps"),
      card=Card("Run a pipeline: workflows in sequence, routed by declared conditions or by "
                "a model choosing among fixed options",
                "a multi-stage job should run, possibly in the background",
                "Pauses (never guesses) when a routing model is unavailable"))
def run_pipeline(ctx: Context, name: str, inputs: dict | None = None,
                 commission_id: str = "") -> dict:
    if commission_id:
        ctx = replace(ctx, extras={**ctx.extras, "commission_id": commission_id})
    return _run(ctx, name, inputs, "pipeline")


@tool("run_sprint", tier="consult", effect="write", scope="session", open_world=True,
      orchestrates=True, returns=("run", "status", "outputs", "steps"),
      card=Card("Run an accepted sprint through the process runner",
                "a planned multi-stage objective should run",
                "Every step remains subject to the caller's permissions and commission"))
def run_sprint(ctx: Context, name: str, inputs: dict | None = None,
               commission_id: str = "") -> dict:
    if commission_id:
        ctx = replace(ctx, extras={**ctx.extras, "commission_id": commission_id})
    return _run(ctx, name, inputs, "sprint")


@tool("run_status", tier="consult", effect="read",
      card=Card("Where a workflow or pipeline run is: finished, paused, failed or running",
                "checking on a run"))
def run_status(ctx: Context, run_id: str) -> dict:
    return workflows.RunStore(ctx.vault).status(run_id)


@tool("run_resume", tier="consult", effect="write", scope="session", open_world=True,
      orchestrates=True,
      card=Card("Continue a paused run, optionally with a person's route choices",
                "a run paused at a routing step",
                "`choices` maps a paused step key to an option; only a person may give them"))
def run_resume(ctx: Context, run_id: str, choices: dict | None = None) -> dict:
    if choices and ctx.tier != "curate":
        raise Refusal("PERSON_CONFIRMS", "choosing a route by hand is a person's decision")
    # A resumed run is an audited continuation of a previously accepted definition: its steps
    # are the sanctioned expansion of this one call, so the turn's task-sized tool bundle does not apply to
    # them, as it does not to a macro's inner calls. Each step still passes the registry: tier, permissions,
    # taint and the session's gates.
    ctx = replace(ctx, extras={**ctx.extras,
                               "macro_expansion_depth": int(ctx.extras.get("macro_expansion_depth") or 0) + 1})
    runner = workflows.Runner(_library(ctx), ctx, _router(ctx),
                              require_accepted=ctx.tier != "curate")
    return runner.resume(run_id, choices)
