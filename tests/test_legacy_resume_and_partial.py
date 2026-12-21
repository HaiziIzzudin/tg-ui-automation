"""Resume, partial progress and local late-conflict behavior for legacy sorting."""

import io
import os
from pathlib import Path

import sort_legacy_participant_recordings as sorter
from core.legacy_apply import (
    WindowsSameVolumeRenamer,
)


def _empty(root: Path, *relative_names):
    for relative in relative_names:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")


def _snapshot(root: Path):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


class FakeClock:
    def __init__(self, now=100.0):
        self.now = now
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class FakeLock:
    def __init__(self, on_acquire=None):
        self.on_acquire = on_acquire
        self.acquired = False
        self.released = False

    def acquire(self):
        self.acquired = True
        if self.on_acquire is not None:
            self.on_acquire()

    def release(self):
        self.released = True


class RecordingRenamer:
    def __init__(self, fail_on=None, interrupt_on=None, interrupt_after=False):
        self.real = WindowsSameVolumeRenamer()
        self.calls = []
        self.fail_on = fail_on
        self.interrupt_on = interrupt_on
        self.interrupt_after = interrupt_after

    def rename(self, source, destination):
        self.calls.append((source, destination))
        number = len(self.calls)
        if self.interrupt_on == number:
            if self.interrupt_after:
                self.real.rename(source, destination)
            raise KeyboardInterrupt()
        if self.fail_on == number:
            raise PermissionError(13, "denied")
        self.real.rename(source, destination)


def _run(
    argv,
    stdin_text="",
    interactive=True,
    lock_factory=None,
    renamer=None,
    before_move=None,
    recycle_folder=None,
):
    out = io.StringIO()
    err = io.StringIO()
    clock = FakeClock()
    code = sorter.main(
        argv,
        stdin=io.StringIO(stdin_text),
        stdout=out,
        stderr=err,
        interactive=interactive,
        clock=clock,
        sleep=clock.sleep,
        lock_factory=lock_factory,
        renamer=renamer,
        before_move=before_move,
        recycle_folder=(
            recycle_folder if recycle_folder is not None else (lambda path: None)
        ),
    )
    return code, out.getvalue(), err.getvalue()


def test_late_conflict_during_apply_stops_only_affected_appearance(tmp_path):
    archive = tmp_path / "archive"
    _empty(
        archive,
        "Alice_240601_100000.mp4",
        "Alice_240601_120000.mp4",
        "Bob_240602_120000.mp4",
    )
    alice_target = (
        archive / "Recordings-20240601" / "Alice" / "Alice_240601_120000.mp4"
    )
    alice_target.parent.mkdir(parents=True)

    def introduce_conflict(clip):
        if clip.username == "Alice":
            alice_target.write_bytes(b"late occupant")

    code, out, err = _run(
        [str(archive)],
        stdin_text="MOVE\n",
        before_move=introduce_conflict,
    )
    assert code == 1, out + err
    assert (
        archive / "Recordings-20240602" / "Bob" / "Bob_240602_120000.mp4"
    ).exists()
    assert not (archive / "Bob_240602_120000.mp4").exists()
    assert (archive / "Alice_240601_100000.mp4").exists()
    assert (archive / "Alice_240601_120000.mp4").exists()
    assert alice_target.read_bytes() == b"late occupant"
    assert not (
        archive / "Recordings-20240601" / "Alice" / "Alice_240601_100000.mp4"
    ).exists()
    assert "Moved: 1 clip(s)." in out
    assert "Pending: 2 clip(s)." in out
    assert str(alice_target) in out


def test_late_conflict_found_under_lock_stops_only_affected_appearance(tmp_path):
    archive = tmp_path / "archive"
    _empty(
        archive,
        "Alice_240601_120000.mp4",
        "Bob_240602_120000.mp4",
    )
    alice_target = (
        archive / "Recordings-20240601" / "Alice" / "Alice_240601_120000.mp4"
    )

    def introduce_conflict():
        alice_target.parent.mkdir(parents=True, exist_ok=True)
        alice_target.write_bytes(b"lock occupant")

    lock = FakeLock(on_acquire=introduce_conflict)
    code, out, err = _run(
        [str(archive)],
        stdin_text="MOVE\n",
        lock_factory=lambda: lock,
    )
    assert code == 1, out + err
    assert lock.acquired and lock.released
    assert (
        archive / "Recordings-20240602" / "Bob" / "Bob_240602_120000.mp4"
    ).exists()
    assert (archive / "Alice_240601_120000.mp4").exists()
    assert alice_target.read_bytes() == b"lock occupant"
    assert "Moved: 1 clip(s)." in out
    assert "Pending: 1 clip(s)." in out


def _state_files(root: Path):
    return sorted(root.glob(".legacy_sort_approved_moves*.json"))


class MoveAnchorThenInterrupt:
    """Simulates an interrupted run where the first-day Clip already moved."""

    def __init__(self, archive: Path, anchor_source: Path, anchor_dest: Path):
        self.archive = archive
        self.anchor_source = anchor_source
        self.anchor_dest = anchor_dest
        self.calls = []
        self.state_seen_before_move = False

    def rename(self, source, destination):
        self.calls.append((source, destination))
        if len(self.calls) == 1:
            self.state_seen_before_move = bool(_state_files(self.archive))
            Path(self.anchor_dest).parent.mkdir(parents=True, exist_ok=True)
            os.rename(self.anchor_source, self.anchor_dest)
            raise KeyboardInterrupt()
        WindowsSameVolumeRenamer().rename(source, destination)


def test_interrupted_overnight_appearance_previews_only_pending_sources_with_same_day(
    tmp_path,
):
    archive = tmp_path / "archive"
    _empty(
        archive,
        "Alice_240601_235000.mp4",
        "Alice_240602_003000.mp4",
    )
    anchor_source = archive / "Alice_240601_235000.mp4"
    anchor_dest = (
        archive
        / "Recordings-20240601"
        / "Alice"
        / "Alice_240601_235000.mp4"
    )
    pending_source = archive / "Alice_240602_003000.mp4"
    pending_dest = (
        archive
        / "Recordings-20240601"
        / "Alice"
        / "Alice_240602_003000.mp4"
    )
    renamer = MoveAnchorThenInterrupt(archive, anchor_source, anchor_dest)

    code, out, err = _run(
        [str(archive)], stdin_text="MOVE\n", renamer=renamer
    )
    assert code == 1, out + err
    assert renamer.state_seen_before_move is True
    assert len(_state_files(archive)) == 1
    assert anchor_dest.exists() and not anchor_source.exists()
    assert pending_source.exists() and not pending_dest.exists()

    before_preview = _snapshot(archive)
    code, preview, err = _run(
        ["--preview", "--show-files", str(archive)], interactive=False
    )
    assert code == 0, preview + err
    assert err == ""
    assert "2024-06-01" in preview
    assert "Recordings-20240602" not in preview
    assert "not a legacy Clip filename" not in preview
    pending_line = next(
        line for line in preview.splitlines() if str(pending_source) in line
    )
    assert str(pending_dest) in pending_line
    assert str(anchor_source) not in preview
    assert str(anchor_dest) not in preview
    assert "1 clip" in preview
    assert "Move these 1 clips?" not in preview
    assert _snapshot(archive) == before_preview
    assert len(_state_files(archive)) == 1

    # A fresh reviewed approval is required again.
    code, cancel_out, err = _run([str(archive)], stdin_text="no\n")
    assert code == 0, cancel_out + err
    assert "Cancelled" in cancel_out
    assert pending_source.exists() and not pending_dest.exists()
    assert len(_state_files(archive)) == 1

    retry_renamer = RecordingRenamer()
    code, retry_out, err = _run(
        [str(archive)], stdin_text="MOVE\n", renamer=retry_renamer
    )
    assert code == 0, retry_out + err
    assert "Move these 1 clips?" in retry_out
    assert "Moved: 1 clip(s). Pending: 0 clip(s)." in retry_out
    assert "Done: all moves finished." in retry_out
    assert pending_dest.exists() and not pending_source.exists()
    assert anchor_dest.exists()
    assert not (archive / "Recordings-20240602").exists()
    assert _state_files(archive) == []
    assert [destination for _, destination in retry_renamer.calls] == [
        str(pending_dest)
    ]


def test_saved_mapping_and_new_work_each_need_fresh_reviewed_approval(tmp_path):
    archive = tmp_path / "archive"
    _empty(
        archive,
        "Alice_240601_235000.mp4",
        "Alice_240602_003000.mp4",
    )
    anchor_source = archive / "Alice_240601_235000.mp4"
    anchor_dest = (
        archive
        / "Recordings-20240601"
        / "Alice"
        / "Alice_240601_235000.mp4"
    )
    pending_source = archive / "Alice_240602_003000.mp4"
    pending_dest = (
        archive
        / "Recordings-20240601"
        / "Alice"
        / "Alice_240602_003000.mp4"
    )
    renamer = MoveAnchorThenInterrupt(archive, anchor_source, anchor_dest)
    code, out, err = _run(
        [str(archive)], stdin_text="MOVE\n", renamer=renamer
    )
    assert code == 1, out + err
    assert len(_state_files(archive)) == 1

    new_source = archive / "Alice_240602_120000.mp4"
    new_source.write_bytes(b"")
    new_dest = (
        archive
        / "Recordings-20240602"
        / "Alice"
        / "Alice_240602_120000.mp4"
    )
    code, preview, err = _run(
        ["--preview", "--show-files", str(archive)], interactive=False
    )
    assert code == 0, preview + err
    pending_line = next(
        line for line in preview.splitlines() if str(pending_source) in line
    )
    assert str(pending_dest) in pending_line
    new_line = next(
        line for line in preview.splitlines() if str(new_source) in line
    )
    assert str(new_dest) in new_line
    assert "2 clip" in preview
    assert "Move these 2 clips?" not in preview

    code, cancel_out, err = _run([str(archive)], stdin_text="no\n")
    assert code == 0, cancel_out + err
    assert pending_source.exists() and new_source.exists()
    assert len(_state_files(archive)) == 1

    code, move_out, err = _run([str(archive)], stdin_text="MOVE\n")
    assert code == 0, move_out + err
    assert "Move these 2 clips?" in move_out
    assert pending_dest.exists()
    assert new_dest.exists()
    assert not pending_source.exists() and not new_source.exists()
    assert _state_files(archive) == []


def test_held_saved_appearance_keeps_original_mapping_while_other_work_moves(
    tmp_path,
):
    archive = tmp_path / "archive"
    _empty(
        archive,
        "Alice_240601_235000.mp4",
        "Alice_240602_003000.mp4",
        "Carol_240601_120000.mp4",
    )
    anchor_source = archive / "Alice_240601_235000.mp4"
    anchor_dest = (
        archive
        / "Recordings-20240601"
        / "Alice"
        / "Alice_240601_235000.mp4"
    )
    pending_source = archive / "Alice_240602_003000.mp4"
    pending_dest = (
        archive
        / "Recordings-20240601"
        / "Alice"
        / "Alice_240602_003000.mp4"
    )
    renamer = MoveAnchorThenInterrupt(archive, anchor_source, anchor_dest)
    code, out, err = _run(
        [str(archive)], stdin_text="MOVE\n", renamer=renamer
    )
    assert code == 1, out + err
    assert len(_state_files(archive)) == 1

    # Hold the saved pending Alice Clip on an occupied target while Carol is
    # independently eligible.
    pending_dest.write_bytes(b"occupant")
    code, preview, err = _run(
        ["--preview", "--show-files", str(archive)], interactive=False
    )
    assert code == 0, preview + err
    assert "Partial" in preview
    assert "not an all-clear" in preview
    carol_source = archive / "Carol_240601_120000.mp4"
    carol_dest = (
        archive / "Recordings-20240601" / "Carol" / "Carol_240601_120000.mp4"
    )
    assert any(
        str(carol_source) in line and str(carol_dest) in line
        for line in preview.splitlines()
    )

    code, move_out, err = _run([str(archive)], stdin_text="MOVE\n")
    assert code == 1, move_out + err
    assert "Move these 1 clips?" in move_out
    assert carol_dest.exists()
    assert pending_source.exists()
    assert pending_dest.read_bytes() == b"occupant"
    # Saved pending mapping survives the other approved work.
    assert len(_state_files(archive)) == 1

    pending_dest.unlink()
    before_preview = _snapshot(archive)
    code, second_preview, err = _run(
        ["--preview", "--show-files", str(archive)], interactive=False
    )
    assert code == 0, second_preview + err
    line = next(
        line for line in second_preview.splitlines() if str(pending_source) in line
    )
    assert str(pending_dest) in line
    assert "Recordings-20240602" not in second_preview
    assert "2024-06-01" in second_preview
    assert _snapshot(archive) == before_preview

    code, final_out, err = _run([str(archive)], stdin_text="MOVE\n")
    assert code == 0, final_out + err
    assert pending_dest.exists() and not pending_source.exists()
    assert pending_dest.read_bytes() == b""
    assert _state_files(archive) == []


def test_partial_run_recycles_only_exact_empty_folder_and_keeps_other_entries(
    tmp_path,
):
    archive = tmp_path / "archive"
    _empty(
        archive,
        "Alice/Alice_240601_120000.mp4",
        "Bob/Bob_240601_130000.mp4",
        "Carol/Carol_240601_140000.mp4",
        "Carol/keep.txt",
        "Dave/Dave_240601_150000.mp4",
        "Recordings-20240601/Dave/Dave_240601_150000.mp4",
    )
    occupied = (
        archive / "Recordings-20240601" / "Dave" / "Dave_240601_150000.mp4"
    )
    occupied.write_bytes(b"occupied")
    recycled = []

    def fake_recycle(path):
        recycled.append(path)
        os.rmdir(path)

    code, out, err = _run(
        [str(archive)],
        stdin_text="MOVE\n",
        renamer=RecordingRenamer(fail_on=2),
        recycle_folder=fake_recycle,
    )
    assert code == 1, out + err
    assert recycled == [str(archive / "Alice")]
    assert not (archive / "Alice").exists()
    assert (
        archive / "Recordings-20240601" / "Alice" / "Alice_240601_120000.mp4"
    ).exists()
    # Pending source folder stays in place.
    assert (archive / "Bob" / "Bob_240601_130000.mp4").exists()
    assert not (
        archive / "Recordings-20240601" / "Bob" / "Bob_240601_130000.mp4"
    ).exists()
    # Folder holding another file stays in place after its Clip moved.
    assert (archive / "Carol" / "keep.txt").exists()
    assert (
        archive / "Recordings-20240601" / "Carol" / "Carol_240601_140000.mp4"
    ).exists()
    # Conflict file and its source folder stay in place.
    assert occupied.read_bytes() == b"occupied"
    assert (archive / "Dave" / "Dave_240601_150000.mp4").exists()
    assert "Partial" in out
    assert "not an all-clear" in out


def test_retry_after_partial_run_moves_pending_and_recycles_newly_empty_folder(
    tmp_path,
):
    archive = tmp_path / "archive"
    _empty(
        archive,
        "Alice/Alice_240601_120000.mp4",
        "Bob/Bob_240601_130000.mp4",
    )
    recycled = []

    def fake_recycle(path):
        recycled.append(path)
        os.rmdir(path)

    code, out, err = _run(
        [str(archive)],
        stdin_text="MOVE\n",
        renamer=RecordingRenamer(fail_on=2),
        recycle_folder=fake_recycle,
    )
    assert code == 1, out + err
    assert recycled == [str(archive / "Alice")]
    assert not (archive / "Alice").exists()
    assert (archive / "Bob" / "Bob_240601_130000.mp4").exists()
    assert len(_state_files(archive)) == 1

    code, preview, err = _run(
        ["--preview", "--show-files", str(archive)], interactive=False
    )
    assert code == 0, preview + err
    bob_source = archive / "Bob" / "Bob_240601_130000.mp4"
    bob_dest = (
        archive / "Recordings-20240601" / "Bob" / "Bob_240601_130000.mp4"
    )
    line = next(
        line for line in preview.splitlines() if str(bob_source) in line
    )
    assert str(bob_dest) in line
    assert "1 clip" in preview

    code, retry_out, err = _run(
        [str(archive)],
        stdin_text="MOVE\n",
        recycle_folder=fake_recycle,
    )
    assert code == 0, retry_out + err
    assert "Move these 1 clips?" in retry_out
    assert bob_dest.exists() and not bob_source.exists()
    assert recycled == [str(archive / "Alice"), str(archive / "Bob")]
    assert not (archive / "Bob").exists()
    assert _state_files(archive) == []


def test_person_folder_mode_keeps_saved_mapping_in_output_root_and_resumes(
    tmp_path,
):
    archive = tmp_path / "archive"
    person = archive / "Alice"
    _empty(
        person,
        "Alice_240601_235000.mp4",
        "Alice_240602_003000.mp4",
    )
    out = tmp_path / "Out"
    out.mkdir()
    anchor_source = person / "Alice_240601_235000.mp4"
    anchor_dest = out / "Recordings-20240601" / "Alice" / "Alice_240601_235000.mp4"
    pending_source = person / "Alice_240602_003000.mp4"
    pending_dest = out / "Recordings-20240601" / "Alice" / "Alice_240602_003000.mp4"
    argv = [
        "--person-folder",
        str(person),
        "--output-root",
        str(out),
    ]
    renamer = MoveAnchorThenInterrupt(out, anchor_source, anchor_dest)

    code, first_out, err = _run(
        argv, stdin_text="MOVE\n", renamer=renamer
    )
    assert code == 1, first_out + err
    assert renamer.state_seen_before_move is True
    assert len(_state_files(out)) == 1
    assert _state_files(person) == []
    assert anchor_dest.exists() and pending_source.exists()

    code, preview, err = _run(
        argv + ["--preview", "--show-files"], interactive=False
    )
    assert code == 0, preview + err
    line = next(
        line for line in preview.splitlines() if str(pending_source) in line
    )
    assert str(pending_dest) in line
    assert "2024-06-01" in preview
    assert "Recordings-20240602" not in preview

    recycled = []

    def fake_recycle(path):
        recycled.append(path)
        os.rmdir(path)

    code, retry_out, err = _run(
        argv,
        stdin_text="MOVE\n",
        recycle_folder=fake_recycle,
    )
    assert code == 0, retry_out + err
    assert pending_dest.exists() and not pending_source.exists()
    assert recycled == [str(person)]
    assert not person.exists()
    assert _state_files(out) == []
