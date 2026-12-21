"""Shared read-only filesystem rules for the legacy sorter.

One owner for path text checks, path spelling, entry kind, reparse detection,
observations and case-insensitive name matching. Nothing here writes to disk
or opens media.
"""

import os
import stat
from typing import Callable, Iterable, Tuple

from core.legacy_plan import DirectoryObservation, FileObservation

LINK = "link"
DIRECTORY = "directory"
REGULAR = "regular"
OTHER = "other"

_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_FORBIDDEN_PATH_CHARS = set('<>"|?*')


class InvalidInputError(Exception):
    """The supplied path or argument cannot be accepted as input."""


def is_reparse(st: os.stat_result) -> bool:
    """Return True for a symbolic link, junction or other redirected entry."""
    if stat.S_ISLNK(st.st_mode):
        return True
    attributes = getattr(st, "st_file_attributes", 0)
    return bool(attributes & _FILE_ATTRIBUTE_REPARSE_POINT)


def entry_kind(st: os.stat_result) -> str:
    if is_reparse(st):
        return LINK
    if stat.S_ISDIR(st.st_mode):
        return DIRECTORY
    if stat.S_ISREG(st.st_mode):
        return REGULAR
    return OTHER


def file_observation(st: os.stat_result) -> FileObservation:
    return FileObservation(
        size=st.st_size,
        mtime_ns=st.st_mtime_ns,
        device=st.st_dev,
        inode=st.st_ino,
        file_type=entry_kind(st),
    )


def directory_observation(
    path: str, st: os.stat_result
) -> DirectoryObservation:
    return DirectoryObservation(
        path=path,
        device=st.st_dev,
        inode=st.st_ino,
    )


def windows_key(name: str) -> str:
    """Conservative Windows comparison key: case-insensitive, never merged."""
    return name.casefold()


def matching_names(names: Iterable[str], name: str) -> Tuple[str, ...]:
    """Every existing name that Windows would treat as equal to *name*."""
    key = windows_key(name)
    return tuple(item for item in names if windows_key(item) == key)


def path_spelling_matches(
    path: str, scandir_names: Callable[[str], Tuple[str, ...]]
) -> Tuple[bool, str]:
    """Check that every component of *path* exists with its exact spelling."""
    absolute = os.path.abspath(path)
    drive, tail = os.path.splitdrive(absolute)
    parts = [part for part in tail.replace("/", "\\").split("\\") if part]
    current = drive + "\\" if drive else os.sep
    for part in parts:
        try:
            names = scandir_names(current)
        except OSError as exc:
            return False, f"could not list folder {current}: {exc}"
        if part not in names:
            matches = matching_names(names, part)
            if matches:
                return (
                    False,
                    "folder is spelled "
                    + ", ".join(repr(item) for item in matches)
                    + f", not {part!r}; wrong spelling is not used",
                )
            return (
                False,
                "folder spelling changed or is reached only through a "
                f"different spelling: {os.path.join(current, part)}",
            )
        current = os.path.join(current, part)
    return True, ""


def reject_path_text(raw_path: str) -> str:
    """Validate one supplied folder path's text form, returning it unchanged."""
    if not isinstance(raw_path, str):
        raise InvalidInputError("a folder path is required")
    text = raw_path
    if not text.strip():
        raise InvalidInputError("the folder path is empty")
    if text != text.strip():
        raise InvalidInputError(
            "the folder path has surrounding whitespace, which is ambiguous"
        )
    if "\x00" in text or any(ord(ch) < 32 for ch in text):
        raise InvalidInputError("the folder path contains control characters")
    if text.startswith("\\\\") or text.startswith("//"):
        raise InvalidInputError(
            "use an ordinary drive or relative folder path, not a device or network path"
        )
    if text.startswith("\\") or text.startswith("/"):
        raise InvalidInputError(
            "use an ordinary drive or relative folder path, not a drive-rooted path without a drive letter"
        )
    if any(ch in _FORBIDDEN_PATH_CHARS for ch in text):
        raise InvalidInputError("the folder path contains characters Windows forbids")

    if ":" in text:
        drive_prefix = (
            len(text) >= 2
            and text[1] == ":"
            and text[0].isascii()
            and text[0].isalpha()
        )
        if not drive_prefix:
            raise InvalidInputError("the folder path contains an ambiguous colon")
        if len(text) == 2 or text[2] not in "\\/":
            raise InvalidInputError("drive-relative paths are ambiguous; write C:\\...")
        if ":" in text[2:]:
            raise InvalidInputError("the folder path contains an ambiguous colon")
        remainder = text[2:]
    else:
        remainder = text

    for part in remainder.replace("/", "\\").split("\\"):
        if not part:
            continue
        if part in (".", ".."):
            continue
        if part.endswith(" ") or part.endswith("."):
            raise InvalidInputError(
                "a folder name ends with a space or dot, which Windows treats ambiguously"
            )
    return text
