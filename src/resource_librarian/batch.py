"""The approved batch: processing a person started (R14).

A person approves sources in Staging; that only queues them (`approved`). Nothing reads
them until a person begins the batch - `process_approved`, a curate-tier tool, so no model
call, approval, refresh or restart can start one. The batch takes exactly the approved set
at that moment; anything approved while it runs waits for the next one.

Each item goes through the stages below, every stage logged against (item, stage) in the
run log (`.librarian/runs/batch-*.jsonl`, the workflow run store), so a crash or a cancel
resumes where it stopped and never repeats a completed stage. One item failing never
undoes another's work. At the end an item is `enriched` when every stage completed, or
`partial` when one did not (text it could not read, a clerk that did not answer, a read
stopped early) - never enriched with a stage outstanding. A partial item can be approved
again: its finished stages are carried over and only the rest run. Either waits for the
separate "Accept into library", which records the coverage on the note.

A completed stage is carried over only for the same input (MF-020). Each
completion records a key covering:
- the item's source as it then was: evidence ids, URL, kind, name, and the
  attached and cleaned files' bytes;
- the stage and every stage before it, each with its recipe;
- for model-backed stages, the model route.

Reuse, within a run or from an earlier one, needs an identical key, and a
completion with no key from before MF-020 is not reused. If the source
changes while a stage runs, its result is recorded `stale`, not complete, so
it cannot satisfy the next run.

The stages call registered tools through the registry, as any other action does.
Project context (the brief, the need) never reaches them: the fit judgement was made at
capture, apart from the reading.
"""
from __future__ import annotations

import json
import secrets
import threading
from pathlib import Path
from typing import Any, Callable, TypeVar

from . import deep_read as reading
from . import stages as stage_contracts
from .coordination import (PreconditionChangedError, atomic_write_bytes, fingerprint,
                           fingerprint_bytes)
from .registry import REGISTRY, Context
from .staging import StagingStore
from .vault import Vault, now_iso
from .workflows import RunStore

NAME = "process-approved"
MAX_READ_CALLS = 40                  # deep_read is chunked; enough calls for a long book
# The stages' tools, dependencies, recipes and model use are declared in standard/stages.yaml
# (M1b), as session phases are in phases.yaml. MF-020: bump a stage's recipe there when what it
# does changes; the read stage's comes from deep_read itself (its first-step clerk tasks).
CONTRACT = stage_contracts.load()
STAGE_RECIPES = CONTRACT.recipes()
MODEL_STAGES = CONTRACT.model_stages()
# What processing itself writes to the item it reads: excluded from the
# mid-stage change check for the stage that writes it.
OWN_FILES = {"parse": ("file", "clean_file")}
# Stage results a later run reuses when its key is unchanged (MF-020).
REUSABLE = frozenset({"complete", "not_applicable"})
# What a stage writes that is not an input of that stage or an earlier one, so it stays out of their
# completion keys (`_keyed_identity`). `file` is parse's input (and only set by it for an open-access
# PDF a paper was captured without), so it stays in every key, as before.
KEY_OUTPUTS = {"parse": ("clean_file",)}

_LIVE: dict[str, tuple[str, threading.Thread | None, threading.Event]] = {}
_GUARD = threading.RLock()
T = TypeVar("T")


# What the batch's stages call through the registry: the union of the stages' declared tools.
# The grant is exactly this list; each call is also checked against its own stage (stages.guard).
STAGE_TOOLS = CONTRACT.tools()


def _commit(ctx: Context, fn: Callable[[], T], *, targets: tuple[Path, ...] = (),
            preconditions: dict[str, str] | None = None) -> T:
    """A short state commit, never a network/model call or a whole batch.

    The background worker retains the Core's authority even after the start
    request returns. A closed writer is an error, not an offline fallback.
    """
    writer = ctx.extras.get("vault_writer")
    if writer is not None:
        return writer.submit(fn, caller="batch", targets=[
            path.relative_to(ctx.vault.root).as_posix() for path in targets],
            preconditions=preconditions)
    for rel, expected in (preconditions or {}).items():
        if fingerprint(ctx.vault.root / rel) != expected:
            raise PreconditionChangedError(rel)
    return fn()


class _Runs(RunStore):
    """Use the existing resumable run log, with Core-serialized appends."""

    def __init__(self, ctx: Context):
        super().__init__(ctx.vault)
        self.ctx = ctx

    def append(self, run_id: str, event: dict[str, Any]) -> None:
        _commit(self.ctx, lambda: super(_Runs, self).append(run_id, event),
                targets=(self.path(run_id),))


def _update_item(ctx: Context, item_id: str,
                 change: Callable[[dict[str, Any]], Any]) -> dict[str, Any]:
    store = StagingStore(ctx.vault)

    def update() -> dict[str, Any]:
        # Read-modify-write inside the actor: a progress update must not put
        # an old copy over the person's newer title, decision or metadata.
        fresh = store.load(item_id)
        _assert_active(ctx, fresh)
        change(fresh)
        store.save(fresh)
        return fresh

    return _commit(ctx, update, targets=(store.path(item_id),))


def _assert_active(ctx: Context, item: dict[str, Any]) -> None:
    run_id = ctx.extras.get("_batch_run")
    if run_id and (item.get("status") != "processing" or item.get("batch") != run_id):
        raise TypeError("the staged item's decision changed during processing; review it before resuming")


def _source_identity(vault: Vault, item: dict[str, Any],
                     skip: tuple[str, ...] = ()) -> dict[str, Any]:
    """What the stages read of an item and do not themselves decide (MF-020)."""
    identity: dict[str, Any] = {
        "evidence": sorted(str(e.get("id") or "") for e in item.get("evidence") or []
                           if isinstance(e, dict)),
        **{key: str(item.get(key) or "") for key in ("canonical_url", "kind", "source_kind",
                                                     "name")}}
    for key in ("file", "clean_file"):
        rel = str(item.get(key) or "")
        if key not in skip:
            identity[key] = f"{rel}:{fingerprint(vault.root / rel)}" if rel else ""
    if item.get("clean_file") and "clean_file" not in skip and _unmapped_cleanup(vault, item["clean_file"]):
        # Only such items change identity, so re-approving them re-runs parse (which sets the
        # conversion aside) and reading; every other source's keys are unchanged (2026-11-16).
        identity["clean_file"] += ":page-anchors-lost"
    if item.get('kind') == 'folder':
        identity.update({key: item.get(key) for key in ('source_root', 'path',
            'folder_fingerprint', 'inventory_evidence', 'file_counts', 'bytes')})
    return identity


def _keyed_identity(vault: Vault, item: dict[str, Any], stage: str,
                    stages: list[tuple[str, Any]]) -> dict[str, Any]:
    """A stage's inputs, for its completion key (MF-020): what a stage, or a stage after it, writes
    is not that stage's input. Before this, `clean_file`, which parse writes, was in every stage's
    key, so a run resumed after parse found validate's and parse's keys changed and read the whole
    source again, model calls included (M5 planted cases, 27 November). Their first-run keys were
    taken before parse wrote it, so they are unchanged. A conversion that lost its page anchors
    still re-runs parse when approved again (2026-11-16), by its marker."""
    names = [name for name, _fn in stages]
    later = names[names.index(stage):] if stage in names else [stage]
    written = tuple(sorted({f for name in later for f in KEY_OUTPUTS.get(name, ())}))
    identity = _source_identity(vault, item, written)
    if "clean_file" in written and item.get("clean_file") and _unmapped_cleanup(vault, item["clean_file"]):
        identity["clean_file_anchors"] = "lost"
    return identity


def _route_identity(ctx: Context) -> str:
    """The models a model-backed stage would use, as a short fingerprint."""
    from . import service_routes
    from .tools.staging import clerk_endpoint
    try:
        endpoint = clerk_endpoint(ctx)
    except Exception:                                    # noqa: BLE001 - unset is a route too
        endpoint = None
    clerk_id = "" if endpoint is None else \
        f"{type(endpoint).__name__}:{getattr(endpoint, 'model', '') or getattr(endpoint, 'name', '')}"
    try:
        ocr = service_routes.resolve(ctx.vault, "ocr")
    except Exception:                                    # noqa: BLE001
        ocr = None
    ocr_id = f"{ocr.provider}:{ocr.model}" if ocr is not None else ""
    return fingerprint_bytes(json.dumps([clerk_id, ocr_id]).encode("utf-8"))


def _stage_key(identity: dict[str, Any], stage: str, route: str) -> str:
    """A stage's completion key: its input and every stage up to it, with recipes."""
    chain = []
    for name, _fn in (FOLDER_STAGES if identity.get('kind') == 'folder' else STAGES):
        recipe = reading.recipe() if name == "read" else STAGE_RECIPES.get(name, "1")
        chain.append([name, recipe, route if name in MODEL_STAGES else ""])
        if name == stage:
            break
    return fingerprint_bytes(json.dumps({"source": identity, "chain": chain},
                                        sort_keys=True).encode("utf-8"))


def _item_precondition(ctx: Context, item: dict[str, Any]) -> dict[str, str]:
    """Bind slow work to the exact staged inputs it received."""
    store = StagingStore(ctx.vault)
    path = store.path(item["id"])
    raw = path.read_bytes()
    if json.loads(raw) != item:
        raise PreconditionChangedError(path.relative_to(ctx.vault.root).as_posix())
    return {path.relative_to(ctx.vault.root).as_posix(): fingerprint_bytes(raw)}


# ------------------------------------------------------------------ stages
# Each takes (ctx, item) and returns {"status": complete|partial|queued|skipped|failed, ...}.

def _validate(ctx: Context, item: dict[str, Any]) -> dict[str, Any]:
    from .tools.library import IndexGateway
    from .promote import name_conflicts
    from .staging import markdown_original
    # An Inbox dossier approved for ingestion failed here as "already in
    # the library: Inbox/<its own file>". Acceptance exempts the staged item's own in-vault
    # original (R5); approving it for a full read must use the same check.
    origin = markdown_original(ctx.vault, item)
    clashes = IndexGateway(ctx, refresh=False).run(
        lambda e: name_conflicts(e.index, item["name"], origin=origin))
    if clashes:
        return {"status": "failed", "reason": f"already in the library: {clashes[0]}"}
    if not (item.get("evidence") or item.get("file")):
        return {"status": "failed", "reason": "no evidence was captured"}
    return {"status": "complete", "captured_at": item.get("captured_at", ""),
            "canonical_url": item.get("canonical_url", "")}


def optical_all_pages(ctx: Context) -> bool:
    """Read every PDF page by vision OCR, even pages that have a text layer.

    It is a library setting (`[conversion] optical_all_pages`, off by default), because it is
    the largest cost lever in a PDF ingestion: a per-call flag someone must remember is how a
    text-layer corpus ends up paying for vision on every page. A per-call `optical_all_pages`
    still turns it on for one run."""
    return bool(ctx.extras.get("optical_all_pages")) or ctx.vault.setting("conversion", "optical_all_pages") is True


def run_settings(ctx: Context) -> dict[str, Any]:
    """The conversion settings a run used, recorded in its log so a cost can be explained."""
    return {"optical_all_pages": optical_all_pages(ctx)}


def _unmapped_cleanup(vault: Vault, rel: str) -> bool:
    """A `pdf_to_markdown` conversion whose page anchors do not verify (OCR conversions are
    written page by page and are not judged here)."""
    from .conversions import ConversionStore
    store = ConversionStore(vault)
    try:
        if not str(store.entry(rel).get("method", "")).startswith("pdf_markdown"):
            return False
        return not store.page_units(rel)
    except Exception:                                  # noqa: BLE001 - unknown is not unmapped
        return False


def _page_mapped(ctx: Context, rel: str) -> bool:
    """Whether a generated conversion's page anchors verify against its page count."""
    from .conversions import ConversionStore
    try:
        return bool(_commit(ctx, lambda: ConversionStore(ctx.vault).page_units(rel)))
    except Exception:                                  # noqa: BLE001 - unverifiable is unmapped
        return False


def _parse(ctx: Context, item: dict[str, Any]) -> dict[str, Any]:
    """The per-kind branch on what capture found (quality.py): a paper's open-access PDF is
    fetched, a mechanically extracted PDF is cleaned into markdown, and what cannot be read
    here (a scan, a script-built page) is said, not guessed around."""
    q = (item.get("intake") or {}).get("quality") or {}
    verdict, done = q.get("verdict", "usable"), {}
    if item.get("clean_file") and _unmapped_cleanup(ctx.vault, item["clean_file"]):
        lost = item["clean_file"]
        item = _update_item(ctx, item["id"], lambda fresh: fresh.update(clean_file=None))
        done = {"cleanup": f"set aside: {lost} lost its page anchors; read from the text layer"}
    if verdict == "metadata_only" and q.get("full_text_url") and not item.get("file"):
        done = _fetch_full_text(ctx, item, q["full_text_url"])
        if done.get("status") in ("partial", "uncertain"):
            return done
        item = StagingStore(ctx.vault).load(item["id"])
    elif (verdict == "needs_ocr" or optical_all_pages(ctx)) and str(item.get("file", "")).lower().endswith(".pdf") \
            and (not item.get("clean_file") or
                 (item.get("ocr") or {}).get("read", 0) < (item.get("ocr") or {}).get("needed", 0) or
                 (optical_all_pages(ctx) and (item.get("ocr") or {}).get("recipe") != "visual-v3")):
        done = _ocr(ctx, item)
        if done.get("status") in ("partial", "uncertain"):
            return done
        item = StagingStore(ctx.vault).load(item["id"])
        verdict = "usable" if done.get("ocr_complete") else verdict
    elif verdict == "cleanup" and item.get("file") and not item.get("clean_file"):
        out = REGISTRY.call("pdf_to_markdown", {"file": item["file"],
                                                "staged_item": item["id"]}, ctx)
        if "error" in out:
            if out.get("effect_uncertain") is True:
                done = {"status": "uncertain", "effect_uncertainty":
                        out.get("reconciliation") if isinstance(out.get("reconciliation"), dict) else
                        {key: out[key] for key in ("error", "reservation_id", "transition", "request_id")
                         if out.get(key) not in (None, "")},
                        "reason": "PDF conversion may have completed; confirm its named accounting transition before retrying"}
            else:
                done = {"cleanup": f"not run: {out.get('detail') or out['error']}"}
        elif not _page_mapped(ctx, out["path"]):
            # The cleaner merged or dropped page markers (2026-11-16: 9 of 31 conversions). Read
            # the text layer instead: its pages are the original's, so every point keeps a page
            # locator and the paper can reach its graph. The conversion is kept as evidence.
            done = {"cleanup": f"kept unused: {out['path']} lost its page anchors; read from the text layer"}
        else:
            fresh = _update_item(ctx, item["id"], lambda fresh: fresh.update(clean_file=out["path"]))
            item, done = fresh, {"cleanup": f"cleaned into {out['path']}"}
    if done.get("status") == "uncertain":
        return done
    if (str(item.get('file', '')).lower().endswith('.pdf')
            or item.get('source_kind') == 'paper'):
        # The free projection only: it is published by the `publish` stage, after reading, with
        # the read points as its claims (2026-11-16: publishing here sent empty claims and made
        # every paper two retained generations).
        from .paper_graph import write_artifact
        done['paper_graph'] = _commit(ctx, lambda: write_artifact(ctx.vault, item))
    # Source extraction can populate the disposable text cache. Keep that
    # local filesystem phase on the writer too, not the batch/provider thread.
    chunks = reading.chunk(_commit(ctx, lambda: reading.source_units(ctx.vault, item)))
    if not chunks:
        return {"status": "partial", "chunks": 0, **done,
                "reason": q.get("reason") if verdict in ("needs_ocr", "js_shell") else
                "no readable text: a scanned file needs OCR, a script-built page needs a "
                "rendered read"}
    if verdict in ("needs_ocr", "js_shell"):
        return {"status": "partial", "chunks": len(chunks), **done,
                "reason": done.get("ocr_gap") or q.get("reason", "")}
    if str(done.get("cleanup", "")).startswith("not run"):
        return {"status": "partial", "chunks": len(chunks), **done,
                "reason": f"read from the raw extraction: cleanup {done['cleanup']}"}
    return {"status": "complete", "chunks": len(chunks), **done}


def _ocr(ctx: Context, item: dict[str, Any]) -> dict[str, Any]:
    """Slot 4 (R17): the image-only pages read by the library's OCR model, through the
    registered tool; with no model chosen, the scan stays a stated gap."""
    from . import ocr
    try:
        chosen = ocr.endpoint(ctx.vault, ctx.extras)
    except ocr.OcrError as exc:
        return {"status": "partial", "reason": f"the pages have no text layer, and OCR was "
                                               f"not run: {exc}"}
    if chosen is None:
        return {"status": "partial", "reason": "the pages have no text layer, and no OCR "
                "model is chosen (Settings -> Connections, slot 4)"}
    out = REGISTRY.call("ocr_pdf", {"file": item["file"], "staged_item": item["id"],
                                       "all_pages": bool(optical_all_pages(ctx))}, ctx)
    if "error" in out:
        if out.get("effect_uncertain") is True:
            reconciliation = out.get("reconciliation")
            if not isinstance(reconciliation, dict):
                reconciliation = {key: out[key] for key in
                                  ("error", "reservation_id", "transition", "request_id")
                                  if out.get(key) not in (None, "")}
            return {"status": "uncertain", "effect_uncertainty": reconciliation,
                    "reason": "OCR completed or may have completed; confirm its named accounting transition before retrying"}
        return {"status": "partial", "reason": f"the pages have no text layer, and OCR was "
                                               f"not run: {out.get('detail') or out['error']}"}
    if not out.get("read"):
        why = (out.get("errors") or [{}])[0].get("error", "no page came back")
        return {"status": "partial", "reason": f"the pages have no text layer, and OCR read "
                                               f"none of them: {why}"}
    _update_item(ctx, item["id"], lambda fresh: fresh.update(
        clean_file=out["path"], ocr={**{k: out[k] for k in ("model", "pages", "needed", "read")},
                                   "recipe": "visual-v3"}))
    complete = out["read"] >= out["needed"] and not out.get("errors")
    return {"ocr": f"{out['read']} of {out['needed']} image-only pages read by {out['model']}",
            "ocr_complete": complete,
            **({} if complete else {"status": "partial", "reason": f"OCR read {out['read']} of {out['needed']} required pages"}),
            **({} if complete else {"ocr_gap": f"OCR read {out['read']} of {out['needed']} "
                                               f"image-only pages"})}


def _fetch_full_text(ctx: Context, item: dict[str, Any], url: str) -> dict[str, Any]:
    """A paper's open-access PDF, kept with the item (moved beside its note on accept)."""
    from . import intake, text
    staged_path = StagingStore(ctx.vault).path(item["id"])
    folder = ctx.vault.work("staging") / "files"
    path = folder / f"{item['id']}.pdf"
    expected = {**_item_precondition(ctx, item),
                path.relative_to(ctx.vault.root).as_posix(): fingerprint(path)}
    fetcher = ctx.extras.get("fetcher") or intake.Fetcher()
    try:
        raw = fetcher.get(url, "application/pdf")
    except intake.FetchError as exc:
        return {"status": "partial", "reason": f"open-access PDF not fetched: {exc}"}
    if raw[:5] != b"%PDF-":
        return {"status": "partial", "reason": f"{url} did not return a PDF"}
    def capture():
        _assert_active(ctx, StagingStore(ctx.vault).load(item["id"]))
        folder.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(path, raw)
        got = text.extract(path, ctx.vault.derived / "text")
        _update_item(ctx, item["id"], lambda fresh: fresh.update(
            file=path.relative_to(ctx.vault.root).as_posix(),
            full_text={"url": url, "pages": len(got.pages), "empty_pages": got.empty_pages}))
        return got

    got = _commit(ctx, capture, targets=(path, staged_path), preconditions=expected)
    return {"full_text": f"{len(got.pages)} pages from {url}"}


def _read(ctx: Context, item: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for _ in range(MAX_READ_CALLS):
        out = REGISTRY.call("deep_read", {"item_id": item["id"]}, ctx)
        if "error" in out:
            if "no text to read" in str(out.get("detail", "")):
                return {"status": "skipped", "reason": "no text to read"}
            return {"status": "failed", "reason": str(out.get("detail") or out["error"])}
        if not out.get("remaining") or not out.get("this_call"):
            break
    coverage = f"{out.get('read', 0)}/{out.get('chunks', 0)}"
    if not out.get("remaining"):
        return {"status": "complete", "coverage": coverage,
                "lenses_staged": out.get("lenses_staged", [])}
    return {"status": "queued" if not out.get("this_call") else "partial",
            "task_failures": out.get("task_failures", []),
            "coverage": coverage, "reason": "waiting for the clerk model"
            if not out.get("this_call") else "stopped before the end"}


def _review(ctx: Context, item: dict[str, Any]) -> dict[str, Any]:
    out = REGISTRY.call("staging_review", {"item_id": item["id"]}, ctx)   # unframed: no need
    if "error" in out:
        return {"status": "failed", "reason": str(out.get("detail") or out["error"])}
    draft = (out.get("draft") or {}).get("status", "")
    if draft == "not_confident":
        # The model's own "not confident" is uneven on the same evidence (2026-11-19, ACCEPT-02:
        # 4 of 43 papers, each with a sound Bottom Line). Ask once more before anything else.
        again = REGISTRY.call("staging_review", {"item_id": item["id"]}, ctx)
        if "error" not in again:
            out, draft = again, (again.get("draft") or {}).get("status", "")
    # Only a draft the Clerk has not produced yet is waiting on a model. One it answered but
    # could not ground in the source, or refused, is not: reporting it as "waiting" told the
    # owner no Clerk was available and left the source partial forever (2026-11-17: 39 sources).
    if draft == "not_confident":
        if _grounded_draft(ctx, item["id"]):
            # A Bottom Line resting on the source's own words is kept, flagged for a person: the
            # model's doubt is shown, not treated as missing work (the paper stayed partial).
            draft = "low_confidence"
        else:
            return {"status": "partial", "draft": "not_confident",
                    "reason": "the clerk answered, but its Bottom Line did not rest on the source's "
                              "own words; a person writes it, or a fuller reading gives it more to go on"}
    if draft == "needs_review":
        return {"status": "partial", "draft": draft,
                "reason": "check the draft and its source excerpts in Staging"}
    if draft in ("refused", "error"):
        return {"status": "failed", "draft": draft,
                "reason": f"the clerk's Bottom Line draft {'was refused' if draft == 'refused' else 'failed'}"}
    if draft not in ("ok", "low_confidence"):
        return {"status": "queued", "draft": draft,
                "reason": "waiting for the clerk model to draft the Bottom Line"}
    # A draft is not a review of the whole source: complete only when every part was read. The
    # pilot showed `read: queued` beside `review: complete` for a 12-chunk paper.
    seen = reading.progress(item)
    if seen["chunks"] and seen["read"] < seen["chunks"]:
        return {"status": "partial", "draft": draft,
                "reason": f"reading incomplete: {seen['read']} of {seen['chunks']} parts read"}
    if not seen["chunks"] and item.get("source_kind") in ("paper", "document", "standard")             and (item.get("clean_file") or item.get("file")):
        return {"status": "partial", "draft": draft, "reason": "the document has not been read"}
    return {"status": "complete", "draft": draft}


def _grounded_draft(ctx: Context, item_id: str) -> bool:
    """Whether the stored not-confident draft still rests on the item's evidence: a Bottom Line
    and what it solves, each with enough of its content words in that text (`clerk.grounded`).
    The Clerk's check stops at the model's own `confident: false`, before grounding runs."""
    from . import clerk
    from .staging import evidence_text
    try:
        item = StagingStore(ctx.vault).load(item_id)
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return False
    draft = (item.get("review") or {}).get("draft") or {}
    text = evidence_text(item)
    parts = [str(draft.get(k) or "").strip() for k in ("bottom_line", "what_it_solves")]
    return bool(text and all(parts) and all(clerk.grounded(p, text) for p in parts))


def _lenses(ctx: Context, item: dict[str, Any]) -> dict[str, Any]:
    """Lens extraction happens as the text is read; this stage says what it staged, so it is
    never a hidden side effect - each lens waits in Staging -> Lenses for its own review."""
    staged = list(((item.get("deep_read") or {}).get("lenses")) or [])
    if not reading.progress(item)["read"]:          # count-only (stale) progress read nothing
        return {"status": "not_applicable", "reason": "nothing was read, so nothing to draw "
                                                      "lenses from"}
    return {"status": "complete", "staged": len(staged),
            **({"lenses": staged[:10]} if staged else {})}


def _data(ctx: Context, item: dict[str, Any]) -> dict[str, Any]:
    """Data records (R16): a repository's components from its evidence; a document's
    chapters from its text, each with coverage and the claims read from it."""
    from . import dik
    path = dik.path_for(ctx.vault, item["name"])
    expected = {**_item_precondition(ctx, item),
                path.relative_to(ctx.vault.root).as_posix(): fingerprint(path)}
    kind = item.get("source_kind", "")
    if kind == "repository":
        record = dik.repository(ctx.vault, item["name"],
                                [e.get("id") for e in item.get("evidence") or []],
                                str((item.get("fields") or {}).get("pushed_at") or ""))
    elif kind in ("document", "paper", "standard") and (item.get("clean_file") or item.get("file")):
        units = _commit(ctx, lambda: reading.source_units(ctx.vault, item))
        pages = [t for _, t in units]
        if units and all(number > 0 for number, _ in units):
            by_page = dict(units)
            pages = [by_page.get(number, '') for number in range(1, max(by_page) + 1)]
        chunks = reading.chunk(units)
        # Only readings of the text as it is now (MF-013): a chapter is never
        # credited with claims read from text that has since changed.
        parts = _commit(ctx, lambda: reading.read_parts(ctx.vault, item, chunks))
        if units and all(number == 0 for number, _ in units):
            # A text without pages (Markdown, plain text): its read parts are the units, so its
            # headings make chapters and the relate step has parts to relate (2026-11-17).
            record = dik.document(ctx.vault, item["name"], [c.text for c in chunks], parts,
                                  [(c.index + 1, c.index + 1) for c in chunks],
                                  str(item.get("captured_at") or ""), unit="part")
        else:
            record = dik.document(ctx.vault, item["name"], pages, parts,
                                  [(c.first_page, c.last_page) for c in chunks],
                                  str(item.get("captured_at") or ""))
    elif kind == "model":
        record = dik.model(item["name"], item.get("fields") or {},
                           str(item.get("captured_at") or ""))
    elif kind == "dataset":
        record = dik.dataset(ctx.vault, item["name"], {**(item.get("fields") or {}),
                                                       "canonical_url": item.get("canonical_url")},
                             str(item.get("captured_at") or ""))
    else:
        return {"status": "not_applicable", "reason": f"no component model for a "
                                                      f"{kind or 'source'} yet; its note rests "
                                                      f"on the description"}
    if not record["data"]:
        return {"status": "partial", "reason": "no components were found in what was captured"}
    def save():
        _assert_active(ctx, StagingStore(ctx.vault).load(item["id"]))
        return dik.save(ctx.vault, record)

    _commit(ctx, save, targets=(path,), preconditions=expected)
    partial = str(record.get("coverage", "")).startswith("partial")
    return {"status": "partial" if partial else "complete", "records": len(record["data"]),
            "relations": len(record["information"]), "coverage": record["coverage"],
            **({"reason": record["coverage"]} if partial else {})}


def _relate(ctx: Context, item: dict[str, Any]) -> dict[str, Any]:
    """Information (R16): a repository's static relations are drawn with its Data; a
    document's chapters are related by a model reading only the fully read ones."""
    from . import dik
    from .tools.staging import clerk_endpoint
    expected = _item_precondition(ctx, item)
    path = dik.path_for(ctx.vault, item["name"])
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raw = b""
    record = json.loads(raw) if raw else {}
    if not record:
        return {"status": "not_applicable", "reason": "no Data records to relate"}
    if record["kind"] != "document":
        return {"status": "complete", "relations": len(record["information"])}
    chapters = [d for d in record["data"] if d.get("kind") == "chapter"]
    if len(chapters) < 2:
        return {"status": "not_applicable", "reason": "a single part: nothing to relate"}
    if all(d.get("coverage") == "full" for d in chapters) and sum(bool(d.get("claims")) for d in chapters) < 2:
        return {"status": "not_applicable", "reason": "all chapters read; fewer than two contain substantive claims"}
    out = dik.relate_chapters(record, clerk_endpoint(ctx), ctx.vault.work("queue") / "clerk",
        state_write=lambda fn, path: _commit(ctx, fn, targets=(path,)))
    def save():
        _assert_active(ctx, StagingStore(ctx.vault).load(item["id"]))
        return dik.save(ctx.vault, record)

    _commit(ctx, save, targets=(path,), preconditions={**expected,
        path.relative_to(ctx.vault.root).as_posix(): fingerprint_bytes(raw)})
    if "the clerk did not answer" in str(out.get("reason", "")):
        return {"status": "queued", "reason": "waiting for the clerk model to relate chapters"}
    if out.get("reason"):
        return {"status": "partial", "reason": out["reason"]}
    return {"status": "complete", "relations": out["added"]}


def _metadata(ctx: Context, item: dict[str, Any]) -> dict[str, Any]:
    """Metadata proposals (R16): fields the content model requires that are still unknown,
    and values the Data can supply - proposals on the item, confirmed at acceptance.

    Semantic metadata from the read (W-REA-02). Capture already asks the Clerk each still-unknown axis and the topic, but from what it
    captured (for a PDF, its opening). After the full read, the same closed-choice tasks
    (`clerk.axis`, `clerk.topic`) are asked again for what is still unknown, with the Data and
    Information records as the evidence:
    - a value is one of the library's own permitted values, so a single source never adds one;
    - its quote must appear in the records, and is kept with their ids and locators;
    - an unconfident or unquoted answer leaves the field Unknown;
    - no project or need reaches the task (`DATA_IS_UNFRAMED`);
    - with no Clerk answer, the deterministic part is kept and the fields stay Unknown; the waiting
      tasks are recorded, and the source's coverage is untouched (metadata is not reading).
    A field the person or capture already set is never replaced."""
    from . import clerk, dik
    from .intake import AXIS_QUESTIONS, NOT_ASKED, UNFILED, readiness
    from .tools.library import IndexGateway
    from .tools.staging import clerk_endpoint
    gateway = IndexGateway(ctx, refresh=False)
    # Refuse a stopped Core before changing proposals. Do not instantiate a
    # second connection if the worker is closed.
    gateway.run(lambda e: None)
    store = StagingStore(ctx.vault)

    # The questions, and the model's answers, outside the writer (a model call is never a commit).
    first = store.load(item["id"])
    kind = str(first.get("source_kind") or "")
    known = dict(first.get("fields") or {})
    record = dik.load(ctx.vault, first["name"])
    asks: list[tuple[str, clerk.Task]] = []
    listing, lines = _records_listing(record)
    if listing and kind != "model":                  # a model's specs have their own task at capture
        permitted = gateway.run(lambda e: e.index.model.axes_for("source", kind))
        for name, values in sorted(permitted.items()):
            if values and name not in NOT_ASKED and known.get(name) in (None, "", []):
                asks.append((name, clerk.axis(name, values, listing, AXIS_QUESTIONS.get(name, ""))))
        topics = ctx.vault.topics()
        if len(topics) > 1 and known.get("primary_topic") in (None, "", UNFILED):
            asks.append(("primary_topic", clerk.topic(listing, topics)))
    results = clerk.run([t for _, t in asks], clerk_endpoint(ctx), ctx.vault.work("queue") / "clerk",
                        state_write=lambda fn, path: _commit(ctx, fn, targets=(path,)),
                        cancel=ctx.extras.get("cancel")) if asks else []
    answered: dict[str, Any] = {}
    evidence: dict[str, dict[str, Any]] = {}
    for (name, _task), result in zip(asks, results):
        value = result.value.get("topic" if name == "primary_topic" else "value") if result.ok else None
        quote = str(result.value.get("evidence") or "").strip() if result.ok else ""
        cited = [line for line in lines if quote and _squash(quote) in _squash(line["text"])]
        if not value or value == UNFILED or not cited:
            continue                                         # Unknown: not supported by the records
        answered[name] = value
        evidence[name] = {"quote": quote[:200], "records": [c["id"] for c in cited][:5],
                          "locators": [c["locator"] for c in cited if c["locator"]][:5],
                          "task": result.task,
                          "model": result.model or "", "basis": "the read's Data records"}
    waiting = [name for (name, _t), r in zip(asks, results) if r.status == "queued"]

    def propose():
        fresh = store.load(item["id"])
        _assert_active(ctx, fresh)
        languages = [d["name"] for d in record.get("data", []) if d.get("kind") == "language"]
        fields = dict(fresh.get("fields") or {})
        proposed = {"language": languages[0]} if languages and not fields.get("language") else {}
        # Never over a value set since the questions were asked (by the person or capture).
        semantic = {k: v for k, v in answered.items() if fields.get(k) in (None, "", [], UNFILED)}
        fields.update(proposed)
        fields.update(semantic)
        missing = gateway.run(lambda e: readiness(e, fresh.get("source_kind", ""), fields))
        if waiting and fresh.get("metadata_waiting") != waiting:
            # Tasks waiting for a model, as capture records its own (`review.queued`): the fields stay
            # Unknown, and a Clerk that later answers them in the queue is used on the next run.
            fresh["metadata_waiting"] = waiting
            store.save(fresh)
        if proposed or semantic:
            fresh["fields"] = fields
            fresh["metadata_proposals"] = {
                **(fresh.get("metadata_proposals") or {}),
                **{k: "from the Data records" for k in proposed},
                **{k: f"from the read's Data records, by the clerk ({evidence[k]['model'] or 'model'}): "
                      f"\"{evidence[k]['quote'][:120]}\" ({', '.join(evidence[k]['locators'][:2]) or 'records'})"
                   for k in semantic}}
            if semantic:
                fresh["metadata_evidence"] = {**(fresh.get("metadata_evidence") or {}),
                                              **{k: evidence[k] for k in semantic}}
            if "readiness" in fresh:
                fresh["readiness"] = missing                 # what Staging lists as still missing
            store.save(fresh)
        # Unknown metadata is a review prompt, not a claim that less was read: a task waiting for a
        # model never marks the source partial, so its coverage still says what was read.
        return {"status": "complete", **({"unknown": missing} if missing else {}),
                **({"proposed": {**proposed, **semantic}} if proposed or semantic else {}),
                **({"asked": [n for n, _t in asks]} if asks else {}),
                **({"waiting_for_model": waiting} if waiting else {})}

    return _commit(ctx, propose, targets=(store.path(item["id"]),))


def _squash(text: str) -> str:
    return " ".join(str(text).casefold().split())


def _records_listing(record: dict[str, Any]) -> tuple[str, list[dict[str, str]]]:
    """The Data and Information records as one evidence text, a line per record, each headed by its
    id, so a quoted answer maps back to the records (and locators) it came from. Chapters bring the
    claims read from them; a chapter not read brings nothing."""
    lines: list[dict[str, str]] = []
    for datum in record.get("data") or []:
        if datum.get("status") == "not examined":
            continue
        claims = "; ".join(str(c) for c in (datum.get("claims") or [])[:3])
        detail = claims or str(datum.get("evidence") or "")
        text = f"[{datum.get('id')}] {datum.get('kind')}: {datum.get('name')}" + (f" - {detail}" if detail else "")
        lines.append({"id": str(datum.get("id") or ""), "locator": str(datum.get("locator") or ""),
                      "text": " ".join(text.split())[:700]})
    for edge in (record.get("information") or [])[:40]:
        if edge.get("basis") == "document order":
            continue                                      # says nothing about the source itself
        text = f"[{edge.get('from')} {edge.get('type')} {edge.get('to')}] {edge.get('why') or edge.get('basis') or ''}"
        lines.append({"id": f"{edge.get('from')}->{edge.get('to')}", "locator": "",
                      "text": " ".join(text.split())[:300]})
    return "\n".join(line["text"] for line in lines), lines


def _paper_link_ticket(ctx: Context, item: dict[str, Any], publication: dict[str, Any]) -> None:
    """A published paper the note cannot be linked to is a ticket for the Doctor (`unlinked_paper`;
    to-be `paper-publication:pubreceipt`): its receipt names no `cite_as` (an older wheel), or says the
    paper's content was not complete. Before, the class was declared and never raised (delegated
    review, 27 November). A later publish with a complete, linked receipt closes it (the Core's own
    recheck). A ticket never fails the stage."""
    try:
        from .tickets import TicketStore
        tickets, scope = TicketStore(ctx.vault), f"paper:{item['id']}"
        status = publication.get("status")
        unlinked = not publication.get("cite_as") or (status not in (None, "complete"))

        def write() -> None:
            if unlinked:
                tickets.ensure("unlinked_paper", scope, opened_by="batch",
                               summary=f"{item.get('name')} was published "
                                       + ("with no stored link (cite_as): its note cannot name its paper"
                                          if not publication.get("cite_as")
                                          else f"with content {status}: its paper is incomplete"),
                               evidence={k: publication.get(k) for k in ("graph_id", "document_id", "cite_as",
                                                                         "status") if publication.get(k)})
                return
            for ticket in tickets.all(open_only=True):
                if ticket["scope"] == scope and ticket["class"] == "unlinked_paper":
                    tickets.close(ticket["id"], "core-recheck", "published again with a complete, linked receipt")
        _commit(ctx, write, targets=(tickets.path,))
    except Exception:                                    # noqa: BLE001 - a ticket never fails the stage
        pass


def _publish(ctx: Context, item: dict[str, Any]) -> dict[str, Any]:
    """A read PDF's paper graph, into the Geo graph of its accepted folder (free).

    Last, so a paper's sections carry the reading's located points as generated claims, and so
    adding this stage changes no earlier stage's key. A PDF whose text layer is complete gets a
    free page-anchored conversion here. Publication never fails the source: what stops it is
    recorded and the reading stands."""
    if not str(item.get('file', '')).lower().endswith('.pdf'):
        return {"status": "not_applicable"}
    # A paper graph carries the reading's claims, so it waits for the whole reading
    # (2026-11-17: twelve unread PDFs were published with no claims at all).
    seen = reading.progress(item)
    if not seen["chunks"] or seen["read"] < seen["chunks"]:
        return {"status": "partial", "reason": f"not published until every part is read "
                                               f"({seen['read']} of {seen['chunks'] or '?'} read)"}
    from .geo_receipts import GeoReceiptUnverified
    from .paper_graph import write_artifact, publish_artifact
    artifact = _commit(ctx, lambda: write_artifact(ctx.vault, item, text_layer=True))
    if artifact['coverage']['status'] != 'full_conversion':
        return {"status": "not_applicable", "paper_graph": artifact,
                "reason": "; ".join(artifact['coverage'].get('limitations') or [])[:300]}
    try:
        publication = publish_artifact(ctx.vault, item, artifact)
    except GeoReceiptUnverified as exc:
        return {"status": "partial", "paper_graph": artifact, "reason":
                f"{exc}. Geo may have written a publication; inspect its status before retrying."}
    except (ValueError, OSError) as exc:
        return {"status": "partial", "paper_graph": artifact, "reason": f"not published: {str(exc)[:300]}"}
    if publication.get('status') == 'disabled':
        # No Geo-Grapher for this library: there is nothing to publish to, which is not a gap in what
        # was read. (Before authorship stopped gating publication, an unclassified PDF never reached
        # this point, so every library without Geo-Grapher read such a PDF as `enriched`.)
        return {"status": "not_applicable", "paper_graph": artifact,
                "reason": "Geo-Grapher is not enabled for this library"}
    if not publication.get('published'):
        return {"status": "partial", "paper_graph": artifact, "publication": publication,
                "reason": f"not published: {publication.get('status', 'refused')}"}
    _paper_link_ticket(ctx, item, publication)
    return {"status": "complete", "paper_graph": artifact,
            # The stored link to the published paper (M5): Geo-Grapher's v1.2 receipt
            # names the paper (document_id, cite_as) and what was read; an older wheel names neither.
            "publication": {k: publication.get(k) for k in ("graph_id", "documents", "paper_database",
                                                            "document_id", "cite_as", "status",
                                                            "content_coverage", "receipt",
                                                            "paper_snapshot_id", "corpus_revision",
                                                            "publication_version") if publication.get(k) is not None}}


STAGES: list[tuple[str, Callable[[Context, dict[str, Any]], dict[str, Any]]]] = [
    ("validate", _validate), ("parse", _parse), ("read", _read), ("lenses", _lenses),
    ("data", _data), ("relate", _relate), ("metadata", _metadata), ("review", _review),
    ("publish", _publish)]


# ------------------------------------------------------------------ the run

def waiting(vault: Vault) -> list[str]:
    store = StagingStore(vault)
    return [i['id'] for kind in ('source', 'folder') for i in store.items(kind, 'approved')]


def waiting_on_model(vault: Vault) -> list[str]:
    """Sources a batch left partial because a step was queued for a model (2026-10-03:
    a new library's 284 sources, read before any model was chosen there)."""
    return [i["id"] for i in StagingStore(vault).items("source", "partial")
            if "queued" in ((i.get("processing") or {}).get("stages") or {}).values()]


def live(vault: Vault) -> str:
    """The batch running in this process for this vault, or ""."""
    with _GUARD:
        entry = _LIVE.get(str(vault.root))
    if entry and (entry[1] is None or entry[1].ident is None or entry[1].is_alive()):
        return entry[0]
    return ""


def latest(vault: Vault) -> str:
    runs = RunStore(vault)
    if not runs.folder.exists():
        return ""
    paths = sorted(runs.folder.glob("batch-*.jsonl"), key=lambda p: p.stat().st_mtime)
    return paths[-1].stem if paths else ""


def status(vault: Vault, run_id: str = "") -> dict[str, Any]:
    """The banner's view: what runs, where it is, and what waits for the next run."""
    run_id = run_id or latest(vault)
    out: dict[str, Any] = {"waiting": len(waiting(vault)), "running": live(vault),
                           "waiting_on_model": len(waiting_on_model(vault))}
    # OP1 (W7, 2026-11-21): a finished batch's sources are read, not yet in the library.
    accepting = StagingStore(vault).awaiting_acceptance()
    if accepting["count"]:
        out["awaiting_acceptance"] = accepting
    if not run_id:
        return out
    events = RunStore(vault).events(run_id)
    items = events[0].get("items", [])
    stages_by_item: dict[str, dict[str, str]] = {}      # grouped once: not items x events
    for e in events:
        if e["type"] == "done":
            stages_by_item.setdefault(e["item"], {})[e["stage"]] = e["status"]
    finished = {e["item"]: e for e in events if e["type"] == "item"}
    last = events[-1]
    state = last["type"] if last["type"] in ("finished", "cancelled", "failed") else (
        "running" if run_id == out["running"] else "interrupted")
    current = next(({"item": e["item"], "stage": e["stage"],
                     **({"detail": e["detail"]} if e["type"] == "progress" else {})}
                    for e in reversed(events) if e["type"] in ("done", "stage", "progress")), {})
    out.update(run=run_id, status=state, total=len(items), processed=len(finished),
               current=current if state == "running" else {},
               items=[{"id": i, **({"status": finished[i]["status"],
                                     "coverage": finished[i].get("coverage", "")}
                                    if i in finished else {"status": "processing"}),
                       "stages": dict(stages_by_item.get(i, {}))} for i in items])
    if last["type"] in ("cancelled", "failed"):
        out["detail"] = last.get("detail", "")
    return out


def start(ctx: Context, requested_by: str, resume: str = "",
          background: bool = False, retry_waiting: bool = False,
          item_ids: list[str] | None = None) -> dict[str, Any]:
    """Begin the approved batch, or resume an interrupted one. Idempotent: while one runs,
    another start reports it and does nothing. `retry_waiting` first puts back the sources
    whose steps waited for a model: their finished steps carry over, so only the waiting
    ones run."""
    # Reserve the approved set and write the start record in one short actor
    # operation, then release the actor before any stage/provider work. Never
    # wait on the actor while holding _GUARD in the calling thread.
    reservation = []
    def begin():
        result = _begin(ctx, requested_by, resume, retry_waiting, item_ids)
        if not isinstance(result, dict):
            reservation.append(result[0])
        return result

    try:
        prepared = _commit(ctx, begin)
    except Exception:
        # A successful state write followed by failed final audit logging is
        # ambiguous, not a live worker. Leave its durable run resumable, but
        # never strand the process-local reservation forever.
        with _GUARD:
            entry = _LIVE.get(str(ctx.vault.root))
            if reservation and entry and entry[0] == reservation[0] and entry[1] is None:
                _LIVE.pop(str(ctx.vault.root), None)
        raise
    if isinstance(prepared, dict):
        return prepared
    run_id, items, cancel = prepared
    vault = ctx.vault
    # The person approved exactly this set for ingestion; the stages below are that decision
    # carried out, so they are not asked about again source by source. Only this worker's
    # context holds the grant, and only for the tools the stages call.
    # A commission is bound to the authenticated Core session that granted it.
    # Carry that session only for the already-verified commissioned worker;
    # uncommissioned batch execution retains its historical sessionless context.
    worker_extras = dict(ctx.extras)
    commissioned_batch = bool(ctx.extras.get("commission_id") and item_ids is not None)
    if commissioned_batch:
        # The caller's publication review was checked for process_approved itself. Do not
        # propagate that per-call marker to stage tools; each nested action recomputes its
        # own provenance guard from the still-tainted session and the exact stage scope.
        worker_extras.pop("_publication_review", None)
    worker_ctx = Context(tier=ctx.tier, vault=vault,
                         session=ctx.session if commissioned_batch else None,
                         extras={
        **worker_extras, "cancel": cancel, "_batch_run": run_id,
        "workflow_grant": {"label": f"approved ingestion {run_id}", "tools": STAGE_TOOLS}})
    if background:
        thread = threading.Thread(target=_run, args=(worker_ctx, run_id, items, cancel),
                                  daemon=True, name=f"batch-{run_id}")
        with _GUARD:
            _LIVE[str(vault.root)] = (run_id, thread, cancel)
        try:
            thread.start()
        except Exception:
            with _GUARD:
                _LIVE.pop(str(vault.root), None)
            raise
        return {"started": True, "run": run_id, "items": items, "status": "running"}
    try:
        _run(worker_ctx, run_id, items, cancel)
    finally:
        with _GUARD:
            _LIVE.pop(str(vault.root), None)
    return {"started": True, **status(vault, run_id)}


def _begin(ctx: Context, requested_by: str, resume: str,
           retry_waiting: bool, item_ids: list[str] | None = None
           ) -> dict[str, Any] | tuple[str, list[str], threading.Event]:
    vault = ctx.vault
    runs = _Runs(ctx)
    with _GUARD:
        running = live(vault)
        if running:
            return {"started": False, "already_running": running, **status(vault, running)}
        if retry_waiting and not resume:
            store = StagingStore(vault)
            for item_id in waiting_on_model(vault):
                item = store.load(item_id)
                item["status"] = "approved"
                item.setdefault("history", []).append(
                    {"decision": "retry_waiting", "by": requested_by, "at": now_iso()})
                _update_item(ctx, item_id, lambda fresh, item=item: fresh.update(
                    status=item["status"], history=item["history"]))
        if resume:
            if item_ids is not None:
                raise ValueError("a resumed batch uses its recorded item set")
            events = runs.events(resume)
            if events[0].get("kind") != "batch" or events[0].get("name") != NAME:
                raise TypeError("resume must name an approved-source batch, not another workflow")
            if events[-1]["type"] in ("finished", "cancelled") and not _unfinished(vault, resume):
                return {"started": False, "detail": f"{resume} has nothing left to do"}
            run_id, items = resume, events[0].get("items", [])
            runs.append(run_id, {"type": "resumed", "by": requested_by})
        else:
            if item_ids is None:
                items = waiting(vault)
            else:
                if not ctx.extras.get("commission_id"):
                    from .rules import Refusal
                    raise Refusal("COMMISSION_SCOPE", "an explicit batch item set requires a commission")
                from .commissions import CommissionStore, commissioned_batch_source_ids
                commission = CommissionStore(vault).authorize(
                    ctx, decision="start_batch", tool="process_approved",
                    process=str(ctx.extras.get("commission_process") or ""),
                    inputs_digest=str(ctx.extras.get("commission_inputs_digest") or ""))
                requested = [str(value) for value in item_ids]
                if not requested or len(requested) != len(set(requested)) or \
                        sorted(requested) != commissioned_batch_source_ids(vault, commission, requested):
                    from .rules import Refusal
                    raise Refusal("COMMISSION_SCOPE", "the approved batch items changed or exceed the pinned folder")
                available = set(waiting(vault))
                if not set(requested).issubset(available):
                    from .rules import Refusal
                    raise Refusal("COMMISSION_SCOPE", "a commissioned source is no longer approved")
                items = requested
            if not items:
                return {"started": False, "waiting": 0, "detail": "nothing is approved"}
            run_id = f"batch-{now_iso()[:10]}-{secrets.token_hex(3)}"
            runs.append(run_id, {"type": "started", "name": NAME, "kind": "batch",
                                 "items": items, "requested_by": requested_by,
                                 "settings": run_settings(ctx)})
            for item_id in items:
                _update_item(ctx, item_id, lambda fresh: fresh.update(status="processing", batch=run_id))
        cancel = ctx.extras.get("cancel") or threading.Event()
        _LIVE[str(vault.root)] = (run_id, None, cancel)
    return run_id, items, cancel


def cancel(vault: Vault) -> dict[str, Any]:
    with _GUARD:
        entry = _LIVE.get(str(vault.root))
    if not entry:
        return {"cancelling": "", "detail": "no batch is running"}
    entry[2].set()
    return {"cancelling": entry[0]}


def _unfinished(vault: Vault, run_id: str) -> list[str]:
    events = RunStore(vault).events(run_id)
    finished = {e["item"] for e in events if e["type"] == "item"}
    return [i for i in events[0].get("items", []) if i not in finished]


def _partial_ticket(ctx: Context, run_id: str, items: list[str]) -> None:
    """A run that leaves sources partial raises one ticket for the run (unmet items are held with
    their tickets, and the rest go on). It is one per run, not one
    per source, so a large run never floods the agenda; each source is still listed in Staging, and in
    the agenda's `awaiting_acceptance`. The Core's own recheck closes an earlier run's ticket once none
    of its sources is partial any more (approved again and finished, accepted, or rejected). A ticket
    never stops or fails the run."""
    try:
        from .tickets import TicketStore
        store, tickets = StagingStore(ctx.vault), TicketStore(ctx.vault)

        def status(item_id: str) -> str:
            try:
                return str(store.load(item_id).get("status") or "")
            except (OSError, TypeError, ValueError, KeyError):
                return ""

        def write() -> None:
            for ticket in tickets.all(open_only=True):
                if ticket["class"] == "reserved_decision" and ticket["scope"].startswith("ingestion:"):
                    # A held "approve and begin" (tools.folders.ingestion_begin): once none of its
                    # sources is still staged, the person has decided them, here or in Staging.
                    listed = (ticket.get("evidence") or {}).get("items") or []
                    if listed and not any(status(i) == "staged" for i in listed):
                        tickets.close(ticket["id"], "core-recheck", "its sources were decided")
                    continue
                if ticket["class"] != "partial_or_unmet" or not ticket["scope"].startswith("batch:") \
                        or ticket["scope"] == f"batch:{run_id}":
                    continue
                listed = (ticket.get("evidence") or {}).get("items") or []
                if listed and not any(status(i) == "partial" for i in listed):
                    tickets.close(ticket["id"], "core-recheck", "none of its sources is partial now")
            partial = [i for i in items if status(i) == "partial"]
            if partial:
                tickets.ensure("partial_or_unmet", f"batch:{run_id}", opened_by="batch",
                               summary=f"{len(partial)} of {len(items)} source(s) in {run_id} were read with "
                                       f"gaps: approve them again to run only what is unfinished, or accept "
                                       f"them with partial coverage",
                               evidence={"run": run_id, "items": partial[:200]})
        _commit(ctx, write, targets=(tickets.path,))
    except Exception:                                    # noqa: BLE001 - a ticket never fails the run
        pass


def _run(ctx: Context, run_id: str, items: list[str], cancel: threading.Event) -> None:
    runs, store = _Runs(ctx), StagingStore(ctx.vault)
    try:
        done = {(e["item"], e["stage"]): e for e in runs.events(run_id) if e["type"] == "done"}
        finished = {e["item"] for e in runs.events(run_id) if e["type"] == "item"}
        last = ""
        route = _route_identity(ctx) + (":optical-all-pages-v1" if optical_all_pages(ctx) else "")
        for item_id in items:
            if item_id in finished:
                continue
            from . import usage_log
            if usage_log.budget(ctx.vault)["over"]:       # a ceiling the person set: stop, resumable
                runs.append(run_id, {"type": "cancelled", "detail": "the library's budget ceiling "
                                     "([budget] ceiling_usd) was reached; raise it to resume"})
                return
            results: dict[str, dict[str, Any]] = {}
            prior = (store.load(item_id).get("processing") or {})
            stages = FOLDER_STAGES if store.load(item_id).get('kind') == 'folder' else STAGES
            reran = set()
            for stage, fn in stages:
                current = store.load(item_id)
                _assert_active(ctx, current)
                own = OWN_FILES.get(stage, ())
                # Taken before the stage runs: a later read would see later bytes.
                before = _source_identity(ctx.vault, current, own)
                key = _stage_key(_keyed_identity(ctx.vault, current, stage, stages), stage, route)
                logged = done.get((item_id, stage))
                # Independent stages keep their receipts across partial retries; a stage runs
                # again when one it depends on did (standard/stages.yaml `after`).
                dependencies = CONTRACT.dependencies()
                changed_input = bool(reran.intersection(dependencies.get(stage, ())))
                # `not_applicable` is decided by the stage's inputs, which the key holds, so it is
                # reused like `complete` (M5 planted cases: a resume re-ran `relate` for a source with
                # nothing to relate, and so the review that depends on it).
                if (not changed_input and logged and logged.get("key") == key
                        and logged.get("status") in REUSABLE):
                    results[stage] = logged
                    continue
                if not changed_input and (prior.get("stages") or {}).get(stage) in REUSABLE and \
                        (prior.get("keys") or {}).get(stage) == key:  # an earlier run's, same input
                    results[stage] = {"status": prior["stages"][stage], "carried": prior.get("run", ""),
                                      "key": key,
                                      **({"coverage": prior["read_coverage"]}
                                         if stage == "read" and prior.get("read_coverage")
                                         else {})}
                    continue
                if cancel.is_set():
                    runs.append(run_id, {"type": "cancelled",
                                         "detail": f"cancelled after {last or 'the start'}"})
                    return
                reran.add(stage)
                runs.append(run_id, {"type": "stage", "item": item_id, "stage": stage})
                # A long step says how far it has got (the PDF clean-up's parts), so the
                # banner never sits on one stage for minutes with nothing to show.
                ctx.extras["progress"] = (lambda detail, i=item_id, s=stage: runs.append(
                    run_id, {"type": "progress", "item": i, "stage": s, "detail": detail}))
                # A stage may call only its declared tools (standard/stages.yaml). Another call
                # is recorded in the run log, and refused once `enforce: refuse` is set.
                ctx.extras["stage_guard"] = stage_contracts.guard(
                    CONTRACT, stage, lambda st, tool, i=item_id: runs.append(
                        run_id, {"type": "stage_tool_outside", "item": i, "stage": st, "tool": tool}))
                try:
                    result = fn(ctx, store.load(item_id))
                except Exception as exc:                      # noqa: BLE001 - one item
                    result = {"status": "failed", "reason": f"{type(exc).__name__}: {exc}"}
                finally:
                    ctx.extras.pop("stage_guard", None)
                gate = CONTRACT.stage(stage)
                try:
                    left = store.load(item_id)
                except (OSError, TypeError, ValueError):
                    left = {}
                unmet = [problem for check in (gate.gate if gate else ())
                         if (problem := stage_contracts.GATES[check](result, left))]
                if unmet:
                    result = {**result, "gate": unmet}
                # The source changed while this stage waited (a model, a fetch): what
                # it produced describes the old input and must not count as done.
                if result.get("status") == "complete":
                    try:
                        after = store.load(item_id)
                    except (OSError, TypeError, ValueError):
                        after = None
                    if after is None or _source_identity(ctx.vault, after, own) != before:
                        result = {"status": "stale", "was": "complete",
                                  "reason": "the item's source changed while this stage ran; "
                                            "run the batch again to read it as it is now"}
                result = {**result, "key": key}
                runs.append(run_id, {"type": "done", "item": item_id, "stage": stage,
                                     **result})
                results[stage] = result
                last = f"{item_id}: {stage}"
                if result["status"] == "failed":
                    break
            if cancel.is_set():
                runs.append(run_id, {"type": "cancelled", "detail": f"cancelled after {last or 'the start'}"})
                return
            _commit(ctx, lambda: _finish_item(store, runs, run_id, item_id, results),
                    targets=(store.path(item_id), runs.path(run_id)))
        runs.append(run_id, {"type": "finished"})
        _partial_ticket(ctx, run_id, items)
    except Exception as exc:
        # A closed writer must not trigger a direct append after the Core has
        # released its vault. The already committed run remains interrupted
        # if even this terminal diagnostic cannot be admitted.
        try:
            runs.append(run_id, {"type": "failed", "detail":
                f"processing interrupted ({type(exc).__name__}); review the item and resume"})
        except Exception:
            pass
    finally:
        with _GUARD:
            entry = _LIVE.get(str(ctx.vault.root))
            if entry and entry[0] == run_id and entry[1] is not None:
                _LIVE.pop(str(ctx.vault.root), None)


def _finish_item(store: StagingStore, runs: RunStore, run_id: str, item_id: str,
                 results: dict[str, dict[str, Any]]) -> None:
    item = store.load(item_id)
    if item.get("status") != "processing" or item.get("batch") != run_id:
        raise TypeError("the person's staged-item decision changed; processing did not replace it")
    failed = next((s for s, r in results.items() if r.get("status") == "failed"), "")
    incomplete = [f"{s}: {r.get('reason') or r['status']}" for s, r in results.items()
                  if r.get("status") in ("partial", "queued", "skipped", "stale", "uncertain")]
    coverage = (results.get("read") or {}).get("coverage", "")
    item["processing"] = {"run": run_id, "at": now_iso(),
                          "stages": {s: r.get("status") for s, r in results.items()},
                          # MF-020: what each completion was for, so only the same input reuses it.
                          "keys": {s: r["key"] for s, r in results.items()
                                   if r.get("status") in REUSABLE and r.get("key")},
                          "coverage": "full" if not incomplete and not failed else
                          (f"partial {coverage}" if coverage else "partial"),
                          **({"read_coverage": coverage} if coverage else {}),
                          **({"effect_uncertainty": {stage: result["effect_uncertainty"]
                             for stage, result in results.items()
                             if result.get("status") == "uncertain" and
                             isinstance(result.get("effect_uncertainty"), dict)}}
                             if any(result.get("status") == "uncertain" for result in results.values()) else {}),
                          **({"not_examined": incomplete} if incomplete else {}),
                          **({"publication": results["publish"]["publication"]}
                             if (results.get("publish") or {}).get("publication") else {})}
    if item.get('kind') == 'folder':
        item['processing']['coverage'] = 'metadata only; content not examined'
        item['processing']['not_examined'] = ['source content', *incomplete]
    if failed:
        item.update(status="failed", failure={"stage": failed, "reason": results[failed].get(
            "reason", ""), "at": now_iso()})
    else:
        item["status"] = "partial" if incomplete else "enriched"
    item.setdefault("history", []).append({"decision": item["status"], "at": now_iso(),
                                           "batch": run_id})
    store.save(item)
    runs.append(run_id, {"type": "item", "item": item_id, "status": item["status"],
                         "coverage": item["processing"]["coverage"]})


def _folder_validate(ctx, item):
    from .folder_review import FolderReview
    FolderReview(ctx.vault).validate(item)
    return dict(status='complete', evidence=item['inventory_evidence'])


def _folder_describe(ctx, item):
    from . import clerk
    from .folder_review import FolderReview
    from .tools.staging import clerk_endpoint
    endpoint = clerk_endpoint(ctx)
    from .folder_review import production_drafting
    if not isinstance(endpoint, clerk.Scripted) and not production_drafting(ctx.vault):
        return dict(status='queued', reason='production folder drafting disabled pending owner qualification approval')
    preconditions = _item_precondition(ctx, item)
    described = FolderReview(ctx.vault).draft(item['id'], endpoint, approved=True, persist=False)
    def save():
        fresh = StagingStore(ctx.vault).load(item['id'])
        _assert_active(ctx, fresh)
        fresh.update(description=described['description'], sensitivity=described['sensitivity'])
        StagingStore(ctx.vault).save(fresh)
    _commit(ctx, save, targets=(StagingStore(ctx.vault).path(item['id']),), preconditions=preconditions)
    return dict(status='complete', content_status='not examined')


def _folder_data(ctx, item):
    from .folder_intake import save_dik
    from .dik import path_for
    _commit(ctx, lambda: save_dik(ctx.vault, item), targets=(path_for(ctx.vault, item['id']),),
            preconditions=_item_precondition(ctx, item))
    return dict(status='complete', content_status='not examined')


FOLDER_STAGES = (('folder_validate', _folder_validate), ('folder_describe', _folder_describe),
                 ('folder_data', _folder_data))


def _check_declared_stages() -> None:
    """The stages that run are exactly the stages declared (the Core does not start otherwise)."""
    for kind, coded in (("source", STAGES), ("folder", FOLDER_STAGES)):
        declared = [stage.name for stage in CONTRACT.pipelines.get(kind, ())]
        if declared != [name for name, _fn in coded]:
            raise stage_contracts.StageDefinitionError(
                f"stages.yaml {kind} stages {declared} differ from the batch's {[n for n, _ in coded]}")


_check_declared_stages()
