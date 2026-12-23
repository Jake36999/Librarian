"""Actions, workflows, pipelines and sprints: automated work declared in YAML.

- An **action** is a registered tool, and the only thing that does anything.
- A **workflow** is a named, composite, standard set of actions: steps in
  order, one step's output bound into a later step's arguments. No model.
- A **pipeline** chains workflows, with **routing** between them: settled by a
  declared condition, or handed to a model as a closed choice.
- Composition: a process is built from
  earlier kinds, or its own kind without a cycle, and may use any earlier kind
  directly. So a pipeline may hold actions and pipelines, a workflow workflows.

There is no code between steps. A value in `args` is a literal or a reference
(`{from: "inputs.x"}`, `{from: "steps.<id>.<field>"}`, `{from: "item.<field>"}`),
and a condition compares a referenced value (`is`, `in`, `empty`). So a shared,
synced or agent-written definition can only call what the registry already
offers (`CLOSED_ACTION_REGISTRY`, `NO_ARBITRARY_SHELL`).

Every definition is validated when it is saved (`validate`): actions exist,
arguments are the action's own, required arguments are given, references
name declared inputs, earlier steps and (where the action declares what it
returns) real fields, routes name real workflows. An invalid definition is not
saved. Every step then runs through `Registry.call`, so tiers, bounds,
refusals, the session's phase gate and budget, and the permission broker
apply exactly as if a model had called it.

A run is an append-only log (`.librarian/runs/<id>.jsonl`). A routing step
whose model is unavailable pauses the run; `resume` continues it later, and a
person may choose the route by hand instead.

A run is pinned to its definitions (MF-017). At start it records the exact
text of every definition it can reach (its own, each workflow step and each
route target, recursively, `closure`), each of which must be accepted. It then
runs only those texts, never whatever a name means now. A resume runs the
same pinned texts, and refuses if any of them has since changed or gone.

Each action step logs `dispatch` before it runs and `done` after (MF-018).
A resume reuses a done step's result. A step dispatched with no recorded
result (the app stopped part way) is run again only if it is a read or
declared idempotent. A step that changes something is never repeated
blindly: the run pauses as `outcome_unknown`, and a person checks and
chooses `retry` or `applied`.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import secrets
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from importlib import resources
from pathlib import Path
from typing import Any, Callable

import yaml

from . import process_identity
from .coordination import atomic_write_text, exclusive_file_lock
from .evidence import FRAMING_KEYS
from .registry import REGISTRY, TIERS, Context, _json_type
from .rules import Refusal
from .vault import Vault, now_iso

REF = re.compile(r"^(inputs|steps|item)(\.[A-Za-z0-9_\-]+)*$")
CONDITIONS = ("is", "in", "empty")
# W1 part 3 (2026-11-20), after the dual-orchestrator step schema: what a step can touch, least
# to most. A step's own class is derived from its action; a declared one may not be lower.
# `external_*` means the action reaches beyond the vault (a model, the web, another service),
# so a deep read that writes a note and calls a Clerk is external_write: it overstates rather
# than understates, which is the side a label shown before approval must err on.
SIDE_EFFECTS = ("none", "local_read", "external_read", "local_write", "external_write")
# Tests an acceptance criterion may make on a step's own result.
ACCEPT_TESTS = ("is", "in", "empty", "at_least")


def side_effect_of(spec: Any) -> str:
    """An action's side-effect class, from its registry spec (never from a definition's say-so)."""
    if spec.effect == "read":
        return "external_read" if spec.open_world else "local_read"
    return "external_write" if spec.open_world else "local_write"


def unaccepted(criteria: list[dict[str, Any]] | None, result: Any) -> str:
    """Why a step's result fails its acceptance criteria, or "" when it meets them all."""
    scope = {"result": result}
    for c in criteria or []:
        if "at_least" in c:
            try:
                value = _lookup(str(c["from"]), scope)
            except KeyError:
                value = None
            if isinstance(value, bool) or not isinstance(value, (int, float)) or \
                    value < c["at_least"]:
                return f"{c['from']} is {value!r}, not at least {c['at_least']!r}"
        elif not holds(c, scope):
            test = next(t for t in ("is", "in", "empty") if t in c)
            try:
                value = _lookup(str(c["from"]), scope)
            except KeyError:
                value = None
            return f"{c['from']} is {value!r}; the step requires {test} {c[test]!r}"
    return ""


def dependency_met(result: Any) -> bool:
    """A dependency counts as met when it ran and did what it was asked: not skipped, no error,
    and, for an `each` step, no failed item."""
    if not isinstance(result, dict):
        return result is not None
    if result.get("skipped"):
        return False
    if "attempted" in result and "failed" in result:
        return not result["failed"]
    return succeeded(result)
MAX_EACH = 200
ITEM_CHARS = 3000
UNKNOWN_CHOICES = ("retry", "applied")      # MF-018: a person's call on an unrecorded step
INPUT_TYPES = {"string": str, "integer": int, "boolean": bool, "list": list, "object": dict,
               "number": (int, float)}


class DefinitionError(TypeError):
    """An invalid process definition. A `TypeError`, so the registry reports
    it as invalid arguments with every problem listed."""


# ------------------------------------------------------------------ loading

@dataclass
class Definition:
    kind: str                     # workflow | pipeline | sprint
    name: str
    data: dict[str, Any]
    origin: str                   # standard | vault
    text: str

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()[:16]


PROCESS_KINDS = ("workflow", "pipeline", "sprint")


def parse(text: str) -> Definition:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise DefinitionError(f"not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise DefinitionError("a definition is a mapping with workflow, pipeline or sprint")
    kinds = [k for k in PROCESS_KINDS if k in data]
    if len(kinds) != 1:
        raise DefinitionError("a definition names exactly one of workflow, pipeline or sprint")
    name = str(data[kinds[0]] or "")
    if not re.fullmatch(r"[a-z0-9][a-z0-9\-]{1,60}", name):
        raise DefinitionError(f"name {name!r}: lower-case letters, digits and hyphens")
    return Definition(kinds[0], name, data, "", text)


class Library:
    """The standard set shipped with the package, plus the vault's own."""

    def __init__(self, vault: Vault | None):
        self.vault = vault

    def _standard(self) -> list[Definition]:
        out = []
        root = resources.files("resource_librarian") / "standard"
        for kind in PROCESS_KINDS:
            node = root / f"{kind}s"
            if not node.is_dir():
                continue
            for child in sorted(node.iterdir(), key=lambda c: c.name):
                if child.name.endswith((".yaml", ".yml")):
                    d = parse(child.read_text(encoding="utf-8"))
                    d.origin = "standard"
                    out.append(d)
        return out

    def folder(self, kind: str) -> Path:
        assert self.vault is not None
        return self.vault.librarian / f"{kind}s"

    def _vault_defs(self) -> list[Definition]:
        if self.vault is None:
            return []
        out = []
        for kind in PROCESS_KINDS:
            folder = self.folder(kind)
            for path in sorted(folder.glob("*.y*ml")) if folder.is_dir() else []:
                try:
                    d = parse(path.read_text(encoding="utf-8"))
                except DefinitionError:
                    continue
                d.origin = "vault"
                out.append(d)
        return out

    def all(self) -> dict[str, Definition]:
        out: dict[str, Definition] = {}
        for d in self._standard() + self._vault_defs():
            out.setdefault(d.name, d)          # a vault can never shadow the standard set
        return out

    def get(self, name: str) -> Definition:
        found = self.all().get(name)
        if found is None:
            raise DefinitionError(f"no workflow or pipeline named {name!r} and no sprint with that name")
        return found

    # -- acceptance: a person's sign-off, tied to the exact text ---------------
    def _accepted_path(self) -> Path:
        assert self.vault is not None
        return self.vault.librarian / "workflows" / "accepted.json"

    def accepted(self) -> dict[str, str]:
        if self.vault is None or not self._accepted_path().exists():
            return {}
        return json.loads(self._accepted_path().read_text(encoding="utf-8"))

    def is_accepted(self, d: Definition) -> bool:
        return d.origin == "standard" or self.accepted().get(d.name) == d.digest

    def accept(self, name: str) -> dict[str, Any]:
        d = self.get(name)
        if d.origin == "standard":
            return {"name": name, "accepted": True, "note": "the standard set is accepted"}
        report = validate(d, self)
        if report["errors"]:
            raise DefinitionError("not accepted: " + "; ".join(report["errors"]))
        accepted = self.accepted()
        accepted[name] = d.digest
        path = self._accepted_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, json.dumps(accepted, indent=1))
        return {"name": name, "accepted": True, "digest": d.digest}

    def mounted_names(self, ctx: Context) -> set[str] | None:
        """Read an Owner-configured repertoire mount using Core-set caller context."""
        if self.vault is None or (ctx.extras.get("caller_kind") == "person" and not ctx.extras.get("actor")):
            return None
        mounts = self.vault.config().get("process_mounts")
        if mounts is None:
            return None                  # pre-mount libraries retain existing accepted workflows
        if ctx.extras.get("caller_kind") in {"mcp", "agent-api"} or ctx.extras.get("actor"):
            role = "tier0"
        else:
            role = f"tier{ctx.extras.get('agent_tier', 1)}"
        names = mounts.get(role, []) if isinstance(mounts, dict) else []
        return {name for name in names if isinstance(name, str)} if isinstance(names, list) else set()

    def check_mount(self, ctx: Context, definitions) -> None:
        mounted = self.mounted_names(ctx)
        if mounted is not None:
            missing = {d.name for d in definitions} - mounted
            if missing:
                raise Refusal("PERSON_CONFIRMS",
                              f"processes outside the caller's repertoire mount: {sorted(missing)}")

    def can_discover(self, ctx: Context, definition: Definition) -> bool:
        mounted = self.mounted_names(ctx)
        if mounted is None:
            return True
        if definition.name not in mounted or not self.is_accepted(definition):
            return False
        try:
            members = closure(definition, self).values()
        except DefinitionError:
            return False
        return all(member.name in mounted and self.is_accepted(member) for member in members)

    def save(self, text: str, accepted_by_person: bool, *, ctx: Context | None = None) -> dict[str, Any]:
        d = parse(text)
        existing = self.all().get(d.name)
        if existing is not None and existing.origin == "standard":
            raise DefinitionError(f"{d.name!r} is a standard {existing.kind}; choose another name")
        if existing is not None and existing.kind != d.kind:
            raise DefinitionError(f"{d.name!r} already names a {existing.kind}")
        if ctx is not None and self.mounted_names(ctx) is not None:
            for child in _children(d):
                if not self.can_discover(ctx, self.get(child)):
                    raise Refusal("PERSON_CONFIRMS", "a referenced component is outside the accepted repertoire mount")
        if self.vault is not None and self.vault.config().get("process_mounts") is not None:
            candidate = {key: value for key, value in d.data.items() if key != d.kind}
            for earlier in self.all().values():
                if (earlier.name != d.name and earlier.kind == d.kind and self.is_accepted(earlier)
                        and (ctx is None or self.can_discover(ctx, earlier))):
                    if candidate == {key: value for key, value in earlier.data.items() if key != earlier.kind}:
                        return {"reused": earlier.name, "kind": earlier.kind, "accepted": True}
        report = validate(d, self)
        if report["errors"]:
            raise DefinitionError("not saved: " + "; ".join(report["errors"]))
        path = self.folder(d.kind) / f"{d.name}.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, text)
        d.origin = "vault"
        if accepted_by_person:
            self.accept(d.name)
        return {"saved": path.relative_to(self.vault.root).as_posix(), "kind": d.kind,
                "accepted": accepted_by_person, "warnings": report["warnings"],
                "tier": report["tier"]}


def _children(d: Definition) -> list[str]:
    """The workflows a definition names: its workflow steps and route targets."""
    names: list[str] = []
    for step in d.data.get("steps") or []:
        if not isinstance(step, dict):
            continue
        if "workflow" in step:
            names.append(str(step["workflow"]))
        route = step.get("route")
        options = route.get("options") if isinstance(route, dict) else None
        for spec in (options or {}).values() if isinstance(options, dict) else []:
            if isinstance(spec, dict) and "workflow" in spec:
                names.append(str(spec["workflow"]))
    return list(dict.fromkeys(names))


def granted_actions(d: Definition, library: Library) -> frozenset[str]:
    """Every action a run of `d` can call through the shipped workflows it reaches: what a
    person authorises by starting it (see `Broker.check`).

    Only the standard set carries this. A definition a vault holds (written by a person, a
    sync or an agent, and accepted once as text) is not reviewed code: its writes still follow
    the library's permission mode, even when a standard pipeline routes to it. Stress F-03."""
    actions = frozenset(str(step["action"]) for node in closure(d, library).values()
                        if node.origin == "standard"
                        for step in node.data.get("steps") or []
                        if isinstance(step, dict) and "action" in step)
    policy = d.data.get("scope_adjudication")
    return actions & set(policy["predicted"]) if isinstance(policy, dict) else actions


def closure(d: Definition, library: Library) -> dict[str, Definition]:
    """Every definition a run of `d` can reach, by name, `d` included.

    An unknown name and a definition that reaches itself are refused, so a
    run never starts on a closure it could not finish.
    """
    found: dict[str, Definition] = {}

    def visit(node: Definition, chain: tuple[str, ...]) -> None:
        if node.name in chain:
            raise DefinitionError(" -> ".join(chain + (node.name,)) +
                                  ": a definition cannot reach itself")
        if node.name in found:
            return
        found[node.name] = node
        for name in _children(node):
            visit(library.get(name), chain + (node.name,))

    visit(d, ())
    return found


class Pinned(Library):
    """A run's own definitions: the exact texts it started with, and only those."""

    def __init__(self, vault: Vault | None, definitions: dict[str, Definition]):
        super().__init__(vault)
        self.definitions = dict(definitions)

    def all(self) -> dict[str, Definition]:
        return dict(self.definitions)

    def get(self, name: str) -> Definition:
        found = self.definitions.get(name)
        if found is None:
            raise DefinitionError(f"{name!r} is not one of this run's pinned definitions")
        return found

    def is_accepted(self, d: Definition) -> bool:
        return True                 # every pinned definition was accepted when the run started

    @staticmethod
    def record(definitions: dict[str, Definition]) -> dict[str, dict[str, str]]:
        return {name: {"kind": d.kind, "origin": d.origin, "digest": d.digest, "text": d.text}
                for name, d in definitions.items()}

    @classmethod
    def restore(cls, vault: Vault | None, pins: dict[str, Any]) -> "Pinned":
        definitions: dict[str, Definition] = {}
        for name, pin in pins.items():
            d = parse(str(pin.get("text") or ""))
            if d.name != name or d.digest != pin.get("digest"):
                raise DefinitionError(f"run log: the pinned text of {name!r} does not match "
                                      f"its digest")
            d.origin = str(pin.get("origin") or "")
            definitions[name] = d
        return cls(vault, definitions)


# --------------------------------------------------------------- validation

def _param_schema(tool: str) -> dict[str, dict[str, Any]]:
    spec = REGISTRY.get(tool)
    hints = spec.hints()
    return {p.name: {**_json_type(hints.get(p.name, str)),
                     "required": p.default is p.empty} for p in spec.parameters()}


def _macro_problems(d: Definition) -> list[str]:
    """A workflow that is also an agent macro (W1, 2026-11-20): one fixed sequence of actions the
    Lead may run in a session with `macro_run`, which asks a person first when it can write.

    `macro: {version, write_capable, preconditions, checkpoints}`. Its steps are plain actions
    whose arguments are literal strings or `{from: inputs.<name>}`: the macro engine expands
    exactly that, so nothing else may appear."""
    from .agent_runtime import PRECONDITIONS
    errors: list[str] = []
    spec = d.data.get("macro")
    if d.kind != "workflow":
        return ["`macro` belongs on a workflow, not a pipeline"]
    if not isinstance(spec, dict):
        return ["`macro` is {version, write_capable, preconditions, checkpoints}"]
    for key in set(spec) - {"version", "write_capable", "preconditions", "checkpoints"}:
        errors.append(f"macro: unknown key {key!r}")
    if not isinstance(spec.get("version"), int) or spec["version"] < 1:
        errors.append("macro.version is a whole number from 1")
    if not isinstance(spec.get("write_capable"), bool):
        errors.append("macro.write_capable is true or false")
    for key in ("preconditions", "checkpoints"):
        value = spec.get(key, [])
        if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
            errors.append(f"macro.{key} is a list of names")
    unknown = sorted(set(spec.get("preconditions") or []) - set(PRECONDITIONS))
    if unknown:
        errors.append(f"macro.preconditions: unknown {unknown} (known: {sorted(PRECONDITIONS)})")
    for i, step in enumerate(d.data.get("steps") or []):
        if not isinstance(step, dict):
            continue
        where = f"macro step {step.get('id') or i + 1}"
        if set(step) - {"id", "action", "args"}:
            errors.append(f"{where}: a macro step is {{id, action, args}} only")
        for name, value in (step.get("args") or {}).items():
            ok = isinstance(value, str) or (
                isinstance(value, dict) and set(value) == {"from"}
                and str(value["from"]).startswith("inputs.") and str(value["from"]).count(".") == 1)
            if not ok:
                errors.append(f"{where}: argument {name!r} is a literal string or "
                              f"{{from: inputs.<name>}}")
    return errors


def validate(d: Definition, library: Library, _seen: tuple[str, ...] = ()) -> dict[str, Any]:
    """Every problem at once, so a definition can be fixed in one pass."""
    errors: list[str] = []
    warnings: list[str] = []
    data = d.data
    allowed_top = {d.kind, "purpose", "inputs", "steps", "outputs", "tier", "macro", "mandate", "scope_adjudication", "handoff"}
    for key in set(data) - allowed_top:
        errors.append(f"unknown key {key!r} (allowed: {sorted(allowed_top)})")
    if "macro" in data:
        errors.extend(_macro_problems(d))
    if not str(data.get("purpose") or "").strip():
        errors.append("a definition states its `purpose`")
    inputs = data.get("inputs") or {}
    if not isinstance(inputs, dict):
        errors.append("`inputs` is a mapping of name to {type, default}")
        inputs = {}
    for name, spec in inputs.items():
        if not isinstance(spec, dict) or spec.get("type") not in INPUT_TYPES:
            errors.append(f"input {name!r} needs a type from {sorted(INPUT_TYPES)}")
    steps = data.get("steps")
    if not isinstance(steps, list) or not steps:
        errors.append("`steps` is a non-empty list")
        steps = []
    tiers: list[str] = []
    returns: dict[str, tuple[str, ...]] = {}
    effects: dict[str, str] = {}             # action step id -> its side-effect class
    ids: list[str] = []
    phases: set[str] | None = None
    from .session import WRITES

    def check_ref(value: Any, where: str, has_item: bool) -> None:
        if isinstance(value, dict) and set(value) == {"from"}:
            ref = str(value["from"])
            if not REF.match(ref):
                errors.append(f"{where}: reference {ref!r} is not inputs.<name>, "
                              f"steps.<id>.<field> or item.<field>")
                return
            parts = ref.split(".")
            if parts[0] == "inputs" and (len(parts) < 2 or parts[1] not in inputs):
                errors.append(f"{where}: no declared input {parts[1] if len(parts) > 1 else ''!r}")
            if parts[0] == "item" and not has_item:
                errors.append(f"{where}: `item` is only defined inside `each`")
            if parts[0] == "steps":
                if len(parts) < 2 or parts[1] not in ids:
                    errors.append(f"{where}: {ref!r} names no earlier step")
                elif len(parts) > 2 and returns.get(parts[1]) and parts[2] not in returns[parts[1]]:
                    errors.append(f"{where}: step {parts[1]!r} returns "
                                  f"{sorted(returns[parts[1]])}, not {parts[2]!r}")
        elif isinstance(value, dict):
            for k, v in value.items():
                check_ref(v, f"{where}.{k}", has_item)
        elif isinstance(value, list):
            for i, v in enumerate(value):
                check_ref(v, f"{where}[{i}]", has_item)

    def check_when(when: Any, where: str, has_item: bool) -> None:
        if when is None:
            return
        if not isinstance(when, dict) or "from" not in when or \
                len(set(when) & set(CONDITIONS)) != 1 or set(when) - {"from", *CONDITIONS}:
            errors.append(f"{where}: `when` is {{from: <reference>, is|in|empty: <value>}}")
            return
        check_ref({"from": when["from"]}, where, has_item)

    for i, step in enumerate(steps):
        where = f"step {i + 1}"
        if not isinstance(step, dict):
            errors.append(f"{where}: a step is a mapping")
            continue
        sid = str(step.get("id") or "")
        where = f"step {sid or i + 1}"
        if not re.fullmatch(r"[a-z0-9_\-]{1,40}", sid):
            errors.append(f"{where}: needs an `id` (lower-case, digits, - or _)")
        elif sid in ids:
            errors.append(f"{where}: duplicate id")
        each = step.get("each")
        if each is not None and not (isinstance(each, dict) and set(each) == {"from"}):
            errors.append(f"{where}: `each` is {{from: <reference>}}")
        elif each is not None:
            check_ref(each, f"{where}.each", False)
        has_item = each is not None
        check_when(step.get("when"), f"{where}.when", has_item)
        known = {"id", "action", "workflow", "route", "args", "each", "when", "on_error",
                 "depends_on", "side_effects", "acceptance_criteria", "compensation"}
        for key in set(step) - known:
            errors.append(f"{where}: unknown key {key!r}")
        depends = step.get("depends_on")
        if depends is not None:
            if not isinstance(depends, list) or not all(isinstance(x, str) for x in depends):
                errors.append(f"{where}: `depends_on` is a list of earlier step ids")
            else:
                # Declared earlier, so declaration order is already a topological order.
                for dep in depends:
                    if dep not in ids:
                        errors.append(f"{where}: depends_on {dep!r} names no earlier step")
        if "action" not in step:
            for key in ("side_effects", "acceptance_criteria", "compensation"):
                if key in step:
                    errors.append(f"{where}: `{key}` belongs on an action step")
        what = [k for k in ("action", "workflow", "route") if k in step]
        if len(what) != 1:
            errors.append(f"{where}: exactly one of `action`, `workflow` or `route`")
        elif what[0] == "action":
            # Composition rule 2: a process may use any earlier kind directly, so an action may
            # sit in a pipeline as well as in a workflow (M1b; before, it had to be wrapped).
            tool = str(step["action"])
            if tool not in REGISTRY:
                errors.append(f"{where}: {tool!r} is not a registered action "
                              f"(CLOSED_ACTION_REGISTRY)")
            elif tool.startswith(("run_", "save_workflow", "accept_workflow")):
                errors.append(f"{where}: {tool!r} cannot be a step (runs do not nest by action)")
            else:
                spec = REGISTRY.get(tool)
                tiers.append(spec.tier)
                returns[sid] = spec.returns
                params = _param_schema(tool)
                args = step.get("args") or {}
                if not isinstance(args, dict):
                    errors.append(f"{where}: `args` is a mapping")
                    args = {}
                for name in set(args) - set(params):
                    errors.append(f"{where}: {tool} takes no argument {name!r} "
                                  f"(accepted: {sorted(params)})")
                for name, p in params.items():
                    if p["required"] and name not in args and (tool, name) != ("work_create", "request_key"):
                        errors.append(f"{where}: {tool} needs {name!r}")
                    if name in args and not isinstance(args[name], dict) and "enum" in p \
                            and args[name] not in p["enum"]:
                        errors.append(f"{where}: {name}={args[name]!r} is not one of {p['enum']}")
                check_ref(args, f"{where}.args", has_item)
                if tool in WRITES:
                    phases = set(WRITES[tool]) if phases is None else phases & WRITES[tool]
                derived = side_effect_of(spec)
                declared_effect = step.get("side_effects")
                if declared_effect is not None:
                    if declared_effect not in SIDE_EFFECTS:
                        errors.append(f"{where}: side_effects is one of {list(SIDE_EFFECTS)}")
                    elif SIDE_EFFECTS.index(declared_effect) < SIDE_EFFECTS.index(derived):
                        errors.append(f"{where}: declares side_effects {declared_effect!r} but "
                                      f"{tool} is {derived!r}")
                effects[sid] = declared_effect if declared_effect in SIDE_EFFECTS and \
                    SIDE_EFFECTS.index(declared_effect) >= SIDE_EFFECTS.index(derived) else derived
                criteria = step.get("acceptance_criteria")
                if criteria is not None:
                    if not isinstance(criteria, list):
                        errors.append(f"{where}: `acceptance_criteria` is a list of "
                                      f"{{from: result.<field>, is|in|empty|at_least: value}}")
                        criteria = []
                    for n, c in enumerate(criteria):
                        at = f"{where}.acceptance_criteria[{n}]"
                        if not isinstance(c, dict) or not str(c.get("from", "")).startswith(
                                "result.") or len(set(c) & set(ACCEPT_TESTS)) != 1 or \
                                set(c) - {"from", *ACCEPT_TESTS}:
                            errors.append(f"{at}: {{from: result.<field>, one of "
                                          f"{list(ACCEPT_TESTS)}: value}}")
                            continue
                        field_name = str(c["from"]).split(".")[1]
                        if spec.returns and field_name not in spec.returns:
                            errors.append(f"{at}: {tool} returns {sorted(spec.returns)}, "
                                          f"not {field_name!r}")
                        if "at_least" in c and (isinstance(c["at_least"], bool) or
                                                not isinstance(c["at_least"], (int, float))):
                            errors.append(f"{at}: at_least is a number")
        elif what[0] == "workflow":
            # Composition rule 1: built from earlier kinds, or its own kind without a cycle. A
            # workflow may hold a workflow, a pipeline a pipeline; never a later kind.
            _check_workflow_ref(str(step["workflow"]), step.get("args") or {}, where, library,
                                errors, tiers, _seen + (d.name,), parent_kind=d.kind)
            check_ref(step.get("args") or {}, f"{where}.args", has_item)
            returns[sid] = ("results", "outputs", "status")
        else:
            if d.kind == "workflow":
                errors.append(f"{where}: routes belong in pipelines or sprints")
            _check_route(step["route"], where, library, errors, tiers, _seen + (d.name,),
                         check_ref, check_when, d.kind)
            returns[sid] = ("chosen", "results")
        if each is not None and sid:
            returns[sid] = ("results", "count", "attempted", "failed", "errors", "considered", "truncated")
        if sid:
            ids.append(sid)
        undo = step.get("compensation")
        if undo is not None and "action" in step:
            errors.extend(_compensation_problems(undo, where, each is not None, check_ref))
    for name, ref in (data.get("outputs") or {}).items():
        check_ref(ref, f"output {name}", False)
    tier = max(tiers or ["consult"], key=TIERS.index)
    declared = data.get("tier")
    if declared and declared not in TIERS:
        errors.append(f"`tier` is one of {TIERS}")
    elif declared and TIERS.index(declared) < TIERS.index(tier):
        errors.append(f"declared tier {declared!r} is below what its actions need ({tier!r})")
    if phases is not None and not phases:
        warnings.append("its writes are unlocked in different session phases, so inside a "
                        "session it can only run in parts; outside a session it runs whole")
    if "mandate" in data:
        mandate = data["mandate"]
        errors.extend(_mandate_problems(mandate))
        if not errors:
            from . import manifests
            draft_library = Pinned(library.vault, {**library.all(), d.name: d})
            errors.extend(manifests.check(manifests.compile_process(d.name, draft_library), mandate))
    if "handoff" in data and type(data["handoff"]) is not bool:
        errors.append("handoff is a boolean")
    if "scope_adjudication" in data:
        config = data["scope_adjudication"]
        if "mandate" not in data:
            errors.append("scope_adjudication requires an explicit parent mandate")
        if not isinstance(config, dict) or set(config) != {"predicted", "max_calls"}:
            errors.append("scope_adjudication needs predicted action names and max_calls")
        else:
            maximum = config["max_calls"]
            predicted = config["predicted"]
            if type(maximum) is not int or not 0 <= maximum <= 8:
                errors.append("scope_adjudication.max_calls must be an integer in 0..8")
            if not isinstance(predicted, list) or any(not isinstance(name, str) or name not in REGISTRY for name in predicted):
                errors.append("scope_adjudication.predicted must be a list of registered action names")
    highest = max(effects.values(), key=SIDE_EFFECTS.index) if effects else "none"
    return {"name": d.name, "kind": d.kind, "valid": not errors, "errors": errors,
            "warnings": warnings, "tier": declared or tier,
            "session_phases": sorted(phases) if phases else [],
            "side_effects": effects, "side_effects_max": highest}


def _mandate_problems(mandate: Any) -> list[str]:
    from .manifests import STATE_CLASSES

    if not isinstance(mandate, dict):
        return ["mandate is a mapping"]
    if set(mandate) - {"max_tier", "effects", "changes", "open_world", "deny"}:
        return ["mandate has unrecognized fields"]
    errors = []
    if "max_tier" in mandate and mandate["max_tier"] not in TIERS:
        errors.append("mandate.max_tier is a registered authority tier")
    if "open_world" in mandate and type(mandate["open_world"]) is not bool:
        errors.append("mandate.open_world is a boolean")
    for key, choices in (("effects", ("read", "write", "vault_write")), ("changes", STATE_CLASSES),
                         ("deny", REGISTRY)):
        if key not in mandate:
            continue
        entries = mandate[key]
        if not isinstance(entries, list) or any(not isinstance(entry, str) or entry not in choices
                                               for entry in entries):
            errors.append(f"mandate.{key} is a list of supported values")
    return errors


def _compensation_problems(undo: Any, where: str, in_each: bool, check_ref: Callable) -> list[str]:
    """A step's declared undo: one registered action with its own valid arguments. It is shown
    when a later step fails, never run by the runner itself."""
    errors: list[str] = []
    if in_each:
        return [f"{where}: compensation is for a single step, not an `each`"]
    if not isinstance(undo, dict) or set(undo) - {"action", "args"} or "action" not in undo:
        return [f"{where}: compensation is {{action, args}}"]
    tool = str(undo["action"])
    if tool not in REGISTRY:
        return [f"{where}: compensation {tool!r} is not a registered action"]
    if tool.startswith(("run_", "save_workflow", "accept_workflow")):
        return [f"{where}: compensation {tool!r} cannot be an undo"]
    params = _param_schema(tool)
    args = undo.get("args") or {}
    if not isinstance(args, dict):
        return [f"{where}: compensation args is a mapping"]
    for name in set(args) - set(params):
        errors.append(f"{where}: compensation {tool} takes no argument {name!r}")
    for name, p in params.items():
        if p["required"] and name not in args:
            errors.append(f"{where}: compensation {tool} needs {name!r}")
    check_ref(args, f"{where}.compensation.args", False)
    return errors


def _check_workflow_ref(name: str, args: Any, where: str, library: Library, errors: list[str],
                        tiers: list[str], seen: tuple[str, ...], parent_kind: str = "pipeline") -> None:
    if name in seen:
        errors.append(f"{where}: {name!r} would run itself")
        return
    try:
        target = library.get(name)
    except DefinitionError:
        errors.append(f"{where}: no workflow named {name!r}")
        return
    if PROCESS_KINDS.index(target.kind) > PROCESS_KINDS.index(parent_kind):
        errors.append(f"{where}: {name!r} is a {target.kind}; a {parent_kind} is never built from a later "
                      f"kind (composition rule 1)")
        return
    inner = validate(target, library, seen)
    if inner["errors"]:
        errors.append(f"{where}: workflow {name!r} is itself invalid ("
                      + "; ".join(inner["errors"][:3]) + ")")
    tiers.append(inner["tier"])
    declared = target.data.get("inputs") or {}
    for key in set(args if isinstance(args, dict) else {}) - set(declared):
        errors.append(f"{where}: workflow {name!r} has no input {key!r}")
    for key, spec in declared.items():
        if "default" not in (spec or {}) and key not in (args or {}):
            errors.append(f"{where}: workflow {name!r} needs input {key!r}")


def _check_route(route: Any, where: str, library: Library, errors: list[str], tiers: list[str],
                 seen: tuple[str, ...], check_ref: Callable, check_when: Callable, parent_kind: str) -> None:
    if not isinstance(route, dict):
        errors.append(f"{where}: `route` is a mapping")
        return
    for key in set(route) - {"each", "decide", "question", "options", "otherwise"}:
        errors.append(f"{where}.route: unknown key {key!r}")
    decide = route.get("decide")
    if decide not in ("declared", "reason"):
        errors.append(f"{where}.route: `decide` is 'declared' or 'reason'")
    has_item = route.get("each") is not None
    if has_item:
        check_ref(route["each"], f"{where}.route.each", False)
    options = route.get("options")
    if not isinstance(options, dict) or len(options) < 2:
        errors.append(f"{where}.route: at least two `options`")
        return
    if decide == "reason" and not str(route.get("question") or "").strip():
        errors.append(f"{where}.route: a reasoned route asks a `question`")
    for option, spec in options.items():
        at = f"{where}.route.{option}"
        if not isinstance(spec, dict):
            errors.append(f"{at}: an option is a mapping")
            continue
        if spec.get("end"):
            pass
        elif "workflow" in spec:
            _check_workflow_ref(str(spec["workflow"]), spec.get("args") or {}, at, library,
                                errors, tiers, seen, parent_kind=parent_kind)
            check_ref(spec.get("args") or {}, f"{at}.args", has_item)
        else:
            errors.append(f"{at}: names a `workflow` or `end: true`")
        if decide == "reason" and not str(spec.get("when_to_choose") or "").strip():
            errors.append(f"{at}: a reasoned route explains `when_to_choose`")
        if decide == "declared":
            if "when" in spec:
                check_when(spec["when"], f"{at}.when", has_item)
            elif route.get("otherwise") != option:
                errors.append(f"{at}: a declared route's option has a `when` (or is `otherwise`)")
    if route.get("otherwise") and route["otherwise"] not in options:
        errors.append(f"{where}.route: `otherwise` names no option")


# ------------------------------------------------------------------ running

class RunPaused(Exception):
    def __init__(self, step: str, detail: dict[str, Any]):
        super().__init__(step)
        self.step = step
        self.detail = detail


class RunFailed(Exception):
    def __init__(self, step: str, result: dict[str, Any]):
        super().__init__(step)
        self.step = step
        self.result = result


def _lookup(ref: str, scope: dict[str, Any]) -> Any:
    parts = ref.split(".")
    value: Any = scope.get(parts[0])
    for part in parts[1:]:
        if isinstance(value, dict):
            if part not in value:
                raise KeyError(f"{ref}: no field {part!r} (has {sorted(value)[:12]})")
            value = value[part]
        elif isinstance(value, list) and part.isdigit():
            value = value[int(part)]
        else:
            raise KeyError(f"{ref}: cannot read {part!r} from {type(value).__name__}")
    return value


def resolve(value: Any, scope: dict[str, Any]) -> Any:
    if isinstance(value, dict) and set(value) == {"from"}:
        return copy.deepcopy(_lookup(str(value["from"]), scope))
    if isinstance(value, dict):
        return {k: resolve(v, scope) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve(v, scope) for v in value]
    return value


FAILED_STATES = ("failed", "refused", "quarantined")


def succeeded(result: Any) -> bool:
    """A step result that did what it was asked: no error, and no failed state
    (`ingest` reports a quarantined capture as `state: failed`, not as an error)."""
    if not isinstance(result, dict):
        return True
    if "error" in result or result.get("refused"):
        return False
    return not any(result.get(k) in FAILED_STATES for k in ("state", "status"))


def failure_reason(result: Any) -> str:
    if not isinstance(result, dict):
        return ""
    for key in ("detail", "reason", "error", "state", "status"):
        if result.get(key):
            return str(result[key])[:200]
    return "failed"


def holds(when: dict[str, Any] | None, scope: dict[str, Any]) -> bool:
    if not when:
        return True
    try:
        value = _lookup(str(when["from"]), scope)
    except KeyError:
        value = None
    if "is" in when:
        return value == when["is"]
    if "in" in when:
        return value in (when["in"] or [])
    empty = value in (None, "", [], {}, 0)
    return empty if when["empty"] else not empty


def unframed(item: Any) -> Any:
    """An item as a routing model may see it: no project, brief, session, need
    or anything else that carries framing (`DATA_IS_UNFRAMED`)."""
    if isinstance(item, dict):
        return {k: unframed(v) for k, v in item.items()
                if str(k).lower() not in FRAMING_KEYS
                and k not in ("found_for", "queued", "history")}
    if isinstance(item, list):
        return [unframed(v) for v in item]
    return item


class Router:
    """Chooses a route by reasoning: a closed choice over the options, seeing
    only the question, each option's `when_to_choose`, and the item."""

    def __init__(self, endpoint: Any):
        self.endpoint = endpoint
        self.payloads: list[dict[str, Any]] = []

    def payload(self, question: str, options: dict[str, str], item: Any) -> dict[str, Any]:
        listing = "\n".join(f"- {name}: {why}" for name, why in options.items())
        shown = json.dumps(unframed(item), ensure_ascii=False, default=str)[:ITEM_CHARS]
        schema = {"type": "object", "required": ["option", "reason"], "properties": {
            "option": {"type": "string", "enum": sorted(options)},
            "reason": {"type": "string", "maxLength": 300}}}
        return {"task": "route",
                "system": ("You route one item to the next step of an automated process. "
                           "Choose exactly one option, using only the item shown. Reply with "
                           f"one JSON object matching this schema:\n{json.dumps(schema)}"),
                "user": f"{question}\n\nOptions:\n{listing}\n\nItem:\n---\n{shown}\n---",
                "schema": schema, "temperature": 0.0, "max_tokens": 300}

    def choose(self, question: str, options: dict[str, str], item: Any) -> tuple[str, str, str]:
        """(option, reason, model), or raise LookupError when no model can answer."""
        from . import clerk
        if self.endpoint is None:
            raise LookupError("no routing model is configured")
        payload = self.payload(question, options, item)
        self.payloads.append(payload)
        problems = ""
        for _attempt in range(2):
            try:
                raw, model = self.endpoint.complete(payload, problems)
            except clerk.ClerkUnavailable as exc:
                raise LookupError(str(exc)) from exc
            value, problems = clerk.parse(raw, payload["schema"])
            if not problems:
                return value["option"], value.get("reason", ""), model
        raise LookupError(f"the routing model did not return one of the options ({problems})")


class DurabilityUncertain(OSError):
    """A required durable write could not be confirmed on disk.

    The line may or may not survive a crash. The caller must not report success or repeat an
    external effect on the strength of this record: reconcile from the run log first. Optional
    diagnostics (traces, tool-failure logs) never raise this; only the run log does."""

    code = "DURABILITY_UNCERTAIN"


_execution_lock = threading.Lock()
_execution_process = secrets.token_hex(16)
_active_executions: set[str] = set()


@contextmanager
def _execution_owner():
    owner = {**process_identity.current_identity(), "token": secrets.token_hex(16),
             "process_token": _execution_process}
    with _execution_lock:
        _active_executions.add(owner["token"])
    try:
        yield owner
    finally:
        with _execution_lock:
            _active_executions.discard(owner["token"])


def _owner_valid(owner: Any) -> bool:
    return (isinstance(owner, dict) and type(owner.get("pid")) is int and owner["pid"] > 0
            and isinstance(owner.get("token"), str) and bool(owner["token"])
            and (owner.get("process_start") is None or isinstance(owner["process_start"], str)))


def _owner_active(owner: dict[str, Any]) -> bool:
    pid, start = owner["pid"], owner.get("process_start")
    if pid == os.getpid() and owner.get("process_token") == _execution_process:
        with _execution_lock:
            return owner["token"] in _active_executions
    return process_identity.is_alive(pid, start)


class RunStore:
    def __init__(self, vault: Vault):
        self.folder = vault.librarian / "runs"

    def path(self, run_id: str) -> Path:
        return self.folder / f"{''.join(c for c in run_id if c.isalnum() or c in '-_')}.jsonl"

    @staticmethod
    def _write(handle, run_id: str, event: dict[str, Any]) -> None:
        record = json.dumps({"t": now_iso(), **event}, ensure_ascii=False, default=str)
        try:
            handle.write((record + "\n").encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        except OSError as exc:
            raise DurabilityUncertain(f"run {run_id!r}: reconcile uncertain log write before retry") from exc

    def create(self, run_id: str, event: dict[str, Any]) -> bool:
        """Claim the identifier and persist its start under the run's writer lock."""
        path = self.path(run_id)
        with exclusive_file_lock(path.with_suffix(".lock")):
            try:
                handle = path.open("xb")
            except FileExistsError:
                return False
            with handle:
                self._write(handle, run_id, event)
        return True

    def append(self, run_id: str, event: dict[str, Any]) -> None:
        path = self.path(run_id)
        with exclusive_file_lock(path.with_suffix(".lock")):
            with path.open("a+b") as handle:
                try:
                    self._repair_torn_tail(handle)
                except OSError as exc:
                    raise DurabilityUncertain(f"run {run_id!r}: reconcile uncertain tail repair") from exc
                self._write(handle, run_id, event)

    @staticmethod
    def _decode_event(raw: bytes, *, unterminated: bool = False) -> dict[str, Any] | None:
        torn_encoding = False
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            if not unterminated or exc.reason != "unexpected end of data" or exc.end != len(raw):
                raise
            text = raw[:exc.start].decode("utf-8")
            torn_encoding = True
        try:
            event = json.loads(text)
        except json.JSONDecodeError as exc:
            if unterminated and text.lstrip().startswith("{"):
                suffix = text[exc.pos:]
                incomplete_value = (exc.msg == "Expecting value"
                                    and suffix in {"t", "tr", "tru", "f", "fa", "fal", "fals",
                                                   "n", "nu", "nul", "-"})
                incomplete_number = (exc.msg.startswith("Expecting ',' delimiter")
                                     and exc.pos > 0 and text[exc.pos - 1] in "0123456789"
                                     and re.fullmatch(r"\.|[eE][+-]?", suffix))
                incomplete_escape = (exc.msg.startswith("Invalid \\u")
                                     and re.fullmatch(r"u[0-9a-fA-F]{0,4}", suffix))
                if (exc.pos == len(text) or exc.msg.startswith("Unterminated string")
                        or incomplete_value or incomplete_number or incomplete_escape):
                    return None
            raise
        if torn_encoding or not isinstance(event, dict) or not isinstance(event.get("type"), str):
            raise ValueError("invalid run event")
        return event

    def _repair_torn_tail(self, handle) -> None:
        """Inspect only the final record and never rewrite validated prefix bytes."""
        end = handle.seek(0, os.SEEK_END)
        if not end:
            return
        handle.seek(end - 1)
        if handle.read(1) == b"\n":
            return
        parts = []
        cursor = end
        while cursor:
            begin = max(0, cursor - 8192)
            handle.seek(begin)
            block = handle.read(cursor - begin)
            boundary = block.rfind(b"\n")
            parts.append(block[boundary + 1:])
            cursor = begin + boundary + 1
            if boundary >= 0:
                break
        event = self._decode_event(b"".join(reversed(parts)), unterminated=True)
        if event is None:
            handle.truncate(cursor)
        else:
            handle.seek(0, os.SEEK_END)
            handle.write(b"\n")
        handle.flush()
        os.fsync(handle.fileno())

    def claim_resume(self, run_id: str, observed: list[dict[str, Any]], *,
                     owner: dict[str, Any] | None = None, replaces: str | None = None) -> None:
        """Compare and claim the inspected history under the run writer lock."""
        path = self.path(run_id)
        with exclusive_file_lock(path.with_suffix(".lock")):
            if self._read_events(path) != observed:
                raise DefinitionError(f"run {run_id!r} changed during resume; inspect its status")
            with path.open("a+b") as handle:
                try:
                    self._repair_torn_tail(handle)
                except OSError as exc:
                    raise DurabilityUncertain(f"run {run_id!r}: reconcile uncertain tail repair") from exc
                event = {"type": "resuming"}
                if owner is not None:
                    event["owner"] = owner
                if replaces is not None:
                    event["replaces"] = replaces
                self._write(handle, run_id, event)

    def _read_events(self, path: Path) -> list[dict[str, Any]]:
        events = []
        with path.open("rb") as handle:
            for raw in handle:
                if raw.strip():
                    event = self._decode_event(raw, unterminated=not raw.endswith(b"\n"))
                    if event is not None:
                        events.append(event)
        return events

    def events(self, run_id: str) -> list[dict[str, Any]]:
        path = self.path(run_id)
        if not path.exists():
            raise DefinitionError(f"no run {run_id!r}")
        with exclusive_file_lock(path.with_suffix(".lock")):
            events = self._read_events(path)
        start = events[0] if events else {}
        normal_start = (start.get("type") == "started"
                        and all(isinstance(start.get(key), str) for key in ("name", "kind")))
        legacy_macro_start = (
            run_id.startswith("macro-") and start.get("type") == "started"
            and isinstance(start.get("macro"), str)
            and type(start.get("version")) is int
            and isinstance(start.get("scope"), str)
            and isinstance(start.get("inputs"), dict)
        )
        if not normal_start and not legacy_macro_start:
            raise DefinitionError(f"run {run_id!r} has no complete start event")
        return events

    def status(self, run_id: str) -> dict[str, Any]:
        events = self.events(run_id)
        start = events[0]
        last = events[-1]
        done = [e for e in events if e["type"] == "done"]
        try:
            owner = Runner._validate_resume_history(run_id, events)
        except DurabilityUncertain:
            owner = None
            recovery = "legacy_claim_unverified"
        else:
            recovery = "not_claimed"
        if owner is not None:
            if _owner_active(owner):
                recovery = "active_owner"
            else:
                dispatched = {e["key"] for e in events if e["type"] == "dispatch"}
                completed = {e["key"] for e in done}
                recovery = ("unknown_dispatch" if dispatched - completed else
                            "completed_unfinalized" if last["type"] == "done" else
                            "abandoned_unsent")
        elif recovery != "legacy_claim_unverified":
            recovery = "terminal" if last["type"] in ("finished", "failed", "cancelled") else "not_claimed"
        return {"run": run_id, "name": start["name"], "kind": start["kind"],
                "status": last["type"] if last["type"] in ("finished", "paused", "failed",
                                                           "cancelled")
                else "running",
                "steps_done": len(done), "last": last,
                "routes": [e for e in events if e["type"] == "routed"],
                "recovery_state": recovery}


def _summary(result: dict[str, Any]) -> dict[str, Any]:
    """What a run log keeps of a step's result: enough to bind and to resume."""
    text = json.dumps(result, ensure_ascii=False, default=str)
    return result if len(text) <= 20_000 else {"truncated": True, "keys": sorted(result)}


class Runner:
    def __init__(self, library: Library, ctx: Context, router: Router | None = None,
                 require_accepted: bool = True, *, commission_envelope: dict[str, Any] | None = None):
        self.commission_envelope = commission_envelope
        self.library = library
        self.ctx = ctx
        self.router = router or Router(None)
        self.require_accepted = require_accepted
        self.store = RunStore(ctx.vault)
        self.run_id = ""
        self.memo: dict[str, Any] = {}           # step key -> logged result, for resume
        # What this run executes: its pinned definitions once it has started.
        self.definitions: Library = library
        # MF-018: steps dispatched with no recorded result, and a person's
        # decision about each (retry | applied).
        self.unknown: dict[str, dict[str, Any]] = {}
        self.resolutions: dict[str, str] = {}
        self.pending_routes: set[str] = set()
        self.scope_policy: dict | None = None
        self.source_witnesses: dict[str, dict] = {}
        self.scope_choice: tuple[str, str, str] | None = None
        self.scope_uncertainty_resolution: dict[str, Any] | None = None

    # -- entry points --------------------------------------------------------
    def start(self, name: str, inputs: dict[str, Any] | None = None) -> dict[str, Any]:
        d = self.library.get(name)
        report = validate(d, self.library)
        if report["errors"]:
            raise DefinitionError("invalid: " + "; ".join(report["errors"]))
        members = closure(d, self.library)
        self.library.check_mount(self.ctx, members.values())
        unaccepted = [m.name for m in members.values() if not self.library.is_accepted(m)]
        if self.require_accepted and unaccepted:
            which = (f"{name!r} has" if unaccepted == [name] else
                     f"{', '.join(repr(n) for n in unaccepted)} (which {name!r} runs) have")
            raise Refusal("PERSON_CONFIRMS", f"{which} not been accepted by a person (or "
                                             f"were edited since); accept_workflow first")
        if TIERS.index(report["tier"]) > TIERS.index(self.ctx.tier):
            raise Refusal("TIER_REFUSED", f"{name!r} needs {report['tier']!r}; this caller "
                                          f"is at {self.ctx.tier!r}")
        from .manifests import compile_process
        manifest = compile_process(name, Pinned(self.ctx.vault, members))
        commission = None
        if self.ctx.extras.get("commission_id"):
            from .commissions import CommissionStore, inputs_digest
            authorized_inputs = inputs or {}
            if self.commission_envelope is not None:
                if self.commission_envelope.get("workflow_inputs") != authorized_inputs:
                    raise Refusal("COMMISSION_INPUTS", "the remedy inputs differ from the approved envelope")
                authorized_inputs = self.commission_envelope
            commission = CommissionStore(self.ctx.vault).authorize(self.ctx, process=name,
                inputs_digest=inputs_digest(authorized_inputs))
            missing = set(manifest["rollup"]["distinct_actions"]) - set(commission["allowed_tools"])
            if missing:
                raise Refusal("COMMISSION_TOOL", f"manifest actions outside the approved process: {sorted(missing)}")
            budget = int(commission["step_budget"]) - int(commission["steps_used"])
            if manifest["rollup"]["max_invocations"] > budget:
                raise Refusal("COMMISSION_STEP_BUDGET",
                              "the process manifest can exceed the commission's remaining steps")
        values = self._inputs(d, inputs or {})
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        started = {"type": "started", "name": name, "kind": d.kind,
                                        "digest": d.digest, "inputs": values,
                                        "closure": Pinned.record(members),
                                        "manifest_digest": manifest["digest"],
                                        **({"scope_commission": commission["commission_ref"]}
                                           if commission and d.data.get("scope_adjudication") else {}),
                                        "session": self.ctx.session or ""}
        with _execution_owner() as owner:
            started["owner"] = owner
            for _ in range(64):
                candidate = f"{stamp}-{name}-{secrets.token_hex(2)}"
                if self.store.create(candidate, started):
                    self.run_id = candidate
                    break
            else:
                raise DefinitionError("could not allocate an unused run id")
            self.definitions = Pinned(self.ctx.vault, members)
            self.scope_policy = d.data.get("scope_adjudication")
            return self._execute(d, values)

    def resume(self, run_id: str, choices: dict[str, str] | None = None) -> dict[str, Any]:
        # The per-run file claim is the authoritative compare-and-append for
        # both threads and processes. Its handle and lock are released before
        # workflow execution, so a provider or person wait holds no ticket lock.
        with _execution_owner() as owner:
            return self._resume_claimed(run_id, choices, owner)

    @staticmethod
    def _validate_resume_history(run_id: str, events: list[dict[str, Any]]) -> dict[str, Any] | None:
        """Validate replay lineage and return the unclosed execution owner."""
        def invalid(event_type: str) -> DefinitionError:
            return DefinitionError(f"run {run_id!r} has invalid {event_type!r} history")

        start = events[0]
        if not isinstance(start.get("digest"), str) or not isinstance(start.get("inputs"), dict):
            raise invalid("started")
        owner = start.get("owner")
        if "owner" in start and not _owner_valid(owner):
            raise invalid("started owner")
        legacy_claim = False
        pending: dict[str, dict[str, Any]] = {}
        completed: dict[str, dict[str, Any]] = {}
        resolutions: dict[str, str] = {}
        terminal = {"finished", "failed", "cancelled"}
        known_types = terminal | {"dispatch", "done", "resolved", "routed", "paused", "resumed",
                                  "resuming", "step", "route_dispatched", "scope_batch_choices", "scope_dispatched",
                                  "scope_decision"}
        previous = "started"
        for event in events[1:]:
            kind = event["type"]
            if previous in terminal or kind not in known_types:
                raise invalid(kind)
            previous = kind
            if kind == "resuming":
                replacement = event.get("owner")
                if (legacy_claim or event.get("replaces") != (owner and owner["token"])
                        or ("owner" in event and not _owner_valid(replacement))
                        or (replacement and owner and replacement["token"] == owner["token"])):
                    raise invalid(kind)
                owner = replacement
                legacy_claim = owner is None
            if kind in terminal or kind == "paused":
                owner = None
                legacy_claim = False
            if kind not in {"dispatch", "done", "resolved", "routed", "route_dispatched"}:
                continue
            key = event.get("key")
            if not isinstance(key, str) or not key:
                raise invalid(kind)
            action = event.get("action")
            if kind == "dispatch":
                prior = pending.get(key)
                if not isinstance(action, str) or not action or key in completed:
                    raise invalid(kind)
                if prior is not None:
                    legacy_safe = start.get("owner") is None and (
                        prior.get("effect") == "read" or prior.get("idempotent") is True)
                    safe = ((event.get("retry") == "read" and prior.get("effect") == "read")
                            or (event.get("retry") == "work_request" and action == "work_create"
                                and prior.get("idempotent") is True))
                    if prior["action"] != action or not (safe or legacy_safe or resolutions.get(key) == "retry"):
                        raise invalid(kind)
                pending[key] = event
                resolutions.pop(key, None)
            elif kind == "done":
                prior = pending.get(key)
                recorded = completed.get(key)
                if not isinstance(action, str) or not isinstance(event.get("result"), dict):
                    raise invalid(kind)
                if recorded is not None:
                    if (recorded["action"], recorded["result"]) != (action, event["result"]):
                        raise invalid(kind)
                elif prior is not None:
                    if prior["action"] != action:
                        raise invalid(kind)
                elif not action.startswith("workflow:"):
                    raise invalid(kind)
                pending.pop(key, None)
                resolutions.pop(key, None)
                completed[key] = event
            elif kind == "resolved":
                choice = event.get("option")
                if (key not in pending or not isinstance(choice, str)
                        or choice not in UNKNOWN_CHOICES):
                    raise invalid(kind)
                resolutions[key] = choice
            elif kind == "routed" and not isinstance(event.get("option"), str):
                raise invalid(kind)
        if legacy_claim:
            raise DurabilityUncertain(f"run {run_id!r}: reconcile the incomplete resume before retry")
        return owner

    @staticmethod
    def _validate_replay_actions(events: list[dict[str, Any]],
                                 components: list[dict[str, Any]]) -> None:
        expected: dict[str, str] = {}
        route_options: dict[str, set[str]] = {}

        def visit(nodes: list[dict[str, Any]], prefix: str = "") -> None:
            for node in nodes:
                key = f"{prefix}{node['step']}"
                if node["kind"] == "action":
                    expected[key] = node["name"]
                elif node["kind"] == "route":
                    route_options[key] = {option["option"] for option in node["options"]}
                    for option in node["options"]:
                        if "components" in option:
                            child = f"{key}->{option['option']}"
                            expected[child] = f"workflow:{option['name']}"
                            visit(option["components"], child + "/")
                else:
                    expected[key] = f"workflow:{node['name']}"
                    visit(node["components"], key + "/")

        visit(components)
        for event in events:
            kind = event["type"]
            if kind not in {"dispatch", "done", "routed", "route_dispatched"}:
                continue
            key = re.sub(r"\[\d+\](?=->|/|$)", "", event["key"])
            if kind in {"dispatch", "done"} and expected.get(key) != event["action"]:
                raise DefinitionError(f"recorded workflow action at {event['key']!r} differs from its pinned definition")
            if kind in {"routed", "route_dispatched"} and (
                    key not in route_options or (kind == "routed" and event["option"] not in route_options[key])):
                raise DefinitionError(f"recorded route at {event['key']!r} differs from its pinned definition")

    def _resume_claimed(self, run_id: str, choices: dict[str, str] | None,
                        owner: dict[str, Any]) -> dict[str, Any]:
        events = self.store.events(run_id)
        previous_owner = self._validate_resume_history(run_id, events)
        if previous_owner is not None and _owner_active(previous_owner):
            raise DefinitionError(f"run {run_id!r} still has an active execution owner")
        start = events[0]
        if events[-1]["type"] in ("finished", "failed", "cancelled"):
            raise DefinitionError(f"run {run_id} is {events[-1]['type']}")
        if "closure" in start:
            pinned = Pinned.restore(self.ctx.vault, start["closure"])
        else:
            # A run started before MF-017 recorded only its own digest. Its
            # children would be looked up by today's names, so a run that has
            # any cannot be resumed faithfully.
            current = self.library.get(start["name"])
            if _children(current):
                raise DefinitionError(f"run {run_id} started before the workflows it runs "
                                      f"were pinned, so a resume could run different ones; "
                                      f"start a new run")
            pinned = Pinned(self.ctx.vault, {current.name: current})
        current = self.library.all()
        drifted = sorted(n for n, d in pinned.definitions.items()
                         if n not in current or current[n].digest != d.digest)
        if drifted:
            raise DefinitionError(f"{', '.join(repr(n) for n in drifted)} changed or went "
                                  f"after this run started; start a new run")
        d = pinned.get(start["name"])
        self.library.check_mount(self.ctx, pinned.definitions.values())
        if d.digest != start["digest"]:
            raise DefinitionError(f"{start['name']!r} was edited after this run started; "
                                  f"start a new run")
        report = validate(d, pinned)                # e.g. an action no longer registered
        if report["errors"]:
            raise DefinitionError("this run's definitions are no longer valid: " +
                                  "; ".join(report["errors"]))
        if TIERS.index(report["tier"]) > TIERS.index(self.ctx.tier):
            raise Refusal("TIER_REFUSED", f"{d.name!r} needs {report['tier']!r}; this caller "
                                          f"is at {self.ctx.tier!r}")
        from .manifests import compile_process
        manifest = compile_process(d.name, pinned)
        if start.get("manifest_digest") and manifest["digest"] != start["manifest_digest"]:
            raise DefinitionError("the registered action contract changed; start a new run")
        self._validate_replay_actions(events, manifest["components"])
        self.definitions = pinned
        self.scope_policy = d.data.get("scope_adjudication")
        self.run_id = run_id
        dispatched: dict[str, dict[str, Any]] = {}
        uncertain: dict[str, dict[str, Any]] = {}
        for e in events:
            if e["type"] == "done":
                uncertain.pop(e["key"], None)
                self.memo[e["key"]] = self._restore_source_result(e) if e.get("source_reentry") else e["result"]
                if e.get("source_witness"):
                    self.source_witnesses[e["key"]] = e["source_witness"]
            if e["type"] == "route_dispatched":
                self.pending_routes.add(e["key"])
            if e["type"] == "routed":
                self.pending_routes.discard(e["key"])
                self.memo[f"route:{e['key']}"] = e["option"]
            if e["type"] == "dispatch":
                uncertain.pop(e["key"], None)
                dispatched[e["key"]] = e
                self.resolutions.pop(e["key"], None)
            if e["type"] == "resolved":
                self.resolutions[e["key"]] = e["option"]
            if e["type"] == "paused" and e.get("reason") != "scope_uncertain" and (
                    e.get("effect_uncertain") or (
                    e.get("reason") == "outcome_unknown" and e.get("operation_id"))):
                key = e.get("step")
                if not isinstance(key, str) or key not in dispatched or key in self.memo:
                    raise DefinitionError(f"run {run_id!r} has an uncertain pause without a pending dispatch")
                uncertain[key] = e
        self.unknown = {k: e for k, e in dispatched.items() if k not in self.memo}
        pause = events[-1]
        for key, checkpoint in uncertain.items():
            recorded = self.resolutions.get(key)
            if checkpoint.get("reservation_id") and recorded == "retry":
                raise DefinitionError(f"run {run_id!r} has an invalid retry for an uncertain reservation")
            if recorded in UNKNOWN_CHOICES and not choices:
                continue
            if not choices or set(choices) != {key} or choices[key] not in UNKNOWN_CHOICES:
                return {**checkpoint, "run": run_id, "status": "paused", "at": key,
                        "error": checkpoint.get("error", "operation_completion_uncertain"),
                        "effect_uncertain": True}
            from .access import person
            if not person(self.ctx):
                raise Refusal("PERSON_CONFIRMS", "only a person can reconcile an uncertain operation")
            if checkpoint.get("reservation_id") and choices[key] == "retry":
                raise Refusal("PERSON_CONFIRMS", "reconcile this reservation through its accounting owner")
        decisions = []
        requests = pause.get("scope_requests") or []
        if pause.get("reason") == "scope_uncertain":
            key = pause.get("step")
            if not choices:
                return {**pause, "run": run_id, "status": "paused", "at": key}
            if not isinstance(key, str) or set(choices) != {key}:
                raise DefinitionError("an uncertain scope checkpoint accepts a decision for its exact paused step")
            from .access import person
            if not person(self.ctx) and not self.ctx.extras.get("_person_scope_resume"):
                raise Refusal("PERSON_CONFIRMS", "only a person can resolve an uncertain scope checkpoint")
            if choices[key] not in ("approve_once", "decline"):
                raise DefinitionError("an uncertain scope checkpoint expects approve_once or decline")
            self.scope_choice = (key, pause["scope_sha256"], choices[key])
            self.scope_uncertainty_resolution = dict(pause.get("reconciliation") or {})
            choices = None
        if pause.get("reason") == "scope_person" and choices:
            expected = {row["step"] for row in requests} if requests else {pause.get("step")}
            if set(choices) != expected:
                raise DefinitionError("a scope checkpoint only accepts a decision for its exact paused step or requested group")
            if requests:
                from .access import person
                if not person(self.ctx) and not self.ctx.extras.get("_person_scope_resume"):
                    raise Refusal("PERSON_CONFIRMS", "only a person can resolve a scope checkpoint")
                if any(option not in ("approve_once", "decline") for option in choices.values()):
                    raise DefinitionError("a scope checkpoint expects approve_once or decline")
                decisions.append({"type": "scope_batch_choices", "choices": [
                    {"key": row["step"], "scope_sha256": row["scope_sha256"], "option": choices[row["step"]]}
                    for row in requests], "by": "person"})
                choices = None
        for key, option in (choices or {}).items():
            pause = events[-1]
            if pause.get("reason") == "scope_person" and key == pause.get("step"):
                from .access import person
                if not person(self.ctx) and not self.ctx.extras.get("_person_scope_resume"):
                    raise Refusal("PERSON_CONFIRMS", "only a person can resolve a scope checkpoint")
                if option not in ("approve_once", "decline"):
                    raise DefinitionError("a scope checkpoint expects approve_once or decline")
                self.scope_choice = (key, pause["scope_sha256"], option)
                continue
            if key in self.unknown:
                if self.ctx.tier != "curate":
                    raise Refusal("PERSON_CONFIRMS", "only a person can resolve an uncertain action")
                if option not in UNKNOWN_CHOICES:
                    raise DefinitionError(f"{key} was sent but its result was never recorded: "
                                          f"choose one of {list(UNKNOWN_CHOICES)}")
                self.resolutions[key] = option
                decisions.append({"type": "resolved", "key": key, "option": option,
                                           "by": "person"})
                continue
            self.memo[f"route:{key}"] = option
            decisions.append({"type": "routed", "key": key, "option": option,
                                       "reason": "chosen by a person", "by": "person"})
        self._validate_replay_actions(decisions, manifest["components"])
        self.store.claim_resume(run_id, events, owner=owner,
                                replaces=previous_owner["token"] if previous_owner else None)
        for decision in decisions:
            self.store.append(run_id, decision)
        self.store.append(run_id, {"type": "resumed"})
        return self._execute(d, start["inputs"])

    # -- the engine ----------------------------------------------------------
    def _inputs(self, d: Definition, given: dict[str, Any]) -> dict[str, Any]:
        declared = d.data.get("inputs") or {}
        unknown = sorted(set(given) - set(declared))
        if unknown:
            raise DefinitionError(f"{d.name!r} has no input(s) {unknown}; inputs: "
                                  f"{sorted(declared)}")
        out = {}
        for name, spec in declared.items():
            if name in given:
                value = given[name]
            elif "default" in spec:
                value = spec["default"]
            else:
                what = str(d.data.get("purpose") or "").split(".")[0][:160]
                raise DefinitionError(
                    f"{d.name!r} needs input {name!r} ({spec.get('type', 'value')}). Pass it as inputs, "
                    f"for example run_pipeline(name={d.name!r}, inputs={{{name!r}: <{spec.get('type', 'value')}>}}); "
                    f"all inputs: {sorted(declared)}." + (f" It: {what}." if what else ""))
            if not isinstance(value, INPUT_TYPES[spec["type"]]):
                raise DefinitionError(f"input {name!r} should be {spec['type']}")
            out[name] = value
        return out

    def _execute(self, d: Definition, inputs: dict[str, Any]) -> dict[str, Any]:
        try:
            scope = self._steps(d, inputs, prefix="")
        except RunPaused as paused:
            self.store.append(self.run_id, {"type": "paused", "step": paused.step,
                                            **paused.detail})
            return {"run": self.run_id, "status": "paused", "at": paused.step,
                    "next": "configure a routing model and run_resume, or choose the route "
                            "by hand with run_resume(choices={...})", **paused.detail}
        except RunFailed as failed:
            undo = self._compensations(d, inputs)
            self.store.append(self.run_id, {"type": "failed", "step": failed.step,
                                            "result": failed.result,
                                            **({"compensations": undo} if undo else {})})
            return {"run": self.run_id, "status": "failed", "at": failed.step,
                    "result": failed.result,
                    **({"compensations": undo,
                        "next": "these steps finished before the failure and declare an undo; "
                                "a person decides whether to run each, newest first"}
                       if undo else {})}
        outputs = resolve(d.data.get("outputs") or {}, scope)
        report = {} if self.scope_policy is None else {"scope_decisions": [
            event for event in self.store.events(self.run_id) if event["type"] == "scope_decision"]}
        if d.data.get("handoff"):
            report["handoff"] = self._handoff(d, outputs, scope["steps"])
        self.store.append(self.run_id, {"type": "finished", "outputs": outputs, **report})
        return {"run": self.run_id, "status": "finished", "outputs": outputs, **report,
                "steps": {k: v for k, v in scope["steps"].items()}}

    def _handoff(self, definition: Definition, outputs: dict, steps: dict,
                 invocation: str = "") -> str:
        """Persist a bounded output manifest. Sources remain in their original stores."""
        from .manifests import compile_process
        from .work_context import Artifacts, canonical, sha

        manifest = compile_process(definition.name, self.definitions)
        references = set()
        witnesses = [value for key, value in sorted(self.source_witnesses.items())
                     if not invocation or key.startswith(invocation + "/")][:30]

        def capture(value, depth=0):
            if depth > 6:
                return
            if isinstance(value, str):
                if re.fullmatch(r"work:[0-9a-f]{64}|ref:[0-9a-f]{32}|work_[0-9a-f]{24}", value):
                    references.add(value)
            elif isinstance(value, dict):
                for child in value.values():
                    capture(child, depth + 1)
            elif isinstance(value, list):
                for child in value:
                    capture(child, depth + 1)

        capture(steps)
        capture(outputs)
        return Artifacts(self.ctx.vault).put({"kind": "process_handoff", "schema_version": 1,
            "run": self.run_id, "process": definition.name, "invocation": invocation,
            "manifest_digest": manifest["digest"], "definition_digest": definition.digest,
            "outputs_sha256": sha(canonical(outputs).encode("utf-8")), "outputs": sorted(outputs),
            "references": sorted(references), "revisioned_witnesses": witnesses})

    def _steps(self, d: Definition, inputs: dict[str, Any], prefix: str) -> dict[str, Any]:
        scope: dict[str, Any] = {"inputs": inputs, "steps": {}}
        for index, step in enumerate(d.data["steps"]):
            key = f"{prefix}{step['id']}"
            # depends_on: a step runs only once every dependency did what it was asked; one
            # that was skipped or failed (under on_error: continue) skips this step too.
            unmet = [dep for dep in step.get("depends_on") or []
                     if not dependency_met(scope["steps"].get(dep))]
            if unmet:
                scope["steps"][step["id"]] = {"skipped": True,
                                              "because": f"dependency {unmet[0]!r} did not succeed"}
                continue
            if step.get("each") is not None:
                # Inside `each`, `when` is judged per item: it filters the list.
                items = resolve(step["each"], scope)
                if not isinstance(items, list):
                    raise RunFailed(key, {"error": "failed", "detail": f"`each` of {key} is "
                                                                       f"not a list"})
                results = []
                for n, item in enumerate(items[:MAX_EACH]):
                    local = {**scope, "item": item}
                    if holds(step.get("when"), local):
                        results.append(self._one(step, local, f"{key}[{n}]"))
                # `count` is what succeeded (2026-11-19, WF-D2): under `on_error: continue` a
                # refused or failed item stays in `results`, and counting it reported
                # `read: 5` when none of the five was read.
                failed = [r for r in results if not succeeded(r)]
                scope["steps"][step["id"]] = {
                    "results": results, "count": len(results) - len(failed),
                    "attempted": len(results), "failed": len(failed),
                    "errors": [failure_reason(r) for r in failed][:20],
                    "considered": min(len(items), MAX_EACH),
                    "truncated": len(items) > MAX_EACH}
                continue
            if not holds(step.get("when"), scope):
                scope["steps"][step["id"]] = {"skipped": True}
                continue
            try:
                scope["steps"][step["id"]] = self._one(step, scope, key)
            except RunPaused as paused:
                if paused.detail.get("reason") == "scope_person" and "cap is exhausted" in paused.detail.get("detail", ""):
                    self._group_scope_requests(paused, d.data["steps"][index + 1:], scope, prefix)
                raise
        return scope

    def _group_scope_requests(self, paused, remaining, scope, prefix):
        """Group independently resolvable unconditional siblings; no speculative routes."""
        from .broker import ALWAYS_ASK
        from .manifests import action_facts, check, LAYER
        from .work_context import redact
        start = self.store.events(self.run_id)[0]
        root = self.definitions.get(start["name"])
        fields = ("action", "effect", "scope_sha256", "argument_preview", "argument_preview_truncated")
        rows = [{"step": paused.step, **{field: paused.detail[field] for field in fields}}]
        for step in remaining:
            action = step.get("action")
            key = f"{prefix}{step['id']}"
            if (not action or action in self.scope_policy["predicted"] or action in ALWAYS_ASK
                    or action == "work_create" or key in self.memo or step.get("depends_on")
                    or step.get("when") or step.get("each") is not None):
                continue
            facts = action_facts(action)
            if facts.get("tier") == "curate" or check({"actions": [{"at": key, **facts}],
                    "kind": root.kind, "layer": LAYER[root.kind]}, root.data["mandate"]):
                continue
            try:
                args = resolve(step.get("args") or {}, scope)
            except (KeyError, TypeError):
                continue
            spec = REGISTRY.get(action)
            proposal = {"step": key, "action": action, "arguments": args, "purpose": root.data["purpose"],
                        "mandate": root.data["mandate"], "manifest_digest": start["manifest_digest"], "effect": spec.effect}
            fingerprint = hashlib.sha256(json.dumps(proposal, sort_keys=True, default=str).encode()).hexdigest()
            redacted = redact(json.dumps(args, ensure_ascii=False, default=str))
            rows.append({"step": key, "action": action, "effect": spec.effect,
                         "scope_sha256": fingerprint, "argument_preview": redacted[:1000],
                         "argument_preview_truncated": len(redacted) > 1000})
        if len(rows) > 1:
            paused.detail["scope_requests"] = rows
            paused.detail["question"] = "Review each exact action separately; no future arguments are approved."
            paused.detail["next"] = "A person must approve or decline each listed action."

    def _one(self, step: dict[str, Any], scope: dict[str, Any], key: str) -> dict[str, Any]:
        if key in self.memo:
            return self.memo[key]
        # A surface may cancel a queued action between steps; the run pauses,
        # so what finished stays finished and it can be resumed.
        cancel = self.ctx.extras.get("cancel")
        if cancel is not None and cancel.is_set():
            raise RunPaused(key, {"reason": "cancelled by a person"})
        progress = self.ctx.extras.get("progress")
        if progress is not None:
            progress({"run": self.run_id, "step": key})
        if "action" in step:
            try:
                args = resolve(step.get("args") or {}, scope)
            except KeyError as exc:
                raise RunFailed(key, {"error": "failed", "detail": str(exc)}) from exc
            spec = REGISTRY.get(step["action"]) if step["action"] in REGISTRY else None
            action_context = self.ctx
            work_invocation = step["action"] == "work_create" and "request_key" not in args
            if work_invocation:
                from dataclasses import replace
                origin = {"run": self.run_id, "step": key}
                request = hashlib.sha256(json.dumps(origin, sort_keys=True).encode()).hexdigest()
                args["request_key"] = "process:" + request
                action_context = replace(self.ctx, extras={**self.ctx.extras, "work_process_origin": origin})
            retry = None
            if key in self.unknown:
                choice = self.resolutions.get(key)
                if choice == "applied":
                    result = {"outcome_unknown": True, "recorded_as": "applied", "by": "person"}
                    self._record(key, step["action"], result)
                    return result
                safe_retry = ("work_request" if work_invocation else
                              "read" if spec is not None and spec.effect == "read" else None)
                if safe_retry is None and choice != "retry":
                    raise RunPaused(key, {
                        "reason": "outcome_unknown",
                        "detail": f"{step['action']} was sent but its result was never "
                                  f"recorded, so it may or may not have taken effect",
                        "action": step["action"], "options": list(UNKNOWN_CHOICES),
                        "next": f"a person checks, then run_resume(choices={{{key!r}: 'retry'}}) "
                                f"to send it again or {{{key!r}: 'applied'}} to record it as done"})
                retry = safe_retry if choice != "retry" else None
                self.unknown.pop(key)
            if self.scope_policy is not None and step["action"] not in self.scope_policy["predicted"]:
                action_context = self._scope_gate(key, step["action"], args, action_context)
            # Durable before the effect, so a stop part way is never mistaken
            # for a step that did not start.
            self.store.append(self.run_id, {
                "type": "dispatch", "key": key, "action": step["action"],
                "effect": spec.effect if spec else "",
                "idempotent": work_invocation or bool(spec and spec.idempotent),
                **({"retry": retry} if retry else {})})
            result = REGISTRY.call(step["action"], args, action_context)
            if result.get("effect_uncertain") is True:
                # Keep the durable dispatch unresolved. An ordinary step failure
                # could trigger compensation or on_error=continue before reconciliation.
                raise RunPaused(key, {"reason": "outcome_unknown",
                                      "effect_uncertain": True,
                                      "operation_id": result.get("operation_id"),
                                      **({field: result[field] for field in ("error", "reservation_id", "transition")
                                          if field in result} if result.get("reservation_id") else {}),
                                      "options": ["applied"] if result.get("reservation_id") else list(UNKNOWN_CHOICES),
                                      "next": "Verify the recorded operation before choosing applied or retry."})
            why = unaccepted(step.get("acceptance_criteria"), result) if "error" not in result else ""
            if why:
                # The action ran; its result did not meet the step's criteria. The run records
                # what happened (so it is never mistaken for an unknown outcome) and treats the
                # step as failed.
                result = {"error": "not_accepted", "detail": why, "result": _summary(result)}
                self._record(key, step["action"], result)
                if step.get("on_error") != "continue":
                    raise RunFailed(key, result)
                return self.memo[key]
            if "error" in result and step.get("on_error") != "continue":
                self.store.append(self.run_id, {"type": "step", "key": key,
                                                "action": step["action"], "ok": False})
                raise RunFailed(key, result)
            self._record(key, step["action"], result, args=args)
            return result
        if "workflow" in step:
            return self._workflow(step["workflow"], step.get("args") or {}, scope, key)
        return self._route(step["route"], scope, key)

    def _scope_gate(self, key: str, action: str, args: dict, ctx: Context) -> Context:
        from dataclasses import replace
        from .broker import ALWAYS_ASK
        from .manifests import action_facts, check, LAYER
        from .tickets import lock_for
        from .work_context import redact
        from . import process_scope

        events = self.store.events(self.run_id)
        start = events[0]
        root = self.definitions.get(start["name"])
        facts = action_facts(action)
        if check({"actions": [{"at": key, **facts}], "kind": root.kind, "layer": LAYER[root.kind]}, root.data["mandate"]):
            raise RunFailed(key, {"error": "outside_mandate", "detail": "An Oracle cannot expand the parent mandate."})
        if action in ALWAYS_ASK or facts.get("tier") == "curate":
            return ctx  # The ordinary person-only or always-ask action guard remains in force.
        spec = REGISTRY.get(action)
        broker = ctx.extras.get("broker")
        if broker is not None and (broker.mode == "plan" or broker.settings.get(action) == "deny"):
            raise RunFailed(key, {"error": "permission_denied", "detail": "The active permission control refused this step."})
        proposal = {"step": key, "action": action, "arguments": args, "purpose": root.data["purpose"],
                    "mandate": root.data["mandate"], "manifest_digest": start["manifest_digest"],
                    "effect": spec.effect}
        fingerprint = hashlib.sha256(json.dumps(proposal, sort_keys=True, default=str).encode()).hexdigest()
        identity = {"key": key, "action": action, "scope_sha256": fingerprint}
        batch_choice = None
        for event in reversed(events):
            if event.get("type") == "scope_decision" and event.get("key") == key and event.get("scope_sha256") == fingerprint:
                break
            if event.get("type") == "scope_batch_choices":
                batch_choice = next((row["option"] for row in event.get("choices", [])
                                     if row.get("key") == key and row.get("scope_sha256") == fingerprint), None)
                if batch_choice:
                    break
        if batch_choice or (self.scope_choice and self.scope_choice[:2] == (key, fingerprint)):
            choice = batch_choice or self.scope_choice[2]
            self.scope_choice = None
            outcome = {"decision": "allow" if choice == "approve_once" else "decline", "model": "person"}
            decision = {"type": "scope_decision", **identity, **outcome}
            if self.scope_uncertainty_resolution is not None:
                decision["resolves_uncertainty"] = self.scope_uncertainty_resolution
                self.scope_uncertainty_resolution = None
            self.store.append(self.run_id, decision)
            if choice == "decline":
                raise RunFailed(key, {"error": "scope_declined", "detail": "The person declined the exact action."})
        else:
            with lock_for(self.store.path(self.run_id)):
                attempts = [event for event in self.store.events(self.run_id) if event["type"] == "scope_dispatched"]
                if any(row.get("scope_sha256") == fingerprint for row in attempts):
                    outcome = {"decision": "person", "reason": "A previous adjudication for this action cannot be reused."}
                elif len(attempts) >= self.scope_policy["max_calls"]:
                    outcome = {"decision": "person", "reason": "The run's dynamic adjudication cap is exhausted."}
                else:
                    outcome = None
                    self.store.append(self.run_id, {"type": "scope_dispatched", **identity})
            if outcome is None:
                try:
                    outcome = process_scope.judge(ctx, root.name, self.run_id,
                        f"{self.run_id}:scope:{fingerprint}", proposal,
                        expected_commission=start.get("scope_commission", ""))
                except Exception as exc:
                    from .effect_uncertainty import effect_uncertainty

                    reconciliation = effect_uncertainty(exc)
                    if reconciliation is not None:
                        raise RunPaused(key, {
                            "reason": "scope_uncertain", "action": action, "effect": spec.effect,
                            "scope_sha256": fingerprint, "effect_uncertain": True,
                            "error": reconciliation.get("error", "operation_completion_uncertain"),
                            "reconciliation": reconciliation,
                            "options": ["approve_once", "decline"],
                            "next": "The Oracle outcome is uncertain and will not be retried. A person must approve or decline this exact action.",
                        }) from exc
                    outcome = {"decision": "person", "reason": f"Metered Oracle unavailable ({type(exc).__name__})."}
                self.store.append(self.run_id, {"type": "scope_decision", **identity, **outcome})
        if outcome["decision"] != "allow":
            detail = outcome.get("reason", "The action needs the person's decision.")
            redacted_arguments = redact(json.dumps(args, ensure_ascii=False, default=str))
            preview = redacted_arguments[:1000]
            truncated = len(redacted_arguments) > len(preview)
            disclosure = " (preview truncated)" if truncated else ""
            raise RunPaused(key, {"reason": "scope_person", "scope_sha256": fingerprint,
                                  "action": action, "effect": spec.effect, "argument_preview": preview,
                                  "argument_preview_truncated": truncated,
                                  "detail": detail,
                                  "question": f"Approve {action} ({spec.effect}) with {preview}{disclosure}? "
                                              f"Proposal SHA-256: {fingerprint}. {detail}",
                                  "options": ["approve_once", "decline"],
                                  "next": "A person can approve or decline this exact step."})
        return replace(ctx, extras={**ctx.extras,
                       "workflow_grant": {"label": "exact process scope decision", "tools": [action]}})

    def _compensations(self, d: Definition, inputs: dict[str, Any]) -> list[dict[str, Any]]:
        """The declared undo of each top-level step that finished, newest first, resolved
        against what the run recorded. Shown on failure; the runner never runs one itself."""
        scope = {"inputs": inputs, "steps": {s["id"]: self.memo[s["id"]]
                                             for s in d.data["steps"] if s["id"] in self.memo}}
        out = []
        for step in reversed(d.data["steps"]):
            undo = step.get("compensation")
            done = self.memo.get(step["id"])
            if not undo or done is None or not succeeded(done):
                continue
            try:
                out.append({"step": step["id"], "action": undo["action"],
                            "args": resolve(undo.get("args") or {}, scope)})
            except KeyError as exc:
                out.append({"step": step["id"], "action": undo["action"],
                            "unresolved": str(exc)})
        return out

    def _workflow(self, name: str, args: dict[str, Any], scope: dict[str, Any],
                  key: str) -> dict[str, Any]:
        target = self.definitions.get(name)          # the pinned text, never today's name
        values = self._inputs(target, resolve(args, scope))
        inner = self._steps(target, values, prefix=f"{key}/")
        result = {"status": "finished", "results": inner["steps"],
                  "outputs": resolve(target.data.get("outputs") or {}, inner)}
        if target.data.get("handoff"):
            result["handoff"] = self._handoff(target, result["outputs"], inner["steps"], key)
        self._record(key, f"workflow:{name}", result)
        return result

    def _route(self, route: dict[str, Any], scope: dict[str, Any], key: str) -> dict[str, Any]:
        items = [None]
        if route.get("each") is not None:
            items = resolve(route["each"], scope)
            if not isinstance(items, list):
                raise RunFailed(key, {"error": "failed", "detail": "route `each` is not a list"})
        results = []
        for n, item in enumerate(items[:MAX_EACH]):
            item_key = f"{key}[{n}]" if route.get("each") is not None else key
            local = {**scope, "item": item} if item is not None else scope
            option = self._decide(route, local, item, item_key)
            spec = route["options"][option]
            if spec.get("end"):
                results.append({"chosen": option})
                continue
            outcome = self._workflow(spec["workflow"], spec.get("args") or {}, local,
                                     f"{item_key}->{option}")
            results.append({"chosen": option, **outcome})
        return {"results": results, "chosen": [r["chosen"] for r in results]}

    def _decide(self, route: dict[str, Any], scope: dict[str, Any], item: Any,
                key: str) -> str:
        if f"route:{key}" in self.memo:
            return self.memo[f"route:{key}"]
        options = route["options"]
        if route["decide"] == "declared":
            chosen = next((name for name, spec in options.items()
                           if "when" in spec and holds(spec["when"], scope)),
                          route.get("otherwise"))
            if chosen is None:
                raise RunFailed(key, {"error": "failed", "detail": "no declared route matched "
                                                                   "and there is no otherwise"})
            self.store.append(self.run_id, {"type": "routed", "key": key, "option": chosen,
                                            "by": "declaration"})
            self.memo[f"route:{key}"] = chosen
            return chosen
        if key in self.pending_routes:
            raise RunPaused(key, {"reason": "routing_outcome_unknown",
                                 "options": sorted(options),
                                 "next": "Choose the route explicitly to avoid repeating possible model dispatch."})
        route_may_dispatch = not isinstance(self.router, Router) or self.router.endpoint is not None
        if route_may_dispatch:
            self.store.append(self.run_id, {"type": "route_dispatched", "key": key})
        try:
            chosen, reason, model = self.router.choose(
                str(route["question"]),
                {name: str(spec["when_to_choose"]) for name, spec in options.items()},
                item if item is not None else scope.get("steps"))
        except LookupError as exc:
            raise RunPaused(key, {"reason": str(exc), "question": route["question"],
                                  "options": sorted(options),
                                  "item": unframed(item)}) from exc
        self.store.append(self.run_id, {"type": "routed", "key": key, "option": chosen,
                                        "reason": reason, "by": model or "model"})
        self.memo[f"route:{key}"] = chosen
        return chosen

    def _restore_source_result(self, event: dict) -> dict:
        from .result_handles import durable_text
        from dataclasses import replace

        name = event["action"]
        if name not in {"read_file", "read_project", "read_source_file", "get_note"}:
            raise DefinitionError("unsupported process source re-entry")
        context = replace(self.ctx, extras={**self.ctx.extras, "reference_rehydration": name})
        result = REGISTRY.call(name, event["source_reentry"]["args"], context)
        digest = hashlib.sha256(durable_text(result).encode("utf-8")).hexdigest()
        if "error" in result or digest != event["source_reentry"]["sha256"]:
            raise DefinitionError(f"the source delivered at {event['key']} has changed or cannot be re-entered now")
        return result

    def _record(self, key: str, action: str, result: dict[str, Any], *, args: dict | None = None) -> None:
        summary = _summary(result)
        self.memo[key] = result
        record = {"type": "done", "key": key, "action": action, "result": summary}
        if (summary is not result and args is not None and "error" not in result
                and action in {"read_file", "read_project", "read_source_file", "get_note"}):
            from .result_handles import durable_text

            record["source_reentry"] = {"args": args,
                "sha256": hashlib.sha256(durable_text(result).encode("utf-8")).hexdigest()}
        if action in {"read_project", "read_source_file"} and "error" not in result:
            locator = result.get("path")
            revision = result.get("revision")
            digest = result.get("original_sha256") or result.get("sha256")
            if (all(isinstance(value, str) and value for value in (locator, revision, digest))
                    and re.fullmatch(r"[a-f0-9]{64}", digest)):
                witness = {"step": key, "action": action, "locator": locator,
                           "revision": revision, "source_sha256": digest}
                self.source_witnesses[key] = witness
                record["source_witness"] = witness
        self.store.append(self.run_id, record)
