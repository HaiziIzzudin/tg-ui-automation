"""Tests for the Screen Fix Switch, ``SCREEN_FIX_ENABLED``.

One switch, on by default. Off means the screen is an Unmanaged Screen: the
automator never checks it in a cycle, never reads its Launch Arrangement at
startup, and never puts anything back on the way out — the Ctrl+C path and the
rehearsal's finishing path alike. Nothing else is gated: recording, the List
Recorder, broadcasting, and every window step keep running.

The one screen access an off run has is a single startup reading, used only to
say whether the screen already matches ``SCREEN_RESOLUTION`` and
``SCREEN_ROTATION``. A matching screen gets no extra line; a differing one gets
one line, once per run; a reading that fails says nothing at all.

No test touches a real screen: the fakes come from ``tests/test_screen_fix.py``
and the cycle boundary mocks from ``tests/test_screen_fix_cycle.py``.
"""
import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import main
from core.config import Config

from test_screen_fix import (
    FakeDisplay,
    FakeModeList,
    FakeScreenMetrics,
    FakeSizeTool,
)
from test_screen_fix_cycle import _OPEN, _boundary_mocks, at


OFF_LINE = (
    "Screen Fix switch: off. The screen is left exactly as it is: nothing is "
    "adjusted, and nothing is put back when this run ends."
)

ON_LINE = (
    "Screen Fix switch: on. The screen is enforced at 1920x1080 with Rotation "
    "0 deg, and put back the way it was found when this run ends."
)


def _cfg(enabled=True, resolution=(1920, 1080), rotation=0):
    """The startup-path settings a launch reads: the switch and its two numbers."""
    return SimpleNamespace(
        screen_fix_enabled=enabled,
        screen_resolution=resolution,
        screen_rotation=rotation,
        broadcast_enabled=False,
    )


def _cycle_cfg(enabled):
    """The settings one monitor cycle reads."""
    cfg = MagicMock()
    cfg.screen_fix_enabled = enabled
    cfg.screen_resolution = (1920, 1080)
    cfg.screen_rotation = 0
    cfg.scale_factor = 1.0
    cfg.refresh_scale_factor = MagicMock(return_value=1.0)
    cfg.second_window_title = "second"
    cfg.second_window_retry_limit = 3
    cfg.click_retry_interval = 0
    return cfg


def _screen_lines(caplog):
    """The Screen Fix lines this module's logger wrote, in order."""
    return [
        record.getMessage() for record in caplog.records
        if record.name == "main"
        and record.getMessage().startswith("Screen Fix switch: ")
    ]


def _main_lines(caplog):
    """Every line this module's logger wrote, in order."""
    return [record.getMessage() for record in caplog.records if record.name == "main"]


def _read_screen(config, display, metrics):
    """Run the one startup reading with the fakes tied together."""
    with patch.object(main, "config", config), \
            patch("main.rotatescreen") as fake_module, \
            patch("main.read_screen_size", metrics):
        fake_module.get_primary_display.return_value = display
        main.report_unmanaged_screen()


# ---------------------------------------------------------------------------
# The setting
# ---------------------------------------------------------------------------

class TestTheSetting:
    """Read once at startup, on by default, empty equals missing."""

    def test_a_missing_line_means_on_and_says_nothing(self, monkeypatch, caplog):
        monkeypatch.delenv("SCREEN_FIX_ENABLED", raising=False)

        with caplog.at_level(logging.WARNING):
            config = Config()

        assert config.screen_fix_enabled is True
        assert not [
            r for r in caplog.records if "SCREEN_FIX_ENABLED" in r.getMessage()
        ]

    @pytest.mark.parametrize("word", ["true", "TRUE", "True", "1", "yes", "On", "  on  "])
    def test_the_on_words_turn_it_on(self, monkeypatch, word):
        monkeypatch.setenv("SCREEN_FIX_ENABLED", word)
        assert Config().screen_fix_enabled is True

    @pytest.mark.parametrize("word", ["false", "FALSE", "False", "0", "no", "Off", "  OFF\n"])
    def test_the_off_words_turn_it_off(self, monkeypatch, word):
        monkeypatch.setenv("SCREEN_FIX_ENABLED", word)
        assert Config().screen_fix_enabled is False

    @pytest.mark.parametrize("blank", ["", "   ", "\t"])
    def test_a_blank_line_is_the_same_as_a_missing_line(
        self, monkeypatch, caplog, blank
    ):
        monkeypatch.setenv("SCREEN_FIX_ENABLED", blank)

        with caplog.at_level(logging.WARNING):
            config = Config()

        assert config.screen_fix_enabled is True
        assert not [
            r for r in caplog.records if "SCREEN_FIX_ENABLED" in r.getMessage()
        ]

    @pytest.mark.parametrize("bad", ["sometimes", "2", "maybe", "-1"])
    def test_a_bad_value_warns_once_naming_the_setting_then_on(
        self, monkeypatch, caplog, bad
    ):
        monkeypatch.setenv("SCREEN_FIX_ENABLED", bad)

        with caplog.at_level(logging.WARNING):
            config = Config()

        assert config.screen_fix_enabled is True
        warnings = [
            r for r in caplog.records if "SCREEN_FIX_ENABLED" in r.getMessage()
        ]
        assert len(warnings) == 1
        message = warnings[0].getMessage()
        for accepted in ("true", "false", "1", "0", "yes", "no", "on", "off"):
            assert accepted in message

    def test_a_change_after_startup_is_not_picked_up(self, monkeypatch):
        monkeypatch.setenv("SCREEN_FIX_ENABLED", "off")
        config = Config()

        monkeypatch.setenv("SCREEN_FIX_ENABLED", "on")

        assert config.screen_fix_enabled is False

    def test_the_two_screen_numbers_are_still_read_and_validated_when_off(
        self, monkeypatch
    ):
        monkeypatch.setenv("SCREEN_FIX_ENABLED", "off")
        monkeypatch.setenv("SCREEN_RESOLUTION", "1600x900")
        monkeypatch.setenv("SCREEN_ROTATION", "270")

        config = Config()

        assert config.screen_fix_enabled is False
        assert config.screen_resolution == (1600, 900)
        assert config.screen_rotation == 270

    def test_a_bad_resolution_and_rotation_still_fall_back_when_off(
        self, monkeypatch, caplog
    ):
        monkeypatch.setenv("SCREEN_FIX_ENABLED", "off")
        monkeypatch.setenv("SCREEN_RESOLUTION", "nonsense")
        monkeypatch.setenv("SCREEN_ROTATION", "45")

        with caplog.at_level(logging.WARNING):
            config = Config()

        assert config.screen_resolution == (1920, 1080)
        assert config.screen_rotation == 0


# ---------------------------------------------------------------------------
# The one startup line
# ---------------------------------------------------------------------------

class TestTheSwitchLine:
    """One line in both states, in place of the old Launch Arrangement line."""

    def test_on_names_both_numbers_from_the_settings(self, caplog):
        with patch.object(main, "config", _cfg()), \
                patch.object(main, "remember_screen_state") as remember, \
                caplog.at_level(logging.INFO, logger="main"):
            main.log_screen_fix_startup()

        assert _screen_lines(caplog) == [ON_LINE]
        remember.assert_called_once_with()

    def test_on_takes_the_numbers_the_user_wrote(self, caplog):
        with patch.object(main, "config", _cfg(True, (1600, 900), 90)), \
                patch.object(main, "remember_screen_state"), \
                caplog.at_level(logging.INFO, logger="main"):
            main.log_screen_fix_startup()

        assert _screen_lines(caplog) == [
            "Screen Fix switch: on. The screen is enforced at 1600x900 with "
            "Rotation 90 deg, and put back the way it was found when this run "
            "ends."
        ]

    def test_off_is_one_line_and_never_claims_the_screen_was_checked(self, caplog):
        with patch.object(main, "config", _cfg(False)), \
                patch.object(main, "report_unmanaged_screen") as reading, \
                caplog.at_level(logging.INFO, logger="main"):
            main.log_screen_fix_startup()

        lines = _screen_lines(caplog)
        assert lines == [OFF_LINE]
        assert "checked" not in lines[0].lower()
        reading.assert_called_once()

    def test_off_never_says_the_screen_was_read_into_a_launch_arrangement(
        self, caplog
    ):
        with patch.object(main, "config", _cfg(False)), \
                patch.object(main, "report_unmanaged_screen"), \
                patch.object(main, "remember_screen_state") as remember, \
                caplog.at_level(logging.INFO, logger="main"):
            main.log_screen_fix_startup()

        remember.assert_not_called()
        assert not [m for m in _main_lines(caplog) if m.startswith("Screen at launch")]


# ---------------------------------------------------------------------------
# Gate 2: the Launch Arrangement reading
# ---------------------------------------------------------------------------

class TestTheLaunchReadingIsGated:
    """With the switch off nothing is read at startup except the one comparison."""

    def test_remember_reads_nothing_with_the_switch_off(self, caplog):
        display = FakeDisplay(orientation=0)
        metrics = FakeScreenMetrics(1920, 1080, display=display)

        with patch.object(main, "config", _cfg(False)), \
                patch.object(main, "_screen_at_launch", None), \
                patch("main.rotatescreen") as fake_module, \
                patch("main.read_screen_size", metrics), \
                caplog.at_level(logging.INFO, logger="main"):
            fake_module.get_primary_display.return_value = display
            main.remember_screen_state()

            assert main._screen_at_launch is None

        assert display.orientation_reads == 0
        assert metrics.reads == 0
        assert not [m for m in _main_lines(caplog) if m.startswith("Screen at launch")]

    def test_remember_still_reads_once_with_the_switch_on(self, caplog):
        display = FakeDisplay(orientation=0)
        metrics = FakeScreenMetrics(1920, 1080, display=display)

        with patch.object(main, "config", _cfg(True)), \
                patch.object(main, "_screen_at_launch", None), \
                patch("main.rotatescreen") as fake_module, \
                patch("main.read_screen_size", metrics), \
                caplog.at_level(logging.INFO, logger="main"):
            fake_module.get_primary_display.return_value = display
            main.remember_screen_state()

            assert main._screen_at_launch == (0, 1920, 1080)

        lines = [m for m in _main_lines(caplog) if m.startswith("Screen at launch")]
        assert lines == [
            "Screen at launch: rotation 0 deg, size 1920x1080; "
            "it will be put back when this run ends."
        ]


# ---------------------------------------------------------------------------
# Gate 3: the restore on the way out
# ---------------------------------------------------------------------------

class TestTheRestoreIsGated:
    """Neither way out touches the screen while the switch is off."""

    def test_restore_touches_nothing_even_with_a_launch_reading(self):
        display = FakeDisplay(orientation=0)
        metrics = FakeScreenMetrics(1920, 1080, display=display)
        tool = FakeSizeTool(metrics)
        modes = FakeModeList()

        with patch.object(main, "config", _cfg(False)), \
                patch.object(main, "_screen_at_launch", (90, 1080, 1920)):
            with patch("main.time"):
                main.restore_screen_state(display, tool, metrics, modes)

        assert display.turns == []
        assert tool.requests == []
        assert modes.reads == 0

    def test_restore_still_puts_the_launch_arrangement_back_when_on(self):
        display = FakeDisplay(orientation=0)
        metrics = FakeScreenMetrics(1600, 1200, display=display)
        tool = FakeSizeTool(metrics)

        with patch.object(main, "config", _cfg(True)), \
                patch.object(main, "_screen_at_launch", (0, 1920, 1080)):
            with patch("main.time"):
                main.restore_screen_state(display, tool, metrics, FakeModeList())

        assert tool.requests == [(1920, 1080, 60, 32)]


# ---------------------------------------------------------------------------
# Gate 1: the per-cycle Screen Fix
# ---------------------------------------------------------------------------

class TestTheCycleIsGated:
    """Off skips the Screen Fix and leaves every other cycle step running."""

    def _run_cycle(self, enabled):
        events = []

        def step(name):
            def run(*args, **kwargs):
                events.append(name)
            return MagicMock(side_effect=run)

        mocks, ctx = _boundary_mocks(
            events,
            keep_list_recorder_alive=step("helper"),
            update_recording=step("recording"),
            hand_off_finished_day=step("cleanup"),
            update_broadcast=step("broadcast"),
        )
        with ctx, patch.object(main, "config", _cycle_cfg(enabled)), \
                patch.object(main, "_last_scale_factor", 1.0):
            main.run_monitor_cycle(_OPEN, moment=at(12))
        return mocks, events

    def test_off_never_calls_the_screen_fix(self, caplog):
        with caplog.at_level(logging.INFO, logger="main"):
            mocks, events = self._run_cycle(False)

        mocks["ensure_correct_screen"].assert_not_called()
        assert "screen-fix" not in events
        assert not [
            m for m in _main_lines(caplog)
            if m.startswith("Screen Fix switch: ") or "mismatch" in m
        ]

    def test_off_leaves_recording_broadcasting_and_the_windows_running(self):
        mocks, events = self._run_cycle(False)

        assert events == [
            "helper",
            "recording",
            "cleanup",
            "broadcast",
            "launch",
            "actions",
            "second-window",
        ]
        mocks["launch_telegram"].assert_called_once()
        mocks["perform_telegram_actions"].assert_called_once()
        mocks["setup_second_window"].assert_called_once()

    def test_on_still_calls_the_screen_fix_once_before_the_window_work(self):
        mocks, events = self._run_cycle(True)

        mocks["ensure_correct_screen"].assert_called_once()
        assert events.index("screen-fix") < events.index("launch")


# ---------------------------------------------------------------------------
# The unmanaged-screen startup reading (1.4)
# ---------------------------------------------------------------------------

class TestTheUnmanagedScreenLine:
    """One line when the screen does not match the settings, once per run."""

    def test_a_differing_screen_is_named_once(self, caplog):
        display = FakeDisplay(orientation=90)
        metrics = FakeScreenMetrics(1920, 1080, display=display)

        with caplog.at_level(logging.INFO, logger="main"):
            _read_screen(_cfg(False, (1920, 1200), 0), display, metrics)

        assert _screen_lines(caplog) == [
            "Screen Fix switch: off. This screen is 1080x1920 at Rotation 90 "
            "deg; the settings say 1920x1200 at Rotation 0 deg. The screen is "
            "left as it is."
        ]

    def test_a_matching_screen_says_nothing(self, caplog):
        display = FakeDisplay(orientation=0)
        metrics = FakeScreenMetrics(1920, 1080, display=display)

        with caplog.at_level(logging.INFO, logger="main"):
            _read_screen(_cfg(False, (1920, 1080), 0), display, metrics)

        assert _screen_lines(caplog) == []

    def test_a_sideways_setting_compares_the_pair_swapped(self, caplog):
        # Settings 1920x1080 at 90; the OS reports 1080x1920 at that Rotation.
        display = FakeDisplay(orientation=90)
        metrics = FakeScreenMetrics(1920, 1080, display=display)

        with caplog.at_level(logging.INFO, logger="main"):
            _read_screen(_cfg(False, (1920, 1080), 90), display, metrics)

        assert _screen_lines(caplog) == []

    def test_a_rotation_that_differs_is_named(self, caplog):
        display = FakeDisplay(orientation=0)
        metrics = FakeScreenMetrics(1920, 1080, display=display)

        with caplog.at_level(logging.INFO, logger="main"):
            _read_screen(_cfg(False, (1920, 1080), 90), display, metrics)

        assert _screen_lines(caplog) == [
            "Screen Fix switch: off. This screen is 1920x1080 at Rotation 0 "
            "deg; the settings say 1920x1080 at Rotation 90 deg. The screen is "
            "left as it is."
        ]

    def test_a_reading_that_fails_says_nothing_at_all(self, caplog):
        display = FakeDisplay(orientation=0, read_fails=True)
        metrics = FakeScreenMetrics(1920, 1080, display=display)

        with caplog.at_level(logging.DEBUG, logger="main"):
            _read_screen(_cfg(False, (1920, 1200), 0), display, metrics)

        assert _main_lines(caplog) == []

    def test_a_size_reading_that_fails_says_nothing_at_all(self, caplog):
        display = FakeDisplay(orientation=0)
        metrics = FakeScreenMetrics(1920, 1080, display=display, read_fails=True)

        with caplog.at_level(logging.DEBUG, logger="main"):
            _read_screen(_cfg(False, (1920, 1200), 0), display, metrics)

        assert _main_lines(caplog) == []


# ---------------------------------------------------------------------------
# One launch: the lines and the two ways out
# ---------------------------------------------------------------------------

def _launch(argv, config, **overrides):
    """Return ``(mocks, patch_context)`` for one launch of the program.

    ``log_screen_fix_startup`` stays real, so the lines it writes are the ones
    under test; everything else that would touch the machine is a mock.
    """
    values = dict(
        config=config,
        sys=MagicMock(argv=argv),
        validate_schedule_at_startup=MagicMock(return_value=None),
        set_dpi_awareness=MagicMock(),
        log_startup_locations=MagicMock(),
        log_recording_startup=MagicMock(),
        remember_screen_state=MagicMock(),
        prepare_broadcast=MagicMock(),
        log_list_recorder_startup=MagicMock(),
        prepare_list_recorder=MagicMock(),
        run_dry_run=MagicMock(),
        run_monitor_cycle=MagicMock(side_effect=KeyboardInterrupt),
        stop_list_recorder=MagicMock(),
        stop_recording=MagicMock(),
        stop_cleanup=MagicMock(),
        stop_broadcast=MagicMock(),
        restore_screen_state=MagicMock(),
        check_report=MagicMock(return_value=([], True)),
        time=MagicMock(),
    )
    values.update(overrides)
    return values, patch.multiple("main", **values)


class TestOneLaunchOff:
    """A launch with the switch off: the two lines, and nothing put back."""

    def _run_launch(self, caplog, argv=("main.py",), display=None, size=(1920, 1080)):
        display = FakeDisplay(orientation=0) if display is None else display
        metrics = FakeScreenMetrics(size[0], size[1], display=display)
        mocks, ctx = _launch(list(argv), _cfg(False, (1920, 1200), 0))

        with ctx, patch("main.rotatescreen") as fake_module, \
                patch("main.read_screen_size", metrics), \
                caplog.at_level(logging.INFO, logger="main"):
            fake_module.get_primary_display.return_value = display
            main.main()
        return mocks, display

    def test_the_two_lines_appear_once_each_and_in_order(self, caplog):
        self._run_launch(caplog, display=FakeDisplay(orientation=90))

        assert _screen_lines(caplog) == [
            OFF_LINE,
            "Screen Fix switch: off. This screen is 1080x1920 at Rotation 90 "
            "deg; the settings say 1920x1200 at Rotation 0 deg. The screen is "
            "left as it is.",
        ]

    def test_a_matching_screen_prints_only_the_switch_line(self, caplog):
        self._run_launch(caplog, size=(1920, 1200))

        assert _screen_lines(caplog) == [OFF_LINE]

    def test_nothing_is_read_at_launch_and_nothing_is_put_back(self, caplog):
        mocks, display = self._run_launch(caplog)

        mocks["remember_screen_state"].assert_not_called()
        mocks["restore_screen_state"].assert_not_called()
        assert display.turns == []

    def test_a_rehearsal_puts_nothing_back_either(self, caplog):
        mocks, display = self._run_launch(
            caplog, argv=("main.py", "--dry-run"), size=(1920, 1200)
        )

        mocks["restore_screen_state"].assert_not_called()
        mocks["remember_screen_state"].assert_not_called()
        assert _screen_lines(caplog) == [OFF_LINE]
        assert display.turns == []


class TestOneLaunchOn:
    """A launch with the switch on: the on line, then the launch reading."""

    def test_the_on_line_comes_once_and_the_launch_reading_follows(self, caplog):
        mocks, ctx = _launch(["main.py"], _cfg(True))
        with ctx, caplog.at_level(logging.INFO, logger="main"):
            main.main()

        assert _screen_lines(caplog) == [ON_LINE]
        mocks["remember_screen_state"].assert_called_once()
        mocks["restore_screen_state"].assert_called_once()

    def test_it_never_prints_the_unmanaged_screen_line(self, caplog):
        mocks, ctx = _launch(["main.py"], _cfg(True))
        with ctx, caplog.at_level(logging.INFO, logger="main"):
            main.main()

        assert not [m for m in _main_lines(caplog) if "left as it is" in m]


# ---------------------------------------------------------------------------
# --check-obs
# ---------------------------------------------------------------------------

class TestCheckObsIsUntouched:
    """The check exits before the switch line and prints neither screen line."""

    def test_the_check_prints_no_screen_line(self, caplog):
        mocks, ctx = _launch(["main.py", "--check-obs"], _cfg(False))
        with ctx, caplog.at_level(logging.INFO, logger="main"):
            with pytest.raises(SystemExit):
                main.main()

        assert _screen_lines(caplog) == []
        mocks["remember_screen_state"].assert_not_called()

    def test_the_check_reads_no_screen(self):
        display = FakeDisplay(orientation=0)
        metrics = FakeScreenMetrics(1920, 1080, display=display)
        mocks, ctx = _launch(["main.py", "--check-obs"], _cfg(False))

        with ctx, patch("main.rotatescreen") as fake_module, \
                patch("main.read_screen_size", metrics):
            fake_module.get_primary_display.return_value = display
            with pytest.raises(SystemExit):
                main.main()

        assert display.orientation_reads == 0
        assert metrics.reads == 0
