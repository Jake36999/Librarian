"""A demo core for the interface smoke check (ui/smoke.mjs): a seeded vault and
a scripted model, on a free loopback port. Run from the V2 checkout."""
import json, os, sys, tempfile, threading
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
# This harness uses scripted providers only. Real environment credentials
# would also make key slots read-only, hiding the save/overwrite UX we test.
for _secret_name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "DEEPINFRA_API_KEY",
                     "TAVILY_API_KEY", "BRAVE_API_KEY", "APIFY_TOKEN", "OPENROUTER_API_KEY",
                     "GITHUB_TOKEN"):
    os.environ.pop(_secret_name, None)
from walks import library
from test_intake import RESPONSES
from resource_librarian import clerk, intake, providers
from resource_librarian.app import App, build
from resource_librarian.keys import KeyStore
from resource_librarian.providers import Reply, ToolCall
from resource_librarian.registry import REGISTRY, Context

root = Path(tempfile.mkdtemp()) / "Demo Vault"
# A fresh config dir every run: otherwise a key really saved by an earlier
# demo (the settings smoke steps do save one) lands in the real, persistent
# ~/.config/resource-librarian/.env and contaminates every run after it.
os.environ["LIBRARIAN_CONFIG_DIR"] = str(root.parent / "config")
# Browser smoke begins with no chat model. Research walk fixtures may explicitly
# seed reviewer roles, but that must not implicitly preselect this demo's Lead.
vault = library(root, review_roles=False)
# The demo walks a model from unprofiled to profiled: the catalogue shipped with the package
# (which already profiles openai/gpt-oss-20b) is left out here; test_shared_models covers it.
import resource_librarian.app as _app_module
_app_module._shipped_profiles = lambda: {}
REGISTRY.call("ingest", {"ref": "acme/rowstream"}, Context(tier="curate", vault=vault,
              extras={"fetcher": intake.Replay(RESPONSES)}))
# A second, for the two approvals: approved for ingestion, begun from the banner, then
# accepted into the library once ingested.
REGISTRY.call("ingest", {"ref": "arXiv:2405.01234"}, Context(tier="curate", vault=vault,
              extras={"fetcher": intake.Replay(RESPONSES)}))

# Two already-catalogued sources (osquery, duckdb) both use one term: enough
# for the "Scan for concepts" button to have a real candidate to stage, rather
# than an empty queue.
from resource_librarian.evidence import EvidenceStore
EvidenceStore(vault).put("term_usage", "osquery",
                        {"term": "host instrumentation",
                         "sentence": "osquery turns host instrumentation into queryable SQL tables."})
EvidenceStore(vault).put("term_usage", "duckdb",
                        {"term": "host instrumentation",
                         "sentence": "duckdb can analyse host instrumentation data collected across "
                                    "a fleet."})

# A dated and an undated task, on notes that already exist, so "This week"
# has something real to show without depending on the chat walk's own timing.
# On osquery deliberately: task_add re-dumps that note's frontmatter through
# PyYAML, and the properties table is checked on it right after, exercising
# the fix for the flow-style collapse this once triggered (notes.render).
from datetime import date, timedelta
_agenda_ctx = Context(tier="contribute", vault=vault)
# One open ticket, so the smoke can check that the agenda shows the tickets it holds (M3).
from resource_librarian.tickets import TicketStore as _Tickets
_Tickets(vault).ensure("held_claim", "smoke:held-claim", opened_by="smoke",
                       summary="A claim no independent review completed is held for a decision")
REGISTRY.call("task_add", {"note": "osquery", "text": "check for a new stable release",
                          "due": (date.today() + timedelta(days=2)).isoformat()}, _agenda_ctx)
REGISTRY.call("task_add", {"note": "duckdb", "text": "review the changelog"}, _agenda_ctx)

# Test Directive A2 (2026-10-01): three more flows the smoke check walks.
from resource_librarian.staging import StagingStore
_store = StagingStore(vault)
# Opening Staging before the startup /api/state reply must not lose the person's
# selected card when the library identity arrives and the page later reloads.
_store.add({"id": "staging-startup-restore", "kind": "source",
            "source_kind": "repository", "name": "Staging Startup Restore",
            "title": "Staging Startup Restore", "canonical_url": "https://example.invalid/staging-startup-restore",
            "topic": "QA", "fields": {"license_class": "unknown", "ecosystem": "Synthetic",
                                         "category": "test_fixture"},
            "sections": {"Evidence": "Synthetic review fixture for startup persistence."},
            "evidence_text": "Synthetic review fixture for startup persistence.",
            "evidence": [], "proposed_by": "ui-smoke", "status": "staged",
            "review": {"reviewed_at": "2026-12-05T00:00:00+00:00",
                        "draft": {"status": "ok", "bottom_line": "A synthetic UI persistence fixture.",
                                  "what_it_solves": "Exercises Staging selection across startup and reload.",
                                  "confident": True, "dropped": [], "model": "scripted"}}})
_store.add({"id": "topic-smoke-safe", "kind": "topic", "name": "Smoke Topics",
            "what_belongs": "sources reviewed in the UI smoke walk", "members": ["osquery"]})
# (a) a staged revision of an accepted note: its banner, and Accept merging it
_store.add({"id": "rev-osquery", "kind": "source", "status": "staged", "source_kind": "repository",
            "name": "osquery (whole text read)", "revision_of": "Sources/repository/osquery.md",
            "sections": {"Claims": "- osquery turns the host into SQL tables a fleet can query "
                                   "(part 1)."},
            "evidence": [], "history": []})
# (c) a document-level lens: drawn from the whole text, a probe answered elsewhere in it
_store.add({"id": "lens-doc-change", "kind": "lens", "status": "staged",
            "name": "Read the whole system by its changes", "source": "osquery",
            "source_quote": "osquery turns host instrumentation into queryable SQL tables.",
            "level": "document",
            "rests_on": ["tables describe the host's state (part 1)",
                         "differential queries report what changed (part 3)"],
            "perspective": "ask what changed across the fleet before what the state is",
            "attends_to": [{"what": "what changed between two queries",
                            "because": "differential queries report what changed"}],
            "probes": [{"question": "what changed since the last scheduled query?",
                        "because": "differential queries report what changed",
                        "confirmed_by": {"claim": "the scheduler keeps the previous result",
                                         "locator": "part 4"}}],
            "history": []})
# (d) a concept review that has fallen due: the review-due action opens a parked learn session
REGISTRY.call("task_add", {"note": "osquery", "text": "Review: host instrumentation",
                          "due": date.today().isoformat()}, _agenda_ctx)
# (b) a staged offering its session has asked the person to promote: read in Staging ->
# Offerings, and promoted from there. Its session is seeded as a log, the way a run that
# drafted it and asked would have left it.
from resource_librarian import notes as _notes
from resource_librarian.session import SessionStore as _Sessions
_sid = REGISTRY.call("open_session", {"purpose": "explore", "question": "watch our hosts"},
                     Context(tier="contribute", vault=vault))["session"]["session"]
_oid = f"{_sid}-host-watch-starter"
_staged = vault.work("staging") / "offerings" / f"{_oid}.md"
_staged.parent.mkdir(parents=True, exist_ok=True)
_staged.write_text(_notes.render(
    {"type": "offering", "offering_kind": "branch_offering", "status": "draft",
     "created": date.today().isoformat(), "sources": ["[[osquery]]"], "project": "",
     "attested_by": "agent", "session": _sid},
    _notes.compose("Host Watch Starter", [
        ("Summary", "Start with osquery: it answers questions about the hosts in SQL."),
        ("Claims", "1. osquery exposes the host as SQL tables.\n"
                   "   > osquery turns host instrumentation into queryable SQL tables.\n"
                   "   - [[osquery]] (Bottom Line)"),
        ("Sources", "- [[osquery]]")])), encoding="utf-8")
_rel = _staged.relative_to(vault.root).as_posix()
_Sessions(vault).append(_sid, {"type": "offering", "id": _oid, "title": "Host Watch Starter",
                               "status": "staged", "path": _rel, "claims": 1})
_Sessions(vault).append(_sid, {"type": "question", "id": "q1", "kind": "confirm", "ref": _oid,
                               "question": f"Promote the offering 'Host Watch Starter' ({_rel}) "
                                           f"into the vault?", "options": ["yes", "no"]})

def model(system, messages, tools):
    last = messages[-1]
    if last["role"] == "user":
        text = last["content"]
        if "macro" in text:
            # A run whose first step was sent but never recorded (seeded below).
            return Reply(tool_calls=[ToolCall("m1", "macro_run", _MACRO_RUN)])
        if "project" in text:
            return Reply(text="I'll frame it.", tool_calls=[ToolCall("p1", "create_project", {
                "name": "Host Watch", "stage": "idea", "summary": "Watch our hosts."})])
        # The smoke walk next creates a project. Its compact Frame bundle
        # must therefore be the real add_project path, not an Explore path
        # whose offered tools deliberately exclude project creation.
        return Reply(tool_calls=[ToolCall("o1", "open_session", {"purpose": "add_project", "question": "host monitoring"}),
                                 ToolCall("s1", "search", {"query": "operating system state", "intent": "orient"})])
    tool_turns = [m for m in messages if m["role"] == "tool"]
    if tool_turns and tool_turns[-1]["name"] == "create_project":
        return Reply(text="The project note is **written**: [[Host Watch]].")
    if tool_turns and tool_turns[-1]["name"] == "macro_run":
        return Reply(text="The macro is waiting on you: one step's outcome is unknown.")
    return Reply(text="The catalogue holds [[Sources/repository/osquery]], which exposes the operating system "
                      "as SQL tables.\n\n| Source | Fit |\n| --- | --- |\n| osquery | strong |\n| duckdb | partial |\n\n"
                      "- [x] searched the catalogue\n- [ ] check fleet-scale performance")

# The "Local server" listing shows one already-known model and one real,
# unprofiled model id, so the tile's "Profile this model" action has something
# to fetch and describe (the model_specs clerk task below answers it).
MODEL_PAGE = """<html><head><title>openai/gpt-oss-20b - DeepInfra</title></head><body>
<p>OpenAI's open-weight 21B-parameter model, with native tool and function calling
support.</p>
<table><tr><td>Context</td><td>131,072 tokens</td></tr>
<tr><td>Input price</td><td>$0.03 per 1M tokens</td></tr>
<tr><td>Output price</td><td>$0.14 per 1M tokens</td></tr></table></body></html>"""


def model_specs_answers(payload):
    if payload["task"] == "model_specs":
        return {"modality": "Text_Generation", "best_for": ["Long_Conversations"],
                "license_class": "Permissive", "suggested_tier": "Tier_3", "context_length": 131072,
                "price_input_per_1m": 0.03, "price_output_per_1m": 0.14, "tool_calling": True,
                "reasoning": False, "confident": True, "evidence": "Context 131,072 tokens"}
    if payload["task"] == "bottom_line":
        return {"bottom_line": "OpenAI's own open-weight 21B-parameter model.",
                "what_it_solves": "A cheap default for high-volume sub-agent work.",
                "confident": True}
    if payload["task"] == "sensitivity":
        return {"sensitivity": "normal", "reason": "a language model"}
    return {"terms": []}


class LocalServer(providers.Scripted):
    def models(self):
        return ["scripted-demo"]


class DeepInfra(providers.Scripted):
    def models(self):
        return ["openai/gpt-oss-20b", "acme/no-tools-model"]


# A fake key, so the tile's DeepInfra tab queries its listing instead of
# showing "no key saved". The chat model (tier 1) stays under Local server,
# unaffected: this key is never used to call a real endpoint in the demo.
os.environ.setdefault("DEEPINFRA_API_KEY", "sk-demo-fake-not-a-real-key")
local_provider = LocalServer(model, name="scripted-demo")
deepinfra_provider = DeepInfra(model, name="deepinfra-demo")
app = App(vault, token="demo", keys=KeyStore(use_keyring=False),
          allowed_origins=set(filter(None, [os.environ.get("DEMO_HOST_ORIGIN")])),
          provider_for=lambda choice: deepinfra_provider if choice.get("provider") == "deepinfra"
                                     else local_provider,
          broker_timeout=120)

# A write-capable macro whose approved run sent its first step and never recorded
# the outcome (the app stopped part way), so a message with "macro" in it shows the
# outcome-unknown card, answered through its recovery handle.
from resource_librarian import agent_runtime as _runtime
_runtime.MACROS["demo_two_notes"] = _runtime.Macro("demo_two_notes", 1, "Two demo notes", (
    _runtime.MacroStep("write_note", {"folder": "Notes", "name": "$first", "body": "First"}),
    _runtime.MacroStep("write_note", {"folder": "Notes", "name": "$second", "body": "Second"}),
), True)
_macro_inputs = {"first": "Macro first note", "second": "Macro second note"}
_macro_checkpoint = app._serialized("demo-macro-checkpoint", lambda: app.checkpoints.ensure(
    "macro_expansion", _runtime._checkpoint_scope(_runtime.MACROS["demo_two_notes"], _macro_inputs),
    evidence=_runtime._expanded_plan(_runtime.MACROS["demo_two_notes"], _macro_inputs),
    choices=["approve", "cancel"], default="cancel", requester="agent"))
app._serialized("demo-macro-approve", lambda: app.checkpoints.resolve(_macro_checkpoint["id"], "approve"))
_macro_journal = _runtime.MacroJournal(vault, _macro_checkpoint["id"])
_macro_journal.append({"type": "started", "macro": "demo_two_notes", "version": 1,
                       "scope": _runtime._checkpoint_scope(_runtime.MACROS["demo_two_notes"], _macro_inputs),
                       "inputs": _macro_inputs})
_macro_journal.append({"type": "dispatch", "index": 0, "tool": "write_note", "arguments": {}})
_MACRO_RUN = {"macro": "demo_two_notes", "inputs": {**_macro_inputs, "checkpoint_id": _macro_checkpoint["id"]}}

# The person's own "Profile this model" click needs a real fetcher and clerk
# endpoint, which this demo's chat provider does not carry; give ingest its own.
_profile_ctx = Context(tier="curate", vault=vault, extras={
    "clerk": clerk.Scripted(model_specs_answers),
    "fetcher": intake.Replay({"https://deepinfra.com/openai/gpt-oss-20b": MODEL_PAGE})})
from resource_librarian.index import Index as _Index
from resource_librarian.promote import promote as _promote, Draft as _Draft
from resource_librarian.search import Engine as _Engine
_promote(vault, _Engine(_Index(vault)), _Draft(
    name="no-tools-model - deepinfra", kind="model", title="acme/no-tools-model",
    canonical_url="https://deepinfra.com/acme/no-tools-model",
    bottom_line="A small text model with no tool-calling support.",
    what_it_solves="Plain completions where no tool use is needed.",
    fields={"provider": "deepinfra", "model_id": "acme/no-tools-model",
            "modality": "Text_Generation", "best_for": ["Small_Coding_Tasks"],
            "license_class": "Permissive", "suggested_tier": "Tier_2", "tool_calling": False},
    sections={"Specs": "- **Provider**: deepinfra (`acme/no-tools-model`)\n"
                       "- No tool/function calling."}, attested_by="agent"))

# The Deep read button also needs its own clerk, standing in for a model
# running the full lens chain (perspective -> attention -> challenge -> role
# -> probe -> synthesize), so the lens review view has a real, richly-filled
# lens to show rather than an empty queue.
ROWSTREAM_QUOTE = ("rowstream reads the Postgres write-ahead log and streams every row change "
                  "to Kafka topics.")


def deep_read_answers(payload):
    task = payload["task"]
    if task == "points":
        return {"bullets": ["rowstream streams every Postgres row change to Kafka"]}
    if task == "limits":
        return {"bullets": []}
    if task == "terms":
        return {"terms": []}
    if task == "lens_perspective":
        return {"has_perspective": True, "name": "Change-stream first",
                "explanation": "read a data system by asking what changed, not what it "
                              "currently holds",
                "source_quote": ROWSTREAM_QUOTE}
    if task == "lens_attention":
        return {"attends_to": [{"what": "what changed, not the current state",
                                "because": ROWSTREAM_QUOTE}],
                "deprioritizes": ["the database's current snapshot"]}
    if task == "lens_discriminate":
        from conftest import blind_answer
        return blind_answer(payload, "Change-stream first", ROWSTREAM_QUOTE)
    if task == "lens_role":
        return {"role_purpose": "trace what changed and where it propagated",
                "role_capabilities": ["stream processing"],
                "role_expectations": ["names the change, not just the end state"],
                "transfers_to": ["auditing a bank ledger by its transactions, not its balance",
                                 "debugging a UI by its event log, not its final render"]}
    if task == "lens_probe":
        return {"probes": [{"question": "what changed here, not just what the state is now?",
                            "because": ROWSTREAM_QUOTE}],
                "catches": "describing the current state instead of how it got there",
                "applies_when": "on a system with an event or change log",
                "not_when": "on a system with no history, only a snapshot"}
    if task == "lens_synthesize":
        return {"prompt_fragment": "Before describing the current state, trace what changed "
                                   "and where each change propagated to."}
    return {"terms": []}


_deep_read_ctx = Context(tier="contribute", vault=vault,
                         extras={"clerk": clerk.Scripted(deep_read_answers), "caller_kind": "person"})
_person_call = app.person_call
_batch_injection = threading.local()
_batch_extras = app._extras

def _demo_extras():
    extras = _batch_extras()
    if getattr(_batch_injection, "enabled", False):
        # The approval journey needs a deterministic partial batch: the scripted Clerk can
        # draft from the abstract, while Replay deliberately has no PDF response. Never call
        # a network fetcher or a paid model from this UI fixture.
        extras["clerk"] = clerk.Scripted(lambda payload: {
            "bottom_line": "Reading a database write-ahead log captures each change once with bounded lag.",
            "what_it_solves": "Capturing database changes from a write-ahead log with bounded lag.",
            "confident": True,
        } if payload.get("task") == "bottom_line" else {})
        extras["fetcher"] = intake.Replay({})
    return extras

app._extras = _demo_extras


def person_call(name, arguments, session="", actor=None):
    # `actor` as the Core's own person_call takes it (the UI smoke's Desk and Lenses calls pass it;
    # without it they failed with a TypeError: delegated UI review, 27 November).
    if name == "ingest" and str(arguments.get("ref", "")).startswith("model:"):
        return REGISTRY.call(name, arguments, _profile_ctx)
    if name == "deep_read":
        return REGISTRY.call(name, arguments, _deep_read_ctx)
    if name == "process_approved":
        _batch_injection.enabled = True
        try:
            return _person_call(name, arguments, session, actor)
        finally:
            _batch_injection.enabled = False
    return _person_call(name, arguments, session, actor)


# A tiny fixed MCP Registry, for the settings smoke steps' Browse box - not
# the real network (offline, deterministic), same fake-server-on-a-thread
# pattern as test_clerk.py, shaped like the real registry's own response
# (confirmed live against registry.modelcontextprotocol.io on 2026-09-27;
# see tests/test_mcp_client.py's fixture for the same fixed page).
if app.mcp is not None:
    import resource_librarian.mcp_client as _mcp_client
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class _FakeRegistry(BaseHTTPRequestHandler):
        def do_GET(self):                                     # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"servers": [{"server": {
                "name": "io.github.example/weather-mcp",
                "title": "Weather MCP",
                "description": "Current conditions and forecasts, no key required.",
                "repository": {"url": "https://github.com/example/weather-mcp"},
                "packages": [{"registryType": "npm", "identifier": "weather-mcp",
                             "transport": {"type": "stdio"}}]}}]}).encode())

        def log_message(self, *a):
            pass

    _registry_server = HTTPServer(("127.0.0.1", 0), _FakeRegistry)
    threading.Thread(target=_registry_server.serve_forever, daemon=True).start()
    _mcp_client.REGISTRY_SEARCH_URL = (
        f"http://127.0.0.1:{_registry_server.server_address[1]}/v0/servers")

app.person_call = person_call

server = build(app, 0)
# A run started by hand (not by run-smoke.mjs, which stops its own) can be told to
# end itself: on Windows a stopped shell does not stop the venv's interpreter child.
if os.environ.get("LIBRARIAN_DEMO_SECONDS"):
    threading.Timer(float(os.environ["LIBRARIAN_DEMO_SECONDS"]), lambda: os._exit(0)).start()
print(json.dumps({"url": f"http://127.0.0.1:{server.server_address[1]}/"}), flush=True)
server.serve_forever()
