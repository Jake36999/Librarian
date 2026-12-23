"""Track G1 (a plain question has a read-only path) and G3 (continue shows one short line)."""
import json

from resource_librarian import providers, tools  # noqa: F401
from resource_librarian.agent_runtime import bundle_selection
from resource_librarian.loop import Loop
from resource_librarian.providers import Reply, ToolCall


def test_with_no_session_a_plain_question_has_the_read_tools_and_no_write_approval_tools():
    offered = {s.name for s in bundle_selection("contribute", "").offered}
    # Reads for a cited answer, next to the session tools that a research request still uses.
    assert {"search", "get_note", "read_source_section", "verify_source_pages"} <= offered
    assert "open_session" in offered
    # No brief, no decision and no write: those need a session and a phase.
    assert not offered & {"open_brief", "decide", "write_note", "edit_note"}
    # Bringing a folder in is the `ingest-folder` pipeline: no session, and so no brief, is needed.
    assert {"run_pipeline", "folder_survey", "folder_overview", "ingest"} <= offered


def test_a_plain_question_is_answered_in_one_turn_from_a_search(vault):
    replies = [Reply(tool_calls=[ToolCall("1", "search", {"query": "hippo"})]),
               Reply(text="HippoRAG is not in this library yet.")]
    provider = providers.Scripted(lambda system, messages, tools: replies.pop(0))
    loop = Loop(vault, provider, on_event=lambda event: None)
    turn = loop.send("what does the library say about HippoRAG?")
    assert turn.reply.startswith("HippoRAG") and turn.steps == 2
    assert not turn.calls[0].get("refused")                    # the read ran with no session open
    assert not loop.ctx.session                                # and opened none


def test_a_continue_shows_one_short_line_while_the_model_gets_the_instruction(vault):
    events = []
    provider = providers.Scripted(lambda system, messages, tools: Reply(text="Carried on."))
    loop = Loop(vault, provider, on_event=events.append)
    instruction = "Continue the current research session from its next step."
    loop.send(instruction, display="Continued the session")
    assert events[0] == {"type": "user", "text": "Continued the session"}
    sent = provider.calls[0]["messages"]
    assert any(instruction in json.dumps(m) for m in sent)      # the model still sees it
    assert not any("Continued the session" in json.dumps(m) for m in sent)


def test_a_none_answer_is_not_asked_again_for_the_next_brief(vault):
    from resource_librarian.registry import REGISTRY
    from resource_librarian.session import SessionStore  # noqa: F401
    loop = Loop(vault, providers.Scripted(lambda s, m, t: Reply(text="x")), on_event=lambda e: None)
    ctx = loop.ctx
    assert not REGISTRY.call("open_session", {"purpose": "explore"}, ctx).get("error")
    session = None
    from resource_librarian.tools.sessions import _session, _thread_said_none
    session = _session(ctx)
    assert not _thread_said_none(session)
    session.questions.append({"id": "q1", "question": "x", "kind": "disqualifier", "answer": "none"})
    assert _thread_said_none(session)


def test_the_folder_dialog_returns_a_chosen_path_a_cancel_or_why_it_cannot(monkeypatch):
    from types import SimpleNamespace
    from resource_librarian import folder_picker
    answer = {}
    monkeypatch.setattr(folder_picker, "_run", lambda command, env, timeout: SimpleNamespace(**answer))
    answer.update(stdout="D:\\Papers\n", returncode=0)
    assert folder_picker.pick_folder() == {"path": "D:/Papers"}
    answer.update(stdout="", returncode=0)
    assert folder_picker.pick_folder() == {"cancelled": True}
    answer.update(stdout="", returncode=1)                       # every dialog failed
    assert "unavailable" in folder_picker.pick_folder()


def test_the_windows_picker_is_the_explorer_folder_dialog():
    from resource_librarian import folder_picker
    assert "IFileOpenDialog" in folder_picker._WINDOWS_PICKER and "0x20" in folder_picker._WINDOWS_PICKER


def test_an_ingest_starts_as_a_conversation_not_a_gate():
    import pytest
    from resource_librarian.ingest_start import ingest_request
    text, display = ingest_request(r"D:\Papers\\", "my recent course work; Design Theory is external research")
    assert "`D:/Papers`" in text and 'inputs={"path": "D:/Papers"}' in text
    assert "not a gate" in text and "nothing to add, go ahead" in text
    assert "Design Theory is external research" in text                 # the person's words reach the Lead
    assert display.startswith("Ingest D:/Papers") and "run_pipeline" not in display
    with pytest.raises(ValueError):
        ingest_request("  ")


def test_a_conversation_with_no_session_survives_a_restart(vault):
    events = []
    provider = providers.Scripted(lambda system, messages, tools: Reply(text="Anything I should know about it?"))
    loop = Loop(vault, provider, on_event=events.append)
    loop.send("ingest D:/Papers", display="Ingest D:/Papers")
    assert loop.load_conversation() == [{"role": "user", "text": "Ingest D:/Papers"},
                                        {"role": "assistant", "text": "Anything I should know about it?"}]
    again = Loop(vault, provider, on_event=events.append)        # a restarted Core reads the same file
    assert [r["role"] for r in again.load_conversation()] == ["user", "assistant"]
    again.clear_conversation()
    assert again.load_conversation() == []


def test_a_pipelines_steps_are_not_held_to_the_turns_tool_bundle(vault, monkeypatch):
    """ingest-folder was refused at its first step: its inner tools were not in the turn's bundle."""
    from resource_librarian import workflows
    from resource_librarian.registry import Context
    from resource_librarian.tools import workflows as tool_workflows
    seen = {}

    class Runner:
        def __init__(self, library, ctx, router, require_accepted=True):
            seen["depth"] = ctx.extras.get("macro_expansion_depth")

        def start(self, name, inputs):
            return {"status": "finished"}
    monkeypatch.setattr(workflows, "Runner", Runner)
    ctx = Context(tier="contribute", vault=vault, extras={"enforce_active_bundle": True, "active_bundle": ["run_pipeline"]})
    tool_workflows._run(ctx, "ingest-folder", {"path": "D:/Papers"}, "pipeline")
    assert seen["depth"] == 1

def test_a_resumed_runs_steps_are_not_held_to_the_turns_tool_bundle(vault, monkeypatch):
    """run_resume was refused at its first step: its inner tools were not in the turn's bundle."""
    from resource_librarian import workflows
    from resource_librarian.registry import Context
    from resource_librarian.tools import workflows as tool_workflows
    seen = {}

    class Runner:
        def __init__(self, library, ctx, router, require_accepted=True):
            seen["depth"] = ctx.extras.get("macro_expansion_depth")

        def resume(self, run_id, choices):
            return {"status": "finished"}
    monkeypatch.setattr(workflows, "Runner", Runner)
    ctx = Context(tier="contribute", vault=vault, extras={"enforce_active_bundle": True, "active_bundle": ["run_resume"]})
    tool_workflows.run_resume(ctx, "test-run-id", {})
    assert seen["depth"] == 1

def test_folder_intake_tools_are_offered_in_no_session_context():
    """All folder intake tools should be offered when no session is open."""
    from resource_librarian.agent_runtime import bundle_selection
    offered = {s.name for s in bundle_selection("contribute", "").offered}
    # These are the essential folder intake tools
    assert {"run_pipeline", "folder_survey", "folder_overview", "ingest", "run_status"} <= offered
    # These are the additional tools we added (excluding folder_approve_batch which is curate-tier)
    assert {"folder_queue_accepted", "folder_accept_policy", "folder_draft_pending", 
            "intake_run", "ingestion_begin", "ingestion_ledger", 
            "run_resume", "run_workflow", "set_effort", "read_project", "project_map", 
            "project_scan"} <= offered

def test_folder_intake_tools_are_offered_for_ingestion_sessions():
    """Folder intake tools should be offered for add_project and start_pursuit sessions."""
    from resource_librarian.agent_runtime import bundle_selection
    # Test add_project purpose
    offered_add_project = {s.name for s in bundle_selection("contribute", "frame", 
                                                           purpose="add_project", project="TestProject").offered}
    # Test start_pursuit purpose  
    offered_start_pursuit = {s.name for s in bundle_selection("contribute", "frame", 
                                                              purpose="start_pursuit", project="TestProject").offered}
    
    # Both should include folder intake tools
    for offered in [offered_add_project, offered_start_pursuit]:
        assert {"run_pipeline", "folder_survey", "folder_overview", "ingest", "run_status",
                "folder_queue_accepted", "folder_accept_policy", "folder_draft_pending",
                "intake_run", "ingestion_begin", "ingestion_ledger",
                "run_resume", "run_workflow", "set_effort", "read_project", "project_map",
                "project_scan"} <= offered

def test_improved_ingest_error_messages():
    """Test that the improved error messages guide users to the correct solution."""
    # Test 1: intake.py error message includes folder guidance
    from resource_librarian.intake import capture
    try:
        capture("some_random_file.txt")
        assert False, "Should have raised ValueError"
    except ValueError as e:
        error_msg = str(e)
        assert "Inbox/" in error_msg
        assert "accepted connected folder" in error_msg
        assert "folder_survey" in error_msg
        assert "folder_draft" in error_msg
        assert "folder_accept_policy" in error_msg

def test_folder_sources_error_message_includes_remedy():
    """Test that FOLDER_SOURCES error message includes remedy guidance."""
    from resource_librarian.folder_sources import documents
    from resource_librarian.vault import Vault
    from unittest.mock import Mock
    import tempfile
    import os
    
    # Create a mock vault
    with tempfile.TemporaryDirectory() as temp_dir:
        vault_dir = os.path.join(temp_dir, "vault")
        os.makedirs(vault_dir)
        vault = Mock()
        vault.root = vault_dir
        
        # Try to get documents from a non-accepted folder
        try:
            documents(vault, temp_dir)
            assert False, "Should have raised ValueError"
        except ValueError as e:
            error_msg = str(e)
            assert "Decide the folder first" in error_msg
            assert "folder_draft" in error_msg
            assert "folder_accept_policy" in error_msg
            assert "Folders" in error_msg

def test_bundle_tail_includes_additional_tools():
    """Test that BUNDLE_TAIL now includes the additional tools."""
    from resource_librarian.agent_runtime import BUNDLE_TAIL
    # Check that some of the tools we added are in BUNDLE_TAIL
    assert "lens_drop" in BUNDLE_TAIL
    assert "lens_list" in BUNDLE_TAIL
    assert "macro_status" in BUNDLE_TAIL
    assert "ranking_status" in BUNDLE_TAIL
    assert "evaluate" in BUNDLE_TAIL
    assert "list_claim_runs" in BUNDLE_TAIL
    assert "doctor" in BUNDLE_TAIL
