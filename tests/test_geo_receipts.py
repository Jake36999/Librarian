"""Core consumes independently versioned Geo v1.2 publication receipts."""
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from resource_librarian.folder_review import cli
from resource_librarian.geo_receipts import GeoReceiptUnverified, _receipt, validate_publication


FIXTURES = Path(__file__).parent / "fixtures" / "geo-v1.2"


def fixture(name):
    return json.loads((FIXTURES / (name + ".json")).read_text(encoding="utf-8"))


@pytest.mark.parametrize("path", sorted(FIXTURES.glob("*.json")), ids=lambda p: p.stem)
def test_tagged_fixture_is_supported(path):
    value = json.loads(path.read_text(encoding="utf-8"))
    assert _receipt(value["receipt_kind"], value) == value


def paper(name):
    receipt = fixture(name)
    response = {**receipt, "geographer_version": "0.3.1", "receipt": receipt}
    request = {"graph_label": receipt["graph_label"],
               "artifact_sha256": receipt["source_identity"]["artifact_sha256"]}
    return response, request


def test_bridge_preserves_verified_partial_paper_receipt(monkeypatch):
    response, request = paper("paper-import.partial-coverage-unknown")
    monkeypatch.setattr("resource_librarian.folder_review.subprocess.run", lambda *a, **k:
                        SimpleNamespace(returncode=0, stdout=json.dumps(response).encode()))
    config = {"enabled": True, "command": [sys.executable], "wheel_version": "0.3.1"}
    result = cli(config, ["import-library-paper"], request)
    assert result["status"] == "partial"
    assert result["receipt"]["status_reasons"]
    assert result["receipt"] == response["receipt"]
    response["cite_as"] = "other/doc:1"
    with pytest.raises(GeoReceiptUnverified, match="conflicting cite_as"):
        cli(config, ["import-library-paper"], request)


def test_paper_receipt_is_bound_to_graph_and_exact_artifact():
    response, request = paper("paper-import.complete")
    for change in ({"graph_label": "other"}, {"artifact_sha256": "b" * 64}):
        with pytest.raises(GeoReceiptUnverified, match="publication identity"):
            validate_publication("import-library-paper", response, {**request, **change})
    response.pop("receipt")
    with pytest.raises(GeoReceiptUnverified, match="invalid paper_import"):
        validate_publication("import-library-paper", response, request)
    validate_publication("import-library-paper", {**response, "geographer_version": "0.2.0"}, request)


def test_graph_receipts_bind_revision_and_aggregate_partial_status():
    row = fixture("graph-building.partial")
    response = {"geographer_version": "0.3.1", "status": "partial", "graphs": [{**row, "receipt": row}]}
    validate_publication("apply-folder-review", response, {})
    with pytest.raises(GeoReceiptUnverified, match="aggregate graph status"):
        validate_publication("apply-folder-review", {**response, "status": "complete"}, {})
    response["graphs"][0]["snapshot_id"] = "some-other-snapshot"
    with pytest.raises(GeoReceiptUnverified, match="conflicting snapshot_id"):
        validate_publication("apply-folder-review", response, {})
    receipt = fixture("graph-building.not-applicable")
    validate_publication("apply-folder-review",
                         {"geographer_version": "0.3.1", "status": "not_applicable",
                          "graphs": [], "receipt": receipt}, {})
