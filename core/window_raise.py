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
* ``window_rect(window)`` - the window's own rectangle on screen, as
  (left, top, right, bottom), or None when it cannot be read. A click point
  outside that rectangle would land beside the window, so it is judged covered;
* ``window_at_point(x, y)`` - which window lies on top at that pixel, as a
  handle, or None when nothing is there;
* ``is_topmost(window)`` - the window already sits above every ordinary window,
  which may be the person's own pin;
* ``raise_topmost(window)`` / ``undo_topmost(window)`` - put the window above
  every ordinary window for a while, and put it back. This needs no front at
  all: a topmost window sits above the rest whatever holds the front, which is
  what makes the occlusion guard work where the front request is refused. The
  layer remembers the stacking it set, and ``undo_topmost`` only puts that back:
  a window the person pinned always-on-top themselves is never disturbed;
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
import time
from ctypes import wintypes
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger(__name__)

# One wording for the one real failure the raise sites share: the window is
# hidden or minimized and showing it did not work. Every caller logs exactly
# this sentence, so nobody invents a second wording for the same thing.
NOT_ON_SCREEN = "The Telegram window is not on screen and could not be shown."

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

# GetWindowLongW's extended-style index, and the bit that says "above every
# ordinary window": the answer to "did the person pin this themselves?".
_GWL_EXSTYLE = -20
_WS_EX_TOPMOST = 0x00000008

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
    it is in front", and ``uncovered`` is "nothing is claimed to cover the click
    pixels": the helper does not carry the click points, so every pixel is asked
    about on its own turn by :func:`ensure_point_uncovered`, right before its
    click. The field stays because ticket 01 froze this shape.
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


def _own_user32():
    """Return this module's own handle on the Windows function library.

    The process-wide ``ctypes.windll.user32`` is shared with every other library
    in it, and a few of the calls here need a declared argument type to read a
    wide handle or a rectangle correctly. Declaring those types on the shared
    object would rewrite the rules for everybody: the window library, for one,
    fills its own rectangle class, which a declared type would then reject with
    "expected LP_RECT instance", and the whole run stops with that error. A
    separate handle keeps our declarations to ourselves while driving exactly the
    same Windows functions.
    """
    try:
        return ctypes.WinDLL("user32")
    except Exception as error:
        logger.debug(f"Could not open a private window library handle: {error}")
        return ctypes.windll.user32


class WindowsLayer:
    """The real window layer: the window library's calls and the Windows ones."""

    def __init__(self) -> None:
        # This layer's own handle, so the argument types declared below are
        # never written onto the copy the rest of the process uses.
        self._user32 = None
        # The windows this layer put above the rest itself, by handle. The undo
        # only puts back a stacking this program set: a window the person pinned
        # always-on-top themselves was never ours, so it is left alone.
        self._lifted: set = set()

    @property
    def user32(self):
        """The Windows function library, opened once per layer."""
        if self._user32 is None:
            self._user32 = _own_user32()
        return self._user32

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
        return bool(self.user32.IsWindowVisible(handle))

    def show(self, window) -> None:
        """Show a hidden window without moving or resizing it.

        Some apps cancel the ordinary show request, so the style is set directly
        after it: that brings the window back without asking the app.
        """
        handle = _handle_of(window)
        if handle is None:
            return
        user32 = self.user32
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
        _tap_key(self.user32, VK_MENU)

    def press_ctrl(self) -> None:
        """Tap Ctrl, closing any menu bar the Alt tap opened."""
        _tap_key(self.user32, VK_CONTROL)

    def is_in_front(self, window) -> bool:
        handle = _handle_of(window)
        if handle is None:
            return False
        return self.user32.GetForegroundWindow() == handle

    def window_rect(self, window):
        """The window's own rectangle on screen, as (left, top, right, bottom).

        The answer is None when it cannot be read, and a caller treats that as
        "this pixel cannot be shown to be inside the window".
        """
        handle = _handle_of(window)
        if handle is None:
            return None
        user32 = self.user32
        rect = wintypes.RECT()
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        user32.GetWindowRect.restype = wintypes.BOOL
        if not user32.GetWindowRect(handle, ctypes.byref(rect)):
            return None
        return (rect.left, rect.top, rect.right, rect.bottom)

    def is_topmost(self, window) -> bool:
        """Answer whether the window sits above every ordinary window right now.

        Asked before the guard lifts, so a window the person pinned on top
        themselves is never claimed and never put back down by this program.
        """
        handle = _handle_of(window)
        if handle is None:
            return False
        exstyle = self.user32.GetWindowLongW(handle, _GWL_EXSTYLE)
        return bool(exstyle & _WS_EX_TOPMOST)

    def window_at_point(self, x, y) -> Optional[int]:
        """Which top-level window lies on top at that pixel, as a handle.

        The answer is None when nothing is there - the desktop itself. The
        innermost control the pixel lands on is walked up to its top-level
        window, because a button and the window around it are the same answer to
        the question "is this Telegram".
        """
        user32 = self.user32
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
        window wins the pixel whatever holds the front. A window that already
        sits there was the person's own choice, so it is not remembered as this
        program's lift and the undo below will not take it away.
        """
        handle = _handle_of(window)
        if handle is None:
            return
        already_topmost = self.is_topmost(window)
        self.user32.SetWindowPos(
            handle, HWND_TOPMOST, 0, 0, 0, 0, _SWP_KEEP_PLACE
        )
        if not already_topmost:
            self._lifted.add(handle)

    def undo_topmost(self, window) -> None:
        """Put back a stacking this layer set, and nothing else.

        A window the person pinned above the rest themselves is not in the set,
        so their own choice is never taken away by a click run that lifted
        nothing. Keeping its place means the undo is invisible either way.
        """
        handle = _handle_of(window)
        if handle is None or handle not in self._lifted:
            return
        self._lifted.discard(handle)
        self.user32.SetWindowPos(
            handle, HWND_NOTOPMOST, 0, 0, 0, 0, _SWP_KEEP_PLACE
        )

    def wait(self, seconds: float) -> None:
        time.sleep(seconds)


DEFAULT_LAYER = WindowsLayer()


def _tap_key(user32, virtual_key: int) -> None:
    """Press and release *virtual_key*, the smallest synthetic input event."""
    user32.keybd_event(virtual_key, 0, 0, 0)
    user32.keybd_event(virtual_key, 0, _KEYEVENTF_KEYUP, 0)


_settings = None


def _settings_raise_mode() -> str:
    """Read the parsed raise mode out of the settings.

    The word is parsed and warned about by ``config`` itself, once at startup, so
    this look takes that finished setting and decides nothing. The settings file
    is read once per process and kept, because a raise happens often and the file
    does not change under a run. The automator installs its own already-built
    settings through the hook below; this default is what a bare import uses.
    """
    global _settings
    if _settings is None:
        from . import config as project_config

        _settings = project_config.Config()
    return _settings.window_raise_mode


# The one seam for the setting: a test replaces this with a reader that answers
# "quiet" or "force" by hand, so no test depends on the machine's own file.
settings_reader = _settings_raise_mode


def _force_is_wanted() -> bool:
    """Answer whether the settings ask for the front.

    The mode is read here rather than at the call sites, so every place that
    raises the window follows the setting without changing. The parsed setting is
    the only source; ``quiet`` (and anything unexpected) never asks.
    """
    try:
        return settings_reader() == "force"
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
    the person is doing. An explicit True or False overrides the setting; a
    caller that only needs the window visible, such as the resizer and the tray
    return, passes False so a force run pulls Telegram to the front once, not
    once per step.

    The window is restored when minimized and shown when hidden, and the result
    reports whether it ended up on screen. ``uncovered`` claims nothing: the
    click pixels are not this helper's business, and each one is asked about by
    :func:`ensure_point_uncovered` right before its click.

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


def ensure_point_uncovered(window, x, y, *, layer: Optional[object] = None) -> bool:
    """Answer whether a click at that pixel would land on *window*.

    Two questions, both needed, and in this order: is that pixel inside the
    window's own rectangle at all, and is *window* the one on top there. A pixel
    beside the window is just as unreachable as one another window covers, and
    no lift can help it, so the answer is no straight away.

    For a pixel inside the window, a coverer is lifted out of the way - a topmost
    raise, which needs no front, so a refused focus changes nothing - and the
    pixel is asked about again. The answer is the second look, never the raise's
    own report. The layer remembers the lift, so the stacking is put back at the
    end and a pin the person set themselves is never touched.

    A check that cannot answer is a real failure for that target, never a blind
    click: the caller reports it in the plain sentence it already has.
    """
    layer = layer if layer is not None else DEFAULT_LAYER
    try:
        if not _is_inside(window, x, y, layer):
            return False
        if _is_window_at(window, x, y, layer):
            return True
        layer.raise_topmost(window)
        return _is_window_at(window, x, y, layer)
    except Exception as error:
        logger.debug(f"The click target could not be checked: {error}")
        return False


def undo_topmost(window, *, layer: Optional[object] = None) -> None:
    """Put back a stacking this program set, and only that.

    This runs at the end of every sequence, so the second window the clicks open
    is never left trapped behind a lifted Telegram. A sequence that lifted
    nothing - including one where the person pinned Telegram always-on-top
    themselves - is left exactly as it is, and the layer decides that, because
    the layer is what remembers the lifts. It touches no focus and never raises:
    putting the stacking back is housekeeping.
    """
    layer = layer if layer is not None else DEFAULT_LAYER
    try:
        layer.undo_topmost(window)
    except Exception as error:
        logger.debug(f"The window could not be put back in the stack: {error}")


def _is_inside(window, x, y, layer) -> bool:
    """Answer whether that pixel lies inside the window's own rectangle.

    A window with no handle cannot be placed by Windows at all; that is left to
    the window question below, which already answers "nothing is known to cover
    it". A rectangle that cannot be read, on the other hand, is a question
    nobody can answer, and a click there is never proven to land: the honest
    answer is no, and the caller reports it as a covered target.
    """
    if _handle_of(window) is None:
        return True
    rect = layer.window_rect(window)
    if rect is None:
        return False
    left, top, right, bottom = rect
    return left <= x < right and top <= y < bottom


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
