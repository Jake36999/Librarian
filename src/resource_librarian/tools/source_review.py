"""Ask the user about an uncertain source without blocking its ingestion."""
from ..registry import Context, Card, tool

def _review_intent(ctx, arguments):
    from ..revisions import WriteIntent
    return WriteIntent((".librarian/source-reviews.json", ".librarian/checkpoints.json",
                        ".librarian/tickets.json"))


@tool("source_review_request", tier="contribute", effect="write", scope="library", intent=_review_intent,
      returns=("item_id","review_required","checkpoint","ticket","source_status","next"),
      card=Card("Reserve an uncertain source acceptance judgment for the user",
                "the agent is unsure what to conclude about a source",
                "Keeps the source readable, enrichable and citable; only its acceptance judgment waits."))
def source_review_request(ctx: Context, item_id: str, reason: str, evidence: list[str] | None = None) -> dict:
    from ..source_review import request
    return request(ctx,item_id,reason,evidence or [])
