"""The core's local API: what the interface talks to, in the website and in the
Obsidian view alike.

`resource-librarian app` serves the interface and a JSON API on loopback. One
process holds everything the interface must not: the keys, the permission
broker, the agent loop and the vault. The interface holds none of it and asks.

**The boundary.** V1's chat found that the `Host` check stops DNS rebinding
but not a page on another site posting to `127.0.0.1` from the person's own
browser. So every `/api/` request needs:
- a loopback `Host`;
- the per-process page token (header `X-Librarian-Token`, or `?token=` for the
  event stream, which a browser cannot give headers), which only a same-origin
  page (it is in the served page) or the host that started the core (it
  passed it in) can know;
- for a write, an `Origin`, when the browser sends one, that is this server
  or an allowed host (`app://obsidian.md`).

**Who is calling.** The interface's own buttons are the person: they call
tools at `curate` through the registry (`/api/tool/<name>`), since a click is
the person's decision. The chat's model runs at `contribute` through the loop,
and every action it takes is decided by the broker in the current mode. Queued
actions are pipelines the person starts; their steps go through the broker too.

**Events.** One stream (`/api/events`, server-sent events): the loop's steps,
permission requests and decisions, mode changes, action progress. Each has a
sequence number, so a page that reconnects misses nothing recent.
"""
from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import re
import secrets
import threading
import types
import time
from collections import deque
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import parse_qs, urlparse, quote
import os

from . import ADAPTER_PROTOCOL_RANGE, PROTOCOL_VERSION, __version__, batch, doctor, notes, workflows
from . import tools  # noqa: F401  (registers the tools)
from .agent_runtime import (ProfileCapacityError, ProfileRunGate, ProfiledEndpoint,
                            route_permitted)
from .broker import ANSWERS, MODES, Broker
from .checkpoints import CheckpointStore
from . import connection
from .coordination import (DocumentLeases, LeaseHeldError, StaleLeaseError,
                           VaultCoordinator, VaultWatcher, VaultWriter, atomic_write_bytes, atomic_write_text,
                           fingerprint)
from .hosts import (EVALUATION_LEVELS, RELEASE_PROMPT_CONTRACT_VERSION,
                    RELEASE_TOOL_CONTRACT_VERSION, L1_PROBE_CONTRACT_VERSION,
                    EvaluationJobStore, Host, HostFullRecordError, HostLimiter, HostRegistry,
                    LimitedProvider, QualificationStore, endpoint_fingerprint, fingerprints,
                    release_lead_for_route, release_leads, validate_l1_probe,
                    validate_l1_continuation, continuation_messages)
from .index import IndexService
from .file_access import read_text
from .keys import KeyStore, config_dir
from .loop import LENGTHS, STANCES, Loop, ProviderEndpoint
from .model_invocation import (InvocationPayload, InvocationRuntime,
                               InvocationScope, ModelIdentityMismatchError,
                               TaskContract)
from .providers import DASHBOARDS, PRESETS, Provider, ProviderError, ToolDef, from_settings
from .registry import REGISTRY, TIERS, Context
from .role_routes import CHAT_ROLES, RoleRouteBinding, RoleRouteStore

EXTRA_ROLES = ("oracle", "repair")
# The roles whose work-ticket use needs three work-role runs (work_qualification.require).
WORK_PROBED_ROLES = ("oracle", "repair")
from .rules import Refusal
from .staging import StagingStore
from .session import SessionStore, attach_core_writer, detach_core_writer
from .tools.sessions import Waiters
from .vault import DEFAULT_CONFIG, Vault, now_iso

LOOPBACK = {"127.0.0.1", "localhost", "::1", "[::1]"}
# The library's own Geo-Grapher as its agents see it: the same server name (and so the
# same tool names and permissions) the person's mcp.json entry used before (2026-11-18).
GEO_SERVER = "geo-grapher"
HOST_ORIGINS = {"app://obsidian.md"}
MAX_BODY = 1_000_000
MAX_UPLOAD = 40_000_000
QUEUED = ("clear-enrichment-backlog", "deep-read-staged", "review-conversation", "review-due",
          "weekly-review")
PROVIDER_LABELS = {"deepinfra": "DeepInfra", "openai": "OpenAI", "anthropic": "Anthropic",
                   "local": "Local server"}
SCRIPT_SUFFIXES = {".py": "python", ".sh": "shell"}      # what the pane may run (sandbox.py)
DEFAULTS = {"working_context": "", "reply_length": "long", "stance": "answer", "tiers": [],
            "mode": "ask", "base_urls": {}, "effort": 4, "agent_profile": "lead"}


class ApiError(Exception):
    def __init__(self, status: int, message: str, **extra: Any):
        super().__init__(message)
        self.status = status
        self.body = {"error": message, **extra}


def mutation_entry(what: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Guard a direct, mutating App entry point for the Core lifetime.

    HTTP writes have a single outer guard, but adapters and tests may invoke
    App methods directly.  Keeping this small decorator at those alternate
    entry points prevents a shutdown race from becoming an API-shape
    distinction.
    """
    def decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(fn)
        def guarded(self: "App", *args: Any, **kwargs: Any) -> Any:
            with self._counted_mutation(what):
                return fn(self, *args, **kwargs)
        return guarded
    return decorate


# ------------------------------------------------------------------- events

class Hub:
    """Fan-out of epoch-bound events to every open stream, with short memory.

    Sequence numbers are process-local. A fresh Core can begin again at one,
    so an event-stream cursor is meaningful only with this Hub's random epoch.
    Session logs remain the durable source for session state; this class never
    attempts to reconstruct actions from its bounded in-memory event list.
    """

    def __init__(self, keep: int = 500):
        self._lock = threading.Lock()
        self._epoch = secrets.token_urlsafe(12)
        self._seq = 0
        self._recent: deque[dict[str, Any]] = deque(maxlen=keep)
        self._listeners: list[Callable[[dict[str, Any]], None]] = []

    def publish(self, event: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._seq += 1
            # The Core owns stream identity. A tool/event producer cannot
            # forge a sequence, timestamp, or epoch through its payload.
            stamped = {**event, "seq": self._seq, "at": round(time.time(), 3),
                       "epoch": self._epoch}
            self._recent.append(stamped)
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener(stamped)
            except Exception:                               # noqa: BLE001
                pass
        return stamped

    def last(self) -> int:
        with self._lock:
            return self._seq

    def cursor(self) -> dict[str, Any]:
        """The only cursor a client may use to reconnect to this Core."""
        with self._lock:
            return {"epoch": self._epoch, "last_seq": self._seq}

    def since(self, seq: int) -> list[dict[str, Any]]:
        with self._lock:
            return [e for e in self._recent if e["seq"] > seq]

    def resume(self, since: int, epoch: str = "") -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        """Return replayable events or one synthetic instruction to refresh.

        The instruction is deliberately not published: it must not advance the
        shared sequence or look like a durable action. The browser fetches
        ``/api/state`` after it, preserving the distinction between Hub events
        and canonical Core/session state.
        """
        with self._lock:
            current = {"epoch": self._epoch, "last_seq": self._seq}
            reason = ""
            if epoch and epoch != self._epoch:
                reason = "epoch_changed"
            elif since > 0 and not epoch:
                reason = "epoch_required"
            elif since > self._seq:
                reason = "cursor_ahead"
            # A zero-sized retention window is useful in constrained hosts;
            # it must also report a gap rather than silently pretending that
            # an event it discarded never happened.
            elif since < self._seq and (not self._recent or since < self._recent[0]["seq"] - 1):
                reason = "history_expired"
            if reason:
                return [], {
                    "type": "resync_required", "seq": current["last_seq"],
                    "epoch": current["epoch"], "reason": reason,
                    "state_url": "/api/state", "instruction": "refresh_state",
                }
            return [dict(event) for event in self._recent if event["seq"] > since], None

    def subscribe(self, listener: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
        with self._lock:
            self._listeners.append(listener)

        def stop() -> None:
            with self._lock:
                if listener in self._listeners:
                    self._listeners.remove(listener)
        return stop


# ---------------------------------------------------------------- settings

class Settings:
    """The interface's own settings, in `.librarian/app.json`: the working
    context, reply length, model tiers and mode. Never a key.

    The model choices (`SHARED`) are the person's, not one library's (before this,
    a new library had no models, so its ingest queued everything for a clerk that was
    never chosen). Each change is also kept in the user's config directory, and a library
    that has not chosen its own starts from them."""

    SHARED = ("tiers", "lead_overrides", "effort")

    def __init__(self, vault: Vault, writer: VaultWriter | None = None):
        self.path = vault.librarian / "app.json"
        self.writer = writer
        self.serialize: Callable[[str, Callable[[], Any]], Any] | None = None
        self.data = dict(DEFAULTS)
        own: dict[str, Any] = {}
        if self.path.is_file():
            try:
                own = json.loads(self.path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                own = {}
        shared = self._shared()
        self.data.update({k: v for k, v in shared.items() if k in self.SHARED and k not in own})
        self.data.update(own)
        self.inherited = sorted(k for k in shared if k in self.SHARED and k not in own)

    @staticmethod
    def _shared_path() -> Path:
        from .keys import config_dir
        return config_dir() / "app-defaults.json"

    def _shared(self) -> dict[str, Any]:
        try:
            data = json.loads(self._shared_path().read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def update_in_operation(self, **changes: Any) -> None:
        """Persist inside an already serialized App operation."""
        updated = {**self.data, **changes}
        atomic_write_text(self.path, json.dumps(updated, indent=1, ensure_ascii=False) + "\n")
        self.data.update(changes)
        mine = {k: v for k, v in changes.items() if k in self.SHARED}
        if mine:
            try:
                path = self._shared_path()
                atomic_write_text(path, json.dumps({**self._shared(), **mine}, indent=1,
                                                   ensure_ascii=False) + "\n")
            except OSError:
                pass                # a read-only config dir never stops a choice

    def update(self, **changes: Any) -> None:
        def persist() -> None:
            self.update_in_operation(**changes)
        if self.serialize is not None:
            self.serialize("settings", persist)
        elif self.writer is not None:
            # Document leases protect human-editable Markdown only.  Internal
            # state is still serialised by the writer but has no Obsidian path.
            self.writer.submit(persist, caller="settings")
        else:
            persist()


# Below an MCP client's own request timeout (about 180 s), so the client hears the outcome.
MCP_PERMISSION_WAIT = 150.0


@dataclass
class Action:
    id: str
    name: str
    status: str = "running"
    steps: int = 0
    run: str = ""
    result: dict[str, Any] = field(default_factory=dict)
    cancel: threading.Event = field(default_factory=threading.Event)
    ctx: Any = field(default=None, repr=False)          # the run's own context, for a resume
    library: Any = field(default=None, repr=False)

    def public(self) -> dict[str, Any]:
        out: dict[str, Any] = {"id": self.id, "name": self.name, "status": self.status,
                               "steps": self.steps, "run": self.run}
        if self.status == "paused":
            # `paused_step`, not `at`: the event hub stamps its own `at` time on every event.
            out.update(paused_step=self.result.get("at"), reason=self.result.get("reason"),
                       question=self.result.get("question"),
                       options=self.result.get("options") or [],
                       scope_requests=self.result.get("scope_requests") or [])
        elif self.status in ("finished", "failed"):
            # What it left behind, so a person sees the result (2026-11-19, WF-D1: a fast run's
            # chip vanished with its output). Bounded: the full result stays in the run log.
            out.update(outputs=_compact(self.result.get("outputs")),
                       error=str(self.result.get("error") or
                                 (self.result.get("result") or {}).get("detail") or "")[:400],
                       failed_at=self.result.get("at") if self.status == "failed" else None)
        return out


def _compact(value: Any, limit: int = 4000) -> Any:
    """A run's outputs as a page can show them: whole when small, otherwise scalars kept and
    lists and objects reduced to their size."""
    if value is None:
        return None
    if len(json.dumps(value, default=str)) <= limit:
        return value
    if isinstance(value, dict):
        return {k: (v if isinstance(v, (str, int, float, bool)) or v is None
                    else f"{len(v)} items" if isinstance(v, (list, dict)) else str(v))
                for k, v in list(value.items())[:40]}
    return f"{len(value)} items" if isinstance(value, list) else str(value)[:limit]


PROFILE_FIELDS = ("modality", "best_for", "license_class", "suggested_tier", "context_length",
                  "price_input_per_1m", "price_output_per_1m", "tool_calling", "reasoning",
                  "recommendation_rank", "task_class", "authorship", "field_authorship", "_field_authorship", "_field_sources")


def _rank(value: Any) -> int | None:
    """An evidence rank orders recommendations only; anything but a positive int is none."""
    return value if type(value) is int and value > 0 else None


def _tri_state(value: Any) -> bool | None:
    """True, False, or None for "not yet assessed" - never a guessed False."""
    if isinstance(value, bool):
        return value
    text = str(value).strip().casefold() if value is not None else ""
    return True if text == "true" else False if text == "false" else None


def _shipped_profiles() -> dict[tuple[str, str], dict[str, Any]]:
    """The model catalogues shipped with the package (standard/model_catalog/*.json)."""
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for path in sorted((Path(__file__).parent / "standard" / "model_catalog").glob("*.json")):
        try:
            rows = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        for row in rows if isinstance(rows, list) else []:
            fields = (row or {}).get("fields") or {}
            key = (str(fields.get("provider") or "").lower(), str(fields.get("model_id") or "").lower())
            if key[1]:
                out[key] = {k: fields.get(k) for k in PROFILE_FIELDS}
    return out


def _profiles_path() -> Path:
    from .keys import config_dir
    return config_dir() / "model-profiles.json"


def _remembered_profiles() -> dict[tuple[str, str], dict[str, Any]]:
    try:
        data = json.loads(_profiles_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return {tuple(k.split("|", 1)): v for k, v in data.items()
            if isinstance(v, dict) and "|" in k}


def _remember_profiles(own: dict[tuple[str, str], dict[str, Any]]) -> None:
    """Keep this library's model profiles where every library can see them."""
    if not own:
        return
    known = {f"{p}|{m}": v for (p, m), v in _remembered_profiles().items()}
    fresh = {f"{p}|{m}": {k: v[k] for k in PROFILE_FIELDS if k in v} for (p, m), v in own.items()}
    if all(known.get(k) == v for k, v in fresh.items()):
        return
    try:
        path = _profiles_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, json.dumps({**known, **fresh}, indent=0, default=str))
    except OSError:
        pass


def ELIGIBLE_LEADS() -> list[dict[str, Any]]:            # noqa: N802 - a read-only table
    """The leads M0 found to complete research tasks (standard/eligible_leads.json)."""
    path = Path(__file__).parent / "standard" / "eligible_leads.json"
    try:
        return list(json.loads(path.read_text(encoding="utf-8")).get("eligible") or [])
    except (OSError, json.JSONDecodeError):
        return []


# L1 screen output budgets: a model that reasons before acting needs room (2026-12-04, H5: 64 and 256
# left Qwen3.5-397B no room; the dialect's reasoning reserve still adds on top where the record says so).
L1_TOOL_STEP_TOKENS = 512
L1_ANSWER_STEP_TOKENS = 1024


def _with_reasoning_effort(provider: Any, effort: str) -> Any:
    """A copy of `provider` that sends `effort`, looking through a host's facade.

    A route chosen through a host is wrapped in `LimitedProvider`, which has no `reasoning_effort`
    of its own; the setting was silently dropped there, so `[reasoning] lead = "none"` changed
    nothing (2026-12-03: MiMo kept reasoning 76% of its output and a final answer spent its whole
    4096 tokens thinking). Never alters a shared instance."""
    import copy
    inner = getattr(provider, "provider", None)
    if inner is not None and not hasattr(provider, "reasoning_effort"):
        facade = copy.copy(provider)
        facade.provider = _with_reasoning_effort(inner, effort)
        return facade
    if hasattr(provider, "reasoning_effort"):
        provider = copy.copy(provider)
        provider.reasoning_effort = effort
    return provider


# --------------------------------------------------------------------- app

class App:
    def __init__(self, vault: Vault, token: str = "", keys: KeyStore | None = None,
                 provider_for: Callable[[dict[str, Any]], Provider | None] | None = None,
                 allowed_origins: set[str] | None = None, broker_timeout: float = 600.0,
                 mcp: Any = None, *, coordinate: bool = False, takeover: bool = False,
                 secret_source: str = "desktop", host_managed: bool = False):
        self.vault = vault
        self.broker_timeout = broker_timeout
        self.token = token or secrets.token_urlsafe(24)
        self.coordinated = bool(coordinate)
        self.secret_source = secret_source if secret_source in ("desktop", "obsidian") else "desktop"
        # Only a trusted local lifecycle owner (the per-user Host or an
        # adapter-owned Core performing an explicit SecretStorage rotation)
        # asks a Core to stop over loopback.  A regular browser cannot
        # accidentally acquire a lifecycle control surface merely by knowing
        # the page token.
        self.host_managed = bool(host_managed)
        self.coordinator: VaultCoordinator | None = None
        self.document_leases = DocumentLeases(vault)
        # HARNESS-02: an edit made outside the Core to a path an open audited
        # session reads or targets is appended to that session as external_edit.
        from .session import record_external_edit
        self.document_leases.on_external_change(lambda rel: record_external_edit(vault, rel))
        self.watcher: VaultWatcher | None = None
        self.writer: VaultWriter | None = None
        # This lock is created before migrations: settings migrations use the
        # same serialization boundary as ordinary App mutations.
        self._lock = threading.RLock()
        self._shutdown_lock = threading.Lock()
        self._closed = False
        self._shutdown_started = False
        self._shutdown_pending: dict[str, Any] = {}
        # Shutdown is observable (CORE-02A): new work is refused once it
        # begins, and each phase is recorded for the Host and the tray.
        self._admitting = True
        self.shutdown_phases: list[dict[str, Any]] = []
        # Synchronous calls running here - a person's own and an MCP client's
        # (CORE-04A) - so a stop waits for them rather than closing under them.
        self._calls = {"person": 0, "mcp": 0, "grant": 0}
        # Direct app/HTTP mutations which are neither chat turns nor registry
        # calls.  Admission and this count are changed under ``_lock`` so a
        # stop either refuses a new mutation or waits for its writer work.
        self._mutations = 0
        self._offline_lock = threading.RLock()
        # Folder survey, check and acceptance run one at a time, beside the writer (2026-11-17).
        self._folder_operation = threading.RLock()
        self._offline_lease: VaultCoordinator | None = None
        if not coordinate and (VaultCoordinator.held_here(vault) or VaultCoordinator.held_elsewhere(vault)):
            raise ApiError(409, "CORE_REQUIRED: a Core already owns this library; connect through its API")
        if coordinate:
            self.coordinator = VaultCoordinator(vault, protocol_version=PROTOCOL_VERSION)
            self.coordinator.acquire(takeover=takeover)
            self.writer = VaultWriter(vault, self.document_leases)
            self.writer.retain_lifecycle_owner(self.coordinator)
            # Session events from any module go through this writer (CORE-03).
            attach_core_writer(vault, self.writer)
        # Recovery must precede *any* App-owned write (including settings
        # migration): otherwise a truncated final JSONL line could be joined
        # to that first append and turn a recoverable crash tail into a new
        # corrupt record.  Checkpoints and Hub need no settings/broker state.
        self.checkpoints = CheckpointStore(vault)
        self.hub = Hub()
        try:
            self.operation_recoveries = self._reconcile_interrupted_operations()
        except Exception:
            # A failed startup must not strand the process-local session sink
            # or vault lease. In particular, an unreadable operation log is a
            # fail-closed condition rather than permission to mutate blindly.
            if self.writer is not None:
                detach_core_writer(vault, self.writer)
                if self.writer.close() and self.coordinator is not None:
                    self.coordinator.release()
                    self.writer.release_lifecycle_owner()
                    self.coordinator = None
            raise
        self.keys = keys or KeyStore(obsidian_managed=self.secret_source == "obsidian")
        self.settings = Settings(vault, self.writer)
        self.settings.serialize = self._serialized
        self.index_service = IndexService(vault)
        self.hosts = HostRegistry()
        self.host_limiter = HostLimiter()
        for row in self.hosts.all():
            # Public rows deliberately omit auth_ref; seed and custom entries
            # are registered below through their private record only.
            try:
                auth_ref = self.hosts.get(str(row["id"])).auth_ref
                if auth_ref:
                    self.keys.register_ref(auth_ref)
            except (KeyError, AttributeError):
                continue
        self.role_routes = RoleRouteStore(vault)
        try:
            self._migrate_legacy_host_routes()
            self._migrate_legacy_role_routes()
            self._migrate_service_routes()
        except Exception:
            self.index_service.close()
            if self.writer is not None:
                detach_core_writer(vault, self.writer)
                if self.writer.close() and self.coordinator is not None:
                    self.coordinator.release()
                    self.writer.release_lifecycle_owner()
                    self.coordinator = None
            raise
        self.qualifications = QualificationStore()
        self.evaluation_jobs = EvaluationJobStore()
        from .agent_runtime import ProfileStore
        self.profiles = ProfileStore(vault)
        self.profile_gate = ProfileRunGate()
        # A start-only writer record means a prior process may have mutated
        # some, all, or none of its targets.  It has already been surfaced
        # before App-owned writes and before the watcher begins; recovery
        # never replays or repairs it.
        self.reconciled_at_start: dict[str, list[str]] = {}
        if self.writer is not None:
            self.watcher = VaultWatcher(vault, self.document_leases)
            self.watcher.start()
            # REMED-03: an edit made while the app was not running stales the
            # audited sessions that depended on it, before any status is read.
            from .session import reconcile_open
            try:
                self.reconciled_at_start = reconcile_open(vault)
            except Exception as exc:  # noqa: BLE001 - startup never fails on it
                self.reconciled_at_start = {"error": [f"{type(exc).__name__}: {exc}"[:300]]}
        # Redacted invocation diagnostics stay in process memory: prompts and responses never become
        # a vault artefact. The one persisted derivative is the spend audit (usage_log): role, model,
        # outcome and token counts per call, so a large ingestion can be audited and capped.
        from .usage_log import UsageLog
        from .call_log import CallLog
        self.usage_log = UsageLog(vault)
        self.call_log = CallLog(vault)       # every outside call into the Core
        self.invocation_runtime = InvocationRuntime(
            trace_sink=self.usage_log.record,
            budget_vault=vault,
            cost_estimator=self._estimate_invocation_cost,
        )
        self.broker = Broker(mode=self.settings.data.get("mode", "ask"),
                             timeout=broker_timeout)
        self.broker.subscribe(self.hub.publish)
        self.waiters = Waiters(timeout=broker_timeout)
        self.waiters.subscribe(self.hub.publish)
        self.allowed_origins = set(HOST_ORIGINS | (allowed_origins or set()))
        self._provider_for = provider_for or self._configured_provider
        self.busy = False
        self._turn_cancel: threading.Event | None = None
        self.loop: Loop | None = None
        self._tts_plans: dict[str, tuple[str, list[str]]] = {}   # slot 5's readings
        self.actions: dict[str, Action] = {}
        from .service_routes import ServiceRuntime
        self.service_runtime = ServiceRuntime(vault, self.hosts, self.host_limiter)
        self.service_runtime.attach()
        # This library's own Geo-Grapher (one library, one Core, one Geo service).
        # Created here, started by serve()/switch() once the Core's address is known.
        from .geo_service import GeoService
        self.geo = GeoService(vault)
        self.geo.on_change.append(self._geo_for_agents)
        if mcp is not None:
            # Switching library: outside servers are configured per person, not
            # per library (mcp.json), and their tools are registered once,
            # globally - so the running manager carries over, and only the new
            # library's own broker is seeded with their default (Ask).
            self.mcp = mcp
            mcp.owner = self                       # the retiring library no longer stops it
            mcp.clear_builtin(GEO_SERVER)          # the retiring library's Geo is not this one's
            mcp.reserve(GEO_SERVER)
            mcp.attach_broker(self.broker)
            mcp.use_library(vault.librarian)       # this library's own choices
            threading.Thread(target=mcp.sync, daemon=True, name="mcp-sync").start()
            return
        try:
            from .mcp_client import McpManager
        except ImportError:
            self.mcp = None                  # needs `pip install resource-librarian[mcp]`
        else:
            self.mcp = McpManager(config_dir(), broker=self.broker)
            self.mcp.owner = self
            self.mcp.reserve(GEO_SERVER)
            self.mcp.use_library(vault.librarian)
            threading.Thread(target=self.mcp.sync, daemon=True, name="mcp-sync").start()
        if (vault.librarian / "work" / "events.jsonl").exists():
            self._work_service()

    def geo_status(self) -> dict[str, Any]:
        from .folder_review import configuration
        from .plugin_contract import normalize_geo_status

        raw = self.geo.status()
        try:
            configured = bool(configuration(self.vault).get("enabled"))
        except (OSError, TypeError, ValueError):
            configured = True
            raw = {**raw, "state": "failed", "error": "The Geo-Grapher runtime configuration could not be read."}
        unified = normalize_geo_status({**raw, "configured": configured})
        return {**raw, "configured": configured, "plugin_state": unified["state"],
                "contract_reason": unified["contract_reason"],
                "open_url": self.geo.open_url() if unified["state"] == "healthy" else None}

    def preview_geo_runtime(self) -> dict[str, Any]:
        """Select a local runtime through a native dialog, then check its contract."""
        from .folder_picker import pick_folder
        from .geo_service import plan_runtime

        selection = pick_folder("Choose a folder containing the installed Geo-Grapher launcher")
        if "path" not in selection:
            return selection
        folder = Path(selection["path"])
        names = ("geographer.exe", "geographer") if os.name == "nt" else ("geographer",)
        launchers = [folder / name for name in names] + [
            folder / subdir / name for subdir in ("Scripts", "bin") for name in names]
        launcher = next((candidate for candidate in launchers if candidate.is_file()), None)
        if launcher is None:
            raise ApiError(400, "The selected folder has no Geo-Grapher launcher.")
        try:
            plan = plan_runtime(self.vault, str(launcher))
        except (OSError, ValueError) as exc:
            raise ApiError(400, str(exc)) from exc
        with self._lock:
            self._pending_geo_runtime = (time.monotonic() + 300, plan)
        return plan

    def apply_geo_runtime(self, fingerprint: str) -> dict[str, Any]:
        with self._lock:
            pending = getattr(self, "_pending_geo_runtime", None)
            if pending is None or pending[0] < time.monotonic() or pending[1]["fingerprint"] != fingerprint:
                raise ApiError(409, "Preview the locally selected Geo-Grapher runtime again.")
            self._pending_geo_runtime = None
        try:
            return self.geo.configure_runtime(pending[1],
                lambda write: self._serialized("geo-runtime", write))
        except (OSError, ValueError) as exc:
            raise ApiError(409, str(exc)) from exc

    def _geo_for_agents(self, definition: dict[str, Any] | None) -> None:
        """This library's agents reach its own running Geo-Grapher (a built-in
        service), not a separately launched stdio copy: the Core registers the
        service as a library-owned MCP server while it runs, and removes it when it ends.
        Its tools keep their names and their permission (Ask until a person says otherwise)."""
        mcp = getattr(self, "mcp", None)
        if mcp is None or getattr(mcp, "owner", None) is not self:
            return                                  # a retired library's service is not this one's
        if definition:
            mcp.set_builtin(GEO_SERVER, definition)
        else:
            mcp.clear_builtin(GEO_SERVER)
        threading.Thread(target=mcp.sync, daemon=True, name="mcp-sync-geo").start()

    # -- switching library ---------------------------------------------------
    def running(self) -> dict[str, Any]:
        """What would still be working here if this library were switched away
        from: a chat turn, workflows mid-run, questions waiting on a person."""
        actions = [a.public() for a in self.actions.values() if a.status == "running"]
        return {k: v for k, v in {"turn": self.busy, "actions": actions,
                                  "work": getattr(self, "work_service", None).active() if getattr(self, "work_service", None) else [],
                                  "batch": batch.live(self.vault),
                                  "mcp_calls": self._calls["mcp"],
                                  "person_calls": self._calls["person"],
                                  "service_calls": self.service_runtime.active_calls,
                                  "waiting_on_person": len(self.broker.pending())}.items() if v}

    def retire(self, patience: float = 3600.0, poll: float = 2.0) -> None:
        """Close this library gracefully once it is no longer the open one: let
        a chat turn and running workflows finish (they write to this library's
        own sessions, which stay resumable), and let questions waiting on a
        person time out - an unanswered permission parks its session, since
        silence is never approval. Then drop the conversation. Outside servers
        are shared with the library that replaced this one, so they stay up."""
        deadline = time.monotonic() + patience
        while (self.busy or batch.live(self.vault) or any(a.status == "running" for a in self.actions.values())
               or (getattr(self, "work_service", None) is not None and self.work_service.active())) \
                and time.monotonic() < deadline:
            time.sleep(poll)
        self.hub.publish({"type": "library_closed", "vault": self.vault.root.name})
        if self.loop is not None:
            self.loop.messages.clear()
            self.loop.ctx.session = None
            self.loop.clear_conversation()
        else:
            conv_path = self.vault.librarian / "conversation.json"
            try:
                if conv_path.is_file():
                    conv_path.unlink()
            except OSError:
                pass
        self.close_runtime()

    #: How long shutdown waits for a cancelled chat turn or action to stop.
    #: First-party provider transports abort their active socket (ADAPT-04B);
    #: legacy third-party providers retain their synchronous ABI, so this is
    #: still a fail-closed bound rather than a universal stop-latency promise.
    STOP_GRACE_SECONDS = 5.0
    #: A writer has already closed admission when this wait begins.  If an
    #: operation still has not returned at the deadline, the Core remains a
    #: retained, visibly pending owner rather than releasing the vault beneath
    #: that operation.
    WRITER_STOP_SECONDS = 10.0

    def _admit(self, what: str) -> None:
        if not self._admitting:
            raise ApiError(503, f"the Core is stopping; {what} was not started")

    @contextlib.contextmanager
    def _counted_call(self, kind: str, what: str) -> Iterator[None]:
        """Admit one synchronous call under the lock admission closes under,
        and count it until it returns: close_runtime either sees it and waits
        for it within its grace, or refuses it."""
        with self._lock:
            self._admit(what)
            self._calls[kind] += 1
        try:
            yield
        finally:
            with self._lock:
                self._calls[kind] -= 1

    def _begin_mutation(self, what: str) -> None:
        """Atomically admit one mutation and retain the Core until it ends.

        App-owned configuration/checkpoint writes are synchronous, but cannot
        simply check ``_admitting`` before submitting to the writer: shutdown
        could close in that gap.  The count is held until the operation (and
        therefore its writer work) returns, so a stop sees either a refusal or
        work it must drain before it can release the vault.

        Background work uses this paired with ``_end_mutation``: it must be
        counted before its thread is started, not when that thread eventually
        gets CPU time.  That makes the admission boundary apply equally to
        synchronous and asynchronous Core-owned writes.
        """
        with self._lock:
            self._admit(what)
            self._mutations += 1

    def _end_mutation(self) -> None:
        """Release one mutation slot acquired by ``_begin_mutation``."""
        with self._lock:
            self._mutations -= 1

    @contextlib.contextmanager
    def _counted_mutation(self, what: str) -> Iterator[None]:
        """Context-manager form of the Core mutation lifetime boundary."""
        self._begin_mutation(what)
        try:
            yield
        finally:
            self._end_mutation()

    def _shutdown_health(self) -> dict[str, Any]:
        """Non-secret lifecycle state for a Core that may be draining."""
        with self._lock:
            if self._closed:
                state = "closed"
            elif self._shutdown_started:
                state = "pending"
            else:
                state = "ready"
            pending = dict(self._shutdown_pending)
            mutations = self._mutations
        return {"state": state, "pending": pending, "active_mutations": mutations}

    def _persist_shutdown_phases(self) -> None:
        """Best-effort per-user telemetry for complete *or pending* stops.

        A Host-managed process exits after its one bounded shutdown attempt.
        If admitted work or the writer is still active, the vault lease and
        index correctly remain unreleased until process exit; retaining the
        truthful ``shutdown_pending`` phase lets the successor and tray
        distinguish that path from a clean drain without inventing later
        ``index_closed`` or ``lease_released`` phases.
        """
        if self.coordinator is None:
            return
        try:
            atomic_write_text(connection.shutdown_path(self.vault.root),
                              json.dumps({"phases": self.shutdown_phases}, indent=2) + "\n")
        except Exception:                                  # noqa: BLE001
            pass                         # diagnostics never block a stop

    def close_runtime(self) -> bool:
        """Flush mutable state and release this vault's process lease once.

        A tray/adapter calls this only for an explicit stop or after a switch
        has allowed work to finish.  It deliberately does not implement an
        idle timer or browser-client reference counting.  The phases are
        recorded in order (CORE-02A) in ``.librarian/runtime/shutdown.json``.

        ``False`` is a deliberately fail-closed result: admission is closed,
        but admitted work or the vault writer still exists, so the Core keeps
        its index and vault lease.  A later call retries the final drain.
        """
        geo = getattr(self, "geo", None)
        if geo is not None:
            geo.stop()                      # idempotent; the library's graphs close with it
        with self._shutdown_lock:
            if self._closed:
                return True
            phases = self.shutdown_phases

            def phase(name: str, **detail: Any) -> None:
                phases.append({"phase": name, "at": now_iso(), **detail})

            first_stop = not self._shutdown_started
            if first_stop:
                self._shutdown_started = True
                # Admission closes under the same lock chat(), synchronous
                # calls, and direct mutations admit under.  A request is thus
                # either already counted below or refused before it submits.
                with self._lock:
                    self._admitting = False
                    turn = self._turn_cancel
                self.service_runtime.close()
                phase("admission_closed")
                if turn is not None:
                    turn.set()
                # A question or permission request waiting for a person would
                # otherwise hold a call (and sometimes the writer) until its
                # normal timeout.  These terminal closes make it return now.
                released = self.waiters.release_all() + self.broker.close("the Core is stopping")
            else:
                with self._lock:
                    turn = self._turn_cancel
                released = 0

            cancelled: dict[str, Action] = {}
            deadline = time.monotonic() + self.STOP_GRACE_SECONDS
            while True:
                # A person-started background batch outlives its HTTP request.
                # Include it in explicit-stop draining, including a reservation
                # made just before admission closed.
                batch.cancel(self.vault)
                work = getattr(self, "work_service", None)
                if work is not None:
                    work.close()
                # Re-scan each pass: an action registered just before admission
                # closed may only now be visible as running.
                for action in list(self.actions.values()):
                    if action.status == "running":
                        action.cancel.set()
                        cancelled[action.id] = action
                with self._lock:
                    calls = sum(self._calls.values()) + self.service_runtime.active_calls
                    mutations = self._mutations
                    busy = self.busy
                active_actions = any(action.status == "running" for action in cancelled.values())
                if not (busy or calls or mutations or batch.live(self.vault) or active_actions) \
                        or time.monotonic() >= deadline:
                    break
                time.sleep(0.05)
            with self._lock:
                calls_left = {kind: n for kind, n in self._calls.items() if n}
                mutations_left = self._mutations
                busy = self.busy
            if self.service_runtime.active_calls:
                calls_left["service"] = self.service_runtime.active_calls
            actions_left = {action.id: action.status for action in cancelled.values()
                            if action.status == "running"}
            batch_left = batch.live(self.vault)
            if first_stop:
                phase("work_cancelled",
                      turn="none" if turn is None else "still_running" if busy else "stopped",
                      actions={action.id: action.status for action in cancelled.values()},
                      batch_still_running=batch_left,
                      released_waits=released, calls_still_running=calls_left,
                      mutations_still_running=mutations_left)
                # A thread whose turn this stop cut off is parked, durably and
                # through the writer that is still open, so it reopens as
                # interrupted with committed work intact (CORE-02B).
                session_id = getattr(getattr(self.loop, "ctx", None), "session", None) \
                    if turn is not None else None
                if session_id:
                    try:
                        store = SessionStore(self.vault)
                        if store.load(session_id).status == "open":
                            store.append(session_id, {
                                "type": "status", "status": "parked",
                                "note": "interrupted: the Core stopped while a turn was running; "
                                        "resume this thread to continue"})
                            phase("session_parked", session=session_id)
                            self.hub.publish({"type": "session_interrupted", "session": session_id})
                    except Exception:                       # noqa: BLE001
                        pass          # a missing/unreadable log never blocks a stop
                # Stop observing before draining writes so a final Core
                # replacement is never reclassified as a direct human edit.
                if self.watcher is not None:
                    self.watcher.close()

            # Once grace expires, stop *new* writer submissions even when an
            # admitted turn/action has not returned.  This preserves the
            # existing guarantee that a late batch result cannot commit after
            # a stop.  Crucially, a timeout here does not release the index or
            # lease: an already-running writer operation still owns both.
            if busy or calls_left or mutations_left or batch_left or actions_left:
                writer_drained: bool | None = None
                if self.writer is not None:
                    writer_drained = self.writer.close(timeout=self.WRITER_STOP_SECONDS)
                    phase("writer_drained", drained=bool(writer_drained),
                          writer_alive=self.writer.alive)
                detail = {"reason": "admitted_work_still_running",
                          "turn": bool(busy), "calls": calls_left,
                          "mutations": mutations_left, "batch": batch_left,
                          "actions": actions_left,
                          "writer_drained": writer_drained}
                if writer_drained is False:
                    detail["reason"] = "writer_still_running"
                self._shutdown_pending = detail
                phase("shutdown_pending", **detail)
                self._persist_shutdown_phases()
                return False

            if self.writer is not None:
                drained = self.writer.close(timeout=self.WRITER_STOP_SECONDS)
                phase("writer_drained", drained=bool(drained), writer_alive=self.writer.alive)
                if not drained:
                    detail = {"reason": "writer_still_running", "writer_alive": self.writer.alive}
                    self._shutdown_pending = detail
                    phase("shutdown_pending", **detail)
                    self._persist_shutdown_phases()
                    return False

            try:
                self.index_service.close()
            except Exception as exc:                         # noqa: BLE001
                detail = {"reason": "index_close_failed", "error": type(exc).__name__}
                self._shutdown_pending = detail
                phase("shutdown_pending", **detail)
                self._persist_shutdown_phases()
                return False
            phase("index_closed")
            if self.coordinator is not None:
                self.coordinator.release()
                phase("lease_released")
            if self.writer is not None:
                # Detached only after the lease is safely gone: a late
                # session append continues to meet a closed writer rather
                # than falling through to an uncoordinated write.
                detach_core_writer(self.vault, self.writer)
                self.writer.release_lifecycle_owner()
            # This App created (or took over) the outside-server manager:
            # stop its background portal too, or it outlives the library.
            if self.mcp is not None and getattr(self.mcp, "owner", None) is self:
                try:
                    self.mcp.stop()
                except Exception:                            # noqa: BLE001
                    pass
            self._persist_shutdown_phases()
            self._shutdown_pending = {}
            self._closed = True
            return True

    def request_host_stop(self, *, force: bool = False) -> dict[str, Any]:
        """Validate an explicit Host stop before its server is shut down.

        There is intentionally no idle/client-count path here.  If useful
        work is active the Host must show it and ask the person to resolve or
        stop it; a background Core is never silently killed because a tab
        closed.  ``force`` is retained for an explicit tray confirmation and
        is recorded in the response for a caller to surface.
        
        When the Core was not started by the Host, it can still be stopped
        directly by the user's explicit request through the UI.
        """
        # For non-host-managed Cores, allow direct stop requests from the UI
        # but warn that this is not the preferred method
        is_host_managed = self.host_managed
        
        active = self.running()
        if active and not force:
            raise ApiError(409, "Core has active work; resolve it or explicitly force Quit",
                           active=active, checkpoint="forced_engagement_close")
                           
        # Log the host stop event with host_managed status.
        # HTTP server shutdown is owned exclusively by make_handler's /api/host/stop
        # handler so App itself never touches a nonexistent self.server attribute.
        self.hub.publish({
            "type": "host_stop_requested",
            "host_managed": is_host_managed,
            "force": bool(force),
            "active": active,
        })
        return {"stopping": True, "forced": bool(force), "active": active, "host_managed": is_host_managed}

    def _serialized(self, caller: str, fn: Callable[[], Any]) -> Any:
        """Run an App-owned mutation through the Core lifetime boundary.

        The admission count deliberately spans ``writer.submit`` itself, not
        only the check before it.  That makes configuration and checkpoint
        writes indistinguishable from HTTP mutations to shutdown: either they
        are refused under the admission lock or shutdown waits for them.
        """
        with self._counted_mutation(f"the {caller} mutation"):
            if self.writer is not None:
                return self.writer.submit(fn, caller=caller)
            # Offline compatibility Apps have no lifetime writer. They still
            # acquire the actual interprocess lease for each mutation, so a
            # Core starting between discovery and migration cannot race those
            # writes.
            with self._offline_lock:
                if self._offline_lease is not None:
                    return fn()
                lease = VaultCoordinator(self.vault, protocol_version=PROTOCOL_VERSION)
                try:
                    lease.acquire()
                except (LeaseHeldError, StaleLeaseError) as exc:
                    raise ApiError(409, f"CORE_REQUIRED: {exc}") from exc
                self._offline_lease = lease
                try:
                    return fn()
                finally:
                    self._offline_lease = None
                    lease.release()

    def _reconcile_interrupted_operations(self) -> list[dict[str, Any]]:
        """Turn ambiguous pre-crash writes into one durable review card each.

        This intentionally runs only for the mutable, coordinated Core.  An
        offline App owns neither the lease nor the writer and must not inspect
        or mutate another Core's recovery state.  The writer log is evidence,
        not an instruction queue: we make no repair or replay here.
        """
        if self.writer is None:
            return []
        interrupted = self.writer.interrupted_operations()
        if not interrupted:
            return []

        def reconcile() -> list[dict[str, Any]]:
            recovered: list[dict[str, Any]] = []
            for record in interrupted:
                current: dict[str, str] = {}
                for target in record["targets"]:
                    try:
                        current[target] = fingerprint(self.vault.safe_relative(target))
                    except (OSError, ValueError, Refusal):
                        current[target] = "unreadable"
                identity = json.dumps({
                    "operation_id": record["operation_id"],
                    "caller": record["caller"],
                    "targets": record["targets"],
                }, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                scope = "operation-recovery:" + record["operation_id"][:100] + ":" + \
                    hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
                evidence = {
                    "operation_id": record["operation_id"],
                    "caller": record["caller"],
                    "started_at": record["started_at"],
                    "targets": list(record["targets"]),
                    "precondition_fingerprints": dict(record["precondition_fingerprints"]),
                    "observed_fingerprints": dict(record["observed_fingerprints"]),
                    "current_fingerprints": current,
                    "consequence": ("The operation may have partially applied. "
                                    "Librarian made no repair or replay."),
                }
                if record.get("integrity_error"):
                    evidence["integrity_error"] = str(record["integrity_error"])
                recovered.append(self.checkpoints.ensure_historical(
                    "operation_recovery", scope, evidence=evidence,
                    choices=["acknowledge"], default="acknowledge",
                    requester="operation-recovery"))
            return recovered

        return self.writer.submit(reconcile, caller="operation-recovery")

    # -- models -----------------------------------------------------------
    def _migrate_legacy_host_routes(self) -> None:
        """Move pre-registry tier choices onto explicit Host records once.

        Older 2.x settings used ``provider`` plus a global ``base_urls`` map.
        Keep accepting that shape at API boundaries, but migrate existing
        persisted choices into a seeded host (or a deterministic custom host)
        at Core start.  A host record contains no key value, and preserving the
        old base URL means this is an identity-preserving upgrade rather than
        a quiet route substitution.
        """
        try:
            marker = int(self.settings.data.get("host_route_migration") or 0)
        except (TypeError, ValueError):
            marker = 0
        if marker >= 1:
            return
        raw_tiers = self.settings.data.get("tiers")
        if not isinstance(raw_tiers, list):
            self.settings.update(host_route_migration=1)
            return
        base_urls = self.settings.data.get("base_urls") or {}
        base_urls = base_urls if isinstance(base_urls, dict) else {}
        converted: list[Any] = []
        changed = False
        for raw in raw_tiers:
            if not isinstance(raw, dict) or raw.get("host_id") or not raw.get("model"):
                converted.append(raw)
                continue
            provider = str(raw.get("provider") or "").strip().casefold()
            preset = PRESETS.get(provider)
            if preset is None:
                converted.append(raw)
                continue
            seeded_id = f"preset-{provider}"
            try:
                seeded = self.hosts.get(seeded_id)
            except KeyError:
                # A malformed local host registry should not make an existing
                # legacy route disappear. Leave that row for the normal 2.x
                # compatibility path and retry after the registry is repaired.
                converted.append(raw)
                continue
            requested_base = str(base_urls.get(provider) or raw.get("base_url") or "").strip().rstrip("/")
            host_id = seeded.id
            if requested_base and requested_base != seeded.base_url.rstrip("/"):
                suffix = hashlib.sha256(f"{provider}\n{requested_base}".encode("utf-8")).hexdigest()[:12]
                host_id = f"legacy-{provider}-{suffix}"
                try:
                    self.hosts.get(host_id)
                except KeyError:
                    try:
                        self.hosts.upsert({
                            "id": host_id,
                            "display_name": f"Migrated {provider} route",
                            "protocol": str(preset.get("protocol") or seeded.protocol),
                            "base_url": requested_base,
                            "auth_ref": str(preset.get("key_env") or seeded.auth_ref),
                        })
                    except (OSError, TypeError, ValueError):
                        # Keep the original route intact when personal host
                        # storage is unavailable; this migration must never
                        # turn a recoverable settings upgrade into data loss.
                        converted.append(raw)
                        continue
            retained = {key: value for key, value in raw.items()
                        if key not in {"provider", "host_id", "base_url"}}
            converted.append({"host_id": host_id, "provider": host_id, **retained})
            changed = True
        self.settings.update(tiers=converted if changed else raw_tiers,
                             host_route_migration=1)

    def _binding_for_route(self, role: str, route: dict[str, Any], *,
                           source: str = "explicit") -> RoleRouteBinding:
        host_id = str(route.get("host_id") or route.get("provider") or "")
        if host_id in PRESETS and not route.get("host_id"):
            provider = host_id
            host_id = "preset-" + provider
            bases = self.settings.data.get("base_urls") or {}
            requested_base = str(bases.get(provider) or route.get("base_url") or "").strip().rstrip("/") \
                if isinstance(bases, dict) else ""
            if role in CHAT_ROLES and not route.get("host_id") and requested_base and \
                    requested_base != str(PRESETS[provider].get("base_url") or "").rstrip("/"):
                suffix = hashlib.sha256(f"{provider}\n{requested_base}".encode("utf-8")).hexdigest()[:12]
                host_id = f"legacy-{provider}-{suffix}"
        try:
            host = self.hosts.get(host_id)
        except KeyError:
            # Keep the unavailable identity visible; execution refuses it.
            host = None
        protocol = host.protocol if host is not None else ""
        return RoleRouteBinding(
            role=role, host_id=host_id, model_id=str(route.get("model") or ""),
            protocol=protocol,
            endpoint_fingerprint=host.endpoint_fingerprint if host is not None else "",
            adapter_id=("legacy_anthropic_messages" if protocol == "anthropic" else
                        "legacy_openai_chat") if role in CHAT_ROLES else "",
            evidence_kind="chat_qualification" if role in CHAT_ROLES else "service_contract",
            source=source, updated_at=now_iso())

    def _legacy_chat_bindings(self, tiers: Any) -> dict[str, RoleRouteBinding]:
        rows: dict[str, RoleRouteBinding] = {}
        for position, role in enumerate(("lead", "scribe", "clerk")):
            route = tiers[position] if isinstance(tiers, list) and position < len(tiers) else None
            if isinstance(route, dict) and route.get("model"):
                rows[role] = self._binding_for_route(role, route, source="legacy_tier")
            elif position and (parent := ("lead", "scribe")[position - 1]) in rows:
                rows[role] = RoleRouteBinding(role=role, inherits_from=parent,
                                             source="inherited", updated_at=now_iso())
        if "scribe" in rows:
            rows["research_helper"] = RoleRouteBinding(
                role="research_helper", inherits_from="scribe", source="inherited", updated_at=now_iso())
        return rows

    def _service_binding(self, slot: str, provider: str, model: str, *, host_id: str = "") -> RoleRouteBinding:
        from .embed import LOCAL_KINDS
        if not model:
            return RoleRouteBinding(role=slot, source="unconfigured", updated_at=now_iso())
        if slot == "embeddings" and provider in LOCAL_KINDS and not host_id:
            return RoleRouteBinding(role=slot, host_id=f"local-{provider}", model_id=model,
                                     protocol="local", evidence_kind="local_service",
                                     source="legacy_service", updated_at=now_iso())
        return self._binding_for_route(slot, {"provider": provider, "model": model, "host_id": host_id},
                                       source="legacy_service")

    def _migrate_legacy_role_routes(self) -> None:
        def migrate() -> None:
            if self.role_routes.exists():
                rows = self.role_routes.raw()  # Invalid state is never silently regenerated.
                projected = self._tiers_projection(rows, self.settings.data.get("tiers") or [])
                if projected != self.settings.data.get("tiers"):
                    self.settings.update_in_operation(tiers=projected)
                return
            rows = self._legacy_chat_bindings(self.settings.data.get("tiers"))
            for slot in ("ocr", "tts", "stt", "embeddings"):
                value = str(self.vault.setting("services", slot) or "")
                if slot == "embeddings" and value.startswith("api:"):
                    value = value[4:]
                provider, _, model = value.partition(":")
                rows[slot] = self._service_binding(slot, provider, model)
            self.role_routes.initialize_if_absent(rows)
        self._serialized("role-route-migration", migrate)

    def _migrate_service_routes(self) -> None:
        """Promote the earlier metadata mirrors once, preserving legacy vectors."""
        def migrate() -> None:
            if self.settings.data.get("service_route_migration") == 1:
                for slot in ("ocr", "tts", "stt", "embeddings"):
                    binding = self.role_routes.resolve(slot)
                    value = ""
                    if binding is not None and binding.model_id:
                        provider = binding.host_id
                        if binding.protocol == "local":
                            provider = provider.removeprefix("local-")
                        elif provider.startswith("preset-") and provider[7:] in PRESETS:
                            try:
                                host = self.hosts.get(provider)
                                if host.base_url.rstrip("/") == PRESETS[provider[7:]]["base_url"].rstrip("/"):
                                    provider = provider[7:]
                            except KeyError:
                                pass
                        value = f"{provider}:{binding.model_id}"
                    if value != str(self.vault.setting("services", slot) or ""):
                        self.vault.set_setting("services", slot, value)
                return
            rows = self.role_routes.raw()
            for slot in ("ocr", "tts", "stt", "embeddings"):
                value = str(self.vault.setting("services", slot) or "")
                if slot == "embeddings":
                    value = value or str(self.vault.setting("search", "vectors") or "")
                    if value.startswith("api:"):
                        value = value[4:]
                provider, _, model = value.partition(":")
                rows[slot] = self._service_binding(slot, provider, model)
            self.role_routes.save(rows)
            self.settings.update_in_operation(service_route_migration=1)
        self._serialized("service-route-migration", migrate)

    def _chat_bindings_for_tiers(self, tiers: list[dict[str, Any]]) -> dict[str, RoleRouteBinding]:
        rows = self.role_routes.raw()
        previous = dict(rows)
        for role in CHAT_ROLES:
            rows.pop(role, None)
        for role, binding in self._legacy_chat_bindings(tiers).items():
            rows[role] = self._revised_binding(previous.get(role), binding)
        helper = previous.get("research_helper")
        if helper is not None and not helper.inherits_from:
            rows["research_helper"] = helper
        # Roles the legacy three-position picker never held (the oracle and repair slots, M4)
        # keep their own assignment when the picker changes.
        for role in CHAT_ROLES:
            if role not in ("lead", "scribe", "clerk", "research_helper") and role in previous:
                rows[role] = previous[role]
        return rows

    def _tiers_projection(self, rows: dict[str, RoleRouteBinding],
                          hints: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Rebuild the old picker from authoritative bindings after a crash."""
        roles = ("lead", "scribe", "clerk")
        positions = [i for i, role in enumerate(roles)
                     if role in rows and rows[role].model_id and not rows[role].inherits_from]
        if not positions or self.role_routes.resolve("lead", rows) is None:
            return []
        projected = []
        for i in range(max(positions) + 1):
            binding = self.role_routes.resolve(roles[i], rows)
            if binding is None:
                raise ValueError(f"no route for picker position {i + 1}")
            hint = hints[i] if i < len(hints) and isinstance(hints[i], dict) else {}
            identity = str(hint.get("host_id") or hint.get("provider") or "")
            identity = "preset-" + identity if identity in PRESETS and not hint.get("host_id") else identity
            projected.append(dict(hint) if identity == binding.host_id and hint.get("model") == binding.model_id
                             else {"host_id": binding.host_id, "provider": binding.host_id,
                                   "model": binding.model_id})
        return projected

    @staticmethod
    def _revised_binding(previous: RoleRouteBinding | None,
                         binding: RoleRouteBinding) -> RoleRouteBinding:
        from dataclasses import replace
        return replace(binding, revision=previous.revision + 1 if previous else 1,
                       updated_at=now_iso())

    def _save_service_binding(self, slot: str, provider: str, model: str, *, host_id: str = "") -> None:
        rows = self.role_routes.raw()
        rows[slot] = self._revised_binding(rows.get(slot), self._service_binding(slot, provider, model, host_id=host_id))
        self.role_routes.save(rows)

    def _configured_provider(self, choice: dict[str, Any]) -> Provider | None:
        settings = dict(choice)
        host_id = str(settings.get("host_id") or "")
        configured_host: Host | None = None
        if host_id:
            try:
                host = self.hosts.get(host_id)
            except KeyError as exc:
                raise ProviderError(str(exc)) from exc
            if not host.enabled:
                raise ProviderError(f"host {host.display_name!r} is disabled")
            settings = {**settings, "provider": host.id, "protocol": host.protocol,
                        "base_url": host.base_url, "key_env": host.auth_ref,
                        "timeout": host.timeout}
            configured_host = host
        base = self.settings.data.get("base_urls", {}).get(choice.get("provider", ""))
        if base and not settings.get("base_url"):
            settings["base_url"] = base
        provider = from_settings(settings)
        return LimitedProvider(provider, configured_host, self.host_limiter) \
            if provider is not None and configured_host is not None else provider

    def meta(self) -> dict[str, Any]:
        """Non-secret Core/adapter handshake and operational health contract."""
        lease = self.coordinator.status() if self.coordinator is not None else {}
        shutdown = self._shutdown_health()
        if self.writer is None:
            writer_state = "not_coordinated"
        elif self.writer.alive:
            writer_state = "draining" if shutdown["state"] == "pending" else "ready"
        else:
            writer_state = "closed"
        stamp = self._code_stamp()
        from .plugin_contract import core_contract, library_mode, normalize_geo_status
        mode_info = library_mode(self.vault)
        return {
            "core_version": __version__, "protocol_version": PROTOCOL_VERSION,
            "ui_build_id": stamp.get("ui_build_id") or ("development" if __version__.endswith(".dev0") else __version__),
            "commit": stamp.get("commit", ""),
            "source_tree": stamp.get("source_tree", ""),
            "build_info": stamp,
            "tool_import_errors": dict(tools.IMPORT_ERRORS),
            "compatible_adapter_range": ADAPTER_PROTOCOL_RANGE,
            "library_type": mode_info["library_type"],
            "library_skin": mode_info["skin"],
            "plugin_contract": core_contract(),
            "plugins": {"geo-grapher": normalize_geo_status(self.geo_status())},
            "enabled_features": ["vault_coordinator", "vault_writer", "document_leases",
                                 "host_registry", "qualification", "agent_profiles",
                                 "tool_bundles", "audited_macros", "checkpoints",
                                 "v1_migration", "internal_packs"],
            "non_secret_health": {
                "vault_lease": "held" if self.coordinator is not None and self.coordinator.held
                else "not_coordinated",
                "lease": lease,
                "writer": writer_state,
                "index": "retained_pending_shutdown" if shutdown["state"] == "pending" else "ready",
                "shutdown": shutdown,
                "watcher": self.watcher.health() if self.watcher is not None else {"status": "not_coordinated"},
                "secret_source": "obsidian_managed" if self.secret_source == "obsidian" else self.keys.backend,
            },
        }

    # -- document-aware coordination -------------------------------------
    @mutation_entry("the document heartbeat")
    def document_heartbeat(self, path: str, *, editor: str = "Obsidian", dirty: bool = True,
                           baseline: str = "") -> dict[str, Any]:
        try:
            return self.document_leases.heartbeat(path, editor=editor, dirty=dirty,
                                                  baseline=baseline)
        except (ValueError, OSError) as exc:
            raise ApiError(400, str(exc)) from exc

    @mutation_entry("the document release")
    def document_release(self, path: str, *, editor: str = "") -> dict[str, Any]:
        try:
            self.document_leases.release(path, editor=editor)
            return self.document_leases.view(path)
        except (ValueError, OSError) as exc:
            raise ApiError(400, str(exc)) from exc

    @mutation_entry("the document change notification")
    def document_changed(self, path: str) -> dict[str, Any]:
        try:
            self.document_leases.observe_change(path)
            return {"observed": path, "debounce_seconds": 1}
        except (ValueError, OSError) as exc:
            raise ApiError(400, str(exc)) from exc

    def documents(self) -> dict[str, Any]:
        return self.document_leases.view()

    # -- personal host registry -------------------------------------------
    def host_list(self) -> dict[str, Any]:
        return {"hosts": self.hosts.all()}

    def _workflow_readiness(self, profile_id: str) -> tuple[str, str]:
        """Check the compact surface a selected interactive profile can use.

        The generic L0 contract proves that the registry, macros, and default
        compact bundles agree.  The Model Tile must also expose when the
        *selected* profile intentionally narrows that surface too far to lead
        a normal project walk; otherwise the UI says ``walk ready`` and the
        first provider request discovers the mismatch.

        This is diagnostic only: it never broadens a profile, changes a
        session, or writes qualification evidence.  Non-lead profiles remain
        valid for their delegated roles, but are not interactive Lead
        surfaces.
        """
        outcome, detail = self._l0_contract_check()
        try:
            profile = self.profiles.get(profile_id)
        except (KeyError, ValueError):
            return "blocked", (f"selected agent profile {profile_id!r} is unavailable; "
                               "choose a Lead profile before starting a walk")
        if profile.role != "lead":
            return "blocked", (f"profile {profile.id!r} has role {profile.role!r}; "
                               "choose a Lead profile for an interactive research walk")
        from .agent_runtime import PROJECT_BOOTSTRAP_PURPOSES, required_bundle_actions, select_bundle
        for purpose in sorted(PROJECT_BOOTSTRAP_PURPOSES):
            required = required_bundle_actions("frame", purpose=purpose,
                                               project="", project_exists=False)
            offered = {spec.name for spec in select_bundle(
                "contribute", "frame", purpose=purpose, project="", project_exists=False,
                profile=profile)}
            missing = [name for name in required if name not in offered]
            if missing:
                return "blocked", (f"profile {profile.id!r} hides required Frame action "
                                   f"{missing[0]!r}; repair its allowed bundles or permission "
                                   "ceiling before starting a project walk")
        return outcome, detail

    def _passive_qualification(self, host_id: str, model: str, role: str) -> dict[str, Any]:
        """Inspect evidence without invalidating it or queuing paid work."""
        current = self._qualification_fingerprints(host_id, model, role)
        existing = self.qualifications.get(host_id, model, role)
        change = self.qualifications.route_change_kind(
            host_id=host_id, model_id=model, role=role,
            compatibility_fingerprint=current["compatibility"],
            behavior_fingerprint=current["behavior"])
        if existing is None:
            return {"role": role, "status": "experimental", "freshness": "missing", "fresh": False,
                    "invalidation": ""}
        freshness = "current" if existing.fresh() else "expired_or_missing"
        status, invalidation = existing.status, existing.invalidation
        if change == "hard":
            status, freshness = "stale", "hard_incompatible"
            invalidation = "hard compatibility fingerprint changed; run L0 then requalify"
        elif change == "soft":
            freshness = "advisory_stale"
            invalidation = "advisory stale behavior fingerprint; review before release use"
        return {"host_id": existing.host_id, "model_id": existing.model_id,
                "role": existing.role, "status": status,
                "updated_at": existing.updated_at, "expires_at": existing.expires_at,
                "invalidation": invalidation, "evidence_runs": existing.evidence_runs,
                "fresh": existing.fresh() and change != "hard", "freshness": freshness}

    def route_readiness(self, profile_id: str = "", session_id: str = "") -> dict[str, Any]:
        """Return compact, non-secret route evidence for the existing picker.

        This endpoint deliberately does not discover models or run probes: a
        tile opening must not make an endpoint request or a paid call.  It
        reflects only routes already selected, previously qualified, or
        shipped as release-lead candidates.  Model listing remains the host
        card's existing explicit action.
        """
        # Readiness enriches the existing picker; it must never make model
        # selection disappear because an internal diagnostic itself is
        # temporarily unavailable.  Qualification still fails closed through
        # the explicit L0 path, while the picker can show an honest warning
        # and let the person inspect or choose a different already-known
        # route.
        selected_profile = profile_id or str(self.settings.data.get("agent_profile") or "lead")
        try:
            outcome, detail = self._workflow_readiness(selected_profile)
        except Exception:  # noqa: BLE001 - diagnostic boundary, not execution
            outcome, detail = (
                "error",
                "Core workflow self-check is unavailable; route selection remains available.",
            )
        core = {"ok": outcome == "pass", "status": outcome, "detail": detail,
                "profile": selected_profile,
                "session": session_id}
        # Qualification evidence is role-specific at the runtime boundary
        # (``_require_profile_qualification`` uses ``profile.role``), not
        # keyed to a person-created profile id.  Keep readiness aligned with
        # that same lookup so a custom Lead profile does not incorrectly show
        # its already-qualified Lead route as experimental.
        try:
            qualification_role = self.profiles.get(selected_profile).role
        except (KeyError, ValueError):
            qualification_role = selected_profile
        candidates: dict[tuple[str, str], dict[str, str]] = {}

        def add_route(host_id: Any, model: Any, provider: Any = "") -> None:
            wanted_host, wanted_model = str(host_id or "").strip(), str(model or "").strip()
            if not wanted_host or not wanted_model:
                return
            candidates[(wanted_host, wanted_model)] = {
                "host_id": wanted_host, "model": wanted_model,
                "provider": str(provider or wanted_host),
            }

        stored_bindings = self.role_routes.raw()
        bindings = {role: self.role_routes.resolve(role, stored_bindings) for role in CHAT_ROLES}
        try:
            task_slot = self._profile_binding_role(self.profiles.get(selected_profile))
        except (KeyError, ValueError, ApiError):
            task_slot = ""
        task_binding = bindings.get(task_slot)
        for binding in bindings.values():
            if binding is not None and binding.source != "unconfigured":
                add_route(binding.host_id, binding.model_id)
        for route in self.settings.data.get("tiers") or []:
            if isinstance(route, dict):
                add_route(route.get("host_id") or route.get("provider"), route.get("model"),
                          route.get("provider") or route.get("host_id"))
        for row in self.qualifications.all_runs():
            add_route(row.host_id, row.model_id, row.host_id)
        for raw in release_leads().get("leads", []):
            if isinstance(raw, dict):
                add_route(raw.get("host_id") or raw.get("provider"), raw.get("model"), raw.get("provider"))

        routes: list[dict[str, Any]] = []
        for host_id, model in sorted(candidates):
            try:
                host = self.hosts.get(host_id)
                health = dict(host.health) if isinstance(host.health, dict) else {}
            except KeyError:
                host = None
                health = {"status": "unknown", "detail": "Host record is unavailable"}
            # A picker opening is a read, not a qualification operation.  In
            # particular, do not call ``qualification_status`` here: that
            # method intentionally refreshes stale evidence, runs L0, and
            # may queue L2/L3 work.  Surface a prospective stale state
            # instead; the normal explicit qualification action remains the
            # only path which mutates evidence or creates paid-work plans.
            by_role = {role: self._passive_qualification(host_id, model, role)
                       for role in dict.fromkeys((*CHAT_ROLES, qualification_role))}
            qualification = by_role[qualification_role]
            assigned = [binding for binding in bindings.values() if binding is not None and
                        binding.host_id == host_id and binding.model_id == model]
            binding_errors = {}
            for binding in assigned:
                if host is None:
                    binding_errors[binding.role] = "host unavailable"
                elif not host.enabled:
                    binding_errors[binding.role] = "host disabled"
                elif binding.protocol != host.protocol or binding.endpoint_fingerprint != host.endpoint_fingerprint:
                    binding_errors[binding.role] = "endpoint changed; review and select the route again"
            route_detail = str(qualification.get("invalidation") or health.get("detail") or "")
            row = {
                "host_id": host_id, "provider": host_id, "model": model,
                "role": qualification_role,
                "qualification": qualification,
                "qualification_by_role": by_role,
                "active_task": bool(task_binding and task_binding.host_id == host_id and
                                    task_binding.model_id == model),
                "task_profile": selected_profile,
                "bound_roles": [binding.role for binding in assigned],
                "binding_errors": binding_errors,
                "host_enabled": host.enabled if host is not None else False,
                "freshness": qualification.get("freshness", "missing"),
                "host_health": health or {"status": "unknown", "detail": "Host has not been tested"},
                "core_workflow": {"ok": core["ok"], "status": core["status"], "detail": core["detail"]},
                # The live fixture preflight is intentionally owned by the
                # evaluator.  Never claim it passed merely because the model
                # picker opened; the UI renders this honestly as unchecked.
                "fixture_preflight": {"ok": None, "status": "not_run",
                                        "detail": "Run an evaluation fixture preflight before paid walks."},
                "detail": route_detail,
            }
            routes.append(row)
            # The chat picker retains legacy provider keys while settings and
            # stored tiers use the seeded Host id.  Include an alias row so
            # existing cards receive readiness without changing selection.
            if host_id.startswith("preset-"):
                routes.append({**row, "host_id": host_id[len("preset-"):],
                               "provider": host_id[len("preset-"):]})
        # A pack that failed to load leaves every route ``unknown``; say why
        # here rather than letting reviewed routes quietly look unreviewed.
        return {"core": core, "routes": routes,
                "bindings": {role: binding.public() if binding is not None else None
                             for role, binding in bindings.items()},
                "expectation_pack": self.invocation_runtime.expectations.status()}

    def _release_contract(self, host_id: str) -> dict[str, Any]:
        """The public route facts a bundled L3 result is allowed to cover.

        Secret source and a user's key are intentionally not part of this
        release comparison.  Their account is tested separately by L1; the
        release record instead proves an exact provider endpoint/model and
        Core/tool/prompt contract.
        """
        try:
            host = self.hosts.get(host_id)
            endpoint = {"protocol": host.protocol, "base_url": host.base_url,
                        "auth_ref": host.auth_ref}
            fingerprint = host.endpoint_fingerprint
        except KeyError:
            preset = PRESETS.get(host_id, {})
            endpoint = {"protocol": str(preset.get("protocol") or ""),
                        "base_url": str(preset.get("base_url") or ""),
                        "auth_ref": str(preset.get("key_env") or "")}
            fingerprint = endpoint_fingerprint(endpoint)
        return {"core_version": __version__, "protocol_version": PROTOCOL_VERSION,
                "tool_contract_version": RELEASE_TOOL_CONTRACT_VERSION,
                "prompt_contract_version": RELEASE_PROMPT_CONTRACT_VERSION,
                "endpoint": endpoint, "endpoint_fingerprint": fingerprint}

    def release_lead_options(self) -> dict[str, Any]:
        """First-run choices and their next safe action, never provider keys.

        Stable releases return two `verified_release` candidates.  A source
        checkout can honestly show pending candidates too, but labels them
        unavailable rather than implying a fictional qualification.
        """
        manifest = release_leads()
        options: list[dict[str, Any]] = []
        for raw in manifest.get("leads", []):
            if not isinstance(raw, dict):
                continue
            host_id = str(raw.get("host_id") or raw.get("provider") or "")
            model = str(raw.get("model") or "")
            contract = self._release_contract(host_id)
            lead, reason = release_lead_for_route(host_id, model, contract=contract,
                                                   role="lead", manifest=manifest)
            probe = None
            if lead is not None:
                current = self._qualification_fingerprints(host_id, model, "lead")
                self._refresh_qualification_route(host_id, model, "lead", current)
                probe = self.qualifications.matching_l1_probe(
                    host_id=host_id, model_id=model, role="lead",
                    compatibility_fingerprint=current["compatibility"],
                    observed_model=str(lead.get("model_version") or ""),
                )
            try:
                key = self.host_key_status(host_id)
            except ApiError:
                key = {"needed": True, "saved": False}
            try:
                l1_plan = self.qualification_plan(host_id, model, "lead", "L1") \
                    if host_id and model else None
            except ApiError:
                l1_plan = None
            options.append({"id": raw.get("id", ""), "provider": raw.get("provider", ""),
                            "host_id": host_id, "model": model,
                            "qualification": "verified_release" if lead is not None and probe is not None
                            else ("release_probe_required" if lead is not None
                                  else str(raw.get("qualification") or "pending_release_ci")),
                            "release_qualified": lead is not None,
                            "available": lead is not None,
                            "account_probe": None if probe is None else {
                                "id": probe.id, "at": probe.at, "observed_model": probe.observed_model},
                            "reason": reason or ("run the account L1 probe after entering your key"
                                                  if probe is None and lead is not None
                                                  else "account L1 probe passed" if lead is not None else ""),
                            "key": key,
                            "l1_plan": l1_plan})
        return {"integrity_valid": bool(manifest.get("integrity_valid")),
                "setup_required": not bool(self.settings.data.get("tiers")) and bool(options),
                "choices": options}

    @mutation_entry("the release-lead selection")
    def select_release_lead(self, lead_id: str, *, key: str = "", overwrite: bool = False,
                            checkpoint_id: str = "") -> dict[str, Any]:
        """Complete the explicit first-run hosted-lead path.

        The bundled L3 record is only a release claim; it does not grant a
        person's account access.  This method therefore verifies the exact
        signed row before saving an optional personal key, creates/reuses the
        visible L1-spend checkpoint, and selects the route only after that
        account's tool-call probe observes the expected exact model.  Pending
        development candidates cannot pass this path.
        """
        wanted = str(lead_id or "").strip()
        manifest = release_leads()
        raw = next((row for row in manifest.get("leads", [])
                    if isinstance(row, dict) and str(row.get("id") or "") == wanted), None)
        if raw is None:
            raise ApiError(404, "no bundled release lead has that id")
        host_id = str(raw.get("host_id") or raw.get("provider") or "")
        model = str(raw.get("model") or "")
        if not host_id or not model:
            raise ApiError(409, "bundled release lead has no usable route")
        contract = self._release_contract(host_id)
        lead, reason = release_lead_for_route(host_id, model, contract=contract,
                                               role="lead", manifest=manifest)
        if lead is None or str(lead.get("id") or "") != wanted:
            raise ApiError(409, "bundled lead is not currently verified release evidence",
                           reason=reason or "release lead is unavailable")
        try:
            host = self.hosts.get(host_id)
        except KeyError as exc:
            raise ApiError(409, f"bundled lead refers to an unavailable host: {host_id}") from exc
        if key.strip():
            self.host_save_key(host_id, key, overwrite=overwrite)
        elif self.host_key_status(host_id).get("needed") and not self.host_key_status(host_id).get("saved"):
            raise ApiError(409, f"enter a key for {host.display_name} before the account probe")

        # L1 is deliberately not auto-approved: first-run selection shows
        # its cost/endpoint consequence in a real checkpoint.  The browser
        # resolves that row and repeats this id with its checkpoint id.
        probe = self.run_qualification(host_id, model, "lead", "L1", False,
                                       scenario=f"release:{wanted}", checkpoint_id=checkpoint_id)
        if probe.get("run", {}).get("outcome") != "pass":
            return {"selected": False, "lead": wanted, "probe": probe,
                    "reason": "the account L1 tool-call probe did not pass; no route was selected"}
        status = self.lead_status([{"host_id": host_id, "model": model}])
        if status.get("status") != "eligible":
            return {"selected": False, "lead": wanted, "probe": probe, "lead_status": status,
                    "reason": "the account probe did not match current release evidence"}
        selected = self.set_lead({"host_id": host_id, "model": model})
        self.hub.publish({"type": "release_lead_selected", "lead": wanted,
                          "host_id": host_id, "model": model})
        return {"selected": True, "lead": wanted, "probe": probe, "tiers": selected["tiers"],
                "lead_status": selected["lead"]}

    @mutation_entry("the host update")
    def host_upsert(self, row: Any) -> dict[str, Any]:
        if not isinstance(row, dict):
            raise ApiError(400, "host is a JSON object")
        try:
            saved = self.hosts.upsert(row)
            auth_ref = self.hosts.get(str(saved["id"])).auth_ref
            if auth_ref:
                self.keys.register_ref(auth_ref)
            return saved
        except HostFullRecordError as exc:
            raise ApiError(400, "host_requires_full_record", missing_fields=exc.missing_fields,
                           detail=str(exc)) from exc
        except (ValueError, TypeError) as exc:
            raise ApiError(400, str(exc)) from exc

    @mutation_entry("the host controls update")
    def host_update_controls(self, row: Any) -> dict[str, Any]:
        """Apply the small, non-identity host control surface.

        ``POST /api/hosts`` remains a complete-record replacement for
        compatibility.  This separate route is intentionally the only place
        a popup/control can send a partial host row.
        """
        if not isinstance(row, dict):
            raise ApiError(400, "host controls are a JSON object")
        try:
            return self.hosts.update_controls(row)
        except KeyError as exc:
            raise ApiError(404, str(exc)) from exc
        except (ValueError, TypeError) as exc:
            raise ApiError(400, str(exc)) from exc

    @mutation_entry("the host removal")
    def host_remove(self, host_id: str) -> dict[str, Any]:
        try:
            self.hosts.remove(host_id)
            return {"removed": host_id}
        except (KeyError, ValueError) as exc:
            raise ApiError(400, str(exc)) from exc

    def host_key_status(self, host_id: str) -> dict[str, Any]:
        try:
            host = self.hosts.get(host_id)
        except KeyError as exc:
            raise ApiError(404, str(exc)) from exc
        return self.keys.status_ref(host.auth_ref, label=host.display_name)

    @mutation_entry("the host key update")
    def host_save_key(self, host_id: str, key: str, overwrite: bool = False) -> dict[str, Any]:
        try:
            host = self.hosts.get(host_id)
        except KeyError as exc:
            raise ApiError(404, str(exc)) from exc
        if not host.auth_ref:
            raise ApiError(400, "this host does not require a key")
        before = self.keys.status_ref(host.auth_ref, label=host.display_name)
        if before.get("saved") and not overwrite:
            raise ApiError(409, "a key is already saved", confirm=(
                f"Replace the saved key for {host.display_name}?"))
        try:
            return self.keys.save_ref(host.auth_ref, key, label=host.display_name)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc
        except PermissionError as exc:
            raise ApiError(409, str(exc), managed_by="obsidian") from exc
        except OSError as exc:
            raise ApiError(503, f"could not save the key: {exc}") from exc

    @mutation_entry("the host test")
    def host_test(self, host_id: str, model: str = "") -> dict[str, Any]:
        try:
            host = self.hosts.get(host_id)
            provider = self._configured_provider({"host_id": host_id, "model": model})
            if provider is None:
                raise ProviderError("not configured")
            checked = provider.check()
            health = self.hosts.mark_health(host_id, ok=bool(checked.get("ok")),
                                            detail=str(checked.get("error") or checked.get("status") or ""),
                                            model=model)
            self.hub.publish({"type": "route_health_changed", "host_id": host_id,
                              "model": model, "health": health.get("health", {})})
            return {"host": host.public(), "check": checked}
        except (KeyError, ProviderError) as exc:
            try:
                self.hosts.mark_health(host_id, ok=False, detail=str(exc), model=model)
            except (KeyError, OSError):
                pass
            raise ApiError(400, str(exc)) from exc

    # -- tiered qualification ----------------------------------------------
    def _role_tools(self, role: str) -> frozenset[str] | None:
        """The tools a role's bundles can offer, or None when they are chosen per phase (or the
        role is unknown): then the whole registry is its contract."""
        from .agent_runtime import BUNDLES
        try:
            bundles = list(self.profiles.get(role).allowed_bundles or [])
        except (KeyError, ValueError, AttributeError):
            return None
        names: set[str] = set()
        for bundle in bundles:
            row = BUNDLES.get(bundle)
            if row is None or not row.names:
                return None
            names.update(row.names)
        return frozenset(names) if names else None

    def _qualification_fingerprints(self, host_id: str, model: str, role: str) -> dict[str, str]:
        """Dependency evidence for a route, split into hard and soft inputs."""
        from .agent_runtime import BUNDLES, MACROS
        try:
            host = self.hosts.get(host_id)
            endpoint = {"protocol": host.protocol, "fingerprint": host.endpoint_fingerprint}
        except KeyError:
            # Legacy provider routes remain supported through 2.x; their
            # preset is a stable endpoint dependency too.
            preset = PRESETS.get(host_id, {})
            endpoint = {"protocol": preset.get("protocol", ""), "base_url": preset.get("base_url", "")}
        try:
            profile = self.profiles.get(role).public()
        except (KeyError, ValueError):
            profile = {"id": role}
        # Only the tools this role can be offered are part of its wire contract. Every tool was,
        # so any change to any tool (a new argument on staging_decide) re-marked the Clerk,
        # Scribe and helper unscreened, though they never see those tools, and their drafts
        # queued until someone re-ran qualification (2026-11-19, ACCEPT-02). A role whose
        # bundles are chosen by phase (the Lead) keeps the whole registry.
        reachable = self._role_tools(role)
        schemas = [{"name": spec.name, "tier": spec.tier, "effect": spec.effect,
                    "schema": spec.json_schema()}
                   for spec in sorted(REGISTRY.for_tier("curate"), key=lambda x: x.name)
                   if reachable is None or spec.name in reachable]
        # The adapter and the exact model expectation are part of the wire /
        # parser contract, not presentation metadata.  A changed adapter ABI,
        # protocol renderer, endpoint identity, or exact capability record
        # therefore produces a hard qualification fingerprint.  Do this
        # passively: constructing a configured provider reads no secret and
        # does not discover models or make a paid probe.
        adapter_contract: dict[str, Any] = {
            "id": "unresolved", "version": "", "abi": 0, "protocol": "",
            "expectation_id": "", "expectation_fingerprint": "", "expectation_status": "unreviewed",
        }
        try:
            provider = self._configured_provider({"host_id": host_id, "model": model})
            if provider is not None:
                summary = self.invocation_runtime.adapter_summary(provider, model_id=model)
                expected = summary.get("expectation") if isinstance(summary.get("expectation"), dict) else {}
                adapter_contract = {
                    "id": str(summary.get("id") or ""),
                    "version": str(summary.get("version") or ""),
                    "abi": int(summary.get("abi") or 0),
                    "protocol": str(summary.get("protocol") or ""),
                    "expectation_id": str(expected.get("id") or ""),
                    "expectation_fingerprint": str(expected.get("fingerprint") or ""),
                    "expectation_status": str(expected.get("status") or "unreviewed"),
                }
        except (KeyError, ProviderError, ValueError):
            # Legacy/malformed routes are still fingerprinted from their
            # endpoint/model below.  Their unresolved adapter state cannot
            # masquerade as compatible evidence.
            pass
        return fingerprints(
            protocol=PROTOCOL_VERSION, tool_schema=schemas,
            response_contract={
                "tool_call_id": "string", "arguments": "object",
                "adapter_contract": adapter_contract,
                "l1_probe": {
                    "version": L1_PROBE_CONTRACT_VERSION,
                    "calls": "exactly_one:librarian_probe",
                    "arguments": {"ok": True},
                    "returned_model": "exact_requested_model",
                },
            },
            endpoint=endpoint, model=model,
            security_policy={"registry": "closed", "no_silent_failover": True,
                             "secret_source": self.secret_source},
            prompt_bundle={"loop_base": "v2", "reply_length": self.settings.data.get("reply_length", "")},
            profile=profile,
            bundle={name: list(row.names) for name, row in BUNDLES.items()},
            macros={name: {"version": row.version, "steps": [step.tool for step in row.steps]}
                    for name, row in MACROS.items()})

    @staticmethod
    def _l0_contract_check() -> tuple[str, str]:
        """Run the deterministic side of qualification without a model call."""
        from .agent_runtime import (MACROS, PROJECT_BOOTSTRAP_PURPOSES,
                                    required_bundle_actions, select_bundle)
        failures = [spec.name for spec in REGISTRY.for_tier("curate")
                    if spec.json_schema().get("type") != "object"]
        failures += [f"macro:{macro.id}:{step.tool}" for macro in MACROS.values()
                     for step in macro.steps if step.tool not in REGISTRY]
        # Exercise the same state-aware overlay that a serial model turn sees.
        # The static bundle table alone is not enough: ``open_session`` moves
        # an add-project walk into Frame before its next model request.
        for purpose in sorted(PROJECT_BOOTSTRAP_PURPOSES):
            required = required_bundle_actions("frame", purpose=purpose,
                                               project="", project_exists=False)
            offered = {spec.name for spec in select_bundle(
                "contribute", "frame", purpose=purpose, project="", project_exists=False)}
            failures += [f"bundle:{purpose}:frame:{name}" for name in required if name not in offered]
        return (("pass", "deterministic registry and macro contract checks passed")
                if not failures else ("fail", ", ".join(failures)))

    def _record_l0(self, host_id: str, model: str, role: str, fingerprints_row: dict[str, str],
                   *, scenario: str = "default") -> dict[str, Any]:
        """Persist one deterministic run for a specific dependency fingerprint."""
        if self.qualifications.has_run(
                host_id=host_id, model_id=model, role=role, level="L0",
                compatibility_fingerprint=fingerprints_row["compatibility"],
                behavior_fingerprint=fingerprints_row["behavior"], scenario=scenario):
            rows = [row for row in self.qualifications.all_runs()
                    if (row.host_id, row.model_id, row.role, row.level, row.scenario,
                        row.compatibility_fingerprint, row.behavior_fingerprint) ==
                    (host_id, model, role, "L0", scenario,
                     fingerprints_row["compatibility"], fingerprints_row["behavior"])]
            return max(rows, key=lambda row: row.at).__dict__
        outcome, detail = self._l0_contract_check()
        run = self.qualifications.record(
            host_id=host_id, model_id=model, role=role, level="L0", outcome=outcome,
            compatibility_fingerprint=fingerprints_row["compatibility"],
            behavior_fingerprint=fingerprints_row["behavior"], detail=detail, scenario=scenario)
        return run.__dict__

    def _refresh_qualification_route(self, host_id: str, model: str, role: str,
                                     fingerprints_row: dict[str, str] | None = None) -> tuple[Any, dict[str, Any] | None]:
        """Invalidate a route and make the resulting requalification actionable.

        Hard protocol/schema/endpoint/model/security changes immediately
        remove verified selection, run L0, and create dormant L2/L3 plans.
        Soft prompt/macro/profile changes retain selectability with an
        advisory marker, run L0, and queue the cheaper L2 review.  Queuing is
        not execution: paid work still requires the UI spend checkpoint and
        an artifact-bearing evaluator result.
        """
        current = fingerprints_row or self._qualification_fingerprints(host_id, model, role)
        kind = self.qualifications.route_change_kind(
            host_id=host_id, model_id=model, role=role,
            compatibility_fingerprint=current["compatibility"],
            behavior_fingerprint=current["behavior"])
        q = self.qualifications.invalidate_route(
            host_id=host_id, model_id=model, role=role,
            compatibility_fingerprint=current["compatibility"],
            behavior_fingerprint=current["behavior"])
        self.evaluation_jobs.invalidate_route(
            host_id=host_id, model_id=model, role=role,
            compatibility_fingerprint=current["compatibility"],
            behavior_fingerprint=current["behavior"])
        if not kind or q is None:
            return q, None

        scenario = f"invalidation:{kind}:{current['compatibility'][:10]}:{current['behavior'][:10]}"
        l0 = self._record_l0(host_id, model, role, current, scenario=scenario)
        levels = ("L1", "L2", "L3") if kind == "hard" else ("L2",)
        queued: list[dict[str, Any]] = []
        for level in levels:
            if level == "L1":
                # An L1 is a provider call, so it remains an explicit
                # checkpointed action rather than a background cost.
                continue
            plan = self.qualification_plan(host_id, model, role, level)
            existing = self.evaluation_jobs.pending_for(
                host_id=host_id, model_id=model, role=role, level=level,
                compatibility_fingerprint=current["compatibility"],
                behavior_fingerprint=current["behavior"], scenario=scenario)
            job = existing or self.evaluation_jobs.create(plan, scenario=scenario)
            if existing is None:
                job = self.evaluation_jobs.mark_automatic(job, kind=kind)
            queued.append(job.public())

        # ``record`` derives a new Qualification row from the L0 result.  Put
        # the reason back on that current row so every adapter sees the
        # actionable distinction rather than a mysterious status downgrade.
        refreshed = self.qualifications.get(host_id, model, role)
        if refreshed is not None:
            q = self.qualifications.annotate_route(
                host_id=host_id, model_id=model, role=role, invalidation=(
                f"{'hard compatibility' if kind == 'hard' else 'advisory_stale: behavior'} "
                f"fingerprint changed; L0 {l0.get('outcome')}; "
                f"{'L1–L3' if kind == 'hard' else 'L2'} requalification queued"))
        event = {"kind": kind, "l0": l0, "required_levels": list(levels),
                 "queued_jobs": queued,
                 "paid_work": "not started; approve a spend checkpoint before evaluation"}
        self.hub.publish({"type": "qualification_requalification_queued", "host_id": host_id,
                          "model": model, "role": role, **event})
        return q, event

    def qualification_plan(self, host_id: str, model: str, role: str = "lead",
                           level: str = "L1") -> dict[str, Any]:
        if level not in EVALUATION_LEVELS:
            raise ApiError(400, f"level is one of {EVALUATION_LEVELS}")
        try:
            host = self.hosts.get(host_id)
        except KeyError as exc:
            # Legacy tiers still name provider presets directly through 2.x.
            # They are not editable HostRegistry records, but their stable
            # endpoint is sufficient for a transparent qualification plan.
            preset = PRESETS.get(host_id)
            if preset is None:
                raise ApiError(404, str(exc)) from exc
            try:
                host = Host(id=host_id, display_name=host_id.capitalize(),
                            protocol=str(preset.get("protocol") or "openai"),
                            base_url=str(preset.get("base_url") or "https://api.openai.com/v1"),
                            auth_ref=str(preset.get("key_env") or ""), seeded=True).normalise()
            except ValueError as host_error:
                raise ApiError(400, str(host_error)) from host_error
        if not model.strip():
            raise ApiError(400, "model is required")
        counts = {"L0": 1, "L1": 1, "L2": 3, "L3": 5}
        # This is deliberately an estimate, not invented pricing.  Providers
        # differ and can change pricing; a host may later supply a rate card.
        return {"host_id": host_id, "model": model, "role": role, "level": level,
                "runs": counts[level], "estimated_minutes": {"L0": 0, "L1": 1,
                                                                 "L2": 8, "L3": 90}[level],
                "estimated_cost_usd": None,
                "requires_spend_confirmation": level != "L0",
                "resumable": level in ("L2", "L3"),
                "host": host.public(), "fingerprints": self._qualification_fingerprints(host_id, model, role)}

    def qualification_status(self, host_id: str, model: str, role: str = "lead") -> dict[str, Any]:
        current = self._qualification_fingerprints(host_id, model, role)
        q, requalification = self._refresh_qualification_route(host_id, model, role, current)
        rows = self.qualifications.runs_for(host_id, model, role)
        return {"qualification": None if q is None else {
                    "host_id": q.host_id, "model_id": q.model_id, "role": q.role,
                    "status": q.status, "updated_at": q.updated_at,
                    "expires_at": q.expires_at, "invalidation": q.invalidation,
                    "evidence_runs": q.evidence_runs,
                    "fresh": q.fresh(),
                    "freshness": "current" if q.fresh() else "expired_or_missing"},
                "runs": [r.__dict__ for r in sorted(rows, key=lambda r: r.at, reverse=True)],
                "jobs": self.evaluation_jobs.list(host_id=host_id, model_id=model, role=role),
                "requalification": requalification,
                "fingerprints": current}

    def _evaluation_spend_checkpoint(self, plan: dict[str, Any], *, confirm_spend: bool,
                                     checkpoint_id: str = "") -> None:
        """Turn paid-evaluation consent into a durable UI decision.

        The old ``confirm_spend`` bool remains a 2.x compatibility shim for
        scripts and older adapters. It now writes the same approved checkpoint
        that Browser/Obsidian UI resolves explicitly, rather than leaving a
        policy sentence for a model or caller to infer.
        """
        fingerprint = str((plan.get("fingerprints") or {}).get("compatibility") or "")
        scope = "evaluation:" + hashlib.sha256(json.dumps({
            "host": plan.get("host_id"), "model": plan.get("model"), "role": plan.get("role"),
            "level": plan.get("level"), "compatibility": fingerprint,
        }, sort_keys=True).encode("utf-8")).hexdigest()[:20]
        approved = False
        if checkpoint_id:
            try:
                row = self.checkpoints.get(checkpoint_id)
                approved = row.get("type") == "evaluation_spend" and row.get("scope") == scope and \
                    row.get("resolution") == "approve" and not row.get("expired")
            except (KeyError, ValueError):
                approved = False
        if approved:
            return
        create = lambda: self.checkpoints.ensure(
            "evaluation_spend", scope,
            evidence={"plan": {key: value for key, value in plan.items() if key != "host"},
                      "consequence": "This may make paid provider calls; the run remains resumable."},
            choices=["approve", "cancel"], default="cancel", requester="person")
        row = self._serialized("evaluation-spend", create)
        if confirm_spend:
            # A legacy explicit confirmation is a person action too. Persist
            # it as an ordinary resolution so audit/UI tools see the decision.
            if not row.get("resolution"):
                row = self._serialized("evaluation-spend",
                                       lambda: self.checkpoints.resolve(row["id"], "approve"))
            self.hub.publish({"type": "checkpoint_resolved", "checkpoint": row})
            return
        self.hub.publish({"type": "checkpoint_created", "checkpoint": row})
        raise ApiError(409, "confirm evaluation spend", plan=plan,
                       checkpoint="evaluation_spend", checkpoint_record=row)

    @mutation_entry("the qualification run")
    def run_qualification(self, host_id: str, model: str, role: str = "lead",
                          level: str = "L0", confirm_spend: bool = False,
                          scenario: str = "default", checkpoint_id: str = "",
                          invocation_runtime: Any = None,
                          approved_mandate: bool = False) -> dict[str, Any]:
        """Run the low-cost qualification tiers synchronously.

        L0 is deterministic and suitable for every CI change.  L1 is one real
        endpoint/tool probe and needs an explicit spend choice.  L2/L3 create
        a durable, budget-confirmed plan rather than hiding a long paid walk
        behind an HTTP request.  A local evaluator or release CI advances the
        plan only by submitting an artifact-backed observed result.
        """
        plan = self.qualification_plan(host_id, model, role, level)
        if level in ("L2", "L3"):
            self._evaluation_spend_checkpoint(plan, confirm_spend=confirm_spend,
                                              checkpoint_id=checkpoint_id)
            try:
                job = self.evaluation_jobs.create(plan, scenario=scenario)
            except ValueError as exc:
                raise ApiError(400, str(exc)) from exc
            result = {"queued": True, "status": "queued", "plan": plan, "job": job.public(),
                      "detail": "No model call has started. Submit each artifact-backed evaluator "
                                "result to advance this resumable job."}
            self.hub.publish({"type": "qualification_job_queued", "job": job.public()})
            return result
        if level != "L0" and not approved_mandate:
            self._evaluation_spend_checkpoint(plan, confirm_spend=confirm_spend,
                                              checkpoint_id=checkpoint_id)
        if approved_mandate and invocation_runtime is None:
            raise ValueError("an approved work mandate requires its budgeted invocation runtime")
        fps = plan["fingerprints"]
        if level == "L0":
            run = self._record_l0(host_id, model, role, fps)
            return {"run": run, "status": self.qualification_status(host_id, model, role)}
        started = time.monotonic()
        invocation_runtime = invocation_runtime or self.invocation_runtime
        observed_model = ""
        probe_validation: dict[str, Any] = {
            "contract_version": L1_PROBE_CONTRACT_VERSION,
            "passed": False,
            "checks": {},
            "failure_codes": ["not_run"],
            "requested_model": model,
            "observed_model": "",
        }
        try:
            provider = self._configured_provider({"host_id": host_id, "model": model})
            if provider is None:
                raise ProviderError("host is not configured")
            probe_tools = [ToolDef("librarian_probe", "Return a small probe object.",
                                   {"type": "object", "properties": {"ok": {"type": "boolean"}},
                                    "required": ["ok"], "additionalProperties": False})]
            # One prompt for both steps; the second replays the first exactly
            # as the agent loop does (ADAPT-07).
            probe_prompt = [{"role": "user", "content": (
                'Call librarian_probe with {"ok": true}. When you receive its result, '
                "reply in plain text with the token it returns.")}]
            probe_payload = InvocationPayload.from_legacy(
                "You are a qualification probe.", probe_prompt, probe_tools,
                max_tokens=L1_TOOL_STEP_TOKENS, temperature=0)
            probe_scope = InvocationScope(
                role=role,
                task=TaskContract(id="l1-tool-probe", kind="qualification",
                                  interaction="qualification_probe",
                                  required_capabilities=frozenset({"tool_use"})),
                behavior_mode="provider_default")
            reply = invocation_runtime.invoke(provider, probe_payload, scope=probe_scope)
            observed_model = str(reply.model or "")
            probe_validation = validate_l1_probe(reply, model)
            if probe_validation["passed"]:
                # A one-shot proposal is not enough for tool work: send the
                # tool result back and require a final answer that uses it.
                continuation_payload = InvocationPayload.from_legacy(
                    "You are a qualification probe.", continuation_messages(probe_prompt, reply),
                    probe_tools, max_tokens=L1_ANSWER_STEP_TOKENS, temperature=0)
                continuation_scope = InvocationScope(
                    role=role,
                    task=TaskContract(id="l1-tool-continuation", kind="qualification",
                                      interaction="qualification_probe",
                                      required_capabilities=frozenset({"tool_use"})),
                    behavior_mode="provider_default")
                final_reply = invocation_runtime.invoke(provider, continuation_payload,
                                                        scope=continuation_scope)
                sent = (getattr(final_reply, "effective_request", None) or {}).get("reasoning_content_sent")
                continuation = validate_l1_continuation(reply, final_reply, model, reasoning_sent=sent)
                probe_validation["continuation"] = continuation
                probe_validation["passed"] = bool(probe_validation["passed"] and continuation["passed"])
                probe_validation["failure_codes"] = list(probe_validation["failure_codes"]) + [
                    f"continuation_{code}" for code in continuation["failure_codes"]]
            else:
                probe_validation["continuation"] = {"passed": False, "failure_codes": ["not_run"],
                                                    "checks": {}}
            good = bool(probe_validation["passed"])
            outcome = "pass" if good else "fail"
            detail = ("strict tool continuation probe passed" if good else
                      "strict tool continuation probe failed: " +
                      ", ".join(probe_validation["failure_codes"]))
            health = self.hosts.mark_health(host_id, ok=good, detail=detail, model=model)
            self.hub.publish({"type": "route_health_changed", "host_id": host_id,
                              "model": model, "health": health.get("health", {})})
        except ModelIdentityMismatchError as exc:
            # The invocation runtime has already blocked this reply from any
            # Loop/tool surface.  L1 is the one controlled observer allowed
            # to inspect the live normalized reply so it can retain exact
            # requested/observed evidence rather than reducing a route drift
            # to an unhelpful generic transport failure.
            observed_model = exc.result.observed_model
            if exc.reply is not None:
                probe_validation = validate_l1_probe(exc.reply, model)
            else:
                probe_validation = {
                    "contract_version": L1_PROBE_CONTRACT_VERSION,
                    "passed": False,
                    "checks": {"returned_model": False},
                    "failure_codes": ["returned_model_mismatch"],
                    "requested_model": model,
                    "observed_model": observed_model,
                }
            outcome = "fail"
            detail = "strict tool-call probe failed: " + ", ".join(
                probe_validation["failure_codes"])
            try:
                health = self.hosts.mark_health(host_id, ok=False, detail=detail, model=model)
                self.hub.publish({"type": "route_health_changed", "host_id": host_id,
                                  "model": model, "health": health.get("health", {})})
            except (KeyError, OSError):
                pass
        except ProviderError as exc:
            outcome, detail = "unavailable", str(exc)[:500]
            probe_validation = {
                "contract_version": L1_PROBE_CONTRACT_VERSION,
                "passed": False,
                "checks": {},
                "failure_codes": ["provider_unavailable"],
                "requested_model": model,
                "observed_model": observed_model,
            }
            try:
                health = self.hosts.mark_health(host_id, ok=False, detail=detail, model=model)
                self.hub.publish({"type": "route_health_changed", "host_id": host_id,
                                  "model": model, "health": health.get("health", {})})
            except (KeyError, OSError):
                pass
        run = self.qualifications.record(host_id=host_id, model_id=model, role=role, level="L1",
                                         outcome=outcome, compatibility_fingerprint=fps["compatibility"],
                                         behavior_fingerprint=fps["behavior"],
                                         duration_ms=round((time.monotonic() - started) * 1000),
                                         detail=detail, observed_model=observed_model,
                                         probe_validation=probe_validation, scenario=scenario)
        return {"run": run.__dict__, "status": self.qualification_status(host_id, model, role)}

    def qualification_jobs(self, host_id: str = "", model: str = "", role: str = "") -> dict[str, Any]:
        return {"jobs": self.evaluation_jobs.list(host_id=host_id, model_id=model, role=role)}

    def _qualification_job_current(self, job_id: str) -> tuple[Any, dict[str, str]]:
        """Load a job and reject it if the current hard contract changed."""
        try:
            job = self.evaluation_jobs.get(job_id)
        except KeyError as exc:
            raise ApiError(404, str(exc)) from exc
        current = self._qualification_fingerprints(job.host_id, job.model_id, job.role)
        self._refresh_qualification_route(job.host_id, job.model_id, job.role, current)
        return job, current

    @mutation_entry("the qualification pause")
    def pause_qualification_job(self, job_id: str, reason: str = "") -> dict[str, Any]:
        self._qualification_job_current(job_id)
        try:
            job = self.evaluation_jobs.pause(job_id, reason or "paused by person")
        except ValueError as exc:
            raise ApiError(409, str(exc)) from exc
        self.hub.publish({"type": "qualification_job_paused", "job": job.public()})
        return {"job": job.public()}

    @mutation_entry("the qualification resume")
    def resume_qualification_job(self, job_id: str) -> dict[str, Any]:
        self._qualification_job_current(job_id)
        try:
            job = self.evaluation_jobs.resume(job_id)
        except ValueError as exc:
            raise ApiError(409, str(exc)) from exc
        self.hub.publish({"type": "qualification_job_resumed", "job": job.public()})
        return {"job": job.public()}

    @mutation_entry("the qualification cancellation")
    def cancel_qualification_job(self, job_id: str, reason: str = "") -> dict[str, Any]:
        try:
            job = self.evaluation_jobs.cancel(job_id, reason or "cancelled by person")
        except KeyError as exc:
            raise ApiError(404, str(exc)) from exc
        except ValueError as exc:
            raise ApiError(409, str(exc)) from exc
        self.hub.publish({"type": "qualification_job_cancelled", "job": job.public()})
        return {"job": job.public()}

    @mutation_entry("the qualification result")
    def record_qualification_job_result(self, job_id: str, *, outcome: str, artifact: str,
                                         detail: str = "", duration_ms: int = 0,
                                         cost_usd: float = 0.0) -> dict[str, Any]:
        """Attach one real L2/L3 evaluator outcome to a queued job.

        This endpoint does not execute or simulate a golden walk.  It is the
        hand-off from a local evaluator/CI harness after it has produced a
        durable artifact.  Passing and failing results need an artifact so a
        future qualification review can inspect the observed work.
        """
        if outcome not in ("pass", "fail", "unavailable", "cancelled"):
            raise ApiError(400, "outcome is pass, fail, unavailable or cancelled")
        if outcome in ("pass", "fail") and not str(artifact).strip():
            raise ApiError(400, "pass/fail evaluator results require an artifact reference")
        job, current = self._qualification_job_current(job_id)
        try:
            job = self.evaluation_jobs.begin_result(
                job_id, compatibility_fingerprint=current["compatibility"])
        except ValueError as exc:
            raise ApiError(409, str(exc)) from exc
        try:
            run = self.qualifications.record(
                host_id=job.host_id, model_id=job.model_id, role=job.role, level=job.level,
                outcome=outcome, compatibility_fingerprint=job.compatibility_fingerprint,
                behavior_fingerprint=job.behavior_fingerprint, scenario=job.scenario,
                duration_ms=duration_ms, cost_usd=cost_usd, detail=detail, artifact=artifact)
            job = self.evaluation_jobs.finish_result(job_id, run.id, outcome=outcome,
                                                      detail=detail or f"{outcome} result recorded")
        except (OSError, ValueError) as exc:
            # The result slot is intentionally made resumable after a local
            # persistence error instead of looking as though it completed.
            try:
                self.evaluation_jobs.pause(job_id, f"could not persist evaluator result: {exc}")
            except (KeyError, ValueError):
                pass
            raise ApiError(503, f"could not persist evaluator result: {exc}") from exc
        status = self.qualification_status(job.host_id, job.model_id, job.role)
        self.hub.publish({"type": "qualification_job_result", "job": job.public(),
                          "run": run.__dict__})
        return {"job": job.public(), "run": run.__dict__, "status": status}

    # -- profiles and UI checkpoints --------------------------------------
    def _active_agent_profile(self) -> Any:
        """Return the vault's selected agent profile or fail closed.

        Settings can be edited outside the browser, so a missing/deleted
        profile is not silently replaced with the broader legacy behaviour.
        A person can pick ``lead`` explicitly to recover it through the
        ordinary settings endpoint.
        """
        profile_id = str(self.settings.data.get("agent_profile") or "lead")
        try:
            return self.profiles.get(profile_id)
        except (KeyError, ValueError) as exc:
            raise ApiError(409, f"selected agent profile {profile_id!r} is unavailable; choose a profile",
                           agent_profile=profile_id) from exc

    def _tier_choice(self, n: int) -> dict[str, Any] | None:
        """2.x projection of the canonical Lead/Scribe/Clerk bindings."""
        if n not in (1, 2, 3):
            return None
        return self._role_choice(("lead", "scribe", "clerk")[n - 1])

    @staticmethod
    def _profile_binding_role(profile: Any) -> str:
        role = str(profile.route_policy.get("binding_role") or profile.role)
        if role not in CHAT_ROLES:
            raise ApiError(409, f"profile {profile.id!r} needs a route slot; choose one in Profiles",
                           profile=profile.public())
        return role

    def _role_choice(self, role: str, *, validate_host: bool = True) -> dict[str, Any] | None:
        binding = self.role_routes.resolve(role)
        if binding is None or binding.source == "unconfigured":
            return None
        route = {"host_id": binding.host_id, "provider": binding.host_id, "model": binding.model_id}
        if not binding.host_id or not binding.model_id:
            raise ApiError(409, f"{role} has an incomplete route; select its model again", role=role)
        if validate_host:
            try:
                host = self.hosts.get(binding.host_id)
            except KeyError as exc:
                raise ApiError(409, f"{role}'s host is unavailable; select its route again", role=role) from exc
            if not host.enabled:
                raise ApiError(409, f"{role}'s host is disabled", role=role)
            if binding.protocol != host.protocol or binding.endpoint_fingerprint != host.endpoint_fingerprint:
                raise ApiError(409, f"{role}'s host endpoint changed; review and select its route again",
                               role=role, route=route)
        return route

    def role_provider(self, role: str) -> Provider | None:
        route = self._role_choice(role)
        provider = self._provider_for(route) if route is not None else None
        if provider is not None:
            # [reasoning] in the library's config: per role, per model; unset leaves the
            # model's default (model behaviour is configuration).
            from .providers import reasoning_effort_for
            effort = reasoning_effort_for(self.vault.config(), role, str(route.get("model") or ""))
            if effort:
                provider = _with_reasoning_effort(provider, effort)
            # [timeouts] per role: the role's setting, then the host's, then 120.
            from .providers import role_timeout_for, with_timeout
            seconds = role_timeout_for(self.vault.config(), role)
            if seconds:
                provider = with_timeout(provider, seconds)
        return provider

    def _helper_provider(self, tier: int) -> Provider | None:
        return self.role_provider("lead") if tier == 1 else self._provider_for_profile("research_helper")

    def _helper_read_route(self, tier: int) -> dict[str, Any]:
        profile = self.profiles.get('research_helper')
        route = self._role_choice('lead' if tier == 1 else self._profile_binding_role(profile))
        if route is None:
            return {}
        provider = self._helper_provider(tier)
        return {'model': str(route.get('model') or ''),
                'context_tokens': self._route_context_limit(route, profile),
                'visible_output_tokens': profile.output_budget,
                'reasoning_reserve_tokens': self.invocation_runtime.output_headroom_tokens(provider) if provider is not None else None}

    def _provider_for_profile(self, profile_id: str) -> Provider | None:
        profile = self.profiles.get(profile_id)
        return self.role_provider(self._profile_binding_role(profile))

    def _estimate_invocation_cost(self, plan: Any, payload: Any) -> float:
        """Estimate the full input/output reservation using current route pricing."""
        import json

        from .usage_log import estimate_call_usd

        sys_chars = len(str(getattr(payload, "system", "") or ""))
        messages = [dict(m) for m in (getattr(payload, "messages", None) or [])]
        msg_chars = len(json.dumps(messages, ensure_ascii=False, default=str, separators=(",", ":")))
        tool_rows = [
            {"name": t.name, "description": t.description, "parameters": t.parameters}
            for t in (getattr(payload, "tools", None) or [])
        ]
        tool_chars = len(json.dumps(tool_rows, ensure_ascii=False, default=str, separators=(",", ":")))
        role = str(getattr(plan, "role", "") or "")
        route_info = None
        if getattr(self, "role_routes", None) is not None and role:
            try:
                binding = self.role_routes.resolve(role)
            except Exception:
                binding = None
            if binding is not None:
                route_info = {
                    "host_id": binding.host_id,
                    "provider": binding.host_id,
                    "model": binding.model_id,
                }
        if route_info is None and getattr(plan, "model_id", ""):
            route_info = {"provider": getattr(plan, "host_id", "deepinfra"), "model": getattr(plan, "model_id", "")}
        provider = str((route_info or {}).get("provider") or getattr(plan, "host_id", ""))
        provider_key = provider.casefold().replace("_", "-")
        if provider_key in {"deepinfra", "preset-deepinfra"}:
            from . import deepinfra_api, usage_log

            pricing = deepinfra_api.model_pricing(getattr(plan, "model_id", ""))
            if not pricing.get("ok"):
                raise usage_log.UnpricedModelError(
                    f"cannot reserve a paid call for {getattr(plan, 'model_id', 'unknown model')}: "
                    f"{pricing.get('error') or 'live DeepInfra pricing is unavailable'}"
                )
            rate_card = {
                "price_input_per_1m": pricing["usd_per_mtok_in"],
                "price_output_per_1m": pricing["usd_per_mtok_out"],
            }
        else:
            rate_card = self._route_rate_card(route_info, None) if route_info else None
        return estimate_call_usd(
            self.vault,
            role=role,
            model=getattr(plan, "model_id", ""),
            input_chars=sys_chars + msg_chars,
            tool_chars=tool_chars,
            max_tokens=int(getattr(payload, "max_tokens", 0) or 0),
            rate_card=rate_card,
            provider=provider,
        )

    def _route_rate_card(self, route: dict[str, Any] | None, profile: Any) -> dict[str, Any] | None:
        """Find an auditable price card for conservative profile cost caps.

        DeepInfra uses its live model catalogue. Other known presets may use a
        complete model profile; unknown prices never become a guessed zero.
        """
        route_key = self._route_catalogue_key(route)
        if route_key is not None and route_key[0] == "deepinfra":
            from . import deepinfra_api

            pricing = deepinfra_api.model_pricing(route_key[1])
            if not pricing.get("ok"):
                return None
            return {
                "price_input_per_1m": pricing["usd_per_mtok_in"],
                "price_output_per_1m": pricing["usd_per_mtok_out"],
            }
        policy = getattr(profile, "route_policy", {}) or {}
        direct = policy.get("rate_card") if isinstance(policy, dict) else None
        if isinstance(direct, dict):
            return direct
        known = self._route_catalogue_entry(route)
        incoming, outgoing = known.get("price_input_per_1m"), known.get("price_output_per_1m")
        if incoming is None or outgoing is None:
            return None
        return {"price_input_per_1m": incoming, "price_output_per_1m": outgoing}

    def _route_catalogue_key(self, route: dict[str, Any] | None) -> tuple[str, str] | None:
        """(provider family, model) for a route on a known preset, or None.
        A custom endpoint's facts must come from its profile, never a guess."""
        if not route:
            return None
        provider = str(route.get("provider") or "").casefold()
        model = str(route.get("model") or "").casefold()
        if not provider or not model:
            return None
        if route.get("host_id") and not str(route["host_id"]).startswith("preset-"):
            return None
        if provider.startswith("preset-") and provider[7:] in PRESETS:
            family = provider[7:]
            host = self.hosts.get(provider)
            preset = PRESETS[family]
            if host.base_url.rstrip("/") == str(preset.get("base_url") or "").rstrip("/") and \
                    host.protocol == preset.get("protocol"):
                provider = family
        return provider, model

    def _route_catalogue_entry(self, route: dict[str, Any] | None) -> dict[str, Any]:
        """The catalogued model profile a route's known preset names, or {}."""
        key = self._route_catalogue_key(route)
        if key is None:
            return {}
        from .model_cards import merge_profiles
        catalogues = merge_profiles(_shipped_profiles(), _remembered_profiles(), self._model_sources())
        return catalogues.get(key) or {}

    def _route_context_limit(self, route: dict[str, Any] | None, profile: Any) -> int:
        """MF-011: the route's context window in tokens, or 0 when unknown (the
        loop then uses its default). A profile may narrow the actual route's
        declared catalogue window, never inflate it. The provider's published
        window (standard/model_limits) narrows it too: the catalogue overstated
        three DeepInfra windows, and DeepSeek-V3's endpoint enforces 32,768
        (2026-12-03 adapter-role proposal)."""
        from .providers import published_limits
        policy = getattr(profile, "route_policy", {}) or {}
        key = self._route_catalogue_key(route)
        published = published_limits(*key).get("context_length") if key else None
        limits = []
        for value in ((policy.get("context_tokens") if isinstance(policy, dict) else None),
                      self._route_catalogue_entry(route).get("context_length"), published):
            try:
                if value is not None and int(value) > 0:
                    limits.append(int(value))
            except (TypeError, ValueError):
                continue
        return min(limits) if limits else 0

    def _background_endpoint_route(self, endpoint: Any,
                                   fallback_route: dict[str, Any] | None = None) -> dict[str, Any]:
        """Recover the actual non-secret route used by a Clerk/Scribe task.

        ``ProviderEndpoint`` wraps the modern host-registry provider, while a
        2.x ``[clerk]`` route is a plain Clerk endpoint.  Both can be matched
        to a registered host by its public endpoint identity.  A route that
        cannot be identified is deliberately not treated as qualified: the
        person can add the host record and keep using the same model rather
        than allowing an invisible configuration escape hatch.
        """
        carrier = getattr(endpoint, "provider", None)
        host = getattr(carrier, "host", None) if carrier is not None else None
        provider = getattr(carrier, "provider", carrier) if carrier is not None else endpoint
        model = str(getattr(provider, "model", "") or getattr(endpoint, "model", "") or "")
        if host is not None:
            return {"host_id": str(host.id), "provider": str(host.id), "model": model}
        if isinstance(endpoint, ProviderEndpoint) and fallback_route:
            return dict(fallback_route)
        base_url = str(getattr(provider, "base_url", "") or
                       getattr(endpoint, "base_url", "") or "").rstrip("/")
        matches = [row for row in self.hosts.all()
                   if base_url and str(row.get("base_url") or "").rstrip("/") == base_url]
        if len(matches) == 1:
            return {"host_id": str(matches[0]["id"]), "provider": str(matches[0]["id"]),
                    "model": model}
        return {"provider": "", "model": model, "base_url": base_url}

    def _background_profile_guard(self, profile: Any, endpoint: Any,
                                  fallback_route: dict[str, Any] | None = None,
                                  context: Any = None) -> dict[str, Any] | None:
        """Apply the Clerk/Scribe profile before each single-shot model call."""
        route = self._background_endpoint_route(endpoint, fallback_route)
        if not str(route.get("host_id") or route.get("provider") or "") or not route.get("model"):
            raise ValueError("assign this legacy Clerk/Scribe endpoint to a Host Registry record before "
                             "using a screened or verified profile")
        permitted, reason = route_permitted(profile, route)
        if not permitted:
            raise ValueError(reason)
        # A host-backed ProviderEndpoint retains its bounded retry/circuit
        # behaviour, but its policy comes from the role profile rather than
        # the selected lead profile.
        provider = getattr(endpoint, "provider", None)
        if isinstance(provider, LimitedProvider):
            provider.retry_policy = str(getattr(profile, "retry_policy", "bounded"))
        lead = self.lead_status([route]) if profile.role == "lead" else {}
        extras = getattr(context, "extras", None) or {}
        person_triggered = extras.get("caller_kind") == "person" and not extras.get("actor")
        if person_triggered:
            self._require_profile_qualification(profile, route, lead, person_triggered=True)
        else:
            self._require_profile_qualification(profile, route, lead)
        # The library's ceiling, checked before each call and not only between batch items (M5): a
        # long item stops at the person's own limit, and its task queues to resume after it is raised.
        if self.usage_log.over_ceiling():
            raise ValueError("the library's budget ceiling ([budget] ceiling_usd) is reached; raise it "
                             "to continue")
        if context is not None and (getattr(context, "extras", {}) or {}).get("commission_id"):
            # Enforce the narrower commission cap before each background model
            # dispatch, not only when the enclosing registered tool is called.
            from .commissions import CommissionStore
            CommissionStore(self.vault).authorize(context)
        return self._route_rate_card(route, profile)

    def _background_profile_endpoint(self, role: str, endpoint: Any, tier: int,
                                     *, context: Any = None) -> Any:
        """Wrap one configured background endpoint in its fixed role profile.

        The ``tier`` argument is a compatibility bridge for a ProviderEndpoint
        with a legacy preset route; it is never a privilege selector.  Profile
        role, route allow-list and qualification remain the authority.
        """
        from .clerk import UnavailableEndpoint
        if isinstance(endpoint, (ProfiledEndpoint, UnavailableEndpoint)):
            return endpoint
        try:
            profile = self.profiles.get(role)
        except (KeyError, ValueError) as exc:
            raise ValueError(f"the vault's {role} profile is unavailable") from exc
        binding_role = self._profile_binding_role(profile)
        fallback_route = self._role_choice(binding_role)

        def guard(current: Any, target: Any) -> dict[str, Any] | None:
            if isinstance(target, ProviderEndpoint) and fallback_route is not None:
                # Recheck before each call in a Clerk task pool. An already
                # constructed endpoint cannot continue after its host or
                # assignment changes and borrow evidence for a different one.
                if self._role_choice(binding_role) != fallback_route:
                    raise ValueError(f"{role} route changed; restart this task on its selected route")
            return self._background_profile_guard(current, target, fallback_route,
                                                  context=context)

        actual = self._background_endpoint_route(endpoint, fallback_route)
        headroom = getattr(endpoint, 'output_headroom_tokens', None)
        return ProfiledEndpoint(
            endpoint, profile, gate=self.profile_gate,
            route_guard=guard,
            rate_card=self._route_rate_card(fallback_route, profile),
            read_route={'model': str(actual.get('model') or ''),
                        'context_tokens': self._route_context_limit(actual, profile),
                        'visible_output_tokens': profile.output_budget,
                        'reasoning_reserve_tokens': headroom() if callable(headroom) else 0},
        )

    def _helper_profile_guard(self, profile: Any, tier: int) -> dict[str, Any] | None:
        """Check the fixed read-only helper profile against its actual route.

        Delegation chooses tier 2 when available and falls back to tier 1, so
        the guard receives the *resolved* tier rather than trusting the model's
        requested label.  It keeps helper runs under the same route allow-list,
        role-qualification and cost-card policy as an interactive agent turn.
        """
        route = self._role_choice("lead" if tier == 1 else self._profile_binding_role(profile))
        if route is None:
            raise ValueError(f"no route is configured for helper tier {tier}")
        permitted, reason = route_permitted(profile, route)
        if not permitted:
            raise ValueError(reason)
        lead = self.lead_status([route]) if str(getattr(profile, "role", "")) == "lead" else {}
        self._require_profile_qualification(profile, route, lead)
        return self._route_rate_card(route, profile)

    @staticmethod
    def _qualification_rank(status: str) -> int:
        return {"experimental": 0, "unavailable": 0, "screened": 1,
                "verified_local": 2, "verified_release": 2}.get(status, 0)

    def _require_profile_qualification(self, profile: Any, route: dict[str, Any],
                                       lead: dict[str, Any], *,
                                       person_triggered: bool = False) -> None:
        """Enforce an AgentProfile's qualification floor at the call boundary.

        The profile file is vault-scoped policy, so merely displaying its
        ``required_qualification`` in Settings is insufficient.  This check
        runs immediately before a model can receive a prompt.  Lead routes
        retain their stricter release/M0 policy; other roles use their own
        role-specific evidence so a screened lead cannot accidentally stand
        in for an untested Clerk or Scribe walk.

        A 2.x legacy lead override remains a deliberate person decision.  It
        is recorded by ``set_tiers`` and is never mistaken for qualification
        evidence, but preserves the established compatibility escape hatch.
        """
        required = str(getattr(profile, "required_qualification", "screened") or "screened")
        if self._qualification_rank(required) == 0:
            return
        role = str(getattr(profile, "role", "lead") or "lead")
        if role == "lead":
            if lead.get("status") == "override":
                return
            observed = str(lead.get("result") or "")
            # Older M0 eligible-lead records predate L0–L3 labels.  They are
            # still a stronger lead screen than no evidence, but they cannot
            # meet a profile that explicitly requires L3-level evidence.
            if lead.get("status") == "eligible" and not self._qualification_rank(observed):
                observed = "screened"
            if lead.get("status") == "eligible" and \
                    self._qualification_rank(observed) >= self._qualification_rank(required):
                return
            host_id = str(route.get("host_id") or route.get("provider") or "")
            model = str(route.get("model") or "")
            plan: dict[str, Any] | None = None
            if host_id and model:
                try:
                    level = "L1" if self._qualification_rank(required) <= 1 else "L3"
                    plan = self.qualification_plan(host_id, model, "lead", level)
                except ApiError:
                    pass
            raise ApiError(409,
                           f"agent profile {getattr(profile, 'id', role)!r} requires {required} "
                           f"lead qualification; this route is {observed or 'experimental'}",
                           profile=profile.public(), qualification=lead, plan=plan)

        host_id = str(route.get("host_id") or route.get("provider") or "")
        model = str(route.get("model") or "")
        if not host_id or not model:
            raise ApiError(409, "the selected route has no host/model qualification identity",
                           profile=profile.public(), route=route)
        status = self.qualification_status(host_id, model, role)
        row = status.get("qualification") or {}
        observed = str(row.get("status") or "experimental")
        fresh = bool(row.get("fresh"))
        if fresh and self._qualification_rank(observed) >= self._qualification_rank(required):
            return
        try:
            level = "L1" if self._qualification_rank(required) <= 1 else "L3"
            plan = self.qualification_plan(host_id, model, role, level)
        except ApiError:
            plan = None
        freshness = "expired" if row and not fresh else "missing"
        if person_triggered and role in ("clerk", "scribe"):
            event = {
                "type": "qualification_experimental_used",
                "role": role,
                "profile": getattr(profile, "id", role),
                "host_id": host_id,
                "model": model,
                "observed": observed,
                "freshness": freshness,
                "note": f"person used experimental {role} route",
            }
            self.hub.publish(event)
            self.call_log.record(
                surface="person",
                tool="qualification_experimental_used",
                started=time.monotonic(),
                result=event,
            )
            return
        raise ApiError(409,
                       f"agent profile {getattr(profile, 'id', role)!r} requires {required} "
                       f"qualification for role {role!r}; this route is {observed} ({freshness})",
                       profile=profile.public(), qualification=status, plan=plan)

    @mutation_entry("the agent-profile selection")
    def set_agent_profile(self, profile_id: str) -> dict[str, Any]:
        """Select the agent policy used for subsequent chat turns.

        Switching an active run would make its trace ambiguous, so it is a
        short, explicit idle-time choice.  It remains vault-scoped and never
        changes a host, credential, or person-initiated tool permission.
        """
        wanted = str(profile_id or "").strip()
        if not wanted:
            raise ApiError(400, "agent profile id is required")
        try:
            profile = self.profiles.get(wanted)
        except (KeyError, ValueError) as exc:
            raise ApiError(404, f"no agent profile {wanted!r}") from exc
        if self.busy:
            raise ApiError(409, "wait for the active agent turn before changing its profile")
        binding_role = self._profile_binding_role(profile)
        route = self._role_choice(binding_role)
        self.settings.update(agent_profile=profile.id)
        if self.loop is not None:
            self.loop.ctx.extras["agent_profile"] = profile.id
            self.loop.configure_profile(profile, rate_card=self._route_rate_card(route, profile))
            self.loop.context_limit = self._route_context_limit(route, profile)   # MF-011
            level = self.loop.ctx.extras.get("effort") or {}
            self.loop.turn_seconds = self.loop.cap_turn_seconds(level.get("turn_seconds"))
        self.hub.publish({"type": "agent_profile_changed", "profile": profile.public()})
        return {"agent_profile": profile.public()}

    def profile_list(self) -> dict[str, Any]:
        selected = str(self.settings.data.get("agent_profile") or "lead")
        return {"profiles": self.profiles.all(), "selected": selected,
                "active": self.profile_gate.status()}

    def profile_history(self, profile_id: str) -> dict[str, Any]:
        wanted = str(profile_id or "").strip()
        if not wanted:
            raise ApiError(400, "agent profile id is required")
        try:
            # Do not expose a history for an arbitrary misspelled file key.
            self.profiles.get(wanted)
        except (KeyError, ValueError) as exc:
            raise ApiError(404, f"no agent profile {wanted!r}") from exc
        return {"id": wanted, "history": self.profiles.history(wanted)}

    def packs(self) -> dict[str, Any]:
        from .packs import all_packs, compatible
        from .packs import PACKS
        return {"packs": [{**row, "compatible": compatible(PACKS[row["id"]])}
                          for row in all_packs()]}

    @mutation_entry("the profile update")
    def profile_save(self, row: Any) -> dict[str, Any]:
        from .agent_runtime import AgentProfile
        if not isinstance(row, dict):
            raise ApiError(400, "profile is a JSON object")
        try:
            allowed = {key: value for key, value in row.items()
                       if key in AgentProfile.__dataclass_fields__}
            if "id" not in allowed or "role" not in allowed:
                raise ValueError("profile needs id and role")
            profile = AgentProfile(**allowed)
            save = lambda: self.profiles.save(profile)
            return self._serialized("profile-settings", save)
        except (TypeError, ValueError) as exc:
            raise ApiError(400, str(exc)) from exc

    def checkpoint_list(self, pending_only: bool = False) -> dict[str, Any]:
        return {"checkpoints": self.checkpoints.all(pending_only=pending_only)}

    @mutation_entry("the checkpoint creation")
    def checkpoint_create(self, type: str, scope: str, evidence: Any = None,
                          choices: Any = None, requester: str = "person") -> dict[str, Any]:
        if not type or not scope:
            raise ApiError(400, "checkpoint type and scope are required")
        if evidence is not None and not isinstance(evidence, dict):
            raise ApiError(400, "checkpoint evidence is an object")
        if choices is not None and (not isinstance(choices, list) or
                                    not all(isinstance(choice, str) for choice in choices)):
            raise ApiError(400, "checkpoint choices is a list of strings")
        create = lambda: self.checkpoints.create(type, scope, evidence=evidence or {},
                                                  choices=choices or [], requester=requester)
        row = self._serialized("checkpoint", create)
        self.hub.publish({"type": "checkpoint_created", "checkpoint": row})
        return row

    def rewind_conversation(self, to_index: int) -> dict[str, Any]:
        """Rewind a no-session conversation to a 0-based inclusive message index.

        Runs under ``_serialized``, refuses 409 if a turn or background work is
        active, truncates both ``conversation.json`` atomically and the live
        in-memory ``Loop`` context (matching ``rewind_session`` semantics:
        keeps messages ``0..to_index`` inclusive), and returns the rewound state.
        """
        if isinstance(to_index, bool) or not isinstance(to_index, int):
            raise ApiError(400, "to_index is a JSON integer")

        def _do_rewind() -> dict[str, Any]:
            active = self.running()
            if self.busy or active:
                raise ApiError(409, "Core has active work; resolve it before rewinding",
                               active=active, checkpoint="forced_engagement_close")
            if self.loop is not None and self.loop.ctx.session:
                raise ApiError(409, "a session is attached; use rewind_session for session threads")

            conv_path = self.vault.librarian / "conversation.json"
            conversation = Loop.load_conversation(
                types.SimpleNamespace(conversation_path=lambda: conv_path))

            if not 0 <= to_index < len(conversation):
                raise ApiError(400, f"index {to_index} out of bounds for conversation with {len(conversation)} messages")

            rewound_conv = conversation[:to_index + 1]
            from .coordination import atomic_write_text
            atomic_write_text(conv_path, json.dumps(rewound_conv, ensure_ascii=False))

            # Keep the live no-session Loop synchronized so the next turn does
            # not send discarded messages back to the model.
            if self.loop is not None and not self.loop.ctx.session:
                self.loop.restore(rewound_conv)
                self.loop._pending_messages = []
                self.loop._pending_model_events = []

            return {
                "rewound_to": to_index,
                "messages": rewound_conv,
                "min_rewind_index": 0,
            }

        return self._serialized("conversation-rewind", _do_rewind)

    @mutation_entry("the checkpoint resolution")
    def checkpoint_resolve(self, checkpoint_id: str, choice: str) -> dict[str, Any]:
        try:
            def resolve():
                checkpoint = self.checkpoints.get(checkpoint_id)
                if checkpoint['type'] == 'publication_taint' and choice == 'approve':
                    from .access import clear_taint
                    from .session import SessionStore
                    session_id = checkpoint['evidence'].get('session')
                    store = SessionStore(self.vault)
                    if any(e.get('type') == 'taint_clear' and e.get('checkpoint') == checkpoint_id
                           for e in store.events(session_id)):
                        return checkpoint
                    current = store.load(session_id).review_sources
                    if checkpoint['scope'] != session_id or current != sorted(checkpoint['evidence'].get('sources', [])):
                        raise ValueError('Sources changed; review a fresh scoped provenance checkpoint')
                    row = self.checkpoints.resolve(checkpoint_id, choice)
                    clear_taint(Context(tier='curate', vault=self.vault, session=session_id,
                                        extras={'caller_kind': 'person'}), checkpoint_id)
                    return row
                return self.checkpoints.resolve(checkpoint_id, choice)
            row = self._serialized("checkpoint", resolve)
            self.hub.publish({"type": "checkpoint_resolved", "checkpoint": row})
            return row
        except KeyError as exc:
            raise ApiError(404, str(exc)) from exc
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc

    def tier(self, n: int) -> Provider | None:
        """Legacy position API; inheritance is resolved by the role store."""
        route = self._tier_choice(n)
        return self._provider_for(route) if route is not None else None

    def _extras(self) -> dict[str, Any]:
        from . import effort
        level = effort.profile(self.settings.data.get("effort"))
        # Preserve a corrupt hand-edited setting for the explicit runtime
        # error in ``_active_agent_profile``.  Non-agent screens still need
        # to render enough state for the person to repair it.
        profile_id = str(self.settings.data.get("agent_profile") or "lead")
        extras: dict[str, Any] = {"broker": self.broker, "waiters": self.waiters,
                                  "work_service": self._work_service(),
                                  "work_route": self._work_route,
                                  # remedy R6 (role_requalify, role_assign): the route and qualification stores
                                  "role_app": self,
                                  "mcp": self.mcp,
                                  # the person's effort setting, and the tiers a delegate runs on
                                  # (a ceiling: the lead may choose less with set_effort)
                                  "effort": level, "effort_ceiling": level,
                                  "agent_provider": self.tier,
                                  "helper_provider": self._helper_provider,
                                  "helper_read_route": self._helper_read_route,
                                  "caller": "core",
                                  "document_leases": self.document_leases,
                                  # The registry uses this narrow executor for
                                  # every non-orchestrating tool call.  It is
                                  # the only route by which an app-backed
                                  # browser/Obsidian/Cowork request can touch
                                  # the derived SQLite index.
                                  "index_service": self.index_service,
                                  "index_access": "core",
                                  "checkpoints": self.checkpoints,
                                  "profile_store": self.profiles,
                                  "agent_profile": profile_id,
                                  "capability_context": self._capability_context,
                                  "profile_gate": self.profile_gate,
                                  "helper_profile_guard": self._helper_profile_guard,
                                   "background_profile_endpoint": self._background_profile_endpoint,
                                  "invocation_runtime": self.invocation_runtime,
                                  "folder_service": self._folder_service(),
                                  "geographer": self.geo,
                                  "use_tool_bundles": True}
        try:
            extras["ocr_context_tokens"] = int(self._route_catalogue_entry(self._role_choice("ocr")).get("context_length") or 0)
        except (ApiError, KeyError, TypeError, ValueError):
            extras["ocr_context_tokens"] = 0
        if self.writer is not None:
            extras["vault_writer"] = self.writer
        from .clerk import UnavailableEndpoint
        try:
            clerk = self._provider_for_profile("clerk")
        except (ApiError, ProviderError, KeyError, ValueError) as exc:
            clerk = None
            extras["clerk"] = UnavailableEndpoint(str(exc))
        if clerk is not None:
            # A registered route is the person's current Clerk assignment. It
            # takes precedence over a retained 2.x ``[clerk]`` block, whose
            # syntax is still used when no Host Registry route is assigned.
            extras["clerk"] = ProviderEndpoint(clerk, invocation_runtime=self.invocation_runtime,
                                                role="clerk")
        try:
            scribe = self._provider_for_profile("scribe")
        except (ApiError, ProviderError, KeyError, ValueError) as exc:
            scribe = None
            extras["scribe"] = UnavailableEndpoint(str(exc))
        if scribe is not None:
            extras["scribe"] = ProviderEndpoint(scribe, invocation_runtime=self.invocation_runtime,
                                                 role="scribe")
        # The oracle (M4): present only when a person assigned one, so review can run apart from
        # the workers; unassigned, generated offering claims stay held (D6). Source ingestion is independent.
        try:
            oracle = self._provider_for_profile("oracle")
        except (ApiError, ProviderError, KeyError, ValueError) as exc:
            oracle = None
            extras["oracle_unavailable"] = str(exc)[:300]
        if oracle is not None:
            extras["oracle"] = ProviderEndpoint(oracle, invocation_runtime=self.invocation_runtime,
                                                role="oracle")
        lead = self.lead_status()
        if lead["status"] != "none":           # carried into every call's trace (R10)
            extras["lead_status"] = lead["status"] + (f": {lead.get('reason', '')}"
                                                      if lead["status"] == "override" else "")
        return extras

    def _work_service(self):
        from .work_service import WorkService
        with self._lock:
            service = getattr(self, "work_service", None)
            if service is None:
                service = WorkService(self.vault,
                    context_factory=lambda: Context(tier="contribute", vault=self.vault, extras=self._extras()),
                    publish=self.hub.publish,
                    admit=lambda: self._begin_mutation("work executor"), release=self._end_mutation)
                self.work_service = service
                if service.ledger.path.exists():
                    threading.Thread(target=service.recover, daemon=True, name="work-recover").start()
            return service

    def _work_route(self, role: str, context: Any, choice: dict[str, Any] | None = None) -> dict[str, Any]:
        """A work role's route: its assignment, or (``choice``) a fallback the approved
        specification lists. A fallback needs the same qualification evidence an
        assignment would: L2 work-role runs for Oracle and Doctor, a passing L1 otherwise."""
        profile = self.profiles.get(role)
        if choice is None:
            provider = self._provider_for_profile(role)
            if provider is None:
                raise ValueError(f"assign and qualify the {role} route before starting work")
            route = self._role_choice(self._profile_binding_role(profile))
        else:
            route = {"host_id": str(choice["host_id"]), "provider": str(choice["host_id"]),
                     "model": str(choice["model"])}
            provider = self._provider_for(route)
            if provider is None:
                raise ValueError(f"the fallback route for {role} is unavailable")
            from .providers import reasoning_effort_for
            effort = reasoning_effort_for(self.vault.config(), role, route["model"])
            if effort:
                provider = _with_reasoning_effort(provider, effort)
            from .providers import role_timeout_for, with_timeout
            seconds = role_timeout_for(self.vault.config(), role)
            if seconds:
                provider = with_timeout(provider, seconds)
            if role not in {"oracle", "repair"} and not any(
                    run.level == "L1" and run.outcome == "pass"
                    for run in self.qualifications.runs_for(route["host_id"], route["model"], role)):
                raise ValueError(f"the fallback route for {role} has no passing L1 qualification")
        rate_card = self._background_profile_guard(profile,
            ProviderEndpoint(provider, invocation_runtime=self.invocation_runtime, role=role), route, context)
        if role in {"oracle", "repair"}:
            from .work_qualification import require
            from .providers import reasoning_effort_for
            require(self.qualifications, host_id=route["host_id"], model=route["model"], role=role,
                    fingerprints=self._qualification_fingerprints(route["host_id"], route["model"], role),
                    effort=reasoning_effort_for(self.vault.config(), role, route["model"]))
        from .providers import provider_timeout
        return {"provider": provider, "profile": profile, "rate_card": rate_card,
                "context_tokens": self._route_context_limit(route, profile),
                "output_tokens": profile.output_budget,
                "timeout_seconds": provider_timeout(provider)}

    def _loop(self) -> Loop:
        profile = self._active_agent_profile()
        role = self._profile_binding_role(profile)
        route = self._role_choice(role)
        if route is not None:
            permitted, reason = route_permitted(profile, route)
            if not permitted:
                raise ApiError(409, reason, profile=profile.public(), route=route)
        provider = self.role_provider(role)
        if provider is None:
            raise ApiError(409, "choose a chat model first (Model: tier 1)")
        lead = self.lead_status([route]) if profile.role == "lead" else {}
        if lead.get("status") == "release_probe_required":
            raise ApiError(409, "run the selected route's L1 connectivity/tool probe before starting a lead session",
                           lead=lead.get("model"), qualification=lead)
        self._require_profile_qualification(profile, route or {}, lead)
        data = self.settings.data
        if self.loop is None:
            self.loop = Loop(self.vault, provider, working_context=data["working_context"],
                             reply_length=data["reply_length"], stance=data["stance"],
                             extras=self._extras(), on_event=self._chat_event)
            # A conversation with no session survives a restart: the model sees it again, so it can carry on.
            for row in self.loop.load_conversation():
                self.loop.messages.append({"role": row["role"], "content": row["text"]})
        else:
            self.loop.provider = provider
            self.loop.working_context = data["working_context"]
            self.loop.reply_length = data["reply_length"]
            self.loop.stance = data["stance"]
            self.loop.ctx.extras.update(self._extras())
        level = self.loop.ctx.extras["effort"]
        self.loop.configure_profile(profile, rate_card=self._route_rate_card(route, profile))
        self.loop.context_limit = self._route_context_limit(route, profile)   # MF-011
        # The provider layer itself never silently swaps models.  A bounded
        # retry policy is carried only by the host wrapper, if this route has
        # one; an unwrapped legacy provider retains its established behaviour.
        if isinstance(provider, LimitedProvider):
            provider.retry_policy = profile.retry_policy
        self.loop.max_steps = level["turn_steps"]
        self.loop.turn_seconds = self.loop.cap_turn_seconds(level["turn_seconds"])
        return self.loop

    @mutation_entry("the effort setting")
    def set_effort(self, level: Any) -> dict[str, Any]:
        """The effort slider: kept with the app's settings, applied from the next step, and
        written into an open session so its budgets follow (and the trace shows why)."""
        from . import effort
        from .session import SessionStore
        chosen = effort.profile(level)
        self.settings.update(effort=chosen["level"])
        if self.loop is not None:
            self.loop.ctx.extras["effort"] = chosen
            self.loop.max_steps, self.loop.turn_seconds = (chosen["turn_steps"],
                                                           self.loop.cap_turn_seconds(chosen["turn_seconds"]))
            if self.loop.ctx.session:
                try:
                    SessionStore(self.vault).append(self.loop.ctx.session, {
                        "type": "effort", "level": chosen["level"],
                        "budget_scale": chosen["budget_scale"]})
                except Exception:                           # noqa: BLE001
                    pass                                    # a closed or missing session
        return chosen

    # -- chat -------------------------------------------------------------
    # R6 (2026-12-09): the text named session_status, which is not in every phase's bundle
    # (check_out), so the model asked for a tool it did not hold. Every tool result already
    # carries the session envelope (phase, open items, next step).
    CONTINUE_TEXT = ("Continue the current research session from its next step. Read the session "
                     "envelope on your latest tool result (phase, open items, next), complete the open "
                     "work, and report any information you cannot verify as a gap. Do not claim the "
                     "session or requested work is complete while the envelope still shows open items.")

    def chat(self, text: str, display: str = "", *, retry: bool = False) -> dict[str, Any]:
        text = (text or "").strip()
        if not text:
            raise ApiError(400, "an empty message")
        with self._lock:
            self._admit("this message")
            if self.busy:
                raise ApiError(409, "the librarian is still answering; wait, or cancel")
            loop = self._loop()
            try:
                profile = self._active_agent_profile()
                release_profile_slot = self.profile_gate.acquire(profile)
            except ProfileCapacityError as exc:
                raise ApiError(409, str(exc), profile=profile.public()) from exc
            self.busy = True
            cancel = threading.Event()
            self._turn_cancel = cancel

        def turn() -> None:
            try:
                # Only actual person messages contribute external PDF references.
                loop.ctx.extras.setdefault("_person_pdf_messages", []).append(text)
                resumed = self._resume_if_parked(loop)
                # Say so in the message: a Lead that remembered the park tried to resume the
                # thread itself each turn (an unknown macro, a 600 s wait, parked again).
                sent = (text + "\n\n[Librarian: this message resumed the parked thread; it is open "
                        "now. Do not try to resume it.]") if resumed else text
                result = loop.send(sent, cancel=cancel, display=display, retry=retry)
                self._touch_desk(text)
                event = {"type": "turn_done", **result.to_dict(), "session": self.session_view()}
            except Exception as exc:                        # noqa: BLE001
                event = _chat_failure_event(exc)
            finally:
                # Free before announcing: a person who sends the moment the
                # reply lands must not be told the librarian is still
                # answering.  The profile gate is released on every error or
                # cancellation path too, so a failed provider never strands
                # a profile's only concurrency slot.
                release_profile_slot()
                with self._lock:
                    self.busy = False
                    self._turn_cancel = None
            self.hub.publish(event)
            if event["type"] == "turn_done" and event.get("stopped") == "provider_error":
                self._note_missing_model(str(event.get("error") or ""))
            if event["type"] == "turn_done" and event.get("reply"):
                self._review_reply(loop, str(event["reply"]), str(event.get("reply_id") or ""),
                                   str(event.get("turn_id") or ""))
        threading.Thread(target=turn, daemon=True, name="librarian-turn").start()
        return {"accepted": True}

    def cancel_turn(self) -> dict[str, Any]:
        with self._lock:
            if not self.busy or self._turn_cancel is None:
                return {"cancelling": False}
            self._turn_cancel.set()
            session = self.loop.ctx.session if self.loop is not None else None
        # A turn waiting on a person (a question, or a permission card) would otherwise stay
        # blocked until its timeout, holding "busy" and leaving Stop on "Stopping…" (stress F-04).
        # Only this turn's own session is released; other agents' requests are theirs.
        self.waiters.cancel_session(self.vault.root, session)
        self.broker.deny_session(session, "stopped by a person")
        return {"cancelling": True}

    WIKILINK = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|[^\]]*)?\]\]")

    MISSING_MODEL = re.compile(r"http 404|model not found|model_not_found|does not exist|"
                               r"no such model|unknown model", re.IGNORECASE)

    @staticmethod
    def _lead_host_id(tier: dict[str, Any]) -> str:
        """A tier's host: its own id, or a preset provider's `preset-<name>` host."""
        if tier.get("host_id"):
            return str(tier["host_id"])
        provider = str(tier.get("provider") or "")
        return "preset-" + provider if provider in PRESETS else provider

    def _lead_route_health(self) -> dict[str, Any]:
        """The Lead route's last health, when it is about the model now chosen."""
        tiers = list(self.settings.data.get("tiers") or [])
        if not tiers:
            return {}
        host_id = self._lead_host_id(tiers[0])
        try:
            health = (self.hosts.get(host_id).health or {})
        except (KeyError, AttributeError):
            return {}
        if health.get("model") and health.get("model") != tiers[0].get("model"):
            return {}
        return {"host_id": host_id, **{k: health.get(k) for k in ("status", "detail", "model")}}

    def _note_missing_model(self, error: str) -> None:
        """A Lead whose model the provider does not know (a placeholder such as `lead-m`, or a
        retired id) marks its route unhealthy, so the model pill warns before the next turn
        fails the same way (2026-11-19, AR-F02: nothing said the configured model was gone)."""
        if not self.MISSING_MODEL.search(error):
            return
        tiers = list(self.settings.data.get("tiers") or [])
        if not tiers:
            return
        host_id, model = self._lead_host_id(tiers[0]), str(tiers[0].get("model") or "")
        try:
            health = self.hosts.mark_health(
                host_id, ok=False, model=model,
                detail=f"the provider does not know the model {model!r}; choose another "
                       f"in Models ({error[:160]})")
        except (KeyError, OSError):
            return
        self.hub.publish({"type": "route_health_changed", "host_id": host_id, "model": model,
                          "health": health.get("health", {})})

    def _review_reply(self, loop: Loop, reply: str, reply_id: str = "", turn_id: str = "") -> None:
        """The review gate on chat replies (`reply_review`): after the reply, never
        before it; the verdict is its own event, and a challenge waits for the
        lead model's next prompt.

        MF-027a: the verdict names the reply it reviewed and is kept in that
        session's log. Its challenges reach the next prompt only if no newer turn
        has started since; a late verdict stays on its own reply, marked late."""
        from . import effort, reply_review
        level = effort.profile(self.settings.data.get("effort"))
        if not (reply_review.enabled(self.vault) or level["review_replies"]):
            return
        # The turn has already made the reply visible and cleared ``busy``.
        # A review can queue Clerk work or add a runnable challenge, so it
        # needs its own lifetime slot rather than letting shutdown mistake the
        # completed turn for all completed work.  Claim the slot before the
        # thread exists: a stop either refuses this review or retains the
        # vault until its direct filesystem writes are done.
        try:
            self._begin_mutation("the reply review")
        except ApiError:
            return
        try:
            from .tools.staging import clerk_endpoint
            ctx = Context(tier="contribute", vault=self.vault, extras=self._extras())

            def run() -> None:
                try:
                    try:
                        out = reply_review.review_reply(self.vault, reply, clerk_endpoint(ctx),
                                                        max_claims=max(1, level["review_claims"]),
                                                        reply_id=reply_id, turn_id=turn_id)
                    except Exception as exc:                # noqa: BLE001
                        out = {"status": f"error: {type(exc).__name__}", "held": 0,
                               "unchecked": 0, "challenged": []}
                    if out is None:
                        return
                    out.update(reply_id=reply_id, turn_id=turn_id)
                    current = not turn_id or getattr(loop, "current_turn_id", "") == turn_id
                    out["carried_to_next_prompt"] = bool(current and out.get("challenged"))
                    if current:
                        loop.challenges = list(out.get("challenged") or [])
                    else:
                        out["late"] = True          # a newer turn began: advice on its own reply only
                    session = getattr(getattr(loop, "ctx", None), "session", None)
                    if session:
                        try:
                            SessionStore(self.vault).append(session, {"type": "reply_reviewed", **out})
                        except Exception:           # noqa: BLE001  the review is advice; keep going
                            out["log_warning"] = "not kept in the session log"
                    self.hub.publish({"type": "reply_reviewed", **out})
                finally:
                    self._end_mutation()
            threading.Thread(target=run, daemon=True, name="librarian-reply-review").start()
        except Exception:
            self._end_mutation()
            raise

    def _resume_if_parked(self, loop: Loop) -> bool:
        """A person's message to a parked thread resumes it. A thread parked because a question
        went unanswered could not be resumed from inside its phase (resume_session is in no phase
        bundle), so every later "continue" was refused SESSION_REQUIRED; 30 turns went nowhere
        on 2026-11-20. The person writing to the thread is the resume."""
        session_id = loop.ctx.session
        if not session_id:
            return False
        from .session import SessionStore
        try:
            parked = SessionStore(self.vault).load(session_id).status == "parked"
        except (FileNotFoundError, KeyError, ValueError):
            return False
        if parked:
            self.person_call("resume_session", {"session_id": session_id}, session_id)
        return parked

    def _touch_desk(self, text: str) -> None:
        """Notes a person linked in a message (the paperclip inserts `[[...]]`)
        go on the desk of the thread's pursuit,
        as opening one in the pane already does. Only notes that exist, and
        only when the thread has a pursuit; never an error for the turn."""
        if self.loop is None or not self.loop.ctx.session:
            return
        try:
            project = SessionStore(self.vault).load(self.loop.ctx.session).project
            if not project:
                return
            from .desk import DeskStore
            wanted = {m.strip().rsplit("/", 1)[-1].removesuffix(".md").casefold()
                      for m in self.WIKILINK.findall(text)}
            if not wanted:
                return
            store = DeskStore(self.vault)
            opened = [path.stem for path in notes.iter_paths(self.vault.root)
                      if path.stem.casefold() in wanted and path.stem != project]
            if opened:
                self._serialized("desk-touch", lambda: [store.touch(project, note) for note in opened])
        except Exception:                                   # noqa: BLE001
            pass                                            # the desk is a convenience

    def reset(self) -> dict[str, Any]:
        if self.busy:
            raise ApiError(409, "the librarian is still answering")
        if self.loop is not None:
            self.loop.messages.clear()
            self.loop.ctx.session = None
            self.loop.clear_conversation()
        else:
            conv_path = self.vault.librarian / "conversation.json"
            try:
                if conv_path.is_file():
                    conv_path.unlink()
            except OSError:
                pass
        self.hub.publish({"type": "conversation_reset"})
        return {"reset": True}

    def attach(self, session_id: str) -> dict[str, Any]:
        """Continue a thread in the chat: the person picked it from Sessions."""
        loop = self._loop()
        result = self.person_call("resume_session", {"session_id": session_id})
        if "error" in result:
            raise ApiError(400, result.get("detail") or result["error"], result=result)
        loop.ctx.session = session_id
        # Otherwise the person sees the old conversation replayed while the
        # model itself remembers none of it - it would greet them as a
        # stranger on the very next turn.
        loop.restore(result.get("messages") or [])
        self.hub.publish({"type": "session_attached", "session": self.session_view()})
        return {"attached": session_id, "session": self.session_view()}

    def contract_skeleton(self) -> dict[str, Any]:
        """MF-010: the attached audited thread's contract skeleton, for the person
        to read on demand. A plain read: unlike `audit_projection`, it records no
        `manager_view` event and is no model's view."""
        session_id = self.loop.ctx.session if self.loop is not None else None
        if not session_id:
            return {"skeleton": None, "reason": "no thread is attached"}
        from .audit_projection import SKELETON_PHASES, contract_skeleton
        session = SessionStore(self.vault).load(session_id)
        skeleton = contract_skeleton(session, self.vault)
        if skeleton is not None:
            return {"session": session_id, "skeleton": skeleton}
        why = ("this thread is not audited" if session.purpose != "audited" else
               "its audit history is read-only" if session.audit.halted else
               f"a skeleton is built in {' and '.join(SKELETON_PHASES)}; this thread is in "
               f"{session.phase}" if session.phase not in SKELETON_PHASES else
               "no open requirement needs a contract")
        return {"session": session_id, "skeleton": None, "reason": why}

    def _conversation_view(self) -> list[dict[str, str]]:
        """The saved conversation of a chat with no session, for the page to show after a reload."""
        if self.loop is not None:
            return self.loop.load_conversation() if not self.loop.ctx.session else []
        try:
            return Loop.load_conversation(types.SimpleNamespace(
                conversation_path=lambda: self.vault.librarian / "conversation.json"))
        except Exception:                                   # noqa: BLE001
            return []

    def session_view(self) -> dict[str, Any] | None:
        session = self.loop.ctx.session if self.loop is not None else None
        if not session:
            return None
        try:
            return SessionStore(self.vault).load(session).to_dict(self.vault)
        except Exception:                                   # noqa: BLE001
            return None

    # -- the person's own calls ---------------------------------------------
    def person_call(self, name: str, arguments: dict[str, Any], session: str = "",
                    actor: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._counted_call("person", f"the call {name!r}"):
            started = time.monotonic()
            result = self._person_call(name, arguments, session, actor)
            agent = str((actor or {}).get("name") or "") if actor else ""
            self.call_log.record(surface="agent-api" if actor else "person", tool=name,
                                 started=started, result=result, session=session, agent=agent)
            return result

    def _person_call(self, name: str, arguments: dict[str, Any], session: str,
                     actor: dict[str, Any] | None = None) -> dict[str, Any]:
        extras = {k: v for k, v in self._extras().items() if k != "broker"}
        # A profile can only narrow an *agent*.  A person's explicit UI/CLI
        # action remains their curate-tier authority, never accidentally
        # inherited from the lead profile used by the chat loop.
        extras.pop("agent_profile", None)
        extras.pop("profile_store", None)
        extras["caller_kind"] = "person"
        if name == "grant_commission":
            # The grant tool excludes writes the Owner has independently set
            # to Ask or Deny, even though the person's own call bypasses the
            # permission broker.
            extras["broker_settings"] = dict(self.broker.settings)
        if actor:
            # F2 (W7, 2026-11-21): an outside agent using the person's surface says so, and what
            # it decides is recorded as the agent's (tools/staging.py: decided_by_of).
            extras["actor"] = {"kind": "agent", "name": str(actor.get("name") or "")[:80]}
        ctx = Context(tier="curate", vault=self.vault, session=session or None, extras=extras)
        result = self._surface_checkpoint(REGISTRY.call(name, arguments, ctx), name, arguments,
                                          requester="person")
        if name in ("answer", "staging_decide", "promote_offering") and "error" not in result:
            self.hub.publish({"type": "person_acted", "tool": name})
        if name == "rewind_session" and "error" not in result and self.loop is not None \
                and self.loop.ctx.session == ctx.session:
            # The tool truncated the log itself; the running loop's own
            # in-memory context still has to forget the same messages, or the
            # very next turn would answer as if nothing had been discarded.
            self.loop.rewind_to(result["rewound_to"])
        return result

    def _chat_event(self, event: dict[str, Any]) -> None:
        """The chat Loop's events go to the UI as before; a tool result that carries a
        checkpoint (the Lead's macro_run, say) also announces it at once, as person and MCP
        calls already did. The Checkpoints popover showed 'No decisions'
        while two waited, because chat-made checkpoints never published checkpoint_created."""
        self.hub.publish(event)
        result = event.get("result") if event.get("type") == "tool_result" else None
        if isinstance(result, dict) and isinstance(result.get("checkpoint"), dict):
            self.hub.publish({"type": "checkpoint_created", "checkpoint": result["checkpoint"]})

    def _surface_checkpoint(self, result: dict[str, Any], name: str, arguments: dict[str, Any],
                            *, requester: str) -> dict[str, Any]:
        """A refused write to a note being edited becomes a visible conflict
        checkpoint, and any checkpoint a call made reaches the UI at once."""
        if result.get("refused") == "DOCUMENT_ACTIVE" and "checkpoint" not in result:
            checkpoint = self._serialized("document-conflict-checkpoint", lambda: self.checkpoints.create(
                "write_conflict", str(result.get("detail") or name),
                evidence={"tool": name, "arguments": arguments,
                          "leases": self.document_leases.view().get("leases", [])},
                choices=["wait", "retry_after_review", "cancel"], requester=requester))
            result = {**result, "checkpoint": checkpoint}
            self.hub.publish({"type": "checkpoint_created", "checkpoint": checkpoint})
        elif isinstance(result.get("checkpoint"), dict):
            # Registry-owned refusals and audited macros can make an explicit
            # UI checkpoint too.  Surface it immediately rather than relying
            # on a later page refresh.
            self.hub.publish({"type": "checkpoint_created", "checkpoint": result["checkpoint"]})
        return result

    #: An MCP client is an agent, never a person: it may hold consult or
    #: contribute.  `curate` is a person's own authority (person_call).
    MCP_TIER_CEILING = "contribute"

    def mcp_tools(self, tier: str = "consult", grant: dict[str, Any] | None = None) -> dict[str, Any]:
        """Describe this Core's tools; discovery grants no execution authority."""
        from .library_grants import ALLOWED_GRANT_TOOLS
        from .tool_surface import descriptor
        # N6 (2026-12-09): a consult_readonly connection sees only the read-only grant tools,
        # with or without a grant token (the alias was dropped to plain consult).
        readonly = tier == "consult_readonly"
        if readonly:
            tier = "consult"
        if tier not in TIERS:
            raise ApiError(400, f"tier is one of {list(TIERS)}")
        granted = "consult" if grant is not None else TIERS[min(TIERS.index(tier), TIERS.index(self.MCP_TIER_CEILING))]
        # The registry is process-wide; only this library's connected services
        # belong in its inventory (also important during library handovers).
        external = set(self.mcp.connected_tool_names()) if self.mcp is not None else set()
        return {"tier": granted, "tools": [descriptor(spec)
                for spec in sorted(REGISTRY.for_tier(granted), key=lambda spec: spec.name)
                if (not spec.external or spec.name in external)
                and ((grant is None and not readonly) or spec.name in ALLOWED_GRANT_TOOLS)]}

    def mcp_call(self, name: str, arguments: Any, session: str = "",
                 tier: str = "consult", grant: dict[str, Any] | None = None) -> dict[str, Any]:
        """One tool call from an MCP connection (CORE-04A).

        The MCP process holds no vault state: it forwards each call here, and
        the Core runs it as an agent - the connection's tier capped at
        contribute, the permission broker attached, and the same writer,
        index service, document leases and checkpoints as every Core call.
        Returns the tool's result and the session the call left attached.
        """
        readonly = tier == "consult_readonly"
        if readonly:
            tier = "consult"
        if tier not in TIERS:
            raise ApiError(400, f"tier is one of {list(TIERS)}")
        if not isinstance(arguments, dict):
            raise ApiError(400, "arguments is a JSON object")
        if readonly and grant is None:
            from .library_grants import ALLOWED_GRANT_TOOLS
            if name not in ALLOWED_GRANT_TOOLS:
                return {"result": {"error": "refused", "refused": "READONLY_CONNECTION",
                                   "detail": f"{name!r} is not a read-only tool; this connection "
                                             "is consult_readonly"},
                        "session": session or "", "tier": "consult"}
        if grant is not None:
            from .library_grants import (
                LibraryGrantStore,
                _is_blocked_prefix,
                _norm_rel,
                check_quote_in_vault,
                check_tool_allowed,
                granted_read,
                source_tier,
            )
            from .search import Engine, search as run_search
            from .read_access import source_path

            with self._counted_call("grant", f"the granted MCP call {name!r}"):
                started = time.monotonic()
                try:
                    active_grant = LibraryGrantStore(self.vault).require_active(str(grant.get("id") or ""))
                    check_tool_allowed(active_grant, name)
                    if name == "check_quote":
                        result = check_quote_in_vault(
                            self.vault,
                            str(arguments.get("source") or ""),
                            str(arguments.get("quote") or ""),
                            normalize_whitespace=bool(arguments.get("normalize_whitespace", True)),
                            grant_id=active_grant["id"],
                        )
                    elif name == "search":
                        result = granted_read(
                            self.vault,
                            active_grant["id"],
                            action="search",
                            query=str(arguments.get("query") or ""),
                            search_fn=lambda q: self.index_service.run(
                                lambda idx: run_search(Engine(idx, self.vault.config()["heuristics"]), q).to_dict()
                            ),
                        )
                    elif name in ("read_source_section", "verify_source_pages"):
                        ctx = Context(tier="consult", vault=self.vault, extras={})
                        target = source_path(ctx, str(arguments.get("source") or ""))
                        rel = _norm_rel(target.resolve().relative_to(self.vault.root.resolve()).as_posix())
                        allowed, tier_or_reason, _ = source_tier(self.vault, rel)
                        if not allowed:
                            raise PermissionError(
                                f"GRANT_SOURCE_REFUSED: {rel!r} is not accessible ({tier_or_reason})"
                            )
                        result = REGISTRY.call(name, arguments, ctx)
                    elif name == "list_files":
                        ctx = Context(tier="consult", vault=self.vault, extras={})
                        raw = REGISTRY.call(name, arguments, ctx)
                        if "error" in raw:
                            result = raw
                        else:
                            base = _norm_rel(str(raw.get("folder") or ""))
                            kept_entries = []
                            for entry in raw.get("entries") or []:
                                ename = str(entry.get("name") or "")
                                rel = f"{base}/{ename}".strip("/") if base else ename
                                if entry.get("kind") == "folder":
                                    if not _is_blocked_prefix(rel + "/"):
                                        kept_entries.append(entry)
                                else:
                                    ok, _, _ = source_tier(self.vault, rel)
                                    if ok:
                                        kept_entries.append(entry)
                            result = {**raw, "entries": kept_entries}
                    else:
                        raise PermissionError(f"GRANT_WRITE_FORBIDDEN: tool {name!r} is not allowed")
                except (PermissionError, Refusal, FileNotFoundError, ValueError, TypeError) as exc:
                    result = {"error": "refused", "refused": "GRANT_FORBIDDEN", "detail": str(exc)}
                self.call_log.record(surface="grant-mcp", tool=name, started=started, result=result, session="")
            return {"result": result, "session": "", "tier": "consult"}
        granted = TIERS[min(TIERS.index(tier), TIERS.index(self.MCP_TIER_CEILING))]
        with self._counted_call("mcp", f"the MCP call {name!r}"):
            extras = {**self._extras(), "caller_kind": "mcp", "caller": "mcp",
                      "permission_wait": MCP_PERMISSION_WAIT}
            # A question for the person does not block an MCP call: it returns
            # the question (needs_person, question_id) as MCP always has; the
            # person answers in Librarian and the client calls again.
            extras.pop("waiters", None)
            ctx = Context(tier=granted, vault=self.vault, session=session or None, extras=extras)
            started = time.monotonic()
            result = self._surface_checkpoint(REGISTRY.call(name, arguments, ctx), name, arguments,
                                              requester="mcp")
            self.call_log.record(surface="mcp", tool=name, started=started, result=result,
                                 session=ctx.session or "")
        return {"result": result, "session": ctx.session or "", "tier": granted}

    @mutation_entry("the offering decision")
    def decide_offering(self, offering: str, decision: str) -> dict[str, Any]:
        from .tools.sessions import decide_offering
        ctx = Context(tier="curate", vault=self.vault,
                      extras={**{k: v for k, v in self._extras().items() if k != "broker"},
                              "caller_kind": "person"})
        try:
            action = lambda: decide_offering(ctx, offering, decision)
            result = self._serialized("browser-promotion", action)
        except TypeError as exc:
            return {"error": "invalid_arguments", "detail": str(exc)}
        self.hub.publish({"type": "person_acted", "tool": "promote_offering"})
        return result

    # -- queued actions -----------------------------------------------------
    @mutation_entry("the action start")
    def start_action(self, name: str, inputs: dict[str, Any] | None = None) -> dict[str, Any]:
        from .tools.workflows import _library, _router
        action = Action(secrets.token_hex(4), name)
        extras = {**self._extras(), "cancel": action.cancel}

        def progress(event: dict[str, Any]) -> None:
            action.steps += 1
            action.run = event["run"]
            self.hub.publish({"type": "action_progress", **action.public()})
        extras["progress"] = progress
        ctx = Context(tier="contribute", vault=self.vault, extras=extras)
        library = _library(ctx)
        definition = library.get(name)                      # unknown names fail now, loudly
        # A person started this workflow: that is the permission for its own steps, asked once
        # rather than once per write. The grant lives on this run's context only.
        extras["workflow_grant"] = {"label": f"{name} workflow",
                                    "tools": workflows.granted_actions(definition, library)}
        # Admit and register together, under the lock close_runtime closes
        # admission under: it either sees this action or refuses it.
        with self._lock:
            self._admit(f"the action {name!r}")
            self.actions[action.id] = action
        action.ctx, action.library = ctx, library
        self.hub.publish({"type": "action_started", **action.public()})
        self._run_action(action, lambda runner: runner.start(name, inputs or {}))
        return action.public()

    def _run_action(self, action: "Action", step: Callable[[Any], dict[str, Any]]) -> None:
        from .tools.workflows import _router

        def run() -> None:
            try:
                runner = workflows.Runner(action.library, action.ctx, _router(action.ctx))
                action.result = step(runner)
                action.run = action.result.get("run", action.run)
                action.status = action.result.get("status", "finished")
            except (Refusal, workflows.DefinitionError, KeyError) as exc:
                action.status = "failed"
                action.result = {"error": str(exc)}
            except Exception as exc:                        # noqa: BLE001
                action.status = "failed"
                action.result = {"error": f"{type(exc).__name__}: {exc}"}
            self.hub.publish({"type": "action_done", **action.public(),
                              "result": action.result})
        threading.Thread(target=run, daemon=True, name=f"action-{action.name}").start()

    def cancel_action(self, action_id: str) -> dict[str, Any]:
        action = self.actions.get(action_id)
        if action is None:
            raise ApiError(404, f"no action {action_id!r}")
        action.cancel.set()
        return {"cancelling": action_id}

    @mutation_entry("the action resume")
    def resume_action(self, action_id: str, choices: dict[str, str] | None = None) -> dict[str, Any]:
        """Continue a paused run from its chip: with the person's route choice when a routing
        step paused, or as it stands once a routing model is set (2026-11-19, WF-D4: a paused
        chip had no control and stayed paused after the run finished elsewhere)."""
        self._sync_actions()
        action = self.actions.get(action_id)
        if action is None:
            raise ApiError(404, f"no action {action_id!r}")
        if action.status != "paused" or not action.run:
            raise ApiError(409, f"{action.name} is {action.status}, not paused")
        if action.ctx is None:
            raise ApiError(409, "this run was started by an earlier Core; resume it from Chat "
                                "with run_resume")
        with self._lock:
            self._admit(f"the action {action.name!r}")
        action.cancel.clear()
        action.status = "running"
        self.hub.publish({"type": "action_progress", **action.public()})
        picked = {str(k): str(v) for k, v in (choices or {}).items()}
        def resume(runner):
            from dataclasses import replace
            runner.ctx = replace(runner.ctx, extras={**runner.ctx.extras, "_person_scope_resume": True})
            return runner.resume(action.run, picked or None)

        self._run_action(action, resume)
        return action.public()

    def actions_view(self) -> list[dict[str, Any]]:
        self._sync_actions()
        return [a.public() for a in self.actions.values()]

    def dismiss_action(self, action_id: str) -> dict[str, Any]:
        """Clear a finished, failed or paused chip. A paused run stays resumable with
        run_resume; only the chip goes."""
        action = self.actions.get(action_id)
        if action is None:
            raise ApiError(404, f"no action {action_id!r}")
        if action.status == "running":
            raise ApiError(409, f"{action.name} is still running; cancel it first")
        self.actions.pop(action_id, None)
        self.hub.publish({"type": "action_dismissed", "id": action_id})
        return {"dismissed": action_id}

    def _sync_actions(self) -> None:
        """A paused chip follows its run: a run finished by run_resume elsewhere (Chat, MCP)
        no longer shows as paused here."""
        store = workflows.RunStore(self.vault)
        for action in list(self.actions.values()):
            if action.status != "paused" or not action.run:
                continue
            try:
                status = store.status(action.run)
            except (workflows.DefinitionError, OSError, ValueError, IndexError):
                continue
            if status["status"] in ("finished", "failed", "cancelled"):
                action.status = "failed" if status["status"] == "failed" else "finished"
                last = status.get("last") or {}
                action.result = {"run": action.run, "status": action.status,
                                 "outputs": last.get("outputs"),
                                 "error": (last.get("result") or {}).get("detail", "")
                                 if status["status"] == "failed" else ""}

    # -- MCP servers ---------------------------
    def _mcp(self) -> Any:
        if self.mcp is None:
            raise ApiError(409, "outside MCP servers need the `mcp` extra: "
                                "pip install resource-librarian[mcp]")
        return self.mcp

    def skill_registry(self) -> dict[str, Any]:
        """The skill registry page, built now from the plugin's skills and the servers this
        library has installed (none when the `mcp` extra is absent)."""
        from . import skill_registry
        servers: list[dict[str, Any]] = []
        if self.mcp is not None:
            try:
                status = self.mcp_status()["servers"]
                defs = self.mcp.servers()
                # "on" means usable from this library: enabled, accepted and turned on here
                # (2026-11-19: a server installed but not enabled here showed as on).
                servers = [{"name": name, "enabled": bool(info.get("enabled", True))
                            and info.get("accepted", True) is not False
                            and info.get("library_enabled", True) is not False,
                            "tool_names": info.get("tool_names") or [],
                            "docs": (defs.get(name) or {}).get("docs")
                            or (defs.get(name) or {}).get("homepage") or ""}
                           for name, info in sorted(status.items())]
            except Exception:                           # noqa: BLE001 - the page never fails for a server
                servers = []
        return {"title": "Skill registry", "markdown": skill_registry.render_markdown(servers)}

    def mcp_status(self) -> dict[str, Any]:
        mcp = self._mcp()
        from .mcp_client import redacted_args
        status = mcp.status()
        servers = mcp.servers()
        out = {name: {**status.get(name, {}), "command": d.get("command", ""),
                      "args": redacted_args(d.get("args") or []),
                      "env": sorted((d.get("env") or {}).keys()),
                      "tool_names": mcp.tool_names(name)}
               for name, d in servers.items()}
        for name in [n for n, s in status.items() if s.get("library_owned")]:
            # The library's own service, shown as what it is: its endpoint, never its token,
            # and the mcp.json entry it stands in for is not what runs.
            owned = getattr(mcp, "builtin", lambda _n: None)(name) or {}
            geo = self.geo_status() if name == GEO_SERVER else {}
            out[name] = {**status[name], "url": owned.get("url", ""),
                         "headers": sorted((owned.get("headers") or {}).keys()),
                         "shadows_mcp_json": name in servers, "tool_names": mcp.tool_names(name),
                         # Why it is not connected, when it is not: the service's own state.
                         "service": {key: geo[key] for key in
                                     ("state", "error", "configured", "plugin_state", "contract_reason")}
                         if name == GEO_SERVER else None}
        return {"servers": out,
                "config_dir": str(mcp.config_dir),
                "tool_settings": dict(self.broker.settings)}

    @mutation_entry("the MCP configuration update")
    def mcp_save_config(self, servers: Any) -> dict[str, Any]:
        mcp = self._mcp()
        if not isinstance(servers, dict):
            raise ApiError(400, "mcpServers is a JSON object")
        mcp.save_config({"mcpServers": servers})
        mcp.sync()
        return self.mcp_status()

    @mutation_entry("the MCP server acceptance")
    def mcp_accept(self, name: str) -> dict[str, Any]:
        mcp = self._mcp()
        try:
            mcp.accept(name)
        except ValueError as exc:
            raise ApiError(404, str(exc)) from exc
        mcp.sync()
        return self.mcp_status()

    @mutation_entry("the MCP server update")
    def mcp_add_server(self, name: str, definition: Any) -> dict[str, Any]:
        """One server, added or replaced - a skills-registry install, or a
        person's own hand-configured entry. Saving it here *is* the accept
        gesture: the person just supplied these connection details themselves,
        so there is nothing left to confirm."""
        mcp = self._mcp()
        if not name:
            raise ApiError(400, "name is required")
        if not isinstance(definition, dict):
            raise ApiError(400, "server is a JSON object")
        mcp.set_server(name, definition)
        mcp.accept(name)
        # Installed from inside this library, so it is on here - and only here:
        # every other library still decides for itself (off until it does).
        mcp.set_library_enabled(name, True)
        mcp.sync()
        return self.mcp_status()

    @mutation_entry("the library MCP setting")
    def mcp_set_library_enabled(self, name: str, enabled: bool) -> dict[str, Any]:
        mcp = self._mcp()
        try:
            mcp.set_library_enabled(name, bool(enabled))
        except KeyError:
            raise ApiError(404, f"no server {name!r}") from None
        mcp.sync()
        return self.mcp_status()

    @mutation_entry("the MCP server setting")
    def mcp_set_enabled(self, name: str, enabled: bool) -> dict[str, Any]:
        mcp = self._mcp()
        servers = mcp.servers()
        if name not in servers:
            raise ApiError(404, f"no server {name!r}")
        mcp.set_server(name, {**servers[name], "enabled": bool(enabled)})
        mcp.sync()
        return self.mcp_status()

    @mutation_entry("the MCP server removal")
    def mcp_remove_server(self, name: str) -> dict[str, Any]:
        mcp = self._mcp()
        mcp.remove_server(name)
        mcp.sync()
        return self.mcp_status()

    def mcp_registry_search(self, query: str) -> dict[str, Any]:
        return self._mcp().search_registry(query)

    # -- settings pages ------------------------------------------------------
    @mutation_entry("the key update")
    def save_key(self, provider: str, key: str, overwrite: bool = False) -> dict[str, Any]:
        from .keys import SEARCH_KEYS
        if provider not in PRESETS and provider not in SEARCH_KEYS:
            raise ApiError(400, f"unknown provider {provider!r}")
        before = self.keys.status(provider)
        if before.get("saved") and not overwrite:
            label = PROVIDER_LABELS.get(provider, provider.capitalize())
            raise ApiError(409, "a key is already saved", confirm=(
                f"Replace the saved {label} key? The old key is removed and can't be "
                f"recovered from here."))
        try:
            status = self.keys.save(provider, key)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc
        except PermissionError as exc:
            raise ApiError(409, str(exc), managed_by="obsidian") from exc
        except OSError as exc:
            raise ApiError(503, f"could not save the key: {exc}") from exc
        return {**status, "check": self.check(provider)}

    @mutation_entry("the key migration")
    def migrate_keys_to_keychain(self, *, confirm: bool = False) -> dict[str, Any]:
        """Perform the person's explicit fallback-key migration request."""
        if not confirm:
            raise ApiError(409, "confirm keychain migration", confirm=(
                "Move all saved fallback-file credentials into this Windows user's credential store? "
                "No credential values will be shown or sent to the browser."))
        try:
            return self.keys.migrate_to_keychain()
        except PermissionError as exc:
            raise ApiError(409, str(exc), managed_by="obsidian") from exc
        except OSError as exc:
            raise ApiError(503, f"could not migrate credentials to the operating-system keychain: {exc}") from exc

    def usage(self, provider: str) -> dict[str, Any]:
        """One best-effort read of account balance/usage, and the provider's
        own dashboard either way. Never raises: a failure here is answered,
        not surfaced as a 500, since it is expected for most providers."""
        dashboard = DASHBOARDS.get(provider, "")
        try:
            made = self._provider_for({"provider": provider})
        except ProviderError as exc:
            return {"ok": False, "error": str(exc), "dashboard": dashboard}
        if made is None:
            return {"ok": False, "error": f"{provider} is not configured", "dashboard": dashboard}
        try:
            data = made.usage()
        except ProviderError as exc:
            return {"ok": False, "error": str(exc), "dashboard": dashboard}
        out: dict[str, Any] = {"ok": True, "dashboard": dashboard, "unofficial": True}
        if provider == "deepinfra" and isinstance(data, dict) and "stripe_balance" in data:
            from . import deepinfra_api

            normalized = deepinfra_api.normalize_stripe_balance(data.get("stripe_balance"))
            credit_rem = data.get("credit_remaining_usd")
            owed = data.get("amount_owed_usd")
            bal_norm = data.get("balance_usd")
            out.update(
                balance=bal_norm if bal_norm is not None else normalized["balance_usd"],
                credit_remaining_usd=(
                    credit_rem if credit_rem is not None else normalized["credit_remaining_usd"]
                ),
                amount_owed_usd=owed if owed is not None else normalized["amount_owed_usd"],
                raw_stripe_balance=data.get("stripe_balance"),
                balance_sign_convention=data.get("balance_sign_convention") or
                normalized["balance_sign_convention"],
                currency="USD",
                suspended=bool(data.get("suspended")),
                billing_type=str(data.get("billing_type") or ""),
            )
        return out

    def budget_status(self, session: str = "") -> dict[str, Any]:
        """Current spend, cross-process reservations, unknown liabilities, and ceiling state;
        with ``session``, also that chat thread's own calls and spend (R7)."""
        from .usage_log import budget_details, session_totals
        details = budget_details(self.vault)
        if session:
            details["session"] = session_totals(self.vault, session)
        return details

    def spend_reconcile(self, start_time: str = "", end_time: str = "", *, transport: Any = None) -> dict[str, Any]:
        """Reconcile local usage & reservation logs against DeepInfra billing APIs."""
        from . import deepinfra_api
        from .providers import _key
        try:
            api_key = _key("DEEPINFRA_API_KEY")
        except ProviderError:
            api_key = ""
        return deepinfra_api.reconcile_spend(
            self.vault, api_key=api_key, start_time=start_time, end_time=end_time, transport=transport
        )

    def spend_recovery_list(self) -> dict[str, Any]:
        """Person-facing local inventory for interrupted Core, TTS and media reservations."""
        from .financial_recovery import list_recoveries
        ctx = Context(tier="curate", vault=self.vault,
                      extras={"caller": "local-admin", "caller_kind": "person",
                              "authenticated_principal": "local-person"})
        return list_recoveries(ctx)

    def spend_recovery_resolve(self, owner: str, reservation_id: str, outcome: str,
                               evidence: str, cost_usd: float | None = None) -> dict[str, Any]:
        """Person-only HTTP administration; intentionally absent from the tool registry."""
        from .financial_recovery import resolve
        ctx = Context(tier="curate", vault=self.vault,
                      extras={"caller": "local-admin", "caller_kind": "person",
                              "authenticated_principal": "local-person"})
        return resolve(ctx, owner, reservation_id, outcome, evidence, cost_usd)

    @mutation_entry("the subfolder split")
    def folder_split(self, source_root: str, path: str) -> dict[str, Any]:
        """Materialize a staged review card for a clean inherited or auto-excluded subfolder."""
        from .folder_review import FolderReview
        try:
            card = FolderReview(self.vault).split_subfolder(source_root, path)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc
        return {"card": card}

    def check(self, provider: str) -> dict[str, Any]:
        from .keys import SEARCH_KEYS
        if provider == "github":
            return {"ok": True, "status": "Saved. Repository intake now reads GitHub's API "
                                          "with it (a much higher rate limit)"}
        if provider in SEARCH_KEYS:
            # Not called out to: a test search would spend one of the key's searches.
            from . import websearch
            used = websearch.backend(self.vault)
            return {"ok": True, "status": f"Saved. Web search now uses {used.capitalize()}"
                                          + ("" if used == provider else
                                             " (Brave is used first when both are set)")}
        try:
            made = self._provider_for({"provider": provider})
        except ProviderError as exc:
            return {"ok": False, "error": str(exc)}
        if made is None:
            return {"ok": False, "error": "not configured"}
        return made.check()

    def _model_sources(self) -> dict[tuple[str, str], dict[str, Any]]:
        """Every catalogued model Source, keyed by (provider, model_id), both
        lowercased so a live listing's id matches regardless of case."""
        try:
            rows = self.index_service.run(lambda index: list(index.conn.execute(
                "SELECT path, frontmatter FROM note WHERE shape = 'source' AND kind = 'model'")))
        except Exception:                                   # noqa: BLE001 - no index yet
            return {}
        out: dict[tuple[str, str], dict[str, Any]] = {}
        from .model_cards import identity, merge_profiles
        for row in rows:
            fm = json.loads(row["frontmatter"])
            key = identity(fm)
            if key[1]:
                out = merge_profiles(out, {key: {**fm, '_path': row['path']}})
        return out

    def _pending_models(self) -> set[tuple[str, str]]:
        """Model ids already queued for a person's review in staging, so the
        tile can say so instead of offering to profile them again."""
        try:
            items = StagingStore(self.vault).items("source")
        except Exception:                                   # noqa: BLE001
            return set()
        return {(str(i.get("fields", {}).get("provider") or "").lower(),
                str(i.get("fields", {}).get("model_id") or "").lower())
                for i in items if i.get("source_kind") == "model" and
                i["status"] in ("staged", "deferred")}

    def models(self, provider: str) -> dict[str, Any]:
        try:
            # A custom host is addressed by its registry id.  Legacy callers
            # still pass a provider preset, so this remains source-compatible
            # with the existing model tile while allowing Settings to discover
            # any OpenAI-compatible personal host.
            try:
                self.hosts.get(provider)
                choice = {"host_id": provider}
            except KeyError:
                choice = {"provider": provider}
            made = self._provider_for(choice)
            listed = made.models() if made is not None else []
        except ProviderError as exc:
            status = "offline" if provider == "local" else \
                "no key" if "is not set" in str(exc) else "error"
            return {"provider": provider, "status": status, "error": str(exc)[:300],
                    "models": []}
        chosen = {(t or {}).get("model"): i + 1
                  for i, t in enumerate(self.settings.data.get("tiers") or [])
                  if (t or {}).get("provider") == provider}
        own = self._model_sources()
        # A profile is knowledge about a model, not about a library:
        # this library's own notes, else what any library has profiled (kept in the user's
        # config directory), else the catalogue shipped with the package.
        _remember_profiles(own)
        shipped = _shipped_profiles()
        from .model_cards import merge_profiles
        profiles = merge_profiles(shipped, _remembered_profiles(), own)
        pending = self._pending_models()
        out = []
        for m in listed:
            entry: dict[str, Any] = {"id": m, "tier": chosen.get(m)}
            # Passive adapter evidence for the existing model picker.  This
            # does not run discovery/probes or change a selected model; the
            # current UI may ignore it until its compact status row lands.
            entry["adapter"] = self.invocation_runtime.adapter_summary(made, model_id=m)
            profile = profiles.get((provider, m.lower()))
            if profile:
                entry["profile"] = {
                    "path": profile.get("_path", ""), "modality": profile.get("modality"),
                    "shared": not profile.get("_path"),
                    "best_for": profile.get("best_for") or [],
                    "license_class": profile.get("license_class"),
                    "suggested_tier": profile.get("suggested_tier"),
                    "context_length": profile.get("context_length"),
                    'task_class': profile.get('task_class'),
                    'field_authorship': profile.get('_field_authorship', {}),
                    'field_sources': profile.get('_field_sources', {}),
                    "price_input_per_1m": profile.get("price_input_per_1m"),
                    "price_output_per_1m": profile.get("price_output_per_1m"),
                    # Tri-state (ROUTE-02): an unassessed capability is None, not
                    # False - only an explicit "no" may block a lead placement.
                    "tool_calling": _tri_state(profile.get("tool_calling")),
                    "reasoning": _tri_state(profile.get("reasoning")),
                    # An older note that predates ranks keeps the shipped evidence rank;
                    # a rank this library wrote itself wins.
                    "recommendation_rank": _rank(profile.get("recommendation_rank")) or
                    _rank((shipped.get((provider, m.lower())) or {}).get("recommendation_rank"))}
            elif (provider, m.lower()) in pending:
                entry["profiling"] = "queued"
            out.append(entry)
        return {"provider": provider, "status": "ready", "models": out}

    @staticmethod
    def _host_model_override_scope(tiers: list[dict[str, Any]]) -> str:
        """Bind a route-override choice to these exact normalized routes."""
        canonical = json.dumps(tiers, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return "host-model-override:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:20]

    def _host_model_override_checkpoint(self, tiers: list[dict[str, Any]], lead: dict[str, Any],
                                        *, checkpoint_id: str = "", reason: str = "") -> dict[str, Any]:
        """Require a durable UI decision before selecting an experimental lead.

        ``override`` was a free-text compatibility parameter in early 2.x.
        Keep it as a direct, person-originated approval path, but record the
        same structured checkpoint as Browser and Obsidian.  An agent cannot
        supply either route selection or a checkpoint id through this method.
        """
        scope = self._host_model_override_scope(tiers)
        if checkpoint_id:
            try:
                row = self.checkpoints.get(checkpoint_id)
            except KeyError as exc:
                raise ApiError(404, str(exc)) from exc
            if row.get("type") == "host_model_override" and row.get("scope") == scope and \
                    row.get("resolution") == "approve" and not row.get("expired"):
                return row
            raise ApiError(409, "approve the matching host/model override checkpoint before selecting this route",
                           checkpoint_record=row, checkpoint="host_model_override")

        create = lambda: self.checkpoints.ensure(
            "host_model_override", scope,
            evidence={"tiers": tiers, "lead": lead,
                      "consequence": "This route is experimental or no longer has current lead evidence. "
                                     "It will not be labelled verified."},
            choices=["approve", "cancel"], default="cancel", requester="person")
        row = self._serialized("host-model-override", create)
        self.hub.publish({"type": "checkpoint_created", "checkpoint": row})
        if reason.strip():
            # A compatibility caller has already made the explicit choice in
            # its own UI/CLI.  Persist that choice as a normal resolution so
            # it is auditable and never a magic bypass.
            if not row.get("resolution"):
                row = self._serialized("host-model-override",
                                       lambda: self.checkpoints.resolve(row["id"], "approve"))
                self.hub.publish({"type": "checkpoint_resolved", "checkpoint": row})
            if row.get("resolution") == "approve":
                return row
        if row.get("resolution") == "approve":
            return row
        raise ApiError(409,
                       f"{lead.get('model') or 'this route'} has not completed the lead qualification suite, "
                       "so it is not known to finish research tasks. Review the route consequences and choose "
                       "Approve only to use it experimentally.",
                       needs_override=True, lead=lead.get("model", ""), checkpoint="host_model_override",
                       checkpoint_record=row)

    def _clean_tiers(self, tiers: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not isinstance(tiers, list) or len(tiers) > 3:
            raise ApiError(400, "tiers is a list of up to three {provider|host_id, model}")
        clean = []
        for t in tiers:
            if not isinstance(t, dict) or not t.get("model"):
                raise ApiError(400, "each tier needs a provider or host id and a model id")
            host_id = str(t.get("host_id") or "")
            if host_id:
                try:
                    host = self.hosts.get(host_id)
                except KeyError as exc:
                    raise ApiError(400, str(exc)) from exc
                if not host.enabled:
                    raise ApiError(400, f"host {host.display_name!r} is disabled")
                clean.append({"host_id": host.id, "provider": host.id,
                              "model": str(t["model"])})
            elif t.get("provider") in PRESETS:
                provider = str(t["provider"])
                binding = self._binding_for_route("lead", t)
                if binding.host_id != "preset-" + provider:
                    # Discovery still accepts the 2.x provider spelling and
                    # base_urls map. Pin that same endpoint when the person
                    # selects a model; never switch a local listing to the
                    # preset URL merely because canonical bindings now exist.
                    bases = self.settings.data.get("base_urls") or {}
                    base = str(bases.get(provider) or t.get("base_url") or "").strip().rstrip("/")
                    try:
                        host = self.hosts.get(binding.host_id)
                        if not host.enabled:
                            raise ApiError(400, f"host {host.display_name!r} is disabled")
                        if host.base_url.rstrip("/") != base or host.protocol != PRESETS[provider]["protocol"]:
                            raise ApiError(409, "the migrated host endpoint changed; select the explicit host route")
                    except KeyError:
                        self._serialized("legacy-host-selection", lambda: self.hosts.upsert({
                            "id": binding.host_id, "display_name": f"Migrated {provider} route",
                            "protocol": PRESETS[provider]["protocol"], "base_url": base,
                            "auth_ref": PRESETS[provider].get("key_env", "")}))
                    clean.append({"host_id": binding.host_id, "provider": binding.host_id,
                                  "model": str(t["model"])})
                else:
                    clean.append({"provider": provider, "model": str(t["model"])})
            else:
                raise ApiError(400, "each tier needs a known provider or enabled host id and a model id")
        return clean

    @mutation_entry("the tier selection")
    def set_tiers(self, tiers: list[dict[str, Any]], override: str = "",
                  checkpoint_id: str = "") -> dict[str, Any]:
        return self._select_tiers(self._clean_tiers(tiers), override, checkpoint_id)

    def _select_tiers(self, clean: list[dict[str, Any]], override: str,
                      checkpoint_id: str, *, lead_only: bool = False) -> dict[str, Any]:
        # Benchmark tiers screen; completing tasks (M0) qualifies.
        # A lead that has not is taken only on a person's recorded override.
        lead = self.lead_status(clean)
        changes: dict[str, Any] = {"tiers": clean}
        if lead["status"] == "ineligible":
            self._host_model_override_checkpoint(clean, lead, checkpoint_id=checkpoint_id,
                                                 reason=override)
            overrides = dict(self.settings.data.get("lead_overrides") or {})
            overrides[lead["model"]] = {"reason": (override.strip() or
                                                  "approved via host/model override checkpoint")[:300],
                                       "at": now_iso()}
            changes["lead_overrides"] = overrides

        def persist() -> None:
            if lead_only:
                rows = self.role_routes.raw()
                rows["lead"] = self._revised_binding(
                    rows.get("lead"), self._binding_for_route("lead", clean[0]))
                # A fresh Lead selection also creates the normal inherited
                # defaults if this vault previously had no chat selection.
                for role, binding in self._legacy_chat_bindings(clean[:1]).items():
                    rows.setdefault(role, binding)
            else:
                rows = self._chat_bindings_for_tiers(clean)
            changes["tiers"] = self._tiers_projection(rows, clean)
            self.role_routes.save(rows)
            self.settings.update_in_operation(**changes)

        self._serialized("role-route-settings", persist)
        self.hub.publish({"type": "tiers_changed", "tiers": changes["tiers"]})
        return {"tiers": changes["tiers"], "lead": self.lead_status(changes["tiers"])}

    @mutation_entry("the lead selection")
    def set_lead(self, route: Any, override: str = "", checkpoint_id: str = "") -> dict[str, Any]:
        """Assign position 1 only (ROUTE-01).

        "Use as lead" and the release-lead selection used to send a one-item
        tier list, which silently removed the Scribe and Clerk positions.  The
        stored positions 2-3 pass through the same validation unchanged.
        """
        if not isinstance(route, dict):
            raise ApiError(400, "lead is one {provider|host_id, model}")
        kept = [dict(t) for t in (self.settings.data.get("tiers") or [])[1:3] if isinstance(t, dict)]
        # Validate through the same API boundary, then patch only the Lead
        # binding. Inherited roles retain their references rather than being
        # frozen into copies of the prior route.
        clean = self._clean_tiers([route])[0]
        return self._select_tiers([clean, *kept], override, checkpoint_id, lead_only=True)

    @mutation_entry("the role selection")
    def set_role_route(self, role: str, route: Any) -> dict[str, Any]:
        """Select one non-lead role's model, and only that role's.

        A Clerk, Scribe or research-helper choice used to go through the whole tier list, which
        re-checks the Lead: a library whose Lead had no fresh qualification could not change its
        Clerk at all. Selection is configuration; whether the model may be *used* stays with the
        role's own qualification, enforced before every call (`_require_profile_qualification`),
        so an unscreened choice is recorded but its tasks queue until it is qualified.
        """
        if role not in CHAT_ROLES or role == "lead":
            raise ApiError(400, "role is scribe, clerk, research_helper, oracle or repair; choose the lead "
                                "with set_lead")
        if route is None and role in EXTRA_ROLES:
            # Emptying the oracle or repair slot: with none assigned, offering claims are held.
            def clear_slot() -> None:
                rows = self.role_routes.raw()
                if rows.pop(role, None) is not None:
                    self.role_routes.save(rows)
            self._serialized("role-route-settings", clear_slot)
            self.hub.publish({"type": "tiers_changed", "role": role})
            return {"role": role, "route": None, "cleared": True, "usable": False}
        if not isinstance(route, dict):
            raise ApiError(400, "route is one {provider|host_id, model}")
        clean = self._clean_tiers([route])[0]
        binding = self._binding_for_route(role, clean)
        saved: dict[str, Any] = {}

        def persist() -> None:
            rows = self.role_routes.raw()
            rows[role] = self._revised_binding(rows.get(role), binding)
            hints = [dict(t) for t in (self.settings.data.get("tiers") or []) if isinstance(t, dict)]
            self.role_routes.save(rows)
            projected = self._tiers_projection(rows, hints)
            if projected:
                self.settings.update_in_operation(tiers=projected)
            saved.update(host_id=rows[role].host_id, model=rows[role].model_id)

        self._serialized("role-route-settings", persist)
        self.hub.publish({"type": "tiers_changed", "role": role})
        qualification = self.qualification_status(saved["host_id"], saved["model"], role)
        return {"role": role, "route": saved, "qualification": qualification,
                "usable": bool((qualification.get("qualification") or {}).get("fresh")),
                "warnings": self.route_warnings(role, saved["host_id"], saved["model"])}

    def route_warnings(self, role: str, host_id: str, model: str) -> list[dict[str, Any]]:
        """Visible warnings for an assignment; never a block. A route whose recorded runs have a
        median latency above half the role's timeout will lose attempts to it (H2, 2026-12-04)."""
        from .hosts import latency_near_timeout
        from .providers import provider_timeout, role_timeout_for
        warnings: list[dict[str, Any]] = []
        try:
            seconds = role_timeout_for(self.vault.config(), role)
            if not seconds:
                try:
                    seconds = provider_timeout(self._configured_provider({"host_id": host_id, "model": model}))
                except Exception:                           # noqa: BLE001 - a warning never fails assignment
                    seconds = 120.0
            found = latency_near_timeout(self.qualifications.runs_for(host_id, model, role), seconds)
        except Exception:                                   # noqa: BLE001
            return warnings
        if found:
            warnings.append({"role": role, "model": model, **found})
        return warnings

    def role_slots(self) -> dict[str, Any]:
        """The oracle and repair slots for Settings: the assignment, its own qualification, and whether
        the model differs from the Lead's (`oracle.independence`). Reads; decides nothing."""
        from .oracle import independence
        rows = self.role_routes.raw()
        slots = []
        for role in EXTRA_ROLES:
            binding = rows.get(role)
            assigned = binding is not None and bool(binding.model_id) and not binding.inherits_from
            qualification: dict[str, Any] | None = None
            if assigned:
                try:
                    qualification = self.qualification_status(binding.host_id, binding.model_id, role)
                except Exception as exc:                  # noqa: BLE001 - a status read never fails the page
                    qualification = {"qualification": None, "error": str(exc)[:200]}
            q = (qualification or {}).get("qualification") or {}
            from .providers import REASONING_EFFORTS, reasoning_effort_for
            try:
                effort = (reasoning_effort_for(self.vault.config(), role, binding.model_id)
                          if assigned else "")
            except ValueError:
                effort = ""
            model_override = bool(assigned and str(((self.vault.config().get("reasoning") or {})
                                                    .get("models") or {}).get(binding.model_id) or "").strip())
            slots.append({"role": role, "assigned": assigned,
                          "reasoning_effort": effort, "reasoning_efforts": list(REASONING_EFFORTS),
                          "reasoning_effort_from_model": model_override,
                          "output_budgets": self._role_output_budgets(role) if assigned else None,
                          "route": {"host_id": binding.host_id, "model": binding.model_id} if assigned else None,
                          "qualification": {"status": q.get("status"), "fresh": bool(q.get("fresh"))} if assigned else None,
                          "work_evidence": (self._work_evidence(binding.host_id, binding.model_id, role)
                                            if assigned and role in WORK_PROBED_ROLES else None),
                          "independence": independence(self.vault, "lead", role)})
        return {"slots": slots,
                "note": "With no oracle assigned, offering claims are held for a person."}

    def _role_output_budgets(self, role: str) -> dict[str, Any] | None:
        """What each review task asks for and what the saved profile lets through, resolved by the
        same function a call uses, so Settings cannot promise more than is sent.
        Reads; the route minimum is not known until a task picks its route."""
        from .agent_runtime import resolve_output_budget
        from .clerk import KINDS
        from .research_verdict import KIND as VERDICT
        try:
            profile = self.profiles.get(role)
        except Exception:                                  # noqa: BLE001 - a status read never fails the page
            return None
        tasks = {"review": KINDS["review"].max_tokens, "research_verdict": VERDICT.max_tokens}
        return {"profile_ceiling": profile.output_budget,
                "tasks": {name: {k: v for k, v in resolve_output_budget(
                    asked, profile.output_budget).trace().items()
                    if k in ("requested", "effective", "limiting", "reduced")}
                    for name, asked in tasks.items()}}

    def _work_evidence(self, host_id: str, model: str, role: str) -> dict[str, Any]:
        """Whether work tickets will accept this Oracle or Doctor route: its three work-role runs at
        the route's current fingerprints and effort (work_qualification.require, the gate prepare uses).

        F-R3-15: an Oracle profile change re-marked the behaviour fingerprint, so
        prepare refused the Oracle while Settings still showed it qualified (a soft change keeps the
        chat qualification fresh), and the person had no control to run the probes again. Reads."""
        from .providers import reasoning_effort_for
        from .work_qualification import require
        try:
            require(self.qualifications, host_id=host_id, model=model, role=role,
                    fingerprints=self._qualification_fingerprints(host_id, model, role),
                    effort=reasoning_effort_for(self.vault.config(), role, model))
            return {"current": True, "detail": ""}
        except Exception as exc:                          # noqa: BLE001 - a status read never fails the page
            from .work_context import redact
            return {"current": False, "detail": redact(str(exc))[:300]}

    @mutation_entry("a role's reasoning effort")
    def set_role_effort(self, role: str, effort: str) -> dict[str, Any]:
        """Settings -> the Oracle or Doctor slot: `[reasoning] <role>`, '' for the model's default.

        Why there is a bound (OWN-R3-1): the reasoning Oracle's
        verdict review ran out of output on thinking in about 40% of runs ("could not complete
        the bounded review"), and the Lead errors it would have caught reached the person. The
        setting existed only as hand-edited config. Changing it stales the work-role evidence
        (keyed on effort), so the slot asks for its probes again; it swaps no model."""
        from .providers import checked_reasoning_effort
        if role not in EXTRA_ROLES:
            raise ApiError(400, f"the reasoning effort here is for {', '.join(EXTRA_ROLES)}, not {role!r}")
        try:
            value = checked_reasoning_effort(effort, f"[reasoning] {role}")
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc

        def apply() -> dict[str, Any]:
            self.vault.set_setting("reasoning", role, value)
            return self.role_slots()
        return self._serialized("role-effort", apply)

    def probe_role_slot(self, role: str, *, checkpoint_id: str = "", confirm_spend: bool = False,
                        probe: Any = None) -> dict[str, Any]:
        """Run the assigned Oracle's or Doctor's three work-role probes again, after the person
        approves the spend (F-R3-15). The same probes and records as qualification; it changes no
        route and swaps no model (assign, not bind). ``probe`` is for tests."""
        if role not in WORK_PROBED_ROLES:
            raise ApiError(400, f"work-role probes are for {', '.join(WORK_PROBED_ROLES)}, not {role!r}")
        binding = self.role_routes.raw().get(role)
        if binding is None or not binding.model_id or binding.inherits_from:
            raise ApiError(409, f"assign the {role} before probing it")
        plan = self.qualification_plan(binding.host_id, binding.model_id, role, "L2")
        self._evaluation_spend_checkpoint(plan, confirm_spend=confirm_spend, checkpoint_id=checkpoint_id)
        from .work_qualification import run_work_probes
        result = run_work_probes(self, role, binding.model_id, host_id=binding.host_id, probe=probe)
        return {"role": role, "model": binding.model_id, "passed": bool(result.get("passed")),
                "diagnosis": result.get("diagnosis", ""), "runs": result.get("runs", []),
                "work_evidence": self._work_evidence(binding.host_id, binding.model_id, role)}

    def lead_status(self, tiers: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        if tiers is None:
            bound = self._role_choice("lead", validate_host=False)
            if bound is None:
                return {"status": "none"}
            # Retain the compatibility display spelling when it identifies
            # the same bound route; unrelated edits to app.json cannot
            # change what execution or qualification uses.
            selected = (self.settings.data.get("tiers") or [bound])[0]
            same = (self._binding_for_route("lead", selected).host_id == bound["host_id"] and
                    selected.get("model") == bound["model"])
            tiers = [selected if same else bound]
        if not tiers:
            return {"status": "none"}
        route = tiers[0]
        display_host = str(route.get("host_id") or route.get("provider") or "")
        host_id = "preset-" + display_host if display_host in PRESETS and not route.get("host_id") else display_host
        key = f"{display_host}/{route['model']}"
        overrides = self.settings.data.get("lead_overrides") or {}
        override = overrides.get(f"{host_id}/{route['model']}") or overrides.get(key)
        if not override and host_id.startswith("preset-"):
            override = overrides.get(f"{host_id[len('preset-'):]}/{route['model']}")
        model = str(route["model"])
        current = self._qualification_fingerprints(host_id, model, "lead")
        qualification, _ = self._refresh_qualification_route(host_id, model, "lead", current)
        # Local L3 remains valid independently of a bundled release record.
        # A persisted ``verified_release`` marker cannot bypass the manifest
        # and account-probe checks below.
        if qualification is not None and qualification.status == "verified_local" and qualification.fresh():
            return {"status": "eligible", "model": key, "result": qualification.status,
                    "evidence": qualification.evidence_runs,
                    "advisory": qualification.invalidation}
        # Release L3 evidence only applies if this Core/endpoint contract is
        # still compatible and this person's account has a fresh matching L1
        # probe.  A development template, expiry or integrity failure is not
        # a convincing-looking default lead.
        contract = self._release_contract(host_id)
        release_lead, release_reason = release_lead_for_route(host_id, model, contract=contract)
        if release_lead is not None:
            probe = self.qualifications.matching_l1_probe(
                host_id=host_id, model_id=model, role="lead",
                compatibility_fingerprint=current["compatibility"],
                observed_model=str(release_lead.get("model_version") or ""),
            )
            if probe is not None:
                return {"status": "eligible", "model": key, "result": "verified_release",
                        "release_lead": release_lead.get("id"),
                        "evidence": release_lead.get("qualification_artifacts", []),
                        "account_probe": probe.id,
                        "advisory": qualification.invalidation if qualification is not None else ""}
            return {"status": "release_probe_required", "model": key,
                    "result": "verified_release", "release_lead": release_lead.get("id"),
                    "reason": "bundled release evidence is valid; run the matching account L1 probe",
                    "l1_plan": self.qualification_plan(host_id, model, "lead", "L1")}
        if release_reason:
            if override:
                return {"status": "override", "model": key, "release_reason": release_reason, **override}
            return {"status": "ineligible", "model": key, "reason": release_reason,
                    "result": qualification.status if qualification is not None else "experimental",
                    "evidence": qualification.evidence_runs if qualification is not None else []}
        if qualification is not None and qualification.status in ("verified_local", "verified_release"):
            return {"status": "ineligible", "model": key,
                    "reason": "qualification evidence is expired or missing its freshness date",
                    "result": qualification.status, "evidence": qualification.evidence_runs,
                    "advisory": qualification.invalidation}
        listed = {f"{e.get('provider')}/{e.get('model')}": e for e in ELIGIBLE_LEADS()}
        if key in listed:
            return {"status": "eligible", "model": key, "result": listed[key].get("result", "")}
        if override:
            return {"status": "override", "model": key, **override}
        return {"status": "ineligible", "model": key}

    @mutation_entry("the context setting")
    def set_context(self, working_context: str | None = None,
                    reply_length: str | None = None, stance: str | None = None
                    ) -> dict[str, Any]:
        changes: dict[str, Any] = {}
        if working_context is not None:
            changes["working_context"] = str(working_context)[:8000]
        if reply_length is not None:
            if reply_length not in LENGTHS and len(reply_length) > 300:
                raise ApiError(400, "a custom reply length is a short instruction")
            changes["reply_length"] = reply_length
        if stance is not None:
            if stance not in STANCES:
                raise ApiError(400, f"stance is one of {sorted(STANCES)}")
            changes["stance"] = stance
        self.settings.update(**changes)
        return {k: self.settings.data[k] for k in ("working_context", "reply_length", "stance")}

    @mutation_entry("the permission mode")
    def set_mode(self, mode: str) -> dict[str, Any]:
        if mode not in MODES:
            raise ApiError(400, f"mode is one of {MODES}")
        self.settings.update(mode=mode)
        return self.broker.set_mode(mode)

    def library(self) -> dict[str, Any]:
        config = self.vault.config()
        return {"promotion": config.get("promotion", {}), "usage": config.get("usage", {}),
                "clerk": {k: v for k, v in config.get("clerk", {}).items()
                          if "key" not in k.lower()},
                "search": config.get("search", {}),
                "doctor": [c.to_dict() for c in doctor.checks(self.vault, self.mcp)]}

    # -- key-safe DeepInfra media router (video, music, tts, video_processing) ----
    def media_models(self, service: str = "") -> dict[str, Any]:
        from . import media_router
        try:
            return media_router.list_models(self.vault, service=service)
        except media_router.MediaNotSent as exc:
            raise ApiError(400, str(exc)) from exc

    def media_estimate(self, body: dict[str, Any]) -> dict[str, Any]:
        from . import media_router
        params = body.get("params")
        files = body.get("files")
        if params is not None and not isinstance(params, dict):
            raise ApiError(400, "params must be a JSON object")
        if files is not None and not isinstance(files, dict):
            raise ApiError(400, "files must be a JSON object")
        try:
            return media_router.estimate(
                self.vault,
                service=str(body.get("service") or ""),
                model=str(body.get("model") or ""),
                params=params or {},
                files=files or None,
            )
        except media_router.MediaNotSent as exc:
            raise ApiError(400, str(exc)) from exc

    def media_invoke(self, body: dict[str, Any]) -> dict[str, Any]:
        from . import media_router
        params = body.get("params")
        files = body.get("files")
        output_dir = str(body.get("output_dir") or "").strip()
        if not output_dir:
            raise ApiError(400, "output_dir is required")
        if params is not None and not isinstance(params, dict):
            raise ApiError(400, "params must be a JSON object")
        if files is not None and not isinstance(files, dict):
            raise ApiError(400, "files must be a JSON object")
        raw_max = body.get("max_cost_usd")
        if raw_max is not None:
            import math
            if isinstance(raw_max, bool):
                raise ApiError(400, "max_cost_usd must be a finite non-negative number")
            try:
                max_cost: float | None = float(raw_max)
            except (TypeError, ValueError) as exc:
                raise ApiError(400, "max_cost_usd must be a finite non-negative number") from exc
            if not math.isfinite(max_cost) or max_cost < 0.0:
                raise ApiError(400, "max_cost_usd must be a finite non-negative number")
        else:
            max_cost = None
        try:
            return media_router.invoke(
                self.vault,
                service=str(body.get("service") or ""),
                model=str(body.get("model") or ""),
                params=params or {},
                files=files or None,
                output_dir=output_dir,
                filename_stem=str(body.get("filename_stem") or ""),
                max_cost_usd=max_cost,
                request_id=str(body.get("request_id") or ""),
            )
        except media_router.MediaNotSent as exc:
            raise ApiError(400, str(exc)) from exc
        except media_router.MediaOutcomeUncertain as exc:
            raise ApiError(409, exc.code, effect_uncertain=exc.effect_uncertain,
                           reservation_id=exc.reservation_id,
                           transition=exc.transition, retryable=False) from exc
        except media_router.MediaTransitionConflict as exc:
            raise ApiError(409, exc.code, reservation_id=exc.reservation_id,
                           transition=exc.transition,
                           recorded_transition=exc.recorded_transition,
                           retryable=False) from exc
        except media_router.MediaRouterError as exc:
            raise ApiError(502, str(exc)) from exc

    def review_call(self, kind: str, body: dict[str, Any]) -> dict[str, Any]:
        """Video-review calls: `vision` (frames -> text), `transcribe` (audio -> text), `voice` (create a voice)."""
        from . import media_router, review_router
        raw_max = body.get("max_cost_usd")
        max_cost: float | None = None
        if raw_max is not None:
            import math
            if isinstance(raw_max, bool):
                raise ApiError(400, "max_cost_usd must be a finite non-negative number")
            try:
                max_cost = float(raw_max)
            except (TypeError, ValueError) as exc:
                raise ApiError(400, "max_cost_usd must be a finite non-negative number") from exc
            if not math.isfinite(max_cost) or max_cost < 0.0:
                raise ApiError(400, "max_cost_usd must be a finite non-negative number")
        try:
            if kind == "vision":
                images = body.get("images")
                if not isinstance(images, list) or not all(isinstance(i, str) for i in images):
                    raise ApiError(400, "images must be a list of file paths")
                return review_router.vision(
                    self.vault, model=str(body.get("model") or ""), prompt=str(body.get("prompt") or ""),
                    images=images, system=str(body.get("system") or ""),
                    max_tokens=int(body.get("max_tokens") or 1500), max_cost_usd=max_cost)
            if kind == "transcribe":
                return review_router.transcribe(
                    self.vault, model=str(body.get("model") or ""), audio_path=str(body.get("audio") or ""),
                    language=str(body.get("language") or ""),
                    duration_hint_s=float(body.get("duration_hint_s") or 0.0), max_cost_usd=max_cost)
            if kind == "voice":
                return review_router.create_voice(
                    self.vault, audio_path=str(body.get("audio") or ""), name=str(body.get("name") or ""),
                    description=str(body.get("description") or ""),
                    confirm_upload=body.get("confirm_upload") is True)
        except (TypeError, ValueError) as exc:
            raise ApiError(400, f"bad request: {exc}") from exc
        except media_router.MediaNotSent as exc:
            raise ApiError(400, str(exc)) from exc
        except media_router.MediaRouterError as exc:
            raise ApiError(502, str(exc)) from exc
        raise ApiError(404, f"unknown review call {kind!r}")

    # -- service models: slots 4-7, kept per library ----
    SERVICE_SLOTS = (("ocr", 4, "OCR", "reads PDF pages that have no text layer"),
                     ("tts", 5, "Text to speech", "reads a note or a reply aloud"),
                     ("embeddings", 6, "Embeddings", "the vectors search uses"),
                     ("stt", 7, "Speech to text", "turns an audio recording into text"))

    def services(self) -> dict[str, Any]:
        from . import ocr
        from .service_adapters import binding as service_binding
        import tomllib
        own: dict[str, Any] = {}
        if self.vault.config_path.is_file():
            with self.vault.config_path.open("rb") as handle:
                own = tomllib.load(handle).get("services") or {}
        chosen = ocr.choice(self.vault)
        slots = []
        for name, number, label, job in self.SERVICE_SLOTS:
            row: dict[str, Any] = {"slot": name, "number": number, "label": label, "job": job}
            if name == "ocr":
                # `default`: still the value a new library starts with (init writes it)
                row.update(chosen or {"provider": "", "model": ""}, built=True,
                           default=own.get("ocr", DEFAULT_CONFIG["services"]["ocr"]) ==
                           DEFAULT_CONFIG["services"]["ocr"])
            elif name == "embeddings":
                row.update(self._embeddings_status(), built=True)
            elif name == "tts":
                from . import tts
                row.update(tts.choice(self.vault) or {"provider": "", "model": ""}, built=True,
                           default=own.get("tts", tts.DEFAULT) == tts.DEFAULT,
                           # this library's speech spend, not every vault's (finding #7)
                           spent_usd=round(tts.spent(vault=self.vault), 4), cap_usd=tts.cap_usd(self.vault))
            elif name == "stt":
                from . import stt
                row.update(stt.choice(self.vault) or {"provider": "", "model": ""}, built=True,
                           default=False)
            else:
                row.update(provider="", model="", built=False)       # planned (P4b)
            # Service contracts are independent of agent-chat expectations.
            # This is passive selection evidence only: it never probes,
            # changes a configured model, or upgrades qualification.
            if row.get("model"):
                if name == "embeddings":
                    from . import embed
                    row["adapter"] = embed.adapter_summary(str(row.get("spec") or ""), vault=self.vault)
                else:
                    from .service_routes import resolve as service_route
                    selected = service_route(self.vault, name)
                    row["adapter"] = service_binding(name, selected.contract_provider if selected else "",
                                                     str(row.get("model") or "")).summary()
            binding = self.role_routes.resolve(name)
            row["binding"] = binding.public() if binding is not None else None
            try:
                from .service_routes import resolve as service_route, ServiceRouteError
                selected = service_route(self.vault, name, validate=True)
                row["route_status"] = "selected" if selected else "unconfigured"
            except ServiceRouteError as exc:
                row["route_status"], row["route_error"] = "unavailable", str(exc)
            slots.append(row)
        return {"slots": slots}

    def _embeddings_status(self) -> dict[str, Any]:
        """Slot 6: the model, how much of the library it has embedded, what the rest would
        take, which intents use it, and the last lexical-vs-hybrid measurement."""
        from . import embed
        spec = embed.spec_for(self.vault)
        out: dict[str, Any] = {"provider": "", "model": "", "spec": spec,
                               "vector_intents": self.vault.setting("search", "vector_intents")}
        if not spec:
            return out
        kind, _, rest = spec.partition(":")
        provider, model = (rest.split(":", 1) if kind == "api" else (kind, rest))
        out.update(provider=provider, model=model,
                   legacy=not self.vault.setting("services", "embeddings"))
        name = embed.storage_model(spec)       # as VectorSearch stores it
        price = None
        if kind == "api":
            profile = self._model_sources().get((provider, model.lower())) or {}
            price = profile.get("price_input_per_1m")
        def measure(index: Any) -> dict[str, Any]:
            index.refresh()                               # count what is there now
            representation_ok = embed.representation_current(index, spec)
            return {"chunks": int(index.conn.execute(
                        "SELECT COUNT(DISTINCT hash) FROM chunk WHERE role != 'document'").fetchone()[0]),
                    "embedded": int(index.conn.execute(
                        "SELECT COUNT(*) FROM embedding WHERE model = ?", (name,)).fetchone()[0])
                    if representation_ok else 0,
                    "representation_stale": not representation_ok,
                    "estimate": embed.estimate(index, name, price)}
        out.update(self.index_service.run(measure))
        out["hosted"] = kind == "api"
        compared = self.vault.work("eval") / "vectors.json"
        if compared.is_file():
            try:
                out["comparison"] = json.loads(compared.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                pass
        return out

    def _capability_context(self, profile_id: str = "") -> dict[str, Any]:
        """Non-secret effective dispatch facts for the Manager projection.

        This is a read-only projection of the same profile, binding, host,
        allow-list and qualification records used at dispatch. It never
        discovers models, probes a host or creates qualification work. A fact
        that cannot be established is unavailable rather than guessed ready.
        """
        from . import content_roots

        selected = profile_id or str(self.settings.data.get("agent_profile") or "lead")
        profile_error = ""
        try:
            active = self.profiles.get(selected)
            active_role = self._profile_binding_role(active)
        except (KeyError, ValueError, ApiError) as exc:
            active, active_role, profile_error = None, "", str(exc)

        try:
            manifest = content_roots.load(self.vault.root)
            roots = list((manifest or {}).get("roots") or [
                {"path": ".", "access": "read_write"}])
            root_error = ""
        except (OSError, ValueError, Refusal) as exc:
            roots, root_error = [], str(exc)

        routes: dict[str, dict[str, Any]] = {}
        try:
            stored = self.role_routes.raw()
        except (OSError, ValueError) as exc:
            stored = {}
            route_store_error = str(exc)
        else:
            route_store_error = ""
        for role in CHAT_ROLES:
            row: dict[str, Any] = {"available": False, "role": role}
            if profile_error:
                row["reason"] = f"selected profile unavailable: {profile_error}"
                routes[role] = row
                continue
            if route_store_error:
                row["reason"] = f"route store unavailable: {route_store_error}"
                routes[role] = row
                continue
            try:
                binding = self.role_routes.resolve(role, stored)
                if binding is None or binding.source == "unconfigured":
                    raise ValueError("no route is configured")
                route = self._role_choice(role)
                if route is None:
                    raise ValueError("no route is configured")
                policy_profile = active if active is not None and role == active_role \
                    else self.profiles.get(role)
                permitted, reason = route_permitted(policy_profile, route)
                if not permitted:
                    raise ValueError(reason)
                qualification = self._passive_qualification(
                    str(route.get("host_id") or route.get("provider") or ""),
                    str(route.get("model") or ""), role)
                required = str(policy_profile.required_qualification or "screened")
                observed = str(qualification.get("status") or "experimental")
                floor_met = self._qualification_rank(required) == 0 or (
                    bool(qualification.get("fresh")) and
                    self._qualification_rank(observed) >= self._qualification_rank(required))
                # A retained 2.x Lead override is an explicit dispatch path.
                # Read it directly rather than calling lead_status(), whose
                # refresh path can create qualification work.
                if role == "lead" and policy_profile is active:
                    host_id, model = str(route.get("host_id") or ""), str(route.get("model") or "")
                    aliases = {f"{host_id}/{model}"}
                    if host_id.startswith("preset-"):
                        aliases.add(f"{host_id[7:]}/{model}")
                    floor_met = floor_met or any(
                        key in (self.settings.data.get("lead_overrides") or {}) for key in aliases)
                row.update({"host_id": str(route.get("host_id") or ""),
                            "model": str(route.get("model") or ""),
                            "profile": policy_profile.id,
                            "required_qualification": required,
                            "qualification": qualification,
                            "available": bool(floor_met),
                            "reason": ("effective route is configured and qualified" if floor_met else
                                       f"route is configured but does not have fresh {required} qualification")})
            except (KeyError, ValueError, ApiError) as exc:
                row["reason"] = str(exc)
            routes[role] = row
        return {"profile_id": selected, "profile_error": profile_error,
                "routes": routes, "roots": roots,
                **({"root_error": root_error} if root_error else {})}

    @mutation_entry("the service setting")
    def set_service(self, slot: str, provider: str, model: str, host_id: str = "") -> dict[str, Any]:
        from . import embed
        if slot not in ("ocr", "tts", "stt", "embeddings"):
            raise ApiError(400, f"slot {slot!r} is not built yet")
        host = None
        local_encoder = slot == "embeddings" and provider in embed.LOCAL_KINDS and not host_id
        if model and not local_encoder:
            wanted = host_id or ("preset-" + provider if provider in PRESETS else provider)
            try:
                host = self.hosts.get(wanted)
            except KeyError as exc:
                raise ApiError(400, str(exc)) from exc
            if not host.enabled or host.protocol != "openai":
                raise ApiError(400, "services require an enabled OpenAI-compatible host")
            if slot in ("tts", "stt"):
                if host.id != "preset-deepinfra" or host.base_url.rstrip("/") != PRESETS["deepinfra"]["base_url"]:
                    raise ApiError(400, "native speech services require the reviewed DeepInfra endpoint")
                provider = "deepinfra"
            elif host_id:
                provider = host.id
        selected_host = host.id if host is not None else ""
        if slot == "embeddings":
            # a new model starts with no intents using it: a person turns them on after
            # measuring (SM-8), and nothing is embedded until they start it (R17)
            def set_embeddings() -> dict[str, Any]:
                self._save_service_binding(slot, provider, model, host_id=selected_host)
                self.vault.set_setting("services", "embeddings", f"{provider}:{model}" if model else "")
                self.vault.set_setting("search", "vector_intents", [])
                return self.services()
            return self._serialized("service-settings", set_embeddings)
        if slot == "tts":
            from . import tts
            if model and (provider != "deepinfra" or model not in tts.PRICES):
                raise ApiError(400, f"text to speech runs on DeepInfra with a model whose price "
                                    f"is known, so its ${tts.CAP_USD:.2f} cap holds: "
                                    f"{', '.join(sorted(tts.PRICES))}")
            return self._serialized("service-settings", lambda: (
                self._save_service_binding(slot, provider, model, host_id=selected_host),
                self.vault.set_setting("services", "tts", f"{provider}:{model}" if model else ""),
                self.services())[-1])
        if slot == "stt":
            from . import stt
            if model:
                try:
                    stt.validate_choice(provider, model)
                except stt.SttError as exc:
                    raise ApiError(400, str(exc)) from exc
            return self._serialized("service-settings", lambda: (
                self._save_service_binding(slot, provider, model, host_id=selected_host),
                self.vault.set_setting("services", "stt", f"{provider}:{model}" if model else ""),
                self.services())[-1])
        if slot != "ocr":
            raise ApiError(400, f"slot {slot!r} is not built yet")
        return self._serialized("service-settings", lambda: (
            self._save_service_binding(slot, provider, model, host_id=selected_host),
            self.vault.set_setting("services", "ocr", f"{provider}:{model}" if model else ""),
            self.services())[-1])

    @mutation_entry("the vector-intent setting")
    def set_vector_intents(self, intents: list[str]) -> dict[str, Any]:
        from .search import INTENTS
        unknown = [i for i in intents if i not in INTENTS]
        if unknown:
            raise ApiError(400, f"not search intents: {unknown}")
        return self._serialized("service-settings", lambda: (
            self.vault.set_setting("search", "vector_intents", list(dict.fromkeys(intents))),
            self.services())[1])

    @mutation_entry("the service test")
    def test_service(self, slot: str, file: str = "", page: int = 1) -> dict[str, Any]:
        """One small, real call: the OCR model reads a sample line (R17's Test action)."""
        from . import ocr
        if slot == "embeddings":
            return self._test_embeddings()
        if slot == "tts":
            from . import tts
            try:
                out = tts.speak(self.vault, "Testing the read-aloud voice.", "test")
            except tts.TtsOutcomeUncertain as exc:
                return {"ok": False, "error": exc.code,
                        "effect_uncertain": exc.effect_uncertain,
                        "reservation_id": exc.reservation_id,
                        "transition": exc.transition, "retryable": False}
            except tts.TtsError as exc:
                return {"ok": False, "error": str(exc)[:300]}
            return {"ok": True, "read": "Testing the read-aloud voice.", "audio": out["audio"],
                    "cost_usd": out["cost_usd"]}
        if slot == "stt":
            from . import stt
            from . import usage_log
            try:
                return stt.probe(self.vault)
            except stt.SttOutcomeUncertain as exc:
                return {"ok": False, "error": exc.code,
                        "effect_uncertain": exc.effect_uncertain,
                        "reservation_id": exc.reservation_id,
                        "transition": exc.transition, "retryable": False}
            except (usage_log.ReservationDurabilityUncertain,
                    usage_log.ReservationTransitionConflict,
                    usage_log.ReservationAlreadyExists) as exc:
                result = {"ok": False, "error": exc.code,
                          "effect_uncertain": True,
                          "reservation_id": exc.reservation_id,
                          "transition": exc.transition, "retryable": False}
                if hasattr(exc, "recorded_transition"):
                    result["recorded_transition"] = exc.recorded_transition
                return result
            except stt.SttError as exc:
                return {"ok": False, "error": str(exc)[:300]}
        if slot != "ocr":
            raise ApiError(400, f"slot {slot!r} is not built yet")
        try:
            reader = ocr.endpoint(self.vault)
            if reader is None:
                return {"ok": False, "error": "no OCR model is chosen"}
            if file:
                from .read_access import source_path
                original = source_path(Context(vault=self.vault), file)
                if original.suffix.lower() != ".pdf" or type(page) is not int or page < 1:
                    raise ApiError(400, "Choose a PDF and a positive page number")
                got = reader.page_text(ocr.render_page(original, page - 1))
                return {"ok": bool(got.strip()), "read": got, "page": page, "response": getattr(reader, "last_response", {}),
                        "model": getattr(reader, "name", "")}
            got = reader.page_text(ocr.sample_png())
        except (ocr.OcrError, ProviderError) as exc:
            return {"ok": False, "error": str(exc)[:300]}
        return {"ok": "librarian reads this page" in got.lower(), "read": got[:300],
                "model": getattr(reader, "name", "")}

    # -- text to speech (slot 5): a reply (mode A) or the open document (mode B) ------
    @mutation_entry("the read-aloud plan")
    def tts_plan(self, text: str = "", path: str = "") -> dict[str, Any]:
        """Cut a reply, or the note at `path`, into the chunks it will be read in; nothing
        is spoken (or spent) until a chunk is asked for."""
        from . import tts
        if path:
            text, mode = self.read_file(path)["text"], "document"
        else:
            mode = "message"
        if not text.strip():
            raise ApiError(400, "nothing to read")
        chosen = tts.choice(self.vault)
        planned = tts.plan(text, chosen.get("model", ""))
        if not planned["chunks"]:
            raise ApiError(400, "nothing speakable in it")
        # Each explicit reading is a distinct logical paid round. Replays of one
        # plan/chunk reuse its request identity, while a newly requested reading
        # remains a separately authorized attempt even for identical text.
        plan_id = secrets.token_hex(8)
        self._tts_plans[plan_id] = (mode, planned["chunks"])
        while len(self._tts_plans) > 20:
            self._tts_plans.pop(next(iter(self._tts_plans)))
        return {"plan": plan_id, "mode": mode, "count": len(planned["chunks"]),
                **{k: planned[k] for k in ("chars", "estimate_usd", "spent_usd", "cap_usd")}}

    @mutation_entry("the read-aloud request")
    def tts_chunk(self, plan_id: str, index: int) -> dict[str, Any]:
        from . import tts
        if plan_id not in self._tts_plans:
            raise ApiError(404, "that reading has expired: start it again")
        mode, parts = self._tts_plans[plan_id]
        if not 0 <= index < len(parts):
            raise ApiError(400, f"chunk {index} is not one of 0-{len(parts) - 1}")
        try:
            out = tts.speak(self.vault, parts[index], mode,
                            request_id=f"{plan_id}:{index}")
        except tts.TtsOutcomeUncertain as exc:
            raise ApiError(409, exc.code, effect_uncertain=exc.effect_uncertain,
                           reservation_id=exc.reservation_id,
                           transition=exc.transition, retryable=False) from exc
        except tts.TtsError as exc:
            raise ApiError(402 if "cap" in str(exc) else 400, str(exc)) from exc
        return {"index": index, "count": len(parts), **out}

    def _test_embeddings(self) -> dict[str, Any]:
        """Slot 6's Test: two close sentences and a far one, embedded - the dimension, and
        whether the close pair is closer than the far one."""
        from . import embed, usage_log
        spec = embed.spec_for(self.vault)
        if not spec:
            return {"ok": False, "error": "no embedding model is chosen"}
        try:
            import numpy as np
            _, encode, _query_encode, _contract = embed.load_embedding_encoders(spec, vault=self.vault)
            vectors = np.asarray(encode(["a cat sat on the mat", "a kitten sat on a mat",
                                         "quarterly tax filing deadlines"]), dtype="float32")
        except embed.EmbeddingOutcomeUncertain as exc:
            return {"ok": False, "error": exc.code,
                    "effect_uncertain": exc.effect_uncertain,
                    "reservation_id": exc.reservation_id,
                    "transition": exc.transition, "retryable": False}
        except (usage_log.ReservationDurabilityUncertain,
                usage_log.ReservationTransitionConflict,
                usage_log.ReservationAlreadyExists) as exc:
            result = {"ok": False, "error": exc.code,
                      "effect_uncertain": True,
                      "reservation_id": exc.reservation_id,
                      "transition": exc.transition, "retryable": False}
            if hasattr(exc, "recorded_transition"):
                result["recorded_transition"] = exc.recorded_transition
            return result
        except Exception as exc:                            # noqa: BLE001 - key, network, lib
            return {"ok": False, "error": str(exc)[:300]}
        unit = vectors / (np.linalg.norm(vectors, axis=1, keepdims=True) + 1e-9)
        near, far = float(unit[0] @ unit[1]), float(unit[0] @ unit[2])
        return {"ok": near > far, "dimension": int(vectors.shape[1]),
                "read": f"close pair {near:.2f}, far pair {far:.2f}", "model": spec}

    def attached_content_roots(self) -> dict[str, Any]:
        from . import content_roots
        data = content_roots.load(self.vault.root) or {}
        return {"roots": [{"path": str(row.get("path") or ""),
                           "purpose": str(row.get("purpose") or "")}
                          for row in data.get("roots", [])
                          if row.get("attached") is True and row.get("access") == "read_only"]}

    def preview_content_detach(self, root: str) -> dict[str, Any]:
        from . import content_roots
        try:
            return content_roots.plan_detach(self.vault, root)
        except (OSError, ValueError, Refusal) as exc:
            raise ApiError(400, str(exc)) from exc

    def apply_content_detach(self, root: str, fingerprint: str) -> dict[str, Any]:
        from . import content_roots
        def detach():
            # Invalidate before changing scope so a recently refreshed index
            # cannot be reused if rebuilding after the detach fails.
            self.index_service.invalidate_refresh()
            try:
                return content_roots._apply_detach_owned(self.vault, root, fingerprint)
            finally:
                self.index_service.invalidate_refresh()
        try:
            plan = self._serialized("content-root-detach", detach)
        except (OSError, ValueError, Refusal) as exc:
            raise ApiError(409, str(exc)) from exc
        # The manifest revokes this attachment immediately; rebuild the
        # disposable index so search also reflects the narrowed scope.
        try:
            self.index_service.refresh()
            index_state = "refreshed"
        except Exception as exc:
            self.index_service.invalidate_refresh()
            index_state = "refresh_required: " + type(exc).__name__
        return {**plan, "applied": True, "index_state": index_state}

    def preview_folder_prune(self) -> dict[str, Any]:
        with self._folder_operation:
            return self._folder_service()._review().prune_legacy_noise()

    def apply_folder_prune(self, fingerprint: str) -> dict[str, Any]:
        if not fingerprint:
            raise ApiError(400, "Preview the folder cleanup first.")
        try:
            with self._folder_operation:
                return self._serialized("folder-prune", lambda:
                    self._folder_service()._review().prune_legacy_noise(dry_run=False, fingerprint=fingerprint))
        except (OSError, ValueError, TypeError) as exc:
            raise ApiError(409, str(exc)) from exc

    def restore_folder_prune(self, journal: str) -> dict[str, Any]:
        try:
            with self._folder_operation:
                return self._serialized("folder-prune-restore", lambda:
                    self._folder_service()._review().restore_legacy_noise(journal))
        except (OSError, ValueError, TypeError) as exc:
            raise ApiError(409, str(exc)) from exc

    # -- project access: a person's controls, never the model's --
    def folders(self) -> dict[str, Any]:
        return self._folder_tool("folder_overview", {})

    def folders_page(self, *, limit: int = 50, cursor: str = '', status: str = 'waiting') -> dict[str, Any]:
        return self._folder_tool("folder_overview_page",
                                 {"page_size": limit, "cursor": cursor, "status": status},
                                 conflict=("FOLDER_PAGE_STALE",))

    def _folder_service(self) -> Any:
        """Folder review as one service for every surface (M1a): the routes below and the folder_*
        tools use the same operations, run the same way beside the single writer."""
        from .folder_service import FolderService
        return FolderService(self.vault, writer=self.writer, lock=self._folder_operation,
                             serialized=self._serialized, counted=self._counted_mutation)

    def _folder_tool(self, name: str, arguments: dict[str, Any], conflict: tuple[str, ...] = ()) -> dict[str, Any]:
        """A /api/folders/* route is the person's call of the same folder_* tool an agent uses; a
        refusal keeps its route's status (409 for a conflict, 400 otherwise) and its code."""
        result = self.person_call(name, arguments)
        if result.get("error"):
            code, detail = str(result.get("refused") or ""), str(result.get("detail") or "")
            message = f"{code}: {detail}" if code and detail else (code or detail or str(result["error"]))
            raise ApiError(409 if any(word in message for word in conflict) else 400, message)
        return result

    @mutation_entry('the folder survey')
    def survey_folders(self, path: str) -> dict[str, Any]:
        return self._folder_tool("folder_survey", {"path": path})

    @mutation_entry('the person folder decision')
    def accept_folder(self, body: dict) -> dict[str, Any]:
        arguments = {"id": str(body.get('id') or ''), "folder_fingerprint": str(body.get('folder_fingerprint') or ''),
                     "purpose": str(body.get('purpose') or '')}
        for key in ("graph", "description", "authorship"):
            if body.get(key) is not None:
                arguments[key] = body[key]
        return self._folder_tool("folder_accept", arguments, conflict=("STALE",))

    def queue_folder_sources(self, body: dict) -> dict[str, Any]:
        """Defer an accepted reference folder's documents into intake (no model call here)."""
        try:
            limit = int(body.get('limit') or 50)
        except (TypeError, ValueError):
            raise ApiError(400, 'limit is a whole number of documents') from None
        arguments: dict[str, Any] = {"folder": str(body.get('folder') or ''), "limit": limit,
                                     "order": str(body.get('order') or 'name')}
        if body.get('scope') is not None:
            arguments["scope"] = body['scope']
        return self._folder_tool("folder_queue_sources", arguments)

    @mutation_entry('the agent-policy folder decisions')
    def accept_folders_by_policy(self, body: dict) -> dict[str, Any]:
        """Agent-mode orchestration: accept a root's unambiguous, non-sensitive cards as suggested."""
        root = str(body.get('root') or '')
        if not root:
            raise ApiError(400, 'name the surveyed source root')
        return self._folder_tool("folder_accept_policy", {"root": root}, conflict=("STALE", "PROMOTION_MODE"))

    @mutation_entry('the person approved folder batch')
    def approve_folder_batch(self, body: dict) -> dict:
        items = body.get('items')
        return self._folder_tool("folder_approve_batch", {"items": items if isinstance(items, list) else []},
                                 conflict=("STALE",))

    @mutation_entry('the approved folder draft')
    def draft_folder(self, body: dict) -> dict[str, Any]:
        return self._folder_tool("folder_draft", {"id": str(body.get('id') or ''),
                                                  "approve_spend": body.get('approve_spend') is True})

    def projects(self) -> dict[str, Any]:
        from . import projects
        data = projects.state(self.vault)
        for r in data["roots"]:
            r["exists"] = Path(r["path"]).is_dir()
        return data

    def project_files(self, root: str, dir_rel: str = "") -> dict[str, Any]:
        """The pane's read-only listing of an allowed project folder (code_view.py)."""
        from . import code_view
        try:
            return code_view.list_dir(self.vault, root, dir_rel)
        except code_view.CodeViewError as exc:
            raise ApiError(exc.status, exc.message) from exc

    def project_file(self, root: str, path: str) -> dict[str, Any]:
        """One project file as text for the pane's code viewer (code_view.py)."""
        from . import code_view
        try:
            return code_view.read_file(self.vault, root, path)
        except code_view.CodeViewError as exc:
            raise ApiError(exc.status, exc.message) from exc

    def project_media(self, root: str, path: str) -> tuple[Path, str, int]:
        """One image, video or audio file of an attached project folder (media_view.py)."""
        from . import code_view, media_view
        try:
            return media_view.media_file(self.vault, root, path)
        except code_view.CodeViewError as exc:
            raise ApiError(exc.status, exc.message) from exc

    @mutation_entry("the project setting")
    def set_projects_enabled(self, on: bool) -> dict[str, Any]:
        from . import projects
        return self._serialized("project-settings", lambda: (
            projects.set_enabled(self.vault, on), self.projects())[1])

    @mutation_entry("the project root update")
    def add_project_root(self, path: str, project: str) -> dict[str, Any]:
        from . import projects
        try:
            entry = self._serialized("project-settings", lambda: projects.add_root(
                self.vault, path, project))
        except TypeError as exc:
            raise ApiError(400, str(exc)) from exc
        # F-R3-5: a folder attached under a project name showed in Settings
        # with no Project note, so every project tool refused "create_project first", and a
        # suggest thread cannot create one (its Frame does not offer create_project). The
        # person named the project here: write its note, as the person, when it is missing.
        name = str((entry or {}).get("project") or project or "").strip()
        if name and not self.vault.project_note(name).exists():
            folder = Path(str((entry or {}).get("path") or path))
            self.person_call("create_project", {
                "name": name, "stage": "active", "repository": str(folder),
                "summary": f"Project folder {folder.name}, attached in Settings."})
        return self.projects()

    @mutation_entry("the project write setting")
    def set_project_writes(self, root_id: str, allowed: bool) -> dict[str, Any]:
        from . import projects
        try:
            return self._serialized("project-settings", lambda: (
                projects.set_writes(self.vault, root_id, allowed), self.projects())[1])
        except TypeError as exc:
            raise ApiError(404, str(exc)) from exc
        except Refusal as exc:                        # a rule's decision (FOLDER_READ_ONLY), not a server fault
            raise ApiError(403, f"{exc.code}: {exc.detail}") from exc

    @mutation_entry("the project root removal")
    def remove_project_root(self, root_id: str) -> dict[str, Any]:
        from . import projects
        return self._serialized("project-settings", lambda: (
            projects.remove_root(self.vault, root_id), self.projects())[1])

    @mutation_entry("the project scan")
    def scan_project_root(self, root_id: str) -> dict[str, Any]:
        from . import projects
        entry = next((r for r in projects.state(self.vault)["roots"] if r["id"] == root_id), None)
        if entry is None:
            raise ApiError(404, f"no project root {root_id!r}")
        if not Path(entry["path"]).is_dir():
            raise ApiError(409, f"{entry['path']} has moved or gone: add it again")
        def scan() -> dict[str, Any]:
            out = projects.scan(self.vault, Path(entry["path"]), entry.get("project") or "")
            return {**self.projects(), "scanned": out}
        return self._serialized("project-scan", scan)

    @mutation_entry("the library setting")
    def set_library(self, promotion_mode: str = "",
                    review: dict[str, bool] | None = None) -> dict[str, Any]:
        """Settings -> Library: the promotion mode, and the review gate on replies
        and on drafted offerings - `review_replies` / `review_offerings` under [clerk]."""
        def apply() -> dict[str, Any]:
            if promotion_mode:
                self.vault.set_setting("promotion", "mode", promotion_mode)
            for key, on in (review or {}).items():
                self.vault.set_setting("clerk", key, bool(on))
            return self.library()
        if promotion_mode:
            if promotion_mode not in ("person", "agent"):
                raise ApiError(400, "promotion mode is 'person' or 'agent'")
        for key, on in (review or {}).items():
            if key not in ("review_replies", "review_offerings", "review_final_verdicts"):
                raise ApiError(400, f"no review setting {key!r}")
        return self._serialized("library-settings", apply)

    # -- the document pane: the vault's own notes, read-only ---------------
    def _visible(self, rel: str) -> Path:
        try:
            return self.vault.safe_relative(rel)
        except Refusal as exc:
            raise ApiError(403, exc.detail) from exc
        except ValueError as exc:                     # refuse_credentials: a refusal, not a server fault
            if str(exc).startswith("CREDENTIAL_REFUSED"):
                raise ApiError(403, "credential and secret paths are never served") from exc
            raise

    def list_files(self, rel: str = "") -> dict[str, Any]:
        folder = self._visible(rel)
        if not folder.is_dir():
            raise ApiError(404, f"no folder {rel!r}")
        root = self.vault.root.resolve()
        entries = []
        for child in sorted(folder.iterdir(), key=lambda c: (not c.is_dir(), c.name.lower())):
            if child.name.startswith("."):
                continue
            if child.is_dir():
                entries.append({"name": child.name, "kind": "dir",
                                "path": child.resolve().relative_to(root).as_posix()})
            elif child.suffix.lower() == ".md":
                entries.append({"name": child.stem, "kind": "file",
                                "path": child.resolve().relative_to(root).as_posix()})
            elif child.suffix.lower() in SCRIPT_SUFFIXES:     # opened as code; runnable
                entries.append({"name": child.name, "kind": "file", "script": True,
                                "path": child.resolve().relative_to(root).as_posix()})
        here = folder.relative_to(root).as_posix()
        return {"dir": "" if here == "." else here, "entries": entries}

    def read_file(self, rel: str) -> dict[str, Any]:
        """A note by vault path (with or without `.md`), or by bare name when
        the name is unique enough to find: what a [[link]] in the chat holds."""
        rel = (rel or "").strip()
        if Path(rel).is_absolute():
            # Search/desk links may carry the physical path. Resolve only a
            # current indexed workspace document, never arbitrary external IO.
            resolved = Path(rel).resolve()
            if resolved.is_relative_to(self.vault.root):
                rel = resolved.relative_to(self.vault.root).as_posix()
            else:
                normalized = resolved.as_posix()
                self.index_service.refresh()
                selected = self.index_service.run(lambda index: dict(row) if (row := index.conn.execute(
                    "SELECT * FROM note WHERE path=? AND shape='workspace_document'", (normalized,)).fetchone()) else None)
                if selected is None or not json.loads(selected['frontmatter']).get('_index_read_only'):
                    raise ApiError(404, 'Choose a current read-only workspace result')
                rel = selected['name']
        if rel.startswith(('workspace:', 'Folder - ')):
            from .workspace_documents import document, is_projection
            from .file_access import read_bytes_snapshot
            self.index_service.refresh()
            row = self.index_service.run(lambda index: dict(found) if (found := index.note_row(rel)) is not None else None)
            if row is None or not json.loads(row['frontmatter']).get('_index_read_only'):
                raise ApiError(404, 'Workspace reference is unavailable; search again')
            path = Path(row['path']); path = path if path.is_absolute() else self.vault.root / path
            try:
                snapshot = read_bytes_snapshot(path)
                if row['shape'] == 'workspace_document':
                    _, fm, body, error = document(self.vault, path, snapshot)
                elif is_projection(self.vault, path):
                    fm, body, error = notes.parse(snapshot.data.decode('utf-8'))
                else:
                    raise ApiError(404, 'Not a read-only workspace reference')
            except (OSError, ValueError) as exc:
                raise ApiError(404, 'Workspace source is unavailable or no longer owner-created') from exc
            return {'path': row['name'], 'name': row['name'], 'source_path': str(fm.get('root') or path),
                    'text': notes.render(fm, body), 'read_only': True,
                    'read_limitations': [error] if error else [], 'modified': round(snapshot.mtime)}
        if Path(rel).suffix.lower() in SCRIPT_SUFFIXES:
            # A script is shown as code, never rendered - and only a script can be run
            # (the pane's Run button, EXECUTION_SANDBOX_ONLY).
            target = self._visible(rel)
            if not target.is_file():
                raise ApiError(404, f"no file {rel!r}")
            if target.stat().st_size > 2_000_000:
                raise ApiError(413, "that file is too large to show here")
            root = self.vault.root.resolve()
            raw = target.read_bytes()
            if b"\x00" in raw[:8192]:
                raise ApiError(415, "that is a binary file: it is not shown as text")
            text = raw.decode("utf-8", errors="replace")
            crlf = "\r\n" in text
            text = text.replace("\r\n", "\n")
            return {"path": target.resolve().relative_to(root).as_posix(), "name": target.name,
                    "text": text, "script": SCRIPT_SUFFIXES[target.suffix.lower()],
                    "language": SCRIPT_SUFFIXES[target.suffix.lower()], "size": len(raw),
                    "lines": text.count("\n") + (0 if text.endswith("\n") or not text else 1),
                    "encoding_note": "CRLF line endings shown as LF" if crlf else "",
                    "modified": round(target.stat().st_mtime)}
        candidates = [rel if rel.lower().endswith(".md") else f"{rel}.md"]
        path = None
        for candidate in candidates:
            target = self._visible(candidate)
            if target.is_file():
                path = target
                break
        if path is None and "/" not in rel:
            wanted = f"{rel}.md".lower() if not rel.lower().endswith(".md") else rel.lower()
            root = self.vault.root.resolve()
            for found in sorted(self.vault.root.rglob("*.md")):
                relative = found.relative_to(self.vault.root)
                if found.name.lower() == wanted and \
                        not any(p.startswith(".") for p in relative.parts):
                    # The check a vault path gets: a link that leads outside the vault is
                    # not this note (stress ST-F09: a symlink read an outside file).
                    try:
                        target = self._visible(relative.as_posix())
                    except ApiError:
                        continue
                    if target.resolve().is_relative_to(root):
                        path = target
                        break
        if path is None:
            raise ApiError(404, f"no note {rel!r}")
        if path.stat().st_size > 2_000_000:
            raise ApiError(413, "that note is too large to show here")
        from .catalogue_navigation import navigation
        note = notes.load(path)
        catalogue = {'catalogue': navigation(self.vault, note, chapter_limit=None)} if note.frontmatter.get('type') == 'source' else {}
        root = self.vault.root.resolve()
        return {**catalogue, "path": path.resolve().relative_to(root).as_posix(), "name": path.stem,
                "text": read_text(path, encoding="utf-8", errors="replace"),
                "modified": round(path.stat().st_mtime)}

    def source_original(self, source: str) -> Path:
        from .read_access import source_path
        ctx = Context(tier='curate', vault=self.vault, extras=self._extras())
        document = self.read_file(source)  # person-visible note resolution; no index refresh/extraction
        note = notes.load(self.vault.root / document['path'])
        if note.frontmatter.get('type') != 'source' or not note.frontmatter.get('file'):
            raise ApiError(404, 'Choose a catalogued source with an original attachment')
        try:
            original = Path(str(note.frontmatter['file']))
            original = original if original.is_absolute() else self.vault.root / original
            if not original.is_file():
                raise ApiError(404, 'Original is no longer available')
            return source_path(ctx, str(original))
        except (OSError, ValueError, TypeError, Refusal) as exc:
            raise ApiError(404, 'Original unavailable; conversions and credential paths are never served') from exc

    @mutation_entry("the file upload")
    def upload_file(self, dir_rel: str, filename: str, data: bytes) -> dict[str, Any]:
        """The composer's paperclip: a file the person had on their own machine,
        saved into the vault (Inbox/ unless they chose to browse elsewhere) so
        `ingest` can reach it by the same vault-relative path a person dropping
        it in by hand would use."""
        def persist() -> dict[str, Any]:
            folder = self._visible(dir_rel or "Inbox")
            folder.mkdir(parents=True, exist_ok=True)
            name = notes.device_safe(notes.safe_name(filename) or "attachment")
            target = folder / name
            stem, suffix = target.stem, target.suffix
            n = 1
            while target.exists():
                target = folder / f"{stem} ({n}){suffix}"
                n += 1
            atomic_write_bytes(target, data)
            root = self.vault.root.resolve()
            return {"path": target.resolve().relative_to(root).as_posix(), "name": target.name}
        # Folder paths are visible vault paths, so an active note lease can
        # only block a same-name replacement (we choose a new name).
        return self._serialized("browser-upload", persist)

    def state(self) -> dict[str, Any]:
        data = self.settings.data
        selected_profile: Any | None = None
        try:
            selected_profile = self._active_agent_profile()
        except ApiError:
            # A manually removed selected profile must leave the browser able
            # to repair settings; chat itself still fails closed.
            pass
        from .plugin_contract import core_contract, library_mode, normalize_geo_status
        mode_info = library_mode(self.vault)
        return {"version": __version__, "vault": self.vault.root.name,
                "vault_name": self.vault.title, "vault_path": str(self.vault.root),
                "library_type": mode_info["library_type"],
                "library_skin": mode_info["skin"],
                "plugin_contract": core_contract(),
                "plugins": {"geo-grapher": normalize_geo_status(self.geo_status())},
                "mode": self.broker.mode, "pending": self.broker.pending(),
                "tool_settings": dict(self.broker.settings),
                "busy": self.busy, "tiers": data.get("tiers") or [],
                "role_routes": {role: binding.public() for role, binding in self.role_routes.raw().items()},
                "lead": self.lead_status(),
                "release_leads": self.release_lead_options(),
                "working_context": data["working_context"],
                "reply_length": data["reply_length"], "stance": data["stance"],
                "effort": self._effort_view(),
                "keys": self.keys.all(), "key_backend": self.keys.backend,
                "key_migration_pending": self.keys.migration_pending,
                "secret_source": "obsidian_managed" if self.secret_source == "obsidian" else self.keys.backend,
                "vault_lease": self.coordinator.status() if self.coordinator is not None else {},
                "shutdown": self._shutdown_health(),
                "profiles": self.profiles.all(),
                "agent_profile": str(data.get("agent_profile") or "lead"),
                 "agent_profile_role": getattr(selected_profile, "role", ""),
                 "agent_profile_required_qualification": getattr(
                     selected_profile, "required_qualification", ""),
                "active_profile_runs": self.profile_gate.status(),
                "pending_checkpoints": self.checkpoints.all(pending_only=True),
                "session": self.session_view(),
                "conversation": self._conversation_view(),
                "actions": self.actions_view(),
                "lead_route_health": self._lead_route_health(),
                "queued_actions": list(QUEUED), "queued_inputs": self.queued_inputs(),
                "code": self._code_stamp(),
                "last_event": self.hub.last(), "event_stream": self.hub.cursor()}

    def _effort_view(self) -> dict[str, Any]:
        from . import effort
        return effort.profile(self.settings.data.get("effort"))

    def queued_inputs(self) -> dict[str, dict[str, Any]]:
        """For each one-click action, the inputs a person must give before it
        can start - a required input with no default, like
        weekly-review's `project`. The queue popover asks for these first."""
        library = workflows.Library(self.vault)
        out: dict[str, dict[str, Any]] = {}
        for name in QUEUED:
            try:
                inputs = library.get(name).data.get("inputs") or {}
            except workflows.DefinitionError:
                continue
            needed = {key: {"type": (spec or {}).get("type", "string")}
                      for key, spec in inputs.items()
                      if not isinstance(spec, dict) or "default" not in spec}
            if needed:
                out[name] = needed
        return out

    def _code_stamp(self) -> dict[str, Any]:
        """A runtime identifier for which code this Core is serving.

        Cached per App instance so ``/api/state`` polls do not repeatedly spawn
        ``git``. Shows in the Settings footer and verifies deployment during
        live tests (including whether the module is served from ``src/``).
        """
        cached = getattr(self, "_cached_code_stamp", None)
        if isinstance(cached, dict):
            return dict(cached)
        from .build_identity import code_stamp
        # One identity record for the app, the CLI and MCP (build_identity.py, FND-01).
        stamp = code_stamp(Path(__file__), _load_build_info(), _asset)
        self._cached_code_stamp = stamp
        return dict(stamp)

# -------------------------------------------------------------------- HTTP

def _load_build_info() -> dict[str, Any]:
    """Read wheel-embedded build identity from ``standard/build_info.json`` if present."""
    from .build_identity import load_build_info
    return load_build_info()


def _asset(name: str) -> bytes | None:
    try:
        path = resources.files("resource_librarian").joinpath("ui", name)
        return path.read_bytes() if path.is_file() else None
    except (FileNotFoundError, ModuleNotFoundError):
        return None


TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
         ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml"}


def make_handler(app: App) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "librarian"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:     # quiet: no request logs
            return

        # -- the boundary ----------------------------------------------------
        def _host_ok(self) -> bool:
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
            return host in LOOPBACK

        def _origin_ok(self) -> bool:
            origin = self.headers.get("Origin")
            if not origin:
                return True
            own = {f"http://{self.headers.get('Host')}"}
            return origin in own or origin in app.allowed_origins

        def _token_ok(self, query: dict[str, list[str]]) -> bool:
            given = self.headers.get("X-Librarian-Token") or (query.get("token") or [""])[0]
            return secrets.compare_digest(given, app.token)

        def _grant_auth(self) -> dict[str, Any] | None:
            raw = str(self.headers.get("X-Librarian-Grant-Token") or "").strip()
            if not raw:
                auth = str(self.headers.get("Authorization") or "").strip()
                if auth.lower().startswith("bearer "):
                    raw = auth[7:].strip()
            if not raw or not raw.startswith("lgt_"):
                return None
            from .library_grants import LibraryGrantStore
            return LibraryGrantStore(app.vault).authenticate_token(raw)

        def _send(self, status: int, body: bytes, kind: str, extra: dict[str, str] | None = None
                  ) -> None:
            try:
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                for k, v in {**self._cors(), **(extra or {})}.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)
            except ConnectionError:
                # Navigation and cancellation can close a browser connection while a
                # response is being written. There is no client left to receive a 500;
                # let the request handler finish without retrying the write or logging
                # an unhandled socket traceback.
                self.close_connection = True

        def _cors(self) -> dict[str, str]:
            """Only a host origin (the Obsidian view) is let read across origins;
            a page on any other site gets no CORS headers, so its browser
            refuses it the response."""
            origin = self.headers.get("Origin") or ""
            if origin in app.allowed_origins:
                return {"Access-Control-Allow-Origin": origin, "Vary": "Origin"}
            return {}

        def do_OPTIONS(self) -> None:                       # noqa: N802
            if not self._host_ok() or not self._cors():
                return self._json(403, {"error": "refused"})
            self._send(204, b"", "text/plain", {
                "Access-Control-Allow-Methods": "GET, POST",
                "Access-Control-Allow-Headers": "Content-Type, X-Librarian-Token, X-Librarian-Grant-Token, Authorization",
                "Access-Control-Max-Age": "600"})

        def _json(self, status: int, payload: Any) -> None:
            self._send(status, json.dumps(payload, ensure_ascii=False, default=str)
                       .encode("utf-8"), "application/json; charset=utf-8")

        def _body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                raise ApiError(413, "request too large")
            raw = self.rfile.read(length) if length else b"{}"
            try:
                data = json.loads(raw or b"{}")
            except json.JSONDecodeError as exc:
                raise ApiError(400, f"invalid JSON: {exc}") from exc
            if not isinstance(data, dict):
                raise ApiError(400, "the body is a JSON object")
            return data

        # -- routes ----------------------------------------------------------
        def do_GET(self) -> None:                           # noqa: N802
            url = urlparse(self.path)
            query = parse_qs(url.query)
            if not self._host_ok():
                return self._json(403, {"error": "refused: not a loopback host"})
            if not url.path.startswith("/api/"):
                return self._static(url.path)
            is_owner = self._token_ok(query)
            grant = None if is_owner else self._grant_auth()
            if not is_owner and grant is None:
                return self._json(403, {"error": "refused: missing or stale page token; "
                                                 "reload the page"})
            if grant is not None and url.path != "/api/mcp/tools":
                return self._json(403, {"error": "GRANT_ROUTE_FORBIDDEN: grant tokens cannot access owner routes"})
            try:
                if url.path == "/api/events":
                    raw_since = (query.get("since") or ["0"])[0]
                    try:
                        since = int(raw_since or 0)
                    except (TypeError, ValueError) as exc:
                        raise ApiError(400, "since is a non-negative integer") from exc
                    if since < 0:
                        raise ApiError(400, "since is a non-negative integer")
                    return self._events(since, str((query.get("epoch") or [""])[0] or ""))
                if url.path == "/api/meta":
                    return self._json(200, app.meta())
                if url.path == "/api/geographer":
                    # Person UI only (the Core token is required for /api/*): status plus
                    # the one-time browser entry into this library's Geo-Grapher.
                    return self._json(200, app.geo_status())
                if url.path == "/api/state":
                    return self._json(200, app.state())
                if url.path == "/api/actions":
                    return self._json(200, {"actions": app.actions_view()})
                if url.path == "/api/session/skeleton":
                    return self._json(200, app.contract_skeleton())
                if url.path == "/api/tools":
                    return self._json(200, {"tools": [
                        {"name": s.name, "purpose": s.card.purpose, "effect": s.effect,
                         "tier": s.tier, "schema": s.json_schema()}
                        for s in sorted(REGISTRY.for_tier("curate"), key=lambda s: s.name)]})
                if url.path == "/api/mcp/tools":
                    return self._json(200, app.mcp_tools((query.get("tier") or ["consult"])[0], grant=grant))
                if url.path == "/api/skills":
                    return self._json(200, app.skill_registry())
                if url.path == "/api/models":
                    return self._json(200, app.models((query.get("provider") or [""])[0]))
                if url.path == "/api/hosts":
                    return self._json(200, app.host_list())
                if url.path == "/api/role-slots":
                    return self._json(200, app.role_slots())
                if url.path == "/api/routes/readiness":
                    return self._json(200, app.route_readiness(
                        (query.get("profile") or [""])[0], (query.get("session") or [""])[0]))
                if url.path == "/api/hosts/key":
                    return self._json(200, app.host_key_status((query.get("host_id") or [""])[0]))
                if url.path == "/api/qualification":
                    return self._json(200, app.qualification_status(
                        (query.get("host_id") or [""])[0], (query.get("model") or [""])[0],
                        (query.get("role") or ["lead"])[0]))
                if url.path == "/api/qualification/plan":
                    return self._json(200, app.qualification_plan(
                        (query.get("host_id") or [""])[0], (query.get("model") or [""])[0],
                        (query.get("role") or ["lead"])[0], (query.get("level") or ["L1"])[0]))
                if url.path == "/api/qualification/jobs":
                    return self._json(200, app.qualification_jobs(
                        (query.get("host_id") or [""])[0], (query.get("model") or [""])[0],
                        (query.get("role") or [""])[0]))
                if url.path == "/api/release-leads":
                    return self._json(200, app.release_lead_options())
                if url.path == "/api/profiles":
                    return self._json(200, app.profile_list())
                if url.path == "/api/profiles/history":
                    return self._json(200, app.profile_history((query.get("id") or [""])[0]))
                if url.path == "/api/packs":
                    return self._json(200, app.packs())
                if url.path == "/api/checkpoints":
                    return self._json(200, app.checkpoint_list(
                        bool((query.get("pending") or [""])[0])))
                if url.path == "/api/documents":
                    return self._json(200, app.documents())
                if url.path == "/api/library":
                    return self._json(200, app.library())
                if url.path == "/api/services":
                    return self._json(200, app.services())
                if url.path == "/api/media/models":
                    return self._json(200, app.media_models((query.get("service") or [""])[0]))
                if url.path == "/api/content-roots":
                    return self._json(200, app.attached_content_roots())
                if url.path == "/api/projects":
                    return self._json(200, app.projects())
                if url.path == "/api/project/files":
                    return self._json(200, app.project_files((query.get("root") or [""])[0],
                                                             (query.get("dir") or [""])[0]))
                if url.path == "/api/project/file":
                    return self._json(200, app.project_file((query.get("root") or [""])[0],
                                                            (query.get("path") or [""])[0]))
                if url.path == "/api/project/media":
                    return self._media(*app.project_media((query.get("root") or [""])[0],
                                                          (query.get("path") or [""])[0]))
                if url.path == '/api/folders':
                    return self._json(200, app.folders())
                if url.path == '/api/folders/page':
                    try:
                        limit = int((query.get('limit') or ['50'])[0])
                    except (TypeError, ValueError) as exc:
                        raise ApiError(400, 'FOLDER_PAGE_CURSOR: invalid limit') from exc
                    return self._json(200, app.folders_page(limit=limit,
                        cursor=(query.get('cursor') or [''])[0], status=(query.get('status') or ['waiting'])[0]))
                if url.path == "/api/offerings/staged":
                    from .tools.sessions import staged_offering, staged_offerings
                    wanted = (query.get("id") or [""])[0]
                    if wanted:
                        try:
                            return self._json(200, staged_offering(app.vault, wanted))
                        except TypeError as exc:
                            raise ApiError(404, str(exc)) from exc
                    return self._json(200, {"offerings": staged_offerings(app.vault)})
                if url.path == "/api/claims/runs":
                    from . import claim_run
                    check = claim_run.preflight()
                    return self._json(200, {"runs": claim_run.RunnableStore(app.vault).list(),
                                            "docker": check["detail"], "preflight": check})
                if url.path == "/api/claims/preflight":
                    # MF-027c: asked before "Run it" is offered; `fresh` re-asks Docker.
                    from . import claim_run
                    return self._json(200, claim_run.preflight(
                        fresh=(query.get("fresh") or [""])[0] in ("1", "true")))
                if url.path == "/api/libraries":
                    from . import libraries
                    return self._json(200, {"libraries": libraries.known(app.vault),
                                            "current": str(app.vault.root)})
                if url.path == "/api/files":
                    return self._json(200, app.list_files((query.get("dir") or [""])[0]))
                if url.path == "/api/file":
                    return self._json(200, app.read_file((query.get("path") or [""])[0]))
                if url.path == '/api/source-original':
                    path = app.source_original((query.get('source') or [''])[0])
                    try:
                        handle = path.open('rb')
                    except OSError as exc:
                        raise ApiError(404, 'Original is no longer available') from exc
                    with handle:
                        self.send_response(200)
                        self.send_header('Content-Type', 'application/octet-stream')
                        self.send_header('Content-Length', str(os.fstat(handle.fileno()).st_size))
                        self.send_header('Content-Disposition', "attachment; filename*=UTF-8''" + quote(path.name))
                        self.send_header('X-Content-Type-Options', 'nosniff')
                        self.send_header('Cache-Control', 'no-store')
                        self.send_header('Content-Security-Policy', "sandbox; default-src 'none'")
                        for key, value in self._cors().items():self.send_header(key, value)
                        self.end_headers()
                        while chunk := handle.read(65536):self.wfile.write(chunk)
                    return
                if url.path == "/api/usage":
                    return self._json(200, app.usage((query.get("provider") or [""])[0]))
                if url.path == "/api/budget":
                    return self._json(200, app.budget_status((query.get("session") or [""])[0]))
                if url.path == "/api/diagnostics/offer":
                    from .usage_log import offer_history
                    try:
                        limit = int((query.get("limit") or ["20"])[0])
                    except ValueError:
                        limit = 20
                    return self._json(200, offer_history(
                        app.vault, (query.get("session") or [""])[0], limit=limit))
                if url.path == "/api/spend/reconcile":
                    return self._json(200, app.spend_reconcile(
                        start_time=(query.get("start_time") or [""])[0],
                        end_time=(query.get("end_time") or [""])[0],
                    ))
                if url.path == "/api/plugins/contract":
                    from .plugin_contract import core_contract, library_mode, normalize_geo_status
                    mode_info = library_mode(app.vault)
                    return self._json(200, {
                        **core_contract(),
                        **mode_info,
                        "plugins": {"geo-grapher": normalize_geo_status(app.geo_status())},
                    })
                if url.path == "/api/grants":
                    from .library_grants import LibraryGrantStore
                    return self._json(200, {"grants": LibraryGrantStore(app.vault).list()})
                if url.path == "/api/keys":
                    return self._json(200, {"keys": app.keys.all(),
                                            "backend": app.keys.backend})
                if url.path == "/api/mcp":
                    return self._json(200, app.mcp_status())
                if url.path == "/api/mcp/registry":
                    return self._json(200, app.mcp_registry_search(
                        (query.get("q") or [""])[0]))
                return self._json(404, {"error": f"no route {url.path}"})
            except ApiError as exc:
                return self._json(exc.status, exc.body)
            except Exception as exc:                        # noqa: BLE001
                uncertain = _effect_uncertainty_http_body(exc)
                if uncertain is not None:
                    return self._json(409, uncertain)
                # A failed GET answers, as a POST does, instead of dropping the connection
                # (stress ST-F09).
                return self._json(500, {"error": f"{type(exc).__name__}: {exc}"})

        def _media(self, path: Path, kind: str, size: int) -> None:
            """One allowed media file, with a single byte range for seeking. Served inline, never run: the
            type is from an allow-list, `nosniff` stops a browser guessing another, and the sandbox CSP
            keeps anything inside it from doing more than display (media_view.py)."""
            from . import code_view, media_view
            try:
                span = media_view.byte_range(self.headers.get("Range") or "", size)
            except code_view.CodeViewError:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            first, last = span if span else (0, max(size - 1, 0))
            try:
                handle = path.open("rb")
            except OSError as exc:
                raise ApiError(404, "that file is no longer available") from exc
            with handle:
                self.send_response(206 if span else 200)
                self.send_header("Content-Type", kind)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(last - first + 1 if size else 0))
                if span:
                    self.send_header("Content-Range", f"bytes {first}-{last}/{size}")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Security-Policy", "sandbox; default-src 'none'")
                for key, value in self._cors().items():
                    self.send_header(key, value)
                self.end_headers()
                handle.seek(first)
                left = last - first + 1 if size else 0
                try:
                    while left > 0 and (chunk := handle.read(min(65536, left))):
                        self.wfile.write(chunk)
                        left -= len(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    return                                  # a player seeking away closes the connection

        def _refuse_unread(self, payload: dict[str, Any]) -> None:
            """Answer a refused POST after reading its body. Closing a socket
            with unread request bytes makes Windows reset the connection, so
            the client saw an abort instead of this 403 (hosted CI run
            41960440242). A body over the cap is not read; the connection then
            closes after the answer instead."""
            length = int(self.headers.get("Content-Length") or 0)
            if 0 < length <= MAX_BODY:
                self.rfile.read(length)
            elif length:
                self.close_connection = True
            self._json(403, payload)

        def do_POST(self) -> None:                          # noqa: N802
            url = urlparse(self.path)
            if not self._host_ok():
                return self._refuse_unread({"error": "refused: not a loopback host"})
            if not self._origin_ok():
                return self._refuse_unread({"error": "refused: a page on another origin"})
            query = parse_qs(url.query)
            is_owner = self._token_ok(query)
            grant = None if is_owner else self._grant_auth()
            if not is_owner and grant is None:
                return self._refuse_unread({"error": "refused: missing or stale page token; "
                                                     "reload the page"})
            if grant is not None and url.path not in ("/api/mcp/call", "/api/grants/read", "/api/grants/check-quote"):
                return self._refuse_unread({"error": "GRANT_ROUTE_FORBIDDEN: grant tokens cannot access owner routes"})
            try:
                if url.path == "/api/attach":
                    with app._counted_mutation(f"the HTTP mutation {url.path!r}"):
                        return self._attach(query)
                body = self._body()
                # Every HTTP POST is a potentially state-changing control
                # surface.  This outer admission/count closes the gaps left
                # by legacy handlers which mutate broker/key/MCP state
                # directly rather than through an App helper.
                with app._counted_mutation(f"the HTTP mutation {url.path!r}"):
                    return self._json(200, self._post(url.path, body, grant=grant))
            except ApiError as exc:
                return self._json(exc.status, exc.body)
            except Exception as exc:                        # noqa: BLE001
                uncertain = _effect_uncertainty_http_body(exc)
                if uncertain is not None:
                    return self._json(409, uncertain)
                return self._json(500, {"error": f"{type(exc).__name__}: {exc}"})

        def _attach(self, query: dict[str, list[str]]) -> None:
            """Raw bytes, not JSON: a file from the composer's paperclip is too
            large, and the wrong shape, for `_body()`'s JSON cap."""
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                raise ApiError(400, "no file was sent")
            if length > MAX_UPLOAD:
                raise ApiError(413, f"that file is over the attachment limit "
                                    f"({MAX_UPLOAD // 1_000_000}MB); place it in the vault's "
                                    f"Inbox/ folder directly instead")
            data = self.rfile.read(length)
            name = (query.get("name") or [""])[0]
            if not name:
                raise ApiError(400, "name is required")
            folder = (query.get("dir") or ["Inbox"])[0]
            return self._json(200, app.upload_file(folder, name, data))

        def _post(self, path: str, body: dict[str, Any], *, grant: dict[str, Any] | None = None) -> Any:
            if path == "/api/admin/spend-recovery":
                if grant is not None:
                    raise ApiError(403, "PERSON_ONLY: spend recovery requires the local owner page token")
                action = body.get("action")
                if action == "list":
                    return app.spend_recovery_list()
                if action == "resolve":
                    owner = body.get("owner")
                    reservation_id = body.get("reservation_id")
                    outcome = body.get("outcome")
                    evidence = body.get("evidence")
                    cost_usd = body.get("cost_usd")
                    if not all(isinstance(value, str) for value in
                               (owner, reservation_id, outcome, evidence)):
                        raise ApiError(400, "owner, reservation_id, outcome and evidence are required strings")
                    if cost_usd is not None and (isinstance(cost_usd, bool)
                                                 or not isinstance(cost_usd, (int, float))):
                        raise ApiError(400, "cost_usd is a JSON number")
                    try:
                        return app.spend_recovery_resolve(owner, reservation_id, outcome,
                                                          evidence, cost_usd)
                    except Exception as exc:  # translate only known owner outcomes; keep bugs visible
                        from . import media_router, tts, usage_log
                        from .financial_recovery import FinancialRecoveryError
                        if isinstance(exc, FinancialRecoveryError):
                            raise ApiError(400, str(exc)) from exc
                        if isinstance(exc, usage_log.ReservationDurabilityUncertain):
                            raise ApiError(409, exc.code, effect_uncertain=True,
                                           reservation_id=exc.reservation_id,
                                           transition=exc.transition, retryable=False) from exc
                        if isinstance(exc, usage_log.ReservationTransitionConflict):
                            raise ApiError(409, exc.code, effect_uncertain=False,
                                           reservation_id=exc.reservation_id,
                                           transition=exc.transition,
                                           recorded_transition=exc.recorded_transition,
                                           retryable=False) from exc
                        if isinstance(exc, media_router.MediaOutcomeUncertain):
                            raise ApiError(409, exc.code, effect_uncertain=exc.effect_uncertain,
                                           reservation_id=exc.reservation_id,
                                           transition=exc.transition, retryable=False) from exc
                        if isinstance(exc, media_router.MediaTransitionConflict):
                            raise ApiError(409, exc.code, effect_uncertain=False,
                                           reservation_id=exc.reservation_id,
                                           transition=exc.transition,
                                           recorded_transition=exc.recorded_transition,
                                           retryable=False) from exc
                        if isinstance(exc, tts.TtsOutcomeUncertain):
                            raise ApiError(409, exc.code, effect_uncertain=exc.effect_uncertain,
                                           reservation_id=exc.reservation_id,
                                           transition=exc.transition, retryable=False) from exc
                        if isinstance(exc, tts.TtsError):
                            raise ApiError(400, str(exc)) from exc
                        if isinstance(exc, media_router.MediaRouterError):
                            raise ApiError(400, str(exc)) from exc
                        raise
                raise ApiError(400, "action is list or resolve")
            if path == "/api/host/stop":
                out = app.request_host_stop(force=bool(body.get("force")))
                # Send the confirmation before stopping the serving thread;
                # HostManager then waits for the process to disappear instead
                # of relying on client reference counts or a console window.
                # A moment's delay: stopping at once let the process exit before the reply was written, so
                # the page saw "Failed to fetch" for a library that had in fact stopped.
                def stop_after_reply() -> None:
                    time.sleep(0.6)
                    self.server.shutdown()
                threading.Thread(target=stop_after_reply, daemon=True, name="librarian-host-stop").start()
                return out
            if path == "/api/conversation/rewind":
                to_index = body.get("to_index")
                if isinstance(to_index, bool) or not isinstance(to_index, int):
                    raise ApiError(400, "to_index is a JSON integer")
                return app.rewind_conversation(to_index)
            if path == "/api/chat":
                return app.chat(str(body.get("text") or ""), retry=bool(body.get("retry")))
            if path == "/api/sources/label":
                # A person changes a source's authorship label (G4); an agent cannot (PERSON_CONFIRMS).
                return app.person_call("source_label", {"id": str(body.get("id") or ""),
                                                        "label": str(body.get("label") or ""),
                                                        "reason": str(body.get("reason") or "")})
            if path == "/api/chat/ingest":
                # Start an ingest as a conversation with the Lead: it asks what to pay attention to first.
                from .ingest_start import ingest_request
                try:
                    text, display = ingest_request(str(body.get("path") or ""), str(body.get("notes") or ""))
                except ValueError as exc:
                    raise ApiError(400, str(exc)) from exc
                return app.chat(text, display=display)
            if path == "/api/pick-folder":
                # The system's own folder dialog, on this computer (a browser cannot return a full path).
                from .folder_picker import pick_folder
                return pick_folder(str(body.get("title") or "Choose a folder"))
            if path == "/api/chat/continue":
                # The instruction stays on the server; the transcript shows one short line.
                return app.chat(app.CONTINUE_TEXT, display="Continued the session")
            if path == "/api/chat/cancel":
                return app.cancel_turn()
            if path == "/api/chat/reset":
                return app.reset()
            if path == "/api/chat/attach":
                return app.attach(str(body.get("session_id") or ""))
            if path.startswith("/api/tool/"):
                name = path[len("/api/tool/"):]
                arguments = body.get("arguments") or {}
                if not isinstance(arguments, dict):
                    raise ApiError(400, "arguments is a JSON object")
                actor = body.get("actor")
                if actor is not None and not (isinstance(actor, dict) and actor.get("kind") == "agent"
                                              and isinstance(actor.get("name", ""), str)
                                              and len(actor.get("name", "")) <= 80):
                    raise ApiError(400, "actor is {kind: 'agent', name: '<who>'}")
                return app.person_call(name, arguments, str(body.get("session") or ""),
                                       actor=actor)
            if path == "/api/folders/split":
                return app.folder_split(str(body.get("source_root") or ""), str(body.get("path") or ""))
            if path == "/api/plugins/handshake":
                from .plugin_contract import evaluate_handshake, library_mode, normalize_geo_status
                mode_info = library_mode(app.vault)
                manifest = body.get("manifest") if isinstance(body.get("manifest"), dict) else body
                if isinstance(manifest, dict) and str(manifest.get("plugin_id") or "") == "geo-grapher":
                    # The Core runs this library's Geo-Grapher and probes it itself (contract 5):
                    # a state sent in the request is not taken for it.
                    geo = normalize_geo_status(app.geo.status())
                    return {**(app.geo.contract() or {"ok": False, "state": geo["state"],
                                                     "reason": "the service is not running"}),
                            "observed": True, "service_state": geo["state"]}
                try:
                    out = evaluate_handshake(
                        manifest,
                        library_type=str(body.get("library_type") or mode_info["library_type"]),
                        installed=bool(body.get("installed", True)),
                        reachable=bool(body.get("reachable", True)),
                        interrupted=bool(body.get("interrupted", False)),
                    )
                except ValueError as exc:
                    raise ApiError(400, str(exc)) from exc
                # A plugin the Core does not run reports its own state; say so.
                return {**out, "observed": False}
            if path == "/api/library/mode":
                from .plugin_contract import set_library_mode
                started = time.monotonic()
                try:
                    out = app._serialized(
                        "library-mode",
                        lambda: set_library_mode(
                            app.vault,
                            str(body.get("library_type") or ""),
                            str(body.get("skin") or ""),
                        ),
                    )
                    app.call_log.record(surface="person", tool="library_mode", started=started, result=out, session="")
                    return out
                except ValueError as exc:
                    raise ApiError(400, str(exc)) from exc
            if path == "/api/grants":
                from .library_grants import LibraryGrantStore, GRANT_SCOPE_GOLD_SILVER_RO
                store = LibraryGrantStore(app.vault)
                started = time.monotonic()
                if body.get("revoke"):
                    try:
                        out = app._serialized("grants", lambda: store.revoke(str(body.get("grant_id") or "")))
                        app.call_log.record(surface="person", tool="grants_revoke", started=started, result=out, session="")
                        return out
                    except LookupError as exc:
                        raise ApiError(404, str(exc)) from exc
                try:
                    out = app._serialized(
                        "grants",
                        lambda: store.create(
                            str(body.get("grantee") or ""),
                            scope=str(body.get("scope") or GRANT_SCOPE_GOLD_SILVER_RO),
                            label=str(body.get("label") or ""),
                        ),
                    )
                    app.call_log.record(surface="person", tool="grants_create", started=started, result=out, session="")
                    return out
                except ValueError as exc:
                    raise ApiError(400, str(exc)) from exc
            if path == "/api/grants/check-quote":
                from .library_grants import check_quote_in_vault
                req_gid = str(body.get("grant_id") or "")
                if grant is not None:
                    if req_gid and req_gid != grant["id"]:
                        raise ApiError(403, "GRANT_ID_MISMATCH: grant token does not match grant_id")
                    req_gid = grant["id"]
                with app._counted_call("grant", "grant check_quote"):
                    started = time.monotonic()
                    try:
                        out = check_quote_in_vault(
                            app.vault,
                            str(body.get("source") or ""),
                            str(body.get("quote") or ""),
                            normalize_whitespace=bool(body.get("normalize_whitespace", True)),
                            grant_id=req_gid,
                        )
                        app.call_log.record(surface="grant", tool="check_quote", started=started, result=out, session="")
                        return out
                    except PermissionError as exc:
                        raise ApiError(403, str(exc)) from exc
                    except FileNotFoundError as exc:
                        raise ApiError(404, str(exc)) from exc
                    except ValueError as exc:
                        raise ApiError(400, str(exc)) from exc
            if path == "/api/grants/read":
                from .library_grants import granted_read
                from .search import Engine, search as run_search
                req_gid = str(body.get("grant_id") or "")
                if grant is not None:
                    if req_gid and req_gid != grant["id"]:
                        raise ApiError(403, "GRANT_ID_MISMATCH: grant token does not match grant_id")
                    req_gid = grant["id"]
                with app._counted_call("grant", "grant read"):
                    started = time.monotonic()
                    try:
                        out = granted_read(
                            app.vault,
                            req_gid,
                            action=str(body.get("action") or ""),
                            path=str(body.get("path") or ""),
                            query=str(body.get("query") or ""),
                            quote=str(body.get("quote") or ""),
                            normalize_whitespace=bool(body.get("normalize_whitespace", True)),
                            search_fn=lambda q: app.index_service.run(
                                lambda idx: run_search(Engine(idx, app.vault.config()["heuristics"]), q).to_dict()
                            ),
                        )
                        app.call_log.record(surface="grant", tool="granted_read", started=started, result=out, session="")
                        return out
                    except PermissionError as exc:
                        raise ApiError(403, str(exc)) from exc
                    except FileNotFoundError as exc:
                        raise ApiError(404, str(exc)) from exc
                    except ValueError as exc:
                        raise ApiError(400, str(exc)) from exc
            if path == "/api/mode":
                return app.set_mode(str(body.get("mode") or ""))
            if path == "/api/permission":
                answer = str(body.get("answer") or "")
                if answer not in ANSWERS:
                    raise ApiError(400, f"answer is one of {ANSWERS}")
                try:
                    return app.broker.answer(str(body.get("id") or ""), answer)
                except LookupError as exc:
                    raise ApiError(404, str(exc)) from exc
            if path == "/api/tool-setting":
                try:
                    app.broker.set_tool(str(body.get("tool") or ""),
                                        str(body.get("setting") or ""))
                except ValueError as exc:
                    raise ApiError(400, str(exc)) from exc
                return {"tool_settings": dict(app.broker.settings)}
            if path == "/api/keys":
                return app.save_key(str(body.get("provider") or ""), str(body.get("key") or ""),
                                    bool(body.get("overwrite")))
            if path == "/api/keys/remove":
                if not body.get("confirm"):
                    raise ApiError(409, "confirm removal", confirm=(
                        "Remove the saved key? It can't be recovered from here."))
                try:
                    return app.keys.remove(str(body.get("provider") or ""))
                except PermissionError as exc:
                    raise ApiError(409, str(exc), managed_by="obsidian") from exc
                except OSError as exc:
                    raise ApiError(503, f"could not update key storage: {exc}") from exc
            if path == "/api/keys/migrate":
                return app.migrate_keys_to_keychain(confirm=bool(body.get("confirm")))
            if path == "/api/keys/check":
                return app.check(str(body.get("provider") or ""))
            if path == "/api/hosts":
                return app.host_upsert(body.get("host"))
            if path == "/api/hosts/controls":
                return app.host_update_controls(body)
            if path == "/api/hosts/remove":
                return app.host_remove(str(body.get("host_id") or ""))
            if path == "/api/hosts/key":
                return app.host_save_key(str(body.get("host_id") or ""), str(body.get("key") or ""),
                                         bool(body.get("overwrite")))
            if path == "/api/hosts/test":
                return app.host_test(str(body.get("host_id") or ""), str(body.get("model") or ""))
            if path == "/api/release-leads/select":
                return app.select_release_lead(str(body.get("id") or ""), key=str(body.get("key") or ""),
                                               overwrite=bool(body.get("overwrite")),
                                               checkpoint_id=str(body.get("checkpoint_id") or ""))
            if path == "/api/qualification/run":
                return app.run_qualification(str(body.get("host_id") or ""), str(body.get("model") or ""),
                                             str(body.get("role") or "lead"), str(body.get("level") or "L0"),
                                             bool(body.get("confirm_spend")),
                                             str(body.get("scenario") or "default"),
                                             str(body.get("checkpoint_id") or ""))
            if path == "/api/role-slots/effort":
                return app.set_role_effort(str(body.get("role") or ""), str(body.get("effort") or ""))
            if path == "/api/role-slots/probe":
                return app.probe_role_slot(str(body.get("role") or ""),
                                           checkpoint_id=str(body.get("checkpoint_id") or ""))
            if path == "/api/qualification/jobs/pause":
                return app.pause_qualification_job(str(body.get("id") or ""),
                                                   str(body.get("reason") or ""))
            if path == "/api/qualification/jobs/resume":
                return app.resume_qualification_job(str(body.get("id") or ""))
            if path == "/api/qualification/jobs/cancel":
                return app.cancel_qualification_job(str(body.get("id") or ""),
                                                    str(body.get("reason") or ""))
            if path == "/api/qualification/jobs/result":
                try:
                    duration_ms = int(body.get("duration_ms") or 0)
                    cost_usd = float(body.get("cost_usd") or 0.0)
                except (TypeError, ValueError) as exc:
                    raise ApiError(400, "duration_ms and cost_usd must be numbers") from exc
                return app.record_qualification_job_result(
                    str(body.get("id") or ""), outcome=str(body.get("outcome") or ""),
                    artifact=str(body.get("artifact") or ""), detail=str(body.get("detail") or ""),
                    duration_ms=duration_ms, cost_usd=cost_usd)
            if path == "/api/profiles":
                return app.profile_save(body.get("profile"))
            if path == "/api/agent-profile":
                return app.set_agent_profile(str(body.get("id") or ""))
            if path == "/api/checkpoints":
                return app.checkpoint_create(str(body.get("type") or ""), str(body.get("scope") or ""),
                                             body.get("evidence"), body.get("choices"),
                                             str(body.get("requester") or "person"))
            if path == "/api/checkpoints/resolve":
                return app.checkpoint_resolve(str(body.get("id") or ""), str(body.get("choice") or ""))
            if path == "/api/documents/heartbeat":
                return app.document_heartbeat(str(body.get("path") or ""),
                                              editor=str(body.get("editor") or "Obsidian"),
                                              dirty=bool(body.get("dirty", True)),
                                              baseline=str(body.get("baseline") or ""))
            if path == "/api/documents/release":
                return app.document_release(str(body.get("path") or ""),
                                            editor=str(body.get("editor") or ""))
            if path == "/api/documents/changed":
                return app.document_changed(str(body.get("path") or ""))
            if path == "/api/mcp/config":
                return app.mcp_save_config(body.get("mcpServers"))
            if path == "/api/mcp/accept":
                return app.mcp_accept(str(body.get("name") or ""))
            if path == "/api/mcp/server":
                return app.mcp_add_server(str(body.get("name") or ""), body.get("server"))
            if path == "/api/mcp/library":
                return app.mcp_set_library_enabled(str(body.get("name") or ""),
                                                   bool(body.get("enabled")))
            if path == "/api/mcp/enable":
                return app.mcp_set_enabled(str(body.get("name") or ""), bool(body.get("enabled")))
            if path == "/api/mcp/remove":
                return app.mcp_remove_server(str(body.get("name") or ""))
            if path == "/api/tiers":
                return app.set_tiers(body.get("tiers") or [], str(body.get("override") or ""),
                                     str(body.get("checkpoint_id") or ""))
            if path == "/api/mcp/call":
                # The MCP server's only way into this vault (CORE-04A).  It
                # authenticates with the owner-only connection record's token or a per-grant bearer token.
                return app.mcp_call(str(body.get("tool") or ""), body.get("arguments") or {},
                                    str(body.get("session") or ""), str(body.get("tier") or "consult"),
                                    grant=grant)
            if path == "/api/routes/role":
                # One non-lead role's model (configuration); its own qualification still gates use.
                return app.set_role_route(str(body.get("role") or ""), body.get("route"))
            if path == "/api/lead":
                return app.set_lead(body.get("route"), str(body.get("override") or ""),
                                    str(body.get("checkpoint_id") or ""))
            if path == "/api/sandbox/run_file":
                # A person's "Run this script" (EXECUTION_SANDBOX_ONLY): their own call
                return app.person_call("sandbox_run_file", {"path": str(body.get("path") or "")})
            if path == "/api/tts/plan":
                return app.tts_plan(str(body.get("text") or ""), str(body.get("path") or ""))
            if path == "/api/tts/chunk":
                return app.tts_chunk(str(body.get("plan") or ""), int(body.get("index") or 0))
            if path == "/api/media/estimate":
                return app.media_estimate(body)
            if path == "/api/media/invoke":
                return app.media_invoke(body)
            if path in ("/api/review/vision", "/api/review/transcribe", "/api/review/voice"):
                return app.review_call(path.rsplit("/", 1)[1], body)
            if path == "/api/effort":
                return app.set_effort(body.get("level"))
            if path == "/api/context":
                return app.set_context(body.get("working_context"), body.get("reply_length"),
                                       body.get("stance"))
            if path == "/api/library":
                review = body.get("review")
                return app.set_library(str(body.get("promotion_mode") or ""),
                                       review if isinstance(review, dict) else None)
            if path == "/api/services":
                return app.set_service(str(body.get("slot") or ""), str(body.get("provider") or ""),
                                       str(body.get("model") or ""), str(body.get("host_id") or ""))
            if path == "/api/services/test":
                return app.test_service(str(body.get("slot") or ""), str(body.get("file") or ""), body.get("page", 1))
            if path == "/api/geographer/runtime/preview":
                return app.preview_geo_runtime()
            if path == "/api/geographer/runtime/apply":
                return app.apply_geo_runtime(str(body.get("fingerprint") or ""))
            if path == "/api/geographer/stop":
                # Close this library's Geo-Grapher; the Core and its work carry on.
                app.geo.stop()
                return app.geo_status()
            if path == "/api/geographer/start":
                url = getattr(getattr(self.server, "board", None), "url", "")
                if not url:
                    raise ApiError(409, "the Core has no address yet; try again in a moment")
                app.geo.start(url)
                return app.geo_status()
            if path == "/api/content-roots/detach/preview":
                return app.preview_content_detach(str(body.get("root") or ""))
            if path == "/api/content-roots/detach/apply":
                return app.apply_content_detach(str(body.get("root") or ""), str(body.get("fingerprint") or ""))
            if path == "/api/folders/prune/preview":
                return app.preview_folder_prune()
            if path == "/api/folders/prune/apply":
                return app.apply_folder_prune(str(body.get("fingerprint") or ""))
            if path == "/api/folders/prune/restore":
                return app.restore_folder_prune(str(body.get("journal") or ""))
            if path == "/api/projects/enable":
                return app.set_projects_enabled(bool(body.get("enabled")))
            if path == "/api/folders/check":
                raw = str(body.get("path") or "").strip()
                if not raw:
                    return {"exists": False, "is_dir": False}
                try:
                    p = Path(raw).expanduser()
                    return {"exists": p.exists(), "is_dir": p.is_dir()}
                except OSError:
                    return {"exists": False, "is_dir": False}
            if path == '/api/folders/survey':
                return app.survey_folders(str(body.get('path') or ''))
            if path == '/api/folders/accept':
                return app.accept_folder(body)
            if path == '/api/folders/sources':
                return app.queue_folder_sources(body)
            if path == '/api/folders/accept-policy':
                return app.accept_folders_by_policy(body)
            if path == '/api/folders/approve-batch':
                return app.approve_folder_batch(body)
            if path == '/api/folders/draft':
                return app.draft_folder(body)
            if path == "/api/projects/add":
                return app.add_project_root(str(body.get("path") or ""),
                                            str(body.get("project") or ""))
            if path == "/api/offerings/decide":
                # The person's Promote / Decline on a staged offering (Staging -> Offerings)
                return app.decide_offering(str(body.get("id") or ""),
                                           str(body.get("decision") or ""))
            if path == "/api/claims/run":
                # A person's "Run it" (EXECUTION_SANDBOX_ONLY): the curate-tier tool, through
                # the person's own call - never the model's
                return app.person_call("run_claim_input", {"run_id": str(body.get("id") or "")})
            if path == "/api/projects/writes":
                return app.set_project_writes(str(body.get("id") or ""), bool(body.get("allowed")))
            if path == "/api/projects/remove":
                return app.remove_project_root(str(body.get("id") or ""))
            if path == "/api/projects/scan":
                return app.scan_project_root(str(body.get("id") or ""))
            if path == "/api/services/vector_intents":
                return app.set_vector_intents([str(i) for i in body.get("intents") or []])
            if path == "/api/library/switch":
                return self.server.board.switch(str(body.get("path") or ""),  # type: ignore[attr-defined]
                                                force=bool(body.get("force")))
            if path == "/api/libraries/forget":
                from . import libraries
                return {"forgotten": libraries.forget(str(body.get("path") or ""))}
            if path == "/api/actions":
                try:
                    return app.start_action(str(body.get("name") or ""), body.get("inputs"))
                except workflows.DefinitionError as exc:
                    raise ApiError(404, str(exc)) from exc
            if path.startswith("/api/actions/") and path.endswith("/cancel"):
                return app.cancel_action(path.split("/")[3])
            if path.startswith("/api/actions/") and path.endswith("/resume"):
                choices = body.get("choices")
                if choices is not None and not isinstance(choices, dict):
                    raise ApiError(400, "choices maps a paused step to an option")
                return app.resume_action(path.split("/")[3], choices)
            if path.startswith("/api/actions/") and path.endswith("/dismiss"):
                return app.dismiss_action(path.split("/")[3])
            raise ApiError(404, f"no route {path}")

        def _static(self, path: str) -> None:
            name = "index.html" if path in ("/", "/index.html") else path.lstrip("/")
            if "/" in name or name.startswith("."):
                return self._json(404, {"error": "not found"})
            data = _asset(name)
            if data is None:
                if name == "index.html":
                    data = (b"<!doctype html><title>Librarian</title><p>The interface is not "
                            b"built in this install. The API is running.</p>")
                else:
                    return self._json(404, {"error": "not found"})
            if name == "index.html":
                data = data.replace(b"__LIBRARIAN_TOKEN__", app.token.encode())
            kind = TYPES.get(Path(name).suffix, "application/octet-stream")
            self._send(200, data, kind, {
                # media-src: read-aloud audio arrives as data: URIs; without it the policy
                # fell back to 'self' and every clip was refused unplayed (2026-10-03)
                "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; "
                                           "media-src 'self' data: blob:; "
                                           "style-src 'self' 'unsafe-inline'; "
                                           "frame-ancestors 'none'",
                "Referrer-Policy": "no-referrer"})

        def _events(self, since: int, epoch: str = "") -> None:
            waiting: deque[dict[str, Any]] = deque()
            ready = threading.Event()

            def listener(event: dict[str, Any]) -> None:
                waiting.append(event)
                ready.set()
            # Subscribe before taking the replay snapshot. A concurrent event
            # can appear in both queues, but the sequence-aware browser safely
            # de-duplicates it; taking the snapshot first could lose it.
            stop = app.hub.subscribe(listener)
            replay, resync = app.hub.resume(since, epoch)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            for k, v in self._cors().items():
                self.send_header(k, v)
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            try:
                if resync is not None:
                    self._event(resync)
                for event in replay:
                    self._event(event)
                while not self.server.closing:                  # type: ignore[attr-defined]
                    if not ready.wait(15):
                        self.wfile.write(b": keep-alive\n\n")
                        self.wfile.flush()
                        continue
                    ready.clear()
                    while waiting:
                        self._event(waiting.popleft())
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                stop()
                self.close_connection = True

        def _event(self, event: dict[str, Any]) -> None:
            data = json.dumps(event, ensure_ascii=False, default=str)
            self.wfile.write(f"id: {event['seq']}\nevent: {event['type']}\n"
                             f"data: {data}\n\n".encode("utf-8"))
            self.wfile.flush()

    return Handler


class Switchboard:
    """Which library the running server serves, and switching it in place -
    the same port and token, like switching vaults in Obsidian. The new
    library is loaded first, then swapped in atomically; the one it replaces
    retires in the background (`App.retire`) rather than being cut off."""

    def __init__(self, app: App):
        self.app = app
        self.url = ""                    # the Core's own address, set by serve()
        self._lock = threading.Lock()
        self.retiring: list[App] = []

    def switch(self, path: str, force: bool = False) -> dict[str, Any]:
        from . import libraries
        try:
            vault = libraries.resolve(path)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc
        with self._lock:
            old = self.app
            if vault.root == old.vault.root:
                return {"switched": False, "vault": vault.title, "reason": "already open"}
            running = old.running()
            if running and not force:
                raise ApiError(409, f"{old.vault.title} still has work in progress; "
                                    f"switch anyway and let it finish in the background?",
                               running=running)
            own = getattr(old._provider_for, "__self__", None) is old
            new = App(vault, token=old.token, keys=old.keys,
                      provider_for=None if own else old._provider_for,
                      allowed_origins=old.allowed_origins,
                      broker_timeout=old.broker_timeout, mcp=old.mcp,
                      coordinate=old.coordinated, secret_source=old.secret_source)
            self.app = new
        if getattr(self, "url", ""):
            new.geo.start(self.url)            # the new library's own Geo-Grapher
        libraries.remember(old.vault)          # so it can always be switched back to
        libraries.remember(vault)
        old.hub.publish({"type": "library_switched", "to": vault.title})
        self.retiring.append(old)

        def retire() -> None:
            old.retire()
            self.retiring.remove(old)
        threading.Thread(target=retire, daemon=True, name="library-retire").start()
        return {"switched": True, "vault": vault.title, "from": old.vault.title,
                "finishing_in_background": running}


class _Current:
    """The handler's view of `App`: every attribute read goes to whichever
    library the switchboard holds right now."""

    def __init__(self, board: Switchboard):
        object.__setattr__(self, "_board", board)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._board.app, name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._board.app, name, value)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    closing = False
    board: Switchboard

    def shutdown(self) -> None:
        self.closing = True
        super().shutdown()


def build(app: App, port: int = 0) -> Server:
    board = Switchboard(app)
    server = Server(("127.0.0.1", port), make_handler(_Current(board)))  # type: ignore[arg-type]
    server.board = board
    return server


def _keep_stale_lease(vault: Vault) -> str:
    """Copy a stopped Core's lease record aside before a takeover replaces it, so the clue to
    what stopped it survives. Returns the copy's vault-relative path, or "" if none."""
    record = vault.librarian / "runtime" / "vault.lease.json"
    if not record.is_file():
        return ""
    kept = record.with_name(f"vault.lease.stale-{time.strftime('%Y%m%d-%H%M%S')}.json")
    try:
        kept.write_bytes(record.read_bytes())
    except OSError:
        return ""
    return kept.relative_to(vault.root).as_posix()


def _announce(payload: dict[str, Any]) -> None:
    """One JSON line for whoever started this process (the Host, the picker).
    A launcher that has since exited leaves a closed pipe; that never stops
    the app."""
    try:
        print(json.dumps(payload), flush=True)
    except (OSError, ValueError):
        pass


def serve(vault_path: str | None, port: int = 8323, token: str = "",
          open_browser: bool = False, *, takeover: bool = False) -> int:
    import os
    try:
        vault = Vault.find(vault_path or os.environ.get("LIBRARIAN_VAULT") or None)
    except Refusal:
        from .library_picker import serve_picker
        return serve_picker(port, open_browser)
    from . import reopen
    host_managed = os.environ.get("LIBRARIAN_HOST_MANAGED") == "1"
    # Closing the tab leaves the Core running. Reopening the library opens
    # that Core; a second one would only meet the live lease and stop.
    try:
        running = reopen.running_core(vault.root)
    except reopen.CoreUnreachable as exc:
        _announce({"error": "vault_in_use", "detail": str(exc)})
        return 2
    if running is not None:
        _announce({"attached": running, "vault": str(vault.root)})
        if open_browser:
            import webbrowser
            webbrowser.open(running)
        return 0
    takeover = takeover or os.environ.get("LIBRARIAN_VAULT_TAKEOVER") == "1"
    while True:
        try:
            app = App(vault, token=token or os.environ.get("LIBRARIAN_TOKEN", ""), coordinate=True,
                      takeover=takeover,
                      secret_source="obsidian"
                      if os.environ.get("LIBRARIAN_SECRET_SOURCE") == "obsidian" else "desktop",
                      host_managed=host_managed)
            break
        except StaleLeaseError as exc:
            if host_managed and not takeover:
                # The OS lock was free and the recorded Core's process is gone (both checked
                # before StaleLeaseError is raised). A Host-started Core has no person to ask, so
                # it keeps the old record as the clue and takes over (2026-11-19, ACCEPT-02: an
                # agent had to find the dead pid and rerun with --takeover by hand).
                kept = _keep_stale_lease(vault)
                _announce({"recovered_stale_vault_lease": True, "detail": str(exc),
                           "previous_record": kept})
                takeover = True
                continue
            if host_managed or takeover:
                # Headless: nobody would see a page. The Host reports this line.
                _announce({"error": "stale_vault_lease", "detail": str(exc),
                           "takeover": "rerun Librarian app with --takeover after "
                                       "checking the old Core"})
                return 2
            # A person decides whether the old Core is really gone: ask on a
            # page at this app's own address, so its reload opens the library.
            page = reopen.TakeoverPage(port, name=vault.root.name, detail=str(exc))
            port = page.server_address[1]
            _announce({"stale_vault_lease": True, "takeover_page": page.url,
                       "vault": str(vault.root), "detail": str(exc)})
            if open_browser:
                import webbrowser
                webbrowser.open(page.url)
            choice = page.wait()
            if choice != "takeover":
                _announce({"error": "stale_vault_lease", "detail": str(exc),
                           "decision": choice or "no answer"})
                return 2
            takeover, open_browser = True, False      # the page reloads into the library
        except LeaseHeldError as exc:
            _announce({"error": "vault_in_use", "detail": str(exc)})
            return 2
    from . import libraries
    try:
        libraries.remember(vault)
    except OSError:
        pass                                  # a read-only config dir never stops the app
    server = build(app, port)
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    # This is separate from the vault lease: the lease remains diagnostic
    # metadata only.  The owner-only record lets Obsidian/Cowork attach to an
    # already-running Core instead of attempting a second mutable Core for
    # the same vault.  If private storage is unavailable, normal startup is
    # still safe; adapters simply get the ordinary lease-held response.
    from . import process_identity
    connection.publish(vault.root, url=url, token=app.token, pid=os.getpid(),
                       process_start=process_identity.process_start(os.getpid()),
                       protocol_version=PROTOCOL_VERSION, secret_source=app.secret_source)
    # Start this library's Geo-Grapher alongside the Core (background; never blocks startup).
    server.board.url = url
    app.geo.start(url)
    # The host that started the core reads this line to find the port.
    started = {"listening": url, "vault": str(vault.root)}
    _announce(started)
    if open_browser:
        import webbrowser
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.closing = True
        server.server_close()
        if server.board.app.mcp is not None:
            server.board.app.mcp.stop()
        for closing_app in [server.board.app, *server.board.retiring]:
            closing_app.close_runtime()
        connection.remove(vault.root, pid=os.getpid(), token=app.token)
    return 0


def _chat_failure_event(exc: Exception) -> dict[str, Any]:
    """Keep typed effect identity in the HTTP chat event while retaining its display detail."""
    event: dict[str, Any] = {"type": "error", "error": f"{type(exc).__name__}: {exc}"}
    from .tools.delegate import _effect_uncertainty

    uncertainty = _effect_uncertainty(exc)
    if not uncertainty:
        return event
    details = dict(uncertainty)
    code = str(details.pop("error", "effect_uncertain"))
    details.pop("effect_uncertain", None)
    nested = details.get("reconciliation")
    if code == "work_effect_uncertain" and isinstance(nested, dict):
        details = dict(nested)
    event.update(error_code=code, effect_uncertain=True, reconciliation=details)
    return event


def _effect_uncertainty_http_body(exc: Exception) -> dict[str, Any] | None:
    """Keep typed effect identity at HTTP boundaries instead of projecting it to a 500 string."""
    from .effect_uncertainty import effect_uncertainty

    identity = effect_uncertainty(exc)
    if identity is None:
        return None
    code = str(identity.get("error") or "effect_uncertain")
    return {"error": code, "error_code": code,
            "effect_uncertain": True, "reconciliation": identity}
