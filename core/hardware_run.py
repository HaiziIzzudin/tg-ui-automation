"""Isolated hardware-only group builds and the serialized publisher seam.

Ticket 05 owns the first complete ``--hardware-only`` run on one proved target.
The coordinator (a normal :class:`DayCleanup`) freezes the exact group's
Originals and then hands one group to an isolated staged worker.  The worker
reuses every existing survey, ladder, Day Box, Picture Clock, timing, sound,
coverage, join, correction-limit and proof check, but it never moves a day file
to its final name, never writes the shared day note and never recycles or
disposes an Original.

``plan_group_attempt`` -> ``run_group_attempt`` -> ``finish_group_attempt`` is
the per-group attempt API.  Ticket 06 may call ``plan``/``run`` concurrently for
groups with disjoint Originals, source folders, scratch and destinations, and
must call ``finish_group_attempt`` (and every other shared-state step) serially.
Ticket 07 can retry a failed group by planning a fresh attempt number, which
gets fresh scratch names and never reuses output or proof from the failed try.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import tempfile
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from . import promotion_record
from . import recording_exclusion
from .cleanup_engine import (
    NOTE_COMPLETE,
    NOTE_SKIPPED,
    NOTE_SUMMARY,
    DayCleanup,
    NoteRecord,
    PersonResult,
    PromotedDay,
    StagedDay,
    TEMP_PREFIX,
)
from .file_safety import file_content_identity, identity_matches

logger = logging.getLogger(__name__)


class HardwareGroupRefused(Exception):
    """The group could not even be planned safely (for example its freeze)."""


@dataclass(frozen=True)
class FrozenGroupOriginals:
    """The exact Original identities frozen before any group read or build."""

    day_folder: str
    person: str
    bindings: Tuple[promotion_record.OriginalBinding, ...]
    folders: Tuple[str, ...]

    def by_relative(self) -> Dict[str, promotion_record.OriginalBinding]:
        return {item.relative_path.casefold(): item for item in self.bindings}


@dataclass
class GroupAttempt:
    """One isolated worker attempt and the frozen claims it belongs to."""

    person: str
    clip_paths: Tuple[str, ...]
    folders: Tuple[str, ...]
    attempt: int
    freeze: FrozenGroupOriginals
    worker: DayCleanup
    note_dir: str
    baseline_records: int

    def cleanup_scratch(self) -> None:
        shutil.rmtree(self.note_dir, ignore_errors=True)


@dataclass(frozen=True)
class GroupAttemptOutcome:
    """What the worker produced; only ``finish_group_attempt`` may publish it."""

    result: PersonResult
    staged: Optional[StagedDay]
    records: Tuple[NoteRecord, ...]
    messages: Tuple[str, ...]
    day_look: Optional[object]
    hardware_failures: Tuple[object, ...] = ()
    encode_intervals: Tuple[object, ...] = ()


def _scratch_token(run_token: str, person: str, attempt: int) -> str:
    payload = f"{run_token}|{person}|{attempt}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:8]


def freeze_group_originals(
    day_folder: str,
    person: str,
    clip_paths: Sequence[str],
    folders: Sequence[str],
) -> FrozenGroupOriginals:
    """Freeze every existing Original in the exact group before the build.

    Files already present in a shared Person Folder belong to the frozen known
    set as preserved Originals too: they are not authorized for disposal and
    must not be mistaken for a new Original that appeared after staging.
    """
    existing = [str(path) for path in clip_paths if os.path.isfile(str(path))]
    resolved_folders: List[str] = []
    seen = set()
    for folder in list(folders or ()) + [
        os.path.dirname(path) for path in existing
    ]:
        if not folder:
            continue
        key = os.path.normcase(os.path.abspath(str(folder)))
        if key in seen:
            continue
        seen.add(key)
        resolved_folders.append(os.path.abspath(str(folder)))
    known = list(existing)
    known_keys = {os.path.normcase(os.path.abspath(path)) for path in existing}
    for folder in resolved_folders:
        if not os.path.isdir(folder):
            continue
        for root, _dirs, names in os.walk(folder):
            for name in names:
                if name.startswith(TEMP_PREFIX):
                    continue
                path = os.path.abspath(os.path.join(root, name))
                if not os.path.isfile(path):
                    continue
                key = os.path.normcase(path)
                if key in known_keys:
                    continue
                known_keys.add(key)
                known.append(path)
    try:
        bindings = promotion_record.freeze_originals(day_folder, known)
    except promotion_record.PromotionRecordError as error:
        raise HardwareGroupRefused(str(error)) from error
    return FrozenGroupOriginals(
        day_folder=os.path.abspath(day_folder),
        person=person,
        bindings=bindings,
        folders=tuple(resolved_folders),
    )


def plan_group_attempt(
    engine: DayCleanup,
    person: str,
    clip_paths: Sequence[str],
    folders: Sequence[str],
    *,
    attempt: int = 1,
    target=None,
    cancel_requested=None,
    repair_reserve_hook=None,
) -> GroupAttempt:
    """Freeze the group's Originals and create its isolated staged worker."""
    selected = target if target is not None else engine._hardware_target
    if selected is None:
        raise HardwareGroupRefused(
            "hardware-only mode has no proved hardware target for this group"
        )
    freeze = freeze_group_originals(
        engine._day_folder, person, clip_paths, folders
    )
    token = _scratch_token(engine._run_token, person, attempt)
    safe_person = "".join(ch if ch.isalnum() else "_" for ch in person)[:24]
    note_dir = tempfile.mkdtemp(
        prefix=f"tgui-cleanup-{engine._run_token}-{safe_person}-{attempt}-"
    )
    note_path = os.path.join(note_dir, "worker-day-note.txt")
    try:
        worker = engine._spawn_group_worker(
            hardware_target=selected,
            scratch_token=token,
            note_path=note_path,
            note_records=tuple(engine._note.all_records()),
            layout_day=engine._layout_day,
            folder_records=dict(engine._folder_records),
            settled=set(engine._settled),
            active_folders=folders,
            active_paths=clip_paths,
        )
    except BaseException:
        shutil.rmtree(note_dir, ignore_errors=True)
        raise
    worker._attempt_person = person
    if cancel_requested is not None:
        parent_stop = worker._stop_requested

        def combined_stop():
            try:
                if cancel_requested():
                    return True
            except Exception:
                pass
            if parent_stop is not None:
                return bool(parent_stop())
            return False

        worker._stop_requested = combined_stop
        worker._cancel_requested = cancel_requested
    if repair_reserve_hook is not None:
        worker._repair_reserve_hook = repair_reserve_hook
    return GroupAttempt(
        person=person,
        clip_paths=tuple(clip_paths),
        folders=tuple(folders or ()),
        attempt=attempt,
        freeze=freeze,
        worker=worker,
        note_dir=note_dir,
        baseline_records=len(engine._note.all_records()),
    )


def run_group_attempt(attempt: GroupAttempt) -> GroupAttemptOutcome:
    """Run only the worker's private build; no shared state or publication."""
    worker = attempt.worker
    try:
        result = worker.finish_person(attempt.person, list(attempt.clip_paths))
        staged = worker._staged_result
        all_records = worker._note.all_records()
        records = tuple(all_records[attempt.baseline_records :])
        messages = tuple(worker._run_messages)
        look = worker._day_looks.get(attempt.person)
        failures = tuple(getattr(worker, "_hardware_failures", ()) or ())
        intervals = tuple(
            getattr(worker, "_hardware_encode_intervals", ()) or ()
        )
    finally:
        attempt.cleanup_scratch()
    return GroupAttemptOutcome(
        result=result,
        staged=staged,
        records=records,
        messages=messages,
        day_look=look,
        hardware_failures=failures,
        encode_intervals=intervals,
    )


def _apply_records(engine: DayCleanup, records: Sequence[NoteRecord]) -> None:
    if engine._note is None:
        return
    for record in records:
        if record.kind in (NOTE_SUMMARY, NOTE_COMPLETE):
            continue
        engine._note.append_once(
            NoteRecord(kind=record.kind, path=record.path, detail=record.detail)
        )


def _apply_messages(engine: DayCleanup, messages: Sequence[str]) -> None:
    for message in messages:
        if message not in engine._run_messages:
            engine._run_messages.append(message)


def _apply_day_look(engine: DayCleanup, person: str, look) -> None:
    if look is not None and person not in engine._day_looks:
        engine._day_looks[person] = look


def _frozen_problem(
    freeze: FrozenGroupOriginals, staged_path: str
) -> str:
    """Recheck every frozen identity and reject any late Original."""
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
    frozen_keys = {relative.casefold() for relative in frozen}
    for folder in freeze.folders:
        if not os.path.isdir(folder):
            continue
        for root, _dirs, names in os.walk(folder):
            for name in names:
                if name.startswith(TEMP_PREFIX):
                    continue
                path = os.path.join(root, name)
                relative = os.path.relpath(path, freeze.day_folder).replace(
                    os.sep, "/"
                )
                if relative.casefold() in frozen_keys:
                    continue
                return (
                    f"a late Original '{relative}' appeared after staging, so "
                    "nothing was published and every Original stays where it lies"
                )
    if not os.path.isfile(staged_path):
        return "the staged artifact disappeared before publication"
    return ""


def _record_still_in_ledger(day_folder: str, token: Optional[str]) -> bool:
    if not token:
        return False
    records, problem = promotion_record.read_promotion_ledger(day_folder)
    if records is None:
        return True
    return any(record.token == token for record in records)


def _recording_hold_reason(error: Exception) -> str:
    if isinstance(error, recording_exclusion.RecordingInputBusy):
        return (
            "publishing a day file was deferred because an input Clip is still "
            "open for writing or cannot be protected against a writer; every "
            "Original stays where it lies"
        )
    if isinstance(error, recording_exclusion.RecordingExclusionBusy):
        return (
            "publishing a day file was deferred because a recorder is starting "
            "or still writing a protected folder; every Original stays where "
            "it lies"
        )
    return (
        "publishing a day file was deferred because recording safety could not "
        f"be verified ({error}); every Original stays where it lies"
    )


def _publish_staged(
    engine: DayCleanup,
    attempt: GroupAttempt,
    staged: StagedDay,
    outcome: GroupAttemptOutcome,
) -> PersonResult:
    person = attempt.person
    try:
        scope = recording_exclusion.acquire_finish_scope(
            engine._day_folder,
            person,
            attempt.freeze.bindings,
            extra_folders=attempt.freeze.folders,
        )
    except recording_exclusion.RecordingExclusionUnavailable as error:
        return _refuse(
            engine,
            person,
            staged,
            _recording_hold_reason(error),
            outcome,
        )
    previous_scope = getattr(engine, "_active_recording_exclusion", None)
    engine._active_recording_exclusion = scope
    try:
        return _publish_staged_under_exclusion(
            engine, attempt, staged, outcome
        )
    finally:
        engine._active_recording_exclusion = previous_scope
        scope.release()


def _publish_staged_under_exclusion(
    engine: DayCleanup,
    attempt: GroupAttempt,
    staged: StagedDay,
    outcome: GroupAttemptOutcome,
) -> PersonResult:
    person = attempt.person
    filed = _frozen_problem(attempt.freeze, staged.staged_path)
    if filed:
        return _refuse(engine, person, staged, filed, outcome)

    frozen = attempt.freeze.by_relative()
    authorized: List[promotion_record.OriginalBinding] = []
    seen = set()
    for path in staged.authorized_originals:
        relative = os.path.relpath(
            os.path.abspath(path), os.path.abspath(engine._day_folder)
        ).replace(os.sep, "/")
        key = relative.casefold()
        binding = frozen.get(key)
        if binding is None:
            return _refuse(
                engine,
                person,
                staged,
                "an Original the worker admitted for disposal was not part of "
                "the frozen group set, so nothing was published",
                outcome,
            )
        if key in seen:
            continue
        seen.add(key)
        authorized.append(binding)
    preserved = [
        binding
        for key, binding in frozen.items()
        if key not in seen
    ]

    for path in staged.authorized_originals:
        engine._capture_disposition_identity(path)

    def prove_final(final_path: str, _record) -> Optional[str]:
        return staged.prove_final(final_path)

    def record_outcome(record) -> None:
        _apply_records(engine, outcome.records)
        engine._note_healing(staged.healed)
        engine._note.append(
            NoteRecord(
                record.record_kind,
                path=record.destination,
                detail=record.record_detail,
            )
        )
        for kind, path, detail in record.auxiliary_records:
            engine._note.append_once(
                NoteRecord(kind=kind, path=path, detail=detail)
            )
        engine._say_the_day_is_written(person, staged.healed)

    def recycle(path: str) -> None:
        engine._recycle_promoted_original(path)

    def dispose_folder(_person: str, folder: str) -> None:
        promoted = PromotedDay(
            person=person,
            person_folder=folder,
            day_file=staged.final_path,
            missing_seconds=staged.healed.missing_seconds,
            folders=attempt.folders or (folder,),
        )
        engine._dispose_person_folder(promoted)

    publisher = promotion_record.PromotionPublisher(
        engine._day_folder,
        guard=engine._guard_mutation,
        scope=getattr(engine, "_active_recording_exclusion", None),
        prove_final=prove_final,
        record_outcome=record_outcome,
        recycle=recycle,
        dispose_folder=dispose_folder,
        check_guards=engine._promotion_guard_problem,
    )
    source_folders = tuple(attempt.freeze.folders or ())
    closeout_folders = tuple(
        dict.fromkeys(
            list(attempt.freeze.folders or ())
            + [staged.folder, os.path.dirname(staged.final_path)]
        )
    )
    publication = publisher.publish(
        person=person,
        staged_path=staged.staged_path,
        final_path=staged.final_path,
        originals=tuple(authorized),
        preserved_originals=tuple(preserved),
        record_kind=staged.record_kind,
        record_detail=staged.record_detail,
        auxiliary_records=staged.auxiliary_records,
        group_name=person,
        source_folders=source_folders,
        closeout_folders=closeout_folders,
        proof=staged.proof,
    )
    if publication.status == "published":
        _apply_messages(engine, outcome.messages)
        _apply_day_look(engine, person, outcome.day_look)
        if publication.disposal_pending:
            detail = publication.reason or (
                "an authorized Original was not recycled"
            )
            message = (
                f"{person}: the day file is published; disposal of authorized "
                f"Originals is pending ({detail})"
            )
            logger.warning(message)
            engine._run_messages.append(message)
            if engine._note is not None:
                engine._note.append_once(
                    NoteRecord(
                        NOTE_SKIPPED,
                        path=publication.record.destination
                        if publication.record is not None
                        else os.path.basename(staged.final_path),
                        detail=f"published; disposal pending: {detail}",
                    )
                )
        return PersonResult(person=person, handled=True)

    reason = publication.reason or (
        "the hardware-only publication was refused, so the group was left "
        "unfinished"
    )
    retained = _record_still_in_ledger(
        engine._day_folder,
        publication.record.token if publication.record is not None else None,
    )
    if not retained:
        engine._remove_quietly(staged.staged_path)
    return _refuse(
        engine, person, staged, reason, outcome, keep_staged=retained
    )


def _refuse(
    engine: DayCleanup,
    person: str,
    staged: StagedDay,
    reason: str,
    outcome: GroupAttemptOutcome,
    *,
    keep_staged: bool = False,
) -> PersonResult:
    _apply_records(engine, outcome.records)
    _apply_messages(engine, outcome.messages)
    if not keep_staged:
        engine._remove_quietly(staged.staged_path)
    note_path = engine._relative(staged.final_path)
    if engine._note is not None:
        engine._note.append_once(
            NoteRecord(NOTE_SKIPPED, path=note_path, detail=reason)
        )
    logger.error(f"{person}: {reason}")
    return PersonResult.failed(person, reason, machine_fault=True)


def finish_group_attempt(
    engine: DayCleanup,
    attempt: GroupAttempt,
    outcome: GroupAttemptOutcome,
) -> PersonResult:
    """Coordinator-only step: apply records and publish one staged result.

    Every shared write (shared day note, promotion record, final-name move,
    Original recycle and folder closeout scheduling) happens here, serialized
    by the caller.  The worker itself never reached any of them.
    """
    result = outcome.result
    if not result.handled:
        _apply_records(engine, outcome.records)
        _apply_messages(engine, outcome.messages)
        return result
    if result.settled or outcome.staged is None:
        _apply_records(engine, outcome.records)
        _apply_messages(engine, outcome.messages)
        _apply_day_look(engine, attempt.person, outcome.day_look)
        return result
    return _publish_staged(engine, attempt, outcome.staged, outcome)
