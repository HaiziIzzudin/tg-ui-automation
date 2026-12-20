"""Read-only Windows destination checks for the legacy sorter.

Everything here observes names, paths and ordinary filesystem metadata only.
No media is opened, no link or junction is followed, and nothing is created,
moved or deleted. The returned blockers feed the one summary renderer; the
observations live on the plan so later approval can recheck the same plan.
"""

import ctypes
import os
import stat
from dataclasses import dataclass, replace
from typing import Dict, Iterable, List, Optional, Tuple

from core.legacy_fs import (
    InvalidInputError,
    directory_observation,
    entry_kind,
    file_observation,
    is_reparse,
    matching_names,
    path_spelling_matches,
    reject_path_text,
    windows_key,
)
from core.legacy_plan import (
    Blocker,
    DestinationTargetObservation,
    DirectoryObservation,
    FileObservation,
    LegacyPlan,
    build_plan,
    destination_layout,
)

_FORBIDDEN_COMPONENT_CHARS = set('<>:"/\\|?*')
_RESERVED_NAMES = {
    "con",
    "prn",
    "aux",
    "nul",
    "conin$",
    "conout$",
}
for _digit in "123456789¹²³":
    _RESERVED_NAMES.add("com" + _digit)
    _RESERVED_NAMES.add("lpt" + _digit)

_LOCAL_DRIVE_TYPES = {2, 3, 6}  # removable, fixed, ramdisk - not remote or optical


def _component_problem(component: str) -> Optional[str]:
    if not component or component in (".", ".."):
        return "is not a usable Windows name"
    if any(ord(ch) < 32 for ch in component):
        return "contains control characters"
    if any(ch in _FORBIDDEN_COMPONENT_CHARS for ch in component):
        return "contains a character Windows forbids"
    if component.endswith(" ") or component.endswith("."):
        return "ends with a space or dot, which Windows treats ambiguously"
    stem = windows_key(component.split(".", 1)[0].rstrip(" "))
    if stem in _RESERVED_NAMES:
        return "is a reserved Windows device name"
    return None


def _drive_is_local(path: str) -> bool:
    if os.name != "nt":
        return True
    drive, _ = os.path.splitdrive(os.path.abspath(path))
    if not drive:
        return False
    try:
        root = drive + "\\"
        drive_type = ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(root))
    except Exception:
        return False
    return drive_type in _LOCAL_DRIVE_TYPES


class DestinationProbe:
    """The only filesystem doorway used by destination checks.

    Defaults read the real machine. Tests inject controlled stand-ins for
    unavailable checks, aliases, different volumes or non-local drives.
    """

    def lstat(self, path: str):
        return os.lstat(path)

    def scandir_names(self, path: str) -> Tuple[str, ...]:
        with os.scandir(path) as iterator:
            return tuple(entry.name for entry in iterator)

    def volume_key(self, path: str, st) -> int:
        return st.st_dev

    def is_local_volume(self, path: str, st) -> bool:
        return _drive_is_local(path)


@dataclass(frozen=True)
class DestinationReport:
    """Blockers plus the read-only observations made while checking a plan."""

    blockers: Tuple[Blocker, ...]
    observations: Tuple[DestinationTargetObservation, ...]
    source_root_observation: Optional[DirectoryObservation] = None
    output_root_observation: Optional[DirectoryObservation] = None
    source_volume: Optional[int] = None
    output_volume: Optional[int] = None


@dataclass(frozen=True)
class _DirCheck:
    status: str  # "present", "missing" or "blocked"
    observation: Optional[DirectoryObservation] = None
    st: object = None


class _Context:
    def __init__(self, probe: DestinationProbe):
        self.probe = probe
        self.blockers: List[Blocker] = []
        self._names: Dict[str, Tuple[str, ...]] = {}
        self._dirs: Dict[Tuple[str, str], _DirCheck] = {}

    def add(self, path: str, reason: str) -> None:
        self.blockers.append(Blocker(path=path, reason=reason))

    def names(self, path: str) -> Tuple[str, ...]:
        key = os.path.normcase(os.path.abspath(path))
        cached = self._names.get(key)
        if cached is None:
            cached = tuple(self.probe.scandir_names(path))
            self._names[key] = cached
        return cached

    def directory(self, parent_abs: str, component: str, display_path: str) -> _DirCheck:
        cache_key = (os.path.normcase(os.path.abspath(parent_abs)), component)
        cached = self._dirs.get(cache_key)
        if cached is not None:
            return cached
        result = self._inspect_directory(parent_abs, component, display_path)
        self._dirs[cache_key] = result
        return result

    def _inspect_directory(
        self, parent_abs: str, component: str, display_path: str
    ) -> _DirCheck:
        intended_abs = os.path.join(parent_abs, component)
        try:
            names = self.names(parent_abs)
        except OSError as exc:
            self.add(display_path, f"could not check destination folder: {exc}")
            return _DirCheck(status="blocked")
        matches = matching_names(names, component)
        if len(matches) > 1:
            listed = ", ".join(sorted(matches))
            self.add(
                display_path,
                "more than one existing entry has this name when letter case "
                f"is ignored: {listed}",
            )
            return _DirCheck(status="blocked")
        if matches:
            actual_name = matches[0]
            if actual_name != component:
                self.add(
                    display_path,
                    f"existing entry is spelled '{actual_name}', not "
                    f"'{component}'; wrong spelling is not reused",
                )
                return _DirCheck(status="blocked")
            try:
                st = self.probe.lstat(intended_abs)
            except OSError as exc:
                self.add(
                    display_path, f"could not check destination folder: {exc}"
                )
                return _DirCheck(status="blocked")
            if is_reparse(st):
                self.add(
                    display_path,
                    "existing entry is a link or junction; links are not followed",
                )
                return _DirCheck(status="blocked")
            if not stat.S_ISDIR(st.st_mode):
                self.add(
                    display_path, "existing entry is not an ordinary folder"
                )
                return _DirCheck(status="blocked")
            observation = directory_observation(display_path, st)
            return _DirCheck(
                status="present", observation=observation, st=st
            )
        try:
            st = self.probe.lstat(intended_abs)
        except FileNotFoundError:
            return _DirCheck(status="missing")
        except OSError as exc:
            self.add(display_path, f"could not check destination folder: {exc}")
            return _DirCheck(status="blocked")
        # Actual Windows lookup found something even though the parent listing
        # showed no matching name: an 8.3 short name or other hidden name.
        self.add(
            display_path,
            "existing entry is reached only through a different spelling or "
            "short name; it is not reused",
        )
        return _DirCheck(status="blocked")


def _inspect_root(
    ctx: _Context, raw_path: str, label: str
) -> Tuple[Optional[DirectoryObservation], object, Optional[str], Optional[str]]:
    """Walk one supplied root read-only.

    Returns (observation, stat, absolute_path, blocker_path). Any problem adds
    a blocker and returns observation None.
    """

    try:
        text = reject_path_text(raw_path)
    except InvalidInputError as exc:
        ctx.add(raw_path, str(exc))
        return None, None, None, None
    spelling_ok, spelling_why = path_spelling_matches(text, ctx.names)
    if not spelling_ok:
        ctx.add(raw_path, f"{label} folder path: {spelling_why}")
        return None, None, None, None
    absolute = os.path.abspath(text)
    drive, tail = os.path.splitdrive(absolute)
    parts = [part for part in tail.replace("/", "\\").split("\\") if part]
    start = drive + "\\" if drive else os.sep
    try:
        st = ctx.probe.lstat(start)
    except OSError as exc:
        ctx.add(raw_path, f"could not check {label} folder: {exc}")
        return None, None, None, None
    if is_reparse(st):
        ctx.add(raw_path, f"{label} folder path goes through a link or junction")
        return None, None, None, None
    if not stat.S_ISDIR(st.st_mode):
        ctx.add(raw_path, f"{label} folder path is not a folder")
        return None, None, None, None
    current = start
    for part in parts:
        current = os.path.join(current, part)
        try:
            st = ctx.probe.lstat(current)
        except FileNotFoundError:
            ctx.add(raw_path, f"{label} folder does not exist")
            return None, None, None, None
        except OSError as exc:
            ctx.add(raw_path, f"could not check {label} folder: {exc}")
            return None, None, None, None
        if is_reparse(st):
            ctx.add(
                raw_path,
                f"{label} folder path goes through a link or junction at {current}",
            )
            return None, None, None, None
        if not stat.S_ISDIR(st.st_mode):
            ctx.add(
                raw_path,
                f"{label} folder path entry is not an ordinary folder: {current}",
            )
            return None, None, None, None
    observation = directory_observation(absolute, st)
    return observation, st, absolute, raw_path


def _unique_sorted(blockers: List[Blocker]) -> Tuple[Blocker, ...]:
    seen = set()
    unique: List[Blocker] = []
    for blocker in blockers:
        key = (windows_key(blocker.path), blocker.reason)
        if key not in seen:
            seen.add(key)
            unique.append(blocker)
    unique.sort(
        key=lambda item: (windows_key(item.path), item.path, item.reason)
    )
    return tuple(unique)


def inspect_destinations(
    plan: LegacyPlan, probe: Optional[DestinationProbe] = None
) -> DestinationReport:
    """Run every read-only destination check and return blockers + observations."""

    if not plan.clips:
        return DestinationReport(blockers=(), observations=())

    ctx = _Context(probe or DestinationProbe())

    source_observation, source_st, source_abs, _ = _inspect_root(
        ctx, plan.source_root, "input"
    )
    output_observation, output_st, output_abs, _ = _inspect_root(
        ctx, plan.output_root, "output"
    )

    source_volume: Optional[int] = None
    output_volume: Optional[int] = None
    if source_st is not None and source_abs is not None:
        try:
            source_volume = ctx.probe.volume_key(source_abs, source_st)
        except OSError as exc:
            ctx.add(plan.source_root, f"could not check input volume: {exc}")
    if output_st is not None and output_abs is not None:
        try:
            output_volume = ctx.probe.volume_key(output_abs, output_st)
        except OSError as exc:
            ctx.add(plan.output_root, f"could not check output volume: {exc}")
        try:
            local = ctx.probe.is_local_volume(output_abs, output_st)
        except OSError as exc:
            ctx.add(plan.output_root, f"could not check output drive type: {exc}")
            local = True
        if not local:
            ctx.add(
                plan.output_root,
                "output folder is not on a local Windows drive",
            )
        if (
            source_volume is not None
            and output_volume is not None
            and source_volume != output_volume
        ):
            ctx.add(
                plan.output_root,
                "output folder is on a different volume from the input folder",
            )

    # Plan-level checks: component validity, username aliases, target clashes.
    unique_usernames = sorted({clip.username for clip in plan.clips})
    names_by_key: Dict[str, List[str]] = {}
    for username in unique_usernames:
        names_by_key.setdefault(windows_key(username), []).append(username)
    equivalent_names: Dict[str, List[str]] = {}
    for group in names_by_key.values():
        if len(group) > 1:
            for username in group:
                equivalent_names[username] = [
                    other for other in group if other != username
                ]

    expected_by_clip: List[Tuple[object, str, str, str, str, bool]] = []
    destinations_by_key: Dict[str, List[Tuple[str, object]]] = {}
    for clip in plan.clips:
        layout = destination_layout(
            plan.output_root,
            clip.username,
            clip.planned_date,
            clip.filename,
        )
        day_name = layout.day_name
        day_display = layout.day_folder_path
        person_display = layout.person_folder_path
        expected_destination = layout.destination_path

        components_ok = True
        day_problem = _component_problem(day_name)
        if day_problem:
            ctx.add(day_display, f"Day Folder name {day_problem}")
            components_ok = False
        username_problem = _component_problem(clip.username)
        if username_problem:
            ctx.add(person_display, f"username {username_problem}")
            components_ok = False
        filename_problem = _component_problem(clip.filename)
        if filename_problem:
            ctx.add(
                expected_destination, f"filename {filename_problem}"
            )
            components_ok = False

        layout_ok = os.path.normpath(
            clip.destination_path
        ) == os.path.normpath(expected_destination)
        if not layout_ok:
            ctx.add(
                clip.destination_path,
                "planned destination does not match "
                "Recordings-YYYYMMDD/<username>/<original filename>",
            )

        if clip.username in equivalent_names:
            others = ", ".join(
                repr(other) for other in sorted(equivalent_names[clip.username])
            )
            ctx.add(
                person_display,
                f"username '{clip.username}' differs only by letter case from "
                f"another planned username: {others}; names that differ only "
                "by case are not merged",
            )

        key = windows_key(os.path.normpath(expected_destination))
        destinations_by_key.setdefault(key, []).append(
            (expected_destination, clip)
        )
        expected_by_clip.append(
            (
                clip,
                day_name,
                day_display,
                person_display,
                expected_destination,
                components_ok and layout_ok,
            )
        )

    for group in destinations_by_key.values():
        if len(group) < 2:
            continue
        exact: Dict[str, List[object]] = {}
        for destination, clip in group:
            exact.setdefault(destination, []).append(clip)
        for destination, clips in exact.items():
            if len(clips) > 1:
                ctx.add(
                    destination,
                    "more than one source Clip is planned for the same "
                    f"destination ({len(clips)} Clips)",
                )
        if len(exact) > 1:
            destinations = list(exact)
            for destination in destinations:
                others = [other for other in destinations if other != destination]
                ctx.add(
                    destination,
                    "destination collides with another planned destination "
                    "that differs only by letter case: " + ", ".join(others),
                )

    observations: List[DestinationTargetObservation] = []
    can_probe = (
        output_observation is not None
        and output_st is not None
        and output_abs is not None
        and source_observation is not None
    )
    for (
        clip,
        day_name,
        day_display,
        person_display,
        expected_destination,
        probe_ok,
    ) in expected_by_clip:
        if not can_probe or not probe_ok:
            continue

        day_abs = os.path.join(output_abs, day_name)
        day_check = ctx.directory(output_abs, day_name, day_display)
        day_obs = day_check.observation if day_check.status == "present" else None
        person_obs: Optional[DirectoryObservation] = None
        person_st = None
        ancestor_display = plan.output_root
        ancestor_obs = output_observation
        ancestor_st = output_st

        if day_check.status == "present":
            person_component = clip.username
            person_check = ctx.directory(
                day_abs, person_component, person_display
            )
            if person_check.status == "present":
                person_obs = person_check.observation
                person_st = person_check.st
                ancestor_display = person_display
                ancestor_obs = person_obs
                ancestor_st = person_st
            else:
                ancestor_display = day_display
                ancestor_obs = day_obs
                ancestor_st = day_check.st
        elif day_check.status == "missing":
            pass
        else:
            ancestor_display = plan.output_root
            ancestor_obs = output_observation
            ancestor_st = output_st

        ancestor_abs = os.path.abspath(ancestor_display)
        ancestor_volume: Optional[int] = None
        if ancestor_st is not None:
            try:
                ancestor_volume = ctx.probe.volume_key(
                    ancestor_abs, ancestor_st
                )
            except OSError as exc:
                ctx.add(
                    expected_destination,
                    f"could not check destination volume: {exc}",
                )
        if (
            source_volume is not None
            and ancestor_volume is not None
            and ancestor_volume != source_volume
        ):
            ctx.add(
                expected_destination,
                "destination is on a different volume from the source Clip",
            )
        if (
            clip.observation is not None
            and source_st is not None
            and clip.observation.device != source_st.st_dev
        ):
            ctx.add(
                clip.source_path,
                "source Clip is on a different volume from the input folder",
            )

        target_exists = False
        target_observation: Optional[FileObservation] = None
        if person_obs is not None:
            person_abs = os.path.abspath(person_display)
            destination_abs = os.path.join(person_abs, clip.filename)
            try:
                names = ctx.names(person_abs)
            except OSError as exc:
                ctx.add(
                    expected_destination,
                    f"could not check destination: {exc}",
                )
                names = None
            if names is not None:
                matches = list(matching_names(names, clip.filename))
                destination_st = None
                lookup_exists = False
                lookup_failed = False
                try:
                    destination_st = ctx.probe.lstat(destination_abs)
                    lookup_exists = True
                except FileNotFoundError:
                    lookup_exists = False
                except OSError as exc:
                    lookup_failed = True
                    ctx.add(
                        expected_destination,
                        f"could not check destination: {exc}",
                    )
                if not lookup_failed and (matches or lookup_exists):
                    target_exists = True
                    if destination_st is None and matches:
                        try:
                            destination_st = ctx.probe.lstat(
                                os.path.join(person_abs, matches[0])
                            )
                        except OSError:
                            destination_st = None
                    if destination_st is not None:
                        target_observation = file_observation(destination_st)
                    if matches and lookup_exists:
                        if matches[0] != clip.filename:
                            reason = (
                                "destination already occupied by an existing "
                                f"entry spelled '{matches[0]}'"
                            )
                        else:
                            reason = (
                                "destination already occupied; nothing will "
                                "be overwritten"
                            )
                    elif lookup_exists and not matches:
                        reason = (
                            "destination already occupied by an existing entry "
                            "reached through a different spelling or short name"
                        )
                    else:
                        reason = (
                            "destination already occupied; nothing will be "
                            "overwritten"
                        )
                    ctx.add(expected_destination, reason)

        observations.append(
            DestinationTargetObservation(
                destination_path=clip.destination_path,
                day_folder_path=day_display,
                person_folder_path=person_display,
                day_folder_observation=day_obs,
                person_folder_observation=person_obs,
                existing_ancestor_path=ancestor_display,
                existing_ancestor_observation=ancestor_obs,
                existing_ancestor_volume=ancestor_volume,
                target_exists=target_exists,
                target_observation=target_observation,
            )
        )

    return DestinationReport(
        blockers=_unique_sorted(ctx.blockers),
        observations=tuple(observations),
        source_root_observation=source_observation,
        output_root_observation=output_observation,
        source_volume=source_volume,
        output_volume=output_volume,
    )


def build_checked_plan(
    *,
    source_root: str,
    output_root: str,
    gap_minutes: int,
    candidates: Iterable[object],
    exclusions: Iterable[object] = (),
    source_root_observation: Optional[DirectoryObservation] = None,
    output_root_observation: Optional[DirectoryObservation] = None,
    destination_probe: Optional[DestinationProbe] = None,
    source_observed_at: Optional[float] = None,
    single_person: bool = False,
) -> LegacyPlan:
    """Build the pure plan, then attach read-only destination checks to it."""
    plan = build_plan(
        source_root=source_root,
        output_root=output_root,
        gap_minutes=gap_minutes,
        candidates=candidates,
        exclusions=exclusions,
        source_root_observation=source_root_observation,
        output_root_observation=output_root_observation,
        source_observed_at=source_observed_at,
        single_person=single_person,
    )
    report = inspect_destinations(plan, probe=destination_probe)
    return replace(
        plan,
        blockers=report.blockers,
        source_root_observation=(
            report.source_root_observation or plan.source_root_observation
        ),
        output_root_observation=(
            report.output_root_observation or plan.output_root_observation
        ),
        source_volume=report.source_volume,
        output_volume=report.output_volume,
        destination_observations=report.observations,
    )
