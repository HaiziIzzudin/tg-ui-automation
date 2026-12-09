"""The fake window and window layer the raising tests share.

Every promise about raising Telegram is judged through the same two stand-ins: a
window that carries a title, a handle, a corner, and its own state, and a layer
that answers the Windows questions by hand. Keeping them in one module means the
helper's own tests and the click runner's tests cannot drift apart: both ask the
same fake "which window is on top at this pixel", "what is the window's
rectangle", and "what was the layer asked to do".

Nothing here touches a real window, a Windows call, the keyboard, or the mouse.
"""

# The handle the fake window carries, so the layer can answer "this window is on
# top at that pixel" without guessing.
TELEGRAM_HANDLE = 4242
STRANGER_HANDLE = 999

# A rectangle wide enough for every pixel the tests ask about, so a point is
# inside the window unless a test narrows it.
WHOLE_SCREEN = (0, 0, 3840, 2160)


class FakeWindow:
    """A window as the program sees it: a title, a handle, a corner, its state."""

    def __init__(
        self,
        title="Telegram",
        handle=TELEGRAM_HANDLE,
        topleft=(100, 200),
        minimized=False,
    ):
        self.title = title
        self._hWnd = handle
        self.topleft = topleft
        self.isMinimized = minimized
        self.activations = 0
        self.sizes = []

    def activate(self):
        """The real layer's front request lands here; the program may not call it itself."""
        self.activations += 1

    def resizeTo(self, width, height):
        """The window library's own resize call."""
        self.sizes.append((width, height))


class FakeWindowLayer:
    """The Windows seam, answered by hand.

    *minimized* and *on_screen* are the window's state, *showable* says whether
    the show request brings a hidden window back, *refuses_front* makes the
    foreground request fail the way Windows does, *front_error* is the message it
    carries while doing so, *switches* says whether that request really brings
    the window forward, and *in_front* is what the fresh foreground check
    answers.

    *coverer* is the handle of the window lying over every click pixel, while
    *coverers* names one handle per pixel when the answer differs; a pixel named
    by neither has nothing over it. *topmost_lifts* says whether the topmost
    raise really puts Telegram above the coverer, as it does on a real desktop.

    *rect* is the window's own rectangle, so a pixel outside it is judged the way
    a real click outside the window would be. *topmost* starts true for a window
    the person pinned always-on-top themselves, and *lifted* records only the
    topmost raises this layer was actually asked for - which is the stack the
    undo may touch and nobody else's.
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
        coverers=None,
        topmost_lifts=True,
        rect=WHOLE_SCREEN,
        topmost=False,
    ):
        self.minimized = minimized
        self.on_screen = on_screen
        self.showable = showable
        self.refuses_front = refuses_front
        self.front_error = front_error
        self.switches = switches
        self.in_front = in_front
        self.coverer = coverer
        self.coverers = dict(coverers or {})
        self.topmost_lifts = topmost_lifts
        self.rect = rect
        self.topmost = topmost
        self.lifted = False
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
        """Which window is on top at that pixel; nothing once Telegram is lifted."""
        if self.topmost:
            return None
        return self.coverers.get((x, y), self.coverer)

    def window_rect(self, window):
        """The window's own rectangle, as (left, top, right, bottom)."""
        return self.rect

    def is_topmost(self, window):
        """Whether the window already sits above the rest: the person's own pin."""
        return self.topmost

    def raise_topmost(self, window):
        """Put the window above the rest. It needs no front, so it always works."""
        self.actions.append("raise_topmost")
        # Only a stacking this program set is remembered: a window already on
        # top was the person's own choice.
        if not self.topmost:
            self.lifted = True
        if self.topmost_lifts:
            self.topmost = True
    def undo_topmost(self, window):
        """Put back a stacking this layer lifted; a person's own pin is left alone."""
        if not self.lifted:
            return
        self.actions.append("undo_topmost")
        self.topmost = False
        self.lifted = False

    def press_alt(self):
        self.actions.append("press_alt")

    def press_ctrl(self):
        self.actions.append("press_ctrl")

    def wait(self, seconds):
        self.waits.append(seconds)
        self.actions.append("wait")
