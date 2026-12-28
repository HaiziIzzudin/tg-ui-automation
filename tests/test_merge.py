"""Tests for the assembly path: several Clips become exactly one Merged Clip.

The fake recording tool answers every command shape the assembly uses: an encoder
trial writes nothing, one Clip's copy run adds that Clip's converted pictures and
seconds, and a demuxer list-join follows the list it is given. So every wiring
claim is checked without starting a process.

One real test at the end starts the tool on synthetic Clips of two different
resolutions and frame rates. It proves the output really is one 1280x720, 30 fps
file of the right decoded length and frame count, and it skips cleanly when the
tool is absent.
"""
import colorsys
import datetime
import math
import os
import re
import shutil
import struct
import subprocess
import sys
from fractions import Fraction
from pathlib import Path

import pytest

# Add the parent directory to sys.path so we can import cleanup_engine
sys.path.insert(0, str(Path(__file__).parent.parent))

from core import test_seam
from core import cleanup_engine
from core import clip_normalizer
from core.cleanup_engine import (
    DAY_NOTE_NAME,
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


def only_reads(commands):
    """True when every command reads and none of them writes.

    A later pass may read a finished day file for its Picture line; a read never
    carries the overwrite flag, so this is the honest "nothing changed" test.
    """
    return all("-y" not in command for command in commands)


# One sound (AAC) frame at 48 kHz: 1024 samples, 21.333 ms. A group join ends its
# sound on the encoder's own boundary, one frame past the last picture.
SOUND_FRAME_SECONDS = 0.021333


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class FakeRecordingTool:
    """A recording tool that answers every command the merge builds.

    ``media`` maps a path to ``(frames, seconds)``: the pictures the file holds
    itself, and the end of its picture timeline. ``converted`` maps a path to the
    pictures the day's own 30-frames-a-second conversion makes of it, which is
    what the merge really writes. It is set by hand, never computed here.

    A filter merge writes exactly the sum of its inputs' conversion counts, and a
    demuxer join follows the list it is handed and adds the pictures of the files
    named there, exactly as a real uniform copy join does.
    """

    def __init__(self):
        self.commands = []
        self.media = {}
        self.converted = {}
        self.sound_ends = {}
        # The files each demuxer join was given, kept because the list itself is
        # deleted on success and a test must not read a file that should be gone.
        self.joined_inputs = []
        # The picture size each Clip answers. An unrecorded Clip is wide, which is
        # what every Clip was written as before a shape was read.
        self.shapes = {}
        # Optional exact source-timing knobs: start_time, duration,
        # picture_start_time, video_time_base, audio (None or (start, duration)),
        # audio_start_time, audio_duration, packets=[(start, duration), ...].
        self.source_timings = {}

    def shape(self, tool_path, path):
        """Answer the picture's size the way one written frame would."""
        return self.shapes.get(str(path), clip_normalizer.LANDSCAPE)

    @staticmethod
    def _temporary_name(path):
        """Return the temporary name the engine writes *path* under, or None.

        The engine writes the day file under the cleanup's temporary name inside
        the Person Folder and renames it to its real name at the top of the Day
        Folder. The fake remembers a file by the name it wrote it under, so the
        renamed file answers with the same facts. Only the temporary name is
        matched, never a plain base name, because an Original Clip can carry the
        same name as its day file.
        """
        name = os.path.basename(str(path))
        if name.startswith(cleanup_engine.TEMP_PREFIX):
            return None
        return name

    def _lookup(self, table, path):
        """Answer *path*'s entry in *table*, following a rename when needed."""
        key = str(path)
        if key in table:
            return table[key]
        wanted = self._temporary_name(key)
        if wanted is None:
            return None
        for stored, value in table.items():
            base = os.path.basename(stored)
            if not base.startswith(cleanup_engine.TEMP_PREFIX):
                continue
            inner = base[len(cleanup_engine.TEMP_PREFIX):]
            token = re.match(r"^[0-9a-f]{8}-", inner)
            if token:
                inner = inner[token.end():]
            if inner == wanted:
                return value
        return None

    def converted_count(self, path):
        """Return the pictures *path* contributes through the day's conversion."""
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
            # The encoder trial writes no file; only its status is an answer.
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
            # A remux carries the picture and its timeline across untouched, and
            # the sound chain cuts the sound at that picture.
            frames, seconds = self._lookup(self.media, sources[0])
            self.sound_ends[output] = seconds
        elif joined:
            # The demuxer join copies the groups one after another, each starting
            # where the previous one ended, and adds one final sound frame.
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
            # The sound decode answers where the file's sound ends, which is the
            # file's own length: the sound is padded up to the pictures and cut
            # there. A file this fake did not write answers its picture's length.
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
            f"frame={frames}\nout_time_us={int(seconds * 1_000_000)}\nprogress=end\n",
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
        """True for the header read: one input, no output, nothing written."""
        return (
            "-i" in command
            and "-progress" not in command
            and "-y" not in command
            and command[-1] != "-"
        )

    def _header(self, command):
        """Answer what the file's own header declares it recorded."""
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

    def copies(self):
        """Return the commands that write one unit's own copy."""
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


def ready_index_check():
    """One ready answer from the index-rebuild startup check.

    The real check starts the bundled program, which no unit test may do.
    """
    from core import index_rebuild

    return index_rebuild.ToolCheck(
        ready=True,
        found=True,
        path=index_rebuild.default_tool_path(),
        sentence=index_rebuild.READY_SENTENCE,
    )

def make_engine(day_folder, tool, bin_box, clock, **overrides):
    """Build the engine with every boundary faked."""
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
    return DayCleanup(str(day_folder), **options)


def write_clip(folder, name, tool, frames=300, seconds=10.0, content=b"clip bytes",
               converted=None):
    """Write a tiny real file and teach the fake tool its decoded facts.

    *converted* is the number of pictures the day's own 30-frames-a-second
    conversion makes of this picture. A test states it because the real tool
    measures it; nothing here computes it.
    """
    path = Path(folder) / name
    path.write_bytes(content)
    tool.media[str(path)] = (frames, seconds)
    if converted is not None:
        tool.converted[str(path)] = converted
    return path


def units_offered_by(engine, clip_paths):
    """Return the units a person's Clips give the day, without building it.

    The survey (R0 and, where it fails, R1) is read-only, and the ladder proper
    turns it into units; asking both is what the engine does for every person.
    """
    survey = engine._heal_units("Alif", clip_paths)
    return engine._from_survey("Alif", survey, [])


def note_lines(day_folder):
    path = Path(day_folder) / DAY_NOTE_NAME
    if not path.is_file():
        return []
    return path.read_text(encoding="utf-8").splitlines()


def is_a_join(command):
    """True for a copying join of the demuxer list."""
    return "-f" in command and command[command.index("-f") + 1] == "concat"


def joins_the_day(command):
    """True for the last copying join, the one that writes the day's own file.

    A long day writes group files first; those joins carry ``group-`` in their
    output name, so only this one is the day itself.
    """
    return is_a_join(command) and "group-" not in os.path.basename(command[-1])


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
        assert (day_folder / "Alif_20260105_230000.mp4").is_file()
        assert not person.exists()
        assert result.summary.merged == 1
        assert result.summary.recycled == 3

    def test_the_day_is_one_copy_per_clip_then_a_copying_join(
        self, day_folder, person, tool, bin_box, clock
    ):
        first = write_clip(person, "Alif_260105_230000.mp4", tool)
        second = write_clip(person, "Alif_260105_233000.mp4", tool)

        make_engine(day_folder, tool, bin_box, clock).run()

        copies = tool.copies()
        assert len(copies) == 2
        for copy in copies:
            inputs = [
                copy[position + 1]
                for position, argument in enumerate(copy)
                if argument == "-i"
            ]
            assert len(inputs) == 1
        assert [copy[copy.index("-i") + 1] for copy in copies] == [
            str(first),
            str(second),
        ]
        # The copies are joined with the copying join, never a second encode.
        joins = tool.joins()
        assert len(joins) == 1
        assert joins[0][joins[0].index("-c") + 1] == "copy"
        assert tool.joined_inputs[0] == [
            copy[-1] for copy in copies
        ]

    def test_every_clip_passes_through_the_normalizer_in_its_own_run(
        self, day_folder, person, tool, bin_box, clock
    ):
        write_clip(person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0)
        write_clip(person, "Alif_260105_233000.mp4", tool, frames=150, seconds=5.0)

        engine = make_engine(day_folder, tool, bin_box, clock)
        engine.run()

        copies = tool.copies()
        assert len(copies) == 2
        for copy in copies:
            graph = copy[copy.index("-filter_complex") + 1]
            assert graph.count(clip_normalizer.retimed_picture_chain(
                clip_normalizer.LANDSCAPE
            )) == 1
            assert "format=yuv420p" in graph
            assert "[0:a]" not in graph
            assert copy[copy.index("-af") + 1].startswith(
                clip_normalizer.AUDIO_NORMALIZER
            )

    def test_the_output_is_written_under_a_temporary_name_first(
        self, day_folder, person, tool, bin_box, clock
    ):
        write_clip(person, "Alif_260105_230000.mp4", tool)
        write_clip(person, "Alif_260105_233000.mp4", tool)

        make_engine(day_folder, tool, bin_box, clock).run()

        output = tool.joins()[0][-1]
        assert os.path.basename(output).startswith(TEMP_PREFIX)
        assert not Path(output).exists()

    def test_the_merged_file_takes_the_first_clips_clock_and_creation_time(
        self, day_folder, person, tool, bin_box, clock
    ):
        write_clip(person, "Alif_260105_225500.mp4", tool)
        write_clip(person, "Alif_260105_233000.mp4", tool)

        make_engine(day_folder, tool, bin_box, clock).run()

        final = day_folder / "Alif_20260105_225500.mp4"
        assert final.is_file()
        command = tool.joins()[0]
        assert "creation_time=2026-01-05 22:55:00" in command

    def test_the_clips_are_joined_in_viewing_order(
        self, day_folder, person, tool, bin_box, clock
    ):
        late = write_clip(person, "Alif_260105_233000.mp4", tool)
        early = write_clip(person, "Alif_260105_220000.mp4", tool)

        make_engine(day_folder, tool, bin_box, clock).run()

        # Each copy names the Clip it was written from, in recording order.
        copies = tool.copies()
        assert [copy[copy.index("-i") + 1] for copy in copies] == [
            str(early),
            str(late),
        ]
        assert tool.joined_inputs[0] == [copy[-1] for copy in copies]

    def test_an_original_already_holding_the_day_file_name_is_still_replaced(
        self, day_folder, person, tool, bin_box, clock
    ):
        # The recorder writes four-digit years, so an Original can already carry
        # the day-file name. It sits inside the Person Folder and the day file
        # belongs at the top, so the two never collide: the Original still reaches
        # the recycle bin and the merged file takes the top-level name.
        collide = write_clip(person, "Alif_20260105_230000.mp4", tool)
        second = write_clip(person, "Alif_260105_233000.mp4", tool)

        result = make_engine(day_folder, tool, bin_box, clock).run()

        assert result.exit_code == EXIT_COMPLETE
        assert (bin_box.folder / collide.name).read_bytes() == b"clip bytes"
        final = day_folder / "Alif_20260105_230000.mp4"
        assert final.read_bytes() == b"joined groups"
        assert not second.exists()
        assert not person.exists()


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

        final = day_folder / "Alif_20260105_230000.mp4"
        assert final.read_bytes() == b"joined groups"
        assert stuck.read_bytes() == b"clip bytes"
        # The day file is finished and recorded: it keeps its name at the top and
        # never slides back to a temporary name a later run would sweep. The one
        # Original that would not go keeps the folder in place, and every Original
        # that really went is named because undoing that is impossible.
        assert result.exit_code == EXIT_COMPLETE
        recycled = [
            line for line in note_lines(day_folder) if line.startswith("RECYCLED")
        ]
        assert len(recycled) == 1
        assert "Alif_260105_230000.mp4" in recycled[0]
        promoted = [
            line for line in note_lines(day_folder) if line.startswith("PROMOTED")
        ]
        assert promoted != []
        assert "still holds 1 file" in promoted[-1]
        assert any(
            "could not be moved to the recycle bin" in line
            for line in result.summary.left_behind
        )


# ---------------------------------------------------------------------------
# The check
# ---------------------------------------------------------------------------

class TestTheCheck:
    """Success is the decoded picture count, never a projection and never a length."""

    def test_a_day_file_that_loses_pictures_is_refused(
        self, day_folder, person, tool, bin_box, clock
    ):
        write_clip(person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0)
        write_clip(person, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0)
        real = tool.__call__

        def lose_pictures(command):
            outcome = real(command)
            if joins_the_day(command) and outcome.return_code == 0:
                tool.media[command[-1]] = (450, 15.0)
                tool.converted[command[-1]] = 450
            return outcome

        result = make_engine(
            day_folder, tool, bin_box, clock, runner=lose_pictures
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert (
            "the day file has 450 pictures where the Clips it was built from have 600"
            in result.summary.unfinished[0]
        )
        assert bin_box.recycled == []

    def test_a_gained_picture_is_refused_the_same_way(
        self, day_folder, person, tool, bin_box, clock
    ):
        # An exact comparison has no benign direction: one picture too many is the
        # same failure as one too few.
        write_clip(person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0)
        write_clip(person, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0)
        real = tool.__call__

        def gain_a_picture(command):
            outcome = real(command)
            if joins_the_day(command) and outcome.return_code == 0:
                tool.media[command[-1]] = (601, 601 / 30)
                tool.converted[command[-1]] = 601
            return outcome

        result = make_engine(
            day_folder, tool, bin_box, clock, runner=gain_a_picture
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert (
            "the day file has 601 pictures where the Clips it was built from have 600"
            in result.summary.unfinished[0]
        )

    def test_a_day_file_that_ends_after_its_pictures_is_refused(
        self, day_folder, person, tool, bin_box, clock
    ):
        # The measured shape of the old join: the pictures add up to twenty
        # seconds and the file runs on past them, so the day is not the day.
        write_clip(person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0)
        write_clip(person, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0)
        real = tool.__call__

        def stretch(command):
            outcome = real(command)
            if joins_the_day(command) and outcome.return_code == 0:
                tool.sound_ends[command[-1]] = 23.0
            return outcome

        result = make_engine(day_folder, tool, bin_box, clock, runner=stretch).run()

        assert result.exit_code == EXIT_STOPPED
        assert (
            "the day file is 23.00 seconds long where its pictures are 20.00"
            in result.summary.unfinished[0]
        )

    def test_a_day_file_one_sound_frame_past_its_pictures_passes(
        self, day_folder, person, tool, bin_box, clock
    ):
        # The measured two-group day was 15.021354 seconds long on 15.000 seconds
        # of pictures: exactly one sound frame, which is the physical bound.
        write_clip(person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0)
        write_clip(person, "Alif_260105_233000.mp4", tool, frames=150, seconds=5.0)
        real = tool.__call__

        def measured_tail(command):
            outcome = real(command)
            if joins_the_day(command) and outcome.return_code == 0:
                tool.sound_ends[command[-1]] = 15.021354
            return outcome

        result = make_engine(
            day_folder, tool, bin_box, clock, runner=measured_tail
        ).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason

    def test_a_day_file_whose_sound_ends_far_before_its_pictures_is_refused(
        self, day_folder, person, tool, bin_box, clock
    ):
        # A joined day may end its sound one picture frame early, because its
        # copies' converted pictures can round that far past the sound's cut
        # (measured: 33.3 ms on a copy, 12.0 ms on the example day). Past that
        # one frame the seam really lost time, and the sound rule refuses it.
        write_clip(person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0)
        write_clip(person, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0)
        real = tool.__call__

        def trim_the_sound(command):
            outcome = real(command)
            if joins_the_day(command) and outcome.return_code == 0:
                tool.sound_ends[command[-1]] = 19.95
            return outcome

        result = make_engine(
            day_folder, tool, bin_box, clock, runner=trim_the_sound
        ).run()

        assert result.exit_code == EXIT_STOPPED
        # The same early end is bounded by the length row as well as the sound
        # row, so the day is refused and the numbers are named.
        assert "the day file came out the wrong length" in (
            result.summary.unfinished[0]
        )
        assert "19.95 seconds long where its pictures are 20.00" in (
            result.summary.unfinished[0]
        )

    def test_a_day_file_whose_sound_ends_within_one_picture_frame_is_accepted(
        self, day_folder, person, tool, bin_box, clock
    ):
        # The measured joined day ended its sound 12.0 ms before its pictures,
        # inside the one-picture-frame band the converted copies need.
        write_clip(person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0)
        write_clip(person, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0)
        real = tool.__call__

        def trim_the_sound(command):
            outcome = real(command)
            if joins_the_day(command) and outcome.return_code == 0:
                tool.sound_ends[command[-1]] = 19.988
            return outcome

        result = make_engine(
            day_folder, tool, bin_box, clock, runner=trim_the_sound
        ).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason

    def test_a_day_file_thirty_milliseconds_late_is_accepted_and_noted(
        self, day_folder, person, tool, bin_box, clock, caplog
    ):
        # Between one sound frame and 50 ms the file is accepted and the log
        # notes the number, because that is where measurement slop ends.
        write_clip(person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0)
        write_clip(person, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0)
        real = tool.__call__

        def late_sound(command):
            outcome = real(command)
            if joins_the_day(command) and outcome.return_code == 0:
                tool.sound_ends[command[-1]] = 20.03
            return outcome

        caplog.set_level("INFO", logger="core.cleanup_engine")
        result = make_engine(
            day_folder, tool, bin_box, clock, runner=late_sound
        ).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert (day_folder / "Alif_20260105_230000.mp4").is_file()
        said = " ".join(record.getMessage() for record in caplog.records)
        assert "within the accepted limit of 50.0 ms" in said

    def test_a_day_file_seventy_milliseconds_late_is_refused(
        self, day_folder, person, tool, bin_box, clock
    ):
        # Past 50 ms the sound was not cut at the pictures: measurement slop
        # ends there and a join fault begins.
        write_clip(person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0)
        write_clip(person, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0)
        real = tool.__call__

        def over_late_sound(command):
            outcome = real(command)
            if joins_the_day(command) and outcome.return_code == 0:
                tool.sound_ends[command[-1]] = 20.07
            return outcome

        result = make_engine(
            day_folder, tool, bin_box, clock, runner=over_late_sound
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert "70.0 ms after its pictures" in result.summary.unfinished[0]
        assert "past the accepted limit of 50.0 ms" in result.summary.unfinished[0]

    def test_the_claim_is_the_sum_of_the_inputs_counts_through_the_conversion(
        self, day_folder, person, tool, bin_box, clock
    ):
        # The four-source table from the probe: 300, 295, 305 and 38 pictures
        # through the conversion is the measured four-Clip merge, 938. The
        # lengths are deliberately not multiples of a frame, so a projection of
        # them would be a different number.
        table = (
            ("230000", 300, 9.87),
            ("231000", 295, 9.86),
            ("232000", 305, 10.14),
            ("233000", 38, 1.31),
        )
        for moment, converted, seconds in table:
            write_clip(
                person,
                f"Alif_260105_{moment}.mp4",
                tool,
                frames=converted,
                seconds=seconds,
                converted=converted,
            )

        engine = make_engine(day_folder, tool, bin_box, clock)
        healed = units_offered_by(
            engine, [str(path) for path in sorted(person.iterdir())]
        )
        prepared = healed.units

        assert sum(clip.facts.picture_count for clip in prepared) == 938
        # A length-times-thirty projection is deliberately a different figure, so
        # this cannot pass by restating the implementation.
        assert sum(round(clip.facts.seconds * 30) for clip in prepared) != 938

        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE, result.reason

    def test_a_clip_that_cannot_be_read_never_enters_the_claim(
        self, day_folder, person, tool, bin_box, clock
    ):
        # Only what was actually joined may be counted. The Clip nothing can be
        # read from is admitted as no unit at all, and the day is built from what
        # is left rather than being refused.
        write_clip(person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0)
        broken = write_clip(
            person, "Alif_260105_233000.mp4", tool, frames=150, seconds=5.0
        )
        del tool.media[str(broken)]

        engine = make_engine(day_folder, tool, bin_box, clock)
        healed = units_offered_by(
            engine, [str(path) for path in sorted(person.iterdir())]
        )

        assert sum(clip.facts.picture_count for clip in healed.units) == 300
        assert [clip.relative for clip in healed.clips if clip.lost] == [
            "Alif/Alif_260105_233000.mp4"
        ]

        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert broken.is_file()
        assert [os.path.basename(p) for p in bin_box.recycled] == [
            "Alif_260105_230000.mp4"
        ]

    def test_a_day_file_that_holds_937_of_938_pictures_is_refused(
        self, day_folder, person, tool, bin_box, clock
    ):
        table = (
            ("230000", 300, 9.87),
            ("231000", 295, 9.86),
            ("232000", 305, 10.14),
            ("233000", 38, 1.31),
        )
        for moment, converted, seconds in table:
            write_clip(
                person,
                f"Alif_260105_{moment}.mp4",
                tool,
                frames=converted,
                seconds=seconds,
                converted=converted,
            )
        real = tool.__call__

        def lose_one(command):
            outcome = real(command)
            if joins_the_day(command) and outcome.return_code == 0:
                tool.media[command[-1]] = (937, 937 / 30)
                tool.converted[command[-1]] = 937
            return outcome

        result = make_engine(day_folder, tool, bin_box, clock, runner=lose_one).run()

        assert result.exit_code == EXIT_STOPPED
        assert (
            "the day file has 937 pictures where the Clips it was built from have 938"
            in result.summary.unfinished[0]
        )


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

        clips = [str(path) for path in sorted(person.iterdir())]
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
        clips = [str(next(person.iterdir()))]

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

        # The Originals as themselves, then the emptied folder.
        assert sorted(path.name for path in bin_box.folder.iterdir()) == [
            "Alif",
            first.name,
            second.name,
        ]
        assert not first.exists() and not second.exists()

    def test_the_day_file_is_at_the_top_and_the_folder_is_in_the_bin(
        self, day_folder, person, tool, bin_box, clock
    ):
        write_clip(person, "Alif_260105_230000.mp4", tool)
        write_clip(person, "Alif_260105_233000.mp4", tool)

        make_engine(day_folder, tool, bin_box, clock).run()

        assert (day_folder / "Alif_20260105_230000.mp4").is_file()
        assert not person.exists()

    def test_a_failed_merge_keeps_every_original_and_removes_only_the_attempt(
        self, day_folder, person, tool, bin_box, clock
    ):
        first = write_clip(person, "Alif_260105_230000.mp4", tool)
        second = write_clip(person, "Alif_260105_233000.mp4", tool)

        def failing_merge(command):
            if "-filter_complex" in command:
                Path(command[-1]).write_bytes(b"half written")
                return test_seam.LegacyCommandOutcome(1, "encoder failed")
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
                return test_seam.LegacyCommandOutcome(1, "encoder failed")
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
                return test_seam.LegacyCommandOutcome(1, "encoder failed")
            return tool(command)

        make_engine(day_folder, tool, bin_box, clock, runner=failing_merge).run()
        make_engine(day_folder, tool, bin_box, clock, runner=failing_merge).run()

        lines = note_lines(day_folder)
        assert sum(1 for line in lines if line.startswith("SKIPPED")) == 1
        note = cleanup_engine.DayNote.load(str(day_folder))
        assert "Alif/Alif_260105_230000.mp4" not in note.handled_paths()
        assert "Alif/Alif_260105_233000.mp4" not in note.handled_paths()

    def test_a_refused_bin_keeps_every_original_and_the_day_is_still_finished(
        self, day_folder, person, tool, bin_box, clock
    ):
        # The merge succeeds and proves itself at the top, so the day file is
        # recorded there. Then the recycle helper refuses everything: nothing is
        # lost, the folder keeps both Originals, and the day is still finished
        # because the file it produced passed every check.
        write_clip(person, "Alif_260105_230000.mp4", tool)
        write_clip(person, "Alif_260105_233000.mp4", tool)
        first = person / "Alif_260105_230000.mp4"
        second = person / "Alif_260105_233000.mp4"

        def refuse(path):
            raise OSError("the recycle bin is unavailable")

        result = make_engine(day_folder, tool, bin_box, clock, recycle=refuse).run()

        assert result.exit_code == EXIT_COMPLETE
        assert first.is_file() and second.is_file()
        assert (day_folder / "Alif_20260105_230000.mp4").is_file()
        assert len(
            [line for line in note_lines(day_folder) if line.startswith("MERGED")]
        ) == 1


# ---------------------------------------------------------------------------
# A Clip that cannot be opened
# ---------------------------------------------------------------------------

class TestUnreadableClip:
    """A Clip nothing can be read from is named and left, never guessed at."""

    def test_an_unreadable_clip_is_named_and_left_untouched(
        self, day_folder, person, tool, bin_box, clock
    ):
        write_clip(person, "Alif_260105_230000.mp4", tool)
        broken = write_clip(person, "Alif_260105_233000.mp4", tool)
        del tool.media[str(broken)]

        result = make_engine(day_folder, tool, bin_box, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert broken.is_file()
        assert any(
            line.startswith("LOST") and "Alif_260105_233000.mp4" in line
            for line in note_lines(day_folder)
        )
        # Only the Clip that really became the day went to the bin.
        assert [os.path.basename(p) for p in bin_box.recycled] == [
            "Alif_260105_230000.mp4"
        ]

    def test_a_broken_clip_cannot_half_merge_the_rest_of_the_day(
        self, day_folder, person, tool, bin_box, clock
    ):
        good = write_clip(person, "Alif_260105_230000.mp4", tool)
        broken = write_clip(person, "Alif_260105_233000.mp4", tool)
        del tool.media[str(broken)]

        make_engine(day_folder, tool, bin_box, clock).run()

        # Nothing was merged around the broken Clip: one admitted unit takes the
        # one-Clip path, so no copy graph ever sees the Clip nothing can be read
        # from.
        assert tool.copies() == []
        assert not good.exists()
        assert broken.is_file()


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
        assert len(tool.copies()) == MERGE_GROUP_MAX_CLIPS + 1
        # Two group joins and the day join; every one of them copies streams.
        assert len(tool.joins()) == 3
        for join in tool.joins():
            assert join[join.index("-c") + 1] == "copy"
        assert (day_folder / "Alif_20260105_210000.mp4").is_file()

    def test_a_day_over_the_byte_budget_splits_by_size(
        self, day_folder, person, tool, bin_box, clock
    ):
        # Three clips, each a little over half the budget: no two fit one group.
        each = MERGE_GROUP_MAX_BYTES // 2 + 1
        write_clip(person, "Alif_260105_210000.mp4", tool, content=b"x" * each)
        write_clip(person, "Alif_260105_220000.mp4", tool, content=b"x" * each)
        write_clip(person, "Alif_260105_230000.mp4", tool, content=b"x" * each)

        engine = make_engine(day_folder, tool, bin_box, clock)
        paths = [str(path) for path in sorted(person.iterdir())]
        groups = engine._clip_groups(paths)

        assert [len(group) for group in groups] == [1, 1, 1]

    def test_a_single_clip_over_the_byte_budget_is_its_own_group(
        self, day_folder, person, tool, bin_box, clock
    ):
        huge = MERGE_GROUP_MAX_BYTES + 1
        write_clip(person, "Alif_260105_210000.mp4", tool, content=b"x" * 10)
        write_clip(person, "Alif_260105_220000.mp4", tool, content=b"x" * 10)

        engine = make_engine(day_folder, tool, bin_box, clock)
        paths = [str(path) for path in sorted(person.iterdir())]
        # A real huge file cannot be made cheaply, so the grouping is checked
        # through the same call the engine makes on real sizes.
        engine._size_of = lambda path: huge

        groups = engine._clip_groups(paths)

        assert [len(group) for group in groups] == [1, 1]

    def test_the_group_join_uses_the_demuxer_list_only_on_its_own_copies(
        self, day_folder, person, tool, bin_box, clock
    ):
        make_day_clips(person, tool, MERGE_GROUP_MAX_CLIPS + 1)

        make_engine(day_folder, tool, bin_box, clock).run()

        # The day's join lists this run's own group files, and it copies streams.
        join = tool.joins()[-1]
        assert join[join.index("-c") + 1] == "copy"
        listed = tool.joined_inputs[-1]
        assert len(listed) == 2
        assert all(
            os.path.basename(path).startswith(TEMP_PREFIX + "group-")
            for path in listed
        )


    def test_only_multi_group_joins_opt_into_copyts(
        self, day_folder, person, tool, bin_box, clock
    ):
        # Every Windows join keeps the copies' own presentation timestamps
        # from zero so an edit-list offset cannot add a seam frame.
        write_clip(person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0)
        write_clip(person, "Alif_260105_233000.mp4", tool, frames=150, seconds=5.0)
        make_engine(day_folder, tool, bin_box, clock).run()
        assert tool.joins()
        assert all("-copyts" in command for command in tool.joins())

        # A multi-group day opts every one of its group joins and its final
        # group join into -copyts so nested group timelines tile. Its Clips
        # belong to the same Recording Day as its Day Folder.
        multi_root = day_folder.parent / "multi"
        multi_day = multi_root / "Clips-20260105"
        multi_day.mkdir(parents=True)
        from core import recording_exclusion

        recording_exclusion.enroll_recording_root(str(multi_root))
        multi_person = multi_day / "Alif"
        multi_person.mkdir()
        multi_tool = type(tool)()
        make_day_clips(multi_person, multi_tool, MERGE_GROUP_MAX_CLIPS + 1)
        multi_bin = multi_root / "recycle-bin-multi"
        multi_bin.mkdir()
        make_engine(multi_day, multi_tool, multi_bin, type(clock)()).run()
        multi_joins = multi_tool.joins()
        assert len(multi_joins) >= 3
        assert all("-copyts" in command for command in multi_joins)


# ---------------------------------------------------------------------------
# The join places the pictures back to back
# ---------------------------------------------------------------------------

class TestTheJoinPlacesThePicturesBackToBack:
    """Every Clip ends where its pictures end, so no group carries a hole."""

    def _two_group_day(self, day_folder, person, tool):
        """Write a day that must be written as two groups: 10 s and 5 s of pictures.

        Twenty half-second Clips fill the first group (the cap is twenty Clips),
        and the five-second Clip opens the second. The measured day is therefore
        450 pictures over 15.000 seconds of pictures.
        """
        for index in range(20):
            moment = datetime.datetime(2026, 1, 5, 21, 0, 0) + datetime.timedelta(
                minutes=index
            )
            write_clip(
                person,
                "Alif_260105_" + moment.strftime("%H%M%S") + ".mp4",
                tool,
                frames=15,
                seconds=0.5,
            )
        write_clip(person, "Alif_260105_235500.mp4", tool, frames=150, seconds=5.0)
        return day_folder / "Alif_20260105_210000.mp4"

    def test_two_groups_of_ten_and_five_seconds_of_pictures_join_into_fifteen(
        self, day_folder, person, tool, bin_box, clock
    ):
        final = self._two_group_day(day_folder, person, tool)

        result = make_engine(day_folder, tool, bin_box, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert final.is_file()
        # Twenty-one copies, two group joins, one day join.
        assert len(tool.copies()) == 21
        assert len(tool.joins()) == 3
        # 450 pictures over 15.000 seconds: the sum of the two groups' pictures,
        # never the eighteen seconds the old join produced.
        groups = [
            tool.media[command[-1]]
            for command in tool.joins()[:2]
        ]
        assert groups == [(300, 10.0), (150, 5.0)]
        joined = tool.joins()[-1][-1]
        assert tool.media[joined] == (450, 15.0)

    def test_a_joined_day_with_an_empty_stretch_is_refused(
        self, day_folder, person, tool, bin_box, clock
    ):
        # The measured defect, written as a file: 450 pictures in an eighteen
        # second timeline is a three-second hole, and the day check refuses it.
        self._two_group_day(day_folder, person, tool)
        real = tool.__call__

        def hole_at_the_seam(command):
            outcome = real(command)
            if joins_the_day(command) and outcome.return_code == 0:
                tool.media[command[-1]] = (450, 18.0)
                tool.sound_ends[command[-1]] = 18.021354
            return outcome

        result = make_engine(
            day_folder, tool, bin_box, clock, runner=hole_at_the_seam
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert any(
            "the day file is 18.02 seconds long where its pictures are 15.00" in line
            for line in result.summary.unfinished
        )

    def test_each_clips_sound_is_padded_and_cut_at_its_own_pictures(
        self, day_folder, person, tool, bin_box, clock
    ):
        # The cut is per Clip, so the lengths sit in each copy's own chain: one
        # Clip's overrun can never push the next Clip's sound forward.
        write_clip(person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0)
        write_clip(person, "Alif_260105_233000.mp4", tool, frames=150, seconds=5.0)

        result = make_engine(day_folder, tool, bin_box, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        copies = tool.copies()
        assert len(copies) == 2
        graphs = [copy[copy.index("-filter_complex") + 1] for copy in copies]
        sounds = [copy[copy.index("-af") + 1] for copy in copies]
        assert (
            ",apad=whole_dur=10.000000,atrim=end=10.000000,"
            "asetpts=STARTPTS+N/SR/TB" in sounds[0]
        )
        assert (
            ",apad=whole_dur=5.000000,atrim=end=5.000000,"
            "asetpts=STARTPTS+N/SR/TB" in sounds[1]
        )
        # One pad and one cut per Clip, and never one of each for the join.
        assert sum(sound.count("apad=whole_dur=") for sound in sounds) == 2
        assert sum(sound.count("atrim=end=") for sound in sounds) == 2
        assert all("[0:a]" not in graph for graph in graphs)

    def test_the_day_note_reports_the_picture_length_not_the_file_length(
        self, day_folder, person, tool, bin_box, clock
    ):
        # The day file runs 20.021 seconds because the encoder pads its last sound
        # frame; the day it is, and the day the note reports, is twenty seconds.
        write_clip(person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0)
        write_clip(person, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0)
        real = tool.__call__

        def measured_tail(command):
            outcome = real(command)
            if joins_the_day(command) and outcome.return_code == 0:
                tool.sound_ends[command[-1]] = 20.021354
            return outcome

        make_engine(day_folder, tool, bin_box, clock, runner=measured_tail).run()

        merged = [
            line for line in note_lines(day_folder) if line.startswith("MERGED")
        ]
        assert len(merged) == 1
        assert "20.0 seconds" in merged[0]
        assert "20.02" not in merged[0]

    def test_a_days_single_clip_note_reports_the_picture_length_too(
        self, day_folder, person, tool, bin_box, clock
    ):
        write_clip(person, "Alif_260105_230000.mp4", tool, frames=255, seconds=10.2)

        make_engine(day_folder, tool, bin_box, clock).run()

        fixed = [
            line for line in note_lines(day_folder) if line.startswith("FIXED")
        ]
        assert len(fixed) == 1
        # A copied picture keeps its own rate, so ten and a fifth seconds of
        # pictures, never the 8.5 seconds a count over thirty would name.
        assert "10.2 seconds" in fixed[0]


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
        assert only_reads(tool.commands[commands_before:])
        assert (day_folder / "Alif_20260105_230000.mp4").is_file()

    def test_a_late_clip_is_left_where_it_is_and_no_second_day_file_is_built(
        self, day_folder, person, tool, bin_box, clock
    ):
        # 3.4: a second batch of Clips for a person whose day file is already at
        # the top is left exactly where it is. The day was handed over once, so
        # the cleanup never builds a second day file under a name of its own
        # choosing.
        write_clip(person, "Alif_260105_230000.mp4", tool)
        write_clip(person, "Alif_260105_233000.mp4", tool)
        assert make_engine(day_folder, tool, bin_box, clock).run().exit_code == EXIT_COMPLETE

        # A late Clip arrives after the day was handed over, in a folder the
        # recorder made again.
        person.mkdir()
        late = write_clip(person, "Alif_260105_235900.mp4", tool)
        result = make_engine(day_folder, tool, bin_box, clock).run()

        assert result.exit_code == EXIT_COMPLETE
        assert late.read_bytes() == b"clip bytes"
        assert sorted(path.name for path in day_folder.glob("Alif_2026*.mp4")) == [
            "Alif_20260105_230000.mp4"
        ]
        # No second merge and no second day file: the late Clip is not touched.
        assert len(tool.joins()) == 1
        assert len(tool.copies()) == 2

    def test_the_merged_file_is_never_an_input_to_the_next_merge(
        self, day_folder, person, tool, bin_box, clock
    ):
        write_clip(person, "Alif_260105_230000.mp4", tool)
        write_clip(person, "Alif_260105_233000.mp4", tool)
        make_engine(day_folder, tool, bin_box, clock).run()

        merged_path = str(day_folder / "Alif_20260105_230000.mp4")
        person.mkdir()
        write_clip(person, "Alif_260105_235900.mp4", tool)
        make_engine(day_folder, tool, bin_box, clock).run()

        # The merged file is never fed to a build again. A decode or a header read
        # that touches it is a check or a report, not a build, so only the writing
        # commands are asked.
        for command in tool.commands:
            if "-progress" in command or "-y" not in command:
                continue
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


def _make_clip_with_long_sound(path, size, rate, picture_seconds, sound_seconds):
    """Write one real Clip whose sound runs on past its pictures.

    This is the recorder shape the join defect came from: the picture stops when
    the stream did and the sound track keeps going. The video is written first
    and then given the longer sound, because one encode stops both streams
    together.
    """
    picture_only = str(path) + ".picture.mp4"
    wrote_picture = _make_clip(path, size, rate, picture_seconds)
    if not wrote_picture:
        return False
    os.replace(path, picture_only)
    completed = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y",
            "-i", picture_only,
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
            "-map", "0:v:0", "-map", "1:a:0",
            "-t", str(sound_seconds),
            "-c:v", "copy", "-c:a", "aac",
            str(path),
        ],
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    os.remove(picture_only)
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


def _decoded_with_conversion(path):
    """Decode *path* through the day's own conversion and return its count."""
    completed = subprocess.run(
        cleanup_engine.build_converted_count_command("ffmpeg", str(path)),
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return parse_decoded_facts(completed.stdout)


def _sound_end(path):
    """Decode *path*'s sound alone and return where it ends, in seconds."""
    completed = subprocess.run(
        cleanup_engine.build_sound_facts_command("ffmpeg", str(path)),
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return cleanup_engine.parse_sound_reading(
        completed.stdout, completed.returncode
    ).seconds


def _probe_streams(path):
    """Return each stream's own duration as the container records it."""
    completed = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "stream=codec_type,duration",
            "-of", "default=noprint_wrappers=1",
            str(path),
        ],
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    streams = {}
    current = None
    for line in completed.stdout.splitlines():
        key, _, value = line.partition("=")
        if key == "codec_type":
            current = value
            streams[current] = None
        elif key == "duration" and current:
            streams[current] = float(value)
    return streams


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="no recording tool on this machine",
)
def test_a_real_mixed_merge_is_one_uniform_file_of_the_right_pictures(tmp_path):
    """Two differently shaped Clips become one 720p, 30 fps file, pictures intact.

    The claim is each Clip's own count through the conversion, added by the same
    rule for both, and the day file must hold exactly that. The day's file length
    is its pictures' length plus at most one sound frame, because every Clip's
    sound was cut at its pictures.
    """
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

    expected_pictures = (
        _decoded_with_conversion(first).frame_count
        + _decoded_with_conversion(second).frame_count
    )

    bin_box = FakeBin(tmp_path / "recycle-bin")
    result = DayCleanup(
        str(day_folder),
        index_check=ready_index_check,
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
    final = day_folder / "Alif_20260105_230000.mp4"
    assert final.is_file()
    assert not first.exists() and not second.exists()
    assert not person.exists()

    shape = _probe_shape(final)
    assert shape["codec_name"] in ("hevc", "h264")
    assert (shape["width"], shape["height"]) == ("1280", "720")
    assert shape["r_frame_rate"] == "30/1"

    # Exact, with no allowance: the join copies pictures, it does not re-time them.
    assert _decode(final).frame_count == expected_pictures

    # The measured day length band: the pictures' own length within one picture
    # frame either way (the copies' 30 fps conversion can round one frame past
    # the sound's cut; the example day was measured 12.0 ms early), up to one
    # sound frame past it for the join.
    picture_length = expected_pictures / 30
    file_length = _sound_end(final)
    assert picture_length - 1 / 30 - 0.001 <= file_length
    assert file_length <= picture_length + SOUND_FRAME_SECONDS + 0.001

    merged = [line for line in note_lines(day_folder) if line.startswith("MERGED")]
    assert len(merged) == 1
    assert f"{picture_length:.1f} seconds" in merged[0]


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="no recording tool on this machine",
)
def test_a_real_25_fps_clip_counts_306_through_the_conversion(tmp_path):
    """A 25 fps, 10.2-second Clip is 255 pictures in itself and 306 in a day."""
    source = tmp_path / "Alif_260105_230000.mp4"
    clip_normalizer.reset_encoder_cache()
    if not _make_clip(source, "320x240", 25, 10.2):
        pytest.skip("the recording tool could not write a synthetic Clip")

    assert _decode(source).frame_count == 255
    assert _decoded_with_conversion(source).frame_count == 306
    # The same file measured through the engine's own readings.
    assert cleanup_engine.parse_decoded_facts(
        subprocess.run(
            cleanup_engine.build_converted_count_command("ffmpeg", str(source)),
            capture_output=True,
            text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout
    ).frame_count == 306


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="no recording tool on this machine",
)
def test_a_real_day_whose_clip_sound_outruns_its_pictures_has_no_hole(tmp_path):
    """Ten seconds of pictures with thirteen of sound join five more into fifteen.

    This is the measured defect and its fix, on the real tool. Cut at the
    pictures, the two groups' pictures land back to back: fifteen seconds and 450
    pictures, never eighteen seconds. The file is that picture length plus at most
    one sound frame.
    """
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    person = day_folder / "Alif"
    person.mkdir()
    first = person / "Alif_260105_230000.mp4"
    second = person / "Alif_260105_233000.mp4"
    clip_normalizer.reset_encoder_cache()
    if not _make_clip_with_long_sound(first, "320x240", 30, 10, 13):
        pytest.skip("the recording tool could not write a synthetic Clip")
    if not _make_clip(second, "320x240", 30, 5):
        pytest.skip("the recording tool could not write a synthetic Clip")

    expected_pictures = (
        _decoded_with_conversion(first).frame_count
        + _decoded_with_conversion(second).frame_count
    )
    assert expected_pictures == 450

    result = DayCleanup(
        str(day_folder),
        index_check=ready_index_check,
        recycle=FakeBin(tmp_path / "recycle-bin"),
        recycle_probe=lambda: None,
        growth_check_seconds=0.1,
        wait_poll_seconds=0.1,
        disk_warn_bytes=1024 ** 2,
        disk_stop_bytes=1024,
    ).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    final = day_folder / "Alif_20260105_230000.mp4"
    assert final.is_file()

    # The picture stream is exactly fifteen seconds of pictures, with no empty
    # stretch where the sound used to overrun. The sound is cut at those pictures
    # and may sit within one picture frame of them at the seam.
    streams = _probe_streams(final)
    assert streams["video"] == 15.0
    assert 15.0 - 1 / 30 - 0.001 <= streams["audio"] <= 15.0 + SOUND_FRAME_SECONDS + 0.001
    assert _decode(final).frame_count == 450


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
        index_check=ready_index_check,
        recycle=FakeBin(tmp_path / "recycle-bin"),
        recycle_probe=lambda: None,
        growth_check_seconds=0.1,
        wait_poll_seconds=0.1,
        disk_warn_bytes=1024 ** 2,
        disk_stop_bytes=1024,
    ).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    final = day_folder / "Alif_20260105_230000.mp4"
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
        index_check=ready_index_check,
        recycle=FakeBin(tmp_path / "recycle-bin"),
        recycle_probe=lambda: None,
        growth_check_seconds=0.1,
        wait_poll_seconds=0.1,
        disk_warn_bytes=1024 ** 2,
        disk_stop_bytes=1024,
    ).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    final = day_folder / "Alif_20260105_230000.mp4"
    probed = _probe_shape(final)
    assert (probed["width"], probed["height"]) == ("720", "1280")

# ---------------------------------------------------------------------------
# Ticket 14-04: merge order, exact count checks and equal-count seam controls
# ---------------------------------------------------------------------------

def _write_accounted_clip(folder, name, tool, frames, seconds=None):
    """Write a clip whose exact source timing is valid and contiguous.

    The bare decode and the re-timed conversion both count *frames* pictures;
    the container declares exactly that many 30 fps frames as its recording
    span, with one contiguous picture packet and matching sound. D7 is therefore
    already satisfied before any candidate count is injected.
    """
    declared = Fraction(frames, 30)
    if seconds is None:
        seconds = float(declared)
    path = write_clip(folder, name, tool, frames=frames, seconds=seconds)
    tool.source_timings[str(path)] = {
        "duration": declared,
        "video_time_base": (1, 30),
        "video_duration": declared,
        "packets": [(0, declared)],
        "audio": (0, declared),
    }
    return path


def _replace_joined_candidate(
    tool, *, stored_pictures, timeline_seconds, counted_pictures, sound_end
):
    """Return a runner that rewrites what the copying join wrote.

    *stored_pictures* is the ordinary decoded count the file holds.
    *counted_pictures* is what the day's 30 fps conversion counts. They differ
    when a seam gap or overlap changes presentation timing without adding or
    removing stored pictures. *sound_end* keeps the length and sound checks
    plausible so the count row is judged on its own where a test says so.
    """
    real = tool.__call__

    def runner(command):
        outcome = real(command)
        if joins_the_day(command) and outcome.return_code == 0:
            output = command[-1]
            tool.media[output] = (stored_pictures, timeline_seconds)
            tool.converted[output] = counted_pictures
            tool.sound_ends[output] = sound_end
        return outcome

    return runner


def _assert_originals_kept(day_folder, person, bin_box, originals):
    for original in originals:
        assert original.is_file()
        assert original.read_bytes() == b"clip bytes"
    assert bin_box.recycled == []
    assert not list(day_folder.glob("Alif_2026*.mp4"))
    assert not list(person.glob(TEMP_PREFIX + "*"))
    assert not [
        line
        for line in note_lines(day_folder)
        if line.startswith(("FIXED", "MERGED", "RECYCLED", "LOST", "EMPTY"))
    ]


class TestCandidateCountMismatch:
    """One extra or one fewer candidate picture fails neutrally, even with valid time."""

    @pytest.mark.parametrize("candidate_pictures", [599, 601])
    def test_one_extra_or_fewer_candidate_picture_fails_both_counts_neutrally(
        self, candidate_pictures, day_folder, person, tool, bin_box, clock
    ):
        first = _write_accounted_clip(
            person, "Alif_260105_230000.mp4", tool, frames=300
        )
        second = _write_accounted_clip(
            person, "Alif_260105_233000.mp4", tool, frames=300
        )
        candidate_seconds = candidate_pictures / 30
        runner = _replace_joined_candidate(
            tool,
            # Both the ordinary decode and the conversion see the injected count:
            # a real one-picture change in the stored stream, not a recount shift.
            stored_pictures=candidate_pictures,
            timeline_seconds=candidate_seconds,
            counted_pictures=candidate_pictures,
            # Plausible length and sound end, so only the exact count can refuse it.
            sound_end=candidate_seconds + 0.010,
        )

        result = make_engine(
            day_folder, tool, bin_box, clock, runner=runner
        ).run()

        assert result.exit_code == EXIT_STOPPED
        detail = result.summary.unfinished[0]
        assert (
            f"the day file has {candidate_pictures} pictures where the Clips it "
            f"was built from have 600" in detail
        )
        # Length, sound and source accounting were all plausible: the count row
        # alone refused it, so the failure is not hiding a time or sound cause.
        assert "wrong length" not in detail
        assert "numbers do not add up" not in detail
        assert "source time could not be verified" not in detail
        lowered = detail.lower()
        for direction in (
            "lost", "gained", "extra", "missing", "fewer", "more",
        ):
            assert direction not in lowered
        assert "lost pictures" not in (result.reason or "").lower()

        skipped = [
            line for line in note_lines(day_folder) if line.startswith("SKIPPED")
        ]
        assert len(skipped) == 1
        assert (
            f"the day file has {candidate_pictures} pictures where the Clips it "
            f"was built from have 600" in skipped[0]
        )
        assert "lost pictures" not in "\n".join(note_lines(day_folder)).lower()
        _assert_originals_kept(day_folder, person, bin_box, (first, second))


class TestJoinRecountControls:
    """A seam gap or overlap that keeps the stored count is still a bad join.

    Documented existing recount behaviour: measure_day_file counts the day file
    through the day's own 30-frames-a-second conversion, never its bare stored
    count. Changing only where the second copy starts by eight 30 fps steps
    leaves the 2,293 stored pictures untouched, yet the re-conversion counts
    2,301 with a gap and 2,285 with an overlap. The exact D2 rule compares that
    recounted figure against the sum of the checked copies (2,293) and refuses
    both. The time-only source fix changes D7, not D2, D3 or D4; these controls
    stand in for the previously rejected joins and must not become promotable.
    """

    def _nobody_shaped_day(self, person, tool):
        # Two healthy Clips whose re-timed copies total the supplied Nobody
        # candidate's 2,293 pictures: 1,325 + 968.
        first = _write_accounted_clip(
            person, "Alif_260105_230000.mp4", tool, frames=1325
        )
        second = _write_accounted_clip(
            person, "Alif_260105_233000.mp4", tool, frames=968
        )
        return (first, second)

    @pytest.mark.parametrize(
        "counted_pictures, timeline_delta",
        [(2301, Fraction(8, 30)), (2285, Fraction(-8, 30))],
        ids=["gap", "overlap"],
    )
    def test_equal_stored_count_gap_and_overlap_are_refused_by_exact_recount(
        self, counted_pictures, timeline_delta, day_folder, person, tool,
        bin_box, clock,
    ):
        originals = self._nobody_shaped_day(person, tool)
        timeline_seconds = float(Fraction(2293, 30) + timeline_delta)
        runner = _replace_joined_candidate(
            tool,
            stored_pictures=2293,
            timeline_seconds=timeline_seconds,
            counted_pictures=counted_pictures,
            # Plausible for the recounted picture length, so D2 alone decides.
            sound_end=timeline_seconds + 0.010,
        )

        result = make_engine(
            day_folder, tool, bin_box, clock, runner=runner
        ).run()

        assert result.exit_code == EXIT_STOPPED
        detail = result.summary.unfinished[0]
        assert (
            f"the day file has {counted_pictures} pictures where the Clips it "
            f"was built from have 2293" in detail
        )
        # The recount difference is the whole fault: the stored count stayed
        # 2293, while length and sound looked plausible for the recounted figure.
        assert "wrong length" not in detail
        assert "numbers do not add up" not in detail
        assert "source time could not be verified" not in detail
        assert "lost pictures" not in "\n".join(note_lines(day_folder)).lower()
        _assert_originals_kept(day_folder, person, bin_box, originals)

    @pytest.mark.parametrize(
        "timeline_delta", [Fraction(8, 30), Fraction(-8, 30)],
        ids=["gap", "overlap"],
    )
    def test_an_equal_count_join_gap_or_overlap_is_still_refused_by_length(
        self, timeline_delta, day_folder, person, tool, bin_box, clock
    ):
        # Count agreement is not timing agreement: keep the stored and recounted
        # count both at 2,293, but make the presentation timeline longer (gap) or
        # shorter (overlap). D2 passes; D3/D4 must still refuse the bad join.
        originals = self._nobody_shaped_day(person, tool)
        timeline_seconds = float(Fraction(2293, 30) + timeline_delta)
        runner = _replace_joined_candidate(
            tool,
            stored_pictures=2293,
            timeline_seconds=timeline_seconds,
            counted_pictures=2293,
            sound_end=timeline_seconds + 0.010,
        )

        result = make_engine(
            day_folder, tool, bin_box, clock, runner=runner
        ).run()

        assert result.exit_code == EXIT_STOPPED
        detail = result.summary.unfinished[0]
        assert "wrong length" in detail
        assert "seconds long where its pictures are" in detail
        # The count row passed; a separate timing/sound row refused the join.
        assert "where the Clips it was built from have" not in detail
        assert "lost pictures" not in "\n".join(note_lines(day_folder)).lower()
        _assert_originals_kept(day_folder, person, bin_box, originals)

    def test_a_count_match_never_bypasses_the_sound_end_check(
        self, day_folder, person, tool, bin_box, clock
    ):
        first = _write_accounted_clip(
            person, "Alif_260105_230000.mp4", tool, frames=300
        )
        second = _write_accounted_clip(
            person, "Alif_260105_233000.mp4", tool, frames=300
        )
        runner = _replace_joined_candidate(
            tool,
            stored_pictures=600,
            timeline_seconds=20.0,
            counted_pictures=600,
            sound_end=20.07,
        )

        result = make_engine(
            day_folder, tool, bin_box, clock, runner=runner
        ).run()

        assert result.exit_code == EXIT_STOPPED
        detail = result.summary.unfinished[0]
        assert "70.0 ms after its pictures" in detail
        assert "past the accepted limit of 50.0 ms" in detail
        assert "where the Clips it was built from have" not in detail
        assert "lost pictures" not in "\n".join(note_lines(day_folder)).lower()
        _assert_originals_kept(day_folder, person, bin_box, (first, second))


# Generated media with visible colour markers and audible tone markers, used
# only by the real-tool merge verification below.

def _make_marked_clip(path, rate, picture_seconds, color, frequency, sound_seconds):
    """Write one synthetic Clip with a solid colour and one pure tone.

    The colour marks the picture's place in the day; the frequency marks its
    sound. *sound_seconds* may be shorter or longer than *picture_seconds* to
    exercise the per-copy sound padding and cutting.
    """
    completed = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y",
            "-f", "lavfi",
            "-i", f"color=c={color}:s=320x240:r={rate}:d={picture_seconds}",
            "-f", "lavfi",
            "-i",
            f"sine=frequency={frequency}:sample_rate=48000:"
            f"duration={sound_seconds}",
            "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "libx264", "-preset", "ultrafast",
            "-pix_fmt", "yuv420p", "-c:a", "aac",
            str(path),
        ],
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return completed.returncode == 0


def _marked_palette(count):
    """Return (ffmpeg colour, expected RGB) pairs with well-separated hues."""
    palette = []
    for index in range(count):
        red, green, blue = colorsys.hsv_to_rgb(index / count, 0.95, 0.95)
        rgb = (round(red * 255), round(green * 255), round(blue * 255))
        palette.append(
            (f"0x{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}", rgb)
        )
    return palette


def _marked_frame_rgb(path, indices):
    """Return {frame_index: (r, g, b)} for the requested decoded frame numbers."""
    ordered = sorted(indices)
    expression = "+".join(f"eq(n\\,{index})" for index in ordered)
    completed = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-nostdin", "-v", "error",
            "-i", str(path),
            "-vf", f"select='{expression}',scale=1:1",
            "-fps_mode", "passthrough",
            "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
        ],
        capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert completed.returncode == 0, completed.stderr.decode(errors="replace")
    data = completed.stdout
    assert len(data) == 3 * len(ordered)
    return {
        index: tuple(data[offset:offset + 3])
        for index, offset in zip(ordered, range(0, len(data), 3))
    }


def _assert_marked_color(actual, palette, expected_index, max_distance=60):
    """Assert *actual* RGB is nearest to the expected palette entry."""
    distances = [
        sum((actual[channel] - rgb[channel]) ** 2 for channel in range(3))
        for _color, rgb in palette
    ]
    nearest = min(range(len(palette)), key=lambda index: distances[index])
    assert nearest == expected_index, (
        f"frame colour {actual} is nearest to marker {nearest}, "
        f"expected {expected_index}: {distances}"
    )
    assert distances[expected_index] <= max_distance ** 2


def _marked_audio_samples(path):
    """Return mono 48 kHz PCM laid on the file's packet timeline.

    Timestamp-aware resampling places each segment by its packet timestamps, the
    way a player lays sound on the presentation clock. A plain raw decode
    concatenates packet payloads and would count each AAC segment's priming as
    accumulating drift even when the file's own timeline is aligned.
    """
    completed = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-nostdin", "-v", "error",
            "-i", str(path), "-vn", "-ac", "1", "-ar", "48000",
            "-af", "aresample=async=1:min_hard_comp=0.0001:first_pts=0",
            "-f", "s16le", "-",
        ],
        capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert completed.returncode == 0, completed.stderr.decode(errors="replace")
    count = len(completed.stdout) // 2
    return struct.unpack(
        "<" + "h" * count, completed.stdout[:count * 2]
    )


def _marked_dominant_tone(samples, start_seconds, duration_seconds, frequencies):
    """Return (dominant candidate frequency, RMS) for one time window."""
    sample_rate = 48000
    start = max(0, int(start_seconds * sample_rate))
    end = min(
        len(samples),
        int((start_seconds + duration_seconds) * sample_rate),
    )
    segment = samples[start:end]
    if not segment:
        return None, 0.0
    rms = math.sqrt(sum(value * value for value in segment) / len(segment))
    best_frequency = None
    best_magnitude = -1.0
    for frequency in frequencies:
        omega = 2.0 * math.pi * frequency / sample_rate
        cosine_step = math.cos(omega)
        sine_step = math.sin(omega)
        cosine = 1.0
        sine = 0.0
        real = 0.0
        imaginary = 0.0
        for value in segment:
            real += value * cosine
            imaginary -= value * sine
            cosine, sine = (
                cosine * cosine_step - sine * sine_step,
                sine * cosine_step + cosine * sine_step,
            )
        magnitude = math.hypot(real, imaginary) / len(segment)
        if magnitude > best_magnitude:
            best_magnitude = magnitude
            best_frequency = frequency
    return best_frequency, rms


def _assert_marked_tone(samples, start_seconds, expected, frequencies,
                        duration_seconds=0.05):
    actual, rms = _marked_dominant_tone(
        samples, start_seconds, duration_seconds, frequencies
    )
    assert rms > 100.0, (
        f"no sound marker at {start_seconds:.2f} s (RMS {rms:.1f})"
    )
    assert actual == expected, (
        f"expected {expected} Hz at {start_seconds:.2f} s, heard {actual} Hz"
    )


def _marked_transition_time(
    samples, old_frequency, new_frequency, frequencies, near_seconds,
    span_seconds=0.15, step_seconds=0.005, window_seconds=0.04,
):
    """Return when the new tone first dominates near a join boundary."""
    assert _marked_dominant_tone(
        samples, near_seconds - span_seconds, window_seconds, frequencies
    )[0] == old_frequency
    time = max(0.0, near_seconds - span_seconds)
    stop = near_seconds + span_seconds
    while time <= stop:
        actual, rms = _marked_dominant_tone(
            samples, time, window_seconds, frequencies
        )
        if rms > 100.0 and actual == new_frequency:
            return time
        time += step_seconds
    raise AssertionError(
        f"tone never changed from {old_frequency} to {new_frequency} Hz "
        f"near {near_seconds:.2f} s"
    )


def _run_real_day(day_folder, bin_box, runner=None):
    options = dict(
        index_check=ready_index_check,
        recycle=bin_box,
        recycle_probe=lambda: None,
        growth_check_seconds=0.1,
        wait_poll_seconds=0.1,
        disk_warn_bytes=1024 ** 2,
        disk_stop_bytes=1024,
    )
    if runner is not None:
        options["runner"] = runner
    return DayCleanup(str(day_folder), **options).run()


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="no recording tool on this machine",
)
def test_a_real_one_group_mixed_rate_day_keeps_order_sound_and_exact_count(tmp_path):
    """Generated 30/25/50 fps Clips with short sound mismatches join in order.

    Clip 1 is 30 fps with matching picture and sound. Clip 2 is 25 fps with
    sound 0.1 s longer than its picture and an awkward 34-to-41 picture rate
    conversion. Clip 3 is 50 fps with sound 0.1 s shorter than its picture. The
    join must preserve every picture marker, cut Clip 2's extra sound at the
    join, pad Clip 3's shorter sound, and total the exact converted count.
    """
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    person = day_folder / "Alif"
    person.mkdir()
    clip_normalizer.reset_encoder_cache()
    day_clips = (
        ("Alif_260105_230000.mp4", 30, 1.2, "0xff0000", 440, 1.2, 36),
        ("Alif_260105_230200.mp4", 25, 1.36, "0x00ff00", 880, 1.46, 41),
        ("Alif_260105_230400.mp4", 50, 1.02, "0x0000ff", 1320, 0.92, 31),
    )
    expected_pictures = 0
    for name, rate, picture_seconds, color, frequency, sound_seconds, expected in day_clips:
        path = person / name
        if not _make_marked_clip(
            path, rate, picture_seconds, color, frequency, sound_seconds
        ):
            pytest.skip("the recording tool could not write a synthetic Clip")
        assert _decoded_with_conversion(path).frame_count == expected
        expected_pictures += expected
    assert expected_pictures == 108

    bin_box = FakeBin(tmp_path / "recycle-bin")
    result = _run_real_day(day_folder, bin_box)

    assert result.exit_code == EXIT_COMPLETE, result.reason
    final = day_folder / "Alif_20260105_230000.mp4"
    assert final.is_file()
    assert not person.exists()
    assert _decode(final).frame_count == 108
    assert _decoded_with_conversion(final).frame_count == 108

    # Picture order and markers on both sides of each awkward join boundary.
    palette = [
        ("red", (255, 0, 0)),
        ("green", (0, 255, 0)),
        ("blue", (0, 0, 255)),
    ]
    colors = _marked_frame_rgb(final, [0, 35, 36, 76, 77, 107])
    for frame, expected_index in (
        (0, 0), (35, 0), (36, 1), (76, 1), (77, 2), (107, 2),
    ):
        _assert_marked_color(colors[frame], palette, expected_index)

    # Sound markers, sound cut at the join and padded short sound.
    frequencies = [440, 880, 1320]
    samples = _marked_audio_samples(final)
    first_boundary = 36 / 30
    second_boundary = (36 + 41) / 30
    _assert_marked_tone(samples, 0.60, 440, frequencies)
    _assert_marked_tone(samples, first_boundary + (41 / 30) / 2, 880, frequencies)
    _assert_marked_tone(samples, second_boundary + 0.5, 1320, frequencies)
    # Clip 2's sound was 0.1 s longer than its picture; just after the join the
    # new marker must already be playing, not Clip 2's overrun.
    _assert_marked_tone(samples, second_boundary + 0.10, 1320, frequencies)
    transition_one = _marked_transition_time(
        samples, 440, 880, frequencies, first_boundary
    )
    transition_two = _marked_transition_time(
        samples, 880, 1320, frequencies, second_boundary
    )
    assert -0.03 <= transition_one - first_boundary <= 0.09
    assert -0.03 <= transition_two - second_boundary <= 0.09
    # Clip 3's 0.92 s sound on a 1.033 s picture is padded quiet at its end.
    _assert_marked_tone(samples, second_boundary + 0.75, 1320, frequencies)
    _quiet, quiet_rms = _marked_dominant_tone(
        samples, second_boundary + 0.97, 0.05, frequencies
    )
    assert quiet_rms < 100.0


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="no recording tool on this machine",
)
def test_a_real_multi_group_day_keeps_order_sound_and_exact_count(tmp_path):
    """Twenty-one tiny Clips force two Group Files, then one day join.

    Rates alternate 30/25/50 fps and every Clip converts to 12 pictures, so the
    exact total is 252 over 8.4 seconds. The last Clip of the first group has
    sound 0.1 s longer than its picture and the second group's only Clip has
    sound 0.1 s shorter, putting a mismatched, awkward join right on the group
    boundary. Frame colours and tone frequencies identify every Clip's order.
    """
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    person = day_folder / "Alif"
    person.mkdir()
    clip_normalizer.reset_encoder_cache()
    palette = _marked_palette(21)
    frequencies = [440 + 80 * index for index in range(21)]
    rates = [30, 25, 50]
    for index in range(21):
        moment = datetime.datetime(2026, 1, 5, 21, 0, 0) + datetime.timedelta(
            seconds=20 * index
        )
        name = "Alif_260105_" + moment.strftime("%H%M%S") + ".mp4"
        sound_seconds = 0.4
        if index == 19:
            sound_seconds = 0.5
        elif index == 20:
            sound_seconds = 0.3
        if not _make_marked_clip(
            person / name,
            rates[index % 3],
            0.4,
            palette[index][0],
            frequencies[index],
            sound_seconds,
        ):
            pytest.skip("the recording tool could not write a synthetic Clip")

    joins = []

    def recording_runner(command):
        outcome = cleanup_engine.run_bounded_cleanup_command(command)
        if is_a_join(command):
            list_path = command[command.index("-i") + 1]
            listed = [
                line.strip()[len("file '"):-1].replace("/", os.sep)
                for line in Path(list_path).read_text(encoding="utf-8").splitlines()
                if line.strip().startswith("file '")
            ]
            joins.append(
                (
                    command[-1],
                    listed,
                    command[command.index("-c") + 1]
                    if "-c" in command else "",
                )
            )
        return outcome

    bin_box = FakeBin(tmp_path / "recycle-bin")
    result = _run_real_day(day_folder, bin_box, runner=recording_runner)

    assert result.exit_code == EXIT_COMPLETE, result.reason
    final = day_folder / "Alif_20260105_210000.mp4"
    assert final.is_file()
    assert not person.exists()
    assert result.summary.merged == 1

    # Exact converted and stored counts.
    assert _decode(final).frame_count == 252
    assert _decoded_with_conversion(final).frame_count == 252
    streams = _probe_streams(final)
    # The copying join may carry one sound frame's timestamp offset from each
    # group; the exact picture count is already asserted above.
    assert 8.4 - 0.002 <= streams["video"] <= 8.4 + 2 * SOUND_FRAME_SECONDS + 0.002

    # Real multiple Group Files: two group joins of 20 and 1 copy, then the day
    # join of those two Group Files; every join copies streams.
    assert len(joins) == 3
    assert all(flag == "copy" for _output, _listed, flag in joins)
    group_joins = [
        item for item in joins if "group-" in os.path.basename(item[0])
    ]
    day_joins = [
        item for item in joins if "group-" not in os.path.basename(item[0])
    ]
    assert len(group_joins) == 2
    assert [len(item[1]) for item in group_joins] == [20, 1]
    assert len(day_joins) == 1
    assert len(day_joins[0][1]) == 2
    assert all(
        "group-" in os.path.basename(path) for path in day_joins[0][1]
    )
    assert all(
        "group-" not in os.path.basename(path)
        for item in group_joins for path in item[1]
    )

    # Colour markers at every Clip's middle, plus both sides of the group seam.
    midpoint_frames = [12 * index + 6 for index in range(21)]
    colors = _marked_frame_rgb(final, midpoint_frames)
    for index, frame in enumerate(midpoint_frames):
        _assert_marked_color(colors[frame], palette, index)
    seam_colors = _marked_frame_rgb(final, [239, 240])
    _assert_marked_color(seam_colors[239], palette, 19)
    _assert_marked_color(seam_colors[240], palette, 20)

    # Tone markers at every Clip's middle; the group seam joins Clip 19 to 20.
    samples = _marked_audio_samples(final)
    for index in range(21):
        _assert_marked_tone(
            samples, (12 * index + 6) / 30, frequencies[index], frequencies
        )
    group_boundary = 20 * 12 / 30
    transition = _marked_transition_time(
        samples, frequencies[19], frequencies[20], frequencies, group_boundary
    )
    assert -0.03 <= transition - group_boundary <= 0.09
    # Clip 19's longer sound was cut at the boundary; Clip 20's shorter sound
    # fills to its picture end with quiet padding.
    _assert_marked_tone(samples, group_boundary + 0.12, frequencies[20], frequencies)
    _quiet, quiet_rms = _marked_dominant_tone(
        samples, group_boundary + 0.37, 0.04, frequencies
    )
    assert quiet_rms < 100.0
