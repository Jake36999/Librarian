"""DeepInfra account, tokenize, scoped-JWT, pricing, and billing reconciliation client (REX-05 / FND-15)."""
from __future__ import annotations

import hashlib
import inspect
import json
import math
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from typing import Any, Callable

BALANCE_URL = "https://api.deepinfra.com/payment/checklist?compute_owed=true"
REQUEST_COSTS_URL = "https://api.deepinfra.com/v1/request-costs"
TOKENIZE_URL = "https://api.deepinfra.com/v1/tokenize"
SCOPED_JWT_URL = "https://api.deepinfra.com/v1/scoped-jwt"
MODELS_URL = "https://api.deepinfra.com/v1/models"
OPENAI_MODELS_META_URL = "https://api.deepinfra.com/v1/openai/models?filter=with_meta"
RATE_LIMIT_URL = "https://api.deepinfra.com/v1/me/rate_limit"
ANTHROPIC_COUNT_TOKENS_URL = "https://api.deepinfra.com/anthropic/v1/messages/count_tokens"
PAYMENT_USAGE_URL = "https://api.deepinfra.com/payment/usage"

_TOKENIZE_CACHE_LOCK = threading.Lock()
_TOKENIZE_CACHE: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()
_TOKENIZE_CACHE_MAX = 512

_META_CACHE_LOCK = threading.Lock()
_META_CACHE: dict[str, Any] = {"fetched_at": 0.0, "models": {}}

Transport = Callable[..., dict[str, Any]]


def _default_transport(
    method: str,
    url: str,
    headers: dict[str, str],
    body: Any = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = dict(headers)
    if data is not None:
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, method=method, headers=req_headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "replace")
        parsed = json.loads(raw) if raw.strip() else {}
        return {"status": int(getattr(resp, "status", 200)), "body": parsed}


def _invoke_transport(
    transport: Transport | None,
    method: str,
    url: str,
    headers: dict[str, str],
    body: Any,
    timeout: float,
) -> dict[str, Any]:
    if transport is None:
        return _default_transport(method, url, headers, body=body, timeout=timeout)
    try:
        sig = inspect.signature(transport)
        positional = [
            p
            for p in sig.parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
    except (TypeError, ValueError):
        positional, has_varargs = [], False
    if has_varargs or len(positional) >= 5:
        return transport(method, url, headers, body, timeout)
    if "body" in getattr(sig, "parameters", {}) if "sig" in locals() else False:
        return transport(method, url, headers, timeout, body=body)
    return transport(method, url, headers, timeout)


def _auth_headers(api_key: str) -> dict[str, str]:
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _request_json(
    method: str,
    url: str,
    api_key: str = "",
    *,
    body: Any = None,
    require_auth: bool = True,
    missing_scope_hint: str = "",
    timeout: float = 30.0,
    transport: Transport | None = None,
) -> tuple[bool, int, Any, str, str]:
    if require_auth and not api_key:
        return False, 0, None, "DEEPINFRA_API_KEY is not set", ""
    headers = _auth_headers(api_key)
    try:
        result = _invoke_transport(transport, method, url, headers, body, timeout)
        if isinstance(result, dict) and "status" in result and "body" in result:
            status = int(result.get("status") or 200)
            payload = result.get("body")
        else:
            status = 200
            payload = result
        if status >= 400:
            missing_scope = missing_scope_hint if status == 403 and missing_scope_hint else ""
            err = f"DeepInfra HTTP {status}"
            if missing_scope:
                err += f" (missing {missing_scope} scope)"
            return False, status, payload, err, missing_scope
        return True, status, payload, "", ""
    except urllib.error.HTTPError as exc:
        code = int(exc.code)
        missing_scope = missing_scope_hint if code == 403 and missing_scope_hint else ""
        err = f"DeepInfra HTTP {code}"
        if missing_scope:
            err += f" (missing {missing_scope} scope)"
        return False, code, None, err, missing_scope
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, TypeError) as exc:
        return False, 0, None, f"{type(exc).__name__}: {exc}", ""


def _finite_number(val: Any) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val)
    return None


def normalize_stripe_balance(raw_balance: Any) -> dict[str, Any]:
    """Normalize Stripe's negative-credit/positive-debt balance convention."""
    raw = _finite_number(raw_balance)
    if raw is not None and not math.isfinite(raw):
        raw = None
    credit = round(-raw, 6) if raw is not None and raw < 0 else (0.0 if raw is not None else None)
    owed = round(raw, 6) if raw is not None and raw > 0 else (0.0 if raw is not None else None)
    return {
        "balance_usd": round(-raw, 6) if raw is not None else None,
        "credit_remaining_usd": credit,
        "amount_owed_usd": owed,
        "raw_stripe_balance": raw,
        "balance_sign_convention": "positive_credit",
    }


def account_balance(
    api_key: str,
    *,
    timeout: float = 30.0,
    transport: Transport | None = None,
) -> dict[str, Any]:
    ok, status, body, error, missing_scope = _request_json(
        "GET",
        BALANCE_URL,
        api_key,
        missing_scope_hint="billing:read",
        timeout=timeout,
        transport=transport,
    )
    if not ok or not isinstance(body, dict):
        return {
            "ok": False,
            "status": status,
            "balance_usd": None,
            "credit_remaining_usd": None,
            "amount_owed_usd": None,
            "raw_stripe_balance": None,
            "balance_sign_convention": "positive_credit",
            "currency": "USD",
            "suspended": None,
            "billing_type": "",
            "missing_scope": missing_scope,
            "raw": body if isinstance(body, dict) else {},
            "error": error or "invalid balance payload",
        }
    normalized = normalize_stripe_balance(body.get("stripe_balance"))
    return {
        "ok": True,
        "status": status,
        **normalized,
        "currency": "USD",
        "suspended": bool(body.get("suspended")),
        "suspend_reason": str(body.get("suspend_reason") or ""),
        "topup_failed": bool(body.get("topup_failed")),
        "billing_type": str(body.get("billing_type") or ""),
        "missing_scope": "",
        "raw": dict(body),
        "error": "",
    }


def payment_usage(
    api_key: str,
    *,
    from_period: str = "current",
    to_period: str = "",
    timeout: float = 30.0,
    transport: Transport | None = None,
) -> dict[str, Any]:
    """Fetch account-wide aggregate spend by model; this is not request-level billing."""
    params = {"from": str(from_period or "current")}
    if to_period:
        params["to"] = str(to_period)
    url = f"{PAYMENT_USAGE_URL}?{urllib.parse.urlencode(params)}"
    ok, status, body, error, missing_scope = _request_json(
        "GET",
        url,
        api_key,
        missing_scope_hint="billing:read",
        timeout=timeout,
        transport=transport,
    )
    if not ok or not isinstance(body, dict):
        return {
            "ok": False,
            "status": status,
            "total_cost_usd": None,
            "by_model": {},
            "periods": [],
            "missing_scope": missing_scope,
            "error": error or "invalid payment usage payload",
        }

    total = 0.0
    by_model: dict[str, float] = {}
    periods: list[dict[str, Any]] = []
    months = body.get("months")
    if not isinstance(months, list):
        return {
            "ok": False,
            "status": status,
            "total_cost_usd": None,
            "by_model": {},
            "periods": [],
            "missing_scope": "",
            "error": "payment usage payload has no months list",
        }
    for month in months:
        if not isinstance(month, dict):
            continue
        period_name = str(month.get("period") or "")
        month_total = 0.0
        month_models: dict[str, float] = {}
        items = month.get("items")
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            cost = _finite_number(item.get("cost"))
            if cost is None or not math.isfinite(cost) or cost < 0:
                continue
            model_info = item.get("model")
            model_name = (
                str(model_info.get("model_name") or "unknown")
                if isinstance(model_info, dict)
                else "unknown"
            )
            total += cost
            month_total += cost
            by_model[model_name] = by_model.get(model_name, 0.0) + cost
            month_models[model_name] = month_models.get(model_name, 0.0) + cost
        periods.append({
            "period": period_name,
            "total_cost_usd": round(month_total, 6),
            "by_model": {name: round(cost, 6) for name, cost in sorted(month_models.items())},
        })
    return {
        "ok": True,
        "status": status,
        "from": params["from"],
        "to": params.get("to", ""),
        "total_cost_usd": round(total, 6),
        "by_model": {name: round(cost, 6) for name, cost in sorted(by_model.items())},
        "periods": periods,
        "missing_scope": "",
        "error": "",
    }


def _parse_cost_usd(entry: Any) -> float | None:
    if isinstance(entry, (int, float)) and not isinstance(entry, bool):
        return float(entry) / 1_000_000_000.0
    if not isinstance(entry, dict):
        return None
    nano = _finite_number(entry.get("costNanoUsd", entry.get("cost_nano_usd")))
    if nano is not None:
        return nano / 1_000_000_000.0
    for key in ("cost_usd", "estimated_cost", "cost"):
        direct = _finite_number(entry.get(key))
        if direct is not None:
            return direct
    return None


def _extract_request_costs(body: Any) -> dict[str, float]:
    out: dict[str, float] = {}
    if isinstance(body, list):
        for rec in body:
            if not isinstance(rec, dict):
                continue
            rid = str(rec.get("requestId") or rec.get("request_id") or rec.get("id") or "").strip()
            cost = _parse_cost_usd(rec)
            if rid and cost is not None:
                out[rid] = round(cost, 9)
        return out
    if isinstance(body, dict):
        for key in ("costs", "requestCosts", "request_costs", "records", "items", "results", "data", "requests"):
            val = body.get(key)
            if isinstance(val, (list, dict)):
                parsed = _extract_request_costs(val)
                if parsed:
                    return parsed
        rid_single = str(body.get("requestId") or body.get("request_id") or body.get("id") or "").strip()
        if rid_single:
            cost = _parse_cost_usd(body)
            if cost is not None:
                out[rid_single] = round(cost, 9)
                return out
        for k, v in body.items():
            if not isinstance(k, str) or k in ("status", "error", "ok"):
                continue
            cost = _parse_cost_usd(v)
            if cost is not None:
                out[k] = round(cost, 9)
    return out


def request_costs(
    api_key: str,
    request_ids: list[str],
    *,
    batch_size: int = 100,
    timeout: float = 30.0,
    transport: Transport | None = None,
) -> dict[str, Any]:
    """Query exact per-request nano-USD billing via ``POST /v1/request-costs``."""
    clean_ids = sorted({str(rid).strip() for rid in (request_ids or []) if str(rid).strip()})
    if not clean_ids:
        return {
            "ok": True,
            "status": 200,
            "costs": {},
            "matched": [],
            "missing": [],
            "total_cost_usd": 0.0,
            "missing_scope": "",
            "error": "",
        }
    costs: dict[str, float] = {}
    last_status = 200
    chunk_n = max(1, min(int(batch_size), 500))
    for idx in range(0, len(clean_ids), chunk_n):
        chunk = clean_ids[idx : idx + chunk_n]
        ok, status, body, error, missing_scope = _request_json(
            "POST",
            REQUEST_COSTS_URL,
            api_key,
            body={"requestIds": chunk},
            missing_scope_hint="billing:read",
            timeout=timeout,
            transport=transport,
        )
        last_status = status
        if not ok:
            return {
                "ok": False,
                "status": status,
                "costs": costs,
                "matched": sorted(costs),
                "missing": [rid for rid in clean_ids if rid not in costs],
                "total_cost_usd": round(sum(costs.values()), 6) if costs else None,
                "missing_scope": missing_scope,
                "error": error,
            }
        costs.update(_extract_request_costs(body))
    matched = [rid for rid in clean_ids if rid in costs]
    missing = [rid for rid in clean_ids if rid not in costs]
    return {
        "ok": True,
        "status": last_status,
        "costs": costs,
        "matched": matched,
        "missing": missing,
        "total_cost_usd": round(sum(costs.values()), 6),
        "missing_scope": "",
        "error": "",
    }


def tokenize(
    api_key: str,
    model: str,
    messages: list[dict[str, Any]],
    *,
    tools: list[dict[str, Any]] | None = None,
    add_generation_prompt: bool = True,
    use_cache: bool = True,
    timeout: float = 15.0,
    transport: Transport | None = None,
) -> dict[str, Any]:
    """Tokenize messages (+ optional tools) via ``POST /v1/tokenize`` and return count + ``max_model_len``."""
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "add_generation_prompt": bool(add_generation_prompt),
    }
    if tools:
        payload["tools"] = tools
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()
    cache_key = (str(model), digest)
    if use_cache:
        with _TOKENIZE_CACHE_LOCK:
            cached = _TOKENIZE_CACHE.get(cache_key)
            if cached is not None:
                _TOKENIZE_CACHE.move_to_end(cache_key)
                return {**cached, "cached": True}

    ok, status, body, error, missing_scope = _request_json(
        "POST",
        TOKENIZE_URL,
        api_key,
        body=payload,
        missing_scope_hint="inference",
        timeout=timeout,
        transport=transport,
    )
    if not ok or not isinstance(body, dict):
        return {
            "ok": False,
            "status": status,
            "token_count": None,
            "max_model_len": None,
            "payload_sha256": digest,
            "cached": False,
            "missing_scope": missing_scope,
            "error": error or "invalid tokenize payload",
        }
    token_count: int | None = None
    for key in ("token_count", "num_tokens", "count"):
        raw_n = body.get(key)
        if isinstance(raw_n, int) and not isinstance(raw_n, bool) and raw_n >= 0:
            token_count = raw_n
            break
    if token_count is None and isinstance(body.get("tokens"), list):
        token_count = len(body["tokens"])
    if token_count is None and isinstance(body.get("input_ids"), list):
        token_count = len(body["input_ids"])

    raw_max = body.get("max_model_len")
    max_model_len = (
        int(raw_max) if isinstance(raw_max, int) and not isinstance(raw_max, bool) and raw_max > 0 else None
    )
    result = {
        "ok": token_count is not None,
        "status": status,
        "token_count": token_count,
        "max_model_len": max_model_len,
        "payload_sha256": digest,
        "cached": False,
        "missing_scope": "",
        "error": "" if token_count is not None else "tokenize reply missing token count",
    }
    if result["ok"] and use_cache:
        with _TOKENIZE_CACHE_LOCK:
            _TOKENIZE_CACHE[cache_key] = dict(result)
            _TOKENIZE_CACHE.move_to_end(cache_key)
            while len(_TOKENIZE_CACHE) > _TOKENIZE_CACHE_MAX:
                _TOKENIZE_CACHE.popitem(last=False)
    return result


def clear_tokenize_cache() -> None:
    with _TOKENIZE_CACHE_LOCK:
        _TOKENIZE_CACHE.clear()


def count_tokens(
    api_key: str,
    model: str,
    messages: list[dict[str, Any]],
    *,
    system: str = "",
    timeout: float = 15.0,
    transport: Transport | None = None,
) -> dict[str, Any]:
    """Return DeepInfra's Anthropic-compatible input-token estimate for messages."""
    payload: dict[str, Any] = {"model": model, "messages": messages}
    if system:
        payload["system"] = system
    ok, status, body, error, missing_scope = _request_json(
        "POST",
        ANTHROPIC_COUNT_TOKENS_URL,
        api_key,
        body=payload,
        missing_scope_hint="inference",
        timeout=timeout,
        transport=transport,
    )
    count = body.get("input_tokens") if isinstance(body, dict) else None
    if not ok or not isinstance(count, int) or isinstance(count, bool) or count < 0:
        return {
            "ok": False,
            "status": status,
            "input_tokens": None,
            "missing_scope": missing_scope,
            "error": error or "invalid token-count payload",
        }
    return {
        "ok": True,
        "status": status,
        "input_tokens": count,
        "missing_scope": "",
        "error": "",
    }


def create_scoped_jwt(
    api_key: str,
    *,
    models: list[str] | None = None,
    expires_delta: int = 3600,
    spending_limit: float | None = None,
    timeout: float = 20.0,
    transport: Transport | None = None,
) -> dict[str, Any]:
    """Mint a bounded short-lived DeepInfra JWT (``POST /v1/scoped-jwt``)."""
    payload: dict[str, Any] = {"expires_delta": max(60, int(expires_delta))}
    if models:
        payload["models"] = list(models)
    if spending_limit is not None:
        payload["spending_limit"] = round(float(spending_limit), 6)
    ok, status, body, error, missing_scope = _request_json(
        "POST",
        SCOPED_JWT_URL,
        api_key,
        body=payload,
        missing_scope_hint="account_scoped_jwt",
        timeout=timeout,
        transport=transport,
    )
    if not ok or not isinstance(body, dict):
        return {
            "ok": False,
            "status": status,
            "token": "",
            "token_id": "",
            "spending_limit": None,
            "missing_scope": missing_scope,
            "error": error or "invalid scoped-jwt payload",
        }
    return {
        "ok": True,
        "status": status,
        "token": str(body.get("token") or ""),
        "token_id": str(body.get("token_id") or body.get("id") or ""),
        "spending_limit": _finite_number(body.get("spending_limit")),
        "missing_scope": "",
        "error": "",
    }


def inspect_scoped_jwt(
    api_key: str,
    token_id: str = "",
    *,
    timeout: float = 20.0,
    transport: Transport | None = None,
) -> dict[str, Any]:
    """Read live scoped-JWT spend status via ``GET /v1/scoped-jwt``."""
    url = SCOPED_JWT_URL
    if token_id:
        url = f"{SCOPED_JWT_URL}?{urllib.parse.urlencode({'token_id': token_id})}"
    ok, status, body, error, missing_scope = _request_json(
        "GET",
        url,
        api_key,
        missing_scope_hint="account_scoped_jwt:read",
        timeout=timeout,
        transport=transport,
    )
    if not ok:
        return {
            "ok": False,
            "status": status,
            "spending_current": None,
            "spending_limit": None,
            "missing_scope": missing_scope,
            "error": error,
        }
    record: dict[str, Any] = {}
    if isinstance(body, dict):
        items = body.get("tokens") or body.get("data") or body.get("items")
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict) and (not token_id or str(item.get("token_id") or item.get("id") or "") == token_id):
                    record = item
                    break
        else:
            record = body
    elif isinstance(body, list):
        for item in body:
            if isinstance(item, dict) and (not token_id or str(item.get("token_id") or item.get("id") or "") == token_id):
                record = item
                break
    return {
        "ok": True,
        "status": status,
        "spending_current": _finite_number(record.get("spending_current")),
        "spending_limit": _finite_number(record.get("spending_limit")),
        "raw": record,
        "missing_scope": "",
        "error": "",
    }


def list_models_with_meta(
    *,
    timeout: float = 15.0,
    transport: Transport | None = None,
    ttl_seconds: float = 600.0,
) -> dict[str, Any]:
    """Fetch public model metadata (pricing & context length) from ``with_meta``."""
    now = time.monotonic()
    if ttl_seconds > 0 and transport is None:
        with _META_CACHE_LOCK:
            if _META_CACHE["models"] and (now - float(_META_CACHE["fetched_at"])) < ttl_seconds:
                return {"ok": True, "status": 200, "models": dict(_META_CACHE["models"]), "error": ""}

    ok, status, body, error, _ = _request_json(
        "GET",
        OPENAI_MODELS_META_URL,
        "",
        require_auth=False,
        timeout=timeout,
        transport=transport,
    )
    if not ok or not isinstance(body, dict):
        return {"ok": False, "status": status, "models": {}, "error": error or "invalid models metadata"}
    parsed: dict[str, dict[str, Any]] = {}
    for row in body.get("data") or []:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        mid = str(row["id"])
        meta = row.get("metadata") if isinstance(row.get("metadata"), dict) else row
        pricing = meta.get("pricing") if isinstance(meta.get("pricing"), dict) else {}
        ctx = meta.get("context_length") or meta.get("max_model_len") or row.get("context_length")
        max_out = meta.get("max_tokens") or row.get("max_tokens")
        pin = _finite_number(pricing.get("input_tokens"))
        pout = _finite_number(pricing.get("output_tokens"))
        # DeepInfra with_meta pricing values can be USD/token (<0.01) or USD/1M tokens.
        def _to_mtok(v: float | None) -> float | None:
            if v is None:
                return None
            return round(v * 1_000_000.0, 6) if 0 < v < 0.01 else round(v, 6)

        parsed[mid] = {
            "id": mid,
            "context_length": int(ctx) if isinstance(ctx, int) and not isinstance(ctx, bool) and ctx > 0 else None,
            "max_tokens": int(max_out) if isinstance(max_out, int) and not isinstance(max_out, bool) and max_out > 0 else None,
            "usd_per_mtok_in": _to_mtok(pin),
            "usd_per_mtok_out": _to_mtok(pout),
        }
    if parsed and transport is None:
        with _META_CACHE_LOCK:
            _META_CACHE["fetched_at"] = now
            _META_CACHE["models"] = dict(parsed)
    return {"ok": True, "status": status, "models": parsed, "error": ""}


def cached_model_pricing(model: str) -> dict[str, float] | None:
    """Return cached live per-1M pricing for ``model`` without performing network I/O."""
    wanted = str(model or "").strip().casefold()
    if not wanted:
        return None
    with _META_CACHE_LOCK:
        for mid, info in (_META_CACHE.get("models") or {}).items():
            if mid.casefold() == wanted:
                pin, pout = info.get("usd_per_mtok_in"), info.get("usd_per_mtok_out")
                if (
                    isinstance(pin, (int, float))
                    and not isinstance(pin, bool)
                    and isinstance(pout, (int, float))
                    and not isinstance(pout, bool)
                    and math.isfinite(float(pin))
                    and math.isfinite(float(pout))
                    and float(pin) >= 0.0
                    and float(pout) >= 0.0
                ):
                    return {"usd_per_mtok_in": float(pin), "usd_per_mtok_out": float(pout)}
    return None


def model_pricing(
    model: str,
    *,
    timeout: float = 15.0,
    transport: Transport | None = None,
    refresh_after_seconds: float = 60.0,
) -> dict[str, Any]:
    """Return current public DeepInfra input/output prices for a listed model."""
    wanted = str(model or "").strip()
    if ":" in wanted and wanted.split(":", 1)[0].casefold() == "deepinfra":
        wanted = wanted.split(":", 1)[1].strip()
    if not wanted:
        return {"ok": False, "model": "", "error": "model is required"}

    result = list_models_with_meta(
        timeout=timeout,
        transport=transport,
        ttl_seconds=refresh_after_seconds,
    )
    if not result.get("ok"):
        return {
            "ok": False,
            "model": wanted,
            "status": result.get("status", 0),
            "error": result.get("error") or "live model pricing unavailable",
        }

    record = next(
        (row for model_id, row in result["models"].items() if model_id.casefold() == wanted.casefold()),
        None,
    )
    if not isinstance(record, dict):
        return {"ok": False, "model": wanted, "error": "model is not present in the live model catalogue"}

    input_price = record.get("usd_per_mtok_in")
    output_price = record.get("usd_per_mtok_out")
    if (
        not isinstance(input_price, (int, float))
        or isinstance(input_price, bool)
        or not isinstance(output_price, (int, float))
        or isinstance(output_price, bool)
        or not math.isfinite(float(input_price))
        or not math.isfinite(float(output_price))
        or float(input_price) < 0.0
        or float(output_price) < 0.0
    ):
        return {"ok": False, "model": wanted, "error": "live model catalogue has no complete price"}
    return {
        "ok": True,
        "model": str(record.get("id") or wanted),
        "usd_per_mtok_in": float(input_price),
        "usd_per_mtok_out": float(output_price),
        "source": "deepinfra_live_model_catalogue",
        "error": "",
    }


def rate_limits(
    api_key: str,
    *,
    timeout: float = 20.0,
    transport: Transport | None = None,
) -> dict[str, Any]:
    ok, status, body, error, missing_scope = _request_json(
        "GET",
        RATE_LIMIT_URL,
        api_key,
        missing_scope_hint="account:read",
        timeout=timeout,
        transport=transport,
    )
    if not ok or not isinstance(body, dict):
        return {
            "ok": False,
            "status": status,
            "rate_limit": None,
            "tpm_rate_limit": None,
            "missing_scope": missing_scope,
            "error": error or "invalid rate limit payload",
        }
    return {
        "ok": True,
        "status": status,
        "rate_limit": body.get("rate_limit"),
        "tpm_rate_limit": body.get("tpm_rate_limit"),
        "missing_scope": "",
        "error": "",
    }


def list_models(
    api_key: str,
    *,
    timeout: float = 30.0,
    transport: Transport | None = None,
) -> dict[str, Any]:
    ok, status, body, error, missing_scope = _request_json(
        "GET",
        MODELS_URL,
        api_key,
        missing_scope_hint="models:read",
        timeout=timeout,
        transport=transport,
    )
    if not ok or not isinstance(body, dict):
        return {"ok": False, "status": status, "models": [], "missing_scope": missing_scope, "error": error or "invalid model payload"}
    models = sorted(str(m.get("id")) for m in (body.get("data") or []) if isinstance(m, dict) and m.get("id"))
    return {"ok": True, "status": status, "models": models, "missing_scope": "", "error": ""}


def _local_request_rows(vault: Any, *, start_time: str = "", end_time: str = "") -> list[dict[str, Any]]:
    from .usage_log import UsageLog

    rows: list[dict[str, Any]] = []
    folder = UsageLog(vault).folder()
    if not folder.is_dir():
        return rows
    for path in sorted(folder.glob("usage-*.jsonl")):
        for text in path.read_text(encoding="utf-8").splitlines():
            if not text.strip():
                continue
            try:
                line = json.loads(text)
            except ValueError:
                continue
            if not isinstance(line, dict):
                continue
            ts = str(line.get("ts") or "")
            if start_time and ts and ts < start_time:
                continue
            if end_time and ts and ts > end_time:
                continue
            rows.append(line)
    return rows


def _window_spend_summary(vault: Any, rows: list[dict[str, Any]]) -> tuple[float, int]:
    pin = vault.setting("budget", "cleanup_usd_per_mtok_in") if vault is not None else None
    pout = vault.setting("budget", "cleanup_usd_per_mtok_out") if vault is not None else None
    priced_cleanup = isinstance(pin, (int, float)) and isinstance(pout, (int, float))
    total = 0.0
    unpriced = 0
    for row in rows:
        if isinstance(row.get("usd"), (int, float)) and not isinstance(row.get("usd"), bool):
            total += float(row["usd"])
        elif row.get("role") == "cleanup" and priced_cleanup:
            total += ((row.get("in") or 0) * float(pin) + (row.get("out") or 0) * float(pout)) / 1e6
        elif row.get("in"):
            unpriced += 1
    return round(total, 6), unpriced


def _month_window_aligned(start_time: str | None, end_time: str | None, periods: list[str]) -> bool:
    """True when [start, end) covers whole months and every remote period (``YYYY.MM``) is
    inside it. An open start (all-time local spend) never aligns with monthly remote totals."""
    import re

    def month_start(raw):
        m = re.fullmatch(r"(\d{4})-(\d{2})-01(?:T00:00(?::00(?:\.0+)?)?(?:Z|\+00:00)?)?", str(raw or "").strip())
        return (int(m.group(1)), int(m.group(2))) if m else None

    start = month_start(start_time)
    if start is None:
        return False
    end = month_start(end_time) if end_time else None
    if end_time and end is None:
        return False
    for period in periods:
        m = re.fullmatch(r"(\d{4})\.(\d{1,2})", period)
        if not m:
            return False
        ym = (int(m.group(1)), int(m.group(2)))
        if ym < start or (end is not None and ym >= end):
            return False
    return bool(periods)


def reconcile_spend(
    vault: Any,
    *,
    api_key: str = "",
    start_time: str = "",
    end_time: str = "",
    scoped_jwt_id: str = "",
    timeout: float = 30.0,
    transport: Transport | None = None,
) -> dict[str, Any]:
    """Compare windowed local ``usage_log`` + ``budget-reservations.jsonl`` against DeepInfra billing APIs."""
    from .usage_log import budget_details

    local = budget_details(vault)
    local_rows = _local_request_rows(vault, start_time=start_time, end_time=end_time)
    window_local_usd, window_unpriced = _window_spend_summary(vault, local_rows)
    local_rids = sorted({str(r.get("request_id")) for r in local_rows if r.get("request_id")})

    if not api_key:
        return {
            "status": "remote_unavailable",
            "local_spent_usd": local["spent_usd"],
            "window_local_usd": window_local_usd,
            "all_time_local_usd": local["spent_usd"],
            "local_reserved_usd": local["reserved_usd"],
            "local_unknown_liability_usd": local["unknown_liability_usd"],
            "local_committed_usd": local["committed_usd"],
            "unpriced_calls": window_unpriced if (start_time or end_time) else local["unpriced_calls"],
            "all_time_unpriced_calls": local["unpriced_calls"],
            "local_request_ids": local_rids,
            "matched_request_ids": [],
            "unmatched_local_request_ids": local_rids,
            "remote_balance_usd": None,
            "remote_credit_remaining_usd": None,
            "remote_amount_owed_usd": None,
            "remote_usage_usd": None,
            "remote_aggregate_usage_usd": None,
            "remote_aggregate_by_model": {},
            "remote_aggregate_periods": [],
            "remote_aggregate_window_aligned": None,
            "billing_precision": "unavailable",
            "remote_costs": {},
            "scoped_jwt": None,
            "delta_usd": None,
            "errors": ["DEEPINFRA_API_KEY is not set"],
        }

    balance = account_balance(api_key, timeout=timeout, transport=transport)
    costs_res = request_costs(api_key, local_rids, timeout=timeout, transport=transport)
    aggregate_usage = (
        payment_usage(api_key, timeout=timeout, transport=transport)
        if not costs_res.get("ok")
        else None
    )
    jwt_res = inspect_scoped_jwt(api_key, scoped_jwt_id, timeout=timeout, transport=transport) if scoped_jwt_id else None
    errors = [
        e for e in (
            balance.get("error"),
            costs_res.get("error"),
            (aggregate_usage or {}).get("error"),
            (jwt_res or {}).get("error"),
        ) if e
    ]

    remote_usage_usd = costs_res.get("total_cost_usd") if costs_res.get("ok") else None
    matched = list(costs_res.get("matched") or []) if costs_res.get("ok") else []
    unmatched = list(costs_res.get("missing") or []) if costs_res.get("ok") else local_rids
    effective_unpriced = window_unpriced if (start_time or end_time) else local["unpriced_calls"]
    delta_usd = (
        round(float(remote_usage_usd) - float(window_local_usd), 6)
        if isinstance(remote_usage_usd, (int, float))
        else None
    )

    if aggregate_usage and aggregate_usage.get("ok"):
        status = "aggregate_only"
    elif not costs_res.get("ok") and not balance.get("ok"):
        status = "remote_unavailable"
    elif isinstance(delta_usd, float) and abs(delta_usd) > 0.01:
        status = "mismatch"
    elif effective_unpriced > 0:
        status = "unpriced_local_calls"
    elif not costs_res.get("ok"):
        status = "remote_unavailable"
    else:
        status = "reconciled"

    return {
        "status": status,
        "local_spent_usd": local["spent_usd"],
        "window_local_usd": window_local_usd,
        "all_time_local_usd": local["spent_usd"],
        "local_reserved_usd": local["reserved_usd"],
        "local_unknown_liability_usd": local["unknown_liability_usd"],
        "local_committed_usd": local["committed_usd"],
        "unpriced_calls": effective_unpriced,
        "all_time_unpriced_calls": local["unpriced_calls"],
        "local_request_ids": local_rids,
        "matched_request_ids": matched,
        "unmatched_local_request_ids": unmatched,
        "remote_balance_usd": balance.get("balance_usd") if balance.get("ok") else None,
        "remote_credit_remaining_usd": balance.get("credit_remaining_usd") if balance.get("ok") else None,
        "remote_amount_owed_usd": balance.get("amount_owed_usd") if balance.get("ok") else None,
        "remote_usage_usd": remote_usage_usd,
        "remote_aggregate_usage_usd": (
            aggregate_usage.get("total_cost_usd") if aggregate_usage and aggregate_usage.get("ok") else None
        ),
        "remote_aggregate_by_model": (
            dict(aggregate_usage.get("by_model") or {})
            if aggregate_usage and aggregate_usage.get("ok") else {}
        ),
        "remote_aggregate_periods": (
            [
                str(p.get("period"))
                for p in (aggregate_usage.get("periods") or [])
                if isinstance(p, dict) and p.get("period")
            ]
            if aggregate_usage and aggregate_usage.get("ok") else []
        ),
        # N5 (2026-12-09): the remote aggregate is whole calendar months, account-wide. With no
        # window the local side is all time, so it was wrongly reported aligned. Aligned now
        # means the local window starts (and, if given, ends) on a month boundary and every
        # remote period lies inside it; even then the remote figure is the whole account's.
        "remote_aggregate_window_aligned": (
            _month_window_aligned(start_time, end_time, [
                str(p.get("period")) for p in (aggregate_usage.get("periods") or [])
                if isinstance(p, dict) and p.get("period")])
            if aggregate_usage and aggregate_usage.get("ok") else None
        ),
        "remote_aggregate_scope": (
            "account" if aggregate_usage and aggregate_usage.get("ok") else None
        ),
        "billing_precision": (
            "per_request" if costs_res.get("ok")
            else "account_aggregate" if aggregate_usage and aggregate_usage.get("ok")
            else "unavailable"
        ),
        "remote_costs": dict(costs_res.get("costs") or {}),
        "scoped_jwt": jwt_res,
        "delta_usd": delta_usd,
        "errors": errors,
    }
