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
    file_observation,
    is_reparse,
    names_alias,
    path_spelling_matches,
    reject_path_text,
    windows_key,
)
from core.legacy_plan import (
    Appearance,
    Blocker,
    DestinationTargetObservation,
    DirectoryObservation,
    FileObservation,
    HeldAppearance,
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

    def child_names_alias(
        self, parent_path: str, first: str, second: str
    ) -> bool:
        """Return True when *first* and *second* are one child name here."""
        return names_alias(first, second)


@dataclass(frozen=True)
class DestinationReport:
    """Blockers plus the read-only observations made while checking a plan."""

    blockers: Tuple[Blocker, ...]
    observations: Tuple[DestinationTargetObservation, ...]
    source_root_observation: Optional[DirectoryObservation] = None
    output_root_observation: Optional[DirectoryObservation] = None
    source_volume: Optional[int] = None
    output_volume: Optional[int] = None
    held_appearances: Tuple[HeldAppearance, ...] = ()
    global_blockers: Tuple[Blocker, ...] = ()


DIR_PRESENT = "present"
DIR_MISSING = "missing"
DIR_BLOCKED = "blocked"


@dataclass(frozen=True)
class _DirCheck:
    status: str
    observation: Optional[DirectoryObservation] = None
    st: object = None
    problems: Tuple[Tuple[str, str], ...] = ()


class _Context:
    def __init__(self, probe: DestinationProbe):
        self.probe = probe
        self.blockers: List[Blocker] = []
        self.global_blockers: List[Blocker] = []
        self.held: Dict[Appearance, List[Blocker]] = {}
        self._names: Dict[str, Tuple[str, ...]] = {}
        self._dirs: Dict[Tuple[str, str], _DirCheck] = {}

    def add_global(self, path: str, reason: str) -> None:
        blocker = Blocker(path=path, reason=reason)
        self.blockers.append(blocker)
        self.global_blockers.append(blocker)

    def add_local(
        self, appearance: Optional[Appearance], path: str, reason: str
    ) -> None:
        blocker = Blocker(path=path, reason=reason)
        self.blockers.append(blocker)
        if appearance is None:
            self.global_blockers.append(blocker)
        else:
            self.held.setdefault(appearance, []).append(blocker)

    def add_local_many(
        self,
        appearances: Iterable[Appearance],
        path: str,
        reason: str,
    ) -> None:
        seen = set()
        for appearance in appearances:
            if appearance in seen:
                continue
            seen.add(appearance)
            self.add_local(appearance, path, reason)

    def names(self, path: str) -> Tuple[str, ...]:
        key = os.path.abspath(path)
        cached = self._names.get(key)
        if cached is None:
            cached = tuple(self.probe.scandir_names(path))
            self._names[key] = cached
        return cached

    def alias_matches(
        self,
        parent_abs: str,
        names: Iterable[str],
        component: str,
    ) -> Tuple[str, ...]:
        matches: List[str] = []
        for existing in names:
            if existing == component or self.probe.child_names_alias(
                parent_abs, existing, component
            ):
                matches.append(existing)
        return tuple(matches)

    def directory(self, parent_abs: str, component: str, display_path: str) -> _DirCheck:
        cache_key = (os.path.abspath(parent_abs), component)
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
            return _DirCheck(
                status=DIR_BLOCKED,
                problems=(
                    (display_path, f"could not check destination folder: {exc}"),
                ),
            )
        try:
            matches = self.alias_matches(parent_abs, names, component)
        except OSError as exc:
            return _DirCheck(
                status=DIR_BLOCKED,
                problems=(
                    (
                        display_path,
                        "could not check whether destination folder names "
                        f"collide: {exc}",
                    ),
                ),
            )
        if len(matches) > 1:
            listed = ", ".join(sorted(matches))
            return _DirCheck(
                status=DIR_BLOCKED,
                problems=(
                    (
                        display_path,
                        "more than one existing entry has this name on this "
                        f"destination folder: {listed}",
                    ),
                ),
            )
        if matches:
            actual_name = matches[0]
            if actual_name != component:
                return _DirCheck(
                    status=DIR_BLOCKED,
                    problems=(
                        (
                            display_path,
                            f"existing entry is spelled '{actual_name}', not "
                            f"'{component}'; wrong spelling is not reused",
                        ),
                    ),
                )
            try:
                st = self.probe.lstat(intended_abs)
            except OSError as exc:
                return _DirCheck(
                    status=DIR_BLOCKED,
                    problems=(
                        (
                            display_path,
                            f"could not check destination folder: {exc}",
                        ),
                    ),
                )
            if is_reparse(st):
                return _DirCheck(
                    status=DIR_BLOCKED,
                    problems=(
                        (
                            display_path,
                            "existing entry is a link or junction; links are "
                            "not followed",
                        ),
                    ),
                )
            if not stat.S_ISDIR(st.st_mode):
                return _DirCheck(
                    status=DIR_BLOCKED,
                    problems=(
                        (
                            display_path,
                            "existing entry is not an ordinary folder",
                        ),
                    ),
                )
            observation = directory_observation(display_path, st)
            return _DirCheck(
                status=DIR_PRESENT, observation=observation, st=st
            )
        try:
            st = self.probe.lstat(intended_abs)
        except FileNotFoundError:
            return _DirCheck(status=DIR_MISSING)
        except OSError as exc:
            return _DirCheck(
                status=DIR_BLOCKED,
                problems=(
                    (display_path, f"could not check destination folder: {exc}"),
                ),
            )
        # Actual lookup found something even though the parent listing showed
        # no matching name: an 8.3 short name or other hidden name.
        return _DirCheck(
            status=DIR_BLOCKED,
            problems=(
                (
                    display_path,
                    "existing entry is reached only through a different "
                    "spelling or short name; it is not reused",
                ),
            ),
        )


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
        ctx.add_global(raw_path, str(exc))
        return None, None, None, None
    spelling_ok, spelling_why = path_spelling_matches(text, ctx.names)
    if not spelling_ok:
        ctx.add_global(raw_path, f"{label} folder path: {spelling_why}")
        return None, None, None, None
    absolute = os.path.abspath(text)
    drive, tail = os.path.splitdrive(absolute)
    parts = [part for part in tail.replace("/", "\\").split("\\") if part]
    start = drive + "\\" if drive else os.sep
    try:
        st = ctx.probe.lstat(start)
    except OSError as exc:
        ctx.add_global(raw_path, f"could not check {label} folder: {exc}")
        return None, None, None, None
    if is_reparse(st):
        ctx.add_global(
            raw_path, f"{label} folder path goes through a link or junction"
        )
        return None, None, None, None
    if not stat.S_ISDIR(st.st_mode):
        ctx.add_global(raw_path, f"{label} folder path is not a folder")
        return None, None, None, None
    current = start
    for part in parts:
        current = os.path.join(current, part)
        try:
            st = ctx.probe.lstat(current)
        except FileNotFoundError:
            ctx.add_global(raw_path, f"{label} folder does not exist")
            return None, None, None, None
        except OSError as exc:
            ctx.add_global(raw_path, f"could not check {label} folder: {exc}")
            return None, None, None, None
        if is_reparse(st):
            ctx.add_global(
                raw_path,
                f"{label} folder path goes through a link or junction at {current}",
            )
            return None, None, None, None
        if not stat.S_ISDIR(st.st_mode):
            ctx.add_global(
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
        key = (blocker.path, blocker.reason)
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
            ctx.add_global(
                plan.source_root, f"could not check input volume: {exc}"
            )
    if output_st is not None and output_abs is not None:
        try:
            output_volume = ctx.probe.volume_key(output_abs, output_st)
        except OSError as exc:
            ctx.add_global(
                plan.output_root, f"could not check output volume: {exc}"
            )
        try:
            local = ctx.probe.is_local_volume(output_abs, output_st)
        except OSError as exc:
            ctx.add_global(
                plan.output_root, f"could not check output drive type: {exc}"
            )
            local = True
        if not local:
            ctx.add_global(
                plan.output_root,
                "output folder is not on a local Windows drive",
            )
        if (
            source_volume is not None
            and output_volume is not None
            and source_volume != output_volume
        ):
            ctx.add_global(
                plan.output_root,
                "output folder is on a different volume from the input folder",
            )

    def appearance_for(clip) -> Optional[Appearance]:
        for appearance in plan.appearances:
            if clip in appearance.clips:
                return appearance
        return None

    expected_by_clip: List[
        Tuple[object, Optional[Appearance], str, str, str, str, bool]
    ] = []
    layout_rows: List[Tuple[object, Optional[Appearance], object]] = []
    for clip in plan.clips:
        appearance = appearance_for(clip)
        layout = destination_layout(
            plan.output_root,
            clip.username,
            clip.planned_date,
            clip.filename,
        )
        layout_rows.append((clip, appearance, layout))
        day_name = layout.day_name
        day_display = layout.day_folder_path
        person_display = layout.person_folder_path
        expected_destination = layout.destination_path

        components_ok = True
        day_problem = _component_problem(day_name)
        if day_problem:
            ctx.add_local(
                appearance, day_display, f"Day Folder name {day_problem}"
            )
            components_ok = False
        username_problem = _component_problem(clip.username)
        if username_problem:
            ctx.add_local(
                appearance, person_display, f"username {username_problem}"
            )
            components_ok = False
        filename_problem = _component_problem(clip.filename)
        if filename_problem:
            ctx.add_local(
                appearance,
                expected_destination,
                f"filename {filename_problem}",
            )
            components_ok = False

        layout_ok = os.path.normpath(
            clip.destination_path
        ) == os.path.normpath(expected_destination)
        if not layout_ok:
            ctx.add_local(
                appearance,
                clip.destination_path,
                "planned destination does not match "
                "Recordings-YYYYMMDD/<username>/<original filename>",
            )

        expected_by_clip.append(
            (
                clip,
                appearance,
                day_name,
                day_display,
                person_display,
                expected_destination,
                components_ok and layout_ok,
            )
        )

    # Planned sibling conflicts, checked under each exact destination parent.
    rows_by_day: Dict[str, List[Tuple[object, Optional[Appearance], object]]] = {}
    for row in layout_rows:
        key = os.path.normpath(row[2].day_folder_path)
        rows_by_day.setdefault(key, []).append(row)
    for rows in rows_by_day.values():
        day_folder_display = rows[0][2].day_folder_path
        day_parent_abs = os.path.abspath(os.path.dirname(day_folder_display))
        rows_by_person: Dict[str, List[Tuple[object, Optional[Appearance], object]]] = {}
        for row in rows:
            rows_by_person.setdefault(row[0].username, []).append(row)

        def _add_for_rows(
            selected_rows, path: str, reason: str
        ) -> None:
            appearances = [
                row[1] for row in selected_rows if row[1] is not None
            ]
            if appearances:
                ctx.add_local_many(appearances, path, reason)
            else:
                ctx.add_local(None, path, reason)

        def _check_pair_collisions(
            groups_by_name,
            parent_abs: str,
            *,
            path_for_rows,
            error_reason,
            collision_reason,
        ) -> None:
            names = sorted(
                groups_by_name, key=lambda name: (windows_key(name), name)
            )
            for index, first_name in enumerate(names):
                first_rows = groups_by_name[first_name]
                first_path = path_for_rows(first_rows, first_name)
                for second_name in names[index + 1:]:
                    second_rows = groups_by_name[second_name]
                    second_path = path_for_rows(second_rows, second_name)
                    try:
                        aliases = ctx.probe.child_names_alias(
                            parent_abs, first_name, second_name
                        )
                    except OSError as exc:
                        reason = error_reason(first_name, second_name, exc)
                        _add_for_rows(first_rows, first_path, reason)
                        _add_for_rows(second_rows, second_path, reason)
                        continue
                    if not aliases:
                        continue
                    first_reason, second_reason = collision_reason(
                        first_name, second_name, first_path, second_path
                    )
                    _add_for_rows(first_rows, first_path, first_reason)
                    _add_for_rows(second_rows, second_path, second_reason)

        _check_pair_collisions(
            rows_by_person,
            day_parent_abs,
            path_for_rows=lambda rows, _name: rows[0][2].person_folder_path,
            error_reason=lambda first_name, second_name, exc: (
                f"could not check whether planned person folders "
                f"'{first_name}' and '{second_name}' collide on this "
                f"destination folder: {exc}"
            ),
            collision_reason=lambda first_name, second_name, _first, _second: (
                (
                    f"planned person folders '{first_name}' and '{second_name}' "
                    "are treated as the same name on this destination folder "
                    "(including letter case); both are held",
                )
                * 2
            ),
        )

        for username, person_rows in rows_by_person.items():
            person_display = person_rows[0][2].person_folder_path
            person_parent_abs = os.path.abspath(person_display)
            by_filename: Dict[str, List[Tuple[object, Optional[Appearance], object]]] = {}
            for row in person_rows:
                by_filename.setdefault(row[0].filename, []).append(row)
            for filename, same_name_rows in by_filename.items():
                if len(same_name_rows) < 2:
                    continue
                destination = same_name_rows[0][2].destination_path
                _add_for_rows(
                    same_name_rows,
                    destination,
                    "more than one source Clip is planned for the same "
                    f"destination ({len(same_name_rows)} Clips)",
                )
            _check_pair_collisions(
                by_filename,
                person_parent_abs,
                path_for_rows=lambda rows, _name: rows[0][2].destination_path,
                error_reason=lambda first_file, second_file, exc: (
                    f"could not check whether planned destinations "
                    f"'{first_file}' and '{second_file}' collide on "
                    f"this destination folder: {exc}"
                ),
                collision_reason=lambda first_file, second_file, first, second: (
                    (
                        "destination collides with another planned destination "
                        "that differs only by letter case or is treated as the "
                        f"same name on this destination folder: {second}"
                    ),
                    (
                        "destination collides with another planned destination "
                        "that differs only by letter case or is treated as the "
                        f"same name on this destination folder: {first}"
                    ),
                ),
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
        appearance,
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
        for problem_path, problem_reason in day_check.problems:
            ctx.add_local(appearance, problem_path, problem_reason)
        day_obs = day_check.observation if day_check.status == DIR_PRESENT else None
        person_obs: Optional[DirectoryObservation] = None
        person_st = None
        ancestor_display = plan.output_root
        ancestor_obs = output_observation
        ancestor_st = output_st

        if day_check.status == DIR_PRESENT:
            person_component = clip.username
            person_check = ctx.directory(
                day_abs, person_component, person_display
            )
            for problem_path, problem_reason in person_check.problems:
                ctx.add_local(appearance, problem_path, problem_reason)
            if person_check.status == DIR_PRESENT:
                person_obs = person_check.observation
                person_st = person_check.st
                ancestor_display = person_display
                ancestor_obs = person_obs
                ancestor_st = person_st
            else:
                ancestor_display = day_display
                ancestor_obs = day_obs
                ancestor_st = day_check.st
        elif day_check.status == DIR_MISSING:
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
                ctx.add_local(
                    appearance,
                    expected_destination,
                    f"could not check destination volume: {exc}",
                )
        if (
            source_volume is not None
            and ancestor_volume is not None
            and ancestor_volume != source_volume
        ):
            ctx.add_local(
                appearance,
                expected_destination,
                "destination is on a different volume from the source Clip",
            )
        if (
            clip.observation is not None
            and source_st is not None
            and clip.observation.device != source_st.st_dev
        ):
            ctx.add_local(
                appearance,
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
                ctx.add_local(
                    appearance,
                    expected_destination,
                    f"could not check destination: {exc}",
                )
                names = None
            if names is not None:
                try:
                    matches = ctx.alias_matches(
                        person_abs, names, clip.filename
                    )
                except OSError as exc:
                    ctx.add_local(
                        appearance,
                        expected_destination,
                        "could not check whether destination names collide: "
                        f"{exc}",
                    )
                    matches = None
                if matches is not None:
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
                        ctx.add_local(
                            appearance,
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
                            if (
                                matches == (clip.filename,)
                            ):
                                reason = (
                                    "destination already occupied; nothing "
                                    "will be overwritten"
                                )
                            elif len(matches) > 1:
                                reason = (
                                    "destination already occupied by existing "
                                    "entries: "
                                    + ", ".join(repr(item) for item in matches)
                                )
                            else:
                                reason = (
                                    "destination already occupied by an "
                                    "existing entry spelled "
                                    f"'{matches[0]}'"
                                )
                        elif lookup_exists and not matches:
                            reason = (
                                "destination already occupied by an existing "
                                "entry reached through a different spelling or "
                                "short name"
                            )
                        else:
                            reason = (
                                "destination already occupied; nothing will be "
                                "overwritten"
                            )
                        ctx.add_local(
                            appearance, expected_destination, reason
                        )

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

    held_appearances: List[HeldAppearance] = []
    for appearance in plan.appearances:
        blockers = ctx.held.get(appearance)
        if blockers:
            held_appearances.append(
                HeldAppearance(
                    appearance=appearance,
                    blockers=_unique_sorted(list(blockers)),
                )
            )
    return DestinationReport(
        blockers=_unique_sorted(ctx.blockers),
        observations=tuple(observations),
        source_root_observation=source_observation,
        output_root_observation=output_observation,
        source_volume=source_volume,
        output_volume=output_volume,
        held_appearances=tuple(held_appearances),
        global_blockers=_unique_sorted(ctx.global_blockers),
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
    restored_appearances: Iterable[Appearance] = (),
    extra_held_appearances: Iterable[
        Tuple[Appearance, Iterable[Blocker]]
    ] = (),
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
        restored_appearances=restored_appearances,
    )
    report = inspect_destinations(plan, probe=destination_probe)
    held_map = {
        item.appearance: list(item.blockers)
        for item in report.held_appearances
    }
    all_blockers = list(report.blockers)
    for appearance, blockers in extra_held_appearances:
        for blocker in blockers:
            held_map.setdefault(appearance, []).append(blocker)
            all_blockers.append(blocker)
    held_appearances = []
    for appearance in plan.appearances:
        blockers = held_map.get(appearance)
        if blockers:
            seen = set()
            unique = []
            for blocker in blockers:
                key = (blocker.path, blocker.reason)
                if key not in seen:
                    seen.add(key)
                    unique.append(blocker)
            unique.sort(
                key=lambda item: (
                    windows_key(item.path),
                    item.path,
                    item.reason,
                )
            )
            held_appearances.append(
                HeldAppearance(
                    appearance=appearance,
                    blockers=tuple(unique),
                )
            )
    blockers_seen = set()
    unique_blockers = []
    for blocker in all_blockers:
        key = (blocker.path, blocker.reason)
        if key not in blockers_seen:
            blockers_seen.add(key)
            unique_blockers.append(blocker)
    unique_blockers.sort(
        key=lambda item: (
            windows_key(item.path),
            item.path,
            item.reason,
        )
    )
    return replace(
        plan,
        blockers=tuple(unique_blockers),
        source_root_observation=(
            report.source_root_observation or plan.source_root_observation
        ),
        output_root_observation=(
            report.output_root_observation or plan.output_root_observation
        ),
        source_volume=report.source_volume,
        output_volume=report.output_volume,
        destination_observations=report.observations,
        held_appearances=tuple(held_appearances),
        global_blockers=report.global_blockers,
    )
