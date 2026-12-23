"""Adapter and harness fixes from the 2026-12-04 demo diagnosis (H2-H5)."""
from __future__ import annotations

import json

import pytest

from resource_librarian import hosts as hosts_module
from resource_librarian.hosts import EvaluationRun, latency_near_timeout, validate_l1_continuation
from resource_librarian.model_invocation import (LEGACY_PROVIDER_CHAT, LegacyProviderAdapter,
                                                 InvocationRuntime)
from resource_librarian.providers import (OpenAICompatible, Provider, Reply, ToolCall, provider_timeout,
                                          role_timeout_for, with_timeout)
from resource_librarian.vault import DEFAULT_CONFIG
from resource_librarian.work_ledger import WorkError
from test_work_service import Worker, configured, spec
from test_model_dialect import _make_plan, _payload
from conftest import l1_probe_answer
from test_app import served  # noqa: F401  (fixture)


# ----------------------------------------------------------------------------------- H2

def test_role_timeout_defaults_to_nothing_and_is_validated():
    assert DEFAULT_CONFIG["timeouts"] == {}
    assert role_timeout_for({}, "repair") is None
    assert role_timeout_for({"timeouts": {"repair": 240}}, "repair") == 240.0
    assert role_timeout_for({"timeouts": {"repair": 240}}, "oracle") is None
    assert role_timeout_for({"timeouts": {"repair": 99999}}, "repair") == 3600.0
    with pytest.raises(ValueError):
        role_timeout_for({"timeouts": {"repair": 0}}, "repair")
    with pytest.raises(ValueError):
        role_timeout_for({"timeouts": {"repair": "soon"}}, "repair")


def test_timeout_precedence_role_then_host_then_120():
    plain = OpenAICompatible(model="m", name="n", base_url="https://example.invalid/v1")
    assert provider_timeout(plain) == 120.0                      # the default
    host = OpenAICompatible(model="m", name="n", base_url="https://example.invalid/v1", timeout=45)
    assert provider_timeout(host) == 45.0                        # the host's
    role = with_timeout(host, 240)
    assert provider_timeout(role) == 240.0 and provider_timeout(host) == 45.0   # the role's; no shared mutation

    class Facade(Provider):                                      # a host's LimitedProvider-shaped wrapper
        def __init__(self, inner):
            self.provider, self.model, self.name = inner, inner.model, inner.name
    wrapped = with_timeout(Facade(host), 300)
    assert provider_timeout(wrapped) == 300.0 and provider_timeout(host) == 45.0


def test_attempt_records_the_effective_timeout_and_the_ticket_deadline_bounds_it(vault):
    service, ctx, workers = configured(vault, ["one", "two"])
    ticket = service.create(ctx, spec(), "new")
    service.call(ticket["id"], ctx, "research_helper", "system", "q", planning=True)
    first = service.get(ticket["id"])["attempts"][0]["effective_request"]
    assert first["role_timeout_seconds"] == 120.0
    assert first["timeout_seconds"] <= 60.0 and first["timeout_bounded_by_ticket"] is True   # 60 s ticket budget
    assert first["timeout_seconds"] > 59.0
    # With nearly all the ticket's time spent, the call's bound is what remains, not the role's figure.
    service._record(ticket["id"], usage={"spent_usd": 0.0, "reserved_usd": 0.0, "calls": 0, "active_seconds": 55})
    service.call(ticket["id"], ctx, "research_helper", "system", "q2", planning=True)
    second = service.get(ticket["id"])["attempts"][-1]["effective_request"]
    assert 0 < second["timeout_seconds"] <= 5.0


def test_a_route_timeout_longer_than_the_ticket_is_recorded_as_the_role_figure(vault):
    service, ctx, workers = configured(vault, ["done"])
    inner = ctx.extras["work_route"]
    ctx.extras["work_route"] = lambda role, context: {**inner(role, context), "timeout_seconds": 600.0}
    ticket = service.create(ctx, spec(), "new")
    service.call(ticket["id"], ctx, "research_helper", "system", "q", planning=True)
    effective = service.get(ticket["id"])["attempts"][0]["effective_request"]
    assert effective["role_timeout_seconds"] == 600.0
    assert effective["timeout_seconds"] <= 60.0            # never past the ticket's remaining time


def run(duration_ms, outcome="pass", level="L1"):
    return EvaluationRun(id="r", host_id="h", model_id="m", role="repair", level=level, outcome=outcome,
                         compatibility_fingerprint="c", behavior_fingerprint="b", at="2026-12-04T00:00:00+00:00",
                         duration_ms=duration_ms)


def test_latency_near_timeout_is_raised_from_recorded_runs():
    seed_like = [run(87_000), run(88_000), run(90_000)]
    warning = latency_near_timeout(seed_like, 120)
    assert warning["code"] == "latency_near_timeout"
    assert warning["median_seconds"] == 88.0 and warning["timeout_seconds"] == 120.0 and warning["runs"] == 3
    assert latency_near_timeout(seed_like, 240) is None            # half of 240 is 120: comfortable
    assert latency_near_timeout([run(5_000), run(6_000)], 120) is None
    assert latency_near_timeout([run(0)], 120) is None              # untimed (deterministic) runs say nothing
    assert latency_near_timeout([], 120) is None


def test_set_role_route_warns_and_does_not_block(served, monkeypatch):
    app, _, _ = served
    monkeypatch.setattr(app.qualifications, "runs_for",
                        lambda host_id, model_id, role: [run(80_000), run(95_000), run(100_000)])
    result = app.set_role_route("oracle", {"host_id": "preset-deepinfra", "model": "m1"})
    assert result["route"]["model"] == "m1"                          # the assignment went through
    assert [w["code"] for w in result["warnings"]] == ["latency_near_timeout"]
    assert result["warnings"][0]["role"] == "oracle" and result["warnings"][0]["median_seconds"] == 95.0
    monkeypatch.setattr(app.qualifications, "runs_for", lambda host_id, model_id, role: [run(5_000)])
    assert app.set_role_route("oracle", {"host_id": "preset-deepinfra", "model": "m1"})["warnings"] == []


# ----------------------------------------------------------------------------------- H3

class OverrunWorker(Worker):
    """Emits more output than the max_tokens it was sent, as DeepInfra let Seed-2.0-code do."""

    def __init__(self, model, answers, emitted):
        super().__init__(model, answers)
        self.emitted = emitted

    def chat_cancellable(self, system, messages, tools, max_tokens=4096, temperature=None, cancel=None):
        reply = super().chat_cancellable(system, messages, tools, max_tokens=max_tokens, cancel=cancel)
        reply.usage = {"input_tokens": 100, "output_tokens": self.emitted, "estimated_cost_usd": 0.0123}
        return reply


def overrun_service(vault, emitted, answers=("one", "two")):
    service, ctx, workers = configured(vault)
    worker = OverrunWorker("worker-test", list(answers), emitted)
    workers["research_helper"] = worker
    return service, ctx, worker


def test_output_over_the_sent_limit_records_a_note_and_the_route_peak(vault):
    service, ctx, worker = overrun_service(vault, emitted=9714)
    ticket = service.create(ctx, spec(), "new")
    assert service.call(ticket["id"], ctx, "research_helper", "system", "q", planning=True) == "one"
    attempt = service.get(ticket["id"])["attempts"][0]
    over = next(e for e in _events(service, ticket["id"]) if e.get("type") == "provider_output_over_limit")
    assert over["role"] == "research_helper" and over["model"] == "worker-test"
    assert over["sent_max_tokens"] == 1024 + 0 and over["observed_output_tokens"] == 9714
    assert over["cost_usd"] == 0.0123 and over["reservation_usd"] == pytest.approx(attempt["reservation_usd"], abs=1e-6)
    peaks = json.loads((vault.librarian / "work" / "route-output-peaks.json").read_text(encoding="utf-8"))
    assert peaks["peaks"]["test|worker-test"]["output_tokens"] == 9714


def _events(service, ticket_id):
    return [e for row in service.ledger.events(ticket_id, limit=1000)["events"] for e in row["events"]]


def test_the_next_reservation_is_priced_at_the_remembered_peak_and_spend_stays_actual(vault):
    service, ctx, worker = overrun_service(vault, emitted=9714)
    ticket = service.create(ctx, spec(), "new")
    service.call(ticket["id"], ctx, "research_helper", "system", "q", planning=True)
    service.call(ticket["id"], ctx, "research_helper", "system", "q2", planning=True)
    first, second = service.get(ticket["id"])["attempts"]
    assert first["output_bound"] == 1024
    assert second["output_bound"] == 9714                           # the peak this route really emitted
    assert second["reservation_usd"] > first["reservation_usd"]
    t = service.get(ticket["id"])
    assert t["usage"]["spent_usd"] == pytest.approx(0.0246)         # actual cost, twice; not the reservation
    assert t["usage"]["reserved_usd"] == pytest.approx(0)
    assert second["cost_usd"] == 0.0123


def test_a_lower_figure_never_replaces_the_peak_and_normal_output_makes_no_note(vault):
    service, ctx, worker = overrun_service(vault, emitted=100)
    ticket = service.create(ctx, spec(), "new")
    service.call(ticket["id"], ctx, "research_helper", "system", "q", planning=True)
    assert not (vault.librarian / "work" / "route-output-peaks.json").exists()
    assert not [e for e in _events(service, ticket["id"]) if e.get("type") == "provider_output_over_limit"]
    service._remember_peak("test|worker-test", 5000)
    service._remember_peak("test|worker-test", 3000)
    assert service._route_peak("test|worker-test") == 5000


def test_commission_spend_is_charged_at_the_real_settled_cost(vault):
    """The settle path charges `actual`, whatever the reservation was (unchanged by the peak)."""
    service, ctx, worker = overrun_service(vault, emitted=9714)
    ticket = service.create(ctx, spec(), "new")
    service.call(ticket["id"], ctx, "research_helper", "system", "q", planning=True)
    assert service.get(ticket["id"])["usage"]["spent_usd"] == pytest.approx(0.0123)


# ----------------------------------------------------------------------------------- H4

class Capture(Provider):
    name = model = "m"

    def __init__(self):
        self.seen = []

    def chat(self, system, messages, tools, max_tokens=4096, temperature=None):
        self.seen.append(messages)
        return Reply(text="ok", model="m")


def sent_flag(dialect):
    adapter = LegacyProviderAdapter(LEGACY_PROVIDER_CHAT)
    plan = _make_plan(dialect=dialect, adapter_id=LEGACY_PROVIDER_CHAT.id,
                      adapter_version=LEGACY_PROVIDER_CHAT.version, adapter_abi=LEGACY_PROVIDER_CHAT.abi_version)
    reply, result = adapter.invoke(plan, _payload(), Capture())
    return reply.effective_request["reasoning_content_sent"], result.effective_request["reasoning_content_sent"]


def test_never_replay_gives_replayed_false_even_when_reasoning_was_returned():
    sent = sent_flag((("reasoning_replay", "never_replay"),))
    assert sent == (False, False)
    first = Reply(tool_calls=[ToolCall("c1", "librarian_probe", {"ok": True})], model="m", reasoning_content="deep")
    final = Reply(text=hosts_module.CONTINUATION_TOKEN, model="m")
    result = validate_l1_continuation(first, final, "m", reasoning_sent=sent[0])
    assert result["reasoning_content_returned"] is True            # what the model returned, unchanged
    assert result["reasoning_replayed"] is False                   # what was sent: nothing


def test_a_replaying_route_gives_replayed_true():
    sent = sent_flag((("reasoning_replay", "replay_on_tool_turn"),))
    assert sent == (True, True)
    assert sent_flag(()) == (True, True)                           # provider default replays
    first = Reply(tool_calls=[ToolCall("c1", "librarian_probe", {"ok": True})], model="m", reasoning_content="deep")
    final = Reply(text=hosts_module.CONTINUATION_TOKEN, model="m")
    assert validate_l1_continuation(first, final, "m", reasoning_sent=True)["reasoning_replayed"] is True


def test_unreported_replay_is_unknown_not_a_guess():
    first = Reply(tool_calls=[ToolCall("c1", "librarian_probe", {"ok": True})], model="m", reasoning_content="deep")
    final = Reply(text=hosts_module.CONTINUATION_TOKEN, model="m")
    assert validate_l1_continuation(first, final, "m")["reasoning_replayed"] is None


# ----------------------------------------------------------------------------------- H5

class Budgets(Provider):
    name = model = "m1"

    def __init__(self):
        self.script = l1_probe_answer("m1")
        self.max_tokens = []

    def chat(self, system, messages, tools, max_tokens=4096, temperature=None):
        self.max_tokens.append(max_tokens)
        return self.script(system, messages, tools)


def test_l1_gives_a_thinking_model_room_to_reason(served, monkeypatch):
    app, _, _ = served
    provider = Budgets()
    monkeypatch.setattr(app, "_configured_provider", lambda _choice: provider)
    result = app.run_qualification("preset-deepinfra", "m1", "lead", "L1", True)
    assert result["run"]["outcome"] == "pass"
    sent = result["run"]["probe_validation"]["continuation"]["reasoning_replayed"]
    assert sent is False                                           # no reasoning returned, none sent
    # The tool step and the answer step (any dialect reserve is added on top by the runtime).
    assert provider.max_tokens[0] >= 512 and provider.max_tokens[1] >= 1024
    from resource_librarian import app as app_module
    assert (app_module.L1_TOOL_STEP_TOKENS, app_module.L1_ANSWER_STEP_TOKENS) == (512, 1024)
