"""Read-only filesystem scan and path rules for the legacy sorter.

The scan reads names, paths and ordinary metadata only. It never opens media,
never follows links or junctions, and fails rather than returning a partial
listing. No writes happen anywhere in this module.
"""

import os
import stat
from dataclasses import dataclass
from typing import List, Optional, Tuple

from core.legacy_fs import (
    DIRECTORY,
    LINK,
    REGULAR,
    InvalidInputError,
    directory_observation,
    entry_kind,
    file_observation,
    is_reparse,
    matching_names,
    names_alias,
    reject_path_text,
    windows_key,
)
from core.legacy_plan import (
    ClipCandidate,
    DirectoryObservation,
    Exclusion,
    is_approved_state_name,
    is_reserved_day_folder_name,
    parse_legacy_name,
)

REASON_NOT_LEGACY_NAME = "not a legacy Clip filename"
REASON_LINKED_ENTRY = "linked entry skipped"
REASON_NESTED_FOLDER = "nested folder not scanned"
REASON_NOT_REGULAR = "not a regular file"

__all__ = [
    "InvalidInputError",
    "REASON_LINKED_ENTRY",
    "REASON_NESTED_FOLDER",
    "REASON_NOT_LEGACY_NAME",
    "REASON_NOT_REGULAR",
    "ScanError",
    "ScanResult",
    "scan_archive",
    "scan_person_folder",
    "validate_output_folder",
    "validate_person_mode",
    "validate_source_folder",
]


class ScanError(Exception):
    """A directory or entry could not be read; a partial plan is refused."""


@dataclass(frozen=True)
class ScanResult:
    candidates: Tuple[ClipCandidate, ...]
    exclusions: Tuple[Exclusion, ...]
    source_root_observation: DirectoryObservation


def _entry_kind(path: str) -> str:
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise ScanError(f"could not read entry type for {path}: {exc}") from exc
    return entry_kind(st)


def _validate_existing_folder(
    raw_path: str, label: str
) -> Tuple[str, os.stat_result]:
    text = reject_path_text(raw_path)
    absolute = os.path.abspath(text)
    drive, tail = os.path.splitdrive(absolute)
    parts = [part for part in tail.replace("/", "\\").split("\\") if part]

    current = drive + "\\" if drive else ""
    try:
        root_stat = os.lstat(current) if current else None
    except OSError as exc:
        raise InvalidInputError(f"the {label} path is not reachable: {exc}") from exc
    if root_stat is not None:
        if is_reparse(root_stat):
            raise InvalidInputError(
                f"the {label} path goes through a link or junction"
            )
        if not stat.S_ISDIR(root_stat.st_mode):
            raise InvalidInputError(f"the {label} path is not a folder")

    final_stat = root_stat
    for index, part in enumerate(parts):
        parent = current
        current = os.path.join(current, part) if current else part
        try:
            with os.scandir(parent) as iterator:
                names = tuple(entry.name for entry in iterator)
        except OSError as exc:
            raise InvalidInputError(
                f"the {label} path is not reachable: {exc}"
            ) from exc
        if part not in names:
            matches = matching_names(names, part)
            if matches:
                raise InvalidInputError(
                    f"the {label} path is spelled "
                    + ", ".join(repr(item) for item in matches)
                    + f", not {part!r}: {current}"
                )
        try:
            st = os.lstat(current)
        except OSError as exc:
            raise InvalidInputError(f"{label} not found: {absolute}") from exc
        if part not in names:
            raise InvalidInputError(
                f"the {label} path is reached only through a different "
                f"spelling or short name: {current}"
            )
        if is_reparse(st):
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
    return absolute, directory_observation(absolute, final_stat)


def validate_output_folder(raw_path: str) -> Tuple[str, DirectoryObservation]:
    """Validate an explicitly supplied output root for single-person mode."""
    absolute, final_stat = _validate_existing_folder(raw_path, "output folder")
    return absolute, directory_observation(absolute, final_stat)


def _is_same_or_inside(path: str, folder: str) -> bool:
    path_parts = [
        part
        for part in os.path.abspath(path).replace("/", "\\").split("\\")
        if part
    ]
    folder_parts = [
        part
        for part in os.path.abspath(folder).replace("/", "\\").split("\\")
        if part
    ]
    if len(path_parts) < len(folder_parts):
        return False
    try:
        return all(
            names_alias(first, second)
            for first, second in zip(path_parts, folder_parts)
        )
    except OSError as exc:
        raise InvalidInputError(
            f"could not compare the person and output folder paths: {exc}"
        ) from exc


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


def _actual_folder_name(folder_path: str) -> str:
    normalized = os.path.normpath(folder_path)
    parent = os.path.dirname(normalized)
    base = os.path.basename(normalized)
    if not parent or not base:
        return base
    names = tuple(entry.name for entry in _list_entries(parent))
    if base in names:
        return base
    matches = matching_names(names, base)
    if matches:
        return matches[0]
    return base


def scan_person_folder(
    source_root: str,
    source_root_observation: DirectoryObservation,
    folder_name: Optional[str] = None,
) -> ScanResult:
    """Scan only immediate regular files inside one legacy person folder."""
    if folder_name is None:
        folder_name = _actual_folder_name(source_root)
    candidates: List[ClipCandidate] = []
    exclusions: List[Exclusion] = []

    for entry in _list_entries(source_root):
        path = os.path.join(source_root, entry.name)
        kind = _entry_kind(path)
        if kind == LINK:
            exclusions.append(Exclusion(path=path, reason=REASON_LINKED_ENTRY))
        elif kind == DIRECTORY:
            continue
        elif kind == REGULAR:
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

    exclusions.sort(key=lambda item: (windows_key(item.path), item.path))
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
        if kind == LINK:
            exclusions.append(Exclusion(path=path, reason=REASON_LINKED_ENTRY))
        elif kind == DIRECTORY:
            if is_reserved_day_folder_name(entry.name):
                continue
            _scan_child_folder(
                source_root, entry.name, path, candidates, exclusions
            )
        elif kind == REGULAR:
            if is_approved_state_name(entry.name):
                continue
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

    exclusions.sort(key=lambda item: (windows_key(item.path), item.path))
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
        if kind == LINK:
            exclusions.append(Exclusion(path=path, reason=REASON_LINKED_ENTRY))
        elif kind == DIRECTORY:
            exclusions.append(Exclusion(path=path, reason=REASON_NESTED_FOLDER))
        elif kind == REGULAR:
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
    # A Clip inside a legacy person folder must carry that folder's exact
    # username. A named mismatch stays where it is and is reported; it is
    # never reassigned to the folder owner or another person.
    if containing_folder is not None:
        if reading.username != containing_folder:
            exclusions.append(
                Exclusion(
                    path=path,
                    reason=(
                        f"username '{reading.username}' does not match folder "
                        f"'{containing_folder}'"
                    ),
                )
            )
            return
        username = containing_folder
    else:
        username = reading.username
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise ScanError(f"could not read file details for {path}: {exc}") from exc
    candidates.append(
        ClipCandidate(
            source_path=path,
            relative_path=relative,
            username=username,
            filename=filename,
            start=reading.start,
            observation=file_observation(st),
        )
    )
