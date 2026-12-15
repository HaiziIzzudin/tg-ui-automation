"""Tests for the Primary Window title, the tray restore, and its fixed size.

Three rules are covered:

* the title that identifies the first Telegram window comes from
  ``PRIMARY_WINDOW_TITLE`` (default ``Telegram``), so a community fork works;
* a window minimized to the tray is hidden from the normal window search, so
  it is found in the Windows window list and brought back on screen;
* a window that was just brought back is put at the fixed 800x600 working size
  the Click Targets are measured against.

The real Telegram is never touched: the visible window search is a mock, the
Windows window list is a small stand-in for this slice of user32, and the show
and raise requests go through the shared window layer, replaced by a fake that
answers "hidden", "refused", and "shown" by hand.
"""
import logging
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import main
from core import window_raise
from core.config import Config, DEFAULT_PRIMARY_WINDOW_TITLE

UNSHOWABLE = "The Telegram window is not on screen and could not be shown."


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
    """Enough of user32 for the hidden-window search."""

    def __init__(self, *records):
        self.records = list(records)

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


class FakeTrayLayer:
    """The window layer, answered by hand.

    *on_screen* is the window's state, *showable* says whether the show request
    brings a hidden window back, and *refuses_front* makes the foreground request
    fail the way Windows does.
    """

    def __init__(self, *, on_screen=True, showable=True, refuses_front=False):
        self.on_screen = on_screen
        self.showable = showable
        self.refuses_front = refuses_front
        self.actions = []

    def is_minimized(self, window):
        return False

    def restore(self, window):
        self.actions.append("restore")

    def is_on_screen(self, window):
        return self.on_screen

    def show(self, window):
        self.actions.append("show")
        if self.showable:
            self.on_screen = True

    def request_front(self, window):
        self.actions.append("request_front")
        if self.refuses_front:
            raise OSError("Error code from Windows: 0 - a cheerful lie")

    def is_in_front(self, window):
        return False

    def press_alt(self):
        self.actions.append("press_alt")

    def press_ctrl(self):
        self.actions.append("press_ctrl")

    def wait(self, seconds):
        self.actions.append("wait")


@pytest.fixture(autouse=True)
def quiet_window_raise(monkeypatch):
    """Answer the raise mode as quiet, so the machine's own choice cannot leak in.

    The mode has one seam, so a test decides it by replacing the hook's answer
    rather than by writing the environment the program reads.
    """
    monkeypatch.setattr(window_raise, "settings_reader", lambda: "quiet")


def use_raise_mode(monkeypatch, mode):
    """Answer the raise mode with *mode*, whatever the machine's file says."""
    monkeypatch.setattr(window_raise, "settings_reader", lambda: mode)


@pytest.fixture
def fake_user32(monkeypatch):
    """Install a fake window list; returns a factory for one fake per test."""
    def install(*records):
        fake = FakeUser32(*records)
        monkeypatch.setattr(main.ctypes, "windll", MagicMock(user32=fake))
        return fake
    return install


@pytest.fixture
def fake_layer(monkeypatch):
    """Replace the shared window layer, so no Windows call is ever made."""
    def install(**state):
        layer = FakeTrayLayer(**state)
        monkeypatch.setattr(window_raise, "DEFAULT_LAYER", layer)
        return layer
    return install


def use_title(monkeypatch, title):
    """Make the automator look for *title*, and return the settings stand-in."""
    settings = MagicMock()
    settings.primary_window_title = title
    monkeypatch.setattr(main, "config", settings)
    return settings


def _lines_at_or_above(caplog, level):
    """The lines a run printed at *level* or louder, oldest first."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= level
    ]


# ---------------------------------------------------------------------------
# The setting
# ---------------------------------------------------------------------------

class TestTheSetting:
    """PRIMARY_WINDOW_TITLE names the first Telegram window."""

    def test_an_absent_line_uses_telegram(self, monkeypatch):
        monkeypatch.delenv("PRIMARY_WINDOW_TITLE", raising=False)
        with patch("core.config.get_scale_factor", return_value=1.0):
            assert Config().primary_window_title == DEFAULT_PRIMARY_WINDOW_TITLE

    def test_a_fork_name_is_taken_as_written(self, monkeypatch):
        monkeypatch.setenv("PRIMARY_WINDOW_TITLE", "  Telegram X  ")
        with patch("core.config.get_scale_factor", return_value=1.0):
            assert Config().primary_window_title == "Telegram X"

    def test_a_blank_line_warns_and_uses_the_default_value(self, monkeypatch, caplog):
        monkeypatch.setenv("PRIMARY_WINDOW_TITLE", "   ")
        with patch("core.config.get_scale_factor", return_value=1.0):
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

    def test_showing_puts_a_hidden_window_back_on_screen(self, fake_layer):
        layer = fake_layer(on_screen=False, showable=True)

        assert main.show_window_from_tray(7) is True
        assert layer.actions == ["show"]
        assert layer.on_screen is True

    def test_a_window_that_refuses_the_show_request_is_reported_not_on_screen(
        self, fake_layer, caplog
    ):
        # Some apps cancel the ordinary show request; the layer has already done
        # what it can, and what cannot be shown is the one plain sentence.
        layer = fake_layer(on_screen=False, showable=False)

        with caplog.at_level(logging.DEBUG):
            assert main.show_window_from_tray(9) is False

        assert layer.on_screen is False
        assert _lines_at_or_above(caplog, logging.ERROR) == [UNSHOWABLE]
        assert "Windows" not in caplog.text

    def test_a_window_already_on_screen_is_not_disturbed(self, fake_layer):
        layer = fake_layer(on_screen=True)

        assert main.show_window_from_tray(11) is True
        assert layer.actions == []

    def test_the_tray_path_just_puts_the_window_back(self, fake_layer):
        # Quiet by default: the helper makes the window visible and never pulls
        # it over whatever the person is doing.
        layer = fake_layer(on_screen=False)

        assert main.show_window_from_tray(13) is True

        assert layer.actions == ["show"]

    def test_the_tray_return_never_asks_for_the_front(
        self, fake_layer, monkeypatch, caplog
    ):
        # Only the click run pulls Telegram forward; the tray return just makes
        # the window visible, so a force run asks once rather than once per site.
        use_raise_mode(monkeypatch, "force")
        layer = fake_layer(on_screen=False, refuses_front=True)

        with caplog.at_level(logging.INFO):
            assert main.show_window_from_tray(17) is True

        assert layer.on_screen is True
        assert "request_front" not in layer.actions
        assert _lines_at_or_above(caplog, logging.WARNING) == []


# ---------------------------------------------------------------------------
# Bringing the window back
# ---------------------------------------------------------------------------

class TestBringingItBack:
    """ensure_primary_window reports the window and whether it came back."""

    @patch("main.time")
    @patch("main.gw")
    def test_a_tray_window_comes_back_and_is_returned(
        self, mock_gw, mock_time, fake_user32, fake_layer, monkeypatch
    ):
        use_title(monkeypatch, "Telegram")
        fake_user32(WindowRecord(5, "Telegram", visible=False))
        layer = fake_layer(on_screen=False, showable=True)
        shown_window = MagicMock()
        shown_window.title = "Telegram"
        shown_window.isMinimized = False
        mock_gw.getWindowsWithTitle.side_effect = [[], [shown_window]]

        window, brought_back = main.ensure_primary_window()

        assert window is shown_window
        assert brought_back is True
        assert layer.actions == ["show"]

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
    def test_a_stand_in_window_is_judged_by_what_it_says_not_by_Windows(
        self, mock_time
    ):
        # The real layer is left in place here. A window object with no real
        # handle must be judged by its own state, never handed to a Windows call.
        settings = MagicMock()
        settings.scale_factor = 1.0
        window = MagicMock()
        window.isMinimized = False
        with patch.object(main, "config", settings):
            assert main.resize_primary_window(window) is True

        window.resizeTo.assert_called_once_with(800, 600)

    @patch("main.time")
    def test_the_size_is_800_by_600_at_100_percent(self, mock_time, fake_layer):
        layer = fake_layer(on_screen=True)
        settings = MagicMock()
        settings.scale_factor = 1.0
        window = MagicMock()
        with patch.object(main, "config", settings):
            assert main.resize_primary_window(window) is True

        window.resizeTo.assert_called_once_with(800, 600)
        assert layer.actions == []

    @patch("main.time")
    def test_the_size_follows_the_scale_factor(self, mock_time, fake_layer):
        fake_layer(on_screen=True)
        settings = MagicMock()
        settings.scale_factor = 1.5
        window = MagicMock()
        with patch.object(main, "config", settings):
            main.resize_primary_window(window)

        window.resizeTo.assert_called_once_with(1200, 900)

    @patch("main.time")
    def test_the_resize_never_asks_for_the_front(
        self, mock_time, fake_layer, monkeypatch, caplog
    ):
        # The resize maths is the job, and the front belongs to the click run:
        # asking here as well would tap the force keys twice per run. So even
        # with "force" chosen, the step only makes the window visible.
        use_raise_mode(monkeypatch, "force")
        layer = fake_layer(on_screen=True)
        settings = MagicMock()
        settings.scale_factor = 1.0
        window = MagicMock()
        with caplog.at_level(logging.INFO):
            with patch.object(main, "config", settings):
                assert main.resize_primary_window(window) is True

        window.resizeTo.assert_called_once_with(800, 600)
        assert layer.actions == []
        assert _lines_at_or_above(caplog, logging.WARNING) == []

    @patch("main.time")
    def test_a_window_that_cannot_be_shown_fails_the_step(
        self, mock_time, fake_layer, caplog
    ):
        # Today's answer for a window nobody can see is a failed step, in the
        # same plain sentence the click runner uses - never a silent success.
        fake_layer(on_screen=False, showable=False)
        settings = MagicMock()
        settings.scale_factor = 1.0
        window = MagicMock()
        with patch.object(main, "config", settings):
            with caplog.at_level(logging.DEBUG):
                assert main.resize_primary_window(window) is False

        assert _lines_at_or_above(caplog, logging.WARNING) == [UNSHOWABLE]
        assert "Windows" not in caplog.text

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
