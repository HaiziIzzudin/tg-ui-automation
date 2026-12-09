"""Tests for the single screen-fix procedure.

``ensure_correct_screen`` owns the whole screen fix. It reads the primary
screen's current Rotation and size; when both already match the configuration
it returns at once without touching the screen. When either is off it warns
and runs three moves in a fixed order:

    1. turn the screen to Rotation 0 (always issued, even as a no-op),
    2. set the configured size through the size tool (size only),
    3. turn the screen to the configured Rotation.

Every move gets at most two attempts, each verified by a read-back. The
procedure never raises. These tests drive it with four stand-ins — the rotation
display, the size tool, the Windows screen-size reading, and the mode-list
reader — and never touch a real screen.
"""
import logging
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent))

import main
from main import ensure_correct_screen, read_screen_mode_list, set_screen_size


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class FakeDisplay:
    """Stand-in for the rotation library's primary display.

    ``turns`` records every requested turn and ``orientation_reads`` counts
    every read of the current Rotation. ``refuse`` holds the target degrees
    the screen refuses to turn to: it then stays where it is (a failed turn,
    not an exception). ``read_fails`` makes reading the current Rotation
    raise. ``events``, when given, records turns interleaved with size calls.
    """

    def __init__(self, orientation=0, refuse=(), read_fails=False, events=None):
        self._orientation = orientation
        self.refuse = set(refuse)
        self.read_fails = read_fails
        self.turns = []
        self.orientation_reads = 0
        self.events = events

    @property
    def current_orientation(self):
        self.orientation_reads += 1
        if self.read_fails:
            raise RuntimeError("display read failed")
        return self._orientation

    def rotate_to(self, degrees):
        self.turns.append(degrees)
        if self.events is not None:
            self.events.append(("turn", degrees))
        if degrees in self.refuse:
            return  # the screen stays where it is
        self._orientation = degrees


class FakeSizeTool:
    """Stand-in for the real size tool (the SetResolution.exe wrapper).

    Callable; ``calls`` records every requested ``(width, height)``. With
    ``fail=True`` every call raises. On success the screen-metrics reader is
    updated to the requested size, like a real size change would.

    The seam carries four fields — width, height, refresh rate, bit depth — and
    the tool's own answer (its printed text and exit code). Today's fix asks
    for the size only, so the recording stays at two fields; the rate, the
    depth and the answer text are recorded once the mode is chosen from the
    list.
    """

    def __init__(self, reader, fail=False, events=None):
        self.reader = reader
        self.fail = fail
        self.calls = []
        self.events = events

    def __call__(self, width, height):
        self.calls.append((width, height))
        if self.events is not None:
            self.events.append(("size", width, height))
        if self.fail:
            raise RuntimeError("size tool failed")
        self.reader.size = (width, height)


class FakeScreenMetrics:
    """Stand-in for the OS screen-size reader.

    Callable; returns the stored ``(width, height)`` and counts calls in
    ``reads``. ``read_fails`` makes every call raise.
    """

    def __init__(self, width, height, read_fails=False):
        self.size = (width, height)
        self.read_fails = read_fails
        self.reads = 0

    def __call__(self):
        self.reads += 1
        if self.read_fails:
            raise RuntimeError("screen size read failed")
        return self.size


class FakeModeList:
    """Stand-in for the size tool's mode-list reader.

    Callable; answers with one run of the tool's full printed list as text
    (``text``) and counts every read in ``reads``. ``fail=True`` makes every
    read raise. Today's procedure asks it nothing yet — the seam is here so the
    chosen mode can be read from the list without a real tool.
    """

    def __init__(self, text="", fail=False):
        self.text = text
        self.fail = fail
        self.reads = 0

    def __call__(self):
        self.reads += 1
        if self.fail:
            raise RuntimeError("mode list read failed")
        return self.text


def _run_fix(expected_size, expected_rotation, display, set_size, metrics,
             mode_list=None):
    """Run the procedure once with the clock patched so waits are instant."""
    modes = mode_list if mode_list is not None else FakeModeList()
    with patch("main.time"):
        return ensure_correct_screen(
            expected_size, expected_rotation, display, set_size, metrics, modes
        )


def _warnings(caplog):
    """The WARNING-or-worse records the procedure produced."""
    return [r for r in caplog.records if r.levelno >= logging.WARNING]


# ---------------------------------------------------------------------------
# The screen already matches the configuration
# ---------------------------------------------------------------------------

class TestScreenAlreadyCorrect:
    """When Rotation and size are both right the screen is never touched."""

    def test_everything_correct_touches_nothing(self):
        display = FakeDisplay(orientation=0)
        metrics = FakeScreenMetrics(1920, 1080)
        tool = FakeSizeTool(metrics)

        result = _run_fix((1920, 1080), 0, display, tool, metrics)

        assert result is None
        assert display.turns == []
        assert tool.calls == []

    def test_no_mismatch_logs_at_debug_only(self, caplog):
        display = FakeDisplay(orientation=270)
        metrics = FakeScreenMetrics(1080, 1920)
        tool = FakeSizeTool(metrics)

        with caplog.at_level(logging.DEBUG, logger="main"):
            _run_fix((1920, 1080), 270, display, tool, metrics)

        records = [r for r in caplog.records if r.name == "main"]
        assert records, "expected at least one debug line"
        assert all(r.levelno == logging.DEBUG for r in records)


# ---------------------------------------------------------------------------
# The fix runs all three moves, in fixed order
# ---------------------------------------------------------------------------

class TestFixRunsAllThreeMoves:
    """When either part is off, all three moves run: 0 -> size -> Rotation."""

    def test_only_rotation_wrong(self):
        # At Rotation 90 the OS reports the size swapped; (1080, 1920) already
        # matches, so only the Rotation is off — the size move still runs.
        display = FakeDisplay(orientation=0)
        metrics = FakeScreenMetrics(1080, 1920)
        tool = FakeSizeTool(metrics)

        _run_fix((1920, 1080), 90, display, tool, metrics)

        assert display.turns == [0, 90]
        assert tool.calls == [(1920, 1080)]
        assert display.current_orientation == 90

    def test_only_size_wrong(self):
        display = FakeDisplay(orientation=90)
        metrics = FakeScreenMetrics(1920, 1080)
        tool = FakeSizeTool(metrics)

        _run_fix((1920, 1080), 90, display, tool, metrics)

        assert display.turns == [0, 90]
        assert tool.calls == [(1920, 1080)]
        assert display.current_orientation == 90

    def test_both_wrong_in_fixed_order(self):
        events = []
        display = FakeDisplay(orientation=90, events=events)
        metrics = FakeScreenMetrics(1000, 700)
        tool = FakeSizeTool(metrics, events=events)

        _run_fix((1920, 1080), 180, display, tool, metrics)

        assert events == [("turn", 0), ("size", 1920, 1080), ("turn", 180)]

    def test_target_rotation_0_issues_no_op_turns(self):
        # Triggered by the size alone: both turns are no-ops but still issued.
        display = FakeDisplay(orientation=0)
        metrics = FakeScreenMetrics(1000, 700)
        tool = FakeSizeTool(metrics)

        _run_fix((1920, 1080), 0, display, tool, metrics)

        assert display.turns == [0, 0]
        assert tool.calls == [(1920, 1080)]
        assert display.current_orientation == 0

    def test_target_rotation_180_routes_through_0(self):
        # A screen starting at 180 never turns directly elsewhere: the path
        # always goes through Rotation 0.
        display = FakeDisplay(orientation=180)
        metrics = FakeScreenMetrics(1000, 700)
        tool = FakeSizeTool(metrics)

        _run_fix((1920, 1080), 180, display, tool, metrics)

        assert display.turns == [0, 180]
        assert tool.calls == [(1920, 1080)]
        assert display.current_orientation == 180


# ---------------------------------------------------------------------------
# The size move: only at Rotation 0, always as written
# ---------------------------------------------------------------------------

class TestSizeMovePosition:
    """The size is set only while at Rotation 0, from the configured pair."""

    def test_size_is_set_only_at_rotation_0_with_configured_values(self):
        display = FakeDisplay(orientation=90)
        metrics = FakeScreenMetrics(1920, 1080)
        tool = FakeSizeTool(metrics)
        orientations_at_size_call = []

        def recording_size_tool(width, height):
            orientations_at_size_call.append(display.current_orientation)
            tool(width, height)

        _run_fix((1920, 1080), 90, display, recording_size_tool, metrics)

        assert orientations_at_size_call == [0]
        assert tool.calls == [(1920, 1080)]

    def test_comparison_swaps_width_and_height_at_90_and_270(self):
        # The OS reports the size swapped at 90 and 270; when it is already
        # swapped the screen is correct and stays untouched.
        for rotation in (90, 270):
            display = FakeDisplay(orientation=rotation)
            metrics = FakeScreenMetrics(1080, 1920)
            tool = FakeSizeTool(metrics)

            _run_fix((1920, 1080), rotation, display, tool, metrics)

            assert display.turns == [], f"rotation {rotation}: screen touched"
            assert tool.calls == [], f"rotation {rotation}: screen touched"

    def test_swap_is_comparison_only(self):
        # At Rotation 90 the OS-reported (1920, 1080) counts as wrong; the fix
        # sets the configured pair as written — never swapped.
        display = FakeDisplay(orientation=90)
        metrics = FakeScreenMetrics(1920, 1080)
        tool = FakeSizeTool(metrics)

        _run_fix((1920, 1080), 90, display, tool, metrics)

        assert tool.calls == [(1920, 1080)]


# ---------------------------------------------------------------------------
# Failure rules: warn, stop or continue, never raise
# ---------------------------------------------------------------------------

class TestFailureRules:
    """Each move gets two attempts; the failure rules decide what follows."""

    def test_first_turn_failure_stops_the_fix(self, caplog):
        display = FakeDisplay(orientation=90, refuse={0})
        metrics = FakeScreenMetrics(1000, 700)
        tool = FakeSizeTool(metrics)

        _run_fix((1920, 1080), 90, display, tool, metrics)

        assert display.turns == [0, 0]             # two attempts
        assert display.orientation_reads == 3      # initial read + one per attempt
        assert metrics.reads == 1                  # no size verification at all
        assert tool.calls == []                    # never set the size sideways
        assert display.current_orientation == 90   # no final turn either
        assert _warnings(caplog)

    def test_size_failure_still_turns_to_configured_rotation(self, caplog):
        display = FakeDisplay(orientation=0)
        metrics = FakeScreenMetrics(1000, 700)
        tool = FakeSizeTool(metrics, fail=True)

        _run_fix((1920, 1080), 90, display, tool, metrics)

        assert tool.calls == [(1920, 1080), (1920, 1080)]  # two attempts
        assert metrics.reads == 3                          # initial read + one per attempt
        assert display.turns == [0, 90]                    # final turn still runs
        assert display.current_orientation == 90
        assert _warnings(caplog)

    def test_final_turn_failure_does_not_raise(self, caplog):
        display = FakeDisplay(orientation=0, refuse={90})
        metrics = FakeScreenMetrics(1000, 700)
        tool = FakeSizeTool(metrics)

        _run_fix((1920, 1080), 90, display, tool, metrics)

        assert display.turns == [0, 90, 90]        # two attempts on the final turn
        assert display.orientation_reads == 4      # initial read + one per attempt
        assert display.current_orientation == 0    # stays put; next cycle retries
        assert _warnings(caplog)


# ---------------------------------------------------------------------------
# Unreadable screen and chaotic fakes: still never raises
# ---------------------------------------------------------------------------

class TestNeverRaises:
    """Whatever the screen or the size tool does, nothing escapes."""

    def test_display_read_failure_warns_and_touches_nothing(self, caplog):
        display = FakeDisplay(orientation=0, read_fails=True)
        metrics = FakeScreenMetrics(1920, 1080)
        tool = FakeSizeTool(metrics)

        _run_fix((1920, 1080), 0, display, tool, metrics)

        assert display.turns == []
        assert tool.calls == []
        assert _warnings(caplog)

    def test_screen_size_read_failure_warns_and_touches_nothing(self, caplog):
        display = FakeDisplay(orientation=0)
        metrics = FakeScreenMetrics(1920, 1080, read_fails=True)
        tool = FakeSizeTool(metrics)

        _run_fix((1920, 1080), 0, display, tool, metrics)

        assert display.turns == []
        assert tool.calls == []
        assert _warnings(caplog)

    def test_action_and_read_back_exceptions_do_not_escape(self):
        class FlakyDisplay:
            """First read works; every later read-back raises; turns raise."""

            def __init__(self):
                self.reads = 0
                self.turns = []

            @property
            def current_orientation(self):
                self.reads += 1
                if self.reads == 1:
                    return 90
                raise RuntimeError("read-back failed")

            def rotate_to(self, degrees):
                self.turns.append(degrees)
                raise RuntimeError("turn failed")

        class FlakyMetrics:
            """First read works; every later read-back raises."""

            def __init__(self):
                self.reads = 0

            def __call__(self):
                self.reads += 1
                if self.reads == 1:
                    return (1920, 1080)
                raise RuntimeError("size read-back failed")

        display = FlakyDisplay()
        metrics = FlakyMetrics()
        tool = FakeSizeTool(FakeScreenMetrics(1920, 1080), fail=True)

        _run_fix((1920, 1080), 0, display, tool, metrics)

        assert display.turns == [0, 0]   # two attempts, then the fix stops
        assert tool.calls == []          # never set the size after a failed turn


# ---------------------------------------------------------------------------
# The mode-list seam: passed in, asked nothing until the chooser arrives
# ---------------------------------------------------------------------------

class TestModeListSeam:
    """The mode-list reader is a collaborator the fix can reach, not a new read.

    The list is what the chosen mode will be read from once the size move
    chooses one; today the fix sets the configured pair without asking, so the
    reader stays unread — and a reader that fails changes nothing either.
    """

    def test_a_correct_screen_reads_no_mode_list(self):
        display = FakeDisplay(orientation=0)
        metrics = FakeScreenMetrics(1920, 1080)
        tool = FakeSizeTool(metrics)
        modes = FakeModeList()

        _run_fix((1920, 1080), 0, display, tool, metrics, modes)

        assert modes.reads == 0

    def test_a_correcting_cycle_reads_no_mode_list(self):
        display = FakeDisplay(orientation=90)
        metrics = FakeScreenMetrics(1000, 700)
        tool = FakeSizeTool(metrics)
        modes = FakeModeList()

        _run_fix((1920, 1080), 90, display, tool, metrics, modes)

        assert tool.calls == [(1920, 1080)]
        assert modes.reads == 0

    def test_a_mode_list_that_would_fail_changes_nothing(self):
        display = FakeDisplay(orientation=90)
        metrics = FakeScreenMetrics(1000, 700)
        tool = FakeSizeTool(metrics)
        modes = FakeModeList(fail=True)

        _run_fix((1920, 1080), 90, display, tool, metrics, modes)

        assert display.turns == [0, 90]
        assert tool.calls == [(1920, 1080)]
        assert display.current_orientation == 90


# ---------------------------------------------------------------------------
# The real size tool command: size only, never an orientation flag
# ---------------------------------------------------------------------------

class TestRealSizeToolCommand:
    """Drive the real wrapper with subprocess patched; inspect its command."""

    @patch("main.subprocess")
    def test_command_never_carries_an_orientation_flag(self, mock_sub):
        set_screen_size(1920, 1080)

        mock_sub.run.assert_called_once()
        command = mock_sub.run.call_args[0][0]
        assert command[0] == "powershell"
        tokens = command[1].split()
        assert "-o" not in tokens                 # no orientation flag, ever
        assert "-w" in tokens and "1920" in tokens
        assert "-h" in tokens and "1080" in tokens
        assert "-noprompt" in tokens
        assert mock_sub.run.call_args[1]["check"] is True

    @patch("main.subprocess")
    def test_the_seam_carries_the_rate_and_the_depth(self, mock_sub):
        # The four fields are the seam's shape; today's tool call still asks
        # for the size only, because the mode list decides the rest later.
        set_screen_size(1920, 1200, 165, 32)

        command = mock_sub.run.call_args[0][0]
        tokens = command[1].split()
        assert "-w" in tokens and "1920" in tokens
        assert "-h" in tokens and "1200" in tokens
        assert "-noprompt" in tokens
        assert "-f" not in tokens                 # no rate flag yet
        assert "-b" not in tokens                 # no depth flag yet
        assert "-o" not in tokens                 # no orientation flag, ever


# ---------------------------------------------------------------------------
# The real mode-list reader: the bundled tool's list, as printed
# ---------------------------------------------------------------------------

class TestRealModeListReader:
    """The real reader asks the bundled tool for its list, without a shell."""

    @patch("main.subprocess")
    def test_it_returns_the_text_the_tool_printed(self, mock_sub):
        mock_sub.run.return_value.stdout = " 1920x1200  165hz 32bit *\n"

        text = main.read_screen_mode_list()

        assert text == " 1920x1200  165hz 32bit *\n"
        mock_sub.run.assert_called_once()
        command = mock_sub.run.call_args[0][0]
        assert "powershell" not in command
        assert command[1:] == ["LIST", "-la"]
        assert command[0].endswith("SetResolution.exe")
        assert mock_sub.run.call_args[1]["capture_output"] is True
        assert mock_sub.run.call_args[1]["text"] is True
