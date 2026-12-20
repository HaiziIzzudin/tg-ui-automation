"""Ticket 05: recover early sound on a retimed Fixed Copy (several-Clip route).

Only injected measurements and generated media are used. The tests drive the
66.7 ms and 100.0 ms shortfalls through several-Clip cleanup, check that the
shared one-rewrite contract compares the intended sound target with the
source's native and converted counts and the copy's own picture end, and prove
the final output independently (Clip order, exact summed picture count and
presented track ends).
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
    snapshot,
    write_clip,
)


def ready_index_check():
    from core import index_rebuild

    return index_rebuild.ToolCheck(
        ready=True,
        found=True,
        path=index_rebuild.default_tool_path(),
        sentence=index_rebuild.READY_SENTENCE,
    )


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def clock():
    return Clock()


# ---------------------------------------------------------------------------
# Pure contract: compare intended target, native/converted counts, copy end
# ---------------------------------------------------------------------------

def _retimed_copy(
    *,
    copy_pictures=176,
    original_pictures=176,
    original_native=176,
    sound_seconds=None,
    copy_clock_problem="",
    original_count_basis=cleanup_checks.COUNT_BASIS_CONVERTED,
):
    original = cleanup_checks.UnitMeasurement(
        pictures=original_pictures,
        recording_seconds=original_native / 30,
        own_pictures=original_native,
        sound_seconds=original_native / 30,
        retimed=True,
        count_basis=original_count_basis,
    )
    if sound_seconds is None:
        sound_seconds = (original_pictures / 30) - 2 / 30
    copy = cleanup_checks.UnitMeasurement(
        pictures=copy_pictures,
        recording_seconds=copy_pictures / 30,
        own_pictures=copy_pictures,
        sound_seconds=sound_seconds,
        retimed=True,
        clock_problem=copy_clock_problem,
    )
    return cleanup_checks.CopyMeasurement(
        copy=copy,
        original=original,
        day_name="copy.mp4",
        read_name="copy.mp4",
        picture_copied=False,
    )


def test_six_six_point_seven_and_one_hundred_ms_shortfalls_name_the_verified_end():
    for gap in (2 / 30, 3 / 30):
        measurement = _retimed_copy(sound_seconds=(176 / 30) - gap)
        verdict = cleanup_checks.check_fixed_copy(measurement)
        assert verdict.failed == "F4"
        assert f"{gap * 1000:.1f} ms before" in verdict.reason
        decision = cleanup_checks.sound_rewrite_decision(
            verdict, stage="Fixed Copy check"
        )
        assert decision.rewrite_allowed, decision.reason
        assert not decision.unavailable
        assert decision.target_seconds == pytest.approx(176 / 30)

    # A copy whose picture grew to the Original's own native span is explained:
    # the sound target moves to the copy's verified picture end.
    for copy_pictures, gap in ((178, 2 / 30), (179, 3 / 30)):
        measurement = _retimed_copy(
            copy_pictures=copy_pictures,
            original_pictures=176,
            original_native=copy_pictures,
            sound_seconds=(176 / 30),
        )
        verdict = cleanup_checks.check_fixed_copy(measurement)
        assert verdict.failed == "F4"
        decision = cleanup_checks.sound_rewrite_decision(
            verdict, stage="Fixed Copy check"
        )
        assert decision.rewrite_allowed, decision.reason
        assert decision.target_seconds == pytest.approx(copy_pictures / 30)


def test_an_unexplained_picture_growth_is_not_given_a_rewrite():
    measurement = _retimed_copy(
        copy_pictures=179,
        original_pictures=176,
        original_native=176,
        sound_seconds=(176 / 30),
    )
    verdict = cleanup_checks.check_fixed_copy(measurement)
    assert verdict.failed == "F4"
    decision = cleanup_checks.sound_rewrite_decision(
        verdict, stage="Fixed Copy check"
    )
    assert not decision.rewrite_allowed
    assert "179" in decision.reason
    assert "176" in decision.reason


def test_missing_clock_or_measurement_is_unavailable_not_a_refusal_to_rewrite():
    measurement = _retimed_copy(
        sound_seconds=(176 / 30) - 2 / 30,
        copy_clock_problem="the header timing was missing",
    )
    verdict = cleanup_checks.check_fixed_copy(measurement)
    assert verdict.failed == "F4"
    decision = cleanup_checks.sound_rewrite_decision(
        verdict, stage="Fixed Copy check"
    )
    assert decision.unavailable
    assert not decision.rewrite_allowed

    missing = cleanup_checks.CheckResult(
        passed=False,
        failures=("F4",),
        reason="its sound ends early",
        measurement=None,
    )
    assert cleanup_checks.sound_rewrite_decision(missing).unavailable


# ---------------------------------------------------------------------------
# The several-Clip route with a fake tool
# ---------------------------------------------------------------------------

def _atrim_target(command):
    import re

    for argument in command:
        matched = re.search(r"atrim=end=([0-9.]+)", str(argument))
        if matched:
            return float(matched.group(1))
    raise AssertionError("the copy command named no sound end")


def _control_copy(
    tool,
    source_name,
    *,
    copy_pictures=None,
    shorten=0.0,
    every=False,
):
    """Script the copy written from *source_name* and record its commands."""
    real = tool.__call__
    writes = []
    joined = []

    def runner(command):
        outcome = real(command)
        if (
            outcome.return_code == 0
            and "-f" in command
            and command[command.index("-f") + 1] == "concat"
        ):
            list_path = command[command.index("-i") + 1]
            text = Path(list_path).read_text(encoding="utf-8")
            joined.append(
                [
                    line.strip()[len("file '"):-1].replace("/", os.sep)
                    for line in text.splitlines()
                    if line.strip().startswith("file '")
                ]
            )
        if (
            outcome.return_code == 0
            and "-filter_complex" in command
            and "-i" in command
        ):
            source = command[command.index("-i") + 1]
            if os.path.basename(source) == source_name:
                output = command[-1]
                writes.append(list(command))
                if copy_pictures is not None:
                    tool.media[output] = (
                        copy_pictures,
                        copy_pictures / clip_normalizer.TARGET_FRAME_RATE,
                    )
                    tool.converted[output] = copy_pictures
                target = _atrim_target(command)
                if every or len(writes) == 1:
                    tool.sound_ends[output] = target - shorten
                else:
                    tool.sound_ends[output] = target
        return outcome

    runner.writes = writes
    runner.joined = joined
    return runner


def _two_clip_day(tmp_path, tool):
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    person = day_folder / "Alif"
    person.mkdir()
    first = write_clip(
        person, "Alif_260105_230000.mp4", tool, frames=176,
        seconds=176 / 30, converted=176,
    )
    second = write_clip(
        person, "Alif_260105_230200.mp4", tool, frames=100,
        seconds=100 / 30, converted=100,
    )
    return day_folder, person, first, second


@pytest.mark.parametrize(
    "label,original_native,copy_pictures,shorten",
    [
        ("genuine-66.7ms", 176, 176, 2 / 30),
        ("genuine-100ms", 176, 176, 3 / 30),
        ("explained-66.7ms", 178, 178, 0.0),
        ("explained-100ms", 179, 179, 0.0),
    ],
)
def test_a_proved_retimed_copy_sound_shortfall_is_repaired_once(
    tmp_path, clock, caplog, label, original_native, copy_pictures, shorten
):
    tool = FakeRecordingTool()
    day_folder, person, first, second = _two_clip_day(tmp_path, tool)
    # The source's own count and the conversion count can differ by the
    # re-timing rounding the check allows.
    tool.media[str(first)] = (original_native, original_native / 30)
    tool.converted[str(first)] = 176
    runner = _control_copy(
        tool,
        first.name,
        copy_pictures=copy_pictures,
        shorten=shorten,
    )
    caplog.set_level("INFO", logger="core.cleanup_engine")

    result = make_engine(
        day_folder, tool, None, clock, runner=runner,
        index_check=ready_index_check,
    ).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert len(runner.writes) == 2
    expected_end = copy_pictures / 30
    assert _atrim_target(runner.writes[1]) == pytest.approx(expected_end)
    final = day_folder / "Alif_20260105_230000.mp4"
    assert final.is_file()
    # Clip order: the copies were joined in recording order.
    listed = runner.joined[0]
    assert len(listed) == 2
    assert "copy-01" in os.path.basename(listed[0])
    assert "copy-02" in os.path.basename(listed[1])
    # Exact summed picture count and presented track ends.
    total = copy_pictures + 100
    final_facts = tool._lookup(tool.media, str(final))
    assert final_facts == (total, pytest.approx(total / 30))
    assert tool._lookup(tool.converted, str(final)) == total
    assert tool._lookup(tool.sound_ends, str(final)) == pytest.approx(
        total / 30 + cleanup_engine.SOUND_FRAME_SECONDS
    )
    merged = [line for line in note_lines(day_folder) if line.startswith("MERGED")]
    assert len(merged) == 1
    assert "sound rewritten once to the proved picture end" in merged[0]
    assert "rewritten once to the proved picture end" in caplog.text
    assert any(
        "rewritten once to the proved picture end" in message
        for message in result.messages
    )



def _no_day_marks(day_folder):
    return [
        line for line in note_lines(day_folder)
        if line.startswith(("FIXED", "MERGED", "RECYCLED", "LOST", "EMPTY"))
    ]


def test_a_replacement_that_still_fails_is_refused_after_one_rewrite(
    tmp_path, clock, caplog
):
    tool = FakeRecordingTool()
    day_folder, person, first, second = _two_clip_day(tmp_path, tool)
    before = snapshot(day_folder)
    runner = _control_copy(
        tool, first.name, shorten=2 / 30, every=True
    )
    caplog.set_level("INFO", logger="core.cleanup_engine")

    result = make_engine(
        day_folder, tool, None, clock, runner=runner,
        index_check=ready_index_check,
    ).run()

    assert result.exit_code == EXIT_STOPPED
    # Initial write plus the one permitted targeted rewrite, no second retry.
    assert len(runner.writes) == 2
    assert first.read_bytes() == b"clip bytes"
    assert second.read_bytes() == b"clip bytes"
    assert not (day_folder / "Alif_20260105_230000.mp4").exists()
    assert set(snapshot(day_folder)) - set(before) == {DAY_NOTE_NAME}
    assert _no_day_marks(day_folder) == []
    unfinished = result.summary.unfinished[0]
    assert "fixed copy's sound does not end with its pictures" in unfinished
    assert "after one targeted rewrite" in unfinished
    assert "66.7 ms before its pictures do" in unfinished
    assert "pictures in previously verified copies: 0" in unfinished
    assert "no earlier Fixed Copy passed" in unfinished
    assert "the failed Clip's own picture count is 176" in unfinished


def test_an_unexplained_picture_growth_blocks_without_a_rewrite(
    tmp_path, clock, caplog
):
    tool = FakeRecordingTool()
    day_folder, person, first, second = _two_clip_day(tmp_path, tool)
    # The source's own count is 176, so a copy holding 179 pictures grew three
    # pictures for no measured reason even though it is inside the F2 band.
    tool.media[str(first)] = (176, 176 / 30)
    tool.converted[str(first)] = 176
    before = snapshot(day_folder)
    runner = _control_copy(tool, first.name, copy_pictures=179, shorten=0.0)
    caplog.set_level("INFO", logger="core.cleanup_engine")

    result = make_engine(
        day_folder, tool, None, clock, runner=runner,
        index_check=ready_index_check,
    ).run()

    assert result.exit_code == EXIT_STOPPED
    assert len(runner.writes) == 1
    assert first.read_bytes() == b"clip bytes"
    assert second.read_bytes() == b"clip bytes"
    assert not (day_folder / "Alif_20260105_230000.mp4").exists()
    assert set(snapshot(day_folder)) - set(before) == {DAY_NOTE_NAME}
    assert _no_day_marks(day_folder) == []
    unfinished = result.summary.unfinished[0]
    assert "179" in unfinished
    assert "176" in unfinished
    assert "not explained" in unfinished
    assert "no targeted rewrite was possible" in unfinished
    assert "rewritten once" not in caplog.text
    assert "pictures in previously verified copies: 0" in unfinished
    assert "no earlier Fixed Copy passed" in unfinished


def test_a_missing_clock_measurement_blocks_as_unavailable_without_a_rewrite(
    tmp_path, clock, caplog
):
    from core import test_seam

    tool = FakeRecordingTool()
    day_folder, person, first, second = _two_clip_day(tmp_path, tool)
    before = snapshot(day_folder)
    controlled = _control_copy(tool, first.name, shorten=2 / 30)

    def runner(command):
        if "-show_entries" in command and "copy-" in os.path.basename(
            str(command[-1])
        ):
            return test_seam.LegacyCommandOutcome(1, "no timing")
        return controlled(command)

    runner.writes = controlled.writes
    caplog.set_level("INFO", logger="core.cleanup_engine")
    result = make_engine(
        day_folder, tool, None, clock, runner=runner,
        index_check=ready_index_check,
    ).run()

    assert result.exit_code == EXIT_STOPPED
    assert len(controlled.writes) == 1
    assert first.read_bytes() == b"clip bytes"
    assert second.read_bytes() == b"clip bytes"
    assert set(snapshot(day_folder)) - set(before) == {DAY_NOTE_NAME}
    assert _no_day_marks(day_folder) == []
    unfinished = result.summary.unfinished[0]
    assert "unavailable" in unfinished
    assert "Fixed Copy check" in unfinished
    assert "no sound rewrite was attempted" in unfinished
    assert "does not end with its pictures" not in unfinished
    assert "rewritten once" not in caplog.text
    assert "pictures in previously verified copies: 0" in unfinished


def test_a_failed_second_copy_labels_the_earlier_verified_copies(
    tmp_path, clock
):
    tool = FakeRecordingTool()
    day_folder, person, first, second = _two_clip_day(tmp_path, tool)
    before = snapshot(day_folder)
    runner = _control_copy(tool, second.name, shorten=2 / 30, every=True)

    result = make_engine(
        day_folder, tool, None, clock, runner=runner,
        index_check=ready_index_check,
    ).run()

    assert result.exit_code == EXIT_STOPPED
    assert len(runner.writes) == 2
    assert first.read_bytes() == b"clip bytes"
    assert second.read_bytes() == b"clip bytes"
    assert not (day_folder / "Alif_20260105_230000.mp4").exists()
    assert set(snapshot(day_folder)) - set(before) == {DAY_NOTE_NAME}
    assert _no_day_marks(day_folder) == []
    unfinished = result.summary.unfinished[0]
    # The first copy's 176 pictures were really verified; the failed second
    # Clip's own count is shown separately with its counting basis.
    assert "pictures in previously verified copies: 176" in unfinished
    assert "no earlier Fixed Copy passed" not in unfinished
    assert "the failed Clip's own picture count is 100 (basis converted" in unfinished


def test_an_unproved_count_basis_is_unavailable_and_writes_the_copy_once(
    tmp_path, clock, caplog
):
    from core import test_seam

    tool = FakeRecordingTool()
    day_folder, person, first, second = _two_clip_day(tmp_path, tool)
    before = snapshot(day_folder)
    real = tool.__call__
    copy_writes = []

    def conversion_unavailable(command):
        if "-progress" in command and "-vf" in command and "-i" in command:
            source = command[command.index("-i") + 1]
            if os.path.basename(source) == first.name:
                return test_seam.LegacyCommandOutcome(
                    1, "the conversion could not run\n"
                )
        outcome = real(command)
        if (
            outcome.return_code == 0
            and "-filter_complex" in command
            and "-i" in command
            and os.path.basename(command[command.index("-i") + 1]) == first.name
        ):
            copy_writes.append(list(command))
        return outcome

    caplog.set_level("INFO", logger="core.cleanup_engine")
    result = make_engine(
        day_folder, tool, None, clock, runner=conversion_unavailable,
        index_check=ready_index_check,
    ).run()

    assert result.exit_code == EXIT_STOPPED
    # An unavailable count reference is not retried unchanged: one copy write
    # only, matching the single-Clip route.
    assert len(copy_writes) == 1
    assert first.read_bytes() == b"clip bytes"
    assert second.read_bytes() == b"clip bytes"
    assert not (day_folder / "Alif_20260105_230000.mp4").exists()
    assert set(snapshot(day_folder)) - set(before) == {DAY_NOTE_NAME}
    assert _no_day_marks(day_folder) == []
    unfinished = result.summary.unfinished[0]
    assert "unavailable" in unfinished
    assert "Fixed Copy check" in unfinished
    assert "no conversion count reference" in unfinished
    assert "no sound rewrite or unchanged retry was attempted" in unfinished
    assert (
        "the failed Clip's own picture count is 176 "
        "(basis native; conversion count unavailable)" in unfinished
    )


def test_a_rewrite_keeps_the_trim_of_sound_past_the_verified_picture_end(
    tmp_path, clock
):
    tool = FakeRecordingTool()
    day_folder, person, first, second = _two_clip_day(tmp_path, tool)
    # The Original's sound runs past its pictures; the copy must still cut its
    # sound at the verified picture end, never stretch the day to the sound.
    tool.sound_ends[str(first)] = 6.0
    runner = _control_copy(tool, first.name, shorten=2 / 30)
    runner.joined = []

    result = make_engine(
        day_folder, tool, None, clock, runner=runner,
        index_check=ready_index_check,
    ).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert len(runner.writes) == 2
    rewrite = " ".join(runner.writes[1])
    expected = 176 / 30
    import re

    pad = re.search(r"apad=whole_dur=([0-9.]+)", rewrite)
    cut = re.search(r"atrim=end=([0-9.]+)", rewrite)
    assert pad is not None and cut is not None
    assert float(pad.group(1)) == pytest.approx(expected, abs=1e-5)
    assert float(cut.group(1)) == pytest.approx(expected, abs=1e-5)
    assert float(cut.group(1)) < 6.0
    final = day_folder / "Alif_20260105_230000.mp4"
    total = 176 + 100
    assert tool._lookup(tool.converted, str(final)) == total
    assert tool._lookup(tool.sound_ends, str(final)) == pytest.approx(
        total / 30 + cleanup_engine.SOUND_FRAME_SECONDS
    )


# ---------------------------------------------------------------------------
# Generated media through the real several-Clip entry
# ---------------------------------------------------------------------------

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")


def _run_tool(command):
    subprocess.run(
        command,
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _generate_clip(path, frames, color):
    picture_only = str(path) + ".picture.mp4"
    _run_tool([
        FFMPEG, "-v", "error", "-y",
        "-f", "lavfi",
        "-i", f"color=c={color}:s=160x120:r=30:d={frames / 30 + 1}",
        "-frames:v", str(frames), "-an",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        picture_only,
    ])
    _run_tool([
        FFMPEG, "-v", "error", "-y",
        "-i", picture_only,
        "-f", "lavfi", "-i",
        f"sine=frequency=440:sample_rate=48000:duration={frames / 30}",
        "-map", "0:v:0", "-map", "1:a:0",
        "-c:v", "copy", "-c:a", "aac",
        str(path),
    ])
    os.remove(picture_only)


def _frame_rgb(path, frame_index):
    completed = subprocess.run(
        [
            FFMPEG, "-v", "error", "-i", str(path),
            "-vf", f"select=eq(n\\,{frame_index}),scale=1:1",
            "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
        ],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return tuple(completed.stdout[:3])


def _presented_ends(path):
    completed = subprocess.run(
        [
            FFPROBE, "-v", "error",
            "-show_entries", "format=start_time:stream=codec_type,start_time,duration",
            "-of", "compact=p=0:nk=0", str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    ends = {}
    origin = 0.0
    for line in completed.stdout.splitlines():
        fields = dict(
            part.split("=", 1) for part in line.split("|") if "=" in part
        )
        if line.startswith("format"):
            origin = float(fields.get("start_time", 0.0) or 0.0)
            continue
        kind = fields.get("codec_type")
        if kind in ("video", "audio"):
            start = float(fields.get("start_time", 0.0))
            duration = float(fields.get("duration", 0.0))
            ends[kind] = start + duration - origin
    return ends


class _ShortFirstCopyMedia:
    """Build normal commands except the first copy's sound ends 2 frames short."""

    def __init__(self, shortfall):
        self.shortfall = shortfall
        self.copies = []

    def copy_command(self, source_path, output_path, creation_time, box, *, sound=None):
        self.copies.append((source_path, sound.picture_seconds if sound else None))
        if len(self.copies) == 1 and sound is not None:
            sound = clip_normalizer.SoundFacts(
                sound.picture_seconds - self.shortfall, sound.has_usable_sound
            )
        return clip_normalizer.build_copy_command(
            source_path,
            output_path,
            creation_time,
            box,
            tool_path="ffmpeg",
            sound=sound,
        )

    def group_join_command(
        self, list_path, output_path, creation_time, *, allowed_root=None, allowed_paths=None
    ):
        return clip_normalizer.build_group_join_command(
            list_path, output_path, creation_time, "ffmpeg"
        )


@pytest.mark.skipif(
    FFMPEG is None or FFPROBE is None,
    reason="ffmpeg and ffprobe are not on PATH",
)
def test_generated_six_six_point_seven_ms_shortfall_finishes_with_verified_ends(
    tmp_path,
):
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    person = day_folder / "Alif"
    person.mkdir()
    first = person / "Alif_260105_230000.mp4"
    second = person / "Alif_260105_230200.mp4"
    clip_normalizer.reset_encoder_cache()
    _generate_clip(first, 176, "red")
    _generate_clip(second, 100, "blue")
    media = _ShortFirstCopyMedia(2 / 30)

    from core import index_rebuild

    ready = lambda: index_rebuild.ToolCheck(
        ready=True,
        found=True,
        path=index_rebuild.default_tool_path(),
        sentence=index_rebuild.READY_SENTENCE,
    )
    bin_box = tmp_path / "recycle-bin"
    bin_box.mkdir()
    engine = cleanup_engine.DayCleanup(
        str(day_folder),
        index_check=ready,
        recycle=lambda path: shutil.move(
            str(path), str(bin_box / os.path.basename(str(path)))
        ),
        recycle_probe=lambda: None,
        growth_check_seconds=0.1,
        wait_poll_seconds=0.1,
        disk_warn_bytes=1024 ** 2,
        disk_stop_bytes=1024,
        media=media,
    )
    result = engine.run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    # The engine rebuilt the first copy's sound once, at the proved picture end.
    assert len(media.copies) == 3
    assert media.copies[0][0] == str(first)
    assert media.copies[1][0] == str(first)
    assert media.copies[1][1] == pytest.approx(176 / 30, abs=1e-4)
    final = day_folder / "Alif_20260105_230000.mp4"
    assert final.is_file()
    decoded = cleanup_engine.decoded_facts_from_outcome(
        cleanup_engine.run_bounded_cleanup_command(
            cleanup_engine.build_decoded_facts_command("ffmpeg", str(final))
        )
    )
    assert decoded.frame_count == 176 + 100
    # Clip order on the final output itself: red first, blue after the seam.
    red = _frame_rgb(final, 0)
    blue = _frame_rgb(final, 176)
    assert red[0] > red[2]
    assert blue[2] > blue[0]
    ends = _presented_ends(final)
    assert ends["video"] == pytest.approx(276 / 30, abs=0.05)
    assert -0.001 <= ends["audio"] - ends["video"] <= 0.06
    merged = [line for line in note_lines(day_folder) if line.startswith("MERGED")]
    assert any("sound rewritten once to the proved picture end" in line for line in merged)
