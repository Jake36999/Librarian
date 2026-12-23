"""The project-file entry point shares the central raw-source boundary."""
import json

import pytest

from resource_librarian import access, tools  # noqa: F401
from resource_librarian.read_access import guard, request_raw, bound_raw_result
from resource_librarian.registry import Context, REGISTRY
from resource_librarian.rules import Refusal
from resource_librarian.session import SessionStore


@pytest.fixture
def project_read(vault, tmp_path, monkeypatch):
    from resource_librarian.tools import sessions
    root = tmp_path / 'external-project'
    root.mkdir()
    path = root / 'module.py'
    path.write_text('REFERENCE = 42\n', encoding='utf-8')
    monkeypatch.setattr(sessions, '_project_root', lambda *args: root)
    monkeypatch.setattr(access, '_native_authorship', lambda *args: 'third_party')
    sid = SessionStore(vault).new('explore', question='Read project reference').id
    ctx = Context(tier='contribute', vault=vault, session=sid, extras={'agent_tier': 2,
        'read_route': dict(model='scripted-helper', context_tokens=262144, prompt_tokens=1000,
                           visible_output_tokens=4096, reasoning_reserve_tokens=0)})
    return ctx, path


@pytest.mark.parametrize('authorship', ['third_party', None])
def test_authorized_project_read_does_not_depend_on_source_authorship(project_read, monkeypatch, authorship):
    ctx, _ = project_read
    monkeypatch.setattr(access, '_native_authorship', lambda *args: authorship)
    assert guard(REGISTRY.get('read_project'), {'path': 'module.py'}, ctx) is None
    with pytest.raises(TypeError, match='inside the person-approved project'):
        guard(REGISTRY.get('read_project'), {'path': '../outside.py'}, ctx)


def test_project_listing_is_metadata_and_person_access_is_unchanged(project_read):
    ctx, _ = project_read
    assert guard(REGISTRY.get('read_project'), {'path': ''}, ctx) is None
    ctx.extras['caller_kind'] = 'person'
    assert guard(REGISTRY.get('read_project'), {'path': 'module.py'}, ctx) is None


def test_project_grant_is_one_call_and_pins_original_bytes(project_read):
    from resource_librarian.checkpoints import CheckpointStore
    from resource_librarian.read_access import _raw_grant
    ctx, path = project_read
    args = {'path': 'module.py'}
    spec = REGISTRY.get('read_project')
    request = request_raw(ctx, 'read_project', args)
    CheckpointStore(ctx.vault).resolve(request['checkpoint']['id'], 'approve')
    assert _raw_grant(spec, args, ctx, consume=True)
    assert not _raw_grant(spec, args, ctx, consume=True)
    request = request_raw(ctx, 'read_project', args)
    CheckpointStore(ctx.vault).resolve(request['checkpoint']['id'], 'approve')
    path.write_text('REFERENCE = 43\n', encoding='utf-8')
    assert not _raw_grant(spec, args, ctx, consume=False)
    # Changed source bytes still need no catalogue entry to be read under the
    # already authorized project root; the optional old grant is not authority.
    assert guard(spec, args, ctx) is None


def test_project_result_keeps_the_route_character_cap(project_read):
    from resource_librarian.mcp_client import external_result_limit
    ctx, _ = project_read
    result = bound_raw_result(REGISTRY.get('read_project'), {'text': 'x' * 100000}, ctx, {})
    assert result['truncated']
    assert len(json.dumps(result)) <= external_result_limit(262144)


def test_project_route_that_cannot_fit_text_returns_no_cursor(project_read, monkeypatch):
    ctx, _ = project_read
    monkeypatch.setattr("resource_librarian.tool_result_limits.external_result_limit", lambda _: 2048)
    result = bound_raw_result(REGISTRY.get("read_project"),
                              {"text": "next part", "offset": 77, "next_offset": None}, ctx, {})
    assert result["error"] == "read_allocation_exhausted"
    assert result["offset"] == 77
    assert "next_offset" not in result


def test_model_message_cap_preserves_json_and_contiguous_project_page():
    from resource_librarian.loop import RESULT_CHARS, _fit_project_result
    original = {"text": ('a\n"' * 12000), "offset": 120, "next_offset": None,
                "total_chars": 36120, "truncated": False, "sha256": "a" * 64}
    out = _fit_project_result(original)
    encoded = json.dumps(out, ensure_ascii=False, default=str)
    assert len(encoded) <= RESULT_CHARS
    assert json.loads(encoded) == out
    assert out["text"] == original["text"][:len(out["text"])]
    assert out["next_offset"] == 120 + len(out["text"])
    assert out["truncated"] is True and original["next_offset"] is None


def test_model_message_cap_fails_closed_when_metadata_exhausts_space():
    from resource_librarian.loop import RESULT_CHARS, _fit_project_result
    out = _fit_project_result({"text": "content", "offset": 5, "metadata": "x" * RESULT_CHARS})
    assert out["error"] == "read_allocation_exhausted"
    assert out["offset"] == 5 and "next_offset" not in out


def test_loop_records_only_its_final_project_page(project_read, monkeypatch):
    from resource_librarian import projects, providers
    from resource_librarian.loop import Loop
    from resource_librarian.tools import sessions

    ctx, path = project_read
    path.write_text("a" * 18000 + " late unique quotation", encoding="utf8")
    monkeypatch.setattr(projects, "log", lambda *args, **kwargs: None)
    monkeypatch.setattr(projects, "revision", lambda *args: "tree-1")
    monkeypatch.setattr(projects, "file_dirty", lambda *args: False)
    projects.set_enabled(ctx.vault, True)
    ctx.tier = "curate"
    ctx.extras["caller_kind"] = "person"
    loop = Loop(ctx.vault, providers.Scripted(lambda *_: None), extras={"use_tool_bundles": False})
    loop.ctx = ctx
    result = loop.call("read_project", {"path": "module.py"})
    assert "error" not in result, result
    assert result["next_offset"] < 18000
    assert sessions._quote_source(ctx, None, "project:module.py", "late unique quotation") == ("", "")
    later = loop.call("read_project", {"path": "module.py", "offset": result["next_offset"]})
    assert "late unique quotation" in later["text"]
    assert sessions._quote_source(ctx, None, "project:module.py", "late unique quotation")[0] == "project:module.py"
