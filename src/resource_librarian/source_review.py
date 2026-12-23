"""Explicit source uncertainty is a human decision, independent of provenance."""
from __future__ import annotations
import hashlib
import json
from pathlib import Path
from .coordination import atomic_write_text
from .file_access import read_bytes, read_text
from .tickets import lock_for, TicketStore
from .checkpoints import CheckpointStore
from .rules import Refusal


def fingerprint(vault, item):
    # Lifecycle bookkeeping does not change what a person reviewed. Content,
    # extracted evidence and actual original/conversion bytes do.
    ignored = {"status", "history", "batch", "accepted_to", "accepted_at", "decided_by",
               "promotion_progress", "failure", "updated_at", "approved"}
    value = {k:v for k,v in item.items() if k not in ignored}
    files = {}
    for key in ("file", "clean_file"):
        name = item.get(key)
        if isinstance(name, str) and name:
            from .content_roots import resolve_read_path
            path = resolve_read_path(vault, name)
            files[key] = hashlib.sha256(read_bytes(path)).hexdigest() if path.is_file() else "missing"
    return hashlib.sha256(json.dumps({"item":value,"files":files},sort_keys=True,
                                    separators=(",",":"),default=str).encode()).hexdigest()


def _path(vault):
    return vault.librarian / "source-reviews.json"


def _load(vault):
    path = _path(vault)
    return json.loads(read_text(path,encoding="utf-8")) if path.exists() else {"schema":1,"items":{}}


def request(ctx, item_id, reason, evidence):
    from .staging import StagingStore
    if not reason.strip():
        raise TypeError("source uncertainty needs a reason for the user")
    item = StagingStore(ctx.vault).load(item_id)
    if item.get("kind") != "source" or item.get("status") in {"accepted", "rejected"}:
        raise TypeError("source acceptance review names one nonterminal staged source")
    if ctx.extras.get("commission_id"):
        from .commissions import CommissionStore
        grant = CommissionStore(ctx.vault).authorize(ctx, tool="source_review_request")
        folder = Path(grant.get("folder_root") or "").resolve()
        raw = item.get("source_root") or item.get("file") or ""
        target = Path(raw)
        if not target.is_absolute():
            target = ctx.vault.root / target
        if not grant.get("folder_root") or not raw or not target.resolve().is_relative_to(folder):
            raise Refusal("COMMISSION_SCOPE", "the review source is outside the commissioned folder")
    digest = fingerprint(ctx.vault,item)
    request_digest = hashlib.sha256(json.dumps([digest, reason, list(evidence)],sort_keys=True).encode()).hexdigest()
    with lock_for(_path(ctx.vault)):
        data = _load(ctx.vault)
        old = data["items"].get(item_id)
        if old and old.get("status") == "pending" and old.get("request_digest") == request_digest:
            cp = CheckpointStore(ctx.vault).get(old["checkpoint"])
            ticket = TicketStore(ctx.vault).get(old["ticket"])
        else:
            cp = CheckpointStore(ctx.vault).ensure("high_risk_hold", f"source-review:{item_id}:{request_digest}",
                evidence={"source_id":item_id,"source_digest":digest,"reason":reason,
                          "source_evidence":list(evidence)}, choices=["approve","decline"],
                default="decline",requester="source-review")
            ticket = TicketStore(ctx.vault).ensure("reserved_decision",f"source-review:{item_id}:{request_digest}",
                summary=reason,evidence={"source_id":item_id,"source_digest":digest,
                                         "checkpoint":cp["id"],"source_evidence":list(evidence)},
                opened_by="source-review")
            if old and old.get("status") == "pending":
                CheckpointStore(ctx.vault).supersede(old["checkpoint"], cp["id"])
                TicketStore(ctx.vault).close(old["ticket"], "core-recheck", "Superseded by current source review " + cp["id"])
            data["items"][item_id]={"digest":digest,"request_digest":request_digest,
                "checkpoint":cp["id"],"ticket":ticket["id"],"status":"pending","reason":reason}
            atomic_write_text(_path(ctx.vault),json.dumps(data,ensure_ascii=False,indent=2))
    return {"item_id":item_id,"review_required":not bool(cp.get("resolution")),"checkpoint":cp,"ticket":ticket,
            "source_status":item["status"],"next":"Continue reading/enrichment; the user decides acceptance."}


def check(vault,item,decided_by,decision="accept"):
    row=_load(vault)["items"].get(item["id"])
    if not row or row.get("status") != "pending":
        return
    if decided_by == "person":
        if fingerprint(vault,item) != row["digest"]:
            raise Refusal("SOURCE_REVIEW_STALE","Source evidence changed; request a fresh user review")
        return
    cp=CheckpointStore(vault).get(row["checkpoint"])
    if cp.get("resolution") != {"accept":"approve","reject":"decline"}.get(decision,"approve") or cp.get("expired"):
        raise Refusal("SOURCE_REVIEW_REQUIRED","The source judgment is reserved for the user; reading remains allowed",
                      {"checkpoint":row["checkpoint"],"ticket":row["ticket"]})
    if fingerprint(vault,item) != row["digest"]:
        raise Refusal("SOURCE_REVIEW_STALE","Source evidence changed; request a fresh user review before acceptance")


def complete(vault,item):
    if item.get("kind") != "source" or item.get("status") not in {"accepted", "rejected"}:return
    with lock_for(_path(vault)):
        data=_load(vault);row=data["items"].get(item["id"])
        if not row or row.get("status") != "pending":return
        # Called only after normal source decision validation and the actual
        # accepted record were persisted by Core, never from a caller flag.
        cp = CheckpointStore(vault).get(row["checkpoint"])
        if not cp.get("resolution") and (item.get("history") or [{}])[-1].get("by") == "person":
            CheckpointStore(vault).resolve(row["checkpoint"], "approve" if item["status"] == "accepted" else "decline")
        TicketStore(vault).close(row["ticket"],"core-recheck",
            "The corresponding source judgment was resolved: " + item["status"])
        row["status"]=item["status"]
        atomic_write_text(_path(vault),json.dumps(data,ensure_ascii=False,indent=2))
