"""Tests for AM-03 unified Core/plugin contract, library-mode gating, and Gold/Silver grants + check_quote."""
from __future__ import annotations

import json
import threading
from pathlib import Path
from urllib import error as urllib_error, request as urllib_request

from resource_librarian import __version__
from resource_librarian.app import App, build
from resource_librarian.init import init
from resource_librarian.keys import KeyStore
from resource_librarian.library_grants import (
    GRANT_SCOPE_GOLD_SILVER_RO,
    LibraryGrantStore,
    check_quote_in_vault,
    check_tool_allowed,
    granted_read,
    source_tier,
)
from resource_librarian.plugin_contract import (
    DEGRADED_STATES,
    PLUGIN_CONTRACT_VERSION,
    core_contract,
    evaluate_handshake,
    library_mode,
    normalize_geo_status,
    set_library_mode,
)
from resource_librarian.registry import Context, REGISTRY
from resource_librarian.vault import Vault


def _api(url: str, token: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib_request.Request(
        f"{url}{path}",
        data=data,
        method="POST" if body is not None else "GET",
        headers={
            "X-Librarian-Token": token,
            **({"Content-Type": "application/json"} if data is not None else {}),
        },
    )
    try:
        with urllib_request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib_error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_handshake_states_and_zero_standard_library_leakage(vault: Vault):
    contract = core_contract()
    assert contract["contract_version"] == PLUGIN_CONTRACT_VERSION
    assert tuple(contract["degraded_states"]) == DEGRADED_STATES

    expansion_manifest = {
        "plugin_id": "expansion-mode-pack",
        "plugin_version": "1.2.0",
        "kind": "library_mode",
        "contract_version": PLUGIN_CONTRACT_VERSION,
        "core_version_range": ">=2.9.0,<3.1.0",
        "library_types": ["studio"],
    }

    # All five states behave deterministically and never leak into standard libraries.
    assert evaluate_handshake(expansion_manifest, installed=False)["state"] == "absent"
    assert evaluate_handshake(expansion_manifest, reachable=False)["state"] == "unavailable"
    assert evaluate_handshake(expansion_manifest, interrupted=True)["state"] == "interrupted"
    assert (
        evaluate_handshake({**expansion_manifest, "core_version_range": ">=9.0.0,<10.0.0"})["state"]
        == "incompatible"
    )
    assert (
        evaluate_handshake({**expansion_manifest, "contract_version": "999"})["state"]
        == "incompatible"
    )

    std = evaluate_handshake(expansion_manifest, library_type="standard")
    assert std["ok"] is True
    assert std["state"] == "healthy"
    assert std["active_for_library"] is False

    studio = evaluate_handshake(expansion_manifest, library_type="studio")
    assert studio["ok"] is True
    assert studio["state"] == "healthy"
    assert studio["active_for_library"] is True

    # Sidecar geo normalization covers all five taxonomy values.
    assert normalize_geo_status({"state": "running"})["state"] == "healthy"
    assert normalize_geo_status({"state": "disabled"})["state"] == "absent"
    assert normalize_geo_status({"state": "stopped"})["state"] == "unavailable"
    assert (
        normalize_geo_status({"state": "failed", "error": "GEOGRAPHER_INCOMPATIBLE"})["state"]
        == "incompatible"
    )
    assert (
        normalize_geo_status({"state": "failed", "error": "GEOGRAPHER_EXITED: code 1"})["state"]
        == "interrupted"
    )

    assert library_mode(vault)["library_type"] == "standard"
    set_library_mode(vault, "custom-mode", skin="graphite")
    assert library_mode(vault) == {"library_type": "custom-mode", "skin": "graphite"}


def test_gold_silver_grant_filters_writes_internal_and_bronze(vault: Vault):
    # Accepted Gold and Silver sources
    gold = vault.root / "Sources" / "Gold Paper.md"
    gold.parent.mkdir(parents=True, exist_ok=True)
    gold.write_text(
        "---\ntype: source\ntier: gold\nauthorship: third_party\nstatus: accepted\n---\n\n"
        "# Main Results\nWe observed a 42% throughput gain under batching.\n",
        encoding="utf-8",
    )
    silver = vault.root / "Sources" / "Silver Note.md"
    silver.write_text(
        "---\ntype: source\nauthorship: owner_created\n---\n\nSilver line on deterministic locks.\n",
        encoding="utf-8",
    )
    # Disallowed paths / tiers
    bronze = vault.root / "Sources" / "Bronze Draft.md"
    bronze.write_text("---\ntype: source\ntier: bronze\n---\nUnverified Bronze text.\n", encoding="utf-8")
    staged = vault.root / "Sources" / "Staged Note.md"
    staged.write_text("---\ntype: source\nstatus: staged\n---\nNot accepted yet.\n", encoding="utf-8")
    offering = vault.root / "Offerings" / "Secret Plan.md"
    offering.parent.mkdir(parents=True, exist_ok=True)
    offering.write_text("---\ntype: offering\n---\nInternal offering prose.\n", encoding="utf-8")
    report = vault.root / "Reports" / "Internal.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("Internal report prose.\n", encoding="utf-8")
    app_note = vault.root / "Applications" / "App.md"
    app_note.parent.mkdir(parents=True, exist_ok=True)
    app_note.write_text("Internal application prose.\n", encoding="utf-8")
    env_file = vault.root / ".env"
    env_file.write_text("API_KEY=supersecret\n", encoding="utf-8")

    assert source_tier(vault, "Sources/Gold Paper.md")[0] is True
    assert source_tier(vault, "Sources/Silver Note.md") == (True, "silver", "owner_created")
    assert source_tier(vault, "Sources/Bronze Draft.md")[0] is False
    assert source_tier(vault, "Sources/Staged Note.md")[0] is False
    assert source_tier(vault, "Offerings/Secret Plan.md")[0] is False
    assert source_tier(vault, "Reports/Internal.md")[0] is False
    assert source_tier(vault, "Applications/App.md")[0] is False
    assert source_tier(vault, ".librarian/library-grants.json")[0] is False

    grant = LibraryGrantStore(vault).create("consumer-library", label="Studio Sources")
    assert grant["scope"] == GRANT_SCOPE_GOLD_SILVER_RO

    # Write tools and consult-mutable tools are blocked under the grant.
    for blocked_tool in ("write_note", "edit_note", "ingest", "project_edit", "commit_vault"):
        try:
            check_tool_allowed(grant, blocked_tool)
        except PermissionError as exc:
            assert "GRANT_WRITE_FORBIDDEN" in str(exc)
        else:
            raise AssertionError(f"Expected write tool {blocked_tool} to fail")

    search_out = granted_read(vault, grant["id"], action="search", query="gain")
    paths = [r["fields"]["path"] for r in search_out["results"]]
    assert "Sources/Gold Paper.md" in paths
    assert "Offerings/Secret Plan.md" not in paths
    assert "Reports/Internal.md" not in paths
    assert "Sources/Bronze Draft.md" not in paths

    # Blocked targets fail even if requested directly via read_source or check_quote.
    for bad_path in (
        "Offerings/Secret Plan.md",
        "Reports/Internal.md",
        "Applications/App.md",
        "Sources/Bronze Draft.md",
        "Sources/Staged Note.md",
        ".librarian/library-grants.json",
        "../outside.txt",
        ".env",
    ):
        try:
            granted_read(vault, grant["id"], action="check_quote", path=bad_path, quote="prose")
        except PermissionError:
            pass
        else:
            raise AssertionError(f"Expected PermissionError for {bad_path}")

    # Direct conversion under .librarian/conversions is permitted only when linked to accepted Gold/Silver source.
    conv_dir = vault.librarian / "conversions"
    conv_dir.mkdir(parents=True, exist_ok=True)
    conv_file = conv_dir / "gold-paper.md"
    conv_file.write_text("# Page 1\nDirect conversion quote here.\n", encoding="utf-8")
    (conv_dir / "index.json").write_text(
        json.dumps(
            {
                "items": {
                    "gold-1": {
                        "path": ".librarian/conversions/gold-paper.md",
                        "source": "Sources/Gold Paper.md",
                        "errors": [],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    conv_quote = granted_read(
        vault, grant["id"], action="check_quote", path=".librarian/conversions/gold-paper.md", quote="Direct conversion quote"
    )
    assert conv_quote["found"] is True

    # Revoking blocks subsequent access.
    LibraryGrantStore(vault).revoke(grant["id"])
    try:
        granted_read(vault, grant["id"], action="search", query="gain")
    except PermissionError as exc:
        assert "GRANT_INACTIVE" in str(exc)
    else:
        raise AssertionError("Revoked grant must be rejected")


def test_cross_core_check_quote_without_read_route_required(tmp_path: Path):
    # Two completely separate Core instances: Research Library + Consumer Library
    research_root = tmp_path / "ResearchLib"
    consumer_root = tmp_path / "ConsumerLib"
    init(research_root, name="Research")
    init(consumer_root, name="Consumer")
    research_vault = Vault(research_root)
    consumer_vault = Vault(consumer_root)

    long_source = research_vault.root / "Sources" / "Batching Study.md"
    long_source.parent.mkdir(parents=True, exist_ok=True)
    filler = ("Padding sentence for bounded context verification. " * 40) + "\n"
    long_source.write_text(
        "---\ntype: source\ntier: gold\nauthorship: third_party\nstatus: accepted\n---\n\n"
        "# Architecture\n"
        + filler
        + "Exact quote: pre-flight reservation locks prevent\n  concurrent overspend across batches.\n"
        + filler,
        encoding="utf-8",
    )

    research_app = App(research_vault, token="research-tok", keys=KeyStore(use_keyring=False))
    consumer_app = App(consumer_vault, token="consumer-tok", keys=KeyStore(use_keyring=False))
    server = build(research_app)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        # Consumer creates/holds a Gold/Silver read-only grant from Research Core
        status, grant_res = _api(
            url, research_app.token, "/api/grants", {"grantee": "Consumer", "scope": GRANT_SCOPE_GOLD_SILVER_RO}
        )
        assert status == 200
        grant_id = grant_res["id"]

        # Research Core indexes and serves POST /api/grants/read (action="search" & "read_source") via index_service
        research_app.index_service.run(lambda engine: engine.refresh())
        s_status, s_res = _api(
            url,
            research_app.token,
            "/api/grants/read",
            {"grant_id": grant_id, "action": "search", "query": "reservation"},
        )
        assert s_status == 200
        assert any("Batching Study" in str(h.get("name") or (h.get("fields") or {}).get("path") or "") for h in (s_res.get("results") or []))

        r_status, r_res = _api(
            url,
            research_app.token,
            "/api/grants/read",
            {"grant_id": grant_id, "action": "read_source", "path": "Sources/Batching Study.md"},
        )
        assert r_status == 200
        assert r_res["tier"] == "gold"

        # Research Core verifies exact quote without any _capture_read_route (zero READ_ROUTE_REQUIRED!)
        status, exact_res = _api(
            url,
            research_app.token,
            "/api/grants/check-quote",
            {
                "grant_id": grant_id,
                "source": "Sources/Batching Study.md",
                "quote": "Exact quote: pre-flight reservation locks prevent",
            },
        )
        assert status == 200
        assert exact_res["found"] is True
        assert exact_res["exact"] is True
        assert exact_res["match_mode"] == "exact"
        assert exact_res["locator"]["section"] == "# Architecture"
        assert len(exact_res["excerpt"]) < 400  # bounded context, never full raw text

        # Whitespace-normalized match across line wraps
        status, norm_res = _api(
            url,
            research_app.token,
            "/api/grants/check-quote",
            {
                "grant_id": grant_id,
                "source": "Sources/Batching Study.md",
                "quote": "reservation locks prevent concurrent overspend across batches.",
            },
        )
        assert status == 200
        assert norm_res["found"] is True
        assert norm_res["match_mode"] == "normalized"

        # Contract & handshake endpoints on standard consumer Core never leak expansion pack UI
        c_status, c_meta = _api(url, research_app.token, "/api/plugins/contract")
        assert c_status == 200
        assert c_meta["library_type"] == "standard"
        assert c_meta["core_version"] == __version__
    finally:
        server.shutdown()
        server.server_close()
        if research_app.mcp is not None:
            research_app.mcp.stop()
        if consumer_app.mcp is not None:
            consumer_app.mcp.stop()

    # Also test @tool check_quote directly via Context with no read_route
    ctx = Context(tier="consult", vault=research_vault, extras={})
    tool_out = REGISTRY.call(
        "check_quote",
        {"source": "Sources/Batching Study.md", "quote": "Exact quote: pre-flight reservation locks prevent"},
        ctx,
    )
    assert tool_out["found"] is True
    assert tool_out["exact"] is True

    # PDF page locator works cleanly without READ_ROUTE_REQUIRED
    pdf_path = research_vault.root / "Sources" / "two-page-study.pdf"
    pdf_path.write_bytes(
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /Resources << /Font << /F1 5 0 R >> >> /MediaBox [0 0 200 200] /Contents 6 0 R >> endobj\n"
        b"4 0 obj << /Type /Page /Parent 2 0 R /Resources << /Font << /F1 5 0 R >> >> /MediaBox [0 0 200 200] /Contents 7 0 R >> endobj\n"
        b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n"
        b"6 0 obj << /Length 44 >> stream\nBT /F1 12 Tf 10 100 Td (Page one text) Tj ET\nendstream\nendobj\n"
        b"7 0 obj << /Length 51 >> stream\nBT /F1 12 Tf 10 100 Td (Page two secret quote) Tj ET\nendstream\nendobj\n"
        b"xref\n0 8\n0000000000 65535 f \n"
        b"trailer << /Size 8 /Root 1 0 R >>\nstartxref\n0\n%%EOF\n"
    )
    pdf_res = check_quote_in_vault(research_vault, "Sources/two-page-study.pdf", "Page two secret quote")
    assert pdf_res["found"] is True
    assert pdf_res["exact"] is True
    assert pdf_res["locator"] == {"page": 2}


def _api_headers(url: str, headers: dict[str, str], path: str, body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib_request.Request(
        f"{url}{path}",
        data=data,
        method="POST" if body is not None else "GET",
        headers={
            **headers,
            **({"Content-Type": "application/json"} if data is not None else {}),
        },
    )
    try:
        with urllib_request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib_error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_grant_bearer_token_isolation_mcp_enforcement_multiline_and_standalone_search(tmp_path):
    research_root = tmp_path / "research_lib"
    init(research_root)
    vault = Vault(research_root)

    gold = research_root / "Sources" / "Multi Line Study.md"
    gold.parent.mkdir(parents=True, exist_ok=True)
    gold.write_text(
        "---\ntype: source\ntier: gold\nauthorship: third_party\nstatus: accepted\n---\n\n"
        "# Intro\nUnrelated paragraph.\n\n"
        "# Experiments\nLine one says deterministic\n"
        "reservation locks prevent overspend\n"
        "across concurrent workers.\n",
        encoding="utf-8",
    )
    bronze = research_root / "Sources" / "Unreviewed Bronze.md"
    bronze.write_text(
        "---\ntype: source\ntier: bronze\nstatus: staged\n---\n\nBronze secret text.\n",
        encoding="utf-8",
    )
    offering = research_root / "Offerings" / "Secret Offering.md"
    offering.parent.mkdir(parents=True, exist_ok=True)
    offering.write_text("# Private Offering\nInternal strategy.\n", encoding="utf-8")

    # 1) O(N) normalized multi-line quote locator checks exact start/end line & nearest # heading.
    quote_res = check_quote_in_vault(
        vault,
        "Sources/Multi Line Study.md",
        "deterministic reservation locks prevent overspend across concurrent workers.",
    )
    assert quote_res["found"] is True
    assert quote_res["match_mode"] == "normalized"
    assert quote_res["locator"]["line_start"] == 12
    assert quote_res["locator"]["line_end"] == 14
    assert quote_res["locator"]["section"] == "# Experiments"

    # 2) Standalone granted_read(..., action="search", search_fn=None) uses IndexService and closes cleanly.
    store = LibraryGrantStore(vault)
    created = store.create("peer-agent", label="Peer Reader")
    grant_id = created["id"]
    grant_token = created["grant_token"]
    assert grant_token.startswith("lgt_")
    stored_grants = json.loads((vault.librarian / "library-grants.json").read_text(encoding="utf-8"))
    grant_rows = stored_grants.get("grants", stored_grants) if isinstance(stored_grants, dict) else stored_grants
    assert "grant_token" not in grant_rows[0]
    assert grant_rows[0]["token_sha256"]
    assert store.authenticate_token(grant_token)["id"] == grant_id

    standalone = granted_read(vault, grant_id, action="search", query="reservation")
    assert any("Multi Line Study" in str(r.get("name") or (r.get("fields") or {}).get("path") or "") for r in standalone["results"])
    assert all("Bronze" not in str(r.get("name") or "") for r in standalone["results"])

    # Create second grant to verify grant_id mismatch rejection.
    other = store.create("other-agent", label="Other Reader")

    # 3) HTTP server tests for per-grant bearer token & MCP consult enforcement.
    app = App(vault, token="owner-secret", keys=KeyStore(use_keyring=False), broker_timeout=5, host_managed=False)
    server = build(app)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        grant_hdr = {"X-Librarian-Grant-Token": grant_token}

        # Owner routes reject grant tokens with 403.
        assert _api_headers(url, grant_hdr, "/api/state")[0] == 403
        assert _api_headers(url, grant_hdr, "/api/libraries")[0] == 403
        assert _api_headers(url, grant_hdr, "/api/chat", {"text": "hi"})[0] == 403
        assert _api_headers(url, grant_hdr, "/api/grants", {"grantee": "x"})[0] == 403

        # MCP tools only list ALLOWED_GRANT_TOOLS at consult tier.
        t_code, t_res = _api_headers(url, grant_hdr, "/api/mcp/tools?tier=contribute")
        assert t_code == 200
        assert t_res["tier"] == "consult"
        tool_names = {t["name"] for t in t_res["tools"]}
        assert tool_names == {"check_quote", "list_files", "read_source_section", "search", "verify_source_pages"}

        # MCP call allows check_quote and list_files (Gold/Silver filtered), refuses writes and Bronze.
        cq_code, cq_res = _api_headers(
            url,
            grant_hdr,
            "/api/mcp/call",
            {
                "tool": "check_quote",
                "tier": "contribute",
                "arguments": {"source": "Sources/Multi Line Study.md", "quote": "deterministic reservation locks"},
            },
        )
        assert cq_code == 200
        assert cq_res["tier"] == "consult"
        assert cq_res["result"]["found"] is True

        lf_code, lf_res = _api_headers(
            url,
            grant_hdr,
            "/api/mcp/call",
            {"tool": "list_files", "arguments": {"folder": "Sources"}},
        )
        assert lf_code == 200
        listed_names = {e["name"] for e in lf_res["result"]["entries"]}
        assert "Multi Line Study.md" in listed_names
        assert "Unreviewed Bronze.md" not in listed_names

        wr_code, wr_res = _api_headers(
            url,
            grant_hdr,
            "/api/mcp/call",
            {"tool": "queue_source", "arguments": {"url": "https://example.com"}},
        )
        assert wr_code == 200
        assert "error" in wr_res["result"]

        # /api/grants/read & /api/grants/check-quote accept matching grant_id (or omitted), reject mismatch.
        gr_code, gr_res = _api_headers(
            url,
            {"Authorization": f"Bearer {grant_token}"},
            "/api/grants/read",
            {"action": "read_source", "path": "Sources/Multi Line Study.md"},
        )
        assert gr_code == 200 and gr_res["tier"] == "gold"

        bad_code, _ = _api_headers(
            url,
            grant_hdr,
            "/api/grants/check-quote",
            {"grant_id": other["id"], "source": "Sources/Multi Line Study.md", "quote": "deterministic"},
        )
        assert bad_code == 403

        # Revoking the grant immediately invalidates its bearer token.
        r_code, _ = _api(url, app.token, "/api/grants", {"revoke": True, "grant_id": grant_id})
        assert r_code == 200
        assert _api_headers(url, grant_hdr, "/api/mcp/tools")[0] == 403
    finally:
        server.shutdown()
        server.server_close()
        if app.mcp is not None:
            app.mcp.stop()


def test_geo_handshake_is_observed_not_taken_from_the_request(vault: Vault):
    """Contract 5: the Core answers for its own Geo-Grapher from its probe;
    a body claiming a healthy, compatible Geo is not believed. Other plugins are evaluated
    from their manifest and marked observed=False."""
    app = App(vault, token="owner-secret", keys=KeyStore(use_keyring=False), broker_timeout=5, host_managed=False)
    server = build(app)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        claim = {"plugin_id": "geo-grapher", "plugin_version": "9.9.9", "kind": "sidecar",
                 "contract_version": PLUGIN_CONTRACT_VERSION, "core_version_range": f">={__version__}",
                 "reachable": True}
        code, out = _api(url, "owner-secret", "/api/plugins/handshake", claim)
        assert code == 200 and out["observed"] is True and out["ok"] is False
        assert out["service_state"] in {"absent", "unavailable"}     # nothing is running here
        other = {**claim, "plugin_id": "someone-elses"}
        code, out = _api(url, "owner-secret", "/api/plugins/handshake", other)
        assert code == 200 and out["observed"] is False and out["state"] == "healthy"
        code, meta = _api(url, "owner-secret", "/api/meta")
        geo = meta["plugins"]["geo-grapher"]
        assert geo["contract_state"] == "unprobed" and geo["plugin_version"] == ""
    finally:
        server.shutdown()
        server.server_close()


def test_check_quote_resolves_a_note_name_as_search_gives_it(tmp_path: Path):
    """F-B4-3: the Lead passed get_note's name ('S1-...', no folder); the quote
    check answered 'source not found' because it only tried Sources/<name>.md."""
    init(tmp_path / "Lib", name="Lib")
    vault = Vault(tmp_path / "Lib")
    note = vault.root / "Sources" / "Research" / "S1-Prefix-Cache.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("---\ntype: source\nstatus: accepted\n---\n\n# Finding\n"
                    "Prefix KV caching cut median TTFT by 62.4 percent.\n", encoding="utf-8")
    ctx = Context(tier="consult", vault=vault, extras={})
    by_name = REGISTRY.call("check_quote", {"source": "S1-Prefix-Cache",
                                            "quote": "cut median TTFT by 62.4 percent"}, ctx)
    assert by_name["found"] is True, by_name
    assert by_name["source_path"] == "Sources/Research/S1-Prefix-Cache.md"
    missing = REGISTRY.call("check_quote", {"source": "No-Such-Note", "quote": "x"}, ctx)
    assert missing["found"] is False and missing["error"] == "FileNotFoundError"
    # A path escape is still refused, never retried as a name.
    escape = REGISTRY.call("check_quote", {"source": "../outside.md", "quote": "x"}, ctx)
    assert escape["found"] is False and escape["error"] == "PermissionError"
