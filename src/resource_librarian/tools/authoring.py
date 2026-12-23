"""The librarian's own notes.

Until now the librarian could write only typed library artifacts - Sources, Concepts,
Offerings, Applications, Project notes - and a person who asked for a study plan or a
reading list got a promise of a file that was never written. These tools write the
librarian's *own* notes, in two places only:

- `Notes/` (and folders under it): notes for the person - a study plan, a reading list,
  meeting notes;
- `Projects/<project>/` (and folders under it): working notes of a pursuit that exists.

Never Sources, Concepts, Indexes, About, Applications or Offerings (those have their own
reviewed writers), never a dot-folder. Every write goes through the permission broker like
any vault write, returns the path and a diff, and is re-indexed so it can be found at once.
A note the librarian wrote carries a digest of its body; if a person has edited it since,
it is never replaced or rewritten wholesale.
"""
from __future__ import annotations

import difflib
import hashlib
import os
import re
from pathlib import Path
from typing import Any, Literal

from .. import notes
from ..coordination import OperationCompletionUncertain, VaultWriter, atomic_write_text, fingerprint, fingerprint_bytes
from ..file_access import (FileChangedError, archive_removal_slot, clear_confirmed_archive_slot,
                           file_identity, read_bytes_snapshot,
                           unlink_archive_source)
from ..registry import Card, Context, tool
from ..revisions import WriteIntent
from ..rules import Refusal
from ..vault import now_iso
from .library import IndexGateway, with_index

RESERVED = re.compile(r"^(con|prn|aux|nul|com\d|lpt\d)$", re.I)
TYPED_SHAPES = frozenset({"source", "concept", "offering", "application", "project", "about"})
PROTECTED_FIELDS = frozenset({"type", "written_by", "librarian_digest", "archived_from"})


def _digest(body: str) -> str:
    return hashlib.sha256(body.strip().encode("utf-8")).hexdigest()[:16]


def _folder(ctx: Context, folder: str) -> Path:
    """`Notes[/...]` or `Projects/<existing project>[/...]`, confined to the vault."""
    parts = [p for p in folder.replace("\\", "/").strip("/").split("/") if p]
    if not parts or any(p in (".", "..") or p.startswith(".") for p in parts):
        raise TypeError(f"folder {folder!r}: use 'Notes' (or a folder inside it) or "
                        f"'Projects/<project>'")
    head = parts[0].casefold()
    if head == "notes":
        parts[0] = "Notes"
    elif head == "projects" and len(parts) >= 2:
        parts[0] = "Projects"
        if not ctx.vault.project_note(parts[1]).exists():
            raise TypeError(f"no project {parts[1]!r}: create_project first, or write under "
                            f"'Notes'")
    else:
        raise TypeError(f"folder {folder!r} is not one the librarian writes its own notes in: "
                        f"use 'Notes' (or a folder inside it) or 'Projects/<project>'. Sources, "
                        f"Concepts, Offerings and Applications have their own tools")
    path = (ctx.vault.root.joinpath(*parts)).resolve()
    root = ctx.vault.root.resolve()
    if root not in path.parents and path != root:
        raise TypeError(f"folder {folder!r} resolves outside the vault")
    return path


def _note_name(name: str) -> str:
    base = name.strip().removesuffix(".md").strip()
    safe = notes.safe_name(base)
    if not safe or RESERVED.match(safe):
        raise TypeError(f"{name!r} cannot be a note name")
    return safe


def _existing(ctx: Context, name: str) -> list[Path]:
    return [p for p in notes.iter_paths(ctx.vault.root) if p.stem.casefold() == name.casefold()]


def _one_note(ctx: Context, note: str) -> Path:
    matches = _existing(ctx, notes.safe_name(note) or note)
    if len(matches) > 1:
        # An interrupted archive move leaves the note and its own copy under Archive/. The copy is
        # not a second note: naming the note must still reach the one that is waiting to move.
        rels = {_rel(ctx, p) for p in matches}
        matches = [p for p in matches if not (
            _rel(ctx, p).startswith("Archive/") and _rel(ctx, p).removeprefix("Archive/") in rels
            and _own_archive_copy(ctx, _rel(ctx, p).removeprefix("Archive/")))]
    if len(matches) != 1:
        raise TypeError(f"no single note named {note!r}" if not matches else
                        f"{note!r} could be any of "
                        f"{[p.relative_to(ctx.vault.root).as_posix() for p in matches]}")
    return matches[0]


def _rel(ctx: Context, path: Path) -> str:
    return path.relative_to(ctx.vault.root).as_posix()


# -- write intents (CORE-05A): what each write touches, resolved before it is
# queued, with the note it replaces needing the revision its caller read.

def _write_note_intent(ctx: Context, kwargs: dict[str, Any]) -> WriteIntent:
    path = _folder(ctx, str(kwargs.get("folder", ""))) / f"{_note_name(str(kwargs.get('name', '')))}.md"
    rel = _rel(ctx, path)
    if not path.exists():
        # A new note - unless another write makes it first, which this one
        # must then not replace unread (delegate review, DeepSeek-V4-Pro).
        return WriteIntent((rel,), note=rel, absent=(rel,))
    replacing = kwargs.get("mode") == "replace"
    return WriteIntent((rel,), replaces=rel if replacing else "", note=rel)


def _edit_note_intent(ctx: Context, kwargs: dict[str, Any]) -> WriteIntent:
    path = _one_note(ctx, str(kwargs.get("note", "")))
    _editable(ctx, path, str(kwargs.get("note", "")))
    rel = _rel(ctx, path)
    return WriteIntent((rel,), replaces=rel, note=rel)


def _update_project_intent(ctx: Context, kwargs: dict[str, Any]) -> WriteIntent:
    path = ctx.vault.project_note(str(kwargs.get("name", "")))
    if not path.exists():
        raise TypeError(f"no Project note {kwargs.get('name')!r}: create_project first")
    rel = _rel(ctx, path)
    return WriteIntent((rel,), replaces=rel, note=rel)


def _archive_note_intent(ctx: Context, kwargs: dict[str, Any]) -> WriteIntent:
    """A move: the note and its place in Archive/, declared, not replaced."""
    source = _one_note(ctx, str(kwargs.get("note", "")))
    rel = _rel(ctx, source)
    if rel.startswith("Archive/"):
        original = rel.removeprefix("Archive/")
        return WriteIntent((original, rel), absent=(original,), observed=((rel, fingerprint(source)),))
    destination = f"Archive/{rel}"
    dest = ctx.vault.root / destination
    snapshot = read_bytes_snapshot(source)
    observed = ((rel, fingerprint_bytes(snapshot.data)),)
    prepared = {"archive_source_identity": snapshot.identity}
    if dest.exists() and _own_archive_copy(ctx, rel):
        if notes.load(dest).frontmatter.get("archived_reason") != str(kwargs.get("reason", "")).strip():
            raise _archive_conflict(rel)
        return WriteIntent((rel, destination), observed=(*observed, (destination, fingerprint(dest))),
                           prepared=prepared)
    return WriteIntent((rel, destination), absent=(destination,), observed=observed, prepared=prepared)


def _archive_conflict(rel: str) -> Refusal:
    return Refusal("ARCHIVE_RECOVERY_CONFLICT",
                   f"Archive inputs for {rel} changed; inspect and preserve both files before retrying.")


def _finish_archive(ctx: Context, path: Path, rel: str, operation_id: str, *, reconcile: bool = False,
                    expected_identity: str = "", expected_fingerprint: str = "") -> dict:
    archived = _rel(ctx, path)

    def verify_destination() -> None:
        try:
            current = read_bytes_snapshot(path)
        except OSError as exc:
            raise _archive_conflict(rel) from exc
        if ((expected_identity and current.identity != expected_identity)
                or (expected_fingerprint and fingerprint_bytes(current.data) != expected_fingerprint)):
            raise _archive_conflict(rel)

    try:
        verify_destination()
        if reconcile:
            with_index(ctx, lambda index: index.upsert(path))
            verify_destination()
        with_index(ctx, lambda index: index.remove(rel))
        verify_destination()
        if operation_id or not _already_recorded(ctx, "archive_note", archived):
            _record(ctx, "archive_note", archived, operation_id,
                    before_confirmation=verify_destination)
    except Refusal:
        raise
    except Exception as exc:
        if operation_id:
            raise OperationCompletionUncertain(operation_id, exc) from exc
        raise
    return {"archived": archived, "path": archived, "from": rel}


def _recover_archive(ctx: Context, path: Path, reason: str) -> dict:
    archived = _rel(ctx, path)
    rel = archived.removeprefix("Archive/")
    original = ctx.vault.root / rel
    slot = archive_removal_slot(original)
    has_slot = os.path.lexists(slot.parent)
    if has_slot and os.path.lexists(slot):
        raise Refusal("ARCHIVE_RECOVERY_CONFLICT", f"Inspect preserved archive removal state at {_rel(ctx, slot.parent)}.")
    writer = ctx.extras.get("vault_writer")
    if not isinstance(writer, VaultWriter):
        raise TypeError(f"{archived} is already archived")
    snapshot = read_bytes_snapshot(path)
    metadata, _, _ = notes.parse(snapshot.data.decode("utf-8", errors="replace"))
    operation_id = metadata.get("archive_operation_id")
    if not isinstance(operation_id, str) or not re.fullmatch(r"[a-f0-9]{16}", operation_id):
        raise _archive_conflict(rel)
    intent = writer.archive_intent(operation_id)
    required = {"source": rel, "destination": archived, "session": ctx.session or "",
                "publication": "confirmed",
                "destination_fingerprint": fingerprint_bytes(snapshot.data)}
    if (not intent or any(intent.get(key) != value for key, value in required.items())
            or intent.get("removal") not in ("authorized", "confirmed")
            or metadata.get("archived_reason") != reason or os.path.lexists(original)):
        raise _archive_conflict(rel)
    if ctx.tier != "curate":
        _writable(ctx, original)
        if Path(rel).parts[:1] == ("Projects",) and len(Path(rel).parts) == 2:
            raise _archive_conflict(rel)
    if writer.archive_completed(intent):
        raise TypeError(f"{archived} is already archived")
    if has_slot:
        slot_identity = intent.get("removal_slot_identity")
        if os.name == "nt" or intent.get("removal") != "confirmed" or not isinstance(slot_identity, str):
            raise Refusal("ARCHIVE_RECOVERY_CONFLICT",
                          f"Inspect preserved archive removal state at {_rel(ctx, slot.parent)}.")
        try:
            clear_confirmed_archive_slot(original, slot_identity)
        except OSError as exc:
            raise Refusal("ARCHIVE_RECOVERY_CONFLICT",
                          f"Inspect preserved archive removal state at {_rel(ctx, slot.parent)}.") from exc
    writer.record_archive_intent(intent)
    return _finish_archive(ctx, path, rel, operation_id, reconcile=True,
                           expected_identity=snapshot.identity,
                           expected_fingerprint=required["destination_fingerprint"])


def _own_archive_copy(ctx: Context, rel: str) -> bool:
    """Whether Archive/<rel> is this very note's copy: same body, and it says where it came from.

    The test for a move that was interrupted after the copy and before the source was removed.
    A different note that happens to sit at the destination never matches.
    """
    source = ctx.vault.root / rel
    dest = ctx.vault.root / "Archive" / rel
    try:
        if not (source.is_file() and dest.is_file()):
            return False
        copy, original = notes.load(dest), notes.load(source)
        if copy.frontmatter.get("archived_from") != rel or copy.body != original.body:
            return False
        # Archive adds these fields. All other source metadata must survive the move.
        added = {"archived_from", "archived_at", "archived_reason", "archive_operation_id"}
        source_metadata = {key: value for key, value in original.frontmatter.items() if key not in added}
        archived_metadata = {key: value for key, value in copy.frontmatter.items() if key not in added}
        return source_metadata == archived_metadata
    except (OSError, ValueError, TypeError):
        return False


def _already_recorded(ctx: Context, tool_name: str, rel: str) -> bool:
    """Whether this session already holds the write event for `rel` (no second success event)."""
    if not ctx.session:
        return False
    try:
        from .sessions import _store
        return any(e.get("type") == "write" and e.get("tool") == tool_name and e.get("path") == rel
                   for e in _store(ctx).events(ctx.session))
    except Exception:                                   # noqa: BLE001 - compatibility for other writers
        return False


def _record(ctx: Context, tool_name: str, rel: str, operation_id: str = "", *,
            before_confirmation=None) -> None:
    if ctx.session:
        from .sessions import _event, _store
        if operation_id:
            _store(ctx).append_archive_event(ctx.session, rel, operation_id,
                                             validate_destination=before_confirmation)
        else:
            _event(ctx, {"type": "write", "tool": tool_name, "path": rel})


def _diff(before: str, after: str, rel: str) -> str:
    lines = difflib.unified_diff(before.splitlines(), after.splitlines(), f"a/{rel}", f"b/{rel}",
                                 lineterm="", n=1)
    text = "\n".join(lines)
    return text if len(text) <= 4000 else text[:4000] + "\n... (diff clipped)"


def _writable(ctx: Context, path: Path) -> None:
    """The edit tools' own confinement: only inside Notes/ or Projects/."""
    rel = path.relative_to(ctx.vault.root).parts
    if not rel or rel[0] not in ("Notes", "Projects"):
        raise TypeError(f"{path.relative_to(ctx.vault.root).as_posix()!r} is not one of the "
                        f"librarian's own notes (Notes/ or Projects/)")


_QUOTED = re.compile(r'"([^"\n]*)"|“([^”\n]*)”')   # every span, so pairs never shift
_QUOTE_MIN_WORDS = 6


_WIKILINK = re.compile(r"\[\[([^\]\n]+)\]\]")


def _named_notes(engine, items: list) -> tuple[list[str], list[str]]:
    """(Source notes, other notes) named by `related` items and [[links]] (path, link or
    plain name)."""
    sources: list[str] = []
    others: list[str] = []
    for item in items:
        name = str(item).strip().strip("[]").split("|", 1)[0].split("#", 1)[0]
        name = name.rsplit("/", 1)[-1]
        name = name[:-3] if name.lower().endswith(".md") else name
        row = engine.index.note_row(name) if name else None
        if row is None:
            continue
        bucket = sources if row["shape"] == "source" else others
        if row["name"] not in bucket:
            bucket.append(row["name"])
    return sources, others


def _check_related_quotes(ctx: Context, related: Any, text: str, links: str = "") -> None:
    """A note that names Sources - in `related`, or by a [[link]] in its body (`links`,
    else `text`; LH-2 attempt 4 linked its Source only in the body) - quotes them truly
    (LH-2, 2026-12-10: a synthesis note said every quotation was checked, and one was not
    in the source). A quotation found in another note the body links to is that note's
    words, and passes.

    Each double-quoted span of six or more words must be found in one of those Sources as
    check_quote finds a citable quote: in its own passages, never only on the summary card
    of a Source that has them (LH-2 attempt 3: card lines were quoted while the note said
    they were paraphrased). Quotes of anything else, and notes naming no Source, are not
    checked."""
    prose = re.sub(r"`[^`\n]*`", "", re.sub(r"```.*?```", "", text or "", flags=re.S))
    spans = [m.group(1) or m.group(2) for m in _QUOTED.finditer(prose)]
    pieces = [p.strip(" .,;:") for s in spans for p in re.split(r"\.\.\.|…", s)]
    pieces = [p for p in pieces if len(re.findall(r"\w+", p)) >= _QUOTE_MIN_WORDS]
    # Where each long quotation stands: the line it is on, for the attribution check below.
    lines_of: dict[str, str] = {}
    for line in prose.splitlines():
        for m in _QUOTED.finditer(line):
            for p in re.split(r"\.\.\.|…", m.group(1) or m.group(2)):
                lines_of.setdefault(p.strip(" .,;:"), line)
    items = list(related) if isinstance(related, list) else [related] if related else []
    items += _WIKILINK.findall(links or text or "")
    if not pieces or not items:
        return

    def check(engine):
        from .sessions import _normal, _quote_found, _quote_miss
        sources, others = _named_notes(engine, items)
        if not sources:
            return []
        def text_of(name):
            return _normal((ctx.vault.root / engine.index.note_row(name)["path"])
                           .read_text(encoding="utf-8", errors="replace"))
        other_text = " ".join(text_of(o) for o in others)
        source_text = " ".join(text_of(s) for s in sources)
        missing = []
        for piece in pieces:
            if engine.index.note_row(piece) is not None:      # a quoted note title
                continue
            holders = [s for s in sources if _quote_found(ctx, engine, s, piece)]
            if holders:
                # A quotation that sits beside exactly one linked Source is attributed to it:
                # found only in another named Source, it is the
                # wrong attribution, whatever the sets say. Ambiguous placement stays unchecked.
                beside, _ = _named_notes(engine, _WIKILINK.findall(lines_of.get(piece, "")))
                beside = [s for s in beside if s in sources]
                if len(beside) == 1 and beside[0] not in holders:
                    missing.append(f"\"{piece[:160]}\": the words are in {holders[0]!r}, not in "
                                   f"{beside[0]!r}, which this sentence attributes them to")
                continue
            # A Source's card line repeated in another note is still the card, not the
            # source (LH-2 attempt 5 quoted card lines an older linked note carried).
            if _normal(piece) in other_text and _normal(piece) not in source_text:
                continue
            missing.append(f"\"{piece[:160]}\": {_quote_miss(ctx, engine, sources[0], piece)}")
        return missing
    missing = IndexGateway(ctx).run(check)
    if missing:
        raise TypeError("this note names its sources, and these quotations are "
                        "not in them - quote the source word for word (check_quote), or "
                        "drop the quotation marks and say it is your reading: "
                        + "; ".join(missing[:3]))


def _editable(ctx: Context, path: Path, note: str) -> notes.Note:
    """edit_note's target checks: one of the librarian's own notes, untyped."""
    _writable(ctx, path)
    current = notes.load(path)
    if str(current.frontmatter.get("type", "")) in TYPED_SHAPES - {"project"}:
        raise TypeError(f"{note!r} is a {current.frontmatter['type']} note: it has its own tools")
    return current


@tool("write_note", tier="contribute", effect="vault_write", scope="session",
      intent=_write_note_intent,
      returns=("written", "path", "created", "diff", "findable", "revision"),
      card=Card("Write one of your own notes for the person - a study plan, a reading list, "
                "a guide to what you found - in Notes/ or Projects/<project>/",
                "the person asks for a note, plan, list or guide to be saved in the library",
                "folder is 'Notes', or 'Projects/<project>' for a project that already exists "
                "(create_project first). Returns the path: only say a note exists once this "
                "returns it. A research guide whose claims cite sources is an Offering "
                "(draft_offering), not this. mode=replace rewrites only a note you wrote that "
                "nobody has edited since - the way to rewrite a whole note, with the "
                "`revision` you read it at"))
def write_note(ctx: Context, folder: str, name: str, body: str,
               frontmatter: dict | None = None,
               mode: Literal["create", "replace"] = "create", revision: str = "") -> dict:
    # `revision` is checked by the registry against this call's intent (CORE-05).
    target = _folder(ctx, folder)
    safe = _note_name(name)
    path = target / f"{safe}.md"
    rel = path.relative_to(ctx.vault.root).as_posix()
    elsewhere = [p for p in _existing(ctx, safe) if p.resolve() != path.resolve()]
    if elsewhere:
        # Note names are unique across the vault (UNIQUE_NOTE_NAMES).
        raise TypeError(f"a note named {safe!r} already exists at "
                        f"{elsewhere[0].relative_to(ctx.vault.root).as_posix()}: choose "
                        f"another name, or edit_note that one")
    fields = {k: v for k, v in (frontmatter or {}).items() if k not in PROTECTED_FIELDS}
    before = ""
    if path.exists():
        if mode != "replace":
            raise TypeError(f"{rel} already exists: mode='replace' rewrites a note you wrote, "
                            f"or use edit_note to change part of it")
        current = notes.load(path)
        fm = current.frontmatter
        if fm.get("written_by") != "librarian" or \
                fm.get("librarian_digest") != _digest(current.body):
            raise Refusal("PERSON_CONFIRMS", f"{rel} has been edited by a person since the "
                                             f"librarian wrote it (or was never the "
                                             f"librarian's): it is not replaced. Use edit_note "
                                             f"to add to it, or ask the person")
        before = path.read_text(encoding="utf-8")
        fields = {**{k: v for k, v in fm.items() if k not in PROTECTED_FIELDS}, **fields}
    text_body = body if body.lstrip().startswith("# ") else f"# {safe}\n\n{body.strip()}\n"
    fm = {"type": "note", **fields, "written_by": "librarian",
          "created": fields.get("created") or now_iso()[:10],
          "librarian_digest": _digest(text_body)}
    if ctx.session:
        fm.setdefault("session", ctx.session)
    # Fail before touching Markdown if the owning Core index is already shut
    # down. Registry callers keep the surrounding write on VaultWriter.
    IndexGateway(ctx).run(lambda engine: None)
    _check_related_quotes(ctx, fm.get("related"), text_body)
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = notes.render(fm, text_body)
    atomic_write_text(path, rendered)
    def reindex(index):
        index.upsert(path)
        row = index.note_row(safe)
        return dict(row) if row is not None else None
    row = with_index(ctx, reindex)
    _record(ctx, "write_note", rel)
    out = {"written": rel, "path": rel, "created": not before,
           "diff": _diff(before, rendered, rel),
           # findable by search, not merely indexed: a note with no shape is in no intent
           "findable": row is not None and bool(row["shape"])}
    if row is not None and not row["shape"]:
        out["warning"] = ("written, but this library's content model has no `note` shape, so "
                          "search cannot return it (the `made` intent): a person copies the "
                          "`note` row from the starter Note Content Model's `## Shapes` table "
                          "into About/Note Content Model.md (doctor says the same)")
    return out


@tool("edit_note", tier="contribute", effect="vault_write", scope="session",
      resolve={"note": "note"}, intent=_edit_note_intent,
      returns=("edited", "path", "diff", "revision"),
      card=Card("Add to or replace one section of a note in Notes/ or Projects/, or set its "
                "frontmatter fields (aliases, related, status...)",
                "a note of yours, or a project's working note, needs a section added or "
                "changed",
                "Always name the `section` (its heading) and give `text`: append adds to the "
                "end of it (creating it if missing), replace swaps its text. To rewrite a whole "
                "note you wrote, use write_note(mode='replace'). Sources, Concepts, Offerings "
                "and Applications have their own tools. A note that already exists is replaced only with the `revision` you read it at (get_note returns it, and every write returns the next): one changed since is not overwritten"))
def edit_note(ctx: Context, note: str, section: str = "", text: str = "",
              mode: Literal["append", "replace"] = "append", fields: dict | None = None,
              revision: str = "") -> dict:
    # `revision` is checked by the registry against this call's intent (CORE-05).
    path = _one_note(ctx, note)
    current = _editable(ctx, path, note)
    if not section and not fields:
        raise TypeError("give a section and text to add or replace, or fields to set")
    before = path.read_text(encoding="utf-8")
    body = current.body
    if section:
        body = (notes.append_to_section(body, section, text) if mode == "append"
                else notes.with_section(body, section, text))
    fm = dict(current.frontmatter)
    blocked = sorted(set(fields or {}) & PROTECTED_FIELDS)
    if blocked:
        raise TypeError(f"fields {blocked} are set by the librarian itself, not edited")
    fm.update(fields or {})
    # Only a note still exactly as the librarian left it keeps a live digest: a person's
    # edit, once made, keeps it protected from replacement.
    if fm.get("written_by") == "librarian" and \
            fm.get("librarian_digest") == _digest(current.body):
        fm["librarian_digest"] = _digest(body)
    rendered = notes.render(fm, body)
    IndexGateway(ctx).run(lambda engine: None)
    _check_related_quotes(ctx, fm.get("related"), text if section else "", links=body)
    atomic_write_text(path, rendered)
    with_index(ctx, lambda index: index.upsert(path))
    rel = path.relative_to(ctx.vault.root).as_posix()
    _record(ctx, "edit_note", rel)
    return {"edited": rel, "path": rel, "diff": _diff(before, rendered, rel)}


@tool("update_project", tier="contribute", effect="vault_write", scope="session",
      resolve={"name": "note"}, intent=_update_project_intent,
      returns=("updated", "path", "diff", "revision"),
      card=Card("Change a Project note after it was created: its stage, goal, summary, "
                "horizon, disqualifiers or fixed constraints",
                "a pursuit's stage or goal has changed, or it was created with too little",
                "Values are checked against the vault's content model. A note that already exists is replaced only with the `revision` you read it at (get_note returns it, and every write returns the next): one changed since is not overwritten"))
def update_project(ctx: Context, name: str, stage: str = "", goal: str = "", summary: str = "",
                   horizon: str = "", disqualifiers: list[str] | None = None,
                   constraints: dict | None = None, revision: str = "") -> dict:
    # `revision` is checked by the registry against this call's intent (CORE-05).
    from ..search import Constraints
    from .sessions import _axis_value
    path = ctx.vault.project_note(name)
    if not path.exists():
        raise TypeError(f"no Project note {name!r}: create_project first")
    current = notes.load(path)
    before = path.read_text(encoding="utf-8")
    fm, body = dict(current.frontmatter), current.body
    checked_stage, bounds = IndexGateway(ctx).run(lambda engine: (
        _axis_value(engine.index.model, "project", "stage", stage) if stage else "",
        Constraints.of(constraints, engine.permitted_axes("source")).values
        if constraints is not None else None))
    if stage:
        fm["stage"] = checked_stage
    if horizon:
        fm["horizon"] = horizon
    if disqualifiers is not None:
        fm["disqualifiers"] = [d for d in disqualifiers if str(d).strip()]
        body = notes.with_section(body, "Standing Disqualifiers",
                                  "\n".join(f"- {d}" for d in fm["disqualifiers"]) or
                                  "None stated.")
    if constraints is not None:
        fm["constraints"] = {a: list(v) for a, v in bounds.items()}
        body = notes.with_section(body, "Fixed Constraints", "\n".join(
            f"- {a}: {', '.join(v)}" for a, v in bounds.items()) or "None stated.")
    if goal:
        body = notes.with_section(body, "Goal", goal.strip())
    if summary:
        body = notes.with_section(body, "Summary", summary.strip())
    rendered = notes.render(fm, body)
    if rendered == before:
        return {"updated": path.relative_to(ctx.vault.root).as_posix(), "diff": ""}
    atomic_write_text(path, rendered)
    with_index(ctx, lambda index: index.upsert(path))
    rel = path.relative_to(ctx.vault.root).as_posix()
    _record(ctx, "update_project", rel)
    return {"updated": rel, "path": rel, "diff": _diff(before, rendered, rel)}


@tool("archive_note", tier="contribute", effect="vault_write", scope="session",
      resolve={"note": "note"}, intent=_archive_note_intent,
      returns=("archived", "path", "from"),
      card=Card("Move a note out of the way into Archive/, keeping it (nothing is deleted)",
                "a note of yours is obsolete or was written in error",
                "Only your own notes (Notes/, a project's working notes) - never a Source, "
                "Concept, Offering or Application: a duplicate source still in staging is "
                "rejected there (staging_decide), an accepted one is the person's to archive. "
                "Links by name keep resolving"))
def archive_note(ctx: Context, note: str, reason: str) -> dict:
    path = _one_note(ctx, note)
    rel = path.relative_to(ctx.vault.root)
    if not reason.strip():
        raise TypeError("say why it is archived")
    if rel.parts[0] == "Archive":
        return _recover_archive(ctx, path, reason.strip())
    if ctx.tier != "curate":
        _writable(ctx, path)
        if rel.parts[0] == "Projects" and len(rel.parts) == 2:
            raise TypeError("a Project note itself is archived by the person, not the librarian")
    source = read_bytes_snapshot(path)
    prepared = ctx.extras.get("_prepared_write") or {}
    if prepared.get("archive_source_identity", source.identity) != source.identity:
        raise _archive_conflict(rel.as_posix())
    source_fingerprint = fingerprint_bytes(source.data)
    source_text = source.data.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    metadata, body, _ = notes.parse(source_text)
    fm = {**metadata, "archived_from": rel.as_posix(), "archived_at": now_iso()[:10],
          "archived_reason": reason.strip()}
    dest = ctx.vault.root / "Archive" / rel
    IndexGateway(ctx).run(lambda engine: None)
    resuming = dest.exists()
    if resuming and not _own_archive_copy(ctx, rel.as_posix()):
        # Never replace what is there: the person decides.
        raise TypeError(f"Archive/{rel.as_posix()} already exists and is not a copy of this note; "
                        "nothing was moved. Rename or remove that file, then archive again")
    writer = ctx.extras.get("vault_writer")
    operation_id = ""
    if isinstance(writer, VaultWriter):
        if resuming:
            operation_id = notes.load(dest).frontmatter.get("archive_operation_id")
            if not isinstance(operation_id, str) or not re.fullmatch(r"[a-f0-9]{16}", operation_id):
                raise _archive_conflict(rel.as_posix())
            archived = read_bytes_snapshot(dest)
        else:
            operation_id = writer.archive_operation_id()
            fm["archive_operation_id"] = operation_id
        rendered = notes.render(fm, body)
        expected = {"operation_id": operation_id, "source": rel.as_posix(),
                    "source_identity": source.identity, "source_fingerprint": source_fingerprint,
                    "destination": _rel(ctx, dest), "session": ctx.session or "",
                    "destination_fingerprint": fingerprint_bytes(archived.data if resuming else rendered.encode("utf-8")),
                    "publication": "confirmed" if resuming else "pending"}
        if resuming:
            prior = writer.archive_intent(operation_id)
            if prior not in (expected, {**expected, "removal": "authorized"}):
                raise _archive_conflict(rel.as_posix())
        writer.record_archive_intent(prior if resuming else expected)
    else:
        if resuming:
            raise _archive_conflict(rel.as_posix())
        rendered = notes.render(fm, body)
    if not resuming:
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            atomic_write_text(dest, rendered, durable_create=True)
        except FileExistsError as exc:
            raise _archive_conflict(rel.as_posix()) from exc
    # The source is removed only once the destination is read back and is this note.
    if not _own_archive_copy(ctx, rel.as_posix()):
        raise RuntimeError(f"the archived copy of {rel.as_posix()} could not be verified; "
                           "the note was left where it is")
    if notes.load(dest).frontmatter.get("archived_reason") != reason.strip():
        raise _archive_conflict(rel.as_posix())
    destination = read_bytes_snapshot(dest)
    destination_fingerprint = fingerprint_bytes(destination.data)
    if isinstance(writer, VaultWriter) and destination_fingerprint != expected["destination_fingerprint"]:
        raise _archive_conflict(rel.as_posix())
    if isinstance(writer, VaultWriter) and not resuming:
        writer.record_archive_intent({**expected, "publication": "confirmed"})
    with_index(ctx, lambda index: index.upsert(dest))
    try:
        revisions_match = (file_identity(path.stat()) == source.identity
                           and file_identity(dest.stat()) == destination.identity
                           and fingerprint(path) == source_fingerprint
                           and fingerprint(dest) == destination_fingerprint)
    except FileNotFoundError as exc:
        raise _archive_conflict(rel.as_posix()) from exc
    if not revisions_match:
        raise _archive_conflict(rel.as_posix())
    if isinstance(writer, VaultWriter):
        removal_intent = {**expected, "publication": "confirmed", "removal": "authorized"}
        writer.record_archive_intent(removal_intent)
    try:
        if isinstance(writer, VaultWriter) and os.name != "nt":
            def confirm_removal(slot_identity: str) -> None:
                writer.record_archive_intent({**removal_intent, "removal": "confirmed",
                                              "removal_slot_identity": slot_identity})

            unlink_archive_source(path, source, confirm_removal=confirm_removal)
        else:
            unlink_archive_source(path, source)
    except OSError as exc:
        slot = archive_removal_slot(path)
        if slot.parent.exists():
            raise Refusal("ARCHIVE_RECOVERY_CONFLICT",
                          f"Inspect preserved archive removal state at {_rel(ctx, slot.parent)}.") from exc
        if isinstance(exc, (FileChangedError, FileNotFoundError)):
            raise _archive_conflict(rel.as_posix()) from exc
        raise
    return _finish_archive(ctx, dest, rel.as_posix(), operation_id,
                           expected_identity=destination.identity,
                           expected_fingerprint=destination_fingerprint)
