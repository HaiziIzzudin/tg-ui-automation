"""Shared, kernel-backed recording exclusion for Windows writers and cleanup.

A durable Recording Claim and a first-Clip filename reservation say who owns a
slot.  They do not say that a recorder is writing now.  This module owns the
separate question: is a recorder starting, still writing, or could it still
write the folders a cleanup is about to change?

The protocol uses stationary lock entries in one machine-wide local control
store outside the recording/recycle tree.  An entry is keyed by the opened
directory's verified local volume and file identity.  A shared hold keeps the
Day Folder day-level key; exclusive holds cover one exact written Cleanup
Group name and each affected physical folder.  A short topology hold covers
directory-entry creation or removal inside the Day Folder.

On Windows the holds are ordinary file handles opened with Windows sharing:
shared holders coexist, an exclusive opener conflicts with every holder.  The
actual recording child inherits the exclusive handles at creation and keeps
them until it exits, so a parent crash cannot release protection while its
writer still lives.  Windows closes the kernel handles on process exit or
reboot; no clock field or stale JSON file is used as a lock.

It also opens retained write-denying handles on the existing input files a
protected finish relies on.  Those handles allow reads, renames and deletes so
the authorized move/recycle still works, while any open writer or new writer
is refused.
"""

from __future__ import annotations

import contextlib
import ctypes
import hashlib
import os
from dataclasses import dataclass
from typing import Iterable, List, Mapping, Optional, Sequence, Tuple

from . import day_folders
from .folder_lease import (
    FolderIdentity,
    FolderIdentityError,
    folder_identity,
)

PROTOCOL_VERSION = "v1"
CONTROL_STORE_ENV = "TGUI_RECORDING_EXCLUSION_ROOT"

_KIND_DAY = "day"
_KIND_GROUP = "group"
_KIND_FOLDER = "folder"
_KIND_TOPOLOGY = "topology"

_SHARED = "shared"
_EXCLUSIVE = "exclusive"

_GENERIC_READ = 0x80000000
_GENERIC_READ_WRITE = 0xC0000000
_FILE_READ_ATTRIBUTES = 0x00000080
_FILE_SHARE_READ = 0x00000001
_FILE_SHARE_WRITE = 0x00000002
_FILE_SHARE_DELETE = 0x00000004
_FILE_SHARE_RWD = (
    _FILE_SHARE_READ | _FILE_SHARE_WRITE | _FILE_SHARE_DELETE
)
_FILE_SHARE_READ_DELETE = _FILE_SHARE_READ | _FILE_SHARE_DELETE
_OPEN_ALWAYS = 4
_OPEN_EXISTING = 3
_FILE_ATTRIBUTE_NORMAL = 0x00000080
_HANDLE_FLAG_INHERIT = 0x00000001
_ERROR_FILE_NOT_FOUND = 2
_ERROR_ACCESS_DENIED = 5
_ERROR_SHARING_VIOLATION = 32
_ERROR_LOCK_VIOLATION = 33


class RecordingExclusionUnavailable(Exception):
    """Safe recording exclusion could not be established; hold, never unlock."""


class RecordingExclusionBusy(RecordingExclusionUnavailable):
    """A conflicting recorder or protected cleanup currently owns this scope."""


class RecordingInputBusy(RecordingExclusionUnavailable):
    """A relied-on input is already open for writing or cannot be protected."""


# ---------------------------------------------------------------------------
# Windows handle primitives
# ---------------------------------------------------------------------------


def _kernel32():
    if os.name != "nt":
        raise RecordingExclusionUnavailable(
            "recording exclusion requires Windows handles"
        )
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    if not getattr(kernel32, "_tgui_recording_exclusion_ready", False):
        create_file = kernel32.CreateFileW
        create_file.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        create_file.restype = wintypes.HANDLE

        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL

        set_handle_information = kernel32.SetHandleInformation
        set_handle_information.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.DWORD,
        ]
        set_handle_information.restype = wintypes.BOOL

        kernel32._tgui_recording_exclusion_ready = True
    return kernel32


def _invalid_handle_value() -> int:
    from ctypes import wintypes

    return int(wintypes.HANDLE(-1).value)


def _handle_is_valid(handle) -> bool:
    if handle is None:
        return False
    value = int(handle) if not isinstance(handle, int) else handle
    return value not in (0, _invalid_handle_value())


def _close_handle(handle) -> None:
    try:
        _kernel32().CloseHandle(handle)
    except Exception:
        pass


def _ensure_directory(path: str) -> None:
    absolute = os.path.abspath(path)
    if os.path.isdir(absolute):
        return
    if os.path.exists(absolute):
        raise OSError(f"'{absolute}' is not a folder")
    parent = os.path.dirname(absolute)
    if parent and parent != absolute:
        _ensure_directory(parent)
    try:
        os.mkdir(absolute)
    except FileExistsError:
        if not os.path.isdir(absolute):
            raise


def control_store_dir() -> str:
    """Return the one machine-wide local control store, creating it if needed."""
    configured = os.environ.get(CONTROL_STORE_ENV, "").strip()
    if configured:
        root = os.path.abspath(configured)
    else:
        program_data = os.environ.get("ProgramData", "").strip()
        if not program_data:
            raise RecordingExclusionUnavailable(
                "the machine-wide recording control store could not be located"
            )
        root = os.path.join(
            os.path.abspath(program_data),
            "TelegramAutomator",
            "RecordingExclusion",
        )
    try:
        _ensure_directory(root)
        identity = folder_identity(root)
    except (OSError, FolderIdentityError) as error:
        raise RecordingExclusionUnavailable(
            f"the recording control store '{root}' is not usable: {error}"
        ) from error
    if not identity.is_local or identity.is_remote:
        raise RecordingExclusionUnavailable(
            f"the recording control store '{root}' is not on a local fixed "
            "location, so machine-wide writer exclusion cannot be proved"
        )
    return root


def _lock_key(kind: str, *parts: str) -> str:
    return ":".join(("tgui-recording-exclusion", PROTOCOL_VERSION, kind) + tuple(parts))


def _day_key(identity: FolderIdentity) -> str:
    return _lock_key(_KIND_DAY, identity.key())


def _group_key(day_identity: FolderIdentity, exact_group_name: str) -> str:
    # The exact written Clean Name is preserved, never folded or replaced by a
    # username.  Two case variants are two groups.
    return _lock_key(_KIND_GROUP, day_identity.key(), exact_group_name)


def _folder_key(identity: FolderIdentity) -> str:
    return _lock_key(_KIND_FOLDER, identity.key())


def _topology_key(day_identity: FolderIdentity) -> str:
    return _lock_key(_KIND_TOPOLOGY, day_identity.key())


def _lock_path(key: str) -> str:
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return os.path.join(control_store_dir(), digest + ".lock")


def _windows_error_words(error: int) -> str:
    try:
        return ctypes.FormatError(error)
    except Exception:
        return f"error {error}"


class HeldRecordingLock:
    """One held stationary lock entry, released by close or process exit."""

    def __init__(self, key: str, path: str, mode: str, handle=None, fd=None):
        self.key = key
        self.path = path
        self.mode = mode
        self._handle = handle
        self._fd = fd
        self._released = False

    @property
    def held(self) -> bool:
        return not self._released

    def set_inheritable(self, inheritable: bool) -> None:
        if self._released:
            raise RecordingExclusionUnavailable(
                "a recording exclusion hold is no longer open"
            )
        if os.name == "nt":
            if self._handle is None:
                return
            flags = _HANDLE_FLAG_INHERIT if inheritable else 0
            if not _kernel32().SetHandleInformation(
                self._handle, _HANDLE_FLAG_INHERIT, flags
            ):
                error = ctypes.get_last_error()
                raise RecordingExclusionUnavailable(
                    "a recording exclusion handle could not be marked for the "
                    f"recording child: {_windows_error_words(error)}"
                )
        elif self._fd is not None:
            try:
                os.set_inheritable(self._fd, bool(inheritable))
            except OSError as error:
                raise RecordingExclusionUnavailable(
                    f"a recording exclusion handle could not be marked: {error}"
                ) from error

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        if os.name == "nt":
            handle = self._handle
            self._handle = None
            if handle is not None:
                _close_handle(handle)
        else:
            fd = self._fd
            self._fd = None
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def __del__(self):
        try:
            self.release()
        except Exception:
            pass


class HeldInputHandle:
    """A retained write-denying handle on one relied-on existing input."""

    def __init__(self, path: str, handle=None, fd=None):
        self.path = path
        self._handle = handle
        self._fd = fd
        self._released = False

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        if os.name == "nt":
            handle = self._handle
            self._handle = None
            if handle is not None:
                _close_handle(handle)
        else:
            fd = self._fd
            self._fd = None
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def __del__(self):
        try:
            self.release()
        except Exception:
            pass


def _open_lock(key: str, mode: str) -> HeldRecordingLock:
    path = _lock_path(key)
    if os.name == "nt":
        desired = _GENERIC_READ_WRITE
        share = _FILE_SHARE_RWD if mode == _SHARED else 0
        kernel32 = _kernel32()
        ctypes.set_last_error(0)
        handle = kernel32.CreateFileW(
            path,
            desired,
            share,
            None,
            _OPEN_ALWAYS,
            _FILE_ATTRIBUTE_NORMAL,
            None,
        )
        if not _handle_is_valid(handle):
            error = ctypes.get_last_error()
            if error in (_ERROR_SHARING_VIOLATION, _ERROR_LOCK_VIOLATION):
                raise RecordingExclusionBusy(
                    "a recorder is starting or still writing a protected folder"
                )
            raise RecordingExclusionUnavailable(
                "a recording exclusion lock could not be opened: "
                f"{_windows_error_words(error)}"
            )
        return HeldRecordingLock(key, path, mode, handle=handle)

    try:
        import fcntl

        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            operation = fcntl.LOCK_SH if mode == _SHARED else fcntl.LOCK_EX
            fcntl.flock(fd, operation | fcntl.LOCK_NB)
        except OSError as error:
            os.close(fd)
            if error.errno in (11, 13, 35, 36):
                raise RecordingExclusionBusy(
                    "a recorder is starting or still writing a protected folder"
                ) from error
            raise
    except RecordingExclusionBusy:
        raise
    except OSError as error:
        raise RecordingExclusionUnavailable(
            f"a recording exclusion lock could not be opened: {error}"
        ) from error
    return HeldRecordingLock(key, path, mode, fd=fd)


def _acquire_lock_set(specs: Sequence[Tuple[str, str]]) -> List[HeldRecordingLock]:
    """Acquire every lock or release the partial set and raise."""
    held: List[HeldRecordingLock] = []
    try:
        for key, mode in specs:
            held.append(_open_lock(key, mode))
    except BaseException:
        for lock in reversed(held):
            lock.release()
        raise
    return held


def _open_input_protection(path: str) -> Optional[HeldInputHandle]:
    absolute = os.path.abspath(path)
    if not os.path.isfile(absolute):
        return None
    if os.name == "nt":
        kernel32 = _kernel32()
        ctypes.set_last_error(0)
        handle = kernel32.CreateFileW(
            absolute,
            _GENERIC_READ,
            _FILE_SHARE_READ_DELETE,
            None,
            _OPEN_EXISTING,
            _FILE_ATTRIBUTE_NORMAL,
            None,
        )
        if not _handle_is_valid(handle):
            error = ctypes.get_last_error()
            if error == _ERROR_FILE_NOT_FOUND:
                return None
            if error in (_ERROR_SHARING_VIOLATION, _ERROR_LOCK_VIOLATION):
                raise RecordingInputBusy(
                    "an input Clip is still open for writing or cannot be "
                    "protected against a writer"
                )
            raise RecordingExclusionUnavailable(
                "an input Clip could not be protected against a writer: "
                f"{_windows_error_words(error)}"
            )
        return HeldInputHandle(absolute, handle=handle)
    try:
        fd = os.open(absolute, os.O_RDONLY)
        try:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError as error:
            os.close(fd)
            raise RecordingInputBusy(
                "an input Clip is still open for writing or cannot be "
                "protected against a writer"
            ) from error
    except RecordingInputBusy:
        raise
    except OSError as error:
        if getattr(error, "errno", None) == 2:
            return None
        raise RecordingExclusionUnavailable(
            f"an input Clip could not be protected against a writer: {error}"
        ) from error
    return HeldInputHandle(absolute, fd=fd)


def _require_local_identity(path: str, what: str = "folder") -> FolderIdentity:
    try:
        identity = folder_identity(path)
    except FolderIdentityError as error:
        raise RecordingExclusionUnavailable(
            f"the {what} '{path}' physical identity could not be verified: {error}"
        ) from error
    if not identity.is_local or identity.is_remote:
        raise RecordingExclusionUnavailable(
            f"the {what} '{path}' is not on a verified local location"
        )
    return identity


def _verify_identity(path: str, expected: FolderIdentity, what: str = "folder") -> None:
    current = _require_local_identity(path, what)
    if current.key() != expected.key():
        raise RecordingExclusionBusy(
            f"the {what} '{path}' changed while its protection was being taken"
        )


# ---------------------------------------------------------------------------
# Scopes
# ---------------------------------------------------------------------------


class RecordingExclusionScope:
    """One acquired set of locks and retained input protection handles."""

    def __init__(
        self,
        locks: Sequence[HeldRecordingLock],
        input_handles: Sequence[HeldInputHandle] = (),
        verified: Sequence[Tuple[str, FolderIdentity, str]] = (),
        day_identity: Optional[FolderIdentity] = None,
    ):
        self._locks = list(locks)
        self._input_handles = list(input_handles)
        self._verified = list(verified)
        self._day_identity = day_identity
        self._released = False

    @contextlib.contextmanager
    def topology(self):
        """Hold the short Day Folder directory-entry lock for one change."""
        if self._released:
            raise RecordingExclusionUnavailable(
                "the recording exclusion scope was already released"
            )
        if self._day_identity is None:
            raise RecordingExclusionUnavailable(
                "the Day Folder identity for the topology hold is unavailable"
            )
        lock = _open_lock(_topology_key(self._day_identity), _EXCLUSIVE)
        try:
            yield lock
        finally:
            lock.release()

    @property
    def released(self) -> bool:
        return self._released

    @property
    def lock_keys(self) -> Tuple[str, ...]:
        return tuple(lock.key for lock in self._locks)

    @property
    def input_paths(self) -> Tuple[str, ...]:
        return tuple(handle.path for handle in self._input_handles)

    def add_lock(self, lock: HeldRecordingLock) -> None:
        if self._released:
            lock.release()
            raise RecordingExclusionUnavailable(
                "the recording exclusion scope was already released"
            )
        self._locks.append(lock)

    def add_input_handle(self, handle: HeldInputHandle) -> None:
        if self._released:
            handle.release()
            raise RecordingExclusionUnavailable(
                "the recording exclusion scope was already released"
            )
        self._input_handles.append(handle)

    def verify(self) -> str:
        """Return why the held scope is no longer valid, else empty string."""
        if self._released:
            return "recording safety could not be verified because its guard was released"
        for lock in self._locks:
            if not lock.held:
                return "recording safety could not be verified because a lock closed"
        for path, expected, what in self._verified:
            try:
                _verify_identity(path, expected, what)
            except RecordingExclusionUnavailable as error:
                return str(error)
        return ""

    @contextlib.contextmanager
    def child_spawn_options(self):
        """Yield the Popen options that hand only these holds to the writer child."""
        if self._released:
            raise RecordingExclusionUnavailable(
                "the recording exclusion scope was already released"
            )
        if os.name == "nt":
            changed: List[HeldRecordingLock] = []
            try:
                for lock in self._locks:
                    lock.set_inheritable(True)
                    changed.append(lock)
                yield {"close_fds": False}
            finally:
                for lock in changed:
                    try:
                        lock.set_inheritable(False)
                    except Exception:
                        pass
        else:
            yield {
                "close_fds": True,
                "pass_fds": tuple(
                    lock._fd for lock in self._locks if lock._fd is not None
                ),
            }

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        for handle in self._input_handles:
            handle.release()
        self._input_handles = []
        for lock in reversed(self._locks):
            lock.release()
        self._locks = []

    def __enter__(self) -> "RecordingExclusionScope":
        return self

    def __exit__(self, _exc_type, _exc, _traceback) -> bool:
        self.release()
        return False

    def __del__(self):
        try:
            self.release()
        except Exception:
            pass


def acquire_writer_scope(
    save_folder: str,
    folder_prefix: str,
    recording_day,
    group_name: str = "",
    *,
    create_day_folder: bool = True,
) -> "WriterAdmission":
    """Acquire the shared day hold and, for named writers, exact group hold."""
    day_folder = day_folders.day_folder_path(
        save_folder, folder_prefix, recording_day
    )
    if create_day_folder:
        try:
            _ensure_directory(day_folder)
        except OSError as error:
            raise RecordingExclusionUnavailable(
                f"the Day Folder '{day_folder}' could not be created: {error}"
            ) from error
    day_identity = _require_local_identity(day_folder, "Day Folder")
    specs: List[Tuple[str, str]] = [(_day_key(day_identity), _SHARED)]
    if group_name:
        specs.append((_group_key(day_identity, group_name), _EXCLUSIVE))
    locks = _acquire_lock_set(specs)
    scope = RecordingExclusionScope(
        locks,
        verified=[(day_folder, day_identity, "Day Folder")],
        day_identity=day_identity,
    )
    try:
        _verify_identity(day_folder, day_identity, "Day Folder")
    except BaseException:
        scope.release()
        raise
    return WriterAdmission(
        scope=scope,
        recording_day=recording_day,
        day_folder=day_folder,
        day_identity=day_identity,
        group_name=group_name,
    )


@dataclass
class WriterAdmission:
    """The recorder's held day/group/folder scope and exact target facts."""

    scope: RecordingExclusionScope
    recording_day: object
    day_folder: str
    day_identity: FolderIdentity
    group_name: str
    folder_identities: dict = None

    def __post_init__(self):
        if self.folder_identities is None:
            self.folder_identities = {}

    @property
    def released(self) -> bool:
        return self.scope.released

    def matches(self, recording_day, group_name: str) -> bool:
        return (
            not self.released
            and self.recording_day == recording_day
            and (self.group_name or "") == (group_name or "")
        )

    def add_folder(self, folder_path: str) -> FolderIdentity:
        """Lock one existing physical folder by verified identity."""
        absolute = os.path.abspath(folder_path)
        existing = self.folder_identities.get(absolute)
        if existing is not None:
            _verify_identity(absolute, existing, "target folder")
            return existing
        identity = _require_local_identity(absolute, "target folder")
        key = _folder_key(identity)
        lock = _open_lock(key, _EXCLUSIVE)
        try:
            _verify_identity(absolute, identity, "target folder")
            self.scope.add_lock(lock)
        except BaseException:
            lock.release()
            raise
        self.folder_identities[absolute] = identity
        self.scope._verified.append((absolute, identity, "target folder"))
        return identity

    @contextlib.contextmanager
    def topology(self):
        """Hold the short Day Folder directory-entry lock for one change."""
        lock = _open_lock(_topology_key(self.day_identity), _EXCLUSIVE)
        try:
            yield lock
        finally:
            lock.release()

    def verify(self) -> str:
        return self.scope.verify()

    @contextlib.contextmanager
    def child_spawn_options(self):
        with self.scope.child_spawn_options() as options:
            yield options

    def release(self) -> None:
        self.scope.release()


def acquire_finish_scope(
    day_folder: str,
    group_name: str,
    bindings: Sequence[object],
    *,
    extra_folders: Sequence[str] = (),
    include_person_folder: bool = True,
    expected_folders: Optional[Mapping[str, str]] = None,
) -> RecordingExclusionScope:
    """Acquire the full ordered protection set for one authoritative finish.

    *bindings* are promotion OriginalBinding-like objects with a
    ``relative_path``.  Every real source parent they live in is included, even
    a noncanonical folder.  Input write-denying handles cover every existing
    frozen input.  Any conflict releases the whole partial acquisition.
    *expected_folders* maps an opened absolute folder path to its recorded
    physical identity key; a changed folder is held rather than locked.
    """
    absolute_day = os.path.abspath(day_folder)
    day_identity = _require_local_identity(absolute_day, "Day Folder")
    if not isinstance(group_name, str) or not group_name:
        raise RecordingExclusionUnavailable(
            "the exact Cleanup Group name is missing, so recording exclusion "
            "cannot be scoped safely"
        )

    folder_paths: List[str] = []
    seen_paths = set()

    def add_folder_path(path: str) -> None:
        if not path:
            return
        absolute = os.path.abspath(path)
        key = os.path.normcase(absolute)
        if key in seen_paths:
            return
        seen_paths.add(key)
        folder_paths.append(absolute)

    if include_person_folder:
        add_folder_path(os.path.join(absolute_day, group_name))
    for folder in extra_folders or ():
        add_folder_path(str(folder))
    input_paths: List[str] = []
    seen_inputs = set()
    for binding in bindings or ():
        relative = getattr(binding, "relative_path", "")
        if not relative:
            continue
        path = os.path.abspath(
            os.path.join(absolute_day, *str(relative).replace("\\", "/").split("/"))
        )
        add_folder_path(os.path.dirname(path))
        input_key = os.path.normcase(path)
        if input_key not in seen_inputs:
            seen_inputs.add(input_key)
            input_paths.append(path)

    expected = {
        os.path.normcase(os.path.abspath(path)): str(key)
        for path, key in (expected_folders or {}).items()
        if path and key
    }
    folder_identities: List[Tuple[str, FolderIdentity]] = []
    for path in folder_paths:
        if not os.path.isdir(path):
            continue
        identity = _require_local_identity(path, "source folder")
        expected_key = expected.get(os.path.normcase(os.path.abspath(path)))
        if expected_key is not None and identity.key() != expected_key:
            raise RecordingExclusionBusy(
                f"the folder '{path}' changed physical identity since its "
                "promotion scope was recorded"
            )
        folder_identities.append((path, identity))

    unique_folder_keys = sorted(
        {identity.key() for _path, identity in folder_identities}
    )
    specs: List[Tuple[str, str]] = [(_day_key(day_identity), _SHARED)]
    specs.append((_group_key(day_identity, group_name), _EXCLUSIVE))
    for folder_key in unique_folder_keys:
        specs.append((_lock_key(_KIND_FOLDER, folder_key), _EXCLUSIVE))

    locks = _acquire_lock_set(specs)
    scope = RecordingExclusionScope(locks, day_identity=day_identity)
    try:
        _verify_identity(absolute_day, day_identity, "Day Folder")
        for path, identity in folder_identities:
            _verify_identity(path, identity, "source folder")
        scope._verified.append((absolute_day, day_identity, "Day Folder"))
        for path, identity in folder_identities:
            scope._verified.append((path, identity, "source folder"))
        for path in sorted(input_paths, key=lambda item: item.casefold()):
            handle = _open_input_protection(path)
            if handle is not None:
                scope.add_input_handle(handle)
    except BaseException:
        scope.release()
        raise
    return scope
