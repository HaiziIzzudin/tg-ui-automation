"""Tests for the click sequence surviving Windows refusing the front.

Windows refuses to hand the front to a program the person is not looking at, and
the old click runner treated that refusal as a fault: it called the window's
activate (the Windows foreground request) bare, the request answered 0, the
window library turned that into a self-contradictory error, and the run gave up
without clicking. A mouse click lands on whatever window is topmost under the
cursor, so the front is not needed at all.

The click runner therefore asks the shared raise helper to put the window on
screen quietly, and only two things stop the clicks: the window cannot be found
at all, or it is not on screen and cannot be shown. Everything else is a plain
note, and an unexpected problem is one plain sentence.

No test touches a real window, the Windows calls, or the mouse: the helper takes
its window layer as an argument and the tests hand in a fake, exactly as the
helper's own tests do.
"""
import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, call

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import main
import window_raise

# The exact sentences this ticket promises.
NOT_ON_SCREEN = "The Telegram window is not on screen and could not be shown."
NOT_FOUND = "Could not find Telegram window for click sequence."
UNEXPECTED = "The click sequence hit an unexpected problem."

# A message that lies about a foreground request (never the real text, which the
# program must not contain anywhere).
A_LYING_MESSAGE = "Error code from Windows: 0 - the request was cheerful"


# ---------------------------------------------------------------------------
# Fakes: a window, the layer that answers for Windows, and the wiring
# ---------------------------------------------------------------------------

class FakeTelegramWindow:
    """A window as the click runner sees it: a title, a corner, and its state."""

    def __init__(self, x=100, y=200, title="Telegram", minimized=False):
        self.title = title
        self.topleft = (x, y)
        self.isMinimized = minimized
        self.activations = 0

    def activate(self):
        # The real layer's front request lands here; the click runner must not
        # call it directly any more.
        self.activations += 1


class FakeWindowLayer:
    """The Windows seam, answered by hand.

    *minimized* and *on_screen* are the window's state, *showable* says whether
    the show request brings a hidden window back, *refuses_front* makes the
    foreground request fail the way Windows does, and *in_front* is what the
    fresh foreground check answers.
    """

    def __init__(
        self,
        *,
        minimized=False,
        on_screen=True,
        showable=True,
        refuses_front=False,
        front_error=A_LYING_MESSAGE,
        switches=True,
        in_front=False,
    ):
        self.minimized = minimized
        self.on_screen = on_screen
        self.showable = showable
        self.refuses_front = refuses_front
        self.front_error = front_error
        self.switches = switches
        self.in_front = in_front
        self.actions = []
        self.waits = []

    def is_minimized(self, window):
        return self.minimized

    def restore(self, window):
        self.actions.append("restore")
        self.minimized = False
        self.on_screen = True

    def is_on_screen(self, window):
        return self.on_screen

    def show(self, window):
        self.actions.append("show")
        if self.showable:
            self.on_screen = True

    def request_front(self, window):
        self.actions.append("request_front")
        if self.refuses_front:
            raise OSError(self.front_error)
        if self.switches:
            self.in_front = True

    def is_in_front(self, window):
        return self.in_front

    def wait(self, seconds):
        self.waits.append(seconds)


@pytest.fixture
def automator(monkeypatch):
    """Wire the click runner to a fake window, a fake layer, and no real clock."""

    def build(*, layer=None, window=None, click_points=None, click_delay=0.5):
        window = window if window is not None else FakeTelegramWindow()
        # The quiet run in every test here, whatever the machine's settings say.
        monkeypatch.delenv("WINDOW_RAISE_MODE", raising=False)
        config = MagicMock()
        config.primary_window_title = "Telegram"
        config.scale_factor = 1.0
        config.refresh_scale_factor = MagicMock(return_value=1.0)
        config.click_delay_seconds = click_delay
        config.click_points = (
            [(44, 240), (207, 119), (755, 113)]
            if click_points is None
            else click_points
        )
        windows = MagicMock()
        windows.getWindowsWithTitle.return_value = [window]
        monkeypatch.setattr(main, "config", config)
        monkeypatch.setattr(main, "gw", windows)
        monkeypatch.setattr(main, "pyautogui", MagicMock())
        monkeypatch.setattr(main, "time", MagicMock())
        if layer is not None:
            monkeypatch.setattr(window_raise, "DEFAULT_LAYER", layer)
        return SimpleNamespace(
            window=window, config=config, layer=layer, mouse=main.pyautogui
        )

    return build


def _errors(caplog):
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.ERROR
    ]


def _debug_messages(caplog):
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.DEBUG
    ]


# ---------------------------------------------------------------------------
# The exact case that used to print the fake Windows error
# ---------------------------------------------------------------------------

class TestARefusedFrontDoesNotAbort:
    """A refusal is not a fault: every configured click still happens."""

    def test_the_run_clicks_through_a_refused_front(self, automator, caplog):
        layer = FakeWindowLayer(on_screen=True, refuses_front=True, in_front=False)
        wiring = automator(layer=layer)

        with caplog.at_level(logging.INFO):
            result = main.perform_click_sequence()

        assert result is True
        assert wiring.mouse.moveTo.call_count == 3
        assert wiring.mouse.click.call_count == 3
        assert _errors(caplog) == []

    def test_the_quiet_raise_never_asks_for_the_front(self, automator):
        # The whole point of the quiet variant: nothing is pulled over whatever
        # the person is doing, so no refusal can even arise here.
        layer = FakeWindowLayer(on_screen=True, refuses_front=True, in_front=False)
        automator(layer=layer)

        main.perform_click_sequence()

        assert "request_front" not in layer.actions

    def test_the_window_is_never_activated_behind_the_helpers_back(self, automator):
        # The old bare activation is what produced the fake error; the runner
        # must go through the helper and nothing else.
        wiring = automator(layer=FakeWindowLayer(on_screen=True, refuses_front=True))

        main.perform_click_sequence()

        assert wiring.window.activations == 0

    def test_a_refused_front_while_focus_is_asked_for_still_clicks(
        self, automator, monkeypatch
    ):
        # The force-to-front variant arrives behind a setting later; a refusal
        # there must be just as harmless, and every click must still happen.
        layer = FakeWindowLayer(on_screen=True, refuses_front=True, in_front=False)
        wiring = automator(layer=layer)
        monkeypatch.setattr(
            main,
            "raise_window",
            lambda window: window_raise.raise_window(window, want_focus=True),
        )

        result = main.perform_click_sequence()

        assert result is True
        assert "request_front" in layer.actions
        assert wiring.mouse.click.call_count == 3

    def test_a_lying_request_message_decides_nothing(self, automator, caplog):
        # The helper reports what it achieved, and the click runner reads that
        # outcome only. A seam whose front request throws a cheerful-looking
        # problem, while its fresh foreground check says the window is in front,
        # is not a focus failure and must not end the run.
        layer = FakeWindowLayer(
            on_screen=True,
            refuses_front=True,
            front_error=A_LYING_MESSAGE,
            in_front=True,
        )
        wiring = automator(layer=layer)

        with caplog.at_level(logging.DEBUG):
            result = main.perform_click_sequence()

        assert result is True
        assert wiring.mouse.click.call_count == 3
        assert _errors(caplog) == []
        assert [line for line in _debug_messages(caplog) if "focus" in line.lower()] == []

    def test_a_result_without_focus_still_clicks(self, automator, monkeypatch):
        # Whether focus was won or lost is the helper's business and never the
        # click runner's: the same run happens either way.
        automator(layer=FakeWindowLayer())
        monkeypatch.setattr(
            main,
            "raise_window",
            lambda window: window_raise.RaiseResult(
                visible=True, focused=False, uncovered=True
            ),
        )

        result = main.perform_click_sequence()

        assert result is True
        assert main.pyautogui.click.call_count == 3

    def test_the_window_is_asked_for_quietly_before_reading_its_corner(
        self, automator
    ):
        # Position reads work without the front, so the raise comes first and
        # the clicks still land relative to the window's own corner.
        layer = FakeWindowLayer(on_screen=False)
        wiring = automator(layer=layer, window=FakeTelegramWindow(x=50, y=30))

        main.perform_click_sequence()

        assert layer.actions == ["show"]
        assert wiring.mouse.moveTo.call_args_list == [
            call(50 + 44, 30 + 240, duration=0.2),
            call(50 + 207, 30 + 119, duration=0.2),
            call(50 + 755, 30 + 113, duration=0.2),
        ]


# ---------------------------------------------------------------------------
# The real failures
# ---------------------------------------------------------------------------

class TestAWindowThatCannotBeShown:
    """Not on screen and unshowable is a real failure, in plain words."""

    def test_the_run_fails_with_the_plain_sentence(self, automator, caplog):
        layer = FakeWindowLayer(minimized=False, on_screen=False, showable=False)
        wiring = automator(layer=layer)

        with caplog.at_level(logging.DEBUG):
            result = main.perform_click_sequence()

        assert result is False
        assert _errors(caplog) == [NOT_ON_SCREEN]
        assert wiring.mouse.click.call_count == 0

    def test_the_raw_library_text_is_never_the_cause(self, automator, caplog):
        layer = FakeWindowLayer(minimized=False, on_screen=False, showable=False)
        automator(layer=layer)

        with caplog.at_level(logging.DEBUG):
            main.perform_click_sequence()

        assert A_LYING_MESSAGE not in _errors(caplog)


class TestTheWindowIsMissing:
    """Not found at all keeps the sentence the run already had."""

    def test_the_existing_sentence_and_a_failed_run(self, automator, caplog, monkeypatch):
        automator(layer=FakeWindowLayer())
        main.gw.getWindowsWithTitle.return_value = []
        # A hidden window search must find nothing either.
        monkeypatch.setattr(main, "find_hidden_primary_window", lambda: None)

        with caplog.at_level(logging.INFO):
            result = main.perform_click_sequence()

        assert result is False
        assert _errors(caplog) == [NOT_FOUND]

    def test_no_click_points_is_not_a_failure(self, automator, caplog):
        layer = FakeWindowLayer()
        wiring = automator(layer=layer, click_points=[])

        with caplog.at_level(logging.INFO):
            result = main.perform_click_sequence()

        assert result is True
        assert _errors(caplog) == []
        assert wiring.mouse.click.call_count == 0
        assert layer.actions == []


# ---------------------------------------------------------------------------
# The catch-all: one plain sentence, the raw detail only at debug
# ---------------------------------------------------------------------------

class TestAnUnexpectedProblem:
    """Anything unforeseen is plain, and never the library's own words."""

    def test_the_run_reports_one_plain_sentence(self, automator, caplog):
        wiring = automator(layer=FakeWindowLayer())
        wiring.mouse.moveTo.side_effect = OSError(A_LYING_MESSAGE)

        with caplog.at_level(logging.DEBUG):
            result = main.perform_click_sequence()

        assert result is False
        assert UNEXPECTED in _errors(caplog)
        assert A_LYING_MESSAGE not in _errors(caplog)

    def test_the_raw_detail_is_kept_at_debug_level(self, automator, caplog):
        wiring = automator(layer=FakeWindowLayer())
        wiring.mouse.moveTo.side_effect = OSError(A_LYING_MESSAGE)

        with caplog.at_level(logging.DEBUG):
            main.perform_click_sequence()

        assert any(A_LYING_MESSAGE in line for line in _debug_messages(caplog))

    def test_a_failure_does_not_hide_the_clicks_before_it(self, automator, caplog):
        wiring = automator(layer=FakeWindowLayer())
        wiring.mouse.click.side_effect = [None, OSError(A_LYING_MESSAGE)]

        with caplog.at_level(logging.DEBUG):
            result = main.perform_click_sequence()

        assert result is False
        assert wiring.mouse.click.call_count == 2


# ---------------------------------------------------------------------------
# The promises, read straight off the source
# ---------------------------------------------------------------------------

class TestTheSourcePromises:
    """The fake Windows sentence appears nowhere, in code or in these tests."""

    def test_the_fake_error_text_is_absent(self):
        # Spelled in pieces so this guard cannot itself contain the phrase: the
        # fake Windows sentence exists nowhere in the program the tests guard.
        forbidden = "0 - The operation completed " + "successfully"
        root = Path(__file__).parent.parent
        for name in ("main.py", "window_raise.py"):
            assert forbidden not in (root / name).read_text(encoding="utf-8")
