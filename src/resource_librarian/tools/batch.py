"""The approved batch, as tools (see `batch.py`). Beginning and cancelling it are a
person's: curate tier, so no model call can start processing."""
from __future__ import annotations

from .. import batch
from ..registry import Card, Context, tool


@tool("process_approved", tier="curate", effect="write", scope="library", open_world=True,
      orchestrates=True,
      returns=("started", "run", "status"),
      card=Card("Begin the approved batch: read and review every source approved for "
                "ingestion, then return each for acceptance",
                "a person clicks 'Click here to begin' in Staging",
                "Takes exactly the sources approved at this moment. While a batch runs, "
                "another start reports it and does nothing; `resume` continues an "
                "interrupted or cancelled run without repeating a finished stage"))
def process_approved(ctx: Context, resume: str = "", background: bool = False,
                     retry_waiting: bool = False, optical_all_pages: bool = False) -> dict:
    ctx.extras["optical_all_pages"] = optical_all_pages
    requested_by = ctx.tier
    item_ids = None
    if ctx.extras.get("commission_id"):
        from ..commissions import CommissionStore, commissioned_batch_source_ids
        commission = CommissionStore(ctx.vault).authorize(
            ctx, decision="start_batch", tool="process_approved",
            process=str(ctx.extras.get("commission_process") or ""),
            inputs_digest=str(ctx.extras.get("commission_inputs_digest") or ""))
        item_ids = ctx.extras.get("_commissioned_batch_item_ids")
        if not isinstance(item_ids, (list, tuple)) or \
                sorted(str(value) for value in item_ids) != \
                commissioned_batch_source_ids(ctx.vault, commission, item_ids):
            from ..rules import Refusal
            raise Refusal("COMMISSION_SCOPE", "the commissioned batch source set is stale or outside its folder")
        requested_by = f"overseer:{commission['caller_label']} [commission {commission['commission_ref']}]"
    return batch.start(ctx, requested_by=requested_by, resume=resume, background=background,
                       retry_waiting=retry_waiting, item_ids=item_ids)


@tool("batch_status", tier="consult", effect="read",
      returns=("waiting", "running", "run", "status", "items"),
      card=Card("The approved batch: how many sources wait for the next run, and what the "
                "current or last run did to each, stage by stage",
                "checking on processing, or before telling the person what is ready"))
def batch_status(ctx: Context, run: str = "") -> dict:
    return batch.status(ctx.vault, run)


@tool("batch_cancel", tier="curate", effect="write", scope="library", orchestrates=True,
      returns=("cancelling",),
      card=Card("Stop the running batch after its current stage",
                "a person wants processing to stop",
                "Nothing is rolled back; the run can be resumed later"))
def batch_cancel(ctx: Context) -> dict:
    return batch.cancel(ctx.vault)
