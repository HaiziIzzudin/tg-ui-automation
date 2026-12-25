"""Small shared filesystem safety helpers.

One owner for the rules several modules need when checking real files and
paths: reparse/link detection, the content hash loop, exact path keys, stable
physical-file fields, platform-aware child-name comparison and the diagnostic
case-folded-candidate lookup. Nothing here writes or deletes anything.
"""

import hashlib
import os
import stat
from typing import Dict, Iterable, List, Optional, Tuple

IDENTITY_KEYS = ("device", "inode", "size", "mtime_ns")

_FILE_ATTRIBUTE_REPARSE_POINT = getattr(
    stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400
)


def is_reparse_point(info) -> bool:
    """Return True for a symbolic link, junction or other redirected entry."""
    if stat.S_ISLNK(info.st_mode):
        return True
    attributes = int(getattr(info, "st_file_attributes", 0) or 0)
    flag = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
    return bool(attributes & flag)


def sha256_file(path: str) -> str:
    """Return the SHA-256 digest of every byte in *path*."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def file_content_identity(path: str) -> Optional[Dict[str, object]]:
    """Return stable physical fields and a full content hash for *path*."""
    try:
        before = os.lstat(path)
    except OSError:
        return None
    if (
        stat.S_ISLNK(before.st_mode)
        or not stat.S_ISREG(before.st_mode)
        or is_reparse_point(before)
    ):
        return None
    fields = stat_fields(before)
    try:
        digest = sha256_file(path)
        after = os.lstat(path)
    except OSError:
        return None
    if (
        stat.S_ISLNK(after.st_mode)
        or not stat.S_ISREG(after.st_mode)
        or stat_fields(after) != fields
    ):
        return None
    result: Dict[str, object] = dict(fields)
    result["sha256"] = digest
    return result


def exact_path_key(path: str) -> str:
    """Return an absolute path with forward slashes, keeping exact letter case."""
    return os.path.abspath(path).replace("\\", "/")


def stat_fields(info) -> Dict[str, int]:
    """Return the four stable physical fields stored for a file or folder."""
    return {
        "device": int(info.st_dev),
        "inode": int(info.st_ino),
        "size": int(info.st_size),
        "mtime_ns": int(info.st_mtime_ns),
    }


def identity_matches(recorded, current, *, check_hash: bool = True) -> bool:
    """Return True when *recorded* and *current* physical fields agree.

    With *check_hash* true, both sides must also carry a non-empty string
    ``sha256`` that agrees.
    """
    if not isinstance(recorded, dict) or not isinstance(current, dict):
        return False
    for key in IDENTITY_KEYS:
        if key not in recorded or key not in current:
            return False
        try:
            if int(recorded[key]) != int(current[key]):
                return False
        except (TypeError, ValueError):
            return False
    if not check_hash:
        return True
    recorded_hash = recorded.get("sha256")
    current_hash = current.get("sha256")
    return (
        isinstance(recorded_hash, str)
        and bool(recorded_hash)
        and isinstance(current_hash, str)
        and recorded_hash == current_hash
    )


def names_alias(first: str, second: str) -> bool:
    """Return True when this platform treats two child names as one entry.

    A generic case fold is not proof: on Windows ``Straße`` and ``Strasse``
    are distinct child names even though ``"Straße".casefold()`` equals
    ``"strasse"``. The platform's own ordinal case-insensitive comparison is
    used on Windows instead. On other systems child names are exact-case.
    """
    if first == second:
        return True
    if os.name != "nt":
        return False
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    compare = kernel32.CompareStringOrdinal
    compare.argtypes = [
        wintypes.LPCWSTR,
        ctypes.c_int,
        wintypes.LPCWSTR,
        ctypes.c_int,
        wintypes.BOOL,
    ]
    compare.restype = ctypes.c_int
    ctypes.set_last_error(0)
    result = compare(first, -1, second, -1, True)
    if result == 0:
        error = ctypes.get_last_error()
        raise OSError(
            error,
            "could not compare destination names: " + ctypes.FormatError(error),
        )
    return result == 2  # CSTR_EQUAL


def matching_names(names: Iterable[str], name: str) -> Tuple[str, ...]:
    """Every existing name this platform would treat as equal to *name*."""
    return tuple(item for item in names if names_alias(item, name))


def directory_is_case_sensitive(path: str) -> bool:
    """Return True when *path* is a Windows folder that keeps letter case apart.

    Ordinary Windows folders treat ``Alice`` and ``alice`` as one destination
    slot. A folder explicitly marked case-sensitive keeps them apart. Other
    platforms always compare names exactly, so they report True. When the
    question cannot be answered, the safer ordinary-Windows answer (False) is
    returned so two planned names that might share a slot are still held.
    """
    if os.name != "nt":
        return True
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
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
        invalid_handle = wintypes.HANDLE(-1).value
        handle = create_file(
            os.path.abspath(path),
            0x00000080,  # FILE_READ_ATTRIBUTES
            0x00000007,  # FILE_SHARE_READ | WRITE | DELETE
            None,
            3,  # OPEN_EXISTING
            0x02000000,  # FILE_FLAG_BACKUP_SEMANTICS (open a directory)
            None,
        )
        if handle in (None, invalid_handle):
            return False
        try:
            get_info = kernel32.GetFileInformationByHandleEx
            get_info.argtypes = [
                wintypes.HANDLE,
                ctypes.c_int,
                wintypes.LPVOID,
                wintypes.DWORD,
            ]
            get_info.restype = wintypes.BOOL
            flags = wintypes.ULONG(0)
            ok = get_info(handle, 23, ctypes.byref(flags), ctypes.sizeof(flags))
            if not ok:
                return False
            return bool(flags.value & 1)
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return False


def folded_name_candidates(
    names: Iterable[str], expected: str
) -> List[str]:
    """Return names that differ from *expected* only by generic letter case.

    Diagnostic only: this can explain that a stored name is a case-only
    external rename, but it never proves aliasing, ownership or permission.
    """
    expected_folded = expected.casefold()
    return [
        name
        for name in names
        if name != expected and name.casefold() == expected_folded
    ]
