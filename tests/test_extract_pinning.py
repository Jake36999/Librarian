"""Capability extraction never substitutes mutable metadata for a repository tree."""
from __future__ import annotations

import base64

import pytest

from resource_librarian import extract, intake, tools  # noqa: F401 - register tools
from resource_librarian.evidence import EvidenceStore
from resource_librarian.registry import Context, REGISTRY
from resource_librarian.rules import Refusal

from conftest import add_source


def repository(vault, *, tree: str = "tree-123", second_tree: str = "",
               include_structure: bool = True) -> None:
    store = EvidenceStore(vault)
    survey = store.put(
        "survey", "https://github.com/example/planner",
        {"paths": ["src/surveyed.py"], **({"tree_sha": tree} if tree else {})},
        fetched_at="2026-10-01T10:00:00Z")
    evidence = [survey.id]
    if second_tree:
        later = store.put(
            "survey", "https://github.com/example/planner",
            {"paths": ["src/later.py"], "tree_sha": second_tree},
            fetched_at="2026-10-03T10:00:00Z")
        evidence.append(later.id)
    if include_structure:
        structure = store.put(
            "code_structure", "https://github.com/example/planner (shallow clone)",
            {"modules": ["src/from-structure.py"]},
            fetched_at="2026-10-02T11:22:33Z")
        evidence.append(structure.id)
    add_source(vault.root, "planner", "A bounded planner.",
               extra_fm="evidence:\n" + "".join(f"- {item}\n" for item in evidence))


def test_plan_pins_every_component_to_survey_tree_not_component_timestamp(vault):
    repository(vault)

    planned = extract.plan(vault, "planner", offline=True)

    assert planned["revision"] == "tree-123"
    assert {item["path"] for item in planned["files"]} == {
        "src/surveyed.py", "src/from-structure.py"}
    assert {item["revision"] for item in planned["files"]} == {"tree-123"}
    assert "2026-10-02" not in str(planned)
    assert planned["plan_token"].startswith("extract-plan-v1:")
    assert extract.plan(vault, "planner", offline=True)["plan_token"] == \
        planned["plan_token"]
    assert extract.plan(vault, "planner", seed="surveyed", offline=True)["plan_token"] != \
        planned["plan_token"]


def test_plan_refuses_when_components_have_only_timestamp_like_revisions(vault):
    repository(vault, tree="")

    with pytest.raises(Refusal) as refused:
        extract.plan(vault, "planner", offline=True)

    assert refused.value.code == "PINNED_REVISION_REQUIRED"


def test_read_source_file_never_falls_back_to_default_branch(vault):
    repository(vault, tree="", include_structure=False)

    class NoFetch:
        def get(self, url):
            raise AssertionError(f"unpinned retrieval attempted: {url}")

    result = REGISTRY.call(
        "read_source_file", {"source": "planner", "path": "src/surveyed.py"},
        Context(tier="consult", vault=vault, extras={"fetcher": NoFetch(), "caller_kind": "person"}))

    assert result["refused"] == "PINNED_REVISION_REQUIRED"


def test_distinct_survey_tree_shas_are_ambiguous_not_first_one_wins(vault):
    repository(vault, tree="tree-123", second_tree="tree-456", include_structure=False)

    with pytest.raises(Refusal) as refused:
        extract.plan(vault, "planner", offline=True)
    assert refused.value.code == "PINNED_REVISION_REQUIRED"

    class NoFetch:
        def get(self, url):
            raise AssertionError(f"ambiguous retrieval attempted: {url}")

    result = REGISTRY.call(
        "read_source_file", {"source": "planner", "path": "src/surveyed.py"},
        Context(tier="consult", vault=vault, extras={"fetcher": NoFetch(), "caller_kind": "person"}))
    assert result["refused"] == "PINNED_REVISION_REQUIRED"


def test_materialize_requires_the_reviewed_plan_revision(vault):
    repository(vault, include_structure=False)
    planned = extract.plan(vault, "planner", offline=True)
    api = "https://api.github.com/repos/example/planner"
    replay = intake.Replay({
        f"{api}/git/trees/tree-123?recursive=1": {
            "tree": [{"path": "src/surveyed.py", "type": "blob", "sha": "blob-1"}]},
        f"{api}/git/blobs/blob-1": {
            "content": base64.b64encode(b"def surveyed():\n    return True\n").decode()},
    })

    ctx = Context(tier="curate", vault=vault, extras={"fetcher": replay})
    missing = REGISTRY.call("extract_materialize", {"source": "planner"}, ctx)
    assert missing["refused"] == "PINNED_REVISION_REQUIRED"

    missing_token = REGISTRY.call("extract_materialize", {
        "source": "planner", "revision": planned["revision"]}, ctx)
    assert missing_token["refused"] == "PINNED_REVISION_REQUIRED"

    stale = REGISTRY.call("extract_materialize", {
        "source": "planner", "revision": "older-tree",
        "plan_token": planned["plan_token"]}, ctx)
    assert stale["refused"] == "PINNED_REVISION_REQUIRED"

    changed_options = REGISTRY.call("extract_materialize", {
        "source": "planner", "seed": "surveyed", "revision": planned["revision"],
        "plan_token": planned["plan_token"]}, ctx)
    assert changed_options["refused"] == "PINNED_REVISION_REQUIRED"

    result = REGISTRY.call("extract_materialize", {
        "source": "planner", "revision": planned["revision"],
        "plan_token": planned["plan_token"]}, ctx)
    assert result["revision"] == "tree-123"
    assert result["excerpts"][0]["revision"] == "tree tree-123 (as surveyed)"
    assert result["excerpts"][0]["text"].startswith("def surveyed")

def test_native_extract_uses_pinned_static_groups_and_spans(vault, tmp_path):
    from resource_librarian.repository_analysis import analyse

    repo = tmp_path / "repo"
    contents = {
        "src/feature.py": "from cycle_a import run\nclass Outer:\n    def _method(self):\n        return run()\n__import__(name)\n",
        "src/cycle_a.py": "import cycle_b\ndef run():\n    return cycle_b.answer\n",
        "src/cycle_b.py": "import cycle_a\nanswer = 5\n",
        "src/unrelated.py": "unused = True\n",
        "client.ts": "import {client} from './wire.js'\nexport function start() {}\n",
        "wire.ts": "export const client = {}\n",
        "About.pdf": "%PDF",
    }
    for name, body in contents.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf8")
    analysis = analyse(repo)
    indexed = analysis["files"]
    assert indexed["src/feature.py"]["symbols"][1] == {
        "name": "Outer._method", "kind": "FunctionDef", "line_start": 3,
        "line_end": 4, "column_end": 20, "span_kind": "definition"}
    assert indexed["client.ts"]["imports"] == ["wire.ts"]
    assert analysis["omitted"]["About.pdf"] == "unsupported_language"

    store = EvidenceStore(vault)
    url = "https://github.com/example/planner"
    survey = store.put("survey", url, {"paths": list(contents), "tree_sha": "frozen-tree"})
    evidence = store.put("repository_analysis", url, {"tree_sha": "frozen-tree", **analysis})
    add_source(vault.root, "planner", "Native dependency plan.",
               extra_fm=f"evidence:\n- {survey.id}\n- {evidence.id}\n")
    plan = extract.plan(vault, "planner", seed="Outer._method", max_files=2, offline=True)
    assert plan["closure"] == "static-resolved"
    assert plan["dynamic_imports"]["src/feature.py"] == [
        {"line": 5, "kind": "python_dynamic_import_candidate"}]
    assert "not exhaustive" in plan["dynamic_import_detection"]
    assert [[item["path"] for item in step] for step in plan["steps"]] == [
        ["src/cycle_a.py", "src/cycle_b.py"], ["src/feature.py"]]
    assert all(item["evidence"] == evidence.id for step in plan["steps"] for item in step)
    narrow = extract.plan(vault, "planner", seed="feature.py", max_files=1, offline=True)
    assert narrow["steps"] == [] and narrow["oversized_groups"] == [["src/cycle_a.py", "src/cycle_b.py"]]


def test_dynamic_import_candidates_are_distinct_from_unresolved_static_imports(tmp_path):
    from resource_librarian.repository_analysis import analyse

    (tmp_path / "main.py").write_text(
        "import missing_static\nimport importlib as loader\n"
        "from importlib import import_module as load\n"
        "loader.import_module(name)\nload(name)\n__import__(name)\n", encoding="utf-8")
    (tmp_path / "client.ts").write_text(
        "import {thing} from './absent'\nconst loaded = import(name)\n", encoding="utf-8")
    files = analyse(tmp_path)["files"]
    assert "missing_static" in files["main.py"]["unresolved"]
    assert [row["line"] for row in files["main.py"]["dynamic_imports"]] == [4, 5, 6]
    assert files["client.ts"]["unresolved"] == ["./absent"]
    assert files["client.ts"]["dynamic_imports"] == [
        {"line": 2, "kind": "js_dynamic_import_candidate"}]


def test_typescript_definition_spans_cover_bodies_and_nested_methods(tmp_path):
    from resource_librarian.repository_analysis import analyse
    (tmp_path / "client.ts").write_text(
        "export class Client {\n  run() {\n    return 42;\n  }\n}\n"
        "export function start() {\n  return new Client();\n}\n", encoding="utf-8")
    result = analyse(tmp_path)["files"]["client.ts"]
    spans = {s["name"]: s for s in result["symbols"]}
    assert (spans["Client"]["line_start"], spans["Client"]["line_end"]) == (1, 5)
    assert (spans["Client.run"]["line_start"], spans["Client.run"]["line_end"]) == (2, 4)
    assert (spans["start"]["line_start"], spans["start"]["line_end"]) == (6, 8)
    assert all(s["span_kind"] == "definition" for s in spans.values())


def test_typescript_parse_errors_are_reported_without_dropping_valid_symbols(tmp_path):
    from resource_librarian.repository_analysis import analyse
    (tmp_path / "broken.ts").write_text(
        "export function ok() { return 1; }\nconst x = ;\n", encoding="utf-8")
    result = analyse(tmp_path)
    assert "broken.ts" not in result["omitted"]
    assert any(row["name"] == "ok" for row in result["files"]["broken.ts"]["symbols"])
    assert result["files"]["broken.ts"]["parse_errors"]


def test_typescript_imports_ignore_comments_and_strings(tmp_path):
    from resource_librarian.repository_analysis import analyse
    (tmp_path / "client.ts").write_text(
        "// import './fake'\nconst text = \"require('./nope')\";\n"
        "export {item} from './real';\nconst result = import(name);\n", encoding="utf-8")
    (tmp_path / "real.ts").write_text("export const item = 1;\n", encoding="utf-8")
    result = analyse(tmp_path)["files"]["client.ts"]
    assert result["imports"] == ["real.ts"]
    assert not result["unresolved"]
    assert result["dynamic_imports"] == [{"line": 4, "kind": "js_dynamic_import_candidate"}]


def test_jsx_spans_and_escaped_import_omissions(tmp_path):
    from resource_librarian.repository_analysis import analyse
    (tmp_path / "View.tsx").write_text(
        "import widget from './wid\\u0067et';\n"
        "export function View() {\n return <div>{widget}</div>;\n}\n", encoding="utf-8")
    row = analyse(tmp_path)["files"]["View.tsx"]
    assert row["symbols"][0]["name"] == "View"
    assert row["symbols"][0]["line_end"] == 4
    assert row["unresolved"] == ["<unsupported import literal at line 1>"]


def test_core_settings_typescript_has_no_parser_error_nodes():
    from pathlib import Path
    from resource_librarian.repository_analysis import _js_symbols

    source = Path(__file__).resolve().parents[1] / "ui" / "src" / "settings.ts"
    symbols, errors, _imports, _dynamic = _js_symbols(source.read_bytes(), ".ts")
    assert symbols
    assert errors == []


def test_registered_extract_plan_revalidates_expected_token(vault):
    repository(vault)
    ctx = Context(tier="consult", vault=vault)
    first = REGISTRY.call("extract_plan", {"source": "planner"}, ctx)
    assert "error" not in first, first
    matched = REGISTRY.call("extract_plan", {"source": "planner", "expected_plan_token": first["plan_token"]}, ctx)
    assert matched["plan_token"] == first["plan_token"]
    changed = REGISTRY.call("extract_plan", {"source": "planner", "seed": "surveyed", "expected_plan_token": first["plan_token"]}, ctx)
    assert changed.get("refused") == "PINNED_REVISION_REQUIRED", changed
