import inspect
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from resource_librarian import clerk
from resource_librarian.evidence import FRAMING_KEYS

README = ("osquery exposes the operating system as a relational database. You write SQL "
          "queries against tables such as processes and listening_ports. It runs as a "
          "daemon on Linux, macOS and Windows.")


def test_no_constructor_can_accept_framing():
    """M4 acceptance: no clerk task payload can contain a project, brief or session."""
    forbidden = FRAMING_KEYS - {"need", "disqualifiers", "topic"} | {"project", "brief",
                                                                      "session", "context"}
    for name, build in clerk.CONSTRUCTORS.items():
        params = set(inspect.signature(build).parameters)
        assert not params & forbidden, (name, params & forbidden)
    framed_allowed = {"screen": {"need", "disqualifiers"}, "fit": {"need", "disqualifiers"},
                      "relevance": {"topic"}, "queries": {"need"}}
    for name, build in clerk.CONSTRUCTORS.items():
        params = set(inspect.signature(build).parameters)
        assert params & {"need", "disqualifiers", "topic"} <= framed_allowed.get(name, set())


def test_payload_is_exactly_the_task():
    task = clerk.mechanics(README)
    payload = task.payload()
    assert set(payload) == clerk.PAYLOAD_KEYS
    assert README in payload["user"]
    text = json.dumps(payload).lower()
    for framing in ("catalogue", "library", "session", "brief", "vault", "our", "we"):
        assert not re.search(rf"\b{framing}\b", text), framing


def scripted(reply):
    return clerk.Scripted(lambda payload: reply)


def test_bullets_are_grounded_and_ungrounded_dropped():
    result = clerk.run_one(clerk.mechanics(README), scripted({"bullets": [
        "Exposes the operating system as relational tables queried with SQL",
        "Uses a quantum annealer to accelerate blockchain consensus"]}))
    assert result.ok and len(result.value["bullets"]) == 1
    assert "quantum" in result.dropped[0]


def test_screen_reject_without_real_quote_becomes_unclear():
    task = clerk.screen(README, "host inventory", ["requires a GPU"])
    result = clerk.run_one(task, scripted({"verdict": "reject", "reason": "needs GPU",
                                           "contradicts": ["requires an NVIDIA GPU"]}))
    assert result.value["verdict"] == "unclear"
    real = clerk.run_one(task, scripted({"verdict": "reject", "reason": "Windows",
                                         "contradicts": ["runs as a daemon on Linux"]}))
    assert real.value["verdict"] == "reject"


def test_fit_with_unverifiable_quote_becomes_uncertain():
    task = clerk.fit(README, "query host state", [])
    result = clerk.run_one(task, scripted({"recommendation": "fits", "reason": "r",
                                           "evidence_quote": "a query engine for hosts"}))
    assert result.value["recommendation"] == "uncertain"


def test_not_confident_is_dropped():
    result = clerk.run_one(clerk.axis("maturity", ["Active", "Abandoned"], README),
                           scripted({"value": "Active", "confident": False}))
    assert result.status == "not_confident"


def test_repair_then_refuse():
    replies = iter(['{"bullets": "not a list"}', '{"bullets": ["runs as a daemon"]}'])
    result = clerk.run_one(clerk.uses(README), clerk.Scripted(lambda p: next(replies)))
    assert result.ok and result.attempts == 2
    bad = clerk.run_one(clerk.uses(README), scripted("I think it is a database tool"))
    assert bad.status == "refused" and "no JSON" in bad.problems


def test_terms_must_appear_in_their_sentence():
    result = clerk.run_one(clerk.terms(README), scripted({"terms": [
        {"term": "relational database", "sentence": "osquery exposes the operating system "
                                                    "as a relational database."},
        {"term": "eBPF", "sentence": "It uses eBPF probes."}]}))
    assert [t["term"] for t in result.value["terms"]] == ["relational database"]


def test_no_endpoint_queues_and_never_falls_back(tmp_path):
    results = clerk.run([clerk.uses(README)], None, tmp_path / "q")
    assert results[0].status == "queued" and len(list((tmp_path / "q").iterdir())) == 1
    queued = json.loads(next((tmp_path / "q").iterdir()).read_text())
    assert set(queued) == clerk.PAYLOAD_KEYS


def test_concurrency_preserves_order():
    endpoint = clerk.Scripted(lambda p: {"bullets": []}, concurrency=4)
    tasks = [clerk.uses(f"text {i}") for i in range(10)]
    results = clerk.run(tasks, endpoint)
    assert [r.task_id for r in results] == [t.id for t in tasks]


def test_terminal_clerk_propagates_post_effect_settlement_uncertainty(vault, monkeypatch):
    """A paid Clerk result with uncertain settlement must not become an ordinary Result error."""
    import json

    from resource_librarian import providers, usage_log
    from resource_librarian.model_invocation import InvocationRuntime

    class Response:
        headers = {}

        def read(self):
            return json.dumps({
                "model": "m",
                "choices": [{"message": {"role": "assistant", "content":
                                            '{"bullets":["verified answer"]}'},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
            }).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    terminal_calls = []

    def terminal(request, timeout):
        terminal_calls.append((request, timeout))
        return Response()

    monkeypatch.setattr(providers.urllib.request, "urlopen", terminal)
    vault.set_setting("budget", "ceiling_usd", 1.0)
    endpoint = clerk.OpenAICompatible("http://127.0.0.1:9/v1", model="m")
    endpoint.invocation_runtime = InvocationRuntime(
        budget_vault=vault, cost_estimator=lambda *_args: 0.02)
    append = usage_log._append_reservation_unlocked

    def append_then_lose_confirmation(owner, entry):
        append(owner, entry)
        if entry.get("type") == "settle":
            raise usage_log.ReservationDurabilityUncertain(entry["id"], "settle")

    monkeypatch.setattr(usage_log, "_append_reservation_unlocked", append_then_lose_confirmation)

    with pytest.raises(usage_log.ReservationDurabilityUncertain) as uncertain:
        clerk.run([clerk.uses("The answer must be checked.")], endpoint)

    rows = usage_log._read_reservation_entries(vault)
    assert len(terminal_calls) == 1
    assert [row["type"] for row in rows] == ["reserve", "dispatch", "settle", "dispatch_finished"]
    assert {row["id"] for row in rows} == {uncertain.value.reservation_id}
    assert usage_log.budget_details(vault)["unknown_liability_usd"] == pytest.approx(0.02)


class _Fake(BaseHTTPRequestHandler):
    seen: list = []

    def do_POST(self):                                      # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        _Fake.seen.append({"auth": self.headers.get("Authorization"), "body": body})
        if "response_format" in body:
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b'{"error": "response_format json_schema is not supported"}')
            return
        reply = {"model": body["model"], "choices": [{"message": {
            "content": json.dumps({"bullets": ["runs as a daemon on Linux"]})}}]}
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(reply).encode())

    def log_message(self, *args):
        pass


@pytest.fixture
def fake_server():
    server = HTTPServer(("127.0.0.1", 0), _Fake)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    _Fake.seen = []
    yield f"http://127.0.0.1:{server.server_address[1]}/v1"
    server.shutdown()


def test_openai_compatible_endpoint(fake_server, monkeypatch, vault):
    from resource_librarian import usage_log
    from resource_librarian.model_invocation import InvocationRuntime

    monkeypatch.setenv("TEST_KEY", "secret")
    vault.set_setting("budget", "ceiling_usd", 1.0)
    priced = []

    def estimate(plan, payload):
        priced.append((plan.model_id, payload.max_tokens))
        return 0.002

    endpoint = clerk.from_config({"provider": "custom", "base_url": fake_server,
                                  "key_env": "TEST_KEY", "model": "m1", "model_uses": "m2",
                                  "min_tokens": 1800})
    clerk.bind_invocation_runtime(endpoint, InvocationRuntime(budget_vault=vault, cost_estimator=estimate))
    result = clerk.run_one(clerk.uses(README), endpoint)
    assert result.ok and result.model == "m2"
    first, second = _Fake.seen
    assert first["auth"] == "Bearer secret" and first["body"]["max_tokens"] == 1800
    assert "response_format" in first["body"] and "response_format" not in second["body"]
    assert priced == [(request["body"]["model"], request["body"]["max_tokens"]) for request in (first, second)]
    entries = usage_log._read_reservation_entries(vault)
    assert [row["type"] for row in entries] == [
        "reserve", "dispatch", "settle", "dispatch_finished"] * 2
    rejected, accepted = entries[:4], entries[4:]
    assert len({row["id"] for row in rejected}) == len({row["id"] for row in accepted}) == 1
    assert rejected[0]["id"] != accepted[0]["id"]
    assert rejected[2]["outcome"] == "unknown"
    assert accepted[2]["outcome"] == "charged"
    assert rejected[2]["liability_usd"] == accepted[2]["liability_usd"] == 0.002


def test_known_schema_rejection_skips_speculative_strict_attempt(fake_server, monkeypatch):
    """A negative model contract must save both a failed request and a retry."""
    monkeypatch.setenv("TEST_KEY", "secret")
    endpoint = clerk.from_config({
        "provider": "deepinfra", "base_url": fake_server, "key_env": "TEST_KEY",
        "model": "ByteDance/Seed-2.0-code",
    })
    result = clerk.run_one(clerk.uses(README), endpoint)
    assert result.ok
    assert len(_Fake.seen) == 1
    assert "response_format" not in _Fake.seen[0]["body"]


def test_missing_key_queues(fake_server, monkeypatch, tmp_path):
    monkeypatch.delenv("TEST_KEY", raising=False)
    endpoint = clerk.from_config({"provider": "custom", "base_url": fake_server,
                                  "key_env": "TEST_KEY", "model": "m"})
    result = clerk.run([clerk.uses(README)], endpoint, tmp_path / "q")[0]
    assert result.status == "queued" and "TEST_KEY" in result.problems


def test_unreachable_endpoint_queues(tmp_path):
    endpoint = clerk.OpenAICompatible("http://127.0.0.1:9/v1", "m", timeout=2)
    assert clerk.run([clerk.uses(README)], endpoint, tmp_path)[0].status == "queued"


@pytest.mark.parametrize("concurrency", [1, 3])
def test_unavailable_task_preserves_successful_siblings(tmp_path, concurrency):
    tasks = [clerk.uses(README + str(i)) for i in range(3)]
    def respond(payload):
        if payload["user"] == tasks[1].payload()["user"]:
            raise clerk.ClerkUnavailable("temporary failure")
        return {"bullets": []}
    results = clerk.run(tasks, clerk.Scripted(respond, concurrency=concurrency), tmp_path)
    assert [r.status for r in results] == ["ok", "queued", "ok"]
    assert len(list(tmp_path.glob("*.json"))) == 1


def test_long_term_sentence_becomes_bounded_verbatim_excerpt():
    sentence = "Earlier material " * 30 + "waveguide dispersion determines phase matching " + "later material " * 30
    result = clerk.run_one(clerk.terms(sentence), clerk.Scripted(lambda p: {
        "terms": [{"term": "waveguide dispersion", "sentence": sentence}]}))
    assert result.ok
    excerpt = result.value["terms"][0]["sentence"]
    assert len(excerpt) <= 300
    assert excerpt in sentence and "waveguide dispersion" in excerpt
    assert result.dropped


def test_invalid_json_latex_escape_is_recovered_without_changing_text():
    source = r"The operator $\hat{a}$ annihilates a photon."
    raw = '{"bullets": ["' + source + '"]}'
    result = clerk.run_one(clerk.points(source), clerk.Scripted(lambda p: raw))
    assert result.ok
    assert result.value["bullets"] == [source]
    assert result.attempts == 1
    assert any("escape" in x for x in result.dropped)


def test_json_backslash_repair_preserves_already_valid_escapes():
    raw = json.dumps({"text": r"$\omega$ and \hat{a}", "quoted": '"text"', "line": "first\nsecond"})
    assert clerk._escape_invalid_json_backslashes(raw) == raw


def test_oversized_bullet_does_not_discard_valid_siblings():
    short = "The pump controls the signal."
    long = "The waveguide supports " + "multiple spatial modes " * 15 + "."
    result = clerk.run_one(clerk.points(short + " " + long),
        clerk.Scripted(lambda p: {"bullets": [short, long]}))
    assert result.ok
    # Pilot review 2026-11-16: kept, cut with a marker, never dropped whole; full text in the reductions.
    kept = result.value["bullets"]
    assert kept[0] == short and kept[1].endswith("…") and len(kept[1]) <= clerk.READING_CHARS
    assert long.startswith(kept[1][:-1].rstrip())
    assert any(long in warning and "kept truncated" in warning for warning in result.dropped)


def test_reading_kinds_ask_for_equations_and_values_verbatim():
    for name in ("points", "limits"):
        prompt = clerk.KINDS[name].schema and clerk._system_prompt(clerk.KINDS[name])
        assert "equations, symbols, numbers and units exactly" in prompt
    assert "equations" not in clerk._system_prompt(clerk.KINDS["claims"])


def test_full_bounded_term_list_fits_its_task_output_allocation():
    entries = [{"term": f"Term{i}", "sentence": f"Term{i} appears in this exact source sentence " + "with supporting context " * 8 + "."} for i in range(12)]
    source = " ".join(e["sentence"] for e in entries)
    raw = json.dumps({"terms": entries})
    # This fixture transport models a token-limited completion at three characters/token.
    endpoint = clerk.Scripted(lambda p: raw[:p["max_tokens"] * 3])
    result = clerk.run_one(clerk.terms(source), endpoint)
    assert result.ok, result.problems
    assert len(result.value["terms"]) == 12
    assert result.attempts == 1


# -- 2026-11-16: an over-long field refused a whole chunk's answer, and the source stayed
# partial ("waiting for the clerk model") on every retry.

def test_an_over_long_term_drops_that_entry_not_the_answer():
    long_term = "a very long phrase " * 5
    text = f"The coupler shows {long_term.strip()} here. Phase matching holds in the waveguide."
    result = clerk.run_one(clerk.terms(text), clerk.Scripted(lambda p: {"terms": [
        {"term": long_term.strip(), "sentence": f"The coupler shows {long_term.strip()} here."},
        {"term": "Phase matching", "sentence": "Phase matching holds in the waveguide."}]}))
    assert result.ok
    assert [t["term"] for t in result.value["terms"]] == ["Phase matching"]
    assert any("entry dropped" in d and "term" in d for d in result.dropped)


def test_an_over_long_quote_is_cut_to_a_verbatim_excerpt_that_passes_the_quote_check():
    quote = ("We treat the field as a medium whose response depends on its own history, " * 6).strip()
    explanation = "Reads the system historically. " * 20
    result = clerk.run_one(clerk.lens_perspective(quote), clerk.Scripted(lambda p: {
        "has_perspective": True, "name": "history-dependent medium",
        "explanation": explanation, "source_quote": quote}))
    assert result.ok, result.problems
    kept = result.value["source_quote"]
    assert len(kept) <= 300 and kept in quote and not kept.endswith("…")       # still verbatim
    assert len(result.value["explanation"]) <= 400 and result.value["explanation"].endswith("…")
    assert any("verbatim excerpt" in d for d in result.dropped)


def test_a_task_answered_by_the_model_leaves_no_queued_copy(tmp_path):
    """ACCEPT-02, 2026-11-19: a task queued while no model could take it stayed queued after
    the configured model answered it directly (147 such files); only queue answers removed it."""
    task = clerk.uses(README)
    queued = clerk.run([task], None, tmp_path)[0]
    assert queued.status == "queued" and list(tmp_path.glob("*.json"))
    clerk.run([task], clerk.Scripted(lambda p: {"bullets": []}), tmp_path)
    assert not list(tmp_path.glob("*.json"))


def test_bottom_line_keeps_source_anchored_paraphrase_for_review():
    evidence = "A local scheduler queues pending deliveries during connection failures."
    proposed = {"bottom_line": "An offline dispatcher holds messages until access returns.",
                "what_it_solves": "Prevents lost messages when a link drops.", "confident": True}
    task = clerk.bottom_line(evidence)
    anchored = clerk.run_one(task, scripted({**proposed, "bottom_line_quote": evidence,
                                             "what_it_solves_quote": evidence}))
    assert anchored.status == "needs_review"
    assert anchored.value["bottom_line"] == proposed["bottom_line"]
    assert anchored.value["what_it_solves_quote"] == evidence

    unsupported = clerk.run_one(task, scripted({**proposed, "bottom_line_quote": "A made up quote."}))
    assert unsupported.status == "not_confident"
    assert unsupported.value["bottom_line"] == ""
    assert unsupported.value["bottom_line_quote"] == ""


def test_reduced_bottom_line_cannot_be_accepted_as_an_already_verified_draft():
    sentence = "A local scheduler queues pending deliveries during connection failures."
    result = clerk.run_one(clerk.bottom_line(sentence), scripted({
        "bottom_line": (sentence + " ") * 5, "what_it_solves": sentence, "confident": True}))
    assert result.status == "needs_review"
    assert 0 < len(result.value["bottom_line"]) <= 220
    assert result.dropped
