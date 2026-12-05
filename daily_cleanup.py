"""Run the Daily Cleanup by hand on exactly one Day Folder.

This is the thin entry program: it reads the command line, sets up the log, asks
the engine to clean one day, prints what happened, and ends with one of three
codes. It holds no cleanup logic of its own — the shared engine owns the note,
the names, the recycle call, and the size checks — so the automatic run that
ticket 08 adds can call the same engine without drifting.

Point it at a Day Folder:

    python daily_cleanup.py "D:\\Recordings\\Clips-20260105"

Ask whether this machine is ready, changing nothing:

    python daily_cleanup.py --check-cleanup "D:\\Recordings\\Clips-20260105"

``--check`` is accepted as the same switch, for a shorter hand-typed command.

The check switch follows the automator's own ``--check-obs`` precedent: one
read-only report, one exit code, nothing opened, started, or stopped.

Exit codes are the only three a script can read:

* ``0`` the day is complete,
* ``1`` the run stopped or was refused, so the day is unfinished,
* ``2`` the input was not usable (not a folder, not a Day Folder, bad argument).

The log goes beside this program, rotating at a size cap, and is mirrored to the
console the way the other programs do it. Nothing is written inside the Day
Folder except the note and the day's own files.
"""

import argparse
import logging
import logging.handlers
import os
import sys
from typing import Optional, Sequence

from dotenv import load_dotenv

import config
import streams_config
from cleanup_engine import (
    EXIT_BAD_INPUT,
    EXIT_COMPLETE,
    EXIT_STOPPED,
    DayCleanup,
    DayResult,
    disk_rule_from_settings,
    recording_day_from_folder_name,
)

# The log sits beside the program, like the automator's and the List Recorder's.
LOG_FILE_NAME = "cleanup.log"
LOG_FORMAT = "%(asctime)s [%(levelname)s] %(message)s"
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 5

# The check switch, named after the automator's own ``--check-obs``: a switch
# that asks one question and changes nothing. ``--check`` is kept as a short
# form for a person typing it by hand.
CHECK_SWITCH = "--check-cleanup"
CHECK_SWITCH_SHORT = "--check"

logger = logging.getLogger(__name__)


def program_folder() -> str:
    """Return the folder this program lives in, so the log lands beside it."""
    return os.path.dirname(os.path.abspath(__file__))


def log_file_path() -> str:
    """Return the full path of the rotating log beside the program.

    A separate function so a test can point the log at its own temporary
    folder instead of writing beside the program.
    """
    return os.path.join(program_folder(), LOG_FILE_NAME)


def log_level_value() -> int:
    """Return the logging level named by ``LOG_LEVEL``, defaulting to INFO."""
    name = config.parse_log_level(os.getenv("LOG_LEVEL", "INFO"))
    return getattr(logging, name, logging.INFO)


def configure_logging(level: Optional[int] = None) -> None:
    """Log to a rotating file beside the program and to the console.

    The cap is the one the shared brief decided: five megabytes per file, five
    kept copies. The console is mirrored, so a human running the cleanup by hand
    sees the same trail that lands in the file.
    """
    root = logging.getLogger()
    if any(getattr(handler, "_daily_cleanup_handler", False) for handler in root.handlers):
        # A second call would double every line; only this program's own handler
        # is checked, because another program (or the test runner) may have
        # installed handlers of its own.
        return

    root.setLevel(log_level_value() if level is None else level)
    formatter = logging.Formatter(LOG_FORMAT)

    log_path = log_file_path()
    log_folder = os.path.dirname(log_path)
    if log_folder:
        os.makedirs(log_folder, exist_ok=True)
    file_handler = logging.handlers.RotatingFileHandler(
        log_path,
        maxBytes=LOG_MAX_BYTES,
        backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    file_handler._daily_cleanup_handler = True
    root.addHandler(file_handler)

    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    # The report is this program's output, so the mirror goes to the standard
    # output: a person running it by hand reads it, and a script that captures
    # standard output gets the same summary the note holds.
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(formatter)
    console_handler._daily_cleanup_handler = True
    root.addHandler(console_handler)


def build_parser() -> argparse.ArgumentParser:
    """Return the command-line parser for the hand run.

    The Day Folder is optional on the command line and required for a real run:
    ``--check`` alone is a useful question ("is this machine ready?"), while a
    run with no folder has nothing to clean. argparse's own error exit is code
    2, which is exactly the bad-input code.
    """
    parser = argparse.ArgumentParser(
        prog="daily_cleanup.py",
        description=(
            "Close, tidy, and report one Day Folder. Point it at the folder of "
            "the day to clean."
        ),
    )
    parser.add_argument(
        "day_folder",
        nargs="?",
        help="the Day Folder to clean, for example D:\\Recordings\\Clips-20260105",
    )
    parser.add_argument(
        CHECK_SWITCH,
        CHECK_SWITCH_SHORT,
        dest="check",
        action="store_true",
        help=(
            "report whether this machine is ready to clean, and change nothing"
        ),
    )
    return parser


def is_day_folder(path: str) -> bool:
    """Return True when *path* is a folder whose name carries a Recording Day."""
    return os.path.isdir(path) and recording_day_from_folder_name(
        os.path.basename(os.path.normpath(path))
    ) is not None


def print_readiness(engine: DayCleanup) -> int:
    """Print the readiness report and return the exit code it earns.

    Nothing is changed: the report is the engine's answer to whether the
    recording tool can do the work, whether the recycle helper loads, and
    whether the Day Folder accepts a file. Code 0 means ready, 1 means not.
    """
    readiness = engine.check_readiness()
    logger.info("Readiness check; nothing will be changed.")
    for line in readiness.lines:
        logger.info(line)
    logger.info(
        "Ready to clean." if readiness.ready else "Not ready to clean; see the lines above."
    )
    return EXIT_COMPLETE if readiness.ready else EXIT_STOPPED


def print_result(result: DayResult) -> None:
    """Print the day's summary and every line the run left behind.

    The wording is the note's own, so a human comparing the console with the
    note sees the same numbers. The screen-Clip count is a single line and then
    silence, because those files are never touched.
    """
    for message in result.messages:
        logger.info(message)

    summary = result.summary
    if summary is not None:
        logger.info(summary.note_line())
        logger.info(f"screen Clips left untouched: {summary.screen_clips}")

    logger.info(result.ending_line())


def run_hand_run(day_folder: str) -> int:
    """Clean one Day Folder and return the exit code the run earns.

    The disk levels are read once here from the same settings the List Recorder
    obeys, so the cleanup keeps the same room clear for recording that the
    recording guard itself demands.
    """
    rule = disk_rule_from_settings()
    engine = DayCleanup(
        day_folder,
        tool_path=tool_path_from_settings(),
        disk_warn_bytes=rule.warn_bytes,
        disk_stop_bytes=rule.stop_bytes,
    )
    result = engine.run()
    print_result(result)
    return result.exit_code


def tool_path_from_settings() -> str:
    """Return the recording tool the settings name, defaulting to ``ffmpeg``.

    The cleanup reads no other setting: a Day Folder is self-describing. The
    tool's location is the one thing it cannot learn from the folder, and the
    name comes from the same environment file the other programs read.
    """
    return config.parse_text(
        os.getenv("STREAMS_FFMPEG_PATH", streams_config.DEFAULT_FFMPEG_PATH),
        streams_config.DEFAULT_FFMPEG_PATH,
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Read the command line, do one thing, and return the exit code.

    ``argv`` is passed in by tests; ``None`` means the real command line.
    """
    arguments = build_parser().parse_args(
        list(sys.argv[1:]) if argv is None else list(argv)
    )
    configure_logging()

    day_folder = arguments.day_folder
    if arguments.check:
        if day_folder is not None and not os.path.isdir(day_folder):
            logger.error(f"'{day_folder}' is not a folder, so it cannot be checked.")
            return EXIT_BAD_INPUT
        engine = DayCleanup(day_folder, tool_path=tool_path_from_settings())
        return print_readiness(engine)

    if day_folder is None:
        logger.error(
            "No Day Folder was given. Point the cleanup at one Day Folder, for "
            "example D:\\Recordings\\Clips-20260105."
        )
        return EXIT_BAD_INPUT
    if not os.path.isdir(day_folder):
        logger.error(f"'{day_folder}' is not a folder, so nothing was cleaned.")
        return EXIT_BAD_INPUT
    if not is_day_folder(day_folder):
        logger.error(
            f"'{os.path.basename(os.path.normpath(day_folder))}' does not end in "
            f"a Recording Day's date, so it is not a Day Folder. Nothing was "
            f"cleaned."
        )
        return EXIT_BAD_INPUT

    return run_hand_run(day_folder)


if __name__ == "__main__":
    load_dotenv()
    sys.exit(main())
