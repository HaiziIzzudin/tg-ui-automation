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

from core import clip_normalizer
from core.test_seam import LegacyCommandOutcome as CommandOutcome
from core.clip_normalizer import (
    AUDIO_NORMALIZER,
    CAPABILITY_SECONDS,
    CPU_ENCODER,
    ENCODER_LADDER,
    METADATA_FLAGS,
    FINISHED_METADATA_FLAGS,
    LANDSCAPE,
    PORTRAIT,
    SQUARE,
    FIT_AND_PAD,
    STRETCH,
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
    build_capability_command,
    build_encoder_probe_command,
    build_copy_command,
    build_group_join_command,
    build_normalize_command,
    build_single_clip_command,
    choose_encoder,
    clean_creation_time_tag,
    box_for,
    filter_chain_for_input,
    fitting_mode,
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
    # The day aims for H.265, with the H.264 fallback as its second block.
    assert TARGET_VIDEO_CODEC == "hevc"
    assert TARGET_CONTAINER == "mp4"
    assert SQUARE_PIXEL_FILTER == "setsar=1"


def test_the_day_box_sides_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("LONGEST_SIDE", "1920")
    monkeypatch.setenv("SHORTEST_SIDE", "1080")
    try:
        clip_normalizer.refresh_resolution()
        assert clip_normalizer.LANDSCAPE == PictureShape(1920, 1080)
        assert clip_normalizer.PORTRAIT == PictureShape(1080, 1920)
        assert clip_normalizer.SQUARE == PictureShape(1920, 1920)
        assert (clip_normalizer.TARGET_WIDTH, clip_normalizer.TARGET_HEIGHT) == (
            1920,
            1080,
        )
        assert "scale=1920:1080" in clip_normalizer.PICTURE_NORMALIZER
        assert "scale=1080:1920" in clip_normalizer.picture_chain(
            clip_normalizer.PORTRAIT
        )
        assert "scale=1920:1920" in clip_normalizer.picture_chain(
            clip_normalizer.SQUARE
        )
    finally:
        monkeypatch.delenv("LONGEST_SIDE", raising=False)
        monkeypatch.delenv("SHORTEST_SIDE", raising=False)
        clip_normalizer.refresh_resolution()


def test_a_bad_side_warns_and_falls_back(monkeypatch, caplog):
    monkeypatch.setenv("LONGEST_SIDE", "1921")
    monkeypatch.setenv("SHORTEST_SIDE", "not-a-number")
    try:
        with caplog.at_level("WARNING"):
            clip_normalizer.refresh_resolution()
        assert clip_normalizer.LANDSCAPE == PictureShape(1280, 720)
        assert "LONGEST_SIDE" in caplog.text
        assert "SHORTEST_SIDE" in caplog.text
    finally:
        monkeypatch.delenv("LONGEST_SIDE", raising=False)
        monkeypatch.delenv("SHORTEST_SIDE", raising=False)
        clip_normalizer.refresh_resolution()


def test_video_bitrate_and_maxrate_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("VIDEO_BITRATE", "1500k")
    monkeypatch.setenv("VIDEO_MAXRATE", "2000k")
    try:
        clip_normalizer.refresh_video_rates()
        by_name = {
            encoder.name: encoder
            for encoder in clip_normalizer.ENCODER_LADDER
        }
        assert clip_normalizer.VIDEO_BITRATE == "1500k"
        assert clip_normalizer.VIDEO_MAXRATE == "2000k"
        for name in (
            "hevc_nvenc",
            "hevc_qsv",
            "hevc_amf",
            "h264_nvenc",
            "h264_qsv",
            "h264_amf",
        ):
            arguments = by_name[name].quality_arguments
            assert "-b:v" in arguments
            assert arguments[arguments.index("-b:v") + 1] == "1500k"
            assert arguments[arguments.index("-maxrate") + 1] == "2000k"
            assert arguments[arguments.index("-bufsize") + 1] == "4000k"
        for name in ("libx265", "libx264"):
            arguments = by_name[name].quality_arguments
            assert "-crf" not in arguments
            assert arguments[arguments.index("-b:v") + 1] == "1500k"
            assert arguments[arguments.index("-maxrate") + 1] == "2000k"
            assert arguments[arguments.index("-bufsize") + 1] == "4000k"
    finally:
        monkeypatch.delenv("VIDEO_BITRATE", raising=False)
        monkeypatch.delenv("VIDEO_MAXRATE", raising=False)
        clip_normalizer.refresh_video_rates()


def test_only_a_maxrate_caps_the_processor_without_setting_a_bitrate(monkeypatch):
    monkeypatch.delenv("VIDEO_BITRATE", raising=False)
    monkeypatch.setenv("VIDEO_MAXRATE", "2M")
    try:
        clip_normalizer.refresh_video_rates()
        by_name = {
            encoder.name: encoder
            for encoder in clip_normalizer.ENCODER_LADDER
        }
        assert clip_normalizer.VIDEO_BITRATE is None
        assert clip_normalizer.VIDEO_MAXRATE == "2M"
        assert by_name["hevc_nvenc"].quality_arguments[
            by_name["hevc_nvenc"].quality_arguments.index("-b:v") + 1
        ] == "0"
        assert by_name["hevc_qsv"].quality_arguments[
            by_name["hevc_qsv"].quality_arguments.index("-b:v") + 1
        ] == "1600k"
        cpu = by_name["libx265"].quality_arguments
        assert "-crf" in cpu
        assert cpu[cpu.index("-maxrate") + 1] == "2M"
        assert cpu[cpu.index("-bufsize") + 1] == "4000k"
    finally:
        monkeypatch.delenv("VIDEO_MAXRATE", raising=False)
        clip_normalizer.refresh_video_rates()


def test_a_target_above_the_ceiling_raises_the_ceiling_with_a_warning(
    monkeypatch, caplog
):
    monkeypatch.setenv("VIDEO_BITRATE", "5000k")
    monkeypatch.delenv("VIDEO_MAXRATE", raising=False)
    try:
        with caplog.at_level("WARNING"):
            clip_normalizer.refresh_video_rates()
        assert clip_normalizer.VIDEO_MAXRATE == "5000k"
        assert clip_normalizer.CEILING_BUFSIZE == "10000k"
        assert "raising the maxrate" in caplog.text
    finally:
        monkeypatch.delenv("VIDEO_BITRATE", raising=False)
        clip_normalizer.refresh_video_rates()


def test_bad_bitrate_values_warn_and_keep_the_frozen_defaults(
    monkeypatch, caplog
):
    monkeypatch.setenv("VIDEO_BITRATE", "fast")
    monkeypatch.setenv("VIDEO_MAXRATE", "0")
    try:
        with caplog.at_level("WARNING"):
            clip_normalizer.refresh_video_rates()
        assert clip_normalizer.VIDEO_BITRATE is None
        assert clip_normalizer.VIDEO_MAXRATE == "1000k"
        by_name = {
            encoder.name: encoder
            for encoder in clip_normalizer.ENCODER_LADDER
        }
        assert by_name["hevc_nvenc"].quality_arguments == (
            "-preset", "p7",
            "-tune", "hq",
            "-rc", "vbr",
            "-cq", "23",
            "-b:v", "0",
            "-maxrate", "1000k",
            "-bufsize", "2000k",
            "-profile:v", "main",
            "-spatial-aq", "1",
        )
        assert "-maxrate" not in by_name["libx265"].quality_arguments
        assert "VIDEO_BITRATE" in caplog.text
        assert "VIDEO_MAXRATE" in caplog.text
    finally:
        monkeypatch.delenv("VIDEO_BITRATE", raising=False)
        monkeypatch.delenv("VIDEO_MAXRATE", raising=False)
        clip_normalizer.refresh_video_rates()


def test_backwards_sides_are_swapped_with_a_warning(monkeypatch, caplog):
    monkeypatch.setenv("LONGEST_SIDE", "720")
    monkeypatch.setenv("SHORTEST_SIDE", "1280")
    try:
        with caplog.at_level("WARNING"):
            clip_normalizer.refresh_resolution()
        assert clip_normalizer.LANDSCAPE == PictureShape(1280, 720)
        assert "swapped" in caplog.text
    finally:
        monkeypatch.delenv("LONGEST_SIDE", raising=False)
        monkeypatch.delenv("SHORTEST_SIDE", raising=False)
        clip_normalizer.refresh_resolution()


def test_the_picture_chain_stretches_a_one_format_day_to_the_box():
    # The wide box belongs to a day of one format, so the scale fills it exactly:
    # no padding step and no aspect-ratio lock.
    assert "scale=1280:720" in PICTURE_NORMALIZER
    assert "force_original_aspect_ratio=decrease" not in PICTURE_NORMALIZER
    assert "pad=1280:720" not in PICTURE_NORMALIZER
    assert "setsar=1" in PICTURE_NORMALIZER
    assert "fps=30" in PICTURE_NORMALIZER


class TestPictureOrientation:
    """One Day Box per person, and one fitting mode per day.

    Orientation is decided by comparing width against height, because a source can
    be any proportions at all. A day of one format is stretched to fill its box; a
    square day — a mixture, or a shape nobody could read — is fitted at its true
    proportions with black bars.
    """

    def test_the_box_follows_the_pictures_own_orientation(self):
        assert LANDSCAPE == PictureShape(1280, 720)
        assert PORTRAIT == PictureShape(720, 1280)
        assert SQUARE == PictureShape(1280, 1280)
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

    def test_a_portrait_box_stretches_a_one_format_day(self):
        chain = picture_chain(PORTRAIT)
        assert "scale=720:1280" in chain
        assert "pad=720:1280" not in chain
        assert "setsar=1" in chain and "fps=30" in chain

    def test_a_square_box_fits_and_pads_with_bars(self):
        chain = picture_chain(SQUARE)
        assert "scale=1280:1280:force_original_aspect_ratio=decrease" in chain
        assert "pad=1280:1280:(ow-iw)/2:(oh-ih)/2" in chain
        assert "setsar=1" in chain and "fps=30" in chain

    def test_the_fitting_mode_comes_from_the_box(self):
        assert fitting_mode(LANDSCAPE) == STRETCH
        assert fitting_mode(PORTRAIT) == STRETCH
        assert fitting_mode(SQUARE) == FIT_AND_PAD

    def test_a_mixed_day_takes_the_square(self):
        # One day, one box: a mixture of the two orientations goes to the square,
        # which is the only box that never crushes either.
        assert pick_day_box([PORTRAIT, LANDSCAPE]) == SQUARE
        assert pick_day_box([LANDSCAPE, PORTRAIT]) == SQUARE
        assert pick_day_box([LANDSCAPE, LANDSCAPE]) == LANDSCAPE
        assert pick_day_box([PORTRAIT, PORTRAIT]) == PORTRAIT
        assert pick_day_box([]) == LANDSCAPE
        assert pick_day_box(None) == LANDSCAPE

    def test_a_shape_that_could_not_be_read_widens_the_day_to_the_square(self):
        # An unknown shape is never a guess: the square is the only box that holds
        # a picture of either orientation at its true proportions.
        assert pick_day_box([None]) == SQUARE
        assert pick_day_box([None, PORTRAIT]) == SQUARE
        assert pick_day_box([None, LANDSCAPE, LANDSCAPE]) == SQUARE

    def test_an_exactly_square_picture_counts_as_wide(self):
        square_picture = PictureShape(1000, 1000)
        assert pick_day_box([square_picture, LANDSCAPE]) == LANDSCAPE

    def test_a_copy_writes_its_picture_in_the_days_box(self):
        command = build_copy_command(
            "a.mp4",
            "copy.mp4",
            MOMENT,
            PORTRAIT,
            encoder=CPU_ENCODER,
        )
        graph = command[command.index("-filter_complex") + 1]
        assert "scale=720:1280" in graph
        assert "scale=1280:720" not in graph

    def test_a_copy_of_one_clip_is_the_measured_single_input_graph(self):
        command = build_copy_command(
            "a.mp4", "copy.mp4", MOMENT, LANDSCAPE, encoder=CPU_ENCODER
        )
        graph = command[command.index("-filter_complex") + 1]
        assert "[0:v]" + PICTURE_NORMALIZER + "[v0]" in graph
        assert "[v0]concat=n=1:v=1:a=0[v]" in graph
        assert "[a0]concat=n=1:v=0:a=1[a]" in graph
        assert command.count("-i") == 1
        # The copying join, not a filter graph, is what joins copies later.
        assert "-f" not in command

    def test_a_portrait_close_that_is_not_the_box_rebuilds_the_picture(self):
        command = build_single_clip_command(
            "in.mp4",
            "out.mp4",
            MOMENT,
            shape=PictureShape(960, 1280),
            box=PORTRAIT,
            encoder=CPU_ENCODER,
        )
        graph = command[command.index("-filter_complex") + 1]
        assert "scale=720:1280" in graph
        assert "copy" not in command

    def test_a_portrait_close_that_is_exactly_the_box_is_copied_untouched(self):
        command = build_single_clip_command(
            "in.mp4",
            "out.mp4",
            MOMENT,
            shape=PORTRAIT,
            box=PORTRAIT,
            encoder=CPU_ENCODER,
        )
        assert "copy" in command
        assert "-filter_complex" not in command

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


def test_the_ladder_walks_the_h265_block_before_the_h264_fallback():
    assert [encoder.name for encoder in ENCODER_LADDER] == [
        "hevc_nvenc",
        "hevc_qsv",
        "hevc_amf",
        "libx265",
        "h264_nvenc",
        "h264_qsv",
        "h264_amf",
        "libx264",
    ]
    assert [encoder.rank for encoder in ENCODER_LADDER] == list(range(1, 9))
    assert [encoder.family for encoder in ENCODER_LADDER] == (
        [clip_normalizer.FAMILY_H265] * 4 + [clip_normalizer.FAMILY_H264] * 4
    )


def test_each_encoder_carries_the_words_the_spec_froze():
    by_name = {encoder.name: encoder for encoder in ENCODER_LADDER}
    # H.265 first: the maximum preset under the 1000 kbps roof on hardware.
    assert by_name["hevc_nvenc"].quality_arguments == (
        "-preset", "p7",
        "-tune", "hq",
        "-rc", "vbr",
        "-cq", "23",
        "-b:v", "0",
        "-maxrate", "1000k",
        "-bufsize", "2000k",
        "-profile:v", "main",
        "-spatial-aq", "1",
    )
    assert by_name["hevc_qsv"].quality_arguments == (
        "-preset", "veryslow",
        "-b:v", "800k",
        "-maxrate", "1000k",
        "-bufsize", "2000k",
        "-profile:v", "main",
    )
    assert by_name["hevc_amf"].quality_arguments == (
        "-quality", "high_quality",
        "-rc", "vbr_peak",
        "-b:v", "800k",
        "-maxrate", "1000k",
        "-bufsize", "2000k",
        "-profile:v", "main",
    )
    # The processor keeps its current words and no ceiling: the roof is a
    # hardware rule, and `placebo` is deliberately unused.
    assert by_name["libx265"].quality_arguments == (
        "-preset", "medium", "-crf", "23", "-profile:v", "main",
    )
    # The H.264 fallback runs the same policy with the H.264 profile word.
    assert by_name["h264_nvenc"].quality_arguments == (
        "-preset", "p7",
        "-tune", "hq",
        "-rc", "vbr",
        "-cq", "23",
        "-b:v", "0",
        "-maxrate", "1000k",
        "-bufsize", "2000k",
        "-profile:v", "high",
        "-spatial-aq", "1",
    )
    assert by_name["h264_qsv"].quality_arguments == (
        "-preset", "veryslow",
        "-b:v", "800k",
        "-maxrate", "1000k",
        "-bufsize", "2000k",
        "-profile:v", "high",
    )
    assert by_name["h264_amf"].quality_arguments == (
        "-quality", "high_quality",
        "-rc", "vbr_peak",
        "-b:v", "800k",
        "-maxrate", "1000k",
        "-bufsize", "2000k",
        "-profile:v", "high",
    )
    assert by_name["libx264"].quality_arguments == (
        "-preset", "medium", "-crf", "23", "-profile:v", "high",
    )


def test_no_writing_command_names_a_colour(monkeypatch):
    # "Default colours" is honoured by naming none of them.
    for word in ("-color_primaries", "-color_trc", "-colorspace", "-color_range"):
        for encoder in ENCODER_LADDER:
            assert word not in encoder.video_arguments()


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
    runner = FakeRunner(answers={"hevc_nvenc": 1})
    assert probe_encoder("ffmpeg", ENCODER_LADDER[0], runner) is False


def test_a_passing_trial_is_the_answer():
    runner = FakeRunner()
    assert probe_encoder("ffmpeg", CPU_ENCODER, runner) is True


def test_a_missing_tool_is_a_failed_trial_and_not_an_exception():
    def missing(command):
        raise OSError("no such file")

    assert probe_encoder("ffmpeg", CPU_ENCODER, missing) is False


def test_the_first_working_h265_rung_wins_in_vendor_order():
    runner = FakeRunner(answers={"hevc_nvenc": 1, "hevc_amf": 1})
    chosen = choose_encoder("ffmpeg", runner)
    assert chosen.name == "hevc_qsv"


def test_a_h265_rung_always_wins_over_any_h264_rung():
    # Even when every H.264 rung works, the H.265 block is walked first and the
    # fallback is never reached.
    runner = FakeRunner(answers={"hevc_nvenc": 1, "hevc_qsv": 1, "hevc_amf": 1})
    assert choose_encoder("ffmpeg", runner).name == "libx265"


def test_the_fallback_block_runs_only_when_every_h265_rung_failed():
    runner = FakeRunner(
        answers={
            "hevc_nvenc": 1,
            "hevc_qsv": 1,
            "hevc_amf": 1,
            "libx265": 1,
        }
    )
    assert choose_encoder("ffmpeg", runner).name == "h264_nvenc"
    tried = [" ".join(command) for command in runner.commands]
    assert len(tried) == 5
    assert "hevc_nvenc" in tried[0]
    assert "h264_nvenc" in tried[4]


def test_a_listed_but_broken_encoder_is_never_chosen():
    """The measured case: the Intel rungs are listed and die at startup."""
    runner = FakeRunner(answers={"hevc_qsv": -9, "h264_qsv": -9})
    chosen = choose_encoder("ffmpeg", runner)
    assert chosen.name == "hevc_nvenc"


def test_the_cpu_rung_is_used_when_no_graphics_rung_works():
    runner = FakeRunner(
        answers={"hevc_nvenc": 1, "hevc_qsv": 1, "hevc_amf": 1}
    )
    assert choose_encoder("ffmpeg", runner).name == "libx265"


def test_a_requested_encoder_is_tried_alone_even_when_h265_works():
    runner = FakeRunner()
    chosen = choose_encoder("ffmpeg", runner, requested_name="libx264")
    assert chosen.name == "libx264"
    assert len(runner.commands) == 1
    assert "libx264" in runner.commands[0]


def test_a_requested_encoder_never_falls_back_to_another_rung():
    runner = FakeRunner(answers={"libx264": 1})
    with pytest.raises(NoEncoderAvailable) as caught:
        choose_encoder("ffmpeg", runner, requested_name="libx264")
    assert len(runner.commands) == 1
    assert "libx264" in str(caught.value)
    assert "failed its trial" in str(caught.value)


def test_an_unknown_requested_encoder_is_refused_without_running_the_tool():
    runner = FakeRunner()
    with pytest.raises(NoEncoderAvailable) as caught:
        choose_encoder("ffmpeg", runner, requested_name="not_an_encoder")
    assert runner.commands == []
    assert "not_an_encoder" in str(caught.value)
    assert "hevc_nvenc" in str(caught.value)


def test_the_chosen_encoder_is_probed_once_per_run():
    runner = FakeRunner(
        answers={
            "hevc_nvenc": 1,
            "hevc_qsv": 1,
            "hevc_amf": 1,
            "libx265": 1,
            "h264_nvenc": 1,
            "h264_qsv": 1,
            "h264_amf": 1,
        }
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
        answers={
            "hevc_nvenc": 1,
            "hevc_qsv": 1,
            "hevc_amf": 1,
            "libx265": 1,
        }
    )
    assert choose_encoder("ffmpeg", first).name == "hevc_nvenc"
    assert choose_encoder("C:/other/ffmpeg.exe", second).name == "h264_nvenc"


def test_when_every_rung_of_both_blocks_fails_the_run_is_told_plainly():
    runner = FakeRunner(
        answers={fragment: 1 for fragment in (
            "hevc_nvenc", "hevc_qsv", "hevc_amf", "libx265",
            "h264_nvenc", "h264_qsv", "h264_amf", "libx264",
        )}
    )
    with pytest.raises(NoEncoderAvailable) as caught:
        choose_encoder("ffmpeg", runner)
    message = str(caught.value)
    # Both blocks' rungs, in the order they were tried.
    assert "libx264" in message
    assert "hevc_nvenc" in message
    assert message.index("libx265") < message.index("h264_nvenc")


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
    assert "hevc_nvenc" in command
    assert "in.mp4" in command
    assert "out.mp4" in command
    # Looking the encoder up ran a trial first.
    assert runner.commands[-1][-3:] == ["-f", "null", "-"]


def test_the_merge_can_take_one_labelled_chain_per_input():
    sound = clip_normalizer.SoundFacts(picture_seconds=5.0, has_usable_sound=True)
    chain = filter_chain_for_input(2, sound)
    assert chain == (
        f"[2:v]{PICTURE_NORMALIZER}[v2];"
        f"[2:a]{AUDIO_NORMALIZER},"
        "aresample=async=1,"
        f"apad=whole_dur=5.000000,"
        f"atrim=end=5.000000,asetpts=STARTPTS+N/SR/TB[a2]"
    )


# ---------------------------------------------------------------------------
# The copy command
# ---------------------------------------------------------------------------

def test_a_copy_stamps_the_clips_creation_time_and_asks_for_tags():
    command = build_copy_command(
        "a.mp4", "copy.mp4", MOMENT, LANDSCAPE, encoder=CPU_ENCODER
    )
    assert "creation_time=2024-01-05 12:00:00" in command
    assert "use_metadata_tags" in argument_after(command, "-movflags")


def test_a_copy_reads_exactly_the_one_clip_it_was_given():
    command = build_copy_command(
        "a.mp4", "copy.mp4", MOMENT, LANDSCAPE, encoder=CPU_ENCODER
    )
    inputs = [
        command[position + 1]
        for position, argument in enumerate(command)
        if argument == "-i"
    ]
    assert inputs == ["a.mp4"]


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
    assert (
        f"{AUDIO_NORMALIZER},"
        "aresample=async=1,"
        "apad=whole_dur=5.000000,atrim=end=5.000000" in chain
    )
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


def test_a_copy_of_a_silent_clip_splices_in_its_silence():
    command = build_copy_command(
        "b.mp4",
        "copy.mp4",
        MOMENT,
        LANDSCAPE,
        encoder=CPU_ENCODER,
        sound=clip_normalizer.SoundFacts(
            picture_seconds=5.0, has_usable_sound=False
        ),
    )
    graph = argument_after(command, "-filter_complex")
    inputs = [
        command[position + 1]
        for position, argument in enumerate(command)
        if argument == "-i"
    ]

    # The silent source is a second input after the Clip, sized to that Clip's
    # own picture.
    assert inputs == ["b.mp4", "anullsrc=r=48000:cl=stereo:d=5.000000"]
    # The Clip's own sound is never read; its silence is.
    assert "[0:a]" not in graph
    assert "[1:a]" + AUDIO_NORMALIZER + "[a0]" in graph
    # The copy is still the measured single-input graph, never the list.
    assert "[v0]concat=n=1:v=1:a=0[v]" in graph
    assert "[a0]concat=n=1:v=0:a=1[a]" in graph
    assert "concat" not in argument_after(command, "-i")
    assert argument_after(command, "-f") == "lavfi"


def test_a_healthy_copy_cuts_its_sound_at_its_own_pictures():
    """A copy's sound is padded up to its pictures and then cut at them."""
    command = build_copy_command(
        "a.mp4",
        "copy.mp4",
        MOMENT,
        LANDSCAPE,
        encoder=CPU_ENCODER,
        sound=clip_normalizer.SoundFacts(
            picture_seconds=10.0, has_usable_sound=True
        ),
    )
    graph = argument_after(command, "-filter_complex")
    assert "anullsrc" not in " ".join(command)
    assert "[v0]concat=n=1:v=1:a=0[v]" in graph
    assert "[a0]concat=n=1:v=0:a=1[a]" in graph
    assert (
        ",apad=whole_dur=10.000000,atrim=end=10.000000,"
        "asetpts=STARTPTS+N/SR/TB[a0]" in graph
    )


def test_a_copy_without_sound_facts_is_todays_graph_untouched():
    """A caller that knows nothing about sound gets the old command exactly."""
    command = build_copy_command(
        "a.mp4", "copy.mp4", MOMENT, LANDSCAPE, encoder=CPU_ENCODER
    )
    graph = argument_after(command, "-filter_complex")
    assert "apad" not in graph
    assert "anullsrc" not in graph
    assert "[0:a]" + AUDIO_NORMALIZER + "[a0]" in graph


def test_a_chain_without_sound_facts_is_todays_chain_for_that_input():
    """The one chain owner must build today's shape when it has no facts.

    A copy reaches the same chain through the one owner, so the graph has one
    place deciding what an input looks like.
    """
    assert filter_chain_for_input(3) == (
        f"[3:v]{PICTURE_NORMALIZER}[v3];"
        f"[3:a]{AUDIO_NORMALIZER}[a3]"
    )


def test_the_single_clip_close_pads_and_cuts_a_usable_sound_at_the_picture():
    sound = clip_normalizer.SoundFacts(picture_seconds=5.0, has_usable_sound=True)
    command = build_single_clip_command("in.mp4", "out.mp4", MOMENT, sound=sound)
    assert argument_after(command, "-map") == "0:v:0"
    assert command.count("0:a:0") == 1
    assert argument_after(command, "-af") == (
        AUDIO_NORMALIZER
        + ",aresample=async=1"
        ",apad=whole_dur=5.000000,atrim=end=5.000000,"
        "asetpts=STARTPTS+N/SR/TB"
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
            fragment: 1 for fragment in (
                "hevc_nvenc", "hevc_qsv", "hevc_amf", "libx265",
                "h264_nvenc", "h264_qsv", "h264_amf",
            )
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

        # The picture is whichever family the ladder could really write on this
        # machine — H.265 wherever it can, H.264 only when nothing else worked.
        assert picture["codec_name"] in ("hevc", "h264")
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
def test_normalized_copies_of_mixed_shapes_join_into_one_file_of_the_right_length():
    with tempfile.TemporaryDirectory() as folder:
        first = os.path.join(folder, "a.mp4")
        second = os.path.join(folder, "b.mp4")
        first_copy = os.path.join(folder, "a-copy.mp4")
        second_copy = os.path.join(folder, "b-copy.mp4")
        joined = os.path.join(folder, "joined.mp4")
        list_path = os.path.join(folder, "copies.txt")
        make_synthetic_clip(first, size="320x240", rate=25, seconds=1)
        make_synthetic_clip(second, size="640x360", rate=60, seconds=1)

        clip_normalizer.reset_encoder_cache()
        encoder = choose_encoder(FFMPEG)
        # One tool run per Clip, each in the day's one box...
        for source, copy in ((first, first_copy), (second, second_copy)):
            subprocess.run(
                build_copy_command(source, copy, MOMENT, LANDSCAPE, encoder=encoder),
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        # ...then the copies are joined with the copying join, no second encode.
        with open(list_path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("ffconcat version 1.0\n")
            for copy in (first_copy, second_copy):
                handle.write(f"file '{copy.replace(os.sep, '/')}'\n")
        subprocess.run(
            build_group_join_command(list_path, joined, MOMENT),
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        probed = probe_streams(joined)
        picture = stream_of("video", probed)
        # Two one-second clips become roughly two seconds and roughly 60 frames.
        # The point is that no frames vanish at the seam: a single filter graph
        # fed these mismatched Clips was measured to stall, and the copies make
        # them match by construction.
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
