"""Tests for a day file at the top that the day note does not name.

The crash window between "the file was moved to the top" and "the note recorded
it" used to block the person forever with one instruction: move the file away and
run the cleanup again. The run now proves the file instead, against the Clips
still in the Person Folder:

* its name must be exactly the name this day would write;
* its picture count must be the sum of the Clips' counts, measured the same way
  the build measures them — Empty Clips left out, a Clip with no picture counted
  as the black picture the day carries in its place;
* its length must be those pictures' length;
* its sound must end with those pictures.

Only then is it adopted: the note's done mark written, the Originals recycled,
the emptied folder disposed of, in this same run. Any failure leaves the file
exactly as found and named.

The other answer of the setting moves the file aside as scratch and builds the
day again from the Originals.

Every test drives the engine through the same fakes as the engine's own tests: a
scripted recording tool, a recycle bin that is a folder, a fixed drive, and a
clock that only moves when the code sleeps.
"""
import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from core import cleanup_engine
from core import config
import daily_cleanup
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

CLIP_NAME = "Alif_260105_231500.mp4"
DAY_FILE_NAME = "Alif_20260105_231500.mp4"
# The second Clip of a several-Clip day: half the length of the first.
LATE_CLIP_NAME = "Alif_260105_232500.mp4"
SEVERAL_DAY_FILE_NAME = "Alif_20260105_231500.mp4"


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


def put_day_file(day_folder, tool, *, name=DAY_FILE_NAME, frames=300, seconds=10.0):
    """Put a day file at the top and teach the fake tool what it holds.

    It is a real file, because the proof opens it where it sits; the numbers it
    answers are the ones a test states, never numbers this file computes.
    """
    path = Path(day_folder) / name
    path.write_bytes(b"day file bytes")
    tool.media[str(path)] = (frames, seconds)
    tool.converted[str(path)] = frames
    return path


def note_kinds(day_folder, kind):
    return [line for line in note_lines(day_folder) if line.startswith(kind)]


def note_text(day_folder):
    return "\n".join(note_lines(day_folder))


def bin_names(bin_folder):
    return sorted(path.name for path in Path(bin_folder).iterdir())


def build_commands(tool):
    """Return every command that wrote a file (the builds, never the reads)."""
    return tool.single_clip_commands()


# ---------------------------------------------------------------------------
# A proved file is adopted
# ---------------------------------------------------------------------------

class TestAProvedStrayDayFileIsAdopted:
    """The right name and the three comparisons are all a file needs."""

    def test_an_adopted_re_timed_single_clip_output_uses_the_retimed_exact_route(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person,
            CLIP_NAME,
            tool,
            frames=250,
            seconds=10.0,
        )
        tool.converted[str(source)] = 300
        stray = put_day_file(day_folder, tool, frames=300, seconds=10.0)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert stray.is_file()
        assert note_kinds(day_folder, FIXED_LINE)

    def test_a_stray_day_file_that_matches_her_clips_is_recorded_and_finishes_the_day(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, CLIP_NAME, tool)
        stray = put_day_file(day_folder, tool)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        # The file is where it was, with the bytes it had: adoption records it,
        # it never rebuilds it.
        assert stray.read_bytes() == b"day file bytes"
        assert not (day_folder / "Alif").exists()
        assert bin_names(bin_folder) == ["Alif", CLIP_NAME]
        # The record is the note's done mark, and it names the top-level file.
        assert note_kinds(day_folder, FIXED_LINE) == [
            "FIXED     "
            + DAY_FILE_NAME
            + "  single-clip, 10.0 seconds, adopted at the top of the day folder"
        ]
        assert note_kinds(day_folder, RECYCLED_LINE) == [
            "RECYCLED  Alif/" + CLIP_NAME
        ]
        assert summary_payloads(day_folder)[-1].split()[1] == "people=1"
        # No build was started: the proof read the files, and nothing was written.
        assert build_commands(tool) == []

    def test_the_record_is_a_done_mark_so_a_later_run_does_nothing(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, CLIP_NAME, tool)
        put_day_file(day_folder, tool)
        first = make_engine(day_folder, tool, bin_folder, clock).run()
        commands_before = len(tool.commands)

        second = make_engine(day_folder, tool, bin_folder, clock).run()

        assert first.exit_code == EXIT_COMPLETE, first.reason
        assert second.exit_code == EXIT_COMPLETE, second.reason
        # A later pass may read a finished day file for its Picture line, but it
        # never writes: no command carries the overwrite flag.
        assert only_reads(tool.commands[commands_before:])
        assert len(note_kinds(day_folder, FIXED_LINE)) == 1

    def test_several_clips_are_added_up_and_the_day_is_recorded_as_merged(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)
        write_clip(person, LATE_CLIP_NAME, tool, frames=150, seconds=5.0)
        put_day_file(
            day_folder, tool, name=SEVERAL_DAY_FILE_NAME, frames=450, seconds=15.0
        )

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert note_kinds(day_folder, MERGED_LINE) == [
            "MERGED    "
            + SEVERAL_DAY_FILE_NAME
            + "  from 2 Clips, 15.0 seconds, adopted at the top of the day folder"
        ]
        assert bin_names(bin_folder) == ["Alif", CLIP_NAME, LATE_CLIP_NAME]

    def test_an_empty_clip_is_left_out_of_the_sum_and_named_once(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)
        stub = write_empty_clip(
            person, "Alif_260105_232000.mp4", tool, frames=399, seconds=13.3
        )
        put_day_file(day_folder, tool, frames=300, seconds=10.0)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        # The empty Clip contributes no picture to the sum, and it is said once.
        assert note_kinds(day_folder, FIXED_LINE)
        assert len(note_kinds(day_folder, EMPTY_LINE)) == 1
        assert stub.name in note_kinds(day_folder, EMPTY_LINE)[0]
        assert bin_names(bin_folder) == ["Alif", CLIP_NAME, stub.name]

    def test_a_clip_with_no_picture_is_not_counted_as_a_built_black_picture(
        self, day_folder, tool, bin_folder, clock
    ):
        # Windows picture-first: a sound-only Clip is omitted and retained, so
        # an unrecorded day file claiming a black picture for it is never
        # adopted and every file stays where it lies.
        person = day_folder / "Alif"
        person.mkdir()
        silent = write_clip(person, CLIP_NAME, tool, frames=0, seconds=10.0)
        tool.pictureless.add(str(silent))
        stray = put_day_file(day_folder, tool, frames=300, seconds=10.0)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        assert not note_kinds(day_folder, FIXED_LINE)
        assert stray.is_file() and silent.is_file()
        assert list(bin_folder.iterdir()) == []

    def test_the_day_is_named_after_its_first_real_clip_not_an_empty_one(
        self, day_folder, tool, bin_folder, clock
    ):
        # The crash window's own file: the build names the day after its first
        # unit, and an Empty Clip yields no unit, so the earliest Clip does not
        # give the day its name. A file named the way the build really writes it
        # must be adopted, never refused as "the wrong name".
        person = day_folder / "Alif"
        person.mkdir()
        stub = write_empty_clip(
            person, "Alif_260105_230000.mp4", tool, frames=399, seconds=13.3
        )
        write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)
        stray = put_day_file(day_folder, tool, frames=300, seconds=10.0)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert note_kinds(day_folder, FIXED_LINE)
        assert note_kinds(day_folder, "SKIPPED") == []
        assert stray.is_file()
        assert stub.name in note_kinds(day_folder, EMPTY_LINE)[0]
        assert bin_names(bin_folder) == sorted(["Alif", CLIP_NAME, stub.name])


# ---------------------------------------------------------------------------
# A file that does not prove is left exactly as found
# ---------------------------------------------------------------------------

class TestAFailingProofLeavesTheFileAlone:
    """Wrong name, wrong sums, wrong length, unreadable: no adoption at all."""

    def test_another_clock_in_its_name_is_a_failure_and_nothing_is_read(
        self, day_folder, tool, bin_folder, clock, caplog
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, CLIP_NAME, tool)
        stray = put_day_file(
            day_folder, tool, name="Alif_20260105_101500.mp4"
        )

        with caplog.at_level(logging.INFO):
            result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        # The name is answered before any file is opened.
        assert only_reads(tool.commands)
        assert stray.read_bytes() == b"day file bytes"
        assert source.read_bytes() == b"clip bytes"
        assert note_kinds(day_folder, FIXED_LINE) == []
        sentence = note_kinds(day_folder, "SKIPPED")[0]
        assert "Alif_20260105_101500.mp4" in sentence
        assert "its name is not a name any of her Clips would give this day" in sentence
        # The tool's job is never handed to the person: no "move it away" line.
        assert "move" not in note_text(day_folder).casefold()
        assert "move" not in caplog.text.casefold()
        assert "Alif_20260105_101500.mp4" in result.summary.unfinished[0]

    def test_a_wrong_picture_count_is_a_failure(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)
        stray = put_day_file(day_folder, tool, frames=299, seconds=10.0)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        assert stray.read_bytes() == b"day file bytes"
        assert source.read_bytes() == b"clip bytes"
        assert note_kinds(day_folder, FIXED_LINE) == []
        sentence = note_kinds(day_folder, "SKIPPED")[0]
        assert "299 pictures" in sentence
        assert "300" in sentence

    def test_a_length_that_is_not_her_pictures_length_is_a_failure(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)
        stray = put_day_file(day_folder, tool, frames=300, seconds=10.0)
        # The file's own sound runs half a second past its pictures.
        tool.sound_ends[str(stray)] = 10.5

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        assert stray.read_bytes() == b"day file bytes"
        assert source.read_bytes() == b"clip bytes"
        assert note_kinds(day_folder, FIXED_LINE) == []
        assert note_kinds(day_folder, "SKIPPED")

    def test_a_file_that_cannot_be_read_is_a_failure(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, CLIP_NAME, tool)
        # A half-written file no run finished: the tool knows nothing about it.
        stray = day_folder / DAY_FILE_NAME
        stray.write_bytes(b"half written")

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        assert stray.read_bytes() == b"half written"
        assert source.read_bytes() == b"clip bytes"
        assert note_kinds(day_folder, FIXED_LINE) == []
        assert note_kinds(day_folder, "SKIPPED")

    def test_a_clip_that_cannot_be_read_whole_is_a_failure(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, CLIP_NAME, tool)
        # The damage detector fires on this Clip: the day would be built from
        # salvaged pieces, never from the Clip's own pictures.
        tool.damaged_clips.add(str(source))
        stray = put_day_file(day_folder, tool)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        assert stray.read_bytes() == b"day file bytes"
        assert source.read_bytes() == b"clip bytes"
        assert note_kinds(day_folder, FIXED_LINE) == []


# ---------------------------------------------------------------------------
# The other answer of the setting
# ---------------------------------------------------------------------------

class TestTheOtherAnswerParksTheFile:
    """`park-and-rebuild` moves the file aside and builds the day again."""

    def test_the_stray_is_scratch_and_the_day_is_built_from_the_originals(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, CLIP_NAME, tool)
        put_day_file(day_folder, tool)

        result = make_engine(
            day_folder, tool, bin_folder, clock, stray_day_file="park-and-rebuild"
        ).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        # The old file is scratch under the temporary name; the day file at the
        # top is this run's own build.
        parked = [
            path
            for path in tile_names(day_folder)
            if path.startswith(TEMP_PREFIX)
        ]
        assert len(parked) == 1
        assert (day_folder / DAY_FILE_NAME).read_bytes() == b"fixed copy"
        assert build_commands(tool)
        assert bin_names(bin_folder) == ["Alif", CLIP_NAME]


def tile_names(day_folder):
    """Return every file name at the top of the Day Folder."""
    return sorted(path.name for path in Path(day_folder).iterdir() if path.is_file())


# ---------------------------------------------------------------------------
# The setting
# ---------------------------------------------------------------------------

class TestTheSetting:
    """`stray-day-file`: `adopt` is live, and the other answer is one word away."""

    def test_the_parser_accepts_both_answers_and_warns_on_anything_else(self, caplog):
        assert config.parse_stray_day_file("adopt") == "adopt"
        assert config.parse_stray_day_file("PARK-AND-REBUILD") == "park-and-rebuild"
        assert config.parse_stray_day_file("  adopt ") == "adopt"

        with caplog.at_level(logging.WARNING):
            assert config.parse_stray_day_file("sometimes") == "adopt"
        assert any(
            "CLEANUP_STRAY_DAY_FILE" in line for line in caplog.text.splitlines()
        )

    def test_the_setting_reaches_the_engine_and_the_entry(
        self, monkeypatch, day_folder, tool, bin_folder, clock
    ):
        monkeypatch.setenv("CLEANUP_STRAY_DAY_FILE", "park-and-rebuild")
        assert config.Config().stray_day_file == "park-and-rebuild"
        monkeypatch.delenv("CLEANUP_STRAY_DAY_FILE")
        assert config.Config().stray_day_file == "adopt"

        unknown = make_engine(
            day_folder, tool, bin_folder, clock, stray_day_file="sometimes"
        )
        assert unknown.stray_day_file == "adopt"
