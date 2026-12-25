"""The encoding settings of the Daily Cleanup: the Day Box, the fitting, H.265 first.

This is the effort's own suite for the settings change (tickets 01-07). Each
class names the ticket it proves:

* 01 — the two family blocks and the reports that name the chosen rung;
* 02 — the Day Box surveyed before anything is written;
* 03 — the two fitting modes and the writing commands that carry them;
* 04 — the one-Clip day under the one-box rule;
* 05 — the two frame checks, F6 and D8;
* 06 — one run, one build;
* 07 — the Picture line and its two warning sentences.

Everything here runs against the same fake tool the engine's own suite uses, so
a day is assembled for real — copies, checks, a join, a promotion — without
starting a video tool.
"""
import datetime
import logging
import os
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

from core import test_seam
from core import cleanup_checks
from core import cleanup_engine
from core import clip_normalizer
from core.cleanup_engine import (
    BARS_SAID,
    BARS_SAID_SHORT,
    EXIT_COMPLETE,
    EXIT_STOPPED,
    PICTURE_LABEL,
    STRETCHED_SAID,
    TEMP_PREFIX,
)

from test_cleanup_engine import (
    DAY_FOLDER_NAME,
    REBUILD_WRITES_NOTHING,
    FakeClock,
    FakeRecordingTool,
    make_engine,
    note_lines,
    summary_block,
    write_clip,
)
from test_clip_normalizer import FakeRunner

MOMENT = datetime.datetime(2026, 1, 5, 23, 0, 0)


@pytest.fixture(autouse=True)
def fresh_encoder_cache():
    """Every test starts with no remembered encoder."""
    clip_normalizer.reset_encoder_cache()
    yield
    clip_normalizer.reset_encoder_cache()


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


_SCALE = re.compile(r"scale=(\d+):(\d+)")


def shapes(tool):
    """Return the box each written copy names, in command order."""
    found = []
    for command in tool.merge_commands():
        graph = command[command.index("-filter_complex") + 1]
        matched = _SCALE.search(graph)
        if matched is not None:
            found.append(f"{matched.group(1)}:{matched.group(2)}")
    return found


def padded(tool):
    """Return True for every copy whose chain carries the black-padding step."""
    found = []
    for command in tool.merge_commands():
        graph = command[command.index("-filter_complex") + 1]
        found.append("pad=1280:1280" in graph)
    return found


def closing_command(tool):
    """Return the one command that writes the single-unit day file.

    The encoder's own trial is not that command: a rebuilt picture is probed
    first, so the writes are told apart from the trial by what they carry.
    """
    found = [
        command for command in tool.single_clip_commands()
        if "-filter_complex" in command
        or ("-c:v" in command and command[command.index("-c:v") + 1] == "copy")
    ]
    assert found, tool.commands
    return found[-1]


def picture_lines(day_folder):
    """Return the Picture lines the day note's summary block holds."""
    return [line for line in summary_block(day_folder) if line.startswith(PICTURE_LABEL)]


# ---------------------------------------------------------------------------
# Ticket 01 — the ladder, its words, and the reports that name the rung
# ---------------------------------------------------------------------------

class TestTheEncoderLadder:
    """H.265 first, the H.264 fallback only when every H.265 rung failed."""

    def test_the_identity_line_names_the_rung_and_the_family(self, caplog):
        clip_normalizer.reset_encoder_cache()
        with caplog.at_level(logging.INFO, logger="core.clip_normalizer"):
            clip_normalizer.choose_encoder("ffmpeg", FakeRunner())
        said = [record.getMessage() for record in caplog.records]
        assert (
            "Video encoding uses H.265 on the NVIDIA encoder (hevc_nvenc)." in said
        )

    def test_the_fallback_identity_line_says_it_is_the_fallback(self, caplog):
        clip_normalizer.reset_encoder_cache()
        failing = FakeRunner(
            answers={
                "hevc_nvenc": 1,
                "hevc_qsv": 1,
                "hevc_amf": 1,
                "libx265": 1,
            }
        )
        with caplog.at_level(logging.INFO, logger="core.clip_normalizer"):
            clip_normalizer.choose_encoder("ffmpeg", failing)
        said = [record.getMessage() for record in caplog.records]
        assert (
            "Video encoding uses the H.264 fallback on the NVIDIA encoder "
            "(h264_nvenc)." in said
        )

    def test_h265_wins_while_any_h265_rung_works(self):
        clip_normalizer.reset_encoder_cache()
        runner = FakeRunner(answers={"hevc_nvenc": 1})
        assert clip_normalizer.choose_encoder("ffmpeg", runner).family == (
            clip_normalizer.FAMILY_H265
        )

    def test_the_fallback_block_runs_only_after_every_h265_rung_failed(self):
        clip_normalizer.reset_encoder_cache()
        runner = FakeRunner(
            answers={
                "hevc_nvenc": 1,
                "hevc_qsv": 1,
                "hevc_amf": 1,
                "libx265": 1,
            }
        )
        chosen = clip_normalizer.choose_encoder("ffmpeg", runner)
        assert chosen.name == "h264_nvenc"
        tried = [" ".join(command) for command in runner.commands]
        assert [name in tried[index] for index, name in enumerate(
            ("hevc_nvenc", "hevc_qsv", "hevc_amf", "libx265", "h264_nvenc")
        )] == [True] * 5

    def test_every_rung_lands_its_own_words_in_the_trial_and_the_re_encode(self):
        for encoder in clip_normalizer.ENCODER_LADDER:
            trial = clip_normalizer.build_encoder_probe_command("ffmpeg", encoder)
            re_encode = clip_normalizer.build_copy_command(
                "a.mp4", "copy.mp4", MOMENT,
                clip_normalizer.LANDSCAPE, encoder=encoder,
            )
            for word in encoder.quality_arguments:
                assert word in trial
                assert word in re_encode
            assert encoder.name in trial
            assert encoder.name in re_encode

    def test_a_writing_command_pins_the_pixel_layout_and_names_no_colour(self):
        for encoder in clip_normalizer.ENCODER_LADDER:
            command = clip_normalizer.build_copy_command(
                "a.mp4", "copy.mp4", MOMENT,
                clip_normalizer.LANDSCAPE, encoder=encoder,
            )
            assert command[command.index("-pix_fmt") + 1] == "yuv420p"
            for word in (
                "-color_primaries", "-color_trc", "-colorspace", "-color_range",
            ):
                assert word not in command

    def test_the_readiness_line_names_the_rung_and_the_family(self, tmp_path):
        clip_normalizer.reset_encoder_cache()
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                clip_normalizer, "_encoder_by_tool",
                {"ffmpeg": clip_normalizer.ENCODER_LADDER[0]},
            )
            capability = clip_normalizer.probe_recording_tool(
                "ffmpeg", str(tmp_path),
                FakeRunner(output="ffmpeg version 0.1-not-real Copyright nobody", writes_output=True),
            )
        assert capability.ready is True
        assert "H.265 on the NVIDIA encoder (hevc_nvenc)" in capability.reason

    def test_the_not_ready_line_names_the_rung_and_the_family(self, tmp_path):
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                clip_normalizer, "_encoder_by_tool",
                {"ffmpeg": clip_normalizer.ENCODER_LADDER[0]},
            )
            capability = clip_normalizer.probe_recording_tool(
                "ffmpeg", str(tmp_path),
                FakeRunner(answers={"check.mp4": 1}, output="ffmpeg version 0.1-not-real Copyright nobody"),
            )
        assert capability.ready is False
        assert "H.265 on the NVIDIA encoder (hevc_nvenc)" in capability.reason

    def test_no_encoder_at_all_lists_both_blocks_in_the_order_tried(self):
        clip_normalizer.reset_encoder_cache()
        failing = FakeRunner(
            answers={
                fragment: 1 for fragment in (
                    "hevc_nvenc", "hevc_qsv", "hevc_amf", "libx265",
                    "h264_nvenc", "h264_qsv", "h264_amf", "libx264",
                )
            }
        )
        with pytest.raises(clip_normalizer.NoEncoderAvailable) as caught:
            clip_normalizer.choose_encoder("ffmpeg", failing)
        message = str(caught.value)
        order = [message.index(name) for name in (
            "hevc_nvenc", "hevc_qsv", "hevc_amf", "libx265",
            "h264_nvenc", "h264_qsv", "h264_amf", "libx264",
        )]
        assert order == sorted(order)
        assert "were all tried with 3 frames each and all failed" in message


# ---------------------------------------------------------------------------
# Ticket 02 — the Day Box is surveyed before anything is written
# ---------------------------------------------------------------------------

class TestTheDayBox:
    """One box per person-day, fixed by the survey, never re-decided."""

    def test_a_day_of_wide_pictures_is_written_wide(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_230000.mp4", tool)
        write_clip(person, "Alif_260105_233000.mp4", tool)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert shapes(tool) == ["1280:720", "1280:720"]
        assert padded(tool) == [False, False]

    def test_a_day_of_portrait_pictures_is_written_portrait(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        first = write_clip(person, "Alif_260105_230000.mp4", tool)
        second = write_clip(person, "Alif_260105_233000.mp4", tool)
        tool.shapes[str(first)] = clip_normalizer.PictureShape(1080, 1920)
        tool.shapes[str(second)] = clip_normalizer.PictureShape(1080, 1920)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert shapes(tool) == ["720:1280", "720:1280"]
        assert padded(tool) == [False, False]

    def test_a_mixed_day_is_written_square_with_bars(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        first = write_clip(person, "Alif_260105_230000.mp4", tool)
        second = write_clip(person, "Alif_260105_233000.mp4", tool)
        tool.shapes[str(first)] = clip_normalizer.PORTRAIT
        tool.shapes[str(second)] = clip_normalizer.LANDSCAPE

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert shapes(tool) == ["1280:1280", "1280:1280"]
        assert padded(tool) == [True, True]

    def test_an_unreadable_shape_widens_the_day_to_the_square(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        first = write_clip(person, "Alif_260105_230000.mp4", tool)
        second = write_clip(person, "Alif_260105_233000.mp4", tool)
        tool.shapes[str(first)] = clip_normalizer.PictureShape(1080, 1920)
        real = tool.shape
        unreadable = str(second)

        def shape_of(tool_path, path):
            if str(path) == unreadable:
                return None
            return real(tool_path, path)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        engine._read_shape = shape_of
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert shapes(tool) == ["1280:1280", "1280:1280"]

    def test_an_empty_clip_and_a_screen_clip_do_not_vote(
        self, day_folder, tool, bin_folder, clock
    ):
        # Two portrait Clips and a screen Clip: the screen Clip is nobody's day,
        # so the day stays portrait rather than becoming a mixture.
        person = day_folder / "Alif"
        person.mkdir()
        first = write_clip(person, "Alif_260105_230000.mp4", tool)
        second = write_clip(person, "Alif_260105_233000.mp4", tool)
        tool.shapes[str(first)] = clip_normalizer.PictureShape(1080, 1920)
        tool.shapes[str(second)] = clip_normalizer.PictureShape(1080, 1920)
        write_clip(day_folder, "260105_231000.mp4", tool)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert shapes(tool) == ["720:1280", "720:1280"]

    def test_a_pictureless_clip_is_broken_and_recycled_without_a_black_picture(
        self, day_folder, tool, bin_folder, clock
    ):
        # Windows picture-first: an audio-only MP4 is broken. It is omitted
        # from any day file, its Original goes to the recycle bin, and no black
        # picture is built in its place.
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person, "Alif_260105_230000.mp4", tool,
            frames=0, seconds=12.0,
        )
        tool.pictureless.add(str(source))
        tool.peaks[str(source)] = -20.0

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert not source.exists()
        assert (bin_folder / source.name).is_file()
        assert not list(day_folder.glob("Alif_*.mp4"))
        assert not [
            argument for command in tool.commands for argument in command
            if argument.startswith("color=c=black")
        ]
        assert any(
            line.startswith("PICTURELESS") for line in note_lines(day_folder)
        )
        assert any(
            line.startswith("RECYCLED") for line in note_lines(day_folder)
        )

    def test_a_cut_clip_counts_once_by_its_originals_shape(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_230000.mp4", tool)
        friend = write_clip(person, "Alif_260105_233000.mp4", tool)
        tool.shapes[str(source)] = clip_normalizer.PictureShape(1080, 1920)
        tool.shapes[str(friend)] = clip_normalizer.PictureShape(1080, 1920)
        tool.damaged_clips.add(str(source))
        tool.prefixes[str(source)] = 10.0

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert set(shapes(tool)) == {"720:1280"}

    def test_a_dropped_clip_does_not_reopen_the_box_choice(
        self, day_folder, tool, bin_folder, clock
    ):
        # The count is taken at the survey: a Clip the ladder drops afterwards
        # still voted, so the day stays square and the Clip that is kept is built
        # into that box.
        person = day_folder / "Alif"
        person.mkdir()
        good = write_clip(person, "Alif_260105_230000.mp4", tool)
        broken = write_clip(person, "Alif_260105_233000.mp4", tool)
        tool.shapes[str(broken)] = clip_normalizer.PictureShape(1080, 1920)
        del tool.media[str(broken)]
        tool.declared[str(broken)] = None
        tool.rebuilds[str(broken)] = REBUILD_WRITES_NOTHING

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert broken.is_file()
        closing = [closing_command(tool)]
        graph = closing[0][closing[0].index("-filter_complex") + 1]
        assert "scale=1280:1280" in graph
        assert "pad=1280:1280" in graph

    def test_two_people_in_one_day_folder_can_end_with_different_boxes(
        self, day_folder, tool, bin_folder, clock
    ):
        tall = day_folder / "Ana"
        tall.mkdir()
        source = write_clip(tall, "Ana_260105_230000.mp4", tool)
        tool.shapes[str(source)] = clip_normalizer.PictureShape(1080, 1920)
        wide = day_folder / "Bilal"
        wide.mkdir()
        write_clip(wide, "Bilal_260105_230000.mp4", tool)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        ana = (day_folder / "Ana_20260105_230000.mp4")
        bilal = (day_folder / "Bilal_20260105_230000.mp4")
        assert ana.is_file() and bilal.is_file()
        assert "portrait frame 720x1280" in " ".join(picture_lines(day_folder))
        assert "wide frame 1280x720" in " ".join(picture_lines(day_folder))


# ---------------------------------------------------------------------------
# Ticket 03 — the two fitting modes
# ---------------------------------------------------------------------------

class TestTheFittingModes:
    """Stretch on a one-format day, fit with bars on a square day."""

    def test_the_copy_writes_stretch_on_a_one_format_day(self):
        for box in (clip_normalizer.LANDSCAPE, clip_normalizer.PORTRAIT):
            command = clip_normalizer.build_copy_command(
                "a.mp4", "copy.mp4", MOMENT, box,
                encoder=clip_normalizer.CPU_ENCODER,
            )
            graph = command[command.index("-filter_complex") + 1]
            assert f"scale={box.width}:{box.height}" in graph
            assert "force_original_aspect_ratio" not in graph
            assert "pad=1280:1280" not in graph
            assert "setsar=1" in graph and "fps=30" in graph

    def test_the_copy_writes_fit_and_pad_on_a_square_day(self):
        command = clip_normalizer.build_copy_command(
            "a.mp4", "copy.mp4", MOMENT, clip_normalizer.SQUARE,
            encoder=clip_normalizer.CPU_ENCODER,
        )
        graph = command[command.index("-filter_complex") + 1]
        assert "scale=1280:1280:force_original_aspect_ratio=decrease" in graph
        assert "pad=1280:1280:(ow-iw)/2:(oh-ih)/2" in graph
        assert "setsar=1" in graph and "fps=30" in graph

    def test_the_one_clip_rebuild_carries_the_days_mode(self):
        stretched = clip_normalizer.build_single_clip_command(
            "in.mp4", "out.mp4", MOMENT,
            shape=clip_normalizer.PictureShape(960, 1280),
            box=clip_normalizer.PORTRAIT,
            encoder=clip_normalizer.CPU_ENCODER,
        )
        fitted = clip_normalizer.build_single_clip_command(
            "in.mp4", "out.mp4", MOMENT,
            shape=clip_normalizer.PictureShape(960, 1280),
            box=clip_normalizer.SQUARE,
            encoder=clip_normalizer.CPU_ENCODER,
        )
        assert "pad=1280:1280" not in stretched[stretched.index("-filter_complex") + 1]
        assert "pad=1280:1280" in fitted[fitted.index("-filter_complex") + 1]

    def test_the_black_picture_carries_the_days_mode(self):
        command = clip_normalizer.build_black_picture_command(
            "ffmpeg", "voice.mp4", "out.mp4", 5.0, MOMENT,
            clip_normalizer.SQUARE, encoder=clip_normalizer.CPU_ENCODER,
        )
        graph = command[command.index("-filter_complex") + 1]
        assert "pad=1280:1280" in graph

    def test_the_sound_only_day_writes_no_picture_at_all(self):
        command = clip_normalizer.build_sound_only_command(
            "voice.mp4", "out.mp4", 5.0, MOMENT,
        )
        assert "-vn" in command
        assert "-filter_complex" not in command
        assert "-pix_fmt" not in command

    def test_a_cut_piece_is_copied_and_never_fitted(self):
        command = clip_normalizer.build_piece_cut_command(
            "ffmpeg", "damaged.mp4", "piece-%03d.mp4"
        )
        assert "-c" in command and command[command.index("-c") + 1] == "copy"
        assert "-filter_complex" not in command


# ---------------------------------------------------------------------------
# Ticket 04 — the one-Clip day under the one-box rule
# ---------------------------------------------------------------------------

class TestTheOneClipDay:

    def test_an_exact_wide_picture_is_copied_untouched(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_230000.mp4", tool)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        closing = [closing_command(tool)]
        assert closing
        assert "-filter_complex" not in closing[0]
        assert "copy" in closing[0]

    def test_a_rebuilt_one_clip_day_uses_the_requested_encoder(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_230000.mp4", tool)
        tool.shapes[str(source)] = clip_normalizer.PictureShape(640, 480)
        seen = []
        real_choose = clip_normalizer.choose_encoder

        def choose(*args, **kwargs):
            seen.append(kwargs.get("requested_name"))
            return real_choose(*args, **kwargs)

        clip_normalizer.choose_encoder = choose
        try:
            result = make_engine(
                day_folder, tool, bin_folder, clock,
                requested_encoder="hevc_amf",
            ).run()
        finally:
            clip_normalizer.choose_encoder = real_choose

        assert result.exit_code == EXIT_COMPLETE, result.reason
        closing = closing_command(tool)
        assert "hevc_amf" in closing
        assert "hevc_nvenc" not in closing
        assert seen == ["hevc_amf"]

    def test_an_exact_portrait_picture_is_copied_untouched(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_230000.mp4", tool)
        tool.shapes[str(source)] = clip_normalizer.PORTRAIT

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        closing = [closing_command(tool)]
        assert "-filter_complex" not in closing[0]
        assert "copy" in closing[0]

    def test_a_four_by_three_picture_on_a_wide_day_is_rebuilt_stretched(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_230000.mp4", tool)
        tool.shapes[str(source)] = clip_normalizer.PictureShape(640, 480)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        closing = [closing_command(tool)]
        graph = closing[0][closing[0].index("-filter_complex") + 1]
        assert "scale=1280:720" in graph
        assert "pad=1280:1280" not in graph

    def test_a_three_by_four_picture_on_a_portrait_day_is_rebuilt_stretched(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_230000.mp4", tool)
        tool.shapes[str(source)] = clip_normalizer.PictureShape(720, 960)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        closing = [closing_command(tool)]
        graph = closing[0][closing[0].index("-filter_complex") + 1]
        assert "scale=720:1280" in graph
        assert "pad=1280:1280" not in graph

    def test_an_unreadable_one_clip_day_lands_square_with_bars(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_230000.mp4", tool)
        real = tool.shape

        def shape_of(tool_path, path):
            if str(path) == str(source):
                return None
            return real(tool_path, path)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        engine._read_shape = shape_of
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        closing = [closing_command(tool)]
        graph = closing[0][closing[0].index("-filter_complex") + 1]
        assert "scale=1280:1280" in graph
        assert "pad=1280:1280" in graph

    def test_a_copied_day_file_still_passes_the_checks_with_its_own_frame_rate(
        self, day_folder, tool, bin_folder, clock
    ):
        # The copied picture keeps the recorder's own rate; the day's sound rule
        # still bounds it and the file is delivered.
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(
            person, "Alif_260105_230000.mp4", tool,
            frames=250, seconds=10.0, converted=300,
        )

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert (day_folder / "Alif_20260105_230000.mp4").is_file()


# ---------------------------------------------------------------------------
# Ticket 05 — F6 and D8
# ---------------------------------------------------------------------------

def _unit(frame=None, pictures=300):
    return cleanup_checks.UnitMeasurement(
        pictures=pictures,
        recording_seconds=10.0,
        sound_seconds=10.0,
        own_pictures=pictures,
        frame=frame,
    )


def _copy_of(frame=None, pictures=300):
    return cleanup_checks.CopyMeasurement(
        copy=_unit(frame, pictures),
        original=_unit(clip_normalizer.LANDSCAPE, 300),
        day_name="Alif_20260105_230000.mp4",
        read_name="Alif_20260105_230000.mp4",
        day_box=clip_normalizer.LANDSCAPE,
    )


def _day_file(frame=None, pictures=300, box=None):
    return cleanup_checks.DayMeasurement(
        pictures=pictures,
        file_seconds=10.0,
        picture_end_seconds=10.0,
        pieces=(cleanup_checks.PieceVerdict(pictures=pictures),),
        groups_joined=1,
        recorded_seconds=0.0,
        kept_seconds=0.0,
        read_name="x.mp4",
        final_name="x.mp4",
        merged=True,
        day_box=box,
        frame=frame,
    )


class _StoredFrameTool:
    """Answers one decode with a stored frame a rotation note turns upright.

    A phone stores a portrait recording sideways and writes a rotation note; the
    tool turns the picture when it decodes it. The header numbers are the stored
    ones, which is exactly the trap the frame checks must not fall into.
    """

    def __init__(self, stored: str):
        self.stored = stored
        self.commands = []

    def __call__(self, command):
        self.commands.append(list(command))
        if "-progress" in command:
            line = ""
            if "-vn" not in command:
                line = (
                    f"  Stream #0:0[0x1](und): Video: h264 (High), yuv420p, "
                    f"{self.stored}, 30 fps\n"
                )
            return test_seam.LegacyCommandOutcome(
                0, f"frame=300\nout_time_us=10000000\n{line}"
            )
        return test_seam.LegacyCommandOutcome(0, "")


class TestTheFrameChecks:

    def test_the_frame_is_the_upright_size_and_not_the_stored_numbers(self):
        # The stored numbers say 1280x720; the picture a viewer sees is 720x1280.
        # The day's box is fitted to the upright picture, so that is the frame the
        # check must compare.
        measured = cleanup_checks.measure_file(
            "ffmpeg",
            "a.mp4",
            _StoredFrameTool("1280x720"),
            shape_reader=lambda tool_path, path: clip_normalizer.PORTRAIT,
        )
        assert measured.frame == clip_normalizer.PORTRAIT
        assert measured.codec == clip_normalizer.FAMILY_H264

    def test_a_frame_no_reader_could_answer_falls_back_to_the_stored_numbers(self):
        measured = cleanup_checks.measure_file(
            "ffmpeg", "a.mp4", _StoredFrameTool("1280x720")
        )
        assert measured.frame == clip_normalizer.LANDSCAPE

    def test_a_copy_exactly_the_day_box_passes_f6(self):
        verdict = cleanup_checks.check_fixed_copy(
            _copy_of(clip_normalizer.LANDSCAPE)
        )
        assert "F6" not in verdict.failures

    def test_a_copy_one_pixel_off_the_day_box_fails_f6(self):
        verdict = cleanup_checks.check_fixed_copy(
            _copy_of(clip_normalizer.PictureShape(1280, 719))
        )
        assert "F6" in verdict.failures
        assert "1280x719" in verdict.reason

    def test_a_copy_whose_frame_could_not_be_read_fails_f6(self):
        verdict = cleanup_checks.check_fixed_copy(_copy_of(None))
        assert "F6" in verdict.failures

    def test_no_shape_question_is_asked_when_no_box_was_given(self):
        measurement = cleanup_checks.CopyMeasurement(
            copy=_unit(None),
            original=_unit(clip_normalizer.LANDSCAPE),
            day_name="x.mp4",
            read_name="x.mp4",
        )
        assert "F6" not in cleanup_checks.check_fixed_copy(measurement).failures

    def test_a_day_file_exactly_the_day_box_passes_d8(self):
        verdict = cleanup_checks.check_day_file(
            _day_file(clip_normalizer.LANDSCAPE, box=clip_normalizer.LANDSCAPE)
        )
        assert "D8" not in verdict.failures

    def test_a_day_file_off_the_day_box_fails_d8(self):
        verdict = cleanup_checks.check_day_file(
            _day_file(
                clip_normalizer.PictureShape(1920, 1080),
                box=clip_normalizer.LANDSCAPE,
            )
        )
        assert "D8" in verdict.failures

    def test_a_day_file_with_no_picture_is_exempt_from_d8(self):
        verdict = cleanup_checks.check_day_file(
            _day_file(None, pictures=0, box=clip_normalizer.SQUARE)
        )
        assert "D8" not in verdict.failures

    def test_the_stray_proof_asks_no_shape_question(self):
        # prove_day_file is the adoption path: it passes no box, so D8 is skipped
        # and an older day file is never blocked over an upgrade.
        measured = cleanup_checks.DayMeasurement(
            pictures=300,
            file_seconds=10.0,
            picture_end_seconds=10.0,
            pieces=(cleanup_checks.PieceVerdict(pictures=300),),
            read_name="x.mp4",
            final_name="x.mp4",
            frame=clip_normalizer.PictureShape(1920, 1080),
        )
        assert "D8" not in cleanup_checks.check_day_file(measured).failures

    def test_no_check_asserts_a_bitrate_or_a_file_size(self):
        # The ceiling is a windowed average: a piece shorter than the window may
        # legitimately sit above the roof, so no check may ever judge a rate or a
        # size. The rule lives in the module's own words with the tests that prove
        # it, and this test proves the rule the words state.
        import inspect

        for name in (
            "check_unit",
            "check_rebuilt_index",
            "check_fixed_copy",
            "check_salvaged_piece",
            "check_day_file",
        ):
            source = inspect.getsource(getattr(cleanup_checks, name)).casefold()
            for word in ("bitrate", "bit_rate", "kbps", "file size", "filesize"):
                assert word not in source, (name, word)

    def test_the_frame_is_read_from_the_decode_that_counts_the_pictures(self):
        command = cleanup_engine.build_converted_count_command("ffmpeg", "a.mp4")
        assert command[command.index("-v") + 1] == "info"
        assert "-progress" in command
        assert "-vf" in command

    def test_a_failing_frame_check_follows_the_one_rewrite_then_give_up_path(
        self, day_folder, tool, bin_folder, clock
    ):
        # A copy that never measures the box fails F6 twice, and the day is given
        # up with every Original kept.
        person = day_folder / "Alif"
        person.mkdir()
        first = write_clip(person, "Alif_260105_230000.mp4", tool)
        second = write_clip(person, "Alif_260105_233000.mp4", tool)
        real = tool.shape

        def shape_of(tool_path, path):
            name = os.path.basename(str(path))
            if TEMP_PREFIX + "copy-" in name:
                return clip_normalizer.PictureShape(640, 480)
            return real(tool_path, path)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        engine._read_shape = shape_of
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        assert first.exists() and second.exists()
        assert "the fixed copy is not the day's own frame" in result.summary.unfinished[0]


# ---------------------------------------------------------------------------
# Ticket 06 — one run, one build
# ---------------------------------------------------------------------------

class TestOneRunOneBuild:

    def test_a_scratch_copy_from_another_run_is_swept_and_never_joined(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_230000.mp4", tool)
        stale = person / f"{TEMP_PREFIX}copy-01-old.mp4"
        stale.write_bytes(b"old settings")
        old = datetime.datetime.now().timestamp() - 7200
        os.utime(stale, (old, old))

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert not stale.exists()
        for command in tool.commands:
            assert str(stale) not in command

    def test_a_delivered_day_survives_a_later_run_untouched(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_230000.mp4", tool)
        first = make_engine(day_folder, tool, bin_folder, clock).run()
        assert first.exit_code == EXIT_COMPLETE
        day_file = day_folder / "Alif_20260105_230000.mp4"
        before = day_file.read_bytes()

        second = make_engine(
            day_folder, tool, bin_folder, clock, stray_day_file="park-and-rebuild"
        ).run()

        assert second.exit_code == EXIT_COMPLETE
        assert day_file.read_bytes() == before

    def test_an_adopted_square_day_still_gets_the_bars_sentence(
        self, day_folder, tool, bin_folder, clock
    ):
        # The line is measured from the file, and a square frame says the day was
        # written square. That is the one fact the bars sentence needs, so a day an
        # earlier run delivered is not left without it.
        stray = day_folder / "Alif_20260105_230000.mp4"
        stray.write_bytes(b"older day file")
        tool.media[str(stray)] = (300, 10.0)
        tool.shapes[str(stray)] = clip_normalizer.SQUARE
        tool.codecs[str(stray)] = "hevc"
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_230000.mp4", tool)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        block = summary_block(day_folder)
        assert any(
            "square frame 1280x1280" in line for line in picture_lines(day_folder)
        ), picture_lines(day_folder)
        assert any(BARS_SAID in line for line in block), block

    def test_an_adopted_stray_keeps_its_own_measured_frame_and_codec(
        self, day_folder, tool, bin_folder, clock
    ):
        # A day file an earlier run wrote before the box rule: 1920x1080, H.264.
        stray = day_folder / "Alif_20260105_230000.mp4"
        stray.write_bytes(b"older day file")
        tool.media[str(stray)] = (300, 10.0)
        tool.shapes[str(stray)] = clip_normalizer.PictureShape(1920, 1080)
        tool.codecs[str(stray)] = "h264"
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_230000.mp4", tool)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        lines = picture_lines(day_folder)
        assert any("its own frame 1920x1080, kept as an earlier run wrote it" in line
                   for line in lines), lines
        assert any(", picture H.264" in line for line in lines), lines

    def test_counted_shapes_accept_entry_objects_without_optional_outcome_fields(
        self,
    ):
        class MinimalEntry:
            empty = False
            picture_rescue_seconds = None
            shape = clip_normalizer.LANDSCAPE

        assert cleanup_engine.DayCleanup._counted_shapes([MinimalEntry()]) == [
            clip_normalizer.LANDSCAPE
        ]

        # Explicit settled outcomes still abstain from the Day Box survey.
        stub = type(
            "StubEntry",
            (),
            {
                "empty": False,
                "picture_rescue_seconds": None,
                "shape": None,
                "stub": True,
            },
        )()
        assert cleanup_engine.DayCleanup._counted_shapes([stub]) == []

    def test_every_run_decides_its_own_box_from_the_clips_it_has(self):
        wide = [
            type("Entry", (), {"empty": False, "picture_rescue_seconds": None,
                               "shape": clip_normalizer.LANDSCAPE})(),
        ]
        tall = [
            type("Entry", (), {"empty": False, "picture_rescue_seconds": None,
                               "shape": clip_normalizer.PictureShape(1080, 1920)})(),
        ]
        engine = object.__new__(cleanup_engine.DayCleanup)
        first, _ = engine._box_and_stretch(wide)
        second, _ = engine._box_and_stretch(tall)
        assert first == clip_normalizer.LANDSCAPE
        assert second == clip_normalizer.PORTRAIT

    def test_no_note_record_kind_about_the_box_exists(self):
        for kind in cleanup_engine.NOTE_KINDS:
            assert "BOX" not in kind


# ---------------------------------------------------------------------------
# Ticket 07 — the Picture line and its warnings
# ---------------------------------------------------------------------------

class TestThePictureLine:

    def test_a_square_day_reads_square_with_h265(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        first = write_clip(person, "Alif_260105_230000.mp4", tool)
        second = write_clip(person, "Alif_260105_233000.mp4", tool)
        tool.shapes[str(first)] = clip_normalizer.PORTRAIT
        tool.shapes[str(second)] = clip_normalizer.LANDSCAPE

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert any(
            line == f"{PICTURE_LABEL}Alif - square frame 1280x1280, picture H.265"
            for line in picture_lines(day_folder)
        ), picture_lines(day_folder)

    def test_a_copied_picture_reads_the_recorders_own_codec(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_230000.mp4", tool)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert any(
            line.endswith("picture H.264 (the recorder's own, copied untouched)")
            for line in picture_lines(day_folder)
        ), picture_lines(day_folder)

    def test_a_fallback_day_reads_the_h264_fallback(
        self, day_folder, tool, bin_folder, clock
    ):
        # Every H.265 rung fails, so the run writes the H.264 fallback and the
        # line says so. Two Clips make the day a rebuilt one rather than a copy.
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_230000.mp4", tool)
        write_clip(person, "Alif_260105_233000.mp4", tool)
        real = tool.__call__

        def fallback_only(command):
            text = " ".join(command)
            if command[-1] == "-" and any(
                name in text for name in ("hevc_nvenc", "hevc_qsv", "hevc_amf", "libx265")
            ):
                return test_seam.LegacyCommandOutcome(1, "no H.265 here")
            return real(command)

        result = make_engine(
            day_folder, tool, bin_folder, clock, runner=fallback_only
        ).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert any(
            "picture the H.264 fallback" in line
            for line in picture_lines(day_folder)
        ), picture_lines(day_folder)

    def test_a_sound_only_day_reads_no_picture(
        self, day_folder, tool, bin_folder, clock
    ):
        # Windows picture-first: an audio-only input is broken and recycled,
        # and the day is recorded as Settled without building a day file.
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person, "Alif_260105_230000.mp4", tool, frames=0, seconds=12.0
        )
        tool.pictureless.add(str(source))
        tool.peaks[str(source)] = -20.0

        result = make_engine(
            day_folder, tool, bin_folder, clock, pictureless_day_file="sound-only"
        ).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert not source.exists()
        assert (bin_folder / source.name).is_file()
        assert not list(day_folder.glob("Alif_20260105_*.mp4"))
        assert picture_lines(day_folder) == []
        block = summary_block(day_folder)
        assert any(
            line.startswith("Settled days:") and line.strip().endswith(" 1")
            for line in block
        ), block
        assert any(
            "Settled Day without output" in line for line in block
        ), block
        assert any(
            line.startswith("PICTURELESS Alif/Alif_260105_230000.mp4")
            for line in note_lines(day_folder)
        ), note_lines(day_folder)

    def test_the_stretch_warning_fires_when_a_picture_really_changed_shape(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_230000.mp4", tool)
        tool.shapes[str(source)] = clip_normalizer.PictureShape(640, 480)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        block = summary_block(day_folder)
        assert any(STRETCHED_SAID in line for line in block), block
        assert not any(BARS_SAID in line for line in block), block
        picture_at = next(
            index for index, line in enumerate(block)
            if line.startswith(PICTURE_LABEL)
        )
        assert block[picture_at + 1].strip() == STRETCHED_SAID

    def test_an_exact_match_day_stays_quiet(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_230000.mp4", tool)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        block = summary_block(day_folder)
        assert not any(STRETCHED_SAID in line for line in block), block
        assert not any(BARS_SAID in line for line in block), block

    def test_a_square_day_warns_about_bars_and_never_about_stretching(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        first = write_clip(person, "Alif_260105_230000.mp4", tool)
        second = write_clip(person, "Alif_260105_233000.mp4", tool)
        tool.shapes[str(first)] = clip_normalizer.PORTRAIT
        tool.shapes[str(second)] = clip_normalizer.LANDSCAPE

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        block = summary_block(day_folder)
        assert any(BARS_SAID in line for line in block), block
        assert not any(STRETCHED_SAID in line for line in block), block

    def test_the_short_bars_line_is_the_parked_swap_and_is_not_live(self):
        assert BARS_SAID != BARS_SAID_SHORT
        assert "one shape could not be read" in BARS_SAID
        assert "one shape could not be read" not in BARS_SAID_SHORT

    def test_a_codec_with_no_readable_frame_still_reads_sanely(self):
        report = cleanup_engine.PictureReport(
            person="Ana",
            frame=None,
            codec=clip_normalizer.FAMILY_H265,
            built=True,
        )
        assert report.line().endswith(
            "Ana - its frame could not be read, picture H.265"
        )

    def test_the_picture_line_sits_after_the_day_lines_and_before_the_screen_count(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_230000.mp4", tool)
        tool.damaged_clips.add(str(source))
        tool.prefixes[str(source)] = 10.0

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        block = summary_block(day_folder)
        picture_at = next(
            index for index, line in enumerate(block) if line.startswith(PICTURE_LABEL)
        )
        healed_at = next(
            index for index, line in enumerate(block)
            if line.startswith(cleanup_engine.SETTLED_DAYS_LABEL)
        )
        screen_at = next(
            index for index, line in enumerate(block)
            if line.startswith("screen Clips left untouched")
        )
        assert healed_at < picture_at < screen_at

    def test_the_machine_readable_payload_is_untouched(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_230000.mp4", tool)

        make_engine(day_folder, tool, bin_folder, clock).run()

        payloads = [
            line for line in note_lines(day_folder)
            if line.startswith("SUMMARY") and "=" in line
        ]
        assert payloads
        for field in ("day=", "people=", "fixed=", "merged=", "complete="):
            assert any(field in line for line in payloads)
        assert not any("picture=" in line.lower() for line in payloads)
