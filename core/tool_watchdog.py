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
"""
import queue
import subprocess
import threading
import time
from typing import Callable, Optional, Sequence

from . import clip_normalizer


# The locked window: two minutes without new reported time.
WATCHDOG_WINDOW_SECONDS = 120.0

# How long one wait for the next line may take before the clock is read again.
WATCHDOG_POLL_SECONDS = 0.25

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
        # What the run had printed when it was stopped; for the log only.
        self.output = output


# What a read of the process's output can answer beside a line.
IDLE = object()
ENDED = object()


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


def watch_progress(
    read_event: Callable,
    *,
    window_seconds: float = WATCHDOG_WINDOW_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    poll_seconds: float = WATCHDOG_POLL_SECONDS,
    stop: Callable[[], None] = lambda: None,
    tick: Optional[Callable[[], None]] = None,
) -> str:
    """Read one run's output until it ends or falls silent, and return it.

    ``read_event`` answers the next line, :data:`IDLE` when nothing arrived
    before the poll ran out, or :data:`ENDED` when the run closed its output.

    The reported time only ever counts forward. A report that repeats the time
    already seen, or prints none at all, is silence; a report that moves is the
    run still working, and it resets the window. The window is not measured
    before the first heartbeat, so a program that never reports progress is
    never stopped. When the window has passed with no new time, ``stop`` is
    called, :class:`ToolWentSilent` is raised, and the output read so far rides
    on the exception for the log.
    """
    collected = []
    last_time: Optional[float] = None
    # The window only starts at the first heartbeat. A run that never reports a
    # progress line is not measured for silence at all: silence is the *absence
    # of new reported time* after the run said it was working, never the absence
    # of any report, because a program that prints none is not by that fact dead.
    last_advance: Optional[float] = None

    while True:
        if tick is not None:
            tick()
        event = read_event(poll_seconds)
        if event is ENDED:
            # A run that ended said everything it had to say; a short run is a
            # result, never a silence.
            return "".join(collected)
        if event is not IDLE:
            collected.append(event)
            reported = reported_seconds(event)
            if reported is not None and (last_time is None or reported > last_time):
                last_time = reported
                last_advance = clock()
        if (
            last_advance is not None
            and clock() - last_advance >= window_seconds
        ):
            stop()
            raise ToolWentSilent(output="".join(collected))


def _with_progress(command: Sequence[str]) -> list:
    """Return *command* with the progress report asked for, once.

    The flags themselves belong to :mod:`clip_normalizer`, which builds every
    tool command; this module only asks for them, so a flag has one owner.
    """
    return clip_normalizer.with_progress_report(command)


def _start_process(command: Sequence[str]) -> subprocess.Popen:
    """Start one tool run with its output merged into one stream of lines."""
    return subprocess.Popen(
        list(command),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _threaded_lines(process: subprocess.Popen) -> Callable:
    """Return a read-event callable fed by a thread reading *process*.

    Reading in a thread is what lets the watchdog keep its own clock: the wait
    for a line has a timeout, so a run that prints nothing can still be seen to
    be silent and stopped.
    """
    lines: "queue.Queue" = queue.Queue()

    def pump() -> None:
        try:
            if process.stdout is not None:
                for line in process.stdout:
                    lines.put(line)
        finally:
            lines.put(None)

    threading.Thread(target=pump, daemon=True).start()

    def read_event(timeout: float):
        try:
            line = lines.get(timeout=timeout)
        except queue.Empty:
            return IDLE
        if line is None:
            return ENDED
        return line

    return read_event


def run_watched_command(
    command: Sequence[str],
    *,
    window_seconds: float = WATCHDOG_WINDOW_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    poll_seconds: float = WATCHDOG_POLL_SECONDS,
    spawn: Optional[Callable] = None,
    line_source: Optional[Callable] = None,
    tick: Optional[Callable[[], None]] = None,
) -> clip_normalizer.CommandOutcome:
    """Run one long tool job under the watchdog and return its outcome.

    The process is started with its output read as it arrives, so the reported
    time can be watched while the job works. When the window passes with no new
    time, the process is terminated, nothing more is returned, and
    :class:`ToolWentSilent` is raised: the caller removes any half-written file
    and leaves the person exactly as found.
    """
    prepared = _with_progress(command)
    process = (spawn or _start_process)(prepared)
    source = (line_source or _threaded_lines)(process)
    try:
        output = watch_progress(
            source,
            window_seconds=window_seconds,
            clock=clock,
            poll_seconds=poll_seconds,
            stop=process.terminate,
            tick=tick,
        )
    except ToolWentSilent:
        try:
            process.wait(timeout=5)
        except Exception:  # the process is already gone; nothing to wait for
            pass
        _close_stream(process)
        raise
    outcome = clip_normalizer.CommandOutcome(
        return_code=process.wait(),
        output=output,
    )
    _close_stream(process)
    return outcome


def _close_stream(process) -> None:
    """Close the pipe a run was read from, when it has one and still can."""
    stream = getattr(process, "stdout", None)
    if stream is None:
        return
    try:
        stream.close()
    except OSError:  # already closed, or never opened
        pass
