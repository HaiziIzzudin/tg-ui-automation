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

from sound_correction_helpers import run_tool as _run_tool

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


def test_copy_picture_count_inside_original_native_and_converted_range_passes():
    measurement = _retimed_copy(
        copy_pictures=7963,
        original_pictures=7959,
        original_native=7963,
        sound_seconds=7963 / 30,
    )
    verdict = cleanup_checks.check_fixed_copy(measurement)
    assert verdict.failed != "F2"
    assert verdict.failed != "F3"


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
            and "-y" in command
            and any("atrim=end=" in str(part) for part in command)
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
    "label,shorten,expected_microseconds",
    [
        ("45,333us", 45_333 / 1_000_000, "45333"),
        ("66,667us", 2 / 30, "66666"),
        ("100,000us", 3 / 30, "99999"),
    ],
)
def test_a_constituent_sound_shortfall_is_refused_by_exact_proof_without_rewrite_or_join(
    tmp_path, clock, caplog, label, shorten, expected_microseconds
):
    tool = FakeRecordingTool()
    day_folder, person, first, second = _two_clip_day(tmp_path, tool)
    before = snapshot(day_folder)
    runner = _control_copy(tool, first.name, shorten=shorten)
    caplog.set_level("INFO", logger="core.cleanup_engine")

    result = make_engine(
        day_folder, tool, None, clock, runner=runner,
        index_check=ready_index_check,
    ).run()

    assert result.exit_code == EXIT_STOPPED
    # No targeted rewrite, no unchanged retry, and no join of the remaining copy.
    assert len(runner.writes) == 1
    assert runner.joined == []
    assert first.read_bytes() == b"clip bytes"
    assert second.read_bytes() == b"clip bytes"
    assert not (day_folder / "Alif_20260105_230000.mp4").exists()
    assert set(snapshot(day_folder)) - set(before) == {DAY_NOTE_NAME}
    assert _no_day_marks(day_folder) == []
    unfinished = result.summary.unfinished[0]
    assert "Fixed Copy check" in unfinished
    assert "the proved sound-end mismatch was held without writing a replacement" in unfinished
    assert "no sound rewrite was attempted" in unfinished
    assert "join was not built" in unfinished
    assert "stage=Fixed Copy check" in unfinished
    assert "route=retimed" in unfinished
    assert "before picture end=" in unfinished
    assert "before sound end=" in unfinished
    assert "sound origin=0.000000 s" in unfinished
    assert "planned sample boundary=281600 at 48000/s" in unfinished
    assert "failed check=F4" in unfinished
    assert "already matches the baseline's effective sound plan" in unfinished
    assert f"({expected_microseconds} us" in unfinished or (
        "before its pictures do" in unfinished
    )
    # A constituent refusal is never reported as a joined D4 failure.
    assert "joined day check" not in unfinished
    assert "exact joined sound-end proof" not in unfinished
    assert "rewritten once" not in caplog.text


def _no_day_marks(day_folder):
    return [
        line for line in note_lines(day_folder)
        if line.startswith(("FIXED", "MERGED", "RECYCLED", "LOST", "EMPTY"))
    ]


def test_a_refused_constituent_is_not_rewritten_retried_or_joined(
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
    # One copy write only: no targeted rewrite and no identical retry.
    assert len(runner.writes) == 1
    assert runner.joined == []
    assert first.read_bytes() == b"clip bytes"
    assert second.read_bytes() == b"clip bytes"
    assert not (day_folder / "Alif_20260105_230000.mp4").exists()
    assert set(snapshot(day_folder)) - set(before) == {DAY_NOTE_NAME}
    assert _no_day_marks(day_folder) == []
    unfinished = result.summary.unfinished[0]
    assert "fixed copy's sound does not end with its pictures" in unfinished
    assert "the proved sound-end mismatch was held without writing a replacement" in unfinished
    assert "no sound rewrite was attempted" in unfinished
    assert "join was not built" in unfinished
    assert "66.7 ms before its pictures do" in unfinished
    assert "reason_kind=equivalent_plan" in unfinished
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
    assert "reason_kind=proof_unavailable" in unfinished
    assert "the exact presentation proof was unavailable" in unfinished
    assert "no sound rewrite was attempted" in unfinished
    assert "join was not built" in unfinished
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
    assert len(runner.writes) == 1
    assert runner.joined == []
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
    assert "the proved sound-end mismatch was held without writing a replacement" in unfinished
    assert "reason_kind=equivalent_plan" in unfinished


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


def test_the_copy_keeps_the_trim_of_sound_past_the_verified_picture_end(
    tmp_path, clock
):
    tool = FakeRecordingTool()
    day_folder, person, first, second = _two_clip_day(tmp_path, tool)
    # The Original's sound runs past its pictures; the copy must still cut its
    # sound at the verified picture end, never stretch the day to the sound.
    tool.sound_ends[str(first)] = 6.0
    runner = _control_copy(tool, first.name)
    runner.joined = []

    result = make_engine(
        day_folder, tool, None, clock, runner=runner,
        index_check=ready_index_check,
    ).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert len(runner.writes) == 1
    command = " ".join(runner.writes[0])
    expected = 176 / 30
    import re

    pad = re.search(r"apad=whole_dur=([0-9.]+)", command)
    cut = re.search(r"atrim=end=([0-9.]+)", command)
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


def _proof_only_constituent_runner(tool, controlled, first):
    """Wrap the controlled copy runner with one proof-only constituent copy.

    The ordinary presentation offsets make the first copy's sound look 35 ms
    early (outside the 33.334 ms re-timed F4 band), while the exact packet
    presentation clips the priming and header rounding to the same endpoints on
    the same bytes.
    """
    def runner(command):
        outcome = controlled(command)
        if (
            outcome.return_code == 0
            and "-filter_complex" in command
            and "-i" in command
            and "-y" in command
            and any("atrim=end=" in str(part) for part in command)
            and os.path.basename(command[command.index("-i") + 1]) == first.name
        ):
            output = command[-1]
            seconds = tool._lookup(tool.media, output)[1]
            tool.source_timings[str(output)] = {
                "start_time": 0,
                "duration": seconds,
                "video_time_base": (1, 1_000_000),
                "video_start_time": 0.015,
                "video_duration": seconds - 0.015,
                "audio": (-0.02, seconds + 0.02),
            }
            tool.sound_ends[output] = seconds
        return outcome

    runner.writes = controlled.writes
    runner.joined = controlled.joined
    return runner


@pytest.mark.parametrize("grouping", ["one-group", "multiple-groups"])
def test_proof_only_constituent_pass_triggers_exact_joined_proof_and_final_name(
    tmp_path, clock, caplog, monkeypatch, grouping
):
    if grouping == "multiple-groups":
        monkeypatch.setattr(cleanup_engine, "MERGE_GROUP_MAX_CLIPS", 1)
    tool = FakeRecordingTool()
    day_folder, person, first, second = _two_clip_day(tmp_path, tool)
    controlled = _control_copy(tool, first.name)
    runner = _proof_only_constituent_runner(tool, controlled, first)
    caplog.set_level("INFO", logger="core.cleanup_engine")

    result = make_engine(
        day_folder, tool, None, clock, runner=runner,
        index_check=ready_index_check,
    ).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    final = day_folder / "Alif_20260105_230000.mp4"
    assert final.is_file()
    # Two copy writes only: the proof-only pass kept the same bytes and no
    # rewrite, retry or join repair ran.
    assert len(controlled.writes) == 1
    assert len(
        [
            command
            for command in tool.commands
            if "-filter_complex" in command and "-i" in command
        ]
    ) == 2
    packet_targets = [
        str(command[-1])
        for command in tool.commands
        if "-show_entries" in command
        and "packet=" in command[command.index("-show_entries") + 1]
    ]
    assert any("copy-01" in os.path.basename(target) for target in packet_targets)
    joined_targets = [
        target
        for target in packet_targets
        if "Alif_20260105_230000.mp4" in os.path.basename(target)
        and "copy-" not in os.path.basename(target)
        and "group-" not in os.path.basename(target)
    ]
    assert any(
        os.path.basename(target).startswith(TEMP_PREFIX)
        for target in joined_targets
    )
    assert str(final) in joined_targets
    merged = [
        line for line in note_lines(day_folder) if line.startswith("MERGED")
    ]
    assert len(merged) == 1
    assert (
        "sound end proved on the exact presentation timeline without a rewrite "
        "for 1 Fixed Copy(s)" in merged[0]
    )
    assert not first.exists()
    assert not second.exists()
    assert "exact retimed sound-end proof passed in band" in caplog.text
    assert "exact joined sound-end proof" in caplog.text
    assert "exact joined D4" in caplog.text


def test_ordinary_joined_pass_without_escalation_runs_no_exact_packet_scan(
    tmp_path, clock
):
    tool = FakeRecordingTool()
    day_folder, person, first, second = _two_clip_day(tmp_path, tool)

    result = make_engine(
        day_folder, tool, None, clock,
        index_check=ready_index_check,
    ).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    final_name = "Alif_20260105_230000.mp4"
    output_probes = [
        command
        for command in tool.commands
        if "-show_entries" in command
        and "packet=" in command[command.index("-show_entries") + 1]
        and (
            TEMP_PREFIX in str(command[-1])
            or os.path.basename(str(command[-1])) == final_name
        )
    ]
    assert output_probes == []
    merged = [
        line for line in note_lines(day_folder) if line.startswith("MERGED")
    ]
    assert len(merged) == 1
    assert "exact" not in merged[0]


def test_d3_and_d4_refusal_exact_d4_clears_but_d3_stays_with_one_join_build(
    tmp_path, clock, caplog
):
    tool = FakeRecordingTool()
    day_folder, person, first, second = _two_clip_day(tmp_path, tool)
    before = snapshot(day_folder)
    real = tool.__call__
    copy_writes = []
    joins = []

    def runner(command):
        outcome = real(command)
        if (
            outcome.return_code == 0
            and "-filter_complex" in command
            and "-i" in command
        ):
            copy_writes.append(list(command))
        if (
            outcome.return_code == 0
            and "-f" in command
            and command[command.index("-f") + 1] == "concat"
        ):
            joins.append(list(command))
            output = command[-1]
            seconds = tool._lookup(tool.media, output)[1]
            # Ordinary D3 and D4 see 50 ms early sound; exact presentation
            # places the sound from 0.05 s to the picture end at the same
            # movie end, so exact D4 passes while D3 keeps its raw length.
            tool.sound_ends[output] = seconds - 0.05
            tool.source_timings[str(output)] = {
                "start_time": 0,
                "duration": seconds,
                "video_start_time": 0,
                "video_duration": seconds,
                "audio": (0.05, seconds - 0.05),
            }
        return outcome

    caplog.set_level("INFO", logger="core.cleanup_engine")
    result = make_engine(
        day_folder, tool, None, clock, runner=runner,
        index_check=ready_index_check,
    ).run()

    assert result.exit_code == EXIT_STOPPED
    # One copy write per Clip, one join build, and no second identical join.
    assert len(copy_writes) == 2
    assert len(joins) == 1
    assert first.read_bytes() == b"clip bytes"
    assert second.read_bytes() == b"clip bytes"
    assert not (day_folder / "Alif_20260105_230000.mp4").exists()
    assert set(snapshot(day_folder)) - set(before) == {DAY_NOTE_NAME}
    assert _no_day_marks(day_folder) == []
    unfinished = result.summary.unfinished[0]
    assert "the day file came out the wrong length" in unfinished
    assert "exact joined sound-end proof passed in band" in unfinished
    assert "still failed D3" in unfinished
    assert "no join repair was attempted" in unfinished
    assert "joined day check" in unfinished
    assert "D3" in unfinished
    assert "not rebuilt" in caplog.text or "not rebuilt" in unfinished


def test_final_name_joined_exact_failure_holds_and_rolls_back_only_own_output(
    tmp_path, clock, caplog
):
    from core import test_seam

    tool = FakeRecordingTool()
    day_folder, person, first, second = _two_clip_day(tmp_path, tool)
    bin_box = tmp_path / "recycle-bin"
    bin_box.mkdir()
    final = day_folder / "Alif_20260105_230000.mp4"
    controlled = _control_copy(tool, first.name)
    proof_runner = _proof_only_constituent_runner(tool, controlled, first)

    def runner(command):
        if (
            "-show_entries" in command
            and "packet=" in command[command.index("-show_entries") + 1]
            and str(command[-1]) == str(final)
        ):
            return test_seam.LegacyCommandOutcome(1, "packet read failed")
        return proof_runner(command)

    runner.writes = controlled.writes
    runner.joined = controlled.joined
    caplog.set_level("INFO", logger="core.cleanup_engine")
    result = make_engine(
        day_folder, tool, bin_box, clock, runner=runner,
        index_check=ready_index_check,
    ).run()

    assert result.exit_code == EXIT_STOPPED
    assert not final.exists()
    assert first.read_bytes() == b"clip bytes"
    assert second.read_bytes() == b"clip bytes"
    assert list(bin_box.iterdir()) == []
    assert _no_day_marks(day_folder) == []
    assert len(controlled.writes) == 1
    assert len(
        [
            command
            for command in tool.commands
            if "-filter_complex" in command and "-i" in command
        ]
    ) == 2
    # The proved final-name exact failure rolled the published file back to an
    # owned temporary name inside the person's folder, not out of existence.
    assert list(person.glob(TEMP_PREFIX + "*" + final.name))
    assert "final-name join proof failed" in caplog.text
    assert "exact joined sound-end proof was unavailable" in caplog.text
    assert "no join repair was attempted" in caplog.text


def test_joined_exact_unavailable_after_constituent_escalation_holds_without_second_join(
    tmp_path, clock, caplog
):
    from core import test_seam

    tool = FakeRecordingTool()
    day_folder, person, first, second = _two_clip_day(tmp_path, tool)
    controlled = _control_copy(tool, first.name)
    proof_runner = _proof_only_constituent_runner(tool, controlled, first)
    staged_joins = []

    def runner(command):
        if (
            staged_joins
            and "-show_entries" in command
            and "packet=" in command[command.index("-show_entries") + 1]
            and str(command[-1]) in staged_joins
        ):
            return test_seam.LegacyCommandOutcome(1, "packet read failed")
        outcome = proof_runner(command)
        if (
            outcome.return_code == 0
            and "-f" in command
            and command[command.index("-f") + 1] == "concat"
        ):
            staged_joins.append(str(command[-1]))
        return outcome

    runner.writes = controlled.writes
    runner.joined = controlled.joined
    caplog.set_level("INFO", logger="core.cleanup_engine")
    result = make_engine(
        day_folder, tool, None, clock, runner=runner,
        index_check=ready_index_check,
    ).run()

    assert result.exit_code == EXIT_STOPPED
    assert len(controlled.writes) == 1
    assert len(controlled.joined) == 1
    assert first.read_bytes() == b"clip bytes"
    assert second.read_bytes() == b"clip bytes"
    assert not (day_folder / "Alif_20260105_230000.mp4").exists()
    assert _no_day_marks(day_folder) == []
    unfinished = result.summary.unfinished[0]
    assert "joined day check" in unfinished
    assert "exact joined sound-end proof was unavailable" in unfinished
    assert "join was not rebuilt" in unfinished
    assert "no join repair was attempted" in unfinished


def test_unrecorded_merged_adoption_requires_fresh_exact_joined_d4(
    tmp_path, clock
):
    from core import test_seam

    tool = FakeRecordingTool()
    day_folder, person, first, second = _two_clip_day(tmp_path, tool)
    stray = day_folder / "Alif_20260105_230000.mp4"
    stray.write_bytes(b"day file bytes")
    tool.media[str(stray)] = (276, 9.2)
    tool.converted[str(stray)] = 276

    result = make_engine(
        day_folder, tool, None, clock,
        index_check=ready_index_check,
    ).run()
    assert result.exit_code == EXIT_COMPLETE, result.reason
    probes = [
        command
        for command in tool.commands
        if "-show_entries" in command
        and "packet=" in command[command.index("-show_entries") + 1]
        and str(command[-1]) == str(stray)
    ]
    assert probes

    # Fresh run with the exact read unavailable: the ordinary pass is not
    # enough to adopt an unrecorded output.
    second_root = tmp_path / "second"
    second_root.mkdir()
    day_folder2, person2, first2, second2 = _two_clip_day(
        second_root, tool
    )
    stray2 = day_folder2 / "Alif_20260105_230000.mp4"
    stray2.write_bytes(b"day file bytes")
    tool.media[str(stray2)] = (276, 9.2)
    tool.converted[str(stray2)] = 276

    def fail_packets(command):
        if (
            "-show_entries" in command
            and "packet=" in command[command.index("-show_entries") + 1]
            and str(command[-1]) == str(stray2)
        ):
            return test_seam.LegacyCommandOutcome(1, "packet read failed")
        return tool(command)

    second_result = make_engine(
        day_folder2, tool, None, clock, runner=fail_packets,
        index_check=ready_index_check,
    ).run()
    assert second_result.exit_code == EXIT_STOPPED
    assert stray2.read_bytes() == b"day file bytes"
    assert first2.read_bytes() == b"clip bytes"
    assert second2.read_bytes() == b"clip bytes"
    assert _no_day_marks(day_folder2) == []


# ---------------------------------------------------------------------------
# Generated media through the real several-Clip entry
# ---------------------------------------------------------------------------

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")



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
        grouped = os.path.basename(output_path).startswith(
            cleanup_engine.TEMP_PREFIX + "group-"
        ) or any(
            os.path.basename(path).startswith(cleanup_engine.TEMP_PREFIX + "group-")
            for path in (allowed_paths or ())
        )
        return clip_normalizer.build_group_join_command(
            list_path, output_path, creation_time, "ffmpeg", copyts=grouped
        )


@pytest.mark.skipif(
    FFMPEG is None or FFPROBE is None,
    reason="ffmpeg and ffprobe are not on PATH",
)
def test_generated_two_clip_constituent_sound_corrects_then_joins_with_exact_final_proof(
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
    real_runner = cleanup_engine.run_bounded_cleanup_command
    commands = {"correction": 0, "copy": 0, "join": 0}
    final_paths = []

    def runner(command):
        outcome = real_runner(command)
        parts = list(command)
        if cleanup_engine.outcome_return_code(outcome) == 0:
            if any("apad=whole_len=" in str(part) for part in parts):
                commands["correction"] += 1
            elif (
                "-filter_complex" in parts
                and "-y" in parts
                and any("atrim=end=" in str(part) for part in parts)
            ):
                commands["copy"] += 1
            elif "-f" in parts and parts[parts.index("-f") + 1] == "concat":
                commands["join"] += 1
                final_paths.append(parts[-1])
        return outcome

    engine = cleanup_engine.DayCleanup(
        str(day_folder),
        index_check=ready,
        recycle=lambda path: shutil.move(
            str(path), str(bin_box / os.path.basename(str(path)))
        ),
        recycle_probe=lambda: None,
        free_space_bytes=lambda folder: 10 ** 12,
        growth_check_seconds=0.1,
        wait_poll_seconds=0.1,
        disk_warn_bytes=1024 ** 2,
        disk_stop_bytes=1024,
        media=media,
        runner=runner,
    )
    result = engine.run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    final = day_folder / "Alif_20260105_230000.mp4"
    assert final.is_file()
    assert commands["copy"] == 2
    assert commands["correction"] == 1
    assert commands["join"] == 1
    assert not first.exists() and not second.exists()
    assert (bin_box / first.name).is_file()
    assert (bin_box / second.name).is_file()
    merged = [
        line for line in note_lines(day_folder) if line.startswith("MERGED")
    ]
    assert len(merged) == 1
    assert "sound rewritten once" in merged[0]
    assert "sample boundary 281600" in merged[0]
    assert "at the Fixed Copy check" in merged[0]
    assert "sound end proved on the exact presentation timeline without a rewrite" not in merged[0]
    log_text = "\n".join(result.messages)
    assert "written_and_proved" in log_text
    assert "exact joined D4" in log_text
    # The final file really has both Clip pictures in order and its exact
    # joined presentation endpoint is in the joined band at the final name.
    total_frames = 276
    first_pixel = _frame_rgb(final, 0)
    last_pixel = _frame_rgb(final, total_frames - 1)
    assert first_pixel[0] > first_pixel[2]
    assert last_pixel[2] > last_pixel[0]
    ends = _presented_ends(final)
    exact = cleanup_checks.read_exact_endpoints(FFMPEG, str(final), context=cleanup_checks.ExactProofContext(route=cleanup_checks.EXACT_ROUTE_JOINED, decoded_picture_count=total_frames, decoded_picture_seconds=total_frames / 30, decoded_sound_seconds=ends["audio"], accepted_picture_count=total_frames))
    assert exact.available, exact.problem
    ok, reason, _note = cleanup_checks.judge_exact_sound_end(
        exact, early_microseconds=33334
    )
    assert ok, reason
