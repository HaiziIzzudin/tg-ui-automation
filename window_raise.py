"""The one way this program raises the Telegram window, and what it achieved.

Windows refuses to hand the front to a program the person is not looking at; it
calls that the foreground lock, and a background automation tool hits it all day.
The old code treated that refusal as a fault and aborted, even though a mouse
click lands on whatever window is topmost under the cursor and needs no front at
all. So the front is optional here: the window is made visible, and the result
says what was really achieved.

Every window and Windows call this module needs lives in one small layer, and the
layer is an argument with a real implementation as its default. Tests therefore
never patch the Windows API and never move a real window: they hand in a layer
that answers by hand.

**The seam, in one sentence:** the layer is ``DEFAULT_LAYER`` at module level, and
``raise_window`` falls back to it whenever it is not given one, so a test replaces
``window_raise.DEFAULT_LAYER`` with its fake and every call site - the ones in the
automator included, which pass no layer - goes through that fake. Passing
``layer=`` is the narrower form, for a caller that owns its own layer.

A layer answers these questions, and nothing else:

* ``is_minimized(window)`` - the window is folded on the taskbar;
* ``restore(window)`` - unfold it;
* ``is_on_screen(window)`` - Windows shows it right now;
* ``show(window)`` - bring a hidden window back, without moving or resizing it;
* ``request_front(window)`` - ask Windows for the front; it may refuse;
* ``is_in_front(window)`` - a fresh look at which window holds the front;
* ``press_alt()`` / ``press_ctrl()`` - one synthetic key tap each, used only by
  the force mode: the bare Alt makes this program the last input event, which is
  what lets Windows hand it the front, and the Ctrl closes the menu bar that
  bare Alt opened in the focused app;
* ``wait(seconds)`` - give Windows the moment it needs to settle.

Nothing here raises on a refused front, and nothing decides anything from error
text: the answer comes from a fresh look at which window is in front.
"""

import ctypes
import logging
import os
import time
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger(__name__)

# ShowWindow: restore a window the tray hidden. SetWindowPos flags that show a
# window without moving, resizing, or activating it.
SW_RESTORE = 9
_SWP_SHOW_WITHOUT_MOVING = 0x0001 | 0x0002 | 0x0040

# The two virtual keys the force path taps. A bare Alt press makes this program
# count as the last input event, which is what lets Windows hand it the front;
# the Alt also opens the focused app's menu bar, so a Ctrl tap closes it again.
VK_MENU = 0x12
VK_CONTROL = 0x11
_KEYEVENTF_KEYUP = 0x0002

# How long Windows is given to make the window it was just asked for the front
# actually the front, before the fresh check decides.
FOCUS_CONFIRM_WAIT_SECONDS = 0.1


@dataclass(frozen=True)
class RaiseResult:
    """What raising the window achieved.

    ``visible`` is "on screen at all", ``focused`` is "the foreground check says
    it is in front", and ``uncovered`` is "nothing is known to cover the click
    pixels" - there is no occlusion check yet, so it starts out true.
    """

    visible: bool
    focused: bool
    uncovered: bool


def _handle_of(window):
    """Return the Windows handle behind *window*, or None.

    A window from the window library carries its own handle, and a bare handle is
    accepted too, because the tray path knows one and hands it over. The handle
    is whatever the Windows calls accept, so it is passed on untouched.

    Anything that is not a real handle counts as no handle at all: a stand-in
    window in a test answers every attribute with another stand-in, and handing
    that to a Windows call would be worse than judging the window by what it
    says about itself.
    """
    if isinstance(window, int):
        return window
    handle = getattr(window, "_hWnd", None)
    return handle if isinstance(handle, int) else None


class WindowsLayer:
    """The real window layer: the window library's calls and the Windows ones."""

    def is_minimized(self, window) -> bool:
        return getattr(window, "isMinimized", False) is True

    def restore(self, window) -> None:
        restore = getattr(window, "restore", None)
        if callable(restore):
            restore()

    def is_on_screen(self, window) -> bool:
        handle = _handle_of(window)
        if handle is None:
            # A window object with no handle is judged by what it says about
            # itself; only the Windows checks below need the handle.
            return not getattr(window, "isMinimized", False) and bool(
                getattr(window, "visible", True)
            )
        return bool(ctypes.windll.user32.IsWindowVisible(handle))

    def show(self, window) -> None:
        """Show a hidden window without moving or resizing it.

        Some apps cancel the ordinary show request, so the style is set directly
        after it: that brings the window back without asking the app.
        """
        handle = _handle_of(window)
        if handle is None:
            return
        user32 = ctypes.windll.user32
        user32.ShowWindow(handle, SW_RESTORE)
        if not user32.IsWindowVisible(handle):
            user32.SetWindowPos(handle, 0, 0, 0, 0, 0, _SWP_SHOW_WITHOUT_MOVING)

    def request_front(self, window) -> None:
        """Ask Windows for the front. It may refuse; the caller ignores that."""
        window.activate()

    def press_alt(self) -> None:
        """Tap Alt, so this program counts as the last input event.

        Windows only gives the front to the program that last received input,
        and a bare Alt press is the smallest such event. Its side effect is a
        menu bar opening in the focused app, which ``press_ctrl`` closes.
        """
        _tap_key(VK_MENU)

    def press_ctrl(self) -> None:
        """Tap Ctrl, closing any menu bar the Alt tap opened."""
        _tap_key(VK_CONTROL)

    def is_in_front(self, window) -> bool:
        handle = _handle_of(window)
        if handle is None:
            return False
        return ctypes.windll.user32.GetForegroundWindow() == handle

    def wait(self, seconds: float) -> None:
        time.sleep(seconds)


DEFAULT_LAYER = WindowsLayer()


def _tap_key(virtual_key: int) -> None:
    """Press and release *virtual_key*, the smallest synthetic input event."""
    user32 = ctypes.windll.user32
    user32.keybd_event(virtual_key, 0, 0, 0)
    user32.keybd_event(virtual_key, 0, _KEYEVENTF_KEYUP, 0)


def _force_is_wanted() -> bool:
    """Answer whether the settings ask for the front.

    The mode is read here rather than at the call sites, so every place that
    raises the window follows the setting without changing. ``config`` reads the
    same word once at startup and owns its warning, so this look only needs the
    word itself: a bad value is warned about there, once, rather than on every
    raise. Anything that is not ``force`` stays quiet.
    """
    try:
        return os.getenv("WINDOW_RAISE_MODE", "quiet").strip().lower() == "force"
    except Exception as error:
        logger.debug(f"Could not read the raise mode: {error}")
        return False


def raise_window(
    window,
    *,
    want_focus: Optional[bool] = None,
    layer: Optional[object] = None,
) -> RaiseResult:
    """Put *window* on screen, and optionally ask for the front.

    ``want_focus`` left as ``None`` follows the setting: under ``quiet`` (the
    default) the front is not touched at all, so nothing is pulled over whatever
    the person is doing. An explicit True or False overrides the setting.

    The window is restored when minimized and shown when hidden, and the result
    reports whether it ended up on screen.

    A refused front is not a failure: it is the ordinary answer from Windows to a
    program nobody is looking at, so it is one plain note and a ``focused`` of
    false. Nothing here raises.
    """
    layer = layer if layer is not None else DEFAULT_LAYER
    # The setting decides how the front is asked for; ``want_focus`` decides
    # whether it is asked for at all, and its default comes from the same
    # setting, so an ordinary call site follows the person's choice.
    forced = _force_is_wanted()
    if want_focus is None:
        want_focus = forced

    visible = _make_visible(window, layer)
    focused = False
    if want_focus and visible:
        focused = _ask_for_the_front(window, layer, forced)

    return RaiseResult(visible=visible, focused=focused, uncovered=True)


def _ask_for_the_front(window, layer, forced: bool) -> bool:
    """Ask for the front and return what the fresh check afterwards found.

    A force attempt taps Alt first, so this program counts as the last input
    event and Windows lets it take the front, and taps Ctrl straight afterwards,
    so the menu bar the bare Alt opened in the focused app does not stay open.
    The answer comes from the check, which always has the last word.
    """
    if forced:
        _tap(layer, "press_alt", "Alt")
    try:
        layer.request_front(window)
    except Exception as error:
        # The refusal itself is decided by the check below, never by this error
        # or its text; the detail is only worth a debug line.
        logger.debug(f"The front request did not complete: {error}")
    if forced:
        _tap(layer, "press_ctrl", "Ctrl")
    try:
        layer.wait(FOCUS_CONFIRM_WAIT_SECONDS)
    except Exception as error:
        logger.debug(f"Could not wait for the front: {error}")

    focused = _is_in_front(window, layer)
    if not focused:
        logger.warning("Windows would not switch focus; carrying on.")
    return focused


def _tap(layer, name: str, word: str) -> None:
    """Send one synthetic key through the seam; a fault here changes nothing."""
    try:
        getattr(layer, name)()
    except Exception as error:
        logger.debug(f"The {word} tap did not complete: {error}")


def _make_visible(window, layer) -> bool:
    """Return True once *window* is on screen, showing it if it is not.

    The minimized state is undone first: Windows still calls a minimized window
    visible, so leaving that to the visibility check would click into a window
    folded on the taskbar.
    """
    try:
        if layer.is_minimized(window):
            layer.restore(window)
        if not layer.is_on_screen(window):
            layer.show(window)
        return bool(layer.is_on_screen(window))
    except Exception as error:
        logger.debug(f"The window could not be brought on screen: {error}")
        return False


def _is_in_front(window, layer) -> bool:
    """Answer whether the fresh foreground check names *window*."""
    try:
        return bool(layer.is_in_front(window))
    except Exception as error:
        logger.debug(f"Could not read which window is in front: {error}")
        return False
