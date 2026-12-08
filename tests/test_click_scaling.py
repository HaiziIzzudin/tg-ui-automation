"""Tests for scale-compensated click sequence (Ticket 02)."""
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch, call

import pytest

# Add the parent directory to sys.path so we can import config and main
sys.path.insert(0, str(Path(__file__).parent.parent))


# ---------------------------------------------------------------------------
# Helper: build a minimal Config-like object with required attributes
# ---------------------------------------------------------------------------

def _make_config(scale_factor=1.0, click_points=None):
    """Return a MagicMock that behaves like Config for click-sequence tests."""
    if click_points is None:
        click_points = [(44, 240), (207, 119), (755, 113)]
    cfg = MagicMock()
    cfg.scale_factor = scale_factor
    cfg.click_points = click_points
    cfg.refresh_scale_factor = MagicMock(return_value=scale_factor)
    return cfg


def _make_window(x=100, y=200, title="Telegram", minimized=False):
    """Return a MagicMock that behaves like a pygetwindow Win32Window."""
    win = MagicMock()
    win.title = title
    win.topleft = (x, y)
    win.isMinimized = minimized
    return win


@pytest.fixture(autouse=True)
def _quiet_time():
    """Keep the click sequence's pauses off the real clock."""
    with patch("main.time") as mock_time:
        yield mock_time


# ---------------------------------------------------------------------------
# Conversion math — offsets * scale_factor
# ---------------------------------------------------------------------------

class TestClickScalingMath:
    """offset_x * scale_factor and offset_y * scale_factor produce the correct
    real pixel positions for scale factors 1.0, 1.5, and 2.0."""

    @patch("main.pyautogui")
    @patch("main.gw")
    @patch("main.config")
    def test_scale_1_0_noop(self, mock_config, mock_gw, mock_autogui):
        """At scale 1.0, real pixels equal the raw offsets (no-op)."""
        mock_config.click_points = [(44, 240)]
        mock_config.scale_factor = 1.0
        mock_config.refresh_scale_factor.return_value = 1.0

        mock_win = _make_window(x=0, y=0)
        mock_gw.getWindowsWithTitle.return_value = [mock_win]

        from main import perform_click_sequence
        result = perform_click_sequence()

        assert result is True
        # moveTo called with (0 + 44*1.0, 0 + 240*1.0) = (44, 240)
        mock_autogui.moveTo.assert_called_once_with(44, 240, duration=0.2)
        mock_autogui.click.assert_called_once()

    @patch("main.pyautogui")
    @patch("main.gw")
    @patch("main.config")
    def test_scale_1_5(self, mock_config, mock_gw, mock_autogui):
        """At scale 1.5, real pixels are 1.5× the configured offsets."""
        mock_config.click_points = [(44, 240)]
        mock_config.scale_factor = 1.5
        mock_config.refresh_scale_factor.return_value = 1.5

        mock_win = _make_window(x=0, y=0)
        mock_gw.getWindowsWithTitle.return_value = [mock_win]

        from main import perform_click_sequence
        perform_click_sequence()

        # 44 * 1.5 = 66, 240 * 1.5 = 360
        mock_autogui.moveTo.assert_called_once_with(66, 360, duration=0.2)

    @patch("main.pyautogui")
    @patch("main.gw")
    @patch("main.config")
    def test_scale_2_0(self, mock_config, mock_gw, mock_autogui):
        """At scale 2.0, real pixels are 2× the configured offsets."""
        mock_config.click_points = [(44, 240)]
        mock_config.scale_factor = 2.0
        mock_config.refresh_scale_factor.return_value = 2.0

        mock_win = _make_window(x=0, y=0)
        mock_gw.getWindowsWithTitle.return_value = [mock_win]

        from main import perform_click_sequence
        perform_click_sequence()

        # 44 * 2.0 = 88, 240 * 2.0 = 480
        mock_autogui.moveTo.assert_called_once_with(88, 480, duration=0.2)

    @patch("main.pyautogui")
    @patch("main.gw")
    @patch("main.config")
    def test_scale_with_window_offset(self, mock_config, mock_gw, mock_autogui):
        """Scale is applied to offsets, then added to window position."""
        mock_config.click_points = [(100, 200)]
        mock_config.scale_factor = 1.5
        mock_config.refresh_scale_factor.return_value = 1.5

        mock_win = _make_window(x=50, y=30)
        mock_gw.getWindowsWithTitle.return_value = [mock_win]

        from main import perform_click_sequence
        perform_click_sequence()

        # 50 + 100*1.5 = 200, 30 + 200*1.5 = 330
        mock_autogui.moveTo.assert_called_once_with(200, 330, duration=0.2)

    @patch("main.pyautogui")
    @patch("main.gw")
    @patch("main.config")
    def test_multiple_click_points_all_scaled(self, mock_config, mock_gw, mock_autogui):
        """Every click point in the sequence is scaled independently."""
        mock_config.click_points = [(44, 240), (207, 119), (755, 113)]
        mock_config.scale_factor = 1.5
        mock_config.refresh_scale_factor.return_value = 1.5

        mock_win = _make_window(x=0, y=0)
        mock_gw.getWindowsWithTitle.return_value = [mock_win]

        from main import perform_click_sequence
        perform_click_sequence()

        assert mock_autogui.moveTo.call_count == 3
        calls = mock_autogui.moveTo.call_args_list
        assert calls[0] == call(66, 360, duration=0.2)    # 44*1.5, 240*1.5
        assert calls[1] == call(310.5, 178.5, duration=0.2)  # 207*1.5, 119*1.5
        assert calls[2] == call(1132.5, 169.5, duration=0.2) # 755*1.5, 113*1.5


# ---------------------------------------------------------------------------
# Fresh scale factor read at click sequence start
# ---------------------------------------------------------------------------

class TestFreshScaleRead:
    """refresh_scale_factor() is called at the START of every click run."""

    @patch("main.pyautogui")
    @patch("main.gw")
    @patch("main.config")
    def test_refresh_called_before_any_click(self, mock_config, mock_gw, mock_autogui):
        """refresh_scale_factor() is called before any moveTo/click."""
        mock_config.click_points = [(10, 20)]
        mock_config.scale_factor = 1.0
        mock_config.refresh_scale_factor.return_value = 1.0

        mock_win = _make_window()
        mock_gw.getWindowsWithTitle.return_value = [mock_win]

        call_order = []
        mock_config.refresh_scale_factor.side_effect = lambda: (
            call_order.append("refresh"),
            mock_config.scale_factor,
        )[-1]
        mock_autogui.moveTo.side_effect = lambda *a, **kw: call_order.append("moveTo")
        mock_autogui.click.side_effect = lambda: call_order.append("click")

        from main import perform_click_sequence
        perform_click_sequence()

        assert call_order[0] == "refresh"
        assert call_order[1] == "moveTo"
        assert call_order[2] == "click"

    @patch("main.pyautogui")
    @patch("main.gw")
    @patch("main.config")
    def test_refresh_called_even_when_stale(self, mock_config, mock_gw, mock_autogui):
        """If scale_factor was 1.0 from init, refresh picks up a new value mid-run."""
        mock_config.click_points = [(10, 20)]

        # Simulate DPI change: refresh returns 2.0 instead of the initial 1.0
        mock_config.scale_factor = 1.0
        mock_config.refresh_scale_factor.side_effect = lambda: setattr(
            mock_config, "scale_factor", 2.0
        ) or 2.0

        mock_win = _make_window(x=0, y=0)
        mock_gw.getWindowsWithTitle.return_value = [mock_win]

        from main import perform_click_sequence
        perform_click_sequence()

        # 10*2.0 = 20, 20*2.0 = 40 — proves refresh was used, not cached 1.0
        mock_autogui.moveTo.assert_called_once_with(20, 40, duration=0.2)

    @patch("main.pyautogui")
    @patch("main.gw")
    @patch("main.config")
    def test_each_run_reads_fresh(self, mock_config, mock_gw, mock_autogui):
        """Calling perform_click_sequence twice triggers refresh twice."""
        mock_config.click_points = [(10, 20)]
        mock_config.scale_factor = 1.0
        mock_config.refresh_scale_factor.return_value = 1.0

        mock_win = _make_window()
        mock_gw.getWindowsWithTitle.return_value = [mock_win]

        from main import perform_click_sequence
        perform_click_sequence()
        perform_click_sequence()

        assert mock_config.refresh_scale_factor.call_count == 2


# ---------------------------------------------------------------------------
# Log content
# ---------------------------------------------------------------------------

class TestClickLogContent:
    """Log lines include 100%-scale offset, scale factor, and real pixel."""

    @patch("main.pyautogui")
    @patch("main.gw")
    @patch("main.config")
    def test_log_contains_scale_factor(self, mock_config, mock_gw, mock_autogui, caplog):
        """Action log line includes the scale factor value."""
        mock_config.click_points = [(44, 240)]
        mock_config.scale_factor = 1.5
        mock_config.refresh_scale_factor.return_value = 1.5

        mock_win = _make_window(x=0, y=0)
        mock_gw.getWindowsWithTitle.return_value = [mock_win]

        import logging
        with caplog.at_level(logging.INFO):
            from main import perform_click_sequence
            perform_click_sequence()

        action_lines = [r for r in caplog.records if "Action 1/1" in r.message]
        assert len(action_lines) == 1
        msg = action_lines[0].message
        # Must mention the original 100%-scale offset
        assert "(44, 240)" in msg
        # Must mention the scale factor
        assert "scale 1.5" in msg
        # Must mention the real pixel position
        assert "real pixel (66.0, 360.0)" in msg

    @patch("main.pyautogui")
    @patch("main.gw")
    @patch("main.config")
    def test_log_shows_sequence_number(self, mock_config, mock_gw, mock_autogui, caplog):
        """Multiple actions show correct sequence numbering in logs."""
        mock_config.click_points = [(10, 20), (30, 40)]
        mock_config.scale_factor = 1.0
        mock_config.refresh_scale_factor.return_value = 1.0

        mock_win = _make_window(x=0, y=0)
        mock_gw.getWindowsWithTitle.return_value = [mock_win]

        import logging
        with caplog.at_level(logging.INFO):
            from main import perform_click_sequence
            perform_click_sequence()

        action_lines = [r for r in caplog.records if "Action" in r.message and "Click target" in r.message]
        assert len(action_lines) == 2
        assert "Action 1/2" in action_lines[0].message
        assert "Action 2/2" in action_lines[1].message

    @patch("main.pyautogui")
    @patch("main.gw")
    @patch("main.config")
    def test_log_shows_scale_factor_line(self, mock_config, mock_gw, mock_autogui, caplog):
        """A dedicated log line announces the scale factor at run start."""
        mock_config.click_points = [(10, 20)]
        mock_config.scale_factor = 2.0
        mock_config.refresh_scale_factor.return_value = 2.0

        mock_win = _make_window()
        mock_gw.getWindowsWithTitle.return_value = [mock_win]

        import logging
        with caplog.at_level(logging.INFO):
            from main import perform_click_sequence
            perform_click_sequence()

        scale_lines = [r for r in caplog.records if "Scale Factor" in r.message]
        assert len(scale_lines) >= 1
        assert "2.0" in scale_lines[0].message


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------

class TestClickEdgeCases:
    """No-window, no-click-points, and minimised-window paths."""

    @patch("main.gw")
    @patch("main.config")
    def test_returns_false_when_no_window(self, mock_config, mock_gw):
        """Returns False when Telegram window is not found."""
        mock_config.click_points = [(10, 20)]
        mock_gw.getWindowsWithTitle.return_value = []

        from main import perform_click_sequence
        assert perform_click_sequence() is False

    @patch("main.gw")
    @patch("main.config")
    def test_returns_true_when_no_click_points(self, mock_config, mock_gw):
        """Returns True (nothing to do) when click_points is empty."""
        mock_config.click_points = []
        mock_gw.getWindowsWithTitle.return_value = [_make_window()]

        from main import perform_click_sequence
        assert perform_click_sequence() is True

    @patch("main.pyautogui")
    @patch("main.gw")
    @patch("main.config")
    def test_restores_minimised_window(self, mock_config, mock_gw, mock_autogui):
        """Minimised window is restored before clicking."""
        mock_config.click_points = [(10, 20)]
        mock_config.scale_factor = 1.0
        mock_config.refresh_scale_factor.return_value = 1.0

        mock_win = _make_window(minimized=True)
        mock_gw.getWindowsWithTitle.return_value = [mock_win]

        from main import perform_click_sequence
        perform_click_sequence()

        # The minimized window is asked to restore itself; this stand-in never
        # changes state, so the run honestly reports that it could not be shown
        # rather than clicking into a window nobody can see.
        mock_win.restore.assert_called()
        mock_win.activate.assert_not_called()
        mock_autogui.click.assert_not_called()


# ---------------------------------------------------------------------------
# The pause between clicks comes from CLICK_DELAY_SECONDS
# ---------------------------------------------------------------------------

class TestClickDelay:
    """Each click is followed by the configured Click Delay, not the fixed one."""

    @patch("main.pyautogui")
    @patch("main.gw")
    @patch("main.config")
    def test_each_click_waits_the_configured_delay(
        self, mock_config, mock_gw, mock_autogui, _quiet_time
    ):
        """Three clicks sleep the configured delay three times."""
        mock_config.click_points = [(10, 20), (30, 40), (50, 60)]
        mock_config.scale_factor = 1.0
        mock_config.refresh_scale_factor.return_value = 1.0
        mock_config.click_delay_seconds = 1.25

        mock_win = _make_window(x=0, y=0)
        mock_gw.getWindowsWithTitle.return_value = [mock_win]

        from main import ACTION_DELAY, perform_click_sequence
        perform_click_sequence()

        # One fixed pause after activation, then one configured pause per click.
        assert _quiet_time.sleep.call_args_list == [
            call(ACTION_DELAY),
            call(1.25),
            call(1.25),
            call(1.25),
        ]

