"""Pure planning rules for legacy participant recording sorting."""

import datetime
from collections import Counter

from core.legacy_plan import (
    Appearance,
    Blocker,
    ClipCandidate,
    Exclusion,
    LegacyPlan,
    build_plan,
    format_span,
    group_appearances,
    parse_legacy_name,
)
from core.legacy_preview import render_summary, safe_display


def _at(year, month, day, hour=0, minute=0, second=0):
    return datetime.datetime(year, month, day, hour, minute, second)


def _candidate(name, start, username, relative=None, source_dir="C:\\Old"):
    relative = relative or name
    return ClipCandidate(
        source_path=f"{source_dir}\\{relative}",
        relative_path=relative,
        username=username,
        filename=name,
        start=start,
    )


def test_parse_legacy_name_preserves_unicode_underscores_and_spaces():
    reading = parse_legacy_name("Ana_Maria_🎥_日本 語_240601_235000.MP4")
    assert reading is not None
    assert reading.username == "Ana_Maria_🎥_日本 語"
    assert reading.start == _at(2024, 6, 1, 23, 50, 0)


def test_parse_legacy_name_reads_final_two_fields_from_the_right():
    reading = parse_legacy_name("foo_240101_120000.mp4")
    assert reading is not None
    assert reading.username == "foo"
    assert reading.start == _at(2024, 1, 1, 12, 0, 0)


def test_parse_legacy_name_accepts_real_leap_day():
    reading = parse_legacy_name("leap_240229_000000.mp4")
    assert reading is not None
    assert reading.start == _at(2024, 2, 29, 0, 0, 0)


def test_parse_legacy_name_rejects_invalid_calendar_and_clock():
    assert parse_legacy_name("foo_230229_120000.mp4") is None
    assert parse_legacy_name("foo_241301_120000.mp4") is None
    assert parse_legacy_name("foo_240101_250000.mp4") is None
    assert parse_legacy_name("foo_240101_126000.mp4") is None
    assert parse_legacy_name("foo_240101_120060.mp4") is None


def test_parse_legacy_name_accepts_four_digit_year_like_two_digit():
    legacy = parse_legacy_name("foo_240101_120000.mp4")
    modern = parse_legacy_name("foo_20240101_120000.mp4")
    assert modern is not None
    assert modern.username == "foo"
    assert modern.start == legacy.start == _at(2024, 1, 1, 12, 0, 0)

    unicode_modern = parse_legacy_name(
        "Ana_Maria_dYZ🎥_日本語 語_20240229_235959.MP4"
    )
    assert unicode_modern is not None
    assert unicode_modern.username == "Ana_Maria_dYZ🎥_日本語 語"
    assert unicode_modern.start == _at(2024, 2, 29, 23, 59, 59)


def test_parse_legacy_name_rejects_bad_four_digit_year_date_and_clock():
    assert parse_legacy_name("foo_19990101_120000.mp4") is None
    assert parse_legacy_name("foo_21000101_120000.mp4") is None
    assert parse_legacy_name("foo_20230229_120000.mp4") is None
    assert parse_legacy_name("foo_20241301_120000.mp4") is None
    assert parse_legacy_name("foo_20240101_250000.mp4") is None
    assert parse_legacy_name("foo_20240101_1200000.mp4") is None
    assert parse_legacy_name("20240101_120000.mp4") is None


def test_parse_legacy_name_rejects_screen_clips_and_malformed_names():
    assert parse_legacy_name("20240101_120000.mp4") is None
    assert parse_legacy_name("_240101_120000.mp4") is None
    assert parse_legacy_name("240101_120000.mp4") is None
    assert parse_legacy_name("foo_240101_120000.mkv") is None
    assert parse_legacy_name("foo_240101_12000.mp4") is None
    assert parse_legacy_name("foo_240101_120000_extra.mp4") is None
    assert parse_legacy_name("foo_٢٤٠١٠١_120000.mp4") is None


def test_group_appearances_treats_both_date_formats_as_one_person_timeline():
    old = _candidate("A_240601_235000.mp4", _at(2024, 6, 1, 23, 50, 0), "A")
    modern = _candidate(
        "A_20240602_005000.mp4", _at(2024, 6, 2, 0, 50, 0), "A"
    )
    clips, appearances = _appearances([modern, old])
    assert [clip.filename for clip in clips] == [
        "A_240601_235000.mp4",
        "A_20240602_005000.mp4",
    ]
    assert len(appearances) == 1
    assert appearances[0].assigned_date == datetime.date(2024, 6, 1)


def _appearances(candidates, gap=360):
    clips, appearances = group_appearances(candidates, "C:\\Out", gap)
    return clips, appearances


def test_gap_exactly_six_hours_stays_together_and_one_second_over_splits():
    first = _candidate("A_240101_235000.mp4", _at(2024, 1, 1, 23, 50, 0), "A")
    equal = _candidate("A_240102_055000.mp4", _at(2024, 1, 2, 5, 50, 0), "A")
    over = _candidate("A_240102_055001.mp4", _at(2024, 1, 2, 5, 50, 1), "A")
    _, same = _appearances([first, equal])
    assert len(same) == 1
    assert same[0].assigned_date == datetime.date(2024, 1, 1)
    _, split = _appearances([first, over])
    assert len(split) == 2
    assert [a.assigned_date for a in split] == [
        datetime.date(2024, 1, 1),
        datetime.date(2024, 1, 2),
    ]


def test_four_hour_cutoff_splits_six_hour_gap():
    first = _candidate("A_240101_235000.mp4", _at(2024, 1, 1, 23, 50, 0), "A")
    second = _candidate("A_240102_045000.mp4", _at(2024, 1, 2, 4, 50, 0), "A")
    _, six = _appearances([first, second], 360)
    assert len(six) == 1
    _, four = _appearances([first, second], 240)
    assert len(four) == 2


def test_people_are_grouped_independently_even_when_interleaved():
    candidates = [
        _candidate("A_240101_100000.mp4", _at(2024, 1, 1, 10), "A"),
        _candidate("B_240101_130000.mp4", _at(2024, 1, 1, 13), "B"),
        _candidate("A_240101_170500.mp4", _at(2024, 1, 1, 17, 0, 5), "A"),
        _candidate("B_240101_180000.mp4", _at(2024, 1, 1, 18), "B"),
    ]
    _, appearances = _appearances(candidates)
    by_user = {}
    for appearance in appearances:
        by_user.setdefault(appearance.username, []).append(appearance)
    assert len(by_user["A"]) == 2
    assert len(by_user["B"]) == 1


def test_short_gap_across_year_boundary_files_on_first_clips_date():
    candidates = [
        _candidate("A_231231_233000.mp4", _at(2023, 12, 31, 23, 30), "A"),
        _candidate("A_240101_003000.mp4", _at(2024, 1, 1, 0, 30), "A"),
    ]
    clips, appearances = _appearances(candidates)
    assert len(appearances) == 1
    assert appearances[0].assigned_date == datetime.date(2023, 12, 31)
    assert all(clip.planned_date == datetime.date(2023, 12, 31) for clip in clips)
    assert all("Recordings-20231231" in clip.destination_path for clip in clips)
    assert [clip.filename for clip in clips] == [
        "A_231231_233000.mp4",
        "A_240101_003000.mp4",
    ]


def test_long_gap_same_date_creates_separate_appearances_sharing_person_folder():
    candidates = [
        _candidate("A_240101_080000.mp4", _at(2024, 1, 1, 8), "A"),
        _candidate("A_240101_150000.mp4", _at(2024, 1, 1, 15), "A"),
    ]
    clips, appearances = _appearances(candidates)
    assert len(appearances) == 2
    assert {a.assigned_date for a in appearances} == {datetime.date(2024, 1, 1)}
    folders = {clip.destination_path.rsplit("\\", 1)[0] for clip in clips}
    assert folders == {"C:\\Out\\Recordings-20240101\\A"}


def test_chain_of_short_gaps_spans_three_dates_and_flags_24_hours():
    times = [
        _at(2024, 1, 1, 23),
        _at(2024, 1, 2, 4),
        _at(2024, 1, 2, 9),
        _at(2024, 1, 2, 14),
        _at(2024, 1, 2, 19),
        _at(2024, 1, 3, 0),
    ]
    candidates = [
        _candidate(f"A_{t:%y%m%d_%H%M%S}.mp4", t, "A") for t in times
    ]
    clips, appearances = _appearances(candidates)
    assert len(appearances) == 1
    appearance = appearances[0]
    assert len(clips) == 6
    assert appearance.assigned_date == datetime.date(2024, 1, 1)
    assert appearance.first_start == times[0]
    assert appearance.last_start == times[-1]
    assert appearance.span == datetime.timedelta(hours=25)
    assert appearance.spans_24_hours is True


def test_tie_on_start_time_uses_relative_path_order():
    same = _at(2024, 1, 1, 12)
    later = _at(2024, 1, 1, 13)
    candidates = [
        _candidate("A_240101_120000.mp4", same, "A", relative="A_x_240101_120000.mp4"),
        _candidate("A_240101_120000.mp4", same, "A", relative="A\\A_240101_120000.mp4"),
        _candidate("A_240101_130000.mp4", later, "A", relative="A_240101_130000.mp4"),
    ]
    clips, _ = _appearances(candidates)
    assert [c.relative_path for c in clips] == [
        "A\\A_240101_120000.mp4",
        "A_x_240101_120000.mp4",
        "A_240101_130000.mp4",
    ]


def test_plan_destination_uses_literal_recordings_prefix_and_original_filename():
    start = _at(2024, 3, 5, 1, 2, 3)
    candidates = [_candidate("Ana_🎥_240305_010203.MP4", start, "Ana_🎥")]
    plan = LegacyPlan(
        source_root="C:\\Old",
        output_root="C:\\Out",
        gap_minutes=360,
        clips=(),
        appearances=(),
        exclusions=(),
        blockers=(),
    )
    clips, appearances = group_appearances(candidates, plan.output_root, plan.gap_minutes)
    assert clips[0].destination_path == (
        "C:\\Out\\Recordings-20240305\\Ana_🎥\\Ana_🎥_240305_010203.MP4"
    )


def test_group_appearances_rejects_invalid_gap_override():
    for bad in (0, -1, "60", 1.5, True, 10**30):
        try:
            group_appearances([], "C:\\Out", bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"accepted bad cutoff {bad!r}")


def test_render_summary_shows_roots_cutoff_appearances_span_flag_exclusions_and_blockers():
    start = _at(2024, 1, 1, 23)
    end = _at(2024, 1, 3, 0)
    candidates = [
        _candidate("Ana_240101_230000.mp4", start, "Ana"),
        _candidate("Ana_240102_040000.mp4", _at(2024, 1, 2, 4), "Ana"),
        _candidate("Ana_240102_090000.mp4", _at(2024, 1, 2, 9), "Ana"),
        _candidate("Ana_240102_140000.mp4", _at(2024, 1, 2, 14), "Ana"),
        _candidate("Ana_240102_190000.mp4", _at(2024, 1, 2, 19), "Ana"),
        _candidate("Ana_240103_000000.mp4", end, "Ana"),
    ]
    clips, appearances = group_appearances(candidates, "C:\\Out", 360)
    plan = LegacyPlan(
        source_root="C:\\Old",
        output_root="C:\\Out",
        gap_minutes=360,
        clips=clips,
        appearances=appearances,
        exclusions=(
            Exclusion(path="C:\\Old\\bad.txt", reason="not a legacy Clip filename"),
            Exclusion(path="C:\\Old\\other.txt", reason="not a legacy Clip filename"),
            Exclusion(path="C:\\Old\\Ana\\Bob_240101_120000.mp4", reason="username does not match folder"),
        ),
        blockers=(
            Blocker(path="C:\\Out\\Recordings-20240101\\Ana\\Ana_240101_230000.mp4", reason="target already exists"),
            Blocker(path="C:\\Out\\Recordings-20240101\\eve\\eve_240101_120000.mp4", reason="Windows-equivalent username"),
        ),
    )
    text = render_summary(plan)
    assert "C:\\Old" in text
    assert "C:\\Out" in text
    assert "360 minutes" in text
    assert "6 hours" in text
    assert "Ana" in text
    assert "2024-01-01" in text
    assert "6" in text
    assert "2024-01-01 23:00:00" in text
    assert "2024-01-03 00:00:00" in text
    assert "25:00:00" in text
    assert "24 HOURS" in text.upper()
    assert "not a legacy Clip filename: 2" in text
    assert "username does not match folder: 1" in text
    assert "target already exists" in text
    assert "C:\\Out\\Recordings-20240101\\Ana\\Ana_240101_230000.mp4" in text
    assert "Windows-equivalent username" in text
    assert "C:\\Out\\Recordings-20240101\\eve\\eve_240101_120000.mp4" in text


def test_render_summary_keeps_unicode_and_escapes_control_characters():
    assert safe_display("Ana_🎥_日本") == "Ana_🎥_日本"
    assert "\x1b" not in safe_display("C:\\Old\\bad\x1bname")
    assert "\\x1b" in safe_display("C:\\Old\\bad\x1bname")


def test_build_plan_handles_no_work():
    plan = build_plan(
        source_root="C:\\Old",
        output_root="C:\\Old",
        gap_minutes=360,
        candidates=(),
        exclusions=(),
    )
    assert plan.clips == ()
    assert plan.appearances == ()
    assert plan.blockers == ()
    text = render_summary(plan)
    assert "No eligible legacy Clips" in text
