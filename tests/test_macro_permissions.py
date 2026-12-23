"""Macro control flow never owns the writer while waiting for approval."""
from dataclasses import replace
import queue
import threading

import pytest

from resource_librarian import agent_runtime, tools  # noqa: F401
from resource_librarian.agent_runtime import Macro, MacroStep
from resource_librarian.app import App
from resource_librarian.coordination import on_writer_thread
from resource_librarian.keys import KeyStore
from resource_librarian.registry import Card, Context, REGISTRY, Registry, ToolSpec


@pytest.fixture
def core(vault, monkeypatch):
    app = App(vault, coordinate=True, keys=KeyStore(use_keyring=False), broker_timeout=5)
    monkeypatch.setitem(agent_runtime.MACROS, "two_notes", Macro(
        "two_notes", 1, "Two separately authorized notes", (
            MacroStep("write_note", {"folder": "Notes", "name": "$first", "body": "First"}),
            MacroStep("write_note", {"folder": "Notes", "name": "$second", "body": "Second"}),
        ), True))
    try:
        yield app
    finally:
        app.close_runtime()


def test_macro_permissions_wait_outside_writer_and_keep_completed_work(core):
    sid = core.person_call("open_session", {"purpose": "explore", "question": "Two notes"})["opened"]
    requests = queue.Queue()
    def listen(event):
        if event.get("type") == "permission_request":
            requests.put((event, on_writer_thread()))
    core.broker.subscribe(listen)
    def start(inputs):
        results = []
        thread = threading.Thread(target=lambda: results.append(core.mcp_call(
            "macro_run", {"macro": "two_notes", "inputs": inputs}, sid, "contribute")))
        thread.start()
        return thread, results
    def answer(tool, decision="allow_once"):
        event, inside_writer = requests.get(timeout=3)
        assert event["tool"] == tool and not inside_writer
        # A separate write must be able to finish before the person answers.
        core.writer.submit(lambda: None, caller="unrelated", timeout=1)
        core.broker.answer(event["id"], decision)
    inputs = {"first": "First note", "second": "Second note"}
    thread, results = start(inputs)
    answer("macro_run")
    thread.join(3)
    assert not thread.is_alive()
    checkpoint = results[0]["result"]["checkpoint"]
    assert results[0]["result"]["status"] == "awaiting_checkpoint"
    assert not (core.vault.root / "Notes" / "First note.md").exists()
    core._serialized("approve-macro", lambda: core.checkpoints.resolve(checkpoint["id"], "approve"))
    thread, results = start({**inputs, "checkpoint_id": checkpoint["id"]})
    answer("macro_run")
    answer("write_note")
    answer("write_note", "deny")
    thread.join(3)
    assert not thread.is_alive()
    result = results[0]["result"]
    assert result["status"] == "paused" and len(result["steps"]) == 2
    assert result["steps"][1]["result"]["refused"] == "PERMISSION_DENIED"
    assert result["next_action"]["arguments"]["name"] == "Second note"
    assert result["next_action"]["completed_steps"] == 1
    assert (core.vault.root / "Notes" / "First note.md").is_file()
    assert not (core.vault.root / "Notes" / "Second note.md").exists()


def test_macro_checkpoint_is_invalid_after_plan_changes_without_version_bump(core, monkeypatch):
    core.set_mode("auto")
    inputs = {"first": "First note", "second": "Second note"}
    initial = core.person_call("macro_run", {"macro": "two_notes", "inputs": inputs})
    checkpoint = initial["checkpoint"]
    core._serialized("approve-macro", lambda: core.checkpoints.resolve(checkpoint["id"], "approve"))
    macro = agent_runtime.MACROS["two_notes"]
    monkeypatch.setitem(agent_runtime.MACROS, "two_notes", replace(macro, steps=macro.steps[:1]))
    result = core.person_call("macro_run", {"macro": "two_notes", "inputs": {
        **inputs, "checkpoint_id": checkpoint["id"]}})
    assert result["status"] == "awaiting_checkpoint"
    assert result["checkpoint"]["scope"] != checkpoint["scope"]
    assert not (core.vault.root / "Notes" / "First note.md").exists()


def test_macro_approval_never_overrides_a_denied_step_or_plan_mode(core):
    core.set_mode("auto")
    inputs = {"first": "First note", "second": "Second note"}
    initial = core.person_call("macro_run", {"macro": "two_notes", "inputs": inputs})
    checkpoint = initial["checkpoint"]
    core._serialized("approve-macro", lambda: core.checkpoints.resolve(checkpoint["id"], "approve"))
    core.broker.set_tool("write_note", "deny")
    result = core.mcp_call("macro_run", {"macro": "two_notes", "inputs": {
        **inputs, "checkpoint_id": checkpoint["id"]}}, tier="contribute")["result"]
    assert result["status"] == "paused" and result["steps"][0]["result"]["refused"] == "PERMISSION_DENIED"
    assert not (core.vault.root / "Notes" / "First note.md").exists()
    core.set_mode("plan")
    result = core.mcp_call("macro_run", {"macro": "two_notes", "inputs": {
        **inputs, "checkpoint_id": checkpoint["id"]}}, tier="contribute")["result"]
    assert result["refused"] == "PERMISSION_DENIED"


def test_only_reviewed_first_party_workflows_can_orchestrate_writer_operations():
    assert [name for name in REGISTRY.names() if REGISTRY.get(name).orchestrates] == [
        "batch_cancel", "commission_answer", "folder_accept", "folder_accept_policy", "folder_approve_batch", "folder_draft",
        "folder_draft_pending",
        "folder_queue_accepted", "folder_queue_sources", "folder_survey", "ingestion_begin", "macro_resolve",
        "macro_run", "model_catalog_adopt",
        "ocr_pdf", "process_approved", "run_pipeline", "run_resume", "run_sprint", "run_workflow"]
    # Workflows and pipelines (M5 acceptance, 2026-11-27): their runner sat inside one writer
    # operation, so a step that orchestrates (folder_survey in ingest-folder) was refused
    # ORCHESTRATION_CONTEXT in the Core. Each step is still its own registry call and checked write.
    # Folder review (M1a, 2026-11-26): a survey's walk and an acceptance's Geo-Grapher build run
    # beside the single writer (2026-11-17: inside it they starved the Core); only their writes
    # go to the writer. Deciding one folder and approving a batch stay the person's.
    assert REGISTRY.get("folder_accept").tier == "curate"
    assert REGISTRY.get("folder_approve_batch").tier == "curate"
    # macro_resolve only re-enters run_macro with the inputs a run's log recorded.
    assert REGISTRY.get("macro_resolve").tier == "curate"
    assert REGISTRY.get("process_approved").tier == "curate"
    assert REGISTRY.get("model_catalog_adopt").tier == "curate"
    external = ToolSpec("external", lambda ctx: {}, "consult", "write", Card("External"),
                        external=True, orchestrates=True)
    with pytest.raises(ValueError, match="external tools cannot orchestrate"):
        Registry().register(external)


def test_macro_nested_in_writer_refuses_before_asking_permission(core):
    ctx = Context(tier="contribute", vault=core.vault, extras=core._extras())
    result = core.writer.submit(lambda: REGISTRY.call("macro_run", {
        "macro": "two_notes", "inputs": {"first": "One", "second": "Two"}}, ctx),
        caller="invalid-nesting", timeout=2)
    assert result["refused"] == "ORCHESTRATION_CONTEXT"
    assert not core.broker.pending()


# -- MF-018: an approved macro run is resumed, never blindly repeated -------------

class Crash(Exception):
    """The app stopping after a step took effect, before its result was logged."""


def approved_two_notes(core):
    core.set_mode("auto")
    inputs = {"first": "First note", "second": "Second note"}
    checkpoint = core.person_call("macro_run", {"macro": "two_notes", "inputs": inputs})["checkpoint"]
    core._serialized("approve-macro", lambda: core.checkpoints.resolve(checkpoint["id"], "approve"))
    return {**inputs, "checkpoint_id": checkpoint["id"]}


def watch_writes(monkeypatch, *, refuse_second_once=False, crash_first_once=False):
    writes = []
    original = REGISTRY.call

    def call(name, arguments, ctx):
        if name != "write_note":
            return original(name, arguments, ctx)
        writes.append(arguments["name"])
        if refuse_second_once and arguments["name"] == "Second note" and \
                writes.count("Second note") == 1:
            return {"error": "refused", "refused": "PERMISSION_DENIED", "detail": "not now"}
        result = original(name, arguments, ctx)
        if crash_first_once and writes == ["First note"]:
            raise Crash("stopped part way")
        return result

    monkeypatch.setattr(REGISTRY, "call", call)
    return writes


def test_running_an_approved_macro_again_reuses_its_completed_steps(core, monkeypatch):
    inputs = approved_two_notes(core)
    writes = watch_writes(monkeypatch, refuse_second_once=True)
    paused = core.person_call("macro_run", {"macro": "two_notes", "inputs": inputs})
    assert paused["status"] == "paused" and "reused, not repeated" in \
        paused["next_action"]["detail"]

    resumed = core.person_call("macro_run", {"macro": "two_notes", "inputs": inputs})
    assert resumed["status"] == "completed", resumed
    assert resumed["steps"][0]["reused"] is True
    assert writes == ["First note", "Second note", "Second note"]   # the first, once

    again = core.person_call("macro_run", {"macro": "two_notes", "inputs": inputs})
    assert again["status"] == "completed" and again["reused"] is True
    assert len(writes) == 3                                         # nothing repeated


def test_legacy_macro_journal_reuses_completed_step_after_restart(core, monkeypatch):
    inputs = approved_two_notes(core)
    core.person_call("write_note", {"folder": "Notes", "name": "First note", "body": "First"})
    journal = agent_runtime.MacroJournal(core.vault, inputs["checkpoint_id"])
    journal.append({"type": "started", "macro": "two_notes", "version": 1,
                    "scope": "legacy-macro-scope", "inputs": {"first": "First",
                                                                   "second": "Second"}})
    journal.append({"type": "done", "index": 0, "tool": "write_note",
                    "result": {"path": "Notes/First note.md"}})
    writes = watch_writes(monkeypatch)
    result = core.person_call("macro_run", {"macro": "two_notes", "inputs": inputs})
    assert result["status"] == "completed", result
    assert result["steps"][0]["reused"] is True
    assert writes == ["Second note"]


def test_invalid_committed_macro_history_is_not_treated_as_a_fresh_run(core, monkeypatch):
    from resource_librarian.workflows import DefinitionError

    inputs = approved_two_notes(core)
    journal = agent_runtime.MacroJournal(core.vault, inputs["checkpoint_id"])
    path = journal.store.path(journal.run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"type":"started","macro":"two_notes","version":"bad"}\n',
                    encoding="utf-8")
    writes = watch_writes(monkeypatch)
    with pytest.raises(DefinitionError, match="complete start event"):
        agent_runtime.run_macro(Context(tier="curate", vault=core.vault,
                                        extras=core._extras()), "two_notes", inputs)
    assert writes == []


def test_an_interrupted_macro_write_waits_for_a_person(core, monkeypatch):
    inputs = approved_two_notes(core)
    writes = watch_writes(monkeypatch, crash_first_once=True)
    stopped = core.person_call("macro_run", {"macro": "two_notes", "inputs": inputs})
    assert stopped["error"] == "failed" and "stopped part way" in stopped["detail"]
    assert (core.vault.root / "Notes" / "First note.md").is_file()

    held = core.person_call("macro_run", {"macro": "two_notes", "inputs": inputs})
    assert held["status"] == "outcome_unknown" and held["next_action"]["options"] == [
        "retry", "applied"]
    assert writes == ["First note"]                                 # not sent again
    ctx = Context(tier="contribute", vault=core.vault, extras=core._extras())
    agent = REGISTRY.call("macro_run", {"macro": "two_notes",
                                        "inputs": {**inputs, "unknown_step": "applied"}}, ctx)
    assert agent["refused"] == "PERSON_CONFIRMS"

    done = core.person_call("macro_run", {"macro": "two_notes",
                                          "inputs": {**inputs, "unknown_step": "applied"}})
    assert done["status"] == "completed", done
    assert writes == ["First note", "Second note"]
    assert done["steps"][0]["result"]["recorded_as"] == "applied"


# -- a recovery handle that holds after a reconnect ------------------

def held_on_unknown(core, monkeypatch):
    inputs = approved_two_notes(core)
    writes = watch_writes(monkeypatch, crash_first_once=True)
    core.person_call("macro_run", {"macro": "two_notes", "inputs": inputs})
    held = core.person_call("macro_run", {"macro": "two_notes", "inputs": inputs})
    return inputs, writes, held


def test_an_unknown_outcome_carries_a_recovery_handle(core, monkeypatch):
    inputs, _, held = held_on_unknown(core, monkeypatch)
    assert held["recovery"] == {"checkpoint_id": inputs["checkpoint_id"], "step": 0,
                                "tool": "write_note", "macro": "two_notes",
                                "options": ["retry", "applied"]}
    status = core.person_call("macro_status", {"checkpoint_id": inputs["checkpoint_id"]})
    assert status["status"] == "outcome_unknown" and status["step"] == 0
    assert status["inputs_recorded"] is True and status["options"] == ["retry", "applied"]


def test_a_person_resolves_it_by_handle_with_the_inputs_the_log_recorded(core, monkeypatch):
    inputs, writes, held = held_on_unknown(core, monkeypatch)
    handle = held["recovery"]
    done = core.person_call("macro_resolve", {"checkpoint_id": handle["checkpoint_id"],
                                              "step": handle["step"], "choice": "applied"})
    assert done["status"] == "completed", done
    assert writes == ["First note", "Second note"]                  # the first, never again
    assert core.person_call("macro_status", {
        "checkpoint_id": handle["checkpoint_id"]})["status"] == "completed"


def test_a_stale_handle_changes_nothing(core, monkeypatch):
    inputs, writes, held = held_on_unknown(core, monkeypatch)
    handle = held["recovery"]
    wrong = core.person_call("macro_resolve", {"checkpoint_id": handle["checkpoint_id"],
                                               "step": 1, "choice": "retry"})
    assert wrong["status"] == "changed" and writes == ["First note"]
    first = core.person_call("macro_resolve", {"checkpoint_id": handle["checkpoint_id"],
                                               "step": 0, "choice": "applied"})
    assert first["status"] == "completed"
    again = core.person_call("macro_resolve", {"checkpoint_id": handle["checkpoint_id"],
                                               "step": 0, "choice": "retry"})
    assert again["status"] == "changed" and writes == ["First note", "Second note"]


def test_only_a_person_resolves_by_handle(core, monkeypatch):
    _, writes, held = held_on_unknown(core, monkeypatch)
    ctx = Context(tier="contribute", vault=core.vault, extras=core._extras())
    agent = REGISTRY.call("macro_resolve", {"checkpoint_id": held["recovery"]["checkpoint_id"],
                                            "step": 0, "choice": "applied"}, ctx)
    assert agent.get("refused") in ("TIER_REFUSED", "PERSON_CONFIRMS") and writes == ["First note"]


def test_a_step_still_being_sent_is_never_offered_for_an_answer(core, monkeypatch):
    inputs, _, _ = held_on_unknown(core, monkeypatch)
    from resource_librarian.agent_runtime import MacroJournal
    MacroJournal(core.vault, inputs["checkpoint_id"]).append(
        {"type": "dispatch", "index": 1, "tool": "write_note", "arguments": {}})
    status = core.person_call("macro_status", {"checkpoint_id": inputs["checkpoint_id"]})
    assert status["status"] == "running_or_interrupted"
    out = core.person_call("macro_resolve", {"checkpoint_id": inputs["checkpoint_id"],
                                             "step": 1, "choice": "applied"})
    assert out["status"] == "changed"


def test_asking_again_after_approval_uses_the_approval_instead_of_minting_another(core):
    """2026-11-18: a person approved the macro's checkpoint, then the model asked for the same
    macro without passing the checkpoint id. `ensure` makes a fresh card once a checkpoint is
    resolved, so the approval was orphaned and a new decision card appeared, again and again."""
    inputs = approved_two_notes(core)
    approved_id = inputs.pop("checkpoint_id")
    out = core.person_call("macro_run", {"macro": "two_notes", "inputs": inputs})   # no id
    assert out["status"] == "completed", out
    assert (core.vault.root / "Notes" / "First note.md").is_file()
    assert core.checkpoints.all(pending_only=True) == []         # no second card was made
    assert [c["id"] for c in core.checkpoints.all() if c["type"] == "macro_expansion"] == [approved_id]


def test_an_unapproved_or_different_macro_still_asks_for_a_new_decision(core):
    approved_two_notes(core)
    out = core.person_call("macro_run", {"macro": "two_notes",
                                         "inputs": {"first": "Other", "second": "Different"}})
    assert out["status"] == "awaiting_checkpoint"                # a different plan needs its own approval


def _other_context(core, session, caller="agent-B"):
    return Context(tier="contribute", vault=core.vault, session=session,
                   extras={"checkpoints": core.checkpoints, "caller": caller})


def test_a_later_cancel_withdraws_an_earlier_approval(core):
    """Stress F-02: only the newest card for a plan counts. A person who approved it and then
    cancelled a newer request for the same plan has withdrawn the approval."""
    inputs = approved_two_notes(core)
    inputs.pop("checkpoint_id")
    scope = agent_runtime._checkpoint_scope(agent_runtime.MACROS["two_notes"], inputs)
    newer = core.checkpoints.create("macro_expansion", scope, choices=["approve", "cancel"],
                                    default="cancel", requester="person")
    core.checkpoints.resolve(newer["id"], "cancel")
    out = core.person_call("macro_run", {"macro": "two_notes", "inputs": inputs})
    assert out["status"] == "awaiting_checkpoint"
    assert not (core.vault.root / "Notes" / "First note.md").exists()


def test_a_finished_run_is_not_replayed_by_asking_again_without_the_id(core):
    """Stress F-02: reuse is for a run that has not happened yet. Once it has completed, asking
    again for the same plan is a new decision, not a silent "already completed" for ever."""
    inputs = approved_two_notes(core)
    done = core.person_call("macro_run", {"macro": "two_notes", "inputs": inputs})
    assert done["status"] == "completed"
    inputs.pop("checkpoint_id")
    again = core.person_call("macro_run", {"macro": "two_notes", "inputs": inputs})
    assert again["status"] == "awaiting_checkpoint" and again["checkpoint"]["resolution"] == ""


def test_another_sessions_approval_is_not_used(core):
    """Stress F-02: an approval asked for in one session is not another session's, whether it
    is found by plan or named by its id."""
    core.set_mode("auto")
    inputs = {"first": "Shared plan", "second": "Shared plan two"}
    asked = agent_runtime.run_macro(_other_context(core, "session-A", "agent-A"), "two_notes", inputs)
    core.checkpoints.resolve(asked["checkpoint"]["id"], "approve")
    by_plan = agent_runtime.run_macro(_other_context(core, "session-B"), "two_notes", inputs)
    assert by_plan["status"] == "awaiting_checkpoint"
    assert by_plan["checkpoint"]["id"] != asked["checkpoint"]["id"]
    by_id = agent_runtime.run_macro(_other_context(core, "session-B"), "two_notes",
                                    {**inputs, "checkpoint_id": asked["checkpoint"]["id"]})
    assert by_id["status"] == "awaiting_checkpoint"
    assert not (core.vault.root / "Notes" / "Shared plan.md").exists()


def test_one_approval_is_not_run_twice_at_once(core):
    """Stress F-02: a second caller arriving while the approved run executes is told to wait."""
    inputs = approved_two_notes(core)
    with agent_runtime._RUNNING_LOCK:
        agent_runtime._RUNNING.add(inputs["checkpoint_id"])
    try:
        out = core.person_call("macro_run", {"macro": "two_notes", "inputs": inputs})
    finally:
        agent_runtime._RUNNING.discard(inputs["checkpoint_id"])
    assert out["status"] == "paused" and "already executing" in out["detail"]
    assert not (core.vault.root / "Notes" / "First note.md").exists()
    assert core.person_call("macro_run", {"macro": "two_notes", "inputs": inputs})["status"] == "completed"
