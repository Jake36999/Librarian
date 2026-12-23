"""M0 (2026-10-01): the lead's prompt was 42,000-74,000 tokens a call, almost all of it older
tool results. The model is sent a compacted view; the log keeps everything."""
import json
import tempfile
from pathlib import Path

from resource_librarian import loop as loop_mod
from resource_librarian.init import init
from resource_librarian.loop import KEEP_RESULTS, Loop
from resource_librarian.vault import Vault


class Provider:
    name = "test"


def make_loop():
    root = Path(tempfile.mkdtemp()) / "v"
    init(root, name="t")
    # These legacy compaction checks intentionally exercise the complete
    # registry. ADAPT-11 makes task-sized bundles the production default; an
    # explicit opt-out keeps this test about history rather than schemas.
    return Loop(Vault(root), Provider(), tier="contribute",
                extras={"use_tool_bundles": False})


def test_older_results_lose_their_envelope_and_are_clipped_the_recent_are_whole():
    lp = make_loop()
    big = {"results": ["x" * 400] * 10, "session": {"phase": "search", "open_items": ["a"] * 50}}
    for i in range(KEEP_RESULTS + 24):              # a long research turn
        lp.messages.append({"role": "assistant", "content": "",
                            "tool_calls": [{"id": f"c{i}", "name": "write_note",
                                            "arguments": {"body": "y" * 2000}}]})
        lp.messages.append({"role": "tool", "tool_call_id": f"c{i}", "name": "search",
                            "content": json.dumps(big)})
    view = lp.view()
    tools = [m for m in view if m["role"] == "tool"]
    calls = [m for m in view if m.get("tool_calls")]
    assert all(m["content"] == json.dumps(big) for m in tools[-KEEP_RESULTS:])
    old = tools[0]["content"]
    assert '"session"' not in old and "older result" in old
    assert len(old) < 900
    assert len(calls[0]["tool_calls"][0]["arguments"]["body"]) < 400
    assert calls[-1]["tool_calls"][0]["arguments"]["body"] == "y" * 2000
    assert lp.messages[1]["content"] == json.dumps(big)          # the log itself is whole
    assert sum(len(json.dumps(m)) for m in view) < \
        sum(len(json.dumps(m)) for m in lp.messages) / 2


def test_upkeep_tools_are_not_offered_while_a_session_is_working():
    lp = make_loop()
    outside = {t.name for t in lp.tools()}
    assert "vault_commit" in outside and "doctor" in outside
    lp.call("open_session", {"purpose": "explore", "question": "q"})
    working = {t.name for t in lp.tools()}
    assert "vault_commit" not in working and "doctor" not in working
    assert {"web_search", "ingest", "advance", "capabilities"} <= working
    assert not working & loop_mod.UPKEEP_TOOLS


def test_source_text_read_before_the_bookkeeping_is_still_whole_when_the_answer_is_written():
    """F-B4-8: after a session read code from an outside graph, checkpoint / advance /
    record_* / close_* pushed the reads out of the KEEP_RESULTS window, and the Lead wrote
    its synthesis from a 700-char envelope. The newest evidence reads stay whole."""
    from resource_librarian.loop import EVIDENCE_CHARS
    lp = make_loop()
    body = {"chunks": [{"text": "def run_checks(rows):\n" + "    pass\n" * 750}],
            "session": {"phase": "search"}}
    # A code question that reads ten entities (b12 run 1): the budget holds eight of these.
    fits = EVIDENCE_CHARS // len(json.dumps(body))
    reads = ["get_note", "mcp__geo-grapher__search_entities", "read_source_section"] + \
        ["mcp__geo-grapher__get_entity_content"] * 6 + ["read_project"]
    upkeep = ["checkpoint", "research_round", "advance", "decide", "record_assumptions",
              "advance", "record_synthesis", "write_note", "close_brief", "close_session"]
    for i, name in enumerate(reads + upkeep):
        lp.messages.append({"role": "assistant", "content": "",
                            "tool_calls": [{"id": f"c{i}", "name": name, "arguments": {}}]})
        lp.messages.append({"role": "tool", "tool_call_id": f"c{i}", "name": name,
                            "content": json.dumps(body)})
    tools = [m for m in lp.view() if m["role"] == "tool"]
    whole = [m["name"] for m in tools[:len(reads)] if "older result" not in m["content"]]
    assert fits >= 8 and whole == reads[-fits:]                  # the newest reads, whole
    kept = next(m for m in tools if m["name"] == "read_project")["content"]
    assert "def run_checks" in kept and "    pass\n" * 750 in json.loads(kept)["chunks"][0]["text"]
    assert '"session"' not in kept                                # the envelope still goes
    assert "older result" in tools[0]["content"]                  # the oldest read is clipped
    upkeep_views = tools[len(reads):]
    assert all(m["content"] == json.dumps(body) for m in upkeep_views[-6:])
    assert all("older result" in m["content"] for m in upkeep_views[:-6])


def test_a_small_window_keeps_less_evidence_whole():
    """The evidence budget is at most a quarter of the route's window, so a small local
    model is not parked by its own reads."""
    lp = make_loop()
    lp.context_limit = 16_384                                     # a quarter: 12,288 chars
    body = {"text": "x" * 5_000}
    for i in range(10):
        lp.messages.append({"role": "assistant", "content": "",
                            "tool_calls": [{"id": f"r{i}", "name": "read_source_section",
                                            "arguments": {}}]})
        lp.messages.append({"role": "tool", "tool_call_id": f"r{i}",
                            "name": "read_source_section", "content": json.dumps(body)})
    for i in range(8):
        lp.messages.append({"role": "tool", "tool_call_id": f"u{i}", "name": "advance",
                            "content": "{}"})
    reads = [m for m in lp.view() if m.get("name") == "read_source_section"]
    assert sum("older result" not in m["content"] for m in reads) == 2


def test_a_cited_code_entity_no_tool_returned_is_marked_unverified():
    """F-B4-8: the reply cited run_checks as entity d2563d0b..., an id no tool returned."""
    from resource_librarian.loop import UNRETURNED_ENTITY, mark_unreturned_entities
    real, made_up = "ed6d01ba" + "0" * 56, "d2563d0b" + "1" * 56
    seen = {real}
    text = (f"run_checks is example_toolchain/entity:entity:{real}; its helper is "
            f"example_toolchain/entity:entity:{made_up} and bare entity:{made_up}.")
    marked = mark_unreturned_entities(text, seen)
    assert f"entity:entity:{real};" in marked                     # a returned id is untouched
    assert marked.count(UNRETURNED_ENTITY) == 2
    assert f"example_toolchain/entity:entity:{made_up}{UNRETURNED_ENTITY}" in marked
    assert mark_unreturned_entities(marked, seen) == marked       # marking twice is a no-op
    assert mark_unreturned_entities(text, set()) == text          # no outside reads: untouched


def test_the_base_prompt_keeps_added_explanation_apart_from_the_source():
    """F-B4-13: a Lead explained KIVI's key/value split from memory inside
    'according to the paper', then called it source-stated."""
    from resource_librarian.loop import BASE
    assert "Keep what a source says apart from what you add" in BASE
    assert 'never folded into "the paper says"' in BASE


def test_a_folder_listing_stays_whole_after_later_calls():
    """F-B4-15: a 5-file listing clipped after six later calls was re-listed four times and the
    person was told a sixth file might be hidden. A listing is kept whole like a note read."""
    lp = make_loop()
    listing = {"folder": "Sources/paper",
               "entries": [{"name": f"Paper {i}, 2023 - a long descriptive title for a paper about attention, caching and serving number {i}.md",
                            "kind": "file", "bytes": 2000} for i in range(5)]}
    calls = ["list_files"] + ["get_note"] * 8
    for i, name in enumerate(calls):
        lp.messages.append({"role": "assistant", "content": "",
                            "tool_calls": [{"id": f"c{i}", "name": name, "arguments": {}}]})
        lp.messages.append({"role": "tool", "tool_call_id": f"c{i}", "name": name,
                            "content": json.dumps(listing if name == "list_files" else {"text": "x"})})
    first = next(m for m in lp.view() if m["role"] == "tool")
    assert len(json.dumps(listing)) > 700 and "older result" not in first["content"]
    assert "Paper 4, 2023" in first["content"]


def test_the_base_prompt_sends_code_graph_questions_through_an_apply_thread_to_find():
    # F-B4-27: asked to find a function "using the code graph", a Lead
    # with no thread had no graph tool, named the route, and stopped to ask instead of taking it.
    from resource_librarian.loop import BASE
    from resource_librarian.agent_runtime import _PHASE_DECLARATION
    assert "open_session(purpose='apply', question=...)" in BASE and "`advance` to `find`" in BASE
    find_tools = _PHASE_DECLARATION.phases["find"].tools
    assert {"mcp__geo-grapher__search_entities", "mcp__geo-grapher__get_entity_content"} <= set(find_tools)
    assert _PHASE_DECLARATION.purposes["apply"][:2] == ("check_in", "find")


def test_the_base_prompt_sends_project_code_questions_to_read_project_without_a_thread():
    # F-B4-17: a Lead opened an explore thread for a question about a
    # project's code; no explore phase offers read_project, so the project was never read.
    from resource_librarian.loop import BASE
    assert "with `read_project` and `project_map`, with no session open" in BASE


def test_the_base_prompt_marks_prevalence_claims_and_keeps_measured_ranges():
    """Under DeepSeek-V4-Pro every REX-07 and research failure kept the
    verdicts and quotes right and added an unmarked prevalence claim ("which many modern agent
    frameworks do", "often claimed by vendors", "common in real agent workloads") or moved a
    measured range ("degradation begins at 96K" for S4's "beyond 96K"; "<= 32K" for S3's 32K
    windows). The rule for added explanation names both classes."""
    from resource_librarian.loop import BASE
    assert "how common or widespread something is" in BASE
    assert '"beyond 96K" is not "from 96K" or "at 96K"' in BASE
