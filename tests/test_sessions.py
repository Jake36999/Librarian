"""Session replays: a scripted model walks each purpose through the registry,
exactly as a surface would, and the artefacts are checked."""
import hashlib
import json
import threading
import time
from pathlib import Path

import pytest

from resource_librarian import clerk, notes, tools  # noqa: F401  (registers tools)
from resource_librarian.registry import REGISTRY, Context
from resource_librarian.session import SessionStore
from resource_librarian.vault import render_config

from conftest import add_source

OSQUERY_LINE = "Exposes the operating system as a relational database you query with SQL."


@pytest.fixture
def library(vault):
    add_source(vault.root, "osquery", OSQUERY_LINE,
               "Query operating system state such as processes and open sockets.")
    add_source(vault.root, "duckdb", "An in-process analytical SQL database for a laptop.",
               "Analytical queries over local files.")
    add_source(vault.root, "falco", "Watches kernel system calls and alerts on suspicious "
               "process behaviour.", "Runtime security for hosts and containers.")
    add_source(vault.root, "painter", "Draws pictures of cats.", "Illustration.")
    return vault


def enable_oracle(vault, endpoint=None):
    """Assign an independent Lead/Oracle pair and return the Oracle endpoint."""
    from resource_librarian.role_routes import RoleRouteBinding, RoleRouteStore
    rows = RoleRouteStore(vault).raw()
    rows["lead"] = RoleRouteBinding(role="lead", host_id="preset-deepinfra",
                                    model_id="zai-org/GLM-5.3", protocol="openai_chat",
                                    source="explicit")
    rows["oracle"] = RoleRouteBinding(role="oracle", host_id="preset-deepinfra",
                                      model_id="google/gemma-4-26B-A4B-it", protocol="openai_chat",
                                      source="explicit")
    RoleRouteStore(vault).save(rows)
    if endpoint is not None:
        return endpoint
    return clerk.Scripted(lambda payload: {"verdict": "holds", "counter_quote": "", "reason": "checked"}
                          if payload["task"] == "review" else {})


class Model:
    """A scripted model: calls tools through the registry and keeps its context."""

    def __init__(self, vault, tier="contribute"):
        self.ctx = Context(tier=tier, vault=vault)

    def __call__(self, _tool, **arguments):
        return REGISTRY.call(_tool, arguments, self.ctx)

    def ok(self, _tool, **arguments):
        result = self(_tool, **arguments)
        assert "error" not in result, result
        return result

    def person(self, question_id, answer):
        person = Context(tier="curate", vault=self.ctx.vault, session=self.ctx.session)
        result = REGISTRY.call("answer", {"question_id": question_id, "answer": answer}, person)
        assert "error" not in result, result

    def decide_all(self, keep):
        status = self.ok("session_status")
        for c in status["candidates"]:
            if c["disposition"] != "undecided":
                continue
            if c["source"] in keep:
                self.ok("decide", source=c["source"], disposition="keep",
                        role="exposes host state to queries", reason="answers the need")
            else:
                self.ok("decide", source=c["source"], disposition="reject",
                        reason="does not do the job")

    def run_rounds(self, queries, brief=""):
        """Rounds until the stopping rule fires (the second identical round adds nothing)."""
        for _ in range(4):
            self.ok("research_round", queries=queries, brief=brief)
            if self.ok("checkpoint", learned="the field says 'host instrumentation'",
                       subthreads=["host tables", "event streams"],
                       next_targets=["osquery tables"])["stop"]:
                return
        raise AssertionError("the stopping rule never fired")


def test_add_project_walk(library):
    m = Model(library)
    m.ctx.extras["oracle"] = enable_oracle(library)
    opened = m.ok("open_session", purpose="add_project")
    assert opened["session"]["phase"] == "frame"

    gated = m("draft_offering", title="x", summary="x", claims=[])
    assert gated["refused"] == "PHASE_GATE" and "synthesise" in gated["detail"]
    assert gated["session"]["phase"] == "frame"                     # envelope on refusals too

    assert m.ok("advance")["moved"] is False
    m.ok("create_project", name="Host Watch", stage="planning", summary="Watch our hosts.",
         constraints={"license_class": "Permissive"}, disqualifiers=["requires a GPU"])
    assert m.ok("advance")["moved"] == "ingest"
    m.ok("update_plan", fields={"ingested": "none"})
    m.ok("advance")
    orient = m.ok("search", query="operating system state", intent="orient")
    assert orient["session"]["phase"] == "map"
    m.ok("update_plan", fields={"map": "host tooling is held under Unfiled"})
    m.ok("advance")

    brief = m.ok("open_brief", need="query operating system state as a database")
    assert brief["brief"] == "B1"                           # the project's disqualifier counts
    moved = m.ok("advance")["moved"]
    if moved == "search":
        m.run_rounds(["operating system state database", "process sockets"], brief="B1")
        assert m.ok("advance")["moved"] == "judge"
    else:
        assert moved == "judge"
        m.ok("add_candidate", source="osquery", brief="B1")
    m.decide_all(keep={"osquery"})
    m.ok("record_assumptions", assumptions=[])
    m.ok("advance")

    m.ok("record_synthesis", outcome="offering", together="osquery alone covers the need",
         unknowns="performance at fleet scale", open_first="osquery")
    bad = m("draft_offering", title="Host Watch Starter", summary="Start with osquery.",
            claims=[{"text": "osquery runs on GPUs", "source": "osquery",
                     "quote": "osquery is accelerated by CUDA kernels on the GPU"}])
    assert bad["refused"] == "EVIDENCE_QUOTE_VERIFIED"
    assert not list((library.librarian / "staging").rglob("*.md"))
    staged = m.ok("draft_offering", title="Host Watch Starter", summary="Start with osquery.",
                  claims=[{"text": "osquery turns host state into SQL tables",
                           "source": "osquery", "quote": OSQUERY_LINE.lower()}])
    asked = m.ok("promote_offering", offering=staged["offering"])
    assert asked["needs_person"] and asked["kind"] == "confirm"
    assert m.ok("advance")["moved"] is False                 # an unanswered question blocks
    m.person(asked["question_id"], "yes")
    promoted = m.ok("promote_offering", offering=staged["offering"])
    note = notes.load(library.root / promoted["promoted"])
    assert promoted["promoted"] == "Offerings/Host Watch/Host Watch Starter.md"
    assert promoted["findable"]                              # R13: indexed, found by title
    assert note.frontmatter["session"] == m.ctx.session and note.frontmatter["status"] == "active"
    assert "> exposes the operating system" in note.body

    m.ok("advance")
    assert m.ok("close_session", summary="s", gaps="g")["closed"] is False
    m.ok("close_brief", brief="B1", coverage="covered", note="answered by osquery")
    assert m.ok("close_session", summary="Framed Host Watch; osquery offered.",
                gaps="nothing on fleet-scale performance")["closed"]
    reopened = m.ok("resume_session", session_id=m.ctx.session)
    assert reopened["status"] == "open" and reopened["history"][-1] == "check_out"


def test_explore_asks_for_disqualifiers_and_widens(library):
    m = Model(library)
    m.ok("open_session", purpose="explore", question="kernel-level monitoring")
    m.ok("advance")
    m.ok("update_plan", fields={"map": "a little host tooling"})
    m.ok("advance")
    asked = m.ok("open_brief", need="watch kernel calls")
    assert asked["needs_person"] and asked["brief_opened"] is False
    assert m.ok("advance")["moved"] is False
    m.person(asked["question_id"], "must not need a kernel module")
    m.ok("open_brief", need="zzqx unmatched wording", disqualifiers=["needs a kernel module"])
    assert m.ok("advance")["moved"] == "search"
    for _ in range(2):
        m.ok("research_round", queries=["zzqx unmatched wording"], brief="B1")
    status = m.ok("session_status")
    assert "widen the vocabulary" in status["next"] and "target='need'" in status["next"]
    assert m.ok("advance", target="need", reason="widen")["back"]


def test_judge_decides_a_run_of_off_topic_hits_in_one_call(library):
    """2026-11-20 research run: 82 candidates, one charged decide each, a Judge budget of 27.
    Hits sharing one reason are settled together; a kept one still names its own role."""
    m = Model(library)
    m.ok("open_session", purpose="explore", question="host state as a database")
    m.ok("advance")
    m.ok("update_plan", fields={"map": "host tooling"})
    m.ok("advance")
    m.ok("open_brief", need="query operating system state", disqualifiers=["needs a GPU"])
    m.ok("advance")
    if m.ok("session_status")["phase"] == "search":
        m.run_rounds(["zzqx unmatched wording"], brief="B1")
        assert m.ok("advance")["moved"] == "judge"
    for name in ("painter", "falco", "duckdb", "osquery"):
        m.ok("add_candidate", source=name, brief="B1")
    budget = m.ok("session_status")["budget_left"]

    assert "error" in m("decide", source=["duckdb", "osquery"], disposition="keep", role="x",
                        reason="both fit")
    assert "error" in m("decide", source=["painter", "nonesuch"], disposition="reject",
                        reason="off topic")
    assert m.ok("session_status")["budget_left"] == budget        # refusals are free
    out = m.ok("decide", source=["painter", "falco", "duckdb"], disposition="reject",
               reason="does not expose host state as tables")
    assert out["decided"] == ["painter", "falco", "duckdb"]
    assert out["undecided_left"] == 1 and out["undecided"] == ["osquery"]
    assert m.ok("session_status")["budget_left"] == budget - 1    # one call, one unit
    out = m.ok("decide", source="osquery", disposition="keep", role="host state as SQL",
               reason="answers the need")
    assert out["undecided_left"] == 0 and "undecided" not in out


def test_apply_as_a_reader(library):
    m = Model(library, tier="consult")
    assert m("open_session", purpose="explore")["refused"] == "TIER_REFUSED"
    m.ok("open_session", purpose="apply")
    m.ok("update_plan", fields={"question": "need host inventory for our agent"})
    m.ok("advance")
    m.ok("search", query="operating system state")
    assert m("create_project", name="x", stage="x", summary="x")["refused"] == "TIER_REFUSED"
    m.ok("log_use", source="osquery", used_for="inventory tables")
    m.ok("advance")
    recorded = m.ok("record_application", title="Host Inventory", stage="prototype",
                    outcome="worked", sources_used=["osquery"], needed="host inventory",
                    found_and_taken="osquery tables", replaced="a shell script",
                    should_learn="nothing missing")
    assert recorded["recorded"] == "Applications/Application - Host Inventory.md"
    assert m.ok("close_session", summary="used osquery", gaps="none")["closed"]


def test_suggest_reads_the_project_and_never_writes_it(library, tmp_path):
    project = tmp_path / "hostwatch"
    project.mkdir()
    (project / "README.md").write_text("HostWatch collects process lists from every server "
                                       "with a cron job and a shell script.\n")
    before = hashlib.sha256((project / "README.md").read_bytes()).hexdigest()
    config = library.config()
    config["promotion"]["mode"] = "agent"
    library.config_path.write_text(render_config(config))

    m = Model(library)
    m.ctx.extras["oracle"] = enable_oracle(library)
    m.ok("create_project", name="HostWatch", stage="active", summary="Watches hosts.",
         disqualifiers=["requires a GPU"], repository=str(project))
    m.ok("open_session", purpose="suggest", project="HostWatch")
    m.ok("advance")
    # Off by default - the model is refused, and Map does not ask for it
    assert m("read_project")["refused"] == "PROJECT_ACCESS_OFF"
    assert "read_project" not in " ".join(m.ok("session_status")["open_items"])
    from resource_librarian import projects                   # the person allows the folder
    projects.set_enabled(library, True)
    added = projects.add_root(library, str(project), project="HostWatch")
    assert added["scaffold"]["state"] == "created"
    # Explicit fixture ownership is independent of permission to read it.
    from resource_librarian import content_roots
    content_roots._write_json(content_roots.manifest_path(library.root), {
        'version': 1, 'roots': [{'path': '.', 'access': 'read_write'},
            {'path': str(project), 'access': 'read_only', 'attached': True,
             'authorship': 'owner_created'}], 'excludes': []})
    assert "read_project" in " ".join(m.ok("session_status")["open_items"])
    listing = m.ok("read_project")
    assert listing["files"] == ["README.md"]
    assert m("read_project", path="../../etc/passwd")["error"] == "invalid_arguments"
    m.ok("read_project", path="README.md")
    logged = (project / "librarian-app" / "logs" / "access.jsonl").read_text(encoding="utf-8")
    assert '"path": "README.md"' in logged
    m.ok("update_plan", fields={"map": "the project scripts what osquery does"})
    m.ok("advance")
    m.run_rounds(["collect process lists from servers"])
    from resource_librarian.tools import sessions as session_tools
    assert session_tools._project_candidate_evidence(m.ctx, "project:README.md", "collects process lists from every server with a cron job")
    native = m.ok("add_candidate", source="project:README.md",
                  quote="collects process lists from every server")
    assert native["acceptance_state"] == "project_file"
    m.ok("advance")
    m.decide_all(keep={"osquery", "project:README.md"})
    m.ok("record_assumptions", assumptions=[])
    m.ok("advance")
    m.ok("record_synthesis", outcome="offering", together="replace the script with osquery",
         unknowns="agent footprint")
    staged = m.ok("draft_offering", title="Replace The Cron Script", kind="suggestion",
                  summary="osquery could replace the cron job.",
                  claims=[{"text": "the project scrapes process lists by hand",
                           "source": "project:README.md",
                           "quote": "collects process lists from every server with a cron job"},
                          {"text": "osquery exposes that state as tables", "source": "osquery",
                           "quote": "Exposes the operating system as a relational database"}])
    promoted = m.ok("promote_offering", offering=staged["offering"])
    assert promoted["by"] == "agent setting"
    body = (library.root / promoted["promoted"]).read_text()
    assert "`project:README.md`" in body and "[[osquery]]" in body
    fm, _, _ = notes.parse(body)
    project_claim = next(item for item in fm["claim_sources"] if item["source"] == "project:README.md")
    assert project_claim["project_evidence"]["sha256"] == before
    assert project_claim["project_evidence"]["quote"] == "collects process lists from every server with a cron job"
    assert project_claim["project_evidence"]["offset"] == 0
    assert project_claim["project_evidence"]["page_sha256"] == before
    assert hashlib.sha256((project / "README.md").read_bytes()).hexdigest() == before
    # A different session has no inherited page receipt; it reopens through its own access.
    independent = Model(library)
    independent.ok("open_session", purpose="suggest", project="HostWatch")
    independent.ok("advance")
    evidence = project_claim["project_evidence"]
    from resource_librarian.tools import sessions as session_tools
    assert session_tools._quote_source(independent.ctx, None, "project:README.md", evidence["quote"]) == ("", "")
    checked = independent.ok("verify_project_evidence", project="HostWatch", path="README.md", expected=evidence)
    assert checked["status"] == "matched"
    # Verification is not a source-page delivery to this agent.
    assert session_tools._quote_source(independent.ctx, None, "project:README.md", evidence["quote"]) == ("", "")
    reread = independent.ok("read_project", path="README.md", offset=evidence["offset"])
    assert reread["sha256"] == evidence["sha256"] and reread["revision"] == evidence["revision"]
    excerpt = reread["text"][:evidence["length"]]
    assert hashlib.sha256(excerpt.encode("utf8")).hexdigest() == evidence["page_sha256"]
    assert evidence["quote"] in excerpt
    assert session_tools._quote_source(independent.ctx, None, "project:README.md", evidence["quote"])[0] == "project:README.md"
    changed = {**evidence, "sha256": "0" * 64}
    assert independent.ok("verify_project_evidence", project="HostWatch", path="README.md", expected=changed)["status"] == "changed"
    changed_page = {**evidence, "page_sha256": "0" * 64}
    assert independent.ok("verify_project_evidence", project="HostWatch", path="README.md", expected=changed_page)["status"] == "changed"
    changed_quote = {**evidence, "quote": "this quote is not in the source"}
    assert independent.ok("verify_project_evidence", project="HostWatch", path="README.md", expected=changed_quote)["status"] == "changed"
    incomplete = {**evidence, "length": evidence["length"] + 1}
    assert independent.ok("verify_project_evidence", project="HostWatch", path="README.md", expected=incomplete)["status"] == "incomplete"
    original = (project / "README.md").read_bytes()
    (project / "README.md").write_bytes(original + b"changed source")
    try:
        assert independent.ok("verify_project_evidence", project="HostWatch", path="README.md", expected=evidence)["status"] == "changed"
    finally:
        (project / "README.md").write_bytes(original)
    forbidden = independent("verify_project_evidence", project="HostWatch", path="../outside.txt", expected=evidence)
    assert "error" in forbidden
    projects.set_enabled(library, False)
    assert independent("read_project", path="README.md")["refused"] == "PROJECT_ACCESS_OFF"
    assert independent("verify_project_evidence", project="HostWatch", path="README.md", expected=evidence)["refused"] == "PROJECT_ACCESS_OFF"
    # The project's own files remain untouched; only its access sidecar is added.
    assert sorted(p.name for p in project.iterdir()) == ["README.md", "librarian-app"]


def test_budget_is_enforced_and_harness_is_free(library):
    config = library.config()
    config["session"] = {"map": 2}
    library.config_path.write_text(render_config(config))
    m = Model(library)
    m.ok("open_session", purpose="explore", question="q")
    m.ok("advance")
    for _ in range(2):
        m.ok("search", query="database")
    spent = m("search", query="database")
    assert spent["refused"] == "BUDGET_SPENT" and spent["session"]["budget_left"] == 0
    assert "error" not in m("session_status")
    # Looking at what its workflows did is still possible (2026-11-19 workflow review).
    assert "refused" not in m("list_workflows") and "refused" not in m("run_list")
    # The budget is the model's: the person's own reads in the thread (the
    # pane's lens list) are neither refused by it nor charged to it.
    person = Context(tier="curate", vault=library, session=m.ctx.session)
    listed = REGISTRY.call("lens_suggest", {"limit": 12}, person)
    assert "refused" not in listed and listed["session"]["budget_left"] == 0
    m.ok("update_plan", fields={"map": "done"})
    assert m.ok("advance")["moved"] == "need"
    assert m.ok("search", query="database")["session"]["budget_left"] > 0


def test_park_resume_and_log_replay(library):
    m = Model(library)
    m.ok("open_session", purpose="explore", question="q")
    session_id = m.ctx.session
    m.ok("park_session", note="lunch")
    assert "error" not in m("search", query="x")              # still reads (2026-10-03)
    assert m("write_note", folder="Notes", name="x", body="y")["refused"] == "SESSION_REQUIRED"
    other = Model(library)
    state = other.ok("resume_session", session_id=session_id)
    assert state["status"] == "open" and state["question"] == "q"
    events = (library.work("sessions") / f"{session_id}.jsonl").read_text().splitlines()
    assert len(events) >= 4
    assert SessionStore(library).load(session_id).status == "open"


def test_ask_user_blocks_until_a_person_answers(library):
    """The bug this fixes: answering a question used to be inert - nothing
    fed it back to the call that asked it, or woke it up. With a `Waiters`
    behind it (as the real app always has, via `App._extras()`), `ask_user`
    now blocks the calling thread and returns with the real answer, the same
    handshake `Broker.check()` already uses for a permission gate."""
    from resource_librarian.tools.sessions import Waiters

    waiters = Waiters(timeout=5)
    m = Model(library)
    m.ctx.extras["waiters"] = waiters
    m.ok("open_session", purpose="explore", question="kernel-level monitoring")

    outcome: dict = {}
    asking = threading.Thread(target=lambda: outcome.update(
        m.ok("ask_user", question="Which host is this for?")))
    asking.start()

    # Answering races the asking thread reaching `waiters.wait`: retry, the
    # same as any test of a blocking handshake, rather than assume a delay.
    person = Context(tier="curate", vault=library, session=m.ctx.session,
                     extras={"waiters": waiters})
    woken, question_id, deadline = False, "", time.time() + 2
    while time.time() < deadline and not woken:
        open_questions = SessionStore(library).load(m.ctx.session).open_questions()
        if open_questions:
            question_id = open_questions[0]["id"]
            woken = REGISTRY.call("answer", {"question_id": question_id,
                                             "answer": "Prod-01"}, person)["resumed"]
        if not woken:
            time.sleep(0.02)
    asking.join(timeout=2)
    assert woken, "the question was never actually pending when answered"
    assert not asking.is_alive(), "ask_user never returned once answered"
    assert outcome["question_id"] == question_id
    assert outcome["question"] == "Which host is this for?"
    assert outcome["answer"] == "Prod-01"
    assert "needs_person" not in outcome


def test_ask_user_without_a_waiter_still_returns_immediately(library):
    """No `Waiters` in extras (a scripted test with no App behind it, like
    every other test in this file): the old, non-blocking shape."""
    m = Model(library)
    m.ok("open_session", purpose="explore", question="kernel-level monitoring")
    asked = m.ok("ask_user", question="Which host is this for?")
    assert asked["needs_person"] and asked["question_id"] == "q1"
    assert "answer" not in asked


def test_an_unanswered_question_times_out_and_parks(library):
    from resource_librarian.tools.sessions import Waiters

    waiters = Waiters(timeout=0.05)
    m = Model(library)
    m.ctx.extras["waiters"] = waiters
    m.ok("open_session", purpose="explore", question="kernel-level monitoring")
    asked = m("ask_user", question="Nobody will answer this")
    assert asked["refused"] == "PERMISSION_UNANSWERED"
    assert SessionStore(library).load(m.ctx.session).status == "parked"


def test_every_gated_tool_is_registered():
    from resource_librarian.session import HARNESS, WRITES
    assert set(WRITES) <= set(REGISTRY.names())
    assert set(HARNESS) <= set(REGISTRY.names())


def test_cached_engine_sees_new_notes(vault):
    from resource_librarian.tools.library import engine_for
    ctx = Context(tier="contribute", vault=vault)
    engine_for(ctx, refresh=False)                     # built, not refreshed
    add_source(vault.root, "osquery", OSQUERY_LINE)
    assert engine_for(ctx).index.note_row("osquery") is not None


def _to_need_phase(m, question: str) -> None:
    m.ok("open_session", purpose="explore", question=question)
    m.ok("advance")                                     # frame -> map
    m.ok("update_plan", fields={"map": "done"})
    m.ok("advance")                                     # map -> need


def test_open_brief_asks_the_clerk_to_translate_the_need_into_queries(library):
    def answers(payload):
        return {"queries": ["kernel syscalls", "runtime security"]} \
            if payload["task"] == "queries" else {}
    m = Model(library)
    m.ctx.extras["clerk"] = clerk.Scripted(answers)
    _to_need_phase(m, "watch process behaviour")
    out = m.ok("open_brief", need="watch kernel calls", disqualifiers=["needs a GPU"])
    assert out["suggested_queries"] == ["kernel syscalls", "runtime security"]


def test_open_brief_degrades_to_the_need_itself_with_no_clerk(library):
    m = Model(library)                          # no clerk configured
    _to_need_phase(m, "watch process behaviour")
    out = m.ok("open_brief", need="watch kernel calls", disqualifiers=["needs a GPU"])
    assert out["suggested_queries"] == ["watch kernel calls"]


def test_the_envelope_carries_the_project_once_set(library):
    """The Desk (2B) and the pane's ⋮ menu both read the session's project off
    every tool result's envelope, not just session_status/resume_session's
    full to_dict - a call that only sets it (create_project) must show it too."""
    m = Model(library)
    m.ok("open_session", purpose="add_project", question="q")
    out = m.ok("create_project", name="Host Watch", stage="active", summary="s")
    assert out["session"]["project"] == "Host Watch"


def test_a_skipped_search_hands_the_briefs_held_sources_to_judge(library):
    """2026-11-18: when every brief was already `covered`, Search was skipped and Judge had
    no candidates, so an agent following `next` recorded `nothing`. What the brief's own
    search holds now becomes its candidates."""
    m = Model(library)
    m.ok("open_session", purpose="explore", question="what exposes host state to SQL?")
    m.ok("advance")
    m.ok("search", query="operating system state", intent="orient")
    m.ok("update_plan", fields={"map": "host tooling is held under Unfiled"})
    m.ok("advance")
    brief = m.ok("open_brief", need="operating system state as a relational SQL database",
                 disqualifiers=["requires a GPU"])
    assert brief["verdict"] == "covered" and "osquery" in brief["already_held"]
    moved = m.ok("advance")
    assert moved["moved"] == "judge" and "skipped" in moved
    assert set(moved["candidates_from_briefs"]) == set(brief["already_held"])
    held = {c["source"]: c for c in m.ok("session_status")["candidates"]}
    assert set(held) == set(brief["already_held"]) and held["osquery"]["brief"] == "B1"
    m.decide_all(keep={"osquery"})
    m.ok("record_assumptions", assumptions=[])
    assert m.ok("advance")["moved"] == "synthesise"


def test_a_stop_after_an_empty_library_round_keeps_the_named_targets_open(library):
    """F-B4-9: the stopping rule fired on one empty vault round while the Lead's next
    targets were an outside code graph; the reply now says the targets are still open."""
    m = Model(library)
    m.ok("open_session", purpose="explore", question="where is the manifest doctor?")
    m.ok("advance")
    m.ok("update_plan", fields={"map": "the vault holds no code notes"})
    m.ok("advance")
    m.ok("open_brief", need="zzqx manifest doctor", disqualifiers=["none"])
    assert m.ok("advance")["moved"] == "search"
    m.ok("research_round", queries=["zzqx manifest doctor nothing matches"], brief="B1")
    named = ["example_toolchain graph: entities matching 'manifest doctor'"]
    reply = m.ok("checkpoint", learned="the vault holds nothing; the code graph does",
                 subthreads=["where it lives", "what main does"], next_targets=named)
    assert reply["stop"] is True
    assert reply["open_targets"] == named
    # A caller branching on the library rule alone still sees the outside targets.
    assert reply["library_stop"] is True and reply["external_targets_outstanding"] is True
    assert reply["targets_outstanding"] is True
    assert "library rounds only" in reply["note"] and "outside graph" in reply["note"]


def test_named_targets_stay_open_while_library_search_continues(library):
    """A library continuation must not make explicitly named follow-up targets disappear."""
    m = Model(library)
    m.ok("open_session", purpose="explore", question="how is host state queried?")
    m.ok("advance")
    m.ok("update_plan", fields={"map": "compare host-state sources"})
    m.ok("advance")
    m.ok("open_brief", need="operating system state as a relational database",
         disqualifiers=["requires a GPU"])
    assert m.ok("advance")["moved"] == "search"
    m.ok("research_round", queries=["osquery relational operating system state"], brief="B1")
    named = ["external graph: inspect the host query implementation"]

    reply = m.ok("checkpoint", learned="the first source is useful; compare the implementation",
                 subthreads=["catalogue coverage", "implementation details"],
                 next_targets=named)

    assert reply["stop"] is False
    assert reply["library_stop"] is False
    assert reply["targets_outstanding"] is True
    assert reply["open_targets"] == named


def test_unobserved_code_entity_handles_are_refused_as_candidates(library):
    """F-B4-10: a copied citation is required, with a remedy for each unsupported spelling."""
    m = Model(library)
    m.ok("open_session", purpose="explore", question="where is the manifest doctor?")
    m.ok("advance")
    m.ok("update_plan", fields={"map": "the vault holds no code notes"})
    m.ok("advance")
    m.ok("open_brief", need="zzqx manifest doctor", disqualifiers=["none"])
    assert m.ok("advance")["moved"] == "search"
    eid = "cb5b118cda4c0c82641e8c6a62e26f2f61b9967afb611070d716ee1c7dc715ae"
    for spelling in (f"example_toolchain/entity:entity:{eid}", f"entity:entity:{eid}", f"entity:{eid}"):
        out = m("add_candidate", source=spelling, brief="B1")
        assert out.get("refused") == "CODE_ENTITY_NOT_OBSERVED", out
        assert "session" in out["detail"] or "full cite_as" in out["detail"]
        assert "no note named" not in json.dumps(out)


def test_an_apply_thread_answered_from_a_graph_logs_the_handle_a_tool_returned(library):
    # F-B4-28: Find offers the graph tools, but log_use took only vault
    # notes, so a thread answered from a code graph could not meet its gate and stayed open.
    handle = "toolchain/entity:entity:" + "ab" * 32
    m = Model(library, tier="consult")
    m.ok("open_session", purpose="apply", question="where is the forbidden-import check?")
    m.ok("advance")
    invented = m("log_use", source="toolchain/entity:entity:" + "cd" * 32, used_for="x")
    assert "error" in invented and "cite_as" in str(invented)
    m.ctx.extras["_outside_handles"] = {handle}          # what the loop shares after a Geo call
    assert m.ok("log_use", source=handle, used_for="located the check")["kind"] == "graph"
    assert m("log_use", source="toolchain/doc:9", used_for="x").get("error")
    assert m.ok("log_use", source="osquery", used_for="inventory")["logged"] == "osquery"
    assert m.ok("advance")                                # the find gate is met
    uses = SessionStore(library).load(m.ctx.session).uses
    assert [u.get("kind") for u in uses] == ["graph", None]


def test_project_quote_enforces_project_read_path_boundaries(vault, tmp_path, monkeypatch):
    from resource_librarian import projects
    from resource_librarian.tools import sessions
    root = tmp_path / "project"
    root.mkdir()
    for name in ("README.md", ".env", ".git/config", "librarian-app/private.txt"):
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("fixture quote", encoding="utf8")
    outside = tmp_path / "outside.txt"
    outside.write_text("fixture quote", encoding="utf8")
    monkeypatch.setattr(sessions, "_project_root", lambda ctx, project: root.resolve())
    monkeypatch.setattr(projects, "log", lambda *args, **kwargs: None)
    monkeypatch.setattr(projects, "revision", lambda *args: "fixture-revision")
    monkeypatch.setattr(projects, "file_dirty", lambda *args: False)
    sid = SessionStore(vault).new("suggest", project="example").id
    ctx = Context(tier="contribute", vault=vault, session=sid)
    assert sessions._quote_source(ctx, None, "project:README.md", "fixture quote") == ("", "")
    page = sessions.read_project(ctx, path="README.md")
    sessions.record_project_page(ctx, {"path": "README.md"}, page)
    assert sessions._quote_source(ctx, None, "project:README.md", "fixture quote")[0] == "project:README.md"
    other = Context(tier="contribute", vault=vault, session=SessionStore(vault).new("suggest", project="example").id)
    assert sessions._quote_source(other, None, "project:README.md", "fixture quote") == ("", "")
    (root / "README.md").write_text("fixture quote changed", encoding="utf8")
    assert sessions._quote_source(ctx, None, "project:README.md", "fixture quote") == ("", "")
    page = sessions.read_project(ctx, path="README.md")
    sessions.record_project_page(ctx, {"path": "README.md"}, page)
    assert sessions._quote_source(ctx, None, "project:README.md", "fixture quote")[0] == "project:README.md"
    for path in (".env", ".git/config", "librarian-app/private.txt", "../outside.txt"):
        assert sessions._quote_source(ctx, None, "project:" + path, "fixture quote") == ("", "")
    records = SessionStore(vault).events(sid)
    snapshots = [e for e in records if e.get("type") == "project_read_snapshot"]
    assert len(snapshots) == 2 and "fixture quote" not in json.dumps(snapshots)
    journal = SessionStore(vault).path(sid)
    text = journal.read_text(encoding="utf8")
    journal.write_text(text.replace(snapshots[-1]["sha256"], "0" * 64), encoding="utf8")
    assert sessions._quote_source(ctx, None, "project:README.md", "fixture quote") == ("", "")


def test_project_quote_requires_the_returned_page(vault, tmp_path, monkeypatch):
    from resource_librarian import projects
    from resource_librarian.tools import sessions
    root = tmp_path / "project-pages"
    root.mkdir()
    (root / "long.py").write_text("a" * 20000 + "\nlate unique quotation\n", encoding="utf8")
    monkeypatch.setattr(sessions, "_project_root", lambda ctx, project: root.resolve())
    monkeypatch.setattr(projects, "log", lambda *args, **kwargs: None)
    monkeypatch.setattr(projects, "revision", lambda *args: "tree-1")
    monkeypatch.setattr(projects, "file_dirty", lambda *args: False)
    sid = SessionStore(vault).new("suggest", project="example").id
    ctx = Context(tier="contribute", vault=vault, session=sid)
    SessionStore(vault).append(sid, {"type": "brief", "id": "brief-1", "need": "Study the project", "disqualifiers": []})
    from resource_librarian.rules import Refusal
    with pytest.raises(Refusal, match="returned text"):
        sessions.add_candidate(ctx, "project:long.py", quote="late unique quotation")
    first = sessions.read_project(ctx, path="long.py")
    sessions.record_project_page(ctx, {"path": "long.py"}, first)
    assert first["next_offset"] == 20000
    assert sessions._quote_source(ctx, None, "project:long.py", "late unique quotation") == ("", "")
    second = sessions.read_project(ctx, path="long.py", offset=first["next_offset"])
    sessions.record_project_page(ctx, {"path": "long.py"}, second)
    assert sessions._quote_source(ctx, None, "project:long.py", "late unique quotation")[0] == "project:long.py"
    candidate = sessions.add_candidate(ctx, "project:long.py", quote="late unique quotation")
    assert candidate["acceptance_state"] == "project_file"
    stored = SessionStore(vault).load(sid).candidates["project:long.py"]
    assert stored.brief == "brief-1" and stored.project_evidence["sha256"] == second["sha256"]
    sessions.decide(ctx, ["project:long.py"], "keep", reason="relevant", role="project evidence")
    result = sessions.record_synthesis(ctx, "offering", "Project evidence is relevant", "No additional claims")
    assert result["kept"] == ["project:long.py"]
    (root / "long.py").write_text("changed, but late unique quotation remains", encoding="utf8")
    changed = sessions.read_project(ctx, path="long.py")
    sessions.record_project_page(ctx, {"path": "long.py"}, changed)
    with pytest.raises(Refusal, match="no longer matches"):
        sessions.record_synthesis(ctx, "offering", "Project evidence is relevant", "No additional claims")
    sessions.add_candidate(ctx, "project:long.py", quote="late unique quotation")
    refreshed = SessionStore(vault).load(sid)
    assert refreshed.candidates["project:long.py"].disposition == "undecided"
    assert "brief-1" not in refreshed.syntheses and refreshed.synthesis is None
    with pytest.raises(TypeError, match="nothing was kept"):
        sessions.record_synthesis(ctx, "offering", "Project evidence is relevant", "No additional claims")


def test_a_candidate_found_by_one_brief_can_be_kept_for_another(vault):
    # F-R3-7: three briefs over one folder; B1's round found every note,
    # so B2 could keep nothing and its synthesis was refused with no way out.
    from resource_librarian.tools import sessions
    sid = SessionStore(vault).new("explore").id
    ctx = Context(tier="contribute", vault=vault, session=sid)
    store = SessionStore(vault)
    for bid in ("B1", "B2"):
        store.append(sid, {"type": "brief", "id": bid, "need": f"need {bid}", "disqualifiers": []})
    store.append(sid, {"type": "round", "n": 1, "queries": ["q"], "new": [
        {"source": "S1", "brief": "B1"}, {"source": "S3", "brief": "B1"}]})
    sessions.decide(ctx, ["S1"], "keep", reason="answers B1", role="evidence for B1")
    sessions.decide(ctx, ["S3"], "keep", reason="answers B2", role="evidence for B2")
    with pytest.raises(TypeError, match=r"kept under other briefs: .*S3 \(brief B1\).*brief='B2'"):
        sessions.record_synthesis(ctx, "offering", "together", "unknowns", brief="B2")
    with pytest.raises(TypeError, match="unknown brief"):
        sessions.decide(ctx, ["S3"], "keep", reason="r", role="r", brief="B9")
    moved = sessions.decide(ctx, ["S3"], "keep", reason="answers B2", role="evidence for B2",
                            brief="B2")
    assert moved["moved_to_brief"] == ["S3"] and moved["brief"] == "B2"
    loaded = SessionStore(vault).load(sid)
    assert loaded.candidates["S3"].brief == "B2" and loaded.candidates["S1"].brief == "B1"
    assert sessions.record_synthesis(ctx, "offering", "together", "unknowns",
                                     brief="B2")["kept"] == ["S3"]
    assert sessions.record_synthesis(ctx, "offering", "together", "unknowns",
                                     brief="B1")["kept"] == ["S1"]
