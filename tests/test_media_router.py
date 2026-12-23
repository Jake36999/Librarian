"""Tests for the key-safe DeepInfra media router and host concurrency gate."""
from __future__ import annotations

import base64
import json
import struct
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from resource_librarian import media_router, service_routes
from resource_librarian.app import App
from resource_librarian.keys import KeyStore


@pytest.fixture
def media_env(tmp_path, monkeypatch):
    monkeypatch.setenv("LIBRARIAN_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("DEEPINFRA_API_KEY", "sk-secret-media-token-9999")
    return tmp_path / "config" / "media-spend.jsonl"


@pytest.fixture
def core(vault, media_env):
    app = App(vault, keys=KeyStore(use_keyring=False), coordinate=True)
    try:
        yield app
    finally:
        app.close_runtime()


def test_list_models_and_estimate_report_contracts_and_headroom(vault, media_env):
    listing = media_router.list_models(vault, service="music")
    assert listing["cap_usd"] == pytest.approx(5.0)
    assert listing["spent_usd"] == pytest.approx(0.0)
    assert [m["model_id"] for m in listing["models"]] == ["ACE-Step/acestep-v15-xl-sft"]

    est = media_router.estimate(
        vault, service="video", model="Lightricks/LTX-2.3-Fast",
        params={"prompt": "Slow orbit around a blackboard", "duration": 6, "resolution": "1280x720"},
    )
    assert est["estimate_usd"] == pytest.approx(0.18)
    assert est["within_cap"] is True
    assert media_router.spent() == 0.0


def test_invoke_json_video_music_veo_and_pcm_tts_settle_exact_costs(vault, media_env, tmp_path):
    out_dir = tmp_path / "outputs"
    calls = []

    def fake_send(url, content_type, body_bytes, key, timeout):
        calls.append((url, content_type, body_bytes, key, timeout))
        if "FastWan2.2" in url:
            return {"video_url": "https://cdn.example/fast.mp4", "seed": 11,
                    "request_id": "r-fast", "inference_status": {"cost": 0.0225}}
        if "acestep" in url:
            return {"audio": base64.b64encode(b"ID3music-bytes").decode(),
                    "output_format": "mp3", "duration_seconds": 30, "seed": 7,
                    "request_id": "r-music", "inference_status": {"cost": 0.03}}
        if "HiggsAudioV2.5" in url:
            pcm = struct.pack("<4h", 0, 1200, -1200, 0)
            return {"audio": "data:audio/pcm;rate=24000;base64," + base64.b64encode(pcm).decode(),
                    "request_id": "r-tts", "inference_status": {"cost": 0.0002}}
        if "veo-3.1-fast" in url:
            return {"status": "ok", "videos": ["https://cdn.example/v1.mp4", "https://cdn.example/v2.mp4"],
                    "request_id": "r-veo", "inference_status": {"cost": 0.75}}
        raise AssertionError(f"unexpected url: {url}")

    def fake_download(url, timeout):
        return f"VIDEO:{url}".encode("utf-8")

    r_vid = media_router.invoke(
        vault, service="video", model="FastVideo/FastWan2.2-TI2V-5B-FullAttn-Diffusers",
        params={"prompt": "Quantum field waves"}, output_dir=out_dir, filename_stem="shot1",
        send=fake_send, download=fake_download,
    )
    assert Path(r_vid["primary_path"]).read_bytes() == b"VIDEO:https://cdn.example/fast.mp4"
    assert r_vid["cost_usd"] == pytest.approx(0.0225)
    assert calls[0][1] == "application/json"

    r_mus = media_router.invoke(
        vault, service="music", model="ACE-Step/acestep-v15-xl-sft",
        params={"prompt": "Minimal ambient synth", "duration": 30, "instrumental": True},
        output_dir=out_dir, filename_stem="bed",
        send=fake_send, download=fake_download,
    )
    assert Path(r_mus["primary_path"]).suffix == ".mp3"
    assert Path(r_mus["primary_path"]).read_bytes() == b"ID3music-bytes"

    r_tts = media_router.invoke(
        vault, service="tts", model="bosonai/HiggsAudioV2.5",
        params={"text": "Hello physicists."}, output_dir=out_dir, filename_stem="line1",
        send=fake_send, download=fake_download,
    )
    wav_bytes = Path(r_tts["primary_path"]).read_bytes()
    assert Path(r_tts["primary_path"]).suffix == ".wav" and wav_bytes[:4] == b"RIFF"

    r_veo = media_router.invoke(
        vault, service="video", model="google/veo-3.1-fast",
        params={"prompt": "Observatory dome opening", "sample_count": 2},
        output_dir=out_dir, filename_stem="hero",
        send=fake_send, download=fake_download,
    )
    assert len(r_veo["output_paths"]) == 2
    assert media_router.spent() == pytest.approx(0.0225 + 0.03 + 0.0002 + 0.75)


@pytest.mark.parametrize("failure_at", [1, 4])
@pytest.mark.parametrize("filename_stem", ["", "stable"])
def test_media_durable_uncertainty_preserves_request_identity_and_blocks_redispatch(
        vault, media_env, tmp_path, monkeypatch, failure_at, filename_stem):
    calls = []
    real_fsync = media_router.os.fsync
    count = 0

    def fsync(fd):
        nonlocal count
        count += 1
        if count == failure_at:
            raise OSError("injected media ledger sync failure")
        return real_fsync(fd)

    monkeypatch.setattr(media_router.os, "fsync", fsync)

    def send(url, content_type, body, key, timeout):
        calls.append(url)
        return {"audio": base64.b64encode(b"ID3stable-media").decode(),
                "output_format": "mp3", "duration_seconds": 4,
                "inference_status": {"cost": 0.03}}

    kwargs = {
        "service": "music", "model": "ACE-Step/acestep-v15-xl-sft",
        "params": {"prompt": "stable media request"},
        "output_dir": tmp_path / "stable-media", "filename_stem": filename_stem,
        "request_id": "person-request-round-01", "send": send,
    }
    with pytest.raises(media_router.MediaOutcomeUncertain) as first:
        media_router.invoke(vault, **kwargs)
    assert first.value.reservation_id
    assert len(calls) == (0 if failure_at == 1 else 1)

    with pytest.raises(media_router.MediaOutcomeUncertain) as replay:
        media_router.invoke(vault, **kwargs)
    assert replay.value.reservation_id == first.value.reservation_id
    assert len(calls) == (0 if failure_at == 1 else 1)
    if failure_at == 3:
        assert isinstance(replay.value, media_router.MediaReplayUnavailable)


def test_media_request_identity_binds_exact_upload_bytes_across_process_restart(
        vault, media_env, tmp_path, monkeypatch):
    source = tmp_path / "diagram.png"
    source.write_bytes(b"first validated image")
    calls = []

    def send(url, content_type, body, key, timeout):
        calls.append(body)
        return {"video_url": "https://cdn.example/identity.mp4",
                "inference_status": {"cost": 0.18}}

    kwargs = {
        "service": "video", "model": "Lightricks/LTX-2.3-Fast",
        "params": {"prompt": "Animate the image", "duration": 6, "resolution": "1280x720"},
        "files": {"image_url": str(source)}, "output_dir": tmp_path / "outputs",
        "filename_stem": "identity", "request_id": "upload-identity-round",
        "send": send, "download": lambda url, timeout: b"video bytes",
    }
    validate = media_router._validate_upload_file

    def substitute_after_validation(field, path, checked_vault):
        result = validate(field, path, checked_vault)
        Path(path).write_bytes(b"substituted during preparation")
        return result

    monkeypatch.setattr(media_router, "_validate_upload_file", substitute_after_validation)
    first = media_router.invoke(vault, **kwargs)
    monkeypatch.setattr(media_router, "_validate_upload_file", validate)
    assert Path(first["primary_path"]).read_bytes() == b"video bytes"
    assert b"substituted during preparation" in calls[0]
    assert b"first validated image" not in calls[0]

    source.write_bytes(b"different image content under the same logical request ID")

    import subprocess
    import sys

    dispatch_marker = tmp_path / "unexpected-child-dispatch"
    child = r"""
import sys
from pathlib import Path
from resource_librarian.media_router import invoke, MediaTransitionConflict
from resource_librarian.vault import Vault
vault = Vault(Path(sys.argv[1]))
def send(*args):
    Path(sys.argv[4]).write_text("dispatched", encoding="utf-8")
    return {"video_url": "https://cdn.example/duplicate.mp4", "inference_status": {"cost": 0.18}}
try:
    invoke(vault, service="video", model="Lightricks/LTX-2.3-Fast",
           params={"prompt": "Animate the image", "duration": 6, "resolution": "1280x720"},
           files={"image_url": sys.argv[2]}, output_dir=sys.argv[3], filename_stem="identity",
           request_id="upload-identity-round", send=send, download=lambda _url, _timeout: b"duplicate")
except MediaTransitionConflict:
    print("request-identity-conflict")
"""
    resumed = subprocess.run(
        [sys.executable, "-B", "-c", child, str(vault.root), str(source),
         str(tmp_path / "outputs"), str(dispatch_marker)],
        cwd=str(Path(__file__).resolve().parents[1]), capture_output=True, text=True, timeout=20)
    assert resumed.returncode == 0, resumed.stderr
    assert resumed.stdout.strip() == "request-identity-conflict"
    assert not dispatch_marker.exists()
    assert len(calls) == 1

    source.write_bytes(b"changed after original request")
    with pytest.raises(media_router.MediaTransitionConflict):
        media_router.invoke(vault, **kwargs)
    assert len(calls) == 1


def test_media_lost_provider_response_is_typed_and_same_request_is_not_replayed(
        vault, media_env, tmp_path):
    calls = []

    def lost(url, content_type, body, key, timeout):
        calls.append(url)
        raise TimeoutError("provider response was lost")

    kwargs = {
        "service": "music", "model": "ACE-Step/acestep-v15-xl-sft",
        "params": {"prompt": "An interrupted local fixture", "duration": 30, "instrumental": True},
        "output_dir": tmp_path / "lost-output", "request_id": "media-lost-response-round",
        "send": lost,
    }
    with pytest.raises(media_router.MediaOutcomeUncertain) as first:
        media_router.invoke(vault, **kwargs)
    assert first.value.transition == "dispatch" and first.value.effect_uncertain is True
    with pytest.raises(media_router.MediaReplayUnavailable) as replay:
        media_router.invoke(vault, **kwargs)
    assert replay.value.reservation_id == first.value.reservation_id
    assert replay.value.effect_uncertain is False
    assert len(calls) == 1


def test_media_same_open_request_is_blocked_before_second_dispatch_claim(
        vault, media_env, tmp_path, monkeypatch):
    entered, finish = threading.Event(), threading.Event()
    provider_calls, claims, failures = [], [], []
    real_mark = media_router.mark_dispatched

    def record_claim(rid, *, vault=None):
        claims.append(rid)
        return real_mark(rid, vault=vault)

    monkeypatch.setattr(media_router, "mark_dispatched", record_claim)

    def slow_send(url, content_type, body, key, timeout):
        provider_calls.append(body)
        entered.set()
        assert finish.wait(20)
        return {"audio": base64.b64encode(b"ID3 active round").decode(),
                "output_format": "mp3", "duration_seconds": 30,
                "inference_status": {"cost": 0.03}}

    kwargs = {
        "service": "music", "model": "ACE-Step/acestep-v15-xl-sft",
        "params": {"prompt": "one active media round", "duration": 30, "instrumental": True},
        "output_dir": tmp_path / "active-media", "request_id": "active-media-round",
    }

    def owner():
        try:
            media_router.invoke(vault, **kwargs, send=slow_send)
        except BaseException as exc:
            failures.append(exc)

    worker = threading.Thread(target=owner)
    worker.start()
    assert entered.wait(5)
    rid = next(row["id"] for row in reversed(media_router._entries())
               if row.get("type") == "reserve")
    before = list(media_router._entries())

    with pytest.raises(media_router.MediaOutcomeUncertain) as replay:
        media_router.invoke(
            vault, **kwargs,
            send=lambda *_args: provider_calls.append("duplicate"),
        )
    assert replay.value.reservation_id == rid
    assert claims == [rid]
    assert len(provider_calls) == 1
    assert media_router._entries() == before

    finish.set()
    worker.join(5)
    assert not worker.is_alive() and failures == []
    rows = [row for row in media_router._entries() if row.get("id") == rid]
    assert [row["type"] for row in rows] == ["reserve", "dispatch", "settle", "dispatch_finished"]


@pytest.mark.parametrize("failure_point", ["ledger_read", "ledger_lock", "claim_after_write",
                                            "local_owner"])
def test_media_fresh_claim_acquisition_failures_close_only_the_current_attempt(
        vault, media_env, tmp_path, monkeypatch, failure_point):
    import contextlib
    from resource_librarian import operation_liveness

    real_reserve = media_router.reserve
    unrelated_rid, _ = real_reserve(0.02, "music", "model", limit=5.0, vault=vault)
    assert media_router.mark_dispatched(unrelated_rid, vault=vault) is True
    target_rids = []
    armed = False

    def reserve_then_arm(*args, **kwargs):
        nonlocal armed
        result = real_reserve(*args, **kwargs)
        target_rids.append(result[0])
        armed = True
        return result

    monkeypatch.setattr(media_router, "reserve", reserve_then_arm)
    faulted = False

    if failure_point == "ledger_read":
        real = media_router._entries

        def fail_mark_read():
            nonlocal faulted
            if armed and not faulted:
                faulted = True
                raise OSError("injected media mark history read failure")
            return real()

        monkeypatch.setattr(media_router, "_entries", fail_mark_read)
    elif failure_point == "ledger_lock":
        real = media_router._ledger

        @contextlib.contextmanager
        def fail_mark_lock():
            nonlocal faulted
            if armed and not faulted:
                faulted = True
                raise OSError("injected media mark ownership lock failure")
            with real():
                yield

        monkeypatch.setattr(media_router, "_ledger", fail_mark_lock)
    elif failure_point == "claim_after_write":
        real = media_router._append

        def append_then_fail(entry):
            nonlocal faulted
            result = real(entry)
            if armed and entry.get("type") == "dispatch" and not faulted:
                faulted = True
                raise OSError("injected media visible dispatch claim failure")
            return result

        monkeypatch.setattr(media_router, "_append", append_then_fail)
    else:
        real = operation_liveness.remember_started

        def fail_local_start(*args, **kwargs):
            nonlocal faulted
            if armed and not faulted:
                faulted = True
                raise OSError("injected media local dispatch-owner bookkeeping failure")
            return real(*args, **kwargs)

        monkeypatch.setattr(operation_liveness, "remember_started", fail_local_start)

    provider_calls = []
    with pytest.raises((OSError, media_router.MediaRouterError)):
        media_router.invoke(
            vault, service="music", model="ACE-Step/acestep-v15-xl-sft",
            params={"prompt": "A fresh owner fails before entering the provider.",
                    "duration": 30, "instrumental": True},
            output_dir=tmp_path / f"acquisition-fault-{failure_point}",
            request_id=f"acquisition-fault-{failure_point}",
            send=lambda *_args: provider_calls.append(1),
        )

    assert faulted and provider_calls == []
    rows = media_router._entries()
    rid = target_rids[0]
    own = [row for row in rows if row.get("id") == rid]
    assert sum(row.get("type") == "release" for row in own) == 1
    if failure_point in {"claim_after_write", "local_owner"}:
        assert [row["type"] for row in own] == ["reserve", "dispatch", "release", "dispatch_finished"]
    else:
        assert [row["type"] for row in own] == ["reserve", "release"]
    from resource_librarian.operation_liveness import dispatch_is_active
    from resource_librarian.usage_log import vault_spend_key
    other = [row for row in rows if row.get("id") == unrelated_rid]
    assert [row["type"] for row in other] == ["reserve", "dispatch"]
    assert dispatch_is_active(other, "media:" + vault_spend_key(vault), unrelated_rid) is True
    media_router.settle(unrelated_rid, 0.0, outcome="unknown", vault=vault)
    media_router.mark_dispatch_finished(unrelated_rid, vault=vault)


def test_media_terminal_replay_reconfirms_and_rejects_contradictory_transition(
        vault, media_env):
    rid, _ = media_router.reserve(0.01, "music", "model", limit=5.0, vault=vault)
    assert media_router.settle(rid, 0.005, vault=vault) is True
    assert media_router.settle(rid, 0.005, vault=vault) is False
    with pytest.raises(media_router.MediaTransitionConflict):
        media_router.settle(rid, 0.006, vault=vault)
    with pytest.raises(media_router.MediaTransitionConflict):
        media_router.release(rid, "contradictory", vault=vault)


def test_media_duplicate_dispatch_confirmation_failure_keeps_original_owner(
        vault, media_env, monkeypatch, tmp_path):
    from resource_librarian import usage_log
    from resource_librarian.operation_liveness import dispatch_is_active

    rid, _ = media_router.reserve(0.02, "music", "model", limit=5.0, vault=vault)
    assert media_router.mark_dispatched(rid, vault=vault) is True
    monkeypatch.setattr(media_router, "reserve", lambda *_args, **_kwargs: (rid, 0.02))
    real_fsync = media_router.os.fsync
    failed = False
    provider_calls = []

    def fail_once(fd):
        nonlocal failed
        if not failed:
            failed = True
            raise OSError("injected duplicate media dispatch confirmation failure")
        return real_fsync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(media_router.os, "fsync", fail_once)
        with pytest.raises(media_router.MediaOutcomeUncertain) as uncertain:
            media_router.invoke(
                vault, service="music", model="ACE-Step/acestep-v15-xl-sft",
                params={"prompt": "One active duplicate must not dispatch.", "duration": 30,
                        "instrumental": True}, output_dir=tmp_path / "duplicate-output",
                send=lambda *_args: provider_calls.append(1),
            )

    assert uncertain.value.transition == "dispatch"
    assert getattr(uncertain.value, "dispatch_claim_acquired", None) is False
    assert usage_log.dispatch_claim_not_acquired(uncertain.value) is True
    rows = [row for row in media_router._entries() if row.get("id") == rid]
    assert [row["type"] for row in rows] == ["reserve", "dispatch"]
    assert provider_calls == []
    scope = "media:" + usage_log.vault_spend_key(vault)
    assert dispatch_is_active(rows, scope, rid) is True

    media_router.settle(rid, 0.01, vault=vault)
    media_router.mark_dispatch_finished(rid, vault=vault)


def test_invoke_multipart_uploads_local_files_and_validates_missing_file(vault, media_env, tmp_path):
    img = tmp_path / "diagram.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nFAKEPNG")
    out_dir = tmp_path / "out"
    seen = []

    def fake_send(url, content_type, body_bytes, key, timeout):
        seen.append((url, content_type, body_bytes))
        return {"video_url": "https://cdn.example/ltx.mp4", "inference_status": {"cost": 0.18}}

    res = media_router.invoke(
        vault, service="video", model="Lightricks/LTX-2.3-Fast",
        params={"prompt": "Animate diagram", "duration": 6, "resolution": "1280x720"},
        files={"image_url": str(img)}, output_dir=out_dir, filename_stem="diag_anim",
        send=fake_send, download=lambda u, t: b"MP4BYTES",
    )
    assert res["cost_usd"] == pytest.approx(0.18)
    assert seen[0][1].startswith("multipart/form-data; boundary=")
    assert b"FAKEPNG" in seen[0][2] and b'name="prompt"' in seen[0][2] and b'name="image_url"' in seen[0][2]

    with pytest.raises(media_router.MediaNotSent, match="not found|missing"):
        media_router.invoke(
            vault, service="video_processing", model="Lightricks/LTX-Reframe",
            params={"video": str(tmp_path / "nope.mp4"), "duration": 5},
            output_dir=out_dir, send=fake_send, download=lambda u, t: b"",
        )
    assert media_router.spent() == pytest.approx(0.18)


def test_mf019_spend_cap_concurrency_per_call_guard_and_failure_liability(vault, media_env, tmp_path):
    out_dir = tmp_path / "out"
    vault.set_setting("media", "cap_usd", 0.30)

    # Per-call max_cost_usd guard refuses before sending
    with pytest.raises(media_router.MediaNotSent, match="max_cost_usd"):
        media_router.invoke(
            vault, service="video", model="Lightricks/LTX-2.3-Fast",
            params={"prompt": "Test", "duration": 6, "resolution": "1280x720"},
            output_dir=out_dir, max_cost_usd=0.10,
        )
    assert media_router.spent() == 0.0

    # Concurrent race: two $0.18 calls against a $0.30 cap -> only one admitted
    go, outcomes, sent = threading.Event(), [], []

    def slow_send(url, content_type, body_bytes, key, timeout):
        sent.append(1)
        go.wait(2)
        return {"video_url": "https://cdn.example/c.mp4", "inference_status": {"cost": 0.18}}

    def call_one(stem):
        try:
            outcomes.append(("ok", media_router.invoke(
                vault, service="video", model="Lightricks/LTX-2.3-Fast",
                params={"prompt": "Race", "duration": 6, "resolution": "1280x720"},
                output_dir=out_dir, filename_stem=stem,
                send=slow_send, download=lambda u, t: b"MP4",
            )))
        except media_router.MediaRouterError as exc:
            outcomes.append(("refused", str(exc)))

    t1 = threading.Thread(target=call_one, args=("a",))
    t2 = threading.Thread(target=call_one, args=("b",))
    t1.start()
    t2.start()
    threading.Event().wait(0.4)
    go.set()
    t1.join(5)
    t2.join(5)
    assert sorted(k for k, _ in outcomes) == ["ok", "refused"]
    assert len(sent) == 1 and media_router.spent() == pytest.approx(0.18)

    # 4xx releases reservation; timeout retains liability
    def reject_400(*_a):
        raise media_router.MediaNotSent("HTTP 400: bad param")

    with pytest.raises(media_router.MediaNotSent):
        media_router.invoke(
            vault, service="video", model="FastVideo/FastWan2.2-TI2V-5B-FullAttn-Diffusers",
            params={"prompt": "Bad"}, output_dir=out_dir, send=reject_400,
        )
    assert media_router.spent() == pytest.approx(0.18)
    refusal_rows = media_router._entries()
    release_row = next(row for row in reversed(refusal_rows)
                       if row.get("type") == "release")
    release_lifecycle = [row for row in refusal_rows if row.get("id") == release_row.get("id")
                         and row.get("type") in {"reserve", "dispatch", "release", "dispatch_finished"}]
    assert [row["type"] for row in release_lifecycle] == [
        "reserve", "dispatch", "release", "dispatch_finished"]
    from resource_librarian.financial_recovery import list_recoveries
    from resource_librarian.registry import Context
    person = Context(tier="curate", vault=vault,
                     extras={"caller": "cli", "caller_kind": "person",
                             "authenticated_principal": "test-person"})
    recovery = next(row for row in list_recoveries(person)["reservations"]
                    if row["owner"] == "media" and row["reservation_id"] == release_row["id"])
    assert recovery["operation_active"] is False and recovery["state"] == "not_sent"
    from resource_librarian.vault import Vault
    restarted = Vault(vault.root)
    fresh_person = Context(tier="curate", vault=restarted,
                           extras={"caller": "cli", "caller_kind": "person",
                                   "authenticated_principal": "test-person"})
    restarted_state = next(row for row in list_recoveries(fresh_person)["reservations"]
                           if row["owner"] == "media" and row["reservation_id"] == release_row["id"])
    assert restarted_state["operation_active"] is False and restarted_state["state"] == "not_sent"
    assert media_router.spent(vault=restarted) == pytest.approx(0.18)

    def fail_timeout(*_a):
        raise media_router.MediaRouterError("timed out waiting for video")

    with pytest.raises(media_router.MediaOutcomeUncertain) as uncertain:
        media_router.invoke(
            vault, service="video", model="FastVideo/FastWan2.2-TI2V-5B-FullAttn-Diffusers",
            params={"prompt": "Slow"}, output_dir=out_dir, send=fail_timeout,
        )
    assert uncertain.value.transition == "dispatch" and uncertain.value.effect_uncertain is True
    assert media_router.spent() == pytest.approx(0.18 + 0.0225)


def test_credential_hygiene_custom_auth_ref_host_gate_and_path_safety(core, media_env, tmp_path, monkeypatch):
    secret = "sk-super-secret-custom-key-7777"
    replacement = replace(core.hosts.get("preset-deepinfra"), auth_ref="LIBRARIAN_MEDIA_CUSTOM_KEY").normalise()
    orig_get = core.hosts.get
    monkeypatch.setattr(core.hosts, "get", lambda ident: replacement if ident == replacement.id else orig_get(ident))
    monkeypatch.setenv("LIBRARIAN_MEDIA_CUSTOM_KEY", secret)
    monkeypatch.delenv("DEEPINFRA_API_KEY", raising=False)

    out_dir = tmp_path / "out"
    seen_keys = []

    def fake_send(url, content_type, body_bytes, key, timeout):
        seen_keys.append(key)
        return {"video_url": "https://cdn.example/ok.mp4", "inference_status": {"cost": 0.0225}}

    receipt = media_router.invoke(
        core.vault, service="video", model="FastVideo/FastWan2.2-TI2V-5B-FullAttn-Diffusers",
        params={"prompt": "Clean key routing"}, output_dir=out_dir, filename_stem="safe",
        send=fake_send, download=lambda u, t: b"MP4",
    )
    assert seen_keys == [secret]
    assert secret not in json.dumps(receipt)
    assert secret not in media_env.read_text(encoding="utf-8")

    # Unsafe path traversal in filename_stem refused before sending
    with pytest.raises(media_router.MediaNotSent, match="filename_stem"):
        media_router.invoke(
            core.vault, service="video", model="FastVideo/FastWan2.2-TI2V-5B-FullAttn-Diffusers",
            params={"prompt": "Escape"}, output_dir=out_dir, filename_stem="../evil",
            send=fake_send, download=lambda u, t: b"MP4",
        )

    # Disabled host refuses
    core.hosts.update_controls({"host_id": "preset-deepinfra", "enabled": False})
    with pytest.raises(media_router.MediaNotSent, match="disabled"):
        media_router.invoke(
            core.vault, service="video", model="FastVideo/FastWan2.2-TI2V-5B-FullAttn-Diffusers",
            params={"prompt": "Blocked"}, output_dir=out_dir, send=fake_send,
        )


def test_security_and_spend_integrity_against_review_attack_vectors(core, media_env, tmp_path, monkeypatch):
    vault = core.vault
    out_dir = tmp_path / "safe_out"

    # 1. Schema-drift / async-like reply with missing cost MUST retain est_usd liability (never settle $0)
    with pytest.raises(media_router.MediaRouterError, match="no video or mask URL"):
        media_router.invoke(
            vault, service="video", model="FastVideo/FastWan2.2-TI2V-5B-FullAttn-Diffusers",
            params={"prompt": "Drift"}, output_dir=out_dir,
            send=lambda *a: {"status": "QUEUED"},
        )
    assert media_router.spent() == pytest.approx(0.0225)

    # Explicit terminal FAILED + cost=0.0 settles at 0.0
    with pytest.raises(media_router.MediaRouterError, match="terminal status"):
        media_router.invoke(
            vault, service="video", model="FastVideo/FastWan2.2-TI2V-5B-FullAttn-Diffusers",
            params={"prompt": "TermFail"}, output_dir=out_dir,
            send=lambda *a: {"status": "FAILED", "inference_status": {"status": "FAILED", "cost": 0.0}},
        )
    assert media_router.spent() == pytest.approx(0.0225)

    # 2. SSRF & local file:// blocked in _download_bytes
    for bad_url in ("file:///C:/Windows/win.ini", "http://example.com/a.mp4",
                    "https://127.0.0.1/secret.mp4", "https://169.254.169.254/latest"):
        with pytest.raises(media_router.MediaRouterError, match="unsafe|scheme|https|private|loopback|blocked"):
            media_router._download_bytes(bad_url)

    # 3. Malicious remote output_format cannot escape output_dir or write .ps1/.exe
    with pytest.raises(media_router.MediaRouterError, match="output_format|extension"):
        media_router.invoke(
            vault, service="video", model="FastVideo/FastWan2.2-TI2V-5B-FullAttn-Diffusers",
            params={"prompt": "BadExt"}, output_dir=out_dir, filename_stem="ok",
            send=lambda *a: {"video_url": "https://cdn.example/x.mp4", "output_format": "../evil.ps1",
                             "inference_status": {"cost": 0.0}},
            download=lambda u, t: b"BYTES",
        )
    assert not (tmp_path / "evil.ps1").exists()

    # 4. Windows reserved stems, file-as-output-dir, config_dir output_dir & config_dir file upload blocked pre-spend
    for bad_stem in ("CON", "nul", "COM1", "clip."):
        with pytest.raises(media_router.MediaNotSent, match="filename_stem"):
            media_router.invoke(
                vault, service="video", model="FastVideo/FastWan2.2-TI2V-5B-FullAttn-Diffusers",
                params={"prompt": "Res"}, output_dir=out_dir, filename_stem=bad_stem,
            )

    existing_file = tmp_path / "not_a_dir.txt"
    existing_file.write_text("hi", encoding="utf-8")
    with pytest.raises(media_router.MediaNotSent, match="output_dir"):
        media_router.invoke(
            vault, service="video", model="FastVideo/FastWan2.2-TI2V-5B-FullAttn-Diffusers",
            params={"prompt": "DirErr"}, output_dir=existing_file,
        )
    with pytest.raises(media_router.MediaNotSent, match="output_dir|config"):
        media_router.invoke(
            vault, service="video", model="FastVideo/FastWan2.2-TI2V-5B-FullAttn-Diffusers",
            params={"prompt": "CfgOut"}, output_dir=media_env.parent,
        )

    secret_file = media_env.parent / "secret.txt"
    secret_file.write_text("token=xyz", encoding="utf-8")
    with pytest.raises(media_router.MediaNotSent, match="restricted|config"):
        media_router.invoke(
            vault, service="video", model="Lightricks/LTX-2.3-Fast",
            params={"prompt": "Exfil"}, files={"image_url": str(secret_file)}, output_dir=out_dir,
        )

    # Multipart header injection sanitized and data URI download byte-cap enforced
    assert '"' not in media_router._safe_header_token('a"b\r\nc.png')
    assert "\r" not in media_router._safe_header_token('a"b\r\nc.png')
    big_b64 = base64.b64encode(b"x" * 64).decode()
    with pytest.raises(media_router.MediaRouterError, match="limit"):
        media_router._download_bytes(f"data:video/mp4;base64,{big_b64}", max_bytes=16)

    # 5. NaN / bool max_cost_usd rejected pre-spend
    for bad_max in (float("nan"), float("inf"), True, -1.0):
        with pytest.raises(media_router.MediaNotSent, match="max_cost_usd"):
            media_router.invoke(
                vault, service="video", model="FastVideo/FastWan2.2-TI2V-5B-FullAttn-Diffusers",
                params={"prompt": "NaN"}, output_dir=out_dir, max_cost_usd=bad_max,
            )

    # 6. Qwen3-TTS preserves explicit `voice` without rewriting to `voice_id`, and raw base64 PCM wraps to WAV
    seen_qwen = []
    pcm = struct.pack("<4h", 0, 500, -500, 0)
    res_qwen = media_router.invoke(
        vault, service="tts", model="Qwen/Qwen3-TTS",
        params={"text": "Hello", "voice": "serena", "response_format": "pcm"},
        output_dir=out_dir, filename_stem="qwen_pcm",
        send=lambda url, ct, body, k, t: (seen_qwen.append(json.loads(body)),
                                          {"audio": base64.b64encode(pcm).decode(), "inference_status": {"cost": 0.0}})[1],
    )
    assert seen_qwen[0]["voice"] == "serena" and "voice_id" not in seen_qwen[0]
    assert res_qwen["output_format"] == "wav" and Path(res_qwen["primary_path"]).read_bytes()[:4] == b"RIFF"

    # 7. Unexpected files passed to TTS rejected
    img = tmp_path / "x.png"
    img.write_bytes(b"PNG")
    with pytest.raises(media_router.MediaNotSent, match="files|multipart"):
        media_router.invoke(
            vault, service="tts", model="hexgrad/Kokoro-82M",
            params={"text": "Hi"}, files={"image": str(img)}, output_dir=out_dir,
        )

    # 8. Key scrubbing in release reason
    with pytest.raises(media_router.MediaNotSent):
        media_router.invoke(
            vault, service="video", model="FastVideo/FastWan2.2-TI2V-5B-FullAttn-Diffusers",
            params={"prompt": "Echo"}, output_dir=out_dir,
            send=lambda u, ct, b, k, t: (_ for _ in ()).throw(media_router.MediaNotSent(f"echoed {k}")),
        )
    assert "sk-test-media-key-9999" not in media_env.read_text(encoding="utf-8")


def test_download_failure_after_charge_keeps_a_receipt_and_says_not_to_rerun(vault, media_env, tmp_path):
    out_dir = tmp_path / "out"

    def fake_send(url, content_type, body_bytes, key, timeout):
        return {"video_url": "https://cdn.example/fast.mp4", "seed": 5,
                "request_id": "r-1", "inference_status": {"cost": 0.0225}}

    def broken_download(url, timeout):
        raise OSError("connection reset")

    with pytest.raises(media_router.MediaRouterError, match="already|charged"):
        media_router.invoke(
            vault, service="video", model="FastVideo/FastWan2.2-TI2V-5B-FullAttn-Diffusers",
            params={"prompt": "Quantum field waves"}, output_dir=out_dir, filename_stem="shot1",
            send=fake_send, download=broken_download,
        )
    receipt = json.loads((out_dir / "shot1.receipt.json").read_text())
    assert receipt["source_urls"] == ["https://cdn.example/fast.mp4"]
    assert receipt["cost_usd"] == pytest.approx(0.0225)
    assert "sk-secret-media-token-9999" not in json.dumps(receipt)
    assert media_router.spent() == pytest.approx(0.0225)


def test_paid_video_download_resumes_from_request_receipt_without_provider_replay(
        vault, media_env, tmp_path):
    out_dir = tmp_path / "out"
    provider_calls, downloads = [], []

    def fake_send(*_args):
        provider_calls.append(1)
        return {"video_url": "https://cdn.example/recoverable.mp4", "seed": 7,
                "request_id": "provider-paid-42", "inference_status": {"cost": 0.0225}}

    def first_download(url, timeout):
        downloads.append((url, timeout))
        if len(downloads) == 1:
            raise OSError("temporary download interruption")
        return b"recoverable paid video bytes"

    request = {
        "service": "video",
        "model": "FastVideo/FastWan2.2-TI2V-5B-FullAttn-Diffusers",
        "params": {"prompt": "a synthetic paid result"},
        "output_dir": out_dir,
        "request_id": "logical-media-operation-42",
        "send": fake_send,
        "download": first_download,
    }
    with pytest.raises(media_router.MediaRouterError, match="do not re-run the paid call"):
        media_router.invoke(vault, **request)
    receipt_files = list(out_dir.glob(".librarian-media-*.receipt.json"))
    assert len(receipt_files) == 1
    receipt = json.loads(receipt_files[0].read_text(encoding="utf-8"))
    assert receipt["reservation_id"]
    assert receipt["request_fingerprint"]
    assert receipt["output_sha256"] == []
    assert provider_calls == [1]

    import subprocess
    import sys

    dispatch_marker = tmp_path / "unexpected-recovery-provider-dispatch"
    child = r"""
import json
import sys
from pathlib import Path
from resource_librarian.media_router import invoke
from resource_librarian.vault import Vault
vault = Vault(Path(sys.argv[1]))
def send(*_args):
    Path(sys.argv[3]).write_text("dispatched", encoding="utf-8")
    raise AssertionError("paid provider must not be invoked during receipt recovery")
result = invoke(
    vault, service="video", model="FastVideo/FastWan2.2-TI2V-5B-FullAttn-Diffusers",
    params={"prompt": "a synthetic paid result"}, output_dir=sys.argv[2],
    filename_stem="recovered", request_id="logical-media-operation-42",
    max_cost_usd=0.0, send=send,
    download=lambda _url, _timeout: b"recoverable paid video bytes")
print(json.dumps(result))
"""
    restarted = subprocess.run(
        [sys.executable, "-B", "-c", child, str(vault.root), str(out_dir), str(dispatch_marker)],
        cwd=str(Path(__file__).resolve().parents[1]), capture_output=True, text=True, timeout=20)
    assert restarted.returncode == 0, restarted.stderr
    recovered = json.loads(restarted.stdout)
    assert recovered["recovered_paid_output"] is True
    assert Path(recovered["primary_path"]).read_bytes() == b"recoverable paid video bytes"
    assert not dispatch_marker.exists()
    assert provider_calls == [1] and len(downloads) == 1
    assert media_router.spent(vault=vault) == pytest.approx(0.0225)

    replay = media_router.invoke(vault, **{**request, "filename_stem": "recovered"})
    assert replay["primary_path"] == recovered["primary_path"]
    assert len(downloads) == 1
    assert provider_calls == [1]

    with pytest.raises(media_router.MediaTransitionConflict, match="different request"):
        media_router.invoke(
            vault, **{**request, "params": {"prompt": "different content"}})
    assert provider_calls == [1]
    entries = media_router._entries()
    rid = receipt["reservation_id"]
    assert sum(row.get("type") == "reserve" and row.get("id") == rid for row in entries) == 1
    assert sum(row.get("type") == "dispatch" and row.get("id") == rid for row in entries) == 1
    assert sum(row.get("type") == "settle" and row.get("id") == rid for row in entries) == 1


def test_paid_video_recovery_preserves_an_occupied_destination(
        vault, media_env, tmp_path):
    out_dir = tmp_path / "out"
    provider_calls = []

    def fail_first_download(_url, _timeout):
        raise OSError("temporary download interruption")

    request = {
        "service": "video",
        "model": "FastVideo/FastWan2.2-TI2V-5B-FullAttn-Diffusers",
        "params": {"prompt": "keep the person's existing file"},
        "output_dir": out_dir,
        "filename_stem": "owned-output",
        "request_id": "media-no-clobber-01",
        "send": lambda *_args: (provider_calls.append(1) or {
            "video_url": "https://cdn.example/no-clobber.mp4",
            "request_id": "provider-no-clobber-01",
            "inference_status": {"cost": 0.02},
        }),
        "download": fail_first_download,
    }
    with pytest.raises(media_router.MediaRouterError):
        media_router.invoke(vault, **request)

    destination = out_dir / "owned-output.mp4"
    destination.write_bytes(b"person-owned destination")
    with pytest.raises(media_router.MediaTransitionConflict, match="output"):
        media_router.invoke(vault, **{
            **request,
            "download": lambda *_args: b"provider paid output",
        })

    assert destination.read_bytes() == b"person-owned destination"
    assert provider_calls == [1]
    assert media_router.spent(vault=vault) == pytest.approx(0.02)


def test_paid_video_recovery_redacts_download_exception_and_refuses_forged_receipt(
        vault, media_env, tmp_path):
    out_dir = tmp_path / "out"
    provider_calls = []
    signed_url = "https://cdn.example/paid.mp4?signature=private-sentinel-784"
    request = {
        "service": "video",
        "model": "FastVideo/FastWan2.2-TI2V-5B-FullAttn-Diffusers",
        "params": {"prompt": "recover without provider credentials"},
        "output_dir": out_dir,
        "filename_stem": "signed-output",
        "request_id": "media-binding-02",
        "send": lambda *_args: (provider_calls.append(1) or {
            "video_url": signed_url,
            "request_id": "provider-binding-02",
            "inference_status": {"cost": 0.03},
        }),
        "download": lambda *_args: (_ for _ in ()).throw(OSError(signed_url)),
    }
    with pytest.raises(media_router.MediaRouterError, match="do not re-run") as failed:
        media_router.invoke(vault, **request)
    assert "private-sentinel-784" not in str(failed.value)
    assert "TypeError" not in str(failed.value)

    with pytest.raises(media_router.MediaRouterError, match="no provider request was sent") as retry_failed:
        media_router.invoke(vault, **{
            **request,
            "download": lambda *_args: (_ for _ in ()).throw(OSError(signed_url)),
        })
    assert "private-sentinel-784" not in str(retry_failed.value)
    assert "TypeError" not in str(retry_failed.value)

    receipt_path = next(out_dir.glob(".librarian-media-*.receipt.json"))
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    receipt["source_urls"] = ["https://cdn.example/other.mp4?signature=forged"]
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    downloads = []
    with pytest.raises(media_router.MediaTransitionConflict, match="receipt"):
        media_router.invoke(vault, **{
            **request,
            "download": lambda url, _timeout: downloads.append(url) or b"wrong output",
        })
    assert downloads == []
    assert provider_calls == [1]


def test_paid_video_partial_multi_output_survives_later_failure_and_rejects_changed_bytes(
        vault, media_env, tmp_path, monkeypatch):
    from resource_librarian import coordination

    out_dir = tmp_path / "out"
    provider_calls = []
    downloads = []
    real_write = coordination.atomic_write_bytes
    write_calls = 0

    def fail_second_publication(path, data, **kwargs):
        nonlocal write_calls
        write_calls += 1
        if write_calls == 2:
            raise OSError("interrupted second output publication")
        return real_write(path, data, **kwargs)

    def initial_download(url, _timeout):
        downloads.append(url)
        if url.endswith("second.mp4"):
            return b"second paid output"
        return b"first paid output"

    monkeypatch.setattr(coordination, "atomic_write_bytes", fail_second_publication)
    request = {
        "service": "video",
        "model": "Lightricks/LTX-2.3-Fast",
        "params": {"prompt": "two paid outputs"},
        "output_dir": out_dir,
        "filename_stem": "two-part",
        "request_id": "media-partial-outputs-04",
        "send": lambda *_args: (provider_calls.append(1) or {
            "videos": ["https://cdn.example/first.mp4", "https://cdn.example/second.mp4"],
            "request_id": "provider-partial-04",
            "inference_status": {"cost": 0.04},
        }),
        "download": initial_download,
    }
    with pytest.raises(OSError, match="second output"):
        media_router.invoke(vault, **request)
    assert (out_dir / "two-part_1.mp4").read_bytes() == b"first paid output"
    assert not (out_dir / "two-part_2.mp4").exists()
    monkeypatch.setattr(coordination, "atomic_write_bytes", real_write)

    changed_downloads = []
    with pytest.raises(media_router.MediaTransitionConflict, match="output"):
        media_router.invoke(vault, **{
            **request,
            "download": lambda url, _timeout: (
                changed_downloads.append(url) or b"changed output bytes"),
        })
    assert changed_downloads == ["https://cdn.example/second.mp4"]
    assert (out_dir / "two-part_1.mp4").read_bytes() == b"first paid output"
    assert not (out_dir / "two-part_2.mp4").exists()

    racing_destination = out_dir / "two-part_2.mp4"

    def race_destination(url, _timeout):
        racing_destination.write_bytes(b"concurrent person output")
        return b"second paid output"

    with pytest.raises(media_router.MediaTransitionConflict, match="output"):
        media_router.invoke(vault, **{**request, "download": race_destination})
    assert racing_destination.read_bytes() == b"concurrent person output"

    result = media_router.invoke(vault, **{
        **request,
        "filename_stem": "recovered-two-part",
        "download": lambda url, _timeout: (
            downloads.append(url) or
            (b"first paid output" if url.endswith("first.mp4") else b"second paid output")),
    })
    assert [Path(path).read_bytes() for path in result["output_paths"]] == [
        b"first paid output", b"second paid output"]
    assert provider_calls == [1]
    rows = media_router._entries()
    rid = json.loads(next(out_dir.glob(".librarian-media-*.receipt.json")).read_text())["reservation_id"]
    assert sum(row.get("type") == "reserve" and row.get("id") == rid for row in rows) == 1
    assert sum(row.get("type") == "settle" and row.get("id") == rid for row in rows) == 1
    assert len([row for row in rows if row.get("type") == "video_output" and row.get("id") == rid]) == 2


def test_paid_video_receipt_recovery_after_person_confirmed_charge(
        vault, media_env, tmp_path, monkeypatch):
    real_append = media_router._append
    provider_calls = []

    def fail_settlement(entry):
        if entry.get("type") == "settle":
            raise media_router.MediaOutcomeUncertain(str(entry.get("id")), "settle")
        return real_append(entry)

    monkeypatch.setattr(media_router, "_append", fail_settlement)
    request = {
        "service": "video",
        "model": "FastVideo/FastWan2.2-TI2V-5B-FullAttn-Diffusers",
        "params": {"prompt": "recover after a confirmed financial outcome"},
        "output_dir": tmp_path / "out",
        "request_id": "media-authorized-recovery-05",
        "send": lambda *_args: (provider_calls.append(1) or {
            "video_url": "https://cdn.example/authorized-recovery.mp4",
            "request_id": "provider-authorized-05",
            "inference_status": {"cost": 0.025},
        }),
        "download": lambda *_args: (_ for _ in ()).throw(OSError("download interrupted")),
    }
    with pytest.raises(media_router.MediaOutcomeUncertain):
        media_router.invoke(vault, **request)
    monkeypatch.setattr(media_router, "_append", real_append)

    receipt = json.loads(next((tmp_path / "out").glob(".librarian-media-*.receipt.json")).read_text())
    rid = receipt["reservation_id"]
    with pytest.raises(media_router.MediaTransitionConflict, match="provider result"):
        media_router.reconcile(
            rid, "not_sent", None, evidence="contradictory no-send assertion",
            authorized_by="test-person", vault=vault)
    assert media_router.reconcile(
        rid, "charged", 0.025, evidence="terminal provider receipt confirms charge",
        authorized_by="test-person", vault=vault) is True
    recovered = media_router.invoke(vault, **{
        **request,
        "download": lambda *_args: b"confirmed charged output",
    })
    assert Path(recovered["primary_path"]).read_bytes() == b"confirmed charged output"
    assert provider_calls == [1]
    assert media_router.spent(vault=vault) == pytest.approx(0.025)


def test_paid_video_recovery_rejects_a_receipt_from_another_vault(
        vault, media_env, tmp_path):
    from resource_librarian.vault import Vault

    out_dir = tmp_path / "out"
    request = {
        "service": "video",
        "model": "FastVideo/FastWan2.2-TI2V-5B-FullAttn-Diffusers",
        "params": {"prompt": "bind output recovery to this vault"},
        "output_dir": out_dir,
        "request_id": "media-wrong-vault-03",
        "send": lambda *_args: {
            "video_url": "https://cdn.example/vault-bound.mp4",
            "request_id": "provider-vault-bound-03",
            "inference_status": {"cost": 0.01},
        },
        "download": lambda *_args: (_ for _ in ()).throw(OSError("download interrupted")),
    }
    with pytest.raises(media_router.MediaRouterError):
        media_router.invoke(vault, **request)

    wrong_vault = Vault(tmp_path / "different-library")
    downloads = []
    with pytest.raises(media_router.MediaTransitionConflict, match="vault"):
        media_router.invoke(wrong_vault, **{
            **request,
            "download": lambda url, _timeout: downloads.append(url) or b"must not be used",
        })
    assert downloads == []


def test_media_release_sync_uncertainty_keeps_one_closed_dispatch(vault, media_env, tmp_path,
                                                                  monkeypatch):
    from resource_librarian.financial_recovery import list_recoveries
    from resource_librarian.registry import Context
    from resource_librarian.vault import Vault

    real_fsync = media_router.os.fsync
    syncs = 0
    calls = []

    def fail_visible_release_sync(fd):
        nonlocal syncs
        syncs += 1
        real_fsync(fd)
        if syncs == 3:  # reserve, dispatch, release
            raise OSError("release sync failed after write")

    monkeypatch.setattr(media_router.os, "fsync", fail_visible_release_sync)

    def not_sent(*_args):
        calls.append(1)
        raise media_router.MediaNotSent("fake terminal transport confirms no charge")

    with pytest.raises(media_router.MediaOutcomeUncertain):
        media_router.invoke(
            vault, service="video", model="FastVideo/FastWan2.2-TI2V-5B-FullAttn-Diffusers",
            params={"prompt": "release sync case"}, output_dir=tmp_path / "release-sync",
            send=not_sent,
        )
    assert calls == [1]
    lifecycle = [row for row in media_router._entries()
                 if row.get("type") in {"reserve", "dispatch", "dispatch_finished", "release"}]
    lifecycle = lifecycle[-4:]
    assert [row["type"] for row in lifecycle] == ["reserve", "dispatch", "release", "dispatch_finished"]
    assert len({row["id"] for row in lifecycle}) == 1

    restarted = Vault(vault.root)
    person = Context(tier="curate", vault=restarted,
                     extras={"caller": "cli", "caller_kind": "person",
                             "authenticated_principal": "test-person"})
    recovery = next(row for row in list_recoveries(person)["reservations"]
                    if row["owner"] == "media" and row["reservation_id"] == lifecycle[0]["id"])
    assert recovery["operation_active"] is False and recovery["state"] == "not_sent"
    monkeypatch.setattr(media_router.os, "fsync", real_fsync)
    assert media_router.spent(vault=restarted) == 0.0
