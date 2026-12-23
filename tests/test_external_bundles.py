"""Outside (MCP) tools in task-sized bundles: read-only, evidence-gathering
phases only, capped per server and in total, hinted tools first - and an offered
one is admitted by the same bundle boundary that refused it before.

BCR-08, with the loop's citation guard, the MCP isError fix and the small-window head."""
import json

import pytest

from resource_librarian import providers
from resource_librarian.agent_runtime import (MAX_BUNDLE_TOOLS, MAX_EXTERNAL_PER_SERVER, MAX_EXTERNAL_TOOLS,
                                              bundle_selection, select_bundle)
from resource_librarian.loop import Loop
from resource_librarian.providers import Reply, ToolCall
from resource_librarian.registry import REGISTRY, Card, Context, ToolSpec


def _register(name, effect="read", purpose="an outside tool"):
    REGISTRY.register(ToolSpec(name=name, tier="contribute", effect=effect, card=Card(purpose),
                               fn=lambda ctx, **kw: {"server": name.split("__")[1], "untrusted": True,
                                                     "is_error": False, "content": "{}"},
                               needs_vault=False, external=True, schema={"type": "object", "properties": {}}))
    return name


@pytest.fixture
def outside():
    names = [_register("mcp__demo__lookup"), _register("mcp__demo__paper_search", purpose="Search papers"),
             _register("mcp__demo__write_thing", effect="write")]
    names += [_register(f"mcp__big__tool_{i:02d}") for i in range(7)]
    yield names
    for name in names:
        REGISTRY.unregister(name)


def _external(specs):
    return [s.name for s in specs if s.external]


def test_research_phases_offer_read_only_outside_tools_with_hints_first_and_caps(outside):
    selection = bundle_selection("contribute", "search")
    offered = _external(selection.offered)
    assert "mcp__demo__write_thing" not in offered                          # read-only only
    assert offered[:2] == ["mcp__big__tool_00", "mcp__big__tool_01"] or "mcp__big__tool_00" in offered
    demo = [n for n in offered if "__demo__" in n]
    assert demo == ["mcp__demo__paper_search", "mcp__demo__lookup"]          # hinted first
    assert len([n for n in offered if "__big__" in n]) == MAX_EXTERNAL_PER_SERVER == 6
    assert len(offered) == MAX_EXTERNAL_TOOLS == 8                            # 2 demo + 6 big
    assert selection.external_omitted == 9 - len(offered) == 1               # 2 demo read + 7 big
    builtin = [s for s in selection.offered if not s.external]
    assert len(builtin) <= MAX_BUNDLE_TOOLS and "search" in {s.name for s in builtin}


@pytest.mark.parametrize("phase", ["", "synthesise", "check_out", "draft"])
def test_other_phases_offer_no_outside_tools(outside, phase):
    assert _external(select_bundle("contribute", phase)) == []


def test_a_lower_tier_is_offered_no_outside_tools(outside):
    assert _external(select_bundle("consult", "search")) == []


def test_an_offered_outside_tool_is_admitted_with_bundles_on(vault, outside):
    ctx = Context(tier="contribute", vault=vault)
    opened = REGISTRY.call("open_session", {"purpose": "explore", "question": "q"}, ctx)
    replies = [Reply(tool_calls=[ToolCall("1", "mcp__demo__paper_search", {})]), Reply(text="Done.")]
    loop = Loop(vault, providers.Scripted(lambda s, m, t: replies.pop(0)))
    loop.ctx.session = opened["opened"]
    assert "mcp__demo__paper_search" in {t.name for t in loop.tools()}
    turn = loop.send("search outside")
    assert turn.calls[0] == {"tool": "mcp__demo__paper_search", "ok": True}
    assert turn.reply == "Done."


def test_outside_tools_sit_after_the_phase_cap_and_are_traced(outside):
    selection = bundle_selection("contribute", "search")
    names = [s.name for s in selection.offered]
    first_external = min(i for i, n in enumerate(names) if n.startswith("mcp__") and "geo-grapher" not in n)
    assert all(not n.startswith("mcp__demo") and not n.startswith("mcp__big") for n in names[:first_external])
    trace = selection.offer_trace()
    assert trace["external_omitted"] == selection.external_omitted
    assert set(trace["external_offered"]) == set(_external(selection.offered))
    assert trace["omitted_by_reason"].get("external_capped") == selection.external_omitted


def test_a_small_window_keeps_only_the_outside_head(outside):
    from resource_librarian.agent_runtime import MAX_EXTERNAL_TOOLS_SMALL_WINDOW
    selection = bundle_selection("contribute", "search", context_limit=16_000)
    assert len(_external(selection.offered)) == MAX_EXTERNAL_TOOLS_SMALL_WINDOW


def test_three_external_candidates_at_small_window_report_one_omission(outside):
    keep = {"mcp__demo__lookup", "mcp__demo__paper_search", "mcp__big__tool_00"}
    for name in outside:
        if name not in keep:
            REGISTRY.unregister(name)
    selection = bundle_selection("contribute", "search", context_limit=16_000)
    assert len(_external(selection.offered)) == 2
    assert selection.external_omitted == 1
    assert selection.offer_trace()["omitted_by_reason"].get("external_capped") == 1


def test_general_small_window_cap_boundary_keeps_eighteen_builtin_tools():
    from resource_librarian.agent_runtime import SMALL_WINDOW_CAP

    at_boundary = bundle_selection("contribute", "search", context_limit=32_768)
    above_boundary = bundle_selection("contribute", "search", context_limit=32_769)
    at_builtin = [spec for spec in at_boundary.offered if not spec.external]
    above_builtin = [spec for spec in above_boundary.offered if not spec.external]
    assert len(at_builtin) == SMALL_WINDOW_CAP == 18
    assert len(above_builtin) > SMALL_WINDOW_CAP


def test_unlink_external_handles_only_touches_handles_an_outside_tool_returned():
    from resource_librarian.loop import unlink_external_handles
    handles = {"papers/doc:12"}
    text = "See [[papers/doc:12]](papers/doc:12), [[papers/doc:99]] and [[Sources/repository/osquery]]."
    assert unlink_external_handles(text, handles) == \
        "See `papers/doc:12`, [[papers/doc:99]] and [[Sources/repository/osquery]]."
    assert unlink_external_handles(text, set()) == text


def _scripted(*replies):
    queue = list(replies)
    return providers.Scripted(lambda s, m, t: queue.pop(0))


def test_a_cited_outside_handle_is_not_shown_as_a_vault_link(vault):
    payload = json.dumps({"result": {"results": [{"id": "doc:12", "cite_as": "papers/doc:12"}]}})
    REGISTRY.register(ToolSpec(name="mcp__demo__search", tier="contribute", effect="read",
                               card=Card("A demo MCP tool"),
                               fn=lambda ctx, **kw: {"server": "demo", "tool": "search", "untrusted": True,
                                                     "is_error": False, "content": payload},
                               needs_vault=False, external=True, schema={"type": "object", "properties": {}}))
    try:
        loop = Loop(vault, _scripted(
            Reply(tool_calls=[ToolCall("1", "mcp__demo__search", {})]),
            Reply(text="Found it in [[papers/doc:12]]; compare [[Sources/repository/osquery]].")),
            extras={"use_tool_bundles": False})
        prompt = loop.system_prompt()
        assert "never link it as [[...]]" in prompt and "cite_as" in prompt
        turn = loop.send("find it")
        assert turn.reply == "Found it in `papers/doc:12`; compare [[Sources/repository/osquery]]."
    finally:
        REGISTRY.unregister("mcp__demo__search")


def test_an_outside_server_error_is_logged_as_not_ok(vault):
    REGISTRY.register(ToolSpec(name="mcp__demo__broken", tier="contribute", effect="read",
                               card=Card("A demo MCP tool"),
                               fn=lambda ctx, **kw: {"server": "demo", "tool": "broken", "untrusted": True,
                                                     "is_error": True, "content": "no such page"},
                               needs_vault=False, external=True, schema={"type": "object", "properties": {}}))
    try:
        loop = Loop(vault, _scripted(Reply(tool_calls=[ToolCall("1", "mcp__demo__broken", {})]),
                                     Reply(text="It failed.")),
                    extras={"use_tool_bundles": False})
        turn = loop.send("try it")
        assert turn.calls[0] == {"tool": "mcp__demo__broken", "ok": False}
    finally:
        REGISTRY.unregister("mcp__demo__broken")


def test_a_connected_server_with_nothing_offered_is_named_to_the_model(vault):
    """F-B4-11: a server whose tools declare no read-only hint is offered nothing; the Lead was
    not told, and presented Geo's answer as that server's. The prompt now names it."""
    from resource_librarian.loop import WITHHELD_OUTSIDE_NOTE, withheld_outside_servers
    assert withheld_outside_servers(
        ["mcp__code-intelligence__find_symbol", "mcp__demo__lookup", "mcp__geo-grapher__list_graphs"],
        {"mcp__demo__lookup"}) == ["code-intelligence"]
    names = [_register("mcp__code-intel__find_symbol", effect="write"),
             _register("mcp__code-intel__get_node", effect="write")]
    try:
        loop = Loop(vault, providers.Scripted(lambda s, m, t: Reply(text="ok")))
        loop.call("open_session", {"purpose": "explore", "question": "q"})
        prompt = loop.system_prompt()
        assert "code-intel" in prompt and "never present another tool's result" in prompt
        assert WITHHELD_OUTSIDE_NOTE.split(":")[0] in prompt
    finally:
        for name in names:
            REGISTRY.unregister(name)
