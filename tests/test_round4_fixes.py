"""Behavioral integration tests for Round 4 fixes.

Replaces the earlier tautological unit tests (Python-only JSON slicing and
``inspect.getsource`` text grepping) with real ``App`` and loopback HTTP tests.
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from resource_librarian import providers
from resource_librarian.app import ApiError, App, ProviderEndpoint, build
from resource_librarian.keys import KeyStore
from resource_librarian.loop import Loop
from resource_librarian.providers import Reply
from resource_librarian.registry import Context
from resource_librarian.session import SessionStore


class _HttpClient:
    def __init__(self, server, token: str):
        self.base = f"http://127.0.0.1:{server.server_address[1]}"
        self.token = token
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(self, method: str, path: str, body: dict | None = None):
        headers = {"Content-Type": "application/json", "X-Librarian-Token": self.token}
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with self._opener.open(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")

    def get(self, path: str):
        return self.request("GET", path)

    def post(self, path: str, body: dict):
        return self.request("POST", path, body)


@pytest.fixture
def served_app(vault, tmp_path, monkeypatch):
    monkeypatch.setenv("LIBRARIAN_CONFIG_DIR", str(tmp_path / "config"))
    for env_key in ("OPENAI_API_KEY", "DEEPINFRA_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(env_key, raising=False)
    scripted = providers.Scripted(lambda s, m, t: Reply(text="ok"))
    app = App(vault, token="round4-token", keys=KeyStore(use_keyring=False),
              provider_for=lambda choice: scripted, broker_timeout=5, host_managed=False)
    server = build(app)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield app, _HttpClient(server, "round4-token")
    server.shutdown()


@pytest.mark.skipif(not (Path(__file__).resolve().parents[1] / ".git").exists(), reason="needs a Git checkout")
def test_api_state_includes_code_stamp(served_app):
    app, client = served_app
    status, body = client.get("/api/state")
    assert status == 200
    stamp = body.get("code")
    assert isinstance(stamp, dict)
    expected_commit = subprocess.check_output(
        ["git", "rev-parse", "--short", "HEAD"],
        cwd=str(Path(__file__).resolve().parents[1]),
        text=True,
    ).strip()
    assert stamp["commit"] == expected_commit
    assert Path(stamp["module"]).name == "app.py"
    assert stamp["source_tree"] == "src"
    # Second call uses cached stamp identically
    assert app._code_stamp() == stamp


def test_conversation_rewind_http_and_memory_sync(served_app):
    app, client = served_app
    conv_path = app.vault.librarian / "conversation.json"
    initial = [
        {"role": "user", "text": "First question"},
        {"role": "assistant", "text": "First answer"},
        {"role": "user", "text": "Second question"},
        {"role": "assistant", "text": "Second answer"},
    ]
    conv_path.write_text(json.dumps(initial), encoding="utf-8")

    # Populate the live in-memory Loop for the no-session conversation
    scripted = providers.Scripted(lambda s, m, t: Reply(text="ok"))
    loop = Loop(Context(tier="contribute", vault=app.vault, extras=app._extras()), scripted)
    loop.restore(initial)
    app.loop = loop
    assert len(loop.messages) == 4

    # Invalid types (bool, str) and out-of-bounds indices return 400
    assert client.post("/api/conversation/rewind", {"to_index": True})[0] == 400
    assert client.post("/api/conversation/rewind", {"to_index": "1"})[0] == 400
    assert client.post("/api/conversation/rewind", {"to_index": -1})[0] == 400
    assert client.post("/api/conversation/rewind", {"to_index": 4})[0] == 400

    # Active streaming turn refuses 409
    app.busy = True
    try:
        assert client.post("/api/conversation/rewind", {"to_index": 1})[0] == 409
    finally:
        app.busy = False

    # Valid rewind keeps 0..to_index inclusive (matching rewind_session)
    status, out = client.post("/api/conversation/rewind", {"to_index": 1})
    assert status == 200, out
    assert out["rewound_to"] == 1
    assert out["min_rewind_index"] == 0
    assert [m["text"] for m in out["messages"]] == ["First question", "First answer"]

    # Both disk conversation.json AND live in-memory loop.messages are truncated
    disk_rows = json.loads(conv_path.read_text(encoding="utf-8"))
    assert [m["text"] for m in disk_rows] == ["First question", "First answer"]
    assert [m["content"] for m in loop.messages] == ["First question", "First answer"]


def test_in_session_rewind_and_branch_smoke(served_app):
    app, _ = served_app
    opened = app.person_call("open_session", {"purpose": "explore", "question": "Test thread"})
    assert "error" not in opened, opened
    sid = opened["opened"]
    store = SessionStore(app.vault)
    store.append(sid, {"type": "message", "role": "user", "text": "msg 0"})
    store.append(sid, {"type": "message", "role": "assistant", "text": "msg 1"})
    store.append(sid, {"type": "message", "role": "user", "text": "msg 2"})

    branched = app.person_call("branch_session", {"to_index": 1}, session=sid)
    assert "error" not in branched, branched
    assert len(store.load(branched["branched"]).messages) == 2

    rewound = app.person_call("rewind_session", {"to_index": 0}, session=sid)
    assert "error" not in rewound, rewound
    assert [m["text"] for m in rewound["messages"]] == ["msg 0"]
    assert [m["text"] for m in store.load(sid).messages] == ["msg 0"]


def test_person_triggered_qualification_bypass_matrix(served_app):
    app, _ = served_app
    route = {"host_id": "deepinfra", "provider": "deepinfra", "model": "google/gemma-4-26B-A4B-it"}
    scripted = providers.Scripted(lambda s, m, t: Reply(text="ok"))
    endpoint = ProviderEndpoint(scripted, role="clerk")

    person_ctx = Context(tier="curate", vault=app.vault, extras={"caller_kind": "person"})
    agent_via_person_ctx = Context(
        tier="curate", vault=app.vault,
        extras={"caller_kind": "person", "actor": {"kind": "agent", "name": "external"}},
    )
    batch_ctx = Context(tier="contribute", vault=app.vault, extras={})

    # 1. Person-triggered clerk & scribe proceed with experimental route and log event
    for role in ("clerk", "scribe"):
        profile = app.profiles.get(role)
        before_seq = app.hub.last()
        app._background_profile_guard(profile, endpoint, fallback_route=route, context=person_ctx)
        events = app.hub.since(before_seq)
        matched = [e for e in events if e.get("type") == "qualification_experimental_used" and e.get("role") == role]
        assert matched, f"expected qualification_experimental_used event for {role}"
        assert matched[-1]["note"] == f"person used experimental {role} route"

    # Call log captured the experimental usage record
    call_log_path = app.call_log.today_path()
    assert call_log_path.is_file()
    log_text = call_log_path.read_text(encoding="utf-8")
    assert "qualification_experimental_used" in log_text

    # 2. Agent-actor, batch (no person caller), and None context remain blocked (409)
    clerk_profile = app.profiles.get("clerk")
    for blocked_ctx in (agent_via_person_ctx, batch_ctx, None):
        with pytest.raises(ApiError) as exc_info:
            app._background_profile_guard(clerk_profile, endpoint, fallback_route=route, context=blocked_ctx)
        assert exc_info.value.status == 409

    # 3. Oracle and Lead stay strictly enforced even when person-triggered (409)
    for strict_role in ("oracle", "lead"):
        strict_profile = app.profiles.get(strict_role)
        with pytest.raises(ApiError) as exc_info:
            app._background_profile_guard(strict_profile, endpoint, fallback_route=route, context=person_ctx)
        assert exc_info.value.status == 409


def test_host_stop_non_host_managed_behavioural(served_app):
    app, _ = served_app
    assert app.host_managed is False

    # Active work blocks without force=True (409)
    app.busy = True
    try:
        with pytest.raises(ApiError) as exc_info:
            app.request_host_stop(force=False)
        assert exc_info.value.status == 409
    finally:
        app.busy = False

    # Non-host-managed stop publishes host_stop_requested and does NOT crash a daemon thread
    before_seq = app.hub.last()
    out = app.request_host_stop(force=False)
    assert out["stopping"] is True
    assert out["host_managed"] is False
    events = [e for e in app.hub.since(before_seq) if e.get("type") == "host_stop_requested"]
    assert events and events[-1]["host_managed"] is False
    # Verify no stray librarian-host-stop daemon thread was spawned by App.request_host_stop
    time.sleep(0.05)
    assert not any(t.name == "librarian-host-stop" and t.is_alive() for t in threading.enumerate())


def test_cancellable_https_handler_python313_without_check_hostname():
    import threading as _th
    import urllib.request
    from resource_librarian.providers import _CancellationHandle, _CancellableHTTPSHandler

    handle = _CancellationHandle(_th.Event())
    handler = _CancellableHTTPSHandler(handle)
    if hasattr(handler, "_check_hostname"):
        delattr(handler, "_check_hostname")
    assert not hasattr(handler, "_check_hostname")
    seen: list[tuple[object, dict]] = []

    def fake_do_open(factory, req, **kwargs):
        seen.append((factory, kwargs))
        return "ok-response"

    handler.do_open = fake_do_open  # type: ignore[method-assign]
    req = urllib.request.Request("https://example.com/v1/chat/completions")
    assert handler.https_open(req) == "ok-response"
    assert len(seen) == 1
    assert "context" in seen[0][1]
    assert "check_hostname" not in seen[0][1]


def test_chat_reset_clears_conversation_file_without_loop(served_app):
    app, _ = served_app
    conv_path = app.vault.librarian / "conversation.json"
    conv_path.write_text('[{"role": "user", "text": "stale message"}]', encoding="utf-8")
    assert app.loop is None
    res = app.reset()
    assert res == {"reset": True}
    assert not conv_path.exists()


def test_index_service_refresh_commits_mtime_only_touch_before_checkpoint(vault):
    from resource_librarian.index import IndexService

    note = vault.root / "Notes" / "Touched.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("# Touched\n\nUnchanged body.\n", encoding="utf-8")

    svc = IndexService(vault)
    try:
        svc.refresh(rebuild=True)
        stat = note.stat()
        os.utime(note, ns=(stat.st_atime_ns + 10_000_000, stat.st_mtime_ns + 10_000_000))
        report = svc.refresh()
        assert report.upserted == []
        assert not svc.run(lambda idx: idx.conn.in_transaction)
        ckpt = svc.checkpoint()
        assert ckpt["complete"] is True
    finally:
        svc.close()
