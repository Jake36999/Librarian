"""Every phase's exit gate must be satisfiable with the tools its bundle offers.

The in-app lead is offered only the phase's compact bundle, and the registry refuses anything
else (TOOL_BUNDLE_REFUSED). A gate that asks for a tool its bundle omits can never be met: a model
refused `advance` 15 times in Map (2026-11-18), and the same gap was found in Need, Search, Judge,
Synthesise, Check-out and every phase of the other purposes. `scripts/phase_walk.py` finds them;
this test keeps them found.
"""
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import phase_walk  # noqa: E402

from resource_librarian.agent_runtime import MAX_BUNDLE_TOOLS, bundle_selection  # noqa: E402
from resource_librarian.session import PURPOSES  # noqa: E402


def _blocked(summary):
    return [f"{purpose}/{phase}: {', '.join(tools)}"
            for purpose, phases in summary.items() for phase, tools in phases.items()]


def test_no_gate_asks_for_a_tool_its_phase_does_not_offer():
    rows = phase_walk.check_gates(list(PURPOSES), "contribute")
    assert not [r for r in rows if r["status"] == "could_not_open"], rows
    assert _blocked(phase_walk.summarise({"gates": rows})) == []


def test_a_scripted_agent_can_walk_the_text_purposes_on_the_enforced_surface():
    walk = phase_walk.check_walk(list(phase_walk.TEXT_PURPOSES_FOR_WALK), "contribute")
    summary = phase_walk.summarise({"walk": walk})
    assert _blocked(summary) == []
    stuck = [(purpose, s["phase"], s.get("detail")) for purpose, steps in walk.items()
             for s in steps if s["status"] in ("STUCK", "FAIL")]
    assert stuck == []


def test_gate_hints_use_the_syntax_update_plan_accepts():
    """update_plan takes `fields={...}`; a hint that teaches `update_plan(map=...)` fails."""
    import inspect

    from resource_librarian.session import Session
    source = inspect.getsource(Session) + inspect.getsource(Session.missing)
    assert not re.findall(r"update_plan\((?!fields=)[a-z_]+=", source)


def test_no_session_lead_can_create_and_inspect_work_without_execution_controls():
    """An explicit ticket request should be reachable from ordinary chat without forcing a
    research session or giving the general surface approval/recovery controls."""
    from resource_librarian.agent_runtime import WORK_INTAKE

    selection = bundle_selection("contribute")
    names = {spec.name for spec in selection.offered}
    assert set(WORK_INTAKE) <= names
    assert {"run_workflow", "search", "read_result"} <= names
    assert not {"work_prepare", "work_approve", "work_resume", "work_reconcile"} & names
    assert len(selection.offered) <= MAX_BUNDLE_TOOLS


@pytest.mark.parametrize("tier", ["consult", "contribute"])
@pytest.mark.parametrize("phase", ["", "map", "find", "judge", "synthesise"])
def test_the_quote_check_is_offered_where_quotes_are_read_or_judged(tier, phase):
    """A Lead asked to verify its verbatim quotes never saw
    check_quote (no bundle named it), tried two macros that refuse vault-native notes, and an
    earlier reply in the same library carried invented quotes. The registered quote check must
    be offered with the read tools and in the phases that read or judge evidence."""
    selection = bundle_selection(tier, phase)
    names = {spec.name for spec in selection.offered}
    assert "check_quote" in names
    assert len(selection.offered) <= MAX_BUNDLE_TOOLS


def test_the_reviewer_profiles_can_check_quotes():
    """The Oracle and Doctor profiles are limited to the read bundle; the quote check is part of it.
    `sessionless` marks the Clerk's own tools, hidden from the conversation and refused inside it
    (DATA_IS_UNFRAMED); check_quote carried it from 19f16953 and so was never reachable."""
    from resource_librarian.agent_runtime import BUNDLES
    from resource_librarian.registry import REGISTRY
    assert "check_quote" in BUNDLES["read"].names
    assert REGISTRY.get("check_quote").sessionless is False


@pytest.mark.parametrize("purpose", sorted(PURPOSES))
def test_a_phase_bundle_is_never_clipped_by_the_tool_cap(purpose):
    """Gate tools, required actions and the tail tools (read_result, macro_run, macro_plan) must
    all fit: the cap clips from the end, so an overflow silently drops a tail tool."""
    from resource_librarian.agent_runtime import BUNDLES
    from resource_librarian.registry import REGISTRY
    for phase in PURPOSES[purpose]:
        bundle_id = phase.replace("_", "-")
        names = [n for n in (BUNDLES[bundle_id].names if bundle_id in BUNDLES else ())
                 if n in REGISTRY]
        tail = [n for n in ("read_result", "macro_run", "macro_plan", "park_session",
                                 "request_budget") if n not in names]
        # plus the at-most-two session-aware required actions (create_project, read_project)
        assert len(names) + len(tail) + 2 <= MAX_BUNDLE_TOOLS, (purpose, phase, len(names))
        offered = {s.name for s in bundle_selection("contribute", phase.replace("_", "-"),
                                                   purpose=purpose).offered}
        assert set(tail) <= offered, (purpose, phase, set(tail) - offered)


def test_sixty_third_eligible_tool_is_reported_as_the_single_cap_omission(monkeypatch):
    from resource_librarian import agent_runtime
    from resource_librarian.registry import Card, REGISTRY, ToolSpec

    names = tuple(f"t05-cap-boundary-{index:02d}" for index in range(63))
    for name in names:
        monkeypatch.setitem(REGISTRY._tools, name,
                            ToolSpec(name=name, tier="contribute", effect="read",
                                     card=Card("Quota boundary fixture"), fn=lambda ctx: {},
                                     needs_vault=False, external=False,
                                     schema={"type": "object", "properties": {}}))
    monkeypatch.setitem(agent_runtime.BUNDLES, "session",
                        agent_runtime.ToolBundle("session", "quota boundary", names))
    monkeypatch.setitem(agent_runtime.BUNDLES, "read",
                        agent_runtime.ToolBundle("read", "quota boundary", ()))
    monkeypatch.setattr(agent_runtime, "BUNDLE_TAIL", ())
    monkeypatch.setattr(agent_runtime, "FOLDER_INTAKE", ())
    monkeypatch.setattr(agent_runtime, "WORK_INTAKE", ())
    selection = agent_runtime.bundle_selection("contribute")
    trace = selection.offer_trace()
    assert len(selection.registered) == 63
    assert len(selection.offered) == agent_runtime.MAX_BUNDLE_TOOLS == 62
    assert trace["omitted_by_reason"].get("cap_clipped") == 1
    assert any(row["reason"] == "cap_clipped" and row["tool"] == names[-1]
               for row in selection.omitted)


def test_an_audited_session_can_be_closed_and_every_phase_can_park():
    """Stress F-06 / F-12: the audited round's next-step text ends in close_session, and a spent
    budget tells the model to park_session, so both must be on the surface that says so."""
    offered = {s.name for s in bundle_selection("contribute", "reduce", purpose="audited").offered}
    assert "close_session" in offered         # the registry allows it in reduce, not in manage
    for purpose, phases in PURPOSES.items():
        for phase in phases:
            offered = {s.name for s in bundle_selection("contribute", phase, purpose=purpose).offered}
            assert "park_session" in offered, (purpose, phase)


def test_a_terminal_phase_can_go_back(vault):
    """Stress ST-F12: `advance` (which also moves back) was not offered in check-out or in
    learn's next, so a model could not return to redo a phase."""
    from resource_librarian.agent_runtime import BUNDLES
    assert "advance" in BUNDLES["check-out"].names and "advance" in BUNDLES["next"].names


def test_a_thread_can_draft_a_workflow_from_its_own_trace_at_check_out(vault):
    """F-R3-21: draft_workflow_from_trace needs the open session's trace, yet
    no phase bundle offered it, so the trace-to-template step (GA-05) could not be reached.
    Check-out offers it, the registry still allows it there, and it saves a workflow that
    waits for a person's acceptance."""
    import yaml
    from resource_librarian.registry import REGISTRY, Context
    for purpose in ("explore", "add_project", "suggest"):
        offered = {s.name for s in bundle_selection("contribute", "check-out", purpose=purpose).offered}
        assert "draft_workflow_from_trace" in offered, purpose
    (vault.root / "Notes").mkdir(exist_ok=True)
    (vault.root / "Notes" / "Dossier.md").write_text("# Dossier\n\nPower-fail capacitors held.\n",
                                                     encoding="utf-8")
    ctx = Context(tier="contribute", vault=vault)
    opened = REGISTRY.call("open_session", {"purpose": "explore"}, ctx)
    ctx = Context(tier="contribute", vault=vault, session=opened["opened"])
    REGISTRY.call("search", {"query": "capacitors"}, ctx)
    out = REGISTRY.call("draft_workflow_from_trace",
                        {"name": "dossier-quote-check", "purpose": "recheck a source",
                         "call_numbers": [1]}, ctx)
    assert out.get("accepted") is False and out.get("source_trace"), out
    # The result carries what it asks the agent to report (F-R3-24).
    assert out["inputs"].get("step1_query") == "string", out
    assert out["steps"] == [{"step": "step1", "action": "search", "from_call": 1}], out
    # The numbers are trace positions no other tool shows: an empty selection lists them,
    # and a wrong one is refused with them (F-R3-22).
    listed = REGISTRY.call("draft_workflow_from_trace", {"name": "x", "purpose": "x", "call_numbers": []}, ctx)
    assert "eligible reads in this trace: " in listed["eligible"] and " search(" in listed["eligible"]
    wrong = REGISTRY.call("draft_workflow_from_trace", {"name": "x", "purpose": "x", "call_numbers": [99]}, ctx)
    assert "eligible reads in this trace: " in str(wrong)
    shown = REGISTRY.call("show_workflow", {"name": "dossier-quote-check"}, ctx)
    assert shown["accepted"] is False and yaml.safe_load(shown["yaml"])["steps"][0]["action"] == "search"
    # Only a person accepts it: an agent is refused, and the Settings page carries the control.
    agent = Context(tier="curate", vault=vault, extras={"caller_kind": "agent"})
    assert REGISTRY.call("accept_workflow", {"name": "dossier-quote-check"}, agent).get("refused") == "PERSON_CONFIRMS"
    accepted = REGISTRY.call("accept_workflow", {"name": "dossier-quote-check"}, Context(tier="curate", vault=vault))
    assert accepted.get("accepted") is True, accepted
    built = (Path(__file__).resolve().parents[1] / "src" / "resource_librarian" / "ui" / "app.js").read_text(encoding="utf-8")
    assert '"accept_workflow"' in built and "Saved workflows" in built
    # Reused on another input.
    inputs = next(d for d in REGISTRY.call("list_workflows", {}, ctx)["definitions"]
                  if d["name"] == "dossier-quote-check")["inputs"]
    ran = REGISTRY.call("run_workflow", {"name": "dossier-quote-check",
                                         "inputs": {k: "held" for k in inputs if k.endswith("query")}}, ctx)
    assert ran.get("status") == "finished" and "result" in ran.get("outputs", {}), ran


def test_research_phases_offer_the_librarys_graphs_read_only():
    """2026-11-20: agents researching a 96-paper corpus never reached its knowledge graphs; no
    phase bundle offered Geo-Grapher. The paper graph is the access route for third-party papers."""
    from resource_librarian.agent_runtime import BUNDLES, GRAPH_CHECK, GRAPH_FIND, GRAPH_READ, MAX_BUNDLE_TOOLS
    assert set(GRAPH_FIND) <= set(BUNDLES["need"].names)
    assert set(GRAPH_FIND + GRAPH_READ) <= set(BUNDLES["search"].names)
    assert set(GRAPH_CHECK) <= set(BUNDLES["judge"].names) and set(GRAPH_CHECK) <= set(BUNDLES["synthesise"].names)
    # A paper's sections need their ids from the outline; Synthesise says where a finding lands
    # in the code, so it can search the code graph (2026-11-20).
    assert "mcp__geo-grapher__paper_get_outline" in set(GRAPH_READ) & set(GRAPH_CHECK)
    assert "mcp__geo-grapher__search_entities" in BUNDLES["synthesise"].names
    assert all(name.startswith("mcp__geo-grapher__") for name in GRAPH_FIND + GRAPH_READ + GRAPH_CHECK)
    # The tail tools still fit after the largest research bundle.
    assert len(BUNDLES["search"].names) + 5 <= MAX_BUNDLE_TOOLS


def test_an_unknown_macro_is_refused_before_anyone_is_asked(vault):
    """2026-11-20: macro_run('resume_session') waited 600 s for an approval, then parked the thread."""
    from resource_librarian.broker import Broker
    from resource_librarian.registry import REGISTRY, Context
    broker = Broker(mode="auto", timeout=30)
    out = REGISTRY.call("macro_run", {"macro": "resume_session", "inputs": {}},
                        Context(tier="contribute", vault=vault, extras={"broker": broker}))
    assert out.get("error") and "no macro" in str(out.get("detail")), out
    assert not broker.pending()


def test_macro_cards_name_the_macros():
    """R6: the cards gave no macro names, so models guessed."""
    from resource_librarian import tools  # noqa: F401
    from resource_librarian.agent_runtime import MACROS
    from resource_librarian.registry import REGISTRY
    for tool in ("macro_plan", "macro_run"):
        purpose = REGISTRY.get(tool).card.purpose
        assert all(name in purpose for name in MACROS), purpose


def test_the_find_phase_reaches_the_graph_read_tools():
    """No apply phase held a graph group."""
    from resource_librarian.agent_runtime import BUNDLES, MAX_BUNDLE_TOOLS
    import yaml
    from pathlib import Path
    import resource_librarian
    spec = yaml.safe_load((Path(resource_librarian.__file__).parent / "standard/phases.yaml")
                          .read_text(encoding="utf-8"))
    find = spec["phases"]["find"]["bundle"]["tools"]
    assert "@graph_find" in find and "@graph_read" in find
    groups = spec["tool_groups"]
    expanded = set()
    for name in find + spec.get("tail", []):
        expanded |= set(groups[name[1:]]) if name.startswith("@") else {name}
    assert len(expanded) <= MAX_BUNDLE_TOOLS


def test_a_long_trace_keeps_its_first_and_last_reads_selectable_and_distinguishable(vault):
    """25 reads sharing their first 90 characters; the list names the
    total, shows the first and the last by original call number, elides the middle explicitly, and
    tells same-prefix reads apart by argument length and trace digest."""
    from resource_librarian.tools.workflows import ELIGIBLE_HEAD, ELIGIBLE_TAIL, _eligible_reads
    prefix = "x" * 90
    calls = [{"tool": "search", "ok": True, "h": f"{n:08x}" + "0" * 8,
              "args": {"query": prefix + f"-{n}"}} for n in range(1, 41)]
    calls.insert(5, {"tool": "write_note", "ok": True, "args": {}})          # not a read
    calls.insert(9, {"tool": "search", "ok": False, "args": {"query": "failed"}})
    text = _eligible_reads(calls, {"search"})
    assert text.endswith("(of 40 eligible)")
    first = text.split("; ")[0]
    assert first.startswith("eligible reads in this trace: 1 search(")      # the earliest call number
    assert "#00000001" in first and "+" in first                               # digest and elided tail
    shown = [row for row in text.split("; ") if "search(" in row]
    assert len(shown) == ELIGIBLE_HEAD + ELIGIBLE_TAIL
    numbers = [int(row.removeprefix("eligible reads in this trace: ").split(" ", 1)[0]) for row in shown]
    assert numbers[0] == 1 and numbers == sorted(numbers)
    assert numbers[-1] == len(calls)                                          # the final call, by position in the trace
    assert "more eligible reads" in text
    # Rows with the same 90 characters differ by their digest.
    assert len({row.rsplit("#", 1)[1] for row in shown}) == len(shown)
    short = _eligible_reads(calls[:3], {"search"})
    assert "more eligible reads" not in short and short.endswith("(of 3 eligible)")
    assert _eligible_reads([], {"search"}) == "this trace has no successful source reads yet"
