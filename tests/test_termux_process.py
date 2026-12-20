"""Owned Android media child execution: groups, deadlines, cancellation, lease."""

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import termux_media, termux_process


def python_child(script: str) -> list:
    return [sys.executable, "-c", script]


class FakeStream:
    def __init__(self):
        import threading

        self.condition = threading.Condition()
        self.chunks = []
        self.ended = False

    def feed(self, data: bytes):
        with self.condition:
            self.chunks.append(data)
            self.condition.notify_all()

    def end(self):
        with self.condition:
            self.ended = True
            self.condition.notify_all()

    def read1(self, size):
        with self.condition:
            while not self.chunks and not self.ended:
                self.condition.wait(timeout=0.5)
            if not self.chunks:
                return b""
            return self.chunks.pop(0)[:size]

    def close(self):
        self.end()


class FakeProcess:
    def __init__(self, pid=9999):
        self.pid = pid
        self.returncode = None
        self.stdout = FakeStream()
        self.ignore_terminate = False

    def finish_stream(self):
        self.stdout.end()


class FakeControl:
    def __init__(self):
        self.spawned = []
        self.calls = []
        self.ignore_terminate = False

    def spawn(self, command, *, pass_fds=()):
        process = FakeProcess(pid=1000 + len(self.spawned))
        process.ignore_terminate = self.ignore_terminate
        self.spawned.append((list(command), tuple(pass_fds), process))
        self.calls.append(("spawn", tuple(pass_fds)))
        return process

    def terminate_group(self, process):
        self.calls.append(("terminate", process.pid))
        if not process.ignore_terminate:
            process.returncode = -15
            process.finish_stream()

    def kill_group(self, process):
        self.calls.append(("kill", process.pid))
        process.returncode = -9
        process.finish_stream()

    def group_alive(self, process):
        return process.returncode is None

    def wait(self, process, timeout):
        if process.returncode is not None:
            return process.returncode
        time.sleep(min(timeout, 0.02))
        raise subprocess.TimeoutExpired("fake", timeout)


class LaunchFailingControl(FakeControl):
    def spawn(self, command, *, pass_fds=()):
        raise OSError("exec format error")


def _deadlines(**overrides):
    values = dict(
        short_probe_seconds=5.0,
        first_progress_seconds=5.0,
        last_progress_seconds=5.0,
        terminate_grace_seconds=0.3,
        poll_seconds=0.02,
        reader_join_seconds=0.5,
    )
    values.update(overrides)
    return termux_process.Deadlines(**values)


class TestDefaults:
    def test_locked_deadlines_match_the_spec(self):
        deadlines = termux_process.Deadlines()
        assert deadlines.short_probe_seconds == 120.0
        assert deadlines.first_progress_seconds == 300.0
        assert deadlines.last_progress_seconds == 120.0
        assert deadlines.terminate_grace_seconds == 5.0


class TestOwnedRunnerNormalExit:
    def test_generated_diagnostic_runs_without_shell_and_with_closed_stdin(self):
        runner = termux_media.OwnedToolRunner()
        script = (
            "import sys\n"
            "data = sys.stdin.buffer.read()\n"
            "print('args=' + repr(sys.argv[1:]))\n"
            "print('stdin=' + repr(data))\n"
            "sys.exit(0)\n"
        )
        result = runner.run(
            python_child(script) + ["hello & echo injected; exit 9"]
        )
        assert result.problem == ""
        assert result.return_code == 0
        assert "stdin=b''" in result.output
        assert "hello & echo injected; exit 9" in result.output

    def test_output_is_bounded_with_a_visible_marker(self):
        runner = termux_media.OwnedToolRunner()
        script = (
            "import sys\n"
            "line = 'x' * 1000\n"
            "for _ in range(500):\n"
            "    print(line)\n"
        )
        result = runner.run(python_child(script))
        assert result.problem == ""
        assert result.return_code == 0
        assert len(result.output) <= 16 * 1024
        assert "output truncated" in result.output

    def test_launch_failure_is_a_machine_fault(self):
        runner = termux_media.OwnedToolRunner(
            control=LaunchFailingControl(), deadlines=_deadlines()
        )
        result = runner.run(["no-such-tool"])
        assert result.return_code != 0
        assert "could not be started" in result.problem

    def test_empty_command_is_a_machine_fault(self):
        result = termux_media.OwnedToolRunner().run([])
        assert result.problem
        assert result.return_code != 0


class TestDeadlines:
    def test_short_probe_timeout_stops_the_child_as_a_machine_fault(self):
        runner = termux_media.OwnedToolRunner(
            deadlines=_deadlines(short_probe_seconds=0.15)
        )
        started = time.monotonic()
        result = runner.run(python_child("import time; time.sleep(10)"))
        elapsed = time.monotonic() - started
        assert "did not finish in time" in result.problem
        assert elapsed < 3.0

    def test_explicit_long_no_progress_deadline_is_not_the_short_limit(self):
        runner = termux_media.OwnedToolRunner(
            deadlines=_deadlines(short_probe_seconds=0.1)
        )
        long_child = python_child("import time; time.sleep(0.3); print('done')")
        finished = runner.run(long_child, deadline_seconds=5.0)
        assert finished.problem == ""
        assert "done" in finished.output
        timed_out = runner.run(long_child, deadline_seconds=0.1)
        assert "did not finish in time" in timed_out.problem

    def test_watched_run_time_to_first_progress_is_bounded(self):
        control = FakeControl()
        runner = termux_media.OwnedToolRunner(
            control=control,
            deadlines=_deadlines(
                first_progress_seconds=0.15,
                last_progress_seconds=0.15,
            ),
        )
        started = time.monotonic()
        result = runner.run(["ffmpeg", "-version"], watch_progress=True)
        elapsed = time.monotonic() - started
        assert "did not finish in time" in result.problem
        assert elapsed < 2.0
        command = control.spawned[0][0]
        assert "-progress" in command

    def test_watched_progress_keeps_a_long_run_alive_past_both_windows(self):
        control = FakeControl()
        runner = termux_media.OwnedToolRunner(
            control=control,
            deadlines=_deadlines(
                first_progress_seconds=0.25,
                last_progress_seconds=0.25,
            ),
        )
        process_holder = {}

        def feed():
            process = None
            while process is None:
                if control.spawned:
                    process = control.spawned[0][2]
                else:
                    time.sleep(0.01)
            time.sleep(0.12)
            process.stdout.feed(b"out_time_us=1000000\n")
            time.sleep(0.15)
            process.stdout.feed(b"out_time_us=2000000\n")
            time.sleep(0.15)
            process.stdout.feed(b"out_time_us=3000000\n")
            time.sleep(0.1)
            process.returncode = 0
            process.finish_stream()

        import threading

        feeder = threading.Thread(target=feed, daemon=True)
        feeder.start()
        result = runner.run(["ffmpeg", "-f", "lavfi", "-i", "color=c=black:s=16x16", "-f", "null", "-"], watch_progress=True)
        feeder.join(timeout=1.0)
        assert result.problem == ""
        assert result.return_code == 0
        assert "out_time_us=3000000" in result.output

    def test_watched_run_times_out_after_last_progress_not_from_start(self):
        control = FakeControl()
        runner = termux_media.OwnedToolRunner(
            control=control,
            deadlines=_deadlines(
                first_progress_seconds=1.0,
                last_progress_seconds=0.15,
            ),
        )

        def feed():
            while not control.spawned:
                time.sleep(0.01)
            process = control.spawned[0][2]
            time.sleep(0.08)
            process.stdout.feed(b"out_time_us=1000000\n")

        import threading

        feeder = threading.Thread(target=feed, daemon=True)
        feeder.start()
        started = time.monotonic()
        result = runner.run(["ffmpeg", "-f", "lavfi", "-i", "color=c=black:s=16x16", "-f", "null", "-"], watch_progress=True)
        elapsed = time.monotonic() - started
        feeder.join(timeout=1.0)
        assert "did not finish in time" in result.problem
        assert elapsed < 0.7

    def test_clean_short_exit_before_first_heartbeat_is_a_result(self):
        control = FakeControl()
        runner = termux_media.OwnedToolRunner(
            control=control,
            deadlines=_deadlines(first_progress_seconds=0.2),
        )
        process_result = {}

        def finish():
            while not control.spawned:
                time.sleep(0.01)
            process = control.spawned[0][2]
            process.stdout.feed(b"short output\n")
            process.returncode = 0
            process.finish_stream()

        import threading

        feeder = threading.Thread(target=finish, daemon=True)
        feeder.start()
        result = runner.run(["ffmpeg", "-version"], watch_progress=True)
        feeder.join(timeout=1.0)
        assert result.problem == ""
        assert result.return_code == 0
        assert "short output" in result.output


class TestPosixProcessControl:
    def test_posix_spawn_uses_its_own_session_no_shell_and_inherits_lease_fds(
        self, monkeypatch
    ):
        captured = {}

        def fake_popen(command, **kwargs):
            captured["command"] = command
            captured.update(kwargs)
            return object()

        monkeypatch.setattr(termux_process.subprocess, "Popen", fake_popen)
        control = termux_process.PosixProcessControl()
        control.spawn(["ffmpeg", "-version"], pass_fds=(7, 8))
        assert captured["command"] == ["ffmpeg", "-version"]
        assert captured["shell"] is False
        assert captured["start_new_session"] is True
        assert captured["close_fds"] is True
        assert captured["pass_fds"] == (7, 8)
        assert captured["stdin"] == subprocess.DEVNULL
        assert captured["stdout"] == subprocess.PIPE
        assert captured["stderr"] == subprocess.STDOUT

    def test_posix_signals_only_its_own_group_and_treats_a_vanished_group_as_stopped(
        self, monkeypatch
    ):
        import types

        class Process:
            pid = 4321

        signals_sent = []

        def fake_killpg(pgid, signum):
            signals_sent.append((pgid, signum))

        monkeypatch.setattr(
            termux_process.os, "killpg", fake_killpg, raising=False
        )
        monkeypatch.setattr(
            termux_process,
            "signal",
            types.SimpleNamespace(SIGTERM=15, SIGKILL=9),
        )
        control = termux_process.PosixProcessControl()
        process = Process()
        control.terminate_group(process)
        control.kill_group(process)
        assert signals_sent == [(4321, 15), (4321, 9)]
        assert control.group_alive(process) is True

        def vanished(pgid, signum):
            raise ProcessLookupError()

        monkeypatch.setattr(
            termux_process.os, "killpg", vanished, raising=False
        )
        control.terminate_group(process)
        control.kill_group(process)
        assert control.group_alive(process) is False


class TestLeaseInheritance:
    def test_lease_child_descriptors_are_passed_to_every_child_and_not_released(self):
        class Lease:
            def __init__(self):
                self.released = 0

            def child_fds(self):
                return (12, 13)

            def release(self):
                self.released += 1

        control = FakeControl()
        lease = Lease()
        runner = termux_media.OwnedToolRunner(
            control=control, deadlines=_deadlines(short_probe_seconds=0.1)
        )
        result = runner.run(["ffmpeg", "-version"], lease=lease)
        assert "did not finish in time" in result.problem
        assert control.spawned[0][1] == (12, 13)
        assert lease.released == 0

    def test_a_lease_without_child_descriptors_still_runs(self):
        class Lease:
            def release(self):
                pass

        control = FakeControl()
        runner = termux_media.OwnedToolRunner(
            control=control, deadlines=_deadlines(short_probe_seconds=0.1)
        )
        result = runner.run(["ffmpeg", "-version"], lease=Lease())
        assert result.problem
        assert control.spawned[0][1] == ()

    def test_failed_lease_descriptor_lookup_is_a_machine_fault(self):
        class BrokenLease:
            def child_fds(self):
                raise OSError("lock is gone")

            def release(self):
                pass

        control = FakeControl()
        runner = termux_media.OwnedToolRunner(control=control)
        result = runner.run(["ffmpeg", "-version"], lease=BrokenLease())
        assert "could not be started" in result.problem
        assert control.spawned == []

    def test_generated_cancelled_child_is_stopped_before_caller_releases_lease(self, tmp_path):
        scratch = tmp_path / "scratch.mp4"
        final = tmp_path / "final.mp4"
        script = (
            "import pathlib, sys, time\n"
            "pathlib.Path(sys.argv[1]).write_bytes(b'unverified')\n"
            "time.sleep(30)\n"
        )
        runner = termux_media.OwnedToolRunner(
            deadlines=_deadlines(terminate_grace_seconds=0.5)
        )
        import threading

        def cancel_when_written():
            while not scratch.exists():
                time.sleep(0.01)
            runner.cancel()

        canceller = threading.Thread(target=cancel_when_written, daemon=True)
        canceller.start()
        result = runner.run(python_child(script) + [str(scratch)])
        canceller.join(timeout=2.0)
        committed = False
        if not result.problem:
            os.replace(scratch, final)
            committed = True
        assert "interrupted" in result.problem
        assert committed is False
        assert not final.exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX inherited lock descriptors")
def test_real_lock_lease_outlives_a_killed_parent_until_last_writer_stops(tmp_path):
    import fcntl

    lock_path = tmp_path / "day.lock"
    pid_file = tmp_path / "child.pid"
    day_file = tmp_path / "day-file.txt"
    parent_script = (
        "import fcntl, os, sys\n"
        "from core import termux_media\n"
        "lock_path, pid_file, day_file = sys.argv[1:4]\n"
        "fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)\n"
        "fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "class Lease:\n"
        "    def child_fds(self):\n"
        "        return (fd,)\n"
        "    def release(self):\n"
        "        os.close(fd)\n"
        "child = (\n"
        "    'import os, pathlib, sys, time\\n'\n"
        "    'pathlib.Path(sys.argv[1]).write_text(str(os.getpid()))\\n'\n"
        "    'while True:\\n'\n"
        "    '    with open(sys.argv[2], \"a\") as handle:\\n'\n"
        "    '        handle.write(\"x\"); handle.flush(); os.fsync(handle.fileno())\\n'\n"
        "    '    time.sleep(0.05)\\n'\n"
        ")\n"
        "runner = termux_media.OwnedToolRunner()\n"
        "runner.run([sys.executable, '-c', child, pid_file, day_file], lease=Lease(),\n"
        "           deadline_seconds=30)\n"
    )
    parent = subprocess.Popen(
        [sys.executable, "-c", parent_script, str(lock_path), str(pid_file), str(day_file)],
        cwd=str(ROOT),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    child_pid = None
    try:
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if pid_file.exists():
                child_pid = int(pid_file.read_text())
                if day_file.exists() and day_file.stat().st_size > 0:
                    break
            time.sleep(0.05)
        assert child_pid is not None
        parent.kill()
        parent.wait(timeout=5)
        before = day_file.stat().st_size
        time.sleep(0.25)
        assert day_file.stat().st_size > before

        contender = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(contender)

        os.kill(child_pid, 9)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        contender = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(contender)
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait(timeout=5)
        if child_pid is not None:
            try:
                os.kill(child_pid, 9)
            except ProcessLookupError:
                pass


class TestOwnedStop:
    def test_cancellation_terminates_allows_grace_then_kills_and_reaps_only_owned(self):
        control = FakeControl()
        control.ignore_terminate = True
        runner = termux_media.OwnedToolRunner(
            control=control,
            deadlines=_deadlines(
                short_probe_seconds=5.0,
                terminate_grace_seconds=0.15,
            ),
        )

        import threading

        def cancel_soon():
            while not control.spawned:
                time.sleep(0.01)
            time.sleep(0.05)
            runner.cancel()

        canceller = threading.Thread(target=cancel_soon, daemon=True)
        canceller.start()
        result = runner.run(["ffmpeg", "-f", "lavfi", "-i", "color=c=black:s=16x16", "-f", "null", "-"])
        canceller.join(timeout=1.0)
        assert "interrupted" in result.problem
        kinds = [call[0] for call in control.calls]
        assert kinds[0] == "spawn"
        assert "terminate" in kinds
        assert kinds.index("terminate") < kinds.index("kill")
        assert control.spawned[0][2].returncode == -9

    def test_cancel_before_start_stops_new_work(self):
        control = FakeControl()
        runner = termux_media.OwnedToolRunner(control=control)
        runner.cancel()
        result = runner.run(["ffmpeg", "-version"])
        assert "interrupted" in result.problem
        assert control.calls == []

    def test_generated_child_cancelled_leaves_unrelated_process_alone(self):
        unrelated = subprocess.Popen(
            python_child("import time; time.sleep(30)"),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            runner = termux_media.OwnedToolRunner(
                deadlines=_deadlines(terminate_grace_seconds=0.5)
            )
            import threading

            timer = threading.Timer(0.15, runner.cancel)
            timer.start()
            result = runner.run(python_child("import time; time.sleep(30)"))
            timer.cancel()
            assert "interrupted" in result.problem
            time.sleep(0.05)
            assert unrelated.poll() is None
        finally:
            unrelated.terminate()
            try:
                unrelated.wait(timeout=5)
            except subprocess.TimeoutExpired:
                unrelated.kill()
                unrelated.wait(timeout=5)

    def test_keyboard_interrupt_stops_the_owned_group_and_reports_cancelled(self):
        import _thread
        import threading

        control = FakeControl()
        runner = termux_media.OwnedToolRunner(
            control=control,
            deadlines=_deadlines(terminate_grace_seconds=0.1),
        )

        def interrupt_soon():
            while not control.spawned:
                time.sleep(0.01)
            time.sleep(0.05)
            _thread.interrupt_main()

        interrupter = threading.Thread(target=interrupt_soon, daemon=True)
        interrupter.start()
        result = runner.run(["ffmpeg", "-version"])
        interrupter.join(timeout=1.0)
        assert "interrupted" in result.problem
        assert any(call[0] == "terminate" for call in control.calls)

