"""Bounded source capability extraction tools."""
from __future__ import annotations

from .. import extract
from ..registry import Card, Context, REGISTRY
from .library import index_service_for


@REGISTRY.tool("extract_plan", tier="consult", effect="read", resolve={"source": "note"},
               card=Card("Plan bounded, revision-pinned repository capability extraction.",
                         "you need files and dependencies for a repository capability without executing code"),
               returns=("source", "revision", "plan_token", "files", "unresolved"))
def extract_plan(ctx: Context, source: str, seed: str = "", include_tests: bool = False,
                 max_files: int = 20, max_chars: int = 80_000, expected_plan_token: str = "") -> dict:
    service = index_service_for(ctx)
    result = extract.plan(ctx.vault, source, seed, include_tests, max_files, max_chars,
                          index_service=service, offline=service is None)
    if expected_plan_token and result["plan_token"] != expected_plan_token:
        from ..rules import Refusal
        raise Refusal("PINNED_REVISION_REQUIRED", "the extraction plan changed; review the source again")
    return result


@REGISTRY.tool("extract_materialize", tier="curate", effect="write", scope="library",
               open_world=True, resolve={"source": "note"},
               card=Card("Fetch bounded source excerpts at a pinned surveyed revision.",
                         "a person reviewed an extract plan and needs the attributed code material",
                         "Provide the exact revision and plan_token returned by extract_plan; "
                         "missing or stale review data refuses before fetching."),
               returns=("source", "revision", "plan_token", "excerpts", "cache"))
def extract_materialize(ctx: Context, source: str, seed: str = "", include_tests: bool = False,
                        max_files: int = 20, max_chars: int = 80_000,
                        revision: str = "", plan_token: str = "", step: int = 0) -> dict:
    service = index_service_for(ctx)
    return extract.materialize(ctx.vault, source, seed=seed, include_tests=include_tests,
                               max_files=max_files, max_chars=max_chars,
                               fetcher=ctx.extras.get("fetcher"),
                               revision=revision,
                               plan_token=plan_token, step=step,
                               index_service=service, offline=service is None)
