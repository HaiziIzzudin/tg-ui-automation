"""Tests for day file promotion: move, prove, record, recycle, dispose.

A finished person's day file does not stay in the Person Folder. It is moved to
the top of its Recording Day's Day Folder under the exact name it already has,
opened and decoded where it now sits, recorded there as the day's finished file,
and only then do the Original Clips and the emptied Person Folder go to the
Windows recycle bin, one by one.

The order is the whole of the change, and so is what must happen when it cannot
be taken: nothing is ever sent to the bin before the file has proved itself at
its new home, and a name that is taken is never solved by a rename or an
overwrite.

Every test drives the engine through the same fakes as the engine's own tests: a
scripted recording tool, a folder that collects what would have gone to the
recycle bin, a fixed drive and a clock that only moves when the code sleeps.
"""
import logging
import os
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from core import clip_normalizer
from core import cleanup_engine
from core.cleanup_engine import (
    DAY_NOTE_NAME,
    EXIT_COMPLETE,
    EXIT_STOPPED,
    TEMP_PREFIX,
)

from test_cleanup_engine import (
    DAY_FOLDER_NAME,
    FakeClock,
    FakeRecordingTool,
    make_engine,
    note_lines,
    only_reads,
    summary_block,
    summary_payloads,
    write_clip,
)

# The note's kinds, spelled here so a wording test cannot pass by reading the
# implementation's own constant for the line it is checking.
FIXED_LINE = "FIXED"
MERGED_LINE = "MERGED"
RECYCLED_LINE = "RECYCLED"
PROMOTED_LINE = "PROMOTED"

# The one Clip this file's plain day is built from, and the day file's own name.
CLIP_NAME = "Alif_260105_231500.mp4"
DAY_FILE_NAME = "Alif_20260105_231500.mp4"

# The three sentences of section 3.6, word for word as the sharing design gives
# them. A test that reads the implementation's own constant could pass with a
# sentence the design never asked for.
PLAIN_SAID = (
    'Alif: the day file passed every check, so it is now at the top of the day '
    'folder "Clips-20260105" and her folder is in the recycle bin.'
)
HEALED_SAID = (
    "Alif: the day file passed every check, healed - 1 m 12 s missing. It is at "
    "the top of the day folder and her folder is in the recycle bin."
)
LEFT_SAID = (
    "Alif: the day file passed every check and is at the top of the day folder; "
    "her folder still holds 2 files, so it was left there."
)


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


def damage(tool, path, *, readable, declared, pieces, damaged_pieces=()):
    """Script one damaged Clip: its readable stretch, its declared length, its cut."""
    path = str(path)
    tool.damaged_clips.add(path)
    tool.prefixes[path] = readable
    tool.declared[path] = declared
    tool.cut_plan[path] = list(pieces)
    tool.cut_damage[path] = set(damaged_pieces)
    return path


def day_file(day_folder, name=DAY_FILE_NAME):
    """Return where a finished day file sits: the top of its Day Folder."""
    return day_folder / name


def bin_names(bin_folder):
    """Return what the recycle bin holds, by name."""
    return sorted(path.name for path in bin_folder.iterdir())


def note_kinds(day_folder, kind):
    """Return every note line of *kind*."""
    return [line for line in note_lines(day_folder) if line.startswith(kind)]


def build_commands(tool):
    """Return every command that wrote a file (the builds, never the reads)."""
    return tool.single_clip_commands()


def sorted_files(folder):
    """Return every file name under *folder*, sorted, for "untouched" checks."""
    return sorted(
        path.name for path in Path(folder).rglob("*") if path.is_file()
    )


# ---------------------------------------------------------------------------
# A day that passes every check
# ---------------------------------------------------------------------------

class TestTheFinishedDay:
    """The day file leaves the Person Folder and the folder follows it to the bin."""

    def test_the_day_file_moves_to_the_top_of_its_day_folder(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, CLIP_NAME, tool)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        final = day_file(day_folder)
        assert final.is_file()
        assert final.read_bytes() == b"fixed copy"
        # The folder is empty, so it is in the bin beside the Original.
        assert not person.exists()
        assert (bin_folder / CLIP_NAME).read_bytes() == b"clip bytes"
        assert (bin_folder / "Alif").is_dir()

    def test_the_record_names_the_top_level_file(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, CLIP_NAME, tool)

        make_engine(day_folder, tool, bin_folder, clock).run()

        # No folder in front of the name: the note names the file where it sits.
        assert note_kinds(day_folder, FIXED_LINE) == [
            "FIXED     " + DAY_FILE_NAME + "  single-clip, 10.0 seconds"
        ]
        assert note_kinds(day_folder, RECYCLED_LINE) == [
            "RECYCLED  Alif/" + CLIP_NAME
        ]

    def test_the_record_is_a_done_mark_so_a_later_run_does_nothing(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, CLIP_NAME, tool)
        first = make_engine(day_folder, tool, bin_folder, clock).run()
        before = sorted_files(day_folder)
        commands_before = len(tool.commands)

        second = make_engine(day_folder, tool, bin_folder, clock).run()

        assert first.exit_code == EXIT_COMPLETE
        assert second.exit_code == EXIT_COMPLETE
        assert sorted_files(day_folder) == before
        assert only_reads(tool.commands[commands_before:])

    def test_a_merged_day_takes_the_same_road(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        first = write_clip(person, "Alif_260105_230000.mp4", tool)
        second = write_clip(person, "Alif_260105_233000.mp4", tool)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE
        final = day_file(day_folder, "Alif_20260105_230000.mp4")
        assert final.read_bytes() == b"joined groups"
        assert note_kinds(day_folder, MERGED_LINE) == [
            "MERGED    Alif_20260105_230000.mp4  from 2 Clips, 20.0 seconds"
        ]
        # Each Original went to the bin as itself, and the emptied folder after.
        assert (bin_folder / first.name).is_file()
        assert (bin_folder / second.name).is_file()
        assert (bin_folder / "Alif").is_dir()
        assert len(note_kinds(day_folder, RECYCLED_LINE)) == 2


class TestWhatARunSays:
    """The three sentences of 3.6 land in the log and in the day note, verbatim."""

    def test_a_plain_day_says_it_is_at_the_top_and_the_folder_is_in_the_bin(
        self, day_folder, tool, bin_folder, clock, caplog
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, CLIP_NAME, tool)

        with caplog.at_level(logging.INFO):
            result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE
        assert PLAIN_SAID in caplog.text
        assert any(
            PLAIN_SAID in line for line in note_kinds(day_folder, PROMOTED_LINE)
        )

    def test_a_healed_day_says_its_missing_time_and_keeps_its_own_name(
        self, day_folder, tool, bin_folder, clock, caplog
    ):
        # Two minutes and 24 seconds were recorded and half of it survived, so
        # the day is finished and says what is missing. Half is the floor a day
        # must keep, so this is the plainest healed day that can pass.
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person, CLIP_NAME, tool, frames=4320, seconds=144.0
        )
        damage(
            tool,
            source,
            readable=72.0,
            declared=144.0,
            pieces=[(2160, 72.0)],
        )

        with caplog.at_level(logging.INFO):
            result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        final = day_file(day_folder)
        assert final.is_file()
        # A healed day carries no marker in its name: it is the name it had.
        assert os.path.basename(final) == DAY_FILE_NAME
        assert not person.exists()
        assert HEALED_SAID in caplog.text
        assert any(
            HEALED_SAID in line for line in note_kinds(day_folder, PROMOTED_LINE)
        )

    def test_a_folder_that_still_holds_a_file_is_left_and_named(
        self, day_folder, tool, bin_folder, clock, caplog
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, CLIP_NAME, tool)
        (person / "a note from me.txt").write_text("hello", encoding="utf-8")
        bin_folder = day_folder.parent / "recycle-bin"

        def refuse_one(path):
            if path == str(source):
                raise OSError("the file is held open by another program")
            shutil.move(path, os.path.join(bin_folder, os.path.basename(path)))

        with caplog.at_level(logging.INFO):
            result = make_engine(
                day_folder, tool, bin_folder, clock, recycle=refuse_one
            ).run()

        assert result.exit_code == EXIT_COMPLETE
        assert day_file(day_folder).is_file()
        # Nothing is ever hard-deleted, and the folder that holds anything at all
        # stays exactly where it is.
        assert (person / CLIP_NAME).read_bytes() == b"clip bytes"
        assert (person / "a note from me.txt").is_file()
        assert LEFT_SAID in caplog.text
        assert any(
            LEFT_SAID in line for line in note_kinds(day_folder, PROMOTED_LINE)
        )
        # Every file still on disk is named, and the day file never is.
        left = [line for line in summary_block(day_folder) if line.startswith("Left behind:")]
        assert any("Alif/" + CLIP_NAME in line for line in left)
        assert any("a note from me.txt" in line for line in left)
        assert not any(DAY_FILE_NAME in line for line in left)


# ---------------------------------------------------------------------------
# Nothing is trashed before the file has proved itself at its new home
# ---------------------------------------------------------------------------

class TestNoTrashBeforeTheProof:
    """A failed promotion keeps every Original whole and reports the day unfinished."""

    def test_a_name_taken_by_a_file_the_note_does_not_name_blocks_the_day(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, CLIP_NAME, tool)
        intruder = day_file(day_folder)
        intruder.write_bytes(b"someone else's file")

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        # The file is opened to be proved, but nothing was built, recycled or
        # trashed, and the file the proof refused is named.
        assert tool.single_clip_commands() == []
        assert bin_names(bin_folder) == []
        assert source.read_bytes() == b"clip bytes"
        assert intruder.read_bytes() == b"someone else's file"
        assert DAY_FILE_NAME in result.summary.unfinished[0]
        assert sorted_files(person) == [CLIP_NAME]

    def test_moving_the_blocking_file_away_lifts_the_block(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, CLIP_NAME, tool)
        intruder = day_file(day_folder)
        intruder.write_bytes(b"someone else's file")
        assert make_engine(day_folder, tool, bin_folder, clock).run().exit_code == (
            EXIT_STOPPED
        )

        intruder.unlink()
        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert day_file(day_folder).read_bytes() == b"fixed copy"

    def test_the_name_appearing_while_the_file_moves_abandons_the_move(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, CLIP_NAME, tool)
        intruder = day_file(day_folder)
        real = tool.__call__

        def intrude_while_building(command):
            outcome = real(command)
            if (
                "-progress" not in command
                and "-show_entries" not in command
                and outcome.return_code == 0
            ):
                # The name is taken after it was found free, while the day file
                # is already built under its temporary name.
                intruder.write_bytes(b"someone else's file")
            return outcome

        result = make_engine(
            day_folder, tool, bin_folder, clock, runner=intrude_while_building
        ).run()

        assert result.exit_code == EXIT_STOPPED
        # The move is abandoned: the built file stays under its temporary name
        # inside the folder, the intruder is untouched, nothing went to the bin.
        assert intruder.read_bytes() == b"someone else's file"
        assert list(person.glob(TEMP_PREFIX + "*" + DAY_FILE_NAME))
        assert source.read_bytes() == b"clip bytes"
        assert bin_names(bin_folder) == []
        assert DAY_FILE_NAME in result.summary.unfinished[0]

    def test_a_file_that_fails_at_its_new_home_goes_back_under_its_temporary_name(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, CLIP_NAME, tool)
        final = day_file(day_folder)
        real = tool.__call__

        def lose_pictures_at_the_top(command):
            outcome = real(command)
            if (
                "-progress" not in command
                and "-show_entries" not in command
                and outcome.return_code == 0
            ):
                # The same bytes read back at the new home report the wrong
                # picture count, which is exactly what must not be trusted. The
                # conversion follows the file it is asked about, so it loses the
                # pictures too.
                tool.media[str(final)] = (250, 10.0)
                tool.converted[str(final)] = 250
            return outcome

        result = make_engine(
            day_folder, tool, bin_folder, clock, runner=lose_pictures_at_the_top
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert not final.exists()
        assert list(person.glob(TEMP_PREFIX + "*" + DAY_FILE_NAME))
        assert source.read_bytes() == b"clip bytes"
        assert bin_names(bin_folder) == []
        assert "could not be read back where it now sits" in result.summary.unfinished[0]
        # The doubtful file is named by the note, under the temporary name it
        # went back to, where the next run sweeps it as its own scratch.
        assert any(
            line.startswith("SKIPPED")
            and TEMP_PREFIX in line
            and DAY_FILE_NAME in line
            for line in note_lines(day_folder)
        )
        assert note_kinds(day_folder, FIXED_LINE) == []

    def test_an_empty_folder_that_cannot_reach_the_bin_is_named(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, CLIP_NAME, tool)

        def refuse_folders(path):
            if os.path.isdir(path):
                raise OSError("the folder is held open by another program")
            shutil.move(path, os.path.join(str(bin_folder), os.path.basename(path)))

        result = make_engine(
            day_folder, tool, bin_folder, clock, recycle=refuse_folders
        ).run()

        # The day file is finished and recorded; only the empty folder stayed,
        # and the run says why.
        assert result.exit_code == EXIT_COMPLETE
        assert day_file(day_folder).is_file()
        assert person.is_dir() and sorted_files(person) == []
        assert any(
            "could not be moved to the recycle bin" in line
            for line in note_lines(day_folder)
        )


# ---------------------------------------------------------------------------
# A day file that is already at the top
# ---------------------------------------------------------------------------

class TestADayAlreadyAtTheTop:
    """3.4: the name is taken, and the note decides which of the three cases it is."""

    def test_a_taken_name_the_note_names_is_a_finished_day_and_nothing_is_built(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, CLIP_NAME, tool)
        promoted = day_file(day_folder)
        promoted.write_bytes(b"already fixed")
        (day_folder / DAY_NOTE_NAME).write_text(
            "FIXED     " + DAY_FILE_NAME + "  single-clip, 10.0 seconds\n",
            encoding="utf-8",
        )

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE
        # A crash between the record and the recycling leaves the Original where
        # it is: the file at the top cannot be read back (it never could be here),
        # so the Clips cannot be proved against it. No second day file is ever
        # built beside the recorded one.
        assert tool.single_clip_commands() == []
        assert source.read_bytes() == b"clip bytes"
        assert promoted.read_bytes() == b"already fixed"
        assert len(note_kinds(day_folder, FIXED_LINE)) == 1
        assert result.summary.people_finished == 1

    def test_new_clips_for_an_already_promoted_person_are_left_where_they_are(
        self, day_folder, tool, bin_folder, clock, caplog
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, CLIP_NAME, tool)
        assert make_engine(day_folder, tool, bin_folder, clock).run().exit_code == (
            EXIT_COMPLETE
        )
        # A second batch arrives after the day was handed over. Its own length is
        # not the recorded day file's, so it cannot add up to the finished day.
        person.mkdir()
        late = write_clip(
            person, "Alif_260105_235900.mp4", tool, frames=90, seconds=3.0
        )
        builds_before = len(build_commands(tool))

        with caplog.at_level(logging.INFO):
            result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE
        assert late.read_bytes() == b"clip bytes"
        assert len(build_commands(tool)) == builds_before
        # One day file, not two: the recorded one is still the person's day.
        assert len(note_kinds(day_folder, FIXED_LINE)) == 1
        sentence = (
            'Alif: her day file "' + DAY_FILE_NAME + '" is already at the top of '
            "the day folder, so the files left in her folder are left where they "
            "are."
        )
        assert sentence in caplog.text
        assert any(sentence in line for line in note_kinds(day_folder, PROMOTED_LINE))
        # The finished day is still counted, not reopened as unfinished.
        assert summary_payloads(day_folder)[-1].split()[1] == "people=1"
