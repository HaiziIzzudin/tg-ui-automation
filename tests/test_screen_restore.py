"""Tests for putting the screen back the way it was found.

The automator enforces one Rotation and one Resolution on this screen, and it
reads the user's own arrangement once at launch, before the screen fix can
change anything. On the way out — Ctrl+C, or a rehearsal finishing — that
arrangement comes back.

Two small procedures own this:

* ``remember_screen_state`` reads the screen once and never again, so a second
  launch cannot overwrite the original reading;
* ``restore_screen_state`` does nothing when the screen already matches, and
  otherwise turns to Rotation 0, runs the same size move the fix uses — which
  skips the tool when the launch size is already right — and turns to the
  launch Rotation last, the same order ADR-0003 records for the fix.

These tests reuse the fakes from ``test_screen_fix.py`` and never touch a real
screen, rotation, or display setting.
"""
import logging
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import main

from test_screen_fix import (
    FakeDisplay,
    FakeModeList,
    FakeScreenMetrics,
    FakeSizeTool,
    fresh_run_state,  # noqa: F401 - the autouse fresh-run fixture
    list_text,
)


# The launch size in the mode list, with the same choice rule as the fix:
# 32-bit wins, then the highest refresh rate.
LAUNCH_LIST = list_text([
    "1920 x 1080, 60hz, 32bit",
    "1920 x 1080, 165hz, 32bit *",
    "1280 x 720, 60hz, 16bit",
])


@pytest.fixture(autouse=True)
def forget_the_launch_reading():
    """Start and end every test with no remembered screen state."""
    with patch.object(main, "_screen_at_launch", None):
        yield


def _run_restore(display, metrics, tool, modes=None):
    """Run the restore once with the clock patched so waits are instant."""
    modes = modes if modes is not None else FakeModeList(LAUNCH_LIST)
    with patch("main.time"):
        return main.restore_screen_state(display, tool, metrics, modes)


def _remember(display, metrics):
    """Take the one launch reading from the given fakes."""
    with patch("main.rotatescreen") as fake_module:
        fake_module.get_primary_display.return_value = display
        with patch("main.read_screen_size", metrics):
            main.remember_screen_state()
    return main._screen_at_launch


def _messages(caplog, level=None):
    return [
        r.getMessage() for r in caplog.records
        if r.name == "main" and (level is None or r.levelno == level)
    ]


# ---------------------------------------------------------------------------
# The launch reading
# ---------------------------------------------------------------------------

class TestRememberAtLaunch:
    """One reading, taken before anything can change the screen."""

    def test_the_reading_holds_the_rotation_and_the_size(self):
        display = FakeDisplay(orientation=0)
        metrics = FakeScreenMetrics(1920, 1080, display=display)

        reading = _remember(display, metrics)

        assert reading == (0, 1920, 1080)

    def test_the_launch_reading_never_carries_a_refresh_rate(self):
        # Rotation and size only: a missing or broken size tool must never be
        # able to break the promise to put the screen back.
        display = FakeDisplay(orientation=0)
        metrics = FakeScreenMetrics(1920, 1080, display=display)

        reading = _remember(display, metrics)

        assert len(reading) == 3

    def test_a_portrait_screen_is_stored_as_the_os_reports_it(self):
        display = FakeDisplay(orientation=90)
        metrics = FakeScreenMetrics(1920, 1080, display=display)

        assert _remember(display, metrics) == (90, 1080, 1920)

    def test_a_second_reading_never_overwrites_the_first(self):
        display = FakeDisplay(orientation=0)
        metrics = FakeScreenMetrics(1920, 1080, display=display)
        first = _remember(display, metrics)

        # The screen fix has turned and resized the screen since; the launch
        # arrangement must survive that.
        display._orientation = 90
        metrics.size = (1920, 1080)
        _remember(display, metrics)

        assert main._screen_at_launch == first

    def test_the_line_is_written_once(self, caplog):
        display = FakeDisplay(orientation=0)
        metrics = FakeScreenMetrics(1920, 1080, display=display)

        with caplog.at_level(logging.INFO, logger="main"):
            _remember(display, metrics)
            _remember(display, metrics)

        lines = [m for m in _messages(caplog) if "Screen at launch" in m]
        assert lines == [
            "Screen at launch: rotation 0 deg, size 1920x1080; "
            "it will be put back when this run ends."
        ]

    def test_a_screen_that_cannot_be_read_warns_and_stores_nothing(self, caplog):
        display = FakeDisplay(orientation=0, read_fails=True)
        metrics = FakeScreenMetrics(1920, 1080, display=display)

        with caplog.at_level(logging.WARNING, logger="main"):
            _remember(display, metrics)

        assert main._screen_at_launch is None
        assert any("Could not read the screen at launch" in m
                   for m in _messages(caplog))


# ---------------------------------------------------------------------------
# The way out: nothing to do
# ---------------------------------------------------------------------------

class TestNothingToDo:
    """No reading, or a screen that already matches: nothing is touched."""

    def test_no_launch_reading_means_no_work(self):
        display = FakeDisplay(orientation=90)
        metrics = FakeScreenMetrics(1920, 1080, display=display)
        tool = FakeSizeTool(metrics)
        modes = FakeModeList(LAUNCH_LIST)

        _run_restore(display, metrics, tool, modes)

        assert display.turns == []
        assert tool.requests == []
        assert modes.reads == 0

    def test_an_unchanged_screen_is_never_touched(self):
        display = FakeDisplay(orientation=0)
        metrics = FakeScreenMetrics(1920, 1080, display=display)
        tool = FakeSizeTool(metrics)
        _remember(display, metrics)

        _run_restore(display, metrics, tool)

        assert display.turns == []
        assert tool.requests == []

    def test_an_unchanged_portrait_screen_is_never_touched(self):
        display = FakeDisplay(orientation=270)
        metrics = FakeScreenMetrics(1920, 1080, display=display)
        tool = FakeSizeTool(metrics)
        _remember(display, metrics)

        _run_restore(display, metrics, tool)

        assert display.turns == []
        assert tool.requests == []


# ---------------------------------------------------------------------------
# The way out: the launch arrangement comes back
# ---------------------------------------------------------------------------

class TestTheScreenComesBack:
    """The launch arrangement comes back, at Rotation 0 in the middle."""

    def test_a_landscape_launch_arrangement_is_put_back(self):
        memory = FakeDisplay(orientation=0)
        remembered = FakeScreenMetrics(1920, 1080, display=memory)
        _remember(memory, remembered)

        # The fix left the screen portrait at another size.
        display = FakeDisplay(orientation=90)
        metrics = FakeScreenMetrics(1600, 1200, display=display)
        tool = FakeSizeTool(metrics)

        _run_restore(display, metrics, tool)

        assert display.turns == [0, 0]
        assert tool.requests == [(1920, 1080, 165, 32)]

    def test_a_portrait_launch_arrangement_is_put_back(self):
        memory = FakeDisplay(orientation=90)
        remembered = FakeScreenMetrics(1920, 1080, display=memory)
        _remember(memory, remembered)

        # The fix left the screen landscape at the configured size.
        display = FakeDisplay(orientation=0)
        metrics = FakeScreenMetrics(1920, 1200, display=display)
        tool = FakeSizeTool(metrics)

        _run_restore(display, metrics, tool)

        # Size first at Rotation 0, then the launch Rotation last: the size
        # tool refuses to work on a sideways screen (ADR-0003).
        assert display.turns == [0, 90]
        assert tool.requests == [(1920, 1080, 165, 32)]

    def test_the_size_is_set_at_rotation_zero_and_the_turn_comes_last(self):
        memory = FakeDisplay(orientation=180)
        remembered = FakeScreenMetrics(1920, 1080, display=memory)
        _remember(memory, remembered)

        events = []
        display = FakeDisplay(orientation=0, events=events)
        metrics = FakeScreenMetrics(2560, 1440, display=display)
        tool = FakeSizeTool(metrics, events=events)

        _run_restore(display, metrics, tool)

        assert [event[0] for event in events] == ["turn", "size", "turn"]
        assert events[0] == ("turn", 0)
        assert events[2] == ("turn", 180)
        assert (events[1][1], events[1][2]) == (1920, 1080)

    def test_a_rotation_only_restore_runs_no_tool(self):
        # Launch was portrait 1920x1080; the run left the screen landscape at
        # the same pixel count, so putting the Rotation back needs no tool.
        memory = FakeDisplay(orientation=90)
        remembered = FakeScreenMetrics(1920, 1080, display=memory)
        _remember(memory, remembered)

        display = FakeDisplay(orientation=0)
        metrics = FakeScreenMetrics(1920, 1080, display=display)
        tool = FakeSizeTool(metrics)
        modes = FakeModeList(LAUNCH_LIST)

        _run_restore(display, metrics, tool, modes)

        assert display.turns == [0, 90]
        assert tool.requests == []
        assert modes.reads == 0             # the list is not even read

    def test_a_failed_size_move_still_turns_back(self):
        memory = FakeDisplay(orientation=90)
        remembered = FakeScreenMetrics(1920, 1080, display=memory)
        _remember(memory, remembered)

        display = FakeDisplay(orientation=0)
        metrics = FakeScreenMetrics(1920, 1200, display=display)
        tool = FakeSizeTool(metrics, fail=True)

        _run_restore(display, metrics, tool)

        # The screen is never left sideways, even when the size refuses.
        assert display.turns == [0, 90]
        assert display.current_orientation == 90

    def test_a_screen_that_refuses_the_first_turn_keeps_its_size(self, caplog):
        memory = FakeDisplay(orientation=0)
        remembered = FakeScreenMetrics(1920, 1080, display=memory)
        _remember(memory, remembered)

        # The screen sits sideways and will not come back to Rotation 0.
        display = FakeDisplay(orientation=90, refuse=(0,))
        metrics = FakeScreenMetrics(1920, 1080, display=display)
        tool = FakeSizeTool(metrics)

        with caplog.at_level(logging.WARNING, logger="main"):
            _run_restore(display, metrics, tool)

        # The size is never set on a screen that is not at Rotation 0.
        assert tool.requests == []
        assert any("Rotation 0" in m for m in _messages(caplog))

    def test_the_restore_still_says_its_one_line(self, caplog):
        memory = FakeDisplay(orientation=90)
        remembered = FakeScreenMetrics(1920, 1080, display=memory)
        _remember(memory, remembered)
        caplog.clear()

        display = FakeDisplay(orientation=0)
        metrics = FakeScreenMetrics(1920, 1200, display=display)
        tool = FakeSizeTool(metrics)

        with caplog.at_level(logging.INFO, logger="main"):
            _run_restore(display, metrics, tool)

        restored = [
            m for m in _messages(caplog) if m.startswith("Screen restored")
        ]
        assert restored == [
            "Screen restored to its launch state (rotation 90 deg, "
            "size 1080x1920)."
        ]

    def test_a_failure_never_raises(self, caplog):
        memory = FakeDisplay(orientation=90)
        remembered = FakeScreenMetrics(1920, 1080, display=memory)
        _remember(memory, remembered)

        display = FakeDisplay(orientation=0)
        metrics = FakeScreenMetrics(1920, 1080, display=display, read_fails=True)
        tool = FakeSizeTool(metrics)

        with caplog.at_level(logging.WARNING, logger="main"):
            assert _run_restore(display, metrics, tool) is None

        assert any("Could not read the screen" in m for m in _messages(caplog))
