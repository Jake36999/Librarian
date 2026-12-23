"""Validate receipts from Core’s configured Geo-Grapher subprocess.

The packaged v1.2 schemas are byte copies from Geo-Grapher
1b7e9220a2fd320c55a3c1c6d0829ba10fadcd78:contracts/v1.2.
"""
from __future__ import annotations

from functools import lru_cache
from importlib import resources
import json
from typing import Any

from jsonschema import Draft202012Validator

from .plugin_contract import version_matches_range


class GeoReceiptUnverified(ValueError):
    """Geo reported a result but Core could not verify its publication semantics."""


@lru_cache(maxsize=2)
def _validator(kind: str) -> Draft202012Validator:
    name = kind.replace("_", "-") + ".receipt.schema.json"
    path = resources.files("resource_librarian").joinpath("standard", "geo-v1.2", name)
    return Draft202012Validator(json.loads(path.read_text(encoding="utf-8")))


def _receipt(kind: str, value: Any) -> dict[str, Any]:
    error = next(_validator(kind).iter_errors(value), None)
    if error is not None:
        field = ".".join(str(part) for part in error.absolute_path) or "receipt"
        raise GeoReceiptUnverified(f"GEO_RECEIPT_UNVERIFIED: invalid {kind} {field}")
    return value


def _match_fields(summary: dict[str, Any], receipt: dict[str, Any], fields: tuple[str, ...]) -> None:
    for field in fields:
        if field not in summary or summary[field] != receipt[field]:
            raise GeoReceiptUnverified(f"GEO_RECEIPT_UNVERIFIED: conflicting {field}")


def validate_publication(operation: str, result: dict[str, Any], request: dict[str, Any]) -> None:
    """Check receipt shape, envelope agreement and operation-specific identity."""
    versioned = version_matches_range(str(result.get("geographer_version") or ""), ">=0.3.1,<0.4.0")
    if operation == "import-library-paper":
        if not versioned and "receipt" not in result:
            return
        receipt = _receipt("paper_import", result.get("receipt"))
        _match_fields(result, receipt, ("status", "published", "graph_id", "document_id", "cite_as",
                                        "source_identity", "counts", "content_coverage", "paper_database",
                                        "previous_paper_database", "status_reasons"))
        if receipt["published"] and (
            receipt["graph_label"] != request.get("graph_label")
            or receipt["cite_as"] != f"{receipt['graph_label']}/{receipt['document_id']}"
            or receipt["source_identity"]["artifact_sha256"] != request.get("artifact_sha256")
        ):
            raise GeoReceiptUnverified("GEO_RECEIPT_UNVERIFIED: paper publication identity differs from the request")
    elif operation == "apply-folder-review":
        graphs = result.get("graphs")
        if not isinstance(graphs, list) or any(not isinstance(row, dict) for row in graphs):
            raise GeoReceiptUnverified("GEO_RECEIPT_UNVERIFIED: invalid graph summary")
        if not versioned and "receipt" not in result and not any("receipt" in row for row in graphs):
            return
        if not graphs:
            receipt = _receipt("graph_building", result.get("receipt"))
            _match_fields(result, receipt, ("status",))
            if receipt["status"] != "not_applicable":
                raise GeoReceiptUnverified("GEO_RECEIPT_UNVERIFIED: empty graph summary lacks a not-applicable receipt")
            return
        reported = set()
        statuses = set()
        for row in graphs:
            receipt = _receipt("graph_building", row.get("receipt"))
            _match_fields(row, receipt, ("graph_id", "label", "snapshot_id", "parser_version", "status",
                                         "coverage", "changed_entity_ids", "counts"))
            if not receipt["written"] or receipt["status"] not in {"complete", "partial"}:
                raise GeoReceiptUnverified("GEO_RECEIPT_UNVERIFIED: a graph was reported without a committed snapshot")
            if receipt["graph_id"] in reported:
                raise GeoReceiptUnverified("GEO_RECEIPT_UNVERIFIED: duplicate graph receipt")
            reported.add(receipt["graph_id"])
            statuses.add(receipt["status"])
        expected_status = "partial" if "partial" in statuses else "complete"
        if result.get("status") != expected_status:
            raise GeoReceiptUnverified("GEO_RECEIPT_UNVERIFIED: aggregate graph status disagrees with its receipts")
