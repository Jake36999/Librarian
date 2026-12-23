"""K8 (+ K6a): an approved edit is the edit that was shown, and any edit can be undone.

- A dry run reports the digest of the file it read; an applied edit may carry it as
  ``expected_digest`` and is refused if the file changed since.
- Whatever happens during the approval wait (up to 600 s), the call applies only if the diff the
  person approved is still the diff it would make.
- ``project_restore`` puts a logged backup back, as an ordinary always-asked, previewed, logged edit.
- Backups live in the project's sidecar wherever the sidecar is, never silently inside the repo.
"""
from __future__ import annotations

import threading
import time

from resource_librarian import projects
from resource_librarian.broker import Broker
from resource_librarian.registry import REGISTRY

from test_projects import codebase, session  # noqa: F401  (fixtures and helper)

UTIL = "hostwatch/util.py"
EDIT = {"path": UTIL, "old_text": "return []", "new_text": "return ['a']"}


def _editable(vault, codebase, mode="auto"):
    c = session(vault, codebase)
    projects.set_enabled(vault, True)
    entry = projects.add_root(vault, str(codebase), project="HostWatch")
    projects.set_writes(vault, entry["id"], True)
    broker = Broker(mode, timeout=5)
    c.extras["broker"] = broker
    return c, broker


def _ask(c, broker, tool, args, answer="allow_once", during=None):
    box = {}
    thread = threading.Thread(target=lambda: box.update(REGISTRY.call(tool, args, c)))
    thread.start()
    for _ in range(300):
        if broker.pending():
            break
        time.sleep(0.01)
    assert broker.pending(), "no approval was asked"
    if during:
        during()
    broker.answer(broker.pending()[0]["id"], answer)
    thread.join(5)
    return box


def test_a_dry_run_reports_the_digest_of_what_it_read(vault, codebase):
    c, _ = _editable(vault, codebase)
    out = REGISTRY.call("project_edit", {**EDIT, "dry_run": True}, c)
    assert len(out["digest"]) == 16 and out["applied"] is False, out


def test_an_expected_digest_must_still_match(vault, codebase):
    c, broker = _editable(vault, codebase)
    digest = REGISTRY.call("project_edit", {**EDIT, "dry_run": True}, c)["digest"]
    util = codebase / UTIL
    util.write_text("def hosts():\n    return []  # edited elsewhere\n")
    out = REGISTRY.call("project_edit", {**EDIT, "expected_digest": digest}, c)
    assert out.get("error") == "invalid_arguments" and "changed" in out["detail"], out
    assert broker.pending() == []                       # refused by the preview, before anyone is asked
    assert "edited elsewhere" in util.read_text() and "['a']" not in util.read_text()


def test_a_matching_digest_applies(vault, codebase):
    c, broker = _editable(vault, codebase)
    digest = REGISTRY.call("project_edit", {**EDIT, "dry_run": True}, c)["digest"]
    out = _ask(c, broker, "project_edit", {**EDIT, "expected_digest": digest})
    assert out["applied"] is True and "['a']" in (codebase / UTIL).read_text(), out


def test_a_file_that_changes_during_the_approval_wait_is_not_overwritten(vault, codebase):
    c, broker = _editable(vault, codebase)
    util = codebase / UTIL
    # Same snippet still unique, but the surrounding file is no longer what the person was shown.
    changed = "def hosts():\n    return []\n\ndef extra():\n    return 1\n"
    out = _ask(c, broker, "project_edit", EDIT, during=lambda: util.write_text(changed))
    assert out.get("error") == "invalid_arguments" and "changed" in out["detail"], out
    assert util.read_text() == changed


def test_restore_puts_a_backup_back_and_is_asked_even_in_auto(vault, codebase):
    c, broker = _editable(vault, codebase)
    util = codebase / UTIL
    original = util.read_text()
    applied = _ask(c, broker, "project_edit", EDIT)
    assert "['a']" in util.read_text() and applied["backup"]
    dry = REGISTRY.call("project_restore", {"backup": applied["backup"], "dry_run": True}, c)
    assert dry["applied"] is False and "-    return ['a']" in dry["diff"] and "+    return []" in dry["diff"], dry
    out = _ask(c, broker, "project_restore", {"backup": applied["backup"]})
    assert out["applied"] is True and util.read_text() == original, out
    log = (projects.sidecar(vault, codebase) / "logs" / "access.jsonl").read_text(encoding="utf-8")
    assert '"event": "restore"' in log or '"mode": "restore"' in log


def test_restore_refuses_what_is_not_a_logged_backup(vault, codebase):
    c, broker = _editable(vault, codebase)
    for bad in ("../../etc/passwd", "librarian-app/logs/access.jsonl", "nope", ""):
        out = REGISTRY.call("project_restore", {"backup": bad, "dry_run": True}, c)
        assert out.get("error") or out.get("refused"), (bad, out)
    assert broker.pending() == []


def test_backups_follow_the_sidecar(vault, codebase, monkeypatch):
    c, broker = _editable(vault, codebase)
    moved = vault.librarian / "project-sidecars" / "elsewhere"
    (moved / "logs").mkdir(parents=True)
    monkeypatch.setattr(projects, "sidecar", lambda v, r: moved)
    out = _ask(c, broker, "project_edit", EDIT)
    assert out["applied"] is True, out
    assert (moved / "logs" / "backups").is_dir() and any((moved / "logs" / "backups").iterdir())
    assert not (codebase / "librarian-app" / "logs" / "backups").exists() or \
        not any(p for p in (codebase / "librarian-app" / "logs" / "backups").iterdir() if p.name != ".gitignore")
    undo = _ask(c, broker, "project_restore", {"backup": out["backup"]})
    assert undo["applied"] is True and "return []" in (codebase / UTIL).read_text(), undo
