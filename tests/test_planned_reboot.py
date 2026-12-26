"""Tests for ticket 10: the opt-in planned Windows reboot and its handoff.

Every Windows restart is simulated: no real shutdown.exe, Task Scheduler,
archive, or desktop work is touched. Clocks, boot identities, process tables,
workers, and the restart runner are injected.
"""

import datetime
import io
import logging
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import main
from core import cleanup_engine
from core import handoff
from core import planned_reboot
from core import recording_identity
from core.planned_reboot import RebootSettings
from core.recorder import Recorder, RecorderSettings
from core.recording_claims import RecordingClaimBook
from core.recording_identity import IDENTITY_CSV_NAME, RecordingIdentityBook
from core.schedule import parse_schedule


_MONDAY = datetime.datetime(2024, 1, 1)
_REAL_SCAN_WRITERS = handoff.scan_supported_writers


def at(hour, minute=0, second=0):
    return _MONDAY + datetime.timedelta(hours=hour, minutes=minute, seconds=second)


@pytest.fixture(autouse=True)
def isolated_handoff(tmp_path, monkeypatch):
    monkeypatch.setenv("TGUI_HANDOFF_STATE_DIR", str(tmp_path / "handoff"))
    monkeypatch.setattr(main, "_reboot_runtime_state", {"config": None})
    monkeypatch.setattr(main, "_reboot_clock_override", None)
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
        lambda owned_pids=(), supported_names=(): handoff.WriterScan(True, (), ""),
    )
    yield


def make_settings(**overrides):
    values = dict(
        enabled=True,
        after_days=0.5,
        window_start=datetime.time(5, 0),
        allow_during_allowed_period=False,
        force_hung_workers=True,
        requested_enabled=True,
        invalid_reason="",
    )
    values.update(overrides)
    return RebootSettings(**values)


def make_config(settings=None, screen_fix_enabled=False, broadcast_enabled=False):
    settings = settings or make_settings()
    cfg = MagicMock()
    cfg.windows_reboot_settings = settings
    cfg.windows_reboot_enabled = settings.enabled
    cfg.windows_reboot_after_days = settings.after_days
    cfg.windows_reboot_window_start = settings.window_start
    cfg.windows_reboot_allow_during_allowed_period = (
        settings.allow_during_allowed_period
    )
    cfg.windows_reboot_force_hung_workers = settings.force_hung_workers
    cfg.windows_reboot_invalid_reason = settings.invalid_reason
    cfg.screen_fix_enabled = screen_fix_enabled
    cfg.broadcast_enabled = broadcast_enabled
    cfg.recording_mode = "off"
    cfg.record_list_enabled = False
    cfg.scale_factor = 1.0
    cfg.refresh_scale_factor = MagicMock(return_value=1.0)
    cfg.recordings_dir = r"D:\Recordings"
    cfg.telegram_path = r"D:\Apps\Telegram.exe"
    return cfg


class FakeWorker:
    def __init__(self, running=True, stop_ok=True):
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

    def _pid(self):
        return None

    def is_live(self):
        return False


class FakeBroadcaster(FakeWorker):
    def __init__(self):
        super().__init__(running=True)
        self.stops = 0

    def stop(self):
        self.stops += 1
        self.running = False


def outcome(kind="accepted", reason="", code=None):
    return main.RestartRequestResult(kind, reason, code)


def admin_state(phase, boot="boot-A", **extra):
    store = handoff.HandoffStateStore()
    payload = handoff.new_state(
        phase,
        boot_identity=boot,
        attempt_boot=boot,
        prepared_at="2024-01-01T05:00:00",
        submitted_at=extra.get("submitted_at", "2024-01-01T05:00:00")
        if phase in ("submitting", "accepted")
        else None,
        submitted_at_epoch=extra.get("submitted_at_epoch", at(5, 0).timestamp())
        if phase in ("submitting", "accepted")
        else None,
        updated_at="2024-01-01T05:00:00",
        reason=extra.get("reason", ""),
    )
    store.update(lambda _current: payload)
    return store


def patch_clock(monkeypatch, moment, boot="boot-A", uptime=20 * 3600):
    monkeypatch.setattr(main, "reboot_boot_identity", lambda: boot)
    monkeypatch.setattr(
        main, "reboot_uptime_seconds", lambda _moment: uptime
    )
    monkeypatch.setattr(main, "reboot_interactive", lambda: True)
    monkeypatch.setattr(main, "reboot_obs_running", lambda: False)


def patch_normal_cycle(monkeypatch, tmp_path):
    """Make run_monitor_cycle safe to call and expose its normal-work hook."""
    mocks = {
        "keep_list_recorder_alive": MagicMock(),
        "update_recording": MagicMock(),
        "hand_off_finished_day": MagicMock(),
        "update_broadcast": MagicMock(),
        "stop_broadcast": MagicMock(),
        "check_telegram_program": MagicMock(return_value=False),
        "ensure_correct_screen": MagicMock(),
    }
    for name, mock in mocks.items():
        monkeypatch.setattr(main, name, mock)
    cfg = make_config()
    monkeypatch.setattr(main, "config", cfg)
    monkeypatch.setattr(
        main, "DEFAULT_SCHEDULE_PATH", str(tmp_path / "schedule.json")
    )
    return mocks, cfg


def default_workers(monkeypatch):
    recorder = FakeWorker(running=True)
    list_recorder = FakeWorker(running=True)
    cleanup = FakeWorker(running=True)
    broadcaster = FakeBroadcaster()
    monkeypatch.setattr(main, "_recorder", recorder)
    monkeypatch.setattr(main, "_list_recorder", list_recorder)
    monkeypatch.setattr(main, "_cleanup_child", cleanup)
    monkeypatch.setattr(main, "_broadcaster", broadcaster)
    return recorder, list_recorder, cleanup, broadcaster


# ---------------------------------------------------------------------------
# Settings and pure timing
# ---------------------------------------------------------------------------


class TestSettings:
    def test_defaults_are_off_one_day_0500_false_and_force_true(self):
        settings = planned_reboot.load_reboot_settings({})
        assert settings.enabled is False
        assert settings.after_days == 1.0
        assert settings.window_start == datetime.time(5, 0)
        assert settings.allow_during_allowed_period is False
        assert settings.force_hung_workers is True
        assert settings.invalid_reason == ""

    def test_invalid_enabled_is_off_and_reported(self, caplog):
        settings = planned_reboot.load_reboot_settings(
            {"WINDOWS_REBOOT_ENABLED": "maybe"}
        )
        assert settings.enabled is False
        assert settings.invalid_reason
        assert "WINDOWS_REBOOT_ENABLED" in settings.invalid_reason

    @pytest.mark.parametrize(
        "raw, expected",
        [
            ("0.5", 0.5),
            ("1", 1.0),
            ("12", 12.0),
            ("365", 365.0),
            ("365.0", 365.0),
        ],
    )
    def test_after_days_accepts_decimal_range(self, raw, expected):
        value, problem = planned_reboot.parse_after_days(raw)
        assert problem == ""
        assert value == expected

    @pytest.mark.parametrize(
        "raw",
        ["0.49", "365.01", "1,5", "", "abc", "nan", "1e2", "-1", "+1"],
    )
    def test_after_days_rejects_bad_values(self, raw):
        value, problem = planned_reboot.parse_after_days(raw)
        assert value is None
        assert problem

    @pytest.mark.parametrize(
        "raw, expected",
        [
            ("00:00", datetime.time(0, 0)),
            ("05:00", datetime.time(5, 0)),
            ("23:59", datetime.time(23, 59)),
        ],
    )
    def test_window_start_accepts_hhmm(self, raw, expected):
        value, problem = planned_reboot.parse_window_start(raw)
        assert problem == ""
        assert value == expected

    @pytest.mark.parametrize("raw", ["5:00", "24:00", "05:60", "", "0500"])
    def test_window_start_rejects_bad_values(self, raw):
        value, problem = planned_reboot.parse_window_start(raw)
        assert value is None
        assert problem

    def test_invalid_companion_disarms_enabled_reboot(self, caplog):
        settings = planned_reboot.load_reboot_settings(
            {
                "WINDOWS_REBOOT_ENABLED": "true",
                "WINDOWS_REBOOT_AFTER_DAYS": "0.4",
                "WINDOWS_REBOOT_WINDOW_START": "05:00",
            }
        )
        assert settings.enabled is False
        assert settings.requested_enabled is True
        assert "WINDOWS_REBOOT_AFTER_DAYS" in settings.invalid_reason

    def test_disabled_companions_are_unused(self, caplog):
        settings = planned_reboot.load_reboot_settings(
            {
                "WINDOWS_REBOOT_ENABLED": "false",
                "WINDOWS_REBOOT_AFTER_DAYS": "bad",
                "WINDOWS_REBOOT_WINDOW_START": "bad",
            }
        )
        assert settings.enabled is False
        assert settings.invalid_reason == ""

    def test_force_defaults_true_when_enabled_and_can_be_false(self):
        enabled = planned_reboot.load_reboot_settings(
            {"WINDOWS_REBOOT_ENABLED": "true"}
        )
        assert enabled.force_hung_workers is True
        disabled = planned_reboot.load_reboot_settings(
            {
                "WINDOWS_REBOOT_ENABLED": "true",
                "WINDOWS_REBOOT_FORCE_HUNG_WORKERS": "false",
            }
        )
        assert disabled.force_hung_workers is False

    def test_config_exposes_parsed_settings(self, monkeypatch, caplog):
        monkeypatch.setenv("WINDOWS_REBOOT_ENABLED", "true")
        monkeypatch.setenv("WINDOWS_REBOOT_AFTER_DAYS", "0.5")
        monkeypatch.setenv("WINDOWS_REBOOT_WINDOW_START", "23:45")
        monkeypatch.setenv("WINDOWS_REBOOT_ALLOW_DURING_ALLOWED_PERIOD", "true")
        monkeypatch.setenv("WINDOWS_REBOOT_FORCE_HUNG_WORKERS", "false")
        from core.config import Config

        cfg = Config()
        assert cfg.windows_reboot_enabled is True
        assert cfg.windows_reboot_after_days == 0.5
        assert cfg.windows_reboot_window_start == datetime.time(23, 45)
        assert cfg.windows_reboot_allow_during_allowed_period is True
        assert cfg.windows_reboot_force_hung_workers is False


class TestWindows:
    def test_half_day_has_two_windows_12_clock_hours_apart(self):
        settings = make_settings(after_days=0.5)
        windows = planned_reboot.maintenance_windows(settings)
        assert [w.start_minute for w in windows] == [300, 1020]
        assert [w.length_minutes for w in windows] == [30, 30]

    def test_one_day_has_only_one_window(self):
        settings = make_settings(after_days=1)
        windows = planned_reboot.maintenance_windows(settings)
        assert [w.start_minute for w in windows] == [300]

    def test_window_start_inclusive_end_exclusive(self):
        settings = make_settings(after_days=1)
        assert planned_reboot.in_maintenance_window(at(5, 0), settings)
        assert planned_reboot.in_maintenance_window(at(5, 29, 59), settings)
        assert not planned_reboot.in_maintenance_window(at(5, 30), settings)

    def test_second_window_wraps_and_uses_wall_clock(self):
        # 23:45-00:15 next day, plus the 12-hours-later 11:45-12:15 window.
        settings = make_settings(after_days=0.5, window_start=datetime.time(23, 45))
        windows = planned_reboot.maintenance_windows(settings)
        assert [w.start_minute for w in windows] == [1425, 705]
        assert planned_reboot.in_maintenance_window(at(23, 45), settings)
        assert planned_reboot.in_maintenance_window(at(0, 10), settings)
        assert not planned_reboot.in_maintenance_window(at(0, 15), settings)
        assert planned_reboot.in_maintenance_window(at(11, 45), settings)
        assert not planned_reboot.in_maintenance_window(at(12, 15), settings)

    def test_exact_12_and_24_hour_boundaries(self):
        half = make_settings(after_days=0.5)
        assert not planned_reboot.is_due(half, 12 * 3600 - 1)
        assert planned_reboot.is_due(half, 12 * 3600)
        full = make_settings(after_days=1)
        assert not planned_reboot.is_due(full, 24 * 3600 - 1)
        assert planned_reboot.is_due(full, 24 * 3600)

    def test_missed_window_is_not_caught_up(self):
        half = make_settings(after_days=0.5)
        # Slept through 05:00-05:30; at 05:31 outside both windows.
        assert not planned_reboot.in_maintenance_window(at(5, 31), half)
        assert planned_reboot.in_maintenance_window(at(17, 0), half)


class TestScheduleDecision:
    def test_absent_schedule_requires_inside_opt_in(self):
        allowed, reason = planned_reboot.schedule_decides(
            at(5, 0), None, schedule_valid=True, allow_during_allowed_period=False
        )
        assert not allowed
        assert "WINDOWS_REBOOT_ALLOW_DURING_ALLOWED_PERIOD" in reason
        allowed, reason = planned_reboot.schedule_decides(
            at(5, 0), None, schedule_valid=True, allow_during_allowed_period=True
        )
        assert allowed and reason == ""

    def test_valid_outside_period_allowed_without_opt_in(self):
        schedule = parse_schedule('{"all": ["09:00-17:00"]}')
        allowed, _ = planned_reboot.schedule_decides(
            at(5, 0),
            schedule,
            schedule_valid=True,
            allow_during_allowed_period=False,
        )
        assert allowed

    def test_valid_inside_period_needs_opt_in(self):
        schedule = parse_schedule('{"all": ["04:00-06:00"]}')
        assert not planned_reboot.schedule_decides(
            at(5, 0),
            schedule,
            schedule_valid=True,
            allow_during_allowed_period=False,
        )[0]
        assert planned_reboot.schedule_decides(
            at(5, 0),
            schedule,
            schedule_valid=True,
            allow_during_allowed_period=True,
        )[0]

    def test_special_date_closure_and_overnight_tail_use_effective_schedule(self):
        schedule = parse_schedule(
            '{"all": ["22:00-02:00"], "16 nov": [], "17 nov": ["00:00-01:00"]}'
        )
        closure = datetime.datetime(2024, 11, 16, 23, 30)
        assert not schedule.is_allowed(closure)
        tail = datetime.datetime(2024, 11, 19, 0, 30)
        assert schedule.is_allowed(tail)

    def test_invalid_schedule_always_vetoes(self):
        schedule = parse_schedule('{"all": ["09:00-17:00"]}')
        allowed, reason = planned_reboot.schedule_decides(
            at(5, 0),
            schedule,
            schedule_valid=False,
            allow_during_allowed_period=True,
        )
        assert not allowed
        assert "invalid" in reason.lower()


# ---------------------------------------------------------------------------
# Durable state, guards, identity, restart command
# ---------------------------------------------------------------------------


class TestStateAndGuards:
    def test_state_round_trip_and_corrupt_read(self):
        store = handoff.HandoffStateStore()
        assert store.read().exists is False
        store.update(lambda _cur: handoff.new_state("canceled", boot_identity="b", attempt_boot="b", reason="x"))
        read = store.read()
        assert read.ok and read.state["phase"] == "canceled"
        Path(store.path).write_text("{not json", encoding="utf-8")
        bad = store.read()
        assert bad.exists and not bad.ok and bad.reason

    def test_single_instance_guard_blocks_same_process_and_releases(self):
        first = handoff.SingleInstanceGuard.acquire()
        assert first is not None
        second = handoff.SingleInstanceGuard.acquire()
        assert second is None
        first.release()
        third = handoff.SingleInstanceGuard.acquire()
        assert third is not None
        third.release()

    def test_single_instance_guard_blocks_another_process(self, tmp_path):
        script = (
            "import sys, time; "
            "from core import handoff; "
            "g = handoff.SingleInstanceGuard.acquire(); "
            "print('ACQUIRED' if g is not None else 'BLOCKED', flush=True); "
            "time.sleep(2.0 if g is not None else 0)"
        )
        env = os.environ.copy()
        env["TGUI_HANDOFF_STATE_DIR"] = str(tmp_path / "handoff")
        first = subprocess.Popen(
            [sys.executable, "-c", script],
            cwd=str(Path(__file__).parent.parent),
            env=env,
            stdout=subprocess.PIPE,
            text=True,
        )
        line = first.stdout.readline().strip()
        assert line == "ACQUIRED"
        second = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(Path(__file__).parent.parent),
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert second.stdout.strip() == "BLOCKED"
        first.wait(timeout=20)

    def test_only_a_different_boot_identity_counts_as_new_boot(self, tmp_path):
        # Derived boot identity rounds away tiny jitter but changes on reboot.
        with patch("main.psutil.boot_time", return_value=1704067200.1):
            first = main.reboot_boot_identity()
        with patch("main.psutil.boot_time", return_value=1704067200.9):
            second = main.reboot_boot_identity()
        with patch("main.psutil.boot_time", return_value=1704070800.1):
            rebooted = main.reboot_boot_identity()
        assert first == second
        assert rebooted != first

    def test_safe_stop_ack_requires_matching_identity(self, tmp_path):
        path = handoff.write_safe_stop_ack(
            "daily_cleanup",
            handoff.ProcessIdentity(1234, 9876.5, "python.exe"),
        )
        assert path
        assert handoff.read_safe_stop_ack(1234, 9876.5, program="daily_cleanup")
        assert not handoff.read_safe_stop_ack(1234, 1111.0, program="daily_cleanup")
        assert not handoff.read_safe_stop_ack(1234, 9876.5, program="record_streams")

    def test_supported_writer_scan_defers_independent_and_accounts_unreadable(self):
        class Proc:
            def __init__(self, info):
                self.info = info

        independent = Proc(
            {
                "pid": 555,
                "name": "python.exe",
                "cmdline": [r"C:\Python\python.exe", r"C:\App\daily_cleanup.py", "D:\\"],
                "create_time": 10.0,
                "exe": r"C:\Python\python.exe",
            }
        )
        owned = Proc(
            {
                "pid": 556,
                "name": "python.exe",
                "cmdline": [r"C:\Python\python.exe", r"C:\App\record_streams.py"],
                "create_time": 11.0,
                "exe": r"C:\Python\python.exe",
            }
        )
        with patch("core.handoff.psutil.process_iter", return_value=[independent, owned]):
            scan = _REAL_SCAN_WRITERS(owned_pids={556})
        assert scan.ok
        assert [(name, ident.pid) for name, ident in scan.independent] == [
            ("daily_cleanup.py", 555)
        ]

        class BrokenProc:
            def __init__(self):
                self.info = {"pid": 777, "name": "python.exe", "cmdline": None}

            def cmdline(self):
                raise OSError("denied")

        with patch("core.handoff.psutil.process_iter", return_value=[BrokenProc()]):
            broken = _REAL_SCAN_WRITERS()
        assert not broken.ok
        assert "accounted" in broken.reason

    def test_restart_command_is_exact_and_forced_flags_absent(self):
        completed = SimpleNamespace(returncode=0, stdout="", stderr="")
        with patch("main.subprocess.run", return_value=completed) as run:
            result = main.reboot_run_restart_command()
        assert result.kind == "accepted"
        args = run.call_args.args[0]
        assert args == ["shutdown.exe", "/r", "/t", "0"]
        assert "/f" not in args and "/g" not in args
        assert run.call_args.kwargs["timeout"] == 10

    def test_definite_refusal_timeout_and_launch_failure(self):
        refused = SimpleNamespace(returncode=5, stdout="", stderr="Access is denied.")
        with patch("main.subprocess.run", return_value=refused):
            result = main.reboot_run_restart_command()
        assert result.kind == "failed"
        assert "exit code 5" in result.reason

        with patch(
            "main.subprocess.run",
            side_effect=subprocess.TimeoutExpired(["shutdown.exe"], 10),
        ):
            timed = main.reboot_run_restart_command()
        assert timed.kind == "uncertain"

        with patch(
            "main.subprocess.run", side_effect=OSError("not found")
        ):
            failed = main.reboot_run_restart_command()
        assert failed.kind == "failed"


# ---------------------------------------------------------------------------
# Cycle-level handoff and recovery
# ---------------------------------------------------------------------------


class TestCycleReboot:
    def test_default_off_never_checks_or_requests(self, monkeypatch, tmp_path):
        mocks, cfg = patch_normal_cycle(monkeypatch, tmp_path)
        cfg.windows_reboot_settings = make_settings(enabled=False)
        cfg.windows_reboot_enabled = False
        runner = MagicMock(side_effect=AssertionError("shutdown requested"))
        monkeypatch.setattr(main, "reboot_run_restart_command", runner)
        patch_clock(monkeypatch, at(5, 0))
        main.run_monitor_cycle(None, moment=at(5, 0))
        runner.assert_not_called()
        assert mocks["update_recording"].called
        assert not handoff.HandoffStateStore().read().exists

    def test_due_outside_schedule_runs_verified_handoff_once_and_holds(self, monkeypatch, tmp_path):
        mocks, cfg = patch_normal_cycle(monkeypatch, tmp_path)
        cfg.windows_reboot_settings = make_settings(after_days=0.5)
        workers = default_workers(monkeypatch)
        patch_clock(monkeypatch, at(5, 0), uptime=20 * 3600)
        schedule = tmp_path / "schedule.json"
        schedule.write_text('{"all": ["09:00-17:00"]}', encoding="utf-8")
        runner = MagicMock(return_value=outcome("accepted"))
        monkeypatch.setattr(main, "reboot_run_restart_command", runner)
        restore = MagicMock()
        monkeypatch.setattr(main, "restore_screen_state", restore)

        result = main.run_monitor_cycle(None, moment=at(5, 0))

        assert result == "held"
        runner.assert_called_once()
        assert all(w.stops == 1 for w in workers)
        assert workers[0].flushed == 1
        restore.assert_not_called()  # Screen Fix is off
        state = handoff.HandoffStateStore().read().state
        assert state["phase"] == "accepted"
        assert state["boot_identity"] == "boot-A"
        assert state["attempt_boot"] == "boot-A"
        assert not mocks["update_recording"].called

        # Same boot, later check: still held and never reissued.
        result2 = main.run_monitor_cycle(None, moment=at(5, 1))
        assert result2 == "held"
        runner.assert_called_once()
        assert not mocks["update_recording"].called

    def test_screen_fix_on_restores_and_verifies_before_submit(self, monkeypatch, tmp_path):
        mocks, cfg = patch_normal_cycle(monkeypatch, tmp_path)
        cfg.windows_reboot_settings = make_settings()
        cfg.screen_fix_enabled = True
        default_workers(monkeypatch)
        patch_clock(monkeypatch, at(5, 0))
        schedule = tmp_path / "schedule.json"
        schedule.write_text('{"all": ["09:00-17:00"]}', encoding="utf-8")
        runner = MagicMock(return_value=outcome("accepted"))
        monkeypatch.setattr(main, "reboot_run_restart_command", runner)
        restore = MagicMock()
        verify = MagicMock(return_value=True)
        monkeypatch.setattr(main, "restore_screen_state", restore)
        monkeypatch.setattr(main, "verify_launch_arrangement_restored", verify)

        main.run_monitor_cycle(None, moment=at(5, 0))
        restore.assert_called()
        verify.assert_called()
        runner.assert_called_once()

    def test_screen_restore_verification_failure_blocks_request(self, monkeypatch, tmp_path):
        mocks, cfg = patch_normal_cycle(monkeypatch, tmp_path)
        cfg.windows_reboot_settings = make_settings()
        cfg.screen_fix_enabled = True
        default_workers(monkeypatch)
        patch_clock(monkeypatch, at(5, 0))
        schedule = tmp_path / "schedule.json"
        schedule.write_text('{"all": ["09:00-17:00"]}', encoding="utf-8")
        runner = MagicMock()
        monkeypatch.setattr(main, "reboot_run_restart_command", runner)
        monkeypatch.setattr(main, "restore_screen_state", MagicMock())
        monkeypatch.setattr(main, "verify_launch_arrangement_restored", lambda: False)

        result = main.run_monitor_cycle(None, moment=at(5, 0))
        assert result is None
        runner.assert_not_called()
        state = handoff.HandoffStateStore().read().state
        assert state["phase"] == "failed"

    def test_outside_window_and_slept_window_defer_without_spending_attempt(self, monkeypatch, tmp_path):
        mocks, cfg = patch_normal_cycle(monkeypatch, tmp_path)
        cfg.windows_reboot_settings = make_settings(after_days=0.5)
        default_workers(monkeypatch)
        patch_clock(monkeypatch, at(5, 31), uptime=20 * 3600)
        schedule = tmp_path / "schedule.json"
        schedule.write_text('{"all": ["09:00-17:00"]}', encoding="utf-8")
        runner = MagicMock(return_value=outcome("accepted"))
        monkeypatch.setattr(main, "reboot_run_restart_command", runner)

        main.run_monitor_cycle(None, moment=at(5, 31))
        runner.assert_not_called()
        assert not handoff.HandoffStateStore().read().exists
        assert mocks["update_recording"].called

        # The second window (12 wall-clock hours later) is still eligible.
        main.run_monitor_cycle(None, moment=at(17, 0))
        runner.assert_called_once()

    def test_24_hour_setting_has_no_second_window(self, monkeypatch, tmp_path):
        mocks, cfg = patch_normal_cycle(monkeypatch, tmp_path)
        cfg.windows_reboot_settings = make_settings(after_days=1)
        default_workers(monkeypatch)
        patch_clock(monkeypatch, at(17, 0), uptime=30 * 3600)
        schedule = tmp_path / "schedule.json"
        schedule.write_text('{"all": ["09:00-17:00"]}', encoding="utf-8")
        runner = MagicMock()
        monkeypatch.setattr(main, "reboot_run_restart_command", runner)
        main.run_monitor_cycle(None, moment=at(17, 0))
        runner.assert_not_called()

    def test_absent_schedule_needs_opt_in_and_bad_schedule_vetoes(self, monkeypatch, tmp_path):
        mocks, cfg = patch_normal_cycle(monkeypatch, tmp_path)
        cfg.windows_reboot_settings = make_settings(allow_during_allowed_period=False)
        default_workers(monkeypatch)
        patch_clock(monkeypatch, at(5, 0))
        runner = MagicMock(return_value=outcome("accepted"))
        monkeypatch.setattr(main, "reboot_run_restart_command", runner)
        schedule = tmp_path / "schedule.json"

        # Missing Schedule: valid but needs inside-period opt-in.
        main.run_monitor_cycle(None, moment=at(5, 0))
        runner.assert_not_called()
        assert not handoff.HandoffStateStore().read().exists

        # With opt-in, missing Schedule is permitted.
        cfg.windows_reboot_settings = make_settings(allow_during_allowed_period=True)
        main._reboot_runtime_state = {"config": None}
        main.run_monitor_cycle(None, moment=at(5, 0))
        runner.assert_called_once()

    def test_bad_schedule_file_vetoes_even_with_opt_in(self, monkeypatch, tmp_path):
        mocks, cfg = patch_normal_cycle(monkeypatch, tmp_path)
        cfg.windows_reboot_settings = make_settings(allow_during_allowed_period=True)
        default_workers(monkeypatch)
        patch_clock(monkeypatch, at(5, 0))
        (tmp_path / "schedule.json").write_text("{broken", encoding="utf-8")
        runner = MagicMock()
        monkeypatch.setattr(main, "reboot_run_restart_command", runner)
        main.run_monitor_cycle(None, moment=at(5, 0))
        runner.assert_not_called()
        assert mocks["update_recording"].called

    def test_inside_allowed_period_defers_unless_opted_in(self, monkeypatch, tmp_path):
        mocks, cfg = patch_normal_cycle(monkeypatch, tmp_path)
        cfg.windows_reboot_settings = make_settings(allow_during_allowed_period=False)
        default_workers(monkeypatch)
        patch_clock(monkeypatch, at(5, 0))
        (tmp_path / "schedule.json").write_text(
            '{"all": ["04:00-06:00"]}', encoding="utf-8"
        )
        runner = MagicMock()
        monkeypatch.setattr(main, "reboot_run_restart_command", runner)
        main.run_monitor_cycle(None, moment=at(5, 0))
        runner.assert_not_called()
        assert mocks["update_recording"].called

    def test_preparation_failure_resumes_ordinary_work_and_never_retries(self, monkeypatch, tmp_path):
        mocks, cfg = patch_normal_cycle(monkeypatch, tmp_path)
        cfg.windows_reboot_settings = make_settings()
        recorder = FakeWorker(running=True, stop_ok=False)
        monkeypatch.setattr(main, "_recorder", recorder)
        monkeypatch.setattr(main, "_list_recorder", None)
        monkeypatch.setattr(main, "_cleanup_child", None)
        monkeypatch.setattr(main, "_broadcaster", None)
        patch_clock(monkeypatch, at(5, 0))
        (tmp_path / "schedule.json").write_text(
            '{"all": ["09:00-17:00"]}', encoding="utf-8"
        )
        runner = MagicMock()
        monkeypatch.setattr(main, "reboot_run_restart_command", runner)

        result = main.run_monitor_cycle(None, moment=at(5, 0))
        assert result is None
        runner.assert_not_called()
        assert recorder.stops == 1
        assert recorder.running is True  # surviving owned child is observed
        state = handoff.HandoffStateStore().read().state
        assert state["phase"] == "failed"
        assert "recorder" in state["reason"]
        assert mocks["update_recording"].called  # ordinary work resumed

        # The boot attempt is spent after durable preparation; no retry.
        mocks["update_recording"].reset_mock()
        result2 = main.run_monitor_cycle(None, moment=at(5, 1))
        assert result2 is None
        runner.assert_not_called()
        assert recorder.stops == 1
        assert mocks["update_recording"].called

    def test_expired_window_and_changed_schedule_cancel_without_request(self, monkeypatch, tmp_path):
        for case in ("window", "schedule"):
            monkeypatch.setattr(main, "_reboot_runtime_state", {"config": None})
            monkeypatch.setattr(main, "_reboot_clock_override", None)
            store = handoff.HandoffStateStore()
            if store.path and os.path.exists(store.path):
                os.remove(store.path)
            mocks, cfg = patch_normal_cycle(monkeypatch, tmp_path)
            cfg.windows_reboot_settings = make_settings()
            workers = default_workers(monkeypatch)
            patch_clock(monkeypatch, at(5, 0))
            schedule_path = tmp_path / "schedule.json"
            schedule_path.write_text('{"all": ["09:00-17:00"]}', encoding="utf-8")
            runner = MagicMock()
            monkeypatch.setattr(main, "reboot_run_restart_command", runner)

            def mutate(deadline, case=case, workers=workers):
                for worker in workers:
                    worker.running = False
                if case == "window":
                    main._reboot_clock_override = at(5, 31)
                else:
                    schedule_path.write_text("{bad", encoding="utf-8")
                return True, ""

            monkeypatch.setattr(main, "_reboot_stop_recording", mutate)
            main.run_monitor_cycle(None, moment=at(5, 0))
            runner.assert_not_called()
            state = handoff.HandoffStateStore().read().state
            assert state["phase"] == "canceled"
            assert "window" in state["reason"] or "Schedule" in state["reason"]

    def test_ctrl_c_before_submission_cancels_and_propagates(self, monkeypatch, tmp_path):
        mocks, cfg = patch_normal_cycle(monkeypatch, tmp_path)
        cfg.windows_reboot_settings = make_settings()
        default_workers(monkeypatch)
        patch_clock(monkeypatch, at(5, 0))
        (tmp_path / "schedule.json").write_text(
            '{"all": ["09:00-17:00"]}', encoding="utf-8"
        )
        runner = MagicMock()
        monkeypatch.setattr(main, "reboot_run_restart_command", runner)

        def interrupt(_deadline):
            raise KeyboardInterrupt

        monkeypatch.setattr(main, "_reboot_stop_recording", interrupt)
        with pytest.raises(KeyboardInterrupt):
            main.run_monitor_cycle(None, moment=at(5, 0))
        runner.assert_not_called()
        state = handoff.HandoffStateStore().read().state
        assert state["phase"] == "canceled"
        assert "user" in state["reason"]

    def test_durable_preparing_write_failure_disables_run_and_keeps_work(self, monkeypatch, tmp_path):
        mocks, cfg = patch_normal_cycle(monkeypatch, tmp_path)
        cfg.windows_reboot_settings = make_settings()
        default_workers(monkeypatch)
        patch_clock(monkeypatch, at(5, 0))
        (tmp_path / "schedule.json").write_text(
            '{"all": ["09:00-17:00"]}', encoding="utf-8"
        )
        runner = MagicMock()
        monkeypatch.setattr(main, "reboot_run_restart_command", runner)

        def fail_update(self, mutate, timeout=5.0):
            raise handoff.HandoffStateError("disk full")

        monkeypatch.setattr(handoff.HandoffStateStore, "update", fail_update)
        main.run_monitor_cycle(None, moment=at(5, 0))
        runner.assert_not_called()
        assert mocks["update_recording"].called
        assert not handoff.HandoffStateStore().read().exists
        # Reboot is disabled for this run after the failed durable write.
        mocks["update_recording"].reset_mock()
        main.run_monitor_cycle(None, moment=at(5, 1))
        runner.assert_not_called()

    def test_submitting_write_failure_makes_no_call_and_resumes(self, monkeypatch, tmp_path):
        mocks, cfg = patch_normal_cycle(monkeypatch, tmp_path)
        cfg.windows_reboot_settings = make_settings()
        default_workers(monkeypatch)
        patch_clock(monkeypatch, at(5, 0))
        (tmp_path / "schedule.json").write_text(
            '{"all": ["09:00-17:00"]}', encoding="utf-8"
        )
        runner = MagicMock()
        monkeypatch.setattr(main, "reboot_run_restart_command", runner)
        original_update = handoff.HandoffStateStore.update
        calls = {"n": 0}

        def fail_second(self, mutate, timeout=5.0):
            calls["n"] += 1
            if calls["n"] == 2:
                raise handoff.HandoffStateError("write failed at submitting")
            return original_update(self, mutate, timeout)

        monkeypatch.setattr(handoff.HandoffStateStore, "update", fail_second)
        main.run_monitor_cycle(None, moment=at(5, 0))
        runner.assert_not_called()
        assert mocks["update_recording"].called
        state = handoff.HandoffStateStore().read().state
        assert state["phase"] == "failed"
        assert "submitting" in state["reason"]
        assert state["attempt_boot"] == "boot-A"

    def test_definite_refusal_resumes_and_stays_spent(self, monkeypatch, tmp_path):
        mocks, cfg = patch_normal_cycle(monkeypatch, tmp_path)
        cfg.windows_reboot_settings = make_settings()
        default_workers(monkeypatch)
        patch_clock(monkeypatch, at(5, 0))
        (tmp_path / "schedule.json").write_text(
            '{"all": ["09:00-17:00"]}', encoding="utf-8"
        )
        runner = MagicMock(
            return_value=outcome("failed", "Windows refused (exit code 5)", 5)
        )
        monkeypatch.setattr(main, "reboot_run_restart_command", runner)
        main.run_monitor_cycle(None, moment=at(5, 0))
        assert runner.call_count == 1
        assert mocks["update_recording"].called
        state = handoff.HandoffStateStore().read().state
        assert state["phase"] == "failed"
        assert "refused" in state["reason"].lower()

        mocks["update_recording"].reset_mock()
        main.run_monitor_cycle(None, moment=at(5, 1))
        assert runner.call_count == 1
        assert mocks["update_recording"].called

    def test_uncertain_result_holds_without_reissue_and_logs_unconfirmed(self, monkeypatch, tmp_path, caplog):
        mocks, cfg = patch_normal_cycle(monkeypatch, tmp_path)
        cfg.windows_reboot_settings = make_settings()
        default_workers(monkeypatch)
        patch_clock(monkeypatch, at(5, 0))
        (tmp_path / "schedule.json").write_text(
            '{"all": ["09:00-17:00"]}', encoding="utf-8"
        )
        runner = MagicMock(
            return_value=outcome("uncertain", "the command timed out")
        )
        monkeypatch.setattr(main, "reboot_run_restart_command", runner)
        with caplog.at_level(logging.WARNING):
            assert main.run_monitor_cycle(None, moment=at(5, 0)) == "held"
            assert runner.call_count == 1
            assert "uncertain" in caplog.text
            caplog.clear()
            main._reboot_clock_override = at(5, 3)  # 180 seconds later
            assert main.run_monitor_cycle(None, moment=at(5, 3)) == "held"
            assert runner.call_count == 1
            assert "reboot unconfirmed" in caplog.text
            assert not mocks["update_recording"].called

    def test_runner_exception_after_submitting_is_treated_as_uncertain(self, monkeypatch, tmp_path):
        mocks, cfg = patch_normal_cycle(monkeypatch, tmp_path)
        cfg.windows_reboot_settings = make_settings()
        default_workers(monkeypatch)
        patch_clock(monkeypatch, at(5, 0))
        (tmp_path / "schedule.json").write_text(
            '{"all": ["09:00-17:00"]}', encoding="utf-8"
        )
        runner = MagicMock(side_effect=RuntimeError("lost result"))
        monkeypatch.setattr(main, "reboot_run_restart_command", runner)
        assert main.run_monitor_cycle(None, moment=at(5, 0)) == "held"
        state = handoff.HandoffStateStore().read().state
        assert state["phase"] == "submitting"
        assert "ambiguous" in state["reason"]
        assert not mocks["update_recording"].called

    def test_accepted_result_at_120_seconds_logs_unconfirmed_without_reissue(self, monkeypatch, tmp_path, caplog):
        mocks, cfg = patch_normal_cycle(monkeypatch, tmp_path)
        cfg.windows_reboot_settings = make_settings()
        default_workers(monkeypatch)
        patch_clock(monkeypatch, at(5, 0))
        (tmp_path / "schedule.json").write_text(
            '{"all": ["09:00-17:00"]}', encoding="utf-8"
        )
        runner = MagicMock(return_value=outcome("accepted"))
        monkeypatch.setattr(main, "reboot_run_restart_command", runner)
        with caplog.at_level(logging.INFO):
            main.run_monitor_cycle(None, moment=at(5, 0))
            caplog.clear()
            main._reboot_clock_override = at(5, 2)
            assert main.run_monitor_cycle(None, moment=at(5, 2)) == "held"
            assert "reboot unconfirmed" in caplog.text
            assert runner.call_count == 1

    def test_stale_preparing_same_boot_proves_no_request_and_resumes(self, monkeypatch, tmp_path):
        mocks, cfg = patch_normal_cycle(monkeypatch, tmp_path)
        cfg.windows_reboot_settings = make_settings()
        default_workers(monkeypatch)
        patch_clock(monkeypatch, at(5, 0), boot="boot-A")
        admin_state("preparing", boot="boot-A")
        runner = MagicMock()
        monkeypatch.setattr(main, "reboot_run_restart_command", runner)

        result = main.run_monitor_cycle(None, moment=at(5, 0))
        assert result is None
        runner.assert_not_called()
        assert mocks["update_recording"].called
        state = handoff.HandoffStateStore().read().state
        assert state["phase"] == "canceled"
        assert "stale preparing" in state["reason"]

    def test_same_boot_submitting_holds_even_when_reboot_off(self, monkeypatch, tmp_path):
        mocks, cfg = patch_normal_cycle(monkeypatch, tmp_path)
        cfg.windows_reboot_settings = make_settings(enabled=False)
        default_workers(monkeypatch)
        patch_clock(monkeypatch, at(5, 0), boot="boot-A")
        admin_state("submitting", boot="boot-A")
        runner = MagicMock()
        monkeypatch.setattr(main, "reboot_run_restart_command", runner)
        assert main.run_monitor_cycle(None, moment=at(5, 0)) == "held"
        runner.assert_not_called()
        assert not mocks["update_recording"].called

    def test_same_boot_accepted_holds_even_when_reboot_off(self, monkeypatch, tmp_path):
        mocks, cfg = patch_normal_cycle(monkeypatch, tmp_path)
        cfg.windows_reboot_settings = make_settings(enabled=False)
        default_workers(monkeypatch)
        patch_clock(monkeypatch, at(5, 0), boot="boot-A")
        admin_state("accepted", boot="boot-A")
        runner = MagicMock()
        monkeypatch.setattr(main, "reboot_run_restart_command", runner)

        result = main.run_monitor_cycle(None, moment=at(5, 0))
        assert result == "held"
        runner.assert_not_called()
        assert not mocks["update_recording"].called

    def test_corrupt_state_holds_starts_until_reconciled(self, monkeypatch, tmp_path):
        mocks, cfg = patch_normal_cycle(monkeypatch, tmp_path)
        cfg.windows_reboot_settings = make_settings()
        default_workers(monkeypatch)
        patch_clock(monkeypatch, at(5, 0))
        store = handoff.HandoffStateStore()
        os.makedirs(store.directory, exist_ok=True)
        Path(store.path).write_text("{corrupt", encoding="utf-8")
        runner = MagicMock()
        monkeypatch.setattr(main, "reboot_run_restart_command", runner)

        assert main.run_monitor_cycle(None, moment=at(5, 0)) == "held"
        runner.assert_not_called()
        assert not mocks["update_recording"].called

    def test_true_new_boot_clears_prior_hold_and_allows_new_attempt(self, monkeypatch, tmp_path):
        mocks, cfg = patch_normal_cycle(monkeypatch, tmp_path)
        cfg.windows_reboot_settings = make_settings(enabled=False)
        patch_clock(monkeypatch, at(5, 0), boot="boot-B")
        admin_state("accepted", boot="boot-A")
        # Disabled config: new boot clears the hold and ordinary work runs.
        main.run_monitor_cycle(None, moment=at(5, 0))
        state = handoff.HandoffStateStore().read().state
        assert state["phase"] == "idle"
        assert state["boot_identity"] == "boot-B"
        assert mocks["update_recording"].called

        # Enabled on the new boot: a fresh attempt is permitted.
        monkeypatch.setattr(main, "_reboot_runtime_state", {"config": None})
        cfg.windows_reboot_settings = make_settings()
        default_workers(monkeypatch)
        patch_clock(monkeypatch, at(5, 0), boot="boot-B", uptime=20 * 3600)
        (tmp_path / "schedule.json").write_text(
            '{"all": ["09:00-17:00"]}', encoding="utf-8"
        )
        runner = MagicMock(return_value=outcome("accepted"))
        monkeypatch.setattr(main, "reboot_run_restart_command", runner)
        main.run_monitor_cycle(None, moment=at(5, 0))
        runner.assert_called_once()
        assert handoff.HandoffStateStore().read().state["boot_identity"] == "boot-B"

    def test_independent_writer_defers_before_preparation_without_spending_attempt(self, monkeypatch, tmp_path):
        mocks, cfg = patch_normal_cycle(monkeypatch, tmp_path)
        cfg.windows_reboot_settings = make_settings()
        default_workers(monkeypatch)
        patch_clock(monkeypatch, at(5, 0))
        (tmp_path / "schedule.json").write_text(
            '{"all": ["09:00-17:00"]}', encoding="utf-8"
        )
        runner = MagicMock(return_value=outcome("accepted"))
        monkeypatch.setattr(main, "reboot_run_restart_command", runner)
        scan = handoff.WriterScan(
            True,
            (("daily_cleanup.py", handoff.ProcessIdentity(900, 1.0, "python.exe")),),
            "",
        )
        with patch("core.handoff.scan_supported_writers", return_value=scan):
            main.run_monitor_cycle(None, moment=at(5, 0))
        runner.assert_not_called()
        assert not handoff.HandoffStateStore().read().exists
        assert mocks["update_recording"].called

    def test_rehearsal_never_checks_or_requests_and_helpers_do_not_reboot(self, monkeypatch, tmp_path):
        mocks, cfg = patch_normal_cycle(monkeypatch, tmp_path)
        cfg.windows_reboot_settings = make_settings()
        default_workers(monkeypatch)
        patch_clock(monkeypatch, at(5, 0))
        runner = MagicMock()
        monkeypatch.setattr(main, "reboot_run_restart_command", runner)
        # Rehearsal path skips the reboot check entirely.
        monkeypatch.setattr(main, "perform_telegram_actions", MagicMock(return_value=True))
        monkeypatch.setattr(main, "is_telegram_running", MagicMock(return_value=False))
        monkeypatch.setattr(main, "launch_telegram", MagicMock(return_value=True))
        main.run_monitor_cycle(None, moment=at(5, 0), dry_run=True)
        runner.assert_not_called()
        assert not handoff.HandoffStateStore().read().exists


# ---------------------------------------------------------------------------
# Startup hold, single instance, helpers
# ---------------------------------------------------------------------------


class TestStartupAndEntryPoints:
    def test_duplicate_normal_launch_is_rejected_before_normal_work(self, monkeypatch, caplog):
        guard = handoff.SingleInstanceGuard.acquire()
        assert guard is not None
        monkeypatch.setattr(main, "config", make_config())
        monkeypatch.setattr(main, "validate_schedule_at_startup", MagicMock(return_value=None))
        monkeypatch.setattr(main, "set_dpi_awareness", MagicMock())
        try:
            with caplog.at_level(logging.ERROR):
                code = main.main()
            assert code == 1
            assert "already running" in caplog.text
            main.set_dpi_awareness.assert_not_called()
        finally:
            guard.release()

    def test_fresh_start_same_boot_accepted_held_skips_normal_startup(self, monkeypatch, tmp_path, caplog):
        admin_state("accepted", boot="boot-A")
        cfg = make_config(settings=make_settings(enabled=False))
        monkeypatch.setattr(main, "config", cfg)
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
            result = main.main()
        assert result == 0
        assert "held" in caplog.text
        main.prepare_broadcast.assert_not_called()
        main.run_monitor_cycle.assert_not_called()

    def test_fresh_start_same_boot_logs_unconfirmed_after_120_seconds(self, monkeypatch, tmp_path, caplog):
        admin_state(
            "accepted",
            boot="boot-A",
            submitted_at_epoch=at(5, 0).timestamp(),
        )
        cfg = make_config(settings=make_settings(enabled=False))
        monkeypatch.setattr(main, "config", cfg)
        monkeypatch.setattr(main, "validate_schedule_at_startup", MagicMock(return_value=None))
        monkeypatch.setattr(main, "set_dpi_awareness", MagicMock())
        monkeypatch.setattr(main, "log_startup_locations", MagicMock())
        monkeypatch.setattr(main, "log_recording_startup", MagicMock())
        monkeypatch.setattr(main, "reboot_boot_identity", lambda: "boot-A")
        monkeypatch.setattr(main, "time", MagicMock(sleep=MagicMock(side_effect=KeyboardInterrupt)))
        monkeypatch.setattr(
            main, "_reboot_current_moment", lambda *_args: at(5, 3)
        )
        with caplog.at_level(logging.WARNING):
            main.main()
        assert "reboot unconfirmed" in caplog.text

    def test_fresh_start_new_boot_clears_hold_and_runs_startup(self, monkeypatch, tmp_path):
        admin_state("accepted", boot="boot-A")
        cfg = make_config(settings=make_settings(enabled=False))
        monkeypatch.setattr(main, "config", cfg)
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
        main.main()
        main.prepare_broadcast.assert_called_once()
        main.run_monitor_cycle.assert_called_once()
        state = handoff.HandoffStateStore().read().state
        assert state["phase"] == "idle"
        assert state["boot_identity"] == "boot-B"

    def test_record_streams_refuses_new_start_during_handoff(self, monkeypatch, tmp_path):
        import record_streams

        admin_state("preparing", boot="boot-A")
        monkeypatch.setattr(record_streams, "load_dotenv", MagicMock())
        settings = SimpleNamespace(log_level="INFO")
        monkeypatch.setattr(record_streams, "load_streams_settings", MagicMock(return_value=settings))
        monkeypatch.setattr(record_streams, "configure_logging", MagicMock())
        monkeypatch.setattr(record_streams, "install_stop_signal", MagicMock())
        monkeypatch.setattr(record_streams, "_log_startup", MagicMock())
        monkeypatch.setattr(record_streams, "build_engine_settings", MagicMock(return_value=None))
        monkeypatch.setattr(record_streams, "ffmpeg_available", MagicMock(side_effect=AssertionError("should refuse earlier")))
        assert record_streams.main() == 1

    def test_record_streams_stops_safely_on_handoff_request(self, monkeypatch, tmp_path):
        import record_streams

        settings = SimpleNamespace(
            log_level="INFO",
            list_url="http://list",
            poll_seconds=1.0,
        )
        monkeypatch.setattr(record_streams, "load_dotenv", MagicMock())
        monkeypatch.setattr(record_streams, "load_streams_settings", MagicMock(return_value=settings))
        monkeypatch.setattr(record_streams, "configure_logging", MagicMock())
        monkeypatch.setattr(record_streams, "install_stop_signal", MagicMock())
        monkeypatch.setattr(record_streams, "_log_startup", MagicMock())
        monkeypatch.setattr(record_streams, "build_engine_settings", MagicMock(return_value=None))
        monkeypatch.setattr(record_streams, "ffmpeg_available", MagicMock(return_value=True))
        monkeypatch.setattr(record_streams, "load_day_schedule", MagicMock(return_value=None))
        farm = MagicMock()
        monkeypatch.setattr(record_streams, "ListRecorderFarm", MagicMock(return_value=farm))
        monkeypatch.setattr(record_streams, "_sleep_rest_of_poll", MagicMock())

        def read_entries(address, timeout):
            admin_state("preparing", boot="boot-A")
            return []

        monkeypatch.setattr(record_streams, "read_list_entries", read_entries)
        monkeypatch.setattr(record_streams.time, "monotonic", lambda: 0.0)
        assert record_streams.main() == 0
        farm.stop_all.assert_called_once()
        assert os.path.isfile(
            os.path.join(handoff.acks_directory(), f"ack-{os.getpid()}.json")
        )

    def test_daily_cleanup_refuses_new_start_and_acknowledges_safe_stop(self, monkeypatch, tmp_path):
        import daily_cleanup
        from core import cleanup_engine

        admin_state("preparing", boot="boot-A")
        # New run refused while handoff is active.
        assert daily_cleanup.run_hand_run(str(tmp_path / "Clips-20240101")) == cleanup_engine.EXIT_STOPPED
        handoff.HandoffStateStore().update(
            lambda _c: handoff.new_state("idle", boot_identity="boot-A")
        )
        (tmp_path / "Clips-20240101").mkdir()

        class FakeEngine:
            def __init__(self, *args, **kwargs):
                self.stop_requested = kwargs.get("stop_requested")
                assert kwargs.get("gate")._stop_requested is not None

            def run(self):
                admin_state("preparing", boot="boot-A")
                assert self.stop_requested() is True
                return cleanup_engine.DayResult(
                    exit_code=cleanup_engine.EXIT_STOPPED,
                    summary=None,
                    messages=(),
                    reason="stopped safely",
                )

        cfg = SimpleNamespace(
            cleanup_gate="off",
            cleanup_gate_count=2,
            cleanup_gate_settle_seconds=0,
            cleanup_gate_poll_seconds=1,
            empty_clips="drop",
            pictureless_day_file="black",
            thin_days="keep-going",
            stray_day_file="adopt",
            leftover_originals="finish",
        )
        monkeypatch.setattr(daily_cleanup, "config", SimpleNamespace(Config=lambda: cfg))
        monkeypatch.setattr(daily_cleanup, "disk_rule_from_settings", lambda: SimpleNamespace(ignore=True, warn_bytes=0, stop_bytes=0))
        monkeypatch.setattr(daily_cleanup, "tool_path_from_settings", lambda: "ffmpeg")
        monkeypatch.setattr(daily_cleanup, "untrunc_path_from_settings", lambda: "untrunc")
        monkeypatch.setattr(daily_cleanup, "DayCleanup", FakeEngine)
        monkeypatch.setattr(daily_cleanup, "print_result", MagicMock())
        code = daily_cleanup.run_hand_run(str(tmp_path / "Clips-20240101"))
        assert code == cleanup_engine.EXIT_STOPPED
        assert os.path.isfile(os.path.join(handoff.acks_directory(), f"ack-{os.getpid()}.json"))

    def test_legacy_tools_refuse_new_work_during_handoff(self, monkeypatch, tmp_path):
        import move_old_recordings
        import sort_legacy_participant_recordings

        admin_state("preparing", boot="boot-A")
        monkeypatch.setattr(move_old_recordings, "configure_logging", MagicMock())
        monkeypatch.setattr(move_old_recordings, "load_dotenv", MagicMock())
        assert move_old_recordings.main([str(tmp_path)]) == move_old_recordings.EXIT_REFUSED
        stderr = io.StringIO()
        code = sort_legacy_participant_recordings.main(
            ["--preview", str(tmp_path)], stderr=stderr
        )
        assert code == sort_legacy_participant_recordings.EXIT_PROBLEM
        assert "handoff" in stderr.getvalue().lower()

    def test_dry_run_and_check_obs_paths_do_not_request_reboot(self, monkeypatch, tmp_path):
        cfg = make_config(settings=make_settings())
        monkeypatch.setattr(main, "config", cfg)
        monkeypatch.setattr(main, "validate_schedule_at_startup", MagicMock(return_value=None))
        monkeypatch.setattr(main, "check_report", MagicMock(return_value=(["x"], True)))
        monkeypatch.setattr(main, "reboot_run_restart_command", MagicMock(side_effect=AssertionError))
        monkeypatch.setattr(main, "sys", MagicMock(argv=["main.py", "--check-obs"]))
        with pytest.raises(SystemExit):
            main.main()
        main.reboot_run_restart_command.assert_not_called()


# ---------------------------------------------------------------------------
# Cooperative worker contracts
# ---------------------------------------------------------------------------


class TestCooperativeWorkers:
    def test_real_recorder_cooperative_stop_never_force_kills_a_hung_child(self, tmp_path):
        settings = RecorderSettings(
            stream_url="http://example.test/live",
            output_dir=str(tmp_path),
            clip_seconds=900,
            reconnect_seconds=5.0,
            ffmpeg_path="ffmpeg",
        )
        rec = Recorder(settings)

        class Child:
            pid = 3333

            def __init__(self, quits):
                self.quits = quits
                self.alive = True
                self.stdin = io.BytesIO()
                self.terminated = 0
                self.killed = 0

            def poll(self):
                return None if self.alive else 0

            def wait(self, timeout=None):
                if self.quits:
                    self.alive = False
                    return 0
                raise subprocess.TimeoutExpired("ffmpeg", timeout)

            def terminate(self):
                self.terminated += 1

            def kill(self):
                self.killed += 1

        hung = Child(quits=False)
        rec._child = hung
        assert rec.stop_cooperatively(0.01) is False
        assert hung.terminated == 0 and hung.killed == 0
        assert rec._child is hung  # live handle kept for observed state

        graceful = Child(quits=True)
        rec._child = graceful
        assert rec.stop_cooperatively(1.0) is True
        assert graceful.stdin.getvalue() == b"q"
        assert graceful.terminated == 0 and graceful.killed == 0
        assert rec._child is None

    def test_list_recorder_cooperative_stop_requires_exit_and_no_descendants(self, monkeypatch, tmp_path):
        import main as m

        class Child:
            pid = 4242
            create_time = None

            def __init__(self):
                self.alive = True

            def poll(self):
                return None if self.alive else 0

        child = Child()
        clock = {"now": 0.0}

        def sleep(seconds):
            clock["now"] += seconds
            child.alive = False

        ask = MagicMock(side_effect=lambda pid: child.alive and setattr(child, "alive", False) or True)
        supervisor = m.ListRecorderSupervisor(
            program_path=r"C:\App\record_streams.py",
            interpreter=r"C:\Python\python.exe",
            spawn=MagicMock(return_value=child),
            ask=ask,
            clock=lambda: clock["now"],
            sleep=sleep,
        )
        supervisor.start()
        ok, reason = supervisor.stop_cooperatively(10, clock=lambda: clock["now"], sleep=sleep)
        assert ok, reason
        assert not supervisor.is_running()

        # A non-zero child exit with no safe-stop ack fails the clean contract.
        class BadChild(Child):
            def __init__(self):
                super().__init__()
                self.alive = False

            def poll(self):
                return 7

        bad = m.ListRecorderSupervisor(
            spawn=MagicMock(return_value=BadChild()),
            ask=MagicMock(return_value=True),
            clock=lambda: 0.0,
            sleep=lambda _s: None,
        )
        bad.start()
        ok, reason = bad.stop_cooperatively(1, clock=lambda: 0.0, sleep=lambda _s: None)
        assert not ok
        assert "exited with code 7" in reason

    def test_cleanup_child_cooperative_stop_waits_for_ack_and_verifies_exit(self, monkeypatch, tmp_path):
        import main as m

        class Child:
            pid = 5151
            create_time = 99.0

            def __init__(self):
                self.alive = True
                self.code = 1

            def poll(self):
                return None if self.alive else self.code

        child = Child()
        clock = {"now": 0.0}

        def sleep(_seconds):
            handoff.write_safe_stop_ack(
                "daily_cleanup",
                handoff.ProcessIdentity(5151, 99.0),
                day_folder=r"D:\Recordings\Clips-20240101",
            )
            child.alive = False

        cleanup = m.CleanupChild(
            spawn=MagicMock(return_value=child),
            ask=MagicMock(),
            clock=lambda: clock["now"],
            sleep=sleep,
        )
        assert cleanup.start(r"D:\Recordings\Clips-20240101") is True
        ok, reason = cleanup.stop_cooperatively(
            10, clock=lambda: clock["now"], sleep=sleep
        )
        assert ok, reason
        assert not cleanup.is_running()
        cleanup._ask.assert_not_called()  # no signal, no terminate, no kill

    def test_cleanup_engine_stops_between_whole_people_without_completion(self, tmp_path):
        from test_cleanup_engine import (
            FakeClock,
            FakeRecordingTool,
            make_engine,
            write_clip,
        )
        from core.cleanup_engine import DAY_NOTE_NAME

        day_folder = tmp_path / "Clips-20260105"
        day_folder.mkdir()
        tool = FakeRecordingTool()
        clock = FakeClock()
        bin_folder = tmp_path / "bin"
        bin_folder.mkdir()
        alice_folder = day_folder / "Alice"
        bob_folder = day_folder / "Bob"
        alice_folder.mkdir()
        bob_folder.mkdir()
        alice = write_clip(
            alice_folder, "Alice_260105_230000.mp4", tool, frames=300, seconds=10.0
        )
        bob = write_clip(
            bob_folder, "Bob_260105_233000.mp4", tool, frames=300, seconds=10.0
        )

        engine = make_engine(day_folder, tool, bin_folder, clock)
        calls = {"n": 0}

        def stop_before_second():
            calls["n"] += 1
            return calls["n"] >= 2

        engine._stop_requested = stop_before_second
        result = engine.run()

        assert result.exit_code == cleanup_engine.EXIT_STOPPED
        # First whole person finished publication/disposition; second untouched.
        assert (day_folder / "Alice_20260105_230000.mp4").is_file()
        assert not alice.exists()
        assert bob.is_file()
        assert bob_folder.is_dir()
        note = (day_folder / DAY_NOTE_NAME).read_text(encoding="utf-8")
        assert "COMPLETE" not in note
        assert "planned Windows reboot" in note

    def test_confirmed_csv_event_survives_locked_publish_for_handoff_replay(self, tmp_path):
        output = tmp_path / "Recordings"
        claims = RecordingClaimBook(str(output), "")
        day = datetime.date(2026, 1, 5)
        prepared = claims.prepare(day, "Alice", "Alice")
        assert prepared.ok
        book = RecordingIdentityBook(str(output), claim_book=claims)
        day_folder = book.day_folder_path(day)
        os.makedirs(day_folder, exist_ok=True)
        started = recording_identity.format_started_at(
            datetime.datetime.now().astimezone()
        )
        first = book.begin_attempt(day, "Alice", "123", started, day_folder)
        first_result = book.confirm_attempt(first, "Alice/Alice_1.mp4")
        assert first_result.event_durable and first_result.published
        csv_path = os.path.join(str(day_folder), IDENTITY_CSV_NAME)
        before = Path(csv_path).read_bytes()

        second = book.begin_attempt(day, "Alice", None, started, day_folder)
        original_publish = book._publish_csv_locked
        book._publish_csv_locked = lambda _day, _text: (False, "locked destination")
        try:
            locked = book.confirm_attempt(second, "Alice/Alice_2.mp4")
        finally:
            book._publish_csv_locked = original_publish
        assert locked.event_durable and not locked.published
        # Previous complete CSV is unchanged; both events stay durable for replay.
        assert Path(csv_path).read_bytes() == before
        assert len(book.confirmed_events(day)) == 2
        assert book.retry_publish(day) is True
        text = Path(csv_path).read_text(encoding="utf-8")
        assert "Alice/Alice_1.mp4" in text
        assert "Alice/Alice_2.mp4" in text
        assert text.count("recording_date") == 1


class TestBroadcastStopDeadline:
    def test_stuck_broadcast_stop_returns_before_deadline_expiry(self, monkeypatch):
        import threading
        import time

        release = threading.Event()
        calls = []

        class StuckBroadcaster:
            def stop(self):
                calls.append(True)
                release.wait(5.0)

        monkeypatch.setattr(main, "_broadcaster", StuckBroadcaster())
        started = time.monotonic()
        ok, reason = main._reboot_stop_broadcast(started + 0.05)
        elapsed = time.monotonic() - started
        release.set()

        assert ok is False
        assert calls == [True]
        assert "budget" in reason
        assert elapsed < 0.5

    def test_expired_deadline_does_not_call_broadcast_stop(self, monkeypatch):
        import time

        calls = []

        class Broadcaster:
            def stop(self):
                calls.append(True)

        monkeypatch.setattr(main, "_broadcaster", Broadcaster())
        ok, reason = main._reboot_stop_broadcast(time.monotonic() - 1.0)
        assert ok is False
        assert calls == []
        assert "budget expired" in reason
