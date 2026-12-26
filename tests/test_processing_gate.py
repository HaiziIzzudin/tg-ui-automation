"""Tests for the Processing Gate: settings wiring, states, words, mid-run hold."""

import datetime
import logging
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).parent.parent))

from core import cleanup_gate
import daily_cleanup
from core import gate_facts
from core.cleanup_gate import (
    GATE_COUNT,
    GATE_OFF,
    GATE_SCHEDULE,
    ProcessingGate,
)


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def make_gate(clock, *, mode=GATE_COUNT, count=None, threshold=2,
              settle=300, poll=30, stop=None, schedule_facts=None):
    """Build a gate whose count answer is a mutable dict when given."""
    state = {"count": 0 if count is None else count}

    def count_reader():
        return state["count"]

    gate = ProcessingGate(
        mode=mode,
        threshold=threshold,
        settle_seconds=settle,
        poll_seconds=poll,
        count_reader=count_reader,
        schedule_facts=schedule_facts,
        clock=clock.monotonic,
        sleep=clock.sleep,
        stop_requested=stop,
    )
    return gate, state


def lines(caplog):
    return [record.getMessage() for record in caplog.records]


# ----------------------------------------------------------------------
# Ticket 03: start gate, off and count
# ----------------------------------------------------------------------


def test_off_logs_one_start_line_and_answers_at_once(caplog):
    clock = FakeClock()
    gate, state = make_gate(clock, mode=GATE_OFF)
    with caplog.at_level(logging.INFO, logger="core.cleanup_gate"):
        assert gate.begin() is True
    assert lines(caplog) == [
        "The Processing Gate is off: nothing is holding the processing."
    ]
    assert clock.now == 0.0


def test_count_start_line_and_held_line_then_open_and_settle(caplog):
    clock = FakeClock()
    gate, state = make_gate(clock, count=3, threshold=2, settle=300, poll=30)
    with caplog.at_level(logging.INFO, logger="core.cleanup_gate"):
        # Light comes after 30 seconds; the hold logs held, then opens.
        clock.now = 0.0
        state["count"] = 3
        # A stop check that lets the first 30 seconds run, then opens.
        def stop():
            if clock.now >= 30 and state["count"] == 3:
                state["count"] = 1
            return False

        gate._stop_requested = stop
        assert gate.begin() is True
    text = lines(caplog)
    assert text[0] == (
        "The Processing Gate is on the Count rule: the processing only runs "
        "while fewer than 2 recordings are running."
    )
    assert text[1] == (
        "The Processing Gate is holding the processing: 3 recordings are "
        "running and it works only while fewer than 2 are."
    )
    assert text[2] == (
        "The Processing Gate is open again: the processing goes on in 300 "
        "seconds if the gate stays open."
    )
    assert text[3] == (
        "The Processing Gate stayed open for 300 seconds: the processing is "
        "going on."
    )
    assert clock.now == 330.0


def test_count_zero_always_holds_and_hourly_line(caplog):
    clock = FakeClock()
    gate, state = make_gate(clock, count=0, threshold=0, settle=10, poll=30)
    calls = {"n": 0}

    def stop():
        calls["n"] += 1
        # Let the wait run past one hour, then stop.
        return clock.now >= 3600

    gate._stop_requested = stop
    with caplog.at_level(logging.INFO, logger="core.cleanup_gate"):
        assert gate.begin() is False
    text = lines(caplog)
    assert text[1] == (
        "The Processing Gate is holding the processing: 0 recordings are "
        "running and it works only while fewer than 0 are."
    )
    still = [line for line in text if "still holding" in line]
    assert still == [
        "The Processing Gate is still holding the processing: 0 recordings are running."
    ]


def test_unreadable_is_hostile_and_holds(caplog):
    clock = FakeClock()
    readings = {"ok": False}
    gate = ProcessingGate(
        mode=GATE_COUNT,
        threshold=2,
        settle_seconds=300,
        poll_seconds=30,
        count_reader=lambda: None if not readings["ok"] else 0,
        clock=clock.monotonic,
        sleep=clock.sleep,
        stop_requested=lambda: clock.now >= 60 and readings.__setitem__("ok", True),
    )
    with caplog.at_level(logging.INFO, logger="core.cleanup_gate"):
        assert gate.begin() is True
    text = lines(caplog)
    assert text[1] == (
        "The Processing Gate cannot read the facts it needs: the processing "
        "holds until it can."
    )
    # A light reading starts the settle stretch; the first person still waits.
    assert "The Processing Gate is open again: the processing goes on in 300 " \
        "seconds if the gate stays open." in text
    assert any("stayed open for 300 seconds" in line for line in text)


def test_hourly_unreadable_still_holding_line(caplog):
    clock = FakeClock()
    gate = ProcessingGate(
        mode=GATE_COUNT,
        threshold=2,
        settle_seconds=300,
        poll_seconds=30,
        count_reader=lambda: None,
        clock=clock.monotonic,
        sleep=clock.sleep,
        stop_requested=lambda: clock.now >= 3600,
    )
    with caplog.at_level(logging.INFO, logger="core.cleanup_gate"):
        assert gate.begin() is False
    assert (
        "The Processing Gate is still holding the processing: the facts still "
        "cannot be read."
    ) in lines(caplog)


def test_hostile_reading_resets_the_settling_stretch(caplog):
    clock = FakeClock()
    gate, state = make_gate(clock, count=0, threshold=2, settle=300, poll=30)
    events = {"started": False}

    def on_sleep():
        if not events["started"] and clock.now >= 30:
            events["started"] = True
            state["count"] = 5  # hostile at 30s
        elif clock.now >= 60:
            state["count"] = 0  # light again at 60s

    original_sleep = clock.sleep

    def sleep(seconds):
        original_sleep(seconds)
        on_sleep()

    gate._sleep = sleep
    with caplog.at_level(logging.INFO, logger="core.cleanup_gate"):
        assert gate.begin() is True
    text = lines(caplog)
    # opened at 0, hostile at 30 -> held, light at 60 -> opened again, and
    # hold ended only at 360 (not 300).
    opens = [line for line in text if "open again" in line]
    assert len(opens) == 2
    assert any("Subject" not in line for line in text)
    assert clock.now == 360.0
    assert text[-1] == (
        "The Processing Gate stayed open for 300 seconds: the processing is "
        "going on."
    )


def test_zero_settle_logs_both_lines_with_zero(caplog):
    clock = FakeClock()
    gate, state = make_gate(clock, count=0, threshold=2, settle=0, poll=30)
    with caplog.at_level(logging.INFO, logger="core.cleanup_gate"):
        assert gate.begin() is True
    text = lines(caplog)
    assert "The Processing Gate is open again: the processing goes on in 0 " \
        "seconds if the gate stays open." in text
    assert "The Processing Gate stayed open for 0 seconds: the processing is " \
        "going on." in text
    assert clock.now == 0.0


def test_before_person_light_stays_open_silently_and_hostile_holds(caplog):
    clock = FakeClock()
    gate, state = make_gate(clock, count=0, threshold=2, settle=0, poll=30)
    with caplog.at_level(logging.INFO, logger="core.cleanup_gate"):
        assert gate.begin() is True
        before = len(caplog.records)
        assert gate.before_person("Alice") is True
        assert len(caplog.records) == before  # light: no line

        # Now hostile before Bob; wait one poll then turn light.
        state["count"] = 2
        def stop():
            if clock.now >= 30:
                state["count"] = 0
            return False
        gate._stop_requested = stop
        assert gate.before_person("Bob") is True
    text = lines(caplog)[before:]
    assert text[0] == (
        "The Processing Gate is holding the processing: 2 recordings are "
        "running and it works only while fewer than 2 are."
    )
    assert "The Processing Gate is open again: the processing goes on in 0 " \
        "seconds if the gate stays open." in text


def test_schedule_no_file_logs_special_start_and_always_holds(tmp_path, caplog):
    clock = FakeClock()
    facts = gate_facts.ScheduleFacts(str(tmp_path / "missing.json"))
    gate = ProcessingGate(
        mode=GATE_SCHEDULE,
        threshold=2,
        settle_seconds=0,
        poll_seconds=30,
        schedule_facts=facts,
        clock=clock.monotonic,
        sleep=clock.sleep,
        stop_requested=lambda: clock.now >= 30,
    )
    with caplog.at_level(logging.INFO, logger="core.cleanup_gate"):
        assert gate.begin() is False
    text = lines(caplog)
    assert text[0] == (
        "There is no Schedule file, so the clock is inside an Allowed Period "
        "all the time: the Processing Gate holds the processing until the rule "
        "is changed."
    )
    assert text[1] == (
        "The Processing Gate is holding the processing: the clock is inside an "
        "Allowed Period."
    )


# ----------------------------------------------------------------------
# Ticket 05: the Schedule rule
# ----------------------------------------------------------------------


def schedule_file(tmp_path, text):
    path = tmp_path / "schedule.json"
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_schedule_holds_inside_and_runs_outside(tmp_path, caplog):
    clock = FakeClock()
    wall = {"moment": datetime.datetime(2026, 1, 5, 16, 30)}
    path = schedule_file(tmp_path, '{"all": ["16:00-17:00"]}')
    facts = gate_facts.ScheduleFacts(path, now=lambda: wall["moment"])

    def stop():
        if clock.now >= 30 and wall["moment"].hour == 16:
            wall["moment"] = datetime.datetime(2026, 1, 5, 17, 0)
        return False

    gate = ProcessingGate(
        mode=GATE_SCHEDULE,
        threshold=2,
        settle_seconds=0,
        poll_seconds=30,
        schedule_facts=facts,
        clock=clock.monotonic,
        sleep=clock.sleep,
        stop_requested=stop,
    )
    with caplog.at_level(logging.INFO, logger="core.cleanup_gate"):
        assert gate.begin() is True
    text = lines(caplog)
    assert text[0] == (
        "The Processing Gate is on the Schedule rule: the processing only runs "
        "while the clock is outside every Allowed Period."
    )
    assert text[1] == (
        "The Processing Gate is holding the processing: the clock is inside an "
        "Allowed Period."
    )
    assert text[2] == (
        "The Processing Gate is open again: the processing goes on in 0 "
        "seconds if the gate stays open."
    )
    assert text[3] == (
        "The Processing Gate stayed open for 0 seconds: the processing is going "
        "on."
    )


def test_schedule_hourly_still_holding_line(tmp_path, caplog):
    clock = FakeClock()
    path = schedule_file(tmp_path, '{"all": ["16:00-17:00"]}')
    facts = gate_facts.ScheduleFacts(
        path, now=lambda: datetime.datetime(2026, 1, 5, 16, 30)
    )
    gate = ProcessingGate(
        mode=GATE_SCHEDULE,
        threshold=2,
        settle_seconds=10,
        poll_seconds=30,
        schedule_facts=facts,
        clock=clock.monotonic,
        sleep=clock.sleep,
        stop_requested=lambda: clock.now >= 3600,
    )
    with caplog.at_level(logging.INFO, logger="core.cleanup_gate"):
        assert gate.begin() is False
    assert (
        "The Processing Gate is still holding the processing: the clock is "
        "still inside an Allowed Period."
    ) in lines(caplog)


def test_schedule_broken_edit_keeps_last_good_reading(tmp_path):
    path = tmp_path / "schedule.json"
    path.write_text('{"all": ["16:00-17:00"]}', encoding="utf-8")
    wall = {"moment": datetime.datetime(2026, 1, 5, 18, 0)}
    facts = gate_facts.ScheduleFacts(str(path), now=lambda: wall["moment"])
    assert facts.inside_allowed_period() is False  # last good: outside
    path.write_text("{broken", encoding="utf-8")  # broken edit
    assert facts.inside_allowed_period() is False  # keeps last good


def test_schedule_deleted_file_reads_always_inside_again(tmp_path, caplog):
    clock = FakeClock()
    path = tmp_path / "schedule.json"
    path.write_text('{"all": ["16:00-17:00"]}', encoding="utf-8")
    facts = gate_facts.ScheduleFacts(
        str(path), now=lambda: datetime.datetime(2026, 1, 5, 18, 0)
    )
    gate = ProcessingGate(
        mode=GATE_SCHEDULE,
        threshold=2,
        settle_seconds=0,
        poll_seconds=30,
        schedule_facts=facts,
        clock=clock.monotonic,
        sleep=clock.sleep,
        stop_requested=lambda: clock.now >= 30,
    )
    with caplog.at_level(logging.INFO, logger="core.cleanup_gate"):
        assert gate.begin() is True  # outside -> opened at once
        os.remove(path)
        assert gate.before_person("Alice") is False  # deleted -> always inside
    text = lines(caplog)
    assert text[-1] == (
        "The Processing Gate is holding the processing: the clock is inside an "
        "Allowed Period."
    )


def test_schedule_crossing_midnight_is_inside_then_outside(tmp_path):
    path = tmp_path / "schedule.json"
    path.write_text('{"all": ["23:00-01:00"]}', encoding="utf-8")
    wall = {"moment": datetime.datetime(2026, 1, 5, 23, 30)}
    facts = gate_facts.ScheduleFacts(str(path), now=lambda: wall["moment"])
    assert facts.inside_allowed_period() is True
    wall["moment"] = datetime.datetime(2026, 1, 6, 0, 30)
    assert facts.inside_allowed_period() is True
    wall["moment"] = datetime.datetime(2026, 1, 6, 1, 0)
    assert facts.inside_allowed_period() is False


def test_schedule_rule_never_reads_the_count():
    clock = FakeClock()
    calls = {"n": 0}

    class Facts:
        def inside_allowed_period(self):
            return False

        def file_exists(self):
            return True

    def count_reader():
        calls["n"] += 1
        return 99

    gate = ProcessingGate(
        mode=GATE_SCHEDULE,
        settle_seconds=0,
        poll_seconds=30,
        schedule_facts=Facts(),
        count_reader=count_reader,
        clock=clock.monotonic,
        sleep=clock.sleep,
    )
    assert gate.begin() is True
    assert calls["n"] == 0


def test_count_rule_never_reads_the_schedule():
    clock = FakeClock()
    calls = {"n": 0}

    class Facts:
        def inside_allowed_period(self):
            calls["n"] += 1
            return True

        def file_exists(self):
            calls["n"] += 1
            return True

    gate = ProcessingGate(
        mode=GATE_COUNT,
        threshold=2,
        settle_seconds=0,
        poll_seconds=30,
        schedule_facts=Facts(),
        count_reader=lambda: 0,
        clock=clock.monotonic,
        sleep=clock.sleep,
    )
    assert gate.begin() is True
    assert calls["n"] == 0


# ----------------------------------------------------------------------
# Ticket 04: finishing the Current Day File, then holding
# ----------------------------------------------------------------------


def test_hostile_mid_person_finishes_first_then_holds_once(caplog):
    clock = FakeClock()
    gate, state = make_gate(clock, count=0, threshold=2, settle=0, poll=30)
    with caplog.at_level(logging.INFO, logger="core.cleanup_gate"):
        assert gate.begin() is True
        gate.person_started("Alice")
        clock.now = 30
        state["count"] = 2
        gate.note_activity()
        gate.note_activity()  # repeated hostile poll: no new line
        clock.now = 60
        state["count"] = 0  # light while finishing: ignored, no credit
        gate.note_activity()
        gate.note_activity()
        gate.person_ended("Alice")

    text = lines(caplog)
    finishing = [line for line in text if "Current Day File" in line]
    assert finishing == [
        "The Processing Gate turned hostile: the Current Day File for Alice is "
        "being finished first, then the processing holds."
    ]
    held = [line for line in text if "is holding the processing" in line]
    assert held == [
        "The Processing Gate is holding the processing: 2 recordings are "
        "running and it works only while fewer than 2 are."
    ]
    assert gate.state == "held"
    # A light reading during finishing earns no credit: light again before the
    # next person opens and waits a fresh stretch.
    state["count"] = 0
    gate._settle_deadline = 0  # settle=0, just prove it opens from held
    assert gate.before_person("Bob") is True
    assert gate.state == "hold ended"


def test_work_poll_respects_poll_interval():
    clock = FakeClock()
    gate, state = make_gate(clock, count=0, threshold=2, settle=0, poll=30)
    assert gate.begin() is True
    gate.person_started("Alice")
    clock.now = 29
    state["count"] = 5
    gate.note_activity()
    assert gate.state == "hold ended"  # not due yet
    clock.now = 30
    gate.note_activity()
    assert gate.state == "finishing then holding"


def test_engine_finishes_current_day_file_then_holds_between_persons():
    from test_cleanup_engine import (
        DAY_FOLDER_NAME,
        FakeClock as EngineClock,
        FakeRecordingTool,
        make_engine,
        write_clip,
    )
    import tempfile

    tmp = Path(tempfile.mkdtemp())
    folder = tmp / DAY_FOLDER_NAME
    folder.mkdir()
    tool = FakeRecordingTool()
    clock = EngineClock()
    bin_folder = tmp / "bin"
    bin_folder.mkdir()
    (folder / "Alice").mkdir()
    (folder / "Bob").mkdir()
    write_clip(folder / "Alice", "Alice_260105_100000.mp4", tool=tool)
    write_clip(folder / "Bob", "Bob_260105_100000.mp4", tool=tool)

    state = {"count": 0}
    order = []
    original_finish = cleanup_gate.ProcessingGate.person_ended

    def person_started(self, name):
        order.append(("start", name))
        original_started(self, name)

    original_started = cleanup_gate.ProcessingGate.person_started

    def person_ended(self, name=""):
        order.append(("end", name))
        original_finish(self, name)

    cleanup_gate.ProcessingGate.person_started = person_started
    cleanup_gate.ProcessingGate.person_ended = person_ended

    try:
        gate = ProcessingGate(
            mode=GATE_COUNT,
            threshold=2,
            settle_seconds=0,
            poll_seconds=30,
            count_reader=lambda: state["count"],
            clock=clock.monotonic,
            sleep=clock.sleep,
        )
        original_call = tool.__call__
        flipped = {"done": False}

        def run(command):
            # The moment Alice's work is running, the machine turns hostile.
            if order and order[-1][0] == "start" and order[-1][1] == "Alice" and not flipped["done"]:
                flipped["done"] = True
                clock.now += 30
                state["count"] = 3
            return original_call(command)

        engine = make_engine(
            folder, tool, bin_folder, clock, runner=run, wait_poll_seconds=15.0
        )

        def turn_light():
            if clock.now >= 60:
                state["count"] = 0

        clock.on_sleep.append(turn_light)
        engine._gate = gate
        result = engine.run()
        assert result.completed
        assert ("start", "Alice") in order and ("end", "Alice") in order
        assert ("start", "Bob") in order and ("end", "Bob") in order
        assert order.index(("end", "Alice")) < order.index(("start", "Bob"))
        assert gate.state in ("hold ended", "held")
    finally:
        cleanup_gate.ProcessingGate.person_started = original_started
        cleanup_gate.ProcessingGate.person_ended = original_finish


def test_hand_run_wires_gate_settings_into_the_engine(tmp_path, monkeypatch):
    folder = tmp_path / "Clips-20260105"
    folder.mkdir()
    seen = {}

    class Recorder:
        def __init__(self, *args, **kwargs):
            seen.update(kwargs)

        def run(self):
            from core.cleanup_engine import DayResult, EXIT_COMPLETE
            return DayResult(exit_code=EXIT_COMPLETE, summary=None)

    monkeypatch.setenv("CLEANUP_GATE", "off")
    monkeypatch.setattr(daily_cleanup, "DayCleanup", Recorder)
    monkeypatch.setattr(daily_cleanup, "configure_logging", lambda *a, **k: None)
    assert daily_cleanup.run_hand_run(str(folder)) == 0
    assert isinstance(seen["gate"], ProcessingGate)
    assert seen["gate"].mode == "off"


# ----------------------------------------------------------------------
# Ticket 18-06: non-blocking parallel admission
# ----------------------------------------------------------------------


def test_parallel_gate_drains_admitted_groups_then_needs_fresh_settling(caplog):
    clock = FakeClock()
    gate, state = make_gate(clock, count=0, threshold=2, settle=300, poll=30)
    with caplog.at_level(logging.INFO, logger="core.cleanup_gate"):
        assert gate.begin() is True
        base = clock.now
        gate.parallel_started("Alice")
        gate.parallel_started("Bob")
        assert gate.parallel_try_admit() is True
        # The machine turns hostile while both groups build: admission closes.
        state["count"] = 2
        assert gate.parallel_try_admit() is False
        assert gate.state == "finishing then holding"
        # A light reading while draining earns no settling credit.
        clock.now = base + 30
        state["count"] = 0
        gate.parallel_poll()
        assert gate.state == "finishing then holding"
        gate.parallel_ended("Alice")
        assert gate.state == "finishing then holding"
        gate.parallel_ended("Bob")
        assert gate.state == "held"
        # Fresh light reading only starts the full settling stretch.
        clock.now = base + 60
        gate.parallel_poll()
        assert gate.state == "opened"
        assert gate.parallel_try_admit() is False
        clock.now = base + 60 + 300
        gate.parallel_poll()
        assert gate.state == "hold ended"
        assert gate.parallel_try_admit() is True
    held = [line for line in lines(caplog) if "is holding the processing" in line]
    assert len(held) == 1


def test_parallel_gate_hostile_with_no_active_group_holds_at_once(caplog):
    clock = FakeClock()
    gate, state = make_gate(clock, count=0, threshold=2, settle=300, poll=30)
    with caplog.at_level(logging.INFO, logger="core.cleanup_gate"):
        assert gate.begin() is True
        base = clock.now
        state["count"] = 5
        assert gate.parallel_try_admit() is False
        assert gate.state == "held"
        # Light immediately begins settling, but not before.
        clock.now = base + 30
        state["count"] = 0
        gate.parallel_poll()
        assert gate.state == "opened"
        assert gate.parallel_try_admit() is False
        # Hostile resets the settling stretch.
        clock.now = base + 60
        state["count"] = 5
        gate.parallel_poll()
        assert gate.state == "held"
        clock.now = base + 90
        state["count"] = 0
        gate.parallel_poll()
        assert gate.state == "opened"
        clock.now = base + 90 + 299
        gate.parallel_poll()
        assert gate.state == "opened"
        clock.now = base + 90 + 300
        gate.parallel_poll()
        assert gate.state == "hold ended"


def test_parallel_gate_off_always_admits_without_tracking():
    clock = FakeClock()
    gate, _state = make_gate(clock, mode=GATE_OFF)
    assert gate.begin() is True
    assert gate.parallel_try_admit() is True
    gate.parallel_started("Alice")
    gate.parallel_ended("Alice")
    assert gate.parallel_try_admit() is True
