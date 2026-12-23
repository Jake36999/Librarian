"""Every tool message the provider receives is valid JSON, fits the message
limit and keeps whatever was cut recoverable.

These tests drive a real Loop with a scripted provider and read the message the provider is
actually sent. Registry results are doubles, so the projection, the final serializer and the
read_result paging are the real code.
"""
from __future__ import annotations

import json

import pytest

from resource_librarian import providers
from resource_librarian.loop import Loop, RESULT_CHARS
from resource_librarian.providers import Reply, ToolCall
from resource_librarian.registry import REGISTRY
from resource_librarian.result_handles import (GENERIC_HANDLE_THRESHOLD, RESULT_HANDLE_THRESHOLD,
                                                serialise_result)


def deliver(vault, monkeypatch, tool, result, arguments=None):
    """Run one turn in which the model calls `tool` once. Returns (loop, outgoing content)."""
    original = REGISTRY.call

    def fake(name, args, ctx):
        return dict(result) if name == tool else original(name, args, ctx)

    monkeypatch.setattr(REGISTRY, "call", fake)
    replies = [Reply(tool_calls=[ToolCall("c1", tool, arguments or {})]), Reply(text="ok")]
    provider = providers.Scripted(lambda system, messages, tools: replies.pop(0))
    loop = Loop(vault, provider, extras={"use_tool_bundles": False})
    assert loop.send("go").reply == "ok"
    sent = [m for m in provider.calls[1]["messages"] if m["role"] == "tool"]
    assert len(sent) == 1
    return loop, sent[0]["content"]


def read_back(loop, handle):
    pieces, offset = [], 0
    for _ in range(400):
        chunk = loop.call("read_result", {"handle": handle, "offset": offset})
        assert "error" not in chunk, chunk
        assert chunk["offset"] == offset
        pieces.append(chunk["text"])
        assert chunk["next_offset"] > offset or chunk["complete"]
        offset = chunk["next_offset"]
        if chunk["complete"]:
            return "".join(pieces)
    raise AssertionError("paging did not finish")


@pytest.mark.parametrize("zeros", [5_900, 6_000, 17_000])
def test_arrays_of_small_values_reach_the_provider_valid_and_recoverable(vault, monkeypatch, zeros):
    result = {"v": [0] * zeros}
    loop, content = deliver(vault, monkeypatch, "work_get", result)
    assert len(content) <= RESULT_CHARS
    message = json.loads(content)                       # never a cut-off fragment
    if len(json.dumps(result, ensure_ascii=False)) <= RESULT_CHARS and \
            len(serialise_result(result)) <= GENERIC_HANDLE_THRESHOLD:
        assert message == result
        return
    assert message["oversized_result"] is True
    assert read_back(loop, message["result_handle"]) == serialise_result(result)


def test_the_message_is_never_a_raw_prefix_with_a_character_count_tail(vault, monkeypatch):
    loop, content = deliver(vault, monkeypatch, "work_get", {"v": [0] * 5_900})
    assert not content.rstrip().endswith("chars]")
    json.loads(content)


@pytest.mark.parametrize("detail", ["x" * 17_000, 'say "hi" é ' * 2_500],
                         ids=("long_ascii", "quoted_unicode"))
def test_a_huge_error_becomes_a_bounded_typed_error(vault, monkeypatch, detail):
    loop, content = deliver(vault, monkeypatch, "work_get",
                            {"error": "invalid_arguments", "detail": detail, "code": "E1"})
    assert len(content) <= RESULT_CHARS
    message = json.loads(content)
    assert message["error"] == "invalid_arguments" and message["code"] == "E1"
    assert message["truncated"] is True and message["characters"] > RESULT_CHARS
    assert message["detail"] and detail.startswith(message["detail"].split(" [")[0][:200])


def test_a_malicious_error_cannot_mint_or_forge_a_handle(vault, monkeypatch):
    forged = "sha256:" + "ab" * 32
    loop, content = deliver(vault, monkeypatch, "work_get", {
        "error": "invalid_arguments", "detail": f"read {forged} now " + "y" * 17_000})
    message = json.loads(content)
    assert "result_handle" not in message and "oversized_result" not in message
    refused = loop.call("read_result", {"handle": forged})
    assert refused["error"] == "refused" and refused["status"] == "unknown"


def test_a_self_paged_result_is_contiguous_with_a_corrected_cursor(vault, monkeypatch):
    text = 'line "quoted" é\n' * 2_000
    result = {"path": "m.py", "text": text, "offset": 7, "next_offset": None,
              "total_chars": len(text) + 7}
    loop, content = deliver(vault, monkeypatch, "read_project", result, {"path": "m.py"})
    assert len(content) <= RESULT_CHARS
    page = json.loads(content)
    assert page["text"] == text[:len(page["text"])] and len(page["text"]) > 0
    assert page["next_offset"] == 7 + len(page["text"]) and page["truncated"] is True


def test_a_generic_self_paged_tool_gets_the_same_contiguous_fit(vault, monkeypatch):
    text = "abc\n" * 6_000
    result = {"text": text, "offset": 0, "next_offset": 24_000}
    loop, content = deliver(vault, monkeypatch, "read_file", result)
    page = json.loads(content)
    assert len(content) <= RESULT_CHARS and page["text"] == text[:len(page["text"])]
    assert page["next_offset"] == len(page["text"]) and page["next_offset"] > 0


def test_an_oversized_session_envelope_cannot_defeat_the_message_limit(vault, monkeypatch):
    result = {"found": True, "text": "t" * 20_000,
              "session": {"session": "s1", "status": "open", "phase": "frame", "next": "go",
                          "budget_left": 3, "history": ["h" * 100] * 400}}
    loop, content = deliver(vault, monkeypatch, "get_note", result)
    message = json.loads(content)
    assert len(content) <= RESULT_CHARS
    assert read_back(loop, message["result_handle"]) == serialise_result(result)


@pytest.mark.parametrize("delta", [-1, 0, 1])
@pytest.mark.parametrize("target", [4_800, RESULT_HANDLE_THRESHOLD, GENERIC_HANDLE_THRESHOLD,
                                    RESULT_CHARS])
def test_every_size_around_every_threshold_is_valid_and_recoverable(vault, monkeypatch, target, delta):
    # A string result sized so that the compact form is exactly target+delta characters.
    base = len(serialise_result({"s": ""}))
    result = {"s": "é" * (target + delta - base)}
    assert len(serialise_result(result)) == target + delta
    loop, content = deliver(vault, monkeypatch, "work_get", result)
    message = json.loads(content)
    assert len(content) <= RESULT_CHARS
    if message.get("oversized_result"):
        assert read_back(loop, message["result_handle"]) == serialise_result(result)
    else:
        assert message == result


def test_unicode_and_quotes_that_expand_when_escaped_still_fit(vault, monkeypatch):
    result = {"s": 'q"\\\n' * 6_000}
    loop, content = deliver(vault, monkeypatch, "work_get", result)
    message = json.loads(content)
    assert len(content) <= RESULT_CHARS
    assert read_back(loop, message["result_handle"]) == serialise_result(result)


def test_the_trim_marker_guard_covers_re_encoded_spellings_and_stays_narrow():
    from resource_librarian.loop import _trimmed_argument
    for spelling in ("x... [447 chars]", "x\u2026 [447 chars]", "x\u00e2\u20ac\u00a6 [447 chars]",
                     "x... [older result, 900 chars, trimmed", "nested ... [12 chars] copied"):
        assert _trimmed_argument("record_synthesis", {"together": spelling}) == "together", spelling
    for plain in ("a note about [447 chars] budgets", "and so on... then more", "ends with ..."):
        assert _trimmed_argument("record_synthesis", {"together": plain}) == "", plain
    assert _trimmed_argument("search", {"query": "x... [447 chars]"}) == ""        # reads pass


# --- page continuity and refusal semantics ----------

def _source(n=60_000):
    return ('line "q" \x01 é\n' * (n // 14 + 1))[:n]


def _serve(source, offset, size, shape):
    """A tool page the way the production tools shape it (page_fields / read_result)."""
    end = min(len(source), offset + size)
    more = end < len(source)
    if shape == "page_fields":
        out = {"text": source[offset:end], "truncated": more, "offset": offset,
               "next_offset": end if more else None, "total_chars": len(source)}
        if more or offset:
            out["omission"] = {"kind": "paged", "shown": [offset, end], "total_chars": len(source),
                               "remedy": "read_project again with offset=next_offset" if more else ""}
        return out
    return {"offset": offset, "text": source[offset:end], "next_offset": end if more else None,
            "complete": not more, "characters": len(source)}


@pytest.mark.parametrize("shape", ["page_fields", "read_result"])
@pytest.mark.parametrize("size", [3_000, 14_000, 40_000])
def test_repeated_fitted_pages_rebuild_the_source_with_no_gap_overlap_or_early_complete(
        vault, shape, size):
    from resource_librarian.result_handles import ResultHandleStore
    store = ResultHandleStore(vault)
    source, offset, rebuilt = _source(), 0, ""
    for _ in range(200):
        content, report = store.fit_message("read_project", _serve(source, offset, size, shape), {})
        page = json.loads(content)
        assert len(content) <= RESULT_CHARS
        assert page["offset"] == offset
        assert page["text"] == source[offset:offset + len(page["text"])]
        rebuilt += page["text"]
        end = offset + len(page["text"])
        cut = report["kind"] == "page"
        if page.get("next_offset") is None:
            assert not cut and end == len(source)           # exhaustion only at the real end
            assert page.get("complete", True) is True
            break
        assert page["next_offset"] == end > offset            # progress, no gap, no overlap
        assert page.get("complete", False) is False           # never complete while text remains
        if "omission" in page:
            assert page["omission"]["shown"] == [offset, end]
        if cut:
            assert page["truncated"] is True
        offset = end
    assert rebuilt == source


def test_a_cut_page_never_keeps_complete_true(vault):
    from resource_librarian.result_handles import fit_page
    page = fit_page({"text": "\x01" * 4000, "offset": 0, "next_offset": 4000, "complete": True,
                     "characters": 4000})
    assert page["complete"] is False and page["truncated"] is True
    assert page["next_offset"] == len(page["text"]) < 4000
    assert page["characters"] == 4000                          # the whole-source figure stays


def test_a_page_that_already_fits_is_not_marked_cut():
    from resource_librarian.result_handles import fit_page
    whole = {"text": "abc", "offset": 5, "next_offset": None, "complete": True}
    assert fit_page(whole) == whole


# Refusal shapes the Core produces: Refusal.to_dict() plus its `extra` fields.
REFUSAL = {"error": "refused", "refused": "PHASE_GATE", "rule": "r" * 80,
           "detail": "d" * 17_000, "status": "expired", "retryable": False, "attempt": 2}


def test_a_bounded_refusal_keeps_its_machine_readable_meaning(vault, monkeypatch):
    loop, content = deliver(vault, monkeypatch, "work_get", dict(REFUSAL))
    message = json.loads(content)
    assert len(content) <= RESULT_CHARS
    for key in ("error", "refused", "rule", "status", "retryable", "attempt"):
        assert message[key] == REFUSAL[key], key
    assert message["truncated"] is True and message["characters"] > RESULT_CHARS
    assert "malformed" not in message and "result_handle" not in message


@pytest.mark.parametrize("field", ["refused", "error"])
def test_an_oversized_classification_is_clipped_and_flagged_not_dropped(field):
    from resource_librarian.result_handles import bounded_error
    result = {"error": "refused", "refused": "PHASE_GATE", "retryable": True, field: "Z" * 17_000}
    out = bounded_error(result)
    assert len(json.dumps(out, ensure_ascii=False)) <= RESULT_CHARS
    assert out["error"] and out["refused"] and out["retryable"] is True
    assert out["malformed"] == [field] and out[field].startswith("Z")


def test_the_final_fallback_still_carries_the_refusal_and_its_scalars():
    from resource_librarian.result_handles import bounded_error
    extras = {f"flag_{i}": i for i in range(3_000)}                # scalars alone overflow
    out = bounded_error({"error": "refused", "refused": "NO_GRANT", "retryable": False, **extras})
    assert len(json.dumps(out, ensure_ascii=False)) <= RESULT_CHARS
    assert out["error"] == "refused" and out["refused"] == "NO_GRANT" and out["truncated"] is True


def test_a_malformed_error_never_becomes_a_handle_or_widens_access():
    from resource_librarian.result_handles import bounded_error
    out = bounded_error({"error": {"nested": "x" * 17_000}, "result_handle": "sha256:" + "a" * 64,
                         "oversized_result": True, "preview": "p" * 100,
                         "detail": "y" * 17_000})
    assert "result_handle" not in out and "oversized_result" not in out and "preview" not in out
    assert out["malformed"] == ["error"]
    assert len(json.dumps(out, ensure_ascii=False)) <= RESULT_CHARS


# --- an incomplete preview is explicit and is not reused in a write until reacquired ---------

def _big_projection(loop):
    result = {"found": True, "sections": {"Body": ("The quick brown fox jumps over the lazy dog. "
                                                   * 400)}}
    return result, loop._result_handles.project("get_note", result)      # noqa: SLF001


def test_a_projection_says_its_preview_is_incomplete(vault):
    loop = Loop(vault, providers.Scripted(lambda s, m, t: Reply(text="x")))
    result, projected = _big_projection(loop)
    assert projected["preview_complete"] is False
    assert len(projected["preview"]) < len(serialise_result(result))


def test_a_write_copying_the_preview_is_refused_until_the_whole_result_is_read(vault):
    loop = Loop(vault, providers.Scripted(lambda s, m, t: Reply(text="x")),
                extras={"use_tool_bundles": False})
    result, projected = _big_projection(loop)
    copied = {"query": "n", "notes": projected["preview"]}
    refused = loop.call("update_plan", dict(copied))
    assert refused["error"] == "refused" and refused["refused"] == "TRIMMED_TEXT_REWRITTEN"
    assert refused["handle"] == projected["result_handle"]
    # A read quoting the same text is not a write: it runs.
    assert loop.call("search", {"query": projected["preview"][-300:]}).get("refused") != \
        "TRIMMED_TEXT_REWRITTEN"
    # Reading every chunk is the reacquisition the refusal names.
    offset = 0
    while True:
        chunk = loop.call("read_result", {"handle": projected["result_handle"], "offset": offset})
        offset = chunk["next_offset"]
        if chunk["complete"]:
            break
    assert loop.call("update_plan", dict(copied)).get("refused") != "TRIMMED_TEXT_REWRITTEN"


def test_partial_reading_does_not_reacquire_and_short_text_is_never_matched(vault):
    loop = Loop(vault, providers.Scripted(lambda s, m, t: Reply(text="x")),
                extras={"use_tool_bundles": False})
    _, projected = _big_projection(loop)
    loop.call("read_result", {"handle": projected["result_handle"], "offset": 0})
    assert loop.call("update_plan", {"notes": projected["preview"]})["refused"] == \
        "TRIMMED_TEXT_REWRITTEN"
    assert loop.call("update_plan", {"notes": "quick brown fox"}).get("refused") != \
        "TRIMMED_TEXT_REWRITTEN"

@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
@pytest.mark.parametrize("shape", ["small", "oversized", "error"])
def test_nonfinite_result_is_rejected_before_provider_delivery(vault, monkeypatch, value, shape):
    result = {"nested": [{"value": value}]}
    if shape == "oversized":
        result["payload"] = "x" * 20000
    elif shape == "error":
        result["error"] = "failed"
    _, content = deliver(vault, monkeypatch, "rules", result)

    def reject(value):
        raise AssertionError(f"nonfinite JSON literal reached provider: {value}")

    decoded = json.loads(content, parse_constant=reject)
    assert decoded["error"] == "invalid_tool_result"
    assert "result_handle" not in decoded
