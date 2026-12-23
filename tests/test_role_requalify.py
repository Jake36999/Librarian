"""Remedy R6 (G3): a role's model that cannot do the live work is re-qualified and swapped.

No network: the model calls are a fake App's, and the work-role probes are an injected probe."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from resource_librarian import repair, role_requalify, tools, work_qualification  # noqa: F401
from resource_librarian.checkpoints import CheckpointStore
from resource_librarian.oracle import independence
from resource_librarian.registry import REGISTRY, Context
from resource_librarian.role_routes import RoleRouteBinding, RoleRouteStore
from resource_librarian.tickets import TicketStore
from resource_librarian.work_ledger import WorkError
from resource_librarian.work_qualification import CONTRACT
from resource_librarian.work_service import WorkService
from resource_librarian.providers import OpenAICompatible

HOST = "preset-deepinfra"
GEMMA = "google/gemma-4-26B-A4B-it"
V4PRO = "deepseek-ai/DeepSeek-V4-Pro"
QCODER = "Qwen/Qwen3-Coder-480B-A35B-Instruct-Turbo"
QWEN_ORACLE = "Qwen/Qwen3.5-397B-A17B"


# -- a fake Core -----------------------------------------------------------------------

class FakeQualifications:
    def __init__(self):
        self.rows, self.status, self.n = [], {}, 0

    def add(self, model, role, level, outcome, scenario="default", repeat=None):
        self.n += 1
        row = SimpleNamespace(id=f"run{self.n}", host_id=HOST, model_id=model, role=role, level=level,
                              outcome=outcome, scenario=scenario, compatibility_fingerprint="c",
                              behavior_fingerprint="b",
                              probe_validation={"configured_effort": "", "repeat": repeat, "passed": outcome == "pass"})
        self.rows.append(row)
        return row

    def runs_for(self, host, model, role):
        return [r for r in self.rows if (r.host_id, r.model_id, r.role) == (host, model, role)]

    def get(self, host, model, role):
        status = self.status.get((model, role))
        return SimpleNamespace(status=status) if status else None


class FakeApp:
    """What role_requalify reaches on the App: the vault, the stores, the spend log, set_role_route."""

    def __init__(self, vault, passing=(), l1_failing=(), status=None):
        self.vault = vault
        self.qualifications = FakeQualifications()
        self.role_routes = RoleRouteStore(vault)
        self.passing, self.l1_failing = set(passing), set(l1_failing)
        self.spend = 0.0
        self.usage_log = SimpleNamespace(spent=lambda: self.spend)
        self.screens, self.probed, self.routed = [], [], []
        for key, value in (status or {}).items():
            self.qualifications.status[key] = value

    def _qualification_fingerprints(self, host, model, role):
        return {"compatibility": "c", "behavior": "b"}

    def run_qualification(self, host, model, role, level="L0", confirm_spend=False):
        if level == "L0":
            return {"run": {"id": "l0", "outcome": "pass"}}
        self.screens.append((model, role))
        self.spend += 0.04
        ok = model not in self.l1_failing
        run = self.qualifications.add(model, role, "L1", "pass" if ok else "fail")
        # The Core rates a failed route experimental, a passing L1 screened.
        self.qualifications.status[(model, role)] = "screened" if ok else "experimental"
        return {"run": {"id": run.id, "outcome": run.outcome}}

    def set_role_route(self, role, route):
        self.routed.append((role, route))
        rows = self.role_routes.raw()
        rows[role] = RoleRouteBinding(role=role, host_id=route["host_id"], model_id=route["model"],
                                      protocol="openai_chat", source="explicit")
        self.role_routes.save(rows)
        return {"role": role, "route": {"host_id": route["host_id"], "model": route["model"]}, "warnings": []}


def fake_probe(app, role, model, repeat, *, host_id=HOST, effort=""):
    app.probed.append((model, repeat))
    app.spend += 0.10
    ok = model in app.passing
    run = app.qualifications.add(model, role, "L2", "pass" if ok else "fail", scenario=CONTRACT, repeat=repeat)
    if not ok:
        app.qualifications.status[(model, role)] = "experimental"
    return {"passed": ok, "evidence_run": run.id, "response": "{}"}


@pytest.fixture
def probes(monkeypatch):
    monkeypatch.setattr(work_qualification, "run_probe", fake_probe)


def assign_roles(vault, **models):
    rows = RoleRouteStore(vault).raw()
    for role, model in models.items():
        rows[role] = RoleRouteBinding(role=role, host_id=HOST, model_id=model, protocol="openai_chat",
                                      source="explicit")
    RoleRouteStore(vault).save(rows)


# -- the ticket class, the remedy, the catalogue ----------------------------------------

def test_the_ticket_class_and_the_remedy_are_catalogued(vault):
    from resource_librarian.tickets import routing
    spec = routing()["classes"]["unsuitable_role_model"]
    assert (spec["owner"], spec["queue"], spec["review_days"]) == ("doctor", "tickets", 1)
    assert spec["title"] == "A role's model cannot do the live work in its format or time"
    ticket = TicketStore(vault).ensure("unsuitable_role_model", "role:clerk:" + GEMMA)
    remedy = repair.match_remedy(ticket)
    assert remedy["id"] == "R6" and remedy["workflow"] == "requalify-role"
    assert remedy["scope_prefix"] == "role:" and remedy["ticket_class"] == "unsuitable_role_model"
    mandate = remedy["mandate"]
    assert (mandate["max_tier"], mandate["effects"], mandate["changes"]) == ("curate", ["read", "write"], ["config"])
    assert mandate["open_world"] is True and mandate["writes_originals"] is False
    assert mandate["max_paid_calls"] == 15 and remedy["workflow_inputs"]["budget_usd"] == 0.5
    assert remedy["budget_seconds"] == 3600 and mandate["max_seconds"] == 3600
    assert "set_role_route" in remedy["compensation"]
    # R5 is untouched.
    r5 = repair.match_remedy({"class": "mapped_shortfall", "scope": "findability:x"})
    assert r5["id"] == "R5" and r5["mandate"]["max_paid_calls"] == 0


def test_the_remedy_is_within_its_blast_radius(vault):
    remedy = repair.load_catalogue()["R6"]
    blast = repair.assess_blast_radius(vault, remedy)
    assert blast["within_radius"], blast["violations"]
    assert blast["manifest"]["rollup"]["changes"] == ["config"]
    assert blast["effective_mandate"]["max_paid_calls"] == 15


def test_the_default_candidates_are_the_pilots(vault):
    config = vault.config()
    assert role_requalify.candidates_for(config, "clerk") == [V4PRO, QCODER]
    assert role_requalify.candidates_for(config, "oracle") == [
        "Qwen/Qwen3-235B-A22B-Instruct-2507", "openai/gpt-oss-120b", "XiaomiMiMo/MiMo-V2.6-Pro"]
    assert role_requalify.candidates_for(config, "research_helper") == [GEMMA]
    assert role_requalify.candidates_for({"role_candidates": {"clerk": ["a/b"]}}, "clerk") == ["a/b"]


# -- raising the ticket -----------------------------------------------------------------

def attempt(n, role="clerk", model=GEMMA, **extra):
    return {"id": f"a{n}", "role": role, "model": model, "status": "settled", "generation": 1,
            "response_ref": f"work:r{n}", **extra}


GOOD_PATCH = json.dumps({"bases": {"x.py": "0" * 64},
                         "patch": "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a\n+b\n"})


def make_ticket(attempts, spec_type="implementation"):
    return {"id": "t1", "status": "failed", "generation": 1, "spec": {"type": spec_type}, "attempts": attempts}


def reader(texts):
    return lambda ref: texts[ref]


def test_format_refusals_raise_it_when_every_refused_reply_failed_the_format_check():
    bare = json.dumps({"bases": {}, "patch": "@@ -1 +1 @@\n-a\n+b\n"})     # no diff --git header
    ticket = make_ticket([attempt(1), attempt(2), attempt(3)])
    texts = {"work:r1": bare, "work:r2": "```json\nnot an object", "work:r3": bare}
    found = role_requalify.suitability_findings(ticket, "WORK_CONTROLLER_REJECTED: x", text_of=reader(texts))
    assert [(f["role"], f["model"], f["pattern"]) for f in found] == [("clerk", GEMMA, "format")]
    assert found[0]["attempt_ids"] == ["a1", "a2", "a3"] and found[0]["refused"] == 3
    assert found[0]["ticket_id"] == "t1" and found[0]["failure_codes"] == ["WORK_CONTROLLER_REJECTED"]
    # One usable reply among them: the refusals are not all about format.
    texts["work:r2"] = GOOD_PATCH
    assert role_requalify.suitability_findings(
        ticket, "WORK_RESULT_REPAIRS_EXHAUSTED: x", text_of=reader(texts)) == []
    # A patch the Core refused when it applied it was marked by the work path.
    marked = make_ticket([attempt(1, reply_refused="format"), attempt(2, reply_refused="format")])
    found = role_requalify.suitability_findings(marked, "WORK_RESULT_REPAIRS_EXHAUSTED: y", text_of=reader(texts))
    assert found and found[0]["pattern"] == "format"
    # ...but a substance refusal (checks failed) is not a format failure.
    substance = make_ticket([attempt(1, reply_refused="substance"), attempt(2, reply_refused="format")])
    assert role_requalify.suitability_findings(
        substance, "WORK_CONTROLLER_REJECTED: y", text_of=reader({"work:r1": GOOD_PATCH, "work:r2": GOOD_PATCH})) == []


def test_two_role_timeouts_on_one_model_raise_it_but_the_tickets_own_deadline_does_not():
    late = dict(status="uncertain", timed_out=True, timeout_bounded_by_ticket=False, failure="provider_transport",
                effective_request={"role_timeout_seconds": 120.0})
    ticket = make_ticket([attempt(1, "repair", "ByteDance/Seed-2.0-code", **late),
                          attempt(2, "repair", "ByteDance/Seed-2.0-code", **late)])
    found = role_requalify.suitability_findings(ticket, "", text_of=reader({}))
    assert [(f["role"], f["pattern"], f["timeouts"]) for f in found] == [("repair", "timeout", 2)]
    assert found[0]["timeout_seconds"] == [120.0]
    one = make_ticket([attempt(1, "repair", **late)])
    assert role_requalify.suitability_findings(one, "", text_of=reader({})) == []
    deadline = {**late, "timeout_bounded_by_ticket": True}
    capped = make_ticket([attempt(1, "repair", **deadline), attempt(2, "repair", **deadline)])
    assert role_requalify.suitability_findings(capped, "", text_of=reader({})) == []


def test_two_over_limit_attempts_for_one_role_and_model_raise_it():
    ticket = make_ticket([attempt(1, "oracle", "m/x", output_over_limit=True),
                          attempt(2, "oracle", "m/x", output_over_limit=True),
                          attempt(3, "oracle", "m/y", output_over_limit=True)])
    found = role_requalify.suitability_findings(ticket, "", text_of=reader({}))
    assert [(f["model"], f["pattern"], f["over_limit"]) for f in found] == [("m/x", "output_over_limit", 2)]
    assert found[0]["failure_codes"] == ["provider_output_over_limit"]


def test_budget_authority_and_cancellation_stops_raise_nothing():
    bare = json.dumps({"bases": {}, "patch": "no header"})
    texts = {"work:r1": bare, "work:r2": bare}
    for error in ("WORK_TIME_BUDGET_EXHAUSTED", "WORK_REPAIR_BUDGET: x", "WORK_PROFILE_COST_BUDGET",
                  "WORK_COMMISSION_REFUSED: x", "WORK_AUTHORITY: x", "WORK_BOUNDARY: x"):
        ticket = make_ticket([attempt(1), attempt(2)])
        assert role_requalify.suitability_findings(ticket, error, text_of=reader(texts)) == [], error
    ticket = make_ticket([attempt(1), attempt(2)])
    ticket["cancel_requested"] = True
    assert role_requalify.suitability_findings(ticket, "WORK_CONTROLLER_REJECTED", text_of=reader(texts)) == []
    ticket["cancel_requested"], ticket["status"] = False, "cancelled"
    assert role_requalify.suitability_findings(ticket, "WORK_CONTROLLER_REJECTED", text_of=reader(texts)) == []
    # The Lead is the person's and is never flagged.
    lead = make_ticket([attempt(1, "lead", status="uncertain", timed_out=True),
                        attempt(2, "lead", status="uncertain", timed_out=True)])
    assert role_requalify.suitability_findings(lead, "", text_of=reader({})) == []


def service_with(vault, ticket, texts):
    service = WorkService(vault)
    service.get = lambda ticket_id: ticket
    service.artifacts = SimpleNamespace(get=lambda ref: {"text": texts[ref]})
    return service


def test_work_service_opens_one_ticket_per_role_and_model_with_the_evidence(vault):
    bare = json.dumps({"bases": {}, "patch": "no header"})
    ticket = make_ticket([attempt(1), attempt(2), attempt(3)])
    service = service_with(vault, ticket, {"work:r1": bare, "work:r2": bare, "work:r3": bare})
    service._flag_unsuitable_model("t1", "WORK_CONTROLLER_REJECTED: refused")
    rows = [r for r in TicketStore(vault).all() if r["class"] == "unsuitable_role_model"]
    assert len(rows) == 1 and rows[0]["scope"] == "role:clerk:" + GEMMA
    assert rows[0]["owner"] == "doctor" and rows[0]["queue"] == "tickets"
    finding = rows[0]["evidence"]["findings"][0]
    assert finding["ticket_id"] == "t1" and finding["attempt_ids"] == ["a1", "a2", "a3"]
    assert finding["failure_codes"] == ["WORK_CONTROLLER_REJECTED"] and finding["refused"] == 3
    for text in ("t1", "a1", "WORK_CONTROLLER_REJECTED"):
        assert text in rows[0]["summary"]
    # The same failure again: still one ticket, with a note.
    service._flag_unsuitable_model("t1", "WORK_CONTROLLER_REJECTED: refused again")
    rows = [r for r in TicketStore(vault).all() if r["class"] == "unsuitable_role_model"]
    assert len(rows) == 1 and any(h["event"] == "note" for h in rows[0]["history"])
    # A budget stop opens nothing, whatever the replies.
    service2 = service_with(vault, make_ticket([attempt(1, "repair", "other/m"), attempt(2, "repair", "other/m")]),
                            {"work:r1": bare, "work:r2": bare})
    service2._flag_unsuitable_model("t1", "WORK_TIME_BUDGET_EXHAUSTED")
    assert len([r for r in TicketStore(vault).all() if r["class"] == "unsuitable_role_model"]) == 1


def test_a_failure_in_flagging_never_fails_the_work(vault):
    service = WorkService(vault)
    service.get = lambda ticket_id: 1 / 0
    service._flag_unsuitable_model("t1", "WORK_CONTROLLER_REJECTED")        # returns quietly


# -- role_requalify ---------------------------------------------------------------------

def test_requalify_tries_candidates_in_order_and_stops_at_the_first_full_pass(vault, probes):
    assign_roles(vault, clerk=GEMMA, oracle=QWEN_ORACLE)
    app = FakeApp(vault, passing={V4PRO, QCODER})
    report = role_requalify.requalify(app, "repair", "ByteDance/Seed-2.0-code", 0.5)
    # The Doctor's candidates are Qwen3-Coder, then V4-Pro; the first full pass wins.
    assert [s[0] for s in app.screens] == [QCODER]
    assert report["found"] and report["proposed_model"] == QCODER
    assert len(report["evidence_runs"]) == 3 and report["rated"] == "screened"
    assert report["candidates"][0]["outcome"] == "passed"
    # The first candidate failing its probes moves on to the next.
    app2 = FakeApp(vault, passing={V4PRO})
    report2 = role_requalify.requalify(app2, "repair", "ByteDance/Seed-2.0-code", 1.0)
    assert [s[0] for s in app2.screens] == [QCODER, V4PRO]
    assert report2["proposed_model"] == V4PRO
    assert report2["candidates"][0]["outcome"] == "failed_probes"
    # ...and an L1 failure never reaches the probes.
    app3 = FakeApp(vault, passing={V4PRO}, l1_failing={QCODER})
    report3 = role_requalify.requalify(app3, "repair", "x/y", 1.0)
    assert report3["candidates"][0]["outcome"] == "failed_l1"
    assert all(model != QCODER for model, _ in app3.probed) and report3["proposed_model"] == V4PRO


def test_requalify_skips_the_failing_model_the_experimental_and_the_independence_breakers(vault, probes):
    assign_roles(vault, clerk=GEMMA, oracle=QWEN_ORACLE, repair=V4PRO)
    # Clerk: V4-Pro is the Doctor's model (the Doctor must differ from the clerk), so it is skipped.
    app = FakeApp(vault, passing={V4PRO, QCODER})
    report = role_requalify.requalify(app, "clerk", GEMMA, 0.5)
    assert report["candidates"][0] == {"model": V4PRO, "outcome": "skipped",
                                       "reason": f"{V4PRO} is the repair's model; the clerk must differ"}
    assert report["proposed_model"] == QCODER
    # The failing model is skipped by name, whatever its organisation prefix.
    app = FakeApp(vault, passing={V4PRO, QCODER})
    report = role_requalify.requalify(app, "clerk", "other-host/Qwen3-Coder-480B-A35B-Instruct-Turbo", 0.5)
    assert report["candidates"][1]["reason"] == "the failing model"
    # The Core rates it below screened for the role: skipped without a call.
    app = FakeApp(vault, passing={QCODER}, status={(QCODER, "clerk"): "experimental"})
    report = role_requalify.requalify(app, "clerk", GEMMA, 0.5)
    assert report["candidates"][1] == {"model": QCODER, "outcome": "skipped",
                                       "reason": "the Core rates it experimental for clerk"}
    assert not report["found"] and app.screens == [] and "no candidate" in report["reason"]
    # The Oracle must differ from the clerk, the Doctor and the research helper by id.
    assign_roles(vault, clerk="a/gpt-oss-120b", repair="b/Qwen3-235B-A22B-Instruct-2507",
                 research_helper="c/MiMo-V2.6-Pro")
    app = FakeApp(vault, passing={"openai/gpt-oss-120b"})
    report = role_requalify.requalify(app, "oracle", QWEN_ORACLE, 0.5)
    assert [c["outcome"] for c in report["candidates"]] == ["skipped"] * 3 and not report["found"]
    assert app.screens == []


def test_requalify_is_stopped_by_its_budget(vault, probes):
    assign_roles(vault, clerk=GEMMA, oracle=QWEN_ORACLE)
    # 0.20: the L1 screen costs 0.04, one probe 0.10; a second probe would pass 0.20 with its 0.15 reserve.
    app = FakeApp(vault, passing={QCODER, V4PRO})
    report = role_requalify.requalify(app, "repair", "x/y", 0.20)
    assert not report["found"] and len(app.probed) == 1
    assert report["candidates"][0]["outcome"] == "stopped" and "budget" in report["reason"]
    assert app.spend <= 0.20 + 0.10                                      # never a second candidate
    # Too small for even a screen.
    app = FakeApp(vault, passing={QCODER})
    report = role_requalify.requalify(app, "repair", "x/y", 0.01)
    assert not report["found"] and app.screens == [] and "budget" in report["reason"]
    # The ceiling itself is validated.
    for bad in (0, -1, 5, "much"):
        with pytest.raises(WorkError, match="WORK_BUDGET"):
            role_requalify.requalify(FakeApp(vault), "repair", "x/y", bad)


def test_requalify_never_touches_the_lead_or_an_unknown_role(vault):
    for role in ("lead", "scribe", "ocr"):
        with pytest.raises(WorkError):
            role_requalify.requalify(FakeApp(vault), role, "x/y", 0.5)


def test_a_role_that_needs_only_an_l1_screen_is_qualified_by_it(vault, probes):
    assign_roles(vault, oracle=QWEN_ORACLE)
    app = FakeApp(vault)
    report = role_requalify.requalify(app, "research_helper", "x/y", 0.5)
    assert report["proposed_model"] == GEMMA and app.probed == []
    assert report["evidence_runs"] == [report["l1_run"]]


# -- role_assign ------------------------------------------------------------------------

def passing_evidence(app, model, role="clerk"):
    return [app.qualifications.add(model, role, "L2", "pass", scenario=CONTRACT, repeat=n).id for n in (1, 2, 3)]


def test_assign_sets_the_route_and_returns_the_previous_one_for_the_compensation(vault):
    assign_roles(vault, clerk=GEMMA, oracle=QWEN_ORACLE)
    app = FakeApp(vault)
    evidence = passing_evidence(app, QCODER)
    out = role_requalify.assign(app, "clerk", QCODER, evidence)
    assert out["assigned"] and app.routed == [("clerk", {"host_id": HOST, "model": QCODER})]
    assert out["previous"]["model"] == GEMMA
    assert out["compensation"] == {"tool": "set_role_route",
                                   "arguments": {"role": "clerk", "route": {"host_id": HOST, "model": GEMMA}}}
    assert RoleRouteStore(vault).resolve("clerk").model_id == QCODER


def test_assign_refuses_evidence_that_is_not_the_models_passing_runs_for_the_role(vault):
    assign_roles(vault, clerk=GEMMA, oracle=QWEN_ORACLE)
    app = FakeApp(vault)
    mine = passing_evidence(app, QCODER)
    other_model = passing_evidence(app, V4PRO)
    other_role = passing_evidence(app, QCODER, role="repair")
    for bad in ([], other_model, other_role, [*mine[:2], other_model[0]], ["nope"]):
        with pytest.raises(WorkError, match="WORK_ASSIGN_EVIDENCE"):
            role_requalify.assign(app, "clerk", QCODER, bad)
    failed = app.qualifications.add(QCODER, "clerk", "L2", "fail", scenario=CONTRACT, repeat=1).id
    with pytest.raises(WorkError, match="did not pass"):
        role_requalify.assign(app, "clerk", QCODER, [*mine, failed])
    with pytest.raises(WorkError, match="three passing"):                  # two of three is not enough
        role_requalify.assign(app, "clerk", QCODER, mine[:2])
    assert app.routed == []
    # An L1 run is not work-role evidence for a probed role...
    l1 = app.qualifications.add(QCODER, "clerk", "L1", "pass").id
    with pytest.raises(WorkError, match="three passing"):
        role_requalify.assign(app, "clerk", QCODER, [l1])
    # ...but is for a role that needs only the screen.
    helper = app.qualifications.add(GEMMA, "research_helper", "L1", "pass").id
    assert role_requalify.assign(app, "research_helper", GEMMA, [helper])["assigned"]


def test_assign_refuses_the_lead_and_a_model_that_breaks_independence(vault):
    assign_roles(vault, clerk=GEMMA, oracle=QWEN_ORACLE)
    app = FakeApp(vault)
    evidence = passing_evidence(app, QCODER, role="lead")
    with pytest.raises(WorkError, match="WORK_ROLE_LEAD"):
        role_requalify.assign(app, "lead", QCODER, evidence)
    with pytest.raises(WorkError, match="WORK_ROLE"):
        role_requalify.assign(app, "scribe", QCODER, evidence)
    clash = passing_evidence(app, "x/" + QWEN_ORACLE.split("/")[1], role="clerk")
    with pytest.raises(WorkError, match="WORK_ASSIGN_INDEPENDENCE"):
        role_requalify.assign(app, "clerk", "x/" + QWEN_ORACLE.split("/")[1], clash)
    assert app.routed == []


def test_the_actions_are_registered_and_refuse_without_the_core(vault):
    spec = REGISTRY.get("role_assign")
    assert spec.tier == "curate" and spec.effect == "write" and spec.open_world is False
    requalify_spec = REGISTRY.get("role_requalify")
    assert requalify_spec.tier == "contribute" and requalify_spec.open_world is True
    ctx = Context(tier="curate", vault=vault, extras={"caller_kind": "person"})
    refused = REGISTRY.call("role_assign", {"role": "clerk", "model": QCODER, "evidence_runs": ["x"]}, ctx)
    assert refused["error"] == "failed" and "WORK_CORE_REQUIRED" in refused["detail"]


class BudgetProvider(OpenAICompatible):
    """Fake OpenAI-compatible provider for the shared R6 WorkService account tests."""

    def __init__(self, model, answers):
        super().__init__(model=model, name="r6-test", base_url="https://example.invalid/v1")
        self.answers, self.calls = list(answers), 0

    def chat_cancellable(self, system, messages, tools, max_tokens=4096, temperature=None, cancel=None):
        from resource_librarian.providers import Reply
        self.calls += 1
        answer = self.answers.pop(0) if self.answers else "ok"
        if isinstance(answer, BaseException):
            raise answer
        text, output_tokens, cost = answer if isinstance(answer, tuple) else (answer, 10, 0.001)
        return Reply(text=text, model=self.model,
                     usage={"input_tokens": 100, "output_tokens": output_tokens,
                            "estimated_cost_usd": cost})


def r6_budget(vault, *, usd=0.5, seconds=120, calls=15, rate=1.0, answers=None):
    from resource_librarian.model_invocation import InvocationRuntime

    provider = BudgetProvider("test/r6-model", answers or [])
    profile = SimpleNamespace(role="clerk", route_policy={}, token_budget=0, cost_budget_usd=0)
    ctx = Context(tier="contribute", vault=vault, extras={"caller_kind": "person"})
    service = WorkService(vault)
    app = SimpleNamespace(
        vault=vault, profiles={"clerk": profile, "oracle": SimpleNamespace(
            role="oracle", route_policy={}, token_budget=0, cost_budget_usd=0)},
        invocation_runtime=InvocationRuntime(), _work_service=lambda: service,
        _profile_binding_role=lambda selected: selected.role,
        _role_choice=lambda role: {"host_id": HOST, "provider": HOST, "model": provider.model},
        _route_rate_card=lambda route, selected: {"input_per_1m": rate, "output_per_1m": rate},
        _route_context_limit=lambda route, selected: 100_000)
    budget = role_requalify.R6InvocationBudget(app, ctx, usd=usd, seconds=seconds, calls=calls)
    return budget, service, provider


def invoke_budgeted(budget, provider, role="clerk", *, max_tokens=100, json_reply=False):
    from resource_librarian.model_invocation import InvocationPayload, InvocationScope, TaskContract
    payload = InvocationPayload.from_legacy("test system", [{"role": "user", "content": "test prompt"}],
                                            [], max_tokens=max_tokens, json_reply=json_reply)
    scope = InvocationScope(role=role, task=TaskContract(id="r6-budget-test", kind="qualification"))
    return budget.runtime.invoke(provider, payload, scope=scope)


def test_r6_shared_work_budget_stops_call_sixteen_before_provider(vault):
    budget, service, provider = r6_budget(vault, calls=15)
    for _ in range(15):
        invoke_budgeted(budget, provider)
    with pytest.raises(WorkError, match="WORK_PAID_CALLS_EXHAUSTED"):
        invoke_budgeted(budget, provider)
    ticket = service.get(budget.ticket_id)
    assert provider.calls == ticket["usage"]["calls"] == 15
    budget.finish(status="blocked", reason="WORK_PAID_CALLS_EXHAUSTED")


def test_parent_usd_limit_is_kept_and_stops_before_a_paid_call(vault):
    narrowed = repair._narrow_mandate({"max_usd": 0.5}, {"max_usd": 0.01})
    assert narrowed["max_usd"] == pytest.approx(0.01)
    budget, service, provider = r6_budget(vault, usd=narrowed["max_usd"], rate=1000)
    with pytest.raises(WorkError, match="WORK_BUDGET_EXHAUSTED"):
        invoke_budgeted(budget, provider, max_tokens=4096)
    assert provider.calls == service.get(budget.ticket_id)["usage"]["calls"] == 0
    budget.finish(status="blocked", reason="WORK_BUDGET_EXHAUSTED")


def test_r6_over_limit_reply_settles_actual_cost_and_next_reservation_uses_peak(vault):
    budget, service, provider = r6_budget(
        vault, calls=3, answers=[("large", 20_000, 0.02), ("ok", 10, 0.001)])
    invoke_budgeted(budget, provider, max_tokens=100)
    invoke_budgeted(budget, provider, max_tokens=100)
    attempts = service.get(budget.ticket_id)["attempts"]
    assert attempts[0]["status"] == "settled" and attempts[0]["cost_usd"] == pytest.approx(0.02)
    assert attempts[0]["output_over_limit"] is True
    assert attempts[1]["output_bound"] == 20_000
    budget.finish(status="completed")


def test_r6_uncertain_provider_call_keeps_its_reservation(vault):
    from resource_librarian.providers import ProviderError
    error = ProviderError("HTTP 503: upstream unavailable", category="provider_transient")
    error.status_code, error.retry_after = 503, 0
    budget, service, provider = r6_budget(vault, calls=1, answers=[error])
    with pytest.raises(WorkError, match="WORK_PAID_CALLS_EXHAUSTED"):
        invoke_budgeted(budget, provider)
    ticket = service.get(budget.ticket_id)
    assert provider.calls == ticket["usage"]["calls"] == 1
    assert ticket["attempts"][0]["status"] == "uncertain"
    assert ticket["usage"]["reserved_usd"] == pytest.approx(ticket["attempts"][0]["reservation_usd"])
    budget.finish(status="blocked", reason="WORK_PAID_CALLS_EXHAUSTED")


def test_r6_deadline_and_cancellation_reach_workservice_before_provider_dispatch(vault):
    from threading import Event
    from resource_librarian.providers import ProviderCancelledError

    budget, service, provider = r6_budget(vault, seconds=0.000001)
    with pytest.raises(WorkError, match="WORK_TIME_BUDGET_EXHAUSTED"):
        invoke_budgeted(budget, provider)
    assert provider.calls == service.get(budget.ticket_id)["usage"]["calls"] == 0
    budget.finish(status="blocked", reason="WORK_TIME_BUDGET_EXHAUSTED")

    budget, service, provider = r6_budget(vault)
    cancel = Event()
    cancel.set()
    budget.ctx.extras["cancel"] = cancel
    with pytest.raises(ProviderCancelledError):
        invoke_budgeted(budget, provider)
    ticket = service.get(budget.ticket_id)
    assert provider.calls == 0 and ticket["usage"]["calls"] == 1
    assert ticket["attempts"][0]["status"] == "settled" and ticket["attempts"][0]["cost_usd"] == 0
    budget.finish(status="blocked", reason="WORK_CANCELLED")


def test_r6_json_fallback_and_oracle_checks_share_the_same_call_total(vault):
    from resource_librarian.providers import ProviderError
    from resource_librarian.reply_format import reply_format_for, send_with_format
    rejected = ProviderError("HTTP 400: response_format is not supported")
    budget, service, provider = r6_budget(vault, calls=4, answers=[rejected, "ok", "oracle pre", "oracle post"])
    reply, fell_back = send_with_format(
        reply_format_for("oracle", {}, vault.config()), "oracle", provider.model,
        lambda json_mode: invoke_budgeted(budget, provider, "oracle", json_reply=json_mode))
    assert reply.text == "ok" and fell_back is True
    invoke_budgeted(budget, provider, "oracle")
    invoke_budgeted(budget, provider, "oracle")
    ticket = service.get(budget.ticket_id)
    assert provider.calls == ticket["usage"]["calls"] == 4
    assert ticket["attempts"][0]["status"] == "settled" and ticket["attempts"][0]["cost_usd"] == 0
    assert all(attempt["role"] == "oracle" for attempt in ticket["attempts"])
    budget.finish(status="completed")


# -- R6 under the repair loop -------------------------------------------------------------

def approve(vault, ticket):
    remedy = repair.match_remedy(ticket)
    manifest = repair.assess_blast_radius(vault, remedy)["manifest"]
    scope = f"remedy:{remedy['id']}:{ticket['id']}:{manifest['digest']}"
    checkpoints = CheckpointStore(vault)
    cp = checkpoints.ensure("operation_recovery", scope,
                            evidence={"ticket_id": ticket["id"], "remedy_id": remedy["id"],
                                      "workflow": remedy["workflow"], "manifest_digest": manifest["digest"],
                                      "changes": manifest["rollup"]["changes"]},
                            choices=["approve", "decline"], requester="doctor")
    checkpoints.resolve(cp["id"], "approve")


def agent(vault, app):
    return Context(tier="contribute", vault=vault, extras={"role_app": app})


def format_ticket(vault, role="clerk", model=GEMMA):
    return TicketStore(vault).ensure(
        "unsuitable_role_model", f"role:{role}:{model}",
        summary=f"{role} on {model}: 12 replies refused for format",
        evidence={"findings": [{"role": role, "model": model, "pattern": "format", "ticket_id": "t1",
                                "attempt_ids": ["a1", "a2"], "failure_codes": ["WORK_CONTROLLER_REJECTED"]}]},
        opened_by="work-core")


class RecordingOracle:
    def __init__(self, post_verdict="pass"):
        self.calls, self.post_verdict = [], post_verdict

    def __call__(self, payload):
        self.calls.append(payload)
        assert payload["oracle_model"] != payload["worker_model"]          # a SEPARATE Oracle route
        verdict = "pass" if payload["tier_a"]["ok"] else "fail"
        if payload["phase"] == "post" and self.post_verdict == "fail":
            verdict = "fail"
        return {"verdict": verdict, "reason": f"{payload['phase']}: {payload['tier_a']['missed']}",
                "model": payload["oracle_model"]}


def test_r6_waits_for_the_owner_then_swaps_the_model_and_closes_on_a_passing_recheck(vault, probes):
    assign_roles(vault, clerk=GEMMA, repair=V4PRO, oracle=QWEN_ORACLE)
    app = FakeApp(vault, passing={QCODER})
    ticket = format_ticket(vault)
    ctx = agent(vault, app)
    hold = repair.run_ticket_repair(ctx, ticket["id"], oracle_judge=RecordingOracle())
    assert hold["status"] == "awaiting_owner_approval" and app.routed == []       # nothing runs unapproved
    approve(vault, ticket)
    oracle = RecordingOracle()
    out = repair.run_ticket_repair(ctx, ticket["id"], oracle_judge=oracle)
    assert out["status"] == "repaired_and_closed", out
    assert [c["phase"] for c in oracle.calls] == ["pre", "post"]
    assert out["pre_check"]["ok"] and out["post_check"]["ok"]
    assert out["post_check"]["tier_a"]["missed"] == []
    assert RoleRouteStore(vault).resolve("clerk").model_id == QCODER             # V4-Pro skipped: the Doctor's
    assert RoleRouteStore(vault).resolve("repair").model_id == V4PRO
    assert independence(vault, "repair", "oracle")["status"] == "independent"
    closed = TicketStore(vault).get(ticket["id"])
    assert closed["status"] == "closed" and closed["history"][-1]["by"] == "oracle"
    assert app.routed == [("clerk", {"host_id": HOST, "model": QCODER})]
    assert out["repair"]["remedy_id"] == "R6" and out["repair"]["changes"] == ["config"]


def test_r6_with_no_candidate_that_passes_fails_the_recheck_and_escalates_to_the_owner(vault, probes):
    assign_roles(vault, clerk=GEMMA, repair=V4PRO, oracle=QWEN_ORACLE)
    app = FakeApp(vault, passing=set())
    ticket = format_ticket(vault)
    approve(vault, ticket)
    out = repair.run_ticket_repair(agent(vault, app), ticket["id"], oracle_judge=RecordingOracle())
    assert out["status"] == "recheck_failed" and out["ticket_status"] == "open", out
    assert "the clerk still resolves to the failing model" in out["post_check"]["tier_a"]["missed"]
    assert out["auto_rollback"] is False and "set_role_route" in out["compensation"]
    assert out["escalation_ticket"]["class"] == "recheck_failed" and out["escalation_ticket"]["owner"] == "owner"
    assert RoleRouteStore(vault).resolve("clerk").model_id == GEMMA and app.routed == []
    assert TicketStore(vault).get(ticket["id"])["status"] == "open"


def test_r6_failed_oracle_recheck_keeps_the_ticket_open_without_changing_the_route(vault, probes):
    assign_roles(vault, clerk=GEMMA, repair=V4PRO, oracle=QWEN_ORACLE)
    app = FakeApp(vault, passing={QCODER})
    ticket = format_ticket(vault)
    approve(vault, ticket)
    out = repair.run_ticket_repair(agent(vault, app), ticket["id"], oracle_judge=RecordingOracle("fail"))
    assert out["status"] == "recheck_failed" and out["ticket_status"] == "open"
    assert out["post_check"]["tier_a"]["ok"] is True and out["post_check"]["tier_b"]["verdict"] == "fail"
    assert app.routed == [] and RoleRouteStore(vault).resolve("clerk").model_id == GEMMA
    assert out["escalation_ticket"]["class"] == "recheck_failed"


def test_r6_repair_does_not_run_when_the_oracle_cannot_confirm_the_failure(vault, probes):
    assign_roles(vault, clerk=GEMMA, repair=V4PRO, oracle=QWEN_ORACLE)
    app = FakeApp(vault, passing={QCODER})
    ticket = TicketStore(vault).ensure("unsuitable_role_model", "role:clerk:" + GEMMA, evidence={})
    approve(vault, ticket)
    out = repair.run_ticket_repair(agent(vault, app), ticket["id"], oracle_judge=RecordingOracle())
    assert out["status"] == "defect_not_confirmed" and out["ticket_status"] == "open"
    assert app.screens == [] and app.routed == []


def test_r6_needs_a_separate_oracle_route(vault, probes):
    assign_roles(vault, clerk=GEMMA, repair="zai-org/GLM-5.3", oracle="other-host/glm-5.3")
    app = FakeApp(vault, passing={QCODER})
    ticket = format_ticket(vault)
    approve(vault, ticket)
    out = repair.run_ticket_repair(agent(vault, app), ticket["id"], oracle_judge=RecordingOracle())
    assert out["status"] == "oracle_unavailable" and app.routed == []
    assert out["escalation_ticket"]["class"] == "oracle_unavailable"


def test_r6_never_swaps_the_lead_through_a_lead_scoped_ticket(vault, probes):
    assign_roles(vault, repair=V4PRO, oracle=QWEN_ORACLE)
    app = FakeApp(vault, passing={QCODER})
    ticket = TicketStore(vault).ensure("unsuitable_role_model", "role:lead:" + GEMMA, evidence={
        "findings": [{"pattern": "timeout", "attempt_ids": ["a1"]}]})
    approve(vault, ticket)
    out = repair.run_ticket_repair(agent(vault, app), ticket["id"], oracle_judge=RecordingOracle())
    assert out["status"] in {"critical_error", "defect_not_confirmed"} and app.routed == []


def test_r6_commission_authority_is_resolved_through_the_commission_store(vault, probes, monkeypatch):
    """The commission path needs no note: the folder is the library's root, the inputs carry the role."""
    assign_roles(vault, clerk=GEMMA, repair=V4PRO, oracle=QWEN_ORACLE)
    seen = {}

    class Store:
        def __init__(self, v):
            pass

        def authorize(self, ctx, **kwargs):
            seen.update(kwargs)
            return {"manifest_digest": "d", "commission_ref": "c1", "steps_used": 0}

    import resource_librarian.commissions as commissions
    monkeypatch.setattr(commissions, "CommissionStore", Store)
    monkeypatch.setattr(commissions, "process_manifest_digest", lambda ctx, name: "d")
    ticket = format_ticket(vault)
    remedy = repair.match_remedy(ticket)
    manifest = repair.assess_blast_radius(vault, remedy)["manifest"]
    ctx = Context(tier="contribute", vault=vault, extras={"commission_id": "c1"})
    auth = repair.resolve_authority(vault, ctx, ticket, remedy, manifest, note_name=ticket["scope"], note_path=None,
                                    workflow_inputs={"budget_usd": 0.5, "role": "clerk", "failing_model": GEMMA},
                                    folder_root=str(vault.root))
    assert auth["authorized"] and auth["mode"] == "commission"
    assert seen["process"] == "requalify-role" and seen["folder_root"] == str(vault.root)


def test_r6_commissioned_repair_uses_real_ticket_commission_and_usage_stores(vault, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from resource_librarian.commissions import CommissionStore, process_manifest_digest, process_tool_closure
    from resource_librarian.model_invocation import (InvocationPayload, InvocationRuntime, InvocationScope,
                                                       TaskContract)
    from resource_librarian.loop import ProviderEndpoint
    from resource_librarian.session import SessionStore
    from resource_librarian.usage_log import UsageLog

    assign_roles(vault, clerk=GEMMA, repair=V4PRO, oracle=QWEN_ORACLE)
    app = FakeApp(vault, passing={QCODER})
    usage = UsageLog(vault)
    app.usage_log = usage
    app.invocation_runtime = InvocationRuntime(trace_sink=usage.record)
    app._work_service = lambda: WorkService(vault)
    app.profiles = {role: SimpleNamespace(role=role, route_policy={}, token_budget=0, cost_budget_usd=0)
                    for role in ("clerk", "repair", "oracle")}
    app.providers = {}
    app._profile_binding_role = lambda profile: profile.role
    app._role_choice = lambda role: {
        "host_id": HOST, "provider": HOST,
        "model": {"clerk": GEMMA, "repair": V4PRO, "oracle": QWEN_ORACLE}[role],
    }
    app._provider_for = lambda route: app.providers[route["model"]]
    app._route_rate_card = lambda route, profile: {"input_per_1m": 1.0, "output_per_1m": 1.0}
    app._route_context_limit = lambda route, profile: 100_000

    observed_clerk_route_at_oracle_call = []

    class OracleProvider(BudgetProvider):
        def chat_cancellable(self, *args, **kwargs):
            reply = super().chat_cancellable(*args, **kwargs)
            observed_clerk_route_at_oracle_call.append(RoleRouteStore(vault).resolve("clerk").model_id)
            return reply

    oracle_provider = OracleProvider(QWEN_ORACLE, [
        json.dumps({"verdict": "pass", "reason": "ticket evidence confirms the failure"}),
        json.dumps({"verdict": "pass", "reason": "candidate evidence passes"}),
    ])
    app.providers[QWEN_ORACLE] = oracle_provider
    for model in (V4PRO, QCODER):
        app.providers[model] = BudgetProvider(model, [])

    def run_qualification(host_id, model, role, level="L0", **kwargs):
        if level == "L0":
            return {"run": {"id": "l0", "outcome": "pass"}}
        runtime = kwargs["invocation_runtime"]
        for repeat in range(2):
            payload = InvocationPayload.from_legacy(
                "bounded fake L1", [{"role": "user", "content": f"screen {model} {repeat}"}], [],
                max_tokens=100)
            runtime.invoke(app.providers[model], payload,
                           scope=InvocationScope(role=role, task=TaskContract(
                               id="r6-commission-l1", kind="qualification")))
        run = app.qualifications.add(model, role, "L1", "pass")
        app.qualifications.status[(model, role)] = "screened"
        app.screens.append((model, role))
        return {"run": {"id": run.id, "outcome": "pass"}}

    app.run_qualification = run_qualification

    def budgeted_probe(target_app, role, model, repeat, *, host_id=HOST, effort="", invocation_runtime=None):
        payload = InvocationPayload.from_legacy(
            "bounded fake L2", [{"role": "user", "content": f"probe {model} {repeat}"}], [], max_tokens=100)
        invocation_runtime.invoke(target_app.providers[model], payload,
                                  scope=InvocationScope(role=role, task=TaskContract(
                                      id=f"r6-commission-l2-{repeat}", kind="qualification",
                                      interaction="qualification_probe")))
        passed = model == QCODER
        run = target_app.qualifications.add(model, role, "L2", "pass" if passed else "fail",
                                            scenario=CONTRACT, repeat=repeat)
        target_app.probed.append((model, repeat))
        if not passed:
            target_app.qualifications.status[(model, role)] = "experimental"
        return {"passed": passed, "evidence_run": run.id, "response": "bounded fake evidence"}

    monkeypatch.setattr(work_qualification, "run_probe", budgeted_probe)

    ticket = format_ticket(vault)
    remedy = repair.match_remedy(ticket)
    manifest = repair.assess_blast_radius(vault, remedy)["manifest"]
    authorized_tiers = []
    original_remedy_context = repair._remedy_context

    def record_authorized_tier(ctx, process_manifest, *, authorized_tier=""):
        result = original_remedy_context(ctx, process_manifest, authorized_tier=authorized_tier)
        authorized_tiers.append((authorized_tier, result.tier))
        return result

    monkeypatch.setattr(repair, "_remedy_context", record_authorized_tier)
    workflow_inputs = {**remedy["workflow_inputs"], "role": "clerk", "failing_model": GEMMA}
    pinned_inputs = {"workflow_inputs": workflow_inputs, "ticket_id": ticket["id"], "note": ticket["scope"]}
    person = Context(tier="curate", vault=vault, extras={"caller_kind": "person"})
    commission = CommissionStore(vault).create(
        person, process="requalify-role", inputs=pinned_inputs, permitted_decisions=["repair_ticket"],
        allowed_tools=sorted(set([*process_tool_closure(manifest), "repair_ticket"])),
        expires_at=(datetime.now(timezone.utc) + timedelta(days=1)).isoformat(), step_budget=40,
        spend_ceiling_usd=0.5, caller_kind="agent-api", folder_root=str(vault.root),
        manifest_digest=process_manifest_digest(person, "requalify-role"))
    assert commission["manifest_digest"] == process_manifest_digest(person, "requalify-role")

    session = SessionStore(vault).new("explore").id
    run_ctx = Context(tier="contribute", vault=vault, session=session,
                      extras={"caller_kind": "agent-api", "commission_id": commission["commission_id"],
                              "role_app": app,
                              "oracle": ProviderEndpoint(oracle_provider, role="oracle")})
    out = repair.run_ticket_repair(run_ctx, ticket["id"])
    if out["status"] == "critical_error":
        critical = TicketStore(vault).get(out["critical_ticket"]["id"])
        failure = (critical.get("summary"), critical.get("evidence"))
    else:
        failure = out
    assert out["status"] == "repaired_and_closed", failure
    assert authorized_tiers == [("curate", "curate")]
    assert TicketStore(vault).get(ticket["id"])["status"] == "closed"
    assert RoleRouteStore(vault).resolve("clerk").model_id == QCODER
    assert out["repair"]["assignment"]["assigned"] is True
    assert out["post_check"]["tier_a"]["ok"] is True
    assert observed_clerk_route_at_oracle_call == [GEMMA, GEMMA]
    stored_commission = CommissionStore(vault).list()[0]
    assert stored_commission["manifest_digest"] == process_manifest_digest(person, "requalify-role")
    assert stored_commission["spent_usd"] > 0
    assert app.probed == [(QCODER, 1), (QCODER, 2), (QCODER, 3)]
    usage_files = list(usage.folder().glob("usage-*.jsonl"))
    assert sum(len(path.read_text(encoding="utf-8").splitlines()) for path in usage_files) == 7
    assert oracle_provider.calls + app.providers[V4PRO].calls + app.providers[QCODER].calls == 7


@pytest.mark.parametrize("refusal", ["manifest", "revoked", "expired"])
def test_r6_commission_refusal_happens_before_any_provider_call(vault, refusal, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from resource_librarian.commissions import CommissionStore, process_manifest_digest, process_tool_closure

    raised_tiers = []
    original_remedy_context = repair._remedy_context

    def record_authorized_tier(ctx, process_manifest, *, authorized_tier=""):
        raised_tiers.append(authorized_tier)
        return original_remedy_context(ctx, process_manifest, authorized_tier=authorized_tier)

    monkeypatch.setattr(repair, "_remedy_context", record_authorized_tier)
    assign_roles(vault, clerk=GEMMA, repair=V4PRO, oracle=QWEN_ORACLE)
    app = FakeApp(vault, passing={QCODER})
    ticket = format_ticket(vault)
    remedy = repair.match_remedy(ticket)
    manifest = repair.assess_blast_radius(vault, remedy)["manifest"]
    workflow_inputs = {**remedy["workflow_inputs"], "role": "clerk", "failing_model": GEMMA}
    pinned_inputs = {"workflow_inputs": workflow_inputs, "ticket_id": ticket["id"], "note": ticket["scope"]}
    session = "r6-commission-refusal"
    person = Context(tier="curate", vault=vault, session=session, extras={"caller_kind": "person"})
    digest = process_manifest_digest(person, "requalify-role")
    commission = CommissionStore(vault).create(
        person, process="requalify-role", inputs=pinned_inputs, permitted_decisions=["repair_ticket"],
        allowed_tools=sorted(set([*process_tool_closure(manifest), "repair_ticket"])),
        expires_at=(datetime.now(timezone.utc) + timedelta(days=1)).isoformat(), step_budget=40,
        spend_ceiling_usd=0.5, caller_kind="agent-api", folder_root=str(vault.root),
        manifest_digest=("stale-manifest" if refusal == "manifest" else digest))
    store = CommissionStore(vault)
    if refusal == "revoked":
        store.revoke(person, commission["commission_id"], reason="test refusal")
    elif refusal == "expired":
        state = store._load()
        row = store._row(state, commission["commission_id"])
        row["expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        store._save(state)

    class NoCallProvider(BudgetProvider):
        def chat_cancellable(self, *args, **kwargs):
            raise AssertionError("a refused commission dispatched a provider call")

    oracle = NoCallProvider(QWEN_ORACLE, [])
    from resource_librarian.loop import ProviderEndpoint

    ctx = Context(tier="contribute", vault=vault, session=session,
                  extras={"caller_kind": "agent-api", "commission_id": commission["commission_id"],
                          "role_app": app,
                          "oracle": ProviderEndpoint(oracle, role="oracle")})
    out = repair.run_ticket_repair(ctx, ticket["id"])
    assert out["status"] == "commission_refused" and out["ticket_status"] == "open", out
    assert oracle.calls == 0 and app.routed == []
    assert raised_tiers == []
    assert RoleRouteStore(vault).resolve("clerk").model_id == GEMMA


# -- the probes in the Core -------------------------------------------------------------

def test_run_probe_asks_in_the_works_format_and_records_an_l2_contract_run(vault, monkeypatch):
    from resource_librarian.work_qualification import run_probe
    reply = json.dumps({"accepted": False, "supported": ["C1", "C4"], "unsupported": ["C2", "C3"],
                        "omitted_sources": ["S6"]})
    sent, recorded = [], []

    class FakeProvider:
        model = "m/x"
        timeout = 45.0

    class Runtime:
        def invoke(self, provider, payload, scope=None, cancel=None):
            sent.append((provider, payload, scope))
            return SimpleNamespace(text=reply, effective_request={"structured_output": True}, usage={},
                                   model="m/x")

    class Store:
        def record(self, **kwargs):
            recorded.append(kwargs)
            return SimpleNamespace(id="run1")

    fake_provider = FakeProvider()
    monkeypatch.setattr(type(vault), "config", lambda _self: {
        "timeouts": {"oracle": 240}, "structured_output": {"oracle": "preferred"}})
    app = SimpleNamespace(vault=vault,
                          invocation_runtime=Runtime(), qualifications=Store(),
                          _provider_for=lambda route: fake_provider,
                          _qualification_fingerprints=lambda host, model, role: {"compatibility": "c", "behavior": "b"})
    measured = run_probe(app, "oracle", "m/x", 2, effort="")
    assert measured["passed"] and measured["evidence_run"] == "run1" and measured["repeat"] == 2
    provider, payload, scope = sent[0]
    assert provider.timeout == 240.0
    assert fake_provider.timeout == 45.0                   # the configured provider is not mutated
    assert measured["effective_request"]["timeout_seconds"] == 240.0
    assert measured["effective_request"]["role_timeout_seconds"] == 240.0
    assert payload.json_reply is True                          # [structured_output] oracle = preferred
    assert scope.role == "oracle" and scope.task.interaction == "qualification_probe"
    row = recorded[0]
    assert (row["level"], row["scenario"], row["outcome"]) == ("L2", CONTRACT, "pass")
    assert row["probe_validation"]["configured_effort"] == "" and row["probe_validation"]["repeat"] == 2


def test_run_work_probes_needs_all_three_and_says_why_it_failed(vault):
    app = SimpleNamespace(vault=vault)
    calls = []

    def probe(app, role, model, repeat, *, host_id, effort):
        calls.append(repeat)
        return {"passed": repeat != 2, "evidence_run": f"r{repeat}", "response": "not json",
                "diagnosis": {"kind": "format"}}

    out = work_qualification.run_work_probes(app, "oracle", "m/x", probe=probe)
    # It stops at the first failure: one recorded failed run already makes the Core rate the route experimental.
    assert calls == [1, 2] and not out["passed"] and out["diagnosis"] == "format"
    assert out["passing_runs"] == ["r1"] and out["runs"] == ["r1", "r2"]
    allpass = work_qualification.run_work_probes(app, "oracle", "m/x", probe=lambda *a, **k: {
        "passed": True, "evidence_run": "r" + str(a[3])})
    assert allpass["passed"] and allpass["passing_runs"] == ["r1", "r2", "r3"] and allpass["diagnosis"] == ""
    stopped = work_qualification.run_work_probes(app, "oracle", "m/x", probe=lambda *a, **k: {
        "passed": True, "evidence_run": "r"}, stop=lambda: "budget" if len(calls) >= 0 else "")
    assert not stopped["passed"] and stopped["stopped"] == "budget" and stopped["probes"] == []


def test_format_failure_names_what_a_patch_lacks():
    ok = role_requalify.format_failure
    assert ok("clerk", GOOD_PATCH, patch=True) == ""
    assert "not one JSON object" in ok("clerk", "here is a diff", patch=True)
    assert "exactly bases and patch" in ok("clerk", json.dumps({"patch": "x"}), patch=True)
    assert "no diff --git header" in ok("clerk", json.dumps({"bases": {}, "patch": "@@ -1 +1 @@\n-a\n+b\n"}), patch=True)
    assert "base hash" in ok("clerk", json.dumps({"bases": {}, "patch": json.loads(GOOD_PATCH)["patch"]}), patch=True)
    assert ok("research_helper", json.dumps({"findings": []}), patch=False) == ""
