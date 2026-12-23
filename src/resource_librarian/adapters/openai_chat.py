"""Trusted rendering/parsing for OpenAI-compatible chat, separated from transport/auth.

This adapter exists so that the wire format (request body construction and
response parsing) can be tested and evolved independently of the HTTP
transport and authentication logic that lives in the provider layer.
"""

from __future__ import annotations

import json
from typing import Any

from ..providers import (
    OutputBudgetError,
    Reply,
    ToolCall,
    _safe_request_id,
    _safe_usage,
    synthetic_call_id,
)


def chat_url(base_url: str) -> str:
    """The one place a chat-completions URL is built (ADAPT-06): every
    OpenAI-compatible caller goes through an approved transport."""
    return base_url.rstrip("/") + "/chat/completions"


def embeddings_url(base_url: str) -> str:
    """The one place an embeddings URL is built (ADAPT-06)."""
    return base_url.rstrip("/") + "/embeddings"


# How a configured reasoning effort is expressed for models whose own level set differs from
# the gateway's seven values. Measured on DeepInfra 2026-12-03 (n=1 per setting).
# Only an explicitly configured effort is
# rewritten; an unset effort still sends nothing. Keys are exact model ids, case-folded.
#   GLM-5.3: `none`, `reasoning.enabled:false` and `enable_thinking:false` each put the working
#     into `content`; `minimal` gave a bare answer with 0 reasoning tokens.
#   GLM-5.3-Flash: `none` alone or `enable_thinking:false` alone still reasoned; both together
#     gave 0 reasoning tokens.
#   gpt-oss: the maker documents low / medium / high only; `none` behaved like `low` (20b).
EFFORT_WIRE: dict[str, dict[str, tuple[str, dict[str, Any]]]] = {
    "zai-org/glm-5.3": {"none": ("minimal", {})},
    "zai-org/glm-5.3-flash": {"none": ("none", {"enable_thinking": False})},
    "openai/gpt-oss-20b": {"none": ("low", {})},
    "openai/gpt-oss-120b": {"none": ("low", {})},
}


def effort_on_wire(model: str, effort: str | None) -> tuple[str, dict[str, Any]]:
    """(reasoning_effort to send, chat_template_kwargs to send) for a configured effort."""
    if not effort:
        return "", {}
    wire, kwargs = EFFORT_WIRE.get(str(model or "").casefold(), {}).get(effort, (effort, {}))
    return wire, dict(kwargs)


def estimated_reasoning_tokens(reasoning: Any) -> int:
    """A rough token count for returned reasoning text (characters / 4, rounded up), for
    providers whose usage reports none. Always stored as ``reasoning_tokens_estimated``,
    never as ``reasoning_tokens``: an estimate must not be shown as a count."""
    return -(-len(reasoning) // 4) if isinstance(reasoning, str) and reasoning else 0


class OpenAIChatAdapter:
    """Stateless adapter that builds request bodies and parses responses."""

    @staticmethod
    def wire_messages(system: str, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = [{"role": "system", "content": system}] if system else []
        for m in messages:
            if m["role"] == "assistant" and m.get("tool_calls"):
                assistant = {"role": "assistant", "content": m.get("content") or None,
                             "tool_calls": [{"id": c["id"], "type": "function",
                                             "function": {"name": c["name"],
                                                          "arguments": json.dumps(c["arguments"])}}
                                            for c in m["tool_calls"]]}
                # ``reasoning_content`` is a provider continuation field, not
                # generic system context. Render it only on the exact
                # assistant tool-call message that produced it.
                if isinstance(m.get("reasoning_content"), str) and m["reasoning_content"]:
                    assistant["reasoning_content"] = m["reasoning_content"]
                out.append(assistant)
            elif m["role"] == "tool":
                out.append({"role": "tool", "tool_call_id": m["tool_call_id"],
                            "content": m["content"]})
            else:
                out.append({"role": m["role"], "content": m.get("content") or ""})
        return out

    @staticmethod
    def render(
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[Any],
        max_tokens: int = 4096,
        temperature: float | None = None,
        reasoning_effort: str | None = None,
        no_replacement: bool = False,
        response_format: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Build the exact JSON body for a chat completion request.

        Key order is deliberately maintained: model, max_tokens, messages,
        then temperature (if not None), then tools (if any), then
        reasoning_effort (if set - the OpenAI-compatible field DeepInfra documents:
        none, minimal, low, medium, high, xhigh, max; omitted means the model's default;
        rewritten per model by ``EFFORT_WIRE``), then chat_template_kwargs (only when
        ``EFFORT_WIRE`` needs it), then no_replacement (DeepInfra only: a deprecated model
        id fails with 404 instead of being served silently by its replacement).
        """
        body: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "messages": OpenAIChatAdapter.wire_messages(system, messages),
        }
        if temperature is not None:
            body["temperature"] = temperature
        if tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.parameters,
                    },
                }
                for t in tools
            ]
        effort, template_kwargs = effort_on_wire(model, reasoning_effort)
        if effort:
            body["reasoning_effort"] = effort
        if template_kwargs:
            body["chat_template_kwargs"] = template_kwargs
        if no_replacement:
            body["no_replacement"] = True
        if response_format:
            # Native JSON mode (``{"type": "json_object"}``); added last so every existing
            # body keeps its key order.
            body["response_format"] = dict(response_format)
        return body

    @staticmethod
    def parse(
        reply: dict[str, Any], request_id_source: Any = None
    ) -> Reply:
        """Parse an OpenAI-compatible chat completion response into a Reply.

        ``request_id_source``, when given, is used to extract the request id
        via ``_safe_request_id``; otherwise the ``reply`` dict itself is used.
        """
        choice = (reply.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        calls: list[ToolCall] = []
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            try:
                arguments = json.loads(function.get("arguments") or "{}")
            except json.JSONDecodeError:
                arguments = {"_unparsed": function.get("arguments")}
            calls.append(
                ToolCall(
                    str(call.get("id") or synthetic_call_id()),
                    str(function.get("name") or ""),
                    arguments if isinstance(arguments, dict) else {},
                )
            )
        text = message.get("content") if isinstance(message.get("content"), str) else ""
        # A missing response identity must remain missing.  Substituting the
        # requested model would turn absence into a false match in the
        # invocation runtime's exact-route evidence.
        observed_model = str(reply.get("model") or "")
        stop = str(choice.get("finish_reason") or "")
        usage = _safe_usage(reply.get("usage"))
        request_id = _safe_request_id(
            getattr(request_id_source if request_id_source is not None else reply, "request_id", "")
        )
        reasoning = message.get("reasoning_content")
        # Only alongside a reported usage that lacks a count; no usage stays no usage.
        if usage and "reasoning_tokens" not in usage:
            estimate = estimated_reasoning_tokens(reasoning)
            if estimate:
                usage["reasoning_tokens_estimated"] = estimate
        if not text and not calls and stop == "length":
            raise OutputBudgetError(
                observed_model=observed_model,
                stop_reason=stop,
                usage=usage,
                request_id=request_id,
            )
        return Reply(
            text,
            calls,
            observed_model,
            stop,
            usage,
            request_id,
            reasoning if calls and isinstance(reasoning, str) else "",
        )
