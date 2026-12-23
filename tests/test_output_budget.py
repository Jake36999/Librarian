"""One output allowance per call and route, recorded and refused honestly.

Fake outgoing bodies only: `OpenAICompatible._post` is replaced by a capture, so the wire
`max_tokens`, model and effort asserted here are exactly what would have been sent.
"""
from __future__ import annotations

import pytest

from resource_librarian.agent_runtime import (AgentProfile, OutputBudget, ProfiledEndpoint,
                                              resolve_output_budget)
from resource_librarian.clerk import ClerkUnavailable, KINDS, OpenAICompatible
from resource_librarian.providers import ProviderError
from resource_librarian.research_verdict import KIND as VERDICT
from resource_librarian.token_estimate import value_tokens


class Wire:
    """The captured outgoing bodies and the reply the fake route gives."""

    def __init__(self, reply=None, error=None):
        self.bodies = []
        self.reply = reply if reply is not None else {
            "model": "m", "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            "choices": [{"finish_reason": "stop", "message": {"content": "{}"}}]}
        self.error = error

    def post(self, endpoint, body):
        self.bodies.append(body)
        if self.error is not None:
            raise self.error
        return self.reply


def route(monkeypatch, wire, *, model="m", min_tokens=0, effort="", models=None, headroom=0):
    endpoint = OpenAICompatible("http://127.0.0.1:9/v1", model, min_tokens=min_tokens,
                                reasoning_effort=effort, models=models or {})
    monkeypatch.setattr(OpenAICompatible, "_post", lambda self, body: wire.post(self, body))
    if headroom:
        endpoint.output_headroom_tokens = lambda: headroom
    return endpoint


def payload(max_tokens, task="review:claims"):
    return {"task": task, "system": "s", "user": "u", "max_tokens": max_tokens, "temperature": 0,
            "schema": {"type": "object", "properties": {}}}


def call(endpoint, profile_budget, max_tokens, **kw):
    profile = AgentProfile("p", "oracle", output_budget=profile_budget, token_budget=500_000)
    wrapped = ProfiledEndpoint(endpoint, profile)
    try:
        wrapped.complete(payload(max_tokens, **kw))
    finally:
        pass
    return wrapped


# -- the declared tasks ----------------------------------------------------------------------

def test_the_declared_tasks_still_ask_for_6000_and_8000():
    assert KINDS["review"].max_tokens == 6_000 and VERDICT.max_tokens == 8_000


def test_terminal_cap_resolves_profile_and_work_wrapper_links(monkeypatch):
    from resource_librarian import providers
    from resource_librarian.model_invocation import _provider_carrier

    endpoint = providers.OpenAICompatible("https://api.deepinfra.com/v1/openai", "model-x")
    monkeypatch.setattr(providers, "published_limits",
                        lambda provider, model: {"max_output_tokens": 1536})

    class ProfileWrapper:
        provider = endpoint

    class WorkMeteredWrapper:
        underlying = ProfileWrapper()

    assert providers.terminal_output_limit(ProfileWrapper(), 4096) == 1536
    assert providers.terminal_output_limit(WorkMeteredWrapper(), 4096) == 1536
    assert _provider_carrier(ProfileWrapper())[0] is endpoint
    assert _provider_carrier(WorkMeteredWrapper())[0] is endpoint


def test_provider_identity_and_terminal_ceiling_share_provider_first_resolution(monkeypatch):
    from resource_librarian import providers
    from resource_librarian.model_invocation import _provider_carrier

    selected = providers.OpenAICompatible("https://api.deepinfra.com/v1/openai", "selected")
    ignored = providers.OpenAICompatible("http://127.0.0.1:1234/v1", "other")
    monkeypatch.setattr(selected, "output_token_limit", lambda requested: min(requested, 1536))
    monkeypatch.setattr(ignored, "output_token_limit", lambda requested: min(requested, 512))

    class CompositeFacade:
        provider = selected
        underlying = ignored

    outer = CompositeFacade()
    ignored.provider = outer
    carrier, host = _provider_carrier(outer)
    assert carrier is selected and host is None
    assert providers.terminal_output_limit(outer, 4096) == 1536

    class Facade:
        pass

    first = Facade()
    second = Facade()
    first.provider = second
    second.provider = first
    second.underlying = selected
    assert _provider_carrier(first)[0] is selected


def test_work_wrapper_keeps_underlying_route_expectation_and_headroom():
    from resource_librarian import providers
    from resource_librarian.model_invocation import InvocationRuntime

    endpoint = providers.OpenAICompatible("https://api.deepinfra.com/v1/openai",
                                          model="Qwen/Qwen3-32B", name="deepinfra")

    class WorkMeteredWrapper:
        model = endpoint.model
        name = endpoint.name
        underlying = endpoint

    runtime = InvocationRuntime()
    binding = runtime.binding_for(WorkMeteredWrapper())
    assert binding.route.host_id == "deepinfra"
    assert binding.route.protocol == "openai"
    assert binding.descriptor.id == "legacy_openai_chat"
    assert binding.expectation and binding.expectation.id == "deepinfra-qwen3-32b-research"
    assert runtime.output_headroom_tokens(WorkMeteredWrapper()) == 1024
    assert providers.terminal_output_limit(WorkMeteredWrapper(), 20_000) == 16_384


@pytest.mark.parametrize("profile,requested,wire,limiting", [
    (4_096, 6_000, 4_096, "profile_ceiling"), (8_192, 6_000, 6_000, "requested"),
    (4_096, 8_000, 4_096, "profile_ceiling"), (8_192, 8_000, 8_000, "requested")])
def test_the_wire_limit_is_the_resolved_one_and_the_record_says_why(
        monkeypatch, profile, requested, wire, limiting):
    wire_log = Wire()
    wrapped = call(route(monkeypatch, wire_log), profile, requested)
    assert wire_log.bodies[0]["max_tokens"] == wire
    record = wrapped.budgets[-1]
    assert (record["requested"], record["profile_ceiling"], record["effective"],
            record["limiting"]) == (requested, profile, wire, limiting)
    assert record["reduced"] is (wire < requested) and record["wire_max_tokens"] == wire
    assert record["wire_clamped"] is False and record["exact_model"] == "m"


def test_a_higher_declaration_that_changes_nothing_is_explained_not_hidden(monkeypatch):
    wire = Wire()
    wrapped = call(route(monkeypatch, wire), 4_096, 6_000)
    low = wire.bodies[-1]["max_tokens"]
    wrapped2 = call(route(monkeypatch, wire), 4_096, 8_000)
    assert wire.bodies[-1]["max_tokens"] == low == 4_096
    assert wrapped.budgets[-1]["limiting"] == wrapped2.budgets[-1]["limiting"] == "profile_ceiling"


# -- minimums, refusals and one reservation -------------------------------------------------

def test_a_route_minimum_above_the_ceiling_is_refused_before_anything_is_sent_or_reserved(monkeypatch):
    wire = Wire()
    endpoint = route(monkeypatch, wire, min_tokens=5_000)
    profile = AgentProfile("p", "oracle", output_budget=4_096, token_budget=500_000)
    wrapped = ProfiledEndpoint(endpoint, profile)
    with pytest.raises(ClerkUnavailable, match="required minimum"):
        wrapped.complete(payload(6_000))
    assert wire.bodies == []                              # never dispatched
    assert wrapped._reserved_tokens == 0 and wrapped._reserved_cost == 0   # nothing left reserved
    record = wrapped.budgets[-1]
    assert record["refusal"] == "below_route_minimum" and record["required_minimum"] == 5_000


def test_a_route_minimum_raises_a_small_request_within_the_ceiling(monkeypatch):
    wire = Wire()
    wrapped = call(route(monkeypatch, wire, min_tokens=1_800), 8_192, 1_000)
    assert wire.bodies[0]["max_tokens"] == 1_800
    record = wrapped.budgets[-1]
    assert record["limiting"] == "route_minimum" and record["effective"] == 1_800


def test_reserved_headroom_is_counted_once_and_is_not_part_of_the_effective_limit(monkeypatch):
    wire = Wire()
    endpoint = route(monkeypatch, wire, headroom=1_024)
    profile = AgentProfile("p", "oracle", output_budget=8_192, token_budget=500_000)
    wrapped = ProfiledEndpoint(endpoint, profile)
    wrapped.complete(payload(6_000))
    prompt = value_tokens({k: v for k, v in payload(6_000).items() if k != "max_tokens"})
    assert wrapped._reserved_tokens == prompt + 6_000 + 1_024        # once, no double headroom
    record = wrapped.budgets[-1]
    assert record["effective"] == 6_000 and record["reserved_headroom"] == 1_024
    assert wire.bodies[0]["max_tokens"] == 6_000                      # the dialect adds its own after


def test_two_calls_settle_to_the_sum_of_their_reservations(monkeypatch):
    wire = Wire()
    endpoint = route(monkeypatch, wire, headroom=512)
    profile = AgentProfile("p", "oracle", output_budget=4_096, token_budget=500_000)
    wrapped = ProfiledEndpoint(endpoint, profile)
    wrapped.complete(payload(6_000))
    wrapped.complete(payload(1_000, task="review:other"))
    expected = sum(value_tokens({k: v for k, v in payload(m, task=t).items() if k != "max_tokens"})
                   + e + 512 for m, t, e in ((6_000, "review:claims", 4_096),
                                             (1_000, "review:other", 1_000)))
    assert wrapped._reserved_tokens == expected


def test_resolution_is_recomputed_for_each_route(monkeypatch):
    wire = Wire()
    profile = AgentProfile("p", "oracle", output_budget=4_096, token_budget=500_000)
    first = ProfiledEndpoint(route(monkeypatch, wire, min_tokens=0), profile)
    second = ProfiledEndpoint(route(monkeypatch, wire, min_tokens=2_000), profile)
    first.complete(payload(1_000))
    second.complete(payload(1_000))
    assert [b["effective"] for b in wire.bodies for b in [{"effective": b["max_tokens"]}]] == [1_000, 2_000]


def test_resolve_output_budget_is_a_pure_function_of_its_inputs():
    assert resolve_output_budget(8_000, 8_192) == OutputBudget(8_000, 8_192, 0, 0, 8_000, "requested")
    assert resolve_output_budget(8_000, 4_096).limiting == "profile_ceiling"
    assert resolve_output_budget(100, 4_096, 300).effective == 300
    assert resolve_output_budget(100, 200, 300).refusal == "below_route_minimum"
    assert resolve_output_budget(0, 4_096).requested == 1


# -- model overrides, wire effort, usage and failure codes -------------------------------------

def test_a_per_task_model_override_wins_and_is_the_recorded_model(monkeypatch):
    wire = Wire()
    wrapped = call(route(monkeypatch, wire, models={"review": "override/model"}), 8_192, 2_000)
    assert wire.bodies[0]["model"] == "override/model"
    assert wrapped.budgets[-1]["exact_model"] == "override/model"


@pytest.mark.parametrize("model,effort,wire_effort,template", [
    ("zai-org/GLM-5.3", "none", "minimal", []),
    ("zai-org/GLM-5.3", "low", "low", []),
    ("zai-org/GLM-5.3-Flash", "none", "none", ["enable_thinking"]),
    ("zai-org/GLM-5.3", "", "", [])])
def test_the_recorded_effort_is_the_one_on_the_wire(monkeypatch, model, effort, wire_effort, template):
    wire = Wire()
    wrapped = call(route(monkeypatch, wire, model=model, effort=effort), 8_192, 2_000)
    assert wire.bodies[0].get("reasoning_effort", "") == wire_effort
    record = wrapped.budgets[-1]
    assert record["wire_effort"] == wire_effort and record["wire_template_kwargs"] == template


def test_unknown_usage_and_a_length_stop_are_visible_and_distinct(monkeypatch):
    wire = Wire(reply={"model": "m", "choices": [{"finish_reason": "length",
                                                  "message": {"content": "{\"a\": "}}]})
    wrapped = call(route(monkeypatch, wire), 4_096, 2_000)
    record = wrapped.budgets[-1]
    assert record["usage_known"] is False and record["usage"] is None
    assert record["finish_reason"] == "length" and record["failure"] == "length_stop"


def test_a_model_that_only_reasoned_is_its_own_failure_code(monkeypatch):
    wire = Wire(reply={"model": "m", "usage": {"completion_tokens": 4096}, "choices": [
        {"finish_reason": "length", "message": {"content": "", "reasoning_content": "thinking"}}]})
    endpoint = route(monkeypatch, wire)
    profile = AgentProfile("p", "oracle", output_budget=4_096, token_budget=500_000)
    wrapped = ProfiledEndpoint(endpoint, profile)
    with pytest.raises(RuntimeError, match="whole token budget"):
        wrapped.complete(payload(2_000))
    assert wrapped.budgets[-1]["failure"] == "reasoning_exhausted"
    assert wrapped.budgets[-1]["usage_known"] is True


def test_a_slow_route_a_missing_key_and_a_broken_link_keep_distinct_codes(monkeypatch):
    for category, expected in (("provider_transient", "provider_transient"), ("credentials", "credentials"),
                         ("provider_transport", "provider_transport")):
        try:
            raise ProviderError("slow", category=category)
        except ProviderError as cause:
            try:
                raise ClerkUnavailable("route is not reachable") from cause
            except ClerkUnavailable as error:
                wire = Wire(error=error)
        endpoint = route(monkeypatch, wire)
        profile = AgentProfile("p", "oracle", output_budget=4_096, token_budget=500_000)
        wrapped = ProfiledEndpoint(endpoint, profile)
        with pytest.raises(ClerkUnavailable):
            wrapped.complete(payload(2_000))
        assert wrapped.budgets[-1]["failure"] == expected


def test_a_direct_call_without_a_profile_still_works(monkeypatch):
    wire = Wire()
    endpoint = route(monkeypatch, wire)
    content, model = endpoint.complete(payload(1_500))
    assert content == "{}" and wire.bodies[0]["max_tokens"] == 1_500


def test_the_settings_slot_discloses_what_the_profile_lets_through(tmp_path):
    """Settings reads the same resolver a call uses, so it cannot promise more than is sent."""
    from resource_librarian.app import App
    app = App.__new__(App)
    from types import SimpleNamespace
    app.profiles = SimpleNamespace(get=lambda role: AgentProfile(role, role, output_budget=4_096))
    out = app._role_output_budgets("oracle")
    assert out["profile_ceiling"] == 4_096
    assert out["tasks"]["review"] == {"requested": 6_000, "effective": 4_096,
                                      "limiting": "profile_ceiling", "reduced": True}
    assert out["tasks"]["research_verdict"]["effective"] == 4_096
    app.profiles = SimpleNamespace(get=lambda role: AgentProfile(role, role, output_budget=8_192))
    assert app._role_output_budgets("oracle")["tasks"]["research_verdict"]["reduced"] is False


def test_the_chat_loop_sends_the_resolved_effective_budget_and_keeps_headroom_apart(vault):
    """R-04a: the chat turn uses the same resolver; headroom is reserved, not added to the wire limit."""
    from types import SimpleNamespace
    from resource_librarian.loop import Loop
    from resource_librarian import providers
    loop = Loop(vault, providers.Scripted(lambda *a: None), extras={"use_tool_bundles": False})
    loop.profile_output_budget = 4096
    runtime = SimpleNamespace(output_headroom_tokens=lambda provider: 1024)
    budget = loop._chat_output_budget(runtime, object())
    assert (budget.requested, budget.effective, budget.reserved_headroom) == (4096, 4096, 1024)
    assert budget.limiting == "requested" and not budget.reduced
    assert loop.ctx.extras["output_budget"]["effective"] == 4096
    broken = SimpleNamespace(output_headroom_tokens=lambda provider: (_ for _ in ()).throw(RuntimeError("x")))
    assert loop._chat_output_budget(broken, object()).effective == 4096
    assert loop._chat_output_budget(SimpleNamespace(), object()).reserved_headroom == 0


@pytest.mark.parametrize("budget,headroom", [(1, 0), (512, 1024), (4096, 1024), (8192, 0), (200_000, 4096)])
def test_chat_reservation_and_the_resolved_wire_limit_cannot_diverge(vault, budget, headroom):
    """R-04a proof: the Loop reserves `profile_output_budget` (loop.py context fit and spend
    estimate) and sends `resolve_output_budget(b, b, 0, headroom).effective`. With the request
    equal to the ceiling and no route minimum the resolver returns exactly `b` whatever the
    headroom, so the reserved output and the sent limit are the same number."""
    from types import SimpleNamespace
    from resource_librarian.loop import Loop
    from resource_librarian import providers
    loop = Loop(vault, providers.Scripted(lambda *a: None), extras={"use_tool_bundles": False})
    loop.profile_output_budget = budget
    got = loop._chat_output_budget(SimpleNamespace(output_headroom_tokens=lambda p: headroom), object())
    assert got.effective == loop.profile_output_budget == budget and got.reserved_headroom == headroom
    assert got.refusal == "" and not got.reduced
