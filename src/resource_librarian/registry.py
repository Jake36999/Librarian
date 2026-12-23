"""One tool registry; the CLI, the MCP server and the chat are generated from it.

V1 kept three hand-written lists of what an agent could do (the MCP `TOOLS`
table, the CLI's argument parser, the chat's schemas) and they drifted: the
2026-09-12 research pass walked around the MCP surface because the CLI could
reach things it could not. Here a tool is declared once, with its parameters,
effect, tier and card, and every surface is built from that declaration. A tool
added later reaches every surface without anybody remembering to add it.

The boundary is also here, once:

- **Closed registry.** An unregistered name is refused (`CLOSED_ACTION_REGISTRY`).
- **Tiers.** A tool outside the caller's tier is refused by name (`TIER_REFUSED`).
- **Bounds.** Arguments are coerced to their declared types and clamped to
  declared limits, and every adjustment is reported back. Silently accepting
  `limit="ten"` would be the small dishonesty `FAILURE_MUST_BE_LOUD` forbids.
- **No tracebacks.** A tool that raises returns a structured error; a
  `Refusal` returns its rule.
"""
from __future__ import annotations

import inspect
import time
import types
import typing
from dataclasses import dataclass, field, replace
from typing import Any, Callable

from .rules import Refusal

TIERS = ("consult", "contribute", "curate")
EFFECTS = ("read", "write", "vault_write")
# Where a tool that changes something may run inside a session: every write says which, so none is
# left open by being forgotten. "phase": only in its declared `phases`; "session":
# bookkeeping in any phase (a note, a task, the desk); "library": maintenance that is not
# a step of the research method, in any phase.
SCOPES = ("phase", "session", "library")

MAX_TEXT = 20_000
MAX_ECHO = 160
MAX_LIMIT = 50
MAX_ITEMS = 100
MAX_ITEM_TEXT = 2_000
# A result key, never sent anywhere: a question recorded inside a vault-writer
# operation carries the wait for its answer out of the operation, and `call`
# finishes it once the writer is free (coordination.on_writer_thread).
PERSON_WAIT = "_person_wait"
POST_WRITE = "_post_write"


PERSON_WAITED = "_person_waited"


def note_person_wait(ctx: Any, seconds: float) -> None:
    """Count time spent waiting on a person (a permission card, a question) against that person,
    not against the reply's time limit (2026-12-03: a reply that waited minutes on cards hit its
    limit with its work half done)."""
    try:
        ctx.extras[PERSON_WAITED] = float(ctx.extras.get(PERSON_WAITED, 0.0)) + max(0.0, float(seconds))
    except Exception:                                       # noqa: BLE001 - bookkeeping only
        pass


def _raised_on_purpose(exc: BaseException) -> bool:
    """Whether the innermost frame is a `raise` statement: a tool refusing its arguments,
    rather than Python raising inside it."""
    import traceback
    try:
        frames = traceback.extract_tb(exc.__traceback__)
        if not frames or frames[-1].filename == __file__:   # binding the call: an argument problem
            return True
        return (frames[-1].line or "").lstrip().startswith("raise")
    except Exception:                                       # noqa: BLE001 - classify as unexpected
        return False


def _log_tool_failure(name: str, exc: BaseException, ctx: Any,
                      arguments: dict[str, Any] | None = None) -> None:
    """Keep an unexpected tool failure's traceback in the library's own log (2026-12-03).

    The caller still gets only `Type: message` (no tracebacks reach a model), which left
    `IntegrityError: UNIQUE constraint failed: note.path` from `folder_survey` with no way to say
    where it came from. The file is diagnostics only; writing it can never fail a call."""
    try:
        import traceback
        from datetime import datetime, timezone
        vault = getattr(ctx, "vault", None)
        folder = getattr(vault, "librarian", None)
        if folder is None:
            return
        logs = folder / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        # The log keeps where it failed, not what it was given. Argument values
        # and exception messages are replaced by their length and a keyed fingerprint.
        from .delivery_trace import redact_arguments, redact_traceback
        trace = redact_traceback("".join(traceback.format_exception(
            type(exc), exc, exc.__traceback__)))[-6000:]
        shown = f"arguments: {redact_arguments(arguments)[:800]}\n" if arguments is not None else ""
        with open(logs / "tool-failures.log", "a", encoding="utf-8") as handle:
            handle.write(f"--- {stamp} {name}\n{shown}{trace}\n")
    except Exception:                                       # noqa: BLE001 - diagnostics only
        pass


@dataclass(frozen=True)
class Card:
    """What a tool is for, in a few dozen tokens: enough to choose by."""
    purpose: str
    use_when: str = ""
    note: str = ""


@dataclass
class Context:
    """What a call runs with. Surfaces build one; tools read what they need."""
    tier: str = "consult"
    vault: Any = None                 # a `vault.Vault`, when the tool needs one
    session: Any = None               # filled in by the session harness (M3)
    extras: dict[str, Any] = field(default_factory=dict)


def _bundle_refusal_detail(name: str, offered: str, ctx: Context) -> str:
    """Explain a TOOL_BUNDLE_REFUSED refusal accurately: name the phase(s) that unlock
    `name` in the current session, rather than sending the model down a dead-end macro path."""
    if ctx.session and ctx.vault is not None:
        try:
            from .phases import DECLARATION
            from .session import SessionStore
            session = SessionStore(ctx.vault).load(ctx.session)
            unlock_in: list[str] = []
            for p in session.phases:
                if p == session.phase:
                    continue
                decl = DECLARATION.phases.get(p)
                phase_tools: set[str] = set()
                if decl is not None:
                    phase_tools.update(decl.tools)
                    phase_tools.update(decl.extras.get(session.purpose, ()))
                if p == "frame" and session.purpose in DECLARATION.bootstrap_purposes:
                    phase_tools.update(DECLARATION.bootstrap_tools)
                if name in phase_tools:
                    unlock_in.append(p)
            if unlock_in:
                return (
                    f"{name!r} is not in the {session.phase!r} phase bundle ({offered}); "
                    f"it becomes available in phase(s): {', '.join(unlock_in)} — "
                    f"complete {session.phase!r} and call `advance` to reach it"
                )
            from .agent_runtime import MACROS
            in_macro = any(step.tool == name for m in MACROS.values() for step in m.steps)
            if in_macro:
                return (
                    f"{name!r} is not in the {session.phase!r} phase bundle ({offered}); "
                    "use macro_plan/macro_run or run_pipeline/run_resume for an audited expansion"
                )
            return (
                f"{name!r} is not offered in a {session.purpose!r} session "
                f"(current {session.phase!r} phase bundle: {offered})"
            )
        except Exception:  # noqa: BLE001 - fall back cleanly on synthetic test contexts
            pass
    return (
        f"{name!r} is not in this turn's task-sized tool bundle ({offered}); "
        "use macro_plan/macro_run or run_pipeline/run_resume for an audited expansion"
    )


def _profile_tier(ctx: Context) -> str:
    """Apply an explicitly selected agent profile as a privilege ceiling.

    A profile is an affordance and budget policy, not a way to promote a
    caller.  Person-initiated curate calls omit ``agent_profile`` (or set
    ``enforce_agent_profile`` false) and therefore retain their existing
    interactive authority.
    """
    requested = ctx.tier
    profile_id = ctx.extras.get("agent_profile")
    if not profile_id or ctx.extras.get("caller_kind") == "person" or \
            ctx.extras.get("enforce_agent_profile", True) is False:
        return requested
    store = ctx.extras.get("profile_store")
    if store is None:
        # The profile selector exists but its store vanished: fail closed for
        # an agent rather than silently falling back to a broader tier.
        return "consult" if requested in TIERS else requested
    try:
        profile = store.get(str(profile_id))
        ceiling = getattr(profile, "permission_ceiling", "consult")
    except Exception:  # a deleted/corrupt selected profile must not broaden a live session
        return "consult" if requested in TIERS else requested
    if requested not in TIERS or ceiling not in TIERS:
        return requested
    return TIERS[min(TIERS.index(requested), TIERS.index(ceiling))]


def _commission_allows_publication(record: dict[str, Any] | None, spec: Any,
                                   arguments: dict[str, Any], ctx: Context) -> bool:
    """Whether a Core-verified commission covers this exact provenance-sensitive decision.

    This narrow exception lets an overseer carry out an approved source decision for the
    pinned connected folder. It does not clear session taint or authorize other writes.
    """
    if not record:
        return False
    decisions = set(record.get("permitted_decisions") or ())
    if spec.name == "process_approved":
        from .commissions import inputs_digest
        if "start_batch" not in decisions or \
                "process_approved" not in set(record.get("allowed_tools") or ()) or \
                record.get("process") != "ingest-folder" or \
                (record.get("inputs") or {}).get("start_batch") is not True or \
                ctx.extras.get("commission_process") != "ingest-folder" or \
                ctx.extras.get("commission_inputs_digest") != inputs_digest(record.get("inputs") or {}) or \
                arguments.get("background") is True:
            return False
        item_ids = ctx.extras.get("_commissioned_batch_item_ids")
        if not isinstance(item_ids, (list, tuple)) or not item_ids:
            return False
        try:
            from .commissions import commissioned_batch_source_ids
            requested = [str(value) for value in item_ids]
            return len(requested) == len(set(requested)) and \
                sorted(requested) == commissioned_batch_source_ids(ctx.vault, record, requested)
        except (OSError, TypeError, ValueError, Refusal):
            return False
    if spec.name == "commission_answer":
        return ("accept_sources" in decisions and
                bool(record.get("folder_root")) and
                "commission_answer" in set(record.get("allowed_tools") or ()))
    if spec.name != "staging_decide":
        return False
    action = str(arguments.get("decision") or "")
    required = {"approve": "approve_staged_sources", "accept": "accept_sources"}.get(action)
    if not required or required not in decisions:
        return False
    folder_value = str(record.get("folder_root") or "")
    if not folder_value or "staging_decide" not in set(record.get("allowed_tools") or ()):
        return False
    try:
        from pathlib import Path
        from .staging import StagingStore
        folder = Path(folder_value).resolve()
        ids = arguments.get("item_ids")
        if not isinstance(ids, list) or not ids:
            return False
        store = StagingStore(ctx.vault)
        for item_id in ids:
            item = store.load(str(item_id))
            if item.get("kind") != "source" or item.get("sensitivity") == "review":
                return False
            candidate = item.get("source_root") or item.get("file") or \
                (item.get("fields") or {}).get("file")
            if not isinstance(candidate, str) or not candidate:
                return False
            source = Path(candidate).expanduser()
            if not source.is_absolute():
                source = ctx.vault.root / source
            resolved = source.resolve()
            if resolved != folder and not resolved.is_relative_to(folder):
                return False
        return True
    except (OSError, TypeError, ValueError):
        return False


@dataclass(frozen=True)
class ToolSpec:
    name: str
    fn: Callable[..., Any]
    tier: str
    effect: str
    card: Card
    open_world: bool = False
    needs_vault: bool = True
    idempotent: bool = True
    # Top-level fields the result always carries, when declared. Workflow
    # validation checks bindings against them; empty means "not declared".
    returns: tuple[str, ...] = ()
    # Runs outside any session, with no envelope: the clerk's tools, whose
    # caller must see the task and nothing of the research thread.
    sessionless: bool = False
    # An MCP server's own tool, registered dynamically (Registry.register),
    # never through the `@tool` decorator: offered to the lead model only,
    # never to clerk/scribe, and always seeded "ask" in the broker regardless
    # of mode (the loop wraps its result untrusted; it gets no vault access).
    external: bool = False
    # Operator-accepted connector authority, pinned in its acceptance digest.
    # A tool result/server cannot self-assert this value.
    provenance_authority: str = ""
    # An external tool's shape is the server's own JSON Schema, not something
    # to read off `fn` (a generic bridge, not a typed Python function) -
    # `json_schema()` and `coerce()` use this directly when it is set.
    schema: dict[str, Any] | None = None
    # Arguments that name something the vault or session holds, and how to
    # resolve what a model writes into the exact reference (Requirements
    # R2): {"source": "note", "brief": "brief", "target": "phase"}.
    resolve: dict[str, str] = field(default_factory=dict)
    # Reaches a project's own files; refused at the core, and left out
    # of the model's tools, while this library's project access is off.
    needs_projects: bool = False
    # See SCOPES. A read has neither; `phases` is set exactly when scope is "phase".
    scope: str = ""
    phases: frozenset[str] = frozenset()
    # The tool previews itself: before a broker asks about an applied call, it runs with
    # dry_run=True - a refusal stops the call before anyone is asked, and its result (a diff)
    # goes in the request, so the person sees exactly what they approve.
    previews: bool = False
    # Argument checks that need no vault state; run after coercion and before the broker asks.
    validate: Callable[[dict[str, Any]], None] | None = None
    # A replace-existing or multi-target write resolves what it will touch
    # before it is queued (CORE-05A): `intent(ctx, kwargs)` returns a
    # revisions.WriteIntent, and a note it cannot resolve is refused first.
    intent: Callable[[Any, dict[str, Any]], Any] | None = None
    # First-party control flow only: its mutations must be individual registry
    # calls or explicit writer submissions, never a wait inside one large write.
    orchestrates: bool = False
    # This tool can return a private continuation that must run only after its
    # enclosing VaultWriter operation has released the serial writer thread.
    post_write: bool = False

    # -- parameters, read from the function itself ---------------------------
    def parameters(self) -> list[inspect.Parameter]:
        return [p for p in inspect.signature(self.fn).parameters.values()
                if p.name != "ctx"]

    def hints(self) -> dict[str, Any]:
        return typing.get_type_hints(self.fn)

    def json_schema(self) -> dict[str, Any]:
        if self.schema is not None:
            return self.schema
        hints = self.hints()
        properties: dict[str, Any] = {}
        required: list[str] = []
        for p in self.parameters():
            properties[p.name] = _json_type(hints.get(p.name, str))
            if p.default is inspect.Parameter.empty:
                required.append(p.name)
            else:
                properties[p.name]["default"] = p.default
        return {"type": "object", "properties": properties, "required": required,
                "additionalProperties": False}

    def description(self) -> str:
        parts = [self.card.purpose.rstrip(".") + "."]
        if self.card.use_when:
            parts.append(f"Use when {self.card.use_when.rstrip('.')}.")
        if self.card.note:
            parts.append(self.card.note.rstrip(".") + ".")
        doc = inspect.getdoc(self.fn) or ""
        if doc:
            parts.append(doc.split("\n\n")[0].replace("\n", " "))
        return " ".join(parts)

    def annotations(self) -> dict[str, bool]:
        """MCP's own vocabulary, so a client can reason about effect. Hints only:
        enforcement is `Registry.call`, never these flags."""
        return {"readOnlyHint": self.effect == "read",
                "destructiveHint": False,
                "idempotentHint": self.idempotent,
                "openWorldHint": self.open_world}


def _json_type(hint: Any) -> dict[str, Any]:
    origin = typing.get_origin(hint)
    union_args = list(typing.get_args(hint))
    args = [a for a in union_args if a is not type(None)]
    if origin in (typing.Union, types.UnionType):
        if len(args) == 1:
            return _json_type(args[0])
        return {"anyOf": [_json_type(a) for a in union_args]}
    if hint is type(None):
        return {"type": "null"}
    if origin is typing.Literal:
        return {"type": "string", "enum": list(typing.get_args(hint))}
    if origin in (list, tuple) or hint in (list, tuple):
        item = _json_type(args[0]) if args else {"type": "string"}
        return {"type": "array", "items": item}
    if origin is dict or hint is dict:
        return {"type": "object"}
    if hint is bool:
        return {"type": "boolean"}
    if hint is int:
        return {"type": "integer"}
    if hint is float:
        return {"type": "number"}
    return {"type": "string"}


def clip(value: Any, limit: int = MAX_ECHO) -> str:
    """Quote a caller's input back without letting it size the reply."""
    text = str(value)
    return text if len(text) <= limit else f"{text[:limit]}... [{len(text)} chars]"


class Registry:
    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}
        # (before, after), installed by the session harness. Called for every
        # call made inside a session, so no surface can skip the phase gate.
        self.session_hooks: tuple[Callable, ...] | None = None

    # -- declaration ---------------------------------------------------------
    def tool(self, name: str, *, tier: str, effect: str, card: Card,
             open_world: bool = False, needs_vault: bool = True,
             idempotent: bool | None = None, returns: tuple[str, ...] = (),
             sessionless: bool = False, resolve: dict[str, str] | None = None,
             scope: str = "", phases: tuple[str, ...] = (),
             needs_projects: bool = False, previews: bool = False,
             intent: Callable[[Any, dict[str, Any]], Any] | None = None,
             orchestrates: bool = False, post_write: bool = False,
             validate: Callable[[dict[str, Any]], None] | None = None) -> Callable:
        if phases:
            scope = scope or "phase"
        if tier not in TIERS:
            raise ValueError(f"tier {tier!r} not in {TIERS}")
        if effect not in EFFECTS:
            raise ValueError(f"effect {effect!r} not in {EFFECTS}")
        if effect != "read" and not sessionless and scope not in SCOPES:
            raise ValueError(f"{name!r} changes something: declare scope= one of {SCOPES}, "
                             f"or phases=(...)")
        if (scope == "phase") != bool(phases):
            raise ValueError(f"{name!r}: phases=(...) goes with scope 'phase', and only with it")
        if orchestrates and (intent is not None or effect == "read"):
            raise ValueError("an orchestrator declares cumulative write effects, not a direct write intent")
        if post_write and (orchestrates or effect == "read"):
            raise ValueError("a post-write tool is a direct mutation, not a read or orchestrator")

        def register(fn: Callable[..., Any]) -> Callable[..., Any]:
            if name in self._tools:
                raise ValueError(f"tool {name!r} registered twice")
            params = inspect.signature(fn).parameters
            if "ctx" not in params:
                raise TypeError(f"{fn.__name__} must take `ctx` as its first parameter")
            self._tools[name] = ToolSpec(
                name=name, fn=fn, tier=tier, effect=effect, card=card,
                open_world=open_world, needs_vault=needs_vault,
                idempotent=(effect == "read") if idempotent is None else idempotent,
                returns=tuple(returns), sessionless=sessionless, resolve=dict(resolve or {}),
                scope=scope, phases=frozenset(phases), needs_projects=needs_projects,
                previews=previews, intent=intent, orchestrates=orchestrates,
                post_write=post_write, validate=validate)
            return fn
        return register

    # -- dynamic registration (MCP servers only) ------------------------------
    # The closed registry above is for the vault's own tools, declared once at
    # import time and never removed. An MCP server's tools come and go with the
    # server's own lifecycle (accepted, enabled, disconnected), so they go
    # through here instead - never through `tool()`, and never allowed to
    # shadow a vault tool's name.
    def register(self, spec: ToolSpec) -> None:
        if spec.orchestrates:
            raise ValueError("external tools cannot orchestrate Core writer operations")
        if not spec.external:
            raise ValueError("Registry.register is for external (MCP) tools only; "
                             "a vault tool is declared with @tool at import time")
        existing = self._tools.get(spec.name)
        if existing is not None and not existing.external:
            raise ValueError(f"{spec.name!r} is already a vault tool; an external tool "
                             f"cannot reuse its name")
        self._tools[spec.name] = spec

    def unregister(self, name: str) -> None:
        existing = self._tools.get(name)
        if existing is not None and existing.external:
            del self._tools[name]

    def external_names(self) -> list[str]:
        return sorted(n for n, s in self._tools.items() if s.external)

    # -- lookup --------------------------------------------------------------
    def __contains__(self, name: str) -> bool:
        return name in self._tools

    def get(self, name: str) -> ToolSpec:
        return self._tools[name]

    def names(self) -> list[str]:
        return sorted(self._tools)

    def for_tier(self, tier: str) -> list[ToolSpec]:
        rank = TIERS.index(tier)
        return [t for t in self._tools.values() if TIERS.index(t.tier) <= rank]

    # -- the boundary --------------------------------------------------------
    def check(self, name: str, tier: str) -> ToolSpec:
        if name not in self._tools:
            raise Refusal("CLOSED_ACTION_REGISTRY",
                          f"{clip(name, 80)!r} is not a registered tool. Registered: "
                          f"{', '.join(self.names())}. Report the gap rather than "
                          f"working around it.")
        spec = self._tools[name]
        if tier not in TIERS:
            raise Refusal("TIER_REFUSED", f"unknown tier {clip(tier, 40)!r}; tiers are {TIERS}")
        if TIERS.index(spec.tier) > TIERS.index(tier):
            raise Refusal("TIER_REFUSED",
                          f"{name!r} is granted at {spec.tier!r}; this caller is at "
                          f"{tier!r}.")
        return spec

    def call(self, name: str, arguments: dict[str, Any] | None,
             ctx: Context) -> dict[str, Any]:
        """Every surface calls tools through here, and nowhere else."""
        # A batch stage may call only its declared tools (standard/stages.yaml, M1b). The check
        # applies to the stage's own calls, not to calls those tools make in turn.
        guard = ctx.extras.get("stage_guard") if isinstance(ctx.extras, dict) else None
        if guard is not None:
            refusal = guard(name)
            if refusal is not None:
                return {"error": "refused", **refusal.to_dict()}
            ctx.extras["stage_guard"] = None
            try:
                return self.call(name, arguments, ctx)
            finally:
                ctx.extras["stage_guard"] = guard
        hooks = self.session_hooks if ctx.session and ctx.vault is not None else None
        if hooks and name in self._tools and self._tools[name].sessionless:
            hooks = None
        adjusted: list[str] = []
        permission, kwargs, intent = "no broker", None, None
        authorization: dict[str, Any] | None = None
        try:
            # An overseer presents the Core-issued commission with the root
            # workflow call. Keep it in runtime context so nested registered
            # actions can verify the same capability without copying it into
            # their own arguments or run inputs.
            raw_arguments = arguments if isinstance(arguments, dict) else {}
            if name in {"run_pipeline", "run_workflow", "run_sprint", "commission_question", "commission_answer",
                        "work_prepare", "work_approve", "work_resume", "work_cancel", "work_update"} \
                    and raw_arguments.get("commission_id"):
                ctx = replace(ctx, extras={**ctx.extras,
                                           "commission_id": str(raw_arguments["commission_id"])})
            if name.startswith("work_") and raw_arguments.get("ticket_id"):
                ctx = replace(ctx, extras={**ctx.extras, "work_ticket_id": str(raw_arguments["ticket_id"])})
            effective = _profile_tier(ctx)
            commission = None
            commission_auth = None
            commission_id = str(ctx.extras.get("commission_id") or "")
            commission_spec = self._tools.get(name)
            if commission_id and commission_spec is not None:
                from .commissions import CommissionStore, inputs_digest
                decision = ""
                if name == "process_approved":
                    decision = "start_batch"
                elif name == "staging_decide":
                    decision = {"approve": "approve_staged_sources",
                                "accept": "accept_sources"}.get(
                                    str(raw_arguments.get("decision") or ""), "")
                elif name == "repair_ticket":
                    decision = "repair_ticket"
                elif name == "commission_answer":
                    decision = "accept_sources"
                elif name == "work_prepare" and raw_arguments.get("primary_routes") is not None:
                    decision = "select_work_route"
                process_name = str(raw_arguments.get("name") or "") if name in {
                    "run_pipeline", "run_workflow", "run_sprint"} else ""
                exact_inputs = raw_arguments.get("inputs") if isinstance(
                    raw_arguments.get("inputs"), dict) else {}
                commission_store = CommissionStore(ctx.vault)
                commission_auth = (commission_store, decision, process_name,
                                   inputs_digest(exact_inputs) if process_name else "")
                commission = commission_store.authorize(
                    ctx, decision=decision, tool=name, process=process_name,
                    inputs_digest=commission_auth[3], consume_step=False)
                if TIERS.index(commission_spec.tier) > TIERS.index(effective):
                    effective = commission_spec.tier
            spec = self.check(name, effective)
            if spec.orchestrates:
                from .coordination import on_writer_thread
                if on_writer_thread():
                    raise Refusal("ORCHESTRATION_CONTEXT", "run this orchestrator outside a vault-writer operation")
            if spec.post_write:
                from .coordination import on_writer_thread
                if on_writer_thread():
                    raise Refusal("POST_WRITE_CONTEXT",
                                  "run this tool outside a vault-writer operation so its bounded continuation can release the writer")
            if effective != ctx.tier:
                adjusted.append(f"agent profile capped tier {ctx.tier} to {effective}")
            # A provider should only be able to invoke the small schema surface
            # it was sent for this turn.  Native tool-calling APIs normally
            # enforce that already, but this closes the gap for permissive
            # OpenAI-compatible servers and malformed/replayed responses.
            # Audited macros are the one deliberate expansion path: their
            # fixed, traced inner calls mark themselves below rather than
            # silently reopening the whole registry to the model. A durable
            # reference's re-read (result_handles.py) is the other: one named
            # read tool, with the recorded arguments, never the model's.
            broker_early = ctx.extras.get("broker")
            if broker_early is not None and getattr(broker_early, "mode", None) == "plan" and \
                    spec.effect != "read" and name not in getattr(broker_early, "harness", ()):
                # The flag is read the way coerce() will read it, so a model that sends "true"
                # gets the preview it asked for (R2-B4), and arguments that are not an object
                # fall through to coerce's own refusal rather than crashing here.
                raw_args = arguments if isinstance(arguments, dict) else {}
                try:
                    early_flag = coerce(spec, raw_args)[0].get("dry_run") if "dry_run" in raw_args else None
                except (TypeError, ValueError):
                    early_flag = raw_args.get("dry_run")
                dry_run_early = (early_flag is True and
                                 (spec.previews or spec.name == "staging_decide"))
                if not dry_run_early:
                    raise Refusal(
                        "PERMISSION_DENIED",
                        f"Plan mode is read-only: {name!r} writes to the library, so it was not "
                        "run. Propose the change in chat, or switch Modes to Ask or Auto.",
                        {"cause": "policy_denied", "actor": "mode:plan"},
                    )
            active_bundle = ctx.extras.get("active_bundle")
            if ctx.extras.get("enforce_active_bundle") and \
                    ctx.extras.get("caller_kind") != "person" and \
                    not ctx.extras.get("macro_expansion_depth") and \
                    ctx.extras.get("reference_rehydration") != name:
                allowed = set(active_bundle) if isinstance(active_bundle, (set, frozenset, list, tuple)) else set()
                packet_fetch = (ctx.extras.get('plan_packet_fetch') == name and spec.external
                    and spec.effect == 'read' and name.rsplit('__',1)[-1] in {'compile_task_packet','list_graphs','paper_get_section'})
                if name not in allowed and not packet_fetch:
                    offered = ", ".join(sorted(allowed)) or "no tools"
                    detail = _bundle_refusal_detail(name, offered, ctx)
                    raise Refusal("TOOL_BUNDLE_REFUSED", detail)
            if spec.needs_vault and ctx.vault is None:
                raise Refusal("VAULT_REQUIRED", f"{name!r} needs a vault")
            if spec.needs_projects:
                from .projects import allowed
                if not allowed(ctx.vault):
                    raise Refusal("PROJECT_ACCESS_OFF", f"{name}: project access is off for "
                                                        f"this library (Settings -> Projects)")
            kwargs, coerced = coerce(spec, arguments or {})
            adjusted += coerced
            if spec.validate is not None:
                # Argument rules a tool can check without touching anything run before any
                # permission question: a call that can never run is not worth asking about (R2-O1).
                spec.validate(kwargs)
            commission_consumes_step = False
            if commission_auth is not None:
                from .commissions import commission_step_required
                commission_store, decision, process_name, exact_inputs_digest = commission_auth
                if name == "staging_decide":
                    decision = {"approve": "approve_staged_sources", "accept": "accept_sources"}.get(
                        str(kwargs.get("decision") or ""), "")
                commission_consumes_step = commission_step_required(
                    name, dry_run=kwargs.get("dry_run") is True)
                commission = commission_store.authorize(
                    ctx, decision=decision, tool=name, process=process_name,
                    inputs_digest=exact_inputs_digest, consume_step=commission_consumes_step)
                if (name == "process_approved" or
                        (name == "staging_decide" and kwargs.get("decision") in {"approve", "accept"})):
                    if not _commission_allows_publication(commission, spec, kwargs, ctx):
                        raise Refusal("COMMISSION_SCOPE", "the source operation exceeds the pinned commission scope")
            adjusted += resolve_references(spec, kwargs, ctx)
            if hooks:
                hooks[0](name, spec.effect, ctx)
            # What the write touches and which revision it replaces, settled
            # before anyone is asked to approve it (CORE-05).
            intent = spec.intent(ctx, kwargs) if spec.intent is not None else None
            expected: dict[str, str] = {}
            if intent is not None:
                from . import revisions
                intent = revisions.canonical_intent(ctx.vault, intent)
                expected = revisions.preconditions(ctx, intent, str(kwargs.get("revision") or ""))
            if hooks and len(hooks) > 2:
                # HARNESS-05: an executing audited contract authorizes the call
                # on its resolved targets, before anyone is asked to approve it.
                authorization = hooks[2](name, spec, kwargs, intent, ctx,
                                         raw=arguments or {}, adjusted=adjusted)
            broker = ctx.extras.get("broker")
            from .access import publication_guard
            from .read_access import guard as read_guard
            commissioned_publication = _commission_allows_publication(commission, spec, kwargs, ctx)
            exact_offering_gate = False
            if broker is not None and spec.name == "promote_offering":
                from .verification_receipts import offering_uses_person_gate
                exact_offering_gate = offering_uses_person_gate(ctx, kwargs)
            read_guard(spec, kwargs, ctx)
            review_sources = publication_guard(spec, kwargs, ctx)
            if review_sources:
                ctx = replace(ctx, extras={**ctx.extras, '_publication_review': review_sources})
            if spec.effect != 'read' and ctx.vault is not None:
                from .folder_review import refuse_write
                targets = list(intent.targets) if intent is not None else _write_targets(name, kwargs, ctx)
                for target in targets:
                    if str(target).replace('\\','/').split('/',1)[0] not in {'.librarian','.evidence'}:
                        refuse_write(ctx.vault, ctx.vault.root / target)
            def invoke() -> Any:
                read_guard(spec, kwargs, ctx, consume=True)
                # Some tools intentionally block while waiting for a person
                # (`ask_user`) or orchestrate nested tool calls.  Holding an
                # index mutex around a whole tool would deadlock those paths.
                # SQLite-owning implementation code uses the Core's
                # IndexService explicitly for its short transaction instead.
                current_sources = publication_guard(spec, kwargs, ctx)
                if exact_offering_gate and not offering_uses_person_gate(ctx, kwargs):
                    raise Refusal("PERSON_CONFIRMS", "The staged offering or its promotion policy changed. Start its review again.")
                if current_sources and not ctx.extras.get('_publication_review_accepted') \
                        and not commissioned_publication and not exact_offering_gate:
                    raise Refusal('COMPOSITION_REFUSED', 'A fresh person review is required; use staging',
                                  {'taint_sources': current_sources})
                if current_sources and current_sources != review_sources:
                    raise Refusal('COMPOSITION_REFUSED', 'Sources changed while awaiting review; review again',
                                  {'taint_sources': current_sources})
                execution_ctx = ctx
                if intent is not None and intent.prepared is not None:
                    # No shared-context mutation: concurrent calls cannot swap
                    # prepared file contents while one waits for permission.
                    import copy
                    execution_ctx = replace(ctx, extras={**ctx.extras,
                        "_prepared_write": copy.deepcopy(intent.prepared)})
                out = spec.fn(execution_ctx, **kwargs)
                from .read_access import bound_raw_result
                if isinstance(out, dict):
                    out = bound_raw_result(spec, out, execution_ctx, kwargs)
                from .access import label_generated_write
                label_generated_write(spec, out, execution_ctx)
                if intent is not None and intent.note and isinstance(out, dict):
                    # Issued inside the operation, so it vouches for exactly
                    # what this call wrote and nothing written after it.
                    out = {**out, "revision": revisions.issue_current(ctx, intent.note)}
                return out

            if spec.name == "macro_run":
                # Refuse a macro that does not exist before anyone is asked to approve it:
                # a Lead asked to run "resume_session" as a macro, waited 600 s for an approval
                # and parked its thread, eight turns in a row (2026-11-20).
                from .agent_runtime import MACROS
                macro_name = str(kwargs.get("macro") or "").strip()
                if macro_name not in MACROS and macro_name.replace("-", "_") in MACROS:
                    macro_name = macro_name.replace("-", "_")
                    kwargs["macro"] = macro_name
                if macro_name not in MACROS:
                    raise TypeError(f"no macro {kwargs.get('macro')!r}; macro is one of {sorted(MACROS)}")
            if broker is not None:
                # The surface's permission mode, decided as the action runs;
                # after the phase gate, so nobody is asked about a refused write.
                if spec.previews and not kwargs.get("dry_run"):
                    preview_call = lambda: spec.fn(ctx, **{**kwargs, "dry_run": True})
                    preview = preview_call()
                else:
                    preview = None
                # Preserve the Broker adapter call contract for ordinary calls. Only
                # the new commissioned exception requires the additional keyword.
                broker_options = {"preview": preview}
                if commissioned_publication:
                    broker_options["commissioned_publication"] = True
                if exact_offering_gate:
                    broker_options["exact_offering_gate"] = True
                permission = broker.check(spec, kwargs, ctx, **broker_options) or "allowed"
                if preview is not None and permission.startswith("asked") and \
                        isinstance(preview, dict) and "diff" in preview:
                    # The person approved the diff they were shown. A wait can last minutes, so the
                    # call applies only if it would still make that very diff (a file edited
                    # meanwhile is not overwritten under an approval for different text).
                    fresh = spec.fn(ctx, **{**kwargs, "dry_run": True})
                    if not isinstance(fresh, dict) or fresh.get("diff") != preview.get("diff"):
                        raise TypeError("the target changed while this was waiting for approval, "
                                        "so the approved change was not applied: preview it again")
                if review_sources and not commissioned_publication and not exact_offering_gate:
                    if not permission.startswith('asked:'):
                        raise Refusal('COMPOSITION_REFUSED', 'Canonical publication requires an explicit person review')
                    ctx = replace(ctx, extras={**ctx.extras, '_publication_review_accepted': True})
            if commission is not None and commission_consumes_step:
                # Reserve the step before execution; an interrupted write is
                # charged too, so retries cannot exceed the granted bound.
                from .commissions import CommissionStore
                CommissionStore(ctx.vault).consume(commission_id)
            # A local app can provide one VaultWriter for all Librarian-originated
            # mutations.  CLI/tests without one retain the direct, backwards
            # compatible path.  The registry remains the enforcement boundary;
            # the writer only serialises the already-authorised function call.
            writer = ctx.extras.get("vault_writer") if spec.effect != "read" else None
            if writer is not None and spec.orchestrates:
                # Admission is still explicit. The orchestrator itself may
                # wait, but each contained mutation is its own checked write.
                # Cancellation only sets the running batch's in-memory event.
                # Its admission must not queue behind the work it cancels.
                if name != "batch_cancel":
                    writer.submit(lambda: None, caller=f"orchestrator:{name}:admit")
                result = invoke()
            elif writer is not None:
                targets = list(intent.targets) if intent is not None else \
                    _write_targets(name, kwargs, ctx)
                result = writer.submit(invoke,
                                       caller=str(ctx.extras.get("caller") or "registry"),
                                       targets=targets, preconditions=expected)
            else:
                if expected:
                    revisions.check_now(ctx, expected)
                result = invoke()
            post_write = result.pop(POST_WRITE, None) if isinstance(result, dict) else None
            if post_write is not None:
                # The tool declaration and the pre-mutation context check above
                # make this an explicit first-party boundary, not a generic way
                # for arbitrary result objects to execute code.
                if writer is None:
                    raise RuntimeError("post-write continuation requires a vault writer")
                try:
                    result = post_write.finish(result)
                except Exception as exc:  # durable publication must remain visible
                    result = {**result, "post_write_warning": {
                        "status": "not_completed", "error": type(exc).__name__,
                        "next": "Inspect the accepted source and retry its derived embedding explicitly."}}
            wait = result.pop(PERSON_WAIT, None) if isinstance(result, dict) else None
            if wait is not None:
                from .coordination import on_writer_thread
                if on_writer_thread():
                    # Nested in an operation (an audited macro): the writer
                    # is still held, so the question stays open for the
                    # person to answer and the caller to come back to.
                    wait.abandon()
                else:
                    began = time.monotonic()
                    result = wait.finish(result)
                    note_person_wait(ctx, time.monotonic() - began)
        except Refusal as refusal:
            if refusal.code.startswith("PERMISSION_"):
                permission = refusal.code.lower()
            result = {"error": "refused", **refusal.to_dict()}
            if refusal.code == "DOCUMENT_ACTIVE":
                checkpoints = ctx.extras.get("checkpoints")
                if checkpoints is not None:
                    try:
                        evidence = {"tool": name, "arguments": arguments or {}}
                        completed = refusal.extra.get("completed_paths")
                        if intent is not None and isinstance(completed, list):
                            # Only already-declared targets, never arbitrary
                            # provider/error payloads. Keep these separate from
                            # the short checkpoint title so partial work is visible.
                            evidence["completed_paths"] = [path for path in intent.targets if path in completed]
                        create = lambda: checkpoints.create(
                            "write_conflict", str(refusal.detail),
                            evidence=evidence,
                            choices=["wait", "retry_after_review", "cancel"],
                            requester=str(ctx.extras.get("caller") or "agent"))
                        writer = ctx.extras.get("vault_writer")
                        result["checkpoint"] = writer.submit(
                            create, caller="document-conflict-checkpoint") if writer is not None else create()
                    except Exception:                       # checkpoint logging must not hide refusal
                        pass
        except TypeError as exc:
            result = {"error": "invalid_arguments", "tool": name, "detail": clip(exc, 400)}
            if not _raised_on_purpose(exc):
                # Python's own TypeError (iterating None, a bad call) is a bug reported as an
                # argument error; read_project failed "'NoneType' object
                # is not iterable" and nothing said where, or with which arguments.
                _log_tool_failure(name, exc, ctx, arguments)
        except Exception as exc:                            # noqa: BLE001
            from .coordination import OperationCompletionUncertain
            from .commissions import CommissionSettlementUncertain
            from .embed import EmbeddingOutcomeUncertain
            from .usage_log import ReservationAlreadyExists, ReservationDurabilityUncertain, ReservationTransitionConflict
            from .work_ledger import WorkEffectUncertain

            if isinstance(exc, EmbeddingOutcomeUncertain):
                result = {"error": exc.code, "tool": name,
                          "reservation_id": exc.reservation_id,
                          "transition": exc.transition, "effect_uncertain": exc.effect_uncertain,
                          "retryable": exc.retryable,
                          "detail": "Reconcile the embedding reservation with its financial owner before retrying."}
            elif isinstance(exc, WorkEffectUncertain):
                result = {"error": exc.code, "effect_uncertain": True,
                          "reconciliation": dict(exc.effect_uncertainty),
                          "detail": "Resolve the named effect with its owner before retrying Work."}
            elif isinstance(exc, OperationCompletionUncertain):
                result = {"error": "operation_completion_uncertain", "tool": name,
                          "operation_id": exc.operation_id, "effect_uncertain": True,
                          "detail": "Consult operation recovery and verify the effect before retrying."}
            elif isinstance(exc, CommissionSettlementUncertain):
                result = {"error": exc.code, "tool": name, "request_id": exc.request_id,
                          "transition": exc.transition, "effect_uncertain": True,
                          "detail": "Reconcile the commission settlement with its owner before retrying."}
            elif isinstance(exc, (ReservationAlreadyExists, ReservationDurabilityUncertain,
                                  ReservationTransitionConflict)):
                result = {"error": exc.code, "tool": name, "reservation_id": exc.reservation_id,
                          "transition": exc.transition, "effect_uncertain": True,
                          "retryable": False,
                          "detail": "Reconcile the reservation with the accounting owner before retrying."}
            else:
                result = {"error": "failed", "tool": name,
                          "detail": f"{type(exc).__name__}: {clip(exc, 400)}"}
                _log_tool_failure(name, exc, ctx)
        if not isinstance(result, dict):
            result = {"result": result}
        if adjusted:
            result = {**result, "adjusted_arguments": adjusted}
        outcome = outcome_of(result)
        if outcome:              # its own key: a tool's `status` (e.g. "staged") stays its own
            result = {**result, "outcome": outcome}
        if name in self._tools:
            from .access import finalize_result
            active_spec = self._tools[name]
            result = finalize_result(active_spec, kwargs or arguments or {}, result, ctx)
            if active_spec.external and active_spec.effect == "read":
                from .graph_evidence import observe_code_sources
                observe_code_sources(ctx, name, result)
        if hooks and name in self._tools and ctx.session:
            try:
                result = hooks[1](name, arguments or {}, result, ctx, self._tools[name].effect,
                                  permission=permission, normalised=kwargs,
                                  authorization=authorization)
            except Refusal as refusal:
                result = {**result, "session_error": refusal.to_dict()}
        if name == "read_project":
            from .tools.sessions import DEFER_PROJECT_PAGE, record_project_page
            if not DEFER_PROJECT_PAGE.get():
                record_project_page(ctx, kwargs or arguments or {}, result)
        return result


def _write_targets(name: str, kwargs: dict[str, Any], ctx: Context) -> list[str]:
    """Best-effort document targets for the writer's human-edit guard.

    Tools that know their exact note path may supply ``write_targets`` in the
    context.  Generic registry calls also recognise explicit relative paths;
    ambiguous note titles are deliberately not guessed here.
    """
    explicit = ctx.extras.get("write_targets")
    candidates = list(explicit) if isinstance(explicit, (list, tuple)) else []
    for key in ("path", "note_path", "target_path"):
        value = kwargs.get(key)
        if isinstance(value, str) and ("/" in value or value.endswith(".md")):
            candidates.append(value)
    # Common Markdown writers use a note name rather than an explicit path.
    # Resolve only deterministic cases; an ambiguous name is left to the
    # tool's own validation instead of accidentally locking the wrong note.
    if name == "write_note" and isinstance(kwargs.get("folder"), str) and \
            isinstance(kwargs.get("name"), str):
        candidates.append(f"{kwargs['folder'].strip('/')}/{kwargs['name'].removesuffix('.md')}.md")
    elif name in {"create_project", "update_project"} and isinstance(kwargs.get("name"), str):
        candidates.append(f"Projects/{kwargs['name'].removesuffix('.md')}.md")
    elif isinstance(kwargs.get("note"), str) and ctx.vault is not None:
        try:
            from . import notes
            wanted = str(kwargs["note"]).replace("\\", "/").rsplit("/", 1)[-1].removesuffix(".md")
            matches = [path for path in notes.iter_paths(ctx.vault.root)
                       if path.stem.casefold() == wanted.casefold()]
            if len(matches) == 1:
                candidates.append(matches[0].relative_to(ctx.vault.root).as_posix())
        except Exception:  # only the exact resolved note is useful here
            pass
    vault = ctx.vault
    out: list[str] = []
    if vault is None:
        return out
    for value in candidates:
        if not isinstance(value, str):
            continue
        try:
            out.append(vault.safe_relative(value).relative_to(vault.root).as_posix())
        except Exception:  # an unknown argument must not turn into a guessed path
            continue
    return list(dict.fromkeys(out))


# Resolvers for `ToolSpec.resolve`, registered by the tools package (it knows
# the index and the session; this module must not import them). Each takes
# (ctx, value) and returns the exact reference, raising TypeError - with the
# candidates, never a guess - when the value names nothing or more than one.
RESOLVERS: dict[str, Callable[[Context, str], str]] = {}


def resolve_references(spec: ToolSpec, kwargs: dict[str, Any], ctx: Context) -> list[str]:
    """Turn what a model wrote (`[[Name]]`, `Sources/page/Name.md`, `b1`, `Synthesise`)
    into the exact name, brief ID or phase the tool expects, and say so."""
    notes: list[str] = []
    for arg, kind in spec.resolve.items():
        resolver = RESOLVERS.get(kind)
        value = kwargs.get(arg)
        if resolver is None or value in (None, "", []):
            continue
        items = value if isinstance(value, list) else [value]
        resolved = [resolver(ctx, str(item)) if isinstance(item, str) and item.strip() else item
                    for item in items]
        for before, after in zip(items, resolved):
            if after != before:
                notes.append(f"{arg} {clip(before, 60)!r} read as {clip(after, 60)!r}")
        kwargs[arg] = resolved if isinstance(value, list) else resolved[0]
    return notes


def outcome_of(result: dict[str, Any]) -> str:
    """ok / partial / refused for a multi-item result: a
    call that completed but refused some items must never read as a plain success."""
    if "error" in result:
        return ""
    items = result.get("results")
    if not isinstance(items, list) or not items or not all(isinstance(i, dict) for i in items):
        return ""
    failed = [i for i in items if "refused" in i or "error" in i]
    if not failed:
        return "ok"
    return "refused" if len(failed) == len(items) else "partial"


def coerce(spec: ToolSpec, arguments: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Bring arguments to their declared types and inside the declared bounds.

    Unknown argument names are refused rather than dropped: a caller that
    misspells a constraint should hear about it, not get an unconstrained
    answer that looks constrained. Reads `spec.json_schema()` throughout, so
    an external tool (whose schema comes from the server, not from `fn`'s own
    type hints) is coerced exactly the same way a vault tool is.
    """
    schema_obj = spec.json_schema()
    properties = schema_obj.get("properties", {})
    unknown = sorted(set(arguments) - set(properties))
    if unknown:
        raise TypeError(f"unknown argument(s) {unknown}; accepted: {sorted(properties)}")
    # A normal tool's own function raises on a missing required argument, so
    # this was previously enforced only by accident; an external tool's `fn`
    # is a generic `**kwargs` bridge that would accept anything silently.
    missing = sorted(k for k in schema_obj.get("required", []) if k not in arguments)
    if missing:
        raise TypeError(f"missing required argument(s) {missing}")
    out: dict[str, Any] = {}
    changed: list[str] = []
    for key, value in arguments.items():
        schema = _argument_schema(properties[key], schema_obj)
        if isinstance(schema.get("anyOf"), list):
            choices = schema["anyOf"]
            actual = ("null" if value is None else "object" if isinstance(value, dict) else
                      "array" if isinstance(value, (list, tuple)) else
                      "boolean" if isinstance(value, bool) else
                      "integer" if isinstance(value, int) else
                      "number" if isinstance(value, float) else "string")
            schema = next((choice for choice in choices if choice.get("type") == actual), choices[0])
        kind = schema.get("type")
        if kind == "null":
            out[key] = None
        elif kind == "boolean":
            if isinstance(value, str):
                out[key] = value.strip().lower() in ("true", "yes", "1", "on")
                changed.append(f"{key} was text, read as a flag")
            else:
                out[key] = bool(value)
        elif kind == "integer":
            try:
                number = int(value)
            except (TypeError, ValueError):
                number = MAX_LIMIT if key == "limit" else 0
                changed.append(f"{key} was not a number")
            if key == "limit" or key.endswith("_limit"):
                bounded = max(1, min(MAX_LIMIT, number))
                if bounded != number:
                    changed.append(f"{key} {number} clamped to {bounded}")
                number = bounded
            out[key] = number
        elif kind == "number":
            try:
                out[key] = float(value)
            except (TypeError, ValueError):
                out[key] = 0.0
                changed.append(f"{key} was not a number")
        elif kind == "array":
            parsed = _literal(value, list)
            if isinstance(value, list):
                items = value
            elif value is None:
                items = []
            elif parsed is not None:
                items = parsed
                changed.append(f"{key} was a list written as text, read as the list")
            elif isinstance(value, str):
                items = [value]
                changed.append(f"{key} was text, read as a one-item list")
            else:
                items = []
                changed.append(f"{key} was not a list")
            if len(items) > MAX_ITEMS:
                changed.append(f"{key} truncated from {len(items)} items")
                items = items[:MAX_ITEMS]
            out[key] = [m[:MAX_ITEM_TEXT] if isinstance(m, str) else m for m in items]
        elif kind == "object":
            parsed = _literal(value, dict)
            if parsed is not None:
                out[key] = parsed
                changed.append(f"{key} was an object written as text, read as the object")
            else:
                out[key] = value if isinstance(value, dict) else {}
                if value is not None and not isinstance(value, dict):
                    changed.append(f"{key} was not an object")
        else:
            text = "" if value is None else str(value)
            if not isinstance(value, str) and value is not None:
                changed.append(f"{key} was {type(value).__name__}, read as text")
            if len(text) > MAX_TEXT:
                changed.append(f"{key} truncated from {len(text)} characters")
                text = text[:MAX_TEXT]
            text = "".join(c for c in text if c >= " " or c in "\n\t")
            if "enum" in schema and text not in schema["enum"]:
                # Case and spacing are not a choice: `Synthesise`, `branch-offering`.
                wanted = _enum_key(text)
                matches = [v for v in schema["enum"] if _enum_key(str(v)) == wanted]
                if len(matches) != 1:
                    raise TypeError(f"{key}={clip(text, 60)!r} is not one of {schema['enum']}")
                changed.append(f"{key} {clip(text, 40)!r} read as {matches[0]!r}")
                text = matches[0]
            out[key] = text
    return out, changed


def _argument_schema(schema: dict, root: dict) -> dict:
    """Resolve local JSON pointers before coercion; never fetch external schemas."""
    seen = set()
    while '$ref' in schema:
        ref = schema['$ref']
        if not isinstance(ref, str) or not ref.startswith('#/') or ref in seen:
            raise TypeError('SCHEMA_REF_INVALID: only acyclic local references are supported')
        seen.add(ref); target = root
        try:
            for part in ref[2:].split('/'):
                target = target[part.replace('~1','/').replace('~0','~')]
        except (KeyError, TypeError):
            raise TypeError('SCHEMA_REF_INVALID: unresolved local reference') from None
        if not isinstance(target, dict):
            raise TypeError('SCHEMA_REF_INVALID: reference must name a schema object')
        schema = {**target, **{k:v for k,v in schema.items() if k != '$ref'}}
    return schema


def _literal(value: Any, kind: type) -> Any:
    """A list or object a model wrote as text - JSON, or a Python literal with single
    quotes (seen 2026-10-02: `"['a', 'b']"`) - read back as itself; else None."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or text[0] != ("[" if kind is list else "{"):
        return None
    import ast
    import json
    for read in (json.loads, ast.literal_eval):
        try:
            found = read(text)
        except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
            continue
        if isinstance(found, kind):
            return found
    return None


def _enum_key(text: str) -> str:
    return "".join(c for c in text.casefold() if c.isalnum())


REGISTRY = Registry()
tool = REGISTRY.tool
