"""Failure labels must describe the failed layer, not blame a model by default."""
from __future__ import annotations

import io
import urllib.error

import pytest

from resource_librarian import providers


@pytest.mark.parametrize(("error", "expected"), [
    (providers.ProviderError("[WinError 10013] A socket operation was forbidden"),
     "local_environment"),
    (providers.ProviderError("DEEPINFRA_API_KEY is not set"), "credentials"),
    (providers.ProviderError("no model chosen for deepinfra"), "route_configuration"),
    (providers.ProviderError("HTTP 429 from example: busy"), "provider_rate_limited"),
    (providers.ProviderError("HTTP 503 from example: busy"), "provider_transient"),
    (providers.ProviderError("https://example.invalid is not reachable"), "provider_transport"),
    (providers.ProviderError("HTTP 422 from example: invalid request"), "provider_rejected"),
])
def test_message_only_provider_errors_keep_a_conservative_category(error, expected):
    """Custom routes using the legacy message-only error form remain useful."""
    assert providers.provider_failure_category(error) == expected


def test_explicit_provider_error_category_wins_over_ambiguous_message():
    error = providers.ProviderError("HTTP 403: permission denied", category="local_environment")
    assert providers.provider_failure_category(error) == "local_environment"


def test_generic_permission_words_do_not_invent_a_local_windows_fault():
    """Only an actual OS exception or a distinct socket marker proves local policy."""
    assert providers.provider_failure_category(
        providers.ProviderError("provider says permission denied")) == "unknown"
    assert providers.provider_failure_category(PermissionError(13, "permission denied")) == \
        "local_environment"


def test_request_marks_windows_style_socket_policy_as_local_environment(monkeypatch):
    def forbidden(request, timeout):
        raise urllib.error.URLError(PermissionError(13, "socket access forbidden by local policy"))

    monkeypatch.setattr(providers.urllib.request, "urlopen", forbidden)
    with pytest.raises(providers.ProviderError) as raised:
        providers._request("GET", "https://example.invalid/v1", {}, sleep=lambda _: None)
    assert raised.value.category == "local_environment"
    assert providers.provider_failure_category(raised.value) == "local_environment"


def test_request_marks_http_auth_as_credentials(monkeypatch):
    def unauthorized(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 401, "unauthorized", {}, io.BytesIO(b"bad key"))

    monkeypatch.setattr(providers.urllib.request, "urlopen", unauthorized)
    with pytest.raises(providers.ProviderError) as raised:
        providers._request("GET", "https://example.invalid/v1", {}, sleep=lambda _: None)
    assert raised.value.category == "credentials"


def test_connection_check_exposes_a_typed_failure_without_exposing_a_key(monkeypatch):
    def blocked(*args, **kwargs):
        raise providers.ProviderError("[WinError 10013] socket access forbidden",
                                     category="local_environment")

    monkeypatch.setattr(providers, "_request", blocked)
    checked = providers.OpenAICompatible("https://example.invalid/v1", "model", name="custom").check()
    assert checked["ok"] is False
    assert checked["failure_category"] == "local_environment"
    assert "key" not in checked["error"].casefold()


def test_request_keeps_only_a_safe_explicit_header_request_id(monkeypatch):
    class Response:
        headers = {"X-Request-ID": "req_123:okay", "Authorization": "never-copy-me"}

        def read(self):
            return b'{"id":"chatcmpl-not-a-request-id","model":"m"}'

        def __enter__(self):
            return self

        def __exit__(self, *unused):
            return False

    monkeypatch.setattr(providers.urllib.request, "urlopen", lambda request, timeout: Response())

    response = providers._request("GET", "https://example.invalid/v1", {})

    assert response == {"id": "chatcmpl-not-a-request-id", "model": "m"}
    assert response.request_id == "req_123:okay"
    # The payload carries its attempt count for receipts (a slot, not a dict key).
    assert response.transport_attempts == 1 and "transport_attempts" not in response


def test_safe_response_metadata_rejects_arbitrary_values():
    assert providers._safe_request_id("header\\nvalue") == ""
    assert providers._safe_usage({
        "prompt_tokens": True, "completion_tokens": -1,
        "total_tokens": {"nested": "raw provider payload"},
    }) == {}


def test_openai_reply_carries_safe_response_header_metadata(monkeypatch, vault):
    from resource_librarian.delivery_trace import DeliveryTrace, read_trace

    class Response:
        headers = {"request-id": "req-end-to-end"}

        def read(self):
            return (b'{"id":"chatcmpl-not-a-request-id","model":"m",'
                    b'"usage":{"prompt_tokens":3,"completion_tokens":2},'
                    b'"choices":[{"finish_reason":"stop",'
                    b'"message":{"content":"ok"}}]}')

        def __enter__(self):
            return self

        def __exit__(self, *unused):
            return False

    monkeypatch.setattr(providers.urllib.request, "urlopen", lambda request, timeout: Response())

    trace = DeliveryTrace(vault)
    trace.begin_turn("wire-test", "")
    prepared = [{"role": "tool", "tool_call_id": "reused", "content": content,
                 "_delivery_call_id": f"tool-{i}"} for i, content in enumerate(("first", "other"))]
    messages = [{key: value for key, value in message.items() if key != "_delivery_call_id"}
                for message in prepared]
    provider = providers.OpenAICompatible("https://example.invalid/v1", model="m")
    with trace.track_transport(prepared):
        reply = provider.chat("private prompt", messages, [])
    with trace.track_transport(prepared):
        provider.chat("private prompt", messages[1:], [])
    with trace.track_transport(prepared):
        provider.chat("private prompt", list(reversed(messages)), [])

    assert reply.model == "m" and reply.stop == "stop"
    assert reply.usage == {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5}
    assert reply.request_id == "req-end-to-end"
    rows = [row for row in read_trace(vault, turn_id="wire-test") if row["t"] == "transport"]
    assert [row["outcome"] for row in rows] == ["rendered", "attempted", "response_received", "decoded"] * 3
    first, second, third = [row for row in rows if row["outcome"] == "attempted"]
    assert first["wire_bytes"] and first["wire_fp"] == rows[2]["wire_fp"]
    assert [call["call_id"] for call in first["wire_calls"]] == ["tool-0", "tool-1"]
    assert first["wire_calls"][0]["fp"] != first["wire_calls"][1]["fp"]
    assert [call["call_id"] for call in second["wire_calls"]] == ["tool-1"]
    assert [call["outcome"] for call in second["wire_attribution"]] == ["omitted", "exact"]
    assert all(call["reordered"] for call in third["wire_calls"])
    assert "private prompt" not in str(rows)


def test_terminal_trace_distinguishes_transformed_ambiguous_and_unsupported_results(monkeypatch, vault):
    from io import BytesIO
    from resource_librarian.delivery_trace import DeliveryTrace, read_trace

    monkeypatch.setattr(providers.urllib.request, "urlopen", lambda request, timeout: BytesIO(
        b'{"model":"m","choices":[{"message":{"content":"ok"}}]}'))
    trace = DeliveryTrace(vault)
    trace.begin_turn("wire-attribution", "")
    provider = providers.OpenAICompatible("https://example.invalid/v1", model="m")

    transformed = [{"role": "tool", "tool_call_id": "call-a", "content": "prepared",
                    "_delivery_call_id": "internal-a"}]
    with trace.track_transport(transformed):
        provider.chat("", [{"role": "tool", "tool_call_id": "call-a", "content": "rendered"}], [])

    ambiguous = [
        {"role": "tool", "tool_call_id": "same", "content": "first", "_delivery_call_id": "internal-b"},
        {"role": "tool", "tool_call_id": "same", "content": "second", "_delivery_call_id": "internal-c"},
    ]
    with trace.track_transport(ambiguous):
        provider.chat("", [{"role": "tool", "tool_call_id": "same", "content": "replacement"}], [])

    rows = [row for row in read_trace(vault, turn_id="wire-attribution")
            if row.get("t") == "transport" and row.get("outcome") == "attempted"]
    assert [row["wire_attribution"][0]["outcome"] for row in rows[:1]] == ["transformed"]
    assert [row["outcome"] for row in rows[1]["wire_attribution"]] == ["ambiguous", "ambiguous"]
    assert trace._attribute_wire([("call-a", "prepared", "internal-a")], None)[0]["outcome"] == "unsupported"


def test_anthropic_terminal_trace_attributes_repacked_tool_results_individually(monkeypatch, vault):
    """Anthropic's user/tool_result envelope keeps per-result attribution after omission and transformation."""
    import json

    from resource_librarian.delivery_trace import DeliveryTrace, read_trace

    bodies = []

    class Response:
        headers = {}

        def __init__(self, body):
            self.body = body

        def read(self):
            return json.dumps(self.body).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *unused):
            return False

    def terminal(request, timeout):
        bodies.append(json.loads(request.data))
        return Response({"model": "claude-test", "stop_reason": "end_turn",
                         "content": [{"type": "text", "text": "received"}],
                         "usage": {"input_tokens": 4, "output_tokens": 2}})

    monkeypatch.setattr(providers.urllib.request, "urlopen", terminal)
    trace = DeliveryTrace(vault)
    trace.begin_turn("anthropic-result-attribution", "")
    prepared = [
        {"role": "tool", "tool_call_id": "use-a", "name": "read_note", "content": "alpha",
         "_delivery_call_id": "internal-a"},
        {"role": "tool", "tool_call_id": "use-b", "name": "read_note", "content": "beta",
         "_delivery_call_id": "internal-b"},
        {"role": "tool", "tool_call_id": "use-c", "name": "read_note", "content": "gamma",
         "_delivery_call_id": "internal-c"},
    ]
    rendered_input = [
        {key: value for key, value in prepared[1].items() if key != "_delivery_call_id"}
        | {"content": "beta changed"},
        {key: value for key, value in prepared[2].items() if key != "_delivery_call_id"},
    ]
    provider = providers.Anthropic(model="claude-test", key_env="",
                                   base_url="https://example.invalid/v1")

    with trace.track_transport(prepared):
        reply = provider.chat("", rendered_input, [])

    assert reply.text == "received"
    assert bodies[0]["messages"] == [{"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "use-b", "content": "beta changed"},
        {"type": "tool_result", "tool_use_id": "use-c", "content": "gamma"}]}]
    attempted = next(row for row in read_trace(vault, turn_id="anthropic-result-attribution")
                     if row.get("t") == "transport" and row.get("outcome") == "attempted")
    assert [(row["call_id"], row["outcome"]) for row in attempted["wire_attribution"]] == [
        ("internal-a", "omitted"), ("internal-b", "transformed"), ("internal-c", "exact")]
    assert [row["call_id"] for row in attempted["wire_calls"]] == ["internal-c"]
    trace_json = json.dumps(attempted)
    assert all(value not in trace_json for value in ("alpha", "beta", "gamma", "beta changed"))


@pytest.mark.parametrize(("mode", "expected"), [
    ("prevented", ["rendered", "prevented"]),
    ("invalid_response", ["rendered", "attempted", "response_received"]),
])
def test_terminal_trace_distinguishes_gate_refusal_from_undecodable_response(vault, monkeypatch, mode, expected):
    from io import BytesIO
    from resource_librarian.delivery_trace import DeliveryTrace, read_trace

    class Gate:
        def before(self, *args):
            raise RuntimeError("gate refusal")

    calls = []
    monkeypatch.setattr(providers, "_GATE", Gate() if mode == "prevented" else None)
    monkeypatch.setattr(providers.urllib.request, "urlopen",
                        lambda request, timeout: calls.append(request) or BytesIO(b"{"))
    trace = DeliveryTrace(vault)
    trace.begin_turn("wire-state", "")
    with trace.track_transport([]), pytest.raises((RuntimeError, ValueError)):
        providers._request("POST", "https://example.invalid/v1", {}, {"messages": []}, retries=())
    rows = [row for row in read_trace(vault, turn_id="wire-state") if row["t"] == "transport"]
    assert [row["outcome"] for row in rows] == expected
    assert len(calls) == (mode == "invalid_response")

