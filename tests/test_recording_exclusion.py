"""Ticket 19-01: shared recording exclusion and the controlled finish.

All tests are deterministic and use disposable temp folders.  Recorder
children are fakes except the one small Windows handle-inheritance check, which
uses the running interpreter as a controlled harmless child and never records
media.
"""

import ctypes
import datetime
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

import daily_cleanup
import record_streams
from core import clip_normalizer, recording_exclusion
from core import recorder
from core.cleanup_engine import EXIT_COMPLETE, EXIT_STOPPED
from core.recording_claims import RecordingClaimBook
from core.stream_list import ListedStream
from core.streams_config import load_streams_settings
from test_cleanup_engine import FakeRecordingTool, note_lines, write_clip
from test_hardware_retry import (
    DAY_FOLDER_NAME,
    add_reencode_clip,
    day_file,
    make_engine,
    nv_h265,
)

DAY = datetime.date(2026, 1, 5)
MOMENT = datetime.datetime(2026, 1, 5, 23, 15)
GB = 1024 ** 3


@pytest.fixture(autouse=True)
def isolated_control_store(tmp_path_factory, tmp_path, monkeypatch):
    store = tmp_path_factory.mktemp("recording-control-store")
    monkeypatch.setenv(
        recording_exclusion.CONTROL_STORE_ENV,
        str(store),
    )
    monkeypatch.setattr(
        recording_exclusion, "_share_exposure_problem", lambda _path: ""
    )
    if tmp_path.is_dir():
        recording_exclusion.enroll_recording_root(str(tmp_path))
    log_path = tmp_path / "logs" / "cleanup.log"
    monkeypatch.setattr(daily_cleanup, "log_file_path", lambda: str(log_path))
    monkeypatch.setenv("CLEANUP_GATE", "off")
    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    root.handlers = []
    yield
    for handler in list(root.handlers):
        handler.close()
    root.handlers = saved_handlers
    root.setLevel(saved_level)


class FakeChild:
    def __init__(self, alive=True):
        self.stdin = None
        self.stderr = None
        self.alive = alive
        self.waits = []

    def poll(self):
        return None if self.alive else 0

    def wait(self, timeout=None):
        self.waits.append(timeout)
        if self.alive:
            raise subprocess.TimeoutExpired(cmd="recorder", timeout=timeout)
        return 0

    def terminate(self):
        self.alive = False

    def kill(self):
        self.alive = False

    def die(self):
        self.alive = False


class FakeSpawner:
    def __init__(self, *children, fail=False):
        self.children = list(children)
        self.calls = []
        self.fail = fail

    def __call__(self, command, **kwargs):
        self.calls.append({"command": list(command), "kwargs": dict(kwargs)})
        if self.fail:
            raise OSError("cannot spawn")
        if not self.children:
            raise AssertionError("unexpected extra recorder spawn")
        return self.children.pop(0)


def bind_recorder(monkeypatch, *children, fail=False):
    spawner = FakeSpawner(*children, fail=fail)
    monkeypatch.setattr(recorder.subprocess, "Popen", spawner)
    monkeypatch.setattr(recorder, "choose_live_start_index", lambda url: 0)
    monkeypatch.setattr(recorder, "create_child_job", lambda: None)
    monkeypatch.setattr(recorder, "_children_job", recorder._ChildrenJobForRun())
    return spawner


def recorder_for(tmp_path, username="Alice", clean="Alice", **overrides):
    values = dict(
        stream_url="http://example.test/live.m3u8",
        output_dir=str(tmp_path),
        clip_seconds=60,
        reconnect_seconds=0.0,
        ffmpeg_path="ffmpeg",
        folder_prefix="Clips",
        person_name=clean,
        clip_name_prefix=clean + "_",
        recording_day_rule=lambda _moment: DAY,
        stream_username=username,
        retry_limit=2,
    )
    values.update(overrides)
    return recorder.Recorder(recorder.RecorderSettings(**values))


def prepare_claimed_clip(tmp_path, *, username="Alice", clean="Alice"):
    tool = FakeRecordingTool()
    book = RecordingClaimBook(str(tmp_path), "Clips")
    prepared = book.prepare(DAY, username, clean)
    assert prepared.ok and prepared.claim is not None, prepared.reason
    folder = Path(prepared.claim.folder_path)
    clip_name = f"{clean}_260105_231500.mp4"
    reserved = book.reserve_clip(
        DAY, str(folder), clip_name, owner="original-owner", username=username
    )
    assert reserved.ok, reserved.reason
    source = write_clip(
        folder, clip_name, tool, frames=300, seconds=10.0, content=b"clip bytes"
    )
    tool.shapes[str(source)] = clip_normalizer.PictureShape(640, 480)
    return tool, book, prepared.claim, folder.parent, source


def ctypes_write_handle(path):
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    kernel32.CreateFileW.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    handle = kernel32.CreateFileW(
        str(path),
        0x40000000,  # GENERIC_WRITE
        0x7,  # share read/write/delete: only the new share-denying check sees it
        None,
        3,  # OPEN_EXISTING
        0x80,
        None,
    )
    assert handle not in (None, ctypes.c_void_p(-1).value), ctypes.get_last_error()
    return kernel32, handle


def test_historical_claim_and_reservation_finish_keeps_ownership(tmp_path):
    tool, book, original_claim, folder, source = prepare_claimed_clip(tmp_path)
    engine = make_engine(folder, tool, tool, [nv_h265()])

    result = engine.run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    final = folder / day_file("Alice")
    assert final.is_file()
    assert not source.exists()
    assert any(line.startswith("FIXED") for line in note_lines(folder))
    lookup = book.lookup(DAY, "Alice")
    assert lookup.status == "valid"
    assert lookup.claim == original_claim
    # Only the original recorder can reclaim its saved slot after the folder
    # was recycled; the claim updates only the new folder's physical identity.
    recreated = book.prepare(DAY, "Alice", "Alice")
    assert recreated.ok and recreated.claim is not None
    assert recreated.claim.username == original_claim.username
    assert recreated.claim.clean_name == original_claim.clean_name
    other = book.reserve_clip(
        DAY,
        str(folder / "Alice"),
        source.name,
        owner="another-owner",
        username="Bob",
    )
    assert other.ok is False
    same = book.reserve_clip(
        DAY,
        str(folder / "Alice"),
        source.name,
        owner="original-owner",
        username="Alice",
    )
    assert same.ok is True


def test_running_writer_blocks_finish_and_releases_after_confirmed_stop(
    tmp_path, monkeypatch
):
    tool, book, _claim, folder, source = prepare_claimed_clip(tmp_path)
    child = FakeChild()
    bind_recorder(monkeypatch, child)
    writer = recorder_for(tmp_path)
    assert writer.start(MOMENT) is True
    try:
        engine = make_engine(folder, tool, tool, [nv_h265()])
        blocked = engine.run()
        assert blocked.exit_code == EXIT_STOPPED
        assert source.is_file()
        assert not (folder / day_file("Alice")).exists()
        text = "\n".join(note_lines(folder))
        assert "recorder is starting or still writing" in text
        assert "claimed for recording" not in text
        assert "reserved Clip slot" not in text
    finally:
        writer.stop()

    retry = make_engine(folder, tool, tool, [nv_h265()])
    finished = retry.run()
    assert finished.exit_code == EXIT_COMPLETE, finished.reason
    assert (folder / day_file("Alice")).is_file()
    assert not source.exists()


def test_unrelated_recorder_does_not_block_the_group_finish(
    tmp_path, monkeypatch
):
    tool, _book, _claim, folder, source = prepare_claimed_clip(tmp_path)
    child = FakeChild()
    bind_recorder(monkeypatch, child)
    bob = recorder_for(tmp_path, username="Bob", clean="Bob")
    assert bob.start(MOMENT) is True
    try:
        engine = make_engine(folder, tool, tool, [nv_h265()])
        result = engine.run()
        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert (folder / day_file("Alice")).is_file()
        assert not source.exists()
        assert bob.is_running() is True
    finally:
        bob.stop()


def test_open_input_writer_blocks_finish_then_allows_it(tmp_path):
    tool, _book, _claim, folder, source = prepare_claimed_clip(tmp_path)
    kernel32, handle = ctypes_write_handle(source)
    try:
        engine = make_engine(folder, tool, tool, [nv_h265()])
        blocked = engine.run()
        assert blocked.exit_code == EXIT_STOPPED
        assert source.is_file()
        assert not (folder / day_file("Alice")).exists()
        text = "\n".join(note_lines(folder))
        assert "input Clip is still open for writing" in text
    finally:
        kernel32.CloseHandle(handle)

    retry = make_engine(folder, tool, tool, [nv_h265()])
    finished = retry.run()
    assert finished.exit_code == EXIT_COMPLETE, finished.reason
    assert (folder / day_file("Alice")).is_file()
    assert not source.exists()


def test_conflicting_recorder_starting_at_proof_defers_and_cleanup_wins(
    tmp_path, monkeypatch
):
    tool, book, original_claim, folder, source = prepare_claimed_clip(tmp_path)
    spawner = bind_recorder(monkeypatch, FakeChild())
    started = {}
    real_frozen_problem = __import__(
        "core.hardware_run", fromlist=["_frozen_problem"]
    )._frozen_problem

    def frozen_then_try_writer(freeze, staged_path):
        if "writer" not in started:
            writer = recorder_for(tmp_path)
            started["writer"] = writer
            started["result"] = writer.start(MOMENT)
        return real_frozen_problem(freeze, staged_path)

    import core.hardware_run as hardware_run

    monkeypatch.setattr(hardware_run, "_frozen_problem", frozen_then_try_writer)
    engine = make_engine(folder, tool, tool, [nv_h265()])
    result = engine.run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert started["result"] is False
    assert started["writer"].last_launch_held is True
    assert spawner.calls == []
    assert (folder / day_file("Alice")).is_file()
    assert not source.exists()
    assert book.lookup(DAY, "Alice").claim == original_claim
    # No new reservation was taken for the deferred attempt.
    reservations = list((tmp_path / ".list_recorder_claims").rglob("clips/*.json"))
    assert len(reservations) == 1


def test_recorder_admission_conflict_does_not_prepare_or_reserve(tmp_path, monkeypatch):
    book = RecordingClaimBook(str(tmp_path), "Clips")
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    scope = recording_exclusion.acquire_finish_scope(
        str(day_folder), "Alice", [], include_person_folder=False
    )
    spawner = bind_recorder(monkeypatch, FakeChild())
    try:
        writer = recorder_for(tmp_path)
        assert writer.start(MOMENT) is False
        assert writer.last_launch_held is True
        assert book.lookup(DAY, "Alice").status == "missing"
        assert not (day_folder / "Alice").exists()
        assert spawner.calls == []
        assert list((tmp_path / ".list_recorder_claims").rglob("clips/*.json")) == []
    finally:
        scope.release()

    assert writer.start(MOMENT) is True
    assert len(spawner.calls) == 1
    writer.stop()


def test_spawn_failure_releases_recorder_holds(tmp_path, monkeypatch):
    book = RecordingClaimBook(str(tmp_path), "Clips")
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    bind_recorder(monkeypatch, fail=True)
    writer = recorder_for(tmp_path)
    assert writer.start(MOMENT) is False
    # The failed spawn left its durable reservation, but no live exclusion hold.
    scope = recording_exclusion.acquire_finish_scope(
        str(day_folder), "Alice", [], include_person_folder=True
    )
    scope.release()
    assert book.lookup(DAY, "Alice").status == "valid"


def test_reconnect_releases_after_exit_and_reacquires_on_launch(
    tmp_path, monkeypatch
):
    tool, _book, _claim, folder, source = prepare_claimed_clip(tmp_path)
    first, second = FakeChild(), FakeChild()
    bind_recorder(monkeypatch, first, second)
    writer = recorder_for(tmp_path, reconnect_seconds=0.0)
    assert writer.start(MOMENT) is True
    first.die()

    # As long as the launcher has not confirmed the exit, its hold remains.
    scope = None
    with pytest.raises(recording_exclusion.RecordingExclusionBusy):
        recording_exclusion.acquire_finish_scope(
            str(folder), "Alice", [], include_person_folder=True
        )

    writer.supervise(datetime.datetime(2026, 1, 5, 23, 16))
    # Confirmed exit released the old hold while waiting to reconnect.
    scope = recording_exclusion.acquire_finish_scope(
        str(folder), "Alice", [], include_person_folder=True
    )
    scope.release()

    writer.supervise(datetime.datetime(2026, 1, 5, 23, 16))
    assert writer.is_running() is True
    with pytest.raises(recording_exclusion.RecordingExclusionBusy):
        recording_exclusion.acquire_finish_scope(
            str(folder), "Alice", [], include_person_folder=True
        )
    writer.stop()


def test_reconnect_conflict_defers_without_charging_failure_or_new_name(
    tmp_path, monkeypatch
):
    book = RecordingClaimBook(str(tmp_path), "Clips")
    first, second = FakeChild(), FakeChild()
    spawner = bind_recorder(monkeypatch, first, second)
    writer = recorder_for(tmp_path, reconnect_seconds=0.0)
    assert writer.start(MOMENT) is True
    reservations_after_start = list(
        (tmp_path / ".list_recorder_claims").rglob("clips/*.json")
    )
    first.die()
    writer.supervise(MOMENT + datetime.timedelta(seconds=1))
    day_folder = tmp_path / DAY_FOLDER_NAME
    scope = recording_exclusion.acquire_finish_scope(
        str(day_folder), "Alice", [], include_person_folder=True
    )
    try:
        writer.supervise(MOMENT + datetime.timedelta(seconds=2))
        assert writer.last_launch_held is True
        assert writer._failed_attempts == 0
        assert len(spawner.calls) == 1
        assert [
            claim
            for claim in (tmp_path / ".list_recorder_claims").rglob("*.json")
        ]
        assert (
            list((tmp_path / ".list_recorder_claims").rglob("clips/*.json"))
            == reservations_after_start
        )
    finally:
        scope.release()

    writer.supervise(MOMENT + datetime.timedelta(seconds=2))
    assert writer.is_running() is True
    assert len(spawner.calls) == 2
    assert book.lookup(DAY, "Alice").status == "valid"
    writer.stop()


def test_rollover_conflict_defers_and_keeps_old_child_running(tmp_path, monkeypatch):
    monday = datetime.date(2024, 1, 1)
    tuesday = datetime.date(2024, 1, 2)
    rule = {"day": monday}

    def day_rule(_moment):
        return rule["day"]

    first, second = FakeChild(), FakeChild()
    spawner = bind_recorder(monkeypatch, first, second)
    writer = recorder_for(
        tmp_path,
        recording_day_rule=day_rule,
        reconnect_seconds=0.0,
    )
    assert writer.start(datetime.datetime(2024, 1, 1, 23, 40)) is True
    tuesday_day = tmp_path / "Clips-20240102"
    tuesday_day.mkdir()
    scope = recording_exclusion.acquire_finish_scope(
        str(tuesday_day), "Alice", [], include_person_folder=False
    )
    rule["day"] = tuesday
    try:
        assert (
            writer.begin_new_day_if_needed(datetime.datetime(2024, 1, 2, 0, 5))
            is False
        )
        assert writer.last_launch_held is True
        assert writer.is_running() is True
        assert writer._recording_day == monday
        assert len(spawner.calls) == 1
        assert not (tuesday_day / "Alice").exists()
    finally:
        scope.release()

    assert (
        writer.begin_new_day_if_needed(datetime.datetime(2024, 1, 2, 0, 5))
        is True
    )
    assert writer._recording_day == tuesday
    assert len(spawner.calls) == 2
    writer.stop()


def test_failed_partial_acquisition_releases_every_hold(tmp_path):
    day_folder = tmp_path / DAY_FOLDER_NAME
    (day_folder / "A").mkdir(parents=True)
    (day_folder / "B").mkdir(parents=True)
    clip_a = day_folder / "A" / "Alice_260105_231500.mp4"
    clip_b = day_folder / "B" / "Bob_260105_231500.mp4"
    clip_a.write_bytes(b"a")
    clip_b.write_bytes(b"b")
    day_identity = recording_exclusion.folder_identity(day_folder)
    folder_b_identity = recording_exclusion.folder_identity(day_folder / "B")

    blocker = recording_exclusion._open_lock(
        recording_exclusion._folder_key(folder_b_identity),
        recording_exclusion._EXCLUSIVE,
    )
    bindings = [
        type("Binding", (), {"relative_path": "A/" + clip_a.name})(),
        type("Binding", (), {"relative_path": "B/" + clip_b.name})(),
    ]
    try:
        with pytest.raises(recording_exclusion.RecordingExclusionBusy):
            recording_exclusion.acquire_finish_scope(
                str(day_folder), "Alice", bindings
            )
        # The group and both folder locks attempted before the conflict are free.
        for key in (
            recording_exclusion._group_key(day_identity, "Alice"),
            recording_exclusion._folder_key(
                recording_exclusion.folder_identity(day_folder / "A")
            ),
        ):
            probe = recording_exclusion._open_lock(
                key, recording_exclusion._EXCLUSIVE
            )
            probe.release()
    finally:
        blocker.release()

    scope = recording_exclusion.acquire_finish_scope(
        str(day_folder), "Alice", bindings
    )
    scope.release()


def test_folder_alias_conflicts_and_case_sensitive_siblings_are_distinct(tmp_path):
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    enabled = subprocess.run(
        ["fsutil", "file", "setCaseSensitiveInfo", str(day_folder), "enable"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    case_sensitive = enabled.returncode == 0
    (day_folder / "Alice").mkdir()
    day_identity = recording_exclusion.folder_identity(day_folder)
    alias = day_folder / "Alice" / ".." / "Alice"
    assert recording_exclusion.folder_identity(alias).key() == (
        recording_exclusion._require_local_identity(
            str(day_folder / "Alice")
        ).key()
    )

    first = recording_exclusion._open_lock(
        recording_exclusion._folder_key(
            recording_exclusion._require_local_identity(str(day_folder / "Alice"))
        ),
        recording_exclusion._EXCLUSIVE,
    )
    try:
        with pytest.raises(recording_exclusion.RecordingExclusionBusy):
            recording_exclusion._open_lock(
                recording_exclusion._folder_key(
                    recording_exclusion._require_local_identity(str(alias))
                ),
                recording_exclusion._EXCLUSIVE,
            )
    finally:
        first.release()

    # Exact group names are not folded.
    group_a = recording_exclusion._open_lock(
        recording_exclusion._group_key(day_identity, "Alice"),
        recording_exclusion._EXCLUSIVE,
    )
    try:
        group_b = recording_exclusion._open_lock(
            recording_exclusion._group_key(day_identity, "alice"),
            recording_exclusion._EXCLUSIVE,
        )
        group_b.release()
    finally:
        group_a.release()

    if not case_sensitive:
        pytest.skip("Windows case-sensitive folders are not available here")
    # A separate physical sibling folder must get its own hold.
    (day_folder / "alice").mkdir()
    lower = recording_exclusion._require_local_identity(str(day_folder / "alice"))
    assert lower.key() != recording_exclusion._require_local_identity(
        str(day_folder / "Alice")
    ).key()


def test_child_inherits_only_the_writer_holds_until_actual_exit(tmp_path):
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    admission = recording_exclusion.acquire_writer_scope(
        str(tmp_path), "Clips", DAY, "Alice", create_day_folder=False
    )
    (day_folder / "Alice").mkdir()
    admission.add_folder(str(day_folder / "Alice"))
    child = None
    try:
        with admission.child_spawn_options() as options:
            child = subprocess.Popen(
                [sys.executable, "-c", "import sys; sys.stdin.readline()"],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **options,
            )
        # Parent closes its own copies; the running child still holds them.
        admission.release()
        admission = None
        with pytest.raises(recording_exclusion.RecordingExclusionBusy):
            recording_exclusion.acquire_writer_scope(
                str(tmp_path), "Clips", DAY, "Alice", create_day_folder=False
            )
        # An unrelated group in the same Day Folder still proceeds.
        other = recording_exclusion.acquire_writer_scope(
            str(tmp_path), "Clips", DAY, "Bob", create_day_folder=False
        )
        other.release()
        child.stdin.close()
        child.wait(timeout=10)
    finally:
        if child is not None and child.poll() is None:
            child.kill()
            child.wait(timeout=10)
        if admission is not None:
            admission.release()

    after = recording_exclusion.acquire_writer_scope(
        str(tmp_path), "Clips", DAY, "Alice", create_day_folder=False
    )
    after.release()


def test_uncertain_stop_keeps_the_writer_hold(tmp_path, monkeypatch):
    class StubbornChild:
        stdin = None
        stderr = None

        def poll(self):
            return None

        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired(cmd="recorder", timeout=timeout)

        def terminate(self):
            pass

        def kill(self):
            pass

    bind_recorder(monkeypatch, StubbornChild())
    writer = recorder_for(tmp_path)
    assert writer.start(MOMENT) is True
    writer.stop()
    with pytest.raises(recording_exclusion.RecordingExclusionBusy):
        recording_exclusion.acquire_writer_scope(
            str(tmp_path), "Clips", DAY, "Alice", create_day_folder=False
        )
    assert writer.start(MOMENT) is False
    assert writer.last_launch_held is True


def test_farm_defers_before_early_preparation_without_a_name_or_failure(
    tmp_path, monkeypatch, caplog
):
    book = RecordingClaimBook(str(tmp_path), "Clips")
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    scope = recording_exclusion.acquire_finish_scope(
        str(day_folder), "Alice", [], include_person_folder=False
    )
    bind_recorder(monkeypatch, FakeChild())
    settings = load_streams_settings(
        {
            "RECORDINGS_DIR": str(tmp_path),
            "FOLDER_PREFIX": "Clips",
            "STREAMS_DISK_WARN_GB": "10",
            "STREAMS_DISK_STOP_GB": "2",
        }
    )
    farm = record_streams.ListRecorderFarm(
        settings,
        recorder_factory=recorder.Recorder,
        free_space_bytes=lambda _folder: 50 * GB,
        recording_day_rule=lambda moment: DAY,
        claim_book=book,
    )
    try:
        caplog.set_level(logging.WARNING)
        farm.cycle(
            MOMENT,
            [ListedStream("Alice", "http://example.test/a.m3u8")],
        )
        assert book.lookup(DAY, "Alice").status == "missing"
        assert not (day_folder / "Alice").exists()
        assert farm._people == {}
        assert "waiting for a safe recording finish" in caplog.text
    finally:
        scope.release()

    farm.cycle(MOMENT, [ListedStream("Alice", "http://example.test/a.m3u8")])
    assert "Alice" in farm._people
    assert farm._people["Alice"].recorder.is_running() is True
    farm.stop_all()
    assert farm._people["Alice"].failed_starts == 0
