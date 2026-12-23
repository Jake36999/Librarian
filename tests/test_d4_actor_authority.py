"""Real owner approval must not be inferred from an agent-attributed person surface."""
import pytest
from resource_librarian import repair
from resource_librarian.registry import Context
from resource_librarian.tickets import TicketStore
from test_repair_loop import _assign_roles, _seed_linked_source, _tier_a_oracle

@pytest.mark.parametrize("operation", ["repair", "install"])
def test_agent_attribution_cannot_self_approve_owner_only_repair(vault, operation):
    _assign_roles(vault)
    ctx = Context(tier="curate", vault=vault,
                  extras={"caller_kind": "person", "actor": {"kind": "agent", "name": "overseer"}})
    if operation == "install":
        from importlib.resources import files
        yaml = (files("resource_librarian") / "standard/workflows/reindex-note.yaml").read_text()
        yaml = yaml.replace("workflow: reindex-note", "workflow: agent-proposed-reindex")
        out = repair.install_remedy_workflow(ctx, yaml)
        assert out["accepted"] is False, out
        assert out["status"] == "awaiting_owner_approval", out
    else:
        path = _seed_linked_source(vault, name="Agent Cannot Approve")
        before = path.read_bytes()
        ticket = TicketStore(vault).ensure("mapped_shortfall", "findability:Agent Cannot Approve",
                                           evidence={"note": "Agent Cannot Approve"})
        out = repair.run_ticket_repair(ctx, ticket["id"], oracle_judge=_tier_a_oracle)
        assert out["status"] == "awaiting_owner_approval", out
        assert TicketStore(vault).get(ticket["id"])["status"] == "open"
        assert path.read_bytes() == before
