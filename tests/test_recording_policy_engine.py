"""Recorder engine launch-gate tests after slow checks and on reconnects."""
import datetime
import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from core import recorder
from core.recorder import (
    STATUS_GAVE_UP,
    STATUS_RUNNING,
    STATUS_STOPPED,
    STATUS_WAITING,
    Recorder,
    RecorderSettings,
)

_MONDAY = datetime.datetime(2024, 1, 1)


def at(seconds=0):
    return _MONDAY + datetime.timedelta(seconds=seconds)


class FakeStdin:
    def __init__(self, child):
        self.child = child
        self.writes = []

    def write(self, data):
        self.writes.append(data)
        if data == b"q":
            self.child.alive = False

    def flush(self):
        pass


class FakeChild:
    def __init__(self, pid=1):
        self.pid = pid
        self.alive = True
        self.returncode = None
        self.stdin = FakeStdin(self)
        self.terminated = 0
        self.killed = 0

    def poll(self):
        return None if self.alive else 1

    def wait(self, timeout=None):
        if self.alive:
            raise TimeoutError("still alive")
        return 1

    def terminate(self):
        self.terminated += 1
        self.alive = False

    def kill(self):
        self.killed += 1
        self.alive = False

    def die(self):
        self.alive = False


class FakeJob:
    def place(self, child):
        pass


class Spawner:
    def __init__(self, children=None, fail_after=None):
        self.calls = []
        self.children = list(children or [])
        self.fail_after = fail_after

    def __call__(self, command, **kwargs):
        self.calls.append({"command": command, "kwargs": kwargs})
        if self.fail_after is not None and len(self.calls) > self.fail_after:
            raise OSError("no such program")
        if self.children:
            return self.children.pop(0)
        return FakeChild(len(self.calls))


@pytest.fixture(autouse=True)
def fake_job(monkeypatch):
    monkeypatch.setattr(recorder, "create_child_job", lambda: FakeJob())
    monkeypatch.setattr(recorder, "_children_job", recorder._ChildrenJobForRun())


def make_settings(tmp_path, **overrides):
    values = dict(
        stream_url="http://example.test/live.m3u8",
        output_dir=str(tmp_path),
        clip_seconds=900,
        reconnect_seconds=5.0,
        ffmpeg_path="ffmpeg",
    )
    values.update(overrides)
    return RecorderSettings(**values)


class TestStartAdmission:
    def test_hold_prevents_spawn_and_reports_state(self, tmp_path, monkeypatch):
        spawner = Spawner()
        monkeypatch.setattr(recorder.subprocess, "Popen", spawner)
        monkeypatch.setattr(recorder, "choose_live_start_index", lambda url: -3)
        rec = Recorder(make_settings(tmp_path, launch_admission=lambda: "policy expired"))

        assert rec.start(at(0)) is False
        assert spawner.calls == []
        assert rec.status() == STATUS_STOPPED
        assert rec.last_launch_held is True
        assert "expired" in rec.last_launch_hold_reason

    def test_admission_exception_holds_safely_without_raw_message(
        self, tmp_path, monkeypatch, caplog
    ):
        caplog.set_level(logging.ERROR)
        spawner = Spawner()
        monkeypatch.setattr(recorder.subprocess, "Popen", spawner)
        monkeypatch.setattr(recorder, "choose_live_start_index", lambda url: -3)

        def broken():
            raise RuntimeError("SECRET token=abc")

        rec = Recorder(make_settings(tmp_path, launch_admission=broken))
        assert rec.start(at(0)) is False
        assert spawner.calls == []
        assert rec.last_launch_held is True
        text = "\n".join(r.getMessage() for r in caplog.records)
        assert "SECRET" not in text
        assert "token=" not in text
        assert "RuntimeError" in text

    def test_slow_stream_check_rechecks_immediately_before_launch(
        self, tmp_path, monkeypatch
    ):
        state = {"held": False, "admission_calls": 0, "checks": 0}

        def admission():
            state["admission_calls"] += 1
            return "expired during check" if state["held"] else None

        def slow_check(url):
            state["checks"] += 1
            state["held"] = True
            return -3

        spawner = Spawner()
        monkeypatch.setattr(recorder.subprocess, "Popen", spawner)
        monkeypatch.setattr(recorder, "choose_live_start_index", slow_check)
        rec = Recorder(make_settings(tmp_path, launch_admission=admission))

        assert rec.start(at(0)) is False
        assert spawner.calls == []
        assert state["admission_calls"] >= 2
        assert rec.last_launch_held is True
        assert rec.status() == STATUS_STOPPED

    def test_hold_after_slow_check_preserves_given_up_state(
        self, tmp_path, monkeypatch
    ):
        state = {"held": False}

        def admission():
            return "expired during check" if state["held"] else None

        def slow_check(url):
            state["held"] = True
            return -3

        first = FakeChild()
        spawner = Spawner([first], fail_after=1)
        monkeypatch.setattr(recorder.subprocess, "Popen", spawner)
        monkeypatch.setattr(recorder, "choose_live_start_index", lambda url: -3)
        rec = Recorder(
            make_settings(
                tmp_path,
                reconnect_seconds=5.0,
                retry_limit=1,
                launch_admission=admission,
            )
        )
        rec.start(at(0))
        first.die()
        rec.supervise(at(1))  # notice
        rec.supervise(at(6))  # failed reconnect reaches limit
        assert rec.status() == STATUS_GAVE_UP
        calls_before = len(spawner.calls)

        # Explicit start would normally clear Given Up, but a policy hold that
        # happens during the slow Stream Check must restore it.
        state["held"] = False
        monkeypatch.setattr(recorder, "choose_live_start_index", slow_check)
        assert rec.start(at(100)) is False
        assert rec.status() == STATUS_GAVE_UP
        assert len(spawner.calls) == calls_before
        assert rec.last_launch_held is True


class TestReconnectAdmission:
    def test_slow_reconnect_check_holds_without_consuming_or_resetting_attempts(
        self, tmp_path, monkeypatch
    ):
        state = {"held": False}

        def admission():
            return "policy expired" if state["held"] else None

        def slow_check(url):
            state["held"] = True
            return -3

        def normal_check(url):
            return -3

        first = FakeChild()
        spawner = Spawner([first], fail_after=1)
        monkeypatch.setattr(recorder.subprocess, "Popen", spawner)
        monkeypatch.setattr(recorder, "choose_live_start_index", normal_check)
        rec = Recorder(
            make_settings(
                tmp_path,
                reconnect_seconds=5.0,
                retry_limit=2,
                launch_admission=admission,
            )
        )
        rec.start(at(0))
        first.die()
        rec.supervise(at(1))  # notice: retry due at 6
        assert rec.status() == STATUS_WAITING

        rec.supervise(at(6))  # first reconnect fails: one failure counted
        assert len(spawner.calls) == 2
        assert rec.status() == STATUS_WAITING

        # At the second attempt's due time, the Stream Check is slow and the
        # policy turns to hold after it starts.
        monkeypatch.setattr(recorder, "choose_live_start_index", slow_check)
        state["held"] = False
        rec.supervise(at(11))
        assert len(spawner.calls) == 2
        assert rec.status() == STATUS_WAITING
        assert rec._failed_attempts == 1
        assert rec.last_launch_held is True

        # Repeating the hold does not consume attempts.
        state["held"] = False
        rec.supervise(at(12))
        assert len(spawner.calls) == 2
        assert rec._failed_attempts == 1

        # Once the policy allows again, the second real failure reaches the
        # Retry Limit exactly as it would without any hold.
        monkeypatch.setattr(recorder, "choose_live_start_index", normal_check)
        state["held"] = False
        rec.supervise(at(13))
        assert len(spawner.calls) == 3
        assert rec._failed_attempts == 2
        assert rec.status() == STATUS_GAVE_UP

    def test_reconnect_recovers_when_hold_clears(self, tmp_path, monkeypatch):
        state = {"held": False}

        def admission():
            return "policy expired" if state["held"] else None

        first = FakeChild()
        second = FakeChild()
        spawner = Spawner([first, second])
        monkeypatch.setattr(recorder.subprocess, "Popen", spawner)
        monkeypatch.setattr(recorder, "choose_live_start_index", lambda url: -3)
        rec = Recorder(
            make_settings(tmp_path, reconnect_seconds=5.0, launch_admission=admission)
        )
        rec.start(at(0))
        first.die()
        rec.supervise(at(1))
        state["held"] = True
        rec.supervise(at(6))
        assert len(spawner.calls) == 1
        assert rec.status() == STATUS_WAITING
        state["held"] = False
        rec.supervise(at(7))
        assert len(spawner.calls) == 2
        assert rec.status() == STATUS_RUNNING


class TestDayRollAdmission:
    def test_start_across_day_change_keeps_running_child_when_held(
        self, tmp_path, monkeypatch
    ):
        state = {"held": False}

        def admission():
            return "policy expired" if state["held"] else None

        first = FakeChild()
        second = FakeChild()
        spawner = Spawner([first, second])
        monkeypatch.setattr(recorder.subprocess, "Popen", spawner)
        monkeypatch.setattr(recorder, "choose_live_start_index", lambda url: -3)
        rec = Recorder(make_settings(tmp_path, launch_admission=admission))
        rec.start(at(0))
        state["held"] = True
        assert rec.start(at(24 * 3600)) is False
        assert len(spawner.calls) == 1
        assert first.alive
        assert rec.is_running()

        state["held"] = False
        assert rec.start(at(24 * 3600)) is True
        assert len(spawner.calls) == 2
        assert rec.is_running()

    def test_begin_new_day_keeps_running_child_when_held(self, tmp_path, monkeypatch):
        state = {"held": False}

        def admission():
            return "policy expired" if state["held"] else None

        first = FakeChild()
        second = FakeChild()
        spawner = Spawner([first, second])
        monkeypatch.setattr(recorder.subprocess, "Popen", spawner)
        monkeypatch.setattr(recorder, "choose_live_start_index", lambda url: -3)
        rec = Recorder(make_settings(tmp_path, launch_admission=admission))
        rec.start(at(0))
        state["held"] = True
        assert rec.begin_new_day_if_needed(at(24 * 3600)) is False
        assert len(spawner.calls) == 1
        assert first.alive
        assert rec.is_running()

        state["held"] = False
        assert rec.begin_new_day_if_needed(at(24 * 3600)) is True
        assert len(spawner.calls) == 2
        assert rec.is_running()
