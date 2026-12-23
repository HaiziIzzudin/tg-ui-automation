"""Read and validate the Windows Day Folder recovery ledger.

The ledger lives beside the day note as ``cleanup-recovery.json``.  Each
receipt in it binds one already verified finished day file and the exact
Originals it was proved from, by exact relative path, physical identity and
content hash.  Daily Cleanup uses a valid receipt only to finish disposing of
those named Originals; it never treats a receipt as permission to adopt, park,
rename or finish another cohort or a newer batch.
"""

import json
import os
import stat as stat_module
from typing import Callable, Dict, List, Optional, Tuple

from . import day_folders
from .file_safety import (
    identity_matches,
    is_reparse_point,
    sha256_file,
    stat_fields,
)

RECOVERY_LEDGER_NAME = "cleanup-recovery.json"
RECOVERY_LEDGER_VERSION = 1


def file_content_identity(path: str) -> Optional[Dict[str, object]]:
    """Return stable physical fields and a full content hash for *path*."""
    try:
        before = os.lstat(path)
    except OSError:
        return None
    if (
        stat_module.S_ISLNK(before.st_mode)
        or not stat_module.S_ISREG(before.st_mode)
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
        stat_module.S_ISLNK(after.st_mode)
        or not stat_module.S_ISREG(after.st_mode)
        or stat_fields(after) != fields
    ):
        return None
    result: Dict[str, object] = dict(fields)
    result["sha256"] = digest
    return result


def ledger_identity_matches(recorded, current) -> bool:
    """Return True when a stored identity exactly matches the file on disk."""
    return identity_matches(recorded, current)


def read_recovery_ledger(day_folder: str) -> Tuple[Optional[List[dict]], str]:
    """Read the recovery ledger, returning (receipts, problem)."""
    path = os.path.join(day_folder, RECOVERY_LEDGER_NAME)
    if not os.path.lexists(path):
        return [], ""
    try:
        info = os.lstat(path)
    except OSError as error:
        return None, f"the recovery records could not be read ({error})"
    if (
        stat_module.S_ISLNK(info.st_mode)
        or not stat_module.S_ISREG(info.st_mode)
        or is_reparse_point(info)
    ):
        return None, "the recovery record file is not an ordinary file"
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as error:
        return None, f"the recovery records could not be read ({error})"
    if not isinstance(data, dict):
        return None, "the recovery records are not one JSON object"
    if data.get("version") != RECOVERY_LEDGER_VERSION:
        return None, "the recovery records have an unknown version"
    receipts = data.get("receipts")
    if not isinstance(receipts, list):
        return None, "the recovery records list is malformed"
    return receipts, ""


class RecoveryLedger:
    """One Day Folder's recovery ledger, with validation of each receipt."""

    def __init__(self, day_folder: str, *, is_clip_name: Callable[[str], bool]):
        self._day_folder = day_folder
        self._is_clip_name = is_clip_name

    def read(self) -> Tuple[Optional[List[dict]], str]:
        return read_recovery_ledger(self._day_folder)

    def proven_originals(
        self,
        receipts: List[dict],
        *,
        person_name: str,
        final_path: str,
        final_relative: str,
        top_level_names: set,
        note_kind: str,
        actual_file_in_folder: Callable[[str, str], Optional[str]],
        report_problem: Callable[[str, str, str], None],
        allow_original_relative: Optional[Callable[[str], bool]] = None,
    ) -> Dict[str, str]:
        """Return Originals a valid receipt ties to *final_path*.

        The key is the exact relative path recorded in the ledger; the value
        is the actual file path on disk, found with its stored spelling.  A
        receipt is usable only when its exact person and final name match, the
        final file's physical identity and content still match the verified
        result, and the note records that exact finished path.  Every Original
        is then checked on its own: exact stored path under this person's
        folder, exact stored filename, stable physical fields and full content
        hash.  Ambiguous receipts and any mismatch prove nothing and only that
        input is held.
        """
        if not receipts:
            return {}
        final_name = os.path.basename(final_path)
        if "/" in final_relative or final_relative != final_name:
            return {}
        if final_name not in top_level_names:
            return {}
        if note_kind not in ("FIXED", "MERGED"):
            return {}
        final_current = file_content_identity(final_path)
        if final_current is None:
            return {}

        # Track every receipt that names each Original so competing claims are
        # treated as ambiguous rather than letting one of them win.
        claims_by_path: Dict[str, List[int]] = {}
        for index, receipt in enumerate(receipts):
            if not isinstance(receipt, dict):
                continue
            entries = receipt.get("originals")
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                raw = entry.get("relative_path")
                if not isinstance(raw, str) or not raw:
                    continue
                key = raw.replace("\\", "/")
                claims_by_path.setdefault(key, []).append(index)
        ambiguous = {
            key
            for key, indexes in claims_by_path.items()
            if len({receipts[index].get("token") for index in indexes}) > 1
            or len(indexes) > 1
        }

        proven: Dict[str, str] = {}
        folder = day_folders.person_folder_path(self._day_folder, person_name)
        for receipt in receipts:
            if not isinstance(receipt, dict):
                continue
            if receipt.get("person") != person_name:
                continue
            if receipt.get("final_relative") != final_name:
                continue
            if receipt.get("record_kind") != note_kind:
                continue
            if not ledger_identity_matches(
                receipt.get("final_identity"), final_current
            ):
                report_problem(
                    final_name,
                    "the finished day file is not the verified result the record names",
                    person_name,
                )
                continue
            entries = receipt.get("originals")
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                raw = entry.get("relative_path")
                if not isinstance(raw, str) or not raw:
                    continue
                relative = raw.replace("\\", "/")
                parts = relative.split("/")
                allowed = (
                    allow_original_relative(relative)
                    if allow_original_relative is not None
                    else (len(parts) == 2 and parts[0] == person_name)
                )
                if (
                    relative.startswith("/")
                    or ".." in parts
                    or len(parts) != 2
                    or not allowed
                    or not self._is_clip_name(parts[1])
                ):
                    report_problem(
                        relative,
                        "the record does not name a Clip inside this exact Person Folder",
                        person_name,
                    )
                    continue
                if relative in ambiguous:
                    report_problem(
                        relative,
                        "more than one recovery record claims this Original",
                        person_name,
                    )
                    continue
                if parts[0] == person_name:
                    actual = actual_file_in_folder(folder, parts[1])
                else:
                    actual = actual_file_in_folder(
                        os.path.join(self._day_folder, parts[0]), parts[1]
                    )
                if actual is None:
                    report_problem(
                        relative,
                        "no file with that exact name is present in the folder",
                        person_name,
                    )
                    continue
                current = file_content_identity(actual)
                if not ledger_identity_matches(entry, current):
                    report_problem(
                        relative,
                        "the file now on disk is not the recorded physical Original and content",
                        person_name,
                    )
                    continue
                proven[relative] = actual
        return proven
