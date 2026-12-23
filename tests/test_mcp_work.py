"""The external MCP process discovers and executes the active Core's work surface."""
import json
import os
import sys
from datetime import datetime, timedelta, timezone

import anyio
import pytest

pytest.importorskip("mcp")
from mcp import Client, StdioServerParameters  # noqa: E402

from resource_librarian.mcp_server import LibrarianServer, describe_tool  # noqa: E402
from resource_librarian.registry import REGISTRY  # noqa: E402
from resource_librarian.work_ledger import digest  # noqa: E402
from test_mcp import live_core  # noqa: E402,F401 (shared real HTTP Core fixture)
from test_mcp_client import fake_definition  # noqa: E402
from test_mcp_builtin_geo import service  # noqa: E402,F401 (real token-protected HTTP service)
from test_work_service import configured, spec, wait  # noqa: E402
from test_delegation_controller import toy, implementation_ticket, git  # noqa: E402,F401


def stdio(vault, tier="contribute"):
    return StdioServerParameters(
        command=sys.executable, args=["-m", "resource_librarian", "mcp", "--tier", tier],
        env={**os.environ, "LIBRARIAN_VAULT": str(vault.root)})


def drive(vault, script, mode="auto"):
    async def main():
        async with Client(stdio(vault), mode=mode) as client:
            def call(name, **arguments):
                reply = anyio.from_thread.run(client.call_tool, name, arguments)
                value = reply.structured_content or json.loads(reply.content[0].text)
                assert reply.is_error == ("error" in value)
                return value
            return await anyio.to_thread.run_sync(script, call)
    return anyio.run(main)


def commission(app, ticket):
    return app.person_call("grant_commission", {
        "process": "work-ticket", "inputs": {"ticket_id": ticket["id"], "spec_sha256": digest(ticket["spec"])},
        "permitted_decisions": [],
        "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        "step_budget": 50, "spend_ceiling_usd": 1})


def test_separate_mcp_process_preserves_reservation_uncertainty_through_http(vault, live_core, monkeypatch):
    from dataclasses import replace
    from resource_librarian import keys
    from resource_librarian.usage_log import ReservationDurabilityUncertain

    # This fixture has no provider secrets; keep the test independent of the
    # host user's Windows Credential Manager and its access policy.
    monkeypatch.setattr(keys, "_keyring", lambda: None)
    live_core(vault)
    original = REGISTRY.get("rules")

    def interrupted(ctx):
        raise ReservationDurabilityUncertain("reservation-synthetic", "settle")

    monkeypatch.setitem(REGISTRY._tools, "rules", replace(original, fn=interrupted))

    def check(call):
        result = call("rules")
        assert result["error"] == "reservation_durability_uncertain"
        assert result["reservation_id"] == "reservation-synthetic"
        assert result["transition"] == "settle" and result["effect_uncertain"] is True

    drive(vault, check)


def test_separate_mcp_process_preserves_structured_work_effect_identity(vault, live_core, monkeypatch):
    from dataclasses import replace
    from resource_librarian import keys
    from resource_librarian.work_ledger import WorkEffectUncertain

    monkeypatch.setattr(keys, "_keyring", lambda: None)
    live_core(vault)
    original = REGISTRY.get("rules")
    identity = {"error": "reservation_durability_uncertain", "effect_uncertain": True,
                "reservation_id": "reservation-helper-17", "transition": "settle",
                "operation_id": "delegated-attempt-9"}
    structured = {"code": "work_effect_uncertain", "state": "unresolved", **identity}

    def interrupted(ctx):
        raise WorkEffectUncertain(identity)

    monkeypatch.setitem(REGISTRY._tools, "rules", replace(original, fn=interrupted))

    def check(call):
        result = call("rules")
        assert result["error"] == "work_effect_uncertain", result
        assert result["effect_uncertain"] is True
        assert result["reconciliation"] == structured

    drive(vault, check)


def test_separate_mcp_process_preserves_persisted_delegated_work_uncertainty(
        vault, live_core, monkeypatch):
    import importlib
    from resource_librarian import keys

    # The helper result is injected locally; this test exercises persistence and
    # the real MCP -> Core HTTP route without making a provider request.
    monkeypatch.setattr(keys, "_keyring", lambda: None)
    service, ctx, _workers = configured(vault)
    app = live_core(vault, work_route=ctx.extras["work_route"])
    request = {**spec(), "execution_path": "helpers",
               "tasks": [{"id": "t1", "question": "What does the evidence say?",
                          "source_ids": ["a"]}]}
    ticket = service.create(ctx, request, "mcp-persisted-uncertainty")
    grant = commission(app, ticket)
    assert "error" not in grant, grant
    service.prepare(ctx, ticket["id"], ticket["version"], "prepare")
    planned = wait(service, ticket["id"])
    identity = {"error": "reservation_durability_uncertain", "effect_uncertain": True,
                "reservation_id": "reservation-helper-18", "transition": "settle",
                "operation_id": "delegated-attempt-18"}
    delegate_module = importlib.import_module("resource_librarian.tools.delegate")
    monkeypatch.setattr(delegate_module, "delegate", lambda child, questions, tier=2: {
        "results": [identity],
    })
    service.approve(ctx, ticket["id"], planned["version"],
                    planned["proposal"]["sha256"], "approve")
    blocked = wait(service, ticket["id"])
    expected = {"code": "work_effect_uncertain", "state": "unresolved", **identity}
    assert blocked["status"] == "blocked"
    assert blocked["effect_uncertainty"] == expected

    def check(call):
        public = call("work_get", ticket_id=ticket["id"])
        assert public["effect_uncertainty"] == expected
        result = call("work_resume", ticket_id=ticket["id"], version=public["version"],
                      resolution="retry", request_key="must-not-replay-through-mcp",
                      commission_id=grant["commission_id"])
        assert result["error"] == "work_effect_uncertain"
        assert result["effect_uncertain"] is True
        assert result["reconciliation"] == expected
        after = call("work_get", ticket_id=ticket["id"])
        assert after["effect_uncertainty"] == expected

    drive(vault, check)


def test_separate_process_discovers_calls_and_removes_core_connected_tools(vault, live_core, capsys):
    app = live_core(vault)
    manager = app.mcp
    manager.set_server("fake", fake_definition())
    manager.accept("fake")
    manager.set_library_enabled("fake", True)
    assert manager.sync()["fake"]["connected"]
    app.broker.set_tool("mcp__fake__echo", "allow")

    async def main():
        async with Client(stdio(vault)) as client:
            listed = {tool.name: tool for tool in (await client.list_tools()).tools}
            expected = describe_tool(REGISTRY.get("mcp__fake__echo"))
            assert listed[expected.name] == expected
            assert listed["work_create"].meta["librarian/group"] == "work"
            assert "work_reconcile" not in listed
            reply = await client.call_tool("mcp__fake__echo", {"text": "through one surface"})
            assert not reply.is_error
            assert "through one surface" in reply.structured_content["content"]
            manager.set_library_enabled("fake", False)
            await anyio.to_thread.run_sync(manager.sync)
            assert "mcp__fake__echo" not in {tool.name for tool in (await client.list_tools()).tools}
            refused = await client.call_tool("mcp__fake__echo", {"text": "disabled"})
            assert refused.is_error
    anyio.run(main)
    # A wrapper without a Core must not list another process-local manager's tools.
    manager.set_library_enabled("fake", True)
    manager.sync()
    assert all(not tool.name.startswith("mcp__fake__") for tool in LibrarianServer(None).tools())
    assert "connected tools could not be discovered" in capsys.readouterr().err


def test_discovery_is_authenticated_capped_and_library_scoped(vault, tmp_path, live_core):
    import urllib.error
    import urllib.request
    from resource_librarian import connection
    from resource_librarian.init import init
    from resource_librarian.vault import Vault
    init(tmp_path / "other", name="Other")
    other = Vault(tmp_path / "other")
    other_app = live_core(other)
    app = live_core(vault)
    app.mcp.set_server("fake", fake_definition())
    app.mcp.accept("fake")
    app.mcp.set_library_enabled("fake", True)
    assert app.mcp.sync()["fake"]["connected"]
    assert "mcp__fake__echo" in {t.name for t in LibrarianServer(vault, "contribute").tools()}
    assert "mcp__fake__echo" not in {t.name for t in LibrarianServer(other, "contribute").tools()}
    assert other_app.mcp_tools("curate")["tier"] == "contribute"
    assert "work_reconcile" not in {t["name"] for t in app.mcp_tools("curate")["tools"]}
    record = connection.load(vault.root)
    url = record["url"] + "/api/mcp/tools"
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(url, timeout=10)
    assert exc.value.code == 403
    request = urllib.request.Request(url + "?tier=curate", headers={"X-Librarian-Token": record["token"]})
    with urllib.request.urlopen(request, timeout=10) as response:
        inventory = json.load(response)
    assert inventory["tier"] == "contribute"
    assert "work_reconcile" not in {tool["name"] for tool in inventory["tools"]}
    request = urllib.request.Request(url + "?tier=invented", headers={"X-Librarian-Token": record["token"]})
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(request, timeout=10)
    assert exc.value.code == 400
    request = urllib.request.Request(url, headers={"X-Librarian-Token": record["token"], "Host": "example.org"})
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(request, timeout=10)
    assert exc.value.code == 403


def test_builtin_geo_service_is_listed_without_a_person_level_config_entry(vault, live_core, service):
    url, token = service
    app = live_core(vault)
    app.mcp.set_builtin("geo-grapher", {"url": url, "headers": {"X-Geo-Token": token},
                                        "provenance_authority": "geographer"})
    assert "geo-grapher" not in app.mcp.servers()
    assert app.mcp.sync()["geo-grapher"]["connected"]
    app.broker.set_tool("mcp__geo-grapher__echo", "allow")

    async def main():
        async with Client(stdio(vault)) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            assert "mcp__geo-grapher__echo" in tools
            assert tools["mcp__geo-grapher__echo"].annotations.open_world_hint is False
            assert token not in json.dumps([tool.model_dump(by_alias=True) for tool in tools.values()])
            reply = await client.call_tool("mcp__geo-grapher__echo", {"text": "library-owned"})
            assert not reply.is_error and "library-owned" in reply.structured_content["content"]
    anyio.run(main)


@pytest.mark.parametrize("mode", ["legacy", "auto"])
def test_research_ticket_runs_through_stdio_with_commission_and_reconnect(vault, live_core, mode):
    _, ctx, workers = configured(vault)
    request = spec()
    extracts = [{"source_id": "a", "quote": "Evidence is useful.", "locator": "line 1", "use": "supports finding"}]
    for index in range(1, 6):
        name = f"evidence-{index}.txt"
        quote = f"Source {index} supplies distinct evidence."
        (vault.root / name).write_text(quote + "\n", encoding="utf-8")
        request["sources"].append({"id": name, "reason": "required evidence", "arguments": {"path": name}})
        extracts.append({"source_id": name, "quote": quote, "locator": "line 1", "use": "supports finding"})
    workers["research_helper"].answers = iter([json.dumps({"extracts": extracts, "findings": [], "gaps": []})])
    app = live_core(vault, work_route=ctx.extras["work_route"])
    service = app._work_service()

    def prepare(call):
        full = call("work_contract")
        assert full["schema_version"] == 1
        text = ""
        offset = 0
        while offset is not None:
            page = call("work_contract", offset=offset, max_chars=900)
            assert page["offset"] == offset
            assert page["text"]
            text += page["text"]
            offset = page["next_offset"]
        assert json.loads(text) == {key: value for key, value in full.items() if key != "access"}
        created = call("work_create", spec=request, request_key="create")
        ticket = call("work_get", ticket_id=created["id"])
        refused = call("work_approve", ticket_id=ticket["id"], version=ticket["version"],
                       proposal_sha256="forged", request_key="uncommissioned")
        assert refused.get("error") == "refused"
        grant = commission(app, ticket)
        assert "error" not in grant, grant
        out = call("work_prepare", ticket_id=ticket["id"], version=ticket["version"],
                   request_key="prepare", commission_id=grant["commission_id"])
        assert "error" not in out, out
        prepared = wait(service, ticket["id"])
        assert prepared["status"] == "awaiting_approval", prepared
        return created, prepared, grant

    created, prepared, grant = drive(vault, prepare, mode)

    def finish(call):
        # Both the transport session and stdio process have changed.
        assert call("work_create", spec=request, request_key="create") == created
        arguments = dict(ticket_id=prepared["id"], version=prepared["version"],
                         proposal_sha256=prepared["proposal"]["sha256"], request_key="approve",
                         commission_id=grant["commission_id"])
        assert "error" not in call("work_approve", **arguments)
        completed = wait(service, prepared["id"])
        assert completed["status"] == "completed", completed
        assert completed["outcome"] == "verified_extracts"
        assert "error" not in call("work_approve", **arguments)  # retry cannot redispatch
        assert workers["research_helper"].calls == 1
        read = call("work_get", ticket_id=completed["id"])
        assert read.get("candidate") is None and read["result"] == completed["result"]
        parts, offset = [], 0
        while True:
            result = call("read_result", handle=completed["result"], offset=offset, max_chars=1000)
            assert "error" not in result, result
            parts.append(result["text"])
            if result["complete"]:
                break
            assert result["next_offset"] > offset
            offset = result["next_offset"]
        assert len(parts) > 1
        extracted = json.loads("".join(parts))
        assert {entry["source_id"] for entry in extracted["extracts"]} == {source["id"] for source in request["sources"]}
        assert all(entry["locator_verified"] for entry in extracted["extracts"])
        assert completed["usage"]["reserved_usd"] == pytest.approx(0)
        events = call("work_events", ticket_id=completed["id"])
        assert events["cursor"] > 0
        assert call("work_events", ticket_id=completed["id"], after=events["cursor"])["events"] == []
        assert any(t["id"] == completed["id"] for t in call("work_list")["tickets"])
        refused = call("work_reconcile", reason="an agent cannot grant itself authority")
        assert refused.get("refused") == "TIER_REFUSED"
        updated = call("work_update", ticket_id=completed["id"], version=completed["version"],
                       changes={"objective": "Extract evidence for a revised question"}, request_key="revise",
                       commission_id=grant["commission_id"])
        assert updated["status"] == "planning", updated
        revised = call("work_get", ticket_id=completed["id"])
        assert revised["approval"] is None and revised["result"] is None
        # The old commission cannot authorize the revised specification.
        refused = call("work_approve", **arguments)
        assert refused.get("error") == "refused", refused
    drive(vault, finish, mode)


@pytest.mark.parametrize("target,moved,interrupted", [
    ("candidate", False, False), ("landed", False, False), ("landed", True, False),
    ("candidate", False, True)])
def test_development_ticket_through_stdio_retains_candidate_and_landing_boundary(toy, tmp_path, live_core, target, moved, interrupted):
    from resource_librarian.providers import ProviderError
    busy = [ProviderError("busy", category="provider_rate_limited") for _ in range(3)]
    for error in busy:
        error.status_code, error.retry_after = 429, 0
    _, ctx, workers, template = implementation_ticket(toy, tmp_path, [*(busy if interrupted else []), "good"], target=target)
    app = live_core(ctx.vault, work_route=ctx.extras["work_route"])
    service = app._work_service()

    def script(call):
        nonlocal service
        created = call("work_create", spec=template["spec"], request_key="mcp-development")
        ticket = call("work_get", ticket_id=created["id"])
        grant = commission(app, ticket)
        assert "error" not in grant, grant
        args = {"ticket_id": ticket["id"], "request_key": "prepare", "commission_id": grant["commission_id"]}
        assert "error" not in call("work_prepare", version=ticket["version"], **args)
        ticket = wait(service, ticket["id"])
        assert ticket["status"] == "awaiting_approval", ticket
        if moved:
            git(toy, "commit", "--allow-empty", "-qm", "target advanced")
        original = git(toy, "rev-parse", "HEAD").strip()
        args["request_key"] = "approve"
        assert "error" not in call("work_approve", version=ticket["version"],
                                  proposal_sha256=ticket["proposal"]["sha256"], **args)
        ticket = wait(service, ticket["id"])
        if interrupted:
            assert ticket["status"] == "blocked", ticket
            assert workers["clerk"].calls == 3
            assert ticket["usage"]["reserved_usd"] == 0
            spent_before = ticket["usage"]["spent_usd"]
            # Reconstruct the Core-owned service from the durable ledger. The
            # original service has no live executor and cannot be reused.
            service.close()
            app.work_service = None
            service = app._work_service()
            assert "error" not in call("work_resume", ticket_id=ticket["id"], version=ticket["version"],
                                      resolution="provider is available", request_key="resume",
                                      commission_id=grant["commission_id"])
            ticket = wait(service, ticket["id"])
            assert ticket["usage"]["reserved_usd"] == 0
            # Only the successful worker and independent review add cost.
            assert ticket["usage"]["spent_usd"] - spent_before == pytest.approx(.002)
        assert ticket["candidate"], ticket
        assert ticket["status"] == ("blocked" if moved else "completed"), ticket
        assert ticket["outcome"] == ("candidate" if moved else target), ticket
        assert git(toy, "rev-parse", "HEAD").strip() == (ticket["candidate"] if target == "landed" and not moved else original)
        assert "error" not in call("read_result", handle=ticket["result"])
        assert workers["clerk"].calls == (4 if interrupted else 1)
        review_attempts = [attempt for attempt in ticket["attempts"]
                           if attempt["role"] == "oracle"]
        assert len(review_attempts) == 1, review_attempts
        assert review_attempts[0]["logical_slot"] == (
            f"review:implementation-review:{ticket['candidate']}")
    drive(ctx.vault, script)


def test_mcp_cancel_and_stale_update_do_not_dispatch_work(vault, live_core):
    _, ctx, workers = configured(vault)
    app = live_core(vault, work_route=ctx.extras["work_route"])

    def script(call):
        created = call("work_create", spec=spec(), request_key="cancel-me")
        ticket = call("work_get", ticket_id=created["id"])
        grant = commission(app, ticket)
        assert "error" not in grant, grant
        args = dict(ticket_id=ticket["id"], commission_id=grant["commission_id"])
        stale = call("work_update", version=0, changes={"objective": "changed"}, request_key="stale", **args)
        assert "WORK_VERSION" in stale.get("detail", ""), stale
        cancelled = call("work_cancel", version=ticket["version"], reason="no longer needed", request_key="cancel", **args)
        assert cancelled["status"] == "cancelled", cancelled
        assert call("work_get", ticket_id=ticket["id"])["status"] == "cancelled"
        assert all(worker.calls == 0 for worker in workers.values())
    drive(vault, script)
