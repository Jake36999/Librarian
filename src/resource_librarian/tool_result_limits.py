"""Core result bounds that must work whether optional MCP is installed or not."""

from __future__ import annotations


MAX_EXTERNAL_RESULT = 24_000
MIN_EXTERNAL_RESULT = 8_000


def external_result_limit(context_tokens: int | None) -> int:
    """Bound external results using the active route's declared window."""
    if type(context_tokens) is not int or context_tokens <= 131_072:
        return MAX_EXTERNAL_RESULT
    return min(160_000, context_tokens * 12 // 100)
