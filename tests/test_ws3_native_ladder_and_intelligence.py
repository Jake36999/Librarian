"""WS3 / GA-01..08 offline qualification: native repo intelligence and 9-rung offering ladder."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from resource_librarian import agent_runtime, clerk, notes, projects, providers, tools  # noqa: F401
from resource_librarian.index import Index
from resource_librarian.loop import Loop
from resource_librarian.registry import Context, REGISTRY
from resource_librarian.repository_analysis import analyse, dependency_groups, pack_groups
from resource_librarian.session import SessionStore
from resource_librarian.tools import plan_dispatch as pd
from resource_librarian.vault import Vault
from resource_librarian.work_context import Artifacts

from conftest import add_source
from test_sessions import enable_oracle


REPO_ROOT = Path(__file__).resolve().parents[1]


def _init_git_repo(root: Path, message: str = "init") -> str:
    subprocess.run(["git", "init", str(root)], capture_output=True, check=True)
    subprocess.run(["git", "-C", str(root), "add", "-A"], capture_output=True, check=True)
    subprocess.run(
        [
            "git", "-C", str(root),
            "-c", "user.email=test@example.org",
            "-c", "user.name=Test",
            "commit", "-m", message,
        ],
        capture_output=True,
        check=True,
    )
    return subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()


def _minimal_pdf_bytes(text: str) -> bytes:
    """Valid single-page PDF with real extractable text (pypdf readable, zero external deps)."""
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET\n".encode("ascii")
    objs = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >> endobj\n",
        f"4 0 obj << /Length {len(stream)} >> stream\n".encode("ascii") + stream + b"endstream endobj\n",
        b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(f"trailer << /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii"))
    return bytes(out)


def test_treesitter_settings_ts_clean_and_malformed_and_unsupported_honest_partial(tmp_path):
    core_analysis = analyse(REPO_ROOT / "ui", tracked={"src/settings.ts"})
    assert core_analysis["files"]["src/settings.ts"]["parse_errors"] == []
    assert core_analysis["files"]["src/settings.ts"]["symbols"]

    geo_app = Path(os.environ.get("GEO_GRAPHER_ROOT", "no-geo-grapher-checkout")) / "frontend/src/App.tsx"
    if geo_app.is_file():
        geo_analysis = analyse(geo_app.parent.parent, tracked={"src/App.tsx"})
        assert geo_analysis["files"]["src/App.tsx"]["parse_errors"] == []

    synth = tmp_path / "repo"
    (synth / "pkg").mkdir(parents=True)
    (synth / "pkg" / "good.py").write_text("class Engine:\n    def run(self):\n        return 1\n", encoding="utf-8")
    (synth / "pkg" / "bad.ts").write_text("export function broken( { return 1 }\n", encoding="utf-8")
    (synth / "pkg" / "native.rs").write_text("pub fn rs_fn() -> i32 { 1 }\n", encoding="utf-8")
    res = analyse(synth)
    assert res["files"]["pkg/bad.ts"]["parse_errors"]
    assert res["omitted"]["pkg/native.rs"] == "unsupported_language"
    assert any(s["name"] == "Engine.run" and s["line_start"] == 2 for s in res["files"]["pkg/good.py"]["symbols"])


def test_native_closure_scc_packing_oversized_dynamic_and_under600_paging(vault, tmp_path):
    repo = tmp_path / "complex"
    (repo / "pkg").mkdir(parents=True)
    (repo / "ui").mkdir(parents=True)
    (repo / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "pkg" / "leaf.py").write_text("VALUE = 7\n", encoding="utf-8")
    (repo / "pkg" / "cycle_a.py").write_text("from . import cycle_b\nfrom . import leaf\nA = 1\n", encoding="utf-8")
    (repo / "pkg" / "cycle_b.py").write_text("from . import cycle_a\nimport importlib\nmod = importlib.import_module('json')\n", encoding="utf-8")
    (repo / "pkg" / "huge.py").write_text("DATA = '" + ("x" * 60500) + "'\n", encoding="utf-8")
    (repo / "ui" / "index.ts").write_text("import { helper } from './helper';\nconst dyn = import('./helper');\nexport function main() { return helper(); }\n", encoding="utf-8")
    (repo / "ui" / "helper.ts").write_text("export function helper(): number { return 42; }\n", encoding="utf-8")
    for idx in range(70):
        (repo / "pkg" / f"extra_{idx:03d}.py").write_text(f"def fn_{idx}():\n    return {idx}\n", encoding="utf-8")
    _init_git_repo(repo)

    res = analyse(repo)
    files = res["files"]
    assert "pkg/cycle_a.py" in files["pkg/cycle_b.py"]["imports"]
    assert files["pkg/cycle_b.py"]["dynamic_imports"]
    assert "ui/helper.ts" in files["ui/index.ts"]["imports"]
    assert files["ui/index.ts"]["dynamic_imports"]

    groups = dependency_groups(files, ["pkg/cycle_a.py"])
    assert ["pkg/leaf.py"] in groups
    assert ["pkg/cycle_a.py", "pkg/cycle_b.py"] in groups
    assert groups.index(["pkg/leaf.py"]) < groups.index(["pkg/cycle_a.py", "pkg/cycle_b.py"])

    _, oversized = pack_groups([["pkg/leaf.py"], ["pkg/huge.py"]], files, max_files=5, max_chars=80000)
    assert oversized == [["pkg/huge.py"]]

    # Scan into vault & verify <600-file repo coverage and multi-page snapshot-bound paging
    ctx = Context(tier="curate", vault=vault, extras={"caller_kind": "person"})
    projects.set_enabled(vault, True)
    REGISTRY.call("create_project", {"name": "Complex", "stage": "active", "summary": "Complex", "repository": str(repo)}, ctx)
    projects.add_root(vault, str(repo), project="Complex")
    scanned = projects.scan(vault, repo, "Complex")
    assert scanned["coverage"]["modules_outside_legacy_survey"] is not None

    page1 = REGISTRY.call("project_map", {"project": "Complex", "limit": 25, "component_offset": 0}, ctx)
    assert page1["next_component_offset"] == 25
    page2 = REGISTRY.call("project_map", {
        "project": "Complex", "limit": 25,
        "component_offset": page1["next_component_offset"],
        "snapshot": page1["snapshot"], "root_sha256": page1["root_sha256"],
    }, ctx)
    assert page2["components"]
    wrong_snap = REGISTRY.call("project_map", {"project": "Complex", "limit": 25, "component_offset": 25, "snapshot": "0" * 64}, ctx)
    assert "error" in wrong_snap

    # Scan detects file mutation cleanliness/staleness
    (repo / "pkg" / "leaf.py").write_text("VALUE = 999\n", encoding="utf-8")
    stale_after_edit = REGISTRY.call("project_map", {"project": "Complex"}, ctx)
    assert "stale" in str(stale_after_edit).lower()


def test_complete_9_rung_ga08_ladder_restart_and_second_agent_reentry(vault, tmp_path):
    src_repo = tmp_path / "capability_src"
    tgt_repo = tmp_path / "target_app"
    (src_repo / "pkg").mkdir(parents=True)
    (tgt_repo / "app").mkdir(parents=True)
    long_header = "# padding line\n" * 1600
    src_quote = "def synthesize_pattern(items):\n    return [item for item in items if item]\n"
    (src_repo / "pkg" / "engine.py").write_text(long_header + src_quote, encoding="utf-8")
    (tgt_repo / "app" / "runner.py").write_text("def execute_stage(tasks):\n    return len(tasks)\n", encoding="utf-8")
    rev_src = _init_git_repo(src_repo, "src init")
    _init_git_repo(tgt_repo, "tgt init")

    person_ctx = Context(tier="curate", vault=vault, extras={"caller_kind": "person"})
    projects.set_enabled(vault, True)
    REGISTRY.call("create_project", {"name": "CapSource", "stage": "active", "summary": "Source cap", "repository": str(src_repo)}, person_ctx)
    REGISTRY.call("create_project", {"name": "TargetApp", "stage": "active", "summary": "Target app", "repository": str(tgt_repo)}, person_ctx)
    projects.add_root(vault, str(src_repo), project="CapSource")
    projects.add_root(vault, str(tgt_repo), project="TargetApp")
    projects.scan(vault, src_repo, "CapSource")
    projects.scan(vault, tgt_repo, "TargetApp")

    oracle_ep = enable_oracle(vault)
    scribe_ep = clerk.Scripted(lambda p: {
        "claims": [c["text"] for c in p["claims"]],
        "sections": {"summary": "Native ladder pattern", "together": "Linked Rungs 1-9", "unknowns": "Dynamic edges only", "open_first": "pkg/engine.py"},
    } if p["task"] == "offering" else {})
    opened = REGISTRY.call("open_session", {"purpose": "suggest", "project": "CapSource"}, person_ctx)
    sid1 = opened["opened"]
    lead_extras = {
        "caller_kind": "agent", "agent_profile": "lead", "agent_tier": 1,
        "profile_store": agent_runtime.ProfileStore(vault),
        "read_route": {"model": "scripted-lead", "context_tokens": 262144, "prompt_tokens": 1000,
                       "visible_output_tokens": 4096, "reasoning_reserve_tokens": 0},
        "oracle": oracle_ep, "scribe": scribe_ep,
        "use_tool_bundles": False,
    }
    ctx1 = Context(tier="contribute", vault=vault, session=sid1, extras=lead_extras)
    REGISTRY.call("update_plan", {"fields": {"project": "CapSource", "stage": "active", "fixed": "python 3.13"}}, ctx1)
    REGISTRY.call("advance", {}, ctx1)  # frame -> map

    # Rung 1 & 2: project_map + read_project later page via Loop (recording page_returned)
    src_map = REGISTRY.call("project_map", {"project": "CapSource"}, ctx1)
    assert "error" not in src_map, src_map
    src_comp = next(c["id"] for c in src_map["components"] if c["locator"] == "pkg/engine.py")
    tgt_map = REGISTRY.call("project_map", {"project": "TargetApp"}, ctx1)
    assert "error" not in tgt_map, tgt_map
    tgt_comp = next(c["id"] for c in tgt_map["components"] if c["locator"] == "app/runner.py")

    loop1 = Loop(vault, providers.Scripted(lambda *_: None), extras=lead_extras)
    loop1.ctx = ctx1
    p1 = loop1.call("read_project", {"path": "pkg/engine.py", "offset": 0})
    assert p1.get("next_offset") and "synthesize_pattern" not in p1["text"]
    p_last = p1
    while p_last.get("next_offset") is not None:
        p_last = loop1.call("read_project", {"path": "pkg/engine.py", "offset": p_last["next_offset"]})
    assert "synthesize_pattern" in p_last["text"]
    p2 = p_last

    # Epistemic separation negative check: invalid kind rejected
    bad_epistemic = REGISTRY.call("record_project_rung", {
        "rung": "component_purpose", "project": "CapSource", "component_id": src_comp,
        "claims": [{"kind": "speculation", "statement": "oops", "evidence_locators": [src_comp]}],
        "coverage": {"components": 1}, "omissions": [], "uncertainty": "static only",
    }, ctx1)
    assert "error" in bad_epistemic

    # Rung 3: component_purpose
    r3 = REGISTRY.call("record_project_rung", {
        "rung": "component_purpose", "project": "CapSource", "component_id": src_comp,
        "claims": [
            {"kind": "observation", "statement": "Defines synthesize_pattern filtering truthy items.", "evidence_locators": [src_comp, "project:pkg/engine.py"]},
            {"kind": "interpretation", "statement": "Acts as a stateless sequence filter helper.", "evidence_locators": ["project:pkg/engine.py"]},
        ],
        "coverage": {"files_read": 1, "page_offset": p2["offset"]}, "omissions": ["runtime callers"], "uncertainty": "static AST and page inspection",
    }, ctx1)
    assert "error" not in r3, r3
    assert r3["artifact"].startswith("work:") and r3["revision"] == rev_src

    # Rung 4: impact_and_counterfactual
    r4 = REGISTRY.call("record_project_rung", {
        "rung": "impact_and_counterfactual", "project": "CapSource", "component_id": src_comp,
        "claims": [
            {"kind": "counterfactual", "statement": "Without truthy filtering, empty elements propagate downstream.", "evidence_locators": [r3["artifact"], "project:pkg/engine.py"]},
        ],
        "coverage": {"upstream": [r3["artifact"]]}, "omissions": ["benchmarks"], "uncertainty": "inferred dataflow impact only",
        "derivation_links": [r3["artifact"]],
    }, ctx1)
    assert "error" not in r4, r4
    assert r4["artifact"].startswith("work:")

    # Rung 5: requires both component_purpose and impact_and_counterfactual
    missing_upstream = REGISTRY.call("record_project_rung", {
        "rung": "application_synthesis_patterns", "project": "CapSource", "component_id": src_comp,
        "claims": [{"kind": "interpretation", "statement": "Pattern X", "evidence_locators": [r3["artifact"]]}],
        "coverage": {"files": 1}, "omissions": [], "uncertainty": "bounded", "derivation_links": [r3["artifact"]],
    }, ctx1)
    assert "error" in missing_upstream

    r5 = REGISTRY.call("record_project_rung", {
        "rung": "application_synthesis_patterns", "project": "CapSource", "component_id": src_comp,
        "claims": [{"kind": "interpretation", "statement": "Drop-in sequence sanitizer pattern applicable before dispatch.", "evidence_locators": [r3["artifact"], r4["artifact"]]}],
        "coverage": {"rungs_linked": 2}, "omissions": ["integration tests"], "uncertainty": "requires target interface check",
        "derivation_links": [r3["artifact"], r4["artifact"]],
    }, ctx1)
    assert "error" not in r5, r5
    assert r5["artifact"].startswith("work:")

    # Simulate Core restart mid-journey before Rung 6-8
    reopened_vault = Vault(vault.root)
    reopened_extras = {**lead_extras, "profile_store": agent_runtime.ProfileStore(reopened_vault)}
    ctx_restarted = Context(tier="contribute", vault=reopened_vault, session=sid1, extras=reopened_extras)
    reopened_r5 = REGISTRY.call("read_result", {"handle": r5["artifact"]}, ctx_restarted)
    assert "application_synthesis_patterns" in reopened_r5["text"]

    # Rung 6: target-project comparison linked cleanly to Rungs 3-5
    r6 = REGISTRY.call("compare_project_components", {
        "source_project": "CapSource", "source_component": src_comp,
        "target_project": "TargetApp", "target_component": tgt_comp,
        "upstream_rungs": [r3["artifact"], r4["artifact"], r5["artifact"]],
    }, ctx_restarted)
    assert r6["artifact"].startswith("work:")
    comp_data = Artifacts(reopened_vault).get(r6["artifact"])
    assert comp_data["derivation_links"] == [r3["artifact"], r4["artifact"], r5["artifact"]]

    # Open two briefs (changed brief goal) & walk to Judge -> Synthesise
    REGISTRY.call("open_brief", {"need": "Adopt pattern helper", "disqualifiers": ["none"]}, ctx_restarted)
    REGISTRY.call("open_brief", {"need": "Compare against TargetApp runner", "disqualifiers": ["none"]}, ctx_restarted)
    brief_ids = list(SessionStore(reopened_vault).load(sid1).briefs.keys())
    REGISTRY.call("search", {"query": "synthesize_pattern", "intent": "orient"}, ctx_restarted)
    REGISTRY.call("update_plan", {"fields": {"map": "pkg/engine.py and app/runner.py"}}, ctx_restarted)
    adv_m = REGISTRY.call("advance", {}, ctx_restarted)  # map -> search
    assert "error" not in adv_m, adv_m
    for _ in range(3):
        REGISTRY.call("research_round", {"queries": ["synthesize_pattern"], "brief": brief_ids[1]}, ctx_restarted)
        cp = REGISTRY.call("checkpoint", {"learned": "located later page", "subthreads": ["pkg/engine.py"], "next_targets": ["pkg/engine.py"]}, ctx_restarted)
        if cp.get("stop"):
            break
    adv_j = REGISTRY.call("advance", {}, ctx_restarted)  # search -> judge
    assert "error" not in adv_j, adv_j

    # Rung 7: add_candidate with later-page quote + decide
    added = REGISTRY.call("add_candidate", {"source": "project:pkg/engine.py", "brief": brief_ids[1], "quote": src_quote.strip()}, ctx_restarted)
    assert "error" not in added, added
    assert added["acceptance_state"] == "project_file"
    decided = REGISTRY.call("decide", {"source": "project:pkg/engine.py", "disposition": "keep", "role": "sequence filter", "reason": "verified later page helper"}, ctx_restarted)
    assert "error" not in decided and decided["undecided_left"] == 0, decided
    REGISTRY.call("record_assumptions", {"assumptions": []}, ctx_restarted)
    adv_s = REGISTRY.call("advance", {}, ctx_restarted)  # judge -> synthesise
    assert "error" not in adv_s, adv_s

    # Rung 8: record_synthesis + draft_offering + promote_offering
    REGISTRY.call("record_synthesis", {"outcome": "offering", "together": "Checked pkg/engine.py against app/runner.py.", "unknowns": "Dynamic callers.", "open_first": "pkg/engine.py", "brief": brief_ids[1]}, ctx_restarted)
    drafted = REGISTRY.call("draft_offering", {
        "title": "Sequence Sanitizer Adoption",
        "summary": "Adopt stateless filter helper into TargetApp.",
        "brief": brief_ids[1],
        "claims": [{"text": "synthesize_pattern returns only truthy items", "source": "project:pkg/engine.py", "quote": src_quote.strip()}],
    }, ctx_restarted)
    assert drafted["offering"], drafted
    asked = REGISTRY.call("promote_offering", {"offering": drafted["offering"]}, ctx_restarted)
    assert asked["promoted"] is False and "question_id" in asked
    REGISTRY.call("answer", {"question_id": asked["question_id"], "answer": "yes"}, Context(tier="curate", vault=reopened_vault, session=sid1))
    promoted = REGISTRY.call("promote_offering", {"offering": drafted["offering"]}, ctx_restarted)
    assert promoted["promoted"].startswith("Offerings/") and promoted["findable"]

    # Rung 9: independent second-agent session reopens exact spans from promoted offering
    offering_note = notes.load(reopened_vault.root / promoted["path"])
    claim_ev = offering_note.frontmatter["claim_sources"][0]["project_evidence"]
    sid2 = SessionStore(reopened_vault).new("explore", project="CapSource", question="Verify offering").id
    ctx2 = Context(tier="consult", vault=reopened_vault, session=sid2, extras={
        "caller_kind": "agent", "agent_tier": 1, "use_tool_bundles": False,
        "read_route": {"model": "scripted-verifier", "context_tokens": 262144, "prompt_tokens": 1000,
                       "visible_output_tokens": 4096, "reasoning_reserve_tokens": 0},
    })
    verified = REGISTRY.call("verify_project_evidence", {"project": "CapSource", "path": "pkg/engine.py", "expected": claim_ev}, ctx2)
    assert verified["status"] == "matched", verified

    # 1-byte source mutation invalidates both verify_project_evidence and upstream Rung 3-6 artifacts
    (src_repo / "pkg" / "engine.py").write_text(long_header + src_quote + "# mutated\n", encoding="utf-8")
    changed = REGISTRY.call("verify_project_evidence", {"project": "CapSource", "path": "pkg/engine.py", "expected": claim_ev}, ctx2)
    assert changed["status"] == "changed"
    stale_r6 = REGISTRY.call("read_result", {"handle": r6["artifact"]}, ctx2)
    assert stale_r6.get("refused") == "WORK_ARTIFACT_ACCESS"

    # Project access disabled revokes second-agent reopening immediately
    projects.set_enabled(reopened_vault, False)
    revoked = REGISTRY.call("verify_project_evidence", {"project": "CapSource", "path": "pkg/engine.py", "expected": claim_ev}, ctx2)
    assert revoked.get("refused") == "PROJECT_ACCESS_OFF"


def test_humanities_markdown_and_pdf_ingestion_search_and_offering_without_ast_or_geo(vault):
    files_dir = vault.root / "Sources" / "files"
    files_dir.mkdir(parents=True, exist_ok=True)
    md_quote = "The examined library keeps source passages distinct from summary cards."
    pdf_quote = "Primary textual witnesses anchor reproducible historical humanities synthesis."
    (files_dir / "plato-notes.md").write_text(f"# Commentary\n\n{md_quote}\n", encoding="utf-8")
    (files_dir / "aristotle-excerpt.pdf").write_bytes(_minimal_pdf_bytes(pdf_quote))

    add_source(vault.root, "plato-notes", "Commentary on dialectical structure.",
               extra_fm="file: Sources/files/plato-notes.md\n")
    add_source(vault.root, "aristotle-excerpt", "Historical fragment on primary witnesses.",
               extra_fm="file: Sources/files/aristotle-excerpt.pdf\n")
    REGISTRY.call("index", {}, Context(tier="curate", vault=vault, extras={"caller_kind": "person"}))

    oracle_ep = enable_oracle(vault)
    scribe_ep = clerk.Scripted(lambda p: {
        "claims": [c["text"] for c in p["claims"]],
        "sections": {"summary": "Humanities note", "together": "Both texts agree.", "unknowns": "Further folios.", "open_first": "aristotle-excerpt"},
    } if p["task"] == "offering" else {})
    sid = SessionStore(vault).new("explore", question="Humanities evidence check").id
    ctx = Context(tier="contribute", vault=vault, session=sid, extras={"oracle": oracle_ep, "scribe": scribe_ep, "use_tool_bundles": False})
    REGISTRY.call("update_plan", {"fields": {"stage": "exploration", "fixed": "offline"}}, ctx)
    REGISTRY.call("advance", {}, ctx)  # frame -> map
    REGISTRY.call("search", {"query": "humanities", "intent": "orient"}, ctx)
    REGISTRY.call("update_plan", {"fields": {"map": "plato-notes and aristotle-excerpt"}}, ctx)
    REGISTRY.call("advance", {}, ctx)  # map -> need
    REGISTRY.call("open_brief", {"need": "Verify humanities MD+PDF quotes", "disqualifiers": ["none"]}, ctx)
    REGISTRY.call("advance", {}, ctx)  # need -> search
    found_pdf = REGISTRY.call("search", {"query": "reproducible", "intent": "in_text"}, ctx)
    assert any(r.get("fields", {}).get("note") == "aristotle-excerpt" for r in found_pdf["results"]), found_pdf
    for _ in range(3):
        REGISTRY.call("research_round", {"queries": ["dialectical primary witnesses"], "brief": "B1"}, ctx)
        cp = REGISTRY.call("checkpoint", {"learned": "located MD and PDF sources", "subthreads": ["plato", "aristotle"], "next_targets": ["aristotle-excerpt"]}, ctx)
        if cp.get("stop"):
            break
    adv_j = REGISTRY.call("advance", {}, ctx)  # search -> judge
    assert "error" not in adv_j, adv_j
    REGISTRY.call("add_candidate", {"source": "plato-notes", "brief": "B1"}, ctx)
    REGISTRY.call("add_candidate", {"source": "aristotle-excerpt", "brief": "B1"}, ctx)
    REGISTRY.call("decide", {"source": "plato-notes", "disposition": "keep", "role": "method note", "reason": "primary MD passage verified"}, ctx)
    REGISTRY.call("decide", {"source": "aristotle-excerpt", "disposition": "keep", "role": "PDF primary excerpt", "reason": "primary PDF witness verified"}, ctx)
    REGISTRY.call("record_assumptions", {"assumptions": []}, ctx)
    adv_s = REGISTRY.call("advance", {}, ctx)  # judge -> synthesise
    assert "error" not in adv_s, adv_s
    syn = REGISTRY.call("record_synthesis", {"outcome": "offering", "together": "Both MD and PDF humanities sources verified.", "unknowns": "Remaining corpus."}, ctx)
    assert "error" not in syn, syn
    drafted = REGISTRY.call("draft_offering", {
        "title": "Humanities Primary Offering",
        "summary": "Markdown and PDF primary claims.",
        "claims": [
            {"text": "Summary cards remain distinct from primary passages", "source": "plato-notes", "quote": md_quote},
            {"text": "Historical synthesis is anchored in primary witnesses", "source": "aristotle-excerpt", "quote": pdf_quote},
        ],
    }, ctx)
    assert "error" not in drafted, drafted
    assert drafted["claims_verified"] == 2
    asked = REGISTRY.call("promote_offering", {"offering": drafted["offering"]}, ctx)
    REGISTRY.call("answer", {"question_id": asked["question_id"], "answer": "yes"}, Context(tier="curate", vault=vault, session=sid))
    promoted = REGISTRY.call("promote_offering", {"offering": drafted["offering"]}, ctx)
    assert promoted["findable"]


def test_native_task_dag_runs_end_to_end_without_plugins(vault, tmp_path, monkeypatch):
    repo = tmp_path / "native_dag_repo"
    repo.mkdir()
    mod = repo / "worker.py"
    mod.write_text("def compute(x):\n    return x + 1\n", encoding="utf-8")
    _init_git_repo(repo)

    person = Context(tier="curate", vault=vault, extras={"caller_kind": "person"})
    REGISTRY.call("create_project", {"name": "NativeDAG", "stage": "active", "summary": "Native DAG", "repository": str(repo)}, person)
    projects.set_enabled(vault, True)
    projects.add_root(vault, str(repo), project="NativeDAG")

    plan = {
        "plan_id": "native-e2e",
        "server": "native",
        "tasks": [{
            "task_id": "t1", "tier": 3, "graph_id": "NativeDAG", "anchors": ["worker.py"],
            "instruction": "Report compute function contract.", "depends_on": [],
        }],
    }
    dry = REGISTRY.call("dispatch_plan", {"plan": plan, "dry_run": True}, person)
    assert dry["results"]["t1"]["state"] == "planned"

    def _fake_task(ctx, tier, packet):
        cite = packet["handles"][0]
        return (
            {"summary": "compute increments x", "inputs": [{"name": "x", "cite": cite}], "outputs": [{"name": "return", "cite": cite}], "calls": []},
            {"model": "scripted-clerk", "tier": tier},
        )

    monkeypatch.setattr(pd, "_run_task", _fake_task)
    live = pd.dispatch_plan(person, plan, dry_run=False)
    assert live["results"]["t1"]["state"] == "ok" and live["stale"] == []

    # Source change mid-execution triggers STALE_SCOPE detection cleanly
    def _mutating_task(ctx, tier, packet):
        res = _fake_task(ctx, tier, packet)
        mod.write_text("def compute(x):\n    return x + 2\n", encoding="utf-8")
        return res

    monkeypatch.setattr(pd, "_run_task", _mutating_task)
    after_edit = pd.dispatch_plan(person, plan, dry_run=False)
    assert after_edit["stale"] == ["t1"]
    assert after_edit["results"]["t1"]["scope_error"] == "STALE_SCOPE"
