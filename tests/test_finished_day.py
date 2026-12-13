"""Tests for what counts as a finished day at the top of a Day Folder.

A finished day is the day file at the top of its Day Folder: a file directly
inside that folder, in the one Clip shape the program already reads, named by the
day note's own record for it, with the file's name at the top and no folder in
front of it. Four kinds of thing can sit at the top, and each is counted exactly
once:

* the day note and this program's own scratch Ã¢â‚¬â€ bookkeeping, counted as nothing;
* a Clip-shaped name with no person part Ã¢â‚¬â€ a screen Clip, counted as one;
* a Clip-shaped name with a person part the note names Ã¢â‚¬â€ one person, finished;
* a Clip-shaped name with a person part the note does not name Ã¢â‚¬â€ one person, not
  finished, and it blocks a second day file for that person.

None of the four is ever touched. The graphs are the same fakes the engine's own
tests use: a scripted recording tool, a recycle bin that is a folder, a fixed
drive, and a clock that moves only when the code sleeps.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from cleanup_engine import (
    DAY_NOTE_NAME,
    EXIT_COMPLETE,
    EXIT_STOPPED,
)

from test_cleanup_engine import (
    DAY_FOLDER_NAME,
    REBUILD_WRITES_NOTHING,
    FakeClock,
    FakeRecordingTool,
    make_engine,
    note_lines,
    only_reads,
    summary_block,
    write_clip,
)

# The note's own record kinds, spelled here so a wording test cannot pass by
# reading the implementation's own constant for the line it is checking.
FIXED_LINE = "FIXED"
MERGED_LINE = "MERGED"

# One person's Clip, and the day file its name produces at the top.
CLIP_NAME = "Alif_260105_231500.mp4"
DAY_FILE_NAME = "Alif_20260105_231500.mp4"
# Another person and another day file, used wherever two persons are needed.
OTHER_CLIP_NAME = "Bilal_260105_233000.mp4"
OTHER_DAY_FILE_NAME = "Bilal_20260105_233000.mp4"
# A nameless Clip at the top: a screen Clip, never a day file.
SCREEN_CLIP_NAME = "20260105_230000.mp4"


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


def write_note(day_folder, *lines):
    """Write the day note *lines*, which are records already spelled out."""
    path = day_folder / DAY_NOTE_NAME
    path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
    return path


def recorded_day_file(name, detail="single-clip, 10.0 seconds"):
    """Return the note line a finished day file leaves behind."""
    return f"{FIXED_LINE}     {name}  {detail}"


def damage(tool, path, *, readable, declared, pieces, damaged_pieces=()):
    """Script one damaged Clip: its readable stretch, its declared length, its cut."""
    path = str(path)
    tool.damaged_clips.add(path)
    tool.prefixes[path] = readable
    tool.declared[path] = declared
    tool.cut_plan[path] = list(pieces)
    tool.cut_damage[path] = set(damaged_pieces)
    return path


def lines_starting(day_folder, prefix):
    """Return every summary sentence of the block that starts with *prefix*."""
    return [
        line for line in summary_block(day_folder) if line.startswith(prefix)
    ]


def only_line(day_folder, prefix):
    """Return the one summary sentence starting with *prefix*."""
    found = lines_starting(day_folder, prefix)
    assert len(found) == 1, found
    return found[0]


# ---------------------------------------------------------------------------
# The four kinds of top-level file
# ---------------------------------------------------------------------------

class TestTheFourKindsOfTopLevelFile:
    """Each kind at the top is told apart mechanically and counted once."""

    def test_the_four_kinds_are_counted_apart_and_none_is_touched(
        self, day_folder, tool, bin_folder, clock
    ):
        # One of each kind in one folder: the note, a screen Clip, a recorded day
        # file, and a person-part file the note does not name.
        screen_clip = write_clip(day_folder, SCREEN_CLIP_NAME, tool)
        promoted = write_clip(
            day_folder, DAY_FILE_NAME, tool, content=b"already fixed"
        )
        unrecorded = write_clip(
            day_folder, "Bilal_20260105_101500.mp4", tool, content=b"not ours"
        )
        write_note(day_folder, recorded_day_file(DAY_FILE_NAME))

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        # Nothing was built, and every top-level file is exactly as it was.
        assert only_reads(tool.commands)
        assert screen_clip.read_bytes() == b"clip bytes"
        assert promoted.read_bytes() == b"already fixed"
        assert unrecorded.read_bytes() == b"not ours"
        # The recorded day file is one finished person; the unrecorded one is one
        # person this run never gave a verdict on, so they are not called stopped:
        # the line counts the finished and leaves the rest uncounted, and the file
        # itself is named as left where it is.
        assert only_line(day_folder, "People:") == "People:         2 (1 finished)"
        # Only the nameless Clip is a screen Clip, so a promoted day file is
        # never reported as one.
        assert only_line(day_folder, "screen Clips left untouched:") == (
            "screen Clips left untouched: 1"
        )

    def test_the_note_and_our_own_scratch_are_counted_as_nothing(
        self, day_folder, tool, bin_folder, clock
    ):
        write_clip(day_folder, SCREEN_CLIP_NAME, tool)
        write_clip(day_folder, DAY_FILE_NAME, tool, content=b"already fixed")
        write_note(day_folder, recorded_day_file(DAY_FILE_NAME))
        (day_folder / (".daycleanup-tmp-" + DAY_FILE_NAME)).write_bytes(b"scratch")

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        # One person (the recorded day file) and one screen Clip, nothing else.
        assert "1 (all finished)" in only_line(day_folder, "People:")
        assert only_line(day_folder, "screen Clips left untouched:") == (
            "screen Clips left untouched: 1"
        )


# ---------------------------------------------------------------------------
# The two facts: place and name, and the note's record
# ---------------------------------------------------------------------------

class TestTheFinishedDayIsPlaceAndRecord:
    """A file that merely looks like a day file is not one until the note says so."""

    def test_a_record_with_a_folder_in_front_is_not_a_finished_day(
        self, day_folder, tool, bin_folder, clock
    ):
        # The note names the file inside the Person Folder, not at the top, so
        # the top-level file of that name is a file this run did not write. It is
        # proved like any other unrecorded file; this one cannot be read, so it is
        # left exactly where it is and the day stays unfinished.
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, CLIP_NAME, tool)
        # Written but never taught to the fake tool: nothing can read it.
        intruder = write_clip(day_folder, DAY_FILE_NAME)
        write_note(day_folder, recorded_day_file("Alif/" + DAY_FILE_NAME))

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        assert tool.single_clip_commands() == []
        assert source.read_bytes() == b"clip bytes"
        assert intruder.read_bytes() == b"clip bytes"
        assert DAY_FILE_NAME in result.summary.unfinished[0]

    def test_a_record_whose_name_carries_no_person_is_not_a_finished_day(
        self, day_folder, tool, bin_folder, clock
    ):
        # A nameless name is a screen Clip even when a note line mentions it.
        write_clip(day_folder, SCREEN_CLIP_NAME, tool)
        write_note(day_folder, recorded_day_file(SCREEN_CLIP_NAME))

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE
        assert only_line(day_folder, "People:") == "People:         0 (all finished)"
        assert only_line(day_folder, "screen Clips left untouched:") == (
            "screen Clips left untouched: 1"
        )

    def test_a_record_for_a_file_that_is_not_at_the_top_is_not_a_finished_day(
        self, day_folder, tool, bin_folder, clock
    ):
        # The other half of the definition is place: a note line alone, with no
        # file at the top carrying that name, finishes nobody's day.
        write_note(day_folder, recorded_day_file(DAY_FILE_NAME))

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE
        assert only_line(day_folder, "People:") == "People:         0 (all finished)"
        assert only_line(day_folder, "screen Clips left untouched:") == (
            "screen Clips left untouched: 0"
        )


# ---------------------------------------------------------------------------
# The block an unrecorded person-part file sets
# ---------------------------------------------------------------------------

class TestTheBlockAnUnrecordedFileSets:
    """A second day file is never built beside a file the note does not name."""

    def test_a_file_the_note_does_not_name_blocks_a_second_day_file(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, CLIP_NAME, tool)
        # A different clock from the name this day would take, so the block is
        # about the person, not about one exact name.
        intruder = write_clip(
            day_folder, "Alif_20260105_101500.mp4", tool, content=b"not ours"
        )
        write_note(day_folder)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        assert only_reads(tool.commands)
        assert source.read_bytes() == b"clip bytes"
        assert intruder.read_bytes() == b"not ours"
        assert not (day_folder / DAY_FILE_NAME).exists()
        assert "Alif_20260105_101500.mp4" in result.summary.unfinished[0]

    def test_moving_the_blocking_file_away_lifts_the_block(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, CLIP_NAME, tool)
        intruder = write_clip(
            day_folder, "Alif_20260105_101500.mp4", tool, content=b"not ours"
        )
        write_note(day_folder)
        first = make_engine(day_folder, tool, bin_folder, clock).run()
        assert first.exit_code == EXIT_STOPPED

        intruder.unlink()
        second = make_engine(day_folder, tool, bin_folder, clock).run()

        assert second.exit_code == EXIT_COMPLETE, second.reason
        assert (day_folder / DAY_FILE_NAME).read_bytes() == b"fixed copy"


# ---------------------------------------------------------------------------
# The People: count, and a healed day
# ---------------------------------------------------------------------------

class TestThePeopleCount:
    """The People: line counts folders present plus the day files at the top."""

    def test_a_day_cleaned_twice_still_reports_every_person(
        self, day_folder, tool, bin_folder, clock
    ):
        first = day_folder / "Alif"
        first.mkdir()
        write_clip(first, CLIP_NAME, tool)
        second = day_folder / "Bilal"
        second.mkdir()
        write_clip(second, OTHER_CLIP_NAME, tool)

        once = make_engine(day_folder, tool, bin_folder, clock).run()
        assert once.exit_code == EXIT_COMPLETE, once.reason
        # Every finished day lost its folder, so the second run sees no folder at
        # all: the day files at the top are what still speaks for the people.
        assert not first.exists() and not second.exists()

        twice = make_engine(day_folder, tool, bin_folder, clock).run()

        assert twice.exit_code == EXIT_COMPLETE, twice.reason
        assert "2 (all finished)" in only_line(day_folder, "People:")
        assert "people=2" in twice.summary.payload()
        # A finished day file is never reported as a screen Clip.
        assert only_line(day_folder, "screen Clips left untouched:") == (
            "screen Clips left untouched: 0"
        )

    def test_a_person_with_a_folder_and_a_day_file_is_counted_once(
        self, day_folder, tool, bin_folder, clock
    ):
        import os
        import shutil

        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, CLIP_NAME, tool)

        def refuse_the_clip(path):
            if not os.path.isdir(path):
                raise OSError("the file is held open by another program")
            shutil.move(path, os.path.join(str(bin_folder), os.path.basename(path)))

        once = make_engine(
            day_folder, tool, bin_folder, clock, recycle=refuse_the_clip
        ).run()
        assert once.exit_code == EXIT_COMPLETE, once.reason
        # The day file is at the top and the folder still holds its Original.
        assert (day_folder / DAY_FILE_NAME).is_file()
        assert (person / CLIP_NAME).is_file()

        twice = make_engine(
            day_folder, tool, bin_folder, clock, leftover_originals="report-only"
        ).run()

        assert twice.exit_code == EXIT_COMPLETE, twice.reason
        # `report-only` keeps the folder and its Original exactly where they are,
        # so the folder plus the day file is still one person, counted once.
        assert "1 (all finished)" in only_line(day_folder, "People:")
        assert (person / CLIP_NAME).read_bytes() == b"clip bytes"

    def test_a_healed_day_is_a_finished_day_and_lists_no_day_file_left_behind(
        self, day_folder, tool, bin_folder, clock
    ):
        # Half a day survived: the plainest healed day that can pass.
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, CLIP_NAME, tool, frames=4320, seconds=144.0)
        damage(
            tool,
            source,
            readable=72.0,
            declared=144.0,
            pieces=[(2160, 72.0)],
        )

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        # Promotion never asks whether the ladder ran: the same name, the same
        # road, and the folder followed its Originals to the bin.
        assert (day_folder / DAY_FILE_NAME).read_bytes().startswith(b"fixed copy")
        assert not person.exists()
        # A healed day is never listed as unfinished, and a promoted day file is
        # never listed as left behind.
        assert lines_starting(day_folder, "Unfinished:") == []
        assert not any(
            DAY_FILE_NAME in line
            for line in lines_starting(day_folder, "Left behind:")
        )
        assert "Day complete:   yes" in only_line(day_folder, "Day complete:")
        assert "1 (all finished)" in only_line(day_folder, "People:")

    def test_a_healed_day_whose_folder_holds_a_lost_clip_keeps_its_folder_named(
        self, day_folder, tool, bin_folder, clock
    ):
        # Half the day survived and the other Clip could not be read at all, so
        # the day is finished and the folder stays because of that file Ã¢â‚¬â€ not
        # because of the damage.
        person = day_folder / "Alif"
        person.mkdir()
        good = write_clip(person, "Alif_260105_230000.mp4", tool)
        broken = write_clip(person, "Alif_260105_233000.mp4", tool)
        del tool.media[str(broken)]
        tool.rebuilds[str(broken)] = REBUILD_WRITES_NOTHING

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert (day_folder / "Alif_20260105_230000.mp4").is_file()
        # The Clip nothing could be read from stays exactly where it lies, so the
        # folder is left and named.
        assert broken.read_bytes() == b"clip bytes"
        assert not good.exists()
        assert any(
            line.startswith("PROMOTED") and "still holds 1 file" in line
            for line in note_lines(day_folder)
        )
        assert "1 (all finished)" in only_line(day_folder, "People:")
        # The note names the Clip that stayed, and a promoted day file is never
        # listed as left behind.
        assert any(
            line.startswith("LOST") and "Alif/Alif_260105_233000.mp4" in line
            for line in note_lines(day_folder)
        )
        assert not any(
            "Alif_20260105_230000.mp4" in line
            for line in lines_starting(day_folder, "Left behind:")
        )
