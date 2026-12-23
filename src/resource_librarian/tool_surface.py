"""Transport-neutral tool descriptors shared by the Core and MCP adapter.

Keep this module free of the optional MCP dependency: a Core can describe its
tools even when the adapter runs from a separate MCP-enabled installation.
"""
from .registry import ToolSpec


GROUPS = {"core": "read", "library": "search", "sessions": "session", "staging": "write",
          "intake": "intake", "scout": "intake", "workflows": "workflows", "vault": "write",
          "work": "work"}


def group(spec: ToolSpec) -> str:
    return GROUPS.get(spec.fn.__module__.rsplit(".", 1)[-1], "read")


def descriptor(spec: ToolSpec) -> dict:
    return {"name": spec.name, "description": spec.description(),
            "inputSchema": spec.json_schema(), "annotations": spec.annotations(),
            "_meta": {"librarian/group": group(spec), "librarian/tier": spec.tier,
                      "librarian/effect": spec.effect}}
