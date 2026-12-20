"""Owned child-process seams for Android media tools.

Every tool invocation runs as its own process group with no shell, closed
stdin, merged stdout/stderr and bounded capture.  POSIX process-group control
is isolated behind :class:`ProcessControl` so it can be replaced in tests on a
non-POSIX development machine, while the real POSIX implementation signals
only the group it started.  The Windows control exists only so generated-child
tests run locally; the Windows cleanup path keeps using its own existing
runner.
"""

import os
import signal
import subprocess
import time
from dataclasses import dataclass
from typing import Callable, Optional, Sequence, Tuple

from . import bounded_capture
from . import clip_normalizer
from .tool_watchdog import reported_seconds


LONG_JOB_SECONDS = 600.0


@dataclass(frozen=True)
class Deadlines:
    """The locked starting values for owned media work."""

    short_probe_seconds: float = 120.0
    first_progress_seconds: float = 300.0
    last_progress_seconds: float = 120.0
    terminate_grace_seconds: float = 5.0
    poll_seconds: float = 0.05
    reader_join_seconds: float = 2.0
    long_job_seconds: float = LONG_JOB_SECONDS


class ProcessControl:
    """Start and stop one owned tool process group."""

    def spawn(self, command: Sequence[str], *, pass_fds: Sequence[int] = ()):
        raise NotImplementedError

    def terminate_group(self, process) -> None:
        raise NotImplementedError

    def kill_group(self, process) -> None:
        raise NotImplementedError

    def group_alive(self, process) -> bool:
        raise NotImplementedError

    def wait(self, process, timeout: float) -> int:
        raise NotImplementedError


class PosixProcessControl(ProcessControl):
    """POSIX session/process-group owner used on Android Termux."""

    def spawn(self, command: Sequence[str], *, pass_fds: Sequence[int] = ()):
        return subprocess.Popen(
            list(command),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            shell=False,
            close_fds=True,
            pass_fds=tuple(pass_fds),
            start_new_session=True,
        )

    def _signal_group(self, process, signum: int) -> None:
        pid = getattr(process, "pid", None)
        if not pid:
            return
        try:
            os.killpg(pid, signum)
        except (ProcessLookupError, PermissionError):
            pass

    def terminate_group(self, process) -> None:
        self._signal_group(process, signal.SIGTERM)

    def kill_group(self, process) -> None:
        self._signal_group(process, signal.SIGKILL)

    def group_alive(self, process) -> bool:
        pid = getattr(process, "pid", None)
        if not pid:
            return False
        try:
            os.killpg(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def wait(self, process, timeout: float) -> int:
        return process.wait(timeout=timeout)


class WindowsProcessControl(ProcessControl):
    """Local generated-child control for development on Windows."""

    def spawn(self, command: Sequence[str], *, pass_fds: Sequence[int] = ()):
        # Inherited lease descriptors are a POSIX guarantee.  On the Windows
        # development host the real folder lock is already held by this process;
        # the child is only a simulation tool, so the descriptors are ignored.
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
        return subprocess.Popen(
            list(command),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            shell=False,
            close_fds=True,
            creationflags=creationflags,
        )

    def terminate_group(self, process) -> None:
        try:
            process.terminate()
        except OSError:
            pass

    def kill_group(self, process) -> None:
        try:
            process.kill()
        except OSError:
            pass

    def group_alive(self, process) -> bool:
        return process.poll() is None

    def wait(self, process, timeout: float) -> int:
        return process.wait(timeout=timeout)


def default_process_control() -> ProcessControl:
    if os.name == "posix":
        return PosixProcessControl()
    return WindowsProcessControl()


def progress_command(command: Sequence[str]) -> list:
    """Ask for the tool's progress report through the one command builder."""
    return clip_normalizer.with_progress_report(command)


def stop_owned_group(
    control: ProcessControl,
    process,
    stream,
    worker,
    *,
    grace_seconds: float,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    poll_seconds: float = 0.05,
    reader_join_seconds: float = 2.0,
) -> None:
    """Terminate one owned group, allow the grace, kill and reap if needed."""
    control.terminate_group(process)
    deadline = clock() + max(0.0, grace_seconds)
    while control.group_alive(process):
        remaining = deadline - clock()
        if remaining <= 0:
            break
        try:
            control.wait(process, min(poll_seconds, remaining))
        except subprocess.TimeoutExpired:
            pass
        except Exception:
            break
        if not control.group_alive(process):
            break
        pause = min(poll_seconds, max(0.0, deadline - clock()))
        if pause > 0:
            sleep(pause)
    if control.group_alive(process):
        control.kill_group(process)
        try:
            control.wait(process, max(0.0, grace_seconds))
        except subprocess.TimeoutExpired:
            pass
        except Exception:
            pass
    else:
        try:
            control.wait(process, 0.0)
        except Exception:
            pass
    bounded_capture.close_stream(stream)
    join_reader(worker, reader_join_seconds)


def join_reader(worker, timeout: float = 2.0) -> None:
    if worker is None:
        return
    try:
        worker.join(timeout=timeout)
    except Exception:
        pass
