"""Tests for the one video format and the encoder chosen by trial.

Most tests here are command-shape tests: the video tool is never started. A fake
runner records the argument list and answers with a scripted exit status, so
what is checked is the words that would be spoken, not a process.

Three tests at the end do start the tool on a tiny synthetic Clip: one proves
the target format and the creation time, one proves that two differently shaped
inputs come out identical, and one proves that the single-Clip path leaves the
picture untouched while re-encoding the sound. Each skips with a clear message
on a machine without the tool rather than failing.
"""
import datetime
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

# Add the parent directory to sys.path so we can import clip_normalizer
sys.path.insert(0, str(Path(__file__).parent.parent))

import clip_normalizer
from clip_normalizer import (
    AUDIO_NORMALIZER,
    CAPABILITY_SECONDS,
    CPU_ENCODER,
    ENCODER_LADDER,
    METADATA_FLAGS,
    FINISHED_METADATA_FLAGS,
    LANDSCAPE,
    PORTRAIT,
    NoEncoderAvailable,
    PICTURE_NORMALIZER,
    PROBE_FRAMES,
    PictureShape,
    SQUARE_PIXEL_FILTER,
    SoundFacts,
    TARGET_AUDIO_BITRATE,
    TARGET_AUDIO_CHANNELS,
    TARGET_AUDIO_SAMPLE_RATE,
    TARGET_CONTAINER,
    TARGET_FRAME_RATE,
    TARGET_HEIGHT,
    TARGET_PIXEL_FORMAT,
    TARGET_VIDEO_CODEC,
    TARGET_WIDTH,
    CommandOutcome,
    build_capability_command,
    build_encoder_probe_command,
    build_merge_command,
    build_normalize_command,
    build_single_clip_command,
    choose_encoder,
    clean_creation_time_tag,
    box_for,
    filter_chain_for_input,
    format_creation_time,
    pick_day_box,
    picture_chain,
    probe_encoder,
    probe_recording_tool,
    reset_encoder_cache,
)

# A fixed moment, so a stamped value can be compared word for word.
MOMENT = datetime.datetime(2024, 1, 5, 12, 0, 0)


class FakeRunner:
    """Records every command and answers with a scripted exit status.

    ``answers`` maps a fragment of the command to the exit status to report;
    an encoder name is the usual key. Anything not named succeeds, so a test
    only has to describe the interesting failure. With ``writes_output`` the
    fake leaves a small file where the command would have written its output,
    which is what a real encode does.
    """

    def __init__(self, answers=None, output="", writes_output=False):
        self.answers = answers or {}
        self.output = output
        self.writes_output = writes_output
        self.commands = []

    def __call__(self, command):
        self.commands.append(list(command))
        status = 0
        for fragment, answer in self.answers.items():
            if fragment in command:
                status = answer
                break
        if self.writes_output and status == 0:
            target = command[-1]
            if target.lower().endswith(".mp4"):
                with open(target, "wb") as handle:
                    handle.write(b"pretend clip")
        return CommandOutcome(return_code=status, output=self.output)

    def only(self):
        """Return the single command that was run."""
        assert len(self.commands) == 1, f"expected one command, got {self.commands}"
        return self.commands[0]


@pytest.fixture(autouse=True)
def fresh_encoder_cache():
    """Every test starts with no remembered encoder."""
    clip_normalizer.reset_encoder_cache()
    yield
    clip_normalizer.reset_encoder_cache()


def argument_after(command, flag):
    """Return the argument that follows *flag* in *command*."""
    return command[command.index(flag) + 1]


# ---------------------------------------------------------------------------
# The target format
# ---------------------------------------------------------------------------

def test_the_target_format_is_the_one_every_merged_clip_shares():
    assert (TARGET_WIDTH, TARGET_HEIGHT) == (1280, 720)
    assert TARGET_FRAME_RATE == 30
    assert TARGET_AUDIO_SAMPLE_RATE == 48000
    assert TARGET_AUDIO_BITRATE == "192k"
    assert TARGET_AUDIO_CHANNELS == 2
    assert TARGET_PIXEL_FORMAT == "yuv420p"
    assert TARGET_VIDEO_CODEC == "h264"
    assert TARGET_CONTAINER == "mp4"
    assert SQUARE_PIXEL_FILTER == "setsar=1"


def test_the_picture_chain_fits_pads_squares_and_forces_the_rate():
    assert "scale=1280:720:force_original_aspect_ratio=decrease" in PICTURE_NORMALIZER
    assert "pad=1280:720:(ow-iw)/2:(oh-ih)/2" in PICTURE_NORMALIZER
    assert "setsar=1" in PICTURE_NORMALIZER
    assert "fps=30" in PICTURE_NORMALIZER


class TestPictureOrientation:
    """A portrait Clip is written portrait; a picture that does not fit is letterboxed.

    The two questions are separate on purpose. Orientation is decided by comparing
    width against height, because a source can be any proportions at all. Proportions
    are handled by fitting the picture inside the box and padding the rest, so
    nothing is ever stretched to fill it.
    """

    def test_the_box_follows_the_pictures_own_orientation(self):
        assert LANDSCAPE == PictureShape(1280, 720)
        assert PORTRAIT == PictureShape(720, 1280)
        assert box_for(PictureShape(1920, 1080)) == LANDSCAPE
        assert box_for(PictureShape(1080, 1920)) == PORTRAIT

    def test_orientation_is_only_the_width_against_the_height(self):
        # Nothing here asks "is it 16:9". A wide picture that is not 16:9 is still
        # wide, and a tall one that is not 9:16 is still tall.
        assert PictureShape(1920, 1000).portrait is False
        assert PictureShape(1080, 1500).portrait is True
        assert PictureShape(100, 101).portrait is True
        assert PictureShape(101, 100).portrait is False
        assert PictureShape(1000, 1000).portrait is False

    def test_a_portrait_box_scales_and_pads_in_portrait(self):
        chain = picture_chain(PORTRAIT)
        assert "scale=720:1280:force_original_aspect_ratio=decrease" in chain
        assert "pad=720:1280:(ow-iw)/2:(oh-ih)/2" in chain
        assert "setsar=1" in chain and "fps=30" in chain

    def test_a_picture_that_is_not_the_box_shape_keeps_its_ratio_with_bars(self):
        # The scale never grows the picture past the box, and the pad fills the rest:
        # those two together are what letterbox a stretched-looking source instead of
        # squashing it into the box.
        chain = picture_chain(LANDSCAPE)
        assert "force_original_aspect_ratio=decrease" in chain
        assert "pad=1280:720" in chain

    def test_the_first_clip_decides_the_one_box_for_the_whole_day(self):
        # A day is one orientation, so every input lands in the same box or the
        # pictures cannot be joined at all.
        assert pick_day_box([PORTRAIT, LANDSCAPE]) == PORTRAIT
        assert pick_day_box([LANDSCAPE, PORTRAIT]) == LANDSCAPE
        assert pick_day_box([]) == LANDSCAPE
        assert pick_day_box(None) == LANDSCAPE

    def test_a_clip_whose_shape_could_not_be_read_still_gets_a_box(self):
        # An unreadable frame is "nobody measured this Clip", not a crash: the wide
        # box is what every command produced before a shape could be read.
        assert pick_day_box([None]) == LANDSCAPE
        assert pick_day_box([None, PORTRAIT]) == PORTRAIT

    def test_a_merge_asks_every_input_to_come_out_in_the_days_box(self):
        command = build_merge_command(
            ["a.mp4", "b.mp4"],
            "out.mp4",
            MOMENT,
            encoder=CPU_ENCODER,
            shapes=[PORTRAIT, PORTRAIT],
        )
        graph = command[command.index("-filter_complex") + 1]
        assert graph.count("scale=720:1280") == 2
        assert "scale=1280:720" not in graph

    def test_a_merge_without_shapes_is_the_wide_box_as_before(self):
        command = build_merge_command(
            ["a.mp4", "b.mp4"], "out.mp4", MOMENT, encoder=CPU_ENCODER
        )
        graph = command[command.index("-filter_complex") + 1]
        assert graph.count("scale=1280:720") == 2

    def test_the_somewhat_unusual_case_of_one_portrait_clip_is_still_the_portrait_box(self):
        command = build_merge_command(
            ["a.mp4"], "out.mp4", MOMENT, encoder=CPU_ENCODER,
            shapes=[PictureShape(1080, 1500)],
        )
        graph = command[command.index("-filter_complex") + 1]
        assert "scale=720:1280" in graph

    def test_a_portrait_close_rebuilds_the_picture_instead_of_copying_it(self):
        command = build_single_clip_command(
            "in.mp4", "out.mp4", MOMENT, shape=PORTRAIT, encoder=CPU_ENCODER
        )
        graph = command[command.index("-filter_complex") + 1]
        assert "scale=720:1280" in graph
        assert "copy" not in command

    def test_a_wide_close_still_copies_the_picture_untouched(self):
        # The wide path is the one that already worked, so it must not change.
        command = build_single_clip_command(
            "in.mp4", "out.mp4", MOMENT, shape=LANDSCAPE
        )
        assert "copy" in command
        assert "-filter_complex" not in command

    def test_a_portrait_close_with_no_usable_sound_fills_it_and_keeps_the_box(self):
        command = build_single_clip_command(
            "in.mp4", "out.mp4", MOMENT,
            shape=PORTRAIT,
            sound=SoundFacts(picture_seconds=10.0, has_usable_sound=False),
            encoder=CPU_ENCODER,
        )
        assert any("anullsrc" in argument for argument in command)
        graph = command[command.index("-filter_complex") + 1]
        assert "scale=720:1280" in graph
        assert "[1:a]" in graph

    def test_a_portrait_close_pads_and_cuts_a_usable_sound_at_the_picture(self):
        command = build_single_clip_command(
            "in.mp4", "out.mp4", MOMENT,
            shape=PORTRAIT,
            sound=SoundFacts(picture_seconds=10.0, has_usable_sound=True),
            encoder=CPU_ENCODER,
        )
        graph = command[command.index("-filter_complex") + 1]
        assert "[0:a]" in graph
        assert "apad=whole_dur=10.000000,atrim=end=10.000000" in graph


def test_the_audio_chain_resamples_to_stereo_then_treats_loudness():
    resample = AUDIO_NORMALIZER.index("aresample=48000")
    channels = AUDIO_NORMALIZER.index("aformat=channel_layouts=stereo")
    loudness = AUDIO_NORMALIZER.index("dynaudnorm=f=10:g=3:m=35")
    assert resample < channels < loudness


def test_the_ladder_runs_nvidia_intel_amd_cpu():
    assert [encoder.name for encoder in ENCODER_LADDER] == [
        "h264_nvenc",
        "h264_qsv",
        "h264_amf",
        "libx264",
    ]
    assert [encoder.rank for encoder in ENCODER_LADDER] == [1, 2, 3, 4]


def test_each_encoder_carries_the_quality_spelling_of_the_spec():
    by_name = {encoder.name: encoder for encoder in ENCODER_LADDER}
    assert by_name["h264_nvenc"].quality_arguments == (
        "-preset", "p5",
        "-tune", "hq",
        "-rc", "vbr",
        "-cq", "23",
        "-b:v", "0",
        "-profile:v", "high",
        "-spatial-aq", "1",
    )
    assert by_name["h264_qsv"].quality_arguments == (
        "-preset", "medium", "-global_quality", "23", "-profile:v", "high",
    )
    assert by_name["h264_amf"].quality_arguments == (
        "-quality", "quality", "-rc", "cqp", "-qp_i", "23", "-qp_p", "23",
        "-profile:v", "high",
    )
    assert by_name["libx264"].quality_arguments == (
        "-preset", "medium", "-crf", "23", "-profile:v", "high",
    )


# ---------------------------------------------------------------------------
# Choosing the encoder by trial
# ---------------------------------------------------------------------------

def test_the_trial_encodes_three_frames_of_a_tiny_black_source():
    command = build_encoder_probe_command("ffmpeg", CPU_ENCODER)
    assert argument_after(command, "-i") == "color=c=black:s=256x144:r=30"
    assert argument_after(command, "-frames:v") == str(PROBE_FRAMES)
    # The sink is the last output: "-f null -".
    assert command[-3:] == ["-f", "null", "-"]


def test_the_trial_writes_nothing_to_disk():
    command = build_encoder_probe_command("ffmpeg", CPU_ENCODER)
    assert not any(argument.lower().endswith(".mp4") for argument in command)


def test_a_failing_trial_is_the_answer_not_the_encoder_list():
    runner = FakeRunner(answers={"h264_nvenc": 1})
    assert probe_encoder("ffmpeg", ENCODER_LADDER[0], runner) is False


def test_a_passing_trial_is_the_answer():
    runner = FakeRunner()
    assert probe_encoder("ffmpeg", CPU_ENCODER, runner) is True


def test_a_missing_tool_is_a_failed_trial_and_not_an_exception():
    def missing(command):
        raise OSError("no such file")

    assert probe_encoder("ffmpeg", CPU_ENCODER, missing) is False


def test_the_first_working_rung_wins_in_rank_order():
    runner = FakeRunner(answers={"h264_nvenc": 1, "h264_amf": 1})
    chosen = choose_encoder("ffmpeg", runner)
    assert chosen.name == "h264_qsv"


def test_a_listed_but_broken_encoder_is_never_chosen():
    """The measured case: NVIDIA and AMD are listed and both fail."""
    runner = FakeRunner(answers={"h264_nvenc": -1, "h264_amf": -1313558101})
    assert choose_encoder("ffmpeg", runner).name != "h264_nvenc"
    assert choose_encoder("ffmpeg", runner).name != "h264_amf"


def test_the_cpu_encoder_is_the_last_resort_and_always_works():
    runner = FakeRunner(
        answers={"h264_nvenc": 1, "h264_qsv": 1, "h264_amf": 1}
    )
    assert choose_encoder("ffmpeg", runner).name == "libx264"


def test_the_chosen_encoder_is_probed_once_per_run():
    runner = FakeRunner(
        answers={"h264_nvenc": 1, "h264_qsv": 1, "h264_amf": 1}
    )
    choose_encoder("ffmpeg", runner)
    choose_encoder("ffmpeg", runner)
    choose_encoder("ffmpeg", runner)
    assert len(runner.commands) == len(ENCODER_LADDER)


def test_a_reset_makes_the_next_call_probe_again():
    runner = FakeRunner()
    choose_encoder("ffmpeg", runner)
    reset_encoder_cache()
    choose_encoder("ffmpeg", runner)
    assert len(runner.commands) == 2


def test_a_second_tool_gets_its_own_answer():
    first = FakeRunner()
    second = FakeRunner(
        answers={"h264_nvenc": 1, "h264_qsv": 1, "h264_amf": 1}
    )
    assert choose_encoder("ffmpeg", first).name == "h264_nvenc"
    assert choose_encoder("C:/other/ffmpeg.exe", second).name == "libx264"


def test_when_even_the_cpu_encoder_fails_the_run_is_told_plainly():
    runner = FakeRunner(
        answers={
            fragment: 1
            for fragment in ("h264_nvenc", "h264_qsv", "h264_amf", "libx264")
        }
    )
    with pytest.raises(NoEncoderAvailable) as caught:
        choose_encoder("ffmpeg", runner)
    assert "libx264" in str(caught.value)


# ---------------------------------------------------------------------------
# The creation time
# ---------------------------------------------------------------------------

def test_the_stamp_is_the_plain_wall_clock_with_no_zone_marker():
    assert format_creation_time(MOMENT) == "2024-01-05 12:00:00"


def test_a_doubled_tag_reads_back_as_the_first_half():
    doubled = "2024-01-05T04:00:00.000000Z;2024-01-05 12:00:00"
    assert clean_creation_time_tag(doubled) == "2024-01-05T04:00:00.000000Z"


def test_a_plain_tag_is_returned_untouched():
    assert clean_creation_time_tag("2024-01-05T04:00:00Z") == "2024-01-05T04:00:00Z"


# ---------------------------------------------------------------------------
# The normalized Clip command
# ---------------------------------------------------------------------------

def test_a_normalized_clip_is_always_the_target_format():
    command = build_normalize_command(
        "in.mp4", "out.mp4", MOMENT, encoder=CPU_ENCODER
    )
    graph = argument_after(command, "-filter_complex")
    assert PICTURE_NORMALIZER in graph
    assert AUDIO_NORMALIZER in graph
    assert command[command.index("-map") + 1] == "[v]"
    assert argument_after(command, "-pix_fmt") == TARGET_PIXEL_FORMAT
    assert argument_after(command, "-c:a") == "aac"
    assert argument_after(command, "-b:a") == TARGET_AUDIO_BITRATE
    assert command[-1] == "out.mp4"


def test_a_normalized_clip_carries_the_encoder_and_its_quality_words():
    command = build_normalize_command(
        "in.mp4", "out.mp4", MOMENT, encoder=CPU_ENCODER
    )
    encoder_at = command.index("-c:v")
    assert command[encoder_at + 1] == "libx264"
    for word in CPU_ENCODER.quality_arguments:
        assert word in command


def test_a_normalized_clip_stamps_its_creation_time_and_asks_for_tags():
    command = build_normalize_command(
        "in.mp4", "out.mp4", MOMENT, encoder=CPU_ENCODER
    )
    assert argument_after(command, "-movflags") == METADATA_FLAGS
    assert "creation_time=2024-01-05 12:00:00" in command
    assert "use_metadata_tags" in argument_after(command, "-movflags")


def test_a_normalized_clip_is_explicitly_overwritten():
    command = build_normalize_command(
        "in.mp4", "out.mp4", MOMENT, encoder=CPU_ENCODER
    )
    assert "-y" in command


def test_the_encoder_is_looked_up_when_none_is_handed_in():
    runner = FakeRunner()
    command = build_normalize_command(
        "in.mp4", "out.mp4", MOMENT, tool_path="ffmpeg", runner=runner
    )
    assert "h264_nvenc" in command
    assert "in.mp4" in command
    assert "out.mp4" in command
    # Looking the encoder up ran a trial first.
    assert runner.commands[-1][-3:] == ["-f", "null", "-"]


def test_the_merge_can_take_one_labelled_chain_per_input():
    sound = clip_normalizer.SoundFacts(picture_seconds=5.0, has_usable_sound=True)
    chain = filter_chain_for_input(2, sound)
    assert chain == (
        f"[2:v]{PICTURE_NORMALIZER}[v2];"
        f"[2:a]{AUDIO_NORMALIZER},apad=whole_dur=5.000000,"
        f"atrim=end=5.000000[a2]"
    )


# ---------------------------------------------------------------------------
# The merged Clip command
# ---------------------------------------------------------------------------

def test_the_merge_joins_normalized_clips_with_the_filter_not_the_list():
    command = build_merge_command(
        ["a.mp4", "b.mp4"], "out.mp4", MOMENT, encoder=CPU_ENCODER
    )
    graph = argument_after(command, "-filter_complex")
    assert "[0:v]" + PICTURE_NORMALIZER + "[v0]" in graph
    assert "[1:v]" + PICTURE_NORMALIZER + "[v1]" in graph
    assert "[v0][v1]concat=n=2:v=1:a=0[v]" in graph
    assert "[a0][a1]concat=n=2:v=0:a=1[a]" in graph
    # The demuxer list-merge is the unsafe path and must not appear.
    assert "-f" not in command
    assert "concat" not in argument_after(command, "-i")


def test_the_merge_stamps_the_first_clips_creation_time():
    command = build_merge_command(
        ["a.mp4", "b.mp4"], "out.mp4", MOMENT, encoder=CPU_ENCODER
    )
    assert "creation_time=2024-01-05 12:00:00" in command
    assert "use_metadata_tags" in argument_after(command, "-movflags")


def test_the_merge_takes_every_input_in_order():
    command = build_merge_command(
        ["a.mp4", "b.mp4", "c.mp4"], "out.mp4", MOMENT, encoder=CPU_ENCODER
    )
    inputs = [
        command[position + 1]
        for position, argument in enumerate(command)
        if argument == "-i"
    ]
    assert inputs == ["a.mp4", "b.mp4", "c.mp4"]


def test_a_merge_with_no_clip_is_refused_plainly():
    with pytest.raises(ValueError):
        build_merge_command([], "out.mp4", MOMENT, encoder=CPU_ENCODER)


# ---------------------------------------------------------------------------
# The single-Clip command
# ---------------------------------------------------------------------------

def test_the_single_clip_copies_the_picture_and_treats_only_the_sound():
    command = build_single_clip_command("in.mp4", "out.mp4", MOMENT)
    assert argument_after(command, "-c:v") == "copy"
    assert argument_after(command, "-af") == AUDIO_NORMALIZER
    assert argument_after(command, "-c:a") == "aac"
    assert PICTURE_NORMALIZER not in command


def test_the_single_clip_takes_exactly_the_first_picture_and_sound():
    command = build_single_clip_command("in.mp4", "out.mp4", MOMENT)
    assert "0:v:0" in command
    assert "0:a:0" in command


def test_the_single_clip_is_closed_with_its_index_moved_to_the_front():
    command = build_single_clip_command("in.mp4", "out.mp4", MOMENT)
    assert argument_after(command, "-movflags") == FINISHED_METADATA_FLAGS
    assert "faststart" in argument_after(command, "-movflags")


def test_the_single_clip_stamps_its_own_creation_time():
    command = build_single_clip_command("in.mp4", "out.mp4", MOMENT)
    assert "creation_time=2024-01-05 12:00:00" in command
    assert "-map_metadata" in command


# ---------------------------------------------------------------------------
# Filling a Clip whose sound is missing with silence
# ---------------------------------------------------------------------------

def test_a_usable_sound_is_padded_to_the_pictures_own_length_and_cut_there():
    # The target is the picture's own measured length, never the container's
    # declared duration: the declared duration is a little longer, and padding
    # to it changed a healthy merge's bytes (measured). The cut is the other
    # half of the same rule: sound that outran the picture has no picture to
    # play against, and left uncut it stretches the whole day's timeline.
    sound = clip_normalizer.SoundFacts(picture_seconds=5.0, has_usable_sound=True)
    chain = filter_chain_for_input(0, sound)
    assert f"{AUDIO_NORMALIZER},apad=whole_dur=5.000000,atrim=end=5.000000" in chain
    assert chain.endswith("[a0]")


def test_a_sound_that_is_not_usable_gets_no_stream_chain_and_a_sized_silent_input():
    silent = clip_normalizer.SoundFacts(picture_seconds=3.0, has_usable_sound=False)
    chain = filter_chain_for_input(1, silent, silent_input=2)
    # No [1:a] at all: the Clip's own broken track must never be read.
    assert "[1:a]" not in chain
    assert "[2:a]" + AUDIO_NORMALIZER + "[a1]" == chain.split(";")[1]

    arguments = clip_normalizer.silent_sound_input(silent)
    assert arguments[:2] == ["-f", "lavfi"]
    assert arguments[2] == "-i"
    # Sized to 90 frames at 30 fps, at the target rate, already stereo.
    assert arguments[3] == "anullsrc=r=48000:cl=stereo:d=3.000000"


def test_the_merge_of_a_silent_clip_splices_in_its_silence_and_keeps_the_concat():
    sounds = [
        clip_normalizer.SoundFacts(picture_seconds=10.0, has_usable_sound=True),
        clip_normalizer.SoundFacts(picture_seconds=5.0, has_usable_sound=False),
        clip_normalizer.SoundFacts(picture_seconds=10.0, has_usable_sound=True),
    ]
    command = build_merge_command(
        ["a.mp4", "b.mp4", "c.mp4"],
        "out.mp4",
        MOMENT,
        encoder=CPU_ENCODER,
        sounds=sounds,
    )
    graph = argument_after(command, "-filter_complex")
    inputs = [
        command[position + 1]
        for position, argument in enumerate(command)
        if argument == "-i"
    ]

    # The silent source is a fourth input appended after the three Clips, sized
    # to the silent Clip's own picture.
    assert inputs[:3] == ["a.mp4", "b.mp4", "c.mp4"]
    assert inputs[3] == "anullsrc=r=48000:cl=stereo:d=5.000000"
    # The silent Clip's own sound is never read; its silence is.
    assert "[1:a]" not in graph
    assert "[3:a]" + AUDIO_NORMALIZER + "[a1]" in graph
    # Both healthy Clips are padded up to their own picture lengths and cut at
    # them, so each Clip's sound ends where its pictures end.
    assert (
        "[0:a]" + AUDIO_NORMALIZER + ",apad=whole_dur=10.000000,"
        "atrim=end=10.000000[a0]" in graph
    )
    assert (
        "[2:a]" + AUDIO_NORMALIZER + ",apad=whole_dur=10.000000,"
        "atrim=end=10.000000[a2]" in graph
    )
    # The join itself is unchanged, and still the filter, never the list. The
    # only ``-f`` in the command belongs to the synthetic silent source.
    assert "[v0][v1][v2]concat=n=3:v=1:a=0[v]" in graph
    assert "[a0][a1][a2]concat=n=3:v=0:a=1[a]" in graph
    assert "concat" not in argument_after(command, "-i")
    assert command.count("-f") == 1
    assert argument_after(command, "-f") == "lavfi"


def test_a_healthy_merge_cuts_every_clips_sound_at_its_own_pictures():
    """Every Clip's sound is padded up to its pictures and then cut at them."""
    sounds = [
        clip_normalizer.SoundFacts(picture_seconds=5.0, has_usable_sound=True),
        clip_normalizer.SoundFacts(picture_seconds=10.0, has_usable_sound=True),
    ]
    filled = build_merge_command(
        ["a.mp4", "b.mp4"], "out.mp4", MOMENT, encoder=CPU_ENCODER, sounds=sounds
    )
    graph = argument_after(filled, "-filter_complex")
    assert "anullsrc" not in " ".join(filled)
    assert "[v0][v1]concat=n=2:v=1:a=0[v]" in graph
    assert "[a0][a1]concat=n=2:v=0:a=1[a]" in graph
    # Per Clip, not per group: the pad and the cut sit in each input's own chain,
    # so one Clip's overrun can never push the next Clip's sound forward.
    assert graph.count("apad=whole_dur=") == 2
    assert graph.count("atrim=end=") == 2
    assert ",apad=whole_dur=5.000000,atrim=end=5.000000[a0]" in graph
    assert ",apad=whole_dur=10.000000,atrim=end=10.000000[a1]" in graph


def test_a_merge_without_sound_facts_is_todays_graph_untouched():
    """A caller that knows nothing about sound gets the old command exactly."""
    command = build_merge_command(
        ["a.mp4", "b.mp4"], "out.mp4", MOMENT, encoder=CPU_ENCODER
    )
    graph = argument_after(command, "-filter_complex")
    assert "apad" not in graph
    assert "anullsrc" not in graph


def test_a_chain_without_sound_facts_is_todays_chain_for_that_input():
    """The one chain owner must build today's shape when it has no facts.

    The merge used to re-inline this chain for a caller with no facts, which
    meant the graph had two places deciding what an input looks like. Omitting
    the facts now reaches the same chain through the one owner, so the two
    cannot drift apart.
    """
    assert filter_chain_for_input(3) == (
        f"[3:v]{PICTURE_NORMALIZER}[v3];"
        f"[3:a]{AUDIO_NORMALIZER}[a3]"
    )


def test_a_merge_with_the_wrong_number_of_sound_facts_is_refused_plainly():
    with pytest.raises(ValueError):
        build_merge_command(
            ["a.mp4", "b.mp4"],
            "out.mp4",
            MOMENT,
            encoder=CPU_ENCODER,
            sounds=[
                clip_normalizer.SoundFacts(picture_seconds=5.0, has_usable_sound=True)
            ],
        )


def test_the_single_clip_close_pads_and_cuts_a_usable_sound_at_the_picture():
    sound = clip_normalizer.SoundFacts(picture_seconds=5.0, has_usable_sound=True)
    command = build_single_clip_command("in.mp4", "out.mp4", MOMENT, sound=sound)
    assert argument_after(command, "-map") == "0:v:0"
    assert command.count("0:a:0") == 1
    assert argument_after(command, "-af") == (
        AUDIO_NORMALIZER + ",apad=whole_dur=5.000000,atrim=end=5.000000"
    )
    assert command.count("-i") == 1


def test_the_single_clip_close_fills_a_missing_sound_with_silence():
    sound = clip_normalizer.SoundFacts(picture_seconds=3.0, has_usable_sound=False)
    command = build_single_clip_command("in.mp4", "out.mp4", MOMENT, sound=sound)
    inputs = [
        command[position + 1]
        for position, argument in enumerate(command)
        if argument == "-i"
    ]
    # The Original, then a silent source sized to its own picture.
    assert inputs == ["in.mp4", "anullsrc=r=48000:cl=stereo:d=3.000000"]
    # The picture is still copied, and the sound comes from the silent input.
    assert argument_after(command, "-c:v") == "copy"
    assert "0:a:0" not in command
    assert "1:a:0" in command
    assert argument_after(command, "-af") == AUDIO_NORMALIZER


def test_a_single_clip_close_without_sound_facts_is_todays_command_untouched():
    command = build_single_clip_command("in.mp4", "out.mp4", MOMENT)
    assert argument_after(command, "-af") == AUDIO_NORMALIZER
    assert command.count("-i") == 1
    assert "anullsrc" not in " ".join(command)


# ---------------------------------------------------------------------------
# Cutting a damaged Clip into pieces, and building silence into one
# ---------------------------------------------------------------------------

def test_the_cut_copies_the_picture_and_the_sound_without_re_encoding():
    command = clip_normalizer.build_piece_cut_command(
        "ffmpeg", "clip.mp4", "piece-%03d.mp4"
    )
    assert argument_after(command, "-c") == "copy"
    assert "-filter_complex" not in command
    assert argument_after(command, "-i") == "clip.mp4"
    assert argument_after(command, "-map") == "0:v:0"
    # A piece of a Clip with no sound stream is still a piece.
    assert "0:a:0?" in command


def test_the_cut_makes_each_piece_its_own_index():
    # The segmented writer ignores a plain -movflags completely: every piece has
    # to be written self-indexed through -segment_format_options, or none of them
    # can be read back. This is the measured gotcha the recipe exists for.
    command = clip_normalizer.build_piece_cut_command(
        "ffmpeg", "clip.mp4", "piece-%03d.mp4"
    )
    assert argument_after(command, "-f") == "segment"
    assert argument_after(command, "-segment_format") == TARGET_CONTAINER
    assert argument_after(command, "-segment_format_options") == (
        clip_normalizer.PIECE_INDEX_FLAGS
    )
    assert "movflags=frag_keyframe+empty_moov" in command


def test_the_cut_splits_on_five_second_boundaries_and_resets_each_piece():
    command = clip_normalizer.build_piece_cut_command(
        "ffmpeg", "clip.mp4", "piece-%03d.mp4"
    )
    assert argument_after(command, "-segment_time") == "5"
    assert argument_after(command, "-reset_timestamps") == "1"
    assert command[-1] == "piece-%03d.mp4"


def test_the_cut_walks_past_the_rot_instead_of_dying_on_it():
    command = clip_normalizer.build_piece_cut_command(
        "ffmpeg", "clip.mp4", "piece-%03d.mp4"
    )
    source = command.index("-i")
    assert command.index("-err_detect") < source
    assert argument_after(command, "-err_detect") == "ignore_err"
    assert "+discardcorrupt" in command


def test_the_sound_rescue_copies_the_picture_and_builds_silence_beside_it():
    command = clip_normalizer.build_silent_piece_command(
        "ffmpeg", "piece.mp4", "silent.mp4", 4.2
    )
    inputs = [
        command[position + 1]
        for position, argument in enumerate(command)
        if argument == "-i"
    ]
    # The piece, then a silent source sized to the piece's own pictures.
    assert inputs == ["piece.mp4", "anullsrc=r=48000:cl=stereo:d=4.200000"]
    assert argument_after(command, "-c:v") == "copy"
    assert "0:a:0" not in command
    assert "1:a:0" in command
    # The rescue writes a finished file, so its index moves to the front.
    assert "faststart" in argument_after(command, "-movflags")


# ---------------------------------------------------------------------------
# The recording tool's capability
# ---------------------------------------------------------------------------

def test_the_capability_encode_uses_every_option_the_pipeline_needs():
    command = build_capability_command("ffmpeg", CPU_ENCODER, "check.mp4")
    assert PICTURE_NORMALIZER in " ".join(command)
    assert AUDIO_NORMALIZER in " ".join(command)
    assert argument_after(command, "-t") == CAPABILITY_SECONDS
    assert argument_after(command, "-pix_fmt") == TARGET_PIXEL_FORMAT
    assert "use_metadata_tags" in argument_after(command, "-movflags")
    assert command[-1] == "check.mp4"


def test_a_missing_recording_tool_is_reported_not_raised():
    def missing(command):
        raise OSError("no such file")

    capability = probe_recording_tool("ffmpeg", runner=missing)
    assert capability.ready is False
    assert "could not be started" in capability.reason
    assert "ffmpeg" in capability.reason


def test_a_tool_that_cannot_name_itself_is_not_ready():
    runner = FakeRunner(answers={"-version": 1})
    capability = probe_recording_tool("ffmpeg", runner=runner)
    assert capability.ready is False
    assert "did not identify itself" in capability.reason


def test_a_broken_tool_is_not_ready_and_the_reason_names_it():
    runner = FakeRunner(
        answers={"check.mp4": 1}, output="ffmpeg version 9.0.2 Copyright somebody"
    )
    with tempfile.TemporaryDirectory() as folder:
        capability = probe_recording_tool("ffmpeg", folder, runner)
    assert capability.ready is False
    assert "could not write a short test Clip" in capability.reason
    assert "ffmpeg" in capability.reason


def test_the_capability_is_decided_by_a_real_encode_not_a_version_number():
    """The identity is kept for the report and never compared to anything."""
    runner = FakeRunner(
        answers={
            fragment: 1 for fragment in ("h264_nvenc", "h264_qsv", "h264_amf")
        },
        output="ffmpeg version 0.1-not-real Copyright nobody",
        writes_output=True,
    )
    with tempfile.TemporaryDirectory() as folder:
        capability = probe_recording_tool("ffmpeg", folder, runner)
    assert capability.ready is True
    assert capability.identity == "ffmpeg version 0.1-not-real"
    assert capability.encoder is CPU_ENCODER


def test_the_capability_probe_leaves_no_file_behind():
    runner = FakeRunner(writes_output=True)
    with tempfile.TemporaryDirectory() as folder:
        probe_recording_tool("ffmpeg", folder, runner)
        assert os.listdir(folder) == []


# ---------------------------------------------------------------------------
# Real runs through the real tool
# ---------------------------------------------------------------------------
#
# These are the only tests that start the video tool. Each is kept to a couple
# of seconds of a small picture so the whole file stays under about five
# seconds, and each skips rather than fails on a machine without the tool.

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")

needs_the_real_tools = pytest.mark.skipif(
    FFMPEG is None or FFPROBE is None,
    reason="ffmpeg and ffprobe are not on this machine's PATH; skipping the real encode check.",
)


def probe_streams(path):
    """Return the real probe's stream list and format tags for *path*."""
    import json

    completed = subprocess.run(
        [
            FFPROBE,
            "-v", "error",
            "-count_frames",
            "-show_streams",
            "-show_format",
            "-of", "json",
            path,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
    )
    return json.loads(completed.stdout)


def stream_of(kind, probed):
    """Return the single stream of *kind* in a probe result."""
    matches = [
        stream for stream in probed["streams"] if stream["codec_type"] == kind
    ]
    assert len(matches) == 1, f"expected one {kind} stream, got {matches}"
    return matches[0]


def video_md5(path):
    """Return the decoded-independent MD5 of the picture bit stream."""
    completed = subprocess.run(
        [FFMPEG, "-v", "error", "-i", path, "-map", "0:v:0", "-c", "copy", "-f", "md5", "-"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
    )
    return completed.stdout.strip()


def audio_md5(path):
    """Return the MD5 of the sound bit stream."""
    completed = subprocess.run(
        [FFMPEG, "-v", "error", "-i", path, "-map", "0:a:0", "-c", "copy", "-f", "md5", "-"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
    )
    return completed.stdout.strip()


def make_synthetic_clip(path, size="320x240", rate=25, seconds=2):
    """Write a tiny Clip with a picture and a sound, in the source's own shape."""
    subprocess.run(
        [
            FFMPEG, "-v", "error", "-y",
            "-f", "lavfi", "-i", f"testsrc=size={size}:rate={rate}:duration={seconds}",
            "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=44100:duration={seconds}",
            "-c:v", "libx264", "-preset", "ultrafast",
            "-c:a", "aac", "-shortest",
            path,
        ],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


@needs_the_real_tools
def test_a_clip_of_any_shape_comes_out_as_the_target_format():
    with tempfile.TemporaryDirectory() as folder:
        source = os.path.join(folder, "mixed.mp4")
        normalized = os.path.join(folder, "normalized.mp4")
        make_synthetic_clip(source, size="320x240", rate=25)

        clip_normalizer.reset_encoder_cache()
        command = build_normalize_command(source, normalized, MOMENT)
        completed = subprocess.run(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        assert completed.returncode == 0, completed.stderr

        probed = probe_streams(normalized)
        picture = stream_of("video", probed)
        sound = stream_of("audio", probed)

        assert picture["codec_name"] == "h264"
        assert (picture["width"], picture["height"]) == (1280, 720)
        assert picture["r_frame_rate"] == "30/1"
        assert picture["pix_fmt"] == "yuv420p"
        assert sound["codec_name"] == "aac"
        assert int(sound["sample_rate"]) == 48000
        assert sound["channels"] == 2

        stamp = clean_creation_time_tag(
            probed["format"]["tags"]["creation_time"]
        )
        assert stamp.startswith("2024-01-05T04:00:00"), stamp


@needs_the_real_tools
def test_two_clips_of_different_shapes_come_out_with_identical_stream_settings():
    with tempfile.TemporaryDirectory() as folder:
        first = os.path.join(folder, "a.mp4")
        second = os.path.join(folder, "b.mp4")
        out_first = os.path.join(folder, "a_n.mp4")
        out_second = os.path.join(folder, "b_n.mp4")
        make_synthetic_clip(first, size="320x240", rate=25)
        make_synthetic_clip(second, size="640x360", rate=60)

        clip_normalizer.reset_encoder_cache()
        encoder = choose_encoder(FFMPEG)
        for source, target in ((first, out_first), (second, out_second)):
            subprocess.run(
                build_normalize_command(source, target, MOMENT, encoder=encoder),
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )

        shapes = []
        for target in (out_first, out_second):
            probed = probe_streams(target)
            picture = stream_of("video", probed)
            sound = stream_of("audio", probed)
            shapes.append(
                (
                    picture["codec_name"],
                    picture["profile"],
                    picture["width"],
                    picture["height"],
                    picture["r_frame_rate"],
                    picture["pix_fmt"],
                    sound["codec_name"],
                    sound["sample_rate"],
                    sound["channels"],
                    sound["channel_layout"],
                )
            )
        assert shapes[0] == shapes[1]


@needs_the_real_tools
def test_normalized_clips_of_mixed_shapes_merge_into_one_file_of_the_right_length():
    with tempfile.TemporaryDirectory() as folder:
        first = os.path.join(folder, "a.mp4")
        second = os.path.join(folder, "b.mp4")
        merged = os.path.join(folder, "merged.mp4")
        make_synthetic_clip(first, size="320x240", rate=25, seconds=1)
        make_synthetic_clip(second, size="640x360", rate=60, seconds=1)

        clip_normalizer.reset_encoder_cache()
        encoder = choose_encoder(FFMPEG)
        subprocess.run(
            build_merge_command([first, second], merged, MOMENT, encoder=encoder),
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        probed = probe_streams(merged)
        picture = stream_of("video", probed)
        # Two one-second clips become roughly two seconds and roughly 60 frames.
        # The point is that no frames vanish at the seam: a demuxer list-merge
        # of these mismatched Clips would have dropped some silently.
        assert picture["nb_read_frames"] is not None
        frames = int(picture["nb_read_frames"])
        assert 55 <= frames <= 65, frames
        assert (picture["width"], picture["height"]) == (1280, 720)
        assert picture["r_frame_rate"] == "30/1"
        assert 1.5 <= float(probed["format"]["duration"]) <= 2.6


@needs_the_real_tools
def test_the_single_clip_path_leaves_the_picture_untouched_and_re_encodes_the_sound():
    with tempfile.TemporaryDirectory() as folder:
        source = os.path.join(folder, "one.mp4")
        closed = os.path.join(folder, "one_closed.mp4")
        make_synthetic_clip(source, size="320x240", rate=25)

        before = probe_streams(source)
        picture_before = stream_of("video", before)
        picture_md5_before = video_md5(source)
        sound_md5_before = audio_md5(source)

        subprocess.run(
            build_single_clip_command(source, closed, MOMENT),
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        after = probe_streams(closed)
        picture_after = stream_of("video", after)
        sound_after = stream_of("audio", after)

        # The picture is the same picture: same codec, same frame count, and
        # the very same bytes, so nothing was re-encoded.
        assert picture_after["codec_name"] == picture_before["codec_name"]
        assert picture_after["nb_read_frames"] == picture_before["nb_read_frames"]
        assert video_md5(closed) == picture_md5_before

        # The sound is not the same sound: it was re-encoded and treated.
        assert audio_md5(closed) != sound_md5_before
        assert sound_after["codec_name"] == "aac"
        assert int(sound_after["sample_rate"]) == 48000
        assert sound_after["channels"] == 2

        stamp = clean_creation_time_tag(after["format"]["tags"]["creation_time"])
        assert stamp.startswith("2024-01-05T04:00:00"), stamp


def make_keyframe_clip(path, size="320x240", rate=25, seconds=12):
    """Write a tiny Clip with a keyframe every second, so it can be cut.

    The tangled part of cutting a Clip is that a piece can only start at a
    keyframe. A Clip with one keyframe at its start is one piece however long it
    is, so a cut test needs a source the recorder could really have written.
    """
    subprocess.run(
        [
            FFMPEG, "-v", "error", "-y",
            "-f", "lavfi", "-i", f"testsrc=size={size}:rate={rate}:duration={seconds}",
            "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=44100:duration={seconds}",
            "-c:v", "libx264", "-preset", "ultrafast", "-g", str(rate),
            "-c:a", "aac", "-shortest",
            path,
        ],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


@needs_the_real_tools
def test_a_real_clip_is_cut_into_self_indexed_pieces_that_lose_no_picture():
    # The cut copies the picture and the sound, so the pieces hold every picture
    # the Clip held and each of them is readable on its own. This is the recipe
    # the salvage ladder stands on: without a self-indexed piece, the rot in one
    # place would take the whole Clip with it.
    with tempfile.TemporaryDirectory() as folder:
        source = os.path.join(folder, "clip.mp4")
        make_keyframe_clip(source, rate=25, seconds=12)
        pattern = os.path.join(folder, "piece-%03d.mp4")

        completed = subprocess.run(
            clip_normalizer.build_piece_cut_command(FFMPEG, source, pattern),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert completed.returncode == 0, completed.stderr

        pieces = sorted(
            os.path.join(folder, name)
            for name in os.listdir(folder)
            if name.startswith("piece-")
        )
        assert len(pieces) >= 3

        source_pictures = int(
            stream_of("video", probe_streams(source))["nb_read_frames"]
        )
        counted = 0
        for index, piece in enumerate(pieces):
            probed = probe_streams(piece)
            picture = stream_of("video", probed)
            sound = stream_of("audio", probed)
            assert int(picture["nb_read_frames"]) > 0
            assert sound["codec_name"] == "aac"
            # Every piece but the last is at least as long as the cut asked for;
            # the last one is whatever the Clip had left.
            if index < len(pieces) - 1:
                assert float(probed["format"]["duration"]) >= 5.0
            counted += int(picture["nb_read_frames"])
        # A copy cut neither makes nor loses a picture.
        assert counted == source_pictures


@needs_the_real_tools
def test_a_real_piece_gets_silence_built_at_its_own_picture_length():
    # The sound rescue copies the picture and builds silence beside it, so the
    # rotten sound bytes are never read and the picture loses nothing.
    with tempfile.TemporaryDirectory() as folder:
        source = os.path.join(folder, "clip.mp4")
        rescued = os.path.join(folder, "rescued.mp4")
        make_synthetic_clip(source, rate=25, seconds=2)

        completed = subprocess.run(
            clip_normalizer.build_silent_piece_command(
                FFMPEG, source, rescued, 2.0
            ),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert completed.returncode == 0, completed.stderr

        before = probe_streams(source)
        after = probe_streams(rescued)
        picture = stream_of("video", after)
        sound = stream_of("audio", after)

        assert int(picture["nb_read_frames"]) == int(
            stream_of("video", before)["nb_read_frames"]
        )
        assert video_md5(rescued) == video_md5(source)
        assert sound["codec_name"] == "aac"
        assert int(sound["sample_rate"]) == 48000
        assert sound["channels"] == 2
        # The silence is as long as the picture it sits beside, not shorter.
        assert float(after["format"]["duration"]) >= 1.9
