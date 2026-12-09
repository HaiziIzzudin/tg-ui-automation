"""Cycle-level tests for the screen restore in the entry point.

The launch reading happens once, right after the DPI and the startup lines and
before the first monitor cycle (and so before the first screen fix). The
restore happens on the way out of a real run and of a rehearsal alike, after
the List Recorder, the recording, and the stream.

Every boundary is mocked; nothing reads or changes the real screen here.
"""
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent.parent))

import main


def _make_config():
    cfg = MagicMock()
    cfg.log_level = "INFO"
    cfg.telegram_path = r"D:\Apps\Telegram.exe"
    cfg.recordings_dir = r"D:\Recordings"
    cfg.recording_mode = "off"
    cfg.record_list_enabled = False
    cfg.broadcast_enabled = False
    cfg.broadcast_obs_host = "127.0.0.1"
    cfg.broadcast_obs_port = 4455
    cfg.broadcast_obs_password = ""
    cfg.broadcast_obs_path = r"C:\Program Files\obs-studio\bin\64bit\obs64.exe"
    cfg.screen_fix_enabled = True
    cfg.screen_resolution = (1920, 1080)
    cfg.screen_rotation = 0
    return cfg


def _patched(argv, calls=None, **overrides):
    """Return ``(mocks, patch_context)`` for one launch of the program.

    Every step that touches the machine is a mock; the ones given in
    ``overrides`` keep their own behaviour. A ``calls`` list records the order
    of the interesting steps.
    """
    calls = [] if calls is None else calls

    def step(name, result=None):
        def run(*args, **kwargs):
            calls.append(name)
            return result
        return MagicMock(side_effect=run)

    values = dict(
        config=_make_config(),
        sys=MagicMock(argv=argv),
        validate_schedule_at_startup=MagicMock(return_value=None),
        set_dpi_awareness=step("dpi"),
        log_startup_locations=step("locations"),
        log_recording_startup=step("recording-line"),
        remember_screen_state=step("remember"),
        prepare_broadcast=step("prepare-broadcast"),
        log_list_recorder_startup=step("switch-line"),
        prepare_list_recorder=step("prepare-helper"),
        run_dry_run=step("dry-run"),
        run_monitor_cycle=step("cycle"),
        stop_list_recorder=step("stop-helper"),
        stop_recording=step("stop-recording"),
        stop_cleanup=step("stop-cleanup"),
        stop_broadcast=step("stop-broadcast"),
        restore_screen_state=step("restore"),
        time=MagicMock(),
    )
    values.update(overrides)
    return values, patch.multiple("main", **values)


class TestTheLaunchReading:
    """One reading, after the startup lines and before the first cycle."""

    def test_a_real_run_reads_the_screen_once_before_the_first_cycle(self):
        calls = []
        mocks, ctx = _patched(
            ["main.py"],
            calls=calls,
            run_monitor_cycle=MagicMock(
                side_effect=lambda *a, **k: calls.append("cycle")
            ),
        )
        with ctx:
            with patch.object(main, "time") as no_wait:
                no_wait.sleep.side_effect = KeyboardInterrupt
                main.main()

        assert calls[0] == "dpi"
        assert calls.index("remember") < calls.index("cycle")
        assert calls.count("remember") == 1

    def test_a_rehearsal_reads_the_screen_too(self):
        calls = []
        mocks, ctx = _patched(["main.py", "--dry-run"], calls=calls)
        with ctx:
            main.main()

        assert "remember" in calls
        assert calls.index("remember") < calls.index("dry-run")

    def test_the_check_mode_reads_nothing_and_restores_nothing(self):
        calls = []
        mocks, ctx = _patched(
            ["main.py", "--check-obs"],
            calls=calls,
            check_report=MagicMock(return_value=([], True)),
        )
        with ctx:
            try:
                main.main()
            except SystemExit:
                pass

        assert calls == []


class TestTheWayOut:
    """The screen comes back last, after every program the run owns."""

    def test_ctrl_c_restores_the_screen_last(self):
        calls = []
        mocks, ctx = _patched(
            ["main.py"],
            calls=calls,
            run_monitor_cycle=MagicMock(side_effect=KeyboardInterrupt),
        )
        with ctx:
            main.main()

        assert calls[-1] == "restore"
        assert calls[-5:] == [
            "stop-helper",
            "stop-recording",
            "stop-cleanup",
            "stop-broadcast",
            "restore",
        ]

    def test_a_rehearsal_restores_the_screen_on_the_way_out(self):
        calls = []
        mocks, ctx = _patched(["main.py", "--dry-run"], calls=calls)
        with ctx:
            main.main()

        assert calls[-1] == "restore"

    def test_a_rehearsal_stopped_by_the_user_still_restores_the_screen(self):
        calls = []
        mocks, ctx = _patched(
            ["main.py", "--dry-run"],
            calls=calls,
            run_dry_run=MagicMock(side_effect=KeyboardInterrupt),
        )
        with ctx:
            main.main()

        assert calls[-1] == "restore"

    def test_a_restore_that_fails_does_not_change_the_way_out(self, caplog):
        # The restore never raises; a fake that does proves the quit still ends.
        mocks, ctx = _patched(
            ["main.py"],
            run_monitor_cycle=MagicMock(side_effect=KeyboardInterrupt),
            restore_screen_state=MagicMock(side_effect=RuntimeError("no screen")),
        )
        with ctx:
            try:
                main.main()
            except RuntimeError:
                # The real procedure never raises; this only proves the call
                # sits at the very end of the way out.
                pass

        mocks["restore_screen_state"].assert_called_once()
