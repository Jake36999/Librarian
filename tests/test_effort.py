"""The effort control: one slider moving every quantity in proportion -
helpers, parallel calls, steps and time per reply, call budgets, how much is reviewed."""
import threading

import pytest

from resource_librarian import effort
from resource_librarian.loop import Loop
from resource_librarian.providers import Reply, ToolCall
from resource_librarian.registry import REGISTRY, Context
from resource_librarian.session import SessionStore
from resource_librarian.tools.staging import clerk_endpoint
from resource_librarian.vault import render_config

from test_sessions import library  # noqa: F401  (fixture)


def test_each_quantity_moves_with_the_slider_between_its_ends():
    low, high = effort.profile(1), effort.profile(10)
    assert (low["lead_agents"], low["tier2_agents"], low["tier3_agents"]) == (1, 3, 5)
    assert (high["lead_agents"], high["tier2_agents"], high["tier3_agents"]) == (4, 12, 25)
    assert low["budget_scale"] == 0.5 and high["budget_scale"] == 2.0
    assert effort.profile(effort.DEFAULT)["budget_scale"] == 1.0      # the default changes nothing
    steps = [effort.profile(n)["turn_steps"] for n in range(1, 11)]
    assert steps == sorted(steps) and steps[0] == 12 and steps[-1] == 80
    assert not low["review_offerings"] and high["review_replies"]
    assert effort.profile(99)["level"] == 10 and effort.profile("x")["level"] == effort.DEFAULT
    # well inside DeepInfra's 200 concurrent requests per model
    assert high["lead_agents"] + high["tier2_agents"] + high["tier3_agents"] < 200


def test_a_sessions_budgets_follow_the_effort_it_runs_under(library):
    c = Context(tier="contribute", vault=library, extras={"effort": effort.profile(10)})
    REGISTRY.call("open_session", {"purpose": "explore", "question": "q"}, c)
    store = SessionStore(library)
    high = store.load(c.session).budget_left()
    store.append(c.session, {"type": "effort", "level": 1, "budget_scale": 0.5})
    low = store.load(c.session).budget_left()
    plain = Context(tier="contribute", vault=library)
    REGISTRY.call("open_session", {"purpose": "explore", "question": "q"}, plain)
    normal = store.load(plain.session).budget_left()
    assert high == 2 * normal and low == normal // 2


def test_the_clerks_parallel_calls_follow_effort(library):
    config = library.config()
    config["clerk"] = {"provider": "deepinfra", "model": "m"}
    library.config_path.write_text(render_config(config))
    for level, n in ((1, 5), (10, 25)):
        c = Context(tier="contribute", vault=library, extras={"effort": effort.profile(level)})
        assert clerk_endpoint(c).concurrency == n
    assert clerk_endpoint(Context(tier="contribute", vault=library)).concurrency == 4  # preset


class Scripted:
    """A provider answering from a script; a helper's or the lead's."""
    name = "scripted"

    def __init__(self, script):
        self.script, self.lock = list(script), threading.Lock()

    def chat(self, system, messages, tools, **kwargs):
        with self.lock:
            step = self.script.pop(0) if self.script else Reply(text="done")
        return step(messages, tools) if callable(step) else step


def test_a_reply_stops_at_its_time_limit(library):
    import time
    offered = []

    def slow(messages, tools):
        time.sleep(0.2)
        offered.append(bool(tools))
        if not tools:                       # the last step is tool-free and must answer
            return Reply(text="From what I gathered: nothing more.")
        return Reply(tool_calls=[ToolCall("c", "search", {"query": "x"})])
    lp = Loop(library, Scripted([slow] * 10), tier="contribute")
    lp.turn_seconds = 0.3
    turn = lp.send("hello")
    # 2026-12-03: out of time used to end the reply with no answer at all
    assert turn.stopped == "time_limit" and turn.steps < 10
    assert turn.reply == "From what I gathered: nothing more." and offered[-1] is False and offered[:-1]


def test_time_spent_waiting_on_a_person_is_not_the_replys_time(library, monkeypatch):
    """2026-12-03: minutes on permission cards used up the reply's time limit."""
    from types import SimpleNamespace
    from resource_librarian import loop as loop_module
    elapsed = [0.0]
    # Only the Loop's clock is controlled; index workers and threading keep real time.
    monkeypatch.setattr(loop_module, "time", SimpleNamespace(monotonic=lambda: elapsed[0]))
    calls = []

    def model(messages, tools):
        calls.append(bool(tools))
        elapsed[0] += 0.05
        if len(calls) == 2:
            elapsed[0] += 5.0
            lp.ctx.extras["_person_waited"] = 5.0          # a person took 5 s over a card
        return Reply(tool_calls=[ToolCall("c", "search", {"query": "x"})]) if len(calls) < 5 else Reply(text="done")
    lp = Loop(library, Scripted([model] * 10), tier="contribute")
    lp.turn_seconds = 0.5
    turn = lp.send("hello")
    assert turn.stopped != "time_limit" and turn.reply == "done" and all(calls)


def test_an_answer_cut_off_at_the_length_limit_says_so(library):
    lp = Loop(library, Scripted([Reply(text="Step 1 is fine.\n\n**Step", stop="length")]), tier="contribute")
    turn = lp.send("hello")
    assert turn.reply.startswith("Step 1 is fine.") and "cut off at the model's length limit" in turn.reply
    assert "hidden reasoning" not in turn.reply          # no usage reported: do not guess the cause
    plain = Loop(library, Scripted([Reply(text="Long.", stop="length",
                                          usage={"output_tokens": 4096, "reasoning_tokens": 0})]),
                 tier="contribute").send("hello")
    assert "cut off" in plain.reply and "hidden reasoning" not in plain.reply
    thought = Loop(library, Scripted([Reply(text="Half.", stop="length",
                                            usage={"output_tokens": 4096, "reasoning_tokens": 3480})]),
                   tier="contribute").send("hello")
    assert "hidden reasoning" in thought.reply
    whole = Loop(library, Scripted([Reply(text="All of it.", stop="stop")]), tier="contribute").send("hello")
    assert whole.reply == "All of it."


LEAK = '<tool_call><function=read_result><parameter=handle>sha256:abc</parameter></function></tool_call>'


def test_a_last_answer_written_as_a_tool_call_is_asked_for_again_in_prose(library):
    """2026-12-03: with tools off, MiMo wrote a tool call as text and the reply ended on it."""
    import time
    nudges = []

    def model(messages, tools):
        time.sleep(0.2)
        if tools:
            return Reply(tool_calls=[ToolCall("c", "search", {"query": "x"})])
        nudges.append(messages[-1]["content"])
        return Reply(text=LEAK if len(nudges) == 1 else "Plain answer from the evidence.")
    lp = Loop(library, Scripted([model] * 10), tier="contribute")
    lp.turn_seconds = 0.3
    turn = lp.send("hello")
    assert turn.stopped == "time_limit" and turn.reply == "Plain answer from the evidence."
    assert len(nudges) == 2 and "plain prose" in nudges[1]


def test_tool_call_markup_beside_a_real_call_is_not_shown_to_the_person(library):
    """2026-12-03: raw `<tool_call id="c2"><parameter=...>` text appeared in the chat, twice."""
    shown = []
    replies = [Reply(text='Checking.\n' + LEAK + '\nmore', tool_calls=[ToolCall("c", "search", {"query": "x"})]),
               Reply(text="Done.")]
    lp = Loop(library, Scripted(replies), tier="contribute", on_event=shown.append)
    lp.send("hello")
    said = " ".join(e.get("text", "") for e in shown if e.get("type") == "text")
    assert "<tool_call" not in said and "Checking." in said and "Done." in said


def test_a_last_answer_that_is_still_a_tool_call_becomes_an_honest_message(library):
    import time

    def model(messages, tools):
        time.sleep(0.2)
        return Reply(tool_calls=[ToolCall("c", "search", {"query": "x"})]) if tools else Reply(text=LEAK)
    lp = Loop(library, Scripted([model] * 10), tier="contribute")
    lp.turn_seconds = 0.3
    turn = lp.send("hello")
    assert "tool_call" not in turn.reply and "ran out of time" in turn.reply


def test_a_final_step_that_still_asks_for_tools_at_the_time_limit_stops_without_running_them(library):
    import time
    def stubborn(messages, tools):
        time.sleep(0.2)
        return Reply(tool_calls=[ToolCall("c", "search", {"query": "x"})])
    lp = Loop(library, Scripted([stubborn] * 10), tier="contribute")
    lp.turn_seconds = 0.3
    turn = lp.send("hello")
    assert turn.stopped == "time_limit" and "tools were disabled" in turn.error


def test_helpers_run_at_once_read_only_and_within_the_effort_cap(library):
    seen = []

    def helper_step(messages, tools):
        names = {t.name for t in tools}
        seen.append(names)
        # ADAPT-09 may add a lower-priority context message before the current
        # question; the first model step is the one with no assistant/tool turn.
        if not any(message["role"] in {"assistant", "tool"} for message in messages):
            return Reply(tool_calls=[ToolCall("w", "write_note", {"folder": "Notes", "name": "x",
                                                                  "body": "y"}),
                                     ToolCall("s", "search", {"query": "operating system"})])
        return Reply(text=f"found osquery ({messages[0]['content'][:20]})")

    provider = Scripted([helper_step] * 20)
    c = Context(tier="contribute", vault=library,
                extras={"effort": effort.profile(1), "agent_provider": lambda tier: provider})
    too_many = REGISTRY.call("delegate", {"questions": ["a", "b"], "tier": 1}, c)
    assert too_many["error"] == "invalid_arguments" and "allows 1" in too_many["detail"]
    out = REGISTRY.call("delegate", {"questions": ["what queries the OS?", "what about SQL?"],
                                     "tier": 2}, c)
    assert out["agents"] == 2 and all("found osquery" in r["answer"] for r in out["results"])
    assert all(names <= {"search", "get_note", "web_search", "read_url", "read_file",
                         "read_source_section", "verify_source_pages",
                         "read_source_file", "read_result", "list_files", "search_work",
                         "topics_list", "read_project", "project_map"}
               for names in seen)
    assert not (library.root / "Notes" / "x.md").exists()            # the write was refused
    assert all("write_note" in r["tools"] for r in out["results"])


def test_no_models_no_helpers(library):
    out = REGISTRY.call("delegate", {"questions": ["a"]}, Context(tier="contribute",
                                                                  vault=library))
    assert out["error"] == "invalid_arguments" and "no model" in out["detail"]


@pytest.mark.parametrize("level", [1, 10])
def test_the_app_keeps_and_applies_the_setting(served, level):
    app, client, _ = served
    chosen = client.post("/api/effort", {"level": level})[1]
    assert chosen["level"] == level and app.settings.data["effort"] == level
    assert client.get("/api/state")[1]["effort"]["level"] == level


from test_app import served  # noqa: E402,F401  (fixture)
