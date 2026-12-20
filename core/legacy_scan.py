"""Read-only filesystem scan and path rules for the legacy sorter.

The scan reads names, paths and ordinary metadata only. It never opens media,
never follows links or junctions, and fails rather than returning a partial
listing. No writes happen anywhere in this module.
"""

import os
import stat
from dataclasses import dataclass
from typing import List, Optional, Tuple

from core.legacy_plan import (
    ClipCandidate,
    DirectoryObservation,
    Exclusion,
    FileObservation,
    is_reserved_day_folder_name,
    parse_legacy_name,
)

REASON_NOT_LEGACY_NAME = "not a legacy Clip filename"
REASON_USERNAME_MISMATCH = "username does not match folder"
REASON_LINKED_ENTRY = "linked entry skipped"
REASON_NESTED_FOLDER = "nested folder not scanned"
REASON_NOT_REGULAR = "not a regular file"

_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_FORBIDDEN_PATH_CHARS = set('<>"|?*')
_LINK = "link"
_DIRECTORY = "directory"
_REGULAR_FILE = "regular"
_OTHER = "other"


class InvalidInputError(Exception):
    """The supplied path or argument cannot be accepted as input."""


class ScanError(Exception):
    """A directory or entry could not be read; a partial plan is refused."""


@dataclass(frozen=True)
class ScanResult:
    candidates: Tuple[ClipCandidate, ...]
    exclusions: Tuple[Exclusion, ...]
    source_root_observation: DirectoryObservation


def _is_reparse(st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    attributes = getattr(st, "st_file_attributes", 0)
    return bool(attributes & _FILE_ATTRIBUTE_REPARSE_POINT)


def _entry_kind(path: str) -> str:
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise ScanError(f"could not read entry type for {path}: {exc}") from exc
    if _is_reparse(st):
        return _LINK
    if stat.S_ISDIR(st.st_mode):
        return _DIRECTORY
    if stat.S_ISREG(st.st_mode):
        return _REGULAR_FILE
    return _OTHER


def _file_observation(st: os.stat_result) -> FileObservation:
    return FileObservation(
        size=st.st_size,
        mtime_ns=st.st_mtime_ns,
        device=st.st_dev,
        inode=st.st_ino,
        file_type="regular",
    )


def _directory_observation(path: str, st: os.stat_result) -> DirectoryObservation:
    return DirectoryObservation(
        path=path,
        device=st.st_dev,
        inode=st.st_ino,
    )


def _reject_path_text(raw_path: str) -> str:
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


def _validate_existing_folder(
    raw_path: str, label: str
) -> Tuple[str, os.stat_result]:
    text = _reject_path_text(raw_path)
    absolute = os.path.abspath(text)
    drive, tail = os.path.splitdrive(absolute)
    parts = [part for part in tail.replace("/", "\\").split("\\") if part]

    current = drive + "\\" if drive else ""
    try:
        root_stat = os.lstat(current) if current else None
    except OSError as exc:
        raise InvalidInputError(f"the {label} path is not reachable: {exc}") from exc
    if root_stat is not None:
        if _is_reparse(root_stat):
            raise InvalidInputError(
                f"the {label} path goes through a link or junction"
            )
        if not stat.S_ISDIR(root_stat.st_mode):
            raise InvalidInputError(f"the {label} path is not a folder")

    final_stat = root_stat
    for index, part in enumerate(parts):
        current = os.path.join(current, part) if current else part
        try:
            st = os.lstat(current)
        except OSError as exc:
            raise InvalidInputError(f"{label} not found: {absolute}") from exc
        if _is_reparse(st):
            raise InvalidInputError(
                f"the {label} path goes through a link or junction"
            )
        is_last = index == len(parts) - 1
        if is_last:
            if not stat.S_ISDIR(st.st_mode):
                raise InvalidInputError(f"not a folder: {absolute}")
            final_stat = st
        elif not stat.S_ISDIR(st.st_mode):
            raise InvalidInputError(f"not a folder: {absolute}")

    if final_stat is None:
        raise InvalidInputError(f"not a folder: {absolute}")

    if parts and is_reserved_day_folder_name(parts[-1]):
        raise InvalidInputError(
            f"the selected {label} is a dated Day Folder, not legacy input"
        )
    if len(parts) >= 2 and is_reserved_day_folder_name(parts[-2]):
        raise InvalidInputError(
            f"the selected {label} is inside a dated Day Folder, not legacy input"
        )

    return absolute, final_stat


def validate_source_folder(raw_path: str) -> Tuple[str, DirectoryObservation]:
    """Validate a supplied archive folder and return (absolute path, identity).

    Rejects special path forms, ambiguous spellings, missing folders, links or
    junctions anywhere in the supplied path, and a selected Day Folder or its
    immediate child.
    """
    absolute, final_stat = _validate_existing_folder(raw_path, "folder")
    return absolute, _directory_observation(absolute, final_stat)


def validate_output_folder(raw_path: str) -> Tuple[str, DirectoryObservation]:
    """Validate an explicitly supplied output root for single-person mode."""
    absolute, final_stat = _validate_existing_folder(raw_path, "output folder")
    return absolute, _directory_observation(absolute, final_stat)


def _is_same_or_inside(path: str, folder: str) -> bool:
    path_key = os.path.abspath(path).rstrip("\\/").casefold()
    folder_key = os.path.abspath(folder).rstrip("\\/").casefold()
    if path_key == folder_key:
        return True
    return path_key.startswith(folder_key + os.sep)


def validate_person_mode(
    raw_person_folder: str, raw_output_root: str
) -> Tuple[str, DirectoryObservation, str, DirectoryObservation]:
    """Validate both roots for explicit single-person mode."""
    person_root, person_observation = validate_source_folder(raw_person_folder)
    output_root, output_observation = validate_output_folder(raw_output_root)
    if _is_same_or_inside(output_root, person_root):
        raise InvalidInputError(
            "the output folder must be outside the selected person folder"
        )
    return person_root, person_observation, output_root, output_observation


def scan_person_folder(
    source_root: str,
    source_root_observation: DirectoryObservation,
    folder_name: Optional[str] = None,
) -> ScanResult:
    """Scan only immediate regular files inside one legacy person folder."""
    if folder_name is None:
        folder_name = os.path.basename(os.path.normpath(source_root))
    candidates: List[ClipCandidate] = []
    exclusions: List[Exclusion] = []

    for entry in _list_entries(source_root):
        path = os.path.join(source_root, entry.name)
        kind = _entry_kind(path)
        if kind == _LINK:
            exclusions.append(Exclusion(path=path, reason=REASON_LINKED_ENTRY))
        elif kind == _DIRECTORY:
            continue
        elif kind == _REGULAR_FILE:
            _consider_file(
                entry.name,
                path,
                entry.name,
                folder_name,
                candidates,
                exclusions,
            )
        else:
            exclusions.append(Exclusion(path=path, reason=REASON_NOT_REGULAR))

    exclusions.sort(key=lambda item: (item.path.casefold(), item.path))
    candidates.sort(key=lambda item: (item.start, item.relative_path))
    return ScanResult(
        candidates=tuple(candidates),
        exclusions=tuple(exclusions),
        source_root_observation=source_root_observation,
    )


def scan_archive(
    source_root: str,
    source_root_observation: DirectoryObservation,
) -> ScanResult:
    """Scan loose files and one level of ordinary child folders, read-only."""
    candidates: List[ClipCandidate] = []
    exclusions: List[Exclusion] = []

    for entry in _list_entries(source_root):
        path = os.path.join(source_root, entry.name)
        kind = _entry_kind(path)
        if kind == _LINK:
            exclusions.append(Exclusion(path=path, reason=REASON_LINKED_ENTRY))
        elif kind == _DIRECTORY:
            if is_reserved_day_folder_name(entry.name):
                continue
            _scan_child_folder(
                source_root, entry.name, path, candidates, exclusions
            )
        elif kind == _REGULAR_FILE:
            _consider_file(
                entry.name,
                path,
                entry.name,
                None,
                candidates,
                exclusions,
            )
        else:
            exclusions.append(Exclusion(path=path, reason=REASON_NOT_REGULAR))

    exclusions.sort(key=lambda item: (item.path.casefold(), item.path))
    candidates.sort(key=lambda item: (item.start, item.relative_path))
    return ScanResult(
        candidates=tuple(candidates),
        exclusions=tuple(exclusions),
        source_root_observation=source_root_observation,
    )


def _list_entries(folder: str) -> List[os.DirEntry]:
    try:
        with os.scandir(folder) as iterator:
            return list(iterator)
    except OSError as exc:
        raise ScanError(f"could not list folder {folder}: {exc}") from exc


def _scan_child_folder(
    source_root: str,
    folder_name: str,
    folder_path: str,
    candidates: List[ClipCandidate],
    exclusions: List[Exclusion],
) -> None:
    for entry in _list_entries(folder_path):
        path = os.path.join(folder_path, entry.name)
        kind = _entry_kind(path)
        if kind == _LINK:
            exclusions.append(Exclusion(path=path, reason=REASON_LINKED_ENTRY))
        elif kind == _DIRECTORY:
            exclusions.append(Exclusion(path=path, reason=REASON_NESTED_FOLDER))
        elif kind == _REGULAR_FILE:
            relative = os.path.join(folder_name, entry.name)
            _consider_file(
                entry.name,
                path,
                relative,
                folder_name,
                candidates,
                exclusions,
            )
        else:
            exclusions.append(Exclusion(path=path, reason=REASON_NOT_REGULAR))


def _consider_file(
    filename: str,
    path: str,
    relative: str,
    containing_folder: Optional[str],
    candidates: List[ClipCandidate],
    exclusions: List[Exclusion],
) -> None:
    reading = parse_legacy_name(filename)
    if reading is None:
        exclusions.append(Exclusion(path=path, reason=REASON_NOT_LEGACY_NAME))
        return
    if containing_folder is not None and reading.username != containing_folder:
        exclusions.append(
            Exclusion(path=path, reason=REASON_USERNAME_MISMATCH)
        )
        return
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise ScanError(f"could not read entry metadata for {path}: {exc}") from exc
    candidates.append(
        ClipCandidate(
            source_path=path,
            relative_path=relative,
            username=reading.username,
            filename=filename,
            start=reading.start,
            observation=_file_observation(st),
        )
    )
