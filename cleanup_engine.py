"""The engine that cleans one Day Folder, shared by every cleanup entry program.

A Day Folder is self-describing: its name carries the Recording Day, and every
Clip's name carries the moment it started. So this module needs no Schedule and
no automator. It reads one folder and leaves that folder tidy. Two things come
from the settings and nowhere else: the recording tool's location, and the two
free-space levels that say how much room the drive must keep for recording.

The job has to be safe to repeat, because a crash, a reboot, or a human running
it twice must never damage a record. Three things make it safe:

* the day note (``cleanup-day.txt``) at the top of the Day Folder. One line per
  handled file, and a ``COMPLETE`` line written last. A folder whose note has
  no ``COMPLETE`` line is unfinished and is resumed; a file already named in
  the note is skipped. This is what keeps the sound from being treated twice,
  which would degrade it a little on every run.
* the size reads. A file that changes size between two reads is still being
  written by a recorder, so it is never touched; a person still recording is
  waited for, bounded, because recording always wins.
* the temporary name. Anything written here carries ``.daycleanup-tmp-``, is
  verified before it is trusted, and only then takes its real name. Originals
  go to the Windows recycle bin and are never hard-deleted; the only hard
  deletions are this module's own scratch and its own half-written output.

What it deliberately does not do: it never scans for processes (a name in a
command line proves nothing and breaks when a copy is renamed), it never
invents a name for a file that fits neither Clip shape, and it never touches a
screen Clip or a nameless Clip at the Day Folder's top level.

A person's several Clips become exactly one file for the day. Each Clip is
re-encoded to the one target format and joined with the filter-level concat, so
a day whose stream changed mid-day still ends uniform. Every Clip's sound is
padded up to its pictures and cut there, so each Clip ends where its pictures end
and a Clip's overrun can never stretch the day. Clips are batched into groups
first (at most 4 GiB of input and at most 20 Clips per group), and the groups,
which now match by construction, are joined with the demuxer list-merge, each
starting where the previous one ended. That keeps a very long day from becoming
one huge fragile filter graph. The day's file is written under the temporary name
and decoded: its picture count must be exactly the sum of the Clips' own counts
through the same 30-frames-a-second conversion the day was written with, and its
length must be its pictures' length plus at most one sound frame per group
joined. Only then do the Originals go to the recycle bin and the file take its
real name.

A run is also a disk consumer, never a space-maker. Cleaning a person's day
writes a new file beside the Clips and sends the Originals to the recycle bin,
which keeps occupying the drive until a human empties it. So the engine checks
the room it needs before it touches anything: twice the day's real Clip sizes,
measured from the files themselves, with the day checked as a whole first and
each person re-checked as their turn comes. The cleanup never spends the band
between the recording guard's warning level and its stop level, because that
band is recording's life support: recording always wins. When there is not
enough room the whole day is left alone; when the disk fills mid-run the run
stops at once, removes only its own half-written output, and keeps everything
else. Both levels are settings, injected like every other boundary.

One person's failure never halts the day. A person whose step fails is reported,
left exactly as found, and given no done mark; the run moves on to the next
person and the day stays unfinished. Only the disk running out still stops the
whole run, because that is the one thing writing more would make worse. A later
run retries the failed people and skips the ones already finished.

The boundaries are injected: running the recording tool, probing it, reading
free space, recycling, the clock, and sleeping. Tests pass fakes, so no test
starts a process or touches a recycle bin by accident.

A run reports in three places, and this module owns the wording of two of them.
The day note keeps the day's history forever: the per-file lines, then a summary
block, then the ``COMPLETE`` line. The block starts with one machine-readable
``key=value`` line and continues with the sentences a human reads — the day, the
people, the four counts, the reason behind every skip, every file still on disk
and why, whether the day completed, the empty-the-recycle-bin reminder when space
was tight, one count line for the screen Clips and then silence about them, and
the accepted limit of every recording: a Clip always ends where the recorder
died, and nothing after that moment exists. When people were left unfinished, the
block names each of them with the reason its step gave. A failed step is always
said the same way: one plain sentence a person can act on, then the recording
tool's own status and words as a labelled detail, because the status alone tells
a human nothing. The hand run prints those same sentences, so the console and the
folder teach one wording. The log beside the program is the third surface, and it
holds the step-by-step trail for diagnosis; the note is the record of truth
because it survives the log rotating away.

A run that changed nothing writes no block, so a refusal leaves the folder
exactly as it was. A run that changed something and then stopped writes its
block, with the pass-or-fail line saying the day is unfinished; that block,
sitting in a folder with no ``COMPLETE`` line, is the one in-folder hint a human
will trip over. No per-day log file is ever written inside a Day Folder: it would
add a non-Clip name to the folder the merge reads.
"""

import datetime
import logging
import os
import shutil
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import clip_names
import clip_normalizer
import day_folders
import streams_config

logger = logging.getLogger(__name__)

# The note that makes a re-run cheap. It sits at the Day Folder's top level, so
# every Person Folder stays clean enough to be the signal "this person's day is
# finished".
DAY_NOTE_NAME = "cleanup-day.txt"

# Every file this module writes under a temporary name starts with this, so a
# resumed run can tell its own leftovers from a record.
TEMP_PREFIX = ".daycleanup-tmp-"
# The scratch file the write check creates and removes. It carries the temp
# prefix so a crash during the check cannot leave an unrecognisable file.
WRITE_PROBE_NAME = TEMP_PREFIX + "write-check.txt"

# The bounded wait for a person who is still recording. Two hours is the
# automator's own default Clip length, so one full Clip roll always settles
# inside it, and a person who streams longer than that keeps their recording and
# loses only the cleanup run (a human runs it again).
MAX_WAIT_SECONDS = 7200.0

# How often a growing Clip's size is read again while waiting.
WAIT_POLL_SECONDS = 15.0

# The gap between the two size reads of the guard that runs before any work
# starts. A few seconds is enough for a recorder's buffered write to show up.
GROWTH_CHECK_SECONDS = 3.0

# A leftover temporary file older than this is swept. The age test is what keeps
# a second cleanup run from deleting a file the first one is still writing.
STALE_TEMP_SECONDS = 3600.0

# The tolerance for a Fixed Copy's own picture time against its Original's. The
# same picture through a remux keeps the same timeline, so this only has to
# absorb the container's own rounding; the picture COUNT is the check that would
# catch a lost picture, and it is compared exactly for a copied picture.
DURATION_TOLERANCE_SECONDS = 1.0

# How a long day is split before its pieces are joined. One filter graph over a
# whole day is a single fragile process, so Clips are normalized in groups no
# bigger than this: 4 GiB of input, or 20 Clips, whichever comes first. The
# numbers are the ones the shared brief fixed; a four-hour day at the target
# bitrate stays a handful of groups, and each group is a short encode that a
# resumed run can redo cheaply. A single Clip larger than the byte cap is its own
# group, because one Clip can never be split.
MERGE_GROUP_MAX_BYTES = 4 * 1024 ** 3
MERGE_GROUP_MAX_CLIPS = 20
# Below this much usable room the fixed cap is used instead of a disk-sized one:
# a tiny amount of free space would otherwise cut every day into single Clips.
MERGE_GROUP_MIN_BYTES = 512 * 1024 ** 2

# The picture tolerance for a picture that had to be re-timed. Forcing a variable
# rate source onto a 30-a-second grid rounds its count by up to a couple of
# pictures; anything wider than this starts admitting lost pictures as rounding.
RETIMED_PICTURE_TOLERANCE = 3

# The physical bounds this module's checks rest on, and no longer than they are.
#
# One picture frame at the day file's own 30 a second is 33.333 ms, and one sound
# (AAC) frame at 48 kHz is 1024 samples, which is 21.333 ms. Every Clip's sound is
# cut at its pictures, so a joined day can only end after its pictures by the
# encoder's own tail: at most one sound frame per group joined.
SOUND_FRAME_SECONDS = 1024 / 48000

# Where measurement slop ends and a join fault begins: two sound frames and a
# little. Between the physical bound and this the file is accepted and the log
# notes it; above it, the sound was not cut at the pictures.
SOUND_END_FLAG_SECONDS = 0.050

# Exit codes, the only three this program ever uses.
EXIT_COMPLETE = 0
EXIT_STOPPED = 1
EXIT_BAD_INPUT = 2

# How the note names a Clip whose sound was missing and was filled with silence.
# One plain sentence, in the same voice as the other per-file details, and built
# from the Clip's own decode: nothing about the finished file is inferred.
SILENCE_FILL_NOTE = "no sound was recorded, so its sound was replaced by silence"

# How a Clip whose sound bytes are corrupt is named. Padding such a stream was
# measured to kill the whole merge, so it is reported like a broken picture and
# left untouched. Both the one-Clip path and the several-Clip path say the same
# thing, so the sentence is written once.
CORRUPT_SOUND_REASON = "its sound could not be decoded, so it was left untouched"

# The note's record kinds, exactly as the shared design names them.
NOTE_FIXED = "FIXED"
NOTE_MERGED = "MERGED"
NOTE_RECYCLED = "RECYCLED"
NOTE_SKIPPED = "SKIPPED"
NOTE_UNREADABLE = "UNREADABLE"
NOTE_SILENCE = "SILENCE"
NOTE_SUMMARY = "SUMMARY"
NOTE_COMPLETE = "COMPLETE"

NOTE_KINDS = (
    NOTE_FIXED,
    NOTE_MERGED,
    NOTE_RECYCLED,
    NOTE_SKIPPED,
    NOTE_UNREADABLE,
    NOTE_SILENCE,
    NOTE_SUMMARY,
    NOTE_COMPLETE,
)

# The record kinds that mean "this file is finished, do not touch it again".
#
# Only the files a run actually produced or safely disposed of count. A SKIPPED
# or UNREADABLE line is a report, not a done mark: the file it names is still
# exactly as it was, so a later run must be free to try again (a hand run is the
# only recovery there is). Those lines are written once, so retrying does not
# grow the note.
_DONE_KINDS = (NOTE_FIXED, NOTE_MERGED, NOTE_RECYCLED)

# The width of the record kind column, so the note reads as a table.
_KIND_WIDTH = 10


# ---------------------------------------------------------------------------
# Clip names
# ---------------------------------------------------------------------------
# The reading of a Clip's name lives in one place only, ``clip_names``, because
# the one-off move reads the same names and the two must never disagree. This
# module imports the record and the reader rather than spelling a second
# pattern, and only adds what a cleanup needs on top: the day-file name it
# writes, and the day a Day Folder's own name carries.

ClipName = clip_names.ClipName
parse_clip_name = clip_names.read_clip_name


def day_file_name(person_name: str, clip: ClipName) -> str:
    """Return the day-file name a person's handled Clip takes.

    The shape is the same as a Clip's, which is the point: a Person Folder looks
    the same on a one-Clip day and on a many-Clip day, the files sort in viewing
    order, and the cleanup recognises a file it already handled. The clock time
    is the run's first Clip's start.
    """
    return (
        f"{person_name}_"
        f"{clip.date.strftime(day_folders.DAY_FOLDER_DATE_FORMAT)}_"
        f"{clip.time.strftime('%H%M%S')}.mp4"
    )


def is_clip_file_name(file_name: str) -> bool:
    """Return True when *file_name* fits one of the two Clip shapes."""
    return clip_names.is_clip_name(file_name)


def clip_moment(clip: ClipName) -> datetime.datetime:
    """Return the wall-clock moment *clip* started, from its name.

    The shared record keeps the day and the clock apart, because the one-off
    move only files a Clip by its day; the cleanup also needs the moment itself,
    both to stamp an output and to order a person's Clips.
    """
    return datetime.datetime.combine(clip.date, clip.time)


def recording_day_from_folder_name(folder_name: str) -> Optional[datetime.date]:
    """Return the Recording Day a Day Folder's name carries, or ``None``.

    The name is the prefix, one dash, and eight digits, or the eight digits
    alone when there is no prefix. The date must be a real calendar date: a
    folder called ``Clips-20241301`` is not a Day Folder, and guessing a nearby
    day would be worse than refusing. The date format comes from ``day_folders``
    so this reader and the writer can never disagree about the shape.
    """
    text = folder_name.strip()
    date_text_length = len(datetime.date(2000, 1, 1).strftime(
        day_folders.DAY_FOLDER_DATE_FORMAT
    ))
    if len(text) < date_text_length or not text[-date_text_length:].isdigit():
        return None
    if len(text) > date_text_length and text[-date_text_length - 1] != "-":
        return None
    try:
        return datetime.datetime.strptime(
            text[-date_text_length:], day_folders.DAY_FOLDER_DATE_FORMAT
        ).date()
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# The recycle bin
# ---------------------------------------------------------------------------

def recycle_to_bin(path: str) -> None:
    """Send *path* to the Windows recycle bin.

    The helper is imported here, not at module import, so this module loads on a
    machine without the package; the preflight reports the package as missing
    with one clear message instead of an ImportError at startup. A recycled file
    still occupies the drive until a human empties the bin, which the report
    says out loud.
    """
    from send2trash import send2trash

    send2trash(path)


def recycling_problem() -> Optional[str]:
    """Return one plain sentence when the recycle helper cannot load, else None.

    The helper is *loaded*, not used: recycling a real file to prove it works
    would put a record in the bin as a side effect of a check.
    """
    try:
        from send2trash import send2trash  # noqa: F401
    except Exception as error:  # a broken install raises more than ImportError
        return (
            "the recycle helper 'send2trash' cannot be loaded "
            f"({error}). Install it with 'pip install send2trash'. The cleanup "
            "sends Originals to the recycle bin and never deletes them."
        )
    return None


# ---------------------------------------------------------------------------
# Disk
# ---------------------------------------------------------------------------

def nearest_existing_folder(folder: str) -> str:
    """Return *folder*, or its nearest ancestor that exists right now."""
    current = os.path.abspath(folder)
    while not os.path.exists(current):
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return current


def free_bytes(folder: str) -> int:
    """Return the free bytes on the drive that holds *folder*.

    The Day Folder always exists here, but the nearest-existing-parent rule is
    copied from the List Recorder so both programs answer the same question the
    same way.
    """
    return shutil.disk_usage(nearest_existing_folder(folder)).free


# How much room a cleanup needs on top of the Clips it is about to rewrite. Twice
# the day's real Clip bytes is the figure the spec fixed: at peak the Originals,
# the normalized groups and the final file all exist at once, and the recycle bin
# still holds the day's bytes after the run. No extra margin sits on top, so the
# two levels below are what keep a nearly full drive from starving recording.
DISK_HEADROOM_FACTOR = 2

# The recording guard's levels, in bytes, used when the caller supplies none.
# They are the same 10 GB warning and 2 GB stop the List Recorder uses; the
# cleanup never spends the band above the stop level up to the warning level,
# because that band is recording's life support and recording always wins.
DISK_WARN_BYTES = int(streams_config.DEFAULT_DISK_WARN_GB * 1024 ** 3)
DISK_STOP_BYTES = int(streams_config.DEFAULT_DISK_STOP_GB * 1024 ** 3)

# The one sentence the report adds whenever space was tight. It names the only
# action that really frees the drive: a recycled Original still occupies its
# bytes until the bin is emptied, so the cleanup itself can never make room.
EMPTY_RECYCLE_BIN_REMINDER = (
    "Empty the Windows recycle bin to free space: recycled Originals still take "
    "their room on the drive until the bin is emptied, and the cleanup never "
    "empties it."
)

# The accepted limit of every recording, stated in the report so a short Clip is
# read as "the recorder stopped" rather than as a bug in the cleanup. Nothing
# after the moment the recorder died was ever captured, so there is nothing to
# recover and no repair tool that could invent it.
ACCEPTED_LIMIT = (
    "A Clip always ends where the recorder died; nothing after that moment "
    "exists. A short Clip means the recorder stopped, not that the cleanup lost "
    "something."
)

# The one sentence that tells a human what a failed day needs. It is shared by
# the note's summary block and the hand run's last line, so both surfaces say the
# same thing and a person learns one wording.
NOT_COMPLETE_ACTION = "Run the cleanup by hand once the cause is fixed"

# A failed step is always said in two parts: one plain sentence a person can act
# on, then the tool's own words as a labelled detail. The label is spelled out so
# a human reading the note knows the number after it is a diagnostic and not
# something to act on.
DETAIL_LABEL = "detail"

# How much of the tool's own output the note keeps. The note is a one-line-per-
# record table read by a human, so a wall of tool noise is cut short; the whole
# output still goes to the log, which is the surface built for diagnosis. The
# head of the output is kept because that is where the tool states its reason.
DETAIL_LIMIT = 300

# The tool's own words when every Clip in a merge handed the sound encoder zero
# frames. Ticket 01 proved this exact text covers both shapes of a broken sound:
# a track recorded empty, and a Clip cut off before its sound arrived.
EMPTY_SOUND_SIGNS = (
    "could not open encoder before eof",
    "received no packets",
)

# The words a drive that runs out of room produces. Injected on purpose: the same
# failure on any machine reads the same in the report.
DISK_FULL_SIGNS = ("no space left on device",)

# The exit status Windows shows for -22 ("Invalid argument") as an unsigned
# number. It means the tool refused a value in the command, not that the machine
# is broken.
INVALID_ARGUMENT_STATUS = 4294967274


@dataclass(frozen=True)
class Failure:
    """One failed step: what happened in plain words, and how to look it up.

    ``plain`` is the one sentence a human reads first. ``detail`` is the tool's
    own status and words, kept apart so no surface can print it as the headline
    again. Splitting the two here is what lets every report show the same
    sentence without each one re-deciding where the raw number goes.

    ``names_expected`` is True when ``detail`` already states what the Clips'
    pictures add up to. A picture check does; a tool refusal does not. The merge
    report uses it to avoid saying the same numbers a second time in one sentence.
    """

    plain: str
    detail: str = ""
    names_expected: bool = False


def _one_line(text: str) -> str:
    """Return *text* on one line, cut to the length the note can hold.

    A note record is one line, so the tool's own multi-line noise is flattened
    and shortened. Flattening also keeps the note parseable, because its parser
    reads the two spaces after the path as the start of the detail. The log still
    holds the whole output, which is why shortening here loses no diagnosis.
    """
    collapsed = " ".join(text.split())
    if len(collapsed) <= DETAIL_LIMIT:
        return collapsed
    return collapsed[:DETAIL_LIMIT].rstrip() + " ..."


def say_plainly(plain: str, detail: str) -> str:
    """Return one sentence that leads with *plain* and ends with *detail*.

    The detail sits inside a labelled bracket at the end, so a human reads the
    cause first and the diagnostic second, and never the other way round.
    """
    if not detail:
        return plain
    return f"{plain} ({DETAIL_LABEL}: {detail})"


def say_plainly_flat(plain: str, detail: str) -> str:
    """Return *plain* and *detail* joined, with no bracket of its own.

    The note's own table already brackets a record's detail when the summary
    quotes it, so a second pair of brackets there would only nest. The label
    still marks where the diagnosis starts.
    """
    if not detail:
        return plain
    return f"{plain} - {DETAIL_LABEL}: {detail}"


def describe_tool_failure(
    return_code: int, output: str, doing: str = ""
) -> Failure:
    """Return a failed command said plainly, with its raw words kept as detail.

    ``plain`` is only the *cause*: what went wrong, never a status. The caller
    puts the action in front of it ("merging the day failed: ...") because only
    the caller knows which file or group was being written. *doing* narrows that
    further (a group of a long day); it rides in the detail, where a fixer needs
    it and a reader is not stopped by it.

    The empty-sound failure is named outright. It is the one the recorded A_Life
    failure showed, and it is worded for both shapes the evidence found: a sound
    track that was recorded empty, and a Clip cut off before its sound arrived.
    Every other failure still gets a plain cause, so an unrecognised problem is
    never lost and never becomes the headline.
    """
    lowered = output.casefold()
    if any(sign in lowered for sign in DISK_FULL_SIGNS):
        # The drive is checked first: it is the one cause that also stops the
        # whole run, so a reader must never be sent chasing the sound instead.
        plain = "the drive ran out of room while writing"
    elif any(sign in lowered for sign in EMPTY_SOUND_SIGNS):
        plain = (
            "the sound track held no sound frames at all, either because it was "
            "recorded empty or because the Clip was cut off before its sound "
            "arrived"
        )
    elif return_code in (INVALID_ARGUMENT_STATUS, -22):
        plain = "the recording tool refused the command as invalid"
    elif return_code == 0:
        plain = "the recording tool wrote no file"
    else:
        plain = "the recording tool stopped with an error"

    parts: List[str] = []
    if doing:
        parts.append(f"while {doing}")
    parts.append(f"status {return_code}")
    words = _one_line(output)
    if words:
        parts.append(f'the tool said "{words}"')
    return Failure(plain=plain, detail="; ".join(parts))


@dataclass(frozen=True)
class DiskRule:
    """The two recording levels and the headroom rule, in bytes.

    Both levels come from the settings, so the cleanup and the List Recorder
    answer the same question with the same numbers. The warning level is the
    cleanup's own floor (recording wins); the stop level is a hard floor no work
    may cross; and the headroom is the multiple of the day's real Clip bytes the
    run must be able to afford at peak.
    """

    warn_bytes: int
    stop_bytes: int
    headroom: int = DISK_HEADROOM_FACTOR

    def room_needed(self, clip_bytes: int) -> int:
        """Return the peak room a set of Clips needs: its bytes times headroom."""
        return clip_bytes * self.headroom

    def floor_bytes(self) -> int:
        """Return the level free space must stay at or above: the higher level.

        The cleanup stops at the warning level, not the stop level, because the
        band between them belongs to recording. A broken pairing where the stop
        level sits above the warning level cannot happen in the settings, but the
        higher of the two is still the safe answer if it ever did.
        """
        return max(self.warn_bytes, self.stop_bytes)


def disk_rule_from_settings(
    environment: Optional[Mapping[str, str]] = None
) -> DiskRule:
    """Build the rule from the same settings the List Recorder reads.

    ``STREAMS_DISK_WARN_GB`` and ``STREAMS_DISK_STOP_GB`` are the two levels
    the recording guard already obeys, so the cleanup asks about free space in
    the same units and with the same defaults. ``None`` means the process
    environment; tests pass a plain mapping instead. A broken pairing falls back
    to the defaults with one warning, exactly as the settings loader does.
    """
    settings = streams_config.load_streams_settings(environment)
    return DiskRule(
        warn_bytes=int(settings.disk_warn_gb * 1024 ** 3),
        stop_bytes=int(settings.disk_stop_gb * 1024 ** 3),
    )


@dataclass(frozen=True)
class DiskGate:
    """The answer to "may this work start?" — and the numbers behind it.

    ``clip_bytes`` is the real size of the Clips the work will rewrite,
    ``needed`` is the peak room they require, ``free`` is what the drive had when
    the question was asked, and ``floor`` is the level free space would have to
    stay at or above. Every figure is reported whether the answer is yes or no,
    because a tight drive is exactly when a human needs the numbers.
    """

    free: int
    needed: int
    floor: int
    clip_bytes: int = 0

    @property
    def enough(self) -> bool:
        """True when the work fits without dipping below the floor."""
        return self.free >= self.needed + self.floor

    def voice(self, subject: str) -> str:
        """Return the one sentence naming the room needed and the room found.

        The wording carries every number a human needs to act — the peak room,
        the real Clip bytes behind it, the floor kept clear for recording, and
        the free space actually found — and it says plainly that nothing was
        touched. The empty-the-recycle-bin reminder is the summary's line, so it
        is not repeated here.
        """
        return (
            f"{subject} needs {_gigabytes(self.needed)} GB free at peak (twice "
            f"its {_gigabytes(self.clip_bytes)} GB of Clips, keeping "
            f"{_gigabytes(self.floor)} GB clear for recording), but only "
            f"{_gigabytes(self.free)} GB is free. Nothing was touched."
        )


def _gigabytes(number: int) -> str:
    """Return *number* bytes as a short GB figure for a human sentence."""
    return f"{number / 1024 ** 3:.1f}"


# ---------------------------------------------------------------------------
# Reading what the recording tool actually produced
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SoundReading:
    """What a sound-only decode proved: did it end clean, and how much came out.

    Three plain facts, all measured, and each needed because it answers a
    question the others cannot:

    * ``decodes`` — the decode reached its end without the tool reporting an
      error. A sound whose bytes are garbage decodes to a plausible length and
      THEN fails, so a length alone would call it healthy.
    * ``seconds`` — how much sound came out. A track recorded empty, and a Clip
      cut off before its sound arrived, both decode perfectly cleanly to nothing.
    * ``absent_stream`` — the tool refused the command because there is no sound
      stream to read. That refusal is the only one that means "nothing was ever
      recorded here"; every other failed decode means damaged bytes. The recall
      is what the sound command's optional map is for: a Clip with no sound track
      is answered instead of refused, so it stays mergeable.

    The three shapes a Clip's sound can be in follow from those facts:

    * **usable** — clean and some sound came out. It is kept, padded up to the
      picture's length when it stopped early and cut at it when it ran past.
    * **needs silence** — nothing was ever there: a clean decode of zero seconds,
      or the no-such-stream refusal. There is no sound to lose, so a synthetic
      silent source of the right length is honest.
    * **broken** — every other failed decode, however much it produced. Garbage
      that runs a plausible length and then fails, and garbage that dies before
      any time at all, are the same corrupt bytes. This is NOT a silence-fill
      case: padding it was measured to kill the whole merge, so the Clip is
      reported like a broken picture instead.
    """

    decodes: bool
    seconds: float
    absent_stream: bool = False

    @property
    def usable(self) -> bool:
        """True when real sound came out and the decode ended cleanly."""
        return self.decodes and self.seconds > 0.0

    @property
    def broken(self) -> bool:
        """True when a decode failed over bytes that exist: corrupt sound.

        The missing stream is the one clean failure, because there was never any
        sound to read. Everything else failed over bytes that are really there,
        whatever length they reached before the tool gave up.
        """
        return not self.decodes and not self.absent_stream

    @property
    def needs_silence(self) -> bool:
        """True when nothing was ever recorded, so silence is the honest fill."""
        return not self.usable and not self.broken


@dataclass(frozen=True)
class DecodedFacts:
    """What one Clip's own decodes proved: pictures, their timeline, and sound.

    ``frame_count`` and ``seconds`` come from decoding the picture to the null
    sink, never from the declared container duration. The declared duration is
    exactly what a broken join gets right while still playing wrongly.
    ``frame_count`` is the picture the file holds itself, and ``seconds`` is the
    end of that picture's timeline (its own length for a single file).

    ``converted_frames`` is the same picture counted through the 30-frames-a-
    second conversion the day file is written with: the number of pictures the
    file contributes once it is re-encoded into a day. It is a second measurement,
    taken by decoding through the very same ``fps`` filter, and it is
    deliberately not derived from ``seconds``: a 25 fps Clip of 10.2 seconds
    holds 255 pictures and becomes 306, and multiplying the length by a frame
    rate is the projection this project retired. ``None`` means the conversion
    could not be read, and then the file's own count stands in.

    ``has_usable_sound`` and ``sound_decode_failed`` come from a second, separate
    decode of the first sound stream. They are two plain yes/no answers, kept
    apart because the three shapes they describe are reported differently: a
    usable sound is kept, a silent one is filled with silence, and a corrupt one
    is a broken Clip. Both default to "healthy", so a caller that only ever asked
    about the picture (and every existing test) keeps an answer that is true.

    ``shape`` is the picture's real size, read from one written frame. It is
    ``None`` when the frame could not be read, which means "nobody measured this
    Clip": the builders then keep the wide box, exactly as they always did.
    """

    frame_count: int
    seconds: float
    converted_frames: Optional[int] = None
    has_usable_sound: bool = True
    sound_decode_failed: bool = False
    shape: Optional[clip_normalizer.PictureShape] = None

    @property
    def sound_needs_fill(self) -> bool:
        """True when this Clip's sound is absent or empty, so silence fills it."""
        return not self.has_usable_sound and not self.sound_decode_failed

    @property
    def picture_count(self) -> int:
        """Return the pictures this Clip contributes to a re-encoded day.

        This is the count through the day's own conversion, which is the only
        number that may be added to a day's claim: it is what the day file will
        really hold once the conversion has written it.
        """
        if self.converted_frames is None:
            return self.frame_count
        return self.converted_frames

    @property
    def picture_length(self) -> float:
        """Return the length of that picture in the day file: its count ÷ 30."""
        return self.picture_count / clip_normalizer.TARGET_FRAME_RATE

    def sound_facts(self) -> clip_normalizer.SoundFacts:
        """Return the sound facts for a picture that is re-encoded into the day.

        The target is this Clip's picture length in the day file — its count
        through the conversion divided by 30 — because that is the picture the
        normalizer writes and the sound has to end there.
        """
        return clip_normalizer.SoundFacts(
            picture_seconds=self.picture_length,
            has_usable_sound=self.has_usable_sound,
        )

    def copied_sound_facts(self) -> clip_normalizer.SoundFacts:
        """Return the sound facts for a picture that is copied, not re-timed.

        A copied picture keeps its own frame rate, so its length is the one the
        Clip's own decode reported, never its count over 30. That is the same
        number a viewer sees, and the sound is cut there.
        """
        return clip_normalizer.SoundFacts(
            picture_seconds=self.seconds,
            has_usable_sound=self.has_usable_sound,
        )


def build_decoded_facts_command(tool_path: str, path: str) -> List[str]:
    """Return the command that decodes *path*'s picture and reports what it found.

    ``-progress pipe:1`` is what makes the answer machine-readable: it prints
    ``frame=`` and ``out_time_us=`` lines regardless of the log level, so the
    parse does not depend on the tool's wording or on the machine's language.
    The picture stream is decoded to the null sink, so nothing is written.
    """
    return [
        tool_path,
        "-hide_banner",
        "-nostdin",
        "-v", "error",
        "-nostats",
        "-progress", "pipe:1",
        "-i", path,
        "-map", "0:v:0",
        "-f", "null",
        "-",
    ]


def build_converted_count_command(tool_path: str, path: str) -> List[str]:
    """Return the command that counts *path*'s pictures through the day's conversion.

    ``fps=30`` is the last filter every re-encoded picture goes through, so this
    decode asks that very conversion how many pictures it will produce. Counting
    the Clip's own decode instead answers a different question: a 25 fps Clip of
    10.2 seconds holds 255 pictures and becomes 306. Asking the conversion is not
    a convenience, it is the only way to predict what the day file will hold.
    """
    return [
        tool_path,
        "-hide_banner",
        "-nostdin",
        "-v", "error",
        "-nostats",
        "-progress", "pipe:1",
        "-i", path,
        "-map", "0:v:0",
        "-vf", f"fps={clip_normalizer.TARGET_FRAME_RATE}",
        "-f", "null",
        "-",
    ]


def build_sound_facts_command(tool_path: str, path: str) -> List[str]:
    """Return the command that decodes *path*'s first sound stream, alone.

    This is deliberately a second, separate decode rather than a second stream
    on the picture command. One process answering two questions is exactly what
    let a good picture hide a dead sound, so the two measurements must not share
    a report.

    ``-vn`` drops the picture so its length can never answer for the sound's.
    The trailing ``?`` on the map is not optional: a Clip with no sound stream at
    all must be answered ("nothing came out") rather than refused by the option
    parser, and that Clip is mergeable once silence is filled in for it.
    """
    return [
        tool_path,
        "-hide_banner",
        "-nostdin",
        "-v", "error",
        "-nostats",
        "-progress", "pipe:1",
        "-i", path,
        "-map", "0:a:0?",
        "-vn",
        "-f", "null",
        "-",
    ]


def parse_decoded_facts(output: str) -> Optional[DecodedFacts]:
    """Return the frame count and length buried in a progress report.

    The last frame count wins, because the progress lines repeat. A report with
    no frame count at all means the decode produced nothing usable, which the
    caller treats as a failure rather than as an empty success. The two sound
    facts are left at their healthy defaults: this parse reads one report, and
    the sound's report is a different process on purpose.
    """
    frames: Optional[int] = None
    microseconds: Optional[int] = None
    for line in output.splitlines():
        key, separator, value = line.partition("=")
        if not separator:
            continue
        key = key.strip()
        value = value.strip()
        if key == "frame" and value.isdigit():
            frames = int(value)
        elif key == "out_time_us" and value.isdigit():
            microseconds = int(value)

    if frames is None:
        return None
    seconds = (microseconds or 0) / 1_000_000
    return DecodedFacts(frame_count=frames, seconds=seconds)


def parse_sound_reading(output: str, return_code: int) -> SoundReading:
    """Return what a sound-only decode proved, from its report and its status.

    A report with no numeric time means nothing came out: a track recorded empty
    and a Clip cut off before its sound arrived both print ``out_time_us=N/A``.
    That is read as exactly zero seconds, which is half of the "fill this with
    silence" answer.

    The status is the other half, and it is what separates "nothing was ever
    there" from "corrupt". The one clean failure is the no-such-stream refusal:
    the tool rejects the optional map before decoding anything, so nothing could
    have been recorded. Every other failure has bytes behind it, whatever length
    they reached before the tool gave up, and that is corrupt sound.
    """
    microseconds: Optional[int] = None
    for line in output.splitlines():
        key, separator, value = line.partition("=")
        if not separator:
            continue
        if key.strip() == "out_time_us" and value.strip().isdigit():
            microseconds = int(value.strip())
    seconds = (microseconds or 0) / 1_000_000
    decodes = return_code == 0
    return SoundReading(
        decodes=decodes,
        seconds=seconds,
        absent_stream=(
            not decodes
            and seconds == 0.0
            and return_code in (INVALID_ARGUMENT_STATUS, -22)
        ),
    )


# ---------------------------------------------------------------------------
# The day note
# ---------------------------------------------------------------------------

class NoteError(Exception):
    """Raised when the day note cannot be trusted, so no work is done.

    A line this program does not understand is not skipped: guessing which file
    it referred to could fix a file twice, and fixing twice degrades the sound.
    Refusing and asking a human to look is the honest answer.
    """


@dataclass(frozen=True)
class NoteRecord:
    """One line of the day note, kept as its three parts.

    ``path`` is relative to the Day Folder and always uses a forward slash, so
    the note reads the same on any machine. The summary and complete records
    carry their payload in ``detail`` only.
    """

    kind: str
    path: str = ""
    detail: str = ""

    def line(self) -> str:
        """Return the record as the one line that goes into the note.

        The kind is padded to a column so the note reads as a table, but a kind
        as long as the column (``UNREADABLE``) still gets one space after it, so
        the path never runs into the kind.
        """
        if self.kind in (NOTE_SUMMARY, NOTE_COMPLETE):
            return f"{self.kind.ljust(_KIND_WIDTH)}{self.detail}"

        column = self.kind.ljust(_KIND_WIDTH)
        if not column.endswith(" "):
            column += " "
        text = f"{column}{self.path}"
        if self.detail:
            text += f"  {self.detail}"
        return text

    @classmethod
    def parse(cls, line: str) -> Optional["NoteRecord"]:
        """Return the record *line* describes, or ``None`` for a blank line.

        The kind is the first word, so the note survives a change to the column
        width. Raises :class:`NoteError` for a line that is neither blank nor a
        record this program wrote, so a hand-edited note is caught before any
        work.
        """
        stripped = line.strip()
        if not stripped:
            return None

        kind, _, rest = stripped.partition(" ")
        if kind not in NOTE_KINDS:
            raise NoteError(
                f"The day note has a line this program does not understand: "
                f"'{line.rstrip()}'. Fix or remove that line, then run the "
                f"cleanup again."
            )

        rest = rest.strip()
        if kind in (NOTE_SUMMARY, NOTE_COMPLETE):
            return cls(kind=kind, detail=rest)

        path, _, detail = rest.partition("  ")
        return cls(kind=kind, path=path.strip(), detail=detail.strip())


class DayNote:
    """The day note of one Day Folder, read once and appended to as work lands.

    Every append is flushed immediately, so a crash leaves a note that is true
    up to the last finished file. The note is never a Clip: it is excluded from
    every count and from every list handed to a merge.
    """

    def __init__(self, path: str, records: Sequence[NoteRecord] = ()) -> None:
        self._path = path
        self._records: List[NoteRecord] = list(records)

    @property
    def path(self) -> str:
        return self._path

    @classmethod
    def load(cls, day_folder: str) -> "DayNote":
        """Read the note in *day_folder*, or return an empty one."""
        path = os.path.join(day_folder, DAY_NOTE_NAME)
        if not os.path.isfile(path):
            return cls(path)

        records: List[NoteRecord] = []
        with open(path, "r", encoding="utf-8", newline="") as handle:
            for line in handle:
                record = NoteRecord.parse(line)
                if record is not None:
                    records.append(record)
        return cls(path, records)

    @property
    def complete(self) -> bool:
        """True when the day-complete line is present: the day is finished."""
        return any(record.kind == NOTE_COMPLETE for record in self._records)

    @property
    def record_count(self) -> int:
        """Return how many records the note holds, for "did this run change it?"."""
        return len(self._records)

    def count(self, kind: str) -> int:
        """Return how many records of *kind* the note holds, across all runs."""
        return sum(1 for record in self._records if record.kind == kind)

    def records(self, kind: str) -> Tuple[NoteRecord, ...]:
        """Return every record of *kind*, in the order the note holds them.

        The summary needs the reasons behind the counts, not just the counts, so
        the note is read back rather than a second tally being kept beside it.
        """
        return tuple(record for record in self._records if record.kind == kind)

    def has(self, record: NoteRecord) -> bool:
        """Return True when this exact record is already in the note."""
        return any(
            existing.kind == record.kind
            and existing.path == record.path
            and existing.detail == record.detail
            for existing in self._records
        )

    def handled_paths(self) -> set:
        """Return the lower-case relative paths of every file already handled.

        The set holds only file records. A person the run skipped as a whole
        (several Clips, no merge yet) does not appear here, so the merge ticket
        is free to handle that person later.
        """
        return {
            record.path.casefold()
            for record in self._records
            if record.kind in _DONE_KINDS and record.path
        }

    def append(self, record: NoteRecord) -> None:
        """Write *record* as one line and flush it at once."""
        self._append_lines([record.line()])
        self._records.append(record)

    def append_once(self, record: NoteRecord) -> bool:
        """Write *record* only when it is not already there.

        Used for records that describe a state rather than a finished file, so a
        resumed run cannot grow the note by repeating itself.
        """
        if self.has(record):
            return False
        self.append(record)
        return True

    def reopen(self) -> None:
        """Drop the summary and the complete lines, leaving the handled files.

        A Clip that closed after the day was marked done reopens the day. The
        done marks for files stay, because those files really are done; only the
        day's "finished" claim goes away.
        """
        kept = [
            record
            for record in self._records
            if record.kind not in (NOTE_SUMMARY, NOTE_COMPLETE)
        ]
        self._rewrite(kept)

    def set_summary(self, records: Sequence[NoteRecord]) -> None:
        """Replace the note's summary block with *records*.

        A run that stopped still reports, and a second hand run must not leave
        two summary blocks behind: the old block is dropped in the same atomic
        rewrite that writes the new one. Done marks, skip reports, and the
        complete line are all kept exactly as they are.
        """
        kept = [record for record in self._records if record.kind != NOTE_SUMMARY]
        self._rewrite(kept + list(records))

    def _rewrite(self, records: Sequence[NoteRecord]) -> None:
        """Write *records* as the whole note, atomically, and adopt them."""
        temporary = os.path.join(
            os.path.dirname(self._path), TEMP_PREFIX + os.path.basename(self._path)
        )
        with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
            for record in records:
                handle.write(record.line() + "\n")
        os.replace(temporary, self._path)
        self._records = list(records)

    def _append_lines(self, lines: Sequence[str]) -> None:
        with open(self._path, "a", encoding="utf-8", newline="\n") as handle:
            for line in lines:
                handle.write(line + "\n")
            handle.flush()
            os.fsync(handle.fileno())


# ---------------------------------------------------------------------------
# What one run found and decided
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Readiness:
    """The answer to "is this machine ready?" — and nothing else changed.

    ``lines`` are the report's own sentences, one per question. ``problem`` is
    the first thing that was missing, worded to stand alone as the run's reason,
    so a refused run ends with the real cause rather than with a line that says
    something else was fine.
    """

    ready: bool
    lines: Tuple[str, ...]
    problem: str = ""


@dataclass(frozen=True)
class ClipFile:
    """One Clip on disk: where it is and what its name says about it."""

    path: str
    name: ClipName


@dataclass(frozen=True)
class PreparedClip:
    """One Clip that was named and decoded, with the facts the merge needs.

    The decoded facts are kept because the merge check needs each Clip's own
    count through the day's conversion, and the sound facts need the picture's
    length. Decoding before anything is written means the check never has to
    trust a declared duration, and no file is read twice for one question.
    """

    path: str
    name: ClipName
    facts: DecodedFacts


@dataclass(frozen=True)
class DayLayout:
    """Everything one Day Folder holds, sorted into the groups that matter.

    ``people`` are the Person Folders, ``clips`` their Clips, ``screen_clips``
    the Clips at the top level (screen Clips and nameless Clips, never touched),
    and ``strays`` the files inside a Person Folder whose names fit neither Clip
    shape (left alone and reported).
    """

    day: datetime.date
    people: Tuple[str, ...]
    clips: Dict[str, Tuple[ClipFile, ...]]
    screen_clips: Tuple[str, ...]
    strays: Tuple[str, ...]


@dataclass(frozen=True)
class PersonResult:
    """What one person's step did, and whether the run may carry on.

    ``handled`` is False when the person's day was deliberately left for a
    later run, which is the only honest answer for a person this run does not
    finish: their files are untouched and the day stays incomplete. The counts
    in the summary are read back from the day note, not accumulated here, so
    the note stays the one record of truth.
    """

    person: str
    handled: bool = True
    reason: str = ""

    @classmethod
    def failed(cls, person: str, reason: str) -> "PersonResult":
        return cls(person=person, handled=False, reason=reason)


@dataclass(frozen=True)
class DaySummary:
    """The numbers one day's cleanup reports, in the note's own wording.

    The counts are read from the note, so they describe the whole day across
    however many runs it took. That is what makes a resumed run's summary
    truthful instead of a count of only the last run's work.

    ``reminder`` is the one extra sentence the spec asks for when space was
    tight. It is carried here, with the counts, so every surface that already
    prints the summary prints the reminder too, rather than growing a second
    reporting path of its own.

    ``skips`` and ``left_behind`` carry the *reasons* behind the counts: one
    sentence per skipped step, and one sentence per file still on disk that this
    day did not dispose of. A count says something happened; a reason says what
    to do next, which is why both travel with the numbers.

    ``report_lines`` is the one human rendering of the summary. The day note
    keeps it forever under ``SUMMARY`` lines and the hand run prints the same
    sentences, so a human comparing the two sees identical wording.

    ``people_finished`` is how many people's day this run or an earlier one
    actually closed. It is carried apart from ``people`` because the note knows
    the finished count from the files it lists, while ``people`` is the Day
    Folder's own count of Person Folders.

    ``stopped`` is the short cause the pass-or-fail line carries when the day did
    not complete. It is kept apart from ``skips`` because a refused day can skip
    no file at all yet still need its reason stated: "not enough disk room" is
    about the run, not a file. It never carries a person's own failure: those
    live in ``unfinished``, and the line names or counts those people without
    repeating their reasons.

    ``unfinished`` names every person whose step failed, one sentence each, with
    the reason the step gave. The run carries on past a failed person, so this is
    where a human reads who was left and why; those people are not done marks, so
    the next run retries them.
    """

    day: Optional[datetime.date]
    people: int
    fixed: int
    merged: int
    recycled: int
    skipped: int
    screen_clips: int
    complete: bool
    reminder: str = ""
    skips: Tuple[str, ...] = ()
    left_behind: Tuple[str, ...] = ()
    people_finished: Optional[int] = None
    stopped: str = ""
    unfinished: Tuple[str, ...] = ()

    def payload(self) -> str:
        """Return ``key=value`` pairs, the shape the note's SUMMARY line uses.

        The machine-readable line comes first in the note's summary block so a
        script can read the counts without parsing the sentences under it. The
        reminder, when there is one, rides on the end as its own plain sentence:
        the note keeps it forever beside the counts, which is where a human
        reading the folder will look.
        """
        day_text = self.day.isoformat() if self.day else "unknown"
        text = (
            f"day={day_text} people={self.people} fixed={self.fixed} "
            f"merged={self.merged} recycled={self.recycled} "
            f"skipped={self.skipped} screen-clips={self.screen_clips} "
            f"complete={'yes' if self.complete else 'no'}"
        )
        if self.reminder:
            text += f" reminder=\"{self.reminder}\""
        return text

    def report_lines(self) -> Tuple[str, ...]:
        """Return the summary as the sentences a human reads, in one order.

        Every item the spec demands is here: the day, the people, the four
        counts, the reason behind each skip, the files left behind and why, one
        ``Unfinished:`` line per person whose step failed (with that step's own
        reason), whether the day completed, the empty-the-recycle-bin reminder
        when space was tight, the single screen-Clip count, and the accepted
        limit of every recording. Both the note and the console render these
        exact sentences, which is why the console's messages never repeat the
        unfinished lines.
        """
        day_text = self.day.isoformat() if self.day else "unknown"
        lines: List[str] = [
            f"Day:            {day_text}",
            self.people_line(),
            f"Files fixed:    {self.fixed}",
            f"Files merged:   {self.merged}",
            f"Files recycled: {self.recycled}",
            self.skipped_line(),
            f"screen Clips left untouched: {self.screen_clips}",
        ]
        for item in self.left_behind:
            lines.append(f"Left behind:    {item}")
        for item in self.unfinished:
            lines.append(f"Unfinished:     {item}")
        lines.append(self.complete_line())
        if self.reminder:
            lines.append(self.reminder)
        lines.append(ACCEPTED_LIMIT)
        return tuple(lines)

    def people_line(self) -> str:
        """Return the people count, with how many finished and how many stopped.

        The split is what the decision ticket's worked example shows, and it is
        the number a human wants: three people, two done, one still waiting.
        Without a finished count the plain total is the honest answer.
        """
        if self.people_finished is None:
            return f"People:         {self.people}"
        stopped = max(self.people - self.people_finished, 0)
        if not stopped:
            return f"People:         {self.people} (all finished)"
        return (
            f"People:         {self.people} ({self.people_finished} finished, "
            f"{stopped} stopped)"
        )

    def skipped_line(self) -> str:
        """Return the skip count with every reason after it, or the bare count."""
        if not self.skips:
            return f"Files skipped:  {self.skipped}"
        return f"Files skipped:  {self.skipped} - " + "; ".join(self.skips)

    def complete_line(self) -> str:
        """Return the pass-or-fail line, worded as the note and the console use it.

        A stopped run names its own reason when it has one, so a folder read
        months later still says why the day never finished. The sentence never
        runs past a line or two, because the detail is already in the skip list
        and the left-behind list above it.
        """
        if self.complete:
            return "Day complete:   yes"
        if self.stopped:
            reason = self.stopped.rstrip(".")
            return f"Day complete:   NO - {reason}. {NOT_COMPLETE_ACTION}."
        return f"Day complete:   NO - {NOT_COMPLETE_ACTION}."


@dataclass(frozen=True)
class DayResult:
    """What the entry program prints, and the exit code it ends with."""

    exit_code: int
    summary: Optional[DaySummary]
    messages: Tuple[str, ...] = ()
    reason: str = ""

    @property
    def completed(self) -> bool:
        return self.exit_code == EXIT_COMPLETE

    def ending_line(self) -> str:
        """Return the clear pass-or-fail sentence the hand run ends with.

        It is the note's own pass-or-fail sentence, character for character, so
        the console and the folder teach one wording rather than two. A run whose
        summary does not already carry a cause names its reason between the label
        and the action; a real run's summary always does, because the block states
        why it stopped.
        """
        if self.summary is not None:
            line = self.summary.complete_line()
        else:
            line = self._complete_word()
            if not self.completed:
                line += f" - {NOT_COMPLETE_ACTION}"

        reason = self.reason.rstrip(".")
        if not self.completed and reason and reason not in line:
            line = f"{self._complete_word()} - {reason}. {NOT_COMPLETE_ACTION}"
        # The note's block is a table and carries no full stop; the console's last
        # line is a sentence and does. Both still say exactly the same words.
        return line if line.endswith(".") else line + "."

    def _complete_word(self) -> str:
        """Return the note's own pass-or-fail label for the run's exit code."""
        return "Day complete:   yes" if self.completed else "Day complete:   NO"


@dataclass(frozen=True)
class GrowthScan:
    """What the front guard found: the files that are growing, split by owner.

    A growing file inside a Person Folder belongs to a person who may still be
    recording, so the run waits for that person. A growing file anywhere else
    means the day is live in a way this run can never handle (a screen Clip, a
    nameless Clip, an unknown file), so it refuses straight away instead of
    waiting two hours for something it would still not touch.
    """

    waiting: Tuple[str, ...] = ()
    blocking: Tuple[str, ...] = ()


@dataclass(frozen=True)
class WaitOutcome:
    """Whether a still-growing file settled, and which ones did not."""

    stable: bool
    growing: Tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# The engine
# ---------------------------------------------------------------------------

class DayCleanup:
    """Cleans exactly one Day Folder: one run, one day, no sweeping.

    The caller points it at a Day Folder and either asks :meth:`check_readiness`
    (which changes nothing) or calls :meth:`run` (which finishes the day or
    leaves it unfinished, never half-done by accident).

    Every boundary is a parameter: *runner* starts the recording tool,
    *capability_probe* answers whether that tool can do the work, *shape_reader*
    reads a picture's real size, *recycle* moves an Original to the recycle bin,
    *recycle_probe* says whether the recycle helper loads, *free_space_bytes* reads
    the disk, and *clock* and *sleep* are time. The defaults are the real ones.
    """

    def __init__(
        self,
        day_folder: Optional[str],
        *,
        tool_path: str = clip_normalizer.DEFAULT_VIDEO_TOOL,
        runner: Optional[Callable] = None,
        shape_reader: Optional[Callable[[str, str], Optional[object]]] = None,
        capability_probe: Optional[Callable] = None,
        recycle: Optional[Callable[[str], None]] = None,
        recycle_probe: Optional[Callable[[], Optional[str]]] = None,
        free_space_bytes: Optional[Callable[[str], int]] = None,
        clock: Optional[Callable[[], float]] = None,
        wall_clock: Optional[Callable[[], datetime.datetime]] = None,
        sleep: Optional[Callable[[float], None]] = None,
        max_wait_seconds: float = MAX_WAIT_SECONDS,
        wait_poll_seconds: float = WAIT_POLL_SECONDS,
        growth_check_seconds: float = GROWTH_CHECK_SECONDS,
        disk_warn_bytes: int = DISK_WARN_BYTES,
        disk_stop_bytes: int = DISK_STOP_BYTES,
    ) -> None:
        self._day_folder = os.path.abspath(day_folder) if day_folder else None
        self._tool_path = tool_path
        self._run = runner or clip_normalizer.run_command
        # Reading a picture's size needs the tool's raw bytes, not its text, so the
        # reader is its own injection. Tests replace it, so no test starts a tool
        # for its own bytes; the default is the real measurement.
        self._read_shape = shape_reader or clip_normalizer.read_picture_shape
        self._capability_probe = capability_probe or (
            lambda: clip_normalizer.probe_recording_tool(tool_path, runner=runner)
        )
        self._recycle = recycle or recycle_to_bin
        # A supplied recycle callable is by definition available; only the real
        # helper has to prove that it loads.
        self._recycle_probe = recycle_probe or (
            recycling_problem if recycle is None else (lambda: None)
        )
        self._free_space_bytes = free_space_bytes or free_bytes
        self._clock = clock or time.monotonic
        # The wall clock is separate from the monotonic clock the waits measure
        # with: one stamps the day note, the other measures how long a wait has
        # run. Both are injected, so no test depends on the real time.
        self._wall_clock = wall_clock or datetime.datetime.now
        self._sleep = sleep or time.sleep
        self._max_wait_seconds = max_wait_seconds
        self._wait_poll_seconds = wait_poll_seconds
        self._growth_check_seconds = growth_check_seconds
        self._disk_rule = DiskRule(
            warn_bytes=disk_warn_bytes, stop_bytes=disk_stop_bytes
        )

        self._note: Optional[DayNote] = None
        # The note's record count when this run started, so a run that changed
        # nothing never writes a summary of its own refusal.
        self._note_start_count = 0
        # Files the front guard read twice at the same size in this run. They
        # have already proved they are settled, so the per-person step does not
        # make a finished day wait a second time.
        self._settled: set = set()
        # True once a run has found the drive tight. The summary then carries the
        # empty-the-recycle-bin reminder, whether the run finished or stopped.
        self._space_was_tight = False

    # ------------------------------------------------------------------
    # Is this machine ready?
    # ------------------------------------------------------------------

    def check_readiness(self) -> Readiness:
        """Answer whether the cleanup can run here, changing nothing.

        Three questions, each answered in its own line: can the recording tool
        really do the pipeline's work (a capability probe, never a version
        number), does the recycle helper load, and can this account write in the
        Day Folder. The write check creates one tiny file and removes it again;
        no Clip, no note, and no setting is touched.

        Without a Day Folder the write question cannot be asked, and the answer
        says so rather than pretending.
        """
        lines: List[str] = []
        ready = True
        problem = ""

        capability = self._capability_probe()
        if capability.ready:
            lines.append(f"Recording tool: ready. {capability.reason}")
        else:
            ready = False
            lines.append(
                f"Recording tool: {capability.reason} Set STREAMS_FFMPEG_PATH "
                f"(default '{clip_normalizer.DEFAULT_VIDEO_TOOL}') to the tool's "
                f"location, then check again."
            )
            problem = (
                "the recording tool is not ready (see the line above); nothing "
                "was changed"
            )

        recycle_problem = self._recycle_probe()
        if recycle_problem is None:
            lines.append("Recycle helper: ready. Originals go to the recycle bin.")
        else:
            ready = False
            lines.append(f"Recycle helper: {recycle_problem}")
            problem = problem or (
                "the recycle helper is missing (see the line above); nothing was "
                "changed"
            )

        if self._day_folder is None:
            lines.append(
                "Write access: not checked, because no Day Folder was given. "
                "Pass the Day Folder as well to check writing."
            )
        else:
            write_problem = self._probe_write(self._day_folder)
            if write_problem is None:
                lines.append(
                    f"Write access: ready. '{self._day_folder}' accepts creating "
                    f"and removing a file."
                )
            else:
                ready = False
                lines.append(f"Write access: {write_problem}")
                problem = problem or (
                    "the Day Folder cannot be written to (see the line above); "
                    "nothing was changed"
                )

        return Readiness(ready=ready, lines=tuple(lines), problem=problem)

    def _bad_input_reason(self) -> Optional[str]:
        """Return one sentence when the day folder cannot be a Day Folder.

        This runs before the preflight so a mistyped path answers with the bad
        input code straight away, instead of reporting a machine that is
        perfectly ready for a folder that does not exist.
        """
        if not os.path.isdir(self._day_folder):
            return (
                f"'{self._day_folder}' is not a folder, so nothing was cleaned."
            )
        name = os.path.basename(self._day_folder)
        if recording_day_from_folder_name(name) is None:
            return (
                f"'{name}' does not end in a Recording Day's date, so it is not "
                f"a Day Folder. Nothing was cleaned."
            )
        return None

    def _probe_write(self, folder: str) -> Optional[str]:
        """Create and remove one tiny file in *folder*, or explain why not.

        Readiness covers writing and renaming, because the cleanup's whole job
        is to write a new file and give it its real name. A network share or a
        folder owned by another Windows account can refuse renaming even when
        writing works, which is why the same message names the folder.
        """
        probe = os.path.join(folder, WRITE_PROBE_NAME)
        try:
            with open(probe, "wb") as handle:
                handle.write(b"cleanup write check\n")
            os.replace(probe, probe + ".renamed")
            os.remove(probe + ".renamed")
        except OSError as error:
            for leftover in (probe, probe + ".renamed"):
                try:
                    if os.path.isfile(leftover):
                        os.remove(leftover)
                except OSError:
                    pass
            return (
                f"'{folder}' does not accept creating, renaming, and removing a "
                f"file ({error}). The cleanup needs read, write, and rename "
                f"inside the Day Folder and its Person Folders."
            )
        return None

    # ------------------------------------------------------------------
    # One day
    # ------------------------------------------------------------------

    def run(self) -> DayResult:
        """Clean the Day Folder, or explain why the day is left unfinished.

        The order is fixed: preflight, the note, the folder's contents, the
        still-growing guard, then the people one by one. Nothing is written
        before the preflight passes, so a refused run leaves the folder exactly
        as it was.
        """
        if self._day_folder is None:
            return DayResult(
                exit_code=EXIT_BAD_INPUT,
                summary=None,
                reason="no Day Folder was given",
            )

        # A run starts with no opinion about the drive; only this run's own
        # findings put the reminder in its report.
        self._space_was_tight = False

        bad_input = self._bad_input_reason()
        if bad_input is not None:
            return DayResult(
                exit_code=EXIT_BAD_INPUT,
                summary=None,
                messages=(bad_input,),
                reason="the argument does not describe a Day Folder",
            )

        readiness = self.check_readiness()
        if not readiness.ready:
            return DayResult(
                exit_code=EXIT_STOPPED,
                summary=None,
                messages=readiness.lines,
                reason=readiness.problem,
            )

        try:
            note = DayNote.load(self._day_folder)
        except NoteError as error:
            return DayResult(
                exit_code=EXIT_STOPPED,
                summary=None,
                messages=(str(error),),
                reason="the day note cannot be read safely",
            )
        self._note = note
        # How much the note held when this run arrived. A run that changes
        # nothing must leave the folder exactly as it was, which includes not
        # adding a summary of its own refusal.
        self._note_start_count = note.record_count

        try:
            layout = self._discover()
        except OSError as error:
            return DayResult(
                exit_code=EXIT_BAD_INPUT,
                summary=None,
                messages=(f"The Day Folder could not be read: {error}",),
                reason="the Day Folder could not be read",
            )

        # A finished day with nothing new in it is answered before any size read,
        # so asking a finished folder for its summary costs no waiting.
        pending_work = self._has_pending_work(layout)
        if note.complete and not pending_work:
            summary = self._summarise(layout, complete=True)
            return DayResult(
                exit_code=EXIT_COMPLETE,
                summary=summary,
                messages=("This day was already complete; nothing was changed.",),
            )

        growth = self._scan_growth(layout)
        if growth.blocking:
            listing = ", ".join(self._relative(path) for path in growth.blocking)
            return self._stopped(
                layout,
                reason="a file in the day is still growing",
                messages=(
                    f"These files are still growing, so the day is still being "
                    f"recorded and nothing was touched: {listing}. Run the "
                    f"cleanup again once recording has stopped.",
                ),
            )

        # The whole day is weighed before anything is written, so a day that
        # does not fit is refused outright rather than cleaned person by person.
        # This sits before the note's reopen and the leftover sweep because a
        # refusal must leave the folder exactly as it was. It also sits after
        # the still-growing guard, because a running recorder's real sizes are
        # not final yet: the sizes here are the finished day's sizes.
        day_room_problem = self._day_room_problem(layout)
        if day_room_problem is not None:
            return self._stopped(
                layout,
                reason="not enough room for the whole day",
                messages=(day_room_problem,),
                problem="the day was refused because there is not enough disk room",
            )

        # Only now is anything written: a Clip that is not in the note reopens a
        # finished day, so the day can be finished again around it.
        if note.complete and pending_work:
            logger.info(
                "The day was complete, but a Clip is not in the note; the day "
                "reopens."
            )
            note.reopen()
            # The reopen dropped the old summary and complete lines, so the
            # baseline for "did this run change the note?" moves down with them;
            # otherwise a day reopened and then stopped would look unchanged and
            # lose its summary altogether.
            self._note_start_count = note.record_count

        if growth.waiting:
            logger.info(
                "These Clips are still growing, so their people may still be "
                "recording; each is waited for inside this run: "
                + ", ".join(self._relative(path) for path in growth.waiting)
            )

        self._report_strays(layout)
        self._sweep_leftovers()
        self._log_day_start(layout)

        # Every person whose step failed in this run. The run keeps going, so
        # this fills as the loop moves on; the day ends unfinished when it is not
        # empty. A failed person is never a done mark, so a later run retries them.
        left: List[PersonResult] = []

        for person in layout.people:
            clip_paths = [clip.path for clip in layout.clips.get(person, ())]
            pending_paths = [
                path for path in clip_paths if not self._is_handled(path)
            ]
            if not pending_paths:
                logger.info(f"{person}: every Clip is already in the day note.")
                continue
            logger.info(
                f"{person}: {len(pending_paths)} Clip(s) to handle, "
                f"{len(clip_paths)} Clip(s) in the folder."
            )
            # The gate weighs only the Clips still to be worked on; a Clip a
            # previous run already finished is a day file now, not a Clip.
            gate_problem = self.person_disk_gate(person, pending_paths)
            if gate_problem is not None:
                return self._stopped(
                    layout,
                    reason=f"not enough room for {person}'s day",
                    messages=(gate_problem,),
                    problem=f"not enough disk room for {person}'s day",
                    unfinished=self._unfinished_lines(left),
                )
            result = self.finish_person(person, clip_paths)
            if not result.handled:
                # One person's failure no longer halts the day: the step kept
                # every Original and every scratch piece and wrote no done mark,
                # so the next run retries that person. This run reports the
                # reason and moves on to the next person.
                disk_problem = self._disk_below_floor_problem(
                    f"while finishing {person}'s day"
                )
                if disk_problem is not None:
                    # The drive is the one condition that still halts the whole
                    # run: writing anything more would deepen the hole. The
                    # person's own reason travels in the summary's unfinished
                    # list, which the hand run prints; sending it here as well
                    # would print the same person twice.
                    left.append(result)
                    return self._stopped(
                        layout,
                        reason=f"{person} was not finished because the disk filled",
                        messages=(disk_problem,),
                        problem=(
                            f"{person} was not finished because the disk filled"
                        ),
                        unfinished=self._unfinished_lines(left),
                    )
                left.append(result)
                logger.error(
                    f"{person}: the day was left unfinished; the run carries on "
                    f"with the next person. {result.reason}"
                )
                continue
            # A step that finished can still have eaten more than the gate
            # budgeted. The day's end state keeps the recycled Originals in the
            # bin, so free space really can slide. If it slid below the floor and
            # another person is still waiting, stop here: no further write may
            # deepen the hole. When this was the last person, there is nothing
            # left to protect — the day completes and the summary carries the
            # reminder.
            below_floor = self._disk_below_floor_problem(
                f"after {person}'s day"
            )
            if below_floor is not None and self._has_pending_work(layout):
                return self._stopped(
                    layout,
                    reason="the disk filled after a person's day was finished",
                    messages=(below_floor,),
                    unfinished=self._unfinished_lines(left),
                )

        if left:
            # Every person was given their turn, so the day is still unfinished
            # but nothing halted it: the report names each person left behind and
            # the reason their step gave. Those sentences travel only in the
            # summary, because the hand run prints the summary block right after
            # its messages; sending them in both places would print every
            # unfinished person twice. The per-person log line above is the trail.
            reason = self._unfinished_reason(left)
            return self._stopped(
                layout,
                reason=reason,
                messages=(),
                unfinished=self._unfinished_lines(left),
            )

        summary = self._summarise(layout, complete=True)
        self._write_summary_block(summary)
        note.append(
            NoteRecord(
                NOTE_COMPLETE,
                detail=self._wall_clock().isoformat(timespec="seconds"),
            )
        )
        return DayResult(exit_code=EXIT_COMPLETE, summary=summary)

    # ------------------------------------------------------------------
    # The per-person step
    # ------------------------------------------------------------------

    def person_disk_gate(
        self, person_name: str, clip_paths: Sequence[str]
    ) -> Optional[str]:
        """Return a plain sentence when there is not enough room for a person.

        This is the per-person half of the disk rule. The whole day was already
        weighed before any person started, but earlier people have since eaten
        space — their new file sits beside the Clips their run recycled — so each
        person is weighed again as their turn comes. The room required is twice
        the *real* size of that person's Clips, read from the files themselves:
        a size read never depends on a bitrate guess or on a declared duration,
        and it stays right across a mid-day resolution change.

        ``None`` means "there is room"; anything else is the reason the run stops
        before that person is touched.
        """
        return self._gate_for(person_name, clip_paths, subject=None)

    def _gate_for(
        self,
        person_name: str,
        clip_paths: Sequence[str],
        subject: Optional[str],
    ) -> Optional[str]:
        """Weigh *clip_paths* against the drive and return the refusal, or None.

        *subject* is the phrase the sentence starts with: the person's name for
        the per-person check, or "The day" for the whole-day check that runs
        first. The two checks share this one body so they can never disagree
        about how much room is needed or which floor applies.
        """
        weights = self._clip_bytes(clip_paths)
        if weights is None:
            return (
                "the real size of the Clips could not be read, so nothing was "
                "done"
            )
        try:
            available = self._free_space_bytes(self._day_folder)
        except OSError as error:
            return f"free space could not be read ({error}), so nothing was done"

        gate = DiskGate(
            free=available,
            needed=self._disk_rule.room_needed(weights),
            floor=self._disk_rule.floor_bytes(),
            clip_bytes=weights,
        )
        if gate.enough:
            logger.debug(
                f"{person_name}: {available} bytes free; "
                f"{gate.needed} needed at peak, {gate.floor} kept clear."
            )
            return None

        # The drive is tight enough to matter, so the report must carry the one
        # action that helps. This flag outlives the refusal, because a run that
        # stops here still reports.
        self._space_was_tight = True
        sentence = gate.voice(subject or f"{person_name}'s day")
        logger.warning(sentence)
        return sentence

    def _clip_bytes(self, clip_paths: Sequence[str]) -> Optional[int]:
        """Return the real total size of *clip_paths*, or None when unreadable.

        ``None`` is returned only when a Clip's size cannot be read at all, which
        makes the day unweighable; a missing size would otherwise silently shrink
        the figure and let a tight drive through.
        """
        total = 0
        for path in clip_paths:
            size = self._size_of(path)
            if size is None:
                return None
            total += size
        return total

    def _day_room_problem(self, layout: DayLayout) -> Optional[str]:
        """Weigh the whole day's pending Clips before any person is touched.

        The day is weighed as a whole first, because that is the honest question
        a human asks: can this day be cleaned at all? A day that does not fit is
        refused outright — cleaning only the people who happen to fit would leave
        an end state nobody can read. Each person is weighed again later, once
        earlier people's finished files have taken their room.
        """
        pending: List[str] = []
        for person in layout.people:
            for clip in layout.clips.get(person, ()):
                if not self._is_handled(clip.path):
                    pending.append(clip.path)
        if not pending:
            return None
        return self._gate_for("the day", pending, subject="The day")

    def _disk_below_floor_problem(self, what: str) -> Optional[str]:
        """Return one sentence when free space has fallen below the floor.

        The cleanup must never push free space into recording's band, so this is
        asked after a person's step as well as after a step fails: a run that
        finished a person but left the drive under the warning level stops before
        the next person, and the people already finished stay finished. ``what``
        names the moment for the report; ``None`` means the drive is fine or its
        free space cannot be read.
        """
        try:
            available = self._free_space_bytes(self._day_folder)
        except OSError:
            return None
        if available >= self._disk_rule.floor_bytes():
            return None
        self._space_was_tight = True
        return (
            f"the disk filled {what}: only {_gigabytes(available)} GB is free, "
            f"below the {_gigabytes(self._disk_rule.floor_bytes())} GB kept clear "
            f"for recording. The run stopped at once, removed only its own "
            f"half-written output, and kept every Original and every scratch "
            f"piece."
        )

    def finish_person(self, person_name: str, clip_paths: Sequence[str]) -> PersonResult:
        """Finish one person's day: handle their Clips and write their lines.

        This is the function the merge ticket filled in. Its body decides what a
        person's day becomes, while everything around it — the note, the done
        marks, the still-growing wait, the summary, the exit codes — stays as it
        was.

        One Clip is closed and made the day's file; several are normalized and
        joined into exactly one file. Either way the person's folder ends holding
        one file per handled day, and a failed step removes nothing but its own
        half-written output.
        """
        pending = [path for path in clip_paths if not self._is_handled(path)]

        if not pending:
            logger.info(f"{person_name}: every Clip is already in the day note.")
            return PersonResult(
                person=person_name, handled=True
            )

        unsettled = [
            path for path in pending if path.casefold() not in self._settled
        ]
        if unsettled:
            outcome = self._wait_until_stable(unsettled)
            if not outcome.stable:
                listing = ", ".join(
                    self._relative(path) for path in outcome.growing
                )
                return PersonResult.failed(
                    person_name,
                    f"still recording after {int(self._max_wait_seconds)} seconds "
                    f"({listing}); the Clip was not touched",
                )

        if len(pending) > 1:
            return self._finish_several_clips(person_name, pending)

        return self._finish_single_clip(person_name, pending[0])

    def _finish_single_clip(self, person_name: str, clip_path: str) -> PersonResult:
        """Close one Clip, treat its sound, and make it the person's day file.

        The picture is copied untouched: there is nothing to reconcile with on a
        one-Clip day, so re-encoding it would only lose quality. The output is
        written under the temporary name, decoded and compared with its
        Original, and only then is the Original recycled and the real name
        given. If anything fails, only the half-written output is removed; the
        Original is never at risk.

        The Clip's own decode decides the sound branch. A Clip with no usable
        sound is closed with silence of its picture's length and named in the
        note, because otherwise the sound encoder would be handed nothing. A
        Clip whose sound will not decode is a broken Clip and is reported, not
        filled: corrupt sound cannot be repaired by the graph.
        """
        clip = parse_clip_name(os.path.basename(clip_path))
        if clip is None:
            return PersonResult.failed(
                person_name,
                f"'{os.path.basename(clip_path)}' is not a Clip name, so it was "
                f"left untouched",
            )

        folder = os.path.dirname(clip_path)
        final_path = os.path.join(folder, day_file_name(person_name, clip))
        temporary_path = os.path.join(folder, TEMP_PREFIX + os.path.basename(final_path))
        relative_source = self._relative(clip_path)

        facts = self._clip_facts(clip_path)
        if facts is None or facts.frame_count <= 0:
            reason = "the recording tool could not open it, so it was left untouched"
            self._note.append_once(
                NoteRecord(NOTE_UNREADABLE, path=relative_source, detail=reason)
            )
            return PersonResult.failed(
                person_name, f"{relative_source}: {reason}; the Original was kept"
            )

        if facts.sound_decode_failed:
            self._note.append_once(
                NoteRecord(
                    NOTE_UNREADABLE,
                    path=relative_source,
                    detail=CORRUPT_SOUND_REASON,
                )
            )
            return PersonResult.failed(
                person_name,
                f"{relative_source}: {CORRUPT_SOUND_REASON}; the Original was kept",
            )

        # A wide Clip's picture is copied and keeps its own frame rate, so its
        # sound is cut at the length its own decode reported. A portrait Clip's
        # picture is rebuilt through the day's conversion, so its sound is cut at
        # that picture's length instead.
        rebuilt_picture = facts.shape is not None and facts.shape.portrait
        sound_facts = (
            facts.sound_facts() if rebuilt_picture else facts.copied_sound_facts()
        )
        picture_seconds = sound_facts.picture_seconds

        command = clip_normalizer.build_single_clip_command(
            clip_path,
            temporary_path,
            clip_moment(clip),
            self._tool_path,
            sound=sound_facts,
            shape=facts.shape,
        )
        outcome = self._run(command)
        if outcome.return_code != 0 or not self._has_content(temporary_path):
            self._remove_quietly(temporary_path)
            failure = describe_tool_failure(outcome.return_code, outcome.output)
            reason = say_plainly(
                f"closing the Clip failed: {failure.plain}", failure.detail
            )
            self._note.append_once(
                NoteRecord(NOTE_UNREADABLE, path=relative_source, detail=reason)
            )
            return PersonResult.failed(
                person_name, f"{relative_source}: {reason}; the Original was kept"
            )

        problem = self._verify_against_original(clip_path, temporary_path, facts)
        if problem is not None:
            self._remove_quietly(temporary_path)
            self._note.append_once(
                NoteRecord(NOTE_UNREADABLE, path=relative_source, detail=problem)
            )
            return PersonResult.failed(
                person_name, f"{relative_source}: {problem}; the Original was kept"
            )

        if final_path.casefold() != clip_path.casefold() and os.path.exists(final_path):
            self._remove_quietly(temporary_path)
            reason = "the day-file name is already taken by a file this run did not write"
            self._note.append_once(
                NoteRecord(NOTE_SKIPPED, path=relative_source, detail=reason)
            )
            return PersonResult.failed(person_name, f"{relative_source}: {reason}")

        # The Original is disposed of before the real name is given, because the
        # day-file name can already belong to that very Original (the recorder
        # names a Clip by its own start moment, and the day file takes the first
        # Clip's moment). Recycling never destroys anything: a failure still
        # leaves every byte recoverable from the recycle bin.
        try:
            self._recycle(clip_path)
        except Exception as error:
            # The Original is untouched, so nothing is lost. Our own scratch goes
            # away and the folder is exactly as it was before the run. The plain
            # cause leads, and the tool's own words stay as the detail — the same
            # shape the several-Clip path uses for the same condition.
            self._remove_quietly(temporary_path)
            reason = say_plainly(
                "the Original could not be moved to the recycle bin, so the Clip "
                "was left untouched",
                _one_line(str(error)),
            )
            self._note.append_once(
                NoteRecord(NOTE_SKIPPED, path=relative_source, detail=reason)
            )
            return PersonResult.failed(person_name, f"{relative_source}: {reason}")

        try:
            os.replace(temporary_path, final_path)
        except OSError as error:
            # The Original is already in the recycle bin and the verified copy is
            # still under its temporary name, so nothing is destroyed. The note
            # names that temporary file so a human can rename it by hand.
            reason = (
                f"could not take the name '{os.path.basename(final_path)}' "
                f"({error}); the good copy is '{os.path.basename(temporary_path)}' "
                f"and the Original is in the recycle bin"
            )
            self._note.append_once(
                NoteRecord(NOTE_SKIPPED, path=relative_source, detail=reason)
            )
            return PersonResult.failed(person_name, f"{relative_source}: {reason}")

        self._note.append(
            NoteRecord(
                NOTE_FIXED,
                path=self._relative(final_path),
                # A copied picture keeps its own frame rate, so the day's length
                # is the length its own decode reported — the pictures' length,
                # never the finished file's, which may carry one extra sound frame.
                detail=f"single-clip, {picture_seconds:.1f} seconds",
            )
        )
        if facts.sound_needs_fill:
            self._note_silence_fill(clip_path)
        self._note.append(NoteRecord(NOTE_RECYCLED, path=relative_source))
        logger.info(
            f"{person_name}: one Clip closed and sound treated; the day is "
            f"{picture_seconds:.1f} seconds of pictures, and the Original is in "
            f"the recycle bin."
        )
        return PersonResult(person=person_name)

    def _verify_against_original(
        self,
        source_path: str,
        output_path: str,
        before: Optional[DecodedFacts] = None,
    ) -> Optional[str]:
        """Return a plain sentence when *output_path* is not a good copy.

        A wide Clip's picture is copied, so the copy holds exactly the pictures its
        Original held: both numbers come from a full decode, and the comparison is
        exact because a copy neither makes nor loses one.

        A portrait Clip's picture is rebuilt into the portrait box, so it is
        re-timed to 30 a second and its own count legitimately changes. That copy
        is compared with the Original's count through the *same* conversion, which
        is the number it should become; a re-timed picture gets three pictures of
        room for the conversion's own rounding. A difference beyond that is a real
        difference, which is what the sentence reports.

        A copied picture also keeps its own timeline, so its picture time is
        compared with the Original's as well. Both numbers come from a full decode,
        never from the declared duration: a declared duration is exactly what a bad
        file reports correctly while playing wrongly.

        *before* is the Original's own decoded facts when the caller already read
        them, so a Clip is not decoded twice for the one question. It carries the
        sound facts too, but those are not compared: the point of the fill is
        that the output's sound differs from an Original that had none.
        """
        if before is None:
            before = self._clip_facts(source_path)
        if before is None:
            return "the Original could not be decoded before the fix"
        after = self._decoded_facts(output_path)
        if after is None:
            return "the fixed copy could not be decoded"

        reshaped = before.shape is not None and before.shape.portrait
        if reshaped:
            if abs(after.frame_count - before.picture_count) > (
                RETIMED_PICTURE_TOLERANCE
            ):
                return (
                    f"the fixed copy has {after.frame_count} pictures where the "
                    f"Original becomes {before.picture_count} at 30 frames a second"
                )
        elif after.frame_count != before.frame_count:
            return (
                f"the fixed copy has {after.frame_count} frames where the "
                f"Original has {before.frame_count}"
            )
        difference = abs(after.seconds - before.seconds)
        if difference > DURATION_TOLERANCE_SECONDS:
            return (
                f"the fixed copy is {after.seconds:.2f} seconds long where the "
                f"Original is {before.seconds:.2f}"
            )
        return None

    def _decoded_facts(self, path: str) -> Optional[DecodedFacts]:
        """Decode *path*'s picture to the null sink and return what it proved.

        This answers the picture question only: how many pictures the file holds
        itself, and where its picture timeline ends. A day file is judged as it
        is, so this raw count is exactly the number its check wants.
        """
        outcome = self._run(build_decoded_facts_command(self._tool_path, path))
        if outcome.return_code != 0:
            return None
        return parse_decoded_facts(outcome.output)

    def _converted_frame_count(self, path: str) -> Optional[int]:
        """Count *path*'s pictures through the day's own conversion, or ``None``.

        This is a separate decode from :meth:`_decoded_facts` on purpose: the
        two answers are different numbers for any Clip that is not already at 30
        a second, and only this one may enter a day's claim. A conversion that
        cannot be read is logged and answered with ``None``, which leaves the
        Clip's own count standing in rather than stopping the day.
        """
        outcome = self._run(build_converted_count_command(self._tool_path, path))
        if outcome.return_code != 0:
            logger.debug(
                f"Could not count '{os.path.basename(path)}' through the day's "
                f"conversion (status {outcome.return_code}); its own count stands in."
            )
            return None
        converted = parse_decoded_facts(outcome.output)
        if converted is None:
            return None
        return converted.frame_count

    def _clip_facts(self, path: str) -> Optional[DecodedFacts]:
        """Decode one Clip's picture and its first sound stream, and return both.

        Three processes on purpose. The picture decode gives the frames the file
        holds and the end of its timeline; a second decode through the day's own
        ``fps`` filter gives the count it will contribute to the day; and the
        sound decode alone answers whether there is any sound to keep. One
        process reading several streams is what let a fine picture pass for a
        Clip whose sound was dead, so the measurements are kept apart.

        A fourth reading asks the picture's own size, by writing one real frame
        and reading it. That answer is what decides whether this Clip is written
        portrait or wide, so it is taken here, with the other facts, and never
        guessed from a file name. A picture whose size cannot be read still counts
        as usable: the frames decoded, so the Clip is mergeable, and the builders
        fall back to the wide box.

        ``None`` means the picture could not be decoded at all, which is the
        picture-broken Clip. A sound that will not decode is not ``None``: it is
        a fact recorded in the answer, because a broken sound is reported, not
        guessed at.
        """
        picture = self._decoded_facts(path)
        if picture is None:
            return None

        converted = self._converted_frame_count(path)
        outcome = self._run(build_sound_facts_command(self._tool_path, path))
        reading = parse_sound_reading(outcome.output, outcome.return_code)
        shape = self._read_shape(self._tool_path, path)

        # The three shapes the sound decode can prove are decided here once, so
        # no caller has to re-derive them: a usable sound is kept, one that was
        # never recorded is filled, and anything else failed over real bytes and
        # is a broken Clip.
        if reading.usable:
            return DecodedFacts(
                frame_count=picture.frame_count,
                seconds=picture.seconds,
                converted_frames=converted,
                shape=shape,
            )
        if reading.needs_silence:
            return DecodedFacts(
                frame_count=picture.frame_count,
                seconds=picture.seconds,
                converted_frames=converted,
                has_usable_sound=False,
                shape=shape,
            )
        return DecodedFacts(
            frame_count=picture.frame_count,
            seconds=picture.seconds,
            converted_frames=converted,
            has_usable_sound=False,
            sound_decode_failed=True,
            shape=shape,
        )

    # ------------------------------------------------------------------
    # The several-Clip day: normalize, group, join
    # ------------------------------------------------------------------

    def _finish_several_clips(
        self, person_name: str, clip_paths: Sequence[str]
    ) -> PersonResult:
        """Turn several Clips into exactly one Merged Clip for the day.

        The order is what makes this safe and repeatable. Every Clip is named
        and decoded first, so a name that fits no shape, or a file the recording
        tool cannot open, is reported and left exactly where it is before
        anything is written. The Clips are then re-encoded to the one target
        format in groups of bounded size, and the groups, which now match by
        construction, are joined with the demuxer list-merge. That keeps a very
        long day from becoming one huge filter graph and one fragile process.

        The result is written under the temporary name throughout and checked
        against the Clips that went into it. Only after that check passes are the
        Originals recycled and the real name given, which is the collision guard:
        the day-file name may already belong to an Original still on disk. A
        failure removes only the half-written output and leaves every Original
        and every scratch piece for a human to inspect.

        The claim it is checked against is the sum of these Clips' own counts
        through the day's conversion — what was actually joined, never a
        projection of their lengths, and never a Clip the day does not contain.
        """
        prepared, unusable = self._readable_clips(clip_paths)
        if unusable:
            return self._fail_merge(
                person_name,
                prepared,
                "",
                Failure(
                    plain=", ".join(unusable)
                    + " could not be read as a Clip, so the day was left untouched"
                ),
            )
        if not prepared:
            # Nothing readable is left, so there is nothing to merge. The Clips
            # that could not be read were reported above; an empty list here
            # means the caller handed over no Clips at all.
            return PersonResult(person=person_name, handled=True)

        first = prepared[0]
        folder = os.path.dirname(first.path)
        final_path = os.path.join(folder, day_file_name(person_name, first.name))
        temporary_path = os.path.join(
            folder, TEMP_PREFIX + os.path.basename(final_path)
        )
        creation_moment = clip_moment(first.name)
        expected_pictures = sum(clip.facts.picture_count for clip in prepared)
        groups = self._clip_groups(prepared)

        scratch: List[str] = []
        try:
            encoder = clip_normalizer.choose_encoder(self._tool_path, self._run)
            problem = self._build_merge_output(
                groups, temporary_path, creation_moment, encoder, scratch
            )
            if problem is not None:
                self._remove_quietly(temporary_path)
                return self._fail_merge(
                    person_name, prepared, final_path, problem, expected_pictures
                )

            problem = self._verify_merge(
                temporary_path, expected_pictures, len(groups)
            )
            if problem is not None:
                self._remove_quietly(temporary_path)
                return self._fail_merge(
                    person_name, prepared, final_path, problem, expected_pictures
                )
        except clip_normalizer.NoEncoderAvailable as error:
            self._remove_quietly(temporary_path)
            return self._fail_merge(
                person_name,
                prepared,
                final_path,
                Failure(
                    plain="no video encoder on this machine could do the job",
                    detail=_one_line(str(error)),
                ),
            )
        except OSError as error:
            self._remove_quietly(temporary_path)
            return self._fail_merge(
                person_name,
                prepared,
                final_path,
                Failure(
                    plain="the recording tool could not be started",
                    detail=_one_line(str(error)),
                ),
            )

        # The day-file name may already belong to one of these Originals (the
        # recorder names a Clip by its start moment, and the day file takes the
        # first Clip's moment). Those colliding Originals go to the bin first, so
        # the rename below can never overwrite a record. Nothing else is recycled
        # yet: until the output owns its real name, it is only a temporary file.
        colliding = [
            clip for clip in prepared
            if os.path.abspath(clip.path).casefold() == final_path.casefold()
        ]
        recycled, collided_away = self._recycle_originals(colliding)
        if collided_away:
            # The one name that blocks the rename could not be freed, so the
            # rename is impossible. Remove only our own output and keep every
            # Original: the folder is exactly as it was before this run.
            self._remove_quietly(temporary_path)
            return self._fail_merge(
                person_name,
                prepared,
                final_path,
                Failure(
                    plain="the Original holding the day's name could not be "
                    "moved to the recycle bin, so the day's file could not take "
                    "its name",
                    detail=", ".join(collided_away),
                ),
                expected_pictures,
            )

        try:
            os.replace(temporary_path, final_path)
        except OSError as error:
            # Nothing was recycled apart from a name collision, which cannot
            # happen here in practice; the output is still only a temporary
            # file, so removing it keeps the folder as it was found.
            self._remove_quietly(temporary_path)
            return self._fail_merge(
                person_name,
                prepared,
                final_path,
                Failure(
                    plain="the day's file could not be given its real name",
                    detail=_one_line(str(error)),
                ),
                expected_pictures,
            )

        # The verified output now owns its real name, so the remaining Originals
        # can be disposed of. A failure here loses no footage: the day file
        # already holds every frame, and whatever stayed behind is still on disk
        # for a hand run, which adds it as one more file for the day.
        rest = [clip for clip in prepared if clip not in colliding]
        recycled_more, remaining = self._recycle_originals(rest)
        recycled.extend(recycled_more)

        for relative in recycled:
            self._note.append(NoteRecord(NOTE_RECYCLED, path=relative))
        for clip in prepared:
            if clip.facts.sound_needs_fill:
                self._note_silence_fill(clip.path)
        # The length the note reports is the day's picture length, not the file's:
        # a day file 20.021 seconds long because the encoder padded its last sound
        # frame is a day of twenty seconds.
        day_seconds = expected_pictures / clip_normalizer.TARGET_FRAME_RATE
        self._note.append(
            NoteRecord(
                NOTE_MERGED,
                path=self._relative(final_path),
                detail=f"from {len(prepared)} Clips, {day_seconds:.1f} seconds",
            )
        )
        self._remove_scratch(scratch)

        if remaining:
            return PersonResult.failed(
                person_name,
                f"'{os.path.basename(final_path)}' was written from "
                f"{len(prepared)} Clips, but {len(remaining)} Original(s) could "
                f"not be recycled and were kept: {', '.join(remaining)}. Run the "
                f"cleanup by hand to add them to the day",
            )

        logger.info(
            f"{person_name}: {len(prepared)} Clips became one Merged Clip "
            f"'{os.path.basename(final_path)}' of {day_seconds:.1f} seconds; the "
            f"Originals are in the recycle bin."
        )
        return PersonResult(person=person_name)

    def _readable_clips(
        self, clip_paths: Sequence[str]
    ) -> Tuple[List["PreparedClip"], List[str]]:
        """Decode every Clip's picture and sound, and report the names that cannot be used.

        A name that fits no Clip shape is never guessed at, and a Clip the
        recording tool cannot open cannot be merged. Both are reported as
        retryable facts and left on disk: the note line is not a done mark, so a
        later hand run tries them again. Decoding here also measures the pictures
        each Clip contributes to the day, so the merge's claim is the sum of what
        was really read — never a projection of a length, and never a Clip the
        day does not contain.

        A Clip whose sound bytes are corrupt joins that list, and is NOT filled
        with silence. The graph cannot repair corrupt sound: padding such a
        stream was measured to kill the whole merge, so filling it would turn a
        clear per-file report into a puzzling day-wide failure. A Clip whose
        sound is simply absent or empty is different, and stays mergeable: it is
        recorded with no usable sound and the builder fills it.
        """
        prepared: List[PreparedClip] = []
        unusable: List[str] = []
        for path in clip_paths:
            relative = self._relative(path)
            name = parse_clip_name(os.path.basename(path))
            if name is None:
                self._note.append_once(
                    NoteRecord(
                        NOTE_UNREADABLE,
                        path=relative,
                        detail="the name fits no Clip shape, so it was left untouched",
                    )
                )
                logger.warning(
                    f"'{relative}' is not a Clip name; it was left untouched."
                )
                unusable.append(relative)
                continue

            facts = self._clip_facts(path)
            if facts is None or facts.frame_count <= 0:
                self._note.append_once(
                    NoteRecord(
                        NOTE_UNREADABLE,
                        path=relative,
                        detail=(
                            "the recording tool could not open it, so it was left "
                            "untouched"
                        ),
                    )
                )
                logger.warning(
                    f"'{relative}' could not be opened; it was left untouched."
                )
                unusable.append(relative)
                continue

            if facts.sound_decode_failed:
                self._note.append_once(
                    NoteRecord(
                        NOTE_UNREADABLE,
                        path=relative,
                        detail=CORRUPT_SOUND_REASON,
                    )
                )
                logger.warning(
                    f"'{relative}' has sound that will not decode; it was left "
                    f"untouched."
                )
                unusable.append(relative)
                continue

            prepared.append(PreparedClip(path=path, name=name, facts=facts))

        prepared.sort(key=lambda clip: clip_moment(clip.name))
        return prepared, unusable

    def _build_merge_output(
        self,
        groups: Sequence[Sequence["PreparedClip"]],
        temporary_path: str,
        creation_moment: datetime.datetime,
        encoder,
        scratch: List[str],
    ) -> Optional[Failure]:
        """Write the day's merged picture to *temporary_path*, or say why not.

        One group is written straight to the temporary output with the
        filter-level concat, so the picture really is re-encoded once from the
        Clips themselves. A longer day is written group by group instead, and the
        groups are joined with the demuxer list-merge, which is safe only because
        the same normalizer just made them match. The join copies the groups one
        after another, each starting where the previous one ends; every Clip's
        sound was cut at its own pictures, so a group ends exactly on its last
        picture and the joined day carries no empty stretch.

        Everything written on the way is added to *scratch*, so a successful run
        can hard-delete exactly its own leftovers and nothing else.
        """
        folder = os.path.dirname(temporary_path)
        base = os.path.basename(temporary_path)

        if len(groups) == 1:
            return self._write_group(
                groups[0], temporary_path, creation_moment, encoder, "the day"
            )

        group_paths: List[str] = []
        for index, group in enumerate(groups, start=1):
            group_path = os.path.join(
                folder, f"{TEMP_PREFIX}group-{index:02d}-{base}"
            )
            problem = self._write_group(
                group,
                group_path,
                creation_moment,
                encoder,
                f"group {index} of {len(groups)}",
            )
            if problem is not None:
                return problem
            group_paths.append(group_path)
            scratch.append(group_path)

        list_path = os.path.join(folder, TEMP_PREFIX + "groups.txt")
        with open(list_path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("ffconcat version 1.0\n")
            for group_path in group_paths:
                # Forward slashes with an absolute drive letter are what the
                # demuxer reads on Windows; a backslash would be taken as an
                # escape.
                handle.write(f"file '{group_path.replace(os.sep, '/')}'\n")
        scratch.append(list_path)

        command = clip_normalizer.build_group_join_command(
            list_path, temporary_path, creation_moment, self._tool_path
        )
        outcome = self._run(command)
        if outcome.return_code != 0 or not self._has_content(temporary_path):
            return describe_tool_failure(
                outcome.return_code,
                outcome.output,
                doing=f"joining the {len(group_paths)} groups into the day's file",
            )
        return None

    def _write_group(
        self,
        group: Sequence["PreparedClip"],
        output_path: str,
        creation_moment: datetime.datetime,
        encoder,
        label: str,
    ) -> Optional[Failure]:
        """Encode one group of Clips to the one target format, or say why not.

        This is always the filter-level concat, never the demuxer list-merge, so
        a group of differently shaped Clips is safe by construction.

        Each Clip's own decode is handed in with it, so the builder never has to
        probe anything: it is told the length of the picture that Clip becomes in
        the day, and whether that Clip's sound is usable at all. That length is
        the conversion's own count over 30, so the sound is cut exactly where the
        written picture ends.
        """
        command = clip_normalizer.build_merge_command(
            [clip.path for clip in group],
            output_path,
            creation_moment,
            encoder=encoder,
            tool_path=self._tool_path,
            sounds=[clip.facts.sound_facts() for clip in group],
            shapes=[clip.facts.shape for clip in group],
        )
        outcome = self._run(command)
        if outcome.return_code != 0 or not self._has_content(output_path):
            return describe_tool_failure(
                outcome.return_code,
                outcome.output,
                # "the day" is already named by the sentence that wraps this
                # cause, so repeating it as a detail would only add noise.
                doing="" if label == "the day" else f"merging {label}",
            )
        return None

    def _clip_groups(
        self, clips: Sequence["PreparedClip"]
    ) -> List[List["PreparedClip"]]:
        """Split the Clips into groups bounded by the room the disk really has.

        A group never holds more than :data:`MERGE_GROUP_MAX_CLIPS` Clips, and
        never more than :data:`MERGE_GROUP_MAX_BYTES` of input — whichever limit
        comes first. The byte limit is additionally narrowed to what the drive
        can hold while the work happens: a long day on a nearly full disk is cut
        into more, smaller groups instead of failing halfway. A single Clip
        larger than the cap is its own group, because one Clip cannot be split,
        and a day that fits one group needs no second join at all.
        """
        cap = self._group_byte_cap()
        groups: List[List[PreparedClip]] = []
        current: List[PreparedClip] = []
        current_bytes = 0
        for clip in clips:
            size = self._size_of(clip.path) or 0
            too_many = len(current) >= MERGE_GROUP_MAX_CLIPS
            too_big = current_bytes + size > cap
            if current and (too_many or too_big):
                groups.append(current)
                current = []
                current_bytes = 0
            current.append(clip)
            current_bytes += size

        if current:
            groups.append(current)
        return groups

    def _group_byte_cap(self) -> int:
        """Return how many bytes of input one group may hold on this drive.

        The fixed cap is the ceiling. The drive's free space, less the floor the
        cleanup always keeps clear for recording, is the real limit: a group
        needs room for its own encoded output beside the input it reads. Keeping
        each group inside that room is what lets a long day finish on a drive
        that could not hold the whole day's scratch at once. A drive that cannot
        be read, or has less room than one Clip, falls back to the fixed cap, so
        the merge is never refused here — the disk gate has already decided
        whether the run may start.
        """
        try:
            available = self._free_space_bytes(self._day_folder)
        except OSError:
            return MERGE_GROUP_MAX_BYTES
        usable = available - self._disk_rule.floor_bytes()
        if usable <= 0:
            return MERGE_GROUP_MAX_BYTES
        # Half the usable room: one group produces an output of roughly its own
        # size, so the input that fits is half of what is free.
        allowed = usable // 2
        if allowed < MERGE_GROUP_MIN_BYTES:
            return MERGE_GROUP_MAX_BYTES
        return min(MERGE_GROUP_MAX_BYTES, allowed)

    def _verify_merge(
        self, output_path: str, expected_pictures: int, groups: int
    ) -> Optional[Failure]:
        """Return why the output is not good, in plain words, or None.

        Two numbers decide, and both are measured by decoding.

        The picture count is compared with the Clips' own counts through the same
        conversion, exactly: the join copies contents instead of encoding them
        again, so a difference of one picture is one picture really lost or
        gained, never rounding. There is no allowance, because there is no benign
        direction.

        The length is not measured against the Clips any more. Every Clip's sound
        is cut at its pictures, so a day's length *is* its pictures' length; what
        the file may add is the encoder's own tail, at most one sound frame per
        group joined. That figure is derived from the picture count that was just
        checked, so the two can never disagree.

        The plain sentence says what came out wrong, never a status: this check
        has no tool status to show, so its detail carries the numbers a fixer
        compares.
        """
        actual = self._decoded_facts(output_path)
        if actual is None:
            return Failure(
                plain="the day file could not be read back to check its pictures",
                detail=(
                    f"the Clips it was built from have {expected_pictures} pictures"
                ),
                names_expected=True,
            )

        if actual.frame_count != expected_pictures:
            return Failure(
                plain=(
                    "the day file does not hold the pictures its Clips did, so it "
                    "is not a complete copy of the day"
                ),
                detail=(
                    f"the day file has {actual.frame_count} pictures where the "
                    f"Clips it was built from have {expected_pictures}"
                ),
                names_expected=True,
            )

        file_length = self._sound_end(output_path)
        if file_length is None:
            # No sound came out of the day file, so its pictures alone are its
            # length and the count has already answered for them.
            return None

        picture_length = actual.frame_count / clip_normalizer.TARGET_FRAME_RATE
        allowed = SOUND_FRAME_SECONDS * groups
        excess = file_length - picture_length
        if excess > allowed + SOUND_END_FLAG_SECONDS:
            return Failure(
                plain=(
                    "the day file came out the wrong length, so it is not a "
                    "complete copy of the day"
                ),
                detail=(
                    f"the day file is {file_length:.2f} seconds long where its "
                    f"pictures are {picture_length:.2f}"
                ),
                names_expected=True,
            )
        if excess > allowed:
            # Accepted, and said once, because a number this close to the
            # physical bound is worth knowing about and not worth throwing a day
            # away over.
            logger.info(
                f"'{os.path.basename(output_path)}' ends "
                f"{(excess - allowed) * 1000:.1f} ms past its pictures' length "
                f"beyond one sound frame per group; within the accepted limit."
            )
        return None

    def _sound_end(self, path: str) -> Optional[float]:
        """Return where *path*'s sound ends, or ``None`` when it holds none.

        A file's length follows its longest stream, and after the cut the sound is
        that stream: it is padded up to the pictures and cut there, so it can
        never end before them. This is therefore the day file's own length, and
        the number the length check compares with the pictures' length.

        It is deliberately not the picture decode's own progress end time: that
        figure is the last picture's display end, which is the picture length plus
        one frame period, and it is not the file's length at all.
        """
        outcome = self._run(build_sound_facts_command(self._tool_path, path))
        reading = parse_sound_reading(outcome.output, outcome.return_code)
        if reading.seconds <= 0.0:
            return None
        return reading.seconds

    def _recycle_originals(
        self, clips: Sequence["PreparedClip"]
    ) -> Tuple[List[str], List[str]]:
        """Recycle every Original, and say which went and which stayed.

        Recycling is the last irreversible step of a successful merge, so it
        runs only after the output passed its check. It never hard-deletes and
        never stops early: one locked file must not keep the others from being
        disposed of, and the un-recycled file must stay readable for a hand run.

        The two lists are what the caller needs to tell the truth: every clip
        that really went to the bin must be recorded as recycled, and every clip
        that stayed must be named in the report. Reporting "nothing was
        recycled" when some were would be a lie a later hand run cannot undo.
        """
        recycled: List[str] = []
        remaining: List[str] = []
        for clip in clips:
            relative = self._relative(clip.path)
            try:
                self._recycle(clip.path)
                recycled.append(relative)
            except Exception as error:
                remaining.append(f"{relative} ({error})")
        return recycled, remaining

    def _fail_merge(
        self,
        person_name: str,
        clips: Sequence["PreparedClip"],
        final_path: str,
        problem: Failure,
        expected_pictures: Optional[int] = None,
    ) -> PersonResult:
        """Report a failed merge and leave every Original and scratch piece.

        The sentence leads with what went wrong in plain words, because that is
        what a human acts on. The pictures the Clips should have contributed and
        the tool's own status and words follow inside a labelled detail, so the
        diagnosis is never lost and never becomes the headline.

        The note line is retryable, because a failed merge is exactly the state a
        hand run must recover. The note gets the plain sentence too, so a human
        who opens the folder reads the same wording as the console.
        """
        where = os.path.basename(final_path) if final_path else "the day's file"
        parts = [problem.detail] if problem.detail else []
        if expected_pictures is not None and not problem.names_expected:
            parts.append(
                f"the Clips it was built from have {expected_pictures} pictures"
            )
        detail = "; ".join(parts)
        plain = f"merging {where} failed: {problem.plain}"
        sentence = say_plainly(plain, detail)
        message = (
            f"{sentence}. The {len(clips)} Original(s) and the scratch pieces "
            f"were kept, and nothing was retried automatically"
        )
        if final_path:
            # The note's own line already names the file, so its detail does not
            # repeat the name: it says the cause, then the diagnosis. The summary
            # wraps this detail in brackets of its own, which is why it uses the
            # flat form and never doubles them.
            self._note.append_once(
                NoteRecord(
                    NOTE_SKIPPED,
                    path=self._relative(final_path),
                    detail=say_plainly_flat(problem.plain, detail),
                )
            )
        logger.error(f"{person_name}: {message}")
        return PersonResult.failed(person_name, message)

    def _remove_scratch(self, scratch: Sequence[str]) -> None:
        """Hard-delete this run's own groups and list after a successful merge.

        These are the only files the merge deletes. They were never a record of
        anything; every Original went to the recycle bin instead.
        """
        for path in scratch:
            self._remove_quietly(path)

    def _discover(self) -> DayLayout:
        """Read the Day Folder and sort what is inside it into safe groups."""
        day = recording_day_from_folder_name(os.path.basename(self._day_folder))
        if day is None:
            raise OSError(
                f"'{os.path.basename(self._day_folder)}' does not end in a date, "
                f"so it is not a Day Folder"
            )

        people: List[str] = []
        screen_clips: List[str] = []
        with os.scandir(self._day_folder) as entries:
            for entry in sorted(entries, key=lambda item: item.name.casefold()):
                if entry.name == DAY_NOTE_NAME or entry.name.startswith(TEMP_PREFIX):
                    continue
                if entry.is_dir():
                    people.append(entry.name)
                elif entry.is_file() and is_clip_file_name(entry.name):
                    screen_clips.append(entry.path)

        clips: Dict[str, Tuple[ClipFile, ...]] = {}
        strays: List[str] = []
        for person in people:
            folder = day_folders.person_folder_path(self._day_folder, person)
            found: List[ClipFile] = []
            with os.scandir(folder) as entries:
                for entry in sorted(entries, key=lambda item: item.name.casefold()):
                    if entry.name == DAY_NOTE_NAME or entry.name.startswith(TEMP_PREFIX):
                        continue
                    if not entry.is_file():
                        continue
                    name = parse_clip_name(entry.name)
                    if name is None:
                        strays.append(entry.path)
                        continue
                    found.append(ClipFile(path=entry.path, name=name))
            found.sort(key=lambda clip: clip_moment(clip.name))
            clips[person] = tuple(found)

        return DayLayout(
            day=day,
            people=tuple(people),
            clips=clips,
            screen_clips=tuple(screen_clips),
            strays=tuple(strays),
        )

    def _has_pending_work(self, layout: DayLayout) -> bool:
        """Return True when any person's Clip is not yet in the note."""
        for person in layout.people:
            for clip in layout.clips.get(person, ()):
                if not self._is_handled(clip.path):
                    return True
        return False

    def _report_strays(self, layout: DayLayout) -> None:
        """Name the files inside Person Folders whose names are not Clips."""
        for path in layout.strays:
            relative = self._relative(path)
            self._note.append_once(
                NoteRecord(
                    NOTE_UNREADABLE,
                    path=relative,
                    detail="the name fits no Clip shape, so it was left untouched",
                )
            )
            logger.warning(
                f"'{relative}' is not a Clip name; it was left untouched."
            )

    # ------------------------------------------------------------------
    # Still-growing files
    # ------------------------------------------------------------------

    def _scan_growth(self, layout: DayLayout) -> GrowthScan:
        """Read every file's size twice and split the ones that changed.

        This is the whole recording guard. No process is scanned for: a name in
        a command line proves nothing on another machine, while a size that
        moves between two reads is the file itself saying a recorder is writing.
        """
        files = [path for path in self._all_files() if not self._is_bookkeeping(path)]
        if not files:
            return GrowthScan()

        before = {path: self._size_of(path) for path in files}
        self._sleep(self._growth_check_seconds)

        person_folders = {
            day_folders.person_folder_path(self._day_folder, person).casefold()
            for person in layout.people
        }
        waiting: List[str] = []
        blocking: List[str] = []
        for path, old_size in before.items():
            new_size = self._size_of(path)
            if old_size is None or new_size is None or new_size == old_size:
                self._settled.add(path.casefold())
                continue
            parent = os.path.dirname(path).casefold()
            if parent in person_folders and is_clip_file_name(os.path.basename(path)):
                waiting.append(path)
            else:
                blocking.append(path)
        return GrowthScan(waiting=tuple(waiting), blocking=tuple(blocking))

    def _wait_until_stable(self, paths: Sequence[str]) -> WaitOutcome:
        """Wait, bounded, for every file in *paths* to stop growing.

        A recorder closes its Clip on its own; waiting is the only thing that
        lets a person still recording be handled without ever interrupting them.
        The size is read, the poll gap is slept, and the size is read again; the
        wait ends at the first pair that matches. The cap is what keeps a person
        who streams for hours from holding the run forever: when it is reached
        the run stops and the day stays unfinished.

        Only files the front guard already caught growing are passed in, so a
        settled day never pays for this wait at all.
        """
        sizes = {path: self._size_of(path) for path in paths}
        started = self._clock()
        self._sleep(self._wait_poll_seconds)
        growing = self._growing(sizes)

        if not growing:
            return WaitOutcome(stable=True)

        while growing:
            if self._clock() - started >= self._max_wait_seconds:
                return WaitOutcome(stable=False, growing=tuple(growing))
            logger.info(
                f"Still growing after {int(self._clock() - started)} seconds: "
                f"{', '.join(self._relative(path) for path in growing)}."
            )
            self._sleep(self._wait_poll_seconds)
            growing = self._growing(sizes)

        return WaitOutcome(stable=True)

    def _growing(self, sizes: Dict[str, Optional[int]]) -> List[str]:
        """Read every file again, remember its size, and return the grown ones.

        A file that vanished between reads is not growing; it is gone, and the
        later steps will report it rather than wait for it.
        """
        grown: List[str] = []
        for path, old_size in sizes.items():
            new_size = self._size_of(path)
            if new_size is None:
                continue
            if new_size != old_size:
                grown.append(path)
            sizes[path] = new_size
        return grown

    # ------------------------------------------------------------------
    # Leftovers
    # ------------------------------------------------------------------

    def _sweep_leftovers(self) -> None:
        """Remove this program's own temporary files left by a dead run.

        Only files older than an hour are removed: a younger one may belong to a
        second cleanup run that is working right now, and deleting a file
        another process is writing would be the one mistake this program exists
        to avoid.
        """
        now = self._wall_clock().timestamp()
        for path in self._all_files():
            name = os.path.basename(path)
            if not name.startswith(TEMP_PREFIX):
                continue
            try:
                age = now - os.path.getmtime(path)
            except OSError:
                continue
            if age < STALE_TEMP_SECONDS:
                continue
            self._remove_quietly(path)
            logger.info(f"Removed the leftover temporary file '{self._relative(path)}'.")

    def _all_files(self) -> List[str]:
        """Return every file inside the Day Folder, at any depth."""
        files: List[str] = []
        for root, _folders, names in os.walk(self._day_folder):
            for name in names:
                files.append(os.path.join(root, name))
        return files

    @staticmethod
    def _is_bookkeeping(path: str) -> bool:
        """Return True for the note and for this program's own scratch files."""
        name = os.path.basename(path)
        return name == DAY_NOTE_NAME or name.startswith(TEMP_PREFIX)

    # ------------------------------------------------------------------
    # The summary
    # ------------------------------------------------------------------

    def _summarise(
        self,
        layout: DayLayout,
        complete: bool,
        problem: str = "",
        unfinished: Sequence[str] = (),
    ) -> DaySummary:
        """Return the day's numbers and the reasons behind them, from the note.

        Everything is read back from the note, so the summary describes the whole
        day across however many runs it took: that is what makes a resumed run's
        report truthful instead of a count of only its own work. The reminder is
        added here rather than at each refusal site, so every summary the run
        produces — a finished day, a refused one, one stopped mid-run — carries it
        whenever this run found the drive tight.

        *problem* is the run's own stopping reason, kept apart from the skip list
        because it is about the run rather than about one file: a day refused for
        disk room skips nothing, yet still has to say why it stopped. *unfinished*
        names each person whose step failed and is passed through unchanged.
        """
        note = self._note
        skips = list(self._skip_details(note))
        skipped = note.count(NOTE_SKIPPED) if note else 0

        return DaySummary(
            day=layout.day,
            people=len(layout.people),
            fixed=note.count(NOTE_FIXED) if note else 0,
            merged=note.count(NOTE_MERGED) if note else 0,
            recycled=note.count(NOTE_RECYCLED) if note else 0,
            skipped=skipped,
            screen_clips=len(layout.screen_clips),
            complete=complete,
            reminder=EMPTY_RECYCLE_BIN_REMINDER if self._space_was_tight else "",
            skips=tuple(skips),
            left_behind=self._left_behind(layout),
            people_finished=self._people_finished(layout),
            stopped="" if complete else problem,
            unfinished=tuple(unfinished),
        )

    def _skip_details(self, note: Optional[DayNote]) -> List[str]:
        """Return one sentence per skipped file, quoted from the note's own line.

        A skipped line's own detail is the reason a human needs, so it is quoted
        rather than summarised: "the day file has 1209 pictures where the Clips it
        was built from have 1202" tells someone what to look at, while "picture
        check failed" does not. The count beside it is the note's count, so the
        two can never disagree.
        """
        if note is None:
            return []
        details: List[str] = []
        for record in note.records(NOTE_SKIPPED):
            if record.path:
                details.append(f"{record.path} ({record.detail})")
            elif record.detail:
                details.append(record.detail)
        return details

    def _left_behind(self, layout: DayLayout) -> Tuple[str, ...]:
        """Return every file this day still leaves on disk, with the reason.

        The list is built by walking what is actually there, not by trusting a
        count: anything the note does not mark done is still a file a human may
        trip over, and that is exactly what the report must name. Three things
        are deliberately absent:

        * the note itself and this program's own scratch, which are not records;
        * a screen Clip or nameless Clip at the top level, which is not the
          cleanup's to report one by one — the summary has one count line for
          those instead;
        * a file the note marks FIXED, MERGED, or RECYCLED, because it was
          disposed of.

        The reason comes from the note's own SKIPPED or UNREADABLE line when it
        has one, so a failed merge says why; otherwise the file simply did not
        finish, and the sentence says that.
        """
        reasons: Dict[str, str] = {}
        if self._note is not None:
            for kind in (NOTE_SKIPPED, NOTE_UNREADABLE):
                for record in self._note.records(kind):
                    if record.path and record.path.casefold() not in reasons:
                        reasons[record.path.casefold()] = (
                            record.detail or "left untouched"
                        )

        handled = self._note.handled_paths() if self._note else set()
        screen = {
            os.path.abspath(path).casefold() for path in layout.screen_clips
        }
        items: List[str] = []
        for path in sorted(self._all_files(), key=str.casefold):
            if self._is_bookkeeping(path):
                continue
            absolute = os.path.abspath(path)
            if absolute.casefold() in screen:
                continue
            relative = self._relative(path)
            if relative.casefold() in handled:
                continue
            reason = reasons.get(
                relative.casefold(), "not finished by this run, so it was left as it was"
            )
            items.append(f"{relative} - {reason}")
        return tuple(items)

    def _people_finished(self, layout: DayLayout) -> int:
        """Return how many Person Folders have no Clip still waiting."""
        finished = 0
        for person in layout.people:
            waiting = [
                clip
                for clip in layout.clips.get(person, ())
                if not self._is_handled(clip.path)
            ]
            if not waiting:
                finished += 1
        return finished

    def _write_summary_block(self, summary: DaySummary) -> None:
        """Put the day's summary block into the note, one sentence per line.

        The first line is the machine-readable ``key=value`` payload, so a script
        can read the counts without parsing prose; the lines under it are the same
        sentences the hand run prints. The stale block, if one is left from an
        earlier run, is replaced in the same atomic rewrite, so a resumed day can
        never end with two summaries in its history.
        """
        records = [NoteRecord(NOTE_SUMMARY, detail=summary.payload())]
        records += [
            NoteRecord(NOTE_SUMMARY, detail=line)
            for line in summary.report_lines()
        ]
        self._note.set_summary(records)

    def _unfinished_lines(self, left: Sequence[PersonResult]) -> Tuple[str, ...]:
        """Return one sentence per person this run left unfinished, with its reason.

        The sentence leads with the person's name and then quotes the step's own
        reason, so a human can act on it without reading the log. Nothing is
        summarised: the reason a step gave is the thing a person needs.
        """
        return tuple(f"{result.person}: {result.reason}" for result in left)

    def _unfinished_reason(self, left: Sequence[PersonResult]) -> str:
        """Return the run's one-line reason for stopping with people left over.

        A day stopped by a failure is not a refusal: every person got their turn
        and only these could not be finished. One person is named outright,
        because a single name is the most useful thing a human can read; several
        are counted, and the list below the line carries their names and reasons.
        """
        if len(left) == 1:
            return f"{left[0].person} was left unfinished"
        return f"{len(left)} people were left unfinished"

    def _stopped(
        self,
        layout: DayLayout,
        reason: str,
        messages: Sequence[str],
        problem: str = "",
        unfinished: Sequence[str] = (),
    ) -> DayResult:
        """Return a stopped run's result, and report in the note when work was done.

        A run that changed nothing leaves the folder exactly as it was, so its
        summary appears on the console and in the log only. A run that did change
        something writes its summary block too, with the pass-or-fail line saying
        the day is unfinished: that block, sitting in the folder without a
        ``COMPLETE`` line, is the one in-folder hint a human will trip over.

        *unfinished* carries the sentence for every person whose step failed, so
        the summary block names them beside the files left behind.
        """
        summary = self._summarise(
            layout,
            complete=False,
            problem=problem or reason,
            unfinished=unfinished,
        )
        if self._note is not None and self._note.record_count > self._note_start_count:
            self._write_summary_block(summary)
        return DayResult(
            exit_code=EXIT_STOPPED,
            summary=summary,
            messages=tuple(messages),
            reason=reason,
        )

    def _log_day_start(self, layout: DayLayout) -> None:
        """Write the few lines a human reads when a run starts.

        The screen-Clip count is *not* repeated here: the summary carries the one
        count line the ticket asks for, and a second count in the trail would
        start the drift the report is meant to end.
        """
        waiting = sum(
            1
            for person in layout.people
            for clip in layout.clips.get(person, ())
            if not self._is_handled(clip.path)
        )
        logger.info(
            f"Cleaning the Day Folder of {layout.day.isoformat()}: "
            f"{len(layout.people)} Person Folder(s), {waiting} Clip(s) to handle. "
            f"Screen Clips are never touched and are counted in the summary."
        )
        try:
            free = self._free_space_bytes(self._day_folder)
        except OSError as error:
            logger.warning(f"Free space could not be read: {error}")
            return
        logger.info(f"Free space on the day's drive: {free / 1024 ** 3:.1f} GiB.")

    # ------------------------------------------------------------------
    # Small helpers
    # ------------------------------------------------------------------

    def _is_handled(self, path: str) -> bool:
        """Return True when the note already names this file."""
        return self._relative(path).casefold() in self._note.handled_paths()

    def _relative(self, path: str) -> str:
        """Return *path* relative to the Day Folder, with forward slashes."""
        return os.path.relpath(path, self._day_folder).replace(os.sep, "/")

    def _note_silence_fill(self, path: str) -> None:
        """Record that *path*'s sound was replaced by silence, once.

        Both paths write this same record, so one helper owns its shape. It is
        built from the Clip's own decode, never inferred from the finished file,
        and it is written once so a retried run cannot grow the note.
        """
        self._note.append_once(
            NoteRecord(
                NOTE_SILENCE,
                path=self._relative(path),
                detail=SILENCE_FILL_NOTE,
            )
        )

    @staticmethod
    def _size_of(path: str) -> Optional[int]:
        """Return the file's size, or None when it cannot be read right now."""
        try:
            return os.path.getsize(path)
        except OSError:
            return None

    @staticmethod
    def _has_content(path: str) -> bool:
        """Return True when *path* exists and holds at least one byte."""
        try:
            return os.path.isfile(path) and os.path.getsize(path) > 0
        except OSError:
            return False

    @staticmethod
    def _remove_quietly(path: str) -> None:
        """Remove *path* if it is there; a missing file is not an error."""
        try:
            if os.path.isfile(path):
                os.remove(path)
        except OSError as error:
            logger.debug(f"Could not remove '{path}': {error}")
