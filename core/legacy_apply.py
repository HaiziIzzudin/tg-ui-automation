"""Approval, revalidation and safe same-volume moving for legacy sorting.

Only ordinary names, paths and filesystem metadata are observed here. Media is
never opened, read, hashed, copied, recycled or deleted. A move is one
same-volume Windows rename that refuses to replace an existing entry.
"""

import ctypes
import os
import stat
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

from core import day_folders
from core.legacy_destination_checks import (
    DestinationProbe,
    _file_observation,
    _is_reparse,
    _windows_key,
    inspect_destinations,
)
from core.legacy_plan import (
    DAY_FOLDER_PREFIX,
    DirectoryObservation,
    FileObservation,
    LegacyPlan,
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
    stdout.write(move_prompt(len(plan.clips)) + " ")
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
            from ctypes import wintypes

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
            from ctypes import wintypes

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

    def lines(self) -> Tuple[str, ...]:
        lines = [f"Moved: {self.moved} clip(s). Pending: {self.pending} clip(s)."]
        if self.first_problem_path is not None:
            lines.append(
                "First affected path: "
                + _safe_display(self.first_problem_path)
            )
        if self.reason is not None:
            lines.append("Reason: " + _safe_display(self.reason))
        if self.succeeded:
            lines.append("Done: all moves finished.")
        return tuple(lines)


class _Stop(Exception):
    def __init__(self, path: str, reason: str, stale: bool = False):
        super().__init__(reason)
        self.path = path
        self.reason = reason
        self.stale = stale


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
    absolute = os.path.abspath(path)
    drive, tail = os.path.splitdrive(absolute)
    parts = [part for part in tail.replace("/", "\\").split("\\") if part]
    current = drive + "\\" if drive else os.sep
    for part in parts:
        try:
            names = probe.scandir_names(current)
        except OSError as exc:
            return False, f"could not list folder {current}: {exc}"
        if part not in names:
            return (
                False,
                "folder spelling changed or is reached only through a "
                f"different spelling: {os.path.join(current, part)}",
            )
        current = os.path.join(current, part)
    return True, ""


def _directory_state(path: str, probe: DestinationProbe):
    try:
        st = probe.lstat(path)
    except FileNotFoundError:
        return "missing", None, None, None
    except OSError as exc:
        return "error", None, None, exc
    if _is_reparse(st):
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
    except OSError as exc:
        return False, f"could not check destination folder: {exc}"
    key = _windows_key(name)
    matches = [entry for entry in names if _windows_key(entry) == key]
    if matches == [name]:
        return True, ""
    if matches:
        return (
            False,
            "folder is spelled "
            + ", ".join(repr(item) for item in matches)
            + f", not {name!r}; wrong spelling is not used",
        )
    return False, f"folder spelling changed; {name!r} is not present"


def revalidate_plan(
    plan: LegacyPlan,
    *,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    probe: DestinationProbe,
) -> None:
    """Refuse the reviewed plan if anything changed since the preview.

    Raises _Stop with a plain reason and path on the first difference.
    """
    if plan.source_observed_at is None:
        raise _Stop(
            plan.source_root,
            "the source metadata observation time is missing; run a fresh preview",
            stale=True,
        )
    elapsed = clock() - plan.source_observed_at
    if elapsed < REQUIRED_SOURCE_OBSERVATION_GAP_SECONDS:
        sleep(REQUIRED_SOURCE_OBSERVATION_GAP_SECONDS - elapsed)

    for root in (plan.source_root, plan.output_root):
        ok, why = _path_spelling_matches(root, probe)
        if not ok:
            raise _Stop(root, why + "; run a fresh preview", stale=True)

    report = inspect_destinations(plan, probe=probe)
    if report.blockers:
        first = report.blockers[0]
        raise _Stop(
            first.path,
            f"destination check no longer passes: {first.reason}; "
            "run a fresh preview",
            stale=True,
        )
    if not _same_directory_identity(
        report.source_root_observation, plan.source_root_observation
    ):
        raise _Stop(
            plan.source_root,
            "the input folder identity changed since the preview; "
            "run a fresh preview",
            stale=True,
        )
    if not _same_directory_identity(
        report.output_root_observation, plan.output_root_observation
    ):
        raise _Stop(
            plan.output_root,
            "the output folder identity changed since the preview; "
            "run a fresh preview",
            stale=True,
        )
    if report.source_volume != plan.source_volume:
        raise _Stop(
            plan.source_root,
            "the input folder volume changed since the preview; "
            "run a fresh preview",
            stale=True,
        )
    if report.output_volume != plan.output_volume:
        raise _Stop(
            plan.output_root,
            "the output folder volume changed since the preview; "
            "run a fresh preview",
            stale=True,
        )

    # Destination path spelling, directory identities, volume and vacancy.
    fresh_by_destination = {
        item.destination_path: item for item in report.observations
    }
    reviewed_by_destination = {
        item.destination_path: item for item in plan.destination_observations
    }
    if len(report.observations) != len(plan.destination_observations):
        raise _Stop(
            plan.output_root,
            "the destination inventory changed since the preview; "
            "run a fresh preview",
            stale=True,
        )
    for clip in plan.clips:
        day_name = day_folders.day_folder_name(
            DAY_FOLDER_PREFIX, clip.planned_date
        )
        expected_day = os.path.join(plan.output_root, day_name)
        expected_person = day_folders.person_folder_path(
            expected_day, clip.username
        )
        expected_destination = os.path.join(expected_person, clip.filename)
        if (
            clip.destination_path != expected_destination
            or expected_destination not in reviewed_by_destination
            or expected_destination not in fresh_by_destination
        ):
            raise _Stop(
                expected_destination,
                "planned destination path spelling changed since the preview; "
                "run a fresh preview",
                stale=True,
            )
        reviewed = reviewed_by_destination[expected_destination]
        fresh = fresh_by_destination[expected_destination]
        if (
            reviewed.destination_path != expected_destination
            or fresh.destination_path != expected_destination
            or fresh.day_folder_path != reviewed.day_folder_path
            or fresh.person_folder_path != reviewed.person_folder_path
        ):
            raise _Stop(
                expected_destination,
                "destination path spelling changed since the preview; "
                "run a fresh preview",
                stale=True,
            )
        if not _same_directory_identity(
            reviewed.day_folder_observation, fresh.day_folder_observation
        ):
            raise _Stop(
                reviewed.day_folder_path,
                "destination Day Folder identity changed since the preview; "
                "run a fresh preview",
                stale=True,
            )
        if not _same_directory_identity(
            reviewed.person_folder_observation,
            fresh.person_folder_observation,
        ):
            raise _Stop(
                reviewed.person_folder_path,
                "destination person folder identity changed since the preview; "
                "run a fresh preview",
                stale=True,
            )
        if (
            reviewed.existing_ancestor_path != fresh.existing_ancestor_path
            or not _same_directory_identity(
                reviewed.existing_ancestor_observation,
                fresh.existing_ancestor_observation,
            )
            or reviewed.existing_ancestor_volume
            != fresh.existing_ancestor_volume
        ):
            raise _Stop(
                expected_destination,
                "destination folder identity or volume changed since the "
                "preview; run a fresh preview",
                stale=True,
            )
        if fresh.target_exists or fresh.target_observation is not None:
            raise _Stop(
                expected_destination,
                "destination became occupied since the preview; "
                "run a fresh preview",
                stale=True,
            )

    # Re-scan the source with the same mode and compare accepted inventory and
    # ordinary metadata.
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
        raise _Stop(
            plan.source_root,
            f"could not re-read the source folder: {exc}; run a fresh preview",
            stale=True,
        ) from exc

    expected = {}
    for clip in plan.clips:
        expected[clip.source_path] = (
            clip.relative_path,
            clip.username,
            clip.filename,
            clip.start,
            clip.observation,
        )
    actual = {}
    for candidate in scan.candidates:
        actual[candidate.source_path] = (
            candidate.relative_path,
            candidate.username,
            candidate.filename,
            candidate.start,
            candidate.observation,
        )
    for path in sorted(set(actual) - set(expected), key=lambda item: (item.casefold(), item)):
        raise _Stop(
            path,
            "a new eligible Clip appeared in the source since the preview; "
            "run a fresh preview",
            stale=True,
        )
    for path in sorted(set(expected) - set(actual), key=lambda item: (item.casefold(), item)):
        raise _Stop(
            path,
            "a reviewed source Clip is missing or no longer eligible; "
            "run a fresh preview",
            stale=True,
        )
    for path in sorted(set(expected) & set(actual), key=lambda item: (item.casefold(), item)):
        expected_relative, expected_user, expected_name, expected_start, expected_obs = expected[path]
        actual_relative, actual_user, actual_name, actual_start, actual_obs = actual[path]
        if (
            expected_relative != actual_relative
            or expected_user != actual_user
            or expected_name != actual_name
            or expected_start != actual_start
        ):
            raise _Stop(
                path,
                "source inventory or path spelling changed since the preview; "
                "run a fresh preview",
                stale=True,
            )
        if expected_obs != actual_obs:
            raise _Stop(
                path,
                "source metadata (identity, type, size or last-write time) "
                "changed since the preview; run a fresh preview",
                stale=True,
            )


def _source_check(clip, probe: DestinationProbe) -> Tuple[FileObservation, object]:
    try:
        st = probe.lstat(clip.source_path)
    except FileNotFoundError:
        raise _Stop(
            clip.source_path,
            "source Clip disappeared before its move",
            stale=True,
        )
    except OSError as exc:
        raise _Stop(
            clip.source_path,
            f"could not check source Clip before its move: {exc}",
        )
    if _is_reparse(st):
        raise _Stop(
            clip.source_path,
            "source Clip is now a link or junction; it is not moved",
            stale=True,
        )
    observation = _file_observation(st)
    if clip.observation is None or observation != clip.observation:
        raise _Stop(
            clip.source_path,
            "source Clip metadata (identity, type, size or last-write time) "
            "changed before its move; run a fresh preview",
            stale=True,
        )
    parent = os.path.dirname(clip.source_path)
    try:
        names = probe.scandir_names(parent)
    except OSError as exc:
        raise _Stop(
            clip.source_path,
            f"could not check source folder before its move: {exc}",
        )
    if names.count(clip.filename) != 1 or any(
        _windows_key(name) == _windows_key(clip.filename)
        and name != clip.filename
        for name in names
    ):
        raise _Stop(
            clip.source_path,
            "source path spelling changed before its move; run a fresh preview",
            stale=True,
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
    key = os.path.normcase(os.path.abspath(path))
    state, observation, st, problem = _directory_state(path, probe)
    if state == "missing":
        if reviewed_observation is not None:
            raise _Stop(
                path,
                "destination folder disappeared since the preview; "
                "run a fresh preview",
                stale=True,
            )
        try:
            os.mkdir(path)
        except FileExistsError:
            raise _Stop(
                path,
                "a new destination folder appeared and was not created by "
                "this run; run a fresh preview",
                stale=True,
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
            raise _Stop(path, why, stale=True)
        created[key] = observation
        return observation, st
    if state != "present":
        raise _Stop(
            path,
            f"destination folder is not usable: {problem}",
            stale=True,
        )
    ok, why = _directory_spelling_ok(parent_path, name, probe)
    if not ok:
        raise _Stop(path, why, stale=True)
    if reviewed_observation is not None:
        if not _same_directory_identity(reviewed_observation, observation):
            raise _Stop(
                path,
                "destination folder identity changed since the preview; "
                "run a fresh preview",
                stale=True,
            )
        return observation, st
    if key not in created or not _same_directory_identity(
        created[key], observation
    ):
        raise _Stop(
            path,
            "a new destination folder appeared and was not created by this "
            "run; run a fresh preview",
            stale=True,
        )
    return observation, st


def _check_target_vacant(
    person_path: str, filename: str, destination_path: str, probe: DestinationProbe
) -> None:
    try:
        names = probe.scandir_names(person_path)
    except OSError as exc:
        raise _Stop(
            destination_path,
            f"could not check destination folder before moving: {exc}",
        )
    key = _windows_key(filename)
    matches = [name for name in names if _windows_key(name) == key]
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
                stale=True,
            )
        raise _Stop(
            destination_path,
            "destination is now occupied; nothing will be overwritten",
            stale=True,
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
            stale=True,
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
        return _file_observation(st)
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
        "the interrupted rename could not be confirmed through path and "
        "file identity metadata; its result is uncertain",
    )


def _plain_rename_error(exc: OSError, destination_path: str) -> str:
    winerror = getattr(exc, "winerror", None)
    errno_value = getattr(exc, "errno", None)
    if isinstance(exc, FileExistsError) or winerror in (80, 183):
        return (
            "destination is occupied ("
            + _safe_display(destination_path)
            + "); the atomic rename refused to overwrite and the Clip is "
            "still pending"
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
    usernames = sorted(
        {clip.username for clip in plan.clips},
        key=lambda name: (name.casefold(), name),
    )
    for username in usernames:
        clips = [clip for clip in plan.clips if clip.username == username]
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
) -> MoveResult:
    """Apply an already-approved plan, stopping safely on the first problem."""
    clock = time.monotonic if clock is None else clock
    sleep = time.sleep if sleep is None else sleep
    probe = probe or DestinationProbe()
    renamer = renamer or WindowsSameVolumeRenamer()
    lock_factory = lock_factory or (lambda: WindowsMoveLock())

    total = len(plan.clips)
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
            return MoveResult(
                exit_code=1,
                moved=0,
                pending=total,
                first_problem_path=plan.source_root,
                reason=str(exc),
            )
        except Exception as exc:
            return MoveResult(
                exit_code=1,
                moved=0,
                pending=total,
                first_problem_path=plan.source_root,
                reason=f"could not acquire the shared move lock: {exc}",
            )

        try:
            revalidate_plan(plan, clock=clock, sleep=sleep, probe=probe)
        except _Stop as stop:
            return MoveResult(
                exit_code=1,
                moved=0,
                pending=total,
                first_problem_path=stop.path,
                reason=stop.reason,
            )

        destination_by_path = {
            item.destination_path: item
            for item in plan.destination_observations
        }
        created: Dict[str, DirectoryObservation] = {}
        order = move_order(plan)
        for index, clip in enumerate(order):
            if before_move is not None:
                before_move(clip)
            try:
                source_obs, source_st = _source_check(clip, probe)
                destination_obs = destination_by_path.get(clip.destination_path)
                if destination_obs is None:
                    raise _Stop(
                        clip.destination_path,
                        "destination observation is missing; run a fresh preview",
                        stale=True,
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
                        "output folder identity changed during the run",
                        stale=True,
                    )
                day_name = day_folders.day_folder_name(
                    DAY_FOLDER_PREFIX, clip.planned_date
                )
                expected_day = os.path.join(plan.output_root, day_name)
                person_path = day_folders.person_folder_path(
                    expected_day, clip.username
                )
                expected_destination = os.path.join(
                    person_path, clip.filename
                )
                if clip.destination_path != expected_destination:
                    raise _Stop(
                        expected_destination,
                        "destination path spelling changed during the run",
                        stale=True,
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
                    return MoveResult(
                        exit_code=1,
                        moved=moved,
                        pending=total - moved,
                        first_problem_path=clip.source_path,
                        reason=why,
                    )
                except OSError as exc:
                    outcome, why = _classify_interrupted_rename(
                        clip, probe
                    )
                    if outcome == "moved":
                        moved += 1
                        return MoveResult(
                            exit_code=1,
                            moved=moved,
                            pending=total - moved,
                            first_problem_path=clip.source_path,
                            reason=(
                                "the rename reported an error but metadata "
                                "shows the Clip arrived: "
                                + _plain_rename_error(
                                    exc, clip.destination_path
                                )
                            ),
                        )
                    return MoveResult(
                        exit_code=1,
                        moved=moved,
                        pending=total - moved,
                        first_problem_path=clip.source_path,
                        reason=_plain_rename_error(
                            exc, clip.destination_path
                        ),
                    )
                moved += 1
            except _Stop as stop:
                return MoveResult(
                    exit_code=1,
                    moved=moved,
                    pending=total - moved,
                    first_problem_path=stop.path,
                    reason=stop.reason,
                )
            except KeyboardInterrupt:
                return MoveResult(
                    exit_code=1,
                    moved=moved,
                    pending=total - moved,
                    first_problem_path=clip.source_path,
                    reason="interrupted before the rename started",
                )
            except OSError as exc:
                return MoveResult(
                    exit_code=1,
                    moved=moved,
                    pending=total - moved,
                    first_problem_path=clip.source_path,
                    reason=f"could not prepare or check the move: {exc}",
                )
        return MoveResult(
            exit_code=0,
            moved=moved,
            pending=0,
            succeeded=True,
        )
    except KeyboardInterrupt:
        return MoveResult(
            exit_code=1,
            moved=moved,
            pending=total - moved,
            first_problem_path=plan.source_root,
            reason="interrupted before the batch finished",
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
