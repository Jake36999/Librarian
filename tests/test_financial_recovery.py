"""Person-only interrupted paid-operation recovery through existing ledger owners."""
from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from resource_librarian import media_router, tts, usage_log
from resource_librarian.financial_recovery import FinancialRecoveryError, list_recoveries, resolve
from resource_librarian.registry import Context
from resource_librarian.vault import Vault
from test_app import served  # noqa: F401  (fixture)


def person_context(vault):
    return Context(tier="curate", vault=vault,
                   extras={"caller": "cli", "caller_kind": "person",
                           "authenticated_principal": "test-person"})


def assert_child_recovery_blocked(vault, owner, rid):
    script = r"""
import sys
from resource_librarian.financial_recovery import resolve
from resource_librarian.registry import Context
from resource_librarian.vault import Vault
vault = Vault(sys.argv[1])
ctx = Context(tier="curate", vault=vault,
              extras={"caller":"cli", "caller_kind":"person",
                      "authenticated_principal":"child-person"})
try:
    resolve(ctx, sys.argv[2], sys.argv[3], "not_sent", "Child process checked while provider was active.")
except Exception as exc:
    if "active" not in str(exc):
        raise
    print("active")
else:
    print("incorrectly resolved")
"""
    child = subprocess.run([sys.executable, "-B", "-c", script,
                            str(vault.root), owner, rid], capture_output=True, text=True,
                           cwd=str(Path(__file__).resolve().parents[1]), timeout=15)
    assert child.returncode == 0, child.stderr
    assert child.stdout.strip() == "active"


def assert_child_dispatch_blocked(vault, rid):
    script = r"""
import sys
from resource_librarian.usage_log import DispatchAlreadyClaimed, run_budget_dispatch
from resource_librarian.vault import Vault
vault = Vault(sys.argv[1])
try:
    run_budget_dispatch(vault, sys.argv[2], lambda: print("provider-entered"))
except DispatchAlreadyClaimed:
    print("blocked")
"""
    child = subprocess.run([sys.executable, "-B", "-c", script,
                            str(vault.root), rid], capture_output=True, text=True,
                           cwd=str(Path(__file__).resolve().parents[1]), timeout=15)
    assert child.returncode == 0, child.stderr
    assert child.stdout.strip() == "blocked"


def assert_child_recovery_resolves(vault, owner, rid, disposition, cost=None):
    script = r"""
import sys
from resource_librarian.financial_recovery import resolve
from resource_librarian.registry import Context
from resource_librarian.vault import Vault
vault = Vault(sys.argv[1])
ctx = Context(tier="curate", vault=vault,
              extras={"caller":"cli", "caller_kind":"person",
                      "authenticated_principal":"child-person"})
try:
    result = resolve(ctx, sys.argv[2], sys.argv[3], sys.argv[4],
                     "Independent process confirms the completed operation outcome.",
                     float(sys.argv[5]) if sys.argv[5] else None)
except Exception as exc:
    print("blocked:" + str(exc))
else:
    print("resolved:" + result["disposition"])
"""
    child = subprocess.run([sys.executable, "-B", "-c", script, str(vault.root), owner, rid,
                            disposition, "" if cost is None else str(cost)],
                           capture_output=True, text=True,
                           cwd=str(Path(__file__).resolve().parents[1]), timeout=15)
    assert child.returncode == 0, child.stderr
    assert child.stdout.strip() == "resolved:" + disposition


def test_core_unknown_reservation_keeps_liability_until_evidence_backed_resolution(vault):
    vault.set_setting("budget", "ceiling_usd", 1.0)
    reservation = usage_log.reserve_budget(vault, estimate_usd=0.04, role="stt",
                                           task="transcribe", model="test-asr")
    usage_log.settle_budget(vault, reservation["id"], outcome="unknown")
    ctx = person_context(vault)
    row = next(item for item in list_recoveries(ctx)["reservations"]
               if item["owner"] == "core" and item["reservation_id"] == reservation["id"])
    assert row["state"] == "unknown" and row["estimate_usd"] == pytest.approx(0.04)
    assert usage_log.committed_usd(vault) == pytest.approx(0.04)

    unknown = resolve(ctx, "core", reservation["id"], "unknown",
                      "Provider dashboard could not identify this request after the reset.")
    assert unknown["reconciliation_recorded"] is True
    assert usage_log.committed_usd(Vault(vault.root)) == pytest.approx(0.04)
    charged = resolve(ctx, "core", reservation["id"], "charged",
                      "Provider receipt req-771 confirms the original completed request.", 0.025)
    assert charged["reconciliation_recorded"] is True
    assert usage_log.committed_usd(Vault(vault.root)) == pytest.approx(0.025)
    replay = resolve(ctx, "core", reservation["id"], "charged",
                     "Provider receipt req-771 confirms the original completed request.", 0.025)
    assert replay["replayed"] is True
    with pytest.raises(usage_log.ReservationTransitionConflict):
        resolve(ctx, "core", reservation["id"], "not_sent",
                "Contradictory unsent assertion for an already confirmed charge.")
    entries = usage_log._read_reservation_entries(Vault(vault.root))
    final = next(row for row in reversed(entries)
                 if row.get("id") == reservation["id"] and row.get("type") == "reconcile")
    assert final["authorized_by"] == "test-person"
    assert final["evidence_sha256"] and final["cost_usd"] == pytest.approx(0.025)


def test_core_resolution_survives_a_fresh_process(vault):
    reservation = usage_log.reserve_budget(vault, estimate_usd=0.04, role="stt",
                                           task="transcribe", model="test-asr")
    usage_log.settle_budget(vault, reservation["id"], outcome="unknown")
    script = r"""
import sys
from resource_librarian.financial_recovery import resolve
from resource_librarian.registry import Context
from resource_librarian.usage_log import committed_usd
from resource_librarian.vault import Vault
vault = Vault(sys.argv[1])
ctx = Context(tier="curate", vault=vault,
              extras={"caller":"cli", "caller_kind":"person",
                      "authenticated_principal":"restart-person"})
result = resolve(ctx, "core", sys.argv[2], "charged",
                 "Fresh-process provider receipt confirms one completed attempt.", 0.03)
print(result["disposition"], committed_usd(vault))
"""
    child = subprocess.run([sys.executable, "-B", "-c", script, str(vault.root), reservation["id"]],
                           capture_output=True, text=True,
                           cwd=str(Path(__file__).resolve().parents[1]), timeout=20)
    assert child.returncode == 0, child.stderr
    assert child.stdout.strip() == "charged 0.03"
    assert usage_log.committed_usd(Vault(vault.root)) == pytest.approx(0.03)


def test_core_returned_provider_remains_owned_until_settlement(vault):
    """A finished HTTP call is still owned until its financial transition commits."""
    vault.set_setting("budget", "ceiling_usd", 1.0)
    reservation = usage_log.reserve_budget(vault, estimate_usd=0.04, role="embedding",
                                           task="embed", model="offline-embed")
    returned = threading.Event()
    allow_settlement = threading.Event()
    failures = []

    def original_invocation():
        try:
            usage_log.run_budget_dispatch(vault, reservation["id"], lambda: "provider returned")
            returned.set()
            if not allow_settlement.wait(10):
                raise AssertionError("settlement barrier was not released")
            usage_log.settle_budget(vault, reservation["id"], actual_usd=0.02,
                                    outcome="charged", accounted_actual=True)
        except BaseException as exc:
            failures.append(exc)

    worker = threading.Thread(target=original_invocation)
    worker.start()
    assert returned.wait(5), "provider operation did not reach the settlement boundary"
    try:
        rows = usage_log._read_reservation_entries(vault)
        assert [r["type"] for r in rows if r.get("id") == reservation["id"]] == [
            "reserve", "dispatch",
        ]
        # This launches an independent person-recovery process while the original Core
        # invocation is still alive and paused before its known charge is recorded.
        assert_child_recovery_blocked(vault, "core", reservation["id"])
        assert_child_dispatch_blocked(vault, reservation["id"])
    finally:
        allow_settlement.set()
        worker.join(10)
    assert not worker.is_alive()
    assert failures == []
    rows = usage_log._read_reservation_entries(Vault(vault.root))
    assert [r["type"] for r in rows if r.get("id") == reservation["id"]] == [
        "reserve", "dispatch", "settle", "dispatch_finished",
    ]
    assert usage_log.committed_usd(Vault(vault.root)) == pytest.approx(0.02)


def test_core_completed_owner_hands_uncertain_settlement_to_independent_recovery(
        vault, monkeypatch):
    reservation = usage_log.reserve_budget(vault, estimate_usd=0.04, role="embedding",
                                           task="settlement-handoff", model="offline-embed")
    usage_log.run_budget_dispatch(vault, reservation["id"], lambda: "charged provider response")

    def fail_settlement(*_args, **_kwargs):
        raise OSError("injected failed financial persistence")

    monkeypatch.setattr(usage_log, "_settle_budget", fail_settlement)
    with pytest.raises(OSError, match="injected failed financial persistence"):
        usage_log.settle_budget(vault, reservation["id"], actual_usd=0.02,
                                outcome="charged", accounted_actual=True)
    rows = usage_log._read_reservation_entries(vault)
    assert [row["type"] for row in rows if row.get("id") == reservation["id"]] == [
        "reserve", "dispatch", "dispatch_finished",
    ]

    # The provider operation has ended and the original owner durably handed the open
    # outcome to person recovery. A separate Core process must now be able to reconcile.
    assert_child_recovery_resolves(vault, "core", reservation["id"], "charged", 0.02)
    assert usage_log.committed_usd(Vault(vault.root)) == pytest.approx(0.02)


@pytest.mark.parametrize("owner", ["tts", "media"])
def test_external_completed_owner_hands_uncertain_settlement_to_independent_recovery(
        owner, vault, tmp_path, monkeypatch):
    monkeypatch.setenv("LIBRARIAN_CONFIG_DIR", str(tmp_path / "config"))
    if owner == "tts":
        rid, _ = tts.reserve(0.004, 30, "hexgrad/Kokoro-82M", "message", vault=vault,
                             request_key="settlement-handoff-tts",
                             request_fingerprint="same-tts-input")
        tts.mark_dispatched(rid, vault=vault)

        def fail_settlement(*_args, **_kwargs):
            raise OSError("injected TTS financial persistence failure")

        monkeypatch.setattr(tts, "_close", fail_settlement)
        with pytest.raises(OSError, match="TTS financial persistence"):
            tts.settle(rid, 0.002, vault=vault)
    else:
        rid, _ = media_router.reserve(0.004, "audio", "offline-model", limit=1.0,
                                      vault=vault, request_key="settlement-handoff-media",
                                      request_fingerprint="same-media-input")
        media_router.mark_dispatched(rid, vault=vault)

        def fail_settlement(*_args, **_kwargs):
            raise OSError("injected media financial persistence failure")

        monkeypatch.setattr(media_router, "_close", fail_settlement)
        with pytest.raises(OSError, match="media financial persistence"):
            media_router.settle(rid, 0.002, vault=vault)

    assert_child_recovery_resolves(vault, owner, rid, "charged", 0.002)
    listed = next(row for row in list_recoveries(person_context(Vault(vault.root)))
                  ["reservations"] if row["owner"] == owner and row["reservation_id"] == rid)
    assert listed["state"] == "reconciled_charged" and listed["operation_active"] is False


def test_same_process_duplicate_budget_claim_never_enters_provider_twice(vault):
    vault.set_setting("budget", "ceiling_usd", 1.0)
    reservation = usage_log.reserve_budget(vault, estimate_usd=0.04, role="embedding",
                                           task="embed", model="offline-embed")
    claim_barrier = threading.Barrier(2)
    entered = threading.Event()
    allow_return = threading.Event()
    duplicate_blocked = threading.Event()
    calls, outcomes = [], []

    def provider(label):
        calls.append(label)
        entered.set()
        if not allow_return.wait(10):
            raise AssertionError("provider barrier was not released")
        return label + " response"

    def invocation(label):
        try:
            claim_barrier.wait(5)
            usage_log.run_budget_dispatch(vault, reservation["id"],
                                          lambda: provider(label))
            outcomes.append((label, "entered"))
        except usage_log.DispatchAlreadyClaimed:
            outcomes.append((label, "blocked"))
            duplicate_blocked.set()

    workers = [threading.Thread(target=invocation, args=(label,)) for label in ("first", "second")]
    for worker in workers:
        worker.start()
    assert entered.wait(5), "first provider operation did not start"
    try:
        assert duplicate_blocked.wait(5), "second claim was not rejected while the first was active"
    finally:
        allow_return.set()
        for worker in workers:
            worker.join(10)
    assert all(not worker.is_alive() for worker in workers)
    assert sorted(state for _label, state in outcomes) == ["blocked", "entered"]
    assert len(calls) == 1
    assert calls == [next(label for label, state in outcomes if state == "entered")]
    usage_log.settle_budget(vault, reservation["id"], actual_usd=0.02, outcome="charged",
                            accounted_actual=True)
    with pytest.raises(usage_log.ReservationTransitionConflict):
        usage_log.run_budget_dispatch(vault, reservation["id"],
                                      lambda: calls.append("after-settlement"))
    rows = usage_log._read_reservation_entries(vault)
    assert [r["type"] for r in rows if r.get("id") == reservation["id"]] == [
        "reserve", "dispatch", "settle", "dispatch_finished",
    ]
    assert len(calls) == 1 and calls[0] in {"first", "second"}

    # A distinct, authorized reservation remains independently dispatchable.
    next_attempt = usage_log.reserve_budget(vault, estimate_usd=0.01, role="embedding",
                                            task="embed", model="offline-embed")
    usage_log.run_budget_dispatch(vault, next_attempt["id"], lambda: calls.append("new-attempt"))
    usage_log.settle_budget(vault, next_attempt["id"], actual_usd=0.01,
                            outcome="charged", accounted_actual=True)
    assert len(calls) == 2 and calls[0] in {"first", "second"}
    assert calls[1] == "new-attempt"


def test_operation_liveness_state_is_synchronized_scoped_and_cleared_after_terminal(vault):
    from resource_librarian import operation_liveness

    owner = operation_liveness.current_owner()
    rid = "same-reservation-id"
    scope = usage_log.vault_spend_key(vault)
    other_scope = str(vault.root / "other-library")
    operation_liveness.remember_started(scope, rid, owner)
    assert operation_liveness.is_active(owner, scope, rid) is True
    assert operation_liveness.is_active(owner, other_scope, rid) is True
    operation_liveness.finish_current(scope, rid, owner)
    assert operation_liveness.is_active(owner, scope, rid) is False
    assert operation_liveness.is_active(owner, other_scope, rid) is True
    operation_liveness.forget_current(scope, rid)
    assert operation_liveness.is_active(owner, scope, rid) is True


def test_remember_started_normalizes_path_outside_state_lock(monkeypatch):
    from resource_librarian import operation_liveness

    owner = operation_liveness.current_owner()
    scope = str(Path.cwd() / "synthetic-vault")
    rid = "liveness-path-outside-lock"
    original_key = operation_liveness._local_key
    observed = []

    def checked_local_key(*args):
        assert not operation_liveness._state_lock.locked()
        key = original_key(*args)
        assert not operation_liveness._state_lock.locked()
        observed.append(key)
        return key

    monkeypatch.setattr(operation_liveness, "_local_key", checked_local_key)
    operation_liveness.remember_started(scope, rid, owner)
    assert observed and observed[-1] in operation_liveness._started_here
    assert operation_liveness.is_active(owner, scope, rid) is True
    operation_liveness.finish_current(scope, rid, owner)
    assert operation_liveness.is_active(owner, scope, rid) is False
    operation_liveness.forget_finished(scope, rid, owner)
    assert operation_liveness.is_active(owner, scope, rid) is True


def test_terminal_finance_clears_local_completion_even_if_finish_marker_fails(vault, monkeypatch):
    from resource_librarian import operation_liveness

    reservation = usage_log.reserve_budget(vault, estimate_usd=0.01, role="embedding",
                                           task="finish-marker-cleanup")
    rid = reservation["id"]
    usage_log.run_budget_dispatch(vault, rid, lambda: "charged response")
    original_append = usage_log._append_reservation_unlocked

    def fail_only_finish_marker(target, row):
        if row.get("type") == "dispatch_finished":
            raise OSError("injected finish-marker persistence failure")
        return original_append(target, row)

    monkeypatch.setattr(usage_log, "_append_reservation_unlocked", fail_only_finish_marker)
    with pytest.raises(OSError, match="finish-marker persistence failure"):
        usage_log.settle_budget(vault, rid, actual_usd=0.005, outcome="charged",
                                accounted_actual=True)
    owner = next(row for row in usage_log._read_reservation_entries(vault)
                 if row.get("id") == rid and row.get("type") == "dispatch")
    key = operation_liveness._local_key(usage_log.vault_spend_key(vault), rid, owner)
    assert key not in operation_liveness._finished_here
    assert key not in operation_liveness._started_here
    assert usage_log._reservation_history(vault, rid)[1]["type"] == "settle"


def test_finish_failure_is_visible_without_primary_error_and_preserves_baseexception():
    from resource_librarian.operation_liveness import finish_preserving_error

    def fail_finish():
        raise OSError("finish marker fault")

    with pytest.raises(OSError, match="finish marker fault"):
        finish_preserving_error(fail_finish)

    class StopNow(BaseException):
        pass

    with pytest.raises(StopNow):
        try:
            raise StopNow("caller cancellation")
        finally:
            finish_preserving_error(fail_finish)


@pytest.mark.parametrize("owner", ["core", "tts", "media"])
def test_interrupted_dispatch_remains_liability_and_is_recoverable_after_owner_exit(
        vault, tmp_path, monkeypatch, owner):
    monkeypatch.setenv("LIBRARIAN_CONFIG_DIR", str(tmp_path / "owner-config"))
    script = r"""
import sys
from resource_librarian import media_router, tts, usage_log
from resource_librarian.vault import Vault
vault = Vault(sys.argv[1])
owner = sys.argv[2]
if owner == "core":
    vault.set_setting("budget", "ceiling_usd", 1.0)
    row = usage_log.reserve_budget(vault, estimate_usd=0.02, role="stt", task="transcribe")
    usage_log.mark_budget_dispatched(vault, row["id"])
    print(row["id"])
elif owner == "tts":
    rid, _ = tts.reserve(0.02, 20, "hexgrad/Kokoro-82M", "message", vault=vault)
    tts.mark_dispatched(rid, vault=vault)
    print(rid)
else:
    rid, _ = media_router.reserve(0.02, "video", "offline-model", limit=1.0, vault=vault)
    media_router.mark_dispatched(rid, vault=vault)
    print(rid)
"""
    child = subprocess.run([sys.executable, "-B", "-c", script, str(vault.root), owner],
                           capture_output=True, text=True,
                           cwd=str(Path(__file__).resolve().parents[1]), timeout=20)
    assert child.returncode == 0, child.stderr
    rid = child.stdout.strip()
    assert rid
    fresh = Vault(vault.root)
    row = next(item for item in list_recoveries(person_context(fresh))["reservations"]
               if item["owner"] == owner and item["reservation_id"] == rid)
    assert row["state"] == "unknown" and row["operation_active"] is False
    result = resolve(person_context(fresh), owner, rid, "charged",
                     f"Restarted process review retained liability for interrupted {owner} dispatch.",
                     0.02)
    assert result["reconciliation_recorded"] is True


def test_person_recovery_resolves_actual_stt_lost_response_without_relaunch(vault, monkeypatch):
    from resource_librarian import stt

    vault.set_setting("services", "stt", "deepinfra:Qwen/Qwen3-ASR-0.6B")
    vault.set_setting("budget", "ceiling_usd", 0.01)
    monkeypatch.setenv("DEEPINFRA_API_KEY", "offline-test-key")
    dispatches = []

    def lose_response(*_args):
        dispatches.append("sent")
        raise stt.SttError("fake transport lost the response after dispatch")

    with pytest.raises(stt.SttOutcomeUncertain) as uncertain:
        stt.transcribe(vault, b"RIFF", post=lose_response)
    assert len(dispatches) == 1
    rid = uncertain.value.reservation_id

    restarted = Vault(vault.root)
    before = next(row for row in list_recoveries(person_context(restarted))["reservations"]
                  if row["owner"] == "core" and row["reservation_id"] == rid)
    assert before["state"] == "unknown"
    assert usage_log.committed_usd(restarted) == pytest.approx(before["estimate_usd"])
    resolved = resolve(person_context(restarted), "core", rid, "charged",
                       "Provider billing receipt confirms the single STT request.", 0.0004)
    assert resolved["reconciliation_recorded"] is True
    assert usage_log.committed_usd(Vault(vault.root)) == pytest.approx(0.0004)
    assert len(dispatches) == 1


@pytest.mark.parametrize("owner", ["tts", "media"])
@pytest.mark.parametrize("outcome", ["charged", "not_sent", "unknown"])
def test_external_recovery_uses_original_owner_id_and_converges(vault, tmp_path, monkeypatch,
                                                                  owner, outcome):
    config = tmp_path / "user-config"
    monkeypatch.setenv("LIBRARIAN_CONFIG_DIR", str(config))
    vault.set_setting(owner, "cap_usd", 1.0)
    cost = 0.012345
    if owner == "tts":
        rid, _ = tts.reserve(cost, 25, "hexgrad/Kokoro-82M", "message", vault=vault,
                             request_key="tts-recovery-attempt", request_fingerprint="same-input")
        tts.settle(rid, cost, outcome="unknown", vault=vault)
    else:
        rid, _ = media_router.reserve(cost, "video", "test-model", limit=1.0, vault=vault,
                                      request_key="media-recovery-attempt",
                                      request_fingerprint="same-input")
        media_router.settle(rid, cost, outcome="unknown", vault=vault)
    ctx = person_context(vault)
    row = next(item for item in list_recoveries(ctx)["reservations"]
               if item["owner"] == owner and item["reservation_id"] == rid)
    assert row["state"] == "unknown"
    reported_cost = cost if outcome == "charged" else None
    resolved = resolve(ctx, owner, rid, outcome,
                       f"Person reviewed {owner} receipt history for reservation {rid}.",
                       reported_cost)
    assert resolved["reconciliation_recorded"] is True
    ledger = tts if owner == "tts" else media_router
    rows = ledger._entries()
    terminal = next(row for row in reversed(rows)
                    if row.get("id") == rid and row.get("type") == "reconcile") if outcome != "unknown" else None
    if outcome == "charged":
        assert ledger.committed(rows, vault=vault) == pytest.approx(cost)
        assert terminal["outcome"] == "charged" and terminal["evidence"]
    elif outcome == "not_sent":
        assert ledger.committed(rows, vault=vault) == pytest.approx(0.0)
        assert terminal["outcome"] == "released"
    else:
        assert ledger.committed(rows, vault=vault) == pytest.approx(cost)
        assert any(row.get("id") == rid and row.get("type") == "reconcile_note" for row in rows)
    fresh = list_recoveries(person_context(Vault(vault.root)))
    persisted = next(item for item in fresh["reservations"]
                     if item["owner"] == owner and item["reservation_id"] == rid)
    expected = {"charged": "reconciled_charged", "not_sent": "reconciled_not_sent",
                "unknown": "unknown"}[outcome]
    assert persisted["state"] == expected
    replay = resolve(ctx, owner, rid, outcome,
                     f"Person reviewed {owner} receipt history for reservation {rid}.",
                     reported_cost)
    assert replay["replayed"] is True
    if outcome == "charged":
        conflict_type = (usage_log.ReservationTransitionConflict if owner == "tts"
                         else media_router.MediaTransitionConflict)
        with pytest.raises(conflict_type):
            resolve(ctx, owner, rid, "not_sent", "Contradictory unsent evidence.")
        replay_type = tts.TtsReplayUnavailable if owner == "tts" else media_router.MediaReplayUnavailable
        with pytest.raises(replay_type):
            if owner == "tts":
                tts.reserve(cost, 25, "hexgrad/Kokoro-82M", "message", vault=vault,
                            request_key="tts-recovery-attempt", request_fingerprint="same-input")
            else:
                media_router.reserve(cost, "video", "test-model", limit=1.0, vault=vault,
                                     request_key="media-recovery-attempt",
                                     request_fingerprint="same-input")
    elif outcome == "unknown":
        replay_type = tts.TtsReplayUnavailable if owner == "tts" else media_router.MediaReplayUnavailable
        with pytest.raises(replay_type):
            if owner == "tts":
                tts.reserve(cost, 25, "hexgrad/Kokoro-82M", "message", vault=vault,
                            request_key="tts-recovery-attempt", request_fingerprint="same-input")
            else:
                media_router.reserve(cost, "video", "test-model", limit=1.0, vault=vault,
                                     request_key="media-recovery-attempt",
                                     request_fingerprint="same-input")
    elif outcome == "not_sent":
        if owner == "tts":
            retried, _ = tts.reserve(cost, 25, "hexgrad/Kokoro-82M", "message", vault=vault,
                                     request_key="tts-recovery-attempt", request_fingerprint="same-input")
            assert retried != rid
            tts.release(retried, "test cleanup after explicit not-sent recovery", vault=vault)
        else:
            retried, _ = media_router.reserve(cost, "video", "test-model", limit=1.0, vault=vault,
                                              request_key="media-recovery-attempt",
                                              request_fingerprint="same-input")
            assert retried != rid
            media_router.release(retried, "test cleanup after explicit not-sent recovery", vault=vault)


def test_visible_core_settlement_can_be_person_confirmed_after_sync_failure(vault, monkeypatch):
    from resource_librarian import usage_log

    reservation = usage_log.reserve_budget(vault, estimate_usd=0.03, role="embeddings", task="embed")
    real_fsync = usage_log.os.fsync
    monkeypatch.setattr(usage_log.os, "fsync", lambda _fd: (_ for _ in ()).throw(
        OSError("visible settlement sync failed")))
    with pytest.raises(usage_log.ReservationDurabilityUncertain):
        usage_log.settle_budget(vault, reservation["id"], actual_usd=0.02,
                                outcome="charged", accounted_actual=True)
    monkeypatch.setattr(usage_log.os, "fsync", real_fsync)
    result = resolve(person_context(vault), "core", reservation["id"], "charged",
                     "Provider receipt confirms the visible embedding settlement.", 0.02)
    assert result["reconciliation_recorded"] is True
    assert usage_log.committed_usd(Vault(vault.root)) == pytest.approx(0.02)


def test_recovery_controller_refuses_non_person_context_and_work_owner(vault):
    agent = Context(tier="curate", vault=vault,
                    extras={"caller": "mcp", "caller_kind": "mcp", "actor": {"kind": "agent"}})
    with pytest.raises(FinancialRecoveryError, match="person"):
        list_recoveries(agent)
    reservation = usage_log.reserve_budget(vault, estimate_usd=0.01, role="clerk", task="work",
                                           ref="work:ticket-attempt:phase")
    with pytest.raises(usage_log.ReservationTransitionConflict, match="Work-owned"):
        resolve(person_context(vault), "core", reservation["id"], "not_sent",
                "Work owner must reconcile its own attempt and evidence.")


def test_recovery_rejects_nonfinite_or_negative_confirmed_cost(vault):
    reservation = usage_log.reserve_budget(vault, estimate_usd=0.03, role="stt", task="transcribe")
    for amount in (float("nan"), float("inf"), -0.01, True):
        with pytest.raises(FinancialRecoveryError, match="finite non-negative"):
            resolve(person_context(vault), "core", reservation["id"], "charged",
                    "Provider billing record", amount)
    assert usage_log.committed_usd(vault) == pytest.approx(0.03)


def test_cli_recovery_surface_is_not_an_agent_tool():
    from resource_librarian.cli import build_parser
    from resource_librarian.registry import REGISTRY

    parsed = build_parser().parse_args(["spend-recovery", "list"])
    assert parsed.command == "spend-recovery" and parsed.recovery_action == "list"
    assert "spend-recovery" not in {spec.name for spec in REGISTRY.for_tier("curate")}


def test_person_cli_lists_recoveries_without_registering_a_tool(vault, capsys):
    from resource_librarian.cli import main

    reservation = usage_log.reserve_budget(vault, estimate_usd=0.01, role="stt", task="transcribe")
    usage_log.settle_budget(vault, reservation["id"], outcome="unknown")
    assert main(["--vault", str(vault.root), "spend-recovery", "list"]) == 0
    out = json.loads(capsys.readouterr().out)
    row = next(item for item in out["reservations"] if item["reservation_id"] == reservation["id"])
    assert row["owner"] == "core" and row["state"] == "unknown"


def test_active_core_exposes_recovery_only_on_owner_authenticated_admin_route(served, monkeypatch):
    from resource_librarian import usage_log

    app, client, _ = served
    reservation = usage_log.reserve_budget(app.vault, estimate_usd=0.01, role="stt", task="transcribe")
    usage_log.settle_budget(app.vault, reservation["id"], outcome="unknown")
    status, listed = client.post("/api/admin/spend-recovery", {"action": "list"})
    assert status == 200
    row = next(item for item in listed["reservations"]
               if item["owner"] == "core" and item["reservation_id"] == reservation["id"])
    assert row["state"] == "unknown"
    status, resolved = client.post("/api/admin/spend-recovery", {
        "action": "resolve", "owner": "core", "reservation_id": reservation["id"],
        "outcome": "not_sent", "evidence": "Provider receipt confirms a pre-dispatch refusal.",
    })
    assert status == 200 and resolved["reconciliation_recorded"] is True
    monkeypatch.setattr(usage_log, "_confirm_reservation_unlocked",
                        lambda *_: (_ for _ in ()).throw(
                            usage_log.ReservationDurabilityUncertain(reservation["id"], "reconcile")))
    status, uncertain = client.post("/api/admin/spend-recovery", {
        "action": "resolve", "owner": "core", "reservation_id": reservation["id"],
        "outcome": "not_sent", "evidence": "Provider receipt confirms a pre-dispatch refusal.",
    })
    assert status == 409
    assert uncertain["error"] == "reservation_durability_uncertain"
    assert uncertain["effect_uncertain"] is True
    assert uncertain["reservation_id"] == reservation["id"]
    assert uncertain["transition"] == "reconcile"


def test_active_core_media_recovery_preserves_external_confirmation_uncertainty(
        served, vault, tmp_path, monkeypatch):
    from resource_librarian import media_router

    monkeypatch.setenv("LIBRARIAN_CONFIG_DIR", str(tmp_path / "media-recovery-config"))
    _app, client, _ = served
    rid, cost = media_router.reserve(0.04, "video", "test-model", limit=1.0, vault=vault)
    media_router.settle(rid, cost, outcome="unknown", vault=vault)
    monkeypatch.setattr(media_router, "_confirm_existing", lambda *_: (_ for _ in ()).throw(
        media_router.MediaOutcomeUncertain(rid, "reconcile")))
    status, uncertain = client.post("/api/admin/spend-recovery", {
        "action": "resolve", "owner": "media", "reservation_id": rid,
        "outcome": "not_sent", "evidence": "The provider refused before accepting the request.",
    })
    assert status == 409
    assert uncertain["error"] == "media_outcome_uncertain"
    assert uncertain["effect_uncertain"] is True
    assert uncertain["reservation_id"] == rid
    assert uncertain["transition"] == "reconcile"


def test_legacy_untagged_external_reservation_is_discoverable_and_stays_shared(
        vault, tmp_path, monkeypatch):
    monkeypatch.setenv("LIBRARIAN_CONFIG_DIR", str(tmp_path / "legacy-config"))
    rid, _ = media_router.reserve(0.05, "video", "legacy-model", limit=1.0)
    media_router.settle(rid, 0.05, outcome="unknown")
    row = next(item for item in list_recoveries(person_context(vault))["reservations"]
               if item["owner"] == "media" and item["reservation_id"] == rid)
    assert row["legacy_shared"] is True and row["state"] == "unknown"
    resolve(person_context(vault), "media", rid, "not_sent",
            "Legacy provider record confirms the request was refused before acceptance.")
    terminal = next(entry for entry in reversed(media_router._entries())
                    if entry.get("id") == rid and entry.get("type") == "reconcile")
    assert "vault" not in terminal
    assert media_router.committed(media_router._entries(), vault=vault) == pytest.approx(0.0)


def test_charged_media_provider_error_stays_charged_through_recovery(served, tmp_path, monkeypatch):
    app, _client, _ = served
    vault = app.vault
    monkeypatch.setenv("DEEPINFRA_API_KEY", "sk-test-provider-error")
    with pytest.raises(media_router.MediaRouterError, match="terminal status"):
        media_router.invoke(
            vault, service="video", model="FastVideo/FastWan2.2-TI2V-5B-FullAttn-Diffusers",
            params={"prompt": "charged provider error"}, output_dir=tmp_path / "out",
            request_id="charged-provider-error",
            send=lambda *args: {"status": "FAILED", "inference_status": {
                "status": "FAILED", "cost": 0.00625,
            }},
        )

    rid = next(entry["id"] for entry in reversed(media_router._entries())
               if entry.get("type") == "settle" and entry.get("outcome") == "provider_error")
    row = next(item for item in list_recoveries(person_context(vault))["reservations"]
               if item["owner"] == "media" and item["reservation_id"] == rid)
    assert row["state"] == "charged"
    assert row["cost_usd"] == pytest.approx(0.00625)
    with pytest.raises(media_router.MediaTransitionConflict):
        resolve(person_context(vault), "media", row["reservation_id"], "not_sent",
                "Attempt to contradict terminal provider charge.")
    assert media_router.spent(vault=vault) == pytest.approx(0.00625)
    resolve(person_context(vault), "media", row["reservation_id"], "charged",
            "Provider terminal receipt confirms the actual charge.", 0.00625)
    assert media_router.spent(vault=vault) == pytest.approx(0.00625)


def test_media_recovery_cannot_release_while_terminal_provider_request_is_active(
        served, tmp_path, monkeypatch):
    app, _client, _ = served
    vault = app.vault
    monkeypatch.setenv("DEEPINFRA_API_KEY", "sk-test-active-media")
    entered, finish = threading.Event(), threading.Event()
    failures: list[BaseException] = []

    def fake_send(*_args):
        entered.set()
        assert finish.wait(5)
        return {"status": "FAILED", "inference_status": {"status": "FAILED", "cost": 0.003}}

    def invoke():
        try:
            media_router.invoke(
                vault, service="video", model="FastVideo/FastWan2.2-TI2V-5B-FullAttn-Diffusers",
                params={"prompt": "paused active request"}, output_dir=tmp_path / "out",
                send=fake_send,
            )
        except BaseException as exc:
            failures.append(exc)

    worker = threading.Thread(target=invoke)
    worker.start()
    assert entered.wait(5), "fake terminal transport did not reach dispatch"
    rid = next(row["id"] for row in reversed(media_router._entries()) if row.get("type") == "reserve")
    listed = next(row for row in list_recoveries(person_context(vault))["reservations"]
                  if row["owner"] == "media" and row["reservation_id"] == rid)
    assert listed["operation_active"] is True
    assert_child_recovery_blocked(vault, "media", rid)

    finish.set()
    worker.join(5)
    assert not worker.is_alive()
    assert len(failures) == 1 and isinstance(failures[0], media_router.MediaRouterError)
    listed = next(row for row in list_recoveries(person_context(vault))["reservations"]
                  if row["owner"] == "media" and row["reservation_id"] == rid)
    assert listed["state"] == "charged" and listed["cost_usd"] == pytest.approx(0.003)
    assert media_router.spent(vault=vault) == pytest.approx(0.003)


def test_media_recovery_cannot_release_after_provider_return_before_settlement(
        served, tmp_path, monkeypatch):
    app, _client, _ = served
    vault = app.vault
    monkeypatch.setenv("DEEPINFRA_API_KEY", "sk-test-returned-media")
    provider_returned, allow_settlement = threading.Event(), threading.Event()
    calls, failures = [], []
    real_settle = media_router.settle

    def paused_settlement(rid, cost, outcome="charged", *, vault=None, **kwargs):
        provider_returned.set()
        assert allow_settlement.wait(5), "media settlement barrier was not released"
        return real_settle(rid, cost, outcome=outcome, vault=vault, **kwargs)

    def fake_send(url, content_type, body, key, timeout):
        calls.append(url)
        return {"audio": "SUQzcmV0dXJuZWQtbWVkaWE=", "output_format": "mp3",
                "duration_seconds": 2, "inference_status": {"cost": 0.004}}

    monkeypatch.setattr(media_router, "settle", paused_settlement)
    kwargs = {
        "service": "music", "model": "ACE-Step/acestep-v15-xl-sft",
        "params": {"prompt": "Returned but not settled."},
        "output_dir": tmp_path / "returned-media", "filename_stem": "gap",
        "request_id": "return-settle-gap-media", "send": fake_send,
    }

    def invoke():
        try:
            media_router.invoke(vault, **kwargs)
        except BaseException as exc:
            failures.append(exc)

    worker = threading.Thread(target=invoke)
    worker.start()
    assert provider_returned.wait(5), "media did not reach financial settlement"
    rid = next(row["id"] for row in reversed(media_router._entries())
               if row.get("type") == "reserve")
    listed = next(row for row in list_recoveries(person_context(vault))["reservations"]
                  if row["owner"] == "media" and row["reservation_id"] == rid)
    assert listed["operation_active"] is True and listed["state"] == "active"
    with pytest.raises(media_router.MediaTransitionConflict, match="active"):
        resolve(person_context(vault), "media", rid, "not_sent",
                "Provider returned before settlement.")
    with pytest.raises(media_router.MediaOutcomeUncertain):
        media_router.invoke(vault, **kwargs)
    assert len(calls) == 1
    allow_settlement.set()
    worker.join(5)
    assert not worker.is_alive() and failures == []
    listed = next(row for row in list_recoveries(person_context(vault))["reservations"]
                  if row["owner"] == "media" and row["reservation_id"] == rid)
    assert listed["state"] == "charged" and listed["operation_active"] is False


def test_core_recovery_cannot_release_while_runtime_provider_is_active(vault):
    import threading
    from resource_librarian.model_invocation import (InvocationPayload, InvocationRuntime,
                                                     InvocationScope, TaskContract)
    from resource_librarian.providers import Provider, Reply

    vault.set_setting("budget", "ceiling_usd", 1.0)
    entered, finish = threading.Event(), threading.Event()
    failures: list[BaseException] = []

    class BlockingProvider(Provider):
        name = model = "offline-priced-model"

        def chat(self, system, messages, tools, max_tokens=4096, temperature=None):
            entered.set()
            assert finish.wait(5)
            return Reply(text="done", model=self.model,
                         usage={"estimated_cost_usd": 0.004})

        def models(self):
            return [self.model]

    runtime = InvocationRuntime(budget_vault=vault, cost_estimator=lambda *_: 0.01)
    payload = InvocationPayload.from_legacy("system", [{"role": "user", "content": "request"}], [])
    scope = InvocationScope(role="lead", task=TaskContract(id="active-core", kind="chat"))

    def invoke():
        try:
            runtime.invoke(BlockingProvider(), payload, scope=scope)
        except BaseException as exc:
            failures.append(exc)

    worker = threading.Thread(target=invoke)
    worker.start()
    assert entered.wait(5), "fake Core provider did not reach dispatch"
    rid = next(row["id"] for row in reversed(usage_log._read_reservation_entries(vault))
               if row.get("type") == "reserve")
    assert_child_recovery_blocked(vault, "core", rid)

    finish.set()
    worker.join(5)
    assert not worker.is_alive() and not failures
    row = next(row for row in list_recoveries(person_context(vault))["reservations"]
               if row["owner"] == "core" and row["reservation_id"] == rid)
    assert row["state"] == "charged" and row["cost_usd"] == pytest.approx(0.004)


def test_core_provider_completion_survives_marker_and_settlement_failures(vault, monkeypatch):
    from resource_librarian.model_invocation import (InvocationPayload, InvocationRuntime,
                                                     InvocationScope, TaskContract)
    from resource_librarian.providers import Provider, Reply

    vault.set_setting("budget", "ceiling_usd", 1.0)
    calls = []

    class LocalProvider(Provider):
        name = model = "offline-priced-model"

        def chat(self, system, messages, tools, max_tokens=4096, temperature=None):
            calls.append(1)
            return Reply(text="completed once", model=self.model,
                         usage={"estimated_cost_usd": 0.004})

        def models(self):
            return [self.model]

    read_rows = usage_log._read_reservation_entries
    completion_read_failed = False

    def fail_completion_read(vault_arg):
        nonlocal completion_read_failed
        if calls and not completion_read_failed:
            completion_read_failed = True
            raise OSError("completion marker ledger read failed")
        return read_rows(vault_arg)

    monkeypatch.setattr(usage_log, "_read_reservation_entries", fail_completion_read)

    def fail_settlement(_vault, rid, **_kwargs):
        raise usage_log.ReservationDurabilityUncertain(rid, "settle")

    monkeypatch.setattr(usage_log, "_settle_budget", fail_settlement)
    runtime = InvocationRuntime(budget_vault=vault, cost_estimator=lambda *_: 0.01)
    payload = InvocationPayload.from_legacy("system", [{"role": "user", "content": "request"}], [])
    scope = InvocationScope(role="lead", task=TaskContract(id="marker-failure", kind="chat"))
    with pytest.raises(usage_log.ReservationDurabilityUncertain) as uncertain:
        runtime.invoke(LocalProvider(), payload, scope=scope)
    assert calls == [1]

    person = person_context(vault)
    row = next(item for item in list_recoveries(person)["reservations"]
               if item["owner"] == "core" and item["reservation_id"] == uncertain.value.reservation_id)
    assert row["state"] == "unknown" and row["operation_active"] is False
    resolved = resolve(person, "core", row["reservation_id"], "charged",
                       "Offline provider receipt confirms one completed request.", 0.004)
    assert resolved["reconciliation_recorded"] is True
    assert calls == [1]


def test_core_provider_return_then_process_exit_keeps_recoverable_liability(vault, tmp_path):
    marker = tmp_path / "one-offline-provider-effect"
    script = r"""
import os, sys
from pathlib import Path
from resource_librarian import usage_log
from resource_librarian.vault import Vault
vault = Vault(sys.argv[1])
reservation = usage_log.reserve_budget(vault, estimate_usd=0.02, role="stt", task="exit-after-return")
def effect():
    Path(sys.argv[2]).write_text("one", encoding="ascii")
    return "provider returned"
usage_log.run_budget_dispatch(vault, reservation["id"], effect)
print(reservation["id"], flush=True)
os._exit(0)
"""
    child = subprocess.run([sys.executable, "-B", "-c", script, str(vault.root), str(marker)],
                           capture_output=True, text=True,
                           cwd=str(Path(__file__).resolve().parents[1]), timeout=20)
    assert child.returncode == 0, child.stderr
    rid = child.stdout.strip()
    assert rid and marker.read_text(encoding="ascii") == "one"

    restarted = Vault(vault.root)
    row = next(item for item in list_recoveries(person_context(restarted))["reservations"]
               if item["owner"] == "core" and item["reservation_id"] == rid)
    assert row["state"] == "unknown" and row["operation_active"] is False
    assert usage_log.committed_usd(restarted) == pytest.approx(0.02)
    resolved = resolve(person_context(restarted), "core", rid, "charged",
                       "Offline terminal receipt confirms the one returned request.", 0.006)
    assert resolved["reconciliation_recorded"] is True
    assert usage_log.committed_usd(Vault(vault.root)) == pytest.approx(0.006)
    assert marker.read_text(encoding="ascii") == "one"


def test_core_dispatch_marker_sync_failure_never_calls_the_provider(vault, monkeypatch):
    vault.set_setting("budget", "ceiling_usd", 1.0)
    reservation = usage_log.reserve_budget(vault, estimate_usd=0.02, role="embed", task="marker-failure")
    real_fsync = usage_log.os.fsync
    syncs = 0
    calls = []

    def fail_visible_dispatch_sync(fd):
        nonlocal syncs
        syncs += 1
        real_fsync(fd)
        if syncs == 1:
            raise OSError("dispatch marker sync failed after write")

    monkeypatch.setattr(usage_log.os, "fsync", fail_visible_dispatch_sync)
    with pytest.raises(usage_log.ReservationDurabilityUncertain) as uncertain:
        usage_log.run_budget_dispatch(vault, reservation["id"], lambda: calls.append("sent"))
    assert uncertain.value.reservation_id == reservation["id"] and calls == []
    monkeypatch.setattr(usage_log.os, "fsync", real_fsync)
    with pytest.raises(usage_log.DispatchAlreadyClaimed):
        usage_log.run_budget_dispatch(vault, reservation["id"],
                                      lambda: calls.append("duplicate-after-uncertain-marker"))
    assert_child_dispatch_blocked(vault, reservation["id"])
    resolved = resolve(person_context(vault), "core", reservation["id"], "not_sent",
                       "The dispatch marker failed before the fake provider callback began.")
    assert resolved["reconciliation_recorded"] is True
    assert calls == [] and usage_log.committed_usd(vault) == pytest.approx(0.0)


@pytest.mark.parametrize("failure_stage", ["write", "flush", "fsync"])
def test_core_settlement_write_flush_and_sync_faults_keep_finished_dispatch(
        vault, monkeypatch, failure_stage):
    import builtins
    from resource_librarian.model_invocation import (InvocationPayload, InvocationRuntime,
                                                     InvocationScope, TaskContract)
    from resource_librarian.providers import Provider, Reply

    vault.set_setting("budget", "ceiling_usd", 1.0)
    calls = []

    class LocalProvider(Provider):
        name = model = "offline-priced-model"

        def chat(self, system, messages, tools, max_tokens=4096, temperature=None):
            calls.append(1)
            return Reply(text="one charged result", model=self.model,
                         usage={"estimated_cost_usd": 0.004})

        def models(self):
            return [self.model]

    real_open = builtins.open
    real_fsync = usage_log.os.fsync
    ledger = usage_log.reservation_ledger_path(vault).resolve()
    append_count = 0
    settlement_fd = None
    injected = False

    class FaultHandle:
        def __init__(self, handle, is_settlement):
            self.handle = handle
            self.is_settlement = is_settlement

        def __enter__(self):
            self.handle.__enter__()
            nonlocal settlement_fd
            if self.is_settlement:
                settlement_fd = self.handle.fileno()
            return self

        def __exit__(self, *args):
            return self.handle.__exit__(*args)

        def write(self, value):
            if self.is_settlement and failure_stage == "write":
                raise OSError("injected settlement write failure")
            return self.handle.write(value)

        def flush(self):
            self.handle.flush()
            if self.is_settlement and failure_stage == "flush":
                raise OSError("injected settlement flush failure")

        def fileno(self):
            return self.handle.fileno()

    def intercept_open(file, mode="r", *args, **kwargs):
        nonlocal append_count
        path = Path(file).resolve() if isinstance(file, (str, Path)) else None
        handle = real_open(file, mode, *args, **kwargs)
        if path == ledger and "a" in mode:
            append_count += 1
            return FaultHandle(handle, append_count == 3)
        return handle

    def intercept_fsync(fd):
        nonlocal injected
        if failure_stage == "fsync" and fd == settlement_fd and not injected:
            injected = True
            real_fsync(fd)
            raise OSError("injected settlement fsync failure")
        return real_fsync(fd)

    monkeypatch.setattr(builtins, "open", intercept_open)
    monkeypatch.setattr(usage_log.os, "fsync", intercept_fsync)
    runtime = InvocationRuntime(budget_vault=vault, cost_estimator=lambda *_: 0.01)
    payload = InvocationPayload.from_legacy("system", [{"role": "user", "content": "request"}], [])
    scope = InvocationScope(role="lead", task=TaskContract(id=f"settle-{failure_stage}", kind="chat"))
    with pytest.raises(usage_log.ReservationDurabilityUncertain) as uncertain:
        runtime.invoke(LocalProvider(), payload, scope=scope)
    assert calls == [1]
    monkeypatch.setattr(builtins, "open", real_open)
    monkeypatch.setattr(usage_log.os, "fsync", real_fsync)

    person = person_context(vault)
    before = next(row for row in list_recoveries(person)["reservations"]
                  if row["owner"] == "core" and row["reservation_id"] == uncertain.value.reservation_id)
    assert before["operation_active"] is False and before["state"] in {"unknown", "charged"}
    resolved = resolve(person, "core", before["reservation_id"], "charged",
                       f"Offline receipt confirms the one {failure_stage}-faulted request.", 0.004)
    assert resolved["owner"] == "core"
    assert usage_log.committed_usd(Vault(vault.root)) == pytest.approx(0.004)
    assert calls == [1]


@pytest.mark.parametrize("finish_stage", ["write", "flush", "fsync"])
def test_core_completion_marker_fault_keeps_provider_lifetime_closed_for_recovery(
        vault, monkeypatch, finish_stage):
    import builtins
    from resource_librarian.model_invocation import (InvocationPayload, InvocationRuntime,
                                                     InvocationScope, TaskContract)
    from resource_librarian.providers import Provider, Reply

    vault.set_setting("budget", "ceiling_usd", 1.0)
    calls = []

    class LocalProvider(Provider):
        name = model = "offline-priced-model"

        def chat(self, system, messages, tools, max_tokens=4096, temperature=None):
            calls.append(1)
            return Reply(text="one completed request", model=self.model,
                         usage={"estimated_cost_usd": 0.004})

        def models(self):
            return [self.model]

    real_open = builtins.open
    real_fsync = usage_log.os.fsync
    ledger = usage_log.reservation_ledger_path(vault).resolve()
    finish_fd = None
    fsync_faulted = False

    class FaultHandle:
        def __init__(self, handle, is_finish):
            self.handle = handle
            self.is_finish = is_finish

        def __enter__(self):
            self.handle.__enter__()
            nonlocal finish_fd
            if self.is_finish:
                finish_fd = self.handle.fileno()
            return self

        def __exit__(self, *args):
            return self.handle.__exit__(*args)

        def write(self, value):
            if self.is_finish and finish_stage == "write":
                raise OSError("injected completion marker write failure")
            return self.handle.write(value)

        def flush(self):
            self.handle.flush()
            if self.is_finish and finish_stage == "flush":
                raise OSError("injected completion marker flush failure")

        def fileno(self):
            return self.handle.fileno()

    original_open_calls = 0

    def intercept_open(file, mode="r", *args, **kwargs):
        nonlocal original_open_calls
        path = Path(file).resolve() if isinstance(file, (str, Path)) else None
        handle = real_open(file, mode, *args, **kwargs)
        if path == ledger and "a" in mode:
            original_open_calls += 1
            return FaultHandle(handle, original_open_calls == 3)
        return handle

    def intercept_fsync(fd):
        nonlocal fsync_faulted
        if finish_stage == "fsync" and fd == finish_fd and not fsync_faulted:
            fsync_faulted = True
            real_fsync(fd)
            raise OSError("injected completion marker fsync failure")
        return real_fsync(fd)

    monkeypatch.setattr(builtins, "open", intercept_open)
    monkeypatch.setattr(usage_log.os, "fsync", intercept_fsync)

    def fail_settlement(_vault, rid, **_kwargs):
        raise usage_log.ReservationDurabilityUncertain(rid, "settle")

    real_settle = usage_log._settle_budget
    monkeypatch.setattr(usage_log, "_settle_budget", fail_settlement)
    runtime = InvocationRuntime(budget_vault=vault, cost_estimator=lambda *_: 0.01)
    payload = InvocationPayload.from_legacy("system", [{"role": "user", "content": "request"}], [])
    scope = InvocationScope(role="lead", task=TaskContract(id=f"finish-{finish_stage}", kind="chat"))
    with pytest.raises(usage_log.ReservationDurabilityUncertain) as uncertain:
        runtime.invoke(LocalProvider(), payload, scope=scope)
    assert calls == [1]

    monkeypatch.setattr(builtins, "open", real_open)
    monkeypatch.setattr(usage_log.os, "fsync", real_fsync)
    monkeypatch.setattr(usage_log, "_settle_budget", real_settle)
    person = person_context(vault)
    row = next(item for item in list_recoveries(person)["reservations"]
               if item["owner"] == "core" and item["reservation_id"] == uncertain.value.reservation_id)
    assert row["state"] == "unknown" and row["operation_active"] is False
    resolved = resolve(person, "core", row["reservation_id"], "charged",
                       f"Offline terminal receipt confirms one request after {finish_stage} fault.", 0.004)
    assert resolved["reconciliation_recorded"] is True
    assert usage_log.committed_usd(Vault(vault.root)) == pytest.approx(0.004)
    assert calls == [1]
