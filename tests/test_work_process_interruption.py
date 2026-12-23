"""Real-process recovery checks for native WorkService ticket execution."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from resource_librarian.app import App
from resource_librarian.keys import KeyStore
from resource_librarian.providers import OpenAICompatible, Reply
from resource_librarian.vault import Vault


pytestmark = pytest.mark.skipif(os.name != "nt", reason="native-work process fixture is Windows-only")


def _wait_json(path: Path, process: subprocess.Popen, log: Path,
               timeout: float = 30) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, PermissionError, json.JSONDecodeError):
            row = None
        if isinstance(row, dict):
            return row
        if process.poll() is not None:
            detail = log.read_text(encoding="utf-8", errors="replace")[-3000:]
            raise AssertionError(f"work interruption child exited {process.returncode}: {detail}")
        time.sleep(0.02)
    detail = log.read_text(encoding="utf-8", errors="replace")[-3000:]
    raise AssertionError(f"timed out waiting for {path.name}: {detail}")


class RecoveryWorker(OpenAICompatible):
    def __init__(self, model: str, called: Path):
        super().__init__(model=model, name="work-recovery-test", base_url="https://example.invalid/v1")
        self.called = called

    def chat_cancellable(self, system, messages, tools, max_tokens=4096,
                         temperature=None, cancel=None):
        self.called.write_text(json.dumps({"model": self.model}), encoding="utf-8")
        reply = Reply(text="{}", model=self.model,
                      usage={"input_tokens": 100, "output_tokens": 100,
                             "estimated_cost_usd": 0.001})
        reply.effective_request = {"model": self.model, "max_tokens": max_tokens}
        return reply


def test_core_restart_blocks_uncertain_native_work_without_redispatch(vault, tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    markers = tmp_path / "work-markers"
    markers.mkdir()
    (vault.root / "evidence.txt").write_text("Evidence is useful.\n", encoding="utf-8")
    log = tmp_path / "work-interruption-child.log"
    config = tmp_path / "child-config"
    environment = dict(os.environ)
    environment["LIBRARIAN_CONFIG_DIR"] = str(config)
    python_paths = [str(root / "src"), *(path for path in sys.path if path)]
    environment["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(python_paths))
    command = [getattr(sys, "_base_executable", sys.executable),
               str(root / "tests" / "fixtures" / "work_interruption_worker.py"),
               str(vault.root), str(markers)]
    output = log.open("w", encoding="utf-8", newline="")
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=output,
                               stderr=subprocess.STDOUT, cwd=root, env=environment,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        ready = _wait_json(markers / "ready.json", process, log)
        entered = _wait_json(markers / "research-helper-entered.json", process, log)
        assert entered["pid"] == ready["pid"] == process.pid
        (markers / "crash-now").write_bytes(b"crash\n")
        assert process.wait(timeout=5) == 97
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        output.close()

    retry_marker = markers / "recovery-provider-called.json"
    recovery_workers = {
        role: RecoveryWorker(model, retry_marker)
        for role, model in {"lead": "lead-test", "research_helper": "research-test",
                            "oracle": "oracle-test", "repair": "doctor-test"}.items()
    }

    def work_route(_app, role, context, choice=None):
        return {"provider": recovery_workers[role],
                "rate_card": {"input_per_1m": 1, "output_per_1m": 1},
                "context_tokens": 100000, "output_tokens": 1024}

    monkeypatch.setattr(App, "_work_route", work_route)
    successor = App(vault, coordinate=True, takeover=True,
                    keys=KeyStore(use_keyring=False), broker_timeout=5)
    try:
        service = successor._work_service()
        deadline = time.monotonic() + 10
        recovered = service.get(ready["ticket_id"])
        while recovered["status"] != "blocked" and time.monotonic() < deadline:
            time.sleep(0.02)
            recovered = service.get(ready["ticket_id"])
        assert recovered["status"] == "blocked", recovered
        assert "uncertain attempts" in recovered["reason"]
        assert recovered["usage"]["calls"] == 2  # one plan call and one reserved worker call
        worker_attempts = [attempt for attempt in recovered["attempts"]
                           if attempt["role"] == "research_helper"]
        assert len(worker_attempts) == 1
        assert worker_attempts[0]["status"] in {"reserved", "uncertain"}
        assert recovered["usage"]["reserved_usd"] == pytest.approx(
            worker_attempts[0]["reservation_usd"])
        time.sleep(0.1)
        assert not retry_marker.exists()
        assert service.active() == []
    finally:
        assert successor.close_runtime() is True



def test_core_restart_after_durable_helper_finding_resumes_before_synthesis(vault, tmp_path, monkeypatch):
    from resource_librarian.work_service import WorkService

    marker = "LATE_HELPER_RESULT_AFTER_4000_CHARACTER_PREVIEW"
    (vault.root / "evidence.txt").write_text("Evidence is useful.\n", encoding="utf-8")
    markers = tmp_path / "after-finding-markers"
    markers.mkdir()
    log = tmp_path / "after-finding-child.log"
    config = tmp_path / "after-finding-child-config"
    environment = dict(os.environ)
    environment["LIBRARIAN_CONFIG_DIR"] = str(config)
    environment["WORK_INTERRUPTION_MODE"] = "after-finding"
    root = Path(__file__).resolve().parents[1]
    python_paths = [str(root / "src"), *(path for path in sys.path if path)]
    environment["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(python_paths))
    command = [getattr(sys, "_base_executable", sys.executable),
               str(root / "tests" / "fixtures" / "work_interruption_worker.py"),
               str(vault.root), str(markers)]
    output = log.open("w", encoding="utf-8", newline="")
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=output,
                               stderr=subprocess.STDOUT, cwd=root, env=environment,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        ready = _wait_json(markers / "ready.json", process, log)
        finding = _wait_json(markers / "finding-ready.json", process, log)
        assert ready["ticket_id"] == finding["ticket_id"]
        assert process.poll() is None  # The child is fenced immediately after the durable finding event.
        first = WorkService(vault)
        rows = first.ledger.events(ready["ticket_id"], after=0)["events"]
        events = [event for row in rows for event in row["events"]
                  if event.get("type") == "finding_ready" and event.get("origin") == "helper"]
        assert len(events) == 1 and events[0]["reference"] == finding["reference"]
        first_answer = first.artifacts.get(events[0]["reference"])["answer"]
        assert first_answer.index(marker) > 4000
        (markers / "crash-now").write_bytes(b"crash after durable helper result\n")
        assert process.wait(timeout=5) == 97
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        output.close()

    class RecoveryWorker(OpenAICompatible):
        def __init__(self, model, role):
            super().__init__(model=model, name="work-recovery-test", base_url="https://example.invalid/v1")
            self.role = role
            self.calls = []
        def chat_cancellable(self, system, messages, tools, max_tokens=4096,
                             temperature=None, cancel=None):
            prompt = json.dumps(messages, ensure_ascii=False)
            self.calls.append({"system": system, "prompt": prompt})
            if self.role == "research_helper":
                if "Complete the assigned read-only task." in system:
                    text = json.dumps({
                        "synthesis": ("Integrated durable evidence: " + marker
                                      if marker in prompt else "durable late finding missing"),
                        "extracts": [{"source_id": "a", "quote": "Evidence is useful.",
                                      "locator": "line 1", "use": "supports synthesis"}],
                        "findings": ([marker] if marker in prompt else []),
                        "counterevidence": [], "gaps": [],
                    })
                else:
                    text = ("A supported observation with its locator. " * 140) + marker
            elif self.role == "oracle":
                text = '{"accepted":true,"coverage_complete":true,"findings":[]}'
            else:
                text = "{}"
            reply = Reply(text=text, model=self.model,
                          usage={"input_tokens": 100, "output_tokens": 100,
                                 "estimated_cost_usd": 0.001})
            reply.effective_request = {"model": self.model, "max_tokens": max_tokens}
            return reply

    recovery_workers = {role: RecoveryWorker(model, role) for role, model in {
        "lead": "lead-test", "research_helper": "research-test",
        "oracle": "oracle-test", "repair": "doctor-test"}.items()}
    def work_route(_app, role, context, choice=None):
        return {"provider": recovery_workers[role],
                "rate_card": {"input_per_1m": 1, "output_per_1m": 1},
                "context_tokens": 100000, "output_tokens": 1024}
    monkeypatch.setattr(App, "_work_route", work_route)
    successor = App(vault, coordinate=True, takeover=True,
                    keys=KeyStore(use_keyring=False), broker_timeout=5)
    try:
        service = successor._work_service()
        deadline = time.monotonic() + 15
        recovered = service.get(ready["ticket_id"])
        while recovered["status"] not in {"completed", "blocked", "failed", "cancelled"} \
                and time.monotonic() < deadline:
            time.sleep(0.02)
            recovered = service.get(ready["ticket_id"])
        assert recovered["status"] == "completed", recovered["reason"]
        result = service.artifacts.get(recovered["result"])
        assert result["synthesis"] == "Integrated durable evidence: " + marker
        final_events = service.ledger.events(ready["ticket_id"], after=0)["events"]
        findings = [event for row in final_events for event in row["events"]
                    if event.get("type") == "finding_ready" and event.get("origin") == "helper"]
        assert len(findings) == 1
        assert service.artifacts.get(findings[0]["reference"])["answer"].index(marker) > 4000
        assert len(recovery_workers["research_helper"].calls) == 1  # synthesis only; helper reply reused
        assert service.get(ready["ticket_id"])["usage"]["calls"] == 4
        assert service.active() == []
    finally:
        assert successor.close_runtime() is True
