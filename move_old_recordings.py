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
only after a durable operation record ties the exact source and destination to
the same bytes and shows this program put the destination there. Same name and
same size alone prove nothing; an equal-size different file, or even an
identical unclaimed target, leaves the source in place for a human to decide.
The record is written before committing, a same-disk move uses a no-replacement
rename, and a copy goes through an exclusively created staging file whose full
bytes and identity are verified before publishing without replacement. The
published file and unchanged surviving source are checked before the source is
removed. A run interrupted before or after publication, or before or after
source removal, is reconciled from that record; staging cleanup touches only
files the record proves it owns.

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
import hashlib
import json
import logging
import os
import re
import stat
import sys
import tempfile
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
# resumed run can recognise its own staging files. Only files named by a
# durable operation record are ever cleaned up.
TEMP_NAME_PREFIX = ".move-old-tmp-"

# The durable operation records live in this hidden folder inside the old
# save folder. It is not a Clip and never appears in the report note.
STATE_DIRNAME = ".move-old-recordings"

# Operation record states, in the order an operation moves through them.
STATE_PREPARED = "prepared"
STATE_STAGING = "staging"
STATE_STAGED = "staged"
STATE_PUBLISHED = "published"
STATE_COMMITTED = "committed"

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
ALREADY_MOVED = "already moved (proved by this tool's recorded operation)"
NAME_CLASH = "name clash: the target already exists and is not proved by a recorded operation"
PATH_TOO_LONG = "path too long for Windows"
STILL_GROWING = "still growing, so it was left alone"
UNREADABLE_SIZE = "its size could not be read"
WRONG_CASE_PARENT = "wrong-case or aliased destination parent; not used"
SOURCE_REPLACED = "the source was replaced or changed since its operation was recorded"
DESTINATION_REPLACED = "the destination was replaced since its operation was recorded"
STAGING_REPLACED = "staging file was replaced; left untouched"
SOURCE_UNSAFE = "the source is a link, junction or not an ordinary file"
COMMITTED_CONFLICT = "the target belongs to an already committed move; source held"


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

    try:
        records = _load_records(save_folder)
    except OSError as error:
        return MoveOutcome(
            exit_code=EXIT_REFUSED,
            notes=[
                f"The operation records in '{save_folder}' could not be read: "
                f"{error}. Nothing was touched."
            ],
        )

    outcome = MoveOutcome(exit_code=EXIT_DONE, left=list(others))
    outcome.notes.extend(_case_collision_notes(person_folders))

    _cleanup_owned_staging(save_folder, records)
    records_by_id = {
        record.get("operation_id"): record
        for record in records
        if record.get("operation_id")
    }
    clip_paths = {os.path.abspath(clip.path) for clip in clips}
    _reconcile_orphan_records(save_folder, records, clip_paths, outcome)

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
            records_by_id,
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
        if entry.name == STATE_DIRNAME:
            continue
        if entry.name.startswith(TEMP_NAME_PREFIX):
            # This program's own scratch from an interrupted run; it is swept
            # below and never belongs in the note.
            continue
        if entry.is_dir():
            try:
                entry_st = os.lstat(entry.path)
            except OSError:
                entry_st = None
            if entry_st is not None and _is_reparse(entry_st):
                others.append(
                    (
                        entry.name,
                        "a link or junction folder, left as it is",
                    )
                )
                continue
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


def _is_reparse(st: os.stat_result) -> bool:
    """Return True for a symbolic link, junction or other redirected entry."""
    if stat.S_ISLNK(st.st_mode):
        return True
    attributes = getattr(st, "st_file_attributes", 0)
    return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def _walk_destination_parents(
    save_folder: str,
    target: str,
    *,
    create: bool,
) -> Tuple[bool, str, Optional[str]]:
    """Check the destination folders one component at a time under their parent.

    Returns ``(ok, reason, parent_path)``. When *create* is false and a folder
    is missing, ``parent_path`` is None because the remaining path does not
    exist yet. With *create* true missing folders are made with an exclusive
    mkdir and each one is checked again.
    """
    save_abs = os.path.abspath(save_folder)
    target_abs = os.path.abspath(target)
    relative = os.path.relpath(target_abs, save_abs)
    if relative == os.curdir or relative.startswith(os.pardir + os.sep) or os.path.isabs(relative):
        return False, "the destination is outside the save folder", None
    parts = [part for part in relative.split(os.sep) if part]
    if not parts:
        return False, "the destination has no filename", None
    directories = parts[:-1]
    current = save_abs
    try:
        save_st = os.lstat(current)
    except OSError as error:
        return False, f"could not check the save folder: {error}", None
    if _is_reparse(save_st):
        return False, "the save folder is a link or junction", None
    if not stat.S_ISDIR(save_st.st_mode):
        return False, "the save folder is not a folder", None

    for part in directories:
        intended = os.path.join(current, part)
        try:
            with os.scandir(current) as scanning:
                names = [entry.name for entry in scanning]
        except OSError as error:
            return False, f"could not list destination folder: {error}", None
        try:
            st = os.lstat(intended)
            exists = True
        except FileNotFoundError:
            exists = False
        except OSError as error:
            return False, f"could not check destination folder: {error}", None
        if exists and part not in names:
            matches = sorted(name for name in names if name.casefold() == part.casefold())
            if matches and any(name != part for name in matches):
                return (
                    False,
                    f"destination folder is spelled {', '.join(repr(name) for name in matches)}, "
                    f"not {part!r}; wrong spelling is not used",
                    None,
                )
            return (
                False,
                f"destination folder '{intended}' is reached through a different "
                "spelling, short name or alias; it is not used",
                None,
            )
        if exists:
            if _is_reparse(st):
                return False, f"destination folder '{intended}' is a link or junction", None
            if not stat.S_ISDIR(st.st_mode):
                return False, f"destination entry '{intended}' is not a folder", None
            current = intended
            continue
        # No exact listing and no resolved entry: the slot is missing.
        if not create:
            return True, "", None
        try:
            os.mkdir(intended)
        except FileExistsError:
            # Another writer may have made the exact folder just now; check it.
            try:
                st_after = os.lstat(intended)
            except OSError as error:
                return False, f"could not check destination folder: {error}", None
            if _is_reparse(st_after):
                return False, f"destination folder '{intended}' is a link or junction", None
            if not stat.S_ISDIR(st_after.st_mode):
                return False, f"destination entry '{intended}' is not a folder", None
            try:
                with os.scandir(current) as scanning:
                    after_names = [entry.name for entry in scanning]
            except OSError as error:
                return False, f"could not list destination folder: {error}", None
            if part not in after_names:
                return (
                    False,
                    f"destination folder '{intended}' is reached through a different "
                    "spelling, short name or alias; it is not used",
                    None,
                )
        except OSError as error:
            return False, f"could not create destination folder '{intended}': {error}", None
        try:
            created_st = os.lstat(intended)
        except OSError as error:
            return False, f"could not check created destination folder: {error}", None
        if _is_reparse(created_st) or not stat.S_ISDIR(created_st.st_mode):
            return False, f"created destination folder '{intended}' is not an ordinary folder", None
        current = intended
    return True, "", current


def _inspect_target_slot(parent: str, name: str) -> Tuple[bool, str]:
    """Check that the exact target filename slot is free under *parent*."""
    intended = os.path.join(parent, name)
    try:
        with os.scandir(parent) as scanning:
            names = [entry.name for entry in scanning]
    except OSError as error:
        return False, f"could not check the target folder: {error}"
    if name in names:
        return False, NAME_CLASH
    try:
        st = os.lstat(intended)
    except FileNotFoundError:
        return True, ""
    except OSError as error:
        return False, f"could not check the target: {error}"
    if st is not None:
        matches = sorted(entry for entry in names if entry.casefold() == name.casefold())
        if matches:
            return (
                False,
                f"target is spelled {', '.join(repr(entry) for entry in matches)}, "
                f"not {name!r}; wrong spelling or alias is not used",
            )
        return (
            False,
            f"target '{intended}' is reached through a different spelling, short "
            "name or alias; it is not used",
        )
    return True, ""


def _inspect_destination(save_folder: str, target: str) -> Tuple[bool, str]:
    """Read-only physical check of the target slot and all of its parents."""
    ok, reason, parent = _walk_destination_parents(save_folder, target, create=False)
    if not ok:
        return False, reason
    if parent is None:
        return True, ""
    return _inspect_target_slot(parent, os.path.basename(os.path.abspath(target)))


def _prepare_destination(save_folder: str, target: str) -> Tuple[bool, str]:
    """Create any missing target parents exclusively and check the target slot."""
    ok, reason, parent = _walk_destination_parents(save_folder, target, create=True)
    if not ok:
        return False, reason
    if parent is None:
        return False, "the destination parent could not be prepared"
    return _inspect_target_slot(parent, os.path.basename(os.path.abspath(target)))


def _hash_file(path: str) -> str:
    """Return the SHA-256 of every byte in *path*."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _stat_fields(st: os.stat_result) -> Dict[str, int]:
    return {
        "device": int(st.st_dev),
        "inode": int(st.st_ino),
        "size": int(st.st_size),
        "mtime_ns": int(st.st_mtime_ns),
    }


def _require_regular(path: str) -> os.stat_result:
    st = os.lstat(path)
    if _is_reparse(st):
        raise OSError(f"'{path}' is a link or junction")
    if not stat.S_ISREG(st.st_mode):
        raise OSError(f"'{path}' is not an ordinary file")
    return st


def _quick_identity(path: str) -> Dict[str, int]:
    return _stat_fields(_require_regular(path))


def _file_identity(path: str) -> Dict[str, object]:
    """Return stable stat fields and a complete content hash for *path*."""
    before = _stat_fields(_require_regular(path))
    sha256 = _hash_file(path)
    after = _stat_fields(_require_regular(path))
    if before != after:
        raise OSError(f"'{path}' changed while it was being read")
    identity: Dict[str, object] = dict(after)
    identity["sha256"] = sha256
    return identity


def _matches_identity(
    current: Optional[Dict[str, object]],
    recorded: Optional[Dict[str, object]],
    *,
    check_hash: bool = True,
) -> bool:
    if not current or not recorded:
        return False
    for key in ("device", "inode", "size", "mtime_ns"):
        if key not in current or key not in recorded:
            return False
        if int(current[key]) != int(recorded[key]):
            return False
    if check_hash:
        current_hash = current.get("sha256")
        recorded_hash = recorded.get("sha256")
        if not current_hash or not recorded_hash:
            return False
        if current_hash != recorded_hash:
            return False
    return True


def _state_dir(save_folder: str) -> str:
    return os.path.join(os.path.abspath(save_folder), STATE_DIRNAME)


def _operation_id(source: str, target: str) -> str:
    text = os.path.abspath(source) + "\n" + os.path.abspath(target)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


def _ensure_state_dir(save_folder: str) -> str:
    state_dir = _state_dir(save_folder)
    if os.path.lexists(state_dir):
        st = os.lstat(state_dir)
        if _is_reparse(st) or not stat.S_ISDIR(st.st_mode):
            raise OSError(f"the operation record folder '{state_dir}' is not an ordinary folder")
        return state_dir
    try:
        os.mkdir(state_dir)
    except FileExistsError:
        st = os.lstat(state_dir)
        if _is_reparse(st) or not stat.S_ISDIR(st.st_mode):
            raise OSError(f"the operation record folder '{state_dir}' is not an ordinary folder")
    return state_dir


def _write_record(save_folder: str, record: Dict[str, object]) -> None:
    """Write one operation record durably before the next committing step."""
    state_dir = _ensure_state_dir(save_folder)
    operation_id = str(record["operation_id"])
    record_path = os.path.join(state_dir, operation_id + ".json")
    data = json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True)
    fd, temporary = tempfile.mkstemp(
        prefix=operation_id + ".", suffix=".tmp", dir=state_dir
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, record_path)
    except BaseException:
        try:
            os.remove(temporary)
        except OSError:
            pass
        raise


def _load_records(save_folder: str) -> List[Dict[str, object]]:
    state_dir = _state_dir(save_folder)
    if not os.path.lexists(state_dir):
        return []
    st = os.lstat(state_dir)
    if _is_reparse(st) or not stat.S_ISDIR(st.st_mode):
        raise OSError(
            f"the operation record folder '{state_dir}' is a link, junction or not a folder"
        )
    records: List[Dict[str, object]] = []
    try:
        with os.scandir(state_dir) as scanning:
            entries = sorted(scanning, key=lambda entry: entry.name)
    except OSError as error:
        raise OSError(f"could not list operation records: {error}") from error
    for entry in entries:
        if not entry.name.endswith(".json"):
            continue
        if not entry.is_file(follow_symlinks=False):
            continue
        try:
            with open(entry.path, "r", encoding="utf-8") as handle:
                record = json.load(handle)
        except (OSError, ValueError) as error:
            logger.warning(f"Ignored unreadable operation record '{entry.path}': {error}")
            continue
        if not isinstance(record, dict):
            continue
        if not record.get("source") or not record.get("target"):
            continue
        if not record.get("operation_id"):
            record["operation_id"] = os.path.splitext(entry.name)[0]
        records.append(record)
    return records


def _same_file_object(
    current: Optional[Dict[str, object]],
    recorded: Optional[Dict[str, object]],
) -> bool:
    if not current or not recorded:
        return False
    for key in ("device", "inode"):
        if key not in current or key not in recorded:
            return False
        if int(current[key]) != int(recorded[key]):
            return False
    return True


def _staging_file_matches(
    staged_path: str,
    recorded: Optional[Dict[str, object]],
    *,
    partial: bool,
) -> bool:
    if not recorded:
        return False
    try:
        quick = _quick_identity(staged_path)
    except OSError:
        return False
    if partial or not recorded.get("sha256"):
        return _same_file_object(quick, recorded)
    if not _matches_identity(quick, recorded, check_hash=False):
        return False
    try:
        current = _file_identity(staged_path)
    except OSError:
        return False
    return _matches_identity(current, recorded, check_hash=True)


def _remove_staging_quietly(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def _cleanup_owned_staging(
    save_folder: str, records: List[Dict[str, object]]
) -> None:
    """Remove only staging files that a recorded operation proves it owns."""
    for record in records:
        staged_path = record.get("staged_path")
        recorded = record.get("staged_identity")
        if not staged_path or not recorded:
            continue
        if not os.path.lexists(str(staged_path)):
            continue
        state = record.get("state")
        source_path = str(record.get("source") or "")
        target_path = str(record.get("target") or "")
        source_ok = False
        try:
            source_ok = _matches_identity(
                _quick_identity(source_path),
                record.get("source_identity"),
                check_hash=False,
            )
        except OSError:
            source_ok = False
        target_ok = False
        if target_path and os.path.lexists(target_path):
            try:
                target_quick = _quick_identity(target_path)
                target_ok = _matches_identity(
                    target_quick, recorded, check_hash=False
                ) or _matches_identity(
                    target_quick, record.get("source_identity"), check_hash=False
                )
            except OSError:
                target_ok = False
        if state in (STATE_STAGING, STATE_STAGED) and not source_ok and not target_ok:
            continue
        try:
            partial = (state == STATE_STAGING) or not recorded.get("sha256")
            if not _staging_file_matches(
                str(staged_path), recorded, partial=partial
            ):
                continue
            _remove_staging_quietly(str(staged_path))
            if state in (STATE_STAGING, STATE_STAGED) and not target_ok:
                record["staged_path"] = None
                record["staged_identity"] = None
                record["state"] = STATE_PREPARED
                record["method"] = None
                try:
                    _write_record(save_folder, record)
                except OSError:
                    pass
        except OSError:
            pass


def _inspect_existing_target(
    save_folder: str, target: str
) -> Tuple[str, object]:
    """Return ('missing'|'exact'|'blocked', identity or reason)."""
    target_abs = os.path.abspath(target)
    ok, reason, parent = _walk_destination_parents(
        save_folder, target_abs, create=False
    )
    if not ok:
        return "blocked", reason
    if parent is None:
        return "missing", None
    name = os.path.basename(target_abs)
    try:
        with os.scandir(parent) as scanning:
            names = [entry.name for entry in scanning]
    except OSError as error:
        return "blocked", f"could not list the target folder: {error}"
    if name not in names:
        if os.path.lexists(target_abs):
            return (
                "blocked",
                f"target '{target_abs}' is reached through a different spelling, "
                "short name or alias",
            )
        return "missing", None
    try:
        st = os.lstat(target_abs)
    except FileNotFoundError:
        return "missing", None
    except OSError as error:
        return "blocked", f"could not check the target: {error}"
    if _is_reparse(st) or not stat.S_ISREG(st.st_mode):
        return "blocked", f"target '{target_abs}' is not an ordinary file"
    try:
        identity = _file_identity(target_abs)
    except OSError as error:
        return "blocked", f"could not read the target: {error}"
    return "exact", identity


def _target_proves_record(
    record: Dict[str, object],
    target_identity: Dict[str, object],
    *,
    source_present: bool,
) -> bool:
    staged = record.get("staged_identity")
    source = record.get("source_identity")
    if isinstance(staged, dict) and staged.get("sha256"):
        if _matches_identity(target_identity, staged, check_hash=True):
            if not isinstance(source, dict) or not source.get("sha256"):
                return False
            return staged.get("sha256") == source.get("sha256")
    if not source_present and isinstance(source, dict):
        if _matches_identity(target_identity, source, check_hash=True):
            return True
    return False


def _reconcile_orphan_records(
    save_folder: str,
    records: List[Dict[str, object]],
    clip_paths: set,
    outcome: MoveOutcome,
) -> None:
    save_abs = os.path.abspath(save_folder)
    for record in records:
        if record.get("state") == STATE_COMMITTED:
            continue
        source_path = record.get("source")
        target_path = record.get("target")
        if not source_path or not target_path:
            continue
        source_abs = os.path.abspath(str(source_path))
        if source_abs in clip_paths:
            continue
        if os.path.lexists(str(source_path)):
            continue
        relative = os.path.relpath(str(source_path), save_abs)
        status, info = _inspect_existing_target(save_folder, str(target_path))
        if status == "exact" and _target_proves_record(
            record, info, source_present=False
        ):
            record["state"] = STATE_COMMITTED
            try:
                _write_record(save_folder, record)
            except OSError as error:
                outcome.notes.append(
                    f"the completion record could not be written: {error}"
                )
            outcome.already_moved.append(relative)
        elif status == "missing":
            outcome.left.append(
                (
                    relative,
                    "an interrupted move has no source and no proved target",
                )
            )
        elif status == "blocked":
            outcome.left.append((relative, str(info)))
        else:
            outcome.left.append((relative, DESTINATION_REPLACED))


def _discard_owned_staging(
    record: Dict[str, object], save_folder: str
) -> None:
    staged_path = record.get("staged_path")
    recorded = record.get("staged_identity")
    if staged_path and recorded and os.path.lexists(str(staged_path)):
        partial = (
            record.get("state") == STATE_STAGING
            or not isinstance(recorded, dict)
            or not recorded.get("sha256")
        )
        if _staging_file_matches(str(staged_path), recorded, partial=partial):
            _remove_staging_quietly(str(staged_path))
    record["staged_path"] = None
    record["staged_identity"] = None
    record["state"] = STATE_PREPARED
    record["method"] = None
    try:
        _write_record(save_folder, record)
    except OSError:
        pass


def _finish_after_publication(
    record: Dict[str, object],
    source_path: str,
    relative: str,
    outcome: MoveOutcome,
    save_folder: str,
    *,
    already: bool,
) -> None:
    try:
        current_source = _file_identity(source_path)
    except FileNotFoundError:
        record["state"] = STATE_COMMITTED
        try:
            _write_record(save_folder, record)
        except OSError as error:
            outcome.notes.append(
                f"the completion record could not be written: {error}"
            )
        if already:
            outcome.already_moved.append(relative)
        else:
            outcome.moved.append(
                (
                    relative,
                    os.path.relpath(str(record["target"]), os.path.abspath(save_folder)),
                )
            )
        return
    except OSError as error:
        outcome.left.append(
            (relative, f"could not verify the source before removing it: {error}")
        )
        return
    if not _matches_identity(
        current_source, record.get("source_identity"), check_hash=True
    ):
        outcome.left.append((relative, SOURCE_REPLACED))
        return
    try:
        os.remove(source_path)
    except FileNotFoundError:
        pass
    except OSError as error:
        outcome.left.append((relative, f"could not remove the source: {error}"))
        return
    record["state"] = STATE_COMMITTED
    try:
        _write_record(save_folder, record)
    except OSError as error:
        outcome.notes.append(f"the completion record could not be written: {error}")
    if already:
        outcome.already_moved.append(relative)
    else:
        outcome.moved.append(
            (
                relative,
                os.path.relpath(str(record["target"]), os.path.abspath(save_folder)),
            )
        )


def _copy_source_to_fd(
    source_path: str,
    stage_fd: int,
    expected_identity: Dict[str, object],
) -> None:
    """Copy every byte of *source_path* into *stage_fd* and prove the bytes."""
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    source_fd = os.open(source_path, flags)
    try:
        before_st = os.fstat(source_fd)
        if _is_reparse(before_st) or not stat.S_ISREG(before_st.st_mode):
            raise OSError("the source is not an ordinary file")
        before = _stat_fields(before_st)
        if not _matches_identity(before, expected_identity, check_hash=False):
            raise OSError("the source changed before copying")
        digest = hashlib.sha256()
        total = 0
        while True:
            chunk = os.read(source_fd, 1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
            total += len(chunk)
            view = memoryview(chunk)
            while view:
                written = os.write(stage_fd, view)
                if written <= 0:
                    raise OSError("the staged copy could not be written completely")
                view = view[written:]
    finally:
        os.close(source_fd)
    try:
        after_st = os.lstat(source_path)
    except OSError as error:
        raise OSError(f"the source disappeared during copying: {error}") from error
    if _is_reparse(after_st) or not stat.S_ISREG(after_st.st_mode):
        raise OSError("the source changed during copying")
    if _stat_fields(after_st) != before:
        raise OSError("the source changed during copying")
    if total != int(expected_identity["size"]):
        raise OSError("the staged copy is not the same size as the source")
    if digest.hexdigest() != expected_identity["sha256"]:
        raise OSError("the staged copy does not match the source bytes")


def _publish_staged_copy(
    record: Dict[str, object],
    source_path: str,
    relative: str,
    outcome: MoveOutcome,
    save_folder: str,
    path_length_limit: int,
) -> None:
    stage_path = str(record["staged_path"])
    target_path = str(record["target"])
    try:
        source_quick = _quick_identity(source_path)
    except OSError as error:
        outcome.left.append((relative, f"could not check the source: {error}"))
        return
    if not _matches_identity(
        source_quick, record.get("source_identity"), check_hash=False
    ):
        _discard_owned_staging(record, save_folder)
        outcome.left.append((relative, SOURCE_REPLACED))
        return
    destination_ok, destination_reason = _prepare_destination(
        save_folder, target_path
    )
    if not destination_ok:
        _discard_owned_staging(record, save_folder)
        outcome.left.append((relative, destination_reason))
        return
    try:
        os.rename(stage_path, target_path)
    except OSError as error:
        if os.path.lexists(target_path) and not os.path.lexists(stage_path):
            try:
                candidate = _file_identity(target_path)
            except OSError:
                candidate = None
            if candidate and _matches_identity(
                candidate, record.get("staged_identity"), check_hash=True
            ):
                pass
            else:
                outcome.left.append((relative, NAME_CLASH))
                return
        elif os.path.lexists(target_path):
            _discard_owned_staging(record, save_folder)
            outcome.left.append((relative, NAME_CLASH))
            return
        else:
            _discard_owned_staging(record, save_folder)
            outcome.left.append(
                (relative, f"could not publish the copied Clip: {error}")
            )
            return
    try:
        published = _file_identity(target_path)
    except OSError as error:
        outcome.left.append(
            (relative, f"could not verify the published file: {error}")
        )
        return
    if not _matches_identity(
        published, record.get("staged_identity"), check_hash=True
    ):
        outcome.left.append(
            (
                relative,
                "the published file did not match the verified staging file",
            )
        )
        return
    record["state"] = STATE_PUBLISHED
    record["method"] = "copy"
    try:
        _write_record(save_folder, record)
    except OSError as error:
        outcome.left.append((relative, f"could not record publication: {error}"))
        return
    _finish_after_publication(
        record, source_path, relative, outcome, save_folder, already=False
    )


def _perform_copy(
    record: Dict[str, object],
    source_path: str,
    target_path: str,
    relative: str,
    outcome: MoveOutcome,
    save_folder: str,
    path_length_limit: int,
) -> None:
    stage_path = os.path.join(
        os.path.dirname(target_path),
        TEMP_NAME_PREFIX + str(record["operation_id"]),
    )
    if len(stage_path) >= path_length_limit:
        outcome.left.append((relative, PATH_TOO_LONG))
        return
    if os.path.lexists(stage_path):
        outcome.left.append((relative, STAGING_REPLACED))
        return
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_BINARY", 0)
    )
    try:
        stage_fd = os.open(stage_path, flags, 0o600)
    except FileExistsError:
        outcome.left.append((relative, STAGING_REPLACED))
        return
    except OSError as error:
        outcome.left.append((relative, f"could not stage the copy: {error}"))
        return
    try:
        initial_st = os.fstat(stage_fd)
        initial_identity = _stat_fields(initial_st)
        initial_identity["sha256"] = None
        record["staged_path"] = stage_path
        record["staged_identity"] = initial_identity
        record["state"] = STATE_STAGING
        record["method"] = "copy"
        try:
            _write_record(save_folder, record)
        except OSError as error:
            os.close(stage_fd)
            if _staging_file_matches(stage_path, initial_identity, partial=True):
                _remove_staging_quietly(stage_path)
            record["staged_path"] = None
            record["staged_identity"] = None
            record["state"] = STATE_PREPARED
            record["method"] = None
            outcome.left.append(
                (relative, f"could not record staging: {error}")
            )
            return
        try:
            _copy_source_to_fd(
                source_path, stage_fd, record["source_identity"]
            )
            os.fsync(stage_fd)
        except OSError as error:
            os.close(stage_fd)
            if _staging_file_matches(stage_path, initial_identity, partial=True):
                _remove_staging_quietly(stage_path)
            record["staged_path"] = None
            record["staged_identity"] = None
            record["state"] = STATE_PREPARED
            record["method"] = None
            try:
                _write_record(save_folder, record)
            except OSError:
                pass
            outcome.left.append((relative, f"could not copy the Clip: {error}"))
            return
        os.close(stage_fd)
    except BaseException:
        try:
            os.close(stage_fd)
        except OSError:
            pass
        raise
    try:
        staged_file = _file_identity(stage_path)
    except OSError as error:
        outcome.left.append((relative, f"could not verify the staging file: {error}"))
        return
    staged_quick = _quick_identity(stage_path)
    if not _same_file_object(staged_quick, initial_identity):
        outcome.left.append((relative, STAGING_REPLACED))
        return
    expected = record.get("source_identity") or {}
    if (
        staged_file.get("size") != expected.get("size")
        or staged_file.get("sha256") != expected.get("sha256")
    ):
        if _staging_file_matches(stage_path, initial_identity, partial=True):
            _remove_staging_quietly(stage_path)
        record["staged_path"] = None
        record["staged_identity"] = None
        record["state"] = STATE_PREPARED
        record["method"] = None
        try:
            _write_record(save_folder, record)
        except OSError:
            pass
        outcome.left.append(
            (relative, "the staged copy did not match the source bytes")
        )
        return
    record["staged_identity"] = staged_file
    record["state"] = STATE_STAGED
    record["method"] = "copy"
    try:
        _write_record(save_folder, record)
    except OSError as error:
        if _staging_file_matches(stage_path, staged_file, partial=False):
            _remove_staging_quietly(stage_path)
        record["staged_path"] = None
        record["staged_identity"] = None
        record["state"] = STATE_PREPARED
        record["method"] = None
        outcome.left.append((relative, f"could not record staging: {error}"))
        return
    _publish_staged_copy(
        record,
        source_path,
        relative,
        outcome,
        save_folder,
        path_length_limit,
    )


def _perform_move(
    record: Dict[str, object],
    source_path: str,
    target_path: str,
    relative: str,
    outcome: MoveOutcome,
    save_folder: str,
    path_length_limit: int,
) -> None:
    destination_ok, destination_reason = _prepare_destination(
        save_folder, target_path
    )
    if not destination_ok:
        outcome.left.append((relative, destination_reason))
        return
    try:
        source_quick = _quick_identity(source_path)
    except OSError as error:
        outcome.left.append((relative, f"could not check the source: {error}"))
        return
    if not _matches_identity(
        source_quick, record.get("source_identity"), check_hash=False
    ):
        outcome.left.append((relative, SOURCE_REPLACED))
        return

    try:
        os.rename(source_path, target_path)
        rename_error = None
    except OSError as error:
        rename_error = error

    if rename_error is None:
        try:
            target_identity = _file_identity(target_path)
        except OSError as error:
            outcome.left.append(
                (relative, f"could not verify the moved file: {error}")
            )
            return
        if not _matches_identity(
            target_identity, record.get("source_identity"), check_hash=True
        ):
            outcome.left.append(
                (relative, "the moved file did not match the recorded source")
            )
            return
        record["method"] = "rename"
        record["state"] = STATE_COMMITTED
        try:
            _write_record(save_folder, record)
        except OSError as error:
            outcome.notes.append(
                f"the completion record could not be written: {error}"
            )
        outcome.moved.append(
            (relative, os.path.relpath(target_path, os.path.abspath(save_folder)))
        )
        return

    source_exists = os.path.lexists(source_path)
    target_exists = os.path.lexists(target_path)
    if not source_exists and target_exists:
        try:
            candidate = _file_identity(target_path)
        except OSError:
            candidate = None
        if candidate and _matches_identity(
            candidate, record.get("source_identity"), check_hash=True
        ):
            record["method"] = "rename"
            record["state"] = STATE_COMMITTED
            try:
                _write_record(save_folder, record)
            except OSError as error:
                outcome.notes.append(
                    f"the completion record could not be written: {error}"
                )
            outcome.moved.append(
                (
                    relative,
                    os.path.relpath(target_path, os.path.abspath(save_folder)),
                )
            )
            return
        outcome.left.append(
            (relative, "the target appeared and does not match the source")
        )
        return
    if target_exists:
        outcome.left.append((relative, NAME_CLASH))
        return
    if not source_exists:
        outcome.left.append((relative, f"could not be moved: {rename_error}"))
        return
    _perform_copy(
        record,
        source_path,
        target_path,
        relative,
        outcome,
        save_folder,
        path_length_limit,
    )


def _resume_owned_record(
    record: Dict[str, object],
    clip: SourceClip,
    save_folder: str,
    outcome: MoveOutcome,
    path_length_limit: int,
) -> None:
    relative = clip.relative
    source_path = str(record["source"])
    target_path = str(record["target"])
    try:
        source_identity = _file_identity(source_path)
    except FileNotFoundError:
        outcome.left.append((relative, "the recorded source is missing"))
        return
    except OSError as error:
        outcome.left.append((relative, f"could not read the source: {error}"))
        return
    if not _matches_identity(
        source_identity, record.get("source_identity"), check_hash=True
    ):
        outcome.left.append((relative, SOURCE_REPLACED))
        return

    status, info = _inspect_existing_target(save_folder, target_path)
    if status == "blocked":
        outcome.left.append((relative, str(info)))
        return
    if status == "exact":
        if _target_proves_record(record, info, source_present=True):
            record["state"] = STATE_PUBLISHED
            record["method"] = "copy"
            try:
                _write_record(save_folder, record)
            except OSError as error:
                outcome.left.append(
                    (relative, f"could not record publication: {error}")
                )
                return
            _finish_after_publication(
                record,
                source_path,
                relative,
                outcome,
                save_folder,
                already=True,
            )
            return
        outcome.left.append((relative, DESTINATION_REPLACED))
        return

    staged_path = record.get("staged_path")
    if staged_path:
        recorded = record.get("staged_identity")
        if os.path.lexists(str(staged_path)):
            partial = (
                record.get("state") == STATE_STAGING
                or not isinstance(recorded, dict)
                or not recorded.get("sha256")
            )
            if _staging_file_matches(str(staged_path), recorded, partial=partial):
                _remove_staging_quietly(str(staged_path))
                record["staged_path"] = None
                record["staged_identity"] = None
                record["state"] = STATE_PREPARED
                record["method"] = None
                try:
                    _write_record(save_folder, record)
                except OSError as error:
                    outcome.left.append(
                        (relative, f"could not record staging cleanup: {error}")
                    )
                    return
            else:
                outcome.left.append((relative, STAGING_REPLACED))
                return
        else:
            record["staged_path"] = None
            record["staged_identity"] = None
            record["state"] = STATE_PREPARED
            record["method"] = None
            try:
                _write_record(save_folder, record)
            except OSError as error:
                outcome.left.append(
                    (relative, f"could not record staging cleanup: {error}")
                )
                return
    _perform_move(
        record,
        source_path,
        target_path,
        relative,
        outcome,
        save_folder,
        path_length_limit,
    )


def _move_clip(
    clip: SourceClip,
    save_folder: str,
    day_folders_by_date: Dict[datetime.date, str],
    outcome: MoveOutcome,
    path_length_limit: int,
    size_reader: Callable[[str], int],
    records_by_id: Dict[str, Dict[str, object]],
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

    source_path = os.path.abspath(clip.path)
    target_path = os.path.abspath(target)
    operation_id = _operation_id(source_path, target_path)
    existing = records_by_id.get(operation_id)
    if existing is not None:
        if existing.get("state") == STATE_COMMITTED:
            outcome.left.append((clip.relative, COMMITTED_CONFLICT))
            return
        _resume_owned_record(
            existing, clip, save_folder, outcome, path_length_limit
        )
        return

    destination_ok, destination_reason = _inspect_destination(
        save_folder, target_path
    )
    if not destination_ok:
        outcome.left.append((clip.relative, destination_reason))
        return

    try:
        source_identity = _file_identity(source_path)
    except FileNotFoundError:
        outcome.left.append((clip.relative, UNREADABLE_SIZE))
        return
    except OSError as error:
        outcome.left.append((clip.relative, f"could not read the source: {error}"))
        return
    if source_identity.get("size") != clip.size:
        outcome.left.append((clip.relative, STILL_GROWING))
        return

    record: Dict[str, object] = {
        "version": 1,
        "operation_id": operation_id,
        "source": source_path,
        "target": target_path,
        "source_identity": source_identity,
        "staged_path": None,
        "staged_identity": None,
        "state": STATE_PREPARED,
        "method": None,
        "created": datetime.datetime.now().isoformat(timespec="seconds"),
    }
    try:
        _write_record(save_folder, record)
    except OSError as error:
        outcome.left.append(
            (clip.relative, f"could not record the move: {error}")
        )
        return
    records_by_id[operation_id] = record
    _perform_move(
        record,
        source_path,
        target_path,
        clip.relative,
        outcome,
        save_folder,
        path_length_limit,
    )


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
