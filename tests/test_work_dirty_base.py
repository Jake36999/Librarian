"""Tests for FND-29 / REX-04 expanded dirty-tree and HEAD-drift guard."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from resource_librarian.init import init
from resource_librarian.vault import Vault
from resource_librarian.work_ledger import WorkError
from resource_librarian.work_service import WorkService

from test_delegation_controller import (
    CALC,
    git,
    implementation_ticket,
    package,
    toy,  # noqa: F401
    write,
)
from test_work_service import wait


def _prepare_and_check_blocked(service: WorkService, ctx, ticket: dict) -> dict:
    service.prepare(ctx, ticket["id"], ticket["version"], "prepare")
    done = wait(service, ticket["id"])
    assert done["status"] == "blocked", done
    assert "WORK_DIRTY_BASE" in done["reason"]
    return done


def test_work_prepare_fails_closed_for_dirty_write_read_protected_check_sibling_and_head_drift(
    toy: Path, tmp_path: Path  # noqa: F811
):
    # Case 1: modified write_target
    s1, c1, w1, t1 = implementation_ticket(toy, tmp_path / "case1", ["good"])
    (toy / "src/toy/calc.py").write_text(CALC + "\n# local edit\n", encoding="utf-8")
    done1 = _prepare_and_check_blocked(s1, c1, t1)
    assert "src/toy/calc.py" in done1["reason"]
    assert w1["lead"].calls == 0 and w1["clerk"].calls == 0

    # Restore clean state for Case 2: staged read_target / protected_target
    git(toy, "checkout", "--", "src/toy/calc.py")
    (toy / "tests/test_existing.py").write_text("# staged change\n", encoding="utf-8")
    git(toy, "add", "tests/test_existing.py")
    s2, c2, w2, t2 = implementation_ticket(toy, tmp_path / "case2", ["good"])
    done2 = _prepare_and_check_blocked(s2, c2, t2)
    assert "tests/test_existing.py" in done2["reason"]
    assert w2["lead"].calls == 0

    # Restore clean state for Case 3: untracked sibling file in write_target's parent dir
    git(toy, "reset", "HEAD", "--", "tests/test_existing.py")
    git(toy, "checkout", "--", "tests/test_existing.py")
    write(toy, "src/toy/sibling_scratch.py", "# untracked sibling\n")
    s3, c3, w3, t3 = implementation_ticket(toy, tmp_path / "case3", ["good"])
    done3 = _prepare_and_check_blocked(s3, c3, t3)
    assert "sibling_scratch.py" in done3["reason"]
    assert w3["lead"].calls == 0

    # Restore and test Case 4: dirty check file referenced in checks even when not in write/read targets
    (toy / "src/toy/sibling_scratch.py").unlink()
    write(toy, "scripts/verify_extra.py", "print('ok')\n")
    git(toy, "add", "scripts/verify_extra.py")
    git(toy, "commit", "-qm", "add verify script")
    (toy / "scripts/verify_extra.py").write_text("print('dirty')\n", encoding="utf-8")

    s4, c4, w4, _ = implementation_ticket(toy, tmp_path / "case4", ["good"])
    pkg4_path = package(
        toy,
        tmp_path / "case4",
        checks=[{"id": "extra", "command": ".venv/Scripts/python.exe scripts/verify_extra.py", "kind": "oracle", "expected_before": "pass", "covers": ["P1"]}],
        roles={"drafter_model": "worker-test", "reviewer_model": "oracle-test", "merge_owner": "person"},
    )
    pkg4 = json.loads(pkg4_path.read_text(encoding="utf-8"))
    t4 = s4.create(
        c4,
        {
            "objective": "Verify dirty check file fails closed",
            "owner": "person",
            "type": "implementation",
            "acceptance": ["passes"],
            "sources": [{"id": "calc", "reason": "target", "tool": "read_project", "arguments": {"path": "src/toy/calc.py"}}],
            "budget": {"usd": 1, "seconds": 120, "calls": 10, "output_tokens": 2048},
            "completion_target": "candidate",
            "repository": str(toy),
            "python": str((tmp_path / "py")),  # validated nonempty string; never executed before WORK_DIRTY_BASE
            "work_package": pkg4,
        },
        "case4-create",
    )
    done4 = _prepare_and_check_blocked(s4, c4, t4)
    assert "scripts/verify_extra.py" in done4["reason"]
    assert w4["lead"].calls == 0

    # Restore and test Case 5: HEAD drift from pinned base_revision
    git(toy, "checkout", "--", "scripts/verify_extra.py")
    pinned = git(toy, "rev-parse", "HEAD").strip()
    write(toy, "README.md", "# drifted\n")
    git(toy, "add", "README.md")
    git(toy, "commit", "-qm", "advance head")
    s5, c5, w5, _ = implementation_ticket(toy, tmp_path / "case5", ["good"])
    pkg5_path = package(
        toy,
        tmp_path / "case5",
        base_revision=pinned,
        roles={"drafter_model": "worker-test", "reviewer_model": "oracle-test", "merge_owner": "person"},
    )
    t5 = s5.create(
        c5,
        {
            "objective": "Verify HEAD drift fails closed",
            "owner": "person",
            "type": "implementation",
            "acceptance": ["passes"],
            "sources": [{"id": "calc", "reason": "target", "tool": "read_project", "arguments": {"path": "src/toy/calc.py"}}],
            "budget": {"usd": 1, "seconds": 120, "calls": 10, "output_tokens": 2048},
            "completion_target": "candidate",
            "repository": str(toy),
            "python": "python",
            "work_package": json.loads(pkg5_path.read_text(encoding="utf-8")),
        },
        "case5-create",
    )
    done5 = _prepare_and_check_blocked(s5, c5, t5)
    assert pinned in done5["reason"]
    assert w5["lead"].calls == 0


def test_clean_repo_strict_vs_nonstrict_and_post_approval_mutation(toy: Path, tmp_path: Path):  # noqa: F811
    # Unrelated file outside write/read/protected/source/check/sibling scope
    write(toy, "notes/unrelated.txt", "dirty outside scope\n")

    # Non-strict mode: prepares cleanly and records outside_scope_dirty_paths + head_sha provenance
    s_ok, c_ok, w_ok, t_ok = implementation_ticket(toy, tmp_path / "nonstrict", ["good"], target="candidate")
    s_ok.prepare(c_ok, t_ok["id"], t_ok["version"], "prep-nonstrict")
    prepared = wait(s_ok, t_ok["id"])
    assert prepared["status"] == "awaiting_approval", prepared
    repo_state = prepared["repository_state"]
    assert repo_state["clean"] is True
    assert repo_state["outside_scope_dirty_paths"] == ["notes/unrelated.txt"]
    assert repo_state["head_sha"] == git(toy, "rev-parse", "HEAD").strip()
    lead_prompt = json.loads(w_ok["lead"].seen[0][0]["content"])
    assert lead_prompt["repository_state"]["outside_scope_dirty_paths"] == ["notes/unrelated.txt"]

    # Strict clean_repo=True: rejects even unrelated dirty files
    s_strict, c_strict, w_strict, _ = implementation_ticket(toy, tmp_path / "strict", ["good"], target="candidate")
    pkg_strict = json.loads(
        package(
            toy,
            tmp_path / "strict",
            roles={"drafter_model": "worker-test", "reviewer_model": "oracle-test", "merge_owner": "person"},
        ).read_text(encoding="utf-8")
    )
    t_strict = s_strict.create(
        c_strict,
        {
            "objective": "Strict clean repo",
            "owner": "person",
            "type": "implementation",
            "acceptance": ["passes"],
            "sources": [{"id": "a", "reason": "r", "tool": "read_project", "arguments": {"path": "src/toy/calc.py"}}],
            "budget": {"usd": 1, "seconds": 120, "calls": 10, "output_tokens": 2048},
            "completion_target": "candidate",
            "clean_repo": True,
            "repository": str(toy),
            "python": "python",
            "work_package": pkg_strict,
        },
        "strict-create",
    )
    done_strict = _prepare_and_check_blocked(s_strict, c_strict, t_strict)
    assert "notes/unrelated.txt" in done_strict["reason"]
    assert w_strict["lead"].calls == 0

    # Post-approval dirty write_target mutation is also caught in implement() before controller runs
    (toy / "src/toy/calc.py").write_text(CALC + "\n# dirtied after approval\n", encoding="utf-8")
    s_ok.approve(c_ok, prepared["id"], prepared["version"], prepared["proposal"]["sha256"], "approve-after-dirty")
    post = wait(s_ok, prepared["id"])
    assert post["status"] == "blocked", post
    assert "WORK_DIRTY_BASE" in post["reason"]
    assert w_ok["clerk"].calls == 0


# --- The remaining FND-29 bypasses ------------------------------------

def test_an_unreadable_repository_is_unknown_not_clean(tmp_path: Path):
    from resource_librarian.projects import repo_dirty_status
    plain = tmp_path / "not-a-repo"
    plain.mkdir()
    (plain / "a.txt").write_text("x", encoding="utf-8")
    state = repo_dirty_status(plain)
    assert state["dirty"] is None and state["status"] == "unknown" and state["reason"]


def test_implement_records_its_base_check(toy: Path, tmp_path: Path):  # noqa: F811
    from test_delegation_controller import prepared_and_approved
    service, ctx, _workers, ticket = implementation_ticket(toy, tmp_path, ["good"], target="candidate")
    done = prepared_and_approved(service, ctx, ticket)
    assert done["status"] == "completed", done
    state = done["implement_repository_state"]
    assert state["clean"] is True and state["head_drift"] is None
    assert state["head_sha"] == git(toy, "rev-parse", "HEAD").strip()


def test_head_moving_after_approval_is_recorded_at_implement(toy: Path, tmp_path: Path):  # noqa: F811
    """Drift does not block implement (landing refuses a moved target and keeps the candidate,
    test_target_moved_before_landing_blocks_and_keeps_the_candidate); it is recorded."""
    from test_delegation_controller import prepared_and_approved
    service, ctx, _workers, ticket = implementation_ticket(toy, tmp_path, ["good"], target="candidate")

    def commit_elsewhere():
        write(toy, "docs/later.md", "a commit made after the plan\n")
        git(toy, "add", "docs/later.md")
        git(toy, "commit", "-q", "-m", "later")

    done = prepared_and_approved(service, ctx, ticket, before_approval=commit_elsewhere)
    assert done["status"] == "completed", done
    drift = done["implement_repository_state"]["head_drift"]
    assert drift and drift["head"] == git(toy, "rev-parse", "HEAD").strip()


def test_a_relative_repository_is_refused_at_create(toy: Path, tmp_path: Path):  # noqa: F811
    """LH-3 2026-12-10: a project name in repository resolved against the Core's own folder."""
    service, ctx, _workers, ticket = implementation_ticket(toy, tmp_path, ["good"], target="candidate")
    spec = {**ticket["spec"], "repository": "Gate2-DevRepo"}
    spec.pop("execution_path", None)
    with pytest.raises(WorkError, match="full folder path"):
        service.create(ctx, spec, "relative-repo")
