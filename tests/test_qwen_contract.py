"""Qwen3-TTS: the request names the voice and the format the way the live API reads them (2 December)."""
from __future__ import annotations

from resource_librarian import media_router
from resource_librarian import service_adapters as sa


def test_qwen_body_uses_voice_and_response_format():
    body, _ = sa.tts_request("deepinfra", "Qwen/Qwen3-TTS", "Hello there.", voice="vid123")
    assert body == {"input": "Hello there.", "response_format": "mp3", "voice": "vid123"}


def test_router_accepts_voice_and_a_format_alias_for_qwen():
    req, _, _ = media_router._build_request(
        "tts", "Qwen/Qwen3-TTS", {"text": "Hi.", "voice": "vid123", "output_format": "wav"})
    assert req.fields["voice"] == "vid123" and req.fields["response_format"] == "wav" and "voice_id" not in req.fields
