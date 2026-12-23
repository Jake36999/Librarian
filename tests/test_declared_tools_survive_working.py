"""F-01: a tool the phase declaration offers must still be offered while a session is working.

``narrowed(..., working=True)`` drops UPKEEP_TOOLS from the list a legacy, bundle-less surface shows.
The compact bundle path names its tools in ``standard/phases.yaml`` (a phase's ``tools``, the shared
``tail``) and in ``FOLDER_INTAKE``; those declarations are the authority, so they must not be stripped
by the working-session filter. The older tests only called ``bundle_selection(..., working=False)``,
which is not what ``Loop.tools()`` does in an open session.
"""
from __future__ import annotations

import pytest

import resource_librarian.app  # noqa: F401  (registers every tool)
from resource_librarian import phases
from resource_librarian.agent_runtime import (
    BUNDLES, BUNDLE_TAIL, FOLDER_INTAKE, MAX_BUNDLE_TOOLS, bundle_selection,
)
from resource_librarian.loop import UPKEEP_TOOLS, narrowed

DECLARATION = phases.DECLARATION
CASES = [(purpose, phase) for purpose, phase_ids in DECLARATION.purposes.items() for phase in phase_ids]


def _expected(tier: str, phase: str, purpose: str) -> list[str]:
    """Declared names for this surface that the tier and project settings permit at all."""
    permitted = {s.name for s in narrowed(tier, phase, projects_on=True, working=False)}
    phase_id = phase.strip().lower().replace("_", "-")
    bundle_id = phase_id if phase_id in BUNDLES else "session" if not phase_id else "research"
    names = list(BUNDLES.get(bundle_id, BUNDLES["session"]).names)
    if purpose in ("add_project", "start_pursuit"):
        names.extend(FOLDER_INTAKE)
    # An audited round keeps the working-session filter on the shared tail (G5 byte-identical rounds).
    names.extend(n for n in BUNDLE_TAIL if not (purpose == "audited" and n in UPKEEP_TOOLS))
    return [n for n in dict.fromkeys(names) if n in permitted]


@pytest.mark.parametrize("tier", ["consult", "contribute"])
@pytest.mark.parametrize("purpose,phase", CASES)
def test_declared_tools_survive_a_working_session(tier: str, purpose: str, phase: str) -> None:
    working = {s.name for s in bundle_selection(
        tier, phase, working=True, purpose=purpose).offered}
    idle = {s.name for s in bundle_selection(
        tier, phase, working=False, purpose=purpose).offered}
    expected = _expected(tier, phase, purpose)
    missing = [n for n in expected if n not in working]
    assert not missing, f"{purpose}/{phase} ({tier}) loses declared tools while working: {missing}"
    if purpose != "audited":      # audited rounds trim the tail's upkeep tools while working, on purpose
        assert idle <= working, f"{purpose}/{phase}: working offers less than idle: {sorted(idle - working)}"


def test_the_upkeep_filter_still_applies_to_an_undeclared_tool() -> None:
    """UPKEEP_TOOLS keeps its meaning for the bundle-less list: nothing declared is hidden, but an
    upkeep tool no phase names is not added to a working session's surface."""
    declared = set(BUNDLE_TAIL) | set(FOLDER_INTAKE)
    for bundle in BUNDLES.values():
        declared |= set(bundle.names)
    undeclared = sorted(UPKEEP_TOOLS - declared)
    assert undeclared, "every upkeep tool is declared somewhere; the filter has nothing left to do"
    for phase in ("frame", "judge", "synthesise"):
        offered = {s.name for s in bundle_selection("contribute", phase, working=True, purpose="explore").offered}
        assert not (offered & set(undeclared)), (phase, sorted(offered & set(undeclared)))


def test_a_declared_surface_fits_the_cap() -> None:
    for purpose, phase in CASES:
        for tier in ("consult", "contribute"):
            assert len(_expected(tier, phase, purpose)) <= MAX_BUNDLE_TOOLS, (purpose, phase, tier)
