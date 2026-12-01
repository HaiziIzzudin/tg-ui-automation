"""Tests for putting the screen back the way it was found.

The automator enforces one Rotation and one Resolution on this screen, and it
reads the user's own arrangement once at launch, before the screen fix can
change anything. On the way out — Ctrl+C, or a rehearsal finishing — that
arrangement comes back.

Two small procedures own this:

* ``remember_screen_state`` reads the screen once and never again, so a second
  launch cannot overwrite the original reading;
* ``restore_screen_state`` does nothing when the screen already matches, and
  otherwise turns to Rotation 0, sets the launch size there, and turns to the
  launch Rotation last — the same order ADR-0003 records for the fix.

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

from test_screen_fix import FakeDisplay, FakeScreenMetrics, FakeSizeTool


@pytest.fixture(autouse=True)
def forget_the_launch_reading():
    """Start and end every test with no remembered screen state."""
    with patch.object(main, "_screen_at_launch", None):
        yield


def _run_restore(display, metrics, tool):
    """Run the restore once with the clock patched so waits are instant."""
    with patch("main.time"):
        return main.restore_screen_state(display, tool, metrics)


def _remember(display, metrics):
    """Take the one launch reading from the given fakes."""
    with patch("main.rotatescreen") as fake_module:
        fake_module.get_primary_display.return_value = display
        with patch("main.read_screen_size", metrics):
            main.remember_screen_state()
    return main._screen_at_launch


# ---------------------------------------------------------------------------
# The launch reading
# ---------------------------------------------------------------------------

class TestRememberAtLaunch:
    """One reading, taken before anything can change the screen."""

    def test_the_reading_holds_the_rotation_and_the_size(self):
        display = FakeDisplay(orientation=0)
        metrics = FakeScreenMetrics(1920, 1080)

        reading = _remember(display, metrics)

        assert reading == (0, 1920, 1080)

    def test_a_portrait_screen_is_stored_as_the_os_reports_it(self):
        # At 90 degrees Windows reports the rotated size; it is stored exactly
        # as reported, so the restore can put the same pixels back.
        display = FakeDisplay(orientation=90)
        metrics = FakeScreenMetrics(1080, 1920)

        assert _remember(display, metrics) == (90, 1080, 1920)

    def test_a_second_reading_never_overwrites_the_first(self):
        display = FakeDisplay(orientation=0)
        metrics = FakeScreenMetrics(1920, 1080)
        first = _remember(display, metrics)

        # The screen fix has turned and resized the screen since; the launch
        # arrangement must survive that.
        display._orientation = 90
        metrics.size = (1080, 1920)
        _remember(display, metrics)

        assert main._screen_at_launch == first

    def test_the_line_is_written_once(self, caplog):
        display = FakeDisplay(orientation=0)
        metrics = FakeScreenMetrics(1920, 1080)

        with caplog.at_level(logging.INFO, logger="main"):
            _remember(display, metrics)
            _remember(display, metrics)

        lines = [
            r.getMessage() for r in caplog.records
            if "Screen at launch" in r.getMessage()
        ]
        assert lines == [
            "Screen at launch: rotation 0 deg, size 1920x1080; "
            "it will be put back when this run ends."
        ]

    def test_a_screen_that_cannot_be_read_warns_and_stores_nothing(self, caplog):
        display = FakeDisplay(orientation=0, read_fails=True)
        metrics = FakeScreenMetrics(1920, 1080)

        with caplog.at_level(logging.WARNING, logger="main"):
            _remember(display, metrics)

        assert main._screen_at_launch is None
        assert any("Could not read the screen at launch" in r.getMessage()
                   for r in caplog.records)


# ---------------------------------------------------------------------------
# The way out
# ---------------------------------------------------------------------------

class TestNothingToDo:
    """No reading, or a screen that already matches: nothing is touched."""

    def test_no_launch_reading_means_no_work(self):
        display = FakeDisplay(orientation=90)
        metrics = FakeScreenMetrics(1080, 1920)
        tool = FakeSizeTool(metrics)

        _run_restore(display, metrics, tool)

        assert display.turns == []
        assert tool.calls == []

    def test_an_unchanged_screen_is_never_touched(self):
        display = FakeDisplay(orientation=0)
        metrics = FakeScreenMetrics(1920, 1080)
        tool = FakeSizeTool(metrics)
        _remember(display, metrics)

        _run_restore(display, metrics, tool)

        assert display.turns == []
        assert tool.calls == []

    def test_an_unchanged_portrait_screen_is_never_touched(self):
        display = FakeDisplay(orientation=270)
        metrics = FakeScreenMetrics(1080, 1920)
        tool = FakeSizeTool(metrics)
        _remember(display, metrics)

        _run_restore(display, metrics, tool)

        assert display.turns == []
        assert tool.calls == []


class TestTheScreenComesBack:
    """The launch arrangement comes back, at Rotation 0 in the middle."""

    def test_a_landscape_launch_arrangement_is_put_back(self):
        memory = FakeDisplay(orientation=0)
        remembered = FakeScreenMetrics(1920, 1080)
        _remember(memory, remembered)

        # The fix left the screen portrait at another size.
        display = FakeDisplay(orientation=90)
        metrics = FakeScreenMetrics(1080, 1200)
        tool = FakeSizeTool(metrics)

        _run_restore(display, metrics, tool)

        assert display.turns == [0, 0]
        assert tool.calls == [(1920, 1080)]

    def test_a_portrait_launch_arrangement_is_put_back(self):
        memory = FakeDisplay(orientation=90)
        remembered = FakeScreenMetrics(1080, 1920)
        _remember(memory, remembered)

        # The fix left the screen landscape at the configured size.
        display = FakeDisplay(orientation=0)
        metrics = FakeScreenMetrics(1920, 1080)
        tool = FakeSizeTool(metrics)

        _run_restore(display, metrics, tool)

        # Size first at Rotation 0, then the launch Rotation last: the size
        # tool refuses to work on a sideways screen (ADR-0003).
        assert display.turns == [0, 90]
        assert tool.calls == [(1920, 1080)]

    def test_the_size_is_set_at_rotation_zero_and_the_turn_comes_last(self):
        memory = FakeDisplay(orientation=180)
        remembered = FakeScreenMetrics(1920, 1080)
        _remember(memory, remembered)

        events = []
        display = FakeDisplay(orientation=0, events=events)
        metrics = FakeScreenMetrics(2560, 1440)
        tool = FakeSizeTool(metrics, events=events)

        _run_restore(display, metrics, tool)

        assert events == [
            ("turn", 0),
            ("size", 1920, 1080),
            ("turn", 180),
        ]

    def test_a_failed_size_move_still_turns_back(self):
        memory = FakeDisplay(orientation=90)
        remembered = FakeScreenMetrics(1080, 1920)
        _remember(memory, remembered)

        display = FakeDisplay(orientation=0)
        metrics = FakeScreenMetrics(1920, 1080)
        tool = FakeSizeTool(metrics, fail=True)

        _run_restore(display, metrics, tool)

        # The screen is never left sideways, even when the size refuses.
        assert display.turns == [0, 90]
        assert display.current_orientation == 90

    def test_a_screen_that_refuses_the_first_turn_keeps_its_size(self, caplog):
        memory = FakeDisplay(orientation=0)
        remembered = FakeScreenMetrics(1920, 1080)
        _remember(memory, remembered)

        # The screen sits sideways and will not come back to Rotation 0.
        display = FakeDisplay(orientation=90, refuse=(0,))
        metrics = FakeScreenMetrics(1080, 1920)
        tool = FakeSizeTool(metrics)

        with caplog.at_level(logging.WARNING, logger="main"):
            _run_restore(display, metrics, tool)

        # The size is never set on a screen that is not at Rotation 0.
        assert tool.calls == []
        assert any("Rotation 0" in r.getMessage() for r in caplog.records)

    def test_the_restore_is_one_information_line(self, caplog):
        memory = FakeDisplay(orientation=90)
        remembered = FakeScreenMetrics(1080, 1920)
        _remember(memory, remembered)
        caplog.clear()

        display = FakeDisplay(orientation=0)
        metrics = FakeScreenMetrics(1920, 1080)
        tool = FakeSizeTool(metrics)

        with caplog.at_level(logging.INFO, logger="main"):
            _run_restore(display, metrics, tool)

        assert [
            r.getMessage() for r in caplog.records if r.name == "main"
        ] == [
            "Screen restored to its launch state (rotation 90 deg, "
            "size 1080x1920)."
        ]

    def test_a_failure_never_raises(self, caplog):
        memory = FakeDisplay(orientation=90)
        remembered = FakeScreenMetrics(1080, 1920)
        _remember(memory, remembered)

        display = FakeDisplay(orientation=0)
        metrics = FakeScreenMetrics(1920, 1080, read_fails=True)
        tool = FakeSizeTool(metrics)

        with caplog.at_level(logging.WARNING, logger="main"):
            assert _run_restore(display, metrics, tool) is None

        assert any("Could not read the screen" in r.getMessage()
                   for r in caplog.records)
