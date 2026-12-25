"""Preview filing proposals for a legacy participant recording archive.

This entry point is deliberately thin: argument parsing, the folder prompt and
exit codes only. The concrete plan is built once, and the one summary renderer
prints it. This first slice is read-only even when work is pending.
"""

import sys

if sys.platform != "win32":
    _REFUSAL = (
        "This command only runs on Windows. On Termux, only manual Daily "
        "Cleanup is supported."
    )
    if __name__ == "__main__":
        print(_REFUSAL, file=sys.stderr)
        raise SystemExit(1)
    raise ImportError(_REFUSAL)

import argparse
import datetime
import os
import time

from core import handoff
from core import terminal_color
from core.legacy_apply import (
    BLOCKED_LINE,
    CANCELLED_LINE,
    NO_WORK_LINE,
    NONINTERACTIVE_LINE,
    NOTHING_MOVED_LINE,
    PARTIAL_NONINTERACTIVE_LINE,
    PARTIAL_PREVIEW_LINE,
    ApprovedStateError,
    apply_plan,
    ask_for_approval,
    load_approved_state,
    restore_approved_state,
)
from core.legacy_destination_checks import build_checked_plan
from core.legacy_plan import DEFAULT_GAP_MINUTES
from core.legacy_preview import render_summary
from core.legacy_scan import (
    InvalidInputError,
    ScanError,
    scan_archive,
    scan_person_folder,
    validate_person_mode,
    validate_source_folder,
)

EXIT_OK = 0
EXIT_PROBLEM = 1
EXIT_BAD_INPUT = 2

PROMPT_TEXT = "Folder path: "

terminal_color.prepare_console()


def _write_status(stream, text: str) -> None:
    """Write status text to *stream*, accenting labels only on a console."""
    stream.write(terminal_color.colorize_text(text, stream))


def _positive_minutes(text: str) -> int:
    try:
        value = int(text)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(
            "must be a positive whole number of minutes"
        )
    if value <= 0:
        raise argparse.ArgumentTypeError(
            "must be a positive whole number of minutes"
        )
    try:
        datetime.timedelta(minutes=value)
    except OverflowError:
        raise argparse.ArgumentTypeError(
            "that number of minutes is too large; choose a smaller gap"
        )
    return value


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sort_legacy_participant_recordings.py",
        description=(
            "Read-only preview of legacy participant Clips filed by appearance day."
        ),
    )
    parser.add_argument(
        "source",
        nargs="?",
        default=None,
        help="archive folder; prompts for one when omitted interactively",
    )
    parser.add_argument(
        "--person-folder",
        default=None,
        help="preview one legacy person folder; requires --output-root",
    )
    parser.add_argument(
        "--output-root",
        default=None,
        help="existing folder outside the selected person folder for filing",
    )
    parser.add_argument(
        "--preview",
        action="store_true",
        help="print the summary and exit without asking to move",
    )
    parser.add_argument(
        "--show-files",
        action="store_true",
        help="also list every planned move and each excluded entry with reason",
    )
    parser.add_argument(
        "--gap-minutes",
        type=_positive_minutes,
        default=DEFAULT_GAP_MINUTES,
        help=f"new appearance after more than this many minutes (default {DEFAULT_GAP_MINUTES})",
    )
    return parser


def _stream_is_tty(stream) -> bool:
    try:
        return bool(stream.isatty())
    except Exception:
        return False


def _strip_prompt_quotes(text: str) -> str:
    stripped = text.strip()
    if len(stripped) >= 2 and stripped[0] == '"' and stripped[-1] == '"':
        return stripped[1:-1]
    return stripped


def _resolve_source(args, stdin, stdout, stderr, interactive: bool):
    if args.source is not None:
        return args.source, None
    if not interactive:
        _write_status(
            stderr,
            "A folder path is required when running noninteractively.\n",
        )
        return None, EXIT_BAD_INPUT
    while True:
        stdout.write(PROMPT_TEXT)
        try:
            stdout.flush()
        except Exception:
            pass
        try:
            line = stdin.readline()
        except KeyboardInterrupt:
            stdout.write("\n")
            _write_status(stdout, CANCELLED_LINE + "\n")
            return None, EXIT_OK
        stdout.write("\n")
        if line == "":
            _write_status(stdout, CANCELLED_LINE + "\n")
            return None, EXIT_OK
        path_text = _strip_prompt_quotes(line)
        if not path_text:
            _write_status(stdout, CANCELLED_LINE + "\n")
            return None, EXIT_OK
        if os.path.isdir(path_text):
            return path_text, None
        _write_status(
            stdout,
            "That folder does not exist or is not a folder. "
            "Enter an existing folder path, or press Enter to cancel.\n",
        )


def _mode_option_error(args):
    if args.person_folder is not None:
        if args.source is not None:
            return "use either a positional folder or --person-folder, not both"
        if args.output_root is None:
            return "--person-folder requires --output-root"
        return None
    if args.output_root is not None:
        return "--output-root can only be used with --person-folder"
    return None


def main(
    argv=None,
    stdin=None,
    stdout=None,
    stderr=None,
    interactive=None,
    *,
    clock=None,
    sleep=None,
    lock_factory=None,
    probe=None,
    renamer=None,
    before_move=None,
    recycle_folder=None,
):
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    stderr = sys.stderr if stderr is None else stderr
    if clock is None:
        clock = time.monotonic
    if sleep is None:
        sleep = time.sleep
    if interactive is None:
        interactive = _stream_is_tty(stdin) and _stream_is_tty(stdout)

    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        return code if isinstance(code, int) else EXIT_BAD_INPUT

    option_error = _mode_option_error(args)
    if option_error is not None:
        _write_status(stderr, f"Invalid input: {option_error}\n")
        return EXIT_BAD_INPUT

    if handoff.handoff_blocks_new_work("sort_legacy_participant_recordings"):
        _write_status(
            stderr,
            "A planned Windows reboot handoff is in progress; refusing to start "
            "the legacy participant sorter.\n",
        )
        return EXIT_PROBLEM

    try:
        if args.person_folder is not None:
            (
                source_root,
                source_observation,
                output_root,
                output_observation,
            ) = validate_person_mode(args.person_folder, args.output_root)
            scan = scan_person_folder(source_root, source_observation)
        else:
            raw_source, early_code = _resolve_source(
                args, stdin, stdout, stderr, interactive
            )
            if early_code is not None:
                return early_code
            source_root, source_observation = validate_source_folder(
                raw_source
            )
            output_root = source_root
            output_observation = source_observation
            scan = scan_archive(source_root, source_observation)
    except InvalidInputError as exc:
        _write_status(stderr, f"Invalid input: {exc}\n")
        return EXIT_BAD_INPUT
    except ScanError as exc:
        _write_status(stderr, f"Could not plan from an incomplete scan: {exc}\n")
        return EXIT_PROBLEM

    source_observed_at = clock()
    single_person = args.person_folder is not None
    try:
        approved_state = load_approved_state(output_root, source_root)
    except ApprovedStateError as exc:
        _write_status(
            stderr,
            f"Could not plan from the saved approval record: {exc}\n",
        )
        return EXIT_PROBLEM
    restored = restore_approved_state(
        approved_state, single_person=single_person
    )
    excluded_source_keys = {
        os.path.normcase(os.path.abspath(path))
        for path in restored.exclude_source_paths
    }
    fresh_candidates = [
        candidate
        for candidate in scan.candidates
        if os.path.normcase(os.path.abspath(candidate.source_path))
        not in excluded_source_keys
    ]
    try:
        plan = build_checked_plan(
            source_root=source_root,
            output_root=output_root,
            gap_minutes=args.gap_minutes,
            candidates=fresh_candidates,
            exclusions=scan.exclusions,
            source_root_observation=scan.source_root_observation,
            output_root_observation=output_observation,
            source_observed_at=source_observed_at,
            single_person=single_person,
            restored_appearances=restored.appearances,
            extra_held_appearances=restored.extra_held,
        )
    except ValueError as exc:
        _write_status(stderr, f"Invalid input: {exc}\n")
        return EXIT_BAD_INPUT

    _write_status(stdout, render_summary(plan, show_files=args.show_files) + "\n")

    has_eligible = bool(plan.eligible_clips)
    if plan.global_blockers or (plan.held_appearances and not has_eligible):
        _write_status(stdout, BLOCKED_LINE + "\n")
        return EXIT_PROBLEM
    if plan.held_appearances:
        if args.preview:
            _write_status(stdout, PARTIAL_PREVIEW_LINE + "\n")
            return EXIT_OK
        if not interactive:
            _write_status(stdout, PARTIAL_NONINTERACTIVE_LINE + "\n")
            return EXIT_PROBLEM
    else:
        if args.preview:
            _write_status(stdout, NOTHING_MOVED_LINE + "\n")
            return EXIT_OK
        if not plan.clips:
            _write_status(stdout, NO_WORK_LINE + "\n")
            return EXIT_OK
        if not interactive:
            _write_status(stdout, NONINTERACTIVE_LINE + "\n")
            return EXIT_PROBLEM

    # The approval prompt, its warning and the typed answer stay plain and
    # behave exactly as before; only status lines around it are colored at the
    # final destination.
    if not ask_for_approval(plan, stdin, stdout):
        _write_status(stdout, CANCELLED_LINE + "\n")
        return EXIT_OK

    result = apply_plan(
        plan,
        clock=clock,
        sleep=sleep,
        lock_factory=lock_factory,
        probe=probe,
        renamer=renamer,
        before_move=before_move,
        recycle_folder=recycle_folder,
    )
    for line in result.lines():
        _write_status(stdout, line + "\n")
    return result.exit_code


if __name__ == "__main__":
    sys.exit(main())
