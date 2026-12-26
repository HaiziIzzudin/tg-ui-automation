"""Narrow durable interruption records for Windows day-file promotion.

A hardware-only cleanup publishes a finished day file from a worker's staged
artifact to the top of the Day Folder.  That publication can be interrupted at
any point.  Before the no-replace move, this module writes one narrow record
that binds:

* the exact staged artifact by physical identity and content hash;
* the intended destination name (and therefore its Windows destination slot);
* the frozen set of Original Clips authorized for later disposal.

The record is deliberately separate from the day note's completion verdict.
A completed result stands; an interrupted one is re-proved freshly before a done
mark or any disposal.  Both Windows run modes consult the record before ordinary
stray-file handling so a conflicting or unexplained final file is held instead
of adopted, moved or overwritten.

The module owns the ordered publisher and the recovery decision.  Engine
callbacks supply the proof, the note write, the recycler and folder closeout,
which keeps the publisher and recovery independently testable.
"""

from __future__ import annotations

import contextlib
import json
import os
import stat as stat_module
import uuid
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from . import atomic_json, clip_names
from .day_folders import PROMOTION_LEDGER_NAME
from .file_safety import (
    directory_is_case_sensitive,
    exact_path_key,
    file_content_identity,
    identity_matches,
    is_reparse_point,
    names_alias,
)

PROMOTION_LEDGER_VERSION = 1
TEMP_PREFIX = ".daycleanup-tmp-"
_IDENTITY_KEYS = ("device", "inode", "size", "mtime_ns")


class PromotionRecordError(Exception):
    """A promotion record or its ledger could not be read or written safely."""


@dataclass(frozen=True)
class OriginalBinding:
    """One frozen authorized Original: exact relative path and identity."""

    relative_path: str
    identity: Dict[str, object]

    def to_dict(self) -> dict:
        return {
            "relative_path": self.relative_path,
            "identity": dict(self.identity),
        }

    @classmethod
    def from_dict(cls, data) -> "OriginalBinding":
        if not isinstance(data, dict):
            raise PromotionRecordError("an Original binding is not an object")
        relative = data.get("relative_path")
        if not _safe_relative(relative):
            raise PromotionRecordError(
                "an Original binding does not name a safe relative path"
            )
        identity = data.get("identity")
        if not _valid_identity(identity):
            raise PromotionRecordError(
                "an Original binding does not carry a complete identity"
            )
        return cls(relative_path=_normalize_relative(relative), identity=dict(identity))


@dataclass(frozen=True)
class PromotionRecord:
    """The durable intent binding one staged artifact to one destination."""

    token: str
    person: str
    staged_relative: str
    destination: str
    staged_identity: Dict[str, object]
    originals: Tuple[OriginalBinding, ...]
    record_kind: str = "FIXED"
    record_detail: str = ""
    auxiliary_records: Tuple[Tuple[str, str, str], ...] = ()
    day_folder_device: int = 0
    day_folder_inode: int = 0
    destination_case_sensitive: bool = False
    # Originals frozen before the build that are known and must stay in place
    # (for example a damaged Clip left out of the day).  They are revalidated
    # with the authorized set but are never recycled and never count as late.
    preserved_originals: Tuple[OriginalBinding, ...] = ()

    def to_dict(self) -> dict:
        return {
            "token": self.token,
            "person": self.person,
            "staged_relative": self.staged_relative,
            "destination": self.destination,
            "staged_identity": dict(self.staged_identity),
            "originals": [item.to_dict() for item in self.originals],
            "preserved_originals": [
                item.to_dict() for item in self.preserved_originals
            ],
            "record_kind": self.record_kind,
            "record_detail": self.record_detail,
            "auxiliary_records": [list(item) for item in self.auxiliary_records],
            "day_folder_device": int(self.day_folder_device),
            "day_folder_inode": int(self.day_folder_inode),
            "destination_case_sensitive": bool(self.destination_case_sensitive),
        }

    @classmethod
    def from_dict(cls, data) -> "PromotionRecord":
        if not isinstance(data, dict):
            raise PromotionRecordError("a promotion record is not an object")
        token = data.get("token")
        if not isinstance(token, str) or not token.strip():
            raise PromotionRecordError("a promotion record has no token")
        person = data.get("person")
        if not _safe_name(person):
            raise PromotionRecordError("a promotion record has no safe person name")
        staged_relative = data.get("staged_relative")
        if not _safe_relative(staged_relative):
            raise PromotionRecordError(
                "a promotion record has no safe staged artifact path"
            )
        destination = data.get("destination")
        if not _safe_name(destination):
            raise PromotionRecordError(
                "a promotion record has no safe destination name"
            )
        staged_identity = data.get("staged_identity")
        if not _valid_identity(staged_identity):
            raise PromotionRecordError(
                "a promotion record does not carry a complete staged identity"
            )
        raw_originals = data.get("originals")
        if not isinstance(raw_originals, list):
            raise PromotionRecordError(
                "a promotion record's authorized Original set is malformed"
            )
        originals = tuple(
            OriginalBinding.from_dict(item) for item in raw_originals
        )
        raw_preserved = data.get("preserved_originals", [])
        if not isinstance(raw_preserved, list):
            raise PromotionRecordError(
                "a promotion record's preserved Original set is malformed"
            )
        preserved = tuple(
            OriginalBinding.from_dict(item) for item in raw_preserved
        )
        record_kind = data.get("record_kind", "FIXED")
        if record_kind not in ("FIXED", "MERGED"):
            raise PromotionRecordError(
                "a promotion record's completion kind is not usable"
            )
        record_detail = data.get("record_detail", "")
        if not isinstance(record_detail, str):
            raise PromotionRecordError(
                "a promotion record's completion detail is not text"
            )
        raw_auxiliary = data.get("auxiliary_records", [])
        if not isinstance(raw_auxiliary, list):
            raise PromotionRecordError(
                "a promotion record's auxiliary records are malformed"
            )
        auxiliary = []
        for item in raw_auxiliary:
            if (
                not isinstance(item, list)
                or len(item) != 3
                or not all(isinstance(part, str) for part in item)
            ):
                raise PromotionRecordError(
                    "a promotion record's auxiliary records are malformed"
                )
            auxiliary.append((item[0], item[1], item[2]))
        try:
            device = int(data.get("day_folder_device", 0))
            inode = int(data.get("day_folder_inode", 0))
        except (TypeError, ValueError) as error:
            raise PromotionRecordError(
                "a promotion record's Day Folder identity is malformed"
            ) from error
        if device == 0 and inode == 0:
            raise PromotionRecordError(
                "a promotion record does not bind its Day Folder identity"
            )
        return cls(
            token=token,
            person=person,
            staged_relative=_normalize_relative(staged_relative),
            destination=destination,
            staged_identity=dict(staged_identity),
            originals=originals,
            record_kind=record_kind,
            record_detail=record_detail,
            auxiliary_records=tuple(auxiliary),
            day_folder_device=device,
            day_folder_inode=inode,
            destination_case_sensitive=bool(
                data.get("destination_case_sensitive", False)
            ),
            preserved_originals=preserved,
        )


@dataclass(frozen=True)
class OriginalsState:
    """What the frozen authorized Original set looks like on disk right now."""

    authorized: Tuple[str, ...] = ()
    missing: Tuple[str, ...] = ()
    mismatched: Tuple[str, ...] = ()
    late: Tuple[str, ...] = ()

    @property
    def clean(self) -> bool:
        return not (self.missing or self.mismatched or self.late)


@dataclass(frozen=True)
class PublicationResult:
    """What one publisher attempt achieved."""

    status: str
    reason: str = ""
    record: Optional[PromotionRecord] = None
    final_path: str = ""
    rolled_back: bool = False
    outcome_recorded: bool = False
    disposed: Tuple[str, ...] = ()


@dataclass(frozen=True)
class PromotionRecoveryResult:
    """What record reconciliation did before ordinary processing."""

    handled_persons: Tuple[str, ...] = ()
    failed: Tuple[Tuple[str, str], ...] = ()
    messages: Tuple[str, ...] = ()
    changed: bool = False
    fatal: str = ""
    holds_by_path: Tuple[Tuple[str, str], ...] = ()
    records_remaining: int = 0


# ---------------------------------------------------------------------------
# Small validation and path helpers
# ---------------------------------------------------------------------------


def _safe_name(value) -> bool:
    if not isinstance(value, str) or not value:
        return False
    if value in (".", ".."):
        return False
    if "/" in value or "\\" in value or ":" in value:
        return False
    return True


def _safe_relative(value) -> bool:
    if not isinstance(value, str) or not value:
        return False
    text = value.replace("\\", "/")
    if text.startswith("/") or ":" in text:
        return False
    parts = text.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return False
    return len(parts) >= 1


def _normalize_relative(value: str) -> str:
    return value.replace("\\", "/")


def _valid_identity(identity) -> bool:
    if not isinstance(identity, dict):
        return False
    for key in _IDENTITY_KEYS:
        value = identity.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            return False
    digest = identity.get("sha256")
    return isinstance(digest, str) and bool(digest)


def _folder_identity(day_folder: str) -> Tuple[int, int]:
    try:
        info = os.stat(day_folder)
    except OSError as error:
        raise PromotionRecordError(
            f"the Day Folder identity could not be read: {error}"
        ) from error
    if not stat_module.S_ISDIR(info.st_mode):
        raise PromotionRecordError("the Day Folder path is not a folder")
    return int(info.st_dev), int(info.st_ino)


def _relative_to_day_folder(day_folder: str, path: str) -> str:
    folder = os.path.abspath(day_folder)
    absolute = os.path.abspath(path)
    try:
        relative = os.path.relpath(absolute, folder)
    except ValueError as error:
        raise PromotionRecordError(
            "the file is not inside this Day Folder"
        ) from error
    normalized = relative.replace(os.sep, "/")
    if normalized == ".." or normalized.startswith("../"):
        raise PromotionRecordError("the file is not inside this Day Folder")
    if not _safe_relative(normalized):
        raise PromotionRecordError("the file does not have a safe Day Folder path")
    return normalized


def freeze_originals(
    day_folder: str, paths: Sequence[str]
) -> Tuple[OriginalBinding, ...]:
    """Freeze the exact identities of *paths* as authorized Originals."""
    frozen: List[OriginalBinding] = []
    seen = set()
    for path in paths:
        relative = _relative_to_day_folder(day_folder, str(path))
        key = relative.casefold() if os.name == "nt" else relative
        if key in seen:
            continue
        seen.add(key)
        identity = file_content_identity(str(path))
        if identity is None:
            raise PromotionRecordError(
                f"the identity of '{relative}' could not be read safely"
            )
        frozen.append(OriginalBinding(relative_path=relative, identity=identity))
    return tuple(frozen)


def bind_promotion_record(
    *,
    day_folder: str,
    person: str,
    staged_path: str,
    final_path: str,
    originals: Sequence[OriginalBinding],
    record_kind: str,
    record_detail: str,
    auxiliary_records: Sequence[Tuple[str, str, str]] = (),
    preserved_originals: Sequence[OriginalBinding] = (),
    token: Optional[str] = None,
) -> PromotionRecord:
    """Build and validate the durable record for one intended promotion."""
    if not _safe_name(person):
        raise PromotionRecordError("the person name is not usable for a record")
    folder = os.path.abspath(day_folder)
    final_parent = os.path.dirname(os.path.abspath(final_path))
    if exact_path_key(final_parent) != exact_path_key(folder):
        raise PromotionRecordError(
            "the destination is not the top of this Day Folder"
        )
    destination = os.path.basename(os.path.abspath(final_path))
    if not _safe_name(destination):
        raise PromotionRecordError("the destination name is not usable")
    staged_relative = _relative_to_day_folder(folder, staged_path)
    staged_identity = file_content_identity(staged_path)
    if staged_identity is None:
        raise PromotionRecordError(
            "the staged artifact's identity could not be read safely"
        )
    if record_kind not in ("FIXED", "MERGED"):
        raise PromotionRecordError("the completion kind is not usable")
    bindings = tuple(
        item if isinstance(item, OriginalBinding) else OriginalBinding.from_dict(item)
        for item in originals
    )
    preserved_bindings = tuple(
        item if isinstance(item, OriginalBinding) else OriginalBinding.from_dict(item)
        for item in preserved_originals
    )
    device, inode = _folder_identity(folder)
    return PromotionRecord(
        token=token or uuid.uuid4().hex,
        person=person,
        staged_relative=staged_relative,
        destination=destination,
        staged_identity=dict(staged_identity),
        originals=bindings,
        record_kind=record_kind,
        record_detail=record_detail,
        auxiliary_records=tuple(
            (str(kind), str(path), str(detail))
            for kind, path, detail in auxiliary_records
        ),
        day_folder_device=device,
        day_folder_inode=inode,
        destination_case_sensitive=directory_is_case_sensitive(folder),
        preserved_originals=preserved_bindings,
    )


# ---------------------------------------------------------------------------
# The durable ledger
# ---------------------------------------------------------------------------


def ledger_path(day_folder: str) -> str:
    return os.path.join(day_folder, PROMOTION_LEDGER_NAME)


def read_promotion_ledger(
    day_folder: str,
) -> Tuple[Optional[List[PromotionRecord]], str]:
    """Read all durable promotion records; return (records, problem)."""
    path = ledger_path(day_folder)
    if not os.path.lexists(path):
        return [], ""
    try:
        info = os.lstat(path)
    except OSError as error:
        return None, f"the promotion record file could not be read ({error})"
    if (
        stat_module.S_ISLNK(info.st_mode)
        or not stat_module.S_ISREG(info.st_mode)
        or is_reparse_point(info)
    ):
        return None, "the promotion record file is not an ordinary file"
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as error:
        return None, f"the promotion records could not be read ({error})"
    if not isinstance(data, dict):
        return None, "the promotion records are not one JSON object"
    if data.get("version") != PROMOTION_LEDGER_VERSION:
        return None, "the promotion records have an unknown version"
    raw_records = data.get("records")
    if not isinstance(raw_records, list):
        return None, "the promotion records list is malformed"
    records: List[PromotionRecord] = []
    seen_tokens = set()
    try:
        for item in raw_records:
            record = PromotionRecord.from_dict(item)
            if record.token in seen_tokens:
                raise PromotionRecordError(
                    "two promotion records reuse one token"
                )
            seen_tokens.add(record.token)
            records.append(record)
    except PromotionRecordError as error:
        return None, str(error)
    return records, ""


def write_promotion_ledger(
    day_folder: str, records: Sequence[PromotionRecord]
) -> None:
    payload = {
        "version": PROMOTION_LEDGER_VERSION,
        "records": [record.to_dict() for record in records],
    }
    try:
        atomic_json.atomic_write_json(ledger_path(day_folder), payload, durable=True)
    except OSError as error:
        raise PromotionRecordError(
            f"the promotion record could not be written durably: {error}"
        ) from error


def append_promotion_record(day_folder: str, record: PromotionRecord) -> None:
    records, problem = read_promotion_ledger(day_folder)
    if records is None:
        raise PromotionRecordError(problem)
    if any(item.token == record.token for item in records):
        raise PromotionRecordError("a promotion record with this token exists")
    write_promotion_ledger(day_folder, list(records) + [record])


def remove_promotion_record(day_folder: str, token: str) -> None:
    records, problem = read_promotion_ledger(day_folder)
    if records is None:
        raise PromotionRecordError(problem)
    kept = [item for item in records if item.token != token]
    write_promotion_ledger(day_folder, kept)


# ---------------------------------------------------------------------------
# Destination slots and exact on-disk membership
# ---------------------------------------------------------------------------


def slot_matches(first: str, second: str, case_sensitive: bool) -> bool:
    if first == second:
        return True
    if case_sensitive:
        return False
    try:
        return names_alias(first, second)
    except OSError:
        # An unanswerable comparison fails closed as one slot.
        return True


def _slot_case_sensitive(day_folder: str, record: Optional[PromotionRecord] = None) -> bool:
    try:
        return directory_is_case_sensitive(day_folder)
    except Exception:
        return bool(record.destination_case_sensitive) if record else False


def find_destination_claim(
    day_folder: str,
    destination: str,
    *,
    case_sensitive: Optional[bool] = None,
) -> Tuple[str, Optional[str]]:
    """Return ("exact"|"alias"|"", path) for any top-level occupant of the slot."""
    if case_sensitive is None:
        case_sensitive = _slot_case_sensitive(day_folder)
    alias_path: Optional[str] = None
    exact_path: Optional[str] = None
    try:
        with os.scandir(day_folder) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    continue
                if not slot_matches(entry.name, destination, case_sensitive):
                    continue
                if entry.name == destination:
                    exact_path = entry.path
                elif alias_path is None:
                    alias_path = entry.path
    except OSError:
        return "", None
    if exact_path is not None:
        return "exact", exact_path
    if alias_path is not None:
        return "alias", alias_path
    return "", None


def _exact_path(day_folder: str, relative: str) -> Optional[str]:
    """Resolve *relative* with exact entry spellings, or return None."""
    current = os.path.abspath(day_folder)
    for part in _normalize_relative(relative).split("/"):
        try:
            with os.scandir(current) as entries:
                match = None
                for entry in entries:
                    if entry.name == part:
                        match = entry
                        break
        except OSError:
            return None
        if match is None:
            return None
        current = match.path
    return current if os.path.isfile(current) else None


def _scan_folder_files(day_folder: str, folder_relative: str) -> Dict[str, str]:
    """Return exact relative path -> full path for ordinary files under a folder."""
    current = os.path.abspath(day_folder)
    for part in _normalize_relative(folder_relative).split("/"):
        try:
            with os.scandir(current) as entries:
                match = next(
                    (entry for entry in entries if entry.name == part), None
                )
        except OSError:
            return {}
        if match is None:
            return {}
        current = match.path
    root = current
    if not os.path.isdir(root):
        return {}
    found: Dict[str, str] = {}
    for root_dir, _dirs, names in os.walk(root):
        for name in names:
            path = os.path.join(root_dir, name)
            try:
                info = os.lstat(path)
            except OSError:
                continue
            if not stat_module.S_ISREG(info.st_mode) or stat_module.S_ISLNK(
                info.st_mode
            ):
                continue
            relative = os.path.relpath(path, day_folder).replace(os.sep, "/")
            found[relative] = path
    return found


def check_originals(
    record: PromotionRecord,
    day_folder: str,
    *,
    recycled_paths: Iterable[str] = (),
    allow_missing_recycled: bool = False,
) -> OriginalsState:
    """Recheck frozen Original membership and exact physical/content identity."""
    authorized_frozen = {
        item.relative_path: item for item in record.originals
    }
    frozen = dict(authorized_frozen)
    for item in record.preserved_originals:
        frozen.setdefault(item.relative_path, item)
    folders = set()
    for relative in list(frozen) + [record.staged_relative]:
        parts = relative.split("/")
        if len(parts) >= 2:
            folders.add(parts[0])
    recycled = {_normalize_relative(item) for item in recycled_paths}
    actual: Dict[str, str] = {}
    for folder in sorted(folders):
        actual.update(_scan_folder_files(day_folder, folder))

    authorized: List[str] = []
    missing: List[str] = []
    mismatched: List[str] = []
    for relative, binding in frozen.items():
        path = actual.get(relative)
        if path is None:
            if allow_missing_recycled and relative in recycled:
                continue
            missing.append(relative)
            continue
        current = file_content_identity(path)
        if current is None or not identity_matches(binding.identity, current):
            mismatched.append(relative)
            continue
        if relative in authorized_frozen:
            authorized.append(path)
    late: List[str] = []
    for relative, path in actual.items():
        if relative in frozen:
            continue
        if relative == record.staged_relative:
            continue
        if os.path.basename(relative).startswith(TEMP_PREFIX):
            continue
        late.append(path)
    return OriginalsState(
        authorized=tuple(authorized),
        missing=tuple(missing),
        mismatched=tuple(mismatched),
        late=tuple(late),
    )


def _folder_identity_problem(record: PromotionRecord, day_folder: str) -> str:
    try:
        device, inode = _folder_identity(day_folder)
    except PromotionRecordError as error:
        return str(error)
    if device != record.day_folder_device or inode != record.day_folder_inode:
        return (
            "the promotion record belongs to another physical Day Folder, so it "
            "cannot authorize anything here"
        )
    return ""


def _staged_path(day_folder: str, record: PromotionRecord) -> Optional[str]:
    return _exact_path(day_folder, record.staged_relative)


def _top_person_part_files(day_folder: str) -> List[Tuple[str, str, str]]:
    """Return (name, path, person) for top-level Clip-shaped person-part files."""
    found: List[Tuple[str, str, str]] = []
    try:
        with os.scandir(day_folder) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    continue
                if not clip_names.is_clip_name(entry.name):
                    continue
                parsed = clip_names.read_clip_name(entry.name)
                if parsed is None or not parsed.person:
                    continue
                found.append((entry.name, entry.path, parsed.person))
    except OSError:
        return found
    return found


@contextlib.contextmanager
def _guarded(guard, detail: str):
    if guard is None:
        yield True
        return
    cm = guard(detail)
    with cm as permitted:
        yield permitted is not False


# ---------------------------------------------------------------------------
# The ordered publisher used by the serialized coordinator
# ---------------------------------------------------------------------------


def default_move_no_replace(source: str, destination: str) -> None:
    """Move without replacing an occupant, including a case alias on Windows."""
    if os.name == "nt":
        os.rename(source, destination)
        return
    os.link(source, destination)
    try:
        os.unlink(source)
    except OSError:
        try:
            os.unlink(destination)
        except OSError:
            pass
        raise


class PromotionPublisher:
    """Bind a record, move without replacement, prove, record and dispose.

    The caller passes already-frozen authorized Originals, the staged artifact
    and the exact destination.  Every side effect goes through an injected seam
    so a coordinator and unit tests share the same ordered publication.
    """

    def __init__(
        self,
        day_folder: str,
        *,
        guard=None,
        prove_final: Callable[[str, PromotionRecord], Optional[str]],
        record_outcome: Callable[[PromotionRecord], None],
        recycle: Callable[[str], None],
        dispose_folder: Optional[Callable[[str, str], None]] = None,
        check_guards: Optional[Callable[[str], Optional[str]]] = None,
        move_no_replace: Optional[Callable[[str, str], None]] = None,
        file_identity: Callable[[str], Optional[dict]] = file_content_identity,
    ) -> None:
        self.day_folder = os.path.abspath(day_folder)
        self.guard = guard
        self.prove_final = prove_final
        self.record_outcome = record_outcome
        self.recycle = recycle
        self.dispose_folder = dispose_folder
        self.check_guards = check_guards
        self.move_no_replace = move_no_replace or default_move_no_replace
        self.file_identity = file_identity

    def publish(
        self,
        *,
        person: str,
        staged_path: str,
        final_path: str,
        originals: Sequence[OriginalBinding],
        record_kind: str,
        record_detail: str,
        auxiliary_records: Sequence[Tuple[str, str, str]] = (),
        preserved_originals: Sequence[OriginalBinding] = (),
        token: Optional[str] = None,
    ) -> PublicationResult:
        with _guarded(self.guard, "publishing a day file or disposing Originals") as permitted:
            if not permitted:
                return PublicationResult(
                    status="denied",
                    reason="the protected mutation guard was not available",
                    final_path=final_path,
                )
            return self._publish_under_guard(
                person=person,
                staged_path=staged_path,
                final_path=final_path,
                originals=originals,
                record_kind=record_kind,
                record_detail=record_detail,
                auxiliary_records=auxiliary_records,
                preserved_originals=preserved_originals,
                token=token,
            )

    def _publish_under_guard(
        self,
        *,
        person: str,
        staged_path: str,
        final_path: str,
        originals: Sequence[OriginalBinding],
        record_kind: str,
        record_detail: str,
        auxiliary_records: Sequence[Tuple[str, str, str]],
        preserved_originals: Sequence[OriginalBinding],
        token: Optional[str],
    ) -> PublicationResult:
        try:
            record = bind_promotion_record(
                day_folder=self.day_folder,
                person=person,
                staged_path=staged_path,
                final_path=final_path,
                originals=originals,
                record_kind=record_kind,
                record_detail=record_detail,
                auxiliary_records=auxiliary_records,
                preserved_originals=preserved_originals,
                token=token,
            )
        except PromotionRecordError as error:
            return PublicationResult(
                status="refused", reason=str(error), final_path=final_path
            )

        claim_kind, claim_path = find_destination_claim(
            self.day_folder,
            record.destination,
            case_sensitive=record.destination_case_sensitive,
        )
        if claim_kind:
            name = os.path.basename(claim_path or record.destination)
            return PublicationResult(
                status="refused",
                reason=(
                    f'its destination slot "{record.destination}" is already '
                    f'occupied by "{name}", so nothing was overwritten'
                ),
                record=record,
                final_path=final_path,
            )

        state = check_originals(record, self.day_folder)
        if state.mismatched:
            return PublicationResult(
                status="refused",
                reason=(
                    "an authorized Original no longer has its frozen physical "
                    "identity and content, so nothing was moved"
                ),
                record=record,
                final_path=final_path,
            )
        if state.missing:
            return PublicationResult(
                status="refused",
                reason=(
                    "an authorized Original is missing, so the frozen set "
                    "cannot be rechecked and nothing was moved"
                ),
                record=record,
                final_path=final_path,
            )
        if state.late:
            names = ", ".join(os.path.basename(path) for path in state.late)
            return PublicationResult(
                status="refused",
                reason=(
                    f"a late Original ({names}) is not in the frozen authorized "
                    "set, so nothing was moved"
                ),
                record=record,
                final_path=final_path,
            )
        guard_problem = self._check_guards("publishing a day file", record)
        if guard_problem:
            return PublicationResult(
                status="refused",
                reason=guard_problem,
                record=record,
                final_path=final_path,
            )

        try:
            append_promotion_record(self.day_folder, record)
        except PromotionRecordError as error:
            return PublicationResult(
                status="refused", reason=str(error), final_path=final_path
            )

        moved = False
        try:
            try:
                self.move_no_replace(staged_path, final_path)
            except FileExistsError:
                self._remove_record_quietly(record.token)
                return PublicationResult(
                    status="failed",
                    reason=(
                        f'its destination slot "{record.destination}" was taken '
                        "before the move, so nothing was overwritten"
                    ),
                    record=record,
                    final_path=final_path,
                )
            except OSError as error:
                if os.path.exists(staged_path) and not os.path.exists(final_path):
                    self._remove_record_quietly(record.token)
                return PublicationResult(
                    status="failed",
                    reason=f"the finished file could not be moved ({error})",
                    record=record,
                    final_path=final_path,
                )
            moved = True

            try:
                proof_problem = self.prove_final(final_path, record)
            except Exception as error:
                proof_problem = str(error)
            if proof_problem:
                rolled = self._rollback_if_ours(staged_path, final_path, record)
                if rolled:
                    self._remove_record_quietly(record.token)
                return PublicationResult(
                    status="failed",
                    reason=f"the final-name proof failed: {proof_problem}",
                    record=record,
                    final_path=final_path,
                    rolled_back=rolled,
                )

            current = self.file_identity(final_path)
            if current is None or not identity_matches(record.staged_identity, current):
                rolled = self._rollback_if_ours(staged_path, final_path, record)
                if rolled:
                    self._remove_record_quietly(record.token)
                return PublicationResult(
                    status="failed",
                    reason=(
                        "the file proved at the final name is not the file this "
                        "attempt moved, so it was not recorded and every Original "
                        "stays where it lies"
                    ),
                    record=record,
                    final_path=final_path,
                    rolled_back=rolled,
                )

            guard_problem = self._check_guards("recording a finished day file", record)
            if not guard_problem:
                state = check_originals(record, self.day_folder)
                if state.mismatched:
                    guard_problem = (
                        "an authorized Original changed before the outcome was "
                        "recorded"
                    )
                elif state.missing:
                    guard_problem = (
                        "an authorized Original disappeared before the outcome "
                        "was recorded"
                    )
                elif state.late:
                    guard_problem = (
                        "a late Original appeared before the outcome was recorded"
                    )
            if guard_problem:
                rolled = self._rollback_if_ours(staged_path, final_path, record)
                if rolled:
                    self._remove_record_quietly(record.token)
                return PublicationResult(
                    status="failed",
                    reason=guard_problem,
                    record=record,
                    final_path=final_path,
                    rolled_back=rolled,
                )

            try:
                self.record_outcome(record)
            except Exception as error:
                rolled = self._rollback_if_ours(staged_path, final_path, record)
                if rolled:
                    self._remove_record_quietly(record.token)
                return PublicationResult(
                    status="failed",
                    reason=f"the completion record could not be written ({error})",
                    record=record,
                    final_path=final_path,
                    rolled_back=rolled,
                )
        except BaseException:
            if moved:
                self._rollback_if_ours(staged_path, final_path, record)
            raise

        return self._dispose_after_outcome(record, final_path)

    def _dispose_after_outcome(
        self, record: PromotionRecord, final_path: str
    ) -> PublicationResult:
        guard_problem = self._check_guards("disposing authorized Originals", record)
        state = check_originals(record, self.day_folder)
        if guard_problem or not state.clean:
            reason = guard_problem or (
                "the authorized Original set changed before disposition, so no "
                "Original was recycled"
            )
            return PublicationResult(
                status="published",
                reason=reason,
                record=record,
                final_path=final_path,
                outcome_recorded=True,
            )

        disposed: List[str] = []
        failure = ""
        for path in state.authorized:
            current = self.file_identity(path)
            if current is None:
                failure = "an authorized Original disappeared before disposal"
                break
            relative = os.path.relpath(path, self.day_folder).replace(os.sep, "/")
            binding = next(
                (
                    item
                    for item in record.originals
                    if item.relative_path == relative
                ),
                None,
            )
            if binding is None or not identity_matches(binding.identity, current):
                failure = (
                    "an authorized Original changed identity before disposal, so "
                    "it was left in place"
                )
                break
            try:
                self.recycle(path)
            except Exception as error:
                failure = (
                    f"an authorized Original could not be recycled ({error}), so "
                    "the record is kept for recovery"
                )
                break
            disposed.append(path)

        remaining = check_originals(record, self.day_folder)
        if failure or remaining.authorized or remaining.mismatched or remaining.late:
            return PublicationResult(
                status="published",
                reason=failure
                or "authorized Originals remain after disposition; the record is kept",
                record=record,
                final_path=final_path,
                outcome_recorded=True,
                disposed=tuple(disposed),
            )

        if self.dispose_folder is not None:
            try:
                self.dispose_folder(
                    record.person,
                    os.path.join(self.day_folder, record.person),
                )
            except Exception:
                pass
        self._remove_record_quietly(record.token)
        return PublicationResult(
            status="published",
            record=record,
            final_path=final_path,
            outcome_recorded=True,
            disposed=tuple(disposed),
        )

    def _check_guards(self, action: str, record: PromotionRecord) -> str:
        if self.check_guards is None:
            return ""
        try:
            try:
                problem = self.check_guards(action, record)
            except TypeError:
                problem = self.check_guards(action)
        except Exception as error:
            return f"the live recording guard could not be checked ({error})"
        return str(problem) if problem else ""

    def _rollback_if_ours(
        self,
        staged_path: str,
        final_path: str,
        record: PromotionRecord,
    ) -> bool:
        """Move back only the exact artifact this attempt moved."""
        if not os.path.exists(final_path):
            return False
        current = self.file_identity(final_path)
        if current is None or not identity_matches(record.staged_identity, current):
            return False
        if os.path.lexists(staged_path):
            return False
        try:
            self.move_no_replace(final_path, staged_path)
        except OSError:
            return False
        return True

    def _remove_record_quietly(self, token: str) -> None:
        try:
            remove_promotion_record(self.day_folder, token)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Recovery of seeded or interrupted publications
# ---------------------------------------------------------------------------


def _add_hold(
    holds: Dict[str, str],
    person_reasons: Dict[str, str],
    path: str,
    person: str,
    reason: str,
) -> None:
    if path and path not in holds:
        holds[path] = reason
    if person and person not in person_reasons:
        person_reasons[person] = reason


def reconcile_promotion_records(
    day_folder: str,
    *,
    hardware_only: bool,
    done_paths: Iterable[str],
    recycled_paths: Iterable[str] = (),
    prove_final: Callable[[str, PromotionRecord], Optional[str]],
    record_outcome: Callable[[PromotionRecord], None],
    recycle: Callable[[str], None],
    dispose_folder: Optional[Callable[[str, str], None]] = None,
    check_guards: Optional[Callable[[str], Optional[str]]] = None,
    guard=None,
) -> PromotionRecoveryResult:
    """Recognize promotion records before ordinary stray handling."""
    folder = os.path.abspath(day_folder)
    done = {item.replace("\\", "/") for item in done_paths}
    recycled = {item.replace("\\", "/") for item in recycled_paths}
    records, ledger_problem = read_promotion_ledger(folder)
    if records is None:
        reason = (
            "the hardware promotion records cannot be read safely, so nothing "
            f"was changed: {ledger_problem}"
        )
        return PromotionRecoveryResult(fatal=reason, messages=(reason,))

    top_files = _top_person_part_files(folder)
    record_destinations = {record.destination for record in records}
    person_reasons: Dict[str, str] = {}
    holds: Dict[str, str] = {}
    failed_order: List[str] = []

    def hold(person: str, path: str, reason: str) -> None:
        _add_hold(holds, person_reasons, path, person, reason)
        if person and person not in failed_order:
            failed_order.append(person)

    if not records and not hardware_only:
        return PromotionRecoveryResult()

    handled: List[str] = []
    messages: List[str] = []
    changed = False

    with _guarded(guard, "reconciling hardware promotion records") as permitted:
        if not permitted:
            for record in records:
                hold(
                    record.person,
                    record.destination,
                    "the protected mutation guard was not available, so the "
                    "interrupted promotion was left untouched",
                )
            return PromotionRecoveryResult(
                failed=tuple((person, person_reasons[person]) for person in failed_order),
                holds_by_path=tuple(holds.items()),
                records_remaining=len(records),
            )

        # Duplicate person or destination-slot claims are ambiguous.
        duplicate_persons = []
        duplicate_destinations = set()
        for index, first in enumerate(records):
            for second in records[index + 1 :]:
                if first.person == second.person:
                    duplicate_persons.extend([first.person, second.person])
                case_sensitive = (
                    first.destination_case_sensitive
                    and second.destination_case_sensitive
                )
                if slot_matches(
                    first.destination, second.destination, case_sensitive
                ):
                    duplicate_destinations.add(first.token)
                    duplicate_destinations.add(second.token)

        for record in records:
            folder_problem = _folder_identity_problem(record, folder)
            if folder_problem:
                hold(record.person, record.destination, folder_problem)
                continue
            if record.person in duplicate_persons:
                hold(
                    record.person,
                    record.destination,
                    "two promotion records claim this exact group, so it is "
                    "ambiguous which result is authorized",
                )
                continue
            if record.token in duplicate_destinations:
                hold(
                    record.person,
                    record.destination,
                    f'two promotion records claim one destination slot '
                    f'"{record.destination}", so neither was applied',
                )
                continue

            claim_kind, claim_path = find_destination_claim(
                folder,
                record.destination,
                case_sensitive=record.destination_case_sensitive,
            )
            if claim_kind == "alias":
                alias_name = os.path.basename(claim_path or "")
                reason = (
                    f'the final file "{alias_name}" differs in letter case from '
                    f'the recorded destination "{record.destination}", so it is '
                    "held as a conflicting destination claim"
                )
                hold(record.person, alias_name, reason)
                hold(record.person, record.destination, reason)
                continue
            if claim_kind == "":
                staged_path = _staged_path(folder, record)
                if staged_path is not None:
                    current = file_content_identity(staged_path)
                    if current is not None and identity_matches(
                        record.staged_identity, current
                    ):
                        reason = (
                            "the promotion was interrupted before the move: its "
                            "staged artifact is still uncommitted scratch, so it "
                            "was not moved, adopted or reused as proof"
                        )
                    else:
                        reason = (
                            "the staged artifact no longer matches the promotion "
                            "record, so it was left untouched"
                        )
                else:
                    reason = (
                        "neither the recorded final file nor the staged artifact "
                        "is present, so the interrupted promotion cannot be "
                        "resolved safely"
                    )
                hold(record.person, record.destination, reason)
                for original in record.originals:
                    holds.setdefault(original.relative_path, reason)
                continue

            final_path = claim_path
            current = file_content_identity(final_path) if final_path else None
            if current is None or not identity_matches(record.staged_identity, current):
                reason = (
                    "the final file is not the exact artifact the promotion "
                    "record bound, so it was not adopted, recorded or disposed of"
                )
                hold(record.person, record.destination, reason)
                continue

            done_here = record.destination in done
            recycled_here = recycled if done_here else set()
            state = check_originals(
                record,
                folder,
                recycled_paths=recycled_here,
                allow_missing_recycled=done_here,
            )
            if state.mismatched:
                hold(
                    record.person,
                    record.destination,
                    "an authorized Original no longer matches the promotion "
                    "record, so nothing was recorded or disposed of",
                )
                for rel in state.mismatched:
                    holds.setdefault(rel, "its identity changed")
                for path in state.late:
                    holds.setdefault(
                        os.path.relpath(path, folder).replace(os.sep, "/"),
                        "a late Original is not in the frozen authorized set",
                    )
                continue
            if state.late:
                names = ", ".join(os.path.basename(path) for path in state.late)
                reason = (
                    f"a late Original ({names}) is not in the frozen authorized "
                    "set, so nothing was recorded or disposed of"
                )
                hold(record.person, record.destination, reason)
                for path in state.late:
                    holds.setdefault(
                        os.path.relpath(path, folder).replace(os.sep, "/"),
                        reason,
                    )
                continue
            if state.missing:
                reason = (
                    "an authorized Original is missing, so Original membership "
                    "cannot be rechecked and nothing was disposed of"
                )
                hold(record.person, record.destination, reason)
                for rel in state.missing:
                    holds.setdefault(rel, reason)
                continue

            if done_here and not state.authorized:
                # The recorded result stands and every authorized Original was
                # already recycled (its note mark proves it). There is no
                # leftover to dispose and no Originals left to re-prove from.
                if dispose_folder is not None:
                    try:
                        dispose_folder(
                            record.person, os.path.join(folder, record.person)
                        )
                    except Exception:
                        pass
                try:
                    remove_promotion_record(folder, record.token)
                    changed = True
                except PromotionRecordError as error:
                    hold(
                        record.person,
                        record.destination,
                        f"the finished promotion record could not be cleared: {error}",
                    )
                    continue
                if record.person not in handled:
                    handled.append(record.person)
                continue

            if check_guards is not None:
                try:
                    try:
                        guard_problem = check_guards(
                            "recovering an interrupted promotion", record
                        )
                    except TypeError:
                        guard_problem = check_guards(
                            "recovering an interrupted promotion"
                        )
                except Exception as error:
                    guard_problem = (
                        f"the live recording guard could not be checked ({error})"
                    )
                if guard_problem:
                    hold(record.person, record.destination, str(guard_problem))
                    continue

            try:
                proof_problem = prove_final(final_path, record)
            except Exception as error:
                proof_problem = str(error)
            if proof_problem:
                hold(
                    record.person,
                    record.destination,
                    f"the fresh final-name proof failed or was unavailable: "
                    f"{proof_problem}",
                )
                continue

            after_proof = file_content_identity(final_path) if final_path else None
            if after_proof is None or not identity_matches(
                record.staged_identity, after_proof
            ):
                hold(
                    record.person,
                    record.destination,
                    "the final file changed while it was being proved, so nothing "
                    "was recorded or disposed of",
                )
                continue

            if not done_here:
                try:
                    record_outcome(record)
                except Exception as error:
                    hold(
                        record.person,
                        record.destination,
                        f"the durable completion record could not be written: {error}",
                    )
                    continue
                changed = True

            if check_guards is not None:
                try:
                    try:
                        guard_problem = check_guards(
                            "disposing authorized Originals", record
                        )
                    except TypeError:
                        guard_problem = check_guards(
                            "disposing authorized Originals"
                        )
                except Exception as error:
                    guard_problem = (
                        f"the live recording guard could not be checked ({error})"
                    )
                if guard_problem:
                    hold(record.person, record.destination, str(guard_problem))
                    continue
            before_dispose = check_originals(record, folder)
            if not before_dispose.clean:
                reason = (
                    "the authorized Original set changed before disposition, so "
                    "no Original was recycled"
                )
                hold(record.person, record.destination, reason)
                continue

            disposed: List[str] = []
            recycle_failed = ""
            for path in before_dispose.authorized:
                try:
                    recycle(path)
                except Exception as error:
                    recycle_failed = (
                        f"an authorized Original could not be recycled ({error})"
                    )
                    break
                disposed.append(path)
                if os.path.exists(path):
                    recycle_failed = (
                        "an authorized Original is still on disk after recycling"
                    )
                    break
            if disposed:
                changed = True
            if recycle_failed:
                hold(record.person, record.destination, recycle_failed)
                continue
            remaining = check_originals(record, folder)
            if remaining.authorized or remaining.mismatched or remaining.late:
                hold(
                    record.person,
                    record.destination,
                    "authorized Originals remain after recovery; the promotion "
                    "record is kept",
                )
                continue
            if dispose_folder is not None:
                try:
                    dispose_folder(record.person, os.path.join(folder, record.person))
                except Exception as error:
                    messages.append(
                        f"{record.person}: the emptied folder could not be closed "
                        f"out ({error}); the result stands."
                    )
            try:
                remove_promotion_record(folder, record.token)
                changed = True
            except PromotionRecordError as error:
                hold(
                    record.person,
                    record.destination,
                    f"the finished promotion record could not be cleared: {error}",
                )
                continue
            if record.person not in handled:
                handled.append(record.person)

        # Unexplained top-level person-part files: hardware-only holds them;
        # ordinary runs leave unrelated stray files to their ordinary rules.
        for name, path, person in top_files:
            if name in record_destinations:
                continue
            if name in done:
                continue
            if person in person_reasons:
                holds.setdefault(name, person_reasons[person])
                continue
            if hardware_only:
                reason = (
                    f'no promotion record explains the final file "{name}", so '
                    "it was not adopted, moved or overwritten"
                )
                hold(person, name, reason)

    remaining_records, _problem = read_promotion_ledger(folder)
    records_remaining = len(remaining_records or [])
    return PromotionRecoveryResult(
        handled_persons=tuple(handled),
        failed=tuple(
            (person, person_reasons[person])
            for person in failed_order
            if person not in handled
        ),
        messages=tuple(messages),
        changed=changed,
        holds_by_path=tuple(holds.items()),
        records_remaining=records_remaining,
    )
