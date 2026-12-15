"""Tests for the Day Folder rule.

The module is pure, so every test is strings in, strings out: no disk, no clock,
and no Schedule. A Recording Day arrives already decided by the caller, which is
the whole point of keeping this answer in one small place.
"""
import datetime
import sys
from pathlib import Path

# Add the parent directory to sys.path so we can import day_folders
sys.path.insert(0, str(Path(__file__).parent.parent))

from core import day_folders
from core.day_folders import (
    DAY_FOLDER_DATE_FORMAT,
    clip_folder_path,
    day_folder_name,
    day_folder_path,
    person_folder_path,
)

# 2024-01-01 is a Monday; the date part is all these tests care about.
_MONDAY = datetime.date(2024, 1, 1)


class TestDayFolderName:
    """`<prefix>-<YYYYMMDD>`, or just `<YYYYMMDD>` when there is no prefix."""

    def test_the_date_is_eight_digits(self):
        assert DAY_FOLDER_DATE_FORMAT == "%Y%m%d"

    def test_a_prefix_and_the_date_are_joined_by_one_dash(self):
        assert day_folder_name("Clips", _MONDAY) == "Clips-20240101"

    def test_the_year_is_four_digits(self):
        assert day_folder_name("Clips", datetime.date(2004, 12, 5)) == (
            "Clips-20041205"
        )

    def test_an_empty_prefix_gives_just_the_date(self):
        assert day_folder_name("", _MONDAY) == "20240101"

    def test_an_empty_prefix_has_no_leading_dash(self):
        name = day_folder_name("", _MONDAY)
        assert not name.startswith("-")
        assert name.count("-") == 0

    def test_a_whitespace_only_prefix_is_no_prefix(self):
        assert day_folder_name("   ", _MONDAY) == "20240101"

    def test_surrounding_spaces_on_a_prefix_are_not_part_of_the_name(self):
        assert day_folder_name("  Clips  ", _MONDAY) == "Clips-20240101"


class TestDayFolderPath:
    """The Day Folder inside the save folder."""

    def test_it_sits_directly_inside_the_save_folder(self):
        assert day_folder_path(r"D:\Recordings", "Clips", _MONDAY) == (
            r"D:\Recordings\Clips-20240101"
        )

    def test_an_empty_prefix_needs_no_dash(self):
        assert day_folder_path(r"D:\Recordings", "", _MONDAY) == (
            r"D:\Recordings\20240101"
        )


class TestPersonFolderPath:
    """A Person Folder sits directly inside the Day Folder."""

    def test_it_sits_one_level_below_the_day_folder(self):
        day_folder = r"D:\Recordings\Clips-20240101"
        assert person_folder_path(day_folder, "Alif_Naim") == (
            r"D:\Recordings\Clips-20240101\Alif_Naim"
        )

    def test_there_is_no_grouping_folder_between_them(self):
        day_folder = r"D:\Recordings\Clips-20240101"
        folder = person_folder_path(day_folder, "Alif_Naim")
        assert folder.count("\\") == day_folder.count("\\") + 1


class TestClipFolderPath:
    """Where one Clip is written."""

    def test_a_listed_persons_clip_goes_into_their_folder(self):
        assert clip_folder_path(r"D:\Recordings", "Clips", _MONDAY, "Alif_Naim") == (
            r"D:\Recordings\Clips-20240101\Alif_Naim"
        )

    def test_a_screen_clip_goes_to_the_day_folders_top_level(self):
        assert clip_folder_path(r"D:\Recordings", "Clips", _MONDAY) == (
            r"D:\Recordings\Clips-20240101"
        )

    def test_a_nameless_clip_goes_to_the_day_folders_top_level(self):
        assert clip_folder_path(r"D:\Recordings", "Clips", _MONDAY, "") == (
            r"D:\Recordings\Clips-20240101"
        )

    def test_an_empty_prefix_leaves_no_leading_dash_anywhere(self):
        folder = clip_folder_path(r"D:\Recordings", "", _MONDAY)
        assert folder == r"D:\Recordings\20240101"
        assert folder.rsplit("\\", 1)[-1] == "20240101"


class TestPurity:
    """This module never reads a clock, a Schedule, or the settings."""

    def test_it_does_not_import_the_programs_that_do(self):
        for name in ("config", "recorder", "schedule", "main", "datetime.datetime"):
            assert name not in day_folders.__dict__

    def test_it_never_creates_a_folder(self, tmp_path):
        # A call with a real path makes nothing: the recorder creates the
        # folder at the start, not this module.
        day_folder_path(str(tmp_path), "Clips", _MONDAY)
        person_folder_path(str(tmp_path / "Clips-20240101"), "Alif_Naim")
        assert list(tmp_path.iterdir()) == []
