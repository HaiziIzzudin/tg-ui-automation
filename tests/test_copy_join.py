"""The day is assembled from one verified copy per Clip, joined by copying.

The measured shape of the fix (the effort's fix2 log): one tool run writes each
admitted Clip's own copy in the day's box and format at 30 pictures a second,
the sound cut where its pictures end; that copy is checked as a Fixed Copy
against its Clip; the copies are then joined by a copying join — streams
copied, no second encode, no multi-input filter graph. The day's accounting is
the sum of the copies' own measured counts, so it is exact.

The per-copy sound band is confirmed here against the measured numbers: a copy's
converted picture can run one picture frame past the length its sound was cut
at, so its sound may end one picture frame (33.3 ms) early. The joined day was
measured 12.0 ms early, inside the same band.
"""
import datetime
import os
import re
import shutil
import subprocess
import sys
from fractions import Fraction
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from core import test_seam
from core import cleanup_checks
from core import cleanup_engine
from core import clip_normalizer
from core.cleanup_engine import (
    DAY_NOTE_NAME,
    EXIT_COMPLETE,
    EXIT_STOPPED,
    MERGE_GROUP_MAX_CLIPS,
    TEMP_PREFIX,
)

DAY_FOLDER_NAME = "Clips-20260105"
MOMENT = datetime.datetime(2026, 1, 5, 23, 0, 0)
PICTURE_FRAME_SECONDS = 1 / clip_normalizer.TARGET_FRAME_RATE
SOUND_FRAME_SECONDS = 1024 / 48000


# ---------------------------------------------------------------------------
# The copy command
# ---------------------------------------------------------------------------

def test_the_copy_writes_one_input_in_the_days_box_and_cuts_its_sound():
    command = clip_normalizer.build_copy_command(
        "clip.mp4",
        "copy.mp4",
        MOMENT,
        box=clip_normalizer.PORTRAIT,
        encoder=clip_normalizer.CPU_ENCODER,
        sound=clip_normalizer.SoundFacts(
            picture_seconds=5.0, has_usable_sound=True
        ),
    )

    assert command.count("-i") == 1
    graph = command[command.index("-filter_complex") + 1]
    assert "scale=720:1280" in graph
    assert "fps=30" in graph
    assert (
        ",apad=whole_dur=5.000000,atrim=end=5.000000,"
        "asetpts=STARTPTS+N/SR/TB[a0]" in graph
    )
    # The measured shape: the merge's own graph with exactly one input.
    assert "[v0]concat=n=1:v=1:a=0[v]" in graph
    assert "[a0]concat=n=1:v=0:a=1[a]" in graph
    assert "creation_time=2026-01-05 23:00:00" in command


def test_the_copy_fills_a_clip_with_no_usable_sound_from_a_sized_silence():
    command = clip_normalizer.build_copy_command(
        "clip.mp4",
        "copy.mp4",
        MOMENT,
        box=clip_normalizer.LANDSCAPE,
        encoder=clip_normalizer.CPU_ENCODER,
        sound=clip_normalizer.SoundFacts(
            picture_seconds=3.0, has_usable_sound=False
        ),
    )

    inputs = [
        command[position + 1]
        for position, argument in enumerate(command)
        if argument == "-i"
    ]
    assert inputs == ["clip.mp4", "anullsrc=r=48000:cl=stereo:d=3.000000"]
    graph = command[command.index("-filter_complex") + 1]
    assert "[1:a]" in graph
    assert "[0:a]" not in graph


# ---------------------------------------------------------------------------
# The bands, confirmed against the measured copies and the measured day
# ---------------------------------------------------------------------------

def _copy_measurement(sound_ends_before: float, copied: bool = False):
    """Return a Fixed Copy measurement whose sound ends *x* before its picture."""
    original = cleanup_checks.UnitMeasurement(
        pictures=300,
        recording_seconds=10.0,
        own_pictures=300,
        sound_seconds=10.0,
    )
    copy = cleanup_checks.UnitMeasurement(
        pictures=301 if not copied else 300,
        recording_seconds=10.0,
        own_pictures=300,
        sound_seconds=10.0 - sound_ends_before,
        retimed=not copied,
    )
    return cleanup_checks.CopyMeasurement(
        copy=copy,
        original=original,
        day_name="copy.mp4",
        read_name="copy.mp4",
        picture_copied=copied,
    )


def test_a_copy_whose_sound_ends_one_picture_frame_early_passes():
    # Measured on the example day: every re-timed copy ended its sound 33.3 ms
    # before its converted picture, exactly one picture frame.
    verdict = cleanup_checks.check_fixed_copy(
        _copy_measurement(PICTURE_FRAME_SECONDS)
    )

    assert verdict.passed, verdict.reason


def test_a_copy_whose_sound_ends_more_than_one_picture_frame_early_is_refused():
    verdict = cleanup_checks.check_fixed_copy(
        _copy_measurement(PICTURE_FRAME_SECONDS + 0.01)
    )

    assert not verdict.passed
    assert verdict.failed == "F4"


def _day_measurement(sound_ends_before: float):
    pieces = (
        cleanup_checks.PieceVerdict(pictures=300),
        cleanup_checks.PieceVerdict(pictures=300),
    )
    picture_end = 20.0
    return cleanup_checks.DayMeasurement(
        pictures=600,
        file_seconds=picture_end - sound_ends_before,
        picture_end_seconds=picture_end,
        pieces=pieces,
        groups_joined=1,
        kept_seconds=20.0,
        recorded_seconds=20.0,
        final_name="day.mp4",
        read_name="day.mp4",
        merged=True,
    )


def test_a_joined_day_whose_sound_ends_one_picture_frame_early_passes():
    # Measured on the example day: the joined file's sound ended 12.0 ms before
    # its pictures, inside the one-picture-frame band the copies need.
    verdict = cleanup_checks.check_day_file(_day_measurement(0.012))

    assert verdict.passed, verdict.reason


def test_a_joined_day_whose_sound_ends_more_than_one_picture_frame_early_is_refused():
    verdict = cleanup_checks.check_day_file(
        _day_measurement(PICTURE_FRAME_SECONDS + 0.01)
    )

    assert not verdict.passed
    # Both the length row and the sound row bound the same early end.
    assert verdict.failed in ("D3", "D4")


# ---------------------------------------------------------------------------
# The fakes, as in the merge tests
# ---------------------------------------------------------------------------

class FakeRecordingTool:
    """Answers every command shape the copy-join path uses."""

    def __init__(self):
        self.commands = []
        self.media = {}
        self.converted = {}
        self.sound_ends = {}
        self.joined_inputs = []
        self.shapes = {}
        self.source_timings = {}

    def shape(self, tool_path, path):
        return self.shapes.get(str(path), clip_normalizer.LANDSCAPE)

    @staticmethod
    def _temporary_name(path):
        name = os.path.basename(str(path))
        if name.startswith(TEMP_PREFIX):
            return None
        return name

    def _lookup(self, table, path):
        key = str(path)
        if key in table:
            return table[key]
        wanted = self._temporary_name(key)
        if wanted is None:
            return None
        for stored, value in table.items():
            base = os.path.basename(stored)
            if not base.startswith(TEMP_PREFIX):
                continue
            inner = base[len(TEMP_PREFIX):]
            token = re.match(r"^[0-9a-f]{8}-", inner)
            if token:
                inner = inner[token.end():]
            if inner == wanted:
                return value
        return None

    def converted_count(self, path):
        converted = self._lookup(self.converted, path)
        if converted is not None:
            return converted
        facts = self._lookup(self.media, path)
        return facts[0] if facts else 0

    def __call__(self, command):
        command = list(command)
        self.commands.append(command)

        if "-show_entries" in command:
            entries = command[command.index("-show_entries") + 1]
            if "packet=" in entries:
                return self._source_packets_answer(command)
            return self._source_header_answer(command)

        if "-progress" in command:
            return self._decode(command)
        if command[-1] == "-":
            return test_seam.LegacyCommandOutcome(0, "")
        if self._asks_for_the_header(command):
            return self._header(command)

        sources = self._sources_of(command)
        if sources is None:
            return test_seam.LegacyCommandOutcome(1, "cannot open the input")
        for source in sources:
            if self._lookup(self.media, source) is None:
                return test_seam.LegacyCommandOutcome(1, "cannot open the input")

        output = command[-1]
        joined = "-f" in command and command[command.index("-f") + 1] == "concat"
        if "-c:v" in command and command[command.index("-c:v") + 1] == "copy":
            frames, seconds = self._lookup(self.media, sources[0])
            self.sound_ends[output] = seconds
        elif joined:
            frames = sum(self._lookup(self.media, source)[0] for source in sources)
            seconds = sum(self._lookup(self.media, source)[1] for source in sources)
            self.sound_ends[output] = seconds + SOUND_FRAME_SECONDS
        else:
            frames = sum(self.converted_count(source) for source in sources)
            seconds = frames / clip_normalizer.TARGET_FRAME_RATE
            self.sound_ends[output] = seconds
        Path(output).write_bytes(self._content_for(command))
        self.media[output] = (frames, seconds)
        self.converted[output] = frames
        return test_seam.LegacyCommandOutcome(0, "")

    def _decode(self, command):
        source = command[command.index("-i") + 1]
        if "-vn" in command:
            sound_end = self._lookup(self.sound_ends, source)
            if sound_end is not None:
                return test_seam.LegacyCommandOutcome(
                    0,
                    f"out_time_us={int(sound_end * 1_000_000)}\n"
                    f"progress=end\n",
                )
        facts = self._lookup(self.media, source)
        if facts is None:
            return test_seam.LegacyCommandOutcome(1, "cannot open the input")
        frames, seconds = facts
        stream = ""
        if "-vf" in command:
            frames = self.converted_count(source)
            shape = self.shape(None, source)
            stream = (
                f"  Stream #0:0[0x1](und): Video: h264 (High), yuv420p, "
                f"{shape.width}x{shape.height}, 30 fps\n"
            )
        return test_seam.LegacyCommandOutcome(
            0,
            f"{stream}"
            f"frame={frames}\nout_time_us={int(seconds * 1_000_000)}\n"
            f"progress=end\n",
        )

    @staticmethod
    def _source_seconds(value):
        if isinstance(value, Fraction):
            return value
        return Fraction(str(value))

    @classmethod
    def _source_time_base(cls, knob):
        value = knob.get("video_time_base", (1, 1_000_000))
        if isinstance(value, str):
            numerator, denominator = value.split("/")
            return Fraction(int(numerator), int(denominator))
        return Fraction(value[0], value[1])

    def _source_header_answer(self, command):
        source = command[-1]
        facts = self._lookup(self.media, source)
        if facts is None:
            return test_seam.LegacyCommandOutcome(
                1, f"{source}: No such file or directory\n"
            )
        media_seconds = self._source_seconds(facts[1])
        knob = self._lookup(self.source_timings, source) or {}
        start = self._source_seconds(knob.get("start_time", 0))
        declared = self._source_seconds(knob.get("duration", media_seconds))
        time_base = self._source_time_base(knob)
        video_start = self._source_seconds(knob.get("video_start_time", start))
        video_duration = self._source_seconds(
            knob.get("video_duration", media_seconds)
        )

        def stamp(seconds):
            return f"{float(seconds):.6f}"

        lines = [
            "stream|index=0|codec_type=video|time_base=%d/%d|start_pts=%d|"
            "start_time=%s|duration_ts=%d|duration=%s"
            % (
                time_base.numerator,
                time_base.denominator,
                int(video_start / time_base),
                stamp(video_start),
                int(video_duration / time_base),
                stamp(video_duration),
            )
        ]
        if "audio" in knob:
            audio = knob["audio"]
        else:
            audio = (
                self._source_seconds(knob.get("audio_start_time", start)),
                self._source_seconds(knob.get("audio_duration", media_seconds)),
            )
        if audio is not None:
            audio_start = self._source_seconds(audio[0])
            audio_duration = self._source_seconds(audio[1])
            audio_base = Fraction(1, 1_000_000)
            lines.append(
                "stream|index=1|codec_type=audio|time_base=1/1000000|"
                "start_pts=%d|start_time=%s|duration_ts=%d|duration=%s"
                % (
                    int(audio_start / audio_base),
                    stamp(audio_start),
                    int(audio_duration / audio_base),
                    stamp(audio_duration),
                )
            )
        lines.append(
            "format|start_time=%s|duration=%s" % (stamp(start), stamp(declared))
        )
        return test_seam.LegacyCommandOutcome(0, "\n".join(lines) + "\n")

    def _source_packets_answer(self, command):
        source = command[-1]
        facts = self._lookup(self.media, source)
        if facts is None:
            return test_seam.LegacyCommandOutcome(
                1, f"{source}: No such file or directory\n"
            )
        knob = self._lookup(self.source_timings, source) or {}
        audio_probe = (
            "-select_streams" in command
            and command[command.index("-select_streams") + 1] == "a:0"
        )
        if audio_probe:
            time_base = Fraction(1, 1_000_000)
            if "audio_packets" in knob:
                intervals = [
                    (self._source_seconds(pts), self._source_seconds(duration))
                    for pts, duration in knob["audio_packets"]
                ]
            elif "audio" in knob:
                audio = knob["audio"]
                intervals = (
                    []
                    if audio is None
                    else [
                        (
                            self._source_seconds(audio[0]),
                            self._source_seconds(audio[1]),
                        )
                    ]
                )
            else:
                intervals = [
                    (
                        self._source_seconds(
                            knob.get("audio_start_time", knob.get("start_time", 0))
                        ),
                        self._source_seconds(
                            knob.get("audio_duration", facts[1])
                        ),
                    )
                ]
        else:
            time_base = self._source_time_base(knob)
            if "packets" in knob:
                intervals = [
                    (self._source_seconds(pts), self._source_seconds(duration))
                    for pts, duration in knob["packets"]
                ]
            else:
                start = self._source_seconds(
                    knob.get("picture_start_time", knob.get("start_time", 0))
                )
                intervals = [(start, self._source_seconds(facts[1]))]
        lines = []
        for pts, duration in intervals:
            pts_ticks = int(pts / time_base)
            duration_ticks = int(duration / time_base)
            lines.append(f"packet|pts={pts_ticks}|duration={duration_ticks}\n")
        return test_seam.LegacyCommandOutcome(0, "".join(lines))

    @staticmethod
    def _asks_for_the_header(command):
        return (
            "-i" in command
            and "-progress" not in command
            and "-y" not in command
            and command[-1] != "-"
        )

    def _header(self, command):
        source = command[command.index("-i") + 1]
        facts = self._lookup(self.media, source)
        if facts is None:
            return test_seam.LegacyCommandOutcome(
                1, f"{source}: Invalid data found when processing input\n"
            )
        hours, rest = divmod(facts[1], 3600.0)
        minutes, rest = divmod(rest, 60.0)
        stamp = f"{int(hours):02d}:{int(minutes):02d}:{rest:05.2f}"
        return test_seam.LegacyCommandOutcome(
            1,
            f"Input #0, mov, from '{source}':\n"
            f"  Duration: {stamp}, start: 0.000000, bitrate: 100 kb/s\n"
            f"At least one output file must be specified\n",
        )

    def _sources_of(self, command):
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
        if "-filter_complex" in command:
            return b"copy picture"
        return b"joined copies"

    def copies(self):
        """Return the commands that write one Clip's own copy."""
        return [
            command
            for command in self.commands
            if "-filter_complex" in command
        ]

    def joins(self):
        """Return the commands that join with the demuxer list."""
        return [
            command
            for command in self.commands
            if "-f" in command and command[command.index("-f") + 1] == "concat"
        ]


class FakeBin:
    def __init__(self, folder):
        self.folder = Path(folder)
        self.folder.mkdir(exist_ok=True)
        self.recycled = []

    def __call__(self, path: str) -> None:
        import shutil

        self.recycled.append(path)
        shutil.move(path, str(self.folder / os.path.basename(path)))


class Ready:
    ready = True
    identity = "ffmpeg test build"
    encoder = None
    reason = "the recording tool 'ffmpeg' is ready."


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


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


def ready_index_check():
    from core import index_rebuild

    return index_rebuild.ToolCheck(
        ready=True,
        found=True,
        path=index_rebuild.default_tool_path(),
        sentence=index_rebuild.READY_SENTENCE,
    )


def make_engine(day_folder, tool, bin_box, clock, **overrides):
    options = dict(
        tool_path="ffmpeg",
        runner=tool,
        index_check=ready_index_check,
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
    return cleanup_engine.DayCleanup(str(day_folder), **options)


def write_clip(folder, name, tool, frames=300, seconds=10.0, converted=None):
    path = Path(folder) / name
    path.write_bytes(b"clip bytes")
    tool.media[str(path)] = (frames, seconds)
    if converted is not None:
        tool.converted[str(path)] = converted
    return path


def note_lines(day_folder):
    path = Path(day_folder) / DAY_NOTE_NAME
    if not path.is_file():
        return []
    return path.read_text(encoding="utf-8").splitlines()


def make_day_clips(folder, tool, count):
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
# The day: one run per Clip, then copying joins
# ---------------------------------------------------------------------------

def test_every_unit_is_written_by_its_own_single_input_run(
    day_folder, person, tool, bin_box, clock
):
    write_clip(person, "Alif_260105_230000.mp4", tool)
    write_clip(person, "Alif_260105_233000.mp4", tool)

    result = make_engine(day_folder, tool, bin_box, clock).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    copies = tool.copies()
    assert len(copies) == 2
    for command in copies:
        assert command.count("-i") == 1


def test_the_copies_are_joined_by_copying_and_never_by_a_multi_input_graph(
    day_folder, person, tool, bin_box, clock
):
    write_clip(person, "Alif_260105_230000.mp4", tool)
    write_clip(person, "Alif_260105_233000.mp4", tool)

    result = make_engine(day_folder, tool, bin_box, clock).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    joins = tool.joins()
    assert len(joins) == 1
    assert joins[0][joins[0].index("-c") + 1] == "copy"
    # The day file is the join of the two copies, in recording order.
    listed = tool.joined_inputs[0]
    assert len(listed) == 2
    assert all(os.path.basename(path).startswith(TEMP_PREFIX) for path in listed)
    # No command is a filter graph fed by more than one Clip.
    for command in tool.commands:
        if "-filter_complex" in command:
            assert command.count("-i") == 1


def test_each_copy_is_checked_against_its_clip_and_a_failing_one_is_retried(
    day_folder, person, tool, bin_box, clock
):
    write_clip(person, "Alif_260105_230000.mp4", tool)
    write_clip(person, "Alif_260105_233000.mp4", tool)
    write_clip(person, "Alif_260105_234500.mp4", tool)
    real = tool.__call__
    attempts = {"Alif_260105_233000.mp4": 0}

    def lose_the_middle_copy_once(command):
        outcome = real(command)
        if "-filter_complex" in command and outcome.return_code == 0:
            source = command[command.index("-i") + 1]
            if os.path.basename(source) in attempts:
                attempts[os.path.basename(source)] += 1
                if attempts[os.path.basename(source)] == 1:
                    tool.media[command[-1]] = (1, 1 / 30)
                    tool.converted[command[-1]] = 1
                    # Keep the sound consistent with the shortened picture so
                    # this stays a non-sound count refusal control.
                    tool.sound_ends[command[-1]] = 1 / 30
        return outcome

    result = make_engine(
        day_folder, tool, bin_box, clock, runner=lose_the_middle_copy_once
    ).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    day_file = day_folder / "Alif_20260105_230000.mp4"
    assert day_file.is_file()
    # The retry wrote the missing copy, so all three are in the day.
    assert tool._lookup(tool.media, str(day_file)) == (900, 30.0)
    # Its Clip went to the bin with the others: the day really holds it.
    recycled = [os.path.basename(path) for path in bin_box.recycled]
    assert "Alif_260105_233000.mp4" in recycled


def test_a_copy_that_keeps_failing_leaves_the_day_unfinished_and_the_clip_reachable(
    day_folder, person, tool, bin_box, clock
):
    write_clip(person, "Alif_260105_230000.mp4", tool)
    dropped = write_clip(person, "Alif_260105_233000.mp4", tool)
    write_clip(person, "Alif_260105_234500.mp4", tool)
    real = tool.__call__

    def lose_the_middle_copy(command):
        outcome = real(command)
        if "-filter_complex" in command and outcome.return_code == 0:
            source = command[command.index("-i") + 1]
            if os.path.basename(source) == "Alif_260105_233000.mp4":
                tool.media[command[-1]] = (1, 1 / 30)
                tool.converted[command[-1]] = 1
                tool.sound_ends[command[-1]] = 1 / 30
        return outcome

    first = make_engine(
        day_folder, tool, bin_box, clock, runner=lose_the_middle_copy
    ).run()

    # The copy failed twice, so nothing was decided and no day file was written:
    # the next run's ordinary path has to be able to heal that Clip.
    assert first.exit_code == EXIT_STOPPED
    assert not (day_folder / "Alif_20260105_230000.mp4").exists()
    assert dropped.read_bytes() == b"clip bytes"
    assert [
        line for line in note_lines(day_folder)
        if line.startswith(("FIXED", "MERGED", "RECYCLED", "LOST", "EMPTY"))
    ] == []
    assert bin_box.recycled == []

    # The second run heals the Clip the ordinary way and builds the whole day.
    second = make_engine(day_folder, tool, bin_box, clock).run()

    assert second.exit_code == EXIT_COMPLETE, second.reason
    day_file = day_folder / "Alif_20260105_230000.mp4"
    assert tool._lookup(tool.media, str(day_file)) == (900, 30.0)
    assert "Alif_260105_233000.mp4" in [
        os.path.basename(path) for path in bin_box.recycled
    ]


def test_the_days_numbers_are_the_copies_own_measured_counts(
    day_folder, person, tool, bin_box, clock
):
    # The source converts to 300, but its written copy measures 301. The day must
    # claim the copy's 301, because that is the picture the join really holds; a
    # claim built from the source's count would refuse the day.
    write_clip(person, "Alif_260105_230000.mp4", tool, converted=300)
    write_clip(person, "Alif_260105_233000.mp4", tool, converted=300)
    real = tool.__call__

    def one_extra_picture_in_the_first_copy(command):
        outcome = real(command)
        if "-filter_complex" in command and outcome.return_code == 0:
            source = command[command.index("-i") + 1]
            if os.path.basename(source) == "Alif_260105_230000.mp4":
                tool.media[command[-1]] = (301, 301 / 30)
                tool.converted[command[-1]] = 301
        return outcome

    result = make_engine(
        day_folder, tool, bin_box, clock, runner=one_extra_picture_in_the_first_copy
    ).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    day_file = day_folder / "Alif_20260105_230000.mp4"
    count, seconds = tool._lookup(tool.media, str(day_file))
    assert count == 601
    assert seconds == pytest.approx(601 / 30)


def test_a_long_day_joins_in_groups_and_every_group_is_a_copying_join(
    day_folder, person, tool, bin_box, clock
):
    make_day_clips(person, tool, MERGE_GROUP_MAX_CLIPS + 1)

    result = make_engine(day_folder, tool, bin_box, clock).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    joins = tool.joins()
    # Two group joins and the day join.
    assert len(joins) == 3
    for join in joins:
        assert join[join.index("-c") + 1] == "copy"
    # Every group join lists copies; the day join lists the two group files.
    group_files = [path for path in tool.joined_inputs[2]]
    assert all(os.path.basename(path).startswith(TEMP_PREFIX + "group-") for path in group_files)
    for listed in tool.joined_inputs[:2]:
        assert all(
            not os.path.basename(path).startswith(TEMP_PREFIX + "group-")
            for path in listed
        )


def test_a_one_clip_day_keeps_its_picture_copied_and_only_its_sound_treated(
    day_folder, person, tool, bin_box, clock
):
    write_clip(person, "Alif_260105_230000.mp4", tool)

    result = make_engine(day_folder, tool, bin_box, clock).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert tool.copies() == []
    closing = [
        command
        for command in tool.commands
        if "-c:v" in command and command[command.index("-c:v") + 1] == "copy"
    ]
    assert len(closing) == 1
    assert (day_folder / "Alif_20260105_230000.mp4").is_file()


# ---------------------------------------------------------------------------
# The picture-count reference for retimed copies (ticket 04)
# ---------------------------------------------------------------------------

def test_a_retimed_copy_is_refused_when_the_original_count_basis_is_unproved(
    day_folder, person, tool, bin_box, clock
):
    first = write_clip(person, "Alif_260105_230000.mp4", tool)
    second = write_clip(person, "Alif_260105_233000.mp4", tool)
    original_bytes = first.read_bytes(), second.read_bytes()
    real = tool.__call__

    def fail_the_conversion(command):
        if "-vf" in command and "-progress" in command:
            source = command[command.index("-i") + 1]
            if os.path.basename(source) == "Alif_260105_230000.mp4":
                return test_seam.LegacyCommandOutcome(
                    1, "the conversion could not run\n"
                )
        return real(command)

    result = make_engine(
        day_folder, tool, bin_box, clock, runner=fail_the_conversion
    ).run()

    assert result.exit_code == EXIT_STOPPED
    assert not (day_folder / "Alif_20260105_230000.mp4").exists()
    assert (first.read_bytes(), second.read_bytes()) == original_bytes
    assert bin_box.recycled == []
    assert "no conversion count reference" in result.summary.unfinished[0]
    assert "own 300-picture count stood in" in result.summary.unfinished[0]
    assert [
        line for line in note_lines(day_folder)
        if line.startswith(("FIXED", "MERGED", "RECYCLED", "LOST", "EMPTY"))
    ] == []


def test_a_copy_with_four_extra_pictures_is_refused_with_its_disagreement(
    day_folder, person, tool, bin_box, clock
):
    first = write_clip(person, "Alif_260105_230000.mp4", tool)
    second = write_clip(person, "Alif_260105_233000.mp4", tool)
    original_bytes = first.read_bytes(), second.read_bytes()
    real = tool.__call__

    def add_four_pictures_to_the_first_copy(command):
        outcome = real(command)
        if "-filter_complex" in command and outcome.return_code == 0:
            source = command[command.index("-i") + 1]
            if os.path.basename(source) == "Alif_260105_230000.mp4":
                tool.media[command[-1]] = (304, 304 / 30)
                tool.converted[command[-1]] = 304
        return outcome

    result = make_engine(
        day_folder,
        tool,
        bin_box,
        clock,
        runner=add_four_pictures_to_the_first_copy,
    ).run()

    assert result.exit_code == EXIT_STOPPED
    assert not (day_folder / "Alif_20260105_230000.mp4").exists()
    assert (first.read_bytes(), second.read_bytes()) == original_bytes
    assert bin_box.recycled == []
    assert "304" in result.summary.unfinished[0]
    assert "300" in result.summary.unfinished[0]
    assert "failed its check" in result.summary.unfinished[0]
    assert [
        line for line in note_lines(day_folder)
        if line.startswith(("FIXED", "MERGED", "RECYCLED", "LOST", "EMPTY"))
    ] == []


def _make_generated_clip(path, frames, rate, color, sound_seconds=None):
    """Write a picture-exact generated Clip and optionally a longer sound."""
    if sound_seconds is None:
        sound_seconds = frames / rate
    picture_only = str(path) + ".picture.mp4"
    made = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y",
            "-f", "lavfi",
            "-i", f"color=c={color}:s=160x120:r={rate}:d={frames / rate + 1}",
            "-frames:v", str(frames), "-an",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            picture_only,
        ],
        capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if made.returncode != 0:
        return False
    completed = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y",
            "-i", picture_only,
            "-f", "lavfi", "-i",
            f"sine=frequency=440:sample_rate=48000:duration={sound_seconds}",
            "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "copy", "-c:a", "aac",
            str(path),
        ],
        capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    os.remove(picture_only)
    return completed.returncode == 0


def _format_duration(path):
    completed = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return float(completed.stdout.strip())


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="no recording tool on this machine",
)
def test_a_generated_several_clip_day_uses_known_picture_timings_not_header_length(
    tmp_path,
):
    """176 real pictures with a 6 s container (180/30) build a day of 176 + 100.

    The first Clip's longer sound makes its header declare six seconds, which
    times 30 would claim 180 pictures. Its independently generated picture
    timings are exactly 176. Cleanup must use the measured conversion reference
    and finish with the exact 276 pictures, not 280.
    """
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    person = day_folder / "Alif"
    person.mkdir()
    first = person / "Alif_260105_230000.mp4"
    second = person / "Alif_260105_230200.mp4"
    clip_normalizer.reset_encoder_cache()
    if not _make_generated_clip(first, 176, 30, "red", sound_seconds=6.0):
        pytest.skip("the recording tool could not write a synthetic Clip")
    if not _make_generated_clip(second, 100, 30, "blue"):
        pytest.skip("the recording tool could not write a synthetic Clip")

    # The header would say 180 pictures (6 s x 30); the independently generated
    # timings and the conversion both say 176.
    assert _format_duration(first) == pytest.approx(6.0, abs=0.01)
    assert round(_format_duration(first) * 30) == 180
    first_facts = cleanup_engine.decoded_facts_from_outcome(
        cleanup_engine.run_bounded_cleanup_command(
            cleanup_engine.build_converted_count_command("ffmpeg", str(first))
        )
    )
    assert first_facts.frame_count == 176

    bin_box = FakeBin(tmp_path / "recycle-bin")
    result = cleanup_engine.DayCleanup(
        str(day_folder),
        index_check=ready_index_check,
        recycle=bin_box,
        recycle_probe=lambda: None,
        growth_check_seconds=0.1,
        wait_poll_seconds=0.1,
        disk_warn_bytes=1024 ** 2,
        disk_stop_bytes=1024,
    ).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    final = day_folder / "Alif_20260105_230000.mp4"
    assert final.is_file()
    assert not person.exists()
    decoded = cleanup_engine.decoded_facts_from_outcome(
        cleanup_engine.run_bounded_cleanup_command(
            cleanup_engine.build_decoded_facts_command("ffmpeg", str(final))
        )
    )
    assert decoded.frame_count == 176 + 100
    assert f"{(176 + 100) / 30:.1f} seconds" in "\n".join(note_lines(day_folder))


def _override_first_copy(tool, source_name, copy_pictures):
    """Make the first Clip's written copy report *copy_pictures* pictures."""
    real = tool.__call__

    def run(command):
        outcome = real(command)
        if "-filter_complex" in command and outcome.return_code == 0:
            source = command[command.index("-i") + 1]
            if os.path.basename(source) == source_name:
                target = command[-1]
                seconds = copy_pictures / 30
                tool.media[target] = (copy_pictures, seconds)
                tool.converted[target] = copy_pictures
                tool.sound_ends[target] = seconds
        return outcome

    return run


def test_a_re_timed_copy_at_the_three_picture_boundary_finishes_the_day(
    day_folder, person, tool, bin_box, clock
):
    # The first Clip's own span is 179 pictures long even though its converted
    # count is 176; the copy lays down the full 179, exactly three pictures over
    # the converted count and inside the inclusive re-timed boundary.
    first = write_clip(
        person, "Alif_260105_230000.mp4", tool, frames=176,
        seconds=179 / 30, converted=176,
    )
    second = write_clip(
        person, "Alif_260105_233000.mp4", tool, frames=176,
        seconds=176 / 30, converted=176,
    )

    result = make_engine(
        day_folder,
        tool,
        bin_box,
        clock,
        runner=_override_first_copy(tool, first.name, 179),
    ).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    day_file = day_folder / "Alif_20260105_230000.mp4"
    assert day_file.is_file()
    count, seconds = tool._lookup(tool.media, str(day_file))
    assert count == 179 + 176
    assert seconds == pytest.approx((179 + 176) / 30)
    recycled = [os.path.basename(path) for path in bin_box.recycled]
    assert first.name in recycled
    assert second.name in recycled


def test_a_re_timed_copy_beyond_the_boundary_keeps_the_original_and_reports_refusal(
    day_folder, person, tool, bin_box, clock
):
    first = write_clip(
        person, "Alif_260105_230000.mp4", tool, frames=176,
        seconds=179 / 30, converted=176,
    )
    second = write_clip(
        person, "Alif_260105_233000.mp4", tool, frames=176,
        seconds=176 / 30, converted=176,
    )

    result = make_engine(
        day_folder,
        tool,
        bin_box,
        clock,
        runner=_override_first_copy(tool, first.name, 180),
    ).run()

    assert result.exit_code == EXIT_STOPPED
    assert not (day_folder / "Alif_20260105_230000.mp4").exists()
    assert first.read_bytes() == b"clip bytes"
    assert second.read_bytes() == b"clip bytes"
    assert bin_box.recycled == []
    note = "\n".join(note_lines(day_folder))
    assert "failed its check" in note
    assert "180 pictures" in note
    assert "176" in note
    assert any("failed its check" in line for line in result.summary.unfinished)
