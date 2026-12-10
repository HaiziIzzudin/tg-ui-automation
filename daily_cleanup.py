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
console the way the other programs do it. This program and the one-off move share
one logging setup, so every log in the project has the same line format, the same
five-megabyte cap, and the same five kept copies; a non-Latin Clean Name survives
both ways. The log is for diagnosis, and the day note inside each Day Folder is
the record of truth, because it survives the log rotating away.

Nothing is written inside the Day Folder except the note and the day's own files:
no per-day log file ever lands there, because it would add a non-Clip name to the
folder the merge reads. The day note keeps the day's summary block forever, and
the hand run prints that same block plus one clear pass-or-fail ending.
"""

import argparse
import logging
import os
import sys
from typing import Optional, Sequence

from dotenv import load_dotenv

import config
import index_rebuild
import logging_setup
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
# The line format and the cap come from the one shared setup, so every log in
# this project reads the same way. The names are kept here because the programs
# and their tests refer to them.
LOG_FORMAT = logging_setup.LOG_FORMAT
LOG_MAX_BYTES = logging_setup.DEFAULT_MAX_BYTES
LOG_BACKUP_COUNT = logging_setup.DEFAULT_BACKUP_COUNT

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
    logging_setup.configure_logging(
        log_file_path(),
        level=log_level_value() if level is None else level,
        tag="daily_cleanup",
        max_bytes=LOG_MAX_BYTES,
        backup_count=LOG_BACKUP_COUNT,
    )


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
    """Print the day's summary, every line the run left behind, and the ending.

    The summary block is the same block the day note now carries, sentence for
    sentence, so a human comparing the console with the folder sees one wording
    rather than two. The screen-Clip count appears once inside that block and the
    report says nothing else about those files, because they are never touched.
    The accepted limit of every recording closes the block, so a short Clip is
    read as "the recorder stopped" rather than as a bug here.
    """
    for message in result.messages:
        logger.info(message)

    summary = result.summary
    if summary is not None:
        logger.info("Day summary")
        for line in summary.report_lines():
            logger.info(f"  {line}")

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
        untrunc_path=untrunc_path_from_settings(),
        disk_warn_bytes=rule.warn_bytes,
        disk_stop_bytes=rule.stop_bytes,
        empty_clips=empty_clips_from_settings(),
        pictureless_day_file=pictureless_day_file_from_settings(),
        thin_days=thin_days_from_settings(),
        stray_day_file=stray_day_file_from_settings(),
        leftover_originals=leftover_originals_from_settings(),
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


def empty_clips_from_settings() -> str:
    """Return what to do with a Clip that holds nothing that was ever recorded.

    The default is ``drop``: the Clip is left out of the day and named in the day
    note. ``CLEANUP_EMPTY_CLIPS=keep`` restores the behaviour every earlier
    release had, with no rebuild. An unknown word warns once and means the
    default, exactly as every other setting does.
    """
    return config.parse_empty_clips(
        os.getenv("CLEANUP_EMPTY_CLIPS", config.DEFAULT_EMPTY_CLIPS),
        config.DEFAULT_EMPTY_CLIPS,
    )


def pictureless_day_file_from_settings() -> str:
    """Return what a day with no picture at all is delivered as.

    The default is ``black``: a black picture is built under the real sound, so
    the day file always exists and always has pictures.
    ``CLEANUP_PICTURELESS_DAY_FILE=sound-only`` delivers such a day as a file
    with sound and no picture, inventing nothing. An unknown word warns once and
    means the default, exactly as every other setting does.
    """
    return config.parse_pictureless_day_file(
        os.getenv(
            "CLEANUP_PICTURELESS_DAY_FILE",
            config.DEFAULT_PICTURELESS_DAY_FILE,
        ),
        config.DEFAULT_PICTURELESS_DAY_FILE,
    )


def thin_days_from_settings() -> str:
    """Return what to do with a day keeping less than half of its recording.

    The default is ``keep-going``: the day is built from whatever was kept, and
    the run says how much of the recording that is. ``CLEANUP_THIN_DAYS=refuse-thin``
    restores the half-the-span rule every earlier release had, with no rebuild. An
    unknown word warns once and means the default, exactly as every other setting.
    """
    return config.parse_thin_days(
        os.getenv("CLEANUP_THIN_DAYS", config.DEFAULT_THIN_DAYS),
        config.DEFAULT_THIN_DAYS,
    )


def stray_day_file_from_settings() -> str:
    """Return what to do with a day file the day note does not name.

    The default is ``adopt``: the file is proved against the Clips still in the
    Person Folder and, when it passes, recorded as the day. Setting
    ``CLEANUP_STRAY_DAY_FILE=park-and-rebuild`` moves it aside as scratch and
    builds the day again from the Originals. An unknown word warns once and means
    the default, exactly as every other setting does.
    """
    return config.parse_stray_day_file(
        os.getenv("CLEANUP_STRAY_DAY_FILE", config.DEFAULT_STRAY_DAY_FILE),
        config.DEFAULT_STRAY_DAY_FILE,
    )


def leftover_originals_from_settings() -> str:
    """Return what to do with Clips a crash left after the day file was recorded.

    The default is ``finish``: the Clips still in the Person Folder are proved
    against the day file already at the top and, when they add up to it, recycled
    with the emptied folder disposed of. Setting
    ``CLEANUP_LEFTOVER_ORIGINALS=report-only`` restores the behaviour every earlier
    release had: the day is reported as finished and nothing is touched. An
    unknown word warns once and means the default, exactly as every other setting
    does.
    """
    return config.parse_leftover_originals(
        os.getenv("CLEANUP_LEFTOVER_ORIGINALS", config.DEFAULT_LEFTOVER_ORIGINALS),
        config.DEFAULT_LEFTOVER_ORIGINALS,
    )


def untrunc_path_from_settings() -> str:
    """Return the index-rebuild program the settings name, or the bundled one.

    The default is the program in ``tools/untrunc/`` beside the programs, so a
    cloned repository works with no setting at all. The line follows
    ``STREAMS_FFMPEG_PATH``: a bare name is looked up on the system path, a full
    path is used as given, and an empty or absent value means the default — there
    is no spelling that means "off".
    """
    return config.parse_text(
        os.getenv("STREAMS_UNTRUNC_PATH", index_rebuild.default_tool_path()),
        index_rebuild.default_tool_path(),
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
        engine = DayCleanup(
            day_folder,
            tool_path=tool_path_from_settings(),
            untrunc_path=untrunc_path_from_settings(),
        )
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
