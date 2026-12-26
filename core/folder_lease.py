"""One fail-fast, crash-released Windows lease for a mutating Day Folder run.

Every ordinary manual or automatic Daily Cleanup run and every hardware-only
run shares this lease. It is a machine-wide Windows named mutex in the Global
namespace, keyed by the physical volume serial number and file index read from
the opened Day Folder itself. An alias of the same folder (relative path, letter
case, junction or other directory alias) resolves to the same opened directory
and therefore the same key; a separate Day Folder gets its own key.

The lease keeps no file inside the Day Folder: it is a Windows kernel object
that is shared across local Windows sessions and is released by Windows when
the holding process exits normally or dies abruptly. A losing invocation gets
``FolderLeaseBusy`` ("already running"). A folder whose physical identity cannot
be read, or whose lease cannot be created, fails closed with
``FolderLeaseRefused``. Hardware-only callers may pass ``require_local=True`` to
refuse a shared or network folder where a local Windows lock alone does not
prove exclusion across computers.
"""

from __future__ import annotations

import ctypes
import hashlib
import os
from dataclasses import dataclass
from typing import Optional

ALREADY_RUNNING_MESSAGE = (
    "Daily Cleanup is already running for this Day Folder; nothing was changed."
)

MUTEX_PREFIX = "Global\\TGUI-Cleanup-Folder-Lease-"

_ERROR_ALREADY_EXISTS = 183
_FILE_ATTRIBUTE_DIRECTORY = 0x10
_FILE_READ_ATTRIBUTES = 0x80
_FILE_SHARE_READ_WRITE_DELETE = 0x00000007
_OPEN_EXISTING = 3
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000

_DRIVE_REMOVABLE = 2
_DRIVE_FIXED = 3
_DRIVE_REMOTE = 4
_DRIVE_CDROM = 5
_DRIVE_RAMDISK = 6
_LOCAL_DRIVE_TYPES = (
    _DRIVE_REMOVABLE,
    _DRIVE_FIXED,
    _DRIVE_CDROM,
    _DRIVE_RAMDISK,
)


class FolderLeaseRefused(Exception):
    """The folder lease could not be established safely; fail closed."""


class FolderLeaseBusy(FolderLeaseRefused):
    """Another invocation already owns this physical Day Folder."""


class FolderIdentityError(FolderLeaseRefused):
    """The opened folder's physical identity could not be read."""


@dataclass(frozen=True)
class FolderIdentity:
    """The physical identity of one opened directory."""

    volume_serial: int
    file_index_high: int
    file_index_low: int
    is_remote: bool
    is_local: bool

    @property
    def file_id(self) -> int:
        return (int(self.file_index_high) << 32) | int(self.file_index_low)

    def key(self) -> str:
        return (
            f"{int(self.volume_serial):08x}:"
            f"{int(self.file_index_high):08x}:{int(self.file_index_low):08x}"
        )

    def mutex_name(self) -> str:
        digest = hashlib.sha256(
            ("tgui-daily-cleanup-folder-lease:" + self.key()).encode("ascii")
        ).hexdigest()
        return MUTEX_PREFIX + digest


class _FileTime(ctypes.Structure):
    _fields_ = [
        ("dwLowDateTime", ctypes.c_ulong),
        ("dwHighDateTime", ctypes.c_ulong),
    ]


class _ByHandleFileInformation(ctypes.Structure):
    _fields_ = [
        ("dwFileAttributes", ctypes.c_ulong),
        ("ftCreationTime", _FileTime),
        ("ftLastAccessTime", _FileTime),
        ("ftLastWriteTime", _FileTime),
        ("dwVolumeSerialNumber", ctypes.c_ulong),
        ("nFileSizeHigh", ctypes.c_ulong),
        ("nFileSizeLow", ctypes.c_ulong),
        ("nNumberOfLinks", ctypes.c_ulong),
        ("nFileIndexHigh", ctypes.c_ulong),
        ("nFileIndexLow", ctypes.c_ulong),
    ]


def _kernel32():
    if os.name != "nt":
        raise FolderLeaseRefused(
            "The Day Folder lease requires Windows; this folder cannot be locked safely."
        )
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    if not getattr(kernel32, "_tgui_folder_lease_ready", False):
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

        get_info = kernel32.GetFileInformationByHandle
        get_info.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(_ByHandleFileInformation),
        ]
        get_info.restype = wintypes.BOOL

        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL

        get_drive_type = kernel32.GetDriveTypeW
        get_drive_type.argtypes = [wintypes.LPCWSTR]
        get_drive_type.restype = wintypes.UINT

        create_mutex = kernel32.CreateMutexW
        create_mutex.argtypes = [
            wintypes.LPVOID,
            wintypes.BOOL,
            wintypes.LPCWSTR,
        ]
        create_mutex.restype = wintypes.HANDLE

        kernel32._tgui_folder_lease_ready = True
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


def _normalized_path(path: str) -> str:
    absolute = os.path.abspath(str(path))
    if absolute.startswith("\\\\?\\UNC\\"):
        return "\\\\" + absolute[8:]
    if absolute.startswith("\\\\?\\"):
        return absolute[4:]
    return absolute


def _is_unc_path(normalized: str) -> bool:
    return normalized.startswith("\\\\")


def _classify_location(normalized: str) -> tuple:
    """Return ``(is_remote, is_local)`` for an already opened directory path."""
    if _is_unc_path(normalized):
        return True, False
    drive, _rest = os.path.splitdrive(normalized)
    if not drive:
        return False, False
    root = drive + "\\"
    drive_type = int(_kernel32().GetDriveTypeW(root))
    is_remote = drive_type == _DRIVE_REMOTE
    is_local = (not is_remote) and drive_type in _LOCAL_DRIVE_TYPES
    return is_remote, is_local


def folder_identity(path: str) -> FolderIdentity:
    """Return the physical identity of the directory *path* by opening it.

    Opening the directory itself (following aliases) with ``CreateFileW`` and
    reading ``GetFileInformationByHandle`` gives the volume serial number and
    file index that every alias of this physical directory shares. A missing
    path, a regular file, or an identity read that fails is refused.
    """
    try:
        path_text = os.fspath(path)
    except TypeError:
        path_text = ""
    if not path_text or not isinstance(path_text, str):
        raise FolderIdentityError("No Day Folder path was given for the lease.")
    absolute = os.path.abspath(path_text)
    kernel32 = _kernel32()
    ctypes.set_last_error(0)
    handle = kernel32.CreateFileW(
        absolute,
        _FILE_READ_ATTRIBUTES,
        _FILE_SHARE_READ_WRITE_DELETE,
        None,
        _OPEN_EXISTING,
        _FILE_FLAG_BACKUP_SEMANTICS,
        None,
    )
    if not _handle_is_valid(handle):
        error = ctypes.get_last_error()
        raise FolderIdentityError(
            f"The Day Folder '{path}' could not be opened for a physical "
            f"identity check: {ctypes.FormatError(error)}"
        )
    try:
        info = _ByHandleFileInformation()
        if not kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
            error = ctypes.get_last_error()
            raise FolderIdentityError(
                f"The Day Folder '{path}' physical identity could not be read: "
                f"{ctypes.FormatError(error)}"
            )
        if not (int(info.dwFileAttributes) & _FILE_ATTRIBUTE_DIRECTORY):
            raise FolderIdentityError(
                f"'{path}' is not a folder, so it cannot own a Day Folder lease."
            )
        volume_serial = int(info.dwVolumeSerialNumber)
        file_index_high = int(info.nFileIndexHigh)
        file_index_low = int(info.nFileIndexLow)
    finally:
        _close_handle(handle)
    normalized = _normalized_path(path)
    is_remote, is_local = _classify_location(normalized)
    return FolderIdentity(
        volume_serial=volume_serial,
        file_index_high=file_index_high,
        file_index_low=file_index_low,
        is_remote=is_remote,
        is_local=is_local,
    )


def _create_lease_mutex(mutex_name: str):
    """Create the named lease mutex.

    Returns the held handle when this process created it; returns ``None`` when
    the mutex already exists (another invocation owns it). Any inability to
    create it raises ``FolderLeaseRefused`` so the caller fails closed.
    """
    kernel32 = _kernel32()
    ctypes.set_last_error(0)
    handle = kernel32.CreateMutexW(None, False, mutex_name)
    error = ctypes.get_last_error()
    if not _handle_is_valid(handle):
        raise FolderLeaseRefused(
            "The Windows folder lease could not be established: "
            f"{ctypes.FormatError(error)}"
        )
    if error == _ERROR_ALREADY_EXISTS:
        _close_handle(handle)
        return None
    return handle


class FolderLease:
    """One held physical Day Folder lease, released explicitly or on exit."""

    def __init__(
        self,
        *,
        path: str,
        identity: FolderIdentity,
        handle,
        mutex_name: str,
    ) -> None:
        self.path = path
        self.identity = identity
        self._handle = handle
        self._mutex_name = mutex_name
        self._released = False

    @property
    def held(self) -> bool:
        return not self._released

    def release(self) -> None:
        """Release the lease; calling it more than once is harmless."""
        if self._released:
            return
        self._released = True
        handle = self._handle
        self._handle = None
        if handle is not None:
            _close_handle(handle)

    def __enter__(self) -> "FolderLease":
        return self

    def __exit__(self, _exc_type, _exc, _traceback) -> bool:
        self.release()
        return False

    def __del__(self):
        try:
            self.release()
        except Exception:
            pass


def acquire_folder_lease(
    path: str, *, require_local: bool = False
) -> FolderLease:
    """Take the fail-fast lease for the physical Day Folder at *path*.

    Raises ``FolderLeaseBusy`` ("already running") when another invocation owns
    the folder, and ``FolderLeaseRefused`` when the folder identity or the
    Windows exclusion cannot be established, or when *require_local* is true and
    the folder is on a shared or network location.
    """
    identity = folder_identity(path)
    if require_local and not (identity.is_local and not identity.is_remote):
        where = "on a shared or network location" if identity.is_remote else (
            "whose location could not be proved local"
        )
        raise FolderLeaseRefused(
            f"The Day Folder '{path}' is {where}; a hardware-only run needs a "
            "locally attached Day Folder whose exclusion can be proved across "
            "writers."
        )
    mutex_name = identity.mutex_name()
    handle = _create_lease_mutex(mutex_name)
    if handle is None:
        raise FolderLeaseBusy(ALREADY_RUNNING_MESSAGE)
    try:
        # Revalidate after taking the lease so a folder replaced between the
        # identity read and the lock does not authorize work on another folder.
        current = folder_identity(path)
    except Exception:
        _close_handle(handle)
        raise
    if current.key() != identity.key():
        _close_handle(handle)
        raise FolderLeaseRefused(
            f"The Day Folder '{path}' changed while its lease was being taken; "
            "nothing was changed."
        )
    return FolderLease(
        path=os.path.abspath(path),
        identity=identity,
        handle=handle,
        mutex_name=mutex_name,
    )
