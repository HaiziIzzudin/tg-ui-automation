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

A finished day does not stay in the Person Folder. The day file is built and
verified under the temporary name inside that folder (P1), moved to the top of
the Day Folder of its Recording Day under the exact name it already has (P2),
opened and decoded again where it now sits under the same check it just passed
(P3), and only then recorded (P4). The day-file record names the top-level file
and is a done mark: a later run neither builds, promotes nor recycles that
person again. Only after that proof does anything leave the folder — the
Original Clips go to the Windows recycle bin one by one (P5), and the folder
itself follows only when nothing is left inside it (P6). A name that is taken is
never solved by a rename and never overwritten: before anything is built the
name is looked for, and a file in the way that the note does not name stops the
day where it stands, with every Original whole.

What it deliberately does not do: it never scans for processes (a name in a
command line proves nothing and breaks when a copy is renamed), it never
invents a name for a file that fits neither Clip shape, and it never touches a
screen Clip or a nameless Clip at the Day Folder's top level.

A finished day is the day file at the top of its Day Folder: a file directly
inside that folder, in the one Clip shape the program already reads, and named by
the day note's own record for it (``FIXED`` for a one-Clip day, ``MERGED`` for a
several-Clip day) written with the file's name and no folder in front of it. A
file that merely looks like a day file is not one until the note says so, so the
four kinds of top-level file are told apart mechanically: the note and this
program's own scratch are bookkeeping and count as nothing; a Clip-shaped name
with no person part is a screen Clip, never touched and counted as one; a
Clip-shaped name with a person part the note names is that person's finished day;
and a Clip-shaped name with a person part the note does not name is a file this
run did not write — never touched, never trusted as done, and it blocks a second
day file for that person until a human moves it away. The people count is the
Person Folders still present plus the day files already at the top, so a day
cleaned twice still reports every person it had.

A person's several Clips become exactly one file for the day. Each Clip is
written by its own tool run into a copy in the one target format, and the
verified copies are joined by the copying join, so a day whose stream changed
mid-day still ends uniform. Every Clip's sound is padded up to its pictures and
cut there, so each Clip ends where its pictures end and a Clip's overrun can
never stretch the day. Copies are batched into groups first (at most 4 GiB of
input and at most 20 copies per group), and the groups, which now match by
construction, are joined by the same copying join, each starting where the
previous one ended. One run per Clip is what keeps the tool from stalling: the
old multi-input filter graph was measured to hang on every pair of real Clips.
The day's file is written under the temporary name and decoded: its picture count
must be exactly the sum of the copies' own measured counts
through the same 30-frames-a-second conversion the day was written with, and its
length must be its pictures' length plus at most one sound frame per group
joined. Only then do the Originals go to the recycle bin and the file take its
real name.

A damaged Clip is healed, never refused, and only inside a Person Folder. Each
waiting Clip gets one ordinary health read with the damage detector armed; a
healthy Clip stops there and costs nothing extra. A damaged one is read again
with the error-skipping flags (which says whether it opens at all), then cut into
self-indexed pieces that are each judged on their own; a piece with a clean
picture and rotten sound enters with silence built at its own length, a piece
that fails its check twice is dropped whole and its seconds become Missing Time,
and a Clip nothing can be read from is dropped whole and left exactly where it
lies. The day's path then follows the number of admitted units, never the number
of Original Clips: one unit takes the one-Clip path, two or more the merge path,
and none gives up without writing a day file. Every rung may run once per Clip,
every fault is a fact to log rather than a crash, and the ladder's own scratch
carries the temporary prefix and is deleted when the step ends whatever the
ending.

Three counts keep a run finite. A run walks each Person Folder once and never
re-enters it, so no ladder can restart itself. One Clip's ladder is at most
seven steps — every rung once, with the tolerant read once more after a rebuild
— and its counter refuses an eighth. One person's day is built at most twice:
when the first build fails a check it is rebuilt once from the same admitted
pieces, and the second result decides. The day is given up — no day file under
its real name, no done mark, every Original where it lies, the reason in the
note — when nothing was admitted, when less than half of what was recorded
survived, or when the second build fails too. An empty day file is never
written, because it would look like a success and recycle the day's Originals.
A fault outside the ladder — an index tool that stopped answering, a person
refused for room, a name in the way — ends a day with the same footprint and
changes none of these counts.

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
import glob
import hashlib
import json
import logging
import functools
import os
import re
import shutil
import subprocess
import stat as stat_module
import time
import uuid
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from . import bounded_capture
from . import clip_names
from . import clip_normalizer
from . import config
from . import day_folders
from . import index_rebuild
from . import streams_config
from . import tool_outcome
from . import tool_watchdog
from .day_folders import (
    IDENTITY_CSV_NAME,
    PROMOTION_LEDGER_NAME,
    RECOVERY_LEDGER_NAME,
    recording_day_from_folder_name,
)
from .file_safety import (
    directory_is_case_sensitive,
    exact_path_key,
    file_content_identity,
    identity_matches,
    is_reparse_point,
    names_alias,
)

logger = logging.getLogger(__name__)


def _recording_exclusion():
    """Load the Windows-only recording guard only when a mutation needs it."""
    from . import recording_exclusion

    return recording_exclusion

# The note that makes a re-run cheap. It sits at the Day Folder's top level, so
# every Person Folder stays clean enough to be the signal "this person's day is
# finished".
DAY_NOTE_NAME = "cleanup-day.txt"

# Durable recovery records live beside the day note; the shared recovery
# ledger module owns their exact schema and validation.
# Every file this module writes under a temporary name starts with this, so a
# resumed run can tell its own leftovers from a record.
TEMP_PREFIX = ".daycleanup-tmp-"
# The scratch file the write check creates and removes. It carries the temp
# prefix so a crash during the check cannot leave an unrecognisable file.
WRITE_PROBE_NAME = TEMP_PREFIX + "write-check.txt"
# The one existing SKIPPED detail that means "kept on purpose" under the
# Android keep-Originals mode.  It is not a new note kind; the summary and the
# handled-path rules recognise this exact sentence so a rerun stays complete.
KEPT_INTENTIONALLY_DETAIL = (
    "kept on purpose: the cleanup is set to keep Originals and Person Folders "
    "in place"
)
ADOPTED_ORIGINALS_KEPT_DETAIL = (
    "left in place because adopting the untracked day file does not prove "
    "which physical Clips built it"
)
_KEPT_DETAILS = (KEPT_INTENTIONALLY_DETAIL, ADOPTED_ORIGINALS_KEPT_DETAIL)

# Moving the finished day file up to the top can meet a file that another
# program holds open for a moment - a virus scanner reading the new file, a
# folder indexer, the recycle helper. Windows refuses the move for as long as
# that handle lives, so the move is tried a few times before the day is called
# unfinished. A program that never lets go is a machine fault, and the run says
# so; a moment of holding is simply waited out.
PROMOTE_ATTEMPTS = 4
PROMOTE_RETRY_SECONDS = 0.5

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

# How much longer than its own picture a Clip's header may declare and still be
# called "the recorder stopped here" rather than a length that drifts: one second,
# which is the container's own rounding at the tail of a recording. A Fixed Copy's
# picture time is judged by the checks module's own band, not by this figure.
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

# The picture bands live in ``cleanup_checks`` alone (``PICTURE_TOLERANCE`` and
# ``RETIMED_PICTURE_TOLERANCE``): a count compared with a count is a check, and a
# check has one owner. Nothing here restates them.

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

# How the note declares the sound a damaged Clip's day carries in place of sound
# that would not decode. This is the sound rescue's own record: the silence is
# built at the picture's own length and the rotten bytes are never read, which is
# why the sentence says where the sound came from rather than what was done to it.
BUILT_SILENCE_NOTE = (
    "its sound would not decode, so the day file carries built silence in its place"
)

# How the note names a Clip that holds nothing that was ever recorded. One plain
# sentence, in the same voice as the other per-file details, and one place only.
# It names no day and no day file, because such a Clip is left out of a day that
# may never be built at all: it is simply left out, and nothing is missing.
EMPTY_CLIP_NOTE = (
    "nothing was ever recorded in this Clip, so it was left out, and nothing is "
    "missing because of it"
)

# Windows picture-first notes. The pictureless note is written when complete
# selected-media evidence proves an MP4 holds only sound and no recoverable
# picture: the Clip is broken, left out of the day, and its Original is sent to
# the recycle bin like empty and stub Clips. The stub note is a report only,
# never a done mark: every later run proves a remaining stub again.
PICTURELESS_CLIP_NOTE = (
    "this Clip holds only sound and no picture, so it is broken and was left "
    "out; its Original goes to the recycle bin with the day's other Clips"
)
STUB_CLIP_NOTE = (
    "this Clip is a proved payload-free broken stub, so it was left out and "
    "nothing is missing because of it"
)

# A payload-free stub may be at most this many bytes: the complete bounded read
# the stub proof requires. Bigger files are never proved stubs.
STUB_MAX_BYTES = 4096

# The tool words accepted as a completed no-media refusal for an unchanged
# zero-byte file, and as a completed corrupt-container/premature-EOF refusal for
# a nonzero metadata-only stub. Size or an EOF string alone never qualifies:
# the structural proof below must also accept every byte.
ZERO_STUB_REFUSAL_MARKERS = (
    "no such file",
    "cannot open",
    "could not open",
    "failed to open",
    "error opening input",
    "moov atom",
    "no moov",
    "invalid data",
    "unrecognized file format",
    "matches no streams",
    "does not contain any stream",
    "header missing",
    "no header",
    "corrupt",
    "end of file",
    "premature",
    "truncated",
)
NONZERO_STUB_REFUSAL_MARKERS = (
    "moov atom",
    "no moov",
    "invalid data",
    "unrecognized file format",
    "header missing",
    "no header",
    "corrupt",
    "end of file",
    "premature",
    "truncated",
)

# Recorder MP4 metadata boxes that can appear in an empty or incomplete header.
# Sample/fragment boxes are deliberately absent, and explicitly refused, so a
# file that could carry media payload can never be proved a payload-free stub.
_MP4_TOP_METADATA_BOXES = frozenset(
    {b"ftyp", b"moov", b"free", b"skip", b"wide"}
)
_MP4_METADATA_BOXES = _MP4_TOP_METADATA_BOXES | frozenset(
    {
        b"mvhd",
        b"tkhd",
        b"mdhd",
        b"hdlr",
        b"vmhd",
        b"smhd",
        b"hmhd",
        b"nmhd",
        b"dinf",
        b"dref",
        b"url ",
        b"urn ",
        b"stbl",
        b"stsd",
        b"stts",
        b"ctts",
        b"stsc",
        b"stsz",
        b"stz2",
        b"stco",
        b"co64",
        b"stss",
        b"sdtp",
        b"sgpd",
        b"sbgp",
        b"elst",
        b"edts",
        b"trak",
        b"mdia",
        b"minf",
        b"mvex",
        b"mehd",
        b"trex",
        b"udta",
        b"meta",
        b"ilst",
        b"iods",
        b"pasp",
        b"colr",
        b"avcC",
        b"hvcC",
        b"esds",
        b"btrt",
        b"clip",
        b"crgn",
        b"tref",
        b"trgr",
        b"sinf",
        b"frma",
        b"schm",
        b"schi",
        b"tenc",
        b"kind",
        b"data",
    }
)
_MP4_FORBIDDEN_PAYLOAD_BOXES = frozenset(
    {
        b"mdat",
        b"moof",
        b"traf",
        b"tfhd",
        b"tfdt",
        b"trun",
        b"mfhd",
        b"sidx",
        b"styp",
        b"mfra",
        b"tfra",
        b"mdat",
    }
)

# How the note declares the picture a rescued Clip's day carries in place of a
# picture that could never be kept. It mirrors the built-silence sentence: the
# black picture is built at the kept sound's own length. It is written only when
# a day file is really built, so "the day file" always exists when it is read.
BLACK_PICTURE_NOTE = (
    "no picture was ever recorded in this Clip, so the day file carries a black "
    "picture in its place"
)

# The Empty Clip test, in two halves. A Clip holds nothing only when its picture
# shows nothing **and** its sound is silence:
#
#   * the picture holds nothing when no picture stream is there at all, or when
#     at least this share of its own length is black and the picture never
#     changed from its first frame;
#   * the sound holds nothing when no sound stream is there at all, or when the
#     loudest moment of it is at or below this level.
#
# Both figures were measured on the example day: the nine stubs are 99.7 % black
# and peak at -91.0 dB, and the silent tail has no picture and peaks at -91.0 dB.
# A real Clip's black tail (3.8 s of 40.7 s) and its peak (-51.1 dB) are nowhere
# near either bound, which is what keeps real material in the day file.
EMPTY_PICTURE_BLACK_SHARE = 0.95
EMPTY_SOUND_PEAK_DB = -80.0
# How late a freeze may begin and still count as "from the first frame". This is
# measurement slop, not a content rule: the detectors report real seconds.
EMPTY_FREEZE_START_SECONDS = 0.5
# The shortest black stretch and freeze worth reporting, so one black frame
# between two pictures is never read as a black picture.
EMPTY_DETECT_SECONDS = 0.1

# The two answers of the `empty-clips` switch, owned by ``config``: `drop` is the
# live behaviour, and `keep` is what every day did before this release (such Clips
# ride into the day file as units). The words are imported, never restated, so a
# setting has one owner.
EMPTY_CLIPS_DROP = config.EMPTY_CLIPS_DROP
EMPTY_CLIPS_KEEP = config.EMPTY_CLIPS_KEEP

# The two answers of the `pictureless-day-file` switch, for a day whose Clips
# hold no picture at all: `black` (the live answer) builds a black picture under
# the real sound, and `sound-only` delivers a file with sound and no picture.
PICTURELESS_BLACK = config.PICTURELESS_BLACK
PICTURELESS_SOUND_ONLY = config.PICTURELESS_SOUND_ONLY

# The two answers of the `stray-day-file` switch. `adopt` is the live behaviour:
# a file at the top the note does not name is proved against the Clips still in
# the Person Folder and, when it passes, recorded as the day. `park-and-rebuild`
# moves it aside as this program's own scratch and builds the day again from the
# Originals.
STRAY_DAY_FILE_ADOPT = config.STRAY_DAY_FILE_ADOPT
STRAY_DAY_FILE_PARK = config.STRAY_DAY_FILE_PARK

# The two answers of the `leftover-originals` switch. `finish` is the live
# behaviour: Clips left in a Person Folder after the note recorded the day file
# are proved against that file and, when they add up to it, recycled with the
# emptied folder disposed of. `report-only` is what every earlier release did:
# report that the day file is already at the top and touch nothing.
LEFTOVER_ORIGINALS_FINISH = config.LEFTOVER_ORIGINALS_FINISH
LEFTOVER_ORIGINALS_REPORT = config.LEFTOVER_ORIGINALS_REPORT

# The one filter chain the picture-content read runs. Two detectors in one pass,
# because both answers are about the same decoded picture: `blackdetect` reports
# every black stretch, and `freezedetect` reports whether the picture ever
# changed. Their thresholds are stated, never taken from the tool's defaults.
PICTURE_CONTENT_FILTER = (
    f"blackdetect=d={EMPTY_DETECT_SECONDS}:pix_th=0.10,"
    f"freezedetect=n=-60dB:d={EMPTY_DETECT_SECONDS}"
)

# The note's record kinds, exactly as the shared design names them.
NOTE_FIXED = "FIXED"
NOTE_MERGED = "MERGED"
NOTE_RECYCLED = "RECYCLED"
NOTE_SKIPPED = "SKIPPED"
NOTE_UNREADABLE = "UNREADABLE"
NOTE_SILENCE = "SILENCE"
# The Picture Rescue line, mirroring SILENCE: a Clip with real sound and no
# picture that could be kept, whose day file carries a black picture in its
# place. Not a done mark, so a later run may see the Clip again.
NOTE_BLACK = "BLACK"
# The sentence a run says about a person's folder — one of the three endings of
# section 3.6, or the one a second batch of Clips gets. It is written once, and it
# is deliberately not a done mark: the day file's own FIXED or MERGED line is the
# mark that stops a later run, and a sentence about where the folder went must
# never be what decides whether a day is finished.
NOTE_PROMOTED = "PROMOTED"
NOTE_SUMMARY = "SUMMARY"
NOTE_COMPLETE = "COMPLETE"

# The three kinds a healed Clip is marked with. They are written in this release
# and read back by it, because a kind the note reader does not know makes the
# whole note unreadable by design. REBUILT is the index-rebuild rung's mark: this
# release reads it from the start, so a note a later release writes is never
# refused by this one.
NOTE_REBUILT = "REBUILT"
NOTE_SALVAGED = "SALVAGED"
NOTE_LOST = "LOST"
# A Clip that holds nothing that was ever recorded. It is settled at the health
# read — there is nothing in it to heal — so this mark is written in the run that
# read it, whether or not that run then manages to build the day file, and read
# back by this same release.
NOTE_EMPTY = "EMPTY"
# The one bookkeeping kind: it says a machine fault stopped the work before
# anything was decided, so a later run may try again, without limit. It is
# written and read in this same release, because a kind the note reader does not
# know makes the whole note unreadable by design.
NOTE_ATTEMPT = "ATTEMPT"
# Windows picture-first outcomes. PICTURELESS is a conclusive verdict that a
# Clip has real sound or other payload but no recoverable picture: it is omitted
# from any day file and its Original is protected. STUB is a report that a file
# was proved payload-free; it is deliberately not a done mark, so a later run
# re-proves any stub that is still on disk.
NOTE_PICTURELESS = "PICTURELESS"
NOTE_STUB = "STUB"

NOTE_KINDS = (
    NOTE_FIXED,
    NOTE_MERGED,
    NOTE_RECYCLED,
    NOTE_SKIPPED,
    NOTE_UNREADABLE,
    NOTE_SILENCE,
    NOTE_BLACK,
    NOTE_PROMOTED,
    NOTE_SUMMARY,
    NOTE_COMPLETE,
    NOTE_REBUILT,
    NOTE_SALVAGED,
    NOTE_LOST,
    NOTE_EMPTY,
    NOTE_ATTEMPT,
    NOTE_PICTURELESS,
    NOTE_STUB,
)

# The record kinds that mean "this file is finished, do not touch it again".
#
# Only the files a run actually produced or safely disposed of count. A SKIPPED
# or UNREADABLE line is a report, not a done mark: the file it names is still
# exactly as it was, so a later run must be free to try again (a hand run is the
# only recovery there is). Those lines are written once, so retrying does not
# grow the note.
#
# The healing marks are done marks too, and for the same reason: a Clip the
# ladder has finished with is never healed again, whatever its outcome. SALVAGED
# and REBUILT name a Clip whose parts are in the day; LOST names a Clip nothing
# could be read from, which is left exactly where it lies; EMPTY names a Clip
# that held nothing to begin with, which is left out of the day and recycled
# with it. A verdict about bytes is final in the run that reaches it, so LOST and
# EMPTY are written there and then, even if that run later fails to build the
# day file. SALVAGED and REBUILT still wait for the day file to take its real
# name, because their parts really are in it. ATTEMPT is not a done mark and not
# a count: it says only that a machine fault decided nothing, so a later run may
# try again.
_DONE_KINDS = (
    NOTE_FIXED,
    NOTE_MERGED,
    NOTE_RECYCLED,
    NOTE_REBUILT,
    NOTE_SALVAGED,
    NOTE_LOST,
    NOTE_EMPTY,
)

# The records that say an Original was meant to leave the folder once the day
# file existed: it was sent to the bin, its parts were used in the day file, or
# it held nothing and was left out. A file still on disk while its record says
# one of these is a stale leftover, and is sent to the bin again when the day
# file is safely recorded at the top. LOST is deliberately not here: a Clip
# nothing could be read from is kept exactly where it lies.
_STALE_HANDLED_KINDS = (
    NOTE_RECYCLED,
    NOTE_REBUILT,
    NOTE_SALVAGED,
    NOTE_EMPTY,
)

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


def persons_named_in(paths: Sequence[str]) -> Tuple[str, ...]:
    """Return the exact person each file name speaks for, once each and in order.

    A Clip-shaped name with no person part speaks for nobody, so it is skipped:
    that is the screen Clip, which no person's day ever belongs to. Spelling is
    kept exactly: ``Adam`` and ``adam`` are two different people.
    """
    found: List[str] = []
    seen: set = set()
    for path in paths:
        name = parse_clip_name(os.path.basename(path))
        if name is None or not name.person:
            continue
        if name.person in seen:
            continue
        seen.add(name.person)
        found.append(name.person)
    return tuple(found)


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


def _quick_file_identity(path: str) -> Optional[Tuple[int, int, int, int]]:
    """Return the stored identity of an ordinary file, or None when unreadable."""
    try:
        info = os.stat(path)
    except OSError:
        return None
    return (
        int(info.st_dev),
        int(info.st_ino),
        int(info.st_size),
        int(info.st_mtime_ns),
    )


def _publication_identity(path: str):
    """Return the stable physical fields and content hash of a moved file.

    Windows keeps the physical identity across a rename, so comparing this
    before the move with the file proved at the final name proves that the
    proved entry is the one this run moved. ``None`` means no reliable identity
    could be read.
    """
    quick = _quick_file_identity(path)
    if quick is None:
        return None
    full = file_content_identity(path)
    if full is None:
        return None
    fields = (
        int(full.get("device", -1)),
        int(full.get("inode", -1)),
        int(full.get("size", -1)),
        int(full.get("mtime_ns", -1)),
    )
    if fields != tuple(quick):
        return None
    return (tuple(quick), str(full.get("sha256", "")))


def _publication_identity_matches(path: str, identity) -> bool:
    """True only when *path* still carries the positively recorded identity."""
    if identity is None:
        return False
    current = _publication_identity(path)
    if current is None:
        return False
    return current == identity


def _rename_without_replacing(source: str, target: str) -> None:
    """Move *source* to *target* and fail if anything occupies *target*.

    Windows ``os.rename`` refuses an occupied slot, including a differently
    cased alias of it. Elsewhere a hard link claims the new name exclusively
    before the old name is removed.
    """
    if os.name == "nt":
        os.rename(source, target)
        return
    os.link(source, target)
    try:
        os.unlink(source)
    except OSError:
        try:
            os.unlink(target)
        except OSError:
            pass
        raise


def move_into_place(
    source: str,
    target: str,
    *,
    attempts: int = PROMOTE_ATTEMPTS,
    pause: float = PROMOTE_RETRY_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
) -> Optional[OSError]:
    """Move *source* onto *target* without replacing any occupant.

    Windows refuses the move while any handle is open on either file, and the
    handle is often a virus scanner reading the file that was just written or an
    indexer looking at a new name. Those handles live for milliseconds, so the
    move is tried a few times; a program that keeps the file open for the whole
    of that wait is a real fault, and the last error is returned for the caller
    to report. ``None`` means the move happened.

    An occupied target - including a different-case alias that resolves to the
    same entry - is returned at once as ``FileExistsError``: the occupying file
    is never overwritten.
    """
    last_error: Optional[OSError] = None
    for attempt in range(max(1, attempts)):
        try:
            _rename_without_replacing(source, target)
            return None
        except FileExistsError as error:
            return error
        except OSError as error:
            last_error = error
            if attempt + 1 < attempts:
                sleep(pause)
    return last_error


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

# The one sentence the healed report adds to the footnote. A healed day file is
# a real day file; what it does not hold is named in the note, in seconds, so a
# human reads both surfaces and learns the same two facts.
HEALED_FOOTNOTE = (
    "A healed day file contains only the parts that could be read; the day note "
    "says how much is missing."
)

# The day's own line in the log. It is said once, when the file has taken its real
# name, and it is the only place a healed day announces itself beside the note.
DAY_FILE_WRITTEN_HEALED_SAID = "{person}: day file written, healed - {missing} missing"
DAY_FILE_WRITTEN_HEALED_WHOLE_SAID = (
    "{person}: day file written, healed - nothing is missing"
)

# The honesty rule: a tail that ended because the recorder died is reported as
# the recording stopping there, never as Missing Time. Nothing after that moment
# ever existed, so no figure is invented for it.
RECORDING_STOPPED_SAID = (
    '"{clip}": the recording stopped here, so nothing after that moment is '
    "missing from the day file"
)

# The healed block's own labels, padded like the rest of the summary's table.
HEALED_DAYS_LABEL = "Healed days:    "
HEALED_PERSON_LABEL = "Healed:         "
# A day that produced no day file is settled, not healed: the label says which,
# and the sentence under it says the day is finished with its Originals kept.
SETTLED_DAYS_LABEL = "Settled days:   "
SETTLED_PERSON_LABEL = "Settled:        "
# A Clip that held nothing, left out of a day file that was built. It is not a
# healing, so it is listed apart from the healed block.
LEFT_OUT_LABEL = "Left out:       "
DAY_FILES_AT_TOP_LABEL = "Day files at the top: "

# The Picture line and its two warnings. One line per person whose day file
# exists, in the healed block's person order; the warnings sit directly under it,
# once per person-day, so they read as that person's.
PICTURE_LABEL = "Picture:        "

# Fires only when at least one counted picture really differed from the Day Box.
STRETCHED_SAID = (
    "the picture was stretched to fill the frame — proportions are not kept "
    "(people can look wider or narrower)"
)
# Fires on a square day. The parenthetical names both square triggers, so the
# line is never untrue of a particular day. The shorter line is the parked swap:
# it costs one string and is true only of a day that mixes shapes.
BARS_SAID = "written square with black bars (the day mixes shapes, or one shape could not be read)"
BARS_SAID_SHORT = "written square with black bars (the day mixes shapes)"

COPIED_CODEC_SAID = "H.264 (the recorder's own, copied untouched)"
FALLBACK_CODEC_SAID = "the H.264 fallback"
SOUND_ONLY_PICTURE_SAID = "no picture (the day holds sound only)"

# The one instruction a run gives when a machine is at fault. It is the only
# ending that may ask for another run: a verdict about Clips is final, so its
# own sentence states the fact and stops. It is shared by the note's summary
# block and the hand run's last line, so both surfaces say the same thing.
MACHINE_FAULT_ACTION = "Run the cleanup again once the cause is fixed"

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

# The exit status ffmpeg reports when a selected input packet is corrupt (for
# example a Clip whose last sound packet was cut off). With -xerror the decode
# stops at the bad packet instead of quietly returning 0 with a partial answer.
# Both the signed value and its 32-bit unsigned form are seen on Windows.
CORRUPT_INPUT_STATUSES = (-1094995529, 3199971767)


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
    # True when a second build/retry must not run: the failure is an endpoint
    # refusal or an unavailable endpoint proof, where an identical rewrite is
    # never the answer.
    no_retry: bool = False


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
class HardwareCommandFailure:
    """One failed hardware video-writing command seen by a staged worker."""

    encoder_name: str
    adapter_identity: str
    adapter_description: str
    backend: str
    selector: str
    return_code: int
    output: str
    timed_out: bool = False


@dataclass(frozen=True)
class HardwareEncodeInterval:
    """One real hardware encode interval, useful as live-run evidence."""

    person: str
    adapter_identity: str
    adapter_description: str
    backend: str
    encoder_name: str
    selector: str
    started: float
    ended: float
    return_code: int


def _hardware_target_parts(target) -> Tuple[str, str, str, str, str]:
    """Return adapter identity/description, backend, encoder name, selector."""
    adapter = getattr(target, "adapter", None)
    encoder = getattr(target, "encoder", None)
    binding = getattr(target, "binding", None)
    return (
        str(getattr(adapter, "identity", "") or ""),
        str(getattr(adapter, "description", "") or ""),
        str(getattr(target, "backend", "") or ""),
        str(getattr(encoder, "name", encoder) or ""),
        str(getattr(binding, "selector", "") or ""),
    )


def _target_words(target) -> str:
    identity, description, backend, encoder, selector = _hardware_target_parts(target)
    return (
        f"{description} [{identity}] via {backend} ({encoder}, {selector})"
    )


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
    ignore: bool = False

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
        ignore=settings.ignore_disk_constraints,
    )


@dataclass(frozen=True)
class DiskGate:
    """The answer to "may this work start?" — and the numbers behind it.

    ``clip_bytes`` is the real size of the Clips the work will rewrite,
    ``needed`` is the peak room they require, ``free`` is what the drive had when
    the question was asked, and ``floor`` is the level free space would have to
    stay at or above. Every figure is reported whether the answer is yes or no,
    because a tight drive is exactly when a human needs the numbers.

    ``reserve`` is the **repair reserve**: the real bytes of the Clips that will
    get a second copy, which the ladder adds to the peak once its read-only
    survey has named them. It is zero for the whole-day check and for every
    person who has not been surveyed, and that is also the figure the sentence
    leaves unsaid — a day with nothing damaged reads exactly as it always did.
    """

    free: int
    needed: int
    floor: int
    clip_bytes: int = 0
    reserve: int = 0
    ignore: bool = False

    @property
    def enough(self) -> bool:
        """True when the work fits without dipping below the floor."""
        if self.ignore:
            return True
        return self.free >= self.needed + self.floor

    def voice(self, subject: str) -> str:
        """Return the one sentence naming the room needed and the room found.

        The wording carries every number a human needs to act — the peak room,
        the real Clip bytes behind it, the floor kept clear for recording, and
        the free space actually found — and it says plainly that nothing was
        touched. The repair reserve grows the peak, so it is named between the
        Clips and the floor; a reserve of zero is not mentioned at all, because
        nothing needs a second copy. The empty-the-recycle-bin reminder is the
        summary's line, so it is not repeated here.
        """
        reserve = (
            f", plus {_gigabytes(self.reserve)} GB for the damaged Clips that "
            f"need a second copy"
            if self.reserve > 0
            else ""
        )
        return (
            f"{subject} needs {_gigabytes(self.needed)} GB free at peak (twice "
            f"its {_gigabytes(self.clip_bytes)} GB of Clips{reserve}, keeping "
            f"{_gigabytes(self.floor)} GB clear for recording), but only "
            f"{_gigabytes(self.free)} GB is free. Nothing was touched."
        )


def _gigabytes(number: int) -> str:
    """Return *number* bytes as a short GB figure for a human sentence."""
    return f"{number / 1024 ** 3:.1f}"


# The two sentences a healed Clip is marked with, in the note's own table and in
# the words a person reads everywhere else. Neither names a flag, a path or a
# number a decoder printed: a person reading the note learns what their day holds
# and what it does not.
SALVAGED_REASON = "only the readable parts could be kept; {spoken} of it is missing"
# A Clip that had to be cut but lost nothing: every piece was clean, and a piece
# the cut threw away held no picture at all. Saying "0 s is missing" would read
# like an unfinished sentence, and "nothing is missing" is the plain truth.
SALVAGED_WHOLE_REASON = "only the readable parts could be kept; no part of it is missing"
LOST_REASON = (
    "nothing in it could be read, so it was left untouched and nothing of it is "
    "in the day"
)

# How the note declares a Clip whose picture index was rebuilt at R4. It is a done
# mark like the other two: a later run never heals that Clip again.
REBUILT_REASON = (
    "its picture index was rebuilt from another Clip of the same recording"
)

# How the note records that a machine fault — the tool gone, the disk below its
# floor, a Clip still recording, a tool run that fell silent — stopped the work
# before anything about the Clip was decided. It is deliberately **not** a done
# mark and it is never counted: a fault may be retried without limit, so the line
# is the plain report a human reads, written once however many runs are stopped
# the same way.
ATTEMPT_REASON = (
    "a machine fault stopped the work before anything was decided; a later run "
    "may try again"
)

# What a day with no unit at all says, in the note and in the run's trail. Every
# Clip in it was settled — empty, or nothing in it could be read — so no day file
# can be built and the day is finished rather than unfinished: there is nothing
# left to do, and every Original stays exactly where it lies.
SETTLED_DAY_NOTE = (
    "no day file can be built; the Originals are kept exactly where they lie"
)

# The two answers of the `thin-days` switch, owned by ``config``: `keep-going` is
# the live behaviour and builds the day from whatever was kept, saying how much
# that is; `refuse-thin` is what every earlier release did and gives up on a day
# keeping less than half of its recorded span.
THIN_DAYS_KEEP = config.THIN_DAYS_KEEP
THIN_DAYS_REFUSE = config.THIN_DAYS_REFUSE

# The five sentences the index-rebuild rung says per Clip, word for word as the
# shared design gives them. Each is the tail of one log line; the head is always
# the person and the quoted Clip name, because that is how every other rung speaks.
REBUILT_TAIL = (
    "would not open; its picture index was rebuilt from a healthy Clip of the same "
    "recording"
)
NO_REFERENCE_TAIL = (
    "would not open; there was no healthy Clip in this day to rebuild its index from"
)
REBUILD_KEPT_TAIL = (
    "would not open; its index could not be rebuilt, so only the part that could be "
    "read was kept"
)
REBUILD_NOTHING_TAIL = (
    "would not open; its index could not be rebuilt and nothing in it could be read, "
    "so the day file does not contain it"
)
REBUILD_TOOL_GONE_TAIL = (
    "would not open; the index rebuild tool stopped answering, so her day was left "
    "unfinished"
)

# What that narrow ending says when the index-rebuild tool that passed its startup
# check can no longer be started at all. The person's whole day stops, everything
# stays, and nothing is marked: a mark written under a broken tool would be a lie.
REBUILD_TOOL_GONE_ACTION = "Run the cleanup by hand once it answers again"

# ---------------------------------------------------------------------------
# The sentences a finished day gets
# ---------------------------------------------------------------------------
# The three sentences of section 3.6, word for word, chosen by the ending the
# promotion really reached. They are written to the log and to the day note as
# one record, so a human reading either surface reads the same words.
#
# The plain ending: the day file is at the top and the emptied folder is in the
# bin.
TOP_OF_DAY_FOLDER_SAID = (
    "{person}: the day file passed every check, so it is now at the top of the "
    'day folder "{folder}" and her folder is in the recycle bin.'
)
# A healed day is a day: the same ending, plus the picture time the day does not
# hold. The figure is Missing Time, spoken the way every other surface says it.
TOP_OF_DAY_FOLDER_HEALED_SAID = (
    "{person}: the day file passed every check, healed - {missing} missing. It "
    "is at the top of the day folder and her folder is in the recycle bin."
)
# The folder still holds something — an Original that would not recycle, a Clip
# nothing could be read from, a file whose name fits no Clip shape. It is never
# sent to the bin, and the count is what a human will find inside it.
TOP_OF_DAY_FOLDER_LEFT_SAID = (
    "{person}: the day file passed every check and is at the top of the day "
    "folder; her folder still holds {count} {files}, so it was left there."
)
# The folder is empty and still would not go: the one ending the design leaves
# unnamed, and the honest answer is the reason the bin gave.
TOP_OF_DAY_FOLDER_STUCK_SAID = (
    "{person}: the day file passed every check and is at the top of the day "
    "folder, but her folder could not be moved to the recycle bin ({reason}), "
    "so it was left there."
)

# 3.4: a second batch of Clips for a person whose day file is already at the top.
# The day was handed over once, so the new Clips are left exactly where they are
# and the run says so, rather than building a second day file under a name of its
# own choosing.
DAY_FILE_ALREADY_AT_TOP_SAID = (
    '{person}: her day file "{name}" is already at the top of the day folder, so '
    "the files left in her folder are left where they are."
)
# The shorter form, kept for the per-file line: one record for the folder says
# the sentence above, and each Clip left inside it says why it stayed.
DAY_FILE_ALREADY_AT_TOP_SHORT = (
    "left where it is, because her day file is already at the top of the day folder"
)

# The four ways a promotion can fail before the file has proved itself at its new
# home. Each is one plain sentence with a part in the middle, and each leaves
# every Original whole inside the Person Folder.
#
# A file the note does not name is proved before it is ever called an intruder.
# When the proof fails, the sentence states the two facts a human needs — which
# file, and why it was not recorded — and never hands the tool's own job to the
# person.
DAY_FILE_BLOCKED_SAID = (
    'a file this run did not write is at the top of the day folder: "{name}", '
    "and it was not recorded as her day file, because {reason}. Her folder is "
    "exactly as it was"
)
# A file the note does not name that proves against the Clips: the crash window
# between the move and its record heals in this run.
DAY_FILE_ADOPTED_SAID = (
    '{person}: the day file "{name}" was already at the top of the day folder and '
    "matches her Clips exactly, so it is recorded as her day."
)
# The other answer of the setting: the file is this program's scratch now, and
# the day is built again from the Originals.
DAY_FILE_PARKED_SAID = (
    '{person}: the file "{name}" at the top of the day folder is not in the day '
    "note, so it was moved aside as scratch and her day is built again from her "
    "Clips."
)
# The other crash window: the day file was recorded, but the Originals never
# reached the bin. The Clips left in her folder are proved against that file and,
# when they add up to it, recycled with the emptied folder disposed of.
LEFTOVER_ORIGINALS_FINISHED_SAID = (
    "{person}: the {count} {files} left in her folder add up to her day file "
    "exactly, so they went to the recycle bin and the emptied folder followed "
    "them."
)
# A Clip the note already recorded as handled (recycled, salvaged, rebuilt or
# empty) that is physically in her folder again while her recorded day file sits
# at the top. It is a stale copy: it goes back to the bin without building or
# rewriting anything.
STALE_ORIGINAL_RECYCLED_SAID = (
    '{person}: "{name}" was already recorded as handled, so the leftover copy '
    "went to the recycle bin again."
)
STALE_ORIGINAL_RECYCLED_DETAIL = (
    "was back in her folder after being recorded as handled, so it went to the "
    "recycle bin again"
)
STALE_ORIGINAL_HELD_DETAIL = (
    "the note records this Clip as handled, but that old record does not prove "
    "the file now at its path is the same Original, so it was left in place"
)
EMPTY_ORIGINAL_HELD_DETAIL = (
    "the note records this Clip as empty, but the file now at its path could "
    "not be proved empty again, so it was left in place"
)
CHANGED_ORIGINAL_HELD_DETAIL = (
    "the file changed after it was selected for disposal, so it was left in place"
)
SELECTED_ORIGINAL_HELD_DETAIL = (
    "no stable identity was recorded when it was selected for disposal, so it "
    "was left in place"
)
# Older releases wrote a finished day's record with the person's folder in front
# of the file name, and left the finished day file inside that folder. The record
# is still a done mark; the file is the finished day, never an Original. It is
# moved to the top like any other finished day, and its record is pointed at its
# new home.
LEGACY_DAY_FILE_MOVED_SAID = (
    '{person}: the finished day file "{name}" was still inside her folder from '
    "an older cleanup, so it was moved to the top of the day folder."
)
LEGACY_DAY_FILE_TARGET_TAKEN_SAID = (
    'the name "{name}" is already taken at the top of the day folder, so the '
    "older day file inside her folder was left where it lies and nothing was "
    "sent to the recycle bin"
)
LEGACY_DAY_FILE_NOT_MOVED_SAID = (
    "the older day file inside her folder could not be moved to the top of the "
    "day folder ({reason}), so it was left where it lies and nothing was sent to "
    "the recycle bin. Close whatever program is holding that file open and run "
    "the cleanup again"
)
# A finished day file at the top is the day. An older finished day file still in
# her folder beside it is a leftover copy: it goes to the bin, not the top file.
LEGACY_DAY_FILE_RECYCLED_SAID = (
    '{person}: the older day file "{name}" inside her folder went to the recycle '
    "bin; the finished day file at the top stays."
)
LEGACY_DAY_FILE_RECYCLED_DETAIL = (
    "an older finished day file still in her folder, so it went to the recycle "
    "bin after the finished day file reached the top"
)
LEGACY_DAY_FILE_STUCK_SAID = (
    "{person}: the older day file '{relative}' inside her folder could not be "
    "moved to the recycle bin ({error}), so it is still on disk."
)
DAY_FILE_APPEARED_SAID = (
    'the name "{name}" was taken while the day file was being moved, so the move '
    "was abandoned; the built file stays inside her folder under its temporary "
    "name and nothing was sent to the recycle bin"
)
DAY_FILE_NOT_MOVED_SAID = (
    "the day file could not be moved to the top of the day folder ({reason}), so "
    "it stays inside her folder under its temporary name and nothing was sent to "
    "the recycle bin. Close whatever program is holding that file open and run "
    "the cleanup again"
)
DAY_FILE_NOT_PROVED_SAID = (
    "the day file could not be read back where it now sits ({reason}), so it was "
    "put back inside her folder under its temporary name and nothing was sent to "
    "the recycle bin"
)


def spoken_seconds(seconds: float) -> str:
    """Return *seconds* the way a person says it: ``0.8 s`` or ``1 m 12 s``.

    Missing Time is reported in this shape everywhere, so the note, the log and
    the console cannot drift apart. A figure under a minute keeps its fraction
    and loses the lost digits; a longer one is split, because "72 s" is a number
    a person has to convert while "1 m 12 s" is one they can read.
    """
    rounded = max(0.0, round(seconds, 1))
    if rounded < 60.0:
        return f"{rounded:g} s"
    whole = int(rounded // 60)
    rest = round(rounded - whole * 60, 1)
    if rest == 0.0:
        return f"{whole} m"
    return f"{whole} m {rest:g} s"


def file_word(count: int) -> str:
    """Return ``file`` or ``files`` for *count*, so no sentence says "1 files"."""
    return "file" if count == 1 else "files"


def clip_word(count: int) -> str:
    """Return ``Clip`` or ``Clips`` for *count*, so no line says "1 Clips"."""
    return "Clip" if count == 1 else "Clips"


# The three frames a day file can wear, in the one set of words the Picture line,
# the day note and the hand run all use.
FRAME_WIDE = "wide"
FRAME_PORTRAIT = "portrait"
FRAME_SQUARE = "square"


def _box_word(box) -> str:
    """Return ``wide``, ``portrait`` or ``square`` for one picture box."""
    if box.width == box.height:
        return FRAME_SQUARE
    if box.height > box.width:
        return FRAME_PORTRAIT
    return FRAME_WIDE


def frame_words(frame) -> str:
    """Return the plain frame phrase for a measured picture size.

    The three Day Box sizes have their own words; any other size — a day file an
    earlier run wrote, before the box rule existed — is named by its own numbers
    in the Picture line, never bent into one of the three.
    """
    if frame is None:
        return ""
    for box, word in (
        (clip_normalizer.LANDSCAPE, FRAME_WIDE),
        (clip_normalizer.PORTRAIT, FRAME_PORTRAIT),
        (clip_normalizer.SQUARE, FRAME_SQUARE),
    ):
        if frame.width == box.width and frame.height == box.height:
            return f"{word} frame {frame.width}x{frame.height}"
    return f"its own frame {frame.width}x{frame.height}, kept as an earlier run wrote it"


# One spoken figure: an optional minute part and an optional seconds part, as
# :func:`spoken_seconds` writes them. Names are captured so a malformed tail is
# simply not matched rather than half-read.
_SPOKEN_MINUTES = re.compile(r"(\d+)\s*m\b")
_SPOKEN_SECONDS = re.compile(r"(\d+(?:\.\d+)?)\s*s\b")


def spoken_seconds_value(text: str) -> float:
    """Return the seconds a spoken figure names, or ``0.0`` when it names none.

    The note's healing records speak Missing Time the way a person reads it, and
    that text is the note's only machine-readable copy of the figure — the note
    is the record of truth, so a resumed run must read it back rather than keep a
    second tally beside it. ``1 m 12 s`` answers 72, ``30 s`` answers 30. An
    answer of zero for text that names nothing is the honest one: no figure was
    written, so none is invented.
    """
    if not text:
        return 0.0
    total = 0.0
    minutes = _SPOKEN_MINUTES.search(text)
    if minutes is not None:
        total += int(minutes.group(1)) * 60
    seconds = _SPOKEN_SECONDS.search(text)
    if seconds is not None:
        total += float(seconds.group(1))
    return total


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
    # Where the picture ends on its own presentation clock when that was
    # measured; ``seconds`` stays the raw stream-relative decode end.
    presented_seconds: Optional[float] = None

    @property
    def sound_needs_fill(self) -> bool:
        """True when this Clip's sound is absent or empty, so silence fills it."""
        return not self.has_usable_sound and not self.sound_decode_failed

    @property
    def converted_count_proved(self) -> bool:
        """True when the conversion count was really measured for this Clip.

        ``converted_frames is None`` means the conversion could not be read and
        ``picture_count`` falls back to the Clip's own count. That fallback is a
        different counting basis: a re-timed Fixed Copy or its sound target may
        not be admitted against it as if it were the conversion reference.
        """
        return self.converted_frames is not None

    @property
    def count_basis(self) -> str:
        """Return ``converted`` when proved, else ``native`` (the fallback)."""
        from . import cleanup_checks

        if self.converted_count_proved:
            return cleanup_checks.COUNT_BASIS_CONVERTED
        return cleanup_checks.COUNT_BASIS_NATIVE

    @property
    def native_pictures(self) -> int:
        """Return the Clip's own decoded picture count (its native basis)."""
        return self.frame_count

    @property
    def converted_pictures(self) -> Optional[int]:
        """Return the measured conversion count, or ``None`` when unproved."""
        return self.converted_frames

    @property
    def picture_count(self) -> int:
        """Return the pictures this Clip contributes to a re-encoded day.

        This is the count through the day's own conversion, which is the only
        number that may be added to a day's claim: it is what the day file will
        really hold once the conversion has written it. When the conversion
        could not be measured the Clip's own count stands in for display and
        reports; ``converted_count_proved`` stays False so a check that needs
        the proved reference can refuse instead of trusting this fallback.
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
            picture_seconds=(
                self.presented_seconds
                if self.presented_seconds is not None
                else self.seconds
            ),
            has_usable_sound=self.has_usable_sound,
        )


@dataclass(frozen=True)
class PictureContent:
    """What one Clip's picture really shows: how much of it is black, and whether
    it ever changed.

    The two facts are the picture half of the Empty Clip test, and they are kept
    apart because they answer two different questions: a mostly black picture
    with a changing nose of grain is still a picture, and a frozen picture of a
    room is still a picture. Only a picture that is black for (almost) all of its
    length **and** frozen from its first frame holds nothing.
    """

    black_seconds: float
    frozen_from_start: bool

    def holds_nothing(self, length_seconds: float) -> bool:
        """Return True when this picture shows nothing that was ever recorded.

        *length_seconds* is the Clip's own picture timeline, which the black
        share is taken against. A picture with no length to speak of is not
        judged here: the caller only asks about a Clip whose picture really
        decoded.
        """
        if length_seconds <= 0.0:
            return False
        return (
            self.black_seconds >= EMPTY_PICTURE_BLACK_SHARE * length_seconds
            and self.frozen_from_start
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


def build_converted_count_command(
    tool_path: str,
    path: str,
    *,
    continuous_picture_clock: bool = False,
) -> List[str]:
    """Return the command that counts *path*'s pictures through the day's conversion.

    ``fps=30`` is the last filter every re-encoded picture goes through, so this
    decode asks that very conversion how many pictures it will produce. Counting
    the Clip's own decode instead answers a different question: a 25 fps Clip of
    10.2 seconds holds 255 pictures and becomes 306. Asking the conversion is not
    a convenience, it is the only way to predict what the day file will hold.

    The log level is ``info`` on purpose: the tool prints the file's own stream
    line at the start of this very decode, so the picture's frame size and codec
    are read here rather than by a second read. That line describes the stored
    picture, which is what a copy or a day file of this project's own making
    always is; a Clip's own shape is still read from one written frame, because a
    phone's rotation note is not visible in the stored numbers.

    With *continuous_picture_clock* the count reads the admitted source through
    the same Windows re-timed timing rules as the writer: the picture graph
    stays alive across an in-Clip size change, geometry and pixel format are
    normalised onto one fixed analysis raster before the explicit rate filter,
    and the clock is zeroed once after conversion. Older callers, Android and
    already-written artifact inspections keep their exact command.
    """
    if continuous_picture_clock:
        chain = clip_normalizer.retimed_picture_chain(
            clip_normalizer.LANDSCAPE
        )
        return [
            tool_path,
            "-hide_banner",
            "-nostdin",
            "-v", "info",
            "-nostats",
            "-progress", "pipe:1",
            "-reinit_filter:v:0", "0",
            "-i", path,
            "-map", "0:v:0",
            "-vf", chain,
            "-fps_mode", "passthrough",
            "-f", "null",
            "-",
        ]
    return [
        tool_path,
        "-hide_banner",
        "-nostdin",
        "-v", "info",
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
        "-xerror",
        "-nostats",
        "-progress", "pipe:1",
        "-i", path,
        "-map", "0:a:0?",
        "-vn",
        "-f", "null",
        "-",
    ]


def build_picture_content_command(tool_path: str, path: str) -> List[str]:
    """Return the command that measures how much of *path*'s picture is black.

    Two detectors, one pass: ``blackdetect`` reports every black stretch and
    ``freezedetect`` reports whether the picture ever changed. Both answer in the
    tool's own log, and the progress report proves the decode ran at all, which
    is what keeps "the picture is not black" apart from "the picture was never
    read". It runs only on a Clip whose sound has already been proved empty, so
    the full picture decode is paid for only by a Clip that may hold nothing.
    """
    return [
        tool_path,
        "-hide_banner",
        "-nostdin",
        "-v", "info",
        "-nostats",
        "-progress", "pipe:1",
        "-i", path,
        "-map", "0:v:0",
        "-vf", PICTURE_CONTENT_FILTER,
        "-an",
        "-f", "null",
        "-",
    ]


# The two lines the content read is built from: one black stretch's length, and
# one freeze's own start and end. The tool prints real seconds.
_BLACK_SECONDS_PATTERN = re.compile(r"black_duration:\s*(\d+(?:\.\d+)?)")
_FREEZE_PATTERN = re.compile(r"freeze_(start|end):\s*(-?\d+(?:\.\d+)?)")


def parse_picture_content(
    output: str, length_seconds: float
) -> Optional[PictureContent]:
    """Return what a picture-content report proved, or ``None`` when it proved nothing.

    ``None`` is not "the picture is fine": it means the detectors never spoke, so
    nothing may be concluded. A Clip whose picture could not be decoded at all
    must never be called empty on the strength of a missing answer.

    A freeze the tool reports no end for was still frozen when the picture ended,
    which is exactly "frozen from its first frame" for a Clip that holds nothing.
    A freeze that ended before the last picture is a picture that changed,
    however black it was.
    """
    facts = parse_decoded_facts(output)
    if facts is None or facts.frame_count <= 0:
        return None

    black_seconds = sum(
        float(value) for value in _BLACK_SECONDS_PATTERN.findall(output)
    )

    freezing_from = None
    freezes: List[Tuple[float, Optional[float]]] = []
    for kind, value in _FREEZE_PATTERN.findall(output):
        if kind == "start":
            freezing_from = float(value)
        elif freezing_from is not None:
            freezes.append((freezing_from, float(value)))
            freezing_from = None
    if freezing_from is not None:
        freezes.append((freezing_from, None))

    frozen_from_start = any(
        start <= EMPTY_FREEZE_START_SECONDS
        and (end is None or end >= length_seconds - EMPTY_FREEZE_START_SECONDS)
        for start, end in freezes
    )
    return PictureContent(
        black_seconds=black_seconds, frozen_from_start=frozen_from_start
    )


def build_sound_peak_command(tool_path: str, path: str) -> List[str]:
    """Return the command that measures the loudest moment of *path*'s sound.

    ``volumedetect`` answers in the tool's own log at the end of one pass, so the
    sound is decoded and nothing is written. It runs only on a Clip whose sound
    was just proved to exist and decode cleanly, which is why the map is not
    optional here: a Clip with no sound stream is already answered by the
    ordinary sound read, and asking this command about it would only fail.
    """
    return [
        tool_path,
        "-hide_banner",
        "-nostdin",
        "-v", "info",
        "-nostats",
        "-i", path,
        "-map", "0:a:0",
        "-vn",
        "-af", "volumedetect",
        "-f", "null",
        "-",
    ]


_MAX_VOLUME_PATTERN = re.compile(r"max_volume:\s*(-?(?:\d+(?:\.\d+)?|inf))\s*dB")


def parse_sound_peak(output: str) -> Optional[float]:
    """Return the loudest moment of a sound in decibels, or ``None`` when it never spoke.

    The last answer wins, because the tool prints one summary per pass. Digital
    silence can read as ``-inf dB``, which is silence and is kept as such rather
    than turned into a missing answer.
    """
    found = _MAX_VOLUME_PATTERN.findall(output)
    if not found:
        return None
    text = found[-1]
    if text.lstrip("-").startswith("inf"):
        return float("-inf") if text.startswith("-") else float("inf")
    return float(text)


def peak_says_silence(peak_db: Optional[float]) -> bool:
    """Return True when a measured peak is the sound of nothing at all.

    An unmeasured peak is never silence: a Clip is never left out on the strength
    of a question nobody answered.
    """
    return peak_db is not None and peak_db <= EMPTY_SOUND_PEAK_DB


# One line of a file's own header, as the tool prints it:
# ``Stream #0:0[0x1](und): Video: h264 ...``. The kind is the word after the
# stream's own label, and that is all this reads.
_STREAM_KIND_PATTERN = re.compile(
    r"Stream #\d+:\d+(?:\[[^\]]*\])?(?:\([^)]*\))?:\s*([A-Za-z]+):"
)


def parse_stream_kinds(output: str) -> frozenset:
    """Return the stream kinds a file's header names.

    The header is the same read the declared span comes from, so the question
    "which streams does this Clip hold" costs no decode. A file the tool could
    not open answers with no kinds at all, which the caller reads as "nothing was
    learned" rather than as "there is no picture".
    """
    return frozenset(_STREAM_KIND_PATTERN.findall(output))


# One line of that header carries both facts a report wants about the picture:
# ``Stream #0:0: Video: hevc (Main), yuv420p(tv), 1280x720, 30 fps``. The codec
# name and the frame size are read from that one line; the size is the first
# ``WxH`` after the word ``Video:``, never a hex stream label in front of it.
_VIDEO_LINE_PATTERN = re.compile(r"Video:\s*([A-Za-z0-9_]+)[^\n]*")
_FRAME_SIZE_PATTERN = re.compile(r"\b(\d{2,5})x(\d{2,5})\b")

# The names the tool uses for the two picture families this project writes. The
# reading is a name, never a version number: the same build can write one family
# and not the other.
H265_CODEC_WORDS = ("hevc", "h265", "hev1", "hvc1")
H264_CODEC_WORDS = ("h264", "avc", "avc1")


@dataclass(frozen=True)
class PictureIdentity:
    """What one file's own header says about its picture.

    ``frame`` is the picture size the header names, and ``codec`` is the family in
    the words the reports use — ``H.265``, ``H.264``, or an empty string when the
    header never named one. Both are facts about the file as it sits on disk, not
    about what the current run would have written.
    """

    frame: Optional["clip_normalizer.PictureShape"] = None
    codec: str = ""


def parse_picture_identity(output: str) -> PictureIdentity:
    """Return the picture frame and codec family one file's header names.

    The header is asked for without an output, so nothing is decoded and nothing
    is written: this is the cheap read a report uses to say what a day file really
    wears. A frame nobody printed is ``None``, and a codec nobody named is an
    empty string — both mean "not learned", never "not there".
    """
    matched = _VIDEO_LINE_PATTERN.search(output or "")
    if matched is None:
        return PictureIdentity()
    codec_word = matched.group(1).casefold()
    if codec_word in H265_CODEC_WORDS:
        codec = clip_normalizer.FAMILY_H265
    elif codec_word in H264_CODEC_WORDS:
        codec = clip_normalizer.FAMILY_H264
    else:
        codec = ""
    size = _FRAME_SIZE_PATTERN.search(matched.group(0))
    frame = (
        clip_normalizer.PictureShape(int(size.group(1)), int(size.group(2)))
        if size is not None
        else None
    )
    return PictureIdentity(frame=frame, codec=codec)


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


def build_tolerant_read_command(tool_path: str, path: str) -> List[str]:
    """Return the command that reads a damaged Clip as far as it will go.

    The error-skipping flags are the whole difference from the ordinary read: a
    packet the demuxer dislikes is discarded instead of ending the job, and the
    decoder is told to ignore the errors it meets. So the tool keeps reading the
    file the recorder really wrote, and the two damage diseases become one plain
    pair of answers:

    * it printed a picture count — the Clip opens, and the end of that timeline
      is the readable prefix, the stretch a cut may work inside;
    * it printed no picture count at all — the Clip does not open, and there is
      nothing to cut.

    Nothing is written and nothing is judged here: the answer is one number, and
    the caller decides what to do with it.
    """
    return [
        tool_path,
        "-hide_banner",
        "-nostdin",
        "-v", "error",
        "-nostats",
        "-progress", "pipe:1",
        "-err_detect", "ignore_err",
        "-fflags", "+discardcorrupt",
        "-i", path,
        "-map", "0:v:0",
        "-f", "null",
        "-",
    ]


def build_declared_span_command(tool_path: str, path: str) -> List[str]:
    """Return the command that asks the container how long it says it is.

    A damaged Clip still carries its own statement of how much it recorded: the
    index the recorder wrote declares the length of the whole recording, even
    where the bytes behind part of it are rotten. That declaration is the only
    honest figure for the day's Missing Time, because the readable stretch ends
    where the rot starts and says nothing about what came after it.

    The tool is asked for its input facts and no output, so nothing is decoded
    and nothing is written: it prints the file's header lines and stops. Its exit
    status is 1 for exactly that reason, which is why the status is never read
    here and the words are.
    """
    return [tool_path, "-hide_banner", "-nostdin", "-i", path]


# The one line of that header that matters: ``Duration: 00:05:00.00, start: ...``,
# three fields, the last one carrying a fraction.
_DECLARED_SPAN_PATTERN = re.compile(
    r"Duration:\s*(\d+):([0-5]\d):([0-5]\d(?:\.\d+)?)"
)


def parse_declared_span(output: str) -> Optional[float]:
    """Return the length a file's own header declares, or ``None``.

    ``None`` covers both shapes that have no usable declaration: a file the tool
    could not open at all, and a header that says ``Duration: N/A`` (which a
    recording whose index was never written does say). Nothing is guessed in
    either case, because a guessed span would be invented Missing Time.
    """
    matched = _DECLARED_SPAN_PATTERN.search(output)
    if matched is None:
        return None
    hours, minutes, seconds = matched.groups()
    span = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    return span if span > 0.0 else None


# ---------------------------------------------------------------------------
# Reading exact source timing through ffprobe
# ---------------------------------------------------------------------------
# The source's declared span and its picture presentation intervals are read
# separately from the decode measurements. The header probe gives exact decimal
# seconds and integer ticks with their time base; the packet probe gives one
# compact record per picture packet. Both are reduced to a fixed-size summary.

def resolve_ffprobe_path(tool_path: str) -> str:
    """Return the ffprobe beside the configured ffmpeg tool, or bare ffprobe.

    A configured tool with a folder keeps its folder and executable tail, so a
    spilled ffmpeg.exe finds the ffprobe.exe installed beside it. A bare tool
    name has no folder to resolve and asks the system for ``ffprobe``.
    """
    tool = str(tool_path or "")
    directory = os.path.dirname(tool)
    if not directory:
        return "ffprobe"
    _stem, extension = os.path.splitext(os.path.basename(tool))
    candidate = os.path.join(directory, "ffprobe" + extension)
    if os.path.exists(candidate):
        return candidate
    plain = os.path.join(directory, "ffprobe")
    if extension and os.path.exists(plain):
        return plain
    return candidate


def build_source_header_command(tool_path: str, path: str) -> List[str]:
    """Return the ffprobe command that prints exact container and stream timing."""
    return [
        resolve_ffprobe_path(tool_path),
        "-v", "error",
        "-show_entries",
        "format=start_time,duration:"
        "stream=index,codec_type,time_base,start_pts,start_time,duration_ts,duration,"
        "sample_rate",
        "-of", "compact",
        path,
    ]


def build_source_packets_command(tool_path: str, path: str) -> List[str]:
    """Return the ffprobe command that streams the selected picture packets.

    The packet flags are requested so edit-list discards are visible as
    independent evidence: a packet ffprobe marks discarded is not presented
    coverage, even though it still carries a timestamp and duration.
    """
    return [
        resolve_ffprobe_path(tool_path),
        "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "packet=pts,duration,flags",
        "-of", "compact",
        path,
    ]


def build_source_picture_frames_command(tool_path: str, path: str) -> List[str]:
    """Return the complete selected-stream read of decoded picture timestamps.

    Each decoded presented picture prints its presentation timestamp and
    best-effort timestamp in the picture stream's own time base. The bounded
    reducer checks that they agree and strictly increase, then keeps only a
    count, endpoints and one ordered sequence digest.
    """
    return [
        resolve_ffprobe_path(tool_path),
        "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "frame=pts,best_effort_timestamp",
        "-of", "compact",
        path,
    ]


def build_source_audio_packets_command(tool_path: str, path: str) -> List[str]:
    """Return the ffprobe command that streams the first sound stream's packets."""
    return [
        resolve_ffprobe_path(tool_path),
        "-v", "error",
        "-select_streams", "a:0",
        "-show_entries", "packet=pts,duration,flags",
        "-of", "compact",
        path,
    ]


def build_picture_sequence_command(tool_path: str, path: str) -> List[str]:
    """Return the ffprobe command that proves ordered picture payloads and timing.

    The exact-end proof keeps only a fixed summary of packet intervals. A
    replacement proof also has to show the same ordered picture payloads, not
    just the same count, so this probe asks ffprobe for each presented packet's
    data hash beside its timestamp and duration. The reducer folds the ordered
    records into one bounded digest and never keeps the per-packet list.
    """
    return [
        resolve_ffprobe_path(tool_path),
        "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "packet=pts,duration,flags,data_hash",
        "-show_data_hash", "md5",
        "-of", "compact",
        path,
    ]


def build_source_audio_frames_command(tool_path: str, path: str) -> List[str]:
    """Return the complete selected-stream decode read of the source sound.

    The source tool decodes its first sound stream to the null sink through
    ``ashowinfo``. Each decoded frame prints its effective presentation
    timestamp in sample units, its sample rate and its decoded sample count.
    That is a complete, read-only, selected-stream read of the actual presented
    sample timing and decoded frame/sample counts, independent of the header's
    rounded duration and of the packet interval summary.
    """
    return [
        tool_path,
        "-hide_banner",
        "-nostdin",
        "-v", "info",
        "-nostats",
        "-i", path,
        "-map", "0:a:0",
        "-af", "ashowinfo",
        "-f", "null",
        "-",
    ]


def build_normalized_sound_count_command(tool_path: str, path: str) -> List[str]:
    """Return the read-only probe that counts the normalized source sound.

    The same normalizer chain the writer uses runs once over the admitted source
    clip's first sound stream and stops at the null sink. ``astats`` prints the
    total number of normalized samples at its end, so the sample range is an
    observation of the same chain, not an extrapolation from a header duration.
    """
    return [
        tool_path,
        "-hide_banner",
        "-nostdin",
        "-v", "info",
        "-nostats",
        "-i", path,
        "-filter_complex",
        (
            f"[0:a:0]{clip_normalizer.AUDIO_NORMALIZER},"
            "astats=metadata=1:reset=0[aud]"
        ),
        "-map", "[aud]",
        "-f", "null",
        "-",
    ]


def _parse_exact_decimal(text: str) -> Optional[Fraction]:
    """Parse an ffprobe decimal second string as an exact Fraction."""
    if text is None:
        return None
    stripped = str(text).strip()
    if not stripped or stripped == "N/A":
        return None
    try:
        decimal = Decimal(stripped)
    except (InvalidOperation, ValueError):
        return None
    if not decimal.is_finite():
        return None
    return Fraction(decimal)


def _parse_time_base(text: str) -> Optional[Fraction]:
    """Parse an ffprobe time base such as ``1/1000`` as an exact Fraction."""
    if text is None:
        return None
    pieces = str(text).strip().split("/")
    if len(pieces) != 2:
        return None
    try:
        numerator = int(pieces[0])
        denominator = int(pieces[1])
    except (TypeError, ValueError):
        return None
    if numerator <= 0 or denominator <= 0:
        return None
    return Fraction(numerator, denominator)


def _parse_exact_integer(text: str) -> Optional[int]:
    """Parse an ffprobe integer field, returning None for N/A or malformed."""
    if text is None:
        return None
    stripped = str(text).strip()
    if not stripped or stripped == "N/A":
        return None
    try:
        return int(stripped)
    except (TypeError, ValueError):
        return None


def _parse_source_record(
    text: str,
) -> Tuple[Optional[str], Dict[str, str], bool]:
    """Parse one compact ffprobe record into its section and key/value fields."""
    stripped = (text or "").strip()
    if not stripped:
        return None, {}, False
    if stripped.startswith("["):
        # ffprobe prefixes container diagnostics with "[format @ ...]"; they
        # are not records, and the structured records still have to arrive.
        return None, {}, False
    pieces = stripped.split("|")
    section = pieces[0].strip()
    if section not in ("format", "stream", "packet", "frame"):
        return None, {}, True
    fields: Dict[str, str] = {}
    malformed = False
    for piece in pieces[1:]:
        if piece == "":
            continue
        key, separator, value = piece.partition("=")
        if not separator:
            malformed = True
            continue
        fields[key.strip()] = value.strip()
    return section, fields, malformed


# A value a caller passes to mean "nobody gave me this". It is deliberately not
# ``None``, because ``None`` is a real answer about a picture shape: the survey
# looked and could not read it.
_SHAPE_NOT_GIVEN = object()


# ---------------------------------------------------------------------------
# The day note
# ---------------------------------------------------------------------------

class NoteError(Exception):
    """Raised when the day note cannot be trusted, so no work is done.

    A line this program does not understand is not skipped: guessing which file
    it referred to could fix a file twice, and fixing twice degrades the sound.
    Refusing and asking a human to look is the honest answer.
    """


class IndexRebuildToolGone(Exception):
    """Raised when the index-rebuild program passed its startup check and stopped.

    This is the one ending that is a machine fault rather than a verdict on the
    Clips: the program could be started at the beginning of the run and cannot be
    started now. It stops that person's day and nothing else, because marking
    anything done under a broken tool would be a lie.
    """


class LadderExhausted(Exception):
    """Raised when the ladder is asked for a step it may not take.

    The guard below is what makes "at most seven steps per Clip" a fact the
    program keeps rather than a claim about its own control flow. It should
    never fire: every rung is offered where the design puts it. If a change ever
    lets a ladder loop, this stops it and the person's day ends unfinished with
    everything kept, instead of a run that never ends.
    """


class PictureRescueFailed(Exception):
    """Raised when the black picture a rescued Clip needs cannot be delivered.

    ``kind`` separates a failed write from a written Built Picture that was
    refused by its own check or whose proof was unavailable. The sound was
    proved real, so in every case the person's day stops with the Original
    exactly as it was found, no Clip spends one of its attempts, and the
    report says which thing happened.
    """

    def __init__(self, message: str, *, kind: str = "refused"):
        super().__init__(message)
        self.kind = kind


class StagedInputChanged(Exception):
    """The Android staged input changed before a verdict or a commitment."""


class RepairUnavailable(Exception):
    """A repair capability an answer would need is not available on Android."""


class MutationGuardDenied(Exception):
    """Raised when a protected mutation may not write.

    The guard's yielded acquisition Boolean is the authority: a denied guard
    never lets the mutation body run, so a publication, disposal or note write
    cannot happen while a force stop owns the guarded step. The run stops
    without writing a verdict or a completion record.
    """

    def __init__(self, detail: str = "") -> None:
        self.detail = detail
        message = "the cleanup's protected mutation guard was not obtained"
        if detail:
            message += f" ({detail})"
        super().__init__(message)


class HandoffStopRequested(Exception):
    """Raised when a stop request prevents new work or a new tool launch."""

    def __init__(self, reason: str = "") -> None:
        self.reason = reason or (
            "the cleanup stopped safely for the planned Windows reboot handoff"
        )
        super().__init__(self.reason)


class ClipUnreadable(Exception):
    """Raised when a probe a verdict depends on could not be answered at all.

    This is the third answer beside "it holds something" and "it holds nothing":
    nothing was learned, because the recording tool could not be started or died
    before it answered. It is a machine fault, never a verdict, so it never
    produces an Empty Clip, a Picture Rescue, or a lost Clip: the person's day is
    left unfinished, nothing is marked done, every file stays where it lies, and
    a later run asks the same questions again.
    """


class EvidenceUnavailable(ClipUnreadable):
    """Raised when bounded capture could not safely recover a required fact.

    A broken output read or a clipped decision-bearing record is a machine
    fault, never a complete unanswered measurement: the fallback defaults for a
    clean but silent tool must not be applied to an incomplete feed.
    """


class CorruptSoundClip(Exception):
    """A Clip whose sound bytes are proved corrupt; its Original is kept."""

    def __init__(self, relative: str, detail: str = "") -> None:
        super().__init__(detail or CORRUPT_SOUND_REASON)
        self.relative = relative
        self.detail = detail or CORRUPT_SOUND_REASON


class MachineToolFault(ClipUnreadable):
    """The media tool could not start, timed out, or was cancelled.

    This is always a machine fault: no verdict about any Clip or day file may be
    reached from it, and every Original stays where it lies for a later retry.
    """


# ---------------------------------------------------------------------------
# Bounded evidence reducers for Cleanup tool commands
# ---------------------------------------------------------------------------
# Every migrated Cleanup command folds its output into one fixed-size summary as
# records pass. The diagnostic head/tail is only for humans and is never read
# back for a decision. Literal failure markers are scanned over the whole stream
# with a bounded carry, so a marker outside both diagnostic samples is still
# found and a marker split across chunks is still recognized.

MAX_STREAM_KINDS = 64
MAX_STREAM_KIND_CHARS = 2048
MAX_STREAM_KIND_WORD = 128


class _MarkerScanner:
    """Bounds literal marker detection to a rolling suffix of the stream."""

    def __init__(self, disk_signs, empty_signs) -> None:
        self._disk_signs = tuple(sign.casefold() for sign in disk_signs)
        self._empty_signs = tuple(sign.casefold() for sign in empty_signs)
        longest = max(
            [len(sign) for sign in (*self._disk_signs, *self._empty_signs)] or [1]
        )
        self._carry_chars = max(0, longest - 1)
        self._carry = ""
        self.disk_full = False
        self.empty_sound = False

    def observe(self, text: str) -> None:
        if not text:
            return
        haystack = self._carry + text.casefold()
        if not self.disk_full:
            self.disk_full = any(sign in haystack for sign in self._disk_signs)
        if not self.empty_sound:
            self.empty_sound = any(sign in haystack for sign in self._empty_signs)
        if self._carry_chars:
            self._carry = haystack[-self._carry_chars:]
        else:
            self._carry = ""

    def retained_bytes(self) -> int:
        return (
            len(self._carry) * bounded_capture.TEXT_BYTES_PER_CHAR
            + bounded_capture.STRING_OVERHEAD_BYTES
            + 128
        )


@dataclass(frozen=True)
class _FailureMarkers:
    """The two failure-classification markers shared by evidence shapes."""

    disk_full: bool = False
    empty_sound: bool = False


@dataclass(frozen=True)
class FailureEvidence(_FailureMarkers):
    """Only the failure classification markers."""


@dataclass(frozen=True)
class HeaderEvidence(_FailureMarkers):
    declared_found: bool = False
    declared_span: Optional[float] = None
    span_unsafe: bool = False
    stream_kinds: frozenset = frozenset()
    kinds_unsafe: bool = False
    identity_seen: bool = False
    identity_frame: Optional[clip_normalizer.PictureShape] = None
    identity_codec: str = ""
    identity_unsafe: bool = False


@dataclass(frozen=True)
class DecodeEvidence(HeaderEvidence):
    frame: Optional[int] = None
    out_time_us: Optional[int] = None
    frame_unsafe: bool = False
    time_unsafe: bool = False


@dataclass(frozen=True)
class SoundReadingEvidence(_FailureMarkers):
    out_time_us: Optional[int] = None
    time_unsafe: bool = False


@dataclass(frozen=True)
class SoundPeakEvidence(_FailureMarkers):
    peak: Optional[float] = None
    peak_unsafe: bool = False


@dataclass(frozen=True)
class PictureContentEvidence(DecodeEvidence):
    black_seconds: float = 0.0
    pending_freeze_start: Optional[float] = None
    latest_qualifying_end: Optional[float] = None
    content_unsafe: bool = False


@dataclass(frozen=True)
class SourceHeaderEvidence(_FailureMarkers):
    """Fixed-size exact source timing from the ffprobe header probe.

    All times are exact Fractions in seconds: container start and span, the
    selected picture stream's time base/start/duration, and the first sound
    stream's start/duration when a sound stream exists. ``unsafe`` says the
    report was malformed or cut short and therefore proves nothing.
    """

    format_seen: bool = False
    container_start: Optional[Fraction] = None
    container_duration: Optional[Fraction] = None
    video_seen: bool = False
    video_time_base: Optional[Fraction] = None
    video_start: Optional[Fraction] = None
    video_duration: Optional[Fraction] = None
    audio_seen: bool = False
    audio_time_base: Optional[Fraction] = None
    audio_start: Optional[Fraction] = None
    audio_duration: Optional[Fraction] = None
    audio_sample_rate: Optional[int] = None
    truncated: bool = False
    malformed: bool = False
    unsafe: bool = False


@dataclass(frozen=True)
class SourcePacketsEvidence(_FailureMarkers):
    """Fixed-size summary of the picture presentation packets, in stream ticks.

    No per-picture record is retained: only whether any packet was seen, its
    count, the earliest start and latest end (``pts + duration`` for the last
    presented picture), the sum of durations, and the gaps or overlaps implied
    by comparing the span with that sum. Two deterministic 64-bit endpoint hashes
    make an order-independent multiset invariant over starts against ends, so
    overlapping and gapped intervals that cancel in total duration are still
    marked ``non_tiling``.

    ``sequence_digest`` is a bounded, order-sensitive digest of every presented
    packet's timestamp, duration, flags and (when the probe asked for it) its
    payload data hash. ``payload_hash_seen`` says every presented packet carried
    a data hash, which is required before two artifacts' picture payloads can be
    compared.
    """

    seen: bool = False
    count: int = 0
    min_start_ticks: Optional[int] = None
    max_end_ticks: Optional[int] = None
    total_duration_ticks: Optional[int] = None
    min_duration_ticks: Optional[int] = None
    max_duration_ticks: Optional[int] = None
    max_end_duration_ticks: Optional[int] = None
    gap_ticks: int = 0
    overlap_ticks: int = 0
    endpoint_hash_a: int = 0
    endpoint_hash_b: int = 0
    expected_hash_a: int = 0
    expected_hash_b: int = 0
    non_tiling: bool = False
    tiling_mismatch_ticks: Optional[int] = None
    tiling_unbounded: bool = False
    truncated: bool = False
    malformed: bool = False
    unsafe: bool = False
    sequence_digest: str = ""
    payload_hash_seen: bool = False


@dataclass(frozen=True)
class SourcePictureFramesEvidence(_FailureMarkers):
    """Fixed-size summary of the decoded presented picture timestamps.

    No per-picture timestamps are retained. The count, first and last
    timestamps and one ordered digest are enough to verify a bounded
    one-to-one match against independently proved presentation starts.
    """

    seen: bool = False
    count: int = 0
    first_pts: Optional[int] = None
    last_pts: Optional[int] = None
    sequence_digest: str = ""
    ordering_unsafe: bool = False
    truncated: bool = False
    malformed: bool = False
    unsafe: bool = False


SOURCE_AUDIO_FRAME_GAP_LIMIT = 1024
SOURCE_PACKET_TILING_ENDPOINT_LIMIT = 256


@dataclass(frozen=True)
class SourceAudioFramesEvidence(_FailureMarkers):
    """Complete decoded source sound frames on the effective sample timeline.

    Every decoded frame contributes its effective presentation start time
    (``pts`` in sample units at its own sample rate) and its exact decoded
    sample count. The summary folds the ordered frame run without keeping a
    per-frame list: total decoded samples, first start, last end, total frame
    duration, net gap/overlap and the largest consecutive gap/overlap. A
    malformed, cut-short or mixed-rate report proves nothing.
    """

    seen: bool = False
    frame_count: int = 0
    total_samples: int = 0
    sample_rate: int = 0
    first_start: Optional[Fraction] = None
    end: Optional[Fraction] = None
    total_duration: Fraction = Fraction(0)
    gap: Fraction = Fraction(0)
    overlap: Fraction = Fraction(0)
    max_gap: Fraction = Fraction(0)
    max_overlap: Fraction = Fraction(0)
    mixed_rate: bool = False
    out_of_order: bool = False
    gaps: Tuple[Tuple[Fraction, Fraction], ...] = ()
    gaps_truncated: bool = False
    overlaps: Tuple[Tuple[Fraction, Fraction], ...] = ()
    overlaps_truncated: bool = False
    truncated: bool = False
    malformed: bool = False
    unsafe: bool = False


@dataclass(frozen=True)
class NormalizedSoundEvidence(_FailureMarkers):
    """The normalized source sound's observed sample count from astats."""

    samples: Optional[int] = None
    unsafe: bool = False


@dataclass(frozen=True)
class SoundOverlapEvidence(_FailureMarkers):
    """Bounded decoded sound metrics over one overlap window."""

    samples: Optional[int] = None
    rms_db: Optional[float] = None
    peak_db: Optional[float] = None
    zero_crossings_rate: Optional[float] = None
    unsafe: bool = False


def _truncated_key_at_risk(text: str, keys: Sequence[str]) -> bool:
    """True when a clipped record's visible part could be a decision key line."""
    if "=" in text:
        return text.split("=", 1)[0].strip() in keys
    stripped = text.strip()
    if not stripped:
        return False
    return any(key == stripped or key.startswith(stripped) for key in keys)


def _truncated_keyword_at_risk(text: str, keyword: str) -> bool:
    """True when a clipped record contains or may continue *keyword*."""
    if keyword in text:
        return True
    limit = min(len(text), len(keyword) - 1)
    for size in range(1, limit + 1):
        if text[-size:] == keyword[:size]:
            return True
    return False


def _parse_progress_value(text: str) -> Tuple[Optional[str], Optional[str]]:
    key, separator, value = text.partition("=")
    if not separator:
        return None, None
    return key.strip(), value.strip()


def _malformed_stream_line(text: str) -> bool:
    """True for a stream-header-shaped line whose kind could not be read."""
    return (
        re.search(
            r"Stream #\d+:\d+(?:\[[^\]]*\])?(?:\([^)]*\))?\s*:", text
        )
        is not None
        and _STREAM_KIND_PATTERN.search(text) is None
    )


def _unparseable_progress_value(value: str) -> bool:
    """A bare malformed value is a broken report; ffmpeg's log lines have spaces."""
    return value != "N/A" and not any(character.isspace() for character in value)


class _ToolEvidenceReducer:
    """Base for purpose reducers: marker scan plus fixed-size facts."""

    def __init__(self) -> None:
        self._markers = _MarkerScanner(DISK_FULL_SIGNS, EMPTY_SOUND_SIGNS)

    def stream(self, text: str) -> None:
        self._markers.observe(text)

    def record(self, text: str, truncated: bool) -> None:  # pragma: no cover - base
        raise NotImplementedError

    def retained_bytes(self) -> int:
        return self._markers.retained_bytes() + 128


class FailureFactsReducer(_ToolEvidenceReducer):
    """Only the failure classification markers, no structured measurement."""

    def record(self, text: str, truncated: bool) -> None:
        return None

    def facts(self) -> FailureEvidence:
        return FailureEvidence(
            disk_full=self._markers.disk_full,
            empty_sound=self._markers.empty_sound,
        )


class HeaderFactsReducer(_ToolEvidenceReducer):
    """The file's own header: declared span, stream kinds and picture identity."""

    def __init__(self) -> None:
        super().__init__()
        self._declared_found = False
        self._declared_span: Optional[float] = None
        self._span_unsafe = False
        self._kinds: set = set()
        self._kind_chars = 0
        self._kinds_unsafe = False
        self._identity_seen = False
        self._identity_frame = None
        self._identity_codec = ""
        self._identity_unsafe = False

    def _record_header(self, text: str, truncated: bool) -> None:
        if truncated:
            if not self._declared_found and _truncated_keyword_at_risk(
                text, "Duration:"
            ):
                self._span_unsafe = True
            if _truncated_keyword_at_risk(text, "Stream #"):
                self._kinds_unsafe = True
            if not self._identity_seen and _truncated_keyword_at_risk(
                text, "Video:"
            ):
                self._identity_unsafe = True
            return
        if not self._declared_found:
            matched = _DECLARED_SPAN_PATTERN.search(text)
            if matched is not None:
                self._declared_found = True
                hours, minutes, seconds = matched.groups()
                span = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
                self._declared_span = span if span > 0.0 else None
            elif "Duration:" in text and "N/A" not in text:
                self._span_unsafe = True
        kinds_found = _STREAM_KIND_PATTERN.findall(text)
        if not kinds_found and _malformed_stream_line(text):
            self._kinds_unsafe = True
        for kind in kinds_found:
            if kind in self._kinds:
                continue
            if (
                len(self._kinds) >= MAX_STREAM_KINDS
                or len(kind) > MAX_STREAM_KIND_WORD
                or self._kind_chars + len(kind) > MAX_STREAM_KIND_CHARS
            ):
                self._kinds_unsafe = True
                continue
            self._kinds.add(kind)
            self._kind_chars += len(kind)
        if not self._identity_seen:
            matched = _VIDEO_LINE_PATTERN.search(text)
            if matched is not None:
                self._identity_seen = True
                codec_word = matched.group(1).casefold()
                if codec_word in H265_CODEC_WORDS:
                    self._identity_codec = clip_normalizer.FAMILY_H265
                elif codec_word in H264_CODEC_WORDS:
                    self._identity_codec = clip_normalizer.FAMILY_H264
                else:
                    self._identity_codec = ""
                size = _FRAME_SIZE_PATTERN.search(matched.group(0))
                self._identity_frame = (
                    clip_normalizer.PictureShape(
                        int(size.group(1)), int(size.group(2))
                    )
                    if size is not None
                    else None
                )
            elif "Video:" in text:
                self._identity_unsafe = True

    def record(self, text: str, truncated: bool) -> None:
        self._record_header(text, truncated)

    def _header_fields(self) -> dict:
        return dict(
            declared_found=self._declared_found,
            declared_span=self._declared_span,
            span_unsafe=self._span_unsafe,
            stream_kinds=frozenset(self._kinds),
            kinds_unsafe=self._kinds_unsafe,
            identity_seen=self._identity_seen,
            identity_frame=self._identity_frame,
            identity_codec=self._identity_codec,
            identity_unsafe=self._identity_unsafe,
            disk_full=self._markers.disk_full,
            empty_sound=self._markers.empty_sound,
        )

    def facts(self) -> HeaderEvidence:
        return HeaderEvidence(**self._header_fields())

    def retained_bytes(self) -> int:
        kinds = sum(
            len(kind) * bounded_capture.TEXT_BYTES_PER_CHAR
            + bounded_capture.STRING_OVERHEAD_BYTES
            for kind in self._kinds
        )
        return super().retained_bytes() + 512 + kinds + len(self._kinds) * 16


class _ProgressEvidenceMixin:
    def _init_progress(self) -> None:
        self._frame: Optional[int] = None
        self._out_time_us: Optional[int] = None
        self._frame_unsafe = False
        self._time_unsafe = False

    def _record_progress(self, text: str, truncated: bool) -> None:
        if truncated:
            if _truncated_key_at_risk(text, ("frame", "out_time_us")):
                if "=" in text:
                    key = text.split("=", 1)[0].strip()
                    if key == "frame":
                        self._frame_unsafe = True
                    elif key == "out_time_us":
                        self._time_unsafe = True
                else:
                    stripped = text.strip()
                    if stripped:
                        if "frame".startswith(stripped):
                            self._frame_unsafe = True
                        if "out_time_us".startswith(stripped):
                            self._time_unsafe = True
            return
        key, value = _parse_progress_value(text)
        if key is None or value is None:
            return
        if key == "frame":
            if value.isdigit():
                try:
                    self._frame = int(value)
                except ValueError:
                    self._frame_unsafe = True
            elif _unparseable_progress_value(value):
                self._frame_unsafe = True
        elif key == "out_time_us":
            if value.isdigit():
                try:
                    self._out_time_us = int(value)
                except ValueError:
                    self._time_unsafe = True
            elif _unparseable_progress_value(value):
                self._time_unsafe = True


class DecodeFactsReducer(HeaderFactsReducer, _ProgressEvidenceMixin):
    """Picture progress plus the stream header printed by the same decode."""

    def __init__(self) -> None:
        super().__init__()
        self._init_progress()

    def record(self, text: str, truncated: bool) -> None:
        self._record_header(text, truncated)
        self._record_progress(text, truncated)

    def facts(self) -> DecodeEvidence:
        return DecodeEvidence(
            frame=self._frame,
            out_time_us=self._out_time_us,
            frame_unsafe=self._frame_unsafe,
            time_unsafe=self._time_unsafe,
            **self._header_fields(),
        )

    def retained_bytes(self) -> int:
        return super().retained_bytes() + 128


class SoundReadingReducer(_ToolEvidenceReducer, _ProgressEvidenceMixin):
    """Only the sound decode's own reported time."""

    def __init__(self) -> None:
        super().__init__()
        self._init_progress()

    def record(self, text: str, truncated: bool) -> None:
        self._record_progress(text, truncated)

    def facts(self) -> SoundReadingEvidence:
        return SoundReadingEvidence(
            out_time_us=self._out_time_us,
            time_unsafe=self._time_unsafe,
            disk_full=self._markers.disk_full,
            empty_sound=self._markers.empty_sound,
        )

    def retained_bytes(self) -> int:
        return super().retained_bytes() + 128


class SoundPeakReducer(_ToolEvidenceReducer):
    """The last max_volume answer, including -inf dB."""

    def __init__(self) -> None:
        super().__init__()
        self._peak: Optional[float] = None
        self._peak_unsafe = False

    def record(self, text: str, truncated: bool) -> None:
        if truncated:
            if _truncated_keyword_at_risk(text, "max_volume:"):
                self._peak_unsafe = True
            return
        for matched in re.finditer(r"max_volume:", text):
            rest = text[matched.end():].lstrip()
            if re.match(r"-?(?:\d+(?:\.\d+)?|inf)\s*dB(?![A-Za-z0-9_])", rest) is None:
                self._peak_unsafe = True
                break
        found = _MAX_VOLUME_PATTERN.findall(text)
        if not found:
            return
        value = found[-1]
        try:
            if value.lstrip("-").startswith("inf"):
                self._peak = (
                    float("-inf") if value.startswith("-") else float("inf")
                )
            else:
                self._peak = float(value)
        except (ValueError, OverflowError):
            self._peak_unsafe = True

    def facts(self) -> SoundPeakEvidence:
        return SoundPeakEvidence(
            peak=self._peak,
            peak_unsafe=self._peak_unsafe,
            disk_full=self._markers.disk_full,
            empty_sound=self._markers.empty_sound,
        )

    def retained_bytes(self) -> int:
        return super().retained_bytes() + 128


class PictureContentReducer(DecodeFactsReducer):
    """Picture progress plus black sum and compressed freeze evidence."""

    def __init__(self) -> None:
        super().__init__()
        self._black_seconds = 0.0
        self._pending_freeze_start: Optional[float] = None
        self._latest_qualifying_end: Optional[float] = None
        self._content_unsafe = False

    def record(self, text: str, truncated: bool) -> None:
        super().record(text, truncated)
        if truncated:
            if any(
                _truncated_keyword_at_risk(text, keyword)
                for keyword in ("black_duration:", "freeze_start:", "freeze_end:")
            ):
                self._content_unsafe = True
            return
        for matched in re.finditer(r"black_duration:", text):
            rest = text[matched.end():].lstrip()
            if re.match(r"\d+(?:\.\d+)?(?=\s|$)", rest) is None:
                self._content_unsafe = True
                break
        for matched in re.finditer(r"freeze_(?:start|end):", text):
            rest = text[matched.end():].lstrip()
            if re.match(r"-?\d+(?:\.\d+)?(?=\s|$)", rest) is None:
                self._content_unsafe = True
                break
        black_found = _BLACK_SECONDS_PATTERN.findall(text)
        for value in black_found:
            try:
                self._black_seconds += float(value)
            except (ValueError, OverflowError):
                self._content_unsafe = True
        freeze_found = _FREEZE_PATTERN.findall(text)
        for kind, value in freeze_found:
            try:
                number = float(value)
            except (ValueError, OverflowError):
                self._content_unsafe = True
                continue
            if kind == "start":
                self._pending_freeze_start = number
            elif self._pending_freeze_start is not None:
                start = self._pending_freeze_start
                end = number
                if start <= EMPTY_FREEZE_START_SECONDS and (
                    self._latest_qualifying_end is None
                    or end > self._latest_qualifying_end
                ):
                    self._latest_qualifying_end = end
                self._pending_freeze_start = None

    def facts(self) -> PictureContentEvidence:
        return PictureContentEvidence(
            frame=self._frame,
            out_time_us=self._out_time_us,
            frame_unsafe=self._frame_unsafe,
            time_unsafe=self._time_unsafe,
            black_seconds=self._black_seconds,
            pending_freeze_start=self._pending_freeze_start,
            latest_qualifying_end=self._latest_qualifying_end,
            content_unsafe=self._content_unsafe,
            **self._header_fields(),
        )

    def retained_bytes(self) -> int:
        return super().retained_bytes() + 256


class SourceHeaderReducer(_ToolEvidenceReducer):
    """Folds the compact ffprobe header report into exact fixed-size facts."""

    def __init__(self) -> None:
        super().__init__()
        self._format_seen = False
        self._container_start: Optional[Fraction] = None
        self._container_duration: Optional[Fraction] = None
        self._video_seen = False
        self._video_time_base: Optional[Fraction] = None
        self._video_start: Optional[Fraction] = None
        self._video_duration: Optional[Fraction] = None
        self._audio_seen = False
        self._audio_time_base: Optional[Fraction] = None
        self._audio_start: Optional[Fraction] = None
        self._audio_duration: Optional[Fraction] = None
        self._audio_sample_rate: Optional[int] = None
        self._truncated = False
        self._malformed = False

    def _stream_timing(
        self, fields: Dict[str, str]
    ) -> Tuple[Optional[Fraction], Optional[Fraction], Optional[Fraction], bool]:
        malformed = False
        time_base = _parse_time_base(fields.get("time_base", ""))
        if time_base is None and "time_base" in fields and fields.get("time_base") != "N/A":
            malformed = True
        start: Optional[Fraction] = None
        start_pts_raw = fields.get("start_pts")
        if start_pts_raw is not None and start_pts_raw != "N/A":
            ticks = _parse_exact_integer(start_pts_raw)
            if ticks is not None and time_base is not None:
                start = ticks * time_base
            else:
                malformed = True
        if start is None and "start_time" in fields and fields.get("start_time") != "N/A":
            start = _parse_exact_decimal(fields["start_time"])
            if start is None:
                malformed = True
        duration: Optional[Fraction] = None
        duration_ts_raw = fields.get("duration_ts")
        if duration_ts_raw is not None and duration_ts_raw != "N/A":
            ticks = _parse_exact_integer(duration_ts_raw)
            if ticks is not None and time_base is not None:
                duration = ticks * time_base
            else:
                malformed = True
        if duration is None and "duration" in fields and fields.get("duration") != "N/A":
            duration = _parse_exact_decimal(fields["duration"])
            if duration is None:
                malformed = True
        if duration is not None and duration < 0:
            malformed = True
        return time_base, start, duration, malformed

    def record(self, text: str, truncated: bool) -> None:
        if truncated:
            self._truncated = True
            return
        section, fields, malformed = _parse_source_record(text)
        if malformed:
            self._malformed = True
        if section is None:
            return
        if section == "format":
            self._format_seen = True
            if "start_time" in fields:
                if fields["start_time"] == "N/A":
                    pass
                else:
                    value = _parse_exact_decimal(fields["start_time"])
                    if value is None:
                        self._malformed = True
                    else:
                        self._container_start = value
            if "duration" in fields:
                if fields["duration"] == "N/A":
                    pass
                else:
                    value = _parse_exact_decimal(fields["duration"])
                    if value is None:
                        self._malformed = True
                    else:
                        self._container_duration = value
            return
        if section != "stream":
            return
        codec_type = fields.get("codec_type", "").casefold()
        if not codec_type:
            self._malformed = True
            return
        if codec_type == "video" and not self._video_seen:
            self._video_seen = True
            tb, start, duration, bad = self._stream_timing(fields)
            self._video_time_base = tb
            self._video_start = start
            self._video_duration = duration
            self._malformed = self._malformed or bad
        elif codec_type == "audio" and not self._audio_seen:
            self._audio_seen = True
            tb, start, duration, bad = self._stream_timing(fields)
            self._audio_time_base = tb
            self._audio_start = start
            self._audio_duration = duration
            raw_rate = fields.get("sample_rate")
            if raw_rate is not None and raw_rate != "N/A":
                rate = _parse_exact_integer(raw_rate)
                if rate is None or rate <= 0:
                    self._malformed = True
                else:
                    self._audio_sample_rate = rate
            self._malformed = self._malformed or bad

    def facts(self) -> SourceHeaderEvidence:
        return SourceHeaderEvidence(
            format_seen=self._format_seen,
            container_start=self._container_start,
            container_duration=self._container_duration,
            video_seen=self._video_seen,
            video_time_base=self._video_time_base,
            video_start=self._video_start,
            video_duration=self._video_duration,
            audio_seen=self._audio_seen,
            audio_time_base=self._audio_time_base,
            audio_start=self._audio_start,
            audio_duration=self._audio_duration,
            audio_sample_rate=self._audio_sample_rate,
            truncated=self._truncated,
            malformed=self._malformed,
            unsafe=self._truncated or self._malformed,
            disk_full=self._markers.disk_full,
            empty_sound=self._markers.empty_sound,
        )

    def retained_bytes(self) -> int:
        return super().retained_bytes() + 384


_ENDPOINT_HASH_MASK = (1 << 64) - 1
_ENDPOINT_HASH_SEEDS = (0x9E3779B97F4A7C15, 0xD1B54A32D192ED03)


def _packet_endpoint_hash(value: int, seed: int) -> int:
    """Return a deterministic 64-bit hash of one integer endpoint tick."""
    x = (int(value) + seed) & _ENDPOINT_HASH_MASK
    x ^= x >> 30
    x = (x * 0xBF58476D1CE4E5B9) & _ENDPOINT_HASH_MASK
    x ^= x >> 27
    x = (x * 0x94D049BB133111EB) & _ENDPOINT_HASH_MASK
    x ^= x >> 31
    return x & _ENDPOINT_HASH_MASK


class SourcePacketsReducer(_ToolEvidenceReducer):
    """Folds presented packet intervals into one fixed-size summary.

    A packet marked discarded by the container's edit list is not presented
    content: ffprobe's own ``D`` flag is independent evidence that its interval
    was trimmed, so it is left out of the count, span, duration and tiling
    check. Packets arriving out of decode order still tile by presentation
    time because the summary is order-independent.
    """

    def __init__(self) -> None:
        super().__init__()
        self._seen = False
        self._count = 0
        self._min_start: Optional[int] = None
        self._max_end: Optional[int] = None
        self._min_duration: Optional[int] = None
        self._max_duration: Optional[int] = None
        self._max_end_duration: Optional[int] = None
        self._total_duration = 0
        self._endpoint_diff_a = 0
        self._endpoint_diff_b = 0
        self._truncated = False
        self._malformed = False
        self._tiling_endpoints: set = set()
        self._tiling_unbounded = False
        self._sequence = hashlib.blake2b(digest_size=16)
        self._payload_hashes_complete = True

    def record(self, text: str, truncated: bool) -> None:
        if truncated:
            self._truncated = True
            return
        section, fields, malformed = _parse_source_record(text)
        if malformed:
            self._malformed = True
        if section is None:
            return
        if section != "packet":
            return
        pts = _parse_exact_integer(fields.get("pts"))
        duration = _parse_exact_integer(fields.get("duration"))
        if pts is None or duration is None or duration <= 0:
            self._malformed = True
            return
        if "D" in fields.get("flags", ""):
            return
        end = pts + duration
        flags = fields.get("flags", "")
        data_hash = fields.get("data_hash", "")
        if not data_hash:
            self._payload_hashes_complete = False
        self._sequence.update(
            f"{pts}|{duration}|{flags}|{data_hash}\n".encode("utf-8")
        )
        for endpoint in (pts, end):
            if endpoint in self._tiling_endpoints:
                self._tiling_endpoints.discard(endpoint)
            elif (
                len(self._tiling_endpoints)
                < SOURCE_PACKET_TILING_ENDPOINT_LIMIT
            ):
                self._tiling_endpoints.add(endpoint)
            else:
                self._tiling_unbounded = True
        self._seen = True
        self._count += 1
        if self._min_start is None or pts < self._min_start:
            self._min_start = pts
        if self._max_end is None or end > self._max_end:
            self._max_end = end
            self._max_end_duration = duration
        elif end == self._max_end:
            if self._max_end_duration is not None and duration > self._max_end_duration:
                self._max_end_duration = duration
        if self._min_duration is None or duration < self._min_duration:
            self._min_duration = duration
        if self._max_duration is None or duration > self._max_duration:
            self._max_duration = duration
        self._total_duration += duration
        seed_a, seed_b = _ENDPOINT_HASH_SEEDS
        self._endpoint_diff_a = (
            self._endpoint_diff_a
            + _packet_endpoint_hash(pts, seed_a)
            - _packet_endpoint_hash(end, seed_a)
        ) & _ENDPOINT_HASH_MASK
        self._endpoint_diff_b = (
            self._endpoint_diff_b
            + _packet_endpoint_hash(pts, seed_b)
            - _packet_endpoint_hash(end, seed_b)
        ) & _ENDPOINT_HASH_MASK

    def facts(self) -> SourcePacketsEvidence:
        if self._count > 0 and self._min_start is not None and self._max_end is not None:
            span = self._max_end - self._min_start
            total = self._total_duration
            gap = max(0, span - total)
            overlap = max(0, total - span)
            seed_a, seed_b = _ENDPOINT_HASH_SEEDS
            expected_a = (
                _packet_endpoint_hash(self._min_start, seed_a)
                - _packet_endpoint_hash(self._max_end, seed_a)
            ) & _ENDPOINT_HASH_MASK
            expected_b = (
                _packet_endpoint_hash(self._min_start, seed_b)
                - _packet_endpoint_hash(self._max_end, seed_b)
            ) & _ENDPOINT_HASH_MASK
            non_tiling = (
                self._endpoint_diff_a != expected_a
                or self._endpoint_diff_b != expected_b
            )
        else:
            gap = 0
            overlap = 0
            expected_a = expected_b = 0
            non_tiling = False
        tiling_mismatch = None
        if self._seen and not self._tiling_unbounded:
            points = sorted(self._tiling_endpoints)
            odd_length = 0
            for index in range(0, len(points) - 1, 2):
                odd_length += points[index + 1] - points[index]
            span = (self._max_end - self._min_start) if self._max_end is not None and self._min_start is not None else 0
            tiling_mismatch = max(0, span - odd_length)
        return SourcePacketsEvidence(
            seen=self._seen,
            count=self._count,
            min_start_ticks=self._min_start,
            max_end_ticks=self._max_end,
            total_duration_ticks=self._total_duration if self._seen else None,
            min_duration_ticks=self._min_duration,
            max_duration_ticks=self._max_duration,
            max_end_duration_ticks=self._max_end_duration,
            gap_ticks=gap,
            overlap_ticks=overlap,
            endpoint_hash_a=self._endpoint_diff_a,
            endpoint_hash_b=self._endpoint_diff_b,
            expected_hash_a=expected_a,
            expected_hash_b=expected_b,
            non_tiling=non_tiling,
            tiling_mismatch_ticks=tiling_mismatch,
            tiling_unbounded=self._tiling_unbounded,
            truncated=self._truncated,
            malformed=self._malformed,
            unsafe=self._truncated or self._malformed,
            sequence_digest=self._sequence.hexdigest() if self._seen else "",
            payload_hash_seen=bool(
                self._seen and self._payload_hashes_complete
            ),
            disk_full=self._markers.disk_full,
            empty_sound=self._markers.empty_sound,
        )

    def retained_bytes(self) -> int:
        return super().retained_bytes() + 480


class SourcePictureFramesReducer(_ToolEvidenceReducer):
    """Folds decoded presented picture timestamps into fixed-size facts."""

    def __init__(self) -> None:
        super().__init__()
        self._seen = False
        self._count = 0
        self._first_pts: Optional[int] = None
        self._last_pts: Optional[int] = None
        self._ordering_unsafe = False
        self._truncated = False
        self._malformed = False
        self._sequence = hashlib.blake2b(digest_size=16)

    def record(self, text: str, truncated: bool) -> None:
        if truncated:
            self._truncated = True
            return
        section, fields, malformed = _parse_source_record(text)
        if malformed:
            self._malformed = True
        if section is None:
            return
        if section != "frame":
            return
        pts = _parse_exact_integer(fields.get("pts"))
        best_effort = _parse_exact_integer(fields.get("best_effort_timestamp"))
        if pts is None or best_effort is None or pts != best_effort:
            self._malformed = True
            return
        if self._last_pts is not None and pts <= self._last_pts:
            self._ordering_unsafe = True
        self._seen = True
        self._count += 1
        if self._first_pts is None:
            self._first_pts = pts
        self._last_pts = pts
        self._sequence.update(f"{pts}\n".encode("utf-8"))

    def facts(self) -> SourcePictureFramesEvidence:
        return SourcePictureFramesEvidence(
            seen=self._seen,
            count=self._count,
            first_pts=self._first_pts,
            last_pts=self._last_pts,
            sequence_digest=self._sequence.hexdigest() if self._seen else "",
            ordering_unsafe=self._ordering_unsafe,
            truncated=self._truncated,
            malformed=self._malformed,
            unsafe=self._truncated or self._malformed or self._ordering_unsafe,
            disk_full=self._markers.disk_full,
            empty_sound=self._markers.empty_sound,
        )

    def retained_bytes(self) -> int:
        return super().retained_bytes() + 320


class SourceAudioFramesReducer(_ToolEvidenceReducer):
    """Fold the complete ``ashowinfo`` decoded source sound frame report."""

    _PTS = re.compile(r"\bpts:(-?\d+)")
    _RATE = re.compile(r"\brate:(\d+)")
    _SAMPLES = re.compile(r"\bnb_samples:(\d+)")

    def __init__(self) -> None:
        super().__init__()
        self._seen = False
        self._count = 0
        self._total_samples = 0
        self._rate: Optional[int] = None
        self._mixed_rate = False
        self._first_start: Optional[Fraction] = None
        self._min_start: Optional[Fraction] = None
        self._max_end: Optional[Fraction] = None
        self._total_duration = Fraction(0)
        self._prev_start: Optional[Fraction] = None
        self._prev_end: Optional[Fraction] = None
        self._max_gap = Fraction(0)
        self._max_overlap = Fraction(0)
        self._gaps: list = []
        self._gaps_truncated = False
        self._overlaps: list = []
        self._overlaps_truncated = False
        self._out_of_order = False
        self._truncated = False
        self._malformed = False

    def record(self, text: str, truncated: bool) -> None:
        if truncated:
            if any(
                token in text
                for token in ("ashowinfo", "nb_samples", "pts:", "rate:")
            ):
                self._truncated = True
            return
        if "nb_samples:" not in text or "pts:" not in text:
            if "ashowinfo" in text:
                self._malformed = True
            return
        matched_pts = self._PTS.search(text)
        matched_rate = self._RATE.search(text)
        matched_samples = self._SAMPLES.search(text)
        if matched_pts is None or matched_rate is None or matched_samples is None:
            self._malformed = True
            return
        try:
            pts = int(matched_pts.group(1))
            rate = int(matched_rate.group(1))
            samples = int(matched_samples.group(1))
        except ValueError:
            self._malformed = True
            return
        if rate <= 0 or samples <= 0:
            self._malformed = True
            return
        if self._rate is None:
            self._rate = rate
        elif rate != self._rate:
            self._mixed_rate = True
        start = Fraction(pts, rate)
        end = start + Fraction(samples, rate)
        if self._first_start is None:
            self._first_start = start
        if self._min_start is None or start < self._min_start:
            self._min_start = start
        if self._max_end is None or end > self._max_end:
            self._max_end = end
        if self._prev_end is not None:
            delta = start - self._prev_end
            if delta > self._max_gap:
                self._max_gap = delta
            if delta > 0:
                if len(self._gaps) < SOURCE_AUDIO_FRAME_GAP_LIMIT:
                    self._gaps.append((self._prev_end, start))
                else:
                    self._gaps_truncated = True
            if delta < 0:
                if len(self._overlaps) < SOURCE_AUDIO_FRAME_GAP_LIMIT:
                    self._overlaps.append((start, self._prev_end))
                else:
                    self._overlaps_truncated = True
            if -delta > self._max_overlap:
                self._max_overlap = -delta
        if self._prev_start is not None and start < self._prev_start:
            self._out_of_order = True
        self._prev_start = start
        self._prev_end = end
        self._seen = True
        self._count += 1
        self._total_samples += samples
        self._total_duration += Fraction(samples, rate)

    def facts(self) -> SourceAudioFramesEvidence:
        if self._seen and self._min_start is not None and self._max_end is not None:
            span = self._max_end - self._min_start
            gap = max(Fraction(0), span - self._total_duration)
            overlap = max(Fraction(0), self._total_duration - span)
        else:
            gap = overlap = Fraction(0)
        return SourceAudioFramesEvidence(
            seen=self._seen,
            frame_count=self._count,
            total_samples=self._total_samples,
            sample_rate=self._rate or 0,
            first_start=self._first_start,
            end=self._max_end,
            total_duration=self._total_duration,
            gap=gap,
            overlap=overlap,
            max_gap=self._max_gap,
            max_overlap=self._max_overlap,
            mixed_rate=self._mixed_rate,
            out_of_order=self._out_of_order,
            gaps=tuple(self._gaps),
            gaps_truncated=self._gaps_truncated,
            overlaps=tuple(self._overlaps),
            overlaps_truncated=self._overlaps_truncated,
            truncated=self._truncated,
            malformed=self._malformed,
            unsafe=(
                self._truncated
                or self._malformed
                or self._mixed_rate
                or self._markers.disk_full
                or self._markers.empty_sound
            ),
            disk_full=self._markers.disk_full,
            empty_sound=self._markers.empty_sound,
        )

    def retained_bytes(self) -> int:
        return super().retained_bytes() + 384


class NormalizedSoundReducer(_ToolEvidenceReducer):
    """Parse the final normalized sample count from an astats report."""

    def __init__(self) -> None:
        super().__init__()
        self._samples: Optional[int] = None
        self._unsafe = False

    def record(self, text: str, truncated: bool) -> None:
        if truncated:
            if _truncated_keyword_at_risk(text, "Number of samples:"):
                self._unsafe = True
            return
        if "Number of samples:" not in text:
            return
        for matched in re.finditer(r"Number of samples:\s*(\d+)", text):
            try:
                self._samples = int(matched.group(1))
            except ValueError:
                self._unsafe = True
        if re.search(r"Number of samples:\s*(?:\d+)", text) is None:
            self._unsafe = True

    def facts(self) -> NormalizedSoundEvidence:
        return NormalizedSoundEvidence(
            samples=self._samples,
            unsafe=self._unsafe
            or self._markers.disk_full
            or self._markers.empty_sound,
            disk_full=self._markers.disk_full,
            empty_sound=self._markers.empty_sound,
        )

    def retained_bytes(self) -> int:
        return super().retained_bytes() + 96


class SoundOverlapReducer(_ToolEvidenceReducer):
    """Parse bounded decoded-sound metrics over an overlap from astats."""

    _SAMPLES = re.compile(r"Number of samples:\s*(\d+)")
    _RMS = re.compile(r"RMS level dB:\s*(-?\d+(?:\.\d+)?|-?inf)")
    _PEAK = re.compile(r"Peak level dB:\s*(-?\d+(?:\.\d+)?|-?inf)")
    _ZCR = re.compile(r"Zero crossings rate:\s*(-?\d+(?:\.\d+)?)")

    def __init__(self) -> None:
        super().__init__()
        self._samples: Optional[int] = None
        self._rms_db: Optional[float] = None
        self._peak_db: Optional[float] = None
        self._zero_rate: Optional[float] = None
        self._unsafe = False

    def record(self, text: str, truncated: bool) -> None:
        if truncated:
            if any(
                keyword in text
                for keyword in (
                    "Number of samples",
                    "RMS level dB",
                    "Peak level dB",
                    "Zero crossings rate",
                )
            ):
                self._unsafe = True
            return
        matched = self._SAMPLES.search(text)
        if matched is not None:
            self._samples = int(matched.group(1))
        matched = self._RMS.search(text)
        if matched is not None:
            self._rms_db = float(matched.group(1))
        matched = self._PEAK.search(text)
        if matched is not None:
            self._peak_db = float(matched.group(1))
        matched = self._ZCR.search(text)
        if matched is not None:
            self._zero_rate = float(matched.group(1))

    def facts(self) -> SoundOverlapEvidence:
        return SoundOverlapEvidence(
            samples=self._samples,
            rms_db=self._rms_db,
            peak_db=self._peak_db,
            zero_crossings_rate=self._zero_rate,
            unsafe=self._unsafe,
            disk_full=self._markers.disk_full,
            empty_sound=self._markers.empty_sound,
        )

    def retained_bytes(self) -> int:
        return super().retained_bytes() + 128


def parse_sound_overlap(output: str) -> SoundOverlapEvidence:
    """Parse overlap sound metrics from a legacy astats text report."""
    reducer = SoundOverlapReducer()
    reducer.stream(output or "")
    for line in (output or "").splitlines():
        reducer.record(line, False)
    return reducer.facts()


def parse_source_audio_frames(output: str) -> SourceAudioFramesEvidence:
    """Parse a legacy full-text decoded source sound frame report."""
    reducer = SourceAudioFramesReducer()
    reducer.stream(output or "")
    for line in (output or "").splitlines():
        reducer.record(line, False)
    return reducer.facts()


def parse_normalized_sound(output: str) -> NormalizedSoundEvidence:
    """Parse the normalized sample count from a legacy astats text report."""
    reducer = NormalizedSoundReducer()
    reducer.stream(output or "")
    for line in (output or "").splitlines():
        reducer.record(line, False)
    return reducer.facts()


def parse_source_header(output: str) -> SourceHeaderEvidence:
    """Parse a legacy full-text compact ffprobe header report."""
    reducer = SourceHeaderReducer()
    reducer.stream(output or "")
    for line in (output or "").splitlines():
        reducer.record(line, False)
    return reducer.facts()


def parse_source_packets(output: str) -> SourcePacketsEvidence:
    """Parse a legacy full-text compact ffprobe packet report."""
    reducer = SourcePacketsReducer()
    reducer.stream(output or "")
    for line in (output or "").splitlines():
        reducer.record(line, False)
    return reducer.facts()


def parse_source_picture_frames(output: str) -> SourcePictureFramesEvidence:
    """Parse a legacy full-text compact ffprobe decoded-picture report."""
    reducer = SourcePictureFramesReducer()
    reducer.stream(output or "")
    for line in (output or "").splitlines():
        reducer.record(line, False)
    return reducer.facts()


def build_sound_overlap_command(
    tool_path: str,
    path: str,
    *,
    start_sample: int,
    end_sample: int,
    normalize: bool,
) -> List[str]:
    """Return the bounded astats probe over one decoded sound sample window."""
    prefix = (
        f"{clip_normalizer.AUDIO_NORMALIZER},"
        f"{clip_normalizer.SOUND_GAP_FILL},"
        if normalize
        else ""
    )
    chain = (
        f"[0:a:0]{prefix}"
        f"atrim=start_sample={int(start_sample)}:end_sample={int(end_sample)},"
        "astats=metadata=1:reset=0[aud]"
    )
    return [
        tool_path,
        "-hide_banner",
        "-nostdin",
        "-v", "info",
        "-nostats",
        "-i", path,
        "-filter_complex", chain,
        "-map", "[aud]",
        "-ac", "1",
        "-ar", "48000",
        "-f", "null",
        "-",
    ]


def _is_header_command(command: Sequence[str]) -> bool:
    return (
        bool(command)
        and "-i" in command
        and "-progress" not in command
        and "-y" not in command
        and command[-1] != "-"
    )


StatusOnlyReducer = bounded_capture.StatusOnlyReducer


def _is_rebuild_command(arguments: Sequence[str]) -> bool:
    return (
        index_rebuild.QUIET_FLAG in arguments
        and index_rebuild.DESTINATION_FLAG in arguments
    )


def _is_encoder_probe_command(arguments: Sequence[str]) -> bool:
    return (
        bool(arguments)
        and arguments[-1] == "-"
        and "-progress" not in arguments
        and "-frames:v" in arguments
    )


def reducer_for_command(command: Sequence[str]):
    """Return the purpose reducer for one Cleanup media-tool command."""
    arguments = [str(part) for part in command]
    if "-show_entries" in arguments:
        index = arguments.index("-show_entries")
        entries = arguments[index + 1] if index + 1 < len(arguments) else ""
        if "frame=" in entries:
            return SourcePictureFramesReducer()
        if "packet=" in entries:
            return SourcePacketsReducer()
        if "format=" in entries or "stream=" in entries:
            return SourceHeaderReducer()
    if any(
        argument == "volumedetect"
        or argument.startswith("volumedetect=")
        or "volumedetect" in argument.split("=")[0].split(":")
        for argument in arguments
    ):
        return SoundPeakReducer()
    if any("ashowinfo" in argument for argument in arguments):
        return SourceAudioFramesReducer()
    if any(
        "astats=metadata=1:reset=0" in argument for argument in arguments
    ):
        if "-ac" in arguments:
            return SoundOverlapReducer()
        return NormalizedSoundReducer()
    if any(
        "blackdetect" in argument
        for argument in arguments
        if argument.startswith(("blackdetect", "blackdetect=", "lavfi"))
        or "blackdetect=" in argument
    ):
        return PictureContentReducer()
    if "-progress" in arguments:
        if "-vn" in arguments:
            return SoundReadingReducer()
        return DecodeFactsReducer()
    if _is_rebuild_command(arguments) or _is_encoder_probe_command(arguments):
        return StatusOnlyReducer()
    if _is_header_command(command):
        return HeaderFactsReducer()
    return FailureFactsReducer()


def run_bounded_cleanup_command(command: Sequence[str]):
    """Run one ordinary Cleanup command through bounded capture."""
    return bounded_capture.run_bounded_command(
        command, reducer=reducer_for_command(command)
    )


_is_bounded = tool_outcome.is_captured
outcome_diagnostic = tool_outcome.outcome_diagnostic
outcome_return_code = tool_outcome.outcome_return_code
outcome_feed_complete = tool_outcome.outcome_feed_complete
outcome_read_error = tool_outcome.outcome_read_error
outcome_succeeded = tool_outcome.outcome_succeeded


def _require_bounded_complete(outcome, what: str) -> None:
    if not outcome_feed_complete(outcome):
        detail = "output ended early"
        read_error = outcome_read_error(outcome)
        if read_error:
            detail += f": {bounded_capture.bounded_text(read_error)}"
        raise EvidenceUnavailable(
            f"the recording tool's {what} was not complete ({detail})"
        )


def _bounded_facts(outcome, expected_type, report: str):
    """Return the validated complete summary of one bounded outcome."""
    _require_bounded_complete(outcome, report)
    facts = outcome.facts
    if not isinstance(facts, expected_type):
        raise EvidenceUnavailable(f"the {report} had no usable summary")
    return facts


def decoded_facts_from_outcome(outcome) -> Optional[DecodedFacts]:
    if _is_bounded(outcome):
        facts = _bounded_facts(outcome, DecodeEvidence, "picture report")
        if facts.frame_unsafe or facts.time_unsafe:
            raise EvidenceUnavailable(
                "the picture report's frame or time record was cut short"
            )
        if facts.frame is None:
            return None
        return DecodedFacts(
            frame_count=facts.frame,
            seconds=(facts.out_time_us or 0) / 1_000_000,
        )
    return parse_decoded_facts(tool_outcome.legacy_output(outcome))


def sound_reading_from_outcome(outcome) -> SoundReading:
    if _is_bounded(outcome):
        facts = _bounded_facts(outcome, SoundReadingEvidence, "sound report")
        if facts.time_unsafe:
            raise EvidenceUnavailable("the sound report's time record was cut short")
        microseconds = facts.out_time_us
        return_code = outcome_return_code(outcome)
    else:
        output = tool_outcome.legacy_output(outcome)
        microseconds = None
        for line in output.splitlines():
            key, separator, value = line.partition("=")
            if not separator:
                continue
            if key.strip() == "out_time_us" and value.strip().isdigit():
                microseconds = int(value.strip())
        return_code = outcome_return_code(outcome)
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


def sound_peak_from_outcome(outcome) -> Optional[float]:
    if _is_bounded(outcome):
        facts = _bounded_facts(outcome, SoundPeakEvidence, "loudness report")
        if facts.peak_unsafe:
            raise EvidenceUnavailable("the loudness record was cut short")
        return facts.peak
    return parse_sound_peak(tool_outcome.legacy_output(outcome))


def picture_content_from_outcome(
    outcome, length_seconds: float
) -> Optional[PictureContent]:
    if _is_bounded(outcome):
        facts = _bounded_facts(
            outcome, PictureContentEvidence, "picture content report"
        )
        if (
            facts.frame_unsafe
            or facts.time_unsafe
            or facts.content_unsafe
        ):
            raise EvidenceUnavailable(
                "the picture content report was cut short"
            )
        if facts.frame is None or facts.frame <= 0:
            return None
        frozen_from_start = (
            facts.pending_freeze_start is not None
            and facts.pending_freeze_start <= EMPTY_FREEZE_START_SECONDS
        ) or (
            facts.latest_qualifying_end is not None
            and facts.latest_qualifying_end
            >= length_seconds - EMPTY_FREEZE_START_SECONDS
        )
        return PictureContent(
            black_seconds=facts.black_seconds,
            frozen_from_start=frozen_from_start,
        )
    return parse_picture_content(
        tool_outcome.legacy_output(outcome), length_seconds
    )


def declared_span_from_outcome(outcome) -> Optional[float]:
    if _is_bounded(outcome):
        facts = _bounded_facts(outcome, HeaderEvidence, "header report")
        if facts.span_unsafe:
            raise EvidenceUnavailable("the duration record was cut short")
        return facts.declared_span if facts.declared_found else None
    return parse_declared_span(tool_outcome.legacy_output(outcome))


def stream_kinds_from_outcome(outcome) -> frozenset:
    if _is_bounded(outcome):
        facts = _bounded_facts(outcome, HeaderEvidence, "header report")
        if facts.kinds_unsafe:
            raise EvidenceUnavailable("the stream header was cut short")
        return facts.stream_kinds
    return parse_stream_kinds(tool_outcome.legacy_output(outcome))


def picture_identity_from_outcome(outcome) -> PictureIdentity:
    if _is_bounded(outcome):
        facts = _bounded_facts(outcome, HeaderEvidence, "header report")
        if facts.identity_unsafe:
            raise EvidenceUnavailable("the picture stream line was cut short")
        return PictureIdentity(
            frame=facts.identity_frame, codec=facts.identity_codec
        )
    return parse_picture_identity(tool_outcome.legacy_output(outcome))


def _source_facts_from_outcome(outcome, expected_type, report: str, parser):
    """Read one complete, safe source-timing summary from either outcome shape."""
    if _is_bounded(outcome):
        facts = _bounded_facts(outcome, expected_type, report)
    else:
        facts = parser(tool_outcome.legacy_output(outcome))
    if facts.unsafe:
        raise EvidenceUnavailable(f"the {report} was malformed or cut short")
    return facts


def source_header_from_outcome(outcome) -> SourceHeaderEvidence:
    """Return exact source header facts from a bounded or legacy outcome."""
    return _source_facts_from_outcome(
        outcome, SourceHeaderEvidence, "source header report", parse_source_header
    )


def source_packets_from_outcome(outcome) -> SourcePacketsEvidence:
    """Return exact packet-interval summary from a bounded or legacy outcome."""
    return _source_facts_from_outcome(
        outcome, SourcePacketsEvidence, "source packet report", parse_source_packets
    )


def source_picture_frames_from_outcome(
    outcome,
) -> SourcePictureFramesEvidence:
    """Return decoded presented picture timing from a bounded or legacy outcome."""
    return _source_facts_from_outcome(
        outcome,
        SourcePictureFramesEvidence,
        "decoded picture timing report",
        parse_source_picture_frames,
    )


def presentation_packets_evidence(timeline) -> SourcePacketsEvidence:
    """Return tiling packet evidence built from proved presentation intervals."""
    return SourcePacketsEvidence(
        seen=True,
        count=int(timeline.picture_count),
        min_start_ticks=int(timeline.first_start_ticks),
        max_end_ticks=int(timeline.edit_end_ticks),
        total_duration_ticks=int(timeline.total_duration_ticks),
        gap_ticks=0,
        overlap_ticks=0,
        non_tiling=False,
        tiling_mismatch_ticks=0,
        truncated=False,
        malformed=False,
        unsafe=False,
        payload_hash_seen=False,
    )


def source_audio_frames_from_outcome(outcome) -> SourceAudioFramesEvidence:
    """Return the complete decoded source sound frame summary."""
    return _source_facts_from_outcome(
        outcome,
        SourceAudioFramesEvidence,
        "decoded source sound report",
        parse_source_audio_frames,
    )


def normalized_sound_samples_from_outcome(outcome) -> Optional[int]:
    """Return the normalized source sample count from either outcome shape."""
    if _is_bounded(outcome):
        facts = _bounded_facts(
            outcome, NormalizedSoundEvidence, "normalized sound report"
        )
        if facts.unsafe:
            return None
        return facts.samples
    facts = parse_normalized_sound(tool_outcome.legacy_output(outcome))
    if facts.unsafe:
        return None
    return facts.samples


def sound_overlap_from_outcome(outcome) -> SoundOverlapEvidence:
    """Return the decoded overlap metrics from either outcome shape."""
    if _is_bounded(outcome):
        facts = _bounded_facts(
            outcome, SoundOverlapEvidence, "overlap sound report"
        )
        return facts
    return parse_sound_overlap(tool_outcome.legacy_output(outcome))


def _outcome_failure_markers(outcome) -> Tuple[bool, bool]:
    facts = tool_outcome.outcome_facts(outcome)
    if facts is not None and hasattr(facts, "disk_full"):
        return bool(facts.disk_full), bool(facts.empty_sound)
    # A direct capture with no purpose reducer (or the explicit test seam)
    # has only its diagnostic to scan; production Cleanup passes a reducer.
    lowered = outcome_diagnostic(outcome).casefold()
    return (
        any(sign in lowered for sign in DISK_FULL_SIGNS),
        any(sign in lowered for sign in EMPTY_SOUND_SIGNS),
    )


def _describe_failure(
    return_code: int,
    output: str,
    *,
    disk_full: bool,
    empty_sound: bool,
    complete: bool,
    doing: str = "",
) -> Failure:
    if disk_full:
        plain = "the drive ran out of room while writing"
    elif empty_sound:
        plain = (
            "the sound track held no sound frames at all, either because it was "
            "recorded empty or because the Clip was cut off before its sound "
            "arrived"
        )
    elif return_code in (INVALID_ARGUMENT_STATUS, -22):
        plain = "the recording tool refused the command as invalid"
    elif return_code == 0 and not complete:
        plain = "the recording tool stopped before its output ended"
    elif return_code == 0:
        plain = "the recording tool wrote no file"
    else:
        plain = "the recording tool stopped with an error"

    parts: List[str] = []
    if doing:
        parts.append(f"while {doing}")
    parts.append(f"status {return_code}")
    if not complete:
        parts.append("output was incomplete")
    words = _one_line(output)
    if words:
        parts.append(f'the tool said "{words}"')
    return Failure(plain=plain, detail="; ".join(parts))


def describe_tool_failure_outcome(outcome, doing: str = "") -> Failure:
    disk_full, empty_sound = _outcome_failure_markers(outcome)
    return _describe_failure(
        outcome_return_code(outcome),
        outcome_diagnostic(outcome),
        disk_full=disk_full,
        empty_sound=empty_sound,
        complete=outcome_feed_complete(outcome),
        doing=doing,
    )


# Phrases ffmpeg/ffprobe use when they complete a run and refuse the media
# itself. A nonzero exit with none of these markers is an unclassified exit:
# unavailable work, never a verdict that a Clip is damaged or lost.
MEDIA_REFUSAL_MARKERS = (
    "cannot open",
    "could not open",
    "error opening input",
    "failed to open",
    "no such file",
    "moov atom",
    "no moov",
    "invalid data",
    "unrecognized file format",
    "matches no streams",
    "does not contain any stream",
    "does not contain any video",
    "does not contain any audio",
    "could not find codec",
    "error while decoding",
    "end of file",
    "header missing",
    "no header",
    "invalid argument",
    "option not found",
    "no video",
    "no audio",
    "corrupt",
)


def outcome_is_recognized_media_refusal(outcome) -> bool:
    """Return True when a complete tool outcome is a recognized media answer.

    Status 0 and ffmpeg's damage-detector status are valid complete results. A
    nonzero status is a complete media refusal only when its diagnostic carries
    a documented refusal phrase or a real header dump (the header command
    deliberately exits with status 1 after printing the file's facts). Disk-full
    and interrupted captures are never media refusals.
    """
    from . import cleanup_checks

    status = outcome_return_code(outcome)
    if status in (0, cleanup_checks.DAMAGE_STATUS):
        return True
    disk_full, _empty_sound = _outcome_failure_markers(outcome)
    if disk_full:
        return False
    text = outcome_diagnostic(outcome).casefold()
    if any(marker in text for marker in MEDIA_REFUSAL_MARKERS):
        return True
    if "input #0" in text and ("duration:" in text or "stream #" in text):
        return True
    return False


def _mp4_printable_brand(data: bytes) -> bool:
    return bool(data) and all(0x20 <= byte <= 0x7E for byte in data)


def _mp4_text_bytes_ok(data: bytes) -> bool:
    """Metadata strings may be printable/UTF-8 bytes or a null terminator."""
    return all(byte == 0 or byte == 9 or byte >= 0x20 for byte in data)


def _mp4_check_bytes(body: bytes, offset: int, expected: bytes) -> bool:
    available = body[offset : offset + len(expected)]
    return available == expected[: len(available)]


def _mp4_check_zero(body: bytes, offset: int, length: int) -> bool:
    return all(byte == 0 for byte in body[offset : offset + length])


def _mp4_check_flags_zero(body: bytes, offset: int = 1) -> bool:
    return _mp4_check_zero(body, offset, 3)


def _mp4_fullbox_versions(
    body: bytes, *, complete: bool, versions, flags_zero: bool = True
):
    """Validate the full-box version/flags prefix; return version or None."""
    if not body:
        return 0 if not complete else None
    version = body[0]
    if version not in versions:
        return None
    if flags_zero and not _mp4_check_flags_zero(body):
        return None
    return version


def _mp4_fixed_body(
    body: bytes,
    *,
    complete: bool,
    versions,
    lengths,
    flags_zero: bool = True,
    extra=None,
):
    version = _mp4_fullbox_versions(
        body, complete=complete, versions=versions, flags_zero=flags_zero
    )
    if version is None:
        return False
    expected = lengths[version]
    if complete:
        if len(body) != expected:
            return False
    elif len(body) > expected:
        return False
    if extra is not None and not extra(body, version):
        return False
    return True


_MP4_IDENTITY_MATRIX = (
    b"\x00\x01\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
    b"\x00\x00\x00\x00\x00\x01\x00\x00\x00\x00\x00\x00"
    b"\x00\x00\x00\x00\x00\x00\x00\x00\x40\x00\x00\x00"
)


def _mp4_matrix_ok(body: bytes, offset: int) -> bool:
    return _mp4_check_bytes(body, offset, _MP4_IDENTITY_MATRIX)


def _mp4_mvhd_ok(body: bytes, *, complete: bool) -> bool:
    def extra(data: bytes, version: int) -> bool:
        if version == 0:
            rate, volume, reserved, matrix = 20, 24, 26, 36
        else:
            rate, volume, reserved, matrix = 32, 36, 38, 48
        return (
            _mp4_check_bytes(data, rate, b"\x00\x01\x00\x00")
            and _mp4_check_bytes(data, volume, b"\x01\x00")
            and _mp4_check_zero(data, reserved, 2 + 8)
            and _mp4_matrix_ok(data, matrix)
            and _mp4_check_zero(data, matrix + 36, 24)
        )

    return _mp4_fixed_body(
        body,
        complete=complete,
        versions=(0, 1),
        lengths={0: 100, 1: 112},
        extra=extra,
    )


def _mp4_tkhd_ok(body: bytes, *, complete: bool) -> bool:
    def extra(data: bytes, version: int) -> bool:
        if not _mp4_check_zero(data, 1, 2):
            return False
        if version == 0:
            reserved1, reserved2, vol_reserved, matrix = 16, 24, 38, 40
        else:
            reserved1, reserved2, vol_reserved, matrix = 24, 36, 50, 52
        return (
            _mp4_check_zero(data, reserved1, 4)
            and _mp4_check_zero(data, reserved2, 8)
            and _mp4_check_zero(data, vol_reserved, 2)
            and _mp4_matrix_ok(data, matrix)
        )

    return _mp4_fixed_body(
        body,
        complete=complete,
        versions=(0, 1),
        lengths={0: 84, 1: 96},
        flags_zero=False,
        extra=extra,
    )


def _mp4_mdhd_ok(body: bytes, *, complete: bool) -> bool:
    def extra(data: bytes, version: int) -> bool:
        return _mp4_check_zero(data, 22 if version == 0 else 34, 2)

    return _mp4_fixed_body(
        body,
        complete=complete,
        versions=(0, 1),
        lengths={0: 24, 1: 36},
        extra=extra,
    )


def _mp4_hdlr_ok(body: bytes, *, complete: bool) -> bool:
    if not body:
        return not complete
    if body[0] != 0 or not _mp4_check_flags_zero(body):
        return False
    if complete and len(body) < 24:
        return False
    if not _mp4_check_zero(body, 4, 4):
        return False
    if len(body) >= 12 and not all(0x20 <= b <= 0x7E for b in body[8:12]):
        return False
    if not _mp4_check_zero(body, 12, 12):
        return False
    if len(body) > 24 and not _mp4_text_bytes_ok(body[24:]):
        return False
    return True


def _mp4_vmhd_ok(body: bytes, *, complete: bool) -> bool:
    if complete and len(body) != 12:
        return False
    if not complete and len(body) > 12:
        return False
    return _mp4_check_bytes(body, 0, b"\x00\x00\x00\x01") and _mp4_check_zero(
        body, 4, 8
    )


def _mp4_smhd_ok(body: bytes, *, complete: bool) -> bool:
    if complete and len(body) != 8:
        return False
    if not complete and len(body) > 8:
        return False
    return _mp4_check_zero(body, 0, 8)


def _mp4_zero_fullbox_ok(body: bytes, *, complete: bool, size: int) -> bool:
    if complete and len(body) != size:
        return False
    if not complete and len(body) > size:
        return False
    return _mp4_check_zero(body, 0, size)


def _mp4_url_ok(body: bytes, *, complete: bool) -> bool:
    if not body:
        return not complete
    if body[0] != 0:
        return False
    if len(body) < 4:
        return _mp4_check_zero(body, 1, 3)
    if not _mp4_check_zero(body, 1, 3):
        return False
    flags = body[3]
    if flags not in (0, 1):
        return False
    rest = body[4:]
    if flags & 1:
        return len(rest) == 0
    if not _mp4_text_bytes_ok(rest):
        return False
    if complete:
        return bool(rest) and rest.endswith(b"\x00")
    return len(rest) <= STUB_MAX_BYTES


def _mp4_urn_ok(body: bytes, *, complete: bool) -> bool:
    if not body:
        return not complete
    if body[0] != 0 or (len(body) >= 4 and not _mp4_check_zero(body, 1, 3)):
        return False
    if len(body) < 4:
        return _mp4_check_zero(body, 1, 3)
    rest = body[4:]
    if not _mp4_text_bytes_ok(rest):
        return False
    if complete:
        return rest.endswith(b"\x00") and rest.count(b"\x00") >= 2
    return True


def _mp4_meta_ok(body: bytes, *, complete: bool) -> bool:
    if not body:
        return not complete
    if body[0] != 0 or not _mp4_check_flags_zero(body):
        return False
    if len(body) < 4:
        return True
    return _mp4_boxes_metadata_only(body[4:], top=False)


def _mp4_dref_ok(body: bytes, *, complete: bool) -> bool:
    if not body:
        return not complete
    if body[0] != 0 or not _mp4_check_flags_zero(body):
        return False
    if len(body) < 8:
        return not complete
    count = int.from_bytes(body[4:8], "big")
    rest = body[8:]
    if count == 0:
        return len(rest) == 0
    if not rest:
        return False
    return _mp4_boxes_metadata_only(rest, top=False)


def _mp4_stsd_ok(body: bytes, *, complete: bool) -> bool:
    if not body:
        return not complete
    if body[0] != 0 or not _mp4_check_flags_zero(body):
        return False
    if len(body) < 8:
        return not complete
    count = int.from_bytes(body[4:8], "big")
    if count != 0:
        return False
    if complete:
        return len(body) == 8
    return len(body) <= 8


def _mp4_table_ok(
    body: bytes,
    *,
    complete: bool,
    versions=(0,),
    entry_size: int,
    header_size: int = 8,
) -> bool:
    if not body:
        return not complete
    if body[0] not in versions:
        return False
    if not _mp4_check_flags_zero(body):
        return False
    if len(body) < header_size:
        return not complete
    count = int.from_bytes(body[4:8], "big")
    expected = header_size + count * entry_size
    if expected > STUB_MAX_BYTES:
        return False
    if complete:
        return len(body) == expected
    return len(body) < expected


def _mp4_stsz_ok(body: bytes, *, complete: bool) -> bool:
    if not body:
        return not complete
    if body[0] != 0 or not _mp4_check_flags_zero(body):
        return False
    if len(body) < 12:
        return not complete
    sample_size = int.from_bytes(body[4:8], "big")
    sample_count = int.from_bytes(body[8:12], "big")
    expected = 12 if sample_size else 12 + sample_count * 4
    if expected > STUB_MAX_BYTES:
        return False
    if complete:
        return len(body) == expected
    return len(body) < expected


def _mp4_stz2_ok(body: bytes, *, complete: bool) -> bool:
    if not body:
        return not complete
    if body[0] != 0 or not _mp4_check_flags_zero(body):
        return False
    if len(body) < 12:
        return not complete
    if not _mp4_check_zero(body, 4, 3):
        return False
    field_size = body[7]
    if field_size not in (4, 8, 16):
        return False
    sample_count = int.from_bytes(body[8:12], "big")
    expected = 12 + (sample_count * field_size + 7) // 8
    if expected > STUB_MAX_BYTES:
        return False
    if complete:
        return len(body) == expected
    return len(body) < expected


def _mp4_elst_ok(body: bytes, *, complete: bool) -> bool:
    if not body:
        return not complete
    if body[0] not in (0, 1) or not _mp4_check_flags_zero(body):
        return False
    if len(body) < 8:
        return not complete
    count = int.from_bytes(body[4:8], "big")
    entry_size = 12 if body[0] == 0 else 20
    expected = 8 + count * entry_size
    if expected > STUB_MAX_BYTES:
        return False
    if complete:
        return len(body) == expected
    return len(body) < expected


def _mp4_mehd_ok(body: bytes, *, complete: bool) -> bool:
    return _mp4_fixed_body(
        body, complete=complete, versions=(0, 1), lengths={0: 8, 1: 12}
    )


def _mp4_trex_ok(body: bytes, *, complete: bool) -> bool:
    if not _mp4_fixed_body(
        body, complete=complete, versions=(0,), lengths={0: 24}
    ):
        return False
    values = [
        int.from_bytes(body[offset : offset + 4], "big")
        for offset in (4, 8, 12, 16, 20)
        if offset + 4 <= len(body)
    ]
    if not values:
        return True
    if values[0] == 0 or values[0] > 1_000_000:
        return False
    if len(values) > 1 and values[1] > 1_000_000:
        return False
    if any(value > 1_000_000_000 for value in values[2:]):
        return False
    return True


def _mp4_pasp_ok(body: bytes, *, complete: bool) -> bool:
    if complete and len(body) != 8:
        return False
    if len(body) > 8:
        return False
    if len(body) == 8:
        width = int.from_bytes(body[:4], "big")
        height = int.from_bytes(body[4:8], "big")
        if width == 0 or height == 0 or width > 1_000_000 or height > 1_000_000:
            return False
    return True


def _mp4_btrt_ok(body: bytes, *, complete: bool) -> bool:
    if complete and len(body) != 12:
        return False
    if len(body) > 12:
        return False
    if len(body) == 12:
        values = [
            int.from_bytes(body[index : index + 4], "big")
            for index in (0, 4, 8)
        ]
        if any(value > 1_000_000_000 for value in values):
            return False
    return True


def _mp4_colr_ok(body: bytes, *, complete: bool) -> bool:
    if not body:
        return not complete
    if len(body) < 4:
        return _mp4_printable_brand(body)
    colour_type = body[:4]
    if colour_type == b"nclx":
        expected = 11
    elif colour_type == b"nclc":
        expected = 10
    else:
        return False
    if not _mp4_printable_brand(colour_type):
        return False
    if complete and len(body) != expected:
        return False
    if not complete and len(body) > expected:
        return False
    if colour_type == b"nclx" and len(body) > 10 and body[10] not in (0, 1):
        return False
    return True


def _mp4_frma_ok(body: bytes, *, complete: bool) -> bool:
    if complete and len(body) != 4:
        return False
    return len(body) <= 4 and _mp4_printable_brand(body)


def _mp4_schm_ok(body: bytes, *, complete: bool) -> bool:
    if not body:
        return not complete
    if body[0] != 0:
        return False
    if len(body) >= 4:
        flags = int.from_bytes(body[1:4], "big")
        if flags not in (0, 1):
            return False
    if len(body) < 12:
        return not complete
    if not _mp4_printable_brand(body[4:8]):
        return False
    if len(body) == 12:
        return complete and int.from_bytes(body[1:4], "big") == 0
    if int.from_bytes(body[1:4], "big") != 1:
        return False
    rest = body[12:]
    if not _mp4_text_bytes_ok(rest):
        return False
    if complete:
        return rest.endswith(b"\x00")
    return True


def _mp4_kind_ok(body: bytes, *, complete: bool) -> bool:
    if not body:
        return not complete
    if not _mp4_text_bytes_ok(body):
        return False
    if complete:
        return body.endswith(b"\x00") and body.count(b"\x00") >= 2
    return True


def _mp4_data_ok(body: bytes, *, complete: bool) -> bool:
    if not body:
        return not complete
    if len(body) < 8:
        return not complete and _mp4_text_bytes_ok(body)
    type_indicator = int.from_bytes(body[:4], "big")
    if type_indicator != 1:
        return False
    if not _mp4_check_zero(body, 4, 4):
        return False
    return _mp4_text_bytes_ok(body[8:])


def _mp4_tenc_ok(body: bytes, *, complete: bool) -> bool:
    if not body:
        return not complete
    if body[0] not in (0, 1) or not _mp4_check_flags_zero(body):
        return False
    if len(body) < 24:
        return not complete
    if not _mp4_check_zero(body, 4, 1):
        return False
    if body[6] not in (0, 1):
        return False
    iv_size = body[7]
    if body[0] == 0:
        expected = 24
    else:
        expected = 24 + (1 + iv_size if iv_size else 0)
    if expected > STUB_MAX_BYTES:
        return False
    if complete:
        return len(body) == expected
    return len(body) < expected


def _mp4_avcc_ok(body: bytes, *, complete: bool) -> bool:
    if not body:
        return not complete
    if complete and len(body) < 7:
        return False
    if body[0] != 1:
        return False
    if len(body) >= 5 and (body[4] & 0xFC) != 0xFC:
        return False
    if len(body) >= 6 and (body[5] & 0xE0) != 0xE0:
        return False
    if len(body) < 6:
        return not complete
    num_sps = body[5] & 0x1F
    position = 6
    for _ in range(num_sps):
        if position + 2 > len(body):
            return not complete
        length = int.from_bytes(body[position : position + 2], "big")
        position += 2 + length
        if position > len(body):
            return not complete
    if position >= len(body):
        return not complete
    num_pps = body[position]
    position += 1
    for _ in range(num_pps):
        if position + 2 > len(body):
            return not complete
        length = int.from_bytes(body[position : position + 2], "big")
        position += 2 + length
        if position > len(body):
            return not complete
    if complete:
        return position == len(body)
    return position <= len(body)


def _mp4_hvcc_ok(body: bytes, *, complete: bool) -> bool:
    if not body:
        return not complete
    if body[0] != 1:
        return False
    if complete and len(body) < 23:
        return False
    if len(body) < 23:
        return not complete
    num_arrays = body[22]
    position = 23
    for _ in range(num_arrays):
        if position >= len(body):
            return not complete
        position += 1
        if position + 2 > len(body):
            return not complete
        count = int.from_bytes(body[position : position + 2], "big")
        position += 2
        for _ in range(count):
            if position + 2 > len(body):
                return not complete
            length = int.from_bytes(body[position : position + 2], "big")
            position += 2 + length
            if position > len(body):
                return not complete
    if complete:
        return position == len(body)
    return position <= len(body)


def _mp4_sgpd_ok(body: bytes, *, complete: bool) -> bool:
    if not body:
        return not complete
    if body[0] not in (1, 2) or not _mp4_check_flags_zero(body):
        return False
    if len(body) < 12:
        return not complete
    if not _mp4_printable_brand(body[4:8]):
        return False
    default_length = int.from_bytes(body[8:12], "big")
    if len(body) < 16:
        return not complete
    count = int.from_bytes(body[12:16], "big")
    if default_length == 0:
        return count == 0 and (not complete or len(body) == 16)
    expected = 16 + count * default_length
    if expected > STUB_MAX_BYTES:
        return False
    if complete:
        return len(body) == expected
    return len(body) < expected


def _mp4_sbgp_ok(body: bytes, *, complete: bool) -> bool:
    if not body:
        return not complete
    if body[0] not in (0, 1) or not _mp4_check_flags_zero(body):
        return False
    if len(body) < 12:
        return not complete
    if not _mp4_printable_brand(body[4:8]):
        return False
    position = 8
    if body[0] == 1:
        if len(body) < 12:
            return not complete
        position = 12
    if len(body) < position + 4:
        return not complete
    count = int.from_bytes(body[position : position + 4], "big")
    expected = position + 4 + count * 8
    if expected > STUB_MAX_BYTES:
        return False
    if complete:
        return len(body) == expected
    return len(body) < expected


_MP4_CONTAINER_BOXES = frozenset(
    {
        b"trak",
        b"mdia",
        b"minf",
        b"stbl",
        b"edts",
        b"dinf",
        b"mvex",
        b"udta",
        b"tref",
        b"trgr",
        b"sinf",
        b"schi",
        b"ilst",
    }
)


def _mp4_complete_box_ok(box_type: bytes, body: bytes, *, top: bool) -> bool:
    return _mp4_box_body_ok(box_type, body, top=top, complete=True)


def _mp4_incomplete_box_ok(box_type: bytes, body: bytes, *, top: bool) -> bool:
    return _mp4_box_body_ok(box_type, body, top=top, complete=False)


def _mp4_box_body_ok(
    box_type: bytes, body: bytes, *, top: bool, complete: bool
) -> bool:
    if box_type == b"ftyp":
        if complete:
            if len(body) < 8 or (len(body) - 8) % 4 != 0:
                return False
        else:
            if len(body) < 4:
                return all(byte == 0 for byte in body)
        if not _mp4_printable_brand(body[:4]):
            return False
        if complete:
            for index in range(8, len(body), 4):
                if not _mp4_printable_brand(body[index : index + 4]):
                    return False
            return True
        return all(byte == 0 or 0x20 <= byte <= 0x7E for byte in body[4:])
    if box_type == b"moov":
        if not body:
            return True
        return _mp4_boxes_metadata_only(body, top=False)
    if box_type in (b"free", b"skip", b"wide"):
        return all(byte == 0 for byte in body)
    if box_type == b"mvhd":
        return _mp4_mvhd_ok(body, complete=complete)
    if box_type == b"tkhd":
        return _mp4_tkhd_ok(body, complete=complete)
    if box_type == b"mdhd":
        return _mp4_mdhd_ok(body, complete=complete)
    if box_type == b"hdlr":
        return _mp4_hdlr_ok(body, complete=complete)
    if box_type == b"vmhd":
        return _mp4_vmhd_ok(body, complete=complete)
    if box_type == b"smhd":
        return _mp4_smhd_ok(body, complete=complete)
    if box_type == b"hmhd":
        return _mp4_zero_fullbox_ok(body, complete=complete, size=20)
    if box_type == b"nmhd":
        return _mp4_zero_fullbox_ok(body, complete=complete, size=4)
    if box_type == b"url ":
        return _mp4_url_ok(body, complete=complete)
    if box_type == b"urn ":
        return _mp4_urn_ok(body, complete=complete)
    if box_type == b"meta":
        return _mp4_meta_ok(body, complete=complete)
    if box_type == b"dref":
        return _mp4_dref_ok(body, complete=complete)
    if box_type == b"stsd":
        return _mp4_stsd_ok(body, complete=complete)
    if box_type in (b"stts", b"ctts"):
        versions = (0, 1) if box_type == b"ctts" else (0,)
        return _mp4_table_ok(
            body, complete=complete, versions=versions, entry_size=8
        )
    if box_type == b"stsc":
        return _mp4_table_ok(body, complete=complete, entry_size=12)
    if box_type == b"stco":
        return _mp4_table_ok(body, complete=complete, entry_size=4)
    if box_type == b"co64":
        return _mp4_table_ok(body, complete=complete, entry_size=8)
    if box_type == b"stss":
        return _mp4_table_ok(body, complete=complete, entry_size=4)
    if box_type == b"stsz":
        return _mp4_stsz_ok(body, complete=complete)
    if box_type == b"stz2":
        return _mp4_stz2_ok(body, complete=complete)
    if box_type == b"sdtp":
        return _mp4_check_zero(body, 0, len(body))
    if box_type == b"sgpd":
        return _mp4_sgpd_ok(body, complete=complete)
    if box_type == b"sbgp":
        return _mp4_sbgp_ok(body, complete=complete)
    if box_type == b"elst":
        return _mp4_elst_ok(body, complete=complete)
    if box_type == b"mehd":
        return _mp4_mehd_ok(body, complete=complete)
    if box_type == b"trex":
        return _mp4_trex_ok(body, complete=complete)
    if box_type == b"pasp":
        return _mp4_pasp_ok(body, complete=complete)
    if box_type in (b"clip", b"crgn"):
        return all(byte == 0 for byte in body)
    if box_type == b"colr":
        return _mp4_colr_ok(body, complete=complete)
    if box_type == b"avcC":
        return _mp4_avcc_ok(body, complete=complete)
    if box_type == b"hvcC":
        return _mp4_hvcc_ok(body, complete=complete)
    if box_type == b"esds":
        return _mp4_zero_fullbox_ok(body, complete=complete, size=4)
    if box_type == b"btrt":
        return _mp4_btrt_ok(body, complete=complete)
    if box_type == b"frma":
        return _mp4_frma_ok(body, complete=complete)
    if box_type == b"schm":
        return _mp4_schm_ok(body, complete=complete)
    if box_type == b"tenc":
        return _mp4_tenc_ok(body, complete=complete)
    if box_type == b"kind":
        return _mp4_kind_ok(body, complete=complete)
    if box_type == b"data":
        return _mp4_data_ok(body, complete=complete)
    if box_type == b"iods":
        return all(byte == 0 for byte in body)
    if box_type in _MP4_CONTAINER_BOXES:
        return _mp4_boxes_metadata_only(body, top=False)
    return False


def _mp4_partial_header_ok(data: bytes, *, top: bool) -> bool:
    """True when a sub-eight-byte tail could be an incomplete box header."""
    if not data:
        return True
    if all(byte == 0 for byte in data):
        return True
    if len(data) <= 4:
        return False
    type_part = data[4:]
    if any(byte < 0x20 or byte > 0x7E for byte in type_part):
        return False
    allowed = _MP4_TOP_METADATA_BOXES if top else _MP4_METADATA_BOXES
    return any(box.startswith(type_part) for box in allowed)


def _mp4_boxes_metadata_only(
    data: bytes, *, top: bool, require_first_ftyp: bool = False
) -> bool:
    """Return True only when every byte belongs to empty/incomplete MP4 metadata."""
    if not data:
        return not require_first_ftyp
    size = len(data)
    position = 0
    first = True
    while position < size:
        remaining = size - position
        if remaining < 8:
            return _mp4_partial_header_ok(data[position:], top=top)
        box_size = int.from_bytes(data[position : position + 4], "big")
        box_type = data[position + 4 : position + 8]
        if len(box_type) != 4:
            return False
        allowed = _MP4_TOP_METADATA_BOXES if top else _MP4_METADATA_BOXES
        if box_type in _MP4_FORBIDDEN_PAYLOAD_BOXES:
            return False
        if box_type not in allowed:
            return False
        if require_first_ftyp and first and box_type != b"ftyp":
            return False
        header = 8
        if box_size == 1:
            if remaining < 16:
                return False
            box_size = int.from_bytes(data[position + 8 : position + 16], "big")
            header = 16
            if box_size < 16:
                return False
        elif box_size == 0:
            if box_type in (b"ftyp", b"moov"):
                return False
            box_size = remaining
        if box_size < header:
            return False
        if box_size > remaining:
            body = data[position + header :]
            return _mp4_incomplete_box_ok(box_type, body, top=top)
        body = data[position + header : position + box_size]
        if not _mp4_complete_box_ok(box_type, body, top=top):
            return False
        position += box_size
        first = False
    return position == size


def mp4_metadata_only_stub_bytes(data: bytes) -> bool:
    """Structural proof for a nonzero payload-free recorder MP4 stub."""
    if not data or len(data) > STUB_MAX_BYTES:
        return False
    return _mp4_boxes_metadata_only(data, top=True, require_first_ftyp=True)


def _guard_tool_runner(runner: Callable) -> Callable:
    """Turn a raw launch OSError into a typed machine fault at the boundary."""

    def guarded(command):
        try:
            return runner(command)
        except OSError as error:
            raise MachineToolFault(
                "the recording tool could not be started or run: "
                f"{_one_line(str(error))}"
            ) from error

    return guarded


# The rungs of one Clip's ladder, named exactly as the design names them.
RUNG_HEALTH_READ = "R0"
RUNG_TOLERANT_READ = "R1"
RUNG_CUT = "R2"
RUNG_DAMAGED_PIECE = "R3"
RUNG_INDEX_REBUILD = "R4"
RUNG_DROP = "R5"

_RUNG_NAMES = {
    RUNG_HEALTH_READ: "the health read",
    RUNG_TOLERANT_READ: "the tolerant read",
    RUNG_CUT: "the cut into pieces",
    RUNG_DAMAGED_PIECE: "the damaged piece",
    RUNG_INDEX_REBUILD: "the index rebuild",
    RUNG_DROP: "the drop",
}

# At most seven steps per Clip: R0, R1, R2, R3 or R3s, R4, R1 a second time (only
# after a rebuild) and R5. The drop of R3 and the sound rescue of R3s share one
# step, because a Clip either drops its damaged piece or rescues its sound.
MAX_CLIP_STEPS = 7

# At most two builds for one person's day: the first, and one rebuild from the
# same admitted pieces when the first fails a check. The second build's result is
# the one that decides, and a rebuild never heals a Clip again — the pieces are
# exactly the ones the first build had, so a piece a check threw out stays out.
MAX_DAY_BUILDS = 2

# At most two writes of one unit's copy: the first, and one more when its check
# refused what came out. A transient fault is often gone by the second run; a
# copy that fails both is never dropped into a finished day, because that day
# file could never contain it and a later run could never heal it.
MAX_COPY_ATTEMPTS = 2

# The stage names carried in a proof problem and its report.
STAGE_FIXED_COPY = "Fixed Copy check"
STAGE_SINGLE_FILE = "single-file day check"
STAGE_JOINED_DAY = "joined day check"
STAGE_BUILT_PICTURE = "Built Picture check"


@dataclass
class ScratchAttemptOutcome:
    """What one scratch-artifact attempt loop decided.

    ``stop`` is one of ``passed``, ``rewritten``, ``corrected``,
    ``correction_held``, ``correction_write_failed``,
    ``correction_proof_unavailable``, ``correction_refused``, ``unavailable``,
    ``no_target``, ``rewrite_failed``, ``write_failed`` or
    ``second_failure``. The caller turns it into its route's own report while
    the loop keeps the write, check, shared one-rewrite and unchanged-retry
    order in one place.
    """

    stop: str
    measured: object = None
    checked: object = None
    decision: object = None
    write_problem: Optional["Failure"] = None
    rewrite_problem: Optional["Failure"] = None
    write_failed: bool = False
    used_unchanged_retry: bool = False
    exact_review: object = None
    artifact_path: str = ""
    correction_record: object = None
    replacement_expectation: object = None


@dataclass
class ReplacementAttemptResult:
    """Result of independently reading one written sound-correction candidate."""

    state: str
    problem: str = ""
    failed_check: str = ""
    exact: object = None
    measured: object = None
    expectation: object = None
    detail: str = ""


@dataclass(frozen=True)
class ProofProblem:
    """Why one scratch or promoted single-file day did not pass its proof.

    ``stage`` names the check that stopped it (the Fixed Copy check, the
    single-file day check, or a targeted rewrite); ``unavailable`` marks a
    missing proof rather than a refused check, and ``sentence`` is the plain
    wording a person reads.
    """

    sentence: str
    stage: str
    verdict: object = None
    measurement: object = None
    unavailable: bool = False
    detail: str = ""


@dataclass(frozen=True)
class ExactReview:
    """The read-only exact proof taken after an ordinary sound-end refusal.

    ``stage`` is the original refusing check, ``route`` is the proved picture
    basis (native, re-timed or joined), ``original_refusal`` is that check's
    sentence, and ``deciding`` says which stage/fact decided this read-only
    review. ``problem`` is None only when every required check passed on the
    same bytes, in which case no rewrite is spent.
    """

    stage: str
    route: str
    original_refusal: str
    passed: bool
    unavailable: bool = False
    deciding: str = ""
    exact_sound_passed: bool = False
    exact: object = None
    problem: Optional[ProofProblem] = None
    deciding_row: str = ""
    artifact_measurement: object = None
    fixed_verdict: object = None
    day_verdict: object = None
    copy_measurement: object = None
    day_measurement: object = None


# Closed named routes for one complete scratch repair attempt. A caller admits
# the route and supplies its baseline operations; the route rules own the
# rewrite rows, unchanged-retry policy and whether the Windows exact reread and
# sample correction belong to this route. Raw row lists never leave this table.
_SCRATCH_ROUTE_SINGLE_FILE_WINDOWS = "single-file-windows"
_SCRATCH_ROUTE_SINGLE_FILE_ANDROID = "single-file-android"
_SCRATCH_ROUTE_CONSTITUENT_WINDOWS = "constituent-windows"
_SCRATCH_ROUTE_CONSTITUENT_ANDROID = "constituent-android"
_SCRATCH_ROUTE_BUILT_PICTURE_ANDROID = "built-picture-android"


@dataclass(frozen=True)
class _ScratchRouteRules:
    """Closed retry and rewrite rules for one admitted scratch route."""

    route: str
    rewrite_rows: Tuple[str, ...]
    allow_unchanged_retry: bool
    exact_reread: bool
    sample_correction: bool


_SCRATCH_ROUTE_TABLE: Optional[Dict[str, _ScratchRouteRules]] = None


def _scratch_route_table() -> Dict[str, _ScratchRouteRules]:
    """Build the closed route table once, importing check rows lazily."""
    global _SCRATCH_ROUTE_TABLE
    if _SCRATCH_ROUTE_TABLE is None:
        from . import cleanup_checks

        _SCRATCH_ROUTE_TABLE = {
            _SCRATCH_ROUTE_SINGLE_FILE_WINDOWS: _ScratchRouteRules(
                route=_SCRATCH_ROUTE_SINGLE_FILE_WINDOWS,
                rewrite_rows=(cleanup_checks.ROW_F4, cleanup_checks.ROW_D4),
                allow_unchanged_retry=True,
                exact_reread=True,
                sample_correction=True,
            ),
            _SCRATCH_ROUTE_SINGLE_FILE_ANDROID: _ScratchRouteRules(
                route=_SCRATCH_ROUTE_SINGLE_FILE_ANDROID,
                rewrite_rows=(cleanup_checks.ROW_F4, cleanup_checks.ROW_D4),
                allow_unchanged_retry=True,
                exact_reread=False,
                sample_correction=False,
            ),
            _SCRATCH_ROUTE_CONSTITUENT_WINDOWS: _ScratchRouteRules(
                route=_SCRATCH_ROUTE_CONSTITUENT_WINDOWS,
                rewrite_rows=(cleanup_checks.ROW_F4,),
                allow_unchanged_retry=True,
                exact_reread=True,
                sample_correction=True,
            ),
            _SCRATCH_ROUTE_CONSTITUENT_ANDROID: _ScratchRouteRules(
                route=_SCRATCH_ROUTE_CONSTITUENT_ANDROID,
                rewrite_rows=(cleanup_checks.ROW_F4,),
                allow_unchanged_retry=True,
                exact_reread=False,
                sample_correction=False,
            ),
            _SCRATCH_ROUTE_BUILT_PICTURE_ANDROID: _ScratchRouteRules(
                route=_SCRATCH_ROUTE_BUILT_PICTURE_ANDROID,
                rewrite_rows=(cleanup_checks.ROW_U4,),
                allow_unchanged_retry=False,
                exact_reread=False,
                sample_correction=False,
            ),
        }
    return _SCRATCH_ROUTE_TABLE


def _scratch_route_rules(route: str) -> _ScratchRouteRules:
    """Return the closed route rules for *route*, refusing unknown routes."""
    rules = _scratch_route_table().get(route)
    if rules is None:
        raise ValueError(f"unknown scratch repair route: {route!r}")
    return rules


class _ScratchRepairAttempt:
    """One complete scratch repair attempt for an admitted route and artifact.

    The caller admits the route and supplies the owned scratch path plus the
    baseline write and check operations. This owner keeps one baseline write
    and check, the route's bounded unchanged retry, the Windows exact reread
    where the route requires it, and the once-permitted targeted rewrite or
    sample correction together. It returns a proved artifact with its measured
    proof, or a typed refusal, unavailable measurement or tool fault carrying
    the check's stage and diagnostics. It never owns an Original, a join, a
    final name or the day note.
    """

    def __init__(
        self,
        *,
        person_name: str,
        route: str,
        artifact: str,
        build_command: Callable[[Optional[float]], Sequence[str]],
        write: Callable[[Sequence[str]], Optional[Failure]],
        inspect: Callable[[], Tuple[Optional[ProofProblem], object]],
        discard_failed: Callable[[], None],
        on_retry: Optional[Callable[[str], None]] = None,
        exact_inspect: Optional[Callable[[], "ExactReview"]] = None,
        correct: Optional[
            Callable[[object, ProofProblem], Optional[ScratchAttemptOutcome]]
        ] = None,
    ) -> None:
        rules = _scratch_route_rules(route)
        if rules.exact_reread != (exact_inspect is not None):
            raise ValueError(
                f"the {route} route {'requires' if rules.exact_reread else 'does not use'} "
                "exact reread operations"
            )
        if rules.sample_correction != (correct is not None):
            raise ValueError(
                f"the {route} route {'requires' if rules.sample_correction else 'does not use'} "
                "a sample correction operation"
            )
        self._person_name = person_name
        self._route = route
        self._rules = rules
        self._artifact = artifact
        self._build_command = build_command
        self._write = write
        self._inspect = inspect
        self._discard_failed = discard_failed
        self._on_retry = on_retry
        self._exact_inspect = exact_inspect
        self._correct = correct

    def run(self) -> ScratchAttemptOutcome:
        """Run the route's baseline, bounded retry, exact reread and correction."""
        from . import cleanup_checks

        rules = self._rules
        artifact = self._artifact
        command = self._build_command(None)
        retried = False
        while True:
            write_problem = self._write(command)
            checked = None
            measured = None
            if write_problem is None:
                checked, measured = self._inspect()
                if checked is None:
                    return ScratchAttemptOutcome(
                        "passed",
                        measured=measured,
                        artifact_path=artifact,
                        used_unchanged_retry=retried,
                    )

            if checked is not None:
                row = getattr(checked.verdict, "failed", "")
                failures = getattr(checked.verdict, "failures", ()) or ()
                endpoint_refusal = bool(
                    row in rules.rewrite_rows
                    or any(item in rules.rewrite_rows for item in failures)
                )
                if checked.unavailable and row not in rules.rewrite_rows:
                    self._discard_failed()
                    return ScratchAttemptOutcome(
                        "unavailable", checked=checked, used_unchanged_retry=retried
                    )
                if self._exact_inspect is not None and endpoint_refusal:
                    review = self._exact_inspect()
                    if review.problem is None:
                        return ScratchAttemptOutcome(
                            "exact_passed",
                            measured=(
                                review.artifact_measurement
                                if review.artifact_measurement is not None
                                else review
                            ),
                            checked=checked,
                            artifact_path=artifact,
                            used_unchanged_retry=retried,
                            exact_review=review,
                        )
                    if self._correct is not None:
                        corrected = self._correct(review, checked)
                        if corrected is not None:
                            return corrected
                    self._discard_failed()
                    return ScratchAttemptOutcome(
                        "exact_failed",
                        measured=review,
                        checked=checked,
                        used_unchanged_retry=retried,
                        exact_review=review,
                    )
                self._discard_failed()
                if row in rules.rewrite_rows:
                    decision = cleanup_checks.sound_rewrite_decision(
                        checked.verdict, stage=checked.stage
                    )
                    if decision.unavailable:
                        return ScratchAttemptOutcome(
                            "unavailable",
                            checked=checked,
                            decision=decision,
                            used_unchanged_retry=retried,
                        )
                    if not decision.rewrite_allowed:
                        return ScratchAttemptOutcome(
                            "no_target",
                            checked=checked,
                            decision=decision,
                            used_unchanged_retry=retried,
                        )
                    replacement_payload = None

                    def write_replacement(target: float) -> Optional[Failure]:
                        return self._write(self._build_command(target))

                    def inspect_replacement() -> Optional[Failure]:
                        nonlocal replacement_payload
                        replacement, payload = self._inspect()
                        if replacement is None:
                            replacement_payload = payload
                            return None
                        self._discard_failed()
                        return self._after_targeted_rewrite_failure(replacement)

                    rewrote, rewrite_problem, wrote = self._one_targeted_rewrite(
                        self._person_name,
                        artifact,
                        decision,
                        write=write_replacement,
                        inspect=inspect_replacement,
                    )
                    if rewrite_problem is not None:
                        self._discard_failed()
                        return ScratchAttemptOutcome(
                            "rewrite_failed",
                            measured=replacement_payload,
                            checked=checked,
                            decision=decision,
                            rewrite_problem=rewrite_problem,
                            write_failed=not wrote,
                            used_unchanged_retry=retried,
                        )
                    return ScratchAttemptOutcome(
                        "rewritten" if rewrote else "passed",
                        measured=replacement_payload,
                        checked=checked,
                        decision=decision,
                        artifact_path=artifact,
                        used_unchanged_retry=retried,
                    )

            may_retry = (
                rules.allow_unchanged_retry
                and write_problem is None
                and not retried
            )
            if may_retry:
                retried = True
                plain_so_far = (
                    write_problem.plain
                    if write_problem is not None
                    else checked.sentence
                )
                if self._on_retry is not None:
                    self._on_retry(plain_so_far)
                command = self._build_command(None)
                continue
            stop = (
                "write_failed" if write_problem is not None else "second_failure"
            )
            return ScratchAttemptOutcome(
                stop,
                measured=measured,
                checked=checked,
                write_problem=write_problem,
                used_unchanged_retry=retried,
            )

    def _one_targeted_rewrite(
        self,
        person_name: str,
        artifact: str,
        decision,
        *,
        write: Callable[[float], Optional[Failure]],
        inspect: Callable[[], Optional[Failure]],
    ) -> Tuple[bool, Optional[Failure], bool]:
        """Run the shared one-rewrite contract for one failed scratch artifact."""
        if not decision.rewrite_allowed or decision.target_seconds is None:
            return False, None, False
        target = decision.target_seconds
        logger.warning(
            f"{person_name}: the {decision.stage} refused '{artifact}' "
            f"({decision.reason}); its sound is rewritten once to the proved "
            f"picture end of {target:.6f} seconds."
        )
        write_problem = write(target)
        if write_problem is not None:
            return True, Failure(
                plain=(
                    "the targeted rewrite at the "
                    f"{decision.stage} could not be written: "
                    f"{write_problem.plain}"
                ),
                detail=write_problem.detail,
            ), False
        inspect_problem = inspect()
        return True, inspect_problem, True

    @staticmethod
    def _after_targeted_rewrite_failure(problem: ProofProblem) -> Failure:
        """Return the plain failure after the one permitted rewrite failed."""
        from . import cleanup_checks

        row = getattr(problem.verdict, "failed", "")
        if problem.unavailable:
            sentence = (
                f"{problem.sentence}; the proof was still unavailable at the "
                f"{problem.stage} after one targeted rewrite"
            )
        elif problem.stage == STAGE_FIXED_COPY and row == cleanup_checks.ROW_F4:
            sentence = (
                "the fixed copy's sound does not end with its pictures after one "
                f"targeted rewrite: {problem.verdict.reason} (the {problem.stage})"
            )
        elif problem.stage == STAGE_SINGLE_FILE and row == cleanup_checks.ROW_D4:
            sentence = (
                "the day file's sound does not end with its pictures after one "
                f"targeted rewrite: {problem.verdict.reason} (the {problem.stage})"
            )
        else:
            sentence = (
                f"{problem.sentence} (after one targeted rewrite the "
                f"{problem.stage} still refused it)"
            )
        return Failure(plain=sentence, detail=problem.detail)


class ClipSteps:
    """The counter that makes one Clip's ladder terminate, and says so as it runs.

    Two rules are enforced here rather than left to be true by construction:

    * every rung is taken at most once — the only re-entry the ladder permits is
      the return to the tolerant read after an index rebuild, which is why that
      one rung is allowed twice and only there;
    * no Clip is ever asked for an eighth step.

    Each rung is logged the moment it is entered, so a crash mid-ladder leaves a
    log that is true up to the last finished step, and the count is readable in
    that log rather than inferred after the fact.
    """

    def __init__(self, person: str = "", clip: str = "") -> None:
        self.person = person
        self.clip = clip
        self._rungs: List[str] = []

    def __repr__(self) -> str:  # pragma: no cover - a debugging aid
        return f"ClipSteps({self.person!r}, {self.clip!r}, {self.rungs!r})"

    @property
    def count(self) -> int:
        """Return how many steps this Clip's ladder has taken so far."""
        return len(self._rungs)

    @property
    def rungs(self) -> Tuple[str, ...]:
        """Return the rungs taken, in the order they were entered."""
        return tuple(self._rungs)

    def enter(self, rung: str) -> int:
        """Take one step of the ladder, or refuse with :class:`LadderExhausted`.

        Returns the step number, counted from one.
        """
        seen = self._rungs.count(rung)
        if rung == RUNG_TOLERANT_READ:
            if seen >= 2 or (seen and RUNG_INDEX_REBUILD not in self._rungs):
                raise LadderExhausted(
                    f"{self._where()} cannot read tolerantly again; the only "
                    f"return the ladder allows is the one after a rebuild"
                )
        elif seen:
            raise LadderExhausted(
                f"{self._where()} cannot take {rung} again; every rung is taken "
                f"at most once"
            )
        if self.count + 1 > MAX_CLIP_STEPS:
            raise LadderExhausted(
                f"{self._where()} has already taken all {MAX_CLIP_STEPS} of the "
                f"steps a Clip is allowed"
            )
        self._rungs.append(rung)
        logger.debug(
            f"{self._where()} ladder step {self.count} of {MAX_CLIP_STEPS} - "
            f"{rung} {_RUNG_NAMES.get(rung, rung)}."
        )
        return self.count

    def enter_once(self, rung: str) -> int:
        """Take *rung* without an error when it is already recorded.

        The damaged-piece step covers both of its shapes — the piece dropped
        whole and the piece whose sound is rescued — so a Clip with one piece
        dropped and another rescued still spends one step, never two.
        """
        if rung in self._rungs:
            return self.count
        return self.enter(rung)

    def _where(self) -> str:
        """Return the person-and-Clip label every line of this ladder starts with."""
        if self.clip:
            return f'{self.person}: "{self.clip}"' if self.person else f'"{self.clip}"'
        return self.person or "this Clip"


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
                f"'{line.rstrip()}'. Fix or remove that line; this note cannot be "
                f"read until it is fixed."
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
        self._sync_file = None
        self._sync_dir = None
        self._scratch_register = None
        self._scratch_forget = None
        self._mutation_guard = None

    def set_mutation_guard(self, guard) -> None:
        """Attach the worker mutation guard around note writes."""
        self._mutation_guard = guard

    def _guard(self, detail: str):
        if self._mutation_guard is None:
            return nullcontext()
        return self._mutation_guard(detail)

    def configure_durability(
        self,
        sync_file=None,
        sync_dir=None,
        *,
        scratch_register=None,
        scratch_forget=None,
    ) -> None:
        """Attach the Android file and folder sync hooks for durable notes."""
        self._sync_file = sync_file
        self._sync_dir = sync_dir
        self._scratch_register = scratch_register
        self._scratch_forget = scratch_forget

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
        try:
            with open(path, "r", encoding="utf-8-sig", newline="") as handle:
                for line in handle:
                    record = NoteRecord.parse(line)
                    if record is not None:
                        records.append(record)
        except NoteError:
            raise
        except (OSError, UnicodeError) as error:
            raise NoteError(
                f"The day note could not be read as text: {error}. It was left "
                "exactly as it is so no progress is lost."
            ) from error
        return cls(path, records)

    def replace_records(self, records: Sequence[NoteRecord]) -> None:
        """Adopt an in-memory reading of the note without rewriting the file."""
        self._records = list(records)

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

    def all_records(self) -> Tuple[NoteRecord, ...]:
        """Return every record in the note, in order."""
        return tuple(self._records)

    def records(self, kind: str) -> Tuple[NoteRecord, ...]:
        """Return every record of *kind*, in the order the note holds them.

        The summary needs the reasons behind the counts, not just the counts, so
        the note is read back rather than a second tally being kept beside it.
        """
        return tuple(record for record in self._records if record.kind == kind)

    @staticmethod
    def _path_key(path: str) -> str:
        return path.replace("\\", "/")

    def has(self, record: NoteRecord) -> bool:
        """Return True when this exact record is already in the note."""
        return any(
            existing.kind == record.kind
            and self._path_key(existing.path) == self._path_key(record.path)
            and existing.detail == record.detail
            for existing in self._records
        )

    def handled_paths(self) -> set:
        """Return the exact relative paths of every file already handled.

        Separators are normalized to forward slashes; letter case is kept. The
        set holds only file records. A person the run skipped as a whole
        (several Clips, no merge yet) does not appear here, so the merge ticket
        is free to handle that person later.
        """
        return {
            self._path_key(record.path)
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

    def relocate_finished_day(self, old_path: str, new_path: str) -> bool:
        """Point a finished day's record at the file's new home.

        An older release recorded a finished day inside the person's folder.
        When that file is moved to the top of the Day Folder, the same done mark
        must name the place the file really sits, or the count of finished days
        and the next run's own reading would disagree. Only the two finished
        record kinds are touched, and only the record whose path is *old_path*;
        the rest of the note keeps its order and wording.
        """
        updated: List[NoteRecord] = []
        changed = False
        wanted = self._path_key(old_path)
        for record in self._records:
            if (
                record.kind in (NOTE_FIXED, NOTE_MERGED)
                and self._path_key(record.path) == wanted
                and record.path != new_path
            ):
                updated.append(
                    NoteRecord(
                        kind=record.kind, path=new_path, detail=record.detail
                    )
                )
                changed = True
            else:
                updated.append(record)
        if changed:
            self._rewrite(updated)
        return changed

    def remove_finished_day(self, old_path: str) -> bool:
        """Drop the done mark of a finished day that was merged and replaced.

        The manual merge-leftovers run builds one new day file from the recorded
        day file and the leftover Originals, then records the new file. The old
        finished record must not keep counting as a second day file for the same
        person, so only its FIXED or MERGED line is removed.
        """
        wanted = self._path_key(old_path)
        kept = [
            record
            for record in self._records
            if not (
                record.kind in (NOTE_FIXED, NOTE_MERGED)
                and self._path_key(record.path) == wanted
            )
        ]
        changed = len(kept) != len(self._records)
        if changed:
            self._rewrite(kept)
        return changed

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
        with self._guard("writing the day note"):
            temporary = os.path.join(
                os.path.dirname(self._path), TEMP_PREFIX + os.path.basename(self._path)
            )
            if self._scratch_register is not None:
                self._scratch_register(temporary)
            with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
                for record in records:
                    handle.write(record.line() + "\n")
                handle.flush()
                if self._sync_file is not None:
                    self._sync_file(temporary)
            os.replace(temporary, self._path)
            if self._scratch_forget is not None:
                self._scratch_forget(temporary)
            if self._sync_dir is not None:
                self._sync_dir(os.path.dirname(self._path))
            self._records = list(records)

    def _append_lines(self, lines: Sequence[str]) -> None:
        with self._guard("appending to the day note"):
            with open(self._path, "a", encoding="utf-8", newline="\n") as handle:
                for line in lines:
                    handle.write(line + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            if self._sync_dir is not None:
                self._sync_dir(os.path.dirname(self._path))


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
    linked: bool = False


@dataclass(frozen=True)
class FolderRecord:
    """One safe ordinary Person Folder and the physical identity seen at discovery."""

    name: str
    path: str
    device: int
    inode: int


@dataclass(frozen=True)
class ClipGroup:
    """Every eligible direct Original of one exact Clean Name and Recording Day.

    The group belongs to the written Clip name, never to the containing folder.
    ``folders`` lists every physical Person Folder its Clips came from, in
    discovery order. ``hold`` is non-empty when the group cannot be built
    safely (duplicate starts/basenames, linked or aliased inputs, ambiguous
    roles); the files stay exactly where they lie.
    """

    person: str
    clips: Tuple[ClipFile, ...]
    folders: Tuple[str, ...]
    hold: str = ""


@dataclass
class GroupPlan:
    """One exact group's resolved work for this run."""

    group: ClipGroup
    pending: List[str] = field(default_factory=list)
    hold: str = ""
    recorded: List[str] = field(default_factory=list)
    unrecorded: List[str] = field(default_factory=list)
    planned_name: str = ""
    promotion_hold: bool = False


@dataclass(frozen=True)
class PreparedClip:
    """One unit a day may be built from, with the facts the merge needs.

    A unit is one whole Clip, or one piece cut out of a damaged Clip. ``path`` is
    the file the day is built from, which is the Clip itself for a healthy unit
    and a scratch piece for a salvaged one; ``origin`` is always the Original Clip
    the unit descends from, because that is the only file a later step may
    recycle and the only path a person's note may name. ``piece`` says which of
    the two shapes this unit is, so a step never has to compare paths to know.

    The decoded facts are kept because the merge check needs each unit's own
    count through the day's conversion, and the sound facts need the picture's
    length. Decoding before anything is written means the check never has to
    trust a declared duration, and no file is read twice for one question.
    """

    path: str
    name: ClipName
    facts: DecodedFacts
    origin: str = ""
    piece: bool = False

    @property
    def original(self) -> str:
        """Return the Original Clip this unit came from, or its own path."""
        return self.origin or self.path


@dataclass(frozen=True)
class DayLayout:
    """Everything one Day Folder holds, sorted into the groups that matter.

    ``people`` are the Person Folders and ``clips`` their Clips. ``strays`` are
    the files inside a Person Folder whose names fit neither Clip shape (left
    alone and reported).

    The files at the top level are already told apart, because they mean four
    different things and only one of them is a Clip:

    * the day note and this program's own scratch are bookkeeping, skipped here
      and counted as nothing;
    * ``screen_clips`` are the Clip-shaped names with **no** person part: screen
      Clips, never touched, counted as one screen Clip each;
    * ``promoted_day_files`` are the Clip-shaped names **with** a person part that
      the day note names: finished days, never touched;
    * ``unrecorded_day_files`` are the Clip-shaped names **with** a person part
      that the note does not name: files this run did not write, never touched and
      never trusted as done;
    * ``mismatched`` are named Clips inside a Person Folder whose prefix does not
      exactly match that folder's spelling: kept where they are and reported.

    ``person_names`` is the one reading of "how many people does this folder speak
    for", so the report and the finished count cannot disagree.
    """

    day: datetime.date
    people: Tuple[str, ...]
    clips: Dict[str, Tuple[ClipFile, ...]]
    screen_clips: Tuple[str, ...]
    strays: Tuple[str, ...]
    promoted_day_files: Tuple[str, ...] = ()
    unrecorded_day_files: Tuple[str, ...] = ()
    mismatched: Tuple[str, ...] = ()
    groups: Tuple[ClipGroup, ...] = ()
    unsafe_folders: Tuple[str, ...] = ()
    folder_records: Tuple[FolderRecord, ...] = ()

    @property
    def person_names(self) -> Tuple[str, ...]:
        """Return every person this Day Folder speaks for, once each.

        A Person Folder, a promoted day file at the top, and a person-part file
        the note does not name can all speak for the same person; that is still
        one person, which is what makes a day cleaned twice report every person
        it had instead of nobody. The spelling is exact, so ``Adam`` and ``adam``
        are two people. The order is the folders first (what a run walks), then
        whoever only a top-level file speaks for.
        """
        found: List[str] = list(self.people)
        seen = set(found)
        for person in persons_named_in(
            self.promoted_day_files + self.unrecorded_day_files
        ):
            if person in seen:
                continue
            seen.add(person)
            found.append(person)
        return tuple(found)

    @property
    def promoted_persons(self) -> Tuple[str, ...]:
        """Return the persons whose finished day file sits at the top, once each."""
        return persons_named_in(self.promoted_day_files)

    @property
    def unrecorded_persons(self) -> Tuple[str, ...]:
        """Return the persons a file the note does not name speaks for, once each."""
        return persons_named_in(self.unrecorded_day_files)


@dataclass(frozen=True)
class PersonResult:
    """What one person's step did, and whether the run may carry on.

    ``handled`` is False when the person's day was deliberately left for a
    later run, which is the only honest answer for a person this run does not
    finish: their files are untouched and the day stays incomplete. The counts
    in the summary are read back from the day note, not accumulated here, so
    the note stays the one record of truth.

    ``refuses_run`` says why the person was left: a refusal for disk room is the
    one ending that stops the whole run, because the drive has just been measured
    short and writing anyone else's file into it is exactly what must not happen.
    A step that merely failed keeps the run going.

    ``stopped`` and ``action`` carry the day's own pass-or-fail cause and the
    sentence that tells a human what to do about it, for the one ending that is
    a machine fault rather than a verdict on the Clips: the index-rebuild tool
    that passed its startup check and then stopped answering. ``reason`` stays
    the plain sentence the ``Unfinished:`` line quotes.

    ``settled`` is the ending that is finished without a day file: every Clip in
    the day was settled — nothing in it was ever recorded, or nothing in it could
    be read — so there is nothing left to do and every Original stays exactly
    where it lies. Such a person counts as finished, not unfinished.

    ``machine_fault`` says the person was left because a machine stopped working
    — the tool gone or silent, the disk too full, the Clip still being written —
    rather than because a verdict about their Clips was reached. It is what lets
    the day's pass-or-fail line ask for another run only where that would help.
    """

    person: str
    handled: bool = True
    reason: str = ""
    refuses_run: bool = False
    stopped: str = ""
    action: str = ""
    settled: bool = False
    machine_fault: bool = False

    @classmethod
    def failed(
        cls,
        person: str,
        reason: str,
        *,
        refuses_run: bool = False,
        machine_fault: bool = False,
    ) -> "PersonResult":
        return cls(
            person=person,
            handled=False,
            reason=reason,
            refuses_run=refuses_run,
            machine_fault=machine_fault,
        )

    @classmethod
    def stopped_by_index_tool(cls, person: str) -> "PersonResult":
        return cls(
            person=person,
            handled=False,
            reason="the index rebuild tool stopped answering, so the day was left unfinished",
            stopped=(
                f"the index rebuild tool stopped answering, so {person}'s day "
                f"was left unfinished"
            ),
            action=REBUILD_TOOL_GONE_ACTION,
            machine_fault=True,
        )

    @classmethod
    def stopped_by_silent_tool(cls, person: str) -> "PersonResult":
        """The tool was stopped for going silent: a machine fault, not a verdict.

        Nothing was finished and nothing about the Clip's bytes was decided, so
        the person stays unfinished and a later run may try the whole job again.
        """
        return cls(
            person=person,
            handled=False,
            reason=tool_watchdog.TOOL_WENT_SILENT_SENTENCE,
            stopped=tool_watchdog.TOOL_WENT_SILENT_SENTENCE,
            machine_fault=True,
        )


@dataclass(frozen=True)
class StubProof:
    """One proved payload-free stub and the bytes/identity rechecked before a move."""

    path: str
    relative: str
    identity: dict
    kind: str


@dataclass(frozen=True)
class ClipSurvey:
    """What the ladder's read-only opening found for one Clip.

    ``healthy`` is R0's measurement when the Clip decoded cleanly, and ``None``
    when it did not. ``readable_seconds`` is R1's answer for a Clip that failed
    R0 — where its readable picture stops — and is ``None`` when it does not open
    at all. Both rungs write nothing, so the whole survey can be taken before any
    copy exists; that is what lets the room a damaged Clip needs be measured from
    the Clip itself, and a refusal at that point cost nothing.

    ``empty`` says R0 answered the fourth shape: the Clip holds nothing that was
    ever recorded, so it is settled there and then. An Empty Clip is not damaged
    — nothing in it is broken — and it needs no second copy, which is why it asks
    for no repair room.

    ``path``, ``relative`` and ``name`` travel with the answers so the half of
    the ladder that writes never has to look a Clip up a second time.

    ``picture_rescue_seconds`` is the health read's other answer: the Clip holds
    real sound but no picture that can be kept at all (no picture stream, or a
    picture that produced no frame). Its value is the sound's own measured
    length, and it means a black picture is built under that sound; ``None`` means
    this Clip is not a Picture Rescue.

    ``shape`` is the picture's own size, read during the survey for every Clip
    whose picture can enter the day file — including a damaged one, because a cut
    never changes a picture's size, so the Original's shape is what the day
    counts. ``None`` means the survey could not read it, which counts as an
    unreadable shape and widens the day to the square box. An Empty Clip and a
    Picture Rescue Clip abstain: their shape is never read and never counted.
    """

    path: str
    relative: str
    name: ClipName
    healthy: Optional[object] = None
    readable_seconds: Optional[float] = None
    empty: bool = False
    picture_rescue_seconds: Optional[float] = None
    shape: Optional[clip_normalizer.PictureShape] = None
    # Windows picture-first outcomes: a proved payload-free stub, or a Clip
    # with real sound/other payload and no recoverable picture. Both yield no
    # unit; a pictureless Original is protected, a stub may be recycled only
    # after recorded success or a recorded settled day.
    stub: bool = False
    pictureless: bool = False

    @property
    def damaged(self) -> bool:
        """True when this Clip has to be healed rather than used as it is.

        An Empty Clip is answered, not damaged: it is left out of the day and
        never taken through a rung, so it asks for no repair room either. A stub
        and a pictureless Clip are settled outcomes too, not ladder work.
        """
        return (
            self.healthy is None
            and not (self.empty or self.stub or self.pictureless)
        )


@dataclass(frozen=True)
class HealedClip:
    """What the ladder made of one Original Clip, and what the note must say.

    ``units`` is what the Clip contributes to the day: the whole Clip when it was
    healthy, one or more pieces when it had to be cut, and nothing when every
    piece failed. ``missing_seconds`` is the part of the Clip's own declared
    recording that no admitted piece holds. ``cut`` says the Clip was taken
    through the ladder at all, ``lost`` says nothing of it could enter the day,
    ``rebuilt`` says its missing picture index was rebuilt and the result was
    verified, and ``silence_built`` says the sound rescue had to build silence for
    one of its pieces.

    ``empty`` says the Clip holds nothing that was ever recorded: it yields no
    unit, it is named once in the note, and it is no Missing Time at all, because
    nothing in it ever existed to lose. Its Original is recycled with the day's
    other Originals.

    Nothing is written to the note from here: a record describes a Clip, and only
    a day that really passes may mark it done.
    """

    relative: str
    units: Tuple[PreparedClip, ...] = ()
    missing_seconds: float = 0.0
    cut: bool = False
    lost: bool = False
    silence_built: bool = False
    rebuilt: bool = False
    empty: bool = False
    # A Clip that still has to be given its black picture. The survey answers it
    # with the sound's own length, and the drop rung answers with it when nothing
    # of the picture could be kept; the half of the ladder that writes turns it
    # into a unit in :meth:`DayCleanup._from_survey`.
    picture_rescue_seconds: Optional[float] = None
    # A Clip whose contribution to the day is a built black picture. The BLACK
    # line is written by the promotion, because it is not a done mark.
    picture_built: bool = False
    # Windows picture-first outcomes: omitted completely from the day. A stub
    # is reported separately; a pictureless Clip keeps its Original protected.
    stub: bool = False
    pictureless: bool = False


@dataclass(frozen=True)
class HealedPerson:
    """Every unit one person's Clips yielded, in recording order, and the record.

    The day's path is decided from :attr:`units` alone — one unit takes the
    one-Clip path, two or more take the merge path, none gives up — because that
    is the number of things the day file can really be built from. The Clips
    behind the units are named once each in :attr:`clips`, so the note can mark
    them without the builder having to remember which piece came from where.
    """

    units: Tuple[PreparedClip, ...] = ()
    clips: Tuple[HealedClip, ...] = ()
    # The one box the survey fixed for this person's day, and whether at least one
    # counted picture really changed shape to fill it. Both travel with the units
    # so every build path and the day's own report read the same decision.
    box: Optional[clip_normalizer.PictureShape] = None
    stretched: bool = False

    @property
    def originals(self) -> Tuple[str, ...]:
        """Return the Original Clips whose parts are in the day, in order.

        A Clip that ended lost is deliberately absent: nothing of it is in the
        day, so it must stay exactly where it lies.
        """
        found: List[str] = []
        for unit in self.units:
            if unit.original not in found:
                found.append(unit.original)
        return tuple(found)

    @property
    def missing_seconds(self) -> float:
        """Return the Missing Time this person's healing leaves, in seconds."""
        return sum(clip.missing_seconds for clip in self.clips)


@dataclass
class CopyBatch:
    """The copies one several-unit day has written, and what became of them.

    Three lists grow together, one entry per unit that passed its own check: the
    copy's path (the caller deletes it as scratch), the numbers its decode
    reported (the day's check and accounting are built from them), and the unit
    behind it. ``failure`` is set only when a copy failed its check twice; the
    caller then gives the day up instead of joining a day that is missing a Clip
    it can never heal afterwards.
    """

    copies: List[str] = field(default_factory=list)
    measurements: List[object] = field(default_factory=list)
    survivors: List["PreparedClip"] = field(default_factory=list)
    failure: Optional["Failure"] = None
    # How many copies needed the one measured sound rewrite, and the failed
    # Clip's own picture count with its counting basis when a copy gave the day
    # up.
    repaired: int = 0
    failed_picture_count: Optional[int] = None
    failed_picture_basis: str = ""
    failed_picture_native: Optional[int] = None
    # Copies accepted through read-only exact proof (without a rewrite) and how
    # many of those were proof-only. Any escalation makes the joined file owe
    # exact joined D4 on its own timeline and again at its final name.
    escalated: int = 0
    proof_only: int = 0
    # Copies that used the shared sample-addressed sound correction once.
    corrected: int = 0
    corrections: List[object] = field(default_factory=list)

    @property
    def exact_required(self) -> bool:
        return self.escalated > 0


@dataclass(frozen=True)
class PromotedDay:
    """A day file that has passed every check and is at the top of its Day Folder.

    The person's step hands this back instead of a finished result, because the
    last two steps happen after the ladder's own scratch has been cleared: the
    Original Clips go to the bin one by one (P5), and the folder follows only
    when it really holds nothing (P6). ``missing_seconds`` is what the healed
    sentence of 3.6 has to say, and is zero for a clean day.

    ``day_file`` is the path the file now owns at the top, so the record and the
    sentence both name the file where a human will find it. ``folders`` lists
    every physical Person Folder the group's Clips came from, because an exact
    Clip-name group can span more than one folder.
    """

    person: str
    person_folder: str
    day_file: str
    missing_seconds: float = 0.0
    folders: Tuple[str, ...] = ()


@dataclass(frozen=True)
class StagedDay:
    """A proved day file still in the worker's private scratch, not yet published.

    It carries the exact staged path, intended final path, route (single-Clip
    versus merged), the proof callback for the final name, the auxiliary note
    records and the Originals the worker admitted for disposal after publication.
    The worker never moves it, writes the shared note or recycles anything.
    """

    person: str
    staged_path: str
    final_path: str
    record_kind: str
    record_detail: str
    healed: HealedPerson
    prove_final: Callable[[str], Optional[str]]
    silenced: Tuple[str, ...] = ()
    built_pictures: bool = True
    auxiliary_records: Tuple[Tuple[str, str, str], ...] = ()
    authorized_originals: Tuple[str, ...] = ()
    folder: str = ""
    proof: Optional[dict] = None


@dataclass(frozen=True)
class DayFileExpectation:
    """What a day file at the top would have to hold, measured from her Clips.

    ``pieces`` are the picture counts the day file must add up to, each measured
    through the day's own conversion, with an Empty Clip left out and a Clip that
    held no picture counted as the black picture the day carries in its place.

    ``name`` is the name this day would write, ``contributing`` is how many Clips
    really went into it (the same number decides whether the day reads as a
    single-Clip day or a merged one), ``silenced`` names the Clips whose sound the
    day had to fill with silence, and ``empties`` names the Clips that hold
    nothing — left out of the sum, but named once in the note when the files are
    recycled. An adopted day therefore says the same things a built one would.

    ``problem`` is the plain sentence that stopped the sum being measured — a
    Clip that could not be read whole, or no Clip that holds anything at all. An
    expectation with a problem is never compared with anything.
    """

    name: str = ""
    pieces: Tuple[object, ...] = ()
    contributing: int = 0
    silenced: Tuple[str, ...] = ()
    empties: Tuple[str, ...] = ()
    problem: str = ""
    admitted_exact: Optional[object] = None
    # Windows pending paths omitted from the expectation: verified stubs are
    # disposable only after the result is proved; pictureless Originals are
    # protected and never removed by this path.
    stubs: Tuple[str, ...] = ()
    pictureless: Tuple[str, ...] = ()

    @property
    def measured(self) -> bool:
        """True when the Clips added up to a sum a file can be proved against."""
        return not self.problem and bool(self.pieces)

    @property
    def seconds(self) -> float:
        """Return the picture time of the sum, which is the day file's length."""
        return sum(
            piece.pictures for piece in self.pieces
        ) / clip_normalizer.TARGET_FRAME_RATE

    @property
    def merged(self) -> bool:
        """True when the day is judged as a re-encoded, several-Clip day."""
        return self.contributing != 1


@dataclass(frozen=True)
class HealedDayReport:
    """One healed person's day, in the words the summary block uses.

    ``damaged`` is how many of the person's Clips the ladder had to touch,
    ``missing_seconds`` is the Missing Time their day file does not hold,
    ``lost`` is how many Clips nothing in could be read, ``rescued`` is how many
    Clips a black picture was built for, and ``dropped`` is how many Clips that
    held nothing were left out of the day. Every figure is read back from the
    note's own records, so a resumed run reports the whole day and the note
    stays the one record of truth.

    A report only ever exists for a person whose day file is at the top: that is
    what lets the sentence say "her day file" without lying. A person with no day
    file is settled by :class:`SettledDayReport`, never healed.

    The sentence is built here rather than at each surface, so the note, the
    console and any later reader say the same plain words.
    """

    person: str
    damaged: int = 0
    missing_seconds: float = 0.0
    lost: int = 0
    rescued: int = 0
    dropped: int = 0
    broken: int = 0

    def sentence(self) -> str:
        """Return the one sentence a human reads about this person's day."""
        clauses: List[str] = []
        if self.damaged:
            clauses.append(
                f"{self.damaged} {clip_word(self.damaged)} "
                f"{'was' if self.damaged == 1 else 'were'} damaged"
            )
        if self.missing_seconds > 0.0:
            clauses.append(
                f"{spoken_seconds(self.missing_seconds)} is missing from her day file"
            )
        else:
            clauses.append("nothing is missing from her day file")
        if self.lost:
            clauses.append(
                f"{self.lost} {clip_word(self.lost)} could not be read at all, "
                f"so her day file does not contain "
                f"{'it' if self.lost == 1 else 'them'}"
            )
        if self.rescued:
            clauses.append(
                f"{self.rescued} {clip_word(self.rescued)}: no picture was ever "
                f"recorded in {'it' if self.rescued == 1 else 'them'}, so the day "
                f"file carries a black picture in its place"
            )
        if self.dropped:
            clauses.append(
                f"{self.dropped} {clip_word(self.dropped)}: nothing was ever "
                f"recorded in {'it' if self.dropped == 1 else 'them'}, so "
                f"{'it was' if self.dropped == 1 else 'they were'} left out of the day"
            )
        if self.broken:
            clauses.append(
                f"{self.broken} {clip_word(self.broken)} "
                f"{'was' if self.broken == 1 else 'were'} broken "
                f"({'it held' if self.broken == 1 else 'they held'} only sound and "
                f"no picture), so {'it was' if self.broken == 1 else 'they were'} "
                f"left out of the day and recycled"
            )
        return f"{self.person} - " + "; ".join(clauses)


@dataclass(frozen=True)
class SettledDayReport:
    """One settled person's day: finished, with no day file at all.

    ``lost`` and ``dropped`` are read from the note's own ``LOST`` and ``EMPTY``
    records, so the sentence says what was in the Clips and what was done with
    it. ``protected`` counts pictureless Clips whose Originals are kept, and
    ``stubs`` counts proved payload-free stubs, reported apart from EMPTY and
    LOST. The ending itself is the note's one settled sentence, quoted here
    unchanged, so the note and the summary cannot drift apart.
    """

    person: str
    lost: int = 0
    dropped: int = 0
    protected: int = 0
    stubs: int = 0
    broken: int = 0

    def sentence(self) -> str:
        """Return the one sentence a human reads about this person's day."""
        clauses: List[str] = []
        if self.lost:
            clauses.append(
                f"{self.lost} {clip_word(self.lost)} could not be read at all"
            )
        if self.dropped:
            clauses.append(
                f"{self.dropped} {clip_word(self.dropped)}: nothing was ever "
                f"recorded in {'it' if self.dropped == 1 else 'them'}"
            )
        if self.protected:
            clauses.append(
                f"{self.protected} {clip_word(self.protected)} had no recoverable "
                f"picture and held real sound or other payload, so "
                f"{'its Original was' if self.protected == 1 else 'their Originals were'} kept"
            )
        if self.broken:
            clauses.append(
                f"{self.broken} {clip_word(self.broken)} "
                f"{'was' if self.broken == 1 else 'were'} broken "
                f"({'it held' if self.broken == 1 else 'they held'} only sound and "
                f"no picture), so {'it was' if self.broken == 1 else 'they were'} "
                f"recycled"
            )
        if self.stubs:
            clauses.append(
                f"{self.stubs} {clip_word(self.stubs)} "
                f"{'was' if self.stubs == 1 else 'were'} a proved payload-free stub"
            )
        if not clauses:
            clauses.append("nothing in it could be read")
        ending = (
            "no day file can be built; the broken audio-only Original was recycled"
            if self.broken
            and not (self.lost or self.dropped or self.protected or self.stubs)
            else SETTLED_DAY_NOTE
        )
        return (
            f"{self.person} - " + "; ".join(clauses) + ". Settled: " + ending
        )


@dataclass
class PersonDay:
    """One person's counts while the summary block is being built.

    The four healing counts and the byte verdicts are read from the note's own
    records, so this is a running tally rather than a second source of truth:
    ``damaged`` counts rebuilt and salvaged Clips, ``missing_seconds`` their
    Missing Time, ``lost`` the Clips nothing could be read from, ``rescued`` the
    Clips a black picture was built for, and ``dropped`` the Clips that held
    nothing. ``verdicts`` counts the two byte verdicts (``LOST``, ``EMPTY``),
    which is what says whether every Clip of the day was decided.
    """

    person: str
    damaged: int = 0
    missing_seconds: float = 0.0
    lost: int = 0
    rescued: int = 0
    dropped: int = 0
    protected: int = 0
    stubs: int = 0
    broken: int = 0
    verdicts: int = 0


@dataclass(frozen=True)
class DayLook:
    """What this run knows about a day file it has just finished building.

    The Picture line is measured from the file itself, so none of this replaces
    that read. It carries only the four things the file cannot say: the Day Box
    the survey fixed, whether a counted picture really changed shape to fill it,
    whether the picture was the one copied untouched, and whether this run built
    the file at all. A day the run merely read has no entry, and so gets its
    measured facts with no story attached.
    """

    box: Optional[clip_normalizer.PictureShape] = None
    stretched: bool = False
    copied: bool = False
    built: bool = False


@dataclass(frozen=True)
class PictureReport:

    """One person's day file as the Picture line and its warnings say it.

    ``frame`` and ``codec`` are the facts the file itself reported, never the
    settings the current run would have used: a file an earlier run wrote is
    named by what it really wears. ``copied`` and ``built`` are what this run
    knows about how it came to be — a picture copied untouched keeps the
    recorder's own H.264, a built one was written by the run's one rung — and an
    adopted file knows neither, so its line carries no story.

    ``stretched`` and ``square`` are the survey's own answers for a day this run
    built, and both are false for a day it only read: the warnings describe what
    the run did, and a run that did nothing has nothing to warn about.
    """

    person: str
    frame: Optional[object] = None
    codec: str = ""
    built: bool = False
    copied: bool = False
    stretched: bool = False
    square: bool = False

    @property
    def codec_words(self) -> str:
        """Return the codec phrase the Picture line uses for this file."""
        if self.frame is None and not self.codec:
            return ""
        if self.codec == clip_normalizer.FAMILY_H265:
            return f"picture {clip_normalizer.FAMILY_H265}"
        if self.codec == clip_normalizer.FAMILY_H264:
            if self.built and self.copied:
                return f"picture {COPIED_CODEC_SAID}"
            if self.built:
                return f"picture {FALLBACK_CODEC_SAID}"
            return f"picture {clip_normalizer.FAMILY_H264}"
        return "picture of a codec the file did not name"

    def line(self) -> str:
        """Return the whole Picture line for this person."""
        if self.frame is None and not self.codec:
            return f"{PICTURE_LABEL}{self.person} - {SOUND_ONLY_PICTURE_SAID}"
        if self.frame is None:
            return (
                f"{PICTURE_LABEL}{self.person} - its frame could not be read, "
                f"{self.codec_words}"
            )
        return (
            f"{PICTURE_LABEL}{self.person} - {frame_words(self.frame)}, "
            f"{self.codec_words}"
        )

    def warnings(self) -> Tuple[str, ...]:
        """Return the warning sentences that belong under this person's line."""
        said: List[str] = []
        if self.square:
            said.append(BARS_SAID)
        elif self.stretched:
            said.append(STRETCHED_SAID)
        return tuple(said)


@dataclass(frozen=True)
class LeftOutReport:
    """One person's day that was built, with a Clip that held nothing left out.

    A Clip that held nothing is not healing, so it is said apart from the healed
    block. The sentence carries the count and the client's own words: nothing was
    ever recorded in it.
    """

    person: str
    dropped: int

    def sentence(self) -> str:
        """Return the one sentence a human reads about this person's day."""
        return (
            f"{self.person} - {self.dropped} {clip_word(self.dropped)}: nothing "
            f"was ever recorded in "
            f"{'it' if self.dropped == 1 else 'them'}, so "
            f"{'it was' if self.dropped == 1 else 'they were'} left out of the day"
        )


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

    ``action`` is the instruction the pass-or-fail line ends with. It is empty for
    the ordinary "try again after fixing the cause" ending, and carries its own
    sentence when the cause is a machine that stopped answering — a human reading
    it then knows the one thing to do.

    ``unfinished`` names every person whose step failed, one sentence each, with
    the reason the step gave. The run carries on past a failed person, so this is
    where a human reads who was left and why; those people are not done marks, so
    the next run retries them.

    ``healed``, ``missing_seconds`` and ``lost`` are the healing counts, read
    back from the note's own ``REBUILT`` / ``SALVAGED`` / ``LOST`` records, so a
    resumed run reports the whole day rather than only its own work.
    ``promoted`` is how many finished day files sit at the top of the Day Folder.
    ``healed_days`` carries one plain sentence per healed person, already worded,
    so every surface that prints the summary says the same thing. ``settled`` and
    ``settled_days`` are the same for the days that produced nothing: they are
    said as settled, never as healed. ``left_out`` names the days that were built
    with a Clip that held nothing left out.

    ``machine_fault`` says whether the run stopped because a machine is at fault
    rather than because a verdict about Clips was reached. It is the one thing
    that decides whether the pass-or-fail line may ask for the cleanup again.
    """

    day: Optional[datetime.date]
    people: int
    fixed: int
    merged: int
    recycled: int
    skipped: int
    screen_clips: int
    complete: bool
    healed: int = 0
    missing_seconds: float = 0.0
    lost: int = 0
    promoted: int = 0
    healed_days: Tuple[str, ...] = ()
    settled: int = 0
    settled_days: Tuple[str, ...] = ()
    left_out: Tuple[str, ...] = ()
    reminder: str = ""
    skips: Tuple[str, ...] = ()
    left_behind: Tuple[str, ...] = ()
    people_finished: Optional[int] = None
    stopped: str = ""
    unfinished: Tuple[str, ...] = ()
    action: str = ""
    machine_fault: bool = False
    pictures: Tuple["PictureReport", ...] = ()
    kept: Tuple[str, ...] = ()
    group_outcomes: Tuple[str, ...] = ()
    folder_outcomes: Tuple[str, ...] = ()
    pending_originals: Tuple[str, ...] = ()
    protected_originals: Tuple[str, ...] = ()
    stubs: Tuple[str, ...] = ()

    def payload(self) -> str:
        """Return ``key=value`` pairs, the shape the note's SUMMARY line uses.

        The machine-readable line comes first in the note's summary block so a
        script can read the counts without parsing the sentences under it: the
        day, the file counts, whether the day completed, then the four healing
        counts in their pinned order — healed people, missing seconds, lost Clips
        and day files at the top. The reminder, when there is one, rides on the
        end as its own plain sentence: the note keeps it forever beside the
        counts, which is where a human reading the folder will look.
        """
        day_text = self.day.isoformat() if self.day else "unknown"
        text = (
            f"day={day_text} people={self.people} fixed={self.fixed} "
            f"merged={self.merged} recycled={self.recycled} "
            f"skipped={self.skipped} screen-clips={self.screen_clips} "
            f"complete={'yes' if self.complete else 'no'}"
        )
        # The healing counts come after ``complete=``, in the order the design
        # pins, so a script reads one shape whatever the day was.
        text += (
            f" healed={self.healed} missing={int(round(self.missing_seconds))} "
            f"lost={self.lost} promoted={self.promoted}"
        )
        if self.stubs:
            text += f" stubs={len(self.stubs)}"
        if self.reminder:
            text += f" reminder=\"{self.reminder}\""
        return text

    def report_lines(self) -> Tuple[str, ...]:
        """Return the summary as the sentences a human reads, in one order.

        Every item the spec demands is here: the day, the people, the four
        counts, the reason behind each skip, the files left behind and why, one
        ``Unfinished:`` line per person whose step failed (with that step's own
        reason), whether the day completed, the empty-the-recycle-bin reminder
        when space was tight, the single screen-Clip count, the accepted limit of
        every recording, and the day block: how many days were healed, one plain
        sentence per healed person, one per day with a Clip left out, how many
        days were settled, one sentence per settled person, one **Picture** line
        per person whose day file exists with its two possible warnings directly
        under it, how many day files sit at the top, and the footnote that says
        what a healed day file holds. Both the note and the console render these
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
            f"{HEALED_DAYS_LABEL}{self.healed}",
        ]
        for item in self.healed_days:
            lines.append(f"{HEALED_PERSON_LABEL}{item}")
        for item in self.left_out:
            lines.append(f"{LEFT_OUT_LABEL}{item}")
        lines.append(f"{SETTLED_DAYS_LABEL}{self.settled}")
        for item in self.settled_days:
            lines.append(f"{SETTLED_PERSON_LABEL}{item}")
        # The Picture line sits directly after the healed/settled per-person
        # lines and before the screen-Clip count, one line per person whose day
        # file exists, each with its own warnings directly beneath it.
        for picture in self.pictures:
            lines.append(picture.line())
            for warning in picture.warnings():
                lines.append(f"{'':16}{warning}")
        if self.kept:
            lines.append(f"Kept on purpose: {len(self.kept)}")
            for item in self.kept:
                lines.append(f"  {item} was left in place on purpose")
        lines.append(f"screen Clips left untouched: {self.screen_clips}")
        lines.append(f"{DAY_FILES_AT_TOP_LABEL}{self.promoted}")
        if self.group_outcomes:
            lines.append(f"Exact groups:   {len(self.group_outcomes)}")
            for item in self.group_outcomes:
                lines.append(f"Group:          {item}")
        if self.folder_outcomes:
            recycled_folders = sum(
                1 for item in self.folder_outcomes if item.endswith("folder recycled")
            )
            lines.append(f"Folders recycled: {recycled_folders}")
            for item in self.folder_outcomes:
                lines.append(f"Folder closeout: {item}")
        if self.pending_originals:
            lines.append(f"Pending Originals: {len(self.pending_originals)}")
            for item in self.pending_originals:
                lines.append(f"  pending Original: {item}")
        if self.stubs:
            lines.append(f"Confirmed stubs: {len(self.stubs)}")
            for item in self.stubs:
                lines.append(f"  confirmed stub: {item}")
        if self.protected_originals:
            lines.append(
                f"Settled Originals kept: {len(self.protected_originals)}"
            )
            for item in self.protected_originals:
                lines.append(f"  settled Original: {item}")
        for item in self.left_behind:
            lines.append(f"Left behind:    {item}")
        for item in self.unfinished:
            lines.append(f"Unfinished:     {item}")
        lines.append(self.complete_line())
        if self.reminder:
            lines.append(self.reminder)
        lines.append(ACCEPTED_LIMIT)
        lines.append(HEALED_FOOTNOTE)
        return tuple(lines)

    def people_line(self) -> str:
        """Return the people count, with how many finished and how many stopped.

        The split is what the decision ticket's worked example shows, and it is
        the number a human wants: three people, two done, one still waiting. The
        stopped count is read from the unfinished list, never compiled beside it,
        so the two surfaces can never disagree. A run that was refused before it
        reached a person stops no one: the line then says how many finished and
        leaves the rest uncounted, rather than inventing a verdict for them.
        """
        stopped = len(self.unfinished)
        if self.people_finished is None:
            finished = self.people - stopped
        else:
            finished = self.people_finished
        finished = max(0, min(finished, self.people - stopped))
        if stopped:
            return (
                f"People:         {self.people} ({finished} finished, "
                f"{stopped} stopped)"
            )
        if finished == self.people:
            return f"People:         {self.people} (all finished)"
        return f"People:         {self.people} ({finished} finished)"

    def skipped_line(self) -> str:
        """Return the skip count with every reason after it, or the bare count."""
        if not self.skips:
            return f"Files skipped:  {self.skipped}"
        return f"Files skipped:  {self.skipped} - " + "; ".join(self.skips)

    def complete_line(self) -> str:
        """Return the pass-or-fail line, worded as the note and the console use it.

        A stopped run names its own reason when it has one, so a folder read
        months later still says why the day never finished. Only a machine fault
        adds the one instruction that may ask for another run; a verdict about
        Clips states its reason and stops, because a later run would decide the
        same thing again.
        """
        action = self.action or (
            MACHINE_FAULT_ACTION if self.machine_fault else ""
        )
        if self.complete:
            return "Day complete:   yes"
        if self.stopped:
            reason = self.stopped.rstrip(".")
            if action:
                return f"Day complete:   NO - {reason}. {action}."
            return f"Day complete:   NO - {reason}."
        if action:
            return f"Day complete:   NO - {action}."
        return "Day complete:   NO"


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
        and the instruction; a real run's summary always does, because the block
        states why it stopped. Only a machine fault adds the instruction that may
        ask for another run, and a run with no summary at all never started, so
        it states its reason and stops.
        """
        summary = self.summary
        if summary is not None:
            line = summary.complete_line()
        else:
            line = self._complete_word()
            if not self.completed:
                line += " - the run never started"

        reason = self.reason.rstrip(".")
        if not self.completed and summary is not None:
            if reason and reason not in line:
                line = f"{self._complete_word()} - {reason}"
                if summary.action:
                    line += f". {summary.action}"
                elif summary.machine_fault:
                    line += f". {MACHINE_FAULT_ACTION}"
        elif not self.completed and reason and reason not in line:
            line = f"{self._complete_word()} - {reason}"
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


@dataclass(frozen=True)
class PublishContext:
    """What a disposition extension knows before and after publication."""

    person: str
    day_folder: str
    person_folder: str
    temporary_path: str
    final_path: str
    record_kind: str
    record_detail: str
    originals: Tuple[str, ...] = ()
    staged_identity: object = None
    file_ops: object = None
    input_guard: object = None
    note: object = None
    auxiliary_records: Tuple[Tuple[str, str, str], ...] = ()


@dataclass(frozen=True)
class DispositionOutcome:
    """What a disposition extension did after a verified day file was recorded."""

    failure: str = ""
    machine_fault: bool = False
    kept_originals: Tuple[str, ...] = ()
    kept_folder: str = ""
    messages: Tuple[str, ...] = ()
    promoted_detail: str = ""


@dataclass(frozen=True)
class RecoveryContext:
    """What a recovery-capable disposition sees before a run continues."""

    day_folder: str
    note: object
    layout: object
    file_ops: object = None
    input_guard: object = None
    before_change: Optional[Callable[[str], Optional[str]]] = None


@dataclass(frozen=True)
class RecoveryOutcome:
    """What receipt reconciliation did before the ordinary run path."""

    failed: Tuple[Tuple[str, str], ...] = ()
    messages: Tuple[str, ...] = ()
    changed: bool = False
    handled_persons: Tuple[str, ...] = ()
    fatal: str = ""


class DayDisposition:
    """Extension point for moving or keeping Originals after publication.

    The default engine keeps its Windows recycle path and never calls this.
    The Android keep mode returns an outcome that leaves everything in place.
    Ticket 06 supplies the receipt-backed recovery implementation here.
    """

    def before_publish(self, context: PublishContext) -> Optional[str]:
        return None

    def after_publish(self, context: PublishContext) -> DispositionOutcome:
        return DispositionOutcome()

    def reconcile(self, context: RecoveryContext) -> RecoveryOutcome:
        return RecoveryOutcome()


# A stop that has already arrived must not let a new publication or recovery
# write begin; the already-entered guarded step and the stop's own summary and
# closeout still finish to their durable boundary.
_STOP_BLOCKED_MUTATION_PREFIXES = (
    "publishing a day file",
    "adopting an unrecorded day file",
    "recovering a legacy day file",
    "reconciling cleanup recovery records",
    "reconciling hardware promotion records",
    "disposing leftover Originals",
)


def _record_still_in_ledger(day_folder: str, token: Optional[str]) -> bool:
    """Return True when *token* still has a durable promotion record.

    A failed publication that kept its promotion record owns the staged file
    and must not remove it; a missing token or an unreadable ledger is held
    conservatively.  This is the same check the hardware publisher uses.
    """
    if not token:
        return False
    from . import promotion_record

    records, problem = promotion_record.read_promotion_ledger(day_folder)
    if records is None:
        return True
    return any(record.token == token for record in records)


def _guarded_mutation(detail: str):
    """Wrap one mutation method in the cleanup's shared unsafe-mutation guard."""

    def decorate(method):
        @functools.wraps(method)
        def wrapper(self, *args, **kwargs):
            with self._guard_mutation(detail):
                return method(self, *args, **kwargs)

        return wrapper

    return decorate


class DayCleanup:
    """Cleans exactly one Day Folder: one run, one day, no sweeping.

    The caller points it at a Day Folder and either asks :meth:`check_readiness`
    (which changes nothing) or calls :meth:`run` (which finishes the day or
    leaves it unfinished, never half-done by accident).

    Every boundary is a parameter: *runner* starts the recording tool,
    *watch_runner* runs a long tool job under the watchdog (with
    *watchdog_seconds* as the window it allows without new reported time),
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
        untrunc_path: Optional[str] = None,
        index_check: Optional[Callable] = None,
        rebuild_runner: Optional[Callable] = None,
        runner: Optional[Callable] = None,
        watch_runner: Optional[Callable] = None,
        watchdog_seconds: float = tool_watchdog.WATCHDOG_WINDOW_SECONDS,
        shape_reader: Optional[Callable[[str, str], Optional[object]]] = None,
        sound_reader: Optional[Callable[[str, str], object]] = None,
        encoder_chooser: Optional[Callable[[], "clip_normalizer.Encoder"]] = None,
        requested_encoder: Optional[str] = None,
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
        ignore_disk_constraints: bool = False,
        empty_clips: str = EMPTY_CLIPS_DROP,
        pictureless_day_file: str = PICTURELESS_BLACK,
        thin_days: str = THIN_DAYS_KEEP,
        stray_day_file: str = STRAY_DAY_FILE_ADOPT,
        leftover_originals: str = LEFTOVER_ORIGINALS_FINISH,
        merge_leftovers: bool = False,
        gate=None,
        stop_requested=None,
        media=None,
        input_guard=None,
        disposition: Optional[DayDisposition] = None,
        repair=None,
        file_ops=None,
        strict_prior_results: bool = False,
        staging_root: Optional[str] = None,
        scratch_ledger=None,
        scratch_sweeper=None,
        mutation_guard=None,
        hardware_check=None,
        process_supervisor=None,
        hardware_only: bool = False,
        hardware_target=None,
        hardware_pin: Optional[str] = None,
        hardware_target_resolver=None,
        hardware_reprobe=None,
        stage_only: bool = False,
        scratch_token: Optional[str] = None,
        resource_ledger=None,
        resource_target_key: Optional[str] = None,
        ultra_processor=None,
    ) -> None:
        self._gate = gate
        self._resource_ledger = resource_ledger
        self._resource_target_key = resource_target_key
        self._ultra_processor = ultra_processor
        self._hardware_check = hardware_check
        self._hardware_only = bool(hardware_only)
        self._hardware_target = hardware_target
        self._hardware_targets: Tuple[object, ...] = ()
        self._hardware_pin = hardware_pin
        self._hardware_target_resolver = hardware_target_resolver
        self._hardware_reprobe = hardware_reprobe
        self._hardware_failures: List[HardwareCommandFailure] = []
        self._hardware_encode_intervals: List[HardwareEncodeInterval] = []
        self._attempt_person = ""
        self._stage_only = bool(stage_only)
        self._staged_result: Optional[StagedDay] = None
        # Optional parallel-worker hooks: the coordinator's cancellation check
        # and its atomic repair-reserve expansion. Ordinary and serial runs
        # leave both unset and keep their existing behaviour.
        self._cancel_requested = None
        self._repair_reserve_hook = None
        # Optional immutable-proof observation hook used only by the independent
        # Clip/Unit staging path. Ordinary, Android and hardware-only runs leave
        # it unset and keep their behaviour byte for byte.
        self._staging_proof_hook = None
        self._boundary_kwargs = {
            "tool_path": tool_path,
            "untrunc_path": untrunc_path,
            "index_check": index_check,
            "rebuild_runner": rebuild_runner,
            "runner": runner,
            "watch_runner": watch_runner,
            "watchdog_seconds": watchdog_seconds,
            "shape_reader": shape_reader,
            "sound_reader": sound_reader,
            "encoder_chooser": encoder_chooser,
            "requested_encoder": requested_encoder,
            "capability_probe": capability_probe,
            "recycle": recycle,
            "recycle_probe": recycle_probe,
            "free_space_bytes": free_space_bytes,
            "clock": clock,
            "wall_clock": wall_clock,
            "sleep": sleep,
            "max_wait_seconds": max_wait_seconds,
            "wait_poll_seconds": wait_poll_seconds,
            "growth_check_seconds": growth_check_seconds,
            "disk_warn_bytes": disk_warn_bytes,
            "disk_stop_bytes": disk_stop_bytes,
            "ignore_disk_constraints": ignore_disk_constraints,
            "empty_clips": empty_clips,
            "pictureless_day_file": pictureless_day_file,
            "thin_days": thin_days,
            "stray_day_file": stray_day_file,
            "leftover_originals": leftover_originals,
            "merge_leftovers": merge_leftovers,
            "gate": gate,
            "stop_requested": stop_requested,
            "mutation_guard": mutation_guard,
            "process_supervisor": process_supervisor,
            "resource_ledger": resource_ledger,
            "resource_target_key": resource_target_key,
        }
        self._promotion_holds: set = set()
        self._promotion_hold_reasons: Dict[str, str] = {}
        # Optional cooperative stop check for a planned reboot handoff. It is
        # consulted only between whole persons/groups, never during a
        # publication or disposition step already in flight.
        self._stop_requested = stop_requested
        self._media = media
        self._input_guard = input_guard
        self._disposition = disposition
        self._repair = repair
        self._file_ops = file_ops
        self._strict_prior_results = bool(strict_prior_results)
        self.merge_leftovers = bool(merge_leftovers)
        self._staging_root = staging_root
        self._scratch_ledger = scratch_ledger
        self._scratch_sweeper = scratch_sweeper
        self._android_park_problem = ""
        self._intentionally_kept: set = set()
        self._disposition_identities: Dict[str, object] = {}
        self._held_original_reports: set = set()
        self._run_messages: List[str] = []
        self._guard_waited = False
        self._recovery_failed: Dict[str, str] = {}
        self._recovery_handled: set = set()
        self._receipt_claim_problems: Dict[str, str] = {}
        self._day_folder = os.path.abspath(day_folder) if day_folder else None
        self._mutation_callback = mutation_guard
        self._mutation_depth = 0
        # Set only while the controlled promotion caller holds its verified
        # recording-exclusion scope for one authoritative finish.
        self._active_recording_exclusion = None
        self._initial_safe_hook = None
        if self._mutation_callback is None and os.environ.get(
            "TGUI_HANDOFF_STATE_DIR"
        ):
            try:
                from . import handoff as _handoff

                _ident = _handoff.current_process_identity()
                _folder = self._day_folder or ""
                self._mutation_callback = (
                    lambda detail: _handoff.worker_mutation_guard(
                        "daily_cleanup",
                        detail,
                        identity=_ident,
                        day_folder=_folder,
                    )
                )
                self._initial_safe_hook = lambda: _handoff.record_worker_checkpoint(
                    "daily_cleanup",
                    safe=True,
                    identity=_ident,
                    phase="boundary",
                    day_folder=_folder,
                )
            except Exception:
                self._mutation_callback = None
                self._initial_safe_hook = None
        self._tool_path = tool_path
        self._untrunc_path = index_rebuild.resolve_tool_path(untrunc_path)
        self._process_supervisor = process_supervisor
        if runner is None and process_supervisor is not None:
            raw_run = lambda command: bounded_capture.run_bounded_command(
                command,
                reducer=reducer_for_command(command),
                spawn=process_supervisor.spawn,
            )
        else:
            raw_run = runner or run_bounded_cleanup_command
        self._run = self._stop_guarded_tool(_guard_tool_runner(raw_run))
        # The index-rebuild program prints no progress at all, so the watchdog has
        # no heartbeat to listen to and must never judge it. It stays on the
        # ordinary bounded boundary, deliberately, while every video-tool run is
        # watched. Its own rebuild wrapper keeps its typed launch answer.
        self._rebuild_run = self._stop_guarded_tool(rebuild_runner or raw_run)
        self._watchdog_seconds = watchdog_seconds
        # The seam every long tool run goes through. When no runner was supplied,
        # the real one watches the tool's own progress lines, so a run that falls
        # silent is stopped after the window. When a caller replaced the process
        # boundary, that replacement stands for the watch too: there is no
        # process left to read a heartbeat from. The delegation stays late-bound,
        # so a test that swaps the runner after construction is still honoured.
        self._default_watch = False
        if watch_runner is not None:
            self._watch_run = self._stop_guarded_tool(
                _guard_tool_runner(watch_runner)
            )
        elif runner is None:
            # _run_watched raises the same typed machine fault for a launch error.
            self._watch_run = self._run_watched
            self._default_watch = True
        else:
            self._watch_run = lambda command: self._run(command)
        # Observe every hardware video-writing command so a runtime failure can
        # be classified from the tool's own words, and so live verification can
        # read the actual adapter/encoder intervals.
        self._run = self._observe_hardware_writes(self._run)
        if self._default_watch or watch_runner is not None:
            self._watch_run = self._observe_hardware_writes(self._watch_run)
        # Reading a picture's size needs the tool's raw bytes, not its text, so the
        # reader is its own injection. Tests replace it, so no test starts a tool
        # for its own bytes; the default is the real measurement.
        if shape_reader is not None:
            base_shape = shape_reader
        elif process_supervisor is not None:
            base_shape = lambda tool, path: clip_normalizer.read_picture_shape(
                tool,
                path,
                spawn=lambda command: process_supervisor.spawn(
                    command, stderr=subprocess.DEVNULL
                ),
            )
        else:
            base_shape = clip_normalizer.read_picture_shape
        self._read_shape = self._stop_guarded_shape(base_shape)
        if self._resource_ledger is not None:
            ledger = self._resource_ledger

            def _ledger_target_key():
                key = getattr(self, "_resource_target_key", None)
                if key:
                    return key
                target = getattr(self, "_hardware_target", None)
                if target is None:
                    return None
                key_getter = getattr(
                    ledger, "target_key_for_hardware_target", None
                )
                if key_getter is not None:
                    try:
                        return key_getter(target)
                    except Exception:
                        return None
                return None

            def _ledger_group():
                return getattr(self, "_attempt_person", "") or ""

            def _ledger_meta():
                return getattr(self, "_ultra_grant_meta", None)

            self._run = ledger.wrap_tool_runner(
                self._run,
                target_key_getter=_ledger_target_key,
                group_getter=_ledger_group,
                meta_getter=_ledger_meta,
                task="tool",
            )
            if not (watch_runner is None and runner is not None):
                self._watch_run = ledger.wrap_tool_runner(
                    self._watch_run,
                    target_key_getter=_ledger_target_key,
                    group_getter=_ledger_group,
                    meta_getter=_ledger_meta,
                    task="tool",
                )
            self._rebuild_run = ledger.wrap_tool_runner(
                self._rebuild_run,
                target_key_getter=_ledger_target_key,
                group_getter=_ledger_group,
                meta_getter=_ledger_meta,
                task="rebuild",
            )
            self._read_shape = ledger.wrap_plain_runner(
                self._read_shape,
                group_getter=_ledger_group,
                meta_getter=_ledger_meta,
                task="shape",
            )
        self._sound_reader = sound_reader
        self._encoder_chooser = encoder_chooser
        self._requested_encoder = requested_encoder
        probe_runner = runner
        if probe_runner is None and process_supervisor is not None:
            probe_runner = self._run
        self._capability_probe = capability_probe or (
            lambda: self._probe_capability(probe_runner)
        )
        # The index-rebuild program proves itself by rebuilding the shipped test
        # pair, so the answer is a real short job and never a version number. It
        # writes only in the system temporary folder and removes its own output.
        self._index_check = index_check or (
            lambda: index_rebuild.check_test_pair(
                self._untrunc_path,
                runner=self._run,
                video_tool=self._tool_path,
            )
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
        # A token unique to this run. It rides in the day file's temporary name so
        # a tool left over from an earlier run - a stuck encoder, a merge that
        # never ended - cannot be holding this run's name open when the finished
        # file is moved up to the top.
        self._run_token = scratch_token or uuid.uuid4().hex[:8]
        self._max_wait_seconds = max_wait_seconds
        self._wait_poll_seconds = wait_poll_seconds
        self._growth_check_seconds = growth_check_seconds
        self._disk_rule = DiskRule(
            warn_bytes=disk_warn_bytes,
            stop_bytes=disk_stop_bytes,
            ignore=ignore_disk_constraints,
        )
        # The `empty-clips` switch, as a keyword so a test can swap the answer
        # without touching the environment: `drop` (live) leaves a Clip that holds
        # nothing out of the day file, and `keep` is the behaviour every release
        # before this one had. An unknown word means the live answer.
        self.empty_clips = (
            EMPTY_CLIPS_KEEP
            if str(empty_clips).strip().lower() == EMPTY_CLIPS_KEEP
            else EMPTY_CLIPS_DROP
        )
        # The `pictureless-day-file` switch, as a keyword for the same reason:
        # `black` (live) builds a black picture under a rescued Clip's real sound,
        # and `sound-only` delivers a day that holds no picture at all as a file
        # with sound and no picture. An unknown word means the live answer.
        self.pictureless_day_file = (
            PICTURELESS_SOUND_ONLY
            if str(pictureless_day_file).strip().lower() == PICTURELESS_SOUND_ONLY
            else PICTURELESS_BLACK
        )
        # The `thin-days` switch, in the same shape: `keep-going` (live) builds
        # the day from whatever was kept and says how much that is, and
        # `refuse-thin` is the half-the-span rule every earlier release had. An
        # unknown word means the live answer.
        self.thin_days = (
            THIN_DAYS_REFUSE
            if str(thin_days).strip().lower() == THIN_DAYS_REFUSE
            else THIN_DAYS_KEEP
        )
        # The `stray-day-file` switch, as a keyword for the same reason: `adopt`
        # (live) proves a file at the top the note does not name and records it;
        # `park-and-rebuild` moves it aside as scratch and builds the day again
        # from the Originals. An unknown word means the live answer.
        self.stray_day_file = (
            STRAY_DAY_FILE_PARK
            if str(stray_day_file).strip().lower() == STRAY_DAY_FILE_PARK
            else STRAY_DAY_FILE_ADOPT
        )
        # The `leftover-originals` switch, as a keyword for the same reason:
        # `finish` (live) proves the Clips a crash left after the record against
        # the day file at the top and recycles them when they add up;
        # `report-only` is what every earlier release did. An unknown word means
        # the live answer.
        self.leftover_originals = (
            LEFTOVER_ORIGINALS_REPORT
            if str(leftover_originals).strip().lower()
            == LEFTOVER_ORIGINALS_REPORT
            else LEFTOVER_ORIGINALS_FINISH
        )

        self._note: Optional[DayNote] = None
        # The note's record count when this run started, so a run that changed
        # nothing never writes a summary of its own refusal.
        self._note_start_count = 0
        # One pass per Person Folder per run, and one ladder per Clip: these two
        # sets are the guard rails that keep a folder from being entered twice
        # inside one run, so no ladder can restart itself.
        self._people_visited: set = set()
        self._ladder_steps: Dict[str, ClipSteps] = {}
        # The people whose day this run settled: finished, with no day file and
        # nothing left to do. The report reads it from here, never from a note
        # mark, so a day built by a later run is never still called settled.
        self._settled_people: set = set()
        # Exact Windows Clip-name grouping state. A group can span several
        # physical Person Folders, so folder closeout is deferred until every
        # group has had its turn and each affected folder is revisited once.
        self._layout_day: Optional[datetime.date] = None
        self._active_group_paths: Tuple[str, ...] = ()
        self._active_group_folders: Tuple[str, ...] = ()
        self._defer_folder_closeout = False
        self._folder_records: Dict[str, FolderRecord] = {}
        self._affected_folders: List[str] = []
        self._pending_closeouts: Dict[str, PromotedDay] = {}
        self._closed_out = False
        self._folder_outcomes: List[str] = []
        self._group_outcomes: List[str] = []
        self._group_outcome_counts: Dict[str, int] = {}
        self._pending_original_paths: set = set()
        self._protected_original_paths: set = set()
        self._stub_proofs: Dict[str, StubProof] = {}
        self._pictureless_proofs: Dict[str, StubProof] = {}
        # The numbers each file's own decode already reported in this run, keyed
        # by its absolute path, and the lengths its headers declared. A settled
        # file does not change, so a question already answered (the Original
        # beside its Fixed Copy, a Clip's recorded span) is never paid for twice.
        self._measured_units: Dict[str, object] = {}
        self._declared_spans: Dict[str, Optional[float]] = {}
        # Valid exact source-time facts for stable Original Clip files in this
        # run. The key is the file's absolute name plus size and modification
        # time, so a changed file is never answered from stale facts.
        self._source_timings: Dict[tuple, object] = {}
        # What this run knows about each day file it built: the Day Box it was
        # written in, whether a counted picture really changed shape to fill it,
        # and whether the picture was the one copied untouched. The Picture line
        # and its two warning sentences are read from here, so a day an earlier
        # run delivered gets its measured facts and no story.
        self._day_looks: Dict[str, "DayLook"] = {}
        # Files the front guard read twice at the same size in this run. They
        # have already proved they are settled, so the per-person step does not
        # make a finished day wait a second time.
        self._settled: set = set()
        # True once a run has found the drive tight. The summary then carries the
        # empty-the-recycle-bin reminder, whether the run finished or stopped.
        self._space_was_tight = False

    # ------------------------------------------------------------------
    # Platform extension helpers
    # ------------------------------------------------------------------

    def _hardware_target_for_box(self, box):
        """Return the proved target whose recipe covers *box*, or refuse."""
        if not self._hardware_only:
            return None
        target = self._hardware_target
        if target is None:
            raise clip_normalizer.HardwareBindingRefused(
                "hardware-only mode has no proved hardware target bound to this "
                "video writer"
            )
        from . import hardware_encoding

        if hardware_encoding.target_box_matches(target, box):
            return target
        if self._hardware_target_resolver is None:
            raise clip_normalizer.HardwareBindingRefused(
                f"the proved target was tested in a {target.recipe.box_width}x"
                f"{target.recipe.box_height} Day Box, not the day's "
                f"{box.width}x{box.height} box, so no hardware encode may run"
            )
        resolved = self._hardware_target_resolver(target, box)
        if resolved is None:
            raise clip_normalizer.HardwareBindingRefused(
                f"the proved target could not prove the day's "
                f"{box.width}x{box.height} Day Box, so no hardware encode may run"
            )
        match = hardware_encoding.same_binding_target((resolved,), target)
        if match is None or not hardware_encoding.target_box_matches(match, box):
            raise clip_normalizer.HardwareBindingRefused(
                "re-proving the Day Box returned a different adapter, encoder, "
                "binding or recipe, so it was refused"
            )
        self._hardware_target = resolved
        return resolved

    def _build_black_picture_command(
        self, source, output, seconds, moment, box, encoder, sound_seconds=None
    ):
        if self._media is not None:
            if sound_seconds is None:
                return self._media.black_picture_command(
                    source, output, seconds, moment, box
                )
            return self._media.black_picture_command(
                source, output, seconds, moment, box,
                sound_seconds=sound_seconds,
            )
        hardware_target = self._hardware_target_for_box(box)
        return clip_normalizer.build_black_picture_command(
            self._tool_path, source, output, seconds, moment, box,
            encoder=(
                hardware_target.encoder
                if hardware_target is not None and encoder is None
                else encoder
            ),
            sound_seconds=sound_seconds,
            hardware_target=hardware_target,
        )

    def _build_single_clip_command(
        self, source, output, moment, *, sound, shape, box, encoder=None
    ):
        if self._media is not None:
            return self._media.single_clip_command(
                source, output, moment, sound=sound, shape=shape, box=box
            )
        copied = (
            shape is not None
            and box is not None
            and getattr(shape, "matches", None) is not None
            and shape.matches(box)
        )
        if copied and self._hardware_only and self._resource_ledger is not None:
            hardware_target = self._hardware_target
            if hardware_target is not None:
                recipe = getattr(hardware_target, "recipe", None)
                if recipe is not None and (
                    int(getattr(recipe, "box_width", -1)) != int(box.width)
                    or int(getattr(recipe, "box_height", -1)) != int(box.height)
                ):
                    hardware_target = None
        else:
            hardware_target = self._hardware_target_for_box(box)
        return clip_normalizer.build_single_clip_command(
            source,
            output,
            moment,
            self._tool_path,
            sound=sound,
            shape=shape,
            encoder=encoder,
            box=box,
            continuous_picture_clock=self._continuous_picture_clock(),
            hardware_target=hardware_target,
        )

    def _build_copy_command(self, source, output, moment, box, *, encoder, sound):
        if self._media is not None:
            return self._media.copy_command(
                source, output, moment, box, sound=sound
            )
        hardware_target = self._hardware_target_for_box(box)
        if hardware_target is not None and encoder is None:
            encoder = hardware_target.encoder
        return clip_normalizer.build_copy_command(
            source,
            output,
            moment,
            box,
            encoder=encoder,
            tool_path=self._tool_path,
            sound=sound,
            continuous_picture_clock=self._continuous_picture_clock(),
            hardware_target=hardware_target,
        )

    def _build_group_join_command(self, list_path, output, moment, paths):
        if self._media is not None:
            return self._media.group_join_command(
                list_path,
                output,
                moment,
                allowed_root=self._day_folder,
                allowed_paths=paths,
            )
        # Only a multi-group day's joins need -copyts so their group files tile
        # without a seam offset. An ordinary single-step join keeps the existing
        # command byte for byte.
        grouped_join = os.path.basename(output).startswith(f"{TEMP_PREFIX}group-") or any(
            os.path.basename(path).startswith(f"{TEMP_PREFIX}group-")
            for path in paths
        )
        return clip_normalizer.build_group_join_command(
            list_path,
            output,
            moment,
            self._tool_path,
            copyts=not self._android_policy(),
        )

    def _build_piece_cut_command(self, path, pattern):
        if self._media is not None:
            return self._media.piece_cut_command(path, pattern)
        return clip_normalizer.build_piece_cut_command(self._tool_path, path, pattern)

    def _build_silent_piece_command(self, path, output, seconds):
        if self._media is not None:
            return self._media.silent_piece_command(path, output, seconds)
        return clip_normalizer.build_silent_piece_command(
            self._tool_path, path, output, seconds
        )

    def _build_sound_only_command(self, source, output, seconds, moment):
        if self._media is not None:
            return self._media.sound_only_command(
                source, output, seconds, moment
            )
        return clip_normalizer.build_sound_only_command(
            source, output, seconds, moment, tool_path=self._tool_path
        )

    def _guard_change_sentence(self, changes, action: str) -> str:
        names = ", ".join(
            f"{change.path} ({change.detail or change.kind})"
            for change in list(changes)[:5]
        )
        if not names:
            names = "the folder contents changed"
        return (
            f"The staged folder changed before {action}: {names}. Nothing was "
            "decided about the changed file and the affected work was left "
            "unfinished; copy a closed Day Folder in again and rerun."
        )

    def _guard_recheck(self, stage: str) -> Optional[str]:
        if self._input_guard is None:
            return None
        try:
            if stage == "commit":
                changes = self._input_guard.recheck_commit()
            else:
                changes = self._input_guard.recheck_processing()
        except Exception as error:
            return (
                "The staged folder could not be checked before continuing: "
                f"{error}. Nothing further was changed."
            )
        if changes:
            return self._guard_change_sentence(changes, stage)
        return None

    def _guard_commit_or_raise(self) -> None:
        problem = self._guard_recheck("commit")
        if problem is not None:
            raise StagedInputChanged(problem)

    def _sync_file(self, path: str) -> None:
        if self._file_ops is not None:
            self._file_ops.sync_file(path)

    def _sync_dir(self, path: str) -> None:
        if self._file_ops is not None:
            self._file_ops.sync_dir(path)

    def _identity_of(self, path: str):
        if self._file_ops is None:
            return None
        return self._file_ops.identity(path)

    def _same_identity(self, path: str, identity) -> bool:
        if identity is None or self._file_ops is None:
            return False
        try:
            return self._file_ops.identity(path) == identity
        except OSError:
            return False

    def _move_no_replace(self, source: str, destination: str) -> None:
        if self._file_ops is not None:
            self._file_ops.rename_noreplace(source, destination)
            return
        problem = move_into_place(source, destination, sleep=self._sleep)
        if problem is not None:
            raise OSError(str(problem))

    def _capture_disposition_identity(self, path: str) -> None:
        """Remember a Windows file's identity at the moment it is selected."""
        if self._file_ops is not None:
            return
        key = exact_path_key(path)
        if key in self._disposition_identities:
            return
        try:
            identity = file_content_identity(path)
        except Exception:
            identity = None
        self._disposition_identities[key] = identity

    def _disposition_problem(self, path: str) -> Optional[str]:
        """Return why *path* must not be recycled now, or ``None`` when safe."""
        if self._file_ops is not None:
            return None
        key = exact_path_key(path)
        if key not in self._disposition_identities:
            return SELECTED_ORIGINAL_HELD_DETAIL
        expected = self._disposition_identities[key]
        if expected is None:
            return SELECTED_ORIGINAL_HELD_DETAIL
        if not os.path.isfile(path) or os.path.islink(path):
            return "the selected file is no longer an ordinary file at its path, so it was left in place"
        try:
            current = file_content_identity(path)
        except Exception:
            current = None
        if current is None:
            return "its identity could not be checked before moving it, so it was left in place"
        if not identity_matches(expected, current):
            return CHANGED_ORIGINAL_HELD_DETAIL
        return None

    def _report_held_original(
        self, person_name: str, path: str, detail: str
    ) -> None:
        relative = self._relative(path).replace("\\", "/")
        if relative in self._held_original_reports:
            return
        self._held_original_reports.add(relative)
        logger.warning(
            f"{person_name}: '{relative}' was kept because {detail}."
        )
        if self._note is not None:
            self._note.append_once(
                NoteRecord(NOTE_SKIPPED, path=relative, detail=detail)
            )

    def _kept_paths(self) -> set:
        if self._note is None:
            return set(self._intentionally_kept)
        kept = {
            record.path.replace("\\", "/")
            for record in self._note.records(NOTE_SKIPPED)
            if record.path and record.detail in _KEPT_DETAILS
        }
        return kept | self._intentionally_kept

    def _recording_scope_bindings(
        self, paths: Sequence[str]
    ) -> List[object]:
        """Build binding-like objects for existing inputs inside this day."""
        day = os.path.abspath(self._day_folder)
        bindings: List[object] = []
        seen = set()
        for raw in paths or ():
            if not raw:
                continue
            path = os.path.abspath(str(raw))
            if path in seen:
                continue
            seen.add(path)
            try:
                relative = os.path.relpath(path, day).replace(os.sep, "/")
            except ValueError:
                continue
            if relative == ".." or relative.startswith("../"):
                continue
            bindings.append(type("InputBinding", (), {"relative_path": relative})())
        return bindings

    def _group_input_paths(
        self,
        person_name: str,
        paths: Sequence[str],
        extra_folders: Sequence[str] = (),
    ) -> List[str]:
        """Collect the exact existing inputs and group-folder files relied on."""
        found: List[str] = []
        seen = set()

        def add(path: str) -> None:
            if not path:
                return
            absolute = os.path.abspath(str(path))
            if absolute in seen:
                return
            seen.add(absolute)
            found.append(absolute)

        for path in paths or ():
            add(str(path))
        for path in getattr(self, "_active_group_paths", ()) or ():
            add(str(path))
        folders = list(extra_folders or ()) + list(
            getattr(self, "_active_group_folders", ()) or ()
        )
        canonical = day_folders.person_folder_path(self._day_folder, person_name)
        if os.path.isdir(canonical):
            folders.append(canonical)
        for folder in folders:
            if not folder or not os.path.isdir(folder):
                continue
            for root, _dirs, names in os.walk(folder):
                for name in names:
                    if name.startswith(TEMP_PREFIX):
                        continue
                    add(os.path.join(root, name))
        for getter in (
            getattr(self, "_named_day_file_for", None),
            getattr(self, "_unrecorded_day_file_for", None),
        ):
            if getter is None:
                continue
            try:
                path = getter(person_name)
            except Exception:
                path = None
            if path:
                add(path)
        return found

    @contextmanager
    def _group_recording_guard(
        self,
        person_name: str,
        paths: Sequence[str] = (),
        *,
        extra_folders: Sequence[str] = (),
        include_person_folder: bool = True,
        group_name: Optional[str] = None,
        input_paths: Optional[Sequence[str]] = None,
    ):
        """Hold one exact group's scoped finish guard, reusing an active one."""
        if self._android_policy() or self._stage_only:
            yield getattr(self, "_active_recording_exclusion", None)
            return
        active = getattr(self, "_active_recording_exclusion", None)
        if active is not None:
            problem = active.verify()
            if problem:
                raise _recording_exclusion().RecordingExclusionUnavailable(problem)
            yield active
            return
        pooled = list(paths or ())
        if input_paths is not None:
            pooled.extend(input_paths)
        pooled.extend(
            self._group_input_paths(person_name, (), tuple(extra_folders or ()))
        )
        bindings = self._recording_scope_bindings(pooled)
        scope = _recording_exclusion().acquire_finish_scope(
            self._day_folder,
            group_name or person_name,
            bindings,
            extra_folders=tuple(extra_folders or ()),
            include_person_folder=include_person_folder,
        )
        previous = getattr(self, "_active_recording_exclusion", None)
        self._active_recording_exclusion = scope
        try:
            late = self._discovery_late_problem(scope)
            if late:
                raise _recording_exclusion().RecordingExclusionBusy(late)
            yield scope
        finally:
            self._active_recording_exclusion = previous
            scope.release()

    @contextmanager
    def _day_namespace_recording_guard(self):
        """Protect the Day Folder's top-level screen/unnamed Clip namespace."""
        if self._android_policy() or self._stage_only:
            yield getattr(self, "_active_recording_exclusion", None)
            return
        active = getattr(self, "_active_recording_exclusion", None)
        if active is not None:
            problem = active.verify()
            if problem:
                raise _recording_exclusion().RecordingExclusionUnavailable(problem)
            yield active
            return
        scope = _recording_exclusion().acquire_day_scope(
            self._day_folder, screen_namespace=True
        )
        previous = getattr(self, "_active_recording_exclusion", None)
        self._active_recording_exclusion = scope
        try:
            yield scope
        finally:
            self._active_recording_exclusion = previous
            scope.release()

    def _recording_hold_result(
        self,
        person_name: str,
        action: str,
        error: Exception,
        note_path: str = "",
    ) -> PersonResult:
        """Return one authoritative per-group hold with a distinct reason."""
        if isinstance(error, _recording_exclusion().RecordingRootNotEnrolled):
            reason = (
                f"{action} was deferred because recording safety could not be "
                f"verified ({error})"
            )
        elif isinstance(error, _recording_exclusion().RecordingInputBusy):
            reason = (
                f"{action} was deferred because an input Clip is still open for "
                "writing or cannot be protected against a writer"
            )
        elif isinstance(error, _recording_exclusion().RecordingExclusionBusy):
            reason = (
                f"{action} was deferred because a recorder is starting or still "
                "writing a protected folder"
            )
        else:
            reason = (
                f"{action} was deferred because recording safety could not be "
                f"verified ({error})"
            )
        logger.warning(f"{person_name}: {reason}")
        if (
            self._note is not None
            and not isinstance(
                error, _recording_exclusion().RecordingRootNotEnrolled
            )
        ):
            self._note.append_once(
                NoteRecord(
                    NOTE_SKIPPED,
                    path=note_path or person_name,
                    detail=reason,
                )
            )
        return PersonResult.failed(person_name, reason, machine_fault=True)

    @contextmanager
    def _recording_mutation_precondition(self, detail: str):
        """Fail closed unless the Windows mutation has a valid scoped guard."""
        if self._android_policy() or self._stage_only:
            yield
            return
        active = getattr(self, "_active_recording_exclusion", None)
        if detail in ("writing the day note", "appending to the day note"):
            if active is not None:
                problem = active.verify()
                if problem:
                    raise MutationGuardDenied(problem)
                yield
                return
            try:
                with _recording_exclusion().acquire_day_scope(self._day_folder):
                    yield
            except _recording_exclusion().RecordingExclusionUnavailable as error:
                raise MutationGuardDenied(
                    "recording safety could not be verified: " + str(error)
                ) from error
            return
        if detail in (
            "reconciling cleanup recovery records",
            "closing out affected folders",
        ):
            try:
                with _recording_exclusion().acquire_day_scope(self._day_folder):
                    yield
            except _recording_exclusion().RecordingExclusionUnavailable as error:
                raise MutationGuardDenied(
                    "recording safety could not be verified: " + str(error)
                ) from error
            return
        if active is None:
            raise MutationGuardDenied(
                "recording safety could not be verified because no scoped "
                f"finish guard is held for {detail}"
            )
        problem = active.verify()
        if problem:
            raise MutationGuardDenied(problem)
        yield

    def _scope_topology_context(self):
        active = getattr(self, "_active_recording_exclusion", None)
        topology = getattr(active, "topology", None)
        if topology is not None:
            return topology()
        return nullcontext()

    def _scope_safety_problem(self, action: str) -> str:
        active = getattr(self, "_active_recording_exclusion", None)
        if active is None:
            if self._android_policy() or self._stage_only:
                return ""
            return (
                f"{action} was deferred because recording safety could not be "
                "verified: no scoped finish guard is held"
            )
        problem = active.verify()
        if problem:
            return (
                f"{action} was deferred because recording safety could not be "
                f"verified: {problem}"
            )
        late = getattr(active, "late_source_problem", lambda: "")()
        if late:
            return f"{action} was deferred because {late}"
        return ""

    @contextmanager
    def _guard_mutation(self, detail: str):
        """Mark a publication/disposal/note-write step as an unsafe mutation.

        Nested guards share one outer lock, so a worker that is merely reading
        or building scratch files is outside this guard and remains eligible
        for a forced stop at a recoverable boundary. A handoff stop that has
        already been observed refuses a *new* publication or recovery write;
        an already-entered guarded step is allowed to reach its durable end.
        """
        callback = self._mutation_callback
        if callback is None:
            with self._recording_mutation_precondition(detail):
                yield
            return
        if self._mutation_depth > 0:
            self._mutation_depth += 1
            try:
                with self._recording_mutation_precondition(detail):
                    yield
            finally:
                self._mutation_depth -= 1
            return
        if (
            self._process_supervisor is not None
            and self._handoff_stop_requested()
            and detail.startswith(_STOP_BLOCKED_MUTATION_PREFIXES)
        ):
            raise HandoffStopRequested()
        self._mutation_depth = 1
        try:
            with callback(detail) as permitted:
                if permitted is False:
                    raise MutationGuardDenied(detail)
                with self._recording_mutation_precondition(detail):
                    yield
        finally:
            self._mutation_depth = 0

    # ------------------------------------------------------------------
    # Is this machine ready?
    # ------------------------------------------------------------------

    def check_readiness(self) -> Readiness:
        """Answer whether the cleanup can run here, changing nothing.

        Four questions, each answered in its own line: can the recording tool
        really do the pipeline's work (a capability probe, never a version
        number), can the index-rebuild program rebuild the shipped test pair (a
        real short job, never a version number), does the recycle helper load, and
        can this account write in the Day Folder. The index-rebuild question comes
        before the write probe and before anything else touches the folder, because
        a broken rung must keep everything rather than write off repairable Clips.
        The write check creates one tiny file and removes it again; no Clip, no
        note, and no setting is touched.

        Without a Day Folder the write question cannot be asked, and the answer
        says so rather than pretending.
        """
        lines: List[str] = []
        ready = True
        problem = ""

        if self._hardware_check is not None:
            try:
                hardware = self._hardware_check()
            except Exception as error:
                logger.warning(
                    f"Hardware readiness could not be checked: {error}"
                )
                hardware = None
                lines.append(
                    "Recording tool: hardware readiness could not be checked "
                    f"({error}). Nothing was changed."
                )
                ready = False
                problem = (
                    "the recording tool is not ready (see the line above); nothing "
                    "was changed"
                )
            if hardware is not None:
                lines.extend(hardware.report_lines())
                if hardware.recording_ready:
                    lines.append(f"Recording tool: ready. {hardware.recording_reason}")
                elif hardware.tool_problem:
                    lines.append(
                        f"Recording tool: {hardware.recording_reason} Set "
                        f"STREAMS_FFMPEG_PATH (default "
                        f"'{clip_normalizer.DEFAULT_VIDEO_TOOL}') to the tool's "
                        f"location, then check again."
                    )
                else:
                    lines.append(f"Recording tool: {hardware.recording_reason}")
                if not hardware.ready:
                    ready = False
                    problem = hardware.problem or (
                        "the recording tool is not ready (see the line above); "
                        "nothing was changed"
                    )
                elif self._hardware_only and not self._stage_only:
                    from . import hardware_encoding

                    targets = tuple(hardware.targets)
                    if self._hardware_pin is not None:
                        targets = tuple(
                            target
                            for target in targets
                            if target.encoder.name == self._hardware_pin
                        )
                    self._hardware_targets = targets
                    selected = hardware_encoding.select_target(
                        hardware, pin=self._hardware_pin
                    )
                    if selected is None:
                        ready = False
                        problem = (
                            "no proved hardware target matches this run, so "
                            "nothing was changed"
                        )
                        lines.append(f"Hardware failure: {problem}")
                    else:
                        self._hardware_target = selected
        else:
            capability = self._capability_probe()
            if capability.ready:
                lines.append(f"Recording tool: ready. {capability.reason}")
            else:
                ready = False
                if self._requested_encoder is not None:
                    lines.append(f"Recording tool: {capability.reason}")
                else:
                    lines.append(
                        f"Recording tool: {capability.reason} Set STREAMS_FFMPEG_PATH "
                        f"(default '{clip_normalizer.DEFAULT_VIDEO_TOOL}') to the tool's "
                        f"location, then check again."
                    )
                problem = (
                    "the recording tool is not ready (see the line above); nothing "
                    "was changed"
                )

        if self._repair is not None:
            repair_readiness = self._repair.check_readiness()
            lines.extend(repair_readiness.lines)
            if not repair_readiness.ready:
                ready = False
                problem = problem or (
                    repair_readiness.problem
                    or "the index repair capability is not ready (see the line "
                    "above); nothing was changed"
                )
        else:
            index_capability = self._index_check()
            lines.append(index_capability.line())
            if not index_capability.ready:
                ready = False
                problem = problem or (
                    "the index rebuild tool is not ready (see the line above); "
                    "nothing was changed"
                )

        if self._disposition is None:
            recycle_problem = self._recycle_probe()
            if recycle_problem is None:
                lines.append("Recycle helper: ready. Originals go to the recycle bin.")
            else:
                ready = False
                lines.append(f"Recycle helper: {recycle_problem}")
                problem = problem or (
                    "the recycle helper is missing (see the line above); nothing "
                    "was changed"
                )
        else:
            descriptor = getattr(self._disposition, "readiness_line", None)
            if callable(descriptor):
                lines.append(descriptor())
            elif isinstance(descriptor, str) and descriptor:
                lines.append(descriptor)

        if self._day_folder is None:
            lines.append(
                "Write access: not checked, because no Day Folder was given. "
                "Pass the Day Folder as well to check writing."
            )
        elif self._file_ops is not None:
            lines.append(
                "Write access: ready. The folder admission already created, "
                "synced, moved and removed its own test files without touching "
                "any recording or note."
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

    # ------------------------------------------------------------------
    # The watched tool run
    # ------------------------------------------------------------------

    def _probe_capability(self, runner):
        """Prove the recording tool, using the pinned encoder when one is set."""
        if self._encoder_chooser is None and self._requested_encoder is None:
            return clip_normalizer.probe_recording_tool(
                self._tool_path, runner=runner
            )
        try:
            encoder = self._choose_encoder()
        except clip_normalizer.NoEncoderAvailable as error:
            return clip_normalizer.ToolCapability(
                ready=False,
                identity="",
                encoder=None,
                reason=str(error),
            )
        return clip_normalizer.probe_recording_tool(
            self._tool_path, runner=runner, encoder=encoder
        )

    def _choose_encoder(self) -> "clip_normalizer.Encoder":
        """Return the one encoder rung this run uses.

        The default keeps the Windows ladder (H.265 first).  An Android run
        supplies a chooser that pins software H.264 with no fallback rung.  A
        requested encoder is tried alone and never falls back to another rung.
        Hardware-only never invokes the ordinary chooser: it returns the
        encoder of the one proved target bound to this run.
        """
        if self._hardware_only:
            whether = self._hardware_target
            if whether is None:
                raise clip_normalizer.HardwareBindingRefused(
                    "hardware-only mode has no proved hardware target bound to "
                    "this run, so no encoder was chosen"
                )
            return whether.encoder
        if self._encoder_chooser is not None:
            return self._encoder_chooser()
        return clip_normalizer.choose_encoder(
            self._tool_path,
            self._run,
            requested_name=self._requested_encoder,
        )

    def _tool_stop_requested(self) -> bool:
        """True when a handoff stop or the coordinator's cancel reached us."""
        cancel = self._cancel_requested
        if cancel is not None:
            try:
                if cancel():
                    return True
            except Exception:
                pass
        return self._process_supervisor is not None and self._handoff_stop_requested()

    def _stop_guarded_tool(self, runner: Callable) -> Callable:
        """Refuse a new tool launch once a handoff stop reached this run."""

        def guarded(*args, **kwargs):
            if self._mutation_depth == 0 and self._tool_stop_requested():
                raise HandoffStopRequested()
            return runner(*args, **kwargs)

        return guarded

    def _stop_guarded_shape(self, reader: Callable) -> Callable:
        def guarded(tool: str, path: str):
            if self._mutation_depth == 0 and self._tool_stop_requested():
                raise HandoffStopRequested()
            return reader(tool, path)

        return guarded

    @staticmethod
    def _is_hardware_video_write(command: Sequence[str]) -> bool:
        parts = [str(part) for part in command]
        if "-c:v" not in parts:
            return False
        position = parts.index("-c:v")
        if position + 1 >= len(parts):
            return False
        encoder = parts[position + 1]
        if encoder == "copy":
            return False
        if parts and parts[-1] == "-":
            return False
        return True

    def _observe_hardware_writes(self, runner: Callable) -> Callable:
        def observed(command, *args, **kwargs):
            target = self._hardware_target
            if (
                not self._hardware_only
                or target is None
                or not self._is_hardware_video_write(command)
            ):
                return runner(command, *args, **kwargs)
            person = self._attempt_person or "group"
            identity, description, backend, encoder, selector = (
                _hardware_target_parts(target)
            )
            started = self._clock()
            output_name = os.path.basename(str(command[-1])) if command else ""
            logger.info(
                f"{person}: hardware encode started on {_target_words(target)} "
                f"for {output_name} at {started:.3f}."
            )
            try:
                outcome = runner(command, *args, **kwargs)
            except BaseException as error:
                ended = self._clock()
                self._hardware_encode_intervals.append(
                    HardwareEncodeInterval(
                        person=person,
                        adapter_identity=identity,
                        adapter_description=description,
                        backend=backend,
                        encoder_name=encoder,
                        selector=selector,
                        started=started,
                        ended=ended,
                        return_code=-1,
                    )
                )
                self._hardware_failures.append(
                    HardwareCommandFailure(
                        encoder_name=encoder,
                        adapter_identity=identity,
                        adapter_description=description,
                        backend=backend,
                        selector=selector,
                        return_code=-1,
                        output=f"the hardware encode could not run: {error}",
                    )
                )
                logger.info(
                    f"{person}: hardware encode stopped on {_target_words(target)} "
                    f"for {output_name} at {ended:.3f} ({error})."
                )
                raise
            ended = self._clock()
            try:
                code = outcome_return_code(outcome)
                diagnostic = outcome_diagnostic(outcome)
                ok = tool_outcome.outcome_succeeded(outcome)
            except Exception:
                code = 0
                diagnostic = ""
                ok = True
            self._hardware_encode_intervals.append(
                HardwareEncodeInterval(
                    person=person,
                    adapter_identity=identity,
                    adapter_description=description,
                    backend=backend,
                    encoder_name=encoder,
                    selector=selector,
                    started=started,
                    ended=ended,
                    return_code=code,
                )
            )
            logger.info(
                f"{person}: hardware encode ended on {_target_words(target)} "
                f"for {output_name} at {ended:.3f} (status {code}, "
                f"{ended - started:.2f}s)."
            )
            if not ok:
                self._hardware_failures.append(
                    HardwareCommandFailure(
                        encoder_name=encoder,
                        adapter_identity=identity,
                        adapter_description=description,
                        backend=backend,
                        selector=selector,
                        return_code=code,
                        output=diagnostic,
                        timed_out=False,
                    )
                )
            return outcome

        return observed

    def _run_watched(
        self,
        command: Sequence[str],
        *,
        expect_progress: Optional[bool] = None,
    ):
        """Run one long tool job with its progress lines watched.

        The first-progress deadline is opt-in: a job whose command builder
        already asked for ``-progress`` promises progress, and a long write
        passes ``expect_progress=True`` explicitly. Probes and short reads never
        opt in just because a shared runner watches them.
        """
        if expect_progress is None:
            expect_progress = "-progress" in command
        if self._mutation_depth == 0 and self._tool_stop_requested():
            raise HandoffStopRequested()
        # On Windows ffmpeg's progress report can sit in a buffered pipe for a
        # long time before its first line arrives, especially on a large write
        # whose filter graph is still warming up. Judge silence from the first
        # real heartbeat onward: after that the usual window applies, but a
        # slow honest start is never mistaken for a hung tool.
        try:
            options = {}
            if self._process_supervisor is not None:
                options["spawn"] = self._process_supervisor.spawn
            return tool_watchdog.run_watched_command(
                command,
                window_seconds=self._watchdog_seconds,
                clock=self._clock,
                tick=self._gate_beat,
                reducer=reducer_for_command(command),
                expect_progress=False,
                **options,
            )
        except OSError as error:
            raise MachineToolFault(
                "the recording tool could not be started or run: "
                f"{_one_line(str(error))}"
            ) from error

    def _watch_job(
        self, command: Sequence[str], *, expect_progress: bool
    ):
        """Run one watched job, keeping custom watch runners one-argument."""
        if self._default_watch:
            return self._watch_run(command, expect_progress=expect_progress)
        return self._watch_run(command)

    @staticmethod
    def _read_kind(command: Sequence[str]) -> Tuple[str, str]:
        """Return the read operation's kind and a plain description of it."""
        arguments = [str(part) for part in command]
        path = ""
        if "-i" in arguments:
            index = arguments.index("-i")
            if index + 1 < len(arguments):
                path = arguments[index + 1]
        elif arguments:
            path = arguments[-1]
        base = os.path.basename(path) if path and path != "-" else "the file"
        joined = " ".join(arguments)
        if "-err_detect" in arguments:
            kind = "tolerant"
        elif "-show_entries" in arguments:
            kind = "timing"
        elif "blackdetect" in joined:
            kind = "content"
        elif "volumedetect" in joined:
            kind = "peak"
        elif "-vf" in arguments:
            kind = "converted"
        elif "-vn" in arguments:
            kind = "sound"
        elif "-progress" in arguments and "-map" in arguments:
            kind = "picture"
        elif "-i" in arguments and "-progress" not in arguments and arguments[-1] != "-":
            kind = "header"
        else:
            return "other", f"the read of '{base}'"
        words = {
            "tolerant": "tolerant read",
            "timing": "timing read",
            "converted": "converted picture count",
            "sound": "sound decode",
            "content": "picture content read",
            "peak": "loudness read",
            "picture": "picture decode",
            "header": "header read",
        }
        return kind, f"the {words[kind]} of '{base}'"

    @staticmethod
    def _is_read_command(command: Sequence[str]) -> bool:
        arguments = [str(part) for part in command]
        if not arguments:
            return False
        return "-" in arguments[1:] or "-show_entries" in arguments

    def _classify_read_outcome(self, command: Sequence[str], outcome):
        """Refuse an incomplete or unclassified read before absent counts count.

        A complete result (status 0, the damage status, or a recognized media
        refusal) passes through unchanged. A broken feed or an unrecognized exit
        is a machine fault, never zero pictures, corrupt sound or no stream.
        Android keeps its existing adapter contracts.
        """
        if self._android_policy():
            return outcome
        kind, what = self._read_kind(command)
        if kind == "other":
            return outcome
        if kind in ("timing", "converted", "peak"):
            # These reads already have an explicit unavailable-proof contract:
            # timing reports its own problem, a failed conversion falls back to
            # the native count, and a missing loudness answer is never silence.
            # Only an interrupted capture below is a machine fault.
            pass
        if not outcome_feed_complete(outcome):
            detail = outcome_read_error(outcome)
            suffix = f": {_one_line(detail)}" if detail else ""
            raise EvidenceUnavailable(
                f"{what} was not complete (its output ended early{suffix})"
            )
        if kind in ("timing", "converted", "peak"):
            return outcome
        from . import cleanup_checks

        status = outcome_return_code(outcome)
        if kind == "sound":
            accepted = (
                0,
                cleanup_checks.DAMAGE_STATUS,
                INVALID_ARGUMENT_STATUS,
                *CORRUPT_INPUT_STATUSES,
                -22,
            )
        elif kind == "header":
            accepted = (0,)
        else:
            accepted = (0, cleanup_checks.DAMAGE_STATUS)
        if status in accepted:
            if kind == "picture" and status == 0:
                facts = decoded_facts_from_outcome(outcome)
                if facts is None:
                    raise EvidenceUnavailable(
                        f"{what} printed no picture count, so nothing was decided"
                    )
            return outcome
        if outcome_is_recognized_media_refusal(outcome):
            return outcome
        # A complete report that still carries usable decision-bearing evidence
        # is an unavailable-or-failing measurement, decided by the existing
        # parsers and checks. Only an exit with no usable answer at all is an
        # unclassified tool fault.
        if self._outcome_carries_read_evidence(kind, outcome):
            return outcome
        detail = _one_line(outcome_diagnostic(outcome))
        suffix = f' (the tool said "{detail}")' if detail else ""
        raise MachineToolFault(
            f"{what} ended with an unrecognized status {status}{suffix}; "
            "nothing was decided about the Clip"
        )

    @staticmethod
    def _outcome_carries_read_evidence(kind: str, outcome) -> bool:
        """True when a nonzero read still printed a usable measurement."""
        try:
            if kind in ("picture", "tolerant", "converted"):
                facts = decoded_facts_from_outcome(outcome)
                return facts is not None
            if kind == "sound":
                reading = sound_reading_from_outcome(outcome)
                return reading.seconds > 0.0 or reading.decodes
            if kind == "content":
                return picture_content_from_outcome(outcome, 0.0) is not None
            if kind == "peak":
                return sound_peak_from_outcome(outcome) is not None
        except ClipUnreadable:
            raise
        except Exception:
            return False
        return False

    def _watch(
        self,
        command: Sequence[str],
        *,
        discard: Sequence[str] = (),
        expect_progress: Optional[bool] = None,
    ):
        """Run one long tool job under the watch, discarding a stopped run's file.

        A job stopped for silence wrote nothing that may stay: whatever
        half-written file it left under its temporary name is removed here,
        before the machine fault travels up to the person's step. Every file the
        person had before the run is untouched. A read command is classified
        before its missing counts or results can be read as damage or loss.

        ``expect_progress`` is the explicit first-progress opt-in. When omitted,
        only a decode command whose own builder already asked for ``-progress``
        is opted in; probes and short reads stay out.
        """
        if expect_progress is None:
            expect_progress = "-progress" in command
        self._gate_beat()
        try:
            return self._watch_job(command, expect_progress=bool(expect_progress))
        except OSError as error:
            for path in discard:
                self._remove_quietly(path)
            raise MachineToolFault(
                "the recording tool could not be started or run: "
                f"{_one_line(str(error))}"
            ) from error
        except (tool_watchdog.ToolWentSilent, MachineToolFault):
            for path in discard:
                self._remove_quietly(path)
            raise
        finally:
            self._gate_beat()

    def _checked_watch(
        self, command: Sequence[str], *, discard: Sequence[str] = ()
    ):
        """Run a ladder read under the watch and classify its answer first."""
        outcome = self._watch(command, discard=discard)
        if self._is_read_command(command):
            self._classify_read_outcome(command, outcome)
        return outcome

    # ------------------------------------------------------------------
    # The Processing Gate's seam (injected; the engine stays clock-free)
    # ------------------------------------------------------------------

    def _handoff_stop_requested(self) -> bool:
        """Return True when a planned reboot handoff asked this run to stop."""
        callback = self._stop_requested
        if callback is None:
            return False
        try:
            return bool(callback())
        except Exception:
            return False

    def _stopped_for_handoff(
        self, layout: DayLayout, left: Sequence["PersonResult"]
    ) -> DayResult:
        return self._stopped(
            layout,
            reason=(
                "the cleanup stopped safely at a resumable checkpoint for a "
                "planned Windows reboot"
            ),
            messages=(),
            unfinished=self._unfinished_lines(left),
            always_report=bool(left),
        )

    def _gate_beat(self) -> None:
        """Let the gate re-read its facts while a Current Day File is in hand."""
        gate = self._gate
        if gate is None:
            return
        try:
            gate.note_activity()
        except Exception as error:
            logger.debug(f"The Processing Gate could not be asked: {error}")

    def _gate_before_person(self, person_name: str) -> bool:
        gate = self._gate
        if gate is None:
            return True
        try:
            return bool(gate.before_person(person_name))
        except KeyboardInterrupt:
            return False
        except Exception as error:
            logger.warning(f"The Processing Gate could not answer: {error}")
            return False

    def _gate_person_started(self, person_name: str) -> None:
        gate = self._gate
        if gate is None:
            return
        try:
            gate.person_started(person_name)
        except Exception as error:
            logger.debug(f"The Processing Gate could not start a person: {error}")

    def _gate_person_ended(self, person_name: str) -> None:
        gate = self._gate
        if gate is None:
            return
        try:
            gate.person_ended(person_name)
        except Exception as error:
            logger.debug(f"The Processing Gate could not end a person: {error}")

    def _stopped_at_gate(self, layout: DayLayout, left: Sequence["PersonResult"]) -> DayResult:
        return self._stopped(
            layout,
            reason="the run was stopped while waiting at the Processing Gate",
            messages=(),
            unfinished=self._unfinished_lines(left),
        )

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
        if not self._android_policy():
            try:
                _recording_exclusion().validate_recording_root_for_day_folder(folder)
            except _recording_exclusion().RecordingExclusionUnavailable as error:
                return (
                    f"'{folder}' cannot be changed safely because recording "
                    f"safety could not be verified: {error}"
                )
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

        A denied protected write or a handoff stop before new work ends the run
        safely without writing a verdict note; no completion record is invented.
        """
        self._active_layout = None
        try:
            return self._run_day()
        except (MutationGuardDenied, HandoffStopRequested) as stopped:
            reason = (
                stopped.reason
                if isinstance(stopped, HandoffStopRequested)
                else str(stopped)
            )
            logger.warning(
                f"The Daily Cleanup stopped safely before writing: {reason}"
            )
            summary = None
            layout = self._active_layout
            if layout is not None and self._note is not None:
                try:
                    summary = self._summarise(
                        layout,
                        complete=False,
                        problem=reason,
                        machine_fault=True,
                    )
                except Exception:
                    summary = None
            return DayResult(
                exit_code=EXIT_STOPPED,
                summary=summary,
                messages=(),
                reason=reason,
            )

    def _run_day(self) -> DayResult:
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

        if self._initial_safe_hook is not None:
            try:
                self._initial_safe_hook()
            except Exception:
                pass
        # A run starts with no opinion about the drive; only this run's own
        # findings put the reminder in its report.
        self._space_was_tight = False
        self._discovery_file_snapshot = None
        self._run_messages = []
        self._guard_waited = False
        self._recovery_failed = {}
        self._recovery_handled = set()
        self._promotion_holds = set()
        self._promotion_hold_reasons = {}
        self._receipt_claim_problems = {}
        self._pictureless_proofs = {}
        self._disposition_identities = {}
        self._held_original_reports = set()
        self._layout_day = None
        self._active_group_paths = ()
        self._active_group_folders = ()
        self._defer_folder_closeout = self._file_ops is None
        self._folder_records = {}
        self._affected_folders = []
        self._pending_closeouts = {}
        self._closed_out = False
        self._folder_outcomes = []
        self._group_outcomes = []
        self._group_outcome_counts = {}
        self._pending_original_paths = set()
        self._protected_original_paths = set()
        # A run walks each Person Folder once and takes each Clip through the
        # ladder once; both guards start empty on every run.
        self._people_visited = set()
        self._ladder_steps = {}
        # The people whose day this run settled — finished with no day file. The
        # report reads this run's own survey, never a mark in the note, so a day
        # built later is never still called settled.
        self._settled_people: set = set()

        bad_input = self._bad_input_reason()
        if bad_input is not None:
            return DayResult(
                exit_code=EXIT_BAD_INPUT,
                summary=None,
                messages=(bad_input,),
                reason="the argument does not describe a Day Folder",
            )

        # The Processing Gate asks before the preflight and the day note: a
        # day held before its first step stays exactly as recording left it.
        if self._gate is not None:
            try:
                may_begin = bool(self._gate.begin())
            except KeyboardInterrupt:
                may_begin = False
            except Exception as error:
                logger.warning(f"The Processing Gate could not answer: {error}")
                may_begin = False
            if not may_begin:
                return DayResult(
                    exit_code=EXIT_STOPPED,
                    summary=None,
                    reason="the run was stopped while waiting at the Processing Gate",
                )

        if self._process_supervisor is not None and self._handoff_stop_requested():
            return DayResult(
                exit_code=EXIT_STOPPED,
                summary=None,
                reason=(
                    "the run was stopped before any work or tool dispatch for "
                    "the planned Windows reboot handoff"
                ),
            )

        if not self._android_policy():
            try:
                _recording_exclusion().validate_recording_root_for_day_folder(
                    self._day_folder
                )
            except _recording_exclusion().RecordingExclusionUnavailable as error:
                reason = (
                    "this Day Folder is inspection-only for cleanup because "
                    "recording safety could not be verified: " + str(error)
                )
                return DayResult(
                    exit_code=EXIT_STOPPED,
                    summary=None,
                    messages=(reason,),
                    reason=reason,
                )

        if self._ultra_processor is not None:
            low_disk = self._disk_below_floor_problem(
                "before the ultra-parallel run started"
            )
            if low_disk is not None:
                return DayResult(
                    exit_code=EXIT_STOPPED,
                    summary=None,
                    messages=(low_disk,),
                    reason=(
                        "the disk is below the recording floor, so the "
                        "ultra-parallel run did not start"
                    ),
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
        if self._file_ops is not None:
            note.configure_durability(
                self._file_ops.sync_file,
                self._file_ops.sync_dir,
                scratch_register=self._register_owned_scratch,
                scratch_forget=self._forget_owned_scratch,
            )
            try:
                self._validate_android_note_paths(note)
            except Exception as error:
                return DayResult(
                    exit_code=EXIT_STOPPED,
                    summary=None,
                    messages=(
                        "The day note holds a path that is not safe inside the "
                        f"Day Folder, so nothing was changed: {error}",
                    ),
                    reason="the day note holds an unsafe relative path",
                )
        self._note = note
        note.set_mutation_guard(self._guard_mutation)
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
        self._active_layout = layout

        recovery = self._reconcile_recovery(layout)
        if recovery.fatal:
            return self._stopped(
                layout,
                reason=recovery.fatal,
                messages=recovery.messages + (recovery.fatal,),
                machine_fault=True,
                always_report=recovery.changed,
            )
        if recovery.messages:
            self._run_messages.extend(recovery.messages)
        if recovery.changed:
            layout = self._discover()
        for person, reason in recovery.failed:
            self._recovery_failed[person] = (person, reason)
        for person in recovery.handled_persons:
            self._recovery_handled.add(person)
        if note.complete and self._recovery_failed:
            note.reopen()
            self._note_start_count = note.record_count
        self._discovery_file_snapshot = self._snapshot_day_files()

        # Android sweeps only the scratch this folder's private ledger proves is
        # owned by an older run, and only after recovery has had its chance to
        # reconcile receipt-backed staged files. The folder lease is already held.
        if self._file_ops is not None and self._scratch_sweeper is not None:
            sweep_failure = self._sweep_owned_scratch()
            if sweep_failure is not None:
                return sweep_failure

        if self._strict_prior_results:
            prior_note_problem = self._strict_prior_note_problem(layout)
            if prior_note_problem is not None:
                return DayResult(
                    exit_code=EXIT_STOPPED,
                    summary=None,
                    messages=(prior_note_problem,),
                    reason="an earlier result in the day note is ambiguous",
                )

        # A finished day with nothing new in it is answered before any size read,
        # so asking a finished folder for its summary costs no waiting. A second
        # batch of Clips for a person whose day file is already at the top counts
        # as new work here, so the run says what happened and closes the day
        # again with its complete line last.
        pending_work = self._has_pending_work(layout)
        if note.complete and not pending_work and not self._recovery_failed:
            swept_leftovers = False
            if self._defer_folder_closeout:
                self._prepopulate_existing_outcomes(layout)
                swept_leftovers = self._sweep_leftovers()
                self._schedule_finished_day_closeouts(layout)
                self._close_out_affected_folders()
            summary = self._summarise(layout, complete=True)
            folders_recycled = any(
                item.endswith("folder recycled") for item in self._folder_outcomes
            )
            closed_out = swept_leftovers or folders_recycled
            if closed_out:
                note.reopen()
                self._note_start_count = note.record_count
                self._write_summary_block(summary)
                note.append(
                    NoteRecord(
                        NOTE_COMPLETE,
                        detail=self._wall_clock().isoformat(timespec="seconds"),
                    )
                )
                already_message = (
                    "This day was already complete; leftover empty folders and "
                    "stale temporary files were closed out."
                )
                if recovery.changed:
                    already_message += " Recovery records were reconciled."
            elif recovery.changed:
                self._write_summary_block(summary)
                already_message = (
                    "This day was already complete; recovery records were "
                    "reconciled."
                )
            else:
                already_message = "This day was already complete; nothing was changed."
            return DayResult(
                exit_code=EXIT_COMPLETE,
                summary=summary,
                messages=tuple(self._run_messages) + (already_message,),
            )

        if self._input_guard is not None:
            if not self._guard_waited:
                try:
                    stability = self._input_guard.wait_for_stability()
                except Exception as error:
                    return DayResult(
                        exit_code=EXIT_STOPPED,
                        summary=None,
                        messages=(
                            "The staged folder could not be checked for changes: "
                            f"{error}. Nothing was changed.",
                        ),
                        reason="the staged folder could not be checked for changes",
                    )
                if not stability.stable:
                    sentence = self._guard_change_sentence(
                        stability.changes, "starting the work"
                    )
                    return DayResult(
                        exit_code=EXIT_STOPPED,
                        summary=None,
                        messages=(sentence,),
                        reason="the staged folder changed while it was being checked",
                    )
                self._guard_waited = True
            growth = GrowthScan()
        else:
            growth = self._scan_growth(layout)
        if growth.blocking:
            listing = ", ".join(self._relative(path) for path in growth.blocking)
            return self._stopped(
                layout,
                reason="a file in the day is still growing",
                messages=(
                    f"These files are still growing, so the day is still being "
                    f"recorded and nothing was touched: {listing}.",
                ),
                machine_fault=True,
            )

        # The ladder's own leftovers are swept before the room is weighed, not
        # after. A crash mid-ladder can leave copies as large as Clips, and those
        # copies are not room that exists: left alone, the run would refuse before
        # ever reaching the sweep and every later run would refuse the same way.
        # Sweeping first is safe — these files are this program's own scratch,
        # never a record — and the one-hour age rule still protects a second run
        # that is working right now.
        if self._file_ops is None:
            self._sweep_leftovers()

        # The whole day is weighed before anything is written, so a day that
        # does not fit is refused outright rather than cleaned person by person.
        # It sits after the still-growing guard, because a running recorder's real
        # sizes are not final yet: the sizes here are the finished day's sizes.
        day_room_problem = self._day_room_problem(layout)
        if day_room_problem is not None:
            return self._stopped(
                layout,
                reason="not enough room for the whole day",
                messages=(day_room_problem,),
                problem="the day was refused because there is not enough disk room",
                machine_fault=True,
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
        self._log_day_start(layout)

        # Every person whose step failed in this run. The run keeps going, so
        # this fills as the loop moves on; the day ends unfinished when it is not
        # empty. A failed person is never a done mark, so a later run retries them.
        left: List[PersonResult] = [
            PersonResult.failed(person, reason, machine_fault=True)
            for person, reason in recovery.failed
        ]
        failed_key = {item.person for item in left}

        if self._defer_folder_closeout:
            return self._run_exact_group_day(layout, left)

        for person in layout.people:
            if self._handoff_stop_requested():
                return self._stopped_for_handoff(layout, left)
            if person in failed_key:
                continue
            if person in self._recovery_handled:
                continue
            clip_paths = [clip.path for clip in layout.clips.get(person, ())]
            pending_paths = [
                path for path in clip_paths if not self._is_handled(path)
            ]
            person_has_work = bool(pending_paths)
            if not person_has_work and not self._is_handled_folder_activity(layout, person):
                person_has_work = False
            if self._input_guard is not None and (
                pending_paths
                or self._named_day_file_for(person) is not None
                or self._unrecorded_day_file_for(person) is not None
                or self._legacy_day_file_for(person) is not None
                or self._stale_handled_originals(person)
            ):
                guard_problem = self._guard_recheck("processing")
                if guard_problem is not None:
                    left.append(
                        PersonResult.failed(
                            person, guard_problem, machine_fault=True
                        )
                    )
                    continue
            if self._strict_prior_results:
                prior_problem = self._strict_prior_problem(person, pending_paths)
                if prior_problem is not None:
                    left.append(PersonResult.failed(person, prior_problem))
                    continue
            if not pending_paths:
                promoted = self._named_day_file_for(person)
                legacy = self._legacy_day_file_for(person)
                if legacy is not None and promoted is None:
                    if not self._gate_before_person(person):
                        return self._stopped_at_gate(layout, left)
                    self._gate_person_started(person)
                    try:
                        result = self._recover_legacy_day_file(person, legacy)
                    finally:
                        self._gate_person_ended(person)
                    if not result.handled:
                        left.append(result)
                        logger.error(
                            f"{person}: the day was left unfinished; the run "
                            f"carries on with the next person. {result.reason}"
                        )
                    continue
                if promoted is not None and (
                    legacy is not None or self._stale_handled_originals(person)
                ):
                    if not self._gate_before_person(person):
                        return self._stopped_at_gate(layout, left)
                    self._gate_person_started(person)
                    try:
                        finished = self._finish_stale_handled_originals(
                            person, promoted
                        )
                    finally:
                        self._gate_person_ended(person)
                    if not finished.handled:
                        left.append(finished)
                        logger.error(
                            f"{person}: the day was left unfinished; the run "
                            f"carries on with the next person. {finished.reason}"
                        )
                else:
                    logger.info(f"{person}: every Clip is already in the day note.")
                continue
            # 3.4 and D6: the person's day file is already at the top of the Day
            # Folder, so the day was handed over once. A crash between the record
            # and the recycling leaves the Clips that add up to it; those are
            # recycled and the emptied folder disposed of. A second batch cannot
            # add up to the finished file, so nothing is built and the run says
            # what was left where it is.
            promoted = self._named_day_file_for(person)
            if promoted is not None:
                if not self._gate_before_person(person):
                    return self._stopped_at_gate(layout, left)
                self._gate_person_started(person)
                try:
                    if self.merge_leftovers:
                        finished = self._merge_leftovers_into_day(
                            person, promoted, pending_paths
                        )
                    else:
                        finished = self._finish_leftover_originals(
                            person, promoted, pending_paths
                        )
                finally:
                    self._gate_person_ended(person)
                if not finished.handled:
                    left.append(finished)
                    logger.error(
                        f"{person}: the day was left unfinished; the run "
                        f"carries on with the next person. {finished.reason}"
                    )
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
                    machine_fault=True,
                )
            # The disk rule answered first above; only then does the gate ask
            # whether this person's work may begin or resume.
            if not self._gate_before_person(person):
                return self._stopped_at_gate(layout, left)
            self._gate_person_started(person)
            try:
                result = self.finish_person(person, clip_paths)
            finally:
                self._gate_person_ended(person)
            if not result.handled:
                if result.refuses_run:
                    # The person was refused for disk room — the one refusal that
                    # stops the whole run, because the drive has just been
                    # measured short and writing anyone else's file into it is
                    # exactly what must not happen. The person is not named in
                    # the summary's unfinished list: they were not moved past, so
                    # their Clips are simply still on disk and the Left behind
                    # list already names them.
                    return self._stopped(
                        layout,
                        reason=(
                            f"not enough disk room to repair {person}'s damaged "
                            f"Clips"
                        ),
                        messages=(result.reason,),
                        unfinished=self._unfinished_lines(left),
                        machine_fault=True,
                    )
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
                        machine_fault=True,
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
                    machine_fault=True,
                )

        for person in layout.people:
            mismatches = [
                path
                for path in self._mismatched_for(layout, person)
                if os.path.exists(path)
            ]
            if not mismatches:
                continue
            for path in mismatches:
                self._append_mismatch_report(path)
            if any(item.person == person for item in left):
                continue
            names = ", ".join(self._relative(path) for path in mismatches)
            reason = (
                f"these named Clip(s) do not carry this folder's exact name "
                f"'{person}', so they were left where they are: {names}"
            )
            logger.error(f"{person}: {reason}")
            left.append(PersonResult.failed(person, reason))

        if left:
            # Every person was given their turn, so the day is still unfinished
            # but nothing halted it: the report names each person left behind and
            # the reason their step gave. Those sentences travel only in the
            # summary, because the hand run prints the summary block right after
            # its messages; sending them in both places would print every
            # unfinished person twice. The per-person log line above is the trail.
            #
            # This ending always states itself in the note, even when the work
            # changed nothing else: a give-up's footprint is "no day file, no
            # done mark, every Original where it lies, and the day note says
            # why". A refusal at the door (disk room, a bad argument) is the
            # other rule and still leaves the folder exactly as it was.
            #
            # One fault is not a verdict on the Clips but a machine that stopped
            # answering: the index-rebuild tool. Its ending states itself, with
            # its own instruction, because "run the cleanup by hand once the cause
            # is fixed" is not what a human can do about it.
            stopped = next((item for item in left if item.stopped), None)
            if stopped is not None:
                return self._stopped(
                    layout,
                    reason=stopped.stopped,
                    messages=(),
                    unfinished=self._unfinished_lines(left),
                    action=stopped.action,
                    always_report=True,
                    machine_fault=True,
                )
            reason = self._unfinished_reason(left)
            return self._stopped(
                layout,
                reason=reason,
                messages=(),
                unfinished=self._unfinished_lines(left),
                always_report=True,
                machine_fault=any(item.machine_fault for item in left),
            )

        if self._handoff_stop_requested():
            return self._stopped_for_handoff(layout, left)
        summary = self._summarise(layout, complete=True)
        self._write_summary_block(summary)
        note.append(
            NoteRecord(
                NOTE_COMPLETE,
                detail=self._wall_clock().isoformat(timespec="seconds"),
            )
        )
        return DayResult(
            exit_code=EXIT_COMPLETE,
            summary=summary,
            messages=tuple(self._run_messages),
        )

    def _prepopulate_existing_outcomes(self, layout: DayLayout) -> None:
        """Report each exact group's already-finished outcome on a repeat run."""
        seen = set()
        for group in layout.groups:
            seen.add(group.person)
            recorded = self._recorded_results_for_group(group.person)
            if len(recorded) == 1:
                self._record_group_outcome(
                    group.person, "already", os.path.basename(recorded[0])
                )
                continue
            clips = [
                clip for clip in group.clips if os.path.exists(clip.path)
            ]
            if clips and all(
                any(
                    record.kind in (NOTE_LOST, NOTE_EMPTY)
                    and record.path
                    and record.path.replace("\\", "/")
                    == self._relative(clip.path).replace("\\", "/")
                    for record in self._note.all_records()
                )
                for clip in clips
            ):
                self._record_group_outcome(group.person, "settled", "")
                for clip in clips:
                    relative = self._relative(clip.path).replace("\\", "/")
                    self._protected_original_paths.add(relative)
        for path in layout.promoted_day_files:
            parsed = parse_clip_name(os.path.basename(path))
            if (
                parsed is not None
                and parsed.person
                and parsed.date == layout.day
                and parsed.person not in seen
            ):
                seen.add(parsed.person)
                self._record_group_outcome(
                    parsed.person, "already", os.path.basename(path)
                )

    def _same_destination_slot(self, first: str, second: str) -> bool:
        """Return True when two filenames would occupy one actual destination slot."""
        if first == second:
            return True
        if directory_is_case_sensitive(self._day_folder):
            return False
        return names_alias(first, second)

    def _record_group_outcome(self, person: str, kind: str, detail: str) -> None:
        """Record one exact group's outcome and keep its per-kind tally."""
        labels = {
            "new": "new result",
            "already": "already verified result",
            "settled": "Settled Day without output",
            "unfinished": "unfinished",
        }
        label = labels.get(kind, kind)
        self._group_outcome_counts[kind] = (
            self._group_outcome_counts.get(kind, 0) + 1
        )
        if person:
            line = f"{person} - {label}"
            if detail:
                line += f" ({detail})"
        else:
            line = detail
        if line not in self._group_outcomes:
            self._group_outcomes.append(line)

    def _plan_exact_groups(self, layout: DayLayout) -> List[GroupPlan]:
        """Resolve pending sets, result claims, holds and destination conflicts."""
        plans: List[GroupPlan] = []
        known_people = set()
        for group in layout.groups:
            known_people.add(group.person)
            pending = [
                clip.path
                for clip in group.clips
                if not self._is_handled(clip.path)
            ]
            recorded = self._recorded_results_for_group(group.person)
            unrecorded = self._unrecorded_results_for_group(group.person)
            hold = group.hold
            if len(recorded) > 1:
                hold = (
                    "two recorded results claim this exact group, so it is "
                    "ambiguous which result is the group's day"
                )
            if not hold and len(unrecorded) > 1:
                hold = (
                    "two unrecorded files claim this exact group, so it is "
                    "ambiguous which one is the result"
                )
            if not hold:
                legacy_all = {
                    record.path.replace("\\", "/")
                    for record in self._legacy_records_all()
                    if record.path
                }
                for clip in group.clips:
                    relative = self._relative(clip.path).replace("\\", "/")
                    if relative in legacy_all and "/" in relative:
                        folder_part = relative.split("/", 1)[0]
                        if folder_part != group.person:
                            hold = (
                                "an old finished-output record names this file "
                                "inside a differently-named folder, so it was "
                                "not relocated or rewritten"
                            )
                            break
            planned_name = ""
            if group.clips:
                planned_name = day_file_name(group.person, group.clips[0].name)
            promotion_hold = False
            if not hold:
                held_paths = list(pending)
                held_paths.extend(clip.path for clip in group.clips)
                held_paths.extend(recorded)
                held_paths.extend(unrecorded)
                if planned_name:
                    held_paths.append(os.path.join(self._day_folder, planned_name))
                hold = self._held_promotion_reason(group.person, held_paths)
                promotion_hold = bool(hold)
            plans.append(
                GroupPlan(
                    group=group,
                    pending=pending,
                    hold=hold,
                    recorded=recorded,
                    unrecorded=unrecorded,
                    planned_name=planned_name,
                    promotion_hold=promotion_hold,
                )
            )
        # A recorded top-level result can exist with no clip of that exact name
        # left in any folder (for example after all its Originals were already
        # disposed of historically). Keep a plan for it so a foreign group that
        # shares its old source folder is still checked for mixed coverage.
        for path in layout.promoted_day_files:
            parsed = parse_clip_name(os.path.basename(path))
            if parsed is None or not parsed.person:
                continue
            if parsed.date != layout.day or parsed.person in known_people:
                continue
            known_people.add(parsed.person)
            hold = self._held_promotion_reason(parsed.person, (path,))
            plans.append(
                GroupPlan(
                    group=ClipGroup(person=parsed.person, clips=(), folders=()),
                    recorded=[path],
                    hold=hold,
                    promotion_hold=bool(hold),
                )
            )

        # Two new exact groups whose planned outputs map to one actual Windows
        # destination slot are both held before either is built.
        attempting = [
            plan
            for plan in plans
            if plan.planned_name
            and plan.pending
            and not plan.recorded
            and not plan.hold
        ]
        for index, first in enumerate(attempting):
            for second in attempting[index + 1 :]:
                if self._same_destination_slot(
                    first.planned_name, second.planned_name
                ):
                    reason = (
                        f"its planned result \"{first.planned_name}\" and "
                        f"\"{second.planned_name}\" reach one destination slot"
                    )
                    first.hold = first.hold or reason
                    second.hold = second.hold or reason

        # Check actual occupants, including differently-cased aliases, before
        # any publication. A wrong-case recorded result or unrelated file holds
        # the new group; the group's own exact unrecorded candidate is left to
        # the existing adoption path.
        try:
            with os.scandir(self._day_folder) as entries:
                occupants = sorted(
                    (entry.name, entry.path) for entry in entries
                )
        except OSError:
            occupants = []
        for plan in plans:
            if plan.hold or not plan.planned_name or not plan.pending:
                continue
            if plan.recorded:
                continue
            own_candidates = {exact_path_key(path) for path in plan.unrecorded}
            for name, path in occupants:
                if not self._same_destination_slot(name, plan.planned_name):
                    continue
                if exact_path_key(path) in own_candidates:
                    continue
                reason = (
                    f"its destination slot \"{plan.planned_name}\" is already "
                    f"occupied by \"{name}\", so nothing was overwritten"
                )
                plan.hold = reason
                break

        # An old in-folder finished-output record for a folder whose exact file
        # is missing (or differently cased) leaves that folder's role unresolved:
        # foreign-name groups inside it are held rather than given a new result.
        clipped = []
        for plan in plans:
            for clip in plan.group.clips:
                clipped.append((plan, clip))
        for record in self._legacy_records_all():
            folder_name = record.path.replace("\\", "/").split("/", 1)[0]
            folder_path = day_folders.person_folder_path(
                self._day_folder, folder_name
            )
            folder_key = exact_path_key(folder_path)
            if folder_key not in self._folder_records:
                continue
            for other in plans:
                if other.group.person == folder_name or other.hold:
                    continue
                if any(
                    exact_path_key(os.path.dirname(path)) == folder_key
                    for path in other.pending
                ):
                    other.hold = (
                        f"the folder holds an old finished-output record for "
                        f"'{folder_name}' whose exact file is missing, so this "
                        f"foreign-name group is held"
                    )

        # Unresolved leftovers beside a recorded result are a specific sign of
        # historical mixed coverage: foreign groups sharing that source folder
        # are held too until exact evidence excludes them.
        for owner in plans:
            if not owner.recorded:
                continue
            source_folders = set(owner.group.folders)
            natural = day_folders.person_folder_path(
                self._day_folder, owner.group.person
            )
            if exact_path_key(natural) in self._folder_records:
                source_folders.add(natural)
            pending_inside = any(
                os.path.dirname(path) in source_folders for path in owner.pending
            )
            for folder in source_folders:
                folder_key = exact_path_key(folder)
                stale_inside = any(
                    exact_path_key(os.path.dirname(clip.path)) == folder_key
                    and self._is_handled(clip.path)
                    and os.path.exists(clip.path)
                    for _plan, clip in clipped
                )
                if not (pending_inside or stale_inside):
                    continue
                for other in plans:
                    if other.group.person == owner.group.person:
                        continue
                    if not any(
                        exact_path_key(os.path.dirname(path)) == folder_key
                        for path in other.pending
                    ):
                        continue
                    if other.hold:
                        continue
                    other.hold = (
                        f"the recorded result \"{os.path.basename(owner.recorded[0])}\" "
                        f"shares its source folder with unresolved Originals, "
                        f"so historical mixed coverage is unresolved"
                    )
        return plans

    def _group_result_kind(
        self, person: str, result: PersonResult, results_before: set
    ) -> Tuple[str, str]:
        after = self._recorded_results_for_group(person)
        new = [path for path in after if path not in results_before]
        if new:
            return "new", os.path.basename(new[0])
        if result.settled:
            return "settled", ""
        if after:
            return "already", os.path.basename(after[0])
        return "settled", ""

    def _spawn_group_worker(
        self,
        *,
        hardware_target,
        scratch_token: str,
        note_path: str,
        note_records: Sequence[NoteRecord],
        layout_day: Optional[datetime.date],
        folder_records: Dict[str, "FolderRecord"],
        settled: set,
        active_folders: Sequence[str],
        active_paths: Sequence[str],
    ) -> "DayCleanup":
        """Create one isolated staged worker for a hardware-only group attempt."""
        options = dict(self._boundary_kwargs)
        options.update(
            {
                "hardware_only": True,
                "hardware_target": hardware_target,
                "hardware_target_resolver": self._hardware_target_resolver,
                "hardware_pin": None,
                "requested_encoder": None,
                "encoder_chooser": None,
                "stage_only": True,
                "scratch_token": scratch_token,
                "mutation_guard": None,
                "recycle": None,
                "recycle_probe": lambda: None,
            }
        )
        worker = DayCleanup(self._day_folder, **options)
        # The worker's recycle seam refuses loudly if anything ever reaches it:
        # only the coordinator may dispose of Originals.
        def refuse_recycle(_path, _person=""):
            raise RuntimeError("a staged worker must not dispose of Originals")

        worker._recycle = refuse_recycle
        worker._mutation_callback = None
        worker._initial_safe_hook = None
        private_note = DayNote(note_path, note_records)
        worker._note = private_note
        worker._note_start_count = len(note_records)
        worker._layout_day = layout_day
        worker._folder_records = dict(folder_records)
        worker._settled = set(settled)
        worker._defer_folder_closeout = True
        worker._active_group_folders = tuple(active_folders)
        worker._active_group_paths = tuple(active_paths)
        worker._people_visited = set()
        worker._staged_result = None
        return worker

    def _finish_hardware_group(
        self,
        person: str,
        clip_paths: Sequence[str],
        folders: Sequence[str],
        attempt_number: int = 1,
    ) -> PersonResult:
        """Run one hardware-only group through the isolated worker and publisher."""
        from . import hardware_run

        attempt = hardware_run.plan_group_attempt(
            self, person, clip_paths, folders, attempt=attempt_number
        )
        outcome = hardware_run.run_group_attempt(attempt)
        return hardware_run.finish_group_attempt(self, attempt, outcome)

    def _run_exact_group_day(
        self, layout: DayLayout, left: List[PersonResult]
    ) -> DayResult:
        """Clean one Windows day through exact Clip-name groups."""
        note = self._note
        if getattr(self, "_ultra_processor", None) is not None:
            return self._ultra_processor.run_day(self, layout, left)
        if self._hardware_only:
            from . import hardware_parallel

            return hardware_parallel.run_hardware_group_day(self, layout, left)
        plans = self._plan_exact_groups(layout)
        failed_key = {item.person for item in left}

        for plan in plans:
            if self._handoff_stop_requested():
                return self._stopped_for_handoff(layout, left)
            person = plan.group.person
            if person in failed_key or person in self._recovery_handled:
                continue
            pending = [
                clip.path
                for clip in plan.group.clips
                if not self._is_handled(clip.path)
            ]
            clip_paths = [clip.path for clip in plan.group.clips]
            folders = plan.group.folders
            held_existing = [
                clip.path
                for clip in plan.group.clips
                if os.path.exists(clip.path)
            ]
            if plan.hold and (pending or held_existing or plan.promotion_hold):
                self._record_group_outcome(person, "unfinished", plan.hold)
                for path in pending or held_existing:
                    relative = self._relative(path).replace("\\", "/")
                    detail = plan.hold
                    claim_problem = self._receipt_claim_problems.get(relative)
                    if claim_problem:
                        detail += (
                            "; the recovery record claim was not accepted: "
                            f"{claim_problem}"
                        )
                    note.append_once(
                        NoteRecord(
                            NOTE_SKIPPED,
                            path=relative,
                            detail=detail,
                        )
                    )
                    self._pending_original_paths.add(relative)
                logger.error(f"{person}: {plan.hold}.")
                left.append(PersonResult.failed(person, plan.hold))
                continue

            if not pending:
                promoted_result = (
                    plan.recorded[0]
                    if plan.recorded
                    else self._named_day_file_for(person)
                )
                legacy = self._legacy_day_file_for(person)
                if legacy is not None and promoted_result is None:
                    if not self._gate_before_person(person):
                        return self._stopped_at_gate(layout, left)
                    self._gate_person_started(person)
                    self._active_group_folders = folders or (
                        os.path.dirname(legacy[1]),
                    )
                    self._active_group_paths = tuple(clip_paths)
                    try:
                        result = self._recover_legacy_day_file(person, legacy)
                    finally:
                        self._gate_person_ended(person)
                        self._active_group_folders = ()
                        self._active_group_paths = ()
                    if not result.handled:
                        left.append(result)
                        self._record_group_outcome(
                            person, "unfinished", result.reason
                        )
                    else:
                        self._record_group_outcome(
                            person,
                            "already",
                            os.path.basename(legacy[1]),
                        )
                    continue
                if promoted_result is not None and (
                    legacy is not None or self._stale_handled_originals(person)
                ):
                    if not self._gate_before_person(person):
                        return self._stopped_at_gate(layout, left)
                    self._gate_person_started(person)
                    self._active_group_folders = folders or (
                        day_folders.person_folder_path(self._day_folder, person),
                    )
                    self._active_group_paths = tuple(clip_paths)
                    try:
                        finished = self._finish_stale_handled_originals(
                            person, promoted_result
                        )
                    finally:
                        self._gate_person_ended(person)
                        self._active_group_folders = ()
                        self._active_group_paths = ()
                    if not finished.handled:
                        left.append(finished)
                        self._record_group_outcome(
                            person, "unfinished", finished.reason
                        )
                    else:
                        self._record_group_outcome(
                            person,
                            "already",
                            os.path.basename(promoted_result),
                        )
                    continue
                if promoted_result is not None:
                    self._schedule_promoted_folder_closeout(
                        person, promoted_result
                    )
                    self._record_group_outcome(
                        person,
                        "already",
                        os.path.basename(promoted_result),
                    )
                    continue
                # Every Clip is already in the note (for example a protected
                # settled verdict). Report it without inventing a result.
                verdicts = [
                    clip.path
                    for clip in plan.group.clips
                    if any(
                        record.kind in (NOTE_LOST, NOTE_EMPTY)
                        and record.path
                        and record.path.replace("\\", "/")
                        == self._relative(clip.path).replace("\\", "/")
                        for record in note.all_records()
                    )
                ]
                if verdicts:
                    self._record_group_outcome(person, "settled", "")
                for clip in plan.group.clips:
                    relative = self._relative(clip.path).replace("\\", "/")
                    if os.path.exists(clip.path) and any(
                        record.kind in (NOTE_LOST, NOTE_EMPTY)
                        and record.path
                        and record.path.replace("\\", "/") == relative
                        for record in note.all_records()
                    ):
                        self._protected_original_paths.add(relative)
                continue

            if self._input_guard is not None and (
                pending
                or self._named_day_file_for(person) is not None
                or self._unrecorded_day_file_for(person) is not None
                or self._legacy_day_file_for(person) is not None
                or self._stale_handled_originals(person)
            ):
                guard_problem = self._guard_recheck("processing")
                if guard_problem is not None:
                    left.append(
                        PersonResult.failed(
                            person, guard_problem, machine_fault=True
                        )
                    )
                    self._record_group_outcome(
                        person, "unfinished", guard_problem
                    )
                    continue
            if self._strict_prior_results:
                prior_problem = self._strict_prior_problem(person, pending)
                if prior_problem is not None:
                    left.append(PersonResult.failed(person, prior_problem))
                    self._record_group_outcome(
                        person, "unfinished", prior_problem
                    )
                    continue

            recorded_result = (
                plan.recorded[0]
                if plan.recorded
                else self._named_day_file_for(person)
            )
            if recorded_result is not None:
                if not self._gate_before_person(person):
                    return self._stopped_at_gate(layout, left)
                self._gate_person_started(person)
                self._active_group_folders = folders
                self._active_group_paths = tuple(clip_paths)
                results_before = set(self._recorded_results_for_group(person))
                try:
                    if self.merge_leftovers:
                        finished = self._merge_leftovers_into_day(
                            person, recorded_result, pending
                        )
                    else:
                        finished = self._finish_leftover_originals(
                            person, recorded_result, pending
                        )
                finally:
                    self._gate_person_ended(person)
                    self._active_group_folders = ()
                    self._active_group_paths = ()
                if not finished.handled:
                    left.append(finished)
                    self._record_group_outcome(
                        person, "unfinished", finished.reason
                    )
                elif self.merge_leftovers:
                    kind, detail = self._group_result_kind(
                        person, finished, results_before
                    )
                    self._record_group_outcome(person, kind, detail)
                else:
                    detail = os.path.basename(recorded_result)
                    still = [
                        path
                        for path in pending
                        if os.path.exists(path)
                    ]
                    if still:
                        detail += ", pending Originals kept"
                    self._record_group_outcome(person, "already", detail)
                continue

            logger.info(
                f"{person}: {len(pending)} Clip(s) to handle, "
                f"{len(clip_paths)} Clip(s) in the group."
            )
            gate_problem = self.person_disk_gate(person, pending)
            if gate_problem is not None:
                return self._stopped(
                    layout,
                    reason=f"not enough room for {person}'s day",
                    messages=(gate_problem,),
                    problem=f"not enough disk room for {person}'s day",
                    unfinished=self._unfinished_lines(left),
                    machine_fault=True,
                )
            if not self._gate_before_person(person):
                return self._stopped_at_gate(layout, left)
            self._gate_person_started(person)
            self._active_group_folders = folders
            self._active_group_paths = tuple(clip_paths)
            results_before = set(self._recorded_results_for_group(person))
            try:
                if self._hardware_only:
                    result = self._finish_hardware_group(
                        person, clip_paths, folders
                    )
                else:
                    result = self.finish_person(person, clip_paths)
            finally:
                self._gate_person_ended(person)
                self._active_group_folders = ()
                self._active_group_paths = ()
            if not result.handled:
                if result.refuses_run:
                    return self._stopped(
                        layout,
                        reason=(
                            f"not enough disk room to repair {person}'s damaged "
                            f"Clips"
                        ),
                        messages=(result.reason,),
                        unfinished=self._unfinished_lines(left),
                        machine_fault=True,
                    )
                disk_problem = self._disk_below_floor_problem(
                    f"while finishing {person}'s day"
                )
                if disk_problem is not None:
                    left.append(result)
                    return self._stopped(
                        layout,
                        reason=f"{person} was not finished because the disk filled",
                        messages=(disk_problem,),
                        problem=(
                            f"{person} was not finished because the disk filled"
                        ),
                        unfinished=self._unfinished_lines(left),
                        machine_fault=True,
                    )
                left.append(result)
                self._record_group_outcome(
                    person, "unfinished", result.reason
                )
                if self._defer_folder_closeout:
                    for path in pending:
                        self._pending_original_paths.add(
                            self._relative(path).replace("\\", "/")
                        )
                logger.error(
                    f"{person}: the day was left unfinished; the run carries on "
                    f"with the next person. {result.reason}"
                )
                continue
            kind, detail = self._group_result_kind(
                person, result, results_before
            )
            self._record_group_outcome(person, kind, detail)
            if result.settled:
                self._recycle_settled_stubs(person, pending)
            for path in pending:
                if os.path.exists(path):
                    relative = self._relative(path).replace("\\", "/")
                    verdict = any(
                        record.kind in (NOTE_LOST, NOTE_EMPTY)
                        and record.path
                        and record.path.replace("\\", "/") == relative
                        for record in note.all_records()
                    )
                    if verdict:
                        self._protected_original_paths.add(relative)
                    else:
                        self._pending_original_paths.add(relative)
            below_floor = self._disk_below_floor_problem(
                f"after {person}'s day"
            )
            if below_floor is not None and self._has_pending_work(layout):
                return self._stopped(
                    layout,
                    reason="the disk filled after a person's day was finished",
                    messages=(below_floor,),
                    unfinished=self._unfinished_lines(left),
                    machine_fault=True,
                )

        return self._finish_exact_group_day(layout, plans, left)

    def _finish_exact_group_day(
        self,
        layout: DayLayout,
        plans: Sequence[GroupPlan],
        left: List[PersonResult],
    ) -> DayResult:
        """Shared exact-group tail: unsafe folders, closeout and the verdict."""
        note = self._note
        for path in layout.unsafe_folders:
            relative = self._relative(path).replace("\\", "/")
            detail = (
                "it is a link, junction or other redirected entry, not a safe "
                "ordinary Person Folder, so it was left untouched"
            )
            note.append_once(
                NoteRecord(NOTE_SKIPPED, path=relative, detail=detail)
            )
            name = os.path.basename(path)
            left.append(PersonResult.failed(name, detail))
            self._record_group_outcome(name, "unfinished", detail)

        if self._defer_folder_closeout:
            for record in self._folder_records.values():
                if self._folder_is_empty(record.path):
                    self._note_affected_folder(record.path)
        self._close_out_affected_folders()

        # Any surviving Original that is not a settled protected verdict is
        # pending work, even when a valid result already exists beside it.
        for plan in plans:
            for clip in plan.group.clips:
                if not os.path.exists(clip.path):
                    continue
                relative = self._relative(clip.path).replace("\\", "/")
                verdict = any(
                    record.kind in (NOTE_LOST, NOTE_EMPTY)
                    and record.path
                    and record.path.replace("\\", "/") == relative
                    for record in note.all_records()
                )
                if verdict:
                    self._protected_original_paths.add(relative)
                else:
                    self._pending_original_paths.add(relative)
        for path in (
            note.records(NOTE_LOST)
            + note.records(NOTE_EMPTY)
        ):
            if path.path and os.path.exists(self._path_of(path.path)):
                self._protected_original_paths.add(path.path.replace("\\", "/"))

        if left:
            stopped = next((item for item in left if item.stopped), None)
            if stopped is not None:
                return self._stopped(
                    layout,
                    reason=stopped.stopped,
                    messages=(),
                    unfinished=self._unfinished_lines(left),
                    action=stopped.action,
                    always_report=True,
                    machine_fault=True,
                )
            reason = self._unfinished_reason(left)
            return self._stopped(
                layout,
                reason=reason,
                messages=(),
                unfinished=self._unfinished_lines(left),
                always_report=True,
                machine_fault=any(item.machine_fault for item in left),
            )

        if self._handoff_stop_requested():
            return self._stopped_for_handoff(layout, left)
        summary = self._summarise(layout, complete=True)
        self._write_summary_block(summary)
        note.append(
            NoteRecord(
                NOTE_COMPLETE,
                detail=self._wall_clock().isoformat(timespec="seconds"),
            )
        )
        return DayResult(
            exit_code=EXIT_COMPLETE,
            summary=summary,
            messages=tuple(self._run_messages),
        )

    def _validate_android_note_paths(self, note: DayNote) -> None:
        from . import termux_storage

        normalized: List[NoteRecord] = []
        done_by_path: Dict[str, str] = {}
        top_done_by_person: Dict[str, str] = {}
        complete_count = 0
        changed = False
        for record in note.all_records():
            if record.kind == NOTE_COMPLETE:
                complete_count += 1
                if complete_count > 1:
                    raise ValueError(
                        "the day note has more than one completion line, so it "
                        "cannot say which run finished the day"
                    )
            if record.kind in (NOTE_SUMMARY, NOTE_COMPLETE):
                normalized.append(record)
                continue
            if not record.path:
                raise ValueError(
                    f"the {record.kind} line in the day note has no file name"
                )
            clean = termux_storage.validate_relative_note_path(record.path)
            if clean != record.path:
                changed = True
                normalized.append(
                    NoteRecord(kind=record.kind, path=clean, detail=record.detail)
                )
            else:
                normalized.append(record)
            if record.kind in (NOTE_FIXED, NOTE_MERGED):
                key = clean
                if key in done_by_path:
                    raise ValueError(
                        f"the day note has more than one finished-day record for "
                        f"'{clean}', so it is ambiguous which one is the day file"
                    )
                done_by_path[key] = record.kind
                if "/" not in clean:
                    parsed = parse_clip_name(clean)
                    if parsed is not None and parsed.person:
                        person_key = parsed.person
                        previous = top_done_by_person.get(person_key)
                        if previous is not None and previous != key:
                            raise ValueError(
                                f"the day note names two finished day files for "
                                f"'{parsed.person}', so it is ambiguous which one "
                                "is the verified result"
                            )
                        top_done_by_person[person_key] = key
        if changed:
            note.replace_records(normalized)

    def _android_policy(self) -> bool:
        return self._file_ops is not None

    def _continuous_picture_clock(self) -> bool:
        """Whether this run's re-timed writes and checks use one continuous clock.

        Windows keeps the picture graph alive through in-Clip size changes;
        Android keeps its older timing policy so its writes and checks agree.
        """
        return not self._android_policy()

    def _android_os(self):
        adapter = getattr(self._file_ops, "adapter", None)
        if adapter is not None:
            return adapter
        from . import termux_storage

        return termux_storage.LocalStorageOS()

    def _register_owned_scratch(self, path: str) -> None:
        """Record one scratch path in the private ownership ledger before writing."""
        if self._scratch_ledger is None:
            return
        try:
            self._scratch_ledger.register(
                self._relative(path),
                self._run_token,
                now=self._wall_clock().timestamp(),
            )
        except Exception as error:
            raise ClipUnreadable(
                "the private scratch ownership record could not be updated, so "
                f"nothing was started: {_one_line(str(error))}"
            ) from error

    def _forget_owned_scratch(self, path: str) -> None:
        """Drop a removed scratch path from the private ownership ledger."""
        if self._scratch_ledger is None:
            return
        try:
            self._scratch_ledger.forget(self._relative(path))
        except Exception as error:
            logger.warning(
                f"The scratch ownership record for '{self._relative(path)}' "
                f"could not be updated: {error}"
            )

    def _sweep_owned_scratch(self) -> Optional[DayResult]:
        """Sweep only legacy-ledger-owned scratch while the folder lease is held."""
        try:
            result = self._scratch_sweeper(self._day_folder, self._run_token)
        except Exception as error:
            return DayResult(
                exit_code=EXIT_STOPPED,
                summary=None,
                messages=(
                    "The leftover temporary-file record could not be checked "
                    f"safely, so nothing in the day was changed: {error}",
                ),
                reason="the leftover temporary-file record could not be read safely",
            )
        for path in getattr(result, "removed", ()) or ():
            logger.info(
                f"Removed the leftover temporary file "
                f"'{os.path.basename(path)}'."
            )
        for relative, reason in getattr(result, "refused", ()) or ():
            logger.warning(
                f"Left the temporary file '{relative}' in place because its "
                f"ownership was not proved: {reason}"
            )
        for relative, reason in getattr(result, "left_behind", ()) or ():
            message = (
                f"The leftover temporary file '{relative}' could not be "
                f"removed: {reason}. Close whatever program is using it and run "
                "again."
            )
            logger.error(message)
            self._run_messages.append(message)
        return None

    def _android_staging_root(self) -> Optional[str]:
        if self._staging_root:
            return str(self._staging_root)
        root = getattr(self._disposition, "staging_root", None)
        return str(root) if root else None

    def _android_keep_originals(self) -> bool:
        mode = getattr(self._disposition, "originals_mode", None)
        return str(mode).strip().lower() == config.ORIGINALS_KEEP

    def _is_handled_folder_activity(self, layout: DayLayout, person: str) -> bool:
        return bool(
            self._named_day_file_for(person) is not None
            or self._legacy_day_file_for(person) is not None
            or self._stale_handled_originals(person)
        )

    def _mismatched_for(self, layout: DayLayout, person: str) -> Tuple[str, ...]:
        """Return this person's named Clips whose prefix disagrees exactly."""
        return tuple(
            path
            for path in layout.mismatched
            if self._relative(path).split("/", 1)[0] == person
        )

    def _done_mark_kind_for(self, relative: str) -> str:
        """Return the exact FIXED/MERGED kind the note records for *relative*."""
        if self._note is None:
            return ""
        wanted = relative.replace("\\", "/")
        for kind in (NOTE_FIXED, NOTE_MERGED):
            for record in self._note.records(kind):
                if record.path and record.path.replace("\\", "/") == wanted:
                    return kind
        return ""

    def _record_claim_problem(self, key: str, reason: str, person: str) -> None:
        self._receipt_claim_problems[key] = reason
        logger.warning(
            f"{person}: the recovery record claim for '{key}' was not accepted "
            f"({reason}), so nothing was disposed of on its word."
        )

    def _receipt_proven_originals(
        self, person_name: str, final_path: str
    ) -> Dict[str, str]:
        """Return Originals a valid recovery record ties to *final_path*.

        The key is the exact relative path recorded in the ledger; the value is
        the actual file path on disk, found with its stored spelling. A record
        is usable only when its exact person and final name match, the final
        file's physical identity and content still match the verified result,
        and the note records that exact finished path. Every Original is then
        checked on its own: exact stored path under this person's folder, exact
        stored filename, stable physical fields and full content hash. Ambiguous
        records and any mismatch prove nothing and only that input is held.
        """
        if self._android_policy():
            return {}
        from .recovery_ledger import RecoveryLedger

        ledger = RecoveryLedger(
            self._day_folder, is_clip_name=is_clip_file_name
        )
        receipts, problem = ledger.read()
        if problem:
            logger.warning(
                f"{person_name}: the recovery records were not usable ({problem}), "
                "so no historical claim was used."
            )
            return {}
        final_name = os.path.basename(final_path)
        final_relative = self._relative(final_path).replace("\\", "/")
        note_kind = (
            self._done_mark_kind_for(final_name)
            if "/" not in final_relative and final_relative == final_name
            else ""
        )
        def allow_original_relative(relative: str) -> bool:
            parts = relative.split("/")
            if len(parts) != 2:
                return False
            if parts[0] == person_name:
                return True
            if self._file_ops is not None:
                return False
            if not self._layout_day:
                return False
            folder = os.path.join(self._day_folder, parts[0])
            try:
                info = os.lstat(folder)
            except OSError:
                return False
            if not stat_module.S_ISDIR(info.st_mode) or is_reparse_point(info):
                return False
            parsed = parse_clip_name(parts[1])
            return parsed is not None and parsed.person == person_name

        return ledger.proven_originals(
            receipts,
            person_name=person_name,
            final_path=final_path,
            final_relative=final_relative,
            top_level_names=self._top_level_file_names(),
            note_kind=note_kind,
            actual_file_in_folder=self._actual_file_in_folder,
            report_problem=self._record_claim_problem,
            allow_original_relative=(
                allow_original_relative if self._file_ops is None else None
            ),
        )

    def _receipt_proven_mismatches(
        self, person_name: str, final_path: str
    ) -> Tuple[str, ...]:
        """Return receipt-proven named Clips whose prefix is not exact."""
        proven = self._receipt_proven_originals(person_name, final_path)
        found: List[str] = []
        for path in proven.values():
            parsed = parse_clip_name(os.path.basename(path))
            if parsed is not None and parsed.person and parsed.person != person_name:
                found.append(path)
        return tuple(found)

    def _mismatch_report_detail(self, path: str) -> str:
        relative = self._relative(path).replace("\\", "/")
        folder = relative.split("/", 1)[0]
        parsed = parse_clip_name(os.path.basename(path))
        said = parsed.person if parsed is not None else ""
        detail = (
            f'the Clip name says person "{said}", not this folder\'s exact '
            f'name "{folder}", so it was left untouched'
        )
        problem = self._receipt_claim_problems.get(relative)
        if problem:
            detail += f"; the recovery record claim was not accepted: {problem}"
        return detail

    def _append_mismatch_report(self, path: str) -> None:
        relative = self._relative(path).replace("\\", "/")
        detail = self._mismatch_report_detail(path)
        self._note.append_once(NoteRecord(NOTE_SKIPPED, path=relative, detail=detail))
        logger.warning(
            f"'{relative}' is not this folder's exact person; it was left untouched."
        )

    def _mismatch_may_be_disposed(self, path: str, layout: DayLayout) -> bool:
        """True when this run can consider disposing *path* by a valid receipt."""
        if self.leftover_originals != LEFTOVER_ORIGINALS_FINISH:
            return False
        relative = self._relative(path).replace("\\", "/")
        parts = relative.split("/")
        if len(parts) != 2:
            return False
        person = parts[0]
        named = self._named_day_file_for(person)
        if named is None:
            return False
        if self._note is not None:
            handled = {
                record.path.replace("\\", "/")
                for kind in _STALE_HANDLED_KINDS
                for record in self._note.records(kind)
                if record.path
            }
        else:
            handled = set()
        pending_exact = any(
            not self._is_handled(clip.path) for clip in layout.clips.get(person, ())
        )
        if relative not in handled and not pending_exact:
            return False
        return relative in self._receipt_proven_originals(person, named)

    def _top_level_file_names(self) -> set:
        """Return the exact names of files directly inside the Day Folder."""
        names: set = set()
        try:
            with os.scandir(self._day_folder) as entries:
                for entry in entries:
                    if entry.is_file():
                        names.add(entry.name)
        except OSError:
            return names
        return names

    def _strict_prior_note_problem(self, layout: DayLayout) -> Optional[str]:
        """Fail closed when a done mark names a finished file that is missing."""
        if self._note is None:
            return None
        present = self._top_level_file_names()
        for kind in (NOTE_FIXED, NOTE_MERGED):
            for record in self._note.records(kind):
                path = record.path or ""
                if not path or "/" in path or "\\" in path:
                    continue
                if not is_clip_file_name(path):
                    continue
                parsed = parse_clip_name(path)
                if (
                    parsed is not None
                    and parsed.person
                    and parsed.person in self._recovery_handled
                ):
                    continue
                if path not in present:
                    return (
                        f"the day note records the finished file '{path}', but "
                        "it is not at the top of the Day Folder any more. Until "
                        "receipts can check what happened safely, nothing is "
                        "rebuilt or replaced; restore or move the missing file "
                        "before rerunning"
                    )
        return None

    @_guarded_mutation("reconciling cleanup recovery records")
    def _reconcile_recovery(self, layout: DayLayout) -> RecoveryOutcome:
        outcome = RecoveryOutcome()
        if self._disposition is not None:
            hook = getattr(self._disposition, "reconcile", None)
            if hook is not None:
                context = RecoveryContext(
                    day_folder=self._day_folder,
                    note=self._note,
                    layout=layout,
                    file_ops=self._file_ops,
                    input_guard=self._input_guard,
                    before_change=self._before_recovery_change,
                )
                try:
                    outcome = hook(context)
                except Exception as error:
                    return RecoveryOutcome(
                        fatal=(
                            "The recovery records could not be checked before "
                            "continuing, so nothing was moved or rebuilt: "
                            f"{_one_line(str(error))}"
                        )
                    )
                if not isinstance(outcome, RecoveryOutcome):
                    return RecoveryOutcome(
                        fatal=(
                            "The recovery check did not return a usable answer; "
                            "nothing was moved."
                        )
                    )
        if self._file_ops is not None:
            return outcome
        promotion = self._reconcile_promotion_records(layout)
        if promotion.fatal:
            return RecoveryOutcome(
                fatal=promotion.fatal,
                messages=outcome.messages + promotion.messages,
                changed=outcome.changed,
            )
        failed = tuple(outcome.failed) + tuple(promotion.failed)
        messages = tuple(outcome.messages) + tuple(promotion.messages)
        handled = tuple(
            dict.fromkeys(
                tuple(outcome.handled_persons) + tuple(promotion.handled_persons)
            )
        )
        return RecoveryOutcome(
            failed=failed,
            messages=messages,
            changed=bool(outcome.changed or promotion.changed),
            handled_persons=handled,
            fatal="",
        )

    def _reconcile_promotion_records(
        self, layout: DayLayout
    ) -> "promotion_record.PromotionRecoveryResult":
        from . import promotion_record

        if self._note is None:
            return promotion_record.PromotionRecoveryResult()
        done_paths = self._recorded_day_file_names()
        recycled_paths = {
            record.path.replace("\\", "/")
            for record in self._note.records(NOTE_RECYCLED)
            if record.path
        }
        result = promotion_record.reconcile_promotion_records(
            self._day_folder,
            hardware_only=self._hardware_only,
            done_paths=done_paths,
            recycled_paths=recycled_paths,
            prove_final=self._prove_promoted_record,
            record_outcome=self._record_promoted_outcome,
            recycle=self._recycle_promoted_original,
            dispose_folder=self._dispose_recovered_folder,
            check_guards=self._promotion_guard_problem,
            acquire_scope=self._acquire_promotion_record_scope,
            retire_prior_note=self._retire_prior_promotion_note,
        )
        for path, reason in result.holds_by_path:
            self._promotion_holds.add(path)
            key = str(path or "").replace("\\", "/").casefold()
            if key:
                self._promotion_hold_reasons[key] = reason
            if self._note is not None and path:
                self._note.append_once(
                    NoteRecord(NOTE_SKIPPED, path=path, detail=reason)
                )
        return result

    def _held_promotion_reason(
        self, person: str = "", paths: Sequence[str] = ()
    ) -> str:
        """Return the hold reason when this person or path is held by recovery."""
        if person and person in self._recovery_failed:
            stored = self._recovery_failed.get(person)
            if isinstance(stored, tuple) and len(stored) > 1:
                return str(stored[1])
            return str(stored or f"{person}: its recovery record was not resolved")
        for path in paths:
            if not path:
                continue
            candidates = {
                self._relative(path).replace("\\", "/").casefold(),
                str(path).replace("\\", "/").casefold(),
                os.path.basename(str(path)).casefold(),
            }
            for key in candidates:
                reason = self._promotion_hold_reasons.get(key)
                if reason:
                    return reason
        return ""

    def _prove_promoted_record(
        self, final_path: str, record: "promotion_record.PromotionRecord"
    ) -> Optional[str]:
        """Repeat the exact final-name proof freshly for a recorded promotion."""
        from . import cleanup_checks, clip_normalizer, promotion_record

        envelope = record.proof
        if envelope is not None:
            if envelope.rule_version != promotion_record.PROOF_RULE_VERSION:
                return (
                    "the promotion proof rule version is not supported, so the "
                    "final file was not proved"
                )
            if envelope.route != record.record_kind:
                return (
                    "the promotion proof route is not the recorded result route, "
                    "so the final file was not proved"
                )
            if record.record_version < promotion_record.PROMOTION_RECORD_VERSION:
                return (
                    "a legacy promotion record cannot carry a guarded proof "
                    "envelope"
                )
            flattened = tuple(
                index
                for group in envelope.join_partition
                for index in group
            )
            if flattened != tuple(range(len(envelope.pieces))):
                return (
                    "the durable ordered join partition does not cover the sealed "
                    "units, so the final file was not proved"
                )
            if envelope.groups_joined != len(envelope.join_partition):
                return (
                    "the durable join group count disagrees with its ordered "
                    "partition, so the final file was not proved"
                )
            if os.path.basename(final_path) != record.destination:
                return (
                    f'its name is not the recorded destination '
                    f'"{record.destination}"'
                )
            pieces = [
                cleanup_checks.PieceVerdict(
                    pictures=int(item.get("pictures", 0)),
                    passed=bool(item.get("passed", True)),
                )
                for item in envelope.pieces
            ]
            if not pieces:
                return "the promotion proof holds no sealed piece facts"
            admitted = None
            if envelope.route == "FIXED":
                basis = envelope.admitted_coverage
                admitted = cleanup_checks.AdmittedExactBasis(
                    native_count=basis.get("native_count"),
                    converted_count=basis.get("converted_count"),
                    converted_count_proved=bool(
                        basis.get("converted_count_proved", False)
                    ),
                    coverage_seconds=basis.get("coverage_seconds"),
                )
            accounting = envelope.accounting
            try:
                slack = Fraction(
                    str(accounting.get("rounding_slack_seconds", "0"))
                )
            except (TypeError, ValueError, ZeroDivisionError):
                return "the promotion proof rounding slack is malformed"
            day_box = None
            if envelope.day_box is not None:
                day_box = clip_normalizer.PictureShape(
                    int(envelope.day_box[0]), int(envelope.day_box[1])
                )
            exact_checks = envelope.exact_checks
            exact_route = str(exact_checks.get("route", "") or "") or None
            try:
                proof = cleanup_checks.prove_day_file(
                    self._tool_path,
                    final_path,
                    pieces,
                    self._watch,
                    expected_name=record.destination,
                    merged=record.record_kind == NOTE_MERGED,
                    groups_joined=envelope.groups_joined,
                    require_exact=bool(exact_checks.get("required", False)),
                    exact_route=exact_route,
                    admitted=admitted,
                    day_box=day_box,
                    recorded_seconds=float(
                        accounting.get("recorded_seconds", 0.0)
                    ),
                    kept_seconds=float(accounting.get("kept_seconds", 0.0)),
                    missing_seconds=float(
                        accounting.get("missing_seconds", 0.0)
                    ),
                    dead_tail_seconds=float(
                        accounting.get("dead_tail_seconds", 0.0)
                    ),
                    sound_only_seconds=float(
                        accounting.get("sound_only_seconds", 0.0)
                    ),
                    source_time_problem=str(
                        accounting.get("source_time_problem", "")
                    ),
                    rounding_slack_seconds=slack,
                    shape_reader=self._read_shape,
                    sound_reader=self._sound_reader,
                    coverage_floor=self._coverage_floor(),
                )
            except Exception as error:
                return _one_line(str(error))
            if not proof.passed:
                return proof.reason
            return None

        if record.record_version >= promotion_record.PROMOTION_RECORD_VERSION:
            return (
                "the guarded promotion record has no immutable proof facts, so "
                "the final file was not proved"
            )
        clip_paths = []
        for binding in record.originals:
            candidate = self._path_of(binding.relative_path)
            if os.path.isfile(candidate):
                clip_paths.append(candidate)
        if not clip_paths:
            return (
                "no authorized Original remains to prove the final file freshly"
            )
        expectation = self._day_file_expectation(record.person, clip_paths)
        if not expectation.measured:
            return expectation.problem or "the Clips do not add up to a day file"
        if os.path.basename(final_path) != expectation.name:
            return (
                f'its name is not the name this day would write, '
                f'"{expectation.name}"'
            )
        try:
            proof = cleanup_checks.prove_day_file(
                self._tool_path,
                final_path,
                expectation.pieces,
                self._watch,
                expected_name=expectation.name,
                merged=record.record_kind == NOTE_MERGED,
                groups_joined=self._groups_joined(len(expectation.pieces)),
                require_exact=True,
                admitted=expectation.admitted_exact,
            )
        except Exception as error:
            return _one_line(str(error))
        if not proof.passed:
            return proof.reason
        return None

    def _record_promoted_outcome(
        self, record: "promotion_record.PromotionRecord"
    ) -> None:
        """Write the durable completion verdict for a recovered promotion."""
        for kind, path, detail in record.auxiliary_records:
            self._note.append_once(NoteRecord(kind, path=path, detail=detail))
        self._note.append(
            NoteRecord(
                record.record_kind,
                path=record.destination,
                detail=record.record_detail,
            )
        )
        try:
            descriptor = os.open(self._note.path, os.O_RDWR)
        except OSError:
            descriptor = None
        if descriptor is not None:
            try:
                os.fsync(descriptor)
            except OSError:
                pass
            finally:
                os.close(descriptor)

    @contextmanager
    def _acquire_promotion_record_scope(
        self, record: "promotion_record.PromotionRecord"
    ):
        folder = os.path.abspath(self._day_folder)
        extra_folders = []
        expected = {}
        for scope in tuple(record.source_folders) + tuple(record.closeout_folders):
            path = os.path.join(folder, *scope.relative_path.split("/"))
            if path not in extra_folders:
                extra_folders.append(path)
            expected[path] = scope.identity_key
        if record.staged_relative:
            staged_parent = os.path.dirname(
                os.path.join(folder, *record.staged_relative.split("/"))
            )
            if os.path.isdir(staged_parent) and staged_parent not in extra_folders:
                extra_folders.append(staged_parent)
        from . import promotion_record

        bindings = list(record.originals) + list(record.preserved_originals)
        prior = record.merge_roles.get("prior_result")
        if isinstance(prior, dict):
            try:
                bindings.append(promotion_record.OriginalBinding.from_dict(prior))
            except Exception as error:
                raise _recording_exclusion().RecordingExclusionUnavailable(
                    f"the prior recorded result role is malformed: {error}"
                ) from error
        scope = _recording_exclusion().acquire_finish_scope(
            folder,
            record.group_name or record.person,
            bindings,
            extra_folders=extra_folders,
            include_person_folder=True,
            expected_folders=expected,
        )
        previous = getattr(self, "_active_recording_exclusion", None)
        self._active_recording_exclusion = scope
        try:
            yield scope
        finally:
            self._active_recording_exclusion = previous
            scope.release()

    def _retire_prior_promotion_note(
        self, record: "promotion_record.PromotionRecord"
    ) -> None:
        prior_note = record.merge_roles.get("prior_note")
        if self._note is None or not isinstance(prior_note, dict):
            return
        path = prior_note.get("path")
        if isinstance(path, str) and path:
            self._note.remove_finished_day(path)

    def _recycle_promoted_original(self, path: str) -> None:
        self._capture_disposition_identity(path)
        self._recycle_and_record((path,))

    def _dispose_recovered_folder(self, person: str, folder: str) -> None:
        if not os.path.isdir(folder):
            return
        day_file = (
            self._named_day_file_for(person)
            or self._unrecorded_day_file_for(person)
            or ""
        )
        if not day_file:
            return
        self._dispose_person_folder(
            PromotedDay(
                person=person,
                person_folder=folder,
                day_file=day_file,
                folders=self._active_folders(folder),
            )
        )

    def _promotion_guard_problem(
        self, action: str, record: "promotion_record.PromotionRecord"
    ) -> Optional[str]:
        if self._input_guard is not None:
            problem = self._guard_recheck("commit")
            if problem is not None:
                return problem
        active_scope = getattr(self, "_active_recording_exclusion", None)
        if active_scope is None:
            return (
                f"{action} was deferred because recording safety could not be "
                "verified: no scoped finish guard is held"
            )
        problem = active_scope.verify()
        if problem:
            return (
                f"{action} was deferred because recording safety could not "
                f"be verified: {problem}"
            )
        late = getattr(active_scope, "late_source_problem", lambda: "")()
        if late:
            return f"{action} was deferred because {late}"
        return None

    def _before_recovery_change(self, action: str) -> Optional[str]:
        if self._input_guard is None:
            return None
        if not self._guard_waited:
            try:
                stability = self._input_guard.wait_for_stability()
            except Exception as error:
                return (
                    "The staged folder could not be checked for changes: "
                    f"{error}. Nothing further was changed."
                )
            if not stability.stable:
                sentence = self._guard_change_sentence(stability.changes, action)
                return sentence
            self._guard_waited = True
        try:
            changes = self._input_guard.recheck_commit()
        except Exception as error:
            return (
                "The staged folder could not be checked before continuing: "
                f"{error}. Nothing further was changed."
            )
        if changes:
            return self._guard_change_sentence(changes, action)
        return None

    def _strict_prior_problem(
        self, person: str, pending_paths: Sequence[str]
    ) -> Optional[str]:
        """Fail closed on an ambiguous earlier result until receipts land."""
        if person in self._recovery_handled:
            return None
        if self._android_policy():
            return None
        unrecorded = self._unrecorded_day_file_for(person)
        if unrecorded is not None:
            return (
                f"the folder already holds '{os.path.basename(unrecorded)}', "
                "which no day note names. Until receipts can be checked safely "
                "it is left untouched, with every Original in place, so nothing "
                "is replaced by mistake; this is unfinished work to resolve "
                "before rerunning"
            )
        if pending_paths and self._named_day_file_for(person) is not None:
            return (
                "this person's finished file is already recorded and Originals "
                "still remain beside it. Until recovery receipts can reconcile "
                "them safely, nothing is moved or rebuilt; the finished file "
                "and every Original stay exactly as they are"
            )
        if self._legacy_day_file_for(person) is not None:
            return (
                "an older finished day file sits inside a Person Folder. Until "
                "receipts can check it safely, it is left exactly as found"
            )
        return None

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
        reserve_bytes: int = 0,
    ) -> Optional[str]:
        """Weigh *clip_paths* against the drive and return the refusal, or None.

        *subject* is the phrase the sentence starts with: the person's name for
        the per-person check, or "The day" for the whole-day check that runs
        first. The two checks share this one body so they can never disagree
        about how much room is needed or which floor applies.

        *reserve_bytes* is the repair reserve the ladder adds once its read-only
        survey has named the Clips that will get a second copy. It is zero for
        the whole-day check and for every person who has not been surveyed, so
        those two keep today's threshold and today's sentence.
        """
        if self._disk_rule.ignore:
            return None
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
            needed=self._disk_rule.room_needed(weights) + max(reserve_bytes, 0),
            floor=self._disk_rule.floor_bytes(),
            clip_bytes=weights,
            reserve=max(reserve_bytes, 0),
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
        if self._disk_rule.ignore:
            return None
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
        """Wait for stability, then finish under its exact scoped guard."""
        return self._finish_person_locked(person_name, clip_paths)

    def _finish_person_locked(self, person_name: str, clip_paths: Sequence[str]) -> PersonResult:
        """Finish one person's day: heal their Clips and build the day from them.

        This is where the whole ladder lives for one person. Its order is fixed
        and every step is one small method, so a fault is a logged fact and never
        a crash:

        1. a Clip that is still growing is waited for, and a Clip that never
           settles is never healed at all;
        2. the survey takes the ladder's two read-only rungs — R0 on every waiting
           Clip, R1 on every Clip that failed R0 (:meth:`_heal_units`);
        3. the room the repair needs is asked about, once the survey has named the
           damaged Clips (:meth:`_repair_room_problem`), so a refusal here costs
           nothing;
        4. the rungs that write turn the surveyed Clips into units
           (:meth:`_from_survey`);
        5. the day's path follows the number of admitted units, never the number
           of Original Clips: one unit takes the one-Clip path, two or more take
           the merge path, and none settles the day (no day file, every Original
           kept, the person finished);
        6. a built day file is promoted — moved to the top of the Day Folder and
           proved there (:meth:`_promote_day_file`, whose first step refuses the
           person before anything is built when the name is taken), and its
           Originals are recycled only after that proof;
        7. the emptied folder goes to the bin last (:meth:`_dispose_person_folder`),
           after the ladder's own scratch is gone, so a folder that still holds
           anything stays exactly where it is.

        The ladder's own scratch is hard-deleted on the way out whatever the
        ending — a day file, a give-up, a failed step — because it was never a
        record of anything.
        """
        # One pass, enforced rather than assumed: a Person Folder is walked once
        # per run, so nothing can re-enter it and restart a ladder inside a run.
        if person_name in self._people_visited:
            reason = (
                "their folder was already walked once in this run, so it is left "
                "as it is"
            )
            logger.error(f"{person_name}: {reason}.")
            return PersonResult.failed(person_name, reason)
        self._people_visited.add(person_name)
        logger.debug(f"{person_name}: the one pass over their folder begins.")

        pending = [path for path in clip_paths if not self._is_handled(path)]

        if pending and self._input_guard is not None:
            guard_problem = self._guard_recheck("processing")
            if guard_problem is not None:
                self._note_attempts(person_name, pending)
                return PersonResult.failed(
                    person_name, guard_problem, machine_fault=True
                )

        if not pending:
            logger.info(f"{person_name}: every Clip is already in the day note.")
            return PersonResult(
                person=person_name, handled=True
            )

        # P0 runs before anything is built: a day file already at the top of the
        # Day Folder means this person's day is finished (the note's own record
        # decides whether it is), and a file in the way that the note does not
        # name is the one thing that stops the person where they stand. Nothing
        # is read, cut or copied for either answer.
        try:
            closed = self._close_or_block(person_name, pending)
        except ClipUnreadable as error:
            self._note_attempts(person_name, pending)
            return PersonResult.failed(
                person_name, str(error), machine_fault=True
            )
        if closed is not None:
            return closed

        unsettled = [
            path for path in pending if exact_path_key(path) not in self._settled
        ]
        if unsettled:
            outcome = self._wait_until_stable(unsettled)
            if not outcome.stable:
                listing = ", ".join(
                    self._relative(path) for path in outcome.growing
                )
                # A Clip still being written is a machine that has not stopped,
                # not a verdict on anything: the note says the work may be tried
                # again, and no Clip is judged.
                self._note_attempts(person_name, pending)
                return PersonResult.failed(
                    person_name,
                    f"still recording after {int(self._max_wait_seconds)} seconds "
                    f"({listing}); the Clip was not touched",
                    machine_fault=True,
                )

        if self._android_policy() or self._stage_only:
            return self._finish_person_stable(person_name, pending)
        try:
            with self._group_recording_guard(person_name, pending):
                return self._finish_person_stable(person_name, pending)
        except _recording_exclusion().RecordingExclusionUnavailable as error:
            return self._recording_hold_result(
                person_name, "finishing the day", error
            )

    def _finish_person_stable(
        self, person_name: str, pending: Sequence[str]
    ) -> PersonResult:
        """Run the survey, build, promotion and disposition under the guard."""
        scratch: List[str] = []
        promoted: Optional[PromotedDay] = None
        healed: Optional[HealedPerson] = None
        try:
            # The survey is the ladder's read-only opening: R0 on every waiting
            # Clip, R1 on every Clip that failed R0. Nothing is written, so the
            # room a repair needs can be asked about before the first copy exists.
            survey = self._heal_units(person_name, pending)

            room_problem = self._repair_room_problem(person_name, survey)
            if room_problem is not None:
                # A refusal for the repair reserve keeps everything: the survey
                # wrote nothing, so every Original is still exactly where it
                # lies, and the day note is not touched either. The run stops
                # here, as a refusal at the door always does; its own summary
                # says why.
                return PersonResult.failed(
                    person_name, room_problem, refuses_run=True, machine_fault=True
                )

            # The Day Box is fixed now, from the survey alone: before the first
            # Fixed Copy, the first cut piece and the first Built Picture. Every
            # write of this run follows it, and it is never re-decided Clip by
            # Clip.
            day_box, stretched = self._box_and_stretch(survey)
            logger.info(
                f"{person_name}: the day is written in its "
                f"{_box_word(day_box)} box ({day_box.width}x{day_box.height})."
            )

            healed = self._from_survey(
                person_name, survey, scratch, box=day_box, stretched=stretched
            )

            if not healed.units:
                # Every Clip was settled, so no day file can be built. That is
                # not a give-up: there is nothing left to do, so the person's
                # day is finished and every Original stays exactly where it lies.
                return self._settle_day(person_name)

            # The day's material is the ladder's to judge. `refuse-thin` is the
            # old answer (a day keeping less than half its recorded span is not
            # written); the live answer builds it and says how much it keeps, so
            # that judgement lives in one place, :meth:`_coverage_problem`.
            coverage = self._coverage_problem(person_name, healed)
            if coverage is not None:
                logger.error(f"{person_name}: {coverage}.")
                return PersonResult.failed(person_name, coverage)

            if (
                self._android_policy()
                and self.pictureless_day_file == PICTURELESS_SOUND_ONLY
                and self._day_holds_no_picture(healed)
            ):
                built = self._finish_sound_only_day(person_name, healed)
            elif len(healed.units) == 1:
                built = self._finish_single_unit(
                    person_name, healed, healed.units[0]
                )
            else:
                built = self._finish_several_units(person_name, healed)
            if not isinstance(built, (PromotedDay, StagedDay)):
                return built
            promoted = built
        except clip_normalizer.HardwareBindingRefused as error:
            if self._hardware_only:
                target = self._hardware_target
                identity, description, backend, encoder, selector = (
                    _hardware_target_parts(target)
                )
                self._hardware_failures.append(
                    HardwareCommandFailure(
                        encoder_name=encoder,
                        adapter_identity=identity,
                        adapter_description=description,
                        backend=backend,
                        selector=selector,
                        return_code=-1,
                        output=f"hardware binding refused: {error}",
                    )
                )
            self._note_attempts(person_name, pending)
            reason = (
                "hardware-only video encoding was refused before the day could "
                f"be built: {error}"
            )
            logger.error(f"{person_name}: {reason}")
            return PersonResult.failed(
                person_name, reason, machine_fault=True
            )
        except (MutationGuardDenied, HandoffStopRequested):
            # A denied protected write or a stop before new work ends the run
            # without writing attempts or any other verdict into the note.
            raise
        except IndexRebuildToolGone:
            # The tool answered its startup check and cannot be started now. The
            # person's day stops where it is: no day file, no done mark, every
            # Original exactly where it lies. The note says a machine fault
            # stopped the work, so a later run may try again. Every other
            # person's day carries on.
            self._note_attempts(person_name, pending)
            vanished = PersonResult.stopped_by_index_tool(person_name)
            logger.error(
                f"{person_name}: {vanished.stopped}; everything was kept and "
                f"nothing was marked."
            )
            return vanished
        except tool_watchdog.ToolWentSilent:
            # A long tool run stopped writing and was stopped. That is a machine
            # fault, not a verdict on the Clips: the half-written file is already
            # gone, no done mark is written, no verdict about any Clip's bytes is
            # recorded, and a later run may try the whole job again.
            self._note_attempts(person_name, pending)
            silent = PersonResult.stopped_by_silent_tool(person_name)
            logger.error(
                f"{person_name}: {silent.stopped}; everything was kept and "
                f"nothing was marked."
            )
            return silent
        except StagedInputChanged as error:
            self._note_attempts(person_name, pending)
            reason = str(error)
            logger.error(f"{person_name}: {reason}")
            return PersonResult.failed(person_name, reason, machine_fault=True)
        except CorruptSoundClip as error:
            self._note.append_once(
                NoteRecord(
                    NOTE_UNREADABLE,
                    path=error.relative,
                    detail=error.detail,
                )
            )
            reason = (
                f"{error.relative}: {error.detail}; the Original was kept"
            )
            logger.error(f"{person_name}: {reason}.")
            return PersonResult.failed(person_name, reason)
        except RepairUnavailable as error:
            self._note_attempts(person_name, pending)
            reason = str(error)
            logger.error(f"{person_name}: {reason}")
            return PersonResult.failed(person_name, reason, machine_fault=True)
        except LadderExhausted as error:
            # The guard stopped a ladder that would otherwise keep going. That is
            # a fault in this program, not a verdict on the Clips: everything is
            # kept, nothing is marked, and the day is left unfinished.
            self._note_attempts(person_name, pending)
            reason = (
                f"the ladder ran out of steps without deciding one of "
                f"{person_name}'s Clips, so the day was left unfinished"
            )
            logger.error(f"{person_name}: {reason}. {error}.")
            return PersonResult.failed(person_name, reason)
        except PictureRescueFailed as error:
            # The sound was proved real and the Built Picture could not be
            # delivered. A failed write is a machine fault that a retry may fix;
            # a written picture refused by its check, or one whose proof was
            # unavailable, is reported as that refusal without promising a retry
            # will help. In every case the day stops with everything exactly as it
            # was found and no Clip spends one of its attempts.
            spends_attempts = False
            kind = getattr(error, "kind", "refused")
            if kind == "write":
                self._note_attempts(person_name, pending)
                reason = (
                    "the Built Picture a rescued Clip needs could not be written, "
                    f"so {person_name}'s day was left unfinished and everything is "
                    f"where it was: {error}"
                )
                machine_fault = True
            elif kind == "unavailable":
                reason = (
                    "the Built Picture a rescued Clip needs was written, but its "
                    "proof was unavailable, so "
                    f"{person_name}'s day was left unfinished and everything is "
                    f"where it was: {error}"
                )
                machine_fault = False
            else:
                reason = (
                    "the Built Picture a rescued Clip needs was written but "
                    "refused its own check, so "
                    f"{person_name}'s day was left unfinished and everything is "
                    f"where it was: {error}"
                )
                machine_fault = False
            logger.error(f"{person_name}: {reason}.")
            return PersonResult.failed(
                person_name, reason, machine_fault=machine_fault
            )
        except ClipUnreadable as error:
            # A question a verdict depends on was never answered: the tool could
            # not be started, or it died before it read the Clip. That is a
            # machine fault, so nothing is decided and nothing is marked; the
            # note says the Clip may be tried again, and a later run asks the
            # same questions.
            self._note_attempts(person_name, pending)
            reason = str(error)
            logger.error(
                f"{person_name}: {reason}. Everything was kept, nothing was "
                f"marked, and a later run may read it again."
            )
            return PersonResult.failed(
                person_name, reason, machine_fault=True
            )
        finally:
            # The ladder's pieces and re-encodes are scratch: whatever the ending,
            # none of them is left behind, and no Original was ever one of them.
            self._remove_scratch(scratch)

        # P6 is asked last, once the ladder's own scratch is gone, so "the folder
        # holds nothing" is a fact about the folder as a human will find it.
        if promoted is not None:
            if self._stage_only:
                self._staged_result = promoted
                return PersonResult(person=person_name)
            if self._disposition is not None:
                return PersonResult(person=person_name)
            return self._dispose_person_folder(promoted)
        return PersonResult(person=person_name)

    # ------------------------------------------------------------------
    # The day file at the top: P0 to P6
    # ------------------------------------------------------------------
    # A finished day is the day file at the top of its Day Folder, named by the
    # note's own record for it. Getting it there is a fixed order, and every step
    # before the proof trashes nothing:
    #
    #   P0 the free-name check      nothing built while the name is taken
    #   P1 build and verify         under the temporary name, inside the folder
    #   P2 promote                  moved to the top under its real name
    #   P3 prove it at its new home the same check, asked again where it sits
    #   P4 record it                the FIXED or MERGED line, a done mark
    #   P5 recycle the Originals    one by one, each success recorded
    #   P6 dispose of the folder    only when nothing is left inside it

    def _top_level_clip_files(self) -> List[str]:
        """Return every Clip-shaped file directly inside the Day Folder.

        The day note and this program's own scratch are not files a run reasons
        about, so they are skipped here as they are everywhere else. A file that
        fits no Clip shape is nobody's day file and is never returned.
        """
        found: List[str] = []
        try:
            with os.scandir(self._day_folder) as entries:
                for entry in entries:
                    if entry.name == DAY_NOTE_NAME:
                        continue
                    if entry.name.startswith(TEMP_PREFIX):
                        continue
                    if entry.is_file() and is_clip_file_name(entry.name):
                        found.append(entry.path)
        except OSError as error:
            logger.warning(f"The Day Folder could not be read: {error}")
        return found

    def _recorded_day_file_names(self) -> set:
        """Return every finished day the note itself records, as its own name.

        Only the two records a finished day gets count (``FIXED`` for a one-Clip
        day, ``MERGED`` for a several-Clip day), and only when the name is written
        with no folder in front of it: a record naming a file inside a Person
        Folder is not a finished day (3.2). The spelling is exact; separators are
        normalized to forward slashes.
        """
        if self._note is None:
            return set()
        recorded: set = set()
        for kind in (NOTE_FIXED, NOTE_MERGED):
            for record in self._note.records(kind):
                if not record.path:
                    continue
                relative = record.path.replace("\\", "/")
                if "/" not in relative:
                    recorded.add(relative)
        return recorded

    def _named_day_file_for(self, person_name: str) -> Optional[str]:
        """Return the person's day file at the top that the day note names.

        A file merely shaped like a day file is not one until the note's own
        record says so (3.2). So this answer needs both facts: a Clip-shaped file
        at the top with this person's exact Clean Name in it, and a ``FIXED`` or
        ``MERGED`` record whose path is exactly that file's name. A differently
        cased file stays another person's file.
        """
        named = self._recorded_day_file_names()
        for path in self._top_level_clip_files():
            name = parse_clip_name(os.path.basename(path))
            if name is None or name.person != person_name:
                continue
            if (
                self._file_ops is None
                and self._layout_day is not None
                and name.date != self._layout_day
            ):
                continue
            if self._relative(path).replace("\\", "/") in named:
                return path
        return None

    def _recorded_results_for_group(
        self, person_name: str
    ) -> List[str]:
        """Return every recorded top-level result bearing this exact group name."""
        named = self._recorded_day_file_names()
        found: List[str] = []
        for path in self._top_level_clip_files():
            name = parse_clip_name(os.path.basename(path))
            if name is None or name.person != person_name:
                continue
            if (
                self._file_ops is None
                and self._layout_day is not None
                and name.date != self._layout_day
            ):
                continue
            if self._relative(path).replace("\\", "/") in named:
                found.append(path)
        return found

    def _unrecorded_results_for_group(
        self, person_name: str
    ) -> List[str]:
        """Return every unrecorded top-level person-part file for this group."""
        named = self._recorded_day_file_names()
        found: List[str] = []
        for path in self._top_level_clip_files():
            name = parse_clip_name(os.path.basename(path))
            if name is None or not name.person or name.person != person_name:
                continue
            if (
                self._file_ops is None
                and self._layout_day is not None
                and name.date != self._layout_day
            ):
                continue
            if self._relative(path).replace("\\", "/") not in named:
                found.append(path)
        return found

    def _unrecorded_day_file_for(self, person_name: str) -> Optional[str]:
        """Return a person-part file at the top the day note does not name.

        Such a file is one this run did not write, so it is never trusted as a
        finished day and it blocks a second day file for that person (3.4): the
        guard that stops a crash between the move and its record from ever
        producing two day files, and the reason a human must move it away. Only a
        file with this person's exact spelling is that person's file.
        """
        named = self._recorded_day_file_names()
        for path in self._top_level_clip_files():
            name = parse_clip_name(os.path.basename(path))
            if name is None or not name.person or name.person != person_name:
                continue
            if (
                self._file_ops is None
                and self._layout_day is not None
                and name.date != self._layout_day
            ):
                continue
            if self._relative(path).replace("\\", "/") not in named:
                return path
        return None

    def _promoted_day_files_at_top(self) -> List[str]:
        """Return every finished day file sitting at the top, as the note names it.

        The count is read from the folder as it is now, not from the layout the
        run started with, because this run's own promotions belong in its report:
        a day cleaned once says how many day files it put at the top. Both facts
        are needed — a Clip-shaped file at the top and the note's own record for
        it (3.2) — so a file merely shaped like a day file is never counted.
        Names compare exactly.
        """
        named = self._recorded_day_file_names()
        return [
            path
            for path in self._top_level_clip_files()
            if self._relative(path).replace("\\", "/") in named
        ]

    def _say_already_at_the_top(
        self, person_name: str, day_file: str, waiting: Sequence[str] = ()
    ) -> str:
        """Say once that this person's day is already finished, and return it.

        3.4: the day was handed over once. Every Clip still waiting in the folder
        is named as left where it is, so a human reading the note learns why the
        folder was not emptied.
        """
        sentence = DAY_FILE_ALREADY_AT_TOP_SAID.format(
            person=person_name, name=os.path.basename(day_file)
        )
        logger.info(sentence)
        if self._note is not None:
            self._note.append_once(
                NoteRecord(
                    NOTE_PROMOTED, path=self._relative(day_file), detail=sentence
                )
            )
            for path in waiting:
                self._note.append_once(
                    NoteRecord(
                        NOTE_SKIPPED,
                        path=self._relative(path),
                        detail=DAY_FILE_ALREADY_AT_TOP_SHORT,
                    )
                )
        return sentence

    def _close_or_block(
        self, person_name: str, pending: Sequence[str]
    ) -> Optional[PersonResult]:
        """P0: answer "does this person need a day built at all?" before building.

        Two files can stand in the way, and each has one answer:

        * the person's day file is already at the top **and the note names it** —
          the day is finished (a crash between the record and the recycling, or a
          second batch of Clips). The Clips still in the folder are proved against
          that file (:meth:`_finish_leftover_originals`): the ones that add up to
          it are recycled and the emptied folder disposed of; a second batch that
          cannot add up is left where it is and named. Nothing is ever built, and
          the person counts as finished either way.
        * a person-part file is at the top and **the note does not name it** — the
          crash window between the move and its record. The file is proved
          against the Clips still in the folder: its name must be exactly the name
          this day would write, and its picture count, its length and its sound
          end must be the Clips' own (:meth:`_adopt_stray_day_file`). A file that
          passes is adopted — recorded as the day, with the Originals recycled and
          the emptied folder disposed of — and the person counts as finished. A
          file that fails any step is left exactly as found and named, and the run
          states the facts. The other answer of the setting moves the file aside
          as scratch and lets the day be built again from the Originals.

        ``None`` means the name is free and the day may be built.
        """
        named = self._named_day_file_for(person_name)
        if named is not None:
            return self._finish_leftover_originals(person_name, named, pending)

        if not pending:
            return None

        intruder = self._unrecorded_day_file_for(person_name)
        if intruder is None:
            return None

        held_reason = self._held_promotion_reason(person_name, (intruder,))
        if held_reason:
            return self._block_stray_day_file(
                person_name,
                intruder,
                held_reason,
            )
        if self._hardware_only:
            return self._block_stray_day_file(
                person_name,
                intruder,
                "no hardware promotion record explains this final file, so "
                "hardware-only mode holds it without adopting, moving or "
                "overwriting it",
            )

        if self.stray_day_file == STRAY_DAY_FILE_PARK:
            if self._park_stray_day_file(person_name, intruder):
                return None
            reason = (
                self._android_park_problem
                if self._android_policy() and self._android_park_problem
                else "it could not be moved aside as scratch"
            )
            return self._block_stray_day_file(
                person_name,
                intruder,
                reason,
            )
        return self._adopt_stray_day_file(person_name, intruder, pending)

    # ------------------------------------------------------------------
    # D6: Originals left after the record, proved and finished off
    # ------------------------------------------------------------------

    def _merge_leftovers_into_day(
        self, person_name: str, day_file: str, pending: Sequence[str]
    ) -> PersonResult:
        """Merge leftover Clips under the guard for old result and pending inputs."""
        if self._android_policy():
            return self._merge_leftovers_into_day_locked(
                person_name, day_file, pending
            )
        paths = list(pending or ()) + [day_file]
        try:
            with self._group_recording_guard(
                person_name,
                paths,
                extra_folders=self._active_folders(),
            ):
                return self._merge_leftovers_into_day_locked(
                    person_name, day_file, pending
                )
        except _recording_exclusion().RecordingExclusionUnavailable as error:
            return self._recording_hold_result(
                person_name,
                "merging leftover Clips",
                error,
                note_path=self._relative(day_file),
            )

    @_guarded_mutation("disposing leftover Originals")
    def _merge_leftovers_into_day_locked(
        self, person_name: str, day_file: str, pending: Sequence[str]
    ) -> PersonResult:
        """Manual recovery: heal the leftover Clips and merge them with the day.

        This is the explicit ``--merge-leftovers`` path. It lets one already
        finished person have her remaining Clips processed, then joins those
        units with her recorded day file in filename timestamp order into one
        new day file. The old day file is kept untouched until the new file
        passes its final proof, then it is recycled with the leftover Originals
        and its old done mark is removed from the note.
        """
        if not pending:
            return PersonResult(person=person_name)
        try:
            old_name = parse_clip_name(os.path.basename(day_file))
            if old_name is None:
                return PersonResult.failed(
                    person_name,
                    f"the recorded day file \"{os.path.basename(day_file)}\" "
                    "does not have a Clip-shaped name, so it cannot be merged",
                )
            measured_old = self._measured_unit(day_file)
            if (
                measured_old is None
                or getattr(measured_old, "damaged", False)
                or measured_old.pictures <= 0
            ):
                return PersonResult.failed(
                    person_name,
                    f"the recorded day file \"{os.path.basename(day_file)}\" "
                    "could not be read whole, so it was left as it is",
                )
            from . import promotion_record

            try:
                prior_binding = promotion_record.freeze_originals(
                    self._day_folder, [day_file]
                )[0]
            except promotion_record.PromotionRecordError as error:
                return PersonResult.failed(
                    person_name,
                    "the recorded day file could not be bound as the prior "
                    f"result, so nothing was merged: {error}",
                )
            prior_relative = self._relative(day_file).replace("\\", "/")
            prior_note = None
            if self._note is not None:
                for record in self._note.all_records():
                    if (
                        record.kind in (NOTE_FIXED, NOTE_MERGED)
                        and record.path
                        and record.path.replace("\\", "/") == prior_relative
                    ):
                        prior_note = {
                            "kind": record.kind,
                            "path": prior_relative,
                            "detail": record.detail,
                        }
                        break
            merge_roles = {
                "prior_result": prior_binding.to_dict(),
                "prior_note": prior_note,
            }
            old_shape = (
                getattr(measured_old, "frame", None)
                or self._surveyed_shape(day_file)
            )
            survey = self._heal_units(person_name, pending)
            room_problem = self._repair_room_problem(person_name, survey)
            if room_problem is not None:
                return PersonResult.failed(
                    person_name,
                    room_problem,
                    refuses_run=True,
                    machine_fault=True,
                )
            shapes = list(self._counted_shapes(survey))
            if old_shape is not None:
                shapes.append(old_shape)
            box = clip_normalizer.pick_day_box(shapes)
            stretched = box.width != box.height and any(
                shape is not None
                and shape.width * box.height != shape.height * box.width
                for shape in shapes
            )
            logger.info(
                f"{person_name}: the merged day is written in its "
                f"{_box_word(box)} box ({box.width}x{box.height})."
            )
            scratch: List[str] = []
            try:
                healed = self._from_survey(
                    person_name,
                    survey,
                    scratch,
                    box=box,
                    stretched=stretched,
                )
                if not healed.units:
                    # Nothing from the leftovers can enter a day file. The day
                    # itself stays as recorded; settle any Empty verdicts.
                    self._recycle_stale_handled_originals(person_name)
                    return PersonResult(person=person_name)
                old_unit = PreparedClip(
                    path=day_file,
                    name=old_name,
                    facts=self._facts_from_measurement(
                        day_file, measured_old, shape=old_shape
                    ),
                )
                old_clip = HealedClip(
                    relative=self._relative(day_file), units=(old_unit,)
                )
                units = sorted(
                    list(healed.units) + [old_unit],
                    key=lambda unit: clip_moment(unit.name),
                )
                combined = HealedPerson(
                    units=tuple(units),
                    clips=tuple(list(healed.clips) + [old_clip]),
                    box=box,
                    stretched=stretched,
                )
                coverage = self._coverage_problem(person_name, combined)
                if coverage is not None:
                    logger.error(f"{person_name}: {coverage}.")
                    return PersonResult.failed(person_name, coverage)
                final_path = None
                for unit in units:
                    candidate = os.path.join(
                        self._day_folder,
                        day_file_name(person_name, unit.name),
                    )
                    if exact_path_key(candidate) == exact_path_key(day_file):
                        continue
                    final_path = candidate
                    break
                if final_path is None:
                    return PersonResult.failed(
                        person_name,
                        "the recorded day file and every leftover Clip carry the "
                        "same start time, so no distinct merged day file name "
                        "could be chosen",
                    )
                if self._android_policy():
                    outcome = self._finish_several_units(
                        person_name,
                        combined,
                        final_path_override=final_path,
                    )
                else:
                    person_folder = day_folders.person_folder_path(
                        self._day_folder, person_name
                    )
                    if not os.path.isdir(person_folder):
                        person_folder = (
                            os.path.dirname(os.path.abspath(pending[0]))
                            if pending
                            else os.path.dirname(os.path.abspath(day_file))
                        )
                    outcome = self._finish_several_units(
                        person_name,
                        combined,
                        final_path_override=final_path,
                        folder_override=person_folder,
                        merge_roles=merge_roles,
                    )
            finally:
                self._remove_scratch(scratch)
        except (MutationGuardDenied, HandoffStopRequested):
            raise
        except IndexRebuildToolGone:
            return PersonResult.stopped_by_index_tool(person_name)
        except tool_watchdog.ToolWentSilent:
            return PersonResult.stopped_by_silent_tool(person_name)
        except CorruptSoundClip as error:
            self._note.append_once(
                NoteRecord(
                    NOTE_UNREADABLE,
                    path=error.relative,
                    detail=error.detail,
                )
            )
            return PersonResult.failed(
                person_name,
                f"{error.relative}: {error.detail}; the Original was kept",
            )
        except (
            ClipUnreadable,
            RepairUnavailable,
            LadderExhausted,
            PictureRescueFailed,
        ) as error:
            self._note_attempts(person_name, pending)
            return PersonResult.failed(person_name, str(error))

        if not isinstance(outcome, PromotedDay):
            return outcome
        if self._android_policy():
            old_relative = self._relative(day_file)
            if self._note is not None and exact_path_key(
                outcome.day_file
            ) != exact_path_key(day_file):
                self._note.remove_finished_day(old_relative)
        new_name = os.path.basename(outcome.day_file)
        old_basename = os.path.basename(day_file)
        logger.info(
            f"{person_name}: the recorded day file \"{old_basename}\" and "
            f"{len(pending)} leftover "
            f"{'Clip' if len(pending) == 1 else 'Clips'} became one new day "
            f"file \"{new_name}\" in filename timestamp order."
        )
        return self._dispose_person_folder(outcome)

    def _finish_leftover_originals(
        self, person_name: str, day_file: str, pending: Sequence[str]
    ) -> PersonResult:
        """Finish leftover Originals under the exact group's recording guard."""
        if self._android_policy():
            return self._finish_leftover_originals_locked(
                person_name, day_file, pending
            )
        paths = list(pending or ()) + [day_file]
        try:
            with self._group_recording_guard(
                person_name,
                paths,
                extra_folders=self._active_folders(),
            ):
                return self._finish_leftover_originals_locked(
                    person_name, day_file, pending
                )
        except _recording_exclusion().RecordingExclusionUnavailable as error:
            return self._recording_hold_result(
                person_name,
                "finishing leftover Originals",
                error,
                note_path=self._relative(day_file),
            )

    def _finish_leftover_originals_locked(
        self, person_name: str, day_file: str, pending: Sequence[str]
    ) -> PersonResult:
        """Prove the Clips a crash left behind against the recorded day file.

        The note already holds this person's done mark and the day file is at the
        top, so the only work left is the recycling the crash never reached. It is
        done only when the Clips still in the folder add up to that file, by the
        same day-file check every other day file passes
        (:func:`cleanup_checks.prove_day_file`) and with the sides swapped: this
        time the file at the top is the fixed thing and the Clips are measured
        against it. No name is compared — the note's own record already says which
        file is this day's.

        A second batch of Clips cannot add up to a day file that is already
        finished, and neither can a length, sound end or Clip the proof cannot
        read. Any such failure leaves every file exactly as found and names the
        Clips in the note, which is what every earlier release did. The day file
        itself is only ever read: it is never written, moved, renamed or deleted,
        and nothing the proof did not cover is recycled. A Clip the note already
        records as handled (recycled, salvaged, rebuilt or empty) is the one
        exception, because it is a stale copy: it goes back to the bin when the
        recorded day file is safely at the top, even if a new batch has to stay.

        ``report-only`` is the other answer of the setting and skips the proof
        altogether: the day is reported as finished, and nothing is touched.
        """
        if self._android_policy():
            return self._finish_leftover_originals_android(
                person_name, day_file, pending
            )
        if not pending or self.leftover_originals == LEFTOVER_ORIGINALS_REPORT:
            self._say_already_at_the_top(person_name, day_file, pending)
            return PersonResult(person=person_name)

        from . import cleanup_checks

        combined = list(pending)
        if self._defer_folder_closeout:
            claimed_paths = list(
                self._receipt_proven_originals(person_name, day_file).values()
            )
        else:
            claimed_paths = list(
                self._receipt_proven_mismatches(person_name, day_file)
            )
        for claimed in claimed_paths:
            if exact_path_key(claimed) not in {exact_path_key(path) for path in combined}:
                combined.append(claimed)
        for path in combined:
            self._capture_disposition_identity(path)
        expectation = self._day_file_expectation(person_name, combined)
        if not expectation.measured:
            self._say_already_at_the_top(person_name, day_file, pending)
            stubs = self._recyclable_stub_subset(
                expectation.stubs, person_name
            )
            pictureless = self._recyclable_pictureless_subset(
                expectation.pictureless, person_name
            )
            resolved = {
                exact_path_key(path) for path in expectation.stubs
            } | {
                exact_path_key(path) for path in expectation.pictureless
            }
            unresolved = [
                path
                for path in combined
                if exact_path_key(path) not in resolved
            ]
            if not unresolved:
                self._recycle_and_record(tuple(stubs) + tuple(pictureless))
            self._recycle_stale_handled_originals(person_name)
            return PersonResult(person=person_name)

        try:
            proof = cleanup_checks.prove_day_file(
                self._tool_path,
                day_file,
                expectation.pieces,
                self._watch,
                expected_name="",
                merged=expectation.merged,
                # A long day is joined in groups, and each join may add one sound
                # frame. The Clips are the only bound this proof has without the
                # build's own measurements, so the same grouping cap applies.
                groups_joined=self._groups_joined(len(expectation.pieces)),
            )
        except MachineToolFault:
            raise
        except ClipUnreadable:
            self._say_already_at_the_top(person_name, day_file, pending)
            return PersonResult(person=person_name)
        if not proof.passed:
            self._say_already_at_the_top(person_name, day_file, pending)
            self._recycle_stale_handled_originals(person_name)
            return PersonResult(person=person_name)

        logger.info(
            LEFTOVER_ORIGINALS_FINISHED_SAID.format(
                person=person_name,
                count=len(combined),
                files=file_word(len(combined)),
            )
        )
        # The same records a built day writes for material that never reached the
        # day file: an Empty Clip is named once, and a silence fill is declared.
        # Written once, so the crash window's own records are not repeated.
        for relative in expectation.empties:
            self._note.append_once(
                NoteRecord(NOTE_EMPTY, path=relative, detail=EMPTY_CLIP_NOTE)
            )
        for original in expectation.silenced:
            self._note_silence_fill(original)

        pictureless_keys = {
            exact_path_key(path) for path in expectation.pictureless
        }
        disposable: List[str] = []
        for path in combined:
            key = exact_path_key(path)
            if key in pictureless_keys:
                verified = self._recyclable_pictureless_subset((path,), person_name)
                if verified:
                    disposable.extend(verified)
                continue
            if key in self._stub_proofs:
                verified = self._recyclable_stub_subset((path,), person_name)
                if not verified:
                    continue
                disposable.extend(verified)
                continue
            disposable.append(path)
        if not disposable:
            self._say_already_at_the_top(person_name, day_file, pending)
            self._recycle_stale_handled_originals(person_name)
            return PersonResult(person=person_name)
        self._recycle_and_record(
            tuple(disposable) + self._empty_originals_for(person_name)
        )
        self._recycle_stale_handled_originals(person_name)
        promoted = PromotedDay(
            person=person_name,
            person_folder=os.path.dirname(disposable[0]),
            day_file=day_file,
            folders=self._active_folders(os.path.dirname(disposable[0])),
        )
        return self._dispose_person_folder(promoted)

    def _finish_leftover_originals_android(
        self, person_name: str, day_file: str, pending: Sequence[str]
    ) -> PersonResult:
        """Android leftovers: only a receipt can prove which Original to move.

        An imported Windows note or a same-name file never establishes that the
        file present now is the physical Original the note meant.  The ordinary
        receipt reconciliation has already handled every proved receipt-backed
        move before this point, so what remains here is unproved.
        """
        if not pending:
            self._say_already_at_the_top(person_name, day_file)
            return PersonResult(person=person_name)
        if self.leftover_originals == LEFTOVER_ORIGINALS_REPORT:
            self._say_already_at_the_top(person_name, day_file, pending)
            return PersonResult(person=person_name)
        if self._android_keep_originals():
            for path in pending:
                self._record_kept_intentionally(path)
            folder = day_folders.person_folder_path(self._day_folder, person_name)
            if os.path.isdir(folder):
                self._record_kept_intentionally(folder)
            message = (
                f"{person_name}: the Originals left in her folder and the Person "
                "Folder were kept in place on purpose because the cleanup is set "
                "to keep them."
            )
            logger.info(message)
            self._run_messages.append(message)
            return PersonResult(person=person_name)
        name = os.path.basename(day_file)
        reason = (
            f"the note records '{name}' as finished, but the "
            f"{len(pending)} file(s) still in her folder have no private "
            "recovery record proving they are the same physical Originals, so "
            "they were left in place and nothing was replaced; rerun after "
            "resolving them"
        )
        return self._promotion_failed(person_name, reason, self._relative(day_file))

    def _stale_handled_originals(self, person_name: str) -> List[str]:
        """Return Clip files still in her folder that the note already handled.

        Only a file with a Clip-shaped name, physically present in this person's
        folder, and recorded under a kind that means it was meant to leave the
        folder once the day file existed counts. ``LOST`` is never included, and
        the setting's ``report-only`` answer turns this whole path off, so the
        old report-nothing behaviour is restored exactly. A file named by a
        finished day's record (``FIXED`` or ``MERGED``) is never an Original,
        even when an older note also has a ``RECYCLED`` line for the same path:
        older releases built the finished day at the first Clip's own path, so
        that name belongs to the day file and is handled by the old-day-file
        path instead.
        """
        if self.leftover_originals != LEFTOVER_ORIGINALS_FINISH:
            return []
        if self._note is None:
            return []
        handled = {
            record.path.replace("\\", "/")
            for kind in _STALE_HANDLED_KINDS
            for record in self._note.records(kind)
            if record.path
        }
        if not handled:
            return []
        finished = self._finished_day_file_paths()
        folder = day_folders.person_folder_path(self._day_folder, person_name)
        if not os.path.isdir(folder):
            return []
        stale: List[str] = []
        mismatched_handled: List[str] = []
        try:
            with os.scandir(folder) as entries:
                for entry in sorted(entries, key=lambda item: item.name.casefold()):
                    if not entry.is_file() or not is_clip_file_name(entry.name):
                        continue
                    parsed = parse_clip_name(entry.name)
                    relative = self._relative(entry.path).replace("\\", "/")
                    if relative not in handled or relative in finished:
                        continue
                    if parsed is not None and parsed.person and parsed.person != person_name:
                        mismatched_handled.append(entry.path)
                        continue
                    stale.append(entry.path)
        except OSError as error:
            logger.warning(
                f"{person_name}: her folder could not be read for stale "
                f"leftovers ({error}); nothing there was touched."
            )
            return []
        if mismatched_handled:
            named = self._named_day_file_for(person_name)
            receipt_proven = (
                self._receipt_proven_originals(person_name, named)
                if named is not None
                else {}
            )
            for path in mismatched_handled:
                relative = self._relative(path).replace("\\", "/")
                if relative in receipt_proven:
                    stale.append(path)
        if self._defer_folder_closeout and self._active_group_paths:
            seen = {exact_path_key(path) for path in stale}
            for path in self._active_group_paths:
                if exact_path_key(path) in seen:
                    continue
                if not os.path.isfile(path) or not is_clip_file_name(
                    os.path.basename(path)
                ):
                    continue
                relative = self._relative(path).replace("\\", "/")
                if relative in handled and relative not in finished:
                    stale.append(path)
        return sorted(stale, key=lambda path: os.path.basename(path).casefold())

    def _finished_day_file_paths(self) -> set:
        """Return every path the note records as a finished day file."""
        if self._note is None:
            return set()
        return {
            record.path.replace("\\", "/")
            for kind in (NOTE_FIXED, NOTE_MERGED)
            for record in self._note.records(kind)
            if record.path
        }

    def _legacy_records_all(self) -> Tuple[NoteRecord, ...]:
        """Return every old in-folder finished-output record, exact or not."""
        if self._note is None:
            return ()
        found: List[NoteRecord] = []
        for kind in (NOTE_FIXED, NOTE_MERGED):
            for record in self._note.records(kind):
                if not record.path:
                    continue
                relative = record.path.replace("\\", "/")
                parts = relative.split("/")
                if len(parts) != 2 or not is_clip_file_name(parts[1]):
                    continue
                found.append(record)
        return tuple(found)

    def _legacy_day_records(self, person_name: str) -> Tuple[NoteRecord, ...]:
        """Return the old-style finished records for one person's folder.

        Older releases wrote ``FIXED`` / ``MERGED`` with the person's folder in
        front of the file name. Those records are still done marks for a
        finished day; only their place spelling is old. ``report-only`` keeps
        its promise to touch nothing, so it gets no legacy work either.
        """
        if self._note is None:
            return ()
        if self.leftover_originals == LEFTOVER_ORIGINALS_REPORT:
            return ()
        found: List[NoteRecord] = []
        for kind in (NOTE_FIXED, NOTE_MERGED):
            for record in self._note.records(kind):
                if not record.path:
                    continue
                relative = record.path.replace("\\", "/")
                parts = relative.split("/")
                if len(parts) != 2 or parts[0] != person_name:
                    continue
                if not is_clip_file_name(parts[1]):
                    continue
                parsed = parse_clip_name(parts[1])
                if parsed is None or parsed.person != person_name:
                    continue
                found.append(record)
        return tuple(found)

    def _actual_file_in_folder(self, folder: str, name: str) -> Optional[str]:
        """Return *folder*/*name* only when its exact spelling is on disk."""
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    if entry.name == name and entry.is_file():
                        return entry.path
        except OSError:
            return None
        return None

    def _legacy_day_file_for(
        self, person_name: str
    ) -> Optional[Tuple[NoteRecord, str]]:
        """Return one old-style finished day file still inside her folder."""
        folder = day_folders.person_folder_path(self._day_folder, person_name)
        for record in reversed(self._legacy_day_records(person_name)):
            relative = record.path.replace("\\", "/")
            name = relative.split("/", 1)[1]
            path = self._actual_file_in_folder(folder, name)
            if path is not None:
                return record, path
        return None

    def _legacy_day_files_in_folder(self, person_name: str) -> List[str]:
        """Return every old-style finished day file still inside her folder."""
        found: List[str] = []
        seen: set = set()
        folder = day_folders.person_folder_path(self._day_folder, person_name)
        for record in self._legacy_day_records(person_name):
            relative = record.path.replace("\\", "/")
            name = relative.split("/", 1)[1]
            path = self._actual_file_in_folder(folder, name)
            if path is None:
                continue
            key = exact_path_key(path)
            if key in seen:
                continue
            seen.add(key)
            found.append(path)
        return found

    def _recover_legacy_day_file(
        self, person_name: str, legacy: Tuple[NoteRecord, str]
    ) -> PersonResult:
        """Move a legacy in-folder result under scoped recording protection."""
        if self._android_policy():
            return self._recover_legacy_day_file_locked(person_name, legacy)
        _record, source_path = legacy
        try:
            with self._group_recording_guard(
                person_name,
                [source_path],
                extra_folders=self._active_folders(os.path.dirname(source_path)),
            ):
                return self._recover_legacy_day_file_locked(person_name, legacy)
        except _recording_exclusion().RecordingExclusionUnavailable as error:
            return self._recording_hold_result(
                person_name,
                "recovering a legacy day file",
                error,
                note_path=self._relative(source_path),
            )

    @_guarded_mutation("recovering a legacy day file")
    def _recover_legacy_day_file_locked(
        self, person_name: str, legacy: Tuple[NoteRecord, str]
    ) -> PersonResult:
        """Move an older in-folder finished day file to the top and dispose.

        The old record already says the day was finished; the file now has to
        reach the top of the Day Folder, where every finished day lives, and its
        record has to name that place. Nothing is re-encoded or proved again, and
        no Original is touched: older releases had already recycled them. The
        emptied folder follows the file to the bin, exactly as a newly built day
        does.
        """
        _record, source_path = legacy
        target = os.path.join(self._day_folder, os.path.basename(source_path))
        relative_source = self._relative(source_path)
        name = os.path.basename(target)
        if self._android_policy():
            return self._recover_legacy_day_file_android(
                person_name, legacy, target, relative_source, name
            )
        if os.path.lexists(target):
            return self._promotion_failed(
                person_name,
                LEGACY_DAY_FILE_TARGET_TAKEN_SAID.format(name=name),
                relative_source,
            )
        problem = move_into_place(source_path, target, sleep=self._sleep)
        if isinstance(problem, FileExistsError):
            return self._promotion_failed(
                person_name,
                LEGACY_DAY_FILE_TARGET_TAKEN_SAID.format(name=name),
                relative_source,
            )
        if problem is not None:
            return self._promotion_failed(
                person_name,
                LEGACY_DAY_FILE_NOT_MOVED_SAID.format(
                    reason=_one_line(str(problem))
                ),
                relative_source,
            )
        if self._note is not None:
            self._note.relocate_finished_day(
                relative_source, self._relative(target)
            )
        logger.info(
            LEGACY_DAY_FILE_MOVED_SAID.format(person=person_name, name=name)
        )
        promoted = PromotedDay(
            person=person_name,
            person_folder=os.path.dirname(source_path),
            day_file=target,
            folders=self._active_folders(os.path.dirname(source_path)),
        )
        return self._dispose_person_folder(promoted)

    def _recover_legacy_day_file_android(
        self,
        person_name: str,
        legacy,
        target: str,
        relative_source: str,
        name: str,
    ) -> PersonResult:
        """Relocate one unique old in-folder day file only after proof at its new name."""
        record, source_path = legacy
        existing = self._legacy_day_files_in_folder(person_name)
        if len(existing) > 1:
            return self._promotion_failed(
                person_name,
                "more than one older finished day file sits inside her folder, "
                "so it is ambiguous which one is the day; every file was left "
                "exactly as found",
                relative_source,
            )
        if os.path.lexists(target):
            return self._promotion_failed(
                person_name,
                LEGACY_DAY_FILE_TARGET_TAKEN_SAID.format(name=name),
                relative_source,
            )
        source_problem = self._prove_legacy_day_file(record, source_path, name)
        if source_problem is not None:
            return self._promotion_failed(
                person_name,
                f"the older day file inside her folder could not be verified "
                f"under its intended name ({source_problem}), so it was left "
                "where it lies and nothing was replaced",
                relative_source,
            )
        identity = self._identity_of(source_path)
        blocked = self._before_recovery_change(
            "relocating the older finished day file"
        )
        if blocked:
            return PersonResult.failed(person_name, blocked, machine_fault=True)
        try:
            self._move_no_replace(source_path, target)
            if self._input_guard is not None:
                self._input_guard.commit_move(source_path, target)
        except OSError as error:
            return self._promotion_failed(
                person_name,
                LEGACY_DAY_FILE_NOT_MOVED_SAID.format(
                    reason=_one_line(str(error))
                ),
                relative_source,
            )
        try:
            self._sync_file(target)
            self._sync_dir(os.path.dirname(source_path))
            self._sync_dir(self._day_folder)
        except OSError as error:
            rollback = self._rollback_android_relocation(
                target, source_path, identity
            )
            return self._promotion_failed(
                person_name,
                f"the relocated day file could not be made durable "
                f"({_one_line(str(error))})"
                + (
                    "; it was put back where it was"
                    if rollback is None
                    else f"; it could not be put back ({rollback})"
                ),
                relative_source,
            )
        target_problem = self._prove_legacy_day_file(record, target, name)
        if target_problem is not None:
            rollback = self._rollback_android_relocation(
                target, source_path, identity
            )
            return self._promotion_failed(
                person_name,
                f"the older day file did not pass verification at its new name "
                f"({target_problem})"
                + (
                    "; it was put back where it was"
                    if rollback is None
                    else f"; it could not be put back ({rollback})"
                ),
                self._relative(target) if rollback is not None else relative_source,
            )
        if self._note is not None:
            try:
                self._note.relocate_finished_day(
                    relative_source, self._relative(target)
                )
            except Exception as error:
                rollback = self._rollback_android_relocation(
                    target, source_path, identity
                )
                return self._promotion_failed(
                    person_name,
                    f"the day note could not point at the relocated day file "
                    f"({_one_line(str(error))})"
                    + (
                        "; the file was put back where it was"
                        if rollback is None
                        else f"; the file could not be put back ({rollback})"
                    ),
                    relative_source,
                )
        logger.info(
            LEGACY_DAY_FILE_MOVED_SAID.format(person=person_name, name=name)
            + " It was verified under that new name before the note was updated."
        )
        folder = os.path.dirname(source_path)
        folder_sentence = "her folder was left in place"
        if os.path.isdir(folder):
            try:
                with os.scandir(folder) as entries:
                    remaining = list(entries)
            except OSError as error:
                remaining = None
                logger.warning(
                    f"{person_name}: her folder could not be checked for other "
                    f"contents ({_one_line(str(error))}); it was left in place."
                )
            if remaining is not None and remaining:
                folder_sentence = (
                    "her folder still holds other contents, so it was left in place"
                )
            elif remaining is not None:
                staging = self._android_staging_root()
                if staging:
                    from . import termux_imported

                    try:
                        destination = termux_imported.move_empty_folder_to_private_recovery(
                            staging,
                            folder,
                            person_name,
                            os_adapter=self._android_os(),
                        )
                        if self._input_guard is not None:
                            try:
                                self._input_guard.commit_move(folder, destination)
                            except Exception:
                                pass
                    except Exception as error:
                        actual = getattr(error, "destination", "")
                        where = (
                            f"it is in private recovery at '{actual}'"
                            if actual
                            else f"it is still at '{folder}'"
                        )
                        reason = (
                            f"the empty Person Folder '{person_name}' could not be "
                            f"moved to private recovery ({_one_line(str(error))}); "
                            f"{where}"
                        )
                        return self._promotion_failed(
                            person_name, reason, self._relative(target)
                        )
                    folder_sentence = (
                        f"her empty folder moved to private recovery at "
                        f"'{destination}'"
                    )
                else:
                    folder_sentence = (
                        "her empty folder was left in place because no private "
                        "recovery location was available"
                    )
        sentence = (
            f"{person_name}: the finished day file '{name}' is at the top of the "
            f"day folder after verification, and {folder_sentence}."
        )
        logger.info(sentence)
        if self._note is not None:
            self._note.append_once(
                NoteRecord(
                    NOTE_PROMOTED,
                    path=self._relative(target),
                    detail=sentence,
                )
            )
        return PersonResult(person=person_name)

    def _prove_legacy_day_file(
        self, record: NoteRecord, path: str, expected_name: str
    ) -> Optional[str]:
        """Verify an imported old day file as readable and whole under one name."""
        from . import cleanup_checks

        if os.path.basename(path) != expected_name:
            return f'its name is not the intended "{expected_name}"'
        merged = record.kind == NOTE_MERGED
        groups = 1
        if merged:
            match = re.search(r"from\s+(\d+)\s+Clips?", record.detail or "")
            if match:
                try:
                    groups = self._groups_joined(int(match.group(1)))
                except Exception:
                    groups = 1
        try:
            first = cleanup_checks.measure_day_file(
                self._tool_path,
                path,
                self._watch,
                pieces=(),
                groups_joined=groups,
                recorded_seconds=0.0,
                kept_seconds=0.0,
                final_name=path,
                merged=merged,
                shape_reader=self._read_shape,
                sound_reader=self._sound_reader,
            )
            if not first.readable or first.pictures <= 0:
                return "it could not be read as a picture file"
            measured = cleanup_checks.measure_day_file(
                self._tool_path,
                path,
                self._watch,
                pieces=(
                    cleanup_checks.PieceVerdict(pictures=first.pictures),
                ),
                groups_joined=groups,
                recorded_seconds=0.0,
                kept_seconds=0.0,
                final_name=path,
                merged=merged,
                shape_reader=self._read_shape,
                sound_reader=self._sound_reader,
            )
        except MachineToolFault:
            raise
        except ClipUnreadable as error:
            return str(error)
        verdict = cleanup_checks.check_day_file(measured, coverage_floor=0.0)
        if not verdict.passed:
            return verdict.reason
        return None

    def _rollback_android_relocation(
        self, moved_path: str, original_path: str, identity
    ) -> Optional[str]:
        """Put a relocated file back without replacing anything."""
        if not self._same_identity(moved_path, identity):
            return "the moved file is no longer this run's own result"
        if self._file_ops.path_exists(original_path):
            return "the original name is occupied"
        try:
            self._file_ops.rename_noreplace(moved_path, original_path)
            self._sync_dir(os.path.dirname(moved_path))
            self._sync_dir(os.path.dirname(original_path))
            if self._input_guard is not None:
                self._input_guard.commit_move(moved_path, original_path)
        except Exception as error:
            return _one_line(str(error))
        return None

    @_guarded_mutation("recycling legacy day file Originals")
    def _recycle_legacy_day_files(self, person_name: str) -> None:
        """Recycle older finished day files left in her folder beside the day.

        Called only once the finished day file is safely recorded at the top.
        Each old file is recorded as recycled with its own wording; a file the
        bin refuses stays where it is and is named with the reason.
        """
        paths = self._legacy_day_files_in_folder(person_name)
        if not paths:
            return
        for path in paths:
            self._capture_disposition_identity(path)
        recycled, remaining = self._recycle_originals(tuple(paths))
        for relative in recycled:
            logger.info(
                LEGACY_DAY_FILE_RECYCLED_SAID.format(
                    person=person_name, name=os.path.basename(relative)
                )
            )
            if self._note is not None:
                self._note.append_once(
                    NoteRecord(
                        NOTE_RECYCLED,
                        path=relative,
                        detail=LEGACY_DAY_FILE_RECYCLED_DETAIL,
                    )
                )
        for relative, error in remaining:
            logger.warning(
                LEGACY_DAY_FILE_STUCK_SAID.format(
                    person=person_name, relative=relative, error=error
                )
            )
            if self._note is not None:
                self._note.append_once(
                    NoteRecord(
                        NOTE_SKIPPED,
                        path=relative,
                        detail=(
                            f"it could not be moved to the recycle bin ({error}), "
                            f"so it is still on disk"
                        ),
                    )
                )

    @_guarded_mutation("recycling stale handled Originals")
    def _recycle_stale_handled_originals(self, person_name: str) -> None:
        """Clear stale handled Originals only with independent disposal proof.

        The day file is already recorded at the top, and an old note record says
        these paths were handled before. That old record alone never authorizes
        removing a file that is physically present now: a same-path replacement
        is not proved to be the same Original. Only a valid operator-supplied
        Recovery Record naming that exact Original (with matching physical
        identity and content hash) allows the move. Everything else stays in
        place and is reported against the finished output.
        """
        stale = self._stale_handled_originals(person_name)
        if not stale:
            return
        named = self._named_day_file_for(person_name)
        proven_values = (
            self._receipt_proven_originals(person_name, named).values()
            if named is not None
            else ()
        )
        allowed = {exact_path_key(path) for path in proven_values}
        for path in stale:
            if exact_path_key(path) in allowed:
                self._capture_disposition_identity(path)
        for path in stale:
            relative = self._relative(path).replace("\\", "/")
            if exact_path_key(path) not in allowed:
                self._report_held_original(
                    person_name, path, STALE_ORIGINAL_HELD_DETAIL
                )
                continue
            problem = self._disposition_problem(path)
            if problem is not None:
                self._report_held_original(person_name, path, problem)
                continue
            try:
                self._recycle(path)
            except Exception as error:
                error_text = _one_line(str(error))
                logger.warning(
                    f"{person_name}: '{relative}' was already recorded as "
                    f"handled, but it could not be moved to the recycle bin "
                    f"({error_text}), so it is still on disk."
                )
                if self._note is not None:
                    self._note.append_once(
                        NoteRecord(
                            NOTE_SKIPPED,
                            path=relative,
                            detail=(
                                f"it could not be moved to the recycle bin "
                                f"({error_text}), so it is still on disk"
                            ),
                        )
                    )
                continue
            logger.info(
                STALE_ORIGINAL_RECYCLED_SAID.format(
                    person=person_name, name=os.path.basename(relative)
                )
            )
            if self._note is not None:
                self._note.append_once(
                    NoteRecord(
                        NOTE_RECYCLED,
                        path=relative,
                        detail=STALE_ORIGINAL_RECYCLED_DETAIL,
                    )
                )
            if self._defer_folder_closeout:
                self._note_affected_folder(os.path.dirname(path))

    def _finish_stale_handled_originals(
        self, person_name: str, day_file: str
    ) -> PersonResult:
        """Clear stale handled Originals under the exact group's guard."""
        if self._android_policy():
            return self._finish_stale_handled_originals_locked(
                person_name, day_file
            )
        try:
            with self._group_recording_guard(
                person_name,
                [day_file],
                extra_folders=self._active_folders(),
            ):
                return self._finish_stale_handled_originals_locked(
                    person_name, day_file
                )
        except _recording_exclusion().RecordingExclusionUnavailable as error:
            return self._recording_hold_result(
                person_name,
                "finishing handled Originals",
                error,
                note_path=self._relative(day_file),
            )

    @_guarded_mutation("finishing handled Originals")
    def _finish_stale_handled_originals_locked(
        self, person_name: str, day_file: str
    ) -> PersonResult:
        """Clear a finished person's stale leftovers and dispose of the folder."""
        if self._android_policy():
            legacy_files = self._legacy_day_files_in_folder(person_name)
            if legacy_files:
                relative = self._relative(legacy_files[0])
                return self._promotion_failed(
                    person_name,
                    f"the older day file '{relative}' is still inside her folder "
                    f"beside the recorded day file '{os.path.basename(day_file)}'; "
                    "both were left exactly as found and nothing was replaced",
                    relative,
                )
            stale = self._stale_handled_originals(person_name)
            if stale:
                relative = self._relative(stale[0])
                return self._promotion_failed(
                    person_name,
                    f"the note says '{relative}' was handled, but it is present "
                    "again and there is no private recovery record proving it is "
                    "the same physical file; it was left in place and nothing "
                    "was replaced",
                    relative,
                )
            self._say_already_at_the_top(person_name, day_file)
            return PersonResult(person=person_name)
        self._recycle_stale_handled_originals(person_name)
        folder = day_folders.person_folder_path(self._day_folder, person_name)
        promoted = PromotedDay(
            person=person_name,
            person_folder=folder,
            day_file=day_file,
            folders=self._active_folders(folder),
        )
        return self._dispose_person_folder(promoted)

    # ------------------------------------------------------------------
    # D5: a day file at the top the note does not name, proved and adopted
    # ------------------------------------------------------------------

    def _adopt_stray_day_file(
        self, person_name: str, stray: str, pending: Sequence[str]
    ) -> PersonResult:
        """Adopt an unrecorded day file only under scoped writer protection."""
        if self._android_policy():
            return self._adopt_stray_day_file_locked(
                person_name, stray, pending
            )
        try:
            with self._group_recording_guard(
                person_name,
                list(pending or ()) + [stray],
                extra_folders=self._active_folders(),
            ):
                return self._adopt_stray_day_file_locked(
                    person_name, stray, pending
                )
        except _recording_exclusion().RecordingExclusionUnavailable as error:
            return self._recording_hold_result(
                person_name,
                "adopting an unrecorded day file",
                error,
                note_path=self._relative(stray),
            )

    @_guarded_mutation("adopting an unrecorded day file")
    def _adopt_stray_day_file_locked(
        self, person_name: str, stray: str, pending: Sequence[str]
    ) -> PersonResult:
        """Prove the file at the top, and adopt it only when every step agrees.

        The name is answered first, as the cheapest fact and the one that makes a
        second truth impossible: a file whose own clock is not the clock this day
        would write is not this day's file, and it is left exactly as it is. Only
        then are the Clips measured, and the file is judged by the one day-file
        check every other day file passes (:func:`cleanup_checks.prove_day_file`),
        against the same sum the build would have written.

        Adoption writes the note's done mark for the file where it sits, names any
        Empty Clip whose Original is about to go, declares a silence fill the day
        had to make, recycles the Originals one by one, and disposes of the
        emptied folder. The file itself is never moved, deleted or renamed.
        """
        from . import cleanup_checks

        found = os.path.basename(stray)
        for path in pending:
            self._capture_disposition_identity(path)
        plausible = {
            day_file_name(person_name, name)
            for name in (
                parse_clip_name(os.path.basename(path)) for path in pending
            )
            if name is not None
        }
        if found not in plausible:
            return self._block_stray_day_file(
                person_name,
                stray,
                "its name is not a name any of her Clips would give this day",
            )

        expectation = self._day_file_expectation(person_name, pending)
        if not expectation.measured:
            return self._block_stray_day_file(
                person_name,
                stray,
                expectation.problem or "her Clips do not add up to a day file",
            )
        # The name the build really writes is its first unit's, so an Empty Clip
        # at the front can never have given the day its name. The cheap answer
        # above only proved the name fits some Clip; this is the exact rule.
        if found != expectation.name:
            return self._block_stray_day_file(
                person_name,
                stray,
                f'its name is not the name this day would write, '
                f'"{expectation.name}"',
            )

        try:
            proof = cleanup_checks.prove_day_file(
                self._tool_path,
                stray,
                expectation.pieces,
                self._watch,
                expected_name=expectation.name,
                merged=expectation.merged,
                # A long day is joined in groups, and each join may add one sound
                # frame. The Clips are the only bound this proof has without the
                # build's own measurements, so the same grouping cap applies.
                groups_joined=self._groups_joined(len(expectation.pieces)),
                # Windows adoption of an unrecorded output must repeat exact D4
                # at the file's final name in addition to the full name/count
                # proof, and a single-Clip re-timed output must supply the
                # admitted input's independent counts/coverage. Android keeps
                # its existing receipt-backed contract.
                require_exact=not self._android_policy(),
                admitted=expectation.admitted_exact,
            )
        except MachineToolFault:
            raise
        except ClipUnreadable as error:
            return self._block_stray_day_file(person_name, stray, str(error))
        if not proof.passed:
            return self._block_stray_day_file(person_name, stray, proof.reason)

        self._note_stray_day(person_name, expectation, stray)
        if self._android_policy():
            message = (
                f"{person_name}: the untracked day file "
                f"\"{os.path.basename(stray)}\" matches her Clips by name, "
                "picture count, length and sound, so it was adopted as her day; "
                "the Originals stay in place because that match does not prove "
                "which physical Clips built it."
            )
            logger.info(message)
            self._run_messages.append(message)
            for path in pending:
                self._record_kept_intentionally(
                    path, ADOPTED_ORIGINALS_KEPT_DETAIL
                )
            folder = os.path.dirname(pending[0])
            if os.path.isdir(folder):
                self._record_kept_intentionally(
                    folder, ADOPTED_ORIGINALS_KEPT_DETAIL
                )
            return PersonResult(person=person_name)
        pictureless_keys = {
            exact_path_key(path) for path in expectation.pictureless
        }
        disposable: List[str] = []
        for path in pending:
            key = exact_path_key(path)
            if key in pictureless_keys:
                verified = self._recyclable_pictureless_subset((path,), person_name)
                if verified:
                    disposable.extend(verified)
                continue
            if key in self._stub_proofs:
                verified = self._recyclable_stub_subset((path,), person_name)
                if not verified:
                    continue
                disposable.extend(verified)
                continue
            disposable.append(path)
        self._recycle_and_record(
            tuple(disposable) + self._empty_originals_for(person_name)
        )
        self._recycle_stale_handled_originals(person_name)
        anchor = disposable[0] if disposable else pending[0]
        promoted = PromotedDay(
            person=person_name,
            person_folder=os.path.dirname(anchor),
            day_file=stray,
            folders=self._active_folders(os.path.dirname(anchor)),
        )
        return self._dispose_person_folder(promoted)

    def _note_stray_day(
        self, person_name: str, expectation: "DayFileExpectation", stray: str
    ) -> None:
        """Write the records an adopted day file earns, and say what happened.

        The done mark is the same two kinds a built day writes: ``FIXED`` for a
        single-Clip day and ``MERGED`` for a several-Clip one. The detail says the
        file was already at the top, because that is what a human reading the note
        needs to know about how the day was recorded.
        """
        logger.info(
            DAY_FILE_ADOPTED_SAID.format(
                person=person_name, name=os.path.basename(stray)
            )
        )
        single = expectation.contributing == 1
        kind = NOTE_FIXED if single else NOTE_MERGED
        unit_word = (
            "single-clip"
            if single
            else f"from {expectation.contributing} Clips"
        )
        detail = (
            f"{unit_word}, {expectation.seconds:.1f} seconds, adopted at the top "
            f"of the day folder"
        )
        self._note.append(NoteRecord(kind, path=self._relative(stray), detail=detail))
        for relative in expectation.empties:
            self._note.append_once(
                NoteRecord(NOTE_EMPTY, path=relative, detail=EMPTY_CLIP_NOTE)
            )
        for original in expectation.silenced:
            self._note_silence_fill(original)

    def _day_file_expectation(
        self, person_name: str, clip_paths: Sequence[str]
    ) -> "DayFileExpectation":
        """Measure the Clips into the sum a day file would have to hold.

        This is the build's own accounting, asked without building: one piece per
        Clip that really goes into the day, its count through the day's own
        conversion, an Empty Clip left out (it yields no unit), and a Clip that
        held no picture at all counted as the black picture the day carries in
        its place, at the sound's own length (the picture rescue).

        The name comes from the same rule the build uses: the day is named after
        its **first unit**, so it is the first Clip that really contributes one,
        in recording order — an Empty Clip yields no unit and so can never name
        the day.

        A Clip that is damaged, or whose sound bytes are garbage, stops the sum:
        such a Clip's day is built from salvaged pieces or not at all, and their
        counts are never the Clip's own. Nothing is guessed — the file at the top
        is then left exactly as found. A question the tool could not answer is
        the same: no sum is invented from a reading nobody took.
        """
        from . import cleanup_checks

        ordered = sorted(clip_paths, key=self._clip_order_key)
        pieces: List[object] = []
        silenced: List[str] = []
        empties: List[str] = []
        stub_paths: List[str] = []
        pictureless_paths: List[str] = []
        contributing = 0
        admitted_exact = None
        wanted = ""

        try:
            for path in ordered:
                file_name = os.path.basename(path)
                relative = self._relative(path)
                if not self._android_policy():
                    proof = self._stub_proofs.get(exact_path_key(path))
                    if proof is None:
                        proof = self._prove_stub(path, relative)
                        if proof is not None:
                            self._remember_stub_proof(proof)
                    if proof is not None:
                        stub_paths.append(path)
                        continue
                measured = self._measured_unit(path)

                if measured is not None and measured.damaged:
                    return DayFileExpectation(
                        name=wanted,
                        problem=f'"{file_name}" could not be read whole in her folder',
                    )
                if self._is_empty_clip(path, measured):
                    empties.append(relative)
                    continue
                if measured is not None and measured.pictures > 0:
                    if measured.sound == cleanup_checks.SOUND_BROKEN:
                        return DayFileExpectation(
                            name=wanted,
                            problem=f'"{file_name}" has sound that could not be decoded',
                        )
                    pieces.append(
                        cleanup_checks.PieceVerdict(pictures=measured.pictures)
                    )
                    if admitted_exact is None:
                        admitted_exact = cleanup_checks.AdmittedExactBasis(
                            native_count=measured.native_pictures,
                            converted_count=(
                                measured.pictures
                                if measured.picture_count_proved
                                else None
                            ),
                            converted_count_proved=measured.picture_count_proved,
                            coverage_seconds=measured.recording_seconds,
                        )
                else:
                    # No picture read at all. A picture stream that is there is
                    # damage; a Clip with no picture stream and real sound is the
                    # picture rescue, and the day carries a black picture of that
                    # sound's length.
                    kinds = self._stream_kinds(path)
                    if kinds is None:
                        return DayFileExpectation(
                            name=wanted,
                            problem=(
                                f'"{file_name}" could not say what streams it '
                                f"holds in her folder"
                            ),
                        )
                    if "Video" in kinds:
                        return DayFileExpectation(
                            name=wanted,
                            problem=f'"{file_name}" could not be read whole in her folder',
                        )
                    if not self._android_policy():
                        # Windows picture-first: no recoverable picture with real
                        # sound/other payload is omitted and retained, never
                        # counted as a black picture. Unknown payload blocks the
                        # expectation rather than being guessed.
                        if self._windows_pictureless_state(
                            path, relative, kinds
                        ):
                            pictureless_paths.append(path)
                            continue
                        return DayFileExpectation(
                            name=wanted,
                            problem=(
                                f'"{file_name}" could not be read whole in her '
                                f"folder"
                            ),
                            stubs=tuple(stub_paths),
                            pictureless=tuple(pictureless_paths),
                        )
                    reading = self._sound_reading(path)
                    if reading is None:
                        return DayFileExpectation(
                            name=wanted,
                            problem=f'"{file_name}" could not be read in her folder',
                        )
                    if not reading.usable:
                        return DayFileExpectation(
                            name=wanted,
                            problem=(
                                f'"{file_name}" holds nothing a picture could be '
                                f"built from"
                            ),
                        )
                    reached = int(
                        round(reading.seconds * clip_normalizer.TARGET_FRAME_RATE)
                    )
                    if reached <= 0:
                        return DayFileExpectation(
                            name=wanted,
                            problem=(
                                f'"{file_name}" holds nothing a picture could be '
                                f"built from"
                            ),
                        )
                    pieces.append(cleanup_checks.PieceVerdict(pictures=reached))

                contributing += 1
                if not wanted:
                    wanted = day_file_name(
                        person_name, parse_clip_name(file_name)
                    )
                if measured is not None and measured.sound == cleanup_checks.SOUND_ABSENT:
                    silenced.append(path)
        except MachineToolFault:
            raise
        except ClipUnreadable as error:
            return DayFileExpectation(name=wanted, problem=str(error))

        if not pieces:
            return DayFileExpectation(
                name=wanted,
                problem=(
                    "her Clips hold nothing that was ever recorded, so no day "
                    "file could have been built from them"
                ),
                stubs=tuple(stub_paths),
                pictureless=tuple(pictureless_paths),
            )
        return DayFileExpectation(
            name=wanted,
            pieces=tuple(pieces),
            contributing=contributing,
            silenced=tuple(silenced),
            empties=tuple(empties),
            admitted_exact=admitted_exact,
            stubs=tuple(stub_paths),
            pictureless=tuple(pictureless_paths),
        )

    def _park_stray_day_file(self, person_name: str, stray: str) -> bool:
        """Move an unrecorded file aside only under its scoped guard."""
        if self._android_policy():
            return self._park_stray_day_file_locked(person_name, stray)
        try:
            with self._group_recording_guard(
                person_name,
                [stray],
                extra_folders=self._active_folders(os.path.dirname(stray)),
            ):
                return self._park_stray_day_file_locked(person_name, stray)
        except _recording_exclusion().RecordingExclusionUnavailable as error:
            reason = self._recording_hold_result(
                person_name, "parking an unrecorded day file", error
            ).reason
            logger.error(f"{person_name}: {reason}")
            return False

    @_guarded_mutation("parking an unrecorded day file")
    def _park_stray_day_file_locked(self, person_name: str, stray: str) -> bool:
        """Move the unrecorded file aside as scratch, so the day can be rebuilt.

        The other answer of the setting. The file is renamed under the cleanup's
        own temporary prefix at the top of the Day Folder, which is where this
        program's scratch already lives and where a later run sweeps it; the name
        it held is free again, so the day is built from the Originals exactly as
        it would have been. ``False`` means the rename was refused and the person
        must be left as found.
        """
        if self._android_policy():
            return self._park_stray_day_file_android(person_name, stray)
        parked = os.path.join(
            self._day_folder, TEMP_PREFIX + os.path.basename(stray)
        )
        self._register_owned_scratch(parked)
        problem = move_into_place(stray, parked, sleep=self._sleep)
        if problem is not None:
            logger.error(
                f'{person_name}: the file "{os.path.basename(stray)}" could not '
                f"be moved aside ({_one_line(str(problem))})."
            )
            return False
        logger.info(
            DAY_FILE_PARKED_SAID.format(
                person=person_name, name=os.path.basename(stray)
            )
        )
        return True

    def _park_stray_day_file_android(self, person_name: str, stray: str) -> bool:
        """Move an untracked result into private recovery without replacement."""
        self._android_park_problem = ""
        name = os.path.basename(stray)
        staging = self._android_staging_root()
        if not staging:
            self._android_park_problem = (
                "no private recovery location is available for it"
            )
            logger.error(
                f'{person_name}: the file "{name}" could not be moved to private '
                "recovery because no private recovery location is available."
            )
            return False
        from . import termux_imported

        blocked = self._before_recovery_change("moving the untracked Day File")
        if blocked:
            self._android_park_problem = blocked
            return False
        try:
            destination = termux_imported.move_file_to_private_recovery(
                staging,
                stray,
                name,
                os_adapter=self._android_os(),
            )
        except Exception as error:
            actual = getattr(error, "destination", "")
            if actual:
                detail = (
                    f"it moved to private recovery at '{actual}' but the move "
                    f"could not be confirmed ({_one_line(str(error))})"
                )
            else:
                detail = (
                    "it could not be moved to private recovery "
                    f"({_one_line(str(error))})"
                )
            self._android_park_problem = detail
            logger.error(
                f'{person_name}: the file "{name}" at the top of the day folder '
                f"was left where it is: {detail}."
            )
            return False
        if self._input_guard is not None:
            try:
                self._input_guard.commit_move(stray, destination)
            except Exception:
                pass
        message = (
            f'{person_name}: the file "{name}" at the top of the day folder is '
            "not in the day note, so it was moved to private recovery at "
            f"'{destination}' without replacement and her day is built again "
            "from her Clips."
        )
        logger.info(message)
        self._run_messages.append(message)
        return True

    def _block_stray_day_file(
        self, person_name: str, stray: str, reason: str
    ) -> PersonResult:
        """Leave the file exactly as found and say the two facts that explain it."""
        sentence = DAY_FILE_BLOCKED_SAID.format(
            person=person_name,
            name=os.path.basename(stray),
            reason=reason,
        )
        return self._promotion_failed(
            person_name, sentence, self._relative(stray)
        )

    @staticmethod
    def _clip_order_key(path: str):
        """Return the moment a Clip's name says it started, for the day's order."""
        name = parse_clip_name(os.path.basename(path))
        if name is None:
            return datetime.datetime.max
        return clip_moment(name)

    def _scratch_prefix(self) -> str:
        """Return the owned-scratch name prefix for this attempt.

        Ordinary and Android runs keep the historical prefix byte for byte.
        Hardware-only workers add their unique run/group/attempt token so two
        attempts can never collide on one scratch name.
        """
        if self._hardware_only or self._stage_only:
            return f"{TEMP_PREFIX}{self._run_token}-"
        return TEMP_PREFIX

    def _day_temporary_path(self, folder: str, final_path: str) -> str:
        """Return the day file's temporary path, unique to this run.

        The name keeps the scratch prefix, so a crashed run's file is still
        recognised and swept as this program's own leftover, and it names the
        real day file inside it, so a human looking at the folder knows which
        file is being built. The run token in front is what keeps two runs
        apart: an older run's stuck tool cannot be holding this run's name.
        """
        temporary = os.path.join(
            folder,
            f"{TEMP_PREFIX}{self._run_token}-{os.path.basename(final_path)}",
        )
        self._register_owned_scratch(temporary)
        return temporary

    def _owned_scratch_file(self, folder: str, name: str) -> str:
        """Place one named scratch artifact beside its logical folder.

        Ordinary, Android and hardware-only runs keep the historical location
        byte for byte. Independent Clip/Unit staging overrides this seam so its
        corrections also land inside the attempt's private neutral scratch.
        """
        return os.path.join(folder, name)

    @_guarded_mutation("publishing a day file or disposing Originals")
    def _promote_day_file(
        self,
        person_name: str,
        healed: HealedPerson,
        temporary_path: str,
        final_path: str,
        record_kind: str,
        record_detail: str,
        prove: Callable[[str], Optional[str]],
        silenced: Sequence[str] = (),
        built_pictures: bool = True,
        proof: Optional[dict] = None,
    ) -> Union[PromotedDay, PersonResult]:
        """Publish a finished day file; hardware-only output binds a record first."""
        if self._stage_only:
            return self._stage_day(
                person_name,
                healed,
                temporary_path,
                final_path,
                record_kind,
                record_detail,
                prove,
                silenced,
                built_pictures,
                proof=proof,
            )
        if not self._hardware_only:
            return self._promote_day_file_ordinary(
                person_name,
                healed,
                temporary_path,
                final_path,
                record_kind,
                record_detail,
                prove,
                silenced,
                built_pictures,
            )
        return self._promote_day_file_with_record(
            person_name,
            healed,
            temporary_path,
            final_path,
            record_kind,
            record_detail,
            prove,
            silenced,
            built_pictures,
            proof=proof,
        )

    def _stage_day(
        self,
        person_name: str,
        healed: HealedPerson,
        temporary_path: str,
        final_path: str,
        record_kind: str,
        record_detail: str,
        prove: Callable[[str], Optional[str]],
        silenced: Sequence[str] = (),
        built_pictures: bool = True,
        proof: Optional[dict] = None,
    ) -> StagedDay:
        """Keep a proved day file staged; the coordinator owns publication."""
        authorized: List[str] = []
        seen = set()
        for path in (
            list(healed.originals)
            + list(self._empty_originals_for(person_name))
            + list(self._verified_stub_paths(person_name))
            + list(self._verified_pictureless_paths(person_name))
        ):
            if not os.path.isfile(path):
                continue
            key = exact_path_key(path)
            if key in seen:
                continue
            seen.add(key)
            authorized.append(path)
        auxiliary: List[Tuple[str, str, str]] = [
            (NOTE_SILENCE, self._relative(original), SILENCE_FILL_NOTE)
            for original in silenced
        ]
        if built_pictures:
            auxiliary.extend(
                (NOTE_BLACK, clip.relative, BLACK_PICTURE_NOTE)
                for clip in healed.clips
                if clip.picture_built
            )
        return StagedDay(
            person=person_name,
            staged_path=temporary_path,
            final_path=final_path,
            record_kind=record_kind,
            record_detail=record_detail,
            healed=healed,
            prove_final=prove,
            silenced=tuple(silenced),
            built_pictures=bool(built_pictures),
            auxiliary_records=tuple(auxiliary),
            authorized_originals=tuple(authorized),
            folder=os.path.dirname(temporary_path),
            proof=proof,
        )

    @staticmethod
    def _proof_accounting_dict(accounting) -> dict:
        if accounting is None:
            return {
                "recorded_seconds": 0.0,
                "kept_seconds": 0.0,
                "missing_seconds": 0.0,
                "dead_tail_seconds": 0.0,
                "sound_only_seconds": 0.0,
                "source_time_problem": "",
                "rounding_slack_seconds": "0",
            }
        return {
            "recorded_seconds": float(getattr(accounting, "recorded_seconds", 0.0)),
            "kept_seconds": float(getattr(accounting, "kept_seconds", 0.0)),
            "missing_seconds": float(getattr(accounting, "missing_seconds", 0.0)),
            "dead_tail_seconds": float(
                getattr(accounting, "dead_tail_seconds", 0.0)
            ),
            "sound_only_seconds": float(
                getattr(accounting, "sound_only_seconds", 0.0)
            ),
            "source_time_problem": str(
                getattr(accounting, "source_time_problem", "")
            ),
            "rounding_slack_seconds": str(
                getattr(accounting, "rounding_slack_seconds", 0)
            ),
        }

    @staticmethod
    def _proof_box_facts(day_box) -> Optional[List[int]]:
        if day_box is None:
            return None
        return [int(day_box.width), int(day_box.height)]

    def _single_proof_facts(
        self,
        healed: HealedPerson,
        unit: PreparedClip,
        day_box,
        facts,
        accounting,
        *,
        exact_required: bool,
        exact_route: str,
        silenced: Sequence[str],
        copied_picture: bool,
    ) -> dict:
        from . import promotion_record

        original_relative = self._relative(unit.original)
        sound_state = (
            "broken"
            if facts.sound_decode_failed
            else ("kept" if facts.has_usable_sound else "absent")
        )
        return {
            "rule_version": promotion_record.PROOF_RULE_VERSION,
            "route": "FIXED",
            "clip_order": [original_relative],
            "unit_order": [
                {
                    "index": 0,
                    "original": original_relative,
                    "kind": "piece" if unit.piece else "clip",
                    "pictures": int(facts.picture_count),
                    "native_pictures": int(facts.frame_count),
                    "timing_seconds": float(facts.seconds),
                    "converted_count_proved": bool(facts.converted_count_proved),
                    "sound": sound_state,
                }
            ],
            "pieces": [
                {"pictures": int(facts.picture_count), "passed": True}
            ],
            "observed_sources": [
                {
                    "relative_path": original_relative,
                    "pictures": int(facts.picture_count),
                    "native_pictures": int(facts.frame_count),
                    "converted_count_proved": bool(
                        facts.converted_count_proved
                    ),
                    "timing_seconds": float(facts.seconds),
                    "presented_seconds": (
                        float(facts.presented_seconds)
                        if facts.presented_seconds is not None
                        else None
                    ),
                    "sound": sound_state,
                }
            ],
            "admitted_coverage": {
                "native_count": int(facts.frame_count),
                "converted_count": (
                    int(facts.converted_frames)
                    if facts.converted_frames is not None
                    else None
                ),
                "converted_count_proved": bool(facts.converted_count_proved),
                "coverage_seconds": float(facts.seconds),
            },
            "picture_timing": {
                "copied": bool(copied_picture),
                "day_box": self._proof_box_facts(day_box),
            },
            "sound_end_facts": {
                "silenced": [self._relative(path) for path in silenced],
                "has_usable_sound": bool(facts.has_usable_sound),
                "sound": sound_state,
            },
            "exact_checks": {
                "required": bool(exact_required),
                "route": str(exact_route or ""),
            },
            "day_box": self._proof_box_facts(day_box),
            "join_partition": [[0]],
            "groups_joined": 1,
            "accounting": self._proof_accounting_dict(accounting),
        }

    def _merge_proof_facts(
        self,
        healed: HealedPerson,
        batch: "CopyBatch",
        groups: Sequence[Sequence[str]],
        day_box,
        accounting,
        *,
        exact_required: bool,
        exact_route: str,
        silenced: Sequence[str],
    ) -> dict:
        from . import promotion_record

        copy_index = {
            os.path.abspath(path): index
            for index, path in enumerate(batch.copies)
        }
        partition: List[List[int]] = []
        for group in groups:
            indexes = []
            for path in group:
                index = copy_index.get(os.path.abspath(path))
                if index is None:
                    raise promotion_record.PromotionRecordError(
                        "the recorded join group names a copy that is not one "
                        "of the sealed Units"
                    )
                indexes.append(int(index))
            partition.append(indexes)
        # Never guess a replacement partition: a group that cannot be mapped
        # to the sealed copies exactly holds publication and every Original.
        if (
            len(partition) != len(groups)
            or any(not group for group in partition)
            or [value for group in partition for value in group]
            != list(range(len(batch.measurements)))
        ):
            raise promotion_record.PromotionRecordError(
                "the recorded join partition does not cover the sealed Units "
                "in order"
            )
        unit_order = []
        observed = []
        for index, (measure, unit) in enumerate(
            zip(batch.measurements, batch.survivors)
        ):
            original_relative = self._relative(unit.original)
            copy = getattr(measure, "copy", None)
            unit_order.append(
                {
                    "index": index,
                    "original": original_relative,
                    "kind": "piece" if unit.piece else "clip",
                    "pictures": int(measure.pictures),
                    "native_pictures": int(
                        unit.facts.frame_count
                    ),
                    "timing_seconds": float(getattr(copy, "recording_seconds", 0.0)),
                    "sound": str(getattr(copy, "sound", "kept")),
                }
            )
            observed.append(
                {
                    "relative_path": original_relative,
                    "pictures": int(measure.pictures),
                    "source_pictures": int(unit.facts.picture_count),
                    "source_native_pictures": int(unit.facts.frame_count),
                    "timing_seconds": float(getattr(copy, "recording_seconds", 0.0)),
                    "sound": str(getattr(copy, "sound", "kept")),
                }
            )
        clip_order = [
            self._relative(unit.original) for unit in healed.units
        ] or [item["relative_path"] for item in observed]
        return {
            "rule_version": promotion_record.PROOF_RULE_VERSION,
            "route": "MERGED",
            "clip_order": clip_order,
            "unit_order": unit_order,
            "pieces": [
                {"pictures": int(measure.pictures), "passed": True}
                for measure in batch.measurements
            ],
            "observed_sources": observed,
            "admitted_coverage": {
                "units": [
                    {
                        "relative_path": item["relative_path"],
                        "native_count": item["source_native_pictures"],
                        "converted_count": item["source_pictures"],
                        "coverage_seconds": item["timing_seconds"],
                    }
                    for item in observed
                ],
                "accounting": self._proof_accounting_dict(accounting),
            },
            "picture_timing": {
                "day_box": self._proof_box_facts(day_box),
                "units": [
                    {
                        "pictures": item["pictures"],
                        "timing_seconds": item["timing_seconds"],
                    }
                    for item in unit_order
                ],
            },
            "sound_end_facts": {
                "silenced": [self._relative(path) for path in silenced],
                "sounds": [
                    str(getattr(getattr(measure, "copy", None), "sound", "kept"))
                    for measure in batch.measurements
                ],
            },
            "exact_checks": {
                "required": bool(exact_required),
                "route": str(exact_route or ""),
            },
            "day_box": self._proof_box_facts(day_box),
            "join_partition": partition,
            "groups_joined": len(partition),
            "accounting": self._proof_accounting_dict(accounting),
        }

    def _publish_merged_day(
        self,
        person_name: str,
        healed: HealedPerson,
        temporary_path: str,
        final_path: str,
        folder: str,
        record_detail: str,
        prove_final: Callable[[str], Optional[str]],
        silenced: Sequence[str],
        proof: dict,
        merge_roles: Mapping[str, object],
    ) -> Union[PromotedDay, PersonResult]:
        """Publish a merge replacement under exact old/new role protection."""
        from . import promotion_record

        prior_raw = merge_roles.get("prior_result")
        old_binding = promotion_record.OriginalBinding.from_dict(prior_raw)
        old_path = os.path.join(
            self._day_folder, *old_binding.relative_path.split("/")
        )
        old_key = exact_path_key(old_path)
        candidates: List[str] = []
        seen = set()

        def add_candidate(path: str) -> None:
            if not path or not os.path.isfile(path):
                return
            key = exact_path_key(path)
            if key == old_key or key in seen:
                return
            seen.add(key)
            candidates.append(path)

        for path in (
            list(healed.originals)
            + list(self._empty_originals_for(person_name))
            + list(self._verified_stub_paths(person_name))
            + list(self._verified_pictureless_paths(person_name))
        ):
            add_candidate(path)
        try:
            authorized = promotion_record.freeze_originals(
                self._day_folder, candidates
            )
        except promotion_record.PromotionRecordError as error:
            return self._promotion_failed(
                person_name,
                f"the merge Originals could not be bound durably: {error}",
                self._relative(temporary_path),
            )

        source_folders = tuple(
            dict.fromkeys(list(self._active_folders(folder)) + [folder])
        )
        preserved_paths: List[str] = []
        preserved_seen = {exact_path_key(path) for path in candidates}
        for source in source_folders:
            if not os.path.isdir(source):
                continue
            for root, _dirs, names in os.walk(source):
                for name in names:
                    if name.startswith(TEMP_PREFIX):
                        continue
                    path = os.path.join(root, name)
                    key = exact_path_key(path)
                    if key == old_key or key in preserved_seen:
                        continue
                    preserved_seen.add(key)
                    preserved_paths.append(path)
        preserved = ()
        if preserved_paths:
            try:
                preserved = promotion_record.freeze_originals(
                    self._day_folder, preserved_paths
                )
            except promotion_record.PromotionRecordError as error:
                return self._promotion_failed(
                    person_name,
                    f"the preserved files could not be bound durably: {error}",
                    self._relative(temporary_path),
                )

        def record_outcome(record) -> None:
            self._note_healing(healed)
            self._note.append(
                NoteRecord(
                    record.record_kind,
                    path=record.destination,
                    detail=record.record_detail,
                )
            )
            self._forget_owned_scratch(temporary_path)
            for original in silenced:
                self._note_silence_fill(original)
            for clip in healed.clips:
                if clip.picture_built:
                    self._note.append_once(
                        NoteRecord(
                            NOTE_BLACK,
                            path=clip.relative,
                            detail=BLACK_PICTURE_NOTE,
                        )
                    )
            self._say_the_day_is_written(person_name, healed)

        def recycle(path: str) -> None:
            safety = self._scope_safety_problem(
                "disposing authorized Originals"
            )
            if safety:
                raise _recording_exclusion().RecordingExclusionUnavailable(safety)
            self._capture_disposition_identity(path)
            problem = self._disposition_problem(path)
            if problem:
                raise OSError(problem)
            self._recycle(path)
            relative = self._relative(path).replace("\\", "/")
            if self._note is not None:
                self._note.append(NoteRecord(NOTE_RECYCLED, path=relative))
            folder_of_path = os.path.abspath(os.path.dirname(path))
            if (
                self._defer_folder_closeout
                and folder_of_path != os.path.abspath(self._day_folder)
            ):
                self._note_affected_folder(folder_of_path)

        def dispose_folder(_person: str, folder_path: str) -> None:
            promoted = PromotedDay(
                person=person_name,
                person_folder=folder,
                day_file=final_path,
                missing_seconds=healed.missing_seconds,
                folders=source_folders or (folder,),
            )
            self._dispose_person_folder(promoted)

        publisher = promotion_record.PromotionPublisher(
            self._day_folder,
            guard=self._guard_mutation,
            scope=getattr(self, "_active_recording_exclusion", None),
            prove_final=lambda path, record: prove_final(path),
            record_outcome=record_outcome,
            recycle=recycle,
            dispose_folder=dispose_folder,
            retire_prior_note=self._retire_prior_promotion_note,
            check_guards=self._promotion_guard_problem,
        )
        publication = publisher.publish(
            person=person_name,
            staged_path=temporary_path,
            final_path=final_path,
            originals=authorized,
            preserved_originals=preserved,
            record_kind=NOTE_MERGED,
            record_detail=record_detail,
            token=None,
            group_name=person_name,
            source_folders=source_folders,
            closeout_folders=source_folders,
            proof=proof,
            merge_roles=merge_roles,
        )
        if publication.status == "published":
            if publication.disposal_pending:
                detail = publication.reason or (
                    "an authorized Original was not recycled"
                )
                message = (
                    f"{person_name}: the day file is published; disposal pending "
                    f"({detail})"
                )
                logger.warning(message)
                self._run_messages.append(message)
                if self._note is not None:
                    self._note.append_once(
                        NoteRecord(
                            NOTE_SKIPPED,
                            path=publication.record.destination
                            if publication.record is not None
                            else os.path.basename(final_path),
                            detail=f"published; disposal pending: {detail}",
                        )
                    )
            return PromotedDay(
                person=person_name,
                person_folder=folder,
                day_file=final_path,
                missing_seconds=healed.missing_seconds,
                folders=source_folders or (folder,),
            )
        reason = publication.reason or (
            "the merged day file was not published, so every Original and the "
            "prior result stay where they lie"
        )
        retained = _record_still_in_ledger(
            self._day_folder,
            publication.record.token
            if publication.record is not None
            else None,
        )
        if not retained and os.path.isfile(temporary_path):
            self._remove_quietly(temporary_path)
        return self._promotion_failed(
            person_name, reason, self._relative(final_path)
        )

    def _promote_day_file_with_record(
        self,
        person_name: str,
        healed: HealedPerson,
        temporary_path: str,
        final_path: str,
        record_kind: str,
        record_detail: str,
        prove: Callable[[str], Optional[str]],
        silenced: Sequence[str] = (),
        built_pictures: bool = True,
        proof: Optional[dict] = None,
    ) -> Union[PromotedDay, PersonResult]:
        """Bind the narrow promotion record before the ordinary move."""
        from . import promotion_record

        authorized: List[str] = []
        seen = set()
        for path in (
            list(healed.originals)
            + list(self._empty_originals_for(person_name))
            + list(self._verified_stub_paths(person_name))
            + list(self._verified_pictureless_paths(person_name))
        ):
            if not os.path.isfile(path):
                continue
            key = exact_path_key(path)
            if key in seen:
                continue
            seen.add(key)
            authorized.append(path)
        try:
            bindings = promotion_record.freeze_originals(
                self._day_folder, authorized
            )
            record = promotion_record.bind_promotion_record(
                day_folder=self._day_folder,
                person=person_name,
                staged_path=temporary_path,
                final_path=final_path,
                originals=bindings,
                record_kind=record_kind,
                record_detail=record_detail,
                group_name=person_name if proof is not None else None,
                proof=proof,
            )
            promotion_record.append_promotion_record(self._day_folder, record)
        except promotion_record.PromotionRecordError as error:
            return self._promotion_failed(
                person_name,
                "the day file was not moved because its promotion could not be "
                f"bound durably: {error}",
                self._relative(temporary_path),
            )
        try:
            result = self._promote_day_file_ordinary(
                person_name,
                healed,
                temporary_path,
                final_path,
                record_kind,
                record_detail,
                prove,
                silenced,
                built_pictures,
            )
        except BaseException:
            # The durable record stays for the next run to recognize.
            raise
        if isinstance(result, PromotedDay):
            try:
                promotion_record.remove_promotion_record(
                    self._day_folder, record.token
                )
            except promotion_record.PromotionRecordError:
                pass
            return result
        done_here = bool(
            self._done_mark_kind_for(self._relative(final_path))
        )
        staged_still_there = os.path.isfile(temporary_path)
        if not done_here and (
            staged_still_there or not os.path.lexists(final_path)
        ):
            try:
                promotion_record.remove_promotion_record(
                    self._day_folder, record.token
                )
            except promotion_record.PromotionRecordError:
                pass
        return result

    def _promote_day_file_ordinary(
        self,
        person_name: str,
        healed: HealedPerson,
        temporary_path: str,
        final_path: str,
        record_kind: str,
        record_detail: str,
        prove: Callable[[str], Optional[str]],
        silenced: Sequence[str] = (),
        built_pictures: bool = True,
    ) -> Union[PromotedDay, PersonResult]:
        """P2 to P5: move the proved file to the top, prove it again, record it, dispose."""
        folder = os.path.dirname(temporary_path)
        for original in healed.originals:
            self._capture_disposition_identity(original)
        originals = tuple(healed.originals) + self._empty_originals_for(person_name)
        auxiliary_records = tuple(
            [
                (NOTE_SILENCE, self._relative(original), SILENCE_FILL_NOTE)
                for original in silenced
            ]
            + (
                [
                    (NOTE_BLACK, clip.relative, BLACK_PICTURE_NOTE)
                    for clip in healed.clips
                    if clip.picture_built
                ]
                if built_pictures
                else []
            )
        )
        context = PublishContext(
            person=person_name,
            day_folder=self._day_folder,
            person_folder=folder,
            temporary_path=temporary_path,
            final_path=final_path,
            record_kind=record_kind,
            record_detail=record_detail,
            originals=originals,
            file_ops=self._file_ops,
            input_guard=self._input_guard,
            note=self._note,
            auxiliary_records=auxiliary_records,
        )

        parent = os.path.dirname(os.path.abspath(final_path))
        parent_problem = ""
        if not os.path.isdir(parent):
            parent_problem = "its destination parent folder is missing"
        else:
            try:
                parent_info = os.lstat(parent)
                if is_reparse_point(parent_info):
                    parent_problem = (
                        "its destination parent folder is a link or redirect"
                    )
            except OSError as error:
                parent_problem = (
                    f"its destination parent folder could not be read "
                    f"({_one_line(str(error))})"
                )
        if parent_problem:
            return self._promotion_failed(
                person_name,
                DAY_FILE_NOT_MOVED_SAID.format(
                    person=person_name, reason=parent_problem
                ),
                self._relative(final_path),
            )
        if os.path.lexists(final_path):
            return self._promotion_failed(
                person_name,
                DAY_FILE_APPEARED_SAID.format(
                    person=person_name, name=os.path.basename(final_path)
                ),
                self._relative(final_path),
            )

        if self._input_guard is not None:
            guard_problem = self._guard_recheck("commit")
            if guard_problem is not None:
                self._remove_quietly(temporary_path)
                return PersonResult.failed(
                    person_name, guard_problem, machine_fault=True
                )

        identity_before = None
        if self._file_ops is not None:
            identity_before = self._file_ops.identity(temporary_path)
            context = PublishContext(
                person=context.person,
                day_folder=context.day_folder,
                person_folder=context.person_folder,
                temporary_path=context.temporary_path,
                final_path=context.final_path,
                record_kind=context.record_kind,
                record_detail=context.record_detail,
                originals=context.originals,
                staged_identity=identity_before,
                file_ops=self._file_ops,
                input_guard=self._input_guard,
                note=self._note,
                auxiliary_records=context.auxiliary_records,
            )
        else:
            # Windows keeps file identity across a rename too. Capture it so a
            # failed read-back can never roll back a different entry that took
            # the final name after this run published its own output, and so
            # the file proved at the final name can be matched to the file this
            # run moved. Missing identity publishes nothing.
            identity_before = _publication_identity(temporary_path)
            if identity_before is None:
                return self._promotion_failed(
                    person_name,
                    "the built day file's identity could not be read, so it was "
                    "not moved and nothing was sent to the recycle bin",
                    self._relative(temporary_path),
                )

        if self._disposition is not None:
            prepare_problem = self._disposition.before_publish(context)
            if prepare_problem:
                return PersonResult.failed(
                    person_name, prepare_problem, machine_fault=True
                )

        safety_problem = self._scope_safety_problem(
            "publishing a day file"
        )
        if safety_problem:
            return self._promotion_failed(
                person_name,
                safety_problem
                + "; the built day file was not moved and every Original stays "
                "where it lies",
                self._relative(temporary_path),
            )
        if self._file_ops is not None:
            try:
                with self._scope_topology_context():
                    self._move_no_replace(temporary_path, final_path)
                if self._input_guard is not None:
                    self._input_guard.commit_move(temporary_path, final_path)
            except FileExistsError:
                return self._promotion_failed(
                    person_name,
                    DAY_FILE_APPEARED_SAID.format(
                        person=person_name, name=os.path.basename(final_path)
                    ),
                    self._relative(final_path),
                )
            except OSError as error:
                return self._promotion_failed(
                    person_name,
                    DAY_FILE_NOT_MOVED_SAID.format(
                        person=person_name, reason=_one_line(str(error))
                    ),
                    self._relative(temporary_path),
                )
            except BaseException:
                if identity_before is not None:
                    self._rollback_publication(
                        final_path, temporary_path, identity_before
                    )
                raise
        else:
            with self._scope_topology_context():
                problem = move_into_place(
                    temporary_path, final_path, sleep=self._sleep
                )
            if isinstance(problem, FileExistsError):
                return self._promotion_failed(
                    person_name,
                    DAY_FILE_APPEARED_SAID.format(
                        person=person_name, name=os.path.basename(final_path)
                    ),
                    self._relative(final_path),
                )
            if problem is not None:
                return self._promotion_failed(
                    person_name,
                    DAY_FILE_NOT_MOVED_SAID.format(
                        person=person_name, reason=_one_line(str(problem))
                    ),
                    self._relative(temporary_path),
                )

        try:
            try:
                problem = prove(final_path)
            except MachineToolFault:
                raise
            except ClipUnreadable as error:
                problem = str(error)
            if problem is not None:
                rollback = self._rollback_publication(
                    final_path, temporary_path, identity_before, folder=folder
                )
                note_path = (
                    self._relative(final_path)
                    if rollback is not None and self._file_ops is not None
                    else self._relative(temporary_path)
                )
                return self._promotion_failed(
                    person_name,
                    DAY_FILE_NOT_PROVED_SAID.format(
                        person=person_name, reason=problem
                    ),
                    note_path,
                )

            if self._file_ops is None and not _publication_identity_matches(
                final_path, identity_before
            ):
                self._rollback_publication(
                    final_path, temporary_path, identity_before, folder=folder
                )
                return self._promotion_failed(
                    person_name,
                    "the file proved at the final name is not the file this run "
                    "moved, so it was not recorded and every Original stays "
                    "where it lies",
                    self._relative(final_path),
                )

            safety_problem = self._scope_safety_problem(
                "recording a finished day file"
            )
            if safety_problem:
                rollback = self._rollback_publication(
                    final_path, temporary_path, identity_before, folder=folder
                )
                note_path = (
                    self._relative(final_path)
                    if rollback is not None and self._file_ops is not None
                    else self._relative(temporary_path)
                )
                return self._promotion_failed(
                    person_name,
                    safety_problem
                    + "; the result was not recorded and every Original stays "
                    "where it lies",
                    note_path,
                )

            try:
                self._sync_file(final_path)
                self._sync_dir(folder)
                self._sync_dir(self._day_folder)
            except OSError as error:
                self._rollback_publication(
                    final_path, temporary_path, identity_before, folder=folder
                )
                return self._promotion_failed(
                    person_name,
                    f"the finished file of {person_name} could not be made durable "
                    f"({_one_line(str(error))}), so it was not recorded and every "
                    "Original stays where it lies",
                    self._relative(final_path),
                )

            if self._input_guard is not None:
                guard_problem = self._guard_recheck("commit")
                if guard_problem is not None:
                    self._rollback_publication(
                        final_path, temporary_path, identity_before, folder=folder
                    )
                    return PersonResult.failed(
                        person_name, guard_problem, machine_fault=True
                    )

            if self._file_ops is None and not _publication_identity_matches(
                final_path, identity_before
            ):
                self._rollback_publication(
                    final_path, temporary_path, identity_before, folder=folder
                )
                return self._promotion_failed(
                    person_name,
                    "the file at the final name changed before the day could be "
                    "recorded, so it was not marked done and every Original "
                    "stays where it lies",
                    self._relative(final_path),
                )
        except BaseException:
            # A cancellation or unexpected fault before the done mark is
            # committed: park this run's verified result back in owned scratch
            # when it is still ours and the scratch name is free.
            self._rollback_publication(
                final_path, temporary_path, identity_before, folder=folder
            )
            raise

        # P4: the done mark.
        self._note_healing(healed)
        self._note.append(
            NoteRecord(
                record_kind, path=self._relative(final_path), detail=record_detail
            )
        )
        self._forget_owned_scratch(temporary_path)
        for original in silenced:
            self._note_silence_fill(original)
        if built_pictures:
            for clip in healed.clips:
                if clip.picture_built:
                    self._note.append_once(
                        NoteRecord(
                            NOTE_BLACK,
                            path=clip.relative,
                            detail=BLACK_PICTURE_NOTE,
                        )
                    )
        self._say_the_day_is_written(person_name, healed)

        if self._disposition is not None:
            return self._finish_disposition(
                person_name, healed, context, final_path, folder
            )

        # P5: the Windows recycle bin and folder disposal, with verified
        # payload-free stubs and audio-only broken Clips recycled only now that
        # the final-name result is recorded.
        stubs = self._verified_stub_paths(person_name)
        pictureless = self._verified_pictureless_paths(person_name)
        self._recycle_and_record(
            healed.originals
            + self._empty_originals_for(person_name)
            + stubs
            + pictureless
        )
        self._recycle_stale_handled_originals(person_name)

        return PromotedDay(
            person=person_name,
            person_folder=folder,
            day_file=final_path,
            missing_seconds=healed.missing_seconds,
            folders=self._active_folders(folder),
        )

    def _rollback_publication(
        self,
        final_path: str,
        temporary_path: str,
        identity,
        *,
        folder: Optional[str] = None,
    ) -> Optional[str]:
        """Move a failed or uncommitted result back only when it is ours."""
        if self._file_ops is None:
            if not _publication_identity_matches(final_path, identity):
                logger.error(
                    "The failed day file is no longer this run's own result, so "
                    "it was left where it is."
                )
                return "the failed file was no longer this run's own result"
            expected_folder = os.path.abspath(
                folder if folder is not None else os.path.dirname(temporary_path)
            )
            if os.path.abspath(os.path.dirname(temporary_path)) != expected_folder:
                logger.error(
                    "The rollback target is outside this run's own folder, so the "
                    "failed day file was left where it is."
                )
                return "the rollback target was not this run's own scratch"
            scratch_name = os.path.basename(temporary_path)
            if not scratch_name.startswith(TEMP_PREFIX + self._run_token + "-"):
                logger.error(
                    "The rollback target is not this run's own scratch, so the "
                    "failed day file was left where it is."
                )
                return "the rollback target was not this run's own scratch"
            if os.path.lexists(temporary_path):
                logger.error(
                    "The temporary name is occupied, so the failed day file was "
                    "left where it is."
                )
                return "the temporary name was occupied"
            with self._scope_topology_context():
                problem = move_into_place(
                    final_path, temporary_path, sleep=self._sleep
                )
            if problem is None:
                return None
            logger.error(
                f"The doubtful day file could not be put back inside her "
                f"folder ({_one_line(str(problem))}); it stays at the top and "
                f"is named in the day note."
            )
            return _one_line(str(problem))
        if not self._same_identity(final_path, identity):
            logger.error(
                "The failed day file is no longer this run's own result, so it "
                "was left where it is."
            )
            return "the failed file was no longer this run's own result"
        if self._file_ops.path_exists(temporary_path):
            logger.error(
                "The temporary name is occupied, so the failed day file was left "
                "where it is."
            )
            return "the temporary name was occupied"
        try:
            self._file_ops.rename_noreplace(final_path, temporary_path)
            self._sync_dir(os.path.dirname(final_path))
            self._sync_dir(os.path.dirname(temporary_path))
            if self._input_guard is not None:
                self._input_guard.commit_move(final_path, temporary_path)
        except OSError as error:
            logger.error(
                "The failed day file could not be moved back safely: "
                + _one_line(str(error))
            )
            return _one_line(str(error))
        return None

    def _finish_disposition(
        self,
        person_name: str,
        healed: HealedPerson,
        context: PublishContext,
        final_path: str,
        folder: str,
    ) -> Union[PromotedDay, PersonResult]:
        """Run the Android disposition extension after the done mark is synced."""
        if self._input_guard is not None:
            guard_problem = self._guard_recheck("commit")
            if guard_problem is not None:
                return PersonResult.failed(
                    person_name, guard_problem, machine_fault=True
                )
        outcome = self._disposition.after_publish(context)
        for message in outcome.messages:
            logger.info(message)
            self._run_messages.append(message)
        if outcome.failure:
            return PersonResult.failed(
                person_name,
                outcome.failure,
                machine_fault=outcome.machine_fault,
            )
        for path in outcome.kept_originals:
            self._record_kept_intentionally(path)
        if outcome.kept_folder:
            self._record_kept_intentionally(outcome.kept_folder)
        kept_any = bool(outcome.kept_originals or outcome.kept_folder)
        if getattr(outcome, "promoted_detail", ""):
            detail = outcome.promoted_detail
        elif kept_any:
            detail = (
                "Originals and the Person Folder were kept in place on purpose "
                "because the cleanup is set to keep them"
            )
        else:
            detail = self._top_of_day_folder_sentence(
                PromotedDay(
                    person=person_name,
                    person_folder=folder,
                    day_file=final_path,
                    missing_seconds=healed.missing_seconds,
                    folders=self._active_folders(folder),
                )
            )
        self._note.append_once(
            NoteRecord(
                NOTE_PROMOTED,
                path=self._relative(final_path),
                detail=detail,
            )
        )
        return PromotedDay(
            person=person_name,
            person_folder=folder,
            day_file=final_path,
            missing_seconds=healed.missing_seconds,
            folders=self._active_folders(folder),
        )

    def _record_kept_intentionally(
        self, path: str, detail: str = KEPT_INTENTIONALLY_DETAIL
    ) -> None:
        relative = self._relative(path).replace("\\", "/")
        self._intentionally_kept.add(relative)
        if self._note is not None:
            self._note.append_once(
                NoteRecord(
                    NOTE_SKIPPED,
                    path=relative,
                    detail=detail,
                )
            )

    def _say_the_day_is_written(
        self, person_name: str, healed: HealedPerson
    ) -> None:
        """Say the day's own line, and where the recorder stopped.

        A clean day says nothing here: it already reads exactly as it always
        did, and the footnote carries the one fact a short Clip needs. A healed
        day says in one plain line how much of it is missing; a day that kept
        everything it could says so instead of inventing a figure.

        The honesty rule lands beside it: when the day's last unit is a healthy
        Clip whose own header declares more recording than its pictures hold, the
        shortfall is where the recorder died, so it is named as the recording
        stopping here and is never counted as Missing Time.
        """
        if not self._healed_at_all(healed):
            return
        if healed.missing_seconds > 0.0:
            logger.info(
                DAY_FILE_WRITTEN_HEALED_SAID.format(
                    person=person_name,
                    missing=spoken_seconds(healed.missing_seconds),
                )
            )
        else:
            logger.info(
                DAY_FILE_WRITTEN_HEALED_WHOLE_SAID.format(person=person_name)
            )
        self._say_where_the_recording_stopped(person_name, healed)

    @staticmethod
    def _healed_at_all(healed: HealedPerson) -> bool:
        """True when the ladder had to touch at least one of the day's Clips."""
        return any(clip.cut or clip.rebuilt for clip in healed.clips)

    def _say_where_the_recording_stopped(
        self, person_name: str, healed: HealedPerson
    ) -> None:
        """Name the day's dead tail, if its last unit ends where the recorder died.

        The day ends with its last admitted unit. When that unit is a healthy
        Clip — the ladder never touched it — and its own header declares more
        recording than its pictures really hold, the shortfall was never
        recorded: the recorder stopped there. Saying so is the honest answer, and
        it is why no figure for it ever reaches the summary.
        """
        if not healed.units:
            return
        last = healed.units[-1]
        relative = self._relative(last.original)
        clip = next(
            (
                item
                for item in healed.clips
                if item.relative.replace("\\", "/") == relative
            ),
            None,
        )
        if clip is None or clip.cut or clip.rebuilt or clip.lost:
            return
        declared = self._attempt(
            f"asking '{relative}' how long it recorded",
            lambda: self._declared_span(last.original),
            None,
        )
        if declared is None:
            return
        if declared <= last.facts.picture_length + DURATION_TOLERANCE_SECONDS:
            return
        logger.info(
            f"{person_name}: "
            + RECORDING_STOPPED_SAID.format(
                clip=os.path.basename(last.original)
            )
        )

    def _promotion_failed(
        self, person_name: str, reason: str, note_path: str
    ) -> PersonResult:
        """Report a day that could not be promoted, and keep every Original whole.

        The sentence is the whole of the report: it says what stopped the day and
        what was kept. The note gets the same words on the file the sentence is
        about, so a human reading either surface learns the same thing.
        """
        logger.error(f"{person_name}: {reason}.")
        self._note.append_once(
            NoteRecord(NOTE_SKIPPED, path=note_path, detail=reason)
        )
        return PersonResult.failed(person_name, reason)

    def _active_folders(self, fallback: Optional[str] = None) -> Tuple[str, ...]:
        """Return the physical folders of the group being handled right now."""
        if self._active_group_folders:
            return tuple(self._active_group_folders)
        if fallback:
            return (fallback,)
        return ()

    def _note_affected_folder(self, path: str) -> None:
        """Remember one physical Person Folder to revisit after dispositions."""
        key = exact_path_key(path)
        if key not in {
            exact_path_key(item) for item in self._affected_folders
        }:
            self._affected_folders.append(path)

    def _schedule_promoted_folder_closeout(
        self, person: str, day_file: str
    ) -> None:
        """Revisit a finished person's leftover folder when the day is resumed.

        On Windows the folders are closed out together at the end of a run. If
        that run was interrupted after the day file was recorded, a later run
        sees the person as already verified. Without this, her emptied folder
        is never revisited, so it stays beside the day file forever.
        """
        if not self._defer_folder_closeout:
            return
        folder = day_folders.person_folder_path(self._day_folder, person)
        if exact_path_key(folder) not in self._folder_records:
            return
        self._note_affected_folder(folder)
        self._pending_closeouts.setdefault(
            person,
            PromotedDay(
                person=person,
                person_folder=folder,
                day_file=day_file,
                folders=(folder,),
            ),
        )

    def _schedule_finished_day_closeouts(self, layout: DayLayout) -> None:
        """Schedule leftover folders of an already-complete day for closeout.

        Every safe folder that is still empty is revisited, including a folder
        that never held a Clip at all. A folder with a finished day file at the
        top is revisited too, so a non-empty leftover is reported instead of
        disappearing from the report.
        """
        if not self._defer_folder_closeout:
            return
        promoted_by_person: Dict[str, str] = {}
        for path in layout.promoted_day_files:
            parsed = parse_clip_name(os.path.basename(path))
            if parsed is not None and parsed.person:
                promoted_by_person[parsed.person] = path
        for record in layout.folder_records:
            if exact_path_key(record.path) not in self._folder_records:
                continue
            day_file = promoted_by_person.get(record.name)
            if day_file is None and not self._folder_is_empty(record.path):
                continue
            self._note_affected_folder(record.path)
            if day_file is not None:
                self._pending_closeouts.setdefault(
                    record.name,
                    PromotedDay(
                        person=record.name,
                        person_folder=record.path,
                        day_file=day_file,
                        folders=(record.path,),
                    ),
                )

    def _folder_recording_hold(self, folder: str) -> Optional[str]:
        """Return why *folder* is reserved or claimed for recording, else None."""
        parent = os.path.dirname(self._day_folder)
        if not os.path.isdir(parent):
            return None
        name = os.path.basename(self._day_folder)
        prefix = name[:-9] if len(name) > 8 and name[-9] == "-" else ""
        day = self._layout_day or recording_day_from_folder_name(name)
        if day is None:
            return None
        from .recording_claims import RecordingClaimBook

        book = RecordingClaimBook(parent, prefix)
        folder_key = os.path.normcase(os.path.abspath(folder))
        try:
            users = book._users_dir(day)
            with os.scandir(users) as entries:
                for entry in entries:
                    if not entry.name.endswith(".json") or not entry.is_file():
                        continue
                    try:
                        with open(entry.path, "r", encoding="utf-8") as handle:
                            record = json.load(handle)
                    except (OSError, ValueError):
                        continue
                    if not isinstance(record, dict):
                        continue
                    claimed = record.get("folder_path")
                    if isinstance(claimed, str) and os.path.normcase(
                        os.path.abspath(claimed)
                    ) == folder_key:
                        return "it is claimed for recording"
                    recorded_folder = self._folder_records.get(
                        exact_path_key(folder)
                    )
                    if (
                        recorded_folder is not None
                        and record.get("folder_device") == recorded_folder.device
                        and record.get("folder_inode") == recorded_folder.inode
                    ):
                        return "it is claimed for recording"
        except OSError:
            pass
        try:
            clips = book._clips_dir(day)
            with os.scandir(clips) as entries:
                for entry in entries:
                    if not entry.name.endswith(".json") or not entry.is_file():
                        continue
                    try:
                        with open(entry.path, "r", encoding="utf-8") as handle:
                            record = json.load(handle)
                    except (OSError, ValueError):
                        continue
                    if not isinstance(record, dict):
                        continue
                    clip_path = record.get("clip_path")
                    if isinstance(clip_path, str) and os.path.normcase(
                        os.path.dirname(os.path.abspath(clip_path))
                    ) == folder_key:
                        return "it has a reserved Clip slot for recording"
        except OSError:
            pass
        return None

    def _dispose_person_folder(self, promoted: PromotedDay) -> PersonResult:
        """Dispose one Person Folder under its guard when not deferred."""
        if self._defer_folder_closeout or self._android_policy():
            if self._defer_folder_closeout:
                self._pending_closeouts[promoted.person] = promoted
                for folder in promoted.folders or (promoted.person_folder,):
                    self._note_affected_folder(folder)
                return PersonResult(person=promoted.person)
            return self._dispose_person_folder_locked(promoted)
        paths = []
        if os.path.isdir(promoted.person_folder):
            paths.extend(self._files_inside(promoted.person_folder))
        try:
            with self._group_recording_guard(
                promoted.person,
                paths,
                extra_folders=promoted.folders or (promoted.person_folder,),
            ) as scope:
                if scope is not None:
                    late = scope.late_source_problem()
                    if late:
                        sentence = TOP_OF_DAY_FOLDER_LEFT_SAID.format(
                            person=promoted.person,
                            count=len(paths) or 1,
                            files=file_word(len(paths) or 1),
                        )
                        logger.warning(f"{promoted.person}: {late}")
                        self._note.append_once(
                            NoteRecord(
                                NOTE_PROMOTED,
                                path=self._relative(promoted.day_file),
                                detail=late,
                            )
                        )
                        return PersonResult(person=promoted.person)
                    with scope.topology():
                        return self._dispose_person_folder_locked(promoted)
                return self._dispose_person_folder_locked(promoted)
        except _recording_exclusion().RecordingExclusionUnavailable as error:
            result = self._recording_hold_result(
                promoted.person,
                "disposing a Person Folder",
                error,
                note_path=self._relative(promoted.day_file),
            )
            return PersonResult(
                person=promoted.person,
                handled=False,
                reason=result.reason,
                machine_fault=True,
            )

    @_guarded_mutation("disposing a Person Folder")
    def _dispose_person_folder_locked(self, promoted: PromotedDay) -> PersonResult:
        """P6: send the folder to the bin, and only when it holds nothing.

        The file is already at the top and recorded, so this step can lose
        nothing: a folder that still holds an Original, a Clip nothing could be
        read from, or a file whose name fits no Clip shape simply stays where it
        is, and the sentence says how many files a human will find inside it. The
        number is read from the folder itself, never from a count of what this run
        expected to be there.

        On Windows the exact-group run revisits every affected folder once after
        all dispositions, so this method only records the folders for that final
        closeout. Android and other callers keep the immediate single-folder
        behaviour unchanged.
        """
        left_inside = self._files_inside(promoted.person_folder)
        if left_inside:
            # The folder still holds something before its own trip to the bin.
            # An older finished day file left inside a folder whose finished day
            # file is already at the top is the one leftover this step clears:
            # it is the day's own old copy, never an Original, and its name in
            # the note is already a done mark.
            self._recycle_legacy_day_files(promoted.person)
            left_inside = self._files_inside(promoted.person_folder)
        if left_inside:
            sentence = TOP_OF_DAY_FOLDER_LEFT_SAID.format(
                person=promoted.person,
                count=len(left_inside),
                files=file_word(len(left_inside)),
            )
        elif not os.path.isdir(promoted.person_folder):
            # The folder is already gone, which is the end state this step wants.
            sentence = self._top_of_day_folder_sentence(promoted)
        else:
            try:
                self._recycle(promoted.person_folder)
            except Exception as error:
                # The empty folder is all that is left, and the sentence names it
                # as still on disk with the reason the bin gave.
                sentence = TOP_OF_DAY_FOLDER_STUCK_SAID.format(
                    person=promoted.person, reason=_one_line(str(error))
                )
            else:
                sentence = self._top_of_day_folder_sentence(promoted)

        logger.info(sentence)
        self._note.append_once(
            NoteRecord(
                NOTE_PROMOTED,
                path=self._relative(promoted.day_file),
                detail=sentence,
            )
        )
        return PersonResult(person=promoted.person)

    @_guarded_mutation("closing out affected folders")
    def _close_out_affected_folders(self) -> None:
        """Revisit every affected physical folder once and recycle only safe empties."""
        if not self._defer_folder_closeout or self._closed_out:
            return
        self._closed_out = True
        if not self._affected_folders:
            return
        folders = list(self._affected_folders)
        pending_by_folder: Dict[str, List[PromotedDay]] = {}
        for promoted in self._pending_closeouts.values():
            for folder in promoted.folders or (promoted.person_folder,):
                pending_by_folder.setdefault(exact_path_key(folder), []).append(
                    promoted
                )
        results: Dict[str, str] = {}
        for folder in folders:
            key = exact_path_key(folder)
            promoted_here = pending_by_folder.get(key, [])
            person = promoted_here[0].person if promoted_here else ""
            relative = self._relative(folder).replace("\\", "/")
            if not os.path.exists(folder):
                results[key] = "gone"
                continue
            try:
                paths = (
                    self._files_inside(folder) if os.path.isdir(folder) else []
                )
                if person:
                    paths.extend(self._legacy_day_files_in_folder(person))
                with self._group_recording_guard(
                    person or os.path.basename(folder),
                    paths,
                    extra_folders=[folder],
                    include_person_folder=bool(person),
                ) as scope:
                    if person:
                        exact_folder = day_folders.person_folder_path(
                            self._day_folder, person
                        )
                        if exact_path_key(exact_folder) == key:
                            self._recycle_legacy_day_files(person)
                    if scope is not None:
                        late = scope.late_source_problem()
                        if late:
                            results[key] = "retained:" + late
                            self._folder_outcomes.append(
                                f"{relative} - folder left in place because {late}"
                            )
                            logger.warning(
                                f"'{relative}' was left in place because {late}."
                            )
                            continue
                    topology = (
                        scope.topology()
                        if scope is not None
                        and hasattr(scope, "topology")
                        else nullcontext()
                    )
                    with topology:
                        if not os.path.exists(folder):
                            results[key] = "gone"
                            continue
                        try:
                            with os.scandir(folder) as entries:
                                remaining = list(entries)
                        except OSError as error:
                            reason = f"could not be read ({_one_line(str(error))})"
                            results[key] = "retained:" + reason
                            self._folder_outcomes.append(
                                f"{relative} - folder left in place because it {reason}"
                            )
                            logger.warning(
                                f"'{relative}' was left in place because it {reason}."
                            )
                            continue
                        if remaining:
                            count = len(remaining)
                            results[key] = f"left:{count}"
                            self._folder_outcomes.append(
                                f"{relative} - folder left because it still holds {count} "
                                f"{'entry' if count == 1 else 'entries'}"
                            )
                            continue
                        record = self._folder_records.get(key)
                        try:
                            current = os.lstat(folder)
                        except OSError as error:
                            reason = f"could not be read ({_one_line(str(error))})"
                            results[key] = "retained:" + reason
                            self._folder_outcomes.append(
                                f"{relative} - folder left in place because it {reason}"
                            )
                            continue
                        if (
                            not stat_module.S_ISDIR(current.st_mode)
                            or is_reparse_point(current)
                            or record is None
                            or int(current.st_dev) != record.device
                            or int(current.st_ino) != record.inode
                        ):
                            reason = "it is not the same safe folder seen when the run began"
                            results[key] = "retained:" + reason
                            self._folder_outcomes.append(
                                f"{relative} - folder left in place because {reason}"
                            )
                            logger.warning(
                                f"'{relative}' was left in place because {reason}."
                            )
                            continue
                        try:
                            self._recycle(folder)
                        except Exception as error:
                            reason = _one_line(str(error))
                            results[key] = "stuck:" + reason
                            self._folder_outcomes.append(
                                f"{relative} - folder could not be moved to the recycle "
                                f"bin ({reason})"
                            )
                            continue
                        results[key] = "recycled"
                        self._folder_outcomes.append(f"{relative} - folder recycled")
            except _recording_exclusion().RecordingExclusionUnavailable as error:
                if isinstance(error, _recording_exclusion().RecordingRootNotEnrolled):
                    reason = (
                        "recording safety could not be verified: " + str(error)
                    )
                elif isinstance(error, _recording_exclusion().RecordingInputBusy):
                    reason = (
                        "an input Clip is still open for writing or cannot be "
                        "protected against a writer"
                    )
                elif isinstance(error, _recording_exclusion().RecordingExclusionBusy):
                    reason = (
                        "a recorder is starting or still writing a protected "
                        "folder"
                    )
                else:
                    reason = (
                        "recording safety could not be verified: " + str(error)
                    )
                results[key] = "retained:" + reason
                self._folder_outcomes.append(
                    f"{relative} - folder left in place because {reason}"
                )
                logger.warning(
                    f"'{relative}' was left in place because {reason}."
                )
                continue
            except Exception as error:
                reason = _one_line(str(error))
                results[key] = "retained:" + reason
                self._folder_outcomes.append(
                    f"{relative} - folder left in place because {reason}"
                )
                logger.warning(
                    f"'{relative}' was left in place because {reason}."
                )
                continue

        # Write one PROMOTED sentence per finished day, in the wording existing
        # notes already use for a single folder.
        for person, promoted in self._pending_closeouts.items():
            its_folders = list(
                promoted.folders or (promoted.person_folder,)
            )
            its_results = [
                results.get(exact_path_key(folder), "gone")
                for folder in its_folders
            ]
            left_total = sum(
                int(item.split(":", 1)[1])
                for item in its_results
                if item.startswith("left:")
            )
            held = next(
                (
                    item.split(":", 1)[1]
                    for item in its_results
                    if item.startswith("retained:")
                ),
                "",
            )
            stuck = next(
                (
                    item.split(":", 1)[1]
                    for item in its_results
                    if item.startswith("stuck:")
                ),
                "",
            )
            if left_total:
                sentence = TOP_OF_DAY_FOLDER_LEFT_SAID.format(
                    person=promoted.person,
                    count=left_total,
                    files=file_word(left_total),
                )
            elif stuck:
                sentence = TOP_OF_DAY_FOLDER_STUCK_SAID.format(
                    person=promoted.person, reason=stuck
                )
            elif held:
                sentence = (
                    f"{promoted.person}: her folder was left in place because "
                    f"{held}."
                )
            else:
                sentence = self._top_of_day_folder_sentence(promoted)
            logger.info(sentence)
            self._note.append_once(
                NoteRecord(
                    NOTE_PROMOTED,
                    path=self._relative(promoted.day_file),
                    detail=sentence,
                )
            )

    def _top_of_day_folder_sentence(self, promoted: PromotedDay) -> str:
        """Return the sentence for a day file at the top whose folder is in the bin."""
        if promoted.missing_seconds > 0.0:
            return TOP_OF_DAY_FOLDER_HEALED_SAID.format(
                person=promoted.person,
                missing=spoken_seconds(promoted.missing_seconds),
            )
        return TOP_OF_DAY_FOLDER_SAID.format(
            person=promoted.person,
            folder=os.path.basename(self._day_folder),
        )

    @staticmethod
    def _files_inside(folder: str) -> List[str]:
        """Return every file left inside *folder*, at any depth."""
        found: List[str] = []
        for root, _folders, names in os.walk(folder):
            for name in names:
                found.append(os.path.join(root, name))
        return found

    @staticmethod
    def _folder_is_empty(folder: str) -> bool:
        """Return True only when *folder* holds no entry at all."""
        try:
            with os.scandir(folder) as entries:
                return next(entries, None) is None
        except OSError:
            return False

    # ------------------------------------------------------------------
    # The healing ladder: the step counter, the survey, cut, drop, sound rescue
    # ------------------------------------------------------------------

    def _coverage_problem(
        self, person_name: str, healed: HealedPerson
    ) -> Optional[str]:
        """Return the give-up sentence when the day keeps less than half of it.

        This is check D6 in plain words: the picture time the day keeps is
        compared with the day's own recorded span. The switch decides what
        happens when the day is below half:

        * ``keep-going`` (live) builds the day from whatever was kept and says how
          much that is — a short day is still the day's recording, and the note's
          salvaged lines and the summary's Missing Time already name the rest;
        * ``refuse-thin`` is the rule every earlier release had: a day below half
          is not written at all, and the sentence returned here gives it up.

        The recorded span is each Clip's kept picture time plus the Missing Time
        its own header declared. A Clip whose header declares nothing is not
        guessed at, so it can only ever hold its kept part — which is why a day
        whose Clips declare no lengths can never fail this floor, rather than
        failing it on an invented figure.
        """
        kept = sum(unit.facts.picture_length for unit in healed.units)
        recorded = sum(
            sum(unit.facts.picture_length for unit in clip.units)
            + clip.missing_seconds
            for clip in healed.clips
        )
        if recorded <= 0.0:
            logger.debug(
                f"{person_name}: the day declares no recorded length, so there is "
                f"nothing to weigh it against."
            )
            return None
        if kept + 1e-9 >= recorded / 2.0:
            logger.debug(
                f"{person_name}: the day keeps {spoken_seconds(kept)} of the "
                f"{spoken_seconds(recorded)} recorded, which is at least half."
            )
            return None
        if self.thin_days != THIN_DAYS_REFUSE:
            # The live answer: the day is built from what was kept, and the run
            # says how much of the recording that is, so a human reads the short
            # day rather than a refusal.
            logger.info(
                f"{person_name}: the day keeps {spoken_seconds(kept)} of the "
                f"{spoken_seconds(recorded)} recorded, which is less than half; it "
                f"is built from what was kept."
            )
            return None
        logger.info(
            f"{person_name}: the day keeps {spoken_seconds(kept)} of the "
            f"{spoken_seconds(recorded)} recorded, which is less than half, so it "
            f"is given up rather than written as a shadow of itself."
        )
        return (
            f"only {spoken_seconds(kept)} of the {spoken_seconds(recorded)} "
            f"recorded for the day could be kept, and a day needs at least half "
            f"of it; the day was left unfinished"
        )

    def _steps_for(self, path: str, person_name: str = "") -> "ClipSteps":
        """Return the step counter of one Clip, made on first use."""
        key = exact_path_key(path)
        found = self._ladder_steps.get(key)
        if found is None:
            found = ClipSteps(person_name, os.path.basename(path))
            self._ladder_steps[key] = found
        return found

    def ladder_steps(self, path: str) -> Tuple[str, ...]:
        """Return the rungs this run took one Clip through, in the order taken.

        This is the counter the seven-step rule is enforced by, read back: an
        empty answer means the Clip has not been through the ladder in this run.
        """
        found = self._ladder_steps.get(exact_path_key(str(path)))
        return found.rungs if found is not None else ()

    def _build_day(
        self, person_name: str, attempt: Callable[[], Optional[Failure]]
    ) -> Optional[Failure]:
        """Write one person's day file at most twice, from the same pieces.

        The first build is R6. When it fails a check, the day is rebuilt once —
        and only once — from exactly the units the first build had: nothing is
        re-read, no Clip is healed again, and a piece a check threw out stays
        out. The second build's result is the one that decides, so a day that
        passes on the second try is a finished day and one that fails again is a
        give-up.

        Each attempt reports its own failure as a :class:`Failure` and removes
        whatever half-written file it made, which is what leaves the folder
        exactly as it was found when the second build fails too.
        """
        problem: Optional[Failure] = None
        for number in range(1, MAX_DAY_BUILDS + 1):
            problem = attempt()
            if problem is None:
                if number > 1:
                    logger.info(
                        f"{person_name}: the second build of the day's file "
                        f"passed every check."
                    )
                return None
            if problem.no_retry:
                # An endpoint refusal or unavailable endpoint proof gets one
                # build and no identical rebuild: another join with the same
                # inputs cannot change the endpoint evidence.
                logger.info(
                    f"{person_name}: build {number} of the day's file stopped at "
                    f"an endpoint refusal or unavailable endpoint proof "
                    f"({problem.plain}); it was not rebuilt from the same pieces."
                )
                return problem
            if number < MAX_DAY_BUILDS:
                logger.warning(
                    f"{person_name}: build {number} of {MAX_DAY_BUILDS} of the "
                    f"day's file did not pass ({problem.plain}); it is built once "
                    f"more from the same pieces."
                )
        plain = problem.plain if problem is not None else "no build was made"
        detail = problem.detail if problem is not None else ""
        if problem is not None and problem.no_retry:
            logger.error(
                f"{person_name}: the day's file was left unfinished ({plain}), "
                f"so every Original stays where it lies and nothing was marked."
                + (f" ({detail})" if detail else "")
            )
            return problem
        logger.error(
            f"{person_name}: the second build of the day's file still failed "
            f"({plain}), so the day was left unfinished; every Original stays "
            f"where it lies and nothing was marked."
            + (f" ({detail})" if detail else "")
        )
        return problem

    # A damaged Clip is healed, never refused. The rungs run in one fixed order
    # and each is attempted at most once per Clip:
    #
    #   R0  the ordinary health read (the survey's first half, writes nothing)
    #   R1  the tolerant read, which tells the two damage diseases apart (also
    #       read-only, so the whole survey is done before the first copy exists)
    #   R4  the index rebuild — the seam below, filled by its own ticket
    #   R2  the cut into self-indexed pieces, each checked on its own
    #   R3  the damaged piece dropped whole, its length becoming Missing Time
    #   R3s the sound rescue: a clean picture with rotten sound enters in silence
    #   R5  the Clip dropped, left where it lies and named in the day note
    #
    # So the work is two steps: :meth:`_heal_units` is the survey (R0 and R1, no
    # writes, and the moment the repair reserve is asked about), and
    # :meth:`_from_survey` walks the rungs that copy. R0 for a healthy Clip is the
    # whole cost: one measurement per question, no copy, no cut, and the day is
    # built exactly as it always was.

    def _heal_units(
        self, person_name: str, clip_paths: Sequence[str]
    ) -> List["ClipSurvey"]:
        """Read every waiting Clip the way the survey does, and write nothing.

        This is the ladder's read-only opening: R0 on every waiting Clip, and R1
        on every Clip that failed it. Neither rung writes a file, so the whole
        survey can be taken before anything is copied — which is exactly what
        makes the room the repair needs measurable before the first copy exists,
        and what lets a refusal at that point be free of consequences.

        A Clip whose name fits no Clip shape is reported and left alone, the same
        way the folder reader already treats a stray. It is never a unit.
        """
        survey: List[ClipSurvey] = []
        for path in clip_paths:
            relative = self._relative(path)
            name = parse_clip_name(os.path.basename(path))
            if name is None:
                # Only reachable if a caller hands over a file the folder reader
                # would have reported as a stray; it is never guessed at.
                self._note.append_once(
                    NoteRecord(
                        NOTE_UNREADABLE,
                        path=relative,
                        detail="the name fits no Clip shape, so it was left untouched",
                    )
                )
                continue
            survey.append(
                self._survey_clip(person_name, path, name, relative)
            )
        return survey

    def _exact_entry_exists(self, path: str) -> bool:
        """True only when the exact spelling is a direct ordinary file entry."""
        absolute = os.path.abspath(path)
        directory = os.path.dirname(absolute)
        wanted = os.path.basename(absolute)
        try:
            with os.scandir(directory) as entries:
                return any(
                    entry.name == wanted
                    and entry.is_file(follow_symlinks=False)
                    for entry in entries
                )
        except OSError:
            return False

    def _remember_stub_proof(self, proof: StubProof) -> None:
        key = exact_path_key(proof.path)
        self._stub_proofs[key] = proof
        self._disposition_identities[key] = proof.identity
        if self._note is not None:
            self._note.append_once(
                NoteRecord(
                    NOTE_STUB,
                    path=proof.relative.replace("\\", "/"),
                    detail=STUB_CLIP_NOTE,
                )
            )

    def _prove_stub(self, path: str, relative: str) -> Optional[StubProof]:
        """Return a StubProof only when every stub condition is conclusively met.

        A zero-byte file needs the completed no-media refusal and physical EOF.
        A nonzero file needs a complete bounded read (at most 4 KiB), a specific
        completed corrupt-container/premature-EOF refusal, and structural proof
        that every byte is empty/incomplete recorder MP4 metadata. Any fault or
        incomplete answer raises :class:`ClipUnreadable`, so an undecided input
        can never become an automatic omission or a loss.
        """
        try:
            info = os.lstat(path)
        except OSError as error:
            raise ClipUnreadable(
                f"'" + self._relative(path) + "' could not be checked as a stub: "
                f"{_one_line(str(error))}"
            ) from error
        if (
            not stat_module.S_ISREG(info.st_mode)
            or is_reparse_point(info)
            or int(getattr(info, "st_nlink", 1) or 1) > 1
        ):
            return None
        if not self._exact_entry_exists(path):
            raise ClipUnreadable(
                f"'{self._relative(path)}' could not be matched to its exact file "
                "entry, so it was not decided"
            )
        size = int(info.st_size)
        if size > STUB_MAX_BYTES:
            return None
        try:
            before = file_content_identity(path)
        except Exception as error:
            raise ClipUnreadable(
                f"'{self._relative(path)}' could not be identified before its "
                f"stub check: {_one_line(str(error))}"
            ) from error
        if before is None:
            raise ClipUnreadable(
                f"'{self._relative(path)}' could not be identified before its "
                "stub check, so nothing was decided"
            )
        try:
            with open(path, "rb") as handle:
                data = handle.read(STUB_MAX_BYTES + 1)
        except OSError as error:
            raise ClipUnreadable(
                f"'{self._relative(path)}' could not be read for its stub check: "
                f"{_one_line(str(error))}"
            ) from error
        if len(data) != size:
            raise ClipUnreadable(
                f"'{self._relative(path)}' changed while its stub proof was "
                "being read, so it was left undecided"
            )
        if size == 0:
            if data:
                return None
            stub_kind = "zero"
        else:
            if not mp4_metadata_only_stub_bytes(data):
                return None
            stub_kind = "metadata"
        command = build_declared_span_command(self._tool_path, path)
        try:
            outcome = self._run(command)
            complete = outcome_feed_complete(outcome)
        except (MachineToolFault, ClipUnreadable):
            raise
        except Exception as error:
            raise ClipUnreadable(
                f"the stub check of '{self._relative(path)}' could not be run "
                f"({_one_line(str(error))}), so nothing was decided"
            ) from error
        if not complete:
            try:
                detail = _one_line(
                    outcome_read_error(outcome) or "output ended early"
                )
            except Exception:
                detail = "output ended early"
            raise EvidenceUnavailable(
                f"the stub check of '{self._relative(path)}' was not complete "
                f"({detail}), so nothing was decided"
            )
        try:
            status = outcome_return_code(outcome)
            text = outcome_diagnostic(outcome).casefold()
        except Exception as error:
            raise ClipUnreadable(
                f"the stub check of '{self._relative(path)}' gave an unusable "
                f"answer ({_one_line(str(error))}), so nothing was decided"
            ) from error
        if status == 0:
            return None
        if not outcome_is_recognized_media_refusal(outcome):
            detail = _one_line(outcome_diagnostic(outcome))
            raise ClipUnreadable(
                f"the stub check of '{self._relative(path)}' ended with an "
                f"unclassified status {status}"
                + (f' ("{detail}")' if detail else "")
                + ", so nothing was decided"
            )
        markers = (
            ZERO_STUB_REFUSAL_MARKERS
            if size == 0
            else NONZERO_STUB_REFUSAL_MARKERS
        )
        if not any(marker in text for marker in markers):
            raise ClipUnreadable(
                f"the stub check of '{self._relative(path)}' refused the file "
                "without the specific no-media or corrupt-container/premature-EOF "
                "answer the stub rule requires, so it was left undecided"
            )
        try:
            after = file_content_identity(path)
        except Exception:
            after = None
        if after is None or not identity_matches(before, after):
            raise ClipUnreadable(
                f"'{self._relative(path)}' changed during its stub proof, so it "
                "was left undecided and in place"
            )
        return StubProof(
            path=path,
            relative=relative.replace("\\", "/"),
            identity=before,
            kind=stub_kind,
        )

    def _stub_identity_problem(self, proof: StubProof) -> Optional[str]:
        """Return why a proved stub must not be moved now, or None."""
        path = proof.path
        if not self._exact_entry_exists(path):
            return "its exact path is no longer the ordinary file that was proved"
        try:
            info = os.lstat(path)
        except OSError as error:
            return f"it could not be read before moving it ({_one_line(str(error))})"
        if (
            not stat_module.S_ISREG(info.st_mode)
            or is_reparse_point(info)
            or int(getattr(info, "st_nlink", 1) or 1) > 1
        ):
            return "it is no longer an ordinary single-link file"
        try:
            current = file_content_identity(path)
        except Exception:
            current = None
        if current is None:
            return "its identity could not be checked before moving it"
        if not identity_matches(proof.identity, current):
            return CHANGED_ORIGINAL_HELD_DETAIL
        return None

    def _recyclable_stub_subset(
        self, paths: Sequence[str], person_name: str
    ) -> Tuple[str, ...]:
        """Recheck exact path/identity/bytes for each proved stub before moving."""
        if self._android_policy():
            return ()
        found: List[str] = []
        seen: set = set()
        for path in paths:
            key = exact_path_key(path)
            if key in seen:
                continue
            seen.add(key)
            proof = self._stub_proofs.get(key)
            if proof is None or not os.path.exists(path):
                continue
            problem = self._stub_identity_problem(proof)
            if problem is not None:
                self._report_held_original(person_name, path, problem)
                continue
            found.append(path)
        return tuple(found)

    def _verified_stub_paths(
        self, person_name: str, *, only_active_group: bool = True
    ) -> Tuple[str, ...]:
        """Return proved stubs safe to recycle now, after identity recheck."""
        if self._android_policy():
            return ()
        active = (
            {exact_path_key(path) for path in self._active_group_paths}
            if only_active_group and self._active_group_paths
            else None
        )
        candidates = [
            proof.path
            for key, proof in list(self._stub_proofs.items())
            if active is None or key in active
        ]
        return self._recyclable_stub_subset(candidates, person_name)

    def _remember_pictureless_proof(self, path: str, relative: str) -> None:
        """Remember the identity of an audio-only broken Original for disposal."""
        try:
            identity = file_content_identity(path)
        except Exception:
            return
        if identity is None:
            return
        key = exact_path_key(path)
        self._pictureless_proofs[key] = StubProof(
            path=path,
            relative=relative.replace("\\", "/"),
            identity=identity,
            kind="pictureless",
        )
        self._disposition_identities[key] = identity

    def _recyclable_pictureless_subset(
        self, paths: Sequence[str], person_name: str
    ) -> Tuple[str, ...]:
        """Recheck exact path/identity for each audio-only Original before moving."""
        if self._android_policy():
            return ()
        found: List[str] = []
        seen: set = set()
        for path in paths:
            key = exact_path_key(path)
            if key in seen:
                continue
            seen.add(key)
            proof = self._pictureless_proofs.get(key)
            if proof is None or not os.path.exists(path):
                continue
            problem = self._stub_identity_problem(proof)
            if problem is not None:
                self._report_held_original(person_name, path, problem)
                continue
            found.append(path)
        return tuple(found)

    def _verified_pictureless_paths(
        self, person_name: str, *, only_active_group: bool = True
    ) -> Tuple[str, ...]:
        """Return proved audio-only Originals safe to recycle now."""
        if self._android_policy():
            return ()
        active = (
            {exact_path_key(path) for path in self._active_group_paths}
            if only_active_group and self._active_group_paths
            else None
        )
        candidates = [
            proof.path
            for key, proof in list(self._pictureless_proofs.items())
            if active is None or key in active
        ]
        return self._recyclable_pictureless_subset(candidates, person_name)

    def _recycle_settled_stubs(
        self, person_name: str, pending: Sequence[str]
    ) -> None:
        """Recycle settled stubs under the exact group's scoped guard."""
        if self._android_policy():
            self._recycle_settled_stubs_locked(person_name, pending)
            return
        try:
            with self._group_recording_guard(
                person_name,
                pending,
                extra_folders=self._active_folders(),
            ):
                self._recycle_settled_stubs_locked(person_name, pending)
        except _recording_exclusion().RecordingExclusionUnavailable as error:
            result = self._recording_hold_result(
                person_name, "recycling settled stub Originals", error
            )
            logger.warning(f"{person_name}: {result.reason}")

    @_guarded_mutation("recycling settled stub Originals")
    def _recycle_settled_stubs_locked(
        self, person_name: str, pending: Sequence[str]
    ) -> None:
        """Recycle proved stubs and audio-only broken Clips after a settled day."""
        if self._android_policy():
            return
        pending_keys = {exact_path_key(path) for path in pending}
        stubs = [
            path
            for path in self._verified_stub_paths(person_name)
            if exact_path_key(path) in pending_keys
        ]
        pictureless = [
            path
            for path in self._verified_pictureless_paths(person_name)
            if exact_path_key(path) in pending_keys
        ]
        disposal = stubs + pictureless
        if not disposal:
            return
        for path in disposal:
            key = exact_path_key(path)
            proof = self._stub_proofs.get(key) or self._pictureless_proofs.get(key)
            if proof is not None:
                self._disposition_identities[key] = proof.identity
        self._recycle_and_record(tuple(disposal))

    def _windows_pictureless_state(
        self, path: str, relative: str, kinds: frozenset
    ) -> bool:
        """Return True when Windows proves this Clip has no recoverable picture.

        A complete header naming no picture stream, with any non-picture stream
        or usable real sound, is conclusive: the MP4 holds only sound, so it is
        broken and its Original may go to the recycle bin. When the header names
        no streams at all and the bytes were not a proved stub, the payload is
        unknown and undecided: it blocks the group instead of becoming a loss or
        omission.
        """
        if "Video" in kinds:
            return False
        if kinds:
            self._remember_pictureless_proof(path, relative)
            self._note_byte_verdict(relative, NOTE_PICTURELESS)
            return True
        reading = self._sound_reading(path)
        if reading is not None and reading.usable:
            self._remember_pictureless_proof(path, relative)
            self._note_byte_verdict(relative, NOTE_PICTURELESS)
            return True
        # No picture stream, no sound stream, and not a proved stub: let the
        # existing ladder complete its classified reads and reach the existing
        # LOST verdict, or block on a fault/incomplete answer.
        return False

    def _survey_clip(
        self, person_name: str, path: str, name: ClipName, relative: str
    ) -> "ClipSurvey":
        """Take R0, then R1 only when R0 failed, and hold both answers.

        The picture's shape is read here too, at the survey, for every Clip whose
        picture can enter the day file. That is what lets the Day Box be fixed
        once, before the first copy, the first cut piece or the first built
        picture exists — the late picks ("the first picture kept", "the first
        unit") are gone. A Clip that holds nothing and a Picture Rescue Clip
        abstain: they never vote on the box, so their shape is never read.
        """
        steps = self._steps_for(path, person_name)
        steps.enter(RUNG_HEALTH_READ)
        healthy = self._health_read(path)
        if self._is_empty_clip(path, healthy):
            logger.info(
                f'{person_name}: "{os.path.basename(path)}" holds nothing that '
                f"was ever recorded, so it is left out of the day and its Original "
                f"goes to the bin with the day's other Clips."
            )
            # The verdict is final in the run that reached it: it is written now,
            # so a later step of this person failing can never undo it.
            self._note_byte_verdict(relative, NOTE_EMPTY)
            return ClipSurvey(
                path=path,
                relative=relative,
                name=name,
                healthy=healthy,
                empty=True,
            )
        if healthy is not None:
            return ClipSurvey(
                path=path,
                relative=relative,
                name=name,
                healthy=healthy,
                shape=self._surveyed_shape(path),
            )

        if not self._android_policy():
            # Windows picture-first: prove payload-free stubs, then apply the
            # complete no-picture-stream evidence. A picture that exists, even
            # damaged, keeps the ordinary ladder below.
            proof = self._prove_stub(path, relative)
            if proof is not None:
                self._remember_stub_proof(proof)
                logger.info(
                    f'{person_name}: "{os.path.basename(path)}" is a proved '
                    f"payload-free stub, so it is left out of the day and "
                    f"nothing is missing because of it."
                )
                return ClipSurvey(
                    path=path,
                    relative=relative,
                    name=name,
                    healthy=healthy,
                    stub=True,
                )
            kinds = self._stream_kinds(path)
            if kinds is None:
                raise ClipUnreadable(
                    f"'{relative}' could not say what streams it holds, so the "
                    "run could not classify its picture"
                )
            if self._windows_pictureless_state(path, relative, kinds):
                logger.info(
                    f'{person_name}: "{os.path.basename(path)}" holds only sound '
                    f"and no picture, so it is broken, left out of the day, and "
                    f"its Original goes to the recycle bin with the day's other "
                    f"Clips."
                )
                return ClipSurvey(
                    path=path,
                    relative=relative,
                    name=name,
                    healthy=healthy,
                    pictureless=True,
                )

        if self._android_policy() and self._sound_reader is not None:
            reading = self._sound_reading(path)
            if reading is not None and reading.broken:
                picture = self._decoded_facts(path)
                if picture is not None and picture.frame_count > 0:
                    raise CorruptSoundClip(relative, CORRUPT_SOUND_REASON)

        if self._android_policy():
            rescue_seconds = self._picture_rescue_seconds(path, healthy)
            if rescue_seconds is not None:
                logger.info(
                    f'{person_name}: "{os.path.basename(path)}" holds '
                    f"{spoken_seconds(rescue_seconds)} of real sound and no picture "
                    f"that can be kept, so it is rescued: the day file carries a black "
                    f"picture in its place."
                )
                return ClipSurvey(
                    path=path,
                    relative=relative,
                    name=name,
                    picture_rescue_seconds=rescue_seconds,
                )

        logger.info(
            f'{person_name}: "{os.path.basename(path)}" is damaged, so it is '
            f"healed rather than refused."
        )

        # R1: the tolerant read. Its answer is the only thing that tells "opens
        # but rotten" from "does not open at all", and it is also the stretch a
        # cut may work inside.
        steps.enter(RUNG_TOLERANT_READ)
        readable = self._attempt(
            f"reading '{relative}' as far as it goes",
            lambda: self._readable_prefix(path),
            None,
        )
        if readable is None:
            logger.info(
                f'{person_name}: "{os.path.basename(path)}" does not open at all, '
                f"so nothing in it can be read."
            )
        else:
            logger.info(
                f'{person_name}: "{os.path.basename(path)}" opens and can be read '
                f"for {spoken_seconds(readable)} of it; the rest is damaged."
            )
        return ClipSurvey(
            path=path,
            relative=relative,
            name=name,
            readable_seconds=readable,
            # A damaged Clip still counts once, by its Original's shape: cutting
            # never changes a picture's size, so the Original is what the day's
            # box must fit. An unreadable shape counts as unknown and widens.
            shape=self._surveyed_shape(path),
        )

    def _surveyed_shape(self, path: str) -> Optional["clip_normalizer.PictureShape"]:
        """Return this Clip's picture size, read once at the survey, or ``None``.

        A shape nobody could read is ``None``, which the box rule treats as an
        unknown shape — never as a reason to drop the Clip and never as a guess.
        """
        return self._attempt(
            f"reading the picture's shape of '{os.path.basename(path)}'",
            lambda: self._read_shape(self._tool_path, path),
            None,
        )

    @staticmethod
    def _counted_shapes(survey: Sequence["ClipSurvey"]) -> List[object]:
        """Return the shapes the Day Box is decided from.

        Counted, per person, are the picture shapes of that person's own Clips
        whose pictures can enter the day file. Three abstain, never counted and
        never "unreadable": a Clip that holds nothing (it has nothing to fit), a
        Picture Rescue Clip (its Built Picture is written in the Day Box itself),
        and anything the folder reader never offered as a Clip at all (a screen
        Clip, a file whose name fits no Clip shape). A ``None`` inside the list is
        a counted shape the survey could not read.
        """
        return [
            entry.shape
            for entry in survey
            if not (
                getattr(entry, "empty", False)
                or getattr(entry, "stub", False)
                or getattr(entry, "pictureless", False)
            )
            and getattr(entry, "picture_rescue_seconds", None) is None
        ]

    def _box_and_stretch(
        self, survey: Sequence["ClipSurvey"]
    ) -> Tuple[object, bool]:
        """Return the Day Box this person's survey fixes, and whether it stretches.

        The box is fixed here, once, and the stretch answer is taken with it: the
        day note warns only when at least one counted picture's proportions really
        differed from that box, so an exact-match day stays quiet. A square day is
        the bars day, never the stretch day.
        """
        shapes = self._counted_shapes(survey)
        box = clip_normalizer.pick_day_box(shapes)
        stretched = False
        if box.width != box.height:
            stretched = any(
                shape is not None
                and shape.width * box.height != shape.height * box.width
                for shape in shapes
            )
        return box, stretched

    def _remember_day_look(
        self,
        person_name: str,
        box,
        stretched: bool,
        copied: bool = False,
        built: bool = True,
    ) -> None:
        """Keep what this run knows about a day file it has just finished.

        The Picture line is measured from the file itself, so this is never a
        replacement for that read: it only carries the two things the file cannot
        say — whether the picture was the one copied untouched, and whether the
        survey found a picture whose proportions really changed. A day the run
        only read has no entry here, and so gets its measured facts with no story.
        """
        self._day_looks[person_name] = DayLook(
            box=box,
            stretched=bool(stretched),
            copied=bool(copied),
            built=bool(built),
        )

    def _media_identity(self, path: str) -> "PictureIdentity":
        """Return the frame and codec one file's own header names, or nothing.

        This is the cheap read the Picture line uses: the header is asked for
        without an output, so the file is never decoded for a question about its
        size. A header that will not print leaves both facts unlearned, which the
        line says honestly rather than inventing.
        """
        try:
            outcome = self._attempt(
                f"reading the picture's frame and codec of '{os.path.basename(path)}'",
                lambda: self._run(build_declared_span_command(self._tool_path, path)),
                None,
            )
        except ClipUnreadable:
            return PictureIdentity()
        if outcome is None:
            return PictureIdentity()
        try:
            return picture_identity_from_outcome(outcome)
        except EvidenceUnavailable:
            return PictureIdentity()

    def _from_survey(
        self,
        person_name: str,
        survey: Sequence["ClipSurvey"],
        scratch: List[str],
        box: Optional[object] = None,
        stretched: bool = False,
    ) -> HealedPerson:
        """Take every surveyed Clip through the rungs that write, and admit units.

        This is the half of the ladder that copies: R4's rebuild, R2's cut, R3's
        drop, R3s's sound rescue and R5's drop. It is a separate step from the
        survey only because the survey must be finished, and the room it implies
        asked about, before the first copy of a damaged Clip is written.

        *box* is the Day Box the survey fixed, and it is the one box every write
        of this day uses — a rescued Clip's black picture included, which is why
        the rescues wait until the survey is done rather than being built among
        the copies. *stretched* is the survey's answer to "did any counted picture
        really change shape", carried for the day note. When *box* is omitted the
        old late pick is used (the kept pictures' own shapes), which keeps a
        caller that surveyed nothing on the shape it always had.

        The units come back in recording order, because that is the order the day
        is built in and a person's Clips are not necessarily in it.
        """
        clips: List[Optional[HealedClip]] = []
        # Clips whose black picture is built after the others, because the whole
        # day has one box and that box is fixed by the survey.
        pending: List[Tuple[int, "ClipSurvey", HealedClip]] = []
        for entry in survey:
            if entry.empty:
                # An Empty Clip is settled at the health read: it yields no unit,
                # so the day file does not contain it, and the note names it once
                # the day file has passed. Its Original is carried here so it can
                # go to the bin with the day's other Originals.
                clips.append(HealedClip(relative=entry.relative, empty=True))
                continue
            if entry.stub:
                clips.append(HealedClip(relative=entry.relative, stub=True))
                continue
            if entry.pictureless:
                clips.append(HealedClip(relative=entry.relative, pictureless=True))
                continue
            if entry.picture_rescue_seconds is not None:
                # The health read's rescue answer: real sound, no picture that can
                # be kept. The unit is built below, once the day's box is known.
                pending.append(
                    (
                        len(clips),
                        entry,
                        HealedClip(
                            relative=entry.relative,
                            picture_rescue_seconds=entry.picture_rescue_seconds,
                        ),
                    )
                )
                clips.append(None)
                continue
            if entry.healthy is not None:
                # R0 is the whole cost of a healthy Clip: it never enters the ladder.
                unit = PreparedClip(
                    path=entry.path,
                    name=entry.name,
                    facts=self._facts_from_measurement(
                        entry.path, entry.healthy, shape=entry.shape
                    ),
                )
                clips.append(HealedClip(relative=entry.relative, units=(unit,)))
                continue
            outcome = self._heal_clip(person_name, entry, scratch, survey)
            if outcome.picture_rescue_seconds is not None:
                # The ladder ended in a drop, but the Clip's sound is real: it is
                # rescued instead, and nothing of it is thrown away.
                pending.append((len(clips), entry, outcome))
                clips.append(None)
            else:
                clips.append(outcome)

        if box is None:
            # No survey handed a box in: fall back to the pictures that were
            # really kept, which is the shape every earlier caller relied on.
            standing = sorted(
                (unit for clip in clips if clip is not None for unit in clip.units),
                key=lambda unit: clip_moment(unit.name),
            )
            box = clip_normalizer.pick_day_box(
                [unit.facts.shape for unit in standing]
            )
        for index, entry, answer in pending:
            clips[index] = self._rescue_clip(
                person_name, entry, answer, scratch, box
            )

        built = [clip for clip in clips if clip is not None]
        units = [unit for clip in built for unit in clip.units]
        units.sort(key=lambda unit: clip_moment(unit.name))
        return HealedPerson(
            units=tuple(units),
            clips=tuple(built),
            box=box,
            stretched=stretched,
        )

    def _heal_clip(
        self,
        person_name: str,
        entry: "ClipSurvey",
        scratch: List[str],
        survey: Sequence["ClipSurvey"] = (),
    ) -> HealedClip:
        """Take one damaged Clip through the rest of the ladder.

        Every file a rung writes is added to *scratch*, and this method also owns
        the moment each of them goes: a rebuild that turns out to be spent is
        deleted before the same Clip is cut, and a Clip that ends `LOST` leaves
        nothing behind at all. The pieces of a Clip that *is* admitted stay,
        because they are the units the day file will be assembled from.

        The order is the one the design pins. R4 is offered first, and only to a
        Clip that does not open at all: the picture bytes are on disk and intact,
        so a missing index is the disease, and the repair is to rebuild that index
        against a healthy Clip of the same recording. A Clip that opens and is
        rotten has an index; its disease is the rot, and the cut is its rung.

        R4 answers with the Clip's whole healed record when it lands, because its
        three outcomes are three different marks. When it does not land, the ladder
        carries on at R2/R3 on whatever could be read.
        """
        path = entry.path
        name = entry.name
        relative = entry.relative
        readable = entry.readable_seconds
        before = len(scratch)

        try:
            rebuilt = self._index_rebuild_rung(
                person_name, path, name, relative, readable, scratch, survey
            )
        except (
            IndexRebuildToolGone,
            LadderExhausted,
            RepairUnavailable,
            ClipUnreadable,
            tool_watchdog.ToolWentSilent,
        ):
            # A machine fault, an unavailable repair capability, an unanswered
            # read and a ladder that must not go further all reach the person's
            # step. None of them becomes "nothing could be rebuilt".
            raise
        except Exception as error:  # a rung that fails is a fact, not a crash
            logger.warning(
                f"rebuilding the picture index of '{relative}' failed ({error}); "
                f"the ladder moves on."
            )
            rebuilt = None
        if rebuilt is not None:
            if rebuilt.lost:
                # R5 is where a Clip that yielded nothing ends, whichever rung
                # got it there — unless its sound is real, and then it is rescued
                # instead of dropped.
                rescue = self._rescue_answer(
                    person_name, path, relative, declared=None
                )
                if rescue is not None:
                    return rescue
                self._steps_for(path).enter(RUNG_DROP)
                self._note_byte_verdict(relative, NOTE_LOST)
            return rebuilt

        # The rebuild was spent without an answer, so whatever it wrote is a copy
        # that will not be used: it goes now, before the same Clip is cut. That is
        # what bounds the reserve at one copy per Clip — never two.
        self._drop_scratch(scratch, before)

        # R2, R3 and R3s: cut, drop the damaged piece, rescue a rotten sound.
        declared = self._attempt(
            f"asking '{relative}' how long it recorded",
            lambda: self._declared_span(path),
            None,
        )
        units, kept_seconds, silence_built = self._cut_and_admit(
            person_name, path, name, relative, readable, scratch
        )

        if not units:
            # R5's last look: a Clip whose picture cannot be kept but whose sound
            # is real becomes a black unit, so only a Clip that really holds
            # nothing readable is ever dropped.
            rescue = self._rescue_answer(
                person_name, path, relative, declared=declared
            )
            if rescue is not None:
                self._drop_scratch(scratch, before)
                return rescue
            if (
                readable is None
                and self._repair is not None
                and not self._repair.can_rebuild()
            ):
                # The local cut and sound rescue were both tried and neither
                # could read anything. Rebuilding a missing or unreadable index
                # could still recover this Clip, so an unavailable repair
                # capability leaves the person unfinished with no verdict.
                self._drop_scratch(scratch, before)
                raise RepairUnavailable(
                    f"'{relative}' will not open and could still need index "
                    "repair, but index repair is disabled on this Android setup. "
                    "The Clip and its Original were left untouched and no verdict "
                    "was recorded; enable a proved index repair tool and rerun"
                )
            # R5: the Clip is dropped, whole and untouched. Nothing of it is in
            # the day, so it is named and left exactly where it lies — and the
            # pieces this Clip's cut wrote are deleted at its end, because
            # nothing from it enters the day file.
            self._steps_for(path).enter(RUNG_DROP)
            self._drop_scratch(scratch, before)
            logger.info(
                f'{person_name}: "{os.path.basename(path)}" could not be '
                f"salvaged; it is left untouched and the day file does not "
                f"contain it."
            )
            self._note_byte_verdict(relative, NOTE_LOST)
            return HealedClip(relative=relative, cut=True, lost=True)

        # Missing Time is what the container declared as recorded, less what the
        # admitted pieces really hold. A Clip whose header declares nothing has
        # no honest figure beyond its pieces, so nothing is invented.
        missing = 0.0
        if declared is not None:
            missing = max(0.0, declared - kept_seconds)
        logger.info(
            f'{person_name}: {len(units)} piece(s) of '
            f'"{os.path.basename(path)}" are kept; '
            f"{spoken_seconds(missing)} is missing."
        )
        return HealedClip(
            relative=relative,
            units=tuple(units),
            missing_seconds=missing,
            cut=True,
            silence_built=silence_built,
        )

    def _rescue_answer(
        self,
        person_name: str,
        path: str,
        relative: str,
        declared: Optional[float],
    ) -> Optional["HealedClip"]:
        """Return the Clip's rescue answer when its sound is real, else ``None``.

        This is the last gate before a drop. A Clip whose picture could not be
        kept at all and whose sound really decodes is not lost: its sound is
        kept and a black picture is built at its length. What the Clip's own
        header declared, less that kept sound, is Missing Time — the picture time
        that was really dropped — never a figure invented from the sound.
        """
        seconds = self._real_sound_seconds(path)
        if seconds is None:
            return None
        if not self._android_policy():
            # Windows picture-first: an MP4 with real sound and no recoverable
            # picture is broken. It is omitted from the day and its Original
            # goes to the recycle bin with the day's other Clips.
            self._remember_pictureless_proof(path, relative)
            self._note_byte_verdict(relative, NOTE_PICTURELESS)
            logger.info(
                f'{person_name}: "{os.path.basename(path)}" holds '
                f"{spoken_seconds(seconds)} of real sound and no picture that can "
                f"be kept, so it is broken, left out of the day, and its Original "
                f"goes to the recycle bin with the day's other Clips."
            )
            return HealedClip(
                relative=relative,
                missing_seconds=0.0,
                pictureless=True,
            )
        if declared is None:
            declared = self._declared_span(path)
        missing = 0.0
        if declared is not None:
            missing = max(0.0, declared - seconds)
        logger.info(
            f'{person_name}: "{os.path.basename(path)}" holds '
            f"{spoken_seconds(seconds)} of real sound and no picture that can be "
            f"kept, so it is rescued rather than dropped: the day file carries a "
            f"black picture in its place."
        )
        return HealedClip(
            relative=relative,
            cut=True,
            missing_seconds=missing,
            picture_rescue_seconds=seconds,
        )

    def _rescue_clip(
        self,
        person_name: str,
        entry: "ClipSurvey",
        answer: "HealedClip",
        scratch: List[str],
        box,
    ) -> "HealedClip":
        """Build one rescued Clip's black picture and make it an ordinary unit.

        The picture is built at the sound's own length, in the day's box and at
        the day's rate, then checked as a unit before it may enter the day. The
        built file is the ladder's scratch and its Original is the path a later
        step may recycle, exactly as a salvaged piece is.

        A tool that refuses to write the picture is a machine fault, not a
        verdict on the Clip: it stops this person's day with everything as it was
        found rather than dropping material that is really there.
        """
        from . import cleanup_checks

        path = entry.path
        relative = entry.relative
        name = entry.name
        seconds = answer.picture_rescue_seconds
        folder = os.path.dirname(path)
        built_path = os.path.join(
            folder,
            f"{self._scratch_prefix()}black-{os.path.basename(path)}",
        )
        self._remove_quietly(built_path)
        self._register_owned_scratch(built_path)
        try:
            encoder = self._choose_encoder()
        except (clip_normalizer.NoEncoderAvailable, OSError) as error:
            raise PictureRescueFailed(
                f"the Built Picture of '{relative}' could not be written: "
                f"{_one_line(str(error))}",
                kind="write",
            ) from error

        def write(command_to_run) -> Optional[Failure]:
            """Write the Built Picture with the command it was given."""
            try:
                outcome = self._watch(
                command_to_run, discard=(built_path,), expect_progress=True
            )
            except (OSError, MachineToolFault) as error:
                self._remove_quietly(built_path)
                return Failure(plain=_one_line(str(error)))
            if not outcome_succeeded(outcome) or not self._has_content(built_path):
                self._remove_quietly(built_path)
                return Failure(plain=_one_line(outcome_diagnostic(outcome)))
            return None

        def inspect_written():
            """Read the Built Picture from scratch and judge it as a unit."""
            verdict = cleanup_checks.measure_twice(
                lambda: cleanup_checks.measure_file(
                    self._tool_path,
                    built_path,
                    self._checked_watch,
                    shape_reader=self._read_shape,
                    sound_reader=self._sound_reader,
                ),
                cleanup_checks.check_unit,
            )
            if verdict.passed and verdict.measurement is not None:
                return None, verdict.measurement
            unavailable = bool(
                getattr(verdict.measurement, "clock_problem", "")
                and verdict.failed == cleanup_checks.ROW_U4
            )
            problem = ProofProblem(
                sentence=(
                    f"the Built Picture of '{relative}' did not pass its own "
                    f"check ({verdict.failed}: {verdict.reason})"
                ),
                stage=STAGE_BUILT_PICTURE,
                verdict=verdict.verdict,
                measurement=verdict.measurement,
                unavailable=unavailable,
                detail=self._check_diagnostic(
                    verdict.verdict,
                    STAGE_BUILT_PICTURE,
                    verdict.measurement,
                ),
            )
            return problem, verdict.measurement

        if built_path not in scratch:
            scratch.append(built_path)
        outcome = _ScratchRepairAttempt(
            person_name=person_name,
            route=_SCRATCH_ROUTE_BUILT_PICTURE_ANDROID,
            artifact=built_path,
            build_command=lambda target: self._build_black_picture_command(
                path,
                built_path,
                seconds,
                clip_moment(name),
                box,
                encoder,
                sound_seconds=target,
            ),
            write=write,
            inspect=inspect_written,
            discard_failed=lambda: self._remove_quietly(built_path),
        ).run()
        repaired = False
        measured = outcome.measured
        if outcome.stop == "write_failed":
            raise PictureRescueFailed(
                f"the Built Picture of '{relative}' could not be written: "
                f"{outcome.write_problem.plain}",
                kind="write",
            )
        if outcome.stop == "unavailable":
            checked = outcome.checked
            detail = checked.detail or (
                outcome.decision.reason if outcome.decision is not None else ""
            )
            raise PictureRescueFailed(
                say_plainly(
                    f"{checked.sentence}; the proof was unavailable at the "
                    f"{STAGE_BUILT_PICTURE}, so no targeted rewrite was attempted",
                    detail,
                ),
                kind="unavailable",
            )
        if outcome.stop == "rewrite_failed":
            rewrite_problem = outcome.rewrite_problem
            if outcome.write_failed:
                raise PictureRescueFailed(
                    say_plainly(
                        f"the Built Picture of '{relative}' was written, but its "
                        f"one targeted rewrite could not be written: "
                        f"{rewrite_problem.plain}",
                        rewrite_problem.detail,
                    ),
                    kind="write",
                )
            raise PictureRescueFailed(
                say_plainly(
                    f"the Built Picture of '{relative}' was written but refused "
                    f"its own check after one targeted rewrite: "
                    f"{rewrite_problem.plain}",
                    rewrite_problem.detail,
                ),
                kind="refused",
            )
        if outcome.stop == "no_target":
            checked = outcome.checked
            raise PictureRescueFailed(
                say_plainly(
                    f"{checked.sentence}; no targeted rewrite was possible "
                    f"({outcome.decision.reason})",
                    checked.detail,
                ),
                kind="refused",
            )
        repaired = outcome.stop == "rewritten"

        self._remember_unit(built_path, measured)
        unit = PreparedClip(
            path=built_path,
            name=name,
            facts=self._facts_from_measurement(built_path, measured),
            origin=path,
        )
        if repaired:
            message = (
                f"{person_name}: the Built Picture under "
                f"'{os.path.basename(path)}' was written but refused its own "
                f"check; its sound was rewritten once to the proved picture end "
                f"and the replacement passed every check."
            )
            logger.info(message)
            self._run_messages.append(message)
        logger.info(
            f'{person_name}: a Built Picture of {spoken_seconds(seconds)} was '
            f'built under "{os.path.basename(path)}"\'s real sound, in the day\'s '
            f"own box."
        )
        return HealedClip(
            relative=relative,
            units=(unit,),
            missing_seconds=answer.missing_seconds,
            cut=answer.cut,
            picture_built=True,
        )

    def _health_read(self, path: str):
        """Return what R0 measured for a healthy Clip, or ``None`` when damaged.

        The health read is the ordinary decode, with the damage detector armed:
        every picture the decoder could produce, and its own status saying
        whether any of them could not be read. A Clip is damaged when that
        detection fires, when no picture came out at all, or when its sound bytes
        are garbage.

        A read the tool never answered is not damage: it is the unknown answer, so
        :class:`ClipUnreadable` is raised and the person's day stops before any
        verdict is reached. Only an answer that really came back is judged here.

        The agreement rows (a picture count against its own recording time) are
        deliberately **not** applied here. Those families — a picture laid on a
        different frame grid, a length that drifts by a fraction of a second —
        were never damage, and sending them through a cut would re-encode good
        pictures for nothing. They are judged where they always were: against the
        day file the Clip becomes.
        """
        from . import cleanup_checks

        faults: List[str] = []

        def watched(command):
            """Run one read; remember a tool that could not answer it."""
            try:
                outcome = self._watch_run(command)
                self._classify_read_outcome(command, outcome)
                return outcome
            except tool_watchdog.ToolWentSilent:
                raise
            except Exception as error:  # a machine fault, remembered below
                faults.append(_one_line(str(error)))
                raise

        measured = self._attempt(
            f"reading '{self._relative(path)}' to see whether it is whole",
            lambda: cleanup_checks.measure_file(
                self._tool_path,
                path,
                watched,
                shape_reader=self._read_shape,
                sound_reader=self._sound_reader,
                continuous_picture_clock=self._continuous_picture_clock(),
            ),
            None,
        )
        if measured is None and faults:
            raise ClipUnreadable(
                f"'{self._relative(path)}' could not be read when the run asked "
                f"whether it holds anything, so nothing was decided about it"
            )
        if measured is not None:
            self._remember_unit(path, measured)
            if measured.damaged or measured.decode_failures:
                return None
            if measured.pictures <= 0:
                return None
            if measured.sound == cleanup_checks.SOUND_BROKEN:
                return None
        return measured

    # ------------------------------------------------------------------
    # The fourth answer: a Clip that holds nothing
    # ------------------------------------------------------------------

    def _is_empty_clip(self, path: str, measured) -> bool:
        """Return True when the whole Clip holds nothing that was ever recorded.

        This is R0's fourth answer, taken before any ladder rung and never for a
        stretch of a Clip. A Clip is empty only when its picture is empty **and**
        its sound is empty:

        * the picture is empty when no picture stream is there at all, or when at
          least 95 % of its own length is black and it is frozen from its first
          frame (:meth:`_picture_holds_nothing`);
        * the sound is empty when no sound stream is there at all, or when its
          loudest moment is at or below -80 dB (:meth:`_sound_holds_nothing`).

        *measured* is R0's answer, or ``None`` when the ordinary read produced no
        picture. A Clip whose picture exists but will not decode is damaged, not
        empty: damage belongs to the ladder, and only a Clip with no picture
        stream at all is answered here without a picture read.

        The sound's peak is asked for first, because a real Clip's peak is what
        keeps it — and a full picture decode is then never paid for. A Clip that
        holds nothing is the only one whose blackness is ever measured.

        A probe that could not be answered raises :class:`ClipUnreadable`: the
        question was never put, so no answer about the Clip may be invented.
        """
        if self.empty_clips != EMPTY_CLIPS_DROP:
            # The `keep` answer is the behaviour every earlier release had: such
            # Clips are never named, never dropped, and ride into the day file.
            return False

        if measured is None:
            kinds = self._stream_kinds(path)
            if kinds is None:
                raise ClipUnreadable(
                    f"'{self._relative(path)}' could not say what streams it "
                    f"holds, so the run could not tell whether a picture is there"
                )
            if "Video" in kinds:
                # A picture is there and it would not decode: that is damage, and
                # the ladder owns it.
                return False
            return self._sound_holds_nothing(path, None)

        if not self._sound_holds_nothing(path, measured):
            return False
        return self._picture_holds_nothing(path, measured.recording_seconds)

    def _sound_holds_nothing(self, path: str, measured) -> bool:
        """Return True when *path*'s sound is silence, or there is none at all.

        A sound whose bytes are corrupt is never called empty: it is a damaged
        Clip's problem, and calling it "nothing was ever recorded" would hide real
        rot. An answer nobody could measure is not silence either: a failed read
        raises :class:`ClipUnreadable`, and a peak the sound probe never reported
        means silence cannot be decided, so the answer is "not silence" and no
        Clip is ever left out on a question nobody answered.
        """
        from . import cleanup_checks

        if measured is None:
            reading = self._sound_reading(path)
            if reading is None:
                raise ClipUnreadable(
                    f"'{self._relative(path)}' could not be decoded for its "
                    f"sound, so the run could not tell silence from a fault"
                )
            if reading.broken:
                return False
            if not reading.usable:
                return True
        else:
            if measured.sound == cleanup_checks.SOUND_BROKEN:
                return False
            if measured.sound == cleanup_checks.SOUND_ABSENT:
                return True
        return peak_says_silence(self._sound_peak(path))

    def _picture_holds_nothing(self, path: str, length_seconds: float) -> bool:
        """Return True when *path*'s picture is black and never changed."""
        content = self._picture_content(path, length_seconds)
        if content is None:
            return False
        return content.holds_nothing(length_seconds)

    def _picture_rescue_seconds(self, path: str, measured) -> Optional[float]:
        """Return the sound's length when this Clip needs a Picture Rescue.

        This is the health read's answer for a Clip whose picture cannot be kept
        **at all** while its sound is real: no picture stream is there, or the
        picture stream produced no frame. ``None`` means the ladder owns the Clip:

        * a picture that decoded more than zero frames is a picture, whatever it
          is: a healthy unit, or damage;
        * damage keeps its own rung, because a cut may still keep some pictures,
          and the rescue is offered only when the ladder ends in a drop;
        * an answer nobody could take is never read as "no picture", so a failed
          stream read or a failed sound read raises :class:`ClipUnreadable`.
        """
        if measured is not None:
            return None
        kinds = self._stream_kinds(path)
        if kinds is None:
            raise ClipUnreadable(
                f"'{self._relative(path)}' could not say what streams it holds, "
                f"so the run could not tell a pictureless Clip from a fault"
            )
        if "Video" in kinds:
            stored = self._measured_unit(path)
            if stored is None or stored.damaged or stored.pictures > 0:
                return None
        return self._real_sound_seconds(path)

    def _real_sound_seconds(self, path: str) -> Optional[float]:
        """Return how much real sound *path* holds, or ``None`` when it holds none.

        Real sound is the sound decode's own proof: it ended cleanly and produced
        more than nothing. Corrupt bytes are never real sound, and neither is an
        empty track — those belong to the ladder and to the Empty Clip test. A
        sound read the tool never answered raises :class:`ClipUnreadable`.
        """
        reading = self._sound_reading(path)
        if reading is None:
            raise ClipUnreadable(
                f"'{self._relative(path)}' could not be decoded for its sound, so "
                f"the run could not tell real sound from a fault"
            )
        if not reading.usable:
            return None
        return reading.seconds

    def _picture_content(
        self, path: str, length_seconds: float
    ) -> Optional[PictureContent]:
        """Return what *path*'s picture shows, or ``None`` when it could not be read."""
        command = build_picture_content_command(self._tool_path, path)
        outcome = self._attempt(
            f"looking at what '{self._relative(path)}' shows",
            lambda: self._watch_run(command),
            None,
        )
        if outcome is None:
            raise ClipUnreadable(
                f"'{self._relative(path)}' could not be decoded for what its "
                f"picture shows, so the run could not tell black from a fault"
            )
        self._classify_read_outcome(command, outcome)
        content = picture_content_from_outcome(outcome, length_seconds)
        return_code = outcome_return_code(outcome)
        if return_code != 0 and (_is_bounded(outcome) or content is not None):
            raise EvidenceUnavailable(
                f"the picture content report for '{self._relative(path)}' "
                f"ended with an error (status {return_code})"
            )
        return content

    def _sound_reading(self, path: str) -> Optional[SoundReading]:
        """Return what *path*'s sound-only decode proves, or ``None`` on a fault."""
        if self._sound_reader is not None:
            try:
                return self._sound_reader(self._tool_path, path)
            except OSError as error:
                raise MachineToolFault(
                    f"the sound decode of '{os.path.basename(path)}' could not "
                    f"be started or run: {_one_line(str(error))}"
                ) from error
        command = build_sound_facts_command(self._tool_path, path)
        outcome = self._attempt(
            f"reading '{self._relative(path)}' to hear whether it holds anything",
            lambda: self._watch_run(command),
            None,
        )
        if outcome is None:
            return None
        self._classify_read_outcome(command, outcome)
        return sound_reading_from_outcome(outcome)

    def _sound_peak(self, path: str) -> Optional[float]:
        """Return the loudest moment of *path*'s sound in dB, or ``None``."""
        command = build_sound_peak_command(self._tool_path, path)
        outcome = self._attempt(
            f"measuring how loud '{self._relative(path)}' gets",
            lambda: self._watch_run(command),
            None,
        )
        if outcome is None:
            raise ClipUnreadable(
                f"'{self._relative(path)}' could not be decoded for how loud it "
                f"gets, so the run could not tell silence from a fault"
            )
        self._classify_read_outcome(command, outcome)
        peak = sound_peak_from_outcome(outcome)
        return_code = outcome_return_code(outcome)
        if return_code != 0 and (_is_bounded(outcome) or peak is not None):
            raise EvidenceUnavailable(
                f"the loudness report for '{self._relative(path)}' ended with "
                f"an error (status {return_code})"
            )
        return peak

    def _stream_kinds(self, path: str) -> Optional[frozenset]:
        """Return the stream kinds *path*'s own header names, or ``None`` on a fault.

        ``None`` is the unknown answer: the header read could not be run at all,
        so nothing was learned about the streams. It is never read as "there is no
        picture": that would turn a machine fault into a verdict about the Clip.
        An empty set is a real answer — the tool opened the file and named no
        streams — and the ladder owns such a Clip.
        """
        command = build_declared_span_command(self._tool_path, path)
        outcome = self._attempt(
            f"asking '{self._relative(path)}' what streams it holds",
            lambda: self._run(command),
            None,
        )
        if outcome is None:
            return None
        self._classify_read_outcome(command, outcome)
        return stream_kinds_from_outcome(outcome)

    def _remember_unit(self, path: str, measured) -> None:
        """Keep the numbers *path*'s own decode just reported, for this run."""
        self._measured_units[exact_path_key(path)] = measured

    def _measured_unit(self, path: str):
        """Return *path*'s measured numbers, decoding it only the first time.

        A settled file does not change inside one run, so the survey's own
        measurement of a Clip answers every later question about it — including
        the Fixed Copy check, which compares a copy against exactly those
        numbers. A file nobody has read yet is read here.
        """
        from . import cleanup_checks

        key = exact_path_key(path)
        found = self._measured_units.get(key)
        if found is not None:
            return found
        measured = self._attempt(
            f"reading '{self._relative(path)}' before judging the copy",
            lambda: cleanup_checks.measure_file(
                self._tool_path,
                path,
                self._watch,
                shape_reader=self._read_shape,
                sound_reader=self._sound_reader,
                continuous_picture_clock=self._continuous_picture_clock(),
            ),
            None,
        )
        if measured is not None:
            self._measured_units[key] = measured
        return measured

    def _readable_prefix(self, path: str) -> Optional[float]:
        """Return where a damaged Clip's readable picture stops, or ``None``.

        ``None`` is the "does not open at all" disease: the tolerant read printed
        no picture count, so there is no stretch to cut and nothing to salvage
        without an index rebuild. A complete media refusal answers ``None``; a
        launch fault, broken feed or unclassified exit raises instead.
        """
        command = build_tolerant_read_command(self._tool_path, path)
        try:
            outcome = self._run(command)
        except MachineToolFault as error:
            raise MachineToolFault(
                f"the tolerant read of '{os.path.basename(path)}' could not be "
                f"run: {error}"
            ) from error
        if self._android_policy():
            facts = decoded_facts_from_outcome(outcome)
            if facts is None or facts.frame_count <= 0:
                return None
            return_code = outcome_return_code(outcome)
            if return_code not in (0, 69):
                raise EvidenceUnavailable(
                    f"the tolerant read of '{os.path.basename(path)}' ended with an "
                    f"error (status {return_code})"
                )
            return facts.seconds
        self._classify_read_outcome(command, outcome)
        facts = decoded_facts_from_outcome(outcome)
        return_code = outcome_return_code(outcome)
        if facts is None:
            if return_code == 0:
                raise EvidenceUnavailable(
                    f"the tolerant read of '{os.path.basename(path)}' printed no "
                    "picture count, so nothing was decided about the Clip"
                )
            return None
        if return_code not in (0, 69):
            raise EvidenceUnavailable(
                f"the tolerant read of '{os.path.basename(path)}' ended with an "
                f"error (status {return_code})"
            )
        if facts.frame_count <= 0:
            return None
        return facts.seconds

    def _declared_span(self, path: str) -> Optional[float]:
        """Return how long the Clip's own header says it recorded, or ``None``.

        Read once per file per run: the header of a settled Clip does not change,
        and the day's own accounting asks every Clip for it.
        """
        key = exact_path_key(path)
        if key in self._declared_spans:
            return self._declared_spans[key]
        command = build_declared_span_command(self._tool_path, path)
        outcome = self._run(command)
        self._classify_read_outcome(command, outcome)
        span = declared_span_from_outcome(outcome)
        self._declared_spans[key] = span
        return span

    @staticmethod
    def _stable_file_key(path: str) -> tuple:
        """Return the stable identity a valid source-time cache is keyed by."""
        absolute = exact_path_key(path)
        try:
            stat = os.stat(path)
        except OSError:
            return (absolute, None, None)
        return (absolute, stat.st_size, stat.st_mtime_ns)

    def _source_timing(self, path: str):
        """Return one healthy Original Clip's exact source-time facts.

        Valid facts are reused within this run only for the same stable file
        identity, so the proof before promotion and after promotion asks the
        same question once. A missing or failed measurement is never cached; it
        becomes an unusable answer that D7 reports as unverified source time.
        Tool start failures, errors, malformed evidence and timeouts are caught
        here and never escape as a run-ending exception.
        """
        from . import cleanup_checks

        key = self._stable_file_key(path)
        cached = self._source_timings.get(key)
        if cached is not None:
            return cached
        try:
            header_outcome = self._run(
                build_source_header_command(self._tool_path, path)
            )
            header_status = outcome_return_code(header_outcome)
            if header_status != 0:
                timing = cleanup_checks.SourceTiming(
                    problem=(
                        "the source header probe failed "
                        f"(status {header_status})"
                    )
                )
            else:
                header = source_header_from_outcome(header_outcome)
                packet_outcome = self._run(
                    build_source_packets_command(self._tool_path, path)
                )
                packet_status = outcome_return_code(packet_outcome)
                if packet_status != 0:
                    timing = cleanup_checks.SourceTiming(
                        problem=(
                            "the picture packet probe failed "
                            f"(status {packet_status})"
                        )
                    )
                else:
                    packets = source_packets_from_outcome(packet_outcome)
                    audio_packets = None
                    audio_problem = ""
                    if header.audio_seen:
                        audio_outcome = self._run(
                            build_source_audio_packets_command(
                                self._tool_path, path
                            )
                        )
                        audio_status = outcome_return_code(audio_outcome)
                        if audio_status != 0:
                            audio_problem = (
                                "the sound packet probe failed "
                                f"(status {audio_status})"
                            )
                        else:
                            try:
                                audio_packets = source_packets_from_outcome(
                                    audio_outcome
                                )
                            except Exception as error:
                                audio_problem = (
                                    "the sound packet timing was unavailable "
                                    f"({_one_line(str(error))})"
                                )
                    if audio_problem:
                        timing = cleanup_checks.SourceTiming(
                            problem=audio_problem
                        )
                    else:
                        timing = cleanup_checks.build_source_timing(
                            header,
                            packets,
                            audio_packets,
                            allow_missing_declaration=self._android_policy(),
                            allow_empty_sound_packets=self._android_policy(),
                            allow_small_picture_glitch=True,
                        )
                        if (
                            not self._android_policy()
                            and timing.may_use_presentation_proof
                        ):
                            corrected = self._corrected_presentation_timing(
                                path, header, packets, audio_packets
                            )
                            if corrected is not None:
                                timing = corrected
        except Exception as error:  # tool gone, failed, timeout or bad evidence
            logger.warning(
                f"Could not measure exact source timing of "
                f"'{os.path.basename(path)}' ({_one_line(str(error))})."
            )
            timing = cleanup_checks.SourceTiming(
                problem=(
                    "the source timing could not be measured "
                    f"({_one_line(str(error))})"
                )
            )
        if timing.usable:
            self._source_timings[key] = timing
        return timing

    def _corrected_presentation_timing(
        self, path, header, packets, audio_packets
    ):
        """Retry a picture-interval refusal through verified MP4 presentation.

        Returns the rebuilt source timing only after the selected track's
        complete decode/composition tables, edit mapping, and bounded one-to-one
        match with decoded presented pictures all hold. Any refusal or tool
        failure leaves the original strict refusal in place.
        """
        from . import cleanup_checks
        from . import source_mp4_timing

        try:
            timeline = source_mp4_timing.read_picture_presentation_timeline(
                path, getattr(header, "video_time_base", None)
            )
            if timeline.picture_count != getattr(packets, "count", 0):
                raise source_mp4_timing.PresentationTimelineRefused(
                    "the proved picture count did not match the packet report"
                )
            frame_outcome = self._run(
                build_source_picture_frames_command(self._tool_path, path)
            )
            if outcome_return_code(frame_outcome) != 0:
                raise source_mp4_timing.PresentationTimelineRefused(
                    "the decoded picture timing probe failed"
                )
            frames = source_picture_frames_from_outcome(frame_outcome)
            if (
                frames.count != timeline.picture_count
                or frames.first_pts != timeline.first_start_ticks
                or frames.last_pts != timeline.last_start_ticks
                or frames.sequence_digest != timeline.sequence_digest
            ):
                raise source_mp4_timing.PresentationTimelineRefused(
                    "the decoded presented pictures did not match one-to-one"
                )
            corrected_packets = presentation_packets_evidence(timeline)
            return cleanup_checks.build_source_timing(
                header,
                corrected_packets,
                audio_packets,
                allow_missing_declaration=self._android_policy(),
                allow_empty_sound_packets=self._android_policy(),
                allow_small_picture_glitch=True,
            )
        except Exception as error:
            logger.info(
                "Corrected picture presentation timing was refused for '%s' (%s).",
                os.path.basename(path),
                _one_line(str(error)),
            )
            return None

    def _cut_and_admit(
        self,
        person_name: str,
        path: str,
        name: ClipName,
        relative: str,
        readable_seconds: Optional[float],
        scratch: List[str],
        source: Optional[str] = None,
    ) -> Tuple[List[PreparedClip], float, bool]:
        """Cut a damaged Clip into pieces and admit the ones that are clean.

        Returns the admitted units, the picture time they keep, and whether the
        sound rescue had to build silence for any of them. A Clip that does not
        open yields nothing here: there is no stretch to cut, so the ladder's
        next rung is the drop.

        *path* is the Original Clip, which is what every unit carries as its
        origin. *source* is the file the bytes really come from when that is not
        the Original itself — a rebuilt index whose Clip was still rotten, say.
        Cutting a scratch file has to leave the Original as the origin, because
        the Original is the only file a later step may recycle and the only path a
        person's note may name.
        """
        if readable_seconds is None or readable_seconds <= 0.0:
            return [], 0.0, False

        self._steps_for(path).enter(RUNG_CUT)
        cutting = source or path
        pattern = os.path.join(
            os.path.dirname(path),
            f"{self._scratch_prefix()}piece-%03d-{os.path.basename(path)}",
        )
        cut = self._attempt(
            f"cutting '{relative}' into pieces",
            lambda: self._cut_pieces(cutting, pattern),
            [],
        )
        if not cut:
            logger.warning(
                f'{person_name}: "{os.path.basename(path)}" could not be cut, so '
                f"no part of it can enter the day."
            )
            return [], 0.0, False

        scratch.extend(cut)
        units: List[PreparedClip] = []
        kept_seconds = 0.0
        silence_built = False
        dropped = 0

        for index, piece_path in enumerate(cut):
            piece_name = self._shifted_name(name, index)
            admitted = self._attempt(
                f"checking a piece of '{relative}'",
                lambda piece_path=piece_path, piece_name=piece_name: (
                    self._admit_piece(path, piece_path, piece_name, scratch)
                ),
                None,
            )
            if admitted is None:
                dropped += 1
                continue
            unit, built = admitted
            units.append(unit)
            kept_seconds += unit.facts.picture_length
            silence_built = silence_built or built

        logger.info(
            f'{person_name}: "{os.path.basename(path)}" was cut into '
            f"{len(cut)} piece(s); {len(units)} are clean and {dropped} were "
            f"dropped."
        )
        if silence_built:
            logger.info(
                f'{person_name}: "{os.path.basename(path)}" has damaged sound; '
                f"the day file has silence where its sound was."
            )
        return units, kept_seconds, silence_built

    def _cut_pieces(self, path: str, pattern: str) -> List[str]:
        """Copy *path* into self-indexed pieces and return the files it wrote.

        Any file already matching this Clip's own piece pattern is removed first.
        That can only ever be this program's own scratch — the name carries its
        temporary prefix — and it can only be there because a run died mid-cut. A
        stale piece has a number the new cut may not reach, so leaving it would let
        a stretch of an older cut into the day; sweeping it is the same rule the
        Fixed Copy has always followed.
        """
        for stale in glob.glob(pattern.replace("%03d", "*")):
            self._remove_quietly(stale)
        try:
            outcome = self._watch(
                self._build_piece_cut_command(path, pattern),
                expect_progress=True,
            )
        except (tool_watchdog.ToolWentSilent, MachineToolFault) as error:
            # A stopped cut is not a result: any piece it left goes now, so the
            # Original is the only file of this Clip that stays.
            for partial in glob.glob(pattern.replace("%03d", "*")):
                self._remove_quietly(partial)
            if isinstance(error, MachineToolFault):
                raise MachineToolFault(
                    f"the cut of '{os.path.basename(path)}' could not run: "
                    f"{error}"
                ) from error
            raise
        if not outcome_feed_complete(outcome):
            for partial in glob.glob(pattern.replace("%03d", "*")):
                self._remove_quietly(partial)
            raise EvidenceUnavailable(
                f"the cut of '{os.path.basename(path)}' ended before its output "
                f"was drained"
            )
        status = outcome_return_code(outcome)
        if not self._android_policy():
            if status != 0 and not outcome_is_recognized_media_refusal(outcome):
                for partial in glob.glob(pattern.replace("%03d", "*")):
                    self._remove_quietly(partial)
                detail = _one_line(outcome_diagnostic(outcome))
                suffix = f' (the tool said "{detail}")' if detail else ""
                raise MachineToolFault(
                    f"the cut of '{os.path.basename(path)}' ended with an "
                    f"unrecognized status {status}{suffix}; nothing was decided "
                    "about the Clip"
                )
        written = [
            piece
            for piece in sorted(glob.glob(pattern.replace("%03d", "*")))
            if self._has_content(piece)
        ]
        for piece in written:
            self._register_owned_scratch(piece)
        if not self._android_policy() and not written:
            # The cut was commanded to write pieces and produced none. That is
            # a failed write/tool operation, never proof that the Clip is lost.
            detail = _one_line(outcome_diagnostic(outcome))
            suffix = f' (the tool said "{detail}")' if detail else ""
            raise MachineToolFault(
                f"the cut of '{os.path.basename(path)}' produced no pieces "
                f"(status {status}){suffix}; nothing was decided about the Clip"
            )
        if status != 0 and not written:
            logger.warning(
                f"The cut of '{os.path.basename(path)}' wrote nothing: "
                f"{_one_line(outcome_diagnostic(outcome))}"
            )
        return written

    def _admit_piece(
        self,
        origin: str,
        piece_path: str,
        piece_name: ClipName,
        scratch: List[str],
    ) -> Optional[Tuple[PreparedClip, bool]]:
        """Judge one piece, rescue its sound if that is all that is wrong.

        Returns the unit and whether silence had to be built for it, or ``None``
        when the piece does not enter the day. A piece is judged against itself
        and measured twice on a failure, so one bad reading cannot drop a good
        piece and two failures cannot let a bad one in.

        *origin* is the Original Clip the piece was cut from. It travels with the
        unit because it is the only file a later step may recycle and the only
        path a person's note may name — a scratch piece is neither.
        """
        from . import cleanup_checks

        verdict = cleanup_checks.measure_twice(
            lambda: self._piece_numbers(piece_path),
            cleanup_checks.check_salvaged_piece,
        )
        if verdict.passed:
            return self._piece_unit(origin, piece_path, piece_name), False

        if self._sound_is_the_only_fault(verdict):
            # R3s: the picture is clean and only the sound is rotten, so the
            # piece enters with silence built at its own picture length.
            built = self._attempt(
                f"building silence into '{os.path.basename(piece_path)}'",
                lambda: self._silence_rescued_piece(
                    piece_path, scratch
                ),
                None,
            )
            if built is not None:
                # The built piece substitutes the rotten one, so the rotten piece
                # goes now rather than at the end of the step: it is a copy
                # nothing will read again.
                self._remove_quietly(piece_path)
                if piece_path in scratch:
                    scratch.remove(piece_path)
                self._steps_for(origin).enter_once(RUNG_DAMAGED_PIECE)
                return self._piece_unit(origin, built, piece_name), True

        self._steps_for(origin).enter_once(RUNG_DAMAGED_PIECE)
        logger.info(
            f"'{os.path.basename(piece_path)}' did not pass its check "
            f"({verdict.failed}: {verdict.reason}); it is dropped whole."
        )
        return None

    def _piece_numbers(self, piece_path: str):
        """Return one piece's measured numbers, in the check's own vocabulary.

        ``kept_seconds`` is the span the cut really kept, which is the piece's own
        picture timeline: a piece begins where its pictures begin, so that is the
        only reading of its span that is not a guess. A damage report is one
        picture that could not be read, which is exactly what the decode rule
        counts, so it travels as one.
        """
        from . import cleanup_checks

        measured = cleanup_checks.measure_file(
            self._tool_path,
            piece_path,
            self._checked_watch,
            shape_reader=self._read_shape,
            sound_reader=self._sound_reader,
        )
        if measured is None:
            return None
        self._remember_unit(piece_path, measured)
        return cleanup_checks.PieceMeasurement(
            pictures=measured.pictures,
            recording_seconds=measured.recording_seconds,
            kept_seconds=measured.recording_seconds,
            sound_seconds=measured.sound_seconds,
            sound=measured.sound,
            decode_failures=1 if measured.damaged else 0,
        )

    @staticmethod
    def _sound_is_the_only_fault(verdict) -> bool:
        """True when a piece decodes cleanly and only its sound is rotten."""
        from . import cleanup_checks

        measurement = getattr(verdict, "measurement", None)
        return (
            getattr(verdict, "failures", ()) == ("S5",)
            and measurement is not None
            and getattr(measurement, "sound", "") == cleanup_checks.SOUND_BROKEN
            and getattr(measurement, "pictures", 0) > 0
        )

    def _silence_rescued_piece(
        self, piece_path: str, scratch: List[str]
    ) -> Optional[str]:
        """Build one piece's silence and prove the built piece is clean.

        The silence is built at the piece's own measured picture length and the
        picture is copied, so nothing is padded over the rotten bytes. The built
        file joins the scratch list before it is checked, because whatever
        happens to it next it is still the ladder's own copy.
        """
        from . import cleanup_checks

        numbers = self._piece_numbers(piece_path)
        if numbers is None or numbers.pictures <= 0:
            return None

        folder = os.path.dirname(piece_path)
        base = os.path.basename(piece_path)
        prefix = self._scratch_prefix()
        if base.startswith(prefix):
            base = base[len(prefix):]
        elif base.startswith(TEMP_PREFIX):
            base = base[len(TEMP_PREFIX):]
        built_path = os.path.join(folder, f"{prefix}silent-{base}")
        self._remove_quietly(built_path)
        self._register_owned_scratch(built_path)
        try:
            outcome = self._watch(
                self._build_silent_piece_command(
                    piece_path,
                    built_path,
                    numbers.recording_seconds,
                ),
                discard=(built_path,),
                expect_progress=True,
            )
        except MachineToolFault as error:
            raise MachineToolFault(
                f"the sound rescue of '{os.path.basename(piece_path)}' could not "
                f"run: {error}"
            ) from error
        if not outcome_feed_complete(outcome):
            self._remove_quietly(built_path)
            raise EvidenceUnavailable(
                f"the sound rescue of '{os.path.basename(piece_path)}' ended "
                f"before its output was drained"
            )
        if outcome_return_code(outcome) != 0 or not self._has_content(built_path):
            self._remove_quietly(built_path)
            if not self._android_policy():
                detail = _one_line(outcome_diagnostic(outcome))
                suffix = f' (the tool said "{detail}")' if detail else ""
                raise MachineToolFault(
                    f"the sound rescue of '{os.path.basename(piece_path)}' could "
                    f"not write the commanded scratch file (status "
                    f"{outcome_return_code(outcome)}){suffix}; nothing was "
                    "decided about the Clip"
                )
            logger.warning(
                f"The sound rescue of '{os.path.basename(piece_path)}' wrote "
                f"nothing: {_one_line(outcome_diagnostic(outcome))}"
            )
            return None

        scratch.append(built_path)
        verdict = cleanup_checks.measure_twice(
            lambda: self._piece_numbers(built_path),
            cleanup_checks.check_salvaged_piece,
        )
        if not verdict.passed:
            logger.warning(
                f"The silence built into '{os.path.basename(piece_path)}' did not "
                f"pass its check either ({verdict.failed}: {verdict.reason})."
            )
            return None
        return built_path

    def _piece_unit(
        self, origin: str, piece_path: str, piece_name: ClipName
    ) -> PreparedClip:
        """Return the unit one admitted piece contributes to the day."""
        from . import cleanup_checks

        measured = cleanup_checks.measure_file(
            self._tool_path,
            piece_path,
            self._checked_watch,
            shape_reader=self._read_shape,
            sound_reader=self._sound_reader,
        )
        if measured is not None:
            facts = self._facts_from_measurement(piece_path, measured)
        else:
            # The check just measured it, so this only happens if the file
            # vanished between two reads. A unit with no picture is never invented:
            # its empty facts make the day's own build refuse it.
            facts = DecodedFacts(frame_count=0, seconds=0.0)
        return PreparedClip(
            path=piece_path, name=piece_name, facts=facts, origin=origin, piece=True
        )

    def _facts_from_measurement(
        self,
        path: str,
        measured,
        shape=_SHAPE_NOT_GIVEN,
    ) -> DecodedFacts:
        """Turn one measurement into the facts the day's builders already read.

        *shape* is the size the survey already read for this Clip, so a healthy
        Clip is never measured twice for a question the survey answered. A caller
        that has no survey answer passes nothing and the size is read here, which
        is what a piece cut out of a damaged Clip does. An explicit ``None`` is
        kept as it is: it means the survey looked and could not read the shape.
        """
        from . import cleanup_checks

        own = measured.own_pictures
        if shape is _SHAPE_NOT_GIVEN:
            shape = self._surveyed_shape(path)
        return DecodedFacts(
            frame_count=own if own is not None else measured.pictures,
            seconds=measured.recording_seconds,
            # A fallback native count never becomes a converted-frame fact:
            # downstream checks must see the basis is unproved.
            converted_frames=measured.converted_pictures,
            has_usable_sound=(
                measured.sound != cleanup_checks.SOUND_BROKEN
                and measured.sound != cleanup_checks.SOUND_ABSENT
            ),
            sound_decode_failed=measured.sound == cleanup_checks.SOUND_BROKEN,
            shape=shape,
            presented_seconds=measured.picture_end_on_clock,
        )

    @staticmethod
    def _shifted_name(name: ClipName, index: int) -> ClipName:
        """Return the Clip's name moved on by *index* pieces, for ordering only.

        A piece's own start cannot be measured without its siblings, so the cut's
        own order stands in: the first piece starts with the Clip and each later
        one follows a piece-length behind. Only the order of the units and the day
        file's clock read this, and the note never quotes it.
        """
        moment = clip_moment(name) + datetime.timedelta(
            seconds=index * clip_normalizer.PIECE_SECONDS
        )
        return ClipName(person=name.person, date=moment.date(), time=moment.time())

    def _index_rebuild_rung(
        self,
        person_name: str,
        path: str,
        name: ClipName,
        relative: str,
        readable_seconds: Optional[float],
        scratch: List[str],
        survey: Sequence["ClipSurvey"] = (),
    ) -> Optional[HealedClip]:
        """R4: rebuild a missing picture index against a healthy Clip, and verify.

        This rung belongs to family A alone — a Clip that does not open at all,
        because its mp4 index was never written. The picture bytes are on disk and
        intact, so the repair is to rebuild that index against a healthy Clip
        recorded by the same recorder. The picture is copied, never encoded again,
        so no quality is lost.

        The reference search order is fixed and never leaves the Day Folder: a
        healthy Clip from the same Person Folder (most recent first), then a
        healthy Clip from another Person Folder in the same Day Folder, then
        nothing at all. A reference from another Day Folder is never used, because
        the recorder's settings can change between days — which is the documented
        failure mode. The reference is only read, never touched and never marked.

        Three outcomes, exactly as the design pins them:

        * **rebuilt** — produced and verified. The Clip is admitted whole, one
          unit, and carries the ``REBUILT`` done mark.
        * **failed rung** — it ran and produced nothing usable (it crashed on the
          bytes, its output failed the check, or no reference existed). The ladder
          carries on at R2/R3 on the readable prefix; nothing readable means R5.
          A rebuild that opens and is still rotten re-enters R1 exactly once.
        * **program gone** — it passed the startup check and can no longer be
          started at all. That stops this person's day and marks nothing; the
          caller turns the raised signal into the day's own ending.

        The answer is the Clip's whole healed record when this rung decides it. A
        Clip that opens has an index, so the answer is ``None`` and the caller's
        cut is the rung.
        """
        basename = os.path.basename(path)
        spoken = f'{person_name}: "{basename}"'

        # Family B: it opens, so it has an index. The rot is what the cut is for.
        if readable_seconds is not None:
            return None

        if self._repair is not None and not self._repair.can_rebuild():
            # Index rebuild is unavailable on this setup. Skip that rung and
            # let the local cut and sound rescue try whatever can be read; the
            # ladder decides later whether a permanent verdict is honest.
            logger.info(f"{spoken} will not open; index repair is disabled here")
            return None

        steps = self._steps_for(path)
        steps.enter(RUNG_INDEX_REBUILD)

        from . import cleanup_checks

        reference = self._rebuild_reference(path, survey)
        if reference is None:
            # A failed rung, never a verdict on the Clip: the ladder carries on at
            # R2/R3 on whatever could be read, exactly as it does for a rebuild
            # that produced nothing usable. Nothing readable means R5's drop, and
            # that is said by the drop itself.
            logger.info(f"{spoken} {NO_REFERENCE_TAIL}")
            return None

        output = os.path.join(
            os.path.dirname(path), f"{self._scratch_prefix()}rebuilt-{basename}"
        )
        self._remove_quietly(output)
        self._register_owned_scratch(output)
        rebuild_with = getattr(self._repair, "rebuild", None) if self._repair is not None else None
        try:
            if callable(rebuild_with):
                attempt = rebuild_with(reference, path, output)
            else:
                attempt = index_rebuild.rebuild(
                    reference,
                    path,
                    output,
                    tool_path=self._untrunc_path,
                    runner=self._rebuild_run,
                )
        except (
            IndexRebuildToolGone,
            LadderExhausted,
            RepairUnavailable,
            ClipUnreadable,
            tool_watchdog.ToolWentSilent,
        ):
            raise
        except OSError as error:
            raise MachineToolFault(
                f"the index rebuild of '{relative}' could not be run "
                f"({_one_line(str(error))}); nothing was decided about the Clip"
            ) from error
        except Exception as error:
            raise MachineToolFault(
                f"the index rebuild of '{relative}' failed without an answer "
                f"({_one_line(str(error))}); nothing was decided about the Clip"
            ) from error
        if attempt is None or not hasattr(attempt, "started"):
            raise EvidenceUnavailable(
                f"the index rebuild of '{relative}' gave no usable answer, so "
                "nothing was decided about the Clip"
            )
        if not attempt.started:
            # It answered the startup check at the beginning of this run and
            # cannot be started now. Marking anything done under a broken tool
            # would be a lie, so the person's day stops here.
            logger.error(f"{spoken} {REBUILD_TOOL_GONE_TAIL}")
            raise IndexRebuildToolGone(person_name)
        if not bool(getattr(attempt, "feed_complete", True)):
            # The rebuild's output was cut short, so what it left is not a
            # completed negative answer: leave the Clip undecided.
            self._remove_quietly(output)
            raise EvidenceUnavailable(
                f"the index rebuild of '{relative}' ended before its output was "
                "complete, so nothing was decided about the Clip"
            )
        if attempt.wrote and not self._has_content(output):
            self._remove_quietly(output)
            raise MachineToolFault(
                f"the index rebuild of '{relative}' reported a write but "
                "produced no scratch file; nothing was decided about the Clip"
            )

        scratch.append(output)
        measured = None
        if attempt.wrote and self._has_content(output):
            measured = self._attempt(
                f"verifying the rebuilt index of '{relative}'",
                lambda: cleanup_checks.measure_file(
                    self._tool_path,
                    output,
                    self._checked_watch,
                    shape_reader=self._read_shape,
                    sound_reader=self._sound_reader,
                ),
                None,
            )
        if measured is not None and cleanup_checks.check_rebuilt_index(
            measured
        ).passed:
            unit = PreparedClip(
                path=output,
                name=name,
                facts=self._facts_from_measurement(output, measured),
                origin=path,
            )
            logger.info(f"{spoken} {REBUILT_TAIL}")
            return HealedClip(relative=relative, units=(unit,), rebuilt=True)

        # A rebuild that opens and is still rotten re-enters R1 exactly once, and
        # the ladder carries on at R2/R3 on that readable prefix.
        second = None
        if measured is not None and measured.pictures > 0:
            steps.enter(RUNG_TOLERANT_READ)
            second = self._attempt(
                f"reading the rebuilt '{relative}' again",
                lambda: self._readable_prefix(output),
                None,
            )
        if second is None:
            logger.info(f"{spoken} {REBUILD_NOTHING_TAIL}")
            return HealedClip(relative=relative, cut=True, lost=True)

        declared = self._attempt(
            f"asking the rebuilt '{relative}' how long it recorded",
            lambda: self._declared_span(output),
            None,
        )
        units, kept_seconds, silence_built = self._cut_and_admit(
            person_name, path, name, relative, second, scratch, source=output
        )
        if not units:
            logger.info(f"{spoken} {REBUILD_NOTHING_TAIL}")
            return HealedClip(relative=relative, cut=True, lost=True)

        missing = 0.0
        if declared is not None:
            missing = max(0.0, declared - kept_seconds)
        logger.info(f"{spoken} {REBUILD_KEPT_TAIL}")
        return HealedClip(
            relative=relative,
            units=tuple(units),
            missing_seconds=missing,
            cut=True,
            silence_built=silence_built,
        )

    def _rebuild_reference(
        self,
        path: str,
        survey: Sequence["ClipSurvey"] = (),
    ) -> Optional[str]:
        """Return the healthy Clip this Clip's index may be rebuilt against.

        The order is the design's, and it never leaves the Day Folder:

        1. a healthy Clip from the same Person Folder, most recent first — the
           Clips the survey has just read are free, and the newest one is the one
           most likely to share the recorder's settings;
        2. a healthy Clip from another Person Folder in the same Day Folder —
           only Clips that have settled, because a Clip still being written is
           not a reference;
        3. ``None``, and then the rung says plainly that this day had no healthy
           Clip to rebuild from.
        """
        current = exact_path_key(os.path.dirname(path))
        same = sorted(
            (
                entry
                for entry in survey
                if entry.healthy is not None
                and exact_path_key(os.path.dirname(entry.path)) == current
                and exact_path_key(entry.path) != exact_path_key(path)
            ),
            key=lambda entry: clip_moment(entry.name),
            reverse=True,
        )
        if same:
            return same[0].path

        others: List[Tuple[datetime.datetime, str]] = []
        try:
            with os.scandir(self._day_folder) as entries:
                for entry in entries:
                    if not entry.is_dir():
                        continue
                    folder = os.path.join(self._day_folder, entry.name)
                    if exact_path_key(folder) == current:
                        continue
                    for found in self._clips_in(folder):
                        others.append((clip_moment(found.name), found.path))
        except OSError as error:
            if self._android_policy():
                return None
            raise EvidenceUnavailable(
                "the Day Folder could not be checked for a healthy reference "
                f"Clip ({_one_line(str(error))}), so the index rebuild rung "
                "was not decided"
            ) from error

        others.sort(reverse=True)
        for _moment, candidate in others:
            if self._is_handled(candidate):
                # A file this day already produced — a day file, a Fixed Copy —
                # is not a recording the recorder wrote, so it is no reference.
                continue
            if exact_path_key(candidate) not in self._settled:
                # Still being written: never a reference, never waited for here.
                continue
            if self._health_read(candidate) is not None:
                return candidate
        return None

    def _clips_in(self, folder: str) -> List["ClipFile"]:
        """Return the Clip-named files directly inside *folder*, unsorted."""
        found: List["ClipFile"] = []
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    if not entry.is_file():
                        continue
                    if entry.name == DAY_NOTE_NAME or entry.name.startswith(
                        TEMP_PREFIX
                    ):
                        continue
                    name = parse_clip_name(entry.name)
                    if name is None:
                        continue
                    found.append(ClipFile(path=entry.path, name=name))
        except OSError:
            return []
        return found

    def _repair_room_problem(
        self, person_name: str, survey: Sequence[ClipSurvey]
    ) -> Optional[str]:
        """Ask for the room the repair needs, once the survey has named it.

        This is the second of the two disk figures of spec 2.8, and the only
        place the repair reserve is asked about: the survey (R0 on every waiting
        Clip, R1 on every Clip that failed R0) has written nothing, so a refusal
        here is free of consequences. D — the real bytes of the Clips that will
        get a second copy, read from the files themselves — is added to twice the
        person's waiting Clips.

        ``None`` means "there is room", and also "nothing needs a second copy":
        with D at zero there is no second check, because the ordinary gate
        already passed this person.
        """
        reserve_bytes = self.repair_reserve_bytes(survey)
        if not reserve_bytes:
            return None
        hook = self._repair_reserve_hook
        if hook is not None:
            problem = hook(person_name, survey, reserve_bytes)
            if problem:
                self._space_was_tight = True
                logger.warning(problem)
            return problem
        return self._gate_for(
            person_name,
            [entry.path for entry in survey],
            subject=None,
            reserve_bytes=reserve_bytes,
        )

    def repair_reserve_bytes(self, survey: Sequence[ClipSurvey]) -> int:
        """Return D: the real bytes of the Clips that will get a second copy.

        The survey is what names them — a damaged Clip is one that needs a cut
        (opens but rotten) or a rebuild (will not open), and either way the
        ladder writes exactly one copy of it. The figure is read from each file,
        never guessed from a length or a bitrate, because that is the whole point
        of the reserve: a Clip's length says nothing about the room its copy
        takes.

        A size that cannot be read is left out rather than guessed. The ordinary
        gate has already weighed these same files successfully moments before, so
        a file that vanished in between is the only way to land here, and asking
        for nothing extra is then the honest answer.
        """
        total = 0
        for entry in survey:
            if not entry.damaged:
                continue
            size = self._size_of(entry.path)
            if size is not None:
                total += size
        return total

    def _note_healing(self, healed: HealedPerson) -> None:
        """Write the note records one healed person's Clips earned.

        Called only once the day file has taken its real name, so a day that gave
        up marks nothing here and a later run is still free to heal those Clips.
        The records are the note's own table, in the wording the design pins: a
        rebuilt Clip says its index was rebuilt against another Clip of the same
        recording, a salvaged Clip names its Missing Time, and built silence is
        declared beside them. All these marks are done marks, so a later run never
        retries those Clips.

        The two byte verdicts are not written here: `LOST` and `EMPTY` are final
        in the run that reached them and are written there and then, by
        :meth:`_note_byte_verdict`. A Clip that carries one is skipped here.
        """
        for clip in healed.clips:
            if clip.empty or clip.lost or clip.stub or clip.pictureless:
                # All were settled when the ladder/survey decided them, whether
                # or not the day file was ever built.
                continue
            if clip.picture_built:
                # A Picture Rescue says its own sentence, and that sentence is
                # written by the promotion: it is not a done mark, so it must not
                # stand in for a `SALVAGED` mark a later run would trust.
                continue
            if clip.rebuilt:
                self._note.append_once(
                    NoteRecord(
                        NOTE_REBUILT, path=clip.relative, detail=REBUILT_REASON
                    )
                )
            elif clip.cut:
                detail = (
                    SALVAGED_REASON.format(
                        spoken=spoken_seconds(clip.missing_seconds)
                    )
                    if clip.missing_seconds > 0.0
                    else SALVAGED_WHOLE_REASON
                )
                self._note.append_once(
                    NoteRecord(NOTE_SALVAGED, path=clip.relative, detail=detail)
                )
            if clip.silence_built:
                self._note.append_once(
                    NoteRecord(
                        NOTE_SILENCE,
                        path=clip.relative,
                        detail=BUILT_SILENCE_NOTE,
                    )
                )

    def _note_byte_verdict(self, relative: str, kind: str) -> None:
        """Write the one verdict about a Clip's bytes, the moment it is reached.

        A verdict about bytes is final in the run that reaches it. A Clip that
        holds nothing that was ever recorded, and one nothing could be read from,
        are both settled at the moment the ladder says so — whatever happens to
        the day file afterwards — so this mark is written right there and never
        deferred to a later run. It is a done mark, so no later run works that
        Clip again, and no second attempt at it exists.

        Neither mark is a claim that anything entered the day: an Empty Clip was
        never in it, and a lost Clip is left exactly where it lies.
        """
        if self._note is None:
            return
        self._guard_commit_or_raise()
        if kind == NOTE_EMPTY:
            detail = EMPTY_CLIP_NOTE
        elif kind == NOTE_PICTURELESS:
            detail = PICTURELESS_CLIP_NOTE
        else:
            detail = LOST_REASON
        # One byte verdict per path, even when an older note used different
        # wording for the same kind.
        if any(
            record.kind == kind
            and record.path
            and record.path.replace("\\", "/") == relative.replace("\\", "/")
            for record in self._note.all_records()
        ):
            return
        self._note.append_once(NoteRecord(kind, path=relative, detail=detail))

    def _settle_day(self, person_name: str) -> PersonResult:
        """Finish a day with no unit at all, without a day file.

        Every Clip was settled, so there is nothing to join and no file to write.
        That is an ending, not a give-up: the day is finished because there is
        nothing left to do, the person counts as finished, and every Original is
        kept exactly where it lies. One plain line says so, in the note and in the
        run's trail, so a human reading either surface learns the same thing.

        Nothing about that ending is written as a note mark: the ``EMPTY`` and
        ``LOST`` lines already say why every Clip was settled, and a settled
        sentence in the note would outlive the day itself. A later run that finds
        a real Clip builds a real day, and a note mark could never be taken back.
        """
        logger.info(f"{person_name}: {SETTLED_DAY_NOTE}.")
        self._settled_people.add(person_name)
        return PersonResult(person=person_name, settled=True)

    def _note_attempts(
        self, person_name: str, pending: Sequence[str]
    ) -> None:
        """Record that a machine fault stopped the work before it decided.

        Only a machine fault reaches this: a tool that has gone, a disk below its
        floor, a Clip still being written, a tool run that fell silent. No verdict
        about any Clip's bytes is written, because none was reached, and the line
        is one that may be retried without limit — it is never counted, so a later
        run is as free as the first. A Clip that already carries a done mark needs
        no line: its own mark says everything.

        The line is written once however many runs the same fault stops, so a day
        that fails the same way every night does not grow a line per run.
        """
        if self._note is None:
            return
        handled = self._note.handled_paths()
        for path in pending:
            relative = self._relative(path).replace("\\", "/")
            if relative in handled:
                continue
            if relative in self._kept_paths():
                continue
            self._note.append_once(
                NoteRecord(
                    NOTE_ATTEMPT, path=relative, detail=ATTEMPT_REASON
                )
            )
            logger.info(
                f'{person_name}: "{os.path.basename(path)}" was not decided, '
                f"because a machine fault stopped the work; a later run may try "
                f"again."
            )

    def _attempt(self, what: str, action: Callable, fallback):
        """Run one rung, logging a fault instead of raising it.

        A rung failing is a fact to log and move past: only the disk running out
        stops a run. So every step of the ladder goes through here, and the
        ladder's own answer for a step that could not be taken is the answer that
        moves it on.

        Two signals are deliberately let through: the index tool that can no
        longer be started, and a ladder that has used up its steps. Both end the
        person's day rather than being swallowed into "this one piece was
        dropped", because a guard whose breach is hidden is not a guard. The
        watched run's silence is let through for the same reason: a stopped tool
        is a machine fault, not a rung to move past. The unknown answer is let
        through too: a probe nobody could answer decides nothing, so it can never
        become a verdict about a Clip.
        """
        self._gate_beat()
        try:
            return action()
        except (
            IndexRebuildToolGone,
            LadderExhausted,
            ClipUnreadable,
            StagedInputChanged,
            RepairUnavailable,
            tool_watchdog.ToolWentSilent,
        ):
            raise
        except OSError as error:
            # A launch failure is a machine fault, never a rung result that
            # moves the ladder on toward "no readable prefix" or "no pieces".
            raise MachineToolFault(
                f"{what} could not be completed because the recording tool could "
                f"not be started or run ({_one_line(str(error))}); nothing was "
                "decided about the Clip"
            ) from error
        except Exception as error:  # a broken tool is a fact, never a crash
            logger.warning(f"{what} failed ({error}); the ladder moves on.")
            return fallback
        finally:
            self._gate_beat()

    @staticmethod
    def _day_holds_no_picture(healed: HealedPerson) -> bool:
        """True when every unit this day holds is a built black picture.

        This is the `sound-only` switch's question on Android: a day whose Clips
        hold no picture at all. An Empty Clip says nothing either way — it is in
        no unit — so it never decides the answer by itself.
        """
        if not healed.units:
            return False
        return all(
            clip.empty
            or clip.stub
            or clip.pictureless
            or clip.picture_built
            for clip in healed.clips
        )

    def _finish_sound_only_day(
        self, person_name: str, healed: HealedPerson
    ) -> Union[PromotedDay, PersonResult]:
        """Deliver a day that holds no picture at all as a file with sound only.

        This is the `sound-only` answer of the pictureless-day switch. Nothing is
        invented: the real sound of every rescued Clip is copied into one file at
        the length the day would have given its black picture, and no picture
        stream is written anywhere. The file takes the day's own name, passes a
        sound-only check, and is then promoted exactly as any day file is, so the
        Originals and the folder are still never touched before the proof.
        """
        units = list(healed.units)
        first = units[0]
        folder = os.path.dirname(first.path)
        final_path = os.path.join(
            self._day_folder, day_file_name(person_name, first.name)
        )
        temporary_path = self._day_temporary_path(folder, final_path)
        creation_moment = clip_moment(first.name)
        expected_seconds = sum(unit.facts.picture_length for unit in units)
        originals = len(healed.originals)

        copies: List[str] = []
        scratch: List[str] = []
        try:
            for index, unit in enumerate(units, start=1):
                copy_path = os.path.join(
                    folder,
                    f"{self._scratch_prefix()}sound-{index:02d}-{os.path.basename(temporary_path)}",
                )
                self._register_owned_scratch(copy_path)
                outcome = self._watch(
                    self._build_sound_only_command(
                        unit.original,
                        copy_path,
                        unit.facts.picture_length,
                        creation_moment,
                    ),
                    discard=(copy_path,),
                    expect_progress=True,
                )
                if not outcome_succeeded(outcome) or not self._has_content(copy_path):
                    self._remove_quietly(copy_path)
                    failure = describe_tool_failure_outcome(outcome)
                    return self._fail_merge(
                        person_name,
                        originals,
                        final_path,
                        Failure(
                            plain=(
                                f"the sound of "
                                f"'{os.path.basename(unit.original)}' could not be "
                                f"copied: {failure.plain}"
                            ),
                            detail=failure.detail,
                        ),
                    )
                copies.append(copy_path)

            problem = self._join_files(
                copies, temporary_path, creation_moment, scratch, 1
            )
            if problem is None:
                issue = self._verify_sound_only_day(
                    temporary_path, expected_seconds
                )
                if issue is not None:
                    problem = Failure(plain=issue)
            if problem is not None:
                self._remove_quietly(temporary_path)
                return self._fail_merge(
                    person_name, originals, final_path, problem
                )
        except BaseException:
            self._remove_quietly(temporary_path)
            raise
        finally:
            self._remove_scratch(scratch)
            self._remove_scratch(copies)

        if len(units) == 1:
            record_kind = NOTE_FIXED
            record_detail = f"single-clip, {expected_seconds:.1f} seconds"
        else:
            record_kind = NOTE_MERGED
            record_detail = (
                f"from {len(units)} {self._units_word(units)}, "
                f"{expected_seconds:.1f} seconds"
            )
        outcome = self._promote_day_file(
            person_name,
            healed,
            temporary_path,
            final_path,
            record_kind,
            record_detail,
            lambda path: self._verify_sound_only_day(
                path, expected_seconds
            ),
            built_pictures=False,
        )
        if isinstance(outcome, (PromotedDay, StagedDay)):
            # A day with no picture has no box to warn about: its Picture line is
            # the sound-only one, and neither warning sentence applies.
            self._remember_day_look(person_name, None, False)
        return outcome

    def _verify_sound_only_day(
        self, path: str, expected_seconds: float
    ) -> Optional[str]:
        """Return why a sound-only day file is not whole, or ``None``.

        A file with no picture is judged on the one thing it claims: its sound.
        It must decode cleanly, hold something, and end at the length the Clips'
        sound really fills. That last rule is the shared sound-end rule every day
        file obeys, called here rather than restated: the sound was written
        through the encoder, so it earns the same one-picture-frame early
        allowance a re-encoded picture does.
        """
        from . import cleanup_checks

        try:
            reading = self._sound_reading(path)
        except MachineToolFault:
            raise
        except ClipUnreadable as error:
            return f"the day's sound proof was unavailable: {error}"
        if reading is None:
            return "the day's file could not be opened to hear its sound"
        if reading.broken:
            return "the day's file holds sound the recording tool could not decode"
        if not reading.usable:
            return "the day's file holds no sound at all"
        passed, reason, _note = cleanup_checks.judge_sound_end(
            reading.seconds,
            expected_seconds,
            cleanup_checks.COPY_SOUND_EARLY_SECONDS,
        )
        if not passed:
            return f"the day's file {reason}"
        return None

    def _finish_single_unit(
        self, person_name: str, healed: HealedPerson, unit: PreparedClip
    ) -> Union[PromotedDay, PersonResult]:
        """Close one unit, treat its sound, and make it the person's day file.

        This is the one-Clip path, unchanged in what it does: the picture is
        copied untouched, the sound is treated, the output is written under the
        temporary name inside the Person Folder, and checked against the unit it
        was built from. What follows is the promotion: the file is moved to the
        top of the Day Folder under its real name, proved there, recorded, and
        only then are the Originals recycled (:meth:`_promote_day_file`).

        What changed is only where the unit comes from. It may be the Clip itself,
        which is what a healthy Clip is, or one salvaged piece of a damaged Clip,
        which is the same path on a shorter file — a rebuilt index is a byte-level
        repair, so the copy path is still safe on it.
        """
        clip = unit.name
        folder = os.path.dirname(unit.path)
        final_path = os.path.join(
            self._day_folder, day_file_name(person_name, clip)
        )
        temporary_path = self._day_temporary_path(folder, final_path)
        relative_source = self._relative(unit.original)
        # The Day Box the survey fixed, and this day's one fitting mode. A Clip
        # whose shape nobody read has no box of its own to prove, so the survey's
        # box wins and the picture is rebuilt into it.
        day_box = healed.box or clip_normalizer.pick_day_box([unit.facts.shape])

        facts = unit.facts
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

        from . import cleanup_checks

        # The picture is copied untouched only when it already *is* the Day Box;
        # any other picture is rebuilt into the box with the day's fitting mode.
        # A copied picture keeps its own frame rate, so its sound is cut at the
        # length its own decode reported; a rebuilt one is laid on the day's grid,
        # so its sound is cut at that picture's length instead.
        copied_picture = facts.shape is not None and facts.shape.matches(day_box)
        sound_facts = (
            facts.copied_sound_facts() if copied_picture else facts.sound_facts()
        )
        picture_seconds = sound_facts.picture_seconds
        # A copied picture needs no encoder; a rebuilt one uses the run's one
        # chosen encoder, including a requested --encoder, never a fresh pick.
        chosen_encoder = None
        if not copied_picture and self._media is None:
            chosen_encoder = self._choose_encoder()

        baseline_target_holder: dict = {}

        def build_command(target_seconds: Optional[float] = None):
            """Return this unit's close command, retargeting only its sound."""
            chosen = sound_facts
            if target_seconds is not None:
                chosen = clip_normalizer.SoundFacts(
                    picture_seconds=target_seconds,
                    has_usable_sound=sound_facts.has_usable_sound,
                )
            command = self._build_single_clip_command(
                unit.path,
                temporary_path,
                clip_moment(clip),
                sound=chosen,
                shape=facts.shape,
                box=day_box,
                encoder=chosen_encoder,
            )
            if target_seconds is None:
                matched = re.search(
                    r"(?:apad=whole_dur=|atrim=end=)([0-9]+(?:\.[0-9]+)?)",
                    " ".join(str(part) for part in command),
                )
                if matched is not None:
                    try:
                        baseline_target_holder["value"] = float(
                            matched.group(1)
                        )
                    except ValueError:
                        pass
            return command

        # The day's own accounting is read once for this person, because both the
        # build and the proof at the top judge the same file against it. A copied
        # picture keeps its native source timing; a rebuilt one keeps its count
        # over 30.
        if copied_picture:
            accounting_kept = picture_seconds
        else:
            accounting_kept = Fraction(
                facts.picture_count, int(clip_normalizer.TARGET_FRAME_RATE)
            )
        accounting = self._day_accounting(
            healed, kept_seconds=accounting_kept, copied_single=copied_picture
        )

        def write(command_to_run) -> Optional[Failure]:
            """Write one scratch day file, under its temporary name."""
            try:
                outcome = self._watch(
                    command_to_run,
                    discard=(temporary_path,),
                    expect_progress=True,
                )
                if not outcome_succeeded(outcome) or not self._has_content(temporary_path):
                    self._remove_quietly(temporary_path)
                    failure = describe_tool_failure_outcome(outcome)
                    return Failure(
                        plain=f"closing the Clip failed: {failure.plain}",
                        detail=failure.detail,
                    )
                return None
            except BaseException:
                self._remove_quietly(temporary_path)
                raise

        def proof() -> Optional[ProofProblem]:
            """Read the scratch file from scratch and return its proof problem."""
            try:
                return self._check_against_original(
                    unit.path, temporary_path, facts, accounting, box=day_box
                )
            except BaseException:
                self._remove_quietly(temporary_path)
                raise

        problem: Optional[Failure] = None
        repaired = False
        exact_required = False
        proof_only = False
        exact_review = None
        last_refusal: List[ProofProblem] = []

        def warn_retry(plain_so_far: str) -> None:
            logger.warning(
                f"{person_name}: build 1 of 2 of the day's file did not pass "
                f"({plain_so_far}); it is built once more from the same pieces."
            )

        def inspect_ordinary():
            refusal = proof()
            if refusal is not None:
                last_refusal.append(refusal)
            return (refusal, None)

        def inspect_exact() -> ExactReview:
            original = last_refusal[-1] if last_refusal else None
            route_hint = cleanup_checks.EXACT_ROUTE_NATIVE
            if original is not None:
                original_measurement = getattr(original, "measurement", None)
                if original.stage == STAGE_FIXED_COPY:
                    copied = getattr(original_measurement, "copy", original_measurement)
                else:
                    copied = original_measurement
                sound_shape = getattr(copied, "sound", cleanup_checks.SOUND_KEPT)
                if sound_shape != cleanup_checks.SOUND_KEPT:
                    return ExactReview(
                        stage=original.stage,
                        route=route_hint,
                        original_refusal=original.sentence,
                        passed=False,
                        unavailable=False,
                        deciding=(
                            f"the sound was measured as '{sound_shape}', so this "
                            f"kept-sound escalation did not apply"
                        ),
                        exact=None,
                        problem=original,
                        copy_measurement=original_measurement,
                        fixed_verdict=getattr(original, "verdict", None),
                    )
            capture = {}
            exact_problem = self._check_against_original(
                unit.path,
                temporary_path,
                facts,
                accounting,
                box=day_box,
                require_exact=True,
                capture=capture,
            )
            original_stage = (
                original.stage if original is not None else STAGE_FIXED_COPY
            )
            original_sentence = (
                original.sentence
                if original is not None
                else "the first check refused it"
            )
            return self._build_exact_review(
                exact_problem=exact_problem,
                capture=capture,
                route_default=cleanup_checks.EXACT_ROUTE_NATIVE,
                original_stage=original_stage,
                original_sentence=original_sentence,
                cleanup_checks=cleanup_checks,
            )

        correction_expectation_holder: dict = {}

        def correct_single(review, checked):
            """Plan, write once and verify one sample-addressed tail correction."""
            from . import cleanup_checks

            (
                fixed_verdict,
                day_verdict,
                sound_shape,
                sound_usable,
                silence_declared,
            ) = self._sound_correction_inputs(
                review, cleanup_checks, facts=facts, include_day=True
            )
            candidate_path = self._owned_scratch_file(
                folder,
                f"{TEMP_PREFIX}{self._run_token}-sound-"
                f"{os.path.basename(final_path)}",
            )

            def verify_candidate(path: str, baseline_packets, plan):
                capture: dict = {}
                problem = self._check_against_original(
                    unit.path,
                    path,
                    facts,
                    accounting,
                    box=day_box,
                    require_exact=True,
                    capture=capture,
                )
                exact = capture.get("exact")
                failed_copy = getattr(
                    capture.get("copy_measurement"), "copy", None
                )
                measured_value = capture.get("copy_measurement") or capture.get(
                    "day"
                )
                return self._judge_replacement_candidate(
                    path,
                    baseline_packets,
                    plan,
                    review.exact,
                    cleanup_checks,
                    problem=problem,
                    exact=exact,
                    failed_copy=failed_copy,
                    measured_value=measured_value,
                )

            try:
                outcome = self._attempt_sound_correction(
                    person_name,
                    stage=review.stage,
                    route=review.route,
                    original_refusal=review.original_refusal,
                    baseline_path=temporary_path,
                    baseline_exact=review.exact
                    or cleanup_checks.ExactEndpoints(available=False),
                    source_path=unit.path,
                    baseline_target_seconds=float(
                        baseline_target_holder.get(
                            "value", float(sound_facts.picture_seconds)
                        )
                    ),
                    fixed_verdict=fixed_verdict,
                    day_verdict=day_verdict,
                    sound_shape=sound_shape,
                    sound_usable=sound_usable,
                    silence_declared=silence_declared,
                    candidate_path=candidate_path,
                    creation_time=clip_moment(clip),
                    verify_candidate=verify_candidate,
                    checked_problem=review.problem,
                    final_path=final_path,
                )
            except BaseException:
                self._remove_quietly(temporary_path)
                raise
            if outcome.stop == "corrected" and outcome.replacement_expectation:
                correction_expectation_holder.update(
                    outcome.replacement_expectation
                )
            return outcome

        single_route = (
            _SCRATCH_ROUTE_SINGLE_FILE_ANDROID
            if self._android_policy()
            else _SCRATCH_ROUTE_SINGLE_FILE_WINDOWS
        )
        exact_operations = (
            {"exact_inspect": inspect_exact, "correct": correct_single}
            if not self._android_policy()
            else {}
        )
        attempt = _ScratchRepairAttempt(
            person_name=person_name,
            route=single_route,
            artifact=temporary_path,
            build_command=build_command,
            write=write,
            inspect=inspect_ordinary,
            discard_failed=lambda: self._remove_quietly(temporary_path),
            on_retry=warn_retry,
            **exact_operations,
        ).run()
        correction_record = None
        if attempt.stop == "passed":
            if attempt.used_unchanged_retry:
                logger.info(
                    f"{person_name}: the second build of the day's file passed "
                    f"every check."
                )
        elif attempt.stop == "corrected":
            repaired = True
            exact_required = True
            correction_record = attempt.correction_record
            temporary_path = attempt.artifact_path
            record_words = (
                correction_record.sentence()
                if correction_record is not None
                else "correction written and proved"
            )
            message = (
                f"{person_name}: the single-Clip day's sound was rewritten once "
                f"to the proved sample boundary and the replacement passed every "
                f"check including exact F4 and single D4 ({record_words})."
            )
            logger.info(message)
            self._run_messages.append(message)
        elif attempt.stop in (
            "correction_held",
            "correction_write_failed",
            "correction_proof_unavailable",
            "correction_refused",
        ):
            correction_record = attempt.correction_record
            record_words = (
                correction_record.sentence()
                if correction_record is not None
                else "no correction record was available"
            )
            if attempt.stop == "correction_held":
                stage_word = (
                    correction_record.stage
                    if correction_record is not None and correction_record.stage
                    else "sound-end check"
                )
                refusal_word = (
                    correction_record.original_refusal
                    if correction_record is not None
                    and correction_record.original_refusal
                    else "the sound end was refused"
                )
                held_reason = (
                    correction_record.reason
                    if correction_record is not None and correction_record.reason
                    else record_words
                )
                plain = (
                    f"the {stage_word} refused it: {refusal_word}; the proved "
                    "sound-end mismatch was held without writing a replacement, "
                    f"so no sound rewrite was attempted ({held_reason})"
                )
                detail = record_words
                problem = Failure(plain=plain, detail=detail)
                logger.error(
                    f"{person_name}: the single-Clip day was left unfinished "
                    f"({plain}); every Original stays where it lies and nothing "
                    "was marked."
                )
            elif attempt.stop == "correction_write_failed":
                rewrite_problem = attempt.rewrite_problem
                plain = (
                    "the sample-addressed sound correction could not be written"
                    + (
                        f": {rewrite_problem.plain}"
                        if rewrite_problem is not None
                        else ""
                    )
                    + f" ({record_words})"
                )
                detail = (
                    rewrite_problem.detail
                    if rewrite_problem is not None and rewrite_problem.detail
                    else record_words
                )
                problem = Failure(plain=plain, detail=detail)
                logger.error(
                    f"{person_name}: the single-Clip day was left unfinished "
                    f"({plain}); every Original stays where it lies and nothing "
                    "was marked."
                )
            elif attempt.stop == "correction_proof_unavailable":
                plain = (
                    "the sound correction was written, but its independent "
                    f"replacement proof was unavailable; the replacement was not "
                    f"promoted ({record_words})"
                )
                detail = (
                    correction_record.reason
                    if correction_record is not None and correction_record.reason
                    else record_words
                )
                problem = Failure(plain=plain, detail=detail)
                logger.error(
                    f"{person_name}: the single-Clip day was left unfinished "
                    f"({plain}); every Original stays where it lies and nothing "
                    "was marked."
                )
            else:
                plain = (
                    "the written sound correction still failed its replacement "
                    f"proof; the replacement was not promoted ({record_words})"
                )
                detail = (
                    correction_record.reason
                    if correction_record is not None and correction_record.reason
                    else record_words
                )
                problem = Failure(plain=plain, detail=detail)
                logger.error(
                    f"{person_name}: the single-Clip day was left unfinished "
                    f"({plain}); every Original stays where it lies and nothing "
                    "was marked."
                )
        elif attempt.stop == "exact_passed":
            exact_required = True
            proof_only = True
            exact_review = attempt.exact_review
            message = (
                f"{person_name}: the {exact_review.stage} refused the single-Clip "
                f"day, but the exact {exact_review.route} presentation proof "
                f"passed on the same bytes without a rewrite; the old refusal "
                f"was not confirmed by the exact timing, and the day file will "
                f"be proved again at its final name (no-write pass, "
                f"source={unit.path}, final={final_path})."
            )
            logger.info(message)
            self._run_messages.append(message)
        elif attempt.stop == "exact_failed":
            exact_review = attempt.exact_review
            checked = attempt.checked
            deciding_stage = (
                exact_review.problem.stage
                if exact_review.problem is not None
                else checked.stage
            )
            if exact_review.unavailable:
                exact_words = (
                    f"the exact {exact_review.route} sound-end proof was "
                    f"unavailable at the {deciding_stage}"
                )
            elif exact_review.exact is None:
                exact_words = exact_review.deciding
            elif exact_review.exact_sound_passed:
                exact_words = (
                    f"its exact {exact_review.route} sound-end proof passed in "
                    f"band, but the {deciding_stage} still refused another "
                    f"required row"
                )
            else:
                exact_words = (
                    f"the exact {exact_review.route} proof refused it at the "
                    f"{deciding_stage}"
                )
            problem = Failure(
                plain=(
                    f"{exact_review.stage} refused it: "
                    f"{exact_review.original_refusal}; {exact_words}, so no "
                    f"sound rewrite was attempted"
                ),
                detail=(
                    (
                        exact_review.problem.detail
                        if exact_review.problem is not None
                        and exact_review.problem.detail
                        else exact_review.deciding
                    )
                    + f"; source={unit.path}; final={final_path}"
                ),
            )
            logger.error(
                f"{person_name}: the single-Clip day was left unfinished "
                f"({problem.plain}), so every Original stays where it lies and "
                f"nothing was marked."
                + (f" ({problem.detail})" if problem.detail else "")
            )
        elif attempt.stop == "rewritten":
            repaired = True
            message = (
                f"{person_name}: the single-Clip day's sound was rewritten "
                f"once to the proved picture end after the "
                f"{attempt.checked.stage} refused it, and the replacement passed "
                f"every check."
            )
            logger.info(message)
            self._run_messages.append(message)
        elif attempt.stop == "unavailable":
            checked = attempt.checked
            if attempt.decision is not None:
                plain = (
                    f"{checked.sentence}; the proof was unavailable at the "
                    f"{checked.stage}, so no sound rewrite was attempted"
                )
                detail = checked.detail or attempt.decision.reason
            else:
                plain = (
                    f"{checked.sentence}; the proof was unavailable at the "
                    f"{checked.stage}, so no sound rewrite or unchanged retry "
                    f"was attempted"
                )
                detail = checked.detail
            problem = Failure(plain=plain, detail=detail)
        elif attempt.stop == "no_target":
            checked = attempt.checked
            decision = attempt.decision
            problem = Failure(
                plain=(
                    f"{checked.sentence}; no targeted rewrite was possible "
                    f"at the {checked.stage} ({decision.reason})"
                ),
                detail=checked.detail or decision.reason,
            )
        elif attempt.stop == "rewrite_failed":
            problem = attempt.rewrite_problem
        elif attempt.stop == "write_failed":
            problem = attempt.write_problem
            logger.error(
                f"{person_name}: the day's file could not be written "
                f"({problem.plain if problem is not None else 'unknown write fault'}), "
                f"so the day was left unfinished; every Original stays where it "
                f"lies and nothing was marked."
            )
        elif attempt.stop == "second_failure":
            checked = attempt.checked
            write_problem = attempt.write_problem
            problem = (
                write_problem
                if write_problem is not None
                else Failure(
                    plain=f"{checked.stage} refused it: {checked.sentence}",
                    detail=checked.detail,
                )
            )
            logger.error(
                f"{person_name}: the second build of the day's file still failed "
                f"({problem.plain}), so the day was left unfinished; every "
                f"Original stays where it lies and nothing was marked."
                + (f" ({problem.detail})" if problem.detail else "")
            )

        if problem is not None:
            self._remove_quietly(temporary_path)
            reason = say_plainly(problem.plain, problem.detail)
            if self._hardware_only:
                # A refused hardware encode or unavailable proof is an
                # operational failure, never evidence that the Original Clip
                # is damaged or empty. Only the retryable attempt line is kept.
                self._note_attempts(person_name, [unit.original])
                return PersonResult.failed(
                    person_name,
                    f"{relative_source}: {reason}; the Original was kept",
                    machine_fault=True,
                )
            self._note.append_once(
                NoteRecord(NOTE_UNREADABLE, path=relative_source, detail=reason)
            )
            return PersonResult.failed(
                person_name, f"{relative_source}: {reason}; the Original was kept"
            )

        # P1 is done: the file passed every check under its temporary name. P2 to
        # P5 take it from there — moved to the top, proved again where it sits,
        # recorded, and only then are the Originals recycled. The proof is the
        # same check the build just passed, asked of the file at its new home, so
        # a move can never be granted more room than the build had.
        day_detail = (
            f"{'one salvaged piece' if unit.piece else 'single-clip'}, "
            f"{picture_seconds:.1f} seconds"
        )
        if repaired:
            day_detail += ", sound rewritten once to the proved picture end"
            if (
                correction_record is not None
                and correction_record.sample_boundary is not None
            ):
                day_detail += (
                    f" at sample boundary {correction_record.sample_boundary} "
                    f"({correction_record.trimmed_samples} real sample(s) "
                    f"trimmed, {correction_record.added_silence_samples} silence "
                    "sample(s) added)"
                )
        elif proof_only and exact_review is not None:
            day_detail += (
                f", sound end proved on the exact {exact_review.route} "
                f"presentation timeline without a rewrite"
            )

        def prove_final_single(path: str) -> Optional[str]:
            if repaired and correction_expectation_holder:
                return self._prove_corrected_final(
                    path,
                    unit.path,
                    facts,
                    accounting,
                    day_box,
                    correction_expectation_holder,
                )
            return self._verify_against_original(
                unit.path,
                path,
                facts,
                accounting,
                box=day_box,
                require_exact=exact_required,
            )

        silenced_originals = (
            [unit.original] if facts.sound_needs_fill and not unit.piece else []
        )
        exact_route = ""
        if exact_required:
            exact_route = str(getattr(exact_review, "route", "") or "")
            if not exact_route:
                exact_route = "native" if copied_picture else "retimed"
        proof_facts = self._single_proof_facts(
            healed,
            unit,
            day_box,
            facts,
            accounting,
            exact_required=exact_required,
            exact_route=exact_route,
            silenced=silenced_originals,
            copied_picture=copied_picture,
        )
        if self._staging_proof_hook is not None:
            self._staging_proof_hook(
                {
                    "unit": unit,
                    "facts": facts,
                    "day_box": day_box,
                    "accounting": accounting,
                    "copied_picture": copied_picture,
                    "picture_seconds": picture_seconds,
                    "repaired": repaired,
                    "exact_required": exact_required,
                    "proof_only": proof_only,
                    "correction_expectation": dict(correction_expectation_holder),
                    "exact_review": exact_review,
                    "proof": proof_facts,
                }
            )
        outcome = self._promote_day_file(
            person_name,
            healed,
            temporary_path,
            final_path,
            NOTE_FIXED,
            # A copied picture keeps its own frame rate, so the day's length is the
            # length its own decode reported - the pictures' length, never the
            # finished file's, which may carry one extra sound frame.
            day_detail,
            prove_final_single,
            silenced=silenced_originals,
            proof=proof_facts,
        )
        if isinstance(outcome, (PromotedDay, StagedDay)):
            self._remember_day_look(
                person_name,
                day_box,
                healed.stretched,
                copied=copied_picture,
            )
        return outcome

    @staticmethod
    def _units_word(units: Sequence[PreparedClip]) -> str:
        """Return what to call a day's units: Clips, pieces, or units of both.

        A day of whole Clips is still described as Clips and a day cut out of one
        damaged Clip as pieces, which are the two words a person already reads. A
        day that mixes them says "units", because neither of the other two words
        would be true of every file it holds.
        """
        pieces = {unit.piece for unit in units}
        if len(pieces) > 1:
            return "units"
        return "pieces" if True in pieces else "Clips"

    def _coverage_floor(self) -> float:
        """Return the share of the recorded span a day file must keep to pass.

        The `thin-days` switch owns this rule in both places it is asked: before
        anything is built (:meth:`_coverage_problem`) and in the built file's own
        check. `refuse-thin` keeps the old floor of half the recorded span;
        `keep-going` (live) sets no floor at all, because a thin day is built and
        reported rather than refused.
        """
        from . import cleanup_checks

        if self.thin_days == THIN_DAYS_REFUSE:
            return cleanup_checks.COVERAGE_FLOOR
        return 0.0

    @staticmethod
    def _check_diagnostic(verdict, stage: str, measurement=None) -> str:
        """Return exact check facts for the labelled detail of a refusal.

        The human sentence says the cause in plain words; this tail keeps the
        exact endpoints, the clock they were compared on, the picture counts and
        the check row, so a fixer can tell a rounding boundary from a real
        disagreement without decoding the files again.
        """
        row = getattr(verdict, "failed", "") or ",".join(
            getattr(verdict, "failures", ()) or ()
        )
        measured = (
            measurement
            if measurement is not None
            else getattr(verdict, "measurement", None)
        )
        parts = [f"check {row} at the {stage}" if row else f"the {stage}"]
        if measured is None:
            return "; ".join(parts)
        copy = getattr(measured, "copy", None)
        if copy is not None:
            original = getattr(measured, "original", None)
            parts.append(
                f"copy pictures {copy.pictures} (native {copy.native_pictures}, "
                f"basis {copy.count_basis})"
            )
            if original is not None:
                parts.append(
                    f"Original pictures {original.pictures} (native "
                    f"{original.native_pictures}, basis {original.count_basis})"
                )
            problem = getattr(copy, "clock_problem", "")
            if problem:
                parts.append(f"presentation clock unavailable: {problem}")
            else:
                parts.append(
                    "clock basis: presentation clock; copy picture end "
                    f"{copy.picture_end_on_clock:.6f} s (start "
                    f"{copy.picture_start_seconds:.6f} s) and sound end "
                    f"{copy.sound_end_on_clock:.6f} s (start "
                    f"{copy.sound_start_seconds:.6f} s)"
                )
                if original is not None:
                    parts.append(
                        f"Original picture end {original.picture_end_on_clock:.6f} s "
                        f"and sound end {original.sound_end_on_clock:.6f} s"
                    )
            exact = getattr(copy, "exact", None)
            if exact is not None:
                if exact.available:
                    parts.append(
                        f"exact {exact.route} proof: picture end "
                        f"{float(exact.picture_end):.6f} s and sound end "
                        f"{float(exact.sound_end):.6f} s ("
                        f"{exact.difference_microseconds} us signed sound minus picture)"
                    )
                else:
                    parts.append(
                        f"exact {exact.route} proof unavailable: {exact.problem}"
                    )
            return "; ".join(parts)
        if hasattr(measured, "pieces"):
            expected = sum(piece.pictures for piece in measured.pieces)
            parts.append(
                f"day file pictures {measured.pictures} from {expected} expected; "
                f"clock basis: presentation clock; picture end "
                f"{measured.picture_end_on_clock:.6f} s and sound end "
                f"{measured.sound_end_on_clock:.6f} s"
            )
            problem = getattr(measured, "clock_problem", "")
            if problem:
                parts.append(f"presentation clock unavailable: {problem}")
            exact = getattr(measured, "exact", None)
            if exact is not None:
                if exact.available:
                    parts.append(
                        f"exact {exact.route} proof: picture end "
                        f"{float(exact.picture_end):.6f} s and sound end "
                        f"{float(exact.sound_end):.6f} s ("
                        f"{exact.difference_microseconds} us signed sound minus picture)"
                    )
                else:
                    parts.append(
                        f"exact {exact.route} proof unavailable: {exact.problem}"
                    )
            return "; ".join(parts)
        parts.append(
            f"pictures {measured.pictures} (native "
            f"{getattr(measured, 'native_pictures', measured.pictures)}, basis "
            f"{getattr(measured, 'count_basis', '')}); clock basis: presentation "
            f"clock; picture end {measured.picture_end_on_clock:.6f} s and sound "
            f"end {measured.sound_end_on_clock:.6f} s"
        )
        problem = getattr(measured, "clock_problem", "")
        if problem:
            parts.append(f"presentation clock unavailable: {problem}")
        exact = getattr(measured, "exact", None)
        if exact is not None:
            if exact.available:
                parts.append(
                    f"exact {exact.route} proof: picture end "
                    f"{float(exact.picture_end):.6f} s and sound end "
                    f"{float(exact.sound_end):.6f} s ("
                    f"{exact.difference_microseconds} us signed sound minus picture)"
                )
            else:
                parts.append(
                    f"exact {exact.route} proof unavailable: {exact.problem}"
                )
        return "; ".join(parts)

    def _verify_against_original(
        self,
        source_path: str,
        output_path: str,
        before: Optional[DecodedFacts] = None,
        accounting: Optional[object] = None,
        box: Optional[object] = None,
        require_exact: bool = False,
    ) -> Optional[str]:
        """Return a plain sentence when *output_path* is not a good day file.

        Two checks judge it, and both live in ``cleanup_checks``, so the numbers
        are compared in one place at the bands the design fixes and no step keeps
        an allowance of its own:

        * the Fixed Copy check (F1-F5), against the Original the copy was
          written from. A copied picture holds exactly the Original's pictures —
          a copy neither makes nor loses one — while a picture that was encoded
          again is compared through the same conversion, with the wider band its
          own rounding needs. Its picture time is within 0.1 seconds of the
          Original's, its sound ends with its pictures, and it can be read under
          the name it now owns.
        * the day-file check (D1-D7) for what a day file must pass besides that:
          the same sound rule, and — when every Clip's own declared length could
          be read — the day's own accounting.

        *before* is the Original's decoded facts when the caller already holds
        them. Only the picture's shape is read from it, because whether the
        picture was copied or rebuilt decides which count row applies.

        The copy is measured under the name it has at this moment, which is the
        temporary name before the move and the day file's real name after it. The
        proof at the new home is therefore a proof of the real name, exactly as
        P3 requires.
        """
        problem = self._check_against_original(
            source_path,
            output_path,
            before,
            accounting,
            box=box,
            require_exact=require_exact,
        )
        if problem is None:
            return None
        sentence = f"{problem.sentence} (the {problem.stage})"
        return say_plainly(sentence, problem.detail)

    def _check_against_original(
        self,
        source_path: str,
        output_path: str,
        before: Optional[DecodedFacts] = None,
        accounting: Optional[object] = None,
        box: Optional[object] = None,
        require_exact: bool = False,
        capture: Optional[dict] = None,
    ) -> Optional[ProofProblem]:
        """Return the structured reason *output_path* failed, or ``None``.

        This is the shared work under :meth:`_verify_against_original` and the
        single-Clip exact route: it keeps which stage stopped the file, its
        verdict and measurement, and whether the proof was unavailable rather
        than merely refused. With *require_exact* the same bytes are read once
        with exact presented endpoints and those endpoints feed F4/D4 only; an
        unavailable exact proof refuses the artifact instead of guessing.
        """
        from . import cleanup_checks

        reshaped = not (
            before is not None
            and before.shape is not None
            and before.shape.matches(box)
        )
        try:
            measured = cleanup_checks.measure_fixed_copy(
                self._tool_path,
                output_path,
                source_path,
                self._watch,
                day_name=output_path,
                picture_copied=not reshaped,
                retimed=reshaped,
                # The health read already holds the Original's numbers, so a Clip is
                # never decoded twice for the same question.
                original=self._measured_unit(source_path),
                day_box=box,
                shape_reader=self._read_shape,
                sound_reader=self._sound_reader,
                continuous_picture_clock=self._continuous_picture_clock(),
            )
        except MachineToolFault:
            raise
        except ClipUnreadable as error:
            return ProofProblem(
                sentence=(
                    "the copy's own proof was unavailable at the Fixed Copy "
                    f"check: {error}"
                ),
                stage=STAGE_FIXED_COPY,
                unavailable=True,
            )
        if measured is None:
            return ProofProblem(
                sentence=(
                    "the copy's own proof was unavailable at the Fixed Copy "
                    "check: the Original could not be decoded before the fix"
                ),
                stage=STAGE_FIXED_COPY,
                unavailable=True,
            )
        if require_exact:
            exact = cleanup_checks.read_exact_for_copy(
                self._tool_path, output_path, measured, self._watch
            )
            measured = cleanup_checks.attach_exact_copy(measured, exact)
            if capture is not None:
                capture["exact"] = exact
                capture["copy_measurement"] = measured
                capture["route"] = exact.route

        verdict = cleanup_checks.check_fixed_copy(measured)
        if capture is not None:
            capture["fixed_verdict"] = verdict
        if not verdict.passed:
            exact_unavailable = bool(
                getattr(measured.copy, "exact", None) is not None
                and not measured.copy.exact.available
                and verdict.failed == cleanup_checks.ROW_F4
            )
            unavailable = bool(
                (
                    getattr(measured.copy, "clock_problem", "")
                    and getattr(measured.copy, "exact", None) is None
                )
                and verdict.failed == cleanup_checks.ROW_F4
            ) or exact_unavailable
            problem = ProofProblem(
                sentence=self._copy_problem(verdict),
                stage=STAGE_FIXED_COPY,
                verdict=verdict,
                measurement=measured,
                unavailable=unavailable,
                detail=self._check_diagnostic(
                    verdict, STAGE_FIXED_COPY, measured
                ),
            )
            if require_exact:
                # A leading F4 refusal can hide the single-file D rows. Evaluate
                # them on the same exact bundle so a write can never be planned
                # while another required row already fails.
                day = self._day_measurement_from_copy(measured, accounting, box=box)
                day_verdict = cleanup_checks.check_day_file(
                    day, coverage_floor=self._coverage_floor()
                )
                if capture is not None:
                    capture["day"] = day
                    capture["day_verdict"] = day_verdict
            return problem

        day = self._day_measurement_from_copy(measured, accounting, box=box)
        day_verdict = cleanup_checks.check_day_file(
            day, coverage_floor=self._coverage_floor()
        )
        if capture is not None:
            capture["day"] = day
            capture["day_verdict"] = day_verdict
        if day_verdict.passed:
            self._note_accepted_band(day_verdict, output_path)
            return None
        problem = self._day_problem(day_verdict)
        exact_unavailable = bool(
            getattr(day, "exact", None) is not None
            and not day.exact.available
            and day_verdict.failed == cleanup_checks.ROW_D4
        )
        unavailable = bool(
            (
                getattr(day, "clock_problem", "")
                and getattr(day, "exact", None) is None
            )
            and day_verdict.failed == cleanup_checks.ROW_D4
        ) or exact_unavailable
        diagnostic = self._check_diagnostic(
            day_verdict, STAGE_SINGLE_FILE, day
        )
        combined = "; ".join(
            part for part in (problem.detail, diagnostic) if part
        )
        return ProofProblem(
            sentence=say_plainly(problem.plain, problem.detail),
            stage=STAGE_SINGLE_FILE,
            verdict=day_verdict,
            measurement=day,
            unavailable=unavailable,
            detail=combined,
        )

    def _read_picture_sequence_packets(
        self, path: str
    ) -> Tuple[Optional[object], str]:
        """Read one file's ordered picture packet digest, or say why not."""
        try:
            outcome = self._watch(
                build_picture_sequence_command(
                    self._tool_path, path
                )
            )
            status = outcome_return_code(outcome)
            if status != 0:
                return (
                    None,
                    f"the ordered picture sequence read failed (status {status})",
                )
            packets = source_packets_from_outcome(outcome)
        except (tool_watchdog.ToolWentSilent, MachineToolFault):
            raise
        except Exception as error:
            return (
                None,
                "the ordered picture sequence read was unavailable "
                f"({_one_line(str(error)) if str(error) else type(error).__name__})",
            )
        if getattr(packets, "unsafe", False):
            return None, "the ordered picture sequence report was incomplete"
        if not getattr(packets, "payload_hash_seen", False):
            return (
                None,
                "ordered picture payload hashes were unavailable",
            )
        return packets, ""

    def _correction_disk_problem(
        self, baseline_path: str
    ) -> Optional[str]:
        """Return why the drive cannot hold baseline and candidate together."""
        if self._disk_rule.ignore:
            return None
        try:
            baseline_size = os.path.getsize(baseline_path)
            available = self._free_space_bytes(self._day_folder)
        except OSError as error:
            return (
                "the disk room for the retained baseline and replacement could "
                f"not be checked ({_one_line(str(error))})"
            )
        if baseline_size <= 0:
            return "the retained baseline held no bytes to size the replacement"
        required = baseline_size * 2
        floor = self._disk_rule.floor_bytes()
        if available < required or available - required < floor:
            return (
                "there is not enough free room to keep the baseline and write a "
                f"distinct replacement while keeping the floor clear "
                f"(need {required} bytes, {available} free, floor {floor})"
            )
        return None

    def _prove_corrected_final(
        self,
        output_path: str,
        source_path: str,
        facts,
        accounting,
        box,
        expectation: Mapping,
    ) -> Optional[str]:
        """Prove a corrected output again at its final name, media included."""
        from . import cleanup_checks

        capture: dict = {}
        problem = self._check_against_original(
            source_path,
            output_path,
            facts,
            accounting,
            box=box,
            require_exact=True,
            capture=capture,
        )
        if problem is not None:
            return f"{problem.sentence} (the {problem.stage})"
        exact = capture.get("exact")
        if exact is None or not getattr(exact, "available", False):
            return (
                "the final-name replacement's exact presentation proof was "
                "unavailable (the final-name replacement proof)"
            )
        measured_copy = getattr(
            capture.get("copy_measurement"), "copy", None
        )
        if (
            measured_copy is None
            or measured_copy.sound != cleanup_checks.SOUND_KEPT
            or measured_copy.decode_failures
        ):
            return (
                "the final-name replacement sound did not decode cleanly as "
                "kept sound (the final-name replacement proof)"
            )
        replacement_packets, sequence_problem = self._read_picture_sequence_packets(
            output_path
        )
        if replacement_packets is None:
            return (
                "the final-name replacement picture payload sequence could not "
                f"be proved: {sequence_problem} (the final-name replacement proof)"
            )
        picture_check = cleanup_checks.check_replacement_picture(
            expectation.get("baseline_packets"),
            replacement_packets,
            expectation.get("baseline_exact"),
            exact,
        )
        if not picture_check.ok:
            return (
                f"{picture_check.problem} (the final-name replacement proof)"
            )
        sound_check = cleanup_checks.check_replacement_sound(
            expectation.get("plan"), exact
        )
        if not sound_check.ok:
            return f"{sound_check.problem} (the final-name replacement proof)"
        return None

    def _build_exact_review(
        self,
        *,
        exact_problem,
        capture: dict,
        route_default: str,
        original_stage: str,
        original_sentence: str,
        cleanup_checks,
        artifact_measurement=None,
    ) -> ExactReview:
        """Build the shared read-only exact review for single and copy routes."""
        route = capture.get("route") or route_default
        exact = capture.get("exact")
        if exact is None and exact_problem is not None:
            measured_exact = getattr(
                getattr(exact_problem, "measurement", None), "exact", None
            )
            if measured_exact is not None:
                exact = measured_exact
            else:
                copy_measurement = getattr(
                    getattr(exact_problem, "measurement", None), "copy", None
                )
                exact = getattr(copy_measurement, "exact", None)
        fixed_verdict = (
            capture.get("fixed_verdict")
            if "fixed_verdict" in capture
            else capture.get("verdict")
        )
        copy_measurement = (
            capture.get("copy_measurement")
            if "copy_measurement" in capture
            else capture.get("measurement")
        )
        day_verdict = capture.get("day_verdict")
        day_measurement = capture.get("day")
        if exact_problem is None:
            return ExactReview(
                stage=original_stage,
                route=route,
                original_refusal=original_sentence,
                passed=True,
                deciding=(
                    "exact proof passed every required check on the same bytes; "
                    "the old refusal was not confirmed by the exact timing"
                ),
                exact=exact,
                artifact_measurement=artifact_measurement,
                fixed_verdict=fixed_verdict,
                day_verdict=day_verdict,
                copy_measurement=copy_measurement,
                day_measurement=day_measurement,
            )
        unavailable = bool(
            exact_problem.unavailable
            or (exact is not None and not getattr(exact, "available", False))
        )
        failures = tuple(
            getattr(getattr(exact_problem, "verdict", None), "failures", ()) or ()
        )
        sound_refused = any(
            row in (cleanup_checks.ROW_F4, cleanup_checks.ROW_D4)
            for row in failures
        )
        sound_passed = bool(
            exact is not None
            and getattr(exact, "available", False)
            and not sound_refused
        )
        return ExactReview(
            stage=original_stage,
            route=route,
            original_refusal=original_sentence,
            passed=False,
            unavailable=unavailable and not sound_passed,
            deciding=(
                f"the exact proof decided at the {exact_problem.stage}: "
                f"{exact_problem.sentence}"
            ),
            exact_sound_passed=sound_passed,
            exact=exact,
            problem=exact_problem,
            deciding_row=getattr(
                getattr(exact_problem, "verdict", None), "failed", ""
            ),
            artifact_measurement=artifact_measurement,
            fixed_verdict=fixed_verdict,
            day_verdict=day_verdict,
            copy_measurement=copy_measurement,
            day_measurement=day_measurement,
        )

    def _sound_correction_inputs(
        self, review, cleanup_checks, *, facts, include_day: bool
    ):
        """Return the shared gate inputs one correction review supplies."""
        fixed_verdict = review.fixed_verdict
        if fixed_verdict is None and review.problem is not None:
            if review.problem.stage == STAGE_FIXED_COPY:
                fixed_verdict = getattr(review.problem, "verdict", None)
        day_verdict = None
        if include_day:
            day_verdict = review.day_verdict
            if day_verdict is None and review.problem is not None:
                if review.problem.stage == STAGE_SINGLE_FILE:
                    day_verdict = getattr(review.problem, "verdict", None)
        copy_measurement = review.copy_measurement
        if copy_measurement is None and review.problem is not None:
            measured = getattr(review.problem, "measurement", None)
            copy_measurement = getattr(measured, "copy", measured)
        measured_copy = getattr(copy_measurement, "copy", copy_measurement)
        sound_shape = getattr(
            measured_copy, "sound", cleanup_checks.SOUND_KEPT
        )
        sound_usable = bool(
            facts.has_usable_sound and not facts.sound_decode_failed
        )
        silence_declared = bool(
            getattr(measured_copy, "silence_declared", False)
            or getattr(facts, "silence_declared", False)
        )
        return (
            fixed_verdict,
            day_verdict,
            sound_shape,
            sound_usable,
            silence_declared,
        )

    def _judge_replacement_candidate(
        self,
        path: str,
        baseline_packets,
        plan,
        baseline_exact,
        cleanup_checks,
        *,
        problem,
        exact,
        failed_copy,
        measured_value,
    ) -> ReplacementAttemptResult:
        """Shared independent proof of one written sound-correction candidate."""
        if problem is not None:
            unavailable = bool(
                problem.unavailable
                or (
                    exact is not None
                    and not getattr(exact, "available", False)
                )
            )
            rows = tuple(
                getattr(
                    getattr(problem, "verdict", None), "failures", ()
                )
                or ()
            )
            failed_check = rows[0] if rows else ""
            if not failed_check and unavailable:
                failed_check = cleanup_checks.ROW_F4
            return ReplacementAttemptResult(
                state="unavailable" if unavailable else "refused",
                problem=problem.sentence,
                failed_check=failed_check,
                exact=exact,
                measured=measured_value,
                detail=problem.detail,
            )
        if exact is None or not getattr(exact, "available", False):
            return ReplacementAttemptResult(
                state="unavailable",
                problem=(
                    "the replacement's exact presentation proof was unavailable"
                ),
                failed_check=cleanup_checks.ROW_F4,
                exact=exact,
                measured=measured_value,
            )
        if (
            failed_copy is None
            or failed_copy.sound != cleanup_checks.SOUND_KEPT
            or failed_copy.decode_failures
        ):
            return ReplacementAttemptResult(
                state="refused",
                problem=(
                    "the replacement sound did not decode cleanly as kept sound"
                ),
                failed_check="replacement sound content",
                exact=exact,
                measured=measured_value,
            )
        replacement_packets, sequence_problem = (
            self._read_picture_sequence_packets(path)
        )
        if replacement_packets is None:
            return ReplacementAttemptResult(
                state="unavailable",
                problem=(
                    "the replacement picture payload sequence could not be "
                    f"proved ({sequence_problem})"
                ),
                failed_check="replacement picture proof",
                exact=exact,
                measured=measured_value,
            )
        picture_check = cleanup_checks.check_replacement_picture(
            baseline_packets,
            replacement_packets,
            baseline_exact,
            exact,
        )
        if not picture_check.ok:
            return ReplacementAttemptResult(
                state=(
                    "unavailable"
                    if picture_check.state == "unavailable"
                    else "refused"
                ),
                problem=picture_check.problem,
                failed_check="replacement picture proof",
                exact=exact,
                measured=measured_value,
            )
        sound_check = cleanup_checks.check_replacement_sound(plan, exact)
        if not sound_check.ok:
            return ReplacementAttemptResult(
                state=(
                    "unavailable"
                    if sound_check.state == "unavailable"
                    else "refused"
                ),
                problem=sound_check.problem,
                failed_check="replacement sound coverage",
                exact=exact,
                measured=measured_value,
            )
        return ReplacementAttemptResult(
            state="ok",
            exact=exact,
            measured=measured_value,
        )

    def _attempt_sound_correction(
        self,
        person_name: str,
        *,
        stage: str,
        route: str,
        original_refusal: str,
        baseline_path: str,
        baseline_exact: object,
        source_path: str,
        baseline_target_seconds,
        fixed_verdict,
        day_verdict,
        sound_shape: str,
        sound_usable: bool,
        silence_declared: bool,
        candidate_path: str,
        creation_time: datetime.datetime,
        verify_candidate: Callable[[str, object, object], ReplacementAttemptResult],
        checked_problem: Optional[ProofProblem] = None,
        final_path: str = "",
    ) -> ScratchAttemptOutcome:
        """Run the shared one-write sample correction for one refused artifact."""
        from . import cleanup_checks

        def held(record, checked=None):
            return ScratchAttemptOutcome(
                "correction_held",
                checked=checked or checked_problem,
                correction_record=record,
                artifact_path=baseline_path,
            )

        gate = cleanup_checks.gate_sound_correction(
            fixed_verdict,
            day_verdict,
            exact=baseline_exact,
            sound_shape=sound_shape,
            sound_usable=sound_usable,
            silence_declared=silence_declared,
        )
        if not gate.allowed:
            reason_text = gate.reason
            if gate.reason_kind == "proof_unavailable" and getattr(
                baseline_exact, "problem", ""
            ):
                reason_text = f"{gate.reason}: {baseline_exact.problem}"
            record = cleanup_checks.SoundCorrectionRecord(
                stage=stage,
                route=route,
                original_refusal=original_refusal,
                outcome="held_no_write",
                reason_kind=gate.reason_kind,
                reason=reason_text,
                before_picture_end=getattr(baseline_exact, "picture_end", None),
                before_sound_end=getattr(baseline_exact, "sound_end", None),
                failed_check=gate.failed_check,
                source_path=source_path,
                final_path=final_path,
                refusal_cause=gate.reason_kind,
            )
            return held(record)

        if self._android_policy():
            mapping = cleanup_checks.read_sound_source_mapping(
                self._tool_path, source_path, self._watch
            )
        else:
            mapping = cleanup_checks.read_sound_source_mapping_with_fallback(
                self._tool_path,
                source_path,
                self._watch,
                picture_end=getattr(baseline_exact, "picture_end", None),
            )
        if not mapping.available:
            record = cleanup_checks.SoundCorrectionRecord(
                stage=stage,
                route=route,
                original_refusal=original_refusal,
                outcome="held_no_write",
                reason_kind="mapping_unavailable",
                reason=mapping.problem,
                before_picture_end=getattr(baseline_exact, "picture_end", None),
                before_sound_end=getattr(baseline_exact, "sound_end", None),
                failed_check=gate.failed_check,
                source_path=source_path,
                final_path=final_path,
                mapping_route=getattr(mapping, "evidence_route", ""),
                refusal_cause=(
                    getattr(mapping, "refusal_kind", "")
                    or "mapping_unavailable"
                ),
                explanation=getattr(mapping, "explanation", ""),
            )
            return held(record)
        corroboration = cleanup_checks.read_sound_corroboration(
            self._tool_path,
            source_path,
            baseline_path,
            mapping,
            baseline_exact,
            self._run,
        )
        plan = cleanup_checks.build_sound_correction_plan(
            mapping,
            baseline_exact.picture_end,
            baseline_target_seconds,
            baseline_exact,
            corroboration=corroboration,
        )
        if not plan.safe_to_write:
            record = cleanup_checks.correction_record_from_plan(
                plan,
                stage=stage,
                route=route,
                original_refusal=original_refusal,
                baseline_exact=baseline_exact,
                source_path=source_path,
                final_path=final_path,
                outcome="held_no_write",
                failed_check=gate.failed_check,
            )
            return held(record)

        if os.path.lexists(candidate_path) or os.path.abspath(
            candidate_path
        ) in {
            os.path.abspath(baseline_path),
            os.path.abspath(source_path),
        }:
            record = cleanup_checks.correction_record_from_plan(
                plan,
                stage=stage,
                route=route,
                original_refusal=original_refusal,
                baseline_exact=baseline_exact,
                source_path=source_path,
                final_path=final_path,
                outcome="held_no_write",
                failed_check=gate.failed_check,
            )
            record = replace(
                record,
                reason_kind="ownership_hold",
                reason=(
                    "the distinct replacement path is occupied or names an "
                    "existing input, so nothing was written"
                ),
                detail="ownership hold: candidate path was not a free owned scratch path",
            )
            return held(record)

        disk_problem = self._correction_disk_problem(baseline_path)
        if disk_problem:
            record = cleanup_checks.correction_record_from_plan(
                plan,
                stage=stage,
                route=route,
                original_refusal=original_refusal,
                baseline_exact=baseline_exact,
                source_path=source_path,
                final_path=final_path,
                outcome="held_no_write",
                failed_check=gate.failed_check,
            )
            record = replace(
                record,
                reason_kind="disk_hold",
                reason=disk_problem,
                detail="disk room check failed before the correction write",
            )
            return held(record)

        baseline_packets, sequence_problem = self._read_picture_sequence_packets(
            baseline_path
        )
        if baseline_packets is None:
            record = cleanup_checks.correction_record_from_plan(
                plan,
                stage=stage,
                route=route,
                original_refusal=original_refusal,
                baseline_exact=baseline_exact,
                source_path=source_path,
                final_path=final_path,
                outcome="held_no_write",
                failed_check=gate.failed_check,
            )
            record = replace(
                record,
                reason_kind="proof_unavailable",
                reason=(
                    "the baseline picture payload sequence could not be proved, "
                    f"so a replacement could not be checked ({sequence_problem})"
                ),
                detail=sequence_problem,
            )
            return held(record)

        self._register_owned_scratch(candidate_path)
        command = clip_normalizer.build_sound_correction_command(
            baseline_path,
            source_path,
            candidate_path,
            creation_time,
            sample_boundary=int(plan.sample_boundary),
            origin_samples=int(plan.origin_samples or 0),
            sample_rate=int(plan.sample_rate),
            tool_path=self._tool_path,
            fill_gaps=bool(getattr(plan, "has_internal_gaps", False)),
        )
        try:
            outcome = self._watch(
                command, discard=(candidate_path,), expect_progress=True
            )
            ok_write = bool(
                outcome_succeeded(outcome) and self._has_content(candidate_path)
            )
        except BaseException:
            self._remove_quietly(candidate_path)
            raise
        if not ok_write:
            failure = describe_tool_failure_outcome(outcome)
            self._remove_quietly(candidate_path)
            record = cleanup_checks.correction_record_from_plan(
                plan,
                stage=stage,
                route=route,
                original_refusal=original_refusal,
                baseline_exact=baseline_exact,
                source_path=source_path,
                final_path=final_path,
                outcome="write_failed",
                failed_check=gate.failed_check,
                detail=say_plainly(failure.plain, failure.detail),
            )
            return ScratchAttemptOutcome(
                "correction_write_failed",
                checked=checked_problem,
                correction_record=record,
                artifact_path=baseline_path,
                write_failed=True,
                rewrite_problem=failure,
            )

        try:
            result = verify_candidate(candidate_path, baseline_packets, plan)
        except BaseException:
            self._remove_quietly(candidate_path)
            raise
        if result.state == "ok":
            record = cleanup_checks.correction_record_from_plan(
                plan,
                stage=stage,
                route=route,
                original_refusal=original_refusal,
                baseline_exact=baseline_exact,
                source_path=source_path,
                final_path=final_path,
                outcome="written_and_proved",
                after_exact=result.exact,
                detail=result.detail,
            )
            expectation = {
                "plan": plan,
                "baseline_exact": baseline_exact,
                "baseline_packets": baseline_packets,
            }
            self._remove_quietly(baseline_path)
            return ScratchAttemptOutcome(
                "corrected",
                measured=result.measured,
                checked=checked_problem,
                artifact_path=candidate_path,
                correction_record=record,
                replacement_expectation=expectation,
            )
        self._remove_quietly(candidate_path)
        if result.state == "unavailable":
            record = cleanup_checks.correction_record_from_plan(
                plan,
                stage=stage,
                route=route,
                original_refusal=original_refusal,
                baseline_exact=baseline_exact,
                source_path=source_path,
                final_path=final_path,
                outcome="proof_unavailable",
                failed_check=result.failed_check or gate.failed_check,
                after_exact=result.exact,
                detail=result.problem,
            )
            record = replace(record, reason_kind="replacement_proof_unavailable", reason=result.problem)
            return ScratchAttemptOutcome(
                "correction_proof_unavailable",
                checked=checked_problem,
                correction_record=record,
                artifact_path=baseline_path,
            )
        record = cleanup_checks.correction_record_from_plan(
            plan,
            stage=stage,
            route=route,
            original_refusal=original_refusal,
            baseline_exact=baseline_exact,
            source_path=source_path,
            final_path=final_path,
            outcome="replacement_refused",
            failed_check=result.failed_check or gate.failed_check,
            after_exact=result.exact,
            detail=result.detail or result.problem,
        )
        record = replace(
            record,
            reason_kind="written_replacement_refused",
            reason=result.problem,
        )
        return ScratchAttemptOutcome(
            "correction_refused",
            measured=result.measured,
            checked=checked_problem,
            correction_record=record,
            artifact_path=baseline_path,
        )

    @staticmethod
    def _copy_problem(verdict) -> str:
        """Return the one sentence a human reads for a Fixed Copy that failed.

        The check decides *that* the copy failed and which table row refused it;
        the sentence is built here in the wording the design fixes for a person:
        the two counts beside each other, the two picture times beside each
        other, or the check's own sound and name reason, which already stand
        alone.
        """
        row = verdict.failed
        measured = verdict.measurement
        copy = measured.copy
        original = measured.original
        if row == "F1":
            return (
                f"the fixed copy has {copy.pictures} frames where the Original "
                f"has {original.pictures}"
            )
        from . import cleanup_checks

        if row == cleanup_checks.ROW_F2:
            if not copy.picture_count_proved or not original.picture_count_proved:
                return verdict.reason
            return (
                f"the fixed copy has {copy.pictures} pictures where the Original "
                f"becomes {original.pictures} at 30 frames a second"
            )
        if row == "F3":
            if measured.encoded_again:
                copy_time = copy.picture_seconds
                original_time = original.picture_seconds
            else:
                copy_time = copy.recording_seconds
                original_time = original.recording_seconds
            return (
                f"the fixed copy is {copy_time:.2f} seconds long where the "
                f"Original is {original_time:.2f}"
            )
        if row == cleanup_checks.ROW_F4:
            exact = getattr(copy, "exact", None)
            if exact is not None and not exact.available:
                return (
                    "the fixed copy's exact sound-end proof was unavailable at "
                    f"the Fixed Copy check: {verdict.reason}"
                )
            if getattr(copy, "clock_problem", "") and exact is None:
                return (
                    "the fixed copy's sound-end proof was unavailable at the "
                    f"Fixed Copy check: {verdict.reason}"
                )
            return (
                f"the fixed copy's sound does not end with its pictures: "
                f"{verdict.reason}"
            )
        if row == "F6":
            return (
                f"the fixed copy is not the day's own frame: {verdict.reason}"
            )
        return f"the fixed copy could not be read as a day file: {verdict.reason}"

    def _day_measurement_from_copy(self, measured, accounting, box=None) -> object:
        """Return a copied single-Clip day file's numbers as a day measurement.

        A one-unit day whose picture was copied *is* the file the Fixed Copy
        check just read, so its day-file rows are judged on those same numbers
        rather than on a second decode of the same bytes: its picture count is
        the count that decode made, its sound end is where that decode's sound
        stopped (or its picture end when it has no sound at all, which is as long
        as the file can be), and its picture timeline is its own.

        Its claim against the Clips is the Fixed Copy check's own comparison —
        F1 or F2 — because for one file that *is* the count comparison; the day's
        piece here carries the count the file really holds, so D2 restates it
        honestly instead of borrowing an allowance a copied picture does not
        need.
        """
        from . import cleanup_checks

        copy = measured.copy
        pictures = copy.own_pictures if copy.own_pictures is not None else copy.pictures
        file_seconds = (
            copy.recording_seconds
            if copy.sound == cleanup_checks.SOUND_ABSENT
            else copy.sound_seconds
        )
        return cleanup_checks.DayMeasurement(
            pictures=pictures,
            file_seconds=file_seconds,
            picture_end_seconds=copy.recording_seconds,
            pieces=(cleanup_checks.PieceVerdict(pictures=pictures),),
            groups_joined=1,
            recorded_seconds=accounting.recorded_seconds if accounting else 0.0,
            kept_seconds=accounting.kept_seconds if accounting else 0.0,
            missing_seconds=accounting.missing_seconds if accounting else 0.0,
            dead_tail_seconds=accounting.dead_tail_seconds if accounting else 0.0,
            sound_only_seconds=(
                accounting.sound_only_seconds if accounting else 0.0
            ),
            source_time_problem=(
                accounting.source_time_problem if accounting else ""
            ),
            rounding_slack_seconds=(
                accounting.rounding_slack_seconds
                if accounting
                else Fraction(0)
            ),
            read_name=measured.read_name,
            final_name=measured.day_name,
            readable=measured.readable,
            merged=False,
            day_box=box,
            frame=copy.frame,
            codec=copy.codec,
            sound=copy.sound,
            picture_start_seconds=copy.picture_start_seconds,
            sound_start_seconds=copy.sound_start_seconds,
            clock_problem=copy.clock_problem,
            native_pictures=(
                copy.native_pictures if copy.own_pictures is not None else 0
            ),
            exact=getattr(copy, "exact", None),
        )

    @staticmethod
    def _day_problem(verdict) -> Failure:
        """Return the day-file failure a check refused the file with, in words.

        The check decides that the file failed and which table row refused it;
        the sentence a person reads is built here in the wording the design fixes
        — the two picture counts beside each other, the two lengths beside each
        other — and the remaining rows use the check's own reason, which already
        names the numbers a fixer needs.
        """
        row = verdict.failed
        measured = verdict.measurement
        if row == "D1":
            return Failure(
                plain=(
                    "the day file was built from a piece that did not pass its "
                    "own check, so it is not a copy of the day"
                ),
                detail=verdict.reason,
            )
        if row == "D2":
            return Failure(
                plain=(
                    "the day file does not hold the pictures its Clips did, so it "
                    "is not a complete copy of the day"
                ),
                detail=(
                    f"the day file has {measured.pictures} pictures where the "
                    f"Clips it was built from have "
                    f"{sum(piece.pictures for piece in measured.pieces)}"
                ),
                names_expected=True,
            )
        if row == "D3":
            return Failure(
                plain=(
                    "the day file came out the wrong length, so it is not a "
                    "complete copy of the day"
                ),
                detail=(
                    f"the day file is {measured.file_seconds:.2f} seconds long "
                    f"where its pictures are {measured.picture_seconds:.2f}"
                ),
                names_expected=True,
            )
        from . import cleanup_checks

        if row == cleanup_checks.ROW_D4:
            exact = getattr(measured, "exact", None)
            if (exact is not None and not exact.available) or (
                getattr(measured, "clock_problem", "") and exact is None
            ):
                return Failure(
                    plain=(
                        "the day file's exact sound-end proof was unavailable at "
                        "the day-file check, so it is not a complete copy of the day"
                    ),
                    detail=verdict.reason,
                    names_expected=True,
                )
            return Failure(
                plain=(
                    "the day file's sound does not end with its pictures, so it "
                    "is not a complete copy of the day"
                ),
                detail=verdict.reason,
                names_expected=True,
            )
        if row == "D5":
            return Failure(
                plain="the day file could not be read back to check its pictures",
                detail=verdict.reason,
                names_expected=True,
            )
        if row == "D6":
            return Failure(
                plain=(
                    "the day file keeps less than half of what the day recorded, "
                    "so it is not a copy of the day"
                ),
                detail=verdict.reason,
                names_expected=True,
            )
        if row == "D8":
            return Failure(
                plain=(
                    "the day file is not the frame the day is written in, so it is "
                    "not a copy of the day"
                ),
                detail=verdict.reason,
                names_expected=True,
            )
        if getattr(measured, "source_time_problem", ""):
            return Failure(
                plain=(
                    "the day file's source time could not be verified, so it is not "
                    "a complete copy of the day"
                ),
                detail=verdict.reason,
                names_expected=True,
            )
        return Failure(
            plain=(
                "the day file's own numbers do not add up, so it is not a "
                "complete copy of the day"
            ),
            detail=verdict.reason,
            names_expected=True,
        )

    @staticmethod
    def _note_accepted_band(verdict, path: str) -> None:
        """Say, once, the sentence a check wants said about an accepted file."""
        if verdict.note:
            logger.info(
                f"'{os.path.basename(path)}' passed with a note - {verdict.note}."
            )

    @staticmethod
    def _is_healthy_contributor(clip: HealedClip) -> bool:
        """True for a healthy, untouched Clip that contributes units to the day."""
        return (
            not clip.empty
            and not clip.lost
            and not clip.cut
            and not clip.rebuilt
            and not clip.picture_built
            and bool(clip.units)
        )

    def _day_accounting(
        self,
        healed: HealedPerson,
        kept_seconds: Optional[float] = None,
        copied_single: bool = False,
    ) -> Optional[object]:
        """Return the day's own numbers, or ``None`` when they cannot be known.

        D7 asks one question: what the day keeps, plus what is missing, plus the
        recorded sound-only extension intentionally left out, plus the ends where
        the recorder stopped, is the day's recorded span, to within one picture
        frame for each Clip.

        * what the day keeps is the picture length the day file will have. A
          copy-joined day passes the exact sum of its copies' measured picture
          lengths; a single-Clip day whose picture was re-encoded uses its picture
          count over 30; a copied single-Clip day keeps the native picture time
          measured from the source presentation intervals;
        * what is missing is each cut or rebuilt Clip's own missing time — the
          declared recording no admitted piece holds;
        * for each healthy untouched Clip, its own container declaration and
          picture presentation intervals are measured independently. Recorded
          sound continuing after the last picture is the sound-only extension
          intentionally excluded; a declared interval after both the last picture
          and the last sound is the independent recorder-stop tail. A healthy
          Clip whose declaration or presentation timing is missing or
          contradictory makes the day's source time unverified, which D7 reports
          without promoting or recycling the build.

        An Empty Clip is skipped whole: it holds nothing that was ever recorded,
        so it is in no unit, it is no Missing Time, and it is no place the
        recorder stopped. Its own header's claim is never read, because a Clip
        that recorded nothing cannot owe anything.

        A genuinely LOST Clip or a Clip with no unit contributes no known span,
        so the partial accounting of the known contributors is still returned
        and D7 checks their disagreement instead of skipping D7 for everyone. A
        cut, rebuilt or rescued Clip whose own declared span is missing leaves
        the aggregate unavailable (``None``) as before; a healthy contributor's
        missing timing proof always produces the source-time problem.
        """
        from . import cleanup_checks

        recorded = Fraction(0)
        dead_tail = Fraction(0)
        missing = Fraction(0)
        sound_only = Fraction(0)
        kept_override: Optional[Fraction] = None
        rounding_slack = Fraction(0)
        source_problems: List[str] = []
        unknown_declaration = False

        for clip in healed.clips:
            if clip.empty:
                continue
            if clip.lost or not clip.units:
                continue
            origin = clip.units[0].original
            if self._is_healthy_contributor(clip):
                timing = self._source_timing(origin)
                if not timing.usable:
                    source_problems.append(f"'{clip.relative}': {timing.problem}")
                    continue
                recorded += timing.declared
                if copied_single:
                    sound_only += timing.sound_only
                    dead_tail += timing.dead_tail
                    kept_override = timing.picture_span
                else:
                    converted_span = Fraction(
                        sum(
                            unit.facts.picture_count
                            for unit in clip.units
                        ),
                        int(cleanup_checks.FRAME_RATE),
                    )
                    # Re-timing rounds the last picture onto the 30 fps grid,
                    # which can extend the kept picture past its native end.
                    # Sound-only time starts after the kept picture, not after
                    # the native one, or that overlap is counted twice.
                    overlap = max(Fraction(0), converted_span - timing.picture_span)
                    sound_only += max(Fraction(0), timing.sound_only - overlap)
                    dead_tail += timing.dead_tail
                    delta = abs(timing.picture_span - converted_span)
                    cap = (
                        Fraction(
                            cleanup_checks.RETIMED_PICTURE_TOLERANCE,
                            int(cleanup_checks.FRAME_RATE),
                        )
                        * len(clip.units)
                    )
                    rounding_slack += min(delta, cap)
                continue
            declared = self._attempt(
                f"asking '{clip.relative}' how long it recorded",
                lambda origin=origin: self._declared_span(origin),
                None,
            )
            if declared is None or declared <= 0.0:
                unknown_declaration = True
                continue
            recorded += Fraction(str(declared))
            if clip.cut or clip.rebuilt:
                missing += Fraction(str(max(0.0, clip.missing_seconds)))
                continue
            # A direct health-read Picture Rescue is picture_built without a cut
            # or rebuild. Keep its recorded declaration and the original intact
            # tail treatment against the built picture's own measured timeline,
            # rather than making the whole day's accounting unavailable.
            timeline = max(
                (unit.facts.seconds for unit in clip.units), default=0.0
            )
            if declared > timeline:
                dead_tail += Fraction(str(declared - timeline))

        if source_problems:
            return cleanup_checks.DayAccounting(
                recorded_seconds=0.0,
                kept_seconds=float(kept_seconds or 0.0),
                missing_seconds=float(missing),
                dead_tail_seconds=float(dead_tail),
                sound_only_seconds=float(sound_only),
                source_time_problem="; ".join(source_problems),
                rounding_slack_seconds=rounding_slack,
            )
        if unknown_declaration:
            return None
        if recorded <= 0:
            return None
        if kept_override is not None:
            kept_value = kept_override
        elif kept_seconds is None:
            kept_value = Fraction(
                sum(unit.facts.picture_count for unit in healed.units),
                int(cleanup_checks.FRAME_RATE),
            )
        elif isinstance(kept_seconds, Fraction):
            kept_value = kept_seconds
        else:
            kept_value = Fraction(kept_seconds)
        return cleanup_checks.DayAccounting(
            recorded_seconds=recorded,
            kept_seconds=kept_value,
            missing_seconds=missing,
            dead_tail_seconds=dead_tail,
            sound_only_seconds=sound_only,
            rounding_slack_seconds=rounding_slack,
        )


    def _decoded_facts(self, path: str) -> Optional[DecodedFacts]:
        """Decode *path*'s picture to the null sink and return what it proved.

        This answers the picture question only: how many pictures the file holds
        itself, and where its picture timeline ends. A day file is judged as it
        is, so this raw count is exactly the number its check wants.
        """
        outcome = self._run(build_decoded_facts_command(self._tool_path, path))
        facts = decoded_facts_from_outcome(outcome)
        if outcome_return_code(outcome) != 0:
            return None
        return facts

    def _converted_frame_count(self, path: str) -> Optional[int]:
        """Count *path*'s pictures through the day's own conversion.

        This is a separate decode from :meth:`_decoded_facts` on purpose: the
        two answers are different numbers for any Clip that is not already at 30
        a second, and only this one may enter a day's claim. A cleanly ended
        conversion that answers with a nonzero status is logged and treated as
        unanswered (``None``), so the Clip's own count stands in; an incomplete
        or unsafe bounded feed is not a clean unanswered conversion and raises
        :class:`EvidenceUnavailable` instead.
        """
        outcome = self._run(
            build_converted_count_command(
                self._tool_path,
                path,
                continuous_picture_clock=self._continuous_picture_clock(),
            )
        )
        converted = decoded_facts_from_outcome(outcome)
        return_code = outcome_return_code(outcome)
        if return_code != 0:
            logger.debug(
                f"Could not count '{os.path.basename(path)}' through the day's "
                f"conversion (status {return_code}); its own count stands in."
            )
            return None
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
        if self._sound_reader is not None:
            reading = self._sound_reading(path)
            if reading is None:
                raise ClipUnreadable(
                    f"'{self._relative(path)}' could not be decoded for its sound"
                )
        else:
            outcome = self._run(build_sound_facts_command(self._tool_path, path))
            reading = sound_reading_from_outcome(outcome)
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
    # The several-unit day: normalize, group, join
    # ------------------------------------------------------------------

    def _finish_several_units(
        self,
        person_name: str,
        healed: HealedPerson,
        *,
        final_path_override: Optional[str] = None,
        folder_override: Optional[str] = None,
        merge_roles: Optional[Mapping[str, object]] = None,
    ) -> Union[PromotedDay, PersonResult]:
        """Turn two or more units into exactly one Merged Clip for the day.

        The units are what the ladder admitted, in recording order: whole Clips
        when the day was healthy, and the clean pieces of a cut Clip beside them
        when it was not. One damaged Original that had to be cut therefore
        becomes a several-piece day by itself, and the day's path never depends on
        how many Original Clips there were.

        The assembly is the shape measured to finish (the effort's fix2 log):

        1. **One tool run per unit** writes that unit's own copy — the day's box,
           the day's format, 30 pictures a second, its sound cut where its
           pictures end. One input per run is the whole point: the same graph fed
           two or more of the real Clips was measured to stall on every pair.
        2. **Each copy is checked** as a Fixed Copy against its Clip: its picture
           count through the same 30-a-second conversion with the re-timed band,
           its picture time within the accepted band, its sound ending with its
           pictures, and readable under its own name. A proved early sound on a
           re-timed copy is corrected once to the verified picture end; any copy
           that still fails gives the day up: no day file is
           written, no Clip is marked done, and every Original stays exactly where
           it lies, so the next run heals that Clip the ordinary way. Dropping it
           from a finished day would leave it unreachable forever, because that
           day file never contains it and the leftover proof can never add up.
        3. **The copies are joined by copying** — streams copied, no second
           encode, no multi-input filter graph — in one step, or in groups for a
           very long day, each group itself a copying join.
        4. **The day file is checked** as before, but its accounting is built from
           the copies' own measured counts, so the sums are exact (measured on the
           example day: 4,185 pictures = the exact sum, 139.50 s = the exact sum).

        A failed join or day check is rebuilt once from exactly the same copies.
        A give-up removes only the half-written output, the groups and the copies
        this step wrote, and leaves every Original exactly where it lies.
        """
        from . import cleanup_checks
        from . import promotion_record

        units = list(healed.units)
        originals = list(healed.originals)
        if len(units) < 2:
            # The caller decides the path by the number of units, so this guard
            # only exists to keep a one-unit day off the assembly path. It reports
            # rather than claiming a day was handled, because no day was built.
            return PersonResult.failed(
                person_name,
                "the day was left unfinished because it holds too few units to "
                "be built together",
            )

        first = units[0]
        folder = (
            os.path.abspath(folder_override)
            if folder_override
            else os.path.dirname(first.path)
        )
        final_path = final_path_override or os.path.join(
            self._day_folder, day_file_name(person_name, first.name)
        )
        temporary_path = self._day_temporary_path(folder, final_path)
        creation_moment = clip_moment(first.name)
        # One box for the whole day, taken from the survey and never from the
        # first unit: every copy is written into the same box, so the copies are
        # joinable by construction and the day wears exactly one frame.
        day_box = healed.box or clip_normalizer.pick_day_box(
            [first.facts.shape]
        )
        expected_pictures = sum(clip.facts.picture_count for clip in units)

        batch = CopyBatch()
        scratch: List[str] = []
        join_proof_state = {"exact_required": False}

        try:
            build_error: Optional[Failure] = None
            try:
                encoder = self._choose_encoder()
                self._write_copies(
                    person_name,
                    units,
                    folder,
                    temporary_path,
                    creation_moment,
                    encoder,
                    day_box,
                    batch,
                    final_path=final_path,
                )
            except clip_normalizer.NoEncoderAvailable as error:
                build_error = Failure(
                    plain="no video encoder on this machine could do the job",
                    detail=_one_line(str(error)),
                )
            except OSError as error:
                build_error = Failure(
                    plain="the recording tool could not be started",
                    detail=_one_line(str(error)),
                )

            if build_error is not None:
                return self._fail_merge(
                    person_name,
                    len(originals),
                    final_path,
                    build_error,
                    expected_pictures,
                )

            if batch.failure is not None:
                # A copy still failed its own check after its one permitted
                # correction or retry. Nothing is dropped and nothing is marked:
                # the day is given up with every Original exactly where it
                # lies, which is the one state a later run's ordinary path can
                # pick the Clip up from.
                return self._fail_merge(
                    person_name,
                    len(originals),
                    final_path,
                    batch.failure,
                    verified_pictures=sum(
                        measure.pictures for measure in batch.measurements
                    ),
                    failed_picture_count=batch.failed_picture_count,
                    failed_picture_basis=batch.failed_picture_basis,
                    failed_picture_native=batch.failed_picture_native,
                )

            if not batch.copies:
                return self._fail_merge(
                    person_name,
                    len(originals),
                    final_path,
                    Failure(plain="not one of the day's copies could be written"),
                    expected_pictures,
                )

            groups = self._clip_groups(batch.copies)

            def build() -> Optional[Failure]:
                """Join the copies once, and check the day file that came out."""
                before = len(scratch)
                capture: dict = {}
                try:
                    problem = self._build_copy_join(
                        batch.copies, groups, temporary_path, creation_moment, scratch
                    )
                    if problem is None:
                        problem = self._verify_copy_join(
                            temporary_path,
                            healed,
                            batch.measurements,
                            len(groups),
                            require_exact=batch.exact_required,
                            capture=capture,
                        )
                    if problem is None:
                        if capture.get("exact_required"):
                            join_proof_state["exact_required"] = True
                        if capture.get("accounting") is not None:
                            join_proof_state["accounting"] = capture.get(
                                "accounting"
                            )
                except BaseException:
                    self._remove_quietly(temporary_path)
                    self._drop_scratch(scratch, before)
                    raise
                if problem is not None:
                    self._remove_quietly(temporary_path)
                    self._drop_scratch(scratch, before)
                return problem

            problem = self._build_day(person_name, build)
            if problem is not None:
                return self._fail_merge(
                    person_name,
                    len(originals),
                    final_path,
                    problem,
                    sum(measure.pictures for measure in batch.measurements),
                )
        finally:
            # Whatever the ending, the groups, the lists and the copies are this
            # step's own scratch: a successful day deletes them, and so does a
            # give-up. No Original was ever one of them.
            self._remove_scratch(scratch)
            self._remove_scratch(batch.copies)

        # P1 is done: the joined file passed every check under its temporary name
        # inside the Person Folder. P2 to P5 take it from there — moved to the top
        # of the Day Folder under its real name, proved again where it now sits,
        # recorded, and only then are the Originals recycled one by one.
        #
        # The length the note reports is the exact sum of the copies' measured
        # picture lengths, never the file's own: a day file 12 ms shorter than its
        # pictures is still a day of those pictures.
        day_seconds = sum(
            measure.picture_seconds for measure in batch.measurements
        )
        unit_word = self._units_word(batch.survivors)
        record_detail = (
            f"from {len(batch.survivors)} {unit_word}, {day_seconds:.1f} seconds"
        )
        if batch.repaired or batch.corrected:
            record_detail += ", sound rewritten once to the proved picture end"
            boundaries = [
                str(record.sample_boundary)
                for record in batch.corrections
                if getattr(record, "sample_boundary", None) is not None
            ]
            if boundaries:
                record_detail += (
                    f" at sample boundary {', '.join(boundaries)} "
                    "at the Fixed Copy check"
                )
        if batch.proof_only:
            record_detail += (
                ", sound end proved on the exact presentation timeline without "
                f"a rewrite for {batch.proof_only} Fixed Copy(s)"
            )

        def prove_final(path: str) -> Optional[str]:
            failure = self._verify_copy_join(
                path,
                healed,
                batch.measurements,
                len(groups),
                require_exact=join_proof_state["exact_required"],
                final=True,
            )
            if failure is None:
                return None
            return say_plainly(failure.plain, failure.detail)

        silenced_originals = [
            clip.original
            for clip in batch.survivors
            if clip.facts.sound_needs_fill and not clip.piece
        ]
        merge_accounting = join_proof_state.get("accounting")
        if merge_accounting is None:
            merge_accounting = self._day_accounting(
                healed,
                kept_seconds=sum(
                    (Fraction(measure.pictures, int(cleanup_checks.FRAME_RATE))
                     for measure in batch.measurements),
                    Fraction(0),
                ),
            )
        try:
            proof_facts = self._merge_proof_facts(
                healed,
                batch,
                groups,
                day_box,
                merge_accounting,
                exact_required=bool(join_proof_state.get("exact_required")),
                exact_route=(
                    "joined" if join_proof_state.get("exact_required") else ""
                ),
                silenced=silenced_originals,
            )
        except promotion_record.PromotionRecordError as error:
            self._remove_quietly(temporary_path)
            return self._fail_merge(
                person_name,
                len(originals),
                final_path,
                Failure(
                    plain=(
                        "the recorded join partition could not be bound to "
                        "the sealed copies"
                    ),
                    detail=_one_line(str(error)),
                ),
                expected_pictures,
            )
        if merge_roles is not None:
            outcome = self._publish_merged_day(
                person_name,
                healed,
                temporary_path,
                final_path,
                folder,
                record_detail,
                prove_final,
                silenced_originals,
                proof_facts,
                merge_roles,
            )
        else:
            outcome = self._promote_day_file(
                person_name,
                healed,
                temporary_path,
                final_path,
                NOTE_MERGED,
                record_detail,
                prove_final,
                # A whole Clip with no usable sound is declared by the promotion, as
                # the one-Clip path declares it. A piece's rescue was declared by the
                # ladder against the Clip it came from, so a scratch path never
                # reaches the note.
                silenced=silenced_originals,
                proof=proof_facts,
            )
        if isinstance(outcome, (PromotedDay, StagedDay)):
            self._remember_day_look(
                person_name,
                day_box,
                healed.stretched,
                copied=False,
            )
            logger.info(
                f"{person_name}: {len(batch.survivors)} {unit_word} became one "
                f"Merged Clip '{os.path.basename(final_path)}' of "
                f"{day_seconds:.1f} seconds."
            )
        return outcome

    def _write_copies(
        self,
        person_name: str,
        units: Sequence["PreparedClip"],
        folder: str,
        temporary_path: str,
        creation_moment: datetime.datetime,
        encoder,
        day_box,
        batch: "CopyBatch",
        *,
        final_path: str = "",
    ) -> None:
        """Write and check one copy per unit, with at most one sound correction.

        Every successful copy is appended to :attr:`CopyBatch.copies` (which the
        caller deletes as scratch), its measured numbers to
        :attr:`CopyBatch.measurements` (which the day's check and accounting are
        built from), and its unit to :attr:`CopyBatch.survivors`.

        A sound-end refusal that carries exact proof of a materially different
        safe sample plan spends the shared one-write correction on that scratch
        copy: its picture is kept, the admitted sound is normalized once into a
        distinct owned scratch artifact, and the replacement is rechecked with
        exact F4, the same ordered picture payloads and timing, clean sound
        coverage and every other Fixed Copy row before it may join. A proof-only
        exact pass keeps the same bytes; an unchanged/equivalent plan or a
        missing prerequisite holds without writing. Every other refusal or write
        failure keeps the older unchanged retry from the same Clip. A copy that
        still fails stops the writing and
        its cause is left in :attr:`CopyBatch.failure`: the unit's Clip is never
        touched, and the caller gives the day up, so the next run's ordinary path
        heals that Clip rather than leaving it behind a finished day file that
        can never contain it.

        One tool run per unit is deliberate, and it is the whole measured fix: the
        same graph with two or more inputs stalled on every pair of the example
        day's real Clips, while every one-Clip run finished in seconds. It also
        gives the copy check something to judge that is exactly one Clip's.

        The runner call is one ``self._watch(command)`` per unit, so the watchdog
        owns the only long job in the step and a run that falls silent is stopped
        with its half-written copy discarded before anything else happens.
        """
        from . import cleanup_checks

        base = os.path.basename(temporary_path)
        for index, unit in enumerate(units, start=1):
            relative = self._relative(unit.path)
            name = relative
            copy_path = os.path.join(
                folder, f"{self._scratch_prefix()}copy-{index:02d}-{base}"
            )

            baseline_target_holder: dict = {}

            def build_command(target_seconds: Optional[float] = None):
                """Return this copy's command, retargeting only its sound."""
                chosen = unit.facts.sound_facts()
                if target_seconds is not None:
                    chosen = clip_normalizer.SoundFacts(
                        picture_seconds=target_seconds,
                        has_usable_sound=unit.facts.has_usable_sound,
                    )
                command = self._build_copy_command(
                    unit.path,
                    copy_path,
                    creation_moment,
                    day_box,
                    encoder=encoder,
                    sound=chosen,
                )
                if target_seconds is None:
                    matched = re.search(
                        r"(?:apad=whole_dur=|atrim=end=)([0-9]+(?:\.[0-9]+)?)",
                        " ".join(str(part) for part in command),
                    )
                    if matched is not None:
                        try:
                            baseline_target_holder["value"] = float(
                                matched.group(1)
                            )
                        except ValueError:
                            pass
                return command

            def write(command_to_run) -> Optional[Failure]:
                """Write one scratch copy and say why it could not be written."""
                self._register_owned_scratch(copy_path)
                outcome = self._watch(
                    command_to_run,
                    discard=(copy_path,),
                    expect_progress=True,
                )
                if not outcome_succeeded(outcome) or not self._has_content(
                    copy_path
                ):
                    self._remove_quietly(copy_path)
                    failure = describe_tool_failure_outcome(outcome)
                    return Failure(
                        plain=f"the copy of '{name}' could not be written: "
                        f"{failure.plain}",
                        detail=failure.detail,
                    )
                return None

            last_refusal: List[ProofProblem] = []

            def inspect():
                """Read the scratch copy from scratch and judge it."""
                try:
                    refusal, payload = self._copy_proof(
                        cleanup_checks, copy_path, unit, name, day_box
                    )
                    if refusal is not None:
                        last_refusal.append(refusal)
                    return refusal, payload
                except BaseException:
                    self._remove_quietly(copy_path)
                    raise

            def inspect_exact() -> ExactReview:
                """Read this refused copy once with exact presented endpoints."""
                original = last_refusal[-1] if last_refusal else None
                try:
                    return self._copy_exact_review(
                        cleanup_checks,
                        copy_path,
                        unit,
                        name,
                        day_box,
                        original,
                    )
                except BaseException:
                    self._remove_quietly(copy_path)
                    raise

            inner_base = base
            temporary_prefix = f"{TEMP_PREFIX}{self._run_token}-"
            if inner_base.startswith(temporary_prefix):
                inner_base = inner_base[len(temporary_prefix):]
            candidate_path = os.path.join(
                folder,
                f"{TEMP_PREFIX}{self._run_token}-sound-copy-{index:02d}-"
                f"{inner_base}",
            )

            review_exact_holder: dict = {}

            def verify_candidate(path: str, baseline_packets, plan):
                """Independently prove a written correction before it may join."""
                capture: dict = {}
                problem_candidate, payload = self._copy_proof(
                    cleanup_checks,
                    path,
                    unit,
                    name,
                    day_box,
                    require_exact=True,
                    capture=capture,
                )
                exact = capture.get("exact")
                failed_copy = getattr(capture.get("measurement"), "copy", None)
                return self._judge_replacement_candidate(
                    path,
                    baseline_packets,
                    plan,
                    review_exact_holder.get("exact"),
                    cleanup_checks,
                    problem=problem_candidate,
                    exact=exact,
                    failed_copy=failed_copy,
                    measured_value=payload,
                )

            def correct_copy(review, checked):
                """Plan, write once and verify one constituent sound correction."""
                (
                    fixed_verdict,
                    _day_verdict,
                    sound_shape,
                    sound_usable,
                    silence_declared,
                ) = self._sound_correction_inputs(
                    review, cleanup_checks, facts=unit.facts, include_day=False
                )
                review_exact_holder["exact"] = review.exact
                try:
                    return self._attempt_sound_correction(
                        person_name,
                        stage=review.stage,
                        route=review.route,
                        original_refusal=review.original_refusal,
                        baseline_path=copy_path,
                        baseline_exact=review.exact
                        or cleanup_checks.ExactEndpoints(available=False),
                        source_path=unit.path,
                        baseline_target_seconds=float(
                            baseline_target_holder.get(
                                "value",
                                unit.facts.sound_facts().picture_seconds,
                            )
                        ),
                        fixed_verdict=fixed_verdict,
                        day_verdict=None,
                        sound_shape=sound_shape,
                        sound_usable=sound_usable,
                        silence_declared=silence_declared,
                        candidate_path=candidate_path,
                        creation_time=creation_moment,
                        verify_candidate=verify_candidate,
                        checked_problem=review.problem,
                        final_path=final_path,
                    )
                except BaseException:
                    self._remove_quietly(candidate_path)
                    self._remove_quietly(copy_path)
                    raise

            problem: Optional[Failure] = None
            measured = None

            def warn_retry(plain_so_far: str) -> None:
                logger.warning(
                    f"{person_name}: the copy of '{relative}' did not pass "
                    f"({plain_so_far}); it is written once more."
                )

            constituent_route = (
                _SCRATCH_ROUTE_CONSTITUENT_ANDROID
                if self._android_policy()
                else _SCRATCH_ROUTE_CONSTITUENT_WINDOWS
            )
            exact_operations = (
                {"exact_inspect": inspect_exact, "correct": correct_copy}
                if not self._android_policy()
                else {}
            )
            attempt = _ScratchRepairAttempt(
                person_name=person_name,
                route=constituent_route,
                artifact=copy_path,
                build_command=build_command,
                write=write,
                inspect=inspect,
                discard_failed=lambda: self._remove_quietly(copy_path),
                on_retry=warn_retry,
                **exact_operations,
            ).run()
            if attempt.stop == "corrected":
                measured = attempt.measured
                copy_path = attempt.artifact_path
                batch.repaired += 1
                batch.corrected += 1
                batch.escalated += 1
                if attempt.correction_record is not None:
                    batch.corrections.append(attempt.correction_record)
                record_words = (
                    attempt.correction_record.sentence()
                    if attempt.correction_record is not None
                    else "correction written and proved"
                )
                message = (
                    f"{person_name}: the copy of '{relative}' had its sound "
                    f"rewritten once at the Fixed Copy check to the proved "
                    f"sample boundary and the replacement passed every check "
                    f"including exact F4 ({record_words}); the copy enters the "
                    f"join and the joined file will be proved with exact joined "
                    f"D4 and again at its final name."
                )
                logger.info(message)
                self._run_messages.append(message)
            elif attempt.stop in ("passed", "rewritten"):
                measured = attempt.measured
                if attempt.stop == "rewritten":
                    batch.repaired += 1
                    message = (
                        f"{person_name}: the copy of '{relative}' had its sound "
                        f"rewritten once to the proved picture end after the "
                        f"Fixed Copy check refused it, and the replacement "
                        f"passed every check."
                    )
                    logger.info(message)
                    self._run_messages.append(message)
            elif attempt.stop in (
                "correction_held",
                "correction_write_failed",
                "correction_proof_unavailable",
                "correction_refused",
            ):
                correction_record = attempt.correction_record
                record_words = (
                    correction_record.sentence()
                    if correction_record is not None
                    else "no correction record was available"
                )
                stage_word = (
                    correction_record.stage
                    if correction_record is not None and correction_record.stage
                    else STAGE_FIXED_COPY
                )
                refusal_word = (
                    correction_record.original_refusal
                    if correction_record is not None
                    and correction_record.original_refusal
                    else "the sound end was refused"
                )
                if attempt.stop == "correction_held":
                    held_reason = (
                        correction_record.reason
                        if correction_record is not None
                        and correction_record.reason
                        else record_words
                    )
                    plain = (
                        f"the copy of '{name}' was refused at the {stage_word}: "
                        f"{refusal_word}; the proved sound-end mismatch was held "
                        f"without writing a replacement, so no sound rewrite was "
                        f"attempted and the join was not built ({held_reason})"
                    )
                    detail = record_words
                elif attempt.stop == "correction_write_failed":
                    rewrite_problem = attempt.rewrite_problem
                    plain = (
                        f"the copy of '{name}' sample-addressed sound correction "
                        f"could not be written at the {stage_word}"
                        + (
                            f": {rewrite_problem.plain}"
                            if rewrite_problem is not None
                            else ""
                        )
                        + f" ({record_words}); the join was not built"
                    )
                    detail = (
                        rewrite_problem.detail
                        if rewrite_problem is not None and rewrite_problem.detail
                        else record_words
                    )
                elif attempt.stop == "correction_proof_unavailable":
                    plain = (
                        f"the sound correction for the copy of '{name}' was "
                        f"written, but its independent replacement proof was "
                        f"unavailable; the replacement was not joined ({record_words})"
                    )
                    detail = (
                        correction_record.reason
                        if correction_record is not None
                        and correction_record.reason
                        else record_words
                    )
                else:
                    plain = (
                        f"the written sound correction for the copy of '{name}' "
                        f"still failed its replacement proof; the replacement "
                        f"was not joined ({record_words})"
                    )
                    detail = (
                        correction_record.reason
                        if correction_record is not None
                        and correction_record.reason
                        else record_words
                    )
                problem = Failure(
                    plain=plain,
                    detail=detail,
                    names_expected=True,
                    no_retry=True,
                )
            elif attempt.stop == "exact_passed":
                measured = attempt.measured
                review = attempt.exact_review
                batch.escalated += 1
                batch.proof_only += 1
                message = (
                    f"{person_name}: the copy of '{relative}' was refused at the "
                    f"{review.stage} ({review.original_refusal}); its exact "
                    f"{review.route} sound-end proof passed in band on the same "
                    f"bytes without a rewrite (deciding check: exact F4 passed; "
                    f"no-write pass, source={unit.path}, final={final_path}), "
                    f"so the verified copy enters the join and the joined file "
                    f"will be proved again with exact joined D4."
                )
                logger.info(message)
                self._run_messages.append(message)
            elif attempt.stop == "exact_failed":
                review = attempt.exact_review
                checked = attempt.checked
                if review.unavailable:
                    exact_words = (
                        f"the exact {review.route} sound-end proof was "
                        f"unavailable at the {STAGE_FIXED_COPY}"
                    )
                elif review.exact is None:
                    exact_words = review.deciding
                elif review.exact_sound_passed:
                    deciding = review.deciding_row or "another required row"
                    exact_words = (
                        f"its exact {review.route} sound-end proof passed in "
                        f"band, but the {STAGE_FIXED_COPY} still refused "
                        f"{deciding}"
                    )
                else:
                    deciding = review.deciding_row or cleanup_checks.ROW_F4
                    exact_words = (
                        f"the exact {review.route} proof refused it at the "
                        f"{STAGE_FIXED_COPY} ({deciding})"
                    )
                problem = Failure(
                    plain=(
                        f"the copy of '{name}' was refused at the {review.stage} "
                        f"({review.original_refusal}); {exact_words}, so no sound "
                        f"rewrite was attempted and the join was not built"
                    ),
                    detail=(
                        (
                            review.problem.detail
                            if review.problem is not None
                            and review.problem.detail
                            else (
                                review.exact.problem
                                if review.exact is not None
                                and not getattr(review.exact, "available", False)
                                else review.deciding
                            )
                        )
                        + f"; source={unit.path}; final={final_path}"
                    ),
                    names_expected=True,
                    no_retry=True,
                )
            elif attempt.stop == "unavailable":
                checked = attempt.checked
                decision = attempt.decision
                if decision is not None:
                    plain = (
                        f"{checked.sentence}; the proof was unavailable at the "
                        f"Fixed Copy check, so no sound rewrite was attempted"
                    )
                    detail = checked.detail or decision.reason
                else:
                    plain = (
                        f"{checked.sentence}; the proof was unavailable at the "
                        f"Fixed Copy check, so no sound rewrite or unchanged "
                        f"retry was attempted"
                    )
                    detail = checked.detail
                problem = Failure(
                    plain=plain, detail=detail, names_expected=True
                )
            elif attempt.stop == "no_target":
                checked = attempt.checked
                decision = attempt.decision
                problem = Failure(
                    plain=(
                        f"{checked.sentence}; no targeted rewrite was possible "
                        f"at the Fixed Copy check ({decision.reason})"
                    ),
                    detail=checked.detail or decision.reason,
                    names_expected=True,
                )
            elif attempt.stop == "rewrite_failed":
                rewrite_problem = attempt.rewrite_problem
                problem = Failure(
                    plain=(
                        f"the copy of '{name}' failed its check at the Fixed "
                        f"Copy check: {rewrite_problem.plain}"
                    ),
                    detail=rewrite_problem.detail,
                    names_expected=True,
                )
            elif attempt.stop == "second_failure":
                checked = attempt.checked
                write_problem = attempt.write_problem
                if write_problem is not None:
                    problem = write_problem
                else:
                    problem = Failure(
                        plain=checked.sentence,
                        detail=checked.detail,
                        names_expected=bool(
                            getattr(checked.verdict, "measurement", None)
                        ),
                    )
            else:
                problem = attempt.write_problem

            if problem is not None:
                self._remove_quietly(copy_path)
                # The Clip is never touched and no day file is written, so the
                # next run's ordinary path can heal it. Dropping it from a
                # finished day would hide it behind a day file that can never
                # contain it.
                attempts_word = (
                    "failed twice"
                    if attempt.used_unchanged_retry
                    else "failed its check"
                )
                logger.warning(
                    f"{person_name}: the copy of '{relative}' {attempts_word} "
                    f"({problem.plain}); the day is left unfinished and the Clip "
                    f"stays exactly where it lies."
                )
                batch.failure = problem
                batch.failed_picture_count = unit.facts.picture_count
                batch.failed_picture_basis = unit.facts.count_basis
                batch.failed_picture_native = unit.facts.native_pictures
                return
            batch.copies.append(copy_path)
            batch.measurements.append(measured)
            batch.survivors.append(unit)

    def _copy_proof(
        self,
        cleanup_checks,
        copy_path: str,
        unit: "PreparedClip",
        name: str,
        day_box=None,
        *,
        require_exact: bool = False,
        capture: Optional[dict] = None,
    ) -> Tuple[Optional["ProofProblem"], Optional[object]]:
        """Judge one written copy as a Fixed Copy and say what stopped it.

        The measured copy numbers are handed back beside a passing ``None``.
        A refusal carries the check's own verdict and measurement so the shared
        one-rewrite contract can ask whether the measure gives a trustworthy
        sound target; an unavailable proof is marked rather than treated as a
        refusal with a guessable correction. With *require_exact* the same bytes
        are also read with exact presented endpoints and those endpoints feed
        F4 only; the other Fixed Copy rows keep their own facts.
        """
        measured = cleanup_checks.measure_fixed_copy(
            self._tool_path,
            copy_path,
            unit.path,
            self._watch,
            day_name=copy_path,
            picture_copied=False,
            retimed=True,
            # The ladder already measured this file, so it is never decoded
            # twice for the same question.
            original=self._measured_unit(unit.path),
            day_box=day_box,
            shape_reader=self._read_shape,
            sound_reader=self._sound_reader,
            continuous_picture_clock=self._continuous_picture_clock(),
        )
        if require_exact and measured is not None:
            exact = cleanup_checks.read_exact_for_copy(
                self._tool_path, copy_path, measured, self._watch
            )
            measured = cleanup_checks.attach_exact_copy(measured, exact)
            if capture is not None:
                capture["exact"] = exact
                capture["measurement"] = measured
                capture["route"] = exact.route
        verdict = (
            cleanup_checks.check_fixed_copy(measured)
            if measured is not None
            else None
        )
        if capture is not None:
            capture["verdict"] = verdict
        if measured is not None and verdict.passed:
            return None, measured.copy
        if verdict is not None:
            plain = (
                f"the copy of '{name}' failed its check at the Fixed Copy "
                f"check: {self._copy_problem(verdict)}"
            )
            copy_exact = getattr(measured.copy, "exact", None)
            unavailable = bool(
                (
                    verdict.failed == cleanup_checks.ROW_F4
                    and getattr(measured.copy, "clock_problem", "")
                    and copy_exact is None
                )
                or (copy_exact is not None and not copy_exact.available)
                or (
                    verdict.failed == cleanup_checks.ROW_F2
                    and not (
                        measured.copy.picture_count_proved
                        and measured.original.picture_count_proved
                    )
                )
            )
            detail = self._check_diagnostic(
                verdict, STAGE_FIXED_COPY, measured
            )
        else:
            plain = (
                f"the copy of '{name}' failed its check at the Fixed Copy "
                f"check: the Original could not be decoded before the copy "
                f"could be checked"
            )
            unavailable = True
            detail = "the Original could not be decoded before the copy could be checked"
        return (
            ProofProblem(
                sentence=plain,
                stage=STAGE_FIXED_COPY,
                verdict=verdict,
                measurement=measured,
                unavailable=unavailable,
                detail=detail,
            ),
            None,
        )

    def _copy_exact_review(
        self,
        cleanup_checks,
        copy_path: str,
        unit: "PreparedClip",
        name: str,
        day_box,
        original: Optional["ProofProblem"],
    ) -> "ExactReview":
        """Read one refused constituent copy with exact presented endpoints."""
        original_stage = STAGE_FIXED_COPY
        original_sentence = (
            original.sentence if original is not None else "the first check refused it"
        )
        if original is not None:
            original_measurement = getattr(original, "measurement", None)
            copied = getattr(
                original_measurement, "copy", original_measurement
            )
            sound_shape = getattr(
                copied, "sound", cleanup_checks.SOUND_KEPT
            )
            if sound_shape != cleanup_checks.SOUND_KEPT:
                return ExactReview(
                    stage=original_stage,
                    route=cleanup_checks.EXACT_ROUTE_RETIMED,
                    original_refusal=original_sentence,
                    passed=False,
                    unavailable=False,
                    deciding=(
                        f"the sound was measured as '{sound_shape}', so this "
                        f"kept-sound escalation did not apply"
                    ),
                    exact=None,
                    problem=original,
                    deciding_row=getattr(
                        getattr(original, "verdict", None), "failed", ""
                    ),
                    fixed_verdict=getattr(original, "verdict", None),
                    copy_measurement=original_measurement,
                )
        capture = {}
        exact_problem, payload = self._copy_proof(
            cleanup_checks,
            copy_path,
            unit,
            name,
            day_box,
            require_exact=True,
            capture=capture,
        )
        return self._build_exact_review(
            exact_problem=exact_problem,
            capture=capture,
            route_default=cleanup_checks.EXACT_ROUTE_RETIMED,
            original_stage=original_stage,
            original_sentence=original_sentence,
            cleanup_checks=cleanup_checks,
            artifact_measurement=payload,
        )

    def _build_copy_join(
        self,
        copies: Sequence[str],
        groups: Sequence[Sequence[str]],
        temporary_path: str,
        creation_moment: datetime.datetime,
        scratch: List[str],
    ) -> Optional[Failure]:
        """Join the copies by copying, in one step or through group files.

        A short day is one copying join of all its copies. A very long one is
        joined group by group first — each group is itself a copying join of
        copies — and then those group files are joined into the day's file by the
        same copying join. No filter graph is built here at all, which is what
        removes the shape that stalled.

        Everything written on the way is added to *scratch*, so a successful run
        can hard-delete exactly its own leftovers and a failed attempt can drop
        only what that attempt wrote.
        """
        folder = os.path.dirname(temporary_path)
        base = os.path.basename(temporary_path)

        if len(groups) == 1:
            return self._join_files(
                groups[0], temporary_path, creation_moment, scratch, 1
            )

        group_paths: List[str] = []
        for index, group in enumerate(groups, start=1):
            group_path = os.path.join(
                folder, f"{self._scratch_prefix()}group-{index:02d}-{base}"
            )
            self._register_owned_scratch(group_path)
            problem = self._join_files(
                group, group_path, creation_moment, scratch, index
            )
            if problem is not None:
                return problem
            group_paths.append(group_path)
            scratch.append(group_path)

        return self._join_files(
            group_paths,
            temporary_path,
            creation_moment,
            scratch,
            len(groups) + 1,
        )

    def _join_files(
        self,
        paths: Sequence[str],
        output_path: str,
        creation_moment: datetime.datetime,
        scratch: List[str],
        number: int,
    ) -> Optional[Failure]:
        """Copy *paths* one after another into *output_path*, or say why not.

        This is the copying join: a list file names the files in order, and the
        tool copies their streams without encoding either again. It is safe here
        because every file it sees was written by this step in the day's one
        format, so they share a time base and a picture grid by construction.

        The list is named by its number so a retry's list cannot overwrite the
        first attempt's, and it is added to *scratch* before the tool runs: a
        failure cannot leave it behind.
        """
        folder = os.path.dirname(output_path)
        list_path = os.path.join(
            folder, f"{self._scratch_prefix()}join-{number:02d}.txt"
        )
        self._register_owned_scratch(list_path)
        with open(list_path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("ffconcat version 1.0\n")
            for path in paths:
                # Forward slashes with an absolute drive letter are what the
                # demuxer reads on Windows; a backslash would be taken as an
                # escape.
                handle.write(f"file '{path.replace(os.sep, '/')}'\n")
        scratch.append(list_path)

        command = self._build_group_join_command(
            list_path, output_path, creation_moment, paths
        )
        outcome = self._watch(
            command, discard=(output_path,), expect_progress=True
        )
        if not outcome_succeeded(outcome) or not self._has_content(output_path):
            failure = describe_tool_failure_outcome(outcome)
            return Failure(
                plain=failure.plain,
                detail=failure.detail,
                names_expected=failure.names_expected,
                no_retry=True,
            )
        return None

    @staticmethod
    def _groups_joined(pieces: int) -> int:
        """Return how many joins a day of *pieces* copies needs.

        A day fits one join while its copies fit one group; every group beyond
        the first adds one more join, which is what the sound band allows for.
        One place owns this arithmetic, because the build and both proofs of a
        day file at the top all have to allow the same number of sound frames.
        """
        return max(1, -(-pieces // MERGE_GROUP_MAX_CLIPS))

    def _clip_groups(self, paths: Sequence[str]) -> List[List[str]]:
        """Split the day's copies into groups bounded by the room the disk has.

        A group never holds more than :data:`MERGE_GROUP_MAX_CLIPS` copies, and
        never more than :data:`MERGE_GROUP_MAX_BYTES` of input — whichever limit
        comes first. The byte limit is additionally narrowed to what the drive
        can hold while the work happens: a long day on a nearly full disk is cut
        into more, smaller groups instead of failing halfway. A single copy
        larger than the cap is its own group, because one copy cannot be split,
        and a day that fits one group needs no second join at all.

        The copies are the group's inputs because they are already uniform: each
        is in the day's box and format, so joining them is a copying join and
        nothing has to be encoded again.
        """
        cap = self._group_byte_cap()
        groups: List[List[str]] = []
        current: List[str] = []
        current_bytes = 0
        for path in paths:
            size = self._size_of(path) or 0
            too_many = len(current) >= MERGE_GROUP_MAX_CLIPS
            too_big = current_bytes + size > cap
            if current and (too_many or too_big):
                groups.append(current)
                current = []
                current_bytes = 0
            current.append(path)
            current_bytes += size

        if current:
            groups.append(current)
        return groups

    def _group_byte_cap(self) -> int:
        """Return how many bytes of input one group may hold on this drive.

        The fixed cap is the ceiling. The drive's free space, less the floor the
        cleanup always keeps clear for recording, is the real limit: a group
        needs room for its own joined output beside the input it reads. Keeping
        each group inside that room is what lets a long day finish on a drive
        that could not hold the whole day's scratch at once. A drive that cannot
        be read, or has less room than one Clip, falls back to the fixed cap, so
        the merge is never refused here — the disk gate has already decided
        whether the run may start.
        """
        if self._disk_rule.ignore:
            return MERGE_GROUP_MAX_BYTES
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

    def _verify_copy_join(
        self,
        output_path: str,
        healed: HealedPerson,
        copies: Sequence[object],
        groups: int,
        *,
        require_exact: bool = False,
        capture: Optional[dict] = None,
        final: bool = False,
    ) -> Optional[Failure]:
        """Return why the joined day file is not good, or ``None``.

        The ordinary day-file check is the fast path. When its D4 refuses, or a
        contributing Fixed Copy used exact escalation, the joined file's own
        selected streams are read once with exact endpoints on the joined
        timeline and D4 is judged from those endpoints. Every other D row keeps
        its own facts: clearing D4 never clears D3, D2, coverage or any other
        guard, and an endpoint refusal or unavailable proof never authorizes a
        second identical join, a trim, a pad or a seam repair.
        """
        from . import cleanup_checks

        kept_seconds = sum(
            (Fraction(measure.pictures, int(cleanup_checks.FRAME_RATE)) for measure in copies),
            Fraction(0),
        )
        accounting = self._day_accounting(healed, kept_seconds=kept_seconds)
        try:
            measured = cleanup_checks.measure_day_file(
                self._tool_path,
                output_path,
                self._watch,
                pieces=[
                    cleanup_checks.PieceVerdict(pictures=measure.pictures)
                    for measure in copies
                ],
                groups_joined=groups,
                recorded_seconds=accounting.recorded_seconds if accounting else 0.0,
                kept_seconds=accounting.kept_seconds if accounting else 0.0,
                missing_seconds=accounting.missing_seconds if accounting else 0.0,
                dead_tail_seconds=(
                    accounting.dead_tail_seconds if accounting else 0.0
                ),
                sound_only_seconds=(
                    accounting.sound_only_seconds if accounting else 0.0
                ),
                source_time_problem=(
                    accounting.source_time_problem if accounting else ""
                ),
                rounding_slack_seconds=(
                    accounting.rounding_slack_seconds
                    if accounting
                    else Fraction(0)
                ),
                final_name=output_path,
                shape_reader=self._read_shape,
                sound_reader=self._sound_reader,
                merged=True,
                day_box=healed.box,
            )
        except MachineToolFault:
            raise
        except ClipUnreadable as error:
            return Failure(
                plain="the day file's own proof was unavailable",
                detail=_one_line(str(error)),
            )
        ordinary_verdict = cleanup_checks.check_day_file(
            measured, coverage_floor=self._coverage_floor()
        )
        verdict = ordinary_verdict
        ordinary_failure = ""
        if not ordinary_verdict.passed:
            ordinary_problem = self._day_problem(ordinary_verdict)
            ordinary_detail = ordinary_problem.detail
            ordinary_rows = tuple(ordinary_verdict.failures or ())
            ordinary_reasons = tuple(ordinary_verdict.reasons or ())
            if len(ordinary_reasons) == len(ordinary_rows):
                extra_rows = [
                    f"{row}: {reason}"
                    for row, reason in zip(ordinary_rows, ordinary_reasons)
                    if row != ordinary_verdict.failed and reason
                ]
                if extra_rows:
                    ordinary_detail = "; ".join(
                        part
                        for part in (ordinary_detail, *extra_rows)
                        if part
                    )
            ordinary_failure = say_plainly(
                ordinary_problem.plain, ordinary_detail
            )
        needs_exact = bool(
            not self._android_policy()
            and (
                require_exact
                or cleanup_checks.ROW_D4 in ordinary_verdict.failures
            )
        )
        exact_used = False
        exact = None
        if needs_exact and measured.readable:
            exact = cleanup_checks.read_exact_for_day(
                self._tool_path,
                output_path,
                measured,
                self._watch,
                route=cleanup_checks.EXACT_ROUTE_JOINED,
            )
            measured = cleanup_checks.attach_exact_day(measured, exact)
            verdict = cleanup_checks.check_day_file(
                measured, coverage_floor=self._coverage_floor()
            )
            exact_used = True
        if capture is not None:
            capture.update(
                exact_required=bool(require_exact or exact_used),
                exact_used=exact_used,
                exact=exact,
                ordinary_verdict=ordinary_verdict,
                verdict=verdict,
                accounting=accounting,
            )
        if verdict.passed:
            self._note_accepted_band(verdict, output_path)
            if exact_used and not final:
                route = cleanup_checks.EXACT_ROUTE_JOINED
                if not ordinary_verdict.passed:
                    message = (
                        f"the joined day file was refused at the {STAGE_JOINED_DAY} "
                        f"({ordinary_failure}); its exact {route} sound-end proof "
                        f"passed on the joined file's own timeline without a rewrite, "
                        f"and the day file will be proved again with exact joined D4 "
                        f"at its final name."
                    )
                else:
                    message = (
                        "a contributing Fixed Copy used exact escalation, so the "
                        f"joined day file was proved with exact {route} sound-end "
                        "proof on its own timeline without a rewrite; the day file "
                        "will be proved again with exact joined D4 at its final name."
                    )
                logger.info(message)
                self._run_messages.append(message)
            return None
        problem = self._day_problem(verdict)
        if not needs_exact:
            return problem
        route = cleanup_checks.EXACT_ROUTE_JOINED
        exact_unavailable = bool(
            exact is None or not getattr(exact, "available", False)
        )
        failures = tuple(getattr(verdict, "failures", ()) or ())
        reasons = tuple(getattr(verdict, "reasons", ()) or ())
        if len(reasons) != len(failures):
            reasons = (verdict.reason,) if verdict.reason else ()
        row_detail = "; ".join(
            f"{row}: {reason}"
            for row, reason in zip(failures, reasons)
            if reason
        )
        if exact_unavailable:
            exact_problem = (
                getattr(exact, "problem", "")
                if exact is not None
                else "the joined file could not be read for exact proof"
            )
            exact_words = (
                f"the exact {route} sound-end proof was unavailable at the "
                f"{STAGE_JOINED_DAY}: {exact_problem}"
            )
        elif cleanup_checks.ROW_D4 in failures:
            exact_words = (
                f"its exact {route} sound-end proof refused it at the "
                f"{STAGE_JOINED_DAY} ({cleanup_checks.ROW_D4})"
            )
        else:
            exact_words = (
                f"its exact {route} sound-end proof passed in band at the "
                f"{STAGE_JOINED_DAY}, but the day still failed "
                f"{', '.join(failures) or 'another required row'}"
            )
        if ordinary_verdict.passed:
            starter = (
                "a contributing Fixed Copy used exact escalation, so the joined "
                f"day file required exact {route} proof"
            )
            plain = (
                f"{problem.plain}; {starter}; {exact_words}, so the join was not "
                f"rebuilt, no join repair was attempted and the day file was not "
                f"promoted"
            )
        else:
            plain = (
                f"{problem.plain}; {exact_words}, so the join was not rebuilt, "
                f"no join repair was attempted and the day file was not promoted"
            )
        detail_parts = [part for part in (problem.detail, row_detail) if part]
        if exact is not None:
            detail_parts.append(
                self._check_diagnostic(verdict, STAGE_JOINED_DAY, measured)
            )
        detail_parts.append(
            f"original refusal at the {STAGE_JOINED_DAY}: "
            f"{ordinary_failure or 'none; exact joined proof was required by a contributing Fixed Copy'}"
        )
        seen = []
        for part in detail_parts:
            if part and part not in seen:
                seen.append(part)
        detail = "; ".join(seen)
        if final:
            plain = f"the final-name join proof failed: {plain}"
        return Failure(
            plain=plain,
            detail=detail,
            names_expected=problem.names_expected,
            no_retry=True,
        )

    def _empty_originals_for(self, person_name: str) -> Tuple[str, ...]:
        """Return the Clips this person's Empty verdicts name, still on disk.

        An ``EMPTY`` line is written the moment the verdict is reached, which can
        happen in a run whose day file never passes. The recycling therefore asks
        the note — the one record of truth — rather than this run's own survey, so
        a Clip named in an earlier run is still disposed of by the run that
        finally builds the day. A Clip already gone is not named twice.

        On Windows an old ``EMPTY`` record alone does not authorize removing the
        file now at that path: a same-path replacement could be a real Clip. The
        file is checked again for emptiness and its identity is recorded before
        any move; if that check fails or the file changes, it is kept and
        reported.
        """
        if self._note is None:
            return ()
        prefix = person_name + "/"
        active_keys = {
            exact_path_key(path) for path in self._active_group_paths
        }
        found: List[str] = []
        for record in self._note.records(NOTE_EMPTY):
            relative = record.path.replace("\\", "/") if record.path else ""
            if not relative:
                continue
            if active_keys:
                path = self._path_of(relative)
                if exact_path_key(path) not in active_keys:
                    continue
            elif not relative.startswith(prefix):
                continue
            path = self._path_of(relative)
            if not os.path.isfile(path):
                continue
            if self._file_ops is not None:
                found.append(path)
                continue
            before = None
            try:
                before = file_content_identity(path)
            except Exception:
                before = None
            if before is None:
                self._report_held_original(
                    person_name, path, EMPTY_ORIGINAL_HELD_DETAIL
                )
                continue
            try:
                measured = self._health_read(path)
                still_empty = self._is_empty_clip(path, measured)
            except Exception:
                still_empty = False
            if not still_empty:
                self._report_held_original(
                    person_name, path, EMPTY_ORIGINAL_HELD_DETAIL
                )
                continue
            try:
                after = file_content_identity(path)
            except Exception:
                after = None
            if after is None or not identity_matches(before, after):
                self._report_held_original(
                    person_name, path, CHANGED_ORIGINAL_HELD_DETAIL
                )
                continue
            self._disposition_identities[exact_path_key(path)] = before
            found.append(path)
        return tuple(found)

    def _recycle_originals(
        self, originals: Sequence[str]
    ) -> Tuple[List[str], List[Tuple[str, str]]]:
        """Recycle every Original Clip, and say which went and which stayed.

        The paths handed in are always Original Clips, never the ladder's scratch
        pieces: a piece is deleted as scratch and is not a record of anything, so
        it can never appear in the note as recycled.

        Recycling is the last irreversible step of a successful day, so it runs
        only after the output passed its check at its new home. It never
        hard-deletes and never stops early: one locked file must not keep the
        others from being disposed of, and the un-recycled file must stay readable
        for a hand run.

        The two lists are what the caller needs to tell the truth: every Clip that
        really went to the bin must be recorded as recycled, and every Clip that
        stayed must be named with the reason it stayed. Reporting "nothing was
        recycled" when some were would be a lie a later hand run cannot undo.
        """
        recycled: List[str] = []
        remaining: List[Tuple[str, str]] = []
        for original in originals:
            relative = self._relative(original)
            problem = self._disposition_problem(original)
            if problem is not None:
                remaining.append((relative, problem))
                continue
            try:
                self._recycle(original)
                recycled.append(relative)
            except Exception as error:
                remaining.append((relative, _one_line(str(error))))
        return recycled, remaining

    @_guarded_mutation("recycling Originals")
    def _recycle_and_record(self, originals: Sequence[str]) -> None:
        safety_problem = self._scope_safety_problem(
            "disposing authorized Originals"
        )
        if safety_problem:
            logger.warning(safety_problem)
            if self._note is not None:
                for original in originals or ():
                    relative = self._relative(original)
                    self._note.append_once(
                        NoteRecord(
                            NOTE_SKIPPED,
                            path=relative,
                            detail="published; disposal pending because "
                            + safety_problem,
                        )
                    )
            return
        """Recycle every Original, and write the note's own lines for what happened.

        One owner for the three steps that finish a day's disposal, because the
        same three happen on every path that ends with a day file: the proof at
        the top, the stray file's adoption, and the Clips a crash left behind.
        Every Clip that really went to the bin is recorded as recycled, and every
        Clip that stayed is named with the reason it stayed — a count that said
        "nothing was recycled" when some were would be a lie no hand run can undo.
        A file named twice is recycled once: the adoption path sees an Empty Clip
        in both its own list and this one.
        """
        seen = set()
        unique: List[str] = []
        for original in originals:
            key = exact_path_key(original)
            if key in seen:
                continue
            seen.add(key)
            unique.append(original)
        for original in unique:
            relative = self._relative(original)
            safety = self._scope_safety_problem(
                "disposing authorized Originals"
            )
            if safety:
                detail = "published; disposal pending because " + safety
                logger.warning(f"'{relative}': {detail}.")
                if self._note is not None:
                    self._note.append_once(
                        NoteRecord(NOTE_SKIPPED, path=relative, detail=detail)
                    )
                continue
            problem = self._disposition_problem(original)
            if problem is not None:
                logger.warning(
                    f"'{relative}' was not recycled because {problem}."
                )
                if self._note is not None:
                    self._note.append_once(
                        NoteRecord(NOTE_SKIPPED, path=relative, detail=problem)
                    )
                continue
            try:
                self._recycle(original)
            except Exception as error:
                error_text = _one_line(str(error))
                if self._note is not None:
                    self._note.append_once(
                        NoteRecord(
                            NOTE_SKIPPED,
                            path=relative,
                            detail=(
                                f"it could not be moved to the recycle bin "
                                f"({error_text}), so it is still on disk"
                            ),
                        )
                    )
                continue
            # Record each confirmed move before the next one starts: an
            # interruption partway through the batch never loses the report of
            # the moves that really happened, and absence is never a move mark.
            if self._note is not None:
                self._note.append(NoteRecord(NOTE_RECYCLED, path=relative))
            if (
                self._defer_folder_closeout
                and os.path.abspath(os.path.dirname(original))
                != os.path.abspath(self._day_folder)
            ):
                self._note_affected_folder(os.path.dirname(original))
    def _fail_merge(
        self,
        person_name: str,
        originals: int,
        final_path: str,
        problem: Failure,
        expected_pictures: Optional[int] = None,
        *,
        verified_pictures: Optional[int] = None,
        failed_picture_count: Optional[int] = None,
        failed_picture_basis: str = "",
        failed_picture_native: Optional[int] = None,
    ) -> PersonResult:
        """Report a day that failed its build and leave every Original as it lies.

        The sentence leads with what went wrong in plain words, because that is
        what a human acts on. The pictures the units should have contributed and
        the tool's own status and words follow inside a labelled detail, so the
        diagnosis is never lost and never becomes the headline.

        *originals* is how many Original Clips the day was being built from, which
        is the number a human looks for in the folder; the units behind them may
        be more, and a scratch piece is never counted as one of them.

        The note line is retryable, because a failed merge is exactly the state a
        hand run must recover. The note gets the plain sentence too, so a human
        who opens the folder reads the same wording as the console.
        """
        where = os.path.basename(final_path) if final_path else "the day's file"
        parts = [problem.detail] if problem.detail else []
        if verified_pictures is not None:
            # A failed copy's day has only the copies that already passed their
            # own check behind it; zero means none did, never that the clips
            # hold no pictures.
            label = (
                f"pictures in previously verified copies: {verified_pictures}"
            )
            if verified_pictures == 0:
                label += " (no earlier Fixed Copy passed)"
            parts.append(label)
            if failed_picture_count is not None:
                from . import cleanup_checks

                basis = failed_picture_basis or cleanup_checks.COUNT_BASIS_CONVERTED
                failed = (
                    f"the failed Clip's own picture count is "
                    f"{failed_picture_count} (basis {basis}"
                )
                if basis == cleanup_checks.COUNT_BASIS_NATIVE:
                    failed += "; conversion count unavailable"
                elif failed_picture_native is not None:
                    failed += f"; native {failed_picture_native}"
                parts.append(failed + ")")
        elif expected_pictures is not None and not problem.names_expected:
            parts.append(
                f"the Clips it was built from have {expected_pictures} pictures"
            )
        detail = "; ".join(parts)
        plain = f"merging {where} failed: {problem.plain}"
        sentence = say_plainly(plain, detail)
        message = (
            f"{sentence}. The {originals} Original(s) are exactly where they lie, "
            f"and the ladder's scratch was cleared"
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

    def _drop_scratch(self, scratch: List[str], from_index: int) -> None:
        """Delete the scratch entries added since *from_index*, and forget them.

        The ladder writes one copy of a Clip at a time, so a spent copy is
        deleted the moment the next rung starts rather than at the end of the
        step: that is what keeps a person's peak at one copy of every Clip that
        got a copy. The list is trimmed with the files, so the step's own final
        sweep has nothing stale to remove.
        """
        spent = scratch[from_index:]
        del scratch[from_index:]
        self._remove_scratch(spent)

    def _discover(self) -> DayLayout:
        """Read the Day Folder and sort what is inside it into safe groups."""
        day = recording_day_from_folder_name(os.path.basename(self._day_folder))
        if day is None:
            raise OSError(
                f"'{os.path.basename(self._day_folder)}' does not end in a date, "
                f"so it is not a Day Folder"
            )
        self._layout_day = day
        self._folder_records = {}

        people: List[str] = []
        screen_clips: List[str] = []
        promoted_day_files: List[str] = []
        unrecorded_day_files: List[str] = []
        unsafe_folders: List[str] = []
        folder_records: List[FolderRecord] = []
        recorded = self._recorded_day_file_names()
        with os.scandir(self._day_folder) as entries:
            for entry in sorted(entries, key=lambda item: item.name.casefold()):
                if (
                    entry.name == DAY_NOTE_NAME
                    or entry.name == PROMOTION_LEDGER_NAME
                    or entry.name.startswith(TEMP_PREFIX)
                ):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    try:
                        info = os.lstat(entry.path)
                    except OSError:
                        unsafe_folders.append(entry.path)
                        continue
                    if is_reparse_point(info):
                        unsafe_folders.append(entry.path)
                        continue
                    people.append(entry.name)
                    folder_records.append(
                        FolderRecord(
                            name=entry.name,
                            path=entry.path,
                            device=int(info.st_dev),
                            inode=int(info.st_ino),
                        )
                    )
                    continue
                if entry.is_dir(follow_symlinks=True):
                    # A symlink or junction dressed as a Person Folder is not a
                    # safe ordinary folder; its contents are never inventoried.
                    unsafe_folders.append(entry.path)
                    continue
                if entry.is_file(follow_symlinks=False) and is_clip_file_name(entry.name):
                    # The four kinds are told apart here, once: a name with no
                    # person part is a screen Clip, a name with one is a day file
                    # only when the note's own record names it at the top.
                    name = parse_clip_name(entry.name)
                    if name is None or not name.person:
                        screen_clips.append(entry.path)
                    elif self._relative(entry.path).replace("\\", "/") in recorded:
                        promoted_day_files.append(entry.path)
                    else:
                        unrecorded_day_files.append(entry.path)

        clips: Dict[str, Tuple[ClipFile, ...]] = {}
        strays: List[str] = []
        mismatched: List[str] = []
        group_clips: Dict[str, List[ClipFile]] = {}
        group_identities: Dict[str, List[Tuple[str, Tuple[int, int]]]] = {}
        all_identities: Dict[Tuple[int, int], List[str]] = {}
        for person in people:
            folder = day_folders.person_folder_path(self._day_folder, person)
            found: List[ClipFile] = []
            with os.scandir(folder) as entries:
                for entry in sorted(entries, key=lambda item: item.name.casefold()):
                    if entry.name == DAY_NOTE_NAME or entry.name.startswith(TEMP_PREFIX):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        continue
                    name = parse_clip_name(entry.name)
                    if name is None:
                        if entry.is_file(follow_symlinks=False) or entry.is_symlink():
                            strays.append(entry.path)
                        continue
                    linked = False
                    identity: Optional[Tuple[int, int]] = None
                    try:
                        info = os.lstat(entry.path)
                        linked = (
                            entry.is_symlink()
                            or is_reparse_point(info)
                            or int(getattr(info, "st_nlink", 1) or 1) > 1
                        )
                        if int(info.st_ino or 0):
                            identity = (int(info.st_dev), int(info.st_ino))
                    except OSError:
                        linked = True
                    clip = ClipFile(path=entry.path, name=name, linked=linked)
                    if name.person and name.person != person:
                        mismatched.append(entry.path)
                    else:
                        found.append(clip)
                    # A nameless Clip inside a folder keeps its old place in
                    # that folder's folder-named work; a named Clip belongs to
                    # the exact Clean Name written in its own file name.
                    key = name.person if name.person else person
                    group_clips.setdefault(key, []).append(clip)
                    if identity is not None:
                        group_identities.setdefault(key, []).append(
                            (clip.path, identity)
                        )
                        all_identities.setdefault(identity, []).append(key)
            found.sort(key=lambda clip: clip_moment(clip.name))
            clips[person] = tuple(found)

        groups: List[ClipGroup] = []
        for key in sorted(group_clips, key=lambda item: (item.casefold(), item)):
            members = sorted(
                group_clips[key],
                key=lambda clip: (
                    clip_moment(clip.name),
                    os.path.basename(clip.path).casefold(),
                    clip.path.casefold(),
                ),
            )
            folders: List[str] = []
            for clip in members:
                parent = os.path.dirname(clip.path)
                if parent not in folders:
                    folders.append(parent)
            hold = ""
            for index, first in enumerate(members):
                for second in members[index + 1 :]:
                    if names_alias(
                        os.path.basename(first.path), os.path.basename(second.path)
                    ):
                        hold = (
                            "two Clips share one basename, so their order and "
                            "ownership are ambiguous"
                        )
                        break
                    if clip_moment(first.name) == clip_moment(second.name):
                        hold = (
                            "two Clips claim the same start time, so their order "
                            "is ambiguous"
                        )
                        break
                if hold:
                    break
            if not hold and any(clip.linked for clip in members):
                hold = (
                    "a Clip is a link, junction or hard-linked entry, so it is "
                    "not an ordinary single input"
                )
            if not hold:
                identities_here = {
                    path: identity
                    for path, identity in group_identities.get(key, ())
                }
                for clip in members:
                    identity = identities_here.get(clip.path)
                    if identity is not None and len(all_identities[identity]) > 1:
                        hold = (
                            "two paths alias one physical input file, so it was "
                            "not used twice"
                        )
                        break
            groups.append(
                ClipGroup(
                    person=key,
                    clips=tuple(members),
                    folders=tuple(folders),
                    hold=hold,
                )
            )

        self._folder_records = {
            exact_path_key(record.path): record for record in folder_records
        }
        return DayLayout(
            day=day,
            people=tuple(people),
            clips=clips,
            screen_clips=tuple(screen_clips),
            strays=tuple(strays),
            promoted_day_files=tuple(promoted_day_files),
            unrecorded_day_files=tuple(unrecorded_day_files),
            mismatched=tuple(mismatched),
            groups=tuple(groups),
            unsafe_folders=tuple(unsafe_folders),
            folder_records=tuple(folder_records),
        )

    def _has_pending_work(self, layout: DayLayout) -> bool:
        """Return True when any person's Clip is not yet in the note.

        A named Clip whose spelling disagrees with its folder is an unresolved
        conflict, so it keeps a finished day open until a human resolves it. A
        stale Clip the note already records as handled also reopens a finished
        day when the recorded day file is at the top and the setting allows
        finishing leftovers: the day was done, but the folder still holds a copy
        that belongs in the bin.
        """
        if self._file_ops is None:
            if layout.unsafe_folders:
                return True
            if any(
                os.path.exists(clip.path) and not self._is_handled(clip.path)
                for group in layout.groups
                for clip in group.clips
            ):
                return True
            if any(
                group.hold
                and any(os.path.exists(clip.path) for clip in group.clips)
                for group in layout.groups
            ):
                return True
            for person in layout.people:
                if self._legacy_day_file_for(person) is not None:
                    return True
                if (
                    self._stale_handled_originals(person)
                    and self._named_day_file_for(person) is not None
                ):
                    return True
            return False
        if layout.mismatched:
            return True
        for person in layout.people:
            if self._legacy_day_file_for(person) is not None:
                return True
            for clip in layout.clips.get(person, ()):
                if not self._is_handled(clip.path):
                    return True
            if (
                self._stale_handled_originals(person)
                and self._named_day_file_for(person) is not None
            ):
                return True
        return False

    def _report_strays(self, layout: DayLayout) -> None:
        """Name files inside Person Folders that cannot belong to that folder."""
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
        if self._file_ops is None:
            # Named foreign Clips are exact groups now; wrong-day and unsafe
            # entries are reported by the exact-group run itself.
            return
        for path in layout.mismatched:
            if self._mismatch_may_be_disposed(path, layout):
                continue
            self._append_mismatch_report(path)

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
            exact_path_key(day_folders.person_folder_path(self._day_folder, person))
            for person in layout.people
        }
        waiting: List[str] = []
        blocking: List[str] = []
        for path, old_size in before.items():
            new_size = self._size_of(path)
            if old_size is None or new_size is None or new_size == old_size:
                self._settled.add(exact_path_key(path))
                continue
            parent = exact_path_key(os.path.dirname(path))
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
        self._gate_beat()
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
            self._gate_beat()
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

    def _sweep_leftovers(self) -> bool:
        """Remove this program's own temporary files left by a dead run.

        Only files older than an hour are removed: a younger one may belong to a
        second cleanup run that is working right now, and deleting a file
        another process is writing would be the one mistake this program exists
        to avoid. Each removal holds the matching physical folder/group guard
        (or the screen namespace guard for a top-level temporary file).
        Returns True when at least one file was removed.
        """
        now = self._wall_clock().timestamp()
        removed = False
        from . import promotion_record

        ledger_owned = {
            item.replace("\\", "/").casefold()
            for item in promotion_record.ledger_owned_paths(self._day_folder)
        }
        day_absolute = os.path.abspath(self._day_folder)
        for path in self._all_files():
            name = os.path.basename(path)
            if not name.startswith(TEMP_PREFIX):
                continue
            relative = self._relative(path).replace("\\", "/")
            if relative.casefold() in ledger_owned:
                continue
            try:
                age = now - os.path.getmtime(path)
            except OSError:
                continue
            if age < STALE_TEMP_SECONDS:
                continue
            folder = os.path.dirname(os.path.abspath(path))
            try:
                if os.path.normcase(folder) == os.path.normcase(day_absolute):
                    with self._day_namespace_recording_guard() as scope:
                        if scope is not None:
                            with scope.topology():
                                self._remove_quietly(path)
                        else:
                            self._remove_quietly(path)
                else:
                    top = os.path.relpath(folder, day_absolute).split(os.sep)[0]
                    with self._group_recording_guard(
                        top,
                        [path],
                        extra_folders=[folder],
                        include_person_folder=False,
                        group_name=top,
                    ) as scope:
                        if scope is not None:
                            late = scope.late_source_problem()
                            if late:
                                raise _recording_exclusion().RecordingExclusionUnavailable(
                                    late
                                )
                            with scope.topology():
                                self._remove_quietly(path)
                        else:
                            self._remove_quietly(path)
            except _recording_exclusion().RecordingExclusionUnavailable as error:
                message = (
                    f"The leftover temporary file '{relative}' was left in "
                    "place because recording safety could not be verified: "
                    f"{error}"
                )
                logger.warning(message)
                self._run_messages.append(message)
                continue
            removed = True
            logger.info(f"Removed the leftover temporary file '{relative}'.")
        return removed

    def _all_files(self) -> List[str]:
        """Return every file inside the Day Folder, at any depth."""
        files: List[str] = []
        for root, _folders, names in os.walk(self._day_folder):
            for name in names:
                files.append(os.path.join(root, name))
        return files

    @staticmethod
    def _discovery_path_key(path: str) -> str:
        absolute = os.path.abspath(path)
        folder = os.path.dirname(absolute)
        if directory_is_case_sensitive(folder):
            return absolute
        return os.path.normcase(absolute)

    def _snapshot_day_files(self) -> set:
        """Remember non-temporary files seen before authoritative work."""
        return {
            self._discovery_path_key(path)
            for path in self._all_files()
            if not os.path.basename(path).startswith(TEMP_PREFIX)
        }

    def _discovery_late_problem(self, scope) -> str:
        """Return a hold when a new file appeared since discovery."""
        known = getattr(self, "_discovery_file_snapshot", None)
        if known is None or scope is None:
            return ""
        for folder in getattr(scope, "source_folders", ()) or ():
            if not folder or not os.path.isdir(folder):
                continue
            for root, _dirs, names in os.walk(folder):
                for name in sorted(names):
                    if name.startswith(TEMP_PREFIX):
                        continue
                    path = os.path.join(root, name)
                    if self._discovery_path_key(path) not in known:
                        return (
                            "a late or changed input appeared in a protected "
                            f"source folder ('{name}'), so nothing further was "
                            "changed"
                        )
        return ""

    @staticmethod
    def _is_bookkeeping(path: str) -> bool:
        """Return True for the note, records, own scratch and identity CSV."""
        name = os.path.basename(path)
        return (
            name == DAY_NOTE_NAME
            or name == RECOVERY_LEDGER_NAME
            or name == IDENTITY_CSV_NAME
            or name == PROMOTION_LEDGER_NAME
            or name.startswith(TEMP_PREFIX)
        )

    # ------------------------------------------------------------------
    # The summary
    # ------------------------------------------------------------------

    def _summarise(
        self,
        layout: DayLayout,
        complete: bool,
        problem: str = "",
        unfinished: Sequence[str] = (),
        action: str = "",
        machine_fault: bool = False,
    ) -> DaySummary:
        """Return the day's numbers and the reasons behind them, from the note.

        Everything is read back from the note, so the summary describes the whole
        day across however many runs it took: that is what makes a resumed run's
        report truthful instead of a count of only its own work. The reminder is
        added here rather than at each refusal site, so every summary the run
        produces — a finished day, a refused one, one stopped mid-run — carries it
        whenever this run found the drive tight.

        The healing block is split by what really exists: a person with a day file
        at the top is healed or has a Clip left out of it, and a person the note
        settled is said as settled, never as healed. That is what keeps "her day
        file" off a day that has none.

        *problem* is the run's own stopping reason, kept apart from the skip list
        because it is about the run rather than about one file: a day refused for
        disk room skips nothing, yet still has to say why it stopped. *unfinished*
        names each person whose step failed and is passed through unchanged.
        *action* is the instruction the pass-or-fail line ends with, for the one
        ending whose next step is not the usual one. *machine_fault* says the
        stopping cause is a machine, which is the only case that may ask for
        another run.
        """
        note = self._note
        skips = list(self._skip_details(note))
        kept = self._kept_summary(note)
        skipped = 0
        if note:
            skipped = sum(
                1
                for record in self._current_skip_records(note)
                if record.kind == NOTE_SKIPPED and record.detail not in _KEPT_DETAILS
            )
        healed_reports, left_out, settled, pictures = self._day_reports(note, layout)

        return DaySummary(
            day=layout.day,
            people=len(layout.person_names),
            fixed=note.count(NOTE_FIXED) if note else 0,
            merged=note.count(NOTE_MERGED) if note else 0,
            recycled=note.count(NOTE_RECYCLED) if note else 0,
            skipped=skipped,
            screen_clips=len(layout.screen_clips),
            complete=complete,
            healed=len(healed_reports),
            missing_seconds=sum(
                report.missing_seconds for report in healed_reports
            ),
            # Every Clip nothing could be read from is counted, whether its day
            # file was built or its day was settled: the machine line says how
            # much the day lost, not how much one block of sentences mentions.
            lost=note.count(NOTE_LOST) if note else 0,
            promoted=len(self._promoted_day_files_at_top()),
            healed_days=tuple(report.sentence() for report in healed_reports),
            settled=len(settled),
            settled_days=tuple(report.sentence() for report in settled),
            left_out=tuple(report.sentence() for report in left_out),
            reminder=EMPTY_RECYCLE_BIN_REMINDER if self._space_was_tight else "",
            skips=tuple(skips),
            left_behind=self._left_behind(layout),
            people_finished=self._people_finished(layout),
            stopped="" if complete else problem,
            unfinished=tuple(unfinished),
            action="" if complete else action,
            machine_fault=bool(machine_fault) and not complete,
            pictures=pictures,
            kept=kept,
            group_outcomes=tuple(self._group_outcomes),
            folder_outcomes=tuple(self._folder_outcomes),
            pending_originals=tuple(
                sorted(self._pending_original_paths, key=str.casefold)
            ),
            protected_originals=tuple(
                sorted(self._protected_original_paths, key=str.casefold)
            ),
            stubs=tuple(
                sorted(
                    {
                        record.path.replace("\\", "/")
                        for record in note.records(NOTE_STUB)
                        if record.path
                    },
                    key=str.casefold,
                )
                if note
                else ()
            ),
        )

    def _kept_summary(self, note: Optional[DayNote]) -> Tuple[str, ...]:
        if note is None:
            return ()
        return tuple(
            record.path
            for record in note.records(NOTE_SKIPPED)
            if record.path and record.detail in _KEPT_DETAILS
        )

    def _day_reports(
        self, note: Optional[DayNote], layout: DayLayout
    ) -> Tuple[
        Tuple[HealedDayReport, ...],
        Tuple[LeftOutReport, ...],
        Tuple[SettledDayReport, ...],
        Tuple[PictureReport, ...],
    ]:
        """Return each person's day, split into healed, left-out and settled.

        The three answers are exclusive, so no person is ever given two verdicts:

        * a person with a day file at the top is healed when the ladder touched,
          lost or rescued a Clip, and "left out" when the only event was a Clip
          that held nothing;
        * a person with no day file whose Clips were all settled — by this run, or
          by an earlier one whose sound and picture reads decided them — gets the
          settled sentence;
        * anyone else is not reported here at all: they are unfinished, and their
          Clips are on disk.

        The fourth answer is the Picture block: one report per person whose day
        file exists, in the healed block's person order, each naming the frame and
        codec the file itself measures.

        Settled is read from the run's own survey and from the Clips themselves,
        never from a mark in the note: a day built by a later run must never still
        be reported as settled, and a sentence in the note would outlive the day it
        described. Every count is read back from the note's own records, so a
        resumed run reports the whole day and the note stays the one record of
        truth.
        """
        if note is None:
            return (), (), (), ()

        people: Dict[str, PersonDay] = {}
        order: List[str] = []

        def entry_for(person: str) -> "PersonDay":
            key = person
            found = people.get(key)
            if found is None:
                found = PersonDay(person=person)
                people[key] = found
                order.append(key)
            return found

        for kind in (
            NOTE_REBUILT,
            NOTE_SALVAGED,
            NOTE_LOST,
            NOTE_BLACK,
            NOTE_EMPTY,
            NOTE_PICTURELESS,
            NOTE_STUB,
        ):
            for record in note.records(kind):
                person = record.path.split("/", 1)[0] if record.path else ""
                if not person:
                    continue
                entry = entry_for(person)
                if kind in (NOTE_REBUILT, NOTE_SALVAGED):
                    entry.damaged += 1
                    if kind == NOTE_SALVAGED:
                        entry.missing_seconds += spoken_seconds_value(record.detail)
                elif kind == NOTE_LOST:
                    entry.lost += 1
                    entry.verdicts += 1
                elif kind == NOTE_BLACK:
                    entry.rescued += 1
                elif kind == NOTE_EMPTY:
                    entry.dropped += 1
                    entry.verdicts += 1
                elif kind == NOTE_PICTURELESS:
                    entry.broken += 1
                    entry.verdicts += 1
                elif kind == NOTE_STUB:
                    entry.stubs += 1
                    entry.verdicts += 1

        healed: List[HealedDayReport] = []
        left_out: List[LeftOutReport] = []
        settled: List[SettledDayReport] = []
        with_a_day_file: List[str] = []
        seen: set = set()
        for key in order:
            entry = people[key]
            if self._named_day_file_for(entry.person) is not None:
                with_a_day_file.append(entry.person)
                seen.add(key)
                if entry.damaged or entry.lost or entry.rescued or entry.broken:
                    healed.append(
                        HealedDayReport(
                            person=entry.person,
                            damaged=entry.damaged,
                            missing_seconds=entry.missing_seconds,
                            lost=entry.lost,
                            rescued=entry.rescued,
                            dropped=entry.dropped,
                            broken=entry.broken,
                        )
                    )
                elif entry.dropped:
                    left_out.append(
                        LeftOutReport(person=entry.person, dropped=entry.dropped)
                    )
                continue
            if self._settled_without_a_day_file(entry, layout):
                settled.append(
                    SettledDayReport(
                        person=entry.person,
                        lost=entry.lost,
                        dropped=entry.dropped,
                        protected=entry.protected,
                        stubs=entry.stubs,
                        broken=entry.broken,
                    )
                )

        # A day file can belong to a person the note never had to say anything
        # about — a clean day, or one an earlier run delivered and this run only
        # read. Those people still get their Picture line, after the healed
        # block's order, so one line per person whose day file exists.
        for person in layout.person_names:
            key = person
            if key in seen:
                continue
            if self._named_day_file_for(person) is not None:
                with_a_day_file.append(person)
                seen.add(key)

        return (
            tuple(healed),
            tuple(left_out),
            tuple(settled),
            self._picture_reports(with_a_day_file),
        )

    def _picture_reports(
        self, persons: Sequence[str]
    ) -> Tuple[PictureReport, ...]:
        """Return one Picture report per person whose day file exists.

        Each line's frame and codec are measured from the file itself — the cheap
        header read, never the run's settings — so an adopted day is named by what
        it really wears. The two warnings use only what this run's own survey
        knows, which is why a day the run merely read gets no story attached to
        it.
        """
        reports: List[PictureReport] = []
        for person in persons:
            path = self._named_day_file_for(person)
            if path is None:
                continue
            identity = self._media_identity(path)
            look = self._day_looks.get(person) or DayLook()
            # A square frame says the day was written square. That is enough to
            # fire the bars sentence on a day this run only read: before these
            # settings no day file was square at all, so a square one was written
            # under this rule and its reason is the rule's own.
            square = (
                look.built
                and look.box is not None
                and look.box.width == look.box.height
            ) or (
                identity.frame is not None
                and identity.frame.width == identity.frame.height
            )
            reports.append(
                PictureReport(
                    person=person,
                    frame=identity.frame,
                    codec=identity.codec,
                    built=look.built,
                    copied=look.copied,
                    stretched=look.stretched,
                    square=square,
                )
            )
        return tuple(reports)

    def _settled_without_a_day_file(
        self, entry: "PersonDay", layout: DayLayout
    ) -> bool:
        """True when this person's day is finished with no day file at all.

        That is the settled ending: every Clip was decided (Empty or Lost), so
        there is nothing to build and nothing still waiting. A person this run
        settled is one; so is a person an earlier run settled, whose Clips all
        carry a byte verdict and none of which is still waiting. A day file
        always wins: a day that has one is never called settled.
        """
        if entry.person in self._settled_people:
            return True
        if entry.verdicts == 0:
            return False
        stub_paths = {
            record.path.replace("\\", "/")
            for record in (
                self._note.records(NOTE_STUB) if self._note is not None else ()
            )
            if record.path
        }
        waiting = [
            clip
            for clip in layout.clips.get(entry.person, ())
            if not self._is_handled(clip.path)
            and self._relative(clip.path).replace("\\", "/") not in stub_paths
        ]
        return not waiting

    def _current_skip_records(self, note: Optional[DayNote]) -> Tuple[NoteRecord, ...]:
        """Return the retryable refusal records that still describe this day.

        A later successful run supersedes the retryable SKIPPED or UNREADABLE
        report for the same file. The older record stays in the note as history,
        but the summary must not keep calling a finished person unfinished or
        add an old refusal to the day's current totals. Where one file gathered
        several retryable reports before it was decided, the latest one is the
        current reason.
        """
        if note is None:
            return ()
        records = list(note.all_records())
        handled = note.handled_paths()
        last_done: Dict[str, int] = {}
        for index, record in enumerate(records):
            if record.kind in _DONE_KINDS and record.path:
                last_done[record.path.replace("\\", "/")] = index
        latest: Dict[str, NoteRecord] = {}
        order: List[str] = []
        for index, record in enumerate(records):
            if record.kind not in (NOTE_SKIPPED, NOTE_UNREADABLE):
                continue
            if record.path:
                key = record.path.replace("\\", "/")
                if key in handled and last_done.get(key, -1) > index:
                    continue
                name = os.path.basename(record.path)
                if name.startswith(TEMP_PREFIX) and not os.path.exists(
                    self._path_of(record.path)
                ):
                    continue
            else:
                key = f"\0{record.kind}:{record.detail}"
            if key not in latest:
                order.append(key)
            latest[key] = record
        return tuple(latest[key] for key in order)

    def _skip_details(self, note: Optional[DayNote]) -> List[str]:
        """Return one sentence per skipped file, quoted from the note's own line.

        A skipped line's own detail is the reason a human needs, so it is quoted
        rather than summarised: "the day file has 1209 pictures where the Clips it
        was built from have 1202" tells someone what to look at, while "picture
        check failed" does not. The count beside it is the note's count, so the
        two can never disagree. A refusal a later successful run superseded is
        history, not the day's current outcome, so it is left out here.
        """
        if note is None:
            return []
        details: List[str] = []
        for record in self._current_skip_records(note):
            if record.kind != NOTE_SKIPPED or record.detail in _KEPT_DETAILS:
                continue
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
            for record in self._current_skip_records(self._note):
                if record.path:
                    reasons[record.path.replace("\\", "/")] = (
                        record.detail or "left untouched"
                    )

        handled = self._note.handled_paths() if self._note else set()
        screen = {exact_path_key(path) for path in layout.screen_clips}
        items: List[str] = []
        for path in sorted(self._all_files(), key=str.casefold):
            if self._is_bookkeeping(path):
                continue
            absolute = exact_path_key(path)
            if absolute in screen:
                continue
            relative = self._relative(path).replace("\\", "/")
            if relative in handled and relative not in reasons:
                continue
            if relative in self._kept_paths():
                continue
            reason = reasons.get(
                relative, "not finished by this run, so it was left as it was"
            )
            items.append(f"{relative} - {reason}")
        return tuple(items)

    def _people_finished(self, layout: DayLayout) -> int:
        """Return how many people's days are finished, not merely Clip-free.

        A Person Folder with no Clip still waiting is finished, and so is a person
        whose day file already sits at the top of the Day Folder: the day was
        handed over once, and whatever new Clips arrived are not a second day. A
        person only a file the note does not name speaks for is never counted as
        finished, because that file is not trusted as a day file at all.
        """
        unrecorded = set(layout.unrecorded_persons)
        promoted = set(layout.promoted_persons)
        mismatched_people = {
            self._relative(path).split("/", 1)[0] for path in layout.mismatched
        }
        finished = 0
        for person in layout.person_names:
            if person in unrecorded:
                continue
            if person in mismatched_people:
                continue
            waiting = [
                clip
                for clip in layout.clips.get(person, ())
                if not self._is_handled(clip.path) and os.path.exists(clip.path)
            ]
            if not waiting or person in promoted:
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
        action: str = "",
        always_report: bool = False,
        machine_fault: bool = False,
    ) -> DayResult:
        """Return a stopped run's result, and report in the note when work was done.

        A run refused at the door changed nothing, so it leaves the folder exactly
        as it was and its summary appears on the console and in the log only. A
        run that did change something writes its summary block too, with the
        pass-or-fail line saying the day is unfinished: that block, sitting in a
        folder without a ``COMPLETE`` line, is the one in-folder hint a human will
        trip over.

        *always_report* is for the ending that leaves people unfinished: a
        give-up's footprint is "no day file, nothing else changed, no done mark,
        and the day note says why", so that reason is written even when the run
        changed nothing else. *unfinished* carries the sentence for every person
        whose step failed. *action* is the instruction the pass-or-fail line ends
        with, when the ending has its own. *machine_fault* says whether this
        ending is a machine that stopped working rather than a verdict about
        Clips; only such an ending may ask for another run.
        """
        self._close_out_affected_folders()
        summary = self._summarise(
            layout,
            complete=False,
            problem=problem or reason,
            unfinished=unfinished,
            action=action,
            machine_fault=machine_fault,
        )
        if self._note is not None and (
            always_report
            or self._note.record_count > self._note_start_count
        ):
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
        relative = self._relative(path).replace("\\", "/")
        if relative in self._note.handled_paths():
            return True
        return self._disposition is not None and relative in self._kept_paths()

    def _relative(self, path: str) -> str:
        """Return *path* relative to the Day Folder, with forward slashes."""
        return os.path.relpath(path, self._day_folder).replace(os.sep, "/")

    def _path_of(self, relative: str) -> str:
        """Return the full path a note record's own relative path names.

        The note names every file relative to the Day Folder with forward
        slashes; a record that names an Empty Clip's Original is turned back into
        a real path here, at the one moment the file itself is needed.
        """
        return os.path.join(self._day_folder, *relative.split("/"))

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
        return clip_normalizer.has_content(path)

    def _remove_quietly(self, path: str) -> None:
        """Remove *path* if it is there; a missing file is not an error."""
        clip_normalizer.remove_quietly(path)
        if os.path.basename(path).startswith(TEMP_PREFIX) and not os.path.exists(path):
            self._forget_owned_scratch(path)
