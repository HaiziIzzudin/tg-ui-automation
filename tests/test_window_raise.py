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


# ---------------------------------------------------------------------------
# Fakes: a window and the layer that answers for Windows
# ---------------------------------------------------------------------------

class FakeWindow:
    """A window as the program sees it: a title, and nothing else it must ask."""

    def __init__(self, title="Telegram"):
        self.title = title


class FakeWindowLayer:
    """The Windows seam, answered by hand.

    *minimized* and *on_screen* are the window's state, *showable* says whether
    the show request brings a hidden window back, *refuses_front* makes the
    foreground request fail the way Windows does, *switches* says whether that
    request really brings the window forward, and *in_front* is what the fresh
    foreground check answers.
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
        layer = FakeWindowLayer(on_screen=True)

        assert raise_window(FakeWindow(), layer=layer).uncovered is True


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
