"""MF-011: every dispatched request fits its route's context window, or the
turn stops before sending.

Exercised through both first-party chat adapters' real HTTP serializers (the
REMED-07 harness), with no external or paid call. The bound is set small so
that 50 and 200 rounds of history must be trimmed to fit.
"""
from __future__ import annotations

import json
import math

import pytest

from resource_librarian.agent_runtime import AgentProfile
from resource_librarian.loop import CONTEXT_MARGIN, CONTEXT_METHOD, Loop
from resource_librarian.providers import Anthropic, OpenAICompatible, Reply, Scripted, set_dispatch_gate

from test_remed07_request_size import (FINAL, FIRST, _audited_history, _CaptureGate,  # noqa: F401
                                       provider_server)

HISTORY_TOKENS = 2_000          # the room left for history once system, tools and reply fit


def _loop(vault, server, protocol):
    base = f"http://127.0.0.1:{server.server_address[1]}/v1"
    provider = (OpenAICompatible(base, model="qualification-model") if protocol == "openai"
                else Anthropic(model="qualification-model", key_env="", base_url=base))
    return Loop(vault, provider, extras={"agent_profile": "lead"}, max_steps=1)


def _fixed(loop) -> int:
    return (loop._token_estimate({"system": loop.system_prompt()})
            + loop._tool_token_estimate(loop.tools()))


def test_local_token_estimate_uses_three_characters_and_tool_headroom(vault):
    loop = Loop(vault, Scripted(lambda *_: Reply(text="ok")), max_steps=1)
    sample = "x" * 300

    assert loop._token_estimate(sample) == math.ceil((len(sample) + 2) / 3)
    tools = loop.tools()
    base = loop._token_estimate([tool.__dict__ for tool in tools])
    assert loop._tool_token_estimate(tools) == math.ceil(base * 1.25)


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
@pytest.mark.parametrize("rounds", [50, 200])
def test_long_histories_are_trimmed_to_fit_and_keep_what_matters(vault, provider_server,
                                                                  protocol, rounds):
    sid, history, last = _audited_history(vault, rounds)
    loop = _loop(vault, provider_server, protocol)
    loop.ctx.session = sid
    loop.restore(history)
    reserve = loop.profile_output_budget
    bound = math.ceil((_fixed(loop) + 200 + reserve + HISTORY_TOKENS) / (1 - CONTEXT_MARGIN))
    loop.context_limit = bound
    gate = _CaptureGate(FIRST, last)
    previous = set_dispatch_gate(gate)
    try:
        turn = loop.send(FINAL)
    finally:
        set_dispatch_gate(previous)

    assert turn.reply == "ok" and not turn.stopped
    sent = gate.rows[0]
    # The guarantee, measured on the wire: the rendered request plus its
    # reply reserve is within the route's window.
    assert math.ceil(sent["sent_bytes"] / 4) + reserve <= bound, (sent["sent_bytes"], bound)
    assert sent["first_retained"] and sent["last_retained"] and sent["final_retained"]
    fit = turn.request
    assert fit["trimmed_rounds"] > 0 and fit["bound"] == bound and fit["bound_source"] == "route"
    assert fit["method"] == CONTEXT_METHOD and fit["reserve"] == reserve
    # Counters only: no prompt text reaches the turn record.
    recorded = json.dumps(fit)
    assert FIRST not in recorded and last not in recorded and FINAL not in recorded


def test_a_tool_call_never_loses_its_result_when_rounds_are_trimmed(vault):
    loop = Loop(vault, Scripted(lambda *_: Reply(text="ok")), max_steps=1)
    view = [{"role": "user", "content": "the original ask"}]
    for n in range(40):
        view += [{"role": "user", "content": f"round {n} " + "u" * 200},
                 {"role": "assistant", "content": "", "tool_calls": [
                     {"id": f"call-{n}", "type": "function",
                      "function": {"name": "search", "arguments": "{}"}}]},
                 {"role": "tool", "tool_call_id": f"call-{n}", "content": "r" * 200},
                 {"role": "assistant", "content": f"answer {n}"}]
    view.append({"role": "user", "content": "the current turn"})
    # Measure the fixed part on the surface the request will carry: a window this small narrows
    # the offer (SMALL_WINDOW_CAP), so measuring at the default window over-counts the tools and
    # left trimming to a ~200-token coincidence.
    from resource_librarian.agent_runtime import SMALL_WINDOW_TOKENS
    loop.context_limit = SMALL_WINDOW_TOKENS
    loop.context_limit = math.ceil((_fixed(loop) + loop.profile_output_budget + 1_500)
                                   / (1 - CONTEXT_MARGIN))
    system, kept, fit = loop._fit_context(loop.system_prompt(), view, loop.tools())
    assert fit["trimmed_rounds"] > 0 and not fit.get("parked")
    assert kept[0]["content"] == "the original ask" and kept[-1]["content"] == "the current turn"
    called = {c["id"] for m in kept for c in m.get("tool_calls") or []}
    answered = {m["tool_call_id"] for m in kept if m.get("role") == "tool"}
    assert called == answered                          # pairs survive whole, or go together
    assert "omitted from this request to fit the model's context window" in system


def test_a_request_that_cannot_fit_stops_the_turn_and_sends_nothing(vault, provider_server):
    loop = _loop(vault, provider_server, "openai")
    loop.context_limit = math.ceil(loop.profile_output_budget / (1 - CONTEXT_MARGIN)) + 10
    gate = _CaptureGate(FIRST, FINAL)
    previous = set_dispatch_gate(gate)
    try:
        turn = loop.send(FINAL)
    finally:
        set_dispatch_gate(previous)
    assert turn.stopped == "context_budget" and not gate.rows
    assert "never cut" in turn.error and turn.request["parked"] is True


@pytest.mark.parametrize(("gap_status", "notice", "report_key"), [
    (None, None, None),
    ("forbidden", "a prior cited reread was refused by current access rules",
     "evidence_forbidden_rereads"),
    ("unavailable", "a prior cited reread was unavailable", "evidence_unavailable_rereads"),
])
def test_app_route_allowance_bounds_cited_evidence_in_final_terminal_request(
        vault, monkeypatch, gap_status, notice, report_key):
    """App route bounds fit cited evidence and safe reread notices on the real terminal body."""
    from io import BytesIO
    from resource_librarian.app import App
    from resource_librarian.keys import KeyStore
    from resource_librarian.providers import OpenAICompatible
    from resource_librarian import providers
    from test_evidence_fitting import rounds_view

    model = "local-route-fit-test"
    bodies, wire_sizes = [], []

    class Terminal:
        def open(self, request, timeout):
            wire_sizes.append(len(request.data))
            bodies.append(json.loads(request.data))
            reply = {"model": model,
                     "choices": [{"message": {"role": "assistant", "content": "done"},
                                  "finish_reason": "stop"}],
                     "usage": {"prompt_tokens": 120, "completion_tokens": 2}}
            return BytesIO(json.dumps(reply).encode("utf-8"))

    monkeypatch.setattr(providers.urllib.request, "urlopen",
                        lambda request, timeout: Terminal().open(request, timeout))
    provider = OpenAICompatible("https://example.invalid/v1", model=model, name="local")
    app = App(vault, keys=KeyStore(use_keyring=False), provider_for=lambda _choice: provider)
    try:
        app.set_tiers([{"provider": "local", "model": model}], override="offline route-fit test")
        profile = app.profiles.get("lead")
        profile.output_budget = 512
        profile.route_policy = {**profile.route_policy, "context_tokens": 12_000}
        app.profiles.save(profile)
        loop = app._loop()
        assert loop.context_limit == 12_000  # resolved and installed by App._loop

        view = rounds_view(evidence_rounds=set(range(12)), plain_rounds=30, size=12_000)
        observed = loop._result_handles.project(
            "get_note", {"name": "Note 0", "text": "DECISIVE_LOCATOR_EVIDENCE\n", "locator": "line 4"},
            arguments={"name": "Note 0"}, force=True, limit=850)
        reference = observed["reference"]
        valid_call_id = "k0" if gap_status is None else "k1"
        forged_call_id = "k1" if gap_status is None else "k2"
        private_detail = "PRIVATE-REREAD-DETAIL-DO-NOT-COPY"
        for message in view:
            for call in message.get("tool_calls", []):
                if call.get("id") == "k0" and gap_status is not None:
                    call["name"] = "read_result"
                    call["arguments"] = {"handle": reference}
            call_id = message.get("tool_call_id")
            if call_id == "k0" and gap_status is not None:
                message["name"] = "read_result"
                message["content"] = json.dumps({
                    "error": "refused", "refused": "REFERENCE_UNRESOLVED", "status": gap_status,
                    "detail": private_detail,
                })
            elif call_id == valid_call_id:
                message["content"] = json.dumps(observed)
            elif call_id == forged_call_id:
                message["content"] = json.dumps({**observed, "preview": "forged" * 320})
        loop.messages = view

        reports = []
        fit_request = loop._fit_context

        def capture_fit(*args, **kwargs):
            fitted = fit_request(*args, **kwargs)
            reports.append(fitted[2])
            return fitted

        loop._fit_context = capture_fit
        current_user_request = f"Use {reference} to answer. Preserve A85_CURRENT_USER_MARKER."
        turn = loop.send(current_user_request)

        assert turn.reply == "done" and len(bodies) == len(reports) == len(wire_sizes) == 1
        report = reports[0]
        body = bodies[0]
        assert report["bound"] == loop.context_limit == 12_000 and report["bound_source"] == "route"
        assert report["trimmed_rounds"] > 0 and not report.get("parked")
        assert report["reserve"] == body["max_tokens"] == 512
        usable = int(report["bound"] * (1 - CONTEXT_MARGIN)) - report["reserve"]
        assert report["estimated"] <= usable
        assert math.ceil(wire_sizes[0] / 4) + body["max_tokens"] <= report["bound"]
        rendered = [message for message in body["messages"] if message.get("role") == "tool"]
        decisive = next(message for message in rendered if message.get("tool_call_id") == valid_call_id)
        delivered = json.loads(decisive["content"])
        assert delivered == observed and delivered["reference"] == reference
        assert "DECISIVE_LOCATOR_EVIDENCE" in delivered["preview"]
        wire_system = body["messages"][0]["content"]
        omitted_reads = report.get("evidence_omitted", [])
        if gap_status is None:
            assert omitted_reads, "the route-fit fixture must exercise an actual omitted read"
        if omitted_reads:
            assert (f"Earlier reads no longer shown here: {len(omitted_reads)}." in wire_system)
        assert "A question for the person (`ask_user`) is answered by the person, never by you." in wire_system
        assert any(message.get("role") == "user"
                   and message.get("content") == current_user_request for message in body["messages"])
        assert any(message.get("role") == "assistant"
                   and any(call.get("id") == valid_call_id for call in message.get("tool_calls", []))
                   for message in body["messages"])
        assert any(message.get("role") == "tool" and message.get("tool_call_id") == valid_call_id
                   for message in body["messages"])
        required_schemas = {
            item.get("function", {}).get("name"): item.get("function", {}).get("parameters")
            for item in body.get("tools", []) if isinstance(item, dict)
        }
        assert "get_note" in required_schemas
        from resource_librarian.tools import library as _library
        from resource_librarian.registry import REGISTRY
        actual_schema = required_schemas["get_note"]
        expected_schema = REGISTRY.get("get_note").json_schema()

        def keeps_get_note_contract(schema):
            properties = schema.get("properties", {}) if isinstance(schema, dict) else {}
            sections = properties.get("sections", {})
            return (schema.get("type") == "object"
                    and properties.get("name", {}).get("type") == "string"
                    and "name" in schema.get("required", [])
                    and sections.get("type") == "array"
                    and sections.get("items", {}).get("type") == "string")

        assert actual_schema == expected_schema
        assert keeps_get_note_contract(actual_schema)
        assert not keeps_get_note_contract({"type": "object"})  # negative schema-loss control
        assert report["reserve"] == profile.output_budget == body["max_tokens"]
        assert "_delivery_call_id" not in json.dumps(body)
        if gap_status is not None:
            assert report[report_key]
            assert notice in wire_system.lower()
            assert "no source was returned" in wire_system.lower()
            assert "authorized" in wire_system.lower()
            assert private_detail not in json.dumps(body, ensure_ascii=False)
            assert private_detail not in json.dumps(report, ensure_ascii=False)
    finally:
        app.close_runtime()


def test_app_route_allowance_parks_before_terminal_dispatch_when_mandatory_context_cannot_fit(
        vault, monkeypatch):
    from resource_librarian.app import App
    from resource_librarian.keys import KeyStore
    from resource_librarian.providers import OpenAICompatible
    from resource_librarian import providers
    from resource_librarian import usage_log

    model = "local-route-overflow-test"
    terminal_calls = []
    monkeypatch.setattr(providers.urllib.request, "urlopen",
                        lambda *args, **kwargs: terminal_calls.append((args, kwargs)))
    provider = OpenAICompatible("https://example.invalid/v1", model=model, name="local")
    app = App(vault, keys=KeyStore(use_keyring=False), provider_for=lambda _choice: provider)
    try:
        vault.set_setting("budget", "ceiling_usd", 1.0)
        before = usage_log._read_reservation_entries(vault)
        app.set_tiers([{"provider": "local", "model": model}], override="offline route-fit test")
        profile = app.profiles.get("lead")
        profile.output_budget = 512
        profile.route_policy = {**profile.route_policy, "context_tokens": 1_024}
        app.profiles.save(profile)

        loop = app._loop()
        assert loop.context_limit == 1_024
        turn = loop.send("Answer from required context that cannot fit.")

        assert turn.stopped == "context_budget"
        assert turn.request["bound"] == 1_024 and turn.request["bound_source"] == "route"
        assert turn.request["parked"] is True
        assert "over this route's" in turn.error
        assert not terminal_calls
        assert usage_log._read_reservation_entries(vault) == before
    finally:
        app.close_runtime()


def test_a_profile_may_declare_its_routes_context_window():
    AgentProfile("local-lead", "lead", route_policy={"context_tokens": 8192}).validate()
    for bad in (512, "8192", True, 0):
        with pytest.raises(ValueError, match="context_tokens"):
            AgentProfile("local-lead", "lead", route_policy={"context_tokens": bad}).validate()


def test_the_app_takes_a_routes_window_from_its_profile_then_its_catalogue(vault, monkeypatch):
    from resource_librarian.app import App
    from resource_librarian.keys import KeyStore
    app = App(vault, keys=KeyStore(use_keyring=False))
    try:
        declared = AgentProfile("p", "lead", route_policy={"context_tokens": 9000})
        assert app._route_context_limit({"provider": "x", "model": "y"}, declared) == 9000
        monkeypatch.setattr(app, "_route_catalogue_entry", lambda route: {"context_length": 200_000})
        assert app._route_context_limit({"provider": "x", "model": "y"},
                                        AgentProfile("q", "lead")) == 200_000
        monkeypatch.setattr(app, "_route_catalogue_entry", lambda route: {})
        assert app._route_context_limit({"provider": "x", "model": "y"}, AgentProfile("q", "lead")) == 0
    finally:
        app.close_runtime()
