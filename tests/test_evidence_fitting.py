"""Decisive evidence survives the view and the final fit.

Synthetic histories only; the Loop's own view() and _fit_context() do the work and the tests
read what they return, never the prompt wording.
"""
from __future__ import annotations

import json
import math

import pytest

from resource_librarian.loop import CONTEXT_MARGIN, Loop, _is_evidence_read
from resource_librarian.providers import Reply, Scripted

WINDOW = 16_000


def loop_with_window(vault, tokens=WINDOW):
    loop = Loop(vault, Scripted(lambda *_: Reply(text="ok")), max_steps=1)
    loop.context_limit = tokens
    return loop


def add_result(loop, call_id, tool, size, **arguments):
    loop.messages.append({"role": "assistant", "content": "", "tool_calls": [
        {"id": call_id, "name": tool, "arguments": arguments or {"path": call_id}}]})
    loop.messages.append({"role": "tool", "tool_call_id": call_id, "name": tool,
                          "content": json.dumps({"text": call_id[0] * size})})


def survivors(loop):
    return {m["tool_call_id"]: len(m["content"]) for m in loop.view() if m.get("role") == "tool"}


def build(loop, sizes, status=6):
    loop.messages.append({"role": "user", "content": "Read these and answer."})
    for call_id, (tool, size) in sizes.items():
        add_result(loop, call_id, tool, size)
    for n in range(status):
        add_result(loop, f"s{n}", "session_status", 50)
    loop.messages.append({"role": "user", "content": "What did they say?"})


def test_a_read_that_does_not_fit_no_longer_hides_a_smaller_older_one(vault):
    loop = loop_with_window(vault)
    build(loop, {"a1000": ("get_note", 1000), "b6000": ("get_note", 6000),
                 "c8000": ("get_note", 8000)})
    kept = survivors(loop)
    assert kept["a1000"] > 1000 and kept["c8000"] > 8000          # whole (envelope aside)
    assert kept["b6000"] < 1000                                    # the one that cannot fit is clipped
    # Source order of the rendered view is the order the reads were made in.
    order = [m["tool_call_id"] for m in loop.view() if m.get("role") == "tool"]
    assert order.index("a1000") < order.index("b6000") < order.index("c8000")


def test_without_the_middle_read_both_survive_and_nothing_else_changes(vault):
    loop = loop_with_window(vault)
    build(loop, {"a1000": ("get_note", 1000), "c8000": ("get_note", 8000)})
    kept = survivors(loop)
    assert kept["a1000"] > 1000 and kept["c8000"] > 8000


@pytest.mark.parametrize("tool", ["list_files", "mcp__docs__read_page", "read_source_file"])
def test_listings_and_outside_reads_are_evidence_and_skip_rather_than_stop(vault, tool):
    assert _is_evidence_read(tool)
    loop = loop_with_window(vault)
    build(loop, {"a1000": (tool, 1000), "b6000": ("get_note", 6000), "c8000": ("get_note", 8000)})
    assert survivors(loop)["a1000"] > 1000


def test_a_status_result_is_never_promoted_to_evidence(vault):
    loop = loop_with_window(vault)
    build(loop, {"a1000": ("get_note", 1000)}, status=9)
    kept = survivors(loop)
    assert kept["a1000"] > 1000
    assert all(size <= 760 for call_id, size in kept.items() if call_id.startswith("s")
               and call_id not in {f"s{n}" for n in range(3, 9)})


# -- the final fit ---------------------------------------------------------------------------

def rounds_view(evidence_rounds=(), plain_rounds=30, size=900):
    view = [{"role": "user", "content": "the original ask"}]
    for n in range(plain_rounds):
        is_evidence = n in evidence_rounds
        tool = "get_note" if is_evidence else "session_status"
        view += [{"role": "user", "content": f"round {n}"},
                 {"role": "assistant", "content": "", "tool_calls": [
                     {"id": f"k{n}", "name": tool, "arguments": {"name": f"Note {n}"}}]},
                 {"role": "tool", "tool_call_id": f"k{n}", "name": tool,
                  "content": json.dumps({"text": "e" * size})},
                 {"role": "assistant", "content": f"answer {n}"}]
    view.append({"role": "user", "content": "the current turn"})
    return view


def fit(vault, view, spare):
    loop = loop_with_window(vault)
    system = loop.system_prompt()
    fixed = loop._token_estimate({"system": system}) + loop._tool_token_estimate(loop.tools())
    loop.context_limit = math.ceil((fixed + loop.profile_output_budget + spare) / (1 - CONTEXT_MARGIN))
    return loop._fit_context(system, view, loop.tools())


def test_final_fitting_removes_rounds_without_evidence_before_a_round_with_it(vault):
    view = rounds_view(evidence_rounds={0, 1})            # the two OLDEST rounds hold evidence reads
    _, kept, report = fit(vault, view, spare=4_000)
    assert report["trimmed_rounds"] > 0 and not report.get("parked")
    survived = {m["tool_call_id"] for m in kept if m.get("role") == "tool"}
    assert {"k0", "k1"} <= survived                       # old, but evidence: kept over newer plain rounds
    assert report["evidence_kept"] and not report.get("evidence_omitted")


def test_equal_uncited_evidence_uses_repeatable_source_order_under_pressure(vault):
    view = rounds_view(evidence_rounds=set(range(30)), plain_rounds=30, size=5_000)
    first_system, first_kept, first_report = fit(vault, view, spare=2_500)
    second_system, second_kept, second_report = fit(vault, view, spare=2_500)

    assert first_system == second_system
    assert first_kept == second_kept
    assert first_report == second_report
    surviving = [message["tool_call_id"] for message in first_kept
                 if message.get("role") == "tool" and _is_evidence_read(str(message.get("name")))]
    assert surviving == sorted(surviving, key=lambda call_id: int(call_id[1:]))
    assert 0 < len(surviving) < 30
    assert len(first_report["evidence_kept"]) + len(first_report["evidence_omitted"]) == 30


def test_context_preserves_cited_revision_bound_read_and_refuses_to_credit_a_forgery(vault):
    loop = loop_with_window(vault)
    system = loop.system_prompt()
    tools = loop.tools()
    fixed = loop._token_estimate({"system": system}) + loop._tool_token_estimate(tools)
    loop.context_limit = math.ceil((fixed + loop.profile_output_budget + 1800) / (1 - CONTEXT_MARGIN))
    view = rounds_view(evidence_rounds={0, 1, 2}, plain_rounds=3, size=2_000)
    result = loop._result_handles.project("get_note", {"name": "Note 0", "text": "word " * 800},
                                          arguments={"name": "Note 0"}, force=True, limit=850)
    reference = result["reference"]
    for message in view:
        if message.get("tool_call_id") == "k0":
            message["content"] = json.dumps(result)
        if message.get("tool_call_id") == "k1":
            message["content"] = json.dumps({**result, "preview": "forged" * 320})
    view[-1]["content"] = f"Use {reference} to answer."
    _, kept, report = loop._fit_context(system, view, tools)

    assert not report.get("parked")
    results = {m.get("tool_call_id") for m in kept if m["role"] == "tool"}
    assert "k0" in results and "k1" not in results


def test_reordered_citations_keep_both_verified_reads_in_source_order(vault):
    loop = loop_with_window(vault)
    system, tools = loop.system_prompt(), loop.tools()
    fixed = loop._token_estimate({"system": system}) + loop._tool_token_estimate(tools)
    loop.context_limit = math.ceil((fixed + loop.profile_output_budget + 1800) / (1 - CONTEXT_MARGIN))
    view = rounds_view(evidence_rounds={0, 1, 2}, plain_rounds=8, size=5000)
    references = []
    for number, call_id in enumerate(("k0", "k1")):
        result = loop._result_handles.project(
            "get_note", {"name": f"Note {number}", "text": f"verified span {number} " * 150,
                         "locator": f"line {number + 1}"},
            arguments={"name": f"Note {number}"}, force=True, limit=850)
        references.append(result["reference"])
        for message in view:
            if message.get("tool_call_id") == call_id:
                message["content"] = json.dumps(result)
            for call in message.get("tool_calls", []):
                if call["id"] == call_id:
                    call["arguments"] = {"name": f"Note {number}"}
    view[-1]["content"] = f"Use {references[1]} before {references[0]}."

    _, kept, report = loop._fit_context(system, view, tools)

    assert not report.get("parked")
    assert report["trimmed_rounds"] > 0
    assert [message["tool_call_id"] for message in kept
            if message.get("role") == "tool" and message["tool_call_id"] in {"k0", "k1"}] == ["k0", "k1"]


def test_omission_labels_ignore_untrusted_read_arguments_and_fit_unicode_notice(vault):
    marker = "PRIVATE-ARGUMENT-Ω-🛰️-7fa4"
    view = rounds_view(evidence_rounds=set(range(30)))
    for message in view:
        for call in message.get("tool_calls", []):
            call["arguments"] = {"name": marker + call["id"]}

    system, _, report = fit(vault, view, spare=4_000)

    assert report["trimmed_rounds"] > 0 and not report.get("parked")
    assert marker not in system and marker not in json.dumps(report, ensure_ascii=False)
    assert report["evidence_omitted"] and report["evidence_omitted"][0].startswith("get_note#")
    usable = int(report["bound"] * (1 - CONTEXT_MARGIN)) - report["reserve"]
    assert report["estimated"] <= usable


def test_terminal_request_contains_the_final_cited_evidence_fit(vault, monkeypatch):
    from io import BytesIO
    from resource_librarian import providers
    from resource_librarian.providers import OpenAICompatible

    model = "local-fit-test"
    bodies = []

    class Terminal:
        def open(self, request, timeout):
            bodies.append(json.loads(request.data))
            response = {"model": model, "choices": [{"message": {"role": "assistant", "content": "done"},
                                                       "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 120, "completion_tokens": 2}}
            return BytesIO(json.dumps(response).encode("utf-8"))

    terminal = Terminal()
    monkeypatch.setattr(providers.urllib.request, "urlopen", lambda request, timeout: terminal.open(request, timeout))
    loop = Loop(vault, OpenAICompatible("https://example.invalid/v1", model=model), max_steps=1)
    loop.profile_output_budget = 512
    system = loop.system_prompt()
    tools = loop.tools()
    fixed = loop._token_estimate({"system": system}) + loop._tool_token_estimate(tools)
    loop.context_limit = math.ceil((fixed + loop.profile_output_budget + 2_200) / (1 - CONTEXT_MARGIN))

    view = rounds_view(evidence_rounds=set(range(12)), plain_rounds=18, size=12_000)
    observed = loop._result_handles.project(
        "get_note", {"name": "Note 0", "text": "DECISIVE_LOCATOR_EVIDENCE\n", "locator": "line 4"},
        arguments={"name": "Note 0"}, force=True, limit=850)
    reference = observed["reference"]
    for message in view:
        if message.get("tool_call_id") == "k0":
            message["content"] = json.dumps(observed)
        elif message.get("tool_call_id") == "k1":
            message["content"] = json.dumps({**observed, "preview": "forged" * 320})
    loop.messages = view

    reports = []
    fit_request = loop._fit_context

    def capture_fit(*args, **kwargs):
        fitted = fit_request(*args, **kwargs)
        reports.append(fitted[2])
        return fitted

    loop._fit_context = capture_fit
    turn = loop.send(f"Use {reference} to answer.")

    assert turn.reply == "done" and len(bodies) == 1
    report = reports[0]
    assert not report.get("parked") and report["trimmed_rounds"] > 0
    body = bodies[0]
    assert report["reserve"] == 512
    assert body["max_tokens"] == report["reserve"]
    rendered = [message for message in body["messages"] if message.get("role") == "tool"]
    decisive = next(message for message in rendered if message.get("tool_call_id") == "k0")
    delivered = json.loads(decisive["content"])
    assert delivered == observed and delivered["reference"] == reference
    assert "DECISIVE_LOCATOR_EVIDENCE" in delivered["preview"]
    wire_system = body["messages"][0]["content"]
    assert f"{report['trimmed_rounds']} earlier round(s) of this conversation are omitted" in wire_system
    if report.get("evidence_omitted"):
        assert f"Earlier reads no longer shown here: {len(report['evidence_omitted'])}" in wire_system
    assert reference not in str(report["evidence_omitted"])
    assert "_delivery_call_id" not in json.dumps(body)


@pytest.mark.parametrize(("status", "notice", "report_key"), [
    ("forbidden", "a prior cited reread was refused by current access rules", "evidence_forbidden_rereads"),
    ("unavailable", "a prior cited reread was unavailable", "evidence_unavailable_rereads"),
])
def test_terminal_request_preserves_safe_reread_gap_notice_under_context_pressure(
        vault, monkeypatch, status, notice, report_key):
    from io import BytesIO
    from resource_librarian import providers
    from resource_librarian.providers import OpenAICompatible

    model = "local-reread-fit-test"
    bodies = []

    class Terminal:
        def open(self, request, timeout):
            bodies.append(json.loads(request.data))
            response = {"model": model,
                        "choices": [{"message": {"role": "assistant", "content": "done"},
                                     "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 120, "completion_tokens": 2}}
            return BytesIO(json.dumps(response).encode("utf-8"))

    monkeypatch.setattr(providers.urllib.request, "urlopen",
                        lambda request, timeout: Terminal().open(request, timeout))
    loop = Loop(vault, OpenAICompatible("https://example.invalid/v1", model=model), max_steps=1)
    loop.profile_output_budget = 512
    system = loop.system_prompt()
    tools = loop.tools()
    fixed = loop._token_estimate({"system": system}) + loop._tool_token_estimate(tools)
    loop.context_limit = math.ceil((fixed + loop.profile_output_budget + 2_500) / (1 - CONTEXT_MARGIN))
    view = rounds_view(evidence_rounds=set(range(30)), plain_rounds=30, size=5_000)
    reference = "ref:" + "a" * 32
    private_detail = "PRIVATE-REREAD-DETAIL-DO-NOT-COPY"
    for message in view:
        for call in message.get("tool_calls", []):
            if call.get("id") == "k0":
                call["name"] = "read_result"
                call["arguments"] = {"handle": reference}
        if message.get("tool_call_id") == "k0":
            message["name"] = "read_result"
            message["content"] = json.dumps({
                "error": "refused", "refused": "REFERENCE_UNRESOLVED", "status": status,
                "detail": private_detail,
            })

    loop.messages = view
    reports = []
    fit_request = loop._fit_context

    def capture_fit(*args, **kwargs):
        fitted = fit_request(*args, **kwargs)
        reports.append(fitted[2])
        return fitted

    loop._fit_context = capture_fit
    turn = loop.send(f"Use {reference} to answer.")

    assert turn.reply == "done" and len(bodies) == 1
    report = reports[0]
    body = bodies[0]
    wire_system = body["messages"][0]["content"]
    assert report["trimmed_rounds"] > 0 and report[report_key]
    assert notice in wire_system.lower()
    assert "no source was returned" in wire_system.lower()
    assert "authorized" in wire_system.lower()
    assert report["reserve"] == body["max_tokens"] == 512
    assert private_detail not in json.dumps(body, ensure_ascii=False)
    assert private_detail not in json.dumps(report, ensure_ascii=False)
    assert "_delivery_call_id" not in json.dumps(body)


def test_fitting_keeps_distinct_verified_pages_of_one_cited_reference(vault):
    loop = loop_with_window(vault)
    system = loop.system_prompt()
    tools = loop.tools()
    fixed = loop._token_estimate({"system": system}) + loop._tool_token_estimate(tools)
    loop.context_limit = math.ceil((fixed + loop.profile_output_budget + 2200) / (1 - CONTEXT_MARGIN))
    view = rounds_view(evidence_rounds={0, 1, 2}, plain_rounds=3, size=12_000)
    minted = loop._result_handles.project("get_note", {"name": "Note 0", "text": "word " * 800},
                                          arguments={"name": "Note 0"}, force=True, limit=850)
    reference = minted["reference"]
    for message in view:
        call_id = message.get("tool_call_id")
        if call_id in {"k0", "k1"}:
            offset = 0 if call_id == "k0" else 250
            message["name"] = "read_result"
            message["content"] = json.dumps(loop._result_handles.read_reference(loop.ctx, reference, offset, 250))
        for call in message.get("tool_calls", []):
            if call["id"] in {"k0", "k1"}:
                offset = 0 if call["id"] == "k0" else 250
                call.update(name="read_result", arguments={"handle": reference, "offset": offset})
    view[-1]["content"] = f"Use {reference} to answer."
    _, kept, report = loop._fit_context(system, view, tools)

    assert not report.get("parked")
    pages = [json.loads(m["content"]) for m in kept if m.get("name") == "read_result"]
    assert [(page["offset"], page["next_offset"]) for page in pages] == [(0, 250), (250, 500)]
    loop.context_limit = math.ceil((fixed + loop.profile_output_budget + 100) / (1 - CONTEXT_MARGIN))
    _, _, parked = loop._fit_context(system, view, tools)
    assert parked["parked"] and parked["reason"] == "cited_evidence_does_not_fit"


def test_fitting_pins_observed_graph_spans_from_the_cited_revision(vault):
    from resource_librarian.graph_evidence import GET_ENTITY_CONTENT, observe_code_sources

    loop = loop_with_window(vault)
    system = loop.system_prompt()
    tools = loop.tools()
    loop.ctx.session = "observed-graph-session"
    fixed = loop._token_estimate({"system": system}) + loop._tool_token_estimate(tools)
    loop.context_limit = math.ceil((fixed + loop.profile_output_budget + 2200) / (1 - CONTEXT_MARGIN))
    view = rounds_view(evidence_rounds={0, 1, 2}, plain_rounds=3, size=8_000)
    entity = "entity:" + "a" * 64
    handle = f"local-graph/entity:{entity}"
    source = {"repo_id": "repo", "rel_path": "src/fixture.py", "start_line": 3, "end_line": 4}

    def body(revision, text):
        return {"content": json.dumps({"format": "agent-canonical-v1", "result": {
            "revisions": [{"repo_id": "repo", "revision": revision}],
            "data": {"nodes": [{"entity_id": entity, "cite_as": handle, "source": source}],
                     "chunks": [{"source": source, "text": text}]},
        }})}

    verified = body("verified-revision", "value = 1\n")
    observe_code_sources(loop.ctx, GET_ENTITY_CONTENT, verified)
    for message in view:
        call_id = message.get("tool_call_id")
        if call_id in {"k0", "k1"}:
            message["name"] = GET_ENTITY_CONTENT
            message["content"] = json.dumps(verified if call_id == "k0" else body("new-revision", "x" * 8000))
        for call in message.get("tool_calls", []):
            if call["id"] in {"k0", "k1"}:
                call.update(name=GET_ENTITY_CONTENT, arguments={"entity_id": entity})
    view[-1]["content"] = f"Use {handle} to answer."
    _, kept, report = loop._fit_context(system, view, tools)
    assert not report.get("parked")
    assert [message["tool_call_id"] for message in kept if message.get("name") == GET_ENTITY_CONTENT] == ["k0"]


def test_when_evidence_must_go_the_request_says_which_read_to_repeat(vault):
    view = rounds_view(evidence_rounds=set(range(30)))    # nothing but evidence rounds
    system, kept, report = fit(vault, view, spare=4_000)
    assert report["trimmed_rounds"] > 0 and not report.get("parked")
    omitted = report["evidence_omitted"]
    assert omitted and omitted[0].startswith("get_note#")
    assert "Note 0" not in str(report)
    assert f"Earlier reads no longer shown here: {len(omitted)}" in system
    assert all(label not in system for label in omitted)
    assert len(report["evidence_kept"]) + len(omitted) == 30       # nothing neither kept nor named


@pytest.mark.parametrize(("status", "notice"), [
    ("forbidden", "a prior cited reread was refused by current access rules"),
    ("unavailable", "a prior cited reread was unavailable"),
])
def test_context_pressure_retains_safe_unavailable_and_unauthorized_reread_outcomes(
        vault, status, notice):
    loop = loop_with_window(vault)
    system = loop.system_prompt()
    tools = loop.tools()
    fixed = loop._token_estimate({"system": system}) + loop._tool_token_estimate(tools)
    loop.context_limit = math.ceil((fixed + loop.profile_output_budget + 2_500) / (1 - CONTEXT_MARGIN))
    view = rounds_view(evidence_rounds=set(range(30)), plain_rounds=30, size=5_000)
    reference = "ref:" + "a" * 32
    private_detail = "PRIVATE-REREAD-DETAIL-DO-NOT-COPY"
    for message in view:
        if message.get("tool_call_id") == "k0":
            message["name"] = "read_result"
            message["content"] = json.dumps({
                "error": "refused", "refused": "REFERENCE_UNRESOLVED", "status": status,
                "detail": private_detail,
            })
    view[-1]["content"] = f"Use {reference} to answer."

    fitted_system, kept, report = loop._fit_context(system, view, tools)

    assert not report.get("parked") and report["trimmed_rounds"] > 0
    assert "read_result#" in " ".join(report["evidence_omitted"])
    assert notice in fitted_system.lower()
    assert "no source was returned" in fitted_system.lower()
    if status == "forbidden":
        assert "access still applies" in fitted_system.lower()
    else:
        assert "authorized" in fitted_system.lower()
    assert bool(report["evidence_forbidden_rereads"]) is (status == "forbidden")
    assert bool(report["evidence_unavailable_rereads"]) is (status == "unavailable")
    assert private_detail not in fitted_system and private_detail not in json.dumps(report)
    assert not any(message.get("tool_call_id") == "k0" for message in kept)


def test_trimming_never_separates_a_call_from_its_result_and_stays_in_window(vault):
    view = rounds_view(evidence_rounds={2, 5, 11})
    system, kept, report = fit(vault, view, spare=3_000)
    called = {c["id"] for m in kept for c in m.get("tool_calls") or []}
    answered = {m["tool_call_id"] for m in kept if m.get("role") == "tool"}
    assert called == answered
    assert kept[0]["content"] == "the original ask" and kept[-1]["content"] == "the current turn"
    loop = loop_with_window(vault)
    bound = report["bound"]
    usable = int(bound * (1 - CONTEXT_MARGIN)) - report["reserve"]
    assert report["estimated"] <= usable


def test_a_report_of_the_survivors_matches_the_request_that_is_sent(vault):
    view = rounds_view(evidence_rounds={0, 1, 2}, plain_rounds=12)
    _, kept, report = fit(vault, view, spare=2_500)
    sent_evidence = [m["tool_call_id"] for m in kept
                     if m.get("role") == "tool" and _is_evidence_read(str(m.get("name")))]
    assert len(sent_evidence) == len(report["evidence_kept"])
