"""Cycle-level tests for the screen-fix call inside the monitor cycle.

The cycle owns *when* the screen fix runs, never *how* it runs: inside an
Allowed Period the procedure is called exactly once - after the schedule gate
and the Scale Factor refresh, before any window work - and the same cycle
carries on with the window work whatever the fix found or hit. The procedure's
own moves and failure rules are covered by ``tests/test_screen_fix.py``; the
quiet paths (Shutdown / Suspend, launch guard) by ``tests/test_schedule_gate.py``
and ``tests/test_launch_guard.py``.

These tests drive a single cycle through the real ``run_monitor_cycle`` and
mock only the boundary functions and the clock, in the same style as the
schedule gate and launch guard tests. No screen, window, or process is touched.
"""
import datetime
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent.parent))

from core.schedule import parse_schedule

from main import (
    config,
    read_screen_mode_list,
    read_screen_size,
    run_monitor_cycle,
    set_screen_size,
)


# 2024-01-01 is a Monday.
_MONDAY = datetime.datetime(2024, 1, 1)


def at(hour: int, minute: int = 0, second: int = 0) -> datetime.datetime:
    """A fixed Monday moment (local clock) inside the Allowed Period."""
    return _MONDAY + datetime.timedelta(hours=hour, minutes=minute, seconds=second)


# Allowed 09:00-17:00 every day: 12:00 is inside with ample room to launch.
_OPEN = parse_schedule('{"all": ["09:00-17:00"]}')


def _boundary_mocks(events, **overrides):
    """Return ``(mocks, patch_context)`` for every boundary a cycle can reach.

    Every work-doing stand-in appends its step name to ``events``, so tests can
    assert the order of the cycle's steps. ``overrides`` lets a test change a
    boundary or its behaviour (the screen-fix stub included).
    """

    def recording(name, result=None):
        def call(*args, **kwargs):
            events.append(name)
            return result
        return MagicMock(side_effect=call)

    mocks = dict(
        is_telegram_running=MagicMock(return_value=False),
        kill_telegram=recording("kill", True),
        ensure_correct_screen=recording("screen-fix"),
        launch_telegram=recording("launch", True),
        perform_telegram_actions=recording("actions", True),
        setup_second_window=recording("second-window", True),
        perform_click_sequence=recording("clicks", True),
        gw=MagicMock(),
        time=MagicMock(),
        telegram_program_present=MagicMock(return_value=True),
    )
    mocks.update(overrides)
    return mocks, patch.multiple("main", **mocks)


def _record_scale_refresh(events):
    """A patcher that records the Scale Factor refresh as a cycle step.

    The real refresh is called through, so the Scale Factor handling itself
    stays untouched; only its place in the step order becomes observable.
    """
    original = config.refresh_scale_factor

    def refresh():
        events.append("scale-refresh")
        return original()

    return patch.object(config, "refresh_scale_factor", side_effect=refresh)


class TestOneCallAtTheOldPlace:
    """Inside an Allowed Period the cycle calls the fix exactly once."""

    def test_fix_called_once_with_the_configured_values(self):
        events = []
        mocks, ctx = _boundary_mocks(events)
        with ctx, _record_scale_refresh(events):
            run_monitor_cycle(_OPEN, moment=at(12))

        mocks["ensure_correct_screen"].assert_called_once()
        args = mocks["ensure_correct_screen"].call_args.args
        assert args[0] == config.screen_resolution
        assert args[1] == config.screen_rotation
        assert args[3] is set_screen_size
        assert args[4] is read_screen_size
        assert args[5] is read_screen_mode_list

    def test_fix_runs_once_even_when_click_retries_run(self):
        # Telegram running, second window missing, found on the second retry:
        # the Click Sequence runs twice, but the fix still runs once, before it.
        events = []
        mocks, ctx = _boundary_mocks(
            events, is_telegram_running=MagicMock(return_value=True)
        )
        # The first answer is the Primary Window lookup that runs before the
        # Target Window check; then the Target Window is missing twice and found
        # on the second Click Retry.
        mocks["gw"].getWindowsWithTitle.side_effect = [
            ["Telegram"], [], [], ["second window"]
        ]
        with ctx, _record_scale_refresh(events):
            run_monitor_cycle(_OPEN, moment=at(12))

        mocks["ensure_correct_screen"].assert_called_once()
        assert events == [
            "scale-refresh",
            "screen-fix",
            "clicks",
            "clicks",
            "second-window",
        ]


class TestScreenFixComesFirst:
    """All screen work finishes before any window work starts."""

    def test_scale_refresh_then_fix_then_window_work(self):
        events = []
        mocks, ctx = _boundary_mocks(events)
        with ctx, _record_scale_refresh(events):
            result = run_monitor_cycle(_OPEN, moment=at(12))

        assert result is None
        assert events == [
            "scale-refresh",   # the refresh that precedes the fix
            "screen-fix",      # one call, finished once its stub returns
            "launch",          # ... then the window work starts
            "actions",
            "second-window",
        ]
        mocks["ensure_correct_screen"].assert_called_once()
        mocks["kill_telegram"].assert_not_called()


class TestWorkContinuesAfterTheFix:
    """The same cycle carries on with window work, whatever the fix found."""

    def test_normal_window_work_continues_after_the_fix(self):
        mocks, ctx = _boundary_mocks([])
        with ctx:
            result = run_monitor_cycle(_OPEN, moment=at(12))

        assert result is None
        mocks["launch_telegram"].assert_called_once()
        mocks["perform_telegram_actions"].assert_called_once()
        mocks["setup_second_window"].assert_called_once()
        mocks["kill_telegram"].assert_not_called()

    def test_window_work_continues_after_the_fix_hit_a_failure(self):
        # The procedure's contract is return-None-never-raise, also on its
        # failure paths: a fix that hit a failure and stopped quietly leaves
        # the rest of the cycle untouched, and the process keeps running.
        events = []

        def fix_that_hit_a_failure(*args, **kwargs):
            events.append("screen-fix")
            return None

        mocks, ctx = _boundary_mocks(
            events,
            ensure_correct_screen=MagicMock(side_effect=fix_that_hit_a_failure),
        )
        with ctx, _record_scale_refresh(events):
            result = run_monitor_cycle(_OPEN, moment=at(12))

        assert result is None
        assert events == [
            "scale-refresh",
            "screen-fix",
            "launch",
            "actions",
            "second-window",
        ]
        mocks["ensure_correct_screen"].assert_called_once()
        mocks["launch_telegram"].assert_called_once()
        mocks["perform_telegram_actions"].assert_called_once()
        mocks["setup_second_window"].assert_called_once()
        mocks["kill_telegram"].assert_not_called()
