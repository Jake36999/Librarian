"""Behavioral tests for Round 6 search recall, structured search preview, and bundle coherence."""
from __future__ import annotations

import json

from conftest import add_source, write_note
from resource_librarian import tools  # noqa: F401 - register tools
from resource_librarian.agent_runtime import MAX_BUNDLE_TOOLS, bundle_selection
from resource_librarian.broker import Broker
from resource_librarian.index import Index
from resource_librarian.loop import Loop, locked_here
from resource_librarian.registry import REGISTRY, Context
from resource_librarian.result_handles import RESULT_PROJECTION_CHARS, serialise_result
from resource_librarian.search import Engine, _name_qualifies, search
from resource_librarian.session import PURPOSES, SessionStore


class _StubProvider:
    name = "stub"
    model = "stub"


def _hipporag_vault(vault):
    write_note(
        vault.root,
        "Sources/paper/EXT_O3_2405.14831_HippoRAG.md",
        "type: source\nkind: paper\ntitle: 'HippoRAG: Neurobiologically Inspired Long-Term Memory'\n"
        "status: active\nprimary_topic: Unfiled\ncoverage: full\n",
        "# HippoRAG: Neurobiologically Inspired Long-Term Memory\n\n"
        "## Bottom Line\nHippoRAG is a retrieval framework using knowledge graphs and Personalized PageRank.\n\n"
        "## Claim\n- Introduces HippoRAG for multi-hop graph retrieval.\n",
    )
    add_source(vault.root, "IJES-V11-21s-2025-34", "This research paper examines SQL generation.")
    add_source(vault.root, "EBSCO-FullText-11_18_2026", "This research paper reviews evaluation methods.")
    add_source(vault.root, "Folder - 03-Retrieval-Routing-and-Graph-Query-Systems",
               "Connected folder of graph retrieval systems.")
    add_source(vault.root, "Mixture-of-Experts Knowledge Graph Retrieval-Augmented Generation",
               "A graph retrieval system for recommendation.")
    for i in range(6):
        add_source(vault.root, f"generic-paper-{i}", f"A research paper about graph retrieval topic {i}.")
    return vault


def test_rare_entity_paper_ranks_first_despite_prefixed_filename_and_generic_query_words(vault) -> None:
    _hipporag_vault(vault)
    with Index(vault) as index:
        index.refresh()
        engine = Engine(index)
        for intent, query in [
            ("orient", "HippoRAG research paper summary"),
            ("donor", "HippoRAG paper PDF research paper"),
            ("all", "HippoRAG graph retrieval augmentation"),
            ("all", "HippoRAG"),
        ]:
            resp = search(engine, query, intent=intent)
            assert resp.results, (intent, query)
            assert resp.results[0].name == "EXT_O3_2405.14831_HippoRAG", (intent, query, resp.results[:3])
            assert resp.results[0].rank == 1.0
            if intent == "all":
                assert not any("nothing here covers this" in a for a in resp.advisories), resp.advisories

    # Common short words still do not qualify an incidental match in a long name.
    assert not _name_qualifies(("run",), ["run", "twelve", "dependent", "jobs"], "run-llama - llama_index")


def test_oversized_search_projection_preserves_intact_names_paths_and_full_handle(vault) -> None:
    _hipporag_vault(vault)
    loop = Loop(vault, _StubProvider())
    with Index(vault) as index:
        index.refresh()
        raw = search(Engine(index), "HippoRAG graph retrieval augmentation", intent="all").to_dict()
    assert len(serialise_result(raw)) > 6_000
    projected = loop._result_handles.project("search", raw, {"query": "HippoRAG", "intent": "all"})  # noqa: SLF001

    assert projected["oversized_result"] is True
    assert len(serialise_result(projected)) <= RESULT_PROJECTION_CHARS
    preview = json.loads(projected["preview"])
    assert preview["results_shown"] >= 1
    assert preview["results"][0]["name"] == "EXT_O3_2405.14831_HippoRAG"
    assert preview["results"][0]["path"] == "Sources/paper/EXT_O3_2405.14831_HippoRAG.md"
    assert all("name" in item or "path" in item for item in preview["results"])

    # The full byte-exact JSON stays readable via read_result.
    pieces, offset = [], 0
    while True:
        chunk = loop.call("read_result", {"handle": projected["result_handle"], "offset": offset})
        assert "error" not in chunk, chunk
        pieces.append(chunk["text"])
        offset = chunk["next_offset"]
        if chunk["complete"]:
            break
    assert "".join(pieces) == serialise_result(raw)


def test_bundle_refusal_and_locked_here_name_unlocking_phase_without_affecting_audited(vault) -> None:
    sid = SessionStore(vault).new("explore", question="Review HippoRAG").id
    loop = Loop(vault, _StubProvider())
    loop.ctx.session = sid
    loop.tools()  # populates active_bundle for explore/frame

    refused = loop.call("web_search", {"query": "HippoRAG"})
    assert refused["refused"] == "TOOL_BUNDLE_REFUSED"
    assert "it becomes available in phase(s): search" in refused["detail"]
    assert "advance" in refused["detail"]
    assert "use macro_plan/macro_run" not in refused["detail"]

    refused_proj = loop.call("create_project", {"name": "X", "goal": "G"})
    assert refused_proj["refused"] == "TOOL_BUNDLE_REFUSED"
    assert "'explore' session" in refused_proj["detail"]

    frame_locked = locked_here("contribute", "frame", PURPOSES["explore"])
    assert "web_search (search)" in frame_locked
    assert "write_note (synthesise/check_out)" in frame_locked
    assert "task_add (synthesise/check_out)" in frame_locked

    audited_locked = locked_here("contribute", "manage", PURPOSES["audited"])
    assert "web_search" not in audited_locked
    assert "write_note" not in audited_locked


def test_update_plan_in_explore_does_not_trap_agent_with_create_project_first(vault) -> None:
    sid = SessionStore(vault).new("explore", question="Review HippoRAG").id
    ctx = Context(tier="contribute", vault=vault, session=sid)
    out = REGISTRY.call("update_plan", {"fields": {"project": "Nonexistent Pursuit"}}, ctx)
    assert out.get("error") == "invalid_arguments"
    assert "create_project first" not in str(out.get("detail") or "")
    assert "omit 'project'" in str(out.get("detail") or "")

    # Bootstrap purposes still point to create_project first.
    add_sid = SessionStore(vault).new("add_project", question="Build X").id
    add_ctx = Context(tier="contribute", vault=vault, session=add_sid)
    add_out = REGISTRY.call("update_plan", {"fields": {"project": "Nonexistent Pursuit"}}, add_ctx)
    assert "create_project first" in str(add_out.get("detail") or "")


def test_authoring_and_task_tools_are_reachable_in_synthesise_check_out_and_plan() -> None:
    for phase in ("synthesise", "check_out"):
        offered = {s.name for s in bundle_selection("contribute", phase, purpose="explore").offered}
        assert {"write_note", "edit_note", "task_add"} <= offered
        assert len(offered) <= MAX_BUNDLE_TOOLS
    plan_offered = {s.name for s in bundle_selection("contribute", "plan", purpose="start_pursuit").offered}
    assert {"write_note", "edit_note", "task_add"} <= plan_offered


def test_macro_hyphen_normalization_and_accurate_tool_card(vault) -> None:
    card = REGISTRY.get("macro_run").description()
    assert "inspect_map_source" in card and "intake_to_stage" in card
    assert "inspect-map-source" not in card and "intake-to-stage" not in card

    plan = REGISTRY.call("macro_plan", {"macro": "intake-to-stage"}, Context(tier="consult", vault=vault))
    assert plan.get("id") == "intake_to_stage"

    broker = Broker(mode="auto", timeout=30)
    bad = REGISTRY.call("macro_run", {"macro": "resume_session", "inputs": {}},
                        Context(tier="contribute", vault=vault, extras={"broker": broker}))
    assert bad.get("error") and "no macro" in str(bad.get("detail"))
    assert not broker.pending()


def test_apply_and_learn_authoring_bundle_reachability_and_reader_safety() -> None:
    apply_find = {s.name for s in bundle_selection("contribute", "find", purpose="apply").offered}
    assert {"write_note", "edit_note", "task_add"} <= apply_find
    assert len(apply_find) <= MAX_BUNDLE_TOOLS

    # Reader (`consult` tier) must still never receive contribute-tier write tools in apply/find.
    reader_find = {s.name for s in bundle_selection("consult", "find", purpose="apply").offered}
    assert not ({"write_note", "edit_note", "task_add"} & reader_find)

    learn_consolidate = {s.name for s in bundle_selection("contribute", "consolidate", purpose="learn").offered}
    learn_next = {s.name for s in bundle_selection("contribute", "next", purpose="learn").offered}
    assert {"write_note", "edit_note"} <= learn_consolidate
    assert {"write_note", "edit_note", "task_add"} <= learn_next

    apply_locked = locked_here("contribute", "check_in", PURPOSES["apply"])
    assert "write_note (find/check_out)" in apply_locked
    assert "task_add (find/check_out)" in apply_locked

    learn_locked = locked_here("contribute", "goal", PURPOSES["learn"])
    assert "write_note (consolidate/next)" in learn_locked
    assert "task_add (next)" in learn_locked


def test_volatile_state_surfaces_permission_mode_and_no_session_guidance_without_bloating_audited(vault) -> None:
    ask_loop = Loop(vault, _StubProvider(), extras={"broker": Broker(mode="ask")})
    assert "Permission mode:" not in ask_loop.stable_prefix()
    volatile_ask = ask_loop.volatile_state()
    assert "Permission mode: Ask" in volatile_ask
    assert "NOT in Plan mode" in volatile_ask
    assert "open_session(purpose='apply'" in volatile_ask

    plan_loop = Loop(vault, _StubProvider(), extras={"broker": Broker(mode="plan")})
    volatile_plan = plan_loop.volatile_state()
    assert "Permission mode: Plan (read-only" in volatile_plan
    assert "NOT in Plan mode" not in volatile_plan

    audited_sid = SessionStore(vault).new("audited", question="Verify claim").id
    audited_loop = Loop(vault, _StubProvider(), extras={"broker": Broker(mode="auto")})
    audited_loop.ctx.session = audited_sid
    assert "Permission mode:" not in audited_loop.volatile_state()


def test_open_session_learn_advises_apply_for_summary_note_requests(vault) -> None:
    out = REGISTRY.call(
        "open_session",
        {"purpose": "learn", "question": "Summarize HippoRAG and write a short note in Notes/ plus a review task."},
        Context(tier="contribute", vault=vault),
    )
    assert out.get("opened")
    assert "advisory" in out
    assert "purpose='apply'" in out["advisory"]

    study = REGISTRY.call(
        "open_session",
        {"purpose": "learn", "question": "Help me study and practice HippoRAG concepts."},
        Context(tier="contribute", vault=vault),
    )
    assert study.get("opened")
    assert "advisory" not in study


def test_end_to_end_apply_session_reads_source_writes_note_and_adds_task_under_enforced_bundle(vault) -> None:
    import threading
    _hipporag_vault(vault)
    asked_tools: list[str] = []
    broker = Broker(mode="ask", timeout=5)

    def approve_as_person(event: dict) -> None:
        if event.get("type") == "permission_request":
            asked_tools.append(str(event.get("tool") or ""))
            threading.Thread(
                target=lambda: broker.answer(str(event["id"]), "allow_once"),
                daemon=True,
            ).start()

    broker.subscribe(approve_as_person)
    loop = Loop(vault, _StubProvider(), tier="contribute", extras={"broker": broker})
    # Turn 1: open lightweight apply session from no-session bundle
    loop.tools()
    opened = loop.call("open_session", {
        "purpose": "apply",
        "question": "Review HippoRAG and write a summary note in Notes/ plus a follow-up task.",
    })
    assert "error" not in opened, opened
    assert loop.phase() == "check_in"

    # check_in gate is already satisfied by question -> single advance reaches find
    loop.tools()
    moved = loop.call("advance", {})
    assert moved.get("moved") == "find", moved
    assert loop.phase() == "find"

    # In find, enforced bundle offers get_note, write_note, task_add, and log_use
    offered = {t.name for t in loop.tools()}
    assert {"get_note", "write_note", "edit_note", "task_add", "log_use"} <= offered

    note = loop.call("get_note", {"name": "EXT_O3_2405.14831_HippoRAG"})
    assert "error" not in note, note

    written = loop.call("write_note", {
        "folder": "Notes",
        "name": "HippoRAG Summary",
        "body": "Summary of [[EXT_O3_2405.14831_HippoRAG]]: uses knowledge graphs and Personalized PageRank.",
    })
    assert written.get("written") == "Notes/HippoRAG Summary.md", written

    added = loop.call("task_add", {
        "note": "HippoRAG Summary",
        "text": "Review HippoRAG OpenIE error modes",
    })
    assert added.get("note") == "HippoRAG Summary", added

    logged = loop.call("log_use", {
        "source": "EXT_O3_2405.14831_HippoRAG",
        "used_for": "Drafted summary note and follow-up review task.",
    })
    assert "error" not in logged, logged

    out_phase = loop.call("advance", {})
    assert out_phase.get("moved") == "check_out", out_phase

    assert "write_note" in asked_tools and "task_add" in asked_tools
    disk_text = (vault.root / "Notes" / "HippoRAG Summary.md").read_text(encoding="utf-8")
    assert "Personalized PageRank" in disk_text
    assert "- [ ] Review HippoRAG OpenIE error modes" in disk_text

