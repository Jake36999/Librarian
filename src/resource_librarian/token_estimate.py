"""One local token estimate for every budget that needs one (FND-15).

The loop's context budget, the per-profile token budget (agent_runtime) and the dollar
reservation before a call (usage_log.estimate_call_usd) used to estimate tokens three ways:
one token per three characters, one per four, and one per three with tool headroom. A
reservation sized at four characters per token could then admit a call the context budget
sized at three would have refused. They now share these functions.

The estimate deliberately errs high: one token per three characters of compact JSON, and 25%
more for tool definitions, whose JSON schemas tokenize densely. A provider's own tokenizer,
where the loop can ask for it, replaces the estimate; nothing here is an exact count.
"""
from __future__ import annotations

import json
import math
from typing import Any

CHARS_PER_TOKEN = 3
TOOL_SCHEMA_HEADROOM = 1.25


def text_tokens(chars: int | str) -> int:
    """Tokens for ``chars`` characters (or a string), at least one."""
    count = len(chars) if isinstance(chars, str) else max(0, int(chars))
    return max(1, math.ceil(count / CHARS_PER_TOKEN))


def value_tokens(value: Any) -> int:
    """Tokens for a JSON-serialisable value, as compact JSON."""
    try:
        text = json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))
    except (TypeError, ValueError):
        text = str(value)
    return text_tokens(text)


def with_tool_headroom(tokens: int) -> int:
    """Tool-definition tokens with the schema headroom, rounded up."""
    return math.ceil(max(0, int(tokens)) * TOOL_SCHEMA_HEADROOM)
