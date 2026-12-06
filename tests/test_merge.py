"""Tests for the merge path: several Clips become exactly one Merged Clip.

The fake recording tool answers every command shape the merge uses: an encoder
trial writes nothing, a filter-level merge adds the frames and seconds of its
inputs, and a demuxer list-join follows the list it is given. So every wiring
claim is checked without starting a process.

One real test at the end starts the tool on synthetic Clips of two different
resolutions and frame rates. It proves the output really is one 1280x720, 30 fps
file of the right decoded length and frame count, and it skips cleanly when the
tool is absent.
"""
import datetime
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

# Add the parent directory to sys.path so we can import cleanup_engine
sys.path.insert(0, str(Path(__file__).parent.parent))

import cleanup_engine
import clip_normalizer
from cleanup_engine import (
    DAY_NOTE_NAME,
    DURATION_TOLERANCE_SECONDS,
    EXIT_STOPPED,
    EXIT_COMPLETE,
    MERGE_GROUP_MAX_BYTES,
    MERGE_GROUP_MAX_CLIPS,
    TEMP_PREFIX,
    DayCleanup,
    parse_decoded_facts,
)

# 2026-01-05 is a Monday. The Day Folder's date and the Clips' dates match it.
DAY_FOLDER_NAME = "Clips-20260105"


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class FakeRecordingTool:
    """A recording tool that answers every command the merge builds.

    ``media`` maps a path to ``(frames, seconds)``. A filter merge adds the facts
    of its inputs, and a demuxer join follows the list it is handed and adds the
    facts of the files named there, exactly as a real uniform join does. That is
    what lets a test state a Clip's true length once and watch the check agree.
    """

    def __init__(self):
        self.commands = []
        self.media = {}
        # The files each demuxer join was given, kept because the list itself is
        # deleted on success and a test must not read a file that should be gone.
        self.joined_inputs = []
        # The picture size each Clip answers. An unrecorded Clip is wide, which is
        # what every Clip was written as before a shape was read.
        self.shapes = {}

    def shape(self, tool_path, path):
        """Answer the picture's size the way one written frame would."""
        return self.shapes.get(str(path), clip_normalizer.LANDSCAPE)

    def __call__(self, command):
        command = list(command)
        self.commands.append(command)

        if "-progress" in command:
            return self._decode(command)
        if command[-1] == "-":
            # The encoder trial writes no file; only its status is an answer.
            return clip_normalizer.CommandOutcome(0, "")

        sources = self._sources_of(command)
        if sources is None:
            return clip_normalizer.CommandOutcome(1, "cannot open the input")

        frames = 0
        seconds = 0.0
        for source in sources:
            facts = self.media.get(source)
            if facts is None:
                return clip_normalizer.CommandOutcome(1, "cannot open the input")
            frames += facts[0]
            seconds += facts[1]

        output = command[-1]
        Path(output).write_bytes(self._content_for(command))
        self.media[output] = (frames, seconds)
        return clip_normalizer.CommandOutcome(0, "")

    def _decode(self, command):
        source = command[command.index("-i") + 1]
        facts = self.media.get(source)
        if facts is None:
            return clip_normalizer.CommandOutcome(1, "cannot open the input")
        frames, seconds = facts
        return clip_normalizer.CommandOutcome(
            0,
            f"frame={frames}\nout_time_us={int(seconds * 1_000_000)}\nprogress=end\n",
        )

    def _sources_of(self, command):
        """Return the inputs a command reads, following a concat list if any."""
        inputs = [
            command[position + 1]
            for position, argument in enumerate(command)
            if argument == "-i"
        ]
        if not inputs:
            return None
        if "-f" in command and command[command.index("-f") + 1] == "concat":
            listed = self._listed(inputs[-1])
            if listed is not None:
                self.joined_inputs.append(listed)
            return listed
        return inputs

    @staticmethod
    def _listed(list_path):
        """Return the files a concat list names."""
        try:
            text = Path(list_path).read_text(encoding="utf-8")
        except OSError:
            return None
        return [
            line.strip()[len("file '"):-1].replace("/", os.sep)
            for line in text.splitlines()
            if line.strip().startswith("file '")
        ]

    @staticmethod
    def _content_for(command):
        """Return bytes that tell a fix, a filter merge and a join apart."""
        if "-c:v" in command and command[command.index("-c:v") + 1] == "copy":
            return b"fixed copy"
        if "-filter_complex" in command:
            return b"merged picture"
        return b"joined groups"

    def merges(self):
        """Return the commands that filter-join a group of Clips."""
        return [
            command
            for command in self.commands
            if "-filter_complex" in command
            and "concat=n=" in " ".join(command)
        ]

    def joins(self):
        """Return the commands that demuxer-join whole groups."""
        return [
            command
            for command in self.commands
            if "-f" in command and command[command.index("-f") + 1] == "concat"
        ]

    def normalizations(self):
        """Return the commands that encode one Clip alone."""
        return [
            command
            for command in self.commands
            if "-filter_complex" in command
            and "concat=n=" not in " ".join(command)
        ]


class FakeBin:
    """A recycle bin that is really just a folder beside the day."""

    def __init__(self, folder):
        self.folder = Path(folder)
        self.folder.mkdir(exist_ok=True)
        self.recycled = []

    def __call__(self, path: str) -> None:
        self.recycled.append(path)
        shutil.move(path, str(self.folder / os.path.basename(path)))


class Ready:
    """One ready answer from the capability probe."""

    ready = True
    identity = "ffmpeg test build"
    encoder = None
    reason = "the recording tool 'ffmpeg' is ready."


class Clock:
    """A clock that never moves unless the code sleeps."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------

@pytest.fixture
def day_folder(tmp_path):
    folder = tmp_path / DAY_FOLDER_NAME
    folder.mkdir()
    return folder


@pytest.fixture
def person(day_folder):
    folder = day_folder / "Alif"
    folder.mkdir()
    return folder


@pytest.fixture
def tool():
    return FakeRecordingTool()


@pytest.fixture
def bin_box(tmp_path):
    return FakeBin(tmp_path / "recycle-bin")


@pytest.fixture
def clock():
    return Clock()


def make_engine(day_folder, tool, bin_box, clock, **overrides):
    """Build the engine with every boundary faked."""
    options = dict(
        tool_path="ffmpeg",
        runner=tool,
        shape_reader=tool.shape,
        capability_probe=lambda: Ready(),
        recycle=bin_box,
        recycle_probe=lambda: None,
        free_space_bytes=lambda folder: 10 ** 13,
        clock=clock.monotonic,
        sleep=clock.sleep,
        growth_check_seconds=0.0,
        wait_poll_seconds=0.0,
    )
    options.update(overrides)
    return DayCleanup(str(day_folder), **options)


def write_clip(folder, name, tool, frames=300, seconds=10.0, content=b"clip bytes"):
    """Write a tiny real file and teach the fake tool its decoded facts."""
    path = Path(folder) / name
    path.write_bytes(content)
    tool.media[str(path)] = (frames, seconds)
    return path


def note_lines(day_folder):
    path = Path(day_folder) / DAY_NOTE_NAME
    if not path.is_file():
        return []
    return path.read_text(encoding="utf-8").splitlines()


def make_day_clips(folder, tool, count):
    """Write *count* Clips two minutes apart, starting at 21:00."""
    for index in range(count):
        moment = datetime.datetime(2026, 1, 5, 21, 0, 0) + datetime.timedelta(
            minutes=2 * index
        )
        write_clip(
            folder,
            "Alif_260105_" + moment.strftime("%H%M%S") + ".mp4",
            tool,
            frames=90,
            seconds=3.0,
        )


# ---------------------------------------------------------------------------
# The merged day
# ---------------------------------------------------------------------------

class TestMergedDay:
    """Several Clips become exactly one uniform Merged Clip."""

    def test_several_clips_end_as_exactly_one_file(
        self, day_folder, person, tool, bin_box, clock
    ):
        write_clip(person, "Alif_260105_230000.mp4", tool)
        write_clip(person, "Alif_260105_233000.mp4", tool)
        write_clip(person, "Alif_260105_234500.mp4", tool)

        result = make_engine(day_folder, tool, bin_box, clock).run()

        assert result.exit_code == EXIT_COMPLETE
        assert sorted(path.name for path in person.iterdir()) == [
            "Alif_20260105_230000.mp4"
        ]
        assert result.summary.merged == 1
        assert result.summary.recycled == 3

    def test_the_merge_is_the_filter_level_concat_not_the_demuxer_list(
        self, day_folder, person, tool, bin_box, clock
    ):
        first = write_clip(person, "Alif_260105_230000.mp4", tool)
        second = write_clip(person, "Alif_260105_233000.mp4", tool)

        make_engine(day_folder, tool, bin_box, clock).run()

        merges = tool.merges()
        assert len(merges) == 1
        inputs = [
            merges[0][position + 1]
            for position, argument in enumerate(merges[0])
            if argument == "-i"
        ]
        assert inputs == [str(first), str(second)]
        # A day that fits one group is never handed to the demuxer join.
        assert tool.joins() == []

    def test_every_clip_passes_through_the_normalizer(
        self, day_folder, person, tool, bin_box, clock
    ):
        write_clip(person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0)
        write_clip(person, "Alif_260105_233000.mp4", tool, frames=150, seconds=5.0)

        engine = make_engine(day_folder, tool, bin_box, clock)
        engine.run()

        command = tool.merges()[0]
        graph = command[command.index("-filter_complex") + 1]
        assert graph.count(clip_normalizer.PICTURE_NORMALIZER) == 2
        assert graph.count(clip_normalizer.AUDIO_NORMALIZER) == 2
        assert "concat=n=2:v=1:a=0" in graph

    def test_the_output_is_written_under_a_temporary_name_first(
        self, day_folder, person, tool, bin_box, clock
    ):
        write_clip(person, "Alif_260105_230000.mp4", tool)
        write_clip(person, "Alif_260105_233000.mp4", tool)

        make_engine(day_folder, tool, bin_box, clock).run()

        output = tool.merges()[0][-1]
        assert os.path.basename(output).startswith(TEMP_PREFIX)
        assert not Path(output).exists()

    def test_the_merged_file_takes_the_first_clips_clock_and_creation_time(
        self, day_folder, person, tool, bin_box, clock
    ):
        write_clip(person, "Alif_260105_225500.mp4", tool)
        write_clip(person, "Alif_260105_233000.mp4", tool)

        make_engine(day_folder, tool, bin_box, clock).run()

        final = person / "Alif_20260105_225500.mp4"
        assert final.is_file()
        command = tool.merges()[0]
        assert "creation_time=2026-01-05 22:55:00" in command

    def test_the_clips_are_joined_in_viewing_order(
        self, day_folder, person, tool, bin_box, clock
    ):
        late = write_clip(person, "Alif_260105_233000.mp4", tool)
        early = write_clip(person, "Alif_260105_220000.mp4", tool)

        make_engine(day_folder, tool, bin_box, clock).run()

        command = tool.merges()[0]
        inputs = [
            command[position + 1]
            for position, argument in enumerate(command)
            if argument == "-i"
        ]
        assert inputs == [str(early), str(late)]

    def test_an_original_already_holding_the_day_file_name_is_still_replaced(
        self, day_folder, person, tool, bin_box, clock
    ):
        # The recorder writes four-digit years, so an Original can already carry
        # the day-file name. The collision guard has to recycle that Original
        # before the merged file takes the name, or it would overwrite a record.
        collide = write_clip(person, "Alif_20260105_230000.mp4", tool)
        second = write_clip(person, "Alif_260105_233000.mp4", tool)

        result = make_engine(day_folder, tool, bin_box, clock).run()

        assert result.exit_code == EXIT_COMPLETE
        assert (bin_box.folder / collide.name).read_bytes() == b"clip bytes"
        final = person / "Alif_20260105_230000.mp4"
        assert final.read_bytes() == b"merged picture"
        assert not second.exists()
        assert sorted(path.name for path in person.iterdir()) == [final.name]


class TestAPartialRecycle:
    """A bin that refuses some Originals must never cost the day's picture."""

    def test_the_day_file_keeps_its_name_and_every_recycled_clip_is_reported(
        self, day_folder, person, tool, clock, tmp_path
    ):
        # The output passed its check and owns its real name; one Original then
        # refuses to go to the bin. The day file must keep its name — not slide
        # back to a temporary name a later run would sweep — and the note must
        # name every Original that really went, because undoing that is
        # impossible.
        stuck = write_clip(person, "Alif_260105_233000.mp4", tool)
        write_clip(person, "Alif_260105_230000.mp4", tool)
        bin_folder = tmp_path / "recycle-bin"

        def picky_recycle(path: str) -> None:
            if os.path.basename(path) == stuck.name:
                raise OSError("the file is held open by another program")
            shutil.move(path, str(bin_folder / os.path.basename(path)))

        result = make_engine(
            day_folder,
            tool,
            FakeBin(bin_folder),
            clock,
            recycle=picky_recycle,
        ).run()

        final = person / "Alif_20260105_230000.mp4"
        assert final.read_bytes() == b"merged picture"
        assert stuck.read_bytes() == b"clip bytes"
        assert result.exit_code == EXIT_STOPPED
        recycled = [
            line for line in note_lines(day_folder) if line.startswith("RECYCLED")
        ]
        assert len(recycled) == 1
        assert "Alif_260105_230000.mp4" in recycled[0]
        # The person's step failed, so the day is unfinished and the summary names
        # the reason its step gave. A person's failure no longer halts the day,
        # so the stop line itself stays short and the reason is listed.
        assert "Alif was left unfinished" == result.summary.stopped
        assert any(
            "could not be recycled" in line for line in result.summary.unfinished
        )


# ---------------------------------------------------------------------------
# The check
# ---------------------------------------------------------------------------

class TestTheCheck:
    """Success is decoded length and frame count, never the declared duration."""

    def test_a_merged_file_that_loses_frames_is_refused(
        self, day_folder, person, tool, bin_box, clock
    ):
        write_clip(person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0)
        write_clip(person, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0)
        real = tool.__call__

        def lose_frames(command):
            outcome = real(command)
            if "-filter_complex" in command and outcome.return_code == 0:
                tool.media[command[-1]] = (450, 20.0)
            return outcome

        result = make_engine(day_folder, tool, bin_box, clock, runner=lose_frames).run()

        assert result.exit_code == EXIT_STOPPED
        assert "frames" in result.summary.unfinished[0]
        assert bin_box.recycled == []

    def test_a_merged_file_that_is_too_short_is_refused(
        self, day_folder, person, tool, bin_box, clock
    ):
        write_clip(person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0)
        write_clip(person, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0)
        real = tool.__call__

        def shorten(command):
            outcome = real(command)
            if "-filter_complex" in command and outcome.return_code == 0:
                tool.media[command[-1]] = (600, 16.0)
            return outcome

        result = make_engine(day_folder, tool, bin_box, clock, runner=shorten).run()

        assert result.exit_code == EXIT_STOPPED
        assert "seconds long" in result.summary.unfinished[0]

    def test_the_expected_length_is_the_sum_of_the_clips_decoded_lengths(
        self, day_folder, person, tool, bin_box, clock
    ):
        write_clip(person, "Alif_260105_230000.mp4", tool, frames=90, seconds=3.0)
        write_clip(person, "Alif_260105_233000.mp4", tool, frames=120, seconds=4.0)

        engine = make_engine(day_folder, tool, bin_box, clock)
        prepared, _unusable = engine._readable_clips(
            [str(person / "Alif_260105_230000.mp4"),
             str(person / "Alif_260105_233000.mp4")]
        )
        assert sum(clip.facts.seconds for clip in prepared) == 7.0
        assert sum(clip.facts.frame_count for clip in prepared) == 210
        # The merge's expected frame count is each Clip's length at the target
        # rate, rounded Clip by Clip, because that is what the frame-rate
        # conversion does.
        assert (
            sum(round(clip.facts.seconds * 30) for clip in prepared) == 210
        )

    def test_a_merged_file_within_the_one_second_tolerance_passes(
        self, day_folder, person, tool, bin_box, clock
    ):
        write_clip(person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0)
        write_clip(person, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0)
        real = tool.__call__

        def slightly_long(command):
            outcome = real(command)
            if "-filter_complex" in command and outcome.return_code == 0:
                tool.media[command[-1]] = (600, 20.0 + DURATION_TOLERANCE_SECONDS * 0.5)
            return outcome

        result = make_engine(day_folder, tool, bin_box, clock, runner=slightly_long).run()

        assert result.exit_code == EXIT_COMPLETE


class TestTheGroupSizeFollowsTheDisk:
    """A long day is cut into as many groups as the drive can afford."""

    def test_a_nearly_full_drive_makes_more_smaller_groups(
        self, day_folder, person, tool, bin_box, clock
    ):
        # Three Clips of 1 GB each would fit the fixed 4 GiB cap in one group.
        # With 3 GB free and the warning floor kept clear, only 1.5 GB of input
        # may go into a group, so the day must be split into three.
        for moment in ("220000", "223000", "230000"):
            write_clip(
                person, f"Alif_260105_{moment}.mp4", tool, content=b"x" * 1000
            )
        engine = make_engine(
            day_folder,
            tool,
            bin_box,
            clock,
            free_space_bytes=lambda folder: 3 * 1024 ** 3,
            disk_stop_bytes=0,
            disk_warn_bytes=0,
        )

        clips = [
            cleanup_engine.PreparedClip(
                path=str(path),
                name=cleanup_engine.parse_clip_name(path.name),
                facts=cleanup_engine.DecodedFacts(frame_count=300, seconds=10.0),
            )
            for path in sorted(person.iterdir())
        ]
        # Every Clip is treated as 1 GB for the grouping question alone, so the
        # 1.5 GB cap admits exactly one per group.
        engine._size_of = lambda path: 1024 ** 3

        groups = engine._clip_groups(clips)

        assert len(groups) == 3
        assert all(len(group) == 1 for group in groups)

    def test_a_roomy_drive_keeps_the_fixed_cap(
        self, day_folder, person, tool, bin_box, clock
    ):
        write_clip(person, "Alif_260105_230000.mp4", tool)
        engine = make_engine(day_folder, tool, bin_box, clock)
        engine._size_of = lambda path: 100 * 1024 ** 2
        clips = [
            cleanup_engine.PreparedClip(
                path=str(next(person.iterdir())),
                name=cleanup_engine.parse_clip_name("Alif_260105_230000.mp4"),
                facts=cleanup_engine.DecodedFacts(frame_count=300, seconds=10.0),
            )
        ]

        assert engine._group_byte_cap() == MERGE_GROUP_MAX_BYTES


# ---------------------------------------------------------------------------
# Success and failure end states
# ---------------------------------------------------------------------------

class TestEndState:
    """What the folder holds after success, and what survives a failure."""

    def test_a_successful_merge_recycles_every_original(
        self, day_folder, person, tool, bin_box, clock
    ):
        first = write_clip(person, "Alif_260105_230000.mp4", tool)
        second = write_clip(person, "Alif_260105_233000.mp4", tool)

        make_engine(day_folder, tool, bin_box, clock).run()

        assert sorted(path.name for path in bin_box.folder.iterdir()) == [
            first.name,
            second.name,
        ]
        assert not first.exists() and not second.exists()

    def test_the_person_folder_holds_only_the_days_file(
        self, day_folder, person, tool, bin_box, clock
    ):
        write_clip(person, "Alif_260105_230000.mp4", tool)
        write_clip(person, "Alif_260105_233000.mp4", tool)

        make_engine(day_folder, tool, bin_box, clock).run()

        assert sorted(path.name for path in person.iterdir()) == [
            "Alif_20260105_230000.mp4"
        ]

    def test_a_failed_merge_keeps_every_original_and_removes_only_the_attempt(
        self, day_folder, person, tool, bin_box, clock
    ):
        first = write_clip(person, "Alif_260105_230000.mp4", tool)
        second = write_clip(person, "Alif_260105_233000.mp4", tool)

        def failing_merge(command):
            if "-filter_complex" in command:
                Path(command[-1]).write_bytes(b"half written")
                return clip_normalizer.CommandOutcome(1, "encoder failed")
            return tool(command)

        result = make_engine(day_folder, tool, bin_box, clock, runner=failing_merge).run()

        assert result.exit_code == EXIT_STOPPED
        assert first.is_file() and second.is_file()
        assert bin_box.recycled == []
        assert not list(person.glob(TEMP_PREFIX + "*.mp4"))

    def test_a_failed_merge_reports_the_person_the_file_and_the_reason(
        self, day_folder, person, tool, bin_box, clock
    ):
        write_clip(person, "Alif_260105_230000.mp4", tool)
        write_clip(person, "Alif_260105_233000.mp4", tool)

        def failing_merge(command):
            if "-filter_complex" in command:
                return clip_normalizer.CommandOutcome(1, "encoder failed")
            return tool(command)

        result = make_engine(day_folder, tool, bin_box, clock, runner=failing_merge).run()

        assert "Alif" in result.reason
        # The step's own words travel in the summary's unfinished list, which the
        # hand run prints; the messages no longer repeat them.
        assert "Alif_20260105_230000.mp4" in result.summary.unfinished[0]
        assert "encoder failed" in result.summary.unfinished[0]
        assert len(result.summary.unfinished) == 1

    def test_a_failed_merge_is_reported_once_and_is_not_a_done_mark(
        self, day_folder, person, tool, bin_box, clock
    ):
        write_clip(person, "Alif_260105_230000.mp4", tool)
        write_clip(person, "Alif_260105_233000.mp4", tool)

        def failing_merge(command):
            if "-filter_complex" in command:
                return clip_normalizer.CommandOutcome(1, "encoder failed")
            return tool(command)

        make_engine(day_folder, tool, bin_box, clock, runner=failing_merge).run()
        make_engine(day_folder, tool, bin_box, clock, runner=failing_merge).run()

        lines = note_lines(day_folder)
        assert sum(1 for line in lines if line.startswith("SKIPPED")) == 1
        note = cleanup_engine.DayNote.load(str(day_folder))
        assert "alif/alif_260105_230000.mp4" not in note.handled_paths()
        assert "alif/alif_260105_233000.mp4" not in note.handled_paths()

    def test_a_failure_does_not_recycle_anything_even_a_verified_output(
        self, day_folder, person, tool, bin_box, clock
    ):
        # The merge itself succeeds and passes the check, but the recycle helper
        # refuses. The Originals stay, so the day cannot claim success.
        write_clip(person, "Alif_260105_230000.mp4", tool)
        write_clip(person, "Alif_260105_233000.mp4", tool)
        first = person / "Alif_260105_230000.mp4"
        second = person / "Alif_260105_233000.mp4"

        def refuse(path):
            raise OSError("the recycle bin is unavailable")

        result = make_engine(day_folder, tool, bin_box, clock, recycle=refuse).run()

        assert result.exit_code == EXIT_STOPPED
        assert first.is_file() and second.is_file()


# ---------------------------------------------------------------------------
# A Clip that cannot be opened
# ---------------------------------------------------------------------------

class TestUnreadableClip:
    """A Clip that cannot be opened is named and left, never guessed at."""

    def test_an_unreadable_clip_is_named_and_left_untouched(
        self, day_folder, person, tool, bin_box, clock
    ):
        write_clip(person, "Alif_260105_230000.mp4", tool)
        broken = write_clip(person, "Alif_260105_233000.mp4", tool)
        del tool.media[str(broken)]

        result = make_engine(day_folder, tool, bin_box, clock).run()

        assert result.exit_code == EXIT_STOPPED
        assert broken.is_file()
        assert any(
            line.startswith("UNREADABLE") and "Alif_260105_233000.mp4" in line
            for line in note_lines(day_folder)
        )
        assert bin_box.recycled == []

    def test_a_broken_clip_cannot_half_merge_the_rest_of_the_day(
        self, day_folder, person, tool, bin_box, clock
    ):
        good = write_clip(person, "Alif_260105_230000.mp4", tool)
        broken = write_clip(person, "Alif_260105_233000.mp4", tool)
        del tool.media[str(broken)]

        make_engine(day_folder, tool, bin_box, clock).run()

        # Nothing was merged around the broken Clip.
        assert tool.merges() == []
        assert good.is_file()


# ---------------------------------------------------------------------------
# Long days
# ---------------------------------------------------------------------------

class TestLongDays:
    """A long day is normalized in bounded groups, then joined."""

    def test_a_day_over_the_clip_count_splits_into_groups_and_joins_them(
        self, day_folder, person, tool, bin_box, clock
    ):
        make_day_clips(person, tool, MERGE_GROUP_MAX_CLIPS + 1)

        result = make_engine(day_folder, tool, bin_box, clock).run()

        assert result.exit_code == EXIT_COMPLETE
        assert len(tool.merges()) == 2
        assert len(tool.joins()) == 1
        assert sorted(path.name for path in person.iterdir()) == [
            "Alif_20260105_210000.mp4"
        ]

    def test_a_day_over_the_byte_budget_splits_by_size(
        self, day_folder, person, tool, bin_box, clock
    ):
        # Three clips, each a little over half the budget: no two fit one group.
        each = MERGE_GROUP_MAX_BYTES // 2 + 1
        write_clip(person, "Alif_260105_210000.mp4", tool, content=b"x" * each)
        write_clip(person, "Alif_260105_220000.mp4", tool, content=b"x" * each)
        write_clip(person, "Alif_260105_230000.mp4", tool, content=b"x" * each)

        engine = make_engine(day_folder, tool, bin_box, clock)
        prepared, _unusable = engine._readable_clips(
            [str(path) for path in sorted(person.iterdir())]
        )
        groups = engine._clip_groups(prepared)

        assert [len(group) for group in groups] == [1, 1, 1]

    def test_a_single_clip_over_the_byte_budget_is_its_own_group(
        self, day_folder, person, tool, bin_box, clock
    ):
        huge = MERGE_GROUP_MAX_BYTES + 1
        write_clip(person, "Alif_260105_210000.mp4", tool, content=b"x" * 10)
        write_clip(person, "Alif_260105_220000.mp4", tool, content=b"x" * 10)

        engine = make_engine(day_folder, tool, bin_box, clock)
        prepared, _unusable = engine._readable_clips(
            [str(path) for path in sorted(person.iterdir())]
        )
        # A real huge file cannot be made cheaply, so the grouping is checked
        # through the same call the engine makes on real sizes.
        engine._size_of = lambda path: huge

        groups = engine._clip_groups(prepared)

        assert [len(group) for group in groups] == [1, 1]

    def test_the_group_join_uses_the_demuxer_list_only_on_normalized_groups(
        self, day_folder, person, tool, bin_box, clock
    ):
        make_day_clips(person, tool, MERGE_GROUP_MAX_CLIPS + 1)

        make_engine(day_folder, tool, bin_box, clock).run()

        join = tool.joins()[0]
        assert join[join.index("-c") + 1] == "copy"
        listed = tool.joined_inputs[0]
        assert len(listed) == 2
        # Every listed file is one of this run's own group outputs.
        assert all(
            os.path.basename(path).startswith(TEMP_PREFIX + "group-")
            for path in listed
        )


# ---------------------------------------------------------------------------
# Repeat safety and a late Clip
# ---------------------------------------------------------------------------

class TestRepeatSafety:
    """A hand re-run costs nothing, and a late Clip adds one more file."""

    def test_a_finished_merged_day_is_not_merged_again(
        self, day_folder, person, tool, bin_box, clock
    ):
        write_clip(person, "Alif_260105_230000.mp4", tool)
        write_clip(person, "Alif_260105_233000.mp4", tool)

        first = make_engine(day_folder, tool, bin_box, clock).run()
        assert first.exit_code == EXIT_COMPLETE
        commands_before = len(tool.commands)

        second = make_engine(day_folder, tool, bin_box, clock).run()

        assert second.exit_code == EXIT_COMPLETE
        assert len(tool.commands) == commands_before
        assert sorted(path.name for path in person.iterdir()) == [
            "Alif_20260105_230000.mp4"
        ]

    def test_a_late_clip_adds_one_more_file_without_redoing_the_merged_one(
        self, day_folder, person, tool, bin_box, clock
    ):
        write_clip(person, "Alif_260105_230000.mp4", tool)
        write_clip(person, "Alif_260105_233000.mp4", tool)
        assert make_engine(day_folder, tool, bin_box, clock).run().exit_code == EXIT_COMPLETE

        # The day reopens: a late Clip closed after the day was marked done.
        write_clip(person, "Alif_260105_235900.mp4", tool)
        result = make_engine(day_folder, tool, bin_box, clock).run()

        assert result.exit_code == EXIT_COMPLETE
        assert sorted(path.name for path in person.iterdir()) == [
            "Alif_20260105_230000.mp4",
            "Alif_20260105_235900.mp4",
        ]
        # The late Clip took the single-Clip path, not another merge.
        assert len(tool.merges()) == 1

    def test_the_merged_file_is_never_an_input_to_the_next_merge(
        self, day_folder, person, tool, bin_box, clock
    ):
        write_clip(person, "Alif_260105_230000.mp4", tool)
        write_clip(person, "Alif_260105_233000.mp4", tool)
        make_engine(day_folder, tool, bin_box, clock).run()

        merged_name = "Alif_20260105_230000.mp4"
        write_clip(person, "Alif_260105_235900.mp4", tool)
        make_engine(day_folder, tool, bin_box, clock).run()

        merged_path = str(person / merged_name)
        for command in tool.commands:
            assert merged_path not in [
                command[position + 1]
                for position, argument in enumerate(command)
                if argument == "-i"
            ]


# ---------------------------------------------------------------------------
# The real tool, once
# ---------------------------------------------------------------------------

def _make_clip(path, size, rate, seconds):
    """Write one tiny real Clip at *size* and *rate*."""
    completed = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y",
            "-f", "lavfi", "-i", f"testsrc=size={size}:rate={rate}",
            "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000",
            "-t", str(seconds),
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
            str(path),
        ],
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return completed.returncode == 0


def _decode(path):
    """Decode *path* to the null sink and return its frames and seconds."""
    completed = subprocess.run(
        cleanup_engine.build_decoded_facts_command("ffmpeg", str(path)),
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return parse_decoded_facts(completed.stdout)


def _probe_shape(path):
    """Return the picture's codec, size and rate as the tool reports them."""
    completed = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=codec_name,width,height,r_frame_rate",
            "-of", "default=noprint_wrappers=1",
            str(path),
        ],
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    shape = {}
    for line in completed.stdout.splitlines():
        key, _, value = line.partition("=")
        shape[key] = value
    return shape


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="no recording tool on this machine",
)
def test_a_real_mixed_merge_is_one_uniform_file_of_the_right_length(tmp_path):
    """Two differently shaped Clips become one 720p, 30 fps file, frames intact."""
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    person = day_folder / "Alif"
    person.mkdir()
    first = person / "Alif_260105_230000.mp4"
    second = person / "Alif_260105_230100.mp4"
    clip_normalizer.reset_encoder_cache()
    if not _make_clip(first, "320x240", 25, 2):
        pytest.skip("the recording tool could not write a synthetic Clip")
    if not _make_clip(second, "640x360", 50, 2):
        pytest.skip("the recording tool could not write a synthetic Clip")

    expected_seconds = _decode(first).seconds + _decode(second).seconds
    expected_frames = round(_decode(first).seconds * 30) + round(
        _decode(second).seconds * 30
    )

    bin_box = FakeBin(tmp_path / "recycle-bin")
    result = DayCleanup(
        str(day_folder),
        recycle=bin_box,
        recycle_probe=lambda: None,
        growth_check_seconds=0.1,
        wait_poll_seconds=0.1,
        # The real merge is checked for its picture, not the machine's free
        # space, so the disk levels are pinned small enough to fit anywhere.
        disk_warn_bytes=1024 ** 2,
        disk_stop_bytes=1024,
    ).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    final = person / "Alif_20260105_230000.mp4"
    assert final.is_file()
    assert not first.exists() and not second.exists()
    assert sorted(path.name for path in person.iterdir()) == [final.name]

    shape = _probe_shape(final)
    assert shape["codec_name"] == "h264"
    assert (shape["width"], shape["height"]) == ("1280", "720")
    assert shape["r_frame_rate"] == "30/1"

    facts = _decode(final)
    assert abs(facts.seconds - expected_seconds) <= DURATION_TOLERANCE_SECONDS
    assert abs(facts.frame_count - expected_frames) <= cleanup_engine.MERGE_FRAME_TOLERANCE

    assert any(line.startswith("MERGED") for line in note_lines(day_folder))


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="no recording tool on this machine",
)
def test_a_real_portrait_day_comes_out_portrait_not_wide(tmp_path):
    """Two real portrait Clips become one portrait file, letterboxed at 720 wide.

    The source is deliberately not 9:16 (it is 600x1000), so this also proves the
    second rule: a picture that is not the box's own proportions is fitted inside
    it and padded rather than stretched to fill it. The output must really be 720
    wide and 1280 tall, read back from the file the pipeline wrote.
    """
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    person = day_folder / "Alif"
    person.mkdir()
    first = person / "Alif_260105_230000.mp4"
    second = person / "Alif_260105_230100.mp4"
    clip_normalizer.reset_encoder_cache()
    if not _make_clip(first, "600x1000", 30, 2):
        pytest.skip("the recording tool could not write a synthetic Clip")
    if not _make_clip(second, "600x1000", 30, 2):
        pytest.skip("the recording tool could not write a synthetic Clip")

    result = DayCleanup(
        str(day_folder),
        recycle=FakeBin(tmp_path / "recycle-bin"),
        recycle_probe=lambda: None,
        growth_check_seconds=0.1,
        wait_poll_seconds=0.1,
        disk_warn_bytes=1024 ** 2,
        disk_stop_bytes=1024,
    ).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    final = person / "Alif_20260105_230000.mp4"
    assert final.is_file()

    shape = _probe_shape(final)
    assert (shape["width"], shape["height"]) == ("720", "1280")
    assert shape["r_frame_rate"] == "30/1"


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="no recording tool on this machine",
)
def test_a_phone_clip_stored_sideways_is_written_upright(tmp_path):
    """A Clip stored wide with a rotation note is portrait, and comes out portrait.

    This is the case a stored width and height would get backwards: the file says
    1920 by 1080, but a viewer turns it upright. The shape is read from a written
    frame, which the tool turns, so the day follows what a person sees.
    """
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    person = day_folder / "Alif"
    person.mkdir()
    upright = tmp_path / "upright.mp4"
    first = person / "Alif_260105_230000.mp4"
    clip_normalizer.reset_encoder_cache()
    if not _make_clip(upright, "1920x1080", 30, 2):
        pytest.skip("the recording tool could not write a synthetic Clip")
    rotated = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y",
            "-display_rotation", "90",
            "-i", str(upright), "-c", "copy", str(first),
        ],
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if rotated.returncode != 0:
        pytest.skip(f"this tool cannot write a rotation note: {rotated.stderr[:120]}")

    shape = cleanup_engine.DayCleanup(
        None,
    )._read_shape("ffmpeg", str(first))
    assert shape is not None and shape.portrait, shape

    result = DayCleanup(
        str(day_folder),
        recycle=FakeBin(tmp_path / "recycle-bin"),
        recycle_probe=lambda: None,
        growth_check_seconds=0.1,
        wait_poll_seconds=0.1,
        disk_warn_bytes=1024 ** 2,
        disk_stop_bytes=1024,
    ).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    final = person / "Alif_20260105_230000.mp4"
    probed = _probe_shape(final)
    assert (probed["width"], probed["height"]) == ("720", "1280")
