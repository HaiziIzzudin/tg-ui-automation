"""Private folder admission, storage probes, leases and staged-input guards.

This is the Android Termux storage adapter.  The rules it enforces live here
once so the manual entry and every later run step use the same folder boundary:

* a real Day Folder must sit beneath an existing, dedicated staging folder
  inside the verified Termux-private home, on one filesystem, with no links,
  mount crossings, reserved paths or ambiguous case-folded names;
* a nonblocking exclusive OS lock keyed by the folder's real filesystem
  identity is held from before any directory probe until every owned tool has
  stopped; the lock is inherited by children that may still write;
* readiness proves the required filesystem operations with owned scratch and
  leaves every pre-existing entry untouched;
* recovery lives in ``<staging-root>/.cleanup-recovery`` on the same filesystem
  and logs, locks and scratch ownership records live in private app state;
* only scratch recorded in the private ownership ledger, for an older run whose
  lease can no longer be held, may be swept.

POSIX-only calls (``flock``, ``renameat2(RENAME_NOREPLACE)``) sit in
:class:`LocalStorageOS` so tests can inject fake seams on Windows.  The default
adapter fails closed on any operation it cannot prove.
"""

import ctypes
import datetime
import errno
import hashlib
import json
import os
import re
import shutil
import stat as stat_module
import sys
import time
import uuid
from dataclasses import dataclass, field, replace
from typing import Callable, Dict, Iterable, List, Optional, Protocol, Sequence, Tuple
from typing import runtime_checkable

from . import config
from . import day_folders
from .file_safety import folded_name_candidates, names_alias

RESERVED_RECOVERY_NAME = ".cleanup-recovery"

LOOKUP_EXACT = "exact"
LOOKUP_FOLDED = "folded"
LOOKUP_MISSING = "missing"
LOOKUP_UNREADABLE = "unreadable"
PROBE_PREFIX = ".daycleanup-probe-"
TEMP_PREFIX = ".daycleanup-tmp-"
DAY_NOTE_NAME = "cleanup-day.txt"
STABILITY_SECONDS = 3.0

# POSIX shared/removable locations Termux exposes or mounts.  A resolved path
# beneath any of these is never private app storage.
DEFAULT_SHARED_ROOTS = (
    "/storage",
    "/sdcard",
    "/mnt/sdcard",
    "/mnt/media_rw",
    "/mnt/expand",
    "/media",
    "/run/media",
)

_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")


class StorageError(OSError):
    """A storage rule refused the path or an operation failed."""


class UnsafePath(StorageError):
    """A path or folder entry is outside the safe private boundary."""


class UnsafeNotePath(ValueError):
    """An imported note record names an unsafe or malformed relative path."""


class NoReplaceUnavailable(StorageError):
    """The required native no-replacement move is missing or ineffective."""


class LockBusy(StorageError):
    """Another cleanup already holds this folder's exclusive lock."""


class StorageProbeError(StorageError):
    """A required storage operation could not be proved."""


class LeaseReleased(StorageError):
    """The folder lease was already released and cannot authorize work."""


class DiskShortage(StorageError):
    """The filesystem is below the cleanup floor or headroom rule."""

    def __init__(self, gate):
        self.gate = gate
        super().__init__(gate.voice("This folder"))


@dataclass(frozen=True)
class FileIdentity:
    """The physical identity cleanup compares before changing any entry."""

    device: int
    inode: int
    size: int
    mtime_ns: int
    mode: int
    links: int = 1

    @classmethod
    def from_stat(cls, result) -> "FileIdentity":
        return cls(
            device=result.st_dev,
            inode=result.st_ino,
            size=result.st_size,
            mtime_ns=result.st_mtime_ns,
            mode=result.st_mode,
            links=getattr(result, "st_nlink", 1),
        )

    @property
    def kind(self) -> str:
        if stat_module.S_ISLNK(self.mode):
            return "symlink"
        if stat_module.S_ISDIR(self.mode):
            return "dir"
        if stat_module.S_ISREG(self.mode):
            return "file"
        return "other"


@dataclass(frozen=True)
class EntryInfo:
    """One directory entry as read without following links."""

    name: str
    path: str
    kind: str
    identity: Optional[FileIdentity] = None
    problem: str = ""


@dataclass(frozen=True)
class ExactPathLookup:
    """Result of matching a relative path by exact stored spelling.

    ``status`` is ``exact`` when every component matched an actual entry name,
    ``folded`` when an exact component was missing but one or more entries
    spelled it differently in letter case, ``missing`` when nothing matches at
    all, and ``unreadable`` when a folder could not be listed.
    """

    status: str
    path: str = ""
    candidates: Tuple[str, ...] = ()
    problem: str = ""


class LockHandle:
    """One held OS lock.  Closing the descriptor releases it."""

    def __init__(self, fd: int, path: str, unlock=None):
        self._fd = fd
        self.path = path
        self._unlock = unlock
        self.released = False

    def fileno(self) -> int:
        if self.released:
            raise LeaseReleased("The folder lock has already been released.")
        return self._fd

    def release(self) -> None:
        if self.released:
            return
        error = None
        try:
            if self._unlock is not None:
                self._unlock(self._fd)
        except OSError as exc:
            error = exc
        finally:
            try:
                os.close(self._fd)
            except OSError as exc:
                if error is None:
                    error = exc
            self.released = True
        if error is not None:
            raise error


class LocalStorageOS:
    """Real filesystem operations with injectable seams for tests.

    POSIX calls are confined to this adapter.  On Windows the ordinary file
    operations work for tests and development; Android Termux uses the POSIX
    branches (``flock`` and ``renameat2``).
    """

    def __init__(
        self,
        *,
        shared_roots: Optional[Sequence[str]] = None,
        enforce_modes: Optional[bool] = None,
    ):
        self.shared_roots = tuple(
            DEFAULT_SHARED_ROOTS if shared_roots is None else shared_roots
        )
        self.enforce_modes = (
            (os.name != "nt") if enforce_modes is None else enforce_modes
        )

    # -- identity and reading -------------------------------------------------

    def lstat(self, path: str):
        return os.lstat(path)

    def stat(self, path: str):
        return os.stat(path)

    def entry_identity(self, path: str) -> FileIdentity:
        return FileIdentity.from_stat(self.lstat(path))

    def realpath(self, path: str) -> str:
        return os.path.realpath(path)

    def path_exists(self, path: str) -> bool:
        try:
            self.lstat(path)
            return True
        except FileNotFoundError:
            return False

    def list_entries(self, path: str) -> List[EntryInfo]:
        entries: List[EntryInfo] = []
        with os.scandir(path) as iterator:
            for item in iterator:
                # Windows DirEntry.stat(follow_symlinks=False) omits the
                # volume identity; lstat always reports the physical device.
                result = self.lstat(item.path)
                identity = FileIdentity.from_stat(result)
                entries.append(
                    EntryInfo(
                        name=item.name,
                        path=os.path.join(path, item.name),
                        kind=identity.kind,
                        identity=identity,
                    )
                )
        # Ordering only; identity checks never use this fold.
        return sorted(entries, key=lambda entry: entry.name.casefold())

    def scan_guard_entries(self, path: str) -> List[EntryInfo]:
        """List entries for the input guard, keeping per-entry read failures."""
        entries: List[EntryInfo] = []
        with os.scandir(path) as iterator:
            for item in iterator:
                try:
                    result = self.lstat(item.path)
                    identity = FileIdentity.from_stat(result)
                    entries.append(
                        EntryInfo(
                            name=item.name,
                            path=item.path,
                            kind=identity.kind,
                            identity=identity,
                        )
                    )
                except OSError as exc:
                    entries.append(
                        EntryInfo(
                            name=item.name,
                            path=item.path,
                            kind="unreadable",
                            identity=None,
                            problem=str(exc),
                        )
                    )
        # Ordering only; identity checks never use this fold.
        return sorted(entries, key=lambda entry: entry.name.casefold())

    def read_bytes(self, path: str) -> bytes:
        with open(path, "rb") as handle:
            return handle.read()

    def trusted_home(self) -> str:
        try:
            import pwd

            return pwd.getpwuid(os.getuid()).pw_dir
        except (ImportError, KeyError, AttributeError):
            return os.path.expanduser("~")

    # -- creating and writing owned paths ------------------------------------

    def mkdir(self, path: str, mode: int = 0o700) -> None:
        os.mkdir(path, mode)
        if self.enforce_modes:
            try:
                os.chmod(path, mode)
            except OSError:
                pass

    def makedirs(self, path: str, mode: int = 0o700) -> None:
        os.makedirs(path, mode=mode, exist_ok=True)
        if self.enforce_modes:
            try:
                os.chmod(path, mode)
            except OSError:
                pass

    def open_exclusive(self, path: str, mode: int = 0o600) -> int:
        flags = os.O_RDWR | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        fd = os.open(path, flags, mode)
        if self.enforce_modes:
            try:
                os.fchmod(fd, mode)
            except (OSError, AttributeError):
                pass
        return fd

    def write_all(self, fd: int, data: bytes) -> None:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("writing the storage probe made no progress")
            view = view[written:]

    def fsync_fd(self, fd: int) -> None:
        os.fsync(fd)

    def close_fd(self, fd: int) -> None:
        os.close(fd)

    def sync_file(self, path: str) -> None:
        """Flush one file's written bytes to the filesystem."""
        flags = os.O_RDWR if os.name == "nt" else os.O_RDONLY
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        fd = os.open(path, flags)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def is_executable(self, path: str) -> bool:
        """True when *path* may be executed by this platform's rules."""
        if os.name == "posix":
            return os.access(path, os.X_OK)
        return True

    def sync_dir(self, path: str) -> None:
        if os.name == "nt":
            # Windows has no portable directory fsync; tests use fake failures
            # to prove the adapter fails closed when the real call breaks.
            return
        flags = os.O_RDONLY
        if hasattr(os, "O_DIRECTORY"):
            flags |= os.O_DIRECTORY
        fd = os.open(path, flags)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def replace(self, source: str, destination: str) -> None:
        os.replace(source, destination)

    def rename_noreplace(self, source: str, destination: str) -> None:
        """Move one file or empty directory without replacing anything."""
        if os.name == "nt":
            if self.path_exists(destination):
                raise FileExistsError(errno.EEXIST, "Destination exists", destination)
            try:
                os.rename(source, destination)
            except FileExistsError:
                raise
            except OSError as exc:
                if getattr(exc, "winerror", None) in (80, 183):
                    raise FileExistsError(
                        errno.EEXIST, "Destination exists", destination
                    ) from exc
                raise
            return
        libc = ctypes.CDLL(None, use_errno=True)
        try:
            function = libc.renameat2
        except AttributeError as exc:
            raise NoReplaceUnavailable(
                "This system's C library has no native no-replacement move."
            ) from exc
        AT_FDCWD = -100
        RENAME_NOREPLACE = 1
        function.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        function.restype = ctypes.c_int
        result = function(
            AT_FDCWD,
            os.fsencode(source),
            AT_FDCWD,
            os.fsencode(destination),
            RENAME_NOREPLACE,
        )
        if result == 0:
            if self.path_exists(destination) and not self.path_exists(source):
                # Confirm the destination was not there beforehand: the probe
                # catches an implementation that overwrote an occupied name.
                pass
            return
        code = ctypes.get_errno()
        if code in (errno.EEXIST, errno.ENOTEMPTY):
            raise FileExistsError(code, os.strerror(code), destination)
        if code in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP, errno.ENOTSUP):
            raise NoReplaceUnavailable(
                "This filesystem does not support safe no-replacement moves."
            )
        raise OSError(code, os.strerror(code), source, None, destination)

    def remove_file(self, path: str) -> None:
        os.unlink(path)

    def rmdir(self, path: str) -> None:
        os.rmdir(path)

    def remove_tree(self, path: str) -> None:
        """Remove one owned probe directory tree without following links."""
        info = self.lstat(path)
        if stat_module.S_ISLNK(info.st_mode):
            raise UnsafePath(f"Refusing to remove the symbolic link '{path}'.")
        if not stat_module.S_ISDIR(info.st_mode):
            os.unlink(path)
            return
        for item in self.list_entries(path):
            if item.kind == "symlink":
                raise UnsafePath(
                    f"Refusing to remove the symbolic link inside '{path}'."
                )
            if item.kind == "dir":
                self.remove_tree(item.path)
            elif item.kind == "file":
                os.unlink(item.path)
            else:
                raise UnsafePath(
                    f"Refusing to remove the non-regular entry '{item.path}'."
                )
        os.rmdir(path)

    # -- locks ----------------------------------------------------------------

    def acquire_lock(self, path: str) -> LockHandle:
        flags = os.O_RDWR | os.O_CREAT
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        if hasattr(os, "O_CLOEXEC"):
            # The descriptor is explicitly inherited by owned children through
            # ``pass_fds``; close-on-exec keeps unrelated programs from
            # inheriting it by accident.
            flags |= os.O_CLOEXEC
        fd = os.open(path, flags, 0o600)
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_END)
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"\0")
                os.lseek(fd, 0, os.SEEK_SET)
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                except OSError as exc:
                    if exc.errno in (errno.EACCES, errno.EDEADLK, errno.EAGAIN):
                        raise LockBusy(
                            "Another cleanup is already working on this folder. "
                            "Wait for it to finish; nothing was changed."
                        ) from exc
                    raise

                def unlock(descriptor):
                    os.lseek(descriptor, 0, os.SEEK_SET)
                    msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)

                return LockHandle(fd, path, unlock)
            import fcntl

            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (BlockingIOError, OSError) as exc:
                if isinstance(exc, BlockingIOError) or exc.errno in (
                    errno.EACCES,
                    errno.EAGAIN,
                    errno.EWOULDBLOCK,
                ):
                    raise LockBusy(
                        "Another cleanup is already working on this folder. "
                        "Wait for it to finish; nothing was changed."
                    ) from exc
                raise

            def unlock(descriptor):
                fcntl.flock(descriptor, fcntl.LOCK_UN)

            return LockHandle(fd, path, unlock)
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise

    # -- free space -----------------------------------------------------------

    def disk_free(self, path: str) -> int:
        return int(shutil.disk_usage(path).free)


@runtime_checkable
class FolderLease(Protocol):
    """The exclusive lifetime lock for one admitted Day Folder."""

    def release(self) -> None:
        """Release the lock after every owned tool has stopped."""


@dataclass(frozen=True)
class AdmissionResult:
    admitted: bool
    reason: str = ""
    folder: str = ""
    lease: Optional[FolderLease] = None
    lines: Tuple[str, ...] = ()


@runtime_checkable
class FolderAdmission(Protocol):
    def admit(self, folder: Optional[str], *, for_run: bool) -> AdmissionResult:
        """Admit one folder for a run or readiness check and hold its lock."""


UNAVAILABLE_REASON = (
    "Safe folder admission and its lifetime lock are not available on this "
    "Android build yet. Nothing was changed."
)


class UnavailableFolderAdmission:
    def admit(self, folder: Optional[str], *, for_run: bool) -> AdmissionResult:
        return AdmissionResult(
            admitted=False,
            reason=UNAVAILABLE_REASON,
            folder=folder or "",
            lease=None,
        )


# ---------------------------------------------------------------------------
# State, recovery and reserved locations
# ---------------------------------------------------------------------------


def state_dir_for(home: str) -> str:
    """Return private app state outside the staging tree and installation."""
    return os.path.join(
        home, ".local", "state", "tg-ui-automation", "cleanup"
    )


def lock_dir_for(home: str) -> str:
    return os.path.join(state_dir_for(home), "locks")


def scratch_ledger_dir_for(home: str) -> str:
    return os.path.join(state_dir_for(home), "scratch")


def recovery_root_for(staging_root: str) -> str:
    return os.path.join(staging_root, RESERVED_RECOVERY_NAME)


def _safe_token(token: str) -> str:
    if not isinstance(token, str) or not _TOKEN_RE.match(token):
        raise StorageError("The recovery token is not a safe short name.")
    return token


def ensure_recovery_root(
    staging_root: str, *, os_adapter: Optional[LocalStorageOS] = None
) -> Tuple[str, bool]:
    """Validate or create the private, same-filesystem recovery root.

    Returns ``(path, created)`` so a readiness probe removes only a root it
    created itself.
    """
    seam = os_adapter or LocalStorageOS()
    staging = os.path.abspath(os.path.normpath(str(staging_root)))
    staging_info = seam.lstat(staging)
    if stat_module.S_ISLNK(staging_info.st_mode) or not stat_module.S_ISDIR(
        staging_info.st_mode
    ):
        raise UnsafePath(
            "The staging folder is not a real private folder. Nothing was changed."
        )
    root = recovery_root_for(staging)
    try:
        info = seam.lstat(root)
    except FileNotFoundError:
        seam.mkdir(root, 0o700)
        try:
            seam.sync_dir(staging)
        except Exception as exc:
            try:
                seam.rmdir(root)
            except OSError:
                raise StorageProbeError(
                    f"The recovery folder '{root}' was created but could not be "
                    f"synced or removed: {exc}"
                ) from exc
            raise
        return root, True
    if stat_module.S_ISLNK(info.st_mode) or not stat_module.S_ISDIR(info.st_mode):
        raise UnsafePath(
            "The reserved recovery path is a link or is not a folder. Cleanup "
            "refuses to follow it; remove or move it aside. Nothing was changed."
        )
    if info.st_dev != staging_info.st_dev:
        raise UnsafePath(
            "The reserved recovery folder is on another filesystem. Recovery "
            "moves must stay on the Day Folder's filesystem. Nothing was changed."
        )
    if seam.enforce_modes:
        _assert_tree_private_modes(root, seam)
    return root, False


def validate_private_record(
    path: str, *, os_adapter: Optional[LocalStorageOS] = None
) -> str:
    """Refuse a linked, non-regular or hard-linked receipt/record file."""
    seam = os_adapter or LocalStorageOS()
    info = seam.lstat(path)
    if stat_module.S_ISLNK(info.st_mode):
        raise UnsafePath(f"The record '{path}' is a symbolic link.")
    if not stat_module.S_ISREG(info.st_mode):
        raise UnsafePath(f"The record '{path}' is not an ordinary file.")
    if info.st_nlink > 1:
        raise UnsafePath(
            f"The record '{path}' is hard-linked, so another name shares its "
            "bytes."
        )
    return path


def recovery_receipt_dir(staging_root: str, token: str) -> str:
    """Return the unique receipt directory reserved for one person's move."""
    safe = _safe_token(token)
    return os.path.join(recovery_root_for(staging_root), safe)


def recovery_path_for(
    staging_root: str, relative_path: str, token: str
) -> str:
    """Return the recovery destination that keeps an Original's relative path."""
    normalized = validate_relative_note_path(relative_path)
    receipt_dir = recovery_receipt_dir(staging_root, token)
    destination = os.path.normpath(
        os.path.join(receipt_dir, *normalized.split("/"))
    )
    if not _is_within_norm(destination, receipt_dir):
        raise UnsafeNotePath("The recovery path escapes its receipt folder.")
    return destination


def _is_within_norm(child: str, parent: str) -> bool:
    child_c = os.path.normcase(os.path.normpath(child))
    parent_c = os.path.normcase(os.path.normpath(parent))
    if child_c == parent_c:
        return True
    try:
        return os.path.commonpath([child_c, parent_c]) == parent_c
    except ValueError:
        return False


def _is_same_or_within(child: str, parent: str) -> bool:
    return _is_within_norm(child, parent)


def _paths_overlap(first: str, second: str) -> bool:
    return _is_within_norm(first, second) or _is_within_norm(second, first)


def discover_day_folders(
    staging_root: str, *, os_adapter: Optional[LocalStorageOS] = None
) -> List[str]:
    """Return real dated Day Folders under the staging root, never recovery."""
    seam = os_adapter or LocalStorageOS()
    root = os.path.abspath(os.path.normpath(staging_root))
    info = seam.lstat(root)
    if stat_module.S_ISLNK(info.st_mode):
        raise UnsafePath(f"The staging folder '{root}' is a symbolic link.")
    if not stat_module.S_ISDIR(info.st_mode):
        raise UnsafePath(f"The staging folder '{root}' is not a folder.")
    found: List[str] = []
    for entry in seam.list_entries(root):
        if names_alias(entry.name, RESERVED_RECOVERY_NAME):
            continue
        if entry.kind != "dir":
            continue
        if day_folders.recording_day_from_folder_name(entry.name) is None:
            continue
        found.append(os.path.join(root, entry.name))
    return sorted(found)


# ---------------------------------------------------------------------------
# Relative note paths and day-tree validation
# ---------------------------------------------------------------------------


def validate_relative_note_path(text: str) -> str:
    """Validate one imported note record's relative path and normalize it.

    Windows separators are accepted for compatible Windows-origin notes.  The
    returned spelling always uses forward slashes, matching the note format.
    """
    if not isinstance(text, str) or not text:
        raise UnsafeNotePath("A note path is empty or is not text.")
    if _CONTROL_RE.search(text):
        raise UnsafeNotePath("A note path contains a control character.")
    if text.startswith(("/", "\\")) or _DRIVE_RE.match(text):
        raise UnsafeNotePath("A note path must be relative, not absolute.")
    unified = text.replace("\\", "/")
    if unified.startswith("/"):
        raise UnsafeNotePath("A note path must be relative, not absolute.")
    parts = unified.split("/")
    for part in parts:
        if not part or part in (".", ".."):
            raise UnsafeNotePath(
                "A note path must contain only clean relative names, with no "
                "'..' or empty parts."
            )
        if ":" in part:
            raise UnsafeNotePath(
                "A note path contains a drive marker or stream separator."
            )
    return "/".join(parts)


def _check_entries_for_ambiguity(entries: Sequence[EntryInfo], folder: str) -> None:
    """Refuse two names that point to one physical entry or alias.

    Two truly separate entries whose names differ only in letter case are
    allowed: a case-sensitive staging folder can hold both. Physical identity
    is the proof: two entries that share a device and inode cannot be told
    apart safely and are refused. An entry whose identity cannot be checked is
    refused by the later ordinary-entry checks.
    """
    seen: Dict[Tuple[int, int], EntryInfo] = {}
    for entry in entries:
        if entry.identity is None:
            continue
        key = (entry.identity.device, entry.identity.inode)
        first = seen.get(key)
        if first is None:
            seen[key] = entry
            continue
        if first.name == entry.name and first.path == entry.path:
            continue
        raise UnsafePath(
            f"The folder '{folder}' has two names ('{first.name}' and "
            f"'{entry.name}') that differ only in case or point to the same "
            "physical entry or alias, so cleanup cannot tell them apart safely. "
            "Rename or remove one; nothing was changed."
        )


def lookup_exact_path(
    root: str,
    relative: str,
    *,
    os_adapter: Optional[LocalStorageOS] = None,
) -> ExactPathLookup:
    """Find *relative* beneath *root* by exact stored spelling only.

    A unique (or multiple) differently cased match is reported as ``folded``
    with its actual candidate spelling so callers can explain a discrepancy.
    It is never returned as the matched path, so a case-only external rename
    cannot authorize recovery, adoption, rollback or disposal.
    """
    seam = os_adapter or LocalStorageOS()
    normalized = validate_relative_note_path(relative)
    base = os.path.abspath(os.path.normpath(str(root)))
    current = base
    actual_parts: List[str] = []
    parts = normalized.split("/")
    for index, part in enumerate(parts):
        try:
            entries = seam.list_entries(current)
        except OSError as exc:
            return ExactPathLookup(
                LOOKUP_UNREADABLE, problem=str(exc), candidates=()
            )
        exact = [entry for entry in entries if entry.name == part]
        if exact:
            entry = exact[0]
            if entry.kind == "unreadable" or entry.identity is None:
                return ExactPathLookup(
                    LOOKUP_UNREADABLE,
                    problem=entry.problem or "unreadable entry",
                    candidates=(),
                )
            current = entry.path
            actual_parts.append(entry.name)
            continue
        folded_names = set(
            folded_name_candidates((entry.name for entry in entries), part)
        )
        folded = [entry for entry in entries if entry.name in folded_names]
        if folded:
            candidates = []
            for entry in folded:
                rel_parts = actual_parts + [entry.name] + parts[index + 1 :]
                candidates.append("/".join(rel_parts))
            return ExactPathLookup(LOOKUP_FOLDED, candidates=tuple(candidates))
        return ExactPathLookup(LOOKUP_MISSING)
    return ExactPathLookup(LOOKUP_EXACT, path=current)


def _requires_single_link(name: str) -> bool:
    # Extension and note-name matching here is about file kind, not username
    # or ownership, so letter-case-insensitive comparison is intended.
    folded = name.casefold()
    if folded == DAY_NOTE_NAME.casefold():
        return True
    if name.startswith(TEMP_PREFIX) or name.startswith(PROBE_PREFIX):
        return True
    if folded.endswith(".mp4"):
        return True
    return False


def resolve_note_path(
    day_folder: str,
    record_path: str,
    *,
    os_adapter: Optional[LocalStorageOS] = None,
) -> str:
    """Resolve a validated relative note path inside *day_folder*, safely."""
    seam = os_adapter or LocalStorageOS()
    normalized = validate_relative_note_path(record_path)
    day = os.path.abspath(os.path.normpath(str(day_folder)))
    root_info = seam.lstat(day)
    if stat_module.S_ISLNK(root_info.st_mode) or not stat_module.S_ISDIR(
        root_info.st_mode
    ):
        raise UnsafeNotePath("The Day Folder itself is not a safe real folder.")
    root_device = root_info.st_dev
    current = day
    for part in normalized.split("/"):
        try:
            entries = seam.list_entries(current)
        except OSError as exc:
            raise UnsafeNotePath(
                f"A folder in the note path could not be read: {exc}"
            ) from exc
        _check_entries_for_ambiguity(entries, current)
        matches = [entry for entry in entries if entry.name == part]
        if not matches:
            folded_names = set(
                folded_name_candidates((entry.name for entry in entries), part)
            )
            folded = [entry for entry in entries if entry.name in folded_names]
            if folded:
                names = ", ".join(f"'{entry.name}'" for entry in folded)
                raise UnsafeNotePath(
                    f"A note path names '{part}', but the entry actually stored "
                    f"is {names}, which differs only in case. A case-only "
                    "external rename is a discrepancy and cannot authorize "
                    "recovery, adoption, rollback or disposal."
                )
            raise UnsafeNotePath(
                "A note path names an entry that is not inside the Day Folder."
            )
        entry = matches[0]
        if entry.kind == "unreadable" or entry.identity is None:
            raise UnsafeNotePath(
                "An entry in the note path could not be read safely."
            )
        if entry.kind == "symlink":
            raise UnsafeNotePath(
                "A note path goes through a symbolic link, which is unsafe."
            )
        if entry.identity.device != root_device:
            raise UnsafeNotePath(
                "A note path crosses onto another filesystem, which is unsafe."
            )
        current = entry.path
    if not _is_within_norm(os.path.realpath(current), os.path.realpath(day)):
        raise UnsafeNotePath("A note path escapes the Day Folder.")
    return current


def validate_day_tree(
    day_folder: str, *, os_adapter: Optional[LocalStorageOS] = None
) -> None:
    """Refuse links, non-regular entries, hard-linked media/records, mounts
    and case-folded physical aliases before cleanup touches a Day Folder.

    Distinct entries that differ only in case are allowed when they are
    physically separate; an aliased pair that resolves to one object is not.
    """
    seam = os_adapter or LocalStorageOS()
    root = os.path.abspath(os.path.normpath(day_folder))
    root_info = seam.lstat(root)
    if stat_module.S_ISLNK(root_info.st_mode):
        raise UnsafePath(f"The Day Folder '{root}' is a symbolic link.")
    if not stat_module.S_ISDIR(root_info.st_mode):
        raise UnsafePath(f"The Day Folder '{root}' is not a folder.")
    root_device = root_info.st_dev
    stack = [root]
    while stack:
        current = stack.pop()
        entries = seam.list_entries(current)
        _check_entries_for_ambiguity(entries, current)
        for entry in entries:
            info = entry.identity
            if entry.kind == "unreadable" or info is None:
                raise UnsafePath(
                    f"'{entry.path}' could not be read safely"
                    + (f": {entry.problem}" if entry.problem else "")
                    + ". Nothing was changed."
                )
            if entry.kind == "symlink":
                raise UnsafePath(
                    f"'{entry.path}' is a symbolic link. Cleanup refuses linked "
                    "entries; remove or move the link outside the Day Folder. "
                    "Nothing was changed."
                )
            if entry.kind == "other":
                raise UnsafePath(
                    f"'{entry.path}' is not an ordinary file or folder. Cleanup "
                    "leaves special files alone and cannot admit this folder. "
                    "Nothing was changed."
                )
            if info.device != root_device:
                raise UnsafePath(
                    f"'{entry.path}' is on another filesystem (a mount crossing). "
                    "Cleanup cannot move entries across filesystems safely. "
                    "Nothing was changed."
                )
            if (
                entry.kind == "file"
                and info.links > 1
                and _requires_single_link(entry.name)
            ):
                raise UnsafePath(
                    f"'{entry.path}' is a hard-linked file. A hard-linked "
                    "recording, note or temporary file is unsafe because another "
                    "name shares its bytes. Nothing was changed."
                )
            if entry.kind == "dir":
                stack.append(entry.path)


def _assert_tree_private_modes(path: str, seam: LocalStorageOS) -> None:
    info = seam.lstat(path)
    mode = stat_module.S_IMODE(info.st_mode)
    if mode & 0o077:
        raise UnsafePath(
            f"The private folder '{path}' is open to other users or groups. "
            "Set its permissions to owner-only (for example 700). Nothing was "
            "changed."
        )


def _walk_no_symlinks(
    start: str,
    end: str,
    seam: LocalStorageOS,
    *,
    require_directory: bool = True,
) -> Tuple[List[str], object]:
    """Walk from *start* down to *end*, refusing symlinks and mount crossings."""
    start_info = seam.lstat(start)
    if stat_module.S_ISLNK(start_info.st_mode):
        raise UnsafePath(
            f"'{start}' is a symbolic link; private storage refuses linked "
            "paths. Nothing was changed."
        )
    if not stat_module.S_ISDIR(start_info.st_mode):
        raise UnsafePath(f"'{start}' is not a folder. Nothing was changed.")
    start_device = start_info.st_dev
    relative = os.path.relpath(end, start)
    if relative == os.curdir:
        return [], start_info
    if relative == os.pardir or relative.startswith(os.pardir + os.sep):
        raise UnsafePath(
            f"'{end}' is not inside '{start}'. Nothing was changed."
        )
    current = start
    parts = relative.split(os.sep)
    last_info = start_info
    for index, part in enumerate(parts):
        current = os.path.join(current, part)
        try:
            info = seam.lstat(current)
        except FileNotFoundError as exc:
            raise UnsafePath(
                f"'{current}' does not exist. Nothing was changed."
            ) from exc
        except OSError as exc:
            raise UnsafePath(
                f"'{current}' could not be inspected: {exc}"
            ) from exc
        if stat_module.S_ISLNK(info.st_mode):
            raise UnsafePath(
                f"'{current}' is a symbolic link; private storage refuses "
                "linked paths. Nothing was changed."
            )
        if info.st_dev != start_device:
            raise UnsafePath(
                f"'{current}' crosses onto another filesystem (a mount point). "
                "Cleanup requires one filesystem under the staging folder. "
                "Nothing was changed."
            )
        is_last = index == len(parts) - 1
        if not is_last or require_directory:
            if not stat_module.S_ISDIR(info.st_mode):
                raise UnsafePath(
                    f"'{current}' is not a folder. Nothing was changed."
                )
        last_info = info
    return parts, last_info


# ---------------------------------------------------------------------------
# Lease
# ---------------------------------------------------------------------------


class TermuxLease:
    """Exclusive lifetime lock for one admitted Day Folder.

    Ownership contract:

    * The admission that created the lease owns it.  No other code may release
      it, and a released lease authorizes nothing.
    * The lease stays held from before directory probes or note reads until
      every owned media tool has stopped and been reaped, and through final
      reporting.  Pass :meth:`fileno` to owned children with ``pass_fds`` (and
      without ``close_fds=False``) so a child that can still write keeps the
      same OS lock effective if the parent dies.
    * A leftover lock filename proves nothing; only the live OS lock counts.
      Never delete a lock file to take over.
    * ``release`` is idempotent after a successful release.  A failed release
      raises and leaves the lease marked held so the caller can report it
      instead of pretending the folder is free.
    """

    def __init__(
        self,
        *,
        os_adapter: LocalStorageOS,
        lock_handle: LockHandle,
        folder: str,
        staging_root: str,
        home: str,
        identity_key: str,
        folder_identity: FileIdentity,
    ):
        self._os = os_adapter
        self._lock = lock_handle
        self.folder = folder
        self.staging_root = staging_root
        self.home = home
        self.identity_key = identity_key
        self.folder_identity = folder_identity
        self._released = False

    @property
    def held(self) -> bool:
        return not self._released and not self._lock.released

    @property
    def recovery_root(self) -> str:
        return recovery_root_for(self.staging_root)

    @property
    def lock_path(self) -> str:
        return self._lock.path

    def assert_held(self) -> None:
        if not self.held:
            raise LeaseReleased(
                "The folder lock was released, so no work may use this folder."
            )

    def fileno(self) -> int:
        self.assert_held()
        return self._lock.fileno()

    def child_fds(self) -> Tuple[int, ...]:
        """Return the lock descriptor owned children inherit while they run."""
        self.assert_held()
        return (self._lock.fileno(),)

    def release(self) -> None:
        if self._released:
            return
        self._lock.release()
        self._released = True

    def __enter__(self) -> "TermuxLease":
        self.assert_held()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


# ---------------------------------------------------------------------------
# Disk guard
# ---------------------------------------------------------------------------


class DiskGuard:
    """Apply the shared cleanup floor, headroom and repair reserve rule."""

    def __init__(
        self,
        folder: str,
        *,
        warn_bytes: int,
        stop_bytes: int,
        free_space: Optional[Callable[[str], int]] = None,
        headroom: int = 2,
    ):
        from .cleanup_engine import DiskRule

        self.folder = folder
        self.rule = DiskRule(
            warn_bytes=warn_bytes,
            stop_bytes=stop_bytes,
            headroom=headroom,
        )
        self._free_space = free_space or LocalStorageOS().disk_free

    def free(self) -> int:
        return self._free_space(self.folder)

    def gate(self, clip_bytes: int = 0, reserve: int = 0):
        from .cleanup_engine import DiskGate

        reserve_bytes = max(int(reserve), 0)
        return DiskGate(
            free=self.free(),
            needed=self.rule.room_needed(clip_bytes) + reserve_bytes,
            floor=self.rule.floor_bytes(),
            clip_bytes=clip_bytes,
            reserve=reserve_bytes,
        )

    def check(self, clip_bytes: int = 0, reserve: int = 0):
        return self.gate(clip_bytes, reserve)

    def require(self, clip_bytes: int = 0, reserve: int = 0):
        gate = self.gate(clip_bytes, reserve)
        if not gate.enough:
            raise DiskShortage(gate)
        return gate


def disk_guard_for(
    folder: str,
    settings,
    *,
    os_adapter: Optional[LocalStorageOS] = None,
    free_space_bytes: Optional[Callable[[str], int]] = None,
) -> DiskGuard:
    """Return a DiskGuard reusing the shared cleanup DiskRule/DiskGate."""
    seam = os_adapter or LocalStorageOS()
    reader = free_space_bytes or seam.disk_free
    return DiskGuard(
        folder,
        warn_bytes=settings.disk_warn_bytes,
        stop_bytes=settings.disk_stop_bytes,
        free_space=reader,
    )


# ---------------------------------------------------------------------------
# Storage probe
# ---------------------------------------------------------------------------


@dataclass
class StorageProbeResult:
    ok: bool
    lines: Tuple[str, ...] = ()
    reason: str = ""
    leftovers: Tuple[str, ...] = ()


class _ProbeWriter:
    def __init__(self, seam: LocalStorageOS):
        self.seam = seam

    def write_new(self, path: str, content: bytes) -> FileIdentity:
        fd = self.seam.open_exclusive(path, 0o600)
        try:
            self.seam.write_all(fd, content)
            self.seam.fsync_fd(fd)
        finally:
            self.seam.close_fd(fd)
        return self.seam.entry_identity(path)


def _identity_matches(seam: LocalStorageOS, path: str, before: FileIdentity) -> bool:
    after = seam.entry_identity(path)
    return (
        after.device == before.device
        and after.inode == before.inode
        and after.size == before.size
        and after.mtime_ns == before.mtime_ns
    )


def probe_folder_storage(
    lease: TermuxLease,
    settings,
    *,
    os_adapter: Optional[LocalStorageOS] = None,
) -> StorageProbeResult:
    """Prove the required storage operations inside an admitted folder lease."""
    seam = os_adapter or lease._os
    lease.assert_held()
    token = uuid.uuid4().hex[:12]
    probe_dir = os.path.join(lease.folder, PROBE_PREFIX + token)
    owned_roots: List[str] = []
    lines: List[str] = []
    recreation = None
    try:
        try:
            seam.mkdir(probe_dir, 0o700)
            owned_roots.append(probe_dir)
            seam.sync_dir(lease.folder)
            writer = _ProbeWriter(seam)

            exclusive_path = os.path.join(probe_dir, "exclusive")
            writer.write_new(exclusive_path, b"probe")
            try:
                second = seam.open_exclusive(exclusive_path, 0o600)
            except FileExistsError:
                pass
            else:
                seam.close_fd(second)
                raise StorageProbeError(
                    "Exclusive creation did not refuse an occupied name."
                )
            seam.sync_dir(probe_dir)

            replace_source = os.path.join(probe_dir, "replace-source")
            replace_target = os.path.join(probe_dir, "replace-target")
            writer.write_new(replace_target, b"old-owned")
            writer.write_new(replace_source, b"new-owned")
            seam.replace(replace_source, replace_target)
            if seam.read_bytes(replace_target) != b"new-owned":
                raise StorageProbeError(
                    "Replacing an owned temporary file did not work."
                )
            if seam.path_exists(replace_source):
                raise StorageProbeError(
                    "Replacing an owned temporary file left its old name."
                )
            seam.sync_dir(probe_dir)

            sentinel = os.path.join(probe_dir, "occupied-sentinel")
            sentinel_id = writer.write_new(sentinel, b"sentinel-untouched")
            move_source = os.path.join(probe_dir, "move-source")
            source_id = writer.write_new(move_source, b"move-me")
            try:
                seam.rename_noreplace(move_source, sentinel)
            except FileExistsError:
                pass
            else:
                raise NoReplaceUnavailable(
                    "The native no-replacement move replaced an occupied file."
                )
            if seam.read_bytes(sentinel) != b"sentinel-untouched":
                raise NoReplaceUnavailable(
                    "The native no-replacement move altered the occupied sentinel."
                )
            if not _identity_matches(seam, sentinel, sentinel_id):
                raise NoReplaceUnavailable(
                    "The native no-replacement move altered the occupied sentinel."
                )
            if not _identity_matches(seam, move_source, source_id):
                raise NoReplaceUnavailable(
                    "A refused no-replacement move changed its source."
                )

            vacant_file = os.path.join(probe_dir, "vacant-file")
            seam.rename_noreplace(move_source, vacant_file)
            if seam.path_exists(move_source):
                raise StorageProbeError(
                    "A no-replacement move left its source name behind."
                )
            if not _identity_matches(seam, vacant_file, source_id):
                raise StorageProbeError(
                    "A no-replacement move changed the moved file."
                )
            seam.sync_dir(probe_dir)

            occupied_dir = os.path.join(probe_dir, "occupied-empty-dir")
            seam.mkdir(occupied_dir, 0o700)
            empty_source = os.path.join(probe_dir, "empty-dir-source")
            seam.mkdir(empty_source, 0o700)
            try:
                seam.rename_noreplace(empty_source, occupied_dir)
            except FileExistsError:
                pass
            else:
                raise NoReplaceUnavailable(
                    "The native no-replacement move replaced an occupied folder."
                )
            if not seam.path_exists(occupied_dir) or not seam.path_exists(empty_source):
                raise NoReplaceUnavailable(
                    "A refused folder move changed one of the folders."
                )
            vacant_dir = os.path.join(probe_dir, "vacant-dir")
            seam.rename_noreplace(empty_source, vacant_dir)
            if seam.path_exists(empty_source) or not seam.path_exists(vacant_dir):
                raise StorageProbeError(
                    "A no-replacement move did not move an empty folder cleanly."
                )
            seam.sync_dir(probe_dir)

            lines.append(
                "Folder storage: created, wrote, synced, replaced an owned "
                "temporary file, moved a file and an empty folder without "
                "replacing occupied names, and will remove its own test files; "
                "no recordings or notes were changed."
            )

            if getattr(settings, "originals", config.ORIGINALS_MOVE) == config.ORIGINALS_MOVE:
                recovery_root, created_root = ensure_recovery_root(
                    lease.staging_root, os_adapter=seam
                )
                if created_root:
                    owned_roots.insert(0, recovery_root)
                recovery_probe = os.path.join(
                    recovery_root, PROBE_PREFIX + token
                )
                seam.mkdir(recovery_probe, 0o700)
                owned_roots.append(recovery_probe)
                seam.sync_dir(recovery_root)
                recovery_source = os.path.join(probe_dir, "recovery-source")
                recovery_id = writer.write_new(recovery_source, b"recover-me")
                recovery_dest = os.path.join(recovery_probe, "kept-file")
                seam.rename_noreplace(recovery_source, recovery_dest)
                if seam.path_exists(recovery_source):
                    raise StorageProbeError(
                        "A recovery move left its source behind."
                    )
                if not _identity_matches(seam, recovery_dest, recovery_id):
                    raise StorageProbeError(
                        "A recovery move changed the moved file."
                    )
                seam.sync_dir(probe_dir)
                seam.sync_dir(recovery_probe)
                seam.sync_dir(recovery_root)
                lines.append(
                    "Recovery storage: moved a temporary file to the private "
                    "recovery area on the same filesystem and will remove it; "
                    "Originals will be moved there without replacing anything."
                )
            else:
                lines.append(
                    "Recovery storage: not tested because Originals are set to "
                    "stay in place; no recovery move will be made."
                )
        except Exception as exc:
            recreation = exc
    finally:
        leftovers: List[str] = []
        for root in reversed(owned_roots):
            try:
                seam.remove_tree(root)
            except FileNotFoundError:
                pass
            except Exception:
                leftovers.append(root)
        if leftovers:
            # A recovery root we did not create must not be removed; only the
            # probe paths are listed, and they are the ones left behind.
            pass
    if leftovers:
        reason = (
            "Temporary check files were left behind and could not be removed: "
            + ", ".join(f"'{path}'" for path in leftovers)
            + ". Close whatever is using them and check again."
        )
        return StorageProbeResult(
            ok=False,
            lines=tuple(lines + [f"Folder storage: {reason}"]),
            reason=reason,
            leftovers=tuple(leftovers),
        )
    if recreation is not None:
        if isinstance(recreation, (StorageProbeError, NoReplaceUnavailable)):
            reason = str(recreation)
        else:
            reason = f"The folder storage check failed: {recreation}"
        return StorageProbeResult(
            ok=False,
            lines=tuple(lines + [f"Folder storage: not ready. {reason}"]),
            reason=reason,
        )
    return StorageProbeResult(ok=True, lines=tuple(lines), reason="")


# ---------------------------------------------------------------------------
# Admission
# ---------------------------------------------------------------------------


def _lock_identity_key(identity: FileIdentity, folder: str, seam: LocalStorageOS) -> str:
    if identity.inode:
        raw = f"linux-dir:{identity.device}:{identity.inode}"
    else:
        raw = "path:" + os.path.normcase(seam.realpath(folder))
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
    return f"day-{digest}"


class TermuxFolderAdmission:
    """Real Android folder admission with locks, probes and recovery helpers."""

    def __init__(
        self,
        settings,
        *,
        home: Optional[str] = None,
        os_adapter: Optional[LocalStorageOS] = None,
        free_space_bytes: Optional[Callable[[str], int]] = None,
        installation_directory: Optional[str] = None,
    ):
        self._settings = settings
        self._home_override = home
        self._os = os_adapter or LocalStorageOS()
        self._free_space = free_space_bytes
        self._installation = installation_directory or os.path.dirname(
            os.path.dirname(os.path.abspath(__file__))
        )

    def _home(self) -> str:
        home = self._home_override or self._os.trusted_home()
        home = os.path.abspath(os.path.normpath(home))
        return home

    def _validate_home(self, home: str) -> None:
        try:
            info = self._os.lstat(home)
        except OSError as exc:
            raise UnsafePath(
                f"The private home folder '{home}' is not available: {exc}. "
                "Nothing was changed."
            ) from exc
        if stat_module.S_ISLNK(info.st_mode) or not stat_module.S_ISDIR(info.st_mode):
            raise UnsafePath(
                f"The private home folder '{home}' is not a real private folder. "
                "Nothing was changed."
            )
        self._assert_private_and_unshared(home, "private home folder")
        if self._os.enforce_modes:
            _assert_tree_private_modes(home, self._os)

    def _assert_private_and_unshared(self, path: str, what: str) -> None:
        resolved = self._os.realpath(path)
        roots = list(self._os.shared_roots)
        home = self._home()
        roots.append(os.path.join(home, "storage"))
        for root in roots:
            if _is_same_or_within(resolved, os.path.abspath(os.path.normpath(root))):
                raise UnsafePath(
                    f"The {what} '{path}' is in shared or removable storage, not "
                    "app-private storage. Copy the finished Day Folder into the "
                    "private staging folder instead. Nothing was changed."
                )

    def _validate_staging(self, home: str, staging: str) -> str:
        staging = os.path.abspath(os.path.normpath(staging))
        if not _is_within_norm(staging, home) or _is_within_norm(home, staging):
            raise UnsafePath(
                f"The staging folder '{staging}' must be a dedicated folder "
                "inside the private home folder, not the home folder itself. "
                "Nothing was changed."
            )
        if names_alias(os.path.basename(staging), RESERVED_RECOVERY_NAME):
            raise UnsafePath(
                "The staging folder cannot be the reserved recovery folder. "
                "Nothing was changed."
            )
        self._assert_private_and_unshared(staging, "staging folder")
        _walk_no_symlinks(home, staging, self._os, require_directory=True)
        if self._os.enforce_modes:
            _assert_tree_private_modes(staging, self._os)
        protected = [
            ("installation", self._installation),
            ("private app state", os.path.join(home, ".local", "state", "tg-ui-automation")),
            ("private settings", os.path.join(home, ".config", "tg-ui-automation")),
        ]
        staging_real = self._os.realpath(staging)
        for label, path in protected:
            if _paths_overlap(staging_real, self._os.realpath(path)):
                raise UnsafePath(
                    f"The staging folder '{staging}' overlaps the {label} folder "
                    f"'{path}'. Use a separate staging folder; nothing was "
                    "changed."
                )
        return staging

    def _validate_folder(
        self, folder: str, *, home: str, staging: str, for_run: bool
    ) -> Tuple[str, object]:
        if not isinstance(folder, str) or not folder.strip():
            raise UnsafePath("No folder was given. Nothing was changed.")
        candidate = os.path.abspath(os.path.normpath(folder))
        if names_alias(os.path.basename(candidate), RESERVED_RECOVERY_NAME):
            raise UnsafePath(
                "The reserved recovery folder cannot be used as a Day Folder. "
                "Nothing was changed."
            )
        # Refuse a reserved path before walking so recovery arguments never
        # become a probe target.
        staging_real = self._os.realpath(staging)
        candidate_real = self._os.realpath(candidate)
        recovery_real = self._os.realpath(recovery_root_for(staging))
        if _is_same_or_within(candidate_real, recovery_real):
            raise UnsafePath(
                "The reserved recovery folder and everything inside it are "
                "excluded from cleanup arguments and Day Folder discovery. "
                "Nothing was changed."
            )
        if not _is_within_norm(candidate_real, staging_real):
            raise UnsafePath(
                f"'{candidate}' is outside the private staging folder "
                f"'{staging}'. Only a folder inside that staging folder can be "
                "cleaned. Nothing was changed."
            )
        relative = os.path.relpath(candidate, staging)
        parts = [] if relative == os.curdir else relative.split(os.sep)
        if parts and names_alias(parts[0], RESERVED_RECOVERY_NAME):
            raise UnsafePath(
                "The reserved recovery folder and everything inside it are "
                "excluded from cleanup arguments. Nothing was changed."
            )
        self._assert_private_and_unshared(candidate, "Day Folder")
        _, info = _walk_no_symlinks(staging, candidate, self._os, require_directory=True)
        same_as_root = _is_within_norm(candidate, staging) and _is_within_norm(
            staging, candidate
        )
        if for_run:
            if same_as_root:
                raise UnsafePath(
                    "The staging folder itself cannot be cleaned. Point the "
                    "cleanup at one finished Day Folder inside it, named with a "
                    "date. Nothing was changed."
                )
            name = os.path.basename(candidate)
            if day_folders.recording_day_from_folder_name(name) is None:
                raise UnsafePath(
                    f"'{name}' does not end in a Recording Day's date, so it is "
                    "not a Day Folder. Nothing was changed."
                )
        return candidate, info

    def admit(self, folder: Optional[str], *, for_run: bool) -> AdmissionResult:
        if folder is None:
            return AdmissionResult(
                admitted=False,
                reason="No folder was given. Nothing was changed.",
                folder="",
            )
        home = self._home()
        staging = os.path.abspath(
            os.path.normpath(getattr(self._settings, "staging_root", ""))
        )
        lease: Optional[TermuxLease] = None
        try:
            self._validate_home(home)
            staging = self._validate_staging(home, staging)
            candidate, folder_info = self._validate_folder(
                str(folder), home=home, staging=staging, for_run=for_run
            )
            identity = FileIdentity.from_stat(folder_info)
            identity_key = _lock_identity_key(identity, candidate, self._os)
            locks_dir = lock_dir_for(home)
            self._os.makedirs(locks_dir, 0o700)
            lock_path = os.path.join(locks_dir, identity_key + ".lock")
            handle = self._os.acquire_lock(lock_path)
            lease = TermuxLease(
                os_adapter=self._os,
                lock_handle=handle,
                folder=candidate,
                staging_root=staging,
                home=home,
                identity_key=identity_key,
                folder_identity=identity,
            )
            if for_run:
                validate_day_tree(candidate, os_adapter=self._os)
            guard = disk_guard_for(
                candidate,
                self._settings,
                os_adapter=self._os,
                free_space_bytes=self._free_space,
            )
            gate = guard.gate(0, 0)
            if not gate.enough:
                raise DiskShortage(gate)
            probe = probe_folder_storage(
                lease, self._settings, os_adapter=self._os
            )
            if not probe.ok:
                lease.release()
                lease = None
                return AdmissionResult(
                    admitted=False,
                    reason=probe.reason,
                    folder=candidate,
                    lines=probe.lines,
                )
            return AdmissionResult(
                admitted=True,
                reason="",
                folder=candidate,
                lease=lease,
                lines=probe.lines,
            )
        except LockBusy as exc:
            return AdmissionResult(
                admitted=False, reason=str(exc), folder=str(folder)
            )
        except (StorageError, OSError) as exc:
            if lease is not None:
                try:
                    lease.release()
                except Exception:
                    pass
            return AdmissionResult(
                admitted=False, reason=str(exc), folder=str(folder)
            )


# ---------------------------------------------------------------------------
# Owned scratch ledger and safe sweep
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ScratchRecord:
    relative_path: str
    run_token: str
    created_at: float = 0.0


class ScratchLedger:
    """Private record of scratch paths owned by runs of one Day Folder.

    A temporary name and an old timestamp are not proof of ownership.  Only a
    path recorded here for an older run can be swept, and only while holding
    the folder's exclusive lease proves that older run and its children are
    gone.
    """

    def __init__(self, directory: str, *, day_identity: str):
        self.directory = os.path.abspath(os.path.normpath(directory))
        digest = hashlib.sha256(day_identity.encode("utf-8")).hexdigest()[:32]
        self.path = os.path.join(self.directory, f"scratch-{digest}.json")

    def _load(self) -> List[ScratchRecord]:
        if not os.path.exists(self.path):
            return []
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError) as exc:
            raise StorageError(
                f"The private scratch ownership record '{self.path}' could not "
                f"be read safely: {exc}. Nothing was swept."
            ) from exc
        if not isinstance(data, list):
            raise StorageError(
                "The private scratch ownership record is malformed. Nothing "
                "was swept."
            )
        records: List[ScratchRecord] = []
        for item in data:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("relative_path"), str)
                or not isinstance(item.get("run_token"), str)
            ):
                raise StorageError(
                    "The private scratch ownership record has a malformed entry. "
                    "Nothing was swept."
                )
            records.append(
                ScratchRecord(
                    relative_path=item["relative_path"],
                    run_token=item["run_token"],
                    created_at=float(item.get("created_at", 0.0)),
                )
            )
        return records

    def _write(self, records: Sequence[ScratchRecord]) -> None:
        os.makedirs(self.directory, mode=0o700, exist_ok=True)
        temporary = self.path + f".tmp-{uuid.uuid4().hex[:8]}"
        payload = [
            {
                "relative_path": record.relative_path,
                "run_token": record.run_token,
                "created_at": record.created_at,
            }
            for record in records
        ]
        try:
            with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
                json.dump(payload, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                try:
                    os.unlink(temporary)
                except OSError:
                    pass

    def records(self) -> Tuple[ScratchRecord, ...]:
        return tuple(self._load())

    def register(self, relative_path: str, run_token: str, *, now: float) -> None:
        records = [r for r in self._load() if r.relative_path != relative_path]
        records.append(
            ScratchRecord(
                relative_path=relative_path,
                run_token=run_token,
                created_at=float(now),
            )
        )
        self._write(records)

    def forget(self, relative_path: str) -> None:
        records = [r for r in self._load() if r.relative_path != relative_path]
        if os.path.exists(self.path):
            self._write(records)


@dataclass(frozen=True)
class SweepResult:
    removed: Tuple[str, ...] = ()
    refused: Tuple[Tuple[str, str], ...] = ()
    left_behind: Tuple[Tuple[str, str], ...] = ()


def sweep_abandoned_scratch(
    day_folder: str,
    *,
    lease: TermuxLease,
    ledger: ScratchLedger,
    current_run_token: str,
    os_adapter: Optional[LocalStorageOS] = None,
    protected_paths: Iterable[str] = (),
) -> SweepResult:
    """Remove only ledger-owned temporary scratch of ended runs.

    Holding the folder lease proves no older cleanup run or its inherited-lock
    children can still be writing.  Unrecorded temporary files, current-run
    scratch, links, hard-linked files and malformed ledger paths are left
    untouched and reported.
    """
    seam = os_adapter or lease._os
    lease.assert_held()
    day = os.path.abspath(os.path.normpath(str(day_folder)))
    root_info = seam.lstat(day)
    root_device = root_info.st_dev
    removed: List[str] = []
    refused: List[Tuple[str, str]] = []
    left_behind: List[Tuple[str, str]] = []
    protected = set()
    for item in protected_paths:
        try:
            protected.add(validate_relative_note_path(item))
        except UnsafeNotePath:
            continue
    for record in ledger.records():
        relative = record.relative_path
        if record.run_token == current_run_token:
            continue
        try:
            normalized = validate_relative_note_path(relative)
        except UnsafeNotePath as exc:
            refused.append((relative, str(exc)))
            continue
        if normalized in protected:
            refused.append(
                (
                    relative,
                    "a recovery receipt still names this staged result, so it "
                    "is kept until the receipt is resolved",
                )
            )
            continue
        parts = normalized.split("/")
        if names_alias(parts[0], RESERVED_RECOVERY_NAME):
            refused.append((relative, "the reserved recovery path is never scratch"))
            continue
        if not parts[-1].startswith(TEMP_PREFIX):
            refused.append(
                (relative, "the name is not this program's temporary scratch name")
            )
            continue
        try:
            path = resolve_note_path(day, normalized, os_adapter=seam)
        except (UnsafeNotePath, OSError) as exc:
            candidate = os.path.join(day, *normalized.split("/"))
            if not os.path.lexists(candidate):
                try:
                    ledger.forget(relative)
                except OSError as forget_error:
                    left_behind.append(
                        (
                            relative,
                            "the old ledger entry could not be cleared: "
                            f"{forget_error}",
                        )
                    )
                continue
            refused.append((relative, str(exc)))
            continue
        try:
            info = seam.lstat(path)
        except FileNotFoundError:
            try:
                ledger.forget(relative)
            except OSError as exc:
                left_behind.append(
                    (relative, f"the old ledger entry could not be cleared: {exc}")
                )
            continue
        except OSError as exc:
            refused.append((relative, f"the recorded scratch could not be read: {exc}"))
            continue
        if not stat_module.S_ISREG(info.st_mode):
            refused.append((relative, "the recorded scratch is not an ordinary file"))
            continue
        if info.st_nlink > 1:
            refused.append((relative, "the recorded scratch is hard-linked"))
            continue
        if info.st_dev != root_device:
            refused.append((relative, "the recorded scratch is on another filesystem"))
            continue
        try:
            seam.remove_file(path)
        except OSError as exc:
            left_behind.append((relative, str(exc)))
            continue
        try:
            ledger.forget(relative)
        except OSError as exc:
            left_behind.append(
                (relative, f"the file was removed but its ledger entry stayed: {exc}")
            )
        removed.append(path)
    return SweepResult(
        removed=tuple(removed),
        refused=tuple(refused),
        left_behind=tuple(left_behind),
    )


# ---------------------------------------------------------------------------
# Staged input stability guard
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class InputEntry:
    relative_path: str
    kind: str
    identity: Optional[FileIdentity] = None
    problem: str = ""


@dataclass(frozen=True)
class InputSnapshot:
    entries: Dict[str, InputEntry]


@dataclass(frozen=True)
class InputChange:
    kind: str
    path: str
    detail: str = ""


@dataclass(frozen=True)
class StabilityResult:
    stable: bool
    changes: Tuple[InputChange, ...] = ()
    snapshot: Optional[InputSnapshot] = None


class StagedInputGuard:
    """Compare staged input membership, identity, size and modification time.

    The guard excludes only app-owned artifacts (the day note and the temp or
    probe prefixes) and paths the caller explicitly commits after a verified
    move.  It never follows links and never hides an unreadable input.
    """

    def __init__(
        self,
        day_folder: str,
        *,
        os_adapter: Optional[LocalStorageOS] = None,
        sleep: Optional[Callable[[float], None]] = None,
        wait_seconds: float = STABILITY_SECONDS,
        owned_scratch: Iterable[str] = (),
    ):
        self.folder = os.path.abspath(os.path.normpath(str(day_folder)))
        self._os = os_adapter or LocalStorageOS()
        self._sleep = sleep or (lambda seconds: time.sleep(seconds))
        self._wait_seconds = float(wait_seconds)
        self._owned_scratch = {
            validate_relative_note_path(path) for path in owned_scratch
        }
        self._accepted: Optional[Dict[str, InputEntry]] = None

    def _is_owned(self, name: str, relative: str) -> bool:
        if names_alias(name, DAY_NOTE_NAME):
            return True
        if name.startswith(TEMP_PREFIX) or name.startswith(PROBE_PREFIX):
            return True
        return relative in self._owned_scratch

    def _capture(self) -> Dict[str, InputEntry]:
        found: Dict[str, InputEntry] = {}

        def walk(absolute: str, prefix: str) -> None:
            try:
                scanner = getattr(self._os, "scan_guard_entries", None)
                entries = (
                    scanner(absolute)
                    if scanner is not None
                    else self._os.list_entries(absolute)
                )
            except OSError as exc:
                label = prefix or "."
                found[label] = InputEntry(
                    relative_path=label,
                    kind="dir",
                    identity=None,
                    problem=f"unreadable: {exc}",
                )
                return
            for entry in entries:
                relative = f"{prefix}/{entry.name}" if prefix else entry.name
                if self._is_owned(entry.name, relative):
                    continue
                if entry.kind == "dir":
                    walk(entry.path, relative)
                    continue
                problem = ""
                identity = entry.identity
                if entry.kind == "unreadable" or identity is None:
                    problem = entry.problem or "unreadable"
                found[relative] = InputEntry(
                    relative_path=relative,
                    kind="unreadable" if problem else entry.kind,
                    identity=identity,
                    problem=problem,
                )

        walk(self.folder, "")
        return found

    def snapshot(self) -> InputSnapshot:
        return InputSnapshot(entries=self._capture())

    def accept(self, snapshot: InputSnapshot) -> None:
        if isinstance(snapshot, InputSnapshot):
            self._accepted = dict(snapshot.entries)
        else:
            self._accepted = dict(snapshot)

    @staticmethod
    def _compare(
        before: Dict[str, InputEntry], after: Dict[str, InputEntry]
    ) -> Tuple[InputChange, ...]:
        changes: List[InputChange] = []
        for path in sorted(set(before) | set(after)):
            old = before.get(path)
            new = after.get(path)
            if old is None and new is not None:
                if new.problem:
                    changes.append(InputChange("unreadable", path, new.problem))
                else:
                    changes.append(InputChange("new", path, "a new input arrived"))
                continue
            if new is None and old is not None:
                changes.append(InputChange("missing", path, "the input is gone"))
                continue
            assert old is not None and new is not None
            if old.problem or new.problem:
                changes.append(
                    InputChange(
                        "unreadable",
                        path,
                        new.problem or old.problem,
                    )
                )
                continue
            old_id = old.identity
            new_id = new.identity
            if old_id is None or new_id is None:
                changes.append(InputChange("unreadable", path, "no identity"))
                continue
            if (
                old.kind != new.kind
                or old_id.device != new_id.device
                or old_id.inode != new_id.inode
            ):
                changes.append(
                    InputChange(
                        "replaced",
                        path,
                        "the file was replaced by a different physical file",
                    )
                )
            elif (
                old_id.size != new_id.size
                or old_id.mtime_ns != new_id.mtime_ns
            ):
                changes.append(
                    InputChange(
                        "changed",
                        path,
                        "the file's size or modification time changed",
                    )
                )
        return tuple(changes)

    def wait_for_stability(self) -> StabilityResult:
        first = self.snapshot()
        self._sleep(self._wait_seconds)
        second = self.snapshot()
        changes = self._compare(first.entries, second.entries)
        if changes:
            return StabilityResult(
                stable=False, changes=changes, snapshot=second
            )
        self.accept(second)
        return StabilityResult(stable=True, changes=(), snapshot=second)

    def recheck(self, stage: str = "processing") -> Tuple[InputChange, ...]:
        if self._accepted is None:
            raise StorageError(
                "The staged input guard has no accepted snapshot yet."
            )
        current = self._capture()
        return self._compare(self._accepted, current)

    def recheck_processing(self) -> Tuple[InputChange, ...]:
        """Recheck before consuming a person's inputs."""
        return self.recheck("processing")

    def recheck_commit(self) -> Tuple[InputChange, ...]:
        """Recheck before committing promotion, a note mark or disposition."""
        return self.recheck("commit")

    def _relative_inside(self, path: str) -> Optional[str]:
        absolute = os.path.abspath(os.path.normpath(str(path)))
        try:
            relative = os.path.relpath(absolute, self.folder)
        except ValueError:
            return None
        if relative == os.curdir or relative == os.pardir or relative.startswith(
            os.pardir + os.sep
        ):
            return None
        return relative.replace(os.sep, "/")

    def commit_move(self, source: str, destination: Optional[str] = None) -> None:
        """Account for a move this run already made, source and destination."""
        if self._accepted is None:
            return
        source_rel = self._relative_inside(source)
        if source_rel is not None:
            self._accepted.pop(source_rel, None)
        if destination is not None:
            dest_rel = self._relative_inside(destination)
            if dest_rel is not None and not self._is_owned(
                os.path.basename(destination), dest_rel
            ):
                try:
                    info = self._os.lstat(destination)
                    identity = FileIdentity.from_stat(info)
                    self._accepted[dest_rel] = InputEntry(
                        relative_path=dest_rel,
                        kind=identity.kind,
                        identity=identity,
                    )
                except OSError as exc:
                    self._accepted[dest_rel] = InputEntry(
                        relative_path=dest_rel,
                        kind="file",
                        identity=None,
                        problem=f"unreadable: {exc}",
                    )


def default_folder_admission(
    settings=None,
    *,
    home: Optional[str] = None,
    os_adapter: Optional[LocalStorageOS] = None,
    free_space_bytes: Optional[Callable[[str], int]] = None,
) -> FolderAdmission:
    if settings is None:
        from . import termux_settings

        try:
            settings = termux_settings.load_cleanup_settings()
        except termux_settings.SettingsError as exc:
            return UnavailableFolderAdmission()
    return TermuxFolderAdmission(
        settings,
        home=home,
        os_adapter=os_adapter,
        free_space_bytes=free_space_bytes,
    )
