"""Move every Clip in an old save folder into the Day Folder layout, once.

This is a one-off job, not a mode of the Daily Cleanup. The cleanup is pointed
at one Day Folder and knows one day; this program is pointed at a whole save
folder written before Day Folders existed, and it *creates* days. Its input and
its lifetime are different, so it is a different program.

A Clip's day comes from the date written in its file name alone. No past
Schedule is replayed: those Schedules were edited repeatedly and rebuilding
them is guesswork, while the name is the only evidence that survived. Screen
Clips and nameless Clips land at their date's Day Folder top level; an old
Person Folder is split per date, because a real one holds two or three dates.
Names are never changed. Anything that is not a Clip — the marker file, logs,
unrelated files — stays exactly where it is and is listed in the report note.

Safety rests on one rule, and it is non-negotiable: a source file is removed
only after a target with the same name exists at the same size. Same name and
same size at the target therefore means an earlier run already moved that Clip:
the source is the leftover, so it is removed. Same name but a different size
means two genuinely different Clips: the incoming file is left alone for a
human to decide. A run interrupted halfway leaves copies on both sides, and
running the program again simply finishes the job, so there is no progress
file to corrupt.

The program refuses to run at all while a Clip in the old folder is still
growing, because moving a file mid-write would produce a broken Clip. That
refusal is decided by two size reads, never by scanning the process table: a
process scan breaks when a copy is renamed and says nothing on another machine.

This module owns the disk and the clock boundaries. It reads the folder-prefix
setting for the Day Folder name, but never reads a Schedule and never asks the
recorder anything. It exits 0 when the move ran, 1 when it refused, and 2 when
the argument is not a folder.

Reporting has two surfaces here, and the second is not the cleanup's. The log
beside the program is the step-by-step trail for diagnosis, and it follows the
project's one logging setup: same line format, same size cap, same kept copies,
so a non-Latin Clean Name survives and one habit reads every log. The report note
inside the old folder is this program's own artifact: it says what moved, what
was skipped, and what was left behind, with reasons, and it is rewritten on each
run. The setup is shared with the cleanup rather than copied, because two
programs that each spell their own logging invite the drift it exists to end.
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

import datetime
import logging
import os
import re
import shutil
import sys
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from dotenv import load_dotenv

from core import day_folders
from core import logging_setup
from core.clip_names import read_clip_name
from core.streams_config import load_streams_settings

logger = logging.getLogger(__name__)

# The report note left in the old folder. It is this program's own artifact,
# so a re-run overwrites it and never reports it as an unrelated file.
REPORT_FILENAME = "move-old-recordings.txt"

# The program's own log file, next to this file, rotated the same way as the
# cleanup's so a long one-off run cannot fill the disk with text.
LOG_FILENAME = "move_old_recordings.log"
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUPS = 5

# Anything this program writes under a temporary name starts with this, so a
# resumed run can recognise and sweep its own leftovers.
TEMP_NAME_PREFIX = ".move-old-tmp-"

# Windows refuses a path of MAX_PATH (260) characters including the closing
# terminator, unless long paths were enabled by hand. A target is skipped and
# reported rather than allowed to fail the whole run.
DEFAULT_PATH_LENGTH_LIMIT = 260

# One poll of a Clip's size is not proof that it is still; two reads a few
# seconds apart are what the cleanup's own front guard uses too, before it
# touches anything.
GROWTH_CHECK_SECONDS = 15.0

EXIT_DONE = 0
EXIT_REFUSED = 1
EXIT_BAD_INPUT = 2

# A Day Folder's name ends in an eight-digit date, with an optional prefix and
# one dash. The old prefix is not known, which is the point: a folder already
# ending in the date is reused whatever its prefix.
_DAY_FOLDER_NAME = re.compile(r"^(?:(?P<prefix>.*)-)?(?P<date>[0-9]{8})$")

# Reasons a file ends up in the report rather than at a target.
NOT_A_CLIP = "not a Clip name"
ALREADY_MOVED = "already moved (same name and size)"
NAME_CLASH = "name clash: the target exists at a different size"
PATH_TOO_LONG = "path too long for Windows"
STILL_GROWING = "still growing, so it was left alone"
UNREADABLE_SIZE = "its size could not be read"


@dataclass(frozen=True)
class SourceClip:
    """One Clip found in the old folder, with where it should end up.

    *person_folder* is the old Person Folder's own name, kept exactly, or None
    for a Clip that sits at the old folder's top level and for a nameless
    Clip. *reading* is the day and clock the name carries. *size* is the size
    measured during the scan, which is the size the move is checked against.
    """

    path: str
    relative: str
    person_folder: Optional[str]
    date: datetime.date
    size: int


@dataclass
class MoveOutcome:
    """Everything the run did, ready for the note and the console.

    *moved* holds source-and-target pairs, *already_moved* the sources removed
    as leftovers of an earlier run, and *left* every file that stayed put with
    its reason. *notes* carries things that are not about one file, such as two
    Day Folders ending in the same date.
    """

    exit_code: int
    moved: List[Tuple[str, str]] = field(default_factory=list)
    already_moved: List[str] = field(default_factory=list)
    left: List[Tuple[str, str]] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)


def move_recordings(
    save_folder: str,
    folder_prefix: str,
    *,
    wait_seconds: float = GROWTH_CHECK_SECONDS,
    path_length_limit: int = DEFAULT_PATH_LENGTH_LIMIT,
    size_reader: Callable[[str], int] = os.path.getsize,
    pause: Callable[[float], None] = time.sleep,
    now: Callable[[], datetime.datetime] = datetime.datetime.now,
) -> MoveOutcome:
    """Move every Clip in *save_folder* into its Day Folder and write the note.

    *save_folder* must exist; when it does not, nothing happens and the answer
    is the bad-input exit code. Every Clip's size is read twice with *pause*
    between the reads, both in the old layout and in any Day Folder already
    there; if any of them changed, the automator is still writing and the whole
    run refuses before touching anything.

    The note is written into *save_folder* for every run that was allowed to
    start, so a human can see what moved and what was left. A refused run
    writes nothing, because a refusal must change nothing.
    """
    started = now()
    if not os.path.isdir(save_folder):
        return MoveOutcome(
            exit_code=EXIT_BAD_INPUT,
            notes=[f"'{save_folder}' is not a folder"],
        )

    clips, others, person_folders, day_folder_names = _scan_folder(
        save_folder, size_reader
    )

    # The recording guard. Old Clips are not the only evidence that a run is
    # live: the automator writes into Day Folders, so a file growing there
    # counts too, and refusing then keeps a new Clip safe from a clash.
    watched = {clip.path: clip.size for clip in clips}
    watched.update(
        _sizes_in_day_folders(save_folder, day_folder_names, size_reader)
    )
    grew = _find_growing_files(watched, size_reader, pause, wait_seconds)
    if grew:
        return MoveOutcome(
            exit_code=EXIT_REFUSED,
            notes=[
                f"A Clip in '{save_folder}' is still growing, so the automator "
                f"is probably recording. Nothing was touched. The growing "
                f"files were: "
                + ", ".join(
                    os.path.relpath(path, save_folder) for path in grew
                )
            ],
        )

    # Only now, with the run allowed to start, is it safe to remove this
    # program's own scratch left by an interrupted earlier run.
    _sweep_temporary_files(save_folder)

    outcome = MoveOutcome(exit_code=EXIT_DONE, left=list(others))
    outcome.notes.extend(_case_collision_notes(person_folders))

    day_folders_by_date: Dict[datetime.date, str] = {}
    for day in {clip.date for clip in clips}:
        folder_name, duplicates = _choose_day_folder(
            folder_prefix, day, day_folder_names
        )
        day_folders_by_date[day] = os.path.join(save_folder, folder_name)
        if duplicates:
            outcome.notes.append(
                f"more than one Day Folder ends in {day:%Y%m%d}; using "
                f"'{folder_name}' and leaving the others alone: "
                + ", ".join(duplicates)
            )

    for clip in clips:
        _move_clip(
            clip,
            save_folder,
            day_folders_by_date,
            outcome,
            path_length_limit,
            size_reader,
        )

    _remove_emptied_person_folders(save_folder, person_folders)

    try:
        _write_report_note(save_folder, outcome, started, now())
    except OSError as error:
        # The Clips are safe and the run can simply be repeated, but a run
        # whose note could not be written is not a complete run.
        logger.error(f"The report note could not be written: {error}")
        outcome.notes.append(f"the report note could not be written: {error}")
        outcome.exit_code = EXIT_REFUSED
    return outcome


def _scan_folder(
    save_folder: str, size_reader: Callable[[str], int]
) -> Tuple[
    List[SourceClip],
    List[Tuple[str, str]],
    List[str],
    List[str],
]:
    """Read the old folder one level deep and sort what is in it.

    The old layout is flat: Clips at the top, and Person Folders directly
    inside it. Anything that looks like a Day Folder is skipped whole, so a
    re-run never mistakes the new layout for an old Person Folder.
    """
    clips: List[SourceClip] = []
    others: List[Tuple[str, str]] = []
    person_folders: List[str] = []
    day_folder_names: List[str] = []

    entries = _entries_in(save_folder, others, save_folder)
    for entry in entries:
        if entry.name == REPORT_FILENAME:
            continue
        if entry.name.startswith(TEMP_NAME_PREFIX):
            # This program's own scratch from an interrupted run; it is swept
            # below and never belongs in the note.
            continue
        if entry.is_dir():
            if _day_folder_date(entry.name) is not None:
                day_folder_names.append(entry.name)
                continue
            person_folders.append(entry.name)
            _scan_person_folder(
                entry.path, entry.name, save_folder, size_reader, clips, others
            )
        elif entry.is_file():
            _consider_clip(
                entry.path, entry.name, None, save_folder, size_reader, clips, others
            )
        else:
            others.append((entry.name, "neither a file nor a folder"))

    return clips, others, person_folders, day_folder_names


def _scan_person_folder(
    folder: str,
    folder_name: str,
    save_folder: str,
    size_reader: Callable[[str], int],
    clips: List[SourceClip],
    others: List[Tuple[str, str]],
) -> None:
    """Collect the Clips of one old Person Folder.

    A Clip inside a Person Folder belongs to that folder unless its name
    carries no person part: a nameless Clip goes to the Day Folder's top level,
    exactly as the new layout puts it.
    """
    for entry in _entries_in(folder, others, save_folder):
        if entry.is_dir():
            others.append(
                (
                    os.path.relpath(entry.path, save_folder),
                    "a folder inside a Person Folder, left as it is",
                )
            )
            continue
        if not entry.is_file():
            others.append(
                (
                    os.path.relpath(entry.path, save_folder),
                    "neither a file nor a folder",
                )
            )
            continue
        _consider_clip(
            entry.path,
            entry.name,
            folder_name,
            save_folder,
            size_reader,
            clips,
            others,
        )


def _consider_clip(
    path: str,
    name: str,
    person_folder: Optional[str],
    save_folder: str,
    size_reader: Callable[[str], int],
    clips: List[SourceClip],
    others: List[Tuple[str, str]],
) -> None:
    """Add *path* to the Clips or to the left-behind list, never guess which."""
    if name.startswith(TEMP_NAME_PREFIX):
        # This program's own scratch from an interrupted run, swept later.
        return
    reading = read_clip_name(name)
    if reading is None:
        others.append((os.path.relpath(path, save_folder), NOT_A_CLIP))
        return
    try:
        size = size_reader(path)
    except OSError:
        others.append((os.path.relpath(path, save_folder), UNREADABLE_SIZE))
        return
    # A nameless Clip is never filed under the folder it happened to sit in.
    belongs_to = person_folder if reading.person else None
    clips.append(
        SourceClip(
            path=path,
            relative=os.path.relpath(path, save_folder),
            person_folder=belongs_to,
            date=reading.date,
            size=size,
        )
    )


def _entries_in(
    folder: str, others: List[Tuple[str, str]], save_folder: str
) -> List[os.DirEntry]:
    """Return *folder*'s entries, reporting the folder itself if it is unreadable."""
    try:
        with os.scandir(folder) as scanning:
            return sorted(scanning, key=lambda entry: entry.name.casefold())
    except OSError as error:
        others.append(
            (os.path.relpath(folder, save_folder), f"could not be read: {error}")
        )
        return []


def _sizes_in_day_folders(
    save_folder: str,
    day_folder_names: List[str],
    size_reader: Callable[[str], int],
) -> Dict[str, int]:
    """Return the size of every file already inside a Day Folder.

    These files are never moved, but one of them growing is proof the
    automator is writing right now, which is exactly what the guard must see.
    Only Clips are read, so the cleanup's note and a folder's marker file do
    not slow the check down.
    """
    sizes: Dict[str, int] = {}
    for folder_name in day_folder_names:
        for folder, _subfolders, files in os.walk(
            os.path.join(save_folder, folder_name)
        ):
            for name in files:
                path = os.path.join(folder, name)
                if read_clip_name(name) is None:
                    continue
                try:
                    sizes[path] = size_reader(path)
                except OSError:
                    continue
    return sizes


def _find_growing_files(
    watched: Dict[str, int],
    size_reader: Callable[[str], int],
    pause: Callable[[float], None],
    wait_seconds: float,
) -> List[str]:
    """Return the files whose size changed between two reads.

    This is the recording guard. The pause is what makes the second read worth
    anything; without it a file that was just opened looks still. A file that
    vanishes or becomes unreadable between the reads is not growing, and the
    move reports it on its own.
    """
    if not watched:
        return []
    pause(wait_seconds)
    grew = []
    for path, before in watched.items():
        try:
            after = size_reader(path)
        except OSError:
            continue
        if after != before:
            grew.append(path)
    return grew


def _move_clip(
    clip: SourceClip,
    save_folder: str,
    day_folders_by_date: Dict[datetime.date, str],
    outcome: MoveOutcome,
    path_length_limit: int,
    size_reader: Callable[[str], int],
) -> None:
    """Move, skip, or report one Clip, following the clash rules exactly."""
    try:
        current_size = size_reader(clip.path)
    except OSError:
        outcome.left.append((clip.relative, UNREADABLE_SIZE))
        return
    if current_size != clip.size:
        outcome.left.append((clip.relative, STILL_GROWING))
        return

    day_folder = day_folders_by_date[clip.date]
    if clip.person_folder:
        target_folder = day_folders.person_folder_path(day_folder, clip.person_folder)
    else:
        target_folder = day_folder
    target = os.path.join(target_folder, os.path.basename(clip.path))

    if len(target) >= path_length_limit:
        outcome.left.append((clip.relative, PATH_TOO_LONG))
        return

    try:
        result = _move_file(clip.path, target, clip.size, size_reader)
    except OSError as error:
        outcome.left.append((clip.relative, f"could not be moved: {error}"))
        return

    target_relative = os.path.relpath(target, save_folder)
    if result == "moved":
        outcome.moved.append((clip.relative, target_relative))
    elif result == "already":
        outcome.already_moved.append(clip.relative)
    else:
        outcome.left.append((clip.relative, NAME_CLASH))


def _move_file(
    source: str,
    target: str,
    expected_size: int,
    size_reader: Callable[[str], int],
) -> str:
    """Put *source* at *target* without ever overwriting, and answer what happened.

    The answers are ``moved``, ``already`` (the target was the same Clip at the
    same size, so the source was the leftover and was removed), and ``clash``
    (the target is a different Clip, so nothing was touched).

    A rename inside one disk is atomic: the source and the target are the same
    file at every instant, so nothing can be lost by an interruption. Across
    disks a copy is needed, and there the source is removed only after the copy
    at the target is proven to be the same size — that ordering is the whole
    interruption-safety story.
    """
    if os.path.exists(target):
        if size_reader(target) == expected_size:
            os.remove(source)
            return "already"
        return "clash"

    os.makedirs(os.path.dirname(target), exist_ok=True)
    _move_bytes(source, target, expected_size, size_reader)
    return "moved"


def _move_bytes(
    source: str,
    target: str,
    expected_size: int,
    size_reader: Callable[[str], int],
) -> None:
    """Rename *source* to *target*, copying through a temporary name across disks.

    A failed rename is most often a different disk, so a full copy takes over.
    The copy is written under this program's temporary prefix, checked against
    the source's size, and only then named as the target. Only after that is
    the source removed. An interruption leaves at most one temporary file,
    which the next run sweeps.
    """
    try:
        os.rename(source, target)
        return
    except OSError:
        # Any reason other than a different disk surfaces from the copy below,
        # which is the only remaining route.
        pass

    temporary = os.path.join(
        os.path.dirname(target), TEMP_NAME_PREFIX + os.path.basename(target)
    )
    try:
        shutil.copyfile(source, temporary)
        if size_reader(temporary) != expected_size:
            raise OSError(
                f"the copy at '{temporary}' is not the same size as '{source}'"
            )
        os.rename(temporary, target)
    except OSError:
        _remove_quietly(temporary)
        raise

    # The target is proven present and equal, so the source is now safe to
    # remove. Nothing above this line ever deleted it.
    if os.path.exists(source) and size_reader(target) == expected_size:
        os.remove(source)


def _choose_day_folder(
    folder_prefix: str,
    day: datetime.date,
    day_folder_names: List[str],
) -> Tuple[str, List[str]]:
    """Return the Day Folder to use for *day*, plus any competing folders.

    A folder already ending in the date is reused whatever its prefix, so a
    prefix edit between runs can never create a second folder for one day. The
    folder the current prefix names wins when it exists; otherwise the first
    folder in sorted order is used for stability.
    """
    wanted = day_folders.day_folder_name(folder_prefix, day)
    candidates = [
        name for name in day_folder_names if _day_folder_date(name) == day
    ]
    if wanted in candidates:
        chosen = wanted
    elif candidates:
        chosen = sorted(candidates)[0]
    else:
        chosen = wanted
    duplicates = sorted(name for name in candidates if name != chosen)
    return chosen, duplicates


def _day_folder_date(folder_name: str) -> Optional[datetime.date]:
    """Return the date a folder name ends in, or None when it is no Day Folder."""
    matched = _DAY_FOLDER_NAME.match(folder_name)
    if matched is None:
        return None
    try:
        return datetime.datetime.strptime(
            matched.group("date"), day_folders.DAY_FOLDER_DATE_FORMAT
        ).date()
    except ValueError:
        return None


def find_case_collisions(names: List[str]) -> List[Tuple[str, str]]:
    """Return person folder names that differ only by letter case.

    Windows treats such folders as one, so two old folders whose names differ
    only in case would silently share the new Person Folder. None exist on the
    real disk this was written for, but the rule has to exist because the old
    folder may have been copied from a disk that is case sensitive.
    """
    by_lowercase: Dict[str, List[str]] = {}
    for name in names:
        by_lowercase.setdefault(name.casefold(), []).append(name)

    collisions: List[Tuple[str, str]] = []
    for group in by_lowercase.values():
        if len(group) > 1:
            ordered = sorted(group)
            first = ordered[0]
            for other in ordered[1:]:
                collisions.append((first, other))
    return collisions


def _case_collision_notes(person_folders: List[str]) -> List[str]:
    """Turn letter-case collisions into report notes."""
    notes = []
    for first, other in find_case_collisions(person_folders):
        notes.append(
            f"Person Folders '{first}' and '{other}' differ only by letter "
            f"case and share one folder on Windows; both were split into "
            f"their date's Day Folder under the same name"
        )
    return notes


def _remove_emptied_person_folders(
    save_folder: str, person_folders: List[str]
) -> None:
    """Remove an old Person Folder only when the move left it truly empty.

    The old save folder itself is always kept, because it may hold the marker
    file, logs, and files this job does not own.
    """
    for name in person_folders:
        folder = os.path.join(save_folder, name)
        try:
            if os.path.isdir(folder) and not os.listdir(folder):
                os.rmdir(folder)
        except OSError:
            # A folder another program is looking at can refuse to go; it is
            # empty anyway, so leaving it is harmless.
            logger.debug(f"Could not remove the empty old folder '{folder}'.")


def _sweep_temporary_files(save_folder: str) -> None:
    """Remove this program's own leftover temporary files from an earlier run.

    Only names under :data:`TEMP_NAME_PREFIX` are touched. They are this
    program's scratch and were never a record of anything.
    """
    for folder, _subfolders, files in os.walk(save_folder):
        for name in files:
            if name.startswith(TEMP_NAME_PREFIX):
                _remove_quietly(os.path.join(folder, name))


def _remove_quietly(path: str) -> None:
    """Remove *path*, ignoring a file that is already gone."""
    try:
        os.remove(path)
    except OSError:
        pass


def build_report(
    outcome: MoveOutcome,
    started: datetime.datetime,
    finished: datetime.datetime,
) -> str:
    """Return the note's text: what moved, what was skipped, what was left.

    The note is the human's confirmation that the one-off run worked, so every
    file that stayed put carries its reason.
    """
    lines = [
        "Move of old recordings into Day Folders",
        f"Started  {started.isoformat(timespec='seconds')}",
    ]
    for source, target in outcome.moved:
        lines.append(f"MOVED     {source} -> {target}")
    for source in outcome.already_moved:
        lines.append(f"SKIPPED   {source}  {ALREADY_MOVED}")
    for source, reason in outcome.left:
        lines.append(f"LEFT      {source}  {reason}")
    for note in outcome.notes:
        lines.append(f"NOTE      {note}")
    lines.append(
        "SUMMARY   "
        f"moved={len(outcome.moved)} "
        f"already_moved={len(outcome.already_moved)} "
        f"left_behind={len(outcome.left)}"
    )
    lines.append(f"FINISHED  {finished.isoformat(timespec='seconds')}")
    return "\n".join(lines) + "\n"


def _write_report_note(
    save_folder: str,
    outcome: MoveOutcome,
    started: datetime.datetime,
    finished: datetime.datetime,
) -> None:
    """Write the note into the old folder, replacing any earlier one."""
    note_path = os.path.join(save_folder, REPORT_FILENAME)
    with open(note_path, "w", encoding="utf-8", newline="") as note:
        note.write(build_report(outcome, started, finished))


def configure_logging() -> None:
    """Send log lines to the console and to ``move_old_recordings.log``.

    The line format, the size cap, the kept copies, and the UTF-8 handling all
    come from the one shared setup, so this program's log reads exactly like the
    cleanup's and a non-Latin Clean Name survives in both. The report note this
    program leaves inside the old folder is a different artifact and is written
    by :func:`write_report`, unchanged.
    """
    logging_setup.configure_logging(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), LOG_FILENAME),
        level=logging.INFO,
        tag="move_old_recordings",
        max_bytes=LOG_MAX_BYTES,
        backup_count=LOG_BACKUPS,
    )


def _print_summary(outcome: MoveOutcome) -> None:
    """Print the same counts the note carries, so the console is enough."""
    for note in outcome.notes:
        logger.info(note)
    logger.info(
        f"Moved {len(outcome.moved)} Clip(s); {len(outcome.already_moved)} "
        f"were already moved; {len(outcome.left)} file(s) left behind."
    )


def main(argv: Optional[List[str]] = None) -> int:
    """Run the move for the folder named on the command line, or the setting.

    With no argument the Clips folder from ``.env`` is used, which is the old
    save folder on the machine this was written for.
    """
    arguments = sys.argv[1:] if argv is None else argv
    configure_logging()

    if any(argument in ("-h", "--help") for argument in arguments):
        print(
            "Usage: python move_old_recordings.py [SAVE FOLDER]\n"
            "Moves old Clips into Day Folders once. Safe to run again."
        )
        return EXIT_DONE

    load_dotenv()
    settings = load_streams_settings()
    save_folder = os.path.abspath(arguments[0]) if arguments else settings.output_dir

    outcome = move_recordings(save_folder, settings.folder_prefix)
    _print_summary(outcome)
    return outcome.exit_code


if __name__ == "__main__":
    sys.exit(main())
