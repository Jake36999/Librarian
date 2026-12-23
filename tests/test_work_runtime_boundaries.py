from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import threading

import pytest

from resource_librarian.app import App
from resource_librarian.commissions import CommissionStore
from resource_librarian.coordination import LeaseHeldError
from resource_librarian.keys import KeyStore
from resource_librarian.providers import ProviderCancelledError
from resource_librarian.registry import Context
from resource_librarian.work_ledger import digest

from test_work_service import configured, person, spec, wait


def test_active_cancel_stops_provider_and_retains_uncertain_reservation(vault):
    service, ctx, workers = configured(vault)
    entered = threading.Event()

    def cancellable(system, messages, tools, max_tokens=4096, temperature=None, cancel=None):
        entered.set()
        assert cancel is not None and cancel.wait(5), "Core did not signal the in-flight cancellation"
        raise ProviderCancelledError()

    workers["lead"].chat_cancellable = cancellable
    ticket = service.create(ctx, spec(), "active-cancel")
    service.prepare(ctx, ticket["id"], ticket["version"], "prepare")
    assert entered.wait(5), "planning never reached the controlled provider call"

    active = service.get(ticket["id"])
    response = service.cancel(ctx, ticket["id"], active["version"], "owner requested stop", "cancel")
    final = wait(service, ticket["id"])

    assert response["cancel_requested"] is True
    assert final["status"] == "cancelled"
    assert final["cancel_requested"] is True
    assert not final.get("proposal")
    assert len(final["attempts"]) == 1
    assert final["attempts"][0]["status"] == "uncertain"
    assert final["usage"]["reserved_usd"] > 0
    assert workers["lead"].calls == 0  # the controlled fake raised before invoking its normal reply


def test_revocation_during_worker_call_blocks_next_dispatch(vault):
    service, base_ctx, workers = configured(vault)
    draft = service.create(base_ctx, spec(), "revocation-during-call")
    service.prepare(base_ctx, draft["id"], draft["version"], "prepare")
    prepared = wait(service, draft["id"])
    assert prepared["status"] == "awaiting_approval"

    owner = person(vault)
    store = CommissionStore(vault)
    grant = store.create(owner, process="work-ticket",
        inputs={"ticket_id": draft["id"], "spec_sha256": digest(prepared["spec"])},
        permitted_decisions=[], allowed_tools=["work_approve", "work_cancel", "work_prepare"],
        expires_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        step_budget=8, spend_ceiling_usd=1.0, caller_kind="mcp", caller_label="scratch test")
    commissioned = replace(base_ctx, tier="contribute", session="scratch-mcp",
        extras={**base_ctx.extras, "caller_kind": "mcp", "commission_id": grant["commission_id"]})

    entered, release = threading.Event(), threading.Event()
    original = workers["research_helper"].chat_cancellable

    def paused_worker(system, messages, tools, max_tokens=4096, temperature=None, cancel=None):
        entered.set()
        assert release.wait(5), "test did not release the in-flight fake provider"
        return original(system, messages, tools, max_tokens, temperature, cancel)

    workers["research_helper"].chat_cancellable = paused_worker
    service.approve(commissioned, draft["id"], prepared["version"],
                    prepared["proposal"]["sha256"], "commissioned-approve")
    assert entered.wait(5), "approved work never reached the controlled worker call"
    store.revoke(owner, grant["commission_id"], reason="scratch boundary test")
    release.set()

    final = wait(service, draft["id"])

    assert final["status"] == "blocked"
    assert "COMMISSION_REVOKED" in final["reason"]
    assert workers["research_helper"].calls == 1
    assert workers["oracle"].calls == 0
    assert final["usage"]["reserved_usd"] == pytest.approx(0)
    assert all(attempt["status"] == "settled" for attempt in final["attempts"])


def test_coordinated_core_is_single_owner_and_reuses_one_work_service(vault):
    core = App(vault, coordinate=True, keys=KeyStore(use_keyring=False), broker_timeout=5)
    try:
        service = core._work_service()
        assert core._work_service() is service
        with pytest.raises(LeaseHeldError, match="another Librarian Core"):
            App(vault, coordinate=True, keys=KeyStore(use_keyring=False), broker_timeout=5)
    finally:
        assert core.close_runtime() is True
