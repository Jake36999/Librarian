"""Tests for Phase 4 runtime and UX fixes: D1 #1, D1 #3, D16, D22, and EVI-117."""
from __future__ import annotations

import io
import json
import threading
import urllib.error
from pathlib import Path

from resource_librarian import clerk, providers, tools  # noqa: F401
from resource_librarian.app import App, build
from resource_librarian.keys import KeyStore
from resource_librarian.loop import Loop
from resource_librarian.providers import Reply, Scripted
from resource_librarian.registry import REGISTRY
from resource_librarian.vault import Vault


def test_loop_retries_empty_tool_free_final_reply_once(vault: Vault):
    # First reply is empty text with no tool calls; single retry returns grounded prose.
    seen_prompts: list[list[dict]] = []

    def answer(system, messages, tools_list):
        seen_prompts.append(list(messages))
        if len(seen_prompts) == 1:
            return Reply(text="   ", model="scripted")
        return Reply(text="Grounded single-retry answer.", model="scripted")

    loop = Loop(vault, Scripted(answer), tier="consult", extras={"caller_kind": "person"})
    turn = loop.send("What is in this library?")
    assert turn.reply == "Grounded single-retry answer."
    assert len(seen_prompts) == 2
    # Durable user transcript keeps only one user prompt and one assistant reply
    assert [m["role"] for m in loop.messages] == ["user", "assistant"]

    # Double-empty terminates cleanly without looping infinitely
    calls = 0

    def always_empty(system, messages, tools_list):
        nonlocal calls
        calls += 1
        return Reply(text="", model="scripted")

    loop2 = Loop(vault, Scripted(always_empty), tier="consult", extras={"caller_kind": "person"})
    turn2 = loop2.send("Hello?")
    assert turn2.reply == ""
    assert calls == 2


def test_clerk_retries_http_429_on_strict_schema_without_retrying_5xx_schema_rejection(monkeypatch):
    # Reset lazy class so PreparedClerkProvider builds cleanly inside test
    monkeypatch.setattr(clerk, "_PREPARED_PROVIDER", None)
    monkeypatch.setattr(providers, "TRANSIENT_RETRIES", (0.0, 0.0))

    class FakeResp:
        def __init__(self, payload: dict):
            self._data = json.dumps(payload).encode("utf-8")
            self.headers = {"x-request-id": "req-429-ok"}

        def read(self):
            return self._data

        def read1(self, n=-1):
            chunk, self._data = self._data[:n], self._data[n:]
            return chunk

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def http_err(code: int, detail: str):
        return urllib.error.HTTPError(
            "https://example.invalid/v1/chat/completions",
            code,
            detail,
            hdrs={},
            fp=io.BytesIO(detail.encode("utf-8")),
        )

    # Case A: HTTP 429 on strict json_schema attempt retries and succeeds on 2nd attempt
    bodies_seen: list[dict] = []

    def opener_429(req, timeout=120):
        body = json.loads(req.data.decode("utf-8"))
        bodies_seen.append(body)
        if len(bodies_seen) == 1:
            raise http_err(429, "rate limit")
        return FakeResp(
            {"model": "clerk-m", "choices": [{"message": {"content": json.dumps({"ok": True})}}]}
        )

    monkeypatch.setattr(providers.urllib.request, "urlopen", opener_429)
    ep = clerk.OpenAICompatible(base_url="https://example.invalid/v1", model="clerk-m")
    text, used_model = ep.complete(
        {
            "task": "test",
            "system": "sys",
            "user": "usr",
            "temperature": 0.0,
            "max_tokens": 128,
            "schema": {"type": "object", "properties": {"ok": {"type": "boolean"}}},
        }
    )
    assert used_model == "clerk-m"
    assert json.loads(text) == {"ok": True}
    assert len(bodies_seen) == 2
    assert "response_format" in bodies_seen[0]
    assert "response_format" in bodies_seen[1]

    # Case B: HTTP 500 rejecting response_format does NOT waste transport retries on 500,
    # and falls back to plain request cleanly.
    monkeypatch.setattr(providers, "TRANSIENT_RETRIES", (0.0, 0.0))
    schema_500_seen: list[dict] = []

    def opener_500_schema(req, timeout=120):
        body = json.loads(req.data.decode("utf-8"))
        schema_500_seen.append(body)
        if "response_format" in body:
            raise http_err(500, "invalid response_format json_schema")
        return FakeResp(
            {"model": "clerk-m", "choices": [{"message": {"content": json.dumps({"ok": True})}}]}
        )

    monkeypatch.setattr(providers.urllib.request, "urlopen", opener_500_schema)
    text2, _ = ep.complete(
        {
            "task": "test2",
            "system": "sys",
            "user": "usr",
            "temperature": 0.0,
            "max_tokens": 128,
            "schema": {"type": "object", "properties": {"ok": {"type": "boolean"}}},
        }
    )
    assert json.loads(text2) == {"ok": True}
    # Exactly 1 strict attempt + 1 plain fallback (no 5xx transport retries on the schema call)
    assert len(schema_500_seen) == 2


def test_list_files_card_documents_attached_roots():
    card = REGISTRY.get("list_files").card
    combined = f"{card.purpose} {card.use_when} {card.note}".lower()
    assert "attached" in combined or "root" in combined
    assert "path" in combined


def test_retry_chat_and_pending_mcp_permission_parity(vault: Vault, tmp_path: Path):
    replies = iter(
        [
            providers.ProviderError("transient failure"),
            Reply(text="Recovered answer.", model="scripted"),
        ]
    )
    events: list[dict] = []

    def next_reply(system, messages, tools_list):
        nxt = next(replies)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    app = App(
        vault,
        token="phase4-tok",
        keys=KeyStore(use_keyring=False),
        provider_for=lambda choice: Scripted(next_reply, name="scripted"),
        broker_timeout=2,
    )
    server = build(app)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        import urllib.request

        def post(path: str, payload: dict):
            req = urllib.request.Request(
                f"http://127.0.0.1:{server.server_address[1]}{path}",
                data=json.dumps(payload).encode("utf-8"),
                method="POST",
                headers={"X-Librarian-Token": "phase4-tok", "Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read().decode("utf-8"))

        status, _ = post(
            "/api/tiers",
            {"tiers": [{"provider": "deepinfra", "model": "scripted"}], "override": "test"},
        )
        assert status == 200
        app._loop()
        assert app.loop is not None
        orig_on_event = app.loop.on_event

        def tap(event: dict):
            events.append(event)
            orig_on_event(event)

        app.loop.on_event = tap

        # First send fails after appending the user prompt
        turn1 = app.loop.send("Retry this exact prompt")
        assert turn1.stopped == "provider_error"
        assert sum(1 for m in app.loop.messages if m["role"] == "user") == 1

        # D16: HTTP /api/chat with retry=True reuses trailing user message without duplication
        status, res = post("/api/chat", {"text": "Retry this exact prompt", "retry": True})
        assert status == 200 and res.get("accepted") is True
        import time

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not any(e.get("type") == "turn_done" for e in events):
            time.sleep(0.02)
        assert sum(1 for m in app.loop.messages if m["role"] == "user") == 1
        assert sum(1 for e in events if e.get("type") == "user") == 1
        assert any(e.get("type") == "turn_retry" for e in events)

        # EVI-117: pending MCP permission surfaces in App.state()["pending"]
        waiter = threading.Event()
        holder: dict = {}

        def ask_perm():
            try:
                holder["decision"] = app.mcp_call(
                    "write_note",
                    {"folder": "Notes", "name": "TestNote", "body": "hi"},
                    tier="contribute",
                )
            except Exception as exc:
                holder["err"] = exc
            finally:
                waiter.set()

        t = threading.Thread(target=ask_perm, daemon=True)
        t.start()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not app.state()["pending"]:
            time.sleep(0.02)
        pending = app.state()["pending"]
        assert len(pending) == 1
        app.broker.answer(pending[0]["id"], "deny")
        waiter.wait(timeout=2.0)
        assert app.state()["pending"] == []
    finally:
        server.shutdown()
        server.server_close()
        if app.mcp is not None:
            app.mcp.stop()
