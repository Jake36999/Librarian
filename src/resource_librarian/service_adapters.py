"""Typed, evidence-backed adapters for non-chat model services.

Agent chat is deliberately handled by :mod:`model_invocation`.  OCR, text to
speech, speech to text, embeddings, video generation, text to music, and video
processing have different request/response contracts, so treating their model
cards as if they were chat prompts was both misleading and unsafe.  This module
is the small, declarative service boundary:

* packs contain only reviewed identifiers and fixed protocol facts;
* adapters own the request shape -- a pack cannot inject arbitrary parameters;
* a representation policy is part of an embedding namespace, so vectors
  produced with different model-card prefixes are never mixed; and
* unknown models remain selectable where legacy UX allowed them, but are
  explicitly unreviewed rather than silently treated as compatible.

The module contains no credentials, vault authority, prompt text, or transport
implementation.  Individual service modules retain their existing cost,
cache, retry, and file-handling policies.
"""
from __future__ import annotations

import hashlib
import json
import math
import urllib.parse
from dataclasses import dataclass
from datetime import date
from importlib import resources
from pathlib import Path
from typing import Any, Mapping


SERVICE_ADAPTER_ABI_VERSION = 1
SERVICE_EXPECTATION_SCHEMA_VERSION = 1
SERVICE_KINDS = frozenset({
    "ocr", "tts", "stt", "embeddings", "video", "music", "video_processing",
})
STATUSES = frozenset({"reviewed", "observed", "unreviewed", "deprecated"})
VOICE_FIELDS = frozenset({"", "preset_voice", "voice", "voice_id"})
FORMAT_FIELDS = frozenset({"", "output_format", "response_format"})
CONTENT_TYPES = frozenset({"", "application/json", "multipart/form-data"})
PRICE_UNITS = frozenset({
    "", "per_million_chars", "per_second", "per_video", "per_million_output_tokens",
    "per_million_input_tokens",
})
_SAFE_VIDEO_EXTS = frozenset({"mp4", "webm", "mov", "mkv"})


class ServiceContractError(ValueError):
    """A service cannot safely use the selected provider/model contract."""


def _compact(value: Any, limit: int = 500) -> str:
    return str(value or "").replace("\x00", "").replace("\r", " ").replace("\n", " ").strip()[:limit]


def _prefix(value: Any, limit: int = 800) -> str:
    """Retain intentional spacing in a reviewed embedding representation.

    Prefixes are fixed declarative literals, not free-form prompt templates.
    A trailing separator (for example ``"query: "``) is semantically part of
    the model-card representation and must not be erased by generic field
    normalization.
    """
    return str(value or "").replace("\x00", "").replace("\r", " ").replace("\n", " ")[:limit]


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _digest(value: Any, length: int = 16) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()[:length]


def _str_tuple(value: Any, limit: int = 80) -> tuple[str, ...]:
    if not value:
        return ()
    if not isinstance(value, (list, tuple)):
        raise ServiceContractError("expectation parameter list must be a JSON array")
    return tuple(item for item in (_compact(v, limit) for v in value) if item)


def _scalar_defaults(value: Any) -> tuple[tuple[str, Any], ...]:
    if not value:
        return ()
    if isinstance(value, tuple):
        items = value
    elif isinstance(value, Mapping):
        items = tuple(sorted(value.items()))
    else:
        raise ServiceContractError("default_params must be a JSON object")
    out: list[tuple[str, Any]] = []
    for key, val in items:
        name = _compact(key, 80)
        if not name:
            continue
        if val is not None and not isinstance(val, (str, int, float, bool)):
            raise ServiceContractError(f"default_params[{name!r}] must be a scalar value")
        out.append((name, val))
    return tuple(out)


@dataclass(frozen=True)
class ServiceAdapterDescriptor:
    id: str
    version: str
    abi_version: int
    services: tuple[str, ...]

    @property
    def fingerprint(self) -> str:
        return _digest({"id": self.id, "version": self.version, "abi": self.abi_version,
                        "services": self.services})


DESCRIPTORS: dict[str, ServiceAdapterDescriptor] = {
    "openai_vision_chat_v1": ServiceAdapterDescriptor(
        "openai_vision_chat_v1", "1", SERVICE_ADAPTER_ABI_VERSION, ("ocr",)),
    "deepinfra_inference_tts_v1": ServiceAdapterDescriptor(
        "deepinfra_inference_tts_v1", "1", SERVICE_ADAPTER_ABI_VERSION, ("tts",)),
    "deepinfra_inference_stt_v1": ServiceAdapterDescriptor(
        "deepinfra_inference_stt_v1", "1", SERVICE_ADAPTER_ABI_VERSION, ("stt",)),
    "openai_embeddings_v1": ServiceAdapterDescriptor(
        "openai_embeddings_v1", "1", SERVICE_ADAPTER_ABI_VERSION, ("embeddings",)),
    "deepinfra_inference_video_v1": ServiceAdapterDescriptor(
        "deepinfra_inference_video_v1", "1", SERVICE_ADAPTER_ABI_VERSION, ("video",)),
    "deepinfra_inference_music_v1": ServiceAdapterDescriptor(
        "deepinfra_inference_music_v1", "1", SERVICE_ADAPTER_ABI_VERSION, ("music",)),
    "deepinfra_inference_video_proc_v1": ServiceAdapterDescriptor(
        "deepinfra_inference_video_proc_v1", "1", SERVICE_ADAPTER_ABI_VERSION, ("video_processing",)),
}


@dataclass(frozen=True)
class ServiceExpectation:
    """A compact, non-executable record from the shipped service pack."""

    id: str
    version: str
    status: str
    service: str
    provider: str
    model_id: str
    adapter_id: str
    adapter_abi: int
    request_shape: str
    response_shape: str
    input_field: str = ""
    output_format: str = ""
    default_voice: str = ""
    voice_field: str = ""
    voice_required: bool = False
    format_field: str = ""
    max_input_chars: int = 0
    content_type: str = ""
    representation_version: str = ""
    document_prefix: str = ""
    query_prefix: str = ""
    dimension: int = 0
    max_input_tokens: int = 0
    price_per_million: float | None = None
    price_unit: str = ""
    price_estimate_usd: float | None = None
    default_duration_s: float = 0.0
    required_params: tuple[str, ...] = ()
    allowed_params: tuple[str, ...] = ()
    default_params: tuple[tuple[str, Any], ...] = ()
    price_as_of: str = ""
    price_expires_on: str = ""
    source_url: str = ""
    source_revision: str = ""
    l1_probe: str = ""
    fingerprint: str = ""
    # Where the price was read; provenance only, not in the fingerprint.
    price_source: str = ""

    def __post_init__(self) -> None:
        service = _compact(self.service, 40).casefold()
        if service not in SERVICE_KINDS:
            raise ServiceContractError(f"unknown service {service!r}")
        status = _compact(self.status, 40).casefold() or "unreviewed"
        if status not in STATUSES:
            raise ServiceContractError(f"unknown service expectation status {status!r}")
        if self.adapter_id not in DESCRIPTORS:
            raise ServiceContractError(f"unknown trusted service adapter {self.adapter_id!r}")
        descriptor = DESCRIPTORS[self.adapter_id]
        if self.adapter_abi != descriptor.abi_version:
            raise ServiceContractError("service expectation targets an unsupported adapter ABI")
        if service not in descriptor.services:
            raise ServiceContractError("service expectation targets an adapter for another service")
        voice_field = _compact(self.voice_field, 40)
        if voice_field not in VOICE_FIELDS:
            raise ServiceContractError(f"unsupported voice_field {voice_field!r}")
        format_field = _compact(self.format_field, 40)
        if format_field not in FORMAT_FIELDS:
            raise ServiceContractError(f"unsupported format_field {format_field!r}")
        content_type = _compact(self.content_type, 60)
        if content_type not in CONTENT_TYPES:
            raise ServiceContractError(f"unsupported content_type {content_type!r}")
        price_unit = _compact(self.price_unit, 40)
        if price_unit not in PRICE_UNITS:
            raise ServiceContractError(f"unsupported price_unit {price_unit!r}")

        object.__setattr__(self, "service", service)
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "provider", _compact(self.provider, 120).casefold() or "*")
        object.__setattr__(self, "model_id", _compact(self.model_id, 300) or "*")
        object.__setattr__(self, "request_shape", _compact(self.request_shape, 120))
        object.__setattr__(self, "response_shape", _compact(self.response_shape, 120))
        object.__setattr__(self, "input_field", _compact(self.input_field, 80))
        object.__setattr__(self, "output_format", _compact(self.output_format, 80))
        object.__setattr__(self, "default_voice", _compact(self.default_voice, 120))
        object.__setattr__(self, "voice_field", voice_field)
        object.__setattr__(self, "voice_required", bool(self.voice_required))
        object.__setattr__(self, "format_field", format_field)
        object.__setattr__(self, "max_input_chars", max(0, int(self.max_input_chars or 0)))
        object.__setattr__(self, "content_type", content_type)
        object.__setattr__(self, "representation_version",
                           _compact(self.representation_version, 120))
        object.__setattr__(self, "document_prefix", _prefix(self.document_prefix, 800))
        object.__setattr__(self, "query_prefix", _prefix(self.query_prefix, 800))
        object.__setattr__(self, "dimension", max(0, int(self.dimension or 0)))
        object.__setattr__(self, "max_input_tokens", max(0, int(self.max_input_tokens or 0)))
        if self.price_per_million is not None:
            object.__setattr__(self, "price_per_million", max(0.0, float(self.price_per_million)))
        object.__setattr__(self, "price_unit", price_unit)
        if self.price_estimate_usd is not None:
            object.__setattr__(self, "price_estimate_usd", max(0.0, float(self.price_estimate_usd)))
        object.__setattr__(self, "default_duration_s", max(0.0, float(self.default_duration_s or 0.0)))
        object.__setattr__(self, "required_params", _str_tuple(self.required_params))
        object.__setattr__(self, "allowed_params", _str_tuple(self.allowed_params))
        object.__setattr__(self, "default_params", _scalar_defaults(self.default_params))
        object.__setattr__(self, "price_as_of", _compact(self.price_as_of, 32))
        object.__setattr__(self, "price_expires_on", _compact(self.price_expires_on, 32))
        object.__setattr__(self, "source_url", _compact(self.source_url, 1_000))
        object.__setattr__(self, "source_revision", _compact(self.source_revision, 300))
        object.__setattr__(self, "l1_probe", _compact(self.l1_probe, 200))
        if not self.fingerprint:
            object.__setattr__(self, "fingerprint", _digest({
                "id": self.id, "version": self.version, "status": self.status,
                "service": self.service, "provider": self.provider, "model": self.model_id,
                "adapter": self.adapter_id, "abi": self.adapter_abi,
                "request": self.request_shape, "response": self.response_shape,
                "input": self.input_field, "format": self.output_format,
                "voice": self.default_voice, "voice_field": self.voice_field,
                "voice_required": self.voice_required, "format_field": self.format_field,
                "max_input_chars": self.max_input_chars, "content_type": self.content_type,
                "representation": self.representation_version,
                "document_prefix": self.document_prefix, "query_prefix": self.query_prefix,
                "dimension": self.dimension, "max_input_tokens": self.max_input_tokens,
                "price": self.price_per_million, "price_unit": self.price_unit,
                "price_estimate": self.price_estimate_usd,
                "default_duration_s": self.default_duration_s,
                "required_params": self.required_params,
                "allowed_params": self.allowed_params,
                "default_params": self.default_params,
                "price_as_of": self.price_as_of,
                "price_expires": self.price_expires_on, "source": self.source_url,
                "source_revision": self.source_revision, "l1_probe": self.l1_probe,
            }))

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "ServiceExpectation":
        allowed = {
            "id", "version", "status", "service", "provider", "model_id", "adapter_id",
            "adapter_abi", "request_shape", "response_shape", "input_field",
            "output_format", "default_voice", "voice_field", "voice_required",
            "format_field", "max_input_chars", "content_type",
            "representation_version", "document_prefix",
            "query_prefix", "dimension", "max_input_tokens", "price_per_million",
            "price_unit", "price_estimate_usd", "default_duration_s",
            "required_params", "allowed_params", "default_params",
            "price_as_of", "price_expires_on", "source_url", "source_revision", "l1_probe",
            "price_source",
        }
        extra = sorted(set(row) - allowed)
        if extra:
            raise ServiceContractError("unsupported service expectation field: " + ", ".join(extra))
        return cls(
            id=_compact(row.get("id"), 120) or "service-expectation",
            version=_compact(row.get("version"), 80) or "1",
            status=_compact(row.get("status"), 40) or "unreviewed",
            service=_compact(row.get("service"), 40),
            provider=_compact(row.get("provider"), 120) or "*",
            model_id=_compact(row.get("model_id"), 300) or "*",
            adapter_id=_compact(row.get("adapter_id"), 120),
            adapter_abi=int(row.get("adapter_abi") or SERVICE_ADAPTER_ABI_VERSION),
            request_shape=_compact(row.get("request_shape"), 120),
            response_shape=_compact(row.get("response_shape"), 120),
            input_field=_compact(row.get("input_field"), 80),
            output_format=_compact(row.get("output_format"), 80),
            default_voice=_compact(row.get("default_voice"), 120),
            voice_field=_compact(row.get("voice_field"), 40),
            voice_required=bool(row.get("voice_required", False)),
            format_field=_compact(row.get("format_field"), 40),
            max_input_chars=row.get("max_input_chars") or 0,
            content_type=_compact(row.get("content_type"), 60),
            representation_version=_compact(row.get("representation_version"), 120),
            document_prefix=_prefix(row.get("document_prefix"), 800),
            query_prefix=_prefix(row.get("query_prefix"), 800),
            dimension=row.get("dimension") or 0,
            max_input_tokens=row.get("max_input_tokens") or 0,
            price_per_million=row.get("price_per_million"),
            price_unit=_compact(row.get("price_unit"), 40),
            price_estimate_usd=row.get("price_estimate_usd"),
            default_duration_s=row.get("default_duration_s") or 0.0,
            required_params=_str_tuple(row.get("required_params")),
            allowed_params=_str_tuple(row.get("allowed_params")),
            default_params=_scalar_defaults(row.get("default_params")),
            price_as_of=_compact(row.get("price_as_of"), 32),
            price_expires_on=_compact(row.get("price_expires_on"), 32),
            source_url=_compact(row.get("source_url"), 1_000),
            source_revision=_compact(row.get("source_revision"), 300),
            l1_probe=_compact(row.get("l1_probe"), 200),
            price_source=_compact(row.get("price_source"), 300),
        )

    def price_is_current(self, today: date | None = None) -> bool:
        if self.price_per_million is None and self.price_estimate_usd is None:
            return False
        if not self.price_expires_on:
            return False
        try:
            expiry = date.fromisoformat(self.price_expires_on)
            return (today or date.today()) <= expiry
        except ValueError:
            return False


@dataclass(frozen=True)
class ServiceBinding:
    service: str
    provider: str
    model_id: str
    descriptor: ServiceAdapterDescriptor | None
    expectation: ServiceExpectation | None

    @property
    def reviewed(self) -> bool:
        return bool(self.expectation and self.expectation.status == "reviewed")

    @property
    def status(self) -> str:
        return self.expectation.status if self.expectation else "unreviewed"

    @property
    def adapter_id(self) -> str:
        return self.descriptor.id if self.descriptor else ""

    def summary(self) -> dict[str, Any]:
        record = self.expectation
        return {
            "service": self.service, "provider": self.provider, "model": self.model_id,
            "status": self.status, "adapter": {
                "id": self.adapter_id,
                "version": self.descriptor.version if self.descriptor else "",
                "abi": self.descriptor.abi_version if self.descriptor else 0,
            },
            "expectation_id": record.id if record else "",
            "request_shape": record.request_shape if record else "",
            "response_shape": record.response_shape if record else "",
            "source_url": record.source_url if record else "",
            "l1_probe": record.l1_probe if record else "",
        }


@dataclass(frozen=True)
class MediaRequest:
    """Transport-neutral payload produced by a typed media service adapter."""

    service: str
    provider: str
    model_id: str
    content_type: str
    fields: dict[str, Any]
    files: dict[str, str]


@dataclass(frozen=True)
class MediaResponse:
    """Normalized non-secret output parsed from a DeepInfra media response."""

    service: str
    model_id: str
    media_kind: str
    urls: tuple[str, ...] = ()
    audio_data: str = ""
    output_format: str = ""
    duration_seconds: float | None = None
    seed: int | None = None
    words: tuple[dict[str, Any], ...] = ()
    request_id: str = ""
    cost_usd: float | None = None


class ServiceAdapterRegistry:
    """Read-only registry of first-party service contracts."""

    def __init__(self, records: tuple[ServiceExpectation, ...] = ()) -> None:
        self.records = tuple(records)

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> "ServiceAdapterRegistry":
        if not isinstance(payload, Mapping):
            raise ServiceContractError("service expectation pack is an object")
        if int(payload.get("schema_version") or 0) != SERVICE_EXPECTATION_SCHEMA_VERSION:
            raise ServiceContractError(
                f"service expectation pack schema is {SERVICE_EXPECTATION_SCHEMA_VERSION}")
        rows = payload.get("records")
        if not isinstance(rows, list):
            raise ServiceContractError("service expectation pack records is a list")
        records = tuple(ServiceExpectation.from_row(row) for row in rows if isinstance(row, Mapping))
        if len(records) != len(rows):
            raise ServiceContractError("service expectation record is an object")
        ids = [row.id for row in records]
        if len(ids) != len(set(ids)):
            raise ServiceContractError("service expectation ids are unique")
        return cls(records)

    @classmethod
    def bundled(cls) -> "ServiceAdapterRegistry":
        try:
            node = resources.files("resource_librarian").joinpath(
                "standard", "service_expectations", "core.json")
            return cls.from_payload(json.loads(node.read_text(encoding="utf-8")))
        except (FileNotFoundError, ModuleNotFoundError):
            return cls()
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            # A broken evidence pack must never fabricate compatibility.
            return cls()

    def resolve(self, service: str, provider: str, model_id: str) -> ServiceBinding:
        kind = _compact(service, 40).casefold()
        if kind not in SERVICE_KINDS:
            raise ServiceContractError(f"unknown service {service!r}")
        provider_key = _compact(provider, 120).casefold()
        model = _compact(model_id, 300)
        candidates: list[tuple[tuple[int, int], ServiceExpectation]] = []
        for row in self.records:
            if row.status == "deprecated" or row.service != kind:
                continue
            provider_exact = row.provider == provider_key
            model_exact = row.model_id.casefold() == model.casefold()
            if row.provider != "*" and not provider_exact:
                continue
            if row.model_id != "*" and not model_exact:
                continue
            candidates.append(((int(provider_exact), int(model_exact)), row))
        expectation = max(candidates, key=lambda item: item[0])[1] if candidates else None
        descriptor = DESCRIPTORS.get(expectation.adapter_id) if expectation else None
        return ServiceBinding(kind, provider_key, model, descriptor, expectation)


_BUNDLED: ServiceAdapterRegistry | None = None


def registry() -> ServiceAdapterRegistry:
    global _BUNDLED
    if _BUNDLED is None:
        _BUNDLED = ServiceAdapterRegistry.bundled()
    return _BUNDLED


def binding(service: str, provider: str, model_id: str) -> ServiceBinding:
    return registry().resolve(service, provider, model_id)


def require_binding(service: str, provider: str, model_id: str) -> ServiceBinding:
    row = binding(service, provider, model_id)
    if row.descriptor is None or row.expectation is None:
        raise ServiceContractError(
            f"{provider}:{model_id} has no reviewed {service} adapter contract")
    return row


def ocr_request(provider: str, model_id: str, prompt: str, image_url: str,
                *, max_tokens: int = 4_000,
                reasoning_effort: str = "") -> tuple[dict[str, Any], ServiceBinding]:
    """Build the only OCR request shape V2 currently supports.

    `reasoning_effort` is the library's `[reasoning] ocr` (or `[reasoning.models]`)
    setting, sent as the OpenAI-compatible field; empty sends nothing. Whether OCR
    thinks is configuration, not a model-name rule in code."""
    row = binding("ocr", provider, model_id)
    if row.descriptor is not None and row.descriptor.id != "openai_vision_chat_v1":
        raise ServiceContractError("selected OCR model has a non-vision-chat adapter")
    request = {
        "model": model_id, "temperature": 0, "max_tokens": max(1, int(max_tokens)),
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": image_url}},
        ]}],
    }
    if reasoning_effort:
        request["reasoning_effort"] = reasoning_effort
    return request, row


def _check_allowed_params(model_id: str, params: Mapping[str, Any],
                          allowed: frozenset[str]) -> None:
    bad = sorted(set(params) - allowed)
    if bad:
        raise ServiceContractError(
            f"disallowed parameter(s) for {model_id}: {', '.join(bad)}")


def tts_request(provider: str, model_id: str, text: str,
                *, voice: str = "", output_format: str = "",
                extra: Mapping[str, Any] | None = None) -> tuple[dict[str, Any], ServiceBinding]:
    """Build a reviewed DeepInfra native-inference TTS body.

    This intentionally has no speculative alternate-field retry.  A provider
    schema drift is a visible adapter/probe issue, not an extra paid request.
    """
    row = require_binding("tts", provider, model_id)
    contract = row.expectation
    assert contract is not None
    if row.descriptor is None or row.descriptor.id != "deepinfra_inference_tts_v1":
        raise ServiceContractError("selected TTS model has an unsupported adapter")
    if contract.input_field not in {"text", "input"}:
        raise ServiceContractError("TTS adapter has no safe input field")
    if contract.max_input_chars > 0 and len(text) > contract.max_input_chars:
        raise ServiceContractError(
            f"{model_id} text length {len(text)} exceeds max_input_chars ({contract.max_input_chars})")
    fmt_field = contract.format_field or "output_format"
    fmt_value = output_format or contract.output_format or "mp3"
    body: dict[str, Any] = {contract.input_field: text, fmt_field: fmt_value}
    v_field = contract.voice_field or "preset_voice"
    v_value = voice or contract.default_voice
    if contract.voice_required and not v_value:
        raise ServiceContractError(f"{model_id} requires an explicit voice parameter")
    if v_value:
        body[v_field] = v_value
    if extra:
        allowed = frozenset(contract.allowed_params)
        _check_allowed_params(model_id, extra, allowed)
        for key, value in extra.items():
            if value is not None:
                body[key] = value
    return body, row


def music_request(provider: str, model_id: str, prompt: str,
                  *, params: Mapping[str, Any] | None = None
                  ) -> tuple[MediaRequest, ServiceBinding]:
    """Build a reviewed DeepInfra text-to-music request."""
    row = require_binding("music", provider, model_id)
    contract = row.expectation
    assert contract is not None
    if row.descriptor is None or row.descriptor.id != "deepinfra_inference_music_v1":
        raise ServiceContractError("selected music model has an unsupported adapter")
    prompt_text = str(prompt or "").strip()
    if not prompt_text:
        raise ServiceContractError(f"{model_id} requires a non-empty prompt")
    if contract.max_input_chars > 0 and len(prompt_text) > contract.max_input_chars:
        raise ServiceContractError(
            f"{model_id} prompt exceeds max_input_chars ({contract.max_input_chars})")
    fields: dict[str, Any] = dict(contract.default_params)
    fields[contract.input_field or "prompt"] = prompt_text
    if params:
        allowed = frozenset(contract.allowed_params) | frozenset(contract.required_params)
        _check_allowed_params(model_id, params, allowed)
        for key, value in params.items():
            fields[key] = value
    ctype = contract.content_type or "application/json"
    return MediaRequest("music", row.provider, contract.model_id, ctype, fields, {}), row


def video_request(provider: str, model_id: str, prompt: str = "",
                  *, params: Mapping[str, Any] | None = None,
                  files: Mapping[str, str] | None = None
                  ) -> tuple[MediaRequest, ServiceBinding]:
    """Build a reviewed DeepInfra video generation request (JSON or multipart)."""
    row = require_binding("video", provider, model_id)
    contract = row.expectation
    assert contract is not None
    if row.descriptor is None or row.descriptor.id != "deepinfra_inference_video_v1":
        raise ServiceContractError("selected video model has an unsupported adapter")
    ctype = contract.content_type or "application/json"
    file_map = {str(k): str(v) for k, v in (files or {}).items() if v}
    if file_map and ctype != "multipart/form-data":
        raise ServiceContractError(
            f"{model_id} uses {ctype} and does not accept multipart file uploads; "
            "pass URLs or data URIs in params instead")
    allowed = frozenset(contract.allowed_params) | frozenset(contract.required_params)
    if params:
        _check_allowed_params(model_id, params, allowed)
    if file_map:
        _check_allowed_params(model_id, file_map, allowed)
    overlap = sorted(set(params or ()) & set(file_map))
    if overlap:
        raise ServiceContractError(
            f"{model_id} parameter(s) cannot appear in both params and files: {', '.join(overlap)}")
    fields: dict[str, Any] = dict(contract.default_params)
    prompt_text = str(prompt or "").strip()
    if prompt_text:
        fields[contract.input_field or "prompt"] = prompt_text
    if params:
        for key, value in params.items():
            if value is not None:
                fields[key] = value
    missing = [
        req for req in contract.required_params
        if req not in fields and req not in file_map
    ]
    if missing:
        raise ServiceContractError(
            f"{model_id} missing required parameter(s): {', '.join(missing)}")
    if not fields and not file_map:
        raise ServiceContractError(f"{model_id} requires a prompt or media input")
    return MediaRequest("video", row.provider, contract.model_id, ctype, fields, file_map), row


def video_processing_request(provider: str, model_id: str, video: str,
                             *, params: Mapping[str, Any] | None = None
                             ) -> tuple[MediaRequest, ServiceBinding]:
    """Build a reviewed DeepInfra video-processing request (upscale, reframe, matte, etc.)."""
    row = require_binding("video_processing", provider, model_id)
    contract = row.expectation
    assert contract is not None
    if row.descriptor is None or row.descriptor.id != "deepinfra_inference_video_proc_v1":
        raise ServiceContractError("selected video_processing model has an unsupported adapter")
    video_ref = str(video or "").strip()
    if not video_ref:
        raise ServiceContractError(f"{model_id} requires a video path or URL")
    ctype = contract.content_type or "application/json"
    fields: dict[str, Any] = dict(contract.default_params)
    file_map: dict[str, str] = {}
    in_field = contract.input_field or "video"
    is_uri = video_ref.startswith(("https://", "data:"))
    if ctype == "multipart/form-data" and not is_uri:
        file_map[in_field] = video_ref
    elif ctype != "multipart/form-data" and not is_uri:
        raise ServiceContractError(
            f"{model_id} uses {ctype} and requires an https:// URL or data: URI "
            "(not a local file path)")
    else:
        fields[in_field] = video_ref
    if params:
        # `duration` is permitted as a non-wire estimation hint for video_processing.
        wire_params = {
            k: v for k, v in params.items()
            if not (k == "duration" and "duration" not in contract.allowed_params)
        }
        allowed = frozenset(contract.allowed_params) | frozenset(contract.required_params)
        _check_allowed_params(model_id, wire_params, allowed)
        for key, value in wire_params.items():
            if value is not None:
                fields[key] = value
    return MediaRequest("video_processing", row.provider, contract.model_id, ctype, fields, file_map), row


def _finite_float(value: Any, *, label: str, allow_zero: bool = True) -> float:
    if isinstance(value, bool):
        raise ServiceContractError(f"{label} must be a number, not bool")
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise ServiceContractError(f"{label} must be a finite number (got {value!r})") from exc
    if not math.isfinite(num):
        raise ServiceContractError(f"{label} must be finite (got {value!r})")
    if allow_zero:
        if num < 0.0:
            raise ServiceContractError(f"{label} must be non-negative (got {value!r})")
    else:
        if num <= 0.0:
            raise ServiceContractError(f"{label} must be positive (got {value!r})")
    return num


def _positive_int(value: Any, *, label: str) -> int:
    if isinstance(value, bool):
        raise ServiceContractError(f"{label} must be an integer, not bool")
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ServiceContractError(f"{label} must be a positive integer (got {value!r})")
        num = int(value)
    else:
        try:
            num = int(value)
        except (TypeError, ValueError) as exc:
            raise ServiceContractError(f"{label} must be a positive integer (got {value!r})") from exc
    if num <= 0:
        raise ServiceContractError(f"{label} must be >= 1 (got {value!r})")
    return num


def _resolution_tier_multiplier(model_id: str, params: Mapping[str, Any]) -> float:
    """Conservative resolution/mode cost multiplier for multi-tier DeepInfra media models."""
    mid = model_id.casefold()
    res = str(params.get("resolution") or params.get("quality") or "").casefold()
    draft = params.get("draft") is True
    audio_on = params.get("generate_audio_switch")

    if "fastwan2.2" in mid:
        return 0.5 if "480" in res else 1.0
    if mid == "prunaai/p-video":
        base = 2.0 if "1080" in res else 1.0
        return base * (0.25 if draft else 1.0)
    if mid == "prunaai/p-video-avatar":
        return (0.045 / 0.025) if "1080" in res else 1.0
    if "ltx-2.3-" in mid:
        if not res:
            return 2.0  # LTX defaults to 1920x1080 when resolution is omitted
        if "3840" in res or "4k" in res or "2160" in res:
            return 8.0
        if "2560" in res or "1440" in res:
            return 4.0
        if "1920" in res or "1080" in res:
            return 2.0
        return 1.0
    if "ltx-2.5-fast" in mid:
        if not res:
            return 0.13 / 0.09  # conservative 1080p default
        if "3840" in res or "4k" in res or "2160" in res:
            return 0.30 / 0.09
        if "2560" in res or "1440" in res:
            return 0.19 / 0.09
        if "1920" in res or "1080" in res:
            return 0.13 / 0.09
        return 1.0
    if "ltx-2.5-pro" in mid:
        if not res:
            return 0.17 / 0.12  # conservative 1080p default
        if "3840" in res or "4k" in res or "2160" in res:
            return 0.39 / 0.12
        if "2560" in res or "1440" in res:
            return 0.25 / 0.12
        if "1920" in res or "1080" in res:
            return 0.17 / 0.12
        return 1.0
    if "ltx-upscale" in mid:
        if "8k" in res:
            return 1.20 / 0.08
        if "4k" in res or "3840" in res or "2160" in res:
            return 0.30 / 0.08
        return 1.0
    if "ltx-reframe" in mid:
        if "3840" in res or "4k" in res or "2160" in res:
            return 4.0
        if not res or "1080" in res or "1920" in res:
            return 2.0
        return 1.0
    if "ltx-hdr" in mid or "ltx-alphagen" in mid:
        if "4k" in res or "3840" in res or "2160" in res:
            return 4.0
        if "1440" in res or "2560" in res:
            return 2.0
        return 1.0
    if "pixverse-6-" in mid:
        table = {
            "360p": (0.025, 0.035),
            "540p": (0.035, 0.045),
            "720p": (0.045, 0.060),
            "1080p": (0.090, 0.115),
        }
        silent, with_audio = table.get(res or "720p", (0.090, 0.115))
        # Conservative: assume audio-enabled unless explicitly False.
        rate = silent if audio_on is False else with_audio
        return rate / 0.045
    if "wan3.0-video" in mid:
        if "1080" in res:
            return 2.0
        if "480" in res:
            return 0.5
        return 1.0
    if "wan2.6-" in mid or "wan2.7-" in mid:
        return 1.5 if "1080" in res else 1.0
    if "seedance-2.5" in mid:
        if "4k" in res or "2160" in res:
            return 2.5
        if "1080" in res:
            return 1.15
        return 1.0
    if "seedance-2.0" in mid:
        return 1.1 if "1080" in res else 1.0
    return 1.0


def estimate_media_cost(selected: ServiceBinding, params: Mapping[str, Any] | None = None,
                        *, text: str = "", today: date | None = None) -> float:
    """Compute a conservative pre-flight USD cost estimate, failing closed on stale prices."""
    contract = selected.expectation
    if contract is None:
        raise ServiceContractError(
            f"{selected.provider}:{selected.model_id} has no reviewed price contract")
    if not contract.price_is_current(today):
        raise ServiceContractError(
            f"price evidence for {selected.model_id!r} is stale or expired; "
            "refresh the service expectation pack before spending")
    args = params or {}
    unit = contract.price_unit or ("per_million_chars" if selected.service == "tts" else "per_second")
    if unit == "per_million_input_tokens":
        # Embeddings: one token per three characters errs high for text,
        # the same bound usage_log uses for chat calls. Rounded up, never down.
        if contract.price_per_million is None:
            raise ServiceContractError(f"no per-million-token price for {selected.model_id!r}")
        ppm = _finite_float(contract.price_per_million, label="price_per_million")
        raw_chars = args.get("input_chars")
        chars = len(text) if raw_chars is None else _finite_float(raw_chars, label="input_chars")
        tokens = math.ceil(max(0.0, float(chars)) / 3.0)
        # Round away float noise (1000 * 0.01 / 1e6 is a hair over 1e-5) before rounding up.
        return math.ceil(round(tokens * ppm / 1_000_000 * 100_000_000, 6)) / 100_000_000
    if unit == "per_million_chars":
        if contract.price_per_million is None:
            raise ServiceContractError(f"no per-million-character price for {selected.model_id!r}")
        ppm = _finite_float(contract.price_per_million, label="price_per_million")
        raw_text = text or str(args.get(contract.input_field or "text") or "")
        return max(0.0, len(raw_text) * ppm / 1_000_000)

    if unit not in ("per_video", "per_second"):
        raise ServiceContractError(
            f"unsupported price_unit {unit!r} for {selected.model_id!r}")

    if contract.price_estimate_usd is None:
        raise ServiceContractError(f"no unit cost estimate for {selected.model_id!r}")
    base = _finite_float(contract.price_estimate_usd, label="price_estimate_usd")
    raw_samples = args.get("sample_count")
    samples = 1 if raw_samples is None else _positive_int(raw_samples, label="sample_count")
    if unit == "per_video":
        return round(base * samples, 6)

    raw_dur = args.get("duration")
    if raw_dur is None:
        raw_dur = args.get("seconds")
    if raw_dur is None:
        duration = _finite_float(contract.default_duration_s or 5.0, label="default_duration_s", allow_zero=False)
    else:
        duration = _finite_float(raw_dur, label="duration", allow_zero=False)
        if selected.service in ("video", "video_processing") and duration < 1.0:
            raise ServiceContractError(
                f"{selected.model_id} duration must be >= 1.0 seconds (got {raw_dur!r})")
    mult = _resolution_tier_multiplier(contract.model_id, args)
    return round(base * duration * mult * samples, 6)


def _infer_video_ext(urls: tuple[str, ...], out_fmt: str) -> str:
    if out_fmt:
        return out_fmt
    if urls:
        parsed = urllib.parse.urlparse(urls[0])
        suffix = Path(parsed.path).suffix.lstrip(".").lower()
        if suffix in _SAFE_VIDEO_EXTS:
            return suffix
    return "mp4"


def parse_media_response(selected: ServiceBinding, payload: Mapping[str, Any]) -> MediaResponse:
    """Normalize heterogeneous DeepInfra media response payloads into a single shape."""
    if not isinstance(payload, Mapping):
        raise ServiceContractError("provider media response must be a JSON object")
    status = str(payload.get("status") or "").strip().upper()
    if status in {"ERROR", "FAILED", "CANCELLED"}:
        raise ServiceContractError(
            f"{selected.model_id} returned terminal status {payload.get('status')!r}")
    inf = payload.get("inference_status") if isinstance(payload.get("inference_status"), Mapping) else {}
    inf_status = str(inf.get("status") or "").strip().upper()
    if inf_status == "FAILED":
        raise ServiceContractError(f"{selected.model_id} inference failed")

    raw_cost = inf.get("cost")
    cost_usd: float | None = None
    if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool):
        c_val = float(raw_cost)
        if math.isfinite(c_val) and c_val >= 0.0:
            cost_usd = c_val
    request_id = str(payload.get("request_id") or "")
    raw_seed = payload.get("seed")
    seed = int(raw_seed) if isinstance(raw_seed, int) and not isinstance(raw_seed, bool) else None
    raw_dur = payload.get("duration_seconds")
    if raw_dur is None:
        raw_dur = inf.get("output_length")
    duration: float | None = None
    if isinstance(raw_dur, (int, float)) and not isinstance(raw_dur, bool):
        d_val = float(raw_dur)
        if math.isfinite(d_val) and d_val >= 0.0:
            duration = d_val
    out_fmt = str(payload.get("output_format") or "").strip()

    if selected.service in ("tts", "music"):
        audio = str(payload.get("audio") or "")
        if not audio:
            raise ServiceContractError(f"{selected.model_id} returned no audio payload")
        raw_words = payload.get("words")
        words = tuple(w for w in raw_words if isinstance(w, Mapping)) if isinstance(raw_words, list) else ()
        return MediaResponse(
            service=selected.service, model_id=selected.model_id, media_kind="audio",
            audio_data=audio, output_format=out_fmt, duration_seconds=duration,
            seed=seed, words=tuple(dict(w) for w in words),
            request_id=request_id, cost_usd=cost_usd,
        )

    video_url = payload.get("video_url")
    videos = payload.get("videos")
    mask_url = payload.get("mask_url")
    if isinstance(video_url, str) and video_url.strip():
        urls = (video_url.strip(),)
        return MediaResponse(
            service=selected.service, model_id=selected.model_id, media_kind="video",
            urls=urls, output_format=_infer_video_ext(urls, out_fmt),
            duration_seconds=duration, seed=seed, request_id=request_id, cost_usd=cost_usd,
        )
    if isinstance(videos, str) and videos.strip():
        urls = (videos.strip(),)
        return MediaResponse(
            service=selected.service, model_id=selected.model_id, media_kind="video",
            urls=urls, output_format=_infer_video_ext(urls, out_fmt),
            duration_seconds=duration, seed=seed, request_id=request_id, cost_usd=cost_usd,
        )
    if isinstance(videos, list):
        clean = tuple(str(u).strip() for u in videos if isinstance(u, str) and u.strip())
        if clean:
            return MediaResponse(
                service=selected.service, model_id=selected.model_id, media_kind="video",
                urls=clean, output_format=_infer_video_ext(clean, out_fmt),
                duration_seconds=duration, seed=seed, request_id=request_id, cost_usd=cost_usd,
            )
    if isinstance(mask_url, str) and mask_url.strip():
        urls = (mask_url.strip(),)
        return MediaResponse(
            service=selected.service, model_id=selected.model_id, media_kind="mask",
            urls=urls, output_format=_infer_video_ext(urls, out_fmt),
            duration_seconds=duration, seed=seed, request_id=request_id, cost_usd=cost_usd,
        )
    raise ServiceContractError(f"{selected.model_id} response contained no video or mask URL")


def embedding_input(provider: str, model_id: str, text: str, *, kind: str,
                    title: str = "") -> tuple[str, ServiceBinding]:
    """Render one document or query under a model-specific representation."""
    if kind not in {"document", "query"}:
        raise ServiceContractError("embedding input kind is document or query")
    row = binding("embeddings", provider, model_id)
    contract = row.expectation
    if contract is None or not contract.representation_version:
        return text, row
    prefix = contract.document_prefix if kind == "document" else contract.query_prefix
    # A document title is deliberately not interpolated into a pack-defined
    # format: the current Core has no reliable per-chunk title contract.  The
    # explicit default title in the reviewed EmbeddingGemma record is safe.
    return prefix + text, row


def embedding_namespace(spec: str, provider: str, model_id: str) -> tuple[str, ServiceBinding]:
    """Return the stored-vector namespace for an embedding representation.

    A prefix or dimensional contract change must trigger a full re-embed.
    The raw configured spec remains unchanged for request routing/UI.
    """
    row = binding("embeddings", provider, model_id)
    contract = row.expectation
    if contract is None or not contract.representation_version:
        return spec, row
    tag = _digest({
        "adapter": row.adapter_id, "adapter_version": row.descriptor.version if row.descriptor else "",
        "record": contract.id, "version": contract.version,
        "representation": contract.representation_version,
        "document_prefix": contract.document_prefix, "query_prefix": contract.query_prefix,
        "dimension": contract.dimension,
    }, 12)
    return f"{spec}#repr-{tag}", row
