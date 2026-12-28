"""Ticket 19-09: deterministic writer-safety edge cases on disposable roots.

The live FFmpeg handle/inheritance checks live in
``tools/verify_19_writer_safety.py`` and in the verification report.  These
tests stay deterministic: a fake child stands in for FFmpeg, and every root is
a disposable temp folder enrolled through the production authority.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

from core import cleanup_engine, promotion_record, recording_exclusion
from core.cleanup_engine import EXIT_COMPLETE, EXIT_STOPPED
from core.recording_claims import RecordingClaimBook
from test_cleanup_engine import (
    DAY_FOLDER_NAME,
    FakeClock,
    FakeRecordingTool,
    make_engine,
    note_lines,
    write_clip,
)
from test_recording_exclusion import (
    DAY,
    MOMENT,
    FakeChild,
    bind_recorder,
    ctypes_write_handle,
    prepare_claimed_clip,
    recorder_for,
)


@pytest.fixture(autouse=True)
def enroll_disposable_root(tmp_path):
    recording_exclusion.enroll_recording_root(str(tmp_path))
    yield


def _person_with_clip(day_folder, person, name, *, frames=300, seconds=10.0):
    tool = FakeRecordingTool()
    folder = day_folder / person
    folder.mkdir(parents=True, exist_ok=True)
    source = write_clip(folder, name, tool, frames=frames, seconds=seconds)
    return tool, source


def test_open_input_on_one_group_defers_only_that_group(tmp_path):
    tool, _book, _claim, day_folder, alice = prepare_claimed_clip(tmp_path)
    bob_tool = FakeRecordingTool()
    bob_folder = day_folder / "Bob"
    bob_folder.mkdir()
    bob = write_clip(
        bob_folder, "Bob_260105_231500.mp4", bob_tool, frames=300, seconds=10.0
    )
    # Share the same fake tool so both groups can be built in one run.
    tool.media.update(bob_tool.media)
    tool.shapes.update(bob_tool.shapes)

    kernel32, open_handle = ctypes_write_handle(alice)
    bin_folder = tmp_path / "bin"
    bin_folder.mkdir()
    try:
        first = make_engine(day_folder, tool, bin_folder, FakeClock()).run()
        assert first.exit_code == EXIT_STOPPED
        assert (day_folder / "Bob_20260105_231500.mp4").is_file()
        assert not bob.exists()
        assert alice.is_file()
        assert not (day_folder / "Alice_20260105_231500.mp4").exists()
        text = "\n".join(note_lines(day_folder))
        assert "input Clip is still open for writing" in text
        assert not any(
            "Bob" in line and "unfinished" in line
            for line in first.summary.group_outcomes
        )
    finally:
        kernel32.CloseHandle(open_handle)

    second = make_engine(day_folder, tool, bin_folder, FakeClock()).run()
    assert second.exit_code == EXIT_COMPLETE, second.reason
    assert (day_folder / "Alice_20260105_231500.mp4").is_file()
    assert not alice.exists()


def test_empty_closeout_is_held_by_an_active_writer_and_survives_idle_claim(
    tmp_path, monkeypatch
):
    tool, _book, _claim, day_folder, alice = prepare_claimed_clip(tmp_path)
    child = FakeChild()
    bind_recorder(monkeypatch, child)
    ghost = recorder_for(tmp_path, username="Ghost", clean="Ghost")
    assert ghost.start(MOMENT) is True
    ghost_folder = day_folder / "Ghost"
    assert ghost_folder.is_dir()
    bin_folder = tmp_path / "bin"
    bin_folder.mkdir()
    try:
        first = make_engine(day_folder, tool, bin_folder, FakeClock()).run()
        assert (day_folder / "Alice_20260105_231500.mp4").is_file()
        assert ghost_folder.is_dir()
        assert not (bin_folder / "Ghost").exists()
        assert any(
            "Ghost" in line and "recorder is starting or still writing" in line
            for line in first.messages
        ) or any(
            "recorder is starting or still writing" in line
            for line in note_lines(day_folder)
        )
    finally:
        ghost.stop()

    second = make_engine(day_folder, tool, bin_folder, FakeClock()).run()
    assert second.exit_code == EXIT_COMPLETE, second.reason
    assert not ghost_folder.exists()
    assert (bin_folder / "Ghost").is_dir()

    # A durable historical claim on an empty folder does not hold closeout.
    book = RecordingClaimBook(str(tmp_path), "Clips")
    prepared = book.prepare(DAY, "Idle", "Idle")
    assert prepared.ok and prepared.claim is not None
    idle_folder = Path(prepared.claim.folder_path)
    assert idle_folder.is_dir() and not any(idle_folder.iterdir())
    third = make_engine(day_folder, tool, bin_folder, FakeClock()).run()
    assert third.exit_code == EXIT_COMPLETE, third.reason
    assert not idle_folder.exists()
    assert book.lookup(DAY, "Idle").status == "valid"


def test_screen_recording_blocks_touching_its_namespace_not_a_named_finish(
    tmp_path, monkeypatch
):
    tool, _book, _claim, day_folder, alice = prepare_claimed_clip(tmp_path)
    stale = day_folder / (cleanup_engine.TEMP_PREFIX + "stale-screen-scratch")
    stale.write_bytes(b"old scratch")
    old = 1_000_000_000
    os.utime(stale, (old, old))
    child = FakeChild()
    bind_recorder(monkeypatch, child)
    screen = recorder_for(
        tmp_path,
        person_name="",
        clip_name_prefix="",
        stream_username="",
    )
    assert screen.start(MOMENT) is True
    bin_folder = tmp_path / "bin"
    bin_folder.mkdir()
    try:
        first = make_engine(day_folder, tool, bin_folder, FakeClock()).run()
        assert first.exit_code == EXIT_COMPLETE, first.reason
        assert (day_folder / "Alice_20260105_231500.mp4").is_file()
        assert stale.is_file()
        assert screen.is_running() is True
    finally:
        screen.stop()

    second = make_engine(day_folder, tool, bin_folder, FakeClock()).run()
    assert second.exit_code == EXIT_COMPLETE, second.reason
    assert not stale.exists()


def _enable_case_sensitive(folder):
    result = subprocess.run(
        ["fsutil", "file", "setCaseSensitiveInfo", str(folder), "enable"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return result.returncode == 0


def test_case_sensitive_sibling_writer_is_independent_of_other_group(
    tmp_path, monkeypatch
):
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    if not _enable_case_sensitive(day_folder):
        pytest.skip("Windows case-sensitive folders are not available here")
    tool, alice = _person_with_clip(
        day_folder, "Alice", "Alice_260105_231500.mp4"
    )
    child = FakeChild()
    bind_recorder(monkeypatch, child)
    lower = recorder_for(tmp_path, username="alice", clean="alice")
    assert lower.start(MOMENT) is True
    lower_folder = day_folder / "alice"
    assert lower_folder.is_dir()
    assert os.path.normcase(str(lower_folder)) == os.path.normcase(
        str(day_folder / "Alice")
    )
    bin_folder = tmp_path / "bin"
    bin_folder.mkdir()
    try:
        first = make_engine(day_folder, tool, bin_folder, FakeClock()).run()
        assert (day_folder / "Alice_20260105_231500.mp4").is_file()
        assert not alice.exists()
        assert lower_folder.is_dir()
        assert not any(entry.name == "alice" for entry in bin_folder.iterdir())
        assert lower.is_running() is True
    finally:
        lower.stop()
    second = make_engine(day_folder, tool, bin_folder, FakeClock()).run()
    assert second.exit_code == EXIT_COMPLETE, second.reason
    assert not lower_folder.exists()


def test_day_folder_alias_path_blocks_same_physical_write(tmp_path, monkeypatch):
    tool, _book, _claim, day_folder, alice = prepare_claimed_clip(tmp_path)
    alias = tmp_path / "AliasDay-20260105"
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(alias), str(day_folder)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        pytest.skip("Windows junctions are not available here")
    child = FakeChild()
    bind_recorder(monkeypatch, child)
    writer = recorder_for(tmp_path, username="Alice", clean="Alice")
    assert writer.start(MOMENT) is True
    bin_folder = tmp_path / "bin"
    bin_folder.mkdir()
    try:
        first = make_engine(alias, tool, bin_folder, FakeClock()).run()
        assert first.exit_code == EXIT_STOPPED
        assert alice.is_file()
        assert not (day_folder / "Alice_20260105_231500.mp4").exists()
        assert "recorder is starting or still writing" in "\n".join(
            note_lines(day_folder)
        )
    finally:
        writer.stop()
    second = make_engine(day_folder, tool, bin_folder, FakeClock()).run()
    assert second.exit_code == EXIT_COMPLETE, second.reason
    assert (day_folder / "Alice_20260105_231500.mp4").is_file()


def test_cross_folder_group_guard_covers_noncanonical_source_folder(tmp_path):
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    tool = FakeRecordingTool()
    one = day_folder / "One"
    two = day_folder / "Two"
    one.mkdir()
    two.mkdir()
    first = write_clip(one, "Alice_260105_230000.mp4", tool, frames=150, seconds=5.0)
    second = write_clip(two, "Alice_260105_230500.mp4", tool, frames=150, seconds=5.0)
    two_identity = recording_exclusion.folder_identity(two)
    holder = recording_exclusion._open_lock(
        recording_exclusion._folder_key(two_identity),
        recording_exclusion._EXCLUSIVE,
    )
    bin_folder = tmp_path / "bin"
    bin_folder.mkdir()
    try:
        blocked = make_engine(day_folder, tool, bin_folder, FakeClock()).run()
        assert blocked.exit_code == EXIT_STOPPED
        assert first.is_file() and second.is_file()
        assert not (day_folder / "Alice_20260105_230000.mp4").exists()
        assert "recorder is starting or still writing" in "\n".join(
            note_lines(day_folder)
        )
    finally:
        holder.release()

    finished = make_engine(day_folder, tool, bin_folder, FakeClock()).run()
    assert finished.exit_code == EXIT_COMPLETE, finished.reason
    assert (day_folder / "Alice_20260105_230000.mp4").is_file()
    assert not first.exists() and not second.exists()


def test_recreated_folder_identity_is_refused_while_absent_folder_is_protected_by_group(
    tmp_path,
):
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    person = day_folder / "Alice"
    person.mkdir()
    old_identity = recording_exclusion.folder_identity(person)
    shutil.rmtree(person)
    person.mkdir()
    with pytest.raises(recording_exclusion.RecordingExclusionBusy):
        recording_exclusion.acquire_finish_scope(
            str(day_folder),
            "Alice",
            [],
            expected_folders={str(person): old_identity.key()},
        )

    # While the folder is absent, the exact group lock still blocks a named
    # recorder from creating it; once released the holder may plan again.
    shutil.rmtree(person)
    scope = recording_exclusion.acquire_finish_scope(str(day_folder), "Alice", [])
    try:
        with pytest.raises(recording_exclusion.RecordingExclusionBusy):
            recording_exclusion.acquire_writer_scope(
                str(tmp_path), "Clips", DAY, "Alice"
            )
    finally:
        scope.release()


def test_merge_leftovers_before_and_after_durable_replacement_keeps_old_result(
    tmp_path,
):
    from test_ticket_06_protected_finish import (
        DAY_FILE_NAME,
        make_day,
    )

    tool = FakeRecordingTool()
    day_folder, person = make_day(tmp_path)
    leftover = write_clip(
        person, "Alif_260105_230000.mp4", tool, frames=150, seconds=5.0
    )
    old_day = day_folder / DAY_FILE_NAME
    old_day.write_bytes(b"day file bytes")
    tool.media[str(old_day)] = (300, 10.0)
    tool.converted[str(old_day)] = 300
    tool.sound_ends[str(old_day)] = 10.0
    (day_folder / "cleanup-day.txt").write_text(
        f"{'FIXED':<10}{DAY_FILE_NAME}  single-clip, 10.0 seconds\n",
        encoding="utf-8",
    )
    bin_folder = tmp_path / "bin"
    bin_folder.mkdir()

    # Interrupt before durable replacement: the final-name proof fails once,
    # after the new file was moved but before its done mark was written.
    real_verify = cleanup_engine.DayCleanup._verify_copy_join
    failed_once = {"done": False}

    def verify_with_one_failure(self, output_path, *args, **kwargs):
        if (
            not failed_once["done"]
            and kwargs.get("final")
            and str(output_path) == str(day_folder / "Alif_20260105_230000.mp4")
        ):
            failed_once["done"] = True
            return cleanup_engine.Failure(
                plain="the day file's own proof was unavailable",
                detail="injected final-name proof outage",
            )
        return real_verify(self, output_path, *args, **kwargs)

    cleanup_engine.DayCleanup._verify_copy_join = verify_with_one_failure
    try:
        first = make_engine(
            day_folder,
            tool,
            bin_folder,
            FakeClock(),
            recycle=lambda path: shutil.move(
                str(path), str(bin_folder / os.path.basename(path))
            ),
            merge_leftovers=True,
        ).run()
    finally:
        cleanup_engine.DayCleanup._verify_copy_join = real_verify

    assert first.exit_code == EXIT_STOPPED
    assert old_day.is_file() and leftover.is_file()
    assert not (day_folder / "Alif_20260105_230000.mp4").exists()
    assert list(bin_folder.iterdir()) == []
    assert len([
        line for line in note_lines(day_folder) if line.startswith("FIXED")
    ]) == 1

    # Interrupt after durable replacement while the old result is still open.
    refused_once = {"done": False}

    def refuse_old_once(path):
        if not refused_once["done"] and os.path.basename(path) == DAY_FILE_NAME:
            refused_once["done"] = True
            raise OSError("old result still open")
        shutil.move(str(path), str(bin_folder / os.path.basename(path)))

    after = make_engine(
        day_folder,
        tool,
        bin_folder,
        FakeClock(),
        recycle=refuse_old_once,
        merge_leftovers=True,
    ).run()
    new_day = day_folder / "Alif_20260105_230000.mp4"
    assert after.exit_code == EXIT_COMPLETE, after.reason
    assert new_day.is_file()
    assert old_day.is_file()
    assert not leftover.exists()
    assert any("published; disposal pending" in line for line in after.messages)

    # On recovery, if the old result changed identity it must not be disposed.
    changed = make_engine(
        day_folder,
        tool,
        bin_folder,
        FakeClock(),
        merge_leftovers=True,
    )
    records, _problem = promotion_record.read_promotion_ledger(str(day_folder))
    prior_identity = records[0].merge_roles["prior_result"]["identity"]
    old_day.write_bytes(b"someone replaced the old result")
    # Disposal guard refuses the replaced old result rather than deleting it.
    held = changed.run()
    assert held.exit_code == EXIT_STOPPED
    assert old_day.is_file()
    assert old_day.read_bytes() == b"someone replaced the old result"
    assert new_day.is_file()
    assert not any(
        entry.name == DAY_FILE_NAME for entry in bin_folder.iterdir()
    )

    # Restore the exact authorized old result (bytes and recorded mtime) and
    # let recovery settle the pending disposition.
    old_day.write_bytes(b"day file bytes")
    mtime_ns = int(prior_identity["mtime_ns"])
    os.utime(old_day, ns=(mtime_ns, mtime_ns))
    settled = make_engine(
        day_folder,
        tool,
        bin_folder,
        FakeClock(),
        merge_leftovers=True,
    ).run()
    assert settled.exit_code == EXIT_COMPLETE, settled.reason
    assert not old_day.exists()
    assert new_day.is_file()
    fixed = [
        line for line in note_lines(day_folder) if line.startswith(("FIXED", "MERGED"))
    ]
    assert len(fixed) == 1 and "Alif_20260105_230000.mp4" in fixed[0]
