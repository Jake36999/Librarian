"""WS5 qualification: Consumer Core -> Research Core Gold/Silver over HTTP+MCP and GA-16 doc-graph brief."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sqlite3
import sys
import threading
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from resource_librarian import clerk, connection, process_identity
from resource_librarian.agent_runtime import bundle_selection
from resource_librarian.app import App, PROTOCOL_VERSION, build
from resource_librarian.init import init
from resource_librarian.keys import KeyStore
from resource_librarian.library_grants import ALLOWED_GRANT_TOOLS, LibraryGrantStore
from resource_librarian.loop import Loop, unlink_external_handles
from resource_librarian.mcp_server import LibrarianServer
from resource_librarian.providers import Reply, Scripted, ToolCall
from resource_librarian.registry import Context, REGISTRY
from resource_librarian.role_routes import RoleRouteBinding, RoleRouteStore
from resource_librarian.tools import sessions as session_tools
from resource_librarian.vault import Vault


# A Geo-Grapher checkout with its own environment; without one, the tests that need it are skipped.
GEO_ROOT = Path(os.environ.get("GEO_GRAPHER_ROOT", "no-geo-grapher-checkout"))
GEO_PIPELINE = GEO_ROOT / "pipeline"
GEO_PYTHON = GEO_ROOT / ".venv/Scripts/python.exe"
DOC_GRAPH_SCRIPT = GEO_PIPELINE / "mcp_doc_graph.py"


def _load_geo_module(name: str, filename: str):
    pipeline_dir = str(GEO_PIPELINE)
    if pipeline_dir not in sys.path:
        sys.path.insert(0, pipeline_dir)
    spec = importlib.util.spec_from_file_location(name, GEO_PIPELINE / filename)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _build_scratch_doc_graph_db(db_path: Path) -> str:
    stage3 = _load_geo_module("geo_stage3_ws5", "stage3_build_db.py")
    corpus = _load_geo_module("geo_corpus_ws5", "corpus.py")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(stage3.DDL)
        conn.execute(
            "INSERT INTO documents (file_path, doi, title, authors, year, venue, abstract_summary, page_count) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "G:/synthetic/papers/consolidation-study.pdf",
                "10.5555/ws5.ga16.001",
                "Documentary Consolidation and Provenance",
                json.dumps(["Jane Researcher"]),
                2026,
                "Journal of Archive Engineering",
                "Consolidation binds every claim to an audited source passage without mutating read-only graphs.",
                12,
            ),
        )
        doc_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO sections (doc_id, heading, section_type, position, text, word_count) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                doc_id,
                "Findings",
                "results",
                1,
                "Consolidation binds every claim to an audited source passage.",
                10,
            ),
        )
        section_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO claims (section_id, text, claim_type) VALUES (?, ?, ?)",
            (section_id, "Consolidation binds every claim to an audited source passage.", "finding"),
        )
        conn.commit()
        corpus.refresh(conn)
        conn.commit()
    finally:
        conn.close()
    return hashlib.sha256(db_path.read_bytes()).hexdigest()


def _http_post_json(url: str, body: dict, *, headers: dict[str, str] | None = None) -> tuple[int, dict]:
    req = Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", **(headers or {})},
        method="POST",
    )
    try:
        with urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8") or "{}")


@pytest.fixture
def core_factory(monkeypatch):
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    started: list[tuple[Vault, App, object, str]] = []

    def start(vault: Vault, mode: str = "auto") -> tuple[App, str]:
        app = App(vault, coordinate=True, keys=KeyStore(use_keyring=False))
        app.broker.set_mode(mode)
        server = build(app, 0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_address[1]}"
        assert connection.publish(
            vault.root, url=url, token=app.token, pid=os.getpid(),
            protocol_version=PROTOCOL_VERSION, secret_source="desktop",
            process_start=process_identity.process_start(os.getpid()),
        )
        started.append((vault, app, server, url))
        return app, url

    yield start
    for vault, app, server, _url in started:
        server.shutdown()
        server.server_close()
        app.close_runtime()
        connection.remove(vault.root, pid=os.getpid(), token=app.token)


def test_ws5_consumer_core_to_research_core_gold_silver_and_negative_controls(
    tmp_path: Path, core_factory, monkeypatch
):
    init(tmp_path / "consumer", name="Consumer")
    init(tmp_path / "research", name="Research")
    consumer = Vault(tmp_path / "consumer")
    research = Vault(tmp_path / "research")

    sources = research.root / "Sources"
    sources.mkdir(parents=True, exist_ok=True)
    (sources / "Gold.md").write_text(
        "---\ntype: source\ntier: gold\nstatus: accepted\n---\n\n# Evidence\nGold audited evidence.\n",
        encoding="utf-8",
    )
    (sources / "Silver.md").write_text(
        "---\ntype: source\ntier: silver\nstatus: accepted\n---\n\n# Evidence\nSilver audited evidence.\n",
        encoding="utf-8",
    )
    (sources / "Bronze.md").write_text(
        "---\ntype: source\ntier: bronze\nstatus: staged\n---\n\n# Draft\nBronze staged draft.\n",
        encoding="utf-8",
    )
    (sources / ".hidden_secret.md").write_text(
        "---\ntype: source\ntier: gold\nstatus: accepted\n---\n\nHidden secret text.\n",
        encoding="utf-8",
    )
    (research.root / ".env").write_text("DEEPINFRA_API_KEY=do_not_expose\n", encoding="utf-8")

    research_app, research_url = core_factory(research)
    consumer_app, _consumer_url = core_factory(consumer)
    research_app.index_service.run(lambda idx: idx.refresh())

    grant = LibraryGrantStore(research).create("consumer-library", label="Research Grant")
    monkeypatch.setenv("LIBRARIAN_TEST_WS5_GRANT", grant["grant_token"])

    assert consumer_app.mcp is not None
    consumer_app.mcp.set_server("research_lib", {
        "command": sys.executable,
        "args": ["-m", "resource_librarian", "--vault", str(research.root), "mcp", "--tier", "consult_readonly"],
        "env": {
            "LIBRARIAN_GRANT_TOKEN": "${LIBRARIAN_TEST_WS5_GRANT}",
            "LIBRARIAN_CONFIG_DIR": os.environ["LIBRARIAN_CONFIG_DIR"],
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        },
    })
    consumer_app.mcp.accept("research_lib")
    consumer_app.mcp.set_library_enabled("research_lib", True)
    status = consumer_app.mcp.sync()
    assert status["research_lib"]["connected"] is True

    offered_names = {s.name for s in bundle_selection("contribute", "search", working=True).offered}
    assert "mcp__research_lib__search" in offered_names
    assert "mcp__research_lib__check_quote" in offered_names
    assert set(consumer_app.mcp.tool_names("research_lib")) == {
        f"mcp__research_lib__{name}" for name in ALLOWED_GRANT_TOOLS
    }

    # Positive Gold/Silver reads + Loop session execution through consumer Core.
    for tool_name in ("mcp__research_lib__search", "mcp__research_lib__check_quote"):
        consumer_app.broker.set_tool(tool_name, "allow")

    ctx = Context(tier="contribute", vault=consumer)
    opened = REGISTRY.call("open_session", {"purpose": "explore", "question": "Gold evidence?"}, ctx)
    replies = [
        Reply(tool_calls=[ToolCall("c1", "mcp__research_lib__search", {"query": "audited"})]),
        Reply(tool_calls=[ToolCall("c2", "mcp__research_lib__check_quote",
                                   {"source": "Sources/Gold.md", "quote": "Gold audited evidence."})]),
        Reply(text="Gold evidence confirmed via research_lib: `Gold audited evidence.`"),
    ]
    loop = Loop(consumer, Scripted(lambda s, m, t: replies.pop(0)),
                extras={"broker": consumer_app.broker})
    loop.ctx.session = opened["opened"]
    turn = loop.send("Verify Gold evidence from Research library")
    assert turn.calls == [
        {"tool": "mcp__research_lib__search", "ok": True},
        {"tool": "mcp__research_lib__check_quote", "ok": True},
    ]
    assert "Gold evidence confirmed" in turn.reply

    # Check Silver directly over consumer -> research bridge.
    silver_out = consumer_app.mcp_call(
        "mcp__research_lib__check_quote",
        {"source": "Sources/Silver.md", "quote": "Silver audited evidence."},
        tier="contribute",
    )["result"]
    assert silver_out.get("is_error") is False
    assert json.loads(silver_out["content"])["found"] is True

    # Negative controls: Bronze, staged, .librarian, dotfiles, .env, ../ traversal.
    for forbidden in (
        "Sources/Bronze.md",
        "Sources/.hidden_secret.md",
        ".librarian/library-grants.json",
        ".env",
        "../consumer/.librarian/config.toml",
    ):
        denied = consumer_app.mcp_call(
            "mcp__research_lib__check_quote",
            {"source": forbidden, "quote": "anything"},
            tier="contribute",
        )["result"]
        assert denied.get("is_error") is True, forbidden

    # Write tools refused over HTTP grant endpoint even with valid grant token.
    code, write_resp = _http_post_json(
        f"{research_url}/api/mcp/call",
        {"tool": "open_session", "arguments": {"purpose": "explore"}, "tier": "consult_readonly"},
        headers={"Authorization": f"Bearer {grant['grant_token']}"},
    )
    assert code in (401, 403) or write_resp.get("result", {}).get("refused") or write_resp.get("error")

    # Foreign-library token refused.
    foreign = LibraryGrantStore(consumer).create("foreign")
    foreign_server = LibrarianServer(research, "consult_readonly", grant_token=foreign["grant_token"])
    foreign_out = foreign_server.call("check_quote", {"source": "Sources/Gold.md", "quote": "Gold audited evidence."}, {})
    assert foreign_out.get("error") == "refused"

    # Expired token refused; live revocation drops access immediately.
    store = LibraryGrantStore(research)
    rows = store.list()
    rows[0]["expires_at"] = "2000-01-01T00:00:00Z"
    store._save(rows)
    assert consumer_app.mcp_call(
        "mcp__research_lib__check_quote",
        {"source": "Sources/Gold.md", "quote": "Gold audited evidence."},
        tier="contribute",
    )["result"].get("is_error") is True

    rows[0].pop("expires_at")
    store._save(rows)
    assert consumer_app.mcp_call(
        "mcp__research_lib__check_quote",
        {"source": "Sources/Gold.md", "quote": "Gold audited evidence."},
        tier="contribute",
    )["result"].get("is_error") is False

    store.revoke(grant["id"])
    assert consumer_app.mcp_call(
        "mcp__research_lib__check_quote",
        {"source": "Sources/Gold.md", "quote": "Gold audited evidence."},
        tier="contribute",
    )["result"].get("is_error") is True


def test_ws5_ga16_non_geo_doc_graph_outside_tool_to_finished_brief(tmp_path: Path, core_factory):
    if not GEO_PYTHON.is_file() or not DOC_GRAPH_SCRIPT.is_file():
        pytest.skip("Geo_Grapher venv/mcp_doc_graph.py unavailable on host")

    db_path = tmp_path / "scratch-doc-graph" / "doc_graph.db"
    db_sha_before = _build_scratch_doc_graph_db(db_path)

    init(tmp_path / "consumer", name="GA16Consumer")
    consumer = Vault(tmp_path / "consumer")
    # Ground local audited Source copy matching doc:1 after external discovery so promotion passes QUOTE gate.
    local_source = consumer.root / "Sources" / "Documentary Consolidation and Provenance.md"
    local_source.parent.mkdir(parents=True, exist_ok=True)
    local_source.write_text(
        "---\ntype: source\ntier: gold\nstatus: accepted\n---\n\n"
        "# Findings\nConsolidation binds every claim to an audited source passage.\n",
        encoding="utf-8",
    )

    consumer_app, _ = core_factory(consumer)
    consumer_app.index_service.run(lambda idx: idx.refresh())
    assert consumer_app.mcp is not None
    consumer_app.mcp.set_server("doc-graph", {
        "command": str(GEO_PYTHON),
        "args": [str(DOC_GRAPH_SCRIPT)],
        "env": {"GEOGRAPHER_DOC_GRAPH_DB": str(db_path)},
    })
    consumer_app.mcp.accept("doc-graph")
    consumer_app.mcp.set_library_enabled("doc-graph", True)
    sync_out = consumer_app.mcp.sync()
    assert sync_out["doc-graph"]["connected"] is True

    RoleRouteStore(consumer).save({
        "lead": RoleRouteBinding(role="lead", host_id="preset-deepinfra", model_id="Qwen/Lead-Model",
                                 protocol="openai_chat", source="explicit"),
        "oracle": RoleRouteBinding(role="oracle", host_id="preset-deepinfra", model_id="Qwen/Oracle-Reviewer",
                                   protocol="openai_chat", source="explicit"),
    })
    oracle_stub = clerk.Scripted(lambda payload: {"verdict": "holds", "counter_quote": "", "reason": "Matches source excerpt verbatim."}
                               if payload.get("task") == "review" else {})
    ctx = Context(tier="contribute", vault=consumer)
    opened = REGISTRY.call("open_session", {
        "purpose": "explore",
        "question": "How does consolidation bind claims?",
    }, ctx)
    sid = opened["opened"]
    s_ctx = Context(tier="contribute", vault=consumer, session=sid, extras={"oracle": oracle_stub})
    # Walk frame -> map -> need -> search -> judge -> synthesise explicitly.
    REGISTRY.call("search", {"query": "consolidation", "intent": "orient"}, s_ctx)
    REGISTRY.call("update_plan", {"fields": {"question": "How does consolidation bind claims?",
                                             "map": "Held sources checked via orient search."}}, s_ctx)
    assert REGISTRY.call("advance", {}, s_ctx)["moved"] == "map"
    assert REGISTRY.call("advance", {}, s_ctx)["moved"] == "need"
    REGISTRY.call("open_brief", {
        "need": "documentary claim provenance consolidation",
        "disqualifiers": ["mutates read-only graphs"],
    }, s_ctx)
    assert REGISTRY.call("advance", {}, s_ctx)["moved"] == "search"

    # 1. Offered in research phase only, read-only tools visible.
    offered_search = {s.name for s in bundle_selection("contribute", "search", working=True).offered}
    assert "mcp__doc-graph__search_documents" in offered_search
    assert "mcp__doc-graph__get_document" in offered_search
    offered_synth = {s.name for s in bundle_selection("contribute", "synthesise", working=True).offered}
    assert not any(n.startswith("mcp__doc-graph__") for n in offered_synth)

    # 2. Permitted outside calls through Loop in an active research session.
    consumer_app.broker.set_tool("mcp__doc-graph__search_documents", "allow")
    consumer_app.broker.set_tool("mcp__doc-graph__get_document", "allow")
    replies = [
        Reply(tool_calls=[ToolCall("g1", "mcp__doc-graph__search_documents", {"query": "consolidation"})]),
        Reply(tool_calls=[ToolCall("g2", "mcp__doc-graph__get_document", {"title": "doc:1", "detail": "claims"})]),
        Reply(text="Outside corpus hit `doc:1` (also held as [[Documentary Consolidation and Provenance]])."),
    ]
    loop = Loop(consumer, Scripted(lambda s, m, t: replies.pop(0)),
                extras={"broker": consumer_app.broker})
    loop.ctx.session = sid
    turn = loop.send("Search doc-graph for consolidation claims")
    assert turn.calls == [
        {"tool": "mcp__doc-graph__search_documents", "ok": True},
        {"tool": "mcp__doc-graph__get_document", "ok": True},
    ]
    assert unlink_external_handles("See [[doc:1]] and [[Sources/Local]].", {"doc:1"}) == "See `doc:1` and [[Sources/Local]]."

    # 3. Record candidate -> keep -> judge -> synthesise -> draft_offering (Oracle holds) -> promote -> close_brief -> clean read-only DB check.
    for _ in range(4):
        REGISTRY.call("research_round", {"queries": ["consolidation provenance", "documentary claim binding"], "brief": "B1"}, s_ctx)
        cp = REGISTRY.call("checkpoint", {
            "learned": "outside doc-graph corpus holds doc:1",
            "subthreads": ["provenance"],
            "next_targets": ["doc:1"],
        }, s_ctx)
        if cp.get("stop"):
            break
    adv_judge = REGISTRY.call("advance", {}, s_ctx)
    assert adv_judge["moved"] == "judge", adv_judge
    candidates = REGISTRY.call("session_status", {}, s_ctx)["candidates"]
    if not any(c["source"] == "Documentary Consolidation and Provenance" for c in candidates):
        REGISTRY.call("add_candidate", {"source": "Documentary Consolidation and Provenance", "brief": "B1"}, s_ctx)
    for c in REGISTRY.call("session_status", {}, s_ctx)["candidates"]:
        if c["disposition"] == "undecided":
            keep = c["source"] == "Documentary Consolidation and Provenance"
            REGISTRY.call("decide", {
                "source": c["source"],
                "disposition": "keep" if keep else "reject",
                "reason": "Verified in outside doc-graph doc:1 and held locally" if keep else "off-topic",
                **({"role": "grounds provenance claim"} if keep else {}),
            }, s_ctx)
    REGISTRY.call("record_assumptions", {
        "assumptions": [{"assumption": "Outside doc-graph read-only excerpt matched locally.", "settled_by": "unverifiable"}],
    }, s_ctx)
    adv_synth = REGISTRY.call("advance", {}, s_ctx)
    assert adv_synth["moved"] == "synthesise", adv_synth
    REGISTRY.call("record_synthesis", {
        "outcome": "offering",
        "together": "Outside doc-graph doc:1 states consolidation binds claims to audited passages.",
        "unknowns": "Cross-corpus scope outside scratch fixture.",
        "open_first": "Documentary Consolidation and Provenance",
    }, s_ctx)
    staged = REGISTRY.call("draft_offering", {
        "title": "GA16 Consolidation Summary",
        "summary": "Grounded outside doc-graph findings with local audited source passage.",
        "claims": [{
            "text": "Consolidation binds every claim to an audited source passage.",
            "source": "Documentary Consolidation and Provenance",
            "quote": "Consolidation binds every claim to an audited source passage.",
        }],
    }, s_ctx)
    assert staged.get("offering"), staged
    asked = REGISTRY.call("promote_offering", {"offering": staged["offering"]}, s_ctx)
    person_ctx = Context(tier="curate", vault=consumer, session=sid)
    assert "error" not in REGISTRY.call("answer", {"question_id": asked["question_id"], "answer": "yes"}, person_ctx)
    promoted = REGISTRY.call("promote_offering", {"offering": staged["offering"]}, s_ctx)
    assert "promoted" in promoted, promoted
    REGISTRY.call("advance", {}, s_ctx)
    closed = REGISTRY.call("close_brief", {"brief": "B1", "coverage": "covered",
                                           "note": "answered by doc:1"}, s_ctx)
    assert "error" not in closed, closed
    assert closed.get("closed") == "B1" or closed.get("brief") == "B1" or closed.get("coverage") == "covered", closed
    closed_session = REGISTRY.call("close_session", {
        "summary": "Completed GA-16 outside doc-graph research brief and promoted offering.",
        "gaps": "Cross-corpus scope outside scratch fixture.",
    }, s_ctx)
    assert "error" not in closed_session, closed_session

    # Scratch doc_graph.db must remain byte-for-byte unmodified after all calls.
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == db_sha_before
