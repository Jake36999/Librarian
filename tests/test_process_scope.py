"""An out-of-prediction step is still inside the pinned parent mandate."""
from datetime import datetime, timedelta, timezone
import threading

import pytest
import yaml

from resource_librarian import tools, workflows, process_scope
from resource_librarian.commissions import CommissionStore
from resource_librarian.model_invocation import InvocationRuntime
from resource_librarian.providers import Reply, Scripted
from resource_librarian.registry import Context
from resource_librarian.rules import Refusal
from resource_librarian.usage_log import committed_usd


def definition(max_calls):
    return {"workflow": "bounded-review", "purpose": "Locate the two approved notes",
            "mandate": {"effects": ["read"], "max_tier": "consult", "open_world": False},
            "scope_adjudication": {"predicted": [], "max_calls": max_calls},
            "steps": [{"id": "first", "action": "list_files", "args": {"folder": "Inbox"}},
                      {"id": "second", "action": "list_files", "args": {"folder": "Sources"}}]}


def test_exact_scope_checkpoint_rejects_agent_and_accepts_person_once(vault, monkeypatch):
    library = workflows.Library(vault)
    spec = definition(0)
    spec["steps"][1]["depends_on"] = ["first"]
    library.save(yaml.safe_dump(spec), accepted_by_person=True)
    agent = Context(tier="contribute", vault=vault)
    person = Context(tier="curate", vault=vault, extras={"caller_kind": "person"})
    monkeypatch.setattr(process_scope, "judge", lambda *args: pytest.fail("scope cap was bypassed"))
    first = workflows.Runner(library, agent).start("bounded-review")
    assert first["reason"] == "scope_person" and first["at"] == "first"
    with pytest.raises(Refusal, match="only a person"):
        workflows.Runner(library, agent).resume(first["run"], {"first": "approve_once"})
    before = workflows.RunStore(vault).events(first["run"])
    with pytest.raises(workflows.DefinitionError, match="exact paused step"):
        workflows.Runner(library, person).resume(first["run"], {"first": "approve_once", "future": "approve_once"})
    assert workflows.RunStore(vault).events(first["run"]) == before
    second = workflows.Runner(library, person).resume(first["run"], {"first": "approve_once"})
    assert second["reason"] == "scope_person" and second["at"] == "second"
    done = workflows.Runner(library, person).resume(first["run"], {"second": "approve_once"})
    assert done["status"] == "finished"
    assert [row["model"] for row in done["scope_decisions"]] == ["person", "person"]
    before = workflows.RunStore(vault).events(first["run"])
    with pytest.raises(workflows.DefinitionError, match="finished"):
        workflows.Runner(library, person).resume(first["run"], {"second": "approve_once"})
    assert workflows.RunStore(vault).events(first["run"]) == before


def test_oracle_requires_independence_and_reserves_both_budgets(vault, monkeypatch):
    library = workflows.Library(vault)
    library.save(yaml.safe_dump(definition(1)), accepted_by_person=True)
    vault.set_setting("budget", "ceiling_usd", 0.50)
    owner = Context(tier="curate", vault=vault, extras={"caller_kind": "person"})
    store = CommissionStore(vault)
    grant = store.create(owner, process="bounded-review", inputs={}, permitted_decisions=[],
                         allowed_tools=["list_files"], expires_at=(datetime.now(timezone.utc) +
                         timedelta(hours=1)).isoformat(), step_budget=5, spend_ceiling_usd=0.20)
    token = grant["commission_id"]
    called = []

    def reply(*args):
        row = store._row(store._load(), token)
        assert row["spent_usd"] == pytest.approx(0.01)
        assert committed_usd(vault) == pytest.approx(0.01)
        called.append(True)
        return Reply(text='{"decision":"allow","reason":"The exact read is in scope."}',
                     model="scope-oracle", usage={"estimated_cost_usd": 0.0})

    provider = Scripted(reply)
    provider.model = "scope-oracle"
    runtime = InvocationRuntime(budget_vault=vault, cost_estimator=lambda *args: 0.01)
    agent = Context(tier="contribute", vault=vault, session="",
                    extras={"caller_kind": "mcp", "commission_id": token, "invocation_runtime": runtime,
                            "work_route": lambda role, context: {"provider": provider},
                            "cancel": threading.Event(), "model": "scope-oracle"})
    from resource_librarian.session import SessionStore
    agent.session = SessionStore(vault).new("explore").id
    proposal = {"purpose": "warehouse study"}
    unqualified = process_scope.judge(agent, "bounded-review", "scope1", "r1", proposal,
                                      expected_commission=grant["commission_ref"])
    assert unqualified["decision"] == "person" and not called
    agent.extras["model"] = "scope-lead"
    result = workflows.Runner(library, agent).start("bounded-review")
    events = workflows.RunStore(vault).events(result["run"])
    assert result.get("reason") == "scope_person" and result.get("at") == "second", result
    assert len(called) == 1 and len([e for e in events if e["type"] == "scope_dispatched"]) == 1
    assert any(row["decision"] == "allow" and row["model"] == "scope-oracle" for row in events
               if row["type"] == "scope_decision")


def test_scope_settlement_uncertainty_survives_workflow_restart_without_oracle_replay(vault, monkeypatch):
    """A typed post-effect settlement failure stays a person-owned workflow pause."""
    from resource_librarian.commissions import CommissionSettlementUncertain

    library = workflows.Library(vault)
    spec = definition(1)
    spec["steps"][1]["depends_on"] = ["first"]
    library.save(yaml.safe_dump(spec), accepted_by_person=True)
    vault.set_setting("budget", "ceiling_usd", 0.50)
    owner = Context(tier="curate", vault=vault, extras={"caller_kind": "person"})
    store = CommissionStore(vault)
    grant = store.create(owner, process="bounded-review", inputs={}, permitted_decisions=[],
                         allowed_tools=["list_files"], expires_at=(datetime.now(timezone.utc) +
                         timedelta(hours=1)).isoformat(), step_budget=5, spend_ceiling_usd=0.20)
    called = []

    def reply(*_args):
        called.append("oracle")
        return Reply(text='{"decision":"allow","reason":"The exact read is in scope."}',
                     model="scope-oracle", usage={"estimated_cost_usd": 0.0})

    provider = Scripted(reply)
    provider.model = "scope-oracle"
    runtime = InvocationRuntime(budget_vault=vault, cost_estimator=lambda *args: 0.01)
    agent = Context(tier="contribute", vault=vault, extras={
        "caller_kind": "mcp", "commission_id": grant["commission_id"],
        "invocation_runtime": runtime,
        "work_route": lambda role, context: {"provider": provider},
        "cancel": threading.Event(), "model": "scope-oracle"})
    from resource_librarian.session import SessionStore
    agent.session = SessionStore(vault).new("explore").id
    agent.extras["model"] = "scope-lead"

    real_settle = CommissionStore.settle_spend
    request_ids = []

    def settle_then_report_uncertain(store_owner, commission_id, **kwargs):
        request_ids.append(kwargs["request_id"])
        real_settle(store_owner, commission_id, **kwargs)
        raise CommissionSettlementUncertain(kwargs["request_id"])

    monkeypatch.setattr(CommissionStore, "settle_spend", settle_then_report_uncertain)
    paused = workflows.Runner(library, agent).start("bounded-review")
    assert paused["status"] == "paused"
    assert paused["reason"] == "scope_uncertain"
    assert paused["effect_uncertain"] is True
    uncertainty = paused["reconciliation"]
    assert uncertainty == {"error": "commission_settlement_uncertain", "effect_uncertain": True,
                           "request_id": request_ids[0], "transition": "settle"}
    assert called == ["oracle"]

    persisted = workflows.RunStore(vault).events(paused["run"])
    assert not [event for event in persisted if event.get("type") == "scope_decision"
                and event.get("key") == "first"]
    assert persisted[-1]["reconciliation"] == uncertainty

    restarted = workflows.Runner(library, agent).resume(paused["run"])
    assert restarted["reason"] == "scope_uncertain"
    assert restarted["reconciliation"] == uncertainty
    assert called == ["oracle"]

    monkeypatch.setattr(CommissionStore, "settle_spend", real_settle)
    person = Context(tier="curate", vault=vault, extras={"caller_kind": "person"})
    resolved = workflows.Runner(library, person).resume(paused["run"], {"first": "approve_once"})
    assert resolved["status"] == "paused" and resolved["at"] == "second"
    events = workflows.RunStore(vault).events(paused["run"])
    assert len([event for event in events if event.get("type") == "scope_dispatched"]) == 1
    decision = next(event for event in events if event.get("type") == "scope_decision"
                    and event.get("key") == "first")
    assert decision["decision"] == "allow"
    assert decision["resolves_uncertainty"] == uncertainty
    assert called == ["oracle"]


def test_scope_checkpoint_identifies_truncated_argument_preview(vault):
    spec = definition(0)
    spec["steps"][0]["args"]["folder"] = "x" * 1200
    spec["steps"][1]["depends_on"] = ["first"]
    library = workflows.Library(vault)
    library.save(yaml.safe_dump(spec), accepted_by_person=True)
    result = workflows.Runner(library, Context(tier="contribute", vault=vault)).start("bounded-review")
    assert result["reason"] == "scope_person"
    assert result["argument_preview_truncated"] is True
    assert len(result["argument_preview"]) == 1000
    assert "preview truncated" in result["question"]
    assert result["scope_sha256"] in result["question"]


def test_scope_decline_stops_action_and_dependent_dispatch(vault):
    spec = definition(0)
    spec["steps"][1]["depends_on"] = ["first"]
    library = workflows.Library(vault)
    library.save(yaml.safe_dump(spec), accepted_by_person=True)
    worker = Context(tier="contribute", vault=vault)
    person = Context(tier="curate", vault=vault, extras={"caller_kind": "person"})
    paused = workflows.Runner(library, worker).start("bounded-review")
    assert paused["reason"] == "scope_person"
    failed = workflows.Runner(library, person).resume(paused["run"], {"first": "decline"})
    assert failed["status"] == "failed"
    assert failed["result"]["error"] == "scope_declined"
    events = workflows.RunStore(vault).events(paused["run"])
    assert not [e for e in events if e["type"] == "dispatch"]
    decisions = [e for e in events if e["type"] == "scope_decision"]
    assert len(decisions) == 1 and decisions[0]["decision"] == "decline"
    with pytest.raises(workflows.DefinitionError, match="failed"):
        workflows.Runner(library, person).resume(paused["run"], {"first": "approve_once"})
    assert workflows.RunStore(vault).events(paused["run"]) == events


def test_concurrent_resume_cannot_apply_same_scope_choice_twice(vault, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    library = workflows.Library(vault)
    spec = definition(0)
    spec["steps"][1]["depends_on"] = ["first"]
    library.save(yaml.safe_dump(spec), accepted_by_person=True)
    worker = Context(tier="contribute", vault=vault)
    person = Context(tier="curate", vault=vault, extras={"caller_kind": "person"})
    paused = workflows.Runner(library, worker).start("bounded-review")
    entered = threading.Event()
    release = threading.Event()
    original = workflows.Runner._one

    def held_first(self, step, scope, key):
        if key == "first":
            entered.set()
            assert release.wait(10)
        return original(self, step, scope, key)

    monkeypatch.setattr(workflows.Runner, "_one", held_first)
    def resume():
        try:
            return workflows.Runner(library, person).resume(paused["run"], {"first": "approve_once"})
        except workflows.DefinitionError as exc:
            return str(exc)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(resume)
        assert entered.wait(10)
        second = pool.submit(resume)
        release.set()
        outcomes = [first.result(timeout=15), second.result(timeout=15)]
    assert sum(isinstance(out, dict) and out.get("at") == "second" for out in outcomes) == 1
    assert sum(isinstance(out, str) and any(
        detail in out for detail in ("exact paused step", "still has an active execution owner"))
        for out in outcomes) == 1, outcomes
    events = workflows.RunStore(vault).events(paused["run"])
    assert len([event for event in events if event["type"] == "dispatch" and event["key"] == "first"]) == 1


def test_scope_cap_groups_resolvable_steps_with_individual_decisions(vault):
    library = workflows.Library(vault)
    library.save(yaml.safe_dump(definition(0)), accepted_by_person=True)
    worker = Context(tier="contribute", vault=vault)
    person = Context(tier="curate", vault=vault, extras={"caller_kind": "person"})
    paused = workflows.Runner(library, worker).start("bounded-review")
    assert [row["step"] for row in paused["scope_requests"]] == ["first", "second"]
    assert paused["scope_requests"][0]["scope_sha256"] != paused["scope_requests"][1]["scope_sha256"]
    from resource_librarian.app import Action
    visible = Action(id="synthetic", name="bounded-review", status="paused", result=paused).public()
    assert visible["scope_requests"] == paused["scope_requests"]
    with pytest.raises(workflows.DefinitionError):
        workflows.Runner(library, person).resume(paused["run"], {"first": "approve_once"})
    with pytest.raises(Refusal):
        workflows.Runner(library, worker).resume(paused["run"], {"first": "approve_once", "second": "decline"})
    result = workflows.Runner(library, person).resume(paused["run"], {"first": "approve_once", "second": "decline"})
    assert result["status"] == "failed" and result["result"]["error"] == "scope_declined"
    events = workflows.RunStore(vault).events(paused["run"])
    assert [e["key"] for e in events if e["type"] == "dispatch"] == ["first"]
    decisions = [e for e in events if e["type"] == "scope_decision"]
    assert [e["decision"] for e in decisions] == ["allow", "decline"]


def test_scope_group_survives_cancellation_without_repeating_finished_step(vault, monkeypatch):
    library = workflows.Library(vault)
    library.save(yaml.safe_dump(definition(0)), accepted_by_person=True)
    worker = Context(tier="contribute", vault=vault)
    cancel = threading.Event()
    person = Context(tier="curate", vault=vault, extras={"caller_kind": "person", "cancel": cancel})
    paused = workflows.Runner(library, worker).start("bounded-review")
    original = workflows.Runner._one
    def cancel_after_first(self, step, scope, key):
        result = original(self, step, scope, key)
        if key == "first" and not getattr(cancel, "triggered_once", False):
            cancel.triggered_once = True
            cancel.set()
        return result
    monkeypatch.setattr(workflows.Runner, "_one", cancel_after_first)
    stopped = workflows.Runner(library, person).resume(paused["run"], {"first": "approve_once", "second": "approve_once"})
    assert stopped["reason"] == "cancelled by a person" and stopped["at"] == "second"
    cancel.clear()
    done = workflows.Runner(library, person).resume(paused["run"])
    assert done["status"] == "finished"
    events = workflows.RunStore(vault).events(paused["run"])
    assert [e["key"] for e in events if e["type"] == "dispatch"] == ["first", "second"]
    assert [e["decision"] for e in events if e["type"] == "scope_decision"] == ["allow", "allow"]


def test_scope_group_excludes_unresolved_and_conditional_actions(vault):
    spec = definition(0)
    spec["steps"].extend([
        {"id": "unresolved", "action": "list_files", "args": {"folder": {"from": "steps.first.folder"}}},
        {"id": "conditional", "action": "list_files", "args": {"folder": "Inbox"}, "when": {"from": "steps.first.folder", "is": "Inbox"}},
    ])
    library = workflows.Library(vault)
    library.save(yaml.safe_dump(spec), accepted_by_person=True)
    paused = workflows.Runner(library, Context(tier="contribute", vault=vault)).start("bounded-review")
    assert [row["step"] for row in paused["scope_requests"]] == ["first", "second"]


def test_group_approval_with_changed_digest_cannot_authorize_next_action(vault, monkeypatch):
    import json
    library = workflows.Library(vault)
    library.save(yaml.safe_dump(definition(0)), accepted_by_person=True)
    cancel = threading.Event()
    person = Context(tier="curate", vault=vault, extras={"caller_kind": "person", "cancel": cancel})
    paused = workflows.Runner(library, Context(tier="contribute", vault=vault)).start("bounded-review")
    original = workflows.Runner._one
    def stop_after_first(self, step, scope, key):
        result = original(self, step, scope, key)
        if key == "first" and not getattr(cancel, "triggered_once", False):
            cancel.triggered_once = True
            cancel.set()
        return result
    monkeypatch.setattr(workflows.Runner, "_one", stop_after_first)
    stopped = workflows.Runner(library, person).resume(paused["run"], {"first": "approve_once", "second": "approve_once"})
    assert stopped["reason"] == "cancelled by a person"
    path = workflows.RunStore(vault).path(paused["run"])
    events = [json.loads(line) for line in path.read_text(encoding="utf8").splitlines()]
    batch = next(e for e in events if e["type"] == "scope_batch_choices")
    next(row for row in batch["choices"] if row["key"] == "second")["scope_sha256"] = "0" * 64
    path.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf8")
    cancel.clear()
    resumed = workflows.Runner(library, person).resume(paused["run"])
    assert resumed["reason"] == "scope_person" and resumed["at"] == "second"
    assert [e["key"] for e in workflows.RunStore(vault).events(paused["run"]) if e["type"] == "dispatch"] == ["first"]
