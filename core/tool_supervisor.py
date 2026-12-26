"""Owned lifetime for every child tool one cleanup run starts.

A cleanup run launches ffmpeg, the index-rebuild program and short probes as
child processes.  Killing the supervising Python program on Windows does not
end those children on its own, so a dead cleanup could leave a tool writing
files a new run may sweep or take over.  This module keeps every child in one
Windows job object with "kill the members when the last handle closes": when
the cleanup program exits for any reason, including a hard kill, Windows ends
all of its tools and their descendants.

``ToolSupervisor.spawn`` is the one spawn boundary the cleanup engine uses.  On
a cooperative stop, ``shutdown_and_confirm`` refuses new launches, ends every
live tool (and its descendants), reaps the tracked handles and proves the exact
captured process identities are gone.  When that proof is unavailable the
answer is False, never a guess.
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import threading
import time
from typing import Callable, List, Optional, Sequence, Tuple

try:
    import psutil  # noqa: F401 - the identity helpers use it through handoff
except Exception:  # pragma: no cover - Windows dependency
    psutil = None

_IS_WINDOWS = sys.platform == "win32"
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_TERMINATE = 0x0001
_CREATE_SUSPENDED = 0x00000004
_TH32CS_SNAPTHREAD = 0x00000004
_THREAD_SUSPEND_RESUME = 0x0002


class _ThreadEntry32(ctypes.Structure):
    _fields_ = [
        ("dwSize", ctypes.c_uint32),
        ("cntUsage", ctypes.c_uint32),
        ("th32ThreadID", ctypes.c_uint32),
        ("th32OwnerProcessID", ctypes.c_uint32),
        ("tpBasePri", ctypes.c_long),
        ("tpDeltaPri", ctypes.c_long),
        ("dwFlags", ctypes.c_uint32),
    ]


class _JobBasicLimitInformation(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _JobIoCounters(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JobExtendedLimitInformation(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JobBasicLimitInformation),
        ("IoInfo", _JobIoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _last_error_words() -> str:
    code = ctypes.get_last_error()
    return ctypes.WinError(code).strerror or f"error {code}"


class _KillOnCloseJob:
    """One Windows job object that ends all assigned processes when closed."""

    def __init__(self, kernel32, handle):
        self._kernel32 = kernel32
        self._handle = handle
        self._closed = False

    def place(self, pid: int) -> None:
        process = self._kernel32.OpenProcess(
            _PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, int(pid)
        )
        if not process:
            raise OSError(_last_error_words())
        try:
            if not self._kernel32.AssignProcessToJobObject(self._handle, process):
                raise OSError(_last_error_words())
        finally:
            self._kernel32.CloseHandle(process)

    def terminate(self) -> None:
        if self._closed:
            return
        try:
            self._kernel32.TerminateJobObject(self._handle, 1)
        except Exception:
            pass

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._kernel32.CloseHandle(self._handle)
        except Exception:
            pass


def _resume_process_threads(pid: int) -> None:
    """Resume every thread of a freshly created suspended Windows process."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    kernel32.CreateToolhelp32Snapshot.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
    kernel32.Thread32First.argtypes = [ctypes.c_void_p, ctypes.POINTER(_ThreadEntry32)]
    kernel32.Thread32Next.argtypes = [ctypes.c_void_p, ctypes.POINTER(_ThreadEntry32)]
    kernel32.OpenThread.restype = ctypes.c_void_p
    kernel32.OpenThread.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel32.ResumeThread.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    snapshot = kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPTHREAD, 0)
    if not snapshot or snapshot == ctypes.c_void_p(-1).value:
        raise OSError(_last_error_words())
    entry = _ThreadEntry32()
    entry.dwSize = ctypes.sizeof(_ThreadEntry32)
    resumed = 0
    try:
        found = kernel32.Thread32First(snapshot, ctypes.byref(entry))
        while found:
            if int(entry.th32OwnerProcessID) == int(pid):
                thread = kernel32.OpenThread(
                    _THREAD_SUSPEND_RESUME, False, int(entry.th32ThreadID)
                )
                if not thread:
                    raise OSError(_last_error_words())
                try:
                    previous = kernel32.ResumeThread(thread)
                    if previous == 0xFFFFFFFF:
                        raise OSError(_last_error_words())
                    resumed += 1
                finally:
                    kernel32.CloseHandle(thread)
            found = kernel32.Thread32Next(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    if not resumed:
        raise OSError("the new tool process had no suspended thread to resume")


def _create_kill_on_close_job() -> _KillOnCloseJob:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel32.CreateJobObjectW(None, None)
    if not handle:
        raise OSError(_last_error_words())
    limits = _JobExtendedLimitInformation()
    limits.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not kernel32.SetInformationJobObject(
        handle,
        _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
        ctypes.byref(limits),
        ctypes.sizeof(limits),
    ):
        error = OSError(_last_error_words())
        kernel32.CloseHandle(handle)
        raise error
    return _KillOnCloseJob(kernel32, handle)


class ToolSupervisor:
    """Spawn every cleanup tool inside one kill-on-close Windows job."""

    def __init__(
        self,
        *,
        job_factory: Optional[Callable[[], _KillOnCloseJob]] = None,
        wait_seconds: float = 5.0,
        clock: Optional[Callable[[], float]] = None,
        sleep: Optional[Callable[[float], None]] = None,
    ) -> None:
        self._lock = threading.RLock()
        self._processes: List[subprocess.Popen] = []
        self._stopping = False
        self._shutdown_confirmed = False
        self._shutdown_reason = ""
        self._wait_seconds = max(0.0, float(wait_seconds))
        self._clock = clock or time.monotonic
        self._sleep = sleep or time.sleep
        self._job_error = ""
        self._job_factory = job_factory or _create_kill_on_close_job
        self._job = None
        if not _IS_WINDOWS:  # pragma: no cover - Windows-only program
            self._job_error = "only Windows supports the tool job object"

    @property
    def job_error(self) -> str:
        return self._job_error

    def _ensure_job(self) -> None:
        if self._job is not None:
            return
        if not _IS_WINDOWS:
            return
        try:
            self._job = self._job_factory()
            self._job_error = ""
        except Exception as error:
            self._job = None
            self._job_error = str(error)
            raise OSError(
                "the tool lifetime job could not be created"
                + (f" ({self._job_error})" if self._job_error else "")
            ) from error

    @property
    def stopping(self) -> bool:
        with self._lock:
            return self._stopping

    def spawn(
        self,
        command: Sequence[str],
        *,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        creationflags: Optional[int] = None,
    ) -> subprocess.Popen:
        """Start one tracked tool, or refuse when the run is stopping."""
        with self._lock:
            if self._stopping:
                raise OSError("the cleanup is stopping, so no new tool may start")
            if _IS_WINDOWS and self._job is None:
                self._ensure_job()
            flags = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0)
                if creationflags is None
                else creationflags
            )
            hold_suspended = _IS_WINDOWS and self._job is not None
            if hold_suspended:
                flags |= _CREATE_SUSPENDED
            process = subprocess.Popen(
                list(command),
                stdin=stdin,
                stdout=stdout,
                stderr=stderr,
                creationflags=flags,
            )
            try:
                if self._job is not None:
                    self._job.place(process.pid)
                if hold_suspended:
                    _resume_process_threads(process.pid)
            except Exception as error:
                try:
                    process.kill()
                except Exception:
                    pass
                try:
                    process.wait(timeout=2.0)
                except Exception:
                    pass
                raise OSError(
                    f"the tool could not be put under owned lifetime control ({error})"
                ) from error
            self._processes.append(process)
            return process

    def live_processes(self) -> List[subprocess.Popen]:
        with self._lock:
            self._processes = [
                process
                for process in self._processes
                if _poll(process) is None
            ]
            return list(self._processes)

    def has_live_children(self) -> bool:
        return bool(self.live_processes())

    def _capture_identities(self, processes: Sequence[subprocess.Popen]):
        from . import handoff

        captured = []
        problems = []
        for process in processes:
            identity = handoff.identity_for_handle(process)
            if identity.pid is not None:
                captured.append(identity)
            descendants, problem = handoff.descendant_identities(
                getattr(process, "pid", None)
            )
            if descendants is None:
                problems.append(problem)
                continue
            captured.extend(descendants)
        return captured, problems

    def _end_process(self, process, deadline: float) -> None:
        if _poll(process) is not None:
            return
        try:
            process.terminate()
        except Exception:
            pass
        remaining = max(0.0, min(1.0, deadline - self._clock()))
        try:
            process.wait(timeout=remaining)
            return
        except Exception:
            pass
        try:
            process.kill()
        except Exception:
            pass
        try:
            process.wait(timeout=max(0.1, deadline - self._clock()))
        except Exception:
            pass

    def shutdown_and_confirm(self) -> Tuple[bool, str]:
        """Stop every owned tool and prove its exact processes are gone."""
        with self._lock:
            self._stopping = True
            processes = [
                process
                for process in self._processes
                if _poll(process) is None
            ]
        from . import handoff

        captured, problems = self._capture_identities(processes)
        deadline = self._clock() + self._wait_seconds
        if self._job is not None:
            self._job.terminate()
        for process in processes:
            self._end_process(process, deadline)
        # Closing the job after termination also ends any unlisted grandchild.
        if self._job is not None:
            self._job.close()
            self._job = None
        verify_deadline = self._clock() + max(
            0.5, min(self._wait_seconds, 2.0)
        )
        while True:
            ok, reason = handoff.verify_identities_gone(captured)
            if ok:
                break
            if self._clock() >= verify_deadline:
                with self._lock:
                    self._shutdown_confirmed = False
                    self._shutdown_reason = (
                        f"an owned tool could not be confirmed gone: {reason}"
                    )
                return False, self._shutdown_reason
            self._sleep(0.05)
        if problems:
            with self._lock:
                self._shutdown_confirmed = False
                self._shutdown_reason = (
                    f"an owned tool's descendants could not be checked: "
                    f"{problems[0]}"
                )
            return False, self._shutdown_reason
        still_live = [
            process
            for process in processes
            if _poll(process) is None
        ]
        if still_live:
            with self._lock:
                self._shutdown_confirmed = False
                self._shutdown_reason = (
                    "an owned tool process is still running after the stop"
                )
            return False, self._shutdown_reason
        with self._lock:
            self._processes = []
            self._shutdown_confirmed = True
            self._shutdown_reason = ""
        return True, ""


def _poll(process) -> Optional[int]:
    try:
        return process.poll()
    except Exception:
        return None
