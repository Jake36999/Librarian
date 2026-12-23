"""Key-safe vision, transcription and voice-creation calls for video review.

The same contract as `media_router`: Librarian Core is the only holder of the DeepInfra key,
every paid call must carry a caller ceiling, is reserved against the shared spend cap before
it is sent, and is settled from the provider's own reported cost.  Models are limited to
reviewed bindings (`ocr` rows are the reviewed vision-chat contract; `stt` rows are the
reviewed transcription contract) that also have a published price in this file, so a call is
never sent without an estimate.

  vision      frames + a prompt -> text           (OpenAI-compatible chat, images as data: URLs)
  transcribe  one audio file    -> text + segments (DeepInfra native inference, multipart)
  create_voice one voice sample -> voice_id        (DeepInfra /v1/voices/add, multipart)
"""
from __future__ import annotations

import base64
import json
import math
import mimetypes
import re
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from . import media_router, service_routes
from .media_router import MediaNotSent, MediaRouterError
from .service_adapters import ServiceContractError, require_binding
from .vault import Vault

# USD per million tokens (input, output). Published figures from the model cards; a model with
# no entry here is refused rather than sent without an estimate.
VISION_PRICES: dict[str, tuple[float, float]] = {
    "Qwen/Qwen3-VL-30B-A3B-Instruct": (0.15, 0.60),
    "meta-llama/Llama-4-Scout-17B-16E-Instruct": (0.10, 0.30),
    "google/gemma-3-4b-it": (0.05, 0.10),
}
def stt_price_per_second(model: str, *, provider: str = "deepinfra") -> float:
    """USD per second of audio for a speech-to-text model, from the reviewed service pack.

    One price source for both transcription paths (chat dictation in `stt.py` and this
    router), replacing the fixed table and the dictation fallback. A model
    with no current price is refused rather than sent without an estimate."""
    from .service_adapters import ServiceContractError, binding
    contract = binding("stt", provider, model).expectation
    if contract is None or contract.price_estimate_usd is None or contract.price_unit != "per_second":
        raise MediaNotSent(f"{model} has no reviewed transcription price")
    if not contract.price_is_current():
        raise MediaNotSent(f"price evidence for {model!r} is stale or expired; refresh the "
                           "service expectation pack before spending")
    return float(contract.price_estimate_usd)
MAX_IMAGES = 48
MAX_IMAGE_BYTES = 3 * 1024 * 1024
MAX_TOTAL_IMAGE_BYTES = 24 * 1024 * 1024
TOKENS_PER_IMAGE_BOUND = 1500          # conservative per-frame bound used only for the estimate
MAX_OUTPUT_TOKENS = 6000
AUDIO_BYTES_PER_SECOND_BOUND = 16000   # 128 kbps mp3; wav is larger so this over-estimates (safe)
MAX_AUDIO_BYTES = 200 * 1024 * 1024
MAX_VOICE_SAMPLE_BYTES = 10 * 1024 * 1024
VOICE_ENDPOINT = "https://api.deepinfra.com/v1/voices/add"
VOICE_FILE_FIELD = "files"   # live API: 422 "body.files required" when the docs' `audio` field was sent (2026-12-02)
_IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}
_AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".flac", ".ogg", ".opus", ".aac", ".webm"}
_VOICE_EXTS = {".mp3", ".wav"}
TIMEOUTS = {"vision": 300.0, "stt": 600.0, "voice": 120.0}


def _ceiling(value: Any) -> float:
    if value is None:
        raise MediaNotSent("max_cost_usd is required for review calls")
    ceiling = media_router._finite_nonneg(value, "max_cost_usd")
    if ceiling <= 0.0:
        raise MediaNotSent("max_cost_usd must be greater than zero")
    return ceiling


def _route(vault: Vault, kind: str, model: str) -> tuple[service_routes.ServiceRoute, str]:
    try:
        route = service_routes.resolve_media_host(vault, kind, model)
    except service_routes.ServiceRouteError as exc:
        raise MediaNotSent(str(exc)) from exc
    import os
    key = os.environ.get(route.key_env, "")
    if not key:
        raise MediaNotSent(f"{route.key_env} is not set in Librarian Core (Settings -> Connections)")
    return route, key


def _run_paid(vault: Vault, route: service_routes.ServiceRoute, key: str, *, service: str,
              model: str, estimate: float, ceiling: float,
              call: Callable[[], dict[str, Any]]) -> tuple[dict[str, Any], str, float]:
    """Reserve -> send -> return (raw, reservation id, spent before). The caller settles."""
    if estimate > ceiling + 1e-12:
        raise MediaNotSent(f"estimated cost ${estimate:.4f} exceeds per-call max_cost_usd (${ceiling:.4f})")
    limit = media_router.cap_usd(vault)
    rid, so_far = media_router.reserve(estimate, service, model, limit=limit, vault=vault)
    dispatched = False
    try:
        def _call() -> dict[str, Any]:
            nonlocal dispatched
            dispatched = True
            return call()
        raw = service_routes.run_media(vault, route, _call)
    except BaseException as exc:
        clean = media_router._scrub(f"{type(exc).__name__}: {exc}", key)
        if isinstance(exc, MediaNotSent) or not dispatched:
            media_router.release(rid, clean, vault=vault)
        else:
            media_router.settle(rid, estimate, outcome="unknown", vault=vault)
        if isinstance(exc, service_routes.ServiceRouteError):
            raise (MediaNotSent if not dispatched else MediaRouterError)(media_router._scrub(str(exc), key)) from exc
        if isinstance(exc, MediaNotSent):
            raise MediaNotSent(media_router._scrub(str(exc), key)) from exc
        if isinstance(exc, MediaRouterError):
            raise MediaRouterError(media_router._scrub(str(exc), key)) from exc
        raise
    return raw, rid, so_far


def _reported_cost(raw: Mapping[str, Any]) -> float | None:
    """The provider's own cost: `usage.estimated_cost` (chat) or `inference_status.cost` (native)."""
    for holder in (raw.get("usage"), raw.get("inference_status")):
        if isinstance(holder, Mapping):
            for field in ("estimated_cost", "cost"):
                value = holder.get(field)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    number = float(value)
                    if math.isfinite(number) and number >= 0.0:
                        return number
    return None


# ------------------------------------------------------------------ vision

def vision_estimate(model: str, *, prompt: str, system: str, image_count: int, max_tokens: int) -> float:
    if model not in VISION_PRICES:
        raise MediaNotSent(f"{model} has no reviewed vision price; choose one of {', '.join(sorted(VISION_PRICES))}")
    price_in, price_out = VISION_PRICES[model]
    tokens_in = image_count * TOKENS_PER_IMAGE_BOUND + (len(prompt) + len(system)) // 3 + 50
    return (tokens_in * price_in + max_tokens * price_out) / 1_000_000


def _load_images(vault: Vault, paths: Sequence[str]) -> list[str]:
    if not paths:
        raise MediaNotSent("vision needs at least one image")
    if len(paths) > MAX_IMAGES:
        raise MediaNotSent(f"vision takes at most {MAX_IMAGES} images per call")
    urls: list[str] = []
    total = 0
    for index, raw in enumerate(paths):
        fpath = media_router._validate_upload_file(f"images[{index}]", str(raw), vault)
        mime = _IMAGE_TYPES.get(fpath.suffix.lower())
        if mime is None:
            raise MediaNotSent(f"images[{index}] must be png, jpg or webp, not {fpath.suffix!r}")
        data = fpath.read_bytes()
        if len(data) > MAX_IMAGE_BYTES:
            raise MediaNotSent(f"images[{index}] is {len(data)} bytes; the limit is {MAX_IMAGE_BYTES}")
        total += len(data)
        if total > MAX_TOTAL_IMAGE_BYTES:
            raise MediaNotSent(f"the images together exceed {MAX_TOTAL_IMAGE_BYTES} bytes")
        urls.append(f"data:{mime};base64," + base64.b64encode(data).decode("ascii"))
    return urls


def vision(vault: Vault, *, model: str, prompt: str, images: Sequence[str], system: str = "",
           max_tokens: int = 1500, max_cost_usd: float | None = None,
           send: Callable[[str, str, bytes, str, float], dict[str, Any]] | None = None) -> dict[str, Any]:
    """Ask a reviewed vision model about frames. Returns its text, usage and the settled cost."""
    ceiling = _ceiling(max_cost_usd)
    prompt = str(prompt or "").strip()
    if not prompt:
        raise MediaNotSent("vision needs a prompt")
    max_tokens = int(max_tokens)
    if not 1 <= max_tokens <= MAX_OUTPUT_TOKENS:
        raise MediaNotSent(f"max_tokens must be between 1 and {MAX_OUTPUT_TOKENS}")
    try:
        require_binding("ocr", "deepinfra", model)
    except ServiceContractError as exc:
        raise MediaNotSent(str(exc)) from exc
    estimate = vision_estimate(model, prompt=prompt, system=system, image_count=len(images), max_tokens=max_tokens)
    urls = _load_images(vault, images)
    route, key = _route(vault, "vision", model)
    messages: list[dict[str, Any]] = []
    if system:
        messages.append({"role": "system", "content": str(system)})
    messages.append({"role": "user", "content": [
        {"type": "text", "text": prompt},
        *({"type": "image_url", "image_url": {"url": url}} for url in urls),
    ]})
    body = json.dumps({"model": model, "temperature": 0, "max_tokens": max_tokens, "messages": messages},
                      ensure_ascii=False, allow_nan=False).encode("utf-8")
    from .adapters.openai_chat import chat_url
    url = chat_url(route.base_url)
    raw, rid, so_far = _run_paid(
        vault, route, key, service="vision", model=model, estimate=estimate, ceiling=ceiling,
        call=lambda: (send or media_router._send_http)(url, "application/json", body, key, TIMEOUTS["vision"]))
    usage = raw.get("usage") if isinstance(raw.get("usage"), Mapping) else {}
    cost = _reported_cost(raw)
    if cost is None:
        price_in, price_out = VISION_PRICES[model]
        tin, tout = usage.get("prompt_tokens"), usage.get("completion_tokens")
        cost = ((float(tin) * price_in + float(tout) * price_out) / 1_000_000
                if isinstance(tin, (int, float)) and isinstance(tout, (int, float)) else estimate)
    media_router.settle(rid, cost, outcome="charged")
    try:
        choice = raw["choices"][0]
        text = str(choice["message"]["content"] or "").strip()
    except (KeyError, IndexError, TypeError) as exc:
        raise MediaRouterError(f"vision returned an unexpected reply (charged ${cost:.4f}): {str(raw)[:200]}") from exc
    return {
        "service": "vision", "model": model, "text": text,
        "finish_reason": choice.get("finish_reason"),
        "usage": {k: usage.get(k) for k in ("prompt_tokens", "completion_tokens", "total_tokens") if k in usage},
        "image_count": len(urls), "estimate_usd": round(estimate, 6), "cost_usd": round(cost, 6),
        "spent_usd": round(so_far + cost, 6), "cap_usd": media_router.cap_usd(vault),
    }


# ------------------------------------------------------------------ transcription

def stt_estimate(model: str, *, audio_bytes: int, duration_hint_s: float) -> float:
    per_second = stt_price_per_second(model)
    seconds = max(float(duration_hint_s or 0.0), audio_bytes / AUDIO_BYTES_PER_SECOND_BOUND)
    return seconds * per_second


def transcribe(vault: Vault, *, model: str, audio_path: str, language: str = "",
               duration_hint_s: float = 0.0, max_cost_usd: float | None = None,
               send: Callable[[str, str, bytes, str, float], dict[str, Any]] | None = None) -> dict[str, Any]:
    """Transcribe one audio file with a reviewed speech-to-text model."""
    ceiling = _ceiling(max_cost_usd)
    try:
        require_binding("stt", "deepinfra", model)
    except ServiceContractError as exc:
        raise MediaNotSent(str(exc)) from exc
    fpath = media_router._validate_upload_file("audio", str(audio_path), vault)
    if fpath.suffix.lower() not in _AUDIO_EXTS:
        raise MediaNotSent(f"audio must be one of {', '.join(sorted(_AUDIO_EXTS))}, not {fpath.suffix!r}")
    size = fpath.stat().st_size
    if size > MAX_AUDIO_BYTES:
        raise MediaNotSent(f"audio is {size} bytes; the limit is {MAX_AUDIO_BYTES}")
    estimate = stt_estimate(model, audio_bytes=size, duration_hint_s=duration_hint_s)
    route, key = _route(vault, "stt", model)
    fields: dict[str, Any] = {}
    if language:
        if not re.fullmatch(r"[A-Za-z]{2,3}(-[A-Za-z]{2,4})?", language):
            raise MediaNotSent("language must be a short code such as 'en'")
        fields["language"] = language
    ctype, body = media_router._encode_multipart(fields, {"audio": str(fpath)}, vault=vault)
    url = f"{route.native_base()}/{model}"
    raw, rid, so_far = _run_paid(
        vault, route, key, service="stt", model=model, estimate=estimate, ceiling=ceiling,
        call=lambda: (send or media_router._send_http)(url, ctype, body, key, TIMEOUTS["stt"]))
    cost = _reported_cost(raw)
    if cost is None:
        length_ms = raw.get("input_length_ms")
        cost = (float(length_ms) / 1000.0 * stt_price_per_second(model)
                if isinstance(length_ms, (int, float)) and not isinstance(length_ms, bool) else estimate)
    media_router.settle(rid, cost, outcome="charged")
    segments = []
    for seg in raw.get("segments") or []:
        if isinstance(seg, Mapping) and isinstance(seg.get("start"), (int, float)) and isinstance(seg.get("end"), (int, float)):
            segments.append({"start": float(seg["start"]), "end": float(seg["end"]), "text": str(seg.get("text") or "").strip()})
    text = str(raw.get("text") or "").strip()
    if not text and segments:
        text = " ".join(s["text"] for s in segments)
    if not text:
        raise MediaRouterError(f"transcription returned no text (charged ${cost:.4f}): {str(raw)[:200]}")
    return {
        "service": "stt", "model": model, "text": text, "segments": segments,
        "language": raw.get("language"), "estimate_usd": round(estimate, 6), "cost_usd": round(cost, 6),
        "spent_usd": round(so_far + cost, 6), "cap_usd": media_router.cap_usd(vault),
    }


# ------------------------------------------------------------------ voices

def create_voice(vault: Vault, *, audio_path: str, name: str, description: str = "",
                 confirm_upload: bool = False,
                 send: Callable[[str, str, bytes, str, float], dict[str, Any]] | None = None) -> dict[str, Any]:
    """Create a cloned voice from one sample. Uploads audio to DeepInfra, so it needs explicit confirmation.

    Returns the provider's voice record (`voice_id`, name, timestamps). No spend is reserved: the
    provider documents no per-voice charge, but the call is still key-held and logged.
    """
    if confirm_upload is not True:
        raise MediaNotSent("create_voice uploads an audio sample to DeepInfra; pass confirm_upload=true to proceed")
    clean_name = str(name or "").strip()
    if not clean_name or len(clean_name) > 80:
        raise MediaNotSent("name must be 1-80 characters")
    fpath = media_router._validate_upload_file("audio", str(audio_path), vault)
    if fpath.suffix.lower() not in _VOICE_EXTS:
        raise MediaNotSent("voice samples must be mp3 or wav")
    if fpath.stat().st_size > MAX_VOICE_SAMPLE_BYTES:
        raise MediaNotSent(f"voice samples must be {MAX_VOICE_SAMPLE_BYTES // (1024 * 1024)} MB or smaller")
    route, key = _route(vault, "voice", "voices")
    fields = {"name": clean_name}
    if description:
        fields["description"] = str(description)[:300]
    ctype, body = media_router._encode_multipart(fields, {VOICE_FILE_FIELD: str(fpath)}, vault=vault)
    try:
        raw = service_routes.run_media(
            vault, route, lambda: (send or media_router._send_http)(VOICE_ENDPOINT, ctype, body, key, TIMEOUTS["voice"]))
    except service_routes.ServiceRouteError as exc:
        raise MediaNotSent(media_router._scrub(str(exc), key)) from exc
    voice_id = str(raw.get("voice_id") or "")
    if not voice_id:
        raise MediaRouterError(f"voice creation returned no voice_id: {media_router._scrub(str(raw)[:200], key)}")
    return {"voice_id": voice_id, "name": raw.get("name"), "description": raw.get("description"),
            "created_at": raw.get("created_at")}
