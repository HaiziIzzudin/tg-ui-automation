"""The one logging setup the cleanup-side programs share.

The project has more than one program that writes a log file beside itself, and
they must not drift: the same line format, the same size cap, the same kept
copies, and the same UTF-8 handling, so one habit reads every log and a non-Latin
Clean Name survives. This module holds that shape once; each program passes its
own file name and level and owns nothing else about logging.

The cap and the kept copies are the numbers the shared brief fixed: five
megabytes per file, five kept copies. A daily unattended job writing an uncapped
log would slowly become the disk problem it exists to report on, while the day
note inside each Day Folder is tiny and stays forever — that note is the record
of truth, and the log is only for diagnosis.

What it deliberately does not do: it never deletes a log, never moves one aside
by hand, and never installs a second console handler for a program that already
installed one. A second call for the same program is a no-op, marked by the tag
the caller passes, because a doubled handler doubles every line.

The automator and the List Recorder predate this module and keep their own setup.
They are long-running consoles whose log has never rotated; changing them is a
different job from the one this module was written for.
"""

import logging
import logging.handlers
import os
import sys
from typing import Optional

# The line format every program in this project writes: date, time to the
# millisecond, level in square brackets, message.
LOG_FORMAT = "%(asctime)s [%(levelname)s] %(message)s"

# Five megabytes per file, five kept copies. Decided in the shared brief; see the
# module docstring for why the log is capped at all.
DEFAULT_MAX_BYTES = 5 * 1024 * 1024
DEFAULT_BACKUP_COUNT = 5


def configure_logging(
    log_path: str,
    *,
    level: int = logging.INFO,
    tag: str,
    max_bytes: int = DEFAULT_MAX_BYTES,
    backup_count: int = DEFAULT_BACKUP_COUNT,
) -> None:
    """Send log lines to a rotating file at *log_path* and to the console.

    *tag* is how this module recognises its own handlers on a second call: only
    handlers carrying the same tag are skipped, so a program that took over the
    root logger (or a test runner with its own capture) is left alone. Anything
    else would double every line.

    The console is mirrored, so a human running a program by hand sees the same
    trail that lands in the file. Both streams are set to UTF-8 with replacement,
    so a name the machine's console cannot draw is written as a placeholder
    rather than killing the run.
    """
    root = logging.getLogger()
    if any(getattr(handler, "_log_setup_tag", None) == tag for handler in root.handlers):
        return

    # The Windows console must be prepared before the logging handler binds
    # the stream.  This module also ships in the Android bundle without the
    # Windows color module, so the lookup is optional and harmless there.
    terminal_color = None
    if sys.platform == "win32":
        try:
            from core import terminal_color as terminal_color_module
        except Exception:
            terminal_color = None
        else:
            terminal_color = terminal_color_module
            terminal_color.prepare_console()

    root.setLevel(level)
    formatter = logging.Formatter(LOG_FORMAT)

    folder = os.path.dirname(log_path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    file_handler = logging.handlers.RotatingFileHandler(
        log_path,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    file_handler._log_setup_tag = tag
    root.addHandler(file_handler)

    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    # The report is the program's output, so the mirror goes to standard output:
    # a person running it by hand reads it, and a script that captures standard
    # output gets the same summary the note holds.  The file handler above is
    # always plain; only the console handler may add labels' accents.
    if terminal_color is not None:
        console_handler = terminal_color.make_console_handler(
            sys.stdout, formatter
        )
    else:
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setFormatter(formatter)
    console_handler._log_setup_tag = tag
    root.addHandler(console_handler)


def level_from_name(name: Optional[str], default: int = logging.INFO) -> int:
    """Return the logging level *name* asks for, or *default* when it names none."""
    if not name:
        return default
    return getattr(logging, str(name).upper(), default)
