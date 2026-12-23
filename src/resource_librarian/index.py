"""The derived index: notes -> SQLite rows, FTS5 chunks, facets and links.

Everything here is rebuildable (`MARKDOWN_IS_TRUTH`): it lives in
`.librarian/derived/index.sqlite`, and deleting it costs only the seconds a
rebuild takes.

**The cost of a write is the note, not the vault.** V1 refreshed the whole
index after every promotion (2.2 s at 600 notes, so filling a vault cost
O(n²)). Here `upsert(path)` replaces one note's rows and FTS entries and
touches nothing else, and `refresh()` reads only the files whose size or
modification time changed. A full rebuild happens when it is asked for, or
when the content model changed, because section roles and filterable axes
come from it and every note's rows depend on them.

**What is indexed as what** comes from the content model, not from code:
- a note's sections are chunked, and each chunk carries the section's role:
  `claim` (evidence the source does the thing), `caveat` (evidence *about* it),
  or skipped (link and record lists, which match words without meaning them);
- a note's filterable values (`facet`) are the axes the content model declares
  for its shape and kind, plus its kind and topics;
- document text (PDF pages) is chunked under its Source note with the role
  `document`, and is searched only when asked for, so a long PDF cannot
  outvote the notes (V1's lesson: counting sections rewards verbose notes).
"""
from __future__ import annotations

import hashlib
import json
import queue
import re
import sqlite3
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, TypeVar

from . import notes, schema
from .file_access import FileChangedError, file_access, file_identity, read_bytes_snapshot
from .rules import Refusal
from .vault import Vault, now_iso

WAL_SIZE_LIMIT = 64 * 1024 * 1024   # bytes kept of the write-ahead log after a checkpoint
SCHEMA_VERSION = 6          # 6: complete attached-workspace chunks, including short tails/repeated headings
                            # 4: document identity and duplicate layers (DEPLOY-04)
                            # 5: adopted classification by declared type (REMED-01)
TARGET_CHARS = 1200
MIN_CHARS = 80
REFRESH_RECONCILIATION_PASSES = 3

T = TypeVar("T")

SCHEMA = """
CREATE TABLE IF NOT EXISTS note (
  path         TEXT PRIMARY KEY,
  name         TEXT NOT NULL,
  name_lower   TEXT NOT NULL,
  shape        TEXT NOT NULL,
  kind         TEXT NOT NULL,
  title        TEXT NOT NULL,
  aliases      TEXT NOT NULL,          -- lower-case, one per line
  topic        TEXT NOT NULL,
  bottom_line  TEXT NOT NULL,
  frontmatter  TEXT NOT NULL,          -- JSON
  hash         TEXT NOT NULL,
  mtime        REAL NOT NULL,
  mtime_ns     INTEGER NOT NULL,
  size         INTEGER NOT NULL,
  file_identity TEXT NOT NULL,
  parse_error  TEXT NOT NULL,
  indexed_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_note_name ON note(name);
CREATE INDEX IF NOT EXISTS idx_note_shape ON note(shape, kind);

CREATE TABLE IF NOT EXISTS chunk (
  id       INTEGER PRIMARY KEY,
  path     TEXT NOT NULL,
  note     TEXT NOT NULL,
  ordinal  INTEGER NOT NULL,
  heading  TEXT NOT NULL,
  role     TEXT NOT NULL,              -- claim | caveat | document
  text     TEXT NOT NULL,
  hash     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chunk_path ON chunk(path);
CREATE INDEX IF NOT EXISTS idx_chunk_hash ON chunk(hash);

CREATE VIRTUAL TABLE IF NOT EXISTS chunk_fts USING fts5(
  heading, text, tokenize='porter unicode61'
);

CREATE TABLE IF NOT EXISTS facet (
  path   TEXT NOT NULL,
  note   TEXT NOT NULL,
  axis   TEXT NOT NULL,
  value  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_facet_axis ON facet(axis, value);
CREATE INDEX IF NOT EXISTS idx_facet_path ON facet(path);

CREATE TABLE IF NOT EXISTS component (
  path     TEXT NOT NULL,              -- the repository note's own path
  note     TEXT NOT NULL,
  address  TEXT NOT NULL,              -- a surveyed file, directory, module or entry point
  revision TEXT NOT NULL,              -- the tree or push it was read at
  evidence TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_component_note ON component(note);
CREATE INDEX IF NOT EXISTS idx_component_path ON component(path);

CREATE TABLE IF NOT EXISTS link (
  path  TEXT NOT NULL,
  src   TEXT NOT NULL,
  dst   TEXT NOT NULL                  -- lower-case note name
);
CREATE INDEX IF NOT EXISTS idx_link_dst ON link(dst);
CREATE INDEX IF NOT EXISTS idx_link_path ON link(path);

-- Keyed by the chunk's content hash, so a re-embed happens only for text
-- that is new, and a note moved or renamed keeps its vectors.
CREATE TABLE IF NOT EXISTS embedding (
  hash    TEXT NOT NULL,
  model   TEXT NOT NULL,
  dim     INTEGER NOT NULL,
  vector  BLOB NOT NULL,
  PRIMARY KEY (hash, model)
);

CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


@dataclass
class Chunk:
    heading: str
    role: str
    text: str

    @property
    def hash(self) -> str:
        return hashlib.sha256(f"{self.heading}\n{self.text}".encode("utf-8")).hexdigest()[:24]


@dataclass
class RefreshReport:
    upserted: list[str] = field(default_factory=list)
    unchanged: int = 0
    removed: list[str] = field(default_factory=list)
    rebuilt: bool = False
    reason: str = ""
    moved: list[dict[str, str]] = field(default_factory=list)   # DEPLOY-04
    # MF-014: what happened to vanished notes' document text: carried, kept, purged.
    document_text: dict[str, list[dict[str, Any]]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"upserted": len(self.upserted), "unchanged": self.unchanged,
                "removed": len(self.removed), "rebuilt": self.rebuilt, "reason": self.reason,
                "sample": self.upserted[:10],
                **({"moved": self.moved[:20]} if self.moved else {}),
                **({"document_text": {k: v[:20] for k, v in self.document_text.items()}}
                   if self.document_text else {})}


# ------------------------------------------------------------------ chunking

def split_text(text: str, target: int = TARGET_CHARS) -> list[str]:
    """Paragraph-bounded pieces of about `target` characters."""
    text = text.strip()
    if len(text) <= target:
        return [text] if text else []
    pieces, current, size = [], [], 0
    for para in re.split(r"\n\s*\n", text):
        para = para.strip()
        if not para:
            continue
        if size + len(para) > target and current:
            pieces.append("\n\n".join(current))
            current, size = [], 0
        while len(para) > target * 2:             # one enormous paragraph
            pieces.append(para[:target])
            para = para[target:]
        current.append(para)
        size += len(para)
    if current:
        pieces.append("\n\n".join(current))
    return pieces


def chunk_note(note: notes.Note, model: schema.ContentModel) -> list[Chunk]:
    """One chunk per section, split on paragraphs when long. The text before
    the first heading (usually the `# Title`) is a claim: it names the note."""
    out: list[Chunk] = []
    for heading, text in note.sections().items():
        role = model.section_role(heading) if heading else "claim"
        if role == "skip":
            continue
        for piece in split_text(text):
            if len(piece) < MIN_CHARS and out and out[-1].heading == heading:
                continue
            out.append(Chunk(heading, role, piece))
    if not out and note.body.strip():
        out.append(Chunk("", "claim", note.body.strip()[:TARGET_CHARS]))
    return out


def _title(note: notes.Note) -> str:
    if note.frontmatter.get("title"):
        return str(note.frontmatter["title"])
    match = re.search(r"^# +(.+)$", note.body, re.M)
    return match.group(1).strip() if match else note.name


def fold(text: Any) -> str:
    """Lower case without accents - "Zürich" -> "zurich", "café" -> "cafe" - the way the
    FTS index's own tokenizer (unicode61, remove_diacritics) already reads text, so the
    Python-side checks and name lookups agree with it."""
    decomposed = unicodedata.normalize("NFKD", str(text or ""))
    return "".join(c for c in decomposed if not unicodedata.combining(c)).lower()


def _as_list(value: Any) -> list[str]:
    if value in (None, ""):
        return []
    return [str(v) for v in value] if isinstance(value, list) else [str(value)]


# --------------------------------------------------------------------- index

class Index:
    def __init__(self, vault: Vault):
        self.vault = vault
        self.path = vault.derived / "index.sqlite"
        self._model: schema.ContentModel | None = None
        # One connection per thread: a surface may call from several, and a
        # SQLite connection must stay on the thread that made it. WAL mode
        # lets the readers run beside a writer.
        self._local = threading.local()
        self._all: list[sqlite3.Connection] = []

    # -- connection -----------------------------------------------------------
    @property
    def conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # Keep Python's connection-level timeout aligned with the explicit
            # SQLite busy handler below.  A 30-second constructor default can
            # otherwise obscure the bounded five-second Core contract on a
            # Windows WAL contention path.
            conn = sqlite3.connect(self.path, timeout=5)
            conn.row_factory = sqlite3.Row
            conn.create_function("fold", 1, fold, deterministic=True)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            # Windows can transiently hold a WAL reader during a checkpoint.
            # Bounded waiting makes the Core retryable without an indefinite
            # UI hang; adapters never open this file themselves.
            conn.execute("PRAGMA busy_timeout=5000")
            # A checkpointed log is cut back to this size instead of being kept at its peak:
            # one rebuild left a 6.8 GB log beside a 6.8 GB index.
            conn.execute(f"PRAGMA journal_size_limit={WAL_SIZE_LIMIT}")
            conn.executescript(SCHEMA)
            from .document_identity import TABLE as DOCUMENT_TABLE
            conn.executescript(DOCUMENT_TABLE)
            columns = {row[1] for row in conn.execute("PRAGMA table_info(note)")}
            if "mtime_ns" not in columns:
                conn.execute("ALTER TABLE note ADD COLUMN mtime_ns INTEGER NOT NULL DEFAULT 0")
            if "file_identity" not in columns:
                conn.execute("ALTER TABLE note ADD COLUMN file_identity TEXT NOT NULL DEFAULT ''")
            self._local.conn = conn
            self._all.append(conn)
        return conn

    def truncate_wal(self) -> bool:
        """Fold the write-ahead log into the index and empty it; True when it was emptied.
        Best effort: a reader holding old frames leaves the log for the next attempt."""
        conn = getattr(self._local, "conn", None)
        if conn is None:
            return False
        try:
            busy, _log, _done = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        except sqlite3.Error:
            return False
        return not busy

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None
            if conn in self._all:
                self._all.remove(conn)

    def __enter__(self) -> "Index":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @property
    def model(self) -> schema.ContentModel:
        if self._model is None:
            self._model = schema.load(self.vault.root)
        return self._model

    def _adopted(self) -> bool:
        if getattr(self, "_adopted_cache", None) is None:
            from .content_roots import adopted
            self._adopted_cache = adopted(self.vault.root)
        return self._adopted_cache

    def _meta(self, key: str, default: str = "") -> str:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def _set_meta(self, key: str, value: str) -> None:
        self.conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, value))

    def _model_hash(self) -> str:
        path = self.vault.root / schema.MODEL_PATH
        data = path.read_bytes() if path.exists() else b""
        # DEPLOY-03: what counts as a document (and a workspace document) follows
        # the content-roots manifest, so changing it rebuilds the index.
        from .content_roots import manifest_bytes
        data += manifest_bytes(self.vault.root)
        return hashlib.sha256(data + str(SCHEMA_VERSION).encode()).hexdigest()[:16]

    def stale_reason(self) -> str:
        """Why the whole index must be rebuilt, or empty if it need not be."""
        if not self._meta("model_hash"):
            return "the index has never been built"
        if self._meta("model_hash") != self._model_hash():
            return "the content model or the index format changed"
        return ""

    # -- writes: one note -----------------------------------------------------
    def _index_paths(self):
        from .workspace_documents import index_paths
        return index_paths(self.vault)

    def _path_key(self, path):
        from .workspace_documents import key
        return key(self.vault, path)

    def upsert(self, path: Path, *, commit: bool = True, force: bool = False) -> bool:
        """Index one note. Returns False when its content was already indexed."""
        path = Path(path)
        from .credentials import credential_path, generated_path
        from .deploy_survey import is_link
        if credential_path(path) or generated_path(path) or 'graphify-out' in path.parts or is_link(path):
            return False
        rel = self._path_key(path)
        from .workspace_documents import classification, document, is_projection
        root = classification(self.vault, path)
        external = not path.is_relative_to(self.vault.root)
        if (external and (root is None or root.get('authorship') != 'owner_created')
                or root and root.get('authorship') == 'third_party'):
            return False  # Refuse before opening original third-party bytes.
        workspace = bool(root and root.get('authorship') == 'owner_created'
                         and (external or root.get('access') == 'read_only'))
        if path.resolve().is_relative_to((self.vault.librarian / 'conversions').resolve()):
            return False  # Paid generated material is never a catalogue note.
        snapshot = read_bytes_snapshot(path)
        # Preserve Path.read_text's historical universal-newline semantics
        # while obtaining bytes/metadata from one binary handle.
        text = snapshot.data.decode("utf-8", errors="replace")
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        if workspace:
            name, fm, body, error = document(self.vault, path, snapshot)
            text = notes.render(fm, body)
        else:
            name = path.stem
            fm, body, error = notes.parse(text)
            if is_projection(self.vault, path):name = 'Folder - ' + str(fm.get('title') or 'attached') + ' - ' + path.stem[:8]
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]
        row = self.conn.execute("SELECT hash FROM note WHERE path = ?", (rel,)).fetchone()
        # DEPLOY-04: what this path holds now, for identity across moves and
        # for explainable duplicates.
        from .document_identity import remember
        remember(self.conn, rel, snapshot.data, text, fm if not error else {},
                 snapshot.device, snapshot.inode)
        if row and row["hash"] == digest and not force:
            self.conn.execute(
                "UPDATE note SET mtime = ?, mtime_ns = ?, size = ?, file_identity = ? WHERE path = ?",
                (snapshot.mtime, snapshot.mtime_ns, snapshot.size, snapshot.identity, rel))
            if commit:
                self.conn.commit()
            return False
        self._delete_rows(rel)
        note = notes.Note(name=name, path=path, frontmatter=fm, body=body,
                          parse_error=error)
        model = self.model
        from .content_roots import WORKSPACE_DOCUMENT, is_managed
        if workspace:
            shape = WORKSPACE_DOCUMENT
        elif not error and self._adopted() and not is_managed(note, model):
            # DEPLOY-03 / REMED-01: in an adopted library, a file that does not
            # declare a managed type is the folder's own documentation - a
            # workspace document whatever folder it sits in, and never rewritten.
            # A docs tree's `title:`-only README is one too.
            shape = WORKSPACE_DOCUMENT
        else:
            shape = model.shape_of(note, self.vault.root) if model.found else ""
        kind = str(fm.get("kind") or "") if shape == "source" else \
            str(fm.get("concept_kind") or fm.get("offering_kind") or "")
        topics = _as_list(fm.get("primary_topic")) + _as_list(fm.get("secondary_topics"))
        aliases = [a.lower() for a in _as_list(fm.get("aliases"))]
        self.conn.execute(
            "INSERT INTO note(path, name, name_lower, shape, kind, title, aliases, topic, "
            "bottom_line, frontmatter, hash, mtime, mtime_ns, size, file_identity, "
            "parse_error, indexed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (rel, note.name, note.name.lower(), shape, kind, _title(note), "\n".join(aliases),
             topics[0] if topics else "", note.sections().get("Bottom Line", "")[:400],
             json.dumps(fm, default=str, ensure_ascii=False), digest, snapshot.mtime,
             snapshot.mtime_ns, snapshot.size, snapshot.identity, error, now_iso()))
        # Workspace originals are documents, not curated notes. Note section
        # dictionaries collapse repeated headings, apply skip roles and can
        # drop short split tails. Index the complete normalized representation.
        chunks = ([Chunk('Workspace content', 'claim', piece) for piece in split_text(text)]
                  if workspace and not error else chunk_note(note, model) if not error else [])
        self._insert_chunks(rel, note.name, chunks)
        facets: list[tuple[str, str]] = [("kind", kind)] if kind else []
        facets += [("topic", t) for t in topics]
        for axis in (model.axes_for(shape, kind) if shape else {}):
            facets += [(axis, v) for v in _as_list(fm.get(axis))]
        self.conn.executemany("INSERT INTO facet(path, note, axis, value) VALUES (?, ?, ?, ?)",
                              [(rel, note.name, a, v) for a, v in facets])
        targets = set(notes.wikilinks(body))
        for value in fm.values():
            for item in _as_list(value) if not isinstance(value, dict) else []:
                targets.update(notes.wikilinks(item))
        self.conn.executemany("INSERT INTO link(path, src, dst) VALUES (?, ?, ?)",
                              [(rel, note.name, t.lower()) for t in sorted(targets)])
        if shape == "source" and kind == "repository" and not error:
            from .components import addresses
            self.conn.executemany(
                "INSERT INTO component(path, note, address, revision, evidence) "
                "VALUES (?, ?, ?, ?, ?)",
                [(rel, note.name, a, r, e) for a, r, e in addresses(self.vault, fm)])
        if commit:
            self.conn.commit()
        return True

    def add_document_text(self, note_name: str, pages: list[str], *,
                          commit: bool = True,
                          attachment: tuple[str, str] | None = None) -> int:
        """Chunk a document's pages under its Source note, replacing any
        earlier text for that note. Returns the number of chunks.

        `attachment` is (the attached file as the note names it, the SHA of
        its bytes) - what the pages were read from. Without it the text is
        never carried to another note when this one moves (MF-014)."""
        row = self.conn.execute("SELECT path FROM note WHERE name = ? AND shape = 'source'",
                                (note_name,)).fetchone()
        if not row:
            raise LookupError(f"no source note named {note_name!r} in the index")
        ids = [r["id"] for r in self.conn.execute(
            "SELECT id FROM chunk WHERE path = ? AND role = 'document'", (row["path"],))]
        self._delete_chunk_ids(ids)
        chunks = [Chunk(f"p. {number}", "document", piece)
                  for number, page in enumerate(pages, 1) for piece in split_text(page)
                  if len(piece.strip()) >= 20]
        self._insert_chunks(row["path"], note_name, chunks, start=10_000)
        rel, digest = attachment or ("", "")
        self.conn.execute(
            "INSERT OR REPLACE INTO document_text(path, note, attachment, attachment_hash, "
            "added_at) VALUES (?, ?, ?, ?, ?)", (row["path"], note_name, rel, digest, now_iso()))
        if commit:
            self.conn.commit()
        return len(chunks)

    def remove(self, rel: str, *, commit: bool = True) -> None:
        self._delete_rows(rel)
        if commit:
            self.conn.commit()

    def _insert_chunks(self, rel: str, name: str, chunks: list[Chunk], start: int = 0) -> None:
        for ordinal, chunk in enumerate(chunks, start):
            cursor = self.conn.execute(
                "INSERT INTO chunk(path, note, ordinal, heading, role, text, hash) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (rel, name, ordinal, chunk.heading, chunk.role, chunk.text, chunk.hash))
            self.conn.execute("INSERT INTO chunk_fts(rowid, heading, text) VALUES (?, ?, ?)",
                              (cursor.lastrowid, chunk.heading, chunk.text))

    def _delete_chunk_ids(self, ids: list[int]) -> None:
        for chunk_id in ids:
            self.conn.execute("DELETE FROM chunk_fts WHERE rowid = ?", (chunk_id,))
            self.conn.execute("DELETE FROM chunk WHERE id = ?", (chunk_id,))

    def _delete_rows(self, rel: str, *, keep_documents: bool = True) -> None:
        role_clause = " AND role != 'document'" if keep_documents else ""
        ids = [r["id"] for r in self.conn.execute(
            f"SELECT id FROM chunk WHERE path = ?{role_clause}", (rel,))]
        self._delete_chunk_ids(ids)
        for table in ("note", "facet", "link", "component"):
            self.conn.execute(f"DELETE FROM {table} WHERE path = ?", (rel,))

    # -- writes: many notes ---------------------------------------------------
    def refresh(self) -> RefreshReport:
        """Bring the index up to date, reading only files that changed. Falls
        back to a full rebuild when the content model changed."""
        reason = self.stale_reason()
        if reason:
            report = self.rebuild()
            if report.reason:
                report.reason = f"{reason}; {report.reason}"
            else:
                report.reason = reason
            return report
        report = RefreshReport()
        settled = False
        for _attempt in range(REFRESH_RECONCILIATION_PASSES):
            known = {r["path"]: (r["mtime_ns"], r["size"], r["file_identity"]) for r in
                     self.conn.execute("SELECT path, mtime_ns, size, file_identity FROM note")}
            seen: set[str] = set()
            unchanged = 0
            changed_any = False
            transient_error = False
            for path in self._index_paths():
                rel = self._path_key(path)
                try:
                    with file_access(path):
                        stat = path.stat()
                    identity = file_identity(stat)
                    if known.get(rel) == (stat.st_mtime_ns, stat.st_size, identity):
                        seen.add(rel)
                        unchanged += 1
                        continue
                    changed = self.upsert(path, commit=False)
                except (FileNotFoundError, FileChangedError):
                    # A concurrent rename/delete is not an index failure.  Do
                    # not mark the vanished path seen; the reconciliation
                    # pass below removes it and discovers its destination.
                    transient_error = True
                    continue
                seen.add(rel)
                if changed:
                    changed_any = True
                    if rel not in report.upserted:
                        report.upserted.append(rel)
                else:
                    unchanged += 1
            for rel in sorted(set(known) - seen):
                # MF-014: a vanished note's document text is not deleted here.
                # With no note row it is unsearchable; whether it moved is
                # decided below, once the whole tree has been seen.
                self._delete_rows(rel)
                if rel not in report.removed:
                    report.removed.append(rel)
            if changed_any or report.removed:
                self.conn.commit()
            report.unchanged = unchanged
            if (not transient_error and not changed_any and not report.removed) or (
                self._indexed_metadata() == self._filesystem_metadata()
            ):
                settled = True
                break
        if not settled:
            report.reason = "the Markdown tree remained active; refresh again to observe later changes"
        # DEPLOY-04: only now, with the whole tree seen, can a vanished path and a
        # new one be recognised as one document that moved. Identity and the
        # document text that follows it are one transaction: a failure part way
        # leaves both as they were, for the next refresh to settle.
        from .document_identity import reconcile
        try:
            self._mark_orphaned_text()
            report.moved = reconcile(self.conn)
            report.document_text = self._settle_document_text(report.moved, settled)
        except BaseException:
            self.conn.rollback()
            raise
        self.conn.commit()
        return report

    # -- document text across moves (MF-014) ----------------------------------
    def _live_paths(self) -> set[str]:
        return {r["path"] for r in self.conn.execute("SELECT path FROM note")}

    def _attachment(self, rel: str) -> tuple[str, Path | None]:
        """The file a live note attaches (its `file`), and where it is now."""
        row = self.conn.execute("SELECT frontmatter FROM note WHERE path = ?", (rel,)).fetchone()
        if row is None:
            return "", None
        attached = str(json.loads(row["frontmatter"]).get("file") or "").strip()
        if not attached:
            return "", None
        path = (self.vault.root / attached).resolve()
        if self.vault.root not in path.parents or not path.is_file():
            return attached, None
        return attached, path

    def _legacy_manifest(self, name: str) -> tuple[str, str]:
        """What text indexed before MF-014 was read from, when it can still be shown.

        The sync stamp kept the attachment's path, size and mtime at reading
        time. If the file is still exactly that, its bytes are the ones read;
        otherwise the source of the text is unknown and it is never carried.
        """
        from .text import _file_hash
        stamp = self._meta(f"doc:{name}")
        parts = stamp.rsplit("|", 2)
        if len(parts) != 3:
            return "", ""
        attached, size, mtime = parts
        path = (self.vault.root / attached).resolve()
        if self.vault.root not in path.parents or not path.is_file():
            return attached, ""
        stat = path.stat()
        if f"{stat.st_size}" != size or f"{stat.st_mtime}" != mtime:
            return attached, ""
        return attached, _file_hash(path)

    def _mark_orphaned_text(self) -> None:
        """Record, for document text whose note is gone, that note's identity keys.

        Called before `reconcile` deletes the vanished document rows, so the
        keys survive for a later refresh. Text indexed before MF-014 gets its
        manifest from the sync stamp.
        """
        live = self._live_paths()
        paths = [r["path"] for r in self.conn.execute(
            "SELECT DISTINCT path FROM chunk WHERE role = 'document'")]
        manifests = {r["path"]: dict(r) for r in self.conn.execute("SELECT * FROM document_text")}
        for rel in paths:
            if rel in live:
                continue
            manifest = manifests.get(rel)
            if manifest is None:
                name = self.conn.execute("SELECT note FROM chunk WHERE path = ? AND "
                                         "role = 'document' LIMIT 1", (rel,)).fetchone()["note"]
                attached, digest = self._legacy_manifest(name)
                self.conn.execute(
                    "INSERT INTO document_text(path, note, attachment, attachment_hash, "
                    "added_at) VALUES (?, ?, ?, ?, ?)", (rel, name, attached, digest, now_iso()))
                manifest = {"orphaned_at": ""}
            if manifest.get("orphaned_at"):
                continue
            keys = self.conn.execute("SELECT file_key, byte_hash FROM document WHERE path = ?",
                                     (rel,)).fetchone()
            self.conn.execute(
                "UPDATE document_text SET orphaned_at = ?, file_key = ?, byte_hash = ? "
                "WHERE path = ?", (now_iso(), keys["file_key"] if keys else "",
                                   keys["byte_hash"] if keys else "", rel))

    def _settle_document_text(self, moves: list[dict[str, str]],
                              settled: bool) -> dict[str, list[dict[str, Any]]]:
        """Carry, keep or purge each orphan's document text.

        - Carried, chunk ids and all (so FTS rows and vectors stay), to the
          one candidate that holds no document text of its own and whose
          attachment is the very bytes the text was read from. A candidate is
          the note its identity moved to, or, failing that, a live note with
          its identity keys.
        - Kept, unsearchable, while more than one candidate qualifies (never
          guess between copies), or while the tree was still changing.
        - Purged otherwise: the note is gone, or its attachment changed.
        """
        from .text import _file_hash
        live = self._live_paths()
        moved_to = {m["from"]: m["to"] for m in moves}
        with_text = {r["path"] for r in self.conn.execute(
            "SELECT DISTINCT path FROM chunk WHERE role = 'document'")}
        out: dict[str, list[dict[str, Any]]] = {}
        hashes: dict[str, str] = {}

        def holds(rel: str, digest: str) -> bool:
            if not digest or rel in with_text:
                return False
            if rel not in hashes:
                _, path = self._attachment(rel)
                hashes[rel] = _file_hash(path) if path is not None else ""
            return hashes[rel] == digest

        orphans = [dict(r) for r in self.conn.execute(
            "SELECT * FROM document_text ORDER BY path")]
        for orphan in orphans:
            rel = orphan["path"]
            if rel in live:
                if orphan["orphaned_at"]:
                    # A note is back at an orphan's own path. Its text rejoins it
                    # only if it attaches the same bytes; anything else would
                    # hand one note's text to another.
                    _, path = self._attachment(rel)
                    if orphan["attachment_hash"] and path is not None and \
                            _file_hash(path) == orphan["attachment_hash"]:
                        self.conn.execute(
                            "UPDATE document_text SET orphaned_at = '', orphan_reason = '', "
                            "file_key = '', byte_hash = '' WHERE path = ?", (rel,))
                        out.setdefault("carried", []).append({"from": rel, "to": rel})
                    else:
                        self._purge_document_text(orphan)
                        with_text.discard(rel)
                        out.setdefault("purged", []).append({
                            "from": rel, "reason": "a different note now has its path"})
                continue
            chunks = self.conn.execute("SELECT COUNT(*) FROM chunk WHERE path = ? AND "
                                       "role = 'document'", (rel,)).fetchone()[0]
            if not chunks:
                self.conn.execute("DELETE FROM document_text WHERE path = ?", (rel,))
                continue
            if rel in moved_to:
                candidates = [moved_to[rel]]
            else:
                found = set()
                for key in ("file_key", "byte_hash"):
                    if orphan[key]:
                        found |= {r["path"] for r in self.conn.execute(
                            f"SELECT path FROM document WHERE {key} = ?", (orphan[key],))
                            if r["path"] in live}
                candidates = sorted(found)
            eligible = [c for c in candidates if holds(c, orphan["attachment_hash"])]
            entry = {"from": rel, "chunks": chunks}
            if len(eligible) == 1:
                self._carry_document_text(orphan, eligible[0])
                with_text.add(eligible[0])
                out.setdefault("carried", []).append({**entry, "to": eligible[0]})
            elif len(eligible) > 1:
                reason = f"{len(eligible)} notes hold the same attachment: not guessed"
                self.conn.execute("UPDATE document_text SET orphan_reason = ? WHERE path = ?",
                                  (reason, rel))
                out.setdefault("kept", []).append({**entry, "reason": reason})
            elif candidates or settled:
                self._purge_document_text(orphan)
                reason = ("its note moved, but the attachment is not the one the text was "
                          "read from" if candidates else "its note is gone")
                out.setdefault("purged", []).append({**entry, "reason": reason})
            else:
                reason = "the tree was still changing; settled by a later refresh"
                self.conn.execute("UPDATE document_text SET orphan_reason = ? WHERE path = ?",
                                  (reason, rel))
                out.setdefault("kept", []).append({**entry, "reason": reason})
        return out

    def _carry_document_text(self, orphan: dict[str, Any], to: str) -> None:
        name = self.conn.execute("SELECT name FROM note WHERE path = ?", (to,)).fetchone()["name"]
        attached, path = self._attachment(to)
        self.conn.execute("UPDATE chunk SET path = ?, note = ? WHERE path = ? AND "
                          "role = 'document'", (to, name, orphan["path"]))
        self.conn.execute("DELETE FROM document_text WHERE path = ?", (to,))
        self.conn.execute(
            "UPDATE document_text SET path = ?, note = ?, attachment = ?, orphaned_at = '', "
            "orphan_reason = '', file_key = '', byte_hash = '' WHERE path = ?",
            (to, name, attached, orphan["path"]))
        # The sync stamp follows, so the attachment is not read again for nothing.
        if path is not None:
            stat = path.stat()
            self._set_meta(f"doc:{name}", f"{attached}|{stat.st_size}|{stat.st_mtime}")
        self._forget_stamp(orphan["note"], keep=name)

    def _purge_document_text(self, orphan: dict[str, Any]) -> None:
        ids = [r["id"] for r in self.conn.execute(
            "SELECT id FROM chunk WHERE path = ? AND role = 'document'", (orphan["path"],))]
        self._delete_chunk_ids(ids)
        self.conn.execute("DELETE FROM document_text WHERE path = ?", (orphan["path"],))
        self._forget_stamp(orphan["note"])

    def _forget_stamp(self, name: str, keep: str = "") -> None:
        if name and name != keep and not self.conn.execute(
                "SELECT 1 FROM note WHERE name = ?", (name,)).fetchone():
            self.conn.execute("DELETE FROM meta WHERE key = ?", (f"doc:{name}",))

    def _indexed_metadata(self) -> dict[str, tuple[int, int, str]]:
        return {r["path"]: (r["mtime_ns"], r["size"], r["file_identity"]) for r in
                self.conn.execute("SELECT path, mtime_ns, size, file_identity FROM note")}

    def _filesystem_metadata(self) -> dict[str, tuple[int, int, str]]:
        """A best-effort manifest used only to detect a moving refresh target."""
        rows: dict[str, tuple[int, int, str]] = {}
        for path in self._index_paths():
            rel = self._path_key(path)
            try:
                with file_access(path):
                    stat = path.stat()
            except FileNotFoundError:
                continue
            identity = file_identity(stat)
            rows[rel] = (stat.st_mtime_ns, stat.st_size, identity)
        return rows

    def rebuild(self) -> RefreshReport:
        """Everything from the notes. Document text and embeddings survive,
        because both are keyed to content that a rebuild does not change.
        Document text stays where it is, ids and all (MF-014): re-attaching it
        by note name handed it to whichever note had that name."""
        for table in ("note", "facet", "link", "component"):
            self.conn.execute(f"DELETE FROM {table}")
        self.conn.execute("DELETE FROM chunk_fts WHERE rowid IN "
                          "(SELECT id FROM chunk WHERE role != 'document')")
        self.conn.execute("DELETE FROM chunk WHERE role != 'document'")
        self._model = None
        self._adopted_cache = None
        report = RefreshReport(rebuilt=True)
        for path in self._index_paths():
            try:
                self.upsert(path, commit=False, force=True)
            except (FileNotFoundError, FileChangedError):
                continue
            report.upserted.append(self._path_key(path))
        self._set_meta("model_hash", self._model_hash())
        self._set_meta("built_at", now_iso())
        self.conn.commit()
        # The first walk may have crossed a rename/delete.  Once the schema
        # marker is durable, use the same bounded incremental reconciliation
        # as an ordinary refresh to discover the destination or deletion.
        reconciled = self.refresh()
        for rel in reconciled.upserted:
            if rel not in report.upserted:
                report.upserted.append(rel)
        report.removed.extend(rel for rel in reconciled.removed if rel not in report.removed)
        report.unchanged = reconciled.unchanged
        report.moved = reconciled.moved
        if reconciled.reason:
            report.reason = reconciled.reason
        return report

    # -- reads ----------------------------------------------------------------
    def document(self, rel: str) -> dict[str, Any] | None:
        """One path's document identity (DEPLOY-04)."""
        row = self.conn.execute("SELECT * FROM document WHERE path = ?", (rel,)).fetchone()
        return dict(row) if row else None

    def stats(self) -> dict[str, Any]:
        def count(sql: str) -> int:
            return self.conn.execute(sql).fetchone()[0]
        shapes = {r["shape"] or "other": r["n"] for r in self.conn.execute(
            "SELECT shape, COUNT(*) AS n FROM note GROUP BY shape")}
        return {"notes": count("SELECT COUNT(*) FROM note"), "by_shape": shapes,
                "chunks": count("SELECT COUNT(*) FROM chunk WHERE role != 'document'"),
                # Searchable document text only; an orphan's waits to be settled (MF-014).
                "document_chunks": count("SELECT COUNT(*) FROM chunk c JOIN note n ON "
                                         "n.path = c.path WHERE c.role = 'document'"),
                "orphaned_document_chunks": count(
                    "SELECT COUNT(*) FROM chunk c WHERE c.role = 'document' AND NOT EXISTS "
                    "(SELECT 1 FROM note n WHERE n.path = c.path)"),
                "embeddings": count("SELECT COUNT(*) FROM embedding"),
                "unparsed": count("SELECT COUNT(*) FROM note WHERE parse_error != ''"),
                "duplicate_names": self.duplicate_names(),
                "built_at": self._meta("built_at"), "stale": self.stale_reason() or False}

    def duplicate_names(self) -> list[str]:
        # A Markdown original that a Source names as its `file` (an Inbox dossier accepted in
        # place, R5 2026-12-09) is that Source's attachment, not a second note of the name.
        return [r["name"] for r in self.conn.execute(
            "SELECT name FROM note WHERE NOT (shape != 'source' AND path IN "
            "(SELECT json_extract(frontmatter, '$.file') FROM note WHERE shape = 'source' "
            "AND json_extract(frontmatter, '$.file') IS NOT NULL)) "
            "GROUP BY name HAVING COUNT(*) > 1 ORDER BY name")]

    def is_source_attachment(self, path: str) -> bool:
        """True when a Source note names `path` as its `file` (its retained original)."""
        return self.conn.execute(
            "SELECT 1 FROM note WHERE shape = 'source' AND json_extract(frontmatter, '$.file') = ? "
            "LIMIT 1", (path,)).fetchone() is not None

    def note_row(self, name: str, shape: str = "") -> sqlite3.Row | None:
        """The note by name. `shape` prefers that shape when two notes share a name (seen
        2026-10-02: a plain note `Notes/X` beside the Project `Projects/X` hid the project
        from the desk)."""
        if shape:
            row = self.conn.execute("SELECT * FROM note WHERE name_lower = ? AND shape = ?",
                                    (name.lower(), shape)).fetchone()
            if row is not None:
                return row
        rows = self.conn.execute("SELECT * FROM note WHERE name = ?", (name,)).fetchall()
        if not rows:
            rows = self.conn.execute("SELECT * FROM note WHERE name_lower = ?",
                                     (name.lower(),)).fetchall()
        if len(rows) > 1:
            # A Source's own retained original never shadows the Source (R5).
            named = [r for r in rows if r["shape"] == "source"
                     or not self.is_source_attachment(r["path"])]
            rows = named or rows
        return rows[0] if rows else None

    def linked_from(self, name: str) -> list[str]:
        return [r["src"] for r in self.conn.execute(
            "SELECT DISTINCT src FROM link WHERE dst = ? ORDER BY src", (name.lower(),))]


def refresh_scope_token(vault: Vault) -> str:
    """Identity of the attachment policy observed when a refresh began."""
    from .content_roots import manifest_bytes
    return hashlib.sha256(manifest_bytes(vault.root)).hexdigest()


class IndexService:
    """The Core-owned gateway to a vault's disposable SQLite index.

    Browser, Obsidian and Cowork clients use Core APIs and never receive an
    index path.  Core code that needs a short transaction calls ``run`` so a
    Windows WAL checkpoint cannot interleave with another Core operation.
    The underlying :class:`Index` stays an implementation detail here.
    """

    def __init__(self, vault: Vault) -> None:
        self.vault = vault
        # SQLite connections are thread-affine by default.  A mutex around a
        # thread-local Index still permits one connection per HTTP request and
        # leaves Windows WAL checkpoint behaviour dependent on request timing.
        # Keep the *one* Index, and therefore every SQLite connection it
        # opens, on a dedicated Core worker instead.  The public ``run``
        # boundary is also what adapters and registry calls use; they never
        # receive a database path or connection.
        self._index = Index(vault)
        self._queue: queue.Queue[tuple[Callable[[Index], Any], threading.Event, list[Any]] | None] = \
            queue.Queue()
        # Closing must first stop new callers, then drain work that was
        # accepted before the boundary, then close SQLite on its owning
        # worker.  Without this small lifecycle lock a request could be
        # enqueued after ``Index.close`` and recreate a connection just before
        # the sentinel stopped the worker.
        self._lifecycle = threading.RLock()
        self._refresh_lock = threading.Lock()
        self._accepting = True
        self._closing = threading.Event()
        self._closed = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name=f"librarian-index-{vault.root.name}")
        self._thread.start()

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                self._queue.task_done()
                return
            operation, done, box = item
            try:
                box.append(("ok", operation(self._index)))
            except BaseException as exc:  # preserve operational errors for the caller
                box.append(("error", exc))
            finally:
                done.set()
                self._queue.task_done()

    def run(self, operation: Callable[[Index], T], *, timeout: float | None = None) -> T:
        """Run an index transaction/function in the Core's sole SQLite thread.

        Re-entrant calls originate from an already-running registry tool on
        this worker and must execute inline; queueing them would wait on
        ourselves.  Callers otherwise wait for their own result, so reads and
        mutations have normal synchronous API semantics without ever opening
        SQLite in browser, Obsidian, Cowork, or request threads.
        """
        if threading.current_thread() is self._thread:
            return operation(self._index)
        done, box = threading.Event(), []
        with self._lifecycle:
            if not self._accepting:
                raise RuntimeError("index service is closed")
            self._queue.put((operation, done, box))
        if not done.wait(timeout):
            raise TimeoutError("index operation did not finish")
        kind, value = box[0]
        if kind == "error":
            raise value
        return value

    def invalidate_refresh(self) -> None:
        """Force the next retrieval to refresh after an access-scope change."""
        self.run(lambda index: setattr(index, "_refreshed_at", None))

    def refresh(self, rebuild: bool = False) -> RefreshReport:
        scope_before = refresh_scope_token(self.vault)
        def do(index: Index) -> RefreshReport:
            report = index.rebuild() if rebuild else index.refresh()
            index.truncate_wal()
            return report

        if (rebuild or threading.current_thread() is self._thread
                or getattr(type(self._index), "refresh", None)
                is not getattr(Index, "refresh", None)):
            report = self.run(do)
            self._index._refreshed_scope = scope_before
            self._index._refreshed_at = time.monotonic()
            return report

        with self._refresh_lock:
            stale, known, has_orphans = self.run(lambda idx: (
                idx.stale_reason(),
                idx._indexed_metadata(),
                bool(idx.conn.execute(
                    "SELECT 1 FROM chunk c WHERE c.role = 'document' "
                    "AND NOT EXISTS (SELECT 1 FROM note n WHERE n.path = c.path) LIMIT 1"
                ).fetchone()),
            ))
            if stale or has_orphans:
                report = self.run(do)
                self._index._refreshed_scope = scope_before
                self._index._refreshed_at = time.monotonic()
                return report

            # Scan the filesystem off the SQLite worker so read queries (search, stats)
            # do not stall behind directory walks or file stat calls (FND-12).
            report = RefreshReport()
            settled = False
            for attempt in range(REFRESH_RECONCILIATION_PASSES):
                if attempt > 0:
                    known = self.run(lambda idx: idx._indexed_metadata())
                seen: set[str] = set()
                changed_paths: list[Path] = []
                unchanged = 0
                transient_error = False
                for path in self._index._index_paths():
                    rel = self._index._path_key(path)
                    try:
                        with file_access(path):
                            stat = path.stat()
                        identity = file_identity(stat)
                        seen.add(rel)
                        if known.get(rel) == (stat.st_mtime_ns, stat.st_size, identity):
                            unchanged += 1
                        else:
                            changed_paths.append(path)
                    except (FileNotFoundError, FileChangedError):
                        transient_error = True
                removed_rels = sorted(set(known) - seen)

                batch_size = 25
                for start in range(0, len(changed_paths), batch_size):
                    chunk = changed_paths[start:start + batch_size]

                    def apply_chunk(idx: Index, paths: list[Path] = chunk) -> tuple[list[str], int, bool]:
                        upserted_rels: list[str] = []
                        extra_unchanged = 0
                        err = False
                        try:
                            for item in paths:
                                rel = idx._path_key(item)
                                try:
                                    changed = idx.upsert(item, commit=False)
                                except (FileNotFoundError, FileChangedError):
                                    err = True
                                    continue
                                if changed:
                                    upserted_rels.append(rel)
                                else:
                                    extra_unchanged += 1
                        except BaseException:
                            idx.conn.rollback()
                            raise
                        if idx.conn.in_transaction:
                            idx.conn.commit()
                        return upserted_rels, extra_unchanged, err

                    ups, extra_unc, chunk_err = self.run(apply_chunk)
                    for rel in ups:
                        if rel not in report.upserted:
                            report.upserted.append(rel)
                    unchanged += extra_unc
                    if chunk_err:
                        transient_error = True

                if removed_rels:
                    def apply_removed(idx: Index, rels: list[str] = removed_rels) -> None:
                        try:
                            for rel in rels:
                                idx._delete_rows(rel)
                        except BaseException:
                            idx.conn.rollback()
                            raise
                        if idx.conn.in_transaction:
                            idx.conn.commit()

                    self.run(apply_removed)
                    for rel in removed_rels:
                        if rel not in report.removed:
                            report.removed.append(rel)

                report.unchanged = unchanged
                if not transient_error:
                    settled = True
                    break

            if not settled:
                report.reason = "the Markdown tree remained active; refresh again to observe later changes"

            if report.upserted or report.removed:
                def finish_added(idx: Index) -> RefreshReport:
                    from .document_identity import reconcile
                    try:
                        idx._mark_orphaned_text()
                        report.moved = reconcile(idx.conn)
                        report.document_text = idx._settle_document_text(report.moved, settled)
                    except BaseException:
                        idx.conn.rollback()
                        raise
                    idx.conn.commit()
                    idx.truncate_wal()
                    return report

                report = self.run(finish_added)
            self._index._refreshed_scope = scope_before
            self._index._refreshed_at = time.monotonic()
            return report

    def stats(self) -> dict[str, Any]:
        return self.run(lambda index: index.stats())

    def checkpoint(self) -> dict[str, int | bool]:
        """Run a bounded passive checkpoint and report any retained WAL work.

        A foreign reader can legitimately pin older WAL frames.  ``PASSIVE``
        must not wait for that unsupported handle or pretend all frames were
        copied, so expose SQLite's three counters to maintenance/acceptance
        callers.  Existing callers may continue to ignore the result.
        """
        def do(index: Index) -> dict[str, int | bool]:
            row = index.conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
            busy, log_frames, checkpointed_frames = (int(value) for value in row)
            return {
                "busy": bool(busy),
                "log_frames": log_frames,
                "checkpointed_frames": checkpointed_frames,
                "complete": not busy and log_frames == checkpointed_frames,
            }
        return self.run(do)

    def health(self) -> dict[str, Any]:
        return self.run(lambda index: {"path": str(index.path), "wal": True,
                                       "busy_timeout_ms": 5000, "stats": index.stats()})

    def close(self) -> None:
        with self._lifecycle:
            if self._closed.is_set():
                return
            if self._closing.is_set():
                wait_for_other_close = True
            else:
                self._accepting = False
                self._closing.set()
                wait_for_other_close = False
        if wait_for_other_close:
            self._closed.wait(5.0)
            return
        # Do not route this through ``run``: the lifecycle boundary has
        # intentionally made ordinary requests unavailable.  Existing queued
        # requests retain FIFO ordering and finish before this close request.
        done, box = threading.Event(), []

        def close(index: Index) -> None:
            index.truncate_wal()
            index.close()
        self._queue.put((close, done, box))
        if not done.wait(5.0):
            raise TimeoutError("index service did not close its SQLite connection")
        self._closed.set()
        self._queue.put(None)
        self._thread.join(5.0)


def open_index(vault: Vault, refresh: bool = True) -> tuple[Index, RefreshReport | None]:
    index = Index(vault)
    return index, (index.refresh() if refresh else None)


def run_index(vault: Vault, operation: Callable[[Index], T], *,
              index_service: IndexService | None = None, offline: bool = False) -> T:
    """Explicit first-party Core/offline index boundary, never an implicit fallback.

    Offline is a developer/library compatibility mode, not an adapter mode.
    Production CLI callers acquire the vault lease and supply their service.
    """
    if index_service is not None:
        if offline or not isinstance(index_service, IndexService) or index_service.vault != vault:
            raise Refusal("CORE_REQUIRED", "use this library's Core index service, not an offline or foreign owner")
        return index_service.run(operation)
    if not offline:
        raise Refusal("CORE_REQUIRED", "an index service is required; standalone callers must explicitly select offline=True")
    with Index(vault) as index:
        return operation(index)


def paths_changed(index: Index, paths: Iterable[Path]) -> list[str]:
    """Upsert exactly these notes: the per-write path."""
    changed = [p.relative_to(index.vault.root).as_posix() for p in paths
               if index.upsert(p, commit=False)]
    index.conn.commit()
    return changed
