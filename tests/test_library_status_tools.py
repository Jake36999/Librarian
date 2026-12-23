"""Test that library status tools are properly offered in all contexts without cap clipping."""

from resource_librarian.agent_runtime import (
    BUNDLES,
    BUNDLE_TAIL,
    FOLDER_INTAKE,
    MAX_BUNDLE_TOOLS,
    WORK_INTAKE,
    bundle_selection,
)
from resource_librarian.loop import narrowed


LIBRARY_STATUS_TOOLS = (
    "tickets",
    "agenda",
    "activity",
    "staging_list",
    "folder_overview",
    "run_list",
    "desk_show",
)


def test_library_status_tools_in_no_session_bundle():
    """All library status tools are offered in the no-session fast path at both consult and contribute tiers."""
    for tier in ("consult", "contribute"):
        bundle = bundle_selection(tier=tier, phase="", purpose="")
        offered = {spec.name for spec in bundle.offered}
        for tool in LIBRARY_STATUS_TOOLS:
            assert tool in offered, f"{tool} should be offered in no-session {tier} bundle"


def test_library_status_tools_in_all_phase_bundles():
    """All library status tools are offered in every active phase bundle."""
    for phase in ("frame", "map", "need", "search", "judge", "synthesise"):
        bundle = bundle_selection(tier="consult", phase=phase)
        offered = {spec.name for spec in bundle.offered}
        for tool in LIBRARY_STATUS_TOOLS:
            assert tool in offered, f"{tool} should be offered in {phase} bundle"


def test_no_bundle_truncation():
    """No bundle loses any tier-permitted declared or tail tool to MAX_BUNDLE_TOOLS."""
    test_contexts = [
        ("consult", "", ""),
        ("contribute", "", ""),
        ("consult", "frame", ""),
        ("contribute", "frame", "add_project"),
        ("contribute", "frame", "start_pursuit"),
        ("contribute", "map", "explore"),
        ("contribute", "need", "explore"),
        ("contribute", "search", "explore"),
        ("contribute", "judge", "explore"),
        ("contribute", "synthesise", "explore"),
    ]

    for tier, phase, purpose in test_contexts:
        bundle = bundle_selection(tier=tier, phase=phase, purpose=purpose)
        allowed_names = {s.name for s in narrowed(tier, phase, projects_on=True, working=False)}
        phase_id = phase.strip().lower().replace("_", "-")
        bundle_id = phase_id if phase_id in BUNDLES else "session" if not phase_id else "research"
        expected = list(BUNDLES.get(bundle_id, BUNDLES["session"]).names)
        if not phase_id:
            expected.extend(BUNDLES["read"].names)
            expected.extend(FOLDER_INTAKE)
            expected.extend(WORK_INTAKE)
        elif purpose in ("add_project", "start_pursuit"):
            expected.extend(FOLDER_INTAKE)
        expected.extend(BUNDLE_TAIL)
        expected_permitted = [n for n in dict.fromkeys(expected) if n in allowed_names]

        offered_names = [spec.name for spec in bundle.offered]
        assert len(expected_permitted) <= MAX_BUNDLE_TOOLS, (
            f"Bundle ({tier}, phase={phase!r}, purpose={purpose!r}) wants {len(expected_permitted)} "
            f"tools which exceeds MAX_BUNDLE_TOOLS={MAX_BUNDLE_TOOLS}"
        )
        missing = [n for n in expected_permitted if n not in offered_names]
        assert not missing, (
            f"Bundle ({tier}, phase={phase!r}, purpose={purpose!r}) clipped tools: {missing}"
        )


def test_session_required_error_message_updated():
    """SESSION_REQUIRED error guides agents toward vault-wide tools when no session is open."""
    from resource_librarian.registry import Refusal
    from resource_librarian.tools.sessions import _session

    class MockContext:
        session = None
        vault = None

    try:
        _session(MockContext())
        assert False, "Should have raised Refusal"
    except Refusal as exc:
        assert "tickets/agenda/staging_list/folder_overview" in str(exc)
        assert "no session needed" in str(exc)


def test_sprint_is_offered_to_no_session_lead_without_clipping():
    selection = bundle_selection(tier="contribute", phase="", purpose="")
    assert "run_sprint" in {spec.name for spec in selection.offered}
    assert not any(row["reason"] == "cap_clipped" for row in selection.omitted)


def test_project_evidence_verifier_is_offered_with_project_reading():
    idle = bundle_selection(tier="contribute", phase="", purpose="")
    assert "verify_project_evidence" in {spec.name for spec in idle.offered}
    suggest = bundle_selection(tier="contribute", phase="map", purpose="suggest")
    assert "verify_project_evidence" in {spec.name for spec in suggest.offered}


def test_project_component_comparison_is_offered_in_suggest_map():
    selection = bundle_selection(tier="contribute", phase="map", purpose="suggest")
    assert "compare_project_components" in {spec.name for spec in selection.offered}


def test_repository_comparison_offers_its_required_reads():
    selection = bundle_selection(tier="contribute", phase="map", purpose="suggest")
    names = {spec.name for spec in selection.offered}
    assert {"compare_repository_to_project", "extract_plan", "project_map"} <= names
