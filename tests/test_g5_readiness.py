"""G5 readiness: a model can drive an audited round through the real App and Loop.

R1: each audited phase offers its round's tools, and the person's controls are
in no model bundle. R2: a scripted Lead runs one full round using only the
tools it is offered on each step - no registry shortcut, no paid call.
"""
from __future__ import annotations

import json

import pytest

from resource_librarian import tools  # noqa: F401  (registers tools)
from resource_librarian.agent_runtime import BUNDLES, DEFAULT_PROFILES, select_bundle
from resource_librarian.app import App
from resource_librarian.evidence import EvidenceStore
from resource_librarian.keys import KeyStore
from resource_librarian.providers import Reply, Scripted, ToolCall
from resource_librarian.session import SessionStore

PERSON_ONLY = {"set_requirement", "accept_artifact", "reject_artifact", "request_evidence"}
ROUND = {"manage": {"audit_projection", "update_plan"}, "preflight": {"admit_contract"},
         "execute": {"stage_artifact"}, "audit": {"verify_grain", "audit_targets"},
         "reduce": {"reduce_round"}}
QUOTE = "rounds are bounded by an admitted contract"


# --- R1: the bundles ---------------------------------------------------------------

@pytest.mark.parametrize("phase", list(ROUND))
def test_each_audited_phase_offers_its_round_tools(phase):
    offered = {s.name for s in select_bundle("contribute", phase, profile=DEFAULT_PROFILES["lead"],
                                             purpose="audited")}
    assert ROUND[phase] <= offered and "advance" in offered


@pytest.mark.parametrize("tier", ["consult", "contribute", "curate"])
def test_the_persons_controls_are_in_no_model_bundle(tier):
    assert not PERSON_ONLY & {n for b in BUNDLES.values() for n in b.names}
    for phase in (*ROUND, "frame", "search", ""):
        offered = {s.name for s in select_bundle(tier, phase, profile=DEFAULT_PROFILES["lead"])}
        assert not PERSON_ONLY & offered, (tier, phase)


# --- R2: a scripted Lead drives one round ------------------------------------------

class RoundLead:
    """A scripted Lead. Each step it may call only a tool it was just offered;
    anything else is recorded as a violation instead of being called."""

    def __init__(self, evidence, opens=True, asks=False):
        self.evidence = evidence
        self.asks = asks                    # ask the person one question mid-round
        self.answers: list[str] = []
        self.opens = opens                  # the runner's person opens the session instead
        self.violations: list[tuple[str, list[str]]] = []
        self.offered: list[set[str]] = []
        self.staged_in = ""
        self.plan = None
        self.n = 0

    def _last_result(self, messages):
        for message in reversed(messages):
            if message.get("role") == "tool":
                try:
                    return json.loads(message.get("content") or "{}")
                except ValueError:
                    return {}
        return {}

    def _steps(self):
        if self.opens:
            yield "open_session", {"purpose": "audited", "question": "How are rounds bounded?"}
            yield None                                  # turn 1 ends; the person sets requirements
        yield "audit_projection", {}
        if self.asks:
            yield "ask_user", {"question": "Should the synthesis cover both requirements?"}
        yield "update_plan", {"fields": {"proposal": {
            "requirements": ["R1", "R2"], "step": "locate the quote and stage a synthesis"}}}
        yield "advance", {}
        yield "admit_contract", {
            "contract_id": "C1", "requirements": ["R1", "R2"], "write": [self.staged_in],
            "operations": ["read", "stage"],
            "verifiers": {"R1: quote present": "quote.located",
                          "R1: staged draft unchanged": "target.diff_clean"}}
        yield "advance", {}
        yield "stage_artifact", {"name": "synthesis",
                                 "text": "# Synthesis\n\nRounds are bounded by their contract.\n"}
        yield "advance", {}
        yield "verify_grain", {"requirement": "R1", "predicate": "quote present",
                               "params": {"evidence": self.evidence, "quote": QUOTE}}
        yield "verify_grain", {"requirement": "R1", "predicate": "staged draft unchanged"}
        yield "audit_targets", {}
        yield "advance", {}
        yield "reduce_round", {}
        yield None

    def __call__(self, system, messages, tools):
        names = {t.name for t in tools}
        self.offered.append(names)
        last = self._last_result(messages)
        if "answer" in last:
            self.answers.append(last["answer"])
        if "staged_in" in last:
            self.staged_in = last["staged_in"]
        if self.plan is None:
            self.plan = self._steps()
        step = next(self.plan, None)
        if step is None:
            return Reply(text="Done for now.")
        tool, args = step
        if tool not in names:
            self.violations.append((tool, sorted(names)))
            return Reply(text=f"{tool} was not offered.")
        self.n += 1
        return Reply(tool_calls=[ToolCall(f"c{self.n}", tool, args)])


@pytest.fixture
def evidence(vault):
    return EvidenceStore(vault).put("page", "https://example.org/harness", {
        "text": f"In this design {QUOTE}, and each is audited."}).id


def test_a_scripted_lead_drives_a_full_round_using_only_offered_tools(vault, evidence):
    lead = RoundLead(evidence)
    app = App(vault, keys=KeyStore(use_keyring=False), coordinate=True,
              provider_for=lambda choice: Scripted(lead))
    try:
        app.set_tiers([{"provider": "deepinfra", "model": "scripted-lead"}], override="test")
        app.set_mode("auto")
        loop = app._loop()
        loop.send("Open an audited session on how rounds are bounded.")
        sid = loop.ctx.session
        assert sid, "the Lead opened no session"
        app.person_call("set_requirement", {
            "requirement_id": "R1", "text": "The key quote is located.",
            "predicates": ["quote present", "staged draft unchanged"],
            "verifiers": {"quote present": {"verifier": "quote.located",
                                            "params": {"evidence": evidence}},
                          "staged draft unchanged": "target.diff_clean"}}, session=sid)
        app.person_call("set_requirement", {
            "requirement_id": "R2", "text": "A synthesis the person accepts.",
            "closure": "human_judgment"}, session=sid)
        turn = loop.send("Work the round.")
    finally:
        app.close_runtime()
    assert lead.violations == [], lead.violations
    assert turn.stopped == "", turn.stopped
    session = SessionStore(vault).load(sid)
    from resource_librarian import audit_events, research_grains
    summary = audit_events.summary(session.audit)
    assert summary["requirements"]["R1"]["status"] == "verified"
    assert summary["requirements"]["R2"]["status"] == "open"            # the person's to accept
    assert summary["contracts"]["C1"]["integrity"] == "clean"
    assert research_grains.grain_counts(session.audit) == {
        "grains": 3, "tier_a": 2, "human_accepted": 0, "other": 1}

