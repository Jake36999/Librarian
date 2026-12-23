"""Text to speech (slot 5): two modes on one pipeline, speakable chunks,
audio kept so a second reading is free, and a $2 cap checked before anything is sent."""
import base64
import hashlib
import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from resource_librarian import tts

from conftest import write_note
from test_app import served  # noqa: F401  (fixture)

MP3 = "data:audio/mp3;base64," + base64.b64encode(b"ID3fake-audio").decode()


def fake_post(log):
    def post(url, body, key):
        log.append((url, body))
        return {"audio": MP3, "inference_status": {"cost": len(body["text"]) * 0.99 / 1e6}}
    return post


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("LIBRARIAN_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("DEEPINFRA_API_KEY", "test-key")
    return tmp_path / "config" / "tts-spend.jsonl"


def test_what_is_read_is_the_prose_in_whole_sentences():
    text = ("---\ntype: note\n---\n# Week Plan\n\nRead the [[Sources/page/Scrum Guide|guide]] "
            "first. See https://example.org now!\n\n```python\nprint(1)\n```\n"
            "| a | b |\n|---|---|\n- **Day 1**: roles.\n")
    said = tts.speakable(text)
    assert "type: note" not in said and "print(1)" not in said and "|" not in said
    assert "Read the guide first." in said and "a link" in said and "Day 1: roles." in said
    parts = tts.chunks(" ".join(["This is one sentence of the plan."] * 100), size=200)
    assert all(len(p) <= 200 for p in parts) and all(p.endswith(".") for p in parts)


def test_a_chunk_is_spoken_once_kept_and_its_real_cost_recorded(vault, ledger):
    log = []
    first = tts.speak(vault, "Hello, reader.", "message", post=fake_post(log))
    again = tts.speak(vault, "Hello, reader.", "message", post=fake_post(log))
    assert first["audio"] == MP3 and not first["cached"] and again["cached"]
    assert len(log) == 1 and log[0][0].endswith("/hexgrad/Kokoro-82M")
    assert log[0][1] == {"text": "Hello, reader.", "output_format": "mp3",
                         "preset_voice": "af_bella"}
    rows = [json.loads(line) for line in ledger.read_text().splitlines()]
    # MF-019: a reservation before the call, settled once with the real cost.
    assert [r["type"] for r in rows] == ["reserve", "dispatch", "settle", "dispatch_finished"]
    assert rows[0]["id"] == rows[2]["id"] and rows[2]["outcome"] == "charged"
    assert rows[2]["cost_usd"] == pytest.approx(14 * 0.99 / 1e6)
    assert tts.spent() == pytest.approx(14 * 0.99 / 1e6)


@pytest.mark.parametrize("failure_at", [1, 4])
def test_tts_durability_uncertainty_keeps_reservation_identity_and_blocks_redispatch(
        vault, ledger, monkeypatch, failure_at):
    """A visible reservation or settlement with failed sync cannot authorize a second call."""
    calls = []
    real_fsync = tts.os.fsync
    count = 0

    def fsync(fd):
        nonlocal count
        count += 1
        if count == failure_at:
            raise OSError("injected TTS ledger sync failure")
        return real_fsync(fd)

    monkeypatch.setattr(tts.os, "fsync", fsync)

    def post(url, body, key):
        calls.append(body["text"])
        return {"audio": MP3, "inference_status": {"cost": cost_of(body["text"])}}

    with pytest.raises(tts.TtsOutcomeUncertain) as first:
        tts.speak(vault, "Durable speech identity.", post=post, request_id="plan-1:0")
    assert first.value.reservation_id
    assert len(calls) == (0 if failure_at == 1 else 1)

    with pytest.raises(tts.TtsOutcomeUncertain) as replay:
        tts.speak(vault, "Durable speech identity.", post=post, request_id="plan-1:0")
    assert replay.value.reservation_id == first.value.reservation_id
    assert len(calls) == (0 if failure_at == 1 else 1)

    # Once the existing transition can be fsynced, missing response bytes still do not
    # authorize another provider call. The caller receives a distinct typed disposition.
    if failure_at == 4:
        with pytest.raises(tts.TtsReplayUnavailable) as confirmed:
            tts.speak(vault, "Durable speech identity.", post=post, request_id="plan-1:0")
        assert confirmed.value.reservation_id == first.value.reservation_id
        assert len(calls) == 1


def test_tts_ledger_replay_reconfirms_identical_transition_and_rejects_contradiction(
        vault, ledger, monkeypatch):
    rid, _ = tts.reserve(0.01, 10, "model", "message", vault=vault, request_key="round-a")
    assert tts.settle(rid, 0.005, vault=vault) is True
    assert tts.settle(rid, 0.005, vault=vault) is False
    from resource_librarian.usage_log import ReservationTransitionConflict
    with pytest.raises(ReservationTransitionConflict) as conflict:
        tts.settle(rid, 0.006, vault=vault)
    assert conflict.value.code == "reservation_transition_conflict"


@pytest.mark.parametrize("provider_cost", [float("nan"), float("inf"), -0.01, "not-a-number"])
def test_tts_invalid_provider_cost_keeps_estimate_liability_and_blocks_same_round_replay(
        vault, ledger, provider_cost):
    calls = []

    def post(url, body, key):
        calls.append(body["text"])
        return {"audio": MP3, "inference_status": {"cost": provider_cost}}

    with pytest.raises(tts.TtsCostUnknown) as first:
        tts.speak(vault, "Invalid provider cost.", post=post, request_id="invalid-cost:0")
    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    assert [row["type"] for row in rows] == ["reserve", "dispatch", "settle", "dispatch_finished"]
    assert rows[2]["outcome"] == "unknown"
    assert rows[2]["cost_usd"] == pytest.approx(rows[0]["amount"])
    assert tts.spent() == pytest.approx(rows[0]["amount"])
    with pytest.raises(tts.TtsReplayUnavailable) as replay:
        tts.speak(vault, "Invalid provider cost.", post=post, request_id="invalid-cost:0")
    assert replay.value.reservation_id == first.value.reservation_id
    assert replay.value.effect_uncertain is False
    assert len(calls) == 1


def test_tts_request_id_is_stable_and_changed_input_cannot_create_a_second_charge(
        vault, ledger):
    calls = []

    def response(url, body, key):
        calls.append(body)
        return {"audio": MP3, "inference_status": {"cost": cost_of(body["text"])}}

    tts.speak(vault, "Changed words.", post=response)

    with pytest.raises(tts.TtsOutcomeUncertain):
        def lost_response(url, body, key):
            calls.append(body)
            raise TimeoutError("lost response after dispatch")
        tts.speak(vault, "Original words.", post=lost_response, request_id="logical-plan:0")
    assert len(calls) == 2
    import subprocess
    import sys
    from pathlib import Path

    marker = ledger.parent / "unexpected-tts-dispatch"
    child = r"""
import sys
from pathlib import Path
from resource_librarian.tts import TtsReplayUnavailable, TtsRequestConflict, speak
from resource_librarian.vault import Vault
vault = Vault(Path(sys.argv[1]))
def send(*args):
    Path(sys.argv[3]).write_text("dispatched", encoding="utf-8")
    return {"audio": "data:audio/mp3;base64,SUQz"}
try:
    speak(vault, sys.argv[2], post=send, request_id="logical-plan:0")
except TtsRequestConflict:
    print("conflict")
except TtsReplayUnavailable:
    print("unavailable")
"""
    changed = subprocess.run([sys.executable, "-B", "-c", child, str(vault.root),
                              "Changed words.", str(marker)], capture_output=True, text=True,
                             cwd=str(Path(__file__).resolve().parents[1]), timeout=20)
    assert changed.returncode == 0, changed.stderr
    assert changed.stdout.strip() == "conflict"
    assert not marker.exists()
    replay = subprocess.run([sys.executable, "-B", "-c", child, str(vault.root),
                             "Original words.", str(marker)], capture_output=True, text=True,
                            cwd=str(Path(__file__).resolve().parents[1]), timeout=20)
    assert replay.returncode == 0, replay.stderr
    assert replay.stdout.strip() == "unavailable"
    assert not marker.exists()
    assert len(calls) == 2


def test_tts_cache_only_request_id_binds_only_when_a_chargeable_attempt_starts(vault, ledger):
    """A zero-cost cache lookup does not consume the identity of a later paid operation."""
    calls = []
    request_id = "cache-only-logical-operation"

    def response(url, body, key):
        calls.append(body["text"])
        return {"audio": MP3, "inference_status": {"cost": cost_of(body["text"])}}

    tts.speak(vault, "Previously rendered words.", post=response,
              request_id="original-paid-operation")
    cached = tts.speak(vault, "Previously rendered words.", post=response,
                       request_id=request_id)
    assert cached["cached"] is True
    request_key = hashlib.sha256(f"tts|{request_id}".encode()).hexdigest()
    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    assert not any(row.get("type") == "reserve" and row.get("request_key") == request_key
                   for row in rows)

    changed = tts.speak(vault, "A new chargeable request.", post=response,
                        request_id=request_id)
    assert changed["cached"] is False
    assert calls == ["Previously rendered words.", "A new chargeable request."]
    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    keyed = [row for row in rows if row.get("type") == "reserve"
             and row.get("request_key") == request_key]
    assert len(keyed) == 1 and keyed[0]["request_fingerprint"]


def test_tts_reconciles_historical_content_scoped_request_id_without_redispatch(vault, ledger):
    import hashlib

    request_id = "legacy-plan:4"
    text = "An interrupted historical request."
    model = tts.choice(vault)["model"]
    old_content_digest = hashlib.sha256(
        f"{model}|{tts.VOICE}|{text}".encode("utf-8")).hexdigest()[:24]
    old_request_key = hashlib.sha256(
        f"tts|{request_id}|{old_content_digest}".encode("utf-8")).hexdigest()
    reservation_id, _ = tts.reserve(tts.estimate(text, model), len(text), model, "message",
                                    vault=vault, request_key=old_request_key)
    calls = []
    with pytest.raises(tts.TtsOutcomeUncertain) as replay:
        tts.speak(vault, text, post=fake_post(calls), request_id=request_id)
    assert replay.value.reservation_id == reservation_id
    assert calls == []


def test_tts_same_logical_request_rejects_changed_model_after_uncertain_dispatch(vault, ledger):
    calls = []

    def lost(url, body, key):
        calls.append(body)
        raise TimeoutError("response lost after dispatch")

    with pytest.raises(tts.TtsOutcomeUncertain):
        tts.speak(vault, "Same logical speech round.", post=lost, request_id="model-bound-round")
    vault.set_setting("services", "tts", "deepinfra:bosonai/HiggsAudioV2.5")
    with pytest.raises(tts.TtsRequestConflict):
        tts.speak(vault, "Same logical speech round.", post=fake_post(calls),
                  request_id="model-bound-round")
    assert len(calls) == 1


def test_tts_same_logical_request_rejects_changed_voice_after_uncertain_dispatch(
        vault, ledger, monkeypatch):
    calls = []
    selected_voice = ["voice-original"]
    original_request = tts.tts_request

    def request_with_selected_voice(provider, model, text):
        body, binding = original_request(provider, model, text)
        body["preset_voice"] = selected_voice[0]
        return body, binding

    def lost_response(url, body, key):
        calls.append(body)
        raise TimeoutError("response lost after dispatch")

    monkeypatch.setattr(tts, "tts_request", request_with_selected_voice)
    with pytest.raises(tts.TtsOutcomeUncertain):
        tts.speak(vault, "Same logical speech round.", post=lost_response,
                  request_id="voice-bound-round")
    selected_voice[0] = "voice-changed"
    with pytest.raises(tts.TtsRequestConflict):
        tts.speak(vault, "Same logical speech round.", post=fake_post(calls),
                  request_id="voice-bound-round")
    assert len(calls) == 1


def test_tts_corrupt_nonfinite_ledger_value_fails_closed_before_cap_arithmetic():
    with pytest.raises(tts.TtsNotSent, match="finite non-negative"):
        tts.committed([{"type": "settle", "id": "corrupt", "cost_usd": float("nan")}])


def test_tts_direct_nonfinite_settlement_is_rejected_before_ledger_append(ledger):
    rid, _ = tts.reserve(0.01, 10, "model", "message", request_key="direct-cost")
    with pytest.raises(tts.TtsNotSent, match="finite non-negative"):
        tts.settle(rid, float("inf"))
    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    assert [row["type"] for row in rows] == ["reserve"]


def cost_of(text):
    return len(text) * 0.99 / 1e6


def test_concurrent_callers_cannot_spend_past_the_cap_together(vault, ledger):
    """MF-019: both used to read the same spend, pass the check and send."""
    import threading
    first, second = "The first part to read.", "Another part to read."
    ledger.parent.mkdir(parents=True)
    ledger.write_text(json.dumps({"cost_usd": tts.CAP_USD - 1.5 * cost_of(first)}) + "\n")
    go, outcomes, log = threading.Event(), [], []

    def slow_post(url, body, key):
        log.append(body["text"])
        go.wait(2)                                  # both would be in flight at once
        return {"audio": MP3, "inference_status": {"cost": cost_of(body["text"])}}

    def speak(text):
        try:
            outcomes.append(("ok", tts.speak(vault, text, "message", post=slow_post)))
        except tts.TtsError as exc:
            outcomes.append(("refused", str(exc)))

    threads = [threading.Thread(target=speak, args=(t,)) for t in (first, second)]
    for thread in threads:
        thread.start()
    threading.Event().wait(0.5)
    go.set()
    for thread in threads:
        thread.join(5)

    assert sorted(kind for kind, _ in outcomes) == ["ok", "refused"], outcomes
    assert len(log) == 1 and tts.spent() <= tts.CAP_USD
    assert any("cap" in str(detail) for kind, detail in outcomes if kind == "refused")


def test_person_recovery_cannot_release_while_tts_provider_call_is_active(vault, ledger):
    entered, finish = threading.Event(), threading.Event()
    failures = []

    def slow_post(_url, body, _key):
        entered.set()
        assert finish.wait(5)
        return {"audio": MP3, "inference_status": {"cost": len(body["text"]) * 0.99 / 1e6}}

    def speak():
        try:
            tts.speak(vault, "Paused TTS recovery.", post=slow_post)
        except BaseException as exc:
            failures.append(exc)

    worker = threading.Thread(target=speak)
    worker.start()
    assert entered.wait(5), "fake TTS provider did not reach dispatch"
    rid = next(row["id"] for row in reversed(tts._entries()) if row.get("type") == "reserve")
    script = r"""
import sys
from resource_librarian.financial_recovery import resolve
from resource_librarian.registry import Context
from resource_librarian.vault import Vault
vault = Vault(sys.argv[1])
ctx = Context(tier="curate", vault=vault, extras={"caller":"cli", "caller_kind":"person"})
try:
    resolve(ctx, "tts", sys.argv[2], "not_sent", "Child checked during active provider request.")
except Exception as exc:
    if "active" not in str(exc): raise
    print("active")
else:
    print("incorrectly resolved")
"""
    child = subprocess.run([sys.executable, "-B", "-c", script, str(vault.root), rid],
                           capture_output=True, text=True,
                           cwd=str(Path(__file__).resolve().parents[1]), timeout=15)
    assert child.returncode == 0, child.stderr
    assert child.stdout.strip() == "active"
    finish.set()
    worker.join(5)
    assert not worker.is_alive() and not failures
    terminal = next(row for row in reversed(tts._entries())
                    if row.get("id") == rid and row.get("type") == "settle")
    assert terminal["outcome"] == "charged"
    assert tts.spent(vault=vault) == pytest.approx(terminal["cost_usd"])


def test_tts_changed_input_in_active_request_is_blocked_before_second_dispatch_claim(
        vault, ledger, monkeypatch):
    entered, finish = threading.Event(), threading.Event()
    provider_calls, claims, failures = [], [], []
    real_mark = tts.mark_dispatched

    def record_claim(rid, *, vault=None):
        claims.append(rid)
        return real_mark(rid, vault=vault)

    monkeypatch.setattr(tts, "mark_dispatched", record_claim)

    def slow_post(_url, body, _key):
        provider_calls.append(body["text"])
        entered.set()
        assert finish.wait(20)
        return {"audio": MP3, "inference_status": {"cost": cost_of(body["text"])}}

    def owner():
        try:
            tts.speak(vault, "One active logical speech round.", post=slow_post,
                      request_id="active-logical-speech-round")
        except BaseException as exc:
            failures.append(exc)

    worker = threading.Thread(target=owner)
    worker.start()
    assert entered.wait(5)
    rid = next(row["id"] for row in reversed(tts._entries()) if row.get("type") == "reserve")
    before = list(tts._entries())

    with pytest.raises(tts.TtsRequestConflict) as replay:
        tts.speak(vault, "Changed input in one active logical speech round.",
                  post=lambda *_args: provider_calls.append("duplicate"),
                  request_id="active-logical-speech-round")
    assert replay.value.reservation_id == rid
    assert claims == [rid]
    assert provider_calls == ["One active logical speech round."]
    assert tts._entries() == before

    finish.set()
    worker.join(5)
    assert not worker.is_alive() and failures == []
    rows = [row for row in tts._entries() if row.get("id") == rid]
    assert [row["type"] for row in rows] == ["reserve", "dispatch", "settle", "dispatch_finished"]


@pytest.mark.parametrize("failure_point", ["ledger_read", "ledger_lock", "claim_after_write",
                                            "local_owner"])
def test_tts_fresh_claim_acquisition_failures_close_only_the_current_attempt(
        vault, ledger, monkeypatch, failure_point):
    import contextlib
    from resource_librarian import operation_liveness, usage_log

    real_reserve = tts.reserve
    unrelated_rid, _ = real_reserve(0.02, 20, "model", "message", vault=vault)
    assert tts.mark_dispatched(unrelated_rid, vault=vault) is True
    target_rids = []
    armed = False

    def reserve_then_arm(*args, **kwargs):
        nonlocal armed
        result = real_reserve(*args, **kwargs)
        target_rids.append(result[0])
        armed = True
        return result

    monkeypatch.setattr(tts, "reserve", reserve_then_arm)
    faulted = False

    if failure_point == "ledger_read":
        real = tts._entries

        def fail_mark_read():
            nonlocal faulted
            if armed and not faulted:
                faulted = True
                raise OSError("injected TTS mark history read failure")
            return real()

        monkeypatch.setattr(tts, "_entries", fail_mark_read)
    elif failure_point == "ledger_lock":
        real = tts._ledger

        @contextlib.contextmanager
        def fail_mark_lock():
            nonlocal faulted
            if armed and not faulted:
                faulted = True
                raise OSError("injected TTS mark ownership lock failure")
            with real():
                yield

        monkeypatch.setattr(tts, "_ledger", fail_mark_lock)
    elif failure_point == "claim_after_write":
        real = tts._append

        def append_then_fail(entry):
            nonlocal faulted
            result = real(entry)
            if armed and entry.get("type") == "dispatch" and not faulted:
                faulted = True
                raise OSError("injected TTS visible dispatch claim failure")
            return result

        monkeypatch.setattr(tts, "_append", append_then_fail)
    else:
        real = operation_liveness.remember_started

        def fail_local_start(*args, **kwargs):
            nonlocal faulted
            if armed and not faulted:
                faulted = True
                raise OSError("injected TTS local dispatch-owner bookkeeping failure")
            return real(*args, **kwargs)

        monkeypatch.setattr(operation_liveness, "remember_started", fail_local_start)

    provider_calls = []
    with pytest.raises((OSError, tts.TtsError)):
        tts.speak(vault, "A fresh owner fails before entering the provider.",
                  post=lambda *_args: provider_calls.append(1),
                  request_id=f"acquisition-fault-{failure_point}")

    assert faulted and provider_calls == []
    rows = tts._entries()
    rid = target_rids[0]
    own = [row for row in rows if row.get("id") == rid]
    assert sum(row.get("type") == "release" for row in own) == 1
    if failure_point in {"claim_after_write", "local_owner"}:
        assert [row["type"] for row in own] == ["reserve", "dispatch", "release", "dispatch_finished"]
    else:
        assert [row["type"] for row in own] == ["reserve", "release"]
    from resource_librarian.operation_liveness import dispatch_is_active
    other = [row for row in rows if row.get("id") == unrelated_rid]
    assert [row["type"] for row in other] == ["reserve", "dispatch"]
    assert dispatch_is_active(other, "tts:" + usage_log.vault_spend_key(vault), unrelated_rid) is True
    tts.settle(unrelated_rid, 0.0, outcome="unknown", vault=vault)
    tts.mark_dispatch_finished(unrelated_rid, vault=vault)


def test_person_recovery_cannot_release_after_tts_return_before_settlement(
        vault, ledger, monkeypatch):
    from resource_librarian.financial_recovery import list_recoveries, resolve
    from resource_librarian.usage_log import ReservationTransitionConflict
    from resource_librarian.registry import Context

    provider_returned, allow_settlement = threading.Event(), threading.Event()
    calls, failures = [], []
    real_settle = tts.settle

    def paused_settlement(rid, cost, outcome="charged", *, vault=None):
        provider_returned.set()
        assert allow_settlement.wait(5), "TTS settlement barrier was not released"
        return real_settle(rid, cost, outcome=outcome, vault=vault)

    def post(url, body, key):
        calls.append(body["text"])
        return {"audio": MP3, "inference_status": {"cost": cost_of(body["text"])}}

    monkeypatch.setattr(tts, "settle", paused_settlement)
    person = Context(tier="curate", vault=vault,
                     extras={"caller": "cli", "caller_kind": "person",
                             "authenticated_principal": "test-person"})

    def speak():
        try:
            tts.speak(vault, "Returned but not settled.", post=post,
                      request_id="return-settle-gap")
        except BaseException as exc:
            failures.append(exc)

    worker = threading.Thread(target=speak)
    worker.start()
    assert provider_returned.wait(5), "TTS did not reach financial settlement"
    rid = next(row["id"] for row in reversed(tts._entries()) if row.get("type") == "reserve")
    row = next(row for row in list_recoveries(person)["reservations"]
               if row["owner"] == "tts" and row["reservation_id"] == rid)
    assert row["operation_active"] is True and row["state"] == "active"
    try:
        with pytest.raises(ReservationTransitionConflict, match="active"):
            resolve(person, "tts", rid, "not_sent", "Provider returned before settlement.")
        from resource_librarian.usage_log import DispatchAlreadyClaimed
        with pytest.raises(DispatchAlreadyClaimed):
            tts.mark_dispatched(rid, vault=vault)
        assert calls == ["Returned but not settled."]
    finally:
        allow_settlement.set()
        worker.join(5)
    assert not worker.is_alive() and failures == []
    final = next(item for item in list_recoveries(person)["reservations"]
                 if item["owner"] == "tts" and item["reservation_id"] == rid)
    assert final["state"] == "charged" and final["operation_active"] is False
    terminal = next(row for row in reversed(tts._entries())
                    if row.get("id") == rid and row.get("type") == "settle")
    assert tts.spent(vault=vault) == pytest.approx(terminal["cost_usd"])


def test_tts_duplicate_dispatch_confirmation_failure_keeps_original_owner(vault, ledger, monkeypatch):
    from resource_librarian import usage_log
    from resource_librarian.operation_liveness import dispatch_is_active

    rid, _ = tts.reserve(0.02, 80, "hexgrad/Kokoro-82M", "message", vault=vault)
    assert tts.mark_dispatched(rid, vault=vault) is True
    monkeypatch.setattr(tts, "reserve", lambda *_args, **_kwargs: (rid, 0.02))
    real_fsync = tts.os.fsync
    failed = False
    provider_calls = []

    def fail_once(fd):
        nonlocal failed
        if not failed:
            failed = True
            raise OSError("injected duplicate TTS dispatch confirmation failure")
        return real_fsync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(tts.os, "fsync", fail_once)
        with pytest.raises(tts.TtsOutcomeUncertain) as uncertain:
            tts.speak(vault, "A duplicate active speech attempt.",
                      post=lambda *_args: provider_calls.append(1),
                      request_id="duplicate-active-speech")

    assert uncertain.value.transition == "dispatch"
    assert getattr(uncertain.value, "dispatch_claim_acquired", None) is False
    assert usage_log.dispatch_claim_not_acquired(uncertain.value) is True
    rows = [row for row in tts._entries() if row.get("id") == rid]
    assert [row["type"] for row in rows] == ["reserve", "dispatch"]
    assert provider_calls == []
    scope = "tts:" + usage_log.vault_spend_key(vault)
    assert dispatch_is_active(rows, scope, rid) is True

    tts.settle(rid, 0.01, vault=vault)
    tts.mark_dispatch_finished(rid, vault=vault)


def test_another_cores_open_reservation_and_lock_hold_across_processes(vault, ledger):
    import os
    import subprocess
    import sys
    import time
    from pathlib import Path
    src = Path(__file__).resolve().parents[1] / "src"
    child = subprocess.Popen(
        [sys.executable, "-c",
         "import time\n"
         "from resource_librarian import tts\n"
         "from resource_librarian.coordination import exclusive_file_lock\n"
         f"tts.reserve({tts.CAP_USD - 0.000001}, 10, 'm', 'message')\n"
         "with exclusive_file_lock(tts.ledger_path().with_suffix('.lock')):\n"
         "    print('locked', flush=True)\n"
         "    time.sleep(1.5)\n"],
        stdout=subprocess.PIPE, text=True,
        env={**os.environ, "PYTHONPATH": str(src)})
    try:
        assert child.stdout.readline().strip() == "locked"
        started = time.monotonic()
        with pytest.raises(tts.TtsError, match="cap"):
            tts.reserve(cost_of("Hello."), 6, "m", "message")
        waited = time.monotonic() - started
    finally:
        child.wait(10)
    assert waited >= 0.8                      # it queued behind the other process's lock
    assert child.returncode == 0


def test_an_unknown_outcome_keeps_its_reservation_a_refusal_releases_it(vault, ledger):
    text = "A sentence to read."

    def timed_out(url, body, key):
        raise tts.TtsError("the speech model is not reachable: timed out")

    def refused(url, body, key):
        raise tts.TtsNotSent("HTTP 400: bad request")

    with pytest.raises(tts.TtsOutcomeUncertain):
        tts.speak(vault, text, "message", post=timed_out)
    assert tts.spent() == pytest.approx(cost_of(text))          # it may have been charged

    with pytest.raises(tts.TtsNotSent, match="HTTP 400"):
        tts.speak(vault, "Something else to read.", "message", post=refused)
    assert tts.spent() == pytest.approx(cost_of(text))          # released: nothing owed
    refused_rows = [json.loads(line) for line in ledger.read_text().splitlines()
                    if json.loads(line).get("type") in {"reserve", "dispatch", "release", "dispatch_finished"}]
    released = refused_rows[-4:]
    assert [row["type"] for row in released] == ["reserve", "dispatch", "release", "dispatch_finished"]
    assert released[1]["id"] == released[2]["id"] == released[3]["id"]
    from resource_librarian.financial_recovery import list_recoveries
    from resource_librarian.registry import Context
    from resource_librarian.vault import Vault
    restarted = Vault(vault.root)
    person = Context(tier="curate", vault=restarted,
                     extras={"caller": "cli", "caller_kind": "person",
                             "authenticated_principal": "test-person"})
    released_state = next(row for row in list_recoveries(person)["reservations"]
                          if row["owner"] == "tts" and row["reservation_id"] == released[1]["id"])
    assert released_state["operation_active"] is False and released_state["state"] == "not_sent"
    assert tts.spent(vault=restarted) == pytest.approx(cost_of(text))

    out = tts.speak(vault, text, "message", post=fake_post([]))  # asked again: a new charge
    assert not out["cached"]
    assert tts.spent() == pytest.approx(2 * cost_of(text))
    outcomes = [json.loads(line).get("outcome") for line in ledger.read_text().splitlines()]
    assert outcomes.count("unknown") == 1 and outcomes.count("charged") == 1


def test_a_result_that_arrives_after_the_route_changed_is_still_owed(vault, ledger,
                                                                      monkeypatch):
    from resource_librarian import service_routes

    def late(vault_, route, call):
        call()
        raise service_routes.ServiceRouteError("tts assignment changed; restart the operation")

    monkeypatch.setattr(service_routes, "run", late)
    log = []
    with pytest.raises(tts.TtsOutcomeUncertain):
        tts.speak(vault, "Late words.", "message", post=fake_post(log))
    assert len(log) == 1 and tts.spent() == pytest.approx(cost_of("Late words."))


def test_a_reservation_settles_once_and_a_replay_is_sent_once(vault, ledger):
    import threading
    from resource_librarian.usage_log import ReservationTransitionConflict
    rid, _ = tts.reserve(0.01, 5, "m", "message")
    assert tts.settle(rid, 0.004) is True
    with pytest.raises(ReservationTransitionConflict):
        tts.release(rid, "late")
    with pytest.raises(ReservationTransitionConflict):
        tts.settle(rid, 0.5)
    assert tts.spent() == pytest.approx(0.004)

    log, gate = [], threading.Event()

    def slow(url, body, key):
        log.append(body["text"])
        gate.wait(2)
        return {"audio": MP3, "inference_status": {"cost": cost_of(body["text"])}}

    results = []
    threads = [threading.Thread(target=lambda: results.append(
        tts.speak(vault, "Read me twice.", "message", post=slow))) for _ in range(2)]
    for thread in threads:
        thread.start()
    threading.Event().wait(0.3)
    gate.set()
    for thread in threads:
        thread.join(5)
    assert len(log) == 1 and sorted(r["cached"] for r in results) == [False, True]


def test_the_cap_refuses_before_anything_is_sent(vault, ledger):
    ledger.parent.mkdir(parents=True)
    ledger.write_text(json.dumps({"cost_usd": tts.CAP_USD - 0.000001}) + "\n")
    log = []
    with pytest.raises(tts.TtsError, match="cap"):
        tts.speak(vault, "One more sentence to read.", "message", post=fake_post(log))
    assert log == []


def test_a_model_with_no_known_price_is_refused(vault, ledger):
    vault.set_setting("services", "tts", "deepinfra:someone/unpriced-tts")
    with pytest.raises(tts.TtsError, match="no price"):
        tts.speak(vault, "Hello.", "message", post=fake_post([]))


def test_both_modes_through_the_app(served, ledger, monkeypatch):
    app, client, _ = served
    log = []
    monkeypatch.setattr(tts, "_post", fake_post(log))
    request_ids = []
    real_speak = tts.speak

    def observe_request_id(*args, **kwargs):
        request_ids.append(kwargs.get("request_id", ""))
        return real_speak(*args, **kwargs)

    monkeypatch.setattr(tts, "speak", observe_request_id)
    # mode A: a reply
    plan = client.post("/api/tts/plan", {"text": "First sentence. Second sentence."})[1]
    assert plan["mode"] == "message" and plan["count"] == 1 and plan["cap_usd"] == 2.0
    repeated_plan = client.post("/api/tts/plan", {"text": "First sentence. Second sentence."})[1]
    assert repeated_plan["plan"] != plan["plan"]
    chunk = client.post("/api/tts/chunk", {"plan": plan["plan"], "index": 0})[1]
    assert chunk["audio"] == MP3 and chunk["count"] == 1
    replay = client.post("/api/tts/chunk", {"plan": plan["plan"], "index": 0})[1]
    assert replay["audio"] == MP3 and request_ids[0] == request_ids[1]
    fresh_round = client.post("/api/tts/chunk", {"plan": repeated_plan["plan"], "index": 0})[1]
    assert fresh_round["audio"] == MP3 and request_ids[2] != request_ids[0]
    assert len(log) == 1
    # mode B: the open document
    write_note(app.vault.root, "Notes/Plan.md", "type: note",
               "# Plan\n\n" + " ".join(["Day one is for reading the guide."] * 60))
    plan = client.post("/api/tts/plan", {"path": "Notes/Plan.md"})[1]
    assert plan["mode"] == "document" and plan["count"] > 1
    assert log[-1][1]["text"] == "First sentence. Second sentence."     # nothing more yet
    client.post("/api/tts/chunk", {"plan": plan["plan"], "index": 1})
    assert len(log) == 2                                                # one chunk, on demand
    assert client.post("/api/tts/chunk", {"plan": "gone", "index": 0})[0] == 404


def test_app_tts_retry_preserves_typed_uncertainty_and_does_not_redispatch(
        served, ledger, monkeypatch):
    _, client, _ = served
    log = []
    monkeypatch.setattr(tts, "_post", fake_post(log))
    plan = client.post("/api/tts/plan", {"text": "One stable paid round."})[1]
    real_fsync = tts.os.fsync
    count = 0

    def fail_settlement_once(fd):
        nonlocal count
        count += 1
        if count == 4:
            raise OSError("injected settlement sync loss")
        return real_fsync(fd)

    monkeypatch.setattr(tts.os, "fsync", fail_settlement_once)
    status, first = client.post("/api/tts/chunk", {"plan": plan["plan"], "index": 0})
    assert status == 409 and first["error"] == "tts_outcome_uncertain"
    assert first["effect_uncertain"] is True and first["retryable"] is False
    status, replay = client.post("/api/tts/chunk", {"plan": plan["plan"], "index": 0})
    assert status == 409 and replay["error"] == "tts_replay_result_unavailable"
    assert replay["effect_uncertain"] is False
    assert replay["reservation_id"] == first["reservation_id"]
    assert len(log) == 1


def test_slot_five_keeps_to_priced_deepinfra_models(served):
    app, client, _ = served
    slots = {s["slot"]: s for s in client.get("/api/services")[1]["slots"]}
    assert slots["tts"]["built"] and slots["tts"]["model"] == "hexgrad/Kokoro-82M"
    assert client.post("/api/services", {"slot": "tts", "provider": "openai",
                                         "model": "tts-1"})[0] == 400
    out = client.post("/api/services", {"slot": "tts", "provider": "deepinfra",
                                        "model": "ResembleAI/chatterbox-turbo"})[1]
    assert {s["slot"]: s for s in out["slots"]}["tts"]["model"] == "ResembleAI/chatterbox-turbo"


def test_a_busy_model_is_retried_then_said_plainly(monkeypatch):
    """DeepInfra's 'HTTP 429: Model busy, retry later'."""
    import io
    import urllib.error
    calls, pauses = [], []

    def busy_then(ok_after):
        def urlopen(request, timeout):
            calls.append(1)
            if len(calls) <= ok_after:
                raise urllib.error.HTTPError(request.full_url, 429, "busy", {},
                                             io.BytesIO(b'{"detail":"Model busy, retry later"}'))
            return io.BytesIO(b'{"audio": "data:audio/mp3;base64,AA=="}')
        return urlopen
    monkeypatch.setattr(tts.urllib.request, "urlopen", busy_then(2))
    assert tts._post("https://example.invalid/u", {}, "k", sleep=pauses.append)["audio"].startswith("data:audio")
    assert pauses == [2.0, 5.0]
    calls.clear()
    pauses.clear()
    monkeypatch.setattr(tts.urllib.request, "urlopen", busy_then(99))
    with pytest.raises(tts.TtsError, match="busy at DeepInfra"):
        tts._post("https://example.invalid/u", {}, "k", sleep=pauses.append)
    assert len(calls) == 4 and pauses == list(tts.BUSY_RETRIES)


def test_each_model_is_sent_its_own_field_and_raw_pcm_becomes_wav(vault, ledger, monkeypatch):
    """2026-10-03: Qwen3-TTS answered 422 'input: Field required', and HiggsAudio returns raw
    PCM a browser cannot play."""
    # Payload/decoding behavior must not start failing merely because the
    # separate, correctly fail-closed price evidence expires. Pricing freshness
    # has its own contract tests; this call never reaches a provider.
    monkeypatch.setattr(tts, "estimate", lambda text, model: 0.0)
    import struct
    pcm = struct.pack("<4h", 0, 1000, -1000, 0)
    sent = []

    def higgs(url, body, key):
        sent.append(dict(body))
        return {"audio": "data:audio/pcm;rate=24000;base64," + base64.b64encode(pcm).decode()}
    vault.set_setting("services", "tts", "deepinfra:bosonai/HiggsAudioV2.5")
    out = tts.speak(vault, "Hello.", "message", post=higgs)
    assert sent[0]["input"] == "Hello." and "text" not in sent[0]
    head, _, data = out["audio"].partition(",")
    raw = base64.b64decode(data)
    assert head == "data:audio/wav;base64" and raw[:4] == b"RIFF" and raw.endswith(pcm)
    assert struct.unpack("<I", raw[24:28])[0] == 24000
    assert tts.speak(vault, "Hello.", "message", post=higgs)["cached"]      # kept as .wav


def test_a_model_that_rejects_its_reviewed_field_is_not_retried_with_a_guess(vault, ledger,
                                                                            monkeypatch):
    # Isolate the reviewed request-field behavior from time-varying price
    # evidence. Production still refuses stale pricing before a paid call.
    monkeypatch.setattr(tts, "estimate", lambda text, model: 0.0)
    calls = []

    def wants_input(url, body, key):
        calls.append(dict(body))
        if "input" not in body:
            raise tts.TtsError('HTTP 422: {"detail":[{"type":"missing","loc":["input"]}]}')
        return {"audio": "data:audio/wav;base64," + base64.b64encode(b"RIFFxxxx").decode()}
    vault.set_setting("services", "tts", "deepinfra:ResembleAI/chatterbox-turbo")
    with pytest.raises(tts.TtsOutcomeUncertain):
        tts.speak(vault, "Hi there.", "message", post=wants_input)
    assert [sorted(c) for c in calls] == [["output_format", "text"]]


def test_slot_five_excludes_deprecated_voice_required_and_short_turn_models():
    for excluded in (
        "Audio8/Audio8-TTS-Preview-0.6b",
        "XiaomiMiMo/MiMo-V2.5-tts-voiceclone",
        "XiaomiMiMo/MiMo-V2.5-tts-voicedesign",
        "Qwen/Qwen3-TTS-VoiceDesign",
        "sesame/csm-1b",
        "canopylabs/orpheus-3b-0.1-ft",
        "XiaomiMiMo/MiMo-V2.5-tts",
    ):
        assert excluded not in tts.PRICES, f"{excluded} must not appear in Slot 5 tts.PRICES"
    for included in (
        "hexgrad/Kokoro-82M",
        "ResembleAI/chatterbox-turbo",
        "ResembleAI/chatterbox-multilingual",
        "Qwen/Qwen3-TTS",
        "bosonai/HiggsAudioV2.5",
        "inworld-ai/realtime-tts-2",
    ):
        assert included in tts.PRICES, f"{included} should remain selectable in Slot 5 tts.PRICES"


def test_tts_release_sync_uncertainty_keeps_one_closed_dispatch(vault, ledger, monkeypatch):
    from resource_librarian.financial_recovery import list_recoveries
    from resource_librarian.registry import Context
    from resource_librarian.vault import Vault

    real_fsync = tts.os.fsync
    syncs = 0
    calls = []

    def fail_visible_release_sync(fd):
        nonlocal syncs
        syncs += 1
        real_fsync(fd)
        if syncs == 3:  # reserve, dispatch, release
            raise OSError("release sync failed after write")

    monkeypatch.setattr(tts.os, "fsync", fail_visible_release_sync)

    def not_sent(*_args):
        calls.append(1)
        raise tts.TtsNotSent("fake terminal transport confirms no charge")

    with pytest.raises(tts.TtsOutcomeUncertain):
        tts.speak(vault, "Release sync case.", post=not_sent, request_id="release-sync-round")
    assert calls == [1]
    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    lifecycle = rows[-4:]
    assert [row["type"] for row in lifecycle] == ["reserve", "dispatch", "release", "dispatch_finished"]
    assert len({row["id"] for row in lifecycle}) == 1

    restarted = Vault(vault.root)
    person = Context(tier="curate", vault=restarted,
                     extras={"caller": "cli", "caller_kind": "person",
                             "authenticated_principal": "test-person"})
    recovery = next(row for row in list_recoveries(person)["reservations"]
                    if row["owner"] == "tts" and row["reservation_id"] == lifecycle[0]["id"])
    assert recovery["operation_active"] is False and recovery["state"] == "not_sent"
    monkeypatch.setattr(tts.os, "fsync", real_fsync)
    assert tts.spent(vault=restarted) == 0.0


def test_dispatch_marker_sync_failure_does_not_reach_tts_provider(vault, ledger, monkeypatch):
    real_fsync = tts.os.fsync
    syncs = 0
    calls = []

    def fail_dispatch_sync(fd):
        nonlocal syncs
        syncs += 1
        real_fsync(fd)
        if syncs == 2:
            raise OSError("dispatch marker sync failed after write")

    monkeypatch.setattr(tts.os, "fsync", fail_dispatch_sync)

    def post(*_args):
        calls.append(1)
        return {"audio": MP3}

    with pytest.raises(tts.TtsOutcomeUncertain):
        tts.speak(vault, "Dispatch sync case.", post=post, request_id="dispatch-sync-round")
    assert calls == []
