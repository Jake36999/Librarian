"""Clean a PDF's mechanically-extracted text into readable markdown
(pdf_markdown.py) - the step V1 ran before a book's text ever reached intake,
ported forward as its own tool rather than folded silently into every PDF's
ingestion (that would change ingestion's cost for every vault without anyone
having decided it should)."""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor

from .. import ocr, pdf_markdown, text, usage_log
from ..registry import Card, Context, tool
from ..conversions import ConversionStore
from ..file_access import connected_read_path


@tool("pdf_to_markdown", tier="contribute", effect="write", scope="session", open_world=True,
      returns=("path", "pages", "batches"),
      card=Card("Clean a PDF's mechanically-extracted text into readable markdown, written "
                "as generated library work under .librarian/conversions/",
                "a PDF's raw extraction is full of broken line-wraps, running headers/footers "
                "and page numbers, and a clean copy would help both the person and the model "
                "read it",
                "Reformats only - never summarises, shortens or adds anything not in the "
                "source. The model is the library's [services] cleanup setting (default "
                "deepseek-ai/DeepSeek-V4-Flash-0731 on DeepInfra), never its [clerk] route"))
def pdf_to_markdown_tool(ctx: Context, file: str, staged_item: str = "") -> dict:
    """Generated text remains hidden and reusable even after source acceptance.

    `staged_item` is retained for existing approved batch callers.
    """
    path = connected_read_path(ctx.vault, file)
    if not path.is_file():
        raise TypeError(f"{file!r} is not a file inside this vault")
    if path.suffix.lower() != ".pdf":
        raise TypeError(f"{file!r} is not a PDF")
    store = ConversionStore(ctx.vault)
    provider, model = pdf_markdown.route(ctx.vault)          # [services] cleanup, else the default
    request = store.request(path, 'pdf_markdown:page-anchors-v2:' + model)
    cached = store.find(request)
    if cached is not None:
        return cached
    legacy = store.find(store.request(path, 'pdf_markdown:v1:' + model))
    if legacy is not None:
        return {**legacy, 'page_mapping': 'unverified'}
    result = text.extract(path, ctx.vault.derived / "text")
    if result.error:
        raise TypeError(result.error)
    if not any(p.strip() for p in result.pages):
        raise TypeError(f"{file!r} has no extractable text (a scanned PDF needs OCR first)")
    anchored = [f'[page {n}]\n{page}' for n, page in enumerate(result.pages, 1)]
    if usage_log.budget(ctx.vault)["over"]:
        raise TypeError("the library's budget ceiling was reached; no cleanup was run")

    has_ceiling = isinstance(ctx.vault.setting("budget", "ceiling_usd"), (int, float))

    def _reserve_cleanup(_idx: int, batch: str):
        if not has_ceiling:
            return None
        rate_card = None
        if "deepinfra" in str(provider).casefold():
            from .. import deepinfra_api

            pricing = deepinfra_api.model_pricing(model)
            if not pricing.get("ok"):
                raise usage_log.UnpricedModelError(
                    f"cannot reserve PDF cleanup for {model}: "
                    f"{pricing.get('error') or 'live model pricing is unavailable'}"
                )
            rate_card = {
                "price_input_per_1m": pricing["usd_per_mtok_in"],
                "price_output_per_1m": pricing["usd_per_mtok_out"],
            }
        est = usage_log.estimate_call_usd(
            ctx.vault,
            role="cleanup",
            model=model,
            input_chars=len(batch),
            max_tokens=pdf_markdown.REASONING_FLOOR + max(2000, int(len(batch) * 0.6)),
            provider=provider,
            rate_card=rate_card,
        )
        return usage_log.reserve_budget(
            ctx.vault, estimate_usd=est, role="cleanup", task="pdf_to_markdown", model=model, host=provider
        )

    def _cleanup_actual(usage: dict) -> float | None:
        actual = usage.get("estimated_cost_usd", usage.get("estimated_cost"))
        if not isinstance(actual, (int, float)) or isinstance(actual, bool):
            prices = usage_log._cleanup_prices(ctx.vault)
            if prices is not None and (usage.get("input_tokens") or usage.get("output_tokens")):
                actual = ((usage.get("input_tokens") or 0) * prices[0]
                          + (usage.get("output_tokens") or 0) * prices[1]) / 1e6
        return actual if isinstance(actual, (int, float)) and not isinstance(actual, bool) else None

    def _finish_cleanup(_idx: int, token, usage: dict | None, exc: BaseException | None) -> None:
        if token is None:
            return
        if exc is not None and usage_log.dispatch_claim_not_acquired(exc):
            # This callback did not acquire or execute the provider attempt; preserve the
            # first caller's reservation and dispatch owner untouched.
            return
        if exc is None:
            u = usage or {}
            actual = _cleanup_actual(u)
            usage_log.settle_budget(
                ctx.vault,
                token["id"],
                actual_usd=actual,
                outcome="charged",
                request_id=str(u.get("request_id") or ""),
                accounted_actual=isinstance(actual, (int, float)) and not isinstance(actual, bool),
            )
        else:
            from ..providers import ProviderError, provider_failure_category
            cat = provider_failure_category(exc) if isinstance(exc, ProviderError) else "unknown"
            if cat in ("credentials", "route_configuration", "local_environment", "provider_rejected", "provider_rate_limited"):
                usage_log.release_budget(ctx.vault, token["id"], why=cat)
            else:
                usage_log.settle_budget(ctx.vault, token["id"], outcome="unknown")

    def spent(usage):
        data = dict(usage or {})
        reservation = data.pop("_librarian_reservation", None)
        actual = _cleanup_actual(data)
        usage_log.record_call(ctx.vault, role="cleanup", task="pdf_to_markdown", model=model,
                              host=provider, tokens_in=data.get("input_tokens"),
                              tokens_out=data.get("output_tokens"), usd=actual,
                              request_id=str(data.get("request_id") or ""),
                              reservation=reservation if isinstance(reservation, dict) else None)
    try:
        markdown, batches = pdf_markdown.clean_document(
            anchored,
            ctx.extras.get("pdf_endpoint") or pdf_markdown.endpoint(ctx.vault),
            progress=ctx.extras.get("progress"),
            on_usage=spent,
            reserve_batch=_reserve_cleanup,
            finish_batch=_finish_cleanup,
            dispatch_batch=lambda _idx, token, operation: (
                usage_log.run_budget_dispatch(ctx.vault, token["id"], operation)
                if token is not None else operation()
            ),
        )
    except usage_log.BudgetCeilingError as exc:
        raise TypeError(str(exc)) from exc
    return store.save(request, markdown, pages=len(result.pages), batches=batches)


@tool("ocr_pdf", tier="contribute", effect="write", scope="session", open_world=True, orchestrates=True,
      returns=("path", "pages", "needed", "read", "errors", "model"),
      card=Card("Read a PDF's pages that have no text layer (a scan) with the library's OCR "
                "model, into one markdown text", "a PDF was flagged needs_ocr",
                "Pages with text keep their own; only image-only pages are sent, each as one "
                "call to the OCR model chosen in Settings -> Connections (slot 4). With none "
                "chosen it refuses rather than use a chat model"))
def ocr_pdf_tool(ctx: Context, file: str, staged_item: str = "",
                 max_pages: int = ocr.MAX_PAGES, all_pages: bool = False) -> dict:
    path = connected_read_path(ctx.vault, file)
    if not path.is_file():
        raise TypeError(f"{file!r} is not a file inside this vault")
    if path.suffix.lower() != ".pdf":
        raise TypeError(f"{file!r} is not a PDF")
    reader = ocr.endpoint(ctx.vault, ctx.extras)
    if reader is None:
        raise TypeError("no OCR model is chosen for this library: Settings -> Connections, "
                        "slot 4")
    store = ConversionStore(ctx.vault)
    request = store.request(path, 'ocr:v3-visual:' + str(all_pages) + ':' + str(getattr(reader, 'name', '')) + ':' + str(max_pages))
    def commit(fn):
        from ..conversions import file_sha256
        from ..rules import Refusal
        def checked():
            if file_sha256(path) != request.original_sha256:
                raise Refusal("EVIDENCE_IS_NEVER_EDITED", "Original PDF changed during OCR; retry from its current bytes")
            return fn()
        writer = ctx.extras.get("vault_writer")
        return writer.submit(checked, caller="ocr-conversion") if writer is not None else checked()
    cached = commit(lambda: store.find(request))
    if cached is not None and cached.get("read", 0) >= cached.get("needed", 0) and not cached.get("errors"):
        return cached
    page_requests = {}
    cached_pages = {}
    extracted = commit(lambda: text.extract(path, ctx.vault.derived / "text"))
    for i in range(len(extracted.pages)):
        page_request = store.request(path, request.method + ':page:' + str(i))
        page_requests[i] = page_request
        held = commit(lambda: store.find(page_request))
        if held is not None:
            # The page conversion is published before its reservation is settled. If
            # settlement's fsync failed after the append, retry must confirm that same
            # transition before it can treat the cached paid result as complete.
            response = held.get('response') if isinstance(held.get('response'), dict) else {}
            reservation_id = str(response.get('_librarian_reservation_id') or '')
            if reservation_id:
                usage = response.get('usage') if isinstance(response.get('usage'), dict) else {}
                actual = usage.get('estimated_cost_usd', usage.get('estimated_cost'))
                usage_log.settle_budget(
                    ctx.vault, reservation_id,
                    actual_usd=actual if isinstance(actual, (int, float)) else None,
                    outcome='charged', request_id=str(response.get('request_id') or ''),
                    accounted_actual=isinstance(actual, (int, float)) and not isinstance(actual, bool),
                )
            cached_pages[i] = (ctx.vault.root / held['path']).read_text(encoding='utf-8')
    pending_writes = []
    ocr_model = getattr(reader, "name", "")
    has_ceiling = isinstance(ctx.vault.setting("budget", "ceiling_usd"), (int, float))

    def _reserve_ocr(_idx: int, png: bytes):
        if not has_ceiling:
            return None
        route = getattr(reader, "route", None)
        provider = str(getattr(route, "host_id", "") or getattr(reader, "provider", ""))
        if "deepinfra" in provider.casefold():
            provider = "deepinfra"
        rate_card = getattr(reader, "rate_card", None)
        if provider == "deepinfra":
            from .. import deepinfra_api

            pricing = deepinfra_api.model_pricing(ocr_model)
            if not pricing.get("ok"):
                raise usage_log.UnpricedModelError(
                    f"cannot reserve OCR for {ocr_model}: "
                    f"{pricing.get('error') or 'live model pricing is unavailable'}"
                )
            rate_card = {
                "price_input_per_1m": pricing["usd_per_mtok_in"],
                "price_output_per_1m": pricing["usd_per_mtok_out"],
            }
        # Treat encoded image bytes as text for an intentionally high estimate.
        # OCR may issue a second request after a truncated first response.
        encoded_chars = len(base64.b64encode(png)) + len("data:image/png;base64,")
        est = usage_log.estimate_call_usd(
            ctx.vault,
            role="ocr",
            model=ocr_model,
            input_chars=len(ocr.PROMPT) + encoded_chars + 512,
            max_tokens=int(getattr(reader, "max_output_tokens", 8000) or 8000),
            provider=provider,
            attempts=2,
            rate_card=rate_card,
        )
        return usage_log.reserve_budget(ctx.vault, estimate_usd=est, role="ocr", task="page", model=ocr_model)

    def _finish_ocr(_idx: int, token, metadata: dict | None, exc: BaseException | None) -> None:
        if token is None:
            return
        if exc is not None and usage_log.dispatch_claim_not_acquired(exc):
            # Do not close the reservation owned by the first dispatch caller.
            return
        if exc is None:
            meta = metadata or {}
            u = meta.get("usage") or {}
            actual = u.get("estimated_cost_usd", u.get("estimated_cost"))
            usage_log.settle_budget(
                ctx.vault,
                token["id"],
                actual_usd=actual if isinstance(actual, (int, float)) else None,
                outcome="charged",
                request_id=str(meta.get("request_id") or ""),
                accounted_actual=isinstance(actual, (int, float)) and not isinstance(actual, bool),
            )
        else:
            from ..providers import ProviderError, provider_failure_category
            cat = provider_failure_category(exc) if isinstance(exc, ProviderError) else "unknown"
            if cat in ("credentials", "route_configuration", "local_environment", "provider_rejected", "provider_rate_limited"):
                usage_log.release_budget(ctx.vault, token["id"], why=cat)
            else:
                usage_log.settle_budget(ctx.vault, token["id"], outcome="unknown")

    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="ocr-page-commit") as persistence:
        def save_page(i, value, page_meta=None):
            metadata = page_meta if page_meta is not None else getattr(reader, 'last_response', {})
            metadata = dict(metadata) if isinstance(metadata, dict) else {}
            usage = (metadata or {}).get('usage') or {}
            usage_log.record_call(ctx.vault, role='ocr', task='page', model=ocr_model,
                                  tokens_in=usage.get('prompt_tokens'), tokens_out=usage.get('completion_tokens'),
                                  # The same key order _finish_ocr settles with (N1: once).
                                  usd=usage.get('estimated_cost_usd', usage.get('estimated_cost')),
                                  request_id=str((metadata or {}).get('request_id') or ''),
                                  reservation=({"id": metadata["_librarian_reservation_id"]}
                                               if metadata.get("_librarian_reservation_id") else None))
            pending_writes.append(persistence.submit(commit, lambda: store.save(
                page_requests[i], value, pages=1, page_number=i + 1,
                model=ocr_model, response=metadata)))
            # Bound buffered page text while allowing capture to overlap a busy writer.
            if len(pending_writes) >= max(4, 4 * int(getattr(reader, "concurrency", 1))):
                pending_writes.pop(0).result()
        got = ocr.read_pdf(ctx.vault, path, reader, max_pages, all_pages=all_pages,
                           cached_pages=cached_pages, on_page=save_page, extracted=extracted,
                           keep_going=lambda: not usage_log.budget(ctx.vault)['over'],
                           reserve_page=_reserve_ocr, finish_page=_finish_ocr,
                           dispatch_page=lambda _idx, token, operation: (
                               usage_log.run_budget_dispatch(ctx.vault, token["id"], operation)
                               if token is not None else operation()
                           ))
        for future in pending_writes:
            future.result()
    markdown = got.pop('markdown')
    pages = got.pop('pages')
    return commit(lambda: store.save(request, markdown, pages=pages, **got))
