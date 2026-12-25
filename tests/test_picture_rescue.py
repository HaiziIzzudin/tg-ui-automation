"""Tests for the Picture Rescue: keeping a Clip's real sound with a black picture.

A Clip with real sound and no keepable picture is rescued, never dropped: its
sound is kept and a black picture of the same length is built in the day's box,
at 30 frames a second. The rescued unit then joins the assembly like any other
verified copy, so the day file always exists and always has pictures.

The rescue is the last step before any drop, so `LOST` means one thing only:
nothing in the Clip was ever recorded or can be read. A Clip holding neither a
real picture nor real sound is an Empty Clip (ticket 01) and is never rescued.

The note names each rescued Clip once with the `BLACK` kind, which mirrors
`SILENCE`: it is not a done mark, so a later run may see it again.
"""
import array
import datetime
import math
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from core import cleanup_engine
from core import clip_normalizer
from core import config
from core.cleanup_engine import (
    BLACK_PICTURE_NOTE,
    DAY_NOTE_NAME,
    EXIT_COMPLETE,
    EXIT_STOPPED,
    NOTE_BLACK,
    NOTE_EMPTY,
    NOTE_LOST,
    DayNote,
)

from test_cleanup_engine import (
    DAY_FOLDER_NAME,
    FakeClock,
    FakeRecordingTool,
    SOUND_CORRUPT,
    make_engine,
    note_lines,
    ready_index_check,
    snapshot,
    summary_payloads,
    write_clip,
)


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


def write_voice_clip(folder, name, tool, *, seconds=67.63, peak_db=-20.0):
    """Write `---_dot_dot_dot_---`'s shape: no picture track, real live voice."""
    path = write_clip(folder, name, tool, frames=0, seconds=seconds)
    tool.pictureless.add(str(path))
    tool.peaks[str(path)] = peak_db
    return path


def black_lines(day_folder):
    return [line for line in note_lines(day_folder) if line.startswith(NOTE_BLACK)]


def note_kinds(day_folder, kind):
    return [line for line in note_lines(day_folder) if line.startswith(kind)]


def commands_saying(tool, needle):
    return [command for command in tool.commands if needle in " ".join(command)]


def _sound_only_builds(tool):
    return [
        command
        for command in tool.commands
        if "-vn" in command
        and "-af" in command
        and str(command[-1]).endswith(".mp4")
    ]


def written_media(tool, day_name):
    """Return the (frames, seconds) the fake answered for the day file *day_name*.

    The file is written under a temporary name that carries this run's own token
    in front of the real name, so the ending is what is matched; a plain name
    answers only a file the fake knows by exactly that name.
    """
    for path, facts in tool.media.items():
        base = os.path.basename(path)
        if base == day_name:
            return facts
        if not base.startswith(cleanup_engine.TEMP_PREFIX):
            continue
        inner = base[len(cleanup_engine.TEMP_PREFIX):]
        token = re.match(r"^[0-9a-f]{8}-", inner)
        if token and inner[token.end():] == day_name:
            return facts
    return None


# ---------------------------------------------------------------------------
# The command the rescue writes
# ---------------------------------------------------------------------------

class TestTheBlackPictureCommand:
    def test_it_builds_a_black_picture_in_the_days_box_at_the_sounds_length(self):
        command = clip_normalizer.build_black_picture_command(
            "ffmpeg",
            "clip.mp4",
            "black.mp4",
            67.63,
            datetime.datetime(2026, 1, 5, 23, 15),
            clip_normalizer.LANDSCAPE,
            encoder=clip_normalizer.CPU_ENCODER,
        )

        text = " ".join(command)
        frames = round(67.63 * clip_normalizer.TARGET_FRAME_RATE)
        length = frames / clip_normalizer.TARGET_FRAME_RATE
        # The synthetic picture is the box's own size, the day's rate, and a
        # length on the day's own grid, so it cannot round to another count.
        assert f"s=1280x720" in text
        assert "r=30" in text
        assert f"d={length:.6f}" in text
        # The real sound is the one this Clip recorded, loudness treated.
        assert "-i" in command and "clip.mp4" in command
        assert "[0:v]" in text and "[1:a]" in text
        assert clip_normalizer.AUDIO_NORMALIZER in text
        assert command[-1] == "black.mp4"
        assert "-c:v" in command and "libx264" in command
        assert clip_normalizer.TARGET_PIXEL_FORMAT in command

    def test_a_portrait_day_is_built_portrait(self):
        command = clip_normalizer.build_black_picture_command(
            "ffmpeg",
            "clip.mp4",
            "black.mp4",
            10.0,
            datetime.datetime(2026, 1, 5, 23, 15),
            clip_normalizer.PORTRAIT,
            encoder=clip_normalizer.CPU_ENCODER,
        )

        assert "s=720x1280" in " ".join(command)

    def test_a_tail_between_frames_rounds_the_built_picture_up_and_only_pads(self):
        # 5.01 seconds sits between day frames 150 (5.0 s) and 151 (5.0333 s).
        # The picture must cover the whole real sound by rounding up, and the
        # sound chain must pad the added tail with silence rather than trim the
        # rescued sound back to a shorter frame count.
        command = clip_normalizer.build_black_picture_command(
            "ffmpeg",
            "clip.mp4",
            "black.mp4",
            5.01,
            datetime.datetime(2026, 1, 5, 23, 15),
            clip_normalizer.LANDSCAPE,
            encoder=clip_normalizer.CPU_ENCODER,
        )

        text = " ".join(command)
        length = 151 / clip_normalizer.TARGET_FRAME_RATE
        assert f"d={length:.6f}" in text
        assert f"apad=whole_dur={length:.6f}" in text
        assert "atrim=" not in text

    def test_an_exact_frame_length_is_not_rounded_up_by_floating_noise(self):
        command = clip_normalizer.build_black_picture_command(
            "ffmpeg",
            "clip.mp4",
            "black.mp4",
            1.0,
            datetime.datetime(2026, 1, 5, 23, 15),
            clip_normalizer.LANDSCAPE,
            encoder=clip_normalizer.CPU_ENCODER,
        )

        assert f"d={1.0:.6f}" in " ".join(command)
        assert f"apad=whole_dur={1.0:.6f}" in " ".join(command)

    def test_a_rewrite_can_target_the_proved_picture_end_for_the_sound(self):
        command = clip_normalizer.build_black_picture_command(
            "ffmpeg",
            "clip.mp4",
            "black.mp4",
            5.01,
            datetime.datetime(2026, 1, 5, 23, 15),
            clip_normalizer.LANDSCAPE,
            encoder=clip_normalizer.CPU_ENCODER,
            sound_seconds=5.0,
        )

        text = " ".join(command)
        length = 151 / clip_normalizer.TARGET_FRAME_RATE
        assert f"d={length:.6f}" in text
        assert "apad=whole_dur=5.000000" in text
        assert "atrim=" not in text

    def test_the_sound_only_command_carries_no_picture_at_all(self):
        command = clip_normalizer.build_sound_only_command(
            "clip.mp4",
            "sound.mp4",
            67.63,
            datetime.datetime(2026, 1, 5, 23, 15),
            tool_path="ffmpeg",
        )

        text = " ".join(command)
        assert "-vn" in command
        assert "0:v" not in text
        assert "-map" in command and "0:a:0" in command
        assert clip_normalizer.AUDIO_NORMALIZER in text
        assert command[-1] == "sound.mp4"


# ---------------------------------------------------------------------------
# A pictureless day is rescued, never dropped
# ---------------------------------------------------------------------------

class TestAPicturelessDayIsRescued:
    """Windows picture-first supersedes the black-picture rescue."""

    def test_the_measured_pictureless_day_is_omitted_and_retained(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        voice = write_voice_clip(person, "Alif_260105_231500.mp4", tool)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert not (day_folder / "Alif_20260105_231500.mp4").exists()
        assert not commands_saying(tool, "color=c=black")
        assert not commands_saying(tool, "black-")
        assert engine.ladder_steps(voice) == ("R0",)
        assert black_lines(day_folder) == []
        assert not voice.exists()
        assert note_kinds(day_folder, cleanup_engine.NOTE_PICTURELESS)
        assert note_kinds(day_folder, cleanup_engine.NOTE_RECYCLED)
        assert note_kinds(day_folder, NOTE_EMPTY) == []
        assert note_kinds(day_folder, NOTE_LOST) == []
        payload = summary_payloads(day_folder)[-1]
        assert "complete=yes" in payload
        assert "lost=0" in payload
        assert "missing=0" in payload
        assert sorted(path.name for path in bin_folder.iterdir()) == sorted(
            [person.name, voice.name]
        )
        assert not person.exists()

    def test_a_zero_picture_clip_with_real_sound_is_omitted_too(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        path = write_clip(person, "Alif_260105_231500.mp4", tool, frames=0, seconds=12.0)
        tool.peaks[str(path)] = -20.0
        tool.tolerant_reads_return_nothing.add(str(path))
        tool.cut_plan[str(path)] = []

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert not (day_folder / "Alif_20260105_231500.mp4").exists()
        assert not path.exists()
        assert (bin_folder / path.name).is_file()
        assert black_lines(day_folder) == []
        assert note_kinds(day_folder, cleanup_engine.NOTE_PICTURELESS)

    def test_a_mixed_picture_day_keeps_only_the_real_picture_unit(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        upright = write_clip(person, "Alif_260105_231500.mp4", tool)
        tool.shapes[str(upright)] = clip_normalizer.PORTRAIT
        voice = write_voice_clip(person, "Alif_260105_232000.mp4", tool, seconds=5.0)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert (day_folder / "Alif_20260105_231500.mp4").is_file()
        assert not voice.exists()
        assert (bin_folder / voice.name).is_file()
        assert not commands_saying(tool, "color=c=black")
        assert black_lines(day_folder) == []


# ---------------------------------------------------------------------------
# The rescue counts in the day's own numbers
# ---------------------------------------------------------------------------

class TestTheBuiltPictureCountsInTheDay:
    """On Windows sound-only Clips add no unit and no built black picture."""

    def test_a_mixed_day_holds_only_the_real_pictures(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0)
        voice = write_voice_clip(person, "Alif_260105_232000.mp4", tool, seconds=5.0)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        final = day_folder / "Alif_20260105_231500.mp4"
        assert final.is_file()
        assert written_media(tool, final.name)[0] == 300
        payload = summary_payloads(day_folder)[-1]
        assert "complete=yes" in payload
        assert "missing=0" in payload
        assert black_lines(day_folder) == []
        assert not voice.exists()
        assert (bin_folder / voice.name).is_file()

    def test_a_mixed_day_recording_order_ignores_the_omitted_voice_clip(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        voice = write_voice_clip(person, "Alif_260105_230000.mp4", tool, seconds=5.01)
        real = write_clip(person, "Alif_260105_232000.mp4", tool, frames=300, seconds=10.0)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        # The first contributing unit names the day, not the omitted voice Clip.
        final = day_folder / "Alif_20260105_232000.mp4"
        assert final.is_file()
        assert written_media(tool, final.name)[0] == 300
        assert not voice.exists() and not real.exists()
        assert (bin_folder / voice.name).is_file()
        assert black_lines(day_folder) == []

    def test_a_wholly_pictureless_day_builds_no_output_even_with_switch(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        voice = write_voice_clip(person, "Alif_260105_231500.mp4", tool, seconds=5.01)

        engine = make_engine(
            day_folder, tool, bin_folder, clock, pictureless_day_file="sound-only"
        )
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert not list(day_folder.glob("Alif_20260105_*.mp4"))
        assert not voice.exists()
        assert (bin_folder / voice.name).is_file()
        assert _sound_only_builds(tool) == []
        assert black_lines(day_folder) == []

    def test_a_mixed_day_never_turns_into_sound_only(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0)
        voice = write_voice_clip(person, "Alif_260105_232000.mp4", tool, seconds=5.01)

        engine = make_engine(
            day_folder, tool, bin_folder, clock, pictureless_day_file="sound-only"
        )
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        final = day_folder / "Alif_20260105_231500.mp4"
        assert final.is_file()
        assert written_media(tool, final.name)[0] == 300
        assert _sound_only_builds(tool) == []
        assert black_lines(day_folder) == []
        assert not voice.exists()
        assert (bin_folder / voice.name).is_file()


# ---------------------------------------------------------------------------
# A refused Built Picture: one proved rewrite, and honest failure reports
# ---------------------------------------------------------------------------

def _shorten_built_sound(tool, *, every=False, short_seconds=0.0007):
    """Shorten a written Built Picture's sound after the tool reports success."""
    real = tool.__call__
    builds = []

    def runner(command):
        outcome = real(command)
        if (
            outcome.return_code == 0
            and "color=c=black" in " ".join(command)
            and command[-1] != "-"
        ):
            builds.append(list(command))
            output = command[-1]
            length = tool.sound_ends[output]
            if every or len(builds) == 1:
                tool.sound_ends[output] = length - short_seconds
        return outcome

    runner.builds = builds
    return runner


def _refuse_rewrite_write(tool):
    """Write the first Built Picture, then make its one rewrite fail to write."""
    from core import test_seam

    real = tool.__call__
    builds = []

    def runner(command):
        if "color=c=black" in " ".join(command) and command[-1] != "-":
            if builds:
                builds.append(list(command))
                return test_seam.LegacyCommandOutcome(1, "disk full")
            outcome = real(command)
            builds.append(list(command))
            output = command[-1]
            tool.sound_ends[output] = tool.sound_ends[output] - 0.0007
            return outcome
        return real(command)

    runner.builds = builds
    return runner


class TestARefusedBuiltPicture:
    """Windows picture-first never writes the Built Picture these used to test."""

    def test_windows_never_writes_a_built_picture_even_when_proof_fails(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        voice = write_voice_clip(person, "Alif_260105_231500.mp4", tool, seconds=5.01)
        runner = _shorten_built_sound(tool)

        result = make_engine(
            day_folder, tool, bin_folder, clock, runner=runner
        ).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert runner.builds == []
        assert not (day_folder / "Alif_20260105_231500.mp4").exists()
        assert not voice.exists()
        assert (bin_folder / voice.name).is_file()
        assert note_kinds(day_folder, cleanup_engine.NOTE_PICTURELESS)
        assert note_kinds(day_folder, NOTE_BLACK) == []
        assert note_kinds(day_folder, "LOST") == []
        assert note_kinds(day_folder, "EMPTY") == []

    def test_a_failing_built_picture_write_cannot_block_a_pictureless_day(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        voice = write_voice_clip(person, "Alif_260105_231500.mp4", tool, seconds=5.01)
        real = tool.__call__

        def rescue_write_fails(command):
            if "color=c=black" in " ".join(command) and command[-1] != "-":
                raise OSError("the recording tool could not be started")
            return real(command)

        result = make_engine(
            day_folder, tool, bin_folder, clock, runner=rescue_write_fails
        ).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert not voice.exists()
        assert (bin_folder / voice.name).is_file()
        assert not (day_folder / "Alif_20260105_231500.mp4").exists()
        assert result.summary.unfinished == ()

    def test_an_unavailable_sound_clock_proof_does_not_rewrite_or_block(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        voice = write_voice_clip(person, "Alif_260105_231500.mp4", tool, seconds=5.01)
        base = _shorten_built_sound(tool)
        from core import test_seam

        def runner(command):
            if (
                "-show_entries" in command
                and os.path.basename(str(command[-1])).startswith(
                    cleanup_engine.TEMP_PREFIX
                )
            ):
                return test_seam.LegacyCommandOutcome(1, "no timing")
            return base(command)

        result = make_engine(
            day_folder, tool, bin_folder, clock, runner=runner
        ).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert base.builds == []
        assert not voice.exists()
        assert (bin_folder / voice.name).is_file()
        assert not (day_folder / "Alif_20260105_231500.mp4").exists()


# ---------------------------------------------------------------------------
# The rescue is the last step before a drop
# ---------------------------------------------------------------------------

class TestTheRescueIsTheLastStepBeforeADrop:
    def test_a_picture_that_cannot_be_kept_but_has_real_sound_is_omitted(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        rotten = write_clip(person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0)
        tool.damaged_clips.add(str(rotten))
        tool.tolerant_reads_return_nothing.add(str(rotten))
        tool.declared[str(rotten)] = 10.0

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert not (day_folder / "Alif_20260105_231500.mp4").exists()
        assert black_lines(day_folder) == []
        assert not rotten.exists()
        assert (bin_folder / rotten.name).is_file()
        assert note_kinds(day_folder, cleanup_engine.NOTE_PICTURELESS)
        assert [line for line in note_lines(day_folder) if line.startswith(NOTE_LOST)] == []

    def test_a_clip_with_neither_picture_nor_real_sound_is_lost_not_rescued(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)
        rotten = write_clip(person, "Alif_260105_232000.mp4", tool, frames=300, seconds=10.0)
        tool.damaged_clips.add(str(rotten))
        tool.tolerant_reads_return_nothing.add(str(rotten))
        tool.sounds[str(rotten)] = SOUND_CORRUPT
        tool.declared[str(rotten)] = 10.0

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        assert black_lines(day_folder) == []
        assert commands_saying(tool, "color=c=black") == []
        assert len([line for line in note_lines(day_folder) if line.startswith(NOTE_LOST)]) == 1


# ---------------------------------------------------------------------------
# An Empty Clip is never a rescue
# ---------------------------------------------------------------------------

class TestAnEmptyClipIsNeverRescued:
    def test_no_picture_and_no_real_sound_stays_empty(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)
        empty = write_voice_clip(
            person, "Alif_260105_232000.mp4", tool, seconds=33.29, peak_db=-91.0
        )

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        assert [line for line in note_lines(day_folder) if line.startswith(NOTE_EMPTY)]
        assert black_lines(day_folder) == []
        assert commands_saying(tool, "color=c=black") == []
        assert engine.ladder_steps(empty) == ("R0",)


# ---------------------------------------------------------------------------
# Generated media: the known sound tail survives into the mixed day file
# ---------------------------------------------------------------------------

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
needs_media_tools = pytest.mark.skipif(
    FFMPEG is None or FFPROBE is None,
    reason="ffmpeg and ffprobe are not on PATH",
)


def _run_media(command):
    subprocess.run(
        command,
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _probe_duration(path):
    completed = subprocess.run(
        [
            FFPROBE, "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return float(completed.stdout.strip())


def _stream_facts(path):
    completed = subprocess.run(
        [
            FFPROBE, "-v", "error", "-show_entries",
            "stream=codec_type,width,height,r_frame_rate,nb_frames,duration",
            "-of", "compact=p=0:nk=0", str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    streams = {}
    for line in completed.stdout.splitlines():
        fields = dict(part.split("=", 1) for part in line.split("|") if "=" in part)
        kind = fields.get("codec_type")
        if kind:
            streams[kind] = fields
    return streams


def _decode_mono_samples(path):
    completed = subprocess.run(
        [
            FFMPEG, "-v", "error", "-i", str(path), "-map", "0:a:0",
            "-ac", "1", "-ar", "48000", "-f", "s16le", "-",
        ],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    samples = array.array("h")
    samples.frombytes(completed.stdout)
    return samples


def _tone_magnitude(segment, frequency, rate=48000):
    if not segment:
        return 0.0
    angle = 2 * math.pi * frequency / rate
    coefficient = 2 * math.cos(angle)
    first = second = 0.0
    for value in segment:
        total = value + coefficient * first - second
        second = first
        first = total
    power = first * first + second * second - coefficient * first * second
    return math.sqrt(max(0.0, power)) / len(segment)


def _samples_rms(segment):
    if not segment:
        return 0.0
    return math.sqrt(sum(value * value for value in segment) / len(segment))


@needs_media_tools
def test_generated_mixed_day_retains_the_known_tail_and_full_sound_span(tmp_path):
    day_folder = tmp_path / "2026-11-06-20261106"
    person = day_folder / "Alif"
    person.mkdir(parents=True)
    bin_folder = tmp_path / "recycle-bin"
    bin_folder.mkdir()

    # A healthy pictured Clip: 15 frames (0.5 s) of 220 Hz sound.
    pictured = person / "Alif_261106_230000.mp4"
    _run_media([
        FFMPEG, "-v", "error", "-y",
        "-f", "lavfi", "-i", "testsrc=size=320x240:rate=30:duration=0.5",
        "-f", "lavfi",
        "-i", "sine=frequency=220:sample_rate=48000:duration=0.5",
        "-frames:v", "15", "-c:v", "libx264", "-preset", "ultrafast",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", str(pictured),
    ])

    # A voice-only Clip whose recognizable 880 Hz tail ends at 1.012 s, between
    # day frames 30 (1.0 s) and 31 (1.0333 s). It must round up to 31 frames,
    # never down to 30 and cut the tail.
    voice = person / "Alif_261106_231000.mp4"
    _run_media([
        FFMPEG, "-v", "error", "-y",
        "-f", "lavfi",
        "-i", "sine=frequency=440:sample_rate=48000:duration=0.95",
        "-f", "lavfi",
        "-i", "sine=frequency=880:sample_rate=48000:duration=0.062",
        "-filter_complex", "[0:a][1:a]concat=n=2:v=0:a=1[a]",
        "-map", "[a]", "-c:a", "aac", "-b:a", "192k", str(voice),
    ])
    healthy_seconds = _probe_duration(pictured)
    voice_seconds = _probe_duration(voice)
    assert healthy_seconds == pytest.approx(0.5, abs=0.02)
    assert voice_seconds == pytest.approx(1.012, abs=0.02)

    def recycle(path):
        shutil.move(str(path), str(bin_folder / os.path.basename(str(path))))

    clip_normalizer.reset_encoder_cache()
    engine = cleanup_engine.DayCleanup(
        str(day_folder),
        index_check=ready_index_check,
        recycle=recycle,
        recycle_probe=lambda: None,
        growth_check_seconds=0.0,
        wait_poll_seconds=0.0,
        disk_warn_bytes=1024 ** 2,
        disk_stop_bytes=1024,
    )
    result = engine.run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    final = day_folder / "Alif_20261106_230000.mp4"
    assert final.is_file()
    # Windows picture-first treats the audio-only Clip as broken and recycles it.
    assert not voice.exists()
    assert (bin_folder / voice.name).is_file()
    assert black_lines(day_folder) == []
    assert note_kinds(day_folder, cleanup_engine.NOTE_PICTURELESS)

    streams = _stream_facts(final)
    video = streams["video"]
    assert int(video["width"]) == clip_normalizer.LANDSCAPE.width
    assert int(video["height"]) == clip_normalizer.LANDSCAPE.height
    assert video["r_frame_rate"] == "30/1"
    # Only the healthy Clip's 15 real pictures are in the day file.
    assert int(video["nb_frames"]) == 15
    expected_picture_seconds = 15 / clip_normalizer.TARGET_FRAME_RATE
    assert float(video["duration"]) == pytest.approx(expected_picture_seconds, abs=0.05)

    audio_seconds = float(streams["audio"]["duration"])
    assert audio_seconds == pytest.approx(healthy_seconds, abs=0.06)

    samples = _decode_mono_samples(final)
    rate = 48000
    window = 480  # 10 ms
    labels = []
    for start in range(0, len(samples) - window + 1, window):
        segment = samples[start:start + window]
        rms = _samples_rms(segment)
        label = None
        if rms > 1500:
            magnitudes = {
                frequency: _tone_magnitude(segment, frequency)
                for frequency in (220, 440, 880)
            }
            label = max(magnitudes, key=magnitudes.get)
        labels.append((start / rate, label, rms))

    assert any(label == 220 for _, label, _ in labels)
    assert not any(label == 440 for _, label, _ in labels)
    assert not any(label == 880 for _, label, _ in labels)


# ---------------------------------------------------------------------------
# The BLACK kind and the switch
# ---------------------------------------------------------------------------

class TestTheBlackKind:
    def test_black_is_a_known_kind_that_is_not_a_done_mark(self, tmp_path):
        note = tmp_path / DAY_NOTE_NAME
        note.write_text(
            f"{NOTE_BLACK}  Alif/Alif_260105_231500.mp4  {BLACK_PICTURE_NOTE}\n",
            encoding="utf-8",
        )

        loaded = DayNote.load(str(tmp_path))

        assert loaded.count(NOTE_BLACK) == 1
        assert "Alif/Alif_260105_231500.mp4" not in loaded.handled_paths()

    def test_the_kind_is_registered_wherever_kinds_are_listed(self):
        assert NOTE_BLACK in cleanup_engine.NOTE_KINDS
        assert NOTE_BLACK not in cleanup_engine._DONE_KINDS

    def test_the_sentence_is_the_one_the_design_pins(self):
        # The final wording ticket 08 fixed: the sentence names the Clip it sits
        # beside, and the day file the rescue really wrote.
        assert BLACK_PICTURE_NOTE == (
            "no picture was ever recorded in this Clip, so the day file carries "
            "a black picture in its place"
        )


class TestThePicturelessDayFileSwitch:
    def test_the_setting_reads_both_answers_and_falls_back_with_a_warning(self, caplog):
        assert config.parse_pictureless_day_file("black") == "black"
        assert config.parse_pictureless_day_file("SOUND-ONLY") == "sound-only"
        assert config.parse_pictureless_day_file(" sound-only ") == "sound-only"
        with caplog.at_level("WARNING"):
            assert config.parse_pictureless_day_file("silent") == "black"
        assert any("CLEANUP_PICTURELESS_DAY_FILE" in line for line in caplog.text.splitlines())

    def test_the_engine_takes_the_live_answer_for_an_unknown_word(
        self, day_folder, tool, clock
    ):
        engine = make_engine(
            day_folder, tool, None, clock, pictureless_day_file="sometimes"
        )

        assert engine.pictureless_day_file == "black"

    def test_the_hand_run_hands_its_setting_to_the_engine(self, monkeypatch):
        monkeypatch.setenv("CLEANUP_PICTURELESS_DAY_FILE", "sound-only")
        assert config.Config().pictureless_day_file == "sound-only"
        monkeypatch.delenv("CLEANUP_PICTURELESS_DAY_FILE")
        assert config.Config().pictureless_day_file == "black"

    def test_sound_only_switch_builds_no_output_on_windows(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        voice = write_voice_clip(person, "Alif_260105_231500.mp4", tool)

        engine = make_engine(
            day_folder, tool, bin_folder, clock, pictureless_day_file="sound-only"
        )
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert not list(day_folder.glob("Alif_20260105_*.mp4"))
        assert _sound_only_builds(tool) == []
        assert black_lines(day_folder) == []
        assert not voice.exists()
        assert (bin_folder / voice.name).is_file()

    def test_a_sound_only_switch_day_never_writes_or_blocks(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        voice = write_voice_clip(person, "Alif_260105_231500.mp4", tool)

        result = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            pictureless_day_file="sound-only",
        ).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert not (day_folder / "Alif_20260105_231500.mp4").exists()
        assert not voice.exists()
        assert (bin_folder / voice.name).is_file()

    def test_a_mixed_day_omits_the_sound_only_clip_with_switch(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0)
        voice = write_voice_clip(person, "Alif_260105_232000.mp4", tool, seconds=5.0)

        engine = make_engine(
            day_folder, tool, bin_folder, clock, pictureless_day_file="sound-only"
        )
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        final = day_folder / "Alif_20260105_231500.mp4"
        assert final.is_file()
        assert written_media(tool, final.name)[0] == 300
        assert black_lines(day_folder) == []
        assert _sound_only_builds(tool) == []
        assert not voice.exists()
        assert (bin_folder / voice.name).is_file()
