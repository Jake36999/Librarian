"""Tests for Librarian Core loopback HTTP media proxy, media_client, and CLI."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path

import pytest

from resource_librarian import cli, connection, media_client, media_router
from test_app import served  # noqa: F401


@pytest.fixture
def media_env(tmp_path, monkeypatch):
    monkeypatch.setenv("LIBRARIAN_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("DEEPINFRA_API_KEY", "sk-core-proxy-secret-4242")
    return tmp_path / "config" / "media-spend.jsonl"


def _publish_served(app, client):
    ok = connection.publish(
        app.vault.root,
        url=client.base,
        token=client.token,
        pid=os.getpid(),
        protocol_version="1",
        secret_source="test",
    )
    assert ok is True


def test_core_media_http_endpoints_require_token_and_proxy_router(served, media_env, tmp_path, monkeypatch):
    app, client, _ = served
    assert client.get("/api/media/models", token=False)[0] == 403

    status, listing = client.get("/api/media/models?service=music")
    assert status == 200
    assert [m["model_id"] for m in listing["models"]] == ["ACE-Step/acestep-v15-xl-sft"]

    status, est = client.post("/api/media/estimate", {
        "service": "video",
        "model": "Lightricks/LTX-2.3-Fast",
        "params": {"prompt": "Slow orbit", "duration": 6, "resolution": "1280x720"},
    })
    assert status == 200 and est["estimate_usd"] == pytest.approx(0.18)

    monkeypatch.setattr(
        media_router, "_send_http",
        lambda url, ct, body, key, timeout: {
            "video_url": "https://cdn.example/clip.mp4",
            "seed": 9, "request_id": "r-http", "inference_status": {"cost": 0.0225},
        },
    )
    monkeypatch.setattr(media_router, "_download_bytes", lambda url, timeout=180.0: b"MP4DATA")

    status, receipt = client.post("/api/media/invoke", {
        "service": "video",
        "model": "FastVideo/FastWan2.2-TI2V-5B-FullAttn-Diffusers",
        "params": {"prompt": "Abstract physics wave"},
        "output_dir": str(tmp_path / "out"),
        "filename_stem": "clip1",
        "max_cost_usd": 0.10,
    })
    assert status == 200
    assert Path(receipt["primary_path"]).read_bytes() == b"MP4DATA"
    assert "sk-core-proxy-secret-4242" not in json.dumps(receipt)

    # Exceeding max_cost_usd returns 400 and does not spend
    status, err = client.post("/api/media/invoke", {
        "service": "video",
        "model": "Lightricks/LTX-2.3-Fast",
        "params": {"prompt": "Too pricey", "duration": 10, "resolution": "1920x1080"},
        "output_dir": str(tmp_path / "out"),
        "max_cost_usd": 0.05,
    })
    assert status == 400 and "max_cost_usd" in str(err)


def test_http_media_retry_recovers_paid_video_without_provider_redispatch(
        served, media_env, tmp_path, monkeypatch):
    _app, client, _ = served
    provider_calls, downloads = [], []
    monkeypatch.setattr(media_router, "_send_http", lambda *args: (
        provider_calls.append(1) or {
            "video_url": "https://cdn.example/http-recovery.mp4",
            "request_id": "provider-http-91", "inference_status": {"cost": 0.031},
        }
    ))

    def download(_url, _timeout):
        downloads.append(1)
        if len(downloads) == 1:
            raise OSError("temporary output download interruption")
        return b"http recovered paid video"

    monkeypatch.setattr(media_router, "_download_bytes", download)
    body = {
        "service": "video",
        "model": "FastVideo/FastWan2.2-TI2V-5B-FullAttn-Diffusers",
        "params": {"prompt": "recover one existing paid result"},
        "output_dir": str(tmp_path / "http-recovery"),
        "request_id": "http-paid-result-91",
    }
    status, failure = client.post("/api/media/invoke", body)
    assert status == 502 and "do not re-run" in str(failure)
    assert provider_calls == [1]

    status, result = client.post("/api/media/invoke", {**body, "max_cost_usd": 0.0})
    assert status == 200
    assert Path(result["primary_path"]).read_bytes() == b"http recovered paid video"
    assert result["recovered_paid_output"] is True
    assert provider_calls == [1] and downloads == [1, 1]

    status, replay = client.post("/api/media/invoke", body)
    assert status == 200 and replay["primary_path"] == result["primary_path"]
    assert provider_calls == [1] and downloads == [1, 1]


def test_media_http_keeps_typed_settlement_uncertainty_and_stable_request_id(
        served, media_env, tmp_path, monkeypatch):
    app, client, _ = served
    calls = []
    monkeypatch.setattr(media_router, "_send_http", lambda url, ct, body, key, timeout: (
        calls.append(url) or {
            "audio": base64.b64encode(b"ID3http-media").decode(),
            "output_format": "mp3", "duration_seconds": 4,
            "inference_status": {"cost": 0.03},
        }
    ))
    real_fsync = media_router.os.fsync
    count = 0

    def fail_settlement_once(fd):
        nonlocal count
        count += 1
        # Reserve and dispatch each synchronize before the settlement append.
        if count == 3:
            raise OSError("injected HTTP media settlement sync failure")
        return real_fsync(fd)

    monkeypatch.setattr(media_router.os, "fsync", fail_settlement_once)
    body = {
        "service": "music", "model": "ACE-Step/acestep-v15-xl-sft",
        "params": {"prompt": "one stable HTTP round"},
        "output_dir": str(tmp_path / "http-media"), "filename_stem": "http-round",
        "request_id": "http-person-round-01",
    }
    status, first = client.post("/api/media/invoke", body)
    assert status == 409 and first["error"] == "media_outcome_uncertain"
    assert first["effect_uncertain"] is True and first["retryable"] is False
    status, replay = client.post("/api/media/invoke", body)
    assert status == 409 and replay["error"] == "media_replay_result_unavailable"
    assert replay["effect_uncertain"] is False
    assert replay["reservation_id"] == first["reservation_id"]
    assert len(calls) == 1

    _publish_served(app, client)
    with pytest.raises(media_client.MediaClientError) as client_error:
        media_client.invoke(
            app.vault.root, service="music", model="ACE-Step/acestep-v15-xl-sft",
            params={"prompt": "one stable HTTP round"},
            output_dir=tmp_path / "http-media", filename_stem="http-round",
            request_id="http-person-round-01",
        )
    assert client_error.value.status == 409
    assert client_error.value.code == "media_replay_result_unavailable"
    assert client_error.value.effect_uncertain is False
    assert client_error.value.reservation_id == first["reservation_id"]
    assert client_error.value.retryable is False
    assert len(calls) == 1
    with pytest.raises(media_client.MediaClientError) as conflict:
        media_client.invoke(
            app.vault.root, service="music", model="ACE-Step/acestep-v15-xl-sft",
            params={"prompt": "different payload under one request ID"},
            output_dir=tmp_path / "http-media", filename_stem="http-round",
            request_id="http-person-round-01",
        )
    assert conflict.value.status == 409
    assert conflict.value.code == "media_transition_conflict"
    assert conflict.value.reservation_id == first["reservation_id"]
    assert conflict.value.transition == "reserve"
    assert conflict.value.recorded_transition == "different request"
    assert conflict.value.retryable is False
    assert len(calls) == 1


def test_media_client_enforces_core_required_and_proxies_live_core(served, media_env, tmp_path, monkeypatch):
    app, client, _ = served

    # No connection record yet -> CORE_REQUIRED
    with pytest.raises(media_client.MediaClientError, match="CORE_REQUIRED"):
        media_client.list_models(app.vault.root)

    _publish_served(app, client)
    monkeypatch.setattr(
        media_router, "_send_http",
        lambda url, ct, body, key, timeout: {
            "video_url": "https://cdn.example/c2.mp4",
            "inference_status": {"cost": 0.0225},
        },
    )
    monkeypatch.setattr(media_router, "_download_bytes", lambda url, timeout=180.0: b"CLIP2")

    models = media_client.list_models(app.vault.root, service="video")
    assert models["count"] == 21
    est = media_client.estimate(
        app.vault.root, service="music", model="ACE-Step/acestep-v15-xl-sft",
        params={"prompt": "Ambient drone", "duration": 30, "instrumental": True},
    )
    assert est["estimate_usd"] == pytest.approx(0.03)

    inv = media_client.invoke(
        app.vault.root, service="video",
        model="FastVideo/FastWan2.2-TI2V-5B-FullAttn-Diffusers",
        params={"prompt": "Particles"}, output_dir=str(tmp_path / "via_client"),
        filename_stem="shot",
    )
    assert Path(inv["primary_path"]).read_bytes() == b"CLIP2"

    # Non-loopback URL in connection record is refused
    rec = connection.load(app.vault.root)
    assert rec is not None
    connection.publish(
        app.vault.root, url="http://192.168.1.55:9999", token=rec["token"],
        pid=rec["pid"], protocol_version="1", secret_source="test",
        process_start=rec.get("process_start"),
    )
    with pytest.raises(media_client.MediaClientError, match="loopback"):
        media_client.list_models(app.vault.root)


def test_cli_media_subcommands_delegate_to_core_client(served, media_env, capsys):
    app, client, _ = served
    _publish_served(app, client)

    rc = cli.main(["--vault", str(app.vault.root), "media", "models", "--service", "music"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert [m["model_id"] for m in payload["models"]] == ["ACE-Step/acestep-v15-xl-sft"]

    rc2 = cli.main([
        "--vault", str(app.vault.root), "media", "estimate",
        "--service", "video", "--model", "Lightricks/LTX-2.3-Fast",
        "--params", json.dumps({"prompt": "Orbit", "duration": 6, "resolution": "1280x720"}),
    ])
    assert rc2 == 0
    est = json.loads(capsys.readouterr().out)
    assert est["estimate_usd"] == pytest.approx(0.18)

    # Non-object --params rejected cleanly by CLI
    rc3 = cli.main([
        "--vault", str(app.vault.root), "media", "estimate",
        "--service", "video", "--model", "Lightricks/LTX-2.3-Fast",
        "--params", "[]",
    ])
    assert rc3 == 1


def test_cli_media_invoke_preserves_structured_uncertainty_fields(
        served, media_env, capsys, monkeypatch):
    app, _, _ = served
    seen = {}

    def uncertain(vault_root, **kwargs):
        seen.update(kwargs)
        raise media_client.MediaClientError(
            "media_outcome_uncertain", code="media_outcome_uncertain", status=409,
            effect_uncertain=True, reservation_id="reservation-17",
            transition="settle", retryable=False,
        )

    monkeypatch.setattr(media_client, "invoke", uncertain)
    rc = cli.main([
        "--vault", str(app.vault.root), "media", "invoke",
        "--service", "music", "--model", "ACE-Step/acestep-v15-xl-sft",
        "--output-dir", str(app.vault.root / "generated"),
        "--request-id", "cli-round-17",
    ])
    assert rc == 1 and seen["request_id"] == "cli-round-17"
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "error": "media_outcome_uncertain", "detail": "media_outcome_uncertain",
        "effect_uncertain": True, "reservation_id": "reservation-17",
        "transition": "settle", "retryable": False,
    }


def test_media_client_timeout_is_not_core_required_and_app_rejects_bad_max_cost(served, media_env, tmp_path, monkeypatch):
    app, client, _ = served
    _publish_served(app, client)

    # App rejects boolean or non-finite max_cost_usd with HTTP 400
    status, _ = client.post("/api/media/invoke", {
        "service": "video", "model": "FastVideo/FastWan2.2-TI2V-5B-FullAttn-Diffusers",
        "params": {"prompt": "Hi"}, "output_dir": str(tmp_path / "o"), "max_cost_usd": True,
    })
    assert status == 400

    # TimeoutError during invoke must NOT be misclassified as CORE_REQUIRED (avoids retry double-charge)
    class _SlowOpener:
        def open(self, req, timeout=None):
            raise TimeoutError("timed out waiting on video generation")

    monkeypatch.setattr(media_client, "_loopback_opener", lambda: _SlowOpener())
    with pytest.raises(media_client.MediaClientError) as exc_info:
        media_client.invoke(
            app.vault.root, service="video",
            model="FastVideo/FastWan2.2-TI2V-5B-FullAttn-Diffusers",
            params={"prompt": "Slow"}, output_dir=str(tmp_path / "o"),
        )
    assert exc_info.value.code == "media_timeout"


def test_core_review_routes_need_a_token_and_proxy_the_review_router(served, media_env, tmp_path, monkeypatch):
    app, client, _ = served
    from resource_librarian import review_router
    png = tmp_path / "f.png"
    png.write_bytes(b"\x89PNG" + b"x" * 50)
    body = {"model": "Qwen/Qwen3-VL-30B-A3B-Instruct", "prompt": "describe", "images": [str(png)],
            "max_cost_usd": 0.05}
    assert client.post("/api/review/vision", body, token=False)[0] == 403

    monkeypatch.setattr(media_router, "_send_http", lambda url, ct, b, key, timeout: {
        "choices": [{"message": {"content": "a plot"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 400, "completion_tokens": 5, "estimated_cost": 0.0001}})
    status, out = client.post("/api/review/vision", body)
    assert status == 200 and out["text"] == "a plot" and "sk-core-proxy-secret-4242" not in json.dumps(out)

    status, err = client.post("/api/review/vision", {**body, "max_cost_usd": None})
    assert status == 400 and "max_cost_usd" in str(err)
    status, err = client.post("/api/review/vision", {**body, "images": "nope"})
    assert status == 400
    status, err = client.post("/api/review/voice", {"audio": str(png), "name": "n"})
    assert status == 400 and "confirm_upload" in str(err)
