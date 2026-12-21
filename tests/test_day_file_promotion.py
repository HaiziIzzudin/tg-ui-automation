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
from core import test_seam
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


def recording_recycler(day_folder, bin_folder, events, refuse=()):
    """Return a recycle callable that records every request before obeying it.

    For each request the record carries what a person could see at that moment:
    the path asked for, whether it existed, and which day-file success marks the
    note already held. A path in *refuse* raises instead of moving.
    """
    refused = {
        os.path.normcase(os.path.abspath(str(path))) for path in refuse
    }

    def recycle(path):
        events.append(
            {
                "kind": "recycle",
                "path": str(path),
                "name": os.path.basename(str(path)),
                "existed": os.path.exists(path),
                "done_marks": note_kinds(day_folder, FIXED_LINE)
                + note_kinds(day_folder, MERGED_LINE),
            }
        )
        if os.path.normcase(os.path.abspath(str(path))) in refused:
            raise OSError("the file is held open by another program")
        shutil.move(path, os.path.join(str(bin_folder), os.path.basename(path)))

    return recycle


def order_recording_tool(tool, day_folder, final_path, events):
    """Return a tool runner that records reads of the day file's final name.

    A record is appended before the read runs, carrying whether the final file
    exists then and which success marks the note already holds.
    """
    final = os.path.normcase(os.path.abspath(str(final_path)))
    real = tool.__call__

    def runner(command):
        sources = [
            command[index + 1]
            for index, argument in enumerate(command)
            if argument == "-i"
        ]
        if any(
            not source.startswith(("anullsrc=", "color="))
            and os.path.normcase(os.path.abspath(source)) == final
            for source in sources
        ):
            events.append(
                {
                    "kind": "final_read",
                    "path": str(final_path),
                    "progress": "-progress" in command,
                    "existed": os.path.isfile(final),
                    "done_marks": note_kinds(day_folder, FIXED_LINE)
                    + note_kinds(day_folder, MERGED_LINE),
                }
            )
        return real(command)

    return runner


def writes_the_day_build(command):
    """True when *command* is an attempt to write the day file under its temporary name."""
    if not command or "-progress" in command or "-show_entries" in command:
        return False
    name = os.path.basename(command[-1])
    return name.startswith(TEMP_PREFIX) and name.endswith(DAY_FILE_NAME)


def put_verified_day_file(
    day_folder, tool, name=DAY_FILE_NAME, frames=300, seconds=10.0
):
    """Put a recorded, readable day file at the top, with its note success line."""
    path = day_folder / name
    path.write_bytes(b"day file bytes")
    tool.media[str(path)] = (frames, seconds)
    tool.converted[str(path)] = frames
    (day_folder / DAY_NOTE_NAME).write_text(
        f"{FIXED_LINE:<10}{name}  single-clip, {seconds:.1f} seconds\n",
        encoding="utf-8",
    )
    return path


def lose_pictures_at_the_final_name(tool, final):
    """Return a runner that makes the final-name read-back lose ten pictures."""
    real = tool.__call__

    def runner(command):
        outcome = real(command)
        if (
            "-progress" not in command
            and "-show_entries" not in command
            and outcome.return_code == 0
        ):
            tool.media[str(final)] = (250, 10.0)
            tool.converted[str(final)] = 250
        return outcome

    return runner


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


# ---------------------------------------------------------------------------
# Promotion order: move, prove at the final name, record, then recycle
# ---------------------------------------------------------------------------

class TestThePromotionAndRecycleOrder:
    """The fixed order holds, and a refused recycle leaves the item on disk."""

    def test_success_moves_to_a_free_name_proves_it_there_records_it_then_recycles(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, CLIP_NAME, tool)
        final = day_file(day_folder)
        assert not final.exists()
        events = []

        result = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            runner=order_recording_tool(tool, day_folder, final, events),
            recycle=recording_recycler(day_folder, bin_folder, events),
        ).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert final.read_bytes() == b"fixed copy"
        assert not source.exists()
        assert (bin_folder / CLIP_NAME).read_bytes() == b"clip bytes"
        assert (bin_folder / "Alif").is_dir()
        fixed_line = "FIXED     " + DAY_FILE_NAME + "  single-clip, 10.0 seconds"
        assert note_kinds(day_folder, FIXED_LINE) == [fixed_line]
        final_reads = [event for event in events if event["kind"] == "final_read"]
        recycles = [event for event in events if event["kind"] == "recycle"]
        assert final_reads and recycles
        # The candidate was read under its final name, and the proof ran before
        # the success mark was written in the note.
        first_recycle = next(
            index for index, event in enumerate(events) if event["kind"] == "recycle"
        )
        assert first_recycle > 0
        assert all(
            event["kind"] == "final_read" for event in events[:first_recycle]
        )
        proof_reads = [event for event in events[:first_recycle]]
        assert any(event["progress"] for event in proof_reads)
        assert all(event["existed"] for event in proof_reads)
        assert all(event["done_marks"] == [] for event in proof_reads)
        # Every recycle request came after the final-name proof and already saw
        # the success line in the note.
        assert all(event["existed"] for event in recycles)
        assert all(event["done_marks"] == [fixed_line] for event in recycles)

    def test_a_refused_recycle_keeps_the_original_in_place_and_names_it_in_the_note(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, CLIP_NAME, tool)
        events = []

        result = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            recycle=recording_recycler(
                day_folder, bin_folder, events, refuse=[source]
            ),
        ).run()

        # The day file passed every check, so the day is finished even though
        # the bin refused the Original.
        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert day_file(day_folder).read_bytes() == b"fixed copy"
        assert source.read_bytes() == b"clip bytes"
        assert person.is_dir()
        assert bin_names(bin_folder) == []
        # The Original was asked for, and the non-empty folder was not.
        assert [event["name"] for event in events] == [CLIP_NAME]
        assert events[0]["done_marks"]
        assert events[0]["done_marks"][0].startswith("FIXED")
        assert DAY_FILE_NAME in events[0]["done_marks"][0]
        assert note_kinds(day_folder, RECYCLED_LINE) == []
        assert any(
            line.startswith("SKIPPED")
            and "Alif/" + CLIP_NAME in line
            and "could not be moved to the recycle bin" in line
            and "held open" in line
            for line in note_lines(day_folder)
        )
        assert note_kinds(day_folder, FIXED_LINE) == [
            "FIXED     " + DAY_FILE_NAME + "  single-clip, 10.0 seconds"
        ]


class TestFinalProofFailureAndRollback:
    """A failed final-name proof recycles nothing and keeps every Original whole."""

    def test_a_failed_final_read_back_requests_no_recycling_and_keeps_originals(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, CLIP_NAME, tool)
        keep = person / "a note from me.txt"
        keep.write_text("keep me", encoding="utf-8")
        final = day_file(day_folder)
        events = []

        result = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            runner=lose_pictures_at_the_final_name(tool, final),
            recycle=recording_recycler(day_folder, bin_folder, events),
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert events == []
        assert not final.exists()
        assert source.read_bytes() == b"clip bytes"
        assert keep.read_text(encoding="utf-8") == "keep me"
        assert note_kinds(day_folder, FIXED_LINE) == []
        assert note_kinds(day_folder, MERGED_LINE) == []
        assert note_kinds(day_folder, RECYCLED_LINE) == []
        assert list(person.glob(TEMP_PREFIX + "*" + DAY_FILE_NAME))
        assert any(
            line.startswith("SKIPPED")
            and "could not be read back where it now sits" in line
            for line in note_lines(day_folder)
        )

    def test_a_failed_rollback_leaves_the_doubtful_file_at_top_and_all_originals_whole(
        self, monkeypatch, day_folder, tool, bin_folder, clock, caplog
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, CLIP_NAME, tool)
        final = day_file(day_folder)
        events = []
        rollbacks = []
        final_key = os.path.normcase(os.path.abspath(str(final)))
        real_rename = os.rename

        def refuse_rollback(source_path, target_path, *args, **kwargs):
            source_key = os.path.normcase(os.path.abspath(str(source_path)))
            target_key = os.path.normcase(os.path.abspath(str(target_path)))
            if source_key == final_key and target_key != final_key:
                rollbacks.append((str(source_path), str(target_path)))
                raise PermissionError(
                    32,
                    "The process cannot access the file because it is being "
                    "used by another process",
                    str(source_path),
                )
            return real_rename(source_path, target_path, *args, **kwargs)

        monkeypatch.setattr(cleanup_engine.os, "rename", refuse_rollback)
        with caplog.at_level(logging.ERROR):
            result = make_engine(
                day_folder,
                tool,
                bin_folder,
                clock,
                runner=lose_pictures_at_the_final_name(tool, final),
                recycle=recording_recycler(day_folder, bin_folder, events),
            ).run()

        assert result.exit_code == EXIT_STOPPED
        assert rollbacks
        # Rollback was refused, so the doubtful file stays where the move put it.
        assert final.is_file()
        assert final.read_bytes() == b"fixed copy"
        assert source.read_bytes() == b"clip bytes"
        assert events == []
        assert note_kinds(day_folder, FIXED_LINE) == []
        assert note_kinds(day_folder, MERGED_LINE) == []
        assert note_kinds(day_folder, RECYCLED_LINE) == []
        assert any(
            line.startswith("SKIPPED") and "could not be read back" in line
            for line in note_lines(day_folder)
        )
        assert "could not be put back inside her folder" in caplog.text

    def test_a_retry_after_a_failed_final_read_back_finishes_the_day_once(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, CLIP_NAME, tool)
        final = day_file(day_folder)
        first_events = []

        first = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            runner=lose_pictures_at_the_final_name(tool, final),
            recycle=recording_recycler(
                day_folder, bin_folder, first_events
            ),
        ).run()
        assert first.exit_code == EXIT_STOPPED
        assert first_events == []
        assert not final.exists()
        assert source.read_bytes() == b"clip bytes"
        assert note_kinds(day_folder, FIXED_LINE) == []
        # The bad read-back was only a fact about that run's final-name read.
        tool.media.pop(str(final), None)
        tool.converted.pop(str(final), None)
        second_events = []

        second = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            recycle=recording_recycler(
                day_folder, bin_folder, second_events
            ),
        ).run()

        assert second.exit_code == EXIT_COMPLETE, second.reason
        assert final.read_bytes() == b"fixed copy"
        assert not source.exists()
        assert [path.name for path in day_folder.glob("*.mp4")] == [DAY_FILE_NAME]
        assert note_kinds(day_folder, FIXED_LINE) == [
            "FIXED     " + DAY_FILE_NAME + "  single-clip, 10.0 seconds"
        ]
        assert note_kinds(day_folder, RECYCLED_LINE) == [
            "RECYCLED  Alif/" + CLIP_NAME
        ]
        recycles = [
            event for event in second_events if event["kind"] == "recycle"
        ]
        assert recycles
        assert all(event["done_marks"] for event in recycles)


class TestPromotionRetries:
    """A momentary hold is waited out; an exhausted hold leaves everything alone."""

    def test_a_momentary_hold_on_the_final_name_is_retried_and_the_day_completes(
        self, monkeypatch, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, CLIP_NAME, tool)
        final = day_file(day_folder)
        final_key = os.path.normcase(os.path.abspath(str(final)))
        real_rename = os.rename
        refusals = []
        events = []

        def busy_twice(source_path, target_path, *args, **kwargs):
            if (
                os.path.normcase(os.path.abspath(str(target_path))) == final_key
                and len(refusals) < 2
            ):
                refusals.append(str(target_path))
                raise PermissionError(
                    32,
                    "The process cannot access the file because it is being "
                    "used by another process",
                    str(source_path),
                )
            return real_rename(source_path, target_path, *args, **kwargs)

        monkeypatch.setattr(cleanup_engine.os, "rename", busy_twice)
        result = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            runner=order_recording_tool(tool, day_folder, final, events),
            recycle=recording_recycler(day_folder, bin_folder, events),
        ).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert len(refusals) == 2
        assert clock.now > 0
        assert final.read_bytes() == b"fixed copy"
        assert not source.exists()
        assert (bin_folder / CLIP_NAME).read_bytes() == b"clip bytes"
        final_reads = [event for event in events if event["kind"] == "final_read"]
        recycles = [event for event in events if event["kind"] == "recycle"]
        assert final_reads and recycles
        first_recycle = events.index(recycles[0])
        proof_reads = [
            event
            for event in events[:first_recycle]
            if event["kind"] == "final_read"
        ]
        assert proof_reads
        assert all(event["done_marks"] == [] for event in proof_reads)
        assert all(event["done_marks"] for event in recycles)
        assert note_kinds(day_folder, FIXED_LINE) == [
            "FIXED     " + DAY_FILE_NAME + "  single-clip, 10.0 seconds"
        ]

    def test_a_hold_that_never_lets_go_exhausts_without_marking_or_recycling(
        self, monkeypatch, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, CLIP_NAME, tool)
        keep = person / "a note from me.txt"
        keep.write_text("keep me", encoding="utf-8")
        final = day_file(day_folder)
        final_key = os.path.normcase(os.path.abspath(str(final)))
        real_rename = os.rename
        attempts = []
        events = []

        def always_busy(source_path, target_path, *args, **kwargs):
            if os.path.normcase(os.path.abspath(str(target_path))) == final_key:
                attempts.append(str(target_path))
                raise PermissionError(
                    32,
                    "The process cannot access the file because it is being "
                    "used by another process",
                    str(source_path),
                )
            return real_rename(source_path, target_path, *args, **kwargs)

        monkeypatch.setattr(cleanup_engine.os, "rename", always_busy)
        result = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            recycle=recording_recycler(day_folder, bin_folder, events),
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert len(attempts) > 1
        assert clock.now > 0
        assert not final.exists()
        assert events == []
        assert source.read_bytes() == b"clip bytes"
        assert keep.read_text(encoding="utf-8") == "keep me"
        assert list(person.glob(TEMP_PREFIX + "*" + DAY_FILE_NAME))
        assert note_kinds(day_folder, FIXED_LINE) == []
        assert note_kinds(day_folder, MERGED_LINE) == []
        assert note_kinds(day_folder, RECYCLED_LINE) == []
        assert any(
            line.startswith("SKIPPED")
            and "could not be moved to the top" in line
            and "being used by another process" in line
            for line in note_lines(day_folder)
        )

    def test_a_failed_first_build_is_retried_and_the_second_build_is_promoted(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, CLIP_NAME, tool)
        final = day_file(day_folder)
        events = []
        builds = []
        recording = order_recording_tool(tool, day_folder, final, events)

        def fail_the_first_build(command):
            if writes_the_day_build(command):
                builds.append(list(command))
                if len(builds) == 1:
                    outcome = recording(command)
                    tool.converted[command[-1]] -= 1
                    return outcome
            return recording(command)

        result = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            runner=fail_the_first_build,
            recycle=recording_recycler(day_folder, bin_folder, events),
        ).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert len(builds) == 2
        assert final.read_bytes() == b"fixed copy"
        assert not source.exists()
        assert (bin_folder / CLIP_NAME).read_bytes() == b"clip bytes"
        assert list(person.glob(TEMP_PREFIX + "*")) == []
        assert note_kinds(day_folder, FIXED_LINE) == [
            "FIXED     " + DAY_FILE_NAME + "  single-clip, 10.0 seconds"
        ]
        final_reads = [event for event in events if event["kind"] == "final_read"]
        recycles = [event for event in events if event["kind"] == "recycle"]
        assert final_reads and recycles
        first_recycle = events.index(recycles[0])
        proof_reads = [
            event
            for event in events[:first_recycle]
            if event["kind"] == "final_read"
        ]
        assert proof_reads
        assert all(event["done_marks"] == [] for event in proof_reads)
        assert all(event["done_marks"] for event in recycles)

    def test_exhausted_build_retries_recycle_nothing_and_remove_only_own_scratch(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, CLIP_NAME, tool)
        keep = person / "a note from me.txt"
        keep.write_text("keep me", encoding="utf-8")
        final = day_file(day_folder)
        events = []
        builds = []
        real = tool.__call__

        def fail_every_build(command):
            if writes_the_day_build(command):
                builds.append(list(command))
                outcome = real(command)
                tool.converted[command[-1]] -= 1
                return outcome
            return real(command)

        result = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            runner=fail_every_build,
            recycle=recording_recycler(day_folder, bin_folder, events),
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert len(builds) == 2
        assert not final.exists()
        assert events == []
        assert source.read_bytes() == b"clip bytes"
        assert keep.read_text(encoding="utf-8") == "keep me"
        # The two half-written attempts were the run's own scratch, so they are
        # gone; the Original and the other note were never candidates.
        assert list(person.glob(TEMP_PREFIX + "*")) == []
        assert note_kinds(day_folder, FIXED_LINE) == []
        assert note_kinds(day_folder, MERGED_LINE) == []
        assert note_kinds(day_folder, RECYCLED_LINE) == []


class TestRerunsClashesAndExistingFiles:
    """A completed day stays one file, a clash blocks, and skips prove nothing."""

    def test_rerunning_a_completed_day_keeps_one_day_file_and_recycles_nothing(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, CLIP_NAME, tool)
        first = make_engine(day_folder, tool, bin_folder, clock).run()
        assert first.exit_code == EXIT_COMPLETE, first.reason
        final = day_file(day_folder)
        recorded = final.read_bytes()
        commands_before = len(tool.commands)
        events = []

        second = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            recycle=recording_recycler(day_folder, bin_folder, events),
        ).run()

        assert second.exit_code == EXIT_COMPLETE, second.reason
        assert events == []
        assert [path.name for path in day_folder.glob("*.mp4")] == [DAY_FILE_NAME]
        assert final.read_bytes() == recorded
        assert (bin_folder / CLIP_NAME).read_bytes() == b"clip bytes"
        assert note_kinds(day_folder, FIXED_LINE) == [
            "FIXED     " + DAY_FILE_NAME + "  single-clip, 10.0 seconds"
        ]
        assert note_kinds(day_folder, MERGED_LINE) == []
        assert only_reads(tool.commands[commands_before:])

    def test_an_existing_verified_day_file_is_not_overwritten_and_keeps_its_proof(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, CLIP_NAME, tool)
        final = put_verified_day_file(day_folder, tool)
        events = []

        result = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            runner=order_recording_tool(tool, day_folder, final, events),
            recycle=recording_recycler(day_folder, bin_folder, events),
        ).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert final.read_bytes() == b"day file bytes"
        assert not source.exists()
        assert (bin_folder / CLIP_NAME).read_bytes() == b"clip bytes"
        assert not person.exists()
        # Nothing was rebuilt; the separate existing-file proof is what judged
        # the leftover Original against the file already at the top.
        assert tool.single_clip_commands() == []
        assert note_kinds(day_folder, FIXED_LINE) == [
            "FIXED     " + DAY_FILE_NAME + "  single-clip, 10.0 seconds"
        ]
        final_reads = [event for event in events if event["kind"] == "final_read"]
        recycles = [event for event in events if event["kind"] == "recycle"]
        assert final_reads and recycles
        assert any(event["progress"] for event in final_reads)
        assert all(event["done_marks"] for event in recycles)

    def test_an_unrelated_same_name_file_grants_no_recycle_authority(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, CLIP_NAME, tool)
        intruder = day_file(day_folder)
        intruder.write_bytes(b"someone else's file")
        events = []

        result = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            recycle=recording_recycler(day_folder, bin_folder, events),
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert events == []
        assert source.read_bytes() == b"clip bytes"
        assert intruder.read_bytes() == b"someone else's file"
        assert tool.single_clip_commands() == []
        assert note_kinds(day_folder, FIXED_LINE) == []
        assert note_kinds(day_folder, MERGED_LINE) == []
        assert note_kinds(day_folder, RECYCLED_LINE) == []
        assert DAY_FILE_NAME in result.summary.unfinished[0]

    def test_an_earlier_skip_line_grants_no_recycle_authority(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, CLIP_NAME, tool)
        (day_folder / DAY_NOTE_NAME).write_text(
            f"{'SKIPPED':<10}{DAY_FILE_NAME}  an earlier run skipped this day file\n"
            f"{'SKIPPED':<10}Alif/{CLIP_NAME}  an earlier run skipped this Clip\n",
            encoding="utf-8",
        )
        final = day_file(day_folder)
        events = []

        result = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            runner=lose_pictures_at_the_final_name(tool, final),
            recycle=recording_recycler(day_folder, bin_folder, events),
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert events == []
        assert not final.exists()
        assert source.read_bytes() == b"clip bytes"
        assert note_kinds(day_folder, FIXED_LINE) == []
        assert note_kinds(day_folder, MERGED_LINE) == []
        assert note_kinds(day_folder, RECYCLED_LINE) == []
        # The earlier skip lines are history, not permission: they stay only as
        # a report, and nothing from this run was recycled on their strength.
        assert any(
            line.startswith("SKIPPED") and DAY_FILE_NAME in line
            for line in note_lines(day_folder)
        )
