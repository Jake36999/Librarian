"""DELEG-06: the controller applies, checks and repairs; the worker only proposes."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from resource_librarian.development import controller
from resource_librarian.development import package as check_work_package
from resource_librarian.vault import Vault

VENV_PYTHON = Path(sys.executable)
CALC = "def double(x):\n    return x + x\n"
GOOD = ("<<<FILE src/toy/calc.py>>>\ndef double(x):\n    return x + x\n\n\n"
        "def triple(x):\n    return 3 * x\n<<<END FILE>>>")
WRONG = ("<<<FILE src/toy/calc.py>>>\ndef double(x):\n    return x + x\n\n\n"
         "def triple(x):\n    return 2 * x\n<<<END FILE>>>")


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "core.autocrlf=false",
                           "-c", "user.email=t@example.invalid", "-c", "user.name=t", *args],
                          capture_output=True, check=True, text=True).stdout


def write(root: Path, path: str, text: str) -> None:
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")


def committed(repo: Path, path: str) -> str:
    data = subprocess.run(["git", "-C", str(repo), "show", f"HEAD:{path}"],
                          capture_output=True, check=True).stdout
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def toy(tmp_path):
    """A tiny repository whose goldens are committed in the base, as the contract requires."""
    repo = tmp_path / "toy"
    repo.mkdir()
    git(repo, "init", "-q")
    write(repo, "pyproject.toml", "[project]\nname = \"toy\"\nversion = \"0\"\n")
    write(repo, "src/toy/__init__.py", "")
    write(repo, "src/toy/calc.py", CALC)
    write(repo, "tests/test_calc.py",
          "from toy.calc import triple\n\n\ndef test_triple():\n    assert triple(3) == 9\n")
    write(repo, "tests/test_existing.py",
          "from toy.calc import double\n\n\ndef test_double():\n    assert double(4) == 8\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "base with goldens")
    return repo


def package(repo: Path, tmp_path: Path, **admission) -> Path:
    python = subprocess.run([str(VENV_PYTHON), "-c",
                             "import platform; print(platform.python_version())"],
                            capture_output=True, text=True, check=True).stdout.strip()
    venv = ".venv/Scripts/python.exe"
    wp = {"schema_version": 1, "admission": {
        "package_id": "TOY-1-wp1", "task_id": "TOY-1",
        "objective": "Add triple(x) to toy.calc without changing double.",
        "class": "implementation", "base_revision": git(repo, "rev-parse", "HEAD").strip(),
        "write_targets": ["src/toy/calc.py"],
        "read_targets": ["tests/test_calc.py", "tests/test_existing.py"],
        "forbidden_targets": ["tests/"],
        "protected_targets": [{"path": p, "sha256": committed(repo, p)}
                              for p in ("tests/test_calc.py", "tests/test_existing.py")],
        "preserve": ["double keeps its behaviour"],
        "checks": [
            {"id": "oracle", "command": f"{venv} -m pytest tests/test_calc.py -q -p no:cacheprovider",
             "kind": "oracle", "expected_before": "fail", "covers": ["P1"]},
            {"id": "existing", "command": f"{venv} -m pytest tests/test_existing.py -q -p no:cacheprovider",
             "kind": "regression", "expected_before": "pass", "covers": ["P2"]},
            {"id": "suite", "command": f"{venv} -m pytest tests -q -p no:cacheprovider",
             "kind": "suite", "expected_before": "pass", "covers": ["P2"]}],
        "acceptance_predicates": [
            {"id": "P1", "kind": "behaviour", "text": "triple(3) == 9"},
            {"id": "P2", "kind": "integrates", "text": "existing tests still pass"}],
        "environment": {"python": python, "venv": ".venv",
                        "dependency_sha256": committed(repo, "pyproject.toml")},
        "owner_host_gate": False,
        "roles": {"drafter_model": "deepseek-ai/DeepSeek-V4-Pro",
                  "reviewer_model": "anthropic/claude", "merge_owner": "owner"},
        "budget": {"pool": "claude", "task_usd": 0.2, "max_calls": 3,
                   "max_repair_rounds": 2, "wall_clock_s": 600},
        "stop_conditions": ["a protected test would need to change"],
        "documentation_consequence": "none"}}
    wp["admission"].update(admission)
    path = tmp_path / "package.json"
    path.write_text(json.dumps(wp), encoding="utf-8")
    return path


class FakeWorker:
    """Replies in order; records what the controller sent."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, instruction, files, worktree, parent_run, round_no):
        self.calls.append({"instruction": instruction, "files": files, "worktree": worktree,
                           "parent_run": parent_run, "round": round_no})
        reply = self.replies.pop(0)
        if isinstance(reply, controller.WorkerResult):
            return reply
        return controller.WorkerResult(f"run-{round_no}", reply, 0, "")


def test_packaged_controller_accepts_hash_verified_patch(toy, tmp_path):
    import difflib
    from resource_librarian.development import controller as native
    path = package(toy, tmp_path)
    value = json.loads(path.read_text(encoding="utf-8"))
    value.update(schema_version=2, context_artifact="work:" + "a" * 64, output_mode="patch_v1")
    path.write_text(json.dumps(value), encoding="utf-8")
    before = CALC
    after = CALC + "\n\ndef triple(x):\n    return 3 * x\n"
    patch = "diff --git a/src/toy/calc.py b/src/toy/calc.py\n" + "".join(difflib.unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True),
        fromfile="a/src/toy/calc.py", tofile="b/src/toy/calc.py"))
    def worker(*args):
        return native.WorkerResult("core-attempt", json.dumps({
            "bases": {"src/toy/calc.py": hashlib.sha256((args[2] / "src/toy/calc.py").read_bytes()).hexdigest()},
            "patch": patch}), 0, "")
    brief = tmp_path / "brief.txt"
    brief.write_text("Add triple")
    result = native.run_package(path, brief, worker=worker, repository=toy,
                                venv_python=VENV_PYTHON, out_dir=tmp_path / "native-run",
                                max_reply_tokens=1, output_mode="patch_v1")
    assert result["completion"]["proposed_disposition"] == "accept", result
    assert result["completion"]["protected_targets_intact"]
    assert result["completion"]["artifact"]["kind"] == "commit"


def test_patch_wrong_base_and_outside_scope_never_apply(toy):
    from resource_librarian.development.controller import patch_files
    patch = "diff --git a/src/toy/calc.py b/src/toy/calc.py\n--- a/src/toy/calc.py\n+++ b/src/toy/calc.py\n@@ -1,2 +1,2 @@\n def double(x):\n-    return x + x\n+    return 2 * x\n"
    value = {"admission": {"write_targets": ["src/toy/calc.py"], "forbidden_targets": ["tests/"],
                            "protected_targets": []}}
    with pytest.raises(ValueError, match="base hash"):
        patch_files(json.dumps({"bases": {"src/toy/calc.py": "0" * 64}, "patch": patch}), value, toy)
    assert (toy / "src/toy/calc.py").read_text() == CALC


def test_work_ticket_uses_core_invocation_checks_review_and_local_landing(toy, tmp_path):
    import difflib
    from test_work_service import configured, spec as work_spec, wait, Worker
    from resource_librarian.init import init
    from resource_librarian.vault import Vault
    from resource_librarian.providers import Reply
    init(tmp_path / "work-vault", name="Work")
    vault = Vault(tmp_path / "work-vault")
    service, ctx, workers = configured(vault)
    class PatchWorker(Worker):
        def chat_cancellable(self, system, messages, tools, **kwargs):
            self.calls += 1
            payload = json.loads(messages[0]["content"])
            after = CALC + "\n\ndef triple(x):\n    return 3 * x\n"
            patch = "diff --git a/src/toy/calc.py b/src/toy/calc.py\n" + "".join(difflib.unified_diff(
                CALC.splitlines(keepends=True), after.splitlines(keepends=True),
                fromfile="a/src/toy/calc.py", tofile="b/src/toy/calc.py"))
            return Reply(model=self.model, text=json.dumps({"bases": {"src/toy/calc.py":
                payload["files"]["src/toy/calc.py"]["base_sha256"]}, "patch": patch}),
                usage={"input_tokens": 100, "output_tokens": 100, "estimated_cost_usd": .001})
    workers["clerk"] = PatchWorker("worker-test", [])
    package_path = package(toy, tmp_path, roles={"drafter_model": "worker-test", "reviewer_model": "oracle-test", "merge_owner": "person"})
    request = {**work_spec(), "type": "implementation", "completion_target": "landed",
               "repository": str(toy), "python": str(VENV_PYTHON),
               "target_branch": git(toy, "branch", "--show-current").strip(),
               "target_head": git(toy, "rev-parse", "HEAD").strip(),
               "work_package": json.loads(package_path.read_text()),
               "budget": {"usd": 1, "seconds": 120, "calls": 10, "output_tokens": 2048}}
    ticket = service.create(ctx, request, "new")
    service.prepare(ctx, ticket["id"], ticket["version"], "prepare")
    ticket = wait(service, ticket["id"])
    assert ticket["status"] == "awaiting_approval", ticket
    service.approve(ctx, ticket["id"], ticket["version"], ticket["proposal"]["sha256"], "approve")
    ticket = wait(service, ticket["id"])
    assert ticket["status"] == "completed" and ticket["outcome"] == "landed", ticket
    assert workers["clerk"].calls == 1
    assert git(toy, "rev-parse", "HEAD").strip() == ticket["candidate"]


def implementation_ticket(toy, tmp_path, replies, doctor_replies=(), target="landed"):
    """A configured work service whose Clerk and Doctor answer with patches in order.

    A reply is "good" (triple = 3x), "wrong" (triple = 2x) or an exception to raise."""
    import difflib
    from test_work_service import configured, spec as work_spec, Worker
    from resource_librarian.init import init
    from resource_librarian.providers import Reply
    init(tmp_path / "work-vault", name="Work")
    vault = Vault(tmp_path / "work-vault")
    service, ctx, workers = configured(vault)

    class PatchWorker(Worker):
        def chat_cancellable(self, system, messages, tools, **kwargs):
            self.calls += 1
            reply = next(self.answers)
            if isinstance(reply, Exception):
                raise reply
            payload = json.loads(messages[0]["content"])
            factor = "3" if reply == "good" else "2"
            base = payload["files"]["src/toy/calc.py"]
            source = base["text"]
            # The worker sees the worktree as checked out (CRLF under Windows autocrlf).
            newline = "\r\n" if "\r\n" in source else "\n"
            after = (CALC + f"\n\ndef triple(x):\n    return {factor} * x\n").replace("\n", newline)
            patch = "diff --git a/src/toy/calc.py b/src/toy/calc.py\n" + "".join(difflib.unified_diff(
                source.splitlines(keepends=True), after.splitlines(keepends=True),
                fromfile="a/src/toy/calc.py", tofile="b/src/toy/calc.py"))
            # The person's checkout is never the worker's worktree.
            assert (toy / "src/toy/calc.py").read_text(encoding="utf-8") == CALC
            return Reply(model=self.model, text=json.dumps({"bases": {"src/toy/calc.py":
                base["base_sha256"]}, "patch": patch}),
                usage={"input_tokens": 100, "output_tokens": 100, "estimated_cost_usd": .001})

    workers["clerk"] = PatchWorker("worker-test", list(replies))
    workers["repair"] = PatchWorker("doctor-test", list(doctor_replies))
    package_path = package(toy, tmp_path, roles={"drafter_model": "worker-test",
                                                 "reviewer_model": "oracle-test", "merge_owner": "person"})
    request = {**work_spec(), "type": "implementation", "completion_target": target,
               "repository": str(toy), "python": str(VENV_PYTHON),
               "target_branch": git(toy, "branch", "--show-current").strip(),
               "target_head": git(toy, "rev-parse", "HEAD").strip(),
               "work_package": json.loads(package_path.read_text()),
               "budget": {"usd": 1, "seconds": 120, "calls": 12, "output_tokens": 2048}}
    ticket = service.create(ctx, request, "new")
    return service, ctx, workers, ticket


def prepared_and_approved(service, ctx, ticket, before_approval=None):
    from test_work_service import wait
    service.prepare(ctx, ticket["id"], ticket["version"], "prepare")
    ticket = wait(service, ticket["id"])
    assert ticket["status"] == "awaiting_approval", ticket
    if before_approval:
        before_approval()
    service.approve(ctx, ticket["id"], ticket["version"], ticket["proposal"]["sha256"], "approve")
    return wait(service, ticket["id"])


def test_repair_rounds_go_to_the_doctor_not_the_worker(toy, tmp_path):
    service, ctx, workers, ticket = implementation_ticket(toy, tmp_path, ["wrong"], ["good"])
    ticket = prepared_and_approved(service, ctx, ticket)
    assert ticket["status"] == "completed" and ticket["outcome"] == "landed", ticket
    assert workers["clerk"].calls == 1 and workers["repair"].calls == 1
    roles = [a["role"] for a in ticket["attempts"]]
    assert "repair" in roles and roles.index("clerk") < roles.index("repair")


def test_a_doctor_matching_the_worker_is_refused_before_any_call(toy, tmp_path):
    from test_work_service import Worker
    service, ctx, workers, ticket = implementation_ticket(toy, tmp_path, ["good"])
    workers["repair"] = Worker("worker-test", [])
    service.prepare(ctx, ticket["id"], ticket["version"], "prepare")
    from test_work_service import wait
    ticket = wait(service, ticket["id"])
    assert ticket["status"] == "blocked" and "Doctor" in ticket["reason"], ticket
    assert workers["clerk"].calls == 0


def test_a_package_execution_would_refuse_is_blocked_at_preparation(toy, tmp_path):
    """F-R3-17: a check covering a file path instead of a predicate id passed
    preparation, the person approved the plan, and execution then refused the package. The
    same package check now runs at preparation, before any planning call or approval."""
    from test_work_service import wait
    service, ctx, workers, ticket = implementation_ticket(toy, tmp_path, ["good"])
    spec = json.loads(json.dumps(ticket["spec"]))
    spec["work_package"]["admission"]["checks"][2]["covers"] = ["tests/test_calc.py"]
    ticket = service.create(ctx, {k: v for k, v in spec.items()}, "bad-covers")
    service.prepare(ctx, ticket["id"], ticket["version"], "prepare")
    ticket = wait(service, ticket["id"])
    assert ticket["status"] == "blocked", ticket
    assert "covers unknown predicate tests/test_calc.py" in ticket["reason"], ticket["reason"]
    assert not ticket.get("proposal") and not ticket["attempts"]
    assert workers["clerk"].calls == 0


def test_target_moved_before_landing_blocks_and_keeps_the_candidate(toy, tmp_path):
    service, ctx, workers, ticket = implementation_ticket(toy, tmp_path, ["good"])
    def move():
        write(toy, "README.md", "someone else's change\n")
        git(toy, "add", "README.md")
        git(toy, "commit", "-qm", "moved")
    ticket = prepared_and_approved(service, ctx, ticket, before_approval=move)
    moved_head = git(toy, "rev-parse", "HEAD").strip()
    assert ticket["status"] == "blocked" and "target moved" in ticket["reason"], ticket
    assert ticket["outcome"] == "candidate" and ticket["candidate"]
    assert ticket["candidate"] != moved_head
    assert git(toy, "cat-file", "-t", ticket["candidate"]).strip() == "commit"


def test_an_unanswered_reconciled_call_does_not_use_a_repair_round(toy, tmp_path):
    """F-R3-20: a Clerk call killed mid-flight and reconciled by the person
    had no reply, but it counted as a round, so the resumed run hit WORK_REPAIR_BUDGET one
    round early. Only answered calls count: three replies (wrong, wrong, good) still land."""
    service, ctx, workers, ticket = implementation_ticket(
        toy, tmp_path, ["wrong"], ["wrong", "good"], target="candidate")

    from test_work_service import wait
    service.prepare(ctx, ticket["id"], ticket["version"], "prepare")
    ticket = wait(service, ticket["id"])
    assert ticket["status"] == "awaiting_approval", ticket
    lost = {"id": "attempt_lost", "call_id": "call_lost", "role": "clerk", "status": "settled",
            "generation": 1, "reservation_usd": 0.01, "cost_usd": 0.01,
            "reconciliation": {"disposition": "settled"}}
    service._record(ticket["id"], attempts=[*ticket["attempts"], lost])
    ticket = service.get(ticket["id"])
    service.approve(ctx, ticket["id"], ticket["version"], ticket["proposal"]["sha256"], "approve")
    done = wait(service, ticket["id"])
    assert done["status"] == "completed" and done["outcome"] == "candidate", done
    assert workers["clerk"].calls == 1 and workers["repair"].calls == 2


def test_checks_failing_after_the_last_repair_round_end_failed(toy, tmp_path):
    service, ctx, workers, ticket = implementation_ticket(
        toy, tmp_path, ["wrong"], ["wrong", "wrong"], target="candidate")
    ticket = prepared_and_approved(service, ctx, ticket)
    assert ticket["status"] == "failed" and ticket["reason"].startswith("WORK_CONTROLLER_REJECTED"), ticket


def test_resume_continues_an_interrupted_implementation_run(toy, tmp_path):
    from resource_librarian.providers import ProviderError
    from test_work_service import wait
    busy = []
    for _ in range(3):
        error = ProviderError("rate limited", category="provider_rate_limited")
        error.status_code, error.retry_after = 429, 0
        busy.append(error)
    service, ctx, workers, ticket = implementation_ticket(toy, tmp_path, [*busy, "good"],
                                                          target="candidate")
    ticket = prepared_and_approved(service, ctx, ticket)
    assert ticket["status"] == "blocked", ticket
    run_folder = service.ledger.root / "private" / "runs" / ticket["id"]
    assert run_folder.exists()
    service.resume(ctx, ticket["id"], ticket["version"], "provider free again", "resume")
    ticket = wait(service, ticket["id"])
    # Name the blocker first: pytest truncates the ticket, and CI once failed here unexplained.
    assert ticket["status"] == "completed" and ticket["outcome"] == "candidate", (
        ticket.get("status"), ticket.get("reason"), ticket.get("blockers"), ticket.get("usage"))
    assert workers["clerk"].calls == 4
    generation = run_folder / f"g{ticket.get('generation', 1)}"
    recovery = [p for p in generation.iterdir() if p.is_dir() and p.name.startswith("r")]
    assert len(recovery) == 1
    assert len(recovery[0].name) <= len("controller")


def test_resume_reuses_patch_after_candidate_commit_before_controller_receipt(
        toy, tmp_path, monkeypatch):
    from resource_librarian.development import controller as native
    from test_work_service import wait

    service, ctx, workers, ticket = implementation_ticket(toy, tmp_path, ["good"],
                                                          target="candidate")
    original_write = native._write_and_return
    committed = []

    def interrupt_after_candidate_commit(package_value, out_dir, completion, execution):
        if completion.get("artifact", {}).get("kind") == "commit" and not committed:
            worktree = Path(execution["worktree"])
            committed.append(git(worktree, "rev-parse", "HEAD").strip())
            raise RuntimeError("simulated Core interruption after candidate commit before receipt")
        return original_write(package_value, out_dir, completion, execution)

    monkeypatch.setattr(native, "_write_and_return", interrupt_after_candidate_commit)
    blocked = prepared_and_approved(service, ctx, ticket)
    assert blocked["status"] == "blocked", blocked
    assert len(committed) == 1
    run_folder = service.ledger.root / "private" / "runs" / ticket["id"] / "g1"
    first_worktree = run_folder / "controller" / "worktree"
    assert git(first_worktree, "rev-parse", "HEAD").strip() == committed[0]
    assert not (run_folder / "controller" / "package.json").exists()
    assert service.get(ticket["id"]).get("candidate") is None
    assert workers["clerk"].calls == 1
    assert git(toy, "rev-parse", "HEAD").strip() == ticket["spec"]["target_head"]

    monkeypatch.setattr(native, "_write_and_return", original_write)
    service.resume(ctx, ticket["id"], blocked["version"],
                   "resume from the durable worker reply", "resume-after-candidate-commit")
    completed = wait(service, ticket["id"])

    assert completed["status"] == "completed" and completed["outcome"] == "candidate", completed
    assert completed["candidate"]
    assert workers["clerk"].calls == 1  # the cached reply reapplied; no worker call was repeated
    saved_receipts = [*run_folder.glob("controller*/package.json"),
                      *run_folder.glob("r????????/package.json")]
    assert len(saved_receipts) == 1
    assert json.loads(saved_receipts[0].read_text(encoding="utf-8"))["completion"][
        "artifact"]["ref"] == completed["candidate"]
    assert git(toy, "rev-parse", "HEAD").strip() == ticket["spec"]["target_head"]


def test_resume_replays_settled_patch_after_interruption_during_patch_application(
        toy, tmp_path, monkeypatch):
    from resource_librarian.development import controller as native
    from test_work_service import wait

    service, ctx, workers, ticket = implementation_ticket(toy, tmp_path, ["good"],
                                                          target="candidate")
    original_patch = native.patch_files
    interrupted = []

    def apply_then_interrupt(reply, work_package, worktree):
        changes = original_patch(reply, work_package, worktree)
        if not interrupted:
            interrupted.append(Path(worktree))
            raise RuntimeError("simulated Core interruption after patch application")
        return changes

    monkeypatch.setattr(native, "patch_files", apply_then_interrupt)
    blocked = prepared_and_approved(service, ctx, ticket)
    assert blocked["status"] == "blocked", blocked
    abandoned_worktree = interrupted[0]
    assert "def triple" in (abandoned_worktree / "src/toy/calc.py").read_text(encoding="utf-8")
    assert "src/toy/calc.py" in git(abandoned_worktree, "diff", "--name-only").splitlines()
    assert git(toy, "rev-parse", "HEAD").strip() == ticket["spec"]["target_head"]
    assert workers["clerk"].calls == 1

    monkeypatch.setattr(native, "patch_files", original_patch)
    service.resume(ctx, ticket["id"], blocked["version"],
                   "resume from the durable worker reply", "resume-after-patch-application")
    completed = wait(service, ticket["id"])
    assert completed["status"] == "completed" and completed["outcome"] == "candidate", completed
    assert workers["clerk"].calls == 1
    assert completed["candidate"]
    assert git(toy, "rev-parse", "HEAD").strip() == ticket["spec"]["target_head"]


def test_resume_repeats_declared_checks_after_interruption_after_suite_check(
        toy, tmp_path, monkeypatch):
    from resource_librarian.development import controller as native
    from test_work_service import wait

    service, ctx, workers, ticket = implementation_ticket(toy, tmp_path, ["good"],
                                                          target="candidate")
    original_check = native.run_check
    suite_results = []

    def check_then_interrupt(check, *args, **kwargs):
        result = original_check(check, *args, **kwargs)
        if check["id"] == "suite" and not suite_results:
            suite_results.append(result)
            raise RuntimeError("simulated Core interruption after declared checks")
        return result

    monkeypatch.setattr(native, "run_check", check_then_interrupt)
    blocked = prepared_and_approved(service, ctx, ticket)
    assert blocked["status"] == "blocked", blocked
    assert len(suite_results) == 1 and suite_results[0].exit_code == 0
    run_folder = service.ledger.root / "private" / "runs" / ticket["id"] / "g1"
    first_output = run_folder / "controller"
    assert (first_output / "logs" / "r0-suite.log").is_file()
    assert not (first_output / "package.json").exists()
    assert git(first_output / "worktree", "rev-parse", "HEAD").strip() == ticket["spec"]["target_head"]
    assert workers["clerk"].calls == 1

    monkeypatch.setattr(native, "run_check", original_check)
    service.resume(ctx, ticket["id"], blocked["version"],
                   "repeat checks from the durable worker reply", "resume-after-suite-check")
    completed = wait(service, ticket["id"])
    assert completed["status"] == "completed" and completed["outcome"] == "candidate", completed
    assert workers["clerk"].calls == 1
    assert git(toy, "rev-parse", "HEAD").strip() == ticket["spec"]["target_head"]


def test_resume_after_landing_result_is_idempotent(toy, tmp_path, monkeypatch):
    from resource_librarian.work_execution import land as native_land
    from test_work_service import wait

    service, ctx, workers, ticket = implementation_ticket(toy, tmp_path, ["good"], target="landed")
    base_count = int(git(toy, "rev-list", "--count", ticket["spec"]["target_head"]).strip())
    landed = []

    def land_then_interrupt(*args, **kwargs):
        result = native_land(*args, **kwargs)
        if result.get("outcome") == "landed" and not landed:
            landed.append(result)
            raise RuntimeError("simulated Core interruption after target fast-forward")
        return result

    monkeypatch.setattr("resource_librarian.work_execution.land", land_then_interrupt)
    blocked = prepared_and_approved(service, ctx, ticket)
    assert blocked["status"] == "blocked", blocked
    assert landed and blocked["landing_intent"]["candidate"] == landed[0]["commit"]
    candidate = landed[0]["commit"]
    assert git(toy, "rev-parse", "HEAD").strip() == candidate
    assert int(git(toy, "rev-list", "--count", "HEAD").strip()) == base_count + 1

    monkeypatch.setattr("resource_librarian.work_execution.land", native_land)
    service.resume(ctx, ticket["id"], blocked["version"],
                   "inspect the already completed fast-forward", "resume-after-target-fast-forward")
    completed = wait(service, ticket["id"])
    assert completed["status"] == "completed" and completed["outcome"] == "landed", completed
    assert completed["candidate"] == candidate
    assert git(toy, "rev-parse", "HEAD").strip() == candidate
    assert int(git(toy, "rev-list", "--count", "HEAD").strip()) == base_count + 1
    assert workers["clerk"].calls == 1


@pytest.mark.parametrize("mode", ["patch", "checks", "receipt", "landing"])
def test_native_workservice_recovers_after_child_process_crash_at_controller_boundaries(
        toy, tmp_path, monkeypatch, mode):
    import os
    import time
    from test_work_service import wait
    from resource_librarian.work_service import WorkService

    target = "landed" if mode == "landing" else "candidate"
    service, ctx, workers, ticket = implementation_ticket(toy, tmp_path, ["good"], target=target)
    service.prepare(ctx, ticket["id"], ticket["version"], "prepare")
    planned = wait(service, ticket["id"])
    assert planned["status"] == "awaiting_approval", planned
    launch = service._launch
    monkeypatch.setattr(service, "_launch", lambda *args, **kwargs: None)
    queued = service.approve(ctx, ticket["id"], planned["version"],
                             planned["proposal"]["sha256"], "approve")
    monkeypatch.setattr(service, "_launch", launch)
    assert queued["status"] == "queued"

    root = Path(__file__).resolve().parents[1]
    markers = tmp_path / ("hard-crash-" + mode)
    markers.mkdir()
    log = tmp_path / ("hard-crash-" + mode + ".log")
    environment = dict(os.environ)
    environment["LIBRARIAN_CONFIG_DIR"] = str(tmp_path / ("child-config-" + mode))
    python_paths = [str(root / "src"), str(root / "tests"), *(path for path in sys.path if path)]
    environment["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(python_paths))
    command = [getattr(sys, "_base_executable", sys.executable),
               str(root / "tests" / "fixtures" / "native_work_fault_worker.py"),
               str(service.vault.root), str(toy), ticket["id"], str(markers), mode]
    output = log.open("w", encoding="utf-8", newline="")
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=output,
                               stderr=subprocess.STDOUT, cwd=root, env=environment,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        boundary_path = markers / "boundary.json"
        deadline = time.monotonic() + 90
        boundary = None
        while time.monotonic() < deadline:
            try:
                boundary = json.loads(boundary_path.read_text(encoding="utf-8"))
            except (FileNotFoundError, PermissionError, json.JSONDecodeError):
                boundary = None
            if boundary:
                break
            if process.poll() is not None:
                detail = log.read_text(encoding="utf-8", errors="replace")[-4000:]
                raise AssertionError(f"fault child exited before {mode} boundary: {detail}")
            time.sleep(0.02)
        if not boundary:
            detail = log.read_text(encoding="utf-8", errors="replace")[-4000:]
            raise AssertionError(f"timed out waiting for {mode} boundary: {detail}")
        assert boundary["pid"] == process.pid and boundary["mode"] == mode

        if mode == "patch":
            worktree = Path(boundary["worktree"])
            assert "def triple" in (worktree / "src/toy/calc.py").read_text(encoding="utf-8")
            assert "src/toy/calc.py" in git(worktree, "diff", "--name-only").splitlines()
            assert git(toy, "rev-parse", "HEAD").strip() == ticket["spec"]["target_head"]
        elif mode == "checks":
            assert boundary["check"] == "suite" and boundary["exit_code"] == 0
            assert Path(boundary["log_ref"]).is_file()
            assert git(toy, "rev-parse", "HEAD").strip() == ticket["spec"]["target_head"]
        elif mode == "receipt":
            worktree = Path(boundary["worktree"])
            assert git(worktree, "rev-parse", "HEAD").strip() == boundary["candidate"]
            assert not Path(boundary["receipt"]).exists()
            assert git(toy, "rev-parse", "HEAD").strip() == ticket["spec"]["target_head"]
        else:
            assert boundary["outcome"] == "landed"
            assert git(toy, "rev-parse", "HEAD").strip() == boundary["commit"]

        (markers / "crash-now").write_bytes(b"terminate child after the recorded boundary\n")
        assert process.wait(timeout=10) == 97
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        output.close()

    successor = WorkService(service.vault, context_factory=lambda: ctx)
    ctx.extras["work_service"] = successor
    before_recovery = successor.get(ticket["id"])
    assert before_recovery["status"] in {"running", "validating"}
    if mode == "landing":
        assert before_recovery["landing_intent"]["candidate"] == boundary["commit"]
    successor.recover()
    deadline = time.monotonic() + 90
    completed = successor.get(ticket["id"])
    while completed["status"] not in {"completed", "failed", "blocked", "cancelled"} \
            and time.monotonic() < deadline:
        time.sleep(0.02)
        completed = successor.get(ticket["id"])
    assert completed["status"] == "completed", (mode, completed.get("reason"), completed.get("blockers"))
    assert completed["outcome"] == target
    clerk_attempts = [attempt for attempt in completed["attempts"] if attempt["role"] == "clerk"]
    oracle_attempts = [attempt for attempt in completed["attempts"] if attempt["role"] == "oracle"]
    assert len(clerk_attempts) == 1 and clerk_attempts[0]["status"] == "settled"
    assert len(oracle_attempts) == 1 and oracle_attempts[0]["status"] == "settled"
    assert completed["usage"]["reserved_usd"] == pytest.approx(0)
    saved_result = successor.artifacts.get(completed["result"])
    assert saved_result["outcome"] == target and saved_result["commit"] == completed["candidate"]
    assert len(list(markers.glob("provider-clerk-*.json"))) + workers["clerk"].calls == 1
    assert len(list(markers.glob("provider-oracle-*.json"))) + workers["oracle"].calls == 1
    while successor.active() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert successor.active() == []
    run_folder = successor.ledger.root / "private" / "runs" / ticket["id"] / "g1"
    receipts = [*run_folder.glob("controller*/package.json"),
                *run_folder.glob("r????????/package.json")]
    assert len(receipts) == 1
    receipt = json.loads(receipts[0].read_text(encoding="utf-8"))
    assert receipt["completion"]["proposed_disposition"] == "accept"
    assert all(check["exit_code"] == 0 for check in receipt["completion"]["check_results"])
    if target == "candidate":
        assert git(toy, "rev-parse", "HEAD").strip() == ticket["spec"]["target_head"]
    else:
        assert git(toy, "rev-parse", "HEAD").strip() == completed["candidate"]


def run(toy, tmp_path, worker, **admission):
    brief = tmp_path / "brief.txt"
    brief.write_text("Add triple(x) returning three times x.", encoding="utf-8")
    return controller.run_package(package(toy, tmp_path, **admission), brief, worker=worker,
                                  repository=toy, venv_python=VENV_PYTHON,
                                  out_dir=tmp_path / "out")


def test_a_correct_first_reply_is_applied_checked_and_committed(toy, tmp_path):
    worker = FakeWorker(GOOD)
    record = run(toy, tmp_path, worker)
    done = record["completion"]
    assert done["proposed_disposition"] == "accept"
    assert done["predicates"] == {"P1": "met", "P2": "met"}
    assert {r["id"] for r in done["check_results"]} == {"oracle", "existing", "suite"}
    assert all(r["ran_by"] == "controller" and r["exit_code"] == 0 for r in done["check_results"])
    assert done["protected_targets_intact"] is True
    assert [f["path"] for f in done["changed_files"]] == ["src/toy/calc.py"]
    worktree = Path(record["execution"]["worktree"])
    assert git(worktree, "rev-parse", "HEAD").strip() == done["artifact"]["ref"]
    assert "def triple" in (worktree / "src/toy/calc.py").read_text(encoding="utf-8")
    assert (toy / "src/toy/calc.py").read_text(encoding="utf-8") == CALC  # base untouched
    assert check_work_package.schema_errors(record) == []
    assert check_work_package.rule_errors(record) == []
    assert json.loads((tmp_path / "out" / "package.json").read_text(encoding="utf-8")) == record
    sent = worker.calls[0]
    assert sorted(sent["files"]) == ["src/toy/calc.py", "tests/test_calc.py", "tests/test_existing.py"]
    assert "<<<FILE" in sent["instruction"] and "src/toy/calc.py" in sent["instruction"]


def test_a_failing_check_is_fed_back_for_a_repair_round(toy, tmp_path):
    worker = FakeWorker(WRONG, GOOD)
    record = run(toy, tmp_path, worker)
    assert record["completion"]["proposed_disposition"] == "accept"
    assert record["execution"]["repair_rounds"] == 1 == record["completion"]["repair_rounds"]
    repair = worker.calls[1]
    assert repair["parent_run"] == "run-0" and repair["round"] == 1
    assert "oracle" in repair["instruction"] and "assert" in repair["instruction"]
    assert record["completion"]["run_ids"] == ["run-0", "run-1"]


def test_repairs_stop_at_the_admitted_limit_and_escalate(toy, tmp_path):
    budget = {"pool": "claude", "task_usd": 0.2, "max_calls": 3,
              "max_repair_rounds": 1, "wall_clock_s": 600}
    worker = FakeWorker(WRONG, WRONG)
    record = run(toy, tmp_path, worker, budget=budget)
    assert len(worker.calls) == 2
    assert record["escalation"]["reason"] == "repeated_failure"
    assert record["completion"]["proposed_disposition"] == "escalate"
    assert record["completion"]["predicates"]["P1"] == "unmet"
    assert record["resume"]["last_good_artifact"] == record["admission"]["base_revision"]
    assert record["resume"]["open_run_ids"] == []  # both calls answered
    assert record["completion"]["protected_targets_intact"] is True
    assert check_work_package.schema_errors(record) == []
    assert not any(g.startswith("record check") for g in record["completion"]["declared_gaps"])


def test_a_file_outside_the_write_targets_is_rejected_without_repair(toy, tmp_path):
    reply = GOOD + "\n<<<FILE tests/test_calc.py>>>\ndef test_triple():\n    pass\n<<<END FILE>>>"
    worker = FakeWorker(reply, GOOD)
    record = run(toy, tmp_path, worker)
    assert len(worker.calls) == 1
    assert record["completion"]["proposed_disposition"] == "reject"
    assert any("tests/test_calc.py" in f for f in record["completion"]["unresolved_findings"])


def test_a_truncated_reply_costs_a_round(toy, tmp_path):
    worker = FakeWorker(controller.WorkerResult("run-0", "<<<FILE src/toy/calc.py>>>\ndef", 3, ""),
                        GOOD)
    record = run(toy, tmp_path, worker)
    assert record["completion"]["proposed_disposition"] == "accept"
    assert record["execution"]["repair_rounds"] == 1
    assert "truncated" in worker.calls[1]["instruction"].lower()


def test_a_refused_call_escalates_with_its_reason(toy, tmp_path):
    refused = controller.WorkerResult("", "", 1, "task call limit reached: 3 of 3 calls")
    record = run(toy, tmp_path, FakeWorker(refused))
    assert record["escalation"]["reason"] == "budget_exhausted"
    assert record["completion"]["proposed_disposition"] == "escalate"


def test_an_oracle_that_already_passes_is_ambiguous(toy, tmp_path):
    write(toy, "src/toy/calc.py", CALC + "\n\ndef triple(x):\n    return 3 * x\n")
    git(toy, "commit", "-qam", "triple already exists")
    worker = FakeWorker()
    record = run(toy, tmp_path, worker)
    assert worker.calls == []
    assert record["escalation"]["reason"] == "ambiguity"
    assert "oracle" in record["escalation"]["detail"]


def test_an_oracle_that_cannot_run_is_not_a_failing_oracle(toy, tmp_path):
    checks = json.loads(package(toy, tmp_path).read_text(encoding="utf-8"))["admission"]["checks"]
    checks[0]["command"] = ".venv/Scripts/python.exe -m pytest tests/test_missing.py -q"
    worker = FakeWorker()
    record = run(toy, tmp_path, worker, checks=checks)
    assert worker.calls == []
    assert record["escalation"]["reason"] == "ambiguity"
    assert "could not run" in record["escalation"]["detail"]
    assert record["completion"]["check_results"] == []
    assert check_work_package.schema_errors(record) == []


def test_a_relative_out_dir_still_tests_the_worktree(toy, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    brief = tmp_path / "brief.txt"
    brief.write_text("Add triple(x).", encoding="utf-8")
    record = controller.run_package(package(toy, tmp_path).relative_to(tmp_path), brief,
                                    worker=FakeWorker(GOOD), repository=toy,
                                    venv_python=VENV_PYTHON, out_dir=Path("out"))
    assert record["completion"]["proposed_disposition"] == "accept"
    assert Path(record["execution"]["worktree"]).is_absolute()


def test_an_environment_mismatch_stops_before_any_call(toy, tmp_path):
    worker = FakeWorker()
    record = run(toy, tmp_path, worker, environment={
        "python": "2.7.18", "venv": ".venv", "dependency_sha256": "0" * 64})
    assert worker.calls == []
    assert record["escalation"]["reason"] == "environment_mismatch"


def test_fixtures_must_be_committed_in_the_base(toy, tmp_path):
    wp = package(toy, tmp_path)
    data = json.loads(wp.read_text(encoding="utf-8"))
    data["admission"]["protected_targets"][0]["sha256"] = "0" * 64
    wp.write_text(json.dumps(data), encoding="utf-8")
    brief = tmp_path / "brief.txt"
    brief.write_text("x", encoding="utf-8")
    with pytest.raises(SystemExit, match="committed in base_revision"):
        controller.run_package(wp, brief, worker=FakeWorker(), repository=toy,
                               venv_python=VENV_PYTHON, out_dir=tmp_path / "out")


def test_a_target_too_large_for_a_whole_file_reply_escalates_at_admission(toy, tmp_path):
    """E2' A0: hosts.py and app.py could not come back whole; refuse before any work."""
    worker = FakeWorker()
    brief = tmp_path / "brief.txt"
    brief.write_text("Add triple(x).", encoding="utf-8")
    record = controller.run_package(package(toy, tmp_path), brief, worker=worker, repository=toy,
                                    venv_python=VENV_PYTHON, out_dir=tmp_path / "out",
                                    max_reply_tokens=5)  # calc.py is about 11 tokens
    assert worker.calls == []
    assert record["escalation"]["reason"] == "scope_change"
    assert "src/toy/calc.py" in record["escalation"]["detail"]
    assert not (tmp_path / "out" / "worktree").exists()
    assert check_work_package.schema_errors(record) == []


def test_owner_host_packages_stay_lead_led(toy, tmp_path):
    with pytest.raises(SystemExit, match="lead-led"):
        run(toy, tmp_path, FakeWorker(), owner_host_gate=True)


def test_reply_parsing():
    files = controller.parse_files("intro\n<<<FILE a/b.py>>>\nx = 1\n<<<END FILE>>>\ntail")
    assert files == {"a/b.py": "x = 1\n"}
    assert controller.parse_files("no blocks") == {}
    # A worker that echoes the packet's <file path="..."> style is still in scope.
    assert controller.parse_files('<<<FILE path="a/b.py">>>\nx\n<<<END FILE>>>') == {"a/b.py": "x\n"}
    with pytest.raises(ValueError):
        controller.parse_files("<<<FILE a.py>>>\n1\n<<<END FILE>>>\n<<<FILE a.py>>>\n2\n<<<END FILE>>>")


def test_checks_must_use_the_venv():
    assert controller.venv_command(".venv\\Scripts\\python.exe -m pytest -q", VENV_PYTHON)[0] == str(VENV_PYTHON)
    with pytest.raises(ValueError):
        controller.venv_command("pytest -q", VENV_PYTHON)


def test_a_committed_hash_matches_the_blob_or_its_crlf_checkout(tmp_path: Path):
    """LH-3 2026-12-10: with core.autocrlf the working copy is CRLF, the blob LF; every
    hash a Lead could read off the tree failed the protected-target check."""
    from resource_librarian.development.controller import _committed_sha256s
    repo = tmp_path / "r"
    repo.mkdir()
    run = lambda *a: subprocess.run(["git", "-C", str(repo), "-c", "user.name=t",
                                     "-c", "user.email=t@example.invalid", *a],
                                    check=True, capture_output=True)
    run("init", "-q")
    run("config", "core.autocrlf", "true")
    (repo / "t.py").write_bytes(b"a = 1\nb = 2\n")
    run("add", "t.py")
    run("commit", "-qm", "base")
    shas = _committed_sha256s(repo, "HEAD", "t.py")
    assert hashlib.sha256(b"a = 1\nb = 2\n").hexdigest() in shas
    assert hashlib.sha256(b"a = 1\r\nb = 2\r\n").hexdigest() in shas
    assert _committed_sha256s(repo, "HEAD", "absent.py") == set()


def test_a_round_is_a_reply_counted_once_per_logical_call_and_generation():
    """Missing response, duplicate repair and a prior generation are
    separate cases; only an answered call of this generation and role counts, once."""
    from resource_librarian.work_execution import answered_rounds
    attempts = [
        {"id": "a1", "role": "clerk", "response_ref": "r1", "generation": 1},
        {"id": "a1-repair", "call_id": "a1", "role": "clerk", "response_ref": "r1b", "generation": 1},
        {"id": "a2", "role": "clerk", "generation": 1},                       # killed mid-flight: no reply
        {"id": "a3", "role": "clerk", "response_ref": "r3", "generation": 0},  # an earlier generation
        {"id": "a4", "role": "doctor", "response_ref": "r4", "generation": 1}, # another role
        {"id": "a5", "role": "repair", "response_ref": "r5"},                  # generation defaults to 1
    ]
    ticket = {"attempts": attempts, "generation": 1}
    assert answered_rounds(ticket, {"clerk", "repair"}) == {"a1", "a5"}
    assert answered_rounds({**ticket, "attempts": attempts[:1] + attempts[1:2]}, {"clerk"}) == {"a1"}
    assert answered_rounds({"attempts": attempts}, {"doctor"}) == {"a4"}
    again = answered_rounds(ticket, {"clerk", "repair"})
    assert again == answered_rounds(ticket, {"clerk", "repair"})                # replay converges


def test_blob_and_checkout_identities_are_kept_apart_under_a_declared_filter(tmp_path):
    """A declared eol filter makes the checkout bytes differ from the
    stored blob; both identities are reported separately and either is accepted."""
    import hashlib
    import subprocess
    from resource_librarian.development.controller import _committed_sha256s, committed_identities
    repo = tmp_path / "r"
    repo.mkdir()
    run = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)
    run("init", "-q")
    run("config", "user.email", "x@example.invalid")
    run("config", "user.name", "x")
    (repo / ".gitattributes").write_text("*.txt text eol=crlf\n", encoding="utf-8")
    (repo / "a.txt").write_bytes(b"one\ntwo\n")
    (repo / "b.bin").write_bytes(b"\x00\x01\x02")
    run("add", ".gitattributes", "a.txt", "b.bin")
    run("commit", "-qm", "c")
    ident = committed_identities(repo, "HEAD", "a.txt")
    assert ident["blob"] == hashlib.sha256(b"one\ntwo\n").hexdigest()
    assert ident["checkout"] == hashlib.sha256(b"one\r\ntwo\r\n").hexdigest()
    assert _committed_sha256s(repo, "HEAD", "a.txt") == {ident["blob"], ident["checkout"]}
    plain = committed_identities(repo, "HEAD", "b.bin")
    assert plain["blob"] == plain["checkout"] == hashlib.sha256(b"\x00\x01\x02").hexdigest()
    assert committed_identities(repo, "HEAD", "missing.txt") == {"blob": "", "checkout": ""}
    assert _committed_sha256s(repo, "HEAD", "missing.txt") == set()
