"""Offline unit and API route tests for DeepInfra endpoints and billing reconciliation (REX-05 / FND-15)."""
from __future__ import annotations

import threading
import urllib.error
from types import SimpleNamespace

import pytest

from resource_librarian import agent_runtime, deepinfra_api, providers, usage_log
from resource_librarian.app import App, build
from resource_librarian.keys import KeyStore
from resource_librarian.loop import Loop
from resource_librarian.providers import OpenAICompatible, Reply, Scripted
from resource_librarian.model_invocation import InvocationPayload
from test_app import Client


def test_account_balance_sign_and_list_models() -> None:
    def transport(method: str, url: str, headers: dict, body, timeout: float):
        assert headers["Authorization"] == "Bearer test-di-key"
        if "payment/checklist" in url:
            return {"status": 200, "body": {"stripe_balance": -14.75, "suspended": False, "billing_type": "prepaid"}}
        if url == deepinfra_api.MODELS_URL:
            return {"status": 200, "body": {"data": [{"id": "b-model"}, {"id": "a-model"}]}}
        return {"status": 404, "body": {}}

    bal = deepinfra_api.account_balance("test-di-key", transport=transport)
    assert bal["ok"] is True
    assert bal["raw_stripe_balance"] == -14.75
    assert bal["credit_remaining_usd"] == 14.75
    assert bal["amount_owed_usd"] == 0.0
    assert bal["balance_usd"] == 14.75
    assert bal["balance_sign_convention"] == "positive_credit"
    assert bal["billing_type"] == "prepaid"
    assert bal["suspended"] is False

    # Positive stripe_balance represents amount owed, never prepaid credit.
    owed = deepinfra_api.account_balance(
        "test-di-key",
        transport=lambda m, u, h, t: {"status": 200, "body": {"stripe_balance": 3.25, "suspended": False}},
    )
    assert owed["credit_remaining_usd"] == 0.0
    assert owed["amount_owed_usd"] == 3.25
    assert owed["balance_usd"] == -3.25

    models = deepinfra_api.list_models("test-di-key", transport=transport)
    assert models == {"ok": True, "status": 200, "models": ["a-model", "b-model"], "missing_scope": "", "error": ""}


def test_payment_usage_returns_account_aggregate_by_model() -> None:
    seen = []

    def transport(method: str, url: str, headers: dict, body, timeout: float):
        seen.append((method, url, headers))
        return {
            "status": 200,
            "body": {
                "months": [{
                    "period": "2026.12",
                    "items": [
                        {"model": {"model_name": "Qwen/Model"}, "cost": 0.75},
                        {"model": {"model_name": "ACE-Step/model"}, "cost": 12.5},
                    ],
                }],
                "initial_month": "2026.12",
            },
        }

    result = deepinfra_api.payment_usage("test-key", transport=transport)

    assert seen[0][0] == "GET"
    assert seen[0][1] == f"{deepinfra_api.PAYMENT_USAGE_URL}?from=current"
    assert seen[0][2]["Authorization"] == "Bearer test-key"
    assert result["ok"] is True
    assert result["total_cost_usd"] == pytest.approx(13.25)
    assert result["by_model"] == {"ACE-Step/model": 12.5, "Qwen/Model": 0.75}


def test_request_costs_nano_usd_and_scope_errors() -> None:
    seen_bodies = []

    def ok_transport(method: str, url: str, headers: dict, body, timeout: float):
        assert method == "POST"
        assert url == deepinfra_api.REQUEST_COSTS_URL
        seen_bodies.append(body)
        return {
            "status": 200,
            "body": {
                "costs": [
                    {"requestId": "R1", "costNanoUsd": 25_000_000},  # $0.025
                    {"requestId": "R2", "costNanoUsd": 1_500_000},   # $0.0015
                ]
            },
        }

    res = deepinfra_api.request_costs("k", ["R1", "R2", "R1"], transport=ok_transport)
    assert res["ok"] is True
    assert res["matched"] == ["R1", "R2"]
    assert res["missing"] == []
    assert res["total_cost_usd"] == pytest.approx(0.0265)
    assert seen_bodies == [{"requestIds": ["R1", "R2"]}]

    def err_403(method: str, url: str, headers: dict, body, timeout: float):
        raise urllib.error.HTTPError(url, 403, "Forbidden", hdrs=None, fp=None)

    forbidden = deepinfra_api.request_costs("k", ["R1"], transport=err_403)
    assert forbidden["ok"] is False
    assert forbidden["status"] == 403
    assert forbidden["missing_scope"] == "billing:read"


def test_tokenize_scoped_jwt_and_models_meta_endpoints() -> None:
    deepinfra_api.clear_tokenize_cache()
    calls = {"tokenize": 0}

    def transport(method: str, url: str, headers: dict, body, timeout: float):
        if url == deepinfra_api.TOKENIZE_URL:
            calls["tokenize"] += 1
            return {"status": 200, "body": {"token_count": 321, "max_model_len": 32768}}
        if url == deepinfra_api.ANTHROPIC_COUNT_TOKENS_URL:
            return {"status": 200, "body": {"input_tokens": 123}}
        if url == deepinfra_api.SCOPED_JWT_URL and method == "POST":
            return {"status": 200, "body": {"token": "jwt_abc", "token_id": "tok_1", "spending_limit": 2.5}}
        if deepinfra_api.SCOPED_JWT_URL in url and method == "GET":
            return {"status": 200, "body": {"token_id": "tok_1", "spending_current": 0.125, "spending_limit": 2.5}}
        if url == deepinfra_api.OPENAI_MODELS_META_URL:
            return {
                "status": 200,
                "body": {
                    "data": [
                        {
                            "id": "deepseek/v3",
                            "metadata": {
                                "context_length": 65536,
                                "max_tokens": 8192,
                                "pricing": {"input_tokens": 0.0000003, "output_tokens": 0.0000009},
                            },
                        }
                    ]
                },
            }
        if url == deepinfra_api.RATE_LIMIT_URL:
            return {"status": 200, "body": {"rate_limit": 200, "tpm_rate_limit": 500000}}
        return {"status": 404, "body": {}}

    tok1 = deepinfra_api.tokenize("k", "deepseek/v3", [{"role": "user", "content": "hello"}], transport=transport)
    tok2 = deepinfra_api.tokenize("k", "deepseek/v3", [{"role": "user", "content": "hello"}], transport=transport)
    assert tok1["ok"] is True and tok1["token_count"] == 321 and tok1["max_model_len"] == 32768 and not tok1["cached"]
    assert tok2["cached"] is True and calls["tokenize"] == 1

    created = deepinfra_api.create_scoped_jwt("k", models=["deepseek/v3"], expires_delta=900, spending_limit=2.5, transport=transport)
    assert created["ok"] is True and created["token"] == "jwt_abc" and created["token_id"] == "tok_1"
    inspected = deepinfra_api.inspect_scoped_jwt("k", "tok_1", transport=transport)
    assert inspected["ok"] is True and inspected["spending_current"] == 0.125

    meta = deepinfra_api.list_models_with_meta(transport=transport, ttl_seconds=0)
    assert meta["ok"] is True
    assert meta["models"]["deepseek/v3"]["usd_per_mtok_in"] == pytest.approx(0.3)
    assert meta["models"]["deepseek/v3"]["usd_per_mtok_out"] == pytest.approx(0.9)
    pricing = deepinfra_api.model_pricing("deepseek/v3", transport=transport)
    assert pricing["ok"] is True
    assert pricing["usd_per_mtok_in"] == pytest.approx(0.3)
    assert pricing["usd_per_mtok_out"] == pytest.approx(0.9)

    counted = deepinfra_api.count_tokens(
        "k", "deepseek/v3", [{"role": "user", "content": "hello"}],
        system="sys", transport=transport,
    )
    assert counted["ok"] is True and counted["input_tokens"] == 123

    limits = deepinfra_api.rate_limits("k", transport=transport)
    assert limits["ok"] is True and limits["rate_limit"] == 200


def test_core_reservation_uses_live_deepinfra_price_and_full_payload(vault, monkeypatch) -> None:
    live = {
        "ok": True,
        "model": "listed/model",
        "usd_per_mtok_in": 0.4,
        "usd_per_mtok_out": 2.0,
    }
    seen = []
    monkeypatch.setattr(
        deepinfra_api,
        "model_pricing",
        lambda model: (seen.append(model), live)[1],
    )
    payload = InvocationPayload.from_legacy(
        "s", [{"role": "user", "content": "q" * 300}], [], max_tokens=50
    )
    plan = SimpleNamespace(role="lead", model_id="listed/model", host_id="preset-deepinfra")
    shell = SimpleNamespace(vault=vault, role_routes=None)

    estimate = App._estimate_invocation_cost(shell, plan, payload)

    assert seen == ["listed/model"]
    serialized_messages = '[{"role":"user","content":"' + ("q" * 300) + '"}]'
    input_tokens = (len("s") + len(serialized_messages) + 2) // 3
    tool_tokens = 2  # the empty tools JSON plus 25% headroom
    expected_usd = ((input_tokens + tool_tokens) * 0.4 + 50 * 2.0) / 1_000_000
    assert estimate == pytest.approx(expected_usd)


def test_reconcile_spend_windowed_states(vault) -> None:
    # Old-day call ($1.00) must not break a windowed reconciliation starting today.
    old_file = usage_log.UsageLog(vault).folder() / "usage-20261201.jsonl"
    old_file.parent.mkdir(parents=True, exist_ok=True)
    old_file.write_text('{"ts":"2026-12-01T10:00:00+00:00","role":"lead","usd":1.0,"request_id":"rid-old"}\n', encoding="utf-8")

    usage_log.record_call(vault, role="lead", task="chat", model="m1", usd=0.025, request_id="rid-1")
    rid_res = usage_log.reserve_budget(vault, estimate_usd=0.01, role="lead", task="pending")
    usage_log.settle_budget(vault, rid_res["id"], outcome="unknown")

    def ok_transport(method: str, url: str, headers: dict, body, timeout: float):
        if "payment/checklist" in url:
            return {"status": 200, "body": {"stripe_balance": -9.95, "suspended": False, "billing_type": "prepaid"}}
        if url == deepinfra_api.REQUEST_COSTS_URL:
            assert body == {"requestIds": ["rid-1"]}
            return {"status": 200, "body": [{"requestId": "rid-1", "costNanoUsd": 25_000_000}]}
        return {"status": 404, "body": {}}

    rec = deepinfra_api.reconcile_spend(vault, api_key="k", start_time="2026-12-06T00:00:00", transport=ok_transport)
    assert rec["status"] == "reconciled"
    assert rec["window_local_usd"] == pytest.approx(0.025)
    assert rec["all_time_local_usd"] == pytest.approx(1.025)
    assert rec["matched_request_ids"] == ["rid-1"]
    assert rec["unmatched_local_request_ids"] == []
    assert rec["remote_credit_remaining_usd"] == 9.95
    assert rec["delta_usd"] == 0.0

    # Mismatch (> $0.01 delta)
    def mismatch_transport(method: str, url: str, headers: dict, body, timeout: float):
        if "payment/checklist" in url:
            return {"status": 200, "body": {"stripe_balance": -9.90}}
        return {"status": 200, "body": [{"requestId": "rid-1", "costNanoUsd": 150_000_000}]}

    mis = deepinfra_api.reconcile_spend(vault, api_key="k", start_time="2026-12-06T00:00:00", transport=mismatch_transport)
    assert mis["status"] == "mismatch"
    assert mis["delta_usd"] == pytest.approx(0.125)

    no_key = deepinfra_api.reconcile_spend(vault, api_key="")
    assert no_key["status"] == "remote_unavailable"

    usage_log.record_call(vault, role="lead", task="chat", model="m1", tokens_in=500, tokens_out=100)
    unpriced = deepinfra_api.reconcile_spend(vault, api_key="k", start_time="2026-12-06T00:00:00", transport=ok_transport)
    assert unpriced["status"] == "unpriced_local_calls"
    assert unpriced["unpriced_calls"] == 1


def test_reconcile_reports_aggregate_only_when_request_costs_are_unavailable(vault) -> None:
    usage_log.record_call(vault, role="lead", task="chat", model="Qwen/Model",
                          usd=0.02, request_id="rid-aggregate")

    def transport(method: str, url: str, headers: dict, body, timeout: float):
        if "payment/checklist" in url:
            return {"status": 200, "body": {"stripe_balance": -10.0}}
        if url == deepinfra_api.REQUEST_COSTS_URL:
            return {"status": 404, "body": {"detail": "Not Found"}}
        if url.startswith(deepinfra_api.PAYMENT_USAGE_URL):
            return {"status": 200, "body": {"months": [{
                "period": "2026.12",
                "items": [
                    {"model": {"model_name": "Qwen/Model"}, "cost": 0.02},
                    {"model": {"model_name": "ACE-Step/model"}, "cost": 12.5},
                ],
            }]}}
        return {"status": 404, "body": {}}

    result = deepinfra_api.reconcile_spend(vault, api_key="test-key", transport=transport)

    assert result["status"] == "aggregate_only"
    assert result["billing_precision"] == "account_aggregate"
    assert result["matched_request_ids"] == []
    assert result["remote_usage_usd"] is None
    assert result["remote_aggregate_usage_usd"] == pytest.approx(12.52)
    assert result["remote_aggregate_by_model"]["ACE-Step/model"] == pytest.approx(12.5)
    assert result["remote_aggregate_periods"] == ["2026.12"]
    # N5: all-time local spend never aligns with a monthly, account-wide remote total.
    assert result["remote_aggregate_window_aligned"] is False
    assert result["remote_aggregate_scope"] == "account"
    assert any("HTTP 404" in error for error in result["errors"])

    monthly = deepinfra_api.reconcile_spend(
        vault, api_key="test-key", start_time="2026-12-01T00:00:00Z", transport=transport)
    assert monthly["remote_aggregate_window_aligned"] is True

    windowed = deepinfra_api.reconcile_spend(
        vault,
        api_key="test-key",
        start_time="2026-12-07T00:00:00Z",
        transport=transport,
    )
    assert windowed["status"] == "aggregate_only"
    assert windowed["remote_aggregate_periods"] == ["2026.12"]
    assert windowed["remote_aggregate_window_aligned"] is False


def test_loop_fit_context_clamps_observed_max_model_len_and_narrows_small_window(vault) -> None:
    providers.record_observed_context_limit("deepinfra", "deepseek/v3-test", 32768)
    assert providers.observed_context_limit("deepinfra", "deepseek/v3-test") == 32768

    prov = Scripted(lambda s, m, t: Reply(text="ok"))
    prov.name = "deepinfra"
    prov.model = "deepseek/v3-test"
    loop = Loop(vault, prov, tier="contribute", extras={"use_tool_bundles": True})
    loop.context_limit = 131072
    loop.profile_output_budget = 4096

    # Small window (32768) clamps bound and narrows tools to <= 18 core tools (FND-15).
    tools = loop.tools()
    assert len(tools) <= agent_runtime.SMALL_WINDOW_CAP
    trace = loop.ctx.extras.get("bundle_offer_trace") or {}
    assert trace.get("omitted_by_reason", {}).get("small_window_narrowed", 0) > 0

    # Inject tokenize_fn returning live max_model_len = 8192 and verify clamping.
    loop.ctx.extras["tokenize_fn"] = lambda model, msgs, tdefs: {
        "ok": True,
        "token_count": 500 if len(msgs) <= 1 else 1500,
        "max_model_len": 8192,
    }
    sys_out, view_out, report = loop._fit_context("sys", [{"role": "user", "content": "hi"}], tools)
    assert report["bound"] == 8192
    assert report["bound_source"] == "observed_limit"


def test_loop_uses_count_tokens_as_an_approximate_fallback(vault, monkeypatch) -> None:
    monkeypatch.setenv("DEEPINFRA_API_KEY", "test-token")
    loop = Loop(vault, OpenAICompatible("https://api.deepinfra.com/v1", model="listed/model"))
    monkeypatch.setattr(
        deepinfra_api,
        "tokenize",
        lambda *args, **kwargs: {"ok": False, "error": "model_not_found"},
    )
    seen = {}

    def count(api_key, model, messages, *, system="", timeout=15.0, transport=None):
        seen.update(api_key=api_key, model=model, messages=messages, system=system)
        return {"ok": True, "input_tokens": 9}

    monkeypatch.setattr(deepinfra_api, "count_tokens", count)
    count, max_len, method = loop._tokenize_payload(
        "system prompt", [{"role": "user", "content": "question"}], []
    )

    assert (count, max_len) == (9, None)
    assert method == "DeepInfra count_tokens approximate"
    assert seen == {
        "api_key": "test-token",
        "model": "listed/model",
        "messages": [{"role": "user", "content": "question"}],
        "system": "system prompt",
    }


def test_budget_and_reconcile_http_routes(vault, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("LIBRARIAN_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.delenv("DEEPINFRA_API_KEY", raising=False)
    vault.set_setting("budget", "ceiling_usd", 1.50)
    usage_log.record_call(vault, role="ocr", task="page", model="m1", usd=0.25, request_id="rid-app-1")

    app = App(vault, token="budget-tok", keys=KeyStore(use_keyring=False), broker_timeout=5, host_managed=False)
    server = build(app)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        client = Client(server, "budget-tok")
        status, body = client.get("/api/budget")
        assert status == 200
        assert body["ceiling_usd"] == 1.50
        assert body["spent_usd"] == 0.25
        assert body["committed_usd"] == 0.25
        assert body["remaining_usd"] == 1.25
        assert body["over"] is False
        assert "by_ledger" in body

        status, rec = client.get("/api/spend/reconcile")
        assert status == 200
        assert rec["status"] == "remote_unavailable"
        assert rec["local_request_ids"] == ["rid-app-1"]
    finally:
        server.shutdown()
        app.close_runtime()


def test_http_400_lower_than_card_replays_into_next_loop_allocation(vault, monkeypatch) -> None:
    """D1 #2: lower-than-card HTTP 400 cap recorded on OpenAICompatible replays through wrappers into Loop._fit_context()."""
    import io
    import json as json_mod
    import urllib.request
    from resource_librarian.agent_runtime import SMALL_WINDOW_CAP
    from resource_librarian.hosts import Host, HostLimiter, LimitedProvider

    model = "deepseek/d1-replay-test"
    url = "https://api.deepinfra.com/v1/openai/chat/completions"

    class _Resp:
        def __init__(self, payload: dict):
            self._data = json_mod.dumps(payload).encode("utf-8")
            self.headers = {"x-request-id": "req-d1-2"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return self._data

    calls = {"n": 0}

    def fake_urlopen(req, timeout=120):
        calls["n"] += 1
        if calls["n"] == 1:
            body = b'{"error": {"message": "This model\'s maximum context length is 16384 tokens."}}'
            raise urllib.error.HTTPError(url, 400, "Bad Request", {}, io.BytesIO(body))
        return _Resp({
            "id": "chatcmpl-d1",
            "model": model,
            "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 2},
        })

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    with providers._OBSERVED_LIMITS_LOCK:
        providers._OBSERVED_CONTEXT_LIMITS.pop(("deepinfra", model.casefold()), None)
        providers._OBSERVED_CONTEXT_LIMITS.pop(("preset-deepinfra", model.casefold()), None)

    inner = OpenAICompatible("https://api.deepinfra.com/v1/openai", model=model, name="custom-gateway")
    host = Host("preset-deepinfra", "DeepInfra", "openai", "https://api.deepinfra.com/v1/openai").normalise()
    wrapped = LimitedProvider(inner, host, HostLimiter())

    # First call hits HTTP 400 (lower than 131072 card); OpenAICompatible._send_rendered records 16384.
    with pytest.raises(providers.ProviderError, match="16384"):
        wrapped.chat("sys", [{"role": "user", "content": "hi"}], [], max_tokens=256)
    assert calls["n"] == 1
    assert providers.observed_context_limit("deepinfra", model) == 16384

    # Next Loop wraps the same LimitedProvider/OpenAICompatible chain and must clamp to 16384.
    loop = Loop(vault, wrapped, tier="contribute", extras={"use_tool_bundles": True})
    loop.context_limit = 131072
    loop.profile_output_budget = 2048
    _, _, fit = loop._fit_context("System prompt.", [{"role": "user", "content": "What notes exist?"}],
                                 loop.tools())
    assert fit["bound"] == 16384
    assert fit["bound_source"] == "observed_limit"
    assert len(loop.tools()) <= SMALL_WINDOW_CAP

    # Subsequent call on wrapped succeeds without hitting the old 131072 overshoot.
    reply = wrapped.chat("sys", [{"role": "user", "content": "ok"}], [], max_tokens=256)
    assert reply.text == "ok"
    assert calls["n"] == 2
