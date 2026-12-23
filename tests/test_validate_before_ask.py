"""K4 (F-05, R2-O1, R2-B4): nothing is asked, or parked, before the call is known to be valid.

A person is asked about an action only when the action would run. Before this, an explicit per-tool
Ask setting stopped a *dry run* (a read-only preview) and a task whose text carries a Tasks signifier
waited for an approval it could never use, parked the session, and only then reported its own
validation error. The plan-mode early check also read the raw ``dry_run`` argument, so a model that
sends ``"true"`` was refused a preview that coercion would have accepted.
"""
from __future__ import annotations

import pytest

from resource_librarian import projects, tools  # noqa: F401
from resource_librarian.broker import Broker
from resource_librarian.registry import REGISTRY, Context
from resource_librarian.session import SessionStore

from test_projects import codebase, session  # noqa: F401  (fixtures and helper)
from conftest import add_source

EDIT = {"path": "hostwatch/util.py", "old_text": "return []", "new_text": "return ['a']"}


def _project_session(vault, codebase, broker):
    c = session(vault, codebase)
    projects.set_enabled(vault, True)
    entry = projects.add_root(vault, str(codebase), project="HostWatch")
    projects.set_writes(vault, entry["id"], True)
    c.extras["broker"] = broker
    return c


def test_a_dry_run_is_not_asked_even_when_the_tool_is_set_to_ask(vault, codebase):
    broker = Broker("ask", {"project_edit": "ask"}, timeout=0.2)
    c = _project_session(vault, codebase, broker)
    out = REGISTRY.call("project_edit", {**EDIT, "dry_run": True}, c)
    assert out.get("applied") is False and "+    return ['a']" in out["diff"], out
    assert broker.pending() == []
    assert SessionStore(vault).load(c.session).status != "parked"


def test_an_applied_edit_is_still_asked(vault, codebase):
    broker = Broker("ask", {"project_edit": "ask"}, timeout=0.2)
    c = _project_session(vault, codebase, broker)
    out = REGISTRY.call("project_edit", EDIT, c)
    assert out.get("refused") == "PERMISSION_UNANSWERED", out
    assert "return []" in (codebase / "hostwatch" / "util.py").read_text()


def test_a_denied_tool_still_refuses_its_dry_run(vault, codebase):
    broker = Broker("ask", {"project_edit": "deny"}, timeout=0.2)
    c = _project_session(vault, codebase, broker)
    out = REGISTRY.call("project_edit", {**EDIT, "dry_run": True}, c)
    assert out.get("refused") == "PERMISSION_DENIED", out


def test_plan_mode_accepts_a_preview_whose_flag_is_sent_as_text(vault, codebase):
    broker = Broker("plan")
    c = _project_session(vault, codebase, broker)
    out = REGISTRY.call("project_edit", {**EDIT, "dry_run": "true"}, c)
    assert out.get("applied") is False and out.get("diff"), out
    still = REGISTRY.call("project_edit", {**EDIT, "dry_run": "false"}, c)
    assert still.get("refused") == "PERMISSION_DENIED", still
    assert "return []" in (codebase / "hostwatch" / "util.py").read_text()


@pytest.mark.parametrize("bad", [["not", "a", "dict"], "nope", 7])
def test_non_object_arguments_are_a_refusal_not_a_crash(vault, bad):
    broker = Broker("plan")
    c = Context(tier="contribute", vault=vault, extras={"broker": broker})
    out = REGISTRY.call("search", bad, c)
    assert isinstance(out, dict) and ("error" in out or "refused" in out), out


def test_a_task_with_a_signifier_is_rejected_before_anyone_is_asked(vault):
    add_source(vault.root, "osquery", "Query operating system state with SQL.")
    broker = Broker("ask", timeout=0.2)
    c = Context(tier="contribute", vault=vault, extras={"broker": broker})
    REGISTRY.call("open_session", {"purpose": "apply"}, c)
    REGISTRY.call("update_plan", {"fields": {"question": "q"}}, c)
    assert REGISTRY.call("advance", {}, c)["moved"] == "find"
    out = REGISTRY.call("task_add", {"note": "osquery", "text": "Review it 📅 2026-12-10"}, c)
    assert out.get("error") == "invalid_arguments" and "signifier" in out["detail"].lower(), out
    assert broker.pending() == []
    assert SessionStore(vault).load(c.session).status != "parked"
    bad_due = REGISTRY.call("task_add", {"note": "osquery", "text": "x", "due": "tomorrow"}, c)
    assert bad_due.get("error") == "invalid_arguments" and "YYYY-MM-DD" in bad_due["detail"], bad_due
    assert SessionStore(vault).load(c.session).status != "parked"
