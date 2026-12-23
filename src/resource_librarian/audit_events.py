"""The audited-session event vocabulary (HARNESS-02).

An audited session keeps its requirements, contracts, evidence and verifier
results as typed Session events, appended through the Core writer like every
other session event; this module is their rule book, not a second store. Each
event is checked against the state folded from the events before it, so a
history either replays to the same state or is reported invalid - never
silently trusted. Questions reuse the Session's own `question`/`answer`
events.

The epoch is what makes evidence go stale. A person revising a requirement,
a revised contract and an edit made outside the Core each advance it, and a
verifier result or a closure counts only at the epoch it was made in.

**Every mutation route stales (REMED-03).** The watcher reports edits made
outside the Core while it runs. A Core write by another session, or an edit
made while the app was closed, is caught by fingerprint instead: each result
records the files it read (`inputs`), each artifact its fingerprint, and
`drift` compares them with the files now. The Core appends what differs as
`external_edit` (source `core_check`) before any closure or acceptance is
recorded, on resume and at startup, so the same epoch rule applies.

**Legacy histories (REMED-03, C1).** A history written before reductions
named their contract (a9be71b, 2026-10-30) has `verified` reductions without
one. Replayed, it is read as legacy, not as corrupt: preserved byte for byte,
folded up to that point for review, never current evidence, and closed to
further audit events.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from . import closure
from .rules import Refusal


AUDIT_EVENTS = frozenset({"requirement", "contract", "artifact", "fact", "verifier_result",
                          "reduction", "external_edit",
                          # HARNESS-07: the protected-target snapshot and its Tier A audit
                          "snapshot", "target_audit"})

CLOSURES = ("authoritative", "partial", "human_judgment")
STRENGTHS = ("exact", "bounded", "advisory")
RESULTS = ("pass", "fail", "unavailable", "inconclusive")
FACT_BASES = ("observed", "inferred", "model", "refuted")
STATUSES = ("open", "partial", "verified", "human_accepted", "blocked", "failed")
EDIT_SOURCES = ("watcher", "core_check")
INTEGRITY = ("clean", "suspect", "violation")
# Operations that can change the vault: a contract using any of them completes
# only after a clean protected-target audit (HARNESS-07).
MUTATING = frozenset({"stage", "write", "promote", "execute", "route", "publish"})


@dataclass
class AuditState:
    epoch: int = 0
    requirements: dict[str, dict[str, Any]] = field(default_factory=dict)
    contracts: dict[str, dict[str, Any]] = field(default_factory=dict)
    artifacts: dict[str, dict[str, Any]] = field(default_factory=dict)
    facts: dict[str, dict[str, Any]] = field(default_factory=dict)
    results: dict[str, dict[str, Any]] = field(default_factory=dict)
    reductions: list[dict[str, Any]] = field(default_factory=list)
    external_edits: list[dict[str, Any]] = field(default_factory=list)
    snapshots: dict[str, dict[str, Any]] = field(default_factory=dict)
    target_audits: dict[str, dict[str, Any]] = field(default_factory=dict)
    current_contract: str = ""   # the contract most recently admitted (HARNESS-03 rounds)
    # Set when replay met an event the rules refuse. The history is then
    # reported, never trusted, and no further audit event is accepted.
    invalid: str = ""
    # Set when replay met an event in a format this build no longer writes:
    # read for review, never current evidence, closed like an invalid one.
    legacy: str = ""

    @property
    def used(self) -> bool:
        return bool(self.requirements or self.external_edits or self.halted)

    @property
    def halted(self) -> str:
        """Why this history accepts no further audit event, or ''."""
        return self.invalid or self.legacy

    def watched_paths(self) -> set[str]:
        """Every vault path this session read or targets: what an outside edit stales."""
        paths = {a["path"] for a in self.artifacts.values()}
        for contract in self.contracts.values():
            paths.update(contract["read"])
            paths.update(contract["write"])
        return paths

    def requirement_status(self, requirement_id: str) -> str:
        """A closure made at an older epoch is `stale`, whatever it was."""
        req = self.requirements[requirement_id]
        if req["status"] in ("verified", "human_accepted") and req["status_epoch"] < self.epoch:
            return "stale"
        return req["status"]


def closure_module_base(verifier: Any) -> str:
    return closure.base_id(str(verifier))


# Module-level: inside the rules a local named `closure` holds the closure class.
_VERIFIER_IDS = frozenset(closure.VERIFIERS)
_binding = closure.binding


def _refuse(message: str, **details: Any) -> Refusal:
    return Refusal("AUDIT_EVENT_INVALID", message, {"details": details} if details else None)


def _text(event: dict[str, Any], key: str) -> str:
    value = event.get(key)
    if not isinstance(value, str) or not value.strip():
        raise _refuse(f"{event.get('type')} needs a non-empty {key}")
    return value.strip()


def _choice(event: dict[str, Any], key: str, allowed: tuple[str, ...]) -> str:
    value = event.get(key)
    if value not in allowed:
        raise _refuse(f"{event.get('type')} {key} must be one of {list(allowed)}, not {value!r}")
    return value


def _rel_path(value: Any) -> str:
    """A vault-relative path in POSIX form; never absolute and never climbing out."""
    if not isinstance(value, str) or not value.strip():
        raise _refuse("a path must be a non-empty string")
    path = value.strip().replace("\\", "/")
    if path.startswith("/") or (len(path) > 1 and path[1] == ":") or ".." in path.split("/"):
        raise _refuse(f"path {value!r} must be vault-relative")
    return path


def _id_list(event: dict[str, Any], key: str, known: dict[str, Any], what: str) -> list[str]:
    values = event.get(key) or []
    if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
        raise _refuse(f"{event.get('type')} {key} must be a list of ids")
    for value in values:
        if value not in known:
            raise _refuse(f"{event.get('type')} names unknown {what} {value!r}",
                          kind="unknown_id", what=what, given=value, known=sorted(known)[:50])
    return list(values)


def _epoch(state: AuditState, event: dict[str, Any]) -> int:
    """Results and closures are made against the current state, never an older one."""
    epoch = event.get("epoch")
    if epoch != state.epoch:
        raise _refuse(f"{event.get('type')} was made at epoch {epoch!r}, but the session is at "
                      f"epoch {state.epoch}: recheck against the current state",
                      kind="stale_epoch", given=epoch, current=state.epoch)
    return state.epoch


def _revision(state_table: dict[str, dict[str, Any]], event: dict[str, Any]) -> int:
    ident = _text(event, "id")
    revision = event.get("revision", 1)
    expected = state_table[ident]["revision"] + 1 if ident in state_table else 1
    if revision != expected:
        raise _refuse(f"{event['type']} {ident} revision must be {expected}, not {revision!r}",
                      kind="revision", given=revision, expected=expected)
    return revision


def _new_id(table: dict[str, Any], event: dict[str, Any]) -> str:
    ident = _text(event, "id")
    if ident in table:
        raise _refuse(f"{event['type']} {ident} already exists; record a new id")
    return ident


# ------------------------------------------------------------------ the rules

def _requirement(state: AuditState, event: dict[str, Any]) -> None:
    revision = _revision(state.requirements, event)
    # A model may suggest a scope; only a person's action makes it operative.
    if event.get("by") != "person":
        raise _refuse("a requirement is set or revised only by the person (by='person')")
    closure = _choice(event, "closure", CLOSURES)
    predicates = event.get("predicates") or []
    if not isinstance(predicates, list) or not all(isinstance(p, str) and p.strip()
                                                   for p in predicates):
        raise _refuse("requirement predicates must be a list of non-empty strings")
    if closure == "authoritative" and not predicates:
        raise _refuse("an authoritative requirement needs at least one acceptance predicate")
    text = _text(event, "text")
    # The person may name the verifier for each predicate (G5 pilot 4): a
    # contract must then plan exactly that one, so a predicate is never closed
    # by a check that does not establish it.
    named = event.get("verifiers") or {}
    if not isinstance(named, dict) or any(p not in predicates for p in named):
        raise _refuse("requirement verifiers map one of its own predicates to a verifier id")
    bound = {p: _binding(v) for p, v in named.items()}
    unknown = [b["verifier"] for b in bound.values() if b["verifier"] not in _VERIFIER_IDS]
    if unknown:
        raise _refuse(f"unknown verifier(s) {unknown}; registered: {sorted(_VERIFIER_IDS)}")
    if revision > 1:
        state.epoch += 1
    # REMED-06: a stable id per predicate (`p1`, `p2`, ...), kept across
    # revisions: a predicate keeps its id, a new one takes the next.
    ids = dict((state.requirements.get(event["id"]) or {}).get("ids") or {})
    for predicate in predicates:
        if predicate not in ids:
            ids[predicate] = f"p{len(ids) + 1}"
    state.requirements[event["id"]] = {
        "text": text, "closure": closure, "predicates": list(predicates),
        "verifiers": bound, "ids": ids,
        "revision": revision, "status": "open", "status_epoch": state.epoch}


def _contract(state: AuditState, event: dict[str, Any]) -> None:
    revision = _revision(state.contracts, event)
    requirements = _id_list(event, "requirements", state.requirements, "requirement")
    if not requirements:
        raise _refuse("a contract addresses at least one requirement")
    targets = event.get("targets") or {}
    if not isinstance(targets, dict):
        raise _refuse("contract targets must be {'read': [...], 'write': [...]}")
    read = [_rel_path(p) for p in targets.get("read") or []]
    write = [_rel_path(p) for p in targets.get("write") or []]
    role = _text(event, "role")
    operations = event.get("operations") or list(closure.DEFAULT_OPERATIONS)
    if not isinstance(operations, list) or any(o not in closure.OPERATIONS for o in operations):
        raise _refuse(f"contract operations must be a list from {list(closure.OPERATIONS)}, "
                      "for example [\"read\", \"stage\"]", kind="unknown_operation",
                      given=operations, allowed=list(closure.OPERATIONS))
    # HARNESS-05: a plan that could not close an authoritative requirement is
    # refused here, before anything runs.
    plan = closure.check_plan(state.requirements, requirements, event.get("verifiers"))
    _epoch(state, event)
    if revision > 1:
        state.epoch += 1
    state.contracts[event["id"]] = {"requirements": requirements, "read": read, "write": write,
                                    "role": role, "revision": revision,
                                    "admitted_epoch": state.epoch,
                                    "operations": list(operations), "verifiers": plan}
    state.current_contract = event["id"]


def _artifact(state: AuditState, event: dict[str, Any]) -> None:
    ident = _new_id(state.artifacts, event)
    contract = event.get("contract", "")
    if contract and contract not in state.contracts:
        raise _refuse(f"artifact names unknown contract {contract!r}")
    path, fingerprint = _rel_path(event.get("path")), _text(event, "fingerprint")
    # Replacing a recorded artifact with different content changes what every
    # earlier result and acceptance was about: they all go stale
    # (a later contract once overwrote a verified draft unnoticed).
    if any(a["path"] == path and a["fingerprint"] != fingerprint
           for a in state.artifacts.values()):
        state.epoch += 1
    state.artifacts[ident] = {"path": path, "fingerprint": fingerprint, "contract": contract,
                              "epoch": state.epoch}


def _fact(state: AuditState, event: dict[str, Any]) -> None:
    ident = _new_id(state.facts, event)
    artifacts = _id_list(event, "artifacts", state.artifacts, "artifact")
    # A model's assertion is recorded as such; it is not an observed fact.
    state.facts[ident] = {"assertion": _text(event, "assertion"),
                          "basis": _choice(event, "basis", FACT_BASES), "artifacts": artifacts}


def _verifier_result(state: AuditState, event: dict[str, Any]) -> None:
    ident = _new_id(state.results, event)
    requirement = _text(event, "requirement")
    if requirement not in state.requirements:
        raise _refuse(f"verifier_result names unknown requirement {requirement!r}")
    contract = _text(event, "contract")
    if contract not in state.contracts:
        raise _refuse(f"verifier_result names unknown contract {contract!r}")
    if requirement not in state.contracts[contract]["requirements"]:
        raise _refuse(f"contract {contract} does not address requirement {requirement}")
    if event.get("contract_revision") != state.contracts[contract]["revision"]:
        raise _refuse(f"verifier_result checked contract {contract} revision "
                      f"{event.get('contract_revision')!r}, not its current one")
    predicate = _text(event, "predicate")
    if predicate not in state.requirements[requirement]["predicates"]:
        raise _refuse(f"predicate {predicate!r} is not one of requirement {requirement}'s")
    strength = _choice(event, "strength", STRENGTHS)
    verifier = _text(event, "verifier")
    closure.check_result(verifier, strength,
                         state.contracts[contract]["verifiers"].get(f"{requirement}: {predicate}"))
    state.results[ident] = {
        "requirement": requirement, "contract": contract, "predicate": predicate,
        "verifier": verifier, "strength": strength,
        "revision": state.contracts[contract]["revision"],
        "outcome": _choice(event, "outcome", RESULTS),
        "artifacts": _id_list(event, "artifacts", state.artifacts, "artifact"),
        "epoch": _epoch(state, event),
        # HARNESS-06: the exact predicate instance the check established
        # ("the quote is present in evidence <id> at offset N"), never more.
        "statement": str(event.get("statement", ""))[:600],
        # What the check was given, so an auditor can re-check it independently.
        "params": _params(event.get("params")),
        # REMED-03: the files it read, by fingerprint; a change to one stales it.
        "inputs": _inputs(event.get("inputs"))}


def _inputs(value: Any) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict) or not all(isinstance(v, str) for v in value.values()):
        raise _refuse("verifier_result inputs map each file it read to its fingerprint")
    return {_rel_path(k): v for k, v in list(value.items())[:20]}


def _params(value: Any) -> dict[str, Any]:
    """A verifier's parameters as recorded: plain values, bounded in size."""
    if not isinstance(value, dict):
        return {}
    out = {}
    for key, item in list(value.items())[:12]:
        if isinstance(item, (str, int, float, bool)) or item is None:
            out[str(key)[:60]] = item if not isinstance(item, str) else item[:2000]
        elif isinstance(item, list):
            out[str(key)[:60]] = [str(x)[:200] for x in item[:50]]
    return out


def _latest_result(state: AuditState, requirement: str, predicate: str,
                   contract: str = "") -> tuple[str, dict] | None:
    """The newest result for one predicate at the current epoch; an older pass never
    hides a newer failure. With `contract`, only that contract's results at its
    current revision count: another contract's check is not this one's."""
    found = None
    for ident, result in state.results.items():  # insertion order is append order
        if (result["requirement"], result["predicate"]) != (requirement, predicate):
            continue
        if result["epoch"] != state.epoch:
            continue
        if contract and (result["contract"] != contract
                         or result.get("revision") != state.contracts[contract]["revision"]):
            continue
        found = (ident, result)
    return found


def _reduction(state: AuditState, event: dict[str, Any]) -> None:
    requirement = _text(event, "requirement")
    if requirement not in state.requirements:
        raise _refuse(f"reduction names unknown requirement {requirement!r}")
    req = state.requirements[requirement]
    status = _choice(event, "status", STATUSES)
    cited = _id_list(event, "results", state.results, "verifier_result")
    if any(state.results[r]["requirement"] != requirement for r in cited):
        raise _refuse("a reduction cites only results for its own requirement")
    by = _choice(event, "by", ("core", "person"))
    epoch = _epoch(state, event)
    contract = str(event.get("contract") or "")
    if contract and contract not in state.contracts:
        raise _refuse(f"reduction names unknown contract {contract!r}")
    if status == "verified":
        if req["closure"] != "authoritative":
            raise _refuse(f"requirement {requirement} has {req['closure']} closure; only an "
                          "authoritative requirement can be verified")
        if by != "core":
            raise _refuse("verified is reached by Core reduction over verifier results, "
                          "not declared by a person or model")
        if not contract or requirement not in state.contracts[contract]["requirements"]:
            raise _refuse("verified names the contract whose results it reduces, and that "
                          "contract addresses the requirement")
        for predicate in req["predicates"]:
            latest = _latest_result(state, requirement, predicate, contract)
            if latest is None:
                raise _refuse(f"predicate {predicate!r} has no result at the current epoch")
            ident, result = latest
            if result["outcome"] != "pass" or result["strength"] not in ("exact", "bounded"):
                raise _refuse(f"predicate {predicate!r}'s latest result is {result['outcome']} "
                              f"({result['strength']}); verified needs an exact or bounded pass")
            if ident not in cited:
                raise _refuse(f"verified must cite predicate {predicate!r}'s latest result {ident}")
            loose = closure.unbound_subject(
                result["verifier"], (req.get("verifiers") or {}).get(predicate, {}).get(
                    "params", {}), result.get("params") or {})
            if loose:
                raise _refuse(f"predicate {predicate!r} passed on a subject the person did not "
                              f"bind ({', '.join(loose)}): it can be partial, not verified")
            if not named_by_person(req, predicate, result["verifier"]):
                raise _refuse(f"predicate {predicate!r} has no verifier the person named for "
                              "it: no check is known to establish it, so it can be partial or "
                              "the person's judgment, not verified")
        # HARNESS-07: a mutating contract's results count only after a clean
        # audit of its protected targets at this epoch.
        for contract in sorted({state.results[r]["contract"] for r in cited}):
            integrity = contract_integrity(state, contract)
            if integrity not in ("clean", "not_required"):
                raise _refuse(f"contract {contract} changes the vault and its protected-target "
                              f"audit is {integrity}; verified needs it clean")
    if status == "human_accepted":
        if by != "person":
            raise _refuse("human_accepted is recorded only from the person's action")
        artifact = event.get("artifact")
        if artifact not in state.artifacts:
            raise _refuse("human_accepted names the exact artifact revision accepted")
    rejected = event.get("rejected", "")
    if rejected and (by != "person" or rejected not in state.artifacts):
        raise _refuse("rejected names an artifact, and only the person rejects one")
    req["status"], req["status_epoch"] = status, epoch
    state.reductions.append({"requirement": requirement, "status": status, "results": cited,
                             "by": by, "epoch": epoch, "contract": contract,
                             **({"artifact": event["artifact"]} if event.get("artifact") else {}),
                             **({"rejected": rejected} if rejected else {}),
                             **({"reason": str(event["reason"])[:300]}
                                if event.get("reason") else {})})


def named_by_person(req: dict[str, Any], predicate: str, verifier: str) -> bool:
    """Whether the person named this verifier for this predicate (REMED-03, R2).

    Only the person can say a check establishes what a predicate means: a
    model's plan can check something, but "the figure matches the source" is
    not established by a staging check it chose. Without the person's naming,
    a predicate stays partial or goes to their judgment."""
    named = (req.get("verifiers") or {}).get(predicate)
    return bool(named) and closure.base_id(verifier) == named["verifier"]


def _external_edit(state: AuditState, event: dict[str, Any]) -> None:
    path = _rel_path(event.get("path"))
    source = _choice(event, "source", EDIT_SOURCES)
    fingerprint = event.get("fingerprint", "")
    if not isinstance(fingerprint, str):
        raise _refuse("external_edit fingerprint must be a string ('' for a deletion)")
    state.epoch += 1
    state.external_edits.append({"path": path, "fingerprint": fingerprint, "source": source,
                                 "epoch": state.epoch})


def _current_contract(state: AuditState, event: dict[str, Any]) -> str:
    contract = _text(event, "contract")
    if contract not in state.contracts:
        raise _refuse(f"{event['type']} names unknown contract {contract!r}")
    if event.get("contract_revision") != state.contracts[contract]["revision"]:
        raise _refuse(f"{event['type']} is for contract {contract} revision "
                      f"{event.get('contract_revision')!r}, not its current one")
    return contract


def _snapshot(state: AuditState, event: dict[str, Any]) -> None:
    ident = _new_id(state.snapshots, event)
    contract = _current_contract(state, event)
    targets = event.get("targets")
    if not isinstance(targets, dict) or not all(isinstance(v, str) for v in targets.values()):
        raise _refuse("a snapshot maps each protected path to its fingerprint")
    revision = state.contracts[contract]["revision"]
    if any(s["contract"] == contract and s["revision"] == revision
           for s in state.snapshots.values()):
        raise _refuse(f"contract {contract} revision {revision} already has its "
                      "pre-mutation snapshot")
    state.snapshots[ident] = {"contract": contract, "revision": revision,
                              "targets": {_rel_path(k): v for k, v in targets.items()},
                              "epoch": _epoch(state, event)}


def _target_audit(state: AuditState, event: dict[str, Any]) -> None:
    ident = _new_id(state.target_audits, event)
    contract = _current_contract(state, event)
    snapshot = _text(event, "snapshot")
    if state.snapshots.get(snapshot, {}).get("contract") != contract:
        raise _refuse(f"target_audit compares against snapshot {snapshot!r}, which is not "
                      f"contract {contract}'s")
    changed = event.get("changed") or []
    if not isinstance(changed, list):
        raise _refuse("changed lists the protected paths that differ")
    state.target_audits[ident] = {
        "contract": contract, "revision": state.contracts[contract]["revision"],
        "snapshot": snapshot, "integrity": _choice(event, "integrity", INTEGRITY),
        "changed": [str(c) for c in changed][:50],
        "findings": [str(f)[:300] for f in event.get("findings") or []][:20],
        "epoch": _epoch(state, event)}


def mutating(state: AuditState, contract_id: str) -> bool:
    return bool(MUTATING.intersection(state.contracts[contract_id]["operations"]))


def contract_integrity(state: AuditState, contract_id: str) -> str:
    """clean, suspect or violation from the latest target audit of the contract's
    current revision at this epoch; `not_audited` without one; `not_required`
    for a contract that cannot change the vault."""
    contract = state.contracts[contract_id]
    if not mutating(state, contract_id):
        return "not_required"
    latest = [a for a in state.target_audits.values()
              if a["contract"] == contract_id and a["revision"] == contract["revision"]
              and a["epoch"] == state.epoch]
    return latest[-1]["integrity"] if latest else "not_audited"


_RULES = {"requirement": _requirement, "contract": _contract, "artifact": _artifact,
          "fact": _fact, "verifier_result": _verifier_result, "reduction": _reduction,
          "external_edit": _external_edit, "snapshot": _snapshot, "target_audit": _target_audit}


def check_and_apply(state: AuditState, event: dict[str, Any]) -> None:
    """Validate one audit event against `state` and fold it in, or raise Refusal.

    The rules mutate a state only after every check for that event has passed,
    except epoch bumps that are part of the event's meaning.
    """
    if state.invalid:
        raise _refuse(f"this session's audit history is invalid ({state.invalid}); "
                      "no further audit event is accepted")
    if state.legacy:
        raise _refuse(f"this session's audit history is legacy ({state.legacy}); "
                      "no further audit event is accepted: open a new audited session")
    kind = event.get("type")
    if kind not in _RULES:
        raise _refuse(f"{kind!r} is not an audit event; expected one of {sorted(AUDIT_EVENTS)}")
    _RULES[kind](state, event)


LEGACY_CUTOVER = "a9be71b, 2026-10-30"


def legacy_format(event: dict[str, Any]) -> str:
    """Why a stored event is in a format this build no longer writes, or ''.

    The one known case: a `verified` reduction without a contract, written
    before contract-scoped reductions. Its results cannot be scoped to a
    contract now, so it is neither replayed under the new rules (where it would
    read as corruption) nor trusted under the old ones."""
    if (event.get("type") == "reduction" and event.get("status") == "verified"
            and "contract" not in event):
        return (f"a verified reduction of {event.get('requirement')!r} names no contract: "
                f"written before contract-scoped reductions ({LEGACY_CUTOVER}); preserved "
                "for review, not current evidence")
    return ""


def replay(state: AuditState, event: dict[str, Any]) -> None:
    """Fold a stored event; a refused one marks the whole audit history invalid,
    and one in a retired format marks it legacy."""
    if state.halted:
        return
    old = legacy_format(event)
    if old:
        state.legacy = old
        return
    trial = _copy(state)
    try:
        check_and_apply(trial, event)
    except Refusal as exc:
        state.invalid = f"{event.get('type')} at epoch {state.epoch}: {exc}"
        return
    state.__dict__.update(trial.__dict__)


def _copy(state: AuditState) -> AuditState:
    import copy
    return copy.deepcopy(state)


# ------------------------------------------------------------- outcome mapping

INVOCATION = ("ok", "refused", "failed", "truncated", "cancelled", "uncertain", "not_run")
EXECUTION = ("completed", "partial", "refused", "failed", "cancelled", "interrupted",
             "needs_person", "uncertain", "not_run")
AUDIT = ("clean", "suspect", "violation", "failed", "stale", "not_run")
VISIBLE = ("integrity_violation", "uncertain_effect", "needs_person", "failed", "refused",
           "cancelled", "interrupted", "stale", "partial", "checked", "unchecked", "no_change")


def visible_outcome(invocation: str, execution: str, audit: str) -> str:
    """One visible outcome for every combination of the three layers.

    The order is the order of what a person most needs to know: a boundary
    violation first, then an effect whose outcome is unknown, then anything
    waiting on them. A provider or tool success never reads as a checked
    result on its own, and an unaudited completion stays `unchecked`.
    """
    for value, allowed, name in ((invocation, INVOCATION, "invocation"),
                                 (execution, EXECUTION, "execution"), (audit, AUDIT, "audit")):
        if value not in allowed:
            raise ValueError(f"{name} outcome {value!r} is not one of {list(allowed)}")
    if audit == "violation":
        return "integrity_violation"
    if "uncertain" in (invocation, execution):
        return "uncertain_effect"
    if execution == "needs_person" or audit == "suspect":
        return "needs_person"
    if invocation in ("failed", "truncated") or execution == "failed" or audit == "failed":
        return "failed"
    if "refused" in (invocation, execution):
        return "refused"
    if "cancelled" in (invocation, execution):
        return "cancelled"
    if execution == "interrupted":
        return "interrupted"
    if audit == "stale":
        return "stale"
    if execution == "partial":
        return "partial"
    if execution == "completed":
        return "checked" if audit == "clean" else "unchecked"
    return "no_change"


def session_outcome(state: AuditState) -> str:
    """The audited session's overall outcome, from its requirements' current statuses."""
    if state.invalid:
        return "invalid_history"
    if state.legacy:
        return "legacy_history"
    if not state.requirements:
        return "no_requirements"
    # HARNESS-07: an integrity finding outranks every requirement status.
    integrity = {contract_integrity(state, c) for c in state.contracts}
    if "violation" in integrity:
        return "integrity_violation"
    if "suspect" in integrity:
        return "needs_person"
    statuses = [state.requirement_status(r) for r in state.requirements]
    for status in ("failed", "blocked", "stale"):
        if status in statuses:
            return status
    if all(s == "verified" for s in statuses):
        return "complete_verified"
    if all(s in ("verified", "human_accepted") for s in statuses):
        return "complete_with_human_acceptance"
    return "in_progress"


def _unplanned(state: AuditState, requirement: str, predicate: str) -> bool:
    """The latest contract addressing the requirement planned no verifier for this
    predicate: no registered tool can check it (HARNESS-06's no-suitable-tool)."""
    for contract in reversed(list(state.contracts.values())):
        if requirement in contract["requirements"]:
            # A contract admitted before the latest change never saw this
            # predicate: that is "not planned yet", not "no tool exists".
            return contract["admitted_epoch"] == state.epoch and \
                f"{requirement}: {predicate}" not in contract["verifiers"]
    return False


def unchecked_predicates(state: AuditState, contract_id: str) -> list[str]:
    """`requirement: predicate` pairs of a contract with no result of its own at the
    current epoch. A predicate no verifier can check is not waited for: it goes
    to the person."""
    contract = state.contracts[contract_id]
    return [f"{r}: {p}" for r in contract["requirements"]
            for p in state.requirements[r]["predicates"]
            if _latest_result(state, r, p, contract_id) is None and
            f"{r}: {p}" in contract["verifiers"]]


def unreduced_requirements(state: AuditState, contract_id: str) -> list[str]:
    """A contract's requirements with no reduction of their own at the current epoch.
    A person's acceptance or rejection counts for whichever contract is current."""
    reduced = {r["requirement"] for r in state.reductions if r["epoch"] == state.epoch
               and (r.get("contract") == contract_id or r["by"] == "person")}
    return [r for r in state.contracts[contract_id]["requirements"] if r not in reduced]


def _predicate_outcome(state: AuditState, requirement: str, predicate: str) -> str:
    latest = _latest_result(state, requirement, predicate)
    if latest:
        return latest[1]["outcome"]
    return "no_suitable_tool" if _unplanned(state, requirement, predicate) else "not_checked"


# Said with every summary: closure is per predicate, and never more.
SCOPE = ("each status covers only the stated predicates, as the listed statements say; "
         "nothing here asserts that a claim is true or that the research is complete")


def _statements(state: AuditState, requirement: str) -> list[str]:
    out = []
    for predicate in state.requirements[requirement]["predicates"]:
        latest = _latest_result(state, requirement, predicate)
        if latest and latest[1]["outcome"] == "pass" and latest[1].get("statement"):
            out.append(latest[1]["statement"])
    return out


def stop_reason(state: AuditState, requirement: str) -> dict[str, Any] | None:
    """Why a blocked or failed requirement stopped, and who stopped it (MF-010).

    The reduction that set its current status, folded from the log like every
    other fact here, so it survives a restart and reads the same in
    `session_status`, the inspector and the Manager projection."""
    status = state.requirement_status(requirement)
    if status not in ("blocked", "failed"):
        return None
    for r in reversed(state.reductions):
        if r["requirement"] == requirement and r["status"] == status:
            return {"status": status, "by": r["by"], "epoch": r["epoch"],
                    **({"reason": r["reason"]} if r.get("reason") else {}),
                    **({"contract": r["contract"]} if r.get("contract") else {})}
    return None


def _person_actions(state: AuditState, requirement: str) -> list[dict[str, Any]]:
    return [{k: v for k, v in r.items() if k in ("status", "artifact", "rejected", "reason")}
            for r in state.reductions if r["requirement"] == requirement and r["by"] == "person"
            and r["epoch"] == state.epoch][-3:]


def _inspector_artifact(state: AuditState, ident: str) -> dict[str, Any]:
    """The compact, immutable identity of one artifact named by audit state."""
    artifact = state.artifacts.get(ident) or {}
    return {"id": ident, **{k: artifact[k] for k in ("path", "contract", "epoch")
                            if k in artifact}}


def predicate_inspector(state: AuditState) -> dict[str, Any]:
    """One deterministic review row per current requirement predicate (UX-01).

    This is a projection of the folded ``AuditState`` only.  It neither reads
    the vault nor appends an event.  When no result is current, the newest
    historical result remains visible and is labelled stale instead of being
    mistaken for current evidence.
    """
    requirements: list[dict[str, Any]] = []
    for requirement, req in state.requirements.items():
        person = next((r for r in reversed(state.reductions)
                       if r["requirement"] == requirement and r["by"] == "person"), None)
        person_view = None
        if person is not None:
            person_view = {
                k: person[k] for k in ("status", "reason", "epoch") if k in person
            }
            person_view["stale"] = person["epoch"] != state.epoch
            if person.get("artifact"):
                person_view["artifact"] = _inspector_artifact(state, person["artifact"])
            if person.get("rejected"):
                person_view["rejected"] = _inspector_artifact(state, person["rejected"])

        predicates: list[dict[str, Any]] = []
        referenced_artifacts: list[str] = []
        for predicate in req["predicates"]:
            binding = (req.get("verifiers") or {}).get(predicate)
            verifier = str((binding or {}).get("verifier") or "")
            subject = dict((binding or {}).get("params") or {})
            required_subject = list(closure.SUBJECTS.get(verifier, ())) if verifier else []
            missing = (["verifier"] if not verifier else
                       [key for key in required_subject if key not in subject])

            matches = [(ident, result) for ident, result in state.results.items()
                       if (result["requirement"], result["predicate"]) ==
                       (requirement, predicate)]
            current = [item for item in matches if item[1]["epoch"] == state.epoch]
            found = current[-1] if current else (matches[-1] if matches else None)
            result_view = None
            subject_mismatches: list[str] = []
            if found is not None:
                ident, result = found
                subject_mismatches = closure.unbound_subject(
                    result["verifier"], subject, result.get("params") or {})
                # Historical artifacts explain an old result, but are not
                # offered as one-click review actions after the session epoch
                # has moved on.  The server would reconcile them again, yet
                # the inspector should not visually suggest stale acceptance.
                if result["epoch"] == state.epoch:
                    for artifact in result.get("artifacts") or []:
                        if artifact not in referenced_artifacts:
                            referenced_artifacts.append(artifact)
                contract = state.contracts.get(result["contract"])
                integrity = (contract_integrity(state, result["contract"])
                             if contract is not None and
                             result["revision"] == contract["revision"] and
                             result["epoch"] == state.epoch else "stale")
                result_view = {
                    "id": ident, "outcome": result["outcome"],
                    "strength": result["strength"], "verifier": result["verifier"],
                    "contract": result["contract"], "revision": result["revision"],
                    "contract_integrity": integrity,
                    "epoch": result["epoch"], "stale": result["epoch"] != state.epoch,
                    "artifacts": [_inspector_artifact(state, artifact)
                                  for artifact in result.get("artifacts") or []],
                }
                if result.get("statement"):
                    result_view["statement"] = result["statement"]

            verifier_view = None
            if verifier:
                registered = closure.VERIFIERS.get(verifier)
                verifier_view = {"id": verifier, "named_by_person": True}
                if registered is not None:
                    verifier_view.update(kind=registered.kind,
                                         max_strength=registered.max_strength)
                if subject:
                    verifier_view["params"] = subject
            decision_path = ({"authoritative": "core_verification",
                              "partial": "partial_only",
                              "human_judgment": "person_acceptance"}[req["closure"]]
                             if req["status"] != "human_accepted"
                             else "person_acceptance")
            decision = {
                "path": decision_path,
                "status": state.requirement_status(requirement),
            }
            if person_view is not None:
                decision["person"] = person_view
            predicates.append({
                "id": f"{requirement}.{req['ids'][predicate]}",
                "text": predicate, "outcome": _predicate_outcome(state, requirement, predicate),
                "stale": bool(result_view and result_view["stale"]) or
                         state.requirement_status(requirement) == "stale",
                "verifier": verifier_view, "subject": subject,
                "missing_subject_keys": missing, "result": result_view,
                **({"subject_mismatches": subject_mismatches}
                   if subject_mismatches else {}),
                "decision_path": decision_path, "decision": decision,
            })
        if person_view is not None and not person_view["stale"]:
            for key in ("artifact", "rejected"):
                artifact = person_view.get(key)
                if isinstance(artifact, dict) and artifact.get("id") not in referenced_artifacts:
                    referenced_artifacts.append(artifact["id"])
        requirements.append({
            "id": requirement, "text": req["text"], "closure": req["closure"],
            "revision": req["revision"], "status": state.requirement_status(requirement),
            "artifacts": [_inspector_artifact(state, ident)
                          for ident in referenced_artifacts],
            "predicates": predicates,
            **({"person": person_view} if person_view is not None else {}),
            **({"stop": stop} if (stop := stop_reason(state, requirement)) else {}),
        })
    return {"actionable": not bool(state.halted), "invalid": state.invalid,
            **({"legacy": state.legacy} if state.legacy else {}),
            "scope": SCOPE, "requirements": requirements}


def summary(state: AuditState) -> dict[str, Any]:
    """What a person and a projection read: no event bodies, just current truth.

    Every predicate shows its own current outcome, so a passing quote check
    cannot hide a failing arithmetic check on the same requirement.
    """
    return {
        "epoch": state.epoch, "outcome": session_outcome(state), "invalid": state.invalid,
        **({"legacy": state.legacy} if state.legacy else {}),
        "requirements": {r: {"status": state.requirement_status(r),
                             "closure": state.requirements[r]["closure"],
                             "revision": state.requirements[r]["revision"],
                             "predicates": {p: _predicate_outcome(state, r, p)
                                            for p in state.requirements[r]["predicates"]},
                             **({"established": _statements(state, r)}
                                if _statements(state, r) else {}),
                             **({"person": _person_actions(state, r)}
                                if _person_actions(state, r) else {}),
                             **({"stop": stop_reason(state, r)}
                                if stop_reason(state, r) else {})}
                         for r in state.requirements},
        "scope": SCOPE,
        "contracts": {c: {"revision": v["revision"], "requirements": v["requirements"],
                          "integrity": contract_integrity(state, c)}
                      for c, v in state.contracts.items()},
        "external_edits": state.external_edits[-20:],
    }


# ------------------------------------------------------------------ drift (REMED-03)

MISSING = ""     # an external_edit's fingerprint for a file that is gone


def known_fingerprints(state: AuditState) -> dict[str, str]:
    """What this history last knew each file to be: a staged artifact's
    fingerprint, an outside edit's, and what a current result read. A newer
    observation wins; at the same epoch an artifact follows the edit that made
    room for it, and a current result follows both."""
    seen: dict[str, tuple[int, int, str]] = {}

    def note(path: str, epoch: int, rank: int, value: str) -> None:
        if path not in seen or (epoch, rank) >= seen[path][:2]:
            seen[path] = (epoch, rank, value)

    for edit in state.external_edits:
        note(edit["path"], edit["epoch"], 0, edit["fingerprint"])
    for artifact in state.artifacts.values():
        note(artifact["path"], artifact["epoch"], 1, artifact["fingerprint"])
    for result in state.results.values():
        if result["epoch"] == state.epoch:
            for path, value in (result.get("inputs") or {}).items():
                note(path, result["epoch"], 2, value)
    return {path: value for path, (_, _, value) in seen.items()}


def drift(state: AuditState, current: Any) -> dict[str, str]:
    """The known files whose fingerprint is not what the history last knew:
    {path: fingerprint now} (MISSING when gone). `current(path)` fingerprints a
    vault-relative path, returning MISSING for an absent file."""
    out = {}
    for path, value in sorted(known_fingerprints(state).items()):
        now = current(path)
        if now != value:
            out[path] = now
    return out
