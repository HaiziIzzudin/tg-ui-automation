"""Android media tool execution seam with an inherited folder lock lease.

:class:`OwnedToolRunner` starts each native tool without a shell, with closed
stdin, bounded output, its own process group and separate starting deadlines.
It consumes the storage lock contract: a lease may expose ``child_fds()`` to
give the open descriptors every child must inherit so the lock stays held
while an old writer can still access the Day Folder.  The runner never releases
the lease; the caller releases it only after every owned tool has stopped.
"""

import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional, Protocol, Sequence, Tuple, runtime_checkable

from . import bounded_capture
from . import termux_process
from .termux_process import Deadlines, ProcessControl
from .termux_storage import FolderLease
from .tool_watchdog import reported_seconds


@dataclass(frozen=True)
class ToolReadiness:
    ready: bool
    lines: Tuple[str, ...]
    problem: str = ""
    toolchain: Any = None


@dataclass(frozen=True)
class ToolResult:
    return_code: int
    output: str = ""
    problem: str = ""
    facts: Any = None
    stats: Any = None
    feed_complete: bool = True
    read_error: str = ""
    diagnostic_truncated: bool = False


class ToolUnavailable(RuntimeError):
    """The Android tool execution handler has not been supplied yet."""


@runtime_checkable
class ToolRunner(Protocol):
    def prove_ready(self, settings, *, lease: Optional[FolderLease] = None) -> ToolReadiness:
        """Prove the selected tools with bounded generated checks."""

    def run(
        self,
        command: Sequence[str],
        *,
        lease: Optional[FolderLease] = None,
        deadline_seconds: Optional[float] = None,
        watch_progress: bool = False,
        reducer: Any = None,
    ) -> ToolResult:
        """Run one owned tool invocation while the folder lease stays held."""


@runtime_checkable
class InheritableFolderLease(FolderLease, Protocol):
    """A folder lease that children must inherit to stay excluded."""

    def child_fds(self) -> Sequence[int]:
        """Return the open descriptors every owned child must inherit."""


def lease_child_fds(lease) -> Tuple[int, ...]:
    """Return descriptors a lease requires owned children to inherit."""
    if lease is None:
        return ()
    child_fds = getattr(lease, "child_fds", None)
    if child_fds is None:
        child_fds = getattr(lease, "inheritable_fds", None)
    if child_fds is None:
        return ()
    descriptors = tuple(int(fd) for fd in child_fds())
    if any(fd < 0 for fd in descriptors):
        raise ValueError("a lease descriptor cannot be negative")
    return descriptors


UNAVAILABLE_TOOL_LINE = (
    "Media tools: not checked yet; Android tool checks are not available yet."
)
UNAVAILABLE_TOOL_PROBLEM = (
    "the media tools are not ready (see the lines above); nothing was changed"
)

TOOL_LAUNCH_FAILED_PROBLEM = (
    "the media tool could not be started, so nothing was finished and "
    "everything is where it was"
)
TOOL_TIMED_OUT_PROBLEM = (
    "the media tool did not finish in time, so it was stopped; nothing was "
    "finished and everything is where it was"
)
TOOL_CANCELLED_PROBLEM = (
    "the cleanup was interrupted, so the media tool was stopped; nothing was "
    "finished and everything is where it was"
)


class _RunState:
    """Fixed-size shared state between the drain worker and control loop."""

    def __init__(self) -> None:
        self.condition = threading.Condition()
        self.progress_seconds: Optional[float] = None
        self.progress_generation = 0
        self.done = False
        self.feed_complete = True
        self.read_error = ""

    def offer_progress(self, seconds: float) -> None:
        with self.condition:
            if self.progress_seconds is None or seconds > self.progress_seconds:
                self.progress_seconds = seconds
                self.progress_generation += 1
                self.condition.notify_all()

    def finish(self, feed_complete: bool, read_error: str) -> None:
        with self.condition:
            self.feed_complete = feed_complete
            self.read_error = read_error
            self.done = True
            self.condition.notify_all()


class _ProgressTap:
    def __init__(self, state: _RunState, purpose: Any = None) -> None:
        self._state = state
        self._purpose = purpose

    def stream(self, text: str) -> None:
        if self._purpose is not None:
            hook = getattr(self._purpose, "stream", None)
            if hook is not None:
                hook(text)

    def record(self, text: str, truncated: bool) -> None:
        if self._purpose is not None:
            self._purpose.record(text, truncated)
        if truncated:
            return
        reported = reported_seconds(text)
        if reported is not None:
            self._state.offer_progress(reported)

    def facts(self):
        if self._purpose is not None:
            getter = getattr(self._purpose, "facts", None)
            if getter is not None:
                return getter()
        return None

    def retained_bytes(self) -> int:
        extra = 0
        if self._purpose is not None:
            estimator = getattr(self._purpose, "retained_bytes", None)
            if callable(estimator):
                try:
                    extra = max(0, int(estimator()))
                except Exception:
                    extra = 0
        return 128 + extra


class OwnedToolRunner:
    def __init__(
        self,
        *,
        control: Optional[ProcessControl] = None,
        deadlines: Optional[Deadlines] = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        cancel_event: Optional[threading.Event] = None,
    ) -> None:
        self._control = control if control is not None else termux_process.default_process_control()
        self._deadlines = deadlines if deadlines is not None else Deadlines()
        self._clock = clock
        self._sleep = sleep
        self._cancel_event = cancel_event or threading.Event()

    def cancel(self) -> None:
        self._cancel_event.set()

    def prove_ready(self, settings, *, lease: Optional[FolderLease] = None) -> ToolReadiness:
        from . import termux_toolchain

        proven = termux_toolchain.prove_readiness(
            settings.ffmpeg_path,
            runner=self,
            lease=lease,
        )
        return ToolReadiness(
            ready=proven.ready,
            lines=proven.lines,
            problem=proven.problem,
            toolchain=proven.toolchain,
        )

    def _result(
        self, process, collector, state, problem: str, return_code=None
    ) -> ToolResult:
        code = self._return_code(process) if return_code is None else int(return_code)
        purpose = getattr(collector, "_reducer", None)
        facts = purpose.facts() if purpose is not None else None
        return ToolResult(
            return_code=code,
            output=collector.diagnostic,
            problem=problem,
            facts=facts,
            stats=collector.stats,
            feed_complete=bool(state.feed_complete),
            read_error=state.read_error,
            diagnostic_truncated=collector.diagnostic_truncated,
        )

    def _stop(self, process, stream, worker) -> None:
        termux_process.stop_owned_group(
            self._control,
            process,
            stream,
            worker,
            grace_seconds=self._deadlines.terminate_grace_seconds,
            clock=self._clock,
            sleep=self._sleep,
            poll_seconds=self._deadlines.poll_seconds,
            reader_join_seconds=self._deadlines.reader_join_seconds,
        )

    def _return_code(self, process) -> int:
        code = getattr(process, "returncode", None)
        return int(code) if isinstance(code, int) else -1

    def run(
        self,
        command: Sequence[str],
        *,
        lease: Optional[FolderLease] = None,
        deadline_seconds: Optional[float] = None,
        watch_progress: bool = False,
        reducer: Any = None,
    ) -> ToolResult:
        command_list = list(command or ())
        if not command_list:
            return ToolResult(
                return_code=-1,
                output="",
                problem=TOOL_LAUNCH_FAILED_PROBLEM,
            )
        from .termux_toolchain import validate_media_command

        validate_media_command(
            command_list,
            allowed_concat_root=getattr(lease, "folder", None),
        )
        if self._cancel_event.is_set():
            return ToolResult(
                return_code=-1, output="", problem=TOOL_CANCELLED_PROBLEM
            )
        prepared = (
            termux_process.progress_command(command_list)
            if watch_progress
            else command_list
        )
        try:
            pass_fds = lease_child_fds(lease)
            process = self._control.spawn(prepared, pass_fds=pass_fds)
        except Exception as error:
            detail = bounded_capture.bounded_text(str(error))
            return ToolResult(
                return_code=-1,
                output="",
                problem=f"{TOOL_LAUNCH_FAILED_PROBLEM} ({detail})",
            )
        stream = getattr(process, "stdout", None)
        state = _RunState()
        collector = bounded_capture.BoundedCollector(
            reducer=_ProgressTap(state, reducer)
        )
        chunk_size = max(1, bounded_capture.MAX_CHUNK_BYTES)

        def drain() -> None:
            feed_complete = True
            read_error = ""
            try:
                if stream is not None:
                    while True:
                        chunk = bounded_capture.read_chunk(stream, chunk_size)
                        if not chunk:
                            break
                        if isinstance(chunk, str):
                            chunk = chunk.encode("utf-8", errors="replace")
                        collector.feed(chunk)
            except Exception as error:
                feed_complete = False
                read_error = bounded_capture.bounded_text(str(error))
            try:
                collector.finish(complete=feed_complete)
            except Exception as error:
                if feed_complete:
                    feed_complete = False
                    read_error = bounded_capture.bounded_text(str(error))
            state.finish(feed_complete, read_error)

        worker = threading.Thread(
            target=drain, daemon=True, name="termux-tool-drain"
        )
        worker.start()
        start = self._clock()
        last_seen_generation = 0
        last_advance: Optional[float] = None
        stop_problem = ""
        explicit_limit: Optional[float] = None
        if not watch_progress:
            explicit_limit = (
                self._deadlines.short_probe_seconds
                if deadline_seconds is None
                else max(0.0, float(deadline_seconds))
            )
        try:
            while True:
                if self._cancel_event.is_set():
                    stop_problem = TOOL_CANCELLED_PROBLEM
                    break
                with state.condition:
                    if (
                        not state.done
                        and state.progress_generation == last_seen_generation
                    ):
                        state.condition.wait(
                            timeout=self._deadlines.poll_seconds
                        )
                    done = state.done
                    generation = state.progress_generation
                if done:
                    break
                now = self._clock()
                if watch_progress:
                    if generation != last_seen_generation:
                        last_seen_generation = generation
                        last_advance = now
                    if last_advance is None:
                        if (
                            now - start
                            >= self._deadlines.first_progress_seconds
                        ):
                            stop_problem = TOOL_TIMED_OUT_PROBLEM
                            break
                    elif (
                        now - last_advance
                        >= self._deadlines.last_progress_seconds
                    ):
                        stop_problem = TOOL_TIMED_OUT_PROBLEM
                        break
                elif explicit_limit is not None and now - start >= explicit_limit:
                    stop_problem = TOOL_TIMED_OUT_PROBLEM
                    break
            if stop_problem:
                self._stop(process, stream, worker)
                return self._result(process, collector, state, stop_problem)
            termux_process.join_reader(worker, self._deadlines.reader_join_seconds)
            bounded_capture.close_stream(stream)
            try:
                return_code = self._control.wait(
                    process, self._deadlines.terminate_grace_seconds
                )
            except subprocess.TimeoutExpired:
                self._stop(process, stream, worker)
                return self._result(
                    process, collector, state, TOOL_TIMED_OUT_PROBLEM
                )
            return self._result(process, collector, state, "", return_code)
        except KeyboardInterrupt:
            self._cancel_event.set()
            self._stop(process, stream, worker)
            return self._result(process, collector, state, TOOL_CANCELLED_PROBLEM)
        except BaseException:
            self._stop(process, stream, worker)
            raise


class UnavailableToolRunner:
    def prove_ready(self, settings, *, lease: Optional[FolderLease] = None) -> ToolReadiness:
        return ToolReadiness(
            ready=False,
            lines=(UNAVAILABLE_TOOL_LINE,),
            problem=UNAVAILABLE_TOOL_PROBLEM,
        )

    def run(
        self,
        command: Sequence[str],
        *,
        lease: Optional[FolderLease] = None,
        deadline_seconds: Optional[float] = None,
        watch_progress: bool = False,
        reducer: Any = None,
    ) -> ToolResult:
        raise ToolUnavailable(
            "Android media tool execution is not available yet."
        )


def default_tool_runner() -> ToolRunner:
    return OwnedToolRunner()


def owned_tool_runner() -> ToolRunner:
    return OwnedToolRunner()
