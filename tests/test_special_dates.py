"""Tests for Special Date keys in the shared Schedule.

Covers every submitted spelling and validation edge, date overrides, holiday
closures, midnight ownership, rollover across the year boundary, all Schedule
consumers, reload behaviour, the Processing Gate, and the Follow-schedule
cleanup trigger with date rules.
"""
import datetime
import logging
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import main
import record_streams
from core import gate_facts
from core.cleanup_gate import GATE_SCHEDULE, ProcessingGate
from core.cleanup_trigger import CleanupTrigger, last_end_of
from core.gate_facts import ScheduleFacts
from core.schedule import (
    ScheduleError,
    load_schedule,
    parse_schedule,
    recording_day,
)

CLEANUP_TIME = datetime.time(4, 0)
TARGET = datetime.date(2026, 11, 16)


def dt(
    year: int,
    month: int,
    day: int,
    hour: int = 0,
    minute: int = 0,
    second: int = 0,
) -> datetime.datetime:
    return datetime.datetime(year, month, day, hour, minute, second)


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def schedule_with_date_key(key: str, ranges=None) -> str:
    import json

    value = ["09:00-17:00"] if ranges is None else ranges
    return json.dumps({key: value})


# ---------------------------------------------------------------------------
# Parsing: accepted forms and rollover
# ---------------------------------------------------------------------------

YEARLESS_FORMS = [
    "16 nov",
    "16/11",
    "16-11",
    "N|nov 16",
    "16 Nov",
    "16 NOVEMBER",
    "  16   November  ",
    "n | Nov   16",
]

EXPLICIT_FORMS = [
    "16/11/2026",
    "16-11-2026",
    "16 November 2026",
    "16 nov 2026",
    "16 November, 2026",
    "16th November 2026",
    "16th Nov, 2026",
    "November 16 2026",
    "November 16th, 2026",
    "November 16th 2026",
    "NOVEMBER 16TH, 2026",
    "  november   16th,  2026 ",
]


class TestSpecialDateParsing:
    @pytest.mark.parametrize("key", YEARLESS_FORMS)
    def test_yearless_spellings_resolve_to_16_november_this_or_next_year(self, key):
        schedule = parse_schedule(schedule_with_date_key(key))

        assert schedule.is_allowed(dt(2026, 11, 16, 12, 0)) is True
        assert recording_day(schedule, dt(2026, 11, 16, 12, 0)) == TARGET
        # Same parsed file, next year: it recurs with no anchor.
        assert schedule.is_allowed(dt(2027, 11, 16, 12, 0)) is True
        assert recording_day(schedule, dt(2027, 11, 16, 12, 0)) == datetime.date(
            2027, 11, 16
        )
        assert schedule.is_allowed(dt(2027, 11, 15, 12, 0)) is False
        assert schedule.is_allowed(dt(2026, 11, 15, 12, 0)) is False
        assert schedule.is_allowed(dt(2026, 11, 17, 12, 0)) is False

    @pytest.mark.parametrize("key", EXPLICIT_FORMS)
    def test_explicit_spellings_stay_in_their_year(self, key):
        schedule = parse_schedule(schedule_with_date_key(key))

        assert schedule.is_allowed(dt(2026, 11, 16, 12, 0)) is True
        assert recording_day(schedule, dt(2026, 11, 16, 12, 0)) == TARGET
        # Explicit years never roll, even forward or into a past year.
        assert schedule.is_allowed(dt(2027, 11, 16, 12, 0)) is False
        assert schedule.is_allowed(dt(2025, 11, 16, 12, 0)) is False

    def test_day_first_numeric_11_12_is_11_december(self):
        schedule = parse_schedule('{"11/12": ["09:00-17:00"]}')

        assert schedule.is_allowed(dt(2026, 12, 11, 12, 0)) is True
        assert recording_day(schedule, dt(2026, 12, 11, 12, 0)) == datetime.date(
            2026, 12, 11
        )
        assert schedule.is_allowed(dt(2026, 11, 12, 12, 0)) is False

    def test_explicit_yearless_coexist_and_explicit_wins_that_year(self):
        schedule = parse_schedule(
            '{"16 nov": ["09:00-17:00"], '
            '"16/11/2026": ["10:00-12:00"]}'
        )

        assert schedule.is_allowed(dt(2026, 11, 16, 9, 0)) is False
        assert schedule.is_allowed(dt(2026, 11, 16, 11, 0)) is True
        assert schedule.is_allowed(dt(2026, 11, 16, 13, 0)) is False
        assert schedule.is_allowed(dt(2027, 11, 16, 11, 0)) is True
        assert schedule.is_allowed(dt(2027, 11, 16, 8, 59)) is False

    def test_explicit_past_date_stays_valid_for_its_year(self):
        schedule = parse_schedule('{"16/11/2025": ["09:00-10:00"]}')

        assert schedule.is_allowed(dt(2025, 11, 16, 9, 30)) is True
        assert schedule.is_allowed(dt(2026, 11, 16, 9, 30)) is False

    def test_explicit_leap_day_is_valid(self):
        schedule = parse_schedule('{"29/02/2028": ["09:00-10:00"]}')

        assert schedule.is_allowed(dt(2028, 2, 29, 9, 30)) is True
        assert schedule.is_allowed(dt(2027, 2, 28, 9, 30)) is False

    def test_date_only_file_and_empty_date_list_are_valid(self):
        open_schedule = parse_schedule('{"16 nov": ["09:00-17:00"]}')
        closed_schedule = parse_schedule('{"16 nov": []}')

        assert open_schedule.is_allowed(dt(2026, 11, 16, 12, 0)) is True
        assert closed_schedule.is_allowed(dt(2026, 11, 16, 12, 0)) is False
        assert closed_schedule.is_allowed(
            dt(2026, 11, 16, 12, 0)
        ) is False
        assert recording_day(closed_schedule, dt(2026, 11, 16, 12, 0)) == TARGET
        assert last_end_of(closed_schedule, TARGET) is None

    @pytest.mark.parametrize(
        "key",
        [
            "31/04",
            "29/02",
            "29/02/2027",
            "29 February",
            "32/01/2026",
            "00/01/2026",
            "13/13/2026",
            "0000/01/01",
            "2026/11/16",
            "16/11/26",
            "16.11",
            "16/11-2026",
            "16/11/2026/",
            "N",
            "N|dec 16",
            "N|16 nov",
            "mon|tue",
            "16 nov|16 dec",
            "16 foo",
            "16 sept",
            "16 nov 2026 extra",
            "16 nov, 17 nov",
            "16-17 nov",
            "16 nov-17 nov",
            "16thx nov",
            "1th nov",
            "2rd nov",
            "3th nov",
            "11st nov",
            "12nd nov",
            "13rd nov",
            "21th nov",
            "22th nov",
            "23th nov",
            "November 16st, 2026",
            "February 30",
            "April 31",
            "February 29",
            "",
        ],
    )
    def test_invalid_date_keys_are_rejected_and_named(self, key):
        with pytest.raises(ScheduleError) as error:
            parse_schedule(schedule_with_date_key(key))

        if key:
            assert key.strip() in str(error.value) or key in str(error.value)

    def test_repeated_raw_special_date_key_is_rejected(self):
        with pytest.raises(ScheduleError) as error:
            parse_schedule(
                '{"16 nov": ["09:00-10:00"], "16 nov": ["11:00-12:00"]}'
            )

        assert "16 nov" in str(error.value)

    def test_different_spellings_of_same_yearless_date_are_rejected(self):
        with pytest.raises(ScheduleError) as error:
            parse_schedule('{"16 nov": [], "16/11": ["09:00-10:00"]}')

        assert "16 nov" in str(error.value)
        assert "16/11" in str(error.value)

    def test_different_spellings_of_same_explicit_date_are_rejected(self):
        with pytest.raises(ScheduleError) as error:
            parse_schedule(
                '{"16/11/2026": [], "16 November 2026": ["09:00-10:00"]}'
            )

        assert "16/11/2026" in str(error.value)
        assert "16 November 2026" in str(error.value)

    def test_date_value_must_be_a_list(self):
        for value in ("null", "{}", '"09:00-10:00"', "5"):
            with pytest.raises(ScheduleError):
                parse_schedule('{"16 nov": ' + value + "}")

    def test_weekly_syntax_still_parses_and_invalid_forms_still_fail(self):
        weekly = parse_schedule(
            '{"mon-fri": ["08:00-17:00"], "sat-sun": ["10:00-12:00"], '
            '"all": ["22:00-02:00"]}'
        )
        assert weekly.is_allowed(dt(2026, 11, 16, 12, 0)) is True

        for text in (
            '{}',
            '{"mon": []}',
            '{"mon": null}',
            '{"16 nov": ["09:00-09:00"]}',
            '{"16 nov": ["09:00-10:00:00"]}',
        ):
            with pytest.raises(ScheduleError):
                parse_schedule(text)


# ---------------------------------------------------------------------------
# Effective ranges, overrides, closures, tails and ownership
# ---------------------------------------------------------------------------

class TestEffectiveRanges:
    def test_holiday_closure_suppresses_all_and_incoming_tail(self):
        schedule = parse_schedule(
            '{"all": ["08:00-18:00"], "sun": ["22:00-04:00"], "16 nov": []}'
        )
        monday = datetime.date(2026, 11, 16)

        for hour in (0, 3, 10, 12, 17):
            assert schedule.is_allowed(dt(2026, 11, 16, hour, 0)) is False
        assert schedule.is_allowed(dt(2026, 11, 15, 23, 59)) is True
        assert recording_day(schedule, dt(2026, 11, 15, 23, 59)) == datetime.date(
            2026, 11, 15
        )
        assert last_end_of(schedule, datetime.date(2026, 11, 15)) == dt(
            2026, 11, 16, 0, 0
        )
        assert schedule.ranges_starting_on(monday) == []

    def test_date_override_replaces_weekly_hours_on_exact_boundaries(self):
        schedule = parse_schedule(
            '{"all": ["08:00-18:00"], "sun": ["22:00-04:00"], '
            '"16 nov": ["13:00-15:00"]}'
        )

        for hour, minute in ((0, 30), (3, 0), (10, 0), (12, 59)):
            assert schedule.is_allowed(dt(2026, 11, 16, hour, minute)) is False
        assert schedule.is_allowed(dt(2026, 11, 16, 13, 0)) is True
        assert schedule.is_allowed(dt(2026, 11, 16, 14, 59, 59)) is True
        assert schedule.is_allowed(dt(2026, 11, 16, 15, 0)) is False
        assert recording_day(schedule, dt(2026, 11, 16, 13, 0)) == TARGET
        assert last_end_of(schedule, TARGET) == dt(2026, 11, 16, 15, 0)

    def test_override_outgoing_tail_continues_into_ordinary_next_date(self):
        schedule = parse_schedule('{"16 nov": ["22:00-02:00"]}')

        assert schedule.is_allowed(dt(2026, 11, 17, 0, 30)) is True
        assert recording_day(schedule, dt(2026, 11, 17, 0, 30)) == TARGET
        assert schedule.is_allowed(dt(2026, 11, 17, 2, 0)) is False
        assert last_end_of(schedule, TARGET) == dt(2026, 11, 17, 2, 0)

        # A fresh evaluator at the same moment gives the same answer.
        fresh = parse_schedule('{"16 nov": ["22:00-02:00"]}')
        assert fresh.is_allowed(dt(2026, 11, 17, 0, 30)) is True
        assert recording_day(fresh, dt(2026, 11, 17, 0, 30)) == TARGET

    def test_next_date_override_clips_incoming_tail_at_midnight(self):
        schedule = parse_schedule(
            '{"16 nov": ["22:00-02:00"], "17 nov": ["10:00-11:00"]}'
        )

        assert schedule.is_allowed(dt(2026, 11, 17, 0, 30)) is False
        assert schedule.ranges_starting_on(TARGET)[0][1] == dt(2026, 11, 17, 0, 0)
        assert last_end_of(schedule, TARGET) == dt(2026, 11, 17, 0, 0)
        assert recording_day(schedule, dt(2026, 11, 17, 0, 30)) == datetime.date(
            2026, 11, 17
        )
        assert schedule.is_allowed(dt(2026, 11, 17, 10, 0)) is True
        assert recording_day(schedule, dt(2026, 11, 17, 10, 0)) == datetime.date(
            2026, 11, 17
        )

    def test_earliest_actual_start_owns_recording_day_during_overlap(self):
        schedule = parse_schedule(
            '{"tue": ["01:00-05:00"], "16 nov": ["22:00-02:00"]}'
        )

        assert schedule.is_allowed(dt(2026, 11, 17, 1, 30)) is True
        assert recording_day(schedule, dt(2026, 11, 17, 1, 30)) == TARGET
        assert schedule.is_allowed(dt(2026, 11, 17, 2, 0)) is True
        assert recording_day(schedule, dt(2026, 11, 17, 2, 0)) == datetime.date(
            2026, 11, 17
        )
        assert schedule.is_allowed(dt(2026, 11, 17, 5, 0)) is False
        assert last_end_of(schedule, TARGET) == dt(2026, 11, 17, 2, 0)
        assert last_end_of(schedule, datetime.date(2026, 11, 17)) == dt(
            2026, 11, 17, 5, 0
        )

    def test_outside_every_range_recording_day_is_calendar_date(self):
        schedule = parse_schedule('{"16 nov": []}')

        assert recording_day(schedule, dt(2026, 11, 17, 0, 30)) == datetime.date(
            2026, 11, 17
        )

    def test_year_boundary_tail_resolves_without_a_clock_anchor(self):
        schedule = parse_schedule('{"31 dec": ["22:00-02:00"]}')

        # A freshly parsed file in January still sees yesterday's tail.
        fresh = parse_schedule('{"31 dec": ["22:00-02:00"]}')
        assert fresh.is_allowed(dt(2027, 1, 1, 1, 30)) is True
        assert recording_day(fresh, dt(2027, 1, 1, 1, 30)) == datetime.date(
            2026, 12, 31
        )
        assert fresh.is_allowed(dt(2027, 1, 1, 2, 0)) is False
        assert schedule.is_allowed(dt(2027, 1, 1, 1, 30)) is True

    def test_repeated_parse_and_reload_do_not_change_answers(self):
        text = '{"16 nov": ["22:00-02:00"]}'
        moment = dt(2026, 11, 17, 0, 30)
        first = parse_schedule(text)
        second = parse_schedule(text)
        for schedule in (first, first, second):
            assert schedule.is_allowed(moment) is True
            assert recording_day(schedule, moment) == TARGET


# ---------------------------------------------------------------------------
# Cleanup trigger with Special Dates
# ---------------------------------------------------------------------------

class TestCleanupTriggerSpecialDates:
    def test_midnight_closure_offers_sunday_once_never_closed_monday(self):
        schedule = parse_schedule(
            '{"all": ["08:00-18:00"], "sun": ["22:00-04:00"], "16 nov": []}'
        )
        trigger = CleanupTrigger()

        assert trigger.consider(
            dt(2026, 11, 15, 23, 59), schedule, "follow-schedule", CLEANUP_TIME
        ) is None
        assert trigger.consider(
            dt(2026, 11, 16, 0, 0), schedule, "follow-schedule", CLEANUP_TIME
        ) == datetime.date(2026, 11, 15)
        assert trigger.consider(
            dt(2026, 11, 16, 0, 1), schedule, "follow-schedule", CLEANUP_TIME
        ) is None
        assert trigger.consider(
            dt(2026, 11, 16, 12, 0), schedule, "follow-schedule", CLEANUP_TIME
        ) is None

    def test_override_open_date_can_offer_after_its_last_range(self):
        schedule = parse_schedule(
            '{"all": ["08:00-18:00"], "16 nov": ["13:00-15:00"]}'
        )
        trigger = CleanupTrigger()

        assert trigger.consider(
            dt(2026, 11, 16, 13, 0), schedule, "follow-schedule", CLEANUP_TIME
        ) is None
        assert trigger.consider(
            dt(2026, 11, 16, 15, 0), schedule, "follow-schedule", CLEANUP_TIME
        ) == TARGET

    def test_crossing_tail_offers_the_day_it_began(self):
        schedule = parse_schedule('{"16 nov": ["22:00-02:00"]}')
        trigger = CleanupTrigger()

        assert trigger.consider(
            dt(2026, 11, 17, 0, 30), schedule, "follow-schedule", CLEANUP_TIME
        ) is None
        assert trigger.consider(
            dt(2026, 11, 17, 2, 0), schedule, "follow-schedule", CLEANUP_TIME
        ) == TARGET

    def test_continuous_overlap_creates_no_offer_when_ownership_changes(self):
        schedule = parse_schedule(
            '{"tue": ["01:00-05:00"], "16 nov": ["22:00-02:00"]}'
        )
        trigger = CleanupTrigger()

        assert trigger.consider(
            dt(2026, 11, 17, 0, 30), schedule, "follow-schedule", CLEANUP_TIME
        ) is None
        assert trigger.consider(
            dt(2026, 11, 17, 1, 30), schedule, "follow-schedule", CLEANUP_TIME
        ) is None
        # Ownership moves to the 17th while still allowed: no Monday offer.
        assert trigger.consider(
            dt(2026, 11, 17, 2, 0), schedule, "follow-schedule", CLEANUP_TIME
        ) is None
        assert trigger.consider(
            dt(2026, 11, 17, 5, 0), schedule, "follow-schedule", CLEANUP_TIME
        ) == datetime.date(2026, 11, 17)
        assert trigger.consider(
            dt(2026, 11, 17, 5, 1), schedule, "follow-schedule", CLEANUP_TIME
        ) is None

    def test_midnight_clipped_tail_offers_prior_day_never_closed_day(self):
        schedule = parse_schedule(
            '{"15 nov": ["22:00-04:00"], "16 nov": []}'
        )
        trigger = CleanupTrigger()

        assert trigger.consider(
            dt(2026, 11, 15, 23, 59), schedule, "follow-schedule", CLEANUP_TIME
        ) is None
        assert trigger.consider(
            dt(2026, 11, 16, 0, 0), schedule, "follow-schedule", CLEANUP_TIME
        ) == datetime.date(2026, 11, 15)
        assert trigger.consider(
            dt(2026, 11, 16, 13, 0), schedule, "follow-schedule", CLEANUP_TIME
        ) is None

    def test_morning_gap_is_not_an_offer_but_final_end_is(self):
        schedule = parse_schedule(
            '{"16 nov": ["08:00-10:00", "18:00-20:00"]}'
        )
        trigger = CleanupTrigger()

        assert trigger.consider(
            dt(2026, 11, 16, 9, 59), schedule, "follow-schedule", CLEANUP_TIME
        ) is None
        assert trigger.consider(
            dt(2026, 11, 16, 10, 0), schedule, "follow-schedule", CLEANUP_TIME
        ) is None
        assert trigger.consider(
            dt(2026, 11, 16, 19, 59), schedule, "follow-schedule", CLEANUP_TIME
        ) is None
        assert trigger.consider(
            dt(2026, 11, 16, 20, 0), schedule, "follow-schedule", CLEANUP_TIME
        ) == TARGET
        assert trigger.consider(
            dt(2026, 11, 16, 20, 1), schedule, "follow-schedule", CLEANUP_TIME
        ) is None

    def test_sleeping_through_later_range_still_offers_after_final_end(self):
        schedule = parse_schedule(
            '{"16 nov": ["08:00-10:00", "18:00-20:00"]}'
        )
        trigger = CleanupTrigger()

        assert trigger.consider(
            dt(2026, 11, 16, 9, 59), schedule, "follow-schedule", CLEANUP_TIME
        ) is None
        assert trigger.consider(
            dt(2026, 11, 16, 20, 0), schedule, "follow-schedule", CLEANUP_TIME
        ) == TARGET

    def test_starting_outside_offers_nothing_for_special_date(self):
        schedule = parse_schedule('{"16 nov": ["08:00-17:00"]}')
        trigger = CleanupTrigger()

        assert trigger.consider(
            dt(2026, 11, 16, 20, 0), schedule, "follow-schedule", CLEANUP_TIME
        ) is None
        assert trigger.consider(
            dt(2026, 11, 16, 21, 0), schedule, "follow-schedule", CLEANUP_TIME
        ) is None

    def test_removing_all_effective_ranges_clears_without_an_offer(self):
        before = parse_schedule('{"16 nov": ["08:00-10:00"]}')
        after = parse_schedule('{"16 nov": []}')
        trigger = CleanupTrigger()

        assert trigger.consider(
            dt(2026, 11, 16, 9, 59), before, "follow-schedule", CLEANUP_TIME
        ) is None
        assert trigger.consider(
            dt(2026, 11, 16, 10, 0), after, "follow-schedule", CLEANUP_TIME
        ) is None
        assert trigger.consider(
            dt(2026, 11, 16, 10, 1), after, "follow-schedule", CLEANUP_TIME
        ) is None

    def test_reload_changes_later_end_but_keeps_observed_day(self):
        before = parse_schedule('{"16 nov": ["08:00-10:00"]}')
        after = parse_schedule('{"16 nov": ["08:00-12:00"]}')
        trigger = CleanupTrigger()

        assert trigger.consider(
            dt(2026, 11, 16, 9, 59), before, "follow-schedule", CLEANUP_TIME
        ) is None
        # The live edit moved the final end later; the outside cycle at 10
        # waits for the new final end and still names the observed 16th.
        assert trigger.consider(
            dt(2026, 11, 16, 10, 0), after, "follow-schedule", CLEANUP_TIME
        ) is None
        assert trigger.consider(
            dt(2026, 11, 16, 12, 0), after, "follow-schedule", CLEANUP_TIME
        ) == TARGET

    def test_long_living_and_no_schedule_keep_clock_rule_with_special_dates(self):
        schedule = parse_schedule('{"16 nov": ["08:00-10:00"]}')

        for mode, active_schedule in (
            ("long-living", schedule),
            ("follow-schedule", None),
        ):
            trigger = CleanupTrigger()
            assert trigger.consider(
                dt(2026, 11, 16, 3, 59),
                active_schedule,
                mode,
                CLEANUP_TIME,
            ) is None
            assert trigger.consider(
                dt(2026, 11, 16, 4, 0),
                active_schedule,
                mode,
                CLEANUP_TIME,
            ) == datetime.date(2026, 11, 15)


# ---------------------------------------------------------------------------
# Processing Gate
# ---------------------------------------------------------------------------

class TestScheduleProcessingGate:
    def test_schedule_facts_follow_closure_and_override_openings(self, tmp_path):
        path = tmp_path / "schedule.json"
        path.write_text(
            '{"all": ["08:00-18:00"], "sun": ["22:00-04:00"], "16 nov": []}',
            encoding="utf-8",
        )
        wall = {"moment": dt(2026, 11, 16, 12, 0)}
        facts = ScheduleFacts(str(path), now=lambda: wall["moment"])

        assert facts.inside_allowed_period() is False  # holiday closed
        wall["moment"] = dt(2026, 11, 15, 12, 0)
        assert facts.inside_allowed_period() is True  # ordinary Sunday
        wall["moment"] = dt(2026, 11, 16, 0, 0)
        assert facts.inside_allowed_period() is False  # truncated tail

        path.write_text(
            '{"all": ["08:00-18:00"], "sun": ["22:00-04:00"], '
            '"16 nov": ["13:00-15:00"]}',
            encoding="utf-8",
        )
        for hour, minute in ((3, 0), (10, 0), (12, 59)):
            wall["moment"] = dt(2026, 11, 16, hour, minute)
            assert facts.inside_allowed_period() is False
        wall["moment"] = dt(2026, 11, 16, 13, 0)
        assert facts.inside_allowed_period() is True
        wall["moment"] = dt(2026, 11, 16, 15, 0)
        assert facts.inside_allowed_period() is False

    def test_gate_opens_on_holiday_and_holds_inside_special_override(
        self, tmp_path
    ):
        path = tmp_path / "schedule.json"
        path.write_text('{"16 nov": []}', encoding="utf-8")

        # Holiday closure is outside every Allowed Period: light, gate opens.
        clock = FakeClock()
        facts = ScheduleFacts(str(path), now=lambda: dt(2026, 11, 16, 12, 0))
        gate = ProcessingGate(
            mode=GATE_SCHEDULE,
            settle_seconds=0,
            poll_seconds=30,
            schedule_facts=facts,
            clock=clock.monotonic,
            sleep=clock.sleep,
            stop_requested=lambda: clock.now >= 30,
        )
        assert gate.begin() is True

        # A special opening holds the gate just like a weekly period.
        path.write_text('{"16 nov": ["13:00-15:00"]}', encoding="utf-8")
        clock = FakeClock()
        facts = ScheduleFacts(str(path), now=lambda: dt(2026, 11, 16, 13, 30))
        gate = ProcessingGate(
            mode=GATE_SCHEDULE,
            settle_seconds=0,
            poll_seconds=30,
            schedule_facts=facts,
            clock=clock.monotonic,
            sleep=clock.sleep,
            stop_requested=lambda: clock.now >= 30,
        )
        assert gate.begin() is False

    def test_gate_reload_failure_keeps_last_good_date_rules_across_midnight(
        self, tmp_path
    ):
        path = tmp_path / "schedule.json"
        path.write_text('{"16 nov": ["22:00-02:00"]}', encoding="utf-8")
        wall = {"moment": dt(2026, 11, 17, 0, 30)}
        facts = ScheduleFacts(str(path), now=lambda: wall["moment"])

        assert facts.inside_allowed_period() is True
        path.write_text('{"16 nov": ["bad"]}', encoding="utf-8")
        assert facts.inside_allowed_period() is True
        path.write_text('{"16 nov": []}', encoding="utf-8")
        assert facts.inside_allowed_period() is False
        path.unlink()
        assert facts.inside_allowed_period() is True  # missing -> always inside


# ---------------------------------------------------------------------------
# Consumers: launch look-ahead, broadcast, OBS, screens, List Recorder
# ---------------------------------------------------------------------------

class TestScheduleConsumers:
    def test_launch_lookahead_uses_effective_special_date_ranges(self):
        schedule = parse_schedule('{"16 nov": ["22:00-02:00"]}')

        assert main.has_room_to_launch(
            schedule, dt(2026, 11, 17, 1, 59, 50)
        ) is True
        assert main.has_room_to_launch(
            schedule, dt(2026, 11, 17, 1, 59, 55)
        ) is False
        override = parse_schedule('{"16 nov": ["13:00-15:00"]}')
        assert main.has_room_to_launch(
            override, dt(2026, 11, 16, 14, 59, 50)
        ) is True
        assert main.has_room_to_launch(
            override, dt(2026, 11, 16, 14, 59, 55)
        ) is False

    def test_should_record_follows_closure_and_long_living_ignores_it(self):
        schedule = parse_schedule(
            '{"all": ["08:00-18:00"], "16 nov": []}'
        )
        cfg = MagicMock()
        cfg.broadcast_enabled = True

        with patch.object(main, "config", cfg):
            cfg.recording_mode = "follow-schedule"
            assert main._should_record(dt(2026, 11, 16, 12, 0), schedule) is False
            assert main._should_record(dt(2026, 11, 15, 12, 0), schedule) is True

            cfg.recording_mode = "long-living"
            assert main._should_record(dt(2026, 11, 16, 12, 0), schedule) is True

    def test_both_screen_modes_use_the_same_recording_day_rule(self):
        schedule = parse_schedule('{"16 nov": ["22:00-02:00"]}')
        settings = main._build_recorder_settings("D:/Clips", schedule)
        assert settings.recording_day_rule(dt(2026, 11, 17, 0, 30)) == TARGET

        cfg = MagicMock()
        cfg.broadcast_enabled = True
        cfg.recording_mode = "follow-schedule"
        with patch.object(main, "config", cfg):
            assert main._should_record(dt(2026, 11, 17, 0, 30), schedule) is True
        cfg.recording_mode = "long-living"
        with patch.object(main, "config", cfg):
            assert main._should_record(dt(2026, 11, 17, 0, 30), schedule) is True

    def test_window_gate_blocks_on_holiday_closure_and_runs_when_override_opens(self):
        schedule = parse_schedule(
            '{"all": ["08:00-18:00"], "16 nov": ["13:00-15:00"]}'
        )
        cfg = MagicMock()
        cfg.follow_schedule = False
        cfg.screen_fix_enabled = True
        cfg.scale_factor = 1.0
        cfg.telegram_path = r"D:\Apps\Telegram.exe"
        cfg.screen_resolution = (1920, 1080)
        cfg.screen_rotation = 0
        cfg.second_window_title = "TargetWindow"
        cfg.cleanup_time = CLEANUP_TIME
        cfg.recordings_dir = "Recordings"

        boundaries = dict(
            keep_list_recorder_alive=MagicMock(),
            update_recording=MagicMock(),
            hand_off_finished_day=MagicMock(),
            stop_broadcast=MagicMock(),
            is_telegram_running=MagicMock(return_value=True),
            kill_telegram=MagicMock(),
            check_telegram_program=MagicMock(return_value=True),
            ensure_correct_screen=MagicMock(),
            update_broadcast=MagicMock(),
        )
        with patch.object(main, "config", cfg), patch.multiple(
            "main", **boundaries
        ):
            main.run_monitor_cycle(
                schedule, moment=dt(2026, 11, 16, 12, 0)
            )
        boundaries["kill_telegram"].assert_called_once()
        boundaries["update_broadcast"].assert_not_called()

        boundaries = dict(
            keep_list_recorder_alive=MagicMock(),
            update_recording=MagicMock(),
            hand_off_finished_day=MagicMock(),
            stop_broadcast=MagicMock(),
            is_telegram_running=MagicMock(return_value=True),
            kill_telegram=MagicMock(),
            check_telegram_program=MagicMock(return_value=False),
            ensure_correct_screen=MagicMock(),
            update_broadcast=MagicMock(),
        )
        with patch.object(main, "config", cfg), patch.multiple(
            "main", **boundaries
        ):
            main.run_monitor_cycle(
                schedule, moment=dt(2026, 11, 16, 13, 0)
            )
        boundaries["kill_telegram"].assert_not_called()
        boundaries["update_broadcast"].assert_called_once()
        boundaries["ensure_correct_screen"].assert_called_once()

    def test_broadcast_update_wants_stream_only_inside_effective_period(self):
        schedule = parse_schedule(
            '{"all": ["08:00-18:00"], "16 nov": []}'
        )
        cfg = MagicMock()
        cfg.broadcast_enabled = True
        fake = MagicMock()
        with patch.object(main, "config", cfg), patch.object(
            main, "get_broadcaster", return_value=fake
        ):
            main.update_broadcast(dt(2026, 11, 16, 12, 0), schedule)
            main.update_broadcast(dt(2026, 11, 15, 12, 0), schedule)
        assert fake.update.call_args_list[0].args[1] is False
        assert fake.update.call_args_list[1].args[1] is True

    def test_obs_check_reports_holiday_closure_as_outside(self, caplog):
        schedule = parse_schedule('{"16 nov": []}')
        cfg = MagicMock()
        cfg.broadcast_enabled = True
        fake_datetime = MagicMock()
        fake_datetime.datetime.now.return_value = dt(2026, 11, 16, 12, 0)

        with patch.object(main, "config", cfg), patch.object(
            main, "_build_broadcast_settings", return_value=MagicMock()
        ), patch.object(
            main, "check_report", return_value=([], True)
        ), patch.object(
            main, "datetime", fake_datetime
        ), caplog.at_level(logging.INFO, logger="main"):
            assert main.print_obs_check(schedule) == 0

        assert "Would be live now: no (the clock is outside every allowed period)." in (
            caplog.text
        )

    def test_list_recorder_uses_special_date_only_for_day_naming(
        self, tmp_path, monkeypatch
    ):
        path = tmp_path / "schedule.json"
        path.write_text('{"16 nov": ["22:00-02:00"]}', encoding="utf-8")
        monkeypatch.setattr(
            record_streams, "DEFAULT_SCHEDULE_PATH", str(path)
        )

        loaded = record_streams.load_day_schedule()
        rule = lambda moment: recording_day(loaded, moment)
        moment = dt(2026, 11, 17, 0, 30)
        assert loaded.is_allowed(moment) is True
        assert rule(moment) == TARGET

        # A holiday closure changes naming only; the List Recorder still has
        # no Schedule admission gate around the farm.
        path.write_text('{"16 nov": []}', encoding="utf-8")
        closed = record_streams.load_day_schedule(loaded)
        assert closed.is_allowed(moment) is False
        assert recording_day(closed, moment) == datetime.date(2026, 11, 17)
        assert not hasattr(record_streams.ListRecorderFarm, "is_allowed")


# ---------------------------------------------------------------------------
# Reload and startup failure handling
# ---------------------------------------------------------------------------

class TestReloadAndStartup:
    def test_startup_accepts_special_date_and_refuses_invalid_date(self, tmp_path):
        path = tmp_path / "schedule.json"
        path.write_text('{"16 nov": []}', encoding="utf-8")
        loaded = main.validate_schedule_at_startup(str(path))
        assert loaded is not None
        assert loaded.is_allowed(dt(2026, 11, 16, 12, 0)) is False

        path.write_text('{"29 Feb": ["09:00-10:00"]}', encoding="utf-8")
        with pytest.raises(SystemExit) as stopped:
            main.validate_schedule_at_startup(str(path))
        assert stopped.value.code == 1

        path.unlink()
        assert main.validate_schedule_at_startup(str(path)) is None

    def test_live_reload_keeps_last_good_date_rules_across_midnight(self, tmp_path):
        path = tmp_path / "schedule.json"
        path.write_text('{"16 nov": ["22:00-02:00"]}', encoding="utf-8")
        previous = main.load_live_schedule(None, path)
        assert previous is not None

        # Malformed live edit keeps the old date rules, including across
        # midnight, so the tail still belongs to the 16th.
        path.write_text('{"16 nov": ["23:00-01:00"]}', encoding="utf-8")
        path.write_text("{broken", encoding="utf-8")
        kept = main.load_live_schedule(previous, path)
        assert kept is previous
        assert kept.is_allowed(dt(2026, 11, 17, 0, 30)) is True
        assert recording_day(kept, dt(2026, 11, 17, 0, 30)) == TARGET

        # A corrected file applies, and removal restores no-file behaviour.
        path.write_text('{"16 nov": []}', encoding="utf-8")
        corrected = main.load_live_schedule(previous, path)
        assert corrected is not None
        assert corrected.is_allowed(dt(2026, 11, 17, 0, 30)) is False
        path.unlink()
        assert main.load_live_schedule(corrected, path) is None

    def test_list_recorder_schedule_reload_keeps_and_drops_last_good(
        self, tmp_path, monkeypatch
    ):
        path = tmp_path / "schedule.json"
        monkeypatch.setattr(
            record_streams, "DEFAULT_SCHEDULE_PATH", str(path)
        )
        path.write_text('{"16 nov": ["22:00-02:00"]}', encoding="utf-8")
        previous = record_streams.load_day_schedule(None)
        assert previous is not None

        path.write_text('{"16 nov": ["bad"]}', encoding="utf-8")
        kept = record_streams.load_day_schedule(previous)
        assert kept is previous
        assert recording_day(kept, dt(2026, 11, 17, 0, 30)) == TARGET

        path.write_text('{"16 nov": []}', encoding="utf-8")
        corrected = record_streams.load_day_schedule(kept)
        assert corrected is not None
        assert corrected.is_allowed(dt(2026, 11, 17, 0, 30)) is False

        path.unlink()
        assert record_streams.load_day_schedule(corrected) is None
        # With no last-good Schedule, the calendar date still names the day.
        assert recording_day(None, dt(2026, 11, 17, 0, 30)) == datetime.date(
            2026, 11, 17
        )

    def test_gate_reload_validation_keeps_last_good_then_applies_correction(
        self, tmp_path
    ):
        path = tmp_path / "schedule.json"
        wall = {"moment": dt(2026, 11, 16, 12, 0)}
        facts = gate_facts.ScheduleFacts(str(path), now=lambda: wall["moment"])

        path.write_text('{"16 nov": ["08:00-17:00"]}', encoding="utf-8")
        assert facts.inside_allowed_period() is True
        path.write_text('{"16 nov": ["29 feb"]}', encoding="utf-8")
        assert facts.inside_allowed_period() is True  # last good kept
        path.write_text('{"16 nov": []}', encoding="utf-8")
        assert facts.inside_allowed_period() is False  # corrected applies
