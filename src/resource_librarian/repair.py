"""Supervised and commissioned ticket repair loop (M6 / Track D).

Implements the first end-to-end mapped repair loop (remedy R5 for ``mapped_shortfall``
findability tickets) while preserving the existing ``doctor`` install check untouched:
- Remedies run only after blast-radius and mandate checks (``manifests.py``).
- Remedy installation and execution stay subject to Owner approval (or an explicit Track C
  commission in unattended mode; reserved decisions are never delegable).
- A SEPARATE Oracle (distinct resolved model via ``oracle.independence`` and isolated context)
  verifies the defect before repair and re-checks the repaired state before closing the ticket.
- Failed rechecks keep the ticket open, attach the shown-never-run compensation plan, and
  escalate ``recheck_failed`` to the Owner.
- Internal Doctor/repair exceptions raise a ``critical`` ticket instead of looping.
"""
from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timezone
from dataclasses import replace
from functools import lru_cache
from importlib import resources
from pathlib import Path
from typing import Any, Callable, Mapping

import yaml

from . import manifests, notes, promote, workflows
from . import clerk
from .checkpoints import CheckpointStore
from .oracle import independence
from .registry import REGISTRY, TIERS, Context
from .staging import StagingStore
from .tickets import TicketStore

DOCTOR_MAX_STEPS = 3
DOCTOR_MAX_PAID_CALLS = 2


@lru_cache(maxsize=1)
def load_catalogue() -> dict[str, dict[str, Any]]:
    """Load and validate standard/remedies.yaml."""
    text = (resources.files("resource_librarian") / "standard" / "remedies.yaml").read_text(encoding="utf-8")
    data = yaml.safe_load(text) or {}
    if data.get("version") != 1 or not isinstance(data.get("remedies"), dict):
        raise ValueError("remedies.yaml: expected version: 1 and a remedies mapping")
    out: dict[str, dict[str, Any]] = {}
    for remedy_id, spec in data["remedies"].items():
        if not isinstance(spec, dict) or not spec.get("ticket_class") or not spec.get("workflow"):
            raise ValueError(f"remedies.yaml: {remedy_id} needs ticket_class and workflow")
        mandate = dict(spec.get("mandate") or {})
        mandate.setdefault("max_tier", "contribute")
        mandate.setdefault("effects", ["read", "write"])
        mandate.setdefault("changes", [])
        mandate.setdefault("open_world", False)
        mandate.setdefault("max_steps", DOCTOR_MAX_STEPS)
        mandate.setdefault("max_paid_calls", DOCTOR_MAX_PAID_CALLS)
        mandate.setdefault("writes_originals", False)
        out[str(remedy_id)] = {**spec, "id": str(remedy_id), "mandate": mandate}
    return out


def match_remedy(ticket: Mapping[str, Any]) -> dict[str, Any] | None:
    """Find the accepted catalogue remedy matching a ticket's class and scope."""
    cls = str(ticket.get("class") or "")
    scope = str(ticket.get("scope") or "")
    for spec in load_catalogue().values():
        if spec["ticket_class"] != cls:
            continue
        prefix = str(spec.get("scope_prefix") or "")
        if not prefix or scope.startswith(prefix):
            return dict(spec)
    return None


def _narrow_mandate(base: Mapping[str, Any], override: Mapping[str, Any] | None) -> dict[str, Any]:
    """Combine Doctor/remedy bounds with an optional parent mandate; override may only narrow."""
    rank = {t: i for i, t in enumerate(TIERS)}
    out = {
        "max_tier": str(base.get("max_tier", "contribute")),
        "effects": list(base.get("effects") or ["read", "write"]),
        "changes": list(base.get("changes") or []),
        "open_world": bool(base.get("open_world", False)),
        "deny": list(base.get("deny") or []),
        "parent_layer": int(base.get("parent_layer", 2)),
        "max_steps": min(DOCTOR_MAX_STEPS, int(base.get("max_steps", DOCTOR_MAX_STEPS))),
        # A catalogue remedy states its own bound (R6 needs 15: three candidates); the Doctor default
        # (DOCTOR_MAX_PAID_CALLS) is what a remedy that names none gets (load_catalogue). A parent
        # override below can only narrow it.
        "max_paid_calls": int(base.get("max_paid_calls", DOCTOR_MAX_PAID_CALLS)),
        "max_usd": base.get("max_usd"),
        "max_seconds": base.get("max_seconds"),
        "deadline_at": base.get("deadline_at") or base.get("deadline"),
        "writes_originals": bool(base.get("writes_originals", False)),
    }
    if not override:
        return out
    if "max_tier" in override and override["max_tier"] in rank:
        if rank[override["max_tier"]] < rank[out["max_tier"]]:
            out["max_tier"] = override["max_tier"]
    if "effects" in override:
        allowed_effects = set(override["effects"])
        out["effects"] = [e for e in out["effects"] if e in allowed_effects]
    if "changes" in override:
        allowed_changes = set(override["changes"])
        out["changes"] = [c for c in out["changes"] if c in allowed_changes]
    if "open_world" in override:
        out["open_world"] = out["open_world"] and bool(override["open_world"])
    if "deny" in override:
        out["deny"] = sorted(set(out["deny"]) | set(override["deny"]))
    if "parent_layer" in override:
        out["parent_layer"] = min(out["parent_layer"], int(override["parent_layer"]))
    if "max_steps" in override:
        out["max_steps"] = min(out["max_steps"], int(override["max_steps"]))
    if "max_paid_calls" in override:
        out["max_paid_calls"] = min(out["max_paid_calls"], int(override["max_paid_calls"]))
    if "max_usd" in override:
        value = float(override["max_usd"])
        if not math.isfinite(value) or value < 0:
            raise ValueError("parent mandate max_usd must be finite and nonnegative")
        out["max_usd"] = value if out["max_usd"] is None else min(float(out["max_usd"]), value)
    if "max_seconds" in override:
        value = float(override["max_seconds"])
        if not math.isfinite(value) or value <= 0:
            raise ValueError("parent mandate max_seconds must be finite and positive")
        out["max_seconds"] = value if out["max_seconds"] is None else min(float(out["max_seconds"]), value)
    parent_deadline = override.get("deadline_at") or override.get("deadline")
    if parent_deadline:
        prior = out.get("deadline_at")
        if prior:
            from .commissions import _expiry
            out["deadline_at"] = min(_expiry(str(prior)), _expiry(str(parent_deadline))).isoformat()
        else:
            out["deadline_at"] = str(parent_deadline)
    return out


def assess_blast_radius(
    vault: Any,
    remedy: Mapping[str, Any],
    *,
    mandate_override: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute a remedy workflow's manifest and check it against the effective mandate."""
    library = workflows.Library(vault)
    manifest = manifests.compile_process(str(remedy["workflow"]), library)
    problems = manifests.problems_in(manifest)
    effective = _narrow_mandate(remedy["mandate"], mandate_override)
    violations = list(problems) + manifests.check(manifest, effective)

    actions = manifest.get("actions") or []
    if len(actions) > effective["max_steps"]:
        violations.append(f"step count {len(actions)} exceeds Doctor bound {effective['max_steps']}")

    paid_calls = sum(1 for a in actions if a.get("open_world"))
    if paid_calls > effective["max_paid_calls"]:
        violations.append(f"paid/open-world calls {paid_calls} exceed Doctor bound {effective['max_paid_calls']}")

    if not effective["writes_originals"]:
        forbidden = [a["action"] for a in actions if a.get("action") in ("project_edit", "project_restore", "vault_push")
                     or "outside" in (a.get("changes") or [])]
        if forbidden:
            violations.append(f"writes originals or outside state: {forbidden}")

    definition = library.get(str(remedy["workflow"]))
    if not library.is_accepted(definition):
        violations.append(f"workflow {remedy['workflow']!r} is not accepted by the Owner")

    return {
        "within_radius": not violations,
        "manifest": manifest,
        "effective_mandate": effective,
        "violations": violations,
    }


def resolve_authority(
    vault: Any,
    ctx: Context,
    ticket: Mapping[str, Any],
    remedy: Mapping[str, Any],
    manifest: Mapping[str, Any],
    *,
    note_name: str,
    note_path: Path | None,
    workflow_inputs: Mapping[str, Any] | None = None,
    folder_root: str = "",
) -> dict[str, Any]:
    """Verify explicit Owner approval (supervised) or valid Track C commission (unattended).

    ``workflow_inputs`` and ``folder_root`` are for a remedy whose inputs come from its ticket and
    which has no note (R6: the role and the failing model; the folder is the library's own root).

    Never auto-approves unattended runs without a matching commission or Owner decision.
    """
    digest = str(manifest.get("digest") or "")
    scope_key = f"remedy:{remedy['id']}:{ticket['id']}:{digest}"

    # Interactive Owner acting directly. Any unattended commission is resolved
    # from Core's authenticated CommissionStore, never supplied as a mapping.
    is_owner = (ctx.tier == "curate" and ctx.extras.get("caller_kind") == "person"
                and (ctx.extras.get("actor") or {}).get("kind") != "agent")
    if is_owner:
        return {"authorized": True, "mode": "owner_direct", "by": "person"}

    commission_id = str(ctx.extras.get("commission_id") or "")
    if commission_id:
        try:
            from .commissions import CommissionStore, process_manifest_digest
        except ImportError:
            return {"authorized": False, "mode": "commission_unavailable",
                    "reason": "Core CommissionStore is not installed in this build"}
        root = folder_root or (str(note_path.parent) if note_path is not None else "")
        if not root:
            return {"authorized": False, "mode": "commission_refused",
                    "reason": "the repair target could not be resolved to a note path"}
        inputs = {
            "workflow_inputs": dict(workflow_inputs if workflow_inputs is not None
                                    else remedy.get("workflow_inputs") or {}),
            "ticket_id": str(ticket["id"]),
            "note": note_name,
        }
        inputs_digest = hashlib.sha256(json.dumps(
            inputs, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        ).encode("utf-8")).hexdigest()
        try:
            store = CommissionStore(vault)
            grant = store.authorize(
                ctx,
                decision="repair_ticket",
                tool="repair_ticket",
                process=str(remedy["workflow"]),
                inputs_digest=inputs_digest,
                folder_root=root,
            )
            if str(grant.get("manifest_digest") or "") != process_manifest_digest(ctx, str(remedy["workflow"])):
                return {"authorized": False, "mode": "commission_refused",
                        "reason": "commission is bound to a different workflow manifest"}
            return {"authorized": True, "mode": "commission", "commission_ref": grant.get("commission_ref"),
                    "steps_used": int(grant.get("steps_used", 0)),
                    "step_budget": int(grant.get("step_budget", 0)),
                    "spend_ceiling_usd": float(grant.get("spend_ceiling_usd", 0.0)),
                    "spent_usd": float(grant.get("spent_usd", 0.0)),
                    "expires_at": str(grant.get("expires_at") or "")}
        except Exception as exc:  # noqa: BLE001 - invalid/unavailable grants fail closed
            return {"authorized": False, "mode": "commission_refused",
                    "reason": f"Core commission authorization refused: {exc}"}

    # Supervised Owner approval: only an already-resolved checkpoint tied to
    # this ticket and exact compiled manifest can authorize execution.
    checkpoints = CheckpointStore(vault)
    for row in reversed(checkpoints.all(pending_only=False)):
        if row["type"] == "operation_recovery" and row["scope"] == scope_key:
            ev = row.get("evidence") or {}
            exact = (ev.get("ticket_id") == ticket["id"]
                     and ev.get("remedy_id") == remedy["id"]
                     and ev.get("workflow") == remedy["workflow"]
                     and ev.get("manifest_digest") == digest)
            if row.get("resolution") == "approve":
                if exact:
                    return {"authorized": True, "mode": "owner_checkpoint",
                            "checkpoint_id": row["id"], "by": "person"}
                return {"authorized": False, "mode": "owner_checkpoint_mismatch",
                        "checkpoint_id": row["id"],
                        "reason": "Owner approval evidence does not match this ticket and manifest"}
            if row.get("resolution") == "decline":
                return {"authorized": False, "mode": "owner_declined", "checkpoint_id": row["id"]}

    pending = checkpoints.ensure(
        "operation_recovery",
        scope_key,
        evidence={"ticket_id": ticket["id"], "remedy_id": remedy["id"],
                  "workflow": remedy["workflow"], "manifest_digest": digest,
                  "changes": manifest["rollup"]["changes"],
                  "compensation": remedy.get("compensation", "")},
        choices=["approve", "decline"],
        requester="doctor",
    )
    return {"authorized": False, "mode": "awaiting_owner_approval", "checkpoint": pending}


ROLE_ROUTE_CHECK = "role_route"       # a remedy's `oracle_check`: R6 (a role's model), not R5 (a note)


def install_remedy_workflow(
    ctx: Context,
    yaml_text: str,
) -> dict[str, Any]:
    """Install a remedy workflow into the vault, subject to explicit Owner approval."""
    library = workflows.Library(ctx.vault)
    definition = workflows.parse(yaml_text)
    report = workflows.validate(definition, library)
    if report["errors"]:
        raise workflows.DefinitionError("invalid remedy workflow: " + "; ".join(report["errors"]))
    is_owner = (ctx.tier == "curate" and ctx.extras.get("caller_kind") == "person"
                and (ctx.extras.get("actor") or {}).get("kind") != "agent")
    save_out = library.save(yaml_text, accepted_by_person=False)
    saved_def = library.get(definition.name)
    manifest = manifests.compile_process(definition.name, library)
    scope_key = f"install_remedy:{definition.name}:{saved_def.digest}"
    checkpoints = CheckpointStore(ctx.vault)

    approved = is_owner
    stale_checkpoint = None
    if not approved:
        for row in reversed(checkpoints.all(pending_only=False)):
            if row["type"] == "operation_recovery" and row["scope"] == scope_key:
                ev = row.get("evidence") or {}
                exact = (ev.get("name") == definition.name
                         and ev.get("digest") == saved_def.digest
                         and ev.get("manifest_digest") == manifest["digest"])
                if row.get("resolution") == "approve" and exact:
                    approved = True
                    break
                if row.get("resolution") == "approve":
                    stale_checkpoint = row
                    break
                if row.get("resolution") == "decline":
                    return {"installed": True, "accepted": False, "status": "owner_declined",
                            "name": definition.name, "digest": saved_def.digest, "checkpoint": row}

    if stale_checkpoint is not None:
        return {"installed": True, "accepted": False, "status": "owner_approval_stale",
                "name": definition.name, "digest": saved_def.digest,
                "manifest_digest": manifest["digest"], "checkpoint": stale_checkpoint}

    if not approved:
        cp = checkpoints.ensure(
            "operation_recovery",
            scope_key,
            evidence={"name": definition.name, "digest": saved_def.digest,
                      "manifest_digest": manifest["digest"],
                      "changes": manifest["rollup"]["changes"]},
            choices=["approve", "decline"],
            requester="doctor",
        )
        return {"installed": True, "accepted": False, "status": "awaiting_owner_approval",
                "name": definition.name, "digest": saved_def.digest,
                "manifest_digest": manifest["digest"], "checkpoint": cp, "saved": save_out}

    cp = checkpoints.ensure(
        "operation_recovery",
        scope_key,
        evidence={"name": definition.name, "digest": saved_def.digest,
                  "manifest_digest": manifest["digest"],
                  "changes": manifest["rollup"]["changes"]},
        choices=["approve", "decline"],
        requester="doctor",
    )
    if not cp.get("resolution"):
        cp = checkpoints.resolve(cp["id"], "approve")
    accepted = library.accept(definition.name)
    return {"installed": True, "accepted": True, "status": "accepted", "name": definition.name,
            "digest": accepted.get("digest", saved_def.digest),
            "manifest_digest": manifest["digest"], "checkpoint_id": cp["id"]}


def draft_unmapped_remedy(
    vault: Any,
    ticket: Mapping[str, Any],
    yaml_text: str = "",
    *,
    by: str = "doctor",
) -> dict[str, Any]:
    """For an unmapped ticket, save an unaccepted draft at most and never install/run it."""
    tickets = TicketStore(vault)
    draft_info: dict[str, Any] = {}
    if yaml_text.strip():
        library = workflows.Library(vault)
        draft_info = library.save(yaml_text, accepted_by_person=False)
    tickets.note(
        ticket["id"],
        by,
        f"unmapped failure: no accepted catalogue remedy matches ({ticket['class']} / {ticket['scope']})"
        + (f"; saved unaccepted draft {draft_info.get('saved')}" if draft_info else ""),
        handover_to="lead",
    )
    esc = tickets.ensure(
        "remedy_unavailable",
        f"unmapped:{ticket['id']}",
        summary=f"no accepted remedy for {ticket['class']} ({ticket['scope']})",
        evidence={"ticket_id": ticket["id"], "class": ticket["class"], "scope": ticket["scope"],
                  **({"draft": draft_info} if draft_info else {})},
        opened_by="doctor",
    )
    return {"status": "unmapped", "ticket_status": "open", "installed": False, "executed": False,
            "draft": draft_info or None, "escalation_ticket": esc}


def _resolve_r5_note(vault: Any, ticket: Mapping[str, Any]) -> str:
    """Resolve the catalogued note name from a mapped_shortfall findability ticket."""
    evidence = ticket.get("evidence") or {}
    if evidence.get("note"):
        return str(evidence["note"]).strip()
    if evidence.get("path"):
        return Path(str(evidence["path"])).stem
    scope = str(ticket.get("scope") or "")
    target_id = scope[len("findability:"):] if scope.startswith("findability:") else scope
    item_id = str(evidence.get("item") or target_id)
    if item_id:
        try:
            item = StagingStore(vault).load(item_id)
            if item.get("accepted_to"):
                return Path(str(item["accepted_to"])).stem
            if item.get("name"):
                return str(item["name"])
        except (TypeError, OSError, ValueError):
            pass
    return target_id


def _note_path(vault: Any, note_name: str) -> Path | None:
    """Resolve one exact note path for commission folder binding and hash checks."""
    matches = [path for path in notes.iter_paths(vault.root) if notes.load(path).name == note_name]
    return matches[0] if len(matches) == 1 else None


def _markdown_hashes(vault: Any) -> dict[str, str]:
    """SHA-256 of every markdown note in the vault to verify R5 never alters originals/notes."""
    hashes: dict[str, str] = {}
    for path in sorted(notes.iter_paths(vault.root)):
        rel = path.relative_to(vault.root).as_posix()
        hashes[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


def _note_snippet(vault: Any, note_name: str) -> dict[str, Any]:
    """Read-only snapshot of the target note for the isolated Oracle context."""
    for path in notes.iter_paths(vault.root):
        loaded = notes.load(path)
        if loaded.name == note_name:
            rel = path.relative_to(vault.root).as_posix()
            return {"found": True, "path": rel, "title": loaded.frontmatter.get("title", loaded.name),
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    return {"found": False, "path": "", "title": "", "sha256": ""}


def _run_oracle_check(
    ctx: Context,
    ticket: Mapping[str, Any],
    note_name: str,
    phase: str,
    *,
    worker_role: str = "repair",
    oracle_judge: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
    repair_receipt: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run an isolated pre- or post-repair check under a SEPARATE Oracle route."""
    indep = independence(ctx.vault, worker_role, "oracle")
    if indep["status"] != "independent":
        return {"ok": False, "status": "oracle_unavailable", "phase": phase, "independence": indep}

    # Isolated Tier-A check against the current derived index (refresh=False).
    from .tools.library import IndexGateway
    missed = IndexGateway(ctx, refresh=False, include_vectors=False).run(
        lambda engine: promote.findability(engine, note_name)
    )
    note_info = _note_snippet(ctx.vault, note_name)
    tier_a_ok = note_info["found"] and not missed

    payload = {
        "phase": phase,
        "ticket": {"id": ticket["id"], "class": ticket["class"], "scope": ticket["scope"],
                   "summary": ticket.get("summary", "")},
        "note": note_name,
        "note_info": note_info,
        "tier_a": {"ok": tier_a_ok, "missed": missed},
        "oracle_model": indep["reviewer_model"],
        "worker_model": indep["worker_model"],
        **({"repair_receipt": dict(repair_receipt)} if repair_receipt is not None else {}),
    }

    if oracle_judge is not None:
        # A test/injected reviewer is explicit; production tools never provide
        # this callback and therefore must use the configured Oracle endpoint.
        raw_verdict = dict(oracle_judge(payload) or {})
        verdict = str(raw_verdict.get("verdict") or "").lower()
        reviewer_model = str(raw_verdict.get("model") or indep["reviewer_model"])
        tier_b = {"verdict": verdict if verdict in {"pass", "fail"} else "fail",
                  "reason": str(raw_verdict.get("reason") or ""),
                  "model": reviewer_model, "mode": "oracle_judge"}
    else:
        # The independent route is a real model review, not merely a second
        # label on the deterministic index check. Missing routes, malformed
        # output and invocation failures all fail closed and keep the ticket open.
        endpoint = ctx.extras.get("oracle")
        if endpoint is None:
            return {"ok": False, "status": "oracle_unavailable", "phase": phase,
                    "independence": {**indep, "reason": "no Oracle endpoint is available"}}
        try:
            from .tools.staging import _profile_endpoint
            endpoint = _profile_endpoint(ctx, "oracle", endpoint, 3)
            schema = {
                "type": "object", "required": ["verdict", "reason"],
                "properties": {
                    "verdict": {"type": "string", "enum": ["pass", "fail"]},
                    "reason": {"type": "string", "maxLength": 1200},
                }, "additionalProperties": False,
            }
            prompt = (
                "Independently assess this Librarian repair check. Use only the supplied evidence. "
                "Return pass only if the note is present and the deterministic findability check "
                "passes; otherwise return fail. Do not propose or perform changes. The pre phase "
                "checks the original defect; the post phase checks the repaired state and receipt. "
                "Return the required JSON object only.\n\nEvidence:\n" +
                json.dumps(payload, sort_keys=True, ensure_ascii=False)
            )
            raw, actual_model = endpoint.complete({
                "task": "repair_oracle_check",
                "system": "You are an independent, read-only Oracle. You did not perform the repair.",
                "user": prompt,
                "schema": schema,
                "temperature": 0.0,
                "max_tokens": 400,
            })
            verdict_data, problems = clerk.parse(raw, schema)
            actual_norm = str(actual_model or "").strip().casefold().rsplit("/", 1)[-1]
            worker_norm = str(indep.get("worker_model") or "").strip().casefold().rsplit("/", 1)[-1]
            if problems or actual_norm == worker_norm or actual_norm != indep["reviewer_model"]:
                return {"ok": False, "status": "oracle_unavailable", "phase": phase,
                        "independence": {**indep, "reason": problems or
                            f"invoked model {actual_model!r} did not match the independent Oracle assignment"}}
            verdict = str(verdict_data.get("verdict") or "").lower()
            if verdict not in {"pass", "fail"}:
                return {"ok": False, "status": "oracle_unavailable", "phase": phase,
                        "independence": {**indep, "reason": "Oracle returned no closed verdict"}}
            tier_b = {"verdict": verdict, "reason": str(verdict_data.get("reason") or ""),
                      "model": actual_model, "mode": "oracle_endpoint"}
        except Exception as exc:  # noqa: BLE001 - Oracle failures keep the ticket open
            return {"ok": False, "status": "oracle_unavailable", "phase": phase,
                    "independence": {**indep, "reason": f"Oracle invocation failed: {type(exc).__name__}: {exc}"[:400]}}

    passed = tier_a_ok and tier_b["verdict"] == "pass"
    return {
        "ok": passed,
        "status": "pass" if passed else "fail",
        "phase": phase,
        "independence": indep,
        "note": note_name,
        "note_sha256": note_info["sha256"],
        "tier_a": {"ok": tier_a_ok, "missed": missed},
        "tier_b": tier_b,
    }


def _run_role_oracle_check(
    ctx: Context,
    ticket: Mapping[str, Any],
    phase: str,
    *,
    worker_role: str = "repair",
    oracle_judge: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
    repair_receipt: Mapping[str, Any] | None = None,
    call_budget: Any = None,
    candidate: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """R6's isolated pre- or post-repair check, under the same SEPARATE Oracle route as R5's.

    pre:  the Oracle confirms the ticket's evidence shows a format or time failure of the role's
          model (``ok`` means confirmed).
    post: the Oracle confirms the role's new route has passing qualification evidence and that
          independence holds. The deterministic half (``tier_a``) is the Core's own reading of the
          ticket and the qualification store; the Oracle reads the same payload."""
    from . import role_requalify
    indep = independence(ctx.vault, worker_role, "oracle")
    if indep["status"] != "independent":
        return {"ok": False, "status": "oracle_unavailable", "phase": phase, "independence": indep}
    role, failing = role_requalify.parse_scope(str(ticket.get("scope") or ""))
    if role == "oracle" or role_requalify.normal(failing) == role_requalify.normal(indep["reviewer_model"]):
        return {"ok": False, "status": "oracle_unavailable", "phase": phase,
                "independence": {**indep, "status": "unavailable",
                    "reason": "the Oracle cannot judge its own replacement or a model under review; "
                              "an independent reviewer or a person's route decision is required"}}
    if phase == "pre":
        check = role_requalify.ticket_evidence_check(dict(ticket))
        problems = list(check["problems"])
    else:
        check = role_requalify.post_route_check(ctx.extras.get("role_app"), ctx.vault, role, failing,
                                                candidate=dict(candidate or {}) or None)
        problems = list(check["problems"])
    tier_a_ok = bool(check["ok"])
    payload = {
        "phase": phase,
        "ticket": {"id": ticket["id"], "class": ticket["class"], "scope": ticket["scope"],
                   "summary": ticket.get("summary", ""), "evidence": ticket.get("evidence") or {}},
        "role": role, "failing_model": failing,
        "tier_a": {"ok": tier_a_ok, "missed": problems, "detail": check},
        "oracle_model": indep["reviewer_model"], "worker_model": indep["worker_model"],
        **({"repair_receipt": dict(repair_receipt)} if repair_receipt is not None else {}),
    }
    if oracle_judge is not None:
        raw_verdict = dict(oracle_judge(payload) or {})
        verdict = str(raw_verdict.get("verdict") or "").lower()
        tier_b = {"verdict": verdict if verdict in {"pass", "fail"} else "fail",
                  "reason": str(raw_verdict.get("reason") or ""),
                  "model": str(raw_verdict.get("model") or indep["reviewer_model"]), "mode": "oracle_judge"}
    else:
        endpoint = ctx.extras.get("oracle")
        if endpoint is None:
            return {"ok": False, "status": "oracle_unavailable", "phase": phase,
                    "independence": {**indep, "reason": "no Oracle endpoint is available"}}
        try:
            from .tools.staging import _profile_endpoint
            endpoint = _profile_endpoint(ctx, "oracle", endpoint, 3)
            if call_budget is not None:
                from .loop import ProviderEndpoint
                endpoint = ProviderEndpoint(endpoint.provider, invocation_runtime=call_budget.runtime,
                                            role="oracle")
            schema = {"type": "object", "required": ["verdict", "reason"],
                      "properties": {"verdict": {"type": "string", "enum": ["pass", "fail"]},
                                     "reason": {"type": "string", "maxLength": 1200}},
                      "additionalProperties": False}
            what = ("Return pass only if the evidence shows the role's model failed in the reply format or time "
                    "the work uses (refused replies, repeated timeouts, output over the limit)."
                    if phase == "pre" else
                    "Return pass only if the proposed route has passing qualification evidence for the role, "
                    "differs from the failing model, and preserves independence. The route has not yet been "
                    "committed; this is a pre-commit check.")
            raw, actual_model = endpoint.complete({
                "task": "repair_oracle_check",
                "system": "You are an independent, read-only Oracle. You did not perform the repair.",
                "user": ("Independently assess this Librarian role-model repair check. Use only the supplied "
                         "evidence. " + what + " Otherwise return fail. Do not propose or perform changes. "
                         "Return the required JSON object only.\n\nEvidence:\n"
                         + json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)),
                "schema": schema, "temperature": 0.0, "max_tokens": 400})
            verdict_data, parse_problems = clerk.parse(raw, schema)
            actual_norm = str(actual_model or "").strip().casefold().rsplit("/", 1)[-1]
            worker_norm = str(indep.get("worker_model") or "").strip().casefold().rsplit("/", 1)[-1]
            if parse_problems or actual_norm == worker_norm or actual_norm != indep["reviewer_model"]:
                return {"ok": False, "status": "oracle_unavailable", "phase": phase,
                        "independence": {**indep, "reason": parse_problems or
                            f"invoked model {actual_model!r} did not match the independent Oracle assignment"}}
            verdict = str(verdict_data.get("verdict") or "").lower()
            if verdict not in {"pass", "fail"}:
                return {"ok": False, "status": "oracle_unavailable", "phase": phase,
                        "independence": {**indep, "reason": "Oracle returned no closed verdict"}}
            tier_b = {"verdict": verdict, "reason": str(verdict_data.get("reason") or ""),
                      "model": actual_model, "mode": "oracle_endpoint"}
        except Exception as exc:  # noqa: BLE001 - Oracle failures keep the ticket open
            if _r6_policy_stop(exc):
                raise
            return {"ok": False, "status": "oracle_unavailable", "phase": phase,
                    "independence": {**indep, "reason": f"Oracle invocation failed: {type(exc).__name__}: {exc}"[:400]}}
    passed = tier_a_ok and tier_b["verdict"] == "pass"
    return {"ok": passed, "status": "pass" if passed else "fail", "phase": phase, "independence": indep,
            "note": f"{role}:{failing}", "note_sha256": "",
            "tier_a": {"ok": tier_a_ok, "missed": problems}, "tier_b": tier_b, "role": role,
            "failing_model": failing}


def _r6_policy_stop(value: Any) -> str:
    """Return the policy-stop code carried by a WorkService or workflow failure, if any."""
    text = str(value or "")
    candidates = ("WORK_PAID_CALLS_EXHAUSTED", "WORK_BUDGET_EXHAUSTED", "WORK_TIME_BUDGET_EXHAUSTED",
                  "WORK_CANCELLED", "WORK_CANCEL", "COMMISSION_STEP_BUDGET", "COMMISSION_SPEND",
                  "COMMISSION_EXPIRED", "COMMISSION_REVOKED", "COMMISSION_INVALID", "COMMISSION_SCOPE")
    for code in candidates:
        if code in text:
            return code
    if getattr(value, "category", "") == "cancelled":
        return "WORK_CANCELLED"
    return ""


def _r6_call_limits(workflow_inputs: Mapping[str, Any], mandate: Mapping[str, Any],
                    authority: Mapping[str, Any], *, remedy_seconds: Any = None) -> dict[str, Any]:
    """Narrow R6 action limits to its remedy, parent mandate and commission."""
    from .commissions import _expiry

    usd = float(workflow_inputs.get("budget_usd", 0.5))
    configured_seconds = mandate.get("max_seconds")
    seconds = float(3600 if configured_seconds is None else configured_seconds)
    calls = int(mandate.get("max_paid_calls", 0))
    if not math.isfinite(usd) or usd < 0 or not math.isfinite(seconds) or seconds < 0:
        raise ValueError("R6 mandate limits must be finite and nonnegative")
    if mandate.get("max_usd") is not None:
        usd = min(usd, float(mandate["max_usd"]))
    if mandate.get("max_seconds") is not None:
        seconds = min(seconds, float(mandate["max_seconds"]))
    if remedy_seconds is not None:
        seconds = min(seconds, float(remedy_seconds))
    deadlines = [str(value) for value in (mandate.get("deadline_at"), authority.get("expires_at")) if value]
    for value in deadlines:
        seconds = min(seconds, (_expiry(value) - datetime.now(timezone.utc)).total_seconds())
    if authority.get("mode") == "commission":
        usd = min(usd, float(authority.get("spend_ceiling_usd", 0.0)) -
                  float(authority.get("spent_usd", 0.0)))
        calls = min(calls, int(authority.get("step_budget", 0)) - int(authority.get("steps_used", 0)))
    return {"usd": max(0.0, usd), "seconds": max(0.0, seconds), "calls": max(0, calls)}


def _open_critical_on_error(vault: Any, ticket_id: str, exc: BaseException) -> dict[str, Any]:
    """A failure inside Doctor/repair raises a critical ticket instead of looping."""
    tickets = TicketStore(vault)
    crit = tickets.ensure(
        "critical",
        f"doctor:{ticket_id}",
        summary=f"internal repair failure on ticket {ticket_id}: {type(exc).__name__}: {str(exc)[:200]}",
        evidence={"ticket_id": ticket_id, "error": f"{type(exc).__name__}: {str(exc)[:300]}"},
        opened_by="doctor",
    )
    try:
        tickets.note(ticket_id, "doctor", f"internal repair failure ({type(exc).__name__}); "
                     f"raised critical ticket {crit['id']}", handover_to="owner")
    except (KeyError, ValueError):
        pass
    return {"status": "critical_error", "ticket_status": "open", "critical_ticket": crit}


def _remedy_context(ctx: Context, manifest: Mapping[str, Any], *, authorized_tier: str = "") -> Context:
    """Create a repair execution Context with bounded workflow_grant if a Broker is attached.

    ``authorized_tier`` is for a remedy whose approved manifest reaches a tier above the caller's
    (R6's role_assign is curate): once the Owner's checkpoint or a commission has authorised that
    exact manifest, the remedy runs at the manifest's own highest tier and no higher."""
    extras = dict(ctx.extras)
    tier = ctx.tier
    if authorized_tier in TIERS and TIERS.index(authorized_tier) > TIERS.index(tier):
        tier = authorized_tier
    if extras.get("broker") is not None:
        extras["workflow_grant"] = {
            "label": f"remedy {manifest['process']}",
            "tools": frozenset(a["action"] for a in manifest.get("actions") or [] if a.get("declared")),
        }
    return Context(tier=tier, vault=ctx.vault, session=ctx.session, extras=extras)


def run_ticket_repair(
    ctx: Context,
    ticket_id: str,
    *,
    mandate: Mapping[str, Any] | None = None,
    oracle_judge: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
    worker_role: str = "repair",
    draft_yaml: str = "",
) -> dict[str, Any]:
    """Run the full supervised/commissioned repair cycle for one open ticket."""
    if ctx.vault is None:
        raise ValueError("repair requires an open vault")
    tickets = TicketStore(ctx.vault)
    ticket = tickets.get(ticket_id)
    if ticket["status"] != "open":
        raise ValueError(f"ticket {ticket_id} is already {ticket['status']}")

    role_remedy = False
    call_budget = None
    budget_closed = False

    def finish_r6_budget(status: str, reason: str = "") -> None:
        nonlocal budget_closed
        if call_budget is not None and not budget_closed:
            call_budget.finish(status=status, reason=reason)
            budget_closed = True

    try:
        remedy = match_remedy(ticket)
        if remedy is None:
            return draft_unmapped_remedy(ctx.vault, ticket, draft_yaml)

        blast = assess_blast_radius(ctx.vault, remedy, mandate_override=mandate)
        if not blast["within_radius"]:
            esc = tickets.ensure(
                "radius_exceeds_mandate",
                f"remedy:{remedy['id']}:{ticket_id}",
                summary=f"remedy {remedy['id']} exceeds mandate: {'; '.join(blast['violations'][:3])}",
                evidence={"ticket_id": ticket_id, "remedy_id": remedy["id"],
                          "violations": blast["violations"],
                          "changes": blast["manifest"]["rollup"]["changes"],
                          "compensation": remedy["compensation"]},
                opened_by="doctor",
            )
            tickets.note(ticket_id, "doctor",
                         f"outside blast radius ({'; '.join(blast['violations'])}); escalated to owner",
                         handover_to="owner")
            return {"status": "outside_radius", "ticket_status": "open",
                    "violations": blast["violations"], "escalation_ticket": esc}

        manifest = blast["manifest"]
        role_remedy = remedy.get("oracle_check") == ROLE_ROUTE_CHECK
        workflow_inputs = dict(remedy.get("workflow_inputs") or {})
        if role_remedy:
            # R6: the ticket names the role and its failing model; there is no note.
            from .role_requalify import parse_scope
            failing_role, failing_model = parse_scope(str(ticket.get("scope") or ""))
            workflow_inputs.update(role=failing_role, failing_model=failing_model)
            note_name, note_path = str(ticket["scope"]), None
            auth = resolve_authority(ctx.vault, ctx, ticket, remedy, manifest, note_name=note_name,
                                     note_path=None, workflow_inputs=workflow_inputs,
                                     folder_root=str(ctx.vault.root))
        else:
            note_name = _resolve_r5_note(ctx.vault, ticket)
            note_path = _note_path(ctx.vault, note_name)
            auth = resolve_authority(ctx.vault, ctx, ticket, remedy, manifest,
                                     note_name=note_name, note_path=note_path)
        if not auth["authorized"]:
            return {"status": auth["mode"], "ticket_status": "open", "authority": auth}

        if role_remedy:
            limits = _r6_call_limits(workflow_inputs, blast["effective_mandate"], auth,
                                     remedy_seconds=remedy.get("budget_seconds"))
            if limits["usd"] <= 0:
                return {"status": "WORK_BUDGET_EXHAUSTED", "ticket_status": "open",
                        "reason": "WORK_BUDGET_EXHAUSTED"}
            if limits["calls"] <= 0:
                return {"status": "WORK_PAID_CALLS_EXHAUSTED", "ticket_status": "open",
                        "reason": "WORK_PAID_CALLS_EXHAUSTED"}
            if limits["seconds"] <= 0:
                return {"status": "WORK_TIME_BUDGET_EXHAUSTED", "ticket_status": "open",
                        "reason": "WORK_TIME_BUDGET_EXHAUSTED"}
            from .role_requalify import R6InvocationBudget
            role_app = ctx.extras.get("role_app")
            if getattr(role_app, "invocation_runtime", None) is not None:
                call_budget = R6InvocationBudget(role_app, ctx, **limits)

        def oracle_check(phase: str, receipt: Mapping[str, Any] | None = None,
                         candidate: Mapping[str, Any] | None = None) -> dict[str, Any]:
            if role_remedy:
                return _run_role_oracle_check(ctx, ticket, phase, worker_role=worker_role,
                                              oracle_judge=oracle_judge, repair_receipt=receipt,
                                              call_budget=call_budget, candidate=candidate)
            return _run_oracle_check(ctx, ticket, note_name, phase, worker_role=worker_role,
                                     oracle_judge=oracle_judge, repair_receipt=receipt)

        pre_check = oracle_check("pre")
        if pre_check["status"] == "oracle_unavailable":
            finish_r6_budget("blocked", "Oracle route unavailable")
            esc = tickets.ensure(
                "oracle_unavailable",
                f"oracle:{worker_role}:{ticket_id}",
                summary="Oracle is unassigned or resolves to the same model as the repair worker",
                evidence=pre_check["independence"],
                opened_by="doctor",
            )
            return {"status": "oracle_unavailable", "ticket_status": "open",
                    "independence": pre_check["independence"], "escalation_ticket": esc}
        if role_remedy and not pre_check["ok"]:
            # R6 only: the repair runs on a confirmed failure. (R5's pre-check is the defect itself
            # failing, so its result never gates the repair.)
            tickets.note(ticket_id, "doctor",
                         f"the Oracle did not confirm the format or time failure ({pre_check['tier_b']['verdict']}: "
                         f"{pre_check['tier_b']['reason'][:200]}; {pre_check['tier_a']['missed']}); no repair run")
            finish_r6_budget("completed", "pre-check did not confirm a defect")
            return {"status": "defect_not_confirmed", "ticket_status": "open", "authority": auth,
                    "pre_check": pre_check}

        pre_hashes = _markdown_hashes(ctx.vault)
        repair_ctx = _remedy_context(ctx, manifest,
                                     authorized_tier=(manifest["rollup"].get("highest_tier") or "") if role_remedy else "")
        if call_budget is not None:
            repair_ctx = replace(repair_ctx, extras={**repair_ctx.extras, "r6_call_budget": call_budget})
        router = workflows.Router(None)
        # The repair commission is bound to the ticket and note as well as
        # the nested workflow inputs. Preserve that exact envelope when the
        # runner independently rechecks authority.
        envelope = ({"workflow_inputs": workflow_inputs, "ticket_id": str(ticket["id"]),
                     "note": note_name} if auth["mode"] == "commission" else None)
        runner = workflows.Runner(workflows.Library(ctx.vault), repair_ctx, router,
                                  require_accepted=True, commission_envelope=envelope)
        run_result = runner.start(remedy["workflow"], workflow_inputs)
        if role_remedy:
            action_reason = str((run_result.get("outputs") or {}).get("reason") or "")
            policy_stop = _r6_policy_stop(action_reason)
            if not policy_stop and run_result.get("status") != "finished":
                policy_stop = _r6_policy_stop((run_result.get("result") or {}).get("detail", ""))
            if policy_stop:
                finish_r6_budget("blocked", policy_stop)
                tickets.note(ticket_id, "doctor", f"R6 stopped at its policy boundary ({policy_stop}); no post-check ran")
                return {"status": policy_stop, "ticket_status": "open", "reason": policy_stop,
                        "authority": auth, "run": run_result}
        if run_result.get("status") != "finished":
            raise RuntimeError(f"remedy workflow {remedy['workflow']!r} ended with {run_result.get('status')}")

        post_hashes = _markdown_hashes(ctx.vault)
        if post_hashes != pre_hashes:
            raise RuntimeError("remedy altered markdown notes or originals, violating read-only invariant")

        repair_receipt = {
            "remedy_id": remedy["id"],
            "workflow": remedy["workflow"],
            "manifest_digest": manifest["digest"],
            "run_id": run_result.get("run", ""),
            "authority_mode": auth["mode"],
            "changes": manifest["rollup"]["changes"],
            "pre_note_sha256": pre_check["note_sha256"],
        }
        outputs = run_result.get("outputs") or {}
        from .role_requalify import HOST_ID
        candidate = ({"host_id": HOST_ID,
                      "model": str(outputs.get("proposed_model") or ""),
                      "evidence_runs": list(outputs.get("evidence_runs") or [])}
                     if role_remedy and outputs.get("found") else None)
        if role_remedy and candidate:
            repair_receipt["candidate"] = candidate
        tickets.note(
            ticket_id,
            worker_role,
            f"ran remedy {remedy['id']} ({remedy['workflow']}, manifest {manifest['digest']}) "
            f"under {auth['mode']}; awaiting separate Oracle recheck",
        )

        post_check = oracle_check("post", repair_receipt, candidate)
        if post_check["status"] == "oracle_unavailable":
            finish_r6_budget("blocked", "Oracle route unavailable during post-check")
            esc = tickets.ensure(
                "oracle_unavailable",
                f"oracle:{worker_role}:{ticket_id}",
                summary="Oracle became unavailable or collided with repair worker during recheck",
                evidence=post_check["independence"],
                opened_by="doctor",
            )
            return {"status": "oracle_unavailable", "ticket_status": "open",
                    "pre_check": pre_check, "repair": repair_receipt, "post_check": post_check,
                    "escalation_ticket": esc}

        if post_check["ok"] and post_check["note_sha256"] == pre_check["note_sha256"]:
            if role_remedy and candidate:
                from .registry import REGISTRY
                commit_ctx = replace(repair_ctx, extras={**repair_ctx.extras,
                                                         "r6_post_check_passed": True})
                assignment = REGISTRY.call("role_assign", {
                    "role": str(workflow_inputs["role"]), "model": candidate["model"],
                    "evidence_runs": candidate["evidence_runs"], "defer": False,
                }, commit_ctx)
                if not isinstance(assignment, dict) or assignment.get("error"):
                    raise RuntimeError(f"post-check route assignment failed: {assignment}")
                repair_receipt["assignment"] = assignment
            finish_r6_budget("completed", "R6 completed and the post-check passed")
            closed = tickets.close(
                ticket_id,
                "oracle",
                f"Oracle ({post_check['independence']['reviewer_model']}) verified {note_name!r} "
                + ("route qualified and independent" if role_remedy else "findable")
                + f" after {remedy['id']} ({remedy['workflow']}, manifest {manifest['digest']})",
            )
            return {
                "status": "repaired_and_closed",
                "ticket_status": closed["status"],
                "ticket": closed,
                "authority": auth,
                "pre_check": pre_check,
                "repair": repair_receipt,
                "post_check": post_check,
            }

        # Failed recheck: ticket stays OPEN, compensation is shown (never run), escalate to Owner.
        compensation = str(remedy.get("compensation") or "")
        tickets.note(
            ticket_id,
            "oracle",
            f"post-repair recheck failed for {note_name!r} "
            f"(missed={post_check['tier_a']['missed']}, tier_b={post_check['tier_b']['verdict']}); "
            f"compensation shown (never auto-run): {compensation}",
            handover_to="owner",
        )
        esc = tickets.ensure(
            "recheck_failed",
            f"recheck:{ticket_id}",
            summary=f"remedy {remedy['id']} did not resolve {ticket['scope']}; ticket kept open",
            evidence={"ticket_id": ticket_id, "remedy_id": remedy["id"], "note": note_name,
                      "missed": post_check["tier_a"]["missed"], "tier_b": post_check["tier_b"],
                      "compensation": compensation, "auto_rollback": False},
            opened_by="oracle",
        )
        finish_r6_budget("completed", "R6 completed; post-check failed")
        return {
            "status": "recheck_failed",
            "ticket_status": "open",
            "ticket": tickets.get(ticket_id),
            "authority": auth,
            "pre_check": pre_check,
            "repair": repair_receipt,
            "post_check": post_check,
            "compensation": compensation,
            "auto_rollback": False,
            "escalation_ticket": esc,
        }
    except Exception as exc:                              # noqa: BLE001 - Doctor failures raise critical ticket
        policy_stop = _r6_policy_stop(exc) if role_remedy else ""
        if policy_stop:
            finish_r6_budget("blocked", policy_stop)
            try:
                tickets.note(ticket_id, "doctor", f"R6 stopped at its policy boundary ({policy_stop}); no route change")
            except (KeyError, ValueError):
                pass
            return {"status": policy_stop, "ticket_status": "open", "reason": policy_stop}
        finish_r6_budget("blocked", f"{type(exc).__name__}: {exc}")
        return _open_critical_on_error(ctx.vault, ticket_id, exc)


def list_remedies() -> list[dict[str, Any]]:
    """Return all catalogued remedies for inspection."""
    return [dict(v) for v in load_catalogue().values()]
