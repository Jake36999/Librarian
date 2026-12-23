"""Core-owned, scoped bearer capabilities for an overseen process run.

The caller's display name is attribution, never authentication.  A person creates a
commission through Core and receives a random capability.  The store retains only its
SHA-256 digest; possession of the capability authorizes only the exact recorded scope.
"""
from __future__ import annotations

import hashlib
import json
import math
import secrets
from datetime import datetime, timezone
from typing import Any

from .coordination import (DurableWriteUncertain, OperationCompletionUncertain,
                           atomic_write_text, exclusive_file_lock)
from .rules import Refusal
from .tickets import lock_for
from .vault import now_iso

DECISIONS = frozenset({"folder_decision", "approve_folder_drafts", "approve_staged_sources",
                       "start_batch", "accept_sources", "repair_ticket", "select_work_route"})
RESERVED_DECISIONS = frozenset({"sensitivity_review", "promotion_mode", "lead_override",
                                "project_edit", "project_restore", "sandbox_output"})


class CommissionSettlementUncertain(OSError):
    """A commission spend adjustment may have reached durable storage."""

    code = "commission_settlement_uncertain"

    def __init__(self, request_id: str) -> None:
        self.request_id = str(request_id)
        self.transition = "settle"
        super().__init__(f"commission settlement durability is uncertain for request {self.request_id}")

# Registered calls made inside these reviewed orchestrators are part of the
# parent action's execution closure, even though they are not separate process
# steps in the user-facing manifest. Keep this explicit and digest-pinned.
NESTED_ACTIONS = {
    "folder_queue_accepted": ("folder_queue_sources",),
    "folder_queue_sources": ("ingest",),
    "ingestion_begin": ("source_review_request",),
}


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def inputs_digest(value: dict[str, Any]) -> str:
    """Canonical fingerprint shared by grant, execution and maintenance callers."""
    if not isinstance(value, dict):
        raise ValueError("process inputs must be an object")
    return _digest(_canonical(value))


def process_manifest_digest(ctx: Any, process: str, *, include_batch_stages: bool = False) -> str:
    """Digest the process, nested action closure, and optional batch stage contract."""
    if process == "work-ticket":
        from .work_service import CONTRACT
        return _digest(_canonical(CONTRACT))
    from . import manifests
    from .tools.workflows import _library
    manifest = manifests.compile_process(process, _library(ctx))
    tools = process_tool_closure(manifest)
    parts = [manifest["digest"], "process-tools:" + ",".join(tools)]
    parts.extend(f"{name}:{manifests.fingerprint(name)}" for name in tools)
    if include_batch_stages:
        from . import stages
        contract = stages.load()
        stage_file = __import__("importlib.resources", fromlist=["files"]).files(
            "resource_librarian") / "standard" / "stages.yaml"
        parts.append(stage_file.read_text(encoding="utf-8"))
        stage_tools = sorted(contract.tools())
        parts.append("batch-tools:" + ",".join(stage_tools))
        parts.extend(f"{name}:{manifests.fingerprint(name)}" for name in stage_tools)
    return _digest("\n".join(parts))


def process_tool_closure(manifest: dict[str, Any], *, include_batch_stages: bool = False) -> list[str]:
    """Exact registered actions a pinned process may invoke, including nested calls."""
    names = {str(row["action"]) for row in manifest.get("actions", [])
             if row.get("declared") and row.get("action")}
    pending = list(names)
    while pending:
        parent = pending.pop()
        for child in NESTED_ACTIONS.get(parent, ()):
            if child not in names:
                names.add(child)
                pending.append(child)
    if include_batch_stages:
        from . import stages
        names.update(stages.load().tools())
    return sorted(names)


def _expiry(value: str) -> datetime:
    try:
        result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise ValueError("expires_at must be an ISO-8601 timestamp") from exc
    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    return result.astimezone(timezone.utc)


def _root(value: str) -> str:
    from pathlib import Path
    return str(Path(value).expanduser().resolve())


class CommissionStore:
    """Atomic per-vault commission records.  The issued secret is never stored."""

    def __init__(self, vault: Any) -> None:
        self.vault = vault
        self.path = vault.librarian / "commissions.json"
        self.lock_path = self.path.with_name(self.path.name + ".lock")

    def _guard(self):
        """Serialize commission state across threads and independent processes."""
        from contextlib import contextmanager

        @contextmanager
        def locked():
            with lock_for(self.path), exclusive_file_lock(self.lock_path):
                yield
        return locked()

    def create(self, ctx: Any, *, process: str, inputs: dict[str, Any],
               permitted_decisions: list[str], allowed_tools: list[str],
               expires_at: str, step_budget: int, spend_ceiling_usd: float = 0.0,
               baseline_spent_usd: float | None = None,
               baseline_unpriced_calls: int | None = None,
               caller_kind: str = "mcp", caller_label: str = "",
               folder_root: str = "", manifest_digest: str = "") -> dict[str, Any]:
        """Create an active capability only from an explicit person/curate call."""
        context_extras = getattr(ctx, "extras", {}) or {}
        if (getattr(ctx, "tier", None) != "curate" or context_extras.get("caller_kind") != "person"
                or (context_extras.get("actor") or {}).get("kind") == "agent"):
            raise Refusal("COMMISSION_PERSON_REQUIRED", "only the person's curate-tier Core call can grant a commission")
        if caller_kind not in {"mcp", "agent-api"}:
            raise ValueError("caller_kind is mcp or agent-api")
        decisions = sorted(set(str(v) for v in permitted_decisions))
        tools = sorted(set(str(v) for v in allowed_tools))
        if any(v in RESERVED_DECISIONS for v in decisions):
            raise Refusal("COMMISSION_RESERVED_DECISION", "reserved decisions cannot be commissioned")
        unknown = set(decisions) - DECISIONS
        if unknown:
            raise ValueError(f"unsupported commissioned decision(s): {', '.join(sorted(unknown))}")
        if "select_work_route" in decisions and process != "work-ticket":
            raise Refusal("COMMISSION_PROCESS", "Work route selection needs an exact ticket commission")
        from .broker import ALWAYS_ASK
        from .registry import REGISTRY
        for name in tools:
            if name not in REGISTRY:
                raise ValueError(f"{name!r} is not a registered tool")
            spec = REGISTRY.get(name)
            if name in ALWAYS_ASK:
                raise Refusal("COMMISSION_RESERVED_DECISION",
                              f"{name} is always-ask and cannot be included in a commission")
        if not str(process).strip() or not isinstance(inputs, dict):
            raise ValueError("a process and normalized inputs object are required")
        if not isinstance(step_budget, int) or isinstance(step_budget, bool) or step_budget < 1:
            raise ValueError("step_budget must be a positive integer")
        spend = float(spend_ceiling_usd)
        if not math.isfinite(spend) or spend < 0:
            raise ValueError("spend_ceiling_usd must be finite and nonnegative")
        from .usage_log import spent_usd as library_spent_usd, unpriced_calls
        if baseline_spent_usd is None:
            baseline_spent_usd = library_spent_usd(self.vault)
        baseline = float(baseline_spent_usd)
        if not math.isfinite(baseline) or baseline < 0:
            raise ValueError("baseline_spent_usd must be finite and nonnegative")
        if baseline_unpriced_calls is None:
            baseline_unpriced_calls = unpriced_calls(self.vault)
        if not isinstance(baseline_unpriced_calls, int) or isinstance(baseline_unpriced_calls, bool) \
                or baseline_unpriced_calls < 0:
            raise ValueError("baseline_unpriced_calls must be a nonnegative integer")
        expires = _expiry(expires_at)
        if expires <= datetime.now(timezone.utc):
            raise ValueError("expires_at must be in the future")
        secret = "cmt_" + secrets.token_hex(32)
        record = {
            "capability_hash": _digest(secret), "status": "active", "granted_by": "person",
            "caller_kind": caller_kind, "caller_label": str(caller_label)[:80],
            "library_root": _root(str(self.vault.root)), "session_id": str(getattr(ctx, "session", "") or ""),
            "process": str(process), "manifest_digest": str(manifest_digest),
            "inputs": inputs, "inputs_digest": _digest(_canonical(inputs)),
            "folder_root": _root(folder_root) if folder_root else "",
            "permitted_decisions": decisions, "allowed_tools": tools,
            "expires_at": expires.isoformat(), "step_budget": step_budget, "steps_used": 0,
            "spend_ceiling_usd": spend, "baseline_spent_usd": baseline, "spent_usd": 0.0,
            "baseline_unpriced_calls": baseline_unpriced_calls,
            "created_at": now_iso(), "revoked_at": "", "revoke_reason": "", "handover": {},
        }
        if process == "work-ticket":
            from .work_service import WorkService
            from .work_ledger import digest
            ticket = WorkService(self.vault).get(str(inputs.get("ticket_id", "")))
            if inputs.get("spec_sha256") != digest(ticket["spec"]):
                raise ValueError("work commission must pin the ticket's current specification")
            record["work_ticket_id"] = ticket["id"]
        with self._guard():
            data = self._load()
            data["commissions"].append(record)
            self._save(data)
        return {"commission_id": secret, **self._public(record)}

    def authorize(self, ctx: Any, *, decision: str = "", tool: str = "", process: str = "",
                  inputs_digest: str = "", folder_root: str = "",
                  consume_step: bool | None = None) -> dict[str, Any]:
        """Verify a presented capability and its exact runtime scope.

        The token is supplied by Core transport/context, never inferred from an actor label.
        On first use a sessionless grant binds to the Core's current session atomically.
        """
        extras = getattr(ctx, "extras", {}) or {}
        secret = str(extras.get("commission_id") or "")
        if not secret.startswith("cmt_") or len(secret) != 68:
            raise Refusal("COMMISSION_INVALID", "a Core-issued commission capability is required")
        vault = getattr(ctx, "vault", None)
        if vault is None or not getattr(vault, "root", None):
            raise Refusal("COMMISSION_SCOPE", "a commissioned operation requires the bound library")
        target = _root(str(vault.root))
        with self._guard():
            data = self._load()
            row = next((r for r in data["commissions"] if secrets.compare_digest(
                str(r.get("capability_hash", "")), _digest(secret))), None)
            if row is None:
                raise Refusal("COMMISSION_INVALID", "the commission capability is unknown")
            if row.get("status") != "active":
                raise Refusal("COMMISSION_REVOKED", f"commission status is {row.get('status')}")
            try:
                if _expiry(str(row.get("expires_at", ""))) <= datetime.now(timezone.utc):
                    row["status"] = "expired"
                    self._save(data)
                    raise Refusal("COMMISSION_EXPIRED", "the commission has expired")
            except ValueError as exc:
                row["status"] = "expired"
                self._save(data)
                raise Refusal("COMMISSION_EXPIRED", "the commission expiry is invalid") from exc
            if row.get("library_root") != target:
                raise Refusal("COMMISSION_SCOPE", "the commission belongs to another library")
            runtime_kind = str(extras.get("caller_kind") or "")
            actor = extras.get("actor") if isinstance(extras.get("actor"), dict) else {}
            if runtime_kind == "person" and actor.get("kind") == "agent":
                runtime_kind = "agent-api"
            if runtime_kind != row.get("caller_kind"):
                raise Refusal("COMMISSION_CALLER", "the commission is bound to another transport")
            session = str(getattr(ctx, "session", "") or "")
            work_bound = bool(row.get("work_ticket_id"))
            if work_bound and (extras.get("work_ticket_id") != row["work_ticket_id"]):
                raise Refusal("COMMISSION_WORK", "the commission is bound to another work ticket")
            if not work_bound and row.get("session_id") and row["session_id"] != session:
                raise Refusal("COMMISSION_SESSION", "the commission is bound to another session")
            if not work_bound and not row.get("session_id"):
                if not session:
                    raise Refusal("COMMISSION_SESSION", "the first commissioned call must use a Core session")
                row["session_id"] = session
                self._save(data)
            pinned_process = str(row.get("process") or "")
            if process and pinned_process != process:
                raise Refusal("COMMISSION_PROCESS", "the process differs from the approved commission")
            if row.get("manifest_digest"):
                try:
                    current = process_manifest_digest(
                        ctx, pinned_process,
                        include_batch_stages="process_approved" in row.get("allowed_tools", []))
                except Exception as exc:  # noqa: BLE001 - a broken process is stale authority
                    raise Refusal("COMMISSION_STALE", "the approved process no longer compiles") from exc
                if current != row.get("manifest_digest"):
                    raise Refusal("COMMISSION_STALE", "the process or one of its actions changed after approval")
            if inputs_digest and row.get("inputs_digest") != inputs_digest:
                raise Refusal("COMMISSION_INPUTS", "the inputs differ from the approved commission")
            if folder_root and row.get("folder_root") != _root(folder_root):
                raise Refusal("COMMISSION_FOLDER", "the folder differs from the approved commission")
            try:
                from .usage_log import spent_usd as library_spent_usd
                actual_spend = max(0.0, float(library_spent_usd(vault)) -
                                   float(row.get("baseline_spent_usd", 0.0)))
            except (TypeError, ValueError, OSError) as exc:
                raise Refusal("COMMISSION_SPEND", "library spend could not be measured") from exc
            if not math.isfinite(actual_spend):
                raise Refusal("COMMISSION_SPEND", "library spend measurement is invalid")
            row["spent_usd"] = max(float(row.get("spent_usd", 0.0)), actual_spend)
            if row.get("unpriced_usage_detected"):
                raise Refusal("COMMISSION_SPEND", "a commissioned model call was unpriced")
            try:
                from .usage_log import unpriced_calls
                unpriced_delta = unpriced_calls(vault) - int(row.get("baseline_unpriced_calls", 0))
            except (TypeError, ValueError, OSError) as exc:
                raise Refusal("COMMISSION_SPEND", "unpriced model usage could not be measured") from exc
            if unpriced_delta > 0:
                row["unpriced_usage_detected"] = True
                self._save(data)
                raise Refusal("COMMISSION_SPEND", "commissioned model usage includes an unpriced call")
            if float(row["spent_usd"]) > float(row.get("spend_ceiling_usd", 0.0)):
                self._save(data)
                raise Refusal("COMMISSION_SPEND", "the commissioned spend ceiling has been reached")
            if decision and decision not in row.get("permitted_decisions", []):
                if decision in RESERVED_DECISIONS:
                    raise Refusal("COMMISSION_RESERVED_DECISION", f"{decision} always requires the Owner")
                raise Refusal("COMMISSION_DECISION", f"{decision} was not granted")
            if tool and tool not in row.get("allowed_tools", []):
                raise Refusal("COMMISSION_TOOL", f"{tool} is outside the approved process")
            if consume_step is None:
                consume_step = _tool_consumes_commission_step(tool)
            if consume_step and int(row.get("steps_used", 0)) >= int(row.get("step_budget", 0)):
                raise Refusal("COMMISSION_STEP_BUDGET", "the commissioned step budget is exhausted")
            return self._public(row)

    def consume(self, commission_id: str, *, steps: int = 1, spent_usd: float = 0.0,
                request_id: str = "") -> dict[str, Any]:
        if not isinstance(steps, int) or isinstance(steps, bool) or steps < 1:
            raise ValueError("steps must be a positive integer")
        spend = float(spent_usd)
        if not math.isfinite(spend) or spend < 0:
            raise ValueError("spent_usd must be finite and nonnegative")
        with self._guard():
            data = self._load()
            row = self._row(data, commission_id)
            if request_id and request_id in row.get("consumed_requests", {}):
                if row["consumed_requests"][request_id] != [steps, spend]:
                    raise ValueError("commission request id was reused with different consumption")
                # A prior replacement may have reached the destination while its
                # required confirmation failed. Replaying the same request must
                # establish durability again before Work is allowed to dispatch.
                self._save(data)
                return self._public(row)
            if row.get("status") != "active":
                raise Refusal("COMMISSION_REVOKED", "only an active commission can be consumed")
            try:
                if _expiry(str(row.get("expires_at", ""))) <= datetime.now(timezone.utc):
                    row["status"] = "expired"
                    self._save(data)
                    raise Refusal("COMMISSION_EXPIRED", "the commission has expired")
            except ValueError as exc:
                row["status"] = "expired"
                self._save(data)
                raise Refusal("COMMISSION_EXPIRED", "the commission expiry is invalid") from exc
            if int(row.get("steps_used", 0)) + steps > int(row.get("step_budget", 0)):
                raise Refusal("COMMISSION_STEP_BUDGET", "the commissioned step budget would be exceeded")
            if float(row.get("spent_usd", 0)) + spend > float(row.get("spend_ceiling_usd", 0)):
                raise Refusal("COMMISSION_SPEND", "the commissioned spend ceiling would be exceeded")
            row["steps_used"] = int(row.get("steps_used", 0)) + steps
            row["spent_usd"] = float(row.get("spent_usd", 0)) + spend
            if request_id:
                row.setdefault("consumed_requests", {})[request_id] = [steps, spend]
            self._save(data)
            return self._public(row)

    def settle_spend(self, commission_id: str, *, request_id: str, spent_usd: float,
                     allow_adjustment: bool = False) -> dict[str, Any]:
        """Replace a request's reserved spend with what it actually cost.

        Work reserves an attempt's worst case through ``consume`` before the call,
        so the ceiling stops spending before it happens; this records the settled
        amount afterwards. Settling records the past, so it works on a revoked or
        expired commission too, and repeating it is a no-op."""
        self._settle_spend(commission_id, request_id=request_id, spent_usd=spent_usd,
                           missing_ok=False, allow_adjustment=allow_adjustment)
        with self._guard():
            data = self._load()
            return self._public(self._row(data, commission_id))

    def settle_spend_if_consumed(self, commission_id: str, *, request_id: str,
                                 spent_usd: float, allow_adjustment: bool = False) -> bool:
        """Idempotently reconcile a known Work result without inventing a commission charge.

        A crash can leave the Work attempt settled while its commission still records the
        pre-dispatch estimate. Missing requests mean this attempt never consumed the grant.
        """
        return self._settle_spend(commission_id, request_id=request_id, spent_usd=spent_usd,
                                  missing_ok=True, allow_adjustment=allow_adjustment)

    def _settle_spend(self, commission_id: str, *, request_id: str, spent_usd: float,
                      missing_ok: bool, allow_adjustment: bool) -> bool:
        """Own the commission settlement transition for both public entry points."""
        spend = float(spent_usd)
        if not math.isfinite(spend) or spend < 0:
            raise ValueError("spent_usd must be finite and nonnegative")
        if not request_id:
            raise ValueError("request_id is required")
        with self._guard():
            data = self._load()
            row = self._row(data, commission_id)
            consumed = row.get("consumed_requests", {})
            if request_id not in consumed:
                if missing_ok:
                    return False
                raise ValueError("only a consumed commission request can be settled")
            steps, recorded = consumed[request_id]
            settled = request_id in set(row.get("settled_requests", []))
            if recorded == spend:
                if not settled:
                    row.setdefault("settled_requests", []).append(request_id)
                # Even an already visible, matching settlement may have been
                # reported uncertain after replacement. Confirm it durably again
                # before a caller marks its Work attempt confirmed.
                self._persist_settlement(data, request_id)
                return True
            if settled and not allow_adjustment:
                raise ValueError("a settled commission request cannot change without authorized adjustment")
            row["spent_usd"] = max(0.0, float(row.get("spent_usd", 0)) - recorded + spend)
            consumed[request_id] = [steps, spend]
            if not settled:
                row.setdefault("settled_requests", []).append(request_id)
            if settled:
                row.setdefault("settlement_adjustments", []).append({
                    "request_id": request_id, "from_usd": recorded, "to_usd": spend,
                    "at": now_iso(),
                })
            self._persist_settlement(data, request_id)
            return True

    def _persist_settlement(self, data: dict[str, Any], request_id: str) -> None:
        try:
            self._save(data)
        except (OSError, OperationCompletionUncertain, DurableWriteUncertain) as exc:
            raise CommissionSettlementUncertain(request_id) from exc

    def revoke(self, ctx: Any, commission_id: str, *, reason: str = "") -> dict[str, Any]:
        extras = getattr(ctx, "extras", {}) or {}
        if (getattr(ctx, "tier", None) != "curate" or extras.get("caller_kind") != "person"
                or (extras.get("actor") or {}).get("kind") == "agent"):
            raise Refusal("COMMISSION_PERSON_REQUIRED", "only the person can revoke a commission")
        with self._guard():
            data = self._load()
            row = self._row(data, commission_id)
            if row.get("status") == "active":
                row.update(status="revoked", revoked_at=now_iso(), revoke_reason=str(reason)[:500],
                           revoked_by="person")
                self._save(data)
            return self._public(row)

    def handover(self, commission_id: str, *, summary: dict[str, Any]) -> dict[str, Any]:
        with self._guard():
            data = self._load()
            row = self._row(data, commission_id)
            if row.get("status") != "active":
                raise Refusal("COMMISSION_STATUS", "only an active commission can be handed over")
            row["handover"] = {"status": "completed", "completed_at": now_iso(), "summary": summary}
            row["status"] = "handed_over"
            self._save(data)
            return self._public(row)

    def list(self) -> list[dict[str, Any]]:
        return [self._public(row) for row in self._load()["commissions"]]

    def _row(self, data: dict[str, Any], secret: str) -> dict[str, Any]:
        digest = _digest(str(secret))
        row = next((r for r in data["commissions"] if secrets.compare_digest(
            str(r.get("capability_hash", "")), digest)), None)
        if row is None:
            raise Refusal("COMMISSION_INVALID", "the commission capability is unknown")
        return row

    @staticmethod
    def _public(row: dict[str, Any]) -> dict[str, Any]:
        result = {k: v for k, v in row.items() if k != "capability_hash"}
        result["commission_ref"] = str(row.get("capability_hash", ""))[:16]
        return result

    def _load(self) -> dict[str, Any]:
        try:
            parsed = json.loads(self.path.read_text(encoding="utf-8"))
            rows = parsed.get("commissions", []) if isinstance(parsed, dict) else []
            if not isinstance(rows, list):
                rows = []
        except (OSError, ValueError):
            rows = []
        return {"schema_version": 1, "commissions": [r for r in rows if isinstance(r, dict)]}

    def _save(self, data: dict[str, Any]) -> None:
        atomic_write_text(self.path, json.dumps(data, indent=2, ensure_ascii=False) + "\n",
                          durable_replace=True)


def _tool_consumes_commission_step(tool: str) -> bool:
    """Reads do not consume the commission's action budget."""
    if not tool:
        return False
    if tool.startswith("work_"):
        return False  # Work reserves/consumes each model attempt, not each API retry.
    try:
        from .registry import REGISTRY
        spec = REGISTRY.get(tool)
    except (ImportError, KeyError, AttributeError):
        return True
    return bool(spec and spec.effect != "read")


def commission_step_required(tool: str, *, dry_run: bool = False) -> bool:
    """Count writes; only explicit previews and staging's rehearsal are non-consuming."""
    try:
        from .registry import REGISTRY
        spec = REGISTRY.get(tool)
    except (ImportError, KeyError, AttributeError):
        return True
    if spec.effect == "read":
        return False
    if dry_run and (spec.previews or spec.name == "staging_decide"):
        return False
    return True


def commissioned_batch_source_ids(vault: Any, record: dict[str, Any],
                                 item_ids: Any) -> list[str]:
    """Return the approved, non-sensitive source IDs under a commission's pinned folder.

    A commissioned batch must never inherit the library-wide default set. The exact IDs come
    from the Core's successful staging decisions; fail closed if any item is stale, sensitive,
    or cannot be tied to a path under the pinned root.
    """
    from pathlib import Path
    from .staging import StagingStore

    root_value = str(record.get("folder_root") or "")
    if not root_value or record.get("process") != "ingest-folder" or \
            "start_batch" not in set(record.get("permitted_decisions") or ()):
        raise Refusal("COMMISSION_SCOPE", "the commission does not authorize a folder batch")
    if not isinstance(item_ids, (list, tuple)) or not item_ids:
        raise Refusal("COMMISSION_SCOPE", "the commission has no exact approved source set")
    requested = [str(value) for value in item_ids]
    if len(requested) != len(set(requested)) or any(not value for value in requested):
        raise Refusal("COMMISSION_SCOPE", "the commissioned source set is ambiguous")
    root = Path(root_value).resolve()
    store = StagingStore(vault)
    for item_id in requested:
        item = store.load(item_id)
        if item.get("kind") != "source" or item.get("status") != "approved":
            raise Refusal("COMMISSION_SCOPE", "a commissioned source is no longer approved")
        candidate = item.get("source_root") or item.get("file") or \
            (item.get("fields") or {}).get("file")
        if not isinstance(candidate, str) or not candidate:
            raise Refusal("COMMISSION_SCOPE", "a commissioned source has no resolvable file path")
        path = Path(candidate).expanduser()
        if not path.is_absolute():
            path = vault.root / path
        resolved = path.resolve()
        if resolved != root and not resolved.is_relative_to(root):
            raise Refusal("COMMISSION_SCOPE", "a commissioned source is outside the pinned folder")
        if item.get("sensitivity") == "review":
            raise Refusal("COMMISSION_SENSITIVE_SOURCE", "a sensitive source remains reserved for the Owner")
        if str(item.get("id") or "") != item_id:
            raise Refusal("COMMISSION_SCOPE", "a commissioned source ID did not resolve exactly")
    return sorted(requested)
