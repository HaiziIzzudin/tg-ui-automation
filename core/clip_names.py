"""Read the person, day and clock out of a recorded Clip's file name.

Three shapes exist, and all must keep working forever because Clips written
before this effort stay readable:

- ``[name]_YYYYMMDD_HHMMSS.mp4`` - a Listed Person's Clip today, four-digit year.
- ``[name]_YYMMDD_HHMMSS.mp4`` — the same Clip as older runs wrote it, with a
  two-digit year; the century is always 20xx, because no Clip predates 2000.
- ``YYYYMMDD_HHMMSS.mp4`` — a screen Clip, or any other nameless Clip.

The pieces a caller needs are the person's part (empty for a nameless Clip),
the date, and the clock time. A name fitting no shape is **not** a Clip: it is
never guessed at, and the caller leaves it where it is. That is why
:func:`read_clip_name` answers with a record or with nothing, and why a shape
that matches but carries an impossible date (13th month, 25th hour) is also
nothing.

A four-digit reading is always tried before a two-digit one, so a name whose
leading digits could be read either way is filed under the year it plainly
says and never under a 19xx guess.

The module is pure: a string in, a record out. It never touches a disk, a
clock, a settings file, or a folder. Reading a whole folder is the caller's
job, because only the caller knows which files it owns.
"""

import datetime
import os
import re
from dataclasses import dataclass
from typing import Optional

# The one suffix the recording side writes. A name is a Clip only when it ends
# in this, so a note, a log, or a marker file can never be mistaken for one.
CLIP_FILE_SUFFIX = ".mp4"

# No Clip predates 2000, so a two-digit year always means 20xx.
TWO_DIGIT_YEAR_BASE = 2000

# Read left to right: an optional person part, then the date and the clock.
# The person part gives up characters one at a time, so the shortest reading
# wins; the suffix is part of the shape, so a trailing word makes it no Clip.
_CLIP_NAME_TEMPLATE = (
    r"^(?P<person>.*?)_?"
    r"(?P<year>{year})(?P<month>[0-9]{{2}})(?P<day>[0-9]{{2}})_"
    r"(?P<hour>[0-9]{{2}})(?P<minute>[0-9]{{2}})(?P<second>[0-9]{{2}})"
    + re.escape(CLIP_FILE_SUFFIX)
    + r"$"
)

# Four digits first: 2024 can never be filed under 1924.
_CLIP_NAME_PATTERNS = tuple(
    re.compile(_CLIP_NAME_TEMPLATE.format(year=width), re.IGNORECASE)
    for width in ("[0-9]{4}", "[0-9]{2}")
)


@dataclass(frozen=True)
class ClipName:
    """The three facts a Clip's name carries.

    *person* is the Clean Name the name begins with, and is empty for a screen
    Clip or any other nameless Clip. *date* is the day written in the name —
    for an old Clip that is the only surviving evidence of its Recording Day.
    *time* is the Clip's own start clock.
    """

    person: str
    date: datetime.date
    time: datetime.time


def read_clip_name(file_name: str) -> Optional[ClipName]:
    """Return what *file_name* says about its Clip, or None if it is no Clip.

    A name that merely contains a date is not enough: the whole name has to be
    the shape, the suffix included, and the date and clock have to be real
    calendar values. Anything else is None, so the caller reports it rather
    than filing it under a guessed day.
    """
    for pattern in _CLIP_NAME_PATTERNS:
        matched = pattern.match(file_name)
        if matched is None:
            continue
        reading = _reading_from(matched)
        if reading is not None:
            return reading
    return None


def is_clip_name(file_name: str) -> bool:
    """Return True when *file_name* reads as a Clip's name.

    A caller that only wants to tell Clips from other files asks this; a
    caller that needs the day asks :func:`read_clip_name` once instead of
    reading the name twice.
    """
    return read_clip_name(file_name) is not None


def file_name_of(path: str) -> str:
    """Return the last part of *path*: the name the file is known by.

    The name rule lives with the names, so a check that has to compare a day
    file's own name asks here instead of spelling its own split of a path.
    """
    return os.path.basename(path)


def _reading_from(matched: "re.Match[str]") -> Optional[ClipName]:
    """Build the record from one pattern match, or None if it is not a moment.

    A two-digit year expands to 20xx. A day or clock that does not exist on the
    calendar is rejected here, not by the caller.
    """
    year_text = matched.group("year")
    year = int(year_text)
    if len(year_text) == 2:
        year += TWO_DIGIT_YEAR_BASE

    try:
        day = datetime.date(
            year, int(matched.group("month")), int(matched.group("day"))
        )
        clock = datetime.time(
            int(matched.group("hour")),
            int(matched.group("minute")),
            int(matched.group("second")),
        )
    except ValueError:
        # The shape fits but the day or the clock does not exist, so the name
        # proves nothing about a real moment. Refusing is the whole policy.
        return None

    return ClipName(person=matched.group("person"), date=day, time=clock)
