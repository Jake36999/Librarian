"""Child WorkService process for patch/check/receipt/landing crash recovery tests."""
from __future__ import annotations

import difflib
import json
import os
import sys
import time
from pathlib import Path

from resource_librarian.model_invocation import InvocationRuntime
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
    def __init__(self, role: str, model: str, markers: Path):
        super().__init__(model=model, name="native-work-fault-test", base_url="https://example.invalid/v1")
        self.role, self.markers, self.calls = role, markers, 0

    def chat_cancellable(self, system, messages, tools, max_tokens=4096,
                         temperature=None, cancel=None):
        self.calls += 1
        _write(self.markers / f"provider-{self.role}-{self.calls}.json",
               {"role": self.role, "model": self.model})
        if self.role == "clerk":
            payload = json.loads(messages[0]["content"])
            path = "src/toy/calc.py"
            original = payload["files"][path]["text"]
            newline = "\r\n" if "\r\n" in original else "\n"
            updated = original.rstrip("\r\n") + newline + newline + "def triple(x):" + newline + "    return 3 * x" + newline
            patch = "diff --git a/" + path + " b/" + path + "\n" + "".join(difflib.unified_diff(
                original.splitlines(keepends=True), updated.splitlines(keepends=True),
                fromfile="a/" + path, tofile="b/" + path))
            answer = json.dumps({"bases": {path: payload["files"][path]["base_sha256"]},
                                "patch": patch})
        elif self.role == "oracle":
            answer = '{"accepted":true,"coverage_complete":true,"findings":[]}'
        elif self.role == "lead":
            answer = "Use the approved patch, declared checks and independent review."
        else:
            answer = "{}"
        reply = Reply(text=answer, model=self.model,
                      usage={"input_tokens": 100, "output_tokens": 100,
                             "estimated_cost_usd": 0.001})
        reply.effective_request = {"model": self.model, "max_tokens": max_tokens}
        return reply


def _crash_at(markers: Path, mode: str, **details) -> None:
    _write(markers / "boundary.json", {"pid": os.getpid(), "mode": mode, **details})
    while not (markers / "crash-now").exists():
        time.sleep(0.01)
    os._exit(97)


def main() -> int:
    vault = Vault(Path(sys.argv[1]).resolve())
    repository = Path(sys.argv[2]).resolve()
    ticket_id = sys.argv[3]
    markers = Path(sys.argv[4]).resolve()
    mode = sys.argv[5]
    markers.mkdir(parents=True, exist_ok=True)

    from resource_librarian.development import controller
    from resource_librarian import work_execution

    if mode == "patch":
        original = controller.patch_files
        def after_patch(reply, package, worktree):
            changes = original(reply, package, worktree)
            _crash_at(markers, mode, worktree=str(worktree), changed=sorted(changes))
        controller.patch_files = after_patch
    elif mode == "checks":
        original = controller.run_check
        def after_suite(check, *args, **kwargs):
            result = original(check, *args, **kwargs)
            if check["id"] == "suite":
                _crash_at(markers, mode, check=check["id"], exit_code=result.exit_code,
                          log_ref=str(result.log_ref))
            return result
        controller.run_check = after_suite
    elif mode == "receipt":
        original = controller._write_and_return
        def before_receipt(package, out_dir, completion, execution):
            if completion.get("artifact", {}).get("kind") == "commit":
                _crash_at(markers, mode, candidate=completion["artifact"]["ref"],
                          worktree=execution["worktree"], receipt=str(out_dir / "package.json"))
            return original(package, out_dir, completion, execution)
        controller._write_and_return = before_receipt
    elif mode == "landing":
        original = work_execution.land
        def after_landing(*args, **kwargs):
            result = original(*args, **kwargs)
            if result.get("outcome") == "landed":
                _crash_at(markers, mode, **result)
            return result
        work_execution.land = after_landing
    else:
        raise ValueError("unknown fault mode: " + mode)

    workers = {role: Worker(role, model, markers) for role, model in {
        "lead": "lead-test", "clerk": "worker-test", "oracle": "oracle-test",
        "repair": "doctor-test", "research_helper": "research-test"}.items()}
    ctx = Context(tier="curate", vault=vault,
                  extras={"caller_kind": "person", "invocation_runtime": InvocationRuntime(),
                          "work_route": lambda role, _context: {
                              "provider": workers[role],
                              "rate_card": {"input_per_1m": 1, "output_per_1m": 1},
                              "context_tokens": 100000, "output_tokens": 2048}})
    service = WorkService(vault, context_factory=lambda: ctx)
    ctx.extras["work_service"] = service
    _write(markers / "child-started.json", {"pid": os.getpid(), "mode": mode,
                                              "repository": str(repository),
                                              "ticket_id": ticket_id})
    service.recover()
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        if service.active():
            time.sleep(0.02)
            continue
        ticket = service.get(ticket_id)
        if ticket["status"] in {"completed", "failed", "blocked", "cancelled"}:
            _write(markers / "child-finished.json", {"status": ticket["status"],
                                                       "reason": ticket.get("reason", "")})
            return 0
        time.sleep(0.02)
    raise TimeoutError("child WorkService did not reach a terminal state")


if __name__ == "__main__":
    raise SystemExit(main())
