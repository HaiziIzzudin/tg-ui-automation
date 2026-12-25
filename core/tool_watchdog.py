"""Watching one long video-tool run for the silence that means it has died.

The tool prints its own progress while it works: ``out_time_us=`` moves forward
with every picture it writes. That is the heartbeat this module listens to. A
run whose reported time keeps advancing is left alone, however slow it is; a run
that reported time once and then reports no new time for
:data:`WATCHDOG_WINDOW_SECONDS` is stopped, because a run that has stopped writing
will never write again.

The window only starts at the run's first heartbeat. A program that prints no
progress line at all — the index-rebuild program is one — is never measured for
silence and never stopped: silence is the absence of *new* reported time after
the run said it was working, not the absence of any report.

The window, the clock, the wait for the next line and the act of stopping the
process are all parameters, so a test can prove both answers without waiting a
second or starting a tool.

The default process boundary drains bytes in fixed chunks in a worker thread,
feeding one bounded collector/reducer. The control loop only reads a fixed-size
progress snapshot and a fixed-size terminal result, so a slow gate tick never
slows draining and no print queue can grow behind the watchdog.
"""
import subprocess
import threading
import time
from typing import Any, Callable, Optional, Sequence

from . import bounded_capture
from . import clip_normalizer


# The locked window: two minutes without new reported time.
WATCHDOG_WINDOW_SECONDS = 120.0

# How long one wait for the next line may take before the clock is read again.
WATCHDOG_POLL_SECONDS = 0.25

# How long cleanup waits for a stopped child or its reader to finish.
CLEANUP_WAIT_SECONDS = 5.0
READER_JOIN_SECONDS = 2.0

# The one sentence a stopped run reports. It is a machine fault, never a verdict
# on a Clip: nothing was finished, and every file is exactly where it was found.
TOOL_WENT_SILENT_SENTENCE = (
    "the video tool stopped writing, so it was stopped; nothing was finished "
    "and everything is where it was"
)


class ToolWentSilent(Exception):
    """Raised when a watched tool run stopped reporting and had to be stopped.

    The caller treats it as a machine fault: the person's day is unfinished, no
    verdict about any Clip's bytes is recorded, and a later run may try again.
    """

    def __init__(
        self, sentence: str = TOOL_WENT_SILENT_SENTENCE, output: str = ""
    ) -> None:
        super().__init__(sentence)
        self.sentence = sentence
        # What the run had printed when it was stopped; bounded and marked when
        # the real output was longer, for the log only.
        self.output = bounded_capture.bounded_text(output) if output else ""


# What a read of the process's output can answer beside a line.
IDLE = object()
ENDED = object()


def _window_expired(
    *,
    now: float,
    last_advance: Optional[float],
    started: Optional[float],
    window_seconds: float,
    expect_progress: bool,
) -> bool:
    """Return True when the silence window has passed without new progress.

    The advancing progress rule governs once any valid update arrived. Before
    that, only a job that explicitly promised progress is measured from launch.
    """
    if last_advance is not None:
        return now - last_advance >= window_seconds
    if expect_progress and started is not None:
        return now - started >= window_seconds
    return False


def reported_seconds(text: str) -> Optional[float]:
    """Return the time a progress report names, or ``None`` for any other text.

    Only the tool's own progress report counts as a heartbeat: log lines, and a
    report that says ``N/A``, prove nothing about how far the work has come. A
    chunk holding several lines is read whole, with the last report winning,
    because the tool repeats its report while it works.
    """
    found: Optional[float] = None
    for line in text.splitlines():
        key, separator, value = line.partition("=")
        if not separator:
            continue
        key = key.strip()
        value = value.strip()
        # Both keys carry microseconds: the tool's own ``out_time_ms`` field is
        # measured in microseconds despite its name.
        if key in ("out_time_us", "out_time_ms") and value.isdigit():
            found = int(value) / 1_000_000
    return found


def reported_frames(text: str) -> Optional[int]:
    """Return the frame number a progress report names, or ``None``.

    ffmpeg's progress report can print ``out_time_us=N/A`` while the encoder or
    muxer is still warming up, even though its ``frame=`` counter is already
    advancing. A moving frame counter is still the tool's own proof of work.
    """
    found: Optional[int] = None
    for line in text.splitlines():
        key, separator, value = line.partition("=")
        if not separator:
            continue
        if key.strip() == "frame":
            number = value.strip()
            if number.isdigit():
                found = int(number)
    return found


def _advanced_progress(
    text: str,
    last_seconds: Optional[float],
    last_frames: Optional[int],
) -> tuple:
    """Return updated progress marks and whether either one moved forward."""
    advanced = False
    seconds = reported_seconds(text)
    if seconds is not None and (last_seconds is None or seconds > last_seconds):
        last_seconds = seconds
        advanced = True
    frames = reported_frames(text)
    if frames is not None and (last_frames is None or frames > last_frames):
        last_frames = frames
        advanced = True
    return last_seconds, last_frames, advanced


def watch_progress(
    read_event: Callable,
    *,
    window_seconds: float = WATCHDOG_WINDOW_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    poll_seconds: float = WATCHDOG_POLL_SECONDS,
    stop: Callable[[], None] = lambda: None,
    tick: Optional[Callable[[], None]] = None,
    expect_progress: bool = False,
) -> str:
    """Read one run's output until it ends or falls silent, and return it.

    ``read_event`` answers the next line, :data:`IDLE` when nothing arrived
    before the poll ran out, or :data:`ENDED` when the run closed its output.

    The reported time only ever counts forward. A report that repeats the time
    already seen, or prints none at all, is silence; a report that moves is the
    run still working, and it resets the window. When ``expect_progress`` is
    true the window starts at launch and the first valid progress must arrive
    before it expires; a job that promises progress but never gives a valid
    first update is a fault, not a slow success. Once valid progress arrives,
    the advancing-progress rule governs. When ``expect_progress`` is false the
    window is not measured before the first heartbeat, so a program that never
    reports progress is never stopped. When the window has passed with no new
    time, ``stop`` is called, :class:`ToolWentSilent` is raised, and the bounded
    output read so far rides on the exception for the log.
    """
    collector = bounded_capture.BoundedCollector()
    last_time: Optional[float] = None
    last_frames: Optional[int] = None
    # The window only starts at the first heartbeat unless the job promises
    # progress. A run that never reports a progress line is not measured for
    # silence at all when progress was not promised: silence is the *absence of
    # new reported time* after the run said it was working, never the absence
    # of any report, because a program that prints none is not by that fact dead.
    last_advance: Optional[float] = None
    started = clock() if expect_progress else None

    while True:
        if tick is not None:
            tick()
        event = read_event(poll_seconds)
        if event is ENDED:
            # A run that ended said everything it had to say; a short run is a
            # result, never a silence.
            return collector.diagnostic
        if event is not IDLE:
            if isinstance(event, bytes):
                text = event.decode("utf-8", errors="replace")
            else:
                text = event
            collector.feed(text.encode("utf-8", errors="replace"))
            last_time, last_frames, advanced = _advanced_progress(
                text, last_time, last_frames
            )
            if advanced:
                last_advance = clock()

        now = clock()
        expired = _window_expired(
            now=now,
            last_advance=last_advance,
            started=started,
            window_seconds=window_seconds,
            expect_progress=expect_progress,
        )
        if expired:
            stop()
            raise ToolWentSilent(output=collector.diagnostic)


def _start_process(command: Sequence[str]) -> subprocess.Popen:
    """Start one tool run with its output merged into one binary stream."""
    return subprocess.Popen(
        list(command),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _close_process_stream(process) -> None:
    """Close the pipe a run was read from, when it has one and still can."""
    bounded_capture.close_stream(getattr(process, "stdout", None))


def _reap_process(process, timeout: float = CLEANUP_WAIT_SECONDS) -> int:
    """Wait for a child within a bound, killing it if needed."""
    return bounded_capture.reap_process(process, timeout)


def _stop_child(process, stream) -> None:
    """Terminate/reap a child and close its reader with bounded waiting."""
    try:
        process.terminate()
    except Exception:
        pass
    _close_process_stream(process)
    if getattr(process, "stdout", None) is not stream and stream is not None:
        bounded_capture.close_stream(stream)
    _reap_process(process)


def _join_reader(worker: Optional[threading.Thread]) -> None:
    if worker is None:
        return
    try:
        worker.join(timeout=READER_JOIN_SECONDS)
    except Exception:
        pass


class _WatchState:
    """Fixed-size shared state between the drain worker and the control loop."""

    def __init__(self) -> None:
        self.condition = threading.Condition()
        self.progress_seconds: Optional[float] = None
        self.progress_frames: Optional[int] = None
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

    def offer_report(self, text: str) -> None:
        """Record a progress report when its time or frame counter moves."""
        with self.condition:
            self.progress_seconds, self.progress_frames, advanced = (
                _advanced_progress(
                    text, self.progress_seconds, self.progress_frames
                )
            )
            if advanced:
                self.progress_generation += 1
                self.condition.notify_all()

    def finish(self, feed_complete: bool, read_error: str) -> None:
        with self.condition:
            self.feed_complete = feed_complete
            self.read_error = read_error
            self.done = True
            self.condition.notify_all()


class _ProgressTapReducer:
    """Forwards records to the purpose reducer and publishes progress snapshots."""

    def __init__(self, inner: Any, state: _WatchState) -> None:
        self._inner = inner
        self._state = state

    def stream(self, text: str) -> None:
        stream = getattr(self._inner, "stream", None)
        if stream is not None:
            stream(text)

    def record(self, text: str, truncated: bool) -> None:
        record = getattr(self._inner, "record", None)
        if record is not None:
            record(text, truncated)
        if not truncated:
            self._state.offer_report(text)

    def facts(self):
        if self._inner is None:
            return None
        return self._inner.facts()

    def retained_bytes(self) -> int:
        inner = getattr(self._inner, "retained_bytes", None)
        estimate = inner() if callable(inner) else 0
        # The fixed _WatchState plus this tap's references.
        return int(estimate) + 256


def _finish_outcome(collector, tap, *, return_code: int, feed_complete: bool, read_error: str):
    return bounded_capture.CapturedOutcome(
        return_code=return_code,
        feed_complete=feed_complete,
        diagnostic=collector.diagnostic,
        diagnostic_truncated=collector.diagnostic_truncated,
        read_error=read_error,
        facts=tap.facts(),
        stats=collector.stats,
    )


def _run_bounded_watched(
    *,
    reducer: Optional[Any],
    limits: bounded_capture.CaptureLimits,
    process,
    window_seconds: float,
    clock: Callable[[], float],
    poll_seconds: float,
    tick: Optional[Callable[[], None]],
    expect_progress: bool = False,
):
    stream = getattr(process, "stdout", None)
    state = _WatchState()
    tap = _ProgressTapReducer(reducer, state)
    collector = bounded_capture.BoundedCollector(limits=limits, reducer=tap)
    chunk_size = max(1, limits.chunk_bytes)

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

    worker = threading.Thread(target=drain, daemon=True, name="cleanup-tool-drain")
    worker.start()
    started = clock() if expect_progress else None
    last_seen_generation = 0
    last_advance: Optional[float] = None
    try:
        while True:
            if tick is not None:
                tick()
            with state.condition:
                if (
                    not state.done
                    and state.progress_generation == last_seen_generation
                ):
                    state.condition.wait(timeout=poll_seconds)
                done = state.done
                generation = state.progress_generation
                feed_complete = state.feed_complete
                read_error = state.read_error
            if done:
                break
            if generation != last_seen_generation:
                last_seen_generation = generation
                last_advance = clock()
            now = clock()
            expired = _window_expired(
                now=now,
                last_advance=last_advance,
                started=started,
                window_seconds=window_seconds,
                expect_progress=expect_progress,
            )
            if expired:
                # Completion is ordered before silence: a child that reached
                # clean EOF at the boundary is a result, never a stop.
                with state.condition:
                    if state.done:
                        done = True
                        feed_complete = state.feed_complete
                        read_error = state.read_error
                if done:
                    break
                _stop_child(process, stream)
                _join_reader(worker)
                raise ToolWentSilent(output=collector.diagnostic)
        _join_reader(worker)
        _close_process_stream(process)
        if feed_complete:
            return_code = process.wait()
        else:
            return_code = bounded_capture.stop_process(process, CLEANUP_WAIT_SECONDS)
        return _finish_outcome(
            collector,
            tap,
            return_code=return_code,
            feed_complete=feed_complete,
            read_error=read_error,
        )
    except ToolWentSilent:
        raise
    except BaseException:
        _stop_child(process, stream)
        _join_reader(worker)
        raise


def _run_legacy_source(
    process,
    source: Callable,
    *,
    reducer: Optional[Any],
    limits: bounded_capture.CaptureLimits,
    window_seconds: float,
    clock: Callable[[], float],
    poll_seconds: float,
    tick: Optional[Callable[[], None]],
    expect_progress: bool = False,
):
    collector = bounded_capture.BoundedCollector(limits=limits, reducer=reducer)
    last_time: Optional[float] = None
    last_frames: Optional[int] = None
    last_advance: Optional[float] = None
    started = clock() if expect_progress else None
    feed_complete = True
    read_error = ""

    try:
        while True:
            if tick is not None:
                tick()
            try:
                event = source(poll_seconds)
            except OSError as error:
                feed_complete = False
                read_error = bounded_capture.bounded_text(str(error))
                break
            if event is ENDED:
                break
            if event is not IDLE:
                if isinstance(event, bytes):
                    text = event.decode("utf-8", errors="replace")
                else:
                    text = event
                collector.feed(text.encode("utf-8", errors="replace"))
                last_time, last_frames, advanced = _advanced_progress(
                    text, last_time, last_frames
                )
                if advanced:
                    last_advance = clock()
            now = clock()
            expired = _window_expired(
                now=now,
                last_advance=last_advance,
                started=started,
                window_seconds=window_seconds,
                expect_progress=expect_progress,
            )
            if expired:
                try:
                    process.terminate()
                except Exception:
                    pass
                raise ToolWentSilent(output=collector.diagnostic)
        collector.finish(complete=feed_complete)
        if feed_complete:
            return_code = process.wait()
        else:
            return_code = bounded_capture.stop_process(process, CLEANUP_WAIT_SECONDS)
        _close_process_stream(process)
        return bounded_capture.CapturedOutcome(
            return_code=return_code,
            feed_complete=feed_complete,
            diagnostic=collector.diagnostic,
            diagnostic_truncated=collector.diagnostic_truncated,
            read_error=read_error,
            facts=reducer.facts() if reducer is not None else None,
            stats=collector.stats,
        )
    except ToolWentSilent:
        _reap_process(process)
        _close_process_stream(process)
        raise
    except BaseException:
        try:
            process.terminate()
        except Exception:
            pass
        _close_process_stream(process)
        _reap_process(process)
        raise


def run_watched_command(
    command: Sequence[str],
    *,
    window_seconds: float = WATCHDOG_WINDOW_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    poll_seconds: float = WATCHDOG_POLL_SECONDS,
    spawn: Optional[Callable] = None,
    line_source: Optional[Callable] = None,
    tick: Optional[Callable[[], None]] = None,
    reducer: Optional[Any] = None,
    limits: bounded_capture.CaptureLimits = bounded_capture.DEFAULT_LIMITS,
    expect_progress: bool = False,
) -> bounded_capture.CapturedOutcome:
    """Run one long tool job under the watchdog and return its bounded outcome.

    The process is started with its output drained in fixed chunks by a worker
    thread, so the reported time can be watched while the job works and the
    watchdog never slows the child. When the window passes with no new reported
    time, the child and reader are closed with bounded cleanup, and
    :class:`ToolWentSilent` is raised with a bounded diagnostic excerpt.

    Progress expectation is always the caller's explicit opt-in. Only a long
    job that promises progress passes ``expect_progress=True``; then its silence
    window starts at launch and the first valid update must arrive in time.
    Probes, short reads, the index rebuilder and ordinary callers keep the old
    rule: their window starts only after a valid update, and a run that prints
    no heartbeat is never stopped for silence.

    ``line_source`` is the injected event seam the existing watchdog tests use.
    Production Cleanup passes no line source and always uses the drain worker.
    """
    prepared = clip_normalizer.with_progress_report(command)
    process = (spawn or _start_process)(prepared)
    if line_source is not None:
        source = line_source(process)
        return _run_legacy_source(
            process,
            source,
            reducer=reducer,
            limits=limits,
            window_seconds=window_seconds,
            clock=clock,
            poll_seconds=poll_seconds,
            tick=tick,
            expect_progress=expect_progress,
        )
    return _run_bounded_watched(
        reducer=reducer,
        limits=limits,
        process=process,
        window_seconds=window_seconds,
        clock=clock,
        poll_seconds=poll_seconds,
        tick=tick,
        expect_progress=expect_progress,
    )
