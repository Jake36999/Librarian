"""WS6 offline qualification: substantive two-file WorkService implementation lifecycle and native M6 Doctor separation."""
from __future__ import annotations

import difflib
import hashlib
import json
import sys
from pathlib import Path

import pytest

from resource_librarian import repair, role_routes, workflows, work_execution
from resource_librarian.checkpoints import CheckpointStore
from resource_librarian.index import Index, IndexService
from resource_librarian.providers import Reply
from resource_librarian.registry import Context
from resource_librarian.role_routes import RoleRouteBinding, RoleRouteStore
from resource_librarian.tickets import TicketStore
from resource_librarian.vault import Vault
from resource_librarian.work_service import WorkError, WorkService

from conftest import add_source
from test_delegation_controller import committed, git, package, prepared_and_approved, write
from test_repair_loop import _approve_ticket, _assign_roles, _seed_linked_source, _tier_a_oracle, svc  # noqa: F401
from test_work_service import Worker, configured, wait


VENV_PYTHON = Path(sys.executable)

CALC_BASE = "def double(x):\n    return x + x\n"
FORMATTERS_BASE = (
    "from toy.calc import double\n\n\n"
    "def format_double(x):\n    return f'double={double(x)}'\n"
)
CALC_PATCH = (
    "def double(x):\n    return x + x\n\n\n"
    "def triple(x):\n    return 3 * x\n"
)
FORMATTERS_PATCH = (
    "from toy.calc import double, triple\n\n\n"
    "def format_double(x):\n    return f'double={double(x)}'\n\n\n"
    "def format_triple(x):\n    return f'triple={triple(x)}'\n"
)
TWO_FILE_REPLY = (
    f"<<<FILE src/toy/calc.py>>>\n{CALC_PATCH}<<<END FILE>>>\n"
    f"<<<FILE src/toy/formatters.py>>>\n{FORMATTERS_PATCH}<<<END FILE>>>"
)


def _two_file_repo(tmp_path: Path, name: str = "toy-two") -> Path:
    repo = tmp_path / name
    repo.mkdir()
    git(repo, "init", "-q")
    write(repo, "pyproject.toml", '[project]\nname = "toy"\nversion = "0"\n')
    write(repo, "src/toy/__init__.py", "")
    write(repo, "src/toy/calc.py", CALC_BASE)
    write(repo, "src/toy/formatters.py", FORMATTERS_BASE)
    write(
        repo,
        "tests/test_calc.py",
        "from toy.calc import triple\n\n\ndef test_triple():\n    assert triple(3) == 9\n",
    )
    write(
        repo,
        "tests/test_formatters.py",
        "from toy.formatters import format_triple\n\n\n"
        "def test_format_triple():\n    assert format_triple(4) == 'triple=12'\n",
    )
    write(
        repo,
        "tests/test_existing.py",
        "from toy.calc import double\nfrom toy.formatters import format_double\n\n\n"
        "def test_double_and_formatter():\n    assert double(4) == 8\n"
        "    assert format_double(4) == 'double=8'\n",
    )
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "two-file base with golden tests")
    return repo


class TwoFilePatchWorker(Worker):
    def chat_cancellable(self, system, messages, tools, **kwargs):
        self.calls += 1
        _reply = next(self.answers)
        payload = json.loads(messages[0]["content"])
        targets = {
            "src/toy/calc.py": CALC_PATCH,
            "src/toy/formatters.py": FORMATTERS_PATCH,
        }
        bases = {}
        patches = []
        for path, after_tpl in targets.items():
            base = payload["files"][path]
            source = base["text"]
            newline = "\r\n" if "\r\n" in source else "\n"
            after = after_tpl.replace("\n", newline)
            patches.append(
                f"diff --git a/{path} b/{path}\n"
                + "".join(
                    difflib.unified_diff(
                        source.splitlines(keepends=True),
                        after.splitlines(keepends=True),
                        fromfile=f"a/{path}",
                        tofile=f"b/{path}",
                    )
                )
            )
            bases[path] = base["base_sha256"]
        return Reply(
            model=self.model,
            text=json.dumps({"bases": bases, "patch": "".join(patches)}),
            usage={"input_tokens": 100, "output_tokens": 100, "estimated_cost_usd": 0.001},
        )


def _setup_two_file_ticket(vault: Vault, repo: Path, tmp_path: Path, mode: str):
    completion_target = "candidate" if mode == "candidate" else "landed"
    oracle_reply = (
        '{"accepted": false, "coverage_complete": false, "findings": ["Oracle withheld landing approval."]}'
        if mode == "rejected_candidate"
        else '{"accepted": true, "coverage_complete": true, "findings": []}'
    )
    service, ctx, workers = configured(vault)
    workers["lead"] = Worker("lead-test", ["Plan: update both src/toy/calc.py and src/toy/formatters.py."])
    workers["clerk"] = TwoFilePatchWorker("worker-test", ["good"])
    workers["repair"] = Worker("doctor-test", [])
    workers["oracle"] = Worker("oracle-test", [oracle_reply])
    base_head = git(repo, "rev-parse", "HEAD").strip()
    protected = [
        {"path": p, "sha256": committed(repo, p)}
        for p in ("tests/test_calc.py", "tests/test_formatters.py", "tests/test_existing.py")
    ]
    pkg_path = package(
        repo,
        tmp_path / f"pkg-{mode}",
        objective="Add triple(x) and format_triple(x) across calc.py and formatters.py.",
        write_targets=["src/toy/calc.py", "src/toy/formatters.py"],
        read_targets=["tests/test_calc.py", "tests/test_formatters.py", "tests/test_existing.py"],
        protected_targets=protected,
        checks=[
            {
                "id": "oracle",
                "command": ".venv/Scripts/python.exe -m pytest tests/test_calc.py tests/test_formatters.py -q -p no:cacheprovider",
                "kind": "oracle",
                "expected_before": "fail",
                "covers": ["P1"],
            },
            {
                "id": "existing",
                "command": ".venv/Scripts/python.exe -m pytest tests/test_existing.py -q -p no:cacheprovider",
                "kind": "regression",
                "expected_before": "pass",
                "covers": ["P2"],
            },
            {
                "id": "suite",
                "command": ".venv/Scripts/python.exe -m pytest tests -q -p no:cacheprovider",
                "kind": "suite",
                "expected_before": "pass",
                "covers": ["P2"],
            },
        ],
        roles={"drafter_model": "worker-test", "reviewer_model": "oracle-test", "merge_owner": "person"},
    )
    (tmp_path / f"pkg-{completion_target}").mkdir(exist_ok=True)
    # Place package json cleanly for this run.
    spec = {
        "objective": "Implement two-file triple and formatter change.",
        "type": "implementation",
        "owner": "person",
        "acceptance": ["All calc, formatter and regression checks pass with protected tests unchanged."],
        "sources": [
            {"id": "a", "tool": "read_file", "arguments": {"path": "evidence.txt"},
             "reason": "required evidence"},
        ],
        "budget": {"usd": 0.25, "calls": 10, "seconds": 120, "output_tokens": 1024},
        "completion_target": completion_target,
        "work_package": json.loads(pkg_path.read_text(encoding="utf-8")),
        "repository": str(repo),
        "python": str(VENV_PYTHON),
        "target_branch": git(repo, "branch", "--show-current").strip(),
        "target_head": base_head,
    }
    ticket = service.create(ctx, spec, f"two-file-{mode}")
    return service, ctx, workers, ticket, base_head, protected


@pytest.mark.parametrize("mode", ["candidate", "rejected_candidate", "landed"])
def test_ws6_two_file_implementation_separates_candidate_accepted_and_landed(vault, tmp_path, mode):
    """GA-15 / REX-11: real multi-file WorkService lifecycle distinguishes candidate, accepted_candidate and landed."""
    (tmp_path / f"pkg-{mode}").mkdir(parents=True, exist_ok=True)
    repo = _two_file_repo(tmp_path, name=f"repo-{mode}")
    service, ctx, workers, ticket, base_head, protected = _setup_two_file_ticket(vault, repo, tmp_path, mode)

    finished = prepared_and_approved(service, ctx, ticket)
    assert workers["clerk"].calls == 1, (finished.get("status"), finished.get("reason"), finished.get("blockers"))
    assert workers["oracle"].calls == 1, (finished.get("status"), finished.get("reason"), finished.get("blockers"))

    # Protected test files remain byte-identical regardless of completion target.
    for row in protected:
        assert committed(repo, row["path"]) == row["sha256"]

    candidate_sha = finished.get("candidate")
    assert candidate_sha and candidate_sha != base_head
    assert git(repo, "cat-file", "-t", candidate_sha).strip() == "commit"

    changed = set(git(repo, "diff", "--name-only", base_head, candidate_sha).splitlines())
    assert changed == {"src/toy/calc.py", "src/toy/formatters.py"}

    result = service.artifacts.get(finished["result"])
    assert {"src/toy/calc.py", "src/toy/formatters.py"}.issubset(set(result.get("review_files", {}).keys()))
    assert "format_triple" in result["review_files"]["src/toy/formatters.py"]["text"]

    events = service.ledger.events(finished["id"], after=0)["events"]
    assert events
    assert finished["status"] in json.dumps(events)

    if mode == "landed":
        assert finished["status"] == "completed", finished
        assert finished["outcome"] == "landed"
        assert result["review"]["accepted"] is True
        assert git(repo, "rev-parse", "HEAD").strip() == candidate_sha
        assert "def triple" in (repo / "src/toy/calc.py").read_text(encoding="utf-8")
        assert "def format_triple" in (repo / "src/toy/formatters.py").read_text(encoding="utf-8")
    elif mode == "candidate":
        assert finished["status"] == "completed", finished
        assert finished["outcome"] == "candidate"
        assert result["review"]["accepted"] is True
        assert git(repo, "rev-parse", "HEAD").strip() == base_head
        assert "def triple" not in (repo / "src/toy/calc.py").read_text(encoding="utf-8")
    else:
        assert finished["status"] == "failed", finished
        assert "WORK_REVIEW_FAILED" in finished["reason"]
        assert finished["outcome"] == "candidate"
        assert result.get("review") is None
        assert git(repo, "rev-parse", "HEAD").strip() == base_head
        assert "def triple" not in (repo / "src/toy/calc.py").read_text(encoding="utf-8")


def test_ws6_m6_native_repair_separation_escalation_and_r6_off(vault, svc, monkeypatch):
    """REX-09 / ARCHMAP-17: M6 Doctor R5 repair, failed-recheck escalation, critical fault and R6-off stay distinct from WorkService."""
    _assign_roles(vault)
    note_path = _seed_linked_source(vault, name="WS6 Repair Note")
    before_bytes = note_path.read_bytes()

    # Drop derived index row to simulate findability shortfall without altering note bytes.
    idx = Index(vault)
    try:
        idx.conn.execute("DELETE FROM note WHERE name = ?", ("WS6 Repair Note",))
        idx.conn.commit()
    finally:
        idx.close()

    r5_ticket = TicketStore(vault).ensure(
        "mapped_shortfall",
        "findability:WS6 Repair Note",
        evidence={"note": "WS6 Repair Note"},
        opened_by="acceptance",
    )
    mcp_ctx = Context(tier="contribute", vault=vault, extras={"caller_kind": "mcp", "caller": "mcp", "index_service": svc})

    # 1. R5 blocks on unapproved execution, then succeeds & closes after Owner checkpoint without affecting WorkService.
    hold = repair.run_ticket_repair(mcp_ctx, r5_ticket["id"], oracle_judge=_tier_a_oracle)
    assert hold["status"] == "awaiting_owner_approval"
    assert TicketStore(vault).get(r5_ticket["id"])["status"] == "open"

    _approve_ticket(vault, r5_ticket)
    repaired = repair.run_ticket_repair(mcp_ctx, r5_ticket["id"], oracle_judge=_tier_a_oracle)
    assert repaired["status"] == "repaired_and_closed"
    assert repaired["ticket_status"] == "closed"
    assert note_path.read_bytes() == before_bytes
    assert WorkService(vault).list()["tickets"] == []

    # 2. Failed post-recheck keeps ticket open, never auto-rolls back, shows compensation and escalates to owner.
    unlinked = add_source(vault.root, "WS6 Unlinked Note", "No inbound Master Index link exists.")
    unlinked_before = unlinked.read_bytes()
    idx2 = Index(vault)
    try:
        idx2.rebuild()
    finally:
        idx2.close()
    bad_ticket = TicketStore(vault).ensure(
        "mapped_shortfall",
        "findability:WS6 Unlinked Note",
        evidence={"note": "WS6 Unlinked Note"},
        opened_by="oracle",
    )
    _approve_ticket(vault, bad_ticket)
    failed = repair.run_ticket_repair(mcp_ctx, bad_ticket["id"], oracle_judge=_tier_a_oracle)
    assert failed["status"] == "recheck_failed"
    assert failed["ticket_status"] == "open"
    assert failed["auto_rollback"] is False
    assert failed["compensation"]
    assert failed["escalation_ticket"]["class"] == "recheck_failed"
    assert failed["escalation_ticket"]["owner"] == "owner"
    assert unlinked.read_bytes() == unlinked_before

    # 3. Internal Doctor crash opens a critical ticket instead of looping.
    def crash_start(*_args, **_kwargs):
        raise RuntimeError("ws6 simulated doctor crash")

    crash_ticket = TicketStore(vault).ensure(
        "mapped_shortfall",
        "findability:WS6 Repair Note",
        evidence={"note": "WS6 Repair Note"},
    )
    _approve_ticket(vault, crash_ticket)
    with monkeypatch.context() as m:
        m.setattr(repair.workflows.Runner, "start", crash_start)
        crit_out = repair.run_ticket_repair(mcp_ctx, crash_ticket["id"], oracle_judge=_tier_a_oracle)
    assert crit_out["status"] == "critical_error"
    assert crit_out["ticket_status"] == "open"
    assert crit_out["critical_ticket"]["class"] == "critical"
    assert crit_out["critical_ticket"]["owner"] == "owner"

    # 4. R6 remains off/non-automatic: flagging opens ticket without route swap, internal authority stays isolated,
    # and unapproved R6 repair halts before any provider call.
    ws = WorkService(vault)
    person_ctx = Context(tier="curate", vault=vault, extras={"caller_kind": "person"})
    work_ticket = ws.create(
        person_ctx,
        {
            "objective": "Isolate native WorkService authority from R6.",
            "type": "code_draft",
            "owner": "person",
            "acceptance": ["Cannot claim internal R6 authority."],
            "sources": [{"id": "s1", "tool": "read_file", "arguments": {"path": "Notes/missing.md"}, "reason": "r"}],
            "budget": {"usd": 0.05, "calls": 2, "seconds": 30, "output_tokens": 1024},
        },
        "ws6-isolation-check",
    )
    with pytest.raises(WorkError, match="WORK_INTERNAL_AUTHORITY"):
        ws.call(work_ticket["id"], person_ctx, "clerk", "sys", "prompt", internal_authorized=True)

    RoleRouteStore(vault).save({
        "clerk": RoleRouteBinding(role="clerk", host_id="deepinfra", model_id="google/gemma-4-26B-A4B-it",
                                  protocol="openai_chat", source="explicit"),
        "repair": RoleRouteBinding(role="repair", host_id="deepinfra", model_id="deepseek-ai/DeepSeek-V4-Pro",
                                   protocol="openai_chat", source="explicit"),
        "oracle": RoleRouteBinding(role="oracle", host_id="deepinfra", model_id="Qwen/Qwen3-235B-A22B-Instruct-2507",
                                   protocol="openai_chat", source="explicit"),
    })
    r6_ticket = TicketStore(vault).ensure(
        "unsuitable_role_model",
        "role:clerk:google/gemma-4-26B-A4B-it",
        evidence={"findings": [{"failure_codes": ["format_refusal"]}]},
        opened_by="work-core",
    )
    r6_hold = repair.run_ticket_repair(mcp_ctx, r6_ticket["id"], oracle_judge=lambda _p: {"verdict": "pass", "reason": "ok"})
    assert r6_hold["status"] == "awaiting_owner_approval"
    assert RoleRouteStore(vault).resolve("clerk").model_id == "google/gemma-4-26B-A4B-it"
