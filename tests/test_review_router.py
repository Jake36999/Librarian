"""Core's review calls: vision, transcription and voice creation are key-held, capped and priced."""
from __future__ import annotations

import json

import pytest

from resource_librarian import media_router, review_router

from tests.test_media_router import media_env  # noqa: F401

VL = "Qwen/Qwen3-VL-30B-A3B-Instruct"
ASR = "openai/whisper-large-v3-turbo"
KEY = "sk-secret-media-token-9999"


def _png(tmp_path, name="f.png", size=1000):
    p = tmp_path / name
    p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * size)
    return str(p)


def _chat(text="all clear", cost=0.0004):
    def send(url, ctype, body, key, timeout):
        send.calls.append((url, ctype, json.loads(body) if ctype == "application/json" else body, key))
        return {"choices": [{"message": {"content": text}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 900, "completion_tokens": 20, "estimated_cost": cost}}
    send.calls = []
    return send


def test_vision_sends_frames_as_data_urls_and_settles_the_reported_cost(vault, media_env, tmp_path):
    send = _chat()
    out = review_router.vision(vault, model=VL, prompt="Is any text overlapping?",
                               images=[_png(tmp_path), _png(tmp_path, "g.png")],
                               system="You are a QA reviewer.", max_cost_usd=0.05, send=send)
    url, ctype, body, key = send.calls[0]
    assert url.endswith("/chat/completions") and key == KEY
    parts = body["messages"][1]["content"]
    assert [p["type"] for p in parts] == ["text", "image_url", "image_url"]
    assert parts[1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert body["messages"][0]["role"] == "system" and body["temperature"] == 0
    assert out["text"] == "all clear" and out["image_count"] == 2
    assert out["cost_usd"] == pytest.approx(0.0004)
    assert media_router.spent() == pytest.approx(0.0004)
    assert KEY not in json.dumps(out)


def test_vision_refuses_without_a_ceiling_or_when_estimate_exceeds_it(vault, media_env, tmp_path):
    send = _chat()
    img = _png(tmp_path)
    for bad in (None, 0, -1, True):
        with pytest.raises(media_router.MediaNotSent, match="max_cost_usd"):
            review_router.vision(vault, model=VL, prompt="p", images=[img], max_cost_usd=bad, send=send)
    with pytest.raises(media_router.MediaNotSent, match="exceeds per-call"):
        review_router.vision(vault, model=VL, prompt="p", images=[img] * 40, max_tokens=4000,
                             max_cost_usd=0.001, send=send)
    assert send.calls == [] and media_router.spent() == 0.0


def test_vision_refuses_unpriced_unbound_models_and_bad_inputs(vault, media_env, tmp_path):
    send = _chat()
    img = _png(tmp_path)
    with pytest.raises(media_router.MediaNotSent):
        review_router.vision(vault, model="Qwen/Qwen3.5-397B-A17B", prompt="p", images=[img],
                             max_cost_usd=1, send=send)      # bound, but no reviewed price
    with pytest.raises(media_router.MediaNotSent):
        review_router.vision(vault, model="nobody/model", prompt="p", images=[img], max_cost_usd=1, send=send)
    txt = tmp_path / "x.txt"
    txt.write_text("no")
    with pytest.raises(media_router.MediaNotSent, match="png, jpg or webp"):
        review_router.vision(vault, model=VL, prompt="p", images=[str(txt)], max_cost_usd=1, send=send)
    with pytest.raises(media_router.MediaNotSent, match="at most"):
        review_router.vision(vault, model=VL, prompt="p", images=[img] * 49, max_cost_usd=1, send=send)
    with pytest.raises(media_router.MediaNotSent, match="not found"):
        review_router.vision(vault, model=VL, prompt="p", images=[str(tmp_path / "gone.png")],
                             max_cost_usd=1, send=send)
    assert send.calls == []


def test_vision_failure_after_dispatch_keeps_the_estimate_as_liability(vault, media_env, tmp_path):
    def boom(url, ctype, body, key, timeout):
        raise media_router.MediaRouterError(f"dropped {key}")
    with pytest.raises(media_router.MediaRouterError) as err:
        review_router.vision(vault, model=VL, prompt="p", images=[_png(tmp_path)], max_cost_usd=1, send=boom)
    assert KEY not in str(err.value)
    assert media_router.spent() > 0.0


def test_vision_not_sent_failure_releases_the_reservation(vault, media_env, tmp_path):
    def refused(url, ctype, body, key, timeout):
        raise media_router.MediaNotSent("DeepInfra HTTP 400: bad image")
    with pytest.raises(media_router.MediaNotSent):
        review_router.vision(vault, model=VL, prompt="p", images=[_png(tmp_path)], max_cost_usd=1, send=refused)
    assert media_router.spent() == 0.0


def test_vision_respects_the_shared_cap(vault, media_env, tmp_path, monkeypatch):
    monkeypatch.setattr(media_router, "cap_usd", lambda v=None: 0.0001)
    with pytest.raises(media_router.MediaNotSent, match="cap"):
        review_router.vision(vault, model=VL, prompt="p", images=[_png(tmp_path)], max_cost_usd=1, send=_chat())


def test_transcribe_posts_multipart_audio_and_returns_segments(vault, media_env, tmp_path):
    audio = tmp_path / "n.mp3"
    audio.write_bytes(b"ID3" + b"a" * 4000)
    seen = {}

    def send(url, ctype, body, key, timeout):
        seen.update(url=url, ctype=ctype, body=body)
        return {"text": "hello world", "language": "en", "input_length_ms": 3000,
                "segments": [{"start": 0.0, "end": 1.2, "text": " hello"}, {"start": 1.2, "end": 3.0, "text": "world"}],
                "inference_status": {"cost": 0.00001}}

    out = review_router.transcribe(vault, model=ASR, audio_path=str(audio), language="en",
                                   max_cost_usd=0.01, send=send)
    assert seen["url"].endswith("/v1/inference/" + ASR)
    assert seen["ctype"].startswith("multipart/form-data") and b'name="audio"' in seen["body"]
    assert b'name="language"' in seen["body"]
    assert out["text"] == "hello world" and out["segments"][0] == {"start": 0.0, "end": 1.2, "text": "hello"}
    assert out["cost_usd"] == pytest.approx(0.00001)


def test_transcribe_rejects_bad_audio_language_and_empty_replies(vault, media_env, tmp_path):
    audio = tmp_path / "n.wav"
    audio.write_bytes(b"RIFF" + b"a" * 100)
    nope = tmp_path / "n.exe"
    nope.write_bytes(b"x")
    send = lambda *a: {"text": ""}
    with pytest.raises(media_router.MediaNotSent, match="audio must be"):
        review_router.transcribe(vault, model=ASR, audio_path=str(nope), max_cost_usd=1, send=send)
    with pytest.raises(media_router.MediaNotSent, match="language"):
        review_router.transcribe(vault, model=ASR, audio_path=str(audio), language="en; rm", max_cost_usd=1, send=send)
    with pytest.raises(media_router.MediaNotSent):
        review_router.transcribe(vault, model="mystery/asr", audio_path=str(audio), max_cost_usd=1, send=send)
    with pytest.raises(media_router.MediaRouterError, match="no text"):
        review_router.transcribe(vault, model=ASR, audio_path=str(audio), max_cost_usd=1, send=send)


def test_create_voice_needs_confirmation_and_returns_only_the_voice_record(vault, media_env, tmp_path):
    sample = tmp_path / "me.wav"
    sample.write_bytes(b"RIFF" + b"a" * 2000)
    seen = {}

    def send(url, ctype, body, key, timeout):
        seen.update(url=url, body=body, key=key)
        return {"user_id": "gh:1", "voice_id": "abcd1234", "name": "Alex", "description": "d", "created_at": 1}

    with pytest.raises(media_router.MediaNotSent, match="confirm_upload"):
        review_router.create_voice(vault, audio_path=str(sample), name="Alex", send=send)
    assert seen == {}
    out = review_router.create_voice(vault, audio_path=str(sample), name="Alex", description="d",
                                     confirm_upload=True, send=send)
    assert out["voice_id"] == "abcd1234" and "user_id" not in out
    assert seen["url"] == review_router.VOICE_ENDPOINT and seen["key"] == KEY
    assert b'name="name"' in seen["body"] and b'name="files"' in seen["body"]
    assert KEY not in json.dumps(out)


def test_create_voice_rejects_wrong_format_size_and_missing_id(vault, media_env, tmp_path):
    ogg = tmp_path / "v.ogg"
    ogg.write_bytes(b"x")
    big = tmp_path / "big.wav"
    big.write_bytes(b"x" * (review_router.MAX_VOICE_SAMPLE_BYTES + 1))
    ok = tmp_path / "ok.wav"
    ok.write_bytes(b"x" * 100)
    send = lambda *a: {"name": "no id"}
    with pytest.raises(media_router.MediaNotSent, match="mp3 or wav"):
        review_router.create_voice(vault, audio_path=str(ogg), name="n", confirm_upload=True, send=send)
    with pytest.raises(media_router.MediaNotSent, match="MB"):
        review_router.create_voice(vault, audio_path=str(big), name="n", confirm_upload=True, send=send)
    with pytest.raises(media_router.MediaNotSent, match="name"):
        review_router.create_voice(vault, audio_path=str(ok), name=" ", confirm_upload=True, send=send)
    with pytest.raises(media_router.MediaRouterError, match="voice_id"):
        review_router.create_voice(vault, audio_path=str(ok), name="n", confirm_upload=True, send=send)
