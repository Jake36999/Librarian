"""Grant and MCP boundary fixes: N6 the
consult_readonly alias reaches the Core and limits a token-less connection to the read-only
tools; N7 an expired grant id is refused; unreadable Sources frontmatter is denied."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from resource_librarian import mcp_server
from resource_librarian.app import App
from resource_librarian.keys import KeyStore
from resource_librarian.library_grants import ALLOWED_GRANT_TOOLS, LibraryGrantStore, source_tier


@pytest.fixture
def app(vault):
    core = App(vault, token="tok", keys=KeyStore(use_keyring=False), broker_timeout=5,
               host_managed=False)
    try:
        yield core
    finally:
        core.close_runtime()


# --- N6 -------------------------------------------------------------------------------

def test_readonly_alias_lists_only_the_grant_tools_without_a_token(app):
    listed = {t["name"] for t in app.mcp_tools("consult_readonly")["tools"]}
    assert listed and listed <= set(ALLOWED_GRANT_TOOLS)
    plain = {t["name"] for t in app.mcp_tools("consult")["tools"]}
    assert "open_session" in plain and "open_session" not in listed


def test_readonly_alias_refuses_other_tools_without_a_token(app):
    out = app.mcp_call("open_session", {"purpose": "explore"}, tier="consult_readonly")
    assert out["result"]["refused"] == "READONLY_CONNECTION"


def test_mcp_client_forwards_the_readonly_alias(vault, monkeypatch):
    sent = []
    monkeypatch.setattr(mcp_server, "_request_core",
                        lambda root, path, **kw: sent.append(path) or {"tools": []})
    monkeypatch.setattr(mcp_server, "call_core",
                        lambda root, body, **kw: sent.append(body["tier"]) or {"result": {}})
    server = mcp_server.LibrarianServer(vault, tier="consult_readonly")
    assert server.tier == "consult" and server.wire_tier == "consult_readonly"
    server.tools()
    server.call("search", {"query": "x"}, {})
    assert "tier=consult_readonly" in sent[0] and sent[1] == "consult_readonly"


# --- N7 -------------------------------------------------------------------------------

def _set_expiry(vault, grant_id, when):
    store = LibraryGrantStore(vault)
    grants = store._load()
    for row in grants:
        if row["id"] == grant_id:
            row["expires_at"] = when
    store._save(grants)
    return store


def test_an_expired_grant_id_is_refused(vault):
    grant = LibraryGrantStore(vault).create("consumer")
    past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    store = _set_expiry(vault, grant["id"], past)
    with pytest.raises(PermissionError, match="GRANT_EXPIRED"):
        store.require_active(grant["id"])
    assert store.authenticate_token(grant["grant_token"]) is None


def test_an_unreadable_expiry_fails_closed_and_a_future_one_passes(vault):
    grant = LibraryGrantStore(vault).create("consumer")
    store = _set_expiry(vault, grant["id"], "not a date")
    with pytest.raises(PermissionError, match="GRANT_EXPIRED"):
        store.require_active(grant["id"])
    future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    store = _set_expiry(vault, grant["id"], future)
    assert store.require_active(grant["id"])["id"] == grant["id"]


# --- malformed Sources frontmatter ------------------------------------------------------

def test_unreadable_sources_frontmatter_is_denied_not_silver(vault):
    bad = vault.root / "Sources" / "Broken.md"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text("---\ntier: bronze\nstatus: [unclosed\n---\n\nBody.\n", encoding="utf-8")
    allowed, reason, _ = source_tier(vault, "Sources/Broken.md")
    assert (allowed, reason) == (False, "frontmatter_unreadable")


def test_a_plain_accepted_source_is_still_silver(vault):
    ok = vault.root / "Sources" / "Plain.md"
    ok.parent.mkdir(parents=True, exist_ok=True)
    ok.write_text("---\ntype: source\n---\n\nBody.\n", encoding="utf-8")
    assert source_tier(vault, "Sources/Plain.md")[:2] == (True, "silver")
