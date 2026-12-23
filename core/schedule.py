"""Pure-logic schedule checker for Format A schedule files.

Answers two questions: given the content of a schedule file and a moment on the
local clock, is running allowed now, and on which calendar date did the Time
Range containing that moment begin? The second answer is the Recording Day a
Clip belongs to. This module is pure logic — it never touches windows, the
screen, processes, or the clock itself; the caller supplies the moment.

Format A:
    {
      "mon-fri": ["08:00-17:00"],
      "sat": ["10:00-12:30", "13:30-18:00"],
      "all": ["22:00-02:00"],
      "16 nov": ["22:00-02:00"],
      "16/11/2026": [],
      "16 November 2026": []
    }

Weekly keys are day names (case-insensitive ``"mon"``...``"sun"``), day spans
such as ``"mon-fri"`` (including week-wrapping spans such as ``"sat-mon"``), or
the special key ``"all"``. Values are non-empty lists of time ranges written
``"HH:MM-HH:MM"`` or ``"HH:MM:SS-HH:MM:SS"`` (seconds optional, but uniform
within a single range). A range start counts as inside, its end as outside.
Ranges may cross midnight.

A Special Date key names one local calendar date. Its hours replace all
ordinary starts on that date and suppress any incoming overnight tail; an
empty list is a Holiday Closure (no Allowed Period and no outgoing range).
Recognized spellings are day-first numeric ``D/M``, ``D-M``, ``D/M/YYYY`` and
``D-M-YYYY``, English full or three-letter month names before or after the day
(with an optional correct ordinal and optional comma before a four-digit year),
and the literal case-insensitive alias ``N|nov 16`` for ``nov 16``. Yearless
dates roll to this year when today or later, otherwise next year; explicit
years never roll. Parsing never samples the clock.
"""

import datetime
import json
import os
import re
from dataclasses import dataclass
from typing import (
    Dict,
    FrozenSet,
    Iterable,
    List,
    Optional,
    Tuple,
    Union,
)

SCHEDULE_FILENAME = "schedule.json"

_DAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_DAY_INDEX = {name: index for index, name in enumerate(_DAY_NAMES)}
_ALL_DAYS = frozenset(_DAY_INDEX.values())

_TIME_RE = re.compile(r"^(\d{2}):(\d{2})(?::(\d{2}))?$")

_SECONDS_PER_HOUR = 3600
_SECONDS_PER_MINUTE = 60
_SECONDS_PER_DAY = 24 * _SECONDS_PER_HOUR

_MONTHS = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}
_MONTH_PATTERN = "(" + "|".join(
    sorted((name for name in _MONTHS), key=len, reverse=True)
) + ")"
_DAY_PATTERN = r"([0-9]{1,2})(st|nd|rd|th)?"
_YEAR_PATTERN = r"([0-9]{4})"

_NUMERIC_DATE_RE = re.compile(
    r"^([0-9]{1,2})([/-])([0-9]{1,2})(?:\2([0-9]{4}))?$"
)
_DAY_MONTH_YEAR_RE = re.compile(
    rf"^{_DAY_PATTERN}\s+{_MONTH_PATTERN}\s*,?\s*{_YEAR_PATTERN}$",
    re.IGNORECASE,
)
_DAY_MONTH_RE = re.compile(
    rf"^{_DAY_PATTERN}\s+{_MONTH_PATTERN}$",
    re.IGNORECASE,
)
_MONTH_DAY_YEAR_RE = re.compile(
    rf"^{_MONTH_PATTERN}\s+{_DAY_PATTERN}\s*,?\s*{_YEAR_PATTERN}$",
    re.IGNORECASE,
)
_MONTH_DAY_RE = re.compile(
    rf"^{_MONTH_PATTERN}\s+{_DAY_PATTERN}$",
    re.IGNORECASE,
)
_NOVEMBER_ALIAS_RE = re.compile(r"^n\s*\|\s*nov\s+16$", re.IGNORECASE)


class ScheduleError(Exception):
    """Raised when schedule content is broken.

    The message always names the offending key or range so the fault can be
    located in the file.
    """


@dataclass(frozen=True)
class TimeRange:
    """A start and end clock time, in seconds since local midnight.

    ``start`` is inclusive and ``end`` is exclusive. ``end`` may be smaller
    than ``start``, which means the range crosses midnight.
    """

    start: int
    end: int

    @property
    def crosses_midnight(self) -> bool:
        return self.start > self.end

    def covers(self, seconds: int) -> bool:
        """Return True when *seconds* (since midnight) fall inside the range."""
        if self.crosses_midnight:
            return seconds >= self.start or seconds < self.end
        return self.start <= seconds < self.end


@dataclass(frozen=True)
class ScheduleEntry:
    """A set of weekdays plus the time ranges that apply on them."""

    days: FrozenSet[int]
    ranges: Tuple[TimeRange, ...]


@dataclass(frozen=True)
class _DateSpec:
    year: Optional[int]
    month: int
    day: int


class _Pairs(list):
    """Ordered JSON object pairs, so repeated raw keys are never lost."""


class Schedule:
    """A parsed schedule. Ask it whether a given moment is allowed.

    A moment is allowed when any effective Time Range covers it. Matching
    weekly entries and ranges are joined (union); overlaps need no conflict
    handling. A Date Override replaces that date's ordinary starts and clips
    any incoming tail at midnight.
    """

    def __init__(
        self,
        entries: Iterable[ScheduleEntry],
        yearless_dates: Optional[
            Dict[Tuple[int, int], Tuple[TimeRange, ...]]
        ] = None,
        explicit_dates: Optional[
            Dict[Tuple[int, int, int], Tuple[TimeRange, ...]]
        ] = None,
    ):
        self.entries: List[ScheduleEntry] = list(entries)
        self._yearless_dates: Dict[
            Tuple[int, int], Tuple[TimeRange, ...]
        ] = dict(yearless_dates or {})
        self._explicit_dates: Dict[
            Tuple[int, int, int], Tuple[TimeRange, ...]
        ] = dict(explicit_dates or {})

    # -- Date rules ---------------------------------------------------------

    def _override_for(
        self, day: datetime.date
    ) -> Optional[Tuple[TimeRange, ...]]:
        """Return the date's override ranges, or None for an ordinary date.

        An empty tuple is a Holiday Closure, which is still an override.
        """
        explicit = self._explicit_dates.get((day.year, day.month, day.day))
        if explicit is not None:
            return explicit
        return self._yearless_dates.get((day.month, day.day))

    def _weekly_ranges_for(self, day: datetime.date) -> List[TimeRange]:
        weekday = day.weekday()
        ranges: List[TimeRange] = []
        for entry in self.entries:
            if weekday in entry.days:
                ranges.extend(entry.ranges)
        return ranges

    def ranges_starting_on(
        self, day: datetime.date
    ) -> List[Tuple[datetime.datetime, datetime.datetime]]:
        """Return effective ``(start, end)`` moments for ranges beginning *day*.

        A Date Override supplies that day's ranges (possibly none for a
        Holiday Closure) instead of the weekly entries. Any crossing range is
        clipped at the next midnight when the following date has its own Date
        Override, so an override never receives an incoming tail.
        """
        override = self._override_for(day)
        if override is not None:
            ranges: Iterable[TimeRange] = override
        else:
            ranges = self._weekly_ranges_for(day)

        next_date = day + datetime.timedelta(days=1)
        next_has_override = self._override_for(next_date) is not None
        midnight = datetime.datetime.combine(day, datetime.time())
        next_midnight = datetime.datetime.combine(next_date, datetime.time())

        result: List[Tuple[datetime.datetime, datetime.datetime]] = []
        for time_range in ranges:
            start = midnight + datetime.timedelta(seconds=time_range.start)
            if time_range.crosses_midnight:
                length = (
                    _SECONDS_PER_DAY - time_range.start + time_range.end
                )
                end = start + datetime.timedelta(seconds=length)
                if next_has_override and end > next_midnight:
                    end = next_midnight
            else:
                end = midnight + datetime.timedelta(seconds=time_range.end)
            result.append((start, end))
        return result

    def _effective_ranges_near(
        self, moment: datetime.datetime
    ) -> List[Tuple[datetime.datetime, datetime.datetime]]:
        """Collect ranges that can cover *moment*: today's and yesterday's."""
        ranges = self.ranges_starting_on(moment.date())
        previous = moment.date() - datetime.timedelta(days=1)
        ranges.extend(self.ranges_starting_on(previous))
        return ranges

    def is_allowed(self, moment: datetime.datetime) -> bool:
        """Return True when *moment* (local clock) falls in an allowed period."""
        for start, end in self._effective_ranges_near(moment):
            if start <= moment < end:
                return True
        return False

    def recording_day(self, moment: datetime.datetime) -> datetime.date:
        """Return the date on which the Time Range containing *moment* began.

        That date is the Recording Day a Clip starting at *moment* belongs to,
        so a moment after midnight inside a range that started the previous day
        still maps to the previous day.

        When several Time Ranges contain the moment, the earliest start wins:
        one moment must never yield two days. A moment outside every Time Range
        has no containing range, so its plain calendar date is returned.
        """
        earliest_start: Optional[datetime.datetime] = None
        for start, end in self._effective_ranges_near(moment):
            if start <= moment < end:
                if earliest_start is None or start < earliest_start:
                    earliest_start = start
        if earliest_start is None:
            return moment.date()
        return earliest_start.date()


def recording_day(
    schedule: Optional[Schedule], moment: datetime.datetime
) -> datetime.date:
    """Return the Recording Day *moment* belongs to.

    The caller passes the Schedule it currently holds, which is ``None`` when
    no schedule file exists. With no Schedule the day rule is the plain
    calendar date, and this helper answers that without the caller needing a
    branch of its own.
    """
    if schedule is None:
        return moment.date()
    return schedule.recording_day(moment)


# -- Parsing -----------------------------------------------------------------


def _parse_ordinary_key(key: str) -> Optional[FrozenSet[int]]:
    """Expand a weekly day name, span, or ``all``; None when not one."""
    normalized = key.strip().lower()

    if normalized == "all":
        return _ALL_DAYS

    if normalized in _DAY_INDEX:
        return frozenset({_DAY_INDEX[normalized]})

    if "-" in normalized:
        parts = normalized.split("-")
        if len(parts) == 2:
            start_name, end_name = parts[0].strip(), parts[1].strip()
            if start_name in _DAY_INDEX and end_name in _DAY_INDEX:
                start, end = _DAY_INDEX[start_name], _DAY_INDEX[end_name]
                days = set()
                cursor = start
                while True:
                    days.add(cursor)
                    if cursor == end:
                        break
                    cursor = (cursor + 1) % 7
                return frozenset(days)
    return None


def _ordinal_is_correct(day: int, suffix: Optional[str]) -> bool:
    if suffix is None:
        return True
    if 10 <= day % 100 <= 20:
        expected = "th"
    else:
        expected = {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    return suffix.lower() == expected


def _validate_date(
    key: str, year: Optional[int], month: int, day: int
) -> None:
    if year is None:
        if month == 2 and day == 29:
            raise ScheduleError(
                f"Invalid Special Date key '{key}': yearless 29 Feb is not "
                "allowed; add a four-digit leap year"
            )
        try:
            datetime.date(2000, month, day)
        except ValueError:
            raise ScheduleError(
                f"Invalid Special Date key '{key}': impossible date"
            )
        return
    try:
        datetime.date(year, month, day)
    except ValueError:
        raise ScheduleError(
            f"Invalid Special Date key '{key}': impossible date"
        )


def _parse_month_word(word: str) -> int:
    return _MONTHS[word.lower()]


def _parse_special_date_key(key: str) -> _DateSpec:
    """Parse one Special Date key, or raise ScheduleError naming it."""
    raw = key.strip()
    if not raw:
        raise ScheduleError(f"Invalid day key '{key}'")
    if "|" in raw:
        if not _NOVEMBER_ALIAS_RE.fullmatch(raw):
            raise ScheduleError(
                f"Invalid Special Date key '{key}': invalid November alias; "
                "the only accepted bar form is 'N|nov 16'"
            )
        return _DateSpec(None, 11, 16)

    numeric = _NUMERIC_DATE_RE.fullmatch(raw)
    if numeric is not None:
        day = int(numeric.group(1))
        month = int(numeric.group(3))
        year_text = numeric.group(4)
        year = int(year_text) if year_text is not None else None
        _validate_date(key, year, month, day)
        return _DateSpec(year, month, day)

    for pattern, month_first, has_year in (
        (_DAY_MONTH_YEAR_RE, False, True),
        (_DAY_MONTH_RE, False, False),
        (_MONTH_DAY_YEAR_RE, True, True),
        (_MONTH_DAY_RE, True, False),
    ):
        match = pattern.fullmatch(raw)
        if match is None:
            continue
        if month_first:
            month = _parse_month_word(match.group(1))
            day_text, suffix = match.group(2), match.group(3)
            year_text = match.group(4) if has_year else None
        else:
            day_text, suffix = match.group(1), match.group(2)
            month = _parse_month_word(match.group(3))
            year_text = match.group(4) if has_year else None
        day = int(day_text)
        if not _ordinal_is_correct(day, suffix):
            raise ScheduleError(
                f"Invalid Special Date key '{key}': wrong ordinal for day "
                f"{day}"
            )
        year = int(year_text) if year_text is not None else None
        _validate_date(key, year, month, day)
        return _DateSpec(year, month, day)

    raise ScheduleError(f"Invalid day key '{key}'")


def _parse_time_token(token: str, key: str, raw: str) -> Tuple[int, bool]:
    """Return ``(seconds_since_midnight, has_seconds)`` for one clock time."""
    match = _TIME_RE.match(token)
    if not match:
        raise ScheduleError(
            f"Invalid time range '{raw}' for day key '{key}': "
            f"bad time '{token}'"
        )
    hours, minutes = int(match.group(1)), int(match.group(2))
    seconds_text = match.group(3)
    seconds = int(seconds_text) if seconds_text is not None else 0
    if hours > 23 or minutes > 59 or seconds > 59:
        raise ScheduleError(
            f"Invalid time range '{raw}' for day key '{key}': "
            f"time out of range '{token}'"
        )
    return (
        hours * _SECONDS_PER_HOUR + minutes * _SECONDS_PER_MINUTE + seconds,
        seconds_text is not None,
    )


def _parse_range(raw: object, key: str) -> TimeRange:
    """Parse one ``"HH:MM-HH:MM"`` / ``"HH:MM:SS-HH:MM:SS"`` range string."""
    if not isinstance(raw, str):
        raise ScheduleError(
            f"Range for day key '{key}' must be a string, got {raw!r}"
        )

    parts = raw.split("-")
    if len(parts) != 2:
        raise ScheduleError(f"Invalid time range '{raw}' for day key '{key}'")

    start_seconds, start_has_seconds = _parse_time_token(parts[0].strip(), key, raw)
    end_seconds, end_has_seconds = _parse_time_token(parts[1].strip(), key, raw)

    if start_has_seconds != end_has_seconds:
        raise ScheduleError(
            f"Invalid time range '{raw}' for day key '{key}': "
            "start and end must use the same precision"
        )
    if start_seconds == end_seconds:
        raise ScheduleError(
            f"Time range '{raw}' for day key '{key}' has equal start and end"
        )
    return TimeRange(start_seconds, end_seconds)


def parse_schedule(content: str) -> Schedule:
    """Parse Format A schedule text into a :class:`Schedule`.

    Raises :class:`ScheduleError` with a message naming the offending key or
    range on any break.
    """
    if content is None or not content.strip():
        raise ScheduleError("Schedule content is empty")

    try:
        data = json.loads(content, object_pairs_hook=_Pairs)
    except json.JSONDecodeError as error:
        raise ScheduleError(f"Schedule is not valid JSON: {error}") from error

    if not isinstance(data, _Pairs):
        raise ScheduleError(
            f"Schedule must be a JSON object, got {type(data).__name__}"
        )
    if not data:
        raise ScheduleError("Schedule object is empty: it defines no day keys")

    entries: List[ScheduleEntry] = []
    yearless: Dict[Tuple[int, int], Tuple[TimeRange, ...]] = {}
    explicit: Dict[Tuple[int, int, int], Tuple[TimeRange, ...]] = {}
    seen_date_keys: Dict[
        Tuple[Optional[int], int, int], str
    ] = {}
    ordinary_seen: Dict[str, int] = {}

    for key, value in data:
        days = _parse_ordinary_key(key)
        if days is not None:
            # Ordinary JSON keys keep the old last-value-wins behaviour.
            if key in ordinary_seen:
                entries[ordinary_seen[key]] = _parse_weekly_entry(key, value)
            else:
                ordinary_seen[key] = len(entries)
                entries.append(_parse_weekly_entry(key, value))
            continue

        spec = _parse_special_date_key(key)
        normalized = (spec.year, spec.month, spec.day)
        if normalized in seen_date_keys:
            first_key = seen_date_keys[normalized]
            if first_key == key:
                raise ScheduleError(
                    f"Repeated Special Date key '{key}'"
                )
            raise ScheduleError(
                f"Duplicate Special Date key '{key}' conflicts with "
                f"'{first_key}' (same date)"
            )
        seen_date_keys[normalized] = key
        ranges = _parse_special_date_ranges(key, value)
        if spec.year is None:
            yearless[(spec.month, spec.day)] = ranges
        else:
            explicit[(spec.year, spec.month, spec.day)] = ranges

    return Schedule(entries, yearless, explicit)


def _is_json_array(value: object) -> bool:
    return isinstance(value, list) and not isinstance(value, _Pairs)


def _parse_weekly_entry(key: str, value: object) -> ScheduleEntry:
    days = _parse_ordinary_key(key)
    if not _is_json_array(value):
        raise ScheduleError(
            f"Day key '{key}' must map to a non-empty list of time ranges"
        )
    if not value:
        raise ScheduleError(f"Day key '{key}' has an empty time range list")
    ranges = tuple(_parse_range(item, key) for item in value)
    return ScheduleEntry(days=days, ranges=ranges)


def _parse_special_date_ranges(
    key: str, value: object
) -> Tuple[TimeRange, ...]:
    if not _is_json_array(value):
        raise ScheduleError(
            f"Special Date key '{key}' must map to a list of time ranges "
            "(an empty list closes the date)"
        )
    return tuple(_parse_range(item, key) for item in value)


def load_schedule(path: Union[str, os.PathLike]) -> Optional[Schedule]:
    """Read a schedule file and parse it, or return ``None`` when it is absent.

    Three outcomes, the same ones the monitor loop re-checks every cycle:

    * no file at *path* → return ``None`` (feature off; run as before),
    * a valid file → return the parsed :class:`Schedule`,
    * a broken or empty file → raise :class:`ScheduleError` naming the fault.

    Pure file reading: it never touches windows, the screen, processes, or the
    clock. ``path`` may be a :class:`str` or any path-like object.
    """
    try:
        with open(path, "r", encoding="utf-8") as handle:
            content = handle.read()
    except FileNotFoundError:
        return None
    except UnicodeDecodeError as error:
        raise ScheduleError(
            f"Schedule file is not valid UTF-8 text: {error}"
        ) from error
    return parse_schedule(content)
