"""Tests for the click sequence surviving Windows refusing the front.

Windows refuses to hand the front to a program the person is not looking at, and
the old click runner treated that refusal as a fault: it called the window's
activate (the Windows foreground request) bare, the request answered 0, the
window library turned that into a self-contradictory error, and the run gave up
without clicking. A mouse click lands on whatever window is topmost under the
cursor, so the front is not needed at all.

The click runner therefore asks the shared raise helper to put the window on
screen, and only real things stop the clicks: the window cannot be found at all,
it is not on screen and cannot be shown, or a Click Target cannot be shown to be
on top of Telegram. Everything else is a plain note, and an unexpected problem is
one plain sentence.

No test touches a real window, the Windows calls, or the mouse: the helper takes
its window layer as an argument and the tests replace the module-level layer,
exactly as the helper's own tests do. The fakes themselves are shared with those
tests, so the two files cannot disagree about what a window or a layer is.
"""
import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, call

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

import main
from core import window_raise
from window_fakes import FakeWindow, FakeWindowLayer

# The exact sentences this ticket promises.
NOT_ON_SCREEN = "The Telegram window is not on screen and could not be shown."
NOT_FOUND = "Could not find Telegram window for click sequence."
UNEXPECTED = "The click sequence hit an unexpected problem."
COVERED = "A click target is covered by another window and could not be uncovered."

# A message that lies about a foreground request (never the real text, which the
# program must not contain anywhere).
A_LYING_MESSAGE = "Error code from Windows: 0 - the request was cheerful"


@pytest.fixture(autouse=True)
def quiet_raise_mode(monkeypatch):
    """The machine's own setting never reaches these tests.

    The mode is read through one hook, so a test answers it here instead of
    writing the environment, and the helper's tap path stays off by default.
    """
    monkeypatch.setattr(window_raise, "settings_reader", lambda: "quiet")


def use_raise_mode(monkeypatch, mode):
    """Answer the raise mode with *mode*, whatever the machine's file says."""
    monkeypatch.setattr(window_raise, "settings_reader", lambda: mode)


@pytest.fixture
def automator(monkeypatch):
    """Wire the click runner to a fake window, a fake layer, and no real clock."""

    def build(*, layer=None, window=None, click_points=None, click_delay=0.5):
        window = window if window is not None else FakeWindow(topleft=(100, 200))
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
        layer = layer if layer is not None else FakeWindowLayer()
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
        # The force-to-front variant is a setting; a refusal there must be just
        # as harmless, and every click must still happen.
        layer = FakeWindowLayer(on_screen=True, refuses_front=True, in_front=False)
        wiring = automator(layer=layer)
        use_raise_mode(monkeypatch, "force")

        result = main.perform_click_sequence()

        assert result is True
        assert "request_front" in layer.actions
        assert wiring.mouse.click.call_count == 3

    def test_a_lying_request_message_decides_nothing(self, automator, monkeypatch, caplog):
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
        use_raise_mode(monkeypatch, "force")

        with caplog.at_level(logging.DEBUG):
            result = main.perform_click_sequence()

        assert result is True
        assert wiring.mouse.click.call_count == 3
        assert _errors(caplog) == []
        assert [line for line in _debug_messages(caplog) if "focus" in line.lower()] == []

    def test_the_window_is_asked_for_quietly_before_reading_its_corner(
        self, automator
    ):
        # Position reads work without the front, so the raise comes first and
        # the clicks still land relative to the window's own corner.
        layer = FakeWindowLayer(on_screen=False)
        wiring = automator(layer=layer, window=FakeWindow(topleft=(50, 30)))

        main.perform_click_sequence()

        # The show request brings it back; nothing covered a pixel, so nothing
        # was lifted and the undo has nothing of its own to put back.
        assert layer.actions == ["show"]
        assert wiring.mouse.moveTo.call_args_list == [
            call(50 + 44, 30 + 240, duration=0.2),
            call(50 + 207, 30 + 119, duration=0.2),
            call(50 + 755, 30 + 113, duration=0.2),
        ]


# ---------------------------------------------------------------------------
# The occlusion guard: a click only lands on Telegram
# ---------------------------------------------------------------------------

class TestACoveredTargetIsUncovered:
    """A coverer is lifted out of the way without asking for the front."""

    def test_the_click_goes_through_once_the_target_is_uncovered(self, automator):
        # The middle target is covered by another window; lifting Telegram above
        # the rest clears it, and every click still happens.
        layer = FakeWindowLayer(coverers={(100 + 207, 200 + 119): 999})
        wiring = automator(layer=layer)

        result = main.perform_click_sequence()

        assert result is True
        assert wiring.mouse.click.call_count == 3
        assert layer.actions.count("raise_topmost") == 1

    def test_the_guard_runs_before_every_click_not_once_up_front(self, automator):
        # The coverer can arrive mid-sequence: the third click opens a second
        # window. So every target is asked about on its own turn.
        asked = []

        class RecordingLayer(FakeWindowLayer):
            def window_at_point(self, x, y):
                asked.append((x, y))
                return None

        automator(layer=RecordingLayer())

        main.perform_click_sequence()

        assert asked == [
            (100 + 44, 200 + 240),
            (100 + 207, 200 + 119),
            (100 + 755, 200 + 113),
        ]

    def test_the_pixel_asked_about_is_the_pixel_clicked(self, automator):
        # Scale is applied before the question is asked, so a covered target at
        # 150% scaling is the real pixel the mouse goes to.
        layer = FakeWindowLayer(coverers={(50 + 300, 30 + 180): 999})
        wiring = automator(layer=layer, window=FakeWindow(topleft=(50, 30)))
        wiring.config.scale_factor = 1.5
        wiring.config.refresh_scale_factor.return_value = 1.5
        wiring.config.click_points = [(200, 120)]

        result = main.perform_click_sequence()

        assert result is True
        assert layer.actions.count("raise_topmost") == 1
        assert wiring.mouse.moveTo.call_args_list == [call(50 + 300, 30 + 180, duration=0.2)]

    def test_a_pixel_outside_the_window_stops_the_run(self, automator, caplog):
        # A click outside the window's own rectangle would land beside Telegram,
        # so it is the plain covered sentence rather than a blind click.
        layer = FakeWindowLayer(rect=(400, 0, 2000, 2000))
        wiring = automator(layer=layer, window=FakeWindow(topleft=(0, 0)))

        with caplog.at_level(logging.INFO):
            result = main.perform_click_sequence()

        assert result is False
        assert _errors(caplog) == [COVERED]
        # The first target is already outside the window, so nothing was clicked.
        assert wiring.mouse.click.call_count == 0

    def test_a_check_that_cannot_answer_stops_the_run(self, automator, caplog):
        # The invented "carry on anyway" policy is gone: a question nobody can
        # answer is not proof that the click lands, so it is the covered failure.
        class BrokenLayer(FakeWindowLayer):
            def window_at_point(self, x, y):
                raise OSError("The window at that pixel could not be read.")

        wiring = automator(layer=BrokenLayer())

        with caplog.at_level(logging.INFO):
            result = main.perform_click_sequence()

        assert result is False
        assert _errors(caplog) == [COVERED]
        assert wiring.mouse.click.call_count == 0

    def test_a_refused_front_still_uncoveres_the_target(self, automator, caplog):
        # The topmost raise needs no focus, which is exactly why it works where
        # the front request is refused.
        layer = FakeWindowLayer(
            coverers={(100 + 44, 200 + 240): 999}, refuses_front=True, in_front=False
        )
        wiring = automator(layer=layer)

        with caplog.at_level(logging.INFO):
            result = main.perform_click_sequence()

        assert result is True
        assert wiring.mouse.click.call_count == 3
        assert "request_front" not in layer.actions

    def test_a_refused_force_attempt_still_uncoveres_the_target(
        self, automator, monkeypatch, caplog
    ):
        # In the force mode Windows is asked and refuses, and the uncovering
        # carries on regardless: it never needed the front in the first place.
        layer = FakeWindowLayer(
            coverers={(100 + 44, 200 + 240): 999}, refuses_front=True, in_front=False
        )
        wiring = automator(layer=layer)
        # After the fixture, which answers the machine's own choice as quiet.
        use_raise_mode(monkeypatch, "force")

        with caplog.at_level(logging.INFO):
            result = main.perform_click_sequence()

        assert result is True
        assert "request_front" in layer.actions
        assert "raise_topmost" in layer.actions
        assert wiring.mouse.click.call_count == 3

    def test_force_pulls_the_window_forward_once_per_run(self, automator, monkeypatch):
        # The resize step and the click loop used to each raise under force, so
        # the keys were tapped twice. One run pulls Telegram forward once.
        layer = FakeWindowLayer(on_screen=True, in_front=True)
        automator(layer=layer)
        use_raise_mode(monkeypatch, "force")

        main.perform_click_sequence()

        assert layer.actions.count("press_alt") == 1
        assert layer.actions.count("request_front") == 1

    def test_nothing_covering_sets_no_topmost_state(self, automator):
        # The harmless check: Telegram is on top, so nobody is lifted and the
        # stacking is left exactly as it was.
        layer = FakeWindowLayer()
        wiring = automator(layer=layer)

        result = main.perform_click_sequence()

        assert result is True
        assert wiring.mouse.click.call_count == 3
        assert "raise_topmost" not in layer.actions
        assert layer.topmost is False


class TestACoveredTargetThatStaysCovered:
    """A target nobody can uncover is a real failure, in plain words."""

    def test_the_run_fails_with_the_plain_sentence(self, automator, caplog):
        layer = FakeWindowLayer(
            coverers={(100 + 44, 200 + 240): 999}, topmost_lifts=False
        )
        wiring = automator(layer=layer)

        with caplog.at_level(logging.INFO):
            result = main.perform_click_sequence()

        assert result is False
        assert _errors(caplog) == [COVERED]
        assert wiring.mouse.click.call_count == 0

    def test_the_run_stops_at_the_covered_target(self, automator):
        # The clear targets before it clicked normally; nothing after it runs.
        layer = FakeWindowLayer(
            coverers={(100 + 207, 200 + 119): 999}, topmost_lifts=False
        )
        wiring = automator(layer=layer)

        result = main.perform_click_sequence()

        assert result is False
        assert wiring.mouse.click.call_count == 1

    def test_the_sentence_is_not_mistaken_for_an_unexpected_problem(
        self, automator, caplog
    ):
        layer = FakeWindowLayer(
            coverers={(100 + 44, 200 + 240): 999}, topmost_lifts=False
        )
        automator(layer=layer)

        with caplog.at_level(logging.DEBUG):
            main.perform_click_sequence()

        assert UNEXPECTED not in _errors(caplog)


class TestTheTopmostStateIsAlwaysCleared:
    """The second window must never be trapped behind a lifted Telegram."""

    def test_the_success_path_puts_the_stacking_back(self, automator):
        layer = FakeWindowLayer(coverers={(100 + 44, 200 + 240): 999})
        automator(layer=layer)

        result = main.perform_click_sequence()

        assert result is True
        assert layer.topmost is False
        assert layer.actions[-1] == "undo_topmost"

    def test_the_failure_path_puts_the_stacking_back(self, automator):
        layer = FakeWindowLayer(
            coverers={(100 + 44, 200 + 240): 999}, topmost_lifts=False
        )
        automator(layer=layer)

        result = main.perform_click_sequence()

        assert result is False
        assert layer.topmost is False
        assert "undo_topmost" in layer.actions

    def test_an_unexpected_problem_still_puts_the_stacking_back(self, automator):
        # A crash in the middle of the loop is an exit path like any other: the
        # sequence is undone before the plain sentence is reported.
        layer = FakeWindowLayer(coverers={(100 + 44, 200 + 240): 999})
        wiring = automator(layer=layer)
        wiring.mouse.click.side_effect = [None, OSError(A_LYING_MESSAGE)]

        result = main.perform_click_sequence()

        assert result is False
        assert layer.topmost is False
        assert "undo_topmost" in layer.actions

    def test_a_dry_run_stop_still_puts_the_stacking_back(self, automator):
        layer = FakeWindowLayer(coverers={(100 + 207, 200 + 119): 999})
        automator(layer=layer)

        result = main.perform_click_sequence(dry_run=True)

        assert result is True
        assert layer.topmost is False
        assert "undo_topmost" in layer.actions

    def test_the_undo_comes_after_the_last_click(self, automator):
        # Ordering, not merely presence: the clicks happen while Telegram is
        # lifted, and the undo only when the sequence is over.
        layer = FakeWindowLayer(coverers={(100 + 44, 200 + 240): 999})
        wiring = automator(layer=layer)
        clicks_seen = []
        wiring.mouse.click.side_effect = lambda: clicks_seen.append(
            layer.actions.count("undo_topmost")
        )

        main.perform_click_sequence()

        # Every click happened before any undo: the count was still zero.
        assert clicks_seen == [0, 0, 0]
        assert layer.actions.count("undo_topmost") == 1


class TestAPersonWhoPinnedTheWindowThemselves:
    """A Telegram the person keeps always-on-top is their choice, not ours.

    The undo only puts back a stacking this run set. A run that lifted nothing
    must leave the person's own pin exactly as it is - including one that never
    needed to lift, because the covered pixel happened to be clear.
    """

    def test_a_run_that_lifted_nothing_leaves_the_pin_alone(self, automator):
        layer = FakeWindowLayer(on_screen=True, topmost=True)
        wiring = automator(layer=layer)

        result = main.perform_click_sequence()

        assert result is True
        assert wiring.mouse.click.call_count == 3
        assert layer.topmost is True
        assert "undo_topmost" not in layer.actions

    def test_a_run_that_lifted_puts_its_own_lift_back(self, automator):
        # The coverer is lifted over, and the undo takes the lift out again -
        # the person's own pin below it is not what the undo is about.
        layer = FakeWindowLayer(coverers={(100 + 44, 200 + 240): 999})
        automator(layer=layer)

        result = main.perform_click_sequence()

        assert result is True
        assert layer.topmost is False
        assert layer.actions.count("undo_topmost") == 1

    def test_a_pinned_window_that_covers_a_target_keeps_its_pin(self, automator):
        # Here the person's pin is real, and a coverer still wins the pixel. The
        # pin was already in place, so the lift is not this program's to undo,
        # and the person's choice survives the run.
        layer = FakeWindowLayer(
            coverers={(100 + 44, 200 + 240): 999}, topmost=True
        )
        automator(layer=layer)

        result = main.perform_click_sequence()

        assert result is True
        assert layer.topmost is True
        assert "undo_topmost" not in layer.actions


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


class TestTheResizeStepStopsTheClickRun:
    """A window that cannot be put on screen fails the whole Telegram step.

    ``perform_telegram_actions`` sizes the window first and only then clicks. A
    resize step that cannot make the window visible is the spec's real failure,
    and the clicks would land beside it, so they are never attempted - the
    resizer's plain sentence is the whole report.
    """

    def test_an_unshowable_window_is_not_clicked(self, automator, caplog):
        layer = FakeWindowLayer(on_screen=False, showable=False)
        automator(layer=layer)

        with caplog.at_level(logging.DEBUG):
            result = main.perform_telegram_actions()

        assert result is False
        assert _errors(caplog) == [NOT_ON_SCREEN]
        assert main.pyautogui.click.call_count == 0

    def test_the_plain_sentence_is_said_once(self, automator, caplog):
        # The resizer says it; the cycle around the step does not repeat it.
        layer = FakeWindowLayer(on_screen=False, showable=False)
        automator(layer=layer)

        with caplog.at_level(logging.DEBUG):
            main.perform_telegram_actions()

        assert _errors(caplog).count(NOT_ON_SCREEN) == 1

    def test_a_visible_window_is_sized_and_then_clicked(self, automator):
        layer = FakeWindowLayer(on_screen=True)
        wiring = automator(layer=layer)

        result = main.perform_telegram_actions()

        assert result is True
        assert wiring.window.sizes == [(800, 600)]
        assert wiring.mouse.click.call_count == 3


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
        for name in ("main.py", "core/window_raise.py"):
            assert forbidden not in (root / name).read_text(encoding="utf-8")
