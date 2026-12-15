"""Tests for reading a Clip's file name.

Both year widths must work forever, because Clips written before Day Folders
exist stay readable. A name that fits no shape is no Clip at all, and the
reader says so rather than guessing a day from stray digits.
"""
import datetime
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from core.clip_names import ClipName, is_clip_name, read_clip_name


class TestBothYearWidths:
    """The four-digit year is today's shape; the two-digit one is the old shape."""

    def test_a_four_digit_year_reads_as_its_own_year(self):
        reading = read_clip_name("Alif_Naim_20240101_120000.mp4")

        assert reading.date == datetime.date(2024, 1, 1)
        assert reading.time == datetime.time(12, 0, 0)

    def test_a_two_digit_year_expands_to_twenty_hundreds(self):
        reading = read_clip_name("Alif_Naim_240101_120000.mp4")

        assert reading.date == datetime.date(2024, 1, 1)

    def test_a_two_digit_year_never_becomes_nineteen_hundreds(self):
        reading = read_clip_name("Someone_990101_120000.mp4")

        assert reading.date.year == 2099

    def test_a_four_digit_name_is_not_read_as_a_two_digit_one(self):
        # 2024 must never be filed under 1920 by taking only the last two
        # digits as the year.
        reading = read_clip_name("Someone_20240101_120000.mp4")

        assert reading.date.year == 2024


class TestThePersonPart:
    """The Clean Name leads the name, and may be absent."""

    def test_the_person_is_the_part_before_the_date(self):
        reading = read_clip_name("Alif_Naim_20240101_120000.mp4")

        assert reading.person == "Alif_Naim"

    def test_a_screen_clip_has_no_person(self):
        reading = read_clip_name("20240101_120000.mp4")

        assert reading.person == ""
        assert reading.date == datetime.date(2024, 1, 1)

    def test_a_name_with_underscores_and_spaces_keeps_them_in_the_person(self):
        reading = read_clip_name("Two Words_20240101_120000.mp4")

        assert reading.person == "Two Words"


class TestNotAClip:
    """Anything else is left alone, never guessed at."""

    def test_a_marker_file_is_no_clip(self):
        assert read_clip_name("marker.txt") is None

    def test_a_name_with_no_date_is_no_clip(self):
        assert read_clip_name("note.mp4") is None

    def test_a_date_without_a_clock_is_no_clip(self):
        assert read_clip_name("20240101.mp4") is None

    def test_a_trailing_word_is_no_clip(self):
        assert read_clip_name("20240101_120000-copy.mp4") is None

    def test_an_impossible_month_is_no_clip(self):
        assert read_clip_name("20241301_120000.mp4") is None

    def test_an_impossible_clock_is_no_clip(self):
        assert read_clip_name("20240101_250000.mp4") is None

    def test_an_empty_name_is_no_clip(self):
        assert read_clip_name("") is None

    def test_the_short_question_is_the_same_answer(self):
        assert is_clip_name("20240101_120000.mp4") is True
        assert is_clip_name("marker.txt") is False


class TestTheRecord:
    """The answer is one small value, not a tuple the caller must unpack."""

    def test_it_is_a_clip_name_with_three_facts(self):
        reading = read_clip_name("Alif_20240101_000000.mp4")

        assert isinstance(reading, ClipName)
        assert reading.person == "Alif"
        assert reading.date == datetime.date(2024, 1, 1)
        assert reading.time == datetime.time(0, 0, 0)
