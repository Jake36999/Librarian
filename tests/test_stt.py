"""Slot 7: speech-to-text is a typed DeepInfra multipart service, never chat."""
from __future__ import annotations

import io
import json
import threading
import urllib.request
import wave

import pytest

from resource_librarian import stt
from resource_librarian.vault import Vault

from test_app import served  # noqa: F401  (fixture)


def _reply(text: str = "Hello from the recording."):
    class Reply:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, *args):
            return json.dumps({
                "text": text,
                "language": "en",
                "duration": 0.5,
                "request_id": "req-stt",
                "segments": [{"id": 0, "start": 0, "end": 0.5, "text": text}],
                "words": [{"start": 0, "end": 0.5, "text": "Hello"}],
                "inference_status": {"runtime_ms": 12, "cost": 0.00001},
            }).encode()
    return Reply()


def test_transcription_uses_the_documented_native_multipart_audio_contract(vault, monkeypatch):
    vault.set_setting("services", "stt", "deepinfra:Qwen/Qwen3-ASR-0.6B")
    monkeypatch.setenv("DEEPINFRA_API_KEY", "test-key")
    sent: dict[str, object] = {}

    def fake_urlopen(request, timeout=0):
        sent["url"] = request.full_url
        sent["auth"] = request.get_header("Authorization")
        sent["content_type"] = request.get_header("Content-type")
        sent["body"] = request.data
        sent["timeout"] = timeout
        return _reply()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    audio = b"RIFF\x04\x00\x00\x00WAVE"
    out = stt.transcribe(vault, audio, filename='recording".wav', content_type="audio/wav")

    assert sent["url"] == "https://api.deepinfra.com/v1/inference/Qwen/Qwen3-ASR-0.6B"
    assert sent["auth"] == "Bearer test-key"
    assert str(sent["content_type"]).startswith("multipart/form-data; boundary=----LibrarianSTT")
    body = sent["body"]
    assert isinstance(body, bytes)
    assert b'name="audio"; filename="recording.wav"' in body
    assert b"Content-Type: audio/wav" in body and audio in body
    assert out == {
        "text": "Hello from the recording.",
        "segments": [{"text": "Hello from the recording.", "start": 0.0, "end": 0.5, "id": 0}],
        "words": [{"text": "Hello", "start": 0.0, "end": 0.5}],
        "language": "en",
        "request_id": "req-stt",
        "duration": 0.5,
        "cost_usd": 0.00001,
        "runtime_ms": 12.0,
        "model": "deepinfra:Qwen/Qwen3-ASR-0.6B",
        "adapter": "deepinfra_inference_stt_v1",
        "expectation_id": "deepinfra-qwen3-asr",
    }


def test_post_response_budget_uncertainty_propagates_without_replaying_stt(vault, monkeypatch):
    from resource_librarian import usage_log

    vault.set_setting("services", "stt", "deepinfra:Qwen/Qwen3-ASR-0.6B")
    vault.set_setting("budget", "ceiling_usd", 0.50)
    monkeypatch.setenv("DEEPINFRA_API_KEY", "test-key")
    calls = []
    reservations = []
    real_reserve = usage_log.reserve_budget
    real_settle = usage_log.settle_budget

    def reserve(*args, **kwargs):
        result = real_reserve(*args, **kwargs)
        reservations.append(result["id"])
        return result

    def settle_then_report_uncertain(vault_arg, rid, **kwargs):
        real_settle(vault_arg, rid, **kwargs)
        raise usage_log.ReservationDurabilityUncertain(rid, "settle")

    def terminal(*args):
        calls.append(args)
        return json.loads(_reply().read())

    monkeypatch.setattr(usage_log, "reserve_budget", reserve)
    monkeypatch.setattr(usage_log, "settle_budget", settle_then_report_uncertain)
    with pytest.raises(usage_log.ReservationDurabilityUncertain) as uncertain:
        stt.transcribe(vault, b"RIFF", post=terminal)

    assert len(calls) == 1
    assert len(reservations) == 1 and uncertain.value.reservation_id == reservations[0]
    rows = usage_log._read_reservation_entries(vault)
    assert [row["type"] for row in rows if row.get("id") == reservations[0]] == [
        "reserve", "dispatch", "settle", "dispatch_finished"]
    assert usage_log.committed_usd(vault) == pytest.approx(0.00001)


def test_known_stt_charge_survives_missing_optional_receipt_and_restart(vault, monkeypatch):
    from resource_librarian import usage_log

    cost = 0.0005
    vault.set_setting("services", "stt", "deepinfra:Qwen/Qwen3-ASR-0.6B")
    vault.set_setting("budget", "ceiling_usd", 0.01)
    monkeypatch.setenv("DEEPINFRA_API_KEY", "test-key")

    real_usage_log = usage_log.UsageLog

    class BrokenReceiptStore(real_usage_log):
        def today_path(self):
            raise OSError("simulated optional usage receipt write failure")

    reserve = usage_log.reserve_budget
    with monkeypatch.context() as failing_receipt:
        failing_receipt.setattr(usage_log, "UsageLog", BrokenReceiptStore)
        output = stt.transcribe(
            vault, b"RIFF\x04\x00\x00\x00WAVE",
            post=lambda *_args: {"text": "paid result", "request_id": "stt-paid-1",
                                 "inference_status": {"cost": cost}},
        )
    assert output["text"] == "paid result"

    rows = usage_log._read_reservation_entries(vault)
    reservation = next(row for row in rows if row.get("type") == "reserve")
    settlement = next(row for row in rows if row.get("id") == reservation["id"]
                      and row.get("type") == "settle")
    assert settlement["accounted_actual"] is True
    assert settlement["actual_usd"] == pytest.approx(cost)

    restarted = Vault(vault.root)
    assert usage_log.committed_usd(restarted) == pytest.approx(cost)
    restarted.set_setting("budget", "ceiling_usd", cost)
    with pytest.raises(usage_log.BudgetCeilingError):
        reserve(restarted, estimate_usd=0.000001, role="stt", task="transcribe")

    usage_log.record_call(restarted, role="stt", task="transcribe", model="test-model",
                          usd=cost, request_id="stt-paid-1", reservation=reservation,
                          cost_unit="audio_seconds")
    assert usage_log.committed_usd(Vault(vault.root)) == pytest.approx(cost)


def test_lost_stt_response_retains_typed_nonretryable_effect_uncertainty(vault, monkeypatch):
    from resource_librarian import usage_log

    vault.set_setting("services", "stt", "deepinfra:Qwen/Qwen3-ASR-0.6B")
    vault.set_setting("budget", "ceiling_usd", 0.50)
    monkeypatch.setenv("DEEPINFRA_API_KEY", "test-key")
    sent = []

    def lose_response(*args):
        sent.append(args)
        raise stt.SttError("connection closed after dispatch")

    with pytest.raises(stt.SttOutcomeUncertain) as uncertain:
        stt.transcribe(vault, b"RIFF", post=lose_response)

    exc = uncertain.value
    assert len(sent) == 1
    assert exc.reservation_id
    assert exc.transition == "dispatch"
    assert exc.effect_uncertain is True
    assert exc.retryable is False
    rows = [row for row in usage_log._read_reservation_entries(vault)
            if row.get("id") == exc.reservation_id]
    assert [row["type"] for row in rows] == ["reserve", "dispatch", "settle", "dispatch_finished"]
    assert rows[-2]["outcome"] == "unknown"
    assert rows[-2]["liability_usd"] == pytest.approx(rows[0]["amount"])


@pytest.mark.parametrize("failure_kind", ["incomplete_read", "reset", "interpretation"])
def test_unexpected_stt_provider_exits_are_typed_and_recoverable(vault, monkeypatch, failure_kind):
    import http.client
    from resource_librarian import usage_log

    vault.set_setting("services", "stt", "deepinfra:Qwen/Qwen3-ASR-0.6B")
    vault.set_setting("budget", "ceiling_usd", 0.50)
    monkeypatch.setenv("DEEPINFRA_API_KEY", "offline-test-key")
    calls = []

    def fail_after_dispatch(*_args):
        calls.append(1)
        if failure_kind == "incomplete_read":
            raise http.client.IncompleteRead(b"partial", 10)
        if failure_kind == "reset":
            raise ConnectionResetError("fake STT transport reset after dispatch")
        raise RuntimeError("fake STT response interpretation failure")

    with pytest.raises(stt.SttOutcomeUncertain) as uncertain:
        stt.transcribe(vault, b"RIFF", post=fail_after_dispatch)
    assert len(calls) == 1 and uncertain.value.retryable is False
    rows = [row for row in usage_log._read_reservation_entries(vault)
            if row.get("id") == uncertain.value.reservation_id]
    assert [row["type"] for row in rows] == ["reserve", "dispatch", "settle", "dispatch_finished"]
    assert rows[-2]["outcome"] == "unknown"
    assert rows[-2]["liability_usd"] == pytest.approx(rows[0]["amount"])


def test_stt_cancellation_after_dispatch_keeps_cancellation_primary_and_liability(vault, monkeypatch):
    from resource_librarian import usage_log

    class StopRequest(BaseException):
        pass

    stop = StopRequest("fake cancellation after provider entry")
    vault.set_setting("services", "stt", "deepinfra:Qwen/Qwen3-ASR-0.6B")
    vault.set_setting("budget", "ceiling_usd", 0.50)
    monkeypatch.setenv("DEEPINFRA_API_KEY", "offline-test-key")
    calls = []

    def cancel_after_dispatch(*_args):
        calls.append(1)
        raise stop

    with pytest.raises(StopRequest) as caught:
        stt.transcribe(vault, b"RIFF", post=cancel_after_dispatch)
    assert caught.value is stop and calls == [1]
    rows = [row for row in usage_log._read_reservation_entries(vault)
            if row.get("type") in {"reserve", "dispatch", "settle", "dispatch_finished"}]
    rid = next(row["id"] for row in rows if row["type"] == "reserve")
    rows = [row for row in rows if row.get("id") == rid]
    assert [row["type"] for row in rows] == ["reserve", "dispatch", "settle", "dispatch_finished"]
    assert rows[-2]["outcome"] == "unknown"
    assert rows[-2]["liability_usd"] == pytest.approx(rows[0]["amount"])


def test_stt_person_recovery_waits_for_the_actual_transport_lifetime(vault, monkeypatch):
    from resource_librarian import usage_log
    from resource_librarian.financial_recovery import list_recoveries, resolve
    from resource_librarian.registry import Context

    vault.set_setting("services", "stt", "deepinfra:Qwen/Qwen3-ASR-0.6B")
    vault.set_setting("budget", "ceiling_usd", 0.50)
    monkeypatch.setenv("DEEPINFRA_API_KEY", "offline-test-key")
    entered, finish = threading.Event(), threading.Event()
    calls, errors = [], []

    def terminal(*_args):
        calls.append(1)
        entered.set()
        assert finish.wait(5)
        return json.loads(_reply().read())

    def run():
        try:
            stt.transcribe(vault, b"RIFF", post=terminal)
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=run)
    worker.start()
    assert entered.wait(5)
    rid = next(row["id"] for row in reversed(usage_log._read_reservation_entries(vault))
               if row.get("type") == "reserve")
    person = Context(tier="curate", vault=vault,
                     extras={"caller": "cli", "caller_kind": "person",
                             "authenticated_principal": "test-person"})
    active = next(row for row in list_recoveries(person)["reservations"]
                  if row["owner"] == "core" and row["reservation_id"] == rid)
    assert active["operation_active"] is True and active["state"] == "active"
    with pytest.raises(usage_log.ReservationTransitionConflict, match="active"):
        resolve(person, "core", rid, "not_sent", "The paused fake request has no response yet.")

    finish.set()
    worker.join(5)
    assert not worker.is_alive() and not errors and calls == [1]
    completed = next(row for row in list_recoveries(person)["reservations"]
                     if row["owner"] == "core" and row["reservation_id"] == rid)
    assert completed["operation_active"] is False and completed["state"] == "charged"


@pytest.mark.parametrize("fail_duplicate_confirmation", [False, True])
def test_stt_rejected_dispatch_claim_does_not_release_original_owner(
        vault, monkeypatch, fail_duplicate_confirmation):
    from resource_librarian import usage_log

    vault.set_setting("services", "stt", "deepinfra:Qwen/Qwen3-ASR-0.6B")
    vault.set_setting("budget", "ceiling_usd", 0.50)
    monkeypatch.setenv("DEEPINFRA_API_KEY", "offline-test-key")
    real_reserve = usage_log.reserve_budget
    reservation_lock = threading.Lock()
    shared = []

    def reuse_reservation(*args, **kwargs):
        with reservation_lock:
            if not shared:
                shared.append(real_reserve(*args, **kwargs))
            return dict(shared[0])

    monkeypatch.setattr(usage_log, "reserve_budget", reuse_reservation)
    entered, finish = threading.Event(), threading.Event()
    provider_calls, results, errors = [], [], []

    def terminal(*_args):
        provider_calls.append(1)
        if len(provider_calls) == 1:
            entered.set()
            assert finish.wait(5)
        return json.loads(_reply().read())

    def original_owner():
        try:
            results.append(stt.transcribe(vault, b"RIFF", post=terminal))
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=original_owner)
    worker.start()
    assert entered.wait(5)
    rid = shared[0]["id"]

    duplicate_error = None
    if fail_duplicate_confirmation:
        real_fsync = usage_log.os.fsync
        failed = False

        def fail_once(fd):
            nonlocal failed
            if not failed:
                failed = True
                raise OSError("injected existing-dispatch confirmation failure")
            return real_fsync(fd)

        with monkeypatch.context() as patch:
            patch.setattr(usage_log.os, "fsync", fail_once)
            try:
                stt.transcribe(vault, b"RIFF", post=terminal)
            except BaseException as exc:
                duplicate_error = exc
    else:
        try:
            stt.transcribe(vault, b"RIFF", post=terminal)
        except BaseException as exc:
            duplicate_error = exc
    expected_error = (usage_log.ReservationDurabilityUncertain if fail_duplicate_confirmation
                      else usage_log.DispatchAlreadyClaimed)
    assert isinstance(duplicate_error, expected_error), duplicate_error
    rows = [row for row in usage_log._read_reservation_entries(vault) if row.get("id") == rid]
    assert [row["type"] for row in rows] == ["reserve", "dispatch"]
    assert provider_calls == [1]
    from resource_librarian.operation_liveness import dispatch_is_active
    assert dispatch_is_active(rows, usage_log.vault_spend_key(vault), rid) is True

    finish.set()
    worker.join(5)
    assert not worker.is_alive() and not errors and results[0]["text"] == "Hello from the recording."
    rows = [row for row in usage_log._read_reservation_entries(vault) if row.get("id") == rid]
    assert [row["type"] for row in rows] == ["reserve", "dispatch", "settle", "dispatch_finished"]
    assert rows[-2]["outcome"] == "charged"
    assert sum(row["type"] == "release" for row in rows) == 0
    assert sum(row["type"] == "settle" for row in rows) == 1


def test_stt_service_test_preserves_typed_uncertainty_for_http_consumer(served, monkeypatch):
    from resource_librarian import usage_log
    from resource_librarian import stt as stt_module

    _app, client, _ = served
    failure = stt_module.SttOutcomeUncertain("reservation-stt", "dispatch")
    monkeypatch.setattr(stt_module, "probe", lambda _vault: (_ for _ in ()).throw(failure))

    status, body = client.post("/api/services/test", {"slot": "stt"})

    assert status == 200
    assert body == {
        "ok": False,
        "error": "stt_outcome_uncertain",
        "effect_uncertain": True,
        "reservation_id": "reservation-stt",
        "transition": "dispatch",
        "retryable": False,
    }

    lower_failure = usage_log.ReservationDurabilityUncertain("reservation-ledger", "settle")
    monkeypatch.setattr(stt_module, "probe", lambda _vault: (_ for _ in ()).throw(lower_failure))
    status, body = client.post("/api/services/test", {"slot": "stt"})
    assert status == 200
    assert body == {
        "ok": False,
        "error": "reservation_durability_uncertain",
        "effect_uncertain": True,
        "reservation_id": "reservation-ledger",
        "transition": "settle",
        "retryable": False,
    }


def test_only_a_registered_stt_contract_can_be_selected_or_called(vault):
    assert stt.choice(vault) == {}
    vault.set_setting("services", "stt", "deepinfra:unknown/asr")
    with pytest.raises(stt.SttError, match="adapter contract"):
        stt.transcribe(vault, b"audio")
    with pytest.raises(stt.SttError, match="native inference"):
        stt.validate_choice("openai", "whisper-1")


def test_probe_is_a_valid_silent_wav_connection_check_not_a_quality_claim(vault, monkeypatch):
    vault.set_setting("services", "stt", "deepinfra:openai/whisper-large-v3-turbo")
    monkeypatch.setenv("DEEPINFRA_API_KEY", "test-key")
    sample = stt.sample_wav()
    with wave.open(io.BytesIO(sample), "rb") as reader:
        assert (reader.getnchannels(), reader.getsampwidth(), reader.getframerate()) == (1, 2, 16_000)
        assert reader.getnframes() == 1_600
    got = stt.probe(vault, post=lambda *args: {
        "text": "", "segments": [], "words": [], "inference_status": {"runtime_ms": 2},
    })
    assert got["ok"] and "valid transcription response" in got["summary"]
    assert "no speech detected" in got["read"]
    assert got["model"] == "deepinfra:openai/whisper-large-v3-turbo"


def test_transcription_response_size_is_bounded(vault, monkeypatch):
    vault.set_setting("services", "stt", "deepinfra:Qwen/Qwen3-ASR-0.6B")
    monkeypatch.setenv("DEEPINFRA_API_KEY", "test-key")

    class HugeReply:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, *args):
            return b"x" * (stt.MAX_RESPONSE_BYTES + 1)

    monkeypatch.setattr(urllib.request, "urlopen", lambda *args, **kwargs: HugeReply())
    with pytest.raises(stt.SttOutcomeUncertain) as uncertain:
        stt.transcribe(vault, b"RIFF")
    assert uncertain.value.effect_uncertain is True
    assert uncertain.value.retryable is False


def test_slot_seven_is_configured_and_tested_through_the_existing_services_api(served, monkeypatch):
    app, client, _ = served
    slots = {slot["slot"]: slot for slot in client.get("/api/services")[1]["slots"]}
    assert {key: slots["stt"][key] for key in (
        "slot", "number", "label", "job", "provider", "model", "built", "default"
    )} == {
        "slot": "stt", "number": 7, "label": "Speech to text",
        "job": "turns an audio recording into text", "provider": "", "model": "",
        "built": True, "default": False,
    }
    assert slots["stt"]["route_status"] == "unconfigured"
    assert slots["stt"]["binding"]["role"] == "stt"
    assert slots["stt"]["binding"]["source"] == "unconfigured"
    assert client.post("/api/services", {"slot": "stt", "provider": "openai",
                                         "model": "whisper-1"})[0] == 400
    out = client.post("/api/services", {"slot": "stt", "provider": "deepinfra",
                                         "model": "mistralai/Voxtral-Mini-3B-2507"})[1]
    stt_slot = next(slot for slot in out["slots"] if slot["slot"] == "stt")
    assert stt_slot["model"] == "mistralai/Voxtral-Mini-3B-2507"
    assert stt_slot["adapter"]["adapter"]["id"] == "deepinfra_inference_stt_v1"
    assert stt_slot["adapter"]["status"] == "reviewed"
    assert Vault(app.vault.root).setting("services", "stt") == \
        "deepinfra:mistralai/Voxtral-Mini-3B-2507"
    monkeypatch.setattr(stt, "probe", lambda vault: {
        "ok": True, "read": "connection response", "summary": "Works: checked safely.",
    })
    assert client.post("/api/services/test", {"slot": "stt"})[1] == {
        "ok": True, "read": "connection response", "summary": "Works: checked safely.",
    }
