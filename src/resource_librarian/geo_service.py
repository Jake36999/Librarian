"""A library's own Geo-Grapher, run by that library's Core.

Geo-Grapher follows the Librarian deployment pattern: one library, one Core, one
Geo service. The Core starts the pinned wheel's `serve-graphs` for this library's
catalog (the path `folder_review.catalog_path` resolves: `.librarian/geographer/
catalog.sqlite` by default, or the catalog the library's configuration names) when the
library starts, and stops it when the library closes or the Core switches away.

- Once the service is ready the Core probes its plugin contract (`GET /api/contract`,
  AM-03 contract 5) and checks it against its own (`plugin_contract.evaluate_handshake`).
  The result is what the Core observed, never a state the plugin reported about itself.
  A Geo-Grapher older than the contract is reported "unverified" and keeps working; one
  that names an incompatible contract is not handed to agents.

- The port is chosen by the service (`--port 0`) and read back from a ready file.
- A per-library token travels in the child's environment, never in argv, and is
  never returned by `status()`. Only `open_url()`, served to the authenticated
  person UI, carries it, as a one-time query the service swaps for a cookie.
- A missing or disabled configuration starts nothing; an older wheel without
  service support is reported with its fix, not retried.

The service is supervised in a background thread, so a slow start never delays
the Core's own startup.
"""
from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from . import process_identity, projects
from .folder_review import catalog_path, configuration

READY_TIMEOUT = 60.0
STOP_TIMEOUT = 10.0


def _runtime_configuration(vault):
    from hashlib import sha256

    path = vault.librarian / "geographer.json"
    raw = path.read_bytes() if path.exists() else b""
    data = json.loads(raw) if raw else {"enabled": False}
    if not isinstance(data, dict):
        raise ValueError("the Geo-Grapher configuration must be an object")
    return path, data, sha256(raw).hexdigest()


def _plan_runtime(vault, executable: str, *, python_module: bool) -> tuple[dict, dict]:
    """Inspect an explicitly chosen local Geo runtime without starting a graph service."""
    from .folder_review import GEOGRAPHER_WHEEL_RANGE, digest
    from .plugin_contract import evaluate_handshake, library_mode, version_matches_range

    path = Path(executable)
    if not path.is_absolute() or not path.is_file():
        raise ValueError("choose the absolute path of an installed Geo-Grapher executable")
    command = [str(path.resolve()), "-m", "geographer"] if python_module else [str(path.resolve())]
    from .conversions import file_sha256
    executable_sha = file_sha256(Path(command[0]))
    try:
        probe = subprocess.run([*command, "contract"], capture_output=True, timeout=10, check=True,
                               cwd=path.parent, stdin=subprocess.DEVNULL,
                               env={key: val for key, val in os.environ.items()
                                    if key not in {"PYTHONPATH", "PYTHONHOME", "GEOGRAPHER_ACCESS_TOKEN"}})
        manifest = json.loads(probe.stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise ValueError(f"Geo-Grapher contract probe failed ({type(exc).__name__})") from exc
    if not isinstance(manifest, dict) or manifest.get("plugin_id") != "geo-grapher" or manifest.get("kind") != "sidecar":
        raise ValueError("the executable did not report a Geo-Grapher sidecar contract")
    version = manifest.get("plugin_version")
    if not version_matches_range(version, GEOGRAPHER_WHEEL_RANGE):
        raise ValueError(f"the installed wheel must satisfy {GEOGRAPHER_WHEEL_RANGE}")
    library_type = library_mode(vault)["library_type"]
    handshake = evaluate_handshake(manifest, library_type=library_type)
    _, data, current = _runtime_configuration(vault)
    updated = {**data, "enabled": True, "command": command, "wheel_version": version}
    if file_sha256(Path(command[0])) != executable_sha:
        raise ValueError("the Geo-Grapher launcher changed during the contract probe")
    return ({"command": command, "wheel_version": version, "handshake": handshake,
             "config_sha256": current, "launcher_sha256": executable_sha, "library_type": library_type,
             "fingerprint": digest([current, updated, manifest, executable_sha, library_type])}, updated)


def plan_runtime(vault, executable: str, *, python_module: bool = False) -> dict[str, Any]:
    plan, _ = _plan_runtime(vault, executable, python_module=python_module)
    return plan


def _write_runtime(vault, plan: dict, updated: dict, fingerprint: str) -> dict[str, Any]:
    from .coordination import atomic_write_text
    from .conversions import file_sha256
    from .plugin_contract import library_mode

    path, _, current = _runtime_configuration(vault)
    if (plan["fingerprint"] != fingerprint or plan["config_sha256"] != current
            or library_mode(vault)["library_type"] != plan["library_type"]
            or file_sha256(Path(plan["command"][0])) != plan["launcher_sha256"]):
        raise ValueError("the Geo-Grapher plan changed; preview it again")
    if not plan["handshake"]["ok"]:
        raise ValueError(plan["handshake"]["reason"])
    atomic_write_text(path, json.dumps(updated, indent=2) + "\n")
    return {**plan, "applied": True}


def apply_runtime(vault, executable: str, fingerprint: str, *, python_module: bool = False) -> dict[str, Any]:
    """Persist the reviewed runtime for this library with the usual offline Core lease."""
    from .coordination import LeaseHeldError, VaultCoordinator
    from .rules import Refusal

    if not vault.exists():
        raise Refusal("VAULT_REQUIRED", f"{vault.root} is not a library")
    try:
        with VaultCoordinator(vault):
            plan, updated = _plan_runtime(vault, executable, python_module=python_module)
            return _write_runtime(vault, plan, updated, fingerprint)
    except LeaseHeldError as exc:
        raise Refusal("VAULT_IN_USE", "stop the serving Core before applying an offline runtime change") from exc


class GeoService:
    def __init__(self, vault: Any, *, ready_timeout: float = READY_TIMEOUT):
        self.vault = vault
        self.ready_timeout = ready_timeout
        self.token = ""
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._info: dict[str, Any] | None = None
        self._listener_start: str | None = None       # the listener's start identity, captured when it reported ready
        self._state = "stopped"
        self._error = ""
        self._contract: dict[str, Any] | None = None   # the probed handshake, while running
        self._stopping = threading.Event()
        # Called with mcp_definition() whenever the service starts or ends (None when it is
        # not running): the Core hands its agents this library's Geo through it.
        self.on_change: list = []

    # -- paths ------------------------------------------------------------
    @property
    def catalog(self) -> Path:
        return catalog_path(self.vault)

    @property
    def _runtime(self) -> Path:
        path = self.vault.librarian / "runtime"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def browse_roots(self) -> list[str]:
        """The folders Geo's "Add folder" may browse: the project folders this library's person attached, and only
        while project access is on. Geo reads them; it never writes to them. With none, the picker is off and the
        page says how to turn it on (agent review 2026-11-19, F-05: it used to have no roots at all, so "Add folder"
        always failed in a library's Geo)."""
        try:
            state = projects.state(self.vault)
        except (OSError, ValueError):
            return []
        if not state.get("enabled"):
            return []
        out: list[str] = []
        for root in state.get("roots", []):
            path = Path(str(root.get("path") or ""))
            if str(path) and path.is_dir() and str(path) not in out:
                out.append(str(path))
        return out

    def configure_runtime(self, plan: dict, commit) -> dict[str, Any]:
        """Apply the server-held preview through the serving Core's writer."""
        def write():
            with self._lock:
                if self._state in {"starting", "running"} or self._proc is not None:
                    raise ValueError("stop this library's Geo-Grapher service prior to changing its runtime")
                _, current, _ = _runtime_configuration(self.vault)
                updated = {**current, "enabled": True, "command": plan["command"],
                           "wheel_version": plan["wheel_version"]}
                return _write_runtime(self.vault, plan, updated, plan["fingerprint"])

        return commit(write)

    # -- lifecycle --------------------------------------------------------
    def start(self, librarian_url: str) -> None:
        """Start this library's service in the background; idempotent while it runs."""
        with self._lock:
            config = configuration(self.vault)
            command = config.get("command")
            if self._state in {"starting", "running"}:
                return
            if not config.get("enabled"):
                self._state, self._error = "disabled", ""
                return
            if (not isinstance(command, list) or not command
                    or not all(isinstance(s, str) and s for s in command)):
                self._state, self._error = "failed", "GEOGRAPHER_CONFIGURATION: no pinned command"
                return
            self._state, self._error, self._info = "starting", "", None
            self._stopping.clear()
            self.token = secrets.token_urlsafe(32)
        threading.Thread(target=self._run, args=(list(command), librarian_url),
                         name=f"geo-service-{self.vault.root.name}", daemon=True).start()

    def _run(self, command: list[str], librarian_url: str) -> None:
        ready = self._runtime / "geographer-ready.json"
        ready.unlink(missing_ok=True)
        log = (self.vault.librarian / "logs")
        log.mkdir(parents=True, exist_ok=True)
        self.catalog.parent.mkdir(parents=True, exist_ok=True)
        argv = [*command, "serve-graphs", "--catalog", str(self.catalog), "--create-catalog",
                "--transport", "http", "--port", "0", "--ready-file", str(ready),
                "--librarian-url", librarian_url, "--library-name", self.vault.title,
                "--parent-pid", str(os.getpid())]
        for root in self.browse_roots():
            argv += ["--browse-root", root]
        env = {**os.environ, "GEOGRAPHER_ACCESS_TOKEN": self.token, "PYTHONUTF8": "1"}
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        try:
            with open(log / "geographer.log", "ab") as out:
                proc = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=out,
                                        stderr=out, creationflags=flags)
        except OSError as exc:
            self._fail(f"GEOGRAPHER_START_FAILED: {exc.__class__.__name__}")
            return
        with self._lock:
            self._proc = proc
        deadline = time.monotonic() + self.ready_timeout
        while not self._stopping.is_set():
            if ready.is_file():
                try:
                    info = json.loads(ready.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    info = None
                if isinstance(info, dict) and isinstance(info.get("port"), int):
                    with self._lock:
                        self._info, self._state = info, "running"
                        self._contract = {"ok": False, "state": "probing", "observed": False,
                                          "reason": "the Core is checking the plugin contract"}
                        self._listener_start = process_identity.process_start(info["pid"]) if isinstance(info.get("pid"), int) else None
                    contract = self._probe_contract(info)
                    with self._lock:
                        if self._info is not info:      # stopped or reaped while probing
                            return
                        self._contract = contract
                    self._notify()                      # agents get Geo only after the probe
                    return
            code = proc.poll()
            if code is not None:
                self._fail("GEOGRAPHER_TOO_OLD: this wheel cannot run as a library service; rebuild "
                           "and reinstall the pinned Geo-Grapher wheel" if code == 2 else
                           f"GEOGRAPHER_EXITED: code {code}; see .librarian/logs/geographer.log")
                return
            if time.monotonic() > deadline:
                self._terminate()
                self._fail("GEOGRAPHER_NOT_READY: no ready file within the start timeout; "
                           "see .librarian/logs/geographer.log")
                return
            time.sleep(0.1)

    def _probe_contract(self, info: dict[str, Any]) -> dict[str, Any]:
        """Ask the ready service for its plugin manifest and check it (contract 5)."""
        import urllib.error
        import urllib.request
        from .plugin_contract import evaluate_handshake, library_mode
        request = urllib.request.Request(f"http://127.0.0.1:{int(info['port'])}/api/contract",
                                         headers={"X-Geo-Token": self.token})
        try:
            with urllib.request.urlopen(request, timeout=10) as reply:
                manifest = json.loads(reply.read(65_536).decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return {"ok": True, "state": "unverified", "observed": True,
                        "reason": "this Geo-Grapher predates the plugin contract; rebuild the "
                                  "pinned wheel to check it"}
            return {"ok": True, "state": "unverified", "observed": True,
                    "reason": f"the contract probe answered HTTP {exc.code}"}
        except (OSError, ValueError) as exc:
            return {"ok": True, "state": "unverified", "observed": True,
                    "reason": f"the contract probe failed ({type(exc).__name__})"}
        try:
            result = evaluate_handshake(manifest if isinstance(manifest, dict) else {},
                                        library_type=library_mode(self.vault)["library_type"])
        except ValueError as exc:
            result = {"ok": False, "state": "incompatible", "reason": str(exc)[:200]}
        return {**result, "observed": True,
                "capabilities": list(manifest.get("capabilities") or [])
                if isinstance(manifest, dict) else []}

    def contract(self) -> dict[str, Any] | None:
        """The handshake the Core observed for the running service, or None."""
        with self._lock:
            return dict(self._contract) if self._contract is not None else None

    def _fail(self, error: str) -> None:
        with self._lock:
            self._state, self._error, self._info, self._contract = "failed", error, None, None
        self._notify()

    def mcp_definition(self) -> dict[str, Any] | None:
        """This library's running Geo as a library-owned MCP server for its agents: the
        service's own `/mcp` endpoint on loopback, with the per-library token as a header
        (memory only, never written anywhere). None when the service is not running."""
        with self._lock:
            if self._state != "running" or not self._info or not self.token:
                return None
            if self._contract is not None and self._contract.get("state") in {"incompatible", "probing"}:
                return None               # an incompatible (or not yet checked) plugin is not handed to agents
            return {"url": f"http://127.0.0.1:{int(self._info['port'])}/mcp",
                    "headers": {"X-Geo-Token": self.token},
                    "provenance_authority": "geographer",
                    # A cold first query on a large graph took 20-355 s (2026-11-18).
                    "timeout_seconds": 600}

    def _notify(self) -> None:
        definition = self.mcp_definition()
        for listener in list(self.on_change):
            try:
                listener(definition)
            except Exception:                                   # noqa: BLE001
                pass                          # a listener's failure never stops the service

    def stop(self) -> None:
        """Stop this library's service and its real listener (which a Windows venv
        launcher starts as a child, so both pids are ended)."""
        self._stopping.set()
        self._terminate()
        with self._lock:
            self._state, self._info, self.token, self._listener_start = "stopped", None, "", None
            self._contract = None
        (self._runtime / "geographer-ready.json").unlink(missing_ok=True)
        self._notify()

    def _terminate(self) -> None:
        with self._lock:
            proc, info = self._proc, self._info
            self._proc = None
        # Only a process this session started is ever ended. The listener is the pid this
        # session read from the ready file after launching, and it must still be the same
        # process (start identity), so a stale file or a reused pid never reaches an
        # unrelated program.
        listener = None
        if isinstance(info, dict) and isinstance(info.get("pid"), int):
            if self._listener_start and process_identity.is_alive(info["pid"], self._listener_start):
                listener = info["pid"]
        elif proc is not None:                    # launched, but not yet ready: the file is ours
            pid = _ready_pid(self._runtime / "geographer-ready.json")   # (cleared before launch)
            if pid is not None and process_identity.is_alive(pid):
                listener = pid
        if listener is not None and (proc is None or listener != proc.pid):
            _end(listener)
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=STOP_TIMEOUT)
            except subprocess.TimeoutExpired:
                proc.kill()

    # -- views ------------------------------------------------------------
    def _reap_if_dead(self) -> None:
        """A service closed from its own window (a clean way to close Geo-Grapher),
        ended on its own, or ended from outside is not reported as running.

        The launcher's exit is one signal. The listener's own liveness is the other: on Windows the
        launcher is a separate process, and a listener ended from outside (a task kill, a crash of
        only the child) used to leave this Core offering the address of a server that no longer
        existed, with the Geo-Grapher button opening a dead page and unable to start a new one."""
        with self._lock:
            if self._state != "running":
                return
            proc = self._proc
            pid = (self._info or {}).get("pid")
            listener_gone = (isinstance(pid, int) and self._listener_start is not None
                             and not process_identity.is_alive(pid, self._listener_start))
            code = proc.poll() if proc is not None else None
            if code is None and not listener_gone:
                return
        if code is None and proc is not None:
            # The listener ended but its launcher has not yet: give a clean close its moment to
            # report exit code 0, then end a launcher that outlives its listener.
            try:
                code = proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                self._terminate()
        with self._lock:
            if self._state != "running":          # stop() or a new start() got there first
                return
            self._proc, self._info, self.token, self._listener_start = None, None, "", None
            self._contract = None
            self._state = "stopped" if code == 0 else "failed"
            self._error = ("" if code == 0 else
                           f"GEOGRAPHER_EXITED: code {code}; see .librarian/logs/geographer.log" if code is not None else
                           "GEOGRAPHER_EXITED: the service ended unexpectedly; see .librarian/logs/geographer.log")
            (self._runtime / "geographer-ready.json").unlink(missing_ok=True)
        self._notify()

    def status(self) -> dict[str, Any]:
        self._reap_if_dead()
        with self._lock:
            out = {"state": self._state, "error": self._error,
                   "url": self._info.get("url") if self._info else None,
                   "library": self.vault.title}
            if self._contract is not None:
                out["contract"] = dict(self._contract)
            return out

    def open_url(self) -> str | None:
        """The one-time browser entry for the authenticated person UI only."""
        self.status()                             # never hand out the address of a closed service
        with self._lock:
            if self._state != "running" or not self._info:
                return None
            return f"{self._info['url']}?geo_token={self.token}"


def _ready_pid(path: Path) -> int | None:
    try:
        pid = json.loads(path.read_text(encoding="utf-8")).get("pid")
    except (OSError, ValueError, AttributeError):
        return None
    return pid if isinstance(pid, int) else None


def _end(pid: int) -> None:
    import signal
    try:
        os.kill(pid, signal.SIGTERM)          # TerminateProcess on Windows
    except OSError:
        pass
