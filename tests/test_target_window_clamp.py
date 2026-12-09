"""Tests for the Target Window clamp against the screen's live reading.

The Target Window is moved to its configured position and sized to its
configured size, but never larger than the screen in front of it. The screen is
whatever Windows reports at that moment, already in the shape it is really in:
Rotation included, so the clamp takes no setting into account and never turns
the numbers a second time. The clamp only ever makes the window smaller, and it
never touches the screen itself.

Every test drives the real :func:`setup_second_window` with a stand-in screen
reading and a fake Target Window. Nothing here touches a real window or the
real display.
"""
import logging
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent.parent))

import main
from main import config, setup_second_window

TITLE = "Target Window"


class FakeTargetWindow:
    """The Target Window as the program sees it: a title, a state, its moves."""

    def __init__(self, minimized=False):
        self.title = TITLE
        self.isMinimized = minimized
        self.restored = 0
        self.maximized = 0
        self.moves = []
        self.sizes = []

    def restore(self):
        self.restored += 1
        self.isMinimized = False

    def maximize(self):
        self.maximized += 1

    def moveTo(self, x, y):
        self.moves.append((x, y))

    def resizeTo(self, width, height):
        self.sizes.append((width, height))


def run_setup(
    monkeypatch,
    *,
    requested=(1280, 1032),
    screen=(1920, 1080),
    position=(0, 0),
    scale=1.0,
    rotation=0,
    minimized=False,
):
    """Run the real setup against stand-ins; return the fake Target Window."""
    window = FakeTargetWindow(minimized=minimized)
    layer = MagicMock()
    layer.getWindowsWithTitle.return_value = [window]

    monkeypatch.setattr(main, "gw", layer)
    monkeypatch.setattr(main, "read_screen_size", lambda: screen)
    monkeypatch.setattr(config, "refresh_scale_factor", lambda: scale)
    monkeypatch.setattr(config, "second_window_size", requested)
    monkeypatch.setattr(config, "second_window_pos", position)
    monkeypatch.setattr(config, "screen_rotation", rotation)

    with patch("main.time"):
        assert setup_second_window() is True

    return window


class TestTheRotationIsNotTurnedTwice:
    """The numbers Windows reports are used as they are, at any Rotation."""

    def test_a_sideways_screen_is_not_swapped_a_second_time(self, monkeypatch, caplog):
        # The screen really is 1920x1080 as reported; the configured Rotation is
        # 270, and the old clamp turned those numbers again, sizing the window
        # wider than the real screen.
        caplog.set_level(logging.WARNING)
        window = run_setup(
            monkeypatch,
            requested=(1900, 1000),
            screen=(1920, 1080),
            rotation=270,
        )

        assert window.sizes == [(1900, 1000)]
        assert not [
            record for record in caplog.records if record.levelno >= logging.WARNING
        ]


def clamp_warnings(caplog):
    """The clamp's own warning lines, whatever else the step logs."""
    return [
        record.message
        for record in caplog.records
        if record.levelno == logging.WARNING
    ]


class TestTheSizeFitsOrIsCutDown:
    """Smaller asks pass through; each oversized side is cut to the screen's."""

    def test_a_size_within_the_screen_is_unchanged(self, monkeypatch, caplog):
        caplog.set_level(logging.WARNING)
        window = run_setup(
            monkeypatch,
            requested=(1200, 700),
            screen=(1920, 1080),
        )

        assert window.sizes == [(1200, 700)]
        assert clamp_warnings(caplog) == []

    def test_an_oversized_width_is_cut_to_the_screen(self, monkeypatch, caplog):
        caplog.set_level(logging.WARNING)
        window = run_setup(
            monkeypatch,
            requested=(2000, 700),
            screen=(1920, 1080),
        )

        assert window.sizes == [(1920, 700)]

    def test_an_oversized_height_is_cut_to_the_screen(self, monkeypatch, caplog):
        caplog.set_level(logging.WARNING)
        window = run_setup(
            monkeypatch,
            requested=(1200, 1200),
            screen=(1920, 1080),
        )

        assert window.sizes == [(1200, 1080)]

    def test_both_sides_oversized_are_both_cut(self, monkeypatch, caplog):
        caplog.set_level(logging.WARNING)
        window = run_setup(
            monkeypatch,
            requested=(2000, 1200),
            screen=(1920, 1080),
        )

        assert window.sizes == [(1920, 1080)]

    def test_one_warning_names_the_requested_and_the_screen_pair(
        self, monkeypatch, caplog
    ):
        caplog.set_level(logging.WARNING)
        run_setup(
            monkeypatch,
            requested=(2000, 1200),
            screen=(1920, 1080),
        )

        warnings = clamp_warnings(caplog)
        assert len(warnings) == 1
        assert "2000x1200" in warnings[0]
        assert "1920x1080" in warnings[0]

    def test_the_scale_factor_is_still_applied_before_the_clamp(
        self, monkeypatch, caplog
    ):
        # 1400x900 at 150% asks for 2100x1350 real pixels; the screen decides.
        caplog.set_level(logging.WARNING)
        window = run_setup(
            monkeypatch,
            requested=(1400, 900),
            screen=(1920, 1080),
            scale=1.5,
        )

        assert window.sizes == [(1920, 1080)]
        warnings = clamp_warnings(caplog)
        assert len(warnings) == 1
        assert "2100x1350" in warnings[0]
        assert "1920x1080" in warnings[0]

    def test_the_position_still_follows_the_size(self, monkeypatch, caplog):
        caplog.set_level(logging.WARNING)
        window = run_setup(
            monkeypatch,
            requested=(2000, 1200),
            screen=(1920, 1080),
            position=(150, 200),
        )

        assert window.moves == [(150, 200)]
        assert window.sizes == [(1920, 1080)]


class TestTheClampOnlyShrinks:
    """It never grows a window and never touches the screen."""

    def test_a_small_size_is_never_grown_to_the_screen(self, monkeypatch, caplog):
        caplog.set_level(logging.WARNING)
        window = run_setup(
            monkeypatch,
            requested=(100, 100),
            screen=(1920, 1080),
        )

        assert window.sizes == [(100, 100)]
        assert clamp_warnings(caplog) == []

    def test_the_screen_is_read_once_and_never_set(self, monkeypatch):
        readings = []

        def stand_in_reading():
            readings.append(True)
            return (1920, 1080)

        window = FakeTargetWindow()
        layer = MagicMock()
        layer.getWindowsWithTitle.return_value = [window]
        set_screen_size = MagicMock()

        monkeypatch.setattr(main, "gw", layer)
        monkeypatch.setattr(main, "read_screen_size", stand_in_reading)
        monkeypatch.setattr(main, "set_screen_size", set_screen_size)
        monkeypatch.setattr(config, "refresh_scale_factor", lambda: 1.0)
        monkeypatch.setattr(config, "second_window_size", (2000, 1200))
        monkeypatch.setattr(config, "second_window_pos", (0, 0))

        with patch("main.time"):
            assert setup_second_window() is True

        assert len(readings) == 1
        set_screen_size.assert_not_called()
        assert window.sizes == [(1920, 1080)]

    def test_every_rotation_gives_the_same_answer(self, monkeypatch):
        # The same stand-in reading and the same request, whatever Rotation the
        # settings carry: only the reading decides.
        sizes = {}
        for rotation in (0, 90, 180, 270):
            window = run_setup(
                monkeypatch,
                requested=(2000, 1200),
                screen=(1920, 1080),
                rotation=rotation,
            )
            sizes[rotation] = window.sizes

        assert sizes == {
            0: [(1920, 1080)],
            90: [(1920, 1080)],
            180: [(1920, 1080)],
            270: [(1920, 1080)],
        }

    def test_the_screen_fix_switch_changes_nothing(self, monkeypatch):
        # The switch belongs to a later ticket; the clamp must not depend on it
        # in either state, so neither state is even named here.
        sizes = {}
        for switch_on in (True, False):
            monkeypatch.setattr(config, "screen_fix_enabled", switch_on, raising=False)
            window = run_setup(
                monkeypatch,
                requested=(2000, 1200),
                screen=(1920, 1080),
            )
            sizes[switch_on] = window.sizes

        assert sizes == {
            True: [(1920, 1080)],
            False: [(1920, 1080)],
        }
