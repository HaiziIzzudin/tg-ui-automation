"""Tests for the watchdog around one long video-tool run.

The tool's own progress lines are the heartbeat: the time it reports must keep
moving. A run that reports no new time for two minutes is stopped; a slow run
that keeps advancing is never touched. Every clock and every process here is a
fake, so no test waits for real seconds or starts a real tool.
"""
import datetime
import os
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from core import test_seam
from core import cleanup_engine
from core import clip_normalizer
from core import index_rebuild
from core import tool_watchdog


class FakeClock:
    """A clock that only moves when the test's own scripted run says so."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now


class ScriptedRun:
    """One scripted tool run, read event by event.

    Each read costs the fake clock ``step`` seconds, which is how a test says
    "thirty seconds passed and nothing new was reported" without waiting.
    """

    def __init__(self, clock, events, step=30.0):
        self.clock = clock
        self.events = list(events)
        self.step = step
        self.stopped = False

    def read_event(self, timeout):
        self.clock.now += self.step
        if not self.events:
            return tool_watchdog.ENDED
        return self.events.pop(0)

    def stop(self):
        self.stopped = True


def progress(seconds: float) -> str:
    """Return the progress line the real tool prints for that moment."""
    return f"frame=1\nout_time_us={int(seconds * 1_000_000)}\nprogress=continue\n"


def test_a_moving_frame_counter_is_a_heartbeat_when_time_is_na():
    clock = FakeClock()
    run = ScriptedRun(
        clock,
        [
            f"frame={number}\nout_time_us=N/A\nprogress=continue\n"
            for number in range(1, 7)
        ],
    )

    output = tool_watchdog.watch_progress(
        run.read_event,
        window_seconds=120.0,
        clock=clock.monotonic,
        stop=run.stop,
        expect_progress=True,
    )

    assert run.stopped is False
    assert "out_time_us=N/A" in output
    assert tool_watchdog.reported_frames("frame= 42\n") == 42
    assert tool_watchdog.reported_frames("out_time_us=N/A\n") is None


def test_the_window_and_the_sentence_are_the_locked_ones():
    # The ticket locks both: two minutes, and one fixed sentence.
    assert tool_watchdog.WATCHDOG_WINDOW_SECONDS == 120.0
    assert tool_watchdog.TOOL_WENT_SILENT_SENTENCE == (
        "the video tool stopped writing, so it was stopped; nothing was finished "
        "and everything is where it was"
    )


def test_a_run_whose_reported_time_keeps_advancing_is_never_stopped():
    clock = FakeClock()
    run = ScriptedRun(clock, [progress(second) for second in range(1, 11)])

    output = tool_watchdog.watch_progress(
        run.read_event,
        window_seconds=120.0,
        clock=clock.monotonic,
        stop=run.stop,
    )

    assert run.stopped is False
    assert output.count("out_time_us=") == 10


def test_a_run_that_reports_no_new_time_for_two_minutes_is_stopped():
    clock = FakeClock()
    run = ScriptedRun(
        clock,
        [
            progress(1.0),
            tool_watchdog.IDLE,
            tool_watchdog.IDLE,
            tool_watchdog.IDLE,
            tool_watchdog.IDLE,
        ],
    )

    with pytest.raises(tool_watchdog.ToolWentSilent):
        tool_watchdog.watch_progress(
            run.read_event,
            window_seconds=120.0,
            clock=clock.monotonic,
            stop=run.stop,
        )

    assert run.stopped is True


def test_a_run_that_repeats_the_same_reported_time_is_silence():
    clock = FakeClock()
    run = ScriptedRun(
        clock,
        [
            progress(5.0),
            progress(5.0),
            progress(5.0),
            progress(5.0),
            progress(5.0),
        ],
    )

    with pytest.raises(tool_watchdog.ToolWentSilent):
        tool_watchdog.watch_progress(
            run.read_event,
            window_seconds=120.0,
            clock=clock.monotonic,
            stop=run.stop,
        )

    assert run.stopped is True


def test_the_window_is_the_one_it_was_given():
    clock = FakeClock()
    run = ScriptedRun(clock, [progress(1.0), tool_watchdog.IDLE, tool_watchdog.IDLE])

    with pytest.raises(tool_watchdog.ToolWentSilent):
        tool_watchdog.watch_progress(
            run.read_event,
            window_seconds=45.0,
            clock=clock.monotonic,
            stop=run.stop,
        )

    assert run.stopped is True


def test_a_run_that_never_reports_a_progress_line_is_never_stopped():
    # A program that prints no heartbeat at all cannot be measured for silence.
    # It may be slow, and stopping it would punish slowness: the window only
    # starts once the first progress line arrives.
    clock = FakeClock()
    run = ScriptedRun(
        clock,
        [
            "some log line\n",
            "another log line\n",
            tool_watchdog.IDLE,
            tool_watchdog.IDLE,
            tool_watchdog.IDLE,
            tool_watchdog.IDLE,
            tool_watchdog.IDLE,
        ],
        step=120.0,
    )

    output = tool_watchdog.watch_progress(
        run.read_event,
        window_seconds=120.0,
        clock=clock.monotonic,
        stop=run.stop,
    )

    assert run.stopped is False
    assert "another log line" in output


def test_an_opted_in_run_without_first_progress_is_stopped_at_the_window():
    clock = FakeClock()
    run = ScriptedRun(
        clock,
        ["some log line\n", "malformed out_time_us=n/a\n", tool_watchdog.IDLE,
         tool_watchdog.IDLE, tool_watchdog.IDLE],
        step=30.0,
    )

    with pytest.raises(tool_watchdog.ToolWentSilent):
        tool_watchdog.watch_progress(
            run.read_event,
            window_seconds=120.0,
            clock=clock.monotonic,
            stop=run.stop,
            expect_progress=True,
        )

    assert run.stopped is True


def test_watched_bounded_progress_job_with_only_chatter_is_stopped():
    process = FakeProcess(
        ["chatter line\n", "out_time_us=n/a\n", tool_watchdog.IDLE,
         tool_watchdog.IDLE, tool_watchdog.IDLE],
        step=30.0,
    )

    with pytest.raises(tool_watchdog.ToolWentSilent):
        tool_watchdog.run_watched_command(
            ["ffmpeg", "-i", "in.mp4", "out.mp4"],
            spawn=lambda command: process,
            line_source=lambda spawned: spawned.read_event,
            clock=lambda: process.clock.now,
            window_seconds=120.0,
            expect_progress=True,
        )

    assert process.terminated is True


def test_watched_legacy_progress_job_with_only_chatter_is_stopped():
    clock = FakeClock()
    run = ScriptedRun(
        clock,
        ["chatter line\n", "out_time_us=n/a\n", tool_watchdog.IDLE,
         tool_watchdog.IDLE, tool_watchdog.IDLE],
        step=30.0,
    )
    process = FakeProcess([])

    def line_source(_process):
        def read_event(timeout):
            event = run.read_event(timeout)
            clock.now = run.clock.now
            return event
        return read_event

    with pytest.raises(tool_watchdog.ToolWentSilent):
        tool_watchdog.run_watched_command(
            ["ffmpeg", "-i", "in.mp4", "out.mp4"],
            spawn=lambda command: process,
            line_source=line_source,
            clock=lambda: clock.now,
            window_seconds=120.0,
            expect_progress=True,
        )

    assert process.terminated is True


def test_a_command_with_progress_flag_is_not_opted_in_without_the_declaration():
    # Even a command carrying -progress is only given the first-progress
    # deadline when the caller explicitly declared that it promises progress.
    clock = FakeClock()
    run = ScriptedRun(
        clock,
        ["chatter line\n", "out_time_us=n/a\n", tool_watchdog.IDLE,
         tool_watchdog.IDLE, tool_watchdog.IDLE, tool_watchdog.ENDED],
        step=30.0,
    )
    legacy = FakeProcess([])

    def line_source(_process):
        def read_event(timeout):
            event = run.read_event(timeout)
            clock.now = run.clock.now
            return event
        return read_event

    outcome = tool_watchdog.run_watched_command(
        ["ffmpeg", "-progress", "pipe:1", "-i", "in.mp4", "out.mp4"],
        spawn=lambda command: legacy,
        line_source=line_source,
        clock=lambda: clock.now,
        window_seconds=120.0,
    )

    assert legacy.terminated is False
    assert outcome.return_code == 0


def test_an_explicit_progress_declaration_on_a_progress_command_starts_at_launch():
    process = FakeProcess(
        ["chatter line\n", "out_time_us=n/a\n", tool_watchdog.IDLE,
         tool_watchdog.IDLE, tool_watchdog.IDLE],
        step=30.0,
    )

    with pytest.raises(tool_watchdog.ToolWentSilent):
        tool_watchdog.run_watched_command(
            ["ffmpeg", "-progress", "pipe:1", "-i", "in.mp4", "out.mp4"],
            spawn=lambda command: process,
            line_source=lambda spawned: spawned.read_event,
            clock=lambda: process.clock.now,
            window_seconds=120.0,
            expect_progress=True,
        )

    assert process.terminated is True


def test_a_short_complete_refusal_within_the_window_is_a_result():
    process = FakeProcess(["cannot open the input\n"], step=30.0, return_code=1)

    outcome = tool_watchdog.run_watched_command(
        ["ffmpeg", "-i", "in.mp4", "out.mp4"],
        spawn=lambda command: process,
        line_source=lambda spawned: spawned.read_event,
        clock=lambda: process.clock.now,
        window_seconds=120.0,
    )

    assert process.terminated is False
    assert outcome.return_code == 1
    assert "cannot open the input" in outcome.diagnostic


def test_a_command_without_progress_is_not_given_a_first_progress_deadline():
    clock = FakeClock()
    run = ScriptedRun(
        clock,
        ["chatter\n", tool_watchdog.IDLE, tool_watchdog.IDLE,
         tool_watchdog.IDLE, tool_watchdog.IDLE],
        step=200.0,
    )
    process = FakeProcess([])

    def line_source(_process):
        def read_event(timeout):
            event = run.read_event(timeout)
            clock.now = run.clock.now
            return event
        return read_event

    outcome = tool_watchdog.run_watched_command(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "a.mp4"],
        spawn=lambda command: process,
        line_source=line_source,
        clock=lambda: clock.now,
        window_seconds=120.0,
    )

    assert process.terminated is False
    assert outcome.return_code == 0


class FakeProcess:
    """A process that answers with a scripted stream of lines."""

    def __init__(self, events, step=30.0, return_code=0):
        self.events = list(events)
        self.step = step
        self.return_code = return_code
        self.terminated = False
        self.waited = False
        self.clock = FakeClock()

    def read_event(self, timeout):
        self.clock.now += self.step
        if not self.events:
            return tool_watchdog.ENDED
        return self.events.pop(0)

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=None):
        self.waited = True
        return self.return_code


def test_a_watched_command_returns_what_the_tool_printed():
    process = FakeProcess([progress(1.0), progress(2.0)])
    seen = []

    def spawn(command):
        seen.append(list(command))
        return process

    outcome = tool_watchdog.run_watched_command(
        ["ffmpeg", "-i", "in.mp4", "out.mp4"],
        spawn=spawn,
        line_source=lambda spawned: spawned.read_event,
        clock=lambda: process.clock.now,
    )

    assert outcome.return_code == 0
    assert outcome.diagnostic.count("out_time_us=") == 2
    # The heartbeat is asked for even when the builder did not ask: a run with
    # no progress lines could never be watched.
    assert "-progress" in seen[0]
    assert seen[0][seen[0].index("-progress") + 1] == "pipe:1"


def test_a_watched_command_that_goes_silent_is_terminated_and_raises():
    process = FakeProcess(
        [progress(1.0), tool_watchdog.IDLE, tool_watchdog.IDLE,
         tool_watchdog.IDLE, tool_watchdog.IDLE]
    )

    with pytest.raises(tool_watchdog.ToolWentSilent) as stopped:
        tool_watchdog.run_watched_command(
            ["ffmpeg", "-i", "in.mp4", "out.mp4"],
            spawn=lambda command: process,
            line_source=lambda spawned: spawned.read_event,
            clock=lambda: process.clock.now,
        )

    assert process.terminated is True
    assert str(stopped.value) == tool_watchdog.TOOL_WENT_SILENT_SENTENCE


def test_a_command_that_already_asks_for_progress_is_left_alone():
    process = FakeProcess([progress(1.0)])
    seen = []

    def spawn(command):
        seen.append(list(command))
        return process

    tool_watchdog.run_watched_command(
        ["ffmpeg", "-progress", "pipe:1", "-i", "in.mp4", "out.mp4"],
        spawn=spawn,
        line_source=lambda spawned: spawned.read_event,
        clock=lambda: process.clock.now,
    )

    assert seen[0].count("-progress") == 1


def test_the_progress_flag_owner_knows_ffprobe_has_no_progress_report():
    # The flag decision belongs to the command builder module, not the watchdog.
    command = ["ffprobe", "-v", "error", "-show_entries", "format=duration", "a.mp4"]
    assert clip_normalizer.with_progress_report(command) == command
    assert "-progress" in clip_normalizer.with_progress_report(
        ["ffmpeg", "-i", "a.mp4", "b.mp4"]
    )

    process = FakeProcess(["stream|codec_type=video\n"])
    seen = []

    def spawn(prepared):
        seen.append(list(prepared))
        return process

    tool_watchdog.run_watched_command(
        ["ffprobe", "-v", "error", "a.mp4"],
        spawn=spawn,
        line_source=lambda spawned: spawned.read_event,
        clock=lambda: process.clock.now,
    )
    assert "-progress" not in seen[0]


# ---------------------------------------------------------------------------
# The engine's use of the watch: a stopped run is a machine fault
# ---------------------------------------------------------------------------

DAY_FOLDER_NAME = "Clips-20260105"


class EnginelessClock:
    """The engine's clock: it only moves when something sleeps."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class ReadOnlyTool:
    """Answers the engine's reads; a write run is the watch's own business."""

    def __init__(self):
        self.commands = []

    def __call__(self, command):
        command = list(command)
        self.commands.append(command)
        if "-show_entries" in command:
            return test_seam.LegacyCommandOutcome(
                0,
                "stream|index=0|codec_type=video|time_base=1/1000000|"
                "start_pts=0|start_time=0.000000|duration_ts=10000000|"
                "duration=10.000000\n"
                "stream|index=1|codec_type=audio|time_base=1/1000000|"
                "start_pts=0|start_time=0.000000|duration_ts=10000000|"
                "duration=10.000000\n"
                "format|start_time=0.000000|duration=10.000000\n",
            )
        if "-vn" in command:
            return test_seam.LegacyCommandOutcome(0, "out_time_us=10000000\n")
        if "-vf" in command:
            return test_seam.LegacyCommandOutcome(
                0, "frame=300\nout_time_us=10000000\n"
            )
        return test_seam.LegacyCommandOutcome(
            0, "frame=300\nout_time_us=10000000\nprogress=end\n"
        )


class ReadyTool:
    """One ready answer from the capability probe."""

    ready = True
    identity = "ffmpeg test build"
    encoder = None
    reason = "the recording tool 'ffmpeg' is ready."


def make_engine(day_folder, tool, clock, watch_runner):
    return cleanup_engine.DayCleanup(
        str(day_folder),
        tool_path="ffmpeg",
        runner=tool,
        rebuild_runner=tool,
        index_check=lambda: index_rebuild.ToolCheck(
            ready=True,
            found=True,
            path=index_rebuild.default_tool_path(),
            sentence=index_rebuild.READY_SENTENCE,
        ),
        shape_reader=lambda tool_path, path: clip_normalizer.LANDSCAPE,
        capability_probe=lambda: ReadyTool(),
        recycle=lambda path: None,
        recycle_probe=lambda: None,
        free_space_bytes=lambda folder: 10 ** 13,
        clock=clock.monotonic,
        sleep=clock.sleep,
        max_wait_seconds=60.0,
        wait_poll_seconds=15.0,
        growth_check_seconds=0.0,
        watch_runner=watch_runner,
    )


class SilentWatch:
    """A watch that answers reads and copies, and lets the day file fall silent.

    Only the run that writes the day file stops reporting; every other tool run
    is answered by *read_tool*, and a copy's own file is written so the copy
    check has something real to read. That is exactly how a real stalled build
    looks: the reads and the copies finish, and the day's own run stops writing.
    """

    def __init__(self, read_tool, day_name):
        self.read_tool = read_tool
        self.day_name = day_name
        self.commands = []
        self.writes = []

    def __call__(self, command):
        command = list(command)
        self.commands.append(command)
        output = command[-1]
        writes = not output.endswith("-") and cleanup_engine.TEMP_PREFIX in (
            os.path.basename(output)
        )
        if writes and os.path.basename(output).startswith(
            cleanup_engine.TEMP_PREFIX
        ):
            inner = os.path.basename(output)[len(cleanup_engine.TEMP_PREFIX):]
            token = re.match(r"^[0-9a-f]{8}-", inner)
            if token and inner[token.end():] == self.day_name:
                Path(output).write_bytes(b"half-written day")
                self.writes.append(command)
                raise tool_watchdog.ToolWentSilent()
        if writes:
            self.writes.append(command)
            Path(output).write_bytes(b"copy picture")
        return self.read_tool(command)


def note_lines(day_folder):
    path = Path(day_folder) / cleanup_engine.DAY_NOTE_NAME
    if not path.is_file():
        return []
    return path.read_text(encoding="utf-8").splitlines()


def test_a_silent_run_leaves_the_person_unfinished_and_marks_nothing(tmp_path):
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    person = day_folder / "Alif"
    person.mkdir()
    clip = person / "Alif_20260105_100000.mp4"
    clip.write_bytes(b"clip bytes")
    clock = EnginelessClock()
    watch = SilentWatch(ReadOnlyTool(), "Alif_20260105_100000.mp4")

    result = make_engine(day_folder, ReadOnlyTool(), clock, watch).run()

    assert result.exit_code == cleanup_engine.EXIT_STOPPED
    # The one fixed sentence, in the run's reason and in the pass-or-fail line.
    assert tool_watchdog.TOOL_WENT_SILENT_SENTENCE in result.reason
    assert tool_watchdog.TOOL_WENT_SILENT_SENTENCE in (
        result.summary.complete_line()
    )
    # Nothing was finished and no verdict was written. The one line the note gains
    # is the ATTEMPT sentence, which says exactly that: a machine fault stopped the
    # work before anything was decided.
    attempts = [
        line
        for line in note_lines(day_folder)
        if line.split(None, 1)
        and line.split(None, 1)[0] == cleanup_engine.NOTE_ATTEMPT
    ]
    assert len(attempts) == 1
    assert cleanup_engine.ATTEMPT_REASON in attempts[0]
    marks = [
        line
        for line in note_lines(day_folder)
        if line.split(None, 1)
        and line.split(None, 1)[0]
        in (
            cleanup_engine.NOTE_FIXED,
            cleanup_engine.NOTE_MERGED,
            cleanup_engine.NOTE_RECYCLED,
            cleanup_engine.NOTE_UNREADABLE,
            cleanup_engine.NOTE_LOST,
            cleanup_engine.NOTE_EMPTY,
        )
    ]
    assert marks == []
    # Everything is where it was: the Original is still in its folder and no
    # half-written day file is left beside it.
    assert clip.is_file()
    assert sorted(name.name for name in person.iterdir()) == [clip.name]
    assert not any(
        path.name.startswith(cleanup_engine.TEMP_PREFIX)
        for path in day_folder.iterdir()
    )


def test_a_two_clip_day_is_watched_at_its_merge(tmp_path):
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    person = day_folder / "Alif"
    person.mkdir()
    (person / "Alif_20260105_100000.mp4").write_bytes(b"first clip")
    (person / "Alif_20260105_100500.mp4").write_bytes(b"second clip")
    clock = EnginelessClock()
    watch = SilentWatch(ReadOnlyTool(), "Alif_20260105_100000.mp4")

    result = make_engine(day_folder, ReadOnlyTool(), clock, watch).run()

    assert result.exit_code == cleanup_engine.EXIT_STOPPED
    # The long run that was stopped is the merge: the demuxer join, never a read
    # and never a copy's own run.
    assert "-f" in watch.writes[-1]
    assert watch.writes[-1][watch.writes[-1].index("-f") + 1] == "concat"
    # The reads are watched too: the health read and the Empty test go through
    # the same watch, because they decode whole Clips.
    reads = [
        command
        for command in watch.commands
        if "-progress" in command and command[-1] == "-"
    ]
    assert reads


def test_a_stopped_job_may_be_tried_again(tmp_path):
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    person = day_folder / "Alif"
    person.mkdir()
    (person / "Alif_20260105_100000.mp4").write_bytes(b"clip bytes")
    clock = EnginelessClock()
    watch = SilentWatch(ReadOnlyTool(), "Alif_20260105_100000.mp4")

    make_engine(day_folder, ReadOnlyTool(), clock, watch).run()
    second = make_engine(day_folder, ReadOnlyTool(), clock, watch).run()

    # The second run reached the same long job again: a stopped run decided
    # nothing, so nothing about the Clip stopped a retry.
    assert len(watch.writes) == 2
    assert second.exit_code == cleanup_engine.EXIT_STOPPED
