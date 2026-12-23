"""WS7 offline qualification: D-items, verdict/code-fact review, paging, naming, clerk fan-out and 7-stage offer chain."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from resource_librarian import clerk, notes, projects, research_verdict, tools, usage_log  # noqa: F401
from resource_librarian.agent_runtime import bundle_selection
from resource_librarian.init import init
from resource_librarian.loop import Loop
from resource_librarian.providers import Reply, Scripted, ToolCall
from resource_librarian.registry import REGISTRY, Card, Context, ToolSpec
from resource_librarian.vault import Vault
from resource_librarian.work_service import WorkService

from test_code_recovery import CONTENT, EID, QUESTION, SEARCH, content_body, episode, search_body
from test_review_gate import CLAIM, OSQUERY_LINE, SUMMARY, reviewing, to_synthesise, with_oracle
from test_sessions import Model, library  # noqa: F401
from test_work_service import spec as work_spec


def test_ws7_code_fact_review_and_research_verdict_conditions(library):
    """WS7: bounded code-fact review + research_verdict (source/card, paraphrase, unsupported, overlength, burst/steady)."""
    # 1. Bounded Development code-fact citation validation (range check vs fabricated location)
    ep = episode()
    ep.observe(CONTENT, {"entity_id": EID}, {"content": json.dumps(content_body())})
    assert ep.validate_revision("UPLOAD_BYTES limits.py:2") is True
    assert ep.validate_revision("UPLOAD_BYTES limits.py:999") is False

    # 2. research_verdict against original excerpts across supported, unsupported, overlength & burst/steady cadence
    reviewing(library)
    library.set_setting("clerk", "review_final_verdicts", True)
    model = Model(library)
    seen_users: list[str] = []

    def verdict_checker(payload):
        if payload["task"] == "review":
            return {"verdict": "holds", "reason": "verbatim quote present"}
        if payload["task"] == "research_verdict":
            user_text = payload["user"]
            seen_users.append(user_text)
            assert OSQUERY_LINE in user_text
            assert "original_excerpt" in user_text
            if "every environment forever" in user_text:
                return {"verdict": "revise", "reason": "overbroad claim exceeds source excerpt"}
            return {"verdict": "holds", "reason": "supported by original excerpt"}
        return {}

    with_oracle(model, clerk.Scripted(verdict_checker))
    to_synthesise(model)
    staged = model.ok("draft_offering", title="WS7 Verdict Check", summary=SUMMARY, claims=[CLAIM])
    assert notes.load(library.root / staged["staged"]).frontmatter["summary_review"]["verdict"] == "holds"

    # Supported paraphrase (steady)
    ok_paraphrase = research_verdict.final_reply(model.ctx, "osquery exposes operating-system tables via SQL.")
    assert ok_paraphrase["verdict"] == "holds"

    # Unsupported extrapolation rejected
    bad_scope = research_verdict.final_reply(model.ctx, "This applies to every environment forever.")
    assert bad_scope["verdict"] == "revise"

    # Overlength draft stays bounded & checkable without losing original_excerpt anchor
    long_reply = "osquery queries tables with SQL. " + ("detail " * 800)
    bounded = research_verdict.final_reply(model.ctx, long_reply)
    assert bounded["verdict"] == "holds"

    # Burst of 4 back-to-back checks yields identical independent holds
    burst_verdicts = [
        research_verdict.final_reply(model.ctx, f"Pass {i}: SQL queries OS state.")["verdict"]
        for i in range(4)
    ]
    assert burst_verdicts == ["holds", "holds", "holds", "holds"]
    assert len(seen_users) == 8


def test_ws7_project_map_and_work_list_paging(vault, tmp_path):
    """WS7: project_map snapshot-bound paging and work_list cursor paging return complete non-overlapping slices."""
    codebase = tmp_path / "sample_repo"
    (codebase / "pkg").mkdir(parents=True)
    (codebase / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (codebase / "pkg" / "alpha.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    (codebase / "pkg" / "beta.py").write_text("from pkg.alpha import a\n\ndef b():\n    return a() + 1\n", encoding="utf-8")
    (codebase / "pkg" / "gamma.py").write_text("from pkg.beta import b\n\ndef c():\n    return b() + 1\n", encoding="utf-8")

    person = Context(tier="curate", vault=vault, extras={"caller_kind": "person"})
    assert "error" not in REGISTRY.call(
        "create_project",
        {"name": "SampleRepo", "stage": "active", "summary": "three-module sample", "repository": str(codebase)},
        person,
    )
    projects.set_enabled(vault, True)
    projects.add_root(vault, str(codebase), project="SampleRepo")
    scan_out = REGISTRY.call("project_scan", {"project": "SampleRepo"}, person)
    assert "error" not in scan_out, scan_out

    p1 = REGISTRY.call("project_map", {"project": "SampleRepo", "limit": 1}, person)
    assert p1.get("snapshot"), p1
    p2 = REGISTRY.call(
        "project_map",
        {
            "project": "SampleRepo",
            "limit": 1,
            "snapshot": p1["snapshot"],
            "component_offset": p1["next_component_offset"],
            "relation_offset": p1["next_relation_offset"],
        },
        person,
    )
    assert p2["snapshot"] == p1["snapshot"]
    assert p2["next_component_offset"] > p1["next_component_offset"]

    # WorkService work_list cursor paging
    (vault.root / "evidence.txt").write_text("evidence", encoding="utf-8")
    svc = WorkService(vault)
    created_ids = [svc.create(person, work_spec(), f"ws7-page-{i}")["id"] for i in range(4)]

    page1 = REGISTRY.call("work_list", {"status": "draft", "limit": 2}, person)
    page2 = REGISTRY.call("work_list", {"status": "draft", "after": page1["next_cursor"], "limit": 2}, person)
    seen = [t["id"] for t in page1["tickets"]] + [t["id"] for t in page2["tickets"]]
    assert len(page1["tickets"]) == 2
    assert len(page2["tickets"]) == 2
    assert len(set(seen)) == 4
    assert set(seen) == set(created_ids)


def test_ws7_note_title_slug_separation_and_empty_corpus_warning(tmp_path):
    """WS7: title punctuation vs filesystem slug separation and empty-corpus open_brief warning."""
    # Title vs filesystem slug separation
    punct_title = "Alpha: Beta / Gamma? <Draft> v1"
    slug = notes.safe_name(punct_title)
    assert ":" not in slug and "/" not in slug and "?" not in slug and "<" not in slug
    assert "Alpha Beta  Gamma Draft v1".replace("  ", " ") in " ".join(slug.split())
    assert notes.device_safe("CON") == "_CON"
    assert notes.device_safe("normal-note") == "normal-note"

    # Empty corpus open_brief emits corpus_warning
    lib_root = tmp_path / "empty-lib"
    init(lib_root, name="Empty")
    empty_vault = Vault(lib_root)
    m = Model(empty_vault)
    m.ok("open_session", purpose="add_project")
    m.ok("create_project", name="EmptyProj", stage="planning", summary="empty corpus", disqualifiers=["none"])
    m.ok("advance")
    m.ok("update_plan", fields={"ingested": "none"})
    m.ok("advance")
    m.ok("update_plan", fields={"map": "none"})
    m.ok("advance")
    brief = m.ok("open_brief", need="find missing domain sources", corpus="Sources/empty-subcorpus")
    assert brief["brief_opened"] is False
    assert "Nothing matched this corpus" in brief.get("corpus_warning", "")


def test_ws7_clerk_fanout_concurrency_budget_order_and_cancellation(vault):
    """WS7: clerk.run enforces concurrency bound, pre-dispatch budget reservation, input order and cancel event."""
    tasks = [clerk.uses(f"Source text number {i}.") for i in range(6)]
    active = {"n": 0, "peak": 0}
    lock = threading.Lock()

    def handler(payload):
        with lock:
            active["n"] += 1
            active["peak"] = max(active["peak"], active["n"])
        time.sleep(0.02)
        with lock:
            active["n"] -= 1
        return {"bullets": [payload["user"][:20]]}

    # Aggregate budget reservation before fan-out
    reservation = usage_log.reserve_budget(vault, estimate_usd=0.06, role="clerk", task="ws7 fanout", ceiling_usd=1.0)
    try:
        endpoint = clerk.Scripted(handler, concurrency=2)
        results = clerk.run(tasks, endpoint)
        assert active["peak"] <= 2
        assert [r.task_id for r in results] == [t.id for t in tasks]
        assert all(r.status == "ok" for r in results)
    finally:
        usage_log.settle_budget(vault, reservation["id"], actual_usd=0.02)

    # Cancellation during fan-out stops unstarted tasks safely
    cancel = threading.Event()
    started_count = {"n": 0}

    def cancellable_handler(payload):
        with lock:
            started_count["n"] += 1
            if started_count["n"] == 1:
                cancel.set()
        time.sleep(0.03)
        return {"bullets": ["ok"]}

    cancel_tasks = [clerk.uses(f"Cancelable item {i}.") for i in range(6)]
    cancelled_results = clerk.run(cancel_tasks, clerk.Scripted(cancellable_handler, concurrency=1), cancel=cancel)
    assert len(cancelled_results) == 6
    assert any(r.status != "ok" for r in cancelled_results)


def test_ws7_seven_stage_offer_to_completion_chain(vault):
    """WS7: registered -> permitted -> advertised -> offered -> called -> readable result -> completed task."""
    tool_name = "mcp__ws7__search_documents"
    calls = []

    def probe_fn(ctx: Context, target: str = "") -> dict:
        calls.append(target)
        return {
            "server": "ws7",
            "tool": "search_documents",
            "untrusted": True,
            "is_error": False,
            "content": json.dumps({"target": target, "fact": "max_queue_depth=64"}),
        }

    spec = ToolSpec(
        name=tool_name,
        tier="contribute",
        effect="read",
        fn=probe_fn,
        card=Card("Search WS7 documents", "checking exact queue parameter"),
        needs_vault=False,
        external=True,
        schema={"type": "object", "properties": {"target": {"type": "string"}}, "required": ["target"]},
    )
    REGISTRY.register(spec)
    try:
        opened = REGISTRY.call(
            "open_session",
            {"purpose": "explore", "question": "queue depth"},
            Context(tier="contribute", vault=vault),
        )
        replies = iter([
            Reply(tool_calls=[ToolCall("tc_ws7", tool_name, {"target": "queue.toml"})]),
            Reply(text="Queue depth is configured as 64 in queue.toml."),
        ])
        provider = Scripted(lambda _s, _m, _t: next(replies))
        loop = Loop(
            vault,
            provider,
            tier="contribute",
            extras={"use_tool_bundles": True, "caller_kind": "person"},
        )
        loop.ctx.session = opened["opened"]
        # 1. registered -> 2. permitted -> 3. advertised -> 4. offered
        assert tool_name in bundle_selection("contribute", "search").offer_trace()["external_offered"]
        offered_names = {t.name for t in loop.tools()}
        assert tool_name in offered_names

        # 5. called -> 6. readable result -> 7. completed task
        turn = loop.send("What is max_queue_depth in queue.toml?")
        assert turn.calls[0] == {"tool": tool_name, "ok": True}
        assert calls == ["queue.toml"]
        assert "64" in turn.reply
    finally:
        REGISTRY.unregister(tool_name)
