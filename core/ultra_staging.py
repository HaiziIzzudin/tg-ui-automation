"""Independent Clip/Unit staging for one Cleanup Group.

This module owns only the disposable media work of one group attempt:

* a neutral, privately owned scratch tree inside the Day Folder on its own
  volume (never beside the source Originals);
* per-Clip read-only survey and serial healing results;
* per-Unit verification results (one copy/rebuild path for one Unit, or one
  verified Fixed Copy per Unit for a multi-Unit join);
* sealed Clip/Unit ordering and the actual normal or nested join partition;
* the staged, proved artifact and immutable facts for a fresh final-name proof.

It deliberately does not route commands, schedule groups, take recording locks,
touch durable promotion records, write the shared day note, move a result to
its final name or recycle an Original. Those steps belong to the guarded
publisher and the runtime tickets built around this seam.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import shutil
import tempfile
import threading
import uuid
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from . import cleanup_engine, clip_normalizer, promotion_record
from .cleanup_engine import (
    DAY_NOTE_NAME,
    NOTE_FIXED,
    NOTE_LOST,
    NOTE_MERGED,
    NOTE_UNREADABLE,
    STAGE_FIXED_COPY,
    STAGE_JOINED_DAY,
    DayCleanup,
    DayNote,
    DayLook,
    Failure,
    HealedClip,
    HealedPerson,
    NoteRecord,
    PersonResult,
    PreparedClip,
    StagedDay,
    TEMP_PREFIX,
    describe_tool_failure_outcome,
    exact_path_key,
    outcome_succeeded,
    parse_clip_name,
    say_plainly,
)
from .file_safety import file_content_identity, identity_matches, is_reparse_point


STAGING_ROOT_PREFIX = TEMP_PREFIX + "ultra-"
OWNER_MARKER_PREFIX = TEMP_PREFIX + "ultra-owner-"


class StagingRefused(Exception):
    """The attempt could not be planned or staged safely."""


class ScratchOwnershipError(StagingRefused):
    """A caller tried to remove or use another attempt's scratch."""


# ---------------------------------------------------------------------------
# Neutral, disjoint, privately owned scratch
# ---------------------------------------------------------------------------


def _norm(path: str) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _is_inside(root: str, path: str) -> bool:
    root_key = _norm(root)
    path_key = _norm(path)
    if path_key == root_key:
        return True
    if not path_key.startswith(root_key.rstrip("\\/") + os.sep):
        return False
    try:
        return os.path.commonpath([root_key, path_key]) == root_key
    except ValueError:
        return False


def _remove_path(path: str) -> None:
    """Remove *path* without following links or junctions."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    except OSError:
        return
    if os.path.islink(path) or is_reparse_point(info):
        try:
            os.unlink(path)
        except OSError:
            pass
        return
    if os.path.isdir(path):
        try:
            with os.scandir(path) as entries:
                children = [entry.path for entry in entries]
        except OSError:
            children = []
        for child in children:
            _remove_path(child)
        try:
            os.rmdir(path)
        except OSError:
            pass
        return
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    try:
        os.unlink(path)
    except OSError:
        try:
            shutil.rmtree(path, ignore_errors=True)
        except OSError:
            pass


def owned_scratch_marker_name(owner_id: str) -> str:
    return f"{OWNER_MARKER_PREFIX}{owner_id}.json"


class AttemptScratch:
    """One attempt's disjoint, privately owned neutral scratch root.

    The root is a top-level Day Folder directory whose name starts with the
    cleanup scratch prefix, so ordinary discovery and the promotion record's
    late-file scan already treat it as owned scratch while every real source
    folder and unrelated top-level file remains visible.  All artifacts below
    it keep the scratch prefix in their basename as well.
    """

    def __init__(self, day_folder: str, root: str, owner_id: str) -> None:
        self.day_folder = os.path.abspath(day_folder)
        self.root = os.path.abspath(root)
        self.owner_id = owner_id
        self._lock = threading.RLock()
        self._registered: set = set()

    @classmethod
    def create(
        cls,
        day_folder: str,
        *,
        run_token: str,
        person: str,
        group_key: str = "",
        attempt: int = 1,
    ) -> "AttemptScratch":
        folder = os.path.abspath(day_folder)
        if not os.path.isdir(folder):
            raise StagingRefused("the Day Folder is not an existing directory")
        safe_run = "".join(ch for ch in str(run_token) if ch.isalnum())[:12] or "run"
        digest = hashlib.sha256(
            f"{person}|{group_key}|{attempt}".encode("utf-8")
        ).hexdigest()[:10]
        safe_person = "".join(ch for ch in str(person) if ch.isalnum())[:12] or "g"
        root = ""
        for _ in range(32):
            nonce = uuid.uuid4().hex[:8]
            candidate = os.path.join(
                folder,
                f"{STAGING_ROOT_PREFIX}{safe_run}-{safe_person}-{digest}-"
                f"a{int(attempt)}-{nonce}",
            )
            try:
                os.mkdir(candidate)
            except FileExistsError:
                continue
            except OSError as error:
                raise StagingRefused(
                    f"the private staging root could not be created ({error})"
                ) from error
            root = candidate
            break
        if not root:
            raise StagingRefused("a unique private staging root could not be created")
        owner_id = hashlib.sha256(
            f"{run_token}|{person}|{group_key}|{attempt}|{nonce}".encode("utf-8")
        ).hexdigest()[:16]
        scratch = cls(folder, root, owner_id)
        marker = scratch.marker_path()
        try:
            with open(marker, "w", encoding="utf-8", newline="\n") as handle:
                json.dump(
                    {
                        "owner_id": owner_id,
                        "run_token": run_token,
                        "person": person,
                        "group_key": group_key,
                        "attempt": attempt,
                    },
                    handle,
                    sort_keys=True,
                )
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
        except OSError as error:
            _remove_path(root)
            raise StagingRefused(
                f"the private staging ownership marker could not be written ({error})"
            ) from error
        return scratch

    def marker_path(self) -> str:
        return os.path.join(self.root, owned_scratch_marker_name(self.owner_id))

    def _marker_matches(self) -> bool:
        try:
            with open(self.marker_path(), "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            return False
        return isinstance(data, dict) and data.get("owner_id") == self.owner_id

    def owns(self, path: str) -> bool:
        if not path:
            return False
        return _is_inside(self.root, path)

    def is_owned_artifact(self, path: str) -> bool:
        return self.owns(path) and os.path.basename(str(path)).startswith(TEMP_PREFIX)

    def subdir(self, *parts: str) -> str:
        target = os.path.join(self.root, *parts)
        if not self.owns(target):
            raise ScratchOwnershipError("a scratch subdirectory escaped its owner")
        os.makedirs(target, exist_ok=True)
        return target

    def clip_dir(self, ordinal: int) -> str:
        return self.subdir("clips", f"clip-{int(ordinal):04d}")

    def unit_dir(self, clip_ordinal: int, unit_ordinal: int) -> str:
        return self.subdir(
            "units", f"c{int(clip_ordinal):04d}-u{int(unit_ordinal):04d}"
        )

    def stage_dir(self) -> str:
        return self.subdir("stage")

    def register(self, path: str) -> None:
        if not self.owns(path):
            raise ScratchOwnershipError(
                "a staging worker tried to register a path outside its own scratch"
            )
        if _norm(path) == _norm(self.root):
            raise ScratchOwnershipError("the scratch root itself is not an artifact")
        if not os.path.basename(str(path)).startswith(TEMP_PREFIX):
            raise ScratchOwnershipError(
                "a staging artifact must carry the owned scratch prefix"
            )
        with self._lock:
            self._registered.add(_norm(path))

    def forget(self, path: str) -> None:
        with self._lock:
            self._registered.discard(_norm(path))

    def remove(self, path: str) -> None:
        if not self.owns(path) or _norm(path) == _norm(self.root):
            raise ScratchOwnershipError(
                "an attempt may remove only its own scratch artifacts"
            )
        if not self._marker_matches():
            raise ScratchOwnershipError(
                "the private scratch ownership marker no longer matches"
            )
        _remove_path(path)
        with self._lock:
            self._registered.discard(_norm(path))

    def prune_except(self, keep_path: Optional[str]) -> None:
        """Remove this attempt's disposable artifacts, keeping *keep_path*."""
        if not self._marker_matches():
            raise ScratchOwnershipError(
                "the private scratch ownership marker no longer matches"
            )
        keep_abs = os.path.abspath(str(keep_path)) if keep_path else ""
        if keep_abs and not self.owns(keep_abs):
            raise ScratchOwnershipError(
                "the artifact to keep is outside this attempt's scratch"
            )
        marker = _norm(self.marker_path())
        keep_key = _norm(keep_abs) if keep_abs else ""

        def contains_keep(child: str) -> bool:
            return bool(keep_key) and _is_inside(child, keep_abs)

        def walk(folder: str) -> None:
            try:
                with os.scandir(folder) as entries:
                    children = [entry.path for entry in entries]
            except OSError:
                return
            for child in children:
                key = _norm(child)
                if key == marker or (keep_key and key == keep_key):
                    continue
                if keep_key and contains_keep(child):
                    if os.path.isdir(child) and not os.path.islink(child):
                        info = os.lstat(child)
                        if is_reparse_point(info):
                            _remove_path(child)
                            continue
                        walk(child)
                    continue
                _remove_path(child)

        walk(self.root)
        with self._lock:
            if keep_abs:
                self._registered = {
                    path for path in self._registered if path == keep_key
                }
            else:
                self._registered.clear()

    def cleanup(self) -> None:
        """Remove this attempt's root, and only this attempt's root."""
        root = self.root
        if not os.path.lexists(root):
            return
        if not self._marker_matches():
            raise ScratchOwnershipError(
                "the private scratch ownership marker no longer matches"
            )
        if os.path.islink(root):
            raise ScratchOwnershipError("the private scratch root became a link")
        info = os.lstat(root)
        if is_reparse_point(info):
            raise ScratchOwnershipError("the private scratch root became a redirect")
        _remove_path(root)


def is_owned_scratch_root(day_folder: str, path: str) -> bool:
    """True only for a top-level staging root carrying a matching owner marker."""
    folder = os.path.abspath(day_folder)
    candidate = os.path.abspath(path)
    if os.path.dirname(_norm(candidate)) != _norm(folder):
        return False
    base = os.path.basename(candidate)
    if not base.startswith(STAGING_ROOT_PREFIX):
        return False
    try:
        with os.scandir(candidate) as entries:
            names = [entry.name for entry in entries]
    except OSError:
        return False
    for name in names:
        if not name.startswith(OWNER_MARKER_PREFIX):
            continue
        try:
            with open(os.path.join(candidate, name), "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            continue
        owner = data.get("owner_id") if isinstance(data, dict) else None
        if owner and name == owned_scratch_marker_name(str(owner)):
            return True
    return False


# ---------------------------------------------------------------------------
# ffconcat list quoting (Windows paths with spaces and apostrophes)
# ---------------------------------------------------------------------------


def quote_ffconcat_path(path: str) -> str:
    """Quote one path for an ffconcat ``file`` line.

    Forward slashes keep Windows drive paths from being read as escapes.  A
    single quote closes the quoted run, is escaped outside quotes, and the run
    is reopened: the shell-style ``'\\''`` form ffmpeg's token reader accepts.
    """
    normalized = str(path).replace("\\", "/")
    return "'" + normalized.replace("'", "'\\''") + "'"


def ffconcat_file_line(path: str) -> str:
    return f"file {quote_ffconcat_path(path)}\n"


def parse_ffconcat_file_line(line: str) -> Optional[str]:
    """Read one generated ``file`` line back to the path it names."""
    stripped = line.strip()
    if not stripped.startswith("file "):
        return None
    token = stripped[len("file ") :]
    out: List[str] = []
    index = 0
    while index < len(token):
        char = token[index]
        if char == "'":
            index += 1
            while index < len(token) and token[index] != "'":
                out.append(token[index])
                index += 1
            if index < len(token):
                index += 1
        elif char == "\\" and index + 1 < len(token):
            out.append(token[index + 1])
            index += 2
        else:
            out.append(char)
            index += 1
    return "".join(out)


def write_ffconcat_list(list_path: str, paths: Sequence[str]) -> None:
    with open(list_path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write("ffconcat version 1.0\n")
        for path in paths:
            handle.write(ffconcat_file_line(path))


# ---------------------------------------------------------------------------
# Frozen membership for a staged group
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FrozenGroup:
    day_folder: str
    person: str
    bindings: Tuple[promotion_record.OriginalBinding, ...]
    folders: Tuple[str, ...]

    def by_relative(self) -> Dict[str, promotion_record.OriginalBinding]:
        return {item.relative_path: item for item in self.bindings}


def freeze_group_for_staging(
    day_folder: str,
    person: str,
    clip_paths: Sequence[str],
    folders: Sequence[str],
    *,
    scratch: Optional[AttemptScratch] = None,
) -> FrozenGroup:
    """Freeze every visible file in the group's source folders.

    Unlike the historical hardware-only freeze, this check ignores only files
    that belong to *scratch* itself.  Any other file, including a temp-looking
    file a user or another tool put there, remains part of the frozen known set
    and a later appearance is a visible late Original.
    """
    folder = os.path.abspath(day_folder)
    existing = [str(path) for path in clip_paths if os.path.isfile(str(path))]
    resolved: List[str] = []
    seen = set()
    for item in list(folders or ()) + [os.path.dirname(path) for path in existing]:
        if not item:
            continue
        key = _norm(item)
        if key in seen:
            continue
        seen.add(key)
        resolved.append(os.path.abspath(str(item)))
    known: List[str] = list(existing)
    known_keys = {_norm(path) for path in existing}
    for source_folder in resolved:
        if not os.path.isdir(source_folder):
            continue
        for root, _dirs, names in os.walk(source_folder):
            for name in names:
                path = os.path.abspath(os.path.join(root, name))
                if scratch is not None and scratch.owns(path):
                    continue
                key = _norm(path)
                if key in known_keys or not os.path.isfile(path):
                    continue
                known_keys.add(key)
                known.append(path)
    try:
        bindings = promotion_record.freeze_originals(folder, known)
    except promotion_record.PromotionRecordError as error:
        raise StagingRefused(str(error)) from error
    return FrozenGroup(
        day_folder=folder,
        person=person,
        bindings=bindings,
        folders=tuple(resolved),
    )


def staged_membership_problem(
    freeze: FrozenGroup,
    staged_path: str,
    *,
    scratch: Optional[AttemptScratch] = None,
) -> str:
    """Return why frozen membership or *staged_path* is unsafe, or ``None``.

    Only *scratch*'s own files are ignored.  Unrelated files and late Originals
    in every source folder stay visible.
    """
    frozen = {item.relative_path: item for item in freeze.bindings}
    for relative, binding in frozen.items():
        path = os.path.join(freeze.day_folder, *relative.split("/"))
        if not os.path.isfile(path):
            return (
                f"the frozen Original '{relative}' is missing, so nothing was "
                "published"
            )
        current = file_content_identity(path)
        if current is None or not identity_matches(binding.identity, current):
            return (
                f"the frozen Original '{relative}' changed after staging, so "
                "nothing was published and every Original stays where it lies"
            )
    for folder in freeze.folders:
        if not os.path.isdir(folder):
            continue
        for root, _dirs, names in os.walk(folder):
            for name in names:
                path = os.path.abspath(os.path.join(root, name))
                if scratch is not None and scratch.owns(path):
                    continue
                relative = os.path.relpath(path, freeze.day_folder).replace(
                    os.sep, "/"
                )
                if promotion_record.match_frozen_binding(
                    freeze.bindings, freeze.day_folder, relative, path
                ) is not None:
                    continue
                return (
                    f"a late Original '{relative}' appeared after staging, so "
                    "nothing was published and every Original stays where it lies"
                )
    if scratch is not None and not scratch.owns(staged_path):
        return "the staged artifact is outside the attempt's private scratch"
    if not os.path.isfile(staged_path):
        return "the staged artifact disappeared before publication"
    return None


# ---------------------------------------------------------------------------
# Staging worker: routes every scratch write into this owner's directory
# ---------------------------------------------------------------------------


class StagingWorker(DayCleanup):
    """A DayCleanup whose scratch writes are confined to one owned directory."""

    def __init__(
        self,
        day_folder: str,
        *,
        scratch: AttemptScratch,
        scratch_dir: str,
        note_records: Sequence[NoteRecord] = (),
        **kwargs,
    ) -> None:
        super().__init__(day_folder, **kwargs)
        self._staging_scratch = scratch
        self._scratch_dir = os.path.abspath(scratch_dir)
        self._stage_output_dir = self._scratch_dir
        os.makedirs(self._scratch_dir, exist_ok=True)
        self._staging_scratch.register(
            os.path.join(
                self._scratch_dir, f"{TEMP_PREFIX}probe-{self._run_token}.tmp"
            )
        )
        note_path = os.path.join(
            self._scratch_dir, f"{TEMP_PREFIX}note-{self._run_token}.txt"
        )
        self._note = DayNote(note_path, note_records)
        self._note_start_count = len(note_records)
        self._stage_only = True
        self._mutation_callback = None
        self._initial_safe_hook = None
        self._staging_proof_hook = None

        def refuse(_path, *_args, **_kwargs):
            raise RuntimeError("a staging worker must not dispose of Originals")

        self._recycle = refuse

    def _scratch_prefix(self) -> str:
        return os.path.join(
            self._scratch_dir, f"{TEMP_PREFIX}{self._run_token}-"
        )

    def _day_temporary_path(self, folder: str, final_path: str) -> str:
        target = os.path.join(
            self._stage_output_dir,
            f"{TEMP_PREFIX}{self._run_token}-{os.path.basename(final_path)}",
        )
        self._register_owned_scratch(target)
        return target

    def _owned_scratch_file(self, folder: str, name: str) -> str:
        return os.path.join(self._scratch_dir, name)

    def _register_owned_scratch(self, path: str) -> None:
        self._staging_scratch.register(path)

    def _forget_owned_scratch(self, path: str) -> None:
        self._staging_scratch.forget(path)

    def _remove_quietly(self, path: str) -> None:
        if not self._staging_scratch.owns(path):
            raise ScratchOwnershipError(
                "a staging worker tried to remove a path outside its own scratch"
            )
        if os.path.basename(str(path)).startswith(TEMP_PREFIX):
            self._staging_scratch.remove(path)
        else:
            raise ScratchOwnershipError(
                "a staging worker tried to remove a non-owned artifact name"
            )

    def _join_files(
        self,
        paths: Sequence[str],
        output_path: str,
        creation_moment: datetime.datetime,
        scratch: List[str],
        number: int,
    ) -> Optional[Failure]:
        list_path = os.path.join(
            self._scratch_dir,
            f"{TEMP_PREFIX}{self._run_token}-join-{int(number):02d}.txt",
        )
        self._register_owned_scratch(list_path)
        write_ffconcat_list(list_path, paths)
        scratch.append(list_path)
        command = self._build_group_join_command(
            list_path, output_path, creation_moment, paths
        )
        outcome = self._watch(
            command, discard=(output_path,), expect_progress=True
        )
        if not outcome_succeeded(outcome) or not self._has_content(output_path):
            failure = describe_tool_failure_outcome(outcome)
            return Failure(
                plain=failure.plain,
                detail=failure.detail,
                names_expected=failure.names_expected,
                no_retry=True,
            )
        return None


# ---------------------------------------------------------------------------
# Immutable attempt, Clip, Unit and proof records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DayBoxChoice:
    box: object
    stretched: bool


@dataclass(frozen=True)
class ClipSurveyResult:
    ordinal: int
    path: str
    relative: str
    name: object
    survey: Optional[object]
    records: Tuple[NoteRecord, ...] = ()
    messages: Tuple[str, ...] = ()
    hardware_failures: Tuple[object, ...] = ()
    encode_intervals: Tuple[object, ...] = ()


@dataclass(frozen=True)
class ClipHealResult:
    ordinal: int
    path: str
    relative: str
    healed: Optional[HealedClip]
    records: Tuple[NoteRecord, ...] = ()
    messages: Tuple[str, ...] = ()
    hardware_failures: Tuple[object, ...] = ()
    encode_intervals: Tuple[object, ...] = ()


@dataclass(frozen=True)
class SealedUnit:
    sealed_index: int
    clip_ordinal: int
    unit_ordinal: int
    clip_path: str
    relative: str
    unit: PreparedClip


@dataclass(frozen=True)
class UnitResult:
    sealed: SealedUnit
    artifact_role: str = ""
    artifact_path: str = ""
    measurement: Optional[object] = None
    facts: Optional[object] = None
    copied_picture: Optional[bool] = None
    exact_required: bool = False
    repaired: bool = False
    corrected: bool = False
    proof_only: bool = False
    escalated: bool = False
    failure: Optional[Failure] = None
    correction_records: Tuple[object, ...] = ()
    messages: Tuple[str, ...] = ()
    records: Tuple[NoteRecord, ...] = ()
    hardware_failures: Tuple[object, ...] = ()
    encode_intervals: Tuple[object, ...] = ()

    @property
    def ok(self) -> bool:
        return bool(
            self.failure is None
            and self.artifact_path
            and (self.measurement is not None or self.facts is not None)
        )


@dataclass(frozen=True)
class JoinPartition:
    """The actual ordered join hierarchy used for one multi-Unit staged file."""

    leaf_groups: Tuple[Tuple[str, ...], ...]
    group_files: Tuple[str, ...]
    final_inputs: Tuple[str, ...]
    nested: bool
    groups_joined: int


@dataclass(frozen=True)
class SingleUnitProof:
    sealed: SealedUnit
    facts: object
    day_box: object
    accounting: Optional[object]
    copied_picture: bool
    picture_seconds: float
    repaired: bool
    exact_required: bool
    proof_only: bool
    correction_expectation: Tuple[Tuple[str, object], ...] = ()


@dataclass(frozen=True)
class MultiUnitProof:
    healed: HealedPerson
    measurements: Tuple[object, ...]
    partition: JoinPartition
    day_box: object
    stretched: bool
    creation_moment: datetime.datetime
    exact_required: bool
    silenced: Tuple[str, ...] = ()


@dataclass(frozen=True)
class GroupProof:
    route: str
    target: object
    day_box: object
    stretched: bool
    join_partition: Optional[JoinPartition] = None
    single: Optional[SingleUnitProof] = None
    multi: Optional[MultiUnitProof] = None
    measured_units: Tuple[Tuple[str, object], ...] = ()
    declared_spans: Tuple[Tuple[str, Optional[float]], ...] = ()
    source_timings: Tuple[Tuple[tuple, object], ...] = ()


@dataclass(frozen=True)
class StagedGroup:
    person: str
    attempt: int
    staged_path: str
    final_path: str
    record_kind: str
    record_detail: str
    healed: HealedPerson
    proof: GroupProof
    unit_results: Tuple[UnitResult, ...]
    authorized_originals: Tuple[str, ...]
    auxiliary_records: Tuple[Tuple[str, str, str], ...]
    silenced: Tuple[str, ...]
    built_pictures: bool
    folder: str
    scratch_root: str
    target: object

    def prove_final_name(self, final_path: str, verifier: DayCleanup) -> Optional[str]:
        return prove_final_name(self.proof, final_path, verifier, person=self.person)

    def as_staged_day(self, verifier: DayCleanup) -> StagedDay:
        """Adapt to the existing StagedDay contract with a fresh proof callback."""

        def prove_final(path: str) -> Optional[str]:
            return prove_final_name(self.proof, path, verifier)

        return StagedDay(
            person=self.person,
            staged_path=self.staged_path,
            final_path=self.final_path,
            record_kind=self.record_kind,
            record_detail=self.record_detail,
            healed=self.healed,
            prove_final=prove_final,
            silenced=self.silenced,
            built_pictures=self.built_pictures,
            auxiliary_records=self.auxiliary_records,
            authorized_originals=self.authorized_originals,
            folder=self.folder,
        )


@dataclass(frozen=True)
class StageAttemptOutcome:
    person: str
    attempt: int
    result: PersonResult
    staged: Optional[StagedGroup]
    clip_results: Tuple[ClipHealResult, ...]
    unit_results: Tuple[UnitResult, ...]
    records: Tuple[NoteRecord, ...]
    messages: Tuple[str, ...]
    day_look: Optional[DayLook]
    hardware_failures: Tuple[object, ...]
    encode_intervals: Tuple[object, ...]
    target: object
    scratch: AttemptScratch = field(repr=False, compare=False)
    settled_originals: Tuple[str, ...] = ()
    settled_proofs: Tuple[object, ...] = ()
    clip_paths: Tuple[str, ...] = ()
    folders: Tuple[str, ...] = ()

    @property
    def scratch_root(self) -> str:
        return self.scratch.root

    @property
    def settled(self) -> bool:
        return bool(self.result.settled)

    def cleanup_scratch(self) -> None:
        self.scratch.cleanup()


@dataclass
class ClipContext:
    """Mutable per-Clip work context; never returned as the Clip result."""

    attempt: "StageAttempt"
    ordinal: int
    path: str
    relative: str
    name: Optional[object]
    worker: StagingWorker
    baseline_count: int
    scratch_list: List[str] = field(default_factory=list)


@dataclass
class StageAttempt:
    """One planned attempt with private scratch and sealed Clip contexts."""

    engine: DayCleanup
    person: str
    clip_paths: Tuple[str, ...]
    folders: Tuple[str, ...]
    attempt: int
    target: object
    freeze: FrozenGroup
    scratch: AttemptScratch
    baseline_records: Tuple[NoteRecord, ...]
    contexts: Tuple[ClipContext, ...]
    cancel_requested: Optional[Callable[[], bool]] = None
    cleanup_on_failure: bool = True

    @property
    def scratch_root(self) -> str:
        return self.scratch.root

    def cleanup_scratch(self) -> None:
        self.scratch.cleanup()


# ---------------------------------------------------------------------------
# Worker construction and small state helpers
# ---------------------------------------------------------------------------


def _grant_meta_for_role(role: str) -> dict:
    """Dispatch metadata for the shared resource boundary."""
    text = str(role or "")
    if text.startswith("clip-"):
        try:
            ordinal = int(text.split("-", 1)[1])
        except (IndexError, ValueError):
            ordinal = 0
        return {
            "stage": "fresh",
            "priority": "fresh",
            "subtype": "heal",
            "order": (ordinal, 0, 1),
            "task": "heal",
        }
    if text.startswith("unit-"):
        parts = text.split("-")
        try:
            clip_ordinal = int(parts[1])
            unit_ordinal = int(parts[2])
        except (IndexError, ValueError):
            clip_ordinal = 0
            unit_ordinal = 0
        return {
            "stage": "unit",
            "priority": "fresh",
            "subtype": "copy",
            "order": (clip_ordinal, unit_ordinal, 2),
            "task": "copy",
        }
    if text in ("group-joined", "group-single", "group-settled"):
        return {
            "stage": "finish",
            "priority": "finish",
            "subtype": "join",
            "order": (10 ** 6, 0, 3),
            "task": "finish",
        }
    return {}


def _token_for(owner_id: str, role: str) -> str:
    return hashlib.sha256(f"{owner_id}|{role}".encode("utf-8")).hexdigest()[:8]


def _new_worker(
    attempt: StageAttempt,
    *,
    role: str,
    scratch_dir: str,
    note_records: Sequence[NoteRecord],
    stage_output_dir: Optional[str] = None,
) -> StagingWorker:
    engine = attempt.engine
    options = dict(engine._boundary_kwargs)
    options.update(
        {
            "hardware_only": True,
            "hardware_target": attempt.target,
            "hardware_target_resolver": getattr(
                engine, "_hardware_target_resolver", None
            ),
            "hardware_pin": None,
            "requested_encoder": None,
            "encoder_chooser": None,
            "stage_only": True,
            "scratch_token": _token_for(attempt.scratch.owner_id, role),
            "mutation_guard": None,
            "recycle": None,
            "recycle_probe": lambda: None,
        }
    )
    ledger = getattr(engine, "_resource_ledger", None)
    if ledger is not None:
        getter = getattr(ledger, "target_key_for_hardware_target", None)
        options["resource_ledger"] = ledger
        options["resource_target_key"] = (
            getter(attempt.target) if getter is not None else None
        )
    worker = StagingWorker(
        os.path.dirname(attempt.scratch.root),
        scratch=attempt.scratch,
        scratch_dir=scratch_dir,
        note_records=note_records,
        **options,
    )
    if stage_output_dir is not None:
        worker._stage_output_dir = os.path.abspath(stage_output_dir)
    worker._mutation_callback = None
    worker._initial_safe_hook = None
    worker._layout_day = engine._layout_day
    worker._folder_records = dict(engine._folder_records)
    worker._settled = set(engine._settled)
    worker._defer_folder_closeout = True
    worker._active_group_folders = tuple(attempt.folders)
    worker._active_group_paths = tuple(attempt.clip_paths)
    worker._people_visited = set()
    worker._staged_result = None
    worker._attempt_person = attempt.person
    worker._ultra_grant_meta = _grant_meta_for_role(role)
    if attempt.cancel_requested is not None:
        cancel = attempt.cancel_requested
        parent_stop = worker._stop_requested

        def combined_stop():
            try:
                if cancel():
                    return True
            except Exception:
                pass
            if parent_stop is not None:
                return bool(parent_stop())
            return False

        worker._stop_requested = combined_stop
        worker._cancel_requested = cancel
    return worker


def _absorb_worker_state(target: StagingWorker, workers: Sequence[StagingWorker]) -> None:
    for attr in (
        "_measured_units",
        "_declared_spans",
        "_source_timings",
        "_stub_proofs",
        "_pictureless_proofs",
        "_disposition_identities",
        "_day_looks",
        "_ladder_steps",
    ):
        destination = getattr(target, attr, None)
        if not isinstance(destination, dict):
            continue
        for worker in workers:
            source = getattr(worker, attr, None)
            if isinstance(source, dict):
                destination.update(source)
    for attr in ("_settled", "_intentionally_kept"):
        destination = getattr(target, attr, None)
        if not isinstance(destination, set):
            continue
        for worker in workers:
            source = getattr(worker, attr, None)
            if isinstance(source, set):
                destination.update(source)


def _worker_cache_facts(
    workers: Sequence[StagingWorker],
) -> Tuple[
    Tuple[Tuple[str, object], ...],
    Tuple[Tuple[str, Optional[float]], ...],
    Tuple[Tuple[tuple, object], ...],
]:
    measured: Dict[str, object] = {}
    spans: Dict[str, Optional[float]] = {}
    timings: Dict[tuple, object] = {}
    for worker in workers:
        measured.update(getattr(worker, "_measured_units", {}) or {})
        spans.update(getattr(worker, "_declared_spans", {}) or {})
        timings.update(getattr(worker, "_source_timings", {}) or {})
    return tuple(measured.items()), tuple(spans.items()), tuple(timings.items())


def _note_delta(worker: DayCleanup, baseline_count: int) -> Tuple[NoteRecord, ...]:
    if worker._note is None:
        return ()
    records = worker._note.all_records()
    return tuple(records[baseline_count:])


def _unique_records(*groups: Iterable[NoteRecord]) -> Tuple[NoteRecord, ...]:
    found: List[NoteRecord] = []
    seen = set()
    for group in groups:
        for record in group:
            key = (record.kind, record.path, record.detail)
            if key in seen:
                continue
            seen.add(key)
            found.append(record)
    return tuple(found)


def _unique_messages(*groups: Iterable[str]) -> Tuple[str, ...]:
    found: List[str] = []
    for group in groups:
        for message in group:
            if message not in found:
                found.append(message)
    return tuple(found)


def _seal_clip_specs(
    clip_paths: Sequence[str], day_folder: str
) -> Tuple[Tuple[int, str, str, Optional[object]], ...]:
    entries = []
    for index, raw in enumerate(clip_paths):
        path = os.path.abspath(str(raw))
        name = parse_clip_name(os.path.basename(path))
        moment = cleanup_engine.clip_moment(name) if name is not None else datetime.datetime.max
        key = (
            moment,
            os.path.basename(path).casefold(),
            path.casefold(),
            index,
        )
        relative = os.path.relpath(path, os.path.abspath(day_folder)).replace(
            os.sep, "/"
        )
        entries.append((key, path, relative, name))
    entries.sort(key=lambda item: item[0])
    return tuple(
        (ordinal, path, relative, name)
        for ordinal, (_key, path, relative, name) in enumerate(entries)
    )


# ---------------------------------------------------------------------------
# Planning and stages
# ---------------------------------------------------------------------------


def plan_stage_attempt(
    engine: DayCleanup,
    person: str,
    clip_paths: Sequence[str],
    folders: Sequence[str],
    *,
    attempt: int = 1,
    target=None,
    cancel_requested: Optional[Callable[[], bool]] = None,
    cleanup_on_failure: bool = True,
) -> StageAttempt:
    """Create one group attempt's private scratch, freeze and Clip contexts."""
    selected = target if target is not None else getattr(engine, "_hardware_target", None)
    if selected is None:
        raise StagingRefused(
            "independent Clip staging needs one approved hardware target"
        )
    day_folder = os.path.abspath(engine._day_folder)
    group_key = os.path.abspath(engine._day_folder) + "|" + person + "|" + "|".join(
        _norm(path) for path in clip_paths
    )
    baseline = tuple(engine._note.all_records()) if engine._note is not None else ()
    scratch = AttemptScratch.create(
        day_folder,
        run_token=getattr(engine, "_run_token", "run"),
        person=person,
        group_key=group_key,
        attempt=attempt,
    )
    try:
        freeze = freeze_group_for_staging(
            day_folder, person, clip_paths, folders, scratch=scratch
        )
        specs = _seal_clip_specs(clip_paths, day_folder)
        contexts: List[ClipContext] = []
        temporary = StageAttempt(
            engine=engine,
            person=person,
            clip_paths=tuple(spec[1] for spec in specs),
            folders=tuple(str(folder) for folder in folders or ()),
            attempt=attempt,
            target=selected,
            freeze=freeze,
            scratch=scratch,
            baseline_records=baseline,
            contexts=(),
            cancel_requested=cancel_requested,
            cleanup_on_failure=cleanup_on_failure,
        )
        for ordinal, path, relative, name in specs:
            clip_dir = scratch.clip_dir(ordinal)
            worker = _new_worker(
                temporary,
                role=f"clip-{ordinal}",
                scratch_dir=clip_dir,
                note_records=baseline,
            )
            contexts.append(
                ClipContext(
                    attempt=temporary,
                    ordinal=ordinal,
                    path=path,
                    relative=relative,
                    name=name,
                    worker=worker,
                    baseline_count=len(baseline),
                )
            )
        temporary.contexts = tuple(contexts)
        return temporary
    except BaseException:
        try:
            scratch.cleanup()
        except Exception:
            pass
        raise


def _context_result_fields(context: ClipContext) -> dict:
    worker = context.worker
    return {
        "records": _note_delta(worker, context.baseline_count),
        "messages": tuple(worker._run_messages),
        "hardware_failures": tuple(
            getattr(worker, "_hardware_failures", ()) or ()
        ),
        "encode_intervals": tuple(
            getattr(worker, "_hardware_encode_intervals", ()) or ()
        ),
    }


def survey_clip(context: ClipContext) -> ClipSurveyResult:
    """Take one Clip's read-only R0/R1 survey in its private context."""
    worker = context.worker
    person = context.attempt.person
    survey = None
    if context.name is not None:
        survey = worker._survey_clip(
            person, context.path, context.name, context.relative
        )
    else:
        worker._note.append_once(
            NoteRecord(
                NOTE_UNREADABLE,
                path=context.relative,
                detail="the name fits no Clip shape, so it was left untouched",
            )
        )
    fields = _context_result_fields(context)
    return ClipSurveyResult(
        ordinal=context.ordinal,
        path=context.path,
        relative=context.relative,
        name=context.name,
        survey=survey,
        **fields,
    )


def _sealed_surveys(
    surveys: Sequence[ClipSurveyResult],
) -> Tuple[ClipSurveyResult, ...]:
    return tuple(sorted(surveys, key=lambda item: item.ordinal))


def choose_day_box(surveys: Sequence[ClipSurveyResult]) -> DayBoxChoice:
    """Choose one Day Box from the group's complete survey."""
    ordered = _sealed_surveys(surveys)
    raw = [item.survey for item in ordered if item.survey is not None]
    box, stretched = cleanup_engine.DayCleanup._box_and_stretch(
        _BOX_CHOOSER_ENGINE, raw
    )
    return DayBoxChoice(box=box, stretched=bool(stretched))


class _BoxChooser:
    _counted_shapes = staticmethod(DayCleanup._counted_shapes)


_BOX_CHOOSER_ENGINE = _BoxChooser()


def heal_clip(
    context: ClipContext,
    survey: ClipSurveyResult,
    surveys: Sequence[ClipSurveyResult],
    choice: DayBoxChoice,
) -> ClipHealResult:
    """Run one Clip's serial healing ladder in its private context."""
    worker = context.worker
    person = context.attempt.person
    entry = survey.survey
    healed: Optional[HealedClip] = None
    if entry is not None:
        if entry.empty:
            healed = HealedClip(relative=entry.relative, empty=True)
        elif entry.stub:
            healed = HealedClip(relative=entry.relative, stub=True)
        elif entry.pictureless:
            healed = HealedClip(relative=entry.relative, pictureless=True)
        elif getattr(entry, "picture_rescue_seconds", None) is not None:
            answer = HealedClip(
                relative=entry.relative,
                picture_rescue_seconds=entry.picture_rescue_seconds,
            )
            healed = worker._rescue_clip(
                person, entry, answer, context.scratch_list, choice.box
            )
        elif entry.healthy is not None:
            unit = PreparedClip(
                path=entry.path,
                name=entry.name,
                facts=worker._facts_from_measurement(
                    entry.path, entry.healthy, shape=entry.shape
                ),
            )
            healed = HealedClip(relative=entry.relative, units=(unit,))
        else:
            all_raw = [
                item.survey
                for item in _sealed_surveys(surveys)
                if item.survey is not None
            ]
            outcome = worker._heal_clip(
                person, entry, context.scratch_list, all_raw
            )
            if getattr(outcome, "picture_rescue_seconds", None) is not None:
                healed = worker._rescue_clip(
                    person, entry, outcome, context.scratch_list, choice.box
                )
            else:
                healed = outcome
    fields = _context_result_fields(context)
    return ClipHealResult(
        ordinal=context.ordinal,
        path=context.path,
        relative=context.relative,
        healed=healed,
        **fields,
    )


def seal_units(clip_results: Sequence[ClipHealResult]) -> Tuple[SealedUnit, ...]:
    """Seal admitted Units in Clip ordinal then Unit ordinal order."""
    ordered = sorted(clip_results, key=lambda item: item.ordinal)
    sealed: List[SealedUnit] = []
    for clip in ordered:
        if clip.healed is None:
            continue
        for unit_ordinal, unit in enumerate(clip.healed.units):
            sealed.append(
                SealedUnit(
                    sealed_index=len(sealed),
                    clip_ordinal=clip.ordinal,
                    unit_ordinal=unit_ordinal,
                    clip_path=clip.path,
                    relative=clip.relative,
                    unit=unit,
                )
            )
    return tuple(sealed)


def final_path_for_units(
    day_folder: str, person: str, sealed_units: Sequence[SealedUnit]
) -> str:
    if not sealed_units:
        raise StagingRefused("a group with no admitted Unit has no final file name")
    first = sealed_units[0].unit
    return os.path.join(
        os.path.abspath(day_folder),
        cleanup_engine.day_file_name(person, first.name),
    )


def copy_unit(
    attempt: StageAttempt,
    sealed: SealedUnit,
    choice: DayBoxChoice,
    *,
    final_path: str = "",
) -> UnitResult:
    """Write and verify one Fixed Copy Unit in its own private scratch dir."""
    unit_dir = attempt.scratch.unit_dir(
        sealed.clip_ordinal, sealed.unit_ordinal
    )
    worker = _new_worker(
        attempt,
        role=f"unit-{sealed.clip_ordinal}-{sealed.unit_ordinal}",
        scratch_dir=unit_dir,
        note_records=attempt.baseline_records,
    )
    baseline_count = len(attempt.baseline_records)
    target_final = final_path or final_path_for_units(
        attempt.scratch.day_folder, attempt.person, (sealed,)
    )
    base = os.path.basename(target_final)
    temporary_stub = os.path.join(
        unit_dir, f"{TEMP_PREFIX}{worker._run_token}-{base}"
    )
    creation_moment = cleanup_engine.clip_moment(sealed.unit.name)
    batch = cleanup_engine.CopyBatch()
    try:
        encoder = worker._choose_encoder()
        worker._write_copies(
            attempt.person,
            [sealed.unit],
            unit_dir,
            temporary_stub,
            creation_moment,
            encoder,
            choice.box,
            batch,
            final_path=target_final,
        )
    except (clip_normalizer.NoEncoderAvailable, OSError) as error:
        fields = _context_result_fields(
            ClipContext(attempt, sealed.clip_ordinal, sealed.clip_path, sealed.relative, None, worker, baseline_count)
        )
        return UnitResult(
            sealed=sealed,
            failure=Failure(
                plain="the copy Unit could not be written",
                detail=str(error),
            ),
            **fields,
        )
    fields = _context_result_fields(
        ClipContext(attempt, sealed.clip_ordinal, sealed.clip_path, sealed.relative, None, worker, baseline_count)
    )
    if batch.failure is not None or not batch.copies:
        failure = batch.failure or Failure(
            plain="not one of the day's copies could be written"
        )
        return UnitResult(
            sealed=sealed,
            failure=failure,
            repaired=bool(batch.repaired),
            corrected=bool(batch.corrected),
            proof_only=bool(batch.proof_only),
            escalated=bool(batch.escalated),
            correction_records=tuple(batch.corrections),
            **fields,
        )
    return UnitResult(
        sealed=sealed,
        artifact_role="fixed_copy",
        artifact_path=batch.copies[0],
        measurement=batch.measurements[0],
        facts=sealed.unit.facts,
        copied_picture=False,
        exact_required=batch.exact_required,
        repaired=bool(batch.repaired),
        corrected=bool(batch.corrected),
        proof_only=bool(batch.proof_only),
        escalated=bool(batch.escalated),
        correction_records=tuple(batch.corrections),
        **fields,
    )


# ---------------------------------------------------------------------------
# Assembly and staged proof
# ---------------------------------------------------------------------------


def _join_actual(
    worker: StagingWorker,
    copies: Sequence[str],
    groups: Sequence[Sequence[str]],
    temporary_path: str,
    creation_moment: datetime.datetime,
    scratch: List[str],
) -> Tuple[Optional[Failure], Optional[JoinPartition]]:
    folder = os.path.dirname(temporary_path)
    base = os.path.basename(temporary_path)
    if len(groups) == 1:
        problem = worker._join_files(
            groups[0], temporary_path, creation_moment, scratch, 1
        )
        if problem is not None:
            return problem, None
        return None, JoinPartition(
            leaf_groups=(tuple(groups[0]),),
            group_files=(),
            final_inputs=tuple(groups[0]),
            nested=False,
            groups_joined=1,
        )

    group_paths: List[str] = []
    for index, group in enumerate(groups, start=1):
        group_path = os.path.join(
            folder,
            f"{TEMP_PREFIX}{worker._run_token}-group-{index:02d}-{base}",
        )
        worker._register_owned_scratch(group_path)
        problem = worker._join_files(
            group, group_path, creation_moment, scratch, index
        )
        if problem is not None:
            return problem, None
        group_paths.append(group_path)
        scratch.append(group_path)

    problem = worker._join_files(
        group_paths,
        temporary_path,
        creation_moment,
        scratch,
        len(groups) + 1,
    )
    if problem is not None:
        return problem, None
    return None, JoinPartition(
        leaf_groups=tuple(tuple(group) for group in groups),
        group_files=tuple(group_paths),
        final_inputs=tuple(group_paths),
        nested=True,
        groups_joined=len(groups),
    )


def _all_records_for(
    clip_results: Sequence[ClipHealResult],
    unit_results: Sequence[UnitResult] = (),
    group_delta: Sequence[NoteRecord] = (),
) -> Tuple[NoteRecord, ...]:
    return _unique_records(
        *(clip.records for clip in clip_results),
        *(result.records for result in unit_results),
        group_delta,
    )


def _all_messages_for(
    clip_results: Sequence[ClipHealResult],
    unit_results: Sequence[UnitResult] = (),
    group_messages: Sequence[str] = (),
) -> Tuple[str, ...]:
    return _unique_messages(
        *(clip.messages for clip in clip_results),
        *(result.messages for result in unit_results),
        group_messages,
    )


def _all_hardware_for(
    clip_results: Sequence[ClipHealResult],
    unit_results: Sequence[UnitResult] = (),
    worker: Optional[DayCleanup] = None,
) -> Tuple[Tuple[object, ...], Tuple[object, ...]]:
    failures: List[object] = []
    intervals: List[object] = []
    for clip in clip_results:
        failures.extend(clip.hardware_failures)
        intervals.extend(clip.encode_intervals)
    for result in unit_results:
        failures.extend(result.hardware_failures)
        intervals.extend(result.encode_intervals)
    if worker is not None:
        failures.extend(getattr(worker, "_hardware_failures", ()) or ())
        intervals.extend(getattr(worker, "_hardware_encode_intervals", ()) or ())
    return tuple(failures), tuple(intervals)


def _records_from_contexts(attempt: StageAttempt) -> Tuple[NoteRecord, ...]:
    return _unique_records(
        *(
            _note_delta(ctx.worker, ctx.baseline_count)
            for ctx in attempt.contexts
        )
    )


def _unfinished_outcome(
    attempt: StageAttempt,
    reason: str,
    *,
    clip_results: Sequence[ClipHealResult] = (),
    unit_results: Sequence[UnitResult] = (),
    records: Optional[Sequence[NoteRecord]] = None,
    messages: Optional[Sequence[str]] = None,
    hardware_failures: Sequence[object] = (),
    encode_intervals: Sequence[object] = (),
    machine_fault: bool = False,
) -> StageAttemptOutcome:
    if attempt.cleanup_on_failure:
        try:
            attempt.scratch.cleanup()
        except ScratchOwnershipError:
            pass
    return StageAttemptOutcome(
        person=attempt.person,
        attempt=attempt.attempt,
        result=PersonResult.failed(
            attempt.person, reason, machine_fault=machine_fault
        ),
        staged=None,
        clip_results=tuple(sorted(clip_results, key=lambda item: item.ordinal)),
        unit_results=tuple(
            sorted(unit_results, key=lambda item: item.sealed.sealed_index)
        ),
        records=tuple(
            records
            if records is not None
            else _all_records_for(clip_results, unit_results)
        ),
        messages=tuple(
            messages
            if messages is not None
            else _all_messages_for(clip_results, unit_results)
        ),
        day_look=None,
        hardware_failures=tuple(hardware_failures),
        encode_intervals=tuple(encode_intervals),
        target=attempt.target,
        scratch=attempt.scratch,
        clip_paths=attempt.clip_paths,
        folders=attempt.folders,
    )


def _assemble_settled(
    attempt: StageAttempt,
    clip_results: Sequence[ClipHealResult],
) -> StageAttemptOutcome:
    ordered = tuple(sorted(clip_results, key=lambda item: item.ordinal))
    clip_records = _all_records_for(ordered)
    note_records = attempt.baseline_records + clip_records
    stage_dir = attempt.scratch.stage_dir()
    worker = _new_worker(
        attempt,
        role="group-settled",
        scratch_dir=stage_dir,
        note_records=note_records,
    )
    _absorb_worker_state(
        worker, [ctx.worker for ctx in attempt.contexts]
    )
    initial_count = len(note_records)
    result = worker._settle_day(attempt.person)
    group_delta = _note_delta(worker, initial_count)
    empty = worker._empty_originals_for(attempt.person)
    stubs = worker._verified_stub_paths(attempt.person)
    pictureless = worker._verified_pictureless_paths(attempt.person)
    settled: List[str] = []
    for path in list(empty) + list(stubs) + list(pictureless):
        if path not in settled:
            settled.append(path)
    proofs: List[object] = []
    active = {exact_path_key(path) for path in attempt.clip_paths}
    for proof in list(worker._stub_proofs.values()) + list(
        worker._pictureless_proofs.values()
    ):
        if exact_path_key(proof.path) in active and proof not in proofs:
            proofs.append(proof)
    messages = _all_messages_for(ordered, group_messages=tuple(worker._run_messages))
    failures, intervals = _all_hardware_for(ordered, worker=worker)
    if attempt.cleanup_on_failure:
        # A settled group keeps no staged artifact; release its whole private root.
        attempt.scratch.cleanup()
    return StageAttemptOutcome(
        person=attempt.person,
        attempt=attempt.attempt,
        result=result,
        staged=None,
        clip_results=ordered,
        unit_results=(),
        records=_all_records_for(ordered, group_delta=group_delta),
        messages=messages,
        day_look=None,
        hardware_failures=failures,
        encode_intervals=intervals,
        target=attempt.target,
        scratch=attempt.scratch,
        settled_originals=tuple(settled),
        settled_proofs=tuple(proofs),
        clip_paths=attempt.clip_paths,
        folders=attempt.folders,
    )


def _healed_person(
    clip_results: Sequence[ClipHealResult],
    sealed_units: Sequence[SealedUnit],
    choice: DayBoxChoice,
) -> HealedPerson:
    ordered = tuple(sorted(clip_results, key=lambda item: item.ordinal))
    return HealedPerson(
        units=tuple(sealed.unit for sealed in sealed_units),
        clips=tuple(clip.healed for clip in ordered if clip.healed is not None),
        box=choice.box,
        stretched=choice.stretched,
    )


def _assemble_single(
    attempt: StageAttempt,
    clip_results: Sequence[ClipHealResult],
    sealed: SealedUnit,
    choice: DayBoxChoice,
) -> StageAttemptOutcome:
    ordered = tuple(sorted(clip_results, key=lambda item: item.ordinal))
    healed = _healed_person(ordered, (sealed,), choice)
    clip_records = _all_records_for(ordered)
    note_records = attempt.baseline_records + clip_records
    stage_dir = attempt.scratch.stage_dir()
    worker = _new_worker(
        attempt,
        role="group-single",
        scratch_dir=stage_dir,
        note_records=note_records,
        stage_output_dir=stage_dir,
    )
    _absorb_worker_state(worker, [ctx.worker for ctx in attempt.contexts])
    initial_count = len(note_records)
    captured: dict = {}
    worker._staging_proof_hook = lambda data: captured.update(data)
    coverage = worker._coverage_problem(attempt.person, healed)
    if coverage is not None:
        records = _all_records_for(ordered, group_delta=_note_delta(worker, initial_count))
        return _unfinished_outcome(
            attempt,
            coverage,
            clip_results=ordered,
            records=records,
            messages=_all_messages_for(ordered),
        )
    built = worker._finish_single_unit(attempt.person, healed, sealed.unit)
    group_delta = _note_delta(worker, initial_count)
    group_messages = tuple(worker._run_messages)
    failures, intervals = _all_hardware_for(ordered, worker=worker)
    if not isinstance(built, StagedDay):
        reason = (
            built.reason
            if isinstance(built, PersonResult)
            else "the single Unit did not produce a staged day file"
        )
        records = _all_records_for(ordered, group_delta=group_delta)
        return _unfinished_outcome(
            attempt,
            reason,
            clip_results=ordered,
            records=records,
            messages=_all_messages_for(ordered, group_messages=group_messages),
            hardware_failures=failures,
            encode_intervals=intervals,
            machine_fault=bool(getattr(built, "machine_fault", False)),
        )
    if not captured:
        records = _all_records_for(ordered, group_delta=group_delta)
        return _unfinished_outcome(
            attempt,
            "the single Unit proof facts were not captured, so nothing was staged",
            clip_results=ordered,
            records=records,
            messages=_all_messages_for(ordered, group_messages=group_messages),
            hardware_failures=failures,
            encode_intervals=intervals,
        )
    expectation = tuple(
        sorted(
            dict(captured.get("correction_expectation") or {}).items(),
            key=lambda item: str(item[0]),
        )
    )
    single_proof = SingleUnitProof(
        sealed=sealed,
        facts=captured.get("facts"),
        day_box=captured.get("day_box"),
        accounting=captured.get("accounting"),
        copied_picture=bool(captured.get("copied_picture")),
        picture_seconds=float(captured.get("picture_seconds") or 0.0),
        repaired=bool(captured.get("repaired")),
        exact_required=bool(captured.get("exact_required")),
        proof_only=bool(captured.get("proof_only")),
        correction_expectation=expectation,
    )
    measured, spans, timings = _worker_cache_facts(
        [ctx.worker for ctx in attempt.contexts] + [worker]
    )
    proof = GroupProof(
        route="single",
        target=attempt.target,
        day_box=choice.box,
        stretched=choice.stretched,
        join_partition=None,
        single=single_proof,
        multi=None,
        measured_units=measured,
        declared_spans=spans,
        source_timings=timings,
    )
    unit_result = UnitResult(
        sealed=sealed,
        artifact_role="staged_day",
        artifact_path=built.staged_path,
        measurement=None,
        facts=captured.get("facts"),
        copied_picture=bool(captured.get("copied_picture")),
        exact_required=bool(captured.get("exact_required")),
        repaired=bool(captured.get("repaired")),
        corrected=False,
        proof_only=bool(captured.get("proof_only")),
        escalated=bool(captured.get("exact_required")),
        failure=None,
        messages=group_messages,
    )
    staged = StagedGroup(
        person=attempt.person,
        attempt=attempt.attempt,
        staged_path=built.staged_path,
        final_path=built.final_path,
        record_kind=built.record_kind,
        record_detail=built.record_detail,
        healed=built.healed,
        proof=proof,
        unit_results=(unit_result,),
        authorized_originals=built.authorized_originals,
        auxiliary_records=built.auxiliary_records,
        silenced=built.silenced,
        built_pictures=built.built_pictures,
        folder=built.folder,
        scratch_root=attempt.scratch.root,
        target=attempt.target,
    )
    look = worker._day_looks.get(attempt.person)
    attempt.scratch.prune_except(built.staged_path)
    return StageAttemptOutcome(
        person=attempt.person,
        attempt=attempt.attempt,
        result=PersonResult(person=attempt.person, handled=True),
        staged=staged,
        clip_results=ordered,
        unit_results=(unit_result,),
        records=_all_records_for(ordered, group_delta=group_delta),
        messages=_all_messages_for(ordered, group_messages=group_messages),
        day_look=look,
        hardware_failures=failures,
        encode_intervals=intervals,
        target=attempt.target,
        scratch=attempt.scratch,
        clip_paths=attempt.clip_paths,
        folders=attempt.folders,
    )


def _assemble_multi(
    attempt: StageAttempt,
    clip_results: Sequence[ClipHealResult],
    choice: DayBoxChoice,
    unit_results: Sequence[UnitResult],
) -> StageAttemptOutcome:
    ordered_clips = tuple(sorted(clip_results, key=lambda item: item.ordinal))
    sealed_units = seal_units(ordered_clips)
    by_key = {
        (result.sealed.clip_ordinal, result.sealed.unit_ordinal): result
        for result in unit_results
    }
    ordered_units: List[UnitResult] = []
    for sealed in sealed_units:
        result = by_key.get((sealed.clip_ordinal, sealed.unit_ordinal))
        if result is None:
            return _unfinished_outcome(
                attempt,
                f"the required Unit {sealed.clip_ordinal + 1}/"
                f"{sealed.unit_ordinal + 1} result was missing, so the group "
                "was left unfinished",
                clip_results=ordered_clips,
                unit_results=tuple(unit_results),
            )
        if result.failure is not None or not result.ok:
            failure = result.failure or Failure(
                plain="a required Unit result did not verify"
            )
            reason = say_plainly(failure.plain, failure.detail)
            return _unfinished_outcome(
                attempt,
                reason,
                clip_results=ordered_clips,
                unit_results=tuple(unit_results),
                machine_fault=False,
            )
        ordered_units.append(result)

    healed = _healed_person(ordered_clips, sealed_units, choice)
    first = sealed_units[0]
    final_path = final_path_for_units(
        attempt.scratch.day_folder, attempt.person, sealed_units
    )
    creation_moment = cleanup_engine.clip_moment(first.unit.name)
    day_box = choice.box
    batch = cleanup_engine.CopyBatch()
    for result in ordered_units:
        batch.copies.append(result.artifact_path)
        batch.measurements.append(result.measurement)
        batch.survivors.append(result.sealed.unit)
        batch.repaired += 1 if result.repaired else 0
        batch.corrected += 1 if result.corrected else 0
        batch.escalated += 1 if result.escalated else 0
        batch.proof_only += 1 if result.proof_only else 0
        batch.corrections.extend(result.correction_records)

    clip_records = _all_records_for(ordered_clips, ordered_units)
    note_records = attempt.baseline_records + clip_records
    stage_dir = attempt.scratch.stage_dir()
    worker = _new_worker(
        attempt,
        role="group-joined",
        scratch_dir=stage_dir,
        note_records=note_records,
        stage_output_dir=stage_dir,
    )
    _absorb_worker_state(worker, [ctx.worker for ctx in attempt.contexts])
    initial_count = len(note_records)
    temporary_path = worker._day_temporary_path(
        os.path.dirname(first.unit.path), final_path
    )
    groups = worker._clip_groups(batch.copies)
    scratch: List[str] = []
    state: dict = {}

    def build() -> Optional[Failure]:
        before = len(scratch)
        capture: dict = {}
        try:
            problem, partition = _join_actual(
                worker,
                batch.copies,
                groups,
                temporary_path,
                creation_moment,
                scratch,
            )
            if problem is None:
                problem = worker._verify_copy_join(
                    temporary_path,
                    healed,
                    batch.measurements,
                    partition.groups_joined,
                    require_exact=batch.exact_required,
                    capture=capture,
                )
            if problem is None:
                state["partition"] = partition
                state["exact_required"] = bool(
                    capture.get("exact_required") or batch.exact_required
                )
        except BaseException:
            worker._remove_quietly(temporary_path)
            worker._drop_scratch(scratch, before)
            raise
        if problem is not None:
            worker._remove_quietly(temporary_path)
            worker._drop_scratch(scratch, before)
        return problem

    problem = worker._build_day(attempt.person, build)
    if problem is not None:
        group_delta = _note_delta(worker, initial_count)
        failures, intervals = _all_hardware_for(
            ordered_clips, ordered_units, worker=worker
        )
        reason = say_plainly(problem.plain, problem.detail)
        return _unfinished_outcome(
            attempt,
            reason,
            clip_results=ordered_clips,
            unit_results=tuple(ordered_units),
            records=_all_records_for(
                ordered_clips, ordered_units, group_delta
            ),
            messages=_all_messages_for(
                ordered_clips,
                ordered_units,
                tuple(worker._run_messages),
            ),
            hardware_failures=failures,
            encode_intervals=intervals,
        )

    partition = state.get("partition")
    if partition is None:
        group_delta = _note_delta(worker, initial_count)
        return _unfinished_outcome(
            attempt,
            "the join partition was not recorded, so the group was left unfinished",
            clip_results=ordered_clips,
            unit_results=tuple(ordered_units),
            records=_all_records_for(ordered_clips, ordered_units, group_delta),
            messages=_all_messages_for(
                ordered_clips, ordered_units, tuple(worker._run_messages)
            ),
        )
    exact_required = bool(state.get("exact_required"))

    day_seconds = sum(
        measure.picture_seconds for measure in batch.measurements
    )
    unit_word = worker._units_word(batch.survivors)
    record_detail = (
        f"from {len(batch.survivors)} {unit_word}, {day_seconds:.1f} seconds"
    )
    if batch.repaired or batch.corrected:
        record_detail += ", sound rewritten once to the proved picture end"
        boundaries = [
            str(record.sample_boundary)
            for record in batch.corrections
            if getattr(record, "sample_boundary", None) is not None
        ]
        if boundaries:
            record_detail += (
                f" at sample boundary {', '.join(boundaries)} "
                "at the Fixed Copy check"
            )
    if batch.proof_only:
        record_detail += (
            ", sound end proved on the exact presentation timeline without "
            f"a rewrite for {batch.proof_only} Fixed Copy(s)"
        )
    silenced = [
        clip.original
        for clip in batch.survivors
        if clip.facts.sound_needs_fill and not clip.piece
    ]
    staged = worker._stage_day(
        attempt.person,
        healed,
        temporary_path,
        final_path,
        NOTE_MERGED,
        record_detail,
        lambda _path: None,
        silenced=silenced,
        built_pictures=True,
    )
    worker._remember_day_look(
        attempt.person, day_box, healed.stretched, copied=False
    )
    look = worker._day_looks.get(attempt.person)
    measured, spans, timings = _worker_cache_facts(
        [ctx.worker for ctx in attempt.contexts] + [worker]
    )
    multi_proof = MultiUnitProof(
        healed=healed,
        measurements=tuple(batch.measurements),
        partition=partition,
        day_box=day_box,
        stretched=choice.stretched,
        creation_moment=creation_moment,
        exact_required=exact_required,
        silenced=tuple(silenced),
    )
    proof = GroupProof(
        route="joined",
        target=attempt.target,
        day_box=choice.box,
        stretched=choice.stretched,
        join_partition=partition,
        single=None,
        multi=multi_proof,
        measured_units=measured,
        declared_spans=spans,
        source_timings=timings,
    )
    staged_group = StagedGroup(
        person=attempt.person,
        attempt=attempt.attempt,
        staged_path=staged.staged_path,
        final_path=staged.final_path,
        record_kind=staged.record_kind,
        record_detail=staged.record_detail,
        healed=staged.healed,
        proof=proof,
        unit_results=tuple(ordered_units),
        authorized_originals=staged.authorized_originals,
        auxiliary_records=staged.auxiliary_records,
        silenced=staged.silenced,
        built_pictures=staged.built_pictures,
        folder=staged.folder,
        scratch_root=attempt.scratch.root,
        target=attempt.target,
    )
    group_delta = _note_delta(worker, initial_count)
    group_messages = tuple(worker._run_messages)
    failures, intervals = _all_hardware_for(
        ordered_clips, ordered_units, worker=worker
    )
    attempt.scratch.prune_except(staged.staged_path)
    return StageAttemptOutcome(
        person=attempt.person,
        attempt=attempt.attempt,
        result=PersonResult(person=attempt.person, handled=True),
        staged=staged_group,
        clip_results=ordered_clips,
        unit_results=tuple(ordered_units),
        records=_all_records_for(ordered_clips, ordered_units, group_delta),
        messages=_all_messages_for(
            ordered_clips, ordered_units, group_messages
        ),
        day_look=look,
        hardware_failures=failures,
        encode_intervals=intervals,
        target=attempt.target,
        scratch=attempt.scratch,
        clip_paths=attempt.clip_paths,
        folders=attempt.folders,
    )


def assemble_staged_group(
    attempt: StageAttempt,
    clip_results: Sequence[ClipHealResult],
    choice: DayBoxChoice,
    unit_results: Sequence[UnitResult] = (),
) -> StageAttemptOutcome:
    """Seal Clip/Unit order, finish the group and return immutable proof.

    *unit_results* may arrive in any completion order.  For a multi-Unit group
    every sealed Unit must have one verified copy result; a missing or failed
    Unit leaves the group unfinished instead of dropping it.
    """
    ordered_clips = tuple(sorted(clip_results, key=lambda item: item.ordinal))
    sealed_units = seal_units(ordered_clips)
    if not sealed_units:
        return _assemble_settled(attempt, ordered_clips)
    if len(sealed_units) == 1:
        return _assemble_single(attempt, ordered_clips, sealed_units[0], choice)
    return _assemble_multi(attempt, ordered_clips, choice, unit_results)


def run_stage_attempt(attempt: StageAttempt) -> StageAttemptOutcome:
    """Run survey, healing, Unit copies, join and staged proof for one attempt."""
    clip_results: List[ClipHealResult] = []
    unit_results: List[UnitResult] = []
    try:
        surveys: List[ClipSurveyResult] = []
        for context in attempt.contexts:
            surveys.append(survey_clip(context))
        choice = choose_day_box(surveys)
        for context, survey in zip(attempt.contexts, surveys):
            clip_results.append(heal_clip(context, survey, surveys, choice))
        sealed_units = seal_units(clip_results)
        if len(sealed_units) <= 1:
            return assemble_staged_group(
                attempt, clip_results, choice, ()
            )
        final_path = final_path_for_units(
            attempt.scratch.day_folder, attempt.person, sealed_units
        )
        for sealed in sealed_units:
            result = copy_unit(
                attempt, sealed, choice, final_path=final_path
            )
            unit_results.append(result)
            if not result.ok:
                break
        return assemble_staged_group(
            attempt, clip_results, choice, tuple(unit_results)
        )
    except (
        cleanup_engine.MutationGuardDenied,
        cleanup_engine.HandoffStopRequested,
    ):
        raise
    except BaseException as error:
        if isinstance(error, (KeyboardInterrupt, SystemExit)):
            raise
        records = _all_records_for(clip_results, unit_results)
        records = _unique_records(records, _records_from_contexts(attempt))
        messages = _all_messages_for(clip_results, unit_results)
        failures, intervals = _all_hardware_for(clip_results, unit_results)
        reason = str(error) or type(error).__name__
        return _unfinished_outcome(
            attempt,
            reason,
            clip_results=clip_results,
            unit_results=unit_results,
            records=records,
            messages=messages,
            hardware_failures=failures,
            encode_intervals=intervals,
            machine_fault=isinstance(
                error,
                (
                    cleanup_engine.ClipUnreadable,
                    cleanup_engine.MachineToolFault,
                    cleanup_engine.RepairUnavailable,
                    cleanup_engine.PictureRescueFailed,
                    cleanup_engine.IndexRebuildToolGone,
                ),
            ),
        )


def stage_group_attempt(
    engine: DayCleanup,
    person: str,
    clip_paths: Sequence[str],
    folders: Sequence[str],
    *,
    attempt: int = 1,
    target=None,
    cancel_requested: Optional[Callable[[], bool]] = None,
) -> StageAttemptOutcome:
    planned = plan_stage_attempt(
        engine,
        person,
        clip_paths,
        folders,
        attempt=attempt,
        target=target,
        cancel_requested=cancel_requested,
    )
    return run_stage_attempt(planned)


# ---------------------------------------------------------------------------
# Fresh final-name proof from immutable facts
# ---------------------------------------------------------------------------


def _fresh_verifier(
    proof: GroupProof, base_engine: DayCleanup, *, person: str = ""
) -> Tuple[DayCleanup, str]:
    temp_dir = tempfile.mkdtemp(prefix="tgui-stage-proof-")
    try:
        options = dict(base_engine._boundary_kwargs)
        options.update(
            {
                "hardware_only": True,
                "hardware_target": proof.target,
                "hardware_target_resolver": getattr(
                    base_engine, "_hardware_target_resolver", None
                ),
                "hardware_pin": None,
                "requested_encoder": None,
                "encoder_chooser": None,
                "stage_only": True,
                "scratch_token": hashlib.sha256(
                    f"proof|{temp_dir}".encode("utf-8")
                ).hexdigest()[:8],
                "mutation_guard": None,
                "recycle": None,
                "recycle_probe": lambda: None,
            }
        )
        ledger = options.get("resource_ledger")
        if ledger is not None:
            getter = getattr(ledger, "target_key_for_hardware_target", None)
            options["resource_target_key"] = (
                getter(proof.target) if getter is not None else None
            )
        worker = DayCleanup(base_engine._day_folder, **options)
        worker._mutation_callback = None
        worker._initial_safe_hook = None
        worker._note = DayNote(os.path.join(temp_dir, "proof-note.txt"))
        worker._note_start_count = 0
        worker._measured_units.update(dict(proof.measured_units))
        worker._declared_spans.update(dict(proof.declared_spans))
        worker._source_timings.update(dict(proof.source_timings))
        worker._hardware_only = True
        worker._hardware_target = proof.target
        worker._stage_only = True
        worker._attempt_person = person or "proof"
        worker._ultra_grant_meta = {
            "stage": "final_proof",
            "priority": "final_proof",
            "subtype": "publish",
            "order": (10 ** 6, 0, 4),
            "task": "final_proof",
        }
        return worker, temp_dir
    except BaseException:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise


def prove_final_name(
    proof: GroupProof, final_path: str, verifier: DayCleanup, *, person: str = ""
) -> Optional[str]:
    """Prove *final_path* afresh using only immutable attempt proof facts."""
    worker, temp_dir = _fresh_verifier(proof, verifier, person=person)
    try:
        if proof.route == "single":
            single = proof.single
            if single is None:
                return "the staged proof facts have no single-Unit proof"
            expectation = dict(single.correction_expectation)
            if single.repaired and expectation:
                return worker._prove_corrected_final(
                    final_path,
                    single.sealed.unit.path,
                    single.facts,
                    single.accounting,
                    single.day_box,
                    expectation,
                )
            return worker._verify_against_original(
                single.sealed.unit.path,
                final_path,
                single.facts,
                single.accounting,
                box=single.day_box,
                require_exact=single.exact_required,
            )
        if proof.route == "joined":
            multi = proof.multi
            if multi is None:
                return "the staged proof facts have no joined proof"
            failure = worker._verify_copy_join(
                final_path,
                multi.healed,
                multi.measurements,
                multi.partition.groups_joined,
                require_exact=multi.exact_required,
                final=True,
            )
            if failure is None:
                return None
            return say_plainly(failure.plain, failure.detail)
        return "the staged proof facts name no proof route"
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)

