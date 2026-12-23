"""JSON mode (structured output) by role on the work path."""
from __future__ import annotations

import dataclasses
import json
import sys
from pathlib import Path

import pytest

from resource_librarian import tools  # noqa: F401
from resource_librarian.adapters.openai_chat import OpenAIChatAdapter
from resource_librarian.model_invocation import (InvocationPayload, ModelExpectation, InvocationRuntime, InvocationScope,
                                                 TaskContract, json_reply_allowed)
from resource_librarian.providers import OpenAICompatible, Provider, ProviderError, Reply, ToolDef
from resource_librarian.registry import REGISTRY
from resource_librarian.reply_format import (DEFAULT_STRUCTURED_OUTPUT, is_format_rejection,
                                             reply_format_for, structured_output_mode)
from resource_librarian.vault import DEFAULT_CONFIG
from resource_librarian.work_ledger import WorkError
from test_work_service import configured, spec

JSON_BODY = {"type": "json_object"}


def Record(state, descriptor=None):
    """A real reviewed record for the route's adapter, with one structured_output state."""
    return ModelExpectation(id="so-test", version="1", status="reviewed", protocol="openai",
                            adapter_id=descriptor.id, adapter_abi=descriptor.abi_version,
                            model_id="m", capabilities=(("structured_output", state),))


class JsonWorker(OpenAICompatible):
    """Declares ``response_format`` as the real transports do."""

    def __init__(self, model, answers):
        super().__init__(model=model, name="test", base_url="https://example.invalid/v1")
        self.answers, self.sent = list(answers), []

    def chat_cancellable(self, system, messages, tools, max_tokens=4096, temperature=None, cancel=None,
                         response_format=None):
        self.sent.append(response_format)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        reply = Reply(text=answer, model=self.model,
                      usage={"input_tokens": 10, "output_tokens": 10, "estimated_cost_usd": .001})
        reply.effective_request = {"structured_output": bool(response_format)}
        return reply


class PlainWorker(OpenAICompatible):
    """A third-party shape: no ``response_format`` keyword."""

    def __init__(self):
        super().__init__(model="plain", name="test", base_url="https://example.invalid/v1")
        self.kwargs = None

    def chat_cancellable(self, system, messages, tools, max_tokens=4096, temperature=None, cancel=None):
        self.kwargs = {"max_tokens": max_tokens}
        return Reply(text="ok", model="plain")


def runtime_with(state):
    runtime = InvocationRuntime()
    real = runtime.binding_for


    def binding_for(provider):
        binding = real(provider)
        return dataclasses.replace(binding, expectation=None if state is None
                                   else Record(state, binding.descriptor))
    runtime.binding_for = binding_for
    return runtime


def payload(tools=(), json_reply=True):
    return InvocationPayload.from_legacy("system", [{"role": "user", "content": "q"}], list(tools),
                                         max_tokens=64, json_reply=json_reply)


def invoke(runtime, provider, **kw):
    return runtime.invoke(provider, payload(**kw), scope=InvocationScope(
        role="oracle", task=TaskContract(id="t", kind="work")))


TOOL = ToolDef("x", "d", {"type": "object", "properties": {}})


@pytest.mark.parametrize("state", ["true", "unknown", None])
def test_body_carries_json_object_for_true_unknown_and_no_record(state):
    provider = JsonWorker("m", ["{}"])
    reply = invoke(runtime_with(state), provider)
    assert provider.sent == [JSON_BODY]
    assert reply.effective_request["structured_output"] is True


def test_not_sent_for_a_false_record_tools_and_when_not_requested():
    for runtime, kw in ((runtime_with("false"), {}), (runtime_with("true"), {"tools": [TOOL]}),
                        (runtime_with("true"), {"json_reply": False})):
        provider = JsonWorker("m", ["{}"])
        reply = invoke(runtime, provider, **kw)
        assert provider.sent == [None]
        assert reply.effective_request["structured_output"] is False


def test_provider_without_the_keyword_keeps_the_current_call_shape():
    provider = PlainWorker()
    invoke(runtime_with("true"), provider)
    assert provider.kwargs == {"max_tokens": 64}


def test_payload_default_is_no_request():
    assert InvocationPayload.from_legacy("s", [], []).json_reply is False
    assert json_reply_allowed(payload(json_reply=False), None) is False
    assert json_reply_allowed(payload(), None) is True


def test_openai_body_has_response_format_only_when_asked():
    body = OpenAIChatAdapter.render("m", "s", [{"role": "user", "content": "q"}], [], response_format=JSON_BODY)
    assert body["response_format"] == JSON_BODY
    assert "response_format" not in OpenAIChatAdapter.render("m", "s", [{"role": "user", "content": "q"}], [])


def test_openai_provider_wire_body_and_receipt(monkeypatch):
    seen = {}

    def fake_request(method, url, headers, body=None, timeout=0, **kw):
        seen["body"] = body
        return {"choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}], "model": "m",
                "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
    monkeypatch.setattr("resource_librarian.providers._request", fake_request)
    provider = OpenAICompatible("https://example.invalid/v1", "m")
    reply = provider.chat_cancellable("s", [{"role": "user", "content": "q"}], [], response_format=JSON_BODY)
    assert seen["body"]["response_format"] == JSON_BODY
    assert reply.effective_request["structured_output"] is True


def test_anthropic_ignores_the_request_and_records_it(monkeypatch):
    from resource_librarian.providers import Anthropic
    seen = {}

    def fake_request(method, url, headers, body=None, timeout=0, **kw):
        seen["body"] = body
        return {"content": [{"type": "text", "text": "{}"}], "model": "m", "stop_reason": "end_turn",
                "usage": {"input_tokens": 1, "output_tokens": 1}}
    monkeypatch.setattr("resource_librarian.providers._request", fake_request)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    reply = Anthropic("m").chat_cancellable("s", [{"role": "user", "content": "q"}], [], response_format=JSON_BODY)
    assert "response_format" not in seen["body"]
    assert reply.effective_request["structured_output"] is False


def test_default_config_and_role_decisions():
    assert DEFAULT_CONFIG["structured_output"] == DEFAULT_STRUCTURED_OUTPUT
    for role in ("clerk", "research_helper", "oracle", "repair", "scribe"):
        assert DEFAULT_CONFIG["structured_output"][role] == "preferred"
    assert DEFAULT_CONFIG["structured_output"]["lead"] == "off"
    config = DEFAULT_CONFIG
    assert reply_format_for("oracle", {}, config).json_reply
    assert reply_format_for("oracle", {}, config).may_fall_back
    assert not reply_format_for("lead", {}, config).json_reply
    assert not reply_format_for("oracle", {}, config, tools=True).json_reply
    assert not reply_format_for("oracle", {}, {"structured_output": {"oracle": "off"}}).json_reply
    required = reply_format_for("oracle", {}, {"structured_output": {"oracle": "required"}})
    assert required.json_reply and not required.may_fall_back
    assert structured_output_mode({}, "oracle") == "off"
    with pytest.raises(ValueError):
        structured_output_mode({"structured_output": {"oracle": "sometimes"}}, "oracle")


def test_rejection_detection():
    assert is_format_rejection(ProviderError("HTTP 400: response_format is not supported"))
    assert is_format_rejection(ProviderError("HTTP 400: json mode unavailable"))
    assert not is_format_rejection(ProviderError("HTTP 400: bad temperature"))
    err = ProviderError("HTTP 503: json upstream")
    err.status_code = 503
    assert not is_format_rejection(err)


def route_for(workers):
    return lambda role, context: {"provider": workers[role], "rate_card": {"input_per_1m": 1, "output_per_1m": 1},
                                  "context_tokens": 100000, "output_tokens": 1024}


def work(vault, role, answers, mode=None, state="true"):
    service, ctx, workers = configured(vault)
    workers[role] = JsonWorker(role + "-m", answers)
    ctx.extras["work_route"] = route_for(workers)
    ctx.extras["invocation_runtime"] = runtime_with(state)
    if mode:
        vault.set_setting("structured_output", role, mode)
    ticket = service.create(ctx, spec(), "new")
    return service, ctx, ticket, workers[role]


def events(service, ticket_id):
    return [e for row in service.ledger.events(ticket_id)["events"] for e in row["events"]]


def test_work_call_sends_json_for_a_preferred_role(vault):
    service, ctx, ticket, worker = work(vault, "oracle", ["{}"])
    assert service.call(ticket["id"], ctx, "oracle", "s", "p", planning=True) == "{}"
    assert worker.sent == [JSON_BODY]
    assert service.get(ticket["id"])["attempts"][0]["effective_request"]["structured_output"] is True


@pytest.mark.parametrize("role, mode, state", [("oracle", "off", "true"), ("lead", None, "true"),
                                                ("oracle", None, "false")])
def test_work_call_does_not_send_json(vault, role, mode, state):
    service, ctx, ticket, worker = work(vault, role, ["{}"], mode, state)
    service.call(ticket["id"], ctx, role, "s", "p", planning=True)
    assert worker.sent == [None]


def test_preferred_rejection_resends_once_without_and_records_it(vault):
    rejected = ProviderError("HTTP 400: response_format is not supported by this model")
    service, ctx, ticket, worker = work(vault, "oracle", [rejected, "{}"])
    assert service.call(ticket["id"], ctx, "oracle", "s", "p", planning=True) == "{}"
    assert worker.sent == [JSON_BODY, None]
    fallback = [e for e in events(service, ticket["id"]) if e["type"] == "structured_output_fallback"]
    assert len(fallback) == 1 and fallback[0]["role"] == "oracle" and fallback[0]["model"] == "oracle-m"


def test_required_rejection_raises_and_is_not_resent(vault):
    rejected = ProviderError("HTTP 400: response_format is not supported by this model")
    service, ctx, ticket, worker = work(vault, "oracle", [rejected, "{}"], mode="required")
    with pytest.raises(WorkError, match="STRUCTURED_OUTPUT_REJECTED"):
        service.call(ticket["id"], ctx, "oracle", "s", "p", planning=True)
    assert worker.sent == [JSON_BODY]


def test_unrelated_rejection_is_not_a_fallback(vault):
    service, ctx, ticket, worker = work(vault, "oracle", [ProviderError("HTTP 400: prompt too long")])
    with pytest.raises(ProviderError):
        service.call(ticket["id"], ctx, "oracle", "s", "p", planning=True)
    assert worker.sent == [JSON_BODY]


def test_toggle_tool_changes_the_value_and_enforces_tier(vault):
    from resource_librarian.registry import Context
    ctx = Context(tier="curate", vault=vault, extras={"caller_kind": "person"})
    assert REGISTRY._tools["set_structured_output"].tier == "curate"
    out = REGISTRY._tools["set_structured_output"].fn(ctx, "oracle", "required")
    assert out == {"role": "oracle", "old": "preferred", "new": "required"}
    assert vault.config()["structured_output"]["oracle"] == "required"
    again = REGISTRY._tools["set_structured_output"].fn(ctx, "oracle", "off")
    assert again["old"] == "required" and vault.config()["structured_output"]["oracle"] == "off"
    with pytest.raises(ValueError):
        REGISTRY._tools["set_structured_output"].fn(ctx, "oracle", "maybe")
    low = Context(tier="contribute", vault=vault, extras={"caller_kind": "mcp"})
    with pytest.raises(Exception):
        REGISTRY.call("set_structured_output", low, role="oracle", mode="off")


def test_format_refusal_settles_as_known_unsent_and_releases_the_reservation(vault):
    rejected = ProviderError("HTTP 400: response_format is not supported by this model")
    service, ctx, ticket, worker = work(vault, "oracle", [rejected, "{}"])
    service.call(ticket["id"], ctx, "oracle", "s", "p", planning=True)
    t = service.get(ticket["id"])
    first = t["attempts"][0]
    assert first["status"] == "settled" and first["cost_usd"] == 0
    assert t["usage"]["reserved_usd"] == pytest.approx(0)
    assert len([e for e in events(service, ticket["id"]) if e["type"] == "structured_output_fallback"]) == 1


def test_required_on_a_false_record_refuses_before_any_call(vault):
    service, ctx, ticket, worker = work(vault, "oracle", ["{}"], mode="required", state="false")
    with pytest.raises(WorkError, match="WORK_STRUCTURED_OUTPUT_UNAVAILABLE: oracle requires JSON mode; oracle-m"):
        service.call(ticket["id"], ctx, "oracle", "s", "p", planning=True)
    assert worker.sent == [] and service.get(ticket["id"])["usage"]["calls"] == 0


def test_probe_follows_the_same_rule_as_the_work():
    from resource_librarian.reply_format import send_with_format
    rejected = ProviderError("HTTP 400: response_format is not supported")
    config = {"structured_output": {"oracle": "preferred", "repair": "required"}}
    sent = []

    def make(fail):
        def send(json_reply):
            sent.append(json_reply)
            if json_reply and fail:
                raise rejected
            return "ok"
        return send
    reply, fell = send_with_format(reply_format_for("oracle", {}, config), "oracle", "m", make(True))
    assert (reply, fell, sent) == ("ok", True, [True, False])
    sent.clear()
    assert send_with_format(reply_format_for("oracle", {}, config), "oracle", "m", make(False)) == ("ok", False)
    with pytest.raises(WorkError, match="STRUCTURED_OUTPUT_REJECTED"):
        send_with_format(reply_format_for("repair", {}, config), "repair", "m", make(True))
