"""Multi-GPU coordinator for ``--hardware-only`` Daily Cleanup.

Ticket 06 owns scheduling, admission, frozen claims, disk reservations,
ordered publication/reporting and safe cancellation around the isolated
per-group worker from ticket 05.  Ticket 07 can reuse the device-slot and
claim seams here for a whole-group replacement while keeping its attempt
accounting active.
"""

from __future__ import annotations

import logging
import os
import tempfile
import threading
from dataclasses import dataclass, field, replace
from typing import Dict, List, Optional, Sequence, Tuple

from . import clip_normalizer, hardware_encoding, hardware_run
from .cleanup_engine import (
    NOTE_EMPTY,
    NOTE_LOST,
    NOTE_SKIPPED,
    TEMP_PREFIX,
    DayCleanup,
    DayLayout,
    DayResult,
    GroupPlan,
    HandoffStopRequested,
    MutationGuardDenied,
    NoteRecord,
    PersonResult,
    _gigabytes,
)

logger = logging.getLogger(__name__)
HandoffStopRequestedTypes = (HandoffStopRequested, MutationGuardDenied)


def _norm(path: str) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _volume_key(path: str) -> str:
    drive, _rest = os.path.splitdrive(os.path.abspath(str(path)))
    return drive.casefold() if drive else "/"


def _folders_overlap(first: str, second: str) -> bool:
    a = _norm(first).rstrip("\\/")
    b = _norm(second).rstrip("\\/")
    if not a or not b:
        return False
    if a == b:
        return True
    return a.startswith(b + os.sep) or b.startswith(a + os.sep)


@dataclass(frozen=True)
class GroupClaim:
    """Frozen claims one exact group owns until its result is reported."""

    person: str
    original_paths: frozenset
    original_ids: frozenset
    folders: Tuple[str, ...]
    destination_name: str
    scratch_key: str


def build_claim(engine: DayCleanup, index: int, plan: GroupPlan) -> GroupClaim:
    person = plan.group.person
    clip_paths = [clip.path for clip in plan.group.clips]
    original_paths = frozenset(_norm(path) for path in clip_paths)
    ids = set()
    for path in clip_paths:
        try:
            info = os.stat(path)
        except OSError:
            continue
        ids.add((int(info.st_dev), int(info.st_ino)))
    folders = set()
    for folder in plan.group.folders or ():
        if folder:
            folders.add(_norm(folder))
    for path in clip_paths:
        folders.add(_norm(os.path.dirname(path)))
    return GroupClaim(
        person=person,
        original_paths=original_paths,
        original_ids=frozenset(ids),
        folders=tuple(sorted(folders)),
        destination_name=plan.planned_name or "",
        scratch_key=f"{person}|{index}",
    )


def claims_conflict(engine: DayCleanup, first: GroupClaim, second: GroupClaim) -> bool:
    if first.person == second.person or first.scratch_key == second.scratch_key:
        return True
    if first.original_paths & second.original_paths:
        return True
    if first.original_ids and second.original_ids and (
        first.original_ids & second.original_ids
    ):
        return True
    for left in first.folders:
        for right in second.folders:
            if _folders_overlap(left, right):
                return True
    if first.destination_name and second.destination_name:
        if engine._same_destination_slot(
            first.destination_name, second.destination_name
        ):
            return True
    return False


@dataclass
class DiskReservation:
    """Future-growth reservation for one active/staged group."""

    group_index: int
    token: str
    note_dir: str
    base_peaks: Dict[str, int]
    day_volume: str
    repair_reserve: int = 0
    retired_tokens: list = None
    retired_note_dirs: list = None

    def __post_init__(self) -> None:
        self.retired_tokens = list(self.retired_tokens or [])
        self.retired_note_dirs = list(self.retired_note_dirs or [])

    def written_by_volume(self, day_folder: str) -> Dict[str, int]:
        found: Dict[str, int] = {}
        if not self.token:
            return found
        prefix = f"{TEMP_PREFIX}{self.token}-"
        for root, _dirs, names in os.walk(day_folder):
            for name in names:
                if not name.startswith(prefix):
                    continue
                path = os.path.join(root, name)
                try:
                    size = os.path.getsize(path)
                except OSError:
                    continue
                key = _volume_key(path)
                found[key] = found.get(key, 0) + int(size)
        if self.note_dir and os.path.isdir(self.note_dir):
            for root, _dirs, names in os.walk(self.note_dir):
                for name in names:
                    path = os.path.join(root, name)
                    try:
                        size = os.path.getsize(path)
                    except OSError:
                        continue
                    key = _volume_key(path)
                    found[key] = found.get(key, 0) + int(size)
        return found

    def note_dirs(self) -> List[str]:
        found = []
        if self.note_dir:
            found.append(self.note_dir)
        for path in self.retired_note_dirs:
            if path and path not in found:
                found.append(path)
        return found

    def future_growth(self, volume: str, day_folder: str) -> int:
        written = self.written_by_volume(day_folder).get(volume, 0)
        peak = self.base_peaks.get(volume, 0)
        if volume == self.day_volume:
            peak += self.repair_reserve
        return max(0, peak - written)


@dataclass
class GroupAttempt:
    index: int
    plan: GroupPlan
    person: str
    clip_paths: Tuple[str, ...]
    pending: Tuple[str, ...]
    folders: Tuple[str, ...]
    claim: GroupClaim
    state: str = "pending"  # pending, running, done, reported
    pre_failed: Optional[PersonResult] = None
    pre_kind: str = ""
    target: object = None
    attempt: object = None
    outcome: object = None
    error: str = ""
    worker_stop: bool = False
    done: bool = False
    started: bool = False
    thread: object = None
    holder: Optional[DiskReservation] = None
    adapter_identity: str = ""
    claims_held: bool = False
    device_held: bool = False
    results_before: set = field(default_factory=set)
    publish_started: bool = False
    disk_deferred_logged: bool = False
    attempts_used: int = 0
    failed_targets: set = field(default_factory=set)
    failed_attempts: list = field(default_factory=list)
    retry_requested: bool = False
    replacement_attempted: bool = False
    is_retry: bool = False


_target_words = hardware_encoding.target_words


def _target_key(target) -> tuple:
    if target is None:
        return ("", "", "")
    return (
        target.adapter.identity,
        target.encoder.name,
        target.binding.selector,
    )


class HardwareCoordinator:
    """Own the multi-GPU run's shared state; workers only own their attempt."""

    def __init__(self, engine: DayCleanup, layout: DayLayout, left: List[PersonResult]):
        self.engine = engine
        self.layout = layout
        self.left = left
        self.gate = engine._gate
        self.plans = engine._plan_exact_groups(layout)
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.cancel_event = threading.Event()
        self.groups: Dict[int, GroupAttempt] = {}
        self.kinds: Dict[int, str] = {}
        self.holders: Dict[int, DiskReservation] = {}
        self.busy_adapters: set = set()
        self.usage: Dict[str, int] = {}
        self.next_index = 0
        self.stopping = False
        self.reported: set = set()
        self._last_disk_person = ""
        # Runtime target availability for this invocation only.
        self.quarantined_adapters: set = set()
        self.quarantined_targets: set = set()
        self.busy_targets: set = set()
        self.busy_reprobe_called: set = set()
        self.busy_reprobe_inflight: set = set()
        self._reprobe_stop = threading.Event()
        self._reprobe_threads: list = []
        self._encode_intervals: list = []
        self.day_volume = _volume_key(engine._day_folder)
        targets = tuple(getattr(engine, "_hardware_targets", ()) or ())
        if not targets and engine._hardware_target is not None:
            targets = (engine._hardware_target,)
        if engine._hardware_pin is not None:
            targets = tuple(
                target
                for target in targets
                if target.encoder.name == engine._hardware_pin
            )
        self.targets = targets
        self.adapter_order: Dict[str, int] = {}
        for target in targets:
            self.adapter_order.setdefault(target.adapter.identity, len(self.adapter_order))
        self._classify()

    # ------------------------------------------------------------------
    # Plan classification and ordered barriers
    # ------------------------------------------------------------------

    def _classify(self) -> None:
        engine = self.engine
        failed_key = {item.person for item in self.left}
        for index, plan in enumerate(self.plans):
            person = plan.group.person
            if person in failed_key or person in engine._recovery_handled:
                self.kinds[index] = "skip"
                continue
            pending = [clip.path for clip in plan.group.clips if not engine._is_handled(clip.path)]
            held_existing = [clip.path for clip in plan.group.clips if os.path.exists(clip.path)]
            if plan.hold and (
                pending or held_existing or plan.promotion_hold
            ):
                self.kinds[index] = "holdwork"
                continue
            if not pending:
                self.kinds[index] = "nowork"
                continue
            recorded_result = (
                plan.recorded[0]
                if plan.recorded
                else engine._named_day_file_for(person)
            )
            if recorded_result is not None:
                self.kinds[index] = "recorded"
                continue
            clip_paths = tuple(clip.path for clip in plan.group.clips)
            folders = tuple(plan.group.folders or ())
            self.kinds[index] = "work"
            self.groups[index] = GroupAttempt(
                index=index,
                plan=plan,
                person=person,
                clip_paths=clip_paths,
                pending=tuple(pending),
                folders=folders,
                claim=build_claim(engine, index, plan),
            )

    def _precheck(self, plan: GroupPlan, pending: Sequence[str]) -> Tuple[Optional[PersonResult], str]:
        """Run the existing guard and strict-prior checks before any build."""
        engine = self.engine
        person = plan.group.person
        if engine._input_guard is not None and (
            pending
            or engine._named_day_file_for(person) is not None
            or engine._unrecorded_day_file_for(person) is not None
            or engine._legacy_day_file_for(person) is not None
            or engine._stale_handled_originals(person)
        ):
            guard_problem = engine._guard_recheck("processing")
            if guard_problem is not None:
                return (
                    PersonResult.failed(person, guard_problem, machine_fault=True),
                    "guard",
                )
        if engine._strict_prior_results:
            prior_problem = engine._strict_prior_problem(person, list(pending))
            if prior_problem is not None:
                return PersonResult.failed(person, prior_problem), "prior"
        return None, ""

    def _record_pre_failure(self, group: GroupAttempt, result: PersonResult, kind: str) -> None:
        engine = self.engine
        self.left.append(result)
        engine._record_group_outcome(group.person, "unfinished", result.reason)
        logger.error(f"{group.person}: {result.reason}")

    def _run_holdwork(self, plan: GroupPlan) -> Optional[DayResult]:
        engine = self.engine
        person = plan.group.person
        pending = [clip.path for clip in plan.group.clips if not engine._is_handled(clip.path)]
        held_existing = [clip.path for clip in plan.group.clips if os.path.exists(clip.path)]
        engine._record_group_outcome(person, "unfinished", plan.hold)
        for path in pending or held_existing:
            relative = engine._relative(path).replace("\\", "/")
            detail = plan.hold
            claim_problem = engine._receipt_claim_problems.get(relative)
            if claim_problem:
                detail += (
                    "; the recovery record claim was not accepted: "
                    f"{claim_problem}"
                )
            engine._note.append_once(
                NoteRecord(NOTE_SKIPPED, path=relative, detail=detail)
            )
            engine._pending_original_paths.add(relative)
        logger.error(f"{person}: {plan.hold}.")
        self.left.append(PersonResult.failed(person, plan.hold))
        return None

    def _run_nowork(self, plan: GroupPlan) -> Optional[DayResult]:
        engine = self.engine
        note = engine._note
        person = plan.group.person
        clip_paths = [clip.path for clip in plan.group.clips]
        folders = plan.group.folders
        promoted_result = (
            plan.recorded[0]
            if plan.recorded
            else engine._named_day_file_for(person)
        )
        legacy = engine._legacy_day_file_for(person)
        if legacy is not None and promoted_result is None:
            if not engine._gate_before_person(person):
                return engine._stopped_at_gate(self.layout, self.left)
            engine._gate_person_started(person)
            engine._active_group_folders = folders or (
                os.path.dirname(legacy[1]),
            )
            engine._active_group_paths = tuple(clip_paths)
            try:
                result = engine._recover_legacy_day_file(person, legacy)
            finally:
                engine._gate_person_ended(person)
                engine._active_group_folders = ()
                engine._active_group_paths = ()
            if not result.handled:
                self.left.append(result)
                engine._record_group_outcome(person, "unfinished", result.reason)
            else:
                engine._record_group_outcome(
                    person, "already", os.path.basename(legacy[1])
                )
            return None
        if promoted_result is not None and (
            legacy is not None or engine._stale_handled_originals(person)
        ):
            if not engine._gate_before_person(person):
                return engine._stopped_at_gate(self.layout, self.left)
            engine._gate_person_started(person)
            engine._active_group_folders = folders or (
                _person_folder_path(engine, person),
            )
            engine._active_group_paths = tuple(clip_paths)
            try:
                finished = engine._finish_stale_handled_originals(
                    person, promoted_result
                )
            finally:
                engine._gate_person_ended(person)
                engine._active_group_folders = ()
                engine._active_group_paths = ()
            if not finished.handled:
                self.left.append(finished)
                engine._record_group_outcome(person, "unfinished", finished.reason)
            else:
                engine._record_group_outcome(
                    person, "already", os.path.basename(promoted_result)
                )
            return None
        if promoted_result is not None:
            engine._schedule_promoted_folder_closeout(person, promoted_result)
            engine._record_group_outcome(
                person, "already", os.path.basename(promoted_result)
            )
            return None
        verdicts = [
            clip.path
            for clip in plan.group.clips
            if any(
                record.kind in (NOTE_LOST, NOTE_EMPTY)
                and record.path
                and record.path.replace("\\", "/")
                == engine._relative(clip.path).replace("\\", "/")
                for record in note.all_records()
            )
        ]
        if verdicts:
            engine._record_group_outcome(person, "settled", "")
        for clip in plan.group.clips:
            relative = engine._relative(clip.path).replace("\\", "/")
            if os.path.exists(clip.path) and any(
                record.kind in (NOTE_LOST, NOTE_EMPTY)
                and record.path
                and record.path.replace("\\", "/") == relative
                for record in note.all_records()
            ):
                engine._protected_original_paths.add(relative)
        return None

    def _run_recorded(self, plan: GroupPlan) -> Optional[DayResult]:
        engine = self.engine
        person = plan.group.person
        pending = [clip.path for clip in plan.group.clips if not engine._is_handled(clip.path)]
        clip_paths = [clip.path for clip in plan.group.clips]
        folders = plan.group.folders
        failed, _kind = self._precheck(plan, pending)
        if failed is not None:
            self.left.append(failed)
            engine._record_group_outcome(person, "unfinished", failed.reason)
            return None
        recorded_result = (
            plan.recorded[0]
            if plan.recorded
            else engine._named_day_file_for(person)
        )
        if recorded_result is None:
            return None
        if not engine._gate_before_person(person):
            return engine._stopped_at_gate(self.layout, self.left)
        engine._gate_person_started(person)
        engine._active_group_folders = folders
        engine._active_group_paths = tuple(clip_paths)
        results_before = set(engine._recorded_results_for_group(person))
        try:
            if engine.merge_leftovers:
                finished = engine._merge_leftovers_into_day(
                    person, recorded_result, pending
                )
            else:
                finished = engine._finish_leftover_originals(
                    person, recorded_result, pending
                )
        finally:
            engine._gate_person_ended(person)
            engine._active_group_folders = ()
            engine._active_group_paths = ()
        if not finished.handled:
            self.left.append(finished)
            engine._record_group_outcome(person, "unfinished", finished.reason)
        elif engine.merge_leftovers:
            kind, detail = engine._group_result_kind(
                person, finished, results_before
            )
            engine._record_group_outcome(person, kind, detail)
        else:
            detail = os.path.basename(recorded_result)
            still = [path for path in pending if os.path.exists(path)]
            if still:
                detail += ", pending Originals kept"
            engine._record_group_outcome(person, "already", detail)
        return None

    # ------------------------------------------------------------------
    # Scheduling helpers
    # ------------------------------------------------------------------

    def _has_claims_conflict(self, group: GroupAttempt) -> bool:
        for other in self.groups.values():
            if other is group or not other.claims_held:
                continue
            if claims_conflict(self.engine, group.claim, other.claim):
                return True
        return False

    def _target_allowed(self, target, group: Optional[GroupAttempt] = None) -> bool:
        if target.encoder.name not in hardware_encoding.hardware_encoder_names():
            return False
        if target.adapter.identity in self.quarantined_adapters:
            return False
        key = _target_key(target)
        if key in self.quarantined_targets or key in self.busy_targets:
            return False
        if group is not None and key in group.failed_targets:
            return False
        if getattr(self.engine, "_hardware_pin", None) is not None:
            if target.encoder.name != self.engine._hardware_pin:
                return False
        return True

    def _allowed_targets(self, group: Optional[GroupAttempt] = None) -> List[object]:
        return [
            target for target in self.targets if self._target_allowed(target, group)
        ]

    def _select_target(self, group: Optional[GroupAttempt] = None):
        idle = [
            target
            for target in self._allowed_targets(group)
            if target.adapter.identity not in self.busy_adapters
        ]
        if not idle:
            return None
        h265 = [
            target
            for target in idle
            if target.codec_family == clip_normalizer.FAMILY_H265
        ]
        pool = h265 or idle

        def order(target):
            identity = target.adapter.identity
            return (
                self.usage.get(identity, 0),
                self.adapter_order.get(identity, 10 ** 6),
                self.targets.index(target),
            )

        return min(pool, key=order)

    def _gate_poll(self) -> None:
        gate = self.gate
        if gate is None:
            return
        poll = getattr(gate, "parallel_poll", None)
        if poll is not None:
            try:
                poll()
            except Exception as error:
                logger.debug(f"The Processing Gate could not be polled: {error}")

    def _gate_try_admit(self) -> bool:
        gate = self.gate
        if gate is None:
            return True
        admit = getattr(gate, "parallel_try_admit", None)
        if admit is not None:
            try:
                return bool(admit())
            except Exception:
                return False
        before = getattr(gate, "before_person", None)
        if before is not None:
            try:
                return bool(before(""))
            except Exception:
                return False
        return True

    def _gate_started(self, person: str) -> None:
        gate = self.gate
        if gate is None:
            return
        method = getattr(gate, "parallel_started", None)
        if method is not None:
            try:
                method(person)
            except Exception:
                pass

    def _gate_ended(self, person: str) -> None:
        gate = self.gate
        if gate is None:
            return
        method = getattr(gate, "parallel_ended", None)
        if method is not None:
            try:
                method(person)
            except Exception:
                pass

    def _candidate_weights(self, group: GroupAttempt) -> Optional[int]:
        return self.engine._clip_bytes(list(group.pending))

    def _voice(self, person: str, free: int, needed: int, weights: int, floor: int, aggregate: int) -> str:
        return (
            f"{person}'s day needs {_gigabytes(needed)} GB free at peak (twice "
            f"its {_gigabytes(weights)} GB of Clips"
            + (
                f", plus {_gigabytes(aggregate)} GB reserved for other groups"
                if aggregate
                else ""
            )
            + f", keeping {_gigabytes(floor)} GB clear for recording), but only "
            f"{_gigabytes(free)} GB is free. Nothing was touched."
        )

    def _relevant_volumes(self, include_temp: bool = True) -> Dict[str, str]:
        """Return one real path per volume that this run may write on."""
        volumes: Dict[str, str] = {self.day_volume: str(self.engine._day_folder)}
        paths = []
        for holder in self.holders.values():
            paths.extend(holder.note_dirs())
        if include_temp:
            paths.append(tempfile.gettempdir())
        for path in paths:
            if not path:
                continue
            key = _volume_key(path)
            if key not in volumes:
                volumes[key] = path
        return volumes

    def _disk_problem_for_candidate(self, group: GroupAttempt, weights: int) -> Optional[str]:
        rule = self.engine._disk_rule
        if rule.ignore:
            return None
        needed = rule.room_needed(weights)
        floor = rule.floor_bytes()
        for volume, probe_path in self._relevant_volumes().items():
            try:
                free = self.engine._free_space_bytes(probe_path)
            except OSError as error:
                return f"free space could not be read ({error}), so nothing was done"
            aggregate = sum(
                holder.future_growth(volume, self.engine._day_folder)
                for holder in self.holders.values()
            )
            volume_needed = needed if volume == self.day_volume else 0
            if free >= volume_needed + aggregate + floor:
                continue
            self.engine._space_was_tight = True
            if volume == self.day_volume:
                song = self._voice(
                    group.person,
                    free,
                    volume_needed + aggregate,
                    weights,
                    floor,
                    aggregate,
                )
            else:
                song = (
                    f"{group.person}'s day needs room on scratch volume "
                    f"{volume}: reserved {_gigabytes(volume_needed + aggregate)} GB "
                    f"at peak, keeping {_gigabytes(floor)} GB clear for recording, "
                    f"but only {_gigabytes(free)} GB is free. Nothing was touched."
                )
            logger.warning(song)
            return song
        return None

    def _disk_problem_existing(self, changed: Optional[DiskReservation] = None) -> Optional[str]:
        rule = self.engine._disk_rule
        if rule.ignore:
            return None
        floor = rule.floor_bytes()
        for volume, probe_path in self._relevant_volumes(include_temp=False).items():
            try:
                free = self.engine._free_space_bytes(probe_path)
            except OSError as error:
                return f"free space could not be read ({error}), so nothing was done"
            aggregate = sum(
                holder.future_growth(volume, self.engine._day_folder)
                for holder in self.holders.values()
            )
            if free >= aggregate + floor:
                continue
            self.engine._space_was_tight = True
            where = "" if volume == self.day_volume else f" on volume {volume}"
            return (
                f"the repair needs room at peak{where} (reserved for active and "
                f"staged groups: {_gigabytes(aggregate)} GB, keeping "
                f"{_gigabytes(floor)} GB clear for recording), but only "
                f"{_gigabytes(free)} GB is free. Nothing was touched."
            )
        return None

    def _reserve_repair(self, group: GroupAttempt, reserve_bytes: int) -> Optional[str]:
        with self.lock:
            holder = group.holder
            if holder is None:
                return None
            if self.engine._disk_rule.ignore:
                holder.repair_reserve += int(reserve_bytes)
                return None
            holder.repair_reserve += int(reserve_bytes)
            problem = self._disk_problem_existing()
            if problem is not None:
                holder.repair_reserve -= int(reserve_bytes)
            return problem

    def _disk_below_floor_anywhere(self, what: str) -> Optional[str]:
        """Check the recording floor on every volume this run writes on."""
        rule = self.engine._disk_rule
        if rule.ignore:
            return None
        floor = rule.floor_bytes()
        for volume, probe_path in self._relevant_volumes().items():
            try:
                available = self.engine._free_space_bytes(probe_path)
            except OSError:
                continue
            if available >= floor:
                continue
            self.engine._space_was_tight = True
            where = "" if volume == self.day_volume else f" (scratch volume {volume})"
            return (
                f"the disk filled {what}{where}: only {_gigabytes(available)} GB "
                f"is free, below the {_gigabytes(floor)} GB kept clear for "
                "recording. The run stopped at once, removed only its own "
                "half-written output, and kept every Original and every scratch "
                "piece."
            )
        return None

    def _worker_main(self, group: GroupAttempt) -> None:
        outcome = None
        error = ""
        worker_stop = False
        try:
            outcome = hardware_run.run_group_attempt(group.attempt)
        except (HandoffStopRequestedTypes) as stop_error:
            worker_stop = True
            error = str(stop_error)
        except BaseException as unexpected:  # never let a worker crash the run
            logger.exception(f"{group.person}: the hardware group worker failed")
            error = f"the hardware group worker stopped unexpectedly: {unexpected}"
        with self.cond:
            group.outcome = outcome
            group.error = error
            group.worker_stop = worker_stop
            group.done = True
            self.cond.notify_all()

    def _start_group_attempt(self, group: GroupAttempt) -> Tuple[str, object]:
        """Admit one candidate atomically for gate, disk and device."""
        engine = self.engine
        failed, pre_kind = self._precheck(group.plan, group.pending)
        if failed is not None:
            group.pre_failed = failed
            group.pre_kind = pre_kind
            group.state = "done"
            group.done = True
            return "pre_failed", None
        target = self._select_target(group)
        if target is None:
            if not self.targets:
                reason = "hardware-only mode has no proved hardware target for this group"
                group.pre_failed = PersonResult.failed(
                    group.person, reason, machine_fault=True
                )
                group.pre_kind = "plan_refused"
                group.state = "done"
                group.done = True
                return "pre_failed", None
            if not self._allowed_targets(group):
                reason = (
                    "no allowed proved hardware target remains for this group "
                    "after hardware quarantine for this run; nothing was changed"
                )
                group.pre_failed = PersonResult.failed(
                    group.person, reason, machine_fault=True
                )
                group.pre_kind = "plan_refused"
                group.state = "done"
                group.done = True
                return "pre_failed", None
            return "no_device", None
        if not self._gate_try_admit():
            return "gate_closed", None
        weights = self._candidate_weights(group)
        if weights is None:
            message = (
                "the real size of the Clips could not be read, so nothing was "
                "done"
            )
            if self._running_groups():
                return "disk_deferred", message
            self._last_disk_person = group.person
            return "disk_stop", message
        with self.cond:
            problem = self._disk_problem_for_candidate(group, weights)
            if problem is not None:
                if self._running_groups():
                    return "disk_deferred", problem
                self._last_disk_person = group.person
                return "disk_stop", problem
            hook = lambda _person, _survey, reserve: self._reserve_repair(group, reserve)
            try:
                attempt = hardware_run.plan_group_attempt(
                    engine,
                    group.person,
                    list(group.clip_paths),
                    list(group.folders),
                    attempt=1,
                    target=target,
                    cancel_requested=self.cancel_event.is_set,
                    repair_reserve_hook=hook,
                )
            except hardware_run.HardwareGroupRefused as error:
                group.pre_failed = PersonResult.failed(
                    group.person, str(error), machine_fault=True
                )
                group.pre_kind = "plan_refused"
                group.state = "done"
                group.done = True
                return "pre_failed", None
            group.attempt = attempt
            group.target = target
            group.adapter_identity = target.adapter.identity
            group.attempts_used = 1
            group.claims_held = True
            group.device_held = True
            self.busy_adapters.add(group.adapter_identity)
            self.usage[group.adapter_identity] = (
                self.usage.get(group.adapter_identity, 0) + 1
            )
            base_peaks = {
                self.day_volume: engine._disk_rule.room_needed(weights)
            }
            scratch_volume = _volume_key(attempt.note_dir)
            if scratch_volume != self.day_volume:
                base_peaks.setdefault(scratch_volume, 0)
            holder = DiskReservation(
                group_index=group.index,
                token=attempt.worker._run_token,
                note_dir=attempt.note_dir,
                base_peaks=base_peaks,
                day_volume=self.day_volume,
            )
            group.holder = holder
            self.holders[group.index] = holder
            group.results_before = set(engine._recorded_results_for_group(group.person))
            group.started = True
            group.state = "running"
        self._gate_started(group.person)
        thread = threading.Thread(
            target=self._worker_main,
            args=(group,),
            name=f"hardware-group-{group.person}",
            daemon=True,
        )
        group.thread = thread
        thread.start()
        return "admitted", None

    def _running_groups(self) -> List[GroupAttempt]:
        return [
            group
            for group in self.groups.values()
            if group.state == "running" and group.thread is not None
        ]

    def _active_groups(self) -> List[GroupAttempt]:
        return [
            group
            for group in self.groups.values()
            if group.index not in self.reported
            and (
                (group.state == "running" and group.thread is not None)
                or group.state == "retry_wait"
            )
        ]

    def _fill_slots(self) -> Tuple[str, str]:
        engine = self.engine
        for index in sorted(self.groups):
            group = self.groups[index]
            if group.state != "pending":
                continue
            if self.stop_requested():
                return "stop", ""
            if self._has_claims_conflict(group):
                continue
            status, message = self._start_group_attempt(group)
            if status in ("gate_closed", "no_device", "disk_deferred"):
                if status == "disk_deferred" and not group.disk_deferred_logged:
                    group.disk_deferred_logged = True
                    logger.info(
                        f"{group.person}: waiting for another group to release "
                        "reserved disk room before starting."
                    )
                return status, str(message or "")
            if status == "disk_stop":
                return status, str(message or "")
            if status in ("pre_failed", "admitted"):
                continue
        return "none", ""

    def stop_requested(self) -> bool:
        if self.cancel_event.is_set():
            return True
        try:
            return bool(self.engine._handoff_stop_requested())
        except Exception:
            return True

    # ------------------------------------------------------------------
    # Reporting and release
    # ------------------------------------------------------------------

    def _release_group(
        self,
        group: GroupAttempt,
        *,
        discard_scratch: bool = False,
        reported: bool = True,
    ) -> None:
        with self.cond:
            if group.thread is not None:
                group.thread.join(timeout=0.01)
            if discard_scratch:
                self._discard_owned_scratch(group)
            if group.index in self.holders:
                self.holders.pop(group.index, None)
            if group.device_held:
                self.busy_adapters.discard(group.adapter_identity)
                group.device_held = False
            group.claims_held = False
            if group.started:
                group.started = False
                self._gate_ended(group.person)
            if reported:
                self.reported.add(group.index)
                group.state = "reported"
            self.cond.notify_all()

    def _discard_owned_scratch(self, group: GroupAttempt) -> None:
        attempt = group.attempt
        if attempt is None:
            return
        try:
            token = attempt.worker._run_token
        except Exception:
            return
        prefix = f"{TEMP_PREFIX}{token}-"
        day_folder = self.engine._day_folder
        for root, _dirs, names in os.walk(day_folder):
            for name in names:
                if not name.startswith(prefix):
                    continue
                try:
                    os.remove(os.path.join(root, name))
                except OSError:
                    pass
        try:
            attempt.cleanup_scratch()
        except Exception:
            pass

    def _cancel_and_join(self, *, keep_group: Optional[GroupAttempt] = None) -> None:
        self.stopping = True
        self.cancel_event.set()
        self._reprobe_stop.set()
        supervisor = self.engine._process_supervisor
        if supervisor is not None:
            shutdown = getattr(supervisor, "shutdown_and_confirm", None)
            if shutdown is not None:
                try:
                    shutdown()
                except Exception:
                    pass
        # Wait for every worker thread before releasing any claim or scratch.
        for group in list(self.groups.values()):
            if group.thread is not None and group.thread.is_alive():
                group.thread.join()
        self._stop_busy_reprobes()
        for group in list(self.groups.values()):
            if group is keep_group:
                continue
            if group.index in self.reported:
                continue
            if group.publish_started:
                continue
            self._discard_owned_scratch(group)
            if group.holder is not None or group.claims_held or group.device_held:
                self._release_group(group, discard_scratch=False, reported=False)
        with self.cond:
            self.cond.notify_all()

    def _report_pre_failed(self, group: GroupAttempt) -> None:
        engine = self.engine
        result = group.pre_failed
        self.left.append(result)
        engine._record_group_outcome(group.person, "unfinished", result.reason)
        if group.pre_kind in ("plan_refused", "guard") or result.reason:
            logger.error(f"{group.person}: {result.reason}")
        self._release_group(group)

    def _apply_result(self, group: GroupAttempt, result: PersonResult) -> Optional[DayResult]:
        engine = self.engine
        person = group.person
        pending = list(group.pending)
        note = engine._note
        if not result.handled:
            if result.refuses_run:
                return engine._stopped(
                    self.layout,
                    reason=(
                        f"not enough disk room to repair {person}'s damaged "
                        f"Clips"
                    ),
                    messages=(result.reason,),
                    unfinished=engine._unfinished_lines(self.left),
                    machine_fault=True,
                )
            disk_problem = engine._disk_below_floor_problem(
                f"while finishing {person}'s day"
            )
            if disk_problem is not None:
                self.left.append(result)
                return engine._stopped(
                    self.layout,
                    reason=f"{person} was not finished because the disk filled",
                    messages=(disk_problem,),
                    problem=f"{person} was not finished because the disk filled",
                    unfinished=engine._unfinished_lines(self.left),
                    machine_fault=True,
                )
            self.left.append(result)
            engine._record_group_outcome(person, "unfinished", result.reason)
            if engine._defer_folder_closeout:
                for path in pending:
                    engine._pending_original_paths.add(
                        engine._relative(path).replace("\\", "/")
                    )
            logger.error(
                f"{person}: the day was left unfinished; the run carries on "
                f"with the next person. {result.reason}"
            )
            return None
        kind, detail = engine._group_result_kind(
            person, result, group.results_before
        )
        engine._record_group_outcome(person, kind, detail)
        if result.settled:
            engine._recycle_settled_stubs(person, pending)
        for path in pending:
            if os.path.exists(path):
                relative = engine._relative(path).replace("\\", "/")
                verdict = any(
                    record.kind in (NOTE_LOST, NOTE_EMPTY)
                    and record.path
                    and record.path.replace("\\", "/") == relative
                    for record in note.all_records()
                )
                if verdict:
                    engine._protected_original_paths.add(relative)
                else:
                    engine._pending_original_paths.add(relative)
        below_floor = engine._disk_below_floor_problem(
            f"after {person}'s day"
        )
        if below_floor is not None and engine._has_pending_work(self.layout):
            return engine._stopped(
                self.layout,
                reason="the disk filled after a person's day was finished",
                messages=(below_floor,),
                unfinished=engine._unfinished_lines(self.left),
                machine_fault=True,
            )
        return None

    def _report_group(self, group: GroupAttempt) -> Optional[DayResult]:
        engine = self.engine
        if group.pre_failed is not None:
            self._report_pre_failed(group)
            return None
        if group.outcome is None:
            if group.worker_stop:
                return self._stop_for_handoff()
            reason = group.error or "the hardware group worker left no result"
            result = PersonResult.failed(group.person, reason, machine_fault=True)
            engine._record_group_outcome(group.person, "unfinished", reason)
            self.left.append(result)
            self._release_group(group)
            return None
        if not group.outcome.result.handled:
            outcome = group.outcome
            if (
                not outcome.result.refuses_run
                and group.attempts_used < 2
                and not group.retry_requested
            ):
                decision = self._retry_decision(group, outcome)
                if decision is not None:
                    return self._begin_retry_wait(group, outcome, decision)
            # No retry: this is a final failure. Still quarantine a broken
            # target for the other groups in this run.
            classification, reason, target = self._classify_failure(group, outcome)
            if classification:
                self._quarantine_target(group, target, classification, reason)
            return self._finalize_failure(group, outcome, replacement_ran=False)
        return self._publish_or_apply(group)

    def _publish_or_apply(self, group: GroupAttempt) -> Optional[DayResult]:
        engine = self.engine
        group.publish_started = True
        try:
            result = hardware_run.finish_group_attempt(
                engine, group.attempt, group.outcome
            )
        except (HandoffStopRequestedTypes) as stop_error:
            logger.warning(
                f"{group.person}: publication stopped safely before completion: "
                f"{stop_error}"
            )
            return self._stop_for_handoff(keep_group=group)
        except BaseException as unexpected:
            logger.exception(
                f"{group.person}: the serialized publisher stopped unexpectedly"
            )
            group.publish_started = False
            reason = (
                "the hardware group could not be published safely: "
                f"{unexpected}"
            )
            result = PersonResult.failed(group.person, reason, machine_fault=True)
            engine._record_group_outcome(group.person, "unfinished", reason)
            self.left.append(result)
            self._release_group(group)
            return None
        group.publish_started = False
        if group.replacement_attempted and result.handled and group.failed_attempts:
            old = group.failed_attempts[0]
            message = (
                f"{group.person}: the group was rebuilt by a different hardware "
                f"attempt on {_target_words(group.target)} after hardware target "
                f"{old['target_words']} failed: {old['reason']}."
            )
            logger.warning(message)
            engine._run_messages.append(message)
        stop_result = self._apply_result(group, result)
        self._release_group(group)
        return stop_result

    # ------------------------------------------------------------------
    # Runtime fault classification and one whole-group replacement
    # ------------------------------------------------------------------

    @staticmethod
    def _brief(text: str, limit: int = 240) -> str:
        collapsed = " ".join(str(text or "").split())
        if len(collapsed) <= limit:
            return collapsed
        return collapsed[:limit].rstrip() + " ..."

    def _classify_failure(self, group: GroupAttempt, outcome) -> Tuple[str, str, object]:
        target = group.target
        failures = tuple(getattr(outcome, "hardware_failures", ()) or ())
        found: List[Tuple[str, str]] = []
        for failure in failures:
            text = str(getattr(failure, "output", "") or "")
            lowered = text.casefold()
            if lowered.startswith("hardware binding refused:"):
                if "could not prove the day's" in lowered or "re-proving the day box" in lowered:
                    found.append(("adapter", text))
                continue
            category = hardware_encoding.classify_runtime_failure(text)
            if category:
                found.append((category, text))
        if found:
            rank = {"adapter": 0, "codec": 1, "busy": 2}
            found.sort(key=lambda item: rank.get(item[0], 9))
            category, text = found[0]
            return category, self._brief(text), target
        return "", self._brief(getattr(outcome.result, "reason", "")), target

    def _quarantine_target(
        self, group: GroupAttempt, target, classification: str, reason: str
    ) -> None:
        if target is None:
            return
        key = _target_key(target)
        words = _target_words(target)
        if classification == "adapter":
            self.quarantined_adapters.add(target.adapter.identity)
            self.busy_targets.discard(key)
            logger.error(
                f"{group.person}: hardware adapter {words} was quarantined for this "
                f"run after a target-specific failure: {reason}"
            )
        elif classification == "codec":
            self.quarantined_targets.add(key)
            self.busy_targets.discard(key)
            logger.error(
                f"{group.person}: hardware target {words} was quarantined for this "
                f"run after a codec/recipe-specific failure: {reason}"
            )
        elif classification == "busy":
            self.busy_targets.add(key)
            logger.warning(
                f"{group.person}: hardware target {words} is externally busy: "
                f"{reason}"
            )
            self._schedule_busy_reprobe(target)

    @staticmethod
    def _invoke_reprobe(callback, target, stop_event):
        """Pass the stop event only to callbacks that accept it."""
        import inspect

        try:
            signature = inspect.signature(callback)
            accepts = "stop_event" in signature.parameters or any(
                parameter.kind == inspect.Parameter.VAR_KEYWORD
                for parameter in signature.parameters.values()
            )
        except (TypeError, ValueError):
            accepts = False
        if accepts:
            return callback(target, stop_event=stop_event)
        return callback(target)

    def _stop_busy_reprobes(self) -> None:
        self._reprobe_stop.set()
        with self.lock:
            threads = list(self._reprobe_threads)
        current = threading.current_thread()
        for thread in threads:
            if thread is not current and thread.is_alive():
                thread.join()
        with self.lock:
            self._reprobe_threads = [
                thread for thread in self._reprobe_threads if thread.is_alive()
            ]

    def _schedule_busy_reprobe(self, target) -> None:
        key = _target_key(target)
        if key in self.busy_reprobe_called:
            return
        self.busy_reprobe_called.add(key)
        callback = getattr(self.engine, "_hardware_reprobe", None)
        if callback is None:
            self.quarantined_targets.add(key)
            self.busy_targets.discard(key)
            return
        self.busy_reprobe_inflight.add(key)
        stop_event = self._reprobe_stop

        def worker() -> None:
            refreshed = None
            try:
                if not stop_event.is_set():
                    refreshed = self._invoke_reprobe(
                        callback, target, stop_event
                    )
            except Exception as error:
                logger.warning(
                    f"the one busy re-probe of {_target_words(target)} failed: {error}"
                )
            with self.cond:
                self.busy_reprobe_inflight.discard(key)
                self.busy_targets.discard(key)
                if stop_event.is_set():
                    self.cond.notify_all()
                    return
                if (
                    refreshed is not None
                    and target.adapter.identity not in self.quarantined_adapters
                    and key not in self.quarantined_targets
                ):
                    updated = list(self.targets)
                    for index, item in enumerate(updated):
                        if _target_key(item) == key:
                            updated[index] = refreshed
                            break
                    self.targets = tuple(updated)
                    logger.info(
                        f"hardware target {_target_words(refreshed)} proved usable "
                        "after its one 30-second busy re-probe"
                    )
                else:
                    self.quarantined_targets.add(key)
                    logger.error(
                        f"hardware target {_target_words(target)} is unavailable for "
                        "this run after its one busy re-probe"
                    )
                self.cond.notify_all()

        thread = threading.Thread(
            target=worker,
            name=f"hardware-busy-reprobe-{key[1]}",
            daemon=True,
        )
        with self.lock:
            self._reprobe_threads.append(thread)
        thread.start()

    def _retry_decision(self, group: GroupAttempt, outcome):
        category, reason, target = self._classify_failure(group, outcome)
        if category not in ("adapter", "codec", "busy"):
            return None
        if target is None:
            return None
        return (category, reason, target)

    def _begin_retry_wait(self, group: GroupAttempt, outcome, decision) -> Optional[DayResult]:
        engine = self.engine
        category, reason, target = decision
        key = _target_key(target)
        target_words = _target_words(target)
        group.failed_targets.add(key)
        group.failed_attempts.append(
            {
                "attempt": group.attempts_used,
                "target_words": target_words,
                "classification": category,
                "reason": reason,
            }
        )
        self._quarantine_target(group, target, category, reason)
        # The writer has stopped once the worker outcome exists; retire only
        # this attempt's owned scratch while keeping admission and reservation.
        self._retire_failed_attempt(group)
        group.retry_requested = True
        group.is_retry = True
        group.state = "retry_wait"
        group.done = False
        message = (
            f"{group.person}: hardware attempt {group.attempts_used} on "
            f"{target_words} failed ({category}): {reason}. One whole-group "
            "replacement hardware attempt is allowed."
        )
        logger.error(message)
        engine._run_messages.append(message)
        return None

    def _retire_failed_attempt(self, group: GroupAttempt) -> None:
        if group.thread is not None and group.thread.is_alive():
            group.thread.join(timeout=5.0)
        with self.cond:
            if group.holder is not None:
                if group.holder.token:
                    group.holder.retired_tokens.append(group.holder.token)
                if group.holder.note_dir:
                    group.holder.retired_note_dirs.append(
                        group.holder.note_dir
                    )
                group.holder.token = ""
                group.holder.repair_reserve = 0
            if group.device_held:
                self.busy_adapters.discard(group.adapter_identity)
                group.device_held = False
                self.cond.notify_all()
        self.retire_failed_attempt_scratch(group)

    def _start_replacement(self, group: GroupAttempt, target) -> Optional[DayResult]:
        engine = self.engine
        hook = lambda _person, _survey, reserve: self._reserve_repair(group, reserve)
        with self.cond:
            try:
                attempt = hardware_run.plan_group_attempt(
                    engine,
                    group.person,
                    list(group.clip_paths),
                    list(group.folders),
                    attempt=2,
                    target=target,
                    cancel_requested=self.cancel_event.is_set,
                    repair_reserve_hook=hook,
                )
            except hardware_run.HardwareGroupRefused as error:
                reason = (
                    f"{group.person}: the replacement hardware attempt could not be "
                    f"planned safely: {error}"
                )
                logger.error(reason)
                result = PersonResult.failed(group.person, reason, machine_fault=True)
                engine._record_group_outcome(group.person, "unfinished", reason)
                self.left.append(result)
                self._release_group(group)
                return None
            group.attempt = attempt
            group.target = target
            group.adapter_identity = target.adapter.identity
            group.attempts_used = 2
            group.replacement_attempted = True
            group.device_held = True
            self.busy_adapters.add(group.adapter_identity)
            self.usage[group.adapter_identity] = (
                self.usage.get(group.adapter_identity, 0) + 1
            )
            if group.holder is not None:
                group.holder.token = attempt.worker._run_token
                group.holder.note_dir = attempt.note_dir
                group.holder.repair_reserve = 0
                scratch_volume = _volume_key(attempt.note_dir)
                if scratch_volume != self.day_volume:
                    group.holder.base_peaks.setdefault(scratch_volume, 0)
            group.state = "running"
            group.done = False
            group.outcome = None
            group.error = ""
            group.worker_stop = False
            logger.warning(
                f"{group.person}: replacement hardware attempt 2 starts on "
                f"{_target_words(target)}."
            )
            engine._run_messages.append(
                f"{group.person}: replacement hardware attempt 2 starts on "
                f"{_target_words(target)}."
            )
            thread = threading.Thread(
                target=self._worker_main,
                args=(group,),
                name=f"hardware-group-{group.person}-retry",
                daemon=True,
            )
            group.thread = thread
            thread.start()
        return None

    def _finalize_failure(
        self,
        group: GroupAttempt,
        outcome,
        *,
        replacement_ran: bool,
        last_classification: str = "",
        last_reason: str = "",
        last_target=None,
        no_alternative: bool = False,
    ) -> Optional[DayResult]:
        engine = self.engine
        raw_result = outcome.result
        if raw_result.refuses_run:
            return self._finalize_raw(group, outcome, None)
        combined = ""
        if group.failed_attempts:
            entries = list(group.failed_attempts)
            if group.replacement_attempted and outcome is group.outcome:
                # Include the replacement's own final reason.
                if last_reason or raw_result.reason:
                    entries.append(
                        {
                            "attempt": 2,
                            "target_words": _target_words(last_target or group.target),
                            "classification": last_classification or "none",
                            "reason": last_reason or self._brief(raw_result.reason),
                        }
                    )
            pieces = [
                f"{group.person}: the group was left unfinished after "
                f"{len(entries)} hardware attempt(s)."
            ]
            for entry in entries:
                pieces.append(
                    f"attempt {entry['attempt']} on {entry['target_words']} "
                    f"failed ({entry['classification'] or 'not hardware-specific'}): "
                    f"{entry['reason']}."
                )
            if replacement_ran:
                pieces.append("A different hardware attempt ran.")
            elif no_alternative:
                pieces.append(
                    "No other allowed proved hardware target was available, so "
                    "no different hardware attempt ran."
                )
            pieces.append("Every Original was kept.")
            combined = " ".join(pieces)
            message = combined
            logger.error(message)
            try:
                engine._run_messages.append(message)
            except Exception:
                pass
        return self._finalize_raw(group, outcome, combined or None)

    def _finalize_raw(self, group: GroupAttempt, outcome, combined_reason) -> Optional[DayResult]:
        engine = self.engine
        group.publish_started = True
        try:
            result = hardware_run.finish_group_attempt(engine, group.attempt, outcome)
        except (HandoffStopRequestedTypes) as stop_error:
            logger.warning(
                f"{group.person}: failure handling stopped safely: {stop_error}"
            )
            return self._stop_for_handoff(keep_group=group)
        except BaseException as unexpected:
            logger.exception(
                f"{group.person}: the serialized publisher stopped unexpectedly"
            )
            group.publish_started = False
            reason = (
                "the hardware group could not be published safely: "
                f"{unexpected}"
            )
            result = PersonResult.failed(group.person, reason, machine_fault=True)
            engine._record_group_outcome(group.person, "unfinished", reason)
            self.left.append(result)
            self._release_group(group)
            return None
        group.publish_started = False
        if combined_reason and not result.handled:
            result = replace(result, reason=combined_reason)
        stop_result = self._apply_result(group, result)
        self._release_group(group)
        return stop_result

    def _exhaust_retry_without_alternative(self, group: GroupAttempt) -> Optional[DayResult]:
        outcome = group.outcome
        if outcome is None:
            reason = (
                f"{group.person}: the group was left unfinished; no other allowed "
                "proved hardware target was available, so no different hardware "
                "attempt ran. Every Original was kept."
            )
            engine = self.engine
            result = PersonResult.failed(group.person, reason, machine_fault=True)
            engine._record_group_outcome(group.person, "unfinished", reason)
            self.left.append(result)
            logger.error(reason)
            self._release_group(group)
            return None
        return self._finalize_failure(
            group,
            outcome,
            replacement_ran=False,
            no_alternative=True,
        )

    def _service_retries(self) -> Optional[DayResult]:
        for group in sorted(self.groups.values(), key=lambda item: item.index):
            if group.index in self.reported:
                continue
            if (
                group.done
                and group.state == "running"
                and group.index != self.next_index
            ):
                self._yield_buffered_device(group)
        for group in sorted(self.groups.values(), key=lambda item: item.index):
            if not group.is_retry or group.index in self.reported:
                continue
            if group.state == "retry_wait":
                if self.stop_requested():
                    return self._stop_for_handoff()
                target = self._select_target(group)
                if target is None:
                    allowed = self._allowed_targets(group)
                    waiting_for_busy = any(
                        _target_key(item) in self.busy_reprobe_inflight
                        and item.adapter.identity not in self.quarantined_adapters
                        and _target_key(item) not in self.quarantined_targets
                        and _target_key(item) not in group.failed_targets
                        and _target_key(item) in self.busy_targets
                        and (
                            getattr(self.engine, "_hardware_pin", None) is None
                            or item.encoder.name == self.engine._hardware_pin
                        )
                        for item in self.targets
                    )
                    if not allowed and not waiting_for_busy:
                        if group.index != self.next_index:
                            continue
                        stop_result = self._exhaust_retry_without_alternative(group)
                        if stop_result is not None:
                            return stop_result
                        continue
                    continue
                problem = self._disk_problem_existing()
                if problem is not None:
                    if any(
                        other is not group
                        and other.state == "running"
                        and other.thread is not None
                        for other in self.groups.values()
                    ):
                        continue
                    return self._stop_for_disk(
                        problem,
                        reason=f"not enough room to retry {group.person}'s day",
                        person=group.person,
                    )
                stop_result = self._start_replacement(group, target)
                if stop_result is not None:
                    return stop_result
            elif group.state == "running" and group.done:
                if group.index != self.next_index:
                    self._yield_buffered_device(group)
                    continue
                if group.outcome is None:
                    if group.worker_stop:
                        return self._stop_for_handoff()
                    reason = (
                        group.error
                        or "the replacement hardware group worker left no result"
                    )
                    result = PersonResult.failed(
                        group.person,
                        f"{group.person}: {reason}; Every Original was kept.",
                        machine_fault=True,
                    )
                    self.engine._record_group_outcome(
                        group.person, "unfinished", result.reason
                    )
                    self.left.append(result)
                    self._release_group(group)
                    continue
                outcome = group.outcome
                if outcome.result.handled:
                    stop_result = self._publish_or_apply(group)
                    if stop_result is not None:
                        return stop_result
                    continue
                classification, reason, target = self._classify_failure(group, outcome)
                if classification:
                    self._quarantine_target(group, target, classification, reason)
                stop_result = self._finalize_failure(
                    group,
                    outcome,
                    replacement_ran=True,
                    last_classification=classification,
                    last_reason=reason,
                    last_target=target or group.target,
                )
                if stop_result is not None:
                    return stop_result
        return None

    def _yield_buffered_device(self, group: GroupAttempt) -> None:
        """Do not let a buffered later result block an earlier retry's device."""
        if not group.device_held:
            return
        for other in sorted(self.groups.values(), key=lambda item: item.index):
            if other.index >= group.index:
                break
            if other.index in self.reported:
                continue
            if (
                other.is_retry
                and other.state == "retry_wait"
                and self._select_target(other) is None
            ):
                with self.cond:
                    self.busy_adapters.discard(group.adapter_identity)
                    group.device_held = False
                    self.cond.notify_all()
                return

    # ------------------------------------------------------------------
    # Stop paths
    # ------------------------------------------------------------------

    def _stop_for_handoff(
        self, *, keep_group: Optional[GroupAttempt] = None
    ) -> DayResult:
        active = [
            group
            for group in self.groups.values()
            if group.index not in self.reported
            and (group.claims_held or group.started or group.state == "running")
        ]
        self._cancel_and_join(keep_group=keep_group)
        for group in active:
            if group.pre_failed is not None:
                continue
            result = PersonResult.failed(
                group.person,
                "the cleanup stopped safely for the planned Windows reboot "
                "handoff before publication",
                machine_fault=True,
            )
            if not any(item.person == group.person for item in self.left):
                self.left.append(result)
        return self.engine._stopped_for_handoff(self.layout, self.left)

    def _stop_for_disk(
        self,
        problem: str,
        *,
        reason: str,
        person: str = "",
    ) -> DayResult:
        engine = self.engine
        active = [
            group
            for group in self.groups.values()
            if group.index not in self.reported
            and group.state in ("running", "done", "retry_wait")
            and group.claims_held
        ]
        self._cancel_and_join()
        for group in sorted(active, key=lambda item: item.index):
            if group.pre_failed is not None:
                continue
            if any(item.person == group.person for item in self.left):
                continue
            self.left.append(
                PersonResult.failed(
                    group.person,
                    problem if group.person == person else reason,
                    machine_fault=True,
                )
            )
        return engine._stopped(
            self.layout,
            reason=reason,
            messages=(problem,),
            problem=reason,
            unfinished=engine._unfinished_lines(self.left),
            machine_fault=True,
        )

    # ------------------------------------------------------------------
    # Main coordinator loop
    # ------------------------------------------------------------------

    def run(self) -> DayResult:
        try:
            return self._run_loop()
        finally:
            self._stop_busy_reprobes()

    def _run_loop(self) -> DayResult:
        engine = self.engine
        while True:
            if self.stop_requested():
                return self._stop_for_handoff()
            if self._active_groups():
                below = self._disk_below_floor_anywhere(
                    "while groups were being built"
                )
                if below is not None:
                    return self._stop_for_disk(
                        below,
                        reason="the disk filled while groups were being built",
                    )
            self._gate_poll()
            stop_result = self._service_retries()
            if stop_result is not None:
                self._cancel_and_join()
                return stop_result
            progressed = False
            while self.next_index < len(self.plans):
                index = self.next_index
                plan = self.plans[index]
                kind = self.kinds[index]
                if kind == "skip":
                    self.next_index += 1
                    progressed = True
                    continue
                if kind == "work":
                    group = self.groups[index]
                    if (
                        group.index in self.reported
                        or group.state == "reported"
                    ):
                        self.next_index += 1
                        progressed = True
                        continue
                    if group.done and group.state != "reported":
                        stop_result = self._report_group(group)
                        if stop_result is not None:
                            self._cancel_and_join()
                            return stop_result
                        if (
                            group.index in self.reported
                            or group.state == "reported"
                        ):
                            self.next_index += 1
                            progressed = True
                            continue
                    break
                if kind == "holdwork":
                    outcome = self._run_holdwork(plan)
                elif kind == "nowork":
                    outcome = self._run_nowork(plan)
                else:
                    outcome = self._run_recorded(plan)
                if outcome is not None:
                    return self._stop_after_barrier(outcome)
                self.next_index += 1
                progressed = True
            if self.next_index >= len(self.plans):
                still_retrying = any(
                    group.is_retry
                    and group.index not in self.reported
                    and group.state in ("retry_wait", "running")
                    for group in self.groups.values()
                )
                if not still_retrying:
                    break
            status, message = self._fill_slots()
            if status == "stop":
                return self._stop_for_handoff()
            if status == "disk_stop":
                person = self._last_disk_person
                return self._stop_for_disk(
                    message,
                    reason=f"not enough room for {person}'s day",
                    person=person,
                )
            stop_result = self._service_retries()
            if stop_result is not None:
                self._cancel_and_join()
                return stop_result
            if progressed:
                continue
            with self.cond:
                self.cond.wait(timeout=0.02)
        return engine._finish_exact_group_day(
            self.layout, self.plans, self.left
        )

    def _stop_after_barrier(self, outcome: DayResult) -> DayResult:
        if self._active_groups():
            self._cancel_and_join()
        return outcome

    # ------------------------------------------------------------------
    # Ticket 07 seams: a replacement attempt may free only the physical
    # device slot while keeping the group's claims and disk accounting
    # active.  Nothing in ticket 06 calls these; they exist so ticket 07
    # does not need to rewrite the scheduler.
    # ------------------------------------------------------------------

    def release_device_slot(self, group: GroupAttempt) -> None:
        """Free one physical adapter while keeping the group's claims."""
        with self.cond:
            if group.device_held:
                self.busy_adapters.discard(group.adapter_identity)
                group.device_held = False
                self.cond.notify_all()

    def replacement_target(self):
        """Return the next idle proved target under the same preference rule."""
        with self.cond:
            target = self._select_target()
            if target is not None:
                self.busy_adapters.add(target.adapter.identity)
            return target

    def retire_failed_attempt_scratch(self, group: GroupAttempt) -> None:
        """Delete only this attempt's own scratch after its writer stopped."""
        with self.cond:
            self._discard_owned_scratch(group)


def _person_folder_path(engine: DayCleanup, person: str) -> str:
    from . import day_folders

    return day_folders.person_folder_path(engine._day_folder, person)


def run_hardware_group_day(
    engine: DayCleanup, layout: DayLayout, left: List[PersonResult]
) -> DayResult:
    return HardwareCoordinator(engine, layout, left).run()
