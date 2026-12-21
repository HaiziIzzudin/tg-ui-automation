"""Approval, apply, revalidation and retry behavior for legacy sorting."""

import io
import os
from pathlib import Path

import pytest

import sort_legacy_participant_recordings as sorter
from core.legacy_apply import (
    APPROVAL_DECISION,
    OFFLINE_WARNING,
    WindowsMoveLock,
    WindowsSameVolumeRenamer,
    MoveLockUnavailable,
    move_order,
    move_prompt,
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


class _AdvancingStdin(io.StringIO):
    def __init__(self, text, on_read=None):
        super().__init__(text)
        self.on_read = on_read

    def readline(self):
        if self.on_read is not None:
            self.on_read()
        return super().readline()


def _run(
    argv,
    stdin_text="",
    interactive=True,
    clock=None,
    sleep=None,
    lock_factory=None,
    renamer=None,
    before_move=None,
    stdin=None,
    recycle_folder=None,
):
    out = io.StringIO()
    err = io.StringIO()
    clock = FakeClock() if clock is None else clock
    code = sorter.main(
        argv,
        stdin=stdin if stdin is not None else io.StringIO(stdin_text),
        stdout=out,
        stderr=err,
        interactive=interactive,
        clock=clock,
        sleep=clock.sleep if sleep is None else sleep,
        lock_factory=lock_factory,
        renamer=renamer,
        before_move=before_move,
        recycle_folder=recycle_folder if recycle_folder is not None else (lambda path: None),
    )
    return code, out.getvalue(), err.getvalue()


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


class RacingRenamer:
    """Creates the target just before asking Windows to rename."""

    def __init__(self, target_path, payload=b"raced"):
        self.real = WindowsSameVolumeRenamer()
        self.target_path = target_path
        self.payload = payload
        self.called = False

    def rename(self, source, destination):
        if not self.called:
            self.called = True
            Path(self.target_path).write_bytes(self.payload)
        self.real.rename(source, destination)


def test_interactive_approval_shows_warning_prompt_and_moves_on_trimmed_MOVE(
    tmp_path,
):
    archive = tmp_path / "archive"
    _empty(
        archive,
        "Alice_240601_120000.mp4",
        "Bob_240601_120000.mp4",
    )
    before = _snapshot(archive)

    code, out, err = _run(
        [str(archive)], stdin_text=f" \t{APPROVAL_DECISION}  \n"
    )

    assert code == 0, out + err
    assert err == ""
    assert move_prompt(2) in out
    assert "Move these 2 clips? Type MOVE to continue. Anything else cancels." in out
    assert OFFLINE_WARNING in out
    assert out.index("stop any recorder or cleanup") < out.index(move_prompt(2))
    assert "Moved: 2 clip(s). Pending: 0 clip(s)." in out
    assert "nothing was moved" not in out.lower()
    assert (archive / "Recordings-20240601" / "Alice" / "Alice_240601_120000.mp4").exists()
    assert (archive / "Recordings-20240601" / "Bob" / "Bob_240601_120000.mp4").exists()
    assert not (archive / "Alice_240601_120000.mp4").exists()
    assert not (archive / "Bob_240601_120000.mp4").exists()
    # No lock file or report was left behind.
    assert not any(
        "lock" in name.lower() for name in _snapshot(archive)
    )
    assert set(_snapshot(archive)) - set(before) == {
        os.path.join(*parts)
        for parts in (
            ("Recordings-20240601",),
            ("Recordings-20240601", "Alice"),
            ("Recordings-20240601", "Alice", "Alice_240601_120000.mp4"),
            ("Recordings-20240601", "Bob"),
            ("Recordings-20240601", "Bob", "Bob_240601_120000.mp4"),
        )
    }


@pytest.mark.parametrize(
    "answer",
    ["", "\n", "move\n", "MOVE please\n", "yes\n", "M O V E\n"],
)
def test_blank_other_wrong_case_and_eof_cancel_without_writes(tmp_path, answer):
    archive = tmp_path / "archive"
    _empty(archive, "Alice_240601_120000.mp4")
    before = _snapshot(archive)

    code, out, err = _run([str(archive)], stdin_text=answer)

    assert code == 0, out + err
    assert "nothing was moved" in out.lower()
    assert "Moved:" not in out
    assert _snapshot(archive) == before


def test_ctrl_c_before_approval_cancels_exit_0_without_writes(tmp_path):
    archive = tmp_path / "archive"
    _empty(archive, "Alice_240601_120000.mp4")
    before = _snapshot(archive)

    class InterruptingInput:
        def readline(self):
            raise KeyboardInterrupt()

    code, out, err = _run(
        [str(archive)], stdin=InterruptingInput(), interactive=True
    )

    assert code == 0, out + err
    assert "nothing was moved" in out.lower()
    assert _snapshot(archive) == before


def test_preview_blocked_empty_and_noninteractive_never_ask_or_move(tmp_path):
    archive = tmp_path / "archive"
    _empty(archive, "Alice_240601_120000.mp4")
    before = _snapshot(archive)

    code, out, _ = _run(
        ["--preview", str(archive)], stdin_text="MOVE\n", interactive=True
    )
    assert code == 0
    assert move_prompt(1) not in out
    assert _snapshot(archive) == before

    # Ordinary noninteractive pending work: exit 1, no prompt, no move.
    code, out, _ = _run(
        [str(archive)], stdin_text="MOVE\n", interactive=False
    )
    assert code == 1
    assert move_prompt(1) not in out
    assert "nothing was moved" in out.lower()
    assert _snapshot(archive) == before

    # Empty work: exit 0, no prompt.
    empty = tmp_path / "empty"
    empty.mkdir()
    (empty / "notes.txt").write_text("x", encoding="utf-8")
    code, out, _ = _run(
        [str(empty)], stdin_text="MOVE\n", interactive=True
    )
    assert code == 0
    assert move_prompt(0) not in out
    assert _snapshot(empty) == ["notes.txt"]

    # Blocked plan: exit 1, no prompt even with MOVE typed.
    blocked = tmp_path / "blocked"
    _empty(
        blocked,
        "Alice_240601_120000.mp4",
        "Recordings-20240601/Alice/Alice_240601_120000.mp4",
    )
    blocked_before = _snapshot(blocked)
    code, out, _ = _run(
        [str(blocked)], stdin_text="MOVE\n", interactive=True
    )
    assert code == 1
    assert move_prompt(1) not in out
    assert _snapshot(blocked) == blocked_before


def test_serial_order_stable_usernames_newest_first_within_person(tmp_path):
    archive = tmp_path / "archive"
    _empty(
        archive,
        "Alice_240601_100000.mp4",
        "Alice_240601_120000.mp4",
        "bob_240601_110000.mp4",
        "bob_240601_130000.mp4",
        "Carol_240601_090000.mp4",
    )
    renamer = RecordingRenamer()
    code, out, err = _run(
        [str(archive)], stdin_text="MOVE\n", renamer=renamer
    )
    assert code == 0, out + err
    assert [os.path.basename(source) for source, _ in renamer.calls] == [
        "Alice_240601_120000.mp4",
        "Alice_240601_100000.mp4",
        "bob_240601_130000.mp4",
        "bob_240601_110000.mp4",
        "Carol_240601_090000.mp4",
    ]


def test_move_order_function_groups_users_and_reverses_each_users_plan(tmp_path):
    archive = tmp_path / "archive"
    _empty(
        archive,
        "Alice_240601_100000.mp4",
        "Alice_240601_120000.mp4",
        "Bob_240601_110000.mp4",
    )
    from core.legacy_plan import build_plan
    from core.legacy_scan import scan_archive, validate_source_folder

    source_root, source_obs = validate_source_folder(str(archive))
    scan = scan_archive(source_root, source_obs)
    plan = build_plan(
        source_root=source_root,
        output_root=source_root,
        gap_minutes=360,
        candidates=scan.candidates,
        exclusions=scan.exclusions,
        source_root_observation=source_obs,
        output_root_observation=source_obs,
    )
    assert [clip.filename for clip in move_order(plan)] == [
        "Alice_240601_120000.mp4",
        "Alice_240601_100000.mp4",
        "Bob_240601_110000.mp4",
    ]


def test_busy_shared_move_lock_refuses_apply_without_writes(tmp_path):
    archive = tmp_path / "archive"
    _empty(archive, "Alice_240601_120000.mp4")
    before = _snapshot(archive)

    held = WindowsMoveLock()
    held.acquire()
    try:
        code, out, err = _run(
            [str(archive)],
            stdin_text="MOVE\n",
            lock_factory=WindowsMoveLock,
        )
    finally:
        held.release()
    assert code == 1, out + err
    assert "lock" in out.lower()
    assert "Moved: 0 clip(s). Pending: 1 clip(s)." in out
    assert _snapshot(archive) == before

    # Once released, the same lock is acquirable and apply works.
    code, out, err = _run([str(archive)], stdin_text="MOVE\n")
    assert code == 0, out + err
    assert (archive / "Recordings-20240601" / "Alice" / "Alice_240601_120000.mp4").exists()
    check = WindowsMoveLock()
    check.acquire()
    check.release()


def test_unavailable_lock_refuses_apply_without_writes(tmp_path):
    archive = tmp_path / "archive"
    _empty(archive, "Alice_240601_120000.mp4")
    before = _snapshot(archive)

    def broken_lock():
        raise MoveLockUnavailable("lock service unavailable")

    code, out, err = _run(
        [str(archive)], stdin_text="MOVE\n", lock_factory=broken_lock
    )
    assert code == 1, out + err
    assert "lock" in out.lower()
    assert "Moved: 0 clip(s). Pending: 1 clip(s)." in out
    assert _snapshot(archive) == before


def test_apply_waits_for_fifteen_second_source_observation_gap(tmp_path):
    archive = tmp_path / "archive"
    _empty(archive, "Alice_240601_120000.mp4")
    clock = FakeClock(now=500.0)
    code, out, err = _run(
        [str(archive)], stdin_text="MOVE\n", clock=clock
    )
    assert code == 0, out + err
    assert clock.sleeps == [15.0]


def test_review_time_counts_towards_fifteen_second_gap(tmp_path):
    archive = tmp_path / "archive"
    _empty(archive, "Alice_240601_120000.mp4")
    clock = FakeClock(now=500.0)

    def review_takes_20_seconds():
        clock.now += 20.0

    stdin = _AdvancingStdin("MOVE\n", on_read=review_takes_20_seconds)
    code, out, err = _run(
        [str(archive)], stdin=stdin, interactive=True, clock=clock
    )
    assert code == 0, out + err
    assert clock.sleeps == []


def test_source_metadata_change_after_preview_invalidates_approval(tmp_path):
    archive = tmp_path / "archive"
    _empty(archive, "Alice_240601_120000.mp4")
    source = archive / "Alice_240601_120000.mp4"

    def mutate():
        source.write_bytes(b"changed")

    lock = FakeLock(on_acquire=mutate)
    before = _snapshot(archive)
    code, out, err = _run(
        [str(archive)],
        stdin_text="MOVE\n",
        lock_factory=lambda: lock,
    )
    assert code == 1, out + err
    assert lock.acquired and lock.released
    assert "changed" in out
    assert "source file details" in out
    assert "metadata (identity" not in out
    assert "fresh preview" in out
    assert str(source) in out
    assert "Moved: 0 clip(s). Pending: 1 clip(s)." in out
    assert _snapshot(archive) == before
    assert not (archive / "Recordings-20240601").exists()


def test_new_eligible_source_clip_after_preview_is_not_moved_under_old_approval(
    tmp_path,
):
    archive = tmp_path / "archive"
    _empty(archive, "Alice_240601_120000.mp4")

    def add_new():
        (archive / "Bob_240601_120000.mp4").write_bytes(b"")

    lock = FakeLock(on_acquire=add_new)
    code, out, err = _run(
        [str(archive)],
        stdin_text="MOVE\n",
        lock_factory=lambda: lock,
    )
    assert code == 1, out + err
    assert str(archive / "Bob_240601_120000.mp4") in out
    assert "fresh preview" in out
    # The reviewed independent work still moves; the new Clip needs its own
    # reviewed approval and stays in place.
    assert (
        archive / "Recordings-20240601" / "Alice" / "Alice_240601_120000.mp4"
    ).exists()
    assert not (archive / "Alice_240601_120000.mp4").exists()
    assert (archive / "Bob_240601_120000.mp4").exists()
    assert not (archive / "Recordings-20240601" / "Bob").exists()


def test_source_folder_identity_change_after_preview_invalidates_approval(tmp_path):
    archive = tmp_path / "archive"
    _empty(archive, "Alice_240601_120000.mp4")
    old = tmp_path / "archive_old"

    def swap_root():
        archive.rename(old)
        archive.mkdir()
        (archive / "Alice_240601_120000.mp4").write_bytes(b"")

    lock = FakeLock(on_acquire=swap_root)
    code, out, err = _run(
        [str(archive)],
        stdin_text="MOVE\n",
        lock_factory=lambda: lock,
    )
    assert code == 1, out + err
    assert "identity" in out or "changed" in out
    assert not any(path.startswith("Recordings-") for path in _snapshot(archive))


def test_existing_destination_directory_identity_change_is_stale(tmp_path):
    archive = tmp_path / "archive"
    _empty(
        archive,
        "Alice_240601_120000.mp4",
        "Recordings-20240601/Alice/keep.txt",
    )
    day = archive / "Recordings-20240601"
    old_day = archive / "old_day"

    def replace_day():
        day.rename(old_day)
        (archive / "Recordings-20240601" / "Alice").mkdir(parents=True)

    lock = FakeLock(on_acquire=replace_day)
    code, out, err = _run(
        [str(archive)],
        stdin_text="MOVE\n",
        lock_factory=lambda: lock,
    )
    assert code == 1, out + err
    assert str(archive / "Recordings-20240601") in out
    assert "fresh preview" in out
    assert (archive / "Alice_240601_120000.mp4").exists()


def test_target_that_appears_after_preview_invalidates_approval(tmp_path):
    archive = tmp_path / "archive"
    _empty(archive, "Alice_240601_120000.mp4")
    target = archive / "Recordings-20240601" / "Alice" / "Alice_240601_120000.mp4"

    def appear():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"")

    lock = FakeLock(on_acquire=appear)
    code, out, err = _run(
        [str(archive)],
        stdin_text="MOVE\n",
        lock_factory=lambda: lock,
    )
    assert code == 1, out + err
    assert "fresh preview" in out
    assert "Moved: 0 clip(s). Pending: 1 clip(s)." in out
    assert (archive / "Alice_240601_120000.mp4").exists()
    assert target.exists()


def test_raced_target_after_final_check_is_refused_atomically(tmp_path):
    archive = tmp_path / "archive"
    _empty(archive, "Alice_240601_120000.mp4")
    target = archive / "Recordings-20240601" / "Alice" / "Alice_240601_120000.mp4"
    renamer = RacingRenamer(target, payload=b"raced target")

    code, out, err = _run(
        [str(archive)], stdin_text="MOVE\n", renamer=renamer
    )
    assert code == 1, out + err
    assert "occupied" in out
    assert "atomic rename refused" not in out
    assert "was not overwritten" in out
    assert "Moved: 0 clip(s). Pending: 1 clip(s)." in out
    assert str(archive / "Alice_240601_120000.mp4") in out
    assert (archive / "Alice_240601_120000.mp4").exists()
    assert target.read_bytes() == b"raced target"


def test_target_appearing_before_immediate_pre_move_recheck_stops_batch(tmp_path):
    archive = tmp_path / "archive"
    _empty(
        archive,
        "Alice_240601_100000.mp4",
        "Alice_240601_120000.mp4",
        "Recordings-20240601/Alice/keep.txt",
    )
    target = archive / "Recordings-20240601" / "Alice" / "Alice_240601_120000.mp4"

    def race(clip):
        if clip.filename == "Alice_240601_120000.mp4":
            target.write_bytes(b"new target")

    code, out, err = _run(
        [str(archive)],
        stdin_text="MOVE\n",
        before_move=race,
    )
    assert code == 1, out + err
    assert "occupied" in out
    assert "Moved: 0 clip(s). Pending: 2 clip(s)." in out
    assert target.read_bytes() == b"new target"
    assert (archive / "Alice_240601_120000.mp4").exists()
    assert (archive / "Alice_240601_100000.mp4").exists()


def test_failure_after_newest_overnight_clip_keeps_it_and_retry_preserves_dates(
    tmp_path,
):
    archive = tmp_path / "archive"
    _empty(
        archive,
        "Alice_240601_235000.mp4",
        "Alice_240602_003000.mp4",
        "Alice_240602_020000.mp4",
    )
    day = archive / "Recordings-20240601" / "Alice"
    renamer = RecordingRenamer(fail_on=2)

    code, out, err = _run(
        [str(archive)], stdin_text="MOVE\n", renamer=renamer
    )
    assert code == 1, out + err
    assert "Moved: 1 clip(s). Pending: 2 clip(s)." in out
    assert "permission" in out.lower() or "refused" in out.lower()
    assert str(archive / "Alice_240602_003000.mp4") in out
    # Newest Clip (02:00) moved first and stands; older two remain.
    assert (day / "Alice_240602_020000.mp4").exists()
    assert (archive / "Alice_240601_235000.mp4").exists()
    assert (archive / "Alice_240602_003000.mp4").exists()

    # Fresh preview with the same options preserves the oldest-first dates.
    code_preview, preview, _ = _run(
        ["--preview", str(archive)], interactive=False
    )
    assert code_preview == 0
    assert "2 clip" in preview
    assert "2024-06-01" in preview

    code_retry, retry_out, _ = _run(
        [str(archive)], stdin_text="MOVE\n"
    )
    assert code_retry == 0, retry_out
    assert "Moved: 2 clip(s). Pending: 0 clip(s)." in retry_out
    assert (day / "Alice_240601_235000.mp4").exists()
    assert (day / "Alice_240602_003000.mp4").exists()
    assert (day / "Alice_240602_020000.mp4").exists()
    assert not (archive / "Recordings-20240602").exists()

    # Repeat after success: nothing eligible remains.
    code_repeat, repeat_out, _ = _run(
        [str(archive)], stdin_text="MOVE\n", interactive=True
    )
    assert code_repeat == 0, repeat_out
    assert "No eligible legacy Clips" in repeat_out
    assert "nothing was moved" in repeat_out.lower()
    assert move_prompt(0) not in repeat_out


def test_occupied_target_for_remaining_clip_blocks_retry_never_counts_as_moved(
    tmp_path,
):
    archive = tmp_path / "archive"
    _empty(
        archive,
        "Alice_240601_235000.mp4",
        "Alice_240602_003000.mp4",
    )
    day = archive / "Recordings-20240601" / "Alice"
    renamer = RecordingRenamer(fail_on=2)
    code, _, _ = _run([str(archive)], stdin_text="MOVE\n", renamer=renamer)
    assert code == 1
    assert (day / "Alice_240602_003000.mp4").exists()
    # An occupied target for the oldest remaining Clip must block, not be
    # treated as proof that it was already moved.
    (day / "Alice_240601_235000.mp4").write_bytes(b"")

    code_preview, preview, _ = _run(
        ["--preview", str(archive)], interactive=False
    )
    assert code_preview == 1
    assert "Blocked" in preview
    assert str(day / "Alice_240601_235000.mp4") in preview

    code, out, _ = _run([str(archive)], stdin_text="MOVE\n")
    assert code == 1
    assert move_prompt(1) not in out
    assert (archive / "Alice_240601_235000.mp4").exists()


def test_interruption_after_rename_finished_is_confirmed_by_metadata(tmp_path):
    archive = tmp_path / "archive"
    _empty(archive, "Alice_240601_120000.mp4")
    renamer = RecordingRenamer(interrupt_on=1, interrupt_after=True)
    code, out, err = _run(
        [str(archive)], stdin_text="MOVE\n", renamer=renamer
    )
    assert code == 1, out + err
    assert "Moved: 1 clip(s). Pending: 0 clip(s)." in out
    assert "finished before the interruption" in out
    assert "uncertain" not in out.lower()
    target = archive / "Recordings-20240601" / "Alice" / "Alice_240601_120000.mp4"
    assert target.exists()
    assert not (archive / "Alice_240601_120000.mp4").exists()


def test_interruption_before_rename_confirms_clip_still_pending(tmp_path):
    archive = tmp_path / "archive"
    _empty(archive, "Alice_240601_120000.mp4")
    renamer = RecordingRenamer(interrupt_on=1, interrupt_after=False)
    code, out, err = _run(
        [str(archive)], stdin_text="MOVE\n", renamer=renamer
    )
    assert code == 1, out + err
    assert "Moved: 0 clip(s). Pending: 1 clip(s)." in out
    assert "did not happen" in out
    assert "uncertain" not in out.lower()
    assert (archive / "Alice_240601_120000.mp4").exists()
    target = archive / "Recordings-20240601" / "Alice" / "Alice_240601_120000.mp4"
    assert not target.exists()


def test_unconfirmed_interrupted_rename_reports_uncertain(tmp_path):
    archive = tmp_path / "archive"
    _empty(archive, "Alice_240601_120000.mp4")
    target = archive / "Recordings-20240601" / "Alice" / "Alice_240601_120000.mp4"

    class UncertainRenamer:
        def rename(self, source, destination):
            Path(destination).write_bytes(b"different identity")
            raise KeyboardInterrupt()

    code, out, err = _run(
        [str(archive)],
        stdin_text="MOVE\n",
        renamer=UncertainRenamer(),
    )
    assert code == 1, out + err
    assert "uncertain" in out.lower()
    assert "Moved: 0 clip(s). Pending: 1 clip(s)." in out
    assert (archive / "Alice_240601_120000.mp4").exists()
    assert target.read_bytes() == b"different identity"


def test_interruption_between_moves_leaves_completed_moves_in_place(tmp_path):
    archive = tmp_path / "archive"
    _empty(
        archive,
        "Alice_240601_100000.mp4",
        "Alice_240601_120000.mp4",
    )
    renamer = RecordingRenamer(
        interrupt_on=1, interrupt_after=True
    )
    # First clip completes and raises interrupt; oldest stays behind.
    code, out, err = _run(
        [str(archive)], stdin_text="MOVE\n", renamer=renamer
    )
    assert code == 1, out + err
    assert "Moved: 1 clip(s). Pending: 1 clip(s)." in out
    day = archive / "Recordings-20240601" / "Alice"
    assert (day / "Alice_240601_120000.mp4").exists()
    assert (archive / "Alice_240601_100000.mp4").exists()


def test_person_folder_mode_applies_to_explicit_output_root_and_keeps_unicode(
    tmp_path,
):
    name = "Ana_Maria_🎥_日本 語"
    archive = tmp_path / "archive"
    person = archive / name
    _empty(person, f"{name}_240601_120000.mp4")
    out = tmp_path / "Out"
    out.mkdir()
    other = archive / "Bob"
    _empty(other, "Bob_240601_120000.mp4")

    code, text, err = _run(
        [
            "--person-folder",
            str(person),
            "--output-root",
            str(out),
        ],
        stdin_text="MOVE\n",
    )
    assert code == 0, text + err
    expected = out / "Recordings-20240601" / name / f"{name}_240601_120000.mp4"
    assert expected.exists()
    assert (other / "Bob_240601_120000.mp4").exists()
    assert (person / f"{name}_240601_120000.mp4").exists() is False


def test_output_root_spelling_change_after_revalidation_stops_before_move(tmp_path):
    archive = tmp_path / "archive"
    _empty(archive, "Alice_240601_120000.mp4")
    moved_name = tmp_path / "archive_moved"

    def respell(clip):
        archive.rename(moved_name)
        moved_name.rename(tmp_path / "ARCHIVE")

    code, out, err = _run(
        [str(archive)],
        stdin_text="MOVE\n",
        before_move=respell,
    )
    assert code == 1, out + err
    assert "spelled" in out.lower()
    assert "fresh preview" in out
    assert "Moved: 0 clip(s). Pending: 1 clip(s)." in out
    assert not (tmp_path / "ARCHIVE" / "Recordings-20240601").exists()
    assert (tmp_path / "ARCHIVE" / "Alice_240601_120000.mp4").exists()


def test_apply_stops_when_destination_folder_appears_not_created_by_sorter(
    tmp_path,
):
    archive = tmp_path / "archive"
    _empty(archive, "Alice_240601_120000.mp4")
    day = archive / "Recordings-20240601"

    # Appears between revalidation and the per-move preparation.
    def appear(clip):
        (day / "Alice").mkdir(parents=True)

    code, out, err = _run(
        [str(archive)],
        stdin_text="MOVE\n",
        before_move=appear,
    )
    assert code == 1, out + err
    assert "appeared" in out or "new destination" in out
    assert "Moved: 0 clip(s). Pending: 1 clip(s)." in out
    assert (archive / "Alice_240601_120000.mp4").exists()


def test_interruption_during_apply_before_move_releases_lock(tmp_path):
    archive = tmp_path / "archive"
    _empty(
        archive,
        "Alice_240601_100000.mp4",
        "Alice_240601_120000.mp4",
    )

    def interrupt(clip):
        raise KeyboardInterrupt()

    lock = FakeLock()
    code, out, err = _run(
        [str(archive)],
        stdin_text="MOVE\n",
        lock_factory=lambda: lock,
        before_move=interrupt,
    )
    assert code == 1, out + err
    assert lock.acquired and lock.released
    assert "Moved: 0 clip(s). Pending: 2 clip(s)." in out
    assert "interrupted" in out.lower()
    assert (archive / "Alice_240601_100000.mp4").exists()
    assert (archive / "Alice_240601_120000.mp4").exists()


def test_archive_mode_recycles_only_emptied_child_person_folders_after_success(
    tmp_path,
):
    archive = tmp_path / "archive"
    _empty(
        archive,
        "Alice_240601_120000.mp4",
        "Alice/Alice_240601_130000.mp4",
        "Bob/Bob_240601_140000.mp4",
    )
    recycled = []

    def fake_recycle(path):
        recycled.append(path)
        os.rmdir(path)

    code, out, err = _run(
        [str(archive)],
        stdin_text="MOVE\n",
        recycle_folder=fake_recycle,
    )
    assert code == 0, out + err
    assert sorted(recycled) == sorted(
        [str(archive / "Alice"), str(archive / "Bob")]
    )
    assert archive.exists()
    assert not (archive / "Alice").exists()
    assert not (archive / "Bob").exists()
    assert "Sent folder to recycle bin:" in out


def test_single_person_mode_recycles_the_original_person_folder_after_success(
    tmp_path,
):
    name = "Ana_Maria_🎥_日本 語"
    archive = tmp_path / "archive"
    person = archive / name
    _empty(person, f"{name}_240601_120000.mp4")
    out_root = tmp_path / "Out"
    out_root.mkdir()
    recycled = []

    def fake_recycle(path):
        recycled.append(path)
        os.rmdir(path)

    code, out, err = _run(
        [
            "--person-folder",
            str(person),
            "--output-root",
            str(out_root),
        ],
        stdin_text="MOVE\n",
        recycle_folder=fake_recycle,
    )
    assert code == 0, out + err
    assert recycled == [str(person)]
    assert not person.exists()
    assert archive.exists()


def test_partial_move_recycles_only_proved_empty_folders_and_keeps_pending(tmp_path):
    archive = tmp_path / "archive"
    _empty(
        archive,
        "Alice/Alice_240601_120000.mp4",
        "Bob/Bob_240601_120000.mp4",
    )
    renamer = RecordingRenamer(fail_on=2)
    recycled = []

    def fake_recycle(path):
        recycled.append(path)
        os.rmdir(path)

    code, out, err = _run(
        [str(archive)],
        stdin_text="MOVE\n",
        renamer=renamer,
        recycle_folder=fake_recycle,
    )
    assert code == 1, out + err
    assert recycled == [str(archive / "Alice")]
    assert not (archive / "Alice").exists()
    assert (archive / "Bob").exists()
    assert (archive / "Bob" / "Bob_240601_120000.mp4").exists()
    assert "left in place because it still has files inside" in out
    assert str(archive / "Bob") in out
    assert "Partial" in out
    assert "not an all-clear" in out


def test_person_folder_with_leftover_file_is_not_recycled_and_is_reported(
    tmp_path,
):
    archive = tmp_path / "archive"
    _empty(
        archive,
        "Alice/Alice_240601_120000.mp4",
        "Alice/note.txt",
    )
    recycled = []

    code, out, err = _run(
        [str(archive)],
        stdin_text="MOVE\n",
        recycle_folder=recycled.append,
    )
    assert code == 0, out + err
    assert recycled == []
    assert (archive / "Alice" / "note.txt").exists()
    assert "left in place because it still has files inside" in out


def test_recycle_failure_is_reported_and_completed_moves_stay(tmp_path):
    archive = tmp_path / "archive"
    _empty(archive, "Alice/Alice_240601_120000.mp4")

    def failing_recycle(path):
        raise OSError("recycle bin refused")

    code, out, err = _run(
        [str(archive)],
        stdin_text="MOVE\n",
        recycle_folder=failing_recycle,
    )
    assert code == 0, out + err
    assert (archive / "Recordings-20240601" / "Alice" / "Alice_240601_120000.mp4").exists()
    assert "Could not send the original folder to the recycle bin" in out
    assert "recycle bin refused" in out


def test_named_clip_with_different_prefix_in_folder_stays_and_is_reported(
    tmp_path,
):
    archive = tmp_path / "archive"
    _empty(archive, "Alice/Bob_20240601_120000.mp4")
    recycled = []

    def fake_recycle(path):
        recycled.append(path)
        os.rmdir(path)

    code, out, err = _run(
        [str(archive)],
        stdin_text="MOVE\n",
        recycle_folder=fake_recycle,
    )
    assert code == 0, out + err
    assert "username 'Bob' does not match folder 'Alice': 1" in out
    expected = (
        archive / "Recordings-20240601" / "Alice" / "Bob_20240601_120000.mp4"
    )
    assert not expected.exists()
    assert (archive / "Alice" / "Bob_20240601_120000.mp4").exists()
    assert recycled == []


def test_preview_and_cancel_never_recycle_person_folders(tmp_path):
    archive = tmp_path / "archive"
    _empty(archive, "Alice/Alice_240601_120000.mp4")
    recycled = []

    preview_code, preview_out, _ = _run(
        [str(archive), "--preview"],
        recycle_folder=recycled.append,
    )
    cancel_code, cancel_out, _ = _run(
        [str(archive)],
        stdin_text="no\n",
        recycle_folder=recycled.append,
    )
    assert preview_code == 0 and "nothing was moved" in preview_out
    assert cancel_code == 0 and "Cancelled" in cancel_out
    assert recycled == []
    assert (archive / "Alice" / "Alice_240601_120000.mp4").exists()
