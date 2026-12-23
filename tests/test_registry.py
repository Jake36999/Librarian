from typing import Literal

import pytest

from resource_librarian.registry import MAX_LIMIT, MAX_TEXT, Card, Context, Registry, ToolSpec


@pytest.fixture
def reg() -> Registry:
    r = Registry()

    @r.tool("echo", tier="consult", effect="read", needs_vault=False, card=Card("Echo"))
    def echo(ctx, text: str, limit: int = 5, flag: bool = False,
             items: list[str] | None = None, mode: Literal["a", "b"] = "a") -> dict:
        """Say it back."""
        return {"text": text, "limit": limit, "flag": flag, "items": items, "mode": mode}

    @r.tool("write", tier="curate", effect="vault_write", scope="library", needs_vault=False,
            card=Card("Write"))
    def write(ctx) -> dict:
        return {"ok": True}

    @r.tool("needs", tier="consult", effect="read", card=Card("Needs a vault"))
    def needs(ctx) -> dict:
        return {"ok": True}

    @r.tool("boom", tier="consult", effect="read", needs_vault=False, card=Card("Raises"))
    def boom(ctx) -> dict:
        raise RuntimeError("kaput")

    return r


def test_unregistered_tool_is_refused(reg):
    out = reg.call("rm_rf", {}, Context(tier="curate"))
    assert out["refused"] == "CLOSED_ACTION_REGISTRY"


def test_tier_is_enforced_by_name(reg):
    out = reg.call("write", {}, Context(tier="consult"))
    assert out["refused"] == "TIER_REFUSED" and "curate" in out["detail"]
    assert reg.call("write", {}, Context(tier="curate")) == {"ok": True}


def test_vault_required(reg):
    assert reg.call("needs", {}, Context())["refused"] == "VAULT_REQUIRED"


def test_exceptions_become_structured_errors(reg):
    out = reg.call("boom", {}, Context())
    assert out["error"] == "failed" and "kaput" in out["detail"]


def test_an_unexpected_failure_keeps_its_traceback_in_the_library_log_not_in_the_result(reg, tmp_path):
    """2026-12-03: `IntegrityError: UNIQUE constraint failed: note.path` left no way to find its source."""
    from types import SimpleNamespace
    ctx = Context(vault=SimpleNamespace(librarian=tmp_path / ".librarian"))
    out = reg.call("boom", {}, ctx)
    assert "Traceback" not in str(out) and "kaput" in out["detail"]
    logged = (tmp_path / ".librarian" / "logs" / "tool-failures.log").read_text(encoding="utf-8")
    assert " boom\n" in logged and "RuntimeError: <message 5 chars fp=" in logged and "in boom" in logged
    assert "kaput" not in logged.replace('raise RuntimeError("kaput")', "")   # the source line stays; the message does not


def test_unknown_arguments_are_refused_not_dropped(reg):
    out = reg.call("echo", {"text": "hi", "limt": 3}, Context())
    assert out["error"] == "invalid_arguments" and "limt" in out["detail"]


def test_missing_required_argument(reg):
    assert reg.call("echo", {}, Context())["error"] == "invalid_arguments"


def test_coercion_is_reported(reg):
    out = reg.call("echo", {"text": 42, "limit": "999", "flag": "yes", "items": "one"},
                   Context())
    assert out["text"] == "42" and out["limit"] == MAX_LIMIT and out["flag"] is True
    assert out["items"] == ["one"]
    joined = " ".join(out["adjusted_arguments"])
    assert "clamped" in joined and "flag" in joined and "one-item list" in joined


def test_text_is_bounded_and_control_characters_removed(reg):
    out = reg.call("echo", {"text": "a\x00b" + "x" * (MAX_TEXT + 10)}, Context())
    assert len(out["text"]) <= MAX_TEXT and "\x00" not in out["text"]


def test_enum_is_enforced(reg):
    assert reg.call("echo", {"text": "t", "mode": "c"}, Context())["error"] == "invalid_arguments"


def test_schema_is_generated_from_the_signature(reg):
    schema = reg.get("echo").json_schema()
    assert schema["required"] == ["text"]
    assert schema["properties"]["limit"] == {"type": "integer", "default": 5}
    assert schema["properties"]["items"]["type"] == "array"
    assert schema["properties"]["mode"]["enum"] == ["a", "b"]
    assert schema["additionalProperties"] is False


def test_for_tier_is_cumulative(reg):
    assert {t.name for t in reg.for_tier("consult")} == {"echo", "needs", "boom"}
    assert "write" in {t.name for t in reg.for_tier("curate")}


def test_declaration_errors():
    r = Registry()
    with pytest.raises(ValueError):
        r.tool("x", tier="admin", effect="read", card=Card("x"))
    with pytest.raises(TypeError):
        @r.tool("y", tier="consult", effect="read", card=Card("y"))
        def y(text: str):
            return {}

    @r.tool("z", tier="consult", effect="read", card=Card("z"))
    def z(ctx):
        return {}
    with pytest.raises(ValueError):
        r.tool("z", tier="consult", effect="read", card=Card("z"))(z)


def test_annotations_follow_effect(reg):
    assert reg.get("echo").annotations()["readOnlyHint"] is True
    assert reg.get("write").annotations()["readOnlyHint"] is False


# -- dynamic registration (MCP servers) -----------------------------------------

def _bridge(ctx, **kwargs):
    return kwargs


def external_spec(name="mcp__demo__search", schema=None):
    return ToolSpec(
        name=name, fn=_bridge, tier="contribute", effect="read", card=Card("An MCP tool"),
        needs_vault=False, external=True,
        schema=schema or {"type": "object", "properties": {
            "query": {"type": "string"}, "limit": {"type": "integer", "default": 5},
            "mode": {"type": "string", "enum": ["a", "b"]}},
            "required": ["query"], "additionalProperties": False})


def test_register_adds_an_external_tool_and_it_is_callable(reg):
    reg.register(external_spec())
    out = reg.call("mcp__demo__search", {"query": "x"}, Context(tier="contribute"))
    assert out.pop('access')['sources'][0]['authorship'] == 'third_party'
    assert out == {"query": "x"}


def test_register_refuses_a_non_external_spec(reg):
    with pytest.raises(ValueError):
        reg.register(ToolSpec(name="not_external", fn=_bridge, tier="consult", effect="read",
                              card=Card("x"), needs_vault=False))


def test_register_refuses_to_shadow_a_vault_tool_name(reg):
    with pytest.raises(ValueError):
        reg.register(external_spec(name="echo"))


def test_register_replaces_an_existing_external_tool_on_reconnect(reg):
    reg.register(external_spec())
    reg.register(external_spec(schema={"type": "object", "properties": {
        "query": {"type": "string"}}, "required": ["query"], "additionalProperties": False}))
    assert "limit" not in reg.get("mcp__demo__search").json_schema()["properties"]


def test_unregister_removes_only_external_tools(reg):
    reg.register(external_spec())
    reg.unregister("mcp__demo__search")
    assert "mcp__demo__search" not in reg
    reg.unregister("echo")                          # a vault tool: silently left alone
    assert "echo" in reg


def test_external_names_lists_only_external_tools(reg):
    reg.register(external_spec())
    assert reg.external_names() == ["mcp__demo__search"]


def test_coerce_uses_the_external_schema_not_fn_hints(reg):
    reg.register(external_spec())
    out = reg.call("mcp__demo__search", {"query": "x", "limit": "3"}, Context(tier="contribute"))
    provenance = out.pop('access')
    assert provenance['provenance_sources']
    assert not provenance['taint_sources']
    assert out == {"query": "x", "limit": 3}
    missing = reg.call("mcp__demo__search", {}, Context(tier="contribute"))
    assert missing["error"] == "invalid_arguments"
    unknown = reg.call("mcp__demo__search", {"query": "x", "nope": 1}, Context(tier="contribute"))
    assert unknown["error"] == "invalid_arguments" and "nope" in unknown["detail"]
    bad_enum = reg.call("mcp__demo__search", {"query": "x", "mode": "c"}, Context(tier="contribute"))
    assert bad_enum["error"] == "invalid_arguments"


def test_a_python_type_error_inside_a_tool_is_logged_with_its_arguments(tmp_path):
    """read_project failed "'NoneType' object is not iterable" as an argument
    error and left nothing saying where, or with which arguments. A tool refusing its arguments
    (an explicit raise) and a call that cannot bind stay unlogged."""
    from types import SimpleNamespace
    r = Registry()

    @r.tool("iterates", tier="consult", effect="read", needs_vault=False, card=Card("Bug"))
    def iterates(ctx, path: str = "") -> dict:
        return {"n": len(list(None))}

    @r.tool("refuses", tier="consult", effect="read", needs_vault=False, card=Card("Refuses"))
    def refuses(ctx, path: str = "") -> dict:
        raise TypeError(f"{path!r} is not a file")

    @r.tool("needs_arg", tier="consult", effect="read", needs_vault=False, card=Card("Needs"))
    def needs_arg(ctx, path: str) -> dict:
        return {}

    ctx = Context(vault=SimpleNamespace(librarian=tmp_path / ".librarian"))
    log = tmp_path / ".librarian" / "logs" / "tool-failures.log"
    out = r.call("iterates", {"path": "big.py"}, ctx)
    assert out["error"] == "invalid_arguments" and "NoneType" in out["detail"]
    logged = log.read_text(encoding="utf-8")
    assert " iterates\n" in logged and "=<str 6 chars fp=" in logged and "in iterates" in logged
    assert "path=<" not in logged
    assert "big.py" not in logged                       # A value never reaches the log
    assert r.call("refuses", {"path": "x"}, ctx)["error"] == "invalid_arguments"
    assert r.call("needs_arg", {}, ctx)["error"] == "invalid_arguments"
    assert " refuses\n" not in log.read_text(encoding="utf-8")
    assert " needs_arg\n" not in log.read_text(encoding="utf-8")

def test_operation_completion_uncertainty_survives_registry(reg):
    from resource_librarian.coordination import OperationCompletionUncertain

    def interrupted(ctx, **kwargs):
        raise OperationCompletionUncertain("op-123", OSError("sync failed"))

    from dataclasses import replace

    spec = replace(external_spec(), fn=interrupted)
    reg.register(spec)
    result = reg.call(spec.name, {"query": "test"}, Context(tier="contribute"))
    assert result["error"] == "operation_completion_uncertain"
    assert result["operation_id"] == "op-123"
    assert result["effect_uncertain"] is True


def test_financial_uncertainty_survives_registry_and_mcp_result(reg):
    from dataclasses import replace
    from resource_librarian.mcp_server import as_result
    from resource_librarian.usage_log import ReservationDurabilityUncertain

    def interrupted(ctx, **kwargs):
        raise ReservationDurabilityUncertain("reservation-123", "settle")

    spec = replace(external_spec(), fn=interrupted)
    reg.register(spec)
    result = reg.call(spec.name, {"query": "test"}, Context(tier="contribute"))
    assert result["error"] == "reservation_durability_uncertain"
    assert result["reservation_id"] == "reservation-123"
    assert result["transition"] == "settle" and result["effect_uncertain"] is True
    assert as_result(result).structured_content["reservation_id"] == "reservation-123"


def test_commission_settlement_uncertainty_survives_registry_and_mcp_result(reg):
    from dataclasses import replace
    from resource_librarian.commissions import CommissionSettlementUncertain
    from resource_librarian.mcp_server import as_result

    def interrupted(ctx, **kwargs):
        raise CommissionSettlementUncertain("attempt-77")

    spec = replace(external_spec(), fn=interrupted)
    reg.register(spec)
    result = reg.call(spec.name, {"query": "test"}, Context(tier="contribute"))
    assert result["error"] == "commission_settlement_uncertain"
    assert result["tool"] == spec.name
    assert result["request_id"] == "attempt-77" and result["transition"] == "settle"
    assert result["effect_uncertain"] is True
    assert "Reconcile the commission settlement" in result["detail"]
    assert as_result(result).structured_content["effect_uncertain"] is True
