"""The permission broker: the Modes menu, enforced where every action runs.

The broker holds the current permission mode and each tool's setting, and
decides every gated action at the moment it runs (never once per reply):

| Mode | Reads | Writes | Open-web reads |
| --- | --- | --- | --- |
| plan | allowed | denied: propose, don't write | allowed |
| ask  | allowed | each one waits for a person | allowed unless the tool is set to Ask |
| auto | allowed | allowed (within tier, phase and vault settings) | allowed |

A tool setting (`allow`, `ask`, `deny`) sits on top; the strictest answer
wins, and neither can loosen anything the registry, the session or the vault
already refuses. The session harness's own tools (status, plan, questions)
are never gated, so a model in Plan mode can still plan.

**Ask** creates a pending request and the action waits on it. The surface
shows it (a `permission_request` event to every listener) and submits the
person's answer: allow once, allow for this session, or deny. **Switching mode
is an event too**: every waiting request is re-decided under the new mode, so
Auto releases what Auto permits and Plan denies waiting writes, with nothing
resubmitted. A request nobody answers expires, parks the session, and is never
approved by default.
"""
from __future__ import annotations

import json
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .registry import ToolSpec, clip
from .rules import Refusal

MODES = ("plan", "ask", "auto")
SETTINGS = ("allow", "ask", "deny")
ANSWERS = ("allow_once", "allow_session", "deny")


# Human-readable action labels for tools whose broker `effect` is "write" (because they mutate
# library metadata or call a bounded model) rather than writing vault prose or editing user files.
ACTION_LABELS: dict[str, str] = {
    "folder_survey": "survey folder metadata into the library's folder inventory (read-only on your folder)",
    "folder_draft": "draft a folder card description with the Clerk model",
    "folder_draft_pending": "draft waiting folder card descriptions with the Clerk model",
    "folder_queue_sources": "queue documents from this accepted folder as Sources",
    "folder_queue_accepted": "queue documents from accepted folders as Sources",
}


@dataclass
class Request:
    id: str
    tool: str
    effect: str
    summary: dict[str, str]
    session: str
    created: float
    open_world: bool = False
    preview: dict[str, Any] | None = None
    event: threading.Event = field(default_factory=threading.Event)
    outcome: str = ""               # allowed | denied | expired
    reason: str = ""
    # Why and by whom, typed: nothing downstream reads the `reason` sentence.
    cause: str = ""                 # person_allowed | person_denied | mode_released | mode_denied | unanswered | core_stopped | session_stopped
    actor: str = ""                 # person | mode:<name> | session | core | none
    publication_sources: tuple[str, ...] = ()
    # A permission envelope (M2): the tools this one answer grants for the session.
    grants: tuple[str, ...] = ()

    def public(self) -> dict[str, Any]:
        label = ACTION_LABELS.get(self.tool)
        return {"id": self.id, "tool": self.tool, "effect": self.effect,
                "arguments": self.summary, "session": self.session,
                "waiting_seconds": round(time.monotonic() - self.created, 1),
                **({"action_label": label} if label else {}),
                **({"preview": self.preview} if self.preview else {}),
                **({"grants": list(self.grants)} if self.grants else {}),
                **({"always_ask": True} if self.tool in ALWAYS_ASK or self.publication_sources else {})}


# Tools a person is asked about before every applied call, in any mode and whatever was
# granted for the session, unless that tool itself is set to Allow
# (project writes pass the broker: Ask, Allow or Deny). Their request carries the arguments in
# full (to ASK_SHOWN characters each), so the person sees the change they are approving.
# `sandbox_output` (MF-015): letting a container run write files with
# no disk cap while it runs. A write of its own, never implied by allowing the run.
ALWAYS_ASK = frozenset({"project_edit", "project_restore", "sandbox_output"})
ASK_SHOWN = 4000


def _shown(value: Any, limit: int) -> str:
    """An argument as the permission card shows it: text as it is, a list or object as JSON."""
    if isinstance(value, (list, tuple, dict)):
        try:
            return clip(json.dumps(value, ensure_ascii=False, default=str), limit)
        except (TypeError, ValueError):
            pass
    return clip(value, limit)


class Broker:
    def __init__(self, mode: str = "ask", tool_settings: dict[str, str] | None = None,
                 timeout: float = 600.0, harness: frozenset[str] | None = None):
        if mode not in MODES:
            raise ValueError(f"mode is one of {MODES}")
        self._mode = mode
        self.settings: dict[str, str] = {}
        for tool, setting in (tool_settings or {}).items():
            self.set_tool(tool, setting)
        self.timeout = timeout
        self._lock = threading.RLock()
        self._pending: dict[str, Request] = {}
        self._closed: str | None = None     # why every request is refused (close)
        self._session_grants: set[tuple[str, str]] = set()
        self._listeners: list[Callable[[dict[str, Any]], None]] = []
        if harness is None:
            from .session import HARNESS
            harness = HARNESS
        self.harness = harness

    # -- listening -------------------------------------------------------------
    def subscribe(self, listener: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
        with self._lock:
            self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    def _emit(self, event: dict[str, Any]) -> None:
        for listener in list(self._listeners):
            try:
                listener(event)
            except Exception:                               # noqa: BLE001
                pass                                        # a broken listener never blocks

    # -- settings ----------------------------------------------------------
    @property
    def mode(self) -> str:
        return self._mode

    def set_tool(self, tool: str, setting: str) -> None:
        if setting not in SETTINGS:
            raise ValueError(f"a tool setting is one of {SETTINGS}")
        self.settings[tool] = setting

    def set_mode(self, mode: str) -> dict[str, Any]:
        """Change mode and re-decide every waiting request under it."""
        if mode not in MODES:
            raise ValueError(f"mode is one of {MODES}")
        with self._lock:
            old, self._mode = self._mode, mode
            released, denied = [], []
            for request in list(self._pending.values()):
                verdict = self._policy(request.tool, request.effect, request.open_world,
                                       request.session)
                if verdict == "allow" and not request.publication_sources:
                    self._finish(request, "allowed", f"released by the switch to {mode}",
                                 "mode_released", f"mode:{mode}")
                    released.append(request.id)
                elif verdict == "deny":
                    self._finish(request, "denied", f"denied by the switch to {mode}",
                                 "mode_denied", f"mode:{mode}")
                    denied.append(request.id)
        self._emit({"type": "mode_changed", "from": old, "to": mode,
                    "released": released, "denied": denied})
        return {"mode": mode, "released": released, "denied": denied}

    # -- deciding ------------------------------------------------------------
    def _policy(self, tool: str, effect: str, open_world: bool, session: str,
                granted: bool = False, commissioned: bool = False,
                dry_run: bool = False) -> str:
        """`granted`: the call is a step of a workflow a person approved or started (see
        `check`). `commissioned` is a Core-verified bounded authority record. A commission may
        satisfy an explicit per-tool Ask for its exact registered action; ordinary workflow
        grants may not. Deny, Plan mode and always-ask tools still apply to both."""
        if tool in self.harness:
            return "allow"
        setting = self.settings.get(tool, "")
        if setting == "deny":
            return "deny"
        writes = effect != "read"
        if self._mode == "plan" and writes:
            return "deny"
        # A preview runs nothing, so an explicit Ask on the tool is about its applied call: asking
        # for a dry run would park the session on a question nobody can usefully answer (F-05).
        if setting == "ask" and not commissioned and not dry_run:
            # A person's "Allow for this session" on this tool's own card is the later and more specific
            # answer. Outside MCP tools are registered as Ask, so without this the button never held
            # for them (2026-12-03); an envelope never grants an Ask tool, so only a card reaches here.
            if (session, tool) in self._session_grants and tool not in ALWAYS_ASK:
                return "allow"
            return "ask"
        if not writes:
            return "allow"
        if tool in ALWAYS_ASK and setting != "allow":
            return "ask"
        if granted:
            return "allow"
        if (session, tool) in self._session_grants:
            return "allow"
        if self._mode == "auto" or setting == "allow":
            return "allow"
        return "ask"

    def check(self, spec: ToolSpec, arguments: dict[str, Any], ctx: Any,
              preview: dict[str, Any] | None = None, *,
              commissioned_publication: bool = False, exact_offering_gate: bool = False) -> str:
        """Allow, refuse, or wait for a person. Called by `Registry.call`; returns how it
        was allowed (the trace records it, R3)."""
        session = str(getattr(ctx, "session", "") or "")
        # Only declared previews and staging's explicit rehearsal are non-writing dry runs.
        dry_run_read = ((arguments or {}).get("dry_run") is True and
                        (spec.previews or spec.name == "staging_decide"))
        effect = "read" if dry_run_read else spec.effect
        if effect != "read" and spec.name in RUN_TOOLS:
            effect = _run_effect(arguments, ctx, effect)
        # A workflow a person approved (the exact batch they approved for ingestion) or started
        # (a pipeline from the paperclip menu) is authorised as a whole, for the tools it
        # names, until it ends: asking again for each of its writes would be 98 questions for
        # one decision. Only the run's own ctx carries the grant; an agent's call never does.
        grant = ctx.extras.get("workflow_grant") or {}
        in_grant = spec.name in (grant.get("tools") or ())
        commission_id = str(ctx.extras.get("commission_id") or "")
        commissioned = False
        if commission_id:
            from .commissions import CommissionStore, commission_step_required
            decision = ""
            if spec.name == "process_approved":
                decision = "start_batch"
            elif spec.name == "staging_decide":
                decision = {"approve": "approve_staged_sources",
                            "accept": "accept_sources"}.get(
                                str((arguments or {}).get("decision") or ""), "")
            elif spec.name == "repair_ticket":
                decision = "repair_ticket"
            elif spec.name == "commission_answer":
                decision = "accept_sources"
            record = CommissionStore(ctx.vault).authorize(
                ctx, decision=decision, tool=spec.name,
                consume_step=commission_step_required(
                    spec.name, dry_run=(arguments or {}).get("dry_run") is True))
            in_grant = True
            commissioned = True
            grant = {"label": f"commission {record['commission_ref']}"}
        verdict = self._policy(spec.name, effect, spec.open_world, session, granted=in_grant,
                               commissioned=commissioned, dry_run=bool(dry_run_read))
        if verdict != "deny" and exact_offering_gate and spec.name == "promote_offering":
            # Core owns this confirmation and the exact-draft check within the offering action.
            return "allowed (exact offering confirmation required)"
        review_sources = tuple(ctx.extras.get('_publication_review', []))
        if review_sources and verdict != 'deny' and not commissioned_publication:
            verdict = 'ask'
        if verdict == "allow":
            if effect != "read" and in_grant and self.settings.get(spec.name) != "allow" and                     self._mode != "auto":
                return f"allowed ({grant.get('label') or 'approved workflow'})"
            return f"allowed ({self._mode} mode)" if effect != "read" else "allowed (read)"
        if verdict == "deny":
            why = ("the tool is set to Deny" if self.settings.get(spec.name) == "deny" else
                   "Plan mode proposes and does not write; switch to Ask or Auto")
            policy_denied = self.settings.get(spec.name) == "deny"
            raise Refusal("PERMISSION_DENIED", f"{spec.name}: {why}",
                          {"cause": "policy_denied",
                           "actor": "setting:deny" if policy_denied else f"mode:{self._mode}"})
        # An outside tool's arguments are the whole of what a person is approving (a `rows` list of a
        # table draft, a USD ceiling), so they are shown as fully as the always-ask writes are, as JSON
        # when they are lists or objects (2026-12-03: `rows` arrived clipped to 120 characters).
        # The Lead's own tools show a list or object in full too (2026-12-03: a `research_round`'s
        # `queries` arrived as "[263 chars]"); only plain text stays short for them.
        shown = ASK_SHOWN if spec.name in ALWAYS_ASK or spec.external else 120
        request = Request(secrets.token_hex(4), spec.name, spec.effect,
                          {k: _shown(v, ASK_SHOWN if isinstance(v, (list, tuple, dict)) else shown)
                           for k, v in (arguments or {}).items()},
                          session, time.monotonic(), spec.open_world,
                          {k: clip(v, 20_000) for k, v in preview.items()} if preview else None)
        if review_sources:
            request.publication_sources = review_sources
            request.preview = {**(request.preview or {}), 'taint_sources': list(review_sources),
                'publication_review': 'Review derived content before canonical publication; staging is available.'}
            if spec.name == 'project_edit':
                request.preview['licence_warning'] = ('derived from third-party (unlicensed) material: '
                    'do not copy it into this repository')
        return self._wait(request, spec.name, ctx)

    def _wait(self, request: Request, tool: str, ctx: Any) -> str:
        """Show a request and wait for the person's answer: `asked: ...`, or a refusal."""
        session = request.session
        # An MCP client gives up at about 180 s; waiting longer leaves it hanging and the
        # request open after nobody can use its answer (2026-11-19 workflow review).
        wait = min(self.timeout, float(ctx.extras.get("permission_wait") or self.timeout))
        with self._lock:
            closed = self._closed
            if closed is None:
                self._pending[request.id] = request
        if closed is not None:
            # The Core is stopping: nobody is left to approve it.
            request.outcome, request.reason = "expired", closed
            wait = 0.0
        else:
            self._emit({"type": "permission_request", **request.public()})
            began = time.monotonic()
            answered = request.event.wait(wait)
            from .registry import note_person_wait
            note_person_wait(ctx, time.monotonic() - began)     # not the reply's time to spend
            if not answered:
                with self._lock:
                    if not request.event.is_set():
                        self._finish(request, "expired", "nobody answered", "unanswered", "none")
        if request.outcome == "allowed":
            return f"asked: {request.reason}"
        if request.outcome == "expired":
            if ctx.extras.get("caller_kind") == "mcp":
                # The client asks again once the person has answered; the thread is not parked.
                raise Refusal("PERMISSION_UNANSWERED", f"{tool} waited {wait:.0f}s for a "
                              f"person to answer in Librarian; ask again once they have, or "
                              f"ask them to allow {tool} for this session",
                              {"cause": request.cause or "unanswered", "actor": request.actor or "none"})
            if session and getattr(ctx, "vault", None) is not None:
                from .session import SessionStore
                SessionStore(ctx.vault).append(session, {
                    "type": "status", "status": "parked",
                    "note": f"a permission request for {tool} went unanswered"})
            raise Refusal("PERMISSION_UNANSWERED", f"{tool} waited "
                                                   f"{wait:.0f}s for a person; "
                                                   f"the session is parked",
                          {"cause": request.cause or "unanswered", "actor": request.actor or "none"})
        raise Refusal("PERMISSION_DENIED", f"{tool}: {request.reason}",
                      {"cause": request.cause or "denied", "actor": request.actor or "unknown"})

    # -- the permission envelope (M2) -------------------------------------------
    def envelope(self, session: str, tools: dict[str, str], label: str, ctx: Any,
                 preview: dict[str, Any] | None = None) -> dict[str, Any]:
        """Ask once for a run's writes. `tools` maps each write tool to
        its effect. One answer grants them all for the session, exactly as `allow_session` grants
        one: a tool set to Deny or Ask, Plan mode and the always-ask tools still apply, because
        the grant is checked in `_policy` after them. In Auto mode nothing is asked or granted."""
        if not session:
            raise TypeError("an envelope is for a session: open_session first")
        excluded = {t: "asked before every call (always-ask)" for t in tools if t in ALWAYS_ASK}
        excluded.update({t: f"set to {self.settings[t]}" for t in tools
                         if self.settings.get(t) in ("deny", "ask") and t not in excluded})
        wanted = tuple(sorted(t for t in tools if t not in excluded and t not in self.harness))
        held = sorted(t for t in wanted if (session, t) in self._session_grants)
        out: dict[str, Any] = {"label": label, "tools": list(wanted), "excluded": excluded}
        if self._mode == "plan":
            raise Refusal("PERMISSION_DENIED", "Plan mode proposes and does not write; an envelope "
                                               "grants writes, so switch to Ask or Auto")
        if self._mode == "auto":
            return {**out, "outcome": "not needed", "reason": "Auto mode allows these writes"}
        missing = tuple(t for t in wanted if t not in held)
        if not missing:
            return {**out, "outcome": "granted", "reason": "already granted for this session"}
        request = Request(secrets.token_hex(4), "permission_envelope", "write",
                          {"label": clip(label, 200), "tools": clip(", ".join(missing), 2000)},
                          session, time.monotonic(), False,
                          {k: clip(v, 20_000) for k, v in (preview or {}).items()} or None,
                          grants=missing)
        outcome = self._wait(request, "permission_envelope", ctx)
        if "released by the switch" in outcome:
            # A switch to Auto released it: no person approved it, so nothing was granted.
            return {**out, "outcome": "not needed", "reason": outcome}
        return {**out, "outcome": "granted", "reason": outcome}

    def answer(self, request_id: str, answer: str) -> dict[str, Any]:
        if answer not in ANSWERS:
            raise ValueError(f"an answer is one of {ANSWERS}")
        with self._lock:
            request = self._pending.get(request_id)
            if request is None:
                raise LookupError(f"no pending request {request_id!r}")
            # With no session open (an MCP client calling directly) the session is "", and `_policy` looks
            # the grant up under that same key: it holds until this Core stops. Before, the answer was
            # accepted and then forgotten, so every call asked again (2026-12-03).
            if answer == "allow_session":
                if request.publication_sources or request.tool in ALWAYS_ASK:
                    answer = "allow_once"
                else:
                    self._session_grants.add((request.session, request.tool))
            if answer != "deny" and request.grants and request.session:
                # An envelope's one answer grants each of its tools for the session (M2).
                self._session_grants.update((request.session, t) for t in request.grants
                                            if t not in ALWAYS_ASK)
            self._finish(request, "denied" if answer == "deny" else "allowed",
                         "denied by a person" if answer == "deny" else
                         f"allowed by a person ({answer})",
                         "person_denied" if answer == "deny" else "person_allowed", "person")
        return {"id": request_id, "outcome": request.outcome}

    def _finish(self, request: Request, outcome: str, reason: str,
                cause: str = "", actor: str = "") -> None:
        request.outcome, request.reason = outcome, reason
        request.cause, request.actor = cause, actor
        self._pending.pop(request.id, None)
        request.event.set()
        self._emit({"type": "permission_decided", "id": request.id, "tool": request.tool,
                    "outcome": outcome, "reason": reason, "cause": cause, "actor": actor})

    def pending(self) -> list[dict[str, Any]]:
        with self._lock:
            return [r.public() for r in self._pending.values()]

    def expire_pending(self, reason: str) -> int:
        """Answer every waiting request as expired (a Core stop): nobody is
        left to approve it, so the waiting call is refused, never allowed."""
        with self._lock:
            waiting = list(self._pending.values())
            for request in waiting:
                self._finish(request, "expired", reason, "core_stopped", "core")
        return len(waiting)

    def deny_session(self, session: Any, reason: str) -> int:
        """A person pressed Stop: refuse this session's waiting requests now, so the turn that
        was waiting on them is freed instead of holding on for the full timeout."""
        session = str(session or "")
        with self._lock:
            waiting = [r for r in self._pending.values() if r.session == session]
            for request in waiting:
                self._finish(request, "denied", reason, "session_stopped", "session")
        return len(waiting)

    def close(self, reason: str) -> int:
        """Expire every waiting request and refuse every later one the same
        way (terminal, for a Core stop); returns how many were waiting."""
        with self._lock:
            self._closed = reason
        return self.expire_pending(reason)

    def state(self) -> dict[str, Any]:
        return {"mode": self._mode, "tool_settings": dict(self.settings),
                "pending": self.pending()}


RUN_TOOLS = frozenset({"run_workflow", "run_pipeline", "run_sprint"})


def _run_effect(arguments: dict[str, Any] | None, ctx: Any, effect: str) -> str:
    """`run_workflow` is a write only when the run can write: a workflow whose every step,
    through every workflow it reaches, is a read (gather-agenda) asks nothing in Ask mode
    (2026-11-19: a read-only run asked, and the MCP client timed out waiting)."""
    name = str((arguments or {}).get("name") or "")
    vault = getattr(ctx, "vault", None)
    if not name or vault is None:
        return effect
    try:
        from . import workflows
        from .registry import REGISTRY
        library = workflows.Library(vault)
        actions = {str(step["action"]) for node in workflows.closure(library.get(name), library).values()
                   for step in node.data.get("steps") or []
                   if isinstance(step, dict) and "action" in step}
        if any("route" in step for node in workflows.closure(library.get(name), library).values()
               for step in node.data.get("steps") or [] if isinstance(step, dict)):
            return effect                      # a routing step may call a model: not a plain read
        if actions and all(a in REGISTRY and REGISTRY.get(a).effect == "read" for a in actions):
            return "read"
    except Exception:                          # noqa: BLE001 - unknown or invalid: keep it a write
        return effect
    return effect
