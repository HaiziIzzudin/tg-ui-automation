"""Tests for the Primary Window title, the tray restore, and its fixed size.

Three rules are covered:

* the title that identifies the first Telegram window comes from
  ``PRIMARY_WINDOW_TITLE`` (default ``Telegram``), so a community fork works;
* a window minimized to the tray is hidden from the normal window search, so
  it is found in the Windows window list and brought back on screen;
* a window that was just brought back is put at the fixed 800x600 working size
  the Click Targets are measured against.

The real Telegram is never touched: the visible window search is a mock and the
Windows window list is a small stand-in for this slice of user32.
"""
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import main
from config import Config, DEFAULT_PRIMARY_WINDOW_TITLE


# ---------------------------------------------------------------------------
# A stand-in for the slice of user32 the tray search reads
# ---------------------------------------------------------------------------

class WindowRecord:
    """One entry in the fake Windows window list."""

    def __init__(self, hwnd, title, visible, owner=0, exstyle=0, refuses_show=False):
        self.hwnd = hwnd
        self.title = title
        self.visible = visible
        self.owner = owner
        self.exstyle = exstyle
        self.refuses_show = refuses_show


class FakeUser32:
    """Enough of user32 for the hidden-window search and the restore."""

    def __init__(self, *records):
        self.records = list(records)
        self.shown = []
        self.raised = []

    def _record(self, hwnd):
        return next(record for record in self.records if record.hwnd == hwnd)

    def IsWindowVisible(self, hwnd):
        return 1 if self._record(hwnd).visible else 0

    def GetWindow(self, hwnd, index):
        return self._record(hwnd).owner

    def GetWindowLongW(self, hwnd, index):
        return self._record(hwnd).exstyle

    def GetWindowTextLengthW(self, hwnd):
        return len(self._record(hwnd).title)

    def GetWindowTextW(self, hwnd, buffer, length):
        buffer.value = self._record(hwnd).title
        return len(buffer.value)

    def EnumWindows(self, callback, parameter):
        for record in self.records:
            callback(record.hwnd, parameter)
        return 1

    def ShowWindow(self, hwnd, flag):
        self.shown.append((hwnd, flag))
        if not self._record(hwnd).refuses_show:
            self._record(hwnd).visible = True
        return 1

    def SetWindowPos(self, hwnd, insert_after, x, y, width, height, flags):
        self._record(hwnd).visible = True
        return 1

    def SetForegroundWindow(self, hwnd):
        self.raised.append(hwnd)
        return 1

    def SwitchToThisWindow(self, hwnd, alternate):
        self.raised.append(hwnd)


@pytest.fixture
def fake_user32(monkeypatch):
    """Install a fake window list; returns a factory for one fake per test."""
    def install(*records):
        fake = FakeUser32(*records)
        monkeypatch.setattr(main.ctypes, "windll", MagicMock(user32=fake))
        return fake
    return install


def use_title(monkeypatch, title):
    """Make the automator look for *title*, and return the settings stand-in."""
    settings = MagicMock()
    settings.primary_window_title = title
    monkeypatch.setattr(main, "config", settings)
    return settings


# ---------------------------------------------------------------------------
# The setting
# ---------------------------------------------------------------------------

class TestTheSetting:
    """PRIMARY_WINDOW_TITLE names the first Telegram window."""

    def test_an_absent_line_uses_telegram(self, monkeypatch):
        monkeypatch.delenv("PRIMARY_WINDOW_TITLE", raising=False)
        with patch("config.get_scale_factor", return_value=1.0):
            assert Config().primary_window_title == DEFAULT_PRIMARY_WINDOW_TITLE

    def test_a_fork_name_is_taken_as_written(self, monkeypatch):
        monkeypatch.setenv("PRIMARY_WINDOW_TITLE", "  Telegram X  ")
        with patch("config.get_scale_factor", return_value=1.0):
            assert Config().primary_window_title == "Telegram X"

    def test_a_blank_line_warns_and_uses_the_default_value(self, monkeypatch, caplog):
        monkeypatch.setenv("PRIMARY_WINDOW_TITLE", "   ")
        with patch("config.get_scale_factor", return_value=1.0):
            assert Config().primary_window_title == DEFAULT_PRIMARY_WINDOW_TITLE
        assert "PRIMARY_WINDOW_TITLE" in caplog.text


# ---------------------------------------------------------------------------
# The on-screen search: exact title only
# ---------------------------------------------------------------------------

class TestTheVisibleSearch:
    """The title must match exactly, so an unrelated window is never targeted."""

    @patch("main.gw")
    def test_an_unrelated_title_that_mentions_telegram_is_ignored(
        self, mock_gw, monkeypatch
    ):
        use_title(monkeypatch, "Telegram")
        unrelated = MagicMock()
        unrelated.title = "OC | Telegram window targeting fixes"
        mock_gw.getWindowsWithTitle.return_value = [unrelated]

        assert main.find_primary_window() is None

    @patch("main.gw")
    def test_the_exact_title_wins_over_the_first_match(self, mock_gw, monkeypatch):
        use_title(monkeypatch, "Telegram")
        unrelated = MagicMock()
        unrelated.title = "Some Telegram helper"
        wanted = MagicMock()
        wanted.title = "Telegram"
        mock_gw.getWindowsWithTitle.return_value = [unrelated, wanted]

        assert main.find_primary_window() is wanted

    @patch("main.gw")
    def test_a_custom_fork_title_is_found(self, mock_gw, monkeypatch):
        use_title(monkeypatch, "Telegram X")
        fork = MagicMock()
        fork.title = "Telegram X"
        mock_gw.getWindowsWithTitle.return_value = [fork]

        assert main.find_primary_window() is fork


# ---------------------------------------------------------------------------
# The tray search: hidden windows only
# ---------------------------------------------------------------------------

class TestTheHiddenSearch:
    """A window hidden by minimize-to-tray is found in the Windows window list."""

    def test_a_hidden_window_with_the_exact_title_is_found(
        self, fake_user32, monkeypatch
    ):
        use_title(monkeypatch, "Telegram")
        fake_user32(
            WindowRecord(1, "Something else", visible=False),
            WindowRecord(2, "Telegram", visible=False),
        )

        assert main.find_hidden_primary_window() == 2

    def test_an_unrelated_hidden_title_is_not_taken(self, fake_user32, monkeypatch):
        use_title(monkeypatch, "Telegram")
        fake_user32(WindowRecord(1, "OC | Telegram window targeting fixes", visible=False))

        assert main.find_hidden_primary_window() is None

    def test_visible_windows_are_left_to_the_visible_search(
        self, fake_user32, monkeypatch
    ):
        use_title(monkeypatch, "Telegram")
        fake_user32(WindowRecord(1, "Telegram", visible=True))

        assert main.find_hidden_primary_window() is None

    def test_tool_and_owned_windows_are_skipped(self, fake_user32, monkeypatch):
        use_title(monkeypatch, "Telegram")
        fake_user32(
            WindowRecord(1, "Telegram", visible=False, owner=1),
            WindowRecord(2, "Telegram", visible=False, exstyle=0x00000080),
        )

        assert main.find_hidden_primary_window() is None

    def test_showing_restores_and_raises_the_window(self, fake_user32):
        fake = fake_user32(WindowRecord(7, "Telegram", visible=False))

        assert main.show_window_from_tray(7) is True
        assert fake.shown == [(7, main.SW_RESTORE)]
        assert fake.raised == [7]

    def test_a_window_that_refuses_the_show_request_is_still_shown(
        self, fake_user32
    ):
        # Some apps cancel the ordinary show request; the direct style change
        # brings the window back anyway.
        fake = fake_user32(
            WindowRecord(9, "Telegram", visible=False, refuses_show=True)
        )

        assert main.show_window_from_tray(9) is True
        assert fake.records[0].visible is True


# ---------------------------------------------------------------------------
# Bringing the window back
# ---------------------------------------------------------------------------

class TestBringingItBack:
    """ensure_primary_window reports the window and whether it came back."""

    @patch("main.time")
    @patch("main.gw")
    def test_a_tray_window_comes_back_and_is_returned(
        self, mock_gw, mock_time, fake_user32, monkeypatch
    ):
        use_title(monkeypatch, "Telegram")
        fake = fake_user32(WindowRecord(5, "Telegram", visible=False))
        shown_window = MagicMock()
        shown_window.title = "Telegram"
        shown_window.isMinimized = False
        mock_gw.getWindowsWithTitle.side_effect = [[], [shown_window]]

        window, brought_back = main.ensure_primary_window()

        assert window is shown_window
        assert brought_back is True
        assert fake.shown == [(5, main.SW_RESTORE)]

    @patch("main.time")
    @patch("main.gw")
    def test_a_minimized_window_is_restored(
        self, mock_gw, mock_time, fake_user32, monkeypatch
    ):
        use_title(monkeypatch, "Telegram")
        fake_user32()
        minimized = MagicMock()
        minimized.title = "Telegram"
        minimized.isMinimized = True
        mock_gw.getWindowsWithTitle.return_value = [minimized]

        window, brought_back = main.ensure_primary_window()

        assert window is minimized
        assert brought_back is True
        minimized.restore.assert_called_once()

    @patch("main.gw")
    def test_a_window_already_on_screen_is_not_disturbed(
        self, mock_gw, fake_user32, monkeypatch
    ):
        use_title(monkeypatch, "Telegram")
        fake_user32()
        on_screen = MagicMock()
        on_screen.title = "Telegram"
        on_screen.isMinimized = False
        mock_gw.getWindowsWithTitle.return_value = [on_screen]

        window, brought_back = main.ensure_primary_window()

        assert window is on_screen
        assert brought_back is False
        on_screen.restore.assert_not_called()

    @patch("main.gw")
    def test_no_window_at_all_is_reported_as_absent(
        self, mock_gw, fake_user32, monkeypatch
    ):
        use_title(monkeypatch, "Telegram")
        fake_user32()
        mock_gw.getWindowsWithTitle.return_value = []

        assert main.ensure_primary_window() == (None, False)


# ---------------------------------------------------------------------------
# The fixed size
# ---------------------------------------------------------------------------

class TestTheFixedSize:
    """The working size is 800x600 and follows the Scale Factor."""

    @patch("main.time")
    def test_the_size_is_800_by_600_at_100_percent(self, mock_time):
        settings = MagicMock()
        settings.scale_factor = 1.0
        window = MagicMock()
        with patch.object(main, "config", settings):
            main.resize_primary_window(window)

        window.resizeTo.assert_called_once_with(800, 600)

    @patch("main.time")
    def test_a_window_brought_back_is_resized_by_the_cycle(self, mock_time):
        window = MagicMock()
        window.title = "Telegram"
        target_window = MagicMock()
        target_window.title = "TargetWindow"
        values = dict(
            is_telegram_running=MagicMock(return_value=True),
            ensure_primary_window=MagicMock(return_value=(window, True)),
            resize_primary_window=MagicMock(),
            gw=MagicMock(),
            perform_click_sequence=MagicMock(),
            setup_second_window=MagicMock(),
            kill_telegram=MagicMock(),
            launch_telegram=MagicMock(),
            perform_telegram_actions=MagicMock(),
            ensure_correct_screen=MagicMock(),
            update_recording=MagicMock(),
            update_broadcast=MagicMock(),
            hand_off_finished_day=MagicMock(),
            keep_list_recorder_alive=MagicMock(),
            check_telegram_program=MagicMock(return_value=True),
            config=MagicMock(scale_factor=1.0),
            _last_scale_factor=1.0,
        )
        values["config"].second_window_title = "TargetWindow"
        values["gw"].getWindowsWithTitle.return_value = [target_window]
        with patch.multiple("main", **values):
            main.run_monitor_cycle(None)

        values["resize_primary_window"].assert_called_once_with(window)

    @patch("main.time")
    def test_a_window_already_on_screen_is_not_resized_every_cycle(self, mock_time):
        window = MagicMock()
        window.title = "Telegram"
        target_window = MagicMock()
        target_window.title = "TargetWindow"
        values = dict(
            is_telegram_running=MagicMock(return_value=True),
            ensure_primary_window=MagicMock(return_value=(window, False)),
            resize_primary_window=MagicMock(),
            gw=MagicMock(),
            perform_click_sequence=MagicMock(),
            setup_second_window=MagicMock(),
            kill_telegram=MagicMock(),
            launch_telegram=MagicMock(),
            perform_telegram_actions=MagicMock(),
            ensure_correct_screen=MagicMock(),
            update_recording=MagicMock(),
            update_broadcast=MagicMock(),
            hand_off_finished_day=MagicMock(),
            keep_list_recorder_alive=MagicMock(),
            check_telegram_program=MagicMock(return_value=True),
            config=MagicMock(scale_factor=1.0),
            _last_scale_factor=1.0,
        )
        values["config"].second_window_title = "TargetWindow"
        values["gw"].getWindowsWithTitle.return_value = [target_window]
        with patch.multiple("main", **values):
            main.run_monitor_cycle(None)

        values["resize_primary_window"].assert_not_called()
