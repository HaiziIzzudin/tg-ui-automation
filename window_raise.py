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
* ``window_at_point(x, y)`` - which window lies on top at that pixel, as a
  handle, or None when nothing is there;
* ``raise_topmost(window)`` / ``undo_topmost(window)`` - put the window above
  every ordinary window for a while, and put it back. This needs no front at
  all: a topmost window sits above the rest whatever holds the front, which is
  what makes the occlusion guard work where the front request is refused;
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
from ctypes import wintypes
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger(__name__)

# ShowWindow: restore a window the tray hidden. SetWindowPos flags that show a
# window without moving, resizing, or activating it.
SW_RESTORE = 9
_SWP_SHOW_WITHOUT_MOVING = 0x0001 | 0x0002 | 0x0040

# The top of the ordinary stacking order and the way back out of it. A window
# put here sits above every normal window, focused or not, so a click lands on
# it without this program ever needing the front.
HWND_TOPMOST = -1
HWND_NOTOPMOST = -2
# Keep the window exactly where it is while the stacking changes: no move, no
# resize, and no activation, so nobody is interrupted.
_SWP_KEEP_PLACE = 0x0001 | 0x0002 | 0x0010

# GetAncestor: a click pixel lands on the innermost control, and the window a
# person means is the top-level one it belongs to.
_GA_ROOT = 2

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
    pixels" - true unless the caller passed the pixels to check.
    """

    visible: bool
    focused: bool
    uncovered: bool


def _handle_of(window):
    """Return the Windows handle behind *window*, or None.

    A window from the window library carries its own handle as an integer, and a
    bare integer handle is accepted too, because the tray path knows one and
    hands it over. Anything else is not a handle: passing it to the Windows calls
    would be a guess at best, so the callers fall back to what the window says
    about itself.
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

    def window_at_point(self, x, y) -> Optional[int]:
        """Which top-level window lies on top at that pixel, as a handle.

        The answer is None when nothing is there - the desktop itself. The
        innermost control the pixel lands on is walked up to its top-level
        window, because a button and the window around it are the same answer to
        the question "is this Telegram".
        """
        user32 = ctypes.windll.user32
        # A handle is pointer-sized and ctypes would otherwise read it as a
        # signed 32-bit number, which cuts a real handle in half.
        user32.WindowFromPoint.argtypes = [wintypes.POINT]
        user32.WindowFromPoint.restype = wintypes.HWND
        user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        user32.GetAncestor.restype = wintypes.HWND
        found = user32.WindowFromPoint(wintypes.POINT(int(x), int(y)))
        if not found:
            return None
        root = user32.GetAncestor(found, _GA_ROOT) or found
        return int(root)

    def raise_topmost(self, window) -> None:
        """Put the window above every ordinary window, keeping its place.

        No activation, so nothing is pulled over the person's work: a topmost
        window wins the pixel whatever holds the front.
        """
        handle = _handle_of(window)
        if handle is None:
            return
        ctypes.windll.user32.SetWindowPos(
            handle, HWND_TOPMOST, 0, 0, 0, 0, _SWP_KEEP_PLACE
        )

    def undo_topmost(self, window) -> None:
        """Take the window back out of the top layer, keeping its place."""
        handle = _handle_of(window)
        if handle is None:
            return
        ctypes.windll.user32.SetWindowPos(
            handle, HWND_NOTOPMOST, 0, 0, 0, 0, _SWP_KEEP_PLACE
        )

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
    click_points=None,
) -> RaiseResult:
    """Put *window* on screen, and optionally ask for the front.

    ``want_focus`` left as ``None`` follows the setting: under ``quiet`` (the
    default) the front is not touched at all, so nothing is pulled over whatever
    the person is doing. An explicit True or False overrides the setting.

    The window is restored when minimized and shown when hidden, and the result
    reports whether it ended up on screen.

    ``click_points`` is the caller's list of real pixel positions it is about to
    click. Left out, nothing is checked and ``uncovered`` stays true, which is
    the plain raise every other call site wants. Passed, each point is checked
    and any coverer is lifted out of the way, so the result says the truth about
    whether a click there would really land on this window.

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

    uncovered = True
    if click_points:
        # A window nobody can see cannot have its pixels clicked: whatever lies
        # under them is the coverer. Otherwise the helper uncovers what it can
        # and reports the rest honestly, for the caller to act on.
        uncovered = visible and all(
            ensure_point_uncovered(window, x, y, layer=layer)
            for x, y in click_points
        )

    return RaiseResult(visible=visible, focused=focused, uncovered=uncovered)


def ensure_point_uncovered(window, x, y, *, layer: Optional[object] = None) -> bool:
    """Answer whether a click at that pixel would land on *window*.

    When another window is on top there, this window is put above the rest - a
    topmost raise, which needs no front, so a refused focus changes nothing -
    and the pixel is asked about again. The answer is the second look, never the
    raise's own report.

    A check that cannot answer is not proof of a coverer, so it is one plain
    note and a yes; the guard must never invent a failure of its own.
    """
    layer = layer if layer is not None else DEFAULT_LAYER
    try:
        if _is_window_at(window, x, y, layer):
            return True
        layer.raise_topmost(window)
        return _is_window_at(window, x, y, layer)
    except Exception as error:
        logger.debug(f"The click target could not be checked: {error}")
        logger.warning(
            "Could not check whether the click target is covered; clicking anyway."
        )
        return True


def undo_topmost(window, *, layer: Optional[object] = None) -> None:
    """Take *window* back out of the top layer, whatever the sequence achieved.

    This runs at the end of every sequence, so the second window the clicks open
    is never left trapped behind a lifted Telegram. It touches no focus and never
    raises: putting the stacking back is housekeeping.
    """
    layer = layer if layer is not None else DEFAULT_LAYER
    try:
        layer.undo_topmost(window)
    except Exception as error:
        logger.debug(f"The window could not be put back in the stack: {error}")


def _is_window_at(window, x, y, layer) -> bool:
    """Answer whether the window on top at that pixel is *window* itself.

    Without a handle there is nothing to compare the answer against, and a guess
    would be worse than the honest "nothing is known to cover it": an unknown
    window is never reported as covered.
    """
    handle = _handle_of(window)
    if handle is None:
        return True
    top = layer.window_at_point(x, y)
    if top is None:
        # Nothing there at all: this window is what a click would reach.
        return True
    return top == handle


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
