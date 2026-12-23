"""CORE-01: one platform-aware liveness check, pinned to process identity.

On Windows `os.kill(pid, 0)` reported an exited Core as alive while a handle
to it was still open, so Host Stop always waited out its 15 s window.  The
identity is exact (review, 2026-10-24): a start time within a second of the
recorded one used to pass as the same process.
"""
import json
import os
import subprocess
import sys

import pytest

from resource_librarian import connection, process_identity
from resource_librarian.coordination import LeaseInfo

# A venv's python.exe is a redirector that starts the base interpreter as a
# child, so its Popen PID is not the interpreter's.  Spawn the base one.
PYTHON = getattr(sys, "_base_executable", sys.executable)


def _sleeper() -> subprocess.Popen:
    return subprocess.Popen([PYTHON, "-c", "import time; time.sleep(30)"])


def test_a_running_child_is_alive_and_has_an_exact_identity():
    child = _sleeper()
    try:
        assert process_identity.is_alive(child.pid)
        start = process_identity.process_start(child.pid)
        if os.name == "nt" or sys.platform.startswith("linux"):
            assert start is not None
            assert process_identity.process_start(child.pid) == start      # stable, exact
            assert process_identity.is_alive(child.pid, start)
            assert start.startswith("win:" if os.name == "nt" else "linux:")
    finally:
        child.kill()
        child.wait()


def test_an_exited_child_is_not_alive_while_its_handle_is_still_held():
    child = subprocess.Popen([PYTHON, "-c", "pass"])
    child.wait()                      # the Popen object keeps its handle open
    assert process_identity.is_alive(child.pid) is False


@pytest.mark.parametrize("pid", [0, -1, 2**31 - 1])
def test_invalid_pids_are_not_alive(pid):
    assert process_identity.is_alive(pid) is False
    assert process_identity.process_start(pid) is None


def test_the_current_process_is_alive():
    identity = process_identity.current_identity()
    assert identity["pid"] == os.getpid()
    assert process_identity.is_alive(os.getpid())


def test_a_reused_pid_is_not_the_recorded_process(monkeypatch):
    child = _sleeper()
    try:
        monkeypatch.setattr(process_identity, "process_start", lambda pid: "win:10000000")
        assert process_identity.is_alive(child.pid, "win:20000000") is False   # recycled PID
        assert process_identity.is_alive(child.pid, "win:10000001") is False   # no tolerance
        assert process_identity.is_alive(child.pid, "win:10000000") is True
        # An older or malformed record has no usable identity: never proof it stopped.
        assert process_identity.is_alive(child.pid, None) is True
        assert process_identity.is_alive(child.pid, "") is True
        assert process_identity.is_alive(child.pid, 1_000.0) is True
    finally:
        child.kill()
        child.wait()


@pytest.mark.skipif(os.name != "nt", reason="Windows access-denied path")
def test_an_inaccessible_process_counts_as_alive(monkeypatch):
    class Kernel32:
        def OpenProcess(self, access, inherit, pid):
            return None

    monkeypatch.setattr(process_identity, "_windows_library", lambda: Kernel32())
    monkeypatch.setattr(process_identity.ctypes, "get_last_error", lambda: 5)
    assert process_identity.is_alive(4242) is True          # cannot prove it stopped
    monkeypatch.setattr(process_identity.ctypes, "get_last_error", lambda: 87)
    assert process_identity.is_alive(4242) is False         # no such process


def test_connection_records_carry_and_validate_the_identity(tmp_path, monkeypatch):
    monkeypatch.setenv("LIBRARIAN_CONFIG_DIR", str(tmp_path / "config"))
    vault = tmp_path / "vault"
    vault.mkdir()
    assert connection.publish(vault, url="http://127.0.0.1:1", token="t", pid=os.getpid(),
                              protocol_version="2", secret_source="desktop",
                              process_start="win:133")
    assert connection.load(vault)["process_start"] == "win:133"
    path = connection.path_for(vault)
    row = json.loads(path.read_text(encoding="utf-8"))
    row["process_start"] = 123.5                                       # not an identity
    row["process_started"] = 123.5                                     # the earlier float form
    path.write_text(json.dumps(row), encoding="utf-8")
    loaded = connection.load(vault)
    assert loaded is not None                                          # dropped, not rejected
    assert "process_start" not in loaded and "process_started" not in loaded
    assert connection.publish(vault, url="http://127.0.0.1:1", token="t", pid=os.getpid(),
                              protocol_version="2", secret_source="desktop")
    assert "process_start" not in connection.load(vault)


def test_our_own_pid_in_a_record_from_an_earlier_process_is_not_us():
    mine = process_identity.process_start(os.getpid())
    if mine is None:
        pytest.skip("this platform does not expose a process start identity")
    assert process_identity.is_alive(os.getpid(), mine) is True
    assert process_identity.is_alive(os.getpid(), mine + "0") is False


def test_operation_liveness_accepts_legacy_and_namespaced_start_tokens(monkeypatch):
    from resource_librarian import operation_liveness

    monkeypatch.setattr(process_identity, "process_start", lambda _pid: "win:123456")
    if os.name == "nt":
        monkeypatch.setattr(process_identity, "is_alive",
                            lambda _pid, start=None: start in (None, "win:123456"))
    scope = "identity-compatibility-vault"
    rid = "identity-compatibility-reservation"
    owner = {"pid": os.getpid(), "process_start": "123456"}
    assert operation_liveness.is_active(owner, scope, rid) is True
    owner["process_start"] = "win:123456"
    assert operation_liveness.is_active(owner, scope, rid) is True
    monkeypatch.setattr(process_identity, "process_start", lambda _pid: "linux:boot-id:987")
    owner["process_start"] = "linux:boot-id:987"
    assert operation_liveness.is_active(owner, scope, rid) is True
    monkeypatch.setattr(process_identity, "process_start", lambda _pid: "win:123456")
    owner["process_start"] = "win:123457"
    assert operation_liveness.is_active(owner, scope, rid) is False


def test_operation_liveness_fails_closed_when_identity_is_unavailable_or_malformed(monkeypatch):
    from resource_librarian import operation_liveness

    monkeypatch.setattr(process_identity, "process_start", lambda _pid: None)
    if os.name == "nt":
        monkeypatch.setattr(process_identity, "is_alive", lambda _pid, _start=None: True)
    scope = "identity-unavailable-vault"
    assert operation_liveness.is_active({"pid": os.getpid(), "process_start": "linux:boot:7"},
                                        scope, "missing-identity") is True
    assert operation_liveness.is_active({"pid": os.getpid()}, scope, "missing-start") is True
    assert operation_liveness.is_active({"pid": "invalid", "process_start": "win:1"},
                                        scope, "malformed-pid") is True


def test_a_recycled_own_pid_lease_needs_an_explicit_takeover(vault):
    """Reviewer finding (Qwen3.5, CORE-01): a lease row with our PID was always
    treated as same-process recovery, skipping the stale-lease safeguard."""
    from resource_librarian.coordination import StaleLeaseError, VaultCoordinator
    if process_identity.process_start(os.getpid()) is None:
        pytest.skip("this platform does not expose a process start identity")
    coordinator = VaultCoordinator(vault)
    coordinator.runtime.mkdir(parents=True, exist_ok=True)
    coordinator.info_path.write_text(json.dumps({
        "instance_id": "crashed-core", "pid": os.getpid(), "started_at": "earlier",
        "protocol_version": "1", "core_version": "2", "vault": str(vault.root),
        "process_start": "win:1"}), encoding="utf-8")
    with pytest.raises(StaleLeaseError):
        coordinator.acquire()
    coordinator.acquire(takeover=True)
    coordinator.release()


def test_an_old_lease_without_an_identity_still_loads():
    old = {"instance_id": "a", "pid": 1, "started_at": "x", "protocol_version": "1",
           "core_version": "2", "vault": "v"}
    assert LeaseInfo(**old).process_start is None


@pytest.mark.skipif(os.name != "nt", reason="Windows start identities")
def test_an_inaccessible_pid_recorded_before_the_last_boot_is_not_alive(monkeypatch):
    """A dead Core's PID reused by a protected process after a reboot cannot be queried
    (access denied counts as alive), but a record started before the boot is gone."""
    boot = 134_420_000_000_000_000
    monkeypatch.setattr(process_identity, "_windows_boot_filetime", lambda: boot)
    monkeypatch.setattr(process_identity, "_windows_alive", lambda pid: True)
    monkeypatch.setattr(process_identity, "process_start", lambda pid: None)   # access denied
    before = f"win:{boot - 3_600 * 10_000_000}"
    after = f"win:{boot + 3_600 * 10_000_000}"
    within_margin = f"win:{boot - 10 * 10_000_000}"
    assert process_identity.is_alive(4321, before) is False
    assert process_identity.is_alive(4321, after) is True
    assert process_identity.is_alive(4321, within_margin) is True   # clock slack keeps it alive
    assert process_identity.is_alive(4321, None) is True            # no identity: never assumed gone
    monkeypatch.setattr(process_identity, "_windows_boot_filetime", lambda: None)
    assert process_identity.is_alive(4321, before) is True          # unknown boot: unchanged


@pytest.mark.skipif(os.name != "nt", reason="Windows boot time")
def test_the_boot_time_is_before_this_process_started():
    boot = process_identity._windows_boot_filetime()
    mine = process_identity.process_start(os.getpid())
    assert boot is not None and mine is not None and boot < int(mine[4:])
    assert process_identity.started_before_boot(mine) is False
