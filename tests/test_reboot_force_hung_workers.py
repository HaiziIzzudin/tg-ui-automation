"""Tests for ticket 11: bounded forced stop of hung owned workers.

No real process is terminated, no real Windows restart is requested, and no
real task, archive or desktop action happens. Clocks, process tables,
identities, termination and the restart runner are simulated.
"""

import datetime
import logging
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import main
from core import handoff
from core import recording_identity
from core.recorder import Recorder, RecorderSettings
from core.recording_claims import RecordingClaimBook
from core.recording_identity import (
    IDENTITY_CSV_NAME,
    RecordingIdentityBook,
)
from test_planned_reboot import (
    FakeWorker,
    admin_state,
    at,
    make_config,
    make_settings,
    outcome,
    patch_clock,
    patch_normal_cycle,
)


class NoSuchProcess(Exception):
    pass


class ZombieProcess(Exception):
    pass


class FakeProc:
    def __init__(
        self,
        table,
        pid,
        create_time,
        *,
        name="python.exe",
        cmdline=(),
        survive_terminate=False,
        survive_kill=False,
        unknown=False,
    ):
        self.table = table
        self.pid = pid
        self._create_time = create_time
        self.name = name
        self.cmdline = list(cmdline)
        self.alive = True
        self.survive_terminate = survive_terminate
        self.survive_kill = survive_kill
        self.unknown = unknown
        self.terminated = 0
        self.killed = 0
        self._children = []

    def add_child(self, child):
        self._children.append(child)
        return child

    def create_time(self):
        if self.unknown:
            raise PermissionError("creation time unavailable")
        if not self.alive:
            raise NoSuchProcess(self.pid)
        return self._create_time

    def children(self, recursive=False):
        if not self.alive:
            raise NoSuchProcess(self.pid)
        result = [child for child in self._children if child.alive]
        if recursive:
            for child in list(result):
                try:
                    result.extend(child.children(recursive=True))
                except NoSuchProcess:
                    pass
        return result

    def terminate(self):
        self.terminated += 1
        if not self.survive_terminate:
            self.alive = False

    def kill(self):
        self.killed += 1
        if not self.survive_kill:
            self.alive = False


class FakeProcessTable:
    def __init__(self):
        self.processes = {}

    def add(self, proc):
        self.processes[proc.pid] = proc
        return proc

    def Process(self, pid):
        proc = self.processes.get(int(pid))
        if proc is None or not proc.alive:
            raise NoSuchProcess(pid)
        return proc


class FakeTime:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


_ISOLATED_TABLE = None


@pytest.fixture(autouse=True)
def isolated_handoff(tmp_path, monkeypatch):
    monkeypatch.setenv("TGUI_HANDOFF_STATE_DIR", str(tmp_path / "handoff"))
    monkeypatch.setattr(main, "_reboot_runtime_state", {"config": None})
    monkeypatch.setattr(main, "_reboot_clock_override", None)
    monkeypatch.setattr(main, "_reboot_force_runtime", {})
    monkeypatch.setattr(main, "_recorder", None)
    monkeypatch.setattr(main, "_broadcaster", None)
    monkeypatch.setattr(main, "_list_recorder", None)
    monkeypatch.setattr(main, "_cleanup_child", None)
    monkeypatch.setattr(main, "_screen_at_launch", None)
    monkeypatch.setattr(main, "_cleanup_trigger", None)
    monkeypatch.setattr(main, "_last_scale_factor", None)
    monkeypatch.setattr(
        handoff,
        "scan_supported_writers",
        lambda owned_pids=(), supported_names=(): handoff.WriterScan(
            True, (), ""
        ),
    )
    global _ISOLATED_TABLE
    table = FakeProcessTable()
    _ISOLATED_TABLE = table
    monkeypatch.setattr(handoff, "psutil", table)
    yield table


def register(table, pid, create_time, **kwargs):
    proc = FakeProc(table, pid, create_time, **kwargs)
    table.add(proc)
    identity = handoff.ProcessIdentity(
        pid, create_time, kwargs.get("name", "python.exe")
    )
    return proc, identity


class FakeHungWorker:
    """A fake owned worker whose cooperative stop fails and stays running."""

    def __init__(self, identity, *, running=True, stop_ok=False):
        self._child_identity = identity
        self.running = running
        self.stop_ok = stop_ok
        self.stops = 0
        self.flushed = 0

    def is_running(self):
        return self.running

    def stop(self):
        self.stops += 1
        if self.stop_ok:
            self.running = False
        return self.stop_ok

    def flush_identity(self):
        self.flushed += 1
        return True

    def owned_identity(self):
        return self._child_identity

    def _pid(self):
        return getattr(self._child_identity, "pid", None)


class FakeCleanupWorker(FakeHungWorker):
    def __init__(self, identity, day_folder):
        super().__init__(identity)
        self._day_folder = str(day_folder)
        self._child = SimpleNamespace(pid=identity.pid if identity else None)

    def forced_stop_interruption(self):
        return {
            "cleanup_day_folder": self._day_folder,
            "pending_status": "preserved in the Day Note",
            "originals": "preserved; no completion or recycle authority is created",
        }


class FakeBroadcaster:
    def __init__(self, owned=(), *, stop_raises=False):
        self._owned = tuple(owned)
        self._stop_raises = stop_raises
        self.stops = 0

    def stop(self):
        self.stops += 1
        if self._stop_raises:
            raise RuntimeError("broadcast stop hung")

    def is_live(self):
        return False

    def owned_obs_identities(self):
        return self._owned

    def forget_owned_obs_identity(self, identity):
        self._owned = tuple(item for item in self._owned if item != identity)


def eligible_reboot(monkeypatch, tmp_path, settings=None, boot="boot-A"):
    mocks, cfg = patch_normal_cycle(monkeypatch, tmp_path)
    settings = settings or make_settings()
    cfg.windows_reboot_settings = settings
    cfg.windows_reboot_enabled = settings.enabled
    cfg.windows_reboot_force_hung_workers = settings.force_hung_workers
    schedule = tmp_path / "schedule.json"
    schedule.write_text('{"all": ["09:00-17:00"]}', encoding="utf-8")
    patch_clock(monkeypatch, at(5, 0), boot=boot, uptime=20 * 3600)
    runner = MagicMock(return_value=outcome("accepted"))
    monkeypatch.setattr(main, "reboot_run_restart_command", runner)
    return mocks, cfg, runner


def install_workers(monkeypatch, recorder=None, list_recorder=None, cleanup=None, broadcaster=None):
    monkeypatch.setattr(main, "_recorder", recorder)
    monkeypatch.setattr(main, "_list_recorder", list_recorder)
    monkeypatch.setattr(main, "_cleanup_child", cleanup)
    monkeypatch.setattr(main, "_broadcaster", broadcaster)


# ---------------------------------------------------------------------------
# Settings and the normal path
# ---------------------------------------------------------------------------


class TestNormalAndDisabled:
    def test_normal_success_uses_no_forced_stop(self, monkeypatch, tmp_path):
        mocks, cfg, runner = eligible_reboot(monkeypatch, tmp_path)
        recorder = FakeWorker(running=True, stop_ok=True)
        list_recorder = FakeWorker(running=True, stop_ok=True)
        cleanup = FakeWorker(running=True, stop_ok=True)
        broadcaster = FakeWorker(running=True, stop_ok=True)
        install_workers(monkeypatch, recorder, list_recorder, cleanup, broadcaster)
        force = MagicMock(side_effect=AssertionError("force should not be needed"))
        monkeypatch.setattr(main, "reboot_force_close_hung_workers", force)

        result = main.run_monitor_cycle(None, moment=at(5, 0))

        assert result == "held"
        force.assert_not_called()
        runner.assert_called_once()
        state = handoff.HandoffStateStore().read().state
        assert state["phase"] == "accepted"
        assert state["forced_stops"] == []

    def test_fallback_off_requires_clean_stop(self, monkeypatch, tmp_path, caplog):
        mocks, cfg, runner = eligible_reboot(
            monkeypatch, tmp_path, settings=make_settings(force_hung_workers=False)
        )
        proc, identity = register(_ISOLATED_TABLE, 4100, 100.0)
        recorder = FakeHungWorker(identity)
        install_workers(monkeypatch, recorder=recorder)
        terminate = MagicMock(side_effect=AssertionError("force sealed off"))
        monkeypatch.setattr(handoff, "terminate_identity", terminate)

        with caplog.at_level(logging.WARNING):
            result = main.run_monitor_cycle(None, moment=at(5, 0))

        assert result is None
        runner.assert_not_called()
        terminate.assert_not_called()
        assert proc.alive and recorder.running
        state = handoff.HandoffStateStore().read().state
        assert state["phase"] == "failed"
        assert "recorder" in state["reason"]

    def test_default_fallback_is_on_once_reboot_enabled(self):
        from core import planned_reboot

        assert planned_reboot.load_reboot_settings(
            {"WINDOWS_REBOOT_ENABLED": "true"}
        ).force_hung_workers is True
        assert planned_reboot.load_reboot_settings(
            {
                "WINDOWS_REBOOT_ENABLED": "true",
                "WINDOWS_REBOOT_FORCE_HUNG_WORKERS": "false",
            }
        ).force_hung_workers is False


# ---------------------------------------------------------------------------
# Forced stop of hung owned workers
# ---------------------------------------------------------------------------


class TestForcedStop:
    def test_hung_owned_recorder_is_force_closed_with_durable_recovery(
        self, monkeypatch, tmp_path, caplog
    ):
        table = _ISOLATED_TABLE
        mocks, cfg, runner = eligible_reboot(monkeypatch, tmp_path)
        proc, identity = register(table, 4200, 200.0)
        recorder = FakeHungWorker(identity)
        install_workers(monkeypatch, recorder=recorder)
        restore = MagicMock()
        monkeypatch.setattr(main, "restore_screen_state", restore)

        with caplog.at_level(logging.WARNING):
            result = main.run_monitor_cycle(None, moment=at(5, 0))

        assert result == "held"
        runner.assert_called_once()
        assert not proc.alive
        assert not recorder.running
        state = handoff.HandoffStateStore().read().state
        assert state["phase"] == "accepted"
        assert len(state["forced_stops"]) == 1
        record = state["forced_stops"][0]
        assert record["kind"] == "recorder"
        assert record["identity"]["pid"] == 4200
        assert "Clip is preserved" in record["work_needing_recovery"]
        assert state["recovery"]
        assert "forced stop completed" in caplog.text
        assert "work needing recovery" in caplog.text

    def test_hung_stop_consuming_all_90_seconds_still_gets_30_force_seconds(
        self, monkeypatch, tmp_path
    ):
        table = _ISOLATED_TABLE
        mocks, cfg, runner = eligible_reboot(monkeypatch, tmp_path)
        proc, identity = register(table, 4250, 250.0)
        recorder = FakeHungWorker(identity)
        fake_time = FakeTime()
        monkeypatch.setattr(main, "time", fake_time)

        def slow_failing_stop():
            recorder.stops += 1
            fake_time.now += 90.0
            return False

        recorder.stop = slow_failing_stop
        install_workers(monkeypatch, recorder=recorder)

        result = main.run_monitor_cycle(None, moment=at(5, 0))

        assert result == "held"
        runner.assert_called_once()
        assert not proc.alive
        assert fake_time.now <= 120.0 + 1.0
        state = handoff.HandoffStateStore().read().state
        assert state["phase"] == "accepted"
        assert len(state["forced_stops"]) == 1

    def test_interrupted_work_is_recorded_before_termination(
        self, monkeypatch, tmp_path
    ):
        table = _ISOLATED_TABLE
        mocks, cfg, runner = eligible_reboot(monkeypatch, tmp_path)
        proc, identity = register(table, 4260, 260.0)
        install_workers(monkeypatch, recorder=FakeHungWorker(identity))
        original_terminate = handoff.terminate_identity
        seen = []

        def checked_terminate(target, *, force=False):
            state = handoff.HandoffStateStore().read().state
            seen.append(
                (
                    bool(state and state.get("forced_stops")),
                    state.get("phase") if state else None,
                )
            )
            return original_terminate(target, force=force)

        monkeypatch.setattr(handoff, "terminate_identity", checked_terminate)

        assert main.run_monitor_cycle(None, moment=at(5, 0)) == "held"
        assert seen
        assert seen[0] == (True, "preparing")

    def test_surviving_descendant_blocks_reboot(self, monkeypatch, tmp_path):
        table = _ISOLATED_TABLE
        mocks, cfg, runner = eligible_reboot(monkeypatch, tmp_path)
        parent_proc, identity = register(table, 4300, 300.0)
        child_proc, child_identity = register(table, 4301, 301.0)
        parent_proc.add_child(child_proc)
        child_proc.survive_terminate = True
        child_proc.survive_kill = True
        recorder = FakeHungWorker(identity)
        install_workers(monkeypatch, recorder=recorder)
        monkeypatch.setattr(main, "time", FakeTime())

        result = main.run_monitor_cycle(None, moment=at(5, 0))

        assert result is None
        runner.assert_not_called()
        assert not parent_proc.alive
        assert child_proc.alive
        state = handoff.HandoffStateStore().read().state
        assert state["phase"] == "failed"
        assert "surviving owned writer" in state["reason"]
        assert state["forced_stops"]

    def test_adopted_list_recorder_is_never_force_closed(self, monkeypatch, tmp_path):
        table = _ISOLATED_TABLE
        mocks, cfg, runner = eligible_reboot(monkeypatch, tmp_path)
        proc, identity = register(table, 4400, 400.0)
        list_recorder = FakeHungWorker(identity)
        list_recorder._adopted = object()
        install_workers(monkeypatch, list_recorder=list_recorder)

        result = main.run_monitor_cycle(None, moment=at(5, 0))

        assert result is None
        runner.assert_not_called()
        assert proc.alive
        state = handoff.HandoffStateStore().read().state
        assert state["phase"] == "failed"
        assert "adopted" in state["reason"]

    def test_uncertain_worker_without_positive_identity_is_not_killed(
        self, monkeypatch, tmp_path
    ):
        mocks, cfg, runner = eligible_reboot(monkeypatch, tmp_path)
        recorder = FakeWorker(running=True, stop_ok=False)
        recorder._child_identity = handoff.ProcessIdentity(4500, None, "python.exe")
        install_workers(monkeypatch, recorder=recorder)
        terminate = MagicMock(side_effect=AssertionError("must not terminate"))
        monkeypatch.setattr(handoff, "terminate_identity", terminate)

        result = main.run_monitor_cycle(None, moment=at(5, 0))

        assert result is None
        runner.assert_not_called()
        terminate.assert_not_called()
        assert recorder.running

    def test_foreign_or_manual_obs_is_never_force_closed(self, monkeypatch, tmp_path):
        mocks, cfg, runner = eligible_reboot(monkeypatch, tmp_path)
        broadcaster = FakeBroadcaster(owned=())
        install_workers(monkeypatch, broadcaster=broadcaster)
        monkeypatch.setattr(main, "reboot_obs_running", lambda: True)

        result = main.run_monitor_cycle(None, moment=at(5, 0))

        assert result is None
        runner.assert_not_called()
        state = handoff.HandoffStateStore().read().state
        assert state["phase"] == "failed"
        assert "OBS" in state["reason"]
        assert "foreign" in state["reason"] or "manually started" in state["reason"]

    def test_owned_hung_obs_is_force_closed(self, monkeypatch, tmp_path):
        table = _ISOLATED_TABLE
        mocks, cfg, runner = eligible_reboot(monkeypatch, tmp_path)
        proc, identity = register(table, 4550, 455.0, name="obs64.exe")
        broadcaster = FakeBroadcaster(owned=(identity,))
        install_workers(monkeypatch, broadcaster=broadcaster)
        monkeypatch.setattr(
            main, "reboot_obs_running", lambda: bool(proc.alive)
        )

        result = main.run_monitor_cycle(None, moment=at(5, 0))

        assert result == "held"
        runner.assert_called_once()
        assert not proc.alive

    def test_failed_termination_exhausts_force_budget_without_request(
        self, monkeypatch, tmp_path
    ):
        table = _ISOLATED_TABLE
        mocks, cfg, runner = eligible_reboot(monkeypatch, tmp_path)
        proc, identity = register(
            table, 4600, 500.0, survive_terminate=True, survive_kill=True
        )
        recorder = FakeHungWorker(identity)
        install_workers(monkeypatch, recorder=recorder)
        fake_time = FakeTime()
        monkeypatch.setattr(main, "time", fake_time)

        result = main.run_monitor_cycle(None, moment=at(5, 0))

        assert result is None
        runner.assert_not_called()
        assert proc.alive
        assert proc.terminated >= 1 and proc.killed >= 1
        state = handoff.HandoffStateStore().read().state
        assert state["phase"] == "failed"
        assert "forced-stop budget expired" in state["reason"]
        assert state["forced_stops"]
        # The extra budget was bounded to at most 30 seconds.
        assert fake_time.now <= 90.0 + 30.0 + 1.0

    def test_failed_forced_state_write_causes_no_termination_or_request(
        self, monkeypatch, tmp_path
    ):
        table = _ISOLATED_TABLE
        mocks, cfg, runner = eligible_reboot(monkeypatch, tmp_path)
        proc, identity = register(table, 4700, 600.0)
        recorder = FakeHungWorker(identity)
        install_workers(monkeypatch, recorder=recorder)
        original_update = handoff.HandoffStateStore.update
        calls = {"n": 0}

        def fail_forced_write(self, mutate, timeout=5.0):
            calls["n"] += 1
            if calls["n"] == 2:
                raise handoff.HandoffStateError("disk full at forced record")
            return original_update(self, mutate, timeout)

        monkeypatch.setattr(handoff.HandoffStateStore, "update", fail_forced_write)

        result = main.run_monitor_cycle(None, moment=at(5, 0))

        assert result is None
        runner.assert_not_called()
        assert proc.alive
        assert proc.terminated == 0 and proc.killed == 0
        state = handoff.HandoffStateStore().read().state
        assert state["phase"] == "failed"
        assert "recorded durably" in state["reason"]
        assert state["forced_stops"] == []

    def test_unavailable_ownership_proof_blocks_force(self, monkeypatch, tmp_path):
        table = _ISOLATED_TABLE
        mocks, cfg, runner = eligible_reboot(monkeypatch, tmp_path)
        proc, identity = register(table, 4800, 700.0)
        proc.unknown = True
        recorder = FakeHungWorker(identity)
        install_workers(monkeypatch, recorder=recorder)
        terminate = MagicMock(side_effect=AssertionError("must not terminate"))
        monkeypatch.setattr(handoff, "terminate_identity", terminate)

        result = main.run_monitor_cycle(None, moment=at(5, 0))

        assert result is None
        runner.assert_not_called()
        terminate.assert_not_called()
        assert proc.alive

    def test_expired_window_after_forced_stop_cancels_request(
        self, monkeypatch, tmp_path
    ):
        table = _ISOLATED_TABLE
        mocks, cfg, runner = eligible_reboot(monkeypatch, tmp_path)
        proc, identity = register(table, 4900, 800.0)
        recorder = FakeHungWorker(identity)
        install_workers(monkeypatch, recorder=recorder)
        original_force = main.reboot_force_close_hung_workers

        def force_then_expire(step_label, deadline):
            forced, reason = original_force(step_label, deadline)
            main._reboot_clock_override = at(5, 31)
            return forced, reason

        monkeypatch.setattr(
            main, "reboot_force_close_hung_workers", force_then_expire
        )

        result = main.run_monitor_cycle(None, moment=at(5, 0))

        assert result is None
        runner.assert_not_called()
        assert not proc.alive
        state = handoff.HandoffStateStore().read().state
        assert state["phase"] == "canceled"
        assert "window" in state["reason"]
        assert state["forced_stops"]

    def test_unverified_screen_restore_blocks_request_after_forced_stop(
        self, monkeypatch, tmp_path
    ):
        table = _ISOLATED_TABLE
        mocks, cfg, runner = eligible_reboot(monkeypatch, tmp_path)
        cfg.screen_fix_enabled = True
        proc, identity = register(table, 4950, 850.0)
        install_workers(monkeypatch, recorder=FakeHungWorker(identity))
        monkeypatch.setattr(main, "restore_screen_state", MagicMock())
        monkeypatch.setattr(
            main, "verify_launch_arrangement_restored", lambda: False
        )

        result = main.run_monitor_cycle(None, moment=at(5, 0))

        assert result is None
        runner.assert_not_called()
        assert not proc.alive
        state = handoff.HandoffStateStore().read().state
        assert state["phase"] == "failed"
        assert "screen" in state["reason"]


# ---------------------------------------------------------------------------
# Cleanup interruption boundary
# ---------------------------------------------------------------------------


class TestCleanupBoundary:
    def test_cleanup_inside_unproved_mutation_is_not_force_closed(
        self, monkeypatch, tmp_path
    ):
        table = _ISOLATED_TABLE
        mocks, cfg, runner = eligible_reboot(monkeypatch, tmp_path)
        day_folder = tmp_path / "Clips-20260105"
        day_folder.mkdir()
        proc, identity = register(table, 5100, 900.0)
        cleanup = FakeCleanupWorker(identity, day_folder)
        install_workers(monkeypatch, cleanup=cleanup)
        handoff.record_worker_checkpoint(
            "daily_cleanup",
            safe=False,
            identity=identity,
            phase="mutation",
            detail="publishing a day file",
            day_folder=str(day_folder),
        )

        result = main.run_monitor_cycle(None, moment=at(5, 0))

        assert result is None
        runner.assert_not_called()
        assert proc.alive
        state = handoff.HandoffStateStore().read().state
        assert state["phase"] == "failed"
        assert "publication or disposal" in state["reason"] or "boundary" in state["reason"]

    def test_cleanup_without_proved_boundary_is_deferred(
        self, monkeypatch, tmp_path
    ):
        table = _ISOLATED_TABLE
        mocks, cfg, runner = eligible_reboot(monkeypatch, tmp_path)
        day_folder = tmp_path / "Clips-20260105"
        day_folder.mkdir()
        proc, identity = register(table, 5200, 910.0)
        cleanup = FakeCleanupWorker(identity, day_folder)
        install_workers(monkeypatch, cleanup=cleanup)

        result = main.run_monitor_cycle(None, moment=at(5, 0))

        assert result is None
        runner.assert_not_called()
        assert proc.alive
        state = handoff.HandoffStateStore().read().state
        assert state["phase"] == "failed"

    def test_cleanup_at_proven_safe_boundary_preserves_pending_work(self, monkeypatch, tmp_path):
        table = _ISOLATED_TABLE
        mocks, cfg, runner = eligible_reboot(monkeypatch, tmp_path)
        day_folder = tmp_path / "Clips-20260105"
        day_folder.mkdir()
        day_note = day_folder / "cleanup-day.txt"
        day_note.write_text("SKIPPED Alice/a.mp4  pending\n", encoding="utf-8")
        original = day_folder / "Alice"
        original.mkdir()
        original_file = original / "Alice_260105_230000.mp4"
        original_file.write_bytes(b"partial original")
        proc, identity = register(table, 5300, 920.0)
        cleanup = FakeCleanupWorker(identity, day_folder)
        install_workers(monkeypatch, cleanup=cleanup)
        handoff.record_worker_checkpoint(
            "daily_cleanup",
            safe=True,
            identity=identity,
            phase="boundary",
            day_folder=str(day_folder),
        )

        result = main.run_monitor_cycle(None, moment=at(5, 0))

        assert result == "held"
        runner.assert_called_once()
        assert not proc.alive
        assert day_note.read_text(encoding="utf-8") == "SKIPPED Alice/a.mp4  pending\n"
        assert original_file.read_bytes() == b"partial original"
        state = handoff.HandoffStateStore().read().state
        assert state["phase"] == "accepted"
        record = state["forced_stops"][0]
        assert record["kind"] == "cleanup"
        assert "hand run can recover" in record["work_needing_recovery"]
        assert record["detail"]["cleanup_day_folder"] == str(day_folder)
        assert "COMPLETE" not in day_note.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Partial Clip, CSV, and recovery state
# ---------------------------------------------------------------------------


class TestRecoveryState:
    def test_forced_recorder_preserves_partial_clip_and_does_not_fabricate_csv(
        self, monkeypatch, tmp_path
    ):
        table = _ISOLATED_TABLE
        mocks, cfg, runner = eligible_reboot(monkeypatch, tmp_path)
        output = tmp_path / "Recordings"
        day = datetime.date(2026, 1, 5)
        claims = RecordingClaimBook(str(output), "")
        prepared = claims.prepare(day, "Alice", "Alice")
        assert prepared.ok
        book = RecordingIdentityBook(str(output), claim_book=claims)
        day_folder = book.day_folder_path(day)
        os.makedirs(day_folder, exist_ok=True)
        person_folder = os.path.join(day_folder, "Alice")
        os.makedirs(person_folder, exist_ok=True)
        started = recording_identity.format_started_at(
            datetime.datetime.now().astimezone()
        )
        first = book.begin_attempt(day, "Alice", "123", started, day_folder)
        assert book.confirm_attempt(first, "Alice/Alice_1.mp4").event_durable
        csv_path = os.path.join(day_folder, IDENTITY_CSV_NAME)
        csv_before = Path(csv_path).read_bytes()

        second = book.begin_attempt(day, "Alice", "123", started, day_folder)
        partial = Path(person_folder) / "Alice_20260105_230000.mp4"
        partial.write_bytes(b"partial clip bytes")
        settings = RecorderSettings(
            stream_url="http://example.test/live",
            output_dir=str(output),
            clip_seconds=900,
            reconnect_seconds=5.0,
            ffmpeg_path="ffmpeg",
            person_name="Alice",
            clip_name_prefix="Alice_",
            stream_username="Alice",
            telegram_user_id="123",
            recording_identity_enabled=True,
        )
        recorder = Recorder(settings)
        recorder._identity_book_instance = book
        recorder._recording_day = day
        recorder._clip_folder = person_folder
        recorder._active_identity_attempt = second
        recorder._identity_attempt_confirmed = False
        recorder._last_clip = partial.name
        proc, identity = register(table, 5400, 930.0)
        recorder._child = SimpleNamespace(
            pid=proc.pid, poll=lambda: None if proc.alive else 0
        )
        recorder._child_identity = identity
        monkeypatch.setattr(
            recorder, "stop_cooperatively", lambda *_args, **_kwargs: False
        )
        install_workers(monkeypatch, recorder=recorder)

        result = main.run_monitor_cycle(None, moment=at(5, 0))

        assert result == "held"
        runner.assert_called_once()
        assert not proc.alive
        assert not recorder.is_running()
        # The partial Clip is preserved on disk for normal recovery.
        assert partial.read_bytes() == b"partial clip bytes"
        # No new CSV row was fabricated for the incomplete Clip.
        assert Path(csv_path).read_bytes() == csv_before
        events = book.confirmed_events(day)
        assert len(events) == 1
        assert events[0].first_clip == "Alice/Alice_1.mp4"
        attempt_path = os.path.join(
            book._attempts_dir(day), second.attempt_id + ".json"
        )
        assert '"status":"unconfirmed"' in Path(attempt_path).read_text(encoding="utf-8")
        state = handoff.HandoffStateStore().read().state
        record = state["forced_stops"][0]
        assert record["detail"]["recording_day"] == day.isoformat()
        assert record["detail"]["current_clip"] == partial.name
        assert "no clean close or CSV event is fabricated" in record["work_needing_recovery"]

    @pytest.mark.parametrize(
        "result_kind, expected_phase, expected_hold",
        [
            ("uncertain", "submitting", True),
            ("failed", "failed", False),
        ],
    )
    def test_forced_stop_then_failed_or_uncertain_request_keeps_recovery_record(
        self, monkeypatch, tmp_path, result_kind, expected_phase, expected_hold
    ):
        table = _ISOLATED_TABLE
        mocks, cfg, runner = eligible_reboot(monkeypatch, tmp_path)
        proc, identity = register(table, 5500, 940.0)
        install_workers(monkeypatch, recorder=FakeHungWorker(identity))
        if result_kind == "uncertain":
            runner.return_value = outcome("uncertain", "the command timed out")
        else:
            runner.return_value = outcome("failed", "Windows refused", 5)

        result = main.run_monitor_cycle(None, moment=at(5, 0))

        if expected_hold:
            assert result == "held"
            assert not mocks["update_recording"].called
        else:
            assert result is None
            assert mocks["update_recording"].called
        state = handoff.HandoffStateStore().read().state
        assert state["phase"] == expected_phase
        assert state["forced_stops"]
        assert state["recovery"]

    def test_fresh_start_same_boot_keeps_hold_from_forced_handoff(
        self, monkeypatch, tmp_path, caplog
    ):
        table = _ISOLATED_TABLE
        mocks, cfg, runner = eligible_reboot(monkeypatch, tmp_path)
        proc, identity = register(table, 5600, 950.0)
        install_workers(monkeypatch, recorder=FakeHungWorker(identity))
        assert main.run_monitor_cycle(None, moment=at(5, 0)) == "held"
        assert runner.call_count == 1

        accepted = handoff.HandoffStateStore().read().state
        assert accepted["forced_stops"]
        cfg2 = make_config(settings=make_settings(enabled=False))
        monkeypatch.setattr(main, "config", cfg2)
        monkeypatch.setattr(main, "_reboot_runtime_state", {"config": None})
        monkeypatch.setattr(main, "validate_schedule_at_startup", MagicMock(return_value=None))
        monkeypatch.setattr(main, "set_dpi_awareness", MagicMock())
        monkeypatch.setattr(main, "log_startup_locations", MagicMock())
        monkeypatch.setattr(main, "log_recording_startup", MagicMock())
        monkeypatch.setattr(main, "log_screen_fix_startup", MagicMock())
        monkeypatch.setattr(main, "prepare_broadcast", MagicMock())
        monkeypatch.setattr(main, "log_list_recorder_startup", MagicMock())
        monkeypatch.setattr(main, "prepare_list_recorder", MagicMock())
        monkeypatch.setattr(main, "run_monitor_cycle", MagicMock())
        monkeypatch.setattr(main, "reboot_boot_identity", lambda: "boot-A")
        fake_time = MagicMock()
        fake_time.sleep.side_effect = KeyboardInterrupt
        monkeypatch.setattr(main, "time", fake_time)
        with caplog.at_level(logging.WARNING):
            assert main.main() == 0
        assert "held" in caplog.text
        main.prepare_broadcast.assert_not_called()
        main.run_monitor_cycle.assert_not_called()
        state = handoff.HandoffStateStore().read().state
        assert state["phase"] == "accepted"
        assert state["forced_stops"] == accepted["forced_stops"]

    def test_new_boot_clears_hold_and_logs_preserved_forced_recovery(
        self, monkeypatch, tmp_path, caplog
    ):
        table = _ISOLATED_TABLE
        mocks, cfg, runner = eligible_reboot(monkeypatch, tmp_path)
        proc, identity = register(table, 5700, 960.0)
        install_workers(monkeypatch, recorder=FakeHungWorker(identity))
        assert main.run_monitor_cycle(None, moment=at(5, 0)) == "held"
        prior = handoff.HandoffStateStore().read().state
        assert prior["phase"] == "accepted"

        cfg2 = make_config(settings=make_settings(enabled=False))
        monkeypatch.setattr(main, "config", cfg2)
        monkeypatch.setattr(main, "_reboot_runtime_state", {"config": None})
        monkeypatch.setattr(main, "validate_schedule_at_startup", MagicMock(return_value=None))
        monkeypatch.setattr(main, "set_dpi_awareness", MagicMock())
        monkeypatch.setattr(main, "log_startup_locations", MagicMock())
        monkeypatch.setattr(main, "log_recording_startup", MagicMock())
        monkeypatch.setattr(main, "log_reboot_startup", MagicMock())
        monkeypatch.setattr(main, "log_screen_fix_startup", MagicMock())
        monkeypatch.setattr(main, "prepare_broadcast", MagicMock())
        monkeypatch.setattr(main, "log_list_recorder_startup", MagicMock())
        monkeypatch.setattr(main, "prepare_list_recorder", MagicMock())
        monkeypatch.setattr(main, "restore_screen_state", MagicMock())
        monkeypatch.setattr(main, "run_monitor_cycle", MagicMock(side_effect=KeyboardInterrupt))
        monkeypatch.setattr(main, "reboot_boot_identity", lambda: "boot-B")
        monkeypatch.setattr(main, "time", MagicMock())
        with caplog.at_level(logging.WARNING):
            main.main()
        main.run_monitor_cycle.assert_called_once()
        state = handoff.HandoffStateStore().read().state
        assert state["phase"] == "idle"
        assert state["boot_identity"] == "boot-B"
        assert state["forced_stops"] == prior["forced_stops"]
        assert "previous boot had forced stop" in caplog.text


class TestWorkerCheckpoint:
    def test_mutation_guard_marks_unsafe_then_safe(self, tmp_path):
        identity = handoff.ProcessIdentity(os.getpid(), 1234.0, "python.exe")
        with handoff.worker_mutation_guard(
            "daily_cleanup",
            "publishing",
            identity=identity,
            day_folder=str(tmp_path),
        ):
            payload, problem = handoff.read_worker_checkpoint("daily_cleanup")
            assert problem == ""
            assert payload["safe"] is False
            assert payload["phase"] == "mutation"
            assert payload["detail"] == "publishing"
        payload, problem = handoff.read_worker_checkpoint("daily_cleanup")
        assert problem == ""
        assert payload["safe"] is True

    def test_eligibility_requires_matching_identity_and_safe_marker(self, tmp_path):
        identity = handoff.ProcessIdentity(123, 50.0, "python.exe")
        handoff.record_worker_checkpoint(
            "daily_cleanup",
            safe=True,
            identity=identity,
            day_folder=str(tmp_path / "day"),
        )
        with handoff.worker_force_eligibility(
            "daily_cleanup", identity, day_folder=str(tmp_path / "day")
        ) as (ok, reason):
            assert ok, reason
        wrong = handoff.ProcessIdentity(124, 50.0, "python.exe")
        with handoff.worker_force_eligibility(
            "daily_cleanup", wrong, day_folder=str(tmp_path / "day")
        ) as (ok, reason):
            assert not ok
            assert "another process" in reason
        handoff.record_worker_checkpoint(
            "daily_cleanup",
            safe=False,
            identity=identity,
            phase="mutation",
            day_folder=str(tmp_path / "day"),
        )
        with handoff.worker_force_eligibility(
            "daily_cleanup", identity, day_folder=str(tmp_path / "day")
        ) as (ok, reason):
            assert not ok
            assert "boundary" in reason
