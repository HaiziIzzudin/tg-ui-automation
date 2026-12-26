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
import threading
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from . import clip_normalizer, hardware_run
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

    job_index: int
    token: str
    note_dir: str
    base_peaks: Dict[str, int]
    day_volume: str
    repair_reserve: int = 0

    def written_by_volume(self, day_folder: str) -> Dict[str, int]:
        found: Dict[str, int] = {}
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

    def future_growth(self, volume: str, day_folder: str) -> int:
        written = self.written_by_volume(day_folder).get(volume, 0)
        peak = self.base_peaks.get(volume, 0)
        if volume == self.day_volume:
            peak += self.repair_reserve
        return max(0, peak - written)


@dataclass
class _Job:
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
        self.jobs: Dict[int, _Job] = {}
        self.kinds: Dict[int, str] = {}
        self.holders: Dict[int, DiskReservation] = {}
        self.busy_adapters: set = set()
        self.usage: Dict[str, int] = {}
        self.next_index = 0
        self.stopping = False
        self.reported: set = set()
        self._last_disk_person = ""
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
            if plan.hold and (pending or held_existing):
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
            self.jobs[index] = _Job(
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

    def _record_pre_failure(self, job: _Job, result: PersonResult, kind: str) -> None:
        engine = self.engine
        self.left.append(result)
        engine._record_group_outcome(job.person, "unfinished", result.reason)
        logger.error(f"{job.person}: {result.reason}")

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
        try:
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

    def _has_claims_conflict(self, job: _Job) -> bool:
        for other in self.jobs.values():
            if other is job or not other.claims_held:
                continue
            if claims_conflict(self.engine, job.claim, other.claim):
                return True
        return False

    def _select_target(self):
        idle = [
            target
            for target in self.targets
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

    def _candidate_weights(self, job: _Job) -> Optional[int]:
        return self.engine._clip_bytes(list(job.pending))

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

    def _disk_problem_for_candidate(self, job: _Job, weights: int) -> Optional[str]:
        rule = self.engine._disk_rule
        if rule.ignore:
            return None
        volume = self.day_volume
        try:
            free = self.engine._free_space_bytes(self.engine._day_folder)
        except OSError as error:
            return f"free space could not be read ({error}), so nothing was done"
        aggregate = sum(
            holder.future_growth(volume, self.engine._day_folder)
            for holder in self.holders.values()
        )
        needed = rule.room_needed(weights)
        floor = rule.floor_bytes()
        if free >= needed + aggregate + floor:
            return None
        self.engine._space_was_tight = True
        song = self._voice(
            job.person, needed + aggregate, weights, floor, aggregate
        )
        logger.warning(song)
        return song

    def _disk_problem_existing(self, changed: Optional[DiskReservation] = None) -> Optional[str]:
        rule = self.engine._disk_rule
        if rule.ignore:
            return None
        volume = self.day_volume
        try:
            free = self.engine._free_space_bytes(self.engine._day_folder)
        except OSError as error:
            return f"free space could not be read ({error}), so nothing was done"
        aggregate = sum(
            holder.future_growth(volume, self.engine._day_folder)
            for holder in self.holders.values()
        )
        floor = rule.floor_bytes()
        if free >= aggregate + floor:
            return None
        self.engine._space_was_tight = True
        return (
            f"the repair needs room at peak (reserved for active and staged "
            f"groups: {_gigabytes(aggregate)} GB, keeping {_gigabytes(floor)} GB "
            f"clear for recording), but only {_gigabytes(free)} GB is free. "
            "Nothing was touched."
        )

    def _reserve_repair(self, job: _Job, reserve_bytes: int) -> Optional[str]:
        with self.lock:
            holder = job.holder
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

    def _worker_main(self, job: _Job) -> None:
        outcome = None
        error = ""
        worker_stop = False
        try:
            outcome = hardware_run.run_group_attempt(job.attempt)
        except (HandoffStopRequestedTypes) as stop_error:
            worker_stop = True
            error = str(stop_error)
        except BaseException as unexpected:  # never let a worker crash the run
            logger.exception(f"{job.person}: the hardware group worker failed")
            error = f"the hardware group worker stopped unexpectedly: {unexpected}"
        with self.cond:
            job.outcome = outcome
            job.error = error
            job.worker_stop = worker_stop
            job.done = True
            self.cond.notify_all()

    def _start_job(self, job: _Job) -> Tuple[str, object]:
        """Admit one candidate atomically for gate, disk and device."""
        engine = self.engine
        failed, pre_kind = self._precheck(job.plan, job.pending)
        if failed is not None:
            job.pre_failed = failed
            job.pre_kind = pre_kind
            job.state = "done"
            job.done = True
            return "pre_failed", None
        target = self._select_target()
        if target is None:
            if not self.targets:
                reason = "hardware-only mode has no proved hardware target for this group"
                job.pre_failed = PersonResult.failed(
                    job.person, reason, machine_fault=True
                )
                job.pre_kind = "plan_refused"
                job.state = "done"
                job.done = True
                return "pre_failed", None
            return "no_device", None
        if not self._gate_try_admit():
            return "gate_closed", None
        weights = self._candidate_weights(job)
        if weights is None:
            message = (
                "the real size of the Clips could not be read, so nothing was "
                "done"
            )
            if self._running_jobs():
                return "disk_deferred", message
            self._last_disk_person = job.person
            return "disk_stop", message
        with self.cond:
            problem = self._disk_problem_for_candidate(job, weights)
            if problem is not None:
                if self._running_jobs():
                    return "disk_deferred", problem
                self._last_disk_person = job.person
                return "disk_stop", problem
            hook = lambda _person, _survey, reserve: self._reserve_repair(job, reserve)
            try:
                attempt = hardware_run.plan_group_attempt(
                    engine,
                    job.person,
                    list(job.clip_paths),
                    list(job.folders),
                    attempt=1,
                    target=target,
                    cancel_requested=self.cancel_event.is_set,
                    repair_reserve_hook=hook,
                )
            except hardware_run.HardwareGroupRefused as error:
                job.pre_failed = PersonResult.failed(
                    job.person, str(error), machine_fault=True
                )
                job.pre_kind = "plan_refused"
                job.state = "done"
                job.done = True
                return "pre_failed", None
            job.attempt = attempt
            job.target = target
            job.adapter_identity = target.adapter.identity
            job.claims_held = True
            job.device_held = True
            self.busy_adapters.add(job.adapter_identity)
            self.usage[job.adapter_identity] = (
                self.usage.get(job.adapter_identity, 0) + 1
            )
            holder = DiskReservation(
                job_index=job.index,
                token=attempt.worker._run_token,
                note_dir=attempt.note_dir,
                base_peaks={self.day_volume: engine._disk_rule.room_needed(weights)},
                day_volume=self.day_volume,
            )
            job.holder = holder
            self.holders[job.index] = holder
            job.results_before = set(engine._recorded_results_for_group(job.person))
            job.started = True
            job.state = "running"
        self._gate_started(job.person)
        thread = threading.Thread(
            target=self._worker_main,
            args=(job,),
            name=f"hardware-group-{job.person}",
            daemon=True,
        )
        job.thread = thread
        thread.start()
        return "admitted", None

    def _running_jobs(self) -> List[_Job]:
        return [
            job
            for job in self.jobs.values()
            if job.state == "running" and job.thread is not None
        ]

    def _fill_slots(self) -> Tuple[str, str]:
        engine = self.engine
        for index in sorted(self.jobs):
            job = self.jobs[index]
            if job.state != "pending":
                continue
            if self.stop_requested():
                return "stop", ""
            if self._has_claims_conflict(job):
                continue
            status, message = self._start_job(job)
            if status in ("gate_closed", "no_device", "disk_deferred"):
                if status == "disk_deferred" and not job.disk_deferred_logged:
                    job.disk_deferred_logged = True
                    logger.info(
                        f"{job.person}: waiting for another group to release "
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

    def _release_job(
        self,
        job: _Job,
        *,
        discard_scratch: bool = False,
        reported: bool = True,
    ) -> None:
        with self.cond:
            if job.thread is not None:
                job.thread.join(timeout=0.01)
            if discard_scratch:
                self._discard_owned_scratch(job)
            if job.index in self.holders:
                self.holders.pop(job.index, None)
            if job.device_held:
                self.busy_adapters.discard(job.adapter_identity)
                job.device_held = False
            job.claims_held = False
            if job.started:
                job.started = False
                self._gate_ended(job.person)
            if reported:
                self.reported.add(job.index)
                job.state = "reported"
            self.cond.notify_all()

    def _discard_owned_scratch(self, job: _Job) -> None:
        attempt = job.attempt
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

    def _cancel_and_join(self, *, keep_job: Optional[_Job] = None) -> None:
        self.stopping = True
        self.cancel_event.set()
        supervisor = self.engine._process_supervisor
        if supervisor is not None:
            shutdown = getattr(supervisor, "shutdown_and_confirm", None)
            if shutdown is not None:
                try:
                    shutdown()
                except Exception:
                    pass
        # Wait for every worker thread before releasing any claim or scratch.
        for job in list(self.jobs.values()):
            if job.thread is not None and job.thread.is_alive():
                job.thread.join()
        for job in list(self.jobs.values()):
            if job is keep_job:
                continue
            if job.index in self.reported:
                continue
            if job.publish_started:
                continue
            self._discard_owned_scratch(job)
            if job.holder is not None or job.claims_held or job.device_held:
                self._release_job(job, discard_scratch=False, reported=False)
        with self.cond:
            self.cond.notify_all()

    def _report_pre_failed(self, job: _Job) -> None:
        engine = self.engine
        result = job.pre_failed
        self.left.append(result)
        engine._record_group_outcome(job.person, "unfinished", result.reason)
        if job.pre_kind in ("plan_refused", "guard") or result.reason:
            logger.error(f"{job.person}: {result.reason}")
        self._release_job(job)

    def _apply_result(self, job: _Job, result: PersonResult) -> Optional[DayResult]:
        engine = self.engine
        person = job.person
        pending = list(job.pending)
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
            person, result, job.results_before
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

    def _report_job(self, job: _Job) -> Optional[DayResult]:
        engine = self.engine
        if job.pre_failed is not None:
            self._report_pre_failed(job)
            return None
        if job.outcome is None:
            if job.worker_stop:
                return self._stop_for_handoff()
            reason = job.error or "the hardware group worker left no result"
            result = PersonResult.failed(job.person, reason, machine_fault=True)
            engine._record_group_outcome(job.person, "unfinished", reason)
            self.left.append(result)
            self._release_job(job)
            return None
        job.publish_started = True
        try:
            result = hardware_run.finish_group_attempt(
                engine, job.attempt, job.outcome
            )
        except (HandoffStopRequestedTypes) as stop_error:
            logger.warning(
                f"{job.person}: publication stopped safely before completion: "
                f"{stop_error}"
            )
            return self._stop_for_handoff(keep_job=job)
        except BaseException as unexpected:
            logger.exception(
                f"{job.person}: the serialized publisher stopped unexpectedly"
            )
            job.publish_started = False
            reason = (
                "the hardware group could not be published safely: "
                f"{unexpected}"
            )
            result = PersonResult.failed(job.person, reason, machine_fault=True)
            engine._record_group_outcome(job.person, "unfinished", reason)
            self.left.append(result)
            self._release_job(job)
            return None
        job.publish_started = False
        stop_result = self._apply_result(job, result)
        self._release_job(job)
        return stop_result

    # ------------------------------------------------------------------
    # Stop paths
    # ------------------------------------------------------------------

    def _stop_for_handoff(
        self, *, keep_job: Optional[_Job] = None
    ) -> DayResult:
        active = [
            job
            for job in self.jobs.values()
            if job.index not in self.reported
            and (job.claims_held or job.started or job.state == "running")
        ]
        self._cancel_and_join(keep_job=keep_job)
        for job in active:
            if job.pre_failed is not None:
                continue
            result = PersonResult.failed(
                job.person,
                "the cleanup stopped safely for the planned Windows reboot "
                "handoff before publication",
                machine_fault=True,
            )
            if not any(item.person == job.person for item in self.left):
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
            job
            for job in self.jobs.values()
            if job.index not in self.reported
            and job.state in ("running", "done")
            and job.claims_held
        ]
        self._cancel_and_join()
        for job in sorted(active, key=lambda item: item.index):
            if job.pre_failed is not None:
                continue
            if any(item.person == job.person for item in self.left):
                continue
            self.left.append(
                PersonResult.failed(
                    job.person,
                    problem if job.person == person else reason,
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
        engine = self.engine
        while True:
            if self.stop_requested():
                return self._stop_for_handoff()
            if self._running_jobs():
                below = engine._disk_below_floor_problem(
                    "while groups were being built"
                )
                if below is not None:
                    return self._stop_for_disk(
                        below,
                        reason="the disk filled while groups were being built",
                    )
            self._gate_poll()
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
                    job = self.jobs[index]
                    if job.done and job.state != "reported":
                        stop_result = self._report_job(job)
                        if stop_result is not None:
                            self._cancel_and_join()
                            return stop_result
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
            if progressed:
                continue
            with self.cond:
                self.cond.wait(timeout=0.02)
        return engine._finish_exact_group_day(
            self.layout, self.plans, self.left
        )

    def _stop_after_barrier(self, outcome: DayResult) -> DayResult:
        if self._running_jobs() or any(
            job.state == "running" for job in self.jobs.values()
        ):
            self._cancel_and_join()
        return outcome

    # ------------------------------------------------------------------
    # Ticket 07 seams: a replacement attempt may free only the physical
    # device slot while keeping the group's claims and disk accounting
    # active.  Nothing in ticket 06 calls these; they exist so ticket 07
    # does not need to rewrite the scheduler.
    # ------------------------------------------------------------------

    def release_device_slot(self, job: _Job) -> None:
        """Free one physical adapter while keeping the group's claims."""
        with self.cond:
            if job.device_held:
                self.busy_adapters.discard(job.adapter_identity)
                job.device_held = False
                self.cond.notify_all()

    def replacement_target(self):
        """Return the next idle proved target under the same preference rule."""
        with self.cond:
            target = self._select_target()
            if target is not None:
                self.busy_adapters.add(target.adapter.identity)
            return target

    def retire_failed_attempt_scratch(self, job: _Job) -> None:
        """Delete only this attempt's own scratch after its writer stopped."""
        with self.cond:
            self._discard_owned_scratch(job)


def _person_folder_path(engine: DayCleanup, person: str) -> str:
    from . import day_folders

    return day_folders.person_folder_path(engine._day_folder, person)


def run_hardware_group_day(
    engine: DayCleanup, layout: DayLayout, left: List[PersonResult]
) -> DayResult:
    return HardwareCoordinator(engine, layout, left).run()
