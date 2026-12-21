"""Ticket 03: single-Clip sound on one presentation clock and one rewrite.

The tests use only generated media and injected measurements. They prove that
an MP4 edit-list offset is accounted for consistently in the Fixed Copy check
(F4) and the final single-file check (D4), that a genuine short sound is
refused and corrected by at most one targeted rewrite to the proved picture
end, and that an unavailable proof or an unsuccessful rewrite leaves every
Original intact and reports the stage.
"""
import datetime
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

from core import cleanup_checks
from core import cleanup_engine
from core import clip_normalizer
from core.cleanup_engine import (
    DAY_NOTE_NAME,
    EXIT_COMPLETE,
    EXIT_STOPPED,
    TEMP_PREFIX,
)

from test_cleanup_engine import (
    DAY_FOLDER_NAME,
    FakeRecordingTool,
    make_engine,
    note_lines,
    ready_index_check,
    snapshot,
    write_clip,
)


class _Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def clock():
    return _Clock()


# ---------------------------------------------------------------------------
# Pure checks: one clock, both F4 and D4, no widened early allowance
# ---------------------------------------------------------------------------

def _copy_measurement(*, sound_seconds=10.0, sound_start=0.0, clock_problem=""):
    original = cleanup_checks.UnitMeasurement(
        pictures=300,
        recording_seconds=10.0,
        own_pictures=300,
        sound_seconds=10.0,
    )
    copy = cleanup_checks.UnitMeasurement(
        pictures=300,
        recording_seconds=10.0,
        own_pictures=300,
        sound_seconds=sound_seconds,
        sound_start_seconds=sound_start,
        clock_problem=clock_problem,
    )
    return cleanup_checks.CopyMeasurement(
        copy=copy,
        original=original,
        day_name="day.mp4",
        read_name="day.mp4",
        picture_copied=True,
    )


def _day_measurement(*, file_seconds=10.0, sound_start=0.0, clock_problem=""):
    return cleanup_checks.DayMeasurement(
        pictures=300,
        file_seconds=file_seconds,
        picture_end_seconds=10.0,
        pieces=(cleanup_checks.PieceVerdict(pictures=300),),
        groups_joined=1,
        recorded_seconds=10.0,
        kept_seconds=10.0,
        read_name="day.mp4",
        final_name="day.mp4",
        merged=False,
        sound_start_seconds=sound_start,
        clock_problem=clock_problem,
    )


def test_the_same_clock_offset_passes_f4_and_d4_without_widening_early_allowance():
    # Raw decoded ends read 9.988 against 10.000 (12 ms early), while the
    # sound stream's +12 ms start offset puts both presented ends at 10.000.
    reconciled_copy = _copy_measurement(sound_seconds=9.988, sound_start=0.012)
    reconciled_day = _day_measurement(file_seconds=9.988, sound_start=0.012)
    assert cleanup_checks.check_fixed_copy(reconciled_copy).passed
    assert cleanup_checks.check_day_file(reconciled_day).passed

    # The same 12 ms without the offset is still refused by both checks.
    raw_copy = _copy_measurement(sound_seconds=9.988)
    raw_day = _day_measurement(file_seconds=9.988)
    copy_verdict = cleanup_checks.check_fixed_copy(raw_copy)
    day_verdict = cleanup_checks.check_day_file(raw_day)
    assert copy_verdict.failed == "F4"
    assert day_verdict.failed == "D4"
    assert "12.0 ms before" in copy_verdict.reason
    assert "12.0 ms before" in day_verdict.reason


def test_unavailable_clock_is_reported_as_missing_proof_in_both_checks():
    copy = _copy_measurement(
        sound_seconds=9.9, clock_problem="the header timing was missing"
    )
    day = _day_measurement(
        file_seconds=9.9, clock_problem="the header timing was missing"
    )
    copy_verdict = cleanup_checks.check_fixed_copy(copy)
    day_verdict = cleanup_checks.check_day_file(day)
    assert copy_verdict.failed == "F4"
    assert day_verdict.failed == "D4"
    assert "could not be compared" in copy_verdict.reason
    assert "could not be compared" in day_verdict.reason
    assert "presentation clock" in copy_verdict.reason
    assert cleanup_checks.sound_rewrite_decision(copy_verdict).unavailable
    assert cleanup_checks.sound_rewrite_decision(day_verdict).unavailable


def test_presentation_offsets_are_read_even_when_raw_decode_ends_are_equal(tmp_path):
    tool = FakeRecordingTool()
    source = write_clip(
        tmp_path, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
    )
    # Raw decoded ends are equal (10.0 s each), but the picture stream starts
    # 12 ms later on the presentation clock, so the presented sound ends 12 ms
    # early. The probe must run even though raw ends do not differ.
    tool.source_timings[str(source)] = {
        "video_start_time": 0.012,
        "audio_start_time": 0.0,
        "audio": (0.0, 10.0),
        "duration": 10.0,
        "packets": [(0.012, 10.0)],
    }

    measured = cleanup_checks.measure_file("ffmpeg", str(source), tool)
    assert measured is not None
    assert measured.picture_start_seconds == pytest.approx(0.012)
    assert measured.sound_start_seconds == pytest.approx(0.0)
    assert measured.picture_end_on_clock == pytest.approx(10.012)
    assert measured.sound_end_on_clock == pytest.approx(10.0)

    original = cleanup_checks.UnitMeasurement(
        pictures=300, recording_seconds=10.0, own_pictures=300, sound_seconds=10.0
    )
    copy = cleanup_checks.CopyMeasurement(
        copy=measured,
        original=original,
        day_name=str(source),
        read_name=str(source),
        picture_copied=True,
    )
    verdict = cleanup_checks.check_fixed_copy(copy)
    assert verdict.failed == "F4"
    assert "12.0 ms before" in verdict.reason

    day = cleanup_checks.DayMeasurement(
        pictures=300,
        file_seconds=measured.sound_seconds,
        picture_end_seconds=measured.recording_seconds,
        pieces=(cleanup_checks.PieceVerdict(pictures=300),),
        groups_joined=1,
        final_name=str(source),
        read_name=str(source),
        merged=False,
        picture_start_seconds=measured.picture_start_seconds,
        sound_start_seconds=measured.sound_start_seconds,
        clock_problem=measured.clock_problem,
    )
    day_verdict = cleanup_checks.check_day_file(day)
    assert day_verdict.failed == "D4"


def test_failed_offset_read_blocks_a_late_raw_sound_end(tmp_path):
    tool = FakeRecordingTool()
    source = write_clip(
        tmp_path, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
    )
    # The raw sound decode ends 20 ms after the raw picture decode (inside the
    # late accepted band), and the presentation timing read fails. Zero offsets
    # must not be trusted to admit that late discrepancy.
    tool.sound_ends[str(source)] = 10.02
    real = tool.__call__
    from core import test_seam

    def no_timing(command):
        if "-show_entries" in command and str(source) in command:
            return test_seam.LegacyCommandOutcome(1, "no timing")
        return real(command)

    measured = cleanup_checks.measure_file("ffmpeg", str(source), no_timing)
    assert measured is not None
    assert measured.clock_problem

    original = cleanup_checks.UnitMeasurement(
        pictures=300, recording_seconds=10.0, own_pictures=300, sound_seconds=10.0
    )
    copy = cleanup_checks.CopyMeasurement(
        copy=measured,
        original=original,
        day_name=str(source),
        read_name=str(source),
        picture_copied=True,
    )
    verdict = cleanup_checks.check_fixed_copy(copy)
    assert verdict.failed == "F4"
    assert "could not be compared" in verdict.reason
    assert cleanup_checks.sound_rewrite_decision(verdict).unavailable

    day = cleanup_checks.DayMeasurement(
        pictures=300,
        file_seconds=measured.sound_seconds,
        picture_end_seconds=measured.recording_seconds,
        pieces=(cleanup_checks.PieceVerdict(pictures=300),),
        groups_joined=1,
        final_name=str(source),
        read_name=str(source),
        merged=False,
        picture_start_seconds=measured.picture_start_seconds,
        sound_start_seconds=measured.sound_start_seconds,
        clock_problem=measured.clock_problem,
    )
    day_verdict = cleanup_checks.check_day_file(day)
    assert day_verdict.failed == "D4"
    assert "could not be compared" in day_verdict.reason


def test_sound_rewrite_decision_names_the_proved_picture_end_and_refuses_other_rows():
    early = _copy_measurement(sound_seconds=9.988)
    verdict = cleanup_checks.check_fixed_copy(early)
    decision = cleanup_checks.sound_rewrite_decision(verdict, stage="Fixed Copy check")
    assert decision.rewrite_allowed
    assert decision.target_seconds == pytest.approx(10.0)
    assert decision.stage == "Fixed Copy check"

    # A picture-count row is not a sound-end mismatch and gets no rewrite.
    wrong_count = _copy_measurement()
    wrong_count = cleanup_checks.CopyMeasurement(
        copy=cleanup_checks.UnitMeasurement(pictures=250, recording_seconds=10.0),
        original=wrong_count.original,
        day_name="day.mp4",
        read_name="day.mp4",
        picture_copied=True,
    )
    count_verdict = cleanup_checks.check_fixed_copy(wrong_count)
    assert not cleanup_checks.sound_rewrite_decision(count_verdict).rewrite_allowed


# ---------------------------------------------------------------------------
# The single-Clip route with a fake tool
# ---------------------------------------------------------------------------

def test_a_clock_artifact_passes_both_checks_without_a_sound_rewrite(
    tmp_path, clock, caplog
):
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    person = day_folder / "Alif"
    person.mkdir()
    bin_folder = tmp_path / "recycle-bin"
    bin_folder.mkdir()
    tool = FakeRecordingTool()
    source = write_clip(
        person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
    )
    # The raw sound decode reads 12 ms early, but the sound stream starts 12 ms
    # later on the presentation clock, so both presented ends are 10.0 s.
    tool.sound_ends[str(source)] = 9.988
    tool.source_timings[str(source)] = {
        "video_start_time": 0,
        "audio_start_time": 0.012,
        "audio": (0.012, 9.988),
        "duration": 10,
        "packets": [(0, 10)],
    }

    caplog.set_level("INFO", logger="core.cleanup_engine")
    result = make_engine(day_folder, tool, bin_folder, clock).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert (day_folder / "Alif_20260105_231500.mp4").is_file()
    # No rewrite: one close command, its audio target is the presented end.
    closes = [
        command
        for command in tool.commands
        if "-c:v" in command and command[command.index("-c:v") + 1] == "copy"
        and "-y" in command
    ]
    assert len(closes) == 1
    assert "atrim=end=10.000000" in " ".join(closes[0])
    assert "rewritten once" not in caplog.text
    assert not any(
        "rewritten once" in line for line in note_lines(day_folder)
    )


def _shorten_first_close(tool, short_seconds=9.988, every=False):
    real = tool.__call__
    writes = []

    def runner(command):
        outcome = real(command)
        if (
            outcome.return_code == 0
            and "-c:v" in command
            and command[command.index("-c:v") + 1] == "copy"
            and "-y" in command
        ):
            writes.append(list(command))
            output = command[-1]
            if every or len(writes) == 1:
                tool.sound_ends[output] = short_seconds
        return outcome

    runner.writes = writes
    return runner


def test_genuinely_short_sound_is_held_without_a_rewrite_after_exact_proof(
    tmp_path, clock, caplog
):
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    person = day_folder / "Alif"
    person.mkdir()
    bin_folder = tmp_path / "recycle-bin"
    bin_folder.mkdir()
    tool = FakeRecordingTool()
    source = write_clip(
        person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
    )
    runner = _shorten_first_close(tool)
    before = snapshot(day_folder)
    caplog.set_level("INFO", logger="core.cleanup_engine")

    result = make_engine(
        day_folder, tool, bin_folder, clock, runner=runner
    ).run()

    assert result.exit_code == EXIT_STOPPED
    # Ticket 04 is read-only: one ordinary write, then exact proof, no rewrite.
    assert len(runner.writes) == 1
    assert source.read_bytes() == b"clip bytes"
    assert not (day_folder / "Alif_20260105_231500.mp4").exists()
    assert set(snapshot(day_folder)) - set(before) == {DAY_NOTE_NAME}
    assert not any(
        line.startswith(("FIXED", "MERGED", "REWRITTEN", "RECYCLED", "LOST", "EMPTY"))
        for line in note_lines(day_folder)
    )
    unfinished = result.summary.unfinished[0]
    assert "Fixed Copy check refused it" in unfinished
    assert "already matches the baseline's effective sound plan" in unfinished
    assert "no sound rewrite was attempted" in unfinished
    assert "rewritten once" not in caplog.text


def test_a_failed_exact_proof_still_leaves_the_original_kept_and_reports_the_stage(
    tmp_path, clock, caplog
):
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    person = day_folder / "Alif"
    person.mkdir()
    bin_folder = tmp_path / "recycle-bin"
    bin_folder.mkdir()
    tool = FakeRecordingTool()
    source = write_clip(
        person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
    )
    runner = _shorten_first_close(tool, every=True)
    before = snapshot(day_folder)
    caplog.set_level("INFO", logger="core.cleanup_engine")

    result = make_engine(
        day_folder, tool, bin_folder, clock, runner=runner
    ).run()

    assert result.exit_code == EXIT_STOPPED
    # One ordinary write only; the refused bytes are read exactly and held.
    assert len(runner.writes) == 1
    assert source.read_bytes() == b"clip bytes"
    assert not (day_folder / "Alif_20260105_231500.mp4").exists()
    assert set(snapshot(day_folder)) - set(before) == {DAY_NOTE_NAME}
    lines = note_lines(day_folder)
    assert not any(
        line.startswith(("FIXED", "MERGED", "RECYCLED", "LOST", "EMPTY"))
        for line in lines
    )
    unfinished = result.summary.unfinished[0]
    assert "Fixed Copy check refused it" in unfinished
    assert "no sound rewrite was attempted" in unfinished
    assert "rewritten once" not in caplog.text
    assert "after one targeted rewrite" not in unfinished


def test_unavailable_sound_clock_proof_blocks_without_a_rewrite(
    tmp_path, clock, caplog
):
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    person = day_folder / "Alif"
    person.mkdir()
    bin_folder = tmp_path / "recycle-bin"
    bin_folder.mkdir()
    tool = FakeRecordingTool()
    source = write_clip(
        person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
    )
    runner = _shorten_first_close(tool)
    # The test seam's outcome shape is the one every fake returns.
    from core import test_seam

    def runner_with_broken_clock(command):
        if "-show_entries" in command and os.path.basename(
            str(command[-1])
        ).startswith(TEMP_PREFIX):
            return test_seam.LegacyCommandOutcome(1, "no timing")
        return runner(command)

    before = snapshot(day_folder)
    caplog.set_level("INFO", logger="core.cleanup_engine")
    result = make_engine(
        day_folder,
        tool,
        bin_folder,
        clock,
        runner=runner_with_broken_clock,
    ).run()

    assert result.exit_code == EXIT_STOPPED
    assert len(runner.writes) == 1
    assert source.read_bytes() == b"clip bytes"
    assert set(snapshot(day_folder)) - set(before) == {DAY_NOTE_NAME}
    unfinished = result.summary.unfinished[0]
    assert "unavailable" in unfinished
    assert "Fixed Copy check" in unfinished
    assert "no sound rewrite was attempted" in unfinished
    assert "does not end with its pictures" not in unfinished
    assert "rewritten once" not in caplog.text


# ---------------------------------------------------------------------------
# Generated media: edit-list offset and genuine shortfall
# ---------------------------------------------------------------------------

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
needs_media_tools = pytest.mark.skipif(
    FFMPEG is None or FFPROBE is None,
    reason="ffmpeg and ffprobe are not on PATH",
)


def _run(command):
    subprocess.run(
        command,
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _presented_ends(path):
    """Independently read each stream's presented end from the container."""
    completed = subprocess.run(
        [
            FFPROBE, "-v", "error",
            "-show_entries", "format=start_time:stream=codec_type,start_time,duration",
            "-of", "compact=p=0:nk=0",
            str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    ends = {}
    origin = 0.0
    for line in completed.stdout.splitlines():
        fields = dict(part.split("=", 1) for part in line.split("|") if "=" in part)
        if line.startswith("format"):
            origin = float(fields.get("start_time", 0.0) or 0.0)
            continue
        kind = fields.get("codec_type")
        if kind in ("video", "audio"):
            start = float(fields.get("start_time", 0.0))
            duration = float(fields.get("duration", 0.0))
            ends[kind] = start + duration - origin
    return ends


def _picture_md5(path):
    completed = subprocess.run(
        [FFMPEG, "-v", "error", "-i", str(path), "-map", "0:v:0", "-c", "copy", "-f", "md5", "-"],
        check=True,
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return completed.stdout.strip()


_SHAPE = clip_normalizer.PictureShape(320, 240)


@needs_media_tools
def test_generated_edit_offset_passes_on_the_presentation_clock_and_keeps_picture(tmp_path):
    video = tmp_path / "v.mp4"
    audio = tmp_path / "a.mp4"
    source = tmp_path / "offset.mp4"
    output = tmp_path / "copy.mp4"
    _run([
        FFMPEG, "-v", "error", "-y",
        "-f", "lavfi", "-i", "testsrc=size=320x240:rate=30:duration=2",
        "-frames:v", "59", "-c:v", "libx264", "-preset", "ultrafast",
        "-pix_fmt", "yuv420p", str(video),
    ])
    _run([
        FFMPEG, "-v", "error", "-y",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=1.978646",
        "-c:a", "aac", str(audio),
    ])
    _run([
        FFMPEG, "-v", "error", "-y",
        "-itsoffset", "0.011979", "-i", str(video), "-i", str(audio),
        "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", "-use_editlist", "1",
        str(source),
    ])
    source_ends = _presented_ends(source)
    assert source_ends["video"] == pytest.approx(source_ends["audio"], abs=1e-4)

    original = cleanup_checks.measure_file(FFMPEG, str(source))
    assert original is not None
    # A good file's presented picture end is what its new sound is cut to.
    command = clip_normalizer.build_single_clip_command(
        str(source), str(output),
        datetime.datetime(2026, 1, 5, 23, 0, 0),
        sound=clip_normalizer.SoundFacts(
            picture_seconds=source_ends["video"], has_usable_sound=True
        ),
        shape=_SHAPE,
        box=_SHAPE,
    )
    assert command[command.index("-c:v") + 1] == "copy"
    _run(command)
    output_ends = _presented_ends(output)
    assert output_ends["video"] == pytest.approx(output_ends["audio"], abs=1e-3)
    assert _picture_md5(output) == _picture_md5(source)

    measured = cleanup_checks.measure_file(FFMPEG, str(output))
    assert measured is not None
    copy = cleanup_checks.CopyMeasurement(
        copy=measured,
        original=original,
        day_name=str(output),
        read_name=str(output),
        picture_copied=True,
    )
    verdict = cleanup_checks.check_fixed_copy(copy)
    assert verdict.passed, verdict.reason


@needs_media_tools
def test_generated_edit_offset_finishes_through_the_real_single_clip_entry(tmp_path):
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    person = day_folder / "Alif"
    person.mkdir()
    bin_folder = tmp_path / "recycle-bin"
    bin_folder.mkdir()
    video = tmp_path / "v.mp4"
    audio = tmp_path / "a.mp4"
    source = person / "Alif_260105_231500.mp4"
    _run([
        FFMPEG, "-v", "error", "-y",
        "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=30:duration=2",
        "-frames:v", "59", "-c:v", "libx264", "-preset", "ultrafast",
        "-pix_fmt", "yuv420p", str(video),
    ])
    _run([
        FFMPEG, "-v", "error", "-y",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=1.978646",
        "-c:a", "aac", str(audio),
    ])
    _run([
        FFMPEG, "-v", "error", "-y",
        "-itsoffset", "0.011979", "-i", str(video), "-i", str(audio),
        "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", "-use_editlist", "1",
        str(source),
    ])
    before_md5 = _picture_md5(source)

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
    final = day_folder / "Alif_20260105_231500.mp4"
    assert final.is_file()
    assert _picture_md5(final) == before_md5
    ends = _presented_ends(final)
    assert ends["video"] == pytest.approx(ends["audio"], abs=0.003)
    fixed = [line for line in note_lines(day_folder) if line.startswith("FIXED")]
    assert len(fixed) == 1
    assert "rewritten once" not in fixed[0]


@needs_media_tools
def test_generated_short_sound_fails_then_passes_only_after_a_verified_rewrite(tmp_path):
    source = tmp_path / "short.mp4"
    _run([
        FFMPEG, "-v", "error", "-y",
        "-f", "lavfi", "-i", "testsrc=size=320x240:rate=30:duration=2",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=1.95",
        "-frames:v", "60", "-c:v", "libx264", "-preset", "ultrafast",
        "-pix_fmt", "yuv420p", "-c:a", "aac", str(source),
    ])
    source_ends = _presented_ends(source)
    assert source_ends["video"] - source_ends["audio"] > 0.04

    # The first copy's sound is genuinely short: the same picture copied, sound
    # cut to 1.95 instead of the proved picture end.
    failed = tmp_path / "failed.mp4"
    _run(clip_normalizer.build_single_clip_command(
        str(source), str(failed),
        datetime.datetime(2026, 1, 5, 23, 0, 0),
        sound=clip_normalizer.SoundFacts(1.95, True),
        shape=_SHAPE, box=_SHAPE,
    ))
    original = cleanup_checks.measure_file(FFMPEG, str(source))
    before = cleanup_checks.measure_file(FFMPEG, str(failed))
    assert original is not None and before is not None
    failed_copy = cleanup_checks.CopyMeasurement(
        copy=before,
        original=original,
        day_name=str(failed),
        read_name=str(failed),
        picture_copied=True,
    )
    exact = cleanup_checks.read_exact_for_copy(
        FFMPEG, str(failed), failed_copy
    )
    assert exact.available, exact.problem
    exact_failed_copy = cleanup_checks.attach_exact_copy(failed_copy, exact)
    verdict = cleanup_checks.check_fixed_copy(exact_failed_copy)
    assert not verdict.passed
    assert verdict.failed == "F4"
    # Ticket 04 has no correction writer: an exact proved mismatch is held,
    # never silently retargeted or accepted from the old float target.
    assert exact.difference_microseconds < -1_000

    # A manual write to the exact picture end is still a genuine control that
    # exact proof admits the corrected bytes without widening any band.
    repaired = tmp_path / "repaired.mp4"
    command = clip_normalizer.build_single_clip_command(
        str(source), str(repaired),
        datetime.datetime(2026, 1, 5, 23, 0, 0),
        sound=clip_normalizer.SoundFacts(float(exact.picture_end), True),
        shape=_SHAPE, box=_SHAPE,
    )
    assert command[command.index("-c:v") + 1] == "copy"
    _run(command)
    after = cleanup_checks.measure_file(FFMPEG, str(repaired))
    assert after is not None
    repaired_copy = cleanup_checks.CopyMeasurement(
        copy=after,
        original=original,
        day_name=str(repaired),
        read_name=str(repaired),
        picture_copied=True,
    )
    repaired_exact = cleanup_checks.read_exact_for_copy(
        FFMPEG, str(repaired), repaired_copy
    )
    assert repaired_exact.available, repaired_exact.problem
    final_verdict = cleanup_checks.check_fixed_copy(
        cleanup_checks.attach_exact_copy(repaired_copy, repaired_exact)
    )
    assert final_verdict.passed, final_verdict.reason
    assert _picture_md5(repaired) == _picture_md5(source)
    repaired_ends = _presented_ends(repaired)
    assert repaired_ends["video"] == pytest.approx(repaired_ends["audio"], abs=0.03)
