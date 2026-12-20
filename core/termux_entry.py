"""Startup flow for the manual Daily Cleanup on Android Termux.

The command line, folder input rules, fail-closed seam calls, and plain report
objects live here. No Windows settings, gate, scheduler, or recorder controls
are imported or read.
"""

import argparse
import os
from typing import Optional, Sequence

from . import day_folders
from .termux_media import ToolRunner, default_tool_runner
from .termux_reports import (
    EXIT_BAD_INPUT,
    EXIT_COMPLETE,
    EXIT_STOPPED,
    ReadinessReport,
    RunReport,
)
from .termux_storage import FolderAdmission, default_folder_admission

CHECK_SWITCH = "--check-cleanup"
CHECK_SWITCH_SHORT = "--check"

TERMUX_HELP_EXAMPLES = """\
Examples on Termux:
  python "$HOME/tg-ui-automation/daily_cleanup.py" --help
  python "$HOME/tg-ui-automation/daily_cleanup.py" --check
  python "$HOME/tg-ui-automation/daily_cleanup.py" --check "$HOME/tg-ui-automation-staging/Recordings-20260105"
  python "$HOME/tg-ui-automation/daily_cleanup.py" "$HOME/tg-ui-automation-staging/Recordings-20260105"
"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="daily_cleanup.py",
        description=(
            "Close, tidy, and report one finished Day Folder on Android Termux. "
            "Only manual Daily Cleanup is available on Termux."
        ),
        epilog=TERMUX_HELP_EXAMPLES,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "day_folder",
        nargs="?",
        help=(
            "one finished Day Folder to clean, named YYYYMMDD or ending in "
            "-YYYYMMDD, for example $HOME/tg-ui-automation-staging/Recordings-20260105"
        ),
    )
    parser.add_argument(
        CHECK_SWITCH,
        CHECK_SWITCH_SHORT,
        dest="check",
        action="store_true",
        help=(
            "report whether this machine is ready to clean, and change nothing; "
            "with no folder, folder storage is not checked"
        ),
    )
    return parser


def run_folder_problem(folder: Optional[str]) -> Optional[str]:
    if not folder:
        return (
            "No Day Folder was given. Point the cleanup at one finished Day "
            "Folder, for example "
            "$HOME/tg-ui-automation-staging/Recordings-20260105."
        )
    if not os.path.isdir(folder):
        return f"'{folder}' is not a folder, so nothing was cleaned."
    name = os.path.basename(os.path.normpath(folder))
    if day_folders.recording_day_from_folder_name(name) is None:
        return (
            f"'{name}' does not end in a Recording Day's date, so it is not a "
            "Day Folder. Nothing was cleaned."
        )
    return None


def check_folder_problem(folder: Optional[str]) -> Optional[str]:
    if folder is not None and not os.path.isdir(folder):
        return f"'{folder}' is not a folder, so it cannot be checked."
    return None


def _release_lease(lease) -> Optional[str]:
    if lease is None:
        return None
    try:
        lease.release()
    except Exception as error:
        return f"The folder lock could not be released: {error}"
    return None


def check_cleanup(
    folder: Optional[str],
    settings,
    *,
    admission: Optional[FolderAdmission] = None,
    tools: Optional[ToolRunner] = None,
) -> ReadinessReport:
    admission = (
        admission
        if admission is not None
        else default_folder_admission(settings)
    )
    tools = tools if tools is not None else default_tool_runner()
    lines = []
    problem = ""
    lease = None

    if folder is None:
        lines.append(
            "Folder storage: not checked, because no folder was given."
        )
    else:
        try:
            result = admission.admit(folder, for_run=False)
        except Exception as error:
            result = None
            lines.append(f"Folder storage: not ready. The check failed: {error}")
            problem = problem or (
                "the folder could not be checked (see the line above); nothing "
                "was changed"
            )
        if result is not None:
            if not result.admitted:
                reason = result.reason or (
                    "the folder was not admitted for checking."
                )
                lines.append(f"Folder storage: not ready. {reason}")
                lines.extend(getattr(result, "lines", ()) or ())
                problem = problem or (
                    "the folder could not be admitted (see the line above); "
                    "nothing was changed"
                )
            else:
                lease = result.lease
                lines.append(
                    f"Folder storage: ready. '{result.folder or folder}' passed "
                    "the folder checks."
                )
                lines.extend(getattr(result, "lines", ()) or ())

    try:
        try:
            readiness = tools.prove_ready(settings, lease=lease)
        except Exception as error:
            readiness = None
            lines.append(f"Media tools: not ready. The check failed: {error}")
            problem = problem or (
                "the media tools could not be checked (see the lines above); "
                "nothing was changed"
            )
        if readiness is not None:
            lines.extend(readiness.lines)
            if not readiness.ready:
                problem = problem or (
                    readiness.problem
                    or "the media tools are not ready (see the lines above); "
                    "nothing was changed"
                )
    finally:
        release_problem = _release_lease(lease)
        if release_problem is not None:
            lines.append(f"Folder lock: {release_problem}")
            problem = release_problem

    ready = not problem
    return ReadinessReport(ready=ready, lines=tuple(lines), problem=problem)


def run_cleanup(
    folder: str,
    settings,
    *,
    admission: Optional[FolderAdmission] = None,
    tools: Optional[ToolRunner] = None,
) -> RunReport:
    admission = (
        admission
        if admission is not None
        else default_folder_admission(settings)
    )
    tools = tools if tools is not None else default_tool_runner()
    try:
        result = admission.admit(folder, for_run=True)
    except Exception as error:
        return RunReport(
            exit_code=EXIT_STOPPED,
            lines=(f"Cleanup not started: the folder could not be admitted: {error}",),
            ending="Day unfinished: the cleanup did not run.",
        )
    if not result.admitted:
        reason = result.reason or "the folder was not admitted."
        detail_lines = tuple(getattr(result, "lines", ()) or ())
        return RunReport(
            exit_code=EXIT_STOPPED,
            lines=(f"Cleanup not started: {reason}",) + detail_lines,
            ending="Day unfinished: the cleanup did not run.",
        )
    lease = result.lease
    try:
        try:
            readiness = tools.prove_ready(settings, lease=lease)
        except Exception as error:
            report = RunReport(
                exit_code=EXIT_STOPPED,
                lines=(f"Cleanup not started: the media tools could not be checked: {error}",),
                ending="Day unfinished: the cleanup did not run.",
            )
        else:
            if not readiness.ready:
                reason = readiness.problem or "the media tools are not ready."
                report = RunReport(
                    exit_code=EXIT_STOPPED,
                    lines=(f"Cleanup not started: {reason}",),
                    ending="Day unfinished: the cleanup did not run.",
                )
            else:
                # The shared engine wiring belongs to the run slice. Until it
                # lands, fail closed rather than start partial work.
                report = RunReport(
                    exit_code=EXIT_STOPPED,
                    lines=(
                        "Cleanup not started: running the full cleanup is not "
                        "available on Android yet.",
                    ),
                    ending="Day unfinished: the cleanup did not run.",
                )
    finally:
        release_problem = _release_lease(lease)
    if release_problem is not None:
        return RunReport(
            exit_code=EXIT_STOPPED,
            lines=report.lines + (f"Folder lock: {release_problem}",),
            ending="Day unfinished: the cleanup did not run.",
        )
    return report


def print_readiness(report: ReadinessReport, write=print) -> None:
    for line in report.lines:
        write(line)
    write(report.ending)


def print_run(report: RunReport, write=print) -> None:
    for line in report.lines:
        write(line)
    if report.ending:
        write(report.ending)
