"""Read located conversion sections and original pages; no model/OCR per access."""
from __future__ import annotations
import hashlib
from typing import Literal

from .. import access
from ..conversions import ConversionStore, file_sha256
from ..read_access import bounded_pages, project_pages, source_path, ROUTE
from ..registry import Card, Context, tool
from ..rules import Refusal


@tool('request_raw_source_access', tier='contribute', effect='write', scope='session',
      card=Card('Ask a person for one raw source read by this session and bound route',
                'a tier-1 or tier-2 task needs raw access instead of the located section route',
                'No read occurs until approved. Bound to bytes, arguments, route and tier; never clears publication taint.'))
def request_raw_source_access(ctx: Context, tool_name: str, arguments: dict, recipient_tier: int = 0) -> dict:
    from ..read_access import request_raw
    return request_raw(ctx, tool_name, arguments, recipient_tier)


@tool('source_verification_plan', tier='consult', effect='read',
      card=Card('Prepare two tier-2 tasks or one tier-1 task to compare a located conversion section with original PDF pages',
                'after a paper graph section supplies its original SHA, page range and corpus revision',
                'Run dispatch_plan(plan, dry_run=True) first. The plan rechecks section, original bytes and revision; it never requests a whole document.'))
def source_verification_plan(ctx: Context, source: str, claim: str, graph_id: str,
                             document: str, section_id: int, tier: Literal[1, 2] = 2,
                             server: str = '') -> dict:
    from ..source_verification import make_plan
    from .plan_dispatch import _call_external
    mcp = ctx.extras.get('mcp')
    candidates = []
    if mcp:
        for name, state in mcp.status().items():
            if (all(state.get(k) for k in ('enabled', 'accepted', 'connected'))
                    and state.get('library_enabled') is not False
                    and f'mcp__{name}__paper_get_section' in mcp.tool_names(name)):
                candidates.append(name)
    if not server and len(candidates) == 1:
        server = candidates[0]
    if server not in candidates:
        raise ValueError('PLAN_SERVER_UNAVAILABLE: name one accepted server with paper_get_section')
    result = _call_external(ctx, server, 'paper_get_section', {'graph_id': graph_id,
        'request': {'title': document, 'section_id': section_id, 'max_chars': 500}})
    body = result.get('result', result)
    provenance = body.get('provenance', {})
    location = provenance.get('location', {}) if isinstance(provenance, dict) else {}
    start, end = location.get('page_start'), location.get('page_end')
    revision = body.get('context', {}).get('corpus_revision')
    if (body.get('section_id') != section_id or not revision
            or type(start) is not int or type(end) is not int or not 1 <= start <= end <= start + 7):
        raise ValueError('PLAN_SOURCE_SCOPE: select a graph section with 1–8 original pages and a corpus revision')
    original = source_path(ctx, source)
    if file_sha256(original) != provenance.get('source_sha256'):
        raise ValueError('PLAN_SOURCE_SCOPE: original bytes differ from the graph source')
    return {'plan': make_plan(server=server, graph_id=graph_id, document=document,
        section_id=section_id, corpus_revision=revision, source=source,
        pages=list(range(start, end + 1)), claim=claim, tier=tier), 'based_on': 'evidence_to_claim_check',
        'next': 'dispatch_plan with dry_run=true; model dispatch requires its normal route and qualification gates'}


@tool('verify_source_pages', tier='consult', effect='read',
      returns=('pages', 'source', 'claim_verification', 'allocation'),
      card=Card('Read 1–8 located pages of the original PDF to check a claim',
                'after catalogue → graph → conversion section',
                'No OCR or model call. Reports the original pages and literal quote presence; does not verify a scientific claim.'))
def verify_source_pages(ctx: Context, source: str, pages: list[int], claim: str) -> dict:
    pages = bounded_pages(pages)
    path = source_path(ctx, source)
    if path.suffix.lower() != '.pdf':
        raise TypeError('Original-page verification requires a PDF; do not invent pages for other formats')
    from pypdf import PdfReader
    with path.open('rb') as handle:
        reader = PdfReader(handle)
        if any(p > len(reader.pages) for p in pages):
            raise TypeError('A selected page is outside the original PDF')
        units = [(n, reader.pages[n - 1].extract_text() or '') for n in pages]
    authorship = access._native_authorship(ctx, str(path))
    return project_pages(ctx, units, source=str(path), original_sha256=file_sha256(path),
        authorship=authorship, original_pages_read=True, claim_excerpt=claim[:200],
        claim_sha256=hashlib.sha256(claim.encode()).hexdigest(),
        claim_verification='not_performed',
        literal_quote_present=bool(claim.strip()) and claim.strip() in '\n\n'.join(t for _, t in units),
        text_origin='original PDF text layer; no OCR', primary_source=True)


@tool('read_source_section', tier='consult', effect='read',
      returns=('pages', 'source', 'allocation'),
      card=Card('Read a located, bounded set of original-page sections from a cached full conversion',
                'after catalogue and graph lookup',
                'Generated text is not an original source. Next check the original with verify_source_pages.'))
def read_source_section(ctx: Context, source: str, pages: list[int]) -> dict:
    pages = bounded_pages(pages)
    path = source_path(ctx, source)
    store = ConversionStore(ctx.vault)
    sha = file_sha256(path)
    for entry in store._index()['items'].values():
        if entry.get('original_sha256') != sha:
            continue
        units = dict(store.page_units(entry['path']))
        if not units or any(p not in units for p in pages):
            continue
        if entry.get('errors') or entry.get('read', 0) < entry.get('needed', 0):
            continue
        return project_pages(ctx, [(p, units[p]) for p in pages], source=str(path),
            original_sha256=sha, authorship='generated', source_authorship=access._native_authorship(ctx, str(path)),
            conversion_evidence_id=entry['evidence_id'], primary_source=False,
            next='verify_source_pages', claim_verification='not_performed')
    raise Refusal('THIRD_PARTY_ROUTE_REQUIRED', 'Catalogue only: no complete page-anchored conversion matches this original; no OCR was run', {'route': ROUTE})


@tool('check_quote', tier='consult', effect='read',
      returns=('found', 'exact', 'match_mode', 'locator', 'excerpt', 'source_path', 'source_sha256'),
      card=Card('Verify whether a quote exists inside an accepted source or conversion without needing a model read route',
                'when checking a citation or performing a read-only cross-library verification',
                'Returns bounded context around a match plus locator and SHA-256; never returns full unrequested document text.'))
def check_quote(ctx: Context, source: str, quote: str,
                normalize_whitespace: bool = True, grant_id: str = '') -> dict:
    from ..library_grants import check_quote_in_vault

    def run(target: str) -> dict:
        return check_quote_in_vault(ctx.vault, target, quote,
                                    normalize_whitespace=normalize_whitespace,
                                    grant_id=grant_id)
    try:
        return _mark_card_only(ctx, run(source), quote, grant_id)
    except FileNotFoundError as exc:
        # A note name, as search and get_note give it, resolves through the
        # same index get_note uses; a grant names another library's path.
        path = '' if grant_id else _note_path(ctx, source)
        if not path:
            return {'found': False, 'error': type(exc).__name__, 'detail': str(exc)}
        try:
            return _mark_card_only(ctx, run(path), quote, grant_id)
        except (PermissionError, FileNotFoundError, ValueError) as inner:
            return {'found': False, 'error': type(inner).__name__, 'detail': str(inner)}
    except (PermissionError, ValueError) as exc:
        return {'found': False, 'error': type(exc).__name__, 'detail': str(exc)}


def _mark_card_only(ctx: Context, result: dict, quote: str, grant_id: str) -> dict:
    """Check a source note against its source passages too (F-B4-5, live B4 R2).

    A match only in the note's summary card (Bottom Line, Claim: drafted by a model)
    is not the source's words, so a draft refuses it as card-only: the check says so
    up front instead of 'verified'. And a quote of the source's own words (a captured
    abstract, the attached file) is found there although the note file lacks it."""
    rel = str(result.get('source_path') or '')
    if grant_id or not rel.lower().endswith('.md'):
        return result
    from .library import with_engine
    from .sessions import _normal, _note_source_passages, _quote_miss
    from ..library_grants import _safe_excerpt
    import json
    needle = _normal(quote)
    name = rel.rsplit('/', 1)[-1][:-3]

    def layers(engine):
        row = engine.index.note_row(name)
        if row is None or row['path'] != rel:
            return None
        fm = json.loads(row['frontmatter'])
        passages, backed = _note_source_passages(ctx, engine, row, fm)
        # F-R3-26: the same closest-passage pointer draft_offering gives, up front
        nearest = _quote_miss(ctx, engine, name, quote) if backed else ''
        # in_text reads indexed document text only (third-party text stays catalogue-only)
        indexed = engine.index.conn.execute(
            "SELECT 1 FROM chunk WHERE path = ? AND role = 'document' LIMIT 1",
            (rel,)).fetchone() is not None
        return passages, backed, nearest, indexed
    try:
        found_layers = with_engine(ctx, layers) if needle else None
    except Exception:  # noqa: BLE001 - the plain file check stands
        return result
    if not found_layers:
        return result
    passages, backed, nearest, has_file = found_layers
    for locator, text in passages:
        norm = _normal(text)
        at = norm.find(needle)
        if at >= 0:
            return {**result, 'found': True, 'exact': False, 'match_mode': 'source_passage',
                    'locator': locator, 'citable': True,
                    'excerpt': _safe_excerpt(norm, at, at + len(needle), 240)}
    if result.get('found') and backed:
        # r3 2026-12-17 (F-R3-26): a Lead given only "quote the source's words instead"
        # spent a turn on raw reads and macros and never found the passages. Say which
        # passage is closest (as draft_offering's refusal does) and, when the note has a
        # document file, the in-text search that reads it (offered in every phase).
        detail = ("the quote is on the note's summary card, drafted from the source, "
                  "not in the source's own passages (its evidence or text): a draft "
                  "refuses it - quote the source's words instead")
        if 'closest source passage is' in nearest:
            detail += '. Its ' + nearest.split('; its ', 1)[1]
        out = {**result, 'card_only': True, 'citable': False}
        if has_file:
            detail += (f". More of the document: search(intent='in_text', source={name!r}, "
                       "query=<the figures or key words>), then check_quote the sentence")
            out['next'] = {'tool': 'search',
                           'arguments': {'intent': 'in_text', 'source': name,
                                         'query': '<the figures or key words of the claim>'}}
        out['detail'] = detail
        return out
    return result


def _note_path(ctx: Context, name: str) -> str:
    from .library import with_engine
    try:
        row = with_engine(ctx, lambda engine: engine.index.note_row(str(name or '').strip()))
    except Exception:  # noqa: BLE001 - an unreadable index is just "not found"
        return ''
    return str(row['path']) if row else ''
