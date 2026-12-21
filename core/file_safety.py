"""Small shared filesystem safety helpers.

One owner for the rules several modules need when checking real files and
paths: reparse/link detection, the content hash loop, exact path keys, stable
physical-file fields, platform-aware child-name comparison and the diagnostic
case-folded-candidate lookup. Nothing here writes or deletes anything.
"""

import ctypes
import hashlib
import os
import stat
from ctypes import wintypes
from typing import Dict, Iterable, List, Tuple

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
