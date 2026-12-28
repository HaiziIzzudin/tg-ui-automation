"""Run the Daily Cleanup by hand on exactly one Day Folder.

This is the thin entry program: it reads the command line, sets up the log, asks
the engine to clean one day, prints what happened, and ends with one of three
codes. It holds no cleanup logic of its own — the shared engine owns the note,
the names, the recycle call, and the size checks — so the automatic run that
ticket 08 adds can call the same engine without drifting.

Windows keeps its existing behaviour. On native Android Termux (Python's
``android`` platform identifier) only manual Daily Cleanup is offered, with
private JSON settings and no Windows or third-party imports at startup.

Point it at a Day Folder:

    python daily_cleanup.py "D:\\Recordings\\Clips-20260105"

Ask whether this machine is ready, changing nothing:

    python daily_cleanup.py --check-cleanup "D:\\Recordings\\Clips-20260105"

``--check`` is accepted as the same switch, for a shorter hand-typed command.

Pin one video encoder instead of letting the cleanup choose:

    python daily_cleanup.py --encoder libx264 "D:\\Recordings\\Clips-20260105"

Require every new video encode to use one proved physical GPU encoder:

    python daily_cleanup.py --hardware-only "D:\\Recordings\\Clips-20260105"

Manually merge leftover Clips beside an already finished person's day file:

    python daily_cleanup.py --merge-leftovers "D:\\Recordings\\Clips-20260105"

This is an explicit one-invocation recovery switch with no saved setting. For
each person whose recorded day file is already at the top of the Day Folder and
who still has pending Clips in her folder, the leftover Clips are processed
normally and then joined with the recorded day file into one new day file in
filename timestamp order. The old day file stays untouched until the new file
passes its final proof, then it is recycled with the leftover Originals. Without
the switch, leftovers stay untouched as before. It works together with
``--hardware-only`` and ``--encoder``.

The hardware-only flag is manual, lasts for one invocation, takes no saved
setting and has no environment default; automatic cleanup never adds it. Remove
the flag to return to normal behavior. It never falls back to a software video
encoder. Eligible devices are physical PCI GPUs from NVIDIA (NVENC), AMD (AMF)
or Intel (QSV) that pass a real encode test; virtual/software displays, non-PCI
adapters and backends with no matching physical GPU are excluded. One exact
Clip group stays on one proved device and never mixes targets; independent
groups may encode at the same time on different proved devices.

With ``--encoder NAME`` under ``--hardware-only`` the pin must be a hardware
name: ``hevc_nvenc``, ``h264_nvenc``, ``hevc_amf``, ``h264_amf``,
``hevc_qsv`` or ``h264_qsv``. A CPU name (``libx264``, ``libx265``) or unknown
name ends with code 2. A known hardware pin with no usable proved device ends
with code 1 before the day note or any Clip is touched.

CPU work is still allowed outside video encoding: decoding, filters, audio,
copying unchanged picture and joining copies all run normally. Only a new video
encode must use the one proved hardware target. A failed or interrupted group is
left unfinished with every Original kept and the run ends with code 1; other
independent groups may already have finished. A later run can finish what is
left, and an already completed group is not rebuilt.

Intel QSV hardware and identical-model physical GPU pairs are not yet live
verified on this project's test machines; treat them as unverified until a live
two-device check covers them.

An unknown encoder name ends with code 2; one that cannot encode on this
machine ends with code 1 before any Clip is touched.

Exit codes are the only three a script can read:

* ``0`` the day is complete or the check is ready,
* ``1`` the run stopped or was refused, so the day is unfinished or not ready,
* ``2`` the input or settings were not usable.
"""

import argparse
import logging
import os
import sys
from contextlib import contextmanager
from typing import Optional, Sequence

from core import platform_entry

PROFILE = platform_entry.select_platform()

# The check switch, named after the automator's own ``--check-obs``: a switch
# that asks one question and changes nothing. ``--check`` is kept as a short
# form for a person typing it by hand.
CHECK_SWITCH = "--check-cleanup"
CHECK_SWITCH_SHORT = "--check"
ENCODER_SWITCH = "--encoder"
HARDWARE_SWITCH = "--hardware-only"
MERGE_LEFTOVERS_SWITCH = "--merge-leftovers"

logger = logging.getLogger(__name__)


if PROFILE == platform_entry.WINDOWS:
    from dotenv import load_dotenv

    from core import clip_normalizer
    from core import config
    from core import cleanup_stop
    from core import folder_lease
    from core import handoff
    from core import hardware_encoding
    from core import index_rebuild
    from core import logging_setup
    from core import streams_config
    from core import terminal_color
    from core import ultra_parallel
    from core.tool_supervisor import ToolSupervisor

    terminal_color.prepare_console()
    from core.cleanup_engine import (
        EXIT_BAD_INPUT,
        EXIT_COMPLETE,
        EXIT_STOPPED,
        DayCleanup,
        DayResult,
        disk_rule_from_settings,
        recording_day_from_folder_name,
    )
    from core.cleanup_gate import ProcessingGate

    # The log sits beside the program, like the automator's and the List Recorder's.
    LOG_FILE_NAME = "cleanup.log"
    # The line format and the cap come from the one shared setup, so every log in
    # this project reads the same way. The names are kept here because the programs
    # and their tests refer to them.
    LOG_FORMAT = logging_setup.LOG_FORMAT
    LOG_MAX_BYTES = logging_setup.DEFAULT_MAX_BYTES
    LOG_BACKUP_COUNT = logging_setup.DEFAULT_BACKUP_COUNT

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

    def _outcome(message: str) -> None:
        """Log one required outcome line and keep it visible at any level."""
        logger.info(message)
        if not logger.isEnabledFor(logging.INFO):
            print(terminal_color.colorize_text(message, sys.stdout))

    def _refusal(message: str) -> None:
        """Log one refusal line and keep it visible even at reduced log levels."""
        logger.error(message)
        if not logger.isEnabledFor(logging.ERROR):
            print(terminal_color.colorize_text(message, sys.stdout))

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
            epilog=(
                "Hardware-only cleanup (manual opt-in, one invocation only):\n"
                "  python daily_cleanup.py --hardware-only DAY_FOLDER\n"
                "  python daily_cleanup.py --check --hardware-only [DAY_FOLDER]\n"
                "  python daily_cleanup.py --hardware-only --encoder hevc_nvenc DAY_FOLDER\n"
                "\n"
                "Readiness aliases --check and --check-cleanup change nothing.\n"
                "Eligible devices: proved physical PCI GPUs, integrated (iGPU) or "
                "discrete, from NVIDIA (NVENC), AMD (AMF) or Intel (QSV). "
                "Software/virtual display adapters and backends with no matching "
                "physical GPU are excluded.\n"
                "Valid hardware pins: hevc_nvenc, h264_nvenc, hevc_amf, h264_amf, "
                "hevc_qsv, h264_qsv. CPU pins (libx264, libx265) or unknown names "
                "end with code 2.\n"
                "One exact Clip group uses one proved device and never mixes "
                "targets; independent groups may encode at the same time on "
                "different proved devices.\n"
                "CPU work is still allowed for decode, filters, audio, copy and "
                "joining copies; only new video encoding requires the proved GPU.\n"
                "A failed or unfinished group keeps every Original and ends with "
                "code 1; code 0 means complete/ready, code 2 means bad input. "
                "Already completed groups are not rebuilt.\n"
                "Remove --hardware-only to return to normal behavior. There is no "
                "saved setting and no environment default; automatic cleanup never "
                "adds this flag.\n"
                "Unverified: Intel QSV hardware and identical-model physical GPU "
                "pairs (not covered by live two-device tests).\n"
                "\n"
                "Ultra-parallel capacity commands (manual, Windows, one run only):\n"
                "  python daily_cleanup.py --ultra-parallel\n"
                "  python daily_cleanup.py --ultra-parallel --measure-capacity\n"
                "  python daily_cleanup.py --ultra-parallel --review-capacity\n"
                "  python daily_cleanup.py --ultra-parallel --approve-capacity REVIEW_ID\n"
                "  python daily_cleanup.py --ultra-parallel --process DAY_FOLDER\n"
                "Bare --ultra-parallel lists identified hardware targets only; it "
                "measures nothing, checks no Day Folder and writes no log or "
                "profile. Ask for help with --ultra-parallel --help.\n"
            ),
            formatter_class=argparse.RawDescriptionHelpFormatter,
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
                "report whether this machine is ready to clean, and change nothing; "
                "with --hardware-only report hardware readiness only"
            ),
        )
        parser.add_argument(
            ENCODER_SWITCH,
            dest="encoder",
            default=None,
            metavar="NAME",
            help=(
                "use exactly this video encoder instead of choosing one; fails "
                "when it is unknown or cannot encode on this machine. With "
                "--hardware-only accept only hardware names (hevc_nvenc, "
                "h264_nvenc, hevc_amf, h264_amf, hevc_qsv, h264_qsv); CPU or "
                "unknown names end with code 2"
            ),
        )
        parser.add_argument(
            HARDWARE_SWITCH,
            dest="hardware_only",
            action="store_true",
            help=(
                "require a proved physical GPU encoder for every new video "
                "encode, with no software fallback; this invocation only (no "
                "saved setting), no environment default. CPU work outside video "
                "encoding (decode, filters, audio, copy, joins) is still allowed. "
                "One proved device per group. Failed or unfinished groups keep "
                "all Originals and end with code 1. Remove the flag to return to "
                "normal behavior. With --check, report hardware readiness only"
            ),
        )
        parser.add_argument(
            MERGE_LEFTOVERS_SWITCH,
            dest="merge_leftovers",
            action="store_true",
            help=(
                "manual recovery for one invocation only: when a person's "
                "recorded day file is already at the top of the Day Folder and "
                "leftover Clips remain in her folder, process those Clips and "
                "merge them with the recorded day file into one new day file in "
                "filename timestamp order. The old day file stays untouched "
                "until the new file passes its final proof. No saved setting and "
                "no environment default; without this flag leftovers are left "
                "in place as before"
            ),
        )
        return parser

    def encoder_name_problem(name: Optional[str]) -> Optional[str]:
        """Return a plain error for an unknown encoder name, or ``None``."""
        if name is None:
            return None
        if clip_normalizer.encoder_by_name(name) is not None:
            return None
        return (
            f"Unknown encoder '{name}'. Choose one of: "
            + ", ".join(clip_normalizer.encoder_names())
            + "."
        )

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
            _outcome(line)
        _outcome(
            "Ready to clean."
            if readiness.ready
            else "Not ready to clean; see the lines above."
        )
        return EXIT_COMPLETE if readiness.ready else EXIT_STOPPED

    @contextmanager
    def day_folder_lease(day_folder: str, *, require_local: bool = False):
        """Hold the shared physical Day Folder lease for the whole run.

        The lease is keyed to the opened directory's physical volume and file
        identity, so an alias of the same folder collides while an independent
        Day Folder does not. It stays held through final writes, cancellation
        and confirmed child shutdown. Hardware-only adds ``require_local`` so a
        shared or network folder is refused unless exclusion across writers can
        be proved.
        """
        lease = folder_lease.acquire_folder_lease(
            str(day_folder), require_local=require_local
        )
        try:
            yield
        finally:
            lease.release()

    def stop_after_lease_acquired() -> bool:
        """Recheck reboot/stop state once the folder lease is held."""
        return (
            handoff.handoff_blocks_new_work("daily_cleanup")
            or handoff.handoff_stop_requested("daily_cleanup")
        )

    def print_result(result: DayResult) -> None:
        """Print the day's summary, every line the run left behind, and the ending."""
        for message in result.messages:
            _outcome(message)

        summary = result.summary
        if summary is not None:
            _outcome("Day summary")
            for line in summary.report_lines():
                _outcome(f"  {line}")

        _outcome(result.ending_line())

    def run_hand_run(
        day_folder: str,
        encoder: Optional[str] = None,
        *,
        hardware_only: bool = False,
        merge_leftovers: bool = False,
    ) -> int:
        """Clean one Day Folder and return the exit code the run earns.

        The disk levels are read once here from the same settings the List Recorder
        obeys, so the cleanup keeps the same room clear for recording that the
        recording guard itself demands. The five cleanup switches come from that
        same settings object, so this program names no environment variable and no
        default of its own: a new value is one edit, inside the settings module.

        The raw reboot refusal happens before the lease; the same stop state is
        checked again once the lease is held and before any mutation or tool.
        """
        problem = (
            hardware_encoding.hardware_encoder_problem(encoder)
            if hardware_only
            else encoder_name_problem(encoder)
        )
        if problem is not None:
            logger.error(problem)
            return EXIT_BAD_INPUT
        if handoff.handoff_blocks_new_work("daily_cleanup"):
            message = (
                "A planned Windows reboot handoff is in progress; refusing to "
                "start a new Daily Cleanup."
            )
            if hardware_only:
                _refusal(message)
            else:
                logger.warning(message)
            return EXIT_STOPPED
        try:
            lease_context = (
                day_folder_lease(str(day_folder), require_local=True)
                if hardware_only
                else day_folder_lease(str(day_folder))
            )
            with lease_context:
                if stop_after_lease_acquired():
                    message = (
                        "A planned Windows reboot handoff started before this "
                        "Daily Cleanup acquired its Day Folder; stopping before "
                        "any work."
                    )
                    if hardware_only:
                        _refusal(message)
                    else:
                        logger.warning(message)
                    return EXIT_STOPPED
                return _run_hand_run_under_lease(
                    day_folder,
                    encoder,
                    hardware_only=hardware_only,
                    merge_leftovers=merge_leftovers,
                )
        except folder_lease.FolderLeaseBusy:
            _refusal(folder_lease.ALREADY_RUNNING_MESSAGE)
            return EXIT_STOPPED
        except folder_lease.FolderLeaseRefused as error:
            _refusal(str(error))
            return EXIT_STOPPED

    def _hardware_probe_runner(probe, encoder: Optional[str]):
        """Return the fresh readiness call and the matching Day Box resolver."""

        def hardware_check():
            return probe.check(pin=encoder)

        def resolver(target, box):
            readiness = probe.check(pin=target.encoder.name, box=box)
            return hardware_encoding.same_binding_target(
                readiness.targets, target
            )

        return hardware_check, resolver

    def _run_hand_run_under_lease(
        day_folder: str,
        encoder: Optional[str] = None,
        *,
        hardware_only: bool = False,
        merge_leftovers: bool = False,
    ) -> int:
        settings = config.Config()
        rule = disk_rule_from_settings()
        if rule.ignore:
            logger.warning(
                "Disk space constraints are ignored: the cleanup will not stop "
                "or refuse for low free space."
            )

        boundary = cleanup_stop.CleanupStopBoundary(
            "daily_cleanup", str(day_folder)
        )
        stop_for_handoff = boundary.stop_requested
        boundary.record_safe_checkpoint(phase="boundary")

        gate = ProcessingGate(
            mode=settings.cleanup_gate,
            threshold=settings.cleanup_gate_count,
            settle_seconds=settings.cleanup_gate_settle_seconds,
            poll_seconds=settings.cleanup_gate_poll_seconds,
            stop_requested=stop_for_handoff,
        )
        extra = {}
        if encoder is not None and not hardware_only:
            extra["requested_encoder"] = encoder
        if hardware_only:
            probe = _probe_with_supervisor(
                tool_path_from_settings(), boundary.supervisor
            )
            hardware_check, resolver = _hardware_probe_runner(probe, encoder)

            def hardware_reprobe(target, stop_event=None):
                method = getattr(probe, "reprobe_busy", None)
                if method is None:
                    return None
                if stop_event is not None:
                    try:
                        return method(target, stop_event=stop_event)
                    except TypeError:
                        pass
                return method(target)

            extra.update(
                {
                    "hardware_only": True,
                    "hardware_pin": encoder,
                    "hardware_check": hardware_check,
                    "hardware_target_resolver": resolver,
                    "hardware_reprobe": hardware_reprobe,
                }
            )
        engine = DayCleanup(
            day_folder,
            tool_path=tool_path_from_settings(),
            untrunc_path=untrunc_path_from_settings(),
            disk_warn_bytes=rule.warn_bytes,
            disk_stop_bytes=rule.stop_bytes,
            ignore_disk_constraints=rule.ignore,
            empty_clips=settings.empty_clips,
            pictureless_day_file=settings.pictureless_day_file,
            thin_days=settings.thin_days,
            stray_day_file=settings.stray_day_file,
            leftover_originals=settings.leftover_originals,
            merge_leftovers=merge_leftovers,
            gate=gate,
            stop_requested=stop_for_handoff,
            mutation_guard=boundary.mutation_guard,
            process_supervisor=boundary.supervisor,
            **extra,
        )
        try:
            result = engine.run()
        except BaseException:
            # Never claim a safe stop after an unexpected exit; still stop any
            # owned tools before the lease can be released.
            boundary.shutdown_tools()
            boundary.mark_durable_boundary(safe=False)
            raise
        tools_ok, tools_reason = boundary.shutdown_tools()
        if not tools_ok:
            logger.warning(
                "Owned cleanup tools could not be confirmed stopped "
                f"({tools_reason}); no safe stop is acknowledged."
            )
        boundary.mark_durable_boundary(safe=tools_ok)
        if stop_for_handoff():
            if tools_ok:
                acknowledged, ack_reason = boundary.acknowledge_safe_stop()
                if acknowledged:
                    logger.info(
                        "The Daily Cleanup stopped safely for the planned "
                        "Windows reboot handoff; its resumable status is saved."
                    )
                else:
                    logger.warning(
                        "The Daily Cleanup could not acknowledge a safe stop "
                        f"({ack_reason})."
                    )
            else:
                logger.warning(
                    "The Daily Cleanup did not acknowledge a safe stop because "
                    "its owned tools could not be confirmed stopped."
                )
        print_result(result)
        if not tools_ok:
            return EXIT_STOPPED
        return result.exit_code

    def hardware_probe(tool_path: str, supervisor=None):
        """Return the hardware readiness probe used by the check mode."""
        return hardware_encoding.HardwareProbe(
            tool_path=tool_path, supervisor=supervisor
        )

    def ultra_discover_inventory():
        """Return raw Windows hardware inventory for the read-only listing."""
        return hardware_encoding.discover_inventory()

    def _probe_with_supervisor(tool_path: str, supervisor):
        """Build the probe through injectable seam, keeping owners' probing safe."""
        try:
            return hardware_probe(tool_path, supervisor=supervisor)
        except TypeError:
            return hardware_probe(tool_path)

    def tool_path_from_settings() -> str:
        """Return the recording tool the settings name, defaulting to ``ffmpeg``."""
        return config.parse_text(
            os.getenv("STREAMS_FFMPEG_PATH", streams_config.DEFAULT_FFMPEG_PATH),
            streams_config.DEFAULT_FFMPEG_PATH,
        )

    def untrunc_path_from_settings() -> str:
        """Return the index-rebuild program the settings name, or the bundled one."""
        return config.parse_text(
            os.getenv("STREAMS_UNTRUNC_PATH", index_rebuild.default_tool_path()),
            index_rebuild.default_tool_path(),
        )

    def main(argv: Optional[Sequence[str]] = None) -> int:
        """Read the command line, do one thing, and return the exit code.

        ``argv`` is passed in by tests; ``None`` means the real command line.
        """
        raw_arguments = list(sys.argv[1:]) if argv is None else list(argv)
        # Route the new ultra-parallel mode before logging setup, settings
        # refresh, Day Folder checks or the legacy parser.  Help and argument
        # errors never probe hardware or touch a Day Folder.
        if ultra_parallel.command_requested(raw_arguments):
            if any(token in ("-h", "--help") for token in raw_arguments):
                print(ultra_parallel.help_text())
                return EXIT_COMPLETE
            try:
                ultra_request = ultra_parallel.parse_ultra_command(raw_arguments)
            except ultra_parallel.UltraCommandError as error:
                print(f"Ultra-parallel: {error}", file=sys.stderr)
                return EXIT_BAD_INPUT
            if ultra_request.help_requested:
                print(ultra_parallel.help_text())
                return EXIT_COMPLETE
            clip_normalizer.refresh_video_settings()
            return ultra_parallel.run_action(
                ultra_request,
                discover=ultra_discover_inventory,
            )
        clip_normalizer.refresh_video_settings()
        arguments = build_parser().parse_args(raw_arguments)
        configure_logging()
        if arguments.hardware_only:
            encoder_problem = hardware_encoding.hardware_encoder_problem(
                arguments.encoder
            )
        else:
            encoder_problem = encoder_name_problem(arguments.encoder)
        if encoder_problem is not None:
            logger.error(encoder_problem)
            return EXIT_BAD_INPUT

        day_folder = arguments.day_folder
        if arguments.check:
            if day_folder is not None and not os.path.isdir(day_folder):
                logger.error(
                    f"'{day_folder}' is not a folder, so it cannot be checked."
                )
                return EXIT_BAD_INPUT
            supervisor = ToolSupervisor()
            extra_arguments = {}
            if arguments.hardware_only:
                probe = _probe_with_supervisor(
                    tool_path_from_settings(), supervisor
                )
                pin = arguments.encoder
                extra_arguments["hardware_check"] = lambda: probe.check(pin=pin)
            elif arguments.encoder is not None:
                extra_arguments["requested_encoder"] = arguments.encoder
            engine = DayCleanup(
                day_folder,
                tool_path=tool_path_from_settings(),
                untrunc_path=untrunc_path_from_settings(),
                process_supervisor=supervisor,
                **extra_arguments,
            )
            try:
                code = print_readiness(engine)
            finally:
                tools_ok, tools_reason = supervisor.shutdown_and_confirm()
            if not tools_ok:
                logger.warning(
                    "Owned cleanup tools could not be confirmed stopped "
                    f"({tools_reason}); the check cannot report a safe exit."
                )
                return EXIT_STOPPED
            return code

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
        if arguments.merge_leftovers:
            _outcome(
                "Mode: merge-leftovers. Recorded day files stay untouched while "
                "leftover Clips are processed and merged with them."
            )
        if arguments.hardware_only:
            _outcome(
                "Mode: hardware-only. Every new video encode must use one proved "
                "physical GPU target; software video encoders are not allowed. "
                "No proved target means nothing is changed."
            )
            return run_hand_run(
                day_folder,
                arguments.encoder,
                hardware_only=True,
                merge_leftovers=arguments.merge_leftovers,
            )
        if arguments.merge_leftovers:
            return run_hand_run(
                day_folder,
                arguments.encoder,
                merge_leftovers=True,
            )

        return run_hand_run(day_folder, arguments.encoder)


elif PROFILE == platform_entry.ANDROID:
    # Standard library only at module import time. Settings, reports, and
    # handlers are loaded inside these functions so import, help, and syntax
    # errors work with no settings file and no media tools installed.
    def settings_file_path() -> str:
        from core import termux_settings

        return termux_settings.default_settings_path()

    def home_directory() -> str:
        from core import termux_settings

        return termux_settings.home_directory()

    def build_parser() -> argparse.ArgumentParser:
        from core import termux_entry

        return termux_entry.build_parser()

    def main(argv: Optional[Sequence[str]] = None) -> int:
        from core import termux_entry
        from core import termux_logging
        from core import termux_settings

        arguments = termux_entry.build_parser().parse_args(
            list(sys.argv[1:]) if argv is None else list(argv)
        )
        try:
            settings = termux_settings.load_cleanup_settings(
                path=settings_file_path()
            )
        except termux_settings.SettingsError as error:
            print(str(error), file=sys.stderr)
            return termux_entry.EXIT_BAD_INPUT

        if arguments.check:
            problem = termux_entry.check_folder_problem(arguments.day_folder)
            if problem is not None:
                print(problem, file=sys.stderr)
                return termux_entry.EXIT_BAD_INPUT
            report = termux_entry.check_cleanup(
                arguments.day_folder, settings
            )
            termux_entry.print_readiness(report)
            return report.exit_code

        problem = termux_entry.run_folder_problem(arguments.day_folder)
        if problem is not None:
            print(problem, file=sys.stderr)
            return termux_entry.EXIT_BAD_INPUT

        try:
            termux_logging.configure_android_logging(
                home=home_directory(),
                level=termux_logging.level_for(settings.log_level),
            )
        except OSError as error:
            print(
                f"Could not create the private cleanup log: {error}",
                file=sys.stderr,
            )
            return termux_entry.EXIT_STOPPED

        report = termux_entry.run_cleanup(arguments.day_folder, settings)
        for line in report.lines:
            logger.info(line)
        if report.ending:
            logger.info(report.ending)
        termux_entry.print_run(report)
        return report.exit_code


else:
    def main(argv: Optional[Sequence[str]] = None) -> int:
        print(platform_entry.UNSUPPORTED_MANUAL_REASON, file=sys.stderr)
        return 1


if __name__ == "__main__":
    if PROFILE == platform_entry.WINDOWS:
        from core import cleanup_gate

        terminal_color.prepare_console()
        cleanup_gate.install_stop_signal()
        load_dotenv()
        sys.exit(main())
    elif PROFILE == platform_entry.ANDROID:
        sys.exit(main())
    else:
        print(platform_entry.UNSUPPORTED_MANUAL_REASON, file=sys.stderr)
        sys.exit(1)
