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
    def test_the_measured_pictureless_day_ends_with_a_black_picture(
        self, day_folder, tool, bin_folder, clock
    ):
        # `---_dot_dot_dot_---`: 67.6 seconds of live voice, no picture track.
        person = day_folder / "Alif"
        person.mkdir()
        voice = write_voice_clip(person, "Alif_260105_231500.mp4", tool)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        final = day_folder / "Alif_20260105_231500.mp4"
        assert final.is_file()
        # The picture is the day's box, the day's rate, and the sound's length.
        frames = round(67.63 * clip_normalizer.TARGET_FRAME_RATE)
        media = written_media(tool, final.name)
        assert media[0] == frames
        assert media[1] == pytest.approx(frames / clip_normalizer.TARGET_FRAME_RATE)
        assert commands_saying(tool, "color=c=black")
        assert commands_saying(tool, "black-")
        # The rescue was answered at the health read: the Clip never entered the
        # healing ladder.
        assert engine.ladder_steps(voice) == ("R0",)
        # It is named once, in the client's words, and it is not Empty.
        lines = black_lines(day_folder)
        assert len(lines) == 1
        assert "Alif/Alif_260105_231500.mp4" in lines[0]
        assert BLACK_PICTURE_NOTE in lines[0]
        assert [line for line in note_lines(day_folder) if line.startswith(NOTE_EMPTY)] == []
        payload = summary_payloads(day_folder)[-1]
        assert "complete=yes" in payload
        assert "lost=0" in payload
        assert "missing=0" in payload
        # The Original went to the bin, and the folder could end empty.
        assert (bin_folder / voice.name).is_file()
        assert not person.exists()

    def test_a_zero_picture_clip_with_real_sound_is_rescued_too(
        self, day_folder, tool, bin_folder, clock
    ):
        # A picture track is there but it produced no picture at all; the voice is
        # real. That is the same rescue, not damage.
        person = day_folder / "Alif"
        person.mkdir()
        path = write_clip(person, "Alif_260105_231500.mp4", tool, frames=0, seconds=12.0)
        tool.peaks[str(path)] = -20.0

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        assert (day_folder / "Alif_20260105_231500.mp4").is_file()
        assert len(black_lines(day_folder)) == 1
        assert engine.ladder_steps(path) == ("R0",)

    def test_the_black_picture_is_in_the_days_own_orientation(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        upright = write_clip(person, "Alif_260105_231500.mp4", tool)
        tool.shapes[str(upright)] = clip_normalizer.PORTRAIT
        write_voice_clip(person, "Alif_260105_232000.mp4", tool, seconds=5.0)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        assert (day_folder / "Alif_20260105_231500.mp4").is_file()
        built = commands_saying(tool, "color=c=black")
        assert built and "s=720x1280" in " ".join(built[0])
        assert len(black_lines(day_folder)) == 1


# ---------------------------------------------------------------------------
# The rescue counts in the day's own numbers
# ---------------------------------------------------------------------------

class TestTheBuiltPictureCountsInTheDay:
    def test_a_mixed_day_holds_the_real_pictures_and_the_built_ones(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0)
        write_voice_clip(person, "Alif_260105_232000.mp4", tool, seconds=5.0)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        final = day_folder / "Alif_20260105_231500.mp4"
        assert final.is_file()
        # 300 real pictures and 150 built ones: nothing was dropped and nothing
        # was invented beyond the black picture the note declares.
        assert written_media(
            tool, final.name
        )[0] == 300 + round(5.0 * clip_normalizer.TARGET_FRAME_RATE)
        payload = summary_payloads(day_folder)[-1]
        assert "complete=yes" in payload
        assert "missing=0" in payload
        assert len(black_lines(day_folder)) == 1

    def test_a_mixed_day_rounds_a_rescued_tail_up_to_whole_day_frames(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0)
        write_voice_clip(person, "Alif_260105_232000.mp4", tool, seconds=5.01)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        final = day_folder / "Alif_20260105_231500.mp4"
        assert final.is_file()
        # 300 real pictures + 151 built ones: the 5.01 s sound spans 151 day
        # frames, so the built picture is not rounded down to 150.
        assert written_media(tool, final.name)[0] == 300 + 151
        assert len(black_lines(day_folder)) == 1

    def test_a_wholly_pictureless_black_day_rounds_up_too(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_voice_clip(person, "Alif_260105_231500.mp4", tool, seconds=5.01)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        final = day_folder / "Alif_20260105_231500.mp4"
        assert final.is_file()
        assert written_media(tool, final.name)[0] == 151
        assert len(black_lines(day_folder)) == 1

    def test_the_sound_only_control_keeps_a_rescued_tail_without_inventing_a_picture(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_voice_clip(person, "Alif_260105_231500.mp4", tool, seconds=5.01)

        engine = make_engine(
            day_folder, tool, bin_folder, clock, pictureless_day_file="sound-only"
        )
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        final = day_folder / "Alif_20260105_231500.mp4"
        assert final.is_file()
        assert written_media(tool, final.name)[0] == 0
        assert black_lines(day_folder) == []
        sound_only = _sound_only_builds(tool)
        assert sound_only
        # The sound-only route keeps the whole sound, padded to the same 151
        # frame span the black picture control would have used.
        length = 151 / clip_normalizer.TARGET_FRAME_RATE
        assert f"apad=whole_dur={length:.6f}" in " ".join(sound_only[-1])

    def test_a_mixed_day_never_turns_into_sound_only(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0)
        write_voice_clip(person, "Alif_260105_232000.mp4", tool, seconds=5.01)

        engine = make_engine(
            day_folder, tool, bin_folder, clock, pictureless_day_file="sound-only"
        )
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        final = day_folder / "Alif_20260105_231500.mp4"
        assert final.is_file()
        assert written_media(tool, final.name)[0] == 300 + 151
        assert _sound_only_builds(tool) == []
        assert len(black_lines(day_folder)) == 1

    def test_the_good_clips_still_join_the_rescued_one_in_recording_order(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_voice_clip(person, "Alif_260105_231500.mp4", tool, seconds=5.0)
        write_clip(person, "Alif_260105_232000.mp4", tool)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        # The day file takes the first Clip's clock (the rescued one), so the
        # black unit really sits first in the assembly.
        assert (day_folder / "Alif_20260105_231500.mp4").is_file()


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
    def test_a_sub_millisecond_u4_mismatch_is_rewritten_once_to_the_proved_end(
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
        final = day_folder / "Alif_20260105_231500.mp4"
        assert final.is_file()
        # One write and exactly one targeted rewrite, both keeping the picture
        # at the whole-frame length while retargeting only the sound.
        assert len(runner.builds) == 2
        length = 151 / clip_normalizer.TARGET_FRAME_RATE
        for command in runner.builds:
            text = " ".join(command)
            assert f"d={length:.6f}" in text
            assert "atrim=" not in text
        assert f"apad=whole_dur={length:.6f}" in " ".join(runner.builds[1])
        assert any("rewritten once" in message for message in result.messages)
        assert len(black_lines(day_folder)) == 1
        assert (bin_folder / voice.name).is_file()

    def test_a_written_but_still_refused_rescue_keeps_the_original_and_unfinished(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        voice = write_voice_clip(person, "Alif_260105_231500.mp4", tool, seconds=5.01)
        runner = _shorten_built_sound(tool, every=True)

        result = make_engine(
            day_folder, tool, bin_folder, clock, runner=runner
        ).run()

        assert result.exit_code == EXIT_STOPPED
        # Initial build plus at most one targeted rewrite, never a loop.
        assert len(runner.builds) == 2
        assert not (day_folder / "Alif_20260105_231500.mp4").exists()
        assert voice.is_file() and voice.read_bytes() == b"clip bytes"
        assert list(bin_folder.iterdir()) == []
        lines = note_lines(day_folder)
        assert not any(
            line.startswith(("FIXED", "MERGED", "RECYCLED", "LOST", "EMPTY", NOTE_BLACK))
            for line in lines
        )
        unfinished = result.summary.unfinished[0]
        assert "written but refused its own check" in unfinished
        assert "could not be written" not in unfinished
        assert "after one targeted rewrite" in unfinished

    def test_a_failed_built_picture_write_is_reported_as_a_write_failure(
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

        assert result.exit_code == EXIT_STOPPED
        assert voice.is_file() and voice.read_bytes() == b"clip bytes"
        assert not (day_folder / "Alif_20260105_231500.mp4").exists()
        unfinished = result.summary.unfinished[0]
        assert "could not be written" in unfinished
        assert "refused its own check" not in unfinished

    def test_a_failed_rewrite_write_is_distinguished_from_a_refused_result(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        voice = write_voice_clip(person, "Alif_260105_231500.mp4", tool, seconds=5.01)
        runner = _refuse_rewrite_write(tool)

        result = make_engine(
            day_folder, tool, bin_folder, clock, runner=runner
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert len(runner.builds) == 2
        assert voice.is_file() and voice.read_bytes() == b"clip bytes"
        assert not (day_folder / "Alif_20260105_231500.mp4").exists()
        unfinished = result.summary.unfinished[0]
        assert "could not be written" in unfinished
        assert "refused its own check after one targeted rewrite" not in unfinished

    def test_an_unavailable_sound_clock_proof_allows_no_rewrite(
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

        assert result.exit_code == EXIT_STOPPED
        assert len(base.builds) == 1
        assert voice.is_file() and voice.read_bytes() == b"clip bytes"
        assert not (day_folder / "Alif_20260105_231500.mp4").exists()
        unfinished = result.summary.unfinished[0]
        assert "unavailable" in unfinished
        assert "no targeted rewrite was attempted" in unfinished


# ---------------------------------------------------------------------------
# The rescue is the last step before a drop
# ---------------------------------------------------------------------------

class TestTheRescueIsTheLastStepBeforeADrop:
    def test_a_picture_that_cannot_be_kept_but_has_real_sound_becomes_black(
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

        assert result.exit_code == EXIT_COMPLETE
        assert (day_folder / "Alif_20260105_231500.mp4").is_file()
        assert len(black_lines(day_folder)) == 1
        # A rescued Clip is not `LOST`: its sound was real and is in the day.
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
    assert "Alif/Alif_261106_231000.mp4" in black_lines(day_folder)[0]

    streams = _stream_facts(final)
    video = streams["video"]
    assert int(video["width"]) == clip_normalizer.LANDSCAPE.width
    assert int(video["height"]) == clip_normalizer.LANDSCAPE.height
    assert video["r_frame_rate"] == "30/1"
    # 15 real pictures + 31 built ones: the rounding tail added one real frame.
    assert int(video["nb_frames"]) == 15 + 31
    expected_picture_seconds = 46 / clip_normalizer.TARGET_FRAME_RATE
    assert float(video["duration"]) == pytest.approx(expected_picture_seconds, abs=0.02)

    audio_seconds = float(streams["audio"]["duration"])
    assert audio_seconds >= healthy_seconds + voice_seconds - 0.02
    assert audio_seconds <= expected_picture_seconds + 0.06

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

    heard_220 = [time for time, label, _ in labels if label == 220]
    heard_440 = [time for time, label, _ in labels if label == 440]
    heard_880 = [time for time, label, _ in labels if label == 880]
    assert heard_220, "the healthy Clip's own sound was lost"
    assert heard_440, "the rescued sound body was lost"
    # The recognizable 880 Hz tail is present near the end for about 62 ms.
    assert len(heard_880) * (window / rate) >= 0.04
    assert min(heard_880) > max(heard_440) - 0.03

    last_audible = max(time + window / rate for time, _, rms in labels if rms > 1500)
    assert last_audible >= healthy_seconds + voice_seconds - 0.02
    assert last_audible <= expected_picture_seconds + 0.06
    # Only the added rounding tail (and the join's own sound frame) is silent:
    # once the real tail ends, the file continues with near-zero sound.
    assert len(samples) / rate - last_audible >= 0.015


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

    def test_sound_only_delivers_an_all_pictureless_day_with_no_picture(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_voice_clip(person, "Alif_260105_231500.mp4", tool)

        engine = make_engine(
            day_folder, tool, bin_folder, clock, pictureless_day_file="sound-only"
        )
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        final = day_folder / "Alif_20260105_231500.mp4"
        assert final.is_file()
        # No picture track was invented for this file: the fake answered zero
        # pictures for the delivered bytes.
        assert written_media(tool, final.name)[0] == 0
        # The rescued sound is still named nowhere as a black picture, because
        # this day file carries none.
        assert black_lines(day_folder) == []

    def test_a_sound_only_day_is_judged_by_the_shared_sound_end_rule(
        self, day_folder, tool, bin_folder, clock
    ):
        # A sound cut 60 ms short of the length the Clips' sound really fills is
        # a fault by the one sound-end rule every other day file obeys. A check
        # keeping its own wider band would have waved it through.
        person = day_folder / "Alif"
        person.mkdir()
        write_voice_clip(person, "Alif_260105_231500.mp4", tool)
        expected = round(67.63 * clip_normalizer.TARGET_FRAME_RATE) / (
            clip_normalizer.TARGET_FRAME_RATE
        )
        real = tool.__call__

        def sound_ends_short(command):
            outcome = real(command)
            written = command[-1]
            if (
                outcome.return_code == 0
                and "-y" in command
                and "-show_entries" not in command
                and written in tool.media
                and tool.media[written][0] == 0
            ):
                tool.sound_ends[written] = expected - 0.06
            return outcome

        result = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            pictureless_day_file="sound-only",
            runner=sound_ends_short,
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert not (day_folder / "Alif_20260105_231500.mp4").exists()

    def test_a_mixed_day_is_unaffected_by_the_switch(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0)
        write_voice_clip(person, "Alif_260105_232000.mp4", tool, seconds=5.0)

        engine = make_engine(
            day_folder, tool, bin_folder, clock, pictureless_day_file="sound-only"
        )
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        final = day_folder / "Alif_20260105_231500.mp4"
        assert final.is_file()
        assert written_media(
            tool, final.name
        )[0] == 300 + round(5.0 * clip_normalizer.TARGET_FRAME_RATE)
        assert len(black_lines(day_folder)) == 1
