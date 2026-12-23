"""Regression coverage for Phase 2.2 UI journeys (WS6/WS4/WS7) and Core contracts."""
from __future__ import annotations

import hashlib
import threading
from pathlib import Path

try:
    import pytest
except ImportError:  # pragma: no cover - allows standalone Playwright venv runs
    pytest = None  # type: ignore[assignment]

from resource_librarian import tools as _tools  # noqa: F401  (populates REGISTRY)
from resource_librarian.init import init
from resource_librarian.registry import Context, REGISTRY
from resource_librarian.session import SessionStore
from resource_librarian.vault import Vault
from resource_librarian.work_service import WorkError, WorkService


REPO_ROOT = Path(__file__).resolve().parents[1]


def test_ui_sources_and_bundle_carry_ws6_d21_d30_hardening() -> None:
    work_ts = (REPO_ROOT / "ui" / "src" / "work.ts").read_text(encoding="utf-8")
    chat_ts = (REPO_ROOT / "ui" / "src" / "chat.ts").read_text(encoding="utf-8")
    folders_ts = (REPO_ROOT / "ui" / "src" / "folders.ts").read_text(encoding="utf-8")
    app_js = (REPO_ROOT / "src" / "resource_librarian" / "ui" / "app.js").read_text(encoding="utf-8")

    # WS6: not_sent disables & zeroes settled cost; stale/reconcile error enables Refresh ticket.
    assert 'disposition.value === "not_sent"' in work_ts
    assert 'cost.value = "0"; cost.disabled = true;' in work_ts
    assert "if (this.detailRefresh) this.detailRefresh.disabled = false;" in work_ts

    # D21 + D30: 2.9.x target extraction & hiding working spinner on pendingQuestions.
    assert "source_project" in chat_ts and "ticket_id" in chat_ts and "item_ids" in chat_ts
    assert "pendingQuestions.size === 0" in chat_ts
    assert "pendingQuestions" in app_js
    assert "this.detailRefresh" in app_js

    # Legacy/minimal folder card resilience
    assert "Number(card.bytes ?? 0).toLocaleString()" in folders_ts
    assert "Object.entries(card.file_counts ?? {})" in folders_ts
    assert "card.description?.text" in folders_ts
    assert "Number(card.bytes ?? 0).toLocaleString()" in app_js
    assert "Object.entries(card.file_counts ?? {})" in app_js


def test_edit_grant_and_work_reconciliation_core_contract(tmp_path: Path) -> None:
    from resource_librarian.broker import Broker
    from resource_librarian.coordination import VaultWriter
    from resource_librarian.index import IndexService

    vault_dir = tmp_path / "vault"
    init(vault_dir)
    vault = Vault(vault_dir)
    sess_store = SessionStore(vault)
    session = sess_store.new("explore")
    sess_store.append(session.id, {"type": "phase", "to": "synthesise"})

    index_service = IndexService(vault)
    writer = VaultWriter(vault)
    broker = Broker(mode="ask")

    # Auto-answer broker requests cleanly without blocking
    answers = iter(["allow_once", "allow_session", "allow_once", "allow_once"])
    seen_always_ask: list[tuple[str, bool]] = []

    def listener(ev: dict) -> None:
        if ev.get("type") == "permission_request":
            seen_always_ask.append((str(ev.get("tool")), bool(ev.get("always_ask"))))
            broker.answer(ev["id"], next(answers))

    broker.subscribe(listener)
    ctx = Context(
        tier="contribute",
        vault=vault,
        session=session.id,
        extras={"index_service": index_service, "index_access": "core", "vault_writer": writer, "broker": broker},
    )
    try:
        # Agent-written note is stamped authorship='generated', keeping the session untainted
        note_res = REGISTRY.call(
            "write_note",
            {"folder": "Notes", "name": "FrictionCheck", "body": "Initial.\n"},
            ctx,
        )
        assert "error" not in note_res, note_res

        # Untainted session: first edit_note with allow_session covers second edit_note
        seen_always_ask.clear()
        rev = REGISTRY.call("get_note", {"name": "FrictionCheck"}, ctx)["revision"]
        r1 = REGISTRY.call("edit_note", {"note": "Notes/FrictionCheck.md", "section": "Log", "text": "One\n", "revision": rev}, ctx)
        r2 = REGISTRY.call("edit_note", {"note": "Notes/FrictionCheck.md", "section": "Log", "text": "Two\n", "revision": r1["revision"]}, ctx)
        assert "edited" in r1 and "edited" in r2
        assert seen_always_ask == [("edit_note", False)]  # second call auto-allowed

        # Tainted session (external third_party read): always_ask=True, prompts on EVERY edit_note
        sess_store.append(
            session.id,
            {
                "type": "source_read",
                "sources": ["external:third-party"],
                "provenance": [{"handle": "external:third-party", "authorship": "third_party"}],
            },
        )
        seen_always_ask.clear()
        r3 = REGISTRY.call("edit_note", {"note": "Notes/FrictionCheck.md", "section": "Log", "text": "Three\n", "revision": r2["revision"]}, ctx)
        r4 = REGISTRY.call("edit_note", {"note": "Notes/FrictionCheck.md", "section": "Log", "text": "Four\n", "revision": r3["revision"]}, ctx)
        assert "edited" in r3 and "edited" in r4
        assert seen_always_ask == [("edit_note", True), ("edit_note", True)]
    finally:
        writer.close()
        index_service.close()


def _run_work_browser_stale_refresh(tmp_dir: Path) -> None:
    from playwright.sync_api import sync_playwright

    browser_path = next(
        (
            p
            for p in (
                r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
                r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            )
            if Path(p).exists()
        ),
        "",
    )
    if not browser_path:
        pytest.skip("No Chromium/Edge browser executable installed")

    from resource_librarian.app import App, build
    from resource_librarian.keys import KeyStore

    vault_dir = tmp_dir / "ws6-vault"
    init(vault_dir)
    vault = Vault(vault_dir)
    app = App(vault, token="ui-test-token", keys=KeyStore(use_keyring=False), coordinate=False)
    svc = app._work_service()
    ctx = Context(tier="curate", vault=vault, extras={"caller_kind": "person"})
    spec = {
        "objective": "UI friction stale refresh ticket",
        "type": "research_extraction",
        "owner": "person",
        "sources": [{"id": "a", "reason": "r", "tool": "read_file", "arguments": {"path": "About/Rules.md"}}],
        "acceptance": ["reconciled"],
        "budget": {"usd": 1.0, "seconds": 60, "calls": 2, "output_tokens": 512},
    }
    ticket = svc.create(ctx, spec, "ws6-ui-reg")
    tid = ticket["id"]
    ctx_ref = svc.artifacts.put({"kind": "work_context", "sources": []})
    prop_ref = svc.artifacts.put({"plan": "plan"})
    svc._record(
        tid,
        status="blocked",
        context=ctx_ref,
        proposal={"reference": prop_ref, "sha256": hashlib.sha256(b"plan").hexdigest()},
        approval={"by": "person", "spec_sha256": "x"},
        attempts=[{"id": "att-1", "role": "lead", "status": "uncertain", "reservation_usd": 0.25, "cost_usd": None}],
        usage={"calls": 0, "spent_usd": 0.0, "reserved_usd": 0.25, "active_seconds": 0},
    )
    svc._launch = lambda ticket_id, launch_ctx, planning=False, intent_key="": svc._record(
        ticket_id, status="completed", outcome="candidate", reason="offline done"
    )

    srv = build(app)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/"
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path=browser_path, headless=True)
            page = browser.new_page(viewport={"width": 1280, "height": 860})
            try:
                page.goto(url)
                page.get_by_role("tab", name="Staging", exact=True).click()
                page.get_by_role("group", name="Kind", exact=True).get_by_role("button", name="Work", exact=True).click()
                page.get_by_role("button", name="UI friction stale refresh ticket").first.click()
                page.get_by_role("heading", name="Reconcile interrupted attempts", exact=True).wait_for()

                fs = page.locator("fieldset").filter(has=page.get_by_text("att-1", exact=False))
                fs.get_by_label("Disposition").select_option("not_sent")
                assert fs.get_by_label("Settled cost (USD)").is_disabled()
                assert fs.get_by_label("Settled cost (USD)").input_value() == "0"
                fs.get_by_label("Evidence").fill("Never sent")

                # Bump version server-side -> reconcile fails -> Refresh ticket MUST become enabled
                svc._record(tid, reason="concurrent bump")
                page.get_by_role("button", name="Reconcile and resume", exact=True).click()
                page.get_by_role("alert").filter(has_text="refresh the blocked ticket").wait_for()
                refresh = page.get_by_role("button", name="Refresh ticket", exact=True)
                assert not refresh.is_disabled()

                with page.expect_response(lambda r: "/api/tool/work_get" in r.url and r.status == 200):
                    refresh.click()
                page.locator("button:disabled", has_text="Refresh ticket").wait_for()
                fs = page.locator("fieldset").filter(has=page.get_by_text("att-1", exact=False))
                fs.get_by_label("Disposition").select_option("not_sent")
                fs.get_by_label("Evidence").fill("Confirmed after refresh")
                page.get_by_role("button", name="Reconcile and resume", exact=True).click()
                page.locator('section.lib-work-column[aria-label="Finished"] button.lib-work-card[data-status="completed"]').wait_for(timeout=10000)
                assert svc.get(tid)["status"] == "completed"
                assert svc.get(tid)["usage"]["spent_usd"] == 0
            finally:
                page.close()
                browser.close()
    finally:
        srv.shutdown()
        srv.server_close()
        app.close_runtime()


def test_work_browser_stale_refresh_and_not_sent_ui(tmp_path: Path) -> None:
    pytest.importorskip("playwright.sync_api")
    _run_work_browser_stale_refresh(tmp_path)
