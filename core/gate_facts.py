"""Fresh facts about the machine for the Processing Gate.

This module owns only two readers: how many recorder children are alive right
now, and whether the clock is inside an Allowed Period of the shared Schedule
file. Each answer is read fresh on every call. Any fault comes back as "cannot
read" (``None``) and never raises; no decision is made here.
"""

import datetime
import os
import re
from typing import Callable, Optional

import psutil

from . import schedule
from .schedule import SCHEDULE_FILENAME, ScheduleError
from .paths import PROJECT_ROOT


DEFAULT_SCHEDULE_PATH = os.path.join(PROJECT_ROOT, SCHEDULE_FILENAME)

_LIVE_STREAM_PREFIXES = (
    "http://",
    "https://",
    "rtmp://",
    "rtmps://",
    "rtsp://",
)

_STRFTIME_PATTERN = re.compile(r"%[A-Za-z]")

_PER_PROCESS_ERRORS = (
    psutil.NoSuchProcess,
    psutil.AccessDenied,
    psutil.ZombieProcess,
    psutil.TimeoutExpired,
)


def _has_path(output: str) -> bool:
    """Return True when *output* carries a folder part before the file name."""
    if os.path.dirname(output):
        return True
    return "/" in output or "\\" in output


def _is_live_stream(source: object) -> bool:
    """Return True when *source* names a live network stream."""
    if not isinstance(source, str):
        return False
    return source.strip().lower().startswith(_LIVE_STREAM_PREFIXES)


def _is_recording_command(command: object) -> bool:
    """Return True when *command* has the shape of a recorder child.

    The shape is shared by both recorder kinds: a live stream as the input, a
    ``-f segment`` file writer, and a timestamped Clip pattern as the last
    argument. A cleanup child has none of these together and never matches.
    """
    if not isinstance(command, list) or len(command) < 2:
        return False

    has_segment_format = any(
        command[index] == "-f" and command[index + 1] == "segment"
        for index in range(len(command) - 1)
    )
    if not has_segment_format:
        return False

    has_live_input = any(
        command[index] == "-i" and _is_live_stream(command[index + 1])
        for index in range(len(command) - 1)
    )
    if not has_live_input:
        return False

    output = command[-1]
    if not isinstance(output, str) or not output:
        return False
    if not _has_path(output):
        return False
    return _STRFTIME_PATTERN.search(output) is not None


def count_recordings(process_iter=None) -> Optional[int]:
    """Return how many recorder children are alive right now, or None.

    Every recorder child of both kinds is counted, matched only by its command
    shape. A process Windows refuses to describe is skipped; when the process
    table itself cannot be read the answer is None. This never raises.
    """
    try:
        if process_iter is None:
            process_iter = psutil.process_iter
        processes = process_iter(["name", "cmdline"])
        count = 0
        for proc in processes:
            try:
                info = proc.info
                if not isinstance(info, dict):
                    continue
                cmdline = info.get("cmdline")
            except _PER_PROCESS_ERRORS:
                continue
            except Exception:
                continue

            if not isinstance(cmdline, list):
                continue
            if _is_recording_command(cmdline):
                count += 1
        return count
    except Exception:
        return None


class ScheduleFacts:
    """Answers whether the clock is inside an Allowed Period right now.

    The shared Schedule file is re-read on every call, with the moment supplied
    by *now* (``datetime.datetime.now`` by default). A missing file reads True
    (always inside). A broken edit keeps the last good reading; before any good
    reading it reads True. Other read faults answer None. This never raises.
    """

    def __init__(
        self,
        path: str = DEFAULT_SCHEDULE_PATH,
        now: Optional[Callable[[], datetime.datetime]] = None,
    ) -> None:
        self._path = path
        self._now = now if now is not None else datetime.datetime.now
        self._last_good = None
        self._has_last_good = False

    def file_exists(self) -> bool:
        """Return True when the Schedule file named by the settings is present."""
        try:
            return os.path.isfile(self._path)
        except OSError:
            return False

    def inside_allowed_period(self) -> Optional[bool]:
        """Return True inside an Allowed Period, False outside, or None."""
        try:
            moment = self._now()
        except Exception:
            return None

        try:
            loaded = schedule.load_schedule(self._path)
        except ScheduleError:
            if not self._has_last_good:
                return True
            if self._last_good is None:
                return True
            try:
                return self._last_good.is_allowed(moment)
            except Exception:
                return None
        except OSError:
            return None
        except Exception:
            return None

        if loaded is None:
            self._last_good = None
            self._has_last_good = True
            return True

        try:
            answer = loaded.is_allowed(moment)
        except Exception:
            return None
        self._last_good = loaded
        self._has_last_good = True
        return answer
