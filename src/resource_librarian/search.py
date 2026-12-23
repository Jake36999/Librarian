"""Search: filters, then names, text and coverage (and vectors when enabled),
fused by Reciprocal Rank Fusion, returned in one envelope.

This is V1's `consult` engine carried over with its measured lessons intact and
its catalogue-specific parts removed: the filterable axes, the claim and caveat
sections and the answerable shapes all come from the vault's content model, so
a stranger's vault with different axes searches the same way.

The rules it keeps (each one was a V1 bug before it was a rule):

- **Constraints eliminate** (`CONSTRAINTS_ELIMINATE`). A filter removes
  candidates before ranking; a value outside the axis is refused, not matched
  against nothing; a source with no value for a filtered axis is removed,
  because "unknown" does not answer "runs on a laptop".
- **Every result says why** (`EVERY_RESULT_SAYS_WHY`), assembled from what
  matched and which filters passed, never generated.
- **No generative model on the read path** (`READS_NEVER_CALL_A_GENERATIVE_MODEL`).
- **Selectivity is measured, over what can be an answer.** A query term in
  half or more of the answerable notes discriminates nothing and earns no
  coverage credit. The denominator is the answerable notes, not the vault.
- **A name hit must qualify.** One incidental query word inside a long note
  name is a coincidence, not evidence.
- **One entry per note per ranking.** Summing a note's chunks rewards verbose
  notes.
- **Caveats are searchable but earn no coverage credit.** A term matched in
  `Reading Notes` is often the sentence refuting it.
- **Rank is a position; the verdict is the confidence.** Both arrive together.
"""
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

from .index import Index, fold

INTENTS = ("orient", "donor", "pattern", "technique", "data", "precedent", "in_text",
           # P5 (2026-09-30): what the library made - Offerings, Applications, its own notes
           # (a guide was otherwise unfindable) - and everything at once, grouped by intent
           "made", "all",
           # DEPLOY-03: an adopted folder's own documentation (workspace documents)
           "workspace")
EVERYTHING = ("orient", "pattern", "made")      # `all`: each still answers in its own shape
SOURCE_INTENTS = ("in_text", "technique")      # the intents a `source` argument narrows
_LEVEL_ORDER = {"uncovered": 0, "thin": 1, "covered": 2}

STOPWORDS = frozenset("""
a an and are as at be but by can could do does for from get give has have how i
if in into is it its me my need not of on or should so than that the their then
there these they this to use used using want was what when where which who why
will with without would you your our we us e.g eg i.e ie etc also any some such
""".split())

# Unicode letters and digits (`\w`), plus the marks code identifiers carry (`.+#-`): an
# ASCII-only class cut "café" to "caf" and "Zürich" to "rich" (SM-9, measured 2026-09-30).
TOKEN = re.compile(r'"[^"]+"|[\w.+#-]{2,}')
LETTER = r"[^\W_]"                    # a letter or digit, any script; `_` is a boundary

NAME_SHORT_QUERY = 2
NAME_MIN_QUERY_COVERAGE = 0.5
NAME_MIN_NAME_COVERAGE = 0.5
PER_NOTE_POOL = 3            # passages one note may place in a lexical pool (see Engine.lexical)

COVERED, THIN, UNCOVERED = "covered", "thin", "uncovered"


class ConstraintError(TypeError):
    """A constraint that cannot be applied. A `TypeError` so the registry
    reports it as invalid arguments, with the permitted values."""


# ---------------------------------------------------------------- envelope

@dataclass(frozen=True)
class Result:
    kind: str                 # source | concept | topic | application | offering | section | page
    name: str
    why: str
    rank: float               # a position, 1.0 for the best in this response; not a quality
    fields: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "name": self.name, "why": self.why,
                "rank": round(self.rank, 4), "fields": self.fields}


@dataclass
class Response:
    intent: str
    results: list[Result] = field(default_factory=list)
    verdict: str = ""
    coverage: dict[str, Any] = field(default_factory=dict)
    facets: dict[str, list[dict]] = field(default_factory=dict)
    considered: int = 0
    matched: int = 0
    filtered_out: int = 0
    constraints: dict[str, list[str]] = field(default_factory=dict)
    advisories: list[str] = field(default_factory=list)
    tier_reached: int = 1          # 1 names, 2 metadata, 3 text
    next_step: str = ""
    partial: bool = False
    notes: list[str] = field(default_factory=list)
    # R15: the top candidates the constraints removed, by name - a list, not only a sentence
    removed_by_filters: list[str] = field(default_factory=list)
    ran: list[str] = field(default_factory=list)          # `all`: the intents that answered
    # `all` (REMED-02): each group's own considered/matched/verdict and which
    # filters applied to it; the top-level figures summarise these honestly.
    groups: dict[str, dict[str, Any]] = field(default_factory=dict)
    ranking: str = "lexical"                  # or "hybrid (<model>)" when vectors contributed

    def to_dict(self) -> dict[str, Any]:
        return {"intent": self.intent, "verdict": self.verdict, "coverage": self.coverage,
                **({"removed_by_filters": self.removed_by_filters}
                   if self.removed_by_filters else {}),
                **({"ran": self.ran} if self.ran else {}),
                **({"groups": self.groups} if self.groups else {}), "ranking": self.ranking,
                "results": [r.to_dict() for r in self.results], "facets": self.facets,
                "considered": self.considered, "matched": self.matched,
                "filtered_out": self.filtered_out, "constraints": self.constraints,
                "advisories": self.advisories, "tier_reached": self.tier_reached,
                "next_step": self.next_step, "partial": self.partial, "notes": self.notes}


@dataclass(frozen=True)
class Hit:
    note: str
    heading: str
    role: str
    excerpt: str
    matched: tuple[str, ...]
    rank: int


# ------------------------------------------------------------------- terms

def terms_from(text: str) -> list[str]:
    """Query text to terms. A quoted phrase stays one term."""
    out: list[str] = []
    seen: set[str] = set()
    for match in TOKEN.findall(text or ""):
        token = match.strip('"').strip().strip(".")
        low = fold(token)
        if len(token) < 2 or low in seen or (low in STOPWORDS and " " not in token):
            continue
        seen.add(low)
        out.append(token)
    return out


_LETTER_DIGIT = re.compile(r"(?<=[^\W\d_])(?=\d)|(?<=\d)(?=[^\W\d_])")


def split_spellings(term: str) -> list[str]:
    """The ways the index may have split a word that mixes letters and digits ("H2O" written
    "H$_2$O" reads as "h 2 o", and "H_2O" as "h 2o"), as FTS phrases. F-B4-14:
    a search for "H2O" missed the library's own H2O paper."""
    if " " in term or not term.isalnum():
        return []
    parts = [p for p in _LETTER_DIGIT.split(term) if p]
    if len(parts) < 2 or len(parts) > 4:
        return []
    out: list[str] = []
    for mask in range(1, 2 ** (len(parts) - 1)):
        words, word = [], parts[0]
        for i, part in enumerate(parts[1:]):
            if mask >> i & 1:
                words.append(word)
                word = part
            else:
                word += part
        out.append(" ".join(words + [word]))
    return out


def _fts_query(terms: Sequence[str]) -> str:
    phrases = [v for t in terms if t.strip() for v in (t, *split_spellings(t))]
    return " OR ".join('"' + t.replace('"', "") + '"' for t in phrases)


def _matched(text: str, terms: Sequence[str]) -> tuple[str, ...]:
    low = fold(text)
    return tuple(t for t in terms if fold(t) in low)


def _matched_bounded(text: str, terms: Sequence[str]) -> tuple[str, ...]:
    """Whole-token matches only: names are short, so a substring inside an
    unrelated word is a large share of the evidence rather than noise."""
    low = fold(text)
    return tuple(t for t in terms
                 if re.search(rf"(?<!{LETTER}){re.escape(fold(t))}(?!{LETTER})", low))


def _excerpt(text: str, terms: Sequence[str], width: int = 220) -> str:
    flat = " ".join((text or "").split())
    folded = fold(flat)
    low = folded if len(folded) == len(flat) else flat.lower()   # same offsets, or none
    for term in terms:
        at = low.find(fold(term) if low is folded else term.lower())
        if at >= 0:
            start = max(0, at - width // 3)
            return ("..." if start else "") + flat[start:start + width].strip() + \
                ("..." if start + width < len(flat) else "")
    return flat[:width]


def rrf(rankings: Sequence[Sequence[str]], weights: Sequence[float], k: int) -> dict[str, float]:
    scores: dict[str, float] = {}
    for ranking, weight in zip(rankings, weights):
        for position, name in enumerate(ranking, 1):
            scores[name] = scores.get(name, 0.0) + weight / (k + position)
    return scores


def _first_per_note(hits: Iterable[Hit]) -> list[str]:
    seen: set[str] = set()
    return [h.note for h in hits if not (h.note in seen or seen.add(h.note))]


# -------------------------------------------------------------- constraints

@dataclass
class Constraints:
    values: dict[str, tuple[str, ...]] = field(default_factory=dict)

    @classmethod
    def of(cls, raw: dict[str, Any] | None, permitted: dict[str, list[str]]) -> "Constraints":
        out: dict[str, tuple[str, ...]] = {}
        for axis, value in (raw or {}).items():
            if value in (None, "", []):
                continue
            if axis not in permitted:
                raise ConstraintError(
                    f"{axis!r} is not a filterable axis. Filterable: {sorted(permitted)}")
            values = (value,) if isinstance(value, str) else tuple(str(v) for v in value)
            allowed = permitted[axis]
            unknown = [v for v in values if allowed and v not in allowed]
            if unknown:
                raise ConstraintError(
                    f"{axis}={unknown[0]!r} is not a value of that axis. Permitted: "
                    f"{allowed}. Values are case-sensitive.")
            out[axis] = values
        return cls(out)

    def describe(self) -> str:
        return ", ".join(f"{a}={'|'.join(v)}" for a, v in self.values.items())


# ------------------------------------------------------------------ engine

class Engine:
    def __init__(self, index: Index, heuristics: dict[str, Any] | None = None,
                 vectors: Any = None):
        self.index = index
        self.h = {**_DEFAULTS, **(heuristics or {})}
        self.vectors = vectors            # an `embed.VectorSearch`, or None
        self.vector_intents: list[str] | None = None     # see vectors_for
        self._df: dict[tuple[str, str], float] = {}
        self._df_count: dict[tuple[str, str], int] = {}

    @property
    def conn(self):
        """The index's connection for the calling thread."""
        return self.index.conn

    def forget(self) -> None:
        """Drop per-corpus caches after the index changed."""
        self._df.clear()
        self._df_count.clear()

    # -- vocabulary -----------------------------------------------------------
    def permitted_axes(self, shape: str = "source") -> dict[str, list[str]]:
        """Every axis a search may filter on, with its permitted values, from
        the content model; plus `kind` and `topic`, which every source has."""
        model = self.index.model
        out: dict[str, list[str]] = {"kind": sorted(model.kinds) if shape == "source" else [],
                                     "topic": []}
        kinds = sorted(model.kinds) if shape == "source" else [""]
        for kind in kinds:
            for axis, values in model.axes_for(shape, kind).items():
                if axis in ("status", "attested_by"):
                    continue
                out.setdefault(axis, [])
                out[axis] = sorted(set(out[axis]) | set(values))
        return out

    def _answerable_count(self, shapes: Sequence[str]) -> int:
        marks = ",".join("?" for _ in shapes)
        return self.conn.execute(f"SELECT COUNT(*) FROM note WHERE shape IN ({marks})",
                                 tuple(shapes)).fetchone()[0] or 1

    def _doc_count(self, term: str, shapes: Sequence[str] = ("source",)) -> int:
        key = (term.lower(), ",".join(shapes))
        if key not in self._df_count:
            marks = ",".join("?" for _ in shapes)
            try:
                n = self.conn.execute(
                    "SELECT COUNT(DISTINCT c.path) FROM chunk_fts "
                    "JOIN chunk c ON c.id = chunk_fts.rowid JOIN note n ON n.path = c.path "
                    f"WHERE chunk_fts MATCH ? AND c.role != 'document' AND n.shape IN ({marks})",
                    (_fts_query([term]), *shapes)).fetchone()[0]
            except sqlite3.OperationalError:
                n = 0
            self._df_count[key] = int(n or 0)
            self._df[key] = self._df_count[key] / self._answerable_count(shapes)
        return self._df_count[key]

    def document_frequency(self, term: str, shapes: Sequence[str] = ("source",)) -> float:
        key = (term.lower(), ",".join(shapes))
        if key not in self._df:
            self._doc_count(term, shapes)
        return self._df[key]

    def _rarity_weight(self, term: str, shapes: Sequence[str] = ("source",)) -> float:
        """Smooth IDF weight that distinguishes rare entity terms even in small vaults."""
        import math
        total = self._answerable_count(shapes)
        count = self._doc_count(term, shapes)
        return math.log((total + 1.0) / (count + 1.0)) + 0.01

    def _rare_terms(self, terms: Sequence[str], shapes: Sequence[str] = ("source",)) -> frozenset[str]:
        """Entity/identifier terms rare enough that a single hit in a name or claim is strong signal."""
        total = self._answerable_count(shapes)
        if total < 3:
            return frozenset()
        rare: set[str] = set()
        for term in terms:
            clean = "".join(ch for ch in term if ch.isalnum())
            if len(clean) < 4:
                continue
            count = self._doc_count(term, shapes)
            if count <= 2 and (count / total <= 0.15 or count <= 1):
                rare.add(term.lower())
        return frozenset(rare)

    def selective(self, terms: Sequence[str], shapes: Sequence[str] = ("source",)) -> frozenset[str]:
        """Terms in fewer than `selectivity_ceiling` of the answerable notes.

        Below `selectivity_min_corpus` answerable notes every term counts: in a
        vault of four sources one note is a quarter of the corpus, and a
        document frequency cannot tell a rare word from a common one. A new
        vault lives here for its first sources.
        """
        if self._answerable_count(shapes) < int(self.h["selectivity_min_corpus"]):
            return frozenset(t.lower() for t in terms)
        ceiling = float(self.h["selectivity_ceiling"])
        return frozenset(t.lower() for t in terms
                         if self.document_frequency(t, shapes) < ceiling)

    # -- the three lexical rankings -------------------------------------------
    def by_name(self, terms: Sequence[str], shapes: Sequence[str],
                selective: frozenset[str], limit: int = 30) -> list[Hit]:
        if not terms:
            return []
        clauses, params = [], []
        for term in terms:
            clauses.append("(fold(name_lower) LIKE ? OR fold(aliases) LIKE ? "
                           "OR fold(title) LIKE ?)")
            params += [f"%{fold(term)}%"] * 3
        marks = ",".join("?" for _ in shapes)
        rows = self.conn.execute(
            f"SELECT name, title, aliases, bottom_line FROM note WHERE ({' OR '.join(clauses)}) "
            f"AND shape IN ({marks}) LIMIT 400", (*params, *shapes)).fetchall()
        rare = self._rare_terms(terms, shapes)
        candidates = []
        for row in rows:
            in_name = tuple(t for t in _matched_bounded(f"{row['name']} {row['title']}", terms)
                            if t.lower() in selective)
            where = "name"
            matched = in_name
            if not matched:
                aliases = {fold(a) for a in row["aliases"].split("\n")}
                matched = tuple(t for t in terms if t.lower() in selective
                                and fold(t) in aliases)
                where = "alias"
            if not matched or not _name_qualifies(matched, terms, row["name"] if in_name else "",
                                                  rare=rare):
                continue
            rarity = sum(self._rarity_weight(t, shapes) for t in matched)
            candidates.append((row, matched, where, rarity))
        candidates.sort(key=lambda c: (-round(c[3], 6), -len(c[1]), c[2] != "name",
                                       len(c[0]["name"]), c[0]["name"]))
        return [Hit(row["name"], where, "claim", row["bottom_line"][:220], matched, i)
                for i, (row, matched, where, _) in enumerate(candidates[:limit], 1)]

    def lexical(self, terms: Sequence[str], shapes: Sequence[str],
                roles: Sequence[str] = ("claim", "caveat"), limit: int = 80,
                within: Sequence[str] | None = None) -> list[Hit]:
        query = _fts_query(terms)
        if not query:
            return []
        marks_s = ",".join("?" for _ in shapes)
        marks_r = ",".join("?" for _ in roles)
        # At most PER_NOTE_POOL passages per note enter the pool: one 92,000-passage data file could
        # otherwise fill all `limit` slots before results are reduced to one per note, and no
        # document ever ranked (2026-11-18).
        inner = ("SELECT c.note AS note, c.heading AS heading, c.role AS role, c.text AS text, "
                 "bm25(chunk_fts) AS score "
                 "FROM chunk_fts JOIN chunk c ON c.id = chunk_fts.rowid "
                 "JOIN note n ON n.path = c.path WHERE chunk_fts MATCH ? "
                 f"AND n.shape IN ({marks_s}) AND c.role IN ({marks_r})")
        params: list[Any] = [query, *shapes, *roles]
        if within:
            inner += f" AND c.note IN ({','.join('?' for _ in within)})"
            params += list(within)
        # bm25() is only allowed in the FTS query itself, so the per-note rank is taken outside it.
        sql = (f"WITH matched AS ({inner}) SELECT note, heading, role, text, score FROM "
               "(SELECT *, row_number() OVER (PARTITION BY note ORDER BY score) AS per_note FROM matched) "
               "WHERE per_note <= ? ORDER BY score LIMIT ?")
        params += [PER_NOTE_POOL, limit]
        try:
            rows = self.conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError:
            return []
        return [Hit(r["note"], r["heading"], r["role"], _excerpt(r["text"], terms),
                    _matched(f"{r['heading']} {r['text']}", terms), i)
                for i, r in enumerate(rows, 1)]

    # -- fusion -------------------------------------------------------------
    def vectors_for(self, intent: str) -> bool:
        """Vectors join an intent's ranking only where a person turned them on after
        measuring (`[search] vector_intents`); None (the older setting) means every intent."""
        if self.vectors is None:
            return False
        return self.vector_intents is None or intent in self.vector_intents

    def rank(self, query: str, shapes: Sequence[str] = ("source",), pool: int = 80,
             use_vectors: bool = True
             ) -> tuple[dict[str, float], dict[str, Hit], frozenset[str], int, list[str]]:
        """Returns (scores, best hit per note, selective terms, tier, degraded)."""
        terms = terms_from(query)
        selective = self.selective(terms, shapes)

        def counted(hits: list[Hit]) -> list[Hit]:
            return [Hit(h.note, h.heading, h.role, h.excerpt,
                        tuple(t for t in h.matched if t.lower() in selective), h.rank)
                    for h in hits]

        name_hits = counted(self.by_name(terms, shapes, selective))
        text_hits = counted(self.lexical(terms, shapes, limit=pool))
        best: dict[str, Hit] = {}
        by_note: dict[str, Hit] = {}
        for hit in name_hits + text_hits:
            # The evidence shown for a note: a claim over a caveat, then the
            # most distinctive terms, then the better position.
            key = (hit.role == "claim", len(hit.matched), -hit.rank)
            current_best = best.get(hit.note)
            if current_best is None or key > (current_best.role == "claim",
                                              len(current_best.matched), -current_best.rank):
                best[hit.note] = hit
            if hit.role == "claim":
                current = by_note.get(hit.note)
                if current is None or len(hit.matched) > len(current.matched):
                    by_note[hit.note] = hit
        coverage = self._coverage(name_hits + text_hits, by_note, terms=terms, shapes=shapes)
        rankings = [_first_per_note(name_hits), _first_per_note(text_hits), coverage]
        weights = [float(self.h["name_weight"]), 1.0, float(self.h["coverage_weight"])]
        degraded: list[str] = []
        tier = 3 if text_hits else 1
        if self.vectors is not None and use_vectors:
            ordered, reason = self.vectors.search(query, shapes=shapes, limit=pool)
            if reason:
                degraded.append(reason)
            elif ordered:
                rankings.append(ordered)
                weights.append(float(self.h["vector_weight"]))
                for position, name in enumerate(ordered, 1):
                    best.setdefault(name, Hit(name, "", "claim", "", (), position))
                tier = 3
        scores = rrf(rankings, weights, int(self.h["rrf_k"]))
        top = max(scores.values(), default=1.0) or 1.0
        return {n: s / top for n, s in scores.items()}, best, selective, tier, degraded

    def _coverage(self, hits: list[Hit], by_note: dict[str, Hit], *,
                  terms: Sequence[str] = (), shapes: Sequence[str] = ("source",)) -> list[str]:
        """How much of the query each note accounts for, in its claim sections.

        `bm25` (V1's measured default): each note's single chunk with the most
        distinctive terms, ordered by that chunk's text rank. `union`: the
        distinct distinctive terms a note matches across all its claim
        sections, weighted by rarity when `coverage_weighting == 'rarity'`
        (so a single unique entity match is not out-ranked by two common words).
        Chosen by `coverage_order` and measured with `evaluate`, not assumed.
        """
        minimum = int(self.h["coverage_min_terms"])
        if self.h.get("coverage_order", "bm25") == "union":
            union: dict[str, set[str]] = {}
            first: dict[str, int] = {}
            for hit in hits:
                if hit.role != "claim":
                    continue
                union.setdefault(hit.note, set()).update(t.lower() for t in hit.matched)
                first[hit.note] = min(first.get(hit.note, hit.rank), hit.rank)
            if self.h.get("coverage_weighting", "rarity") == "rarity":
                rare = self._rare_terms(terms, shapes)
                weights = {t.lower(): self._rarity_weight(t, shapes)
                           for ts in union.values() for t in ts}
                ordered = sorted(
                    union,
                    key=lambda n: (-round(sum(weights[t] for t in union[n]), 6),
                                   -len(union[n]), first[n]),
                )
                return [n for n in ordered
                        if len(union[n]) >= minimum or any(t in rare for t in union[n])]
            ordered = sorted(union, key=lambda n: (-len(union[n]), first[n]))
            return [n for n in ordered if len(union[n]) >= minimum]
        covered = sorted(by_note.values(), key=lambda h: (h.rank, -len(h.matched)))
        return [h.note for h in covered if len(h.matched) >= minimum]

    # -- filters ------------------------------------------------------------
    def eligible(self, bounds: Constraints, shapes: Sequence[str] = ("source",),
                 any_of: Sequence[str] | None = None) -> tuple[set[str], int]:
        """Survivors of the constraints, and how many they removed. `any_of`
        (axis=value pairs) narrows the pool first, as the `data` intent does."""
        marks = ",".join("?" for _ in shapes)
        pool = {r["name"] for r in self.conn.execute(
            f"SELECT name FROM note WHERE shape IN ({marks})", tuple(shapes))}
        if any_of:
            shaped: set[str] = set()
            for pair in any_of:
                axis, _, value = str(pair).partition("=")
                shaped |= {r["note"] for r in self.conn.execute(
                    "SELECT DISTINCT note FROM facet WHERE axis = ? AND value = ?",
                    (axis.strip(), value.strip()))}
            pool &= shaped
        survivors = set(pool)
        for axis, values in bounds.values.items():
            rows = self.conn.execute(
                f"SELECT DISTINCT note FROM facet WHERE axis = ? AND value IN "
                f"({','.join('?' for _ in values)})", (axis, *values))
            survivors &= {r["note"] for r in rows}
        return survivors, len(pool) - len(survivors)

    def facet_counts(self, names: Iterable[str]) -> dict[str, list[dict]]:
        """Per-axis counts over the matched set. An axis with one value narrows
        nothing and is left out."""
        names = list(names)
        out: dict[str, list[dict]] = {}
        for start in range(0, len(names), 500):
            batch = names[start:start + 500]
            for row in self.conn.execute(
                    f"SELECT axis, value, COUNT(DISTINCT note) AS n FROM facet WHERE note IN "
                    f"({','.join('?' for _ in batch)}) GROUP BY axis, value", batch):
                out.setdefault(row["axis"], []).append({"value": row["value"], "count": row["n"]})
        return {axis: sorted(values, key=lambda v: (-v["count"], v["value"]))
                for axis, values in sorted(out.items()) if len(values) > 1}

    # -- verdict ------------------------------------------------------------
    def _term_weights(self, selective: frozenset[str]) -> dict[str, float]:
        """How much each distinctive term counts towards the verdict's account.

        `count` gives every term 1 (V1's rule). `rarity` (default) weighs a term by its
        inverse document frequency over the answerable notes, so a need written as a
        sentence is not `covered` because it matched its common words. Measured
        2026-11-18: "sources comparing this solver's results or runtime against published
        lattice QCD or MILC codes" was `covered` on 4 of 10 terms (solver, results,
        runtime, against) while nothing matched lattice, QCD or MILC. Below
        `selectivity_min_corpus` a document frequency means nothing, so every term counts 1.
        """
        import math
        shapes = ("source",)
        answerable = self._answerable_count(shapes)
        if (self.h.get("coverage_weighting", "rarity") != "rarity"
                or answerable < int(self.h["selectivity_min_corpus"])):
            return {t: 1.0 for t in selective}
        floor = 1.0 / answerable                 # a term in no note counts as one note in all
        return {t: math.log(1.0 / max(self.document_frequency(t, shapes), floor)) or 0.01
                for t in selective}

    def verdict(self, selective: frozenset[str], results: list[Result]) -> dict[str, Any]:
        """Absolute, where rank is relative: how much of the query the best
        answer accounts for in a claim section, and how many sources agree."""
        per = [tuple(t for t in r.fields.get("matched", []) if t.lower() in selective)
               if r.fields.get("matched_role") == "claim" else () for r in results]
        weight = self._term_weights(selective)
        best = max(per, key=lambda m: (sum(weight[t.lower()] for t in set(m)), len(m)), default=())
        total = sum(weight.values())
        account = (sum(weight[t] for t in {t.lower() for t in best}) / total) if total else 0.0
        consensus = sum(1 for m in per if len(m) >= 2)
        strong, thin = float(self.h["strong_account"]), float(self.h["thin_account"])
        agree = int(self.h["consensus_matches"])
        if not results:
            level, reason = UNCOVERED, "no source matched at all"
        elif account >= strong and consensus >= agree:
            level = COVERED
            reason = (f"the best answer accounts for {len(best)} of {len(selective)} "
                      f"distinctive terms, and {consensus} sources agree")
        elif account >= strong or (account >= thin and consensus >= agree):
            level = THIN
            reason = (f"the best answer accounts for {len(best)} of {len(selective)} "
                      f"distinctive terms, with {consensus} corroborating source(s)")
        else:
            level = UNCOVERED
            reason = (f"the best answer accounts for {len(best)} of {len(selective)} "
                      f"distinctive terms in a claim section")
        sentence = {COVERED: f"covered - {reason}",
                    THIN: f"thin coverage - {reason}; treat these as leads, not answers",
                    UNCOVERED: f"nothing here covers this - {reason}"}[level]
        return {"level": level, "account": round(account, 3), "consensus": consensus,
                "distinctive_terms": sorted(selective), "best_matched": list(best),
                "sentence": sentence}


_DEFAULTS: dict[str, Any] = {
    "selectivity_ceiling": 0.5, "selectivity_min_corpus": 20, "rrf_k": 60, "name_weight": 1.2, "coverage_weight": 1.0,
    "vector_weight": 1.0, "coverage_min_terms": 2, "strong_account": 0.34,
    "thin_account": 0.10, "consensus_matches": 2, "coverage_order": "union",
    "coverage_weighting": "rarity",
}


def _name_qualifies(matched: Sequence[str], terms: Sequence[str], name: str, *,
                    rare: frozenset[str] = frozenset()) -> bool:
    if not matched or not terms:
        return False
    if len(terms) <= NAME_SHORT_QUERY or len(matched) >= 2:
        return True
    if len(matched) / len(terms) >= NAME_MIN_QUERY_COVERAGE:
        return True
    if rare and any(t.lower() in rare for t in matched):
        return True
    flat = "".join(ch for ch in name.lower() if ch.isalnum())
    return bool(flat) and any(
        len("".join(ch for ch in t.lower() if ch.isalnum())) / len(flat) >= NAME_MIN_NAME_COVERAGE
        for t in matched)


def _why(hit: Hit | None, described: str, extra: str = "") -> str:
    parts = []
    if hit and hit.matched:
        where = {"name": "its name", "alias": "an alias"}.get(hit.heading) or \
            (f"`{hit.heading}`" if hit.heading else "its text")
        terms = ", ".join(f"'{t}'" for t in hit.matched)
        parts.append(f"matched {terms} in {where}" +
                     (" (a caveat, not a claim)" if hit.role == "caveat" else ""))
    elif hit and hit.heading == "" and not hit.matched:
        parts.append("close in meaning (vector match; no query word appears)")
    if described:
        parts.append(f"passes {described}")
    if extra:
        parts.append(extra)
    return "; ".join(parts) or "listed without a term match"


def _source_fields(engine: Engine, name: str, hit: Hit | None) -> dict[str, Any]:
    row = engine.index.note_row(name)
    fields: dict[str, Any] = {"matched": list(hit.matched) if hit else [],
                              "matched_in": hit.heading if hit else "",
                              "matched_role": hit.role if hit else ""}
    if row is None:
        return fields
    fm = json.loads(row["frontmatter"])
    fields.update({"kind": row["kind"], "title": row["title"], "topic": row["topic"],
                   "bottom_line": row["bottom_line"][:300], "path": row["path"]})
    for key in ("canonical_url", "license_class", "status", "offering_kind", "outcome"):
        if fm.get(key):
            fields[key] = fm[key]
    if row["shape"] == "source":
        from .catalogue_navigation import use_rollup, all_use_rollups
        if engine._catalogue_rollups is None:
            applications = engine.conn.execute("SELECT name,path,frontmatter FROM note WHERE shape='application'").fetchall()
            engine._catalogue_rollups = all_use_rollups(engine.index.vault, application_rows=applications)
        fields['use_rollup'] = use_rollup(engine.index.vault, name, rollups=engine._catalogue_rollups)
        fields['when_relevant'] = str(fm.get('when_relevant') or '')[:600]
        # R15: how much of it was read, so a result is never taken as more than it is
        fields["read_depth"] = str(fm.get("coverage") or "not recorded")
        if fm.get("not_examined"):
            fields["not_examined"] = list(fm["not_examined"])[:4]
    return fields


def _source_date(fm: dict[str, Any]) -> str:
    """The source's own date, for `max_age_days`: a repository's last push, a paper's year,
    else when it was captured."""
    for key in ("pushed_at", "published", "captured_at"):
        if fm.get(key):
            return str(fm[key])[:10]
    year = str(fm.get("year") or "")
    return f"{year}-12-31" if year.isdigit() else ""


def _within(engine: "Engine", names: set[str], max_age_days: int) -> tuple[set[str], int]:
    from datetime import date, timedelta
    cutoff = (date.today() - timedelta(days=max_age_days)).isoformat()
    keep = set()
    for name in names:
        row = engine.index.note_row(name)
        when = _source_date(json.loads(row["frontmatter"])) if row is not None else ""
        if when and when >= cutoff:
            keep.add(name)
    return keep, len(names) - len(keep)


# ----------------------------------------------------------------- intents

def search(engine: Engine, query: str, intent: str = "donor",
           constraints: dict[str, Any] | None = None, limit: int = 10,
           source: str = "", max_age_days: int = 0) -> Response:
    engine._catalogue_rollups = None  # one history read per search, refreshed next call
    if intent not in INTENTS:
        raise ConstraintError(f"intent {intent!r} is not one of {INTENTS}")
    if source and intent not in SOURCE_INTENTS:
        # It would be silently ignored: say so instead.
        raise ConstraintError(f"source narrows only {', '.join(SOURCE_INTENTS)} (inside one "
                              f"source's text); {intent!r} searches the whole library - "
                              "drop source, or use in_text")
    if intent == "all":
        return _everything(engine, query, constraints, limit, max_age_days)
    if intent == "in_text":
        return _in_text(engine, query, limit, source)
    if intent == "technique":
        return _technique(engine, query, limit, source)
    shapes = {"donor": ("source",), "data": ("source",), "orient": ("source",),
              "pattern": ("concept",), "precedent": ("application",),
              "made": ("offering", "application", "note"),
              "workspace": ("workspace_document",)}[intent]
    data_shaped = list(engine.h.get("data_shaped") or ["kind=dataset"]) \
        if intent == "data" else None
    bounds = Constraints.of(constraints, engine.permitted_axes(shapes[0])) \
        if shapes == ("source",) else Constraints()
    use_vectors = engine.vectors_for(intent)
    scores, best, selective, tier, degraded = engine.rank(query, shapes, use_vectors=use_vectors)
    survivors, eliminated = engine.eligible(bounds, shapes, data_shaped)
    aged_out = 0
    if max_age_days and shapes == ("source",):
        survivors, aged_out = _within(engine, set(survivors), int(max_age_days))
        eliminated += aged_out
    kept = {n: s for n, s in scores.items() if n in survivors}
    removed_best = [n for n, _ in sorted(scores.items(), key=lambda kv: -kv[1])[:3]
                    if n not in survivors]
    described = bounds.describe()
    if aged_out:
        described = " and ".join(x for x in (described, f"dated within {max_age_days} days")
                                 if x)
    filters_only = not kept and bool(bounds.values) and bool(survivors)
    if filters_only:
        kept = {n: 0.5 for n in sorted(survivors)}
    def kind_label(name: str) -> str:
        if len(shapes) == 1:
            return shapes[0]
        row = engine.index.note_row(name)
        return (row["shape"] or "note") if row is not None else "note"
    ordered = sorted(kept.items(), key=lambda kv: (-kv[1], kv[0]))
    results = [Result(kind_label(name), name,
                      _why(best.get(name), described,
                           "no term matched; listed because it passes the constraints"
                           if filters_only else ""),
                      score, _source_fields(engine, name, best.get(name)))
               for name, score in ordered[:limit]]
    response = Response(intent=intent, results=results, considered=len(survivors) + eliminated,
                        matched=len(kept), filtered_out=eliminated,
                        constraints={a: list(v) for a, v in bounds.values.items()},
                        tier_reached=2 if filters_only or not results else tier,
                        partial=bool(degraded), notes=degraded,
                        removed_by_filters=removed_best if (bounds.values or aged_out) else [],
                        # SM req 10: never called hybrid unless vectors really contributed
                        ranking=f"hybrid ({engine.vectors.model})"
                        if use_vectors and not degraded else "lexical")
    if shapes == ("source",):
        response.facets = engine.facet_counts(kept)
        _add_grains(engine, response, query, intent)
    if intent == "pattern":
        _add_navigation(engine, response)
    verdict = engine.verdict(selective, results)
    response.verdict, response.coverage = verdict["level"], verdict
    if removed_best and (bounds.values or aged_out):
        response.advisories.append(
            f"{len(removed_best)} of the highest-ranked candidates were removed by your "
            f"constraints ({described}): {', '.join(removed_best)}. If nothing below fits, the "
            f"honest answer may be that nothing here fits under those constraints.")
    if intent == "data" and not survivors:
        response.advisories.append(
            f"no source here is data-shaped by this vault's setting "
            f"(search.data_shaped = {data_shaped})")
    response.advisories.append(verdict["sentence"])
    stale = engine.index.stale_reason()
    if stale:
        response.advisories.append(f"the index needs rebuilding ({stale}); run `index`")
    if intent == "orient":
        _add_orientation(engine, response, query, selective)
    response.next_step = _next_step(response, described, eliminated)
    return response


def _add_grains(engine: Engine, response: Response, query: str, intent: str) -> None:
    """Beneath each source that survived: where inside a repository the query matched (at
    most three addresses each), and a dataset's access points with when each was checked."""
    from . import components
    parents = [r.name for r in response.results if r.kind == "source"]
    for name, hits in components.find(engine.conn, terms_from(query), parents).items():
        next(r for r in response.results if r.name == name).fields["components"] = hits
    if intent != "data":
        return
    known = None
    for r in response.results:
        row = engine.index.note_row(r.name)
        points = (json.loads(row["frontmatter"]).get("access_points") or []) if row else []
        if points:
            known = components.checks(engine.index.vault) if known is None else known
            r.fields["access_points"] = components.with_status(engine.index.vault,
                                                               [str(p) for p in points], known)


def _add_navigation(engine: Engine, response: Response) -> None:
    """A pattern's examples (the sources that use it) and its neighbours (the patterns those
    sources also use): explicit relations to follow, never a score boost (SM-4)."""
    for r in response.results:
        key = r.name.lower()
        r.fields["examples"] = [row["name"] for row in engine.conn.execute(
            "SELECT DISTINCT n.name FROM link l JOIN note n ON n.path = l.path "
            "WHERE l.dst = ? AND n.shape = 'source' ORDER BY n.name LIMIT 5", (key,))]
        r.fields["neighbours"] = [row["name"] for row in engine.conn.execute(
            "SELECT c.name, COUNT(DISTINCT a.path) AS n FROM link a "
            "JOIN link b ON b.path = a.path AND b.dst != a.dst "
            "JOIN note c ON c.name_lower = b.dst AND c.shape = 'concept' "
            "JOIN note s ON s.path = a.path AND s.shape = 'source' "
            "WHERE a.dst = ? GROUP BY c.name ORDER BY n DESC, c.name LIMIT 5", (key,))]


def _everything(engine: Engine, query: str, constraints: dict[str, Any] | None, limit: int,
                max_age_days: int) -> Response:
    """Search everything (SM-5): sources, patterns, what the library made and, in an
    adopted library, its own documentation - each through its own intent and
    answer shape, grouped, never hiding which one ran.

    Each group reports its own considered, matched and verdict, and which filters
    applied to it (REMED-02). Constraints and max_age_days narrow the sources
    group only; the top-level figures summarise the groups rather than repeating
    the sources group's (a workspace hit once sat under a top-level
    "uncovered, 0 considered")."""
    ran = EVERYTHING + (("workspace",) if engine.conn.execute(
        "SELECT 1 FROM note WHERE shape = 'workspace_document' LIMIT 1").fetchone() else ())
    parts = {i: search(engine, query, i, constraints if i == "orient" else None,
                       limit=limit, max_age_days=max_age_days if i == "orient" else 0)
             for i in ran}
    lead = parts["orient"]
    filtered = bool(constraints) or bool(max_age_days)
    groups = {i: {"considered": part.considered, "matched": part.matched,
                  "verdict": part.verdict, "filtered_out": part.filtered_out,
                  "filters": ("applied" if i == "orient" else "not applicable")
                  if filtered else "none given"}
              for i, part in parts.items()}
    best = max(parts.values(), key=lambda part: _LEVEL_ORDER.get(part.verdict, -1))
    out = Response(intent="all", verdict=best.verdict,
                   coverage={"level": best.verdict, "from_group": best.intent,
                             "by_group": {i: part.coverage for i, part in parts.items()}},
                   facets=lead.facets, considered=sum(p.considered for p in parts.values()),
                   filtered_out=lead.filtered_out, constraints=lead.constraints,
                   tier_reached=max(p.tier_reached for p in parts.values()),
                   partial=any(p.partial for p in parts.values()),
                   removed_by_filters=lead.removed_by_filters, ran=list(ran), groups=groups)
    for intent, part in parts.items():
        out.results += [Result(r.kind, r.name, r.why, r.rank, {**r.fields, "intent": intent})
                        for r in part.results]
        out.matched += part.matched
        out.notes += part.notes
    verdict_sentences = {p.coverage.get("sentence") for p in parts.values() if p.coverage}
    non_verdict = [a for p in parts.values() for a in p.advisories if a not in verdict_sentences]
    out.advisories = list(dict.fromkeys(non_verdict))
    best_sentence = best.coverage.get("sentence") if best.coverage else ""
    if best_sentence and best_sentence not in out.advisories:
        out.advisories.append(best_sentence)
    if filtered:
        out.advisories.insert(0, "constraints and max_age_days narrowed the sources group "
                                 "(orient) only; " + ", ".join(i for i in ran if i != "orient")
                                 + " are not filtered by them")
    names = {"orient": "sources (orient)", "pattern": "patterns", "made": "what this library made",
             "workspace": "the adopted folder's own documentation (workspace)"}
    out.next_step = ("each group answered its own intent - " +
                     ", ".join(names[i] for i in ran) +
                     "; groups gives each one's own verdict and counts; search one intent for "
                     "its full answer")
    return out


def _add_orientation(engine: Engine, response: Response, query: str,
                     selective: frozenset[str]) -> None:
    """Topics and concepts beside the sources: where the query sits in the vault."""
    topics = {}
    for result in response.results:
        topic = result.fields.get("topic")
        if topic:
            topics[topic] = topics.get(topic, 0) + 1
    concept_scores, concept_best, *_ = engine.rank(query, ("concept",), pool=30)
    extra = [Result("topic", t, f"{n} of the sources above are filed here", 0.0,
                    {"count": n}) for t, n in sorted(topics.items(), key=lambda kv: -kv[1])[:5]]
    extra += [Result("concept", n, _why(concept_best.get(n), ""), s,
                     {"matched": list(concept_best[n].matched) if n in concept_best else []})
              for n, s in sorted(concept_scores.items(), key=lambda kv: -kv[1])[:5]]
    response.results += extra


def _technique(engine: Engine, query: str, limit: int, source: str) -> Response:
    """Sections, not sources: *how* something is done, inside one source or across all."""
    terms = terms_from(query)
    selective = engine.selective(terms)
    within = [source] if source else None
    if source and engine.index.note_row(source) is None:
        raise ConstraintError(f"no note named {source!r}")
    hits = engine.lexical(terms, ("source", "concept"), roles=("claim",), limit=limit * 3,
                          within=within)
    results = []
    for hit in hits[:limit]:
        counted = tuple(t for t in hit.matched if t.lower() in selective)
        results.append(Result("section", f"{hit.note} § {hit.heading or 'opening'}",
                              _why(Hit(hit.note, hit.heading, hit.role, "", counted, hit.rank), ""),
                              1.0 / hit.rank, {"note": hit.note, "heading": hit.heading,
                                               "excerpt": hit.excerpt, "matched": list(counted),
                                               "matched_role": "claim"}))
    response = Response(intent="technique", results=results, matched=len(hits), tier_reached=3)
    verdict = engine.verdict(selective, results)
    response.verdict, response.coverage = verdict["level"], verdict
    response.advisories.append(verdict["sentence"])
    response.next_step = ("open the section's note and read around the excerpt" if results
                          else "nothing matched; try the vocabulary the source itself uses")
    return response


def _in_text(engine: Engine, query: str, limit: int, source: str) -> Response:
    """Inside document text (PDF pages), which ordinary searches leave out."""
    terms = terms_from(query)
    within = [source] if source else None
    hits = engine.lexical(terms, ("source",), roles=("document",), limit=limit, within=within)
    results = [Result("page", f"{h.note} {h.heading}",
                      _why(h, ""), 1.0 / h.rank,
                      {"note": h.note, "page": h.heading, "excerpt": h.excerpt,
                       "matched": list(h.matched)}) for h in hits]
    total = engine.conn.execute(                   # searchable text only (MF-014)
        "SELECT COUNT(*) FROM chunk c JOIN note n ON n.path = c.path "
        "WHERE c.role = 'document'").fetchone()[0]
    response = Response(intent="in_text", results=results, matched=len(hits), tier_reached=3)
    if not total:
        response.advisories.append("no document text is indexed in this vault yet")
    response.next_step = ("open the page in the source's document" if results else
                          "nothing in the indexed document text matched")
    return response


def _next_step(response: Response, described: str, eliminated: int) -> str:
    if response.results and response.verdict == UNCOVERED:
        return ("nothing here covers this. Treat the results as the nearest material, not "
                "answers, and record the gap.")
    if response.results:
        return (f"read the Bottom Line of the top {min(3, len(response.results))}; the "
                f"catalogue locates, you decide")
    if eliminated and described:
        return (f"every candidate failed a constraint ({described}); relax one or record "
                f"the gap. {eliminated} were eliminated")
    return "nothing matched; try the vocabulary the domain itself uses"
