import json
from pathlib import Path
import subprocess

import pytest

from resource_librarian import clerk, intake, tools, workflows  # noqa: F401
from resource_librarian.registry import REGISTRY, Context
from resource_librarian.staging import StagingStore
from resource_librarian.vault import render_config

from conftest import add_source
from test_intake import RESPONSES, clerk_answers


def person(vault, **extras):
    return Context(tier="curate", vault=vault, extras=extras)


def agent(vault, **extras):
    return Context(tier="contribute", vault=vault, extras=extras)


GOOD = """
workflow: find-and-review
purpose: search for something and review the first staged item
inputs:
  query: {type: string}
steps:
  - id: found
    action: search
    args: {query: {from: inputs.query}, limit: 3}
  - id: waiting
    action: staging_list
    args: {kind: source}
outputs:
  verdict: {from: steps.found.verdict}
"""


def test_standard_set_is_valid(vault):
    out = REGISTRY.call("list_workflows", {}, person(vault))
    names = {d["name"]: d for d in out["definitions"]}
    assert {"sync-vault", "ingest-cited", "review-staged", "deep-read-staged",
            "clear-enrichment-backlog"} <= set(names)
    assert all(d["valid"] and d["accepted"] for d in names.values())
    # Every shipped definition, pipelines included, is listed and valid (CI pathway 8): a file in
    # standard/ that fails to load would otherwise only show at its first run.
    standard = Path(__file__).resolve().parents[1] / "src" / "resource_librarian" / "standard"
    shipped = {p.stem for kind in ("workflows", "pipelines") for p in (standard / kind).glob("*.yaml")}
    assert len(shipped) >= 21
    assert shipped <= set(names), sorted(shipped - set(names))


@pytest.mark.parametrize("bad, expected", [
    ("workflow: x1\npurpose: p\nsteps:\n  - id: a\n    action: rm_rf\n", "not a registered action"),
    ("workflow: x1\npurpose: p\nsteps:\n  - id: a\n    action: search\n    args: {qury: x}\n",
     "takes no argument 'qury'"),
    ("workflow: x1\npurpose: p\nsteps:\n  - id: a\n    action: search\n", "needs 'query'"),
    ("workflow: x1\npurpose: p\nsteps:\n  - id: a\n    action: search\n"
     "    args: {query: {from: steps.later.x}}\n", "names no earlier step"),
    ("workflow: x1\npurpose: p\nsteps:\n  - id: a\n    action: search\n    args: {query: q}\n"
     "  - id: b\n    action: get_note\n    args: {name: {from: steps.a.nonsense}}\n",
     "returns"),
    ("workflow: x1\npurpose: p\nsteps:\n  - id: a\n    action: search\n"
     "    args: {query: {from: inputs.missing}}\n", "no declared input"),
    ("workflow: x1\npurpose: p\nsteps:\n  - id: a\n    action: search\n"
     "    args: {query: q, intent: poetry}\n", "is not one of"),
    ("workflow: x1\npurpose: p\nsteps:\n  - id: a\n    action: search\n    args: {query: q}\n"
     "    python: print(1)\n", "unknown key 'python'"),
    # Composition rule 1: a workflow is never built from a pipeline, a later kind.
    ("workflow: x1\npurpose: p\nsteps:\n  - id: a\n    workflow: clear-enrichment-backlog\n",
     "never built from a later kind"),
    ("workflow: x1\npurpose: p\nsteps:\n  - id: a\n    workflow: x1\n", "would run itself"),
    ("pipeline: x1\npurpose: p\nsteps:\n  - id: r\n    route:\n      decide: reason\n"
     "      question: q\n      options:\n        a: {workflow: run-queue}\n        b: {end: true}\n",
     "when_to_choose"),
    ("workflow: Bad Name\npurpose: p\nsteps: []\n", "lower-case"),
])
def test_invalid_definitions_are_refused_at_save(vault, bad, expected):
    out = REGISTRY.call("save_workflow", {"yaml_text": bad}, person(vault))
    assert out["error"] == "invalid_arguments" and expected in out["detail"], out
    assert not (vault.librarian / "workflows").exists() or \
        not list((vault.librarian / "workflows").glob("x1.yaml"))


def test_standard_names_cannot_be_shadowed(vault):
    text = "workflow: sync-vault\npurpose: p\nsteps:\n  - id: a\n    action: rules\n"
    out = REGISTRY.call("save_workflow", {"yaml_text": text}, person(vault))
    assert "standard" in out["detail"]


def test_agent_saved_definitions_wait_for_a_person(vault):
    a = agent(vault)
    assert REGISTRY.call("save_workflow", {"yaml_text": GOOD}, a)["accepted"] is False
    refused = REGISTRY.call("run_workflow", {"name": "find-and-review",
                                             "inputs": {"query": "x"}}, a)
    assert refused["refused"] == "PERSON_CONFIRMS"
    assert REGISTRY.call("accept_workflow", {"name": "find-and-review"}, a)["refused"] == \
        "TIER_REFUSED"
    REGISTRY.call("accept_workflow", {"name": "find-and-review"}, person(vault))
    ran = REGISTRY.call("run_workflow", {"name": "find-and-review", "inputs": {"query": "x"}}, a)
    assert ran["status"] == "finished" and ran["outputs"]["verdict"]
    edited = (vault.librarian / "workflows" / "find-and-review.yaml")
    edited.write_text(edited.read_text().replace("limit: 3", "limit: 4"))
    assert REGISTRY.call("run_workflow", {"name": "find-and-review", "inputs": {"query": "x"}},
                         a)["refused"] == "PERSON_CONFIRMS"            # an edit revokes it


def test_d5_clean_process_is_validated_accepted_and_refuses_definition_drift(vault):
    """A cleanly run process enters the Owner-pinned repertoire only at its exact digest."""
    owner = person(vault)
    worker = agent(vault)
    assert REGISTRY.call("validate_workflow", {"yaml_text": GOOD}, owner)["valid"] is True
    saved = REGISTRY.call("save_workflow", {"yaml_text": GOOD}, owner)
    assert "error" not in saved
    first_run = REGISTRY.call("run_workflow", {
        "name": "find-and-review", "inputs": {"query": "pilot"},
    }, owner)
    assert first_run["status"] == "finished"

    accepted = REGISTRY.call("accept_workflow", {"name": "find-and-review"}, owner)
    definition = workflows.Library(vault).get("find-and-review")
    assert accepted["accepted"] is True
    assert accepted["digest"] == definition.digest
    assert workflows.Library(vault).is_accepted(definition) is True
    assert REGISTRY.call("run_workflow", {
        "name": "find-and-review", "inputs": {"query": "pilot"},
    }, worker)["status"] == "finished"

    path = vault.librarian / "workflows" / "find-and-review.yaml"
    path.write_text(path.read_text(encoding="utf-8").replace("limit: 3", "limit: 4"),
                    encoding="utf-8")
    drifted = workflows.Library(vault).get("find-and-review")
    assert drifted.digest != accepted["digest"]
    assert workflows.Library(vault).is_accepted(drifted) is False
    refused = REGISTRY.call("run_workflow", {
        "name": "find-and-review", "inputs": {"query": "pilot"},
    }, worker)
    assert refused["refused"] == "PERSON_CONFIRMS"


def test_the_composition_rules_direct_uses_validate_and_run(vault):
    # Policy composition.md rules 1-2 (M1b): an action directly in a pipeline, a workflow inside a
    # workflow and a pipeline inside a pipeline, each without a cycle. Before, all three were refused.
    p = person(vault)
    assert "error" not in REGISTRY.call("save_workflow", {"yaml_text": GOOD}, p)
    inner = ("workflow: wraps-review\npurpose: p\ninputs:\n  query: {type: string}\nsteps:\n"
             "  - id: inner\n    workflow: find-and-review\n    args: {query: {from: inputs.query}}\n")
    assert "error" not in REGISTRY.call("save_workflow", {"yaml_text": inner}, p), inner
    child = ("pipeline: child-line\npurpose: p\nsteps:\n  - id: look\n    action: rules\n")
    assert "error" not in REGISTRY.call("save_workflow", {"yaml_text": child}, p)
    parent =("pipeline: parent-line\npurpose: p\nsteps:\n  - id: first\n    action: rules\n"
              "  - id: then\n    workflow: child-line\n  - id: last\n    workflow: wraps-review\n"
              "    args: {query: x}\n")
    saved = REGISTRY.call("save_workflow", {"yaml_text": parent}, p)
    assert "error" not in saved, saved
    for name in ("find-and-review", "wraps-review", "child-line", "parent-line"):
        REGISTRY.call("accept_workflow", {"name": name}, p)
    ran = REGISTRY.call("run_pipeline", {"name": "parent-line"}, p)
    assert ran["status"] == "finished", ran
    # A cycle can only be made by re-saving a definition so that it reaches its own parent.
    closing = ("pipeline: child-line\npurpose: p\nsteps:\n  - id: back\n    workflow: parent-line\n")
    out = REGISTRY.call("save_workflow", {"yaml_text": closing}, p)
    assert "error" in out and "run itself" in out["detail"], out


def test_sprint_pins_its_nested_pipeline_and_refuses_reverse_rank(vault):
    from resource_librarian import manifests

    library = workflows.Library(vault)
    child = "pipeline: delivery-pipeline\npurpose: assemble result\nsteps:\n  - id: list\n    action: rules\n"
    sprint = ("sprint: delivery-sprint\npurpose: complete objective\nsteps:\n"
              "  - id: produce\n    workflow: delivery-pipeline\n")
    library.save(child, accepted_by_person=True)
    assert library.save(sprint, accepted_by_person=True)["kind"] == "sprint"
    manifest = manifests.compile_process("delivery-sprint", library)
    assert manifest["kind"] == "sprint"
    runner = workflows.Runner(library, person(vault), require_accepted=True)
    result = runner.start("delivery-sprint")
    assert result["status"] == "finished"
    started = runner.store.events(result["run"])[0]
    assert started["kind"] == "sprint"
    assert set(started["closure"]) == {"delivery-sprint", "delivery-pipeline"}

    invalid = child.replace("action: rules", "workflow: delivery-sprint")
    with pytest.raises(workflows.DefinitionError, match="later kind"):
        library.save(invalid, accepted_by_person=True)
    with pytest.raises(workflows.DefinitionError, match="run itself"):
        library.save(sprint.replace("workflow: delivery-pipeline", "workflow: delivery-sprint"),
                     accepted_by_person=True)


def test_registered_sprint_respects_acceptance_and_runs(vault):
    library = workflows.Library(vault)
    library.save("pipeline: sprint-child\npurpose: child\nsteps:\n  - id: list\n    action: rules\n", accepted_by_person=True)
    library.save("sprint: sprint-parent\npurpose: parent\nsteps:\n  - id: child\n    workflow: sprint-child\n", accepted_by_person=True)
    result = REGISTRY.call("run_sprint", {"name": "sprint-parent"}, person(vault))
    assert result["status"] == "finished"
    assert workflows.RunStore(vault).events(result["run"])[0]["kind"] == "sprint"
    wrong = REGISTRY.call("run_sprint", {"name": "sprint-child"}, person(vault))
    assert "pipeline" in wrong.get("detail", "")


def test_commissioned_sprint_pins_process_and_inputs(vault):
    from datetime import datetime, timedelta, timezone
    from resource_librarian.tools.envelope import grant_commission
    from resource_librarian.session import SessionStore

    library = workflows.Library(vault)
    library.save("sprint: scoped-sprint\npurpose: scoped\ninputs:\n  folder: {type: string}\nsteps:\n  - id: list\n    action: list_files\n    args: {folder: {from: inputs.folder}}\n", accepted_by_person=True)
    owner = person(vault)
    owner.extras["caller_kind"] = "person"
    grant = grant_commission(owner, process="scoped-sprint", inputs={"folder": "Inbox"},
        permitted_decisions=[], expires_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        spend_ceiling_usd=0)
    assert "run_sprint" in grant["allowed_tools"]
    session = SessionStore(vault).new("explore").id
    worker = agent(vault)
    worker.session = session
    worker.extras.update(caller_kind="mcp", commission_id=grant["commission_id"])
    bad = REGISTRY.call("run_sprint", {"name": "scoped-sprint", "inputs": {"folder": "Sources"}}, worker)
    assert bad.get("refused") == "COMMISSION_INPUTS", bad
    good = REGISTRY.call("run_sprint", {"name": "scoped-sprint", "inputs": {"folder": "Inbox"}}, worker)
    assert good.get("status") == "finished", good


def test_registered_sprint_requires_accepted_nested_definitions(vault):
    library = workflows.Library(vault)
    child = "pipeline: child-for-sprint\npurpose: child\nsteps:\n  - id: read\n    action: rules\n"
    parent = "sprint: guarded-sprint\npurpose: parent\nsteps:\n  - id: child\n    workflow: child-for-sprint\n"
    library.save(child, accepted_by_person=True)
    library.save(parent, accepted_by_person=False)
    refused = REGISTRY.call('run_sprint', {'name': 'guarded-sprint'}, agent(vault))
    assert refused.get('refused') == 'PERSON_CONFIRMS', refused
    library.accept('guarded-sprint')
    assert REGISTRY.call('run_sprint', {'name': 'guarded-sprint'}, agent(vault))['status'] == 'finished'
    library.save(child.replace('purpose: child', 'purpose: changed'), accepted_by_person=False)
    refused = REGISTRY.call('run_sprint', {'name': 'guarded-sprint'}, agent(vault))
    assert refused.get('refused') == 'PERSON_CONFIRMS', refused


def test_inputs_are_checked(vault):
    REGISTRY.call("save_workflow", {"yaml_text": GOOD}, person(vault))
    out = REGISTRY.call("run_workflow", {"name": "find-and-review", "inputs": {}}, person(vault))
    assert "needs input 'query'" in out["detail"]
    out = REGISTRY.call("run_workflow", {"name": "find-and-review",
                                         "inputs": {"query": "x", "extra": 1}}, person(vault))
    assert "no input" in out["detail"]


def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def repo_vault(vault, tmp_path):
    remote = tmp_path / "remote.git"
    _git("init", "--bare", str(remote), cwd=tmp_path)
    for args in (("init", "-b", "main"), ("config", "user.email", "t@example.org"),
                 ("config", "user.name", "Test"), ("remote", "add", "origin", str(remote))):
        _git(*args, cwd=vault.root)
    _git("checkout", "-B", "main", cwd=vault.root)
    return vault, remote


def test_sync_vault_commits_and_pushes_as_a_person(repo_vault):
    vault, remote = repo_vault
    (vault.derived / "junk.bin").write_text("derived")
    out = REGISTRY.call("run_workflow", {"name": "sync-vault"}, person(vault))
    assert out["status"] == "finished" and out["outputs"]["committed"] is True, out
    tracked = subprocess.run(["git", "ls-files"], cwd=vault.root, capture_output=True,
                             text=True).stdout
    assert "About/Rules.md" in tracked and "junk.bin" not in tracked
    log = subprocess.run(["git", "--git-dir", str(remote), "log", "--oneline", "main"],
                         cwd=vault.root, capture_output=True, text=True).stdout
    assert "sync the vault" in log
    # The run's own log (tracked, like sessions) gained its closing events after
    # the commit, so the next commit carries them; after that, nothing is left.
    assert REGISTRY.call("vault_commit", {"message": "tail"}, person(vault))["committed"]
    assert REGISTRY.call("vault_commit", {"message": "none"}, person(vault))["committed"] is False


def test_agent_push_needs_the_vault_setting(repo_vault):
    vault, _ = repo_vault
    out = REGISTRY.call("run_workflow", {"name": "sync-vault"}, agent(vault))
    assert out["status"] == "failed" and out["at"] == "push"
    assert out["result"]["refused"] == "PERSON_CONFIRMS"
    config = vault.config()
    config["vault"]["agent_push"] = True
    vault.config_path.write_text(render_config(config))
    (vault.root / "Inbox" / "note.md").write_text("new")
    assert REGISTRY.call("run_workflow", {"name": "sync-vault"}, agent(vault))["status"] == \
        "finished"


def test_commit_refuses_secrets(repo_vault):
    vault, _ = repo_vault
    (vault.root / "Inbox" / "server.key").write_text("-----BEGIN KEY-----")
    out = REGISTRY.call("vault_commit", {"message": "x"}, person(vault))
    assert out["error"] == "refused" and "server.key" in out["detail"]


def backlog(vault):
    for ref in ("acme/rowstream", "arXiv:2405.01234", "nobody/nothing"):
        intake.enqueue(vault, ref)
    for i in range(3):
        add_source(vault.root, f"filler {i}", f"Draws pictures number {i}.")


def routing_ctx(vault, router, tier="curate"):
    return Context(tier=tier, vault=vault, extras={
        "clerk": clerk.Scripted(clerk_answers), "fetcher": intake.Replay(RESPONSES),
        "router": router})


def test_pipeline_routes_by_reasoning_with_minimal_framing(vault):
    backlog(vault)

    def choose(payload):
        item = json.loads(payload["user"].split("---\n", 1)[1].rsplit("\n---", 1)[0])
        if item.get("status") != "staged":
            return {"option": "done", "reason": "not staged"}
        if "Lovelace" in item.get("name", ""):
            return {"option": "flag", "reason": "test"}
        return {"option": "review", "reason": "ordinary"}
    router = workflows.Router(clerk.Scripted(choose))
    out = REGISTRY.call("run_pipeline", {"name": "clear-enrichment-backlog"},
                        routing_ctx(vault, router))
    assert out["status"] == "finished", out
    assert out["steps"]["next"]["chosen"] == ["review", "flag", "done"]
    store = StagingStore(vault)
    flagged = [i for i in store.items("source") if i["sensitivity"] == "review"]
    assert [i["name"] for i in flagged] == [n for n in [flagged[0]["name"]]
                                            if n.startswith("Lovelace")]
    for payload in router.endpoint.payloads:
        text = payload["user"] + payload["system"]
        assert "found_for" not in text and "session" not in text.lower()
        assert set(payload["schema"]["properties"]["option"]["enum"]) == {"review", "flag",
                                                                           "done"}
    events = workflows.RunStore(vault).events(out["run"])
    assert [e["option"] for e in events if e["type"] == "routed"] == ["review", "flag", "done"]


def test_pipeline_pauses_without_a_model_and_a_person_can_route(vault):
    backlog(vault)
    ctx = routing_ctx(vault, workflows.Router(None))
    paused = REGISTRY.call("run_pipeline", {"name": "clear-enrichment-backlog"}, ctx)
    assert paused["status"] == "paused" and paused["at"] == "next[0]"
    assert "no routing model" in paused["reason"]
    assert "found_for" not in json.dumps(paused["item"])
    fetched = len(ctx.extras["fetcher"].calls)
    refused = REGISTRY.call("run_resume", {"run_id": paused["run"],
                                           "choices": {"next[0]": "done"}},
                            routing_ctx(vault, workflows.Router(None), tier="contribute"))
    assert refused["refused"] == "PERSON_CONFIRMS"
    choices = {"next[0]": "review", "next[1]": "review", "next[2]": "done"}
    done = REGISTRY.call("run_resume", {"run_id": paused["run"], "choices": choices}, ctx)
    assert done["status"] == "finished", done
    assert len(ctx.extras["fetcher"].calls) == fetched          # finished steps not redone
    status = REGISTRY.call("run_status", {"run_id": paused["run"]}, ctx)
    assert status["status"] == "finished"
    assert [r["by"] for r in status["routes"]] == ["person"] * 3


DECLARED = """
pipeline: sort-queue
purpose: run the queue and review what was staged, by declaration alone
steps:
  - id: intake
    workflow: run-queue
  - id: next
    route:
      each: {from: steps.intake.outputs.results}
      decide: declared
      options:
        review:
          workflow: review-item
          args: {item_id: {from: item.item}}
          when: {from: item.status, is: staged}
        done: {end: true}
      otherwise: done
"""


def test_declared_routing_needs_no_model(vault):
    backlog(vault)
    ctx = routing_ctx(vault, workflows.Router(None))
    REGISTRY.call("save_workflow", {"yaml_text": DECLARED}, ctx)
    out = REGISTRY.call("run_pipeline", {"name": "sort-queue"}, ctx)
    assert out["status"] == "finished" and out["steps"]["next"]["chosen"] == [
        "review", "review", "done"]


def test_ingest_cited_is_v1s_script_declared(vault):
    from test_scout import SYNTHETIC_TRACE
    from conftest import write_note
    write_note(vault.root, "Inbox/Trace.md", "type: report", SYNTHETIC_TRACE)
    atom = RESPONSES["https://export.arxiv.org/api/query?id_list=2405.01234"]
    ctx = routing_ctx(vault, None)
    ctx.extras["fetcher"] = intake.Replay({
        "https://export.arxiv.org/api/query?id_list=2401.00001": atom,
        "https://export.arxiv.org/api/query?id_list=2402.00002": atom.replace(
            "Log-Based Change Capture at Scale", "A Gym For Hierarchical Problems")})
    import resource_librarian.intake as intake_mod
    saved, intake_mod.ARXIV_INTERVAL = intake_mod.ARXIV_INTERVAL, 0.0
    try:
        out = REGISTRY.call("run_workflow", {"name": "ingest-cited",
                                             "inputs": {"path": "Inbox/Trace.md"}}, ctx)
    finally:
        intake_mod.ARXIV_INTERVAL = saved
    assert out["status"] == "finished", out
    assert out["outputs"] == {"cited": 3, "ingested": 2, "failed": 0,
                              "errors": []}                       # the Wikipedia link skipped
    assert out["steps"]["papers"]["considered"] == 3


EACH_REFUSED = """
workflow: read-missing-notes
purpose: read notes that are not there, carrying on past each failure
steps:
  - id: read
    each: {from: inputs.names}
    action: read_file
    args: {path: {from: item}}
    on_error: continue
inputs:
  names: {type: list}
outputs:
  read: {from: steps.read.count}
  failed: {from: steps.read.failed}
  errors: {from: steps.read.errors}
"""


def test_each_counts_only_what_succeeded(vault):
    """WF-D2: under on_error: continue a refused item is reported as failed, never counted
    as done (deep-read-staged once reported read: 5 when none of the five was read)."""
    ctx = person(vault)
    saved = REGISTRY.call("save_workflow", {"yaml_text": EACH_REFUSED}, ctx)
    assert "error" not in saved, saved
    out = REGISTRY.call("run_workflow", {"name": "read-missing-notes",
                                         "inputs": {"names": ["Inbox/No Such A.md", "Inbox/No Such B.md"]}}, ctx)
    assert out["status"] == "finished", out
    assert out["outputs"]["read"] == 0 and out["outputs"]["failed"] == 2
    assert len(out["outputs"]["errors"]) == 2 and all(out["outputs"]["errors"])
    assert out["steps"]["read"]["attempted"] == 2


def test_succeeded_reads_failed_states():
    assert workflows.succeeded({"item": "x", "state": "staged"})
    assert not workflows.succeeded({"error": "refused", "detail": "no"})
    assert not workflows.succeeded({"state": "failed", "reason": "not found"})
    assert workflows.failure_reason({"state": "failed", "reason": "not found"}) == "not found"


def test_review_staged_retries_items_whose_draft_was_queued():
    text = (Path(workflows.__file__).parent / "standard" / "workflows" / "review-staged.yaml").read_text(encoding="utf-8")
    assert "item.drafted, is: false" in text


BRIEF = """
workflow: open-a-brief
purpose: open a brief with a standing disqualifier
inputs:
  need: {type: string}
steps:
  - id: brief
    action: open_brief
    args: {need: {from: inputs.need}, disqualifiers: ["needs a GPU"]}
"""


def test_steps_obey_the_session_phase_gate(vault):
    ctx = agent(vault)
    REGISTRY.call("save_workflow", {"yaml_text": BRIEF}, person(vault))
    REGISTRY.call("open_session", {"purpose": "explore", "question": "q"}, ctx)
    early = REGISTRY.call("run_workflow", {"name": "open-a-brief", "inputs": {"need": "x"}}, ctx)
    assert early["status"] == "failed" and early["result"]["refused"] == "PHASE_GATE"
    assert early["session"]["phase"] == "frame"            # the run itself is in the session
    REGISTRY.call("advance", {}, ctx)
    REGISTRY.call("update_plan", {"fields": {"map": "m"}}, ctx)
    REGISTRY.call("advance", {}, ctx)
    ok = REGISTRY.call("run_workflow", {"name": "open-a-brief", "inputs": {"need": "x"}}, ctx)
    assert ok["status"] == "finished", ok
    assert REGISTRY.call("session_status", {}, ctx)["briefs"]["B1"]["disqualifiers"] == \
        ["needs a GPU"]


# -- MF-017: a run is pinned to the definitions it started with -------------------

CHILD_A = """
workflow: child-a
purpose: list the staged sources
steps:
  - id: listed
    action: staging_list
    args: {kind: source}
"""
CHILD_B = """
workflow: child-b
purpose: the version the run started with
steps:
  - id: original
    action: staging_list
    args: {kind: source}
"""
CHILD_B_EDITED = CHILD_B.replace("id: original", "id: edited")
PAUSING = """
pipeline: pinned-run
purpose: run one child, then ask whether to run another
steps:
  - id: first
    workflow: child-a
  - id: next
    route:
      decide: reason
      question: carry on?
      options:
        go: {workflow: child-b, when_to_choose: always}
        stop: {end: true, when_to_choose: never}
"""
STRAIGHT = """
pipeline: pinned-now
purpose: run one child, then the other, by declaration
steps:
  - id: first
    workflow: child-a
  - id: next
    route:
      decide: declared
      options:
        go: {workflow: child-b}
        stop: {end: true, when: {from: steps.first.status, is: never}}
      otherwise: go
"""


def child_b(vault):
    return vault.librarian / "workflows" / "child-b.yaml"


def saved(vault, *texts, by=None):
    for text in texts:
        out = REGISTRY.call("save_workflow", {"yaml_text": text}, by or person(vault))
        assert "error" not in out, out


def ran_keys(vault, run_id):
    return [e["key"] for e in workflows.RunStore(vault).events(run_id) if e["type"] == "done"]


def test_a_child_edited_during_the_run_still_runs_as_it_started(vault):
    saved(vault, CHILD_A, CHILD_B, STRAIGHT)

    def edit_child_b(event):
        if event["step"] == "first/listed":
            child_b(vault).write_text(CHILD_B_EDITED, encoding="utf-8")

    out = REGISTRY.call("run_pipeline", {"name": "pinned-now"},
                        person(vault, router=workflows.Router(None), progress=edit_child_b))

    assert out["status"] == "finished", out
    assert "next->go/original" in ran_keys(vault, out["run"])
    assert not any(k.endswith("/edited") for k in ran_keys(vault, out["run"]))
    started = workflows.RunStore(vault).events(out["run"])[0]
    assert set(started["closure"]) == {"pinned-now", "child-a", "child-b"}


def test_a_resume_runs_the_pinned_children_or_refuses_drift(vault):
    saved(vault, CHILD_A, CHILD_B, PAUSING)
    ctx = person(vault, router=workflows.Router(None))
    paused = REGISTRY.call("run_pipeline", {"name": "pinned-run"}, ctx)
    assert paused["status"] == "paused" and paused["at"] == "next", paused

    child_b(vault).write_text(CHILD_B_EDITED, encoding="utf-8")
    refused = REGISTRY.call("run_resume", {"run_id": paused["run"], "choices": {"next": "go"}},
                            ctx)
    assert "'child-b' changed or went after this run started" in refused["detail"]

    child_b(vault).write_text(CHILD_B, encoding="utf-8")         # back as it was
    done = REGISTRY.call("run_resume", {"run_id": paused["run"], "choices": {"next": "go"}},
                         ctx)
    assert done["status"] == "finished", done
    assert "next->go/original" in ran_keys(vault, paused["run"])


def test_a_child_no_person_accepted_stops_the_run_before_it_starts(vault):
    saved(vault, CHILD_A)
    saved(vault, CHILD_B, by=agent(vault))                       # saved, not accepted
    saved(vault, PAUSING)
    # An agent's run (a person's own run is its own acceptance).
    out = REGISTRY.call("run_pipeline", {"name": "pinned-run"},
                        agent(vault, router=workflows.Router(None)))
    assert out["refused"] == "PERSON_CONFIRMS" and "'child-b'" in out["detail"]
    assert not list((vault.librarian / "runs").glob("*.jsonl"))


def test_an_unpinned_or_tampered_run_log_is_not_resumed(vault):
    saved(vault, CHILD_A, CHILD_B, PAUSING)
    store = workflows.RunStore(vault)
    library = workflows.Library(vault)
    store.append("legacy-run", {"type": "started", "name": "pinned-run", "kind": "pipeline",
                                "digest": library.get("pinned-run").digest, "inputs": {}})
    store.append("legacy-run", {"type": "paused", "step": "next"})
    ctx = person(vault, router=workflows.Router(None))
    legacy = REGISTRY.call("run_resume", {"run_id": "legacy-run"}, ctx)
    assert "started before the workflows it runs were pinned" in legacy["detail"]

    paused = REGISTRY.call("run_pipeline", {"name": "pinned-run"}, ctx)
    log = store.path(paused["run"])
    lines = log.read_text(encoding="utf-8").splitlines()
    lines[0] = lines[0].replace("id: original", "id: swapped")   # the text, not its digest
    log.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tampered = REGISTRY.call("run_resume", {"run_id": paused["run"], "choices": {"next": "go"}},
                             ctx)
    assert "does not match its digest" in tampered["detail"]


def test_a_resume_refuses_an_action_that_is_no_longer_registered(vault, monkeypatch):
    saved(vault, CHILD_A, CHILD_B, PAUSING)
    ctx = person(vault, router=workflows.Router(None))
    paused = REGISTRY.call("run_pipeline", {"name": "pinned-run"}, ctx)
    monkeypatch.delitem(REGISTRY._tools, "staging_list")         # noqa: SLF001
    out = REGISTRY.call("run_resume", {"run_id": paused["run"], "choices": {"next": "go"}}, ctx)
    assert "no longer valid" in out["detail"] and "staging_list" in out["detail"]


def test_a_closure_refuses_a_cycle_and_an_unknown_name(vault):
    def wf(name, child):
        return workflows.parse(f"workflow: {name}\npurpose: p\nsteps:\n"
                               f"  - id: s\n    workflow: {child}\n")

    class Fixed(workflows.Library):
        def __init__(self, *defs):
            super().__init__(None)
            self.defs = {d.name: d for d in defs}

        def all(self):
            return dict(self.defs)

    loop = Fixed(wf("aa", "bb"), wf("bb", "aa"))
    with pytest.raises(workflows.DefinitionError, match="aa -> bb -> aa"):
        workflows.closure(loop.get("aa"), loop)
    gap = Fixed(wf("aa", "zz"))
    with pytest.raises(workflows.DefinitionError, match="no workflow or pipeline named 'zz'"):
        workflows.closure(gap.get("aa"), gap)


# -- MF-018: a step that stopped part way is never repeated blindly ---------------

WRITES = """
workflow: write-then-list
purpose: write one note, then list staging
steps:
  - id: note
    action: write_note
    args: {folder: Notes, name: Run note, body: written once}
  - id: after
    action: staging_list
    args: {kind: source}
"""


class Crash(Exception):
    """The app stopping after an action took effect, before its result was logged."""


def crash_after(monkeypatch, tool):
    """Run `tool` for real once, then stop the run; count every call to it."""
    calls = []
    original = REGISTRY.call

    def call(name, arguments, ctx):
        result = original(name, arguments, ctx)
        if name == tool:
            calls.append(dict(arguments or {}))
            if len(calls) == 1:
                raise Crash("stopped part way")
        return result

    monkeypatch.setattr(REGISTRY, "call", call)
    return calls


def a_run(vault, name, ctx, **arguments):
    out = REGISTRY.call("run_workflow", {"name": name, **arguments}, ctx)
    assert out["error"] == "failed" and "stopped part way" in out["detail"], out
    return [p.stem for p in (vault.librarian / "runs").glob("*.jsonl")][0]


def test_a_write_that_stopped_part_way_waits_for_a_person(vault, monkeypatch):
    saved(vault, WRITES)
    calls = crash_after(monkeypatch, "write_note")
    run_id = a_run(vault, "write-then-list", agent(vault))
    assert (vault.root / "Notes" / "Run note.md").is_file()      # it took effect
    assert [e["type"] for e in workflows.RunStore(vault).events(run_id)][-1] == "dispatch"

    held = REGISTRY.call("run_resume", {"run_id": run_id}, agent(vault))
    assert held["status"] == "paused" and held["reason"] == "outcome_unknown", held
    assert held["at"] == "note" and held["options"] == ["retry", "applied"]
    assert len(calls) == 1                                       # not sent again

    done = REGISTRY.call("run_resume", {"run_id": run_id, "choices": {"note": "applied"}},
                         person(vault))
    assert done["status"] == "finished", done
    assert len(calls) == 1 and done["steps"]["note"]["recorded_as"] == "applied"


def test_a_person_may_send_an_interrupted_write_again(vault, monkeypatch):
    saved(vault, WRITES)
    calls = crash_after(monkeypatch, "write_note")
    run_id = a_run(vault, "write-then-list", agent(vault))
    (vault.root / "Notes" / "Run note.md").unlink()               # the person checked: no note
    bad = REGISTRY.call("run_resume", {"run_id": run_id, "choices": {"note": "maybe"}},
                        person(vault))
    assert "choose one of ['retry', 'applied']" in bad["detail"]

    done = REGISTRY.call("run_resume", {"run_id": run_id, "choices": {"note": "retry"}},
                         person(vault))
    assert done["status"] == "finished", done
    assert len(calls) == 2 and (vault.root / "Notes" / "Run note.md").is_file()


def test_an_interrupted_read_is_simply_run_again(vault, monkeypatch):
    saved(vault, GOOD)
    calls = crash_after(monkeypatch, "search")
    run_id = a_run(vault, "find-and-review", agent(vault), inputs={"query": "x"})

    done = REGISTRY.call("run_resume", {"run_id": run_id}, agent(vault))

    assert done["status"] == "finished", done
    assert len(calls) == 2                                       # a read: safe to repeat

def test_mounted_repertoire_applies_to_children_discovery_and_resume(vault):
    library = workflows.Library(vault)
    child = "workflow: mounted-child\npurpose: list rules\nsteps:\n  - id: look\n    action: rules\n"
    parent = "pipeline: mounted-parent\npurpose: reuse review\nsteps:\n  - id: go\n    workflow: mounted-child\n"
    library.save(child, accepted_by_person=True)
    library.save(parent, accepted_by_person=True)
    agent_ctx = Context(tier="contribute", vault=vault, extras={"caller_kind": "mcp"})
    config = vault.librarian / "config.toml"
    baseline = config.read_text(encoding="utf8")
    config.write_text(baseline + '\n[process_mounts]\ntier0 = ["mounted-parent"]\n', encoding="utf8")
    assert REGISTRY.call("list_workflows", {}, agent_ctx)["definitions"] == []
    result = REGISTRY.call("process_manifest", {"name": "mounted-parent"}, agent_ctx)
    assert result.get("refused") == "PERSON_CONFIRMS"
    assert REGISTRY.call("run_pipeline", {"name": "mounted-parent"}, agent_ctx).get("refused") == "PERSON_CONFIRMS"
    config.write_text(baseline + '\n[process_mounts]\ntier0 = ["mounted-parent", "mounted-child"]\n', encoding="utf8")
    clone = library.save(child.replace("mounted-child", "duplicate-child"), accepted_by_person=True)
    assert clone["reused"] == "mounted-child"
    assert [row["name"] for row in REGISTRY.call("list_workflows", {}, agent_ctx)["definitions"]] == [
        "mounted-child", "mounted-parent"]
    assert REGISTRY.call("run_pipeline", {"name": "mounted-parent"}, agent_ctx)["status"] == "finished"


def test_nonrepository_trace_proposal_requires_acceptance_then_reuses_repertoire(vault):
    from resource_librarian.session import SessionStore
    from resource_librarian.work_context import Artifacts
    from test_sessions import Model

    model = Model(vault)
    model.ok("open_session", purpose="apply", question="read the scheduler dossier")
    (vault.root / "dossier.txt").write_text("A local scheduler retains pending messages.", encoding="utf-8")
    model.ok("read_file", path="dossier.txt")
    calls = [row for row in SessionStore(vault).events(model.ctx.session) if row["type"] == "call"]
    selection = [next(index for index, call in enumerate(calls, 1) if call["tool"] == "read_file")]
    proposal = model.ok("draft_workflow_from_trace", name="dossier-read",
                        purpose="Read the picked dossier", call_numbers=selection)
    assert not proposal["accepted"]
    receipt = Artifacts(vault).get(proposal["source_trace"])
    assert receipt["source_session"] == model.ctx.session
    assert len(receipt["selected_calls"][0]["event_hash"]) == 24
    assert "dossier.txt" not in (vault.root / proposal["saved"]).read_text(encoding="utf-8")
    person = Context(tier="curate", vault=vault, extras={"caller_kind": "person"})
    refused = REGISTRY.call("run_workflow", {"name": "dossier-read",
                            "inputs": {"step1_path": "dossier.txt"}}, model.ctx)
    assert refused.get("refused") == "PERSON_CONFIRMS", refused
    assert REGISTRY.call("accept_workflow", {"name": "dossier-read"}, person)["accepted"]
    done = REGISTRY.call("run_workflow", {"name": "dossier-read",
                         "inputs": {"step1_path": "dossier.txt"}}, model.ctx)
    assert done["status"] == "finished"
    assert "pending messages" in done["outputs"]["result"]["text"]
    handoff = Artifacts(vault).get(done["handoff"])
    assert handoff["process"] == "dossier-read"
    assert handoff["definition_digest"] == receipt["proposal_digest"]
    reused = model.ok("draft_workflow_from_trace", name="dossier-review",
                      purpose="Read the same input", call_numbers=selection)
    assert reused["reused"] == "dossier-read"


def test_process_recovers_large_source_bytes_without_hiding_staleness(vault, monkeypatch):
    from resource_librarian import workflows
    import yaml

    root = vault.root / "large-dossier.txt"
    original = "Document passage. " * 1600
    root.write_text(original, encoding="utf-8")
    definition = {"workflow": "large-dossier", "purpose": "Read a long dossier", "handoff": True,
                  "steps": [{"id": "dossier", "action": "read_file",
                             "args": {"path": root.name, "max_chars": 40000}},
                            {"id": "next", "action": "list_files", "args": {}}],
                  "outputs": {"dossier": {"from": "steps.dossier.text"}}}
    library = workflows.Library(vault)
    library.save(yaml.safe_dump(definition), accepted_by_person=True)
    caller = Context(vault=vault, tier="contribute")

    def interrupted():
        runner = workflows.Runner(library, caller)
        actual = runner._one

        def pause(step, scope, key):
            if key == "next":
                raise workflows.RunPaused(key, {"reason": "fixture interruption"})
            return actual(step, scope, key)

        monkeypatch.setattr(runner, "_one", pause)
        return runner.start("large-dossier"), runner.memo["dossier"]["text"]

    result, delivered = interrupted()
    assert result["status"] == "paused" and len(delivered) > 20000
    assert workflows.Runner(library, caller).resume(result["run"])["outputs"]["dossier"] == delivered

    result, _ = interrupted()
    root.write_text("changed " + original, encoding="utf-8")
    with pytest.raises(workflows.DefinitionError, match="has changed or cannot be re-entered"):
        workflows.Runner(library, caller).resume(result["run"])


def test_a_failed_fsync_of_the_run_log_is_a_typed_uncertain_outcome_not_a_silent_success(vault, monkeypatch):
    """The run log is mandatory durable state. A refused fsync is surfaced as
    DurabilityUncertain (the line is on disk but unconfirmed), never swallowed; reading the log
    afterwards still shows the line so reconciliation can see it, and the next append is not
    blocked."""
    import os
    import pytest
    from resource_librarian import workflows

    store = workflows.RunStore(vault)
    store.append("r-1", {"type": "started", "name": "x", "kind": "workflow"})
    real = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (_ for _ in ()).throw(OSError(5, "I/O error")))
    with pytest.raises(workflows.DurabilityUncertain) as caught:
        store.append("r-1", {"type": "done", "step": "a"})
    assert caught.value.code == "DURABILITY_UNCERTAIN" and "reconcile" in str(caught.value)
    monkeypatch.setattr(os, "fsync", real)
    kinds = [e["type"] for e in store.events("r-1")]
    assert kinds == ["started", "done"]                    # the uncertain line is visible to reconciliation
    store.append("r-1", {"type": "finished"})
    assert [e["type"] for e in store.events("r-1")][-1] == "finished"


def test_a_torn_run_log_tail_is_not_an_event_and_the_next_append_starts_cleanly(tmp_path):
    """Fault matrix: a process that died mid-write leaves a partial last line.
    Reading skips it, appending removes it, and a record that only lacks its newline survives."""
    from types import SimpleNamespace
    store = workflows.RunStore(SimpleNamespace(librarian=tmp_path))
    store.append("r1", {"type": "started", "name": "n", "kind": "k"})
    path = store.path("r1")
    with path.open("ab") as handle:
        handle.write(b'{"t": "x", "type": "do\xe2\x82')
    assert [e["type"] for e in store.events("r1")] == ["started"]
    store.append("r1", {"type": "done", "key": "a"})
    assert [e["type"] for e in store.events("r1")] == ["started", "done"]
    assert path.read_bytes().endswith(b"\n")
    with path.open("ab") as handle:
        handle.write(b'{"t": "y", "type": "finished"}')
    assert [e["type"] for e in store.events("r1")] == ["started", "done", "finished"]
    store.append("r1", {"type": "extra"})
    assert [e["type"] for e in store.events("r1")][-2:] == ["finished", "extra"]
    # A corrupt line in the middle is damage, not a torn tail: it is still reported.
    path.write_bytes(b'{"type": "started"}\nnot json\n{"type": "done"}\n')
    import pytest
    with pytest.raises(ValueError):
        store.events("r1")


def test_a_new_run_never_reuses_an_existing_run_log(monkeypatch, tmp_path):
    """Colliding random run ids are skipped, not appended onto."""
    from types import SimpleNamespace
    store = workflows.RunStore(SimpleNamespace(librarian=tmp_path))
    stamp = "20261219-010101"
    store.append(f"{stamp}-p-aaaa", {"type": "started", "name": "p", "kind": "k"})
    tokens = iter(["aaaa", "aaaa", "bbbb"])
    monkeypatch.setattr(workflows.secrets, "token_hex", lambda n: next(tokens))
    chosen = None
    for _ in range(64):
        candidate = f"{stamp}-p-{workflows.secrets.token_hex(2)}"
        if not store.path(candidate).exists():
            chosen = candidate
            break
    assert chosen == f"{stamp}-p-bbbb"

def test_run_start_claims_collision_once_across_competing_callers(vault, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from datetime import datetime, timezone

    library = workflows.Library(vault)
    library.save("pipeline: claim-test\npurpose: verify run ownership\nsteps:\n"
                 "  - id: inspect\n    action: rules\n", accepted_by_person=True)
    barrier = threading.Barrier(2)
    counter = threading.local()
    original = workflows.secrets.token_hex

    class FixedTime:
        @staticmethod
        def now(tz):
            return datetime(2026, 12, 19, tzinfo=timezone.utc)

    def token_hex(size):
        if size != 2:
            return original(size)
        if not getattr(counter, "tried", False):
            counter.tried = True
            barrier.wait(timeout=10)
            return "aaaa"
        return "bbbb"

    monkeypatch.setattr(workflows, "datetime", FixedTime)
    monkeypatch.setattr(workflows.secrets, "token_hex", token_hex)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(workflows.Runner(library, person(vault)).start, "claim-test")
                   for _ in range(2)]
        results = [future.result(timeout=20) for future in futures]
    assert {result["run"].split("-")[-1] for result in results} == {"aaaa", "bbbb"}
    store = workflows.RunStore(vault)
    for result in results:
        assert result["status"] == "finished"
        kinds = [event["type"] for event in store.events(result["run"])]
        assert kinds.count("started") == kinds.count("finished") == 1


def test_invalid_run_tail_is_preserved_and_empty_start_is_explicit(vault):
    store = workflows.RunStore(vault)
    store.folder.mkdir(parents=True, exist_ok=True)
    path = store.path("empty")
    path.touch()
    with pytest.raises(workflows.DefinitionError, match="no complete start"):
        store.status("empty")
    for bad in (b'{"type": "started"}\n[]', b'{"type": "started"}\n{"type": @}',
                b'{"type": "started"}\n{"type": "\xff"}'):
        path.write_bytes(bad)
        with pytest.raises(ValueError):
            store.append("empty", {"type": "done"})
        assert path.read_bytes() == bad


@pytest.mark.parametrize("ascii_only", [True, False])
def test_every_byte_prefix_of_workflow_event_is_recoverable(ascii_only):
    event = {"type": "step", "values": [True, False, None, -123, -0.125, 1.2e-30,
                                      {"nested": ['escaped " and \\', "é›ª"]}]}
    raw = json.dumps(event, ensure_ascii=ascii_only).encode("utf-8")
    for offset in range(1, len(raw)):
        assert workflows.RunStore._decode_event(raw[:offset], unterminated=True) is None, offset
    assert workflows.RunStore._decode_event(raw + b"\r\n") == event

def test_resume_refuses_committed_log_corruption_before_execution(vault, monkeypatch):
    runner = workflows.Runner(workflows.Library(vault), person(vault))
    runner.store.append("corrupt", {"type": "started", "name": "irrelevant", "kind": "workflow"})
    path = runner.store.path("corrupt")
    with path.open("ab") as handle:
        handle.write(b'{"type": broken}\n{"type": "paused"}\n')
    before = path.read_bytes()

    def execute(*args, **kwargs):
        pytest.fail("corrupt workflow history reached execution")

    monkeypatch.setattr(runner, "_execute", execute)
    with pytest.raises(ValueError):
        runner.resume("corrupt")
    assert path.read_bytes() == before


@pytest.mark.parametrize("event", [
    {"type": "started"},
    {"type": "done", "key": "a"},
    {"type": "resolved", "key": "absent", "option": "retry"},
    {"type": "dispatch", "key": "a"},
])
def test_resume_rejects_structurally_invalid_committed_history(vault, event):
    runner = workflows.Runner(workflows.Library(vault), Context(tier="contribute", vault=vault))
    store = runner.store
    assert store.create("invalid", {"type": "started", "name": "example",
                                    "kind": "pipeline", "digest": "old", "inputs": {}})
    store.append("invalid", event)
    original = store.path("invalid").read_bytes()
    with pytest.raises(workflows.DefinitionError, match="invalid .*history"):
        runner.resume("invalid")
    assert store.path("invalid").read_bytes() == original


def test_resume_claim_prevents_stale_and_interrupted_resume(vault):
    store = workflows.RunStore(vault)
    assert store.create("claim", {"type": "started", "name": "example",
                                  "kind": "pipeline", "digest": "old", "inputs": {}})
    store.append("claim", {"type": "paused", "step": "next"})
    observed = store.events("claim")
    store.claim_resume("claim", observed)
    reopened = workflows.RunStore(vault)
    with pytest.raises(workflows.DefinitionError, match="changed during resume"):
        reopened.claim_resume("claim", observed)
    runner = workflows.Runner(workflows.Library(vault), Context(tier="contribute", vault=vault))
    with pytest.raises(workflows.DurabilityUncertain, match="reconcile the incomplete resume"):
        runner.resume("claim")
    assert [e["type"] for e in reopened.events("claim")] == ["started", "paused", "resuming"]

@pytest.mark.parametrize("mode", ["start", "resume"])
def test_competing_production_runners_across_processes(vault, monkeypatch, mode):
    import sys

    library = workflows.Library(vault)
    library.save("pipeline: process-test\npurpose: verify run ownership\nsteps:\n"
                 "  - id: inspect\n    action: rules\n", accepted_by_person=True)
    store = workflows.RunStore(vault)
    if mode == "resume":
        def pause(runner, definition, inputs):
            runner.store.append(runner.run_id, {"type": "paused", "step": "inspect"})
            return {"run": runner.run_id}

        with monkeypatch.context() as patch:
            patch.setattr(workflows.Runner, "_execute", pause)
            run_id = workflows.Runner(library, person(vault)).start("process-test")["run"]
    else:
        run_id = ""
    script = """
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from resource_librarian import tools, workflows
from resource_librarian.registry import Context
from resource_librarian.vault import Vault

vault = Vault(Path(sys.argv[1]))
runner = workflows.Runner(workflows.Library(vault), Context(tier="curate", vault=vault))

def synchronize():
    print("ready", flush=True)
    if sys.stdin.readline().strip() != "go":
        raise SystemExit(2)

if sys.argv[2] == "resume":
    claim = runner.store.claim_resume
    def synchronized_claim(*args, **kwargs):
        synchronize()
        claim(*args, **kwargs)
    runner.store.claim_resume = synchronized_claim
    try:
        result = runner.resume(sys.argv[3])
    except workflows.DefinitionError:
        result = {"status": "stale"}
else:
    class FixedTime:
        @staticmethod
        def now(tz):
            return datetime(2026, 12, 19, tzinfo=timezone.utc)
    workflows.datetime = FixedTime
    original = workflows.secrets.token_hex
    tokens = iter(("aaaa", "bbbb"))
    def token_hex(size):
        if size != 2:
            return original(size)
        token = next(tokens)
        if token == "aaaa":
            synchronize()
        return token
    workflows.secrets.token_hex = token_hex
    result = runner.start("process-test")
print(json.dumps(result))
"""
    children = []
    try:
        for _ in range(2):
            children.append(subprocess.Popen(
                [sys.executable, "-B", "-c", script, str(vault.root), mode, run_id],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            ))
        assert [child.stdout.readline().strip() for child in children] == ["ready", "ready"]
        for child in children:
            child.stdin.write("go\n")
            child.stdin.flush()
        results = [json.loads(child.communicate(timeout=20)[0]) for child in children]
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)
    if mode == "resume":
        assert sorted(result["status"] for result in results) == ["finished", "stale"]
        assert [event["type"] for event in store.events(run_id)].count("resuming") == 1
        run_ids = [run_id]
    else:
        assert {result["run"].split("-")[-1] for result in results} == {"aaaa", "bbbb"}
        assert all(result["status"] == "finished" for result in results)
        run_ids = [result["run"] for result in results]
    for identifier in run_ids:
        kinds = [event["type"] for event in store.events(identifier)]
        assert kinds.count("started") == kinds.count("dispatch") == kinds.count("finished") == 1


@pytest.mark.parametrize(("boundary", "recovery_state"), [
    ("after_claim", "abandoned_unsent"),
    ("after_dispatch", "unknown_dispatch"),
    ("after_done", "completed_unfinalized"),
])
def test_stale_workflow_claim_reconciles_by_durable_effect_state(vault, boundary, recovery_state):
    """A dead owner is recoverable from the log; elapsed time never authorizes a repeat."""
    import sys

    library = workflows.Library(vault)
    library.save("workflow: stale-owner\npurpose: write one local note\nsteps:\n"
                 "  - id: note\n    action: write_note\n"
                 "    args: {folder: Notes, name: Stale owner result, body: written once}\n",
                 accepted_by_person=True)
    runner = workflows.Runner(library, agent(vault))

    def start_paused(current, definition, inputs):
        current.store.append(current.run_id, {"type": "paused", "step": "note", "reason": "test gate"})
        return {"run": current.run_id, "status": "paused"}

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(workflows.Runner, "_execute", start_paused)
        run_id = runner.start("stale-owner")["run"]

    child = r"""
import os, sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[4]) / "src"))
from resource_librarian import tools, workflows
from resource_librarian.registry import Context, REGISTRY
from resource_librarian.vault import Vault

vault = Vault(Path(sys.argv[1]))
runner = workflows.Runner(workflows.Library(vault), Context(tier="contribute", vault=vault))
boundary = sys.argv[2]
if boundary == "after_claim":
    workflows.Runner._execute = lambda *args, **kwargs: os._exit(73)
elif boundary == "after_dispatch":
    REGISTRY.call = lambda *args, **kwargs: os._exit(73)
else:
    append = workflows.RunStore.append
    def stop_after_done(store, run_id, event):
        append(store, run_id, event)
        if event.get("type") == "done":
            os._exit(73)
    workflows.RunStore.append = stop_after_done
runner.resume(sys.argv[3])
"""
    source_root = Path(__file__).resolve().parents[1]
    stopped = subprocess.run([sys.executable, "-B", "-c", child, str(vault.root), boundary, run_id,
                              str(source_root)],
                             capture_output=True, text=True, timeout=20)
    assert stopped.returncode == 73, stopped.stderr

    store = workflows.RunStore(vault)
    assert store.status(run_id)["recovery_state"] == recovery_state
    result = workflows.Runner(workflows.Library(vault), agent(vault)).resume(run_id)
    events = store.events(run_id)
    if boundary == "after_dispatch":
        assert result["status"] == "paused" and result["reason"] == "outcome_unknown"
        assert not (vault.root / "Notes" / "Stale owner result.md").exists()
        assert [event["type"] for event in events].count("dispatch") == 1
        assert not [event for event in events if event["type"] == "done"]
    else:
        assert result["status"] == "finished"
        assert (vault.root / "Notes" / "Stale owner result.md").is_file()
        assert [event["type"] for event in events].count("dispatch") == 1
        assert [event["type"] for event in events].count("done") == 1
        assert [event["type"] for event in events].count("finished") == 1


def test_run_status_identifies_a_live_execution_owner(vault):
    store = workflows.RunStore(vault)
    with workflows._execution_owner() as owner:
        assert store.create("live-owner", {"type": "started", "name": "example",
                                            "kind": "pipeline", "digest": "pinned",
                                            "inputs": {}, "owner": owner})
        assert store.status("live-owner")["recovery_state"] == "active_owner"
    assert store.status("live-owner")["recovery_state"] == "abandoned_unsent"


def test_same_process_workflow_resumes_contend_at_durable_claim(vault):
    from threading import Barrier, Thread

    library = workflows.Library(vault)
    library.save("workflow: same-process-resume\npurpose: write one local note\nsteps:\n"
                 "  - id: note\n    action: write_note\n"
                 "    args: {folder: Notes, name: Same process result, body: written once}\n",
                 accepted_by_person=True)
    initial = workflows.Runner(library, agent(vault))

    def start_paused(current, definition, inputs):
        current.store.append(current.run_id, {"type": "paused", "step": "note", "reason": "test gate"})
        return {"run": current.run_id, "status": "paused"}

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(workflows.Runner, "_execute", start_paused)
        run_id = initial.start("same-process-resume")["run"]

    arrived = Barrier(2)
    outcomes = []

    def resume():
        current = workflows.Runner(workflows.Library(vault), agent(vault))
        claim = current.store.claim_resume

        def synchronized_claim(*args, **kwargs):
            arrived.wait(timeout=5)
            return claim(*args, **kwargs)

        current.store.claim_resume = synchronized_claim
        try:
            outcomes.append(current.resume(run_id)["status"])
        except workflows.DefinitionError:
            outcomes.append("stale")

    workers = [Thread(target=resume) for _ in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=10)
    assert all(not worker.is_alive() for worker in workers)
    assert sorted(outcomes) == ["finished", "stale"]
    events = workflows.RunStore(vault).events(run_id)
    assert [event["type"] for event in events].count("resuming") == 1
    assert [event["type"] for event in events].count("dispatch") == 1
    assert [event["type"] for event in events].count("done") == 1
    assert [event["type"] for event in events].count("finished") == 1

def test_tail_repair_sync_failure_preserves_prefix_for_two_reopens(vault, monkeypatch):
    import os

    store = workflows.RunStore(vault)
    assert store.create("repair", {"type": "started", "name": "example", "kind": "pipeline"})
    path = store.path("repair")
    prefix = path.read_bytes()
    with path.open("ab") as stream:
        stream.write(b'{"type":"done","ok":tru')

    def failed_sync(fd):
        raise OSError("simulated repair sync failure")

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", failed_sync)
        with pytest.raises(workflows.DurabilityUncertain, match="tail repair"):
            store.append("repair", {"type": "paused", "step": "next"})
    assert path.read_bytes() == prefix
    for _ in range(2):
        assert [event["type"] for event in workflows.RunStore(vault).events("repair")] == ["started"]
    workflows.RunStore(vault).append("repair", {"type": "paused", "step": "next"})
    assert path.read_bytes().startswith(prefix)


@pytest.mark.parametrize(("error", "identity_key"), [
    ("operation_completion_uncertain", "operation_id"),
    ("reservation_durability_uncertain", "reservation_id"),
])
def test_reopened_workflow_preserves_typed_uncertainty_before_retry(vault, monkeypatch, error, identity_key):
    library = workflows.Library(vault)
    library.save("pipeline: uncertain-test\npurpose: preserve uncertain effects\nsteps:\n"
                 "  - id: inspect\n    action: rules\n    on_error: continue\n",
                 accepted_by_person=True)
    calls = []
    original = REGISTRY.call

    def uncertain(name, arguments, context):
        if name == "rules":
            calls.append(name)
            return {"error": error, "effect_uncertain": True, identity_key: "effect-1"}
        return original(name, arguments, context)

    monkeypatch.setattr(REGISTRY, "call", uncertain)
    paused = workflows.Runner(library, person(vault)).start("uncertain-test")
    assert paused["status"] == "paused"
    assert paused[identity_key] == "effect-1"
    reopened = workflows.Runner(workflows.Library(vault), agent(vault))
    run_id = paused["run"]
    original_history = reopened.store.events(run_id)
    assert original_history[-1]["effect_uncertain"] is True
    result = reopened.resume(run_id)
    assert result["error"] == error
    assert result[identity_key] == "effect-1"
    with pytest.raises(workflows.Refusal, match="reconcile an uncertain operation"):
        reopened.resume(run_id, {"inspect": "retry"})
    if identity_key == "reservation_id":
        owner = workflows.Runner(workflows.Library(vault), person(vault, caller_kind="person"))
        with pytest.raises(workflows.Refusal, match="accounting owner"):
            owner.resume(run_id, {"inspect": "retry"})
    assert reopened.store.events(run_id) == original_history
    assert calls == ["rules"]


@pytest.mark.parametrize("boundary", ["before_repair", "before_sync", "after_sync"])
def test_process_exit_during_tail_repair_preserves_history_across_two_reopens(vault, boundary):
    import sys

    store = workflows.RunStore(vault)
    assert store.create("repair-exit", {"type": "started", "name": "example", "kind": "pipeline"})
    path = store.path("repair-exit")
    prefix = path.read_bytes()
    tail = b'{"type":"done","ok":tru'
    with path.open("ab") as stream:
        stream.write(tail)

    script = """
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from resource_librarian.workflows import RunStore

store = RunStore(SimpleNamespace(librarian=Path(sys.argv[1])))
mode = sys.argv[2]
run_id = "repair-exit"

if mode == "before_repair":
    store._repair_torn_tail = lambda handle: os._exit(73)
elif mode in ("before_sync", "after_sync"):
    repair = store._repair_torn_tail
    real_sync = os.fsync
    def interrupted_repair(handle):
        def exit_at_sync(fd):
            if mode == "after_sync":
                real_sync(fd)
            os._exit(73)
        os.fsync = exit_at_sync
        repair(handle)
    store._repair_torn_tail = interrupted_repair

events = store.events(run_id)
if not any(event["type"] == "paused" for event in events):
    store.append(run_id, {"type": "paused", "step": "next"})
print(json.dumps([event["type"] for event in store.events(run_id)]))
"""

    def run(mode):
        return subprocess.run([sys.executable, "-B", "-c", script, str(vault.librarian), mode],
                              capture_output=True, text=True, timeout=20)

    interrupted = run(boundary)
    assert interrupted.returncode == 73, interrupted.stderr
    expected = prefix + tail if boundary == "before_repair" else prefix
    assert path.read_bytes() == expected

    first = run("reopen")
    assert first.returncode == 0, first.stderr
    assert json.loads(first.stdout) == ["started", "paused"]
    restored = path.read_bytes()
    assert restored.startswith(prefix)
    second = run("reopen")
    assert second.returncode == 0, second.stderr
    assert json.loads(second.stdout) == ["started", "paused"]
    assert path.read_bytes() == restored


@pytest.mark.parametrize("fail_sync", [False, True])
def test_run_log_handle_closes_before_writer_lease_release(vault, monkeypatch, fail_sync):
    from contextlib import contextmanager
    import os

    store = workflows.RunStore(vault)
    assert store.create("handle", {"type": "started", "name": "example", "kind": "pipeline"})
    path = store.path("handle")
    with path.open("ab") as stream:
        stream.write(b'{"type":"done","ok":tru')
    real_open = Path.open
    real_lock = workflows.exclusive_file_lock
    handles = []
    checked_exits = []

    def track_open(candidate, *args, **kwargs):
        handle = real_open(candidate, *args, **kwargs)
        if candidate == path:
            handles.append(handle)
        return handle

    @contextmanager
    def track_lock(lock_path):
        with real_lock(lock_path):
            try:
                yield
            finally:
                assert handles and all(handle.closed for handle in handles)
                checked_exits.append(lock_path)

    def failed_sync(fd):
        raise OSError("simulated repair sync failure")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", track_open)
        patch.setattr(workflows, "exclusive_file_lock", track_lock)
        if fail_sync:
            patch.setattr(os, "fsync", failed_sync)
            with pytest.raises(workflows.DurabilityUncertain, match="tail repair"):
                store.append("handle", {"type": "paused", "step": "next"})
        else:
            store.append("handle", {"type": "paused", "step": "next"})
    assert checked_exits == [path.with_suffix(".lock")]


@pytest.mark.parametrize("boundary", ["active", "unsent", "unknown", "completed"])
def test_initial_execution_ownership_and_restart(vault, boundary):
    import sys

    saved(vault, WRITES)
    script = """
import json
import os
import sys
from pathlib import Path
from resource_librarian import tools, workflows
from resource_librarian.registry import Context, REGISTRY
from resource_librarian.vault import Vault

vault = Vault(Path(sys.argv[1]))
boundary = sys.argv[2]

def progress(event):
    if event["step"] == "note" and boundary in ("active", "unsent"):
        print(event["run"], flush=True)
        if boundary == "unsent":
            os._exit(73)
        if sys.stdin.readline().strip() != "go":
            raise SystemExit(2)

ctx = Context(tier="contribute", vault=vault, extras={"progress": progress})
runner = workflows.Runner(workflows.Library(vault), ctx)
if boundary == "unknown":
    call = REGISTRY.call
    def stop_after_effect(name, arguments, context):
        result = call(name, arguments, context)
        if name == "write_note":
            assert "error" not in result
            print(runner.run_id, flush=True)
            os._exit(73)
        return result
    REGISTRY.call = stop_after_effect
if boundary == "completed":
    append = runner.store.append
    def stop_before_finish(run_id, event):
        if event["type"] == "finished":
            print(run_id, flush=True)
            os._exit(73)
        append(run_id, event)
    runner.store.append = stop_before_finish
print(json.dumps(runner.start("write-then-list")))
"""
    child = subprocess.Popen([sys.executable, "-B", "-c", script, str(vault.root), boundary],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        run_id = child.stdout.readline().strip()
        assert run_id
        note = vault.root / "Notes" / "Run note.md"
        if boundary == "active":
            runner = workflows.Runner(workflows.Library(vault), agent(vault))
            with pytest.raises(workflows.DefinitionError, match="active execution owner"):
                runner.resume(run_id)
            assert not note.exists()
            assert [event["type"] for event in runner.store.events(run_id)] == ["started"]
            stdout, _ = child.communicate("go\n", timeout=20)
            assert child.returncode == 0
            assert json.loads(stdout)["status"] == "finished"
        else:
            assert child.wait(timeout=20) == 73
            assert note.exists() == (boundary != "unsent")
            runner = workflows.Runner(workflows.Library(vault), agent(vault))
            result = runner.resume(run_id)
            if boundary == "unknown":
                assert result["status"] == "paused"
                assert result["reason"] == "outcome_unknown"
                result = workflows.Runner(workflows.Library(vault), person(vault)).resume(
                    run_id, {"note": "applied"})
            assert result["status"] == "finished"
        assert note.is_file()
        events = workflows.RunStore(vault).events(run_id)
        assert sum(event["type"] == "dispatch" and event["key"] == "note"
                   for event in events) == 1
        assert sum(event["type"] == "finished" for event in events) == 1
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=10)


def test_abandoned_resume_claims_are_replaced_across_independent_restarts(vault, monkeypatch):
    """A durable resume claim alone never implies that its action ran."""
    import sys

    saved(vault, WRITES)

    def pause_before_actions(runner, definition, inputs):
        runner.store.append(runner.run_id, {"type": "paused", "step": "note"})
        return {"run": runner.run_id, "status": "paused"}

    library = workflows.Library(vault)
    with monkeypatch.context() as patch:
        patch.setattr(workflows.Runner, "_execute", pause_before_actions)
        run_id = workflows.Runner(library, agent(vault)).start("write-then-list")["run"]

    child_script = r"""
import os
import sys
from pathlib import Path
from resource_librarian import tools, workflows
from resource_librarian.registry import Context
from resource_librarian.vault import Vault

vault = Vault(Path(sys.argv[1]))
runner = workflows.Runner(workflows.Library(vault), Context(tier="curate", vault=vault))
claim = runner.store.claim_resume
def stop_after_claim(*args, **kwargs):
    claim(*args, **kwargs)
    os._exit(73)
runner.store.claim_resume = stop_after_claim
runner.resume(sys.argv[2])
"""
    for restart in range(2):
        interrupted = subprocess.run(
            [sys.executable, "-B", "-c", child_script, str(vault.root), run_id],
            capture_output=True, text=True, timeout=20,
        )
        assert interrupted.returncode == 73, (restart, interrupted.stderr)
        assert not (vault.root / "Notes" / "Run note.md").exists()

    result = workflows.Runner(workflows.Library(vault), agent(vault)).resume(run_id)
    assert result["status"] == "finished"
    assert (vault.root / "Notes" / "Run note.md").is_file()
    events = workflows.RunStore(vault).events(run_id)
    assert sum(event["type"] == "resuming" for event in events) == 3
    assert sum(event["type"] == "dispatch" and event["key"] == "note" for event in events) == 1
    assert sum(event["type"] == "done" and event["key"] == "note" for event in events) == 1
    assert sum(event["type"] == "finished" for event in events) == 1


@pytest.mark.parametrize("events", [
    [{"type": "done", "key": "a", "action": "rules", "result": {}}],
    [{"type": "dispatch", "key": "a", "action": "rules"},
     {"type": "done", "key": "a", "action": "search", "result": {}}],
    [{"type": "dispatch", "key": "a", "action": "rules"},
     {"type": "dispatch", "key": "a", "action": "rules"}],
    [{"type": "dispatch", "key": "a", "action": "rules"},
     {"type": "dispatch", "key": "a", "action": "search"}],
    [{"type": "dispatch", "key": "a", "action": "rules"},
     {"type": "done", "key": "a", "action": "rules", "result": {}},
     {"type": "done", "key": "a", "action": "rules", "result": {"changed": True}}],
    [{"type": "dispatch", "key": "a", "action": "rules"},
     {"type": "done", "key": "a", "action": "rules", "result": []}],
    [{"type": "dispatch", "key": "a", "action": "rules"},
     {"type": "done", "key": "a", "action": "rules", "result": {}},
     {"type": "resolved", "key": "a", "option": "retry"}],
    [{"type": "started", "name": "example", "kind": "pipeline", "digest": "old", "inputs": {}}],
    [{"type": "dispatch", "key": "a", "action": "rules"},
     {"type": "resolved", "key": "a", "option": "perhaps"}],
    [{"type": "dispatch", "key": "a", "action": "rules"},
     {"type": "resolved", "key": "a", "option": ["retry"]}],
    [{"type": "unknown"}],
])
def test_replay_rejects_contradictory_committed_action_lineage(vault, events):
    runner = workflows.Runner(workflows.Library(vault), agent(vault))
    store = runner.store
    assert store.create("invalid-lineage", {"type": "started", "name": "example",
                                            "kind": "pipeline", "digest": "old", "inputs": {}})
    for event in events:
        store.append("invalid-lineage", event)
    original = store.path("invalid-lineage").read_bytes()
    with pytest.raises(workflows.DefinitionError, match="invalid .*history"):
        runner.resume("invalid-lineage")
    assert store.path("invalid-lineage").read_bytes() == original


def test_legacy_child_summaries_and_safe_read_retries_remain_valid():
    events = [
        {"type": "started", "digest": "legacy", "inputs": {}},
        {"type": "dispatch", "key": "nested/read", "action": "rules", "effect": "read"},
        {"type": "resumed"},
        {"type": "dispatch", "key": "nested/read", "action": "rules", "effect": "read"},
        {"type": "done", "key": "nested/read", "action": "rules", "result": {}},
        {"type": "done", "key": "nested", "action": "workflow:reader", "result": {}},
        {"type": "finished"},
    ]
    assert workflows.Runner._validate_resume_history("legacy", events) is None


@pytest.mark.parametrize("resolution", ["applied", "retry"])
def test_uncertain_unknown_action_resolution_has_valid_historical_transition(resolution):
    events = [
        {"type": "started", "digest": "legacy", "inputs": {}},
        {"type": "dispatch", "key": "a", "action": "unavailable_tool", "effect": "write"},
        {"type": "paused", "step": "a", "reason": "outcome_unknown", "effect_uncertain": True},
        {"type": "resolved", "key": "a", "option": resolution},
    ]
    if resolution == "applied":
        events.append({"type": "done", "key": "a", "action": "unavailable_tool",
                       "result": {"outcome_unknown": True, "recorded_as": "applied"}})
    else:
        events.extend([
            {"type": "dispatch", "key": "a", "action": "unavailable_tool", "retry": "retry"},
            {"type": "done", "key": "a", "action": "unavailable_tool", "result": {"ok": True}},
        ])
    events.append({"type": "finished"})
    assert workflows.Runner._validate_resume_history("legacy", events) is None


def test_resume_refuses_consistent_but_wrong_pinned_action(vault, monkeypatch):
    saved(vault, WRITES)

    def pause(runner, definition, inputs):
        runner.store.append(runner.run_id, {"type": "paused", "step": "note"})
        return runner.run_id

    library = workflows.Library(vault)
    with monkeypatch.context() as patch:
        patch.setattr(workflows.Runner, "_execute", pause)
        run_id = workflows.Runner(library, agent(vault)).start("write-then-list")
    store = workflows.RunStore(vault)
    store.append(run_id, {"type": "dispatch", "key": "note", "action": "rules"})
    store.append(run_id, {"type": "done", "key": "note", "action": "rules", "result": {}})
    original = store.path(run_id).read_bytes()
    with pytest.raises(workflows.DefinitionError, match="differs from its pinned definition"):
        workflows.Runner(workflows.Library(vault), agent(vault)).resume(run_id)
    assert store.path(run_id).read_bytes() == original
    assert not (vault.root / "Notes" / "Run note.md").exists()


@pytest.mark.parametrize("decision_written", [False, True])
def test_uncertain_effect_survives_exit_after_resume_claim(vault, monkeypatch, decision_written):
    import sys

    library = workflows.Library(vault)
    library.save("pipeline: uncertainty-claim\npurpose: preserve a typed pause through restart\nsteps:\n"
                 "  - id: inspect\n    action: rules\n", accepted_by_person=True)
    calls = []
    original = REGISTRY.call

    def uncertain(name, arguments, context):
        if name == "rules":
            calls.append(name)
            return {"error": "reservation_durability_uncertain", "effect_uncertain": True,
                    "reservation_id": "reservation-1", "transition": "settle"}
        return original(name, arguments, context)

    monkeypatch.setattr(REGISTRY, "call", uncertain)
    paused = workflows.Runner(library, person(vault)).start("uncertainty-claim")
    run_id = paused["run"]
    script = """
import os
import sys
from pathlib import Path
from resource_librarian import tools, workflows
from resource_librarian.registry import Context
from resource_librarian.vault import Vault

vault = Vault(Path(sys.argv[1]))
ctx = Context(tier="curate", vault=vault, extras={"caller_kind": "person"})
runner = workflows.Runner(workflows.Library(vault), ctx)
append = runner.store.append

def interrupt(run_id, event):
    if event["type"] == "resolved":
        if sys.argv[3] == "written":
            append(run_id, event)
        os._exit(73)
    append(run_id, event)

runner.store.append = interrupt
runner.resume(sys.argv[2], {"inspect": "applied"})
"""
    interrupted = subprocess.run(
        [sys.executable, "-B", "-c", script, str(vault.root), run_id,
         "written" if decision_written else "unwritten"],
        capture_output=True, text=True, timeout=20,
    )
    assert interrupted.returncode == 73, interrupted.stderr

    reopened = workflows.Runner(workflows.Library(vault), agent(vault))
    before = reopened.store.path(run_id).read_bytes()
    result = reopened.resume(run_id)
    if decision_written:
        assert result["status"] == "finished"
        assert result["steps"]["inspect"]["recorded_as"] == "applied"
    else:
        assert result["status"] == "paused"
        assert result["error"] == "reservation_durability_uncertain"
        assert result["reservation_id"] == "reservation-1"
        assert result["transition"] == "settle"
        assert reopened.store.path(run_id).read_bytes() == before
        owner = workflows.Runner(workflows.Library(vault), person(vault, caller_kind="person"))
        with pytest.raises(workflows.Refusal, match="accounting owner"):
            owner.resume(run_id, {"inspect": "retry"})
    assert calls == ["rules"]
