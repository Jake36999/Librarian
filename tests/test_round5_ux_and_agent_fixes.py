"""Behavioral tests for Round 5 UX, workflow, permission copy, and agent truthfulness fixes."""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from resource_librarian import broker as broker_mod
from resource_librarian import providers, workflows
from resource_librarian.app import App, build
from resource_librarian.folder_service import FolderService
from resource_librarian.graph_evidence import geo_outage_note
from resource_librarian.keys import KeyStore
from resource_librarian.loop import Loop
from resource_librarian.providers import Reply, ToolCall
from resource_librarian.registry import REGISTRY, Context


def test_clear_enrichment_backlog_declares_outputs(vault) -> None:
    lib = workflows.Library(vault)
    defn = lib.get("clear-enrichment-backlog")
    report = workflows.validate(defn, lib)
    assert report["valid"] is True, report
    outputs = defn.data.get("outputs") or {}
    assert "captured" in outputs
    assert "still_waiting" in outputs


def test_broker_action_label_for_folder_survey_preserves_write_effect() -> None:
    req = broker_mod.Request(
        id="r1",
        tool="folder_survey",
        effect="write",
        summary={"path": "E:/Data"},
        session="s1",
        created=time.monotonic(),
    )
    pub = req.public()
    assert pub["effect"] == "write"
    assert "action_label" in pub
    assert "read-only on your folder" in pub["action_label"]

    plain = broker_mod.Request(
        id="r2",
        tool="write_note",
        effect="write",
        summary={"path": "Notes/a.md"},
        session="s1",
        created=time.monotonic(),
    )
    assert "action_label" not in plain.public()


def test_plan_mode_write_returns_plain_permission_denied_before_bundle_refusal(vault) -> None:
    b = broker_mod.Broker(mode="plan")
    ctx = Context(
        tier="contribute",
        vault=vault,
        extras={
            "broker": b,
            "enforce_active_bundle": True,
            "active_bundle": frozenset({"search", "get_note"}),
        },
    )
    out = REGISTRY.call(
        "write_note",
        {"path": "Notes/test.md", "body": "hello"},
        ctx,
    )
    assert out.get("refused") == "PERMISSION_DENIED"
    assert "Plan mode is read-only" in str(out.get("detail") or "")


def test_loop_turn_denials_persist_across_subsequent_read_steps(vault) -> None:
    b = broker_mod.Broker(mode="plan")  # deterministically denies folder_survey with PERMISSION_DENIED
    seen_prompts: list[str] = []
    step = {"n": 0}

    def scripted_fn(system, messages, tools):
        seen_prompts.append(system)
        step["n"] += 1
        if step["n"] == 1:
            return Reply(
                text="",
                tool_calls=[ToolCall(id="c1", name="folder_survey", arguments={"path": "Z:/denied-folder"})],
            )
        if step["n"] == 2:
            return Reply(
                text="",
                tool_calls=[ToolCall(id="c2", name="folder_overview", arguments={})],
            )
        return Reply(text="I did not survey Z:/denied-folder because it was denied.", tool_calls=[])

    loop = Loop(vault, providers.Scripted(scripted_fn), tier="contribute", extras={"broker": b})
    turn = loop.send("Please survey Z:/denied-folder")
    assert turn.reply
    assert len(seen_prompts) == 3
    # Step 2 sees the denial immediately; Step 3 STILL sees the denial even after folder_overview succeeded!
    assert "Z:/denied-folder" in seen_prompts[1]
    assert "Denied or refused calls earlier in this turn" in seen_prompts[2]
    assert "Z:/denied-folder" in seen_prompts[2]
    assert loop.refused_last_step is False

    # A new turn clears previous turn denials
    loop.send("Next question")
    assert "Z:/denied-folder" not in seen_prompts[-1]


def test_geo_outage_note_in_volatile_state_when_configured_and_failed(vault) -> None:

    class DisabledGeo:
        def status(self):
            return {"state": "disabled"}

    assert geo_outage_note(vault, DisabledGeo()) == ""

    class FailedGeo:
        def status(self):
            return {"state": "failed", "error": "GEOGRAPHER_START_FAILED: FileNotFoundError"}

    note = geo_outage_note(vault, FailedGeo())
    assert "GEOGRAPHER_START_FAILED: FileNotFoundError" in note
    assert "disclose this outage plainly" in note

    scripted = providers.Scripted(lambda s, m, t: Reply(text="ok"))
    loop = Loop(vault, scripted, tier="contribute", extras={"geographer": FailedGeo()})
    volatile = loop.volatile_state()
    assert "GEOGRAPHER_START_FAILED: FileNotFoundError" in volatile


def test_folder_service_nonexistent_path_returns_clean_folder_reference(vault, tmp_path: Path) -> None:
    missing = str(tmp_path / "does-not-exist-999")
    svc = FolderService(vault)
    with pytest.raises(ValueError) as exc_info:
        svc.survey(missing)
    msg = str(exc_info.value)
    assert msg.startswith("FOLDER_REFERENCE:")
    assert "[WinError 2]" not in msg


def test_folder_review_cli_missing_executable_raises_geographer_unavailable(tmp_path: Path) -> None:
    from resource_librarian.folder_review import cli
    cfg = {
        "enabled": True,
        "wheel_version": "0.2.0",
        "command": [str(tmp_path / "missing-geographer.exe")],
    }
    with pytest.raises(ValueError, match="GEOGRAPHER_UNAVAILABLE") as exc_info:
        cli(cfg, ["init-workspace"], {})
    assert "[WinError 2]" not in str(exc_info.value)


def test_api_folders_check_endpoint_auth_and_results(vault, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("LIBRARIAN_CONFIG_DIR", str(tmp_path / "config"))
    scripted = providers.Scripted(lambda s, m, t: Reply(text="ok"))
    app = App(vault, token="round5-token", keys=KeyStore(use_keyring=False),
              provider_for=lambda choice: scripted, broker_timeout=5, host_managed=False)
    server = build(app)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        # Missing token must be rejected
        req_unauth = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/folders/check",
            data=json.dumps({"path": str(tmp_path)}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as unauth_err:
            opener.open(req_unauth, timeout=5)
        assert unauth_err.value.code in (401, 403)

        # Authenticated existing directory
        req_ok = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/folders/check",
            data=json.dumps({"path": str(tmp_path)}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Librarian-Token": "round5-token"},
            method="POST",
        )
        with opener.open(req_ok, timeout=5) as resp:
            data_ok = json.loads(resp.read().decode("utf-8"))
        assert data_ok == {"exists": True, "is_dir": True}

        # Authenticated nonexistent directory
        req_missing = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/folders/check",
            data=json.dumps({"path": str(tmp_path / "no-such-dir-xyz")}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Librarian-Token": "round5-token"},
            method="POST",
        )
        with opener.open(req_missing, timeout=5) as resp:
            data_missing = json.loads(resp.read().decode("utf-8"))
        assert data_missing == {"exists": False, "is_dir": False}
    finally:
        server.shutdown()
