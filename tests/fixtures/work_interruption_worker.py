"""Child Core held inside a native WorkService provider call for crash tests."""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from resource_librarian.app import App
from resource_librarian.keys import KeyStore
from resource_librarian.providers import OpenAICompatible, Reply
from resource_librarian.registry import Context
from resource_librarian.vault import Vault
from resource_librarian.work_service import WorkService


def _write(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        handle.write(json.dumps(value, sort_keys=True))
        handle.flush()
        os.fsync(handle.fileno())


class Worker(OpenAICompatible):
    def __init__(self, model: str, answer: str, entered: Path | None = None):
        super().__init__(model=model, name="work-crash-test", base_url="https://example.invalid/v1")
        self.answer, self.entered = answer, entered

    def chat_cancellable(self, system, messages, tools, max_tokens=4096,
                         temperature=None, cancel=None):
        if self.entered is not None:
            _write(self.entered, {"pid": os.getpid(), "model": self.model})
            while True:
                time.sleep(0.01)
        reply = Reply(text=self.answer, model=self.model,
                      usage={"input_tokens": 100, "output_tokens": 100,
                             "estimated_cost_usd": 0.001})
        reply.effective_request = {"model": self.model, "max_tokens": max_tokens}
        return reply


def _spec(mode: str = "uncertain") -> dict:
    row = {
        "objective": "Extract evidence",
        "owner": "person",
        "type": "research_extraction",
        "acceptance": ["a useful exact extract from every source"],
        "sources": [{"id": "a", "reason": "required evidence", "tool": "read_file",
                     "arguments": {"path": "evidence.txt"}}],
        "budget": {"usd": 1, "seconds": 60, "calls": 10, "output_tokens": 1024},
    }
    if mode == "after-finding":
        row.update(type="research_synthesis", execution_path="helpers",
                   tasks=[{"id": "helper-1", "question": "Synthesize the required evidence.",
                           "source_ids": ["a"]}])
    return row


def main() -> int:
    root, markers = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve()
    markers.mkdir(parents=True, exist_ok=True)
    mode = os.environ.get("WORK_INTERRUPTION_MODE", "uncertain")
    gate = markers / ("finding-ready.json" if mode == "after-finding" else "research-helper-entered.json")
    helper_answer = (("A supported observation with its locator. " * 140)
                     + "LATE_HELPER_RESULT_AFTER_4000_CHARACTER_PREVIEW")
    research_answer = (helper_answer if mode == "after-finding" else json.dumps({
        "extracts": [{"source_id": "a", "quote": "Evidence is useful.",
                      "locator": "line 1", "use": "supports finding"}],
        "findings": ["supported"], "counterevidence": [], "gaps": []
    }))
    workers = {
        "lead": Worker("lead-test", "Plan: extract the source and verify it."),
        "research_helper": Worker("research-test", research_answer,
                                  entered=None if mode == "after-finding" else gate),
        "oracle": Worker("oracle-test", '{"accepted":true,"coverage_complete":true,"findings":[]}'),
        "repair": Worker("doctor-test", "{}"),
    }

    def work_route(_app, role, context, choice=None):
        return {"provider": workers[role], "rate_card": {"input_per_1m": 1, "output_per_1m": 1},
                "context_tokens": 100000, "output_tokens": 1024}

    App._work_route = work_route
    vault = Vault(root)
    app = App(vault, token="work-interruption-test-token", coordinate=True,
              keys=KeyStore(use_keyring=False), broker_timeout=5)
    if mode == "after-finding":
        original_note = WorkService.note
        def stop_after_durable_finding(service, ticket_id, event, **kwargs):
            result = original_note(service, ticket_id, event, **kwargs)
            if event.get("type") == "finding_ready" and event.get("origin") == "helper":
                _write(gate, {"pid": os.getpid(), "ticket_id": ticket_id,
                              "reference": event.get("reference"), "complete": event.get("complete")})
                while not (markers / "crash-now").exists():
                    time.sleep(0.01)
                os._exit(97)
            return result
        WorkService.note = stop_after_durable_finding
    service = app._work_service()
    ctx = Context(tier="curate", vault=vault,
                  extras={**app._extras(), "caller_kind": "person"})
    ticket = service.create(ctx, _spec(mode), "process-interruption-create")
    service.prepare(ctx, ticket["id"], ticket["version"], "process-interruption-prepare")
    planning = service._threads[ticket["id"]]
    planning.join(20)
    if planning.is_alive():
        raise TimeoutError("planning worker did not finish before the interruption scenario")
    prepared = service.get(ticket["id"])
    if prepared["status"] != "awaiting_approval":
        raise RuntimeError(f"scratch work did not reach approval: {prepared['status']} {prepared['reason']}")
    approved = service.approve(ctx, ticket["id"], prepared["version"],
                              prepared["proposal"]["sha256"], "process-interruption-approve")
    _write(markers / "ready.json", {"pid": os.getpid(), "ticket_id": ticket["id"],
                                     "approved_version": approved["version"]})
    deadline = time.monotonic() + 30
    while not gate.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    if not gate.exists():
        raise TimeoutError("research helper did not enter its reserved provider attempt")
    while not (markers / "crash-now").exists():
        time.sleep(0.01)
    os._exit(97)


if __name__ == "__main__":
    raise SystemExit(main())
