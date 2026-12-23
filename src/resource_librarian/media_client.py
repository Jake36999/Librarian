"""Thin loopback client for Librarian Core's key-safe DeepInfra media router.

Holds zero credentials and opens zero vault files or SQLite databases.  Every
call discovers the vault's active Core through its owner-only connection record
(`connection.load`), checks PID liveness and loopback address, and authenticates
with `X-Librarian-Token`.  A future standalone video-production MCP server can
wrap these three functions directly without touching keys or vault internals.
"""
from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Mapping

from . import connection, process_identity

DEFAULT_TIMEOUT = 660.0


class MediaClientError(RuntimeError):
    """Core is unavailable or rejected a media-router request."""

    def __init__(self, message: str, *, code: str = "media_error", status: int = 0,
                 effect_uncertain: bool | None = None, reservation_id: str = "",
                 transition: str = "", recorded_transition: str = "",
                 retryable: bool | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.status = status
        self.effect_uncertain = effect_uncertain
        self.reservation_id = reservation_id
        self.transition = transition
        self.recorded_transition = recorded_transition
        self.retryable = retryable


def _resolve_core(vault_root: str | Path) -> tuple[str, str]:
    root = Path(vault_root).expanduser().resolve()
    record = connection.load(root)
    if record is None:
        raise MediaClientError(
            f"CORE_REQUIRED: no Librarian Core is running for {root}",
            code="CORE_REQUIRED",
        )
    pid = int(record.get("pid") or 0)
    if not process_identity.is_alive(pid, record.get("process_start")):
        raise MediaClientError(
            f"CORE_REQUIRED: the Core recorded for {root} is no longer running",
            code="CORE_REQUIRED",
        )
    url = str(record.get("url") or "").rstrip("/")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "::1", "localhost"):
        raise MediaClientError(
            "CORE_REQUIRED: recorded Core is not on a loopback address; refusing to connect",
            code="CORE_REQUIRED",
        )
    token = str(record.get("token") or "")
    return url, token


def _loopback_opener() -> urllib.request.OpenerDirector:
    # Bypass system HTTP_PROXY/HTTPS_PROXY for strictly validated loopback Core calls.
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _request(vault_root: str | Path, method: str, path: str,
             payload: Mapping[str, Any] | None = None, *,
             timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
    base_url, token = _resolve_core(vault_root)
    data = json.dumps(dict(payload), ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"X-Librarian-Token": token, "Origin": base_url}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base_url + path, data=data, method=method, headers=headers)
    try:
        with _loopback_opener().open(req, timeout=timeout) as resp:
            out = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read().decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            body = {}
        detail = str((body or {}).get("error") or (body or {}).get("detail") or exc)[:400]
        structured_outcome = (isinstance(body, dict) and
                              ("effect_uncertain" in body or
                               (body.get("reservation_id") and body.get("transition"))))
        code = (str(body.get("error") or "media_rejected") if structured_outcome else
                ("CORE_REQUIRED" if exc.code in (403, 503) else "media_rejected"))
        raise MediaClientError(
            detail, code=code, status=exc.code,
            effect_uncertain=body.get("effect_uncertain") if structured_outcome else None,
            reservation_id=str(body.get("reservation_id") or "") if structured_outcome else "",
            transition=str(body.get("transition") or "") if structured_outcome else "",
            recorded_transition=str(body.get("recorded_transition") or "")
            if structured_outcome else "",
            retryable=body.get("retryable") if structured_outcome else None,
        ) from exc
    except TimeoutError as exc:
        raise MediaClientError(
            f"media_timeout: timed out waiting for Core after {timeout:.0f}s "
            "(the paid provider call may still be running in Core — do not blindly retry)",
            code="media_timeout",
        ) from exc
    except http.client.HTTPException as exc:
        raise MediaClientError(
            f"media_error: Core HTTP connection interrupted ({str(exc)[:200]})",
            code="media_error",
        ) from exc
    except (OSError, ValueError) as exc:
        raise MediaClientError(
            f"CORE_REQUIRED: could not reach active Core ({str(exc)[:200]})",
            code="CORE_REQUIRED",
        ) from exc
    if not isinstance(out, dict):
        raise MediaClientError("Core returned an unexpected non-object response")
    return out


def list_models(vault_root: str | Path, *, service: str = "",
                timeout: float = 30.0) -> dict[str, Any]:
    query = f"?service={urllib.parse.quote(service)}" if service else ""
    return _request(vault_root, "GET", f"/api/media/models{query}", timeout=timeout)


def estimate(vault_root: str | Path, *, service: str, model: str,
             params: Mapping[str, Any] | None = None,
             files: Mapping[str, str] | None = None,
             timeout: float = 30.0) -> dict[str, Any]:
    body: dict[str, Any] = {
        "service": service, "model": model, "params": dict(params or {}),
    }
    if files:
        body["files"] = dict(files)
    return _request(vault_root, "POST", "/api/media/estimate", body, timeout=timeout)


def vision(vault_root: str | Path, *, model: str, prompt: str, images: list[str], system: str = "",
           max_tokens: int = 1500, max_cost_usd: float, timeout: float = 330.0) -> dict[str, Any]:
    """Frames + prompt -> text through Core's key-held vision route."""
    return _request(vault_root, "POST", "/api/review/vision", {
        "model": model, "prompt": prompt, "images": list(images), "system": system,
        "max_tokens": max_tokens, "max_cost_usd": float(max_cost_usd)}, timeout=timeout)


def transcribe(vault_root: str | Path, *, model: str, audio: str | Path, language: str = "",
               duration_hint_s: float = 0.0, max_cost_usd: float, timeout: float = 630.0) -> dict[str, Any]:
    """One audio file -> text and segments through Core's key-held transcription route."""
    return _request(vault_root, "POST", "/api/review/transcribe", {
        "model": model, "audio": str(audio), "language": language,
        "duration_hint_s": float(duration_hint_s), "max_cost_usd": float(max_cost_usd)}, timeout=timeout)


def create_voice(vault_root: str | Path, *, audio: str | Path, name: str, description: str = "",
                 confirm_upload: bool = False, timeout: float = 150.0) -> dict[str, Any]:
    """Upload one voice sample and return its voice_id. Needs confirm_upload=True."""
    return _request(vault_root, "POST", "/api/review/voice", {
        "audio": str(audio), "name": name, "description": description,
        "confirm_upload": bool(confirm_upload)}, timeout=timeout)


def invoke(vault_root: str | Path, *, service: str, model: str,
           params: Mapping[str, Any] | None = None,
           files: Mapping[str, str] | None = None,
           output_dir: str | Path,
           filename_stem: str = "",
           max_cost_usd: float | None = None,
           request_id: str = "",
           timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
    body: dict[str, Any] = {
        "service": service,
        "model": model,
        "params": dict(params or {}),
        "output_dir": str(output_dir),
    }
    if files:
        body["files"] = dict(files)
    if filename_stem:
        body["filename_stem"] = filename_stem
    if request_id:
        body["request_id"] = request_id
    if max_cost_usd is not None:
        body["max_cost_usd"] = float(max_cost_usd)
    return _request(vault_root, "POST", "/api/media/invoke", body, timeout=timeout)
