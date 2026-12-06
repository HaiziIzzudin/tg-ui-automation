"""Tests for the engine that cleans one Day Folder.

Every boundary is a fake: the recording tool is a scripted callable, the
capability probe answers on demand, the recycle bin is a folder that collects
what would have gone to it, free space is a fixed number, and the clock only
moves when the code asks to sleep. So no test starts a process, touches a real
recycle bin, or waits for real seconds.

The filesystems are real but tiny: one temporary folder per test, with a handful
of small files standing in for Clips. One test at the end starts the real tool
on a two-second synthetic Clip and skips with a clear message when the tool is
absent; it is the only test that spends time in a real encoder.
"""
import datetime
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

# Add the parent directory to sys.path so we can import cleanup_engine
sys.path.insert(0, str(Path(__file__).parent.parent))

import cleanup_engine
import clip_normalizer
from cleanup_engine import (
    DAY_NOTE_NAME,
    EXIT_BAD_INPUT,
    EXIT_COMPLETE,
    EXIT_STOPPED,
    TEMP_PREFIX,
    DayCleanup,
    DayNote,
    NoteError,
    NoteRecord,
    day_file_name,
    parse_clip_name,
    parse_decoded_facts,
    recording_day_from_folder_name,
)

# 2026-01-05 is a Monday. The Day Folder's date and the Clips' dates match it,
# so a test that fails does so for the reason it names.
DAY = datetime.date(2026, 1, 5)
DAY_FOLDER_NAME = "Clips-20260105"


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class FakeClock:
    """A clock that only moves when something sleeps.

    Every sleeping call runs the hooks installed on it, which is how a test says
    "the recorder wrote another chunk while the cleanup was waiting".
    """

    def __init__(self):
        self.now = 0.0
        self.on_sleep = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        for hook in list(self.on_sleep):
            hook()


class FakeRecordingTool:
    """Stands in for the recording tool: records commands, writes fake files.

    ``media`` maps a path to the ``(frames, seconds)`` the decode check will
    report for it. Writing a Clip's fixed copy copies those facts, exactly as a
    real remux carries the picture across. A merge or a group join adds the
    facts of the Clips that went into it, which is what a real uniform join
    does.
    """

    def __init__(self):
        self.commands = []
        self.media = {}

    def __call__(self, command):
        command = list(command)
        self.commands.append(command)

        if "-progress" in command:
            source = command[command.index("-i") + 1]
            facts = self.media.get(source)
            if facts is None:
                return clip_normalizer.CommandOutcome(1, "cannot open the input")
            frames, seconds = facts
            return clip_normalizer.CommandOutcome(
                0,
                f"frame={frames}\nout_time_us={int(seconds * 1_000_000)}\n"
                f"progress=end\n",
            )

        # The encoder trial encodes a few frames to the null sink and writes no
        # file. Only its exit status is an answer.
        if command[-1] == "-":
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
        if "-c:v" in command and command[command.index("-c:v") + 1] == "copy":
            content = b"fixed copy"
        elif "-filter_complex" in command:
            content = b"merged picture"
        else:
            content = b"joined groups"
        Path(output).write_bytes(content)
        self.media[output] = (frames, seconds)
        return clip_normalizer.CommandOutcome(0, "")

    def _sources_of(self, command):
        """Return the inputs a command reads, following a concat list if any."""
        inputs = [
            command[position + 1]
            for position, argument in enumerate(command)
            if argument == "-i"
        ]
        if not inputs:
            return None
        if "concat" in command:
            return self._listed(inputs[-1])
        return inputs

    def _listed(self, list_path):
        """Return the files named by a concat list."""
        sources = []
        try:
            text = Path(list_path).read_text(encoding="utf-8")
        except OSError:
            return None
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("file '"):
                sources.append(stripped[len("file '"):-1].replace("/", os.sep))
        return sources

    def single_clip_commands(self):
        """Return the commands that close a Clip (everything but the decodes)."""
        return [command for command in self.commands if "-progress" not in command]

    def merge_commands(self):
        """Return the commands that join a normalized group with the filter."""
        return [
            command
            for command in self.commands
            if "-filter_complex" in command and "concat" in " ".join(command)
        ]

    def group_join_commands(self):
        """Return the commands that join whole groups with the demuxer list."""
        return [
            command
            for command in self.commands
            if "-f" in command
            and command[command.index("-f") + 1] == "concat"
        ]


class FakeBin:
    """A recycle bin that is really just a folder beside the day."""

    def __init__(self):
        self.recycled = []

    def __call__(self, path: str) -> None:
        self.recycled.append(path)
        os.remove(path)


class FakeDrive:
    """Free space a test can raise or lower at a named moment.

    ``free`` is the number the engine reads; ``reads`` keeps every answer so a
    test can prove how many times the drive was asked. The bin is a real folder
    here, so a test can watch a recycled Original keep its bytes: the engine
    never counts the bin's room as free.
    """

    def __init__(self, free):
        self.free = free
        self.reads = []

    def __call__(self, folder: str) -> int:
        self.reads.append(self.free)
        return self.free


def tool_failing_close_when_full(tool, drive, free_when_full, only_for=None):
    """Wrap the fake tool so its first real write fills the drive and fails.

    The write puts a half-written file on disk, then the drive drops below its
    floor and the tool reports a failure, exactly as a real encoder does when
    the disk it writes to runs out mid-file. Every other command is answered by
    the ordinary fake, so the decode checks and the encoder trial still work.
    ``only_for`` limits the fill to commands writing into that folder, which is
    how a test lets one person finish before the next one hits the full drive.
    """
    original = tool.__call__

    def run(command):
        writing = "-progress" not in command and command[-1] != "-"
        if writing and (only_for is None or os.path.dirname(command[-1]) == only_for):
            Path(command[-1]).write_bytes(b"half written")
            drive.free = free_when_full
            return clip_normalizer.CommandOutcome(1, "no space left on device")
        return original(command)

    return run


class Settings:
    """One ready answer from the capability probe."""

    ready = True
    identity = "ffmpeg test build"
    encoder = None
    reason = "the recording tool 'ffmpeg' is ready."


class NotReady:
    """One refusal from the capability probe."""

    ready = False
    identity = ""
    encoder = None
    reason = "the recording tool 'ffmpeg' could not be started."


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------

@pytest.fixture
def day_folder(tmp_path):
    """An empty Day Folder inside its own save folder."""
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


def make_engine(
    day_folder,
    tool,
    bin_folder,
    clock,
    *,
    capability=None,
    recycle_problem=None,
    free_bytes=10 ** 13,
    free_space=None,
    runner=None,
    max_wait_seconds=60.0,
    wait_poll_seconds=15.0,
    disk_warn_bytes=cleanup_engine.DISK_WARN_BYTES,
    disk_stop_bytes=cleanup_engine.DISK_STOP_BYTES,
):
    """Build the engine with every boundary faked.

    ``growth_check_seconds`` is zero so a test never waits: the fake clock's
    sleep hooks still run, which is what makes a file "grow" during the check.
    ``free_space`` replaces the fixed ``free_bytes`` number when a test needs the
    drive to change between reads, as a mid-run fill does, and ``runner`` wraps
    the fake tool when a test needs a write to fail halfway.
    """
    reader = free_space if free_space is not None else (lambda folder: free_bytes)
    return DayCleanup(
        str(day_folder),
        tool_path="ffmpeg",
        runner=runner or tool,
        capability_probe=lambda: capability or Settings(),
        recycle=FakeBin() if bin_folder is None else _bin_writer(bin_folder),
        recycle_probe=lambda: recycle_problem,
        free_space_bytes=reader,
        clock=clock.monotonic,
        sleep=clock.sleep,
        max_wait_seconds=max_wait_seconds,
        wait_poll_seconds=wait_poll_seconds,
        growth_check_seconds=0.0,
        disk_warn_bytes=disk_warn_bytes,
        disk_stop_bytes=disk_stop_bytes,
    )


def _bin_writer(bin_folder):
    """Return a recycle callable that moves the file into *bin_folder*."""

    def recycle(path: str) -> None:
        shutil.move(path, os.path.join(str(bin_folder), os.path.basename(path)))

    return recycle


def write_clip(
    folder,
    name,
    tool=None,
    frames=300,
    seconds=10.0,
    content=b"clip bytes",
):
    """Write a tiny real file and, when asked, teach the fake tool its facts."""
    path = Path(folder) / name
    path.write_bytes(content)
    if tool is not None:
        tool.media[str(path)] = (frames, seconds)
    return path


def note_lines(day_folder):
    """Return the day note's lines, or an empty list when there is no note."""
    path = Path(day_folder) / DAY_NOTE_NAME
    if not path.is_file():
        return []
    return path.read_text(encoding="utf-8").splitlines()


def summary_payloads(day_folder):
    """Return the machine-readable payload of every SUMMARY line in the note.

    The note's summary is a block now: one ``key=value`` line followed by the
    sentences a human reads. Only the payload lines carry ``=``, so they are the
    ones a test counts when it asks whether the block doubled up.
    """
    return [
        line[len("SUMMARY   "):]
        for line in note_lines(day_folder)
        if line.startswith("SUMMARY") and "=" in line
    ]


def summary_block(day_folder):
    """Return the summary sentences the note holds, in note order."""
    return [
        line[len("SUMMARY   "):]
        for line in note_lines(day_folder)
        if line.startswith("SUMMARY") and "=" not in line
    ]


def snapshot(folder):
    """Return every path and size under *folder*, for "nothing changed" checks."""
    found = {}
    for root, _folders, names in os.walk(str(folder)):
        for name in names:
            path = os.path.join(root, name)
            found[os.path.relpath(path, str(folder))] = os.path.getsize(path)
    return found


# ---------------------------------------------------------------------------
# Clip names
# ---------------------------------------------------------------------------

class TestClipNames:
    """The two shapes the engine must read, and the day-file shape it writes."""

    def test_a_new_shape_names_the_person_the_day_and_the_clock(self):
        name = parse_clip_name("Alif_Naim_20260105_231500.mp4")
        assert name.person == "Alif_Naim"
        assert name.date == DAY
        assert name.time == datetime.time(23, 15, 0)

    def test_an_old_two_digit_year_is_expanded(self):
        name = parse_clip_name("Alif_260105_231500.mp4")
        assert name.date == DAY

    def test_a_top_level_clip_has_no_person(self):
        name = parse_clip_name("20260105_231500.mp4")
        assert name.person == ""

    def test_a_name_that_fits_neither_shape_is_not_a_clip(self):
        assert parse_clip_name("notes.txt") is None
        assert parse_clip_name("Alif_20260105.mp4") is None
        assert parse_clip_name("Alif_20261305_231500.mp4") is None

    def test_the_reading_of_a_name_is_the_one_the_one_off_move_also_uses(self):
        # One reader, not two: the cleanup and the move must never disagree
        # about which files are Clips.
        import clip_names

        assert cleanup_engine.parse_clip_name is clip_names.read_clip_name

    def test_a_name_containing_an_underscore_keeps_all_of_it(self):
        assert parse_clip_name("a_b_c_20260105_231500.mp4").person == "a_b_c"

    def test_the_day_file_keeps_the_clock_of_its_own_clip(self):
        clip = parse_clip_name("Alif_260105_231500.mp4")
        assert day_file_name("Alif", clip) == "Alif_20260105_231500.mp4"

    def test_the_day_folder_date_is_read_from_the_name(self):
        assert recording_day_from_folder_name("Clips-20260105") == DAY
        assert recording_day_from_folder_name("20260105") == DAY
        assert recording_day_from_folder_name("Clips-20260231") is None
        assert recording_day_from_folder_name("Clips") is None

    def test_a_progress_report_gives_the_frame_count_and_length(self):
        facts = parse_decoded_facts(
            "frame=10\nout_time_us=1000000\nframe=300\nout_time_us=10000000\n"
        )
        assert facts.frame_count == 300
        assert facts.seconds == 10.0

    def test_a_progress_report_without_frames_is_no_answer(self):
        assert parse_decoded_facts("progress=end\n") is None


# ---------------------------------------------------------------------------
# The day note
# ---------------------------------------------------------------------------

class TestDayNote:
    """The note's line shape, its resume rule, and its refusal to guess."""

    def test_each_record_is_one_line_in_the_shared_shape(self, tmp_path):
        note = DayNote(str(tmp_path / DAY_NOTE_NAME))
        note.append(NoteRecord(cleanup_engine.NOTE_FIXED, "Alif/x.mp4", "single-clip"))
        note.append(NoteRecord(cleanup_engine.NOTE_RECYCLED, "Alif/p.mp4"))
        note.append(NoteRecord(cleanup_engine.NOTE_SUMMARY, detail="day=2026-01-05"))
        note.append(NoteRecord(cleanup_engine.NOTE_COMPLETE, detail="2026-01-06T04:00:00"))

        lines = (tmp_path / DAY_NOTE_NAME).read_text(encoding="utf-8").splitlines()
        assert lines[0] == "FIXED     Alif/x.mp4  single-clip"
        assert lines[1] == "RECYCLED  Alif/p.mp4"
        assert lines[2] == "SUMMARY   day=2026-01-05"
        assert lines[3] == "COMPLETE  2026-01-06T04:00:00"

    def test_a_note_without_the_complete_line_is_unfinished(self, tmp_path):
        path = tmp_path / DAY_NOTE_NAME
        path.write_text("FIXED     Alif/x.mp4  single-clip\n", encoding="utf-8")
        assert DayNote.load(str(tmp_path)).complete is False

    def test_a_note_with_the_complete_line_is_finished(self, tmp_path):
        path = tmp_path / DAY_NOTE_NAME
        path.write_text("COMPLETE  2026-01-06T04:00:00\n", encoding="utf-8")
        assert DayNote.load(str(tmp_path)).complete is True

    def test_a_hand_edited_note_is_refused_not_guessed(self, tmp_path):
        path = tmp_path / DAY_NOTE_NAME
        path.write_text("what is this line\n", encoding="utf-8")
        with pytest.raises(NoteError):
            DayNote.load(str(tmp_path))

    def test_a_handled_file_is_remembered_without_case(self, tmp_path):
        note = DayNote(str(tmp_path / DAY_NOTE_NAME))
        note.append(NoteRecord(cleanup_engine.NOTE_FIXED, "Alif/X.mp4"))
        assert "alif/x.mp4" in note.handled_paths()


# ---------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------

class TestPreflight:
    """Refuse before touching anything, with one message naming the setting."""

    def test_a_missing_recording_tool_stops_the_run_and_changes_nothing(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_20260105_100000.mp4", tool)
        before = snapshot(day_folder)

        engine = make_engine(day_folder, tool, bin_folder, clock, capability=NotReady())
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        assert snapshot(day_folder) == before
        assert note_lines(day_folder) == []
        assert "STREAMS_FFMPEG_PATH" in result.messages[0]
        assert any("recording tool" in message for message in result.messages)

    def test_a_missing_recycle_helper_stops_the_run_and_names_it(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_20260105_100000.mp4", tool)
        before = snapshot(day_folder)

        engine = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            recycle_problem=(
                "the recycle helper 'send2trash' cannot be loaded (not installed)."
            ),
        )
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        assert snapshot(day_folder) == before
        assert any("send2trash" in message for message in result.messages)

    def test_a_day_folder_that_refuses_a_probe_file_stops_the_run(
        self, day_folder, tool, bin_folder, clock
    ):
        # A folder where the probe name is already taken by a directory cannot
        # accept the probe file, which is this test's stand-in for a folder the
        # account may not write into.
        (day_folder / cleanup_engine.WRITE_PROBE_NAME).mkdir()

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        assert any("does not accept creating, renaming" in m for m in result.messages)

    def test_the_capability_of_the_tool_is_probed_not_its_version(
        self, day_folder, tool, bin_folder, clock
    ):
        asked = []

        def probe():
            asked.append(True)
            return Settings()

        engine = DayCleanup(
            str(day_folder),
            runner=tool,
            capability_probe=probe,
            recycle=_bin_writer(bin_folder),
            recycle_probe=lambda: None,
            free_space_bytes=lambda folder: 10 ** 13,
            clock=clock.monotonic,
            sleep=clock.sleep,
            growth_check_seconds=0.0,
        )
        assert engine.check_readiness().ready is True
        assert asked == [True]

    def test_the_check_reports_readiness_without_changing_anything(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_20260105_100000.mp4", tool)
        before = snapshot(day_folder)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        readiness = engine.check_readiness()

        assert readiness.ready is True
        assert len(readiness.lines) == 3
        assert snapshot(day_folder) == before
        assert tool.commands == []
        assert note_lines(day_folder) == []

    def test_the_check_says_so_when_no_folder_was_given(
        self, tool, bin_folder, clock
    ):
        engine = DayCleanup(
            None,
            runner=tool,
            capability_probe=lambda: Settings(),
            recycle=_bin_writer(bin_folder),
            recycle_probe=lambda: None,
            clock=clock.monotonic,
            sleep=clock.sleep,
            growth_check_seconds=0.0,
        )
        readiness = engine.check_readiness()

        assert readiness.ready is True
        assert any("not checked" in line for line in readiness.lines)


# ---------------------------------------------------------------------------
# Still-growing files
# ---------------------------------------------------------------------------

class TestStillGrowing:
    """A growing file is never touched, and a recording person is waited for."""

    def test_a_growing_file_anywhere_but_a_person_folder_is_refused(
        self, day_folder, tool, bin_folder, clock
    ):
        growing = write_clip(day_folder, "20260105_100000.mp4", tool)
        clock.on_sleep.append(lambda: growing.write_bytes(growing.read_bytes() + b"x"))

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        assert any("still growing" in message for message in result.messages)
        assert note_lines(day_folder) == []
        # The record itself was never read, renamed, or removed.
        assert growing.is_file()
        assert tool.commands == []

    def test_a_person_who_is_still_recording_is_waited_for_then_handled(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        growing = write_clip(person, "Alif_260105_100000.mp4", tool)

        # The file grows during the first sleep, then settles: the person closes
        # the Clip and the cleanup carries on inside its own process.
        def grow_once():
            if not grow_once.done:
                grow_once.done = True
                growing.write_bytes(growing.read_bytes() + b"x")

        grow_once.done = False
        clock.on_sleep.append(grow_once)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        assert not growing.exists()
        assert (person / "Alif_20260105_100000.mp4").is_file()

    def test_the_wait_is_bounded_and_leaves_the_day_unfinished(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        growing = write_clip(person, "Alif_260105_100000.mp4", tool)
        clock.on_sleep.append(lambda: growing.write_bytes(growing.read_bytes() + b"x"))

        engine = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            max_wait_seconds=60.0,
            wait_poll_seconds=15.0,
        )
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        assert any("still recording after 60 seconds" in message for message in result.messages)
        assert "Day complete:   NO" in result.ending_line()
        assert note_lines(day_folder) == []
        assert growing.exists()
        # Four polls of fifteen seconds is the wait this run was given.
        assert clock.now == 60.0


# ---------------------------------------------------------------------------
# The single-Clip day
# ---------------------------------------------------------------------------

class TestSingleClipDay:
    """One Clip closes, gets the sound treatment, and keeps the day-file name."""

    def test_a_one_clip_day_ends_with_the_day_file_name(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_231500.mp4", tool)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        assert not source.exists()
        final = person / "Alif_20260105_231500.mp4"
        assert final.is_file()
        assert result.summary.fixed == 1
        assert result.summary.recycled == 1
        assert result.summary.complete is True

    def test_a_clip_that_already_carries_the_day_file_name_is_still_replaced(
        self, day_folder, tool, bin_folder, clock
    ):
        # The recorder now writes four-digit years, so an Original can already
        # carry the day-file name. The temporary-name-then-rename rule has to
        # cope with the final name being the source's own name: the Original
        # must still reach the recycle bin and the fixed copy must take its
        # place.
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_20260105_231500.mp4", tool)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        assert (bin_folder / source.name).read_bytes() == b"clip bytes"
        final = person / "Alif_20260105_231500.mp4"
        assert final.is_file()
        assert final.read_bytes() == b"fixed copy"

    def test_a_completed_day_stamps_its_complete_line_from_the_injected_clock(
        self, day_folder, tool, bin_folder
    ):
        # The COMPLETE line's timestamp is the one place a run records "when".
        # It comes from the injected wall clock, so a test never depends on the
        # machine's real time and the boundary stays where the module says it is.
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)
        frozen = datetime.datetime(2026, 1, 6, 4, 0, 0)
        engine = make_engine(day_folder, tool, bin_folder, FakeClock())
        engine._wall_clock = lambda: frozen

        engine.run()

        complete = [
            line for line in note_lines(day_folder) if line.startswith("COMPLETE")
        ]
        assert complete == ["COMPLETE  " + frozen.isoformat(timespec="seconds")]

    def test_the_picture_is_copied_and_only_the_sound_is_treated(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        engine.run()

        closing = tool.single_clip_commands()
        assert len(closing) == 1
        command = closing[0]
        assert command[command.index("-c:v") + 1] == "copy"
        assert "-af" in command
        assert clip_normalizer.AUDIO_NORMALIZER in command

    def test_the_output_is_written_under_a_temporary_name_and_verified(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        engine.run()

        closing = tool.single_clip_commands()[0]
        output = closing[-1]
        assert os.path.basename(output).startswith(TEMP_PREFIX)
        # The decode check read both the Original and the fixed copy.
        assert len(tool.commands) == 3

    def test_a_fixed_copy_that_loses_frames_keeps_the_original(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_231500.mp4", tool, frames=300)
        original_call = tool.__call__

        # Copy the facts wrongly after writing, as a broken join would.
        def lose_frames(command):
            outcome = original_call(command)
            if "-progress" not in command and outcome.return_code == 0:
                tool.media[command[-1]] = (250, 10.0)
            return outcome

        engine = DayCleanup(
            str(day_folder),
            runner=lose_frames,
            capability_probe=lambda: Settings(),
            recycle=_bin_writer(bin_folder),
            recycle_probe=lambda: None,
            free_space_bytes=lambda folder: 10 ** 13,
            clock=clock.monotonic,
            sleep=clock.sleep,
            growth_check_seconds=0.0,
        )
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        assert source.is_file()
        assert note_lines(day_folder)[0].startswith("UNREADABLE")
        assert not list(person.glob(TEMP_PREFIX + "*"))

    def test_a_failed_close_removes_only_the_half_written_output(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_231500.mp4", tool)

        def failing_close(command):
            if "-progress" not in command:
                return clip_normalizer.CommandOutcome(1, "encoder failed")
            return tool(command)

        engine = DayCleanup(
            str(day_folder),
            runner=failing_close,
            capability_probe=lambda: Settings(),
            recycle=lambda path: (_ for _ in ()).throw(AssertionError("recycled")),
            recycle_probe=lambda: None,
            free_space_bytes=lambda folder: 10 ** 13,
            clock=clock.monotonic,
            sleep=clock.sleep,
            growth_check_seconds=0.0,
        )
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        assert source.is_file()
        assert not list(person.glob(TEMP_PREFIX + "*"))

    def test_a_person_with_several_clips_ends_with_one_merged_file(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        first = write_clip(person, "Alif_260105_230000.mp4", tool)
        second = write_clip(person, "Alif_260105_233000.mp4", tool)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        assert not first.exists() and not second.exists()
        assert sorted(path.name for path in person.iterdir()) == [
            "Alif_20260105_230000.mp4"
        ]
        assert result.summary.merged == 1
        assert result.summary.recycled == 2
        lines = note_lines(day_folder)
        assert any(line.startswith("MERGED") for line in lines)
        assert not any(line.startswith("RECYCLED  Alif/Alif_20260105") for line in lines)

    def test_a_clip_that_is_not_a_clip_name_is_left_alone(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        stray = person / "a note from me.txt"
        stray.write_text("hello", encoding="utf-8")

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        assert stray.is_file()
        assert any(line.startswith("UNREADABLE") for line in note_lines(day_folder))


# ---------------------------------------------------------------------------
# Repeat safety
# ---------------------------------------------------------------------------

class TestRepeatSafety:
    """A resumed folder continues where it stopped; a listed file is skipped."""

    def test_a_finished_day_is_not_cleaned_again(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        first = make_engine(day_folder, tool, bin_folder, clock).run()
        assert first.exit_code == EXIT_COMPLETE
        before = snapshot(day_folder)
        commands_before = len(tool.commands)

        second = make_engine(day_folder, tool, bin_folder, clock).run()

        assert second.exit_code == EXIT_COMPLETE
        assert snapshot(day_folder) == before
        assert len(tool.commands) == commands_before

    def test_a_folder_without_the_complete_line_is_resumed_not_restarted(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        # The first run's own end state, minus the day-complete line: the day
        # file is there, the Original is gone, and the note says so.
        day_file = person / "Alif_20260105_231500.mp4"
        day_file.write_bytes(b"already fixed")
        tool.media[str(day_file)] = (300, 10.0)
        (day_folder / DAY_NOTE_NAME).write_text(
            "FIXED     Alif/Alif_20260105_231500.mp4  single-clip\n"
            "RECYCLED  Alif/Alif_260105_231500.mp4\n",
            encoding="utf-8",
        )
        person.joinpath("Alif_20260105_231500.mp4").rename(day_file) if False else None

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        assert tool.commands == []
        lines = note_lines(day_folder)
        assert lines[-1].startswith("COMPLETE")
        assert sum(1 for line in lines if line.startswith("FIXED")) == 1

    def test_a_file_already_listed_is_skipped(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_20260105_231500.mp4", tool)
        (day_folder / DAY_NOTE_NAME).write_text(
            "FIXED     Alif/Alif_20260105_231500.mp4  single-clip\n"
            "RECYCLED  Alif/Alif_260105_231500.mp4\n"
            "COMPLETE  2026-01-06T04:00:00\n",
            encoding="utf-8",
        )

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        # The one Clip on disk is listed, so nothing is fixed a second time.
        assert result.exit_code == EXIT_COMPLETE
        assert tool.commands == []
        assert sum(
            1 for line in note_lines(day_folder) if line.startswith("FIXED")
        ) == 1

    def test_a_late_clip_reopens_the_day_and_adds_one_more_file(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        # The earlier run finished the 22:59 Clip; a late 23:30 Clip closed
        # after the day was marked complete.
        write_clip(person, "Alif_260105_233000.mp4", tool)
        (day_folder / DAY_NOTE_NAME).write_text(
            "FIXED     Alif/Alif_20260105_225900.mp4  single-clip\n"
            "RECYCLED  Alif/Alif_260105_225900.mp4\n"
            "SUMMARY   day=2026-01-05 people=1 fixed=1 merged=0 recycled=1 skipped=0 screen-clips=0\n"
            "COMPLETE  2026-01-06T04:00:00\n",
            encoding="utf-8",
        )

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        assert len(tool.single_clip_commands()) == 1
        assert (person / "Alif_20260105_233000.mp4").is_file()
        lines = note_lines(day_folder)
        assert sum(1 for line in lines if line.startswith("COMPLETE")) == 1
        assert lines[-1].startswith("COMPLETE")
        # The reopened day replaces the old summary block; one payload line
        # remains, and the block never doubles up.
        payloads = summary_payloads(day_folder)
        assert len(payloads) == 1
        assert "fixed=2" in payloads[0]

    def test_a_failed_fix_is_not_a_done_mark_so_a_later_run_retries_it(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_231500.mp4", tool)

        def failing_close(command):
            if "-progress" not in command:
                return clip_normalizer.CommandOutcome(1, "encoder failed")
            return tool(command)

        failing = DayCleanup(
            str(day_folder),
            runner=failing_close,
            capability_probe=lambda: Settings(),
            recycle=_bin_writer(bin_folder),
            recycle_probe=lambda: None,
            free_space_bytes=lambda folder: 10 ** 13,
            clock=clock.monotonic,
            sleep=clock.sleep,
            growth_check_seconds=0.0,
        )
        assert failing.run().exit_code == EXIT_STOPPED
        assert source.is_file()

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE
        assert (person / "Alif_20260105_231500.mp4").is_file()
        assert sum(
            1 for line in note_lines(day_folder) if line.startswith("UNREADABLE")
        ) == 1

    def test_a_leftover_scratch_from_a_dead_run_is_swept(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)
        leftover = person / (TEMP_PREFIX + "old.mp4")
        leftover.write_bytes(b"half written")
        old = time.time() - 7200
        os.utime(str(leftover), (old, old))

        engine = make_engine(day_folder, tool, bin_folder, clock)
        engine.run()

        assert not leftover.exists()

    def test_a_fresh_temporary_file_is_not_swept(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)
        fresh = person / (TEMP_PREFIX + "other-run.mp4")
        fresh.write_bytes(b"another run is writing this")

        engine = make_engine(day_folder, tool, bin_folder, clock)
        engine.run()

        assert fresh.is_file()


    def test_a_merged_person_marks_every_original_recycled_and_the_file_merged(
        self, day_folder, tool, bin_folder, clock
    ):
        # Every Original is a done mark, so a second run has nothing to pick up;
        # the Merged Clip is also a done mark, so it is never an input again.
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_230000.mp4", tool)
        write_clip(person, "Alif_260105_233000.mp4", tool)

        make_engine(day_folder, tool, bin_folder, clock).run()

        note = cleanup_engine.DayNote.load(str(day_folder))
        handled = note.handled_paths()
        assert "alif/alif_260105_230000.mp4" in handled
        assert "alif/alif_260105_233000.mp4" in handled
        assert "alif/alif_20260105_230000.mp4" in handled
        assert note.count(cleanup_engine.NOTE_MERGED) == 1
        assert note.count(cleanup_engine.NOTE_RECYCLED) == 2
        assert note.count(cleanup_engine.NOTE_SKIPPED) == 0


    def test_a_refused_run_leaves_a_finished_note_finished(
        self, day_folder, tool, bin_folder, clock
    ):
        # A growing screen Clip at the top level makes the run refuse before any
        # work, even though a person's Clip is waiting. A finished note must
        # survive that refusal word for word.
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_233000.mp4", tool)
        growing = write_clip(day_folder, "20260105_234000.mp4", tool)
        (day_folder / DAY_NOTE_NAME).write_text(
            "FIXED     Alif/Alif_20260105_225900.mp4  single-clip\n"
            "COMPLETE  2026-01-06T04:00:00\n",
            encoding="utf-8",
        )
        before = note_lines(day_folder)
        clock.on_sleep.append(
            lambda: growing.write_bytes(growing.read_bytes() + b"x")
        )

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        assert note_lines(day_folder) == before


# ---------------------------------------------------------------------------
# Screen Clips and the summary
# ---------------------------------------------------------------------------

class TestScreenClipsAndSummary:
    """Top-level Clips are counted once and never touched."""

    def test_screen_clips_get_one_count_line_and_are_left_alone(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)
        screen = write_clip(day_folder, "20260105_230000.mp4", tool)
        nameless = write_clip(day_folder, "260105_231000.mp4", tool)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        assert screen.is_file() and nameless.is_file()
        assert result.summary.screen_clips == 2
        assert not any(
            str(screen) == command[command.index("-i") + 1]
            for command in tool.commands
        )

    def test_the_note_and_its_summary_are_never_counted_as_clips(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.summary.screen_clips == 0
        payloads = summary_payloads(day_folder)
        assert len(payloads) == 1
        assert "screen-clips=0" in payloads[0]

    def test_an_existing_note_is_not_counted_as_a_screen_clip(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)
        screen = write_clip(day_folder, "20260105_230000.mp4", tool)
        (day_folder / DAY_NOTE_NAME).write_text(
            "UNREADABLE  something.mp4 not a Clip\n", encoding="utf-8"
        )

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        # One real screen Clip at the top level; the note is not another.
        assert result.summary.screen_clips == 1
        assert screen.is_file()

    def test_no_process_is_scanned_for(self):
        # The recording guard is the note plus two size reads; a process scan is
        # deliberately absent, so this module must not reach for one.
        source = Path(cleanup_engine.__file__).read_text(encoding="utf-8")
        for word in ("psutil", "tasklist", "WMIC", "process_iter"):
            assert word not in source

    def test_the_summary_names_the_day_and_counts_what_happened(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        payload = result.summary.payload()
        assert "day=2026-01-05" in payload
        assert "people=1" in payload
        assert "fixed=1" in payload
        assert "recycled=1" in payload
        assert "screen-clips=0" in payload

    def test_the_person_folder_holds_only_the_days_file(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        engine.run()

        assert sorted(path.name for path in person.iterdir()) == [
            "Alif_20260105_231500.mp4"
        ]

    def test_an_empty_person_folder_is_not_deleted(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        assert person.is_dir()


# ---------------------------------------------------------------------------
# The report: the summary block in the note
# ---------------------------------------------------------------------------

class TestTheSummaryBlock:
    """The note keeps a summary block a human and a script can both read."""

    def test_the_block_carries_every_item_the_ticket_lists(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)
        write_clip(day_folder, "20260105_230000.mp4", tool, frames=300)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()
        assert result.exit_code == EXIT_COMPLETE

        block = " ".join(summary_block(day_folder))
        assert "Day:            2026-01-05" in block
        assert "People:         1" in block
        assert "Files fixed:    1" in block
        assert "Files merged:   0" in block
        assert "Files recycled: 1" in block
        assert "Files skipped:  0" in block
        assert "screen Clips left untouched: 1" in block
        assert "Day complete:   yes" in block
        assert cleanup_engine.ACCEPTED_LIMIT in block

    def test_the_block_starts_with_one_machine_readable_payload_line(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        make_engine(day_folder, tool, bin_folder, clock).run()

        payloads = summary_payloads(day_folder)
        assert len(payloads) == 1
        payload = payloads[0]
        assert "day=2026-01-05" in payload
        assert "people=1" in payload
        assert "fixed=1" in payload
        assert "recycled=1" in payload
        assert "complete=yes" in payload

    def test_the_block_sits_before_the_complete_line_in_the_note(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        make_engine(day_folder, tool, bin_folder, clock).run()

        lines = note_lines(day_folder)
        last_summary = max(
            index for index, line in enumerate(lines) if line.startswith("SUMMARY")
        )
        complete = next(
            index for index, line in enumerate(lines) if line.startswith("COMPLETE")
        )
        assert last_summary < complete

    def test_a_skipped_merge_states_the_reason_in_the_block(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_230000.mp4", tool)
        write_clip(person, "Alif_260105_233000.mp4", tool)

        original = tool.__call__

        def lose_frames(command):
            outcome = original(command)
            if "-filter_complex" in command and outcome.return_code == 0:
                tool.media[command[-1]] = (100, 5.0)
            return outcome

        engine = make_engine(
            day_folder, tool, bin_folder, clock, runner=lose_frames
        )
        result = engine.run()
        assert result.exit_code == EXIT_STOPPED

        block = " ".join(summary_block(day_folder))
        assert "Files skipped:  1" in block
        # The reason is quoted, not summarised: a human sees what to look at.
        assert "seconds long where the Clips add up to" in block
        assert "Day complete:   NO" in block

    def test_every_file_left_behind_is_named_with_its_reason(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        stray = person / "a note from me.txt"
        stray.write_text("hello", encoding="utf-8")
        write_clip(person, "Alif_260105_231500.mp4", tool)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        engine.run()

        block = summary_block(day_folder)
        left = [line for line in block if line.startswith("Left behind:")]
        assert any(
            "a note from me.txt" in line and "no Clip shape" in line for line in left
        )

    def test_a_finished_day_leaves_nothing_to_name(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        make_engine(day_folder, tool, bin_folder, clock).run()

        block = summary_block(day_folder)
        assert not any(line.startswith("Left behind:") for line in block)

    def test_a_tight_day_keeps_the_recycle_bin_reminder_in_the_block(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool, content=b"x" * 600)

        drive = FakeDrive(10 ** 13)
        original = tool.__call__

        def drain(command):
            outcome = original(command)
            if "-progress" not in command and command[-1] != "-":
                drive.free = 5
            return outcome

        engine = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            free_space=drive,
            runner=drain,
            disk_warn_bytes=1_000,
            disk_stop_bytes=100,
        )
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        block = " ".join(summary_block(day_folder))
        assert cleanup_engine.EMPTY_RECYCLE_BIN_REMINDER in block

    def test_a_roomy_day_keeps_no_reminder_in_the_block(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        make_engine(day_folder, tool, bin_folder, clock).run()

        block = " ".join(summary_block(day_folder))
        assert cleanup_engine.EMPTY_RECYCLE_BIN_REMINDER not in block

    def test_the_accepted_limit_is_stated_in_the_block(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        make_engine(day_folder, tool, bin_folder, clock).run()

        block = " ".join(summary_block(day_folder))
        assert "A Clip always ends where the recorder died" in block
        assert "nothing after that moment exists" in block

    def test_a_reopened_day_that_then_stops_keeps_one_honest_block(
        self, day_folder, tool, bin_folder, clock
    ):
        # A completed day, then a late Clip arrives and its close fails. The old
        # block went with the reopen, so the run must leave exactly one block,
        # saying the day is unfinished.
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_233000.mp4", tool)
        (day_folder / DAY_NOTE_NAME).write_text(
            "FIXED     Alif/Alif_20260105_225900.mp4  single-clip\n"
            "RECYCLED  Alif/Alif_260105_225900.mp4\n"
            "SUMMARY   day=2026-01-05 people=1 fixed=1 merged=0 recycled=1 skipped=0 screen-clips=0 complete=yes\n"
            "COMPLETE  2026-01-06T04:00:00\n",
            encoding="utf-8",
        )

        def failing_close(command):
            if "-progress" not in command:
                return clip_normalizer.CommandOutcome(1, "encoder failed")
            return tool(command)

        engine = make_engine(
            day_folder, tool, bin_folder, clock, runner=failing_close
        )
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        payloads = summary_payloads(day_folder)
        assert len(payloads) == 1
        assert "complete=no" in payloads[0]
        assert "fixed=1" in payloads[0]
        assert not any(
            line.startswith("COMPLETE") for line in note_lines(day_folder)
        )

    def test_the_screen_clip_count_is_on_the_blocks_count_line_only(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)
        write_clip(day_folder, "20260105_230000.mp4", tool)
        write_clip(day_folder, "260105_231000.mp4", tool)

        make_engine(day_folder, tool, bin_folder, clock).run()

        block = summary_block(day_folder)
        count_lines = [
            line for line in block if "screen Clips left untouched" in line
        ]
        assert count_lines == ["screen Clips left untouched: 2"]
        # Silence after the count: no per-file screen line anywhere in the note.
        note_text = " ".join(note_lines(day_folder))
        assert "20260105_230000.mp4" not in note_text
        assert "260105_231000.mp4" not in note_text

    def test_a_people_line_splits_finished_from_stopped(
        self, day_folder, tool, bin_folder, clock
    ):
        finished = day_folder / "Alif"
        finished.mkdir()
        write_clip(finished, "Alif_260105_231500.mp4", tool)
        stopped = day_folder / "Bilal"
        stopped.mkdir()
        growing = write_clip(stopped, "Bilal_260105_231500.mp4", tool)
        clock.on_sleep.append(
            lambda: growing.write_bytes(growing.read_bytes() + b"x")
        )

        engine = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            max_wait_seconds=60.0,
        )
        result = engine.run()
        assert result.exit_code == EXIT_STOPPED

        lines = [
            line
            for line in summary_block(day_folder)
            if line.startswith("People:")
        ]
        assert lines and "2 (1 finished, 1 stopped)" in lines[0]


class TestTheDayFolderHoldsNoLog:
    """Nothing but Clips, Person Folders, and the note lands in the Day Folder."""

    def test_a_full_run_adds_no_file_that_is_not_a_clip(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_230000.mp4", tool)
        write_clip(person, "Alif_260105_233000.mp4", tool)
        write_clip(day_folder, "20260105_230000.mp4", tool)
        stray = person / "a note from me.txt"
        stray.write_text("hello", encoding="utf-8")

        before = {
            os.path.relpath(os.path.join(root, name), str(day_folder))
            for root, _folders, names in os.walk(str(day_folder))
            for name in names
        }

        make_engine(day_folder, tool, bin_folder, clock).run()

        allowed = {
            DAY_NOTE_NAME,
            "20260105_230000.mp4",
            os.path.join("Alif", "Alif_20260105_230000.mp4"),
            os.path.join("Alif", "a note from me.txt"),
        }
        after = {
            os.path.relpath(os.path.join(root, name), str(day_folder))
            for root, _folders, names in os.walk(str(day_folder))
            for name in names
        }
        assert after == allowed
        assert before - after <= {os.path.join("Alif", "Alif_260105_230000.mp4"),
                                  os.path.join("Alif", "Alif_260105_233000.mp4")}

    def test_no_file_the_run_wrote_carries_a_log_suffix(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        make_engine(day_folder, tool, bin_folder, clock).run()

        written = [
            os.path.join(root, name)
            for root, _folders, names in os.walk(str(day_folder))
            for name in names
        ]
        for path in written:
            assert not path.endswith(".log")
        assert (day_folder / DAY_NOTE_NAME).is_file()

    def test_the_start_of_the_day_says_nothing_about_screen_clips_by_name(
        self, day_folder, tool, bin_folder, clock, caplog
    ):
        import logging as logging_module

        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)
        write_clip(day_folder, "20260105_230000.mp4", tool)

        caplog.set_level(logging_module.INFO, logger=cleanup_engine.__name__)
        make_engine(day_folder, tool, bin_folder, clock).run()

        trail = "\n".join(record.getMessage() for record in caplog.records)
        assert "20260105_230000.mp4" not in trail
        assert "screen clips are never touched" in trail.lower()

    def test_the_trail_names_the_person_and_the_step_it_reached(
        self, day_folder, tool, bin_folder, clock, caplog
    ):
        import logging as logging_module

        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        caplog.set_level(logging_module.INFO, logger=cleanup_engine.__name__)
        make_engine(day_folder, tool, bin_folder, clock).run()

        trail = " ".join(record.getMessage() for record in caplog.records)
        assert "Cleaning the Day Folder of 2026-01-05" in trail
        assert "Alif: 1 Clip(s) to handle" in trail


class TestThePassOrFailEnding:
    """The console's last line and the note's line are the same words."""

    def test_a_finished_day_says_the_note_s_word(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.ending_line() == result.summary.complete_line() + "."
        assert "Day complete:   yes" in result.ending_line()

    def test_a_refused_day_says_the_note_s_word_and_its_cause(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool, content=b"x" * 600)

        result = make_engine(
            day_folder, tool, bin_folder, clock, free_bytes=0,
            disk_warn_bytes=1_000, disk_stop_bytes=100,
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert "Day complete:   NO" in result.ending_line()
        assert "not enough room for the whole day" in result.ending_line()
        assert "run the cleanup by hand" in result.ending_line().lower()


class TestDiskGate:
    """The per-person seam ticket 07 replaces is called before any person's work."""

    def test_the_gate_is_asked_before_a_person_is_touched(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_231500.mp4", tool)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        asked = []
        original = engine.person_disk_gate

        def gate(person_name, clip_paths):
            asked.append(person_name)
            return original(person_name, clip_paths)

        engine.person_disk_gate = gate
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        assert asked == ["Alif"]

    def test_a_gate_that_refuses_stops_before_the_person_is_touched(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_231500.mp4", tool)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        engine.person_disk_gate = lambda person_name, clip_paths: "no room"
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        assert source.is_file()
        assert tool.commands == []
        assert any("no room" in message for message in result.messages)


class TestDiskRule:
    """The rule itself: twice the real bytes, and the recording levels."""

    def test_the_room_needed_is_twice_the_clip_bytes(self):
        rule = cleanup_engine.DiskRule(warn_bytes=10, stop_bytes=2)
        assert rule.room_needed(0) == 0
        assert rule.room_needed(1_000) == 2_000
        assert rule.room_needed(4 * 1024 ** 3) == 8 * 1024 ** 3

    def test_the_floor_is_the_warning_level_when_it_is_the_higher_one(self):
        # Recording wins: the cleanup stops at the warning level, never using
        # the band between it and the stop level.
        rule = cleanup_engine.DiskRule(
            warn_bytes=10 * 1024 ** 3, stop_bytes=2 * 1024 ** 3
        )
        assert rule.floor_bytes() == 10 * 1024 ** 3

    def test_the_stop_level_still_wins_when_a_pairing_puts_it_higher(self):
        # The settings refuse this pairing, but the rule must never let work
        # push free space below the stop level even if the pair is broken.
        rule = cleanup_engine.DiskRule(warn_bytes=100, stop_bytes=1_000)
        assert rule.floor_bytes() == 1_000

    def test_a_gate_needs_both_the_room_and_the_floor_after_it(self):
        gate = cleanup_engine.DiskGate(
            free=2_999, needed=2_000, floor=1_000, clip_bytes=1_000
        )
        assert gate.enough is False

        exact = cleanup_engine.DiskGate(
            free=3_000, needed=2_000, floor=1_000, clip_bytes=1_000
        )
        assert exact.enough is True

    def test_the_voice_names_the_room_needed_the_clips_and_the_room_found(self):
        gate = cleanup_engine.DiskGate(
            free=5 * 1024 ** 3,
            needed=30 * 1024 ** 3,
            floor=10 * 1024 ** 3,
            clip_bytes=15 * 1024 ** 3,
        )
        sentence = gate.voice("Alif's day")
        assert "30.0 GB" in sentence
        assert "15.0 GB" in sentence
        assert "10.0 GB" in sentence
        assert "5.0 GB" in sentence
        assert "Nothing was touched" in sentence

    def test_the_defaults_are_the_ten_gigabyte_warning_and_two_gigabyte_stop(self):
        rule = cleanup_engine.disk_rule_from_settings({})
        gib = 1024 ** 3
        assert rule.warn_bytes == 10 * gib
        assert rule.stop_bytes == 2 * gib
        assert rule.floor_bytes() == 10 * gib

    def test_the_levels_come_from_the_recording_settings(self):
        rule = cleanup_engine.disk_rule_from_settings(
            {"STREAMS_DISK_WARN_GB": "25", "STREAMS_DISK_STOP_GB": "5"}
        )
        gib = 1024 ** 3
        assert rule.warn_bytes == 25 * gib
        assert rule.stop_bytes == 5 * gib
        assert rule.floor_bytes() == 25 * gib

    def test_a_broken_pairing_falls_back_to_the_defaults(self):
        rule = cleanup_engine.disk_rule_from_settings(
            {"STREAMS_DISK_WARN_GB": "2", "STREAMS_DISK_STOP_GB": "10"}
        )
        gib = 1024 ** 3
        assert rule.warn_bytes == 10 * gib
        assert rule.stop_bytes == 2 * gib


class TestDiskPressureDuringRun:
    """The cleanup refuses a day it cannot afford and stops when the drive fills."""

    # Small levels keep the arithmetic in a test readable: with a 1000-byte
    # warning level and a 100-byte stop level, a 600-byte Clip needs 1200 for its
    # peak and 2200 free in total.
    LEVELS = dict(disk_warn_bytes=1_000, disk_stop_bytes=100)

    def test_the_gate_needs_twice_the_real_clip_bytes(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person, "Alif_260105_231500.mp4", tool, content=b"x" * 600
        )

        # 2 x 600 Clip bytes plus the 1000-byte warning floor is 2200.
        refused = make_engine(
            day_folder, tool, bin_folder, clock, free_bytes=2_199, **self.LEVELS
        ).run()
        assert refused.exit_code == EXIT_STOPPED
        assert source.is_file()
        assert tool.commands == []

        # One byte more and the same day fits.
        accepted = make_engine(
            day_folder, tool, bin_folder, clock, free_bytes=2_200, **self.LEVELS
        ).run()
        assert accepted.exit_code == EXIT_COMPLETE

    def test_the_real_sizes_are_weighed_not_the_clip_lengths(
        self, day_folder, tool, bin_folder, clock
    ):
        # Two Clips with the same length but very different byte counts: the gate
        # must follow the bytes, because that is what the drive feels.
        person = day_folder / "Alif"
        person.mkdir()
        small = write_clip(
            person,
            "Alif_260105_230000.mp4",
            tool,
            frames=300,
            seconds=10.0,
            content=b"s" * 100,
        )
        large = write_clip(
            person,
            "Alif_260105_233000.mp4",
            tool,
            frames=300,
            seconds=10.0,
            content=b"l" * 900,
        )

        # Peak is twice 1000 bytes; with the warning level that is 3000 free.
        engine = make_engine(
            day_folder, tool, bin_folder, clock, free_bytes=2_999, **self.LEVELS
        )
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        assert small.is_file() and large.is_file()
        assert tool.commands == []

    def test_the_whole_day_is_weighed_before_any_person_is_touched(
        self, day_folder, tool, bin_folder, clock
    ):
        alif = day_folder / "Alif"
        alif.mkdir()
        alif_clip = write_clip(alif, "Alif_260105_230000.mp4", tool)
        bilal = day_folder / "Bilal"
        bilal.mkdir()
        bilal_clip = write_clip(bilal, "Bilal_260105_230000.mp4", tool)

        # Enough for either person alone (2 x 10 + 1000 bytes) and one byte
        # short of both.
        engine = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            free_bytes=2 * 20 + 1_000 - 1,
            **self.LEVELS,
        )
        asked = []
        original = engine.person_disk_gate

        def gate(person_name, clip_paths):
            asked.append(person_name)
            return original(person_name, clip_paths)

        engine.person_disk_gate = gate
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        # The whole day was refused before any person's gate was asked.
        assert asked == []
        assert alif_clip.is_file() and bilal_clip.is_file()
        assert tool.commands == []
        assert any(message.startswith("The day") for message in result.messages)

    def test_a_refused_day_changes_nothing_and_stays_unfinished(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool, content=b"x" * 600)
        before = snapshot(day_folder)

        engine = make_engine(
            day_folder, tool, bin_folder, clock, free_bytes=0, **self.LEVELS
        )
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        assert snapshot(day_folder) == before
        assert note_lines(day_folder) == []
        assert result.summary.complete is False
        assert not any(line.startswith("COMPLETE") for line in note_lines(day_folder))

    def test_the_cleanup_stops_at_the_warning_level_not_the_stop_level(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool, content=b"x" * 600)

        # 2 x 600 bytes of Clips, and 2199 bytes free. A 1000-byte warning level
        # refuses it; a 100-byte warning level would accept it, so the refusal
        # comes from recording's life-support band, not from the room alone.
        refused = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            free_bytes=2_199,
            disk_warn_bytes=1_000,
            disk_stop_bytes=100,
        ).run()
        assert refused.exit_code == EXIT_STOPPED
        assert tool.commands == []

        accepted = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            free_bytes=2_199,
            disk_warn_bytes=100,
            disk_stop_bytes=10,
        ).run()
        assert accepted.exit_code == EXIT_COMPLETE

    def test_the_run_never_pushes_free_space_below_the_stop_level(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool, content=b"x" * 600)

        # A broken pairing puts the stop level above the warning level; the run
        # must still refuse rather than cross the stop level.
        refused = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            free_bytes=2_199,
            disk_warn_bytes=100,
            disk_stop_bytes=1_000,
        ).run()
        assert refused.exit_code == EXIT_STOPPED
        assert tool.commands == []

        accepted = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            free_bytes=2_199,
            disk_warn_bytes=100,
            disk_stop_bytes=10,
        ).run()
        assert accepted.exit_code == EXIT_COMPLETE

    def test_space_that_fits_exactly_still_lets_the_day_finish(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool, content=b"x" * 600)

        engine = make_engine(
            day_folder, tool, bin_folder, clock, free_bytes=2_200, **self.LEVELS
        )
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        assert (person / "Alif_20260105_231500.mp4").is_file()
        assert result.summary.reminder == ""

    def test_a_mid_run_fill_removes_only_the_half_written_output(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_231500.mp4", tool)

        drive = FakeDrive(10 ** 13)
        engine = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            free_space=drive,
            runner=tool_failing_close_when_full(tool, drive, free_when_full=5),
            **self.LEVELS,
        )
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        # The Original is kept; only the run's own half-written output is gone.
        assert source.is_file()
        assert not list(person.glob(TEMP_PREFIX + "*"))
        assert not (person / "Alif_20260105_231500.mp4").exists()
        # The report names the person and the step it died at.
        joined = " ".join(result.messages)
        assert "Alif" in joined
        assert "closing failed" in joined
        assert "disk filled while finishing Alif's day" in joined

    def test_a_mid_run_fill_during_a_merge_keeps_every_original(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        first = write_clip(person, "Alif_260105_230000.mp4", tool)
        second = write_clip(person, "Alif_260105_233000.mp4", tool)

        drive = FakeDrive(10 ** 13)
        engine = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            free_space=drive,
            runner=tool_failing_close_when_full(tool, drive, free_when_full=5),
            **self.LEVELS,
        )
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        # Both Originals survive; only the half-written merge is gone.
        assert first.is_file() and second.is_file()
        assert not list(person.glob(TEMP_PREFIX + "*"))
        assert not any(
            line.startswith("RECYCLED") for line in note_lines(day_folder)
        )
        assert any("disk filled" in message for message in result.messages)

    def test_the_people_finished_before_the_fill_stay_finished(
        self, day_folder, tool, bin_folder, clock
    ):
        alif = day_folder / "Alif"
        alif.mkdir()
        alif_clip = write_clip(alif, "Alif_260105_231500.mp4", tool)
        bilal = day_folder / "Bilal"
        bilal.mkdir()
        bilal_clip = write_clip(bilal, "Bilal_260105_231500.mp4", tool)

        drive = FakeDrive(10 ** 13)
        engine = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            free_space=drive,
            runner=tool_failing_close_when_full(
                tool, drive, free_when_full=5, only_for=str(bilal)
            ),
            **self.LEVELS,
        )
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        # Alif's day really is done: the day file is there and the Original is
        # in the bin, not deleted.
        assert (alif / "Alif_20260105_231500.mp4").is_file()
        assert (bin_folder / alif_clip.name).is_file()
        note = note_lines(day_folder)
        assert any(line.startswith("FIXED") and "Alif/" in line for line in note)
        assert any(line.startswith("RECYCLED") and "Alif/" in line for line in note)
        # Bilal was not touched and no half-written piece was left behind.
        assert bilal_clip.is_file()
        assert not list(bilal.glob(TEMP_PREFIX + "*"))
        assert not any(line.startswith("COMPLETE") for line in note)

    def test_each_person_is_rechecked_after_earlier_people_took_room(
        self, day_folder, tool, bin_folder, clock
    ):
        # The whole day fits at the start, and Alif fits. Alif's finished day
        # then takes room, so Bilal's own gate — not the whole-day one — is what
        # refuses him. Alif stays finished; Bilal stays untouched.
        alif = day_folder / "Alif"
        alif.mkdir()
        alif_clip = write_clip(
            alif, "Alif_260105_231500.mp4", tool, content=b"a" * 100
        )
        bilal = day_folder / "Bilal"
        bilal.mkdir()
        bilal_clip = write_clip(
            bilal, "Bilal_260105_231500.mp4", tool, content=b"b" * 400
        )

        # Start at exactly the whole day's need: 2 x 500 Clip bytes + 1000.
        drive = FakeDrive(2_000)
        original = tool.__call__

        def alif_eats_room(command):
            outcome = original(command)
            if "-progress" not in command and command[-1] != "-":
                drive.free = 1_700
            return outcome

        engine = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            free_space=drive,
            runner=alif_eats_room,
            **self.LEVELS,
        )
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        assert (alif / "Alif_20260105_231500.mp4").is_file()
        assert (bin_folder / alif_clip.name).is_file()
        assert bilal_clip.is_file()
        assert not list(bilal.glob(TEMP_PREFIX + "*"))
        assert any("Bilal's day" in message for message in result.messages)

    def test_a_drive_that_slides_below_the_floor_stops_before_the_next_person(
        self, day_folder, tool, bin_folder, clock
    ):
        # Alif's step writes more than the gate budgeted for: at the end of the
        # step the drive sits below the floor, even though Alif's own day passed
        # its check. The run stops; Bilal is never touched.
        alif = day_folder / "Alif"
        alif.mkdir()
        alif_clip = write_clip(alif, "Alif_260105_231500.mp4", tool)
        bilal = day_folder / "Bilal"
        bilal.mkdir()
        bilal_clip = write_clip(bilal, "Bilal_260105_231500.mp4", tool)

        drive = FakeDrive(10 ** 13)
        original = tool.__call__

        def drain(command):
            outcome = original(command)
            if "-progress" not in command and command[-1] != "-":
                drive.free = 5
            return outcome

        engine = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            free_space=drive,
            runner=drain,
            **self.LEVELS,
        )
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        # Alif stays finished, Bilal stays untouched, nothing is half-written.
        assert (alif / "Alif_20260105_231500.mp4").is_file()
        assert (bin_folder / alif_clip.name).is_file()
        assert bilal_clip.is_file()
        assert not list(bilal.glob(TEMP_PREFIX + "*"))
        assert any("disk filled" in message for message in result.messages)

    def test_the_summary_carries_the_empty_the_recycle_bin_reminder_when_tight(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool, content=b"x" * 600)

        engine = make_engine(
            day_folder, tool, bin_folder, clock, free_bytes=0, **self.LEVELS
        )
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        assert result.summary.reminder == cleanup_engine.EMPTY_RECYCLE_BIN_REMINDER
        assert "recycle bin" in result.summary.payload()

    def test_a_mid_run_fill_also_carries_the_reminder_in_the_summary(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        drive = FakeDrive(10 ** 13)
        engine = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            free_space=drive,
            runner=tool_failing_close_when_full(tool, drive, free_when_full=5),
            **self.LEVELS,
        )
        result = engine.run()

        assert result.summary.reminder == cleanup_engine.EMPTY_RECYCLE_BIN_REMINDER

    def test_a_roomy_run_carries_no_reminder_and_never_empties_the_bin(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_231500.mp4", tool)
        size = source.stat().st_size

        drive = FakeDrive(10 ** 13)
        engine = make_engine(day_folder, tool, bin_folder, clock, free_space=drive)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        assert result.summary.reminder == ""
        # The recycled Original still takes its bytes in the bin. The drive is
        # only ever read, never credited with the space recycling would return
        # if the bin were emptied.
        recycled = bin_folder / source.name
        assert recycled.is_file()
        assert recycled.stat().st_size == size
        assert drive.reads == [10 ** 13] * len(drive.reads)

    def test_a_tight_but_finished_day_keeps_the_reminder_in_the_note(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        drive = FakeDrive(10 ** 13)
        original = tool.__call__

        def drain(command):
            outcome = original(command)
            if "-progress" not in command and command[-1] != "-":
                drive.free = 5
            return outcome

        engine = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            free_space=drive,
            runner=drain,
            **self.LEVELS,
        )
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        assert result.summary.reminder == cleanup_engine.EMPTY_RECYCLE_BIN_REMINDER
        payloads = summary_payloads(day_folder)
        assert len(payloads) == 1
        assert "recycle bin" in payloads[0]
        assert any("recycle bin" in line for line in summary_block(day_folder))
        assert any(line.startswith("COMPLETE") for line in note_lines(day_folder))

    def test_the_cleanup_has_no_way_to_empty_the_recycle_bin(self):
        # The cleanup is never a space-maker. Anything that empties the bin, or
        # deletes a folder outright, would let a run destroy a record without a
        # human saying so. None of it may exist in this module.
        source = Path(cleanup_engine.__file__).read_text(encoding="utf-8")
        for word in (
            "SHEmptyRecycleBin",
            "empty_recycle",
            "winshell",
            "shutil.rmtree",
            "send2trash_empty",
        ):
            assert word not in source

    def test_a_person_partly_done_is_weighed_only_by_the_clips_still_pending(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        # The note says the first Clip is done; only the late Clip needs room.
        write_clip(
            person,
            "Alif_260105_233000.mp4",
            tool,
            content=b"x" * 600,
        )
        (person / "Alif_20260105_225900.mp4").write_bytes(b"already fixed")
        (day_folder / DAY_NOTE_NAME).write_text(
            "FIXED     Alif/Alif_20260105_225900.mp4  single-clip\n"
            "RECYCLED  Alif/Alif_260105_225900.mp4\n",
            encoding="utf-8",
        )

        # Room for the pending 600 bytes twice plus the floor, and no more.
        engine = make_engine(
            day_folder, tool, bin_folder, clock, free_bytes=2_200, **self.LEVELS
        )
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE


# ---------------------------------------------------------------------------
# Bad input
# ---------------------------------------------------------------------------

class TestBadInput:
    """Code 2 means the argument never described a Day Folder."""

    def test_no_folder_is_bad_input(self):
        result = DayCleanup(None).run()
        assert result.exit_code == EXIT_BAD_INPUT

    def test_a_name_without_a_date_is_bad_input(self, tmp_path):
        folder = tmp_path / "not-a-day"
        folder.mkdir()
        result = DayCleanup(str(folder)).run()
        assert result.exit_code == EXIT_BAD_INPUT

    def test_a_missing_folder_is_bad_input(self, tmp_path):
        result = DayCleanup(str(tmp_path / "Clips-20260105")).run()
        assert result.exit_code == EXIT_BAD_INPUT


# ---------------------------------------------------------------------------
# The real tool, once
# ---------------------------------------------------------------------------

def _make_synthetic_clip(path, seconds=2):
    """Write a tiny real Clip with the project's own shape of streams."""
    result = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-nostdin",
            "-v", "error",
            "-y",
            "-f", "lavfi",
            "-i", f"testsrc=size=320x240:rate=25",
            "-f", "lavfi",
            "-i", "sine=frequency=440:sample_rate=48000",
            "-t", str(seconds),
            "-c:v", "libx264",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            str(path),
        ],
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return result.returncode == 0


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="no recording tool on this machine")
def test_a_real_synthetic_clip_goes_through_the_whole_single_clip_path(tmp_path):
    """The one real encode: a two-second Clip, closed and made the day's file."""
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    person = day_folder / "Alif"
    person.mkdir()
    source = person / "Alif_260105_231500.mp4"
    clip_normalizer.reset_encoder_cache()
    if not _make_synthetic_clip(source):
        pytest.skip("the recording tool could not write a synthetic Clip")

    bin_folder = tmp_path / "recycle-bin"
    bin_folder.mkdir()
    engine = DayCleanup(
        str(day_folder),
        recycle=_bin_writer(bin_folder),
        recycle_probe=lambda: None,
        growth_check_seconds=0.2,
        wait_poll_seconds=0.2,
        # The real encode is checked for its picture, not for the machine's free
        # space, so the disk levels are pinned small enough to fit anywhere.
        disk_warn_bytes=1024 ** 2,
        disk_stop_bytes=1024,
    )
    result = engine.run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    final = person / "Alif_20260105_231500.mp4"
    assert final.is_file()
    assert not source.exists()
    assert (bin_folder / source.name).is_file()
    assert any(line.startswith("COMPLETE") for line in note_lines(day_folder))
