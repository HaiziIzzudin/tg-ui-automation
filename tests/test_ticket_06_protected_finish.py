"""Ticket 19-06: managed-root enrollment and guarded Windows finishes."""

import os
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

from core import recording_exclusion
from core.cleanup_engine import (
    DAY_NOTE_NAME,
    EXIT_COMPLETE,
    EXIT_STOPPED,
    TEMP_PREFIX,
)
from test_cleanup_engine import (
    DAY_FOLDER_NAME,
    FakeClock,
    FakeRecordingTool,
    make_engine,
    note_lines,
    write_clip,
)

DAY_FILE_NAME = "Alif_20260105_231500.mp4"
CLIP_ONE = "Alif_260105_231500.mp4"
CLIP_TWO = "Alif_260105_232000.mp4"


@pytest.fixture(autouse=True)
def enroll_root(tmp_path):
    recording_exclusion.enroll_recording_root(str(tmp_path))
    yield


def make_day(tmp_path):
    folder = tmp_path / DAY_FOLDER_NAME
    folder.mkdir()
    person = folder / "Alif"
    person.mkdir()
    return folder, person


def test_unenrolled_root_is_inspection_only_and_writes_nothing(tmp_path):
    folder, person = make_day(tmp_path)
    tool = FakeRecordingTool()
    source = write_clip(person, CLIP_ONE, tool, frames=300, seconds=10.0)
    # A marker inside the recording tree proves nothing.
    (tmp_path / ".managed-recording-root").write_text("v1", encoding="utf-8")
    engine = make_engine(folder, tool, tmp_path / "bin", FakeClock())
    recording_exclusion.invalidate_recording_root(str(tmp_path))
    before = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*"))

    result = engine.run()

    assert result.exit_code == EXIT_STOPPED
    assert "inspection-only" in result.reason
    assert "recording safety could not be verified" in result.reason
    after = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*"))
    assert after == before
    assert source.read_bytes() == b"clip bytes"
    assert not (folder / DAY_NOTE_NAME).exists()


def test_shared_control_store_inside_recording_root_is_refused(tmp_path, monkeypatch):
    folder, _person = make_day(tmp_path)
    store = tmp_path / "control-store-inside"
    monkeypatch.setenv(recording_exclusion.CONTROL_STORE_ENV, str(store))
    with pytest.raises(recording_exclusion.RecordingRootNotEnrolled):
        recording_exclusion.enroll_recording_root(str(tmp_path))
    assert not store.exists()
    assert not (folder / DAY_NOTE_NAME).exists()


def test_incorrect_enrollment_version_or_copied_authority_is_refused(
    tmp_path, monkeypatch
):
    import json

    folder, _person = make_day(tmp_path)
    recording_exclusion.enroll_recording_root(str(tmp_path))
    store = Path(os.environ[recording_exclusion.CONTROL_STORE_ENV])
    enrollment_files = list((store / "enrollments").glob("*.json"))
    assert len(enrollment_files) == 1
    original = enrollment_files[0]
    parsed = json.loads(original.read_text(encoding="utf-8"))
    assert parsed["enrollment_version"] == 1

    # A copied record under another machine-wide authority is refused.
    other_store = tmp_path.parent / (tmp_path.name + "-other-store")
    (other_store / "enrollments").mkdir(parents=True)
    shutil.copy2(original, other_store / "enrollments" / original.name)
    monkeypatch.setenv(recording_exclusion.CONTROL_STORE_ENV, str(other_store))
    with pytest.raises(recording_exclusion.RecordingRootNotEnrolled):
        recording_exclusion.validate_recording_root_for_day_folder(str(folder))

    # An incompatible enrollment version is refused as well.
    monkeypatch.setenv(recording_exclusion.CONTROL_STORE_ENV, str(store))
    parsed["enrollment_version"] = 99
    original.write_text(json.dumps(parsed), encoding="utf-8")
    with pytest.raises(recording_exclusion.RecordingRootNotEnrolled):
        recording_exclusion.validate_recording_root_for_day_folder(str(folder))


def test_active_scope_blocks_invalidation_until_released(tmp_path):
    folder, _person = make_day(tmp_path)
    scope = recording_exclusion.acquire_finish_scope(str(folder), "Alif", [])
    try:
        with pytest.raises(recording_exclusion.RecordingRootEnrollmentBusy):
            recording_exclusion.invalidate_recording_root(str(tmp_path))
        assert scope.verify() == ""
    finally:
        scope.release()
    assert recording_exclusion.invalidate_recording_root(str(tmp_path)) is True
    with pytest.raises(recording_exclusion.RecordingRootNotEnrolled):
        recording_exclusion.acquire_finish_scope(str(folder), "Alif", [])


def test_historical_claim_alone_does_not_hold_ordinary_finish(tmp_path):
    from test_recording_exclusion import prepare_claimed_clip

    tool, book, claim, folder, source = prepare_claimed_clip(tmp_path)
    bin_folder = tmp_path / "bin"
    bin_folder.mkdir()
    result = make_engine(folder, tool, bin_folder, FakeClock()).run()
    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert (folder / "Alice_20260105_231500.mp4").is_file()
    assert claim.username == "Alice"
    assert not source.exists()
    assert recording_exclusion.is_recording_root_enrolled(str(tmp_path))


def test_ordinary_finish_defers_for_active_writer_and_runs_for_unrelated_writer(
    tmp_path, monkeypatch
):
    from test_recording_exclusion import (
        bind_recorder,
        FakeChild,
        recorder_for,
        MOMENT,
        prepare_claimed_clip,
    )

    tool, book, _claim, folder, source = prepare_claimed_clip(tmp_path)
    bin_folder = tmp_path / "bin"
    bin_folder.mkdir()
    bind_recorder(monkeypatch, FakeChild(), FakeChild())
    writer = recorder_for(tmp_path)
    assert writer.start(MOMENT) is True
    try:
        blocked = make_engine(
            folder, tool, bin_folder, FakeClock()
        ).run()
        assert blocked.exit_code == EXIT_STOPPED
        assert source.is_file()
        assert not (folder / "Alice_20260105_231500.mp4").exists()
        text = "\n".join(note_lines(folder))
        assert "recorder is starting or still writing" in text
        assert "claimed for recording" not in text
        assert "reserved Clip slot" not in text
        unfinished = [
            line for line in blocked.summary.group_outcomes
            if line.startswith("Alice - unfinished")
        ]
        assert len(unfinished) == 1
    finally:
        writer.stop()
    retry = make_engine(folder, tool, bin_folder, FakeClock()).run()
    assert retry.exit_code == EXIT_COMPLETE, retry.reason
    assert (folder / "Alice_20260105_231500.mp4").is_file()


def test_ordinary_late_file_during_final_proof_holds_and_rolls_back(
    tmp_path
):
    tool = FakeRecordingTool()
    folder, person = make_day(tmp_path)
    source = write_clip(person, CLIP_ONE, tool, frames=300, seconds=10.0)
    final = folder / DAY_FILE_NAME
    late = person / CLIP_TWO
    injected = []

    def runner(command):
        if (
            final.is_file()
            and not injected
            and any(str(part) == str(final) for part in command)
        ):
            injected.append(True)
            late.write_bytes(b"late clip")
        return tool(command)

    bin_folder = tmp_path / "bin"
    bin_folder.mkdir()
    result = make_engine(
        folder, tool, bin_folder, FakeClock(), runner=runner
    ).run()
    assert result.exit_code == EXIT_STOPPED
    assert injected
    assert source.is_file()
    assert late.is_file()
    assert not final.exists()
    text = "\n".join(note_lines(folder))
    assert "late" in text.lower() or "changed" in text.lower()


def test_merge_leftovers_holds_old_result_through_pending_disposal_and_recovers(
    tmp_path
):
    tool = FakeRecordingTool()
    folder, person = make_day(tmp_path)
    leftover = write_clip(person, "Alif_260105_230000.mp4", tool, frames=150, seconds=5.0)
    old_day = folder / DAY_FILE_NAME
    old_day.write_bytes(b"day file bytes")
    tool.media[str(old_day)] = (300, 10.0)
    tool.converted[str(old_day)] = 300
    tool.sound_ends[str(old_day)] = 10.0
    (folder / "cleanup-day.txt").write_text(
        f"{'FIXED':<10}{DAY_FILE_NAME}  single-clip, 10.0 seconds\n",
        encoding="utf-8",
    )
    bin_folder = tmp_path / "bin"
    bin_folder.mkdir()
    fail_once = {"done": False}

    def picky_recycle(path):
        if not fail_once["done"] and os.path.basename(path) == DAY_FILE_NAME:
            fail_once["done"] = True
            raise OSError("old result still open")
        shutil.move(str(path), str(bin_folder / os.path.basename(path)))

    first = make_engine(
        folder,
        tool,
        bin_folder,
        FakeClock(),
        merge_leftovers=True,
        recycle=picky_recycle,
    ).run()
    new_final = folder / "Alif_20260105_230000.mp4"
    assert first.exit_code == EXIT_COMPLETE, first.reason
    assert new_final.is_file()
    assert old_day.is_file()
    assert not leftover.exists()
    assert any("published; disposal pending" in line for line in note_lines(folder))
    assert any("old result still open" in line for line in first.messages)
    assert any("published; disposal pending" in line for line in first.messages)
    assert old_day.exists()

    second = make_engine(
        folder, tool, bin_folder, FakeClock(), merge_leftovers=True
    ).run()
    assert second.exit_code == EXIT_COMPLETE, second.reason
    assert new_final.is_file()
    assert not old_day.exists()
    assert not leftover.exists()
    fixed = [line for line in note_lines(folder) if line.startswith(("FIXED", "MERGED"))]
    assert len(fixed) == 1 and "Alif_20260105_230000.mp4" in fixed[0]


def test_uncovered_mutation_cannot_bypass_the_enrolled_scope(tmp_path):
    from core import cleanup_engine
    from core.cleanup_engine import DayCleanup, MutationGuardDenied

    folder, person = make_day(tmp_path)
    engine = DayCleanup(str(folder))
    with pytest.raises(MutationGuardDenied):
        with engine._guard_mutation("publishing a day file"):
            pass
    recording_exclusion.invalidate_recording_root(str(tmp_path))
    with pytest.raises(MutationGuardDenied):
        with engine._guard_mutation("writing the day note"):
            pass
