"""Tests for the Schedule answering which Recording Day a moment belongs to.

The Schedule checker knows two things: whether running is allowed now, and
which day the Time Range containing a moment began on. The second answer is
the Recording Day used for Day Folders and for the Daily Cleanup.

Every test supplies the moment itself, so no clock, folder, or file outside a
temporary directory is touched.
"""
import datetime
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from core.schedule import load_schedule, parse_schedule, recording_day


# 2024-01-01 is a Monday.
_MONDAY = datetime.datetime(2024, 1, 1)


def at(
    day: datetime.date, hour: int, minute: int = 0, second: int = 0
) -> datetime.datetime:
    """A fixed moment on *day* at the given local clock time."""
    return datetime.datetime(
        day.year, day.month, day.day, hour, minute, second
    )


def test_a_moment_inside_a_plain_range_belongs_to_its_own_day():
    schedule = parse_schedule('{"mon": ["09:00-17:00"]}')

    assert recording_day(schedule, at(_MONDAY.date(), 12, 0)) == _MONDAY.date()


def test_a_clip_after_midnight_belongs_to_yesterday():
    crossing = parse_schedule('{"mon": ["22:00-06:00"]}')
    tuesday = _MONDAY.date() + datetime.timedelta(days=1)

    # 23:40 Monday is inside the range that began Monday.
    assert recording_day(crossing, at(_MONDAY.date(), 23, 40)) == _MONDAY.date()
    # 01:30 Tuesday is inside the same range, which began Monday.
    assert recording_day(crossing, at(tuesday, 1, 30)) == _MONDAY.date()


def test_several_ranges_on_one_day_each_map_to_the_day_they_began():
    # Two ranges on Saturday, 10:00-12:30 and 13:30-18:00.
    schedule = parse_schedule('{"sat": ["10:00-12:30", "13:30-18:00"]}')
    saturday = _MONDAY.date() + datetime.timedelta(days=5)

    assert recording_day(schedule, at(saturday, 11, 0)) == saturday
    assert recording_day(schedule, at(saturday, 15, 0)) == saturday


def test_a_gap_between_ranges_creates_no_day_of_its_own():
    schedule = parse_schedule('{"sat": ["10:00-12:30", "13:30-18:00"]}')
    saturday = _MONDAY.date() + datetime.timedelta(days=5)

    # 13:00 falls in the gap, so the plain calendar date answers.
    assert recording_day(schedule, at(saturday, 13, 0)) == saturday


def test_overlapping_entries_take_the_earliest_containing_range_start():
    # Monday night's range runs into Tuesday; Tuesday has its own range too.
    schedule = parse_schedule(
        '{"mon": ["23:00-07:00"], "tue": ["05:00-09:00"]}'
    )
    tuesday = _MONDAY.date() + datetime.timedelta(days=1)

    # 05:30 Tuesday is inside both ranges; Monday's began earlier, so it wins.
    assert recording_day(schedule, at(tuesday, 5, 30)) == _MONDAY.date()


def test_a_moment_outside_every_range_takes_its_plain_calendar_date():
    schedule = parse_schedule('{"mon": ["09:00-17:00"]}')

    # 20:00 Monday is outside the only range: the midnight rule answers.
    assert recording_day(schedule, at(_MONDAY.date(), 20, 0)) == _MONDAY.date()

    # 12:00 Tuesday matches no day key at all.
    tuesday = _MONDAY.date() + datetime.timedelta(days=1)
    assert recording_day(schedule, at(tuesday, 12, 0)) == tuesday


def test_with_no_schedule_file_every_moment_takes_its_plain_calendar_date(tmp_path):
    absent = tmp_path / "schedule.json"

    assert load_schedule(absent) is None
    moment = at(_MONDAY.date(), 1, 30)

    assert recording_day(None, moment) == _MONDAY.date()


def test_the_allowed_question_keeps_answering_as_before():
    crossing = parse_schedule('{"mon": ["22:00-06:00"]}')
    tuesday = _MONDAY.date() + datetime.timedelta(days=1)

    assert crossing.is_allowed(at(_MONDAY.date(), 23, 40)) is True
    assert crossing.is_allowed(at(tuesday, 1, 30)) is True
    assert crossing.is_allowed(at(tuesday, 7, 0)) is False
