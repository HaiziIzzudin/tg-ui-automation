"""Approval, revalidation and safe same-volume moving for legacy sorting.

Only ordinary names, paths and filesystem metadata are observed here. Media is
never opened, read, hashed, copied, recycled or deleted. A move is one
same-volume Windows rename that refuses to replace an existing entry.
"""

import ctypes
import json
import os
import stat
import time
from ctypes import wintypes
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

from core.legacy_destination_checks import (
    DestinationProbe,
    inspect_destinations,
)
from core.legacy_fs import (
    file_observation,
    is_reparse,
    path_spelling_matches,
    windows_key,
)
from core.legacy_plan import (
    Appearance,
    ApprovedAppearanceRecord,
    ApprovedState,
    Blocker,
    DirectoryObservation,
    FileObservation,
    LegacyClip,
    LegacyPlan,
    approved_state_from_dict,
    approved_state_from_plan,
    approved_state_path,
    approved_state_to_dict,
    destination_layout,
)
from core.legacy_preview import safe_display as _safe_display
from core.legacy_scan import (
    ScanError,
    scan_archive,
    scan_person_folder,
)

REQUIRED_SOURCE_OBSERVATION_GAP_SECONDS = 15.0

OFFLINE_WARNING = (
    "Before moving, stop any recorder or cleanup using either root. "
    "Keep the archive offline while files are being moved."
)
APPROVAL_DECISION = "MOVE"
CANCELLED_LINE = "Cancelled: nothing was moved."
NOTHING_MOVED_LINE = "Preview only: nothing was moved."
BLOCKED_LINE = "Blocked: nothing was moved."
NO_WORK_LINE = "Nothing to move: nothing was moved."
NONINTERACTIVE_LINE = (
    "Nothing was moved. Run again in an interactive terminal to approve moving."
)
PARTIAL_PREVIEW_LINE = (
    "Partial preview: nothing was moved; held work stays in place."
)
PARTIAL_NONINTERACTIVE_LINE = (
    "Partial: held work remains and nothing was moved. Run again in an "
    "interactive terminal to approve moving the eligible clips."
)


def move_prompt(count: int) -> str:
    return (
        f"Move these {count} clips? Type MOVE to continue. "
        "Anything else cancels."
    )


def ask_for_approval(plan: LegacyPlan, stdin, stdout) -> bool:
    """Ask the interactive operator for exact approval.

    Returns True only for trimmed ``MOVE``. Blank input, any other text, EOF
    and Ctrl+C return False without writing anything.
    """
    stdout.write(OFFLINE_WARNING + "\n")
    stdout.write(move_prompt(len(plan.eligible_clips)) + " ")
    try:
        stdout.flush()
    except Exception:
        pass
    try:
        line = stdin.readline()
    except KeyboardInterrupt:
        stdout.write("\n")
        return False
    stdout.write("\n")
    if line == "":
        return False
    return line.strip() == APPROVAL_DECISION


class MoveLockUnavailable(Exception):
    """The shared operating-system move lock could not be acquired."""


class WindowsMoveLock:
    """A named Windows OS mutex shared by every applying sorter instance.

    No lock file is created. Closing the handle releases the lock.
    """

    DEFAULT_NAME = (
        "Global\\tg_ui_automation_sort_legacy_participant_recordings_move_lock"
    )

    def __init__(self, name: Optional[str] = None):
        self.name = name or self.DEFAULT_NAME
        self._handle = None

    def acquire(self) -> None:
        if os.name != "nt":
            raise MoveLockUnavailable(
                "the shared move lock is only available on Windows"
            )
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateMutexW.argtypes = [
                ctypes.c_void_p,
                wintypes.BOOL,
                wintypes.LPCWSTR,
            ]
            kernel32.CreateMutexW.restype = wintypes.HANDLE
            ctypes.set_last_error(0)
            handle = kernel32.CreateMutexW(None, False, self.name)
            if not handle:
                error = ctypes.get_last_error()
                raise MoveLockUnavailable(
                    "could not acquire the shared move lock: "
                    + ctypes.FormatError(error)
                )
            if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
                kernel32.CloseHandle(handle)
                raise MoveLockUnavailable(
                    "another sorting run already holds the shared move lock"
                )
            self._handle = handle
        except MoveLockUnavailable:
            raise
        except Exception as exc:
            raise MoveLockUnavailable(
                f"could not acquire the shared move lock: {exc}"
            ) from exc

    def release(self) -> None:
        handle = self._handle
        self._handle = None
        if handle and os.name == "nt":
            try:
                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel32.CloseHandle(handle)
            except Exception:
                pass

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release()
        return False


class WindowsSameVolumeRenamer:
    """Atomic same-volume Windows rename that refuses to replace."""

    def __init__(self):
        if os.name == "nt":
            self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            self._kernel32.MoveFileExW.argtypes = [
                wintypes.LPCWSTR,
                wintypes.LPCWSTR,
                wintypes.DWORD,
            ]
            self._kernel32.MoveFileExW.restype = wintypes.BOOL
        else:
            self._kernel32 = None

    def rename(self, source: str, destination: str) -> None:
        if self._kernel32 is None:
            # No replacement on the fallback either; the supported platform is
            # Windows, where the atomic API above is used.
            if os.path.exists(destination):
                raise FileExistsError(destination)
            os.rename(source, destination)
            return
        ctypes.set_last_error(0)
        result = self._kernel32.MoveFileExW(source, destination, 0)
        if not result:
            error = ctypes.get_last_error()
            raise OSError(None, ctypes.FormatError(error), source, error)
        return None


@dataclass(frozen=True)
class MoveResult:
    exit_code: int
    moved: int
    pending: int
    first_problem_path: Optional[str] = None
    reason: Optional[str] = None
    succeeded: bool = False
    trashed_folders: Tuple[str, ...] = ()
    trash_notes: Tuple[str, ...] = ()
    held: int = 0
    partial: bool = False
    notices: Tuple[str, ...] = ()
    stopped_problems: Tuple[Tuple[str, str], ...] = ()

    def lines(self) -> Tuple[str, ...]:
        first = f"Moved: {self.moved} clip(s). Pending: {self.pending} clip(s)."
        if self.held:
            first += f" Held: {self.held} clip(s) not moved."
        lines = [first]
        if self.first_problem_path is not None:
            lines.append(
                "First affected path: "
                + _safe_display(self.first_problem_path)
            )
        if self.reason is not None:
            lines.append("Reason: " + _safe_display(self.reason))
        for path, reason in self.stopped_problems:
            lines.append(
                "Stopped appearance: "
                + _safe_display(path)
                + ": "
                + _safe_display(reason)
            )
        for notice in self.notices:
            lines.append(_safe_display(notice))
        for folder in self.trashed_folders:
            lines.append(
                "Sent folder to recycle bin: " + _safe_display(folder)
            )
        for note in self.trash_notes:
            lines.append(_safe_display(note))
        if self.partial:
            lines.append(
                "Partial: some work is held or still pending; this run is not "
                "an all-clear."
            )
        if self.succeeded:
            lines.append("Done: all moves finished.")
        return tuple(lines)


def _send_folder_to_trash(path: str) -> None:
    """Send one emptied legacy folder to the Windows recycle bin."""
    from send2trash import send2trash

    send2trash(path)


class ApprovedStateError(Exception):
    """The saved approval record exists but cannot be trusted or read."""


def write_approved_state(
    plan: LegacyPlan, existing_state: Optional[ApprovedState] = None
) -> int:
    """Durably save the approved mapping and source identities before moving.

    Previously approved work that is still pending but not part of this
    approval (for example a held appearance) keeps its original mapping.
    Returns how many such older pending Clips are still preserved.
    """
    state = approved_state_from_plan(plan)
    preserved: List[ApprovedAppearanceRecord] = []
    preserved_count = 0
    if existing_state is not None:
        restored = restore_approved_state(
            existing_state, single_person=plan.single_person
        )
        still_pending_paths = {
            clip.source_path
            for appearance in restored.appearances
            for clip in appearance.clips
        }
        updated_paths = {
            clip.source_path
            for appearance in state.appearances
            for clip in appearance.clips
        }
        for old_appearance in existing_state.appearances:
            kept_clips = tuple(
                record
                for record in old_appearance.clips
                if record.source_path in still_pending_paths
                and record.source_path not in updated_paths
            )
            if kept_clips:
                preserved.append(
                    ApprovedAppearanceRecord(
                        username=old_appearance.username,
                        assigned_date=old_appearance.assigned_date,
                        clips=kept_clips,
                    )
                )
                preserved_count += len(kept_clips)
    combined = sorted(
        tuple(state.appearances) + tuple(preserved),
        key=lambda appearance: (
            appearance.username.casefold(),
            appearance.username,
            appearance.assigned_date,
            appearance.clips[0].start,
            appearance.clips[0].relative_path,
        ),
    )
    state = ApprovedState(
        source_root=state.source_root,
        output_root=state.output_root,
        single_person=state.single_person,
        appearances=tuple(combined),
    )
    path = approved_state_path(plan.output_root, plan.source_root)
    temp_path = f"{path}.tmp-{os.getpid()}-{time.time_ns()}"
    try:
        with open(temp_path, "x", encoding="utf-8") as handle:
            json.dump(
                approved_state_to_dict(state),
                handle,
                ensure_ascii=False,
                indent=1,
            )
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    except Exception:
        try:
            os.remove(temp_path)
        except OSError:
            pass
        raise
    return preserved_count


def clear_approved_state(output_root: str, source_root: str) -> None:
    """Remove the saved approval record once all approved moves finished."""
    try:
        os.remove(approved_state_path(output_root, source_root))
    except FileNotFoundError:
        pass


def load_approved_state(
    output_root: str, source_root: str
) -> Optional[ApprovedState]:
    """Read a saved approval record for this exact source/output pair."""
    path = approved_state_path(output_root, source_root)
    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw = handle.read()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ApprovedStateError(
            f"saved approval record could not be read: {path}: {exc}"
        ) from exc
    try:
        state = approved_state_from_dict(json.loads(raw))
    except Exception as exc:
        raise ApprovedStateError(
            f"saved approval record is invalid: {path}: {exc}"
        ) from exc

    def same_path(first: str, second: str) -> bool:
        return os.path.normcase(os.path.abspath(first)) == os.path.normcase(
            os.path.abspath(second)
        )

    if not same_path(state.source_root, source_root) or not same_path(
        state.output_root, output_root
    ):
        return None
    return state


@dataclass(frozen=True)
class RestoredParts:
    """Approved work still pending, with its original mapping and problems."""

    appearances: Tuple[Appearance, ...] = ()
    extra_held: Tuple[Tuple[Appearance, Tuple[Blocker, ...]], ...] = ()
    exclude_source_paths: Tuple[str, ...] = ()


def restore_approved_state(
    state: Optional[ApprovedState],
    *,
    single_person: bool,
) -> RestoredParts:
    """Reconcile a saved approval record read-only against current files.

    Completed approved moves are dropped, pending ones keep their original
    day mapping, and damaged or uncertain entries are held for review.
    """
    if state is None:
        return RestoredParts()
    if state.single_person != single_person:
        return RestoredParts()
    appearances: List[Appearance] = []
    extra_held: List[Tuple[Appearance, Tuple[Blocker, ...]]] = []
    excluded: List[str] = []

    for approved_appearance in state.appearances:
        clips: List[LegacyClip] = []
        blockers: List[Blocker] = []
        for record in approved_appearance.clips:
            source_problem = None
            source_observation = None
            source_missing = False
            try:
                source_st = os.lstat(record.source_path)
            except FileNotFoundError:
                source_missing = True
            except OSError as exc:
                source_problem = (
                    record.source_path,
                    "could not check whether the approved source Clip is "
                    f"still present: {exc}",
                )
            if source_problem is None and not source_missing:
                try:
                    source_observation = file_observation(source_st)
                except Exception as exc:
                    source_problem = (
                        record.source_path,
                        f"could not read approved source Clip details: {exc}",
                    )
                if source_problem is None:
                    if source_observation == record.observation:
                        excluded.append(record.source_path)
                    else:
                        # The source changed after approval. It is not covered
                        # by the old approval; a fresh preview plans it as new
                        # or replanned work needing its own reviewed approval.
                        continue
            elif source_missing:
                destination_observation = None
                destination_exists = False
                try:
                    destination_st = os.lstat(record.destination_path)
                    destination_exists = True
                    destination_observation = file_observation(destination_st)
                except FileNotFoundError:
                    destination_exists = False
                except OSError as exc:
                    source_problem = (
                        record.destination_path,
                        "could not check whether the approved destination "
                        f"holds the moved Clip: {exc}",
                    )
                if source_problem is None and destination_exists:
                    if destination_observation == record.observation:
                        # The approved move completed before the interruption.
                        continue
                    source_problem = (
                        record.destination_path,
                        "the approved source Clip is missing and the destination "
                        "is occupied by a different entry; the approved move "
                        "cannot be confirmed",
                    )
                elif source_problem is None:
                    # Both sides are now absent, so there is no pending source
                    # to move and no occupied destination to preserve.
                    continue
            if source_problem is not None:
                if record.source_path not in excluded:
                    excluded.append(record.source_path)
                blockers.append(
                    Blocker(
                        path=source_problem[0],
                        reason=source_problem[1],
                    )
                )

            expected_destination = destination_layout(
                state.output_root,
                record.username,
                record.planned_date,
                record.filename,
            ).destination_path
            if (
                os.path.normpath(record.destination_path)
                != os.path.normpath(expected_destination)
            ):
                blockers.append(
                    Blocker(
                        path=record.destination_path,
                        reason=(
                            "saved destination does not match the approved "
                            "Recordings-YYYYMMDD/<username>/<filename> layout"
                        ),
                    )
                )
            clips.append(
                LegacyClip(
                    source_path=record.source_path,
                    relative_path=record.relative_path,
                    username=record.username,
                    filename=record.filename,
                    start=record.start,
                    planned_date=record.planned_date,
                    destination_path=record.destination_path,
                    observation=record.observation,
                )
            )
        if not clips:
            continue
        appearance = Appearance(
            username=approved_appearance.username,
            assigned_date=approved_appearance.assigned_date,
            clips=tuple(clips),
        )
        appearances.append(appearance)
        if blockers:
            extra_held.append((appearance, tuple(blockers)))
    return RestoredParts(
        appearances=tuple(appearances),
        extra_held=tuple(extra_held),
        exclude_source_paths=tuple(excluded),
    )


def user_source_folders(plan: LegacyPlan) -> Tuple[str, ...]:
    """Return the original unsorted person folders whose Clips are planned.

    Explicit single-person mode names one folder. Archive mode includes only
    child person folders that held accepted Clips, never the archive root
    itself, so loose Clips at the top level never cause the archive to go.
    """
    clips = plan.eligible_clips
    if not clips:
        return ()
    if plan.single_person:
        return (plan.source_root,)
    root_key = os.path.normpath(os.path.abspath(plan.source_root))
    folders: Dict[str, str] = {}
    for clip in clips:
        parent = os.path.dirname(clip.source_path)
        key = os.path.normpath(os.path.abspath(parent))
        if key == root_key:
            continue
        folders.setdefault(key, parent)
    return tuple(folders[key] for key in sorted(folders))


def _real_scandir_names(path: str) -> Tuple[str, ...]:
    with os.scandir(path) as entries:
        return tuple(entry.name for entry in entries)


def _recycle_user_folders(
    plan: LegacyPlan,
    recycle_folder: Callable[[str], None],
) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    """Send each emptied legacy person folder to the recycle bin.

    A folder that still holds any entry, has become a link or is no longer a
    folder is left untouched and named. A recycle failure is reported without
    undoing the completed moves.
    """
    trashed: List[str] = []
    notes: List[str] = []
    for folder in user_source_folders(plan):
        spelling_ok, spelling_why = path_spelling_matches(
            folder, _real_scandir_names
        )
        if not spelling_ok:
            notes.append(
                "Original folder was not recycled because its exact path "
                "spelling changed or is no longer reachable: "
                + _safe_display(folder)
                + "; "
                + spelling_why
            )
            continue
        try:
            st = os.lstat(folder)
        except FileNotFoundError:
            continue
        except OSError as exc:
            notes.append(
                "Could not check the original folder before recycling it: "
                + _safe_display(folder)
                + "; "
                + str(exc)
            )
            continue
        if is_reparse(st) or not stat.S_ISDIR(st.st_mode):
            notes.append(
                "Original folder was not recycled because it is no longer "
                "an ordinary folder: " + _safe_display(folder)
            )
            continue
        try:
            with os.scandir(folder) as entries:
                has_entries = next(entries, None) is not None
        except OSError as exc:
            notes.append(
                "Could not check the original folder before recycling it: "
                + _safe_display(folder)
                + "; "
                + str(exc)
            )
            continue
        if has_entries:
            notes.append(
                "Original folder was left in place because it still has files "
                "inside: " + _safe_display(folder)
            )
            continue
        try:
            recycle_folder(folder)
        except Exception as exc:
            notes.append(
                "Could not send the original folder to the recycle bin: "
                + _safe_display(folder)
                + "; "
                + str(exc)
            )
            continue
        trashed.append(folder)
    return tuple(trashed), tuple(notes)


class _Stop(Exception):
    def __init__(self, path: str, reason: str):
        super().__init__(reason)
        self.path = path
        self.reason = reason


def _failed_result(
    moved: int, total: int, path: Optional[str], reason: str
) -> MoveResult:
    return MoveResult(
        exit_code=1,
        moved=moved,
        pending=total - moved,
        first_problem_path=path,
        reason=reason,
    )


def _same_directory_identity(
    first: Optional[DirectoryObservation],
    second: Optional[DirectoryObservation],
) -> bool:
    if first is None or second is None:
        return first is second
    return (
        first.path == second.path
        and first.device == second.device
        and first.inode == second.inode
    )


def _path_spelling_matches(path: str, probe: DestinationProbe) -> Tuple[bool, str]:
    """Check that every component of *path* exists with its exact spelling."""
    return path_spelling_matches(path, probe.scandir_names)


def _probe_matching_names(
    probe: DestinationProbe,
    parent_path: str,
    names,
    name: str,
) -> Tuple[str, ...]:
    matches = []
    for existing in names:
        if existing == name or probe.child_names_alias(
            parent_path, existing, name
        ):
            matches.append(existing)
    return tuple(matches)


def _directory_state(path: str, probe: DestinationProbe):
    try:
        st = probe.lstat(path)
    except FileNotFoundError:
        return "missing", None, None, None
    except OSError as exc:
        return "error", None, None, exc
    if is_reparse(st):
        return "blocked", None, None, "link or junction"
    if not stat.S_ISDIR(st.st_mode):
        return "blocked", None, None, "not an ordinary folder"
    observation = DirectoryObservation(
        path=path, device=st.st_dev, inode=st.st_ino
    )
    return "present", observation, st, None


def _directory_spelling_ok(
    parent_path: str, name: str, probe: DestinationProbe
) -> Tuple[bool, str]:
    try:
        names = probe.scandir_names(parent_path)
        matches = _probe_matching_names(probe, parent_path, names, name)
    except OSError as exc:
        return False, f"could not check destination folder: {exc}"
    if matches == (name,):
        return True, ""
    if matches:
        return (
            False,
            "folder is spelled "
            + ", ".join(repr(item) for item in matches)
            + f", not {name!r}; wrong spelling is not used",
        )
    return False, f"folder spelling changed; {name!r} is not present"


@dataclass(frozen=True)
class Revalidation:
    """Under-lock check result: global stop, per-appearance stops, new work."""

    global_stop: Optional[_Stop] = None
    appearance_stops: Tuple[Tuple[object, _Stop], ...] = ()
    unapproved_new_sources: Tuple[str, ...] = ()


def _clip_appearances(plan: LegacyPlan) -> Dict[object, object]:
    mapping = {}
    for appearance in plan.eligible_appearances:
        for clip in appearance.clips:
            mapping[clip] = appearance
    return mapping


def revalidate_plan(
    plan: LegacyPlan,
    *,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    probe: DestinationProbe,
) -> Revalidation:
    """Recheck the reviewed plan under the lock.

    Global root problems stop the whole run. A problem with one eligible
    appearance stops only that appearance; independent approved work still
    moves. New source Clips that were not reviewed are reported and left for
    their own fresh preview and approval.
    """
    if plan.source_observed_at is None:
        return Revalidation(
            global_stop=_Stop(
                plan.source_root,
                "the source file details were not recorded; run a fresh preview",
            )
        )
    elapsed = clock() - plan.source_observed_at
    if elapsed < REQUIRED_SOURCE_OBSERVATION_GAP_SECONDS:
        sleep(REQUIRED_SOURCE_OBSERVATION_GAP_SECONDS - elapsed)

    for root in (plan.source_root, plan.output_root):
        ok, why = _path_spelling_matches(root, probe)
        if not ok:
            return Revalidation(
                global_stop=_Stop(root, why + "; run a fresh preview")
            )

    report = inspect_destinations(plan, probe=probe)
    if report.global_blockers:
        first = report.global_blockers[0]
        return Revalidation(
            global_stop=_Stop(
                first.path,
                f"destination check no longer passes: {first.reason}; "
                "run a fresh preview",
            )
        )
    if not _same_directory_identity(
        report.source_root_observation, plan.source_root_observation
    ):
        return Revalidation(
            global_stop=_Stop(
                plan.source_root,
                "the input folder changed: it is not the same folder as in the "
                "preview; run a fresh preview",
            )
        )
    if not _same_directory_identity(
        report.output_root_observation, plan.output_root_observation
    ):
        return Revalidation(
            global_stop=_Stop(
                plan.output_root,
                "the output folder changed: it is not the same folder as in "
                "the preview; run a fresh preview",
            )
        )
    if report.source_volume != plan.source_volume:
        return Revalidation(
            global_stop=_Stop(
                plan.source_root,
                "the input folder volume changed since the preview; "
                "run a fresh preview",
            )
        )
    if report.output_volume != plan.output_volume:
        return Revalidation(
            global_stop=_Stop(
                plan.output_root,
                "the output folder volume changed since the preview; "
                "run a fresh preview",
            )
        )

    clip_to_appearance = _clip_appearances(plan)
    stops: Dict[object, _Stop] = {}

    def stop_appearance(appearance, path: str, reason: str) -> None:
        if appearance is None:
            return
        if appearance not in stops:
            stops[appearance] = _Stop(path, reason)

    fresh_held = {
        item.appearance: item.blockers for item in report.held_appearances
    }
    for appearance in plan.eligible_appearances:
        blockers = fresh_held.get(appearance)
        if blockers:
            first = blockers[0]
            stop_appearance(
                appearance,
                first.path,
                f"destination check no longer passes: {first.reason}; "
                "run a fresh preview",
            )

    # Destination path spelling, directory identities, volume and vacancy.
    fresh_by_destination = {
        item.destination_path: item for item in report.observations
    }
    reviewed_by_destination = {
        item.destination_path: item for item in plan.destination_observations
    }
    for clip in plan.eligible_clips:
        appearance = clip_to_appearance.get(clip)
        expected_destination = destination_layout(
            plan.output_root,
            clip.username,
            clip.planned_date,
            clip.filename,
        ).destination_path
        if (
            clip.destination_path != expected_destination
            or expected_destination not in reviewed_by_destination
            or expected_destination not in fresh_by_destination
        ):
            stop_appearance(
                appearance,
                expected_destination,
                "planned destination path spelling changed since the preview; "
                "run a fresh preview",
            )
            continue
        reviewed = reviewed_by_destination[expected_destination]
        fresh = fresh_by_destination[expected_destination]
        if (
            reviewed.destination_path != expected_destination
            or fresh.destination_path != expected_destination
            or fresh.day_folder_path != reviewed.day_folder_path
            or fresh.person_folder_path != reviewed.person_folder_path
        ):
            stop_appearance(
                appearance,
                expected_destination,
                "destination path spelling changed since the preview; "
                "run a fresh preview",
            )
            continue
        if not _same_directory_identity(
            reviewed.day_folder_observation, fresh.day_folder_observation
        ):
            stop_appearance(
                appearance,
                reviewed.day_folder_path,
                "destination Day Folder changed: it is not the same folder as "
                "in the preview; run a fresh preview",
            )
            continue
        if not _same_directory_identity(
            reviewed.person_folder_observation,
            fresh.person_folder_observation,
        ):
            stop_appearance(
                appearance,
                reviewed.person_folder_path,
                "destination person folder changed: it is not the same folder "
                "as in the preview; run a fresh preview",
            )
            continue
        if (
            reviewed.existing_ancestor_path != fresh.existing_ancestor_path
            or not _same_directory_identity(
                reviewed.existing_ancestor_observation,
                fresh.existing_ancestor_observation,
            )
            or reviewed.existing_ancestor_volume
            != fresh.existing_ancestor_volume
        ):
            stop_appearance(
                appearance,
                expected_destination,
                "destination folder changed: it is not the same folder or "
                "drive as in the preview; run a fresh preview",
            )
            continue
        if fresh.target_exists or fresh.target_observation is not None:
            stop_appearance(
                appearance,
                expected_destination,
                "destination became occupied since the preview; "
                "run a fresh preview",
            )

    # Re-scan the source with the same mode and compare accepted inventory and
    # ordinary file details.
    try:
        if plan.single_person:
            folder_name = os.path.basename(os.path.normpath(plan.source_root))
            scan = scan_person_folder(
                plan.source_root,
                plan.source_root_observation,
                folder_name=folder_name,
            )
        else:
            scan = scan_archive(
                plan.source_root, plan.source_root_observation
            )
    except ScanError as exc:
        return Revalidation(
            global_stop=_Stop(
                plan.source_root,
                f"could not re-read the source folder: {exc}; run a fresh preview",
            )
        )

    expected = {}
    expected_appearance = {}
    for clip in plan.clips:
        expected[clip.source_path] = (
            clip.relative_path,
            clip.username,
            clip.filename,
            clip.start,
            clip.observation,
        )
        expected_appearance[clip.source_path] = clip_to_appearance.get(clip)
    actual = {}
    for candidate in scan.candidates:
        actual[candidate.source_path] = (
            candidate.relative_path,
            candidate.username,
            candidate.filename,
            candidate.start,
            candidate.observation,
        )
    extras = sorted(
        set(actual) - set(expected),
        key=lambda item: (windows_key(item), item),
    )
    for path in sorted(
        set(expected) - set(actual),
        key=lambda item: (windows_key(item), item),
    ):
        appearance = expected_appearance.get(path)
        if appearance is not None:
            stop_appearance(
                appearance,
                path,
                "a reviewed source Clip is missing or no longer eligible; "
                "run a fresh preview",
            )
    for path in sorted(
        set(expected) & set(actual),
        key=lambda item: (windows_key(item), item),
    ):
        expected_relative, expected_user, expected_name, expected_start, expected_obs = expected[path]
        actual_relative, actual_user, actual_name, actual_start, actual_obs = actual[path]
        appearance = expected_appearance.get(path)
        if (
            expected_relative != actual_relative
            or expected_user != actual_user
            or expected_name != actual_name
            or expected_start != actual_start
        ):
            if appearance is not None:
                stop_appearance(
                    appearance,
                    path,
                    "source file list or path spelling changed since the "
                    "preview; run a fresh preview",
                )
            continue
        if expected_obs != actual_obs:
            if appearance is not None:
                stop_appearance(
                    appearance,
                    path,
                    "source file details (which file it is, its type, its size "
                    "or when it last changed) changed since the preview; run a "
                    "fresh preview",
                )
    return Revalidation(
        appearance_stops=tuple(stops.items()),
        unapproved_new_sources=tuple(extras),
    )


def _source_check(clip, probe: DestinationProbe) -> Tuple[FileObservation, object]:
    try:
        st = probe.lstat(clip.source_path)
    except FileNotFoundError:
        raise _Stop(
            clip.source_path,
            "source Clip disappeared before its move",
        )
    except OSError as exc:
        raise _Stop(
            clip.source_path,
            f"could not check source Clip before its move: {exc}",
        )
    if is_reparse(st):
        raise _Stop(
            clip.source_path,
            "source Clip is now a link or junction; it is not moved",
        )
    observation = file_observation(st)
    if clip.observation is None or observation != clip.observation:
        raise _Stop(
            clip.source_path,
            "source Clip file details (which file it is, its type, its size "
            "or when it last changed) changed before its move; run a fresh "
            "preview",
        )
    parent = os.path.dirname(clip.source_path)
    try:
        names = probe.scandir_names(parent)
        matches = _probe_matching_names(
            probe, parent, names, clip.filename
        )
    except OSError as exc:
        raise _Stop(
            clip.source_path,
            f"could not check source folder before its move: {exc}",
        )
    if matches != (clip.filename,):
        raise _Stop(
            clip.source_path,
            "source path spelling changed before its move; run a fresh preview",
        )
    return observation, st


def _ensure_directory(
    parent_path: str,
    path: str,
    name: str,
    reviewed_observation: Optional[DirectoryObservation],
    created: Dict[str, DirectoryObservation],
    probe: DestinationProbe,
):
    key = os.path.abspath(path)
    state, observation, st, problem = _directory_state(path, probe)
    if state == "missing":
        if reviewed_observation is not None:
            raise _Stop(
                path,
                "destination folder disappeared since the preview; "
                "run a fresh preview",
            )
        try:
            os.mkdir(path)
        except FileExistsError:
            raise _Stop(
                path,
                "a new destination folder appeared and was not created by "
                "this run; run a fresh preview",
            )
        except OSError as exc:
            raise _Stop(path, f"could not create destination folder: {exc}")
        state, observation, st, problem = _directory_state(path, probe)
        if state != "present":
            raise _Stop(
                path,
                f"could not confirm newly created destination folder: {problem}",
            )
        ok, why = _directory_spelling_ok(parent_path, name, probe)
        if not ok:
            raise _Stop(path, why)
        created[key] = observation
        return observation, st
    if state != "present":
        raise _Stop(
            path,
            f"destination folder is not usable: {problem}",
        )
    ok, why = _directory_spelling_ok(parent_path, name, probe)
    if not ok:
        raise _Stop(path, why)
    if reviewed_observation is not None:
        if not _same_directory_identity(reviewed_observation, observation):
            raise _Stop(
                path,
                "destination folder changed: it is not the same folder as in "
                "the preview; run a fresh preview",
            )
        return observation, st
    if key not in created or not _same_directory_identity(
        created[key], observation
    ):
        raise _Stop(
            path,
            "a new destination folder appeared and was not created by this "
            "run; run a fresh preview",
        )
    return observation, st


def _check_target_vacant(
    person_path: str, filename: str, destination_path: str, probe: DestinationProbe
) -> None:
    try:
        names = probe.scandir_names(person_path)
        matches = _probe_matching_names(
            probe, person_path, names, filename
        )
    except OSError as exc:
        raise _Stop(
            destination_path,
            f"could not check destination folder before moving: {exc}",
        )
    try:
        existing = probe.lstat(destination_path)
        lookup_exists = True
    except FileNotFoundError:
        existing = None
        lookup_exists = False
    except OSError as exc:
        raise _Stop(
            destination_path,
            f"could not check destination before moving: {exc}",
        )
    if matches or lookup_exists:
        if matches and matches[0] != filename:
            raise _Stop(
                destination_path,
                f"destination is now occupied by an entry spelled "
                f"{matches[0]!r}; nothing will be overwritten",
            )
        raise _Stop(
            destination_path,
            "destination is now occupied; nothing will be overwritten",
        )


def _check_volume(
    plan: LegacyPlan,
    clip,
    source_st,
    person_path: str,
    person_st,
    probe: DestinationProbe,
) -> None:
    try:
        source_volume = probe.volume_key(clip.source_path, source_st)
        destination_volume = probe.volume_key(person_path, person_st)
        local = probe.is_local_volume(person_path, person_st)
    except OSError as exc:
        raise _Stop(
            clip.destination_path,
            f"could not check drive volume before moving: {exc}",
        )
    if source_volume != destination_volume:
        raise _Stop(
            clip.destination_path,
            "source and destination are on different volumes; no copy is "
            "attempted",
        )
    if (
        plan.source_volume is not None
        and source_volume != plan.source_volume
    ) or (
        plan.output_volume is not None
        and destination_volume != plan.output_volume
    ):
        raise _Stop(
            clip.destination_path,
            "source or destination volume changed since the preview; "
            "run a fresh preview",
        )
    if not local:
        raise _Stop(
            clip.destination_path,
            "destination is no longer on a local Windows drive; no copy is "
            "attempted",
        )


def _observe_quietly(path: str, probe: DestinationProbe):
    try:
        st = probe.lstat(path)
    except FileNotFoundError:
        return None
    except OSError:
        return "error"
    try:
        return file_observation(st)
    except Exception:
        return "error"


def _classify_interrupted_rename(
    clip, probe: DestinationProbe
) -> Tuple[str, str]:
    """Return ('moved'|'not-moved'|'uncertain', plain reason)."""
    source_now = _observe_quietly(clip.source_path, probe)
    destination_now = _observe_quietly(clip.destination_path, probe)
    original = clip.observation

    def matches(observation) -> bool:
        return (
            isinstance(observation, FileObservation)
            and original is not None
            and observation == original
        )

    if source_now is None and matches(destination_now):
        return (
            "moved",
            "the last rename finished before the interruption",
        )
    if matches(source_now) and destination_now is None:
        return (
            "not-moved",
            "the interrupted rename did not happen; the Clip is still pending",
        )
    return (
        "uncertain",
        "the interrupted rename could not be confirmed by its path and file "
        "details; its result is uncertain",
    )


def _plain_rename_error(exc: OSError, destination_path: str) -> str:
    winerror = getattr(exc, "winerror", None)
    errno_value = getattr(exc, "errno", None)
    if isinstance(exc, FileExistsError) or winerror in (80, 183):
        return (
            "destination is occupied ("
            + _safe_display(destination_path)
            + "); the Clip was not overwritten and is still pending"
        )
    if isinstance(exc, PermissionError) or winerror == 5 or errno_value == 13:
        return (
            "Windows refused the rename (permission or an open file); "
            "nothing was copied or deleted"
        )
    detail = exc.strerror if getattr(exc, "strerror", None) else str(exc)
    return f"the rename failed: {detail}; nothing was copied or deleted"


def move_order(plan: LegacyPlan) -> Tuple:
    """Stable username order, newest first within each person."""
    ordered = []
    clips_planned = plan.eligible_clips
    usernames = sorted(
        {clip.username for clip in clips_planned},
        key=lambda name: (windows_key(name), name),
    )
    for username in usernames:
        clips = [clip for clip in clips_planned if clip.username == username]
        ordered.extend(reversed(clips))
    return tuple(ordered)


def apply_plan(
    plan: LegacyPlan,
    *,
    clock: Optional[Callable[[], float]] = None,
    sleep: Optional[Callable[[float], None]] = None,
    lock_factory: Optional[Callable[[], object]] = None,
    probe: Optional[DestinationProbe] = None,
    renamer=None,
    before_move: Optional[Callable] = None,
    recycle_folder: Optional[Callable[[str], None]] = None,
) -> MoveResult:
    """Apply an already-approved plan, stopping safely on the first problem."""
    clock = time.monotonic if clock is None else clock
    sleep = time.sleep if sleep is None else sleep
    probe = probe or DestinationProbe()
    renamer = renamer or WindowsSameVolumeRenamer()
    lock_factory = lock_factory or (lambda: WindowsMoveLock())
    recycle_folder = recycle_folder or _send_folder_to_trash

    if plan.global_blockers:
        first = plan.global_blockers[0]
        return _failed_result(0, 0, first.path, first.reason)
    total = len(plan.eligible_clips)
    moved = 0
    lock = None
    try:
        try:
            lock = lock_factory()
            if hasattr(lock, "acquire"):
                lock.acquire()
            elif hasattr(lock, "__enter__"):
                lock.__enter__()
        except MoveLockUnavailable as exc:
            return _failed_result(0, total, plan.source_root, str(exc))
        except Exception as exc:
            return _failed_result(
                0,
                total,
                plan.source_root,
                f"could not acquire the shared move lock: {exc}",
            )

        recheck = revalidate_plan(
            plan, clock=clock, sleep=sleep, probe=probe
        )
        if recheck.global_stop is not None:
            stop = recheck.global_stop
            return _failed_result(0, total, stop.path, stop.reason)
        clip_to_appearance = _clip_appearances(plan)
        stopped: Dict[object, _Stop] = {
            appearance: stop
            for appearance, stop in recheck.appearance_stops
        }
        stopped_order: List[object] = [
            appearance for appearance, _ in recheck.appearance_stops
        ]
        will_attempt_any = any(
            clip_to_appearance.get(clip) not in stopped
            for clip in plan.eligible_clips
        )
        preserved_pending = 0
        if total and will_attempt_any:
            try:
                existing_state = load_approved_state(
                    plan.output_root, plan.source_root
                )
                preserved_pending = write_approved_state(
                    plan, existing_state
                )
            except Exception as exc:
                return _failed_result(
                    0,
                    total,
                    approved_state_path(plan.output_root, plan.source_root),
                    "could not save the approved mapping before moving: "
                    + str(exc),
                )

        def record_stop(appearance, path: str, reason: str) -> None:
            if appearance is None:
                return
            if appearance not in stopped:
                stopped[appearance] = _Stop(path, reason)
                stopped_order.append(appearance)

        destination_by_path = {
            item.destination_path: item
            for item in plan.destination_observations
        }
        created: Dict[str, DirectoryObservation] = {}
        order = move_order(plan)
        for clip in order:
            appearance = clip_to_appearance.get(clip)
            if appearance in stopped:
                continue
            if before_move is not None:
                before_move(clip)
            try:
                source_obs, source_st = _source_check(clip, probe)
                destination_obs = destination_by_path.get(clip.destination_path)
                if destination_obs is None:
                    raise _Stop(
                        clip.destination_path,
                        "destination observation is missing; run a fresh preview",
                    )
                output_spelling_ok, output_spelling_why = (
                    _path_spelling_matches(plan.output_root, probe)
                )
                if not output_spelling_ok:
                    raise _Stop(
                        plan.output_root,
                        output_spelling_why + "; run a fresh preview",
                    )
                try:
                    output_state, output_obs, output_st, output_problem = (
                        _directory_state(plan.output_root, probe)
                    )
                except OSError as exc:
                    raise _Stop(
                        plan.output_root,
                        f"could not check output folder before moving: {exc}",
                    )
                if output_state != "present" or not _same_directory_identity(
                    output_obs, plan.output_root_observation
                ):
                    raise _Stop(
                        plan.output_root,
                        "output folder changed: it is not the same folder as "
                        "at the start of the run",
                    )
                layout = destination_layout(
                    plan.output_root,
                    clip.username,
                    clip.planned_date,
                    clip.filename,
                )
                day_name = layout.day_name
                expected_day = layout.day_folder_path
                person_path = layout.person_folder_path
                expected_destination = layout.destination_path
                if clip.destination_path != expected_destination:
                    raise _Stop(
                        expected_destination,
                        "destination path spelling changed during the run",
                    )
                _ensure_directory(
                    plan.output_root,
                    expected_day,
                    day_name,
                    destination_obs.day_folder_observation,
                    created,
                    probe,
                )
                person_obs, person_st = _ensure_directory(
                    expected_day,
                    person_path,
                    clip.username,
                    destination_obs.person_folder_observation,
                    created,
                    probe,
                )
                _check_target_vacant(
                    person_path,
                    clip.filename,
                    clip.destination_path,
                    probe,
                )
                _check_volume(
                    plan,
                    clip,
                    source_st,
                    person_path,
                    person_st,
                    probe,
                )
                try:
                    renamer.rename(
                        clip.source_path, clip.destination_path
                    )
                except KeyboardInterrupt:
                    outcome, why = _classify_interrupted_rename(
                        clip, probe
                    )
                    if outcome == "moved":
                        moved += 1
                    return _failed_result(
                        moved, total, clip.source_path, why
                    )
                except OSError as exc:
                    outcome, why = _classify_interrupted_rename(
                        clip, probe
                    )
                    if outcome == "moved":
                        moved += 1
                        record_stop(
                            appearance,
                            clip.source_path,
                            (
                                "the rename reported an error but the file "
                                "details show the Clip arrived: "
                                + _plain_rename_error(
                                    exc, clip.destination_path
                                )
                            ),
                        )
                        continue
                    record_stop(
                        appearance,
                        clip.source_path,
                        _plain_rename_error(exc, clip.destination_path),
                    )
                    continue
                moved += 1
            except _Stop as stop:
                record_stop(appearance, stop.path, stop.reason)
            except KeyboardInterrupt:
                return _failed_result(
                    moved,
                    total,
                    clip.source_path,
                    "interrupted before the rename started",
                )
            except OSError as exc:
                record_stop(
                    appearance,
                    clip.source_path,
                    f"could not prepare or check the move: {exc}",
                )
        if total and moved == total and preserved_pending == 0:
            try:
                clear_approved_state(plan.output_root, plan.source_root)
            except OSError:
                pass
        trashed, trash_notes = _recycle_user_folders(plan, recycle_folder)
        unapproved = tuple(recheck.unapproved_new_sources)
        notices = tuple(
            "New eligible source Clip appeared after review and was not "
            f"moved: {_safe_display(path)}; run a fresh preview for its own "
            "review and approval."
            for path in unapproved
        )
        pending = total - moved
        held_count = len(plan.held_clips)
        stopped_problems = tuple(
            (stopped[appearance].path, stopped[appearance].reason)
            for appearance in stopped_order
            if appearance in stopped
        )
        if stopped_order:
            first = stopped[stopped_order[0]]
            return MoveResult(
                exit_code=1,
                moved=moved,
                pending=pending,
                first_problem_path=first.path,
                reason=first.reason,
                succeeded=False,
                trashed_folders=trashed,
                trash_notes=trash_notes,
                held=held_count,
                partial=bool(moved and pending) or bool(plan.held_appearances),
                notices=notices,
                stopped_problems=stopped_problems,
            )
        if unapproved:
            return MoveResult(
                exit_code=1,
                moved=moved,
                pending=pending,
                first_problem_path=unapproved[0],
                reason=(
                    "a new eligible source Clip appeared after the review; it "
                    "was not moved and needs its own fresh preview and approval"
                ),
                succeeded=False,
                trashed_folders=trashed,
                trash_notes=trash_notes,
                held=held_count,
                partial=True,
                notices=notices,
            )
        if plan.held_appearances:
            first_blocker = plan.held_appearances[0].blockers[0]
            return MoveResult(
                exit_code=1,
                moved=moved,
                pending=0,
                first_problem_path=first_blocker.path,
                reason="held work remains: " + first_blocker.reason,
                succeeded=False,
                trashed_folders=trashed,
                trash_notes=trash_notes,
                held=len(plan.held_clips),
                partial=True,
            )
        return MoveResult(
            exit_code=0,
            moved=moved,
            pending=0,
            succeeded=True,
            trashed_folders=trashed,
            trash_notes=trash_notes,
        )
    except KeyboardInterrupt:
        return _failed_result(
            moved,
            total,
            plan.source_root,
            "interrupted before the batch finished",
        )
    finally:
        if lock is not None and hasattr(lock, "release"):
            try:
                lock.release()
            except Exception:
                pass
        elif lock is not None and hasattr(lock, "__exit__"):
            try:
                lock.__exit__(None, None, None)
            except Exception:
                pass
