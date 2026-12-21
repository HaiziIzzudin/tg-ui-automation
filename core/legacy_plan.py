"""Pure filename parsing, appearance grouping and plan model for legacy sorting.

This module never touches a disk, a terminal, a clock or a media file. Scan
observations arrive as plain records, and the same concrete plan is used by the
read-only preview and (later) by approved apply.
"""

import datetime
import os
import re
from dataclasses import dataclass
from typing import Iterable, List, Optional, Sequence, Tuple

from core import day_folders

LEGACY_EXTENSION = ".mp4"
DEFAULT_GAP_MINUTES = 360
DAY_FOLDER_PREFIX = "Recordings"

# Any child folder with this name is dated output, even if the date is not a
# real calendar date. Case-insensitive on purpose because Windows is.
RESERVED_DAY_FOLDER_PATTERN = re.compile(r"^Recordings-[0-9]{8}$", re.IGNORECASE)

SPAN_REVIEW_THRESHOLD = datetime.timedelta(hours=24)


def is_reserved_day_folder_name(name: str) -> bool:
    """Return True when *name* looks like any Recordings-YYYYMMDD folder."""
    return RESERVED_DAY_FOLDER_PATTERN.fullmatch(name) is not None


@dataclass(frozen=True)
class LegacyName:
    """The username and written start moment read from a legacy Clip name."""

    username: str
    start: datetime.datetime


def parse_legacy_name(file_name: str) -> Optional[LegacyName]:
    """Read a participant Clip name with either date width, or return None.

    Accepted shapes are ``<username>_YYMMDD_HHMMSS.mp4`` and
    ``<username>_YYYYMMDD_HHMMSS.mp4``. The final two underscore-separated
    fields are read from the right. The username is preserved exactly,
    including underscores, spaces, emoji and filename case. Unsupported
    extensions, screen Clip names, empty usernames, invalid calendar dates and
    invalid clocks are refused.
    """
    if not isinstance(file_name, str):
        return None
    stem, extension = os.path.splitext(file_name)
    if extension.lower() != LEGACY_EXTENSION:
        return None
    parts = stem.rsplit("_", 2)
    if len(parts) != 3:
        return None
    username, date_text, clock_text = parts
    if not username:
        return None
    if not _ascii_digits(date_text, (6, 8)) or not _six_ascii_digits(clock_text):
        return None
    if len(date_text) == 6:
        year = 2000 + int(date_text[0:2])
        month = int(date_text[2:4])
        day = int(date_text[4:6])
    else:
        year = int(date_text[0:4])
        if not 2000 <= year <= 2099:
            return None
        month = int(date_text[4:6])
        day = int(date_text[6:8])
    try:
        start = datetime.datetime(
            year,
            month,
            day,
            int(clock_text[0:2]),
            int(clock_text[2:4]),
            int(clock_text[4:6]),
        )
    except ValueError:
        return None
    return LegacyName(username=username, start=start)


def _ascii_digits(text: str, lengths: Tuple[int, ...]) -> bool:
    return (
        len(text) in lengths
        and text.isascii()
        and text.isdigit()
    )


def _six_ascii_digits(text: str) -> bool:
    return len(text) == 6 and text.isascii() and text.isdigit()


@dataclass(frozen=True)
class FileObservation:
    """Ordinary metadata for one accepted source Clip (never media content)."""

    size: int
    mtime_ns: int
    device: int
    inode: int
    file_type: str = "regular"


@dataclass(frozen=True)
class DirectoryObservation:
    """Identity of one supplied root folder."""

    path: str
    device: int
    inode: int


@dataclass(frozen=True)
class ClipCandidate:
    """One filename-admitted source Clip before grouping."""

    source_path: str
    relative_path: str
    username: str
    filename: str
    start: datetime.datetime
    observation: Optional[FileObservation] = None


@dataclass(frozen=True)
class LegacyClip:
    """One accepted Clip with its appearance date and planned destination."""

    source_path: str
    relative_path: str
    username: str
    filename: str
    start: datetime.datetime
    planned_date: datetime.date
    destination_path: str
    observation: Optional[FileObservation] = None


@dataclass(frozen=True)
class Appearance:
    """A run of one person's Clips; every Clip files under the first date."""

    username: str
    assigned_date: datetime.date
    clips: Tuple[LegacyClip, ...]

    @property
    def first_start(self) -> datetime.datetime:
        return self.clips[0].start

    @property
    def last_start(self) -> datetime.datetime:
        return self.clips[-1].start

    @property
    def span(self) -> datetime.timedelta:
        return self.last_start - self.first_start

    @property
    def spans_24_hours(self) -> bool:
        return self.span >= SPAN_REVIEW_THRESHOLD


@dataclass(frozen=True)
class Exclusion:
    """A source entry left where it lies, with the plain reason why."""

    path: str
    reason: str


@dataclass(frozen=True)
class Blocker:
    """A destination or plan problem that must be fixed before moving."""

    path: str
    reason: str


@dataclass(frozen=True)
class DestinationTargetObservation:
    """Read-only destination state and identities for one planned Clip.

    Carry path spelling, existing parent identities, the identity of the
    existing ancestor used for the volume check, and whether the target was
    already occupied when the plan was checked. Later approval rechecks this.
    """

    destination_path: str
    day_folder_path: str
    person_folder_path: str
    day_folder_observation: Optional[DirectoryObservation] = None
    person_folder_observation: Optional[DirectoryObservation] = None
    existing_ancestor_path: Optional[str] = None
    existing_ancestor_observation: Optional[DirectoryObservation] = None
    existing_ancestor_volume: Optional[int] = None
    target_exists: bool = False
    target_observation: Optional[FileObservation] = None


@dataclass(frozen=True)
class HeldAppearance:
    """An appearance kept in place by a local destination problem."""

    appearance: Appearance
    blockers: Tuple[Blocker, ...]


@dataclass(frozen=True)
class LegacyPlan:
    """The one concrete plan shared by preview and later approved apply."""

    source_root: str
    output_root: str
    gap_minutes: int
    clips: Tuple[LegacyClip, ...]
    appearances: Tuple[Appearance, ...]
    exclusions: Tuple[Exclusion, ...]
    blockers: Tuple[Blocker, ...] = ()
    source_root_observation: Optional[DirectoryObservation] = None
    output_root_observation: Optional[DirectoryObservation] = None
    source_volume: Optional[int] = None
    output_volume: Optional[int] = None
    destination_observations: Tuple[DestinationTargetObservation, ...] = ()
    source_observed_at: Optional[float] = None
    single_person: bool = False
    held_appearances: Tuple[HeldAppearance, ...] = ()
    global_blockers: Tuple[Blocker, ...] = ()

    @property
    def eligible_appearances(self) -> Tuple[Appearance, ...]:
        if self.global_blockers:
            return ()
        held = {item.appearance for item in self.held_appearances}
        return tuple(
            appearance
            for appearance in self.appearances
            if appearance not in held
        )

    @property
    def eligible_clips(self) -> Tuple[LegacyClip, ...]:
        return tuple(
            clip
            for appearance in self.eligible_appearances
            for clip in appearance.clips
        )

    @property
    def held_clips(self) -> Tuple[LegacyClip, ...]:
        return tuple(
            clip
            for item in self.held_appearances
            for clip in item.appearance.clips
        )

    @property
    def has_held_work(self) -> bool:
        return bool(self.held_appearances or self.global_blockers)

    @property
    def is_partial(self) -> bool:
        return bool(self.eligible_appearances and self.has_held_work)


@dataclass(frozen=True)
class DestinationLayout:
    """One planned Clip's destination folders and full path."""

    day_name: str
    day_folder_path: str
    person_folder_path: str
    destination_path: str


def destination_layout(
    output_root: str,
    username: str,
    planned_date: datetime.date,
    filename: str,
) -> DestinationLayout:
    """The one owner of Recordings-YYYYMMDD/day/person/file layout."""
    day_name = day_folders.day_folder_name(DAY_FOLDER_PREFIX, planned_date)
    day_folder = day_folders.day_folder_path(
        output_root, DAY_FOLDER_PREFIX, planned_date
    )
    person_folder = day_folders.person_folder_path(day_folder, username)
    destination = os.path.join(person_folder, filename)
    return DestinationLayout(
        day_name=day_name,
        day_folder_path=day_folder,
        person_folder_path=person_folder,
        destination_path=destination,
    )


def group_appearances(
    candidates: Sequence[ClipCandidate],
    output_root: str,
    gap_minutes: int,
) -> Tuple[Tuple[LegacyClip, ...], Tuple[Appearance, ...]]:
    """Group accepted Clips per exact username and build destinations.

    Clips are ordered by written start time with the source-relative path as a
    deterministic tie-breaker. A gap strictly greater than *gap_minutes* starts
    a new appearance; equality stays together. Every Clip in an appearance is
    filed under the first Clip's date.
    """
    if isinstance(gap_minutes, bool) or not isinstance(gap_minutes, int) or gap_minutes <= 0:
        raise ValueError("gap minutes must be a positive whole number")
    try:
        cutoff = datetime.timedelta(minutes=gap_minutes)
    except OverflowError as exc:
        raise ValueError("gap minutes is too large") from exc

    by_username: dict[str, List[ClipCandidate]] = {}
    for candidate in candidates:
        by_username.setdefault(candidate.username, []).append(candidate)

    all_clips: List[LegacyClip] = []
    appearances: List[Appearance] = []
    usernames = sorted(by_username, key=lambda name: (name.casefold(), name))
    for username in usernames:
        ordered = sorted(
            by_username[username],
            key=lambda clip: (clip.start, clip.relative_path),
        )
        runs: List[List[ClipCandidate]] = []
        current: List[ClipCandidate] = []
        previous: Optional[ClipCandidate] = None
        for candidate in ordered:
            if previous is not None and candidate.start - previous.start > cutoff:
                runs.append(current)
                current = []
            current.append(candidate)
            previous = candidate
        if current:
            runs.append(current)

        for run in runs:
            assigned_date = run[0].start.date()
            clips: List[LegacyClip] = []
            for candidate in run:
                destination = destination_layout(
                    output_root, username, assigned_date, candidate.filename
                ).destination_path
                clips.append(
                    LegacyClip(
                        source_path=candidate.source_path,
                        relative_path=candidate.relative_path,
                        username=candidate.username,
                        filename=candidate.filename,
                        start=candidate.start,
                        planned_date=assigned_date,
                        destination_path=destination,
                        observation=candidate.observation,
                    )
                )
            frozen = tuple(clips)
            all_clips.extend(frozen)
            appearances.append(
                Appearance(
                    username=username,
                    assigned_date=assigned_date,
                    clips=frozen,
                )
            )
    return tuple(all_clips), tuple(appearances)


def build_plan(
    source_root: str,
    output_root: str,
    gap_minutes: int,
    candidates: Iterable[ClipCandidate],
    exclusions: Iterable[Exclusion] = (),
    source_root_observation: Optional[DirectoryObservation] = None,
    output_root_observation: Optional[DirectoryObservation] = None,
    source_observed_at: Optional[float] = None,
    single_person: bool = False,
) -> LegacyPlan:
    """Build the pure plan: grouping, exclusions and observations only.

    Destination checks and observations are attached by the separate
    destination-check seam, which returns the same plan object updated.
    """
    clips, appearances = group_appearances(
        tuple(candidates), output_root, gap_minutes
    )
    return LegacyPlan(
        source_root=source_root,
        output_root=output_root,
        gap_minutes=gap_minutes,
        clips=clips,
        appearances=appearances,
        exclusions=tuple(exclusions),
        blockers=(),
        source_root_observation=source_root_observation,
        output_root_observation=output_root_observation,
        source_observed_at=source_observed_at,
        single_person=single_person,
    )


def format_span(span: datetime.timedelta) -> str:
    """Render a start-to-start span as HH:MM:SS even beyond one day."""
    total = int(span.total_seconds())
    hours, remainder = divmod(total, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
