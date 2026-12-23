"""Index, search, notes and measurement: the read side of the library."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable, Literal, TypeVar

from .. import agenda, desk, evaluation, notes, revisions, text
from ..coordination import atomic_write_text, fingerprint_bytes
from ..file_access import read_bytes
from ..index import Index, IndexService, run_index
from ..registry import Card, Context, tool
from ..rules import Refusal
from ..search import INTENTS, Engine, search
from ..vault import now_iso

Intent = Literal["orient", "donor", "pattern", "technique", "data", "precedent", "in_text",
                 "made", "all", "workspace"]
assert set(Intent.__args__) == set(INTENTS)                  # type: ignore[attr-defined]

R = TypeVar("R")
# Keep the concrete class for gateway escape checks.  Tests and compatibility
# code may replace the module-level ``Index`` constructor to prove a request
# does not create a second database; that must not turn ``isinstance`` into a
# call against a non-type.
_INDEX_TYPE = Index


class IndexGateway:
    """Callback-only access to the Core-owned search/index worker.

    Some legacy workflows need a quick index lookup, then spend time on a
    network request or a Clerk call.  Passing an :class:`Engine` across that
    boundary would leak its thread-affine SQLite connection out of
    :class:`~resource_librarian.index.IndexService`.  This gateway deliberately
    exposes only ``run(callback)``: the callback runs while the index worker
    owns the engine and must return copied, ordinary data before it leaves.

    SQL-only mutation planning can set ``include_vectors=False`` so repeated
    callbacks neither initialize a local encoder nor invoke a hosted one.
    Embedding IO then uses its own copied-data boundary outside this worker.

    The first callback refreshes the derived index when the caller asked for
    it; later callbacks in the same invocation reuse that fresh snapshot.  It
    is intentionally not a transparent ``Engine`` or ``Index`` proxy.
    """

    def __init__(self, ctx: Context, *, refresh: bool = True, include_vectors: bool = True):
        self._ctx = ctx
        self._refresh = refresh
        self._first = True
        self._include_vectors = include_vectors

    def run(self, operation: Callable[[Engine], R]) -> R:
        refresh = self._refresh and self._first
        # Copy/reject inside the callback itself.  Validating after
        # ``with_engine`` returned would already have handed a worker-owned
        # Row/connection/Engine to the caller's thread.
        value = with_engine(self._ctx, lambda engine: _plain_index_value(operation(engine)),
                            refresh=refresh, include_vectors=self._include_vectors)
        # A failed first lookup must not suppress the required refresh for a
        # later retry in the same invocation.
        self._first = False
        return value


def _plain_index_value(value: R) -> R:
    """Reject worker-owned objects before they can cross the gateway.

    SQLite rows are copied to dictionaries because callers commonly need their
    named fields.  All other allowed containers are rebuilt recursively.  The
    narrow rule catches the tempting but unsafe ``lambda engine: engine`` and
    connection/cursor escapes at the call site where they occur.
    """
    if value is None or isinstance(value, (str, int, float, bool, bytes, Path)):
        return value
    if isinstance(value, sqlite3.Row):
        return {key: _plain_index_value(value[key]) for key in value.keys()}  # type: ignore[return-value]
    if isinstance(value, (Engine, _INDEX_TYPE, sqlite3.Connection, sqlite3.Cursor)):
        raise TypeError("an IndexGateway callback must return copied plain data, not an index object")
    if isinstance(value, dict):
        return {_plain_index_value(key): _plain_index_value(item)
                for key, item in value.items()}  # type: ignore[return-value]
    if isinstance(value, list):
        return [_plain_index_value(item) for item in value]  # type: ignore[return-value]
    if isinstance(value, tuple):
        return tuple(_plain_index_value(item) for item in value)  # type: ignore[return-value]
    if isinstance(value, set):
        return {_plain_index_value(item) for item in value}  # type: ignore[return-value]
    raise TypeError(f"an IndexGateway callback returned non-plain {type(value).__name__}")


def index_service_for(ctx: Context) -> IndexService | None:
    """Validate the owner before any callback, cache lookup or offline fallback."""
    mode = ctx.extras.get("index_access")
    service = ctx.extras.get("index_service")
    serving = mode == "core" or ctx.extras.get("caller") == "core" or ctx.extras.get("caller_kind") == "mcp"
    if mode not in (None, "core", "offline"):
        raise Refusal("CORE_REQUIRED", "unknown index access mode")
    if serving and mode == "offline":
        raise Refusal("CORE_REQUIRED", "a serving caller cannot opt into offline index access")
    if service is not None:
        if mode == "offline" or not isinstance(service, IndexService) or service.vault != ctx.vault:
            raise Refusal("CORE_REQUIRED", "this call requires its own library's Core index service")
        return service
    if serving or (mode != "offline" and ctx.extras.get("vault_writer") is not None):
        raise Refusal("CORE_REQUIRED", "the Core index service is unavailable; reconnect instead of opening SQLite directly")
    return None  # Legacy standalone Context remains an offline compatibility alias.


def _require_offline(ctx: Context) -> None:
    if index_service_for(ctx) is not None:
        raise Refusal("CORE_REQUIRED", "direct engine construction is offline-only; use a Core index callback")


def engine_for(ctx: Context, refresh: bool = True) -> Engine:
    """One engine per call context, over an index brought up to date first:
    answering from a stale index is a silent failure (`FAILURE_MUST_BE_LOUD`)."""
    _require_offline(ctx)
    cached = ctx.extras.get("engine")
    if cached is None:
        cached = _build_engine(ctx)
        ctx.extras["engine"] = cached
    if refresh:
        # Every call that asks for a current index gets one, cached engine or
        # not; refresh reads only what changed, so this is cheap.
        report = cached.index.refresh()
        documents = text.sync_documents(cached.index)
        if report.upserted or report.removed or report.rebuilt or documents["indexed"]:
            cached.forget()
    return cached


def _build_engine(ctx: Context, index: Index | None = None, *, include_vectors: bool = True) -> Engine:
    """Make an Engine around an already-owned index when Core supplies one.

    The compatibility path deliberately still creates an Index for direct
    library/test calls.  An App context supplies ``index_service`` instead,
    and all work below is then performed on its one SQLite worker.
    """
    if index is None:
        _require_offline(ctx)
        index = Index(ctx.vault)
    vectors = None
    from ..embed import VectorSearch, spec_for
    spec = spec_for(ctx.vault) if include_vectors else ""
    if spec:
        vectors = VectorSearch.from_spec(index, spec)
    config = ctx.vault.config()
    heuristics = {**config.get("heuristics", {}),
                  "data_shaped": config.get("search", {}).get("data_shaped")}
    # A selected personal ranking candidate can adjust retrieval weights only.
    # It is vault-scoped, versioned and picked manually; it never influences
    # host routing, permissions, promotion or any control-plane decision.
    try:
        from .. import ranking
        heuristics.update(ranking.active_overrides(ctx.vault))
    except Exception:                                      # a missing/old experiment never breaks search
        pass
    engine = Engine(index, heuristics, vectors)
    # Slot 6: vectors only for the intents a person turned on after measuring; the older
    # [search] vectors setting (no slot choice, no list) keeps them on every intent.
    listed = config.get("search", {}).get("vector_intents")
    slot = str(ctx.vault.setting("services", "embeddings") or "")
    engine.vector_intents = list(listed) if listed is not None else ([] if slot else None)
    return engine


def _refreshed_recently(ctx: Context, index: Index) -> bool:
    """Whether the library's `[search] refresh_seconds` (default 0: always refresh) says the
    last full refresh is recent enough to search without walking the folders again. The Core's own
    writes update the index as they happen; only edits made outside it wait for the next refresh
    (in one library the walk before each search took 12 s, the search 1 s)."""
    try:
        window = float(ctx.vault.setting("search", "refresh_seconds") or 0)
    except (TypeError, ValueError):
        window = 0.0
    last = getattr(index, "_refreshed_at", None)
    if not (window > 0 and last is not None and time.monotonic() - last < window):
        return False
    from ..index import refresh_scope_token
    return getattr(index, "_refreshed_scope", None) == refresh_scope_token(ctx.vault)


def _prepared_engine(ctx: Context, index: Index, refresh: bool, *, include_vectors: bool = True) -> Engine:
    """Build and, when requested, refresh an engine inside the index owner."""
    engine = _build_engine(ctx, index, include_vectors=include_vectors)
    if refresh and _refreshed_recently(ctx, index):
        refresh = False
    if refresh:
        from ..index import refresh_scope_token
        scope_before = refresh_scope_token(ctx.vault)
        report = index.refresh()
        index._refreshed_scope = scope_before
        index._refreshed_at = time.monotonic()
        documents = text.sync_documents(index)
        if report.upserted or report.removed or report.rebuilt or documents["indexed"]:
            engine.forget()
    return engine


def with_engine(ctx: Context, operation: Callable[[Engine], R], *, refresh: bool = True,
                include_vectors: bool = True) -> R:
    """Run a bounded retrieval/index operation through the active Core.

    A generic registry-level lock is intentionally not used: some tools wait
    for a person or orchestrate other tools.  Library operations are short
    and self-contained, so their complete SQLite interaction can safely run
    on :class:`IndexService`'s worker. Legacy standalone Contexts retain local
    compatibility; a serving Context missing its service always refuses.
    """
    service = index_service_for(ctx)
    if service is not None:
        did_refresh = False
        if refresh and not _refreshed_recently(ctx, service._index):
            service.refresh()
            did_refresh = True

        def _run(index: Index) -> R:
            documents = text.sync_documents(index) if did_refresh else {"indexed": 0}
            if did_refresh:
                index._refreshed_at = time.monotonic()
            engine = _prepared_engine(ctx, index, False, include_vectors=include_vectors)
            if documents.get("indexed"):
                engine.forget()
            return operation(engine)

        return service.run(_run)
    if not include_vectors:
        return with_index(ctx, lambda index: operation(_prepared_engine(ctx, index, refresh, include_vectors=False)))
    return operation(engine_for(ctx, refresh=refresh))


def with_index(ctx: Context, operation: Callable[[Index], R]) -> R:
    """Run a short direct-index operation through Core when available."""
    service = index_service_for(ctx)
    return run_index(ctx.vault, operation, index_service=service, offline=service is None)


@tool("index", tier="contribute", effect="write", scope="library",
      returns=("upserted", "unchanged", "removed", "rebuilt", "stats"),
      card=Card("Bring the search index up to date with the notes",
                "notes were edited outside the librarian, or search says the index is stale",
                "Reads only changed files; rebuilds everything only when the content model "
                "changed or `rebuild` is set"))
def index_tool(ctx: Context, rebuild: bool = False) -> dict:
    """The index is derived and disposable; this never touches a note."""
    def rebuild_index(index: Index) -> dict:
        report = index.rebuild() if rebuild else index.refresh()
        documents = text.sync_documents(index)
        out = {**report.to_dict(), "documents": documents}
        spec = str(ctx.vault.setting("search", "vectors") or "")
        if spec:
            from ..embed import VectorSearch
            vectors = VectorSearch.from_spec(index, spec)
            out["vectors"] = ({"model": vectors.model, "embedded": vectors.sync()}
                              if not vectors.unavailable else {"error": vectors.unavailable})
        return {**out, "stats": index.stats()}
    return with_index(ctx, rebuild_index)


@tool("index_status", tier="consult", effect="read",
      card=Card("How big the index is and whether it is current",
                "before trusting a search about coverage"))
def index_status(ctx: Context) -> dict:
    return with_index(ctx, lambda index: index.stats())


@tool("search", tier="consult", effect="read",
      returns=("intent", "verdict", "results", "coverage", "advisories"),
      card=Card("Find sources, concepts, applications or passages, with the reason each "
                "came back and a coverage verdict",
                "you need to know what the library holds on something",
                "Intents: orient (where does this sit), donor (what could I take), pattern "
                "(has this shape of problem been named), technique (how is it done, inside "
                "sources), data (datasets), precedent (has it been used before), in_text "
                "(inside document text), made (Offerings, Applications and the librarian's "
                "own notes), all (sources, patterns and made at once, grouped by intent), "
                "workspace (an adopted folder's own documentation, read as it is). "
                "Constraints eliminate; read `verdict` beside `rank`. Each source says its "
                "read_depth: a result is a lead to screen, never proof it was read in full"))
def search_tool(ctx: Context, query: str, intent: Intent = "donor",
                constraints: dict | None = None, limit: int = 10, source: str = "",
                max_age_days: int = 0) -> dict:
    """`rank` is a position within this answer; `verdict` says whether to trust it."""
    return with_engine(ctx, lambda engine: search(engine, query, intent, constraints, limit, source,
                                                   max_age_days).to_dict())


@tool("search_feedback", tier="consult", effect="write", scope="session",
      returns=("logged",),
      card=Card("Record what happened to a search result: opened, taken, dismissed or "
                "irrelevant", "a result was opened, used, or judged not to fit",
                "Logged only (SM-7): it never changes ranking until measured against a "
                "held-out evaluation"))
def search_feedback(ctx: Context, query: str, note: str,
                    verdict: Literal["opened", "taken", "dismissed", "irrelevant"],
                    intent: str = "", rank: int = 0) -> dict:
    import json as _json
    from ..vault import now_iso
    path = ctx.vault.work("eval") / "feedback.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        from .. import ranking
        ranking_state = ranking.status(ctx.vault)
        ranking_config = ranking_state.get("active", "current")
        ranking_mode = "Candidate" if ranking_config != "current" else "Current"
    except Exception:                                      # feedback remains append-only if an experiment file is old
        ranking_config, ranking_mode = "current", "Current"
    event = {"t": now_iso(), "query": query[:300], "intent": intent, "note": note,
             "rank": int(rank), "verdict": verdict, "by": ctx.tier,
             "ranking_config": ranking_config, "ranking_mode": ranking_mode,
             **({"session": ctx.session} if ctx.session else {})}
    with path.open("a", encoding="utf-8") as handle:
        handle.write(_json.dumps(event, ensure_ascii=False) + "\n")
    return {"logged": verdict}


def _compare_config(engine: Engine, folder, k: int, candidate: dict) -> dict:
    """V1's relevance workbench: the current ranking heuristics against a candidate set, on
    the same questions, per intent. Nothing is saved - adopting one is a person's edit of
    [heuristics] in the vault's config."""
    unknown = sorted(set(candidate) - set(engine.h))
    if unknown:
        raise TypeError(f"not ranking heuristics: {unknown}; known: {sorted(engine.h)}")
    saved = dict(engine.h)
    try:
        current = evaluation.run_questions(engine, folder / "questions.json", k)
        engine.h.update({key: type(saved[key])(value) if saved[key] is not None else value
                         for key, value in candidate.items()})
        engine.forget()
        trial = evaluation.run_questions(engine, folder / "questions.json", k)
    finally:
        engine.h.clear()
        engine.h.update(saved)
        engine.forget()
    return {"candidate": candidate, "k": k, "questions": current["total"],
            "by_intent": evaluation.compare(current, trial, ("current", "candidate")),
            "overall": {"current_hit": current.get("hit", 0.0),
                        "candidate_hit": trial.get("hit", 0.0),
                        "current_mrr": current.get("mrr", 0.0),
                        "candidate_mrr": trial.get("mrr", 0.0)},
            "note": "measured, not adopted: a person changes [heuristics] after reading this"}


def _compare_vectors(ctx: Context, engine: Engine, folder, k: int) -> dict:
    """SM-8: the same questions ranked lexical-only and hybrid, per intent. Vectors are only
    ever turned on for an intent by a person reading this."""
    if engine.vectors is None:
        raise TypeError("no embedding model is chosen: Settings -> Connections, slot 6")
    saved = engine.vector_intents
    try:
        engine.vector_intents = []
        lexical = evaluation.run_questions(engine, folder / "questions.json", k)
        engine.vector_intents = None
        hybrid = evaluation.run_questions(engine, folder / "questions.json", k)
    finally:
        engine.vector_intents = saved
    out = {"model": engine.vectors.model, "k": k, "questions": hybrid["total"],
           "by_intent": evaluation.compare(lexical, hybrid),
           # SM req 10: how many answers vectors really joined (0: unavailable, not embedded)
           "vectors_contributed": hybrid.get("vectors_contributed", 0), "at": now_iso()}
    atomic_write_text(folder / "vectors.json", json.dumps(out, indent=1))
    return out


@tool("embed_index", tier="curate", effect="write", scope="library", open_world=True,
      returns=("model", "embedded"),
      card=Card("Embed the library's text with the chosen embedding model (slot 6)",
                "a person has chosen an embedding model and seen what embedding will take",
                "A person's action only: a hosted model is paid per token. After this, new "
                "text is embedded as it arrives"))
def embed_index(ctx: Context) -> dict:
    # Historical charged embeddings may be reconstructed only from a direct
    # person action. A person-started workflow is still unattended once its
    # macro begins, and agent actor metadata must not inherit this authority.
    if (ctx.extras.get("caller_kind") != "person"
            or ctx.extras.get("actor")
            or ctx.extras.get("macro_expansion_depth")
            or ctx.extras.get("commission_id")
            or ctx.extras.get("work_ticket_id")):
        raise Refusal("PERSON_CONFIRMS",
                      "only a direct person action may authorize embedding reconstruction")

    def embed(engine: Engine) -> dict:
        if engine.vectors is None:
            raise TypeError("no embedding model is chosen: Settings -> Connections, slot 6")
        if engine.vectors.encode is None:
            raise TypeError(engine.vectors.unavailable)
        from ..embed import person_authorized_reembedding
        with person_authorized_reembedding():
            added = engine.vectors.sync()
        return {"model": engine.vectors.model, "embedded": added,
                "total": engine.vectors.embedded()}
    return with_engine(ctx, embed)


@tool("verify_access", tier="contribute", effect="write", scope="library", open_world=True,
      resolve={"source": "note"}, returns=("source", "checked"),
      card=Card("Check whether a dataset's recorded access points still answer, and record "
                "when", "before relying on a dataset's files or API - a `data` result shows "
                "each access point with when it was last checked",
                "One HEAD request per URL (nothing is downloaded), kept as evidence. Whether "
                "it answers is shown beside a result and never changes its rank"))
def verify_access(ctx: Context, source: str) -> dict:
    import json as _json
    from .. import components
    row = with_engine(ctx, lambda engine: (dict(found) if (found := engine.index.note_row(source))
                                           is not None else None), refresh=False)
    if row is None or row["shape"] != "source":
        raise TypeError(f"no source note named {source!r}")
    points = [str(p) for p in _json.loads(row["frontmatter"]).get("access_points") or []]
    if not points:
        raise TypeError(f"{source} records no access points")
    fetcher = ctx.extras.get("fetcher")
    return {"source": source,
            "checked": [components.check(ctx.vault, url, fetcher) for url in points[:20]]}


@tool("filters", tier="consult", effect="read",
      card=Card("The axes a search can filter on and their permitted values",
                "before passing `constraints` to search"))
def filters_tool(ctx: Context) -> dict:
    return {"axes": with_engine(ctx, lambda engine: engine.permitted_axes("source"),
                                 refresh=False)}


@tool("get_note", tier="consult", effect="read",
      resolve={"name": "note"},
      card=Card("One note by name: its fields, sections and what links to it",
                "a search result is worth reading in full"))
def get_note(ctx: Context, name: str, sections: list[str] | None = None) -> dict:
    """Section text is returned whole; ask for specific sections to keep it short."""
    def load(engine: Engine) -> dict:
        row = engine.index.note_row(name)
        if row is None:
            return {"found": False, "name": name,
                    "next_step": "search for it; names are exact, including owner prefixes"}
        path = ctx.vault.root / row["path"]
        data = read_bytes(path)
        frontmatter, text, error = notes.parse(data.decode("utf-8", errors="replace"))
        indexed_fm = json.loads(row['frontmatter'])
        if row['shape'] == 'workspace_document' and indexed_fm.get('_workspace_source'):
            from ..workspace_documents import document
            from ..file_access import read_bytes_snapshot
            _, frontmatter, text, error = document(ctx.vault, path, read_bytes_snapshot(path))
        note = notes.Note(name=row['name'], path=path, frontmatter=frontmatter, body=text,
                          parse_error=error)
        body = note.sections()
        from ..catalogue_navigation import navigation
        catalogue = {'catalogue': navigation(ctx.vault, note)} if row['shape'] == 'source' else {}
        wanted = {s.lower() for s in sections or []}
        return {**catalogue, "found": True, "name": row["name"], "path": row["path"], "shape": row["shape"],
                "kind": row["kind"], "frontmatter": json.loads(row["frontmatter"]),
                "sections": {h or "opening": t for h, t in body.items()
                             if not wanted or h.lower() in wanted},
                "linked_from": engine.index.linked_from(row["name"])[:50],
                "sha256": hashlib.sha256(data).hexdigest(),
                # What a replace-existing write must bring back (CORE-05):
                # this note as these exact bytes, to this session and caller.
                **({'read_only': True, 'revision': '', 'read_limitations': [error] if error else []} if indexed_fm.get('_index_read_only') else
                   {'revision': revisions.issue(ctx, revisions.canonical(ctx.vault, row['path']), fingerprint_bytes(data))})}
    return with_engine(ctx, load)


@tool("note_move", tier="contribute", effect="vault_write", scope="library",
      resolve={"name": "note"},
      returns=("path", "updated_links"),
      card=Card("Rename a note, move it to a different folder, or both - updating every "
                "[[link]] to it across the vault so nothing breaks",
                "a note's name no longer fits, or it belongs in a different folder",
                "Refuses a name collision at the destination; only links by the note's bare "
                "name are updated, not one already written as a full path"))
def note_move(ctx: Context, name: str, new_name: str = "", new_folder: str = "") -> dict:
    if not new_name and not new_folder:
        raise TypeError("give a new_name, a new_folder, or both")
    row = with_engine(ctx, lambda engine: (dict(found) if (found := engine.index.note_row(name))
                                           is not None else None))
    if row is None:
        raise TypeError(f"no note named {name!r}; names are exact, including owner prefixes")
    source = ctx.vault.root / row["path"]
    if not source.is_file():
        raise TypeError(f"the index says {name!r} is at {row['path']!r} but that file is "
                        f"gone; run index_tool to refresh")
    folder = ctx.vault.safe_relative(new_folder) if new_folder else source.parent
    target_name = notes.safe_name(new_name) if new_name else source.stem
    if not target_name:
        raise TypeError(f"{new_name!r} is not a usable name")
    target = folder / f"{target_name}.md"
    if target == source:
        raise TypeError("that is already this note's name and folder")
    if target.exists():
        raise TypeError(f"{target.relative_to(ctx.vault.root).as_posix()} already exists")
    folder.mkdir(parents=True, exist_ok=True)
    source.rename(target)
    old_name = row["name"]
    updated: list[str] = []
    if old_name.lower() != target_name.lower():
        for note_path in notes.iter_paths(ctx.vault.root):
            if note_path == target:
                continue
            text = note_path.read_text(encoding="utf-8", errors="replace")
            rewritten, changed = notes.rewrite_wikilinks(text, old_name, target_name)
            if changed:
                atomic_write_text(note_path, rewritten)
                updated.append(note_path.relative_to(ctx.vault.root).as_posix())
    def refresh_moved(index: Index) -> None:
        index.remove(row["path"])
        index.upsert(target)
        for rel in updated:
            index.upsert(ctx.vault.root / rel, force=True)
    with_index(ctx, refresh_moved)
    return {"path": target.relative_to(ctx.vault.root).as_posix(), "updated_links": updated}


DUE_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _check_task(kwargs: dict) -> None:
    """The rules that need no vault state, run before a person is asked to approve the write."""
    text = notes.one_line(str(kwargs.get("text", "")), "a task")
    if not text:
        raise TypeError("a task needs its text")
    if any(s in text for s in agenda.SIGNIFIERS):
        raise TypeError("a task's text carries no Tasks signifiers (📅 and the like): the date "
                        "goes in `due`")
    due = kwargs.get("due") or ""
    if due and not DUE_DATE.match(str(due)):
        raise TypeError("due is a date, YYYY-MM-DD")


@tool("task_add", tier="contribute", effect="vault_write", scope="session",
      resolve={"note": "note"}, validate=_check_task,
      returns=("note", "task"),
      card=Card("Add a dated task (a Markdown checkbox) to a note's section - Milestones "
                "by default",
                "a pursuit needs a plan, or a next step needs a date",
                "Obsidian Tasks-compatible (`- [ ] … 📅 YYYY-MM-DD`), so the vault stays "
                "usable without the librarian"))
def task_add(ctx: Context, note: str, text: str, due: str = "", heading: str = "Milestones"
            ) -> dict:
    text = notes.one_line(text, "a task")
    if not text:
        raise TypeError("a task needs its text")
    if any(s in text for s in agenda.SIGNIFIERS):
        raise TypeError("a task's text carries no Tasks signifiers (📅 and the like): the date "
                        "goes in `due`")
    if due and not DUE_DATE.match(due):
        raise TypeError("due is a date, YYYY-MM-DD")
    row = with_engine(ctx, lambda engine: (dict(found) if (found := engine.index.note_row(note))
                                           is not None else None))
    if row is None:
        raise TypeError(f"no note named {note!r}; names are exact, including owner prefixes")
    path = ctx.vault.root / row["path"]
    loaded = notes.load(path)
    line = f"- [ ] {text}" + (f" 📅 {due}" if due else "")
    body = notes.append_to_section(loaded.body, heading, line)
    atomic_write_text(path, notes.render(loaded.frontmatter, body))
    with_index(ctx, lambda index: index.upsert(path))
    return {"note": row["name"], "task": line}


@tool("task_done", tier="contribute", effect="vault_write", scope="session",
      resolve={"note": "note"},
      returns=("note", "done"),
      card=Card("Check off an open task on a note, matched by its text",
                "a milestone or task is finished"))
def task_done(ctx: Context, note: str, text: str) -> dict:
    row = with_engine(ctx, lambda engine: (dict(found) if (found := engine.index.note_row(note))
                                           is not None else None))
    if row is None:
        raise TypeError(f"no note named {note!r}; names are exact, including owner prefixes")
    path = ctx.vault.root / row["path"]
    loaded = notes.load(path)
    task = agenda.find_open(loaded.body, text)
    if task is None:
        raise TypeError(f"no open task {text!r} on {note!r}")
    body = loaded.body[:task.mark_at] + "x" + loaded.body[task.mark_at + 1:]
    atomic_write_text(path, notes.render(loaded.frontmatter, body))
    with_index(ctx, lambda index: index.upsert(path))
    return {"note": row["name"], "done": text.strip()}


@tool("agenda", tier="consult", effect="read",
      returns=("overdue", "today", "this_week", "later", "undated", "awaiting_acceptance",
               "queued_for_capture", "decisions", "tickets"),
      card=Card("Every open, dated task across the vault - or one pursuit's - bucketed by "
                "when it falls",
                "picking up where things left off, or a weekly review",
                "Computed fresh from every note's own checkboxes - no daemon, and a task "
                "typed straight into Obsidian counts the same as one added with task_add. "
                "`project` narrows it to that pursuit's note and its desk"))
def agenda_tool(ctx: Context, project: str = "") -> dict:
    if project and not ctx.vault.project_note(project).exists():
        raise TypeError(f"no pursuit named {project!r}; create_project first")
    out = agenda.scan(ctx.vault, only=desk.pursuit_notes(ctx.vault, project) if project else None)
    # OP1 (W7, 2026-11-21): read work nobody has accepted is a task too, owned by whoever
    # decides acceptance here; on 19-20 November 96 papers waited with nothing saying so.
    from ..staging import StagingStore
    waiting = StagingStore(ctx.vault).awaiting_acceptance()
    if waiting["count"]:
        out["awaiting_acceptance"] = waiting
    if project:
        return out
    queued = StagingStore(ctx.vault).waiting_in_queue()
    if queued["count"]:
        out["queued_for_capture"] = queued
    # One agenda (M3, UC9): the decisions waiting on a person and the open tickets join the
    # dated tasks, so there is one place to see what is owed and by whom.
    from ..checkpoints import CheckpointStore
    from ..tickets import TicketStore
    decisions = CheckpointStore(ctx.vault).all(pending_only=True)
    if decisions:
        out["decisions"] = [{"id": d["id"], "type": d["type"], "scope": d["scope"], "choices": d["choices"],
                             "requester": d["requester"], "since": d["created_at"]} for d in decisions]
    tickets = TicketStore(ctx.vault).all(open_only=True)
    if tickets:
        out["tickets"] = [{"id": t["id"], "class": t["class"], "title": t["title"], "scope": t["scope"],
                           "summary": t["summary"], "owner": t["current_owner"], "overdue": t["overdue"],
                           "review_by": t["review_by"], "queue": t["queue"]} for t in tickets]
    return out


@tool("evaluate", tier="consult", effect="read",
      returns=("questions", "scenarios"),
      card=Card("Score retrieval on this vault's own questions and scenarios",
                "after changing heuristics, adding many sources, or before a sweep",
                "Reads .librarian/eval/questions.json and scenarios.json; reported per slice"))
def evaluate(ctx: Context, k: int = 5, compare_vectors: bool = False,
             candidate: dict | None = None) -> dict:
    folder = ctx.vault.work("eval")
    def run(engine: Engine) -> dict:
        if compare_vectors:
            return _compare_vectors(ctx, engine, folder, k)
        if candidate:
            return _compare_config(engine, folder, k, candidate)
        out = {"questions": evaluation.run_questions(engine, folder / "questions.json", k),
               "scenarios": evaluation.run_scenarios(engine, folder / "scenarios.json", k)}
        # The sweep gate reads this: retrieval before volume.
        q = out["questions"]
        atomic_write_text(folder / "last.json", json.dumps(
            {"at": now_iso(), "k": k, "total": q["total"], "hit": q.get("hit", 0.0),
             "mrr": q.get("mrr", 0.0), "scenarios_useful": out["scenarios"].get("useful", 0.0)}))
        return out
    return with_engine(ctx, run)
