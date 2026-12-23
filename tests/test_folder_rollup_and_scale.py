"""Regression tests for folder-card roll-up, on-demand split, and exclusion safety (FND-40 / D17)."""
from __future__ import annotations

import json
import time

from resource_librarian.folder_review import FolderReview, decision_for
from resource_librarian.init import init
from resource_librarian.staging import StagingStore
from resource_librarian.vault import Vault


def _planner(found):
    return {
        "plan_version": "workspace-init-v1",
        "shared_survey_fingerprint": found.fingerprint,
        "excluded": [
            {"rel": f"pkg/mod_{i}/__pycache__", "reason": "hygiene"}
            for i in range(20)
        ],
        "partitions": [
            {
                "key": "residual",
                "subtrees": [],
                "file_counts": {".md": 1},
                "bytes": 10,
                "suggestion": {"purpose": "own-current", "reasons": ["residual"]},
            },
            {
                "key": "pkg",
                "subtrees": ["pkg"],
                "file_counts": {".py": 200},
                "bytes": 2000,
                "suggestion": {"purpose": "own-current", "reasons": ["code"]},
            },
        ],
    }


def test_200_subfolder_tree_suppresses_over_emission_while_preserving_exclusions(tmp_path) -> None:
    lib_root = tmp_path / "lib"
    init(lib_root)
    vault = Vault(lib_root)
    source = tmp_path / "repo"
    for i in range(200):
        mod = source / "pkg" / f"mod_{i}"
        mod.mkdir(parents=True, exist_ok=True)
        (mod / "mod.py").write_text(f"def fn_{i}(): return {i}\n", encoding="utf-8")
        if i < 20:
            cache = mod / "__pycache__"
            cache.mkdir(parents=True, exist_ok=True)
            (cache / "mod.cpython-313.pyc").write_text("x", encoding="utf-8")

    review = FolderReview(vault, planner=_planner, applier=lambda _: {"graphs": []})
    t0 = time.perf_counter()
    res = review.survey(source)
    staging_load_start = time.perf_counter()
    listed = StagingStore(vault).summaries("folder")
    staging_elapsed = time.perf_counter() - staging_load_start
    total_elapsed = time.perf_counter() - t0

    # 220 subfolders/exclusions collapse to only the 2 root/partition cards (>99% reduction).
    assert len(res["cards"]) == 2
    assert len(listed) == 2
    assert staging_elapsed < 1.0
    assert total_elapsed < 10.0

    # Auto-excluded hygiene folders stay protected without needing staged cards.
    excluded = decision_for(vault, source / "pkg" / "mod_0" / "__pycache__" / "mod.cpython-313.pyc")
    assert excluded is not None and excluded["purpose"] == "exclude"

    # Survey metadata retains inherited subfolders for on-demand inspection and splitting.
    surveys = json.loads((vault.librarian / "folder-surveys.json").read_text(encoding="utf-8"))
    meta = surveys[str(source.resolve())]
    assert len(meta["inherited"]) == 200
    assert len(meta["excluded"]) == 20

    # Explicit on-demand split creates a reviewable card, and resurvey preserves it.
    split_card = review.split_subfolder(source, "pkg/mod_7")
    assert split_card["path"] == "pkg/mod_7"
    assert split_card["inherited"] is False
    assert split_card["split_from"] == "pkg"
    res2 = review.survey(source)
    assert any(c["path"] == "pkg/mod_7" for c in res2["cards"])


def test_conflict_propagation_resurvey_retirement_and_prune_legacy_noise(tmp_path) -> None:
    lib_root = tmp_path / "lib_prune"
    init(lib_root)
    vault = Vault(lib_root)
    source = tmp_path / "techno"
    (source / "Design Theory" / "Reading List").mkdir(parents=True, exist_ok=True)
    (source / "Design Theory" / "Reading List" / "p1.pdf").write_text("%PDF-1.4\n", encoding="utf-8")
    (source / "Design Theory" / "Raw reading list suggestion printout.md").write_text("# Notes\n", encoding="utf-8")

    def conflict_planner(found):
        return {
            "plan_version": "workspace-init-v1",
            "shared_survey_fingerprint": found.fingerprint,
            "excluded": [{"rel": "tmp_noise", "reason": "hygiene"}],
            "partitions": [
                {
                    "key": "residual",
                    "subtrees": [],
                    "file_counts": {},
                    "bytes": 0,
                    "suggestion": {"purpose": "own-current", "reasons": ["residual"]},
                },
                {
                    "key": "Design Theory",
                    "subtrees": ["Design Theory"],
                    "file_counts": {".md": 1, ".pdf": 1},
                    "bytes": 16,
                    "conflict": True,
                    "ambiguous": True,
                    "auto_classified_children": ["Design Theory/Reading List"],
                    "suggestion": {
                        "purpose": "research-docs",
                        "reasons": ["mixed-parent conflict"],
                        "conflict": True,
                        "ambiguous": True,
                        "auto_classified_children": ["Design Theory/Reading List"],
                    },
                },
            ],
        }

    review = FolderReview(vault, planner=conflict_planner, applier=lambda _: {"graphs": []})
    store = StagingStore(vault)

    # Seed legacy noise cards + preserved cards on disk before survey/prune.
    noise_inherited = {
        "id": "folder-legacy-inherited-01",
        "kind": "folder",
        "status": "staged",
        "name": "old/sub",
        "path": "old/sub",
        "source_root": str(source.resolve()),
        "folder_fingerprint": "fp-noise-inherited",
        "description": {"state": "awaiting_model_draft", "text": "", "draft": True},
        "inherited": True,
        "suggested_purpose": "own-current",
        "partition": {"key": "old/sub", "subtrees": ["old/sub"]},
    }
    noise_exclude = {
        "id": "folder-legacy-exclude-01",
        "kind": "folder",
        "status": "staged",
        "name": "tmp_noise",
        "path": "tmp_noise",
        "source_root": str(source.resolve()),
        "folder_fingerprint": "fp-noise-exclude",
        "description": {"state": "awaiting_model_draft", "text": "", "draft": True},
        "inherited": False,
        "suggested_purpose": "exclude",
        "partition": {"key": "exclude:tmp_noise", "subtrees": ["tmp_noise"]},
    }
    kept_accepted = {
        "id": "folder-kept-accepted-01",
        "kind": "folder",
        "status": "accepted",
        "name": "Design Theory/Reading List",
        "path": "Design Theory/Reading List",
        "source_root": str(source.resolve()),
        "folder_fingerprint": "fp-kept-accepted",
        "description": {"state": "drafted", "text": "Accepted research papers."},
        "inherited": True,
        "decision": {"purpose": "research-docs"},
        "suggested_purpose": "research-docs",
        "partition": {"key": "x", "subtrees": ["Design Theory/Reading List"]},
    }
    kept_split = {
        "id": "folder-kept-split-01",
        "kind": "folder",
        "status": "staged",
        "name": "Design Theory/Split",
        "path": "Design Theory/Split",
        "source_root": str(source.resolve()),
        "folder_fingerprint": "fp-kept-split",
        "description": {"state": "drafted", "text": "Explicit subfolder split."},
        "inherited": True,
        "split_from": "Design Theory",
        "suggested_purpose": "research-docs",
        "partition": {"key": "s", "subtrees": ["Design Theory/Split"]},
    }
    kept_sensitive = {
        "id": "folder-kept-sensitive-01",
        "kind": "folder",
        "status": "staged",
        "name": "Secrets",
        "path": "Secrets", "ambiguous": True,
        "source_root": str(source.resolve()),
        "folder_fingerprint": "fp-kept-sensitive",
        "description": {"state": "drafted", "text": "Held for review."},
        "inherited": True,
        "sensitivity": {"sensitivity": "review_required", "reason": "hold"},
        "suggested_purpose": "own-current",
        "partition": {"key": "h", "subtrees": ["Secrets"]},
    }
    for item in (noise_inherited, noise_exclude, kept_accepted, kept_split, kept_sensitive):
        store.add(item)

    dry = review.prune_legacy_noise()                  # dry run by default: nothing moves
    assert dry["dry_run"] is True and dry["candidates"] == 2 and dry["removed"] == 0
    assert len(list(store.items("folder"))) == 5
    pruned = review.prune_legacy_noise(dry_run=False, fingerprint=dry["fingerprint"])
    assert pruned["removed"] == 2
    assert pruned["preserved"] == 3
    ids_after_prune = {c["id"] for c in store.items("folder")}
    assert "folder-legacy-inherited-01" not in ids_after_prune
    assert "folder-legacy-exclude-01" not in ids_after_prune
    assert {"folder-kept-accepted-01", "folder-kept-split-01", "folder-kept-sensitive-01"} <= ids_after_prune

    # Re-add unreviewed noise matching a surveyed root and confirm survey retires unreviewed inherited/exclude.
    store.add(noise_inherited)
    store.add(noise_exclude)
    res = review.survey(source)
    dt_card = next(c for c in res["cards"] if c["path"] == "Design Theory")
    assert dt_card["conflict"] is True
    assert dt_card["ambiguous"] is True
    assert dt_card["auto_classified_children"] == ["Design Theory/Reading List"]
    post_survey_ids = {c["id"] for c in store.items("folder")}
    assert "folder-legacy-inherited-01" not in post_survey_ids
    assert "folder-legacy-exclude-01" not in post_survey_ids



def _prepared_noise(card_id, *, sensitivity="not examined", **extra):
    """A folder card shaped as folder_intake.prepare_card leaves it (FND-40 fixture)."""
    card = {"id": card_id, "kind": "folder", "status": "staged", "name": card_id,
            "path": card_id, "source_root": "C:/src", "folder_fingerprint": "fp-" + card_id,
            "description": {"state": "awaiting_model_draft", "text": "", "draft": True,
                            "authorship": "generated"},
            "intake": {"kind": "folder", "description": "awaiting approved qualified Clerk; no model called"},
            "sensitivity": {"sensitivity": sensitivity, "reason": "Clerk not run"},
            "inherited": True, "suggested_purpose": "own-current",
            "partition": {"key": card_id, "subtrees": [card_id]}}
    card.update(extra)
    return card


def test_prune_matches_real_prepared_cards_and_quarantines_them(tmp_path) -> None:
    import hashlib
    import json
    init(tmp_path / "lib")
    vault = Vault(tmp_path / "lib")
    review = FolderReview(vault, planner=lambda found: {}, applier=lambda _: {"graphs": []})
    store = StagingStore(vault)
    cards = [
        _prepared_noise("noise-a"),
        _prepared_noise("noise-b", inherited=False, suggested_purpose="exclude"),
        _prepared_noise("held-review", sensitivity="review_required", ambiguous=True),
        _prepared_noise("held-unknown", sensitivity="something new", ambiguous=True),
        _prepared_noise("held-history", history=[{"event": "moved"}]),
        _prepared_noise("held-drafted", description={"state": "drafted", "text": "Mine."}, ambiguous=True),
        _prepared_noise("held-deferred", status="deferred", ambiguous=True),
        _prepared_noise("held-previous", previous_decision={"purpose": "research-docs"}),
        _prepared_noise("not-noise", inherited=False, suggested_purpose="own-current", ambiguous=True,
                        partition={"key": "k", "subtrees": ["k"]}),
    ]
    for card in cards:
        store.add(card)
    folder = store.folder("folder")
    before = {p.name: p.read_bytes() for p in folder.glob("*.json")}

    dry = review.prune_legacy_noise()
    assert dry["dry_run"] is True and sorted(dry["candidate_ids"]) == ["noise-a", "noise-b"]
    assert {p.name: p.read_bytes() for p in folder.glob("*.json")} == before

    real = review.prune_legacy_noise(dry_run=False, fingerprint=dry["fingerprint"])
    assert real["removed"] == 2 and real["remaining"] == len(cards) - 2
    quarantine = vault.root / real["quarantine"]
    manifest = json.loads((quarantine / "manifest.json").read_text(encoding="utf-8"))
    assert sorted(c["id"] for c in manifest["cards"]) == ["noise-a", "noise-b"]
    for row in manifest["cards"]:
        moved = (quarantine / f"{row['id']}.json").read_bytes()
        assert moved == before[f"{row['id']}.json"]
        assert hashlib.sha256(moved).hexdigest() == row["sha256"]
        assert not (folder / f"{row['id']}.json").exists()
    assert {c["id"] for c in store.items("folder")} == {c["id"] for c in cards} - {"noise-a", "noise-b"}

def test_folder_prune_journal_recovers_a_partial_move(tmp_path, monkeypatch, capsys):
    import json
    from pathlib import Path

    from resource_librarian.cli import main

    init(tmp_path / "lib")
    vault = Vault(tmp_path / "lib")
    store = StagingStore(vault)
    store.add(_prepared_noise("a"))
    store.add(_prepared_noise("b"))
    store.add(_prepared_noise("decided", history=[{"event": "reviewed"}]))
    store.add(_prepared_noise("held", sensitivity="review_required", ambiguous=True))
    folder = store.folder("folder")
    (folder / "bad.json").write_text("{", encoding="utf8")
    original = {item.name: item.read_bytes() for item in folder.glob("*.json")}
    command = ["--vault", str(vault.root), "folder-prune"]
    assert main(command) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["buckets"] == {"candidates": 2, "preserved_by_decision_or_history": 1,
                                  "active_genuine_review": 1, "malformed": 1}
    assert sum(preview["buckets"].values()) == preview["total"] == len(original)
    assert main(command + ["--fingerprint", "stale"]) == 2
    capsys.readouterr()
    rename = Path.rename

    def interrupt_on_second_move(path, dest):
        if path == folder / "b.json":
            raise OSError("interrupted after the first move")
        return rename(path, dest)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", interrupt_on_second_move)
        assert main(command + ["--fingerprint", preview["fingerprint"]]) == 2
    assert "interrupted" in capsys.readouterr().out
    journal, = (vault.librarian / "quarantine").glob("folder-prune-*")
    assert (journal / "manifest.json").is_file() and (journal / "a.json").is_file()
    assert not (folder / "a.json").exists()
    assert main(command + ["--restore", journal.name]) == 0
    assert json.loads(capsys.readouterr().out)["restored"] == 1
    assert {item.name: item.read_bytes() for item in folder.glob("*.json")} == original
    assert main(command + ["--restore", journal.name]) == 0
    assert json.loads(capsys.readouterr().out)["restored"] == 0

def test_native_folder_survey_rolls_up_without_geographer(tmp_path, monkeypatch):
    init(tmp_path / "lib")
    vault = Vault(tmp_path / "lib")
    source = tmp_path / "source"
    contents = {
        "Design Theory/Reading List/paper.pdf": "paper",
        "Design Theory/Collected Papers/other.pdf": "other",
        "Design Theory/our-notes.md": "internal notes",
        "Humanities/Books/book.md": "reference",
        "Humanities/Notes/draft.md": "working notes",
        "archive/source.py": "pass",
    }
    for name, text in contents.items():
        file = source / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf8")

    def forbidden(*args, **kwargs):
        raise AssertionError("the default survey must not invoke Geo-Grapher")

    monkeypatch.setattr("resource_librarian.folder_review.cli", forbidden)
    review = FolderReview(vault)
    assert review.overview()["enabled"] and not review.overview()["geo_enabled"]
    cards = {card["path"]: card for card in review.survey(source)["cards"]}
    conflict = cards["Design Theory"]
    assert conflict["conflict"]
    assert set(conflict["auto_classified_children"]) == {
        "Design Theory/Reading List", "Design Theory/Collected Papers"}
    assert cards["archive"]["ambiguous"]
    assert not any(name.startswith(("Design Theory/", "Humanities/")) for name in cards)
    assert all(not card["suggested_graph"] for card in cards.values())
