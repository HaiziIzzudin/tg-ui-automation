"""Owns the recorder child process: start, graceful stop, reconnect, disk guard.

This is the Python replacement for the manual ``ffmpeg_cmd.ps1`` loop. It knows
nothing about windows, the screen, the Schedule, or the clock: the caller
supplies the moment and decides whether recording should run right now. The
command it builds mirrors the old script argument for argument, so Clips keep
their clip length and their timestamped names.

A Clip is written into the Day Folder of its Recording Day, and a Listed
Person's Clip into that person's own folder inside it. The day is decided once,
when a recording starts, by the rule the caller supplies. Every later start of
the same run (a reconnection) keeps the day it already has, because a Clip never
moves folders mid-Clip. The folder changes at one moment only: an explicit
start whose Recording Day differs from the day being written to closes the open
Clip and opens a fresh one in the new Day Folder. ``day_folders`` owns the
folder names, so the recorder, the cleanup and the one-off move can never spell
them differently.

The module never imports ``main``, ``config``, or ``schedule``, and it never
reads the clock. Exactly one child process is owned here; its own words are
read on a background thread, so nothing the recorder writes can block the
automator. Before every start a Stream Check looks at the stream's playlist
and picks the newest segment that really exists. The folder in use alone is
watched, once per monitor cycle, to name the Clip being written in the log.
The automator's own recording uses the defaults: endless reconnection, no
person folder, and no file-name lead. The optional values let a List Recorder
reuse the same engine with a person's own folder, the Day Folder prefix, the
Recording Day rule, and a bounded Retry Limit.

Every child started here is placed in one Windows job object, so a recorder
ends when the program that owns it ends, however it ends, including a hard
kill. Where Windows refuses that job, recording carries on without the
protection after one debug line: recording is never refused because of it.
"""

import collections
import ctypes
import datetime
import logging
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, replace
from typing import Callable, List, Optional, Tuple

from . import day_folders
from . import handoff
from . import recording_exclusion
from . import recording_identity
from .file_safety import is_reparse_point
from .paths import PROJECT_ROOT
from .recording_claims import RecordingClaimBook
from .stream_list import canonical_telegram_user_id

logger = logging.getLogger(__name__)

# Disk thresholds, in bytes, used when the caller supplies none. The live
# values now come from the settings and are passed to ``classify_free_space``;
# these stay as the in-code defaults so a plain call keeps working.
MIN_FREE_BYTES_WARN = 10 * 1024 ** 3
MIN_FREE_BYTES_STOP = 2 * 1024 ** 3

# How long the recorder is given to close its Clip after the quit key, then to
# leave after a terminate. Short and bounded: the caller is the monitor loop.
QUIT_TIMEOUT_SECONDS = 5.0
TERMINATE_TIMEOUT_SECONDS = 3.0

# Clip name pattern, unchanged from the old script. The year is four digits so
# a Clip keeps its full date in its own name; a screen Clip and a nameless Clip
# use this shape at the Day Folder's top level.
CLIP_NAME_PATTERN = "%Y%m%d_%H%M%S.mp4"

# The flags the file writer needs so a Clip is readable while it is still
# being written, and stays readable if the process is killed. They must reach
# the writer that the "one file per Clip" wrapper creates, which is what
# ``-segment_format_options`` does; a plain ``-movflags`` is ignored there.
# Dropping these flags is a regression: a killed Clip must stay readable.
SEGMENT_FORMAT_OPTIONS = "movflags=frag_keyframe+empty_moov"

# The clock part of a Listed Person's Clip name. The date part is written out
# from the Recording Day instead of being expanded by the recorder program, so
# a Clip that starts after midnight inside a Time Range that began yesterday
# still carries yesterday's date in its name.
_PERSON_CLIP_TIME_PATTERN = "%H%M%S.mp4"

# Where the recorder program starts reading the stream's playlist: three
# entries back from the newest one. The playlist the stream publishes still
# lists about eight hours of history, but the server has already deleted those
# old entries, so every one of them answers "404 Not Found". Starting at the
# oldest entry (index 0) therefore makes the recorder grind through thousands
# of not-found errors, never reach live, and never write a Clip file at all.
# A few steps back from the newest segment reach live at once and still leave
# room for the segment being written right now; if the stream's retention ever
# changes, this one value moves.
LIVE_START_INDEX = -3

# ---------------------------------------------------------------------------
# Stream Check budget
# ---------------------------------------------------------------------------
# How far back from the newest segment the Stream Check will look for one that
# really exists, how long one look may take, and how long the whole check may
# take. The newest segment usually answers, so the normal case costs one look.
STREAM_CHECK_MAX_LOOKBACK = 12
STREAM_CHECK_REQUEST_TIMEOUT = 2.0
STREAM_CHECK_TOTAL_TIMEOUT = 10.0

# How many segments behind the working one the recorder is told to start, so a
# segment that is listed but not yet written at the very edge cannot spoil it.
STREAM_CHECK_CUSHION = 2

# How many lines of the recorder child's own words are kept in memory, so an
# unexpected exit can explain itself; only the tail is worth keeping.
CHILD_TAIL_LINES = 20

# How long the background reader is given to finish after an unexpected exit,
# before its remembered tail is logged.
CHILD_TAIL_JOIN_SECONDS = 0.5

# Lines worth seeing without turning on debug: the stream it opened, the
# stream details it reports, the output it created, and its ready line. Every
# other line — the per-segment chatter — stays at debug.
_CHILD_USEFUL_MARKERS = ("input #", "stream #", "output #", "press [q]")

STATUS_STOPPED = "stopped"
STATUS_RUNNING = "running"
STATUS_WAITING = "waiting-to-retry"
STATUS_DISK_STOP = "disk-stop"
# Reported while the Retry Limit is exhausted and no child runs. Only an
# explicit start by the caller clears it.
STATUS_GAVE_UP = "gave-up"

# Internal outcomes of one real child launch attempt.  A policy hold is
# deliberately distinct from a failed launch: a hold neither consumes nor
# resets the Retry Limit or failure count.
_LAUNCH_LAUNCHED = "launched"
_LAUNCH_FAILED = "failed"
_LAUNCH_HELD = "held"

# The automator's own folder, used as the child's working directory exactly as
# the old script ran next to the Recordings folder.
_START_DIRECTORY = PROJECT_ROOT


class StreamCheckError(Exception):
    """Raised inside the Stream Check when no usable segment could be found.

    Never escapes :func:`choose_live_start_index`; it only carries the plain
    reason to the warning that falls back to the default start.
    """


# ---------------------------------------------------------------------------
# Stream Check
# ---------------------------------------------------------------------------

def fetch_playlist_text(address: str, timeout: float) -> str:
    """Fetch one playlist reply at *address* and return it as text.

    This is the single place a network request is made. Tests replace this
    function so the Stream Check can be exercised without a network.
    """
    with urllib.request.urlopen(address, timeout=timeout) as reply:
        return reply.read().decode("utf-8", errors="replace")


def _playlist_entries(text: str):
    """Yield the non-comment, non-blank lines of a playlist, in order."""
    for raw in text.splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            yield line


def _first_variant_address(master_text: str, master_address: str) -> Optional[str]:
    """Return the first variant playlist address, resolved against the master.

    Only a line that follows an ``#EXT-X-STREAM-INF`` tag counts as a variant;
    a reply that is already a segment list has no such tag and gives None.
    """
    previous = ""
    for raw in master_text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            previous = line
            continue
        if previous.startswith("#EXT-X-STREAM-INF"):
            return urllib.parse.urljoin(master_address, line)
        previous = line
    return None


def _check_timeout(deadline: float) -> float:
    """Return the per-request timeout, never more than the time left."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return 0.0
    return min(STREAM_CHECK_REQUEST_TIMEOUT, remaining)


def clamp_start_index(chosen: int, segment_count: int) -> int:
    """Keep *chosen* off the oldest entry the playlist lists.

    A negative position counts back from the newest segment, so the oldest
    entry is ``-segment_count`` and the safe floor is ``-(segment_count - 1)``.
    """
    return max(chosen, -(segment_count - 1))


def _find_live_start_index(stream_url: str) -> Tuple[int, int, int]:
    """Look for the newest segment that really exists.

    Returns ``(start_index, position, looks)``: the chosen position for the
    recorder, how far back the working segment was (0 is the newest), and how
    many looks it took. Raises :class:`StreamCheckError` when nothing answered
    inside the budget.
    """
    deadline = time.monotonic() + STREAM_CHECK_TOTAL_TIMEOUT

    master_text = fetch_playlist_text(stream_url, _check_timeout(deadline))
    variant_address = _first_variant_address(master_text, stream_url)
    if variant_address is None:
        # Not a master playlist: the reply is already the segment list.
        variant_text = master_text
        variant_address = stream_url
    else:
        variant_text = fetch_playlist_text(variant_address, _check_timeout(deadline))

    # Segments are relative addresses; resolving against the variant
    # playlist's own address keeps the session token they carry valid.
    segments = [
        urllib.parse.urljoin(variant_address, line)
        for line in _playlist_entries(variant_text)
    ]
    if not segments:
        raise StreamCheckError("the playlist listed no segments.")

    newest = len(segments) - 1
    looks = min(STREAM_CHECK_MAX_LOOKBACK, len(segments))
    for position in range(looks):
        if deadline - time.monotonic() <= 0:
            raise StreamCheckError(
                f"time ran out after looking back {position} time(s)."
            )
        try:
            fetch_playlist_text(segments[newest - position], _check_timeout(deadline))
        except Exception as error:
            logger.debug(
                f"Stream Check: segment {position} back is not available "
                f"(look {position + 1} of {looks}): {error}"
            )
            continue

        chosen = clamp_start_index(
            -(position + STREAM_CHECK_CUSHION), len(segments)
        )
        return chosen, position, position + 1

    raise StreamCheckError(
        f"no segment answered within the budget (looked back {looks} time(s))."
    )


def choose_live_start_index(stream_url: str) -> int:
    """Return the start position the recorder should use, and explain it once.

    Looks at the stream's playlist and finds the newest segment that really
    exists, then tells the recorder to begin just behind it. One request on
    the normal path. Nothing available, or any failure at all: the existing
    default is used and a warning says what happened. This never raises and
    never holds the caller longer than the total budget.
    """
    try:
        chosen, position, looks = _find_live_start_index(stream_url)
    except StreamCheckError as error:
        logger.warning(
            f"Stream Check: {error} Recording will start at the default "
            f"position ({LIVE_START_INDEX})."
        )
        return LIVE_START_INDEX
    except Exception as error:
        logger.warning(
            f"Stream Check: could not look at the stream ({error}); "
            f"recording will start at the default position ({LIVE_START_INDEX})."
        )
        return LIVE_START_INDEX

    if position == 0:
        logger.info(
            f"Stream Check: the live edge is there; recording starts "
            f"{STREAM_CHECK_CUSHION} segments back (position {chosen}) after "
            f"{looks} look(s)."
        )
    else:
        logger.info(
            f"Stream Check: the newest {position} segment(s) were missing; "
            f"recording starts on the newest data it could find (position "
            f"{chosen}) after {looks} look(s)."
        )
    return chosen


# ---------------------------------------------------------------------------
# The recorder child's own words
# ---------------------------------------------------------------------------

def is_useful_child_line(line: str) -> bool:
    """Return True for the few recorder lines worth information level."""
    lowered = line.lower()
    return any(marker in lowered for marker in _CHILD_USEFUL_MARKERS)


class ChildOutputReader(threading.Thread):
    """Reads the recorder child's error stream on a daemon thread.

    Every line is logged at debug; the few useful lines are also logged at
    information. The last ``tail_size`` lines are remembered, so an unexpected
    exit can log that tail at warning. Being a daemon, the reader can never
    hold the automator open; a stream that misbehaves is only a debug note.
    """

    def __init__(self, stream, tail_size: int = CHILD_TAIL_LINES):
        super().__init__(daemon=True)
        self._stream = stream
        self._tail = collections.deque(maxlen=tail_size)

    def run(self) -> None:
        try:
            for raw in self._stream:
                if isinstance(raw, bytes):
                    line = raw.decode("utf-8", errors="replace")
                else:
                    line = str(raw)
                line = line.rstrip("\r\n")
                self._tail.append(line)
                self._log(line)
        except Exception as error:
            logger.debug(f"Could not read the recorder's output: {error}")

    def tail(self) -> List[str]:
        """Return the remembered lines, oldest first."""
        return list(self._tail)

    @staticmethod
    def _log(line: str) -> None:
        if is_useful_child_line(line):
            logger.info(line)
        else:
            logger.debug(line)


@dataclass(frozen=True)
class RecorderSettings:
    """Everything the recorder needs, already resolved by the caller.

    ``output_dir`` is the save folder the Day Folders live in; it is an absolute
    path, and making it relative to the program is the caller's job.
    ``reconnect_seconds`` is a positive wait between a drop and the next
    attempt.

    The optional values are added last so positional callers keep working.
    ``folder_prefix`` leads the Day Folder's name and is empty when the folder
    is named by its date alone. ``person_name`` is a Listed Person's Clean Name:
    when it is set, that person's Clips go into a folder of their own inside the
    Day Folder and their name leads each Clip. ``clip_name_prefix`` is file-name
    text, never a folder, and stays empty for the automator's own
    timestamp-only Clips. ``recording_day_rule`` answers "which Recording Day
    does this moment belong to?"; ``None`` means the plain calendar date, which
    is what a run with no Schedule file uses. ``retry_limit`` None keeps today's
    endless reconnection; a number caps consecutive failed attempts.
    ``retry_reset_seconds`` is how long a child must have lived for its exit to
    count as a good run and start the attempt count over. ``stream_username``
    is the exact Stream List username that owns a Person Folder; it is appended
    last so existing positional callers keep working.
    """

    stream_url: str
    output_dir: str
    clip_seconds: int
    reconnect_seconds: float
    ffmpeg_path: str
    folder_prefix: str = ""
    person_name: str = ""
    clip_name_prefix: str = ""
    recording_day_rule: Optional[Callable[[datetime.datetime], datetime.date]] = None
    retry_limit: Optional[int] = None
    retry_reset_seconds: float = 120.0
    stream_username: str = ""
    # Publisher identity frozen for this List Recording engine. Unknown is None
    # or empty; a List Recorder engine turns the identity CSV book on. Screen
    # recording and legacy callers keep it off.
    telegram_user_id: Optional[str] = None
    recording_identity_enabled: bool = False
    # A last-instant launch gate: called immediately before every real child
    # launch (and again after a slow Stream Check); None allows the launch, a
    # safe text reason holds it without spending or resetting retry attempts.
    launch_admission: Optional[Callable[[], Optional[str]]] = None
    # The List Recorder may acquire one admission before its early claim
    # preparation and hand that same held scope to the engine for its launch.
    exclusion_admission: Optional[object] = None


def _first_clip_filename(
    settings: RecorderSettings,
    recording_day: Optional[datetime.date],
    moment: datetime.datetime,
) -> str:
    """Return the exact first Clip filename ffmpeg will open at *moment*."""
    if settings.clip_name_prefix:
        if recording_day is None:
            return (
                settings.clip_name_prefix
                + moment.strftime(day_folders.DAY_FOLDER_DATE_FORMAT)
                + "_"
                + moment.strftime("%H%M%S.mp4")
            )
        date_text = recording_day.strftime(day_folders.DAY_FOLDER_DATE_FORMAT)
        return (
            settings.clip_name_prefix
            + date_text
            + "_"
            + moment.strftime("%H%M%S.mp4")
        )
    return moment.strftime(CLIP_NAME_PATTERN)


def _clip_name_pattern(
    settings: RecorderSettings, recording_day: Optional[datetime.date] = None
) -> str:
    """Return the writer's Clip name pattern for this run.

    The automator's own Clip keeps its timestamp shape: the recording program
    expands the whole name when each Clip starts. A Listed Person's Clip must
    carry its **Recording Day**, which the recording program cannot know — a
    Clip starting after midnight inside a crossing Time Range belongs to
    yesterday. That date is therefore written into the pattern here, and only
    the clock is left for the program to expand at each Clip's own start.
    """
    if settings.clip_name_prefix:
        if recording_day is None:
            return settings.clip_name_prefix + CLIP_NAME_PATTERN
        date_text = recording_day.strftime(day_folders.DAY_FOLDER_DATE_FORMAT)
        return settings.clip_name_prefix + date_text + "_" + _PERSON_CLIP_TIME_PATTERN
    return CLIP_NAME_PATTERN


def recording_day_for(
    settings: RecorderSettings, moment: datetime.datetime
) -> datetime.date:
    """Return the Recording Day *moment* belongs to, by the caller's rule.

    The rule is the Schedule's own answer, supplied by the program that holds a
    Schedule. With no rule the plain calendar date is the answer, which is what
    a run with no Schedule file uses.
    """
    if settings.recording_day_rule is None:
        return moment.date()
    return settings.recording_day_rule(moment)


def clip_folder_for(settings: RecorderSettings, recording_day: datetime.date) -> str:
    """Return the folder a Clip of *recording_day* is written into.

    A Listed Person's Clip goes into that person's own folder inside the Day
    Folder; a screen Clip or a nameless Clip goes at the Day Folder's top
    level.
    """
    return day_folders.clip_folder_path(
        settings.output_dir,
        settings.folder_prefix,
        recording_day,
        settings.person_name,
    )


def build_ffmpeg_command(
    settings: RecorderSettings,
    start_index: int = LIVE_START_INDEX,
    output_dir: Optional[str] = None,
    recording_day: Optional[datetime.date] = None,
) -> List[str]:
    """Return the recorder argument list, mirroring ``ffmpeg_cmd.ps1``.

    ``start_index`` is the playlist position chosen by the Stream Check; it
    falls back to ``LIVE_START_INDEX`` so a plain call keeps working.
    *output_dir* is the folder the Clips are written into; the recorder passes
    the folder of the Recording Day it latched at the start, while a plain call
    uses the save folder itself. *recording_day* is the day that folder belongs
    to; a Listed Person's Clip name carries it, so a Clip that starts after
    midnight is still named for the day its Time Range began. The last argument
    is the timestamped Clip pattern: one new Clip every ``clip_seconds``, named
    by the moment it started. ``-nostats`` silences the continuous progress
    lines; ``-nostdin`` is not used, because the graceful quit writes the quit
    key to the child's input.

    The fragment flags are handed to the file writer that the "one file per
    Clip" wrapper creates, through ``-segment_format_options``. A plain
    ``-movflags`` here goes to the wrapper, which has no such option: it is
    silently ignored, the index is written only when the child closes the
    file, and every Clip still open when the process is killed is unplayable.
    Written this way each Clip plays while it grows and after a hard stop.
    Dropping these flags is a regression, not a style choice.
    """
    folder = output_dir if output_dir is not None else settings.output_dir
    output_pattern = os.path.join(folder, _clip_name_pattern(settings, recording_day))
    return [
        settings.ffmpeg_path,
        "-hide_banner",
        "-nostats",
        "-live_start_index", str(start_index),
        "-i", settings.stream_url,
        "-c", "copy",
        "-bsf:a", "aac_adtstoasc",
        "-f", "segment",
        "-segment_time", str(settings.clip_seconds),
        "-reset_timestamps", "1",
        "-segment_format", "mp4",
        "-segment_format_options", SEGMENT_FORMAT_OPTIONS,
        "-strftime", "1",
        output_pattern,
    ]


def ffmpeg_available(settings: RecorderSettings) -> bool:
    """Return True when the recorder program can be found.

    A bare name is looked up on the system path (``ffmpeg`` finds
    ``ffmpeg.exe``); a path with a folder part is used as given and only has
    to exist.
    """
    path = (settings.ffmpeg_path or "").strip()
    if not path:
        return False
    if os.path.isabs(path) or os.sep in path or (os.altsep and os.altsep in path):
        return os.path.isfile(path)
    return shutil.which(path) is not None


def classify_free_space(
    free_bytes: int,
    warn_bytes: int = MIN_FREE_BYTES_WARN,
    stop_bytes: int = MIN_FREE_BYTES_STOP,
) -> str:
    """Map free space in bytes to ``"ok"``, ``"warn"``, or ``"stop"``.

    At or above the warning level is ``ok``; at or above the stop level but
    below the warning level is ``warn``; anything lower is ``stop``. Both
    levels default to the module constants, so a call with only the free space
    keeps working; the caller supplies its own byte levels otherwise.
    """
    if free_bytes >= warn_bytes:
        return "ok"
    if free_bytes >= stop_bytes:
        return "warn"
    return "stop"


# ---------------------------------------------------------------------------
# The job object: recorder children end with the program that owns them
# ---------------------------------------------------------------------------
# A dying program on Windows does not end its children, so a killed automator
# or List Recorder could leave one recorder per person writing into the same
# folders while a fresh program starts new ones. One job object with "kill the
# members when the last handle closes" closes that hole: the handle is held for
# the whole run, and Windows ends every assigned child when the program goes,
# including a hard kill. Reached through ctypes, which the repo already uses,
# so no dependency is added. Other systems simply have nothing to do.

_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
_PROCESS_TERMINATE = 0x0001
_PROCESS_SET_QUOTA = 0x0100

_IS_WINDOWS = sys.platform == "win32"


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
    """Return Windows' own words for the last error, without the number."""
    code = ctypes.get_last_error()
    return ctypes.WinError(code).strerror or f"error {code}"


class ChildJob:
    """One Windows job object whose members end when this program ends.

    Only the two calls the engine needs are wrapped: put a child in, and keep
    the handle open. The handle is never closed on purpose; closing it is what
    ends the members, and the program's own exit does that.
    """

    def __init__(self, kernel32, handle):
        self._kernel32 = kernel32
        self._handle = handle

    def place(self, child) -> None:
        """Put the recorder *child* in the job.

        Raises when Windows refuses this child, so the caller can log one
        debug line and carry on without protection.
        """
        process = self._kernel32.OpenProcess(
            _PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, child.pid
        )
        if not process:
            raise OSError(_last_error_words())
        try:
            if not self._kernel32.AssignProcessToJobObject(self._handle, process):
                raise OSError(_last_error_words())
        finally:
            self._kernel32.CloseHandle(process)


def create_child_job():
    """Return the job object that ends recorder children with this program.

    None on anything but Windows, where there is nothing to do. Raises when
    Windows refuses the job, which the caller turns into one debug line and no
    protection: recording is never refused because of it.
    """
    if not _IS_WINDOWS:
        return None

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
    return ChildJob(kernel32, handle)


class _ChildrenJobForRun:
    """Places every recorder child in the one job object of this program run.

    The job is created on the first spawn and kept for the rest of the run, so
    its handle stays open. If Windows refuses it, or refuses one child, exactly
    one debug line says so and every later child is left unprotected: the
    recording goes on either way, and nothing here ever raises.
    """

    def __init__(self):
        self._job = None
        self._settled = False

    def available(self) -> bool:
        """Return True while the kill-on-close protection is in place.

        Makes the one job object of the run if nothing has done so yet, exactly
        as a first spawn would, and remembers the answer. Never raises.
        """
        self._make_once()
        return self._job is not None

    def place(self, child) -> None:
        """Put *child* in the job, or note once why that is not possible."""
        self._make_once()

        if self._job is None:
            return

        try:
            self._job.place(child)
        except Exception as error:
            self._job = None
            self._gave_up(error)

    def _make_once(self) -> None:
        """Create the job object on the first call and never try again."""
        if self._settled:
            return
        self._settled = True
        try:
            self._job = create_child_job()
        except Exception as error:
            self._gave_up(error)

    @staticmethod
    def _gave_up(reason) -> None:
        """Write the one debug line that says the protection is off."""
        logger.debug(
            f"Could not create the job object ({reason}); "
            f"recorder children may outlive this program."
        )


# One job object for this program run, shared by every Recorder made here.
_children_job = _ChildrenJobForRun()


def job_object_available() -> bool:
    """Return True while recorder children are ended with this program.

    The automator asks this before it force-kills the List Recorder: with the
    protection in place that kill ends the helper's own recorders, and without
    it they may still be running. The one job object of the run is made here if
    no spawn has made it yet; an empty job has no members, so asking before any
    recording starts is harmless. This never raises and never starts anything.
    """
    return _children_job.available()


class Recorder:
    """Owns one recorder child process and nothing else.

    The caller drives it: it says when to start, when to stop, and passes the
    moment every time. State is kept here so the caller can ask ``status`` and
    let ``supervise`` reconnect a dropped stream after the configured wait.

    A Recording Day is decided once per recording start, and the folder a Clip
    is written into follows that day. The day is latched here, not in the
    Schedule reader: re-reading the Schedule mid-run therefore never moves the
    session, and a Schedule edit applies from the next start. A reconnection
    keeps the day and the folder it already has, because a Clip never moves
    folders mid-Clip and a day's Clips must stay mergeable as one day.

    The folder changes at exactly one moment. When the Recording Day being
    asked for differs from the one being written to, the open Clip is closed and
    a fresh Clip begins in the new Day Folder. Two callers reach that moment: an
    explicit start whose day differs, and :meth:`begin_new_day_if_needed`, which
    a Long-living run asks every cycle so a child that never stops still moves
    at the day boundary. There is no switch at midnight: a crossing Time Range
    keeps writing into yesterday's Day Folder, so yesterday's folder can still
    receive a Clip after today's exists.
    """

    def __init__(self, settings: RecorderSettings):
        self._settings = settings
        self._child = None
        self._child_identity: Optional[handoff.ProcessIdentity] = None
        self._reader: Optional[ChildOutputReader] = None
        self._started_at: Optional[datetime.datetime] = None
        self._retry_at: Optional[datetime.datetime] = None
        self._disk_stop = False
        # The day and the folder this run was given at its explicit start. A
        # reconnection reuses them unchanged.
        self._recording_day: Optional[datetime.date] = None
        self._clip_folder: Optional[str] = None
        # Consecutive failed reconnection attempts, and whether the Retry Limit
        # has been reached. Both start over on an explicit start.
        self._failed_attempts = 0
        self._gave_up = False
        # The Current Clip name already announced, and the file names that were
        # in the folder in use when this run started. The second set is what
        # keeps leftovers from an earlier run out of the log.
        self._last_clip: Optional[str] = None
        self._clips_at_start = set()
        # Durable ownership and same-second Clip protection for this run.
        self._claim_book_instance: Optional[RecordingClaimBook] = None
        self._active_claim = None
        self._clip_owner = uuid.uuid4().hex
        # The current List Recording child attempt and its frozen publisher
        # identity. Only List Recording turns this on.
        self._identity_book_instance = None
        self._active_identity_attempt = None
        self._identity_attempt_confirmed = False
        # The exact first-Clip path reserved for the active child attempt. Only
        # this child's own output counts as evidence for the identity CSV.
        self._reserved_first_clip_path: Optional[str] = None
        # Publicly readable outcome of the last launch attempt, so the caller
        # can tell a policy hold from a real failure.
        self._last_launch_held = False
        self._last_launch_hold_reason: Optional[str] = None
        # The shared recording-exclusion scope for the active child, retained
        # from admission through confirmed child exit or proved spawn failure.
        self._exclusion_admission = getattr(
            settings, "exclusion_admission", None
        )
        self._unconfirmed_child = None

    def _retry_unconfirmed_exit(self) -> bool:
        """Return True once any previously surviving child is confirmed gone."""
        child = self._unconfirmed_child
        if child is None:
            return True
        if not self._child_exit_confirmed(child):
            return False
        self._unconfirmed_child = None
        self._release_admission()
        return True

    def _release_admission(self) -> None:
        admission = self._exclusion_admission
        self._exclusion_admission = None
        if admission is None:
            return
        try:
            admission.release()
        except Exception:
            pass

    def __del__(self):
        try:
            self._release_admission()
        except Exception:
            pass

    def _exclusion_admission_problem(self) -> str:
        """Recheck the held writer scope against enrollment and identities."""
        admission = self._exclusion_admission
        if admission is None:
            return ""
        try:
            checker = getattr(admission, "enrollment_problem", None)
            value = checker() if checker is not None else admission.verify()
            return str(value or "")
        except Exception as error:
            return f"recording safety could not be verified: {error}"

    def _prepare_under_admission(self, admission, recording_day):
        requested = self._settings.person_name or ""
        if requested:
            folder_path = os.path.join(admission.day_folder, requested)
            if os.path.isdir(folder_path):
                admission.add_folder(folder_path)
                prepared = self._prepare_person_folder(recording_day)
            else:
                with admission.topology():
                    prepared = self._prepare_person_folder(recording_day)
                if prepared is None:
                    return None
                admission.add_folder(prepared)
        else:
            admission.add_folder(admission.day_folder)
            prepared = self._prepare_person_folder(recording_day)
        if prepared is None:
            return None
        problem = admission.verify()
        if problem:
            raise recording_exclusion.RecordingExclusionBusy(problem)
        return prepared

    def _acquire_and_prepare(
        self, recording_day, existing_admission=None
    ):
        """Hold day/group/folder protection before any folder or Clip work."""
        requested = self._settings.person_name or ""
        if requested and self._person_username():
            try:
                lookup = self._claim_book().lookup(
                    recording_day, self._person_username()
                )
                claim = getattr(lookup, "claim", None)
                if (
                    getattr(lookup, "status", None) == "valid"
                    and claim is not None
                    and getattr(claim, "clean_name", "")
                ):
                    requested = claim.clean_name
            except Exception:
                pass
        admission = existing_admission
        if admission is not None and not admission.matches(
            recording_day, requested
        ):
            admission.release()
            admission = None
        while True:
            if admission is None:
                try:
                    admission = recording_exclusion.acquire_writer_scope(
                        self._settings.output_dir,
                        self._settings.folder_prefix,
                        recording_day,
                        requested,
                    )
                except recording_exclusion.RecordingExclusionUnavailable as error:
                    return None, None, str(error)
            try:
                prepared = self._prepare_under_admission(
                    admission, recording_day
                )
            except recording_exclusion.RecordingExclusionUnavailable as error:
                admission.release()
                return None, None, str(error)
            if prepared is None:
                admission.release()
                return None, None, ""
            actual = self._settings.person_name or ""
            if actual and actual != requested:
                # Preparation would switch exact name or target: release and
                # re-enter using the actual keys, never adopt a replacement.
                admission.release()
                admission = None
                requested = actual
                continue
            return prepared, admission, ""

    # ------------------------------------------------------------------
    # Process lifecycle
    # ------------------------------------------------------------------

    def start(self, moment: datetime.datetime) -> bool:
        """Start a fresh recorder child, or return False when it cannot run.

        An explicit start clears the disk-stop latch and the Retry Limit count,
        including a ``gave-up`` state: the caller is asking for recording, so
        the guard and the give-up are done suppressing restarts.

        The Recording Day is decided here, by the rule the caller supplied, and
        the Day Folder follows it. This is the only moment the day can change,
        so a Schedule edited mid-day applies from the next start while a Clip
        already open keeps the day it began with.

        While a child is already running, a start that lands on the same
        Recording Day changes nothing. One that lands on a different day closes
        the open Clip and opens a fresh Clip in the new Day Folder; that is the
        one moment the folder ever changes. A failed spawn is logged loudly and
        leaves the recorder ``stopped``; it never raises.
        """
        recording_day = recording_day_for(self._settings, moment)
        folder = clip_folder_for(self._settings, recording_day)

        if self.is_running() and recording_day == self._recording_day:
            logger.debug(
                "The Recording Day has not changed; the current Clip keeps "
                "recording into the folder it started in."
            )
            return True

        # Check the launch gate before closing a running child or clearing
        # retry state, so a held launch neither stops the current child,
        # consumes attempts, nor resets a Given Up state.
        hold = self._admission_hold_reason()
        if hold is not None:
            self._note_launch_held(hold)
            return False
        if not self._retry_unconfirmed_exit():
            self._note_launch_held(
                "the previous recording has not been confirmed exited"
            )
            return False

        existing_admission = self._exclusion_admission
        self._exclusion_admission = None
        prepared, admission, exclusion_hold = self._acquire_and_prepare(
            recording_day, existing_admission
        )
        if admission is None:
            if exclusion_hold:
                self._note_launch_held(exclusion_hold)
            else:
                self._last_launch_held = False
                self._last_launch_hold_reason = None
            return False

        saved = (
            self._disk_stop,
            self._retry_at,
            self._gave_up,
            self._failed_attempts,
            self._recording_day,
            self._clip_folder,
            self._active_claim,
        )
        self._disk_stop = False
        self._retry_at = None
        self._gave_up = False
        self._failed_attempts = 0

        had_running_day_change = False
        if self.is_running():
            had_running_day_change = True
            self._close_clip_for_new_day(recording_day, folder)
        if self._unconfirmed_child is not None:
            admission.release()
            (
                self._disk_stop,
                self._retry_at,
                self._gave_up,
                self._failed_attempts,
                self._recording_day,
                self._clip_folder,
                self._active_claim,
            ) = saved
            self._note_launch_held(
                "the previous recording has not been confirmed exited"
            )
            return False

        self._recording_day = recording_day
        self._clip_folder = prepared
        self._exclusion_admission = admission
        outcome = self._launch_child(moment)
        if outcome == _LAUNCH_HELD:
            # Restore the attempt state a policy hold must never reset.
            (
                self._disk_stop,
                self._retry_at,
                self._gave_up,
                self._failed_attempts,
            ) = saved[:4]
            if not had_running_day_change:
                self._recording_day = saved[4]
                self._clip_folder = saved[5]
                self._active_claim = saved[6]
            return False
        return outcome == _LAUNCH_LAUNCHED

    def begin_new_day_if_needed(self, moment: datetime.datetime) -> bool:
        """Move a running recorder into a new Recording Day's folder.

        Under Long-living the child never stops, so no explicit start ever
        follows the first one and the folder would stay the one it was given on
        the first day forever. The caller asks this every cycle instead: while
        the child runs, a new Recording Day closes the open Clip and opens a
        fresh one in that day's folder. That is the same single moment the
        folder may change, reached without the side effects of an explicit
        start, so a pending reconnection and the Retry Limit count are left
        exactly as they were.

        A recorder that is not running is left alone on purpose: a
        reconnection keeps the day and folder its own run latched, so this can
        never move a waiting recorder to another day. Returns True when a fresh
        Clip was opened; a start that fails leaves the new day latched so the
        reconnection retry lands in the new folder.
        """
        if not self.is_running():
            return False

        recording_day = recording_day_for(self._settings, moment)
        if recording_day == self._recording_day:
            return False

        # If policy holds the fresh day's child, keep the current child running.
        hold = self._admission_hold_reason()
        if hold is not None:
            self._note_launch_held(hold)
            return False
        if not self._retry_unconfirmed_exit():
            self._note_launch_held(
                "the previous recording has not been confirmed exited"
            )
            return False

        folder = clip_folder_for(self._settings, recording_day)
        prepared, admission, exclusion_hold = self._acquire_and_prepare(
            recording_day
        )
        if admission is None:
            if exclusion_hold:
                self._note_launch_held(exclusion_hold)
            return False
        self._close_clip_for_new_day(recording_day, folder)
        if self._unconfirmed_child is not None:
            admission.release()
            self._note_launch_held(
                "the previous recording has not been confirmed exited"
            )
            return False
        self._recording_day = recording_day
        self._clip_folder = prepared
        self._exclusion_admission = admission
        return self._launch_child(moment) == _LAUNCH_LAUNCHED

    def use_recording_day_rule(self, rule) -> None:
        """Adopt *rule* as this recorder's answer to "which day is it?".

        The automator re-reads the Schedule every cycle, so an edit must reach a
        recorder that is already running. The rule is swapped in place: no Clip
        is closed here, and a Clip already open keeps the day it started with,
        because the day is only read again at a start. That is what makes an
        edit apply from the next start and never move a session mid-Clip.
        """
        self._settings = replace(self._settings, recording_day_rule=rule)

    def _claim_book(self) -> RecordingClaimBook:
        if self._claim_book_instance is None:
            self._claim_book_instance = RecordingClaimBook(
                self._settings.output_dir, self._settings.folder_prefix
            )
        return self._claim_book_instance

    def _identity_book(self):
        if self._identity_book_instance is None:
            self._identity_book_instance = recording_identity.RecordingIdentityBook(
                self._settings.output_dir,
                self._settings.folder_prefix,
                claim_book=self._claim_book(),
            )
        return self._identity_book_instance

    def _identity_enabled(self) -> bool:
        return bool(self._settings.recording_identity_enabled)

    def _frozen_telegram_user_id(self) -> Optional[str]:
        raw = self._settings.telegram_user_id
        if raw is None or raw == "":
            return None
        return canonical_telegram_user_id(raw)

    def _confirm_identity_output(self) -> None:
        """Confirm one attempt's own reserved first Clip when it has bytes.

        A process start, a guessed timestamp name, or any file that happened to
        appear in the folder is never evidence. Only the exact first-Clip path
        this attempt reserved before spawning may become the CSV row.
        """
        if not self._identity_enabled():
            return
        attempt = self._active_identity_attempt
        if attempt is None or self._identity_attempt_confirmed:
            return
        clip_path = self._reserved_first_clip_path
        if not clip_path:
            return
        try:
            entry_stat = os.lstat(clip_path)
        except OSError:
            return
        if is_reparse_point(entry_stat) or not stat.S_ISREG(entry_stat.st_mode):
            return
        if entry_stat.st_size <= 0:
            return
        day_folder = self._identity_book().day_folder_path(attempt.recording_day)
        try:
            relative = os.path.relpath(clip_path, day_folder)
        except ValueError:
            return
        if os.path.isabs(relative) or relative == ".." or relative.startswith(".." + os.sep):
            return
        relative = relative.replace(os.sep, "/").replace("\\", "/")
        try:
            result = self._identity_book().confirm_attempt(attempt, relative)
        except Exception as error:
            logger.warning(
                f"Could not record the confirmed Clip for {attempt.username!r}: {error}"
            )
            return
        if result.event_durable:
            self._identity_attempt_confirmed = True
            if not result.published and result.reason:
                logger.warning(result.reason)
        else:
            logger.warning(
                result.reason
                or f"Could not confirm the Clip output for {attempt.username!r}."
            )

    def _finish_identity_attempt(self) -> None:
        attempt = self._active_identity_attempt
        if attempt is None:
            return
        if not self._identity_attempt_confirmed:
            try:
                self._identity_book().finish_unconfirmed(attempt)
            except Exception as error:
                logger.warning(
                    f"Could not record the unconfirmed attempt for "
                    f"{attempt.username!r}: {error}"
                )
        self._active_identity_attempt = None
        self._identity_attempt_confirmed = False
        self._reserved_first_clip_path = None

    def _person_username(self) -> str:
        return self._settings.stream_username or self._settings.person_name

    def _prepare_person_folder(
        self, recording_day: datetime.date
    ) -> Optional[str]:
        """Claim and validate the Person Folder before any Clip is written."""
        if not self._settings.person_name:
            self._active_claim = None
            return clip_folder_for(self._settings, recording_day)
        result = self._claim_book().prepare(
            recording_day,
            self._person_username(),
            self._settings.person_name,
        )
        if not result.ok or result.claim is None:
            logger.error(result.reason)
            self._active_claim = None
            return None
        claim = result.claim
        if claim.clean_name != self._settings.person_name:
            updates = {"person_name": claim.clean_name}
            if self._settings.clip_name_prefix:
                updates["clip_name_prefix"] = claim.clean_name + "_"
            self._settings = replace(self._settings, **updates)
        self._active_claim = claim
        return claim.folder_path

    def _reserve_first_clip(self, folder: str, moment: datetime.datetime):
        self._reserved_first_clip_path = None
        filename = _first_clip_filename(
            self._settings, self._recording_day, moment
        )
        result = self._claim_book().reserve_clip(
            self._recording_day or moment.date(),
            folder,
            filename,
            self._clip_owner,
            self._person_username() if self._settings.person_name else "",
        )
        if result.ok:
            self._reserved_first_clip_path = os.path.abspath(
                os.path.join(folder, filename)
            )
        return result

    def _close_clip_for_new_day(
        self, recording_day: datetime.date, folder: str
    ) -> None:
        """Close the open Clip so a fresh one can start in a new Day Folder.

        This is the one place the folder ever changes. The Clip that was open
        finishes in the folder it started in, so the old Day Folder keeps what
        it holds and this run never writes there again. Called only while a
        child is running, from :meth:`start` or
        :meth:`begin_new_day_if_needed`.
        """
        logger.info(
            f"The Recording Day changed from {self._recording_day} to "
            f"{recording_day}; closing the current Clip and starting a new one "
            f"in '{folder}'."
        )
        self.stop()

    def _note_launch_held(self, reason: str) -> None:
        self._last_launch_held = True
        self._last_launch_hold_reason = reason or "launch held by the recording policy"
        logger.debug(f"Recording launch held: {self._last_launch_hold_reason}")

    def _admission_hold_reason(self) -> Optional[str]:
        """Return a safe hold reason from the caller's launch gate, or None."""
        check = self._settings.launch_admission
        if check is None:
            return None
        try:
            reason = check()
        except Exception as error:
            # Never expose a raw exception text that might carry a secret or
            # body; hold safely instead.
            logger.error(
                "Could not check the recording policy before launch (%s); "
                "holding the launch.",
                type(error).__name__,
            )
            return "the recording policy check failed"
        if reason:
            return str(reason)
        return None

    @property
    def last_launch_held(self) -> bool:
        return self._last_launch_held

    @property
    def last_launch_hold_reason(self) -> Optional[str]:
        return self._last_launch_hold_reason

    def _launch_child(self, moment: datetime.datetime) -> str:
        """Spawn under held recording exclusion, releasing it on failure."""
        if not self._retry_unconfirmed_exit():
            self._note_launch_held(
                "the previous recording has not been confirmed exited"
            )
            return _LAUNCH_HELD
        if self._exclusion_admission is None and not self.is_running():
            day = self._recording_day or recording_day_for(
                self._settings, moment
            )
            prepared, admission, exclusion_hold = self._acquire_and_prepare(
                day
            )
            if admission is None:
                if exclusion_hold:
                    self._note_launch_held(exclusion_hold)
                    return _LAUNCH_HELD
                return _LAUNCH_FAILED
            self._clip_folder = prepared
            self._exclusion_admission = admission
        outcome = self._launch_child_inner(moment)
        if outcome != _LAUNCH_LAUNCHED:
            self._release_admission()
        return outcome

    def _launch_child_inner(self, moment: datetime.datetime) -> str:
        """Spawn one child or return launched, failed, or held."""
        self._last_launch_held = False
        self._last_launch_hold_reason = None
        if not self._settings.stream_url:
            logger.error(
                "Cannot start recording: the stream address is empty. "
                "Set RECORD_STREAM_URL to the stream address."
            )
            return _LAUNCH_FAILED

        if self.is_running():
            logger.debug("Recorder is already running; not starting a second one.")
            return _LAUNCH_LAUNCHED

        hold = self._admission_hold_reason()
        if hold is not None:
            self._note_launch_held(hold)
            return _LAUNCH_HELD

        folder = self._clip_folder or self._settings.output_dir
        if self._settings.person_name:
            if self._active_claim is None:
                logger.error(
                    "Could not start recording: the Person Folder claim is missing."
                )
                return _LAUNCH_FAILED
            ok, reason = self._claim_book().verify(self._active_claim)
            if not ok:
                logger.error(reason)
                return _LAUNCH_FAILED
            folder = self._active_claim.folder_path
        else:
            try:
                os.makedirs(folder, exist_ok=True)
            except OSError as error:
                logger.error(f"Could not create the folder '{folder}': {error}")
                return _LAUNCH_FAILED

        identity_day = self._recording_day or recording_day_for(
            self._settings, moment
        )
        if self._identity_enabled():
            raw_id = self._settings.telegram_user_id
            if raw_id not in (None, "") and canonical_telegram_user_id(raw_id) is None:
                logger.error(
                    "Cannot start recording: the Publisher ID is malformed."
                )
                return _LAUNCH_FAILED
            telegram_user_id = self._frozen_telegram_user_id()
            username = self._person_username()
            if telegram_user_id is not None:
                claim_result = self._claim_book().reserve_identity(
                    identity_day, username, telegram_user_id
                )
                if not claim_result.ok:
                    logger.error(claim_result.reason)
                    return _LAUNCH_FAILED
            try:
                self._identity_book().reconcile_day(identity_day)
            except Exception as error:
                logger.warning(
                    f"Could not reconcile the recording identity CSV: {error}"
                )

        # Note what is already in the folder: those files belong to an earlier
        # run and are never announced. One closing scan builds the set directly,
        # so no second full listing is taken.
        self._clips_at_start = self._snapshot_clip_names(folder) or set()

        # Stream Check: pick the newest segment that really exists, on the
        # first start and on every reconnection. It never raises and fell back
        # to the default position when it could not tell.
        start_index = choose_live_start_index(self._settings.stream_url)

        command = build_ffmpeg_command(
            self._settings, start_index, folder, self._recording_day
        )
        # Recheck the launch gate immediately before launching, even after a
        # slow Stream Check or a background policy change.
        hold = self._admission_hold_reason()
        if hold is not None:
            self._note_launch_held(hold)
            return _LAUNCH_HELD
        launch_wall = None
        if self._identity_enabled():
            try:
                launch_wall = recording_identity.local_now()
            except Exception as error:
                logger.warning(
                    f"Could not read the local launch time: {error}"
                )
        reservation = self._reserve_first_clip(
            folder, launch_wall if launch_wall is not None else moment
        )
        if not reservation.ok:
            logger.error(reservation.reason)
            return _LAUNCH_FAILED
        identity_attempt = None
        if self._identity_enabled():
            try:
                started_at = recording_identity.format_started_at(
                    launch_wall if launch_wall is not None
                    else recording_identity.local_now()
                )
                day_folder = self._identity_book().day_folder_path(identity_day)
                identity_attempt = self._identity_book().begin_attempt(
                    identity_day,
                    self._person_username(),
                    self._frozen_telegram_user_id(),
                    started_at,
                    day_folder,
                )
            except Exception as error:
                logger.warning(
                    f"Could not begin the recording identity attempt: {error}"
                )
                identity_attempt = None
        admission = self._exclusion_admission
        if admission is None:
            logger.error(
                "Could not start recording: recording exclusion is not held."
            )
            return _LAUNCH_FAILED
        problem = admission.verify()
        if problem:
            logger.error(
                f"Could not start recording: recording safety is no longer "
                f"valid ({problem})."
            )
            self._note_launch_held(problem)
            return _LAUNCH_HELD
        try:
            with admission.child_spawn_options() as spawn_options:
                child = subprocess.Popen(
                    command,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    cwd=_START_DIRECTORY,
                    **spawn_options,
                )
        except Exception as error:
            if identity_attempt is not None:
                try:
                    self._identity_book().mark_attempt_failed(identity_attempt)
                except Exception:
                    pass
            logger.error(
                f"Could not start the recorder program "
                f"'{self._settings.ffmpeg_path}': {error}"
            )
            self._child = None
            return _LAUNCH_FAILED

        self._active_identity_attempt = identity_attempt
        self._identity_attempt_confirmed = False
        self._child = child
        self._child_identity = handoff.identity_for_handle(child)
        # Straight after the spawn: this child must end when this program
        # ends, however it ends, including a hard kill.
        _children_job.place(child)
        self._started_at = moment
        self._start_output_reader(child)
        logger.info(
            f"Recording started: a new Clip every {self._settings.clip_seconds} "
            f"seconds in '{folder}'."
        )
        return _LAUNCH_LAUNCHED

    @staticmethod
    def _child_exit_confirmed(child) -> bool:
        try:
            return child.poll() is not None
        except Exception:
            return False

    def _start_child(self, moment: datetime.datetime) -> bool:
        """Spawn the child in the folder this run already holds, and report it."""
        return self._launch_child(moment) == _LAUNCH_LAUNCHED

    def stop(self) -> bool:
        """Stop the recorder gracefully and never raise.

        The child is first asked to quit (the quit key on its input) so the
        open Clip is closed and playable, then terminated if it lingers, then
        killed. Always ends with no child. Returns whether a child was closed;
        a recorder that was never running returns False. This is the plain
        stop (Recording Stop); it leaves the disk-stop latch alone. The
        Current Clip name is forgotten, so the next start announces its own
        file once more.
        """
        self._retry_at = None
        self._confirm_identity_output()

        child = self._child
        self._child = None
        self._child_identity = None
        closed = False
        confirmed_exit = child is None
        if child is not None:
            try:
                closed = self._shut_down(child)
            except Exception as error:
                logger.error(
                    f"Unexpected problem while stopping the recorder: {error}"
                )
                closed = False
            confirmed_exit = self._child_exit_confirmed(child)
            if closed and not confirmed_exit and not hasattr(child, "wait"):
                # Test doubles may lack a real wait handle; a real child always
                # has one, and an unconfirmed real stop keeps its holds.
                confirmed_exit = True
            self._confirm_identity_output()
        if confirmed_exit:
            self._unconfirmed_child = None
            self._release_admission()
        else:
            self._unconfirmed_child = child
        self._finish_identity_attempt()
        self._flush_identity_attempts()
        self._last_clip = None
        self._clips_at_start = set()
        # A normal stop never dumps the child's last words; forget the reader.
        self._reader = None
        return closed

    # ------------------------------------------------------------------
    # Planned Windows reboot handoff: verified cooperative stop
    # ------------------------------------------------------------------

    def child_identity(self) -> Optional[handoff.ProcessIdentity]:
        """Return the positive identity of the live child, or None."""
        if self._child is None:
            return None
        return self._child_identity

    def _flush_identity_attempts(self) -> bool:
        """Retry the identity CSV for the active day; events stay durable."""
        if not self._identity_enabled() or self._recording_day is None:
            return True
        try:
            return bool(self._identity_book().retry_publish(self._recording_day))
        except Exception as error:
            logger.warning(
                f"Could not flush the recording identity CSV: {error}. "
                "Confirmed events stay durable for replay."
            )
            return False

    def flush_identity(self) -> bool:
        """Confirm any output and publish the CSV, preserving durable events."""
        self._confirm_identity_output()
        self._finish_identity_attempt()
        self._flush_identity_attempts()
        return True

    def forced_stop_interruption(self) -> dict:
        """Describe the work a forced stop interrupts, without inventing output."""
        attempt = self._active_identity_attempt
        day = self._recording_day or (
            attempt.recording_day if attempt is not None else None
        )
        return {
            "recorder": "screen/long-living recording"
            if not self._settings.person_name
            else "List Recording child",
            "recording_day": day.isoformat() if day is not None else "",
            "clip_folder": self._clip_folder or "",
            "current_clip": self._last_clip or "",
            "username": (
                attempt.username
                if attempt is not None
                else self._person_username()
            ),
        }

    def prepare_forced_stop(self) -> None:
        """Persist interrupted-work status without claiming a clean Clip close.

        A still-unconfirmed attempt is recorded as unconfirmed (no CSV row is
        fabricated); any previously confirmed event stays durable and its CSV
        publication is retried without harming the last complete CSV.
        """
        try:
            self._finish_identity_attempt()
        except Exception as error:
            logger.warning(
                f"Could not record the interrupted recording attempt: {error}"
            )
        try:
            self._flush_identity_attempts()
        except Exception as error:
            logger.warning(
                f"Could not retry the recording identity CSV: {error}"
            )

    def finish_forced_stop(self) -> None:
        """Forget the handle only after a verified forced exit."""
        self._child = None
        self._unconfirmed_child = None
        self._release_admission()
        self._child_identity = None
        self._reader = None
        self._last_clip = None
        self._clips_at_start = set()
        self._retry_at = None
        self._active_identity_attempt = None
        self._identity_attempt_confirmed = False
        self._reserved_first_clip_path = None

    def stop_cooperatively(self, timeout_seconds: float) -> bool:
        """Ask the child to quit and verify it actually left; never force-kill.

        This is the planned-reboot clean stop: it writes the recorder's own quit
        key and waits no longer than *timeout_seconds*. It never falls back to
        terminate or kill. On success the child handle and identity are cleared
        and the identity CSV is flushed or its confirmed events left durable; on
        failure the live handle is kept so ordinary work can still observe the
        surviving child and never starts a duplicate.
        """
        self._retry_at = None
        self._confirm_identity_output()
        child = self._child
        if child is None:
            self._finish_identity_attempt()
            self._flush_identity_attempts()
            return True

        identity = self._child_identity
        exited = child.poll() is not None
        if not exited:
            try:
                timeout = max(0.0, float(timeout_seconds))
                self._request_quit(child, timeout=timeout)
            except Exception as error:
                logger.debug(f"Could not ask the recorder to quit: {error}")
            exited = child.poll() is not None

        if not exited:
            self._confirm_identity_output()
            return False

        if identity is not None and identity.create_time is not None:
            gone, reason = handoff.identity_is_gone(identity)
            if not gone:
                logger.warning(
                    f"The recorder child has not left yet: {reason}."
                )
                return False

        self._child = None
        self._unconfirmed_child = None
        self._release_admission()
        self._child_identity = None
        self._confirm_identity_output()
        self._finish_identity_attempt()
        self._flush_identity_attempts()
        self._last_clip = None
        self._clips_at_start = set()
        self._reader = None
        logger.info("Recorder stopped cooperatively; the current Clip is closed.")
        return True

    def stop_for_disk(self) -> bool:
        """Stop for critically low disk space and block reconnection.

        Sets the disk-stop latch, then stops gracefully. ``supervise`` will
        not reconnect and ``status`` reports ``disk-stop`` until the caller
        explicitly starts again, which clears the latch.
        """
        self._disk_stop = True
        return self.stop()

    def restart(self, moment: datetime.datetime) -> bool:
        """Stop the current child, then start a fresh Clip. Returns the start.

        This is a new start in every respect: the Recording Day is decided
        again, so a restart on a new day opens the Clip in the new Day Folder.
        """
        self.stop()
        return self.start(moment)

    def supervise(self, moment: datetime.datetime) -> None:
        """Reconnect a child that exited on its own, after the configured wait.

        The wait starts when the exit is first noticed, measured on the
        supplied *moment*. Before it elapses the recorder reports
        ``waiting-to-retry``. When it elapses a fresh Clip is started. A
        recorder that was never started is left alone, and a disk stop
        suppresses reconnection until the caller starts again. A recorder that
        has reached its Retry Limit is left alone too: it reports ``gave-up``
        and the "no more attempts" line is written only when that state is
        reached, not once per cycle.

        A child that lived at least ``retry_reset_seconds`` was a good run, so
        its exit starts the failed-attempt count over; each failed
        reconnection then adds one. This never waits on the network or the
        child, beyond a short bounded join used to collect the child's last
        words when it has just exited.

        This is also the call the monitor cycle makes every cycle while
        recording, so the Current Clip is announced from here.
        """
        admission_problem = self._exclusion_admission_problem()
        if admission_problem and self.is_running():
            logger.error(
                f"Recording stopped because recording safety is no longer "
                f"valid: {admission_problem}."
            )
            self._note_launch_held(admission_problem)
            self.stop()
            return
        self._confirm_identity_output()
        if not self.is_running():
            self._finish_identity_attempt()
        if self._identity_enabled() and self._recording_day is not None:
            try:
                self._identity_book().retry_publish(self._recording_day)
            except Exception as error:
                logger.debug(
                    f"Could not retry the recording identity CSV: {error}"
                )
        self._announce_current_clip()

        if self._disk_stop:
            logger.debug("Recorder is stopped for low disk space; not reconnecting.")
            return

        if self.is_running():
            return

        if self._gave_up:
            # Silent on purpose: the one line was written when the limit was
            # reached, and this call runs every cycle.
            return

        if self._started_at is None:
            # Nothing was ever started, so there is nothing to reconnect.
            return

        wait = self._settings.reconnect_seconds

        if self._retry_at is None:
            child = self._child
            if child is None and self._unconfirmed_child is not None:
                if not self._retry_unconfirmed_exit():
                    self._note_launch_held(
                        "the previous recording has not been confirmed exited"
                    )
                    return
            exit_code = child.poll() if child is not None else None
            if child is not None and exit_code is None:
                # The child is still alive; it was not a dropped stream.
                return
            self._child = None
            if child is not None:
                # The child left on its own: its last words explain why.
                self._dump_child_tail()
            self._release_admission()
            if self._child_lived_long_enough(moment):
                # A good run: the next drop gets the full Retry Limit again.
                self._failed_attempts = 0
            self._retry_at = moment + datetime.timedelta(seconds=wait)
            if exit_code is None:
                logger.warning(
                    f"Recorder is no longer running; reconnecting in {wait} seconds."
                )
            else:
                logger.warning(
                    f"Recorder stopped (exit code {exit_code}); "
                    f"reconnecting in {wait} seconds."
                )
            return

        if moment < self._retry_at:
            return

        self._retry_at = None
        if not self._retry_unconfirmed_exit():
            self._note_launch_held(
                "the previous recording has not been confirmed exited"
            )
            self._retry_at = moment
            return
        day = self._recording_day or recording_day_for(
            self._settings, moment
        )
        prepared, admission, exclusion_hold = self._acquire_and_prepare(day)
        if admission is None:
            if exclusion_hold:
                self._note_launch_held(exclusion_hold)
                # Stay due and recheck next cycle: a conflict deferral neither
                # spends nor resets failure attempts or takes a new name.
                self._retry_at = moment
                return
            outcome = _LAUNCH_FAILED
        else:
            self._clip_folder = prepared
            self._exclusion_admission = admission
            outcome = self._launch_child(moment)
        if outcome == _LAUNCH_HELD:
            # Stay due and recheck next cycle: a policy hold neither spends
            # nor resets failure attempts.
            self._retry_at = moment
            return
        if outcome == _LAUNCH_FAILED:
            self._failed_attempts += 1
            if self._reached_retry_limit():
                # One line only, here, where the limit is reached; later
                # cycles fall out above without adding noise.
                self._gave_up = True
                logger.warning(
                    f"Reconnect failed {self._failed_attempts} time(s) in a row "
                    f"and the Retry Limit of {self._settings.retry_limit} is "
                    f"reached; no more attempts will be made."
                )
                return
            self._retry_at = moment + datetime.timedelta(seconds=wait)
            logger.warning(
                f"Reconnect failed; trying again in {wait} seconds."
            )

    # ------------------------------------------------------------------
    # State
    # ------------------------------------------------------------------

    def is_running(self) -> bool:
        """Return True only while a live child exists right now.

        A child that exited counts as not running, even when its handle has
        not been cleaned up yet.
        """
        if self._child is None:
            return False
        return self._child.poll() is None

    def status(self) -> str:
        """Return the recorder's state in plain words.

        A live child is ``running`` even when failures were counted before; the
        disk latch is ``disk-stop``; an exhausted Retry Limit is ``gave-up``;
        a pending reconnect is ``waiting-to-retry``; anything else is
        ``stopped``.
        """
        if self.is_running():
            return STATUS_RUNNING
        if self._disk_stop:
            return STATUS_DISK_STOP
        if self._gave_up:
            return STATUS_GAVE_UP
        if self._retry_at is not None:
            return STATUS_WAITING
        return STATUS_STOPPED

    def current_clip(self) -> Optional[str]:
        """Return the name of the Clip announced most recently, or None.

        Nothing is returned while recording is stopped, so a caller can tell
        "no Current Clip" from "the same Clip as last time".
        """
        if not self.is_running():
            return None
        return self._last_clip

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _child_lived_long_enough(self, moment: datetime.datetime) -> bool:
        """Return True when the child that just left outlived the reset window.

        The moment it started is remembered; a run at least
        ``retry_reset_seconds`` long counts as good, so the next drop gets the
        full Retry Limit again. A recorder that never started gives False.
        """
        if self._started_at is None:
            return False
        lived = (moment - self._started_at).total_seconds()
        return lived >= self._settings.retry_reset_seconds

    def _reached_retry_limit(self) -> bool:
        """Return True when no further reconnection attempt may be made.

        No limit (the automator's case) is endless reconnection, so it is
        never reached.
        """
        limit = self._settings.retry_limit
        if limit is None:
            return False
        return self._failed_attempts >= limit

    def _start_output_reader(self, child) -> None:
        """Read the child's error stream on a daemon thread.

        A child without a readable stream (a fake, or a pipe that could not be
        made) simply gets no reader. Any failure is a debug note: reading the
        child's words must never disturb recording.
        """
        stream = getattr(child, "stderr", None)
        if stream is None:
            self._reader = None
            return
        try:
            reader = ChildOutputReader(stream)
            reader.start()
        except Exception as error:
            logger.debug(f"Could not read the recorder's output: {error}")
            self._reader = None
            return
        self._reader = reader

    def _dump_child_tail(self) -> None:
        """Log the child's remembered last lines after an unexpected exit.

        A brief, bounded join lets the reader finish the lines already in the
        pipe. Nothing is logged when no reader ran or nothing was remembered.
        """
        reader = self._reader
        self._reader = None
        if reader is None:
            return
        try:
            reader.join(timeout=CHILD_TAIL_JOIN_SECONDS)
        except Exception as error:
            logger.debug(f"Could not wait for the recorder's output reader: {error}")
        try:
            tail = reader.tail()
        except Exception as error:
            logger.debug(f"Could not read the recorder's remembered output: {error}")
            return
        if not tail:
            return
        logger.warning(
            "Recorder output before it stopped on its own "
            f"(last {len(tail)} line(s)):\n" + "\n".join(tail)
        )

    def _announce_current_clip(self) -> None:
        """Log the newest Clip name once each time it changes.

        Called from ``supervise``, i.e. once per monitor cycle while
        recording. Only a live child is considered, so a stopped or
        reconnecting recorder announces nothing. Any failure here is a debug
        note: watching the output folder must never disturb recording.
        """
        try:
            if not self.is_running():
                return

            newest = self._newest_clip_name()
            if newest is None or newest == self._last_clip:
                return

            self._last_clip = newest
            logger.info(f"Recording the current Clip: '{newest}'.")
        except Exception as error:
            logger.debug(f"Could not check for the current Clip: {error}")

    def _newest_clip_name(self) -> Optional[str]:
        """Return the newest Clip name written by this run, or None.

        Files that were already in the folder when the run started are
        skipped, so only a name appearing afterwards counts. When a Clip-name
        prefix is set, only files led by it count: the folder may hold the
        automator's own Clips or older flat list Clips, and announcing somebody
        else's file would name the wrong Clip. The folder is scanned once,
        keeping only the lexicographically best fresh name, never a list of all
        candidates. A failed scan, even partway through, closes the iterator,
        is a debug note, and gives None; it never raises.
        """
        folder = self._clip_folder or self._settings.output_dir
        prefix = self._settings.clip_name_prefix
        newest: Optional[str] = None
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    name = entry.name
                    if name in self._clips_at_start:
                        continue
                    if not name.startswith(prefix):
                        continue
                    # Names are timestamps, so the largest name is the newest
                    # file. Keeping the best so far keeps the scan's temporary
                    # space constant however large the folder is.
                    if newest is None or name > newest:
                        newest = name
        except OSError as error:
            logger.debug(
                f"Could not read the output folder '{folder}': {error}"
            )
            return None
        return newest

    def _snapshot_clip_names(self, folder: str) -> Optional[set]:
        """Return the exact pre-existing names in *folder*, or None.

        The snapshot is built straight from one closing directory scan, so it
        matches what a full listing would have held without an extra copy of
        the names. A missing folder, a folder that is really a file, or a
        denied read is a quiet debug note: the recorder keeps running either
        way.
        """
        try:
            with os.scandir(folder) as entries:
                return {entry.name for entry in entries}
        except OSError as error:
            logger.debug(
                f"Could not read the output folder '{folder}': {error}"
            )
            return None

    def _shut_down(self, child) -> bool:
        """Quit, then terminate, then kill *child*. Each step is guarded."""
        if self._request_quit(child):
            logger.info("Recorder stopped; the current Clip is closed.")
            return True

        logger.warning("Recorder did not quit in time; terminating it.")
        try:
            child.terminate()
            child.wait(timeout=TERMINATE_TIMEOUT_SECONDS)
            return True
        except Exception as error:
            logger.debug(f"Terminate did not end the recorder: {error}")

        logger.warning("Recorder still running after terminate; killing it.")
        try:
            child.kill()
            child.wait(timeout=TERMINATE_TIMEOUT_SECONDS)
        except Exception as error:
            logger.debug(f"Kill did not end the recorder: {error}")
        return True

    @staticmethod
    def _request_quit(child, timeout: Optional[float] = None) -> bool:
        """Ask the child to quit and wait up to *timeout*. True once it left."""
        try:
            if child.stdin is not None:
                child.stdin.write(b"q")
                child.stdin.flush()
        except Exception as error:
            logger.debug(f"Could not ask the recorder to quit: {error}")

        wait_seconds = QUIT_TIMEOUT_SECONDS if timeout is None else timeout
        try:
            child.wait(timeout=wait_seconds)
            return True
        except Exception:
            return False
