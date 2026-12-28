"""The checks the Daily Cleanup judges everything by, and the numbers behind them.

The Daily Cleanup builds one file out of a person's Clips. Before it trusts
anything, it measures it: every number below is obtained by decoding the file the
number belongs to, and a picture count is a count of pictures the decoder made.
Nothing here projects a length onto a frame grid, and nothing here ever takes a
decode's progress-report end time for a file's length: a file's picture length is
its picture count divided by 30.

Every check is a plain function over the numbers a decode reported, so a step can
judge a file without being able to run a tool, and so the bands can be tested on
their own numbers rather than on a video file:

* :func:`check_unit` — one Clip, or one piece cut out of a Clip, before it may
  enter a day (the table rows U1-U5).
* :func:`check_fixed_copy` — the temporary copy the cleanup writes before it
  takes a day file's real name (F1-F6).
* :func:`check_day_file` — the finished day file itself (D1-D8).
* :func:`check_salvaged_piece` — a piece cut out of a damaged Clip (S1-S5). It is
  never compared with the stretch it replaced: a piece shorter than the damage is
  a success, and the difference is Missing Time.

The two rows the encoding settings added are frame rows: **F6** says a Fixed
Copy's picture frame is exactly the day's Day Box, and **D8** says the finished
day file's is (a day file with no picture is exempt). D8 reads the size from the
same decode that counts the pictures — the tool prints the file's own stream line
while that decode runs. F6 reads the picture a viewer sees, from one written
frame, because a phone's rotation note can turn a stored 1280x720 into an upright
720x1280 and the Day Box is fitted to the upright picture; that is one frame, not
a second decode of the file.

**No check in this module may ever assert a bitrate or a file size.** The
encoding ceiling is a windowed average — a roof of 1000 kbps over a buffer of
about two seconds — not a per-frame cap, so a piece shorter than the window can
legitimately sit above the roof on average while a long day file settles at or
under it. A rate or a size figure would therefore refuse a good short Copy, which
is why no test of the check set contains such an assertion either.

A few thin adapters run the tool and hand the numbers to those functions. Only
two of them start a process: :func:`measure_file` (one Clip or one piece, counted
twice — its own count and its count through the day's conversion) and
:func:`measure_day_file` (the finished day file, counted through the same
conversion, because a copying join's seam timestamps can hide pictures from a bare
decode while every copy's pictures are still there).
:func:`measure_salvaged_piece` and :func:`measure_fixed_copy` are compositions of
those two and run nothing of their own.
:func:`prove_day_file` is the day-file measurement joined to
:func:`check_day_file`, so a day file found at the top of a Day Folder is judged
by the same rules whichever direction it is proved from.
:func:`measure_twice` is the rule that a failing check is measured once more and
the second measurement decides, and :func:`day_accounting` is the one arithmetic
that makes a short day a good one.

The bands, in one place, because they are measurements and not opinions:

* one picture frame at 30 a second is 33.333 ms (:data:`PICTURE_FRAME_SECONDS`);
* one sound (AAC) frame at 48 kHz is 1024 samples, 21.333 ms
  (:data:`SOUND_END_PASS_SECONDS`) — the physical bound a healthy file may end
  after its pictures;
* 50 ms (:data:`SOUND_END_FLAG_SECONDS`) is where measurement slop ends and a join
  fault begins. Between the physical bound and that figure a file is accepted and
  the log notes the number; above it the check fails, because the sound was not cut
  at the pictures.

Faults never raise. A measurement that could not be taken is a value that says
what failed, so a step can log it and carry on.
"""

from dataclasses import dataclass, replace
from enum import Enum, auto
from fractions import Fraction
from typing import Callable, List, Optional, Sequence, Tuple

from . import cleanup_engine
from . import clip_names
from . import clip_normalizer
from . import tool_watchdog

logger = cleanup_engine.logger.getChild("checks")

# The day's own picture rate. Every count compared with another count is expressed
# through this rate, because a day file is written at it.
FRAME_RATE = clip_normalizer.TARGET_FRAME_RATE

# One picture frame at that rate, in seconds. It bounds a salvaged piece's own
# agreement with itself, and the day's own accounting.
PICTURE_FRAME_SECONDS = 1 / FRAME_RATE

# What a decode reports its times in: whole microseconds. The sound bands are
# compared in this unit, because subtracting two large second figures loses the
# last digit to the arithmetic itself, and a band a measurement can decide must
# never be decided by that noise.
MICROSECONDS = 1_000_000

# One sound (AAC) frame at 48 kHz: the physical bound under which a healthy file
# ends after its pictures. This is the engine's own figure, shared rather than
# restated, so the two can never disagree about it.
SOUND_FRAME_SECONDS = cleanup_engine.SOUND_FRAME_SECONDS
SOUND_END_PASS_SECONDS = SOUND_FRAME_SECONDS

# Where measurement slop ends and a join fault begins. Above one sound frame and
# up to here the file is accepted and the note carries the number; above here it
# is refused.
SOUND_END_FLAG_SECONDS = cleanup_engine.SOUND_END_FLAG_SECONDS

# How far a sound may end *before* its pictures in a file whose picture went
# through the day's 30-a-second conversion: exactly one picture frame.
#
# The sound is cut at the length the picture really was, and the conversion lays
# that picture on its own grid, which can round its end up by one frame. Every
# one of the example day's four re-timed copies was measured ending its sound
# 33.3 ms before its pictures — one picture frame (33,333.3 microseconds), plus
# the one microsecond the tool's own whole-microsecond rounding of the two ends
# can add (measured: 33,334 microseconds). A healthy Clip, whose sound was cut
# at its own copied picture, is measured at zero. A joined day inherits the same
# bound at its seam: the example day's joined file was measured 12.0 ms early.
# Anything past one frame means the sound was not cut where the pictures are,
# and is refused.
COPY_SOUND_EARLY_SECONDS = PICTURE_FRAME_SECONDS + 1 / MICROSECONDS

# The same two bounds in the unit a decode actually reports times in.
SOUND_END_PASS_MICROSECONDS = int(SOUND_END_PASS_SECONDS * MICROSECONDS)
SOUND_END_FLAG_MICROSECONDS = int(SOUND_END_FLAG_SECONDS * MICROSECONDS)

# The picture bands (U2 / F2). Two pictures over a ten-second Clip is 0.67 % of
# it: the rounding a variable-rate source makes when it is laid on the day's own
# grid. A picture that had to be re-timed gets one more picture, because the
# conversion itself rounds.
PICTURE_TOLERANCE = 2
RETIMED_PICTURE_TOLERANCE = 3

# The two bases a measured picture count can have. ``converted`` means the
# count was really measured through the day's 30-a-second conversion and is a
# proved reference for a re-timed copy and its sound target. ``native`` means
# that conversion could not be read, so the file's own decoded count stood in:
# it is still reported, but it is never treated as the conversion reference.
COUNT_BASIS_CONVERTED = "converted"
COUNT_BASIS_NATIVE = "native"

# The check rows a sound-end refusal may name, and the rows a targeted sound
# rewrite is allowed to answer.
ROW_F2 = "F2"
ROW_F4 = "F4"
ROW_D4 = "D4"
ROW_U4 = "U4"
SOUND_END_ROWS = (ROW_F4, ROW_D4, ROW_U4)

# The picture-time band (U3 / F3 / S4), in seconds.
PICTURE_TIME_TOLERANCE_SECONDS = 0.1

# The same band in pictures, for two durations that are both on the day's
# 30-a-second grid. It is derived from the one seconds figure so the two can
# never drift apart: 0.1 seconds at 30 frames a second is exactly three
# pictures, and comparing whole pictures makes the inclusive boundary exact
# instead of a floating-point subtraction of two divided counts that can land
# just past 0.1.
PICTURE_TIME_TOLERANCE_PICTURES = int(
    round(PICTURE_TIME_TOLERANCE_SECONDS * FRAME_RATE)
)

# A day file may run past its pictures' length by one sound frame for each group
# joined, and by no more.
SOUND_FRAMES_PER_GROUP = 1

# The coverage floor (D6): the picture time a day file keeps must be at least half
# the recorded span of the day. It is a floor, and it is not widable. Written as a
# fraction rather than a figure, because the only figure in this module is a
# measured band and the retired half-a-second has no place here.
COVERAGE_FLOOR = 1 / 2

# The exit status the damage detector reports. Every picture it could read is
# still decoded — the tool finishes the job — but at least one could not be, so the
# file is short or rotten. Exit codes never prove a result; this one only vetoes it.
DAMAGE_STATUS = 69

# What a Clip's sound turned out to be. The four shapes are measured, and they are
# the four the two sound answers describe, so no caller re-derives them.
#
# * ``kept`` — real sound came out and its decode ended cleanly.
# * ``absent`` — nothing was ever recorded: a clean decode of no sound, or a file
#   with no sound stream at all. There is nothing to lose, so a day may hold it.
# * ``built`` — silence was built over sound that would not decode. Honest only
#   when the day note declares it.
# * ``broken`` — the bytes are garbage, whatever they decoded to before the tool
#   gave up. Padding such a stream was measured to kill a whole merge, so a unit
#   with this sound is refused.
SOUND_KEPT = "kept"
SOUND_ABSENT = "absent"
SOUND_BUILT = "built"
SOUND_BROKEN = "broken"


# ---------------------------------------------------------------------------
# The verdict
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class CheckResult:
    """One check's verdict, and the numbers behind it.

    ``failures`` holds the table rows that failed, in table order, so a step can
    log exactly which rules refused the file. ``reason`` is the sentence for the
    first of them: the most fundamental failure leads, because widening a count is
    pointless while the decode itself is unclean.

    ``note`` is a sentence a check wants said without refusing the file — the
    accepted sound-end band is the one case — and it is empty when there is
    nothing to say. ``measurement`` carries the numbers the verdict was reached
    on, so a log line can quote them without measuring again.
    """

    passed: bool
    failures: Tuple[str, ...] = ()
    reason: str = ""
    note: str = ""
    measurement: Optional[object] = None
    # The sentence for every failed row, in the same order as ``failures``.
    # ``reason`` stays the leading sentence for older callers; the aggregate
    # keeps later rows (for example joined D4 behind D3) reportable.
    reasons: Tuple[str, ...] = ()

    @property
    def failed(self) -> str:
        """Return the first table row that failed, or an empty string."""
        return self.failures[0] if self.failures else ""


# ---------------------------------------------------------------------------
# The measured numbers
# ---------------------------------------------------------------------------

@dataclass(frozen=True, kw_only=True)
class PresentationFields:
    """Where each stream starts on a file's own presentation clock.

    A decode reports each stream's end relative to that stream's own start, so
    an MP4 edit-list offset or AAC priming offset has to be added back before
    picture and sound ends are compared. ``clock_problem`` is non-empty only
    when the presentation clock was needed and could not be read.
    """

    picture_start_seconds: float = 0.0
    sound_start_seconds: float = 0.0
    clock_problem: str = ""

    @property
    def _picture_stream_seconds(self) -> float:
        raise NotImplementedError

    @property
    def _sound_stream_seconds(self) -> float:
        raise NotImplementedError

    @property
    def picture_end_on_clock(self) -> float:
        """Return where the picture ends on the file's presentation clock."""
        return self._picture_stream_seconds + self.picture_start_seconds

    @property
    def sound_end_on_clock(self) -> float:
        """Return where the sound ends on the file's presentation clock."""
        return self._sound_stream_seconds + self.sound_start_seconds


@dataclass(frozen=True)
class UnitMeasurement(PresentationFields):
    """What one Clip's own decodes reported: its pictures, its time, its sound.

    ``pictures`` is the count through the day's own 30-a-second conversion — the
    number that may be added to a day's claim — and ``own_pictures`` is the count
    the file holds itself, carried only so a log line can name both.

    ``recording_seconds`` is where the file's own picture decode says its picture
    timeline ends: its recording time. ``sound_seconds`` is where a separate
    sound-only decode says its sound ends. Both come from the same kind of report,
    so they compare like with like; neither is ever reported as a length, which is
    a count divided by the frame rate.

    ``sound`` is one of the three measured shapes: kept, absent (there was never
    any sound), or built (silence was built over sound that would not decode).
    ``silence_declared`` says whether the day note carries that build.

    ``retimed`` says the picture had to be re-timed onto the day's grid, which
    earns the wider picture band.

    ``damaged`` says the damage detector reported at least one picture it could
    not read. It is the U1 row, and it is separate from ``decode_failures`` (a
    count) because these are two different statements: the detector only says
    whether there was any, and the salvage step counts them.
    """

    pictures: int
    recording_seconds: float
    sound_seconds: float = 0.0
    sound: str = SOUND_KEPT
    own_pictures: Optional[int] = None
    silence_declared: bool = False
    decode_failures: int = 0
    retimed: bool = False
    damaged: bool = False
    # The picture new facts of the new settings: the frame size the file really
    # wears and the codec family it was written in. Both come from the file's own
    # header — the cheap read that costs no decode — so a check can ask "is this
    # exactly the Day Box" and a report can say what the file wears without
    # decoding it a second time. ``None``/empty means "not learned", never "wrong".
    frame: Optional["clip_normalizer.PictureShape"] = None
    codec: str = ""
    # Which count ``pictures`` really is: the proved conversion count, or the
    # file's own count standing in when the conversion could not be read.
    count_basis: str = COUNT_BASIS_CONVERTED
    # Exact presented endpoints read for this artifact when an ordinary
    # sound-end refusal was escalated (or a final-name/adoption exact proof was
    # required). ``None`` keeps the ordinary fast presentation-clock path.
    exact: Optional["ExactEndpoints"] = None

    @property
    def picture_count_proved(self) -> bool:
        """True when ``pictures`` was measured through the day's conversion."""
        return self.count_basis == COUNT_BASIS_CONVERTED

    @property
    def converted_pictures(self) -> Optional[int]:
        """Return the proved converted count, or ``None`` when unproved."""
        return self.pictures if self.picture_count_proved else None

    @property
    def native_pictures(self) -> int:
        """Return the file's own decoded picture count (its native basis)."""
        return self.own_pictures if self.own_pictures is not None else self.pictures

    @property
    def picture_seconds(self) -> float:
        """Return the length of the pictures: their count divided by 30.

        This is the only picture length anything may report or compare. A decode's
        progress-report end time is the last picture's display end, one frame
        period later, and it is never reported as a length.
        """
        return self.pictures / FRAME_RATE

    @property
    def _picture_stream_seconds(self) -> float:
        return self.recording_seconds

    @property
    def _sound_stream_seconds(self) -> float:
        return self.sound_seconds


@dataclass(frozen=True)
class CopyMeasurement:
    """What a Fixed Copy's own decode reported, beside its Original's.

    A Fixed Copy is the temporary file the cleanup writes before it takes the day
    file's real name. Its picture was either **copied** — the bytes are the same
    bytes, so its count is compared exactly — or **encoded again** (a portrait
    picture rebuilt, a re-timed picture, a rebuilt index). Encoding a picture again
    means laying it on the day's grid, so its own count legitimately changes and it
    is compared through that same conversion, with the wider band the rounding
    needs.

    ``read_name`` is the name the copy was read under, and ``readable`` says
    whether that read produced a picture at all. A copy that only reads under its
    temporary name cannot take the real name.
    """

    copy: UnitMeasurement
    original: UnitMeasurement
    day_name: str
    read_name: str
    readable: bool = True
    picture_copied: bool = True
    # The day's one box, when the caller knows it. F6 compares the copy's own
    # measured frame with it; ``None`` means no box was asked for (the stray-day
    # proof deliberately asks no shape question).
    day_box: Optional["clip_normalizer.PictureShape"] = None

    @property
    def encoded_again(self) -> bool:
        """True when the picture went through the conversion again."""
        # A portrait picture rebuilt into the day's box, a picture laid on the grid
        # because it had to be re-timed, and a picture read back from a rebuilt
        # index all pass through the conversion; a copied picture is the only one
        # that does not.
        return not self.picture_copied or self.copy.retimed


@dataclass(frozen=True)
class PieceMeasurement(PresentationFields):
    """What one salvaged piece's own decodes reported.

    A piece cut out of a damaged Clip must be a clean recording in its own right,
    so its numbers are judged only against each other — never against the stretch
    it replaced, which is dead bytes by definition.

    ``recording_seconds`` is where the piece's own picture decode says its picture
    timeline ends, and ``kept_seconds`` is the span the cut really kept from the
    original. The first must agree with the piece's picture count over 30, and the
    second must agree with that picture length.
    """

    pictures: int
    recording_seconds: float
    kept_seconds: float
    sound_seconds: float = 0.0
    sound: str = SOUND_KEPT
    silence_declared: bool = False
    decode_failures: int = 0

    @property
    def picture_seconds(self) -> float:
        """Return the length of this piece's pictures: its count divided by 30."""
        return self.pictures / FRAME_RATE

    @property
    def _picture_stream_seconds(self) -> float:
        return self.recording_seconds

    @property
    def _sound_stream_seconds(self) -> float:
        return self.sound_seconds


@dataclass(frozen=True)
class DayMeasurement(PresentationFields):
    """What the finished day file's own decodes reported, and how it was built.

    ``file_seconds`` is the file's own measured length: where a decode says its
    sound ends, which after every copy's sound is cut at its pictures *is* the
    file's length. ``picture_end_seconds`` is where the picture decode says its
    picture timeline ends — kept for a single-Clip day whose picture is copied.
    A merged day's picture length is :attr:`picture_seconds` instead, its count
    over 30, because the copying join's own seam timestamps may overlap. Neither
    is ever reported as a picture length otherwise.

    ``pieces`` are the pieces the day was built from, each with the count it
    measured through the same conversion and whether it passed its own check, so
    the sum is the exact number the day must hold and D1 inherits their verdicts.

    ``groups_joined`` is how many group files the join copied one after another,
    because each of them may add one final sound frame to the file's length.

    ``recorded_seconds`` is the day's own recorded span: what its Originals'
    declarations say they held, whether or not the day file contains all of it.
    ``kept_seconds``, ``missing_seconds``, ``sound_only_seconds`` and
    ``dead_tail_seconds`` are the day's own four accounting terms: what it keeps,
    what healing dropped, the recorded sound-only extension the day-file policy
    intentionally leaves out, and the ends where the recorder stopped. A dead
    tail is never Missing Time — nothing after that moment ever existed — so it
    is carried, not dropped.

    ``source_time_problem`` is non-empty when a healthy contributing Clip could
    not have its source time verified; D7 then fails with that explanation.

    ``read_name`` is the name the file was read under, and ``readable`` says
    whether that read produced a picture at all.

    ``merged`` says the day's picture was written through the day's own
    conversion, so its picture length is exactly its count over 30 and the length
    check applies. A single-Clip day whose picture was copied keeps that Clip's
    own frame rate and its own picture length instead, so only the sound rule
    bounds it.
    """

    pictures: int
    file_seconds: float
    picture_end_seconds: float
    pieces: Tuple["PieceVerdict", ...] = ()
    groups_joined: int = 1
    recorded_seconds: float = 0.0
    kept_seconds: float = 0.0
    missing_seconds: float = 0.0
    dead_tail_seconds: float = 0.0
    read_name: str = ""
    final_name: str = ""
    readable: bool = True
    merged: bool = True
    # The day's one box, when the caller knows it. D8 compares the file's own
    # measured frame with it; ``None`` means no shape question is asked of this
    # file — a day file with no picture is exempt, and the stray-day proof is
    # deliberately not extended with the new questions.
    day_box: Optional["clip_normalizer.PictureShape"] = None
    frame: Optional["clip_normalizer.PictureShape"] = None
    codec: str = ""
    sound_only_seconds: float = 0.0
    source_time_problem: str = ""
    # Proved picture-count rounding between a healthy source timeline and the
    # day's 30-a-second conversion; D7 adds this to its per-piece allowance.
    rounding_slack_seconds: object = Fraction(0)
    # What the file's own sound was measured as; presentation offsets come from
    # the shared PresentationFields base.
    sound: str = SOUND_KEPT
    # The file's own decoded picture count when the caller knew it, kept apart
    # from the converted count above so exact proof can reconcile both.
    native_pictures: int = 0
    # Exact presented endpoints when exact proof was required for this file.
    exact: Optional["ExactEndpoints"] = None

    @property
    def picture_seconds(self) -> float:
        """Return the length of the day's pictures: their count divided by 30."""
        return self.pictures / FRAME_RATE

    @property
    def _picture_stream_seconds(self) -> float:
        if self.merged:
            return self.picture_seconds
        return self.picture_end_seconds

    @property
    def _sound_stream_seconds(self) -> float:
        return self.file_seconds


@dataclass(frozen=True)
class PieceVerdict:
    """One piece a day was built from: the count it contributes, and its verdict.

    ``passed`` is the piece's own check result, carried rather than re-judged: a
    day inherits the verdicts of what went into it (D1), it does not decide them
    again.
    """

    pictures: int
    passed: bool = True


# Tiny representation dust for exact probe decimals (one microsecond), never a
# display or acceptance tolerance. The existing acceptance bands stay in their
# own constants and are not widened by this value.
SOURCE_TIME_SLOP = Fraction(1, 1_000_000)


class SourceTimingRefusal(Enum):
    """Typed reasons a source-time proof could not be built."""

    HEADER_INCOMPLETE = auto()
    CONTAINER_DECLARATION_MISSING = auto()
    CONTAINER_ORIGIN_MISSING = auto()
    DECLARED_SPAN_MISSING = auto()
    PICTURE_STREAM_MISSING = auto()
    PICTURE_TIME_BASE_INVALID = auto()
    PICTURE_TIMING_MALFORMED = auto()
    PICTURE_TIMING_EMPTY = auto()
    PICTURE_INTERVAL_GAP = auto()
    PICTURE_INTERVAL_OVERLAP = auto()
    PICTURE_INTERVAL_NOT_TILING = auto()
    PICTURE_BEFORE_DECLARED_SPAN = auto()
    PICTURE_OUTSIDE_DECLARED_SPAN = auto()
    SOUND_TIME_BASE_INVALID = auto()
    SOUND_TIMING_MALFORMED = auto()
    SOUND_TIMING_EMPTY = auto()
    SOUND_INTERVAL_GAP = auto()
    SOUND_INTERVAL_OVERLAP = auto()
    SOUND_INTERVAL_NOT_TILING = auto()
    SOUND_OUTSIDE_DECLARED_SPAN = auto()
    SOUND_RUNS_PAST_DECLARED_SPAN = auto()
    SOUND_BEFORE_CONTAINER_ORIGIN = auto()
    NO_POSITIVE_SPAN = auto()


PRESENTATION_PROOF_PICTURE_REFUSALS = frozenset(
    {
        SourceTimingRefusal.PICTURE_INTERVAL_GAP,
        SourceTimingRefusal.PICTURE_INTERVAL_OVERLAP,
        SourceTimingRefusal.PICTURE_INTERVAL_NOT_TILING,
    }
)


@dataclass(frozen=True)
class SourceTiming:
    """Exact source-time facts for one healthy original Clip.

    ``declared`` is the container's declared recording span; ``picture_start``
    and ``picture_end`` are the first picture start and the last presented
    picture's end (its display timestamp plus its own duration) on the same
    source clock. ``sound_only`` is the recorded sound continuing after the last
    picture within the declared span, which the day-file sound policy leaves out;
    ``dead_tail`` is the declared interval after both the last picture and the
    last sound, which is where the recorder stopped. Both are kept apart from the
    pictures the day keeps and from healing's Missing Time.

    ``usable`` is False when the declaration or presentation timing is missing or
    contradictory; ``problem`` then says why in plain words.
    """

    usable: bool = False
    problem: str = ""
    refusal: Optional[SourceTimingRefusal] = None
    declared: Optional[Fraction] = None
    container_start: Optional[Fraction] = None
    container_end: Optional[Fraction] = None
    picture_start: Optional[Fraction] = None
    picture_end: Optional[Fraction] = None
    picture_total: Optional[Fraction] = None
    picture_count: int = 0
    video_start: Optional[Fraction] = None
    video_duration: Optional[Fraction] = None
    sound_start: Optional[Fraction] = None
    sound_end: Optional[Fraction] = None
    sound_only: Fraction = Fraction(0)
    dead_tail: Fraction = Fraction(0)

    @property
    def may_use_presentation_proof(self) -> bool:
        """True only for a picture-interval refusal the MP4 reader may examine."""
        return self.refusal in PRESENTATION_PROOF_PICTURE_REFUSALS

    @property
    def picture_span(self) -> Fraction:
        """Return the native picture interval from first start to last end."""
        if self.picture_start is None or self.picture_end is None:
            return Fraction(0)
        return self.picture_end - self.picture_start

    @property
    def declared_seconds(self) -> float:
        return float(self.declared or 0)

    @property
    def picture_seconds(self) -> float:
        return float(self.picture_span)

    @property
    def sound_only_seconds(self) -> float:
        return float(self.sound_only)

    @property
    def dead_tail_seconds(self) -> float:
        return float(self.dead_tail)


def build_source_timing(
    header,
    packets,
    audio_packets=None,
    *,
    allow_missing_declaration: bool = False,
    allow_empty_sound_packets: bool = False,
    allow_small_picture_glitch: bool = False,
    allow_picture_tiling_edits: bool = False,
) -> SourceTiming:
    """Build exact source-time terms from ffprobe header and packet facts.

    The whole calculation uses Fractions on the common source clock. Sound
    presentation is measured from *audio_packets* on the header's audio time
    base; when the header names an audio stream, missing or unusable sound
    packets make the timing unavailable rather than falling back to the header's
    rounded stream duration. Material contradictions (a gap or overlap between
    intervals, or intervals that cannot be put on the declared container's
    clock) make the timing unusable rather than turning a missing fact into
    measured zero.

    *allow_missing_declaration* is the Android segmented-MP4 path: a file whose
    header carries no duration is not called lost or empty on that fact alone.
    Its span is taken from the exact picture/sound packet evidence instead,
    while malformed or missing packet evidence still makes the timing unusable.
    The Windows default stays strict and refuses the missing declaration.
    """
    if getattr(header, "unsafe", False) or getattr(header, "truncated", False) or getattr(header, "malformed", False):
        return SourceTiming(refusal=SourceTimingRefusal.HEADER_INCOMPLETE, problem="the source header report was incomplete or malformed")
    if not getattr(header, "format_seen", False):
        return SourceTiming(refusal=SourceTimingRefusal.CONTAINER_DECLARATION_MISSING, problem="the container declaration was missing")
    container_start = getattr(header, "container_start", None)
    if container_start is None:
        return SourceTiming(refusal=SourceTimingRefusal.CONTAINER_ORIGIN_MISSING, problem="the container origin was missing")
    declared = getattr(header, "container_duration", None)
    missing_declaration = declared is None or declared <= 0
    if missing_declaration and not allow_missing_declaration:
        return SourceTiming(refusal=SourceTimingRefusal.DECLARED_SPAN_MISSING, problem="the declared recording span was missing or not positive")
    if not getattr(header, "video_seen", False):
        return SourceTiming(refusal=SourceTimingRefusal.PICTURE_STREAM_MISSING, problem="the picture stream timing was missing")
    time_base = getattr(header, "video_time_base", None)
    if time_base is None or time_base <= 0:
        return SourceTiming(refusal=SourceTimingRefusal.PICTURE_TIME_BASE_INVALID, problem="the picture stream time base was missing or invalid")
    if (
        getattr(packets, "unsafe", False)
        or getattr(packets, "truncated", False)
        or getattr(packets, "malformed", False)
    ):
        return SourceTiming(refusal=SourceTimingRefusal.PICTURE_TIMING_MALFORMED, problem="the picture presentation timing was incomplete or malformed")
    if (
        not getattr(packets, "seen", False)
        or getattr(packets, "count", 0) <= 0
        or getattr(packets, "min_start_ticks", None) is None
        or getattr(packets, "max_end_ticks", None) is None
        or getattr(packets, "total_duration_ticks", None) is None
    ):
        return SourceTiming(refusal=SourceTimingRefusal.PICTURE_TIMING_EMPTY, problem="the picture presentation timing held no pictures")

    picture_start = Fraction(packets.min_start_ticks) * time_base
    picture_end = Fraction(packets.max_end_ticks) * time_base
    picture_total = Fraction(packets.total_duration_ticks) * time_base
    gap = Fraction(getattr(packets, "gap_ticks", 0)) * time_base
    overlap = Fraction(getattr(packets, "overlap_ticks", 0)) * time_base
    if not allow_picture_tiling_edits:
        if gap > SOURCE_TIME_SLOP:
            return SourceTiming(refusal=SourceTimingRefusal.PICTURE_INTERVAL_GAP, problem="the picture intervals have an unexplained gap between them")
        if overlap > SOURCE_TIME_SLOP:
            return SourceTiming(refusal=SourceTimingRefusal.PICTURE_INTERVAL_OVERLAP, problem="the picture intervals overlap each other without explanation")
        if getattr(packets, "non_tiling", False):
            mismatch_ticks = getattr(packets, "tiling_mismatch_ticks", None)
            small_glitch = (
                allow_small_picture_glitch
                and mismatch_ticks is not None
                and int(mismatch_ticks) > 0
                and Fraction(int(mismatch_ticks)) * time_base
                <= PICTURE_TIME_TOLERANCE_SECONDS
            )
            if not small_glitch:
                return SourceTiming(
                    refusal=SourceTimingRefusal.PICTURE_INTERVAL_NOT_TILING,
                    problem=(
                        "the picture intervals have a gap or overlap that does not tile "
                        "together"
                    ),
                )

    container_end = None if missing_declaration else container_start + declared
    if picture_start < container_start - SOURCE_TIME_SLOP:
        return SourceTiming(refusal=SourceTimingRefusal.PICTURE_BEFORE_DECLARED_SPAN, problem="the picture timing starts before the container's declared span")
    if (
        container_end is not None
        and picture_start > container_start + SOURCE_TIME_SLOP
        and picture_end > container_end + SOURCE_TIME_SLOP
    ):
        return SourceTiming(refusal=SourceTimingRefusal.PICTURE_OUTSIDE_DECLARED_SPAN, problem="the picture timing does not line up with the container's declared span")

    sound_start: Optional[Fraction] = None
    sound_end: Optional[Fraction] = None
    sound_only = Fraction(0)
    dead_tail = Fraction(0)
    audio_timed = False
    if getattr(header, "audio_seen", False):
        audio_time_base = getattr(header, "audio_time_base", None)
        if audio_time_base is None or audio_time_base <= 0:
            return SourceTiming(refusal=SourceTimingRefusal.SOUND_TIME_BASE_INVALID, problem="the sound stream time base was missing or invalid")
        if (
            audio_packets is None
            or getattr(audio_packets, "unsafe", False)
            or getattr(audio_packets, "truncated", False)
            or getattr(audio_packets, "malformed", False)
        ):
            return SourceTiming(refusal=SourceTimingRefusal.SOUND_TIMING_MALFORMED, problem="the sound packet timing was missing or incomplete")
        sound_count = getattr(audio_packets, "count", 0) or 0
        if not getattr(audio_packets, "seen", False) or sound_count <= 0:
            if not allow_empty_sound_packets:
                return SourceTiming(refusal=SourceTimingRefusal.SOUND_TIMING_EMPTY, problem="the sound packet timing held no packets")
        elif (
            getattr(audio_packets, "min_start_ticks", None) is None
            or getattr(audio_packets, "max_end_ticks", None) is None
        ):
            return SourceTiming(refusal=SourceTimingRefusal.SOUND_TIMING_EMPTY, problem="the sound packet timing held no packets")
        else:
            audio_timed = True
    if audio_timed:
        sound_gap = Fraction(getattr(audio_packets, "gap_ticks", 0)) * audio_time_base
        sound_overlap = (
            Fraction(getattr(audio_packets, "overlap_ticks", 0)) * audio_time_base
        )
        if sound_gap > SOURCE_TIME_SLOP:
            return SourceTiming(refusal=SourceTimingRefusal.SOUND_INTERVAL_GAP, problem="the sound packet timing has an unexplained gap between its packets")
        if sound_overlap > SOURCE_TIME_SLOP:
            return SourceTiming(refusal=SourceTimingRefusal.SOUND_INTERVAL_OVERLAP, problem="the sound packet intervals overlap each other without explanation")
        if getattr(audio_packets, "non_tiling", False):
            return SourceTiming(
                refusal=SourceTimingRefusal.SOUND_INTERVAL_NOT_TILING,
                problem=(
                    "the sound packet timing has a gap or overlap that does not "
                    "tile together"
                ),
            )
        sound_start = Fraction(audio_packets.min_start_ticks) * audio_time_base
        sound_end = Fraction(audio_packets.max_end_ticks) * audio_time_base
        if container_end is not None:
            if (
                sound_end < container_start - SOURCE_TIME_SLOP
                or sound_start > container_end + SOURCE_TIME_SLOP
            ):
                return SourceTiming(refusal=SourceTimingRefusal.SOUND_OUTSIDE_DECLARED_SPAN, problem="the sound timing does not line up with the container's declared span")
            if (
                picture_end <= container_end + SOURCE_TIME_SLOP
                and sound_end
                > container_end + SOUND_FRAME_SECONDS + SOURCE_TIME_SLOP
            ):
                return SourceTiming(
                    refusal=SourceTimingRefusal.SOUND_RUNS_PAST_DECLARED_SPAN,
                    problem=(
                        "the sound timing runs past the container's declared span "
                        "while the picture ends inside it"
                    ),
                )
            if sound_end > picture_end and sound_start < container_end:
                low = max(picture_end, sound_start, container_start)
                high = min(sound_end, container_end)
                if high > low:
                    sound_only = high - low
        elif sound_end < container_start - SOURCE_TIME_SLOP:
            return SourceTiming(refusal=SourceTimingRefusal.SOUND_BEFORE_CONTAINER_ORIGIN, problem="the sound timing starts before the container origin")
        after_media = max(picture_end, sound_end)
    else:
        after_media = picture_end

    if container_end is None:
        if after_media <= container_start:
            return SourceTiming(refusal=SourceTimingRefusal.NO_POSITIVE_SPAN, problem="the packet evidence held no positive recording span")
        container_end = after_media
        declared = container_end - container_start
    if picture_end < container_end:
        tail_start = max(after_media, container_start)
        if container_end > tail_start:
            dead_tail = container_end - tail_start
    if sound_only <= SOURCE_TIME_SLOP:
        sound_only = Fraction(0)
    if dead_tail <= SOURCE_TIME_SLOP:
        dead_tail = Fraction(0)

    return SourceTiming(
        usable=True,
        declared=declared,
        container_start=container_start,
        container_end=container_end,
        picture_start=picture_start,
        picture_end=picture_end,
        picture_total=picture_total,
        picture_count=int(getattr(packets, "count", 0)),
        video_start=getattr(header, "video_start", None),
        video_duration=getattr(header, "video_duration", None),
        sound_start=sound_start,
        sound_end=sound_end,
        sound_only=sound_only,
        dead_tail=dead_tail,
    )


# ---------------------------------------------------------------------------
# Exact presented endpoints for one artifact
# ---------------------------------------------------------------------------
# The ordinary sound check compares decoded progress ends shifted by stream
# starts. That is fast and stays the ordinary path. When it refuses F4 or single
# D4, the exact reader below proves both ends from the presented packet intervals
# of the same selected streams, on the movie timeline after container clipping.
# It retains integer ticks and exact Fractions, applies edit/discard/priming
# evidence once, reconciles it with the decode that produced the count, and
# refuses missing or contradictory facts.

EXACT_ROUTE_NATIVE = "native"
EXACT_ROUTE_RETIMED = "retimed"
EXACT_ROUTE_JOINED = "joined"
EXACT_ROUTES = (EXACT_ROUTE_NATIVE, EXACT_ROUTE_RETIMED, EXACT_ROUTE_JOINED)
SOUND_FRAME_EXACT = Fraction(1024, 48000)


@dataclass(frozen=True)
class ExactProofContext:
    """All optional proof inputs for one exact endpoint read.

    Bundling these together keeps the route, the decoded reconciliation facts
    and the admitted input's independent counts/coverage from travelling as a
    seven-field data clump through every exact read.
    """

    route: str = EXACT_ROUTE_NATIVE
    decoded_picture_count: Optional[int] = None
    decoded_picture_seconds: object = None
    decoded_sound_seconds: object = None
    accepted_picture_count: Optional[int] = None
    original_native_count: Optional[int] = None
    original_converted_count: Optional[int] = None
    original_coverage_seconds: object = None
    sound_kept: bool = True


@dataclass(frozen=True)
class AdmittedExactBasis:
    """The admitted input's independent picture facts for adopted proof."""

    native_count: Optional[int] = None
    converted_count: Optional[int] = None
    converted_count_proved: bool = False
    coverage_seconds: object = None


@dataclass(frozen=True)
class ExactEndpoints:
    """Exact presented endpoints of one artifact's selected picture and sound.

    The endpoints are exclusive ends on the movie's one common clock, kept as
    exact Fractions (nonzero or negative origins are preserved once). ``route`` says which picture basis was
    proved: native picture intervals, a 30-a-second re-timed copy grid, or a
    joined file's own grid. ``available`` is False whenever any required fact
    was missing, clipped beyond the documented allowance, or contradicted the
    decode; ``problem`` says which fact in plain words.
    """

    available: bool = False
    problem: str = ""
    route: str = EXACT_ROUTE_NATIVE
    picture_start: Optional[Fraction] = None
    picture_end: Optional[Fraction] = None
    sound_start: Optional[Fraction] = None
    sound_end: Optional[Fraction] = None
    picture_count: int = 0
    picture_time_base: Optional[Fraction] = None
    sound_time_base: Optional[Fraction] = None
    sound_samples: Optional[Fraction] = None

    @property
    def usable(self) -> bool:
        return self.available

    @property
    def difference_microseconds(self) -> Optional[int]:
        """Return ``round((sound end - picture end) * 1e6)`` once, ties even."""
        if self.sound_end is None or self.picture_end is None:
            return None
        return int(round((self.sound_end - self.picture_end) * MICROSECONDS))


def _exact_unavailable(route: str, problem: str) -> ExactEndpoints:
    return ExactEndpoints(available=False, problem=problem, route=route)


def _exact_seconds(value) -> Optional[Fraction]:
    if value is None:
        return None
    if isinstance(value, Fraction):
        return value
    try:
        return Fraction(str(value))
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def _exact_tick_tolerance(time_base: Fraction) -> Fraction:
    return max(SOURCE_TIME_SLOP, time_base)


def _exact_stream_bounds(
    *,
    what: str,
    raw_start: Fraction,
    raw_end: Fraction,
    header_start: Optional[Fraction],
    header_duration: Optional[Fraction],
    container_start: Fraction,
    container_end: Fraction,
    time_base: Fraction,
    pre_roll: Fraction,
) -> Tuple[Optional[Fraction], Optional[Fraction], str]:
    """Clip one stream's presented interval onto the movie timeline.

    Packet timestamps already carry the container's edit/discard decision: a
    discarded packet is excluded by the reducer, and a negative priming packet
    is clipped by the movie's own origin. The header's stream origin and
    duration must agree with the presented intervals, allowing only one codec
    pre-roll/final-frame bound and the stream's own tick quantization.
    """
    tolerance = _exact_tick_tolerance(time_base)
    if header_start is None:
        return None, None, f"the {what} stream's presentation origin was missing"
    if header_duration is None or header_duration <= 0:
        return None, None, f"the {what} stream's final duration was missing or not positive"
    if abs(raw_start - header_start) > pre_roll:
        return (
            None,
            None,
            f"the {what} packets start outside their declared presentation origin by more than one codec frame",
        )
    header_end = header_start + header_duration
    if raw_end < header_end - pre_roll:
        return (
            None,
            None,
            f"the {what} packets end before their declared final duration",
        )
    if raw_end > header_end + pre_roll:
        return (
            None,
            None,
            f"the {what} packets run past their declared final duration by more than one codec frame",
        )
    if raw_end > container_end + pre_roll:
        return (
            None,
            None,
            f"the {what} packets run past the movie's final duration by more than one codec frame",
        )
    if raw_start < container_start - pre_roll:
        return (
            None,
            None,
            f"the {what} packets start before the movie origin by more than one codec frame",
        )
    start = max(raw_start, container_start)
    # The presented packet intervals establish the endpoint. The header's final
    # duration is only an independent agreement check above; it must never
    # shorten or clamp a real presented end onto an accepted band edge.
    end = raw_end
    if end <= start:
        return None, None, f"the {what} stream holds no positive presented interval"
    return start, end, ""


def _grid_problem(
    packets,
    time_base: Fraction,
    accepted_count: int,
    *,
    rate: Fraction = Fraction(FRAME_RATE),
) -> str:
    """Return why presented picture intervals do not tile the rate grid."""
    if accepted_count <= 0:
        return "the accepted picture count was missing or not positive"
    if packets.count > accepted_count:
        return (
            f"the presented picture intervals are {packets.count} where the "
            f"accepted picture count is {accepted_count}"
        )
    if (
        packets.min_duration_ticks is None
        or packets.max_duration_ticks is None
        or packets.max_end_duration_ticks is None
        or packets.min_start_ticks is None
        or packets.max_end_ticks is None
    ):
        return "the picture intervals held no usable frame duration"
    period_ticks = Fraction(1, 1) / rate / time_base

    def whole_periods(value: int) -> bool:
        if value <= 0:
            return False
        count = round(Fraction(value) / period_ticks)
        return count >= 1 and abs(Fraction(value) - count * period_ticks) <= 1

    if (
        not whole_periods(packets.min_duration_ticks)
        or not whole_periods(packets.max_duration_ticks)
        or not whole_periods(packets.max_end_duration_ticks)
    ):
        return (
            "the presented picture intervals are not whole picture periods on "
            "the day's frame grid"
        )
    if packets.count == accepted_count and getattr(packets, "non_tiling", False):
        return (
            "the picture intervals have a gap or overlap that does not tile "
            "together"
        )
    span_ticks = packets.max_end_ticks - packets.min_start_ticks
    if abs(Fraction(span_ticks) - accepted_count * period_ticks) > 1:
        return (
            "the presented picture grid span does not match the accepted "
            "picture count beyond one time-base tick"
        )
    if packets.count != accepted_count:
        total = getattr(packets, "total_duration_ticks", None)
        if total is None or abs(Fraction(total) - Fraction(span_ticks)) > 1:
            return (
                f"the presented picture intervals are {packets.count} where the "
                f"accepted picture count is {accepted_count}, and their duration "
                "does not cover the accepted span"
            )
    return ""


def build_exact_endpoints(
    header,
    video_packets,
    audio_packets,
    *,
    context: Optional[ExactProofContext] = None,
) -> ExactEndpoints:
    """Build exact presented endpoints from bounded probe facts.

    This is the pure half of exact proof. The adapter ``read_exact_endpoints``
    runs the existing bounded header and selected-stream packet probes; this
    function validates them, clips both streams onto one movie timeline, checks
    the route's picture basis and reconciles the result with the decode facts.
    """
    ctx = context or ExactProofContext()
    route = ctx.route
    if route not in EXACT_ROUTES:
        return _exact_unavailable(
            route, f"the exact picture route '{route}' was unknown"
        )
    decoded_picture_count = ctx.decoded_picture_count
    decoded_picture_seconds = ctx.decoded_picture_seconds
    decoded_sound_seconds = ctx.decoded_sound_seconds
    accepted_picture_count = ctx.accepted_picture_count
    original_native_count = ctx.original_native_count
    original_converted_count = ctx.original_converted_count
    original_coverage_seconds = ctx.original_coverage_seconds
    sound_kept = ctx.sound_kept
    if (
        getattr(header, "unsafe", False)
        or getattr(header, "truncated", False)
        or getattr(header, "malformed", False)
    ):
        return _exact_unavailable(
            route, "the exact presentation header report was incomplete or malformed"
        )
    if sound_kept:
        if not getattr(header, "audio_seen", False):
            return _exact_unavailable(
                route, "the sound stream's exact presentation timing was missing"
            )
        if audio_packets is None:
            return _exact_unavailable(
                route, "the sound packet timing was missing"
            )
    timing = build_source_timing(
        header,
        video_packets,
        audio_packets,
        allow_picture_tiling_edits=bool(
            decoded_picture_count is not None
            and decoded_picture_seconds is not None
        ),
    )
    if not timing.usable:
        return _exact_unavailable(route, timing.problem or "the exact timing was unavailable")
    container_start = timing.container_start
    container_end = timing.container_end
    if container_start is None or container_end is None:
        return _exact_unavailable(route, "the movie's final duration or origin was missing")
    video_tb = getattr(header, "video_time_base", None)
    if video_tb is None or video_tb <= 0:
        return _exact_unavailable(route, "the picture stream time base was missing or invalid")
    if (
        getattr(video_packets, "min_start_ticks", None) is None
        or getattr(video_packets, "max_end_ticks", None) is None
    ):
        return _exact_unavailable(route, "the picture packet timing held no presented intervals")
    picture_start, picture_end, problem = _exact_stream_bounds(
        what="picture",
        raw_start=Fraction(video_packets.min_start_ticks) * video_tb,
        raw_end=Fraction(video_packets.max_end_ticks) * video_tb,
        header_start=getattr(header, "video_start", None),
        header_duration=getattr(header, "video_duration", None),
        container_start=container_start,
        container_end=container_end,
        time_base=video_tb,
        pre_roll=Fraction(1, FRAME_RATE),
    )
    if problem:
        return _exact_unavailable(route, problem)

    sound_start = sound_end = None
    sound_tb = None
    sound_samples = None
    if sound_kept:
        sound_tb = getattr(header, "audio_time_base", None)
        if sound_tb is None or sound_tb <= 0:
            return _exact_unavailable(
                route, "the sound stream time base was missing or invalid"
            )
        if (
            getattr(audio_packets, "min_start_ticks", None) is None
            or getattr(audio_packets, "max_end_ticks", None) is None
        ):
            return _exact_unavailable(route, "the sound packet timing held no presented intervals")
        sound_start, sound_end, problem = _exact_stream_bounds(
            what="sound",
            raw_start=Fraction(audio_packets.min_start_ticks) * sound_tb,
            raw_end=Fraction(audio_packets.max_end_ticks) * sound_tb,
            header_start=getattr(header, "audio_start", None),
            header_duration=getattr(header, "audio_duration", None),
            container_start=container_start,
            container_end=container_end,
            time_base=sound_tb,
            pre_roll=SOUND_FRAME_EXACT,
        )
        if problem:
            return _exact_unavailable(route, problem)
        sample_rate = getattr(header, "audio_sample_rate", None)
        if sample_rate is not None and sample_rate > 0:
            sound_samples = (sound_end - sound_start) * sample_rate

    if decoded_picture_count is not None and decoded_picture_count != video_packets.count:
        return _exact_unavailable(
            route,
            f"the decoded picture count {decoded_picture_count} does not match "
            f"the {video_packets.count} presented picture intervals",
        )
    picture_span = picture_end - picture_start
    if decoded_picture_seconds is not None:
        decoded_span = _exact_seconds(decoded_picture_seconds)
        picture_tolerance = _exact_tick_tolerance(video_tb)
        # The decoder's progress end can count one whole picture period past
        # the stream-relative span: a concatenated container can shift the
        # first presented picture off zero, and a native Clip with a nonzero
        # edit-list start reports the same one-period progress end even though
        # its frame count and exact packet intervals agree. Allow only that
        # deterministic one-period count (or the exact span itself), never an
        # arbitrary in-between drift.
        last_period_ticks = getattr(
            video_packets, "max_end_duration_ticks", None
        )
        if last_period_ticks is not None and last_period_ticks > 0:
            last_period = Fraction(last_period_ticks) * video_tb
        else:
            last_period = Fraction(1, int(FRAME_RATE))
        if decoded_span is None:
            return _exact_unavailable(
                route,
                "the decoded picture end does not match the exact presented picture intervals",
            )
        difference = decoded_span - picture_span
        exact_span = abs(difference) <= picture_tolerance
        one_period_extra = abs(difference - last_period) <= picture_tolerance
        grid_period = Fraction(1, int(FRAME_RATE))
        grid_steps = -(
            -(picture_end / grid_period).numerator
            // (picture_end / grid_period).denominator
        )
        grid_end = grid_steps * grid_period
        rounded_grid_end = abs(decoded_span - grid_end) <= picture_tolerance
        if not (exact_span or one_period_extra or rounded_grid_end):
            return _exact_unavailable(
                route,
                "the decoded picture end does not match the exact presented picture intervals",
            )
    if sound_kept and decoded_sound_seconds is not None:
        decoded_sound = _exact_seconds(decoded_sound_seconds)
        sound_span = sound_end - sound_start
        tolerance = _exact_tick_tolerance(sound_tb)
        if decoded_sound is None or decoded_sound < sound_span - tolerance:
            return _exact_unavailable(
                route,
                "the decoded sound coverage does not match the exact presented sound intervals",
            )
        excess = decoded_sound - sound_span
        if excess > tolerance:
            # A container can trim the last decoded sound frame to a shorter
            # presented packet duration. The decoder still reports the whole
            # frame, so allow only that deterministically accounted tail, and
            # only at the movie's clipped end.
            last_trim = Fraction(0)
            if (
                getattr(audio_packets, "max_duration_ticks", None) is not None
                and getattr(audio_packets, "max_end_duration_ticks", None) is not None
                and audio_packets.max_duration_ticks > audio_packets.max_end_duration_ticks
            ):
                last_trim = Fraction(
                    audio_packets.max_duration_ticks
                    - audio_packets.max_end_duration_ticks
                ) * sound_tb
            padding_allowance = min(SOUND_FRAME_EXACT, last_trim)
            if excess > padding_allowance + tolerance:
                return _exact_unavailable(
                    route,
                    "the decoded sound coverage does not match the exact presented sound intervals",
                )

    if route == EXACT_ROUTE_NATIVE and accepted_picture_count is not None:
        if accepted_picture_count <= 0 or video_packets.count != accepted_picture_count:
            return _exact_unavailable(
                route,
                f"the presented picture intervals are {video_packets.count} where "
                f"the accepted native picture count is {accepted_picture_count}",
            )
    if route in (EXACT_ROUTE_RETIMED, EXACT_ROUTE_JOINED):
        if accepted_picture_count is None:
            accepted_picture_count = video_packets.count if route == EXACT_ROUTE_JOINED else None
        if route == EXACT_ROUTE_RETIMED:
            if (
                original_native_count is None
                or original_native_count <= 0
                or original_converted_count is None
                or original_converted_count <= 0
            ):
                return _exact_unavailable(
                    route,
                    "the admitted input's independent native and converted picture counts were unavailable",
                )
            if accepted_picture_count is None or accepted_picture_count <= 0:
                return _exact_unavailable(
                    route, "the accepted re-timed copy picture count was unavailable"
                )
            low, high = sorted((original_native_count, original_converted_count))
            tolerance = (
                RETIMED_PICTURE_TOLERANCE
                if original_native_count != original_converted_count
                else 0
            )
            if not (
                low - tolerance
                <= accepted_picture_count
                <= high + tolerance
            ):
                return _exact_unavailable(
                    route,
                    f"the accepted {accepted_picture_count} pictures are not explained "
                    f"by the admitted input's {original_converted_count} converted and "
                    f"{original_native_count} native pictures",
                )
            coverage = _exact_seconds(original_coverage_seconds)
            converted_span = Fraction(original_converted_count, FRAME_RATE)
            native_span = Fraction(original_native_count, FRAME_RATE)
            coverage_tolerance = (
                _exact_seconds(PICTURE_TIME_TOLERANCE_SECONDS)
                + Fraction(1, 1_000_000)
            )
            if (
                coverage is None
                or coverage <= 0
                or (
                    abs(converted_span - coverage) > coverage_tolerance
                    and abs(native_span - coverage) > coverage_tolerance
                )
            ):
                return _exact_unavailable(
                    route,
                    "the admitted input's converted picture coverage was unavailable or contradicted its recorded span",
                )
        problem = _grid_problem(
            video_packets,
            video_tb,
            accepted_picture_count if accepted_picture_count is not None else 0,
        )
        if problem:
            return _exact_unavailable(route, problem)

    return ExactEndpoints(
        available=True,
        route=route,
        picture_start=picture_start,
        picture_end=picture_end,
        sound_start=sound_start,
        sound_end=sound_end,
        picture_count=int(video_packets.count),
        picture_time_base=video_tb,
        sound_time_base=sound_tb,
        sound_samples=sound_samples,
    )


def read_exact_endpoints(
    tool_path: str,
    path: str,
    runner: Optional[Callable] = None,
    *,
    context: Optional[ExactProofContext] = None,
) -> ExactEndpoints:
    """Read one artifact's exact endpoints from bounded selected-stream probes."""
    ctx = context or ExactProofContext()
    route = ctx.route
    sound_kept = ctx.sound_kept
    run = runner or cleanup_engine.run_bounded_cleanup_command
    try:
        header_outcome = run(cleanup_engine.build_source_header_command(tool_path, path))
        status = cleanup_engine.outcome_return_code(header_outcome)
        if status != 0:
            return _exact_unavailable(
                route,
                f"the exact presentation header read failed (status {status})",
            )
        header = cleanup_engine.source_header_from_outcome(header_outcome)
        if (
            getattr(header, "unsafe", False)
            or getattr(header, "truncated", False)
            or getattr(header, "malformed", False)
        ):
            return _exact_unavailable(
                route, "the exact presentation header report was incomplete or malformed"
            )
        if sound_kept and not getattr(header, "audio_seen", False):
            return _exact_unavailable(
                route, "the sound stream's exact presentation timing was missing"
            )
        video_outcome = run(cleanup_engine.build_source_packets_command(tool_path, path))
        video_status = cleanup_engine.outcome_return_code(video_outcome)
        if video_status != 0:
            return _exact_unavailable(
                route,
                f"the exact picture packet read failed (status {video_status})",
            )
        video_packets = cleanup_engine.source_packets_from_outcome(video_outcome)
        audio_packets = None
        if getattr(header, "audio_seen", False):
            audio_outcome = run(cleanup_engine.build_source_audio_packets_command(tool_path, path))
            audio_status = cleanup_engine.outcome_return_code(audio_outcome)
            if audio_status != 0:
                return _exact_unavailable(
                    route,
                    f"the exact sound packet read failed (status {audio_status})",
                )
            audio_packets = cleanup_engine.source_packets_from_outcome(audio_outcome)
    except (tool_watchdog.ToolWentSilent, cleanup_engine.MachineToolFault):
        raise
    except Exception as error:
        return _exact_unavailable(
            route,
            "the exact presentation timing could not be read "
            f"({str(error).splitlines()[0] if str(error) else type(error).__name__})",
        )
    return build_exact_endpoints(
        header,
        video_packets,
        audio_packets,
        context=ctx,
    )


def read_exact_for_copy(
    tool_path: str,
    copy_path: str,
    measured: "CopyMeasurement",
    runner: Optional[Callable] = None,
) -> ExactEndpoints:
    """Read exact endpoints with the route and count context of a Fixed Copy."""
    copy = measured.copy
    route = EXACT_ROUTE_RETIMED if measured.encoded_again else EXACT_ROUTE_NATIVE
    decoded_count = copy.own_pictures if copy.own_pictures is not None else copy.pictures
    accepted = None
    original_native = None
    original_converted = None
    original_coverage = None
    if route == EXACT_ROUTE_RETIMED:
        original = measured.original
        if copy.picture_count_proved and copy.own_pictures is not None:
            accepted = copy.pictures
        if (
            original is not None
            and original.picture_count_proved
            and original.own_pictures is not None
        ):
            original_native = original.native_pictures
            original_converted = original.pictures
            original_coverage = original.recording_seconds
    context = ExactProofContext(
        route=route,
        decoded_picture_count=decoded_count if decoded_count else None,
        decoded_picture_seconds=copy.recording_seconds,
        decoded_sound_seconds=(
            copy.sound_seconds if copy.sound == SOUND_KEPT else None
        ),
        accepted_picture_count=accepted,
        original_native_count=original_native,
        original_converted_count=original_converted,
        original_coverage_seconds=original_coverage,
        sound_kept=copy.sound == SOUND_KEPT,
    )
    return read_exact_endpoints(tool_path, copy_path, runner, context=context)


def attach_exact_copy(
    measured: "CopyMeasurement", exact: ExactEndpoints
) -> "CopyMeasurement":
    """Return the copy measurement with its exact proof attached to the copy."""
    return replace(measured, copy=replace(measured.copy, exact=exact))


def read_exact_for_day(
    tool_path: str,
    path: str,
    measured: "DayMeasurement",
    runner: Optional[Callable] = None,
    *,
    route: Optional[str] = None,
    admitted: Optional[AdmittedExactBasis] = None,
) -> ExactEndpoints:
    """Read exact endpoints with the route and count context of a day file."""
    native = measured.native_pictures if measured.native_pictures > 0 else None
    sound_kept = measured.sound == SOUND_KEPT
    decoded_sound = measured.file_seconds if sound_kept else None
    decoded_seconds = measured.picture_end_seconds
    chosen_route = route or (
        EXACT_ROUTE_JOINED if measured.merged else EXACT_ROUTE_NATIVE
    )
    if chosen_route != EXACT_ROUTE_NATIVE or admitted is None:
        accepted = None
        if chosen_route in (EXACT_ROUTE_JOINED, EXACT_ROUTE_RETIMED):
            accepted = measured.pictures
        context = ExactProofContext(
            route=chosen_route,
            decoded_picture_count=native,
            decoded_picture_seconds=decoded_seconds,
            decoded_sound_seconds=decoded_sound,
            accepted_picture_count=accepted,
            sound_kept=sound_kept,
        )
        return read_exact_endpoints(tool_path, path, runner, context=context)
    # Single-Clip adoption: try the native proof against the admitted input's
    # own native count first. A re-timed output is then proved on the 30 fps
    # grid with the admitted input's independent native/converted counts and
    # coverage; missing basis evidence holds rather than guessing.
    admitted_native = (
        admitted.native_count
        if admitted.native_count is not None and admitted.native_count > 0
        else None
    )
    native_context = ExactProofContext(
        route=EXACT_ROUTE_NATIVE,
        decoded_picture_count=native,
        decoded_picture_seconds=decoded_seconds,
        decoded_sound_seconds=decoded_sound,
        accepted_picture_count=admitted_native,
        sound_kept=sound_kept,
    )
    native_result = read_exact_endpoints(
        tool_path, path, runner, context=native_context
    )
    if native_result.available:
        return native_result
    if (
        admitted.converted_count_proved
        and admitted_native is not None
        and admitted.converted_count is not None
        and admitted.converted_count > 0
        and admitted.coverage_seconds is not None
    ):
        retimed_context = ExactProofContext(
            route=EXACT_ROUTE_RETIMED,
            decoded_picture_count=native,
            decoded_picture_seconds=decoded_seconds,
            decoded_sound_seconds=decoded_sound,
            accepted_picture_count=measured.pictures,
            original_native_count=admitted_native,
            original_converted_count=admitted.converted_count,
            original_coverage_seconds=admitted.coverage_seconds,
            sound_kept=sound_kept,
        )
        return read_exact_endpoints(
            tool_path, path, runner, context=retimed_context
        )
    return _exact_unavailable(
        EXACT_ROUTE_RETIMED,
        "the admitted input's independent native and converted picture counts "
        "and coverage were unavailable, so the adopted output's picture route "
        "could not be proved",
    )


def attach_exact_day(
    measured: "DayMeasurement", exact: ExactEndpoints
) -> "DayMeasurement":
    """Return the day measurement with its exact proof attached."""
    return replace(measured, exact=exact)


# ---------------------------------------------------------------------------
# The bands
# ---------------------------------------------------------------------------

def _milliseconds(seconds: float) -> str:
    """Return *seconds* as a short millisecond figure for a human sentence."""
    return f"{seconds * 1000:.1f} ms"


def _picture_tolerance(retimed: bool) -> int:
    """Return the picture band for a picture that was, or was not, re-timed."""
    return RETIMED_PICTURE_TOLERANCE if retimed else PICTURE_TOLERANCE


def _as_exact(value) -> Fraction:
    """Return *value* as an exact Fraction, preserving an existing Fraction."""
    if isinstance(value, Fraction):
        return value
    try:
        return Fraction(value)
    except (TypeError, ValueError, OverflowError):
        return Fraction(str(value))


def judge_sound_end(
    sound_seconds: float, picture_end_seconds: float, early_seconds: float = 0.0
) -> Tuple[bool, str, str]:
    """Judge where a sound ends against where its pictures end.

    Returns ``(passed, reason, note)``: ``passed`` is False when the sound-end rule
    refused the file and ``reason`` says why; ``note`` carries the one sentence the
    accepted band wants said, and is empty otherwise.

    Both numbers come from a decode of the same file, so they compare like with
    like. The band is the physical bound: a healthy file ends its sound exactly at
    its pictures, and the encoder pads its last sound frame to its own boundary,
    which is at most one sound frame (21.333 ms) later. Anything between that
    bound and 50 ms is accepted and noted, because two sound frames plus change is
    where measurement slop ends and a join fault begins. Past 50 ms the sound was
    not cut at the pictures, and the file is refused.

    *early_seconds* is how far the sound may end before the pictures. It is zero
    for a picture that was copied, whose sound was cut at that very picture. A
    picture written through the day's conversion earns :data:`COPY_SOUND_EARLY_SECONDS`
    instead, because the conversion can round the picture one frame past the
    length the sound was cut at (measured: 33.3 ms on every example copy).

    The comparison is made in whole microseconds, the unit a decode reports its
    times in, so the last digit of a long second figure cannot decide a band.
    """
    early_exact = _exact_seconds(early_seconds)
    sound_exact = _exact_seconds(sound_seconds)
    picture_exact = _exact_seconds(picture_end_seconds)
    if early_exact is None or sound_exact is None or picture_exact is None:
        return False, "its sound end could not be compared with its pictures", ""
    early = int(round(early_exact * MICROSECONDS))
    # Subtract the two exact ends first, then round the signed difference once
    # to a whole microsecond, ties to even. Rounding each end separately can move
    # the boundary by a microsecond.
    excess = int(round((sound_exact - picture_exact) * MICROSECONDS))
    return _judge_sound_microseconds(excess, early)


def _judge_sound_microseconds(
    excess: int, early: int
) -> Tuple[bool, str, str]:
    """Judge an already rounded signed difference in whole microseconds."""
    if excess < -early:
        return (
            False,
            f"its sound ends {_milliseconds(-excess / MICROSECONDS)} before its "
            f"pictures do",
            "",
        )
    if excess <= SOUND_END_PASS_MICROSECONDS:
        return (True, "", "")
    if excess <= SOUND_END_FLAG_MICROSECONDS:
        return (
            True,
            "",
            (
                f"its sound ends {_milliseconds(excess / MICROSECONDS)} after its "
                f"pictures; within the accepted limit of "
                f"{_milliseconds(SOUND_END_FLAG_SECONDS)}"
            ),
        )
    return (
        False,
        (
            f"its sound ends {_milliseconds(excess / MICROSECONDS)} after its "
            f"pictures, past the accepted limit of "
            f"{_milliseconds(SOUND_END_FLAG_SECONDS)}, so it was not cut at the "
            f"pictures"
        ),
        "",
    )


def judge_exact_sound_end(
    exact: Optional[ExactEndpoints],
    *,
    early_microseconds: int = 0,
) -> Tuple[bool, str, str]:
    """Judge one exact endpoint proof with the signed band for its route."""
    if exact is None:
        return False, "its exact sound-end proof was unavailable", ""
    if not exact.available:
        return (
            False,
            f"its exact {exact.route} sound-end proof was unavailable on the "
            f"exact presentation timeline: {exact.problem}",
            "",
        )
    if exact.sound_end is None or exact.picture_end is None:
        return (
            False,
            f"its exact {exact.route} sound-end proof did not hold both "
            "presented endpoints (exact proof unavailable)",
            "",
        )
    excess = int(round((exact.sound_end - exact.picture_end) * MICROSECONDS))
    ok, reason, note = _judge_sound_microseconds(
        excess, int(early_microseconds)
    )
    if not ok:
        return (
            False,
            f"its exact {exact.route} sound-end proof refused: {reason}",
            note,
        )
    return ok, reason, note


def _judge_sound(
    measurement, row: str, failures: list, reasons: list, notes: list,
    early_seconds: float = 0.0, *, use_exact: bool = False,
) -> None:
    """Judge one file's sound, appending its failure or its note to the lists.

    One body for the three files whose sound is judged the same way, so a Clip, a
    Fixed Copy and a day file can never disagree about the band. *early_seconds*
    is passed straight to :func:`judge_sound_end`; it is zero unless the file's
    picture went through the day's conversion.
    """
    if measurement.sound == SOUND_ABSENT:
        return
    if measurement.sound == SOUND_BROKEN:
        failures.append(row)
        reasons.append(
            "its sound bytes are corrupt, so its sound could not be cut at its "
            "pictures"
        )
        return
    if measurement.sound == SOUND_BUILT and not measurement.silence_declared:
        failures.append(row)
        reasons.append(
            "its sound would not decode and was replaced by silence, but the day "
            "note does not say so"
        )
        return

    exact = getattr(measurement, "exact", None)
    if use_exact and exact is not None:
        early_exact = _exact_seconds(early_seconds)
        early_microseconds = (
            int(round(early_exact * MICROSECONDS)) if early_exact is not None else 0
        )
        ok, reason, note = judge_exact_sound_end(
            exact, early_microseconds=early_microseconds
        )
        if not ok:
            failures.append(row)
            reasons.append(reason)
        elif note:
            notes.append(note)
        if measurement.sound == SOUND_BUILT and ok:
            notes.append(
                "its sound would not decode, so the day note names the built silence "
                "in its place"
            )
        return

    problem = getattr(measurement, "clock_problem", "")
    if problem:
        failures.append(row)
        reasons.append(
            "its sound end could not be compared with its picture on one "
            f"presentation clock: {problem}"
        )
        return

    ok, reason, note = judge_sound_end(
        getattr(measurement, "sound_end_on_clock", measurement.sound_seconds),
        getattr(measurement, "picture_end_on_clock", measurement.recording_seconds),
        early_seconds,
    )
    if not ok:
        failures.append(row)
        reasons.append(reason)
    elif note:
        notes.append(note)
    if measurement.sound == SOUND_BUILT and ok:
        notes.append(
            "its sound would not decode, so the day note names the built silence "
            "in its place"
        )


def _verdict(
    failures: list, reasons: list, notes: list, measurement
) -> CheckResult:
    """Return the one check result every check hands back."""
    return CheckResult(
        passed=not failures,
        failures=tuple(failures),
        reason=reasons[0] if reasons else "",
        note="; ".join(notes),
        measurement=measurement,
        reasons=tuple(reasons),
    )


# ---------------------------------------------------------------------------
# U1-U5: one Clip, or one piece, before it may enter a day
# ---------------------------------------------------------------------------

def check_unit(measurement: UnitMeasurement) -> CheckResult:
    """Judge one Clip, or one piece cut out of one, before it enters a day.

    The rules, in the order they are judged, because a later one cannot mean
    anything while an earlier one fails:

    * **U1** the whole picture decoded with no decode failure. The damage detector
      is armed by the caller's command, so a file that is short or rotten says so
      here.
    * **U5** it holds at least one picture.
    * **U2** its picture count is within 2 pictures of the count its own recording
      time produces at 30 a second — within 3 when its picture had to be re-timed.
    * **U3** its picture time (its count over 30) is within 0.1 seconds of that
      same recording time.
    * **U4** its sound ends with its pictures, by the band :func:`judge_sound_end`
      states — or it has no sound, or built silence replaced sound that would not
      decode and the day note declares it.

    It does not measure twice. :func:`measure_twice` is the entry point that does
    when a caller wants the second reading to decide.
    """
    failures = []
    reasons = []
    notes = []

    _judge_pictures(measurement, failures, reasons)
    _judge_sound(measurement, "U4", failures, reasons, notes)
    return _verdict(failures, reasons, notes, measurement)


def check_rebuilt_index(measurement: UnitMeasurement) -> CheckResult:
    """Judge a Clip whose picture index was just rebuilt against a reference.

    The spec's rule is one sentence: a rebuild is admitted only if it opens,
    decodes with zero failures, and its pictures sit within the unit tolerance of
    its own span. Those are the picture rows of :func:`check_unit` — U1, U5, U2 and
    U3 — and they are extracted rather than restated, so a rebuild and a Clip can
    never disagree about the band.

    The sound is deliberately not judged here. A rebuild copies the picture bytes
    and leaves the sound exactly as the recorder wrote it, so whatever its sound
    is, it is treated by exactly the step that treats a healthy Clip's: the day's
    own sound handling, and the sound rescue if the sound bytes are rotten. Only
    the picture is the index's question.
    """
    failures = []
    reasons = []
    _judge_pictures(measurement, failures, reasons)
    return _verdict(failures, reasons, [], measurement)


def _judge_pictures(measurement, failures: list, reasons: list) -> None:
    """Judge a file's picture alone: U1, U5, U2 and U3, in that order.

    One body for the Clip check and the rebuilt-index check, because the four rows
    are the same rows: a decoded picture count, a count against the recording time
    it says it held, and the picture time against that same recording time.
    """
    if measurement.decode_failures:
        failures.append("U1")
        reasons.append(
            f"it did not decode cleanly: {measurement.decode_failures} "
            f"picture(s) could not be read"
        )
    elif measurement.damaged:
        failures.append("U1")
        reasons.append(
            "it did not decode cleanly: at least one picture could not be read"
        )

    if measurement.pictures <= 0:
        failures.append("U5")
        reasons.append("it holds no pictures")

    if measurement.pictures > 0:
        tolerance = _picture_tolerance(measurement.retimed)
        expected = measurement.recording_seconds * FRAME_RATE
        count_gap = measurement.pictures - expected
        if abs(count_gap) > tolerance:
            re_timed = ", and it had to be re-timed" if measurement.retimed else ""
            failures.append("U2")
            reasons.append(
                f"it holds {measurement.pictures} pictures where its "
                f"{measurement.recording_seconds:.2f} seconds of recording make "
                f"{expected:.0f} at 30 frames a second "
                f"({abs(count_gap) / FRAME_RATE:.2f} seconds of a difference, and "
                f"{tolerance} pictures is the limit{re_timed})"
            )

        time_gap = measurement.picture_seconds - measurement.recording_seconds
        if abs(time_gap) > PICTURE_TIME_TOLERANCE_SECONDS:
            failures.append("U3")
            reasons.append(
                f"its pictures are {measurement.picture_seconds:.2f} seconds "
                f"long where its recording is "
                f"{measurement.recording_seconds:.2f}"
            )


# ---------------------------------------------------------------------------
# F1-F5: the Fixed Copy the cleanup writes before the real name
# ---------------------------------------------------------------------------

def _judge_frame(
    frame, box, row: str, subject: str, failures: list, reasons: list
) -> None:
    """Judge one picture frame against the day's box, or skip when no box was given.

    One body for F6 and D8, so a copy and the day file can never disagree about
    what "exactly the Day Box" means or which numbers the sentence names. A frame
    nobody could read cannot prove the box; a box the caller never asked about
    skips the row entirely — that is the stray-day proof, which must never block
    an older day file over an upgrade.
    """
    if box is None:
        return
    if frame is None:
        failures.append(row)
        reasons.append(
            f"{subject}'s size could not be read, so it could not be shown to be "
            f"the day's own {box.width}x{box.height}"
        )
        return
    if frame.width != box.width or frame.height != box.height:
        failures.append(row)
        reasons.append(
            f"{subject} is {frame.width}x{frame.height} where the day's own frame "
            f"is {box.width}x{box.height}"
        )


def check_fixed_copy(measurement: CopyMeasurement) -> CheckResult:
    """Judge the temporary copy the cleanup writes before the real name.

    * **F1** its picture count equals the Original's, exactly, when the picture was
      copied: the bytes are the same bytes, so a difference is a real picture lost
      or gained and there is no benign direction.
    * **F2** within 2 pictures — 3 when the picture was re-timed — of the
      Original's count through the same conversion, when the picture was encoded
      again. The conversion itself rounds, so that is where the allowance sits.
    * **F3** its picture time is within 0.1 seconds of the Original's: compared
      as whole pictures on the 30-a-second grid when the picture was encoded
      again, and as native presentation time when the picture was copied.
    * **F4** its sound ends with its pictures: within one sound frame after them,
      or one picture frame before them when the picture was encoded again (a
      re-timed picture may round one frame past the sound's cut).
    * **F5** it can be read under the day file's name.
    """
    failures = []
    reasons = []
    notes = []

    if not measurement.readable:
        failures.append("F5")
        reasons.append(
            f"the copy could not be read as a picture at all, not even under the "
            f'name "{measurement.read_name}"'
        )
    elif measurement.read_name != measurement.day_name:
        failures.append("F5")
        reasons.append(
            f'the copy was read under the name "{measurement.read_name}", not '
            f'the day file\'s own "{measurement.day_name}"'
        )

    if measurement.encoded_again:
        tolerance = _picture_tolerance(
            measurement.copy.retimed or measurement.original.retimed
        )
        gap = measurement.copy.pictures - measurement.original.pictures
        unproved = []
        if not measurement.original.picture_count_proved:
            unproved.append(
                f"the copy holds {measurement.copy.pictures} pictures while the "
                f"Original has no proved count through the day's conversion "
                f"(its own {measurement.original.native_pictures}-picture count "
                f"stood in)"
            )
        if not measurement.copy.picture_count_proved:
            unproved.append(
                f"the copy has no proved count through the day's conversion "
                f"(its own {measurement.copy.native_pictures}-picture count stood "
                f"in, where the Original becomes {measurement.original.pictures})"
            )
        if unproved:
            failures.append("F2")
            reasons.append(
                "the re-timed copy has no conversion count reference: "
                + "; ".join(unproved)
            )
        elif abs(gap) > tolerance and measurement.copy.pictures not in (
            measurement.original.pictures,
            measurement.original.native_pictures,
        ):
            failures.append("F2")
            reasons.append(
                f"the copy holds {measurement.copy.pictures} pictures where the "
                f"Original becomes {measurement.original.pictures} at 30 frames a "
                f"second ({tolerance} pictures is the limit once the picture has "
                f"been encoded again)"
            )
    elif measurement.copy.pictures != measurement.original.pictures:
        failures.append("F1")
        reasons.append(
            f"the copy holds {measurement.copy.pictures} pictures where the "
            f"Original has {measurement.original.pictures}"
        )

    # The picture time is compared on one basis on both sides: a picture that was
    # copied keeps its own timeline, and one that was encoded again was laid on
    # the day's grid, so its time is its count over 30.
    if measurement.encoded_again:
        copy_pictures = measurement.copy.pictures
        original_pictures = measurement.original.pictures
        copy_time = copy_pictures / FRAME_RATE
        original_time = original_pictures / FRAME_RATE
        explained_by_native = copy_pictures in (
            measurement.original.pictures,
            measurement.original.native_pictures,
        )
        picture_time_too_far = (
            abs(copy_pictures - original_pictures)
            > PICTURE_TIME_TOLERANCE_PICTURES
            and not explained_by_native
        )
    else:
        copy_time = measurement.copy.recording_seconds
        original_time = measurement.original.recording_seconds
        picture_time_too_far = (
            abs(copy_time - original_time) > PICTURE_TIME_TOLERANCE_SECONDS
        )
    if picture_time_too_far:
        failures.append("F3")
        reasons.append(
            f"the copy's picture runs {copy_time:.2f} seconds where the "
            f"Original's runs {original_time:.2f}"
        )

    _judge_sound(
        measurement.copy,
        "F4",
        failures,
        reasons,
        notes,
        early_seconds=(
            COPY_SOUND_EARLY_SECONDS if measurement.encoded_again else 0.0
        ),
        use_exact=True,
    )

    # F6: the copy's picture frame is exactly the day's Day Box. A picture one
    # pixel off would still join, but it would leave the day's one frame quietly
    # untrue of that Clip, and a damaged run's job is to notice rather than to
    # accept.
    _judge_frame(
        measurement.copy.frame,
        measurement.day_box,
        "F6",
        "its picture",
        failures,
        reasons,
    )

    return _verdict(failures, reasons, notes, measurement)


# ---------------------------------------------------------------------------
# S1-S5: a salvaged piece, judged only against itself
# ---------------------------------------------------------------------------

def check_salvaged_piece(measurement: PieceMeasurement) -> CheckResult:
    """Judge one piece cut out of a damaged Clip.

    A piece is salvaged when, and only when, it is a clean recording in its own
    right:

    * **S1** it decodes from its first picture to its last with no decode failure;
    * **S2** it holds at least one picture;
    * **S3** its picture count divided by 30 equals its picture timeline within one
      picture frame — the picture grid leaves no room for more;
    * **S4** the span it kept from the cut equals that picture length within 0.1
      seconds, so a piece cannot claim time it does not hold;
    * **S5** its sound either decodes and ends with its pictures, by the usual
      band, or built silence replaced it and the day note declares that.

    It is **never** compared with the stretch it replaced. A piece shorter than
    that stretch is a success — that is the normal outcome — and the difference is
    Missing Time rather than a failure.
    """
    failures = []
    reasons = []
    notes = []

    if measurement.decode_failures:
        failures.append("S1")
        reasons.append(
            f"it did not decode cleanly: {measurement.decode_failures} "
            f"picture(s) could not be read"
        )

    if measurement.pictures <= 0:
        failures.append("S2")
        reasons.append("it holds no pictures")

    if measurement.pictures > 0:
        count_gap = measurement.picture_seconds - measurement.recording_seconds
        if abs(count_gap) > PICTURE_FRAME_SECONDS:
            failures.append("S3")
            reasons.append(
                f"its {measurement.pictures} pictures are "
                f"{measurement.picture_seconds:.2f} seconds long, but the piece "
                f"it was cut as is {measurement.recording_seconds:.2f} long; one "
                f"picture frame is the limit"
            )

        kept_gap = measurement.kept_seconds - measurement.picture_seconds
        if abs(kept_gap) > PICTURE_TIME_TOLERANCE_SECONDS:
            failures.append("S4")
            reasons.append(
                f"it kept {measurement.kept_seconds:.2f} seconds where its own "
                f"pictures are {measurement.picture_seconds:.2f}, a difference of "
                f"{abs(kept_gap):.2f} seconds"
            )

    _judge_sound(measurement, "S5", failures, reasons, notes)
    return _verdict(failures, reasons, notes, measurement)


# ---------------------------------------------------------------------------
# D1-D7: the finished day file
# ---------------------------------------------------------------------------

def check_day_file(
    measurement: DayMeasurement, *, coverage_floor: float = COVERAGE_FLOOR
) -> CheckResult:
    """Judge the finished day file.

    * **D1** every piece in it passed its own check.
    * **D2** its picture count is exactly the sum of those pieces' counts measured
      the same way — no allowance, because the join copies contents and a copy
      neither makes nor loses a picture. This band is not free to widen.
    * **D3** its picture length is its picture count divided by 30, plus at most
      21.333 ms for each group joined; up to 50 ms beyond that is accepted and
      noted, more than that fails.
    * **D4** its sound ends with its pictures, by the same band: within one sound
      frame after them, or one picture frame before them for a day joined from
      converted copies (measured: 12.0 ms on the example day).
    * **D5** it can be read under its final name.
    * **D6** the picture time it keeps is at least *coverage_floor* of the day's
      recorded span. The floor is half by default, and it is not wivable; a
      caller that has decided to build a thin day passes a lower one, because the
      day is then reported for what it holds rather than refused.
    * **D7** its own numbers add up — what it keeps, plus what is missing, plus
      the sound-only extension intentionally excluded, plus the ends where the
      recorder stopped, equals the day's recorded span, to within one picture
      frame for each Clip. When a healthy contributor's source time could not be
      verified, D7 refuses the day and says so.

    Its length is never compared with the total length of the Clips, and no number
    here is a length multiplied by a frame rate.
    """
    failures = []
    reasons = []
    notes = []

    failing_pieces = [piece for piece in measurement.pieces if not piece.passed]
    if failing_pieces:
        failures.append("D1")
        reasons.append("a piece it was built from did not pass its own check")

    if not measurement.readable:
        failures.append("D5")
        reasons.append(
            f"it could not be read as a picture at all, not even under the name "
            f'"{measurement.read_name}"'
        )
    elif measurement.read_name != measurement.final_name:
        failures.append("D5")
        reasons.append(
            f'the day file was read under the name "{measurement.read_name}", '
            f'not its own "{measurement.final_name}"'
        )

    expected_pictures = sum(piece.pictures for piece in measurement.pieces)
    if measurement.pictures != expected_pictures:
        failures.append("D2")
        reasons.append(
            f"it has {measurement.pictures} pictures where the pieces it was "
            f"built from have {expected_pictures}"
        )

    if measurement.merged and measurement.file_seconds > 0:
        allowed = (
            SOUND_FRAMES_PER_GROUP * SOUND_FRAME_SECONDS * measurement.groups_joined
        )
        excess = measurement.file_seconds - measurement.picture_seconds
        if excess < -PICTURE_FRAME_SECONDS:
            failures.append("D3")
            reasons.append(
                f"it is {measurement.file_seconds:.2f} seconds long where its "
                f"{measurement.pictures} pictures are "
                f"{measurement.picture_seconds:.2f}"
            )
        elif excess > allowed + SOUND_END_FLAG_SECONDS:
            failures.append("D3")
            reasons.append(
                f"it is {measurement.file_seconds:.2f} seconds long where its "
                f"pictures are {measurement.picture_seconds:.2f} seconds, "
                f"{_milliseconds(excess - allowed)} past the one sound frame each "
                f"of its {measurement.groups_joined} group(s) may add"
            )
        elif excess > allowed:
            notes.append(
                f"it ends {_milliseconds(excess - allowed)} past the one sound "
                f"frame each of its {measurement.groups_joined} group(s) may add; "
                f"within the accepted limit of "
                f"{_milliseconds(SOUND_END_FLAG_SECONDS)}"
            )
    # A single-Clip day whose picture was copied keeps that Clip's own frame rate,
    # so its length is the one its own decode reported and is not its count over
    # 30. Only the sound rule (D4) bounds it past its pictures, and it does so
    # exactly as it does for a merged day.

    if measurement.recorded_seconds > 0 and coverage_floor > 0.0:
        kept_gap = measurement.kept_seconds / measurement.recorded_seconds
        if kept_gap < coverage_floor:
            failures.append("D6")
            reasons.append(
                f"it keeps {measurement.kept_seconds:.2f} seconds of the day's "
                f"{measurement.recorded_seconds:.2f} seconds, which is less than "
                f"half of it"
            )

    if measurement.source_time_problem:
        failures.append("D7")
        reasons.append(
            "the source time could not be verified: "
            f"{measurement.source_time_problem}"
        )
    else:
        kept_exact = _as_exact(measurement.kept_seconds)
        missing_exact = _as_exact(measurement.missing_seconds)
        dead_tail_exact = _as_exact(measurement.dead_tail_seconds)
        sound_only_exact = _as_exact(measurement.sound_only_seconds)
        recorded_exact = _as_exact(measurement.recorded_seconds)
        accounted = kept_exact + missing_exact + dead_tail_exact + sound_only_exact
        accounting_gap = accounted - recorded_exact
        allowance = Fraction(1, int(FRAME_RATE)) * len(measurement.pieces)
        slack = getattr(measurement, "rounding_slack_seconds", Fraction(0))
        allowance += _as_exact(slack)
        if abs(accounting_gap) > allowance:
            failures.append("D7")
            sentence = (
                f"it keeps {measurement.kept_seconds:.2f} seconds, "
                f"{measurement.missing_seconds:.2f} are missing and "
                f"{measurement.dead_tail_seconds:.2f} are where the recorder "
                f"stopped"
            )
            if sound_only_exact:
                sentence += (
                    f"; {measurement.sound_only_seconds:.2f} are sound-only and "
                    f"left out of the day file"
                )
            sentence += (
                f", which is {accounted:.2f} seconds against the day's "
                f"{measurement.recorded_seconds:.2f}"
            )
            reasons.append(sentence)

    if measurement.picture_end_seconds > 0:
        exact = getattr(measurement, "exact", None)
        if exact is not None and measurement.sound != SOUND_ABSENT:
            # An exact single-file D4 allows no early end whatever the picture
            # route; only a joined day inherits the re-timed early bound.
            early_exact = _exact_seconds(
                COPY_SOUND_EARLY_SECONDS if measurement.merged else 0.0
            )
            early_microseconds = (
                int(round(early_exact * MICROSECONDS))
                if early_exact is not None
                else 0
            )
            ok, reason, note = judge_exact_sound_end(
                exact, early_microseconds=early_microseconds
            )
            if not ok:
                failures.append("D4")
                reasons.append(reason)
            elif note:
                notes.append(note)
        elif measurement.clock_problem:
            failures.append("D4")
            reasons.append(
                "its sound end could not be compared with its picture on one "
                f"presentation clock: {measurement.clock_problem}"
            )
        else:
            # A merged day's pictures were written through the day's conversion,
            # so their length is exactly their count over 30; the seam's own
            # timestamps may overlap and are not a length. A single-Clip day's
            # copied picture keeps its own timeline instead. Both ends are put on
            # the file's presentation clock, accounting for an edit-list or
            # priming offset on either stream.
            ok, reason, note = judge_sound_end(
                measurement.sound_end_on_clock,
                measurement.picture_end_on_clock,
                COPY_SOUND_EARLY_SECONDS if measurement.merged else 0.0,
            )
            if not ok:
                failures.append("D4")
                reasons.append(reason)
            elif note:
                notes.append(note)

    # D8: the day file's picture frame is exactly the day's Day Box. A day file
    # with no picture at all is exempt — there is no frame to compare, and the
    # sound-only day is a legitimate day.
    if measurement.pictures > 0:
        _judge_frame(
            measurement.frame,
            measurement.day_box,
            "D8",
            "its picture",
            failures,
            reasons,
        )

    return _verdict(failures, reasons, notes, measurement)


# ---------------------------------------------------------------------------
# One measured sound correction for a failed scratch artifact
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SoundRewriteDecision:
    """Whether one failed scratch artifact has a trustworthy sound target.

    This is the pure half of the shared one-rewrite contract. The engine's
    route owns writing the replacement and re-reading it in full; both the
    single-Clip route and the later several-copy and rescue routes ask this
    function the same question so they never guess a target or widen a band.

    ``rewrite_allowed`` is True only for a refused Fixed Copy or day-file
    sound-end row whose measurement carries a proved picture end on the same
    presentation clock and usable sound to rewrite. ``unavailable`` separates
    a check that could not be trusted (missing presentation clock, missing
    measurement) from a plain refusal (corrupt or absent sound, or any other
    failing row) in the person's report.
    """

    stage: str
    rewrite_allowed: bool = False
    target_seconds: Optional[float] = None
    unavailable: bool = False
    reason: str = ""


def _retimed_copy_target_problem(
    source, original, stage: str
) -> Optional[SoundRewriteDecision]:
    """Return why a re-timed copy has no trustworthy sound target, or ``None``.

    The copy is laid on the day's 30-a-second grid, so its sound target may only
    be corrected against a picture coverage that the Original's own native and
    converted counts explain, and a copy picture end that really matches that
    proved count.
    """
    if original is None:
        return SoundRewriteDecision(
            stage=stage,
            unavailable=True,
            reason="the Original's measurement was missing",
        )
    if not getattr(source, "picture_count_proved", False) or not getattr(
        original, "picture_count_proved", False
    ):
        return SoundRewriteDecision(
            stage=stage,
            unavailable=True,
            reason=(
                "the picture count through the day's conversion was "
                "unavailable for the copy or its Original"
            ),
        )
    intended = original.pictures
    native = original.native_pictures
    low, high = min(intended, native), max(intended, native)
    if not (low <= source.pictures <= high):
        return SoundRewriteDecision(
            stage=stage,
            reason=(
                f"the copy's {source.pictures} pictures are not explained by "
                f"the Original's {intended} converted and {native} native "
                f"pictures"
            ),
        )
    expected_end = source.pictures / FRAME_RATE
    measured_seconds = getattr(source, "recording_seconds", None)
    if (
        measured_seconds is None
        or abs(measured_seconds - expected_end) > PICTURE_FRAME_SECONDS
    ):
        return SoundRewriteDecision(
            stage=stage,
            unavailable=True,
            reason=(
                f"the copy's picture end ({measured_seconds}) does not match "
                f"its proved {source.pictures}-picture count"
            ),
        )
    return None


def sound_rewrite_decision(verdict, *, stage: str = "") -> SoundRewriteDecision:
    """Return the one measured sound correction for a failed check, if any."""
    if verdict is None:
        return SoundRewriteDecision(
            stage=stage,
            unavailable=True,
            reason="the check produced no verdict",
        )
    row = getattr(verdict, "failed", "")
    measurement = getattr(verdict, "measurement", None)
    if row not in SOUND_END_ROWS:
        return SoundRewriteDecision(
            stage=stage,
            reason=f"the failing row {row or 'unknown'} is not a sound-end mismatch",
        )
    if measurement is None:
        return SoundRewriteDecision(
            stage=stage,
            unavailable=True,
            reason="the check could not measure the file",
        )
    if row == ROW_F4:
        source = getattr(measurement, "copy", None)
        if source is None:
            return SoundRewriteDecision(
                stage=stage,
                unavailable=True,
                reason="the fixed copy measurement was missing",
            )
    else:
        source = measurement
    exact = getattr(source, "exact", None)
    if exact is not None:
        if not getattr(exact, "available", False):
            return SoundRewriteDecision(
                stage=stage,
                unavailable=True,
                reason=(
                    f"the exact {getattr(exact, 'route', 'native')} sound-end "
                    f"proof was unavailable: {getattr(exact, 'problem', '')}"
                ),
            )
        return SoundRewriteDecision(
            stage=stage,
            rewrite_allowed=False,
            reason=(
                f"the exact {exact.route} proof showed an out-of-band sound end; "
                "the old float-target rewrite is not authorized, and only a "
                "proved sample-addressed plan may write once"
            ),
        )
    problem = getattr(source, "clock_problem", "")
    if problem:
        return SoundRewriteDecision(
            stage=stage,
            unavailable=True,
            reason=problem,
        )
    sound = getattr(source, "sound", SOUND_KEPT)
    if sound != SOUND_KEPT:
        return SoundRewriteDecision(
            stage=stage,
            reason=(
                f"its sound was measured as '{sound}', which a sound rewrite "
                "cannot correct"
            ),
        )
    if row == ROW_F4 and getattr(source, "retimed", False):
        refusal = _retimed_copy_target_problem(
            source, getattr(measurement, "original", None), stage
        )
        if refusal is not None:
            return refusal
    target = getattr(source, "picture_end_on_clock", None)
    if target is None or target <= 0.0:
        return SoundRewriteDecision(
            stage=stage,
            unavailable=True,
            reason="the picture end could not be proved on the presentation clock",
        )
    return SoundRewriteDecision(
        stage=stage,
        rewrite_allowed=True,
        target_seconds=float(target),
        reason=f"the proved picture end is {target:.6f} seconds",
    )


# ---------------------------------------------------------------------------
# Sample-addressed sound correction: shared planning and verification
# ---------------------------------------------------------------------------

def sound_sample_boundary(
    picture_end: Fraction, origin: Fraction, sample_rate: int
) -> Optional[int]:
    """Return ``ceil((picture_end - origin) * sample_rate)`` as an exact int.

    The picture endpoint and sound origin are exact Fractions on one movie
    clock. A non-positive span or an invalid rate has no positive sample count,
    so it returns ``None`` instead of inventing one.
    """
    try:
        rate = int(sample_rate)
        end = Fraction(picture_end)
        start = Fraction(origin)
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    if rate <= 0:
        return None
    span = end - start
    if span <= 0:
        return None
    scaled = span * rate
    count = -(-scaled.numerator // scaled.denominator)
    return count if count > 0 else None


@dataclass(frozen=True)
class NormalizedSoundObservation:
    """The bounded normalizer observation of the admitted source's sound."""

    available: bool = False
    problem: str = ""
    samples: Optional[int] = None
    sample_rate: int = clip_normalizer.TARGET_AUDIO_SAMPLE_RATE


MAPPING_ROUTE_PACKET_SPAN = "packet_span"
MAPPING_ROUTE_SOURCE_RANGE = "source_range"
MAPPING_REFUSAL_DECODED_COVERAGE = "decoded_sample_coverage"
MAPPING_REFUSAL_PACKET_BOUNDARY = "packet_declaration_boundary"
MAPPING_REFUSAL_MISSING_EVIDENCE = "missing_evidence"
MAPPING_REFUSAL_NON_CONTIGUOUS = "non_contiguous_packets"
MAPPING_REFUSAL_TOOL_READ = "tool_read_failed"
MAPPING_REFUSAL_MALFORMED = "malformed_evidence"
MAPPING_REFUSAL_OBSERVATION = "observation_unavailable"
MAPPING_REFUSAL_NO_SAMPLES = "no_real_samples"
MAPPING_REFUSAL_NO_SOUND = "no_sound_stream"
MAPPING_FALLBACK_REFUSALS = (
    MAPPING_REFUSAL_DECODED_COVERAGE,
    MAPPING_REFUSAL_PACKET_BOUNDARY,
)
NORMALIZED_RATE_TOLERANCE_SAMPLES = 1


def _boundary_refusal_kind(problem: str) -> str:
    """Classify one exact stream-bound refusal as boundary or missing evidence."""
    lowered = (problem or "").casefold()
    if any(
        phrase in lowered
        for phrase in (
            "declared presentation origin",
            "declared final duration",
            "movie's final duration",
            "movie origin",
        )
    ):
        return MAPPING_REFUSAL_PACKET_BOUNDARY
    return MAPPING_REFUSAL_MISSING_EVIDENCE


@dataclass(frozen=True)
class SoundSourceMapping:
    """How the admitted source's normalized sound maps to the movie timeline.

    ``origin`` is the first kept post-normalizer sample's start on the common
    movie timeline; ``real_samples`` is the contiguous observed normalized
    sample count starting there. Any gap, overlap, discard/edit contradiction
    or observation mismatch leaves ``available`` false with a plain reason.
    ``evidence_route`` records whether the ordinary packet-span mapping or the
    Windows-only complete decoded source-range fallback proved the range;
    ``explanation`` says what resolved the original disagreement when fallback
    proved it, and ``refusal_kind`` classifies an unavailable mapping so a
    caller can tell an eligible coverage/boundary refusal from other faults.
    """

    available: bool = False
    problem: str = ""
    origin: Optional[Fraction] = None
    real_samples: int = 0
    sample_rate: int = clip_normalizer.TARGET_AUDIO_SAMPLE_RATE
    end: Optional[Fraction] = None
    refusal_kind: str = ""
    evidence_route: str = MAPPING_ROUTE_PACKET_SPAN
    explanation: str = ""
    explanation_kind: str = ""
    fallback_attempted: bool = False
    gaps: Tuple[Tuple[Fraction, Fraction], ...] = ()
    overlaps: Tuple[Tuple[Fraction, Fraction], ...] = ()

    @property
    def real_end(self) -> Optional[Fraction]:
        if self.origin is None:
            return None
        return self.origin + Fraction(self.real_samples, self.sample_rate)


@dataclass(frozen=True)
class DecodedSoundFrames:
    """The complete selected-stream decoded source sound frame observation."""

    available: bool = False
    problem: str = ""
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
    unsafe: bool = False


def _mapping_unavailable(
    problem: str,
    refusal_kind: str,
    *,
    evidence_route: str = MAPPING_ROUTE_PACKET_SPAN,
    explanation: str = "",
    explanation_kind: str = "",
    fallback_attempted: bool = False,
) -> SoundSourceMapping:
    return SoundSourceMapping(
        available=False,
        problem=problem,
        refusal_kind=refusal_kind,
        evidence_route=evidence_route,
        explanation=explanation,
        explanation_kind=explanation_kind,
        fallback_attempted=fallback_attempted,
    )


def build_sound_source_mapping(
    header,
    audio_packets,
    observation: NormalizedSoundObservation,
    *,
    sample_rate: int = clip_normalizer.TARGET_AUDIO_SAMPLE_RATE,
) -> SoundSourceMapping:
    """Build the exact source mapping from timing and normalized observation."""
    if getattr(header, "unsafe", False) or getattr(
        header, "truncated", False
    ) or getattr(header, "malformed", False):
        return _mapping_unavailable(
            "the source header report was incomplete or malformed",
            MAPPING_REFUSAL_MALFORMED,
        )
    if not getattr(header, "audio_seen", False):
        return _mapping_unavailable(
            "the admitted source had no usable sound stream to correct",
            MAPPING_REFUSAL_NO_SOUND,
        )
    container_start = getattr(header, "container_start", None)
    container_duration = getattr(header, "container_duration", None)
    if container_start is None or container_duration is None or container_duration <= 0:
        return _mapping_unavailable(
            "the source container's origin or duration was missing",
            MAPPING_REFUSAL_MISSING_EVIDENCE,
        )
    audio_tb = getattr(header, "audio_time_base", None)
    if audio_tb is None or audio_tb <= 0:
        return _mapping_unavailable(
            "the source sound stream's time base was missing or invalid",
            MAPPING_REFUSAL_MISSING_EVIDENCE,
        )
    if audio_packets is None or getattr(audio_packets, "unsafe", False):
        return _mapping_unavailable(
            "the source sound packet timing was unavailable or incomplete",
            MAPPING_REFUSAL_MALFORMED,
        )
    if not getattr(audio_packets, "seen", False) or getattr(
        audio_packets, "count", 0
    ) <= 0:
        return _mapping_unavailable(
            "the source sound packet timing held no presented packets",
            MAPPING_REFUSAL_MISSING_EVIDENCE,
        )
    if (
        getattr(audio_packets, "non_tiling", False)
        or Fraction(getattr(audio_packets, "gap_ticks", 0)) * audio_tb > SOURCE_TIME_SLOP
        or Fraction(getattr(audio_packets, "overlap_ticks", 0)) * audio_tb
        > SOURCE_TIME_SLOP
    ):
        return _mapping_unavailable(
            "the source sound packet run is not contiguous (it holds a hole "
            "or overlapping intervals), so its sample range cannot be mapped",
            MAPPING_REFUSAL_NON_CONTIGUOUS,
        )
    if (
        getattr(audio_packets, "min_start_ticks", None) is None
        or getattr(audio_packets, "max_end_ticks", None) is None
    ):
        return _mapping_unavailable(
            "the source sound packet timing held no presented interval",
            MAPPING_REFUSAL_MISSING_EVIDENCE,
        )
    container_end = container_start + container_duration
    sound_start, sound_end, problem = _exact_stream_bounds(
        what="sound",
        raw_start=Fraction(audio_packets.min_start_ticks) * audio_tb,
        raw_end=Fraction(audio_packets.max_end_ticks) * audio_tb,
        header_start=getattr(header, "audio_start", None),
        header_duration=getattr(header, "audio_duration", None),
        container_start=container_start,
        container_end=container_end,
        time_base=audio_tb,
        pre_roll=SOUND_FRAME_EXACT,
    )
    if problem:
        return _mapping_unavailable(problem, _boundary_refusal_kind(problem))
    if not observation.available or observation.samples is None:
        return _mapping_unavailable(
            observation.problem
            or "the normalized source sound's sample count could not be observed",
            MAPPING_REFUSAL_OBSERVATION,
        )
    if observation.samples <= 0:
        return _mapping_unavailable(
            "the normalized source sound held no real samples",
            MAPPING_REFUSAL_NO_SAMPLES,
        )
    expected = (sound_end - sound_start) * sample_rate
    # The decoder can emit padding beyond the presented packet span (for
    # example AAC encoder priming or a whole final frame), so the normalized
    # stream may be longer than that span. The correction trims real samples
    # starting at or after the proved picture end, so extra decoded tail is
    # safe to keep as trimmable material. A stream that is short of the
    # presented span has lost samples and cannot be mapped.
    if Fraction(observation.samples) + 1 < expected:
        return _mapping_unavailable(
            "the observed normalized sample count "
            f"{observation.samples} does not cover the source timing span "
            f"({expected})",
            MAPPING_REFUSAL_DECODED_COVERAGE,
        )
    return SoundSourceMapping(
        available=True,
        origin=sound_start,
        real_samples=int(observation.samples),
        sample_rate=int(sample_rate),
        end=sound_end,
        evidence_route=MAPPING_ROUTE_PACKET_SPAN,
    )


def build_sound_source_fallback_mapping(
    header,
    audio_packets,
    observation: NormalizedSoundObservation,
    frames: DecodedSoundFrames,
    *,
    failure_kind: str,
    original_problem: str = "",
    picture_end=None,
    sample_rate: int = clip_normalizer.TARGET_AUDIO_SAMPLE_RATE,
) -> SoundSourceMapping:
    """Prove the needed source sample range from complete decoded evidence.

    This is the Windows-only fallback used only after the ordinary packet-span
    mapping refused specifically on decoded sample coverage or a
    packet/declaration boundary. It requires the complete decoded selected
    sound frame read (effective presentation timestamps and decoded sample
    counts) to tile contiguously, reconciles it once against the presented
    packet origin/span and the independent clean normalized sample count after
    exact rate conversion, and accepts a disputed packet/declared tail only
    when every sample through the proved picture end is covered and the
    missing part cannot affect the in-picture range. Any unexplained hole,
    missing interval, unknown origin, contradictory timing or incomplete read
    holds without writing.
    """
    def held(reason: str, explanation_kind: str = "fallback_unavailable"):
        prefix = original_problem or "the ordinary source mapping refused"
        return _mapping_unavailable(
            f"{prefix}; source-range fallback held: {reason}",
            failure_kind or MAPPING_REFUSAL_MISSING_EVIDENCE,
            evidence_route=MAPPING_ROUTE_SOURCE_RANGE,
            explanation_kind=explanation_kind,
            fallback_attempted=True,
        )

    try:
        rate = int(sample_rate)
    except (TypeError, ValueError):
        return held("the normalized sound sample rate was invalid")
    if rate <= 0:
        return held("the normalized sound sample rate was invalid")
    if failure_kind not in MAPPING_FALLBACK_REFUSALS:
        return held(
            "the ordinary refusal was not on decoded sample coverage or a "
            "packet/declaration boundary",
            "ineligible_refusal",
        )
    if getattr(header, "unsafe", False) or getattr(
        header, "truncated", False
    ) or getattr(header, "malformed", False):
        return held("the source header report was incomplete or malformed")
    if not getattr(header, "audio_seen", False):
        return held("the admitted source had no usable sound stream")
    container_start = getattr(header, "container_start", None)
    container_duration = getattr(header, "container_duration", None)
    if container_start is None or container_duration is None or container_duration <= 0:
        return held("the source container's origin or duration was missing")
    container_start = Fraction(container_start)
    container_duration = Fraction(container_duration)
    audio_tb = getattr(header, "audio_time_base", None)
    if audio_tb is None or audio_tb <= 0:
        return held("the source sound stream time base was missing or invalid")
    audio_tb = Fraction(audio_tb)
    if audio_packets is None or getattr(audio_packets, "unsafe", False):
        return held("the source sound packet timing was unavailable or incomplete")
    if not getattr(audio_packets, "seen", False) or getattr(
        audio_packets, "count", 0
    ) <= 0:
        return held("the source sound packet timing held no presented packets")
    if (
        getattr(audio_packets, "non_tiling", False)
        or Fraction(getattr(audio_packets, "gap_ticks", 0)) * audio_tb
        > SOURCE_TIME_SLOP
        or Fraction(getattr(audio_packets, "overlap_ticks", 0)) * audio_tb
        > SOURCE_TIME_SLOP
    ):
        return held(
            "the presented source sound packet run has a hole or overlap and "
            "cannot be used as a contiguous sample range"
        )
    if (
        getattr(audio_packets, "min_start_ticks", None) is None
        or getattr(audio_packets, "max_end_ticks", None) is None
    ):
        return held("the source sound packet timing held no presented interval")

    if frames is None or not getattr(frames, "available", False):
        return held(
            getattr(frames, "problem", "")
            or "the complete decoded source sound read was unavailable"
        )
    if getattr(frames, "unsafe", False):
        return held("the complete decoded source sound report was unsafe or incomplete")
    if not getattr(frames, "seen", False) or getattr(frames, "frame_count", 0) <= 0:
        return held("the complete decoded source sound read held no decoded frames")
    if getattr(frames, "total_samples", 0) <= 0:
        return held("the complete decoded source sound read held no decoded samples")
    source_rate = getattr(frames, "sample_rate", 0) or 0
    try:
        source_rate = int(source_rate)
    except (TypeError, ValueError):
        source_rate = 0
    if source_rate <= 0:
        return held("the decoded source sound sample rate was missing or invalid")
    header_rate = getattr(header, "audio_sample_rate", None)
    if header_rate is not None and header_rate > 0 and int(header_rate) != source_rate:
        return held(
            "the decoded source sound sample rate contradicted the header's "
            "declared sample rate"
        )
    if getattr(frames, "mixed_rate", False):
        return held("the decoded source sound frames changed sample rate")
    if getattr(frames, "out_of_order", False):
        return held("the decoded source sound frame timestamps were out of order")
    first_start = getattr(frames, "first_start", None)
    end = getattr(frames, "end", None)
    if first_start is None or end is None:
        return held("the decoded source sound frame endpoints were missing")
    first_start = Fraction(first_start)
    end = Fraction(end)
    total_samples = int(getattr(frames, "total_samples", 0))
    total_duration = getattr(frames, "total_duration", None)
    if total_duration is None:
        total_duration = Fraction(total_samples, source_rate)
    total_duration = Fraction(total_duration)
    frame_tol = max(SOURCE_TIME_SLOP, audio_tb)
    if abs(total_duration - Fraction(total_samples, source_rate)) > frame_tol:
        return held("the decoded frame sample counts did not add up to their duration")
    if getattr(frames, "gaps_truncated", False):
        return held(
            "the decoded source sound frames hold more internal holes than the "
            "bounded proof can account for"
        )
    if getattr(frames, "overlaps_truncated", False):
        return held(
            "the decoded source sound frames hold more timestamp overlaps than "
            "the bounded proof can account for"
        )
    gaps = tuple(
        (Fraction(start), Fraction(end))
        for start, end in (getattr(frames, "gaps", ()) or ())
    )
    overlaps = tuple(
        (Fraction(start), Fraction(end))
        for start, end in (getattr(frames, "overlaps", ()) or ())
    )
    gap_total = Fraction(0)
    previous_gap_end = None
    for gap_start, gap_end in gaps:
        if gap_end <= gap_start:
            return held("a decoded source sound frame gap interval was invalid")
        if gap_start < first_start - frame_tol or gap_end > end + frame_tol:
            return held(
                "a decoded source sound frame gap interval fell outside the "
                "complete decoded run"
            )
        if previous_gap_end is not None and gap_start < previous_gap_end - frame_tol:
            return held("the decoded source sound frame gaps were out of order")
        previous_gap_end = gap_end
        gap_total += gap_end - gap_start
    overlap_total = Fraction(0)
    for overlap_start, overlap_end in overlaps:
        if overlap_end <= overlap_start:
            return held("a decoded source sound frame overlap interval was invalid")
        if overlap_start < first_start - frame_tol or overlap_end > end + frame_tol:
            return held(
                "a decoded source sound frame overlap interval fell outside the "
                "complete decoded run"
            )
        overlap_total += overlap_end - overlap_start
    if (
        abs(
            (end - first_start)
            - (total_duration + gap_total - overlap_total)
        )
        > frame_tol
    ):
        return held(
            "the decoded source sound frame span does not match the decoded "
            "sample count and accounted timing edits"
        )

    # Reconcile edits/discard/priming and a nonzero or clipped origin once by
    # dropping only leading samples that start before the movie origin.
    if container_start > first_start:
        if gaps or overlaps:
            return held(
                "a leading sound clip cannot be combined with decoded frame "
                "timing edits in the bounded proof"
            )
        drop_scaled = (container_start - first_start) * source_rate
        drop = (
            -(-drop_scaled.numerator // drop_scaled.denominator)
            if drop_scaled > 0
            else 0
        )
        leading_clipped = True
    else:
        drop = 0
        leading_clipped = False
    if drop >= total_samples:
        return held("no positive sound sample run remains after the movie origin")
    kept_native = total_samples - int(drop)
    origin = first_start + Fraction(int(drop), source_rate)
    frame_end = origin + Fraction(kept_native, source_rate)
    timeline_end = frame_end + gap_total - overlap_total
    if abs(end - timeline_end) > frame_tol:
        return held("the clipped decoded frame run does not end at its decoded samples")

    packet_raw_start = Fraction(audio_packets.min_start_ticks) * audio_tb
    packet_raw_end = Fraction(audio_packets.max_end_ticks) * audio_tb
    if packet_raw_end <= packet_raw_start:
        return held("the presented source sound packets held no positive span")
    packet_start = max(packet_raw_start, container_start)
    if packet_raw_end <= packet_start:
        return held("the presented source sound packets held no positive span")
    origin_tol = frame_tol + (
        Fraction(1, source_rate) if leading_clipped else Fraction(0)
    )
    if abs(origin - packet_start) > origin_tol:
        return held(
            "the first kept decoded source sample does not align with the "
            "presented source sound packet origin"
        )
    packet_span = packet_raw_end - packet_start
    frame_span = timeline_end - origin
    difference = frame_span - packet_span
    span_tol = frame_tol
    explanations = []
    explanation_kind = ""
    disputed_tail = False
    shorter_than_picture = False
    if difference < -span_tol:
        if picture_end is None:
            return held(
                "the decoded source sound ends before the presented sound "
                "packets, and without a proved picture end the disputed tail "
                "cannot be limited"
            )
        picture_exact = Fraction(picture_end)
        boundary = sound_sample_boundary(picture_exact, origin, rate)
        if boundary is None:
            return held(
                "the proved picture end is at or before the sound origin, so "
                "the disputed packet tail cannot be separated"
            )
        if timeline_end < picture_exact:
            shorter_than_picture = True
            explanation_kind = "sound_shorter_than_picture_filled"
            explanations.append(
                "the complete decoded source sound ends at "
                f"{float(timeline_end):.6f} s before the proved picture end at "
                f"{float(picture_exact):.6f} s; the missing sound interval is "
                "filled with silence"
            )
        else:
            disputed_tail = True
            explanation_kind = "disputed_tail_beyond_picture"
            explanations.append(
                "the complete decoded frames cover every sample slot through the "
                f"picture end ({float(timeline_end):.6f} s >= {float(picture_exact):.6f} s); "
                "the presented packet timing continues beyond the picture end "
                "without decoded samples, and that disputed tail cannot affect "
                "the in-picture range"
            )
    elif difference > span_tol:
        last_trim = Fraction(0)
        max_duration = getattr(audio_packets, "max_duration_ticks", None)
        max_end_duration = getattr(
            audio_packets, "max_end_duration_ticks", None
        )
        if (
            max_duration is not None
            and max_end_duration is not None
            and max_duration > max_end_duration
        ):
            last_trim = Fraction(max_duration - max_end_duration) * audio_tb
        padding_allowance = min(SOUND_FRAME_EXACT, last_trim)
        if difference > padding_allowance + span_tol:
            return held(
                "the complete decoded source sound runs past the presented "
                "sound packets beyond the accounted final sound frame, so its "
                "effective timing is contradictory"
            )
        explanation_kind = "decoded_final_frame_padding"
        explanations.append(
            "the decoded final source sound frame extends past the last "
            "presented packet by no more than the accounted final-frame trim "
            "and cannot conceal an in-picture sample interval"
        )
    else:
        if failure_kind == MAPPING_REFUSAL_PACKET_BOUNDARY:
            header_start = getattr(header, "audio_start", None)
            header_duration = getattr(header, "audio_duration", None)
            if (
                header_start is None
                or header_duration is None
                or Fraction(header_duration) <= 0
            ):
                return held(
                    "the refused packet/declaration boundary held no usable "
                    "declared stream origin and final duration to explain"
                )
            explanation_kind = "declared_boundary_contradicted"
            explanations.append(
                "complete decoded frames and presented packets agree on the "
                f"sound run ({float(origin):.6f} s to {float(frame_end):.6f} s) "
                "while the declared stream or container boundary is "
                "contradicted by the complete selected-stream timing and "
                "decoded samples"
            )
        elif gaps or overlaps:
            explanation_kind = "internal_holes_filled"
            explanations.append(
                "complete decoded frames and the presented packet span agree "
                f"on the timed sound run including {len(gaps)} internal hole(s) "
                f"and {len(overlaps)} timestamp overlap(s); the missing sample "
                "slots are filled with silence and overlapped samples are "
                "resolved on the timeline"
            )
        else:
            explanation_kind = "packet_time_base_rounding"
            explanations.append(
                "complete decoded frames and the presented packet span agree "
                "within one stream time-base tick, explaining the old decoded "
                "sample coverage shortfall by time-base rounding reconciled once"
            )

    if not observation.available or observation.samples is None:
        return held(
            observation.problem
            or "the independent normalized source sound sample read was unavailable"
        )
    if observation.samples <= 0:
        return held("the independent normalized source sound read held no real samples")
    observed = Fraction(int(observation.samples))
    observed_rate = getattr(observation, "sample_rate", rate)
    if observed_rate is not None and int(observed_rate) != rate:
        return held(
            "the independent normalized source sound read reported a different "
            "sample rate than the planned normalized rate"
        )
    raw_expected = Fraction(total_samples, source_rate) * rate
    kept_expected = Fraction(kept_native, source_rate) * rate
    conversion_tol = Fraction(NORMALIZED_RATE_TOLERANCE_SAMPLES)
    leading_accounted = False
    if drop == 0:
        if abs(observed - kept_expected) > conversion_tol:
            return held(
                "the independent clean normalized sample read "
                f"({observation.samples} samples at {rate}/s) does not cover "
                "the complete decoded source frame run after rate conversion "
                f"({float(kept_expected):.3f} expected), so decoded sample "
                "coverage remains unexplained"
            )
        kept_normalized = int(observation.samples)
    else:
        matches_kept = abs(observed - kept_expected) <= conversion_tol
        matches_raw = abs(observed - raw_expected) <= conversion_tol
        if matches_kept:
            kept_normalized = int(observation.samples)
        elif matches_raw:
            drop_norm_scaled = (container_start - first_start) * rate
            drop_norm = (
                -(-drop_norm_scaled.numerator // drop_norm_scaled.denominator)
                if drop_norm_scaled > 0
                else 0
            )
            kept_normalized = int(observation.samples) - int(drop_norm)
            if kept_normalized <= 0:
                return held(
                    "the normalized source sound held no samples after the "
                    "leading pre-origin samples were discarded once"
                )
            if abs(Fraction(kept_normalized) - kept_expected) > conversion_tol:
                return held(
                    "the independent clean normalized sample read does not "
                    "match the decoded source frame run after discarding its "
                    "leading pre-origin samples once"
                )
            leading_accounted = True
        else:
            return held(
                "the independent clean normalized sample read "
                f"({observation.samples} samples at {rate}/s) disagrees with "
                "the complete decoded source frame run after exact rate "
                "conversion"
            )
    explanations.append(
        "the independent clean normalized sample read "
        f"({int(observation.samples)} samples at {rate}/s) agrees with the "
        f"complete decoded source frame run ({total_samples} samples at "
        f"{source_rate}/s) after exact rate conversion"
    )
    if leading_clipped:
        if leading_accounted:
            explanations.append(
                "the leading pre-origin sound samples were discarded once on "
                "the common movie timeline"
            )
        else:
            explanations.append(
                "the decoded source run was clipped to the movie origin once "
                "without shifting real sound"
            )
    normalization_end = origin + Fraction(kept_normalized, rate)
    end_tolerance = max(frame_tol, Fraction(1, rate))
    if abs(normalization_end - frame_end) > end_tolerance:
        return held(
            "the normalized source sound run does not end at the complete "
            "decoded source frame end after exact rate conversion"
        )
    if disputed_tail:
        boundary = sound_sample_boundary(
            Fraction(picture_end), origin, rate
        )
        if boundary is None:
            return held(
                "the proved picture end holds no positive sample boundary, so "
                "the disputed packet tail cannot be disregarded"
            )
    if gaps:
        explanations.append(
            f"the complete decoded source sound frames hold {len(gaps)} "
            f"internal hole(s) totalling {float(gap_total):.6f} s, which are "
            "filled with silence"
        )
    if overlaps:
        explanations.append(
            f"the complete decoded source sound frames hold {len(overlaps)} "
            f"timestamp overlap(s) totalling {float(overlap_total):.6f} s, "
            "which are resolved on the timed sample timeline"
        )
    return SoundSourceMapping(
        available=True,
        origin=origin,
        real_samples=int(kept_normalized),
        sample_rate=rate,
        end=normalization_end,
        refusal_kind=failure_kind,
        evidence_route=MAPPING_ROUTE_SOURCE_RANGE,
        explanation="; ".join(explanations),
        explanation_kind=explanation_kind or "fallback_proved",
        fallback_attempted=True,
        gaps=gaps,
        overlaps=overlaps,
    )


@dataclass(frozen=True)
class SoundSourceReadEvidence:
    """The raw bounded probes shared by ordinary and fallback source mapping."""

    header: object
    audio_packets: object
    observation: NormalizedSoundObservation


def _read_sound_source_evidence(
    tool_path: str,
    source_path: str,
    runner: Optional[Callable],
    *,
    sample_rate: int,
):
    """Run the ordinary source probes once, keeping their raw evidence."""
    run = runner or cleanup_engine.run_bounded_cleanup_command
    try:
        header_outcome = run(
            cleanup_engine.build_source_header_command(tool_path, source_path)
        )
        header_status = cleanup_engine.outcome_return_code(header_outcome)
        if header_status != 0:
            return None, _mapping_unavailable(
                "the source sound mapping header read failed "
                f"(status {header_status})",
                MAPPING_REFUSAL_TOOL_READ,
            )
        header = cleanup_engine.source_header_from_outcome(header_outcome)
        if (
            getattr(header, "unsafe", False)
            or getattr(header, "truncated", False)
            or getattr(header, "malformed", False)
        ):
            return None, _mapping_unavailable(
                "the source header report was incomplete or malformed",
                MAPPING_REFUSAL_MALFORMED,
            )
        audio_outcome = run(
            cleanup_engine.build_source_audio_packets_command(
                tool_path, source_path
            )
        )
        audio_status = cleanup_engine.outcome_return_code(audio_outcome)
        if audio_status != 0:
            return None, _mapping_unavailable(
                "the source sound packet read failed "
                f"(status {audio_status})",
                MAPPING_REFUSAL_TOOL_READ,
            )
        audio_packets = cleanup_engine.source_packets_from_outcome(audio_outcome)
        observation_outcome = run(
            cleanup_engine.build_normalized_sound_count_command(
                tool_path, source_path
            )
        )
        observation_status = cleanup_engine.outcome_return_code(
            observation_outcome
        )
        if observation_status != 0:
            observation = NormalizedSoundObservation(
                problem=(
                    "the normalized source sound observation failed "
                    f"(status {observation_status})"
                ),
                sample_rate=sample_rate,
            )
        else:
            try:
                samples = cleanup_engine.normalized_sound_samples_from_outcome(
                    observation_outcome
                )
            except Exception as error:
                samples = None
                problem = (
                    "the normalized source sound observation was unusable "
                    f"({str(error).splitlines()[0] if str(error) else type(error).__name__})"
                )
            else:
                problem = (
                    ""
                    if samples is not None
                    else "the normalized source sound observation reported no sample count"
                )
            observation = NormalizedSoundObservation(
                available=samples is not None,
                problem=problem,
                samples=samples,
                sample_rate=sample_rate,
            )
    except (tool_watchdog.ToolWentSilent, cleanup_engine.MachineToolFault):
        raise
    except Exception as error:
        return None, _mapping_unavailable(
            "the source sound mapping could not be read "
            f"({str(error).splitlines()[0] if str(error) else type(error).__name__})",
            MAPPING_REFUSAL_TOOL_READ,
        )
    return (
        SoundSourceReadEvidence(
            header=header,
            audio_packets=audio_packets,
            observation=observation,
        ),
        None,
    )


def read_sound_source_mapping(
    tool_path: str,
    source_path: str,
    runner: Optional[Callable] = None,
    *,
    sample_rate: int = clip_normalizer.TARGET_AUDIO_SAMPLE_RATE,
) -> SoundSourceMapping:
    """Read the admitted source's exact timing and normalized sample range."""
    evidence, failure = _read_sound_source_evidence(
        tool_path, source_path, runner, sample_rate=sample_rate
    )
    if failure is not None:
        return failure
    return build_sound_source_mapping(
        evidence.header,
        evidence.audio_packets,
        evidence.observation,
        sample_rate=sample_rate,
    )


def read_sound_source_mapping_with_fallback(
    tool_path: str,
    source_path: str,
    runner: Optional[Callable] = None,
    *,
    picture_end=None,
    sample_rate: int = clip_normalizer.TARGET_AUDIO_SAMPLE_RATE,
) -> SoundSourceMapping:
    """Read ordinary source mapping, then one decoded-source fallback probe.

    The ordinary header, presented-packet and clean normalized-count probes run
    once. Only when the ordinary mapping refuses specifically on decoded sample
    coverage or a packet/declaration boundary is one extra complete selected
    stream decoded frame read made; every other refusal returns unchanged.
    """
    evidence, failure = _read_sound_source_evidence(
        tool_path, source_path, runner, sample_rate=sample_rate
    )
    if failure is not None:
        return failure
    ordinary = build_sound_source_mapping(
        evidence.header,
        evidence.audio_packets,
        evidence.observation,
        sample_rate=sample_rate,
    )
    if ordinary.available or ordinary.refusal_kind not in MAPPING_FALLBACK_REFUSALS:
        return ordinary
    run = runner or cleanup_engine.run_bounded_cleanup_command
    try:
        outcome = run(
            cleanup_engine.build_source_audio_frames_command(
                tool_path, source_path
            )
        )
        status = cleanup_engine.outcome_return_code(outcome)
        if status != 0:
            return _mapping_unavailable(
                f"{ordinary.problem}; source-range fallback held: the complete "
                f"decoded source sound read failed (status {status})",
                ordinary.refusal_kind,
                evidence_route=MAPPING_ROUTE_SOURCE_RANGE,
                fallback_attempted=True,
            )
        facts = cleanup_engine.source_audio_frames_from_outcome(outcome)
    except (tool_watchdog.ToolWentSilent, cleanup_engine.MachineToolFault):
        raise
    except Exception as error:
        return _mapping_unavailable(
            f"{ordinary.problem}; source-range fallback held: the complete "
            "decoded source sound report was unusable "
            f"({str(error).splitlines()[0] if str(error) else type(error).__name__})",
            ordinary.refusal_kind,
            evidence_route=MAPPING_ROUTE_SOURCE_RANGE,
            fallback_attempted=True,
        )
    if (
        getattr(facts, "unsafe", False)
        or getattr(facts, "truncated", False)
        or getattr(facts, "malformed", False)
    ):
        return _mapping_unavailable(
            f"{ordinary.problem}; source-range fallback held: the complete "
            "decoded source sound report was incomplete or malformed",
            ordinary.refusal_kind,
            evidence_route=MAPPING_ROUTE_SOURCE_RANGE,
            fallback_attempted=True,
        )
    frames = DecodedSoundFrames(
        available=True,
        problem="",
        seen=bool(getattr(facts, "seen", False)),
        frame_count=int(getattr(facts, "frame_count", 0) or 0),
        total_samples=int(getattr(facts, "total_samples", 0) or 0),
        sample_rate=int(getattr(facts, "sample_rate", 0) or 0),
        first_start=getattr(facts, "first_start", None),
        end=getattr(facts, "end", None),
        total_duration=Fraction(
            getattr(facts, "total_duration", Fraction(0)) or Fraction(0)
        ),
        gap=Fraction(getattr(facts, "gap", Fraction(0)) or Fraction(0)),
        overlap=Fraction(getattr(facts, "overlap", Fraction(0)) or Fraction(0)),
        max_gap=Fraction(
            getattr(facts, "max_gap", Fraction(0)) or Fraction(0)
        ),
        max_overlap=Fraction(
            getattr(facts, "max_overlap", Fraction(0)) or Fraction(0)
        ),
        mixed_rate=bool(getattr(facts, "mixed_rate", False)),
        out_of_order=bool(getattr(facts, "out_of_order", False)),
        gaps=tuple(
            (Fraction(start), Fraction(end))
            for start, end in (getattr(facts, "gaps", ()) or ())
        ),
        gaps_truncated=bool(getattr(facts, "gaps_truncated", False)),
        overlaps=tuple(
            (Fraction(start), Fraction(end))
            for start, end in (getattr(facts, "overlaps", ()) or ())
        ),
        overlaps_truncated=bool(getattr(facts, "overlaps_truncated", False)),
        unsafe=bool(getattr(facts, "unsafe", False)),
    )
    return build_sound_source_fallback_mapping(
        evidence.header,
        evidence.audio_packets,
        evidence.observation,
        frames,
        failure_kind=ordinary.refusal_kind,
        original_problem=ordinary.problem,
        picture_end=picture_end,
        sample_rate=sample_rate,
    )


SOUND_CORROBORATION_COVERAGE_TOLERANCE_SAMPLES = 2048
SOUND_CORROBORATION_RMS_TOLERANCE_DB = 3.0
SOUND_CORROBORATION_PEAK_TOLERANCE_DB = 6.0
SOUND_CORROBORATION_ZERO_RATE_RELATIVE_TOLERANCE = 0.25
SOUND_CORROBORATION_ZERO_RATE_ABSOLUTE_TOLERANCE = 0.002
SILENCE_LEVEL_DB = -90.0


@dataclass(frozen=True)
class SoundOverlapObservation:
    """Decoded sound metrics over the real overlap on one artifact."""

    available: bool = False
    problem: str = ""
    samples: Optional[int] = None
    rms_db: Optional[float] = None
    peak_db: Optional[float] = None
    zero_crossings_rate: Optional[float] = None


@dataclass(frozen=True)
class SoundCorroboration:
    """Both decoded overlap observations compared for one correction plan."""

    source: SoundOverlapObservation = SoundOverlapObservation()
    baseline: SoundOverlapObservation = SoundOverlapObservation()
    expected_samples: Optional[int] = None


def _ceil_sample_count(seconds: Fraction, rate: int) -> int:
    scaled = Fraction(seconds) * rate
    return -(-scaled.numerator // scaled.denominator)


def _read_overlap_observation(
    tool_path: str,
    path: str,
    runner: Optional[Callable],
    *,
    start_sample: int,
    end_sample: int,
    normalize: bool,
) -> SoundOverlapObservation:
    run = runner or cleanup_engine.run_bounded_cleanup_command
    try:
        outcome = run(
            cleanup_engine.build_sound_overlap_command(
                tool_path,
                path,
                start_sample=start_sample,
                end_sample=end_sample,
                normalize=normalize,
            )
        )
        status = cleanup_engine.outcome_return_code(outcome)
        if status != 0:
            return SoundOverlapObservation(
                problem=f"the decoded overlap sound probe failed (status {status})"
            )
        facts = cleanup_engine.sound_overlap_from_outcome(outcome)
    except (tool_watchdog.ToolWentSilent, cleanup_engine.MachineToolFault):
        raise
    except Exception as error:
        return SoundOverlapObservation(
            problem=(
                "the decoded overlap sound probe was unusable "
                f"({str(error).splitlines()[0] if str(error) else type(error).__name__})"
            )
        )
    if (
        getattr(facts, "unsafe", False)
        or getattr(facts, "samples", None) is None
        or getattr(facts, "rms_db", None) is None
        or getattr(facts, "peak_db", None) is None
        or getattr(facts, "zero_crossings_rate", None) is None
    ):
        return SoundOverlapObservation(
            problem="the decoded overlap sound probe was incomplete or malformed"
        )
    return SoundOverlapObservation(
        available=True,
        samples=int(facts.samples),
        rms_db=float(facts.rms_db),
        peak_db=float(facts.peak_db),
        zero_crossings_rate=float(facts.zero_crossings_rate),
    )


def read_sound_corroboration(
    tool_path: str,
    source_path: str,
    baseline_path: str,
    mapping: SoundSourceMapping,
    baseline_exact: Optional[ExactEndpoints],
    runner: Optional[Callable] = None,
    *,
    sample_rate: Optional[int] = None,
) -> SoundCorroboration:
    """Decode both artifacts over their real overlap and compare coverage/content."""
    rate = int(sample_rate or mapping.sample_rate)
    if not mapping.available or mapping.origin is None or mapping.real_end is None:
        return SoundCorroboration()
    if baseline_exact is None or not baseline_exact.available:
        return SoundCorroboration()
    if baseline_exact.sound_start is None or baseline_exact.sound_end is None:
        return SoundCorroboration()
    overlap_start = max(baseline_exact.sound_start, mapping.origin)
    overlap_end = min(baseline_exact.sound_end, mapping.real_end)
    if overlap_end <= overlap_start:
        return SoundCorroboration()
    source_start = _ceil_sample_count(overlap_start - mapping.origin, rate)
    source_end = _ceil_sample_count(overlap_end - mapping.origin, rate)
    baseline_start = _ceil_sample_count(
        overlap_start - baseline_exact.sound_start, rate
    )
    baseline_end = _ceil_sample_count(
        overlap_end - baseline_exact.sound_start, rate
    )
    expected = source_end - source_start
    if expected <= 0:
        return SoundCorroboration()
    source = _read_overlap_observation(
        tool_path,
        source_path,
        runner,
        start_sample=source_start,
        end_sample=source_end,
        normalize=True,
    )
    baseline = _read_overlap_observation(
        tool_path,
        baseline_path,
        runner,
        start_sample=baseline_start,
        end_sample=baseline_end,
        normalize=False,
    )
    if (
        source.available
        and baseline.available
        and baseline.samples
        and expected > 0
        and baseline.samples < expected
        and baseline.samples * 10 >= expected * 9
    ):
        common = int(baseline.samples)
        source = _read_overlap_observation(
            tool_path,
            source_path,
            runner,
            start_sample=source_start,
            end_sample=source_start + common,
            normalize=True,
        )
        expected = common
    return SoundCorroboration(
        source=source,
        baseline=baseline,
        expected_samples=expected,
    )


def _db_levels_agree(first: float, second: float, tolerance: float) -> bool:
    first_silent = first <= SILENCE_LEVEL_DB
    second_silent = second <= SILENCE_LEVEL_DB
    if first_silent or second_silent:
        return first_silent and second_silent
    return abs(first - second) <= tolerance


@dataclass(frozen=True)
class SoundCorrectionPlan:
    """The exact sample-addressed tail correction and its effective change.

    ``sample_boundary`` is the new ceiling sample count ``N``. The baseline
    plan is evaluated on the same admitted source and origin, so a different
    command spelling is never mistaken for a meaningful change.
    """

    available: bool = False
    problem: str = ""
    reason_kind: str = ""
    safe_to_write: bool = False
    changed: bool = False
    change_kind: str = ""
    reason: str = ""
    picture_end: Optional[Fraction] = None
    origin: Optional[Fraction] = None
    sample_rate: int = clip_normalizer.TARGET_AUDIO_SAMPLE_RATE
    sample_boundary: Optional[int] = None
    origin_samples: Optional[int] = None
    real_samples: int = 0
    kept_real_samples: int = 0
    trimmed_real_samples: int = 0
    added_silence_samples: int = 0
    baseline_boundary: Optional[int] = None
    baseline_kept_real: int = 0
    baseline_trimmed_real: int = 0
    baseline_added_silence: int = 0
    mapping_route: str = ""
    explanation: str = ""
    explanation_kind: str = ""
    refusal_kind: str = ""
    has_internal_gaps: bool = False
    gaps_filled_samples: int = 0

    @property
    def planned_end(self) -> Optional[Fraction]:
        if self.origin is None or self.sample_boundary is None:
            return None
        return self.origin + Fraction(self.sample_boundary, self.sample_rate)


def _effective_sound_plan(
    boundary: int, real_samples: int
) -> Tuple[int, int, int, int]:
    """Return effective ``(boundary, kept real, trimmed real, added silence)``."""
    kept = min(max(real_samples, 0), boundary)
    trimmed = max(0, real_samples - boundary)
    added = max(0, boundary - real_samples)
    return (int(boundary), int(kept), int(trimmed), int(added))


def _gap_seconds_within(
    gaps: Tuple[Tuple[Fraction, Fraction], ...],
    start: Fraction,
    end: Fraction,
) -> Fraction:
    """Return the sound-hole time that overlaps ``[start, end]``."""
    total = Fraction(0)
    if end <= start:
        return total
    for gap_start, gap_end in gaps:
        low = max(gap_start, start)
        high = min(gap_end, end)
        if high > low:
            total += high - low
    return total


def _effective_gap_plan(
    *,
    origin: Fraction,
    real_samples: int,
    rate: int,
    gaps: Tuple[Tuple[Fraction, Fraction], ...],
    boundary: int,
    end_time: Fraction,
    fill_gaps: bool,
    overlaps: Tuple[Tuple[Fraction, Fraction], ...] = (),
) -> Tuple[int, int, int, int]:
    """Return effective tuple when decoded sound has internal timing edits.

    With ``fill_gaps`` the writer restores each hole with silence and resolves
    overlapped frames on the timed sample timeline, so the effective output
    boundary is the planned ``boundary``. Without it the ordinary copy writes
    only decoded samples, so holes and overlaps remove sample slots from the
    output boundary.
    """
    gap_samples = _ceil_sample_count(
        _gap_seconds_within(gaps, origin, end_time), rate
    )
    overlap_samples = _ceil_sample_count(
        _gap_seconds_within(overlaps, origin, end_time), rate
    )
    effective_real = max(0, int(real_samples) - int(overlap_samples))
    available = max(0, int(boundary) - int(gap_samples))
    kept = min(effective_real, available)
    trimmed = max(0, effective_real - kept)
    if fill_gaps:
        added = max(0, int(boundary) - kept)
        output_boundary = int(boundary)
    else:
        added = max(0, available - kept)
        output_boundary = kept + added
    return (output_boundary, int(kept), int(trimmed), int(added))


def _corroborate_sound_mapping(
    mapping: SoundSourceMapping,
    baseline_exact: Optional[ExactEndpoints],
    corroboration: Optional[SoundCorroboration] = None,
) -> Optional[str]:
    """Return why the baseline does not corroborate the mapping, or ``None``."""
    if baseline_exact is None or not baseline_exact.available:
        return (
            "the baseline artifact's exact endpoints were unavailable, so its "
            "real sound overlap could not corroborate the mapping"
        )
    if baseline_exact.sound_start is None or baseline_exact.sound_end is None:
        return "the baseline artifact held no exact sound endpoints"
    tolerance = max(
        SOURCE_TIME_SLOP,
        baseline_exact.sound_time_base or Fraction(1, mapping.sample_rate),
    )
    if abs(baseline_exact.sound_start - mapping.origin) > tolerance:
        return (
            "the baseline sound starts at "
            f"{float(baseline_exact.sound_start):.9f} s where the admitted "
            f"source maps its first sample to {float(mapping.origin):.9f} s, "
            "so the sound origin cannot be preserved"
        )
    real_end = mapping.real_end
    if real_end is None:
        return "the admitted source mapping held no real sample end"
    overlap = min(baseline_exact.sound_end, real_end) - max(
        baseline_exact.sound_start, mapping.origin
    )
    if overlap <= 0:
        return (
            "the baseline artifact carries no overlapping real sound to "
            "corroborate the mapped sample range"
        )
    if corroboration is None:
        return (
            "the baseline artifact's decoded sound coverage and content were "
            "not verified over its real sound overlap"
        )
    source = corroboration.source
    baseline = corroboration.baseline
    if not source.available:
        return (
            "the admitted source's decoded sound over the overlap could not be "
            f"verified ({source.problem or 'unavailable'})"
        )
    if not baseline.available:
        return (
            "the baseline artifact's decoded sound over the overlap could not "
            f"be verified ({baseline.problem or 'unavailable'})"
        )
    expected = corroboration.expected_samples
    if expected is None or expected <= 0:
        return "the overlap held no positive decoded sample range"
    for label, observation in (
        ("admitted source", source),
        ("baseline artifact", baseline),
    ):
        if observation.samples is None or abs(observation.samples - expected) > (
            SOUND_CORROBORATION_COVERAGE_TOLERANCE_SAMPLES
        ):
            return (
                f"the {label}'s decoded sound coverage was "
                f"{observation.samples} samples where the overlap holds "
                f"{expected}, so its coverage does not agree"
            )
    if not _db_levels_agree(
        float(source.rms_db), float(baseline.rms_db),
        SOUND_CORROBORATION_RMS_TOLERANCE_DB,
    ):
        return (
            "the baseline artifact's decoded sound level over the overlap "
            f"({baseline.rms_db:.2f} dB RMS) does not agree with the admitted "
            f"source ({source.rms_db:.2f} dB RMS)"
        )
    if not _db_levels_agree(
        float(source.peak_db), float(baseline.peak_db),
        SOUND_CORROBORATION_PEAK_TOLERANCE_DB,
    ):
        return (
            "the baseline artifact's decoded peak level over the overlap "
            f"({baseline.peak_db:.2f} dB) does not agree with the admitted "
            f"source ({source.peak_db:.2f} dB)"
        )
    source_rate = float(source.zero_crossings_rate)
    baseline_rate = float(baseline.zero_crossings_rate)
    rate_tolerance = max(
        SOUND_CORROBORATION_ZERO_RATE_ABSOLUTE_TOLERANCE,
        SOUND_CORROBORATION_ZERO_RATE_RELATIVE_TOLERANCE
        * max(abs(source_rate), abs(baseline_rate)),
    )
    if abs(source_rate - baseline_rate) > rate_tolerance:
        return (
            "the baseline artifact's decoded sound content over the overlap "
            f"(zero-crossing rate {baseline_rate:.6f}) does not agree with the "
            f"admitted source ({source_rate:.6f})"
        )
    return None


def build_sound_correction_plan(
    mapping: SoundSourceMapping,
    picture_end: Fraction,
    baseline_target_seconds,
    baseline_exact: Optional[ExactEndpoints],
    *,
    sample_rate: Optional[int] = None,
    corroboration: Optional[SoundCorroboration] = None,
) -> SoundCorrectionPlan:
    """Plan one exact tail correction and compare it with the baseline plan."""
    rate = int(sample_rate or mapping.sample_rate)
    if not mapping.available or mapping.origin is None:
        return SoundCorrectionPlan(
            reason_kind="mapping_unavailable",
            problem=mapping.problem or "the admitted sound mapping was unavailable",
            reason=mapping.problem or "the admitted sound mapping was unavailable",
            sample_rate=rate,
            mapping_route=mapping.evidence_route,
            explanation=mapping.explanation,
            explanation_kind=mapping.explanation_kind,
            refusal_kind=mapping.refusal_kind,
        )
    origin = mapping.origin
    real = int(mapping.real_samples)
    gap_intervals = tuple(mapping.gaps or ())
    overlap_intervals = tuple(mapping.overlaps or ())
    has_edits = bool(gap_intervals or overlap_intervals)
    picture_exact = Fraction(picture_end)
    boundary = sound_sample_boundary(picture_exact, origin, rate)
    if boundary is None:
        return SoundCorrectionPlan(
            reason_kind="invalid_boundary",
            problem=(
                "the proved picture end is at or before the sound origin, so "
                "no positive sample count exists"
            ),
            reason=(
                "the proved picture end is at or before the sound origin, so "
                "no positive sample count exists"
            ),
            picture_end=picture_exact,
            origin=origin,
            sample_rate=rate,
            real_samples=real,
            mapping_route=mapping.evidence_route,
            explanation=mapping.explanation,
            explanation_kind=mapping.explanation_kind,
            refusal_kind=mapping.refusal_kind,
        )
    origin_scaled = origin * rate
    origin_sample: Optional[int] = None
    if origin_scaled.denominator == 1:
        origin_sample = int(origin_scaled)
    kept = min(real, boundary)
    trimmed = max(0, real - boundary)
    added = max(0, boundary - real)
    target = _exact_seconds(baseline_target_seconds)
    base_reason = ""
    reason_kind = ""
    if target is None or target <= 0:
        reason_kind = "unresolved_baseline_plan"
        base_reason = (
            "the baseline sound plan's target was missing or not positive, so "
            "whether the correction changes the effective plan cannot be resolved"
        )
        old_boundary = None
    else:
        old_scaled = (target - origin) * rate
        if old_scaled <= 0:
            reason_kind = "unresolved_baseline_plan"
            base_reason = (
                "the baseline sound target ends at or before the sound origin, "
                "so the old effective sample plan cannot be resolved"
            )
            old_boundary = None
        else:
            old_boundary = -(-old_scaled.numerator // old_scaled.denominator)
            if old_boundary <= 0:
                reason_kind = "unresolved_baseline_plan"
                base_reason = "the baseline sound plan held no positive samples"
                old_boundary = None
            elif abs(target - picture_exact) <= (
                Fraction(1, 1_000_000)
                + (
                    baseline_exact.picture_time_base
                    if baseline_exact is not None
                    and baseline_exact.picture_time_base is not None
                    else Fraction(0)
                )
            ):
                # The writer names its target to six decimal places and the
                # presented picture end is quantized to its tick. A target that
                # is the picture end written in that decimal form is the same
                # plan, not a one-sample tail change from the rounding.
                old_boundary = boundary
    if has_edits:
        new_tuple = _effective_gap_plan(
            origin=origin,
            real_samples=real,
            rate=rate,
            gaps=gap_intervals,
            overlaps=overlap_intervals,
            boundary=boundary,
            end_time=picture_exact,
            fill_gaps=True,
        )
        if old_boundary is not None and target is not None and target > 0:
            old_tuple = _effective_gap_plan(
                origin=origin,
                real_samples=real,
                rate=rate,
                gaps=gap_intervals,
                overlaps=overlap_intervals,
                boundary=old_boundary,
                end_time=target,
                fill_gaps=False,
            )
        else:
            old_tuple = None
        kept, trimmed, added = new_tuple[1], new_tuple[2], new_tuple[3]
    else:
        old_tuple = (
            _effective_sound_plan(old_boundary, real)
            if old_boundary is not None
            else None
        )
        new_tuple = _effective_sound_plan(boundary, real)
    baseline_kept = old_tuple[1] if old_tuple is not None else 0
    baseline_trimmed = old_tuple[2] if old_tuple is not None else 0
    baseline_added = old_tuple[3] if old_tuple is not None else 0
    corroboration_problem = _corroborate_sound_mapping(
        mapping, baseline_exact, corroboration
    )
    if reason_kind == "" and corroboration_problem is not None:
        reason_kind = "baseline_mismatch"
        base_reason = corroboration_problem
    # A kept real sample's start must always lie before the picture endpoint.
    if kept > 0 and origin + Fraction(kept - 1, rate) >= picture_exact:
        reason_kind = "unsafe_boundary"
        base_reason = (
            "the planned boundary would keep a real sample that does not start "
            "within picture time"
        )
    changed = bool(old_tuple is not None and new_tuple != old_tuple)
    if (
        not changed
        and baseline_exact is not None
        and baseline_exact.available
        and baseline_exact.sound_end is not None
    ):
        planned_end = origin + Fraction(boundary, rate)
        sound_tolerance = max(SOURCE_TIME_SLOP, Fraction(1, rate))
        if baseline_exact.sound_end > planned_end + sound_tolerance:
            actual_old_boundary = sound_sample_boundary(
                baseline_exact.sound_end, origin, rate
            )
            if actual_old_boundary is not None:
                old_boundary = actual_old_boundary
                if has_edits:
                    old_tuple = _effective_gap_plan(
                        origin=origin,
                        real_samples=real,
                        rate=rate,
                        gaps=gap_intervals,
                        overlaps=overlap_intervals,
                        boundary=old_boundary,
                        end_time=baseline_exact.sound_end,
                        fill_gaps=False,
                    )
                else:
                    old_tuple = _effective_sound_plan(old_boundary, real)
                baseline_kept = old_tuple[1]
                baseline_trimmed = old_tuple[2]
                baseline_added = old_tuple[3]
                changed = new_tuple != old_tuple
    change_kind = ""
    change_sentence = ""
    if changed and old_tuple is not None:
        if (
            has_edits
            and new_tuple[3] > old_tuple[3]
            and new_tuple[1] >= old_tuple[1]
        ):
            change_kind = "filled_internal_silence"
            change_sentence = (
                f"fills {new_tuple[3] - old_tuple[3]} missing sound sample(s) "
                "with silence at internal holes and the short tail to reach "
                "the proved picture end"
            )
        elif new_tuple[1] > old_tuple[1]:
            change_kind = "retained_in_span_real"
            change_sentence = (
                f"retains {new_tuple[1] - old_tuple[1]} real sample(s) that "
                "start within picture time and the baseline plan omitted"
            )
        elif new_tuple[2] > old_tuple[2]:
            change_kind = "removed_tail"
            change_sentence = (
                f"removes {new_tuple[2] - old_tuple[2]} real sample(s) whose "
                "starts are at or beyond the proved picture end"
            )
        elif new_tuple[3] > old_tuple[3]:
            change_kind = "added_tail_silence"
            change_sentence = (
                f"adds {new_tuple[3] - old_tuple[3]} missing tail silence "
                "sample(s) to reach the proved picture end"
            )
        else:
            change_kind = "removed_tail"
            change_sentence = (
                "removes tail samples whose starts are at or beyond the proved "
                "picture end"
            )
    if reason_kind == "" and not changed:
        reason_kind = "equivalent_plan"
        base_reason = (
            f"the proposed boundary of {boundary} sample(s) already matches the "
            "baseline's effective sound plan, so no different plan was written"
        )
    if (
        reason_kind == ""
        and changed
        and (origin < 0 or origin_sample is None)
    ):
        reason_kind = "unsupported_origin"
        if origin < 0:
            base_reason = (
                "the sound origin is negative on the movie timeline, which the "
                "available writer cannot preserve as a kept-sample origin"
            )
        else:
            base_reason = (
                "the sound origin does not fall on the normalized sample grid, "
                "so the writer cannot preserve the kept sample's origin"
            )
    if (
        reason_kind == ""
        and changed
        and origin_sample is not None
        and origin_sample != 0
    ):
        reason_kind = "unsupported_origin"
        base_reason = (
            "a nonzero sound origin cannot be preserved by the available "
            "writer without relying on default mux shifting, so the route is "
            "left read-only"
        )
    safe = bool(changed and reason_kind == "")
    if safe:
        reason = change_sentence
    else:
        reason = base_reason
    return SoundCorrectionPlan(
        available=True,
        problem="" if safe else reason,
        reason_kind=reason_kind,
        safe_to_write=safe,
        changed=changed,
        change_kind=change_kind,
        reason=reason,
        picture_end=picture_exact,
        origin=origin,
        sample_rate=rate,
        sample_boundary=boundary,
        origin_samples=origin_sample,
        real_samples=real,
        kept_real_samples=kept,
        trimmed_real_samples=trimmed,
        added_silence_samples=added,
        baseline_boundary=old_boundary,
        baseline_kept_real=baseline_kept,
        baseline_trimmed_real=baseline_trimmed,
        baseline_added_silence=baseline_added,
        mapping_route=mapping.evidence_route,
        explanation=mapping.explanation,
        explanation_kind=mapping.explanation_kind,
        refusal_kind=mapping.refusal_kind,
        has_internal_gaps=has_edits,
        gaps_filled_samples=(new_tuple[3] if has_edits else 0),
    )


@dataclass(frozen=True)
class SoundCorrectionGate:
    """Whether all other required rows pass and a kept-sound row refused."""

    allowed: bool = False
    failed_check: str = ""
    reason_kind: str = ""
    reason: str = ""


def gate_sound_correction(
    fixed_verdict,
    day_verdict=None,
    *,
    exact: Optional[ExactEndpoints] = None,
    sound_shape: str = SOUND_KEPT,
    sound_usable: bool = True,
    silence_declared: bool = False,
) -> SoundCorrectionGate:
    """Check every prerequisite before a correction write may be planned."""
    if not sound_usable or sound_shape in (
        SOUND_ABSENT,
        SOUND_BROKEN,
        SOUND_BUILT,
    ) or silence_declared:
        return SoundCorrectionGate(
            reason_kind="sound_unusable",
            reason=(
                f"the admitted sound was measured as '{sound_shape}' "
                f"(usable={sound_usable}), which the kept-sound correction "
                "cannot rewrite"
            ),
        )
    fixed_failures = tuple(
        getattr(fixed_verdict, "failures", ()) or ()
    ) if fixed_verdict is not None else ()
    day_failures = tuple(
        getattr(day_verdict, "failures", ()) or ()
    ) if day_verdict is not None else ()
    other_fixed = [row for row in fixed_failures if row != ROW_F4]
    if other_fixed:
        return SoundCorrectionGate(
            reason_kind="other_required_row",
            failed_check=other_fixed[0],
            reason=(
                f"the Fixed Copy check also failed {other_fixed[0]}, so a "
                "sound rewrite is not authorized"
            ),
        )
    other_day = [row for row in day_failures if row != ROW_D4]
    if other_day:
        return SoundCorrectionGate(
            reason_kind="other_required_row",
            failed_check=other_day[0],
            reason=(
                f"the single-file day check also failed {other_day[0]}, so a "
                "sound rewrite is not authorized"
            ),
        )
    sound_rows = [
        row
        for row in (*fixed_failures, *day_failures)
        if row in (ROW_F4, ROW_D4)
    ]
    if not sound_rows:
        return SoundCorrectionGate(
            reason_kind="no_sound_refusal",
            reason="no sound-end row was refused, so no correction is authorized",
        )
    if exact is None or not getattr(exact, "available", False):
        return SoundCorrectionGate(
            reason_kind="proof_unavailable",
            failed_check=sound_rows[0],
            reason=(
                "the exact presentation proof was unavailable, so a correction "
                "cannot be authorized"
            ),
        )
    unique_rows = []
    for row in sound_rows:
        if row not in unique_rows:
            unique_rows.append(row)
    return SoundCorrectionGate(
        allowed=True,
        failed_check=" and ".join(unique_rows),
        reason="every other required row passed and a sound-end row refused",
    )


@dataclass(frozen=True)
class ReplacementProof:
    """One independent replacement check: ok, unavailable or mismatch."""

    state: str = "unavailable"
    problem: str = ""

    @property
    def ok(self) -> bool:
        return self.state == "ok"


def check_replacement_picture(
    baseline_packets,
    replacement_packets,
    baseline_exact: Optional[ExactEndpoints],
    replacement_exact: Optional[ExactEndpoints],
) -> ReplacementProof:
    """Prove same ordered picture payloads and equivalent effective intervals."""
    if baseline_exact is None or not baseline_exact.available:
        return ReplacementProof(
            "unavailable",
            "the baseline picture's exact intervals were unavailable",
        )
    if replacement_exact is None or not replacement_exact.available:
        return ReplacementProof(
            "unavailable",
            "the replacement picture's exact intervals were unavailable",
        )
    if baseline_packets is None or getattr(baseline_packets, "unsafe", False):
        return ReplacementProof(
            "unavailable", "the baseline picture sequence probe was unavailable"
        )
    if replacement_packets is None or getattr(replacement_packets, "unsafe", False):
        return ReplacementProof(
            "unavailable", "the replacement picture sequence probe was unavailable"
        )
    if not (
        getattr(baseline_packets, "payload_hash_seen", False)
        and getattr(replacement_packets, "payload_hash_seen", False)
    ):
        return ReplacementProof(
            "unavailable",
            "ordered picture payload hashes were unavailable, so the replacement "
            "picture payloads cannot be proved equal",
        )
    if (
        baseline_packets.count != replacement_packets.count
        or baseline_exact.picture_count != replacement_exact.picture_count
    ):
        return ReplacementProof(
            "mismatch",
            "the replacement picture count differs from the baseline",
        )
    tolerance = max(
        SOURCE_TIME_SLOP,
        baseline_exact.picture_time_base or Fraction(0),
        replacement_exact.picture_time_base or Fraction(0),
    )
    if (
        baseline_exact.picture_start is None
        or baseline_exact.picture_end is None
        or replacement_exact.picture_start is None
        or replacement_exact.picture_end is None
        or abs(baseline_exact.picture_start - replacement_exact.picture_start)
        > tolerance
        or abs(baseline_exact.picture_end - replacement_exact.picture_end)
        > tolerance
    ):
        return ReplacementProof(
            "mismatch",
            "the replacement picture's effective presentation intervals differ "
            "from the baseline although the count matches",
        )
    if (
        not baseline_packets.sequence_digest
        or not replacement_packets.sequence_digest
        or baseline_packets.sequence_digest != replacement_packets.sequence_digest
    ):
        return ReplacementProof(
            "mismatch",
            "the replacement picture payload order or effective packet timing "
            "differs from the baseline",
        )
    return ReplacementProof("ok", "")


def check_replacement_sound(
    plan: SoundCorrectionPlan,
    replacement_exact: Optional[ExactEndpoints],
) -> ReplacementProof:
    """Prove the replacement keeps the origin and planned real coverage."""
    if replacement_exact is None or not replacement_exact.available:
        return ReplacementProof(
            "unavailable",
            "the replacement sound's exact presented intervals were unavailable",
        )
    if (
        replacement_exact.sound_start is None
        or replacement_exact.sound_end is None
        or plan.origin is None
        or plan.sample_boundary is None
    ):
        return ReplacementProof(
            "unavailable",
            "the replacement sound's exact presented endpoints were missing",
        )
    tolerance = max(
        SOURCE_TIME_SLOP,
        replacement_exact.sound_time_base or Fraction(0),
        Fraction(1, plan.sample_rate),
    )
    if abs(replacement_exact.sound_start - plan.origin) > tolerance:
        return ReplacementProof(
            "mismatch",
            "the replacement sound does not start at the planned original "
            f"sample origin ({float(replacement_exact.sound_start):.9f} s vs "
            f"{float(plan.origin):.9f} s)",
        )
    actual_span = replacement_exact.sound_end - replacement_exact.sound_start
    planned_span = Fraction(plan.sample_boundary, plan.sample_rate)
    if actual_span < planned_span - tolerance:
        return ReplacementProof(
            "mismatch",
            "the replacement sound's decoded coverage is shorter than the "
            "planned sample boundary and the intended kept real samples",
        )
    if actual_span > planned_span + SOUND_FRAME_EXACT + tolerance:
        return ReplacementProof(
            "mismatch",
            "the replacement sound runs past the planned tail beyond one "
            "explained sound frame",
        )
    return ReplacementProof("ok", "")


@dataclass(frozen=True)
class SoundCorrectionRecord:
    """The deciding evidence for one correction attempt."""

    stage: str = ""
    route: str = ""
    original_refusal: str = ""
    outcome: str = ""
    reason_kind: str = ""
    reason: str = ""
    before_picture_end: Optional[Fraction] = None
    before_sound_end: Optional[Fraction] = None
    after_picture_end: Optional[Fraction] = None
    after_sound_end: Optional[Fraction] = None
    sound_origin: Optional[Fraction] = None
    sample_rate: int = clip_normalizer.TARGET_AUDIO_SAMPLE_RATE
    sample_boundary: Optional[int] = None
    trimmed_samples: int = 0
    added_silence_samples: int = 0
    kept_real_samples: int = 0
    failed_check: str = ""
    detail: str = ""
    source_path: str = ""
    final_path: str = ""
    mapping_route: str = ""
    refusal_cause: str = ""
    explanation: str = ""

    def sentence(self) -> str:
        def seconds(value) -> str:
            return "unavailable" if value is None else f"{float(value):.6f} s"

        parts = [
            f"stage={self.stage or 'unknown'}",
            f"route={self.route or 'unknown'}",
            f"outcome={self.outcome or 'unknown'}",
        ]
        if self.reason_kind:
            parts.append(f"reason_kind={self.reason_kind}")
        parts += [
            f"before picture end={seconds(self.before_picture_end)}",
            f"before sound end={seconds(self.before_sound_end)}",
            f"sound origin={seconds(self.sound_origin)}",
        ]
        if self.sample_boundary is not None:
            parts.append(
                f"planned sample boundary={self.sample_boundary} at "
                f"{self.sample_rate}/s"
            )
        parts.append(
            f"trimmed real samples={self.trimmed_samples} "
            f"added silence samples={self.added_silence_samples} "
            f"kept real samples={self.kept_real_samples}"
        )
        if self.after_picture_end is not None or self.after_sound_end is not None:
            parts.append(
                f"after picture end={seconds(self.after_picture_end)} "
                f"after sound end={seconds(self.after_sound_end)}"
            )
        if self.failed_check:
            parts.append(f"failed check={self.failed_check}")
        if self.reason:
            parts.append(f"reason={self.reason}")
        if self.detail:
            parts.append(f"detail={self.detail}")
        if self.mapping_route:
            parts.append(f"mapping={self.mapping_route}")
        if self.refusal_cause:
            parts.append(f"refusal_cause={self.refusal_cause}")
        if self.source_path:
            parts.append(f"source={self.source_path}")
        if self.final_path:
            parts.append(f"final={self.final_path}")
        if self.explanation:
            parts.append(f"explanation={self.explanation}")
        return "; ".join(parts)


def correction_record_from_plan(
    plan: SoundCorrectionPlan,
    *,
    stage: str,
    route: str,
    original_refusal: str,
    baseline_exact: Optional[ExactEndpoints] = None,
    outcome: str = "held_no_write",
    failed_check: str = "",
    after_exact: Optional[ExactEndpoints] = None,
    detail: str = "",
    source_path: str = "",
    final_path: str = "",
) -> SoundCorrectionRecord:
    """Return one structured record for a held, failed or proved attempt."""
    return SoundCorrectionRecord(
        stage=stage,
        route=route,
        original_refusal=original_refusal,
        outcome=outcome,
        reason_kind=plan.reason_kind,
        reason=plan.reason,
        before_picture_end=(
            baseline_exact.picture_end if baseline_exact is not None else None
        ),
        before_sound_end=(
            baseline_exact.sound_end if baseline_exact is not None else None
        ),
        after_picture_end=(
            after_exact.picture_end if after_exact is not None else None
        ),
        after_sound_end=(
            after_exact.sound_end if after_exact is not None else None
        ),
        sound_origin=plan.origin,
        sample_rate=plan.sample_rate,
        sample_boundary=plan.sample_boundary,
        trimmed_samples=plan.trimmed_real_samples,
        added_silence_samples=plan.added_silence_samples,
        kept_real_samples=plan.kept_real_samples,
        failed_check=failed_check,
        detail=detail,
        source_path=source_path,
        final_path=final_path,
        mapping_route=plan.mapping_route,
        refusal_cause=plan.refusal_kind,
        explanation=plan.explanation,
    )


# ---------------------------------------------------------------------------
# U6: a failing check is measured once more, and the second result decides
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TwiceResult:
    """A check that was measured once, or twice, and what the deciding one said.

    ``verdict`` is the check's own result for the measurement that decided —
    the first when it passed, the second otherwise. ``measurements_taken`` is how
    many readings were needed, so a caller can say whether a file had to be read
    twice without owning that counter itself.
    """

    verdict: CheckResult
    measurements_taken: int = 1

    @property
    def passed(self) -> bool:
        return self.verdict.passed

    @property
    def failures(self) -> Tuple[str, ...]:
        return self.verdict.failures

    @property
    def failed(self) -> str:
        return self.verdict.failed

    @property
    def reason(self) -> str:
        return self.verdict.reason

    @property
    def note(self) -> str:
        return self.verdict.note

    @property
    def measurement(self) -> Optional[object]:
        return self.verdict.measurement


def measure_twice(
    measure: Callable[[], Optional[object]],
    check: Callable[[object], CheckResult],
) -> TwiceResult:
    """Measure once, and again only when the first reading failed.

    ``measure`` takes one reading and returns the numbers, or ``None`` when they
    could not be taken at all. ``check`` judges them.

    A reading that could not be taken is a failed measurement like any other, so
    it is retried once; two unreadable readings are refused by the decode rule
    (U1), because a file nothing can read is not a file a day may contain. The
    second reading is the one carried forward, whatever it says: measuring again
    does not forgive a fault, it refuses to drop a good piece over a bad reading.
    """
    numbers = measure()
    if numbers is None:
        verdict = _unreadable_verdict()
    else:
        verdict = check(numbers)
    if verdict.passed:
        return TwiceResult(verdict=verdict, measurements_taken=1)

    logger.debug(
        f"A check failed on the first reading ({verdict.failed}: "
        f"{verdict.reason}); measuring once more."
    )
    numbers = measure()
    if numbers is None:
        verdict = _unreadable_verdict()
    else:
        verdict = check(numbers)
    return TwiceResult(verdict=verdict, measurements_taken=2)


def _unreadable_verdict() -> CheckResult:
    """Return the verdict for a measurement that could not be taken at all.

    It fails the decode rule, because the decode rule is the one every other rule
    rests on: a file whose picture nobody could read is not a file a day may hold.
    """
    return CheckResult(
        passed=False,
        failures=("U1",),
        reason="it could not be read at all, so its picture could not be counted",
    )


# ---------------------------------------------------------------------------
# Missing Time
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class DroppedPiece:
    """One piece this day did not hold, and the recorded span it really had.

    ``recorded_seconds`` is what the piece's own decode said it held — never a
    difference between two file lengths, and never the stretch it was cut out of.
    A piece that was dropped is exactly what Missing Time is made of.
    """

    name: str
    recorded_seconds: float


def missing_time_seconds(dropped: Sequence[DroppedPiece]) -> float:
    """Return the Missing Time of a day: the recorded span of every dropped piece.

    Summed, because a day can lose several pieces and each of them is owed
    separately. A dead tail — the moment the recorder stopped — is deliberately
    not representable here: nothing after that moment ever existed, so it is never
    Missing Time.
    """
    return sum(piece.recorded_seconds for piece in dropped)


@dataclass(frozen=True)
class DayAccounting:
    """The day's own numbers, in the one way they have to add up.

    ``kept`` is the picture time the day file really holds (its count over 30 on
    the merged path, or its native picture time when copied), ``missing`` is the
    recorded span of every dropped piece, ``sound_only`` is the recorded
    sound-only extension intentionally left out of the day file, and ``dead_tail``
    is the stretch where the recorder stopped. The four terms must equal the
    day's recorded span, to within one picture frame for each Clip — which is
    what :func:`check_day_file` enforces as D7.

    ``source_time_problem`` is non-empty when a healthy contributor's source time
    could not be verified; D7 then refuses the day with that explanation.
    """

    recorded_seconds: float
    kept_seconds: float
    missing_seconds: float
    dead_tail_seconds: float
    sound_only_seconds: float = 0.0
    source_time_problem: str = ""
    rounding_slack_seconds: object = Fraction(0)

    @property
    def accounted_seconds(self) -> float:
        """Return everything the day can explain: kept, missing, sound-only and tail."""
        return (
            self.kept_seconds
            + self.missing_seconds
            + self.dead_tail_seconds
            + self.sound_only_seconds
        )

    @property
    def unaccounted_seconds(self) -> float:
        """Return what none of the four terms explain, as a positive figure."""
        return self.recorded_seconds - self.accounted_seconds


def day_accounting(
    kept_pictures: int,
    dropped: Sequence[DroppedPiece],
    recorded_seconds: float,
    dead_tail_seconds: float = 0.0,
    sound_only_seconds: float = 0.0,
) -> DayAccounting:
    """Return what a day keeps, what it lost, and where the recorder stopped.

    The one arithmetic that makes "a salvaged piece shorter than the damage it
    replaced is a success" measurable rather than a slogan: Missing Time is the
    recorded span of the pieces the day does not hold, a sound-only extension is
    recorded sound the day-file policy intentionally leaves out, a dead tail is
    the moment the recorder stopped, and the four together are the day's recorded
    span.

    ``kept_pictures`` is the day file's picture count, so the kept time is its
    length by definition (a count over 30), never a length read from a decode.
    """
    return DayAccounting(
        recorded_seconds=recorded_seconds,
        kept_seconds=kept_pictures / FRAME_RATE,
        missing_seconds=missing_time_seconds(dropped),
        dead_tail_seconds=dead_tail_seconds,
        sound_only_seconds=sound_only_seconds,
    )


@dataclass(frozen=True)
class Candidate:
    """One piece offered to a day, and what became of it.

    ``measurement`` is the numbers the deciding reading produced, or ``None`` when
    nothing could be measured at all — either way the piece's own recorded span
    still has to be owed if it does not enter. ``verdict`` is the deciding check
    result. ``measurements_taken`` says whether the piece had to be read twice.
    """

    name: str
    recorded_seconds: float
    measurement: Optional[object]
    verdict: CheckResult
    measurements_taken: int = 1

    @property
    def entered(self) -> bool:
        """True when this piece may enter a day."""
        return self.verdict.passed

    @property
    def dropped(self) -> Optional[DroppedPiece]:
        """Return this piece as Missing Time, or ``None`` when it entered.

        A piece that failed its check twice is dropped whole, and its recorded
        span is exactly what the day is owed. A piece that entered is not Missing
        Time: it is in the day.
        """
        if self.entered:
            return None
        return DroppedPiece(
            name=self.name, recorded_seconds=self.recorded_seconds
        )


def admit(
    name: str,
    recorded_seconds: float,
    measure: Callable[[], Optional[object]],
    check: Callable[[object], CheckResult],
) -> Candidate:
    """Offer one piece to a day: measure it twice at most, and record the verdict.

    This is the measure-twice rule joined to the arithmetic that follows it, so
    "a second failure drops the piece into Missing Time" is one decision in one
    place: the deciding reading's verdict says whether the piece enters, and the
    piece's own recorded span (never a difference between two file lengths) is
    what the day is owed when it does not.

    It never raises: a measurement that cannot be taken is a verdict that says so.
    """
    twice = measure_twice(measure, check)
    return Candidate(
        name=name,
        recorded_seconds=recorded_seconds,
        measurement=twice.measurement,
        verdict=twice.verdict,
        measurements_taken=twice.measurements_taken,
    )


def missing_time_of(candidates: Sequence[Candidate]) -> float:
    """Return the Missing Time a set of admitted-or-dropped pieces leaves.

    The recorded span of every dropped piece, summed, and nothing else: a piece
    that entered is in the day, and a dead tail is not a piece that was dropped.
    """
    return missing_time_seconds(
        [piece for piece in (item.dropped for item in candidates) if piece]
    )


# ---------------------------------------------------------------------------
# The one adapter that runs a tool
# ---------------------------------------------------------------------------
# Everything above is arithmetic over numbers a decode reported. This is the only
# place in this module that starts a process, and it does it through the engine's
# own commands and parsers rather than spelling a second decode: the two must
# never disagree about how a picture is counted.

@dataclass(frozen=True)
class PresentationOffsets:
    """Where one file's picture and sound start on its presentation clock."""

    picture_start_seconds: float = 0.0
    sound_start_seconds: float = 0.0
    available: bool = True
    reported: bool = True
    problem: str = ""


def read_presentation_offsets(
    tool_path: str,
    path: str,
    runner: Optional[Callable] = None,
    *,
    sound_present: bool = True,
) -> PresentationOffsets:
    """Read one file's stream start offsets from its exact header timing.

    A decode reports each stream's end relative to that stream's own start, so
    an MP4 edit-list offset on the picture (or the AAC priming offset represented
    by a negative sound start) has to be added back before the two ends can be
    compared on the file's presentation clock. The header probe is read-only;
    a failure here is an unavailable proof, never a guessed zero.
    """
    run = runner or cleanup_engine.run_bounded_cleanup_command
    try:
        outcome = run(cleanup_engine.build_source_header_command(tool_path, path))
        status = cleanup_engine.outcome_return_code(outcome)
        if status != 0:
            return PresentationOffsets(
                available=False,
                reported=True,
                problem=(
                    "the file's presentation timing read failed "
                    f"(status {status})"
                ),
            )
        header = cleanup_engine.source_header_from_outcome(outcome)
    except (tool_watchdog.ToolWentSilent, cleanup_engine.MachineToolFault):
        raise
    except Exception as error:
        return PresentationOffsets(
            available=False,
            reported=True,
            problem=(
                "the file's presentation timing was unavailable "
                f"({str(error).splitlines()[0] if str(error) else type(error).__name__})"
            ),
        )
    if getattr(header, "unsafe", False) or getattr(header, "truncated", False) or getattr(
        header, "malformed", False
    ):
        return PresentationOffsets(
            available=False,
            problem="the file's presentation timing report was incomplete or malformed",
        )
    if not header.format_seen and not header.video_seen and not header.audio_seen:
        return PresentationOffsets(
            available=False,
            reported=False,
            problem="the file's presentation timing records were missing",
        )
    if not header.video_seen or header.video_start is None:
        return PresentationOffsets(
            available=False,
            problem="the picture stream's presentation start was unavailable",
        )
    if sound_present and (not header.audio_seen or header.audio_start is None):
        return PresentationOffsets(
            available=False,
            problem="the sound stream's presentation start was unavailable",
        )
    return PresentationOffsets(
        picture_start_seconds=float(header.video_start),
        sound_start_seconds=(
            float(header.audio_start) if sound_present and header.audio_start is not None else 0.0
        ),
    )


def measure_file(
    tool_path: str,
    path: str,
    runner: Optional[Callable] = None,
    *,
    retimed: bool = False,
    silence_built: bool = False,
    silence_declared: bool = False,
    shape_reader: Optional[Callable] = None,
    sound_reader: Optional[Callable] = None,
    read_presentation_clock: bool = True,
    continuous_picture_clock: bool = False,
) -> Optional[UnitMeasurement]:
    """Decode *path* and return what its pictures and its sound really hold.

    Two separate processes on purpose, because one process answering two
    questions is what let a good picture hide a dead sound: the picture decode is
    taken twice (the file's own count, and the count through the day's 30-a-second
    conversion, which is the number that may enter a day's claim), and the sound
    decode is its own process on the first sound stream.

    ``None`` means the pictures could not be read at all. A sound that would not
    decode is not ``None``: it is a fact carried in the answer, either as built
    silence (when the caller built one) or as broken sound, which the sound rule
    refuses. Faults never raise: a tool that cannot be started is answered the
    same way as a file that cannot be read. The one exception is the watched run
    that fell silent: that is a machine fault the person's step must decide, so it
    travels up untouched rather than being read as a damaged Clip.
    """
    run = runner or cleanup_engine.run_bounded_cleanup_command
    try:
        picture_command = _armed(
            cleanup_engine.build_decoded_facts_command(tool_path, path)
        )
        picture = run(picture_command)
        own = cleanup_engine.decoded_facts_from_outcome(picture)
        picture_status = cleanup_engine.outcome_return_code(picture)
        if own is not None and picture_status not in (0, DAMAGE_STATUS):
            raise cleanup_engine.EvidenceUnavailable(
                "the recording tool's picture report ended with an error "
                f"(status {picture_status})"
            )
        if own is None:
            return None

        converted = run(
            _armed(
                cleanup_engine.build_converted_count_command(
                    tool_path,
                    path,
                    continuous_picture_clock=continuous_picture_clock,
                )
            )
        )
        converted_status = cleanup_engine.outcome_return_code(converted)
        converted_facts = None
        if converted_status in (0, DAMAGE_STATUS):
            converted_facts = cleanup_engine.decoded_facts_from_outcome(converted)
        # A conversion that cannot be read leaves the file's own count standing in,
        # exactly as the engine does, rather than stopping the day. The basis
        # travels with the number so a check never mistakes the stand-in for a
        # proved conversion reference.
        if converted_facts is not None:
            pictures = converted_facts.frame_count
            count_basis = COUNT_BASIS_CONVERTED
        else:
            pictures = own.frame_count
            count_basis = COUNT_BASIS_NATIVE

        # The frame and the codec come from the very decode that counts the
        # pictures: the tool prints the file's own stream line while that decode
        # runs, so no second read is made for them. The caller's own reading wins
        # when it can give one, because it reads the picture a viewer sees: a
        # phone's rotation note turns a stored 1280x720 into an upright 720x1280,
        # and the day's box is fitted to the upright picture. The header's numbers
        # are the fallback — they describe the stored frame, which is exactly right
        # for a day file this program wrote.
        identity = cleanup_engine.picture_identity_from_outcome(converted)

        if sound_reader is not None:
            reading = sound_reader(tool_path, path)
        else:
            sound = run(cleanup_engine.build_sound_facts_command(tool_path, path))
            reading = cleanup_engine.sound_reading_from_outcome(sound)

        frame = None
        if shape_reader is not None:
            try:
                frame = shape_reader(tool_path, path)
            except cleanup_engine.ClipUnreadable:
                raise
            except Exception as error:
                logger.debug(f"The shape of '{path}' could not be read: {error}")
                frame = None
        if frame is None:
            frame = identity.frame
        codec = identity.codec
    except (
        tool_watchdog.ToolWentSilent,
        cleanup_engine.ClipUnreadable,
    ):
        raise
    except Exception as error:  # a tool that cannot be started is not a crash
        logger.warning(f"'{path}' could not be measured: {error}")
        return None

    if silence_built:
        # Silence is built to the picture's own length, so the sound it replaces
        # will end with the pictures by construction. It is only honest when the
        # day note declares it, which the check requires separately.
        shape, sound_seconds = SOUND_BUILT, own.seconds
    elif reading.broken:
        shape, sound_seconds = SOUND_BROKEN, 0.0
    elif reading.needs_silence:
        shape, sound_seconds = SOUND_ABSENT, 0.0
    else:
        shape, sound_seconds = SOUND_KEPT, reading.seconds

    # Always put the two decoded ends on the file's own presentation clock before
    # any check compares them: an MP4 edit-list offset or AAC priming offset can
    # make equal raw ends present 12 ms apart, or make an apparently equal raw
    # pair disagree once the offsets are applied. The probe is therefore
    # unconditional for a kept sound, not triggered only when the raw ends
    # differ. If it fails, for an early or late raw end or an equal pair alike,
    # zero offsets are never trusted to admit the result: the checks report
    # unavailable proof where a missing offset could hide a real gap.
    picture_start_seconds = 0.0
    sound_start_seconds = 0.0
    clock_problem = ""
    if read_presentation_clock and shape == SOUND_KEPT:
        offsets = read_presentation_offsets(
            tool_path, path, run, sound_present=True
        )
        if offsets.available:
            picture_start_seconds = offsets.picture_start_seconds
            sound_start_seconds = offsets.sound_start_seconds
        else:
            clock_problem = offsets.problem

    return UnitMeasurement(
        pictures=pictures,
        recording_seconds=own.seconds,
        sound_seconds=sound_seconds,
        sound=shape,
        own_pictures=own.frame_count,
        silence_declared=silence_declared,
        damaged=picture_status == DAMAGE_STATUS,
        retimed=retimed,
        frame=frame,
        codec=codec,
        count_basis=count_basis,
        picture_start_seconds=picture_start_seconds,
        sound_start_seconds=sound_start_seconds,
        clock_problem=clock_problem,
    )


def _armed(command: Sequence[str]) -> List[str]:
    """Return *command* with the damage detector armed.

    ``-max_error_rate 0`` is the detector: any picture the decoder could not read
    makes the run finish with :data:`DAMAGE_STATUS` while still producing every
    picture it could. Without it the tool tolerates a corrupt region silently and
    exits 0, which is how a short file passes for a whole one.
    """
    return list(command) + ["-max_error_rate", "0"]


def measure_salvaged_piece(
    tool_path: str,
    path: str,
    runner: Optional[Callable] = None,
    *,
    kept_seconds: float,
    silence_built: bool = False,
    silence_declared: bool = False,
    sound_reader: Optional[Callable] = None,
) -> Optional[PieceMeasurement]:
    """Decode one piece cut out of a damaged Clip, and judge it against itself.

    ``kept_seconds`` is the span the cut really kept from the original, which the
    caller knows because it made the cut. Everything else is measured: the piece
    is never compared with the stretch it replaced, only with its own numbers.

    A piece is not converted through the day's grid on its own: it is a clean
    recording in its own right, so its count is asked through the same conversion
    and its own timeline decides whether it agrees with that count.
    """
    try:
        unit = measure_file(
            tool_path,
            path,
            runner,
            silence_built=silence_built,
            silence_declared=silence_declared,
            sound_reader=sound_reader,
        )
    except cleanup_engine.MachineToolFault:
        raise
    except cleanup_engine.ClipUnreadable:
        return None
    if unit is None:
        return None
    return PieceMeasurement(
        pictures=unit.pictures,
        recording_seconds=unit.recording_seconds,
        kept_seconds=kept_seconds,
        sound_seconds=unit.sound_seconds,
        sound=unit.sound,
        silence_declared=unit.silence_declared,
        decode_failures=unit.decode_failures,
        picture_start_seconds=unit.picture_start_seconds,
        sound_start_seconds=unit.sound_start_seconds,
        clock_problem=unit.clock_problem,
    )


def measure_fixed_copy(
    tool_path: str,
    copy_path: str,
    original_path: str,
    runner: Optional[Callable] = None,
    *,
    day_name: str,
    picture_copied: bool = True,
    retimed: bool = False,
    original: Optional[UnitMeasurement] = None,
    day_box: Optional["clip_normalizer.PictureShape"] = None,
    shape_reader: Optional[Callable] = None,
    sound_reader: Optional[Callable] = None,
    continuous_picture_clock: bool = False,
) -> Optional[CopyMeasurement]:
    """Decode a Fixed Copy and its Original, and hand both to the copy check.

    ``day_name`` is the name the copy will take; ``copy_path``'s own name is what
    it was read under, and the name rule compares the two. A copy the tool cannot
    read at all is answered as unreadable rather than as no measurement, because
    that is exactly the fact the name rule has to report.

    ``original`` is the Original's own measurement when the caller already holds
    it — the health read always does — so one Clip is never decoded twice for the
    same numbers. It is measured here when it is not given.

    ``day_box`` is the day's one box, which F6 compares the copy's measured frame
    with. Omitting it asks no shape question at all.
    """
    run = runner or cleanup_engine.run_bounded_cleanup_command
    try:
        copy_unit = measure_file(
            tool_path,
            copy_path,
            run,
            retimed=retimed,
            shape_reader=shape_reader,
            sound_reader=sound_reader,
            continuous_picture_clock=continuous_picture_clock,
        )
    except cleanup_engine.MachineToolFault:
        raise
    except cleanup_engine.ClipUnreadable:
        copy_unit = None
    if original is None:
        try:
            original_unit = measure_file(
                tool_path,
                original_path,
                run,
                shape_reader=shape_reader,
                sound_reader=sound_reader,
                continuous_picture_clock=continuous_picture_clock,
            )
        except cleanup_engine.MachineToolFault:
            raise
        except cleanup_engine.ClipUnreadable:
            return None
    else:
        original_unit = original
    if original_unit is None:
        return None
    if copy_unit is None:
        # A copy that cannot be read is not a crash and not an absence: it is a
        # copy that failed its own check, which is what the answer says.
        empty = UnitMeasurement(
            pictures=0, recording_seconds=0.0, own_pictures=0, retimed=retimed
        )
        return CopyMeasurement(
            copy=empty,
            original=original_unit,
            day_name=day_name,
            read_name=copy_path,
            readable=False,
            picture_copied=picture_copied,
            day_box=day_box,
        )
    return CopyMeasurement(
        copy=copy_unit,
        original=original_unit,
        day_name=day_name,
        read_name=copy_path,
        picture_copied=picture_copied,
        day_box=day_box,
    )


def measure_day_file(
    tool_path: str,
    path: str,
    runner: Optional[Callable] = None,
    *,
    pieces: Sequence[PieceVerdict],
    groups_joined: int,
    recorded_seconds: float,
    kept_seconds: float,
    missing_seconds: float = 0.0,
    dead_tail_seconds: float = 0.0,
    sound_only_seconds: float = 0.0,
    source_time_problem: str = "",
    rounding_slack_seconds: object = Fraction(0),
    final_name: str = "",
    merged: bool = True,
    day_box: Optional["clip_normalizer.PictureShape"] = None,
    shape_reader: Optional[Callable] = None,
    sound_reader: Optional[Callable] = None,
) -> DayMeasurement:
    """Decode the finished day file and hand it, with its own numbers, to the check.

    The day file is counted through the same 30-a-second conversion its copies
    were written with. That is the count of pictures the file really holds: a
    copying join lays whole copies back to back, and the demuxer's own timestamps
    can overlap at a seam, so a bare decode can report fewer pictures while every
    copy's picture is still there (measured on the example day: a bare decode of
    one four-Clip day reported 3,782 pictures, its conversion 3,786 — the exact
    sum of its copies). The conversion is what the day's claim is compared with.

    What it was built from, how many groups were joined, and the day's own
    accounting all arrive as arguments, because the caller is the one that knows
    them.

    A file that cannot be read at all is answered as unreadable rather than as no
    measurement, so the day's own name rule has a measurement to speak about and a
    step can log one sentence either way.
    """
    run = runner or cleanup_engine.run_bounded_cleanup_command
    try:
        unit = measure_file(
            tool_path,
            path,
            run,
            shape_reader=shape_reader,
            sound_reader=sound_reader,
            # A copying join's own length is judged from the 30 fps count, not
            # from a single-stream edit offset; a single-Clip day proof keeps
            # its native presentation clock and reads the offsets.
            read_presentation_clock=not merged,
        )
    except cleanup_engine.MachineToolFault:
        raise
    except cleanup_engine.ClipUnreadable:
        unit = None
    if unit is None or unit.pictures <= 0:
        return DayMeasurement(
            pictures=0,
            file_seconds=0.0,
            picture_end_seconds=0.0,
            pieces=tuple(pieces),
            groups_joined=groups_joined,
            recorded_seconds=recorded_seconds,
            kept_seconds=kept_seconds,
            missing_seconds=missing_seconds,
            dead_tail_seconds=dead_tail_seconds,
            sound_only_seconds=sound_only_seconds,
            source_time_problem=source_time_problem,
            rounding_slack_seconds=rounding_slack_seconds,
            read_name=path,
            final_name=final_name or path,
            readable=False,
            merged=merged,
            day_box=day_box,
        )

    # The file's length is where its sound ends: every copy's sound is cut at its
    # pictures, so that is the file's own length and never the picture decode's
    # progress end. A file with no sound is as long as its pictures; a file whose
    # sound bytes will not decode has no trustworthy length at all.
    if unit.sound == SOUND_BROKEN:
        file_seconds = 0.0
    elif unit.sound == SOUND_KEPT and unit.sound_seconds > 0.0:
        file_seconds = unit.sound_seconds
    else:
        file_seconds = unit.recording_seconds

    return DayMeasurement(
        pictures=unit.pictures,
        file_seconds=file_seconds,
        picture_end_seconds=unit.recording_seconds,
        pieces=tuple(pieces),
        groups_joined=groups_joined,
        recorded_seconds=recorded_seconds,
        kept_seconds=kept_seconds,
        missing_seconds=missing_seconds,
        dead_tail_seconds=dead_tail_seconds,
        sound_only_seconds=sound_only_seconds,
        source_time_problem=source_time_problem,
        rounding_slack_seconds=rounding_slack_seconds,
        read_name=path,
        final_name=final_name or path,
        readable=True,
        merged=merged,
        day_box=day_box,
        frame=unit.frame,
        codec=unit.codec,
        sound=unit.sound,
        picture_start_seconds=unit.picture_start_seconds,
        sound_start_seconds=unit.sound_start_seconds,
        clock_problem=unit.clock_problem,
        native_pictures=unit.own_pictures if unit.own_pictures is not None else 0,
    )


# ---------------------------------------------------------------------------
# A day file already at the top, proved against the Clips it should hold
# ---------------------------------------------------------------------------
# The one seam both directions of the proof share: a file at the top of a Day
# Folder is judged against the pieces it should consist of. The adoption path
# asks it of a file the note does not name, against the Clips still in the Person
# Folder; the leftover-Originals path asks the same question of a file the note
# already names, against the Clips still lying beside it. Neither direction adds
# a comparison of its own: the count, the length and the sound-end rules are
# :func:`check_day_file`'s.

@dataclass(frozen=True)
class DayFileProof:
    """What one day file at the top of a Day Folder was proved against.

    ``expected_name`` is the name this day would write, or an empty string when
    the name is not part of the question (the leftover-Originals direction, where
    the file is already recorded under its own name). Names compare by their
    exact spelling: a differently cased name belongs to a different person's
    file, even when the filesystem would open either spelling.

    ``verdict`` is :func:`check_day_file`'s own answer, so the picture count, the
    length and the sound end are compared at the one place that owns their bands
    and no caller keeps an allowance of its own. The day's own accounting (D6,
    D7) is zeroed by this proof: what a day file at the top keeps and misses is
    not knowable without building it again, and this proof is the alternative to
    building it.
    """

    expected_name: str
    day_file_name: str
    verdict: CheckResult
    exact_required: bool = False

    @property
    def name_matches(self) -> bool:
        """True when the file carries the name this day would write."""
        if not self.expected_name:
            return True
        return self.day_file_name == self.expected_name

    @property
    def passed(self) -> bool:
        """True only when the name and every comparison agree."""
        return self.name_matches and self.verdict.passed

    @property
    def reason(self) -> str:
        """Return the first fact that stopped this file from being proved."""
        if not self.name_matches:
            return (
                f"its name is not the name this day would write, "
                f'"{self.expected_name}"'
            )
        if self.exact_required and not self.verdict.passed:
            return (
                "the final-name day-file check refused it: "
                f"{self.verdict.reason}"
            )
        return self.verdict.reason


def prove_day_file(
    tool_path: str,
    day_file_path: str,
    pieces: Sequence[PieceVerdict],
    runner: Optional[Callable] = None,
    *,
    expected_name: str = "",
    merged: bool = True,
    groups_joined: int = 1,
    require_exact: bool = False,
    exact_route: Optional[str] = None,
    admitted: Optional[AdmittedExactBasis] = None,
    day_box: Optional["clip_normalizer.PictureShape"] = None,
    recorded_seconds: float = 0.0,
    kept_seconds: float = 0.0,
    missing_seconds: float = 0.0,
    dead_tail_seconds: float = 0.0,
    sound_only_seconds: float = 0.0,
    source_time_problem: str = "",
    rounding_slack_seconds: object = Fraction(0),
    shape_reader: Optional[Callable] = None,
    sound_reader: Optional[Callable] = None,
    coverage_floor: float = COVERAGE_FLOOR,
) -> DayFileProof:
    """Decode a day file at the top and judge it against *pieces*.

    ``pieces`` are the counts the day file has to hold, each one already measured
    the way the build measures what it writes. The count is compared exactly
    (D2), the length against that count over 30 plus the one sound frame each
    join may add (D3), and the sound end against the pictures (D4); the file must
    also be readable under its own name (D5). A file that is not readable at all
    comes back as a failed proof carrying the check's own sentence, never as an
    exception.

    A file whose picture was copied keeps a count of its own, but the conversion
    counts every picture the same way, so a piece's count through the day's
    conversion is the day file's count too. The caller passes the counts the
    build would have written, not a projection from a file length.
    """
    measured = measure_day_file(
        tool_path,
        day_file_path,
        runner,
        pieces=pieces,
        groups_joined=groups_joined,
        recorded_seconds=recorded_seconds,
        kept_seconds=kept_seconds,
        missing_seconds=missing_seconds,
        dead_tail_seconds=dead_tail_seconds,
        sound_only_seconds=sound_only_seconds,
        source_time_problem=source_time_problem,
        rounding_slack_seconds=rounding_slack_seconds,
        final_name=day_file_path,
        merged=merged,
        day_box=day_box,
        shape_reader=shape_reader,
        sound_reader=sound_reader,
    )
    if require_exact and measured.readable:
        exact = read_exact_for_day(
            tool_path,
            day_file_path,
            measured,
            runner,
            route=exact_route,
            admitted=admitted,
        )
        measured = attach_exact_day(measured, exact)
    return DayFileProof(
        expected_name=expected_name,
        day_file_name=clip_names.file_name_of(day_file_path),
        verdict=check_day_file(measured, coverage_floor=coverage_floor),
        exact_required=require_exact,
    )
