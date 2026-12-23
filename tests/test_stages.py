"""The batch's stages are declared as data.

Before this, the stages were code and shared one flat tool grant, so a tool granted to the batch could
run at any of its stages. Now standard/stages.yaml declares each stage's tools, dependencies, recipe,
model use, risk and role; the batch reads them, and a call outside a stage's tools is reported, and
refused once `enforce: refuse` is set.
"""
from __future__ import annotations

import pytest

from resource_librarian import batch, stages, tools  # noqa: F401
from resource_librarian.registry import REGISTRY, Context

from test_staging import staged  # noqa: F401  (fixture)


def test_the_declared_stages_are_the_stages_that_run():
    contract = stages.load()
    assert [s.name for s in contract.pipelines["source"]] == [name for name, _ in batch.STAGES]
    assert [s.name for s in contract.pipelines["folder"]] == [name for name, _ in batch.FOLDER_STAGES]
    stages.validate_tools(contract, set(REGISTRY.names()))


def test_the_batch_grant_is_the_union_of_the_stages_tools_and_nothing_wider():
    assert batch.STAGE_TOOLS == {"pdf_to_markdown", "ocr_pdf", "deep_read", "staging_review"}
    contract = stages.load()
    assert contract.stage("read").tools == {"deep_read"}
    assert contract.stage("review").tools == {"staging_review"}
    assert contract.stage("validate").tools == frozenset()


def test_recipes_and_model_stages_come_from_the_declaration():
    # MF-020's reuse key reads these: the same values the code held before, except where what a
    # stage does changed and its recipe was bumped on purpose. The metadata stage (recipe 2, 27
    # November, W-REA-02) now asks the Clerk's axis and topic tasks from the read's records, so it is
    # a model stage that depends on the data and relate stages.
    assert batch.STAGE_RECIPES == {**{name: "1" for name in (
        "validate", "parse", "lenses", "data", "relate", "review", "publish",
        "folder_validate", "folder_describe", "folder_data")}, "metadata": "2"}
    assert batch.MODEL_STAGES == {"parse", "read", "relate", "metadata", "review", "folder_describe"}
    assert stages.load().dependencies()["publish"] == {"parse", "read", "review"}
    assert stages.load().dependencies()["metadata"] == {"data", "relate"}


@pytest.mark.parametrize("row, expected", [
    ({"stage": "a", "after": ["b"], "recipe": "1", "risk": "routine", "role": "core"}, "no earlier stage"),
    ({"stage": "a", "recipe": "1", "risk": "extreme", "role": "core"}, "risk is one of"),
    ({"stage": "a", "recipe": "1", "risk": "routine", "role": "core", "gate": ["vibes"]}, "unknown gate"),
    ({"stage": "a", "risk": "routine", "role": "core"}, "a recipe"),
])
def test_a_malformed_declaration_is_refused(row, expected):
    with pytest.raises(stages.StageDefinitionError, match=expected):
        stages.parse({"version": 1, "pipelines": {"source": [row]}})


def test_an_unregistered_stage_tool_is_refused():
    contract = stages.parse({"version": 1, "pipelines": {"source": [
        {"stage": "a", "tools": ["no_such_tool"], "recipe": "1", "risk": "routine", "role": "core"}]}})
    with pytest.raises(stages.StageDefinitionError, match="no_such_tool"):
        stages.validate_tools(contract, set(REGISTRY.names()))


def test_a_call_outside_its_stage_is_reported_and_its_own_inner_calls_are_not(vault):
    reported = []
    ctx = Context(tier="curate", vault=vault, extras={"caller_kind": "person"})
    ctx.extras["stage_guard"] = stages.guard(stages.load(), "validate",
                                             lambda stage, tool: reported.append((stage, tool)))
    out = REGISTRY.call("rules", {}, ctx)             # not one of validate's tools
    assert "error" not in out
    assert reported == [("validate", "rules")]
    assert ctx.extras["stage_guard"] is not None       # restored after the call


def test_refuse_mode_refuses_a_call_outside_its_stage():
    contract = stages.parse({"version": 1, "enforce": "refuse", "pipelines": {"source": [
        {"stage": "read", "tools": ["deep_read"], "recipe": "1", "risk": "bounded", "role": "clerk"}]}})
    check = stages.guard(contract, "read", lambda stage, tool: None)
    assert check("deep_read") is None
    refusal = check("write_note")
    assert refusal is not None and refusal.code == "STAGE_TOOL_REFUSED"


def _agent_mode(vault):
    from resource_librarian.vault import render_config
    config = vault.config()
    config["promotion"]["mode"] = "agent"
    vault.config_path.write_text(render_config(config))


def test_an_agent_accepting_a_captured_source_is_recorded_not_refused_by_default(staged):
    # Report first: nothing an agent could do before is taken away; the decision
    # records that the batch had not read the source, and the note's coverage says `captured`.
    from resource_librarian import staging
    from test_staging import ctx
    agent = ctx(staged, tier="contribute")
    REGISTRY.call("staging_review", {"item_id": "s-a"}, agent)
    _agent_mode(staged)
    out = REGISTRY.call("staging_decide", {"item_ids": ["s-a"], "decision": "accept"}, agent)["results"][0]
    assert out["status"] == "accepted", out
    history = staging.StagingStore(staged).load("s-a")["history"]
    assert "before the batch read it" in history[-1]["entry_receipt"]


def test_with_enforce_refuse_only_a_person_accepts_a_captured_source(staged, monkeypatch):
    from dataclasses import replace
    from test_staging import ctx
    agent = ctx(staged, tier="contribute")
    REGISTRY.call("staging_review", {"item_id": "s-a"}, agent)
    _agent_mode(staged)
    refusing = replace(stages.load.__wrapped__(), acceptance_enforce="refuse")
    monkeypatch.setattr(stages, "load", lambda: refusing)
    out = REGISTRY.call("staging_decide", {"item_ids": ["s-a"], "decision": "accept"}, agent)["results"][0]
    assert out["refused"] == "SOURCE_NOT_ENRICHED"
    accepted = REGISTRY.call("staging_decide", {"item_ids": ["s-a"], "decision": "accept"},
                             ctx(staged))["results"][0]                  # a person, as captured
    assert accepted["status"] == "accepted", accepted


def test_the_exit_checks_report_a_completed_stage_that_left_nothing_behind():
    # M4: the Oracle's deterministic checks at each exit gate; they report, and change no status.
    g = stages.GATES
    done = {"status": "complete"}
    assert g["text_extracted"](done, {"file": "Inbox/paper.pdf"}) == "parse completed without a text file"
    assert g["text_extracted"](done, {"file": "Inbox/paper.pdf", "clean_file": "x.md"}) == ""
    assert g["text_extracted"](done, {"file": "Inbox/notes.md"}) == ""
    assert g["draft_present"](done, {"review": {"draft": {"bottom_line": ""}}}).startswith("review completed")
    assert g["draft_present"](done, {"review": {"draft": {"bottom_line": "A paper."}}}) == ""
    assert g["publication_receipt"]({**done, "publication": {"graph_id": ""}}, {}).startswith("publication")
    assert g["publication_receipt"]({**done, "publication": {"graph_id": "g1"}}, {}) == ""
    # A stage that did not complete is judged by its status, not by these.
    assert g["draft_present"]({"status": "partial"}, {}) == ""
    contract = stages.load()
    assert "read_progress" in contract.stage("read").gate
    assert "publication_receipt" in contract.stage("publish").gate


def test_an_acceptance_records_a_number_its_evidence_contradicts(staged, monkeypatch):
    # M4: the note is compared with its evidence; the acceptance still goes ahead.
    from resource_librarian import provenance, staging
    from test_staging import ctx
    monkeypatch.setattr(provenance, "check_sections", lambda vault, sections, fm: [
        {"claim": "it has 12 files", "stated": 12, "recorded": 9, "outcome": "contradicted"}])
    REGISTRY.call("staging_review", {"item_id": "s-a"}, ctx(staged))
    out = REGISTRY.call("staging_decide", {"item_ids": ["s-a"], "decision": "accept"}, ctx(staged))["results"][0]
    assert out["status"] == "accepted", out
    entry = staging.StagingStore(staged).load("s-a")["history"][-1]
    assert entry["provenance"] == [{"claim": "it has 12 files", "stated": 12, "recorded": 9}]
