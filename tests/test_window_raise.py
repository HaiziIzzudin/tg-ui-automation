"""Tests for the one quiet way every part of the program raises Telegram.

Windows refuses to give the front to a program the person is not looking at, and
that refusal is normal, not a fault: a mouse click lands on whatever window is
topmost under the cursor, so the clicks do not need the front at all. The helper
in ``window_raise`` therefore makes the window visible and reports what it
achieved, and a refused focus is a plain note rather than the end of the run.

Nothing here touches a real window or the Windows calls: the helper takes its
window layer as an argument, and every test hands it a fake that answers
"minimized", "hidden and unshowable", "in front", and "refused" by hand.
"""
import dataclasses
import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import window_raise
from window_raise import RaiseResult, raise_window

REFUSED = "Windows would not switch focus; carrying on."
CHECK_FAILED = "Could not check whether the click target is covered; clicking anyway."

# The handle the fake window carries, so the layer can answer "this window is on
# top at that pixel" without guessing.
TELEGRAM_HANDLE = 4242
STRANGER_HANDLE = 999


# ---------------------------------------------------------------------------
# Fakes: a window and the layer that answers for Windows
# ---------------------------------------------------------------------------

class FakeWindow:
    """A window as the program sees it: a title, a handle, and nothing else."""

    def __init__(self, title="Telegram", handle=TELEGRAM_HANDLE):
        self.title = title
        self._hWnd = handle


class FakeWindowLayer:
    """The Windows seam, answered by hand.

    *minimized* and *on_screen* are the window's state, *showable* says whether
    the show request brings a hidden window back, *refuses_front* makes the
    foreground request fail the way Windows does, *switches* says whether that
    request really brings the window forward, and *in_front* is what the fresh
    foreground check answers.

    *coverer* is the handle of the window lying over the click pixel - None when
    nothing covers it - and *topmost_lifts* says whether the topmost raise really
    puts Telegram above it, as it does on a real desktop.
    """

    def __init__(
        self,
        *,
        minimized=False,
        on_screen=True,
        showable=True,
        refuses_front=False,
        front_error="Windows would not switch focus.",
        switches=True,
        in_front=False,
        coverer=None,
        topmost_lifts=True,
    ):
        self.minimized = minimized
        self.on_screen = on_screen
        self.showable = showable
        self.refuses_front = refuses_front
        self.front_error = front_error
        self.switches = switches
        self.in_front = in_front
        self.coverer = coverer
        self.topmost_lifts = topmost_lifts
        self.topmost = False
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

    def window_at_point(self, x, y):
        """Which window is on top at that pixel: the coverer, or nobody."""
        return None if self.topmost else self.coverer

    def raise_topmost(self, window):
        """Put the window above the rest. It needs no front, so it always works."""
        self.actions.append("raise_topmost")
        if self.topmost_lifts:
            self.topmost = True

    def undo_topmost(self, window):
        self.actions.append("undo_topmost")
        self.topmost = False

    def press_alt(self):
        self.actions.append("press_alt")

    def press_ctrl(self):
        self.actions.append("press_ctrl")

    def wait(self, seconds):
        self.waits.append(seconds)
        self.actions.append("wait")


def _warnings(caplog):
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
    ]


# ---------------------------------------------------------------------------
# The quiet raise: visible, and no focus asked for
# ---------------------------------------------------------------------------

class TestTheQuietRaise:
    """By default the helper never asks for the front, so nobody is interrupted."""

    def test_an_on_screen_window_is_reported_visible_and_left_alone(self):
        layer = FakeWindowLayer(on_screen=True)

        result = raise_window(FakeWindow(), layer=layer)

        assert result.visible is True
        assert result.focused is False
        assert layer.actions == []

    def test_a_quiet_raise_never_asks_for_the_front(self, caplog):
        layer = FakeWindowLayer(on_screen=True, in_front=True)
        with caplog.at_level(logging.INFO):
            raise_window(FakeWindow(), want_focus=False, layer=layer)

        assert "request_front" not in layer.actions
        assert _warnings(caplog) == []


# ---------------------------------------------------------------------------
# On screen: restored, shown, or reported as impossible
# ---------------------------------------------------------------------------

class TestMakingItVisible:
    """A minimized window is restored, a hidden one is shown, both the safe way."""

    def test_a_minimized_window_is_restored(self):
        layer = FakeWindowLayer(minimized=True, on_screen=False)

        result = raise_window(FakeWindow(), layer=layer)

        assert result.visible is True
        assert layer.actions == ["restore"]
        assert layer.minimized is False

    def test_a_minimized_window_is_restored_even_though_it_counts_as_visible(self):
        # Windows still calls a minimized window visible; the taskbar form is
        # what has to be undone before the clicks can land inside it.
        layer = FakeWindowLayer(minimized=True, on_screen=True)

        raise_window(FakeWindow(), layer=layer)

        assert layer.actions == ["restore"]

    def test_a_window_the_tray_hid_is_shown_without_moving(self):
        layer = FakeWindowLayer(minimized=False, on_screen=False)

        result = raise_window(FakeWindow(), layer=layer)

        assert result.visible is True
        assert layer.actions == ["show"]

    def test_a_window_that_cannot_be_shown_is_reported_not_visible(self, caplog):
        layer = FakeWindowLayer(minimized=False, on_screen=False, showable=False)

        with caplog.at_level(logging.DEBUG):
            result = raise_window(FakeWindow(), layer=layer)

        assert result.visible is False
        assert result.focused is False
        assert layer.on_screen is False


# ---------------------------------------------------------------------------
# The front: asked for only when wanted, refused without drama
# ---------------------------------------------------------------------------

class TestTheFrontIsOptional:
    """Refused is normal; the check decides, and the run never ends over it."""

    def test_a_refused_switch_reports_no_focus_and_notes_it_once(self, caplog):
        layer = FakeWindowLayer(on_screen=True, refuses_front=True, in_front=False)

        with caplog.at_level(logging.INFO):
            result = raise_window(FakeWindow(), want_focus=True, layer=layer)

        assert result.visible is True
        assert result.focused is False
        assert _warnings(caplog) == [REFUSED]

    def test_a_refused_switch_raises_nothing(self):
        layer = FakeWindowLayer(on_screen=True, refuses_front=True, in_front=False)

        # The whole point of the ticket: no exception may escape this call.
        assert raise_window(FakeWindow(), want_focus=True, layer=layer).focused is False

    def test_a_granted_switch_reports_focus_and_says_nothing(self, caplog):
        layer = FakeWindowLayer(on_screen=True, refuses_front=False, in_front=True)

        with caplog.at_level(logging.INFO):
            result = raise_window(FakeWindow(), want_focus=True, layer=layer)

        assert result.focused is True
        assert "request_front" in layer.actions
        assert _warnings(caplog) == []

    def test_the_check_decides_even_when_the_request_reported_a_problem(
        self, caplog
    ):
        # The text lies: Windows refused the request and left a message behind,
        # but the fresh check finds the window in front, so this is not a refusal.
        layer = FakeWindowLayer(
            on_screen=True,
            refuses_front=True,
            front_error="Error code from Windows: 0 - something cheerful",
            in_front=True,
        )

        with caplog.at_level(logging.INFO):
            result = raise_window(FakeWindow(), want_focus=True, layer=layer)

        assert result.focused is True
        assert _warnings(caplog) == []

    def test_the_check_decides_even_when_the_request_said_it_worked(self, caplog):
        # The request returned without a word, yet nothing came to the front: the
        # answer comes from the check, not from the call's own report.
        layer = FakeWindowLayer(
            on_screen=True, refuses_front=False, switches=False, in_front=False
        )

        with caplog.at_level(logging.INFO):
            result = raise_window(FakeWindow(), want_focus=True, layer=layer)

        assert result.focused is False
        assert _warnings(caplog) == [REFUSED]

    def test_the_check_is_made_after_a_short_wait(self):
        # Windows needs a moment before the window it was given the front
        # actually holds it, so the check waits first.
        layer = FakeWindowLayer(on_screen=True, refuses_front=False, in_front=True)

        raise_window(FakeWindow(), want_focus=True, layer=layer)

        assert layer.actions == ["request_front", "wait"]
        assert layer.waits == [window_raise.FOCUS_CONFIRM_WAIT_SECONDS]

    def test_a_window_that_cannot_be_shown_is_not_pulled_at(self):
        layer = FakeWindowLayer(on_screen=False, showable=False, in_front=True)

        result = raise_window(FakeWindow(), want_focus=True, layer=layer)

        assert result.visible is False
        assert result.focused is False
        assert "request_front" not in layer.actions


# ---------------------------------------------------------------------------
# The written shape, and the seam the rest of the program uses
# ---------------------------------------------------------------------------

class TestTheRaiseMode:
    """One setting picks between a quiet click and pulling Telegram to the front.

    ``force`` is the optional answer: the tool taps Alt first, so that it counts
    as the last input event and Windows lets it take the front, and taps Ctrl
    afterwards to close any menu bar that bare Alt opened in the focused app.
    ``quiet`` sends no keys at all. Nothing here touches the real keyboard: the
    taps are layer questions like every other Windows call.
    """

    def test_the_default_mode_sends_no_keys_and_asks_for_no_front(self, monkeypatch):
        monkeypatch.delenv("WINDOW_RAISE_MODE", raising=False)
        layer = FakeWindowLayer(on_screen=True)

        result = raise_window(FakeWindow(), layer=layer)

        assert result.focused is False
        assert layer.actions == []

    def test_quiet_sends_no_keys_and_asks_for_no_front(self, monkeypatch, caplog):
        monkeypatch.setenv("WINDOW_RAISE_MODE", "quiet")
        layer = FakeWindowLayer(on_screen=True, in_front=True)

        with caplog.at_level(logging.INFO):
            result = raise_window(FakeWindow(), layer=layer)

        assert result.focused is False
        assert layer.actions == []
        assert _warnings(caplog) == []

    def test_force_taps_alt_then_asks_and_taps_ctrl(self, monkeypatch):
        monkeypatch.setenv("WINDOW_RAISE_MODE", "force")
        layer = FakeWindowLayer(on_screen=True, in_front=True)

        raise_window(FakeWindow(), layer=layer)

        assert layer.actions == ["press_alt", "request_front", "press_ctrl", "wait"]

    def test_force_reports_the_focus_the_check_found(self, monkeypatch, caplog):
        monkeypatch.setenv("WINDOW_RAISE_MODE", "force")
        layer = FakeWindowLayer(on_screen=True, in_front=True)

        with caplog.at_level(logging.INFO):
            result = raise_window(FakeWindow(), layer=layer)

        assert result.focused is True
        assert _warnings(caplog) == []

    def test_force_is_not_fooled_by_a_request_that_reported_success(
        self, monkeypatch, caplog
    ):
        # The request returns without a word and nothing came forward: the fresh
        # check, not the call's own report, is what the result says.
        monkeypatch.setenv("WINDOW_RAISE_MODE", "force")
        layer = FakeWindowLayer(
            on_screen=True, refuses_front=False, switches=False, in_front=False
        )

        with caplog.at_level(logging.INFO):
            result = raise_window(FakeWindow(), layer=layer)

        assert result.focused is False
        assert _warnings(caplog) == [REFUSED]

    def test_a_refused_force_notes_it_exactly_once_and_raises_nothing(
        self, monkeypatch, caplog
    ):
        monkeypatch.setenv("WINDOW_RAISE_MODE", "force")
        layer = FakeWindowLayer(on_screen=True, refuses_front=True, in_front=False)

        with caplog.at_level(logging.INFO):
            result = raise_window(FakeWindow(), layer=layer)

        assert result.visible is True
        assert result.focused is False
        # Once for the whole attempt: the Alt tap and the ordinary request are
        # one try, not two failures.
        assert _warnings(caplog) == [REFUSED]
        assert "press_ctrl" in layer.actions

    def test_an_explicit_no_focus_overrides_the_force_setting(
        self, monkeypatch, caplog
    ):
        monkeypatch.setenv("WINDOW_RAISE_MODE", "force")
        layer = FakeWindowLayer(on_screen=True, in_front=True)

        with caplog.at_level(logging.INFO):
            result = raise_window(FakeWindow(), want_focus=False, layer=layer)

        assert result.focused is False
        assert layer.actions == []
        assert _warnings(caplog) == []

    def test_an_explicit_focus_overrides_the_quiet_setting(self, monkeypatch):
        # Tickets 01, 02 and 04 ask for the front explicitly; the setting may not
        # take that away, and it adds no keys of its own.
        monkeypatch.setenv("WINDOW_RAISE_MODE", "quiet")
        layer = FakeWindowLayer(on_screen=True, in_front=True)

        result = raise_window(FakeWindow(), want_focus=True, layer=layer)

        assert result.focused is True
        assert layer.actions == ["request_front", "wait"]

    def test_under_force_an_explicitly_wanted_front_is_forced_too(self, monkeypatch):
        # The mode decides how the front is asked for, so a caller that wants it
        # under force gets the taps as well; that is the whole point of the mode.
        monkeypatch.setenv("WINDOW_RAISE_MODE", "force")
        layer = FakeWindowLayer(on_screen=True, in_front=True)

        raise_window(FakeWindow(), want_focus=True, layer=layer)

        assert layer.actions == ["press_alt", "request_front", "press_ctrl", "wait"]

    def test_a_force_attempt_that_cannot_show_the_window_touches_no_front(
        self, monkeypatch
    ):
        monkeypatch.setenv("WINDOW_RAISE_MODE", "force")
        layer = FakeWindowLayer(on_screen=False, showable=False)

        assert raise_window(FakeWindow(), layer=layer).focused is False
        assert "press_alt" not in layer.actions
        assert "request_front" not in layer.actions

    def test_the_real_layer_can_tap_the_keys(self):
        # The taps are layer questions, so a test never presses a real key; only
        # the ability is checked here, not the pressing.
        layer = window_raise.WindowsLayer()

        assert callable(layer.press_alt)
        assert callable(layer.press_ctrl)


class TestTheShape:
    """Three fixed fields, so the tickets after this one build on solid ground."""

    def test_the_result_has_exactly_the_three_fields(self):
        names = [field.name for field in dataclasses.fields(RaiseResult)]

        assert names == ["visible", "focused", "uncovered"]

    def test_the_result_cannot_be_changed_after_it_is_returned(self):
        result = RaiseResult(visible=True, focused=False, uncovered=True)

        with pytest.raises(dataclasses.FrozenInstanceError):
            result.focused = True

    def test_with_no_occlusion_check_nothing_is_claimed_to_cover_the_window(self):
        layer = FakeWindowLayer(on_screen=True, coverer=STRANGER_HANDLE)

        assert raise_window(FakeWindow(), layer=layer).uncovered is True

    def test_click_points_are_only_checked_when_they_are_passed(self):
        # No points means no question to ask: the old behaviour, untouched.
        layer = FakeWindowLayer(on_screen=True, coverer=STRANGER_HANDLE)

        assert raise_window(FakeWindow(), click_points=None, layer=layer).uncovered is True
        assert layer.actions == []


# ---------------------------------------------------------------------------
# The occlusion guard: which window is on top at the click pixel
# ---------------------------------------------------------------------------

class TestThePointGuard:
    """A click may only land on Telegram; a coverer is lifted out of the way.

    The question "which window is on top at that pixel" and the answer "put
    Telegram above the rest without giving it the front" are layer questions,
    like every other Windows call here, and they need no focus at all.
    """

    def test_nothing_covering_is_reported_clear_and_raises_nothing(self):
        layer = FakeWindowLayer(on_screen=True, coverer=None)

        assert window_raise.ensure_point_uncovered(FakeWindow(), 50, 60, layer=layer) is True

        # The harmless check leaves the stacking alone: nobody is put on top.
        assert layer.actions == []
        assert layer.topmost is False
    def test_a_coverer_that_the_topmost_raise_lifts_lets_the_click_through(self):
        layer = FakeWindowLayer(on_screen=True, coverer=STRANGER_HANDLE)

        assert window_raise.ensure_point_uncovered(FakeWindow(), 50, 60, layer=layer) is True

        assert layer.actions == ["raise_topmost"]
        assert layer.topmost is True

    def test_a_coverer_that_stays_on_top_is_reported_covered(self):
        layer = FakeWindowLayer(
            on_screen=True, coverer=STRANGER_HANDLE, topmost_lifts=False
        )

        assert window_raise.ensure_point_uncovered(FakeWindow(), 50, 60, layer=layer) is False

        # One raise attempt is all a covered target gets.
        assert layer.actions == ["raise_topmost"]

    def test_uncovering_needs_no_focus(self):
        # The whole design: a topmost window sits above the rest whatever holds
        # the front, so a refused focus changes nothing here.
        layer = FakeWindowLayer(
            on_screen=True, coverer=STRANGER_HANDLE, refuses_front=True, in_front=False
        )

        assert window_raise.ensure_point_uncovered(FakeWindow(), 50, 60, layer=layer) is True

        assert "request_front" not in layer.actions
        assert layer.actions == ["raise_topmost"]

    def test_the_pixel_is_the_pixel_that_is_asked_about(self):
        asked = []

        class RecordingLayer(FakeWindowLayer):
            def window_at_point(self, x, y):
                asked.append((x, y))
                return None

        layer = RecordingLayer(on_screen=True)

        window_raise.ensure_point_uncovered(FakeWindow(), 1500, 900, layer=layer)

        assert asked == [(1500, 900)]

    def test_a_broken_point_check_warns_once_and_lets_the_click_through(
        self, caplog
    ):
        # A check that cannot answer is not proof of a coverer, so the click
        # goes ahead: the guard must not invent a failure.
        class BrokenLayer(FakeWindowLayer):
            def window_at_point(self, x, y):
                raise OSError("The window at that pixel could not be read.")

        layer = BrokenLayer(on_screen=True)

        with caplog.at_level(logging.INFO):
            result = window_raise.ensure_point_uncovered(
                FakeWindow(), 50, 60, layer=layer
            )

        assert result is True
        assert _warnings(caplog) == [CHECK_FAILED]


class TestTheTopmostUndo:
    """Whatever the sequence did to the stacking is undone when it ends."""

    def test_the_undo_takes_the_window_back_out_of_the_top_layer(self):
        layer = FakeWindowLayer(on_screen=True, coverer=STRANGER_HANDLE)
        window_raise.ensure_point_uncovered(FakeWindow(), 50, 60, layer=layer)

        window_raise.undo_topmost(FakeWindow(), layer=layer)

        assert layer.actions == ["raise_topmost", "undo_topmost"]
        assert layer.topmost is False
    def test_the_undo_is_harmless_when_nothing_was_lifted(self):
        layer = FakeWindowLayer(on_screen=True)

        window_raise.undo_topmost(FakeWindow(), layer=layer)

        assert layer.actions == ["undo_topmost"]
        assert layer.topmost is False
    def test_a_broken_undo_raises_nothing(self):
        class BrokenLayer(FakeWindowLayer):
            def undo_topmost(self, window):
                raise OSError("The window could not be put back.")

        layer = BrokenLayer(on_screen=True)

        # Nothing may escape the end of a sequence.
        assert window_raise.undo_topmost(FakeWindow(), layer=layer) is None


class TestTheRaiseReportsTheClickPoints:
    """The appended keyword: silent when unused, the truth when used."""

    def test_points_nothing_covers_are_reported_uncovered(self):
        layer = FakeWindowLayer(on_screen=True, coverer=None)

        result = raise_window(
            FakeWindow(), click_points=[(50, 60), (70, 80)], layer=layer
        )

        assert result.uncovered is True
        assert layer.actions == []

    def test_points_a_topmost_raise_uncovered_are_reported_uncovered(self):
        layer = FakeWindowLayer(on_screen=True, coverer=STRANGER_HANDLE)

        result = raise_window(FakeWindow(), click_points=[(50, 60)], layer=layer)

        assert result.visible is True
        assert result.uncovered is True
        assert layer.actions == ["raise_topmost"]

    def test_a_point_that_stays_covered_is_reported_not_uncovered(self):
        layer = FakeWindowLayer(
            on_screen=True, coverer=STRANGER_HANDLE, topmost_lifts=False
        )

        result = raise_window(FakeWindow(), click_points=[(50, 60)], layer=layer)

        assert result.visible is True
        assert result.uncovered is False

    def test_every_point_must_be_clear(self):
        # One covered target is enough to make the answer no; the side-effect
        # questions are asked per point, in order.
        asked = []

        class FirstClear(FakeWindowLayer):
            def window_at_point(self, x, y):
                asked.append((x, y))
                return STRANGER_HANDLE if x > 900 else None

        layer = FirstClear(on_screen=True)

        result = raise_window(
            FakeWindow(), click_points=[(50, 60), (1000, 60)], layer=layer
        )

        assert result.uncovered is False
        assert asked == [(50, 60), (1000, 60), (1000, 60)]

    def test_an_empty_list_of_points_is_nothing_to_check(self):
        layer = FakeWindowLayer(on_screen=True, coverer=STRANGER_HANDLE)

        assert raise_window(FakeWindow(), click_points=[], layer=layer).uncovered is True
        assert layer.actions == []

    def test_a_window_that_cannot_be_shown_has_no_points_checked(self):
        # Clicking into a window nobody can see lands on whatever is under that
        # pixel, so the points are not worth asking about.
        layer = FakeWindowLayer(on_screen=False, showable=False, coverer=STRANGER_HANDLE)

        result = raise_window(FakeWindow(), click_points=[(50, 60)], layer=layer)

        assert result.visible is False
        assert result.uncovered is False
        # The show attempt is the ordinary one; no topmost state is set to hide a
        # window nobody can see.
        assert "raise_topmost" not in layer.actions


class TestTheDefaultSeam:
    """The program's own call sites take the default layer; tests replace it."""

    def test_the_module_level_layer_is_what_a_call_without_one_uses(
        self, monkeypatch
    ):
        layer = FakeWindowLayer(minimized=True, on_screen=False)
        monkeypatch.setattr(window_raise, "DEFAULT_LAYER", layer)

        result = raise_window(FakeWindow())

        assert result.visible is True
        assert layer.actions == ["restore"]

    def test_the_helper_does_not_depend_on_the_automator(self):
        # The automator will import this module, never the other way round; a
        # cycle would make either import order explode.
        import subprocess

        completed = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, window_raise; assert 'main' not in sys.modules",
            ],
            cwd=str(Path(__file__).parent.parent),
            capture_output=True,
            text=True,
        )

        assert completed.returncode == 0, completed.stderr


class TestTheRealLayer:
    """The real layer's window-facing half; the Windows calls are the tray's job.

    Only the parts that speak to the window object are exercised here, because
    reaching for the Windows calls directly is exactly what these tests must not
    do. The tray path's own tests cover the handle-based half.
    """

    def _layer(self):
        return window_raise.WindowsLayer()

    def test_the_program_defaults_to_the_real_layer(self):
        assert isinstance(window_raise.DEFAULT_LAYER, window_raise.WindowsLayer)

    def test_a_minimized_window_says_so(self):
        window = FakeWindow()
        window.isMinimized = True

        assert self._layer().is_minimized(window) is True

    def test_restoring_asks_the_window_to_restore_itself(self):
        calls = []

        class Restorable(FakeWindow):
            def restore(self):
                calls.append("restore")

        self._layer().restore(Restorable())

        assert calls == ["restore"]

    def test_asking_for_the_front_activates_the_window(self):
        calls = []

        class Activable(FakeWindow):
            def activate(self):
                calls.append("activate")

        self._layer().request_front(Activable())

        assert calls == ["activate"]

    def test_a_window_with_no_handle_is_not_in_front(self):
        # Without a handle there is nothing to compare against, and a guess would
        # be worse than the honest answer.
        assert self._layer().is_in_front(FakeWindow()) is False

    def test_a_bare_window_handle_is_read_as_its_own_handle(self):
        # The tray path holds a handle, not a window object, and hands it over.
        assert window_raise._handle_of(4242) == 4242


class TestABareHandleIsAccepted:
    """The tray path knows a window handle; the helper takes one as a window."""

    def test_a_handle_is_raised_like_a_window(self):
        layer = FakeWindowLayer(on_screen=False)

        result = raise_window(4242, layer=layer)

        assert result.visible is True
        assert layer.actions == ["show"]


class TestFaultsDoNotRaise:
    """A window call that misbehaves is reported, never thrown at the caller."""

    def test_a_broken_visibility_check_reports_the_window_as_not_visible(self):
        class BrokenLayer(FakeWindowLayer):
            def is_on_screen(self, window):
                raise OSError("The window list could not be read.")

        layer = BrokenLayer(on_screen=False)

        assert raise_window(FakeWindow(), layer=layer).visible is False

    def test_a_broken_foreground_check_reports_no_focus(self):
        class BrokenLayer(FakeWindowLayer):
            def is_in_front(self, window):
                raise OSError("The foreground window could not be read.")

        layer = BrokenLayer(on_screen=True)
        # Whether this counts as a refusal is settled by the check alone, and
        # the broken check is not proof of success.
        assert raise_window(FakeWindow(), want_focus=True, layer=layer).focused is False

    def test_a_broken_restore_is_reported_as_not_visible(self):
        class BrokenLayer(FakeWindowLayer):
            def restore(self, window):
                raise OSError("The window could not be restored.")

        layer = BrokenLayer(minimized=True, on_screen=False)

        assert raise_window(FakeWindow(), layer=layer).visible is False

    def test_a_real_layer_call_that_fails_is_not_visible(self):
        # The one place a real call is allowed to run: the window is a stand-in
        # with nothing behind it, so the Windows side answers "nothing there".
        class Unshowable(FakeWindow):
            def restore(self):
                raise OSError("The window could not be restored.")

            isMinimized = True

        assert raise_window(Unshowable()).visible is False
