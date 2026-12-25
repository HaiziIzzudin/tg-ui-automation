"""Ticket 04: one private owner for a complete scratch repair attempt.

The direct cases cross the private owner with injected facts to pin closed
route rules, exact reread without a write, the bounded unchanged retry, one
targeted rewrite, refused/unavailable outcomes and a write fault. The route
cases go through the real cleanup coordinator for the Windows single-file day
and the supported Android Built Picture route, with the existing fake tool and
temporary folders only.
"""
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

from core import cleanup_checks
from core import cleanup_engine
from core import termux_day
from core import termux_storage
from core import test_seam
from core.cleanup_engine import (
    DAY_NOTE_NAME,
    EXIT_COMPLETE,
    EXIT_STOPPED,
    TEMP_PREFIX,
    ExactReview,
    Failure,
    ProofProblem,
)
from core.cleanup_engine import (
    _SCRATCH_ROUTE_BUILT_PICTURE_ANDROID,
    _SCRATCH_ROUTE_CONSTITUENT_ANDROID,
    _SCRATCH_ROUTE_CONSTITUENT_WINDOWS,
    _SCRATCH_ROUTE_SINGLE_FILE_ANDROID,
    _SCRATCH_ROUTE_SINGLE_FILE_WINDOWS,
    _ScratchRepairAttempt,
    _scratch_route_rules,
)

from test_cleanup_engine import (
    DAY_FOLDER_NAME,
    FakeClock,
    FakeRecordingTool,
    make_engine,
    note_lines,
    snapshot,
    write_clip,
)
from test_picture_rescue import write_voice_clip


def _f4_problem(*, unavailable=False, sentence="the copy failed its Fixed Copy check"):
    source = SimpleNamespace(
        exact=None,
        clock_problem="",
        sound=cleanup_checks.SOUND_KEPT,
        retimed=False,
        picture_end_on_clock=10.0,
    )
    measurement = SimpleNamespace(copy=source, original=SimpleNamespace())
    verdict = cleanup_checks.CheckResult(
        passed=False,
        failures=(cleanup_checks.ROW_F4,),
        reason="its sound ends 33.3 ms before its pictures do",
        measurement=measurement,
    )
    return ProofProblem(
        sentence=sentence,
        stage=cleanup_engine.STAGE_FIXED_COPY,
        verdict=verdict,
        measurement=measurement,
        unavailable=unavailable,
        detail="detail for the check",
    )


def _count_problem(row="F2"):
    verdict = cleanup_checks.CheckResult(
        passed=False,
        failures=(row,),
        reason="its picture count does not match",
    )
    return ProofProblem(
        sentence="the copy failed its picture-count check",
        stage=cleanup_engine.STAGE_FIXED_COPY,
        verdict=verdict,
        measurement=None,
        detail="detail for the count refusal",
    )


def _exact_review(*, problem=None, artifact_measurement=None, passed=False):
    return ExactReview(
        stage=cleanup_engine.STAGE_SINGLE_FILE,
        route="native",
        original_refusal="the single-file day check refused it",
        passed=passed,
        deciding=(
            "the exact proof passed every required check on the same bytes"
            if passed
            else "the exact proof refused it"
        ),
        exact=SimpleNamespace(available=True),
        problem=problem,
        deciding_row="" if problem is None else "F4",
        artifact_measurement=artifact_measurement,
    )


def _route_with_android_policy(day_folder, tool, bin_folder, clock, **kwargs):
    engine = make_engine(day_folder, tool, bin_folder, clock, **kwargs)
    engine._file_ops = termux_day.TermuxFileOps(termux_storage.LocalStorageOS())
    return engine


# ---------------------------------------------------------------------------
# Closed route rules and the private owner's attempt contract
# ---------------------------------------------------------------------------


def test_closed_route_rules_own_rewrite_rows_and_retry_policy():
    single = _scratch_route_rules(_SCRATCH_ROUTE_SINGLE_FILE_WINDOWS)
    assert single.rewrite_rows == (cleanup_checks.ROW_F4, cleanup_checks.ROW_D4)
    assert single.allow_unchanged_retry is True
    assert single.exact_reread is True and single.sample_correction is True

    constituent_android = _scratch_route_rules(
        _SCRATCH_ROUTE_CONSTITUENT_ANDROID
    )
    assert constituent_android.rewrite_rows == (cleanup_checks.ROW_F4,)
    assert constituent_android.allow_unchanged_retry is True
    assert constituent_android.exact_reread is False
    assert constituent_android.sample_correction is False

    android = _scratch_route_rules(_SCRATCH_ROUTE_SINGLE_FILE_ANDROID)
    assert android.rewrite_rows == (cleanup_checks.ROW_F4, cleanup_checks.ROW_D4)
    assert android.exact_reread is False and android.sample_correction is False

    constituent = _scratch_route_rules(_SCRATCH_ROUTE_CONSTITUENT_WINDOWS)
    assert constituent.rewrite_rows == (cleanup_checks.ROW_F4,)
    assert constituent.exact_reread is True and constituent.sample_correction is True

    built = _scratch_route_rules(_SCRATCH_ROUTE_BUILT_PICTURE_ANDROID)
    assert built.rewrite_rows == (cleanup_checks.ROW_U4,)
    assert built.allow_unchanged_retry is False
    assert built.exact_reread is False and built.sample_correction is False

    with pytest.raises(ValueError):
        _scratch_route_rules("unknown-route")


def test_owner_refuses_unknown_routes_and_route_mismatched_operations(tmp_path):
    artifact = str(tmp_path / "scratch.mp4")
    base = dict(
        person_name="PersonA",
        artifact=artifact,
        build_command=lambda target: ["ffmpeg", "out"],
        write=lambda command: None,
        inspect=lambda: (None, None),
        discard_failed=lambda: None,
    )
    with pytest.raises(ValueError):
        _ScratchRepairAttempt(route="unknown-route", **base)
    # Android and Built Picture routes never accept Windows exact/correction hooks.
    with pytest.raises(ValueError):
        _ScratchRepairAttempt(
            route=_SCRATCH_ROUTE_SINGLE_FILE_ANDROID,
            exact_inspect=lambda: None,
            **base,
        )
    with pytest.raises(ValueError):
        _ScratchRepairAttempt(
            route=_SCRATCH_ROUTE_BUILT_PICTURE_ANDROID,
            correct=lambda review, checked: None,
            **base,
        )
    # Windows routes require both the exact reread and correction operations.
    with pytest.raises(ValueError):
        _ScratchRepairAttempt(
            route=_SCRATCH_ROUTE_SINGLE_FILE_WINDOWS,
            **base,
        )


def test_exact_reread_pass_keeps_the_same_bytes_without_a_rewrite_or_retry(
    tmp_path,
):
    artifact = tmp_path / "scratch.mp4"
    artifact.write_bytes(b"baseline bytes")
    build_targets = []
    writes = []
    discards = []
    exact_measurement = object()

    def build(target):
        build_targets.append(target)
        return ["ffmpeg", "baseline"]

    def write(command):
        writes.append(tuple(command))
        return None

    def inspect():
        return _f4_problem(), "baseline measurement"

    def exact_inspect():
        return _exact_review(artifact_measurement=exact_measurement, passed=True)

    outcome = _ScratchRepairAttempt(
        person_name="PersonA",
        route=_SCRATCH_ROUTE_SINGLE_FILE_WINDOWS,
        artifact=str(artifact),
        build_command=build,
        write=write,
        inspect=inspect,
        discard_failed=lambda: discards.append(True),
        exact_inspect=exact_inspect,
        correct=lambda review, checked: pytest.fail("no correction may be planned"),
    ).run()

    assert outcome.stop == "exact_passed"
    assert outcome.exact_review.passed is True
    assert outcome.artifact_path == str(artifact)
    assert outcome.measured is exact_measurement
    assert build_targets == [None]
    assert len(writes) == 1
    assert discards == []
    assert artifact.read_bytes() == b"baseline bytes"


def test_owner_exact_failure_stops_without_retry_or_correction_write(tmp_path):
    artifact = str(tmp_path / "scratch.mp4")
    writes = []
    discards = []
    corrections = []
    review = _exact_review(problem=_f4_problem(), passed=False)

    outcome = _ScratchRepairAttempt(
        person_name="PersonA",
        route=_SCRATCH_ROUTE_SINGLE_FILE_WINDOWS,
        artifact=artifact,
        build_command=lambda target: ["ffmpeg", "out"],
        write=lambda command: writes.append(tuple(command)) or None,
        inspect=lambda: (_f4_problem(), "baseline"),
        discard_failed=lambda: discards.append(True),
        on_retry=lambda sentence: pytest.fail("exact failure must not retry"),
        exact_inspect=lambda: review,
        correct=lambda review_arg, checked: corrections.append(True) or None,
    ).run()

    assert outcome.stop == "exact_failed"
    assert outcome.exact_review is review
    assert outcome.checked is not None
    assert len(writes) == 1
    assert len(corrections) == 1
    assert discards == [True]


def test_unchanged_retry_happens_once_then_passes_or_stops_on_second_failure(
    tmp_path,
):
    artifact = str(tmp_path / "copy.mp4")
    builds = []
    writes = []
    retries = []
    discards = []
    inspected = []

    def run_sequence(answers):
        def inspect():
            answer = answers.pop(0)
            inspected.append(answer)
            return answer

        return _ScratchRepairAttempt(
            person_name="PersonA",
            route=_SCRATCH_ROUTE_SINGLE_FILE_ANDROID,
            artifact=artifact,
            build_command=lambda target: builds.append(target) or ["ffmpeg", "out"],
            write=lambda command: writes.append(tuple(command)) or None,
            inspect=inspect,
            discard_failed=lambda: discards.append(True),
            on_retry=lambda sentence: retries.append(sentence),
        ).run()

    passed = run_sequence([(_count_problem(), None), (None, "measured")])
    assert passed.stop == "passed"
    assert passed.used_unchanged_retry is True
    assert passed.artifact_path == artifact
    assert passed.measured == "measured"
    assert builds == [None, None]
    assert len(writes) == 2
    assert len(retries) == 1
    assert len(discards) == 1

    builds.clear()
    writes.clear()
    retries.clear()
    discards.clear()
    second = run_sequence([(_count_problem(), None), (_count_problem(), None)])
    assert second.stop == "second_failure"
    assert second.used_unchanged_retry is True
    assert len(writes) == 2
    assert len(retries) == 1
    assert len(discards) == 2


def test_unavailable_measurement_and_machine_fault_stop_without_a_retry(tmp_path):
    artifact = str(tmp_path / "scratch.mp4")
    writes = []
    discards = []

    unavailable = ProofProblem(
        sentence="the check could not measure the copy",
        stage=cleanup_engine.STAGE_FIXED_COPY,
        verdict=None,
        measurement=None,
        unavailable=True,
        detail="measurement unavailable",
    )
    outcome = _ScratchRepairAttempt(
        person_name="PersonA",
        route=_SCRATCH_ROUTE_SINGLE_FILE_ANDROID,
        artifact=artifact,
        build_command=lambda target: ["ffmpeg", "out"],
        write=lambda command: writes.append(tuple(command)) or None,
        inspect=lambda: (unavailable, None),
        discard_failed=lambda: discards.append(True),
        on_retry=lambda sentence: pytest.fail("unavailable proof must not retry"),
    ).run()
    assert outcome.stop == "unavailable"
    assert outcome.checked is unavailable
    assert len(writes) == 1
    assert discards == [True]

    writes.clear()
    fault = Failure(plain="the recording tool could not be started", detail="status 1")
    failed = _ScratchRepairAttempt(
        person_name="PersonA",
        route=_SCRATCH_ROUTE_SINGLE_FILE_ANDROID,
        artifact=artifact,
        build_command=lambda target: ["ffmpeg", "out"],
        write=lambda command: writes.append(tuple(command)) or fault,
        inspect=lambda: pytest.fail("a failed write must not be inspected"),
        discard_failed=lambda: discards.append(True),
        on_retry=lambda sentence: pytest.fail("a write fault must not retry"),
    ).run()
    assert failed.stop == "write_failed"
    assert failed.write_problem is fault
    assert len(writes) == 1


def test_android_route_rewrites_once_then_accepts_or_refuses_the_replacement(
    tmp_path,
):
    artifact = tmp_path / "scratch.mp4"
    artifact.write_bytes(b"baseline bytes")
    builds = []
    writes = []
    discards = []
    inspected = []
    payload = object()

    def write(command):
        writes.append(tuple(command))
        artifact.write_bytes(b"replacement bytes")
        return None

    def inspect_then_pass():
        inspected.append(True)
        if len(inspected) == 1:
            return _f4_problem(), "baseline"
        return None, payload

    open_outcome = _ScratchRepairAttempt(
        person_name="PersonA",
        route=_SCRATCH_ROUTE_SINGLE_FILE_ANDROID,
        artifact=str(artifact),
        build_command=lambda target: builds.append(target) or ["ffmpeg", str(target)],
        write=write,
        inspect=inspect_then_pass,
        discard_failed=lambda: discards.append(True),
    ).run()

    assert open_outcome.stop == "rewritten"
    assert open_outcome.measured is payload
    assert open_outcome.artifact_path == str(artifact)
    assert builds == [None, 10.0]
    assert len(writes) == 2
    assert len(discards) == 1
    assert artifact.read_bytes() == b"replacement bytes"

    builds.clear()
    writes.clear()
    discards.clear()
    inspected.clear()

    def inspect_then_refuse():
        inspected.append(True)
        if len(inspected) == 1:
            return _f4_problem(), "baseline"
        return _f4_problem(), None

    refused = _ScratchRepairAttempt(
        person_name="PersonA",
        route=_SCRATCH_ROUTE_SINGLE_FILE_ANDROID,
        artifact=str(artifact),
        build_command=lambda target: builds.append(target) or ["ffmpeg", str(target)],
        write=write,
        inspect=inspect_then_refuse,
        discard_failed=lambda: discards.append(True),
    ).run()

    assert refused.stop == "rewrite_failed"
    assert refused.write_failed is False
    assert refused.rewrite_problem is not None
    assert "after one targeted rewrite" in refused.rewrite_problem.plain
    assert builds == [None, 10.0]
    assert len(writes) == 2
    assert len(discards) == 3


# ---------------------------------------------------------------------------
# Real coordinator routes
# ---------------------------------------------------------------------------


def test_android_built_picture_rewrites_once_and_finishes_without_scratch(
    tmp_path,
):
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    person = day_folder / "PersonA"
    person.mkdir()
    bin_folder = tmp_path / "recycle-bin"
    bin_folder.mkdir()
    tool = FakeRecordingTool()
    write_voice_clip(person, "PersonA_260105_231500.mp4", tool, seconds=5.01)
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
            if len(builds) == 1:
                tool.sound_ends[output] = tool.sound_ends[output] - 0.05
        return outcome

    engine = _route_with_android_policy(
        day_folder, tool, bin_folder, FakeClock(), runner=runner
    )
    result = engine.run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert len(builds) == 2
    assert (day_folder / "PersonA_20260105_231500.mp4").is_file()
    assert not any(TEMP_PREFIX in path for path in snapshot(day_folder))
    assert any("sound was rewritten once" in message for message in result.messages)
    kinds = [line.split()[0] for line in note_lines(day_folder)]
    assert kinds.count("FIXED") == 1
    assert kinds.count("RECYCLED") == 1
    assert "BLACK" in kinds
    assert "COMPLETE" in kinds


def test_failed_android_built_picture_keeps_originals_while_another_person_finishes(
    tmp_path,
):
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    bin_folder = tmp_path / "recycle-bin"
    bin_folder.mkdir()
    tool = FakeRecordingTool()
    PersonA = day_folder / "PersonA"
    PersonA.mkdir()
    voice = write_voice_clip(PersonA, "PersonA_260105_231500.mp4", tool, seconds=5.01)
    bilal = day_folder / "Bilal"
    bilal.mkdir()
    write_clip(
        bilal, "Bilal_260105_231500.mp4", tool, frames=300, seconds=10.0
    )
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
            tool.sound_ends[output] = tool.sound_ends[output] - 0.05
        return outcome

    engine = _route_with_android_policy(
        day_folder, tool, bin_folder, FakeClock(), runner=runner
    )
    result = engine.run()

    assert result.exit_code == EXIT_STOPPED
    # The Built Picture attempt stops after its one rewrite, leaving the
    # Original and its folder untouched for a later run.
    assert len(builds) == 2
    assert voice.is_file() and voice.read_bytes() == b"clip bytes"
    assert PersonA.is_dir()
    assert not (day_folder / "PersonA_20260105_231500.mp4").exists()
    # The independent person still finishes and only that person is recycled.
    assert (day_folder / "Bilal_20260105_231500.mp4").is_file()
    assert sorted(path.name for path in bin_folder.rglob("*.mp4")) == [
        "Bilal_260105_231500.mp4"
    ]
    assert len(result.summary.unfinished) == 1
    assert result.summary.unfinished[0].startswith("PersonA:")
    forbidden = [
        line
        for line in note_lines(day_folder)
        if line.startswith(("FIXED", "MERGED", "RECYCLED"))
        and "PersonA/" in line
    ]
    assert forbidden == []
    assert not any(TEMP_PREFIX in path for path in snapshot(day_folder))


def test_failed_windows_single_file_attempt_keeps_originals_and_other_person_finishes(
    tmp_path,
):
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    bin_folder = tmp_path / "recycle-bin"
    bin_folder.mkdir()
    tool = FakeRecordingTool()
    PersonA = day_folder / "PersonA"
    PersonA.mkdir()
    PersonA_clip = write_clip(
        PersonA, "PersonA_260105_231500.mp4", tool, frames=300, seconds=10.0
    )
    bilal = day_folder / "Bilal"
    bilal.mkdir()
    write_clip(
        bilal, "Bilal_260105_231500.mp4", tool, frames=300, seconds=10.0
    )
    real = tool.__call__

    def runner(command):
        text = [str(part) for part in command]
        if "-y" in text and text[-1].endswith(".mp4"):
            output_dir = os.path.basename(os.path.dirname(text[-1]))
            if output_dir == "PersonA":
                return test_seam.LegacyCommandOutcome(1, "the encoder failed")
        return real(command)

    result = make_engine(
        day_folder, tool, bin_folder, FakeClock(), runner=runner
    ).run()

    assert result.exit_code == EXIT_STOPPED
    assert PersonA_clip.is_file() and PersonA_clip.read_bytes() == b"clip bytes"
    assert not (day_folder / "PersonA_20260105_231500.mp4").exists()
    assert (day_folder / "Bilal_20260105_231500.mp4").is_file()
    assert sorted(path.name for path in bin_folder.rglob("*.mp4")) == [
        "Bilal_260105_231500.mp4"
    ]
    assert len(result.summary.unfinished) == 1
    assert result.summary.unfinished[0].startswith("PersonA:")
    assert not any(TEMP_PREFIX in path for path in snapshot(day_folder))
    note = (day_folder / DAY_NOTE_NAME).read_text(encoding="utf-8")
    assert "PersonA_20260105_231500.mp4" not in note
    assert "Bilal_20260105_231500.mp4" in note
