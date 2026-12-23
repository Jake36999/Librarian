"""Offered actions and stall detection explain themselves.

Every registered tool is either offered or has exactly one omission reason, in each state the
selector can be in; a failure that names a different id per call is one failure; independent
failures and alternating stalls are still told apart.
"""
from __future__ import annotations

import pytest

from resource_librarian import tools  # noqa: F401  (registers tools)
from resource_librarian.agent_runtime import bundle_selection
from resource_librarian.loop import (NO_PROGRESS_CYCLE, NO_PROGRESS_REPEATS, _failure_key,
                                     _no_progress, _no_progress_signature as sig)
from resource_librarian.registry import REGISTRY

REASONS = {"small_window_narrowed", "cap_clipped", "external_capped", "tier_disallowed",
           "projects_disabled", "phase_write_gated", "profile_disallowed", "not_in_phase_bundle"}

SCENARIOS = [
    dict(tier="contribute", phase="search", purpose="explore"),
    dict(tier="contribute", phase="judge", purpose="explore", context_limit=8_000),
    dict(tier="consult", phase="", purpose=""),
    dict(tier="contribute", phase="", purpose="", projects_on=False),
    dict(tier="consult", phase="map", purpose="explore", context_limit=4_000),
    dict(tier="curate", phase="synthesise", purpose="explore"),
    dict(tier="contribute", phase="find", purpose="apply", project="Demo", project_exists=True),
    dict(tier="contribute", phase="no-such-phase", purpose="explore"),
]


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: f"{s['tier']}-{s['phase'] or 'none'}")
def test_every_registered_tool_is_offered_or_has_exactly_one_reason(scenario):
    selection = bundle_selection(**scenario)
    offered = {spec.name for spec in selection.offered}
    omitted = [row["tool"] for row in selection.omitted]
    assert len(omitted) == len(set(omitted)), "an omission was explained twice"
    assert not offered & set(omitted), "a tool is both offered and omitted"
    assert set(REGISTRY.names()) <= offered | set(omitted), "a tool is neither offered nor explained"
    assert {row["reason"] for row in selection.omitted} <= REASONS


def test_the_tier_reason_is_not_given_to_a_tool_the_tier_may_call():
    selection = bundle_selection("contribute", "search", purpose="explore")
    allowed = {spec.name for spec in REGISTRY.for_tier("contribute")}
    for row in selection.omitted:
        if row["reason"] == "tier_disallowed":
            assert row["tool"] not in allowed, row


def test_a_failure_naming_a_different_id_each_time_is_one_failure():
    """Fix 41: the same refusal for four items of one batch, each wording its own id."""
    ids = ["3f9a1c07de42", "88a0be55c1d3", "0c77e2f4ab19", "d41e9906b7ac"]
    signatures = [sig("decide", {"refused": "NOT_DECIDABLE", "rule": "R-12",
                                 "detail": f"{i} is not a candidate of this brief (checked 3 of 9)"})
                  for i in ids]
    assert len({_failure_key(s) for s in signatures}) == 1
    assert _no_progress([_failure_key(s) for s in signatures])


def test_different_causes_stay_different_failures():
    a = sig("decide", {"refused": "NOT_DECIDABLE", "rule": "R-12", "detail": "not a candidate"})
    b = sig("decide", {"refused": "NOT_DECIDABLE", "rule": "R-13", "detail": "not a candidate"})
    c = sig("decide", {"refused": "BUDGET_SPENT", "rule": "R-12", "detail": "not a candidate"})
    d = sig("read_file", {"refused": "NOT_DECIDABLE", "rule": "R-12", "detail": "not a candidate"})
    assert len({_failure_key(x) for x in (a, b, c, d)}) == 4


def test_independent_failures_do_not_stop_a_turn_but_alternating_stalls_do():
    kinds = [sig("search", {"refused": f"CODE_{n}", "detail": "x"}) for n in range(NO_PROGRESS_REPEATS)]
    assert not _no_progress([_failure_key(k) for k in kinds])
    a, b = (_failure_key(sig("advance", {"refused": "PHASE_GATE", "detail": t})) for t in ("one", "two"))
    assert _no_progress([a, b] * (NO_PROGRESS_CYCLE // 2))
    assert not _no_progress([a, b] * (NO_PROGRESS_CYCLE // 2 - 1))


def test_the_diagnostic_text_still_carries_the_full_detail():
    s = sig("decide", {"refused": "NOT_DECIDABLE", "detail": "candidate 3f9a1c07de42 is unknown"})
    assert "3f9a1c07de42" in s.split("|")[1]
