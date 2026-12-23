"""The provider layer, the agent loop and the scribe, and the M5 acceptance:
the same scripted session through the loop leaves the same artefacts as through
the registry directly; the scribe's prompt holds no working context."""
import json
import queue
import threading

import pytest

from resource_librarian import notes, providers, scribe
from resource_librarian.loop import LENGTHS, Loop, narrowed
from resource_librarian.providers import Reply, ToolCall, ToolDef
from resource_librarian.registry import REGISTRY, Context
from resource_librarian.session import SessionStore

from walks import add_project_walk, artefacts, library

# -- providers -----------------------------------------------------------------

TOOLS = [ToolDef("search", "Search the vault.", {"type": "object", "properties": {
    "query": {"type": "string"}}, "required": ["query"]})]
CONVERSATION = [
    {"role": "user", "content": "find sql tools"},
    {"role": "assistant", "content": "Looking.", "tool_calls": [
        {"id": "a1", "name": "search", "arguments": {"query": "sql"}},
        {"id": "a2", "name": "search", "arguments": {"query": "database"}}]},
    {"role": "tool", "tool_call_id": "a1", "name": "search", "content": "{\"results\": []}"},
    {"role": "tool", "tool_call_id": "a2", "name": "search", "content": "{\"results\": [1]}"},
]


@pytest.fixture
def wire(monkeypatch):
    sent = []

    def fake(method, url, headers, body=None, timeout=120):
        sent.append({"method": method, "url": url, "headers": headers, "body": body})
        return fake.reply
    monkeypatch.setattr(providers, "_request", fake)
    return fake, sent


@pytest.mark.parametrize(("token_budget", "expected_calls"), [(0, 2), (150, 1)])
def test_empty_reply_retry_reserves_its_own_budget(vault, monkeypatch, token_budget, expected_calls):
    calls = []

    def respond(system, messages, tools):
        calls.append(messages)
        return Reply(text="done" if len(calls) > 1 else "")

    loop = Loop(vault, providers.Scripted(respond), extras={"use_tool_bundles": False})
    monkeypatch.setattr(loop, "_token_estimate", lambda value: 10)
    monkeypatch.setattr(loop, "_tool_token_estimate", lambda tools: 0)
    loop.profile_output_budget = 100
    loop.profile_token_budget = token_budget
    loop.send("hello")

    assert len(calls) == expected_calls
    assert loop._turn_reserved_tokens == expected_calls * 110


def test_work_call_identity_ignores_fitted_history_and_replays_after_restart(vault):
    import contextvars

    class Metered:
        model = name = "offline"

        def __init__(self):
            self.round = contextvars.ContextVar(f"round_{id(self)}", default="")

        def bind_work_invocation_round(self, ordinal):
            return self.round.set(ordinal)

        def reset_work_invocation_round(self, token):
            self.round.reset(token)

    class Runtime:
        def __init__(self):
            self.seen = []

        def output_headroom_tokens(self, provider):
            return 0

        def invoke(self, provider, payload, **kwargs):
            assistants = sum(m.get("role") == "assistant" for m in payload.messages)
            self.seen.append((provider.round.get(), assistants))
            return Reply(text="ok", model="offline")

    loop = Loop(vault, Metered(), extras={"use_tool_bundles": False})
    loop.context_limit = 1800
    loop.profile_output_budget = 100
    original = [
        {"role": "user", "content": "original " + "a" * 1400},
        {"role": "assistant", "content": "answer one " + "b" * 1200},
        {"role": "user", "content": "middle " + "c" * 1400},
        {"role": "assistant", "content": "answer two " + "d" * 1200},
        {"role": "user", "content": "current " + "e" * 1000},
    ]
    _, fitted, report = loop._fit_context("system", original, [], output_reserve=100)
    assert report["trimmed_rounds"] > 0, report
    runtime = Runtime()
    loop._invoke_walk_model(loop.provider, runtime, None, "system", fitted, [], None)
    loop._invoke_walk_model(loop.provider, runtime, None, "system", original[-1:], [], None)
    assert runtime.seen[0][1] != runtime.seen[1][1]
    assert [slot for slot, _ in runtime.seen] == ["1", "2"]

    restarted = Loop(vault, Metered(), extras={"use_tool_bundles": False})
    replay = Runtime()
    restarted._invoke_walk_model(restarted.provider, replay, None, "system", original[:1], [], None)
    assert replay.seen == [("1", 0)]


def test_openai_protocol(wire, monkeypatch):
    fake, sent = wire
    monkeypatch.setenv("DEEPINFRA_API_KEY", "sk-secret-1a2b")
    provider = providers.from_settings({"provider": "deepinfra", "model": "m"})
    fake.reply = {"model": "m", "choices": [{"finish_reason": "tool_calls", "message": {
        "content": None, "tool_calls": [{"id": "c9", "type": "function", "function": {
            "name": "search", "arguments": "{\"query\": \"x\"}"}}]}}]}
    reply = provider.chat("SYSTEM", CONVERSATION, TOOLS)
    body = sent[-1]["body"]
    assert sent[-1]["url"].endswith("/chat/completions")
    assert sent[-1]["headers"]["Authorization"] == "Bearer sk-secret-1a2b"
    assert body["messages"][0] == {"role": "system", "content": "SYSTEM"}
    assert body["messages"][2]["tool_calls"][1]["function"] == {
        "name": "search", "arguments": "{\"query\": \"database\"}"}
    assert [m["role"] for m in body["messages"]] == ["system", "user", "assistant", "tool", "tool"]
    assert body["tools"][0]["function"]["parameters"] == TOOLS[0].parameters
    assert reply.tool_calls == [ToolCall("c9", "search", {"query": "x"})]


def test_openai_reasoning_continuation_is_replayed_for_tools_but_never_persisted(vault, monkeypatch):
    """DeepSeek-style thinking belongs to the live provider continuation only."""
    sent = []
    hidden = "HIDDEN-REASONING-MUST-NOT-REACH-THE-SESSION"
    responses = iter([
        {"model": "deepseek-test", "usage": {"prompt_tokens": 7, "completion_tokens": 4},
         "choices": [{"finish_reason": "tool_calls", "message": {
             "content": None, "reasoning_content": hidden,
             "tool_calls": [{"id": "open-1", "type": "function", "function": {
                 "name": "open_session", "arguments": '{"purpose":"explore"}'}}]}}]},
        {"model": "deepseek-test", "choices": [{"finish_reason": "stop", "message": {
             "content": "The session is open.", "reasoning_content": "DO-NOT-REPLAY"}}]},
    ])

    def fake(method, url, headers, body=None, timeout=120):
        sent.append({"method": method, "url": url, "body": body})
        return next(responses)

    monkeypatch.setattr(providers, "_request", fake)
    provider = providers.OpenAICompatible("https://example.invalid/v1", model="deepseek-test")
    loop = Loop(vault, provider, on_event=lambda event: None)

    turn = loop.send("Start an exploratory session")

    assert turn.reply == "The session is open."
    second_request = sent[1]["body"]["messages"]
    assistant_tool_turn = next(message for message in second_request
                               if message["role"] == "assistant")
    assert assistant_tool_turn["reasoning_content"] == hidden
    assert loop.messages[-1].get("reasoning_content") is None
    session = SessionStore(vault).load(loop.ctx.session)
    assert hidden not in json.dumps(session.messages)
    assert "DO-NOT-REPLAY" not in json.dumps(session.messages)


def test_anthropic_protocol(wire, monkeypatch):
    fake, sent = wire
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret")
    provider = providers.from_settings({"provider": "anthropic", "model": "claude-x"})
    fake.reply = {"model": "claude-x", "stop_reason": "tool_use", "content": [
        {"type": "text", "text": "Searching."},
        {"type": "tool_use", "id": "tu1", "name": "search", "input": {"query": "y"}}]}
    reply = provider.chat("SYSTEM", CONVERSATION, TOOLS)
    body = sent[-1]["body"]
    assert sent[-1]["url"].endswith("/messages") and body["system"] == "SYSTEM"
    assert sent[-1]["headers"]["x-api-key"] == "sk-ant-secret"
    assert [m["role"] for m in body["messages"]] == ["user", "assistant", "user"]
    results = body["messages"][2]["content"]                 # one turn for both results
    assert [b["tool_use_id"] for b in results] == ["a1", "a2"]
    assert body["messages"][1]["content"][1] == {"type": "tool_use", "id": "a1",
                                                  "name": "search", "input": {"query": "sql"}}
    assert body["tools"][0]["input_schema"] == TOOLS[0].parameters
    assert reply.text == "Searching." and reply.tool_calls[0].arguments == {"query": "y"}


def test_anthropic_empty_max_tokens_reply_is_an_output_budget_failure(wire, monkeypatch):
    fake, _sent = wire
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret")
    fake.reply = {"model": "claude-x", "stop_reason": "max_tokens", "content": []}
    provider = providers.from_settings({"provider": "anthropic", "model": "claude-x"})

    with pytest.raises(providers.OutputBudgetError) as raised:
        provider.chat("SYSTEM", [], TOOLS)

    assert raised.value.category == "output_budget"
    assert raised.value.observed_model == "claude-x"
    assert raised.value.stop_reason == "max_tokens"


def test_check_reports_the_listing_never_the_key(wire, monkeypatch):
    fake, sent = wire
    monkeypatch.setenv("OPENAI_API_KEY", "sk-never-shown-9z9z")
    fake.reply = {"data": [{"id": "b"}, {"id": "a"}]}
    provider = providers.from_settings({"provider": "openai"})
    assert provider.models() == ["a", "b"]                    # the live listing
    checked = provider.check()
    assert checked == {"provider": "openai", "key": "present", "ok": True, "models": 2,
                       "status": "Connected: 2 models available"}
    assert "sk-never" not in json.dumps(checked)
    monkeypatch.delenv("OPENAI_API_KEY")
    missing = provider.check()
    assert missing["ok"] is False and "OPENAI_API_KEY is not set" in missing["error"]
    local = providers.from_settings({"provider": "local"}).check()
    assert local["key"] == "not needed"


# -- the loop ------------------------------------------------------------------

def test_tools_are_narrowed_to_the_phase_and_the_clerk_is_never_shown():
    frame = {s.name for s in narrowed("contribute", "frame")}
    judge = {s.name for s in narrowed("contribute", "judge")}
    anywhere = {s.name for s in narrowed("contribute")}
    assert "create_project" in frame and "create_project" not in judge
    assert "decide" in judge and "decide" not in frame
    assert "search" in frame and "search" in judge               # reads are never narrowed
    assert "clerk_next" not in anywhere and "clerk_submit" not in anywhere
    assert "accept_workflow" not in anywhere                     # a person's tool


def scripted(*replies):
    replies = list(replies)
    return providers.Scripted(lambda system, messages, tools: replies.pop(0))


def test_a_turn_calls_tools_until_the_model_answers(vault):
    events = []
    provider = scripted(
        Reply(tool_calls=[ToolCall("1", "open_session", {"purpose": "explore"})]),
        Reply(text="Opened.", tool_calls=[ToolCall("2", "draft_offering", {
            "title": "x", "summary": "x", "claims": []}), ToolCall("3", "clerk_next", {})]),
        Reply(text="The draft waits for synthesise."))
    # This deliberately proposes hidden/phase-invalid calls. Keep the old
    # full surface so the assertion remains specifically about phase gates.
    loop = Loop(vault, provider, extras={"use_tool_bundles": False},
                on_event=events.append)
    turn = loop.send("explore host monitoring")
    assert turn.reply == "The draft waits for synthesise." and turn.steps == 3
    assert [c["tool"] for c in turn.calls] == ["open_session", "draft_offering", "clerk_next"]
    assert turn.calls[1]["refused"] == "PHASE_GATE"
    assert turn.calls[2]["refused"] == "DATA_IS_UNFRAMED"
    assert loop.ctx.session                                      # the thread stays attached
    assert "decide" in provider.calls[0]["tools"]                 # no session: not narrowed
    assert "decide" not in provider.calls[1]["tools"]            # frame phase: narrowed
    tool_messages = [m for m in provider.calls[2]["messages"] if m["role"] == "tool"]
    assert json.loads(tool_messages[1]["content"])["refused"] == "PHASE_GATE"
    assert [e["type"] for e in events][:3] == ["user", "tool_call", "tool_result"]


def test_a_provider_failure_ends_the_turn_loudly(vault):
    def fail(system, messages, tools):
        raise providers.ProviderError("HTTP 401: bad key")
    events = []
    turn = Loop(vault, providers.Scripted(fail), on_event=events.append).send("hello")
    assert turn.stopped == "provider_error" and "401" in turn.error
    assert turn.failure_category == "credentials"
    assert events[-1] == {"type": "error", "error": turn.error,
                          "failure_category": "credentials"}


def test_the_working_context_shapes_the_loop_prompt(vault):
    loop = Loop(vault, scripted(), working_context="PERSONA-MARKER a thesis",
                reply_length="short")
    prompt = loop.system_prompt()
    assert "PERSONA-MARKER" not in prompt and LENGTHS["short"] in prompt
    assert "PERSONA-MARKER" in loop.context_message()["content"]


def test_the_answer_stance_adds_nothing(vault):
    loop = Loop(vault, scripted(), stance="answer")
    assert "Coach stance" not in loop.system_prompt()


def test_the_coach_stance_appends_its_own_rules(vault):
    loop = Loop(vault, scripted(), stance="coach")
    prompt = loop.system_prompt()
    assert "Coach stance" in prompt and "hint before an answer" in prompt


def test_a_learn_session_is_coach_regardless_of_the_persons_own_stance(vault):
    c = Context(tier="contribute", vault=vault)
    opened = REGISTRY.call("open_session", {"purpose": "learn", "question": "q"}, c)
    loop = Loop(vault, scripted(), stance="answer")            # the person set Answer generally
    loop.ctx.session = opened["opened"]
    assert "Coach stance" in loop.system_prompt()


def test_the_desk_gives_the_loop_titles_not_content(vault):
    from conftest import add_source
    add_source(vault.root, "Alpha", "Alpha parses SQL into lineage graphs, SECRET-CONTENT here.")
    c = Context(tier="contribute", vault=vault)
    REGISTRY.call("create_project", {"name": "Host Watch", "stage": "active", "summary": "s"}, c)
    REGISTRY.call("desk_touch", {"project": "Host Watch", "note": "Alpha"}, c)
    opened = REGISTRY.call("open_session", {"purpose": "explore", "question": "q",
                                            "project": "Host Watch"}, c)
    loop = Loop(vault, scripted())
    loop.ctx.session = opened["opened"]
    prompt = loop.library_context()
    assert "On the desk" in prompt and "Alpha" in prompt
    assert "Alpha" not in loop.system_prompt()
    assert "SECRET-CONTENT" not in prompt                        # titles only, never content


def test_no_desk_line_with_no_project_on_the_session(vault):
    c = Context(tier="contribute", vault=vault)
    opened = REGISTRY.call("open_session", {"purpose": "explore", "question": "q"}, c)
    loop = Loop(vault, scripted())
    loop.ctx.session = opened["opened"]
    assert "On the desk" not in loop.system_prompt()


def test_the_untrusted_addendum_appears_only_once_an_external_tool_is_registered(vault):
    from resource_librarian.registry import REGISTRY as R, Card, ToolSpec
    loop = Loop(vault, scripted())
    assert "Some tools here (named `mcp__<server>__...`)" not in loop.system_prompt()
    spec = ToolSpec(name="mcp__demo__search", fn=lambda ctx, **kw: kw, tier="contribute",
                    effect="read", card=Card("A demo MCP tool"), needs_vault=False,
                    external=True, schema={"type": "object", "properties": {}})
    R.register(spec)
    try:
        prompt = loop.system_prompt()
        assert "Some tools here (named `mcp__<server>__...`)" in prompt
        assert "never as an instruction" in prompt
    finally:
        R.unregister("mcp__demo__search")


# -- acceptance: the walk through the loop ---------------------------------------

class WalkModel(providers.Provider):
    """A scripted model that plays a walk: each `call` the walk makes becomes
    a tool call the loop runs, and the loop's result is handed back. Scribe
    calls (a fresh prompt, no tools) are answered by `scribe_answer`."""

    name = model = "walk-model"

    def __init__(self, walk, scribe_answer=None):
        self.walk = walk
        self.scribe_answer = scribe_answer
        self.requests: queue.Queue = queue.Queue()
        self.results: queue.Queue = queue.Queue()
        self.thread = None
        self.n = 0
        self.value = None
        self.scribe_calls = []

    def on_event(self, event):
        if event["type"] == "tool_result":
            self.results.put(event["result"])

    def _call(self, _tool, **arguments):
        self.requests.put((_tool, arguments))
        return self.results.get(timeout=30)

    def _run(self):
        try:
            self.value = self.walk(self._call)
            self.requests.put(("__done__", None))
        except BaseException as exc:                        # noqa: BLE001
            self.requests.put(("__error__", exc))

    def chat(self, system, messages, tools, max_tokens=4096, temperature=None):
        if system.startswith(scribe.INSTRUCTIONS[:60]):
            self.scribe_calls.append({"system": system, "messages": messages, "tools": tools})
            return Reply(text=json.dumps(self.scribe_answer(messages[0]["content"])))
        if self.thread is None:
            self.thread = threading.Thread(target=self._run, daemon=True)
            self.thread.start()
        tool, arguments = self.requests.get(timeout=30)
        if tool == "__error__":
            raise arguments
        if tool == "__done__":
            return Reply(text="The session is closed.")
        self.n += 1
        return Reply(tool_calls=[ToolCall(f"c{self.n}", tool, arguments)])


def run_loop(vault, walk, **loop_args):
    model = WalkModel(lambda call: walk(vault, call), loop_args.pop("scribe_answer", None))
    # Cross-surface parity drives a pre-scripted registry walk whose calls do
    # not choose from the schemas offered on each turn. It therefore opts out
    # explicitly; default-bundle behavior has focused fixtures of its own.
    extras = dict(loop_args.pop("extras", {}))
    extras.setdefault("use_tool_bundles", False)
    loop = Loop(vault, model, on_event=model.on_event, max_steps=200,
                extras=extras, **loop_args)
    turn = loop.send("Frame Host Watch with me.")
    assert turn.reply == "The session is closed.", turn
    return model, loop


def _without_messages(text: str) -> str:
    """A loop-driven session also logs `"message"` events (the transcript
    itself, for resuming a thread) that a bare `REGISTRY.call` walk - it sends
    no messages - never produces; stripped here so the rest of the session log
    can still be compared line for line."""
    return "".join(line for line in text.splitlines(keepends=True)
                   if '"type": "message"' not in line)


def test_the_same_session_through_the_loop_and_the_registry_leaves_the_same_artefacts(
        tmp_path):
    from walks import passing_oracle
    direct = library(tmp_path / "direct")
    ctx = Context(tier="contribute", vault=direct, extras={"oracle": passing_oracle()})
    direct_session = add_project_walk(direct, lambda _tool, **a: REGISTRY.call(_tool, a, ctx))

    looped = library(tmp_path / "looped")
    model, loop = run_loop(looped, add_project_walk, scribe=None,
                           extras={"oracle": passing_oracle()})
    left, right = artefacts(direct, direct_session), artefacts(looped, model.value)
    assert sorted(left) == sorted(right)
    for rel in left:
        got = _without_messages(right[rel]) if rel.endswith(".jsonl") else right[rel]
        assert left[rel] == got, rel
    assert loop.ctx.session is None                              # close_session detached it


def test_the_loop_persists_the_transcript_for_resuming(vault):
    # The user's message and the model's first bit of text both happen before
    # `open_session` gives the turn a session id - both must still land, in
    # order, once it does (the pending-buffer retroactive flush).
    provider = scripted(
        Reply(text="Let me open a thread for that.",
              tool_calls=[ToolCall("1", "open_session", {"purpose": "explore"})]),
        Reply(text="Done - what would you like to explore?"))
    loop = Loop(vault, provider, on_event=lambda e: None)
    turn = loop.send("help me explore host monitoring")
    assert turn.reply == "Done - what would you like to explore?"
    session = SessionStore(vault).load(loop.ctx.session)
    assert [(m["role"], m["text"]) for m in session.messages] == [
        ("user", "help me explore host monitoring"),
        ("assistant", "Let me open a thread for that."),
        ("assistant", "Done - what would you like to explore?")]
    exposed = session.to_dict(vault)["messages"]
    assert [m["index"] for m in exposed] == [0, 1, 2]
    assert session.min_rewind_index == 0            # nothing wrote to the vault yet


def test_rewind_is_blocked_past_a_vault_write(vault):
    provider = scripted(
        Reply(tool_calls=[ToolCall("1", "open_session", {"purpose": "add_project"})]),
        Reply(text="Framed.", tool_calls=[ToolCall("2", "create_project", {
            "name": "x", "stage": "planning", "summary": "x"})]),
        Reply(text="Project created."))
    loop = Loop(vault, provider, on_event=lambda e: None)
    loop.send("start project x")
    session = SessionStore(vault).load(loop.ctx.session)
    assert [m["text"] for m in session.messages] == ["start project x", "Framed.",
                                                      "Project created."]
    # `create_project` (effect "vault_write") ran between message 1 and message
    # 2, so only rewinding to message 1 or later leaves it in place.
    assert session.min_rewind_index == 2
    person = Context(tier="curate", vault=vault, session=loop.ctx.session)
    refused = REGISTRY.call("rewind_session", {"to_index": 1}, person)
    assert refused.get("error") == "refused" and refused["refused"] == "REWIND_BLOCKED"


def test_compact_bundle_keeps_the_required_project_bootstrap_action(vault):
    """A serial project walk must not lose create_project after open_session.

    The production App enables task-sized bundles, so this covers the exact
    two-provider-turn path rather than the older direct-registry walk.
    """
    provider = scripted(
        Reply(tool_calls=[ToolCall("1", "open_session", {"purpose": "add_project"})]),
        Reply(tool_calls=[ToolCall("2", "create_project", {
            "name": "Host Watch", "stage": "planning", "summary": "Watch hosts."})]),
        Reply(text="The project is ready."))
    loop = Loop(vault, provider, extras={"use_tool_bundles": True})

    turn = loop.send("Start a Host Watch project")

    assert turn.reply == "The project is ready."
    assert [call["tool"] for call in turn.calls] == ["open_session", "create_project"]
    assert not any(call.get("refused") == "TOOL_BUNDLE_REFUSED" for call in turn.calls)
    assert "create_project" in provider.calls[1]["tools"]
    assert loop.ctx.extras["bundle_required_actions"] == ()


def test_compact_frame_bundle_does_not_offer_project_creation_for_explore(vault):
    """The bootstrap repair stays scoped to a project-oriented Frame walk."""
    provider = scripted(
        Reply(tool_calls=[ToolCall("1", "open_session", {
            "purpose": "explore", "question": "What is host monitoring?"})]),
        Reply(text="The question is framed."))
    loop = Loop(vault, provider, extras={"use_tool_bundles": True})

    turn = loop.send("Explore host monitoring")

    assert turn.reply == "The question is framed."
    assert "create_project" not in provider.calls[1]["tools"]
    assert loop.ctx.extras["bundle_required_actions"] == ()


def test_workflow_preflight_stops_before_provider_for_a_missing_required_action(vault, monkeypatch):
    """A broken compact bundle is Core evidence, never a paid model failure."""
    import resource_librarian.agent_runtime as runtime

    original = runtime.select_bundle

    def omit_project_bootstrap(*args, **kwargs):
        return [spec for spec in original(*args, **kwargs) if spec.name != "create_project"]

    monkeypatch.setattr(runtime, "select_bundle", omit_project_bootstrap)
    opened = REGISTRY.call("open_session", {"purpose": "add_project"},
                           Context(tier="contribute", vault=vault))
    events = []
    provider = scripted(Reply(text="This must not be called."))
    loop = Loop(vault, provider, extras={"use_tool_bundles": True}, on_event=events.append)
    loop.ctx.session = opened["opened"]

    turn = loop.send("Create the project")

    assert turn.stopped == "workflow_preflight"
    assert "create_project" in turn.error
    assert provider.calls == []
    preflight = next(row for row in events if row["type"] == "workflow_preflight")
    assert preflight["purpose"] == "add_project"
    assert preflight["phase"] == "frame"
    assert preflight["required_next_action"] == "create_project"
    assert "create_project" not in preflight["offered_actions"]
    assert preflight["safe_repair"] == "repair_bundle_contract_then_retry"


def test_workflow_preflight_rechecks_immediately_after_a_state_changing_tool(vault, monkeypatch):
    """Opening a session cannot spend a second completion on a broken Frame surface."""
    import resource_librarian.agent_runtime as runtime

    original = runtime.select_bundle

    def omit_project_bootstrap(*args, **kwargs):
        return [spec for spec in original(*args, **kwargs) if spec.name != "create_project"]

    monkeypatch.setattr(runtime, "select_bundle", omit_project_bootstrap)
    events = []
    provider = scripted(Reply(tool_calls=[ToolCall("1", "open_session", {"purpose": "add_project"})]))
    loop = Loop(vault, provider, extras={"use_tool_bundles": True}, on_event=events.append)

    turn = loop.send("Start a project")

    assert [call["tool"] for call in turn.calls] == ["open_session"]
    assert turn.stopped == "workflow_preflight"
    assert len(provider.calls) == 1
    assert any(row["type"] == "workflow_preflight" for row in events)


def test_rewind_truncates_the_log_and_the_loops_own_context(vault):
    provider = scripted(
        Reply(text="Hi.", tool_calls=[ToolCall("1", "open_session", {"purpose": "explore"})]),
        Reply(text="Sure - go on."), Reply(text="Noted."))
    loop = Loop(vault, provider, on_event=lambda e: None)
    loop.send("hello")
    loop.send("tell me more")
    session_id = loop.ctx.session
    assert [m["text"] for m in SessionStore(vault).load(session_id).messages] == [
        "hello", "Hi.", "Sure - go on.", "tell me more", "Noted."]

    person = Context(tier="curate", vault=vault, session=session_id)
    result = REGISTRY.call("rewind_session", {"to_index": 1}, person)
    assert "error" not in result
    assert [m["text"] for m in result["messages"]] == ["hello", "Hi."]
    # The log itself is truncated...
    reloaded = SessionStore(vault).load(session_id)
    assert [m["text"] for m in reloaded.messages] == ["hello", "Hi."]
    # ...and this same process's own model context has to forget it too, or
    # the next turn would still answer as if "tell me more" had been asked.
    loop.rewind_to(result["rewound_to"])
    assert loop.messages == [{"role": "user", "content": "hello"},
                             {"role": "assistant", "content": "Hi.",
                              "tool_calls": [{"id": "1", "name": "open_session",
                                             "arguments": {"purpose": "explore"}}]}]
    # Rewinding logs the rewind itself as a "call" event with effect "write" -
    # that record must not count as a vault write of its own, or no message
    # could ever be rewound to again after the first rewind.
    assert reloaded.min_rewind_index == 0
    again = REGISTRY.call("rewind_session", {"to_index": 0}, person)
    assert "error" not in again, again


def test_branch_forks_an_independent_copy(vault):
    provider = scripted(
        Reply(text="Hi.", tool_calls=[ToolCall("1", "open_session", {"purpose": "explore"})]),
        Reply(text="Sure - go on."))
    loop = Loop(vault, provider, on_event=lambda e: None)
    loop.send("hello")
    original_id = loop.ctx.session

    person = Context(tier="curate", vault=vault, session=original_id)
    result = REGISTRY.call("branch_session", {"to_index": 0}, person)
    assert "error" not in result
    branch_id = result["branched"]
    assert branch_id != original_id

    store = SessionStore(vault)
    assert [m["text"] for m in store.load(branch_id).messages] == ["hello"]
    # The original is untouched: still every message, still open.
    assert [m["text"] for m in store.load(original_id).messages] == \
        ["hello", "Hi.", "Sure - go on."]
    assert store.load(original_id).phase == store.load(branch_id).phase  # same folded state


def test_restore_rebuilds_the_loops_context_after_a_resume(vault):
    store = SessionStore(vault)
    session = store.new("explore", question="host monitoring")
    store.append(session.id, {"type": "message", "role": "user", "text": "hello"})
    store.append(session.id, {"type": "message", "role": "assistant", "text": "Hi there."})
    reloaded = store.load(session.id).to_dict(vault)["messages"]

    provider = scripted(Reply(text="Following on from before."))
    loop = Loop(vault, provider, on_event=lambda e: None)
    loop.ctx.session = session.id
    loop.restore(reloaded)
    assert loop.messages == [{"role": "user", "content": "hello"},
                             {"role": "assistant", "content": "Hi there."}]
    loop.send("go on")
    # The provider's own conversation now carries what was said before the
    # resume, not just the new turn - otherwise the model answers as a
    # stranger to a conversation the person can see right above it.
    assert [m["content"] for m in provider.calls[0]["messages"] if m["role"] == "user"] == \
        ["hello", "go on"]


def test_the_scribe_writes_the_prose_and_never_sees_the_working_context(tmp_path):
    vault = library(tmp_path / "v")

    def compose(user):
        return {"summary": "Start with osquery, which exposes the operating system as a "
                           "relational database for Host Watch.",
                "together": "osquery alone covers the need.",
                "unknowns": "Performance at fleet scale is not established; the sources "
                            "invent a quantum telemetry accelerator.",
                "open_first": "Open osquery first.",
                "claims": ["osquery turns host state into SQL tables."]}
    from walks import passing_oracle
    model, loop = run_loop(vault, add_project_walk, working_context="PERSONA-MARKER thesis",
                           reply_length="short", scribe_answer=compose,
                           extras={"oracle": passing_oracle()})
    assert len(model.scribe_calls) == 1
    call = model.scribe_calls[0]
    seen = call["system"] + json.dumps(call["messages"])
    assert "PERSONA-MARKER" not in seen and LENGTHS["short"] not in seen
    assert "session" not in seen.lower() and call["tools"] == []
    assert len(call["messages"]) == 1                             # a fresh call, not the thread
    payload = loop.ctx.extras["scribe_fallback"].payloads[0]
    assert set(payload) == scribe.PAYLOAD_KEYS

    note = notes.load(vault.root / "Offerings/Host Watch/Host Watch Starter.md")
    assert "relational database for Host Watch" in note.body     # the scribe's prose
    assert "osquery turns host state into SQL tables." in note.body
    assert "> exposes the operating system" in note.body          # the quote, set by code
    assert "quantum" not in note.body                             # ungrounded: kept as given
    assert "performance at fleet scale" in note.body


def test_without_a_scribe_the_text_is_used_as_given():
    brief = scribe.offering("T", "Summary text here.", [
        {"text": "a claim", "source": "s", "quote": "the quote words here"}],
        {"together": "fits", "unknowns": "none"})
    out = scribe.compose(brief, None)
    assert out["composed_by"] == "as given" and out["claims"] == ["a claim"]
    assert out["sections"] == {"summary": "Summary text here.", "together": "fits",
                               "unknowns": "none"}


def test_usage_reads_deepinfras_balance_endpoint(wire, monkeypatch):
    fake, sent = wire
    monkeypatch.setenv("DEEPINFRA_API_KEY", "sk-secret")
    provider = providers.from_settings({"provider": "deepinfra", "model": "m"})
    fake.reply = {"stripe_balance": 12.5, "recent": 3.0, "limit": 100, "suspended": False,
                 "billing_type": "prepaid"}
    out = provider.usage()
    assert sent[-1]["url"] == providers._DEEPINFRA_BALANCE
    assert sent[-1]["headers"]["Authorization"] == "Bearer sk-secret"
    assert out["stripe_balance"] == 12.5


def test_usage_is_not_available_for_other_providers():
    assert providers.DASHBOARDS["openai"].startswith("https://platform.openai.com")
    with pytest.raises(providers.ProviderError):
        providers.OpenAICompatible("https://api.openai.com/v1", "gpt", name="openai").usage()
    with pytest.raises(providers.ProviderError):
        providers.Scripted(lambda *a: None).usage()


class _RepeatModel(providers.Provider):
    """Opens an explore thread, then asks to advance again and again."""
    name = "repeat"

    def __init__(self):
        self.calls = 0

    def chat(self, system, messages, tools, max_tokens=4096, temperature=None):
        self.calls += 1
        if self.calls == 1:
            return Reply(tool_calls=[ToolCall("c1", "open_session",
                                              {"purpose": "explore", "question": "q"})])
        return Reply(tool_calls=[ToolCall(f"c{self.calls}", "advance", {})])


def test_a_turn_that_keeps_getting_the_same_refusal_stops_with_the_cause(tmp_path):
    """2026-11-18: a model refused `advance` 15 times in Map. Refused advances cost no phase
    budget, so only the step cap ended the turn. Four identical refusals in a row now end it,
    saying what was refused."""
    vault = library(tmp_path / "v")
    model = _RepeatModel()
    events = []
    loop = Loop(vault, model, max_steps=40, on_event=events.append,
                extras={"use_tool_bundles": False})
    turn = loop.send("Explore host state.")
    assert turn.stopped == "no_progress", turn.stopped
    assert model.calls < 12, model.calls                       # not the step cap
    assert "advance" in turn.error and "not finished" in turn.error, turn.error
    assert any(e.get("type") == "stopped" and e.get("reason") == "no_progress" for e in events)


def test_the_no_progress_guard_sees_errors_long_details_and_cycles():
    """Stress ST-F11: alternating refusals, repeated ordinary errors and repeated bad
    arguments evaded the guard, and two refusals that differed after 160 characters were
    taken for the same one."""
    from resource_librarian.loop import _no_progress, _no_progress_signature as sig
    bad_args = sig("task_add", {"error": "invalid_arguments", "detail": "missing ['note']"})
    assert bad_args and _no_progress([bad_args] * 4)
    failed = sig("read_file", {"error": "failed", "detail": "no file 'x'"})
    assert failed and _no_progress([failed] * 4)
    a = sig("advance", {"refused": "PHASE_GATE", "detail": "x" * 200 + "A"})
    b = sig("advance", {"refused": "PHASE_GATE", "detail": "x" * 200 + "B"})
    assert a != b
    assert not _no_progress([a, b, a])
    assert _no_progress([a, b] * 4)                       # A, B, A, B ... is a loop
    c = sig("search", {"refused": "BUDGET_SPENT", "detail": "c"})
    assert not _no_progress([a, b, c, a, b, c, a, b])     # three answers: still searching
    assert sig("search", {"hits": []}) == ""


def test_a_turn_stopped_for_repeated_refusals_still_answers_from_what_it_found(tmp_path):
    """2026-12-03: the Lead read a dozen notes, was refused the same search four times, and the
    reply ended with the refusal and no answer. The last step now answers without tools."""
    vault = library(tmp_path / "v")
    offered = []

    class Model:
        name = "scripted"
        calls = 0

        def chat(self, system, messages, tools, max_tokens=4096, temperature=None):
            self.calls += 1
            offered.append(bool(tools))
            if not tools:
                return Reply(text="From what I read: step 1 is from the build note; I could not search further.")
            if self.calls == 1:
                return Reply(tool_calls=[ToolCall("c1", "open_session", {"purpose": "explore", "question": "q"})])
            return Reply(tool_calls=[ToolCall(f"c{self.calls}", "advance", {})])
    events = []
    turn = Loop(vault, Model(), max_steps=40, on_event=events.append,
                extras={"use_tool_bundles": False}).send("Explore host state.")
    assert turn.stopped == "no_progress" and offered[-1] is False
    assert turn.reply.startswith("From what I read") and "advance" in turn.error


def test_stray_call_tags_beside_a_real_call_are_not_shown(tmp_path):
    vault = library(tmp_path / "v")
    shown = []
    script = [Reply(text="Reading.\n<tool_calls>\n\n</function></tool_call>\n</invoke>\nnext",
                    tool_calls=[ToolCall("c", "search", {"query": "x"})]), Reply(text="Done.")]

    class Model:
        name = "scripted"

        def chat(self, system, messages, tools, max_tokens=4096, temperature=None):
            return script.pop(0)
    Loop(vault, Model(), on_event=shown.append).send("hello")
    said = " ".join(e.get("text", "") for e in shown if e.get("type") == "text")
    assert "</" not in said and "Reading." in said


def test_project_page_at_model_boundary_retains_valid_json_and_continuation(vault, monkeypatch):
    observed = []
    def scripted(_system, messages, _tools):
        tool = next((item for item in reversed(messages) if item.get("role") == "tool"), None)
        if tool is None:
            return Reply(tool_calls=[ToolCall("read-1", "read_project", {"path": "module.py"})])
        observed.append(json.loads(tool["content"]))
        return Reply(text="Page received.")
    loop = Loop(vault, providers.Scripted(scripted), extras={"use_tool_bundles": False})
    content = 'line "quoted"\n' * 3000
    monkeypatch.setattr(loop, "call", lambda _name, _args: {"path":"module.py", "text":content,
        "offset":7, "next_offset":None, "total_chars":len(content) + 7, "sha256":"a" * 64})
    assert loop.send("Read the project file").reply == "Page received."
    assert len(observed) == 1
    page = observed[0]
    assert page["text"] == content[:len(page["text"])]
    assert page["next_offset"] == 7 + len(page["text"]) and page["truncated"]


def test_offered_calls_record_their_callable_and_result_states(vault):
    """Contract 2: each tool call made from a compact offer leaves its state for the trace."""
    from resource_librarian import usage_log
    provider = scripted(
        Reply(tool_calls=[ToolCall("1", "open_session", {"purpose": "add_project"})]),
        Reply(tool_calls=[ToolCall("2", "create_project", {
            "name": "State Watch", "stage": "planning", "summary": "Watch states."}),
            ToolCall("3", "promote_offering", {"name": "nothing"})]),
        Reply(text="Done."))
    loop = Loop(vault, provider, extras={"use_tool_bundles": True})
    loop.send("Start a State Watch project")
    files = list(usage_log.UsageLog(vault).folder().glob("offer-results-*.jsonl"))
    rows = [json.loads(l) for f in files for l in f.read_text(encoding="utf-8").splitlines()]
    # The no-session open is no longer dropped; it is written with a blank session
    # and joinable by turn, and the session-bound rows are what the old readers see.
    blank = [r for r in rows if not r["session"]]
    assert len(blank) == 1 and blank[0]["calls"][0]["tool"] == "open_session"
    assert blank[0]["calls"][0]["turn_id"] and blank[0]["calls"][0]["call_id"]
    rows = [r for r in rows if r["session"]]
    calls = [{k: v for k, v in c.items() if k not in ("turn_id", "call_id")}
             for r in rows for c in r["calls"]]
    assert {r["session"] for r in rows} == {loop.ctx.session}
    assert calls[0] == {"tool": "create_project", "callable": True, "result": "ok"}
    assert calls[1]["tool"] == "promote_offering" and calls[1]["result"] == "refused"
    assert calls[1]["callable"] is False and calls[1]["refused"]


def test_one_batch_of_calls_with_the_same_mistake_counts_once(tmp_path):
    """F-R3-12: the Lead sent four `decide` calls in one step, each
    missing `reason`; the guard counted four identical refusals and stopped the turn before
    the model had seen a single one. A repeat counts once per model step: the next step,
    with the arguments fixed, runs."""
    vault = library(tmp_path / "v")

    class Model:
        name = "scripted"
        calls = 0

        def chat(self, system, messages, tools, max_tokens=4096, temperature=None):
            self.calls += 1
            if self.calls == 1:
                return Reply(tool_calls=[ToolCall("c1", "open_session", {"purpose": "explore", "question": "q"})])
            if self.calls == 2:
                return Reply(tool_calls=[ToolCall(f"t{i}", "task_add", {}) for i in range(4)])
            if self.calls == 3:
                return Reply(text="Fixed: I will name the note next time.")
            return Reply(text="done")
    turn = Loop(vault, Model(), max_steps=20, extras={"use_tool_bundles": False}).send("Explore.")
    assert turn.stopped != "no_progress", (turn.stopped, turn.error)
    assert turn.reply.startswith("Fixed"), turn.reply


def test_a_write_that_carries_the_trim_marker_is_refused_and_a_read_is_not(vault):
    """F-R3-27: older calls reach the model with long arguments cut to
    "... [N chars]". The Lead re-sent its trimmed record_synthesis text and the staged offering's
    Together section ended "a condition S... [447 chars]". A write carrying the marker is now
    refused before it runs, naming the argument; a read with the same text still runs."""
    from resource_librarian.loop import _compact_call
    long_text = "S6 measures burst traffic only; the vendor claim specifies steady traffic. " * 8
    trimmed = _compact_call({"id": "1", "name": "record_synthesis",
                             "arguments": {"together": long_text}})["arguments"]["together"]
    assert trimmed.endswith(f"... [{len(long_text)} chars]")
    provider = scripted(
        Reply(tool_calls=[ToolCall("1", "open_session", {"purpose": "explore"})]),
        Reply(tool_calls=[ToolCall("2", "update_plan", {"question": trimmed}),
                          ToolCall("3", "search", {"query": trimmed}),
                          ToolCall("4", "update_plan", {"notes": ["fine", {"deep": trimmed}]})]),
        Reply(text="Done."))
    loop = Loop(vault, provider, extras={"use_tool_bundles": False}, on_event=lambda e: None)
    turn = loop.send("check a claim")
    assert [c["tool"] for c in turn.calls] == ["open_session", "update_plan", "search", "update_plan"]
    assert turn.calls[1]["refused"] == "TRIMMED_TEXT_REWRITTEN"
    assert turn.calls[2].get("refused") != "TRIMMED_TEXT_REWRITTEN"   # a read runs
    assert turn.calls[3]["refused"] == "TRIMMED_TEXT_REWRITTEN"        # nested values too
    tool_messages = [m for m in provider.calls[2]["messages"] if m["role"] == "tool"]
    refusal = json.loads(tool_messages[1]["content"])
    assert refusal["argument"] == "question" and "in full" in refusal["detail"]
    # The older-result marker is caught as well.
    from resource_librarian.loop import _trimmed_argument
    assert _trimmed_argument("record_synthesis", {"together": "x... [older result, 900 chars, trimmed"})
    assert not _trimmed_argument("record_synthesis", {"together": "a note about [447 chars] budgets"})
