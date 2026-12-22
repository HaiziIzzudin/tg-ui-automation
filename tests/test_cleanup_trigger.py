"""Tests for the automatic end-of-day trigger and its child cleanup.

Two layers are covered.

The pure trigger answers one question from a moment, a Schedule, a Recording
Mode, and a configured clock time: which Recording Day, if any, is finished
right now. No clock, disk, or process is touched there.

The automator's hand-off is the machine boundary around that answer: it starts
the cleanup as a child only when the day's Day Folder exists, and it stops that
child on the way out. Every test here supplies a fake launcher and a fake
clock, so no cleanup is ever really started.
"""
import datetime
import logging
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import main
from core.cleanup_trigger import CleanupTrigger, last_end_of
from core.schedule import parse_schedule

# 2024-01-01 is a Monday.
_MONDAY = datetime.datetime(2024, 1, 1)
_TUESDAY = _MONDAY + datetime.timedelta(days=1)

DEFAULT_CLEANUP_TIME = datetime.time(4, 0)


def day(hour: int, minute: int = 0, second: int = 0) -> datetime.datetime:
    """A fixed moment on Monday at the given local clock time."""
    return _MONDAY + datetime.timedelta(hours=hour, minutes=minute, seconds=second)


def tuesday(hour: int, minute: int = 0, second: int = 0) -> datetime.datetime:
    """A fixed moment on Tuesday at the given local clock time."""
    return _TUESDAY + datetime.timedelta(hours=hour, minutes=minute, seconds=second)


# ---------------------------------------------------------------------------
# The pure trigger: Follow-schedule
# ---------------------------------------------------------------------------

class TestFollowSchedule:
    """The day is named when the clock leaves the day's last Time Range."""

    def test_leaving_the_only_period_names_its_day(self):
        schedule = parse_schedule('{"mon": ["09:00-17:00"]}')
        trigger = CleanupTrigger()

        assert trigger.consider(day(16, 59), schedule, "follow-schedule",
                                DEFAULT_CLEANUP_TIME) is None
        assert trigger.consider(day(17, 0), schedule, "follow-schedule",
                                DEFAULT_CLEANUP_TIME) == _MONDAY.date()

    def test_a_range_crossing_midnight_is_named_for_the_day_it_began(self):
        # The last instant inside is 05:59 Tuesday, inside Monday's range. That
        # instant's day is Monday, not the day the clock has just entered.
        schedule = parse_schedule('{"mon": ["22:00-06:00"]}')
        trigger = CleanupTrigger()

        assert trigger.consider(_TUESDAY + datetime.timedelta(hours=5, minutes=59),
                                schedule, "follow-schedule", DEFAULT_CLEANUP_TIME) is None
        assert trigger.consider(_TUESDAY + datetime.timedelta(hours=6, minutes=0),
                                schedule, "follow-schedule",
                                DEFAULT_CLEANUP_TIME) == _MONDAY.date()

    def test_a_gap_between_ranges_is_not_the_end_of_the_day(self):
        # A lunch break leaves the allowed period but a later range is still to
        # come, so nothing is handed over at 12:30. The real end at 18:00 is.
        schedule = parse_schedule('{"sat": ["10:00-12:30", "13:30-18:00"]}')
        saturday = _MONDAY + datetime.timedelta(days=5)
        trigger = CleanupTrigger()

        assert trigger.consider(
            saturday + datetime.timedelta(hours=12, minutes=30),
            schedule, "follow-schedule", DEFAULT_CLEANUP_TIME,
        ) is None
        assert trigger.consider(
            saturday + datetime.timedelta(hours=13, minutes=0),
            schedule, "follow-schedule", DEFAULT_CLEANUP_TIME,
        ) is None
        assert trigger.consider(
            saturday + datetime.timedelta(hours=17, minutes=59),
            schedule, "follow-schedule", DEFAULT_CLEANUP_TIME,
        ) is None
        assert trigger.consider(
            saturday + datetime.timedelta(hours=18, minutes=0),
            schedule, "follow-schedule", DEFAULT_CLEANUP_TIME,
        ) == saturday.date()

    def test_starting_outside_every_period_hands_nothing_over(self):
        # No earlier instant inside the period was ever seen, so there is no
        # "end of the period" to act on.
        schedule = parse_schedule('{"mon": ["09:00-17:00"]}')
        trigger = CleanupTrigger()

        assert trigger.consider(day(20, 0), schedule, "follow-schedule",
                                DEFAULT_CLEANUP_TIME) is None

    def test_the_same_day_is_handed_over_only_once(self):
        schedule = parse_schedule('{"mon": ["09:00-17:00"]}')
        trigger = CleanupTrigger()

        assert trigger.consider(day(16, 59), schedule, "follow-schedule",
                                DEFAULT_CLEANUP_TIME) is None
        assert trigger.consider(day(17, 0), schedule, "follow-schedule",
                                DEFAULT_CLEANUP_TIME) == _MONDAY.date()
        # Later cycles outside the period name no day at all, because nothing
        # was seen inside since.
        assert trigger.consider(day(17, 1), schedule, "follow-schedule",
                                DEFAULT_CLEANUP_TIME) is None
        assert trigger.consider(day(18, 0), schedule, "follow-schedule",
                                DEFAULT_CLEANUP_TIME) is None

    def test_the_latest_end_of_a_day_anchors_every_range_to_that_day(self):
        # A crossing range that began Monday ends Tuesday, and that is later
        # than any same-day range would be.
        schedule = parse_schedule(
            '{"mon": ["09:00-17:00", "22:00-06:00"]}'
        )

        assert last_end_of(schedule, _MONDAY.date()) == _TUESDAY + datetime.timedelta(
            hours=6
        )

    def test_a_day_with_no_range_has_no_end(self):
        schedule = parse_schedule('{"mon": ["09:00-17:00"]}')

        assert last_end_of(schedule, _TUESDAY.date()) is None


# ---------------------------------------------------------------------------
# The pure trigger: Long-living and no Schedule
# ---------------------------------------------------------------------------

class TestTheCleanupClock:
    """The clock reaching the setting hands over the day that just ended."""

    def test_crossing_the_cleanup_time_hands_over_the_day_that_ended(self):
        trigger = CleanupTrigger()

        assert trigger.consider(tuesday(3, 59), None, "long-living",
                                DEFAULT_CLEANUP_TIME) is None
        assert trigger.consider(tuesday(4, 0), None, "long-living",
                                DEFAULT_CLEANUP_TIME) == _MONDAY.date()

    def test_no_schedule_uses_the_same_clock_under_follow_schedule(self):
        trigger = CleanupTrigger()

        assert trigger.consider(tuesday(3, 59), None, "follow-schedule",
                                DEFAULT_CLEANUP_TIME) is None
        assert trigger.consider(tuesday(4, 0), None, "follow-schedule",
                                DEFAULT_CLEANUP_TIME) == _MONDAY.date()

    def test_a_start_after_the_time_does_not_fire_immediately(self):
        # The loop's first cycle at 09:00 has no earlier reading, so the 04:00
        # crossing has already gone by and nothing fires. Later cycles the same
        # morning still fire nothing.
        trigger = CleanupTrigger()

        assert trigger.consider(tuesday(9, 0), None, "long-living",
                                DEFAULT_CLEANUP_TIME) is None
        assert trigger.consider(tuesday(9, 3), None, "long-living",
                                DEFAULT_CLEANUP_TIME) is None
        assert trigger.consider(tuesday(12, 0), None, "long-living",
                                DEFAULT_CLEANUP_TIME) is None

    def test_the_same_day_fires_only_once(self):
        trigger = CleanupTrigger()
        assert trigger.consider(tuesday(3, 59), None, "long-living",
                                DEFAULT_CLEANUP_TIME) is None
        assert trigger.consider(tuesday(4, 0), None, "long-living",
                                DEFAULT_CLEANUP_TIME) == _MONDAY.date()

        # Every later cycle the same morning says nothing.
        for minutes in (1, 5, 30):
            assert trigger.consider(tuesday(4, minutes), None, "long-living",
                                    DEFAULT_CLEANUP_TIME) is None

    def test_the_next_morning_fires_for_the_new_day(self):
        trigger = CleanupTrigger()
        assert trigger.consider(tuesday(3, 59), None, "long-living",
                                DEFAULT_CLEANUP_TIME) is None
        assert trigger.consider(tuesday(4, 0), None, "long-living",
                                DEFAULT_CLEANUP_TIME) == _MONDAY.date()

        wednesday_dawn = _TUESDAY + datetime.timedelta(days=1, hours=4)
        assert trigger.consider(wednesday_dawn - datetime.timedelta(minutes=1), None,
                                "long-living", DEFAULT_CLEANUP_TIME) is None
        assert trigger.consider(wednesday_dawn, None, "long-living",
                                DEFAULT_CLEANUP_TIME) == _TUESDAY.date()

    def test_a_wake_after_the_time_still_fires(self):
        # The machine slept through 04:00. The first cycle afterwards sees the
        # crossing between the last reading and now, so the day is not lost.
        trigger = CleanupTrigger()
        assert trigger.consider(tuesday(1, 0), None, "long-living",
                                DEFAULT_CLEANUP_TIME) is None

        assert trigger.consider(tuesday(6, 0), None, "long-living",
                                DEFAULT_CLEANUP_TIME) == _MONDAY.date()


# ---------------------------------------------------------------------------
# The pure trigger: recording off, and the memory of one day
# ---------------------------------------------------------------------------

class TestRecordingOff:

    def test_mode_off_hands_nothing_over(self):
        trigger = CleanupTrigger()

        for hour in (3, 4, 5, 12):
            assert trigger.consider(day(hour), None, "off",
                                    DEFAULT_CLEANUP_TIME) is None

    def test_mode_off_does_not_keep_the_clock_waiting(self):
        # A run that starts off and is switched to Long-living later must not
        # fire for a crossing that happened while it was off.
        trigger = CleanupTrigger()
        assert trigger.consider(day(3, 59), None, "off", DEFAULT_CLEANUP_TIME) is None
        assert trigger.consider(day(4, 0), None, "off", DEFAULT_CLEANUP_TIME) is None

        # The mode is now on, measured from the previous cycle.
        assert trigger.consider(day(4, 3), None, "long-living",
                                DEFAULT_CLEANUP_TIME) is None


# ---------------------------------------------------------------------------
# The automator's hand-off: start the child, or nothing
# ---------------------------------------------------------------------------

class FakeClock:
    """A clock the test moves by hand."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class FakeCleanupChild:
    """A launched cleanup: alive until the test ends it.

    There is deliberately no ``wait`` method: the automator must never wait on
    the cleanup, so a wait would fail loudly here rather than pass unnoticed.
    """

    def __init__(self, dies_on_terminate=True):
        self.alive = True
        self.dies_on_terminate = dies_on_terminate
        self.terminated = 0
        self.killed = 0

    def poll(self):
        return None if self.alive else 0

    def terminate(self):
        self.terminated += 1
        if self.dies_on_terminate:
            self.alive = False

    def kill(self):
        self.killed += 1
        self.alive = False


def make_child(*, spawn=None, ask=None):
    """Return ``(child, clock, spawn, ask)`` with hand-driven seams."""
    clock = FakeClock()
    spawn = spawn or MagicMock(return_value=FakeCleanupChild())
    ask = ask or MagicMock(return_value=True)
    child = main.CleanupChild(
        program_path=r"C:\App\daily_cleanup.py",
        interpreter=r"C:\Python\python.exe",
        spawn=spawn,
        ask=ask,
        clock=clock.monotonic,
        sleep=clock.sleep,
    )
    return child, clock, spawn, ask


class TestCleanupChild:

    def test_the_launch_is_the_interpreter_the_program_and_the_day(self):
        with patch("main.subprocess.Popen") as popen:
            main.launch_cleanup_process(
                r"D:\Recordings\Clips-20260105",
                program_path=r"C:\App\daily_cleanup.py",
                interpreter=r"C:\Python\python.exe",
            )

        command = popen.call_args.args[0]
        assert command == [
            r"C:\Python\python.exe",
            r"C:\App\daily_cleanup.py",
            r"D:\Recordings\Clips-20260105",
        ]

    def test_the_launch_has_its_own_group_and_no_output(self):
        with patch("main.subprocess.Popen") as popen:
            main.launch_cleanup_process(
                r"D:\Recordings\Clips-20260105",
                program_path=r"C:\App\daily_cleanup.py",
                interpreter=r"C:\Python\python.exe",
                has_console=True,
            )

        flags = popen.call_args.kwargs["creationflags"]
        assert flags & main.subprocess.CREATE_NEW_PROCESS_GROUP
        assert not flags & main.subprocess.CREATE_NO_WINDOW
        assert popen.call_args.kwargs["stdout"] is main.subprocess.DEVNULL
        assert popen.call_args.kwargs["stderr"] is main.subprocess.DEVNULL

    def test_a_consoleless_launch_gets_no_window(self):
        with patch("main.subprocess.Popen") as popen:
            main.launch_cleanup_process(
                r"D:\Recordings\Clips-20260105",
                program_path=r"C:\App\daily_cleanup.py",
                interpreter=r"C:\Python\python.exe",
                has_console=False,
            )

        flags = popen.call_args.kwargs["creationflags"]
        assert flags & main.subprocess.CREATE_NEW_PROCESS_GROUP
        assert flags & main.subprocess.CREATE_NO_WINDOW

    def test_the_automator_never_waits_on_it(self):
        # Start returns as soon as the process exists; nothing calls wait().
        child, clock, spawn, ask = make_child()
        launched = FakeCleanupChild()
        spawn.return_value = launched

        assert child.start(r"D:\Recordings\Clips-20260105") is True
        assert child.is_running() is True
        spawn.assert_called_once()

    def test_a_failed_launch_is_one_log_line(self, caplog):
        child, clock, spawn, ask = make_child(
            spawn=MagicMock(side_effect=OSError("no python"))
        )

        with caplog.at_level(logging.ERROR):
            assert child.start(r"D:\Recordings\Clips-20260105") is False

        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert len(errors) == 1
        assert "hand" in errors[0].getMessage()

    def test_a_second_day_while_one_still_runs_is_left_for_a_hand_run(self):
        child, clock, spawn, ask = make_child()
        spawn.return_value = FakeCleanupChild()

        assert child.start(r"D:\Recordings\Clips-20260105") is True
        assert child.start(r"D:\Recordings\Clips-20260106") is False

        assert spawn.call_count == 1

    def test_stopping_asks_then_forgets_it(self):
        child, clock, spawn, ask = make_child()
        spawn.return_value = FakeCleanupChild()

        child.start(r"D:\Recordings\Clips-20260105")
        child.stop()

        ask.assert_called_once()
        assert child.is_running() is False

    def test_a_cleanup_that_ignores_the_ask_is_terminated(self):
        child, clock, spawn, ask = make_child(ask=MagicMock(return_value=False))
        launched = FakeCleanupChild()
        spawn.return_value = launched

        child.start(r"D:\Recordings\Clips-20260105")
        child.stop()

        assert launched.terminated == 1

    def test_stopping_nothing_does_nothing(self):
        child, clock, spawn, ask = make_child()
        child.stop()  # must not raise
        ask.assert_not_called()


# ---------------------------------------------------------------------------
# The automator's hand-off inside the monitor cycle
# ---------------------------------------------------------------------------

def _make_config(
    recording_mode="long-living",
    cleanup_time=DEFAULT_CLEANUP_TIME,
    folder_prefix="",
    recordings_dir=r"D:\Recordings",
):
    """A Config-like MagicMock holding the hand-off's own values."""
    cfg = MagicMock()
    cfg.recording_mode = recording_mode
    cfg.cleanup_time = cleanup_time
    cfg.folder_prefix = folder_prefix
    cfg.recordings_dir = recordings_dir
    cfg.record_list_enabled = False
    cfg.broadcast_enabled = False
    cfg.record_stream_url = ""
    cfg.record_clip_seconds = 7200
    cfg.record_reconnect_seconds = 5.0
    cfg.record_ffmpeg_path = "ffmpeg"
    cfg.record_disk_warn_gb = 10.0
    cfg.record_disk_stop_gb = 2.0
    cfg.telegram_path = r"D:\Apps\Telegram.exe"
    cfg.second_window_title = "TargetWindow"
    cfg.second_window_retry_limit = 1
    cfg.click_retry_interval = 0.0
    cfg.kill_cooldown_seconds = 0
    cfg.scale_factor = 1.0
    cfg.refresh_scale_factor = MagicMock(return_value=1.0)
    cfg.screen_resolution = (1920, 1080)
    cfg.screen_rotation = 0
    return cfg


@pytest.fixture(autouse=True)
def clean_state():
    """Forget the one trigger and the one child between tests."""
    main._cleanup_trigger = None
    main._cleanup_child = None
    yield
    main._cleanup_trigger = None
    main._cleanup_child = None


def _cycle_mocks(*, config=None, **overrides):
    values = dict(
        config=config or _make_config(),
        is_telegram_running=MagicMock(return_value=True),
        kill_telegram=MagicMock(),
        launch_telegram=MagicMock(return_value=True),
        perform_telegram_actions=MagicMock(return_value=True),
        setup_second_window=MagicMock(return_value=True),
        perform_click_sequence=MagicMock(),
        gw=MagicMock(),
        ensure_correct_screen=MagicMock(),
        update_broadcast=MagicMock(),
        update_recording=MagicMock(),
        keep_list_recorder_alive=MagicMock(),
        telegram_program_present=MagicMock(return_value=True),
        check_telegram_program=MagicMock(return_value=True),
        remember_screen_state=MagicMock(),
        restore_screen_state=MagicMock(),
        _last_scale_factor=1.0,
    )
    values.update(overrides)
    return values, patch.multiple("main", **values)


def _messages(caplog):
    return [record.getMessage() for record in caplog.records if record.name == "main"]


class TestHandOff:

    def test_a_crossing_range_hands_over_the_day_the_range_began(self, tmp_path):
        # The period ends at 06:00 Tuesday but the range began Monday, so
        # Monday's Day Folder is the one cleaned.
        schedule = parse_schedule('{"mon": ["22:00-06:00"]}')
        config = _make_config(recording_mode="follow-schedule",
                              recordings_dir=str(tmp_path))
        (tmp_path / "20240101").mkdir()
        (tmp_path / "20240102").mkdir()
        launch = MagicMock(return_value=FakeCleanupChild())

        with patch.object(main, "config", config), \
             patch("main.launch_cleanup_process", launch):
            main.hand_off_finished_day(
                _TUESDAY + datetime.timedelta(hours=5, minutes=59), schedule
            )
            main.hand_off_finished_day(
                _TUESDAY + datetime.timedelta(hours=6), schedule
            )

        launch.assert_called_once()
        assert launch.call_args.args[0] == str(tmp_path / "20240101")

    def test_a_follow_schedule_period_end_hands_over_the_periods_day(self, tmp_path):
        # The gate would end the cycle for a period; the hand-off sits just
        # above it, so the day the last Time Range belonged to is named first.
        schedule = parse_schedule('{"mon": ["09:00-17:00"]}')
        config = _make_config(recording_mode="follow-schedule",
                              recordings_dir=str(tmp_path))
        (tmp_path / "20240101").mkdir()
        launch = MagicMock(return_value=FakeCleanupChild())

        with patch.object(main, "config", config), \
             patch("main.launch_cleanup_process", launch):
            main.hand_off_finished_day(day(16, 59), schedule)
            main.hand_off_finished_day(day(17, 0), schedule)

        launch.assert_called_once()
        assert launch.call_args.args[0] == str(tmp_path / "20240101")

    def test_a_missing_day_folder_starts_nothing(self, tmp_path, caplog):
        config = _make_config(recordings_dir=str(tmp_path))
        launch = MagicMock()
        with patch.object(main, "config", config), \
             patch("main.launch_cleanup_process", launch):
            main.hand_off_finished_day(tuesday(3, 59), None)
            main.hand_off_finished_day(tuesday(4, 0), None)

        launch.assert_not_called()
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    def test_an_existing_day_folder_starts_the_child_for_that_day(self, tmp_path):
        config = _make_config(recordings_dir=str(tmp_path))
        (tmp_path / "20240101").mkdir()
        launch = MagicMock(return_value=FakeCleanupChild())

        with patch.object(main, "config", config), \
             patch("main.launch_cleanup_process", launch):
            main.hand_off_finished_day(tuesday(3, 59), None)
            main.hand_off_finished_day(tuesday(4, 0), None)

        launch.assert_called_once()
        assert launch.call_args.args[0] == str(tmp_path / "20240101")

    def test_the_prefixed_day_folder_is_the_one_handed_over(self, tmp_path):
        config = _make_config(recordings_dir=str(tmp_path), folder_prefix="Clips")
        (tmp_path / "Clips-20240101").mkdir()
        launch = MagicMock(return_value=FakeCleanupChild())

        with patch.object(main, "config", config), \
             patch("main.launch_cleanup_process", launch):
            main.hand_off_finished_day(tuesday(3, 59), None)
            main.hand_off_finished_day(tuesday(4, 0), None)

        assert launch.call_args.args[0] == str(tmp_path / "Clips-20240101")

    def test_a_second_cycle_the_same_day_starts_nothing_more(self, tmp_path):
        config = _make_config(recordings_dir=str(tmp_path))
        (tmp_path / "20240101").mkdir()
        launch = MagicMock(return_value=FakeCleanupChild())

        with patch.object(main, "config", config), \
             patch("main.launch_cleanup_process", launch):
            main.hand_off_finished_day(tuesday(3, 59), None)
            main.hand_off_finished_day(tuesday(4, 0), None)
            for minute in (1, 10, 40):
                main.hand_off_finished_day(tuesday(4, minute), None)

        launch.assert_called_once()

    def test_a_rehearsal_hands_nothing_over(self, tmp_path):
        config = _make_config(recordings_dir=str(tmp_path))
        (tmp_path / "20240101").mkdir()
        launch = MagicMock(return_value=FakeCleanupChild())

        with patch.object(main, "config", config), \
             patch("main.launch_cleanup_process", launch):
            main.hand_off_finished_day(tuesday(3, 59), None, dry_run=True)
            main.hand_off_finished_day(tuesday(4, 0), None, dry_run=True)

        launch.assert_not_called()
        # The trigger was not fed either, so a real run afterwards still fires.
        assert main._cleanup_trigger is None

    def test_a_fault_never_reaches_the_monitor_loop(self, tmp_path, caplog):
        config = _make_config(recordings_dir=str(tmp_path))
        (tmp_path / "20240101").mkdir()

        with patch.object(main, "config", config), \
             patch("main.launch_cleanup_process",
                   MagicMock(side_effect=OSError("no python"))), \
             caplog.at_level(logging.ERROR):
            main.hand_off_finished_day(tuesday(3, 59), None)
            main.hand_off_finished_day(tuesday(4, 0), None)  # must not raise

        assert any("Daily Cleanup" in m for m in _messages(caplog))


class TestPlacement:

    def test_the_recording_update_moves_the_day_before_it_supervises(self):
        # Part A: the cycle hook that moves a Long-living run into a new day
        # must run each cycle, and before the reconnect step, so the reconnect
        # uses the day the hook just latched.
        order = []
        recorder = MagicMock()
        recorder.begin_new_day_if_needed = MagicMock(
            side_effect=lambda moment: order.append("new-day")
        )
        recorder.supervise = MagicMock(side_effect=lambda moment: order.append("supervise"))
        config = _make_config(recording_mode="long-living")
        config.broadcast_enabled = True

        with patch.object(main, "config", config), \
             patch.multiple(
                 main,
                 _recorder=recorder,
                 _recording_disk_latched=False,
                 _recording_disk_level="ok",
                 _build_recorder_settings=MagicMock(),
                 _free_space_bytes=MagicMock(return_value=40 * 1024 ** 3),
                 resolve_recordings_dir=MagicMock(return_value=r"D:\Recordings"),
             ):
            main.update_recording(day(12), None)

        assert order == ["new-day", "supervise"]

    def test_ignoring_disk_constraints_skips_the_free_space_guard(self):
        recorder = MagicMock()
        config = _make_config(recording_mode="long-living")
        config.broadcast_enabled = True
        config.ignore_disk_constraints = True
        free_space = MagicMock(side_effect=AssertionError("disk guard ran"))

        with patch.object(main, "config", config), \
             patch.multiple(
                 main,
                 _recorder=recorder,
                 _recording_disk_latched=True,
                 _recording_disk_level="stop",
                 _build_recorder_settings=MagicMock(),
                 _free_space_bytes=free_space,
                 resolve_recordings_dir=MagicMock(return_value=r"D:\Recordings"),
             ):
            main.update_recording(day(12), None)

        free_space.assert_not_called()
        recorder.stop_for_disk.assert_not_called()
        assert recorder.supervise.called

    def test_the_hand_off_runs_every_cycle_beside_the_recording(self):
        order = []
        mocks, ctx = _cycle_mocks(
            update_recording=MagicMock(side_effect=lambda *a: order.append("recording")),
            hand_off_finished_day=MagicMock(
                side_effect=lambda *a: order.append("cleanup")
            ),
        )
        with ctx:
            main.run_monitor_cycle(None, moment=day(12))

        assert order == ["recording", "cleanup"]

    def test_the_way_out_stops_the_cleanup_before_the_stream(self):
        order = []
        mocks, ctx = _cycle_mocks(
            run_monitor_cycle=MagicMock(side_effect=KeyboardInterrupt),
            stop_list_recorder=MagicMock(side_effect=lambda: order.append("helper")),
            stop_recording=MagicMock(side_effect=lambda: order.append("recording")),
            stop_cleanup=MagicMock(side_effect=lambda: order.append("cleanup")),
            stop_broadcast=MagicMock(side_effect=lambda: order.append("broadcast")),
            restore_screen_state=MagicMock(side_effect=lambda: order.append("screen")),
        )
        with ctx:
            main.main()

        assert order == ["helper", "recording", "cleanup", "broadcast", "screen"]

    def test_a_fault_while_stopping_the_cleanup_never_raises(self):
        broken = MagicMock()
        broken.stop.side_effect = RuntimeError("boom")
        main._cleanup_child = broken

        main.stop_cleanup()  # must not raise
