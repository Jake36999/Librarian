"""Importing this package registers every tool with the registry.

Each tool module is imported on its own (REX-12): one module that
fails to import no longer takes down the CLI, the app or MCP with it. The failure is kept in
``IMPORT_ERRORS`` and reported by ``librarian identity``, the CLI's stderr and ``/api/meta``;
the tests require it to be empty.
"""
from __future__ import annotations

import importlib
import logging

_MODULES = (
    "authoring", "batch", "browse", "canvas", "capabilities", "communities", "core", "delegate",
    "desk", "extract", "intake", "lenses", "library", "macros", "model_catalog",
    "model_expectations", "pdf", "ranking", "results", "sandbox", "scout", "sessions", "staging",
    "taxonomy", "upkeep", "v1_migration", "vault", "web", "work_search", "workbench", "workflows",
    "audited",          # HARNESS-06 research rounds
    "plan_dispatch",
    "pace",             # the lead's own effort, up to the person's
    "resolve",          # argument resolvers, R2
    "source_reading",   # bounded original/conversion page reads
    "folders",          # folder review on every surface, M1a
    "envelope",         # the permission envelope, asked once, M2
    "tickets",          # tickets for failures and misalignments, M3
    "work",             # durable development and research assignments
    "repair",           # supervised ticket repair loop, M6 / Track D
    "roles",            # remedy R6: re-qualify and swap a role's model
    "source_review",    # source uncertainty, separate from provenance
    "source_label",     # a person changes an authorship label, Track G4
)

IMPORT_ERRORS: dict[str, str] = {}

for _name in _MODULES:
    try:
        importlib.import_module(f"{__name__}.{_name}")
    except Exception as _exc:                                   # noqa: BLE001
        IMPORT_ERRORS[_name] = f"{type(_exc).__name__}: {str(_exc)[:200]}"
        logging.getLogger(__name__).error("tool module %s failed to import: %s",
                                          _name, IMPORT_ERRORS[_name])
