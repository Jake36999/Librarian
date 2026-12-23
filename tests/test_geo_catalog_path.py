"""Tests for configurable Geo-Grapher catalog_path across Core callers."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from resource_librarian import deploy_survey, folder_review, graph_evidence, paper_graph
from resource_librarian.geo_service import GeoService
from resource_librarian.vault import Vault


def _seed_min_catalog(path: Path, label: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE graphs (label TEXT, profile_json TEXT)")
        conn.execute("INSERT INTO graphs (label, profile_json) VALUES (?, ?)", (label, "{}"))
        conn.commit()


def test_catalog_path_default_absolute_relative_and_legacy(vault: Vault, tmp_path: Path):
    assert folder_review.catalog_path(vault) == vault.librarian / "geographer" / "catalog.sqlite"
    assert GeoService(vault).catalog == vault.librarian / "geographer" / "catalog.sqlite"

    external = (tmp_path / "external-graphs" / "catalog.sqlite").resolve()
    (vault.librarian / "geographer.json").write_text(
        json.dumps({"enabled": False, "catalog_path": str(external)}), encoding="utf-8"
    )
    assert folder_review.catalog_path(vault) == external
    assert GeoService(vault).catalog == external

    (vault.librarian / "geographer.json").write_text(
        json.dumps({"enabled": False, "catalog_path": "custom/geo/my-catalog.sqlite"}),
        encoding="utf-8",
    )
    assert folder_review.catalog_path(vault) == (vault.root / "custom/geo/my-catalog.sqlite").resolve()

    legacy = (tmp_path / "legacy" / "catalog.sqlite").resolve()
    (vault.librarian / "geographer.json").write_text(
        json.dumps({"enabled": False, "catalog": str(legacy)}), encoding="utf-8"
    )
    assert folder_review.catalog_path(vault) == legacy


def test_graph_evidence_and_callers_use_configured_catalog_path(vault: Vault, tmp_path: Path, monkeypatch):
    external = (tmp_path / "ext-geo" / "catalog.sqlite").resolve()
    _seed_min_catalog(external, "custom-external-graph")
    (vault.librarian / "geographer.json").write_text(
        json.dumps({"enabled": True, "command": ["geo-cli"], "catalog_path": str(external)}),
        encoding="utf-8",
    )

    assert graph_evidence.graph_labels(vault) == ["custom-external-graph"]

    calls: list[list[str]] = []

    def fake_cli(cfg, args, stdin=None):
        calls.append(list(args))
        if args and args[0] == "init-workspace":
            return {
                "shared_survey_fingerprint": stdin["fingerprint"],
                "partitions": [],
                "excluded": [],
            }
        return {"ok": True}

    monkeypatch.setattr(folder_review, "cli", fake_cli)

    root = tmp_path / "src_root"
    root.mkdir()
    (root / "note.md").write_text("# Hello\n", encoding="utf-8")

    # deploy_survey forwards configured catalog_path when enabled
    deploy_survey.survey(str(root), geographer={"enabled": True, "command": ["geo-cli"], "catalog_path": str(external)})
    assert calls[-1][calls[-1].index("--catalog") + 1] == str(external)

    # folder_review._apply uses configured catalog_path
    fr = folder_review.FolderReview(vault)
    fr._apply({"decisions": []})
    assert calls[-1][calls[-1].index("--catalog") + 1] == str(external)

    # paper_graph uses configured catalog_path
    art = vault.root / "Sources" / "sample.md"
    art.parent.mkdir(parents=True, exist_ok=True)
    art.write_text("# Sample\n", encoding="utf-8")
    proj_file = vault.librarian / "derived" / "paper-graph" / "sample.nodes.json"
    proj_file.parent.mkdir(parents=True, exist_ok=True)
    proj_file.write_text(json.dumps({"nodes": []}), encoding="utf-8")
    digest_val = paper_graph.file_sha256(proj_file)
    res = paper_graph.publish_artifact(
        vault,
        None,
        {
            "path": ".librarian/derived/paper-graph/sample.nodes.json",
            "source": str(art),
            "sha256": digest_val,
            "authorship": "third_party",
            "coverage": {"status": "full_conversion"},
        },
    )
    assert res["ok"] is True
    assert calls[-1][calls[-1].index("--catalog") + 1] == str(external)
