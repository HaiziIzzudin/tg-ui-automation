"""Tests for the Clips a crash left behind after the day file was recorded.

The crash window between "the day file was recorded in the note" and "the
Originals went to the recycle bin" used to leave the Originals in the Person
Folder forever: every later run read the note's done mark and only reported that
the files were left where they were.

The run now finishes the job when — and only when — the files still in the folder
add up to the day file already at the top, by the same three comparisons as the
stray-day-file proof, asked in the other direction:

* the picture count is the day file's count;
* the length is those pictures' length;
* its sound ends with those pictures.

A second batch of Clips, or any other mismatch, cannot add up to the finished day
file, so it is left exactly where it is and named in the note, as today. The day
file itself is never written, moved, renamed or deleted, and nothing the proof
did not cover is ever recycled.

Every test drives the engine through the same fakes as the engine's own tests: a
scripted recording tool, a recycle bin that is a folder, a fixed drive, and a
clock that only moves when the code sleeps.
"""
import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from core import config
import daily_cleanup
from core.cleanup_engine import (
    EXIT_COMPLETE,
)

from test_cleanup_engine import (
    DAY_FOLDER_NAME,
    FakeClock,
    FakeRecordingTool,
    make_engine,
    note_lines,
    only_reads,
    summary_payloads,
    write_clip,
)
from test_empty_clips import write_empty_clip

# The note's own record kinds and the day file's name, spelled here so a wording
# test cannot pass by reading the implementation's own constant for the line it
# checks.
FIXED_LINE = "FIXED"
MERGED_LINE = "MERGED"
RECYCLED_LINE = "RECYCLED"
EMPTY_LINE = "EMPTY"
SKIPPED_LINE = "SKIPPED"

CLIP_NAME = "Alif_260105_231500.mp4"
DAY_FILE_NAME = "Alif_20260105_231500.mp4"
# A second Clip of the day: half the first one's length.
LATE_CLIP_NAME = "Alif_260105_232500.mp4"
# A Clip that arrived after the day was handed over: a second batch.
SECOND_BATCH_NAME = "Alif_260105_235900.mp4"


# ---------------------------------------------------------------------------
# Fakes and helpers
# ---------------------------------------------------------------------------

@pytest.fixture
def day_folder(tmp_path):
    folder = tmp_path / DAY_FOLDER_NAME
    folder.mkdir()
    return folder


@pytest.fixture
def tool():
    return FakeRecordingTool()


@pytest.fixture
def bin_folder(tmp_path):
    folder = tmp_path / "recycle-bin"
    folder.mkdir()
    return folder


@pytest.fixture
def clock():
    return FakeClock()


def put_recorded_day_file(
    day_folder,
    tool,
    *,
    name=DAY_FILE_NAME,
    frames=300,
    seconds=10.0,
    kind=FIXED_LINE,
    detail="single-clip, 10.0 seconds",
    teach=True,
):
    """Put a recorded day file at the top, and write its note line.

    It is a real file, because the proof opens it where it sits. ``teach`` asks
    the fake tool what the file holds; a file that was never taught cannot be
    read at all, which is how a half-written day file looks.
    """
    path = Path(day_folder) / name
    path.write_bytes(b"day file bytes")
    if teach:
        tool.media[str(path)] = (frames, seconds)
        tool.converted[str(path)] = frames
    (Path(day_folder) / "cleanup-day.txt").write_text(
        f"{kind:<10}{name}  {detail}\n", encoding="utf-8"
    )
    return path


def note_kinds(day_folder, kind):
    return [line for line in note_lines(day_folder) if line.startswith(kind)]


def bin_names(bin_folder):
    return sorted(path.name for path in Path(bin_folder).iterdir())


# ---------------------------------------------------------------------------
# The Originals the record left behind are finished off
# ---------------------------------------------------------------------------

class TestLeftoverOriginalsThatAddUpAreFinished:
    """The done mark plus a folder that adds up is the crash window, healed."""

    def test_one_leftover_clip_is_proved_against_the_day_file_and_recycled(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)
        day_file = put_recorded_day_file(day_folder, tool)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        # The day file is the same file with the same bytes: the proof only
        # reads it, and nothing ever rewrites, moves or renames it.
        assert day_file.read_bytes() == b"day file bytes"
        # The Clip went to the bin and the emptied folder followed it.
        assert not person.exists()
        assert bin_names(bin_folder) == ["Alif", CLIP_NAME]
        # Nothing was built for a day that already exists.
        assert tool.single_clip_commands() == []
        # The note keeps one done mark, and says what went to the bin.
        assert len(note_kinds(day_folder, FIXED_LINE)) == 1
        assert note_kinds(day_folder, RECYCLED_LINE) == [
            "RECYCLED  Alif/" + CLIP_NAME
        ]
        assert summary_payloads(day_folder)[-1].split()[1] == "people=1"
        assert "complete=yes" in summary_payloads(day_folder)[-1]
        # Nothing is reported as left behind, because nothing is.
        assert not any(
            CLIP_NAME in line
            for line in note_lines(day_folder)
            if line.startswith("SUMMARY") and "Left behind" in line
        )

    def test_several_leftover_clips_are_added_up_and_recycled(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)
        write_clip(person, LATE_CLIP_NAME, tool, frames=150, seconds=5.0)
        put_recorded_day_file(
            day_folder,
            tool,
            frames=450,
            seconds=15.0,
            kind=MERGED_LINE,
            detail="from 2 Clips, 15.0 seconds",
        )

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert not person.exists()
        assert bin_names(bin_folder) == ["Alif", CLIP_NAME, LATE_CLIP_NAME]
        assert len(note_kinds(day_folder, MERGED_LINE)) == 1
        assert len(note_kinds(day_folder, RECYCLED_LINE)) == 2

    def test_an_empty_leftover_clip_is_left_out_of_the_sum_and_recycled(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)
        stub = write_empty_clip(
            person, "Alif_260105_232000.mp4", tool, frames=399, seconds=13.3
        )
        put_recorded_day_file(day_folder, tool)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        # It contributes no picture, so the day file still adds up; its Original
        # goes with the day's other Originals and it is named once.
        assert not person.exists()
        assert bin_names(bin_folder) == ["Alif", CLIP_NAME, stub.name]
        assert len(note_kinds(day_folder, EMPTY_LINE)) == 1
        assert stub.name in note_kinds(day_folder, EMPTY_LINE)[0]

    def test_a_second_run_finds_nothing_left_to_do(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)
        put_recorded_day_file(day_folder, tool)
        first = make_engine(day_folder, tool, bin_folder, clock).run()
        commands_before = len(tool.commands)

        second = make_engine(day_folder, tool, bin_folder, clock).run()

        assert first.exit_code == EXIT_COMPLETE, first.reason
        assert second.exit_code == EXIT_COMPLETE, second.reason
        assert only_reads(tool.commands[commands_before:])
        assert len(note_kinds(day_folder, FIXED_LINE)) == 1


# ---------------------------------------------------------------------------
# A stale Clip the note already handled is sent to the bin again
# ---------------------------------------------------------------------------

class TestStaleHandledOriginalsAreHeldOnOldRecords:
    """An old handled-path record never authorizes removing a present file."""

    def test_a_restored_original_of_a_finished_day_is_kept_and_reported(
        self, tmp_path, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)
        first = make_engine(day_folder, tool, bin_folder, clock).run()
        assert first.exit_code == EXIT_COMPLETE, first.reason
        day_file = day_folder / DAY_FILE_NAME
        recorded = day_file.read_bytes()
        builds_before = len(tool.single_clip_commands())

        # The note already says this Original was handled, but the file is
        # physically back in the person's folder. That old path record is not
        # identity proof for the file present now.
        person.mkdir()
        source.write_bytes(b"clip bytes")
        second_bin = tmp_path / "recycle-bin-again"
        second_bin.mkdir()

        second = make_engine(
            day_folder, tool, second_bin, clock
        ).run()

        assert second.exit_code == EXIT_COMPLETE, second.reason
        assert source.read_bytes() == b"clip bytes"
        assert person.is_dir()
        assert bin_names(second_bin) == []
        assert day_file.read_bytes() == recorded
        assert len(tool.single_clip_commands()) == builds_before
        assert any(
            line.startswith("SKIPPED")
            and CLIP_NAME in line
            and "old record does not prove" in line
            for line in note_lines(day_folder)
        )
        assert not any(
            line.startswith("RECYCLED")
            and CLIP_NAME in line
            and "back in her folder" in line
            for line in note_lines(day_folder)
        )
        assert len(note_kinds(day_folder, FIXED_LINE)) == 1
        assert len(note_kinds(day_folder, "COMPLETE")) == 1

    def test_a_stale_original_does_not_stop_a_new_day_from_being_built(
        self, day_folder, tool, bin_folder, clock
    ):
        # The old Original was recorded as recycled, but it is back in her
        # folder beside a new Clip that still has to be handled. The new day is
        # built from the new Clip; the old unproved leftover stays beside it.
        person = day_folder / "Alif"
        person.mkdir()
        stale = person / "Alif_260105_225900.mp4"
        stale.write_bytes(b"old clip bytes")
        write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)
        (day_folder / "cleanup-day.txt").write_text(
            "RECYCLED  Alif/Alif_260105_225900.mp4\n", encoding="utf-8"
        )

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert stale.read_bytes() == b"old clip bytes"
        assert person.is_dir()
        assert bin_names(bin_folder) == [CLIP_NAME]
        final = day_folder / "Alif_20260105_231500.mp4"
        assert final.is_file()
        assert any(
            line.startswith("FIXED") and "Alif_20260105_231500.mp4" in line
            for line in note_lines(day_folder)
        )
        assert any(
            line.startswith("SKIPPED")
            and stale.name in line
            and "old record does not prove" in line
            for line in note_lines(day_folder)
        )
        assert not any(
            line.startswith("RECYCLED")
            and stale.name in line
            and "back in her folder" in line
            for line in note_lines(day_folder)
        )

    def test_report_only_leaves_a_stale_original_alone(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)
        first = make_engine(day_folder, tool, bin_folder, clock).run()
        assert first.exit_code == EXIT_COMPLETE, first.reason
        person.mkdir()
        source.write_bytes(b"clip bytes")

        second = make_engine(
            day_folder, tool, bin_folder, clock, leftover_originals="report-only"
        ).run()

        assert second.exit_code == EXIT_COMPLETE, second.reason
        assert source.read_bytes() == b"clip bytes"
        assert person.is_dir()

    def test_a_stale_original_on_an_old_record_is_named_and_kept(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, CLIP_NAME)
        put_recorded_day_file(day_folder, tool)
        with open(day_folder / "cleanup-day.txt", "a", encoding="utf-8") as note:
            note.write("RECYCLED  Alif/" + CLIP_NAME + "\n")

        result = make_engine(
            day_folder, tool, bin_folder, clock
        ).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert source.read_bytes() == b"clip bytes"
        assert person.is_dir()
        assert bin_names(bin_folder) == []
        assert any(
            line.startswith("SKIPPED")
            and CLIP_NAME in line
            and "old record does not prove" in line
            for line in note_lines(day_folder)
        )
        assert any(
            CLIP_NAME in line and "old record does not prove" in line
            for line in result.summary.left_behind
        )


# ---------------------------------------------------------------------------
# A second batch, or any other mismatch, is left exactly as found
# ---------------------------------------------------------------------------

class TestALeftoverThatDoesNotAddUpIsLeftAlone:
    """The day file at the top is the finished day; the Clips stay beside it."""

    def test_a_second_batch_of_clips_is_left_where_it_is_and_named(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)
        first = make_engine(day_folder, tool, bin_folder, clock).run()
        assert first.exit_code == EXIT_COMPLETE, first.reason
        day_file = day_folder / DAY_FILE_NAME
        recorded = day_file.read_bytes()
        # A second batch recorded after the day was handed over: its length
        # cannot be the day file's length.
        person.mkdir()
        second = write_clip(
            person, SECOND_BATCH_NAME, tool, frames=90, seconds=3.0
        )

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert second.read_bytes() == b"clip bytes"
        assert day_file.read_bytes() == recorded
        assert person.is_dir()
        # Nothing from the second batch was recycled, and the first day's own
        # recycling is untouched.
        assert bin_names(bin_folder) == ["Alif", CLIP_NAME]
        # Named exactly as before: left where it is, because the day file is at
        # the top of the day folder.
        sentence = note_kinds(day_folder, SKIPPED_LINE)[-1]
        assert "Alif/" + SECOND_BATCH_NAME in sentence
        assert "already at the top of the day folder" in sentence

    def test_a_length_that_is_not_the_pictures_length_is_a_failure(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)
        write_clip(person, LATE_CLIP_NAME, tool, frames=150, seconds=5.0)
        # The count is right, but the file is half a second longer than its
        # pictures: a merged day cannot be half a second off.
        day_file = put_recorded_day_file(
            day_folder,
            tool,
            frames=450,
            seconds=15.5,
            kind=MERGED_LINE,
            detail="from 2 Clips, 15.5 seconds",
        )

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert person.is_dir()
        assert day_file.read_bytes() == b"day file bytes"
        assert bin_names(bin_folder) == []
        assert len(note_kinds(day_folder, RECYCLED_LINE)) == 0

    def test_a_sound_that_ends_past_the_pictures_is_a_failure(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)
        day_file = put_recorded_day_file(day_folder, tool)
        # The day file's own sound runs half a second past its pictures.
        tool.sound_ends[str(day_file)] = 10.5

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert source.read_bytes() == b"clip bytes"
        assert day_file.read_bytes() == b"day file bytes"
        assert bin_names(bin_folder) == []
        assert len(note_kinds(day_folder, RECYCLED_LINE)) == 0
        assert note_kinds(day_folder, SKIPPED_LINE)

    def test_a_day_file_that_cannot_be_read_is_a_failure(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)
        # A half-written file no run finished: the tool knows nothing about it.
        day_file = put_recorded_day_file(day_folder, tool, teach=False)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert source.read_bytes() == b"clip bytes"
        assert day_file.read_bytes() == b"day file bytes"
        assert bin_names(bin_folder) == []
        assert len(note_kinds(day_folder, RECYCLED_LINE)) == 0

    def test_a_leftover_clip_that_cannot_be_read_is_a_failure(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        # Written but never taught to the fake tool: nothing can read it.
        source = write_clip(person, CLIP_NAME)
        day_file = put_recorded_day_file(day_folder, tool)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert source.read_bytes() == b"clip bytes"
        assert day_file.read_bytes() == b"day file bytes"
        assert bin_names(bin_folder) == []
        assert len(note_kinds(day_folder, RECYCLED_LINE)) == 0


# ---------------------------------------------------------------------------
# The other answer of the setting
# ---------------------------------------------------------------------------

class TestTheOtherAnswerReportsOnly:
    """`report-only` is today's behaviour: report, and touch nothing."""

    def test_a_folder_that_would_add_up_is_left_where_it_is(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)
        day_file = put_recorded_day_file(day_folder, tool)

        result = make_engine(
            day_folder, tool, bin_folder, clock, leftover_originals="report-only"
        ).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert source.read_bytes() == b"clip bytes"
        assert day_file.read_bytes() == b"day file bytes"
        assert person.is_dir()
        assert bin_names(bin_folder) == []
        assert len(note_kinds(day_folder, RECYCLED_LINE)) == 0
        assert note_kinds(day_folder, SKIPPED_LINE)
        # Nothing is read either: the switch restores the old run exactly.
        assert only_reads(tool.commands)


# ---------------------------------------------------------------------------
# The setting
# ---------------------------------------------------------------------------

class TestTheSetting:
    """`leftover-originals`: `finish` is live, the other answer is one word away."""

    def test_the_parser_accepts_both_answers_and_warns_on_anything_else(
        self, caplog
    ):
        assert config.parse_leftover_originals("finish") == "finish"
        assert config.parse_leftover_originals("REPORT-ONLY") == "report-only"
        assert config.parse_leftover_originals("  finish ") == "finish"

        with caplog.at_level(logging.WARNING):
            assert config.parse_leftover_originals("sometimes") == "finish"
        assert any(
            "CLEANUP_LEFTOVER_ORIGINALS" in line
            for line in caplog.text.splitlines()
        )

    def test_the_setting_reaches_the_engine_and_the_entry(
        self, monkeypatch, day_folder, tool, bin_folder, clock
    ):
        monkeypatch.setenv("CLEANUP_LEFTOVER_ORIGINALS", "report-only")
        assert config.Config().leftover_originals == "report-only"
        monkeypatch.delenv("CLEANUP_LEFTOVER_ORIGINALS")
        assert config.Config().leftover_originals == "finish"

        unknown = make_engine(
            day_folder, tool, bin_folder, clock, leftover_originals="sometimes"
        )
        assert unknown.leftover_originals == "finish"
