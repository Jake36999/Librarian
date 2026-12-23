"""Short, process-local file IO exclusion, never a vault/editor lease.

Windows os.replace cannot replace an open destination. A Core fingerprint
reader must close its handle before another Core thread replaces that path.
File helpers hold them only for a read or final replacement syscall; auxiliary
stores also serialize their schema initialization. They are not whole-tool,
provider-request, approval-wait, or external-editor transaction locks.
"""
from __future__ import annotations

import hashlib
import os
import stat as stat_module
import struct
import threading
import weakref
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

_guard = threading.Lock()
_locks: weakref.WeakValueDictionary[str, Any] = weakref.WeakValueDictionary()


@dataclass(frozen=True)
class FileSnapshot:
    """Bytes and metadata captured from the same open file handle."""

    data: bytes
    mtime: float
    mtime_ns: int
    size: int
    device: int
    inode: int
    ctime_ns: int       # identity_time_ns(): creation time on Windows

    @property
    def identity(self) -> str:
        return f"{self.device}:{self.inode}:{self.ctime_ns}"


def identity_time_ns(stat: os.stat_result) -> int:
    """The time that, with device and inode, names one file.

    POSIX: ``st_ctime_ns``, the inode change time, as ever.  Windows: the
    creation time.  Up to Python 3.11 that was ``st_ctime``; from 3.12
    ``st_ctime`` is the NTFS change time and creation is ``st_birthtime``.
    The change time ``os.stat`` reports can trail the one ``os.fstat``
    reports for the same unchanged file (measured 1 ms behind, for as long
    as a test ran), so comparing it across the two calls made every freshly
    written note look changed (MF-004).
    """
    if os.name == "nt":
        birth = getattr(stat, "st_birthtime_ns", None)
        if birth is not None:
            return int(birth)
    return stat.st_ctime_ns


@lru_cache(maxsize=1)
def _windows_change_reader():
    import ctypes
    from ctypes import wintypes

    class BasicInfo(ctypes.Structure):
        _fields_ = [("creation", ctypes.c_longlong), ("access", ctypes.c_longlong),
                    ("write", ctypes.c_longlong), ("change", ctypes.c_longlong),
                    ("attributes", wintypes.DWORD)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_file = kernel.CreateFileW
    open_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                          wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    open_file.restype = wintypes.HANDLE
    query = kernel.GetFileInformationByHandleEx
    query.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    query.restype = wintypes.BOOL
    close = kernel.CloseHandle
    close.argtypes = [wintypes.HANDLE]

    def read(path):
        handle = open_file(str(path), 0x80, 0x7, None, 3, 0x02000000, None)
        if handle == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            info = BasicInfo()
            if not query(handle, 0, ctypes.byref(info), ctypes.sizeof(info)):
                raise ctypes.WinError(ctypes.get_last_error())
            return int(info.change) * 100
        finally:
            close(handle)

    return read


def change_time_ns(path: Path, stat: os.stat_result | None = None) -> int:
    """Read an OS change witness for cache invalidation, not a content digest.

    Python 3.11 on Windows reports creation time as st_ctime; query the NTFS
    change time from an open handle consistently instead. A failed query is
    propagated rather than allowing the cache to assume the file is unchanged.
    """
    if os.name != "nt":
        return int((stat or path.stat()).st_ctime_ns)
    return _windows_change_reader()(path)


_WIN_EPOCH_DELTA_100NS = 116444736000000000
_FILE_ID_BOTH_DIR_INFO_FMT = "<IIqqqqqqIIIbx24s2xq"
_FILE_ID_BOTH_DIR_INFO_SIZE = struct.calcsize(_FILE_ID_BOTH_DIR_INFO_FMT)


@lru_cache(maxsize=1)
def _windows_dir_json_reader():
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_file = kernel.CreateFileW
    open_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                          wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    open_file.restype = wintypes.HANDLE
    query = kernel.GetFileInformationByHandleEx
    query.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    query.restype = wintypes.BOOL
    close = kernel.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    invalid = wintypes.HANDLE(-1).value
    # FileIdBothDirectoryRestartInfo = 11, FileIdBothDirectoryInfo = 10
    # FILE_ATTRIBUTE_DIRECTORY = 0x10, FILE_ATTRIBUTE_REPARSE_POINT = 0x400
    non_regular = 0x10 | 0x400

    def scan(folder: Path, *, strict_regular: bool = True) -> list[tuple[str, int, int, int, int]]:
        handle = open_file(str(folder), 0x1, 0x7, None, 3, 0x02000000, None)
        if handle == invalid:
            raise ctypes.WinError(ctypes.get_last_error())
        buf = ctypes.create_string_buffer(262144)
        mv = memoryview(buf)
        entries: list[tuple[str, int, int, int, int]] = []
        info_class = 11
        try:
            while True:
                ok = query(handle, info_class, buf, len(buf))
                info_class = 10
                if not ok:
                    err = ctypes.get_last_error()
                    if err == 18:  # ERROR_NO_MORE_FILES
                        break
                    raise ctypes.WinError(err)
                off = 0
                while True:
                    (nxt, _, _, _, wtime, ctime, eof, _, attrs, name_len,
                     _, _, _, fid) = struct.unpack_from(_FILE_ID_BOTH_DIR_INFO_FMT, mv, off)
                    name_start = off + _FILE_ID_BOTH_DIR_INFO_SIZE
                    name = bytes(mv[name_start:name_start + name_len]).decode("utf-16-le")
                    if name not in (".", "..") and name.endswith(".json"):
                        if attrs & non_regular:
                            if strict_regular:
                                raise ValueError("FOLDER_PAGE_INVALID: folder card is not a regular file")
                        else:
                            entries.append((
                                name,
                                int(eof),
                                (int(wtime) - _WIN_EPOCH_DELTA_100NS) * 100,
                                int(ctime) * 100,
                                int(fid),
                            ))
                    if nxt == 0:
                        break
                    off += nxt
        finally:
            close(handle)
        entries.sort()
        return entries

    return scan


def scan_json_witnesses(folder: Path, *, strict_regular: bool = True) -> list[tuple[str, int, int, int, int]]:
    """Return sorted ``(name, size, mtime_ns, change_ns, inode)`` witnesses for ``*.json`` files.

    Uses a single directory handle on Windows (`FileIdBothDirectoryInfo`) so
    thousands of staged cards are witnessed without per-file `CreateFileW` calls.
    """
    if not folder.is_dir():
        return []
    if os.name == "nt":
        return _windows_dir_json_reader()(folder, strict_regular=strict_regular)
    entries: list[tuple[str, int, int, int, int]] = []
    with os.scandir(folder) as scan:
        for entry in scan:
            if not entry.name.endswith(".json"):
                continue
            if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                if strict_regular:
                    raise ValueError("FOLDER_PAGE_INVALID: folder card is not a regular file")
                continue
            st = entry.stat(follow_symlinks=False)
            entries.append((entry.name, st.st_size, st.st_mtime_ns,
                            change_time_ns(Path(entry.path), st), st.st_ino))
    entries.sort()
    return entries


def file_identity(stat: os.stat_result) -> str:
    """The ``device:inode:time`` string the index stores for a file."""
    return f"{stat.st_dev}:{stat.st_ino}:{identity_time_ns(stat)}"


def _key(stat: os.stat_result) -> tuple[int, int, int, int, int]:
    return (stat.st_dev, stat.st_ino, identity_time_ns(stat), stat.st_mtime_ns, stat.st_size)


class FileChangedError(OSError):
    """A path stopped naming the file whose bytes were just read."""


def archive_removal_slot(path: Path) -> Path:
    digest = hashlib.sha256(os.fsencode(path.name)).hexdigest()[:24]
    return path.with_name(f".archive-removal-{digest}") / "source"


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def clear_confirmed_archive_slot(path: Path, identity: str) -> None:
    """Retire only the empty slot recorded after a durable source removal."""
    folder = archive_removal_slot(path).parent
    with file_access(path):
        observed = folder.lstat()
        if not stat_module.S_ISDIR(observed.st_mode) or file_identity(observed) != identity:
            raise FileChangedError("archive removal slot changed")
        folder.rmdir()
        _sync_directory(path.parent)


def _unlink_archive_source_posix(path: Path, expected: FileSnapshot,
                                 confirm_removal: Callable[[str], None] | None = None) -> None:
    # POSIX unlink targets a name, not an open descriptor. Move the current
    # directory entry out of the public namespace before deciding what to delete.
    slot = archive_removal_slot(path)
    with file_access(path):
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        created = moved = False
        try:
            with os.fdopen(fd, "rb") as stream:
                before = os.fstat(fd)
                if (not stat_module.S_ISREG(before.st_mode) or file_identity(before) != expected.identity
                        or stream.read() != expected.data):
                    raise FileChangedError("archive source changed before guarded removal")
                try:
                    slot.parent.mkdir(mode=0o700)
                    created = True
                except FileExistsError as exc:
                    raise FileChangedError(f"archive removal already has a recovery slot at {slot}") from exc
                path.rename(slot)
                moved = True
            # Some mounts hide a renamed entry until the original descriptor
            # closes. The open descriptor pinned the inode through the rename.
            _sync_directory(slot.parent)
            _sync_directory(path.parent)
            captured = slot.lstat()
            if ((captured.st_dev, captured.st_ino) != (before.st_dev, before.st_ino)
                    or read_bytes_snapshot(slot).data != expected.data):
                # Restore only into a vacant name. A second replacement at
                # the source must survive, so keep the capture on collision.
                try:
                    os.link(slot, path, follow_symlinks=False)
                except OSError as exc:
                    raise FileChangedError(f"archive source changed; preserved at {slot}") from exc
                _sync_directory(path.parent)
                slot.unlink()
                moved = False
                raise FileChangedError("archive source changed and was restored")
            slot.unlink()
            if confirm_removal is not None:
                _sync_directory(slot.parent)
                confirm_removal(file_identity(slot.parent.lstat()))
            moved = False
        finally:
            if created and not moved:
                slot.parent.rmdir()
                _sync_directory(path.parent)


def unlink_archive_source(path: Path, expected: FileSnapshot, *,
                          confirm_removal: Callable[[str], None] | None = None) -> None:
    """Remove the observed file without deleting a replacement at its public path."""
    if os.name != "nt":
        _unlink_archive_source_posix(path, expected, confirm_removal)
        return

    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = (wintypes.HANDLE,)
    close.restype = wintypes.BOOL
    dispose = kernel.SetFileInformationByHandle
    dispose.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
    dispose.restype = wintypes.BOOL

    with file_access(path):
        read_and_delete = 0x80000000 | 0x00010000
        open_existing, open_reparse_point = 3, 0x00200000
        handle = create(str(path), read_and_delete, 0, None, open_existing, open_reparse_point, None)
        if handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except BaseException:
            close(handle)
            raise
        with os.fdopen(fd, "rb") as stream:
            stat = os.fstat(fd)
            if (getattr(stat, "st_file_attributes", 0) & 0x400
                    or file_identity(stat) != expected.identity or stream.read() != expected.data):
                raise FileChangedError("archive source changed before guarded removal")
            delete_file = ctypes.c_ubyte(1)
            file_disposition_info = 4
            if not dispose(handle, file_disposition_info, ctypes.byref(delete_file), ctypes.sizeof(delete_file)):
                raise ctypes.WinError(ctypes.get_last_error())


# Hosted CI, 2026-11-07 (the "promotion interrupted" intermittent, three runs before):
# os.replace raised PermissionError on a just-written note. Another process (a virus
# scan or the search indexer reading the new file) briefly held the destination. On
# Windows the replacement is retried a few times, about 1 s in all, and then the error
# stands. Elsewhere a PermissionError is a real one and is never retried.
RETRY_REPLACE = os.name == "nt"
REPLACE_WAITS = (0.02, 0.04, 0.08, 0.16, 0.25, 0.25, 0.25)


def replace(source: Path, destination: Path) -> None:
    """os.replace, waiting out a brief hold on the destination (see above)."""
    import time
    for wait in (*REPLACE_WAITS, None) if RETRY_REPLACE else (None,):
        try:
            os.replace(source, destination)
            return
        except PermissionError:
            if wait is None:
                raise
            time.sleep(wait)


def file_access(path: Path) -> Any:
    """One reentrant lock per canonical path, reclaimed after its last user."""
    key = os.path.normcase(str(path.resolve()))
    with _guard:
        lock = _locks.get(key)
        if lock is None:
            lock = threading.RLock()
            _locks[key] = lock
        return lock


def read_bytes(path: Path) -> bytes:
    """Close this Core read handle before same-path atomic replacement."""
    with file_access(path):
        return path.read_bytes()


def read_bytes_snapshot(path: Path) -> FileSnapshot:
    """Read bytes and metadata from one handle, rejecting a replaced path.

    The post-close path stat matters on POSIX, where an open file can be
    renamed or deleted while it is being read.  On Windows the ordinary CRT
    handle also gives the replacement side a short, deterministic exclusion
    window.  Core's own writers additionally share ``file_access(path)``.
    """
    with file_access(path):
        with path.open("rb") as reader:
            # Simple instrumented readers used by deterministic concurrency
            # tests need not expose ``fileno``; real filesystem handles do.
            descriptor = getattr(reader, "fileno", None)
            before = os.fstat(descriptor()) if callable(descriptor) else path.stat()
            data = reader.read()
            seek = getattr(reader, "seek", None)
            if callable(seek):
                seek(0)
                verified = reader.read()
            else:
                verified = data
            after = os.fstat(descriptor()) if callable(descriptor) else path.stat()
        named = path.stat()
    after_key = _key(after)
    if data != verified or _key(before) != after_key or after_key != _key(named):
        raise FileChangedError("file changed while its index snapshot was being read")
    return FileSnapshot(data=data, mtime=after.st_mtime, mtime_ns=after.st_mtime_ns,
                        size=after.st_size, device=after.st_dev, inode=after.st_ino,
                        ctime_ns=identity_time_ns(after))


def read_text(path: Path, *, encoding: str = "utf-8", errors: str = "strict") -> str:
    with file_access(path):
        return path.read_text(encoding=encoding, errors=errors)


def connected_read_path(vault, value):
    """Resolve reads using the library's existing content-root configuration."""
    from .content_roots import resolve_read_path
    return resolve_read_path(vault, value)
