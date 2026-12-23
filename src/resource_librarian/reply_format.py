"""How a work-role call asks for its reply: the one shared decision.

Structured output (provider JSON mode) is ON for machine-facing roles, which answer an agent
and not a person. The reviewed model record holds the capability (`structured_output`:
true / false / unknown); the role holds the use, kept in the library's config:

    [structured_output]
    clerk = "preferred"      # required | preferred | off

* required  - a rejection of `response_format` raises: that is contract drift, not a downgrade.
* preferred - a rejection that names `response_format` / `json` is resent once without it,
              and a `structured_output_fallback` event records role and model.
* off       - never sent. The Lead plans in prose, so it ships off.

The record is checked in the runtime (`model_invocation.json_reply_allowed`): `false` never
sends, `unknown` and `true` send, and a request with tools never sends. `reply_object` stays
the fallback for routes that do not honour JSON mode. Both `WorkService.call` and the
qualification probes use `reply_format_for`, so a model is qualified in the format the work uses.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

MODES = ("required", "preferred", "off")
DEFAULT_STRUCTURED_OUTPUT = {"clerk": "preferred", "scribe": "preferred", "research_helper": "preferred",
                             "oracle": "preferred", "repair": "preferred", "lead": "off"}


@dataclass(frozen=True)
class ReplyFormat:
    json_reply: bool        # ask the provider for a JSON object
    mode: str               # the role's configured mode
    may_fall_back: bool     # a rejection may be resent once without it


def checked_structured_output_mode(value: Any, where: str = "[structured_output]") -> str:
    mode = str(value or "").strip().casefold()
    if mode not in MODES:
        raise ValueError(f"{where} is one of {', '.join(MODES)}")
    return mode


def structured_output_mode(config: dict[str, Any], role: str) -> str:
    """The role's configured mode; a role the section does not name is off."""
    section = (config or {}).get("structured_output")
    if not isinstance(section, dict) or not str(section.get(role) or "").strip():
        return "off"
    return checked_structured_output_mode(section.get(role), f"[structured_output] {role}")


def reply_format_for(role: str, route: Any, config: dict[str, Any], *, tools: bool = False) -> ReplyFormat:
    """What to send for one work-role call on one route, and whether a rejection may fall back.

    ``route`` is accepted for the contract (the decision is per route); the reviewed record is
    consulted by the runtime, which owns the plan's matched expectation."""
    mode = structured_output_mode(config, role)
    if mode == "off" or tools:
        return ReplyFormat(False, mode, False)
    return ReplyFormat(True, mode, mode == "preferred")


def runtime_forbids_json(runtime: Any, provider: Any) -> bool:
    """True when the reviewed record for this route says structured_output is false."""
    expectation = runtime.binding_for(provider).expectation
    return expectation is not None and expectation.capability("structured_output") == "false"


def send_with_format(fmt: ReplyFormat, role: str, model: str, send: Any) -> tuple[Any, bool]:
    """Run ``send(json_reply)`` under the shared rule; returns (reply, fell_back).

    A refusal naming the JSON request is resent once without it for a preferred role and
    raises for a required one, exactly as ``WorkService.call`` does."""
    from .providers import ProviderError
    from .work_ledger import WorkError
    try:
        return send(fmt.json_reply), False
    except ProviderError as exc:
        if not (fmt.json_reply and is_format_rejection(exc)):
            raise
        if not fmt.may_fall_back:
            raise WorkError(f"WORK_STRUCTURED_OUTPUT_REJECTED: {role} requires JSON mode and {model} "
                            f"refused it") from exc
        return send(False), True


def is_format_rejection(error: BaseException) -> bool:
    """A provider refusal that names the JSON request (a 4xx saying `response_format` / `json`)."""
    status = getattr(error, "status_code", None)
    if isinstance(status, int) and status >= 500:
        return False
    text = str(error).casefold()
    return "response_format" in text or "json" in text
