"""source_label: a person changes a source's authorship label (Track G4).

Authorship is a label, never a gate. This moves only the label: the file's recorded history, the
conversion's `source_authorship`, and the paper's graph (the library's `-papers-<label>` graph) with
the Source note's `graph_paper` link following it. The original is never edited. A file that a
reviewed folder decision governs takes its label from that decision, so change the folder card instead.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .. import notes
from ..coordination import atomic_write_text
from ..registry import Card, Context, tool
from ..rules import Refusal


def _is_person(ctx: Context) -> bool:
    return ctx.extras.get("caller_kind") == "person" and not ctx.extras.get("actor")


def _find(store: Any, ref: str) -> dict[str, Any]:
    ref = (ref or "").strip()
    for item in store.items("source"):
        if ref and ref in (item.get("id"), item.get("name")):
            return item
    raise TypeError(f"no source {ref!r}: give its staging id or its name")


def _note_path(vault: Any, item: dict[str, Any]) -> Path | None:
    kind = item.get("source_kind", "repository")
    try:
        path = vault.source_folder(kind) / f"{item['name']}.md"
    except ValueError:
        return None
    return path if path.is_file() else None


@tool("source_label", tier="curate", effect="write", scope="library",
      returns=("source", "label", "previous", "published"),
      card=Card("Change a source's authorship label, for example claim a file as the person's own",
                "the person says who made a file: it moves the label, the paper's graph and its link",
                "A person's act: refused for an agent (PERSON_CONFIRMS). Only the label moves; the original is "
                "never edited. A file under an accepted folder takes its label from that folder's decision"))
def source_label(ctx: Context, id: str = "", label: str = "", reason: str = "") -> dict:
    if not _is_person(ctx):
        raise Refusal("PERSON_CONFIRMS", "only a person changes an authorship label; an agent cannot claim a file")
    from .. import authorship_labels as labels
    from ..access import _native_authorship
    from ..batch import _publish
    from ..folder_review import decision_for
    from ..staging import StagingStore, _attachment_path
    from .library import with_index
    if label not in labels.LABELS:
        raise TypeError(f"label is one of {list(labels.LABELS)}")
    vault = ctx.vault
    store = StagingStore(vault)
    item = _find(store, id)
    if not item.get("file"):
        raise TypeError("this source has no file; only a file has an authorship label")
    original = _attachment_path(vault, item["file"])
    if decision_for(vault, original):
        raise Refusal("LABEL_FROM_FOLDER", "this file's label comes from its reviewed folder decision; "
                                           "change the folder card, not the file")
    previous = _native_authorship(ctx, str(original)) or "third_party"
    if previous == label:
        return {"source": item["name"], "label": label, "previous": previous, "published": None,
                "unchanged": True}
    before = dict((item.get("processing") or {}).get("publication") or {})
    entry = labels.record(vault, original, previous, label, reason=reason or "changed by the person",
                          published_before={k: before[k] for k in ("graph_id", "cite_as") if before.get(k)} or None)
    # Re-publish under the new label: the conversion now resolves the new label, so the paper goes to
    # the matching `-papers-<label>` graph. Publication never fails the label (it stands and is recorded).
    published = _publish(ctx, item)
    out: dict[str, Any] = {"source": item["name"], "label": label, "previous": previous,
                           "published": published.get("status"), "history": entry}
    publication = (published.get("publication") or {}) if published.get("status") == "complete" else {}
    processing = dict(item.get("processing") or {})
    processing["publication"] = publication or processing.get("publication") or {}
    item["processing"] = processing
    item.setdefault("history", []).append({"at": entry["at"], "by": "person", "event": "authorship_label",
                                           "from": previous, "to": label})
    store.save(item)
    cite = publication.get("cite_as")
    note = _note_path(vault, item)
    if cite and note is not None:
        current = notes.load(note)
        fm = dict(current.frontmatter)
        if fm.get("graph_paper") != cite:
            fm["graph_paper"] = cite
            atomic_write_text(note, notes.render(fm, current.body))
            with_index(ctx, lambda index: index.upsert(note))
        out["graph_paper"] = cite
    if before.get("cite_as") and cite and before["cite_as"] != cite:
        out["earlier_copy"] = {"cite_as": before["cite_as"],
                               "note": "the earlier copy stays in its graph's history; retiring a paper from "
                                       "a graph is a Geo-Grapher operation, so it is recorded, not removed"}
    return out
