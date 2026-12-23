"""Boundary cases missing from the interrupted R6 review; no provider calls."""
from types import SimpleNamespace

import pytest

from resource_librarian import repair, role_requalify, work_qualification
from resource_librarian.registry import Context
from resource_librarian.work_ledger import WorkError
from test_role_requalify import assign_roles, make_ticket, attempt, reader, V4PRO, QWEN_ORACLE


@pytest.mark.parametrize("reason", ["WORK_BUDGET_EXHAUSTED", "WORK_PAID_CALLS_EXHAUSTED",
                                     "WORK_COMMISSION_REFUSED", "PERMISSION_DENIED"])
@pytest.mark.parametrize("pattern", ["timeout", "output_over_limit"])
def test_policy_stop_excludes_all_suitability_patterns(reason, pattern):
    fields = ({"status": "uncertain", "timed_out": True} if pattern == "timeout"
              else {"output_over_limit": True})
    ticket = make_ticket([attempt(1, "repair", **fields), attempt(2, "repair", **fields)])
    assert role_requalify.suitability_findings(ticket, reason, text_of=reader({})) == []


def test_an_oracle_cannot_review_its_own_replacement(vault):
    assign_roles(vault, repair=V4PRO, oracle=QWEN_ORACLE)
    calls = []
    verdict = repair._run_role_oracle_check(
        Context(tier="contribute", vault=vault),
        {"id": "fault", "class": "unsuitable_role_model", "scope": "role:oracle:" + QWEN_ORACLE,
         "evidence": {"findings": [{"pattern": "timeout", "attempt_ids": ["a", "b"]}]}},
        "pre", oracle_judge=lambda payload: calls.append(payload) or {"verdict": "pass"})
    assert verdict["status"] == "oracle_unavailable"
    assert not calls


def test_required_json_probe_refuses_an_explicitly_unsupported_record(vault, monkeypatch):
    from resource_librarian import reply_format
    monkeypatch.setattr(reply_format, "reply_format_for", lambda *a, **k: reply_format.ReplyFormat(True, "required", False))
    runtime = SimpleNamespace(binding_for=lambda provider: SimpleNamespace(
        expectation=SimpleNamespace(capability=lambda name: "false")))
    app = SimpleNamespace(vault=vault, invocation_runtime=runtime)
    with pytest.raises(WorkError, match="STRUCTURED_OUTPUT_UNAVAILABLE"):
        work_qualification.run_probe(app, "oracle", "test/model", 1, provider=object(), effort="")
