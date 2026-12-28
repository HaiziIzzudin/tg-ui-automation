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
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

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

PROMOTION_LEDGER_VERSION = 2
PROMOTION_RECORD_VERSION = 2
SUPPORTED_LEDGER_VERSIONS = (1, 2)
PROOF_RULE_VERSION = "cleanup-proof-v1"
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
class FolderScope:
    """One real folder bound by a durable promotion record."""

    relative_path: str
    identity_key: str

    def to_dict(self) -> dict:
        return {
            "relative_path": self.relative_path,
            "identity_key": self.identity_key,
        }

    @classmethod
    def from_dict(cls, data) -> "FolderScope":
        if not isinstance(data, dict):
            raise PromotionRecordError("a folder scope is not an object")
        relative = data.get("relative_path")
        key = data.get("identity_key")
        if not _safe_relative(relative):
            raise PromotionRecordError(
                "a folder scope does not name a safe Day Folder path"
            )
        if not isinstance(key, str) or not key.strip():
            raise PromotionRecordError("a folder scope has no physical identity")
        return cls(
            relative_path=_normalize_relative(relative),
            identity_key=key,
        )


@dataclass(frozen=True)
class ProofEnvelope:
    """Immutable production facts needed to prove a final name after restart.

    A restart must not rebuild these expectations from the Originals that are
    still lying around, a stopped worker, a current adapter or a fresh encode.
    The envelope carries the sealed Clip/Unit order, piece counts, accounting,
    sound-end and exact-check facts, the Day Box and the actual ordered join
    partition used by the build.
    """

    rule_version: str
    route: str
    clip_order: Tuple[str, ...]
    unit_order: Tuple[Dict[str, object], ...]
    pieces: Tuple[Dict[str, object], ...]
    observed_sources: Tuple[Dict[str, object], ...]
    admitted_coverage: Dict[str, object]
    picture_timing: Dict[str, object]
    sound_end_facts: Dict[str, object]
    exact_checks: Dict[str, object]
    day_box: Optional[Tuple[int, int]]
    join_partition: Tuple[Tuple[int, ...], ...]
    groups_joined: int
    accounting: Dict[str, object]

    def to_dict(self) -> dict:
        return {
            "rule_version": self.rule_version,
            "route": self.route,
            "clip_order": list(self.clip_order),
            "unit_order": [dict(item) for item in self.unit_order],
            "pieces": [dict(item) for item in self.pieces],
            "observed_sources": [dict(item) for item in self.observed_sources],
            "admitted_coverage": dict(self.admitted_coverage),
            "picture_timing": dict(self.picture_timing),
            "sound_end_facts": dict(self.sound_end_facts),
            "exact_checks": dict(self.exact_checks),
            "day_box": (
                [int(self.day_box[0]), int(self.day_box[1])]
                if self.day_box is not None
                else None
            ),
            "join_partition": [list(group) for group in self.join_partition],
            "groups_joined": int(self.groups_joined),
            "accounting": dict(self.accounting),
        }

    @classmethod
    def from_dict(cls, data) -> "ProofEnvelope":
        if not isinstance(data, dict):
            raise PromotionRecordError("a proof envelope is not an object")
        rule_version = data.get("rule_version")
        if rule_version != PROOF_RULE_VERSION:
            raise PromotionRecordError(
                "the promotion proof rule version is not supported"
            )
        route = data.get("route")
        if route not in ("FIXED", "MERGED"):
            raise PromotionRecordError("the promotion proof route is not usable")
        clip_order = data.get("clip_order")
        if (
            not isinstance(clip_order, list)
            or not clip_order
            or any(not _safe_relative(item) for item in clip_order)
        ):
            raise PromotionRecordError(
                "the promotion proof does not bind its Clip order"
            )
        unit_order = data.get("unit_order")
        observed_sources = data.get("observed_sources")
        if not isinstance(unit_order, list) or not all(
            isinstance(item, dict) for item in unit_order
        ):
            raise PromotionRecordError(
                "the promotion proof does not bind its Unit order"
            )
        if not isinstance(observed_sources, list) or not all(
            isinstance(item, dict) for item in observed_sources
        ):
            raise PromotionRecordError(
                "the promotion proof does not bind its observed sources"
            )
        raw_pieces = data.get("pieces")
        if not isinstance(raw_pieces, list) or not raw_pieces:
            raise PromotionRecordError("the promotion proof does not bind its pieces")
        pieces: List[Dict[str, object]] = []
        for item in raw_pieces:
            if not isinstance(item, dict):
                raise PromotionRecordError(
                    "a promotion proof piece is not an object"
                )
            pictures = item.get("pictures")
            passed = item.get("passed", True)
            if (
                isinstance(pictures, bool)
                or not isinstance(pictures, int)
                or pictures < 0
                or not isinstance(passed, bool)
            ):
                raise PromotionRecordError(
                    "a promotion proof piece has unusable picture facts"
                )
            pieces.append({"pictures": pictures, "passed": passed})
        for key in (
            "admitted_coverage",
            "picture_timing",
            "sound_end_facts",
            "exact_checks",
            "accounting",
        ):
            if not isinstance(data.get(key), dict):
                raise PromotionRecordError(
                    f"the promotion proof does not bind {key}"
                )
        raw_box = data.get("day_box")
        day_box: Optional[Tuple[int, int]] = None
        if raw_box is not None:
            if (
                not isinstance(raw_box, (list, tuple))
                or len(raw_box) != 2
                or any(
                    isinstance(value, bool)
                    or not isinstance(value, int)
                    or value <= 0
                    for value in raw_box
                )
            ):
                raise PromotionRecordError(
                    "the promotion proof Day Box is malformed"
                )
            day_box = (int(raw_box[0]), int(raw_box[1]))
        raw_partition = data.get("join_partition")
        if not isinstance(raw_partition, list) or not raw_partition:
            raise PromotionRecordError(
                "the promotion proof does not bind its ordered join partition"
            )
        partition: List[Tuple[int, ...]] = []
        for group in raw_partition:
            if not isinstance(group, list) or any(
                isinstance(index, bool)
                or not isinstance(index, int)
                or index < 0
                for index in group
            ):
                raise PromotionRecordError(
                    "the promotion proof join partition is malformed"
                )
            partition.append(tuple(group))
        flattened = tuple(index for group in partition for index in group)
        if flattened != tuple(range(len(pieces))):
            raise PromotionRecordError(
                "the promotion proof join partition does not cover the sealed "
                "units in order"
            )
        groups_joined = data.get("groups_joined")
        if (
            isinstance(groups_joined, bool)
            or not isinstance(groups_joined, int)
            or groups_joined != len(partition)
        ):
            raise PromotionRecordError(
                "the promotion proof group count does not match its partition"
            )
        return cls(
            rule_version=rule_version,
            route=route,
            clip_order=tuple(_normalize_relative(item) for item in clip_order),
            unit_order=tuple(dict(item) for item in unit_order),
            pieces=tuple(pieces),
            observed_sources=tuple(dict(item) for item in observed_sources),
            admitted_coverage=dict(data["admitted_coverage"]),
            picture_timing=dict(data["picture_timing"]),
            sound_end_facts=dict(data["sound_end_facts"]),
            exact_checks=dict(data["exact_checks"]),
            day_box=day_box,
            join_partition=tuple(partition),
            groups_joined=groups_joined,
            accounting=dict(data["accounting"]),
        )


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
    record_version: int = 1
    group_name: str = ""
    source_folders: Tuple[FolderScope, ...] = ()
    closeout_folders: Tuple[FolderScope, ...] = ()
    proof: Optional[ProofEnvelope] = None
    final_identity: Optional[Dict[str, object]] = None
    note_outcome: Dict[str, object] = field(default_factory=dict)
    merge_roles: Dict[str, object] = field(default_factory=dict)
    proof_artifacts: Tuple[str, ...] = ()
    recording_day: str = ""

    def to_dict(self) -> dict:
        note_outcome = dict(self.note_outcome) if self.note_outcome else {
            "kind": self.record_kind,
            "destination": self.destination,
            "detail": self.record_detail,
            "auxiliary_records": [list(item) for item in self.auxiliary_records],
        }
        return {
            "record_version": int(self.record_version),
            "token": self.token,
            "person": self.person,
            "group_name": self.group_name or self.person,
            "recording_day": self.recording_day,
            "staged_relative": self.staged_relative,
            "destination": self.destination,
            "staged_identity": dict(self.staged_identity),
            "final_identity": dict(
                self.final_identity
                if self.final_identity is not None
                else self.staged_identity
            ),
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
            "source_folders": [item.to_dict() for item in self.source_folders],
            "closeout_folders": [item.to_dict() for item in self.closeout_folders],
            "proof": self.proof.to_dict() if self.proof is not None else None,
            "note_outcome": note_outcome,
            "merge_roles": dict(self.merge_roles),
            "proof_artifacts": list(self.proof_artifacts),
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
            record_version = int(data.get("record_version", 1))
        except (TypeError, ValueError) as error:
            raise PromotionRecordError(
                "a promotion record's Day Folder identity is malformed"
            ) from error
        if device == 0 and inode == 0:
            raise PromotionRecordError(
                "a promotion record does not bind its Day Folder identity"
            )
        if record_version not in (1, PROMOTION_RECORD_VERSION):
            raise PromotionRecordError(
                "a promotion record has an unknown record version"
            )
        raw_sources = data.get("source_folders", [])
        if not isinstance(raw_sources, list):
            raise PromotionRecordError(
                "a promotion record's source folder scopes are malformed"
            )
        sources = tuple(FolderScope.from_dict(item) for item in raw_sources)
        raw_closeouts = data.get("closeout_folders", [])
        if not isinstance(raw_closeouts, list):
            raise PromotionRecordError(
                "a promotion record's closeout folder scopes are malformed"
            )
        closeouts = tuple(FolderScope.from_dict(item) for item in raw_closeouts)
        raw_proof = data.get("proof")
        proof: Optional[ProofEnvelope] = None
        if raw_proof is not None:
            proof = ProofEnvelope.from_dict(raw_proof)
        raw_final_identity = data.get("final_identity")
        final_identity: Optional[Dict[str, object]] = None
        if raw_final_identity is not None:
            if not _valid_identity(raw_final_identity):
                raise PromotionRecordError(
                    "a promotion record's final identity is incomplete"
                )
            final_identity = dict(raw_final_identity)
        raw_note = data.get("note_outcome")
        note_outcome: Dict[str, object] = {}
        if raw_note is not None:
            if not isinstance(raw_note, dict):
                raise PromotionRecordError(
                    "a promotion record's intended note outcome is malformed"
                )
            note_outcome = dict(raw_note)
        raw_merge = data.get("merge_roles", {})
        if not isinstance(raw_merge, dict):
            raise PromotionRecordError(
                "a promotion record's merge roles are malformed"
            )
        merge_roles = _validate_merge_roles(raw_merge)
        raw_artifacts = data.get("proof_artifacts", [])
        if not isinstance(raw_artifacts, list) or any(
            not _safe_relative(item) for item in raw_artifacts
        ):
            raise PromotionRecordError(
                "a promotion record's proof artifacts are malformed"
            )
        group_name = data.get("group_name", person)
        recording_day = data.get("recording_day", "")
        if not isinstance(recording_day, str):
            raise PromotionRecordError(
                "a promotion record's recording day is malformed"
            )
        if record_version >= PROMOTION_RECORD_VERSION:
            if not recording_day:
                raise PromotionRecordError(
                    "a guarded promotion record does not bind its recording day"
                )
            if not _safe_name(group_name):
                raise PromotionRecordError(
                    "a guarded promotion record has no exact group name"
                )
            if not sources:
                raise PromotionRecordError(
                    "a guarded promotion record does not bind its source scopes"
                )
            if not closeouts:
                raise PromotionRecordError(
                    "a guarded promotion record does not bind its closeout scopes"
                )
            if proof is None:
                raise PromotionRecordError(
                    "a guarded promotion record does not bind immutable proof facts"
                )
            if proof.route != record_kind:
                raise PromotionRecordError(
                    "a guarded promotion record's proof route disagrees with its result kind"
                )
            if final_identity is None:
                raise PromotionRecordError(
                    "a guarded promotion record does not bind its final identity"
                )
            if not _identity_matches_strict(final_identity, staged_identity):
                raise PromotionRecordError(
                    "a guarded promotion record's final identity does not match its staged identity"
                )
            expected_note = {
                "kind": record_kind,
                "destination": destination,
                "detail": record_detail,
            }
            if (
                not note_outcome
                or note_outcome.get("kind") != expected_note["kind"]
                or note_outcome.get("destination") != expected_note["destination"]
                or note_outcome.get("detail") != expected_note["detail"]
            ):
                raise PromotionRecordError(
                    "a guarded promotion record's intended note outcome disagrees with its result"
                )
        elif proof is not None or sources or closeouts or merge_roles:
            raise PromotionRecordError(
                "a legacy promotion record cannot carry guarded proof or scopes"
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
            record_version=record_version,
            group_name=str(group_name or person),
            source_folders=sources,
            closeout_folders=closeouts,
            proof=proof,
            final_identity=final_identity,
            note_outcome=note_outcome
            or {
                "kind": record_kind,
                "destination": destination,
                "detail": record_detail,
                "auxiliary_records": [list(item) for item in auxiliary],
            },
            merge_roles=merge_roles,
            proof_artifacts=tuple(
                _normalize_relative(item) for item in raw_artifacts
            ),
            recording_day=recording_day,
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
    disposal_pending: bool = False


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
    pending_disposal: Tuple[Tuple[str, str], ...] = ()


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


def _identity_matches_strict(first, second) -> bool:
    if not _valid_identity(first) or not _valid_identity(second):
        return False
    return all(first.get(key) == second.get(key) for key in _IDENTITY_KEYS) and (
        first.get("sha256") == second.get("sha256")
    )


def _validate_merge_roles(data) -> Dict[str, object]:
    if not isinstance(data, dict):
        raise PromotionRecordError("the merge roles are not an object")
    roles: Dict[str, object] = {}
    if "prior_result" in data and data.get("prior_result") is not None:
        prior = OriginalBinding.from_dict(data["prior_result"])
        roles["prior_result"] = prior.to_dict()
    if "prior_note" in data and data.get("prior_note") is not None:
        prior_note = data["prior_note"]
        if not isinstance(prior_note, dict):
            raise PromotionRecordError("the prior note role is not an object")
        kind = prior_note.get("kind")
        path = prior_note.get("path")
        detail = prior_note.get("detail", "")
        if (
            kind not in ("FIXED", "MERGED")
            or not isinstance(path, str)
            or not path
            or not isinstance(detail, str)
        ):
            raise PromotionRecordError("the prior note role is malformed")
        roles["prior_note"] = {
            "kind": kind,
            "path": _normalize_relative(path),
            "detail": detail,
        }
    for key, value in data.items():
        if key not in ("prior_result", "prior_note"):
            roles[key] = value
    return roles


def _folder_identity_key(path: str) -> str:
    """Return a stable physical identity key for a local folder."""
    try:
        from .folder_lease import folder_identity

        identity = folder_identity(path)
        return identity.key()
    except Exception:
        try:
            info = os.stat(path)
        except OSError as stat_error:
            raise PromotionRecordError(
                f"the folder '{path}' physical identity could not be read: {stat_error}"
            ) from stat_error
        if not stat_module.S_ISDIR(info.st_mode):
            raise PromotionRecordError(f"'{path}' is not a folder")
        return f"stat:{int(info.st_dev)}:{int(info.st_ino)}"


def _folder_scope_relative(day_folder: str, folder: str) -> str:
    base = os.path.abspath(day_folder)
    absolute = (
        os.path.abspath(folder)
        if os.path.isabs(str(folder))
        else os.path.abspath(os.path.join(base, str(folder)))
    )
    try:
        relative = os.path.relpath(absolute, base).replace(os.sep, "/")
    except ValueError as error:
        raise PromotionRecordError(
            "a promotion folder scope is not inside this Day Folder"
        ) from error
    if relative in (".", ""):
        return "."
    if relative == ".." or relative.startswith("../"):
        raise PromotionRecordError(
            "a promotion folder scope is not inside this Day Folder"
        )
    if not _safe_relative(relative):
        raise PromotionRecordError("a promotion folder scope is not safe")
    return relative


def _make_folder_scope(day_folder: str, folder: str) -> Optional[FolderScope]:
    relative = _folder_scope_relative(day_folder, folder)
    if relative == ".":
        return None
    absolute = (
        os.path.abspath(folder)
        if os.path.isabs(str(folder))
        else os.path.abspath(os.path.join(os.path.abspath(day_folder), relative))
    )
    if not os.path.isdir(absolute):
        raise PromotionRecordError(
            f"the promotion folder scope '{relative}' is not an existing folder"
        )
    return FolderScope(
        relative_path=relative,
        identity_key=_folder_identity_key(absolute),
    )


def _collect_folder_scopes(
    day_folder: str,
    folder_paths: Iterable[str],
    bindings: Sequence[OriginalBinding],
    staged_relative: Optional[str] = None,
    include_person: str = "",
) -> Tuple[FolderScope, ...]:
    base = os.path.abspath(day_folder)
    relatives: List[str] = []
    seen = set()

    def add(path_value: str) -> None:
        if not path_value:
            return
        relative = _folder_scope_relative(base, path_value)
        if relative == ".":
            return
        if relative not in seen:
            seen.add(relative)
            relatives.append(relative)

    if include_person:
        person_path = os.path.join(base, include_person)
        if os.path.isdir(person_path):
            add(person_path)
    for folder in folder_paths:
        add(str(folder))
    for binding in bindings:
        parent = os.path.dirname(
            os.path.join(base, *binding.relative_path.split("/"))
        )
        add(parent)
    if staged_relative:
        parent = os.path.dirname(os.path.join(base, *staged_relative.split("/")))
        add(parent)
    scopes = []
    for relative in sorted(relatives):
        scope = _make_folder_scope(base, relative)
        if scope is not None:
            scopes.append(scope)
    return tuple(scopes)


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
        key = relative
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


def relative_names_alias(first: str, second: str) -> bool:
    """True when each relative path segment names the same platform entry."""
    left = str(first).replace("\\", "/").split("/")
    right = str(second).replace("\\", "/").split("/")
    if len(left) != len(right):
        return False
    for one, other in zip(left, right):
        try:
            if not names_alias(one, other):
                return False
        except OSError:
            return False
    return True


def match_frozen_binding(
    bindings: Sequence["OriginalBinding"],
    day_folder: str,
    relative: str,
    absolute_path: str = "",
) -> Optional["OriginalBinding"]:
    """Return the frozen binding naming *relative*, or None when unproved.

    Exact spelling always wins, so distinct case-sensitive siblings remain
    distinct.  A case-only alias is accepted only in an ordinary
    case-insensitive folder and only when the opened file's physical identity
    matches the frozen binding; generic case folding never conflates names.
    """
    normalized = str(relative).replace("\\", "/")
    for binding in bindings:
        if binding.relative_path == normalized:
            return binding
    absolute = os.path.abspath(
        absolute_path
        or os.path.join(day_folder, *normalized.split("/"))
    )
    parent = os.path.dirname(absolute)
    try:
        if directory_is_case_sensitive(parent):
            return None
    except Exception:
        return None
    current = file_content_identity(absolute)
    if current is None:
        return None
    for binding in bindings:
        if not relative_names_alias(binding.relative_path, normalized):
            continue
        if identity_matches(binding.identity, current):
            return binding
    return None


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
    group_name: Optional[str] = None,
    source_folders: Sequence[str] = (),
    closeout_folders: Sequence[str] = (),
    proof: Optional[object] = None,
    final_identity: Optional[Mapping[str, object]] = None,
    note_outcome: Optional[Mapping[str, object]] = None,
    merge_roles: Optional[Mapping[str, object]] = None,
    proof_artifacts: Sequence[str] = (),
) -> PromotionRecord:
    """Build and validate the durable record for one intended promotion.

    Supplying guarded proof/scopes creates a version-2 record.  Older callers
    that only bind paths and identities still create a legacy version-1 record.
    """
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
    from .day_folders import recording_day_from_folder_name

    folder_day = recording_day_from_folder_name(os.path.basename(folder))
    recording_day = folder_day.isoformat() if folder_day is not None else ""
    parsed_destination = clip_names.read_clip_name(destination)
    if (
        folder_day is not None
        and parsed_destination is not None
        and parsed_destination.date != folder_day
    ):
        raise PromotionRecordError(
            "the destination date does not match this Day Folder's recording day"
        )

    proof_envelope: Optional[ProofEnvelope] = None
    if proof is not None:
        proof_envelope = (
            proof if isinstance(proof, ProofEnvelope) else ProofEnvelope.from_dict(proof)
        )
        if proof_envelope.route != record_kind:
            raise PromotionRecordError(
                "the proof route disagrees with the completion kind"
            )
    guarded = bool(
        proof_envelope is not None
        or group_name is not None
        or source_folders
        or closeout_folders
        or note_outcome is not None
        or merge_roles
        or final_identity is not None
    )
    if guarded and proof_envelope is None:
        raise PromotionRecordError(
            "a guarded promotion record requires its immutable proof facts"
        )
    record_version = PROMOTION_RECORD_VERSION if guarded else 1
    resolved_group = group_name if group_name is not None else person
    if guarded and not _safe_name(resolved_group):
        raise PromotionRecordError(
            "the exact Cleanup Group name is not usable for a record"
        )
    sources = ()
    closeouts = ()
    normalized_final: Optional[Dict[str, object]] = None
    normalized_note: Dict[str, object] = {}
    normalized_roles: Dict[str, object] = {}
    artifacts: Tuple[str, ...] = ()
    if guarded:
        if not recording_day:
            raise PromotionRecordError(
                "a guarded promotion requires an exact Recording Day folder"
            )
        source_paths = [str(item) for item in source_folders]
        closeout_paths = [str(item) for item in closeout_folders]
        sources = _collect_folder_scopes(
            folder,
            source_paths,
            bindings + preserved_bindings,
            staged_relative=staged_relative,
        )
        closeouts = _collect_folder_scopes(
            folder,
            closeout_paths or source_paths,
            bindings + preserved_bindings,
            staged_relative=staged_relative,
            include_person=person,
        )
        if not sources:
            # The staged artifact's folder is always a real source scope.
            fallback = _make_folder_scope(
                folder, os.path.dirname(os.path.join(folder, staged_relative))
            )
            if fallback is not None:
                sources = (fallback,)
        if not sources or not closeouts:
            raise PromotionRecordError(
                "the guarded promotion folder scopes could not be bound"
            )
        if final_identity is None:
            normalized_final = dict(staged_identity)
        else:
            if not _valid_identity(final_identity):
                raise PromotionRecordError(
                    "the final identity for the promotion is incomplete"
                )
            normalized_final = dict(final_identity)
            if not _identity_matches_strict(normalized_final, staged_identity):
                raise PromotionRecordError(
                    "the final identity does not match the staged artifact identity"
                )
        if note_outcome is None:
            normalized_note = {
                "kind": record_kind,
                "destination": destination,
                "detail": str(record_detail),
                "auxiliary_records": [
                    [str(kind), str(path), str(detail)]
                    for kind, path, detail in auxiliary_records
                ],
            }
        else:
            if not isinstance(note_outcome, Mapping):
                raise PromotionRecordError(
                    "the intended note outcome is not an object"
                )
            normalized_note = dict(note_outcome)
            if (
                normalized_note.get("kind") != record_kind
                or normalized_note.get("destination") != destination
                or normalized_note.get("detail") != str(record_detail)
            ):
                raise PromotionRecordError(
                    "the intended note outcome disagrees with the promotion kind or destination"
                )
        if merge_roles is not None:
            normalized_roles = _validate_merge_roles(dict(merge_roles))
        normalized_artifacts = [staged_relative]
        for item in proof_artifacts:
            relative = _relative_to_day_folder(folder, os.path.join(folder, str(item)))
            if relative not in normalized_artifacts:
                normalized_artifacts.append(relative)
        artifacts = tuple(normalized_artifacts)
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
        record_version=record_version,
        group_name=resolved_group,
        source_folders=sources,
        closeout_folders=closeouts,
        proof=proof_envelope,
        final_identity=normalized_final,
        note_outcome=normalized_note
        or {
            "kind": record_kind,
            "destination": destination,
            "detail": str(record_detail),
            "auxiliary_records": [
                [str(kind), str(path), str(detail)]
                for kind, path, detail in auxiliary_records
            ],
        },
        merge_roles=normalized_roles,
        proof_artifacts=artifacts,
        recording_day=recording_day,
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
    if data.get("version") not in SUPPORTED_LEDGER_VERSIONS:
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


def ledger_owned_paths(day_folder: str) -> Tuple[str, ...]:
    """Return relative paths that remain owned by durable promotion records."""
    records, _problem = read_promotion_ledger(day_folder)
    if not records:
        return ()
    owned: List[str] = []
    seen = set()
    for record in records:
        candidates = [record.staged_relative, *record.proof_artifacts]
        for relative in candidates:
            if relative and relative not in seen:
                seen.add(relative)
                owned.append(relative)
    return tuple(owned)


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


@contextlib.contextmanager
def _topology_guard(scope):
    if scope is None:
        yield
        return
    topology = getattr(scope, "topology", None)
    if topology is None:
        yield
        return
    with topology():
        yield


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
        scope=None,
        prove_final: Callable[[str, PromotionRecord], Optional[str]],
        record_outcome: Callable[[PromotionRecord], None],
        recycle: Callable[[str], None],
        dispose_folder: Optional[Callable[[str, str], None]] = None,
        retire_prior_note: Optional[Callable[[PromotionRecord], None]] = None,
        check_guards: Optional[Callable[[str], Optional[str]]] = None,
        move_no_replace: Optional[Callable[[str, str], None]] = None,
        file_identity: Callable[[str], Optional[dict]] = file_content_identity,
    ) -> None:
        self.day_folder = os.path.abspath(day_folder)
        self.guard = guard
        self.scope = scope
        self.prove_final = prove_final
        self.record_outcome = record_outcome
        self.recycle = recycle
        self.dispose_folder = dispose_folder
        self.retire_prior_note = retire_prior_note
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
        group_name: Optional[str] = None,
        source_folders: Sequence[str] = (),
        closeout_folders: Sequence[str] = (),
        proof: Optional[object] = None,
        final_identity: Optional[Mapping[str, object]] = None,
        note_outcome: Optional[Mapping[str, object]] = None,
        merge_roles: Optional[Mapping[str, object]] = None,
        proof_artifacts: Sequence[str] = (),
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
                group_name=group_name,
                source_folders=source_folders,
                closeout_folders=closeout_folders,
                proof=proof,
                final_identity=final_identity,
                note_outcome=note_outcome,
                merge_roles=merge_roles,
                proof_artifacts=proof_artifacts,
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
        group_name: Optional[str],
        source_folders: Sequence[str],
        closeout_folders: Sequence[str],
        proof: Optional[object],
        final_identity: Optional[Mapping[str, object]],
        note_outcome: Optional[Mapping[str, object]],
        merge_roles: Optional[Mapping[str, object]],
        proof_artifacts: Sequence[str],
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
                group_name=group_name,
                source_folders=source_folders,
                closeout_folders=closeout_folders,
                proof=proof,
                final_identity=final_identity,
                note_outcome=note_outcome,
                merge_roles=merge_roles,
                proof_artifacts=proof_artifacts,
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
        scope_problem = self._scope_problem(record)
        guard_problem = guard_problem or scope_problem
        if guard_problem:
            return PublicationResult(
                status="refused",
                reason=guard_problem,
                record=record,
                final_path=final_path,
            )
        prior_problem = self._prior_roles_problem(record)
        if prior_problem:
            return PublicationResult(
                status="refused",
                reason=prior_problem,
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
                with _topology_guard(self.scope):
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
            guard_problem = guard_problem or self._scope_problem(record)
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
        guard_problem = guard_problem or self._scope_problem(record)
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
                disposal_pending=True,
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
            if os.path.exists(path):
                failure = (
                    "an authorized Original is still on disk after recycling, so "
                    "the record is kept for recovery"
                )
                break
            disposed.append(path)

        if not failure:
            prior = record.merge_roles.get("prior_result")
            if isinstance(prior, dict):
                prior_binding = OriginalBinding.from_dict(prior)
                prior_path = _exact_path(self.day_folder, prior_binding.relative_path)
                if prior_path is not None:
                    current = self.file_identity(prior_path)
                    if current is None or not identity_matches(
                        prior_binding.identity, current
                    ):
                        failure = (
                            "the prior recorded result changed identity before "
                            "disposal, so it was left in place"
                        )
                    else:
                        try:
                            self.recycle(prior_path)
                            if os.path.exists(prior_path):
                                failure = (
                                    "the prior recorded result is still on disk "
                                    "after recycling, so the record is kept for "
                                    "recovery"
                                )
                            else:
                                disposed.append(prior_path)
                        except Exception as error:
                            failure = (
                                f"the prior recorded result could not be recycled "
                                f"({error}), so the record is kept for recovery"
                            )
                elif os.path.lexists(
                    os.path.join(self.day_folder, *prior_binding.relative_path.split("/"))
                ):
                    failure = (
                        "the prior recorded result is present at an aliased path, "
                        "so it was left in place"
                    )

        if failure:
            return PublicationResult(
                status="published",
                reason=failure,
                record=record,
                final_path=final_path,
                outcome_recorded=True,
                disposed=tuple(disposed),
                disposal_pending=True,
            )
        remaining = check_originals(record, self.day_folder)
        if remaining.authorized or remaining.mismatched or remaining.late:
            return PublicationResult(
                status="published",
                reason="authorized Originals remain after disposition; the record is kept",
                record=record,
                final_path=final_path,
                outcome_recorded=True,
                disposed=tuple(disposed),
                disposal_pending=True,
            )

        if self.retire_prior_note is not None and record.merge_roles.get("prior_note"):
            try:
                self.retire_prior_note(record)
            except Exception as error:
                return PublicationResult(
                    status="published",
                    reason=(
                        f"the prior note mark could not be retired ({error}), so "
                        "the record is kept for recovery"
                    ),
                    record=record,
                    final_path=final_path,
                    outcome_recorded=True,
                    disposed=tuple(disposed),
                    disposal_pending=True,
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

    def _scope_problem(self, record: PromotionRecord) -> str:
        if self.scope is None:
            return (
                "recording safety could not be verified because no scoped "
                "finish guard is held"
            )
        verify = getattr(self.scope, "verify", None)
        if verify is None:
            return ""
        try:
            problem = verify()
        except Exception as error:
            return f"recording safety could not be verified ({error})"
        return str(problem) if problem else ""

    def _prior_roles_problem(self, record: PromotionRecord) -> str:
        prior = record.merge_roles.get("prior_result")
        if not isinstance(prior, dict):
            return ""
        binding = OriginalBinding.from_dict(prior)
        path = _exact_path(self.day_folder, binding.relative_path)
        if path is None:
            return (
                "the prior recorded result is missing or is not the exact bound "
                "file, so nothing was moved"
            )
        current = self.file_identity(path)
        if current is None or not identity_matches(binding.identity, current):
            return (
                "the prior recorded result no longer matches its bound identity, "
                "so nothing was moved"
            )
        return ""

    def _rollback_if_ours(
        self,
        staged_path: str,
        final_path: str,
        record: PromotionRecord,
    ) -> bool:
        """Move back only the exact artifact this attempt moved under renewed proof."""
        if self._check_guards("rolling back an owned day file", record):
            return False
        if self._scope_problem(record):
            return False
        if not os.path.exists(final_path):
            return False
        current = self.file_identity(final_path)
        if current is None or not identity_matches(record.staged_identity, current):
            return False
        if os.path.lexists(staged_path):
            return False
        try:
            with _topology_guard(self.scope):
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


def _recording_error_reason(action: str, error: Exception) -> str:
    try:
        from . import recording_exclusion
    except Exception:
        return (
            f"{action} was deferred because recording safety could not be "
            f"verified ({error})"
        )
    if isinstance(error, recording_exclusion.RecordingInputBusy):
        return (
            f"{action} was deferred because an input Clip is still open for "
            "writing or cannot be protected against a writer"
        )
    if isinstance(error, recording_exclusion.RecordingExclusionBusy):
        return (
            f"{action} was deferred because a recorder is starting or still "
            "writing a protected folder"
        )
    return (
        f"{action} was deferred because recording safety could not be verified "
        f"({error})"
    )


def _scope_verify_problem(scope) -> str:
    if scope is None:
        return ""
    verify = getattr(scope, "verify", None)
    if verify is None:
        return ""
    try:
        problem = verify()
    except Exception as error:
        return f"recording safety could not be verified ({error})"
    return str(problem) if problem else ""


def _guard_call(check_guards, action: str, record) -> str:
    if check_guards is None:
        return ""
    try:
        try:
            problem = check_guards(action, record)
        except TypeError:
            problem = check_guards(action)
    except Exception as error:
        return f"the live recording guard could not be checked ({error})"
    return str(problem) if problem else ""


@contextlib.contextmanager
def _scope_context(scope_cm):
    if scope_cm is None:
        yield None
        return
    if hasattr(scope_cm, "__enter__"):
        with scope_cm as value:
            yield value
        return
    try:
        yield scope_cm
    finally:
        release = getattr(scope_cm, "release", None)
        if release is not None:
            try:
                release()
            except Exception:
                pass


def _prior_roles_problem(
    folder: str,
    record: PromotionRecord,
    *,
    recycled_paths: Iterable[str] = (),
) -> str:
    roles = record.merge_roles
    if not isinstance(roles, dict):
        return "the promotion merge roles are malformed"
    prior = roles.get("prior_result")
    if prior is None:
        return ""
    if not isinstance(prior, dict):
        return "the promotion prior result role is malformed"
    try:
        binding = OriginalBinding.from_dict(prior)
    except PromotionRecordError as error:
        return str(error)
    path = _exact_path(folder, binding.relative_path)
    if path is None:
        if _normalize_relative(binding.relative_path) in {
            _normalize_relative(item) for item in recycled_paths
        }:
            return ""
        return (
            "the prior recorded result is missing or not at its exact bound "
            "path, so nothing was replaced or disposed of"
        )
    current = file_content_identity(path)
    if current is None or not identity_matches(binding.identity, current):
        return (
            "the prior recorded result no longer matches its bound identity, so "
            "nothing was replaced or disposed of"
        )
    return ""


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
    acquire_scope: Optional[Callable[[PromotionRecord], object]] = None,
    move_no_replace: Optional[Callable[[str, str], None]] = None,
    retire_prior_note: Optional[Callable[[PromotionRecord], None]] = None,
) -> PromotionRecoveryResult:
    """Reconcile interrupted promotions under their bound scopes and proof."""
    folder = os.path.abspath(day_folder)
    move = move_no_replace or default_move_no_replace
    done = {item.replace("\\", "/") for item in done_paths}
    recycled = {_normalize_relative(item) for item in recycled_paths}
    records, ledger_problem = read_promotion_ledger(folder)
    if records is None:
        reason = (
            "the promotion records cannot be read safely, so nothing was "
            f"changed: {ledger_problem}"
        )
        return PromotionRecoveryResult(fatal=reason, messages=(reason,))

    top_files = _top_person_part_files(folder)
    record_destinations = {record.destination for record in records}
    person_reasons: Dict[str, str] = {}
    holds: Dict[str, str] = {}
    failed_order: List[str] = []
    pending_disposal: List[Tuple[str, str]] = []

    def hold(person: str, path: str, reason: str) -> None:
        _add_hold(holds, person_reasons, path, person, reason)
        if person and person not in failed_order:
            failed_order.append(person)

    def hold_record_paths(record: PromotionRecord, reason: str) -> None:
        hold(record.person, record.destination, reason)
        for original in tuple(record.originals) + tuple(record.preserved_originals):
            holds.setdefault(original.relative_path, reason)
        for artifact in record.proof_artifacts:
            holds.setdefault(artifact, reason)

    if not records and not hardware_only:
        return PromotionRecoveryResult()

    handled: List[str] = []
    messages: List[str] = []
    changed = False

    with _guarded(guard, "reconciling hardware promotion records") as permitted:
        if not permitted:
            for record in records:
                hold_record_paths(
                    record,
                    "the protected mutation guard was not available, so the "
                    "interrupted promotion was left untouched",
                )
            return PromotionRecoveryResult(
                failed=tuple(
                    (person, person_reasons[person])
                    for person in failed_order
                    if person not in handled
                ),
                holds_by_path=tuple(holds.items()),
                records_remaining=len(records),
            )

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
                hold_record_paths(record, folder_problem)
                continue
            if record.person in duplicate_persons:
                hold_record_paths(
                    record,
                    "two promotion records claim this exact group, so it is "
                    "ambiguous which result is authorized",
                )
                continue
            if record.token in duplicate_destinations:
                hold_record_paths(
                    record,
                    f'two promotion records claim one destination slot '
                    f'"{record.destination}", so neither was applied',
                )
                continue
            guarded = record.record_version >= PROMOTION_RECORD_VERSION

            scope_cm = None
            if guarded and acquire_scope is None:
                hold_record_paths(
                    record,
                    "the guarded promotion's bound recording scope cannot be "
                    "re-established, so its files and paths were held",
                )
                continue
            if acquire_scope is not None:
                try:
                    scope_cm = acquire_scope(record)
                except Exception as error:
                    reason = _recording_error_reason(
                        "recovering an interrupted promotion", error
                    )
                    hold_record_paths(record, reason)
                    continue
            try:
                with _scope_context(scope_cm) as scope:
                    scope_problem = _scope_verify_problem(scope)
                    if acquire_scope is not None and not scope_problem:
                        scope_problem = _guard_call(
                            check_guards,
                            "recovering an interrupted promotion",
                            record,
                        )
                    if scope_problem:
                        hold_record_paths(record, scope_problem)
                        continue

                    claim_kind, claim_path = find_destination_claim(
                        folder,
                        record.destination,
                        case_sensitive=record.destination_case_sensitive,
                    )
                    if claim_kind == "alias":
                        alias_name = os.path.basename(claim_path or "")
                        reason = (
                            f'the final file "{alias_name}" differs in letter case '
                            f'from the recorded destination "{record.destination}", '
                            "so it is held as a conflicting destination claim"
                        )
                        hold(record.person, alias_name, reason)
                        hold(record.person, record.destination, reason)
                        continue

                    final_path = claim_path or ""
                    if claim_kind == "":
                        staged_path = _staged_path(folder, record)
                        staged_ok = False
                        if staged_path is not None:
                            current = file_content_identity(staged_path)
                            staged_ok = bool(
                                current is not None
                                and identity_matches(record.staged_identity, current)
                            )
                        if not (guarded and record.proof is not None and staged_ok):
                            if staged_path is not None and staged_ok:
                                reason = (
                                    "the promotion was interrupted before the move: "
                                    "its staged artifact is still uncommitted "
                                    "scratch, so it was not moved, adopted or "
                                    "reused as proof"
                                )
                            elif staged_path is not None:
                                reason = (
                                    "the staged artifact no longer matches the "
                                    "promotion record, so it was left untouched"
                                )
                            else:
                                reason = (
                                    "neither the recorded final file nor the "
                                    "staged artifact is present, so the interrupted "
                                    "promotion cannot be resolved safely"
                                )
                            hold_record_paths(record, reason)
                            continue
                        if guarded:
                            prior_problem = _prior_roles_problem(folder, record)
                            if prior_problem:
                                hold_record_paths(record, prior_problem)
                                continue
                            state = check_originals(record, folder)
                            if not state.clean:
                                hold_record_paths(
                                    record,
                                    "the frozen Original set changed before the "
                                    "deferred move, so nothing was moved",
                                )
                                continue
                            target = os.path.join(folder, record.destination)
                            try:
                                topology = getattr(scope, "topology", None)
                                if topology is not None:
                                    with topology():
                                        move(staged_path, target)
                                else:
                                    move(staged_path, target)
                            except FileExistsError:
                                hold_record_paths(
                                    record,
                                    f'its destination slot "{record.destination}" '
                                    "was taken before the move, so nothing was "
                                    "overwritten",
                                )
                                continue
                            except OSError as error:
                                hold_record_paths(
                                    record,
                                    f"the staged artifact could not be moved "
                                    f"({error}); it was left in place",
                                )
                                continue
                            final_path = target
                            changed = True
                        else:
                            hold_record_paths(
                                record,
                                "the promotion was interrupted before the move, so "
                                "nothing was moved or marked",
                            )
                            continue

                    current = (
                        file_content_identity(final_path) if final_path else None
                    )
                    expected_final = (
                        record.final_identity
                        if record.final_identity is not None
                        else record.staged_identity
                    )
                    if current is None or not identity_matches(
                        expected_final, current
                    ):
                        hold_record_paths(
                            record,
                            "the final file is not the exact artifact the "
                            "promotion record bound, so it was not adopted, "
                            "recorded or disposed of",
                        )
                        continue

                    if record.proof is None and guarded:
                        hold_record_paths(
                            record,
                            "the guarded promotion record has no immutable proof "
                            "facts, so its result and Originals were held",
                        )
                        continue
                    done_here = record.destination in done
                    recycled_here = recycled if done_here else set()
                    prior_problem = _prior_roles_problem(
                        folder, record, recycled_paths=recycled_here
                    )
                    if prior_problem:
                        hold_record_paths(record, prior_problem)
                        continue
                    state = check_originals(
                        record,
                        folder,
                        recycled_paths=recycled_here,
                        allow_missing_recycled=done_here,
                    )
                    if state.mismatched:
                        reason = (
                            "published; disposal pending because an authorized "
                            "Original no longer matches the promotion record, so "
                            "nothing was disposed of"
                            if done_here
                            else "an authorized Original no longer matches the "
                            "promotion record, so nothing was recorded or "
                            "disposed of"
                        )
                        if done_here:
                            pending_disposal.append((record.person, reason))
                        hold_record_paths(record, reason)
                        for rel in state.mismatched:
                            holds.setdefault(rel, "its identity changed")
                        for path in state.late:
                            holds.setdefault(
                                _normalize_relative(os.path.relpath(path, folder)),
                                "a late Original is not in the frozen authorized set",
                            )
                        continue
                    if state.late:
                        names = ", ".join(
                            os.path.basename(path) for path in state.late
                        )
                        reason = (
                            f"published; disposal pending because a late Original "
                            f"({names}) is not in the frozen authorized set"
                            if done_here
                            else f"a late Original ({names}) is not in the frozen "
                            "authorized set, so nothing was recorded or disposed of"
                        )
                        if done_here:
                            pending_disposal.append((record.person, reason))
                        hold_record_paths(record, reason)
                        for path in state.late:
                            holds.setdefault(
                                _normalize_relative(os.path.relpath(path, folder)),
                                reason,
                            )
                        continue
                    if state.missing:
                        reason = (
                            "published; disposal pending because an authorized "
                            "Original is missing, so Original membership cannot be "
                            "rechecked"
                            if done_here
                            else "an authorized Original is missing, so Original "
                            "membership cannot be rechecked and nothing was "
                            "disposed of"
                        )
                        if done_here:
                            pending_disposal.append((record.person, reason))
                        hold_record_paths(record, reason)
                        for rel in state.missing:
                            holds.setdefault(rel, reason)
                        continue

                    if (
                        done_here
                        and not state.authorized
                        and not record.merge_roles.get("prior_result")
                    ):
                        if dispose_folder is not None:
                            try:
                                dispose_folder(
                                    record.person,
                                    os.path.join(folder, record.person),
                                )
                            except Exception:
                                pass
                        try:
                            remove_promotion_record(folder, record.token)
                            changed = True
                        except PromotionRecordError as error:
                            hold_record_paths(
                                record,
                                "the finished promotion record could not be "
                                f"cleared: {error}",
                            )
                            continue
                        if record.person not in handled:
                            handled.append(record.person)
                        continue

                    guard_problem = _guard_call(
                        check_guards,
                        "recovering an interrupted promotion",
                        record,
                    ) or _scope_verify_problem(scope)
                    if guard_problem:
                        if done_here:
                            reason = (
                                "published; disposal pending because "
                                f"{guard_problem}"
                            )
                            pending_disposal.append((record.person, reason))
                            hold_record_paths(record, reason)
                        else:
                            hold_record_paths(record, guard_problem)
                        continue

                    try:
                        proof_problem = prove_final(final_path, record)
                    except Exception as error:
                        proof_problem = str(error)
                    if proof_problem:
                        base_reason = (
                            "the fresh final-name proof failed or was "
                            f"unavailable: {proof_problem}"
                        )
                        if done_here:
                            reason = (
                                "published; disposal pending because "
                                f"{base_reason}"
                            )
                            pending_disposal.append((record.person, reason))
                            hold_record_paths(record, reason)
                        else:
                            hold_record_paths(record, base_reason)
                        continue

                    after_proof = (
                        file_content_identity(final_path) if final_path else None
                    )
                    if after_proof is None or not identity_matches(
                        expected_final, after_proof
                    ):
                        base_reason = (
                            "the final file changed while it was being proved, so "
                            "nothing was recorded or disposed of"
                        )
                        if done_here:
                            reason = (
                                "published; disposal pending because "
                                f"{base_reason}"
                            )
                            pending_disposal.append((record.person, reason))
                            hold_record_paths(record, reason)
                        else:
                            hold_record_paths(record, base_reason)
                        continue

                    if not done_here:
                        try:
                            record_outcome(record)
                        except Exception as error:
                            hold_record_paths(
                                record,
                                "the durable completion record could not be "
                                f"written: {error}",
                            )
                            continue
                        changed = True

                    disposal_guard = _guard_call(
                        check_guards,
                        "disposing authorized Originals",
                        record,
                    ) or _scope_verify_problem(scope)
                    if disposal_guard:
                        reason = (
                            "published; disposal pending because "
                            f"{disposal_guard}"
                        )
                        hold_record_paths(record, reason)
                        pending_disposal.append((record.person, reason))
                        continue
                    before_dispose = check_originals(
                        record,
                        folder,
                        recycled_paths=recycled_here,
                        allow_missing_recycled=done_here,
                    )
                    if (
                        before_dispose.mismatched
                        or before_dispose.late
                        or before_dispose.missing
                    ):
                        reason = (
                            "published; disposal pending because the authorized "
                            "Original set changed before disposition, so no "
                            "Original was recycled"
                        )
                        hold_record_paths(record, reason)
                        pending_disposal.append((record.person, reason))
                        continue

                    disposed: List[str] = []
                    recycle_failed = ""
                    for path in before_dispose.authorized:
                        relative = _normalize_relative(
                            os.path.relpath(path, folder)
                        )
                        binding = next(
                            (
                                item
                                for item in record.originals
                                if item.relative_path == relative
                            ),
                            None,
                        )
                        current = file_content_identity(path)
                        if (
                            binding is None
                            or current is None
                            or not identity_matches(binding.identity, current)
                        ):
                            recycle_failed = (
                                "an authorized Original changed identity before "
                                "disposal, so it was left in place"
                            )
                            break
                        try:
                            recycle(path)
                        except Exception as error:
                            recycle_failed = (
                                "an authorized Original could not be recycled "
                                f"({error})"
                            )
                            break
                        disposed.append(path)
                        if os.path.exists(path):
                            recycle_failed = (
                                "an authorized Original is still on disk after "
                                "recycling"
                            )
                            break
                    if disposed:
                        changed = True
                    if recycle_failed:
                        reason = f"published; disposal pending because {recycle_failed}"
                        hold_record_paths(record, reason)
                        pending_disposal.append((record.person, reason))
                        continue

                    prior = record.merge_roles.get("prior_result")
                    if isinstance(prior, dict):
                        prior_binding = OriginalBinding.from_dict(prior)
                        prior_path = _exact_path(
                            folder, prior_binding.relative_path
                        )
                        if prior_path is not None:
                            current = file_content_identity(prior_path)
                            if current is None or not identity_matches(
                                prior_binding.identity, current
                            ):
                                reason = (
                                    "published; disposal pending because the prior "
                                    "recorded result changed identity before "
                                    "disposal"
                                )
                                hold_record_paths(record, reason)
                                pending_disposal.append((record.person, reason))
                                continue
                            try:
                                recycle(prior_path)
                                if os.path.exists(prior_path):
                                    reason = (
                                        "published; disposal pending because the "
                                        "prior recorded result is still on disk "
                                        "after recycling"
                                    )
                                    hold_record_paths(record, reason)
                                    pending_disposal.append((record.person, reason))
                                    continue
                                disposed.append(prior_path)
                                changed = True
                            except Exception as error:
                                reason = (
                                    "published; disposal pending because the prior "
                                    f"recorded result could not be recycled ({error})"
                                )
                                hold_record_paths(record, reason)
                                pending_disposal.append((record.person, reason))
                                continue
                        elif os.path.lexists(
                            os.path.join(
                                folder, *prior_binding.relative_path.split("/")
                            )
                        ):
                            reason = (
                                "published; disposal pending because the prior "
                                "recorded result is present at an aliased path"
                            )
                            hold_record_paths(record, reason)
                            pending_disposal.append((record.person, reason))
                            continue

                    remaining = check_originals(
                        record,
                        folder,
                        recycled_paths=recycled_here | set(
                            _normalize_relative(
                                os.path.relpath(path, folder)
                            )
                            for path in disposed
                            if os.path.dirname(os.path.abspath(path))
                            != os.path.abspath(folder)
                        ),
                        allow_missing_recycled=True,
                    )
                    if (
                        remaining.authorized
                        or remaining.mismatched
                        or remaining.late
                    ):
                        reason = (
                            "published; disposal pending because authorized "
                            "Originals remain after recovery; the promotion record "
                            "is kept"
                        )
                        hold_record_paths(record, reason)
                        pending_disposal.append((record.person, reason))
                        continue
                    if (
                        retire_prior_note is not None
                        and record.merge_roles.get("prior_note")
                    ):
                        try:
                            retire_prior_note(record)
                        except Exception as error:
                            reason = (
                                "published; disposal pending because the prior "
                                f"note mark could not be retired ({error})"
                            )
                            hold_record_paths(record, reason)
                            pending_disposal.append((record.person, reason))
                            continue
                    if dispose_folder is not None:
                        try:
                            dispose_folder(
                                record.person,
                                os.path.join(folder, record.person),
                            )
                        except Exception as error:
                            messages.append(
                                f"{record.person}: the emptied folder could not be "
                                f"closed out ({error}); the result stands."
                            )
                    try:
                        remove_promotion_record(folder, record.token)
                        changed = True
                    except PromotionRecordError as error:
                        hold_record_paths(
                            record,
                            "the finished promotion record could not be cleared: "
                            f"{error}",
                        )
                        continue
                    if record.person not in handled:
                        handled.append(record.person)
            except Exception as error:
                try:
                    from . import recording_exclusion

                    recording_error = isinstance(
                        error, recording_exclusion.RecordingExclusionUnavailable
                    )
                except Exception:
                    recording_error = False
                if recording_error:
                    reason = _recording_error_reason(
                        "recovering an interrupted promotion", error
                    )
                else:
                    reason = (
                        "the promotion recovery could not be completed safely: "
                        f"{error}"
                    )
                hold_record_paths(record, reason)
                continue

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
    failed_entries = tuple(
        (person, person_reasons[person])
        for person in failed_order
        if person not in handled
    )
    return PromotionRecoveryResult(
        handled_persons=tuple(handled),
        failed=failed_entries,
        messages=tuple(messages),
        changed=changed,
        holds_by_path=tuple(holds.items()),
        records_remaining=records_remaining,
        pending_disposal=tuple(pending_disposal),
    )
