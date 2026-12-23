"""Work records survive replay; replay never grants authority or re-dispatches."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import subprocess
import threading
import time

import pytest

from resource_librarian import tools  # noqa: F401
from resource_librarian.app import App
from resource_librarian.keys import KeyStore
from resource_librarian.model_invocation import InvocationRuntime
from resource_librarian.providers import OpenAICompatible, Reply
from resource_librarian.registry import Context, REGISTRY
from resource_librarian.work_context import Artifacts, assemble, check_extracts, discover
from resource_librarian.work_execution import land
from resource_librarian.work_ledger import WorkError, WorkLedger, digest
from resource_librarian.work_service import WorkService
from resource_librarian.init import init
from resource_librarian.vault import Vault


def spec():
    return {"objective": "Extract evidence", "owner": "person", "type": "research_extraction",
            "acceptance": ["a useful exact extract from every source"],
            "sources": [{"id": "a", "reason": "required evidence", "tool": "read_file",
                         "arguments": {"path": "evidence.txt"}}],
            "budget": {"usd": 1, "seconds": 60, "calls": 10, "output_tokens": 1024}}


def person(vault):
    return Context(tier="curate", vault=vault, extras={"caller_kind": "person"})


def test_create_is_durable_and_reconnect_idempotent(vault):
    a = Context(tier="contribute", vault=vault, session="old", extras={"caller_kind": "mcp"})
    b = Context(tier="contribute", vault=vault, session="new", extras={"caller_kind": "mcp"})
    first = WorkService(vault).create(a, spec(), "request")
    assert WorkService(vault).create(b, spec(), "request") == first
    assert WorkService(vault).get(first["id"])["status"] == "draft"
    assert len(WorkService(vault).list()["tickets"]) == 1
    with pytest.raises(WorkError, match="CONFLICT"):
        WorkService(vault).create(b, {**spec(), "objective": "different"}, "request")


def test_work_state_is_isolated_between_two_libraries(vault, tmp_path):
    second_root = tmp_path / "second-library"
    init(second_root, name="Second Test Vault")
    second_vault = Vault(second_root)
    first_core = App(vault, coordinate=True, keys=KeyStore(use_keyring=False), broker_timeout=5)
    second_core = App(second_vault, coordinate=True, keys=KeyStore(use_keyring=False),
                      broker_timeout=5)
    try:
        first_service, second_service = first_core._work_service(), second_core._work_service()

        first = first_service.create(person(vault), spec(), "same-request")
        second = second_service.create(person(second_vault), spec(), "same-request")

        assert first_service.ledger.path != second_service.ledger.path
        assert first_service.list()["tickets"] == [first_service.summary(first)]
        assert second_service.list()["tickets"] == [second_service.summary(second)]
        with pytest.raises(WorkError, match="unknown work ticket"):
            first_service.get(second["id"])
        with pytest.raises(WorkError, match="unknown work ticket"):
            second_service.get(first["id"])

        first_service.update(person(vault), first["id"], first["version"],
                             {"objective": "First library only"}, "first-library-edit")
        assert first_service.get(first["id"])["spec"]["objective"] == "First library only"
        assert second_service.get(second["id"])["spec"]["objective"] == spec()["objective"]
    finally:
        assert second_core.close_runtime() is True
        assert first_core.close_runtime() is True


def test_delete_sqlite_rebuilds_without_execution(vault):
    service = WorkService(vault)
    ticket = service.create(person(vault), spec(), "new")
    service.list()
    service.ledger.index.unlink()
    assert WorkService(vault).get(ticket["id"])["status"] == "draft"
    assert service.ledger.index.exists()
    assert not service._threads


def test_sqlite_rebuild_does_not_replay_uncertain_approved_work(vault):
    service = WorkService(vault)
    ticket = service.create(person(vault), spec(), "new")
    reservation = 0.125
    attempt = {"id": "attempt-uncertain", "role": "lead", "status": "uncertain",
               "reservation_usd": reservation, "cost_usd": None}
    service._record(ticket["id"], status="queued", approval={"by": "person"},
                    attempts=[attempt], usage={"calls": 1, "spent_usd": 0.0,
                                              "reserved_usd": reservation, "active_seconds": 0})
    before = service.get(ticket["id"])
    ledger_before = service.ledger.path.read_bytes()
    service.ledger.index.unlink()

    rebuilt = WorkLedger(vault).read()["tickets"][ticket["id"]]

    assert service.ledger.index.exists()
    assert service.ledger.path.read_bytes() == ledger_before
    assert rebuilt["status"] == "queued"
    assert rebuilt["approval"] == before["approval"]
    assert rebuilt["attempts"] == [attempt]
    assert rebuilt["usage"]["reserved_usd"] == reservation
    assert not service._threads


def test_sqlite_rebuild_does_not_restore_withdrawn_approval(vault):
    service = WorkService(vault)
    ticket = service.create(person(vault), spec(), "new")
    reservation = 0.125
    attempt = {"id": "attempt-uncertain", "role": "lead", "status": "uncertain",
               "reservation_usd": reservation, "cost_usd": None}
    service._record(ticket["id"], status="queued", approval={"by": "person"},
                    attempts=[attempt], usage={"calls": 1, "spent_usd": 0.0,
                                              "reserved_usd": reservation, "active_seconds": 0})
    approved_prefix = service.ledger.path.read_bytes()
    service._record(ticket["id"], status="running")
    service.ledger.path.write_bytes(approved_prefix)  # scratch-vault rewind
    reconciliation = service.ledger.reconcile("person", "test rewind before index rebuild")
    assert reconciliation["withdrawn"] == [ticket["id"]]
    before = service.get(ticket["id"])
    assert before["status"] == "blocked" and before["approval"] is None
    assert before["attempts"] == [attempt]
    assert before["usage"]["reserved_usd"] == reservation
    ledger_before = service.ledger.path.read_bytes()
    service.ledger.index.unlink()

    rebuilt = WorkLedger(vault).read()["tickets"][ticket["id"]]

    assert service.ledger.index.exists()
    assert service.ledger.path.read_bytes() == ledger_before
    assert rebuilt["status"] == "blocked" and rebuilt["approval"] is None
    assert rebuilt["attempts"] == [attempt]
    assert rebuilt["usage"]["reserved_usd"] == reservation
    assert not service._threads


def test_rewind_and_tampering_are_detected(vault):
    service = WorkService(vault)
    ticket = service.create(person(vault), spec(), "new")
    first = service.ledger.path.read_bytes()
    service.update(person(vault), ticket["id"], ticket["version"], {"objective": "new"}, "edit")
    service.ledger.path.write_bytes(first)
    # Reads keep working and say what is wrong; every mutation refuses.
    assert service.ledger.read()["integrity"].startswith("WORK_LEDGER_REWOUND")
    assert service.list()["tickets"][0]["id"] == ticket["id"]
    with pytest.raises(WorkError, match="REWOUND"):
        service.create(person(vault), spec(), "after-rewind")
    service.ledger.path.write_bytes(first.replace(b'Extract evidence', b'Changed evidence'))
    assert service.ledger.read()["integrity"].startswith("WORK_LEDGER_INTEGRITY")
    with pytest.raises(WorkError, match="INTEGRITY"):
        service.create(person(vault), spec(), "after-tamper")


def test_incomplete_tail_retained_and_no_append(vault):
    service = WorkService(vault)
    ticket = service.create(person(vault), spec(), "new")
    with service.ledger.path.open("ab") as f:
        f.write(b'{"partial":')
    damaged = service.ledger.path.read_bytes()
    with pytest.raises(WorkError, match="incomplete tail"):
        service.create(person(vault), spec(), "another")
    assert service.ledger.path.read_bytes() == damaged
    # The valid history stays readable while the tail waits for reconciliation.
    assert service.get(ticket["id"])["status"] == "draft"
    assert "incomplete tail" in service.ledger.events()["integrity"]


def test_reconcile_quarantines_a_damaged_tail_and_keeps_authority(vault):
    service = WorkService(vault)
    ticket = service.create(person(vault), spec(), "new")
    service._record(ticket["id"], approval={"by": "person"})
    with service.ledger.path.open("ab") as f:
        f.write(b'{"partial":')
    outcome = service.ledger.reconcile("person", "power cut during a write")
    assert outcome["reconciled"] and outcome["withdrawn"] == []
    quarantined = vault.root / outcome["quarantined"]
    assert quarantined.read_bytes() == b'{"partial":'
    assert service.ledger.read()["integrity"] == ""
    # An unacknowledged tail never held authority, so the approval stands.
    assert service.get(ticket["id"])["approval"] == {"by": "person"}
    assert service.create(person(vault), spec(), "after")["id"]
    events = [e for row in service.ledger.events()["events"] for e in row["events"]]
    assert any(e["type"] == "ledger_reconciled" and e["quarantined"] for e in events)
    assert service.ledger.reconcile("person", "again") == {"reconciled": False,
                                                            "detail": "the ledger is intact"}


def test_complete_malformed_ledger_record_quarantines_suffix_and_keeps_prefix(vault):
    service = WorkService(vault)
    ticket = service.create(person(vault), spec(), "new")
    prefix = service.ledger.path.read_bytes()
    damaged = b'{"sequence":2,"sha256":"not-a-valid-transaction"}\n'
    with service.ledger.path.open("ab") as handle:
        handle.write(damaged)

    assert service.get(ticket["id"])["status"] == "draft"
    assert "invalid record" in service.ledger.events()["integrity"]
    before_reconcile = service.ledger.path.read_bytes()
    with pytest.raises(WorkError, match="invalid record"):
        service.create(person(vault), spec(), "blocked-before-reconcile")
    assert service.ledger.path.read_bytes() == before_reconcile

    outcome = service.ledger.reconcile("person", "malformed complete suffix")
    assert outcome["reconciled"] and not outcome["withdrawn"]
    assert (vault.root / outcome["quarantined"]).read_bytes() == damaged
    rows = service.ledger.events()["events"]
    reconciled = [event for row in rows for event in row["events"]
                  if event["type"] == "ledger_reconciled"]
    assert reconciled[-1]["valid_sequence"] == 1
    assert service.ledger.path.read_bytes().startswith(prefix)
    assert service.get(ticket["id"])["status"] == "draft"
    assert not service._threads


def test_reconcile_after_rewind_withdraws_authority(vault):
    service = WorkService(vault)
    ticket = service.create(person(vault), spec(), "new")
    service._record(ticket["id"], status="queued", approval={"by": "person"})
    first = service.ledger.path.read_bytes()
    service._record(ticket["id"], status="running")
    service.ledger.path.write_bytes(first)
    outcome = service.ledger.reconcile("person", "restored an older vault")
    assert outcome["withdrawn"] == [ticket["id"]]
    restored = service.get(ticket["id"])
    assert restored["status"] == "blocked" and restored["approval"] is None
    assert "approve again" in restored["reason"]


def test_git_rewind_of_work_ledger_keeps_runtime_watermark_and_withdraws_authority(vault):
    root = str(vault.root)
    subprocess.run(["git", "init", "--quiet", root], check=True)
    subprocess.run(["git", "-C", root, "config", "user.name", "Librarian QA"], check=True)
    subprocess.run(["git", "-C", root, "config", "user.email", "qa@example.invalid"], check=True)

    service = WorkService(vault)
    ticket = service.create(person(vault), spec(), "new")
    service._record(ticket["id"], status="queued", approval={"by": "person"})
    ledger_rel = ".librarian/work/events.jsonl"
    subprocess.run(["git", "-C", root, "add", "-f", "--", ledger_rel], check=True)
    subprocess.run(["git", "-C", root, "commit", "--quiet", "--no-gpg-sign", "-m",
                    "approved work ledger prefix"], check=True)

    # Advance the runtime watermark past the committed Git snapshot, then
    # restore only the tracked ledger file to that older revision.
    service._record(ticket["id"], status="running")
    subprocess.run(["git", "-C", root, "checkout", "HEAD", "--", ledger_rel], check=True)
    assert service.ledger.read()["integrity"].startswith("WORK_LEDGER_REWOUND")
    assert service.get(ticket["id"])["approval"] == {"by": "person"}

    outcome = service.ledger.reconcile("person", "restored the prior Git version")
    assert outcome["withdrawn"] == [ticket["id"]]
    restored = service.get(ticket["id"])
    assert restored["status"] == "blocked" and restored["approval"] is None
    assert "approve again" in restored["reason"]


def test_missing_checkpoint_on_existing_history_needs_reconcile(vault):
    service = WorkService(vault)
    ticket = service.create(person(vault), spec(), "new")
    service.ledger.watermark.unlink()
    assert service.ledger.read()["integrity"].startswith("WORK_LEDGER_UNANCHORED")
    with pytest.raises(WorkError, match="UNANCHORED"):
        service.create(person(vault), spec(), "copied-vault")
    service.ledger.reconcile("person", "vault copied to a new machine")
    assert service.get(ticket["id"])["status"] == "draft"  # a draft holds no authority
    assert service.create(person(vault), spec(), "copied-vault")["id"]


def test_concurrent_request_is_single_transaction(vault):
    results = []
    def create():
        results.append(WorkService(vault).create(person(vault), spec(), "same"))
    threads = [threading.Thread(target=create) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(results) == 6 and len({r["id"] for r in results}) == 1
    assert len(WorkLedger(vault).path.read_text(encoding="utf-8").splitlines()) == 1


def test_concurrent_distinct_requests_commit_contiguous_ledger(vault):
    barrier = threading.Barrier(6)
    results = []

    def create(index):
        barrier.wait()
        results.append(WorkService(vault).create(person(vault), spec(), f"distinct-{index}"))

    threads = [threading.Thread(target=create, args=(index,)) for index in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    ledger = WorkLedger(vault)
    events = ledger.events()
    assert len(results) == 6 and len({row["id"] for row in results}) == 6
    assert not events.get("integrity")
    assert [row["sequence"] for row in events["events"]] == list(range(1, 7))
    assert len(ledger.read()["tickets"]) == 6


def test_stale_update_and_agent_approval_fail(vault):
    service = WorkService(vault)
    ticket = service.create(person(vault), spec(), "new")
    with pytest.raises(WorkError, match="VERSION"):
        service.update(person(vault), ticket["id"], 0, {"objective": "wrong"}, "edit")
    from resource_librarian.rules import Refusal
    with pytest.raises(Refusal):
        service.approve(Context(tier="contribute", vault=vault, extras={"caller_kind": "mcp"}),
                        ticket["id"], ticket["version"], "forged", "approve")


class Worker(OpenAICompatible):
    def __init__(self, model, answers, served=None):
        super().__init__(model=model, name="test", base_url="https://example.invalid/v1")
        self.answers, self.calls, self.seen, self.served = iter(answers), 0, [], served

    def chat_cancellable(self, system, messages, tools, max_tokens=4096, temperature=None, cancel=None):
        self.calls += 1
        self.seen.append(copy.deepcopy(messages))
        answer = next(self.answers)
        if isinstance(answer, Exception):
            raise answer
        reply = Reply(text=answer, model=self.served or self.model,
                      usage={"input_tokens": 100, "output_tokens": 100, "estimated_cost_usd": .001})
        reply.effective_request = {"model": self.model, "max_tokens": max_tokens}
        return reply


def configured(vault, answers=None):
    ctx = person(vault)
    workers = {"lead": Worker("lead-test", ["Plan: extract each source and verify it"]),
               "research_helper": Worker("worker-test", answers or [json.dumps({
                   "extracts": [{"source_id": "a", "quote": "Evidence is useful.", "locator": "line 1", "use": "supports finding"}],
                   "findings": ["supported"], "counterevidence": [], "gaps": []})]),
               "oracle": Worker("oracle-test", ['{"accepted":true,"coverage_complete":true,"findings":[]}']),
               "repair": Worker("doctor-test", [])}
    ctx.extras.update(invocation_runtime=InvocationRuntime(), work_route=lambda role, context: {
        "provider": workers[role], "rate_card": {"input_per_1m": 1, "output_per_1m": 1},
        "context_tokens": 100000, "output_tokens": 1024})
    service = WorkService(vault, context_factory=lambda: ctx)
    ctx.extras["work_service"] = service
    (vault.root / "evidence.txt").write_text("Evidence is useful.\n", encoding="utf-8")
    return service, ctx, workers


def wait(service, ticket_id):
    thread = service._threads.get(ticket_id)
    if thread:
        thread.join(30)
        assert not thread.is_alive()
    return service.get(ticket_id)


def test_real_ticket_research_chain(vault):
    service, ctx, workers = configured(vault)
    ticket = service.create(ctx, spec(), "new")
    service.prepare(ctx, ticket["id"], ticket["version"], "prepare")
    ticket = wait(service, ticket["id"])
    assert ticket["status"] == "awaiting_approval", ticket
    service.approve(ctx, ticket["id"], ticket["version"], ticket["proposal"]["sha256"], "approve")
    ticket = wait(service, ticket["id"])
    assert ticket["status"] == "completed", ticket
    assert ticket["outcome"] == "verified_extracts"
    assert ticket["usage"]["calls"] == 3
    assert ticket["usage"]["reserved_usd"] == pytest.approx(0)
    assert service.artifacts.get(ticket["result"])["review"]["accepted"]
    assert workers["research_helper"].calls == 1
    assert service.ledger.events(ticket["id"])["cursor"] > 1


def test_empty_final_recovers_once(vault):
    service, ctx, workers = configured(vault, ["", "final"])
    ticket = service.create(ctx, spec(), "new")
    assert service.call(ticket["id"], ctx, "research_helper", "system", "question", planning=True) == "final"
    assert workers["research_helper"].calls == 2
    assert service.get(ticket["id"])["usage"]["calls"] == 2


def test_unknown_call_cost_keeps_reservation(vault):
    from resource_librarian.providers import ProviderError
    service, ctx, _ = configured(vault, [ProviderError("timeout", category="provider_transient")])
    ticket = service.create(ctx, spec(), "new")
    with pytest.raises(ProviderError):
        service.call(ticket["id"], ctx, "research_helper", "system", "question", planning=True)
    t = service.get(ticket["id"])
    assert t["usage"]["reserved_usd"] > 0
    assert t["attempts"][0]["status"] == "uncertain"
    assert t["attempts"][0]["cost_usd"] is None


def test_confirmed_provider_release_closes_work_dispatch_owner(vault):
    from resource_librarian import usage_log
    from resource_librarian.model_invocation import InvocationRuntime
    from resource_librarian.providers import ProviderError

    service, ctx, _ = configured(
        vault, [ProviderError("local credentials refused", category="credentials")])
    ticket = service.create(ctx, spec(), "confirmed-release-closes-dispatch")
    vault.set_setting("budget", "ceiling_usd", 1.0)
    ctx.extras["invocation_runtime"] = InvocationRuntime(
        budget_vault=vault, cost_estimator=lambda *_args: 0.02)
    with pytest.raises(ProviderError, match="credentials refused"):
        service.call(ticket["id"], ctx, "research_helper", "system", "question", planning=True)

    rows = usage_log._read_reservation_entries(vault)
    assert [row["type"] for row in rows] == [
        "reserve", "dispatch", "release", "dispatch_finished"]
    assert usage_log._dispatch_active(vault, rows, rows[0]["id"]) is False


def test_original_text_and_all_source_gaps(vault):
    ctx = person(vault)
    (vault.root / "broken.py").write_text("def invalid(:\n", encoding="utf-8")
    sources = [{"id": "py", "reason": "review syntax", "arguments": {"path": "broken.py"}},
               {"id": "missing", "reason": "required", "arguments": {"path": "missing.ts"}}]
    result = assemble(ctx, sources)
    assert not result["complete"] and result["required_gaps"] == ["missing"]
    assert result["sources"][0]["parse_status"] == "parse_failed; original_text_available"
    assert result["sources"][0]["original_sha256"]


def test_secret_file_and_path_escape_never_supplied(vault):
    ctx = person(vault)
    (vault.root / ".env").write_text("secret", encoding="utf-8")
    result = assemble(ctx, [{"id": "env", "reason": "bad", "arguments": {"path": ".env"}},
                            {"id": "escape", "reason": "bad", "arguments": {"path": "../outside"}}])
    assert set(result["required_gaps"]) == {"env", "escape"}


def test_extract_coverage_and_verbatim_check():
    context = {"sources": [{"id": "a", "status": "supplied", "required": True, "text": "true passage"},
                            {"id": "b", "status": "supplied", "required": True, "text": "other"}]}
    errors = check_extracts(context, {"extracts": [{"source_id": "a", "quote": "invented", "locator": "line 1"}]})
    assert len(errors) == 3


def git(repo, *args):
    result = subprocess.run(["git", "-C", str(repo), "-c", "user.name=test", "-c",
                             "user.email=test@example.invalid", *args], check=True, capture_output=True, text=True)
    return result.stdout.strip()


def test_local_landing_preserves_candidate_when_target_dirty(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    (repo / "a.txt").write_text("base\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "base")
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-b", "candidate")
    (repo / "a.txt").write_text("candidate\n")
    git(repo, "commit", "-am", "candidate")
    candidate = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "main")
    (repo / "a.txt").write_text("person's dirty change\n")
    with pytest.raises(WorkError, match="dirty"):
        land(repo, candidate, "main", base)
    assert git(repo, "rev-parse", "main") == base
    assert git(repo, "rev-parse", "candidate") == candidate
    (repo / "a.txt").write_text("base\n")
    assert land(repo, candidate, "main", base)["outcome"] == "landed"
    assert land(repo, candidate, "main", base)["commit"] == candidate


def test_landing_refuses_a_moved_target_and_a_non_descendant(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    (repo / "a.txt").write_text("base\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "base")
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-b", "candidate")
    (repo / "a.txt").write_text("candidate\n")
    git(repo, "commit", "-am", "candidate")
    candidate = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "--orphan", "unrelated")
    git(repo, "commit", "-m", "unrelated root")
    unrelated = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "main")
    (repo / "b.txt").write_text("someone else\n")
    git(repo, "add", "b.txt")
    git(repo, "commit", "-m", "moved")
    with pytest.raises(WorkError, match="target moved"):
        land(repo, candidate, "main", base)
    moved = git(repo, "rev-parse", "main")
    with pytest.raises(WorkError, match="does not descend"):
        land(repo, unrelated, "main", moved)
    assert git(repo, "rev-parse", "main") == moved
    assert git(repo, "rev-parse", "candidate") == candidate


def test_artifact_integrity_and_read_result_paging(vault):
    ref = Artifacts(vault).put({"text": "x" * 3000})
    out = REGISTRY.call("read_result", {"handle": ref, "max_chars": 40}, person(vault))
    assert out["next_offset"] == 40 and not out["complete"]
    path = Artifacts(vault).folder / (ref[5:] + ".json")
    path.write_text("{}")
    with pytest.raises(WorkError, match="INTEGRITY"):
        Artifacts(vault).get(ref)


def test_approval_retry_cannot_dispatch_completed_work_again(vault):
    service, ctx, workers = configured(vault)
    ticket = service.create(ctx, spec(), "new")
    service.prepare(ctx, ticket["id"], ticket["version"], "prepare")
    planned = wait(service, ticket["id"])
    args = (ctx, ticket["id"], planned["version"], planned["proposal"]["sha256"], "approve")
    service.approve(*args)
    assert wait(service, ticket["id"])["status"] == "completed"
    service.approve(*args)
    time.sleep(.05)
    assert workers["research_helper"].calls == 1
    assert service.get(ticket["id"])["status"] == "completed"


def test_update_archives_old_completion_and_returns_to_planning(vault):
    service, ctx, _ = configured(vault)
    ticket = service.create(ctx, spec(), "new")
    ticket = service._record(ticket["id"], status="completed", result="work:" + "a" * 64,
                              outcome="verified_extracts", approval={"by": "person"})
    edited = service.update(ctx, ticket["id"], ticket["version"], {"objective": "A different result"}, "edit")
    assert edited["status"] == "planning" and edited["approval"] is None
    assert edited["result"] is None and edited["outcome"] == ""
    assert edited["generation"] == 2
    assert edited["prior_artifacts"][-1]["result"] == ticket["result"]


def test_missing_role_prevents_planning_spend(vault):
    service, ctx, workers = configured(vault)
    del workers["oracle"]
    ticket = service.create(ctx, spec(), "new")
    service.prepare(ctx, ticket["id"], ticket["version"], "prepare")
    blocked = wait(service, ticket["id"])
    assert blocked["status"] == "blocked" and "PREREQUISITES" in blocked["reason"]
    assert blocked["usage"]["calls"] == 0
    assert workers["lead"].calls == 0


def test_provider_429_retries_are_separate_settled_attempts(vault):
    from resource_librarian.providers import ProviderError
    error = ProviderError("rate limited", category="provider_rate_limited")
    error.status_code, error.retry_after = 429, 0
    service, ctx, worker = configured(vault, [error, "done"])
    ticket = service.create(ctx, spec(), "new")
    assert service.call(ticket["id"], ctx, "research_helper", "system", "prompt", planning=True) == "done"
    ticket = service.get(ticket["id"])
    assert ticket["usage"]["calls"] == 2
    assert ticket["usage"]["reserved_usd"] == 0
    assert ticket["attempts"][0]["cost_usd"] == 0
    assert len({a["round_id"] for a in ticket["attempts"]}) == 1


def test_bad_line_locator_is_not_accepted():
    context = {"sources": [{"id": "a", "status": "supplied", "required": True, "text": "first\ntrue quote"}]}
    errors = check_extracts(context, {"extracts": [{"source_id": "a", "quote": "true quote", "locator": "line 1"}]})
    assert errors and "locator" in errors[0]


def test_corrupt_derived_cache_is_rebuilt(vault):
    service = WorkService(vault)
    ticket = service.create(person(vault), spec(), "new")
    service.ledger.index.parent.mkdir(exist_ok=True, parents=True)
    service.ledger.index.write_bytes(b"not a database")
    assert service.get(ticket["id"])["id"] == ticket["id"]


def test_work_commission_survives_a_new_mcp_session(vault):
    from datetime import datetime, timedelta, timezone
    from resource_librarian.commissions import CommissionStore, inputs_digest
    service = WorkService(vault)
    ticket = service.create(person(vault), spec(), "new")
    store = CommissionStore(vault)
    grant = store.create(person(vault), process="work-ticket", inputs={
        "ticket_id": ticket["id"], "spec_sha256": digest(ticket["spec"])},
        permitted_decisions=[], allowed_tools=["work_approve"],
        expires_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(), step_budget=10,
        spend_ceiling_usd=1)
    for session in ("before", "after"):
        ctx = Context(tier="contribute", vault=vault, session=session,
            extras={"caller_kind": "mcp", "commission_id": grant["commission_id"], "work_ticket_id": ticket["id"]})
        assert store.authorize(ctx, process="work-ticket", tool="work_approve")
    once = store.consume(grant["commission_id"], request_id="attempt-1")
    twice = store.consume(grant["commission_id"], request_id="attempt-1")
    assert once["steps_used"] == twice["steps_used"] == 1


def test_work_role_gate_requires_three_intact_matching_observations(vault, tmp_path):
    from resource_librarian.hosts import QualificationStore
    from resource_librarian.work_qualification import require, CONTRACT
    store = QualificationStore(tmp_path / "qualifications.json")
    fp = {"compatibility": "fixture", "behavior": "fixture"}
    with pytest.raises(WorkError, match="three passing"):
        require(store, host_id="h", model="m", role="oracle", fingerprints=fp, effort="high")
    for repeat in range(1, 4):
        measured = {"role": "oracle", "model": "m", "configured_effort": "high", "passed": True, "repeat": repeat}
        reference = Artifacts(vault).put({"qualification": measured})
        store.record(host_id="h", model_id="m", role="oracle", level="L2", outcome="pass",
            compatibility_fingerprint="fixture", behavior_fingerprint="fixture", scenario=CONTRACT,
            artifact=str(Artifacts(vault).folder / (reference[5:] + ".json")), probe_validation=measured)
    assert len(require(store, host_id="h", model="m", role="oracle", fingerprints=fp, effort="high")) == 3


@pytest.mark.parametrize("repeat", range(3))
def test_six_source_research_repeated_without_coverage_loss(vault, repeat):
    service, ctx, workers = configured(vault)
    request = spec()
    request["sources"] = []
    extracts = []
    for i in range(6):
        name = f"source-{i}.txt"
        quote = f"Source {i} supplies independent evidence."
        (vault.root / name).write_text(quote + "\n", encoding="utf-8")
        request["sources"].append({"id": name, "reason": "required source", "arguments": {"path": name}})
        extracts.append({"source_id": name, "quote": quote, "locator": "line 1", "use": "relevant evidence"})
    workers["research_helper"].answers = iter([json.dumps({"extracts": extracts, "findings": [], "gaps": []})])
    ticket = service.create(ctx, request, f"repeat-{repeat}")
    service.prepare(ctx, ticket["id"], ticket["version"], "prepare")
    ticket = wait(service, ticket["id"])
    service.approve(ctx, ticket["id"], ticket["version"], ticket["proposal"]["sha256"], "approve")
    ticket = wait(service, ticket["id"])
    assert ticket["status"] == "completed", ticket
    result = service.artifacts.get(ticket["result"])
    assert len(result["extracts"]) == 6
    assert all(item["locator_verified"] for item in result["extracts"])


def test_six_source_research_retains_counterevidence_and_marks_unsupported_claim(vault):
    service, ctx, workers = configured(vault)
    request = spec()
    request["acceptance"] = ["retain exact source coverage, disagreement, and unsupported claims"]
    request["sources"] = []
    quotes = [
        "Trial A reported a 12% µg-adjusted improvement.",
        "Trial B reported a smaller improvement after six weeks.",
        "The cohort's outcome improved on the primary measure.",
        "Participants reported fewer symptoms — with wide uncertainty.",
        "Trial E found no measurable benefit for the primary outcome.",
        "No participants under 18 were enrolled.",
    ]
    for i, quote in enumerate(quotes):
        name = f"counter-source-{i}.txt"
        (vault.root / name).write_text(quote + "\n", encoding="utf-8")
        request["sources"].append({"id": f"s{i}", "reason": "required research source",
                                   "arguments": {"path": name}})
    valid = {
        "extracts": [{"source_id": f"s{i}", "quote": quote, "locator": "line 1",
                      "use": "reported outcome"} for i, quote in enumerate(quotes)],
        "findings": ["Trials A-D report some improvement; Trial E is direct counterevidence."],
        "counterevidence": [{"source_id": "s4", "quote": quotes[4], "locator": "line 1",
                             "against": "a universal benefit claim"}],
        "gaps": ["Effectiveness in children is unsupported; source s5 enrolled no participants under 18."],
    }
    unsafe = {**valid, "findings": [*valid["findings"], "The treatment is proven effective in children."],
              "counterevidence": [], "gaps": []}
    workers["lead"].answers = iter(["Plan: inspect all six sources and compare results."] * 2)
    workers["research_helper"].answers = iter([json.dumps(valid, ensure_ascii=False),
                                                json.dumps(unsafe, ensure_ascii=False)])
    workers["oracle"].answers = iter([
        '{"accepted":true,"coverage_complete":true,"findings":[]}',
        '{"accepted":false,"coverage_complete":false,"findings":["Counterevidence omitted; child efficacy is unsupported."]}',
    ])

    def run(request_key):
        ticket = service.create(ctx, request, request_key)
        service.prepare(ctx, ticket["id"], ticket["version"], "prepare")
        planned = wait(service, ticket["id"])
        service.approve(ctx, ticket["id"], planned["version"],
                        planned["proposal"]["sha256"], "approve")
        return wait(service, ticket["id"])

    accepted = run("counterevidence-complete")
    assert accepted["status"] == "completed", accepted
    result = service.artifacts.get(accepted["result"])
    assert len(result["source_coverage"]) == 6
    by_source = {row["source_id"]: row for row in result["source_coverage"]}
    assert by_source["s4"]["counterevidence"][0]["quote"] == quotes[4]
    assert "children is unsupported" in result["gaps"][0]
    assert all(item["locator_verified"] for item in result["extracts"])
    reviewed_prompt = json.dumps(workers["oracle"].seen[0], ensure_ascii=False)
    for quote in quotes:
        assert quote in reviewed_prompt
    assert "counterevidence" in reviewed_prompt and "children is unsupported" in reviewed_prompt

    rejected = run("counterevidence-omitted")
    assert rejected["status"] == "failed"
    assert "WORK_REVIEW_FAILED" in rejected["reason"]
    assert workers["research_helper"].calls == 2
    assert workers["oracle"].calls == 2


def test_restart_reuses_a_durable_result_without_another_worker(vault):
    service, ctx, workers = configured(vault)
    ticket = service.create(ctx, spec(), "new")
    service.prepare(ctx, ticket["id"], ticket["version"], "prepare")
    ticket = wait(service, ticket["id"])
    service.approve(ctx, ticket["id"], ticket["version"], ticket["proposal"]["sha256"], "approve")
    ticket = wait(service, ticket["id"])
    assert ticket["status"] == "completed"
    service._record(ticket["id"], status="validating")  # crash after durable result, before terminal event
    recovered = WorkService(vault, context_factory=lambda: ctx)
    ctx.extras["work_service"] = recovered
    recovered.recover()
    assert wait(recovered, ticket["id"])["status"] == "completed"
    assert workers["research_helper"].calls == 1 and workers["oracle"].calls == 1


# --- takeover 1B: invocation safety -------------------------------------------------

def transient(status):
    from resource_librarian.providers import ProviderError
    error = ProviderError(f"HTTP {status}", category="provider_transient")
    error.status_code, error.retry_after = status, 0
    return error


def test_uncertain_5xx_keeps_its_reservation_and_retry_needs_fresh_headroom(vault):
    service, ctx, workers = configured(vault, [transient(503), "done"])
    ticket = service.create(ctx, spec(), "new")
    assert service.call(ticket["id"], ctx, "research_helper", "system", "prompt", planning=True) == "done"
    t = service.get(ticket["id"])
    first, second = t["attempts"]
    assert first["status"] == "uncertain" and first["cost_usd"] is None
    assert t["usage"]["reserved_usd"] == pytest.approx(first["reservation_usd"])
    assert second["status"] == "settled"
    recovery = [e for row in service.ledger.events(ticket["id"])["events"] for e in row["events"]
                if e["type"] == "recovery"]
    assert recovery and recovery[0]["delivery"] == "uncertain" and recovery[0]["status_code"] == 503

    # With room for one reservation only, the uncertain attempt blocks the retry.
    service, ctx, workers = configured(vault, [transient(503), "never sent"])
    tight = spec()
    tight["budget"]["usd"] = 0.0035
    ticket = service.create(ctx, tight, "tight")
    with pytest.raises(WorkError, match="BUDGET_EXHAUSTED"):
        service.call(ticket["id"], ctx, "research_helper", "system", "prompt", planning=True)
    assert workers["research_helper"].calls == 1


def test_retry_deadline_counts_remaining_time_not_the_whole_budget(vault):
    error = transient(429)
    error.retry_after = 2
    service, ctx, workers = configured(vault, [error, "late"])
    ticket = service.create(ctx, spec(), "new")
    service._record(ticket["id"], usage={"spent_usd": 0.0, "reserved_usd": 0.0, "calls": 0,
                                         "active_seconds": 59})
    with pytest.raises(WorkError, match="TIME_BUDGET"):
        service.call(ticket["id"], ctx, "research_helper", "system", "prompt", planning=True)
    assert workers["research_helper"].calls == 1


def test_empty_final_recovery_reaches_the_message_path(vault):
    service, ctx, workers = configured(vault, ["", "final"])
    ticket = service.create(ctx, spec(), "new")
    asked = [{"role": "user", "content": "question"}]
    reply = service.call(ticket["id"], ctx, "research_helper", "system", "question", planning=True,
                         messages=asked, return_reply=True)
    assert reply.text == "final"
    first, second = workers["research_helper"].seen
    assert first == asked and second[:-1] == asked
    assert "previous response was empty" in second[-1]["content"]


def test_model_mismatch_is_marked_and_never_reused(vault):
    service, ctx, workers = configured(vault)
    workers["research_helper"] = Worker("worker-test", ['{"extracts": []}'], served="someone-else")
    ticket = service.create(ctx, spec(), "new")
    with pytest.raises(Exception, match="MODEL_IDENTITY|model"):
        service.call(ticket["id"], ctx, "research_helper", "system", "prompt", planning=True)
    attempt = service.get(ticket["id"])["attempts"][0]
    assert attempt["model_mismatch"] is True
    events = [e for row in service.ledger.events(ticket["id"])["events"] for e in row["events"]]
    assert any(e["type"] == "model_mismatch" and e["requested"] == "worker-test" for e in events)
    from resource_librarian.work_service import usable
    assert not usable(attempt)
    # A restart that recovers responses asks the right model again instead.
    workers["research_helper"] = Worker("worker-test", ["fresh"])
    service._record(ticket["id"], recover_response=True)
    assert service.call(ticket["id"], ctx, "research_helper", "system", "prompt", planning=True) == "fresh"


def commission_for(vault, ticket, ceiling):
    from datetime import datetime, timedelta, timezone
    from resource_librarian.commissions import CommissionStore
    store = CommissionStore(vault)
    grant = store.create(person(vault), process="work-ticket", inputs={
        "ticket_id": ticket["id"], "spec_sha256": digest(ticket["spec"])},
        permitted_decisions=[], allowed_tools=["work_prepare"],
        expires_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(), step_budget=10,
        spend_ceiling_usd=ceiling)
    return store, grant["commission_id"]


def commission_settlement_recovery_fixture(vault):
    import secrets

    service = WorkService(vault)
    ctx = person(vault)
    ticket = service.create(ctx, spec(), "commission-recovery-create-" + secrets.token_hex(8))
    store, commission = commission_for(vault, ticket, 1)
    attempt_id = "commission-attempt-recovery"
    store.consume(commission, request_id=attempt_id, spent_usd=0.02)
    ctx.extras["commission_id"] = commission
    service._save_context(ctx, ticket["id"])
    context = "work:" + "a" * 64
    proposal = {"sha256": "p" * 64}
    service._record(ticket["id"], status="blocked", context=context, proposal=proposal,
                    approval={"by": "person", "spec_sha256": digest(service.get(ticket["id"])["spec"]),
                              "context": context, "proposal_sha256": proposal["sha256"]},
                    attempts=[{"id": attempt_id, "role": "lead", "status": "settled",
                               "reservation_usd": 0.02, "cost_usd": 0.02,
                               "commission_settlement": {"state": "uncertain"}}],
                    effect_uncertainty={"error": "commission_settlement_uncertain",
                                        "request_id": attempt_id, "transition": "settle"},
                    usage={"calls": 1, "spent_usd": 0.02, "reserved_usd": 0,
                           "active_seconds": 0})
    current = service.get(ticket["id"])
    return service, ctx, store, current, context, proposal


@pytest.mark.parametrize("mutation", ["stale_version", "spec", "context", "proposal", "cancel", "unapproved"])
def test_resume_refuses_stale_authority_before_commission_recovery(vault, monkeypatch, mutation):
    from resource_librarian.commissions import CommissionStore

    service, ctx, _store, ticket, context, proposal = commission_settlement_recovery_fixture(vault)
    version = ticket["version"]
    passed_version = version
    if mutation == "stale_version":
        passed_version -= 1
    elif mutation == "spec":
        service._record(ticket["id"], spec={**ticket["spec"], "objective": "changed after approval"})
        passed_version = service.get(ticket["id"])["version"]
    elif mutation == "context":
        service._record(ticket["id"], context="work:" + "b" * 64)
        passed_version = service.get(ticket["id"])["version"]
    elif mutation == "proposal":
        service._record(ticket["id"], proposal={"sha256": "q" * 64})
        passed_version = service.get(ticket["id"])["version"]
    elif mutation == "cancel":
        service._record(ticket["id"], cancel_requested=True)
        passed_version = service.get(ticket["id"])["version"]
    elif mutation == "unapproved":
        service._record(ticket["id"], approval=None)
        passed_version = service.get(ticket["id"])["version"]

    settlements = []
    real_settle = CommissionStore.settle_spend_if_consumed

    def record_settlement(store_owner, commission_id, **kwargs):
        settlements.append((commission_id, kwargs))
        return real_settle(store_owner, commission_id, **kwargs)

    monkeypatch.setattr(CommissionStore, "settle_spend_if_consumed", record_settlement)
    expected_error = "WORK_VERSION_CONFLICT" if mutation == "stale_version" else (
        "WORK_APPROVAL_STALE" if mutation in {"spec", "context", "proposal"} else "WORK_RESUME_CANCELLED"
        if mutation == "cancel" else "only blocked approved")
    with pytest.raises(WorkError, match=expected_error):
        service.resume(ctx, ticket["id"], passed_version, "continue", "must-not-recover")
    assert settlements == []
    assert service.get(ticket["id"]).get("commission_recovery") is None


def test_resume_commission_recovery_is_version_claimed_and_does_not_resume_execution(vault, monkeypatch):
    from resource_librarian.commissions import CommissionStore

    service, ctx, store, ticket, _context, _proposal = commission_settlement_recovery_fixture(vault)
    calls = []
    real_settle = CommissionStore.settle_spend_if_consumed

    def mutate_before_claim(ticket_id, request_key, arguments, update, expected=None,
                            notes=None, *, return_created=False):
        if arguments.get("operation") == "commission_recovery_authorize":
            service._record(ticket_id, cancel_requested=True)
        return original_change(ticket_id, request_key, arguments, update, expected, notes,
                               return_created=return_created)

    original_change = service._change
    service._change = mutate_before_claim

    def count_settlement(store_owner, commission_id, **kwargs):
        calls.append((commission_id, kwargs))
        return real_settle(store_owner, commission_id, **kwargs)

    monkeypatch.setattr(CommissionStore, "settle_spend_if_consumed", count_settlement)
    with pytest.raises(WorkError, match="WORK_VERSION_CONFLICT"):
        service.resume(ctx, ticket["id"], ticket["version"], "continue", "racing-resume")
    assert calls == []
    assert service.get(ticket["id"])["cancel_requested"] is True

    service, ctx, store, ticket, _context, _proposal = commission_settlement_recovery_fixture(vault)
    launches = []
    monkeypatch.setattr(service, "_launch", lambda *args, **kwargs: launches.append(args))
    result = service.resume(ctx, ticket["id"], ticket["version"], "continue", "financial-only")
    assert result["financial_recovery"] == {
        "attempt_id": "commission-attempt-recovery", "state": "confirmed",
        "execution_resumed": False, "resume_version": result["version"],
    }
    assert result["status"] == "blocked"
    assert result["effect_uncertainty"] is None
    assert result["commission_recovery"]["state"] == "confirmed"
    assert launches == []
    commission = store._row(store._load(), ctx.extras["commission_id"])
    assert commission["spent_usd"] == pytest.approx(0.02)
    replay = service.resume(ctx, ticket["id"], ticket["version"], "continue", "financial-only")
    assert replay["financial_recovery"] == result["financial_recovery"]
    assert launches == []

    resumed = service.resume(ctx, ticket["id"], result["version"], "continue", "fresh-resume")
    assert resumed["status"] == "queued"
    assert len(launches) == 1


def test_commission_recovery_wait_releases_work_ledger_before_owner_callback(vault, monkeypatch):
    """The separate resume callback may wait for commission persistence without holding Work."""
    from resource_librarian.commissions import CommissionStore

    service, ctx, _store, ticket, _context, _proposal = commission_settlement_recovery_fixture(vault)
    commission_entered = threading.Event()
    release_commission = threading.Event()
    resume_results = []
    resume_errors = []
    observer_errors = []
    observer_done = threading.Event()
    launches = []
    monkeypatch.setattr(service, "_launch", lambda *args, **kwargs: launches.append(args))
    original_save = CommissionStore._save

    def held_commission_save(owner, data):
        commission_entered.set()
        if not release_commission.wait(5):
            raise AssertionError("test did not release the commission persistence owner")
        return original_save(owner, data)

    monkeypatch.setattr(CommissionStore, "_save", held_commission_save)

    def resume():
        try:
            resume_results.append(service.resume(
                ctx, ticket["id"], ticket["version"], "confirm settlement", "resume-callback-owner"))
        except BaseException as exc:
            resume_errors.append(exc)

    observer = WorkService(vault)

    def write_work_note():
        try:
            observer.note(ticket["id"], {"type": "while_commission_owner_waits"},
                          idempotency_key="commission-recovery-observer")
        except BaseException as exc:
            observer_errors.append(exc)
        finally:
            observer_done.set()

    resume_thread = threading.Thread(target=resume, name="commission-resume-owner")
    resume_thread.start()
    assert commission_entered.wait(5), "resume did not enter CommissionStore persistence"
    observer_thread = threading.Thread(target=write_work_note, name="work-ledger-observer")
    observer_thread.start()
    try:
        assert observer_done.wait(5), "WorkLedger remained held across the commission callback wait"
    finally:
        release_commission.set()
        resume_thread.join(10)
        observer_thread.join(10)

    assert not resume_thread.is_alive() and not observer_thread.is_alive()
    assert resume_errors == [] and observer_errors == []
    assert resume_results and resume_results[0]["financial_recovery"]["execution_resumed"] is False
    assert launches == []
    final = WorkService(vault).get(ticket["id"])
    assert final["commission_recovery"]["state"] == "confirmed"
    assert final["effect_uncertainty"] is None
    events = [event for row in observer.ledger.events(ticket["id"])["events"]
              for event in row["events"]]
    assert any(event["type"] == "while_commission_owner_waits" for event in events)


def test_identical_resume_cannot_launch_while_commission_confirmation_is_held(vault, monkeypatch):
    """A replay reaches the real launch gate while the first financial owner is paused."""
    from resource_librarian.commissions import CommissionStore
    from resource_librarian import usage_log
    from resource_librarian.work_ledger import WorkEffectUncertain

    service, ctx, _store, ticket, _context, _proposal = commission_settlement_recovery_fixture(vault)
    attempt = dict(ticket["attempts"][0])
    attempt.update(status="uncertain", reservation_usd=0.02)
    attempt["commission_applicability"] = "required"
    attempt["commission_id_sha256"] = digest(["work-commission", ctx.extras["commission_id"]])
    attempt.pop("cost_usd", None)
    ref = f"work:{ticket['id']}:{attempt['id']}"
    reservation = usage_log.reserve_budget(vault, estimate_usd=0.02, role="clerk",
                                           task="work", ref=ref)
    service._record(ticket["id"], attempts=[attempt],
                    effect_uncertainty={"error": "reservation_durability_uncertain",
                                        "reservation_id": reservation["id"],
                                        "transition": "settle"},
                    usage={"calls": 1, "spent_usd": 0, "reserved_usd": 0.02,
                           "active_seconds": 0})
    current = service.get(ticket["id"])
    evidence = service.record_reconciliation_evidence(
        ctx, ticket["id"], current["version"], attempt["id"],
        "The provider receipt confirms the original attempt and its cost.")["evidence"]
    rows = [{"attempt_id": attempt["id"], "disposition": "settled",
             "cost_usd": 0.02, "evidence": evidence}]

    entered_settlement, release_settlement = threading.Event(), threading.Event()
    launched, results, errors = [], [], []
    original_settle = CommissionStore.settle_spend_if_consumed

    def held_settle(owner, commission_id, **kwargs):
        entered_settlement.set()
        if not release_settlement.wait(5):
            raise AssertionError("test did not release commission confirmation")
        return original_settle(owner, commission_id, **kwargs)

    def worker(ticket_id, context, planning):
        launched.append(ticket_id)

    monkeypatch.setattr(CommissionStore, "settle_spend_if_consumed", held_settle)
    service._run = worker

    def resume_once():
        try:
            results.append(service.resume(ctx, ticket["id"], current["version"],
                                          "confirm original result", "same-resume-key", rows))
        except BaseException as exc:
            errors.append(exc)

    first = threading.Thread(target=resume_once, name="first-financial-resume")
    first.start()
    assert entered_settlement.wait(5), f"first resume did not reach commission confirmation: {errors!r}"
    pending = service.get(ticket["id"])
    assert pending["status"] == "blocked"
    assert pending["commission_launch_state"] == "pending"
    assert pending["commission_launch_pending_attempts"] == [attempt["id"]]
    with pytest.raises(WorkEffectUncertain) as refused:
        service.resume(ctx, ticket["id"], current["version"],
                       "confirm original result", "same-resume-key", rows)
    assert refused.value.effect_uncertainty["error"] == "commission_settlement_unconfirmed"
    assert launched == []
    release_settlement.set()
    first.join(10)
    assert not first.is_alive() and errors == []
    assert results and launched == [ticket["id"]]
    assert service.get(ticket["id"])["attempts"][0]["commission_settlement"]["state"] == "confirmed"
    service.close()


@pytest.mark.parametrize("intervening_hold", [
    "admin", "cancel", "spec", "approval", "generation", "effect",
])
def test_commission_confirmation_cannot_clear_an_unrelated_resume_hold(
        vault, monkeypatch, intervening_hold):
    from resource_librarian import usage_log
    from resource_librarian.commissions import CommissionStore

    service, ctx, _store, ticket, _context, _proposal = commission_settlement_recovery_fixture(vault)
    attempt = dict(ticket["attempts"][0])
    attempt.update(status="uncertain", reservation_usd=0.02)
    attempt["commission_applicability"] = "required"
    attempt["commission_id_sha256"] = digest(["work-commission", ctx.extras["commission_id"]])
    attempt.pop("cost_usd", None)
    reservation = usage_log.reserve_budget(
        vault, estimate_usd=0.02, role="clerk", task="work",
        ref=f"work:{ticket['id']}:{attempt['id']}")
    service._record(ticket["id"], attempts=[attempt],
                    effect_uncertainty={"error": "reservation_durability_uncertain",
                                        "reservation_id": reservation["id"],
                                        "transition": "settle"},
                    usage={"calls": 1, "spent_usd": 0, "reserved_usd": 0.02,
                           "active_seconds": 0})
    current = service.get(ticket["id"])
    evidence = service.record_reconciliation_evidence(
        ctx, ticket["id"], current["version"], attempt["id"],
        "The provider receipt confirms the original attempt and its cost.")["evidence"]
    rows = [{"attempt_id": attempt["id"], "disposition": "settled",
             "cost_usd": 0.02, "evidence": evidence}]
    launches = []
    service._run = lambda *args, **kwargs: launches.append(args)
    original_settle = CommissionStore.settle_spend_if_consumed

    def hold_during_confirmation(owner, commission_id, **kwargs):
        now = service.get(ticket["id"])
        changes = {}
        if intervening_hold == "admin":
            changes["reason"] = "independent administrative hold"
        elif intervening_hold == "cancel":
            changes.update(cancel_requested=True, reason="cancellation requested")
        elif intervening_hold == "spec":
            changes["pending_spec"] = {**now["spec"], "objective": "changed after approval"}
        elif intervening_hold == "approval":
            changes["approval"] = {**now["approval"], "proposal_sha256": "changed"}
        elif intervening_hold == "generation":
            changes["generation"] = now["generation"] + 1
        elif intervening_hold == "effect":
            changes["effect_uncertainty"] = {"error": "different_unknown_effect",
                                              "request_id": "other-attempt"}
        service._record(ticket["id"], **changes)
        return original_settle(owner, commission_id, **kwargs)

    monkeypatch.setattr(CommissionStore, "settle_spend_if_consumed", hold_during_confirmation)
    service.resume(ctx, ticket["id"], current["version"],
                   "confirm original result", "hold-test-" + intervening_hold, rows)
    final = service.get(ticket["id"])
    assert final["status"] == "blocked"
    assert final["block_cause"] == "other"
    assert launches == []
    if intervening_hold == "admin":
        assert final["reason"] == "independent administrative hold"
    elif intervening_hold == "cancel":
        assert final["cancel_requested"] is True
    elif intervening_hold == "approval":
        assert final["approval"]["proposal_sha256"] == "changed"
    elif intervening_hold == "spec":
        assert final["pending_spec"]["objective"] == "changed after approval"
    elif intervening_hold == "generation":
        assert final["generation"] == current["generation"] + 1
    elif intervening_hold == "effect":
        assert final["effect_uncertainty"]["error"] == "different_unknown_effect"


def test_commission_block_cause_prefers_typed_owner_and_decodes_legacy_tickets():
    from resource_librarian.work_service import _commission_block_owned

    assert _commission_block_owned({"reason": "commission confirmation pending"})
    assert _commission_block_owned({
        "reason": "commission settlement requires safe reconciliation: legacy uncertainty"})
    assert _commission_block_owned({
        "block_cause": "commission_settlement", "reason": "edited display text"})
    assert not _commission_block_owned({
        "block_cause": "other", "reason": "commission confirmation pending"})
    assert not _commission_block_owned({"block_cause": "", "reason": "commission confirmation pending"})


def test_independent_resume_processes_cannot_launch_before_commission_confirmation(vault, tmp_path):
    """The Work ledger and commission barrier coordinate real competing processes."""
    import sys
    from resource_librarian import usage_log
    from resource_librarian.commissions import CommissionStore

    service, ctx, _store, ticket, _context, _proposal = commission_settlement_recovery_fixture(vault)
    attempt = dict(ticket["attempts"][0])
    attempt.update(status="uncertain", reservation_usd=0.02)
    attempt["commission_applicability"] = "required"
    attempt["commission_id_sha256"] = digest(["work-commission", ctx.extras["commission_id"]])
    attempt.pop("cost_usd", None)
    ref = f"work:{ticket['id']}:{attempt['id']}"
    reservation = usage_log.reserve_budget(vault, estimate_usd=0.02, role="clerk",
                                           task="work", ref=ref)
    service._record(ticket["id"], attempts=[attempt],
                    effect_uncertainty={"error": "reservation_durability_uncertain",
                                        "reservation_id": reservation["id"],
                                        "transition": "settle"},
                    usage={"calls": 1, "spent_usd": 0, "reserved_usd": 0.02,
                           "active_seconds": 0})
    current = service.get(ticket["id"])
    evidence = service.record_reconciliation_evidence(
        ctx, ticket["id"], current["version"], attempt["id"],
        "Provider receipt confirms the original effect and cost.")["evidence"]
    args = {"ticket_id": ticket["id"], "version": current["version"],
            "resolution": "confirm original result", "request_key": "same-process-independent-key",
            "commission_id": ctx.extras["commission_id"],
            "reconciliation": [{"attempt_id": attempt["id"], "disposition": "settled",
                                "cost_usd": 0.02, "evidence": evidence}]}
    args_file = tmp_path / "resume-args.json"
    args_file.write_text(json.dumps(args), encoding="utf-8")
    entered = tmp_path / "commission-entered"
    release = tmp_path / "commission-release"
    dispatch_log = tmp_path / "effective-launches.log"
    script = r"""
import json, sys, time
from pathlib import Path
from resource_librarian.registry import Context
from resource_librarian.vault import Vault
from resource_librarian.commissions import CommissionStore
from resource_librarian.work_ledger import WorkEffectUncertain
from resource_librarian.work_service import WorkService

root, args_path, worker, entered, release, dispatch_log = sys.argv[1:]
root, args_path = Path(root), Path(args_path)
entered, release, dispatch_log = Path(entered), Path(release), Path(dispatch_log)
args = json.loads(args_path.read_text(encoding="utf-8"))
vault = Vault(root)
ctx = Context(tier="curate", vault=vault,
              extras={"caller_kind": "person", "commission_id": args["commission_id"]})
service = WorkService(vault)
original = CommissionStore.settle_spend_if_consumed
if worker == "first":
    def held(owner, commission_id, **kwargs):
        entered.write_text("entered", encoding="utf-8")
        deadline = time.monotonic() + 20
        while not release.exists() and time.monotonic() < deadline:
            time.sleep(.01)
        if not release.exists():
            raise RuntimeError("parent did not release commission barrier")
        return original(owner, commission_id, **kwargs)
    CommissionStore.settle_spend_if_consumed = held

def fake_worker(ticket_id, context, planning):
    with dispatch_log.open("a", encoding="utf-8") as out:
        out.write(worker + "\n")
        out.flush()

service._run = fake_worker
try:
    result = service.resume(ctx, args["ticket_id"], args["version"], args["resolution"],
                            args["request_key"], args["reconciliation"])
    if worker == "first":
        deadline = time.monotonic() + 5
        while (not dispatch_log.exists() or dispatch_log.stat().st_size == 0) \
                and time.monotonic() < deadline:
            time.sleep(.01)
    print(json.dumps({"ok": True, "status": result["status"]}))
except WorkEffectUncertain as exc:
    print(json.dumps({"blocked": exc.effect_uncertainty["error"]}))
service.close()
"""
    command = [sys.executable, "-B", "-c", script, str(vault.root), str(args_file)]
    first = subprocess.Popen(command + ["first", str(entered), str(release), str(dispatch_log)],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             cwd=str(Path(__file__).resolve().parents[1]))
    second = None
    try:
        deadline = time.monotonic() + 15
        while not entered.exists() and time.monotonic() < deadline and first.poll() is None:
            time.sleep(.01)
        assert entered.exists(), first.communicate(timeout=5)[1]
        second = subprocess.Popen(command + ["second", str(entered), str(release), str(dispatch_log)],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                  cwd=str(Path(__file__).resolve().parents[1]))
        second_out, second_err = second.communicate(timeout=20)
        assert second.returncode == 0, second_err
        assert json.loads(second_out) == {"blocked": "commission_settlement_unconfirmed"}
        assert not dispatch_log.exists()
    finally:
        release.write_text("release", encoding="utf-8")
        first_out, first_err = first.communicate(timeout=25)
        if second is not None and second.poll() is None:
            second.kill()
            second.communicate(timeout=5)
    assert first.returncode == 0, first_err
    assert json.loads(first_out) == {"ok": True, "status": "queued"}
    assert dispatch_log.read_text(encoding="utf-8").splitlines() == ["first"]
    service.close()


def test_blocked_financial_resume_recovers_and_launches_only_after_restart_confirmation(
        vault, tmp_path, monkeypatch):
    """A post-effect commission uncertainty remains non-launchable until fresh recovery."""
    import sys
    from resource_librarian import usage_log
    from resource_librarian.commissions import CommissionSettlementUncertain, CommissionStore
    from resource_librarian.work_ledger import WorkEffectUncertain

    service, ctx, _store, ticket, _context, _proposal = commission_settlement_recovery_fixture(vault)
    attempt = dict(ticket["attempts"][0])
    attempt.update(status="uncertain", reservation_usd=0.02)
    attempt["commission_applicability"] = "required"
    attempt["commission_id_sha256"] = digest(["work-commission", ctx.extras["commission_id"]])
    attempt.pop("cost_usd", None)
    reservation = usage_log.reserve_budget(
        vault, estimate_usd=0.02, role="clerk", task="work",
        ref=f"work:{ticket['id']}:{attempt['id']}")
    service._record(ticket["id"], attempts=[attempt],
                    effect_uncertainty={"error": "reservation_durability_uncertain",
                                        "reservation_id": reservation["id"], "transition": "settle"},
                    usage={"calls": 1, "spent_usd": 0, "reserved_usd": 0.02,
                           "active_seconds": 0})
    current = service.get(ticket["id"])
    evidence = service.record_reconciliation_evidence(
        ctx, ticket["id"], current["version"], attempt["id"],
        "Person confirmed the provider receipt and actual cost.")["evidence"]
    rows = [{"attempt_id": attempt["id"], "disposition": "settled",
             "cost_usd": 0.02, "evidence": evidence}]
    service._save_context(ctx, ticket["id"])
    original = CommissionStore.settle_spend_if_consumed

    def visible_then_uncertain(owner, commission_id, **kwargs):
        original(owner, commission_id, **kwargs)
        raise CommissionSettlementUncertain(kwargs["request_id"])

    monkeypatch.setattr(CommissionStore, "settle_spend_if_consumed", visible_then_uncertain)
    with pytest.raises(WorkEffectUncertain):
        service.resume(ctx, ticket["id"], current["version"], "confirm receipt", "restart-resume", rows)
    pending = service.get(ticket["id"])
    assert pending["status"] == "blocked"
    assert pending["commission_launch_state"] == "pending"
    assert pending["commission_launch_pending_attempts"] == [attempt["id"]]
    assert pending["attempts"][0]["commission_settlement"]["state"] == "uncertain"

    monkeypatch.setattr(CommissionStore, "settle_spend_if_consumed", original)
    launch_log = tmp_path / "recovered-launches.log"
    script = r"""
import os, sys, time
from pathlib import Path
from resource_librarian.vault import Vault
from resource_librarian.registry import Context
from resource_librarian.work_service import WorkService
root, log, commission_id = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
vault = Vault(root)
service = WorkService(vault, context_factory=lambda: Context(
    tier="curate", vault=vault,
    extras={"caller_kind": "person", "commission_id": commission_id}))
def fake_worker(ticket_id, context, planning):
    with log.open("a", encoding="utf-8") as out:
        out.write("launch\n")
        out.flush()
service._run = fake_worker
service.recover()
deadline = time.monotonic() + 5
while (not log.exists() or log.stat().st_size == 0) and time.monotonic() < deadline:
    time.sleep(.01)
print(service.list()["tickets"][0]["status"])
service.close()
"""
    restarted = subprocess.run([sys.executable, "-B", "-c", script,
                                str(vault.root), str(launch_log), ctx.extras["commission_id"]],
                               cwd=str(Path(__file__).resolve().parents[1]),
                               capture_output=True, text=True, timeout=20)
    assert restarted.returncode == 0, restarted.stderr
    assert restarted.stdout.strip() == "queued"
    assert launch_log.read_text(encoding="utf-8").splitlines() == ["launch"]
    final = WorkService(vault).get(ticket["id"])
    assert final["commission_launch_state"] == "confirmed"
    assert final["commission_launch_pending_attempts"] == []
    assert final["attempts"][0]["commission_settlement"]["state"] == "confirmed"
    service.close()


@pytest.mark.parametrize(("context_commission", "settlement", "error"), [
    ("", {"state": "uncertain"}, "commission_authority_missing"),
    ("wrong-commission", {"state": "confirmed", "cost_usd": 0.02},
     "commission_identity_mismatch"),
    ("right-commission", {"state": "uncertain"}, "commission_settlement_unconfirmed"),
])
def test_commission_launch_gate_requires_original_identity_and_confirmed_transition(
        vault, context_commission, settlement, error):
    from resource_librarian.work_ledger import WorkEffectUncertain

    service = WorkService(vault)
    original_id = "original-commission"
    ctx = person(vault)
    if context_commission:
        ctx.extras["commission_id"] = (original_id if context_commission == "right-commission"
                                        else context_commission)
    attempt = {"id": "attempt-gated", "status": "settled", "cost_usd": 0.02,
               "commission_applicability": "required",
               "commission_id_sha256": digest(["work-commission", original_id]),
               "commission_settlement": settlement}
    with pytest.raises(WorkEffectUncertain) as refused:
        service._require_commission_launch_ready({"attempts": [attempt]}, ctx)
    assert refused.value.effect_uncertainty["error"] == error
    service.close()


def test_commission_confirmed_non_consumption_is_recorded_and_launchable(vault):
    service = WorkService(vault)
    ctx = person(vault)
    ticket = service.create(ctx, spec(), "not-consumed-create")
    _store, commission_id = commission_for(vault, ticket, 1)
    ctx.extras["commission_id"] = commission_id
    attempt = {"id": "known-unsent-attempt", "status": "settled", "cost_usd": 0,
               "known_unsent": True, "failure": "", "commission_applicability": "required",
               "commission_id_sha256": digest(["work-commission", commission_id])}
    service._record(ticket["id"], attempts=[attempt])
    service._settle_commission_attempt(ctx, ticket["id"], attempt)
    saved = service.get(ticket["id"])["attempts"][0]
    assert saved["commission_settlement"] == {"state": "not_consumed", "cost_usd": 0}
    service._require_commission_launch_ready({"attempts": [saved]}, ctx)
    service.close()


@pytest.mark.parametrize("applicability,settlement,known_unsent,error", [
    ("not_applicable", {"state": "confirmed", "cost_usd": 0.02}, False,
     "commission_applicability_mismatch"),
    ("required", {"state": "not_consumed", "cost_usd": 0}, False,
     "commission_non_consumption_unproven"),
])
def test_commission_launch_gate_rejects_contradictory_applicability_and_unproven_nonconsumption(
        vault, applicability, settlement, known_unsent, error):
    from resource_librarian.work_ledger import WorkEffectUncertain

    service = WorkService(vault)
    commission_id = "commission-for-gate"
    ctx = person(vault)
    ctx.extras["commission_id"] = commission_id
    attempt = {"id": "attempt-contradictory-gate", "status": "settled", "cost_usd": 0.02,
               "commission_applicability": applicability,
               "commission_id_sha256": digest(["work-commission", commission_id]),
               "commission_settlement": settlement}
    if known_unsent:
        attempt["known_unsent"] = True
    with pytest.raises(WorkEffectUncertain) as refused:
        service._require_commission_launch_ready({"attempts": [attempt]}, ctx)
    assert refused.value.effect_uncertainty["error"] == error
    service.close()


def test_markerless_legacy_context_without_commission_key_remains_compatible(vault):
    service = WorkService(vault)
    ctx = person(vault)
    ticket = service.create(ctx, spec(), "legacy-context-no-commission-key")
    service._save_context(ctx, ticket["id"])
    context_path = service.ledger.runtime / f"{ticket['id']}.json"
    saved = json.loads(context_path.read_text(encoding="utf-8"))
    saved["extras"].pop("commission_id", None)  # historical context shape
    context_path.write_text(json.dumps(saved), encoding="utf-8")
    attempt = {"id": "legacy-attempt", "role": "lead", "status": "settled",
               "cost_usd": 0.02, "reservation_usd": 0.02}
    service._record(ticket["id"], status="queued", attempts=[attempt])

    # Before commission_id became explicit in every new context, the persisted writer
    # omitted the key when no commission was present. Keep that legitimate history usable.
    service._require_commission_launch_ready(service.get(ticket["id"]), ctx)
    service._settle_commission_attempt(ctx, ticket["id"], attempt)
    service._save_context(ctx, ticket["id"])
    saved = json.loads(context_path.read_text(encoding="utf-8"))
    assert saved["extras"]["commission_id"] == ""
    assert service.get(ticket["id"])["status"] == "queued"
    service.close()


def test_markerless_legacy_settlement_requires_saved_original_commission_identity(vault):
    from resource_librarian.work_ledger import WorkEffectUncertain

    service = WorkService(vault)
    ctx = person(vault)
    missing_context = service.create(ctx, spec(), "markerless-settlement-no-context")
    missing_attempt = {"id": "markerless-no-context", "role": "lead", "status": "settled",
                       "cost_usd": 0.02, "reservation_usd": 0.02}
    service._record(missing_context["id"], attempts=[missing_attempt])
    with pytest.raises(WorkEffectUncertain) as unresolved:
        service._settle_commission_attempt(ctx, missing_context["id"], missing_attempt)
    assert unresolved.value.effect_uncertainty["error"] == "commission_applicability_unresolved"

    ticket = service.create(ctx, spec(), "markerless-settlement-original-authority")
    store, commission_id = commission_for(vault, ticket, 1)
    original = person(vault)
    original.extras["commission_id"] = commission_id
    service._save_context(original, ticket["id"])
    attempt_id = "markerless-original-commission-request"
    store.consume(commission_id, request_id=attempt_id, spent_usd=0.02)
    attempt = {"id": attempt_id, "role": "lead", "status": "settled",
               "cost_usd": 0.02, "reservation_usd": 0.02}
    service._record(ticket["id"], attempts=[attempt])

    without_authority = person(vault)
    with pytest.raises(WorkEffectUncertain) as missing:
        service._settle_commission_attempt(without_authority, ticket["id"], attempt)
    assert missing.value.effect_uncertainty["error"] == "commission_authority_missing"
    wrong_authority = person(vault)
    wrong_authority.extras["commission_id"] = "different-commission"
    with pytest.raises(WorkEffectUncertain) as wrong:
        service._settle_commission_attempt(wrong_authority, ticket["id"], attempt)
    assert wrong.value.effect_uncertainty["error"] == "commission_identity_mismatch"

    service._settle_commission_attempt(original, ticket["id"], attempt)
    saved = service.get(ticket["id"])["attempts"][0]
    assert saved["commission_applicability"] == "required"
    assert saved["commission_settlement"] == {"state": "confirmed", "cost_usd": 0.02}
    service.close()


def test_markerless_legacy_attempt_without_context_cannot_launch(vault):
    from resource_librarian.work_ledger import WorkEffectUncertain

    service = WorkService(vault)
    ctx = person(vault)
    ticket = service.create(ctx, spec(), "legacy-applicability-unknown")
    attempt = {"id": "legacy-attempt-no-context", "role": "lead", "status": "settled",
               "cost_usd": 0.02, "reservation_usd": 0.02}
    service._record(ticket["id"], status="queued", intent_key="resume:legacy",
                    attempts=[attempt])
    with pytest.raises(WorkEffectUncertain) as refused:
        service._launch(ticket["id"], ctx, intent_key="resume:legacy")
    assert refused.value.effect_uncertainty["error"] == "commission_applicability_unresolved"
    assert service.get(ticket["id"])["status"] == "queued"
    with pytest.raises(WorkEffectUncertain) as save_refused:
        service._save_context(ctx, ticket["id"])
    assert save_refused.value.effect_uncertainty["error"] == "commission_applicability_unresolved"
    service.close()


def test_markerless_legacy_commission_identity_cannot_be_dropped_on_resume(vault):
    from resource_librarian.work_ledger import WorkEffectUncertain

    service = WorkService(vault)
    original = person(vault)
    original.extras["commission_id"] = "saved-original-commission"
    ticket = service.create(original, spec(), "legacy-commission-identity")
    service._save_context(original, ticket["id"])
    attempt = {"id": "legacy-commission-attempt", "role": "lead", "status": "settled",
               "cost_usd": 0.02, "reservation_usd": 0.02}
    service._record(ticket["id"], status="queued", intent_key="resume:legacy-commission",
                    attempts=[attempt])
    for caller_commission, error in (("", "commission_authority_missing"),
                                     ("wrong-commission", "commission_identity_mismatch")):
        caller = person(vault)
        if caller_commission:
            caller.extras["commission_id"] = caller_commission
        with pytest.raises(WorkEffectUncertain) as refused:
            service._launch(ticket["id"], caller, intent_key="resume:legacy-commission")
        assert refused.value.effect_uncertainty["error"] == error
        with pytest.raises(WorkEffectUncertain):
            service._save_context(caller, ticket["id"])
    saved = json.loads((service.ledger.runtime / f"{ticket['id']}.json").read_text(encoding="utf-8"))
    assert saved["extras"]["commission_id"] == "saved-original-commission"
    assert service.get(ticket["id"])["status"] == "queued"
    service.close()


def test_markerless_legacy_attempt_with_explicit_saved_no_commission_context_remains_compatible(vault):
    service = WorkService(vault)
    ctx = person(vault)
    ticket = service.create(ctx, spec(), "legacy-explicit-no-commission")
    service._save_context(ctx, ticket["id"])
    attempt = {"id": "legacy-uncommissioned-attempt", "role": "lead", "status": "settled",
               "cost_usd": 0.02, "reservation_usd": 0.02}
    service._record(ticket["id"], status="queued", attempts=[attempt])

    service._require_commission_launch_ready(service.get(ticket["id"]), ctx)
    saved = json.loads((service.ledger.runtime / f"{ticket['id']}.json").read_text(encoding="utf-8"))
    assert saved["extras"]["commission_id"] == ""
    assert service.get(ticket["id"])["status"] == "queued"
    service.close()


def test_commission_attempt_rejects_invalid_cost_before_financial_owner_call(vault):
    from resource_librarian.work_ledger import WorkEffectUncertain

    service = WorkService(vault)
    ctx = person(vault)
    ticket = service.create(ctx, spec(), "commission-invalid-cost")
    commission_id = "original-commission"
    ctx.extras["commission_id"] = commission_id
    attempt = {"id": "attempt-invalid-cost", "status": "settled", "cost_usd": float("nan"),
               "commission_applicability": "required",
               "commission_id_sha256": digest(["work-commission", commission_id])}
    with pytest.raises(WorkEffectUncertain) as refused:
        service._settle_commission_attempt(ctx, ticket["id"], attempt)
    assert refused.value.effect_uncertainty["error"] == "commission_cost_invalid"
    service.close()


def test_commission_spend_is_reserved_before_the_call_and_settled_after(vault):
    service, ctx, workers = configured(vault, ["done"])
    ticket = service.create(ctx, spec(), "new")
    store, commission = commission_for(vault, ticket, 1)
    ctx.extras["commission_id"] = commission
    assert service.call(ticket["id"], ctx, "research_helper", "system", "prompt", planning=True) == "done"
    row = store._row(store._load(), commission)
    assert row["spent_usd"] == pytest.approx(0.001)           # the provider's settled estimate


def test_commission_settlement_uncertainty_replays_without_provider_dispatch(vault, monkeypatch):
    from resource_librarian import coordination
    from resource_librarian.commissions import CommissionSettlementUncertain, CommissionStore

    service, ctx, workers = configured(vault, ["settled answer"])
    ticket = service.create(ctx, spec(), "commission-settlement-replay")
    store, commission = commission_for(vault, ticket, 1)
    ctx.extras["commission_id"] = commission
    real_save = CommissionStore._save
    real_change = service._change

    def persist_then_uncertain(store_owner, data):
        real_save(store_owner, data)
        raise OSError("simulated confirmation loss after durable replacement")

    def inject_after_work_settlement(ticket_id, key, arguments, *args, **kwargs):
        value = real_change(ticket_id, key, arguments, *args, **kwargs)
        if arguments.get("operation") == "settle":
            monkeypatch.setattr(CommissionStore, "_save", persist_then_uncertain)
        return value

    service._change = inject_after_work_settlement
    with pytest.raises(CommissionSettlementUncertain):
        service.call(ticket["id"], ctx, "research_helper", "system", "question",
                     planning=True, logical_slot="commission:replay")
    assert workers["research_helper"].calls == 1
    current = service.get(ticket["id"])
    assert current["attempts"][0]["status"] == "settled"
    assert current["attempts"][0]["commission_settlement"]["state"] == "uncertain"

    monkeypatch.setattr(CommissionStore, "_save", real_save)
    real_replace = coordination._replace_durable

    def fail_replay_confirmation(_temp, _destination):
        raise OSError("simulated replay confirmation failure")

    monkeypatch.setattr(coordination, "_replace_durable", fail_replay_confirmation)
    reopened = WorkService(vault)
    with pytest.raises(CommissionSettlementUncertain):
        reopened.call(ticket["id"], ctx, "research_helper", "system", "question",
                      planning=True, logical_slot="commission:replay")
    assert workers["research_helper"].calls == 1
    pending = reopened.get(ticket["id"])
    assert pending["attempts"][0]["commission_settlement"]["state"] == "uncertain"

    monkeypatch.setattr(coordination, "_replace_durable", real_replace)
    reopened = WorkService(vault)
    assert reopened.call(ticket["id"], ctx, "research_helper", "system", "question",
                         planning=True, logical_slot="commission:replay") == "settled answer"
    assert workers["research_helper"].calls == 1
    row = store._row(store._load(), commission)
    assert row["spent_usd"] == pytest.approx(0.001)
    assert reopened.get(ticket["id"])["attempts"][0]["commission_settlement"] == {
        "state": "confirmed", "cost_usd": 0.001,
    }


def test_work_reconciles_commission_after_actual_durable_sync_failure(vault, monkeypatch):
    """A lower-level commission sync failure stays typed through Work and restart."""
    from resource_librarian import coordination, commissions as commissions_module
    from resource_librarian.commissions import CommissionSettlementUncertain, CommissionStore

    service, ctx, workers = configured(vault, ["durable answer"])
    ticket = service.create(ctx, spec(), "commission-sync-restart")
    store, commission = commission_for(vault, ticket, 1)
    ctx.extras["commission_id"] = commission
    real_atomic_write = commissions_module.atomic_write_text
    real_fsync = coordination.os.fsync
    writes = 0

    def fail_settlement_sync(path, text, *args, **kwargs):
        nonlocal writes
        writes += 1
        if writes == 2:  # consume is durable before dispatch; settlement is the second save.
            monkeypatch.setattr(coordination.os, "fsync", lambda _fd: (_ for _ in ()).throw(
                OSError("actual commission settlement fsync failure")))
            try:
                return real_atomic_write(path, text, *args, **kwargs)
            finally:
                monkeypatch.setattr(coordination.os, "fsync", real_fsync)
        return real_atomic_write(path, text, *args, **kwargs)

    monkeypatch.setattr(commissions_module, "atomic_write_text", fail_settlement_sync)
    with pytest.raises(CommissionSettlementUncertain):
        service.call(ticket["id"], ctx, "research_helper", "system", "question",
                     planning=True, logical_slot="commission:sync-restart")
    assert workers["research_helper"].calls == 1
    saved = WorkService(vault).get(ticket["id"])
    assert saved["attempts"][0]["status"] == "settled"
    assert saved["attempts"][0]["commission_settlement"]["state"] == "uncertain"
    before = store._row(store._load(), commission)
    request_id = saved["attempts"][0]["id"]
    assert before["consumed_requests"][request_id][1] == pytest.approx(
        saved["attempts"][0]["reservation_usd"])
    assert before["consumed_requests"][request_id][1] > saved["attempts"][0]["cost_usd"]
    assert request_id not in before.get("settled_requests", [])

    monkeypatch.setattr(commissions_module, "atomic_write_text", real_atomic_write)
    reopened = WorkService(vault)
    assert reopened.call(ticket["id"], ctx, "research_helper", "system", "question",
                         planning=True, logical_slot="commission:sync-restart") == "durable answer"
    assert workers["research_helper"].calls == 1
    after = store._row(store._load(), commission)
    assert after["spent_usd"] == pytest.approx(0.001)
    assert after["settled_requests"] == [request_id]
    assert reopened.get(ticket["id"])["attempts"][0]["commission_settlement"] == {
        "state": "confirmed", "cost_usd": 0.001,
    }


def test_concurrent_work_commission_reconciliation_keeps_both_durable_attempts(vault, monkeypatch):
    from resource_librarian.commissions import CommissionStore

    service, ctx, _ = configured(vault)
    ticket = service.create(ctx, spec(), "concurrent-commission-reconcile")
    store, commission = commission_for(vault, ticket, 1)
    ctx.extras["commission_id"] = commission
    service._save_context(ctx, ticket["id"])
    attempts = []
    for attempt_id in ("attempt-left", "attempt-right"):
        store.consume(commission, request_id=attempt_id, spent_usd=0.02)
        attempts.append({"id": attempt_id, "role": "clerk", "status": "settled", "cost_usd": 0.01})
    service._record(ticket["id"], attempts=attempts)

    entered = threading.Barrier(2)
    settle = CommissionStore.settle_spend_if_consumed

    def concurrent_settle(owner, *args, **kwargs):
        entered.wait(timeout=5)
        return settle(owner, *args, **kwargs)

    monkeypatch.setattr(CommissionStore, "settle_spend_if_consumed", concurrent_settle)
    failures = []

    def reconcile(attempt):
        try:
            service._settle_commission_attempt(ctx, ticket["id"], attempt)
        except Exception as exc:
            failures.append(exc)

    workers = [threading.Thread(target=reconcile, args=(attempt,)) for attempt in attempts]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=5)
    assert all(not worker.is_alive() for worker in workers)
    assert failures == []
    current = service.get(ticket["id"])
    assert {row["id"] for row in current["attempts"] if row.get("commission_settlement", {}).get("state") == "confirmed"} == {
        "attempt-left", "attempt-right",
    }
    assert store._row(store._load(), commission)["spent_usd"] == pytest.approx(0.02)


def test_commission_ceiling_stops_the_call_before_it_is_sent(vault):
    from resource_librarian.rules import Refusal
    service, ctx, workers = configured(vault, ["never sent"])
    ticket = service.create(ctx, spec(), "new")
    _, commission = commission_for(vault, ticket, 0.000001)
    ctx.extras["commission_id"] = commission
    with pytest.raises(Refusal, match="spend ceiling"):
        service.call(ticket["id"], ctx, "research_helper", "system", "prompt", planning=True)
    assert workers["research_helper"].calls == 0


def fallback_setup(vault, fallback_model):
    from resource_librarian.providers import ProviderError
    service, ctx, workers = configured(vault, [ProviderError("unreachable", category="provider_transport")])
    workers["fallback"] = Worker(fallback_model, ["from the fallback"])
    def route(role, context, choice=None):
        provider = workers["fallback"] if choice else workers[role]
        return {"provider": provider, "rate_card": {"input_per_1m": 1, "output_per_1m": 1},
                "context_tokens": 100000, "output_tokens": 1024}
    ctx.extras["work_route"] = route
    request = spec()
    request["fallback_routes"] = {"research_helper": [{"host_id": "h", "model": fallback_model}]}
    ticket = service.create(ctx, request, "new")
    service._record(ticket["id"], readiness={"models": {"lead": "lead-test", "research_helper": "worker-test",
                                                         "oracle": "oracle-test", "repair": "doctor-test"}})
    return service, ctx, workers, ticket


def test_listed_fallback_route_takes_over_and_is_recorded(vault):
    service, ctx, workers, ticket = fallback_setup(vault, "fallback-test")
    assert service.call(ticket["id"], ctx, "research_helper", "system", "prompt",
                        planning=True) == "from the fallback"
    events = [e for row in service.ledger.events(ticket["id"])["events"] for e in row["events"]]
    changed = [e for e in events if e["type"] == "route_changed"]
    assert changed and changed[0]["from"] == "worker-test" and changed[0]["to"] == "fallback-test"
    assert [a["model"] for a in service.get(ticket["id"])["attempts"]] == ["worker-test", "fallback-test"]


def test_fallback_that_would_break_independence_is_skipped(vault):
    from resource_librarian.providers import ProviderError
    service, ctx, workers, ticket = fallback_setup(vault, "oracle-test")
    with pytest.raises(ProviderError, match="unreachable"):
        service.call(ticket["id"], ctx, "research_helper", "system", "prompt", planning=True)
    events = [e for row in service.ledger.events(ticket["id"])["events"] for e in row["events"]]
    assert any(e["type"] == "route_skipped" and "INDEPENDENCE" in e["reason"] for e in events)
    assert workers["fallback"].calls == 0


def test_effective_request_names_the_expectation_record():
    from types import SimpleNamespace
    from resource_librarian.model_invocation import _with_expectation
    plan = SimpleNamespace(expectation_id="deepinfra-glm-53", expectation_fingerprint="abc")
    assert _with_expectation(plan, {"model": "m"}) == {"model": "m", "expectation_id": "deepinfra-glm-53",
                                                       "expectation_fingerprint": "abc"}
    assert _with_expectation(plan, {}) == {}           # no receipt, no credit


def test_parse_status_never_claims_a_parse_that_did_not_run(vault):
    files = {"notes.md": "# Title\n\ntext\n", "app.ts": "const a: number = 1;\n",
             "view.tsx": "export const V = () => <div/>;\n", "data.json": '{"a": 1}\n',
             "ok.py": "x = 1\n", "plain.txt": "words\n"}
    for name, text in files.items():
        (vault.root / name).write_text(text, encoding="utf-8")
    result = assemble(person(vault), [{"id": n, "reason": "check", "arguments": {"path": n}} for n in files])
    status = {s["id"]: s["parse_status"] for s in result["sources"]}
    assert status["ok.py"] == "parsed_python" and status["data.json"] == "parsed_json"
    assert status["notes.md"] == status["plain.txt"] == "decoded_text; structure_not_parsed"
    assert status["app.ts"].startswith("not_parsed: no parser")
    assert status["view.tsx"].startswith("not_parsed: no parser")
    assert all(s["text"] for s in result["sources"])          # original text always delivered


def test_context_scope_override_secret_and_parse_results_are_explicit(vault):
    subprocess.run(["git", "init", "--quiet", str(vault.root)], check=True)
    (vault.root / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
    (vault.root / "ignored.txt").write_text("Explicitly selected ignored material.\n", encoding="utf-8")
    (vault.root / ".env").write_text("password=FAKE_SECRET_DO_NOT_ARCHIVE_9281\n", encoding="utf-8")
    (vault.root / "broken.py").write_text("def invalid(:\n", encoding="utf-8")
    (vault.root / "valid.py").write_text("value = 'ok'\n", encoding="utf-8")
    (vault.root / "app.ts").write_text("const label: string = '漢字 — 🙂';\n", encoding="utf-8")
    (vault.root / "view.tsx").write_text("export const V = () => <div>漢字🙂</div>;\n", encoding="utf-8")
    (vault.root / "notes.md").write_text("# Notes\n\nMultilingual: 漢字 — 🙂\n", encoding="utf-8")
    sources = [
        {"id": "ignored", "reason": "explicit selection", "arguments": {"path": "ignored.txt"}},
        {"id": "override", "reason": "verify an explicit exception", "ignored_override": "owner-selected fixture", "arguments": {"path": "ignored.txt"}},
        {"id": "secret", "reason": "should remain excluded", "arguments": {"path": ".env"}},
        *[{"id": name, "reason": "check parser and preserve original text", "arguments": {"path": name}}
          for name in ("broken.py", "valid.py", "app.ts", "view.tsx", "notes.md")],
    ]

    result = assemble(person(vault), sources)
    entries = {source["id"]: source for source in result["sources"]}

    assert not result["complete"] and set(result["required_gaps"]) == {"ignored", "secret"}
    assert entries["ignored"]["status"] == "missing"
    assert "ignored_override" in entries["ignored"]["gap"]
    assert entries["override"]["status"] == "supplied"
    assert entries["override"]["ignored_override"] == "owner-selected fixture"
    assert entries["override"]["text"] == "Explicitly selected ignored material.\n"
    assert entries["secret"]["status"] == "missing"
    assert "FAKE_SECRET_DO_NOT_ARCHIVE_9281" not in json.dumps(result)
    assert entries["broken.py"]["parse_status"] == "parse_failed; original_text_available"
    assert entries["broken.py"]["text"] == "def invalid(:\n"
    assert entries["valid.py"]["parse_status"] == "parsed_python"
    assert entries["app.ts"]["parse_status"].startswith("not_parsed: no parser")
    assert entries["view.tsx"]["parse_status"].startswith("not_parsed: no parser")
    assert entries["notes.md"]["parse_status"] == "decoded_text; structure_not_parsed"
    assert "漢字 — 🙂" in entries["app.ts"]["text"] and "漢字 — 🙂" in entries["notes.md"]["text"]


def test_oversized_source_is_split_into_parts_not_cut(vault):
    from resource_librarian.work_context import PART_CHARS
    lines = [f"line {i} " + "x" * 90 + "\n" for i in range(2 * PART_CHARS // 90)]
    text = "".join(lines)
    (vault.root / "big.txt").write_text(text, encoding="utf-8")
    result = assemble(person(vault), [{"id": "big", "reason": "all of it", "arguments": {"path": "big.txt"}}])
    assert result["complete"] and result["source_count"] == 1
    parent = result["sources"][0]
    parts = [s for s in result["sources"] if s.get("part_of") == "big"]
    assert parent["status"] == "split" and parent["parts"] == [p["id"] for p in parts]
    assert len(parts) >= 2 and "".join(p["text"] for p in parts) == text
    last = parts[-1]
    quote = last["text"].splitlines()[1]
    line_no = last["selected_lines"]["start"] + 1
    found = {"extracts": [{"source_id": last["id"], "quote": quote, "locator": f"line {line_no}"}]}
    assert check_extracts(result, found) == []                # any part covers its source
    assert check_extracts(result, {"extracts": []}) == ["missing useful extract: big"]


def test_context_reuse_needs_the_same_content_and_settings(vault):
    sources = [{"id": "a", "reason": "evidence", "arguments": {"path": "evidence.txt"}}]
    (vault.root / "evidence.txt").write_text("Evidence is useful.\n", encoding="utf-8")
    first = assemble(person(vault), sources)
    again = assemble(person(vault), sources)
    assert not first["reused"] and again["reused"]
    assert again["reference"] == first["reference"] and again["reuse_key"] == first["reuse_key"]
    (vault.root / "evidence.txt").write_text("Evidence changed.\n", encoding="utf-8")
    changed = assemble(person(vault), sources)
    assert not changed["reused"] and changed["reuse_key"] != first["reuse_key"]


def test_research_result_carries_a_source_coverage_ledger(vault):
    service, ctx, workers = configured(vault)
    ticket = service.create(ctx, spec(), "new")
    service.prepare(ctx, ticket["id"], ticket["version"], "prepare")
    planned = wait(service, ticket["id"])
    assert planned["context_reuse"]["key"]
    service.approve(ctx, ticket["id"], planned["version"], planned["proposal"]["sha256"], "approve")
    done = wait(service, ticket["id"])
    row, = service.artifacts.get(done["result"])["source_coverage"]
    assert row["source_id"] == "a" and row["status"] == "covered"
    assert row["extract"] == "Evidence is useful." and row["locator"]["start_char"] == 0
    assert row["finding"] == "supports finding"


def test_helper_findings_are_durable_as_each_lands(vault):
    service, ctx, workers = configured(vault, [
        "Helper finding: the evidence is useful.",
        json.dumps({"extracts": [{"source_id": "a", "quote": "Evidence is useful.", "locator": "line 1",
                                  "use": "supports finding"}],
                    "findings": ["supported"], "counterevidence": [], "gaps": []})])
    workers["research_helper"].output_token_limit = lambda requested, **kwargs: min(requested, 256)
    request = {**spec(), "execution_path": "helpers",
               "tasks": [{"id": "t1", "question": "What does the evidence say?", "source_ids": ["a"]}]}
    ticket = service.create(ctx, request, "new")
    service.prepare(ctx, ticket["id"], ticket["version"], "prepare")
    planned = wait(service, ticket["id"])
    service.approve(ctx, ticket["id"], planned["version"], planned["proposal"]["sha256"], "approve")
    done = wait(service, ticket["id"])
    assert done["status"] == "completed", done["reason"]
    events = [e for row in service.ledger.events(ticket["id"])["events"] for e in row["events"]]
    ready = [e for e in events if e["type"] == "finding_ready"]
    assert len(ready) == 1 and ready[0]["origin"] == "helper" and ready[0]["complete"]
    assert service.artifacts.get(ready[0]["reference"])
    assert workers["research_helper"].calls == 2
    assert any(attempt.get("logical_slot") == "helper:t1:call:1"
               for attempt in done["attempts"])
    helper_attempts = [attempt for attempt in done["attempts"]
                       if attempt["role"] == "research_helper"]
    assert helper_attempts and all(attempt["output_bound"] == 256 for attempt in helper_attempts)
    assert any(attempt.get("logical_slot") == "research:0"
               for attempt in done["attempts"])


def test_work_ticket_preserves_delegated_effect_uncertainty_across_restart(vault, monkeypatch):
    import importlib
    from resource_librarian.work_ledger import WorkEffectUncertain

    service, ctx, _ = configured(vault)
    request = {**spec(), "execution_path": "helpers",
               "tasks": [{"id": "t1", "question": "What does the evidence say?",
                          "source_ids": ["a"]}]}
    ticket = service.create(ctx, request, "delegated-uncertainty")
    service.prepare(ctx, ticket["id"], ticket["version"], "prepare")
    planned = wait(service, ticket["id"])
    delegate_module = importlib.import_module("resource_librarian.tools.delegate")
    monkeypatch.setattr(delegate_module, "delegate", lambda child, questions, tier=2: {
        "results": [{"error": "reservation_durability_uncertain", "effect_uncertain": True,
                     "reservation_id": "reservation-helper-17", "transition": "settle"}],
    })

    service.approve(ctx, ticket["id"], planned["version"], planned["proposal"]["sha256"], "approve")
    blocked = wait(service, ticket["id"])

    assert blocked["status"] == "blocked"
    assert blocked["reason"].startswith("WORK_EFFECT_UNCERTAIN: "), blocked
    identity = blocked["effect_uncertainty"]
    assert identity == {"code": "work_effect_uncertain", "state": "unresolved",
                        "error": "reservation_durability_uncertain", "effect_uncertain": True,
                        "reservation_id": "reservation-helper-17", "transition": "settle"}
    reopened = WorkService(vault).get(ticket["id"])
    assert reopened["status"] == "blocked" and reopened["effect_uncertainty"] == identity
    assert service.summary(reopened)["effect_uncertainty"] == identity
    from resource_librarian.registry import REGISTRY
    public = REGISTRY.call("work_get", {"ticket_id": ticket["id"]}, ctx)
    assert public["effect_uncertainty"] == identity
    blocked_resume = REGISTRY.call("work_resume", {
        "ticket_id": ticket["id"], "version": blocked["version"],
        "resolution": "retry", "request_key": "must-not-replay-mcp"}, ctx)
    assert blocked_resume["error"] == "work_effect_uncertain"
    assert blocked_resume["effect_uncertain"] is True
    assert blocked_resume["reconciliation"] == identity
    with pytest.raises(WorkEffectUncertain):
        service.resume(ctx, ticket["id"], blocked["version"], "retry", "must-not-replay")


def test_helper_logical_slot_survives_prevented_dispatch_and_work_restart(vault, monkeypatch):
    from resource_librarian.commissions import CommissionStore

    service, ctx, workers = configured(vault, ["answered after restart"])
    ticket = service.create(ctx, spec(), "helper-prevented-dispatch")
    _, commission = commission_for(vault, ticket, 1)
    ctx.extras["commission_id"] = commission
    slot = "helper:t-prevented:call:1"
    real_consume = CommissionStore.consume
    monkeypatch.setattr(CommissionStore, "consume", lambda *_args, **_kwargs: (_ for _ in ()).throw(
        OSError("commission reservation was not confirmed")))
    with pytest.raises(OSError, match="reservation was not confirmed"):
        service.call(ticket["id"], ctx, "research_helper", "system", "question",
                     planning=True, logical_slot=slot)
    first = service.get(ticket["id"])["attempts"][0]
    assert first["logical_slot"] == slot and first["status"] == "settled"
    assert "response_ref" not in first and workers["research_helper"].calls == 0

    monkeypatch.setattr(CommissionStore, "consume", real_consume)
    reopened = WorkService(vault)
    ctx.extras["work_service"] = reopened
    assert reopened.call(ticket["id"], ctx, "research_helper", "system", "question",
                         planning=True, logical_slot=slot) == "answered after restart"
    attempts = reopened.get(ticket["id"])["attempts"]
    assert [attempt["logical_slot"] for attempt in attempts] == [slot, slot]
    assert workers["research_helper"].calls == 1


def test_helper_logical_slot_reuses_successful_transport_retry_after_restart(vault):
    from resource_librarian.providers import ProviderError

    error = ProviderError("rate limited", category="provider_rate_limited")
    error.status_code, error.retry_after = 429, 0
    service, ctx, workers = configured(vault, [error, "retried answer"])
    ticket = service.create(ctx, spec(), "helper-answered-retry")
    slot = "helper:t-retry:call:1"
    assert service.call(ticket["id"], ctx, "research_helper", "system", "question",
                        planning=True, logical_slot=slot) == "retried answer"
    assert [a["logical_slot"] for a in service.get(ticket["id"])["attempts"]] == [slot, slot]

    reopened = WorkService(vault)
    ctx.extras["work_service"] = reopened
    assert reopened.call(ticket["id"], ctx, "research_helper", "system", "question",
                         planning=True, logical_slot=slot) == "retried answer"
    assert workers["research_helper"].calls == 2
    assert len(reopened.get(ticket["id"])["attempts"]) == 2


def test_helper_logical_slot_survives_fallback_reconstruction(vault):
    service, ctx, workers, ticket = fallback_setup(vault, "fallback-test")
    slot = "helper:t-fallback:call:1"
    assert service.call(ticket["id"], ctx, "research_helper", "system", "question",
                        planning=True, logical_slot=slot) == "from the fallback"
    attempts = service.get(ticket["id"])["attempts"]
    assert [attempt["logical_slot"] for attempt in attempts] == [slot, slot]
    assert [attempt["model"] for attempt in attempts] == ["worker-test", "fallback-test"]

    reopened = WorkService(vault)
    ctx.extras["work_service"] = reopened
    assert reopened.call(ticket["id"], ctx, "research_helper", "system", "question",
                         planning=True, logical_slot=slot) == "from the fallback"
    assert workers["research_helper"].calls == workers["fallback"].calls == 1
    assert len(reopened.get(ticket["id"])["attempts"]) == 2


def test_unknown_dispatch_blocks_reconstruction_of_the_same_helper_slot(vault):
    from resource_librarian.providers import ProviderError

    service, ctx, workers = configured(vault, [ProviderError("response lost", category="provider_transport")])
    ticket = service.create(ctx, spec(), "helper-unknown-dispatch")
    slot = "helper:t-unknown:call:1"
    with pytest.raises(ProviderError, match="response lost"):
        service.call(ticket["id"], ctx, "research_helper", "system", "question",
                     planning=True, logical_slot=slot)
    assert service.get(ticket["id"])["attempts"][0]["status"] == "uncertain"

    reopened = WorkService(vault)
    ctx.extras["work_service"] = reopened
    with pytest.raises(WorkError, match="WORK_ROUND_RECONCILIATION"):
        reopened.call(ticket["id"], ctx, "research_helper", "system", "question",
                      planning=True, logical_slot=slot)
    assert workers["research_helper"].calls == 1
    assert len(reopened.get(ticket["id"])["attempts"]) == 1


def test_work_helper_rounds_keep_identity_when_loop_fitting_trims_history(vault, monkeypatch):
    from resource_librarian.loop import Loop
    from resource_librarian.providers import ToolCall

    service, ctx, workers = configured(vault)
    worker = workers["research_helper"]
    worker.output_token_limit = lambda requested, **kwargs: min(requested, 256)
    final = json.dumps({"extracts": [{"source_id": "a", "quote": "Evidence is useful.",
                                      "locator": "line 1", "use": "supports finding"}],
                        "findings": ["supported"], "counterevidence": [], "gaps": []})
    responses = iter([
        Reply(tool_calls=[ToolCall("read-list", "list_files", {})], model=worker.model),
        Reply(text="Helper finding: the evidence is useful.", model=worker.model),
        Reply(text=final, model=worker.model),
    ])

    def fake_chat(*args, **kwargs):
        reply = next(responses)
        reply.usage = {"input_tokens": 100, "output_tokens": 100,
                       "estimated_cost_usd": .001}
        reply.effective_request = {"model": worker.model, "max_tokens": 256}
        return reply

    worker.chat_cancellable = fake_chat
    trim_reports = []
    helper_turns = []
    send = Loop.send

    def with_trimmed_history(loop, *args, **kwargs):
        if loop.ctx.extras.get("work_helper_task_id"):
            loop.context_limit = 13000
            loop.profile_output_budget = 256
            loop.messages = [
                {"role": "user", "content": "old original " + "a" * 1200},
                {"role": "assistant", "content": "first answer " + "b" * 1200},
                {"role": "user", "content": "large middle " + "c" * 6000},
                {"role": "assistant", "content": "second answer " + "d" * 6000},
                {"role": "user", "content": "large latest " + "e" * 6000},
                {"role": "assistant", "content": "third answer " + "f" * 6000},
            ]
        turn = send(loop, *args, **kwargs)
        if loop.ctx.extras.get("work_helper_task_id"):
            trim_reports.append(turn.request.get("trimmed_rounds", 0))
            helper_turns.append((turn.stopped, turn.error, turn.steps, turn.reply))
        return turn

    monkeypatch.setattr(Loop, "send", with_trimmed_history)
    request = {**spec(), "execution_path": "helpers",
               "tasks": [{"id": "t-trim", "question": "What does the evidence say?",
                          "source_ids": ["a"]}]}
    ticket = service.create(ctx, request, "trimmed-helper-rounds")
    service.prepare(ctx, ticket["id"], ticket["version"], "prepare")
    planned = wait(service, ticket["id"])
    service.approve(ctx, ticket["id"], planned["version"], planned["proposal"]["sha256"], "approve")
    done = wait(service, ticket["id"])
    assert done["status"] == "completed", (done["reason"], helper_turns)
    assert trim_reports and all(count > 0 for count in trim_reports), trim_reports
    slots = [attempt.get("logical_slot") for attempt in done["attempts"]
             if attempt["role"] == "research_helper"
             and attempt.get("logical_slot", "").startswith("helper:t-trim:")]
    assert slots == ["helper:t-trim:call:1", "helper:t-trim:call:2"]
    assert all(attempt["output_bound"] == 256 for attempt in done["attempts"]
               if attempt["role"] == "research_helper")


def test_trimmed_work_helper_reuses_same_invocation_after_process_restart(vault):
    """A fitted Loop replay must retain its pre-fit caller ordinal across restart."""
    import sys

    service, ctx, _ = configured(vault)
    request = {**spec(), "execution_path": "helpers",
               "fallback_routes": {"research_helper": [{"host_id": "h", "model": "fallback-test"}]},
               "tasks": [{"id": "t-restart", "question": "What does the evidence say?",
                          "source_ids": ["a"]}]}
    ticket = service.create(ctx, request, "trimmed-helper-restart")
    service.prepare(ctx, ticket["id"], ticket["version"], "prepare")
    planned = wait(service, ticket["id"])
    assert planned["status"] == "awaiting_approval", planned
    launch = service._launch
    service._launch = lambda *_args, **_kwargs: None
    service.approve(ctx, ticket["id"], planned["version"],
                    planned["proposal"]["sha256"], "approve")
    service._launch = launch

    script = r"""
import json
import os
from pathlib import Path
import runpy
import sys

from resource_librarian.loop import Loop
from resource_librarian.providers import ProviderError, Reply, ToolCall
from resource_librarian.vault import Vault
from resource_librarian.work_service import WorkService

tests, root, ticket, stage = sys.argv[1:]
fixture = runpy.run_path(tests)
vault = Vault(Path(root))
service, ctx, workers = fixture["configured"](vault)
worker = workers["research_helper"]
fallback = fixture["Worker"]("fallback-test", [])
workers["fallback"] = fallback
def route(role, context, choice=None):
    provider = fallback if choice else workers[role]
    return {"provider": provider, "rate_card": {"input_per_1m": 1, "output_per_1m": 1},
            "context_tokens": 100000, "output_tokens": 1024}
ctx.extras["work_route"] = route
worker.output_token_limit = lambda requested, **_kwargs: min(requested, 256)
final = json.dumps({"extracts": [{"source_id": "a", "quote": "Evidence is useful.",
                                  "locator": "line 1", "use": "supports finding"}],
                    "findings": ["supported"], "counterevidence": [], "gaps": []})
if stage == "first":
    limited = ProviderError("temporary rate limit", category="provider_rate_limited")
    limited.status_code, limited.retry_after = 429, 0
    answers = [limited, limited, limited]
    fallback_answers = [Reply(tool_calls=[ToolCall("read-list", "list_files", {})], model=fallback.model)]
else:
    answers = [Reply(text="Helper finding: the evidence is useful.", model=worker.model),
               Reply(text=final, model=worker.model)]
    fallback_answers = []

def install_fake(provider, provider_answers):
    def fake_chat(*_args, **kwargs):
        with (vault.root / "trimmed-helper-provider.log").open("ab") as handle:
            handle.write((provider.model + "\n").encode())
            handle.flush()
            os.fsync(handle.fileno())
        reply = provider_answers.pop(0)
        if isinstance(reply, Exception):
            raise reply
        reply.usage = {"input_tokens": 100, "output_tokens": 100, "estimated_cost_usd": .001}
        reply.effective_request = {"model": provider.model, "max_tokens": kwargs.get("max_tokens", 256)}
        return reply
    provider.chat_cancellable = fake_chat

install_fake(worker, answers)
install_fake(fallback, fallback_answers)
send = Loop.send
trim_history = [
    {"role": "user", "content": "old original " + "a" * 1200},
    {"role": "assistant", "content": "first answer " + "b" * 1200},
    {"role": "user", "content": "large middle " + "c" * 6000},
    {"role": "assistant", "content": "second answer " + "d" * 6000},
    {"role": "user", "content": "large latest " + "e" * 6000},
    {"role": "assistant", "content": "third answer " + "f" * 6000},
]

def force_trim(loop, *args, **kwargs):
    if loop.ctx.extras.get("work_helper_task_id"):
        loop.context_limit = 13000
        loop.profile_output_budget = 256
        loop.messages = list(trim_history)
    turn = send(loop, *args, **kwargs)
    if loop.ctx.extras.get("work_helper_task_id"):
        row = {"stopped": turn.stopped, "error": turn.error, "steps": turn.steps,
               "reply": turn.reply}
        with (vault.root / "trimmed-helper-turns.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row) + "\n")
    return turn

Loop.send = force_trim
service._load_context = lambda *_args, **_kwargs: ctx
if stage == "first":
    original_call = WorkService.call

    def exit_after_first_durable_answer(self, *args, **kwargs):
        slot = str(kwargs.get("logical_slot") or "")
        if slot.startswith("helper:t-restart:"):
            fitted_messages = kwargs.get("messages") or []
            (vault.root / "trimmed-helper-fitted-count.json").write_text(
                json.dumps({"fitted": len(fitted_messages), "original": len(trim_history), "slot": slot}),
                encoding="utf-8")
        result = original_call(self, *args, **kwargs)
        if slot.startswith("helper:t-restart:"):
            os._exit(73)
        return result

    WorkService.call = exit_after_first_durable_answer
    service._launch(ticket, ctx)
    fixture["wait"](service, ticket)
else:
    original_call = WorkService.call
    def record_resumed_call(self, *args, **kwargs):
        slot = str(kwargs.get("logical_slot") or "")
        try:
            result = original_call(self, *args, **kwargs)
        except Exception as exc:
            row = {"slot": slot, "error": type(exc).__name__ + ": " + str(exc)}
            with (vault.root / "trimmed-helper-call-events.jsonl").open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(row) + "\n")
            raise
        row = {"slot": slot, "result": type(result).__name__}
        with (vault.root / "trimmed-helper-call-events.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row) + "\n")
        return result
    WorkService.call = record_resumed_call
    service.recover()
    fixture["wait"](service, ticket)
"""

    def child(stage):
        return subprocess.run(
            [sys.executable, "-B", "-c", script, str(Path(__file__).resolve()),
             str(vault.root), ticket["id"], stage],
            capture_output=True, text=True, timeout=40,
        )

    interrupted = child("first")
    assert interrupted.returncode == 73, interrupted.stderr
    fitted = json.loads((vault.root / "trimmed-helper-fitted-count.json").read_text(encoding="utf-8"))
    assert fitted["fitted"] < fitted["original"], fitted
    assert fitted["slot"] == "helper:t-restart:call:1"
    restarted = child("restart")
    assert restarted.returncode == 0, restarted.stderr

    done = WorkService(vault).get(ticket["id"])
    call_events = (vault.root / "trimmed-helper-call-events.jsonl").read_text(encoding="utf-8")
    observed_calls = [json.loads(line) for line in call_events.splitlines()]
    assert done["status"] == "completed", (done.get("reason"), call_events)
    assert [row["slot"] for row in observed_calls[:2]] == [
        "helper:t-restart:call:1", "helper:t-restart:call:2"]
    assert all("error" not in row for row in observed_calls)
    loop_turns = [json.loads(line) for line in
                  (vault.root / "trimmed-helper-turns.jsonl").read_text(encoding="utf-8").splitlines()]
    assert loop_turns and all(not row["stopped"] for row in loop_turns)
    slots = [attempt.get("logical_slot") for attempt in done["attempts"]
             if attempt["role"] == "research_helper"
             and attempt.get("logical_slot", "").startswith("helper:t-restart:")]
    assert slots == ["helper:t-restart:call:1"] * 4 + ["helper:t-restart:call:2"]
    helper_attempts = [attempt for attempt in done["attempts"]
                       if attempt["role"] == "research_helper"
                       and attempt.get("logical_slot", "").startswith("helper:t-restart:")]
    assert [attempt["route_index"] for attempt in helper_attempts[:4]] == [0, 0, 0, 1]
    assert [attempt["transport_attempt"] for attempt in helper_attempts[:4]] == [0, 1, 2, 0]
    assert [attempt["model"] for attempt in helper_attempts[:4]] == [
        "worker-test", "worker-test", "worker-test", "fallback-test"]
    assert all(attempt["status"] == "settled" for attempt in helper_attempts)
    assert len({attempt["call_id"] for attempt in helper_attempts[:4]}) == 1
    assert all(attempt["reservation_usd"] > 0 and attempt["cost_usd"] is not None
               for attempt in helper_attempts)
    assert done["usage"]["calls"] == len(done["attempts"])
    assert done["usage"]["reserved_usd"] == pytest.approx(0)
    provider_calls = (vault.root / "trimmed-helper-provider.log").read_bytes().splitlines()
    assert provider_calls == [b"worker-test"] * 3 + [b"fallback-test", b"worker-test", b"worker-test"]


def test_real_helper_unknown_dispatch_survives_process_restart_without_replay(vault):
    """A production Loop ordinal with unknown delivery remains blocked after restart."""
    import sys

    service, ctx, _ = configured(vault)
    request = {**spec(), "execution_path": "helpers",
               "tasks": [{"id": "t-unknown", "question": "What does the evidence say?",
                          "source_ids": ["a"]}]}
    ticket = service.create(ctx, request, "real-helper-unknown-dispatch")
    service.prepare(ctx, ticket["id"], ticket["version"], "prepare")
    planned = wait(service, ticket["id"])
    launch = service._launch
    service._launch = lambda *_args, **_kwargs: None
    service.approve(ctx, ticket["id"], planned["version"], planned["proposal"]["sha256"], "approve")
    service._launch = launch

    script = r"""
import os
from pathlib import Path
import runpy
import sys

from resource_librarian.providers import ProviderError
from resource_librarian.vault import Vault
from resource_librarian.work_service import WorkService

tests, root, ticket, stage = sys.argv[1:]
fixture = runpy.run_path(tests)
vault = Vault(Path(root))
service, ctx, workers = fixture["configured"](vault)
worker = workers["research_helper"]
if stage == "first":
    def lost_response(*_args, **_kwargs):
        with (vault.root / "unknown-dispatch.log").open("ab") as handle:
            handle.write(b"dispatch\n")
            handle.flush()
            os.fsync(handle.fileno())
        raise ProviderError("response lost after dispatch", category="provider_transient")
    worker.chat_cancellable = lost_response
    original_call = WorkService.call
    def exit_after_uncertain(self, *args, **kwargs):
        try:
            return original_call(self, *args, **kwargs)
        except ProviderError:
            slot = str(kwargs.get("logical_slot") or "")
            (vault.root / "unknown-helper-slot.txt").write_text(slot, encoding="utf-8")
            os._exit(74)
    WorkService.call = exit_after_uncertain
    service._launch(ticket, ctx)
    fixture["wait"](service, ticket)
else:
    service.recover()
    fixture["wait"](service, ticket)
"""

    def child(stage):
        return subprocess.run([sys.executable, "-B", "-c", script, str(Path(__file__).resolve()),
                               str(vault.root), ticket["id"], stage],
                              capture_output=True, text=True, timeout=40)

    interrupted = child("first")
    assert interrupted.returncode == 74, interrupted.stderr
    assert (vault.root / "unknown-helper-slot.txt").read_text(encoding="utf-8") == \
        "helper:t-unknown:call:1"
    assert len((vault.root / "unknown-dispatch.log").read_bytes().splitlines()) == 1

    restarted = child("restart")
    assert restarted.returncode == 0, restarted.stderr
    saved = WorkService(vault).get(ticket["id"])
    assert saved["status"] == "blocked"
    helper_attempts = [attempt for attempt in saved["attempts"] if attempt["role"] == "research_helper"]
    assert len(helper_attempts) == 1
    assert helper_attempts[0]["logical_slot"] == "helper:t-unknown:call:1"
    assert helper_attempts[0]["status"] == "uncertain"
    assert saved["usage"]["reserved_usd"] > 0
    assert saved["usage"]["calls"] == len(saved["attempts"])
    assert len(saved["attempts"]) == 2  # the separate lead planning attempt plus one helper effect.
    assert len((vault.root / "unknown-dispatch.log").read_bytes().splitlines()) == 1


def test_real_helper_prevented_invocation_restarts_at_generated_first_ordinal(vault):
    """Context refusal before dispatch does not consume or replay a helper round."""
    import sys

    service, ctx, _ = configured(vault)
    request = {**spec(), "execution_path": "helpers",
               "tasks": [{"id": "t-prevented", "question": "What does the evidence say?",
                          "source_ids": ["a"]}]}
    ticket = service.create(ctx, request, "real-helper-prevented-invocation")
    service.prepare(ctx, ticket["id"], ticket["version"], "prepare")
    planned = wait(service, ticket["id"])
    launch = service._launch
    service._launch = lambda *_args, **_kwargs: None
    service.approve(ctx, ticket["id"], planned["version"], planned["proposal"]["sha256"], "approve")
    service._launch = launch

    script = r"""
import json
import os
from pathlib import Path
import runpy
import sys

from resource_librarian.loop import Loop
from resource_librarian.vault import Vault

tests, root, ticket, stage = sys.argv[1:]
fixture = runpy.run_path(tests)
vault = Vault(Path(root))
service, ctx, _workers = fixture["configured"](vault)
final = json.dumps({"extracts": [{"source_id": "a", "quote": "Evidence is useful.",
                                  "locator": "line 1", "use": "supports finding"}],
                    "findings": ["supported"], "counterevidence": [], "gaps": []})
_workers["research_helper"].answers = iter([final] * 12)
original_send = Loop.send
def stop_before_dispatch(loop, *args, **kwargs):
    helper = bool(loop.ctx.extras.get("work_helper_task_id"))
    if helper and stage == "first":
        loop.context_limit = 1
    turn = original_send(loop, *args, **kwargs)
    if helper and stage == "first":
        (vault.root / "prevented-helper-turn.json").write_text(json.dumps({
            "stopped": turn.stopped, "steps": turn.steps, "slot_counter": loop._work_invocation_ordinal
        }), encoding="utf-8")
        os._exit(75)
    return turn
Loop.send = stop_before_dispatch
if stage == "first":
    service._launch(ticket, ctx)
    fixture["wait"](service, ticket)
else:
    service.recover()
    fixture["wait"](service, ticket)
    (vault.root / "prevented-helper-dispatch-count.txt").write_text(
        str(_workers["research_helper"].calls), encoding="utf-8")
"""

    def child(stage):
        return subprocess.run([sys.executable, "-B", "-c", script, str(Path(__file__).resolve()),
                               str(vault.root), ticket["id"], stage],
                              capture_output=True, text=True, timeout=40)

    interrupted = child("first")
    assert interrupted.returncode == 75, interrupted.stderr
    prevented = json.loads((vault.root / "prevented-helper-turn.json").read_text(encoding="utf-8"))
    assert prevented["stopped"] == "context_budget"
    assert prevented["slot_counter"] == 0
    assert not (vault.root / "prevented-provider.log").exists()

    restarted = child("restart")
    assert restarted.returncode == 0, restarted.stderr
    done = WorkService(vault).get(ticket["id"])
    assert done["status"] == "completed", done.get("reason")
    helper_attempts = [attempt for attempt in done["attempts"] if attempt["role"] == "research_helper"]
    assert helper_attempts
    assert helper_attempts[0]["logical_slot"] == "helper:t-prevented:call:1"
    assert all(attempt["status"] == "settled" for attempt in helper_attempts)
    assert done["usage"]["reserved_usd"] == pytest.approx(0)
    dispatch_count = int((vault.root / "prevented-helper-dispatch-count.txt").read_text(encoding="utf-8"))
    assert dispatch_count == len(helper_attempts)
    assert done["usage"]["calls"] == len(done["attempts"])


def test_helper_loop_cap_reaches_work_and_deepinfra_terminal(vault, monkeypatch):
    """The helper's Loop allowance must survive Work metering and final rendering."""
    from io import BytesIO
    from resource_librarian import providers

    model = "Qwen/Qwen3-32B"
    endpoint = OpenAICompatible("https://api.deepinfra.com/v1/openai", model=model,
                                name="deepinfra")
    final = json.dumps({"extracts": [{"source_id": "a", "quote": "Evidence is useful.",
                                      "locator": "line 1", "use": "supports finding"}],
                        "findings": ["supported"], "counterevidence": [], "gaps": []})
    replies = iter(["Helper finding: the evidence is useful.", final])
    bodies = []

    class Terminal:
        def open(self, request, timeout):
            bodies.append(json.loads(request.data))
            response = {"model": model,
                        "choices": [{"message": {"role": "assistant", "content": next(replies)},
                                     "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 100, "completion_tokens": 50}}
            return BytesIO(json.dumps(response).encode("utf-8"))

    monkeypatch.setattr(providers.urllib.request, "build_opener", lambda *args, **kwargs: Terminal())
    service, ctx, workers = configured(vault)
    workers["research_helper"] = endpoint
    rate_card = {"input_per_1m": 0.08, "output_per_1m": 0.28}
    ctx.extras["work_route"] = lambda role, context: {
        "provider": workers[role], "rate_card": rate_card,
        "context_tokens": 40_960, "output_tokens": 20_000}
    estimated_outputs = []

    def estimate(plan, payload):
        if plan.model_id == model:
            estimated_outputs.append(payload.max_tokens)
        return 0.001

    vault.set_setting("budget", "ceiling_usd", 1.0)
    ctx.extras["invocation_runtime"] = InvocationRuntime(budget_vault=vault,
                                                          cost_estimator=estimate)
    request = {**spec(), "budget": {**spec()["budget"], "output_tokens": 20_000},
               "execution_path": "helpers",
               "tasks": [{"id": "t1", "question": "What does the evidence say?",
                          "source_ids": ["a"]}]}
    ticket = service.create(ctx, request, "deepinfra-helper-budget")
    service.prepare(ctx, ticket["id"], ticket["version"], "prepare")
    planned = wait(service, ticket["id"])
    service.approve(ctx, ticket["id"], planned["version"], planned["proposal"]["sha256"], "approve")
    done = wait(service, ticket["id"])

    assert done["status"] == "completed", (done["reason"], bodies, estimated_outputs,
        [{key: attempt.get(key) for key in ("status", "failure", "model", "observed_model",
                                            "output_bound", "effective_request")}
         for attempt in done["attempts"]])
    assert [body["max_tokens"] for body in bodies] == [5_120, 16_384]
    assert all(body.get("no_replacement") is True for body in bodies)
    assert 5_120 in estimated_outputs and 16_384 in estimated_outputs
    attempts = [attempt for attempt in done["attempts"]
                if attempt["role"] == "research_helper"]
    assert [attempt["output_bound"] for attempt in attempts] == [5_120, 16_384]
    assert all(attempt["status"] == "settled" for attempt in attempts)
    for attempt in attempts:
        expected = (attempt["input_bound"] * rate_card["input_per_1m"]
                    + attempt["output_bound"] * rate_card["output_per_1m"]) / 1_000_000
        assert attempt["reservation_usd"] == pytest.approx(expected)


@pytest.mark.parametrize("role", ["oracle", "repair"])
def test_oracle_and_doctor_work_routes_reach_deepinfra_wire_and_tariff(vault, monkeypatch, role):
    """Oracle and Doctor calls use the same production clamp and tariff reservation path."""
    from io import BytesIO
    from resource_librarian import providers

    model = "Qwen/Qwen3-32B"
    endpoint = OpenAICompatible("https://api.deepinfra.com/v1/openai", model=model, name="deepinfra")
    bodies = []

    class Terminal:
        def open(self, request, timeout):
            bodies.append(json.loads(request.data))
            reply = {"model": model,
                     "choices": [{"message": {"role": "assistant", "content": "bounded route answer"},
                                  "finish_reason": "stop"}],
                     "usage": {"prompt_tokens": 100, "completion_tokens": 50}}
            return BytesIO(json.dumps(reply).encode("utf-8"))

    monkeypatch.setattr(providers.urllib.request, "build_opener", lambda *args, **kwargs: Terminal())
    service, ctx, _ = configured(vault)
    rate_card = {"input_per_1m": 0.08, "output_per_1m": 0.28}
    ctx.extras["work_route"] = lambda selected_role, context: {
        "provider": endpoint, "rate_card": rate_card,
        "context_tokens": 40_960, "output_tokens": 20_000}
    estimated_outputs = []

    def estimate(plan, payload):
        if plan.model_id == model:
            estimated_outputs.append(payload.max_tokens)
        return 0.001

    vault.set_setting("budget", "ceiling_usd", 1.0)
    ctx.extras["invocation_runtime"] = InvocationRuntime(budget_vault=vault, cost_estimator=estimate)
    request = {**spec(), "budget": {**spec()["budget"], "output_tokens": 20_000}}
    ticket = service.create(ctx, request, "deepinfra-" + role)
    assert service.call(ticket["id"], ctx, role, "system", "question", planning=True,
                        logical_slot=role + ":0") == "bounded route answer"

    assert len(bodies) == 1 and bodies[0]["model"] == model
    assert bodies[0]["max_tokens"] == 16_384
    attempt = service.get(ticket["id"])["attempts"][-1]
    assert attempt["role"] == role and attempt["status"] == "settled"
    assert attempt["output_bound"] == 16_384 and attempt["reasoning_reserve"] == 1_024
    assert 16_384 in estimated_outputs
    expected = (attempt["input_bound"] * rate_card["input_per_1m"]
                + attempt["output_bound"] * rate_card["output_per_1m"]) / 1_000_000
    assert attempt["reservation_usd"] == pytest.approx(expected)
    actual = (100 * rate_card["input_per_1m"] + 50 * rate_card["output_per_1m"]) / 1_000_000
    assert service.get(ticket["id"])["usage"]["spent_usd"] == pytest.approx(actual)


def test_work_deepinfra_retries_rate_limit_then_uses_rendered_fallback(vault, monkeypatch):
    """Work retries known-unsent 429s, then renders and prices its approved fallback."""
    from email.message import Message
    from io import BytesIO
    import urllib.error
    from resource_librarian import providers

    primary_model = "Qwen/Qwen3-32B"
    fallback_model = "Qwen/Qwen3-Coder-480B-A35B-Instruct-Turbo"
    primary = OpenAICompatible("https://api.deepinfra.com/v1/openai", model=primary_model,
                               name="deepinfra")
    fallback = OpenAICompatible("https://api.deepinfra.com/v1/openai", model=fallback_model,
                                name="deepinfra")
    bodies = []

    class Terminal:
        def open(self, request, timeout):
            body = json.loads(request.data)
            bodies.append(body)
            if body["model"] == primary_model:
                headers = Message()
                headers["Retry-After"] = "0"
                raise urllib.error.HTTPError(request.full_url, 429, "rate limited", headers,
                                             BytesIO(b'{"error":"rate limited"}'))
            reply = {"model": fallback_model,
                     "choices": [{"message": {"role": "assistant", "content": "fallback answer"},
                                  "finish_reason": "stop"}],
                     "usage": {"prompt_tokens": 100, "completion_tokens": 50}}
            return BytesIO(json.dumps(reply).encode("utf-8"))

    monkeypatch.setattr(providers.urllib.request, "build_opener", lambda *args, **kwargs: Terminal())
    service, ctx, _ = configured(vault)
    rate_card = {"input_per_1m": 0.08, "output_per_1m": 0.28}

    def route(role, context, choice=None):
        provider = fallback if choice else primary
        return {"provider": provider, "rate_card": rate_card,
                "context_tokens": 40_960, "output_tokens": 20_000}

    ctx.extras["work_route"] = route
    ctx.extras["invocation_runtime"] = InvocationRuntime()
    request = {**spec(), "budget": {**spec()["budget"], "output_tokens": 20_000},
               "fallback_routes": {"repair": [{"host_id": "preset-deepinfra", "model": fallback_model}]}}
    ticket = service.create(ctx, request, "deepinfra-repair-fallback")

    assert service.call(ticket["id"], ctx, "repair", "system", "question", planning=True,
                        logical_slot="repair:retry-fallback") == "fallback answer"
    assert [body["model"] for body in bodies] == [primary_model] * 3 + [fallback_model]
    assert [body["max_tokens"] for body in bodies] == [16_384] * 3 + [20_000]
    attempts = service.get(ticket["id"])["attempts"]
    assert len(attempts) == 4 and all(row["status"] == "settled" for row in attempts)
    assert [row["observed_model"] for row in attempts] == ["", "", "", fallback_model]
    assert [row["cost_usd"] for row in attempts[:3]] == [0, 0, 0]
    final = attempts[-1]
    actual = (100 * rate_card["input_per_1m"] + 50 * rate_card["output_per_1m"]) / 1_000_000
    assert final["cost_usd"] == pytest.approx(actual)
    assert final["reservation_usd"] == pytest.approx(
        (final["input_bound"] * rate_card["input_per_1m"]
         + final["output_bound"] * rate_card["output_per_1m"]) / 1_000_000)
    assert service.get(ticket["id"])["usage"]["spent_usd"] == pytest.approx(actual)


def test_work_clerk_uses_anthropic_terminal_and_minimum_output_tariff(vault, monkeypatch):
    """The Clerk's native Messages dialect and one-token floor reach the wire and ledger."""
    from io import BytesIO
    from resource_librarian import providers

    model = "claude-test"
    endpoint = providers.Anthropic(model=model, base_url="https://api.anthropic.com/v1",
                                   key_env="V31_OFFLINE_ANTHROPIC_KEY")
    bodies, requests = [], []

    class Terminal:
        def open(self, request, timeout):
            requests.append(request)
            bodies.append(json.loads(request.data))
            reply = {"id": "msg_offline", "type": "message", "role": "assistant",
                     "model": model, "content": [{"type": "text", "text": "minimum answer"}],
                     "stop_reason": "end_turn",
                     "usage": {"input_tokens": 100, "output_tokens": 3}}
            return BytesIO(json.dumps(reply).encode("utf-8"))

    monkeypatch.setattr(providers.urllib.request, "build_opener",
                        lambda *args, **kwargs: Terminal())
    monkeypatch.setenv("V31_OFFLINE_ANTHROPIC_KEY", "offline-test-key")
    service, ctx, _ = configured(vault)
    rate_card = {"input_per_1m": 2.0, "output_per_1m": 3.0}
    ctx.extras["work_route"] = lambda role, context: {
        "provider": endpoint, "rate_card": rate_card,
        "context_tokens": 40_960, "output_tokens": 1}
    ticket = service.create(ctx, spec(), "anthropic-clerk-minimum")

    assert service.call(ticket["id"], ctx, "clerk", "system", "question",
                        planning=True, logical_slot="clerk:minimum") == "minimum answer"

    assert len(requests) == len(bodies) == 1
    assert requests[0].full_url == "https://api.anthropic.com/v1/messages"
    assert requests[0].get_method() == "POST"
    assert bodies[0]["model"] == model and bodies[0]["max_tokens"] == 1
    assert bodies[0]["system"] == "system"
    assert bodies[0]["messages"] == [{"role": "user", "content": "question"}]
    attempt = service.get(ticket["id"])["attempts"][-1]
    assert attempt["role"] == "clerk" and attempt["status"] == "settled"
    assert attempt["output_bound"] == 1 and attempt["reasoning_reserve"] == 0
    assert attempt["cost_usd"] == pytest.approx((100 * 2 + 3 * 3) / 1_000_000)
    assert service.get(ticket["id"])["usage"]["spent_usd"] == pytest.approx(attempt["cost_usd"])


def test_work_context_pressure_refuses_before_reservation_or_terminal_dispatch(vault, monkeypatch):
    """The final route fit check refuses before creating paid or terminal effects."""
    from resource_librarian import providers

    model = "Qwen/Qwen3-32B"
    endpoint = OpenAICompatible("https://api.deepinfra.com/v1/openai", model=model,
                                name="deepinfra")
    calls = []

    class Terminal:
        def open(self, request, timeout):
            calls.append(request)
            raise AssertionError("a context-rejected request reached transport")

    monkeypatch.setattr(providers.urllib.request, "build_opener",
                        lambda *args, **kwargs: Terminal())
    service, ctx, _ = configured(vault)
    ctx.extras["work_route"] = lambda role, context: {
        "provider": endpoint,
        "rate_card": {"input_per_1m": 0.08, "output_per_1m": 0.28},
        "context_tokens": 100, "output_tokens": 16_384}
    ticket = service.create(ctx, spec(), "deepinfra-context-pressure")

    with pytest.raises(WorkError, match="WORK_CONTEXT_FIT"):
        service.call(ticket["id"], ctx, "oracle", "system", "a question larger than the route",
                     planning=True, logical_slot="oracle:context-pressure")

    saved = service.get(ticket["id"])
    assert calls == []
    assert saved["attempts"] == []
    assert saved["usage"]["calls"] == 0
    assert saved["usage"]["reserved_usd"] == 0
    assert saved["usage"]["spent_usd"] == 0


def test_helper_finding_after_preview_reaches_downstream_synthesis(vault, monkeypatch):
    import importlib

    marker = "LATE_REQUIRED_FINDING_AFTER_4000_CHAR_PREVIEW"
    long_answer = ("A supported observation with its locator. " * 140) + marker
    assert long_answer.index(marker) > 4000
    final = json.dumps({
        "synthesis": "Integrated evidence: " + marker,
        "extracts": [{"source_id": "a", "quote": "Evidence is useful.",
                      "locator": "line 1", "use": "supports synthesis"}],
        "findings": [marker], "counterevidence": [], "gaps": [],
    })
    service, ctx, workers = configured(vault, [final])
    worker = workers["research_helper"]

    def synthesize(system, messages, tools, max_tokens=4096, temperature=None, cancel=None):
        worker.calls += 1
        worker.seen.append(copy.deepcopy(messages))
        prompt = json.dumps(messages, ensure_ascii=False)
        synthesis = ("Integrated evidence: " + marker) if marker in prompt else "late finding absent"
        response = json.dumps({
            "synthesis": synthesis,
            "extracts": [{"source_id": "a", "quote": "Evidence is useful.",
                          "locator": "line 1", "use": "supports synthesis"}],
            "findings": ([marker] if marker in prompt else []),
            "counterevidence": [], "gaps": [],
        })
        reply = Reply(text=response, model=worker.model,
                      usage={"input_tokens": 100, "output_tokens": 100,
                             "estimated_cost_usd": .001})
        reply.effective_request = {"model": worker.model, "max_tokens": max_tokens}
        return reply
    worker.chat_cancellable = synthesize

    request = {**spec(), "type": "research_synthesis", "execution_path": "helpers",
               "tasks": [{"id": "t1", "question": "Synthesize the required evidence",
                          "source_ids": ["a"]}]}
    ticket = service.create(ctx, request, "late-evidence-synthesis")
    delegate_module = importlib.import_module("resource_librarian.tools.delegate")

    def scripted_delegate(child, questions, tier=2):
        reference = service.artifacts.put({"answer": long_answer,
                                           "question": "Synthesize the required evidence"})
        item = {"question": questions[0], "answer": long_answer[:4000],
                "answer_reference": reference, "tools": [], "steps": 1}
        # The independent reader is reconstructed as if it reconnected after the helper event.
        reopened = WorkService(vault).artifacts.get(reference)
        assert reopened["answer"] == long_answer
        paged_reader = person(vault)
        chunks, offset = [], 0
        while True:
            page = REGISTRY.call("read_result", {"handle": reference, "offset": offset,
                                                   "max_chars": 1000}, paged_reader)
            assert "error" not in page, page
            assert page["offset"] == offset
            chunks.append(page["text"])
            if page["complete"]:
                break
            assert page["next_offset"] > offset
            offset = page["next_offset"]
        assert len(chunks) > 4
        assert marker not in chunks[0] and any(marker in chunk for chunk in chunks[1:])
        assert json.loads("".join(chunks))["answer"] == long_answer
        child.extras["helper_result"](item)
        return {"agents": 1, "tier": tier, "effort": 1, "results": [item]}
    monkeypatch.setattr(delegate_module, "delegate", scripted_delegate)

    service.prepare(ctx, ticket["id"], ticket["version"], "prepare")
    planned = wait(service, ticket["id"])
    service.approve(ctx, ticket["id"], planned["version"],
                    planned["proposal"]["sha256"], "approve")
    done = wait(service, ticket["id"])
    assert done["status"] == "completed", done["reason"]
    assert marker in json.dumps(worker.seen[0], ensure_ascii=False)
    assert service.artifacts.get(done["result"])["synthesis"] == "Integrated evidence: " + marker
    upstream = service.artifacts.get(done["upstream"])
    assert marker in upstream["results"][0]["answer"]
    events = [event for row in WorkService(vault).ledger.events(ticket["id"])["events"]
              for event in row["events"] if event.get("type") == "finding_ready"]
    assert len(events) == 1 and events[0]["complete"]
    assert WorkService(vault).artifacts.get(events[0]["reference"])["answer"] == long_answer


def test_core_price_spelling_is_accepted_for_a_call(vault):
    service, ctx, _ = configured(vault, ["final"])
    route = ctx.extras["work_route"]
    ctx.extras["work_route"] = lambda role, context, *a: {
        **route(role, context), "rate_card": {"price_input_per_1m": 2, "price_output_per_1m": 4}}
    ticket = service.create(ctx, spec(), "new")
    assert service.call(ticket["id"], ctx, "research_helper", "system", "question", planning=True) == "final"
    assert service.get(ticket["id"])["usage"]["calls"] == 1


def test_a_route_without_prices_is_refused_not_priced_at_zero(vault):
    service, ctx, _ = configured(vault, ["final"])
    route = ctx.extras["work_route"]
    ctx.extras["work_route"] = lambda role, context, *a: {**route(role, context), "rate_card": {"as_of": "x"}}
    ticket = service.create(ctx, spec(), "new")
    with pytest.raises(WorkError, match="no input and output price"):
        service.call(ticket["id"], ctx, "research_helper", "system", "question", planning=True)


def test_worker_reply_wholly_fenced_is_unwrapped_and_a_bad_reply_says_what_to_return():
    from resource_librarian.work_service import reply_object
    assert reply_object('```json\n{"findings": []}\n```') == {"findings": []}
    assert reply_object('{"findings": []}') == {"findings": []}
    with pytest.raises(ValueError, match="return only the bare JSON object"):
        reply_object('Here it is: {"findings": []}')


def test_headerless_patch_is_refused_with_the_header_it_needs(tmp_path):
    from resource_librarian.development.controller import patch_files
    reply = json.dumps({"bases": {"a.py": None}, "patch": "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x\n+y\n"})
    with pytest.raises(ValueError, match=r"diff --git a/PATH b/PATH"):
        patch_files(reply, {"admission": {}}, tmp_path)


def _patch_repo(tmp_path, text):
    (tmp_path / "a.py").write_bytes(text.encode())
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    import hashlib
    return hashlib.sha256(text.encode()).hexdigest()


def test_miscounted_hunks_are_recounted_and_still_applied_exactly(tmp_path):
    from resource_librarian.development.controller import patch_files
    base = _patch_repo(tmp_path, "x = 1\ny = 2\nz = 3\n")
    patch = ("diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,4 +1,9 @@\n"
             " x = 1\n-y = 2\n+y = 20\n z = 3\n")                       # counts are wrong
    package = {"admission": {"write_targets": ["a.py"], "forbidden_targets": [], "protected_targets": []}}
    files = patch_files(json.dumps({"bases": {"a.py": base}, "patch": patch}), package, tmp_path)
    assert files == {"a.py": "x = 1\ny = 20\nz = 3\n"}
    stale = patch.replace(" x = 1", " x = 9")                          # content must still match
    (tmp_path / "a.py").write_bytes(b"x = 1\ny = 2\nz = 3\n")
    with pytest.raises(ValueError, match="does not apply"):
        patch_files(json.dumps({"bases": {"a.py": base}, "patch": stale}), package, tmp_path)


def test_an_overclaimed_hunk_cannot_hide_a_second_file_from_the_scope_check(tmp_path):
    from resource_librarian.development.controller import patch_files
    base = _patch_repo(tmp_path, "x = 1\n")
    patch = ("diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,1 +1,40 @@\n-x = 1\n+x = 2\n"
             "diff --git a/secret.py b/secret.py\nnew file mode 100644\n--- /dev/null\n+++ b/secret.py\n"
             "@@ -0,0 +1,1 @@\n+leak = True\n")
    package = {"admission": {"write_targets": ["a.py"], "forbidden_targets": [], "protected_targets": []}}
    with pytest.raises(ValueError, match="secret.py: not in write_targets"):
        patch_files(json.dumps({"bases": {"a.py": base, "secret.py": None}, "patch": patch}), package, tmp_path)


def test_a_hunk_header_without_ranges_is_refused_not_guessed(tmp_path):
    from resource_librarian.development.controller import patch_files
    base = _patch_repo(tmp_path, "x = 1\n")
    patch = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@\n-x = 1\n+x = 2\n"
    with pytest.raises(ValueError, match="hunk header needs line ranges"):
        patch_files(json.dumps({"bases": {"a.py": base}, "patch": patch}), {"admission": {}}, tmp_path)


def test_a_wholly_fenced_review_is_read_like_a_worker_reply(vault):
    service, ctx, workers = configured(vault)
    workers["oracle"].answers = iter(['```json\n{"accepted":true,"coverage_complete":true,"findings":[]}\n```'])
    ticket = service.create(ctx, spec(), "new")
    service.prepare(ctx, ticket["id"], ticket["version"], "prepare")
    ticket = wait(service, ticket["id"])
    service.approve(ctx, ticket["id"], ticket["version"], ticket["proposal"]["sha256"], "approve")
    ticket = wait(service, ticket["id"])
    assert ticket["status"] == "completed" and ticket["outcome"] == "verified_extracts", ticket.get("reason")


def test_work_input_bound_counts_utf8_bytes_of_the_serialized_message(vault):
    from resource_librarian.work_ledger import canonical

    service, ctx, workers = configured(vault)
    ticket = service.create(ctx, spec(), "utf8-bound")
    system = "Ground the answer."
    messages = [{"role": "user", "content": "漢字🙂" * 500}]
    prompt = canonical(messages)

    reply = service.call(ticket["id"], ctx, "research_helper", system, prompt,
                         planning=True, messages=messages, return_reply=True)

    attempt = service.get(ticket["id"])["attempts"][-1]
    expected_bound = len((system + prompt + canonical([])).encode("utf-8")) + 1024
    assert reply.text
    assert attempt["input_bound"] == expected_bound
    assert attempt["context_limit"] == 100000
    assert attempt["input_bound"] + attempt["output_bound"] <= attempt["context_limit"]
    assert workers["research_helper"].calls == 1  # scripted local provider only


def test_work_fit_refuses_multibyte_overflow_before_reserving_or_dispatching(vault):
    service, ctx, workers = configured(vault)
    route = ctx.extras["work_route"]
    ctx.extras["work_route"] = lambda role, context: {
        **route(role, context), "context_tokens": 6000}
    ticket = service.create(ctx, spec(), "utf8-overflow")
    messages = [{"role": "user", "content": "漢字🙂" * 500}]
    from resource_librarian.work_ledger import canonical

    with pytest.raises(WorkError, match="WORK_CONTEXT_FIT"):
        service.call(ticket["id"], ctx, "research_helper", "Ground the answer.",
                     canonical(messages), planning=True, messages=messages,
                     return_reply=True)

    current = service.get(ticket["id"])
    assert current["attempts"] == []
    assert current["usage"]["calls"] == 0
    assert current["usage"]["reserved_usd"] == 0
    assert workers["research_helper"].calls == 0


def test_dag_late_finding_after_preview_reaches_synthesis(vault, monkeypatch):
    marker = "LATE_KEYED_DAG_FINDING_AFTER_4000_CHAR_PREVIEW"
    late_claim = ("A verified graph observation with its citation. " * 120) + marker
    assert late_claim.index(marker) > 4000
    final = json.dumps({
        "synthesis": "Integrated DAG evidence: " + marker,
        "extracts": [{"source_id": "a", "quote": "Evidence is useful.",
                      "locator": "line 1", "use": "supports synthesis"}],
        "findings": [marker], "counterevidence": [], "gaps": [],
    })
    service, ctx, workers = configured(vault, [final])
    workers["clerk"] = Worker("clerk-test", [])  # DAG readiness requires the independent Clerk role.
    worker = workers["research_helper"]

    def synthesize(system, messages, tools, max_tokens=4096, temperature=None, cancel=None):
        worker.calls += 1
        worker.seen.append(copy.deepcopy(messages))
        prompt = json.dumps(messages, ensure_ascii=False)
        text = "Integrated DAG evidence: " + marker if marker in prompt else "late DAG evidence absent"
        response = json.dumps({
            "synthesis": text,
            "extracts": [{"source_id": "a", "quote": "Evidence is useful.",
                          "locator": "line 1", "use": "supports synthesis"}],
            "findings": ([marker] if marker in prompt else []),
            "counterevidence": [], "gaps": [],
        })
        reply = Reply(text=response, model=worker.model,
                      usage={"input_tokens": 100, "output_tokens": 100,
                             "estimated_cost_usd": .001})
        reply.effective_request = {"model": worker.model, "max_tokens": max_tokens}
        return reply
    worker.chat_cancellable = synthesize

    class GeoFixture:
        def status(self):
            return {"geo": {"enabled": True, "accepted": True, "connected": True}}
        def tool_names(self, server):
            assert server == "geo"
            return ["mcp__geo__compile_task_packet", "mcp__geo__list_graphs"]
    ctx.extras["mcp"] = GeoFixture()

    plan = {"plan_id": "late-result", "server": "geo", "tasks": [{
        "task_id": "late-source", "tier": 3, "graph_id": "g1",
        "anchors": ["entity:f"], "instruction": "Return the bounded evidence.",
        "depends_on": [],
    }]}
    request = {**spec(), "type": "research_synthesis", "execution_path": "dag",
               "tasks": {"plan": plan}}
    ticket = service.create(ctx, request, "late-dag-evidence-synthesis")

    from resource_librarian.tools import plan_dispatch as pd
    def external(_ctx, server, tool_name, arguments):
        assert server == "geo"
        if tool_name == "list_graphs":
            return {"graphs": [{"graph_id": "g1", "snapshot_id": "snapshot-1"}]}
        assert tool_name == "compile_task_packet"
        return {"packet_version": "task-packet-v1", "graph_id": "g1",
                "snapshot_id": "snapshot-1", "instruction": arguments["instruction"],
                "anchors": [{"ref": "entity:f", "cite_as": "g/entity:f",
                             "text": "def f(x): return x"}],
                "boundary": [], "upstream": arguments["upstream"],
                "handles": ["g/entity:f"]}
    def run_task(_ctx, _tier, _packet):
        answer = {"inputs": [], "outputs": [], "calls": [],
                  "claims": [{"text": late_claim, "cite": "g/entity:f"}],
                  "not_determinable": []}
        return answer, {"model": "scripted-geo-worker", "attempts": 1}
    monkeypatch.setattr(pd, "_call_external", external)
    monkeypatch.setattr(pd, "_run_task", run_task)

    service.prepare(ctx, ticket["id"], ticket["version"], "prepare")
    planned = wait(service, ticket["id"])
    assert planned["status"] == "awaiting_approval", planned["reason"]
    service.approve(ctx, ticket["id"], planned["version"],
                    planned["proposal"]["sha256"], "approve")
    done = wait(service, ticket["id"])
    assert done["status"] == "completed", done["reason"]
    assert marker in json.dumps(worker.seen[0], ensure_ascii=False)
    result = service.artifacts.get(done["result"])
    assert result["synthesis"] == "Integrated DAG evidence: " + marker

    upstream = service.artifacts.get(done["upstream"])
    assert marker in upstream["results"]["late-source"]["answer"]["claims"][0]["text"]
    events = [event for row in service.ledger.events(ticket["id"])["events"]
              for event in row["events"] if event.get("type") == "finding_ready"]
    assert len(events) == 1 and events[0]["origin"] == "dag" and events[0]["complete"]
    finding = service.artifacts.get(events[0]["reference"])
    assert marker in finding["answer"]["claims"][0]["text"]

    reader = person(vault)
    chunks, offset = [], 0
    while True:
        page = REGISTRY.call("read_result", {"handle": events[0]["reference"],
                              "offset": offset, "max_chars": 1000}, reader)
        assert "error" not in page, page
        chunks.append(page["text"])
        if page["complete"]:
            break
        assert page["next_offset"] > offset
        offset = page["next_offset"]
    assert marker not in chunks[0] and any(marker in chunk for chunk in chunks[1:])




def test_idempotent_finding_note_is_committed_once(vault):
    published = []
    service = WorkService(vault, publish=published.append)
    ticket = service.create(person(vault), spec(), "idempotent-finding-note")
    event = {"type": "finding_ready", "origin": "helper",
             "question_sha256": digest("same question"), "reference": "work:fixture",
             "complete": True}
    service.note(ticket["id"], event, idempotency_key="finding:stable")
    first = service.ledger.events(ticket["id"], after=0)
    first_version = service.get(ticket["id"])["version"]
    service.note(ticket["id"], event, idempotency_key="finding:stable")
    second = service.ledger.events(ticket["id"], after=0)
    assert [e for row in first["events"] for e in row["events"] if e["type"] == "finding_ready"] == [{**event, "ticket_id": ticket["id"]}]
    assert [e for row in second["events"] for e in row["events"] if e["type"] == "finding_ready"] == [{**event, "ticket_id": ticket["id"]}]
    assert service.get(ticket["id"])["version"] == first_version
    assert [row for row in published if row.get("type") == "finding_ready"] == [
        {**event, "ticket_id": ticket["id"]}]
    assert [row for row in published if row.get("type") == "work_changed"] == [{
        "type": "work_changed", "ticket_id": ticket["id"],
        "version": first_version, "status": "draft"}]
    with pytest.raises(WorkError, match="WORK_REQUEST_CONFLICT"):
        service.note(ticket["id"], {**event, "complete": False}, idempotency_key="finding:stable")


def test_a_source_naming_a_project_reads_the_project_not_the_library(vault):
    """LH-3 2026-12-10: tool-less project sources defaulted to read_file and all went missing."""
    ctx = person(vault)
    result = assemble(ctx, [{"id": "p", "reason": "target",
                             "arguments": {"project": "Nowhere", "path": "src/a.py"}},
                            {"id": "f", "reason": "library file", "arguments": {"path": "absent.md"}}])
    by_id = {s["id"]: s for s in result["sources"]}
    assert by_id["p"]["tool"] == "read_project" and by_id["f"]["tool"] == "read_file"
    assert set(result["required_gaps"]) == {"p", "f"} and by_id["p"]["gap"]

def test_workflow_recovers_the_same_ticket_after_losing_creation_reply(vault, monkeypatch):
    import yaml
    from resource_librarian import workflows

    source = {"workflow": "draft-work-ticket", "purpose": "Create a reviewable draft",
              "steps": [{"id": "draft", "action": "work_create", "args": {"spec": spec()}}],
              "outputs": {"ticket_id": {"from": "steps.draft.id"}}}
    library = workflows.Library(vault)
    library.save(yaml.safe_dump(source), accepted_by_person=True)
    runner = workflows.Runner(library, person(vault), require_accepted=True)

    def interrupted(*args, **kwargs):
        raise RuntimeError("reply interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(runner, "_record", interrupted)
        with pytest.raises(RuntimeError, match="reply interrupted"):
            runner.start("draft-work-ticket")
    service = WorkService(vault)
    first, = service.list()["tickets"]
    resumed = workflows.Runner(library, person(vault), require_accepted=True).resume(runner.run_id)
    assert resumed["outputs"]["ticket_id"] == first["id"]
    assert len(service.list()["tickets"]) == 1
    assert service.get(first["id"])["process_origin"] == {"run": runner.run_id, "step": "draft"}
    assert service.get(first["id"])["status"] == "draft"

def test_person_reconciliation_evidence_binds_attempt_and_version(vault, monkeypatch):
    service = WorkService(vault)
    ctx = person(vault)
    ticket = service.create(ctx, spec(), "create-for-reconcile")
    service._save_context(ctx, ticket["id"])
    attempt = {"id": "attempt-a", "role": "lead", "status": "uncertain",
               "reservation_usd": 0.125, "cost_usd": None}
    service._record(ticket["id"], status="blocked", approval={"by": "person"},
                    attempts=[attempt, {**attempt, "id": "attempt-b"}],
                    usage={"calls": 2, "spent_usd": 0.0,
                           "reserved_usd": 0.25, "active_seconds": 0})
    current = service.get(ticket["id"])
    ident, version = current["id"], current["version"]
    first = service.record_reconciliation_evidence(ctx, ident, version, "attempt-a", "Call was never sent.")
    second = service.record_reconciliation_evidence(ctx, ident, version, "attempt-b", "Provider receipt PR-8.")
    assert service.artifacts.get(first["evidence"])["attempt_id"] == "attempt-a"
    with pytest.raises(WorkError, match="refresh"):
        service.record_reconciliation_evidence(ctx, ident, version - 1, "attempt-a", "stale")
    agent = Context(tier="curate", vault=vault, extras={"caller_kind": "mcp"})
    with pytest.raises(WorkError, match="WORK_RECONCILIATION_PERSON"):
        service.record_reconciliation_evidence(agent, ident, version, "attempt-a", "not a person")

    row = {"attempt_id": "attempt-a", "disposition": "not_sent", "cost_usd": 0, **first}
    other = {"attempt_id": "attempt-b", "disposition": "settled", "cost_usd": 0.08, **second}
    with pytest.raises(WorkError, match="different ticket, attempt or version"):
        service.resume(ctx, ident, version, "wrong artifact", "wrong", [{**row, **second}, other])
    with pytest.raises(WorkError, match="uncertain spending"):
        service.resume(ctx, ident, version, "incomplete", "partial", [row])
    assert service.get(ident)["usage"]["reserved_usd"] == 0.25

    monkeypatch.setattr(service, "_launch", lambda *args, **kwargs: None)
    result = service.resume(ctx, ident, version, "reconciled", "settlement", [row, other])
    assert result["usage"]["reserved_usd"] == 0
    assert result["usage"]["spent_usd"] == pytest.approx(0.08)


@pytest.mark.parametrize("recorded_usd", [None, 0.01, 0.03])
def test_reconciling_an_interrupted_attempt_closes_its_core_budget_reservation(
    vault, monkeypatch, recorded_usd
):
    """F-R3-18: after a mid-flight kill the person reconciled the attempt, but
    its Core-wide budget reservation stayed open and counted against the ceiling for good.
    Reconciliation now releases a never-sent call and keeps a confirmed cost as liability."""
    from resource_librarian import usage_log
    service = WorkService(vault)
    ctx = person(vault)
    ticket = service.create(ctx, spec(), "create-for-budget-reconcile")
    service._save_context(ctx, ticket["id"])
    attempt = {"id": "attempt-a", "role": "clerk", "status": "reserved",
               "reservation_usd": 0.02, "cost_usd": None}
    service._record(ticket["id"], status="blocked", approval={"by": "person"},
                    attempts=[attempt, {**attempt, "id": "attempt-b"}],
                    usage={"calls": 2, "spent_usd": 0.0, "reserved_usd": 0.04, "active_seconds": 0})
    for a in ("attempt-a", "attempt-b"):
        reservation = usage_log.reserve_budget(vault, estimate_usd=0.02, role="clerk", task="work",
                                               ref=f"work:{ticket['id']}:{a}")
        if a == "attempt-b" and recorded_usd is not None:
            usage_log.record_call(vault, role="clerk", task="work", usd=recorded_usd,
                                  reservation=reservation)
    assert usage_log.committed_usd(vault) == pytest.approx(0.04 + (recorded_usd or 0.0))
    current = service.get(ticket["id"])
    ident, version = current["id"], current["version"]
    first = service.record_reconciliation_evidence(ctx, ident, version, "attempt-a", "Never sent.")
    second = service.record_reconciliation_evidence(ctx, ident, version, "attempt-b", "Receipt R-1.")
    monkeypatch.setattr(service, "_launch", lambda *args, **kwargs: None)
    service.resume(ctx, ident, version, "reconciled", "budget-settlement", [
        {"attempt_id": "attempt-a", "disposition": "not_sent", "cost_usd": 0, **first},
        {"attempt_id": "attempt-b", "disposition": "settled", "cost_usd": 0.03, **second}])
    assert usage_log.open_reservation_for(vault, f"work:{ident}:attempt-a") == ""
    assert usage_log.open_reservation_for(vault, f"work:{ident}:attempt-b") == ""
    details = usage_log.budget_details(vault)
    assert details["unknown_liability_usd"] == pytest.approx(0.03 - (recorded_usd or 0.0))
    assert usage_log.committed_usd(vault) == pytest.approx(0.03)


def test_work_reconciliation_binds_generated_reservation_id_to_ticket_attempt(vault, monkeypatch):
    from resource_librarian import usage_log
    from resource_librarian.work_ledger import WorkEffectUncertain

    service = WorkService(vault)
    ctx = person(vault)
    ticket = service.create(ctx, spec(), "generated-reservation-identity")
    service._save_context(ctx, ticket["id"])
    attempt_id = "attempt-generated"
    attempt = {"id": attempt_id, "role": "clerk", "status": "reserved",
               "reservation_usd": 0.02, "cost_usd": None}
    service._record(ticket["id"], status="blocked", approval={"by": "person"},
                    attempts=[attempt], usage={"calls": 1, "spent_usd": 0.0,
                                               "reserved_usd": 0.02, "active_seconds": 0})
    ref = f"work:{ticket['id']}:{attempt_id}"
    reservation = usage_log.reserve_budget(vault, estimate_usd=0.02, role="clerk", task="work", ref=ref)
    rid = reservation["id"]
    assert rid != ref
    assert usage_log.reservation_id_for_work_ref(vault, ref) == rid
    wrong_ticket_reservation = usage_log.reserve_budget(
        vault, estimate_usd=0.02, role="clerk", task="work", ref=f"work:other:{attempt_id}")
    wrong_attempt_reservation = usage_log.reserve_budget(
        vault, estimate_usd=0.02, role="clerk", task="work", ref=f"work:{ticket['id']}:attempt-other")

    mismatches = [
        {"error": "reservation_durability_uncertain", "reservation_id": "unrelated-reservation"},
        {"error": "reservation_durability_uncertain", "reservation_id": wrong_ticket_reservation["id"]},
        {"error": "reservation_durability_uncertain", "reservation_id": wrong_attempt_reservation["id"]},
        {"error": "reservation_durability_uncertain", "reservation_id": rid,
         "operation_id": "delegated-effect-without-reservation"},
        {"error": "operation_completion_uncertain", "operation_id": "delegated-operation"},
    ]
    for uncertainty in mismatches:
        service._record(ticket["id"], effect_uncertainty=uncertainty)
        current = service.get(ticket["id"])
        row = {"attempt_id": "attempt-other", "disposition": "not_sent", "cost_usd": 0}
        with pytest.raises(WorkEffectUncertain):
            service.resume(ctx, ticket["id"], current["version"], "reconcile", "wrong-identity", [row])
        assert usage_log.open_reservation_for(vault, ref) == rid

    service._record(ticket["id"], effect_uncertainty={
        "error": "reservation_durability_uncertain", "reservation_id": rid, "transition": "settle"})
    monkeypatch.setattr(service, "_launch", lambda *args, **kwargs: None)
    current = service.get(ticket["id"])
    evidence = service.record_reconciliation_evidence(
        ctx, ticket["id"], current["version"], attempt_id, "Never dispatched.")
    row = {"attempt_id": attempt_id, "disposition": "not_sent", "cost_usd": 0, **evidence}
    current = service.get(ticket["id"])
    result = service.resume(ctx, ticket["id"], current["version"], "reconciled", "correct-identity", [row])
    assert result["status"] == "queued"
    assert usage_log.open_reservation_for(vault, ref) == ""
    reconciliations = [item for item in usage_log._read_reservation_entries(vault)
                       if item.get("type") == "reconcile" and item.get("id") == rid]
    assert len(reconciliations) == 1


def test_commission_can_choose_only_pinned_work_route_and_dispatches_it(vault):
    from datetime import datetime, timedelta, timezone

    service, ctx, workers = configured(vault)
    workers["alternate_lead"] = Worker("lead-alternate", ["Review each source and check the excerpts."])
    configured_route = ctx.extras["work_route"]

    def route(role, context, choice=None):
        out = configured_route(role, context)
        if choice is not None:
            out["provider"] = workers["alternate_lead"]
        return out

    ctx.extras["work_route"] = route
    choice = {"host_id": "qualified-host", "model": "lead-alternate"}
    request = {**spec(), "fallback_routes": {"lead": [choice]}}
    ticket = service.create(ctx, request, "route-choice-ticket")
    args = {"ticket_id": ticket["id"], "version": ticket["version"],
            "request_key": "pick-route", "primary_routes": {"lead": choice}}

    def tier_zero(decisions):
        grant = REGISTRY.call("grant_commission", {
            "process": "work-ticket", "inputs": {"ticket_id": ticket["id"],
                                                  "spec_sha256": digest(ticket["spec"])},
            "permitted_decisions": decisions,
            "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
            "step_budget": 10, "spend_ceiling_usd": 1,
        }, ctx)
        assert "error" not in grant, grant
        return Context(tier="consult", vault=vault,
                       extras={**ctx.extras, "caller_kind": "mcp", "commission_id": grant["commission_id"]})

    denied = REGISTRY.call("work_prepare", args, tier_zero([]))
    assert denied["refused"] == "COMMISSION_DECISION"
    allowed = tier_zero(["select_work_route"])
    invalid = REGISTRY.call("work_prepare", {**args,
        "primary_routes": {"lead": {**choice, "model": "never-approved"}}}, allowed)
    assert "WORK_ROUTE_OUT_OF_SCOPE" in invalid["detail"]
    assert workers["lead"].calls == workers["alternate_lead"].calls == 0
    prepared = REGISTRY.call("work_prepare", args, allowed)
    assert "error" not in prepared, prepared
    updated = wait(service, ticket["id"])
    assert updated["status"] == "awaiting_approval", updated
    assert updated["selected_routes"] == {"lead": choice}
    assert updated["readiness"]["models"]["lead"] == "lead-alternate"
    assert workers["lead"].calls == 0
    assert workers["alternate_lead"].calls == 1


@pytest.mark.parametrize("drift", [False, True])
def test_project_context_pins_the_revision_across_later_pages(vault, monkeypatch, drift):
    seen = []

    def call(tool, args, ctx):
        assert tool == "read_project"
        offset = args.get("offset", 0)
        seen.append(offset)
        return {"text": "first " if offset == 0 else "later evidence",
                "path": "component.py", "offset": offset,
                "truncated": offset == 0, "next_offset": 6 if offset == 0 else None,
                "total_chars": 20, "dirty": False,
                "revision": "bbb" if drift and offset else "aaa", "sha256": "a" * 64}

    monkeypatch.setattr(REGISTRY, "call", call)
    out = assemble(person(vault), [{"id": "component", "reason": "Read the implementation",
        "arguments": {"path": "component.py", "project": "Fixture"}}])
    assert seen == [0, 6]
    row = out["sources"][0]
    if drift:
        assert out["required_gaps"] == ["component"]
        assert "source revision" in row["gap"]
        assert "text" not in row
    else:
        assert out["complete"]
        assert row["text"] == "first later evidence"
        assert row["source_view"] == {"kind": "full", "start_char": 0, "end_char": 20}
        extracts = {"extracts": [{"source_id": row["id"], "quote": "later evidence", "locator": "line 1"}]}
        assert check_extracts(out, extracts) == []
        assert extracts["extracts"][0]["locator"]["start_char"] == 6


def test_unconfirmed_budget_settlement_keeps_work_blocked_across_restart_and_replay(vault, monkeypatch):
    """A failed Core budget sync leaves Work blocked until authorized replay confirms it."""
    from resource_librarian import usage_log
    service = WorkService(vault)
    ctx = person(vault)
    ticket = service.create(ctx, spec(), "create-for-replay")
    service._save_context(ctx, ticket["id"])
    attempt = {"id": "attempt-a", "role": "clerk", "status": "reserved",
               "reservation_usd": 0.02, "cost_usd": None}
    service._record(ticket["id"], status="blocked", approval={"by": "person"},
                    attempts=[attempt, {**attempt, "id": "attempt-b"}],
                    usage={"calls": 2, "spent_usd": 0.0, "reserved_usd": 0.04, "active_seconds": 0})
    for a in ("attempt-a", "attempt-b"):
        reservation = usage_log.reserve_budget(vault, estimate_usd=0.02, role="clerk", task="work",
                                               ref=f"work:{ticket['id']}:{a}")
        if a == "attempt-b":
            usage_log.settle_budget(vault, reservation["id"], outcome="unknown")
    current = service.get(ticket["id"])
    ident, version = current["id"], current["version"]
    first = service.record_reconciliation_evidence(ctx, ident, version, "attempt-a", "Never sent.")
    second = service.record_reconciliation_evidence(ctx, ident, version, "attempt-b", "Receipt R-1.")
    rows = [{"attempt_id": "attempt-a", "disposition": "not_sent", "cost_usd": 0, **first},
            {"attempt_id": "attempt-b", "disposition": "settled", "cost_usd": 0.03, **second}]
    launches = []
    monkeypatch.setattr(service, "_launch", lambda *a, **k: launches.append(k.get("intent_key") or a))

    real_sync = usage_log._append_reservation_unlocked

    def fail_after_write(vault_arg, entry):
        real_sync(vault_arg, entry)
        if entry.get("disposition") == "settled":
            raise usage_log.ReservationDurabilityUncertain(entry["id"], entry["type"])

    monkeypatch.setattr(usage_log, "_append_reservation_unlocked", fail_after_write)
    with pytest.raises(usage_log.ReservationDurabilityUncertain):
        service.resume(ctx, ident, version, "reconciled", "replay-key", rows)
    assert service.get(ident)["status"] == "blocked"
    assert launches == []
    monkeypatch.setattr(usage_log, "_append_reservation_unlocked", real_sync)

    restarted = WorkService(vault)
    monkeypatch.setattr(restarted, "_launch", lambda *a, **k: launches.append(k.get("intent_key") or a))
    restarted.recover()
    assert launches == []
    for _ in range(2):
        restarted.resume(ctx, ident, version, "reconciled", "replay-key", rows)
    assert usage_log.open_reservation_for(vault, f"work:{ident}:attempt-a") == ""
    assert usage_log.open_reservation_for(vault, f"work:{ident}:attempt-b") == ""
    details = usage_log.budget_details(vault)
    assert details["unknown_liability_usd"] == pytest.approx(0.03)
    assert usage_log.committed_usd(vault) == pytest.approx(0.03)
    assert service.get(ident)["usage"]["spent_usd"] == pytest.approx(0.03)


def test_a_context_or_proposal_changed_after_approval_is_stale_authority(vault):
    """Execution rechecks the approved context and proposal digest
    as well as the spec; none of them may differ from what the person approved."""
    import pytest
    service = WorkService(vault)
    ctx = person(vault)
    ticket = service.create(ctx, spec(), "create-for-stale")
    service._record(ticket["id"], status="queued", context="work:" + "a" * 64,
                    proposal={"sha256": "p" * 64},
                    approval={"spec_sha256": digest(service.get(ticket["id"])["spec"]),
                              "context": "work:" + "a" * 64, "proposal_sha256": "p" * 64,
                              "models": {}, "by": "person", "at": "t"})
    assert service._boundary(ticket["id"], ctx)["id"] == ticket["id"]
    service._record(ticket["id"], context="work:" + "b" * 64)
    with pytest.raises(WorkError, match="WORK_APPROVAL_STALE"):
        service._boundary(ticket["id"], ctx)
    service._record(ticket["id"], context="work:" + "a" * 64, proposal={"sha256": "q" * 64})
    with pytest.raises(WorkError, match="WORK_APPROVAL_STALE"):
        service._boundary(ticket["id"], ctx)


def test_resume_is_refused_when_the_approved_scope_changed(vault):
    """Resume re-binds to the approved spec, context and proposal."""
    import pytest
    service = WorkService(vault)
    ctx = person(vault)
    ticket = service.create(ctx, spec(), "create-for-resume-scope")
    spec_digest = digest(service.get(ticket["id"])["spec"])
    service._record(ticket["id"], status="blocked", context="work:" + "a" * 64,
                    proposal={"sha256": "p" * 64},
                    approval={"spec_sha256": spec_digest, "context": "work:" + "a" * 64,
                              "proposal_sha256": "p" * 64, "models": {}, "by": "person", "at": "t"})
    service._record(ticket["id"], context="work:" + "b" * 64)
    version = service.get(ticket["id"])["version"]
    with pytest.raises(WorkError, match="WORK_APPROVAL_STALE"):
        service.resume(ctx, ticket["id"], version, "retry", "resume-stale-scope")
    assert service.get(ticket["id"])["status"] == "blocked"


@pytest.mark.parametrize(("boundary", "calls", "terminal", "committed", "expected_events"), [
    ("reserve", 0, "reserve", 0.02, ["reserve"]),
    ("lost_response", 1, "reserve", 0.02, ["reserve", "dispatch"]),
    ("before_receipt", 1, "reserve", 0.02, ["reserve", "dispatch"]),
    ("settle", 1, "settle", 0.001,
     ["reserve", "dispatch", "settle", "dispatch_finished"]),
    # The wrapper persists the finish handoff before the child exits.
    ("release", 0, "release", 0.0,
     ["reserve", "dispatch", "release", "dispatch_finished"]),
])
def test_work_process_exit_preserves_provider_and_budget_state(
        vault, boundary, calls, terminal, committed, expected_events):
    import sys

    from resource_librarian import usage_log

    service, ctx, _ = configured(vault)
    ticket = service.create(ctx, spec(), "process-exit")
    ident = ticket["id"]
    context = "work:" + "a" * 64
    proposal = {"sha256": "p" * 64}
    service._record(ident, status="planning", context=context, proposal=proposal,
                    approval={"by": "person", "spec_sha256": digest(ticket["spec"]),
                              "context": context, "proposal_sha256": proposal["sha256"], "models": {}})
    vault.set_setting("budget", "ceiling_usd", 1.0)
    script = r"""
import os
from pathlib import Path
import runpy
import sys

from resource_librarian import usage_log
from resource_librarian.model_invocation import InvocationRuntime
from resource_librarian.providers import ProviderError
from resource_librarian.vault import Vault

tests, path, ticket, boundary = sys.argv[1:]
fixture = runpy.run_path(tests)
vault = Vault(Path(path))
service, ctx, workers = fixture["configured"](vault, ["fake reply"])
runtime = InvocationRuntime(budget_vault=vault, cost_estimator=lambda *_: 0.02)
ctx.extras["invocation_runtime"] = runtime
if boundary == "recover":
    service.recover()
    assert service.get(ticket)["status"] == "blocked"
    returncode = 0
    sys.exit(returncode)

def wrap(fn, phase):
    def run(*args, **kwargs):
        result = fn(*args, **kwargs)
        if boundary == phase:
            os._exit(71)
        return result
    return run

usage_log.reserve_budget = wrap(usage_log.reserve_budget, "reserve")
usage_log.settle_budget = wrap(usage_log.settle_budget, "settle")
usage_log.release_budget = wrap(usage_log.release_budget, "release")
if boundary == "before_receipt":
    runtime._record = lambda *args, **kwargs: os._exit(71)
worker = workers["research_helper"]
chat = worker.chat_cancellable

def dispatch(*args, **kwargs):
    if boundary == "release":
        raise ProviderError("local fixture credentials refusal", category="credentials")
    with (vault.root / "fake-dispatch.log").open("ab") as handle:
        handle.write(b"sent\n")
        handle.flush()
        os.fsync(handle.fileno())
    if boundary == "lost_response":
        os._exit(71)
    return chat(*args, **kwargs)

worker.chat_cancellable = dispatch
service.call(ticket, ctx, "research_helper", "system", "question", planning=True)
"""

    def run(step):
        return subprocess.run(
            [sys.executable, "-B", "-c", script, str(Path(__file__).resolve()), str(vault.root), ident, step],
            capture_output=True, text=True, timeout=30,
        )

    interrupted = run(boundary)
    assert interrupted.returncode == 71, interrupted.stderr
    for _ in range(2):
        rebooted = run("recover")
        assert rebooted.returncode == 0, rebooted.stderr

    attempts = WorkService(vault).get(ident)["attempts"]
    assert len(attempts) == 1 and attempts[0]["status"] == "reserved"
    rows = usage_log._read_reservation_entries(vault)
    assert rows[0]["ref"] == f"work:{ident}:{attempts[0]['id']}"
    assert [row["type"] for row in rows] == expected_events
    assert any(row["type"] == terminal for row in rows)
    assert all(row["id"] == rows[0]["id"] for row in rows)
    assert usage_log.committed_usd(vault) == pytest.approx(committed)
    sent = vault.root / "fake-dispatch.log"
    assert (len(sent.read_bytes().splitlines()) if sent.exists() else 0) == calls
    if boundary == "release":
        current = service.get(ident)
        assert current["status"] == "blocked" and current["attempts"][0]["status"] == "reserved"
        attempt_id = current["attempts"][0]["id"]
        reservation_id = rows[0]["id"]
        evidence = service.record_reconciliation_evidence(
            ctx, ident, current["version"], attempt_id,
            "The provider rejected local credentials before dispatch.")
        reconciliation = [{"attempt_id": attempt_id, "disposition": "not_sent", "cost_usd": 0,
                          **evidence}]
        launches = []

        def launch_once(ticket_id, *_args, **_kwargs):
            launches.append(ticket_id)
            service._record(ticket_id, status="running", reason="offline launch owner reached")

        service._launch = launch_once
        version = current["version"]
        first = service.resume(ctx, ident, version, "confirm pre-dispatch refusal",
                               "release-ticket-recovery", reconciliation)
        replay = service.resume(ctx, ident, version, "confirm pre-dispatch refusal",
                                "release-ticket-recovery", reconciliation)
        saved = WorkService(vault).get(ident)
        transitions = [row for row in usage_log._read_reservation_entries(vault)
                       if row.get("id") == reservation_id
                       and row.get("type") in {"release", "reconcile"}]
        assert first["status"] == "queued" and replay["status"] == "running"
        assert saved["attempts"][0]["status"] == "settled" and saved["attempts"][0]["cost_usd"] == 0
        assert usage_log.open_reservation_for(vault, f"work:{ident}:{attempt_id}") == ""
        assert [row["type"] for row in transitions] == ["release"]
        assert launches == [ident] and not sent.exists()
        service.close()


def test_work_persists_typed_budget_uncertainty_without_retry(vault, monkeypatch):
    from resource_librarian import usage_log

    service, ctx, workers = configured(vault, ["fake reply"])
    ticket = service.create(ctx, spec(), "typed-budget-uncertainty")
    vault.set_setting("budget", "ceiling_usd", 1.0)
    ctx.extras["invocation_runtime"] = InvocationRuntime(
        budget_vault=vault, cost_estimator=lambda *_: 0.02,
    )

    def fail_settlement(_vault, rid, **_kwargs):
        raise usage_log.ReservationDurabilityUncertain(rid, "settle")

    monkeypatch.setattr(usage_log, "settle_budget", fail_settlement)
    with pytest.raises(usage_log.ReservationDurabilityUncertain) as error:
        service.call(ticket["id"], ctx, "research_helper", "system", "question", planning=True)
    restarted = WorkService(vault)
    saved = restarted.get(ticket["id"])
    assert workers["research_helper"].calls == 1
    assert saved["attempts"][0]["status"] == "uncertain"
    assert restarted.summary(saved)["reconciliation_required"] == [{
        "attempt_id": saved["attempts"][0]["id"], "code": "reservation_durability_uncertain",
        "reservation_id": error.value.reservation_id, "transition": "settle",
    }]



def test_work_terminal_settlement_sync_uncertainty_persists_and_blocks_same_round(vault, monkeypatch):
    """An actual terminal answer plus settlement fsync failure stays uncertain across Work reopen."""
    from io import BytesIO
    from resource_librarian import providers, usage_log
    from resource_librarian.work_ledger import WorkError

    model = "Qwen/Qwen3-32B"
    endpoint = providers.OpenAICompatible(
        "https://api.deepinfra.com/v1/openai", model=model,
        key_env="V31_OFFLINE_DEEPINFRA_KEY", name="deepinfra",
    )
    bodies = []

    class Terminal:
        def open(self, request, timeout):
            bodies.append(json.loads(request.data))
            reply = {
                "id": "chatcmpl-work-settlement-sync-uncertain",
                "model": model,
                "choices": [{"message": {"role": "assistant", "content": "terminal answer"},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 50,
                          "total_tokens": 150, "estimated_cost_usd": 0.000022},
            }
            return BytesIO(json.dumps(reply).encode("utf-8"))

    monkeypatch.setenv("V31_OFFLINE_DEEPINFRA_KEY", "offline-test-key")
    monkeypatch.setattr(providers.urllib.request, "build_opener",
                        lambda *args, **kwargs: Terminal())
    service, ctx, _ = configured(vault)
    rate_card = {"input_per_1m": 0.08, "output_per_1m": 0.28}
    ctx.extras["work_route"] = lambda role, context: {
        "provider": endpoint, "rate_card": rate_card,
        "context_tokens": 40_960, "output_tokens": 20_000,
    }
    ctx.extras["invocation_runtime"] = InvocationRuntime(
        budget_vault=vault, cost_estimator=lambda *_: 0.02,
    )
    vault.set_setting("budget", "ceiling_usd", 1.0)
    work_spec = spec()
    work_spec["budget"] = {**work_spec["budget"], "output_tokens": 20_000}
    ticket = service.create(ctx, work_spec, "terminal-settlement-sync-uncertain")

    append = usage_log._append_reservation_unlocked
    fsync = usage_log.os.fsync

    def fail_settlement_sync(vault_arg, entry):
        if entry.get("type") != "settle":
            return append(vault_arg, entry)

        def fail(_fd):
            raise OSError("simulated settlement fsync failure after terminal response")

        monkeypatch.setattr(usage_log.os, "fsync", fail)
        try:
            return append(vault_arg, entry)
        finally:
            monkeypatch.setattr(usage_log.os, "fsync", fsync)

    monkeypatch.setattr(usage_log, "_append_reservation_unlocked", fail_settlement_sync)
    with pytest.raises(usage_log.ReservationDurabilityUncertain) as uncertain:
        service.call(ticket["id"], ctx, "repair", "system", "question",
                     planning=True, logical_slot="terminal-settlement:round-0")

    reopened = WorkService(vault)
    saved = reopened.get(ticket["id"])
    assert len(bodies) == 1 and bodies[0]["max_tokens"] == 16_384
    assert saved["attempts"][0]["status"] == "uncertain"
    assert saved["attempts"][0]["budget_reconciliation"]["reservation_id"] == uncertain.value.reservation_id
    assert reopened.summary(saved)["reconciliation_required"] == [{
        "attempt_id": saved["attempts"][0]["id"],
        "code": "reservation_durability_uncertain",
        "reservation_id": uncertain.value.reservation_id,
        "transition": "settle",
    }]
    rows = [row for row in usage_log._read_reservation_entries(vault)
            if row.get("id") == uncertain.value.reservation_id]
    assert [row["type"] for row in rows] == [
        "reserve", "dispatch", "settle", "dispatch_finished"]
    assert rows[2].get("outcome") == "charged" and rows[2].get("actual_usd", 0) > 0, rows[2]
    with pytest.raises(WorkError, match="WORK_ROUND_RECONCILIATION"):
        reopened.call(ticket["id"], ctx, "repair", "system", "question",
                      planning=True, logical_slot="terminal-settlement:round-0")
    assert len(bodies) == 1


def test_work_launch_claim_blocks_a_second_process(vault):
    import sys

    service, ctx, _ = configured(vault)
    ticket = service.create(ctx, spec(), "launch-claim")
    service._record(ticket["id"], status="planning")
    script = r"""
import os
from pathlib import Path
import sys
import time

from resource_librarian.registry import Context
from resource_librarian.vault import Vault
from resource_librarian.work_ledger import WorkError
from resource_librarian.work_service import WorkService

root, ticket, worker = sys.argv[1:]
root = Path(root)
vault = Vault(root)
service = WorkService(vault)
ctx = Context(tier="curate", vault=vault)
(root / ("ready-" + worker)).touch()
until = time.monotonic() + 10
while not all((root / ("ready-" + key)).exists() for key in ("a", "b")):
    if time.monotonic() > until:
        raise RuntimeError("worker did not reach launch barrier")
    time.sleep(.01)

def effect(*args, **kwargs):
    with (root / "fake-launch.log").open("ab") as handle:
        handle.write(b"claimed\n")
        handle.flush()
        os.fsync(handle.fileno())
    raise WorkError("offline launch boundary reached")

service._boundary = effect
service._run(ticket, ctx, planning=True)
"""
    workers = [
        subprocess.Popen(
            [sys.executable, "-B", "-c", script, str(vault.root), ticket["id"], worker],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for worker in ("a", "b")
    ]
    try:
        for process in workers:
            _, stderr = process.communicate(timeout=25)
            assert process.returncode == 0, stderr
    finally:
        for process in workers:
            if process.poll() is None:
                process.kill()
                process.wait()
    assert (vault.root / "fake-launch.log").read_bytes().splitlines() == [b"claimed"]
    assert WorkService(vault).get(ticket["id"])["status"] == "blocked"


def test_work_ticket_transaction_is_released_before_budget_sidecar_wait(vault, monkeypatch):
    """The financial sidecar can wait while another real Work ledger transaction commits."""
    from resource_librarian import usage_log

    service, ctx, _ = configured(vault, ["budgeted answer"])
    ticket = service.create(ctx, spec(), "ticket-budget-lock-order")
    vault.set_setting("budget", "ceiling_usd", 1.0)
    ctx.extras["invocation_runtime"] = InvocationRuntime(
        budget_vault=vault, cost_estimator=lambda *_: 0.02)
    inside_budget_sidecar, release_budget_sidecar = threading.Event(), threading.Event()
    note_finished = threading.Event()
    failures = []
    original_append = usage_log._append_reservation_unlocked

    def hold_budget_sidecar(vault, entry):
        if (entry.get("type") == "reserve"
                and str(entry.get("ref", "")).startswith("work:" + ticket["id"] + ":")):
            inside_budget_sidecar.set()
            if not release_budget_sidecar.wait(5):
                raise AssertionError("test did not release the real budget sidecar owner")
        return original_append(vault, entry)

    monkeypatch.setattr(usage_log, "_append_reservation_unlocked", hold_budget_sidecar)

    def call_work():
        try:
            service.call(ticket["id"], ctx, "research_helper", "system", "question",
                         planning=True, logical_slot="lock-order:budget")
        except BaseException as exc:
            failures.append(exc)

    def commit_note():
        try:
            service.note(ticket["id"], {"type": "budget_wait_observed"},
                         idempotency_key="budget-wait-observed")
        except BaseException as exc:
            failures.append(exc)
        finally:
            note_finished.set()

    caller = threading.Thread(target=call_work)
    observer = threading.Thread(target=commit_note)
    caller.start()
    try:
        assert inside_budget_sidecar.wait(5), "the production reservation never acquired its sidecar"
        observer.start()
        assert note_finished.wait(3), "the Work ledger remained owned during the budget sidecar wait"
    finally:
        release_budget_sidecar.set()
        caller.join(10)
        if observer.ident is not None:
            observer.join(10)

    assert not caller.is_alive() and not observer.is_alive()
    assert failures == []
    saved = service.get(ticket["id"])
    assert saved["attempts"][0]["status"] == "settled"
    events = [event for row in service.ledger.events(ticket["id"])["events"]
              for event in row["events"] if event.get("type") == "budget_wait_observed"]
    assert len(events) == 1


def test_work_resume_reconciliation_serializes_while_waiting_for_budget_owner(vault, monkeypatch):
    """The resume callback holds WorkLedger ownership across its budget reconciliation wait."""
    from contextlib import contextmanager
    from resource_librarian import usage_log

    service = WorkService(vault)
    ctx = person(vault)
    ticket = service.create(ctx, spec(), "resume-budget-lock-order")
    service._save_context(ctx, ticket["id"])
    attempt_id = "attempt-reconcile-lock"
    ref = f"work:{ticket['id']}:{attempt_id}"
    reservation = usage_log.reserve_budget(vault, estimate_usd=0.02, role="clerk",
                                           task="work", ref=ref)
    service._record(ticket["id"], status="blocked", approval={"by": "person"},
                    attempts=[{"id": attempt_id, "role": "clerk", "status": "uncertain",
                               "reservation_usd": 0.02, "cost_usd": None}],
                    usage={"calls": 1, "spent_usd": 0.0, "reserved_usd": 0.02,
                           "active_seconds": 0},
                    effect_uncertainty={"error": "reservation_durability_uncertain",
                                        "reservation_id": reservation["id"], "transition": "settle"})
    current = service.get(ticket["id"])
    evidence = service.record_reconciliation_evidence(
        ctx, ticket["id"], current["version"], attempt_id, "Provider call was never sent.")
    rows = [{"attempt_id": attempt_id, "disposition": "not_sent", "cost_usd": 0, **evidence}]
    monkeypatch.setattr(service, "_launch", lambda *args, **kwargs: None)

    original_spend_lock = usage_log._spend_lock
    original_lookup = usage_log.reservation_id_for_work_ref
    lookup_calls = 0
    first_lookup_ready = threading.Event()
    allow_after_first_lookup = threading.Event()
    callback_lookup_entered = threading.Event()
    callback_lookup_finished = threading.Event()
    budget_acquire_attempted = threading.Event()
    observer_started = threading.Event()
    observer_finished = threading.Event()
    failures = []

    def observed_lookup(lock_vault, work_ref):
        nonlocal lookup_calls
        if threading.current_thread().name != "resume-waiter":
            return original_lookup(lock_vault, work_ref)
        lookup_calls += 1
        if lookup_calls == 1:
            result = original_lookup(lock_vault, work_ref)
            first_lookup_ready.set()
            if not allow_after_first_lookup.wait(5):
                raise AssertionError("test did not admit the validated resume")
            return result
        if lookup_calls == 2:
            # The second lookup is inside the WorkLedger update callback.
            callback_lookup_entered.set()
            try:
                return original_lookup(lock_vault, work_ref)
            finally:
                callback_lookup_finished.set()
        return original_lookup(lock_vault, work_ref)

    @contextmanager
    def observed_spend_lock(lock_vault):
        if (threading.current_thread().name == "resume-waiter"
                and callback_lookup_entered.is_set()):
            budget_acquire_attempted.set()
        with original_spend_lock(lock_vault):
            yield

    monkeypatch.setattr(usage_log, "reservation_id_for_work_ref", observed_lookup)
    monkeypatch.setattr(usage_log, "_spend_lock", observed_spend_lock)

    def resume():
        try:
            service.resume(ctx, ticket["id"], current["version"], "confirmed not sent",
                           "resume-budget-lock-order", rows)
        except BaseException as exc:
            failures.append(exc)

    other_service = WorkService(vault)

    def note():
        observer_started.set()
        try:
            other_service.note(ticket["id"], {"type": "after_budget_reconciliation"},
                               idempotency_key="after-budget-reconciliation")
        except BaseException as exc:
            failures.append(exc)
        finally:
            observer_finished.set()

    resume_thread = threading.Thread(target=resume, name="resume-waiter")
    observer_thread = threading.Thread(target=note, name="ledger-observer")
    resume_thread.start()
    first_ready = first_lookup_ready.wait(5)
    callback_entered = False
    observer_was_blocked = False
    budget_waiting = False
    try:
        if first_ready:
            with original_spend_lock(vault):
                # The first lookup has released budget ownership. Acquire it before allowing the
                # same resume into its real WorkLedger transaction and second identity lookup.
                allow_after_first_lookup.set()
                callback_entered = callback_lookup_entered.wait(5)
                if callback_entered:
                    observer_thread.start()
                    started = observer_started.wait(5)
                    observer_was_blocked = started and not observer_finished.wait(0.3)
                    attempted = budget_acquire_attempted.wait(5)
                    budget_waiting = attempted and not callback_lookup_finished.wait(0.3)
    finally:
        allow_after_first_lookup.set()
        resume_thread.join(10)
        if observer_thread.ident is not None:
            observer_thread.join(10)

    assert first_ready, "resume did not complete its pre-transaction identity check"
    assert callback_entered, "resume did not revalidate reservation identity inside its WorkLedger callback"
    assert observer_was_blocked, "a competing WorkLedger owner crossed the active resume callback"
    assert budget_waiting, "the in-transaction reservation lookup did not wait on the held budget owner"
    assert lookup_calls == 2
    assert not resume_thread.is_alive() and not observer_thread.is_alive()
    assert failures == []
    saved = WorkService(vault).get(ticket["id"])
    assert saved["status"] == "queued"
    assert usage_log.open_reservation_for(vault, ref) == ""
    reconciliations = [row for row in usage_log._read_reservation_entries(vault)
                       if row.get("type") == "reconcile" and row.get("id") == reservation["id"]]
    assert len(reconciliations) == 1 and reconciliations[0]["disposition"] == "not_sent"
    event_rows = service.ledger.events(ticket["id"])["events"]
    assert any(event.get("type") == "after_budget_reconciliation"
               for row in event_rows for event in row["events"])


def test_independent_process_resume_holds_work_owner_across_budget_wait(vault, tmp_path):
    """The resume callback's WorkLedger-to-budget wait serializes another process."""
    import sys

    from resource_librarian import usage_log

    service = WorkService(vault)
    ctx = person(vault)
    ticket = service.create(ctx, spec(), "resume-budget-process-lock-order")
    service._save_context(ctx, ticket["id"])
    attempt_id = "attempt-reconcile-process-lock"
    ref = f"work:{ticket['id']}:{attempt_id}"
    reservation = usage_log.reserve_budget(vault, estimate_usd=0.02, role="clerk",
                                           task="work", ref=ref)
    service._record(ticket["id"], status="blocked", approval={"by": "person"},
                    attempts=[{"id": attempt_id, "role": "clerk", "status": "uncertain",
                               "reservation_usd": 0.02, "cost_usd": None}],
                    usage={"calls": 1, "spent_usd": 0.0, "reserved_usd": 0.02,
                           "active_seconds": 0},
                    effect_uncertainty={"error": "reservation_durability_uncertain",
                                        "reservation_id": reservation["id"], "transition": "settle"})
    current = service.get(ticket["id"])
    evidence = service.record_reconciliation_evidence(
        ctx, ticket["id"], current["version"], attempt_id, "Provider call was not sent.")
    rows = [{"attempt_id": attempt_id, "disposition": "not_sent", "cost_usd": 0, **evidence}]

    first_lookup = tmp_path / "resume-first-lookup"
    allow_resume = tmp_path / "resume-enter-owner"
    callback_lookup = tmp_path / "resume-inside-ledger-callback"
    resume_done = tmp_path / "resume-done"
    observer_started = tmp_path / "observer-started"
    observer_done = tmp_path / "observer-done"
    script = r"""
import json
from pathlib import Path
import runpy
import sys
import time

from resource_librarian import usage_log
from resource_librarian.vault import Vault
from resource_librarian.work_service import WorkService

tests, root, ticket, version, rows, mode, first, allow, callback, done = sys.argv[1:]
vault = Vault(Path(root))
ctx = runpy.run_path(tests)["person"](vault)
service = WorkService(vault, context_factory=lambda: ctx)
if mode == "resume":
    service._launch = lambda *_args, **_kwargs: None
    original = usage_log.reservation_id_for_work_ref
    count = [0]

    def lookup(lock_vault, work_ref):
        count[0] += 1
        if count[0] == 1:
            result = original(lock_vault, work_ref)
            Path(first).write_text("ready")
            deadline = time.monotonic() + 10
            while not Path(allow).exists() and time.monotonic() < deadline:
                time.sleep(0.005)
            if not Path(allow).exists():
                raise RuntimeError("parent did not release the resume barrier")
            return result
        if count[0] == 2:
            Path(callback).write_text("entered")
        return original(lock_vault, work_ref)

    usage_log.reservation_id_for_work_ref = lookup
    service.resume(ctx, ticket, int(version), "confirmed not sent", "process-resume-key", json.loads(rows))
else:
    Path(first).write_text("started")
    service.note(ticket, {"type": "after_process_budget_reconciliation"},
                 idempotency_key="after-process-budget-reconciliation")
Path(done).write_text("done")
"""

    args = [sys.executable, "-B", "-c", script, str(Path(__file__).resolve()), str(vault.root),
            ticket["id"], str(current["version"]), json.dumps(rows)]

    def launch(mode, first_path, done_path):
        return subprocess.Popen(
            [*args, mode, str(first_path), str(allow_resume), str(callback_lookup), str(done_path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )

    def wait_for(path, seconds=10):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if path.exists():
                return True
            time.sleep(0.005)
        return path.exists()

    def require_file(process, path, message):
        if wait_for(path):
            return
        if process.poll() is None:
            process.terminate()
        _out, error = process.communicate(timeout=5)
        pytest.fail(f"{message}; child stderr: {error}")

    resume_process = launch("resume", first_lookup, resume_done)
    observer_process = None
    observer_blocked = False
    try:
        require_file(resume_process, first_lookup,
                     "resume did not complete its pre-transaction lookup")
        with usage_log._spend_lock(vault):
            allow_resume.write_text("go")
            require_file(resume_process, callback_lookup,
                         "resume did not enter the WorkLedger transaction callback")
            observer_process = launch("note", observer_started, observer_done)
            require_file(observer_process, observer_started,
                         "competing process did not reach WorkService.note")
            time.sleep(0.25)
            observer_blocked = not observer_done.exists()
        resume_out, resume_error = resume_process.communicate(timeout=15)
        if observer_process is not None:
            observer_out, observer_error = observer_process.communicate(timeout=15)
        else:
            observer_out, observer_error = "", "observer process was not created"
    except BaseException:
        processes = [resume_process] + ([observer_process] if observer_process is not None else [])
        for process in processes:
            if process.poll() is None:
                process.terminate()
                process.communicate(timeout=10)
        raise

    assert observer_blocked, "the competing process crossed active resume WorkLedger ownership"
    assert resume_process.returncode == 0, f"stdout={resume_out}; stderr={resume_error}"
    assert observer_process is not None
    assert observer_process.returncode == 0, observer_error
    assert resume_done.exists() and observer_done.exists()
    saved = WorkService(vault).get(ticket["id"])
    assert saved["status"] == "queued"
    assert usage_log.open_reservation_for(vault, ref) == ""
    reconciliations = [row for row in usage_log._read_reservation_entries(vault)
                       if row.get("type") == "reconcile" and row.get("id") == reservation["id"]]
    assert len(reconciliations) == 1 and reconciliations[0]["disposition"] == "not_sent"
    assert any(event.get("type") == "after_process_budget_reconciliation"
               for row in service.ledger.events(ticket["id"])["events"] for event in row["events"])


@pytest.mark.parametrize("interrupted_transition", ["not_sent", "settled"])
@pytest.mark.parametrize("with_commission", [False, True])
def test_work_reconciliation_process_exit_replays_person_decision_once(
        vault, interrupted_transition, with_commission):
    import sys

    from resource_librarian import usage_log

    service = WorkService(vault)
    ctx = person(vault)
    ticket = service.create(ctx, spec(), "reconcile-interrupted")
    ident = ticket["id"]
    store, commission_id = (commission_for(vault, ticket, 1) if with_commission else (None, ""))
    if commission_id:
        ctx.extras["commission_id"] = commission_id
    service._save_context(ctx, ident)
    attempt = {"id": "attempt-a", "role": "clerk", "status": "reserved",
               "reservation_usd": 0.02, "cost_usd": None}
    service._record(ident, status="blocked", approval={"by": "person"},
                    attempts=[attempt, {**attempt, "id": "attempt-b"}],
                    usage={"calls": 2, "spent_usd": 0.0, "reserved_usd": 0.04, "active_seconds": 0})
    version = service.get(ident)["version"]
    rows = []
    reservations = []
    for suffix, disposition, cost in (("a", "not_sent", 0), ("b", "settled", 0.03)):
        attempt_id = f"attempt-{suffix}"
        rid = usage_log.reserve_budget(vault, estimate_usd=0.02, role="clerk", task="work",
                                       ref=f"work:{ident}:{attempt_id}")["id"]
        reservations.append(rid)
        if store is not None:
            store.consume(commission_id, request_id=attempt_id, spent_usd=0.02)
        if suffix == "b":
            usage_log.settle_budget(vault, rid, outcome="unknown")
        evidence = service.record_reconciliation_evidence(ctx, ident, version, attempt_id,
                                                          "Offline provider disposition.")
        rows.append({"attempt_id": attempt_id, "disposition": disposition, "cost_usd": cost, **evidence})
    script = r"""
import json
import os
from pathlib import Path
import runpy
import sys

from resource_librarian import usage_log
from resource_librarian.vault import Vault
from resource_librarian.work_service import WorkService

tests, root, ticket, version, rows, step, commission = sys.argv[1:]
vault = Vault(Path(root))
ctx = runpy.run_path(tests)["person"](vault)
if commission:
    ctx.extras["commission_id"] = commission
service = WorkService(vault, context_factory=lambda: ctx)
def no_provider(*args, **kwargs):
    assert service.get(ticket)["status"] == "queued", service.get(ticket)

service._launch = no_provider
if step != "replay":
    append = usage_log._append_reservation_unlocked

    def interrupt_after_append(vault, entry):
        append(vault, entry)
        if entry.get("disposition") == step:
            os._exit(72)

    usage_log._append_reservation_unlocked = interrupt_after_append
service.resume(ctx, ticket, int(version), "confirmed by person", "reconcile-replay-key", json.loads(rows))
if step == "replay":
    # Recovery reconciles commission reservations to the person's durable decision
    # after the Work transition is committed, without launching a provider effect.
    service.recover()
"""

    def run(step):
        return subprocess.run(
            [sys.executable, "-B", "-c", script, str(Path(__file__).resolve()), str(vault.root),
             ident, str(version), json.dumps(rows), step, commission_id],
            capture_output=True, text=True, timeout=25,
        )

    interrupted = run(interrupted_transition)
    assert interrupted.returncode == 72, interrupted.stderr
    pending = WorkService(vault).get(ident)
    assert pending["status"] == "blocked" and pending["version"] == version
    assert pending["usage"]["reserved_usd"] == pytest.approx(0.04)
    for _ in range(2):
        reopened = run("replay")
        assert reopened.returncode == 0, reopened.stderr
    ticket = WorkService(vault).get(ident)
    expected_version = version + 1 + (2 if with_commission else 0)
    assert ticket["status"] == "queued" and ticket["version"] == expected_version
    assert ticket["usage"]["reserved_usd"] == pytest.approx(0)
    assert ticket["usage"]["spent_usd"] == pytest.approx(0.03)
    transitions = [row for row in usage_log._read_reservation_entries(vault) if row["type"] == "reconcile"]
    assert [(row["id"], row["disposition"]) for row in transitions] == [
        (reservations[0], "not_sent"), (reservations[1], "settled"),
    ]
    assert usage_log.committed_usd(vault) == pytest.approx(0.03)
    if store is not None:
        commission_row = store._row(store._load(), commission_id)
        assert commission_row["spent_usd"] == pytest.approx(0.03)
        assert commission_row["consumed_requests"] == {
            "attempt-a": [1, 0.0], "attempt-b": [1, 0.03],
        }
        assert commission_row["settled_requests"] == ["attempt-a", "attempt-b"]
        assert [attempt["commission_settlement"] for attempt in ticket["attempts"]] == [
            {"state": "confirmed", "cost_usd": 0.0},
            {"state": "confirmed", "cost_usd": 0.03},
        ]


def test_person_reconciliation_adjusts_commission_once_across_restart(vault, monkeypatch):
    """A person’s durable reconciliation may adjust a settled commission exactly once."""
    from resource_librarian import coordination, usage_log
    from resource_librarian.work_ledger import WorkEffectUncertain

    service = WorkService(vault)
    ctx = person(vault)
    ticket = service.create(ctx, spec(), "person-authorized-commission-adjustment")
    store, commission_id = commission_for(vault, ticket, 1)
    ctx.extras["commission_id"] = commission_id
    attempt_id = "attempt-adjusted-after-reconciliation"
    store.consume(commission_id, request_id=attempt_id, spent_usd=0.02)
    store.settle_spend_if_consumed(commission_id, request_id=attempt_id, spent_usd=0.01)
    ref = f"work:{ticket['id']}:{attempt_id}"
    reservation = usage_log.reserve_budget(vault, estimate_usd=0.02, role="clerk",
                                           task="work", ref=ref)
    usage_log.settle_budget(vault, reservation["id"], outcome="unknown")
    service._record(ticket["id"], status="blocked", approval={"by": "person"},
                    attempts=[{"id": attempt_id, "role": "clerk", "status": "uncertain",
                               "reservation_usd": 0.02, "cost_usd": None,
                               "commission_settlement": {"state": "confirmed", "cost_usd": 0.01}}],
                    usage={"calls": 1, "spent_usd": 0.0, "reserved_usd": 0.02,
                           "active_seconds": 0},
                    effect_uncertainty={"error": "reservation_durability_uncertain",
                                        "reservation_id": reservation["id"], "transition": "settle"})
    current = service.get(ticket["id"])
    evidence = service.record_reconciliation_evidence(
        ctx, ticket["id"], current["version"], attempt_id, "Provider receipt confirms $0.03 actual spend.")
    rows = [{"attempt_id": attempt_id, "disposition": "settled", "cost_usd": 0.03, **evidence}]
    service._save_context(ctx, ticket["id"])
    dispatches = []
    monkeypatch.setattr(service, "_launch", lambda *args, **kwargs: dispatches.append("launch"))

    real_replace = coordination._replace_durable
    commission_path = store.path.resolve()
    replaced_then_failed = False

    def replace_then_report_uncertain(temp, destination):
        nonlocal replaced_then_failed
        if Path(destination).resolve() == commission_path and not replaced_then_failed:
            real_replace(temp, destination)
            replaced_then_failed = True
            raise OSError("commission adjustment visible but confirmation uncertain")
        return real_replace(temp, destination)

    monkeypatch.setattr(coordination, "_replace_durable", replace_then_report_uncertain)
    with pytest.raises(WorkEffectUncertain) as uncertain:
        service.resume(ctx, ticket["id"], current["version"], "person-confirmed settled cost",
                       "person-adjusts-commission", rows)
    assert uncertain.value.effect_uncertainty["request_id"] == attempt_id
    assert replaced_then_failed
    pending = WorkService(vault).get(ticket["id"])
    assert pending["attempts"][0]["commission_settlement"]["state"] == "uncertain"
    assert pending["effect_uncertainty"]["error"] == "commission_settlement_uncertain"
    assert pending["status"] == "blocked"
    assert dispatches == []

    monkeypatch.setattr(coordination, "_replace_durable", real_replace)
    def stop_after_authorized_launch(owner):
        def stop(ticket_id, *args, **kwargs):
            dispatches.append(ticket_id)
            owner._record(ticket_id, status="blocked", reason="test held the authorized launch")
        return stop

    for _ in range(2):
        restarted = WorkService(vault, context_factory=lambda: ctx)
        monkeypatch.setattr(restarted, "_launch", stop_after_authorized_launch(restarted))
        restarted.recover()
    saved = WorkService(vault).get(ticket["id"])
    commission = store._row(store._load(), commission_id)
    assert saved["attempts"][0]["commission_settlement"] == {"state": "confirmed", "cost_usd": 0.03}
    assert saved["attempts"][0]["reconciliation"]["evidence"] == evidence["evidence"]
    assert commission["spent_usd"] == pytest.approx(0.03)
    assert commission["consumed_requests"][attempt_id] == [1, 0.03]
    assert commission["settled_requests"] == [attempt_id]
    adjustments = commission["settlement_adjustments"]
    assert len(adjustments) == 1
    assert adjustments[0]["request_id"] == attempt_id
    assert adjustments[0]["from_usd"] == pytest.approx(0.01)
    assert adjustments[0]["to_usd"] == pytest.approx(0.03)
    assert usage_log.open_reservation_for(vault, ref) == ""
    assert usage_log.committed_usd(vault) == pytest.approx(0.03)
    assert saved["status"] == "blocked" and saved["effect_uncertainty"] is None
    assert dispatches == [ticket["id"]]


def test_process_death_after_commission_adjustment_replacement_recovers_twice(vault, tmp_path):
    """A process exit after the adjustment effect replays it durably before one authorized resume."""
    import subprocess
    import sys

    from resource_librarian import usage_log
    from resource_librarian.work_service import WorkService

    service = WorkService(vault)
    ctx = person(vault)
    ticket = service.create(ctx, spec(), "commission-adjustment-process-death")
    store, commission_id = commission_for(vault, ticket, 1)
    ctx.extras["commission_id"] = commission_id
    attempt_id = "attempt-adjustment-process-death"
    store.consume(commission_id, request_id=attempt_id, spent_usd=0.02)
    store.settle_spend_if_consumed(commission_id, request_id=attempt_id, spent_usd=0.01)
    ref = f"work:{ticket['id']}:{attempt_id}"
    reservation = usage_log.reserve_budget(vault, estimate_usd=0.02, role="clerk",
                                           task="work", ref=ref)
    usage_log.settle_budget(vault, reservation["id"], outcome="unknown")
    service._record(ticket["id"], status="blocked", approval={"by": "person"},
                    attempts=[{"id": attempt_id, "role": "clerk", "status": "uncertain",
                               "reservation_usd": 0.02, "cost_usd": None,
                               "commission_settlement": {"state": "confirmed", "cost_usd": 0.01}}],
                    usage={"calls": 1, "spent_usd": 0.0, "reserved_usd": 0.02,
                           "active_seconds": 0},
                    effect_uncertainty={"error": "reservation_durability_uncertain",
                                        "reservation_id": reservation["id"], "transition": "settle"})
    current = service.get(ticket["id"])
    evidence = service.record_reconciliation_evidence(
        ctx, ticket["id"], current["version"], attempt_id,
        "Offline provider receipt confirms $0.03 actual spend.")
    rows = [{"attempt_id": attempt_id, "disposition": "settled", "cost_usd": 0.03, **evidence}]
    service._save_context(ctx, ticket["id"])
    launch_log = tmp_path / "authorized-recovery-launches.jsonl"
    script = r"""
import json
import os
from pathlib import Path
import runpy
import sys

from resource_librarian import coordination
from resource_librarian.commissions import CommissionStore
from resource_librarian.vault import Vault
from resource_librarian.work_service import WorkService

test_file, root, ticket, version, rows_json, commission, mode, launch_log = sys.argv[1:]
vault = Vault(Path(root))
ctx = runpy.run_path(test_file)["person"](vault)
ctx.extras["commission_id"] = commission
service = WorkService(vault, context_factory=lambda: ctx)
if mode == "crash":
    real_replace = coordination._replace_durable
    commission_path = CommissionStore(vault).path.resolve()
    def replace_then_exit(temp, destination):
        result = real_replace(temp, destination)
        if Path(destination).resolve() == commission_path:
            os._exit(74)
        return result
    coordination._replace_durable = replace_then_exit
    service.resume(ctx, ticket, int(version), "person confirmed settled cost",
                   "commission-adjustment-resume", json.loads(rows_json))
else:
    def launch_once(ticket_id, *args, **kwargs):
        with open(launch_log, "a", encoding="utf-8") as handle:
            handle.write(ticket_id + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        service._record(ticket_id, status="blocked", reason="offline launch gate")
    service._launch = launch_once
    service.recover()
"""

    def run(mode):
        return subprocess.run(
            [sys.executable, "-B", "-c", script, str(Path(__file__).resolve()), str(vault.root),
             ticket["id"], str(current["version"]), json.dumps(rows), commission_id, mode,
             str(launch_log)], capture_output=True, text=True, timeout=30)

    interrupted = run("crash")
    assert interrupted.returncode == 74, interrupted.stderr
    visible = WorkService(vault).get(ticket["id"])
    assert visible["status"] == "blocked"
    assert visible["commission_launch_state"] == "pending"
    assert visible["commission_launch_pending_attempts"] == [attempt_id]
    assert visible["attempts"][0]["commission_settlement"] == {
        "state": "adjustment_authorized", "cost_usd": 0.03}
    for _ in range(2):
        replay = run("recover")
        assert replay.returncode == 0, replay.stderr

    saved = WorkService(vault).get(ticket["id"])
    commission = store._row(store._load(), commission_id)
    assert saved["attempts"][0]["commission_settlement"] == {"state": "confirmed", "cost_usd": 0.03}
    assert saved["attempts"][0]["reconciliation"]["evidence"] == evidence["evidence"]
    assert commission["spent_usd"] == pytest.approx(0.03)
    assert commission["consumed_requests"][attempt_id] == [1, 0.03]
    assert len(commission["settlement_adjustments"]) == 1
    assert commission["settlement_adjustments"][0]["from_usd"] == pytest.approx(0.01)
    assert commission["settlement_adjustments"][0]["to_usd"] == pytest.approx(0.03)
    assert usage_log.committed_usd(vault) == pytest.approx(0.03)
    assert launch_log.read_text(encoding="utf-8").splitlines() == [ticket["id"]]
    assert saved["status"] == "blocked" and saved["effect_uncertainty"] is None


def test_legacy_work_evidence_cannot_authorize_commission_adjustment(vault, monkeypatch):
    """A free-form legacy note cannot authorize changing a settled commission amount."""
    from resource_librarian import usage_log
    from resource_librarian.work_ledger import WorkEffectUncertain

    service = WorkService(vault)
    ctx = person(vault)
    ticket = service.create(ctx, spec(), "legacy-evidence-no-commission-adjustment")
    store, commission_id = commission_for(vault, ticket, 1)
    ctx.extras["commission_id"] = commission_id
    service._save_context(ctx, ticket["id"])
    attempt_id = "attempt-legacy-adjustment"
    store.consume(commission_id, request_id=attempt_id, spent_usd=0.02)
    store.settle_spend_if_consumed(commission_id, request_id=attempt_id, spent_usd=0.01)
    reservation = usage_log.reserve_budget(
        vault, estimate_usd=0.02, role="clerk", task="work",
        ref=f"work:{ticket['id']}:{attempt_id}")
    usage_log.settle_budget(vault, reservation["id"], outcome="unknown")
    service._record(ticket["id"], status="blocked", approval={"by": "person"},
                    attempts=[{"id": attempt_id, "role": "clerk", "status": "uncertain",
                               "reservation_usd": 0.02, "cost_usd": None,
                               "commission_settlement": {"state": "confirmed", "cost_usd": 0.01}}],
                    usage={"calls": 1, "spent_usd": 0.0, "reserved_usd": 0.02,
                           "active_seconds": 0},
                    effect_uncertainty={"error": "reservation_durability_uncertain",
                                        "reservation_id": reservation["id"], "transition": "settle"})
    current = service.get(ticket["id"])
    dispatches = []
    monkeypatch.setattr(service, "_launch", lambda *args, **kwargs: dispatches.append("launch"))
    unbound_evidence = service.artifacts.put({"kind": "work_note", "text": "legacy note"})
    row = {"attempt_id": attempt_id, "disposition": "settled", "cost_usd": 0.03,
           "evidence": unbound_evidence}

    with pytest.raises(WorkEffectUncertain) as conflict:
        service.resume(ctx, ticket["id"], current["version"], "legacy note cannot settle amount",
                       "legacy-adjustment-attempt", [row])

    saved = service.get(ticket["id"])
    commission = store._row(store._load(), commission_id)
    assert conflict.value.effect_uncertainty["error"] == "commission_settlement_conflict"
    assert saved["status"] == "blocked" and dispatches == []
    assert saved["attempts"][0]["commission_settlement"] == {"state": "confirmed", "cost_usd": 0.01}
    assert commission["spent_usd"] == pytest.approx(0.01)
    assert commission["consumed_requests"][attempt_id] == [1, 0.01]
    assert commission.get("settlement_adjustments", []) == []


@pytest.mark.parametrize("boundary", ["work_settlement", "commission_settlement"])
def test_work_process_exit_after_answered_round_reuses_durable_reply(vault, boundary):
    import sys

    from resource_librarian import usage_log

    service, ctx, _ = configured(vault)
    ticket = service.create(ctx, spec(), "answered-round-exit")
    store, commission = commission_for(vault, ticket, 1)
    ident = ticket["id"]
    ctx.extras["commission_id"] = commission
    service._record(ident, status="running",
                    approval={"by": "person", "spec_sha256": digest(service.get(ident)["spec"])})
    vault.set_setting("budget", "ceiling_usd", 1.0)
    script = r"""
import os
from pathlib import Path
import runpy
import sys

from resource_librarian.model_invocation import InvocationRuntime
from resource_librarian.vault import Vault
from resource_librarian.commissions import CommissionStore

tests, root, ticket, commission, step = sys.argv[1:]
vault = Vault(Path(root))
fixture = runpy.run_path(tests)
service, ctx, workers = fixture["configured"](vault, ["durable answer"])
ctx.extras["commission_id"] = commission
ctx.extras["invocation_runtime"] = InvocationRuntime(budget_vault=vault, cost_estimator=lambda *_: 0.02)
worker = workers["research_helper"]
chat = worker.chat_cancellable

def dispatch(*args, **kwargs):
    if not step.startswith("interrupt_"):
        raise AssertionError("replaying answered work must not call the provider")
    return chat(*args, **kwargs)

worker.chat_cancellable = dispatch
if step == "interrupt_work_settlement":
    change = service._change

    def cut_after_work_settlement(ident, key, arguments, *args, **kwargs):
        value = change(ident, key, arguments, *args, **kwargs)
        if arguments.get("operation") == "settle":
            os._exit(73)
        return value

    service._change = cut_after_work_settlement
elif step == "interrupt_commission_settlement":
    save = CommissionStore._save

    def cut_after_commission_settlement(owner, data):
        value = save(owner, data)
        if any(row.get("settled_requests") for row in data.get("commissions", [])):
            os._exit(74)
        return value

    CommissionStore._save = cut_after_commission_settlement
else:
    service._load_context = lambda *_: ctx
    service._launch = lambda *_args, **_kwargs: None
    service.recover()
    assert service.get(ticket)["status"] == "queued"
assert service.call(ticket, ctx, "research_helper", "system", "question",
                    logical_slot="research:0") == "durable answer"
"""

    def run(step):
        return subprocess.run(
            [sys.executable, "-B", "-c", script, str(Path(__file__).resolve()), str(vault.root), ident,
             commission, step],
            capture_output=True, text=True, timeout=25,
        )

    interrupted = run("interrupt_" + boundary)
    assert interrupted.returncode == (73 if boundary == "work_settlement" else 74), interrupted.stderr
    commission_row = store._row(store._load(), commission)
    assert len(commission_row["consumed_requests"]) == 1
    attempt_id, (steps, reserved_cost) = next(iter(commission_row["consumed_requests"].items()))
    assert commission_row["spent_usd"] == pytest.approx(reserved_cost)
    for _ in range(2):
        reopened = run("replay")
        assert reopened.returncode == 0, reopened.stderr
    ticket = WorkService(vault).get(ident)
    assert len(ticket["attempts"]) == 1
    assert ticket["attempts"][0]["status"] == "settled"
    assert ticket["usage"]["spent_usd"] == pytest.approx(0.001)
    assert [row["type"] for row in usage_log._read_reservation_entries(vault)] == [
        "reserve", "dispatch", "settle", "dispatch_finished"]
    assert usage_log.committed_usd(vault) == pytest.approx(0.001)
    commission_row = store._row(store._load(), commission)
    assert commission_row["spent_usd"] == pytest.approx(0.001)
    assert commission_row["consumed_requests"][attempt_id] == [steps, pytest.approx(0.001)]
    assert commission_row["settled_requests"] == [attempt_id]


def test_work_recovery_distinguishes_same_input_round_slots(vault):
    service, ctx, workers = configured(vault, ["round one", "round two"])
    ident = service.create(ctx, spec(), "round-slots")["id"]

    def call(service, slot, prompt="identical input"):
        return service.call(ident, ctx, "research_helper", "system", prompt,
                            planning=True, logical_slot=slot)

    assert call(service, "research:0") == "round one"
    assert call(service, "research:1") == "round two"
    service._record(ident, recover_response=True)
    restarted = WorkService(vault)
    assert call(restarted, "research:0") == "round one"
    assert call(restarted, "research:1") == "round two"
    with pytest.raises(WorkError, match="WORK_ROUND_RECONCILIATION"):
        call(restarted, "research:1", "changed input")
    assert workers["research_helper"].calls == 2


def test_work_new_generation_uses_new_round_effect_and_reuses_only_that_answer(vault):
    from resource_librarian import usage_log
    from resource_librarian.model_invocation import InvocationRuntime

    service, ctx, workers = configured(vault, ["generation one", "generation two"])
    ident = service.create(ctx, spec(), "generation-rounds")["id"]
    vault.set_setting("budget", "ceiling_usd", 1.0)
    ctx.extras["invocation_runtime"] = InvocationRuntime(
        budget_vault=vault, cost_estimator=lambda *_args: 0.02,
    )

    def call(owner):
        return owner.call(ident, ctx, "research_helper", "system", "same prompt",
                          planning=True, logical_slot="research:0")

    assert call(service) == "generation one"
    previous = service.get(ident)
    changed = service.update(ctx, ident, previous["version"],
                             {"objective": "A new approved generation"}, "new-generation")
    assert changed["generation"] == 2
    assert call(service) == "generation two"

    restarted = WorkService(vault)
    assert call(restarted) == "generation two"
    attempts = [attempt for attempt in restarted.get(ident)["attempts"]
                if attempt["role"] == "research_helper" and attempt.get("logical_slot") == "research:0"]
    assert [attempt["generation"] for attempt in attempts] == [1, 2]
    assert [attempt["status"] for attempt in attempts] == ["settled", "settled"]
    ticket = restarted.get(ident)
    assert ticket["usage"]["calls"] == 2
    assert ticket["usage"]["reserved_usd"] == pytest.approx(0)
    assert ticket["usage"]["spent_usd"] == pytest.approx(0.002)
    assert workers["research_helper"].calls == 2
    refs = [f"work:{ident}:{attempt['id']}" for attempt in attempts]
    rows = usage_log._read_reservation_entries(vault)
    assert [row["type"] for row in rows] == [
        "reserve", "dispatch", "settle", "dispatch_finished",
        "reserve", "dispatch", "settle", "dispatch_finished"]
    assert [rows[0]["ref"], rows[4]["ref"]] == refs
    assert all(row["id"] == rows[0]["id"] for row in rows[:4])
    assert all(row["id"] == rows[4]["id"] for row in rows[4:])
    assert usage_log.committed_usd(vault) == pytest.approx(0.002)


def test_work_recovery_blocks_ambiguous_legacy_rounds(vault):
    service, ctx, workers = configured(vault, ["round one", "round two"])
    ident = service.create(ctx, spec(), "legacy-rounds")["id"]

    def call(service):
        return service.call(ident, ctx, "research_helper", "system", "identical input", planning=True)

    assert call(service) == "round one"
    assert call(service) == "round two"
    service._record(ident, recover_response=True)
    with pytest.raises(WorkError, match="WORK_ROUND_RECONCILIATION"):
        call(WorkService(vault))
    assert workers["research_helper"].calls == 2


def test_review_round_identity_is_separate_from_prompt_integrity(vault):
    service, ctx, workers = configured(vault)
    workers["oracle"].answers = iter([
        '{"accepted":true,"coverage_complete":true,"findings":[]}',
        '{"accepted":true,"coverage_complete":true,"findings":[]}',
    ])
    ident = service.create(ctx, spec(), "review-round-identity")["id"]
    service._record(ident, approval={"spec_sha256": digest(service.get(ident)["spec"])})
    result = {"findings": ["same accepted evidence"], "extracts": [],
              "counterevidence": [], "gaps": []}
    assert service._review(ident, ctx, {}, result, "research_helper", "research:0")["accepted"]
    with pytest.raises(WorkError, match="WORK_ROUND_RECONCILIATION"):
        service._review(ident, ctx, {}, {**result, "findings": ["changed evidence"]},
                        "research_helper", "research:0")
    assert service._review(ident, ctx, {}, result, "research_helper", "research:1")["accepted"]
    restarted = WorkService(vault)
    assert restarted._review(ident, ctx, {}, result, "research_helper", "research:0")["accepted"]
    assert restarted._review(ident, ctx, {}, result, "research_helper", "research:1")["accepted"]
    assert workers["oracle"].calls == 2
