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
from .termux_storage import (
    STABILITY_SECONDS,
    FolderAdmission,
    StagedInputGuard,
    default_folder_admission,
)
from .termux_repair import repair_for_settings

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
    repair=None,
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
        effective_repair = repair
        if effective_repair is None:
            toolchain = getattr(readiness, "toolchain", None)
            effective_repair = repair_for_settings(
                settings,
                tools=tools,
                lease=lease,
                video_tool=(
                    getattr(toolchain, "ffmpeg_path", None)
                    or getattr(settings, "ffmpeg_path", None)
                ),
            )
        try:
            repair_readiness = effective_repair.check_readiness()
        except Exception as error:
            lines.append(f"Repair capability: not ready. The check failed: {error}")
            problem = problem or (
                "the repair capability could not be checked (see the line above); "
                "nothing was changed"
            )
        else:
            lines.extend(repair_readiness.lines)
            if not repair_readiness.ready:
                problem = problem or (
                    repair_readiness.problem
                    or "the repair capability is not ready (see the lines above); "
                    "nothing was changed"
                )
    finally:
        release_problem = _release_lease(lease)
        if release_problem is not None:
            lines.append(f"Folder lock: {release_problem}")
            problem = release_problem

    if folder is not None:
        lines.append(
            "Readiness scope: checked this machine's media tools and the "
            "folder's own storage operations; no recording or note was opened "
            "and no particular day is promised to fit or heal."
        )
    ready = not problem
    return ReadinessReport(ready=ready, lines=tuple(lines), problem=problem)


def _run_report_from_result(result, extra_lines=()) -> RunReport:
    lines = list(extra_lines)
    lines.extend(result.messages)
    summary = result.summary
    if summary is not None:
        lines.append("Day summary")
        lines.extend(f"  {line}" for line in summary.report_lines())
    return RunReport(
        exit_code=result.exit_code,
        lines=tuple(lines),
        ending=result.ending_line(),
    )


def _stopped_report(message: str, extra_lines=()) -> RunReport:
    return RunReport(
        exit_code=EXIT_STOPPED,
        lines=tuple(extra_lines) + (message,),
        ending="Day unfinished: the cleanup did not run.",
    )


MOVE_TO_RECOVERY_NOT_READY = (
    "Cleanup not started: moving Originals to private recovery is not "
    "available on this Android build yet. Nothing was changed. Set "
    "CLEANUP_ORIGINALS to keep in the cleanup settings to finish this day "
    "while keeping every Original in place."
)


def _run_admitted(
    folder: str,
    settings,
    tools,
    lease,
    *,
    repair=None,
    input_guard=None,
    disposition=None,
    os_adapter=None,
    sleep=None,
    clock=None,
) -> RunReport:
    if getattr(settings, "originals", "move-to-recovery") != "keep":
        return _stopped_report(MOVE_TO_RECOVERY_NOT_READY)
    try:
        readiness = tools.prove_ready(settings, lease=lease)
    except Exception as error:
        return _stopped_report(
            f"Cleanup not started: the media tools could not be checked: {error}"
        )
    if not readiness.ready:
        reason = readiness.problem or "the media tools are not ready."
        return _stopped_report(
            f"Cleanup not started: {reason}",
            extra_lines=tuple(getattr(readiness, "lines", ()) or ()),
        )
    toolchain = getattr(readiness, "toolchain", None)
    if toolchain is None:
        return _stopped_report(
            "Cleanup not started: the media tools did not report a usable "
            "toolchain, so nothing was run."
        )
    if repair is None:
        repair = repair_for_settings(
            settings,
            tools=tools,
            lease=lease,
            video_tool=toolchain.ffmpeg_path,
        )
    guard = input_guard
    if guard is None:
        guard = StagedInputGuard(
            folder,
            os_adapter=os_adapter,
            sleep=sleep,
            wait_seconds=STABILITY_SECONDS,
        )
    try:
        from . import termux_day

        engine = termux_day.build_day_cleanup(
            folder,
            settings,
            toolchain,
            tools,
            lease,
            input_guard=guard,
            os_adapter=os_adapter,
            repair=repair,
            disposition=disposition,
            sleep=sleep,
            clock=clock,
        )
    except Exception as error:
        return _stopped_report(
            f"Cleanup not started: the media tools could not be prepared: {error}"
        )
    try:
        day_result = engine.run()
    except KeyboardInterrupt:
        cancel = getattr(tools, "cancel", None)
        if callable(cancel):
            cancel()
        return _stopped_report(
            "The cleanup was interrupted; the owned tools were stopped and "
            "nothing unverified was kept."
        )
    except Exception as error:
        return _stopped_report(
            f"Cleanup stopped on a machine fault: {error}. Nothing "
            "unverified was promoted; rerun once the cause is fixed."
        )
    extra_lines = ()
    if getattr(settings, "originals", "move-to-recovery") == "keep":
        extra_lines = (
            "Originals mode: keep. Originals and Person Folders stay in place "
            "on purpose.",
        )
    return _run_report_from_result(day_result, extra_lines=extra_lines)


def run_cleanup(
    folder: str,
    settings,
    *,
    admission: Optional[FolderAdmission] = None,
    tools: Optional[ToolRunner] = None,
    repair=None,
    input_guard=None,
    disposition=None,
    os_adapter=None,
    sleep=None,
    clock=None,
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
    report = None
    release_problem = None
    try:
        report = _run_admitted(
            result.folder or folder,
            settings,
            tools,
            lease,
            repair=repair,
            input_guard=input_guard,
            disposition=disposition,
            os_adapter=os_adapter,
            sleep=sleep,
            clock=clock,
        )
    except KeyboardInterrupt:
        cancel = getattr(tools, "cancel", None)
        if callable(cancel):
            cancel()
        report = _stopped_report(
            "The cleanup was interrupted; the owned tools were stopped and "
            "nothing unverified was kept."
        )
    finally:
        release_problem = _release_lease(lease)
    if release_problem is not None:
        base = report or _stopped_report(
            "Day unfinished: the cleanup did not run."
        )
        return RunReport(
            exit_code=EXIT_STOPPED,
            lines=base.lines + (f"Folder lock: {release_problem}",),
            ending=base.ending,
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
