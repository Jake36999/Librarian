"""Unified Core/plugin compatibility handshake and library-mode gating (`AM-03`).

Core defines the versioned protocol contract, semver range evaluation, and five
standard degraded states shared by library-scoped sidecars (e.g. Geo-Grapher) and
global library-mode expansion packs without embedding expansion-specific features
inside normal libraries.
"""
from __future__ import annotations

import json
import re
from typing import Any

from . import __version__
from .coordination import atomic_write_text
from .hosts import _semver
from .vault import Vault, now_iso

PLUGIN_CONTRACT_VERSION = "1"
DEGRADED_STATES = ("healthy", "absent", "unavailable", "incompatible", "interrupted")
PLUGIN_KINDS = ("sidecar", "library_mode")
CAPABILITIES = (
    "geo_sidecar",
    "library_grants",
    "check_quote",
    "media_routing",
    "library_mode_hooks",
)
_LIBRARY_TYPE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def core_contract() -> dict[str, Any]:
    """Return the Core's advertised plugin compatibility contract."""
    from .app import PROTOCOL_VERSION

    return {
        "contract_version": PLUGIN_CONTRACT_VERSION,
        "core_version": __version__,
        "protocol_version": PROTOCOL_VERSION,
        "supported_plugin_kinds": list(PLUGIN_KINDS),
        "degraded_states": list(DEGRADED_STATES),
        "capabilities": list(CAPABILITIES),
    }


def version_matches_range(version: str, spec: str) -> bool:
    """Evaluate comma-separated comparison clauses (including ``!=``) against ``version``."""
    parsed = _semver(str(version or ""))
    if parsed is None or not isinstance(spec, str) or not spec.strip():
        return False
    for clause in spec.split(","):
        match = re.fullmatch(
            r"\s*(>=|<=|!=|==|=|>|<)?\s*(v?\d+(?:\.\d+){0,2}(?:[-+].*)?)\s*",
            clause,
        )
        if match is None:
            return False
        operator, wanted_text = match.groups()
        wanted = _semver(wanted_text)
        if wanted is None:
            return False
        op = operator or "="
        matched = {
            "=": parsed == wanted,
            "==": parsed == wanted,
            "!=": parsed != wanted,
            ">": parsed > wanted,
            ">=": parsed >= wanted,
            "<": parsed < wanted,
            "<=": parsed <= wanted,
        }[op]
        if not matched:
            return False
    return True


def library_mode(vault: Vault) -> dict[str, str]:
    """Return this vault's explicit ``library_type`` and optional ``skin``."""
    path = vault.librarian / "library-mode.json"
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        if isinstance(raw, dict):
            lib_type = str(raw.get("library_type") or "standard").strip().lower()
            skin = str(raw.get("skin") or "").strip().lower()
            if _LIBRARY_TYPE_RE.fullmatch(lib_type):
                return {"library_type": lib_type, "skin": skin}
    configured = str(vault.setting("library", "type") or "standard").strip().lower()
    if not _LIBRARY_TYPE_RE.fullmatch(configured):
        configured = "standard"
    skin = str(vault.setting("library", "skin") or "").strip().lower()
    return {"library_type": configured, "skin": skin}


def set_library_mode(vault: Vault, library_type: str, skin: str = "") -> dict[str, Any]:
    """Persist this library's ``library_type`` (e.g. ``standard`` or an expansion mode)."""
    normalized = str(library_type or "").strip().lower()
    if not _LIBRARY_TYPE_RE.fullmatch(normalized):
        raise ValueError("library_type must match ^[a-z0-9][a-z0-9_-]{0,31}$")
    clean_skin = str(skin or "").strip().lower()
    if clean_skin and not _LIBRARY_TYPE_RE.fullmatch(clean_skin):
        raise ValueError("skin must match ^[a-z0-9][a-z0-9_-]{0,31}$")
    record = {
        "schema_version": 1,
        "library_type": normalized,
        "skin": clean_skin,
        "updated_at": now_iso(),
    }
    atomic_write_text(
        vault.librarian / "library-mode.json",
        json.dumps(record, indent=2, sort_keys=True),
    )
    return {"library_type": normalized, "skin": clean_skin}


def evaluate_handshake(
    manifest: dict[str, Any],
    *,
    library_type: str = "standard",
    installed: bool = True,
    reachable: bool = True,
    interrupted: bool = False,
) -> dict[str, Any]:
    """Evaluate a plugin manifest against Core's contract and active library mode."""
    if not isinstance(manifest, dict):
        raise ValueError("manifest must be a JSON object")
    plugin_id = str(manifest.get("plugin_id") or "").strip()
    plugin_version = str(manifest.get("plugin_version") or "").strip()
    kind = str(manifest.get("kind") or "").strip()
    contract_version = str(manifest.get("contract_version") or "").strip()
    core_range = str(manifest.get("core_version_range") or "").strip()
    lib_types = [str(item).strip().lower() for item in (manifest.get("library_types") or []) if str(item).strip()]
    active_type = str(library_type or "standard").strip().lower() or "standard"

    base = {
        "plugin_id": plugin_id,
        "plugin_version": plugin_version,
        "kind": kind,
        "core_version": __version__,
        "contract_version": contract_version,
    }

    def result(ok: bool, state: str, active: bool, reason: str) -> dict[str, Any]:
        return {**base, "ok": ok, "state": state, "active_for_library": active, "reason": reason}

    if not installed:
        return result(False, "absent", False, "Plugin is not installed or enabled for this Core.")
    if (
        not plugin_id
        or kind not in PLUGIN_KINDS
        or contract_version != PLUGIN_CONTRACT_VERSION
        or not version_matches_range(__version__, core_range)
    ):
        return result(
            False,
            "incompatible",
            False,
            f"Incompatible plugin contract/range (need contract {PLUGIN_CONTRACT_VERSION!r}, "
            f"core range {core_range!r} against {__version__}).",
        )
    if interrupted:
        return result(False, "interrupted", False, "Plugin process exited or was interrupted.")
    if not reachable:
        return result(False, "unavailable", False, "Plugin endpoint is currently unavailable.")

    if kind == "library_mode":
        # Expansion packs never alter standard libraries.
        active = active_type != "standard" and active_type in lib_types
    else:
        active = True if not lib_types else active_type in lib_types
    return result(True, "healthy", active, "Plugin contract compatible.")


def normalize_geo_status(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Map raw ``GeoService.status()`` output onto the unified ``DEGRADED_STATES`` taxonomy."""
    raw = dict(raw or {})
    raw_state = str(raw.get("state") or "stopped").strip().lower()
    code = str(raw.get("code") or "").strip()
    error = str(raw.get("error") or "").strip()
    upper = (code + " " + error).upper()

    contract = raw.get("contract") if isinstance(raw.get("contract"), dict) else None
    if raw_state == "running" and contract is not None and contract.get("state") == "incompatible":
        unified = "incompatible"          # observed by the Core's probe (contract 5)
    elif raw_state == "running":
        unified = "healthy"
    elif raw_state == "disabled" or (raw_state == "stopped" and raw.get("configured") is False):
        unified = "absent"
    elif "GEOGRAPHER_INCOMPATIBLE" in upper or "GEOGRAPHER_TOO_OLD" in upper:
        unified = "incompatible"
    elif "GEOGRAPHER_EXITED" in upper:
        unified = "interrupted"
    else:
        unified = "unavailable"

    return {
        "plugin_id": "geo-grapher",
        "kind": "sidecar",
        "state": unified,
        "raw_state": raw_state,
        "code": code,
        "error": error,
        "open_url": raw.get("open_url") or "",
        # What the Core's own probe found: plugin version, contract state, capabilities.
        "plugin_version": str((contract or {}).get("plugin_version") or ""),
        "contract_state": str((contract or {}).get("state") or ("unprobed" if raw_state != "running"
                                                                 else "unverified")),
        "contract_reason": str((contract or {}).get("reason") or ""),
        "capabilities": list((contract or {}).get("capabilities") or []),
    }
