"""Builds every video command the pipeline uses, so one format is decided once.

Two jobs live here. First, one target format: H.264 in an MP4, letterboxed to a
720-high landscape box or a 720-wide portrait box depending on how the Clip is
actually shaped, 30 fixed frames per second, square pixels, and AAC at 192k,
48 kHz, stereo, loudness treated. Every command that re-encodes a picture is
built from the constants below, so no later step can re-invent a flag and drift
away from the format a merge depends on. Second, the choice of encoder: the
ladder is tried in order by encoding a few frames for real, because being listed
by the tool proves nothing. On the machine this was written on ``h264_nvenc`` and
``h264_amf`` are both listed and both fail at run time, while ``h264_qsv`` and
``libx264`` succeed.

The module deliberately owns no policy beyond that: it does not decide which
Clips to touch, where scratch files live, whether an output is good enough, or
when a day is finished. It reads no clock; a creation time is handed to every
builder by the caller. It never deletes or renames anything it did not create.
The one process boundary is :func:`run_command`, which tests replace with a
fake, so the command shapes are checked without starting the video tool.

Every command stamps ``creation_time`` explicitly. A plain re-encode drops it
silently, and a short-clip remux drops it unless the metadata is asked for by
hand, so the stamp is never left to a carry-over.
"""

import datetime
import logging
import os
import struct
import subprocess
import tempfile
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# The shape of a picture
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PictureShape:
    """One picture's size, as the pixels that are really there.

    ``width`` and ``height`` are the size a viewer sees, so a Clip a phone stored
    sideways reports the upright shape: the tool turns such a frame before the
    pipeline ever sees it (measured). That matters because the stored numbers say
    "landscape" for a portrait phone Clip, and choosing the box from them would
    produce exactly the wrong frame.
    """

    width: int
    height: int

    @property
    def portrait(self) -> bool:
        """True when the picture stands taller than it is wide.

        The comparison is the whole test, deliberately. A picture's proportions
        can be anything - a phone camera stretched to a wide-looking frame, a
        screen capture of a tall window - so asking whether it is "16:9 enough"
        would answer a question nobody asked and refuse to name half the shapes
        the recorder can meet.
        """
        return self.height > self.width


# ---------------------------------------------------------------------------
# The target format
# ---------------------------------------------------------------------------
# These numbers are the whole point of the module: a person's day is assembled
# from one copy per Clip in this one format and then joined by copying, which is
# only safe when every file matches. They are deliberately not settings. A
# portrait Clip is written portrait, standing
# 720 pixels wide and 1280 tall, because turning it into a wide frame would shrink
# a person standing upright into a stripe with bars down both sides. A Clip that
# does not hold the box's own shape gets black bars, never distortion: the picture
# is fitted inside the box at its real proportions and the leftover space is
# filled with black. A smaller source is scaled up, because uniformity beats
# one-off sharpness.
TARGET_WIDTH = 1280
TARGET_HEIGHT = 720
TARGET_FRAME_RATE = 30
TARGET_VIDEO_CODEC = "h264"
TARGET_VIDEO_PROFILE = "high"
TARGET_CONTAINER = "mp4"
TARGET_AUDIO_CODEC = "aac"
TARGET_AUDIO_BITRATE = "192k"
TARGET_AUDIO_SAMPLE_RATE = 48000
TARGET_AUDIO_CHANNELS = 2

# The two boxes every Clip is fitted into. Which one a Clip gets is decided by its
# own shape, never by the file's name, its settings, or another Clip's shape: one
# person's day has to land in one box, or the pictures cannot be joined.
LANDSCAPE = PictureShape(TARGET_WIDTH, TARGET_HEIGHT)
PORTRAIT = PictureShape(TARGET_HEIGHT, TARGET_WIDTH)

# H.264 High profile is defined over 4:2:0 and 8 bits; the tool's own default
# pixel format for some sources is 4:4:4, and the encoder then refuses the
# profile with "high profile doesn't support 4:4:4". Naming the pixel format
# keeps the two consistent and makes every output match every other one.
TARGET_PIXEL_FORMAT = "yuv420p"

# Square pixels. An anamorphic source keeps its odd pixel shape through a scale
# unless it is squared afterwards, which is why this filter is not optional.
SQUARE_PIXEL_FILTER = "setsar=1"


def picture_chain(box: PictureShape) -> str:
    """Return the filters that put any picture inside *box* without distortion.

    The scale fits the picture inside the box at its own proportions, then the pad
    fills whatever is left with black, centred. So a picture that is not the
    box's shape is letterboxed - black above and below a wide picture in a wide
    box, black beside a narrow one - and never stretched to fill the box. This is
    the "keep ratio" half of the target format, and it is why a source whose
    pixels were stretched wide still comes out looking right.
    """
    return (
        f"scale={box.width}:{box.height}:force_original_aspect_ratio=decrease,"
        f"pad={box.width}:{box.height}:(ow-iw)/2:(oh-ih)/2,"
        f"{SQUARE_PIXEL_FILTER},"
        f"fps={TARGET_FRAME_RATE}"
    )


def box_for(shape: PictureShape) -> PictureShape:
    """Return the target box that keeps *shape*'s orientation at 720p.

    A portrait picture goes in the portrait box, anything else in the wide one.
    This is the one decision the whole pipeline makes from a Clip's shape, so it
    lives here rather than in each caller.
    """
    return PORTRAIT if shape.portrait else LANDSCAPE


def pick_day_box(shapes: Optional[Sequence[PictureShape]]) -> PictureShape:
    """Return the one box a whole file is fitted into.

    The first Clip decides, because a person's day is recorded in one orientation:
    the recorder starts a Clip, and the person keeps holding the phone the same way.
    When a day does mix them, a later Clip is fitted into the same box, so the file
    stays joinable rather than turning half its pictures on their side.

    No shapes at all, or a first Clip whose shape could not be read, means nobody
    measured this file, so it gets the wide box: the shape every command produced
    before a Clip's own shape could be read.
    """
    for shape in shapes or ():
        if shape is not None:
            return box_for(shape)
    return LANDSCAPE


# The wide box's chain, named for callers that only ever want the wide shape: the
# capability probe and the one-Clip normalizer both work on a synthetic wide
# source, so they never need to measure anything.
PICTURE_NORMALIZER = picture_chain(LANDSCAPE)

# The audio chain: the target sample rate first, then exactly two channels, then
# the loudness treatment the re-encode notes already used. The order matters:
# dynaudnorm measures a two-channel signal, not a mono one padded later.
AUDIO_NORMALIZER = (
    f"aresample={TARGET_AUDIO_SAMPLE_RATE},"
    f"aformat=channel_layouts=stereo,"
    f"dynaudnorm=f=10:g=3:m=35"
)

# The container flags every output carries. ``use_metadata_tags`` is the mode
# that keeps arbitrary tag names; the plain mode drops everything it does not
# know. ``faststart`` moves the index to the front of the file, which hardens a
# finished file against a later tail truncation; it costs one extra write of the
# output, so it is used only where a file is finished, never on a scratch group
# that is about to be concatenated.
METADATA_FLAGS = "use_metadata_tags"
FINISHED_METADATA_FLAGS = "use_metadata_tags+faststart"

# The tool named here is the one the rest of the project already records with.
DEFAULT_VIDEO_TOOL = "ffmpeg"

# The trial: three frames of a tiny black source into the null sink. Small
# enough to cost a fraction of a second, real enough that a missing driver
# fails it. The pixel format is part of the trial because the real command names
# it and an encoder that only accepts something else should not be chosen.
PROBE_FRAMES = 3
PROBE_SOURCE = "color=c=black:s=256x144:r=30"
PROBE_PIXEL_FORMAT = TARGET_PIXEL_FORMAT

# The capability check writes a real, very short file, so it needs a signal
# source that is silent rather than absent.
CAPABILITY_AUDIO_SOURCE = f"anullsrc=r={TARGET_AUDIO_SAMPLE_RATE}:cl=stereo"
CAPABILITY_SECONDS = "0.2"
CAPABILITY_FILE_NAME = "capability-probe.mp4"
CAPABILITY_CREATION_TIME = datetime.datetime(2000, 1, 1, 0, 0, 0)

# How the creation time is written into the file. A value without a zone marker
# is read as the machine's own local clock, so the wall clock in a Clip's name
# shows up unchanged in Windows Explorer.
CREATION_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"


# ---------------------------------------------------------------------------
# The encoder ladder
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Encoder:
    """One rung of the ladder: its name, its rank, and its quality spelling.

    The four spellings are the same visual target, roughly two to three megabits
    a second at 720p30 for talking-head content. The tool has no shared quality
    switch, which is exactly why each rung carries its own words in order.
    """

    name: str
    rank: int
    kind: str
    quality_arguments: Tuple[str, ...]

    def video_arguments(self) -> Tuple[str, ...]:
        """Return the whole video block: the encoder, then its quality words."""
        return ("-c:v", self.name) + self.quality_arguments


ENCODER_LADDER: Tuple[Encoder, ...] = (
    Encoder(
        name="h264_nvenc",
        rank=1,
        kind="NVIDIA",
        quality_arguments=(
            "-preset", "p5",
            "-tune", "hq",
            "-rc", "vbr",
            "-cq", "23",
            "-b:v", "0",
            "-profile:v", TARGET_VIDEO_PROFILE,
            "-spatial-aq", "1",
        ),
    ),
    Encoder(
        name="h264_qsv",
        rank=2,
        kind="Intel",
        quality_arguments=(
            "-preset", "medium",
            "-global_quality", "23",
            "-profile:v", TARGET_VIDEO_PROFILE,
        ),
    ),
    Encoder(
        name="h264_amf",
        rank=3,
        kind="AMD",
        quality_arguments=(
            "-quality", "quality",
            "-rc", "cqp",
            "-qp_i", "23",
            "-qp_p", "23",
            "-profile:v", TARGET_VIDEO_PROFILE,
        ),
    ),
    Encoder(
        name="libx264",
        rank=4,
        kind="CPU",
        quality_arguments=(
            "-preset", "medium",
            "-crf", "23",
            "-profile:v", TARGET_VIDEO_PROFILE,
        ),
    ),
)

# The last rung, usable directly by a caller that wants to force the software
# encoder (tests do, so the end-to-end check does not depend on a graphics card).
CPU_ENCODER = ENCODER_LADDER[-1]


class NoEncoderAvailable(Exception):
    """Raised when even the software encoder failed its trial.

    That means the tool itself is broken or missing a build piece, not that this
    machine lacks a graphics card. The caller reports it and stops; there is no
    lower rung to fall back to.
    """


# ---------------------------------------------------------------------------
# The one process boundary
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class CommandOutcome:
    """What a finished command said: its exit status and its own words."""

    return_code: int
    output: str


def run_command(command: Sequence[str]) -> CommandOutcome:
    """Run *command* and return its exit status and combined output.

    This is the only place a process is started. Tests replace this function so
    every command shape can be checked without a video tool on the machine. The
    window flag keeps a console from flashing when the cleanup runs unattended,
    and the input stream is closed because nothing here ever waits for a key.
    """
    completed = subprocess.run(
        list(command),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return CommandOutcome(
        return_code=completed.returncode,
        output=completed.stdout or "",
    )


def has_content(path: str) -> bool:
    """Return True when *path* exists and holds at least one byte.

    One owner for the question every step that writes a file asks before it
    trusts what came out: an empty file is never a result, and a program that
    failed after creating its output leaves exactly that.
    """
    try:
        return os.path.isfile(path) and os.path.getsize(path) > 0
    except OSError:
        return False


def with_progress_report(command: Sequence[str]) -> List[str]:
    """Return *command* asking the tool for its progress report, once.

    The report is the heartbeat the watchdog listens to, so a watched run needs
    it. This module builds every tool command, so the two flags are owned here
    and nowhere else: the watcher asks for the helper rather than knowing a flag.
    A command whose builder already asked for its own report is left exactly as
    it is.
    """
    if "-progress" in command:
        return list(command)
    return [command[0], "-nostats", "-progress", "pipe:1", *list(command[1:])]


def remove_quietly(path: str) -> None:
    """Remove *path* if it is there, and never raise for a file already gone.

    The same rule for every file this program deletes: its own scratch is gone
    either way, and a delete that cannot be taken is a fact to log rather than an
    exception raised out of a step that is already ending.
    """
    try:
        if os.path.isfile(path):
            os.remove(path)
    except OSError as error:
        logger.debug(f"Could not remove '{path}': {error}")


# ---------------------------------------------------------------------------
# Choosing the encoder by trial
# ---------------------------------------------------------------------------
# One answer per run, keyed on the tool path: probing costs a process start and
# the answer cannot change while the tool stays the same. The key is the path
# rather than the encoder name because a second tool (a different build, or a
# test double) must be asked its own question.
_encoder_by_tool = {}


def build_encoder_probe_command(tool_path: str, encoder: Encoder) -> List[str]:
    """Return the trial command for *encoder*.

    Three frames of a tiny black source, no audio, into the null sink: nothing
    is written to disk, so the trial cannot leave a file behind or fail because
    of a full folder. The exit status alone is the answer, because a missing
    driver fails this even though the encoder is listed.
    """
    return [
        tool_path,
        "-hide_banner",
        "-nostdin",
        "-v", "error",
        "-f", "lavfi",
        "-i", PROBE_SOURCE,
        "-frames:v", str(PROBE_FRAMES),
        "-an",
        *encoder.video_arguments(),
        "-pix_fmt", PROBE_PIXEL_FORMAT,
        "-f", "null",
        "-",
    ]


def probe_encoder(tool_path: str, encoder: Encoder, runner=None) -> bool:
    """Return True when *encoder* really encoded the trial frames.

    Only the exit status counts. A message from the tool is logged at debug so a
    surprise can be read afterwards without turning a normal fall back into
    noise.
    """
    run = runner or run_command
    command = build_encoder_probe_command(tool_path, encoder)
    try:
        outcome = run(command)
    except OSError as error:
        logger.debug(f"Could not try the {encoder.kind} encoder: {error}")
        return False

    if outcome.return_code == 0:
        return True

    logger.debug(
        f"The {encoder.kind} encoder ({encoder.name}) failed its trial with "
        f"status {outcome.return_code}: {outcome.output.strip()}"
    )
    return False


def choose_encoder(tool_path: str = DEFAULT_VIDEO_TOOL, runner=None) -> Encoder:
    """Return the first encoder whose trial succeeded, and remember it.

    The ladder is walked in rank order, so a working graphics encoder is always
    preferred over the processor. The answer is cached for the run, keyed on the
    tool path: a probe is never repeated per file. Raises
    :class:`NoEncoderAvailable` when even the software encoder failed, because
    then nothing in the pipeline can work.
    """
    cached = _encoder_by_tool.get(tool_path)
    if cached is not None:
        return cached

    for encoder in ENCODER_LADDER:
        if probe_encoder(tool_path, encoder, runner):
            logger.info(
                f"Video encoding uses the {encoder.kind} encoder "
                f"({encoder.name})."
            )
            _encoder_by_tool[tool_path] = encoder
            return encoder

    raise NoEncoderAvailable(
        "No video encoder worked on this machine: "
        + ", ".join(encoder.name for encoder in ENCODER_LADDER)
        + " were all tried with 3 frames each and all failed."
    )


def reset_encoder_cache() -> None:
    """Forget the remembered encoder, so the next call probes again.

    A run asks once; a test asks many times, and each one needs its own answer.
    Also correct after the tool path's meaning changes, as it does when a
    settings file is pointed at another build.
    """
    _encoder_by_tool.clear()


# ---------------------------------------------------------------------------
# The creation time
# ---------------------------------------------------------------------------

def format_creation_time(moment: datetime.datetime) -> str:
    """Return *moment* as the plain wall clock the file is stamped with.

    No zone marker on purpose: the tool reads a marker-less value as the local
    clock, so the stamp reads back as the same clock time a human sees in the
    Clip's name. A moment carrying a zone is written as that zone's own wall
    clock, which is what a caller holding a zoned moment means.
    """
    return moment.strftime(CREATION_TIME_FORMAT)


def clean_creation_time_tag(value: str) -> str:
    """Return the first part of a creation-time tag read back from a file.

    With ``use_metadata_tags`` the same instant is written twice: once into the
    movie header and once as an ordinary tag, and the tool reads the pair back
    joined by a semicolon. The value before the semicolon is the real one. Any
    other value is returned untouched.
    """
    return value.split(";", 1)[0].strip()


# ---------------------------------------------------------------------------
# What one Clip's own decode proved about its sound
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SoundFacts:
    """What one Clip's own decode proved, in the two facts the builders need.

    ``picture_seconds`` is the length of the picture this sound must end with, as
    it was really measured — never a length times a frame rate. Which
    measurement it is depends on what happens to the picture, and the caller
    knows that and this builder does not:

    * a picture that is re-encoded goes out through the ``fps=30`` conversion, so
      the target is that conversion's own count divided by 30. A 25 fps Clip of
      10.2 seconds becomes 306 pictures, which is 10.2 seconds of the day;
    * a picture that is copied keeps its own frame rate, so the target is that
      Clip's own decoded picture length.

    Never the container's declared duration: the declared duration is a little
    longer than the picture, and padding to it changed the bytes of a healthy
    merge (measured).

    ``has_usable_sound`` is one yes/no the caller decides from its own decode:
    the sound decoded to the end without an error, and it produced more than
    zero seconds. Both halves are needed. Sound whose bytes are garbage decodes
    to a plausible length and then fails, and padding such a stream is what
    kills a whole merge, so the caller must never answer yes for it.
    """

    picture_seconds: float
    has_usable_sound: bool


def sound_chain(sound: SoundFacts) -> str:
    """Return the sound filter chain for a Clip whose sound is usable.

    ``apad=whole_dur=<picture seconds>`` means "make this sound stream at least
    this long": on a sound that stopped early it appends exactly the missing
    time.

    ``atrim=end=<picture seconds>`` is the other half, and it is what keeps the
    join honest. A Clip ends where its pictures end; sound that outruns them has
    no picture to play against and must not stretch the day's timeline. Measured:
    thirteen seconds of sound beside ten seconds of pictures made two groups of
    ten and five seconds of pictures join into a picture stream eighteen seconds
    long, with a three-second hole; cut at the pictures, the same two groups join
    into fifteen seconds with no hole. In the ordinary case the cut removes only
    the encoder's own tail padding, never more than one sound frame (21.333 ms).

    The pad and the cut sit in each Clip's own chain, never on the group after
    the Clips were joined: inside a group the Clips' sounds run back to back, so
    one Clip's overrun would push every later Clip's sound forward.

    The padding comes AFTER the project's own normalizer, so the loudness
    treatment only ever sees sound that was really recorded.
    """
    target = sound.picture_seconds
    return (
        f"{AUDIO_NORMALIZER},apad=whole_dur={target:.6f},atrim=end={target:.6f}"
    )


def silent_sound_input(sound: SoundFacts) -> List[str]:
    """Return the synthetic input that stands in for a Clip with no usable sound.

    The length lives in the source string itself, so it cannot drift away from
    the graph that refers to it. The target rate and the stereo layout are named
    here, so the synthetic stream already matches what the merge expects. It is
    built at exactly the picture's measured length, so it needs no pad and no
    cut of its own.
    """
    return [
        "-f", "lavfi",
        "-i", (
            f"anullsrc=r={TARGET_AUDIO_SAMPLE_RATE}"
            f":cl=stereo:d={sound.picture_seconds:.6f}"
        ),
    ]


def black_picture_input(picture_seconds: float, box: PictureShape) -> List[str]:
    """Return the synthetic input a black picture is built from.

    The box's own size, the day's rate, and a length on the day's own grid, so
    the picture this source yields is exactly the count the day will hold. It is
    the picture side's mirror of :func:`silent_sound_input`: a placeholder built
    at the length of the material it stands beside, never a stretch of it.
    """
    frames = max(1, int(round(picture_seconds * TARGET_FRAME_RATE)))
    length = frames / TARGET_FRAME_RATE
    return [
        "-f", "lavfi",
        "-i", (
            f"color=c=black:s={box.width}x{box.height}"
            f":r={TARGET_FRAME_RATE}:d={length:.6f}"
        ),
    ]


# ---------------------------------------------------------------------------
# Command builders
# ---------------------------------------------------------------------------

def filter_chain_for_input(
    index: int,
    sound: Optional[SoundFacts] = None,
    silent_input: Optional[int] = None,
    box: Optional[PictureShape] = None,
) -> str:
    """Return the normalizer chains for one copy input, already labelled.

    A copy is written from exactly one Clip, but its picture and sound still need
    their own labels, so the graph has the same shape the old filter merge gave
    each of its inputs. Keeping the shape here means a copy cannot quietly use a
    different chain than another caller's.

    *sound* is what this Clip's own decode proved. ``None`` means no facts were
    handed in, so the chain is exactly today's: the Clip's own sound through the
    normalizer with no length matched to it. That keeps a caller that knows
    nothing about sound on the old graph, byte for byte.

    *silent_input* is the tool input number of the synthetic silent source that
    replaces this Clip's sound, or ``None`` when the Clip keeps its own. The
    silent source is already exactly the picture's length, so it needs no
    ``apad``; it does go through the same sound chain, because the picture's
    sound must arrive in one shape by construction rather than by coincidence.

    *box* is the target size this input must come out as. ``None`` means the wide
    box, which is what every caller got before a Clip's own shape could be read.
    """
    if sound is None:
        audio = f"[{index}:a]{AUDIO_NORMALIZER}[a{index}]"
    elif silent_input is None:
        audio = f"[{index}:a]{sound_chain(sound)}[a{index}]"
    else:
        audio = f"[{silent_input}:a]{AUDIO_NORMALIZER}[a{index}]"
    return f"[{index}:v]{picture_chain(box or LANDSCAPE)}[v{index}];{audio}"


def build_normalize_command(
    source_path: str,
    output_path: str,
    creation_time: datetime.datetime,
    encoder: Optional[Encoder] = None,
    tool_path: str = DEFAULT_VIDEO_TOOL,
    runner=None,
    shape: Optional[PictureShape] = None,
) -> List[str]:
    """Return the command that turns one Clip into the target format.

    Any resolution and any frame rate come out at 30 frames per second, letterboxed
    and with square pixels, in the box this Clip's own orientation calls for: the
    wide box for a wide picture, the portrait box for a portrait one. A picture
    that is not the box's own proportions is fitted inside it with black bars, so
    nothing is ever stretched. The sound comes out as AAC 192k, 48 kHz, stereo,
    loudness treated. The picture is re-encoded, which is the accepted price of one
    uniform file per person-day.

    *encoder* is the rung chosen once per run; it is looked up when omitted. The
    creation time is stamped explicitly and the metadata is asked for by hand,
    because a re-encode drops it otherwise. Omitting *shape* gives the wide box,
    which is what a caller that never measured its Clip gets.
    """
    chosen = encoder or choose_encoder(tool_path, runner)
    moment = format_creation_time(creation_time)
    box = box_for(shape) if shape is not None else LANDSCAPE
    return [
        tool_path,
        "-hide_banner",
        "-nostdin",
        "-v", "error",
        "-y",
        "-i", source_path,
        "-filter_complex",
        f"[0:v]{picture_chain(box)}[v];[0:a]{AUDIO_NORMALIZER}[a]",
        "-map", "[v]",
        "-map", "[a]",
        *chosen.video_arguments(),
        "-pix_fmt", TARGET_PIXEL_FORMAT,
        "-c:a", TARGET_AUDIO_CODEC,
        "-b:a", TARGET_AUDIO_BITRATE,
        "-movflags", METADATA_FLAGS,
        "-metadata", f"creation_time={moment}",
        output_path,
    ]


def build_single_clip_command(
    source_path: str,
    output_path: str,
    creation_time: datetime.datetime,
    tool_path: str = DEFAULT_VIDEO_TOOL,
    sound: Optional[SoundFacts] = None,
    shape: Optional[PictureShape] = None,
    encoder: Optional[Encoder] = None,
    runner=None,
) -> List[str]:
    """Return the command that closes one Clip and treats only its sound.

    A day with one Clip has nothing to reconcile with, so re-encoding its
    picture would only lose quality. The remux itself is what closes the file:
    the tool writes a fresh index at the end, which is exactly the part a hard
    kill leaves missing. The picture is copied bit for bit and only the sound is
    re-encoded and loudness treated.

    Only the first picture and the first sound stream are taken, so an extra
    stream inside a Clip can never change the result. ``faststart`` moves the
    index to the front of this finished file; it is not used on scratch files
    that are about to be concatenated, because it costs a second write.

    *sound* carries what this Clip's own decode proved. When it is omitted the
    command is exactly what it always was. When it is given:

    - a usable sound keeps ``0:a:0`` and gains a length-matched ``apad``, which
      is a byte-for-byte no-op on a healthy Clip (measured);
    - a sound that is not usable cannot be mapped at all, so a synthetic silent
      input sized to the picture is added and its sound is mapped instead. Both
      streams are named by position, so nothing is taken on trust.

    *shape* is this Clip's own picture shape. A wide Clip keeps its picture
    untouched, exactly as before: nothing is gained by re-encoding it. A portrait
    Clip is re-encoded into the portrait box instead of being copied, because
    copying it would leave the day's one file in a different shape from every
    other day, and the target format is 720p in the Clip's own orientation. The
    picture is fitted and letterboxed, never stretched, so a portrait picture that
    is not the box's own proportions keeps its true shape with bars beside it.
    Omitting *shape* means nobody measured the Clip, and its picture is copied.
    """
    moment = format_creation_time(creation_time)
    common = [
        tool_path,
        "-hide_banner",
        "-nostdin",
        "-v", "error",
        "-y",
        "-i", source_path,
    ]
    tail = [
        "-c:v", "copy",
        "-c:a", TARGET_AUDIO_CODEC,
        "-b:a", TARGET_AUDIO_BITRATE,
        "-map_metadata", "0",
        "-movflags", FINISHED_METADATA_FLAGS,
        "-metadata", f"creation_time={moment}",
        output_path,
    ]

    if shape is not None and shape.portrait:
        # A portrait day is written portrait, so the picture has to be rebuilt:
        # copying it would keep whatever size the recorder happened to use. This is
        # the one price the portrait orientation costs, and it buys a day file that
        # matches the target format instead of standing outside it.
        chosen = encoder or choose_encoder(tool_path, runner)
        sound_index = 0
        if sound is not None and not sound.has_usable_sound:
            common = [*common, *silent_sound_input(sound)]
            sound_index = 1
        sound_filter = (
            sound_chain(sound)
            if sound is not None and sound.has_usable_sound
            else AUDIO_NORMALIZER
        )
        return [
            *common,
            "-filter_complex",
            f"[0:v]{picture_chain(box_for(shape))}[v];"
            f"[{sound_index}:a]{sound_filter}[a]",
            "-map", "[v]",
            "-map", "[a]",
            *chosen.video_arguments(),
            "-pix_fmt", TARGET_PIXEL_FORMAT,
            "-c:a", TARGET_AUDIO_CODEC,
            "-b:a", TARGET_AUDIO_BITRATE,
            "-map_metadata", "0",
            "-movflags", FINISHED_METADATA_FLAGS,
            "-metadata", f"creation_time={moment}",
            output_path,
        ]

    if sound is None:
        return [
            *common,
            "-map", "0:v:0",
            "-map", "0:a:0",
            "-c:v", "copy",
            "-af", AUDIO_NORMALIZER,
            *tail[2:],
        ]

    if sound.has_usable_sound:
        return [
            *common,
            "-map", "0:v:0",
            "-map", "0:a:0",
            "-c:v", "copy",
            "-af", sound_chain(sound),
            *tail[2:],
        ]

    return [
        *common,
        *silent_sound_input(sound),
        "-map", "0:v:0",
        "-map", "1:a:0",
        "-c:v", "copy",
        "-af", AUDIO_NORMALIZER,
        *tail[2:],
    ]


def build_copy_command(
    source_path: str,
    output_path: str,
    creation_time: datetime.datetime,
    box: PictureShape,
    encoder: Optional[Encoder] = None,
    tool_path: str = DEFAULT_VIDEO_TOOL,
    runner=None,
    sound: Optional[SoundFacts] = None,
) -> List[str]:
    """Return the command that writes one Clip's own copy in the day's format.

    This is the graph the merge always used, with exactly one input: the picture
    is fitted into the day's box, letterboxed and laid on the day's 30-a-second
    grid; the sound is loudness treated and cut where those pictures end. One
    Clip per run is the measured shape that finishes: the same graph fed two
    Clips was measured to stall on every pair of the example day's real Clips,
    while every one-Clip run finished in a few seconds.

    The single-input ``concat`` is kept exactly as the measured copy was written:
    it is a pass-through here, but the numbers were measured with it, so removing
    it would be a change nobody measured. The finished copies are joined later
    by the copying join, never by another filter graph.

    *box* is the day's one box, decided from the first Clip, so a Clip of the
    other orientation is fitted into the day rather than standing outside it.

    *sound* carries what the Clip's own decode proved: a usable sound is padded
    and cut at the picture length; a silent or absent one is replaced by a
    synthetic silent input of that same length, so the sound encoder always
    receives frames. Omitting it builds the chain the old graph built, with no
    length matched to the picture.

    ``METADATA_FLAGS`` is used, not the finished file's flags: a copy is scratch,
    so it does not pay for ``faststart``. The creation time is stamped afresh
    because a re-encode drops it silently.
    """
    chosen = encoder or choose_encoder(tool_path, runner)
    moment = format_creation_time(creation_time)

    inputs: List[str] = ["-i", source_path]
    if sound is not None and not sound.has_usable_sound:
        inputs.extend(silent_sound_input(sound))
        chain = filter_chain_for_input(0, sound, silent_input=1, box=box)
    else:
        chain = filter_chain_for_input(0, sound, box=box)

    return [
        tool_path,
        "-hide_banner",
        "-nostdin",
        "-v", "error",
        "-y",
        *inputs,
        "-filter_complex", ";".join(
            [
                chain,
                "[v0]concat=n=1:v=1:a=0[v]",
                "[a0]concat=n=1:v=0:a=1[a]",
            ]
        ),
        "-map", "[v]",
        "-map", "[a]",
        *chosen.video_arguments(),
        "-pix_fmt", TARGET_PIXEL_FORMAT,
        "-c:a", TARGET_AUDIO_CODEC,
        "-b:a", TARGET_AUDIO_BITRATE,
        "-movflags", METADATA_FLAGS,
        "-metadata", f"creation_time={moment}",
        output_path,
    ]


def build_group_join_command(
    list_path: str,
    output_path: str,
    creation_time: datetime.datetime,
    tool_path: str = DEFAULT_VIDEO_TOOL,
) -> List[str]:
    """Return the command that joins uniform files into one, by copying.

    This is the demuxer list-merge, and it is used only here, on files this
    module produced: one Clip's own copy, or a group of those copies. The demuxer
    was measured to drop frames silently when its inputs differ, so it must never
    see a raw Clip; it is safe on copies because they share one box, one format
    and one time base by construction.

    The streams are copied, so neither the picture nor the sound is encoded a
    second time. ``-xerror`` is deliberately absent: on inputs whose sound starts
    a fraction of a second late, this tool reports a non-monotonic timestamp at
    each seam, and with ``-xerror`` it stops there and writes a truncated file.
    Without it the whole file is written and a full decode proves afterwards that
    every frame is present, which is the check the caller relies on. The finished
    file gets ``faststart`` so its index sits at the front, and the creation time
    is stamped afresh because a copy of metadata never preserves it.
    """
    moment = format_creation_time(creation_time)
    return [
        tool_path,
        "-hide_banner",
        "-nostdin",
        "-v", "error",
        "-y",
        "-f", "concat",
        "-safe", "0",
        "-i", list_path,
        "-c", "copy",
        "-movflags", FINISHED_METADATA_FLAGS,
        "-metadata", f"creation_time={moment}",
        output_path,
    ]


# ---------------------------------------------------------------------------
# Cutting a damaged Clip into pieces, and building silence into one
# ---------------------------------------------------------------------------

# The length of one piece a damaged Clip is cut into. It is a target and not a
# promise: a cutter can only start a piece at a keyframe, so a piece runs from one
# keyframe to the next and is never shorter than this. Its own length is measured
# afterwards, never assumed.
PIECE_SECONDS = 5.0

# How a piece is made self-indexed. The segmented writer ignores a plain
# ``-movflags`` completely: with ``-f segment`` the flags have to travel through
# ``-segment_format_options``, or every piece is written without an index and not
# one of them can be read back ("moov atom not found", measured). The fragmented
# form is what makes each piece complete the moment it is closed, so a piece is
# readable even when the Clip it came from is not.
PIECE_INDEX_FLAGS = "movflags=frag_keyframe+empty_moov"


def build_piece_cut_command(
    tool_path: str, source_path: str, output_pattern: str
) -> List[str]:
    """Return the command that copies *source_path* into self-indexed pieces.

    The picture and the sound are copied, never encoded again: a piece is a slice
    of what was recorded, and re-encoding a slice would lose quality on the part
    that survived. The tools can only begin a piece at a keyframe, so the pieces
    are keyframe-aligned and each of them is measured on its own afterwards; a
    piece that does not hold what it says it holds is dropped by its check.

    The error-skipping flags are the point of cutting a damaged file at all: the
    copier walks past the rotten bytes instead of dying on them. Every piece is
    its own index, so the rot is confined to the piece it lands in and the pieces
    on either side stay readable.

    *output_pattern* carries one ``%03d`` for the tool to fill with the piece's
    number, and the caller reads the files back by that same pattern. Every piece
    a caller writes carries the cleanup's own temporary prefix, so the folder
    reader can never mistake one for a Clip.
    """
    return [
        tool_path,
        "-hide_banner",
        "-nostdin",
        "-v", "error",
        "-y",
        # The input is damaged by definition here: skip the rot, do not stop on
        # it, and do not refuse a packet the demuxer dislikes.
        "-err_detect", "ignore_err",
        "-fflags", "+discardcorrupt",
        "-i", source_path,
        "-map", "0:v:0",
        # A piece of a Clip with no sound stream at all is still a piece.
        "-map", "0:a:0?",
        "-c", "copy",
        "-f", "segment",
        "-segment_time", f"{PIECE_SECONDS:g}",
        "-reset_timestamps", "1",
        "-segment_format", TARGET_CONTAINER,
        "-segment_format_options", PIECE_INDEX_FLAGS,
        output_pattern,
    ]


def build_silent_piece_command(
    tool_path: str,
    source_path: str,
    output_path: str,
    picture_seconds: float,
) -> List[str]:
    """Return the command that gives one piece a sound of built silence.

    This is the sound rescue: a piece whose picture is clean and whose sound is
    rotten enters the day with silence in place of the rot. The silence is built
    at the piece's own measured picture length and the picture is copied
    untouched, so nothing is padded over the rotten bytes: they are simply not
    read. The finished file gets ``faststart``, because it is about to be checked
    under a name and then used as a unit of the day.
    """
    sound = SoundFacts(picture_seconds=picture_seconds, has_usable_sound=False)
    return [
        tool_path,
        "-hide_banner",
        "-nostdin",
        "-v", "error",
        "-y",
        "-i", source_path,
        *silent_sound_input(sound),
        "-map", "0:v:0",
        "-map", "1:a:0",
        "-c:v", "copy",
        "-c:a", TARGET_AUDIO_CODEC,
        "-b:a", TARGET_AUDIO_BITRATE,
        "-movflags", FINISHED_METADATA_FLAGS,
        output_path,
    ]


def build_black_picture_command(
    tool_path: str,
    source_path: str,
    output_path: str,
    picture_seconds: float,
    creation_time: datetime.datetime,
    box: PictureShape,
    encoder: Optional[Encoder] = None,
    runner=None,
) -> List[str]:
    """Return the command that builds a black picture under a Clip's real sound.

    This is the Picture Rescue: a Clip with real sound and no picture that can be
    kept enters the day with a black picture in its place. It is the exact mirror
    of :func:`build_silent_piece_command` - there, a clean picture is kept and
    silence stands in for the sound; here, the real sound is kept and a black
    picture stands in for the picture.

    The black picture is built in *box* (the day's own box), at the day's rate,
    and at the length of the kept sound rounded onto the day's picture grid, so
    the sound is padded or cut to that same length. The result is an ordinary
    unit: the caller checks it, and its copy joins the day like any other.
    """
    chosen = encoder or choose_encoder(tool_path, runner)
    moment = format_creation_time(creation_time)
    frames = max(1, int(round(picture_seconds * TARGET_FRAME_RATE)))
    length = frames / TARGET_FRAME_RATE
    sound = SoundFacts(picture_seconds=length, has_usable_sound=True)
    return [
        tool_path,
        "-hide_banner",
        "-nostdin",
        "-v", "error",
        "-y",
        *black_picture_input(picture_seconds, box),
        "-i", source_path,
        "-filter_complex",
        f"[0:v]{picture_chain(box)}[v];[1:a]{sound_chain(sound)}[a]",
        "-map", "[v]",
        "-map", "[a]",
        *chosen.video_arguments(),
        "-pix_fmt", TARGET_PIXEL_FORMAT,
        "-c:a", TARGET_AUDIO_CODEC,
        "-b:a", TARGET_AUDIO_BITRATE,
        "-movflags", METADATA_FLAGS,
        "-metadata", f"creation_time={moment}",
        output_path,
    ]


def build_sound_only_command(
    source_path: str,
    output_path: str,
    picture_seconds: float,
    creation_time: datetime.datetime,
    tool_path: str = DEFAULT_VIDEO_TOOL,
) -> List[str]:
    """Return the command that keeps one Clip's sound and no picture at all.

    This is the `sound-only` answer of the pictureless-day switch: a day whose
    Clips hold no picture is delivered as a file with sound only, inventing no
    picture. The sound is loudness treated and laid at the length the day would
    have given its black picture, so the day's own timeline is unchanged either
    way. Nothing here names a picture stream, which is the whole point.
    """
    moment = format_creation_time(creation_time)
    sound = SoundFacts(picture_seconds=picture_seconds, has_usable_sound=True)
    return [
        tool_path,
        "-hide_banner",
        "-nostdin",
        "-v", "error",
        "-y",
        "-i", source_path,
        "-map", "0:a:0",
        "-vn",
        "-af", sound_chain(sound),
        "-c:a", TARGET_AUDIO_CODEC,
        "-b:a", TARGET_AUDIO_BITRATE,
        "-movflags", FINISHED_METADATA_FLAGS,
        "-metadata", f"creation_time={moment}",
        output_path,
    ]


# ---------------------------------------------------------------------------
# Reading a picture's own shape
# ---------------------------------------------------------------------------

# The opening of every PNG, and the two numbers that follow it in the header.
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PNG_HEADER_BYTES = 24


def build_picture_shape_command(tool_path: str, path: str) -> List[str]:
    """Return the command that writes one real frame to the output pipe.

    The frame is written as a PNG rather than asked about in words, because the
    tool's own description is a sentence this project refuses to parse. Reading the
    size out of the written image answers "how big is this picture, really" without
    depending on the tool's wording, its language, or its version.

    One frame is enough: a Clip holds one shape throughout, because a re-shape
    mid-recording would already break the merge. The picture stream is named
    first, so an extra stream in the file can never answer instead.

    The tool turns a frame that carries a rotation note, which is what a phone
    writes, so the size read is the size a viewer sees. That is the shape the
    scaling filters will see too, so the box is chosen from the same numbers.
    """
    return [
        tool_path,
        "-hide_banner",
        "-nostdin",
        "-v", "error",
        "-nostats",
        "-i", path,
        "-map", "0:v:0",
        "-frames:v", "1",
        "-f", "image2pipe",
        "-vcodec", "png",
        "-",
    ]


def parse_picture_shape(output: bytes) -> Optional[PictureShape]:
    """Return the size carried by a one-frame PNG, or ``None``.

    Only the header is read: the PNG signature, then the width and height as two
    big-endian numbers. An answer that is not a PNG means the frame never arrived,
    and the caller treats it as "this Clip's shape is unknown" rather than
    guessing one.
    """
    if len(output) < PNG_HEADER_BYTES or not output.startswith(PNG_SIGNATURE):
        return None
    width, height = struct.unpack(">II", output[16:PNG_HEADER_BYTES])
    if width <= 0 or height <= 0:
        return None
    return PictureShape(width=width, height=height)


def read_picture_shape(tool_path: str, source_path: str) -> Optional[PictureShape]:
    """Measure *source_path*'s picture by writing one frame and reading its size.

    This is the only place the pipeline starts a process for its own picture
    bytes rather than a text answer, so the pipe is opened directly here instead
    of through :func:`run_command`, which decodes its output as text. A tool that
    cannot start, or writes nothing, gives ``None``: the caller decides what an
    unreadable picture means for its own kind of Clip.
    """
    try:
        completed = subprocess.run(
            list(build_picture_shape_command(tool_path, source_path)),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError:
        return None
    return parse_picture_shape(completed.stdout or b"")


# ---------------------------------------------------------------------------
# The recording tool's capability
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ToolCapability:
    """Whether the recording tool can do the pipeline's work, and why.

    ``identity`` is whatever the tool says about itself, kept for the human
    reading the report. It is never compared against anything: a build number
    says nothing about which options exist, while a real short encode says
    everything. ``encoder`` is the rung that was chosen, when one was.
    """

    ready: bool
    identity: str
    encoder: Optional[Encoder]
    reason: str


def build_capability_command(
    tool_path: str, encoder: Encoder, output_path: str
) -> List[str]:
    """Return a very short real encode that uses every option the pipeline needs.

    This is the probe a version number cannot replace: the tool has to accept
    the synthetic source, the picture chain, the sound chain, the chosen
    encoder with its quality words, the pixel format, the audio settings, the
    container, and the metadata flags. A tool missing any of them fails here,
    before a single Clip is touched.
    """
    moment = format_creation_time(CAPABILITY_CREATION_TIME)
    return [
        tool_path,
        "-hide_banner",
        "-nostdin",
        "-v", "error",
        "-y",
        "-f", "lavfi",
        "-i", PROBE_SOURCE,
        "-f", "lavfi",
        "-i", CAPABILITY_AUDIO_SOURCE,
        "-t", CAPABILITY_SECONDS,
        "-filter_complex",
        f"[0:v]{PICTURE_NORMALIZER}[v];[1:a]{AUDIO_NORMALIZER}[a]",
        "-map", "[v]",
        "-map", "[a]",
        *encoder.video_arguments(),
        "-pix_fmt", TARGET_PIXEL_FORMAT,
        "-c:a", TARGET_AUDIO_CODEC,
        "-b:a", TARGET_AUDIO_BITRATE,
        "-movflags", METADATA_FLAGS,
        "-metadata", f"creation_time={moment}",
        output_path,
    ]


def _first_line(text: str) -> str:
    """Return the first non-blank line of *text*, or an empty string."""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


def _describe_tool_identity(identity: str) -> str:
    """Return the tool's self-description without the copyright tail."""
    return identity.split(" Copyright", 1)[0].strip()


def probe_recording_tool(
    tool_path: str = DEFAULT_VIDEO_TOOL,
    work_dir: Optional[str] = None,
    runner=None,
) -> ToolCapability:
    """Ask the recording tool to identify itself and to do a real short encode.

    Two questions only, neither about a version number. First, does it answer at
    all, and what does it call itself? Second, can it produce a fraction of a
    second of the target format from a synthetic source? The second answer is
    the one that matters: it fails when a build lacks a filter, an encoder, or a
    flag, which is precisely the failure a human would hit mid-day.

    The probe file is written into *work_dir* (the system temporary folder by
    default) and removed afterwards, so a check never leaves a file in a Day
    Folder. Nothing here raises on a missing or broken tool; the answer says so
    in plain words instead, which is what the preflight reports.
    """
    run = runner or run_command

    try:
        identity_outcome = run([tool_path, "-hide_banner", "-version"])
    except OSError as error:
        return ToolCapability(
            ready=False,
            identity="",
            encoder=None,
            reason=(
                f"the recording tool '{tool_path}' could not be started "
                f"({error})."
            ),
        )
    identity = _describe_tool_identity(_first_line(identity_outcome.output))
    if identity_outcome.return_code != 0 or not identity:
        return ToolCapability(
            ready=False,
            identity=identity,
            encoder=None,
            reason=(
                f"the recording tool '{tool_path}' did not identify itself "
                f"(status {identity_outcome.return_code})."
            ),
        )

    try:
        chosen = choose_encoder(tool_path, runner)
    except NoEncoderAvailable as error:
        return ToolCapability(
            ready=False,
            identity=identity,
            encoder=None,
            reason=f"{error} The recording tool is '{tool_path}'.",
        )

    folder = work_dir or tempfile.mkdtemp(prefix="clip-normalizer-check-")
    makes_its_own_folder = work_dir is None
    probe_path = os.path.join(folder, CAPABILITY_FILE_NAME)
    try:
        os.makedirs(folder, exist_ok=True)
        outcome = run(build_capability_command(tool_path, chosen, probe_path))
        wrote_a_file = os.path.isfile(probe_path) and os.path.getsize(probe_path) > 0
        if outcome.return_code != 0 or not wrote_a_file:
            return ToolCapability(
                ready=False,
                identity=identity,
                encoder=chosen,
                reason=(
                    f"the recording tool '{tool_path}' could not write a short "
                    f"test Clip with the {chosen.kind} encoder (status "
                    f"{outcome.return_code}): {outcome.output.strip()}"
                ),
            )
    except OSError as error:
        return ToolCapability(
            ready=False,
            identity=identity,
            encoder=chosen,
            reason=(
                f"the recording tool '{tool_path}' could not write its test "
                f"Clip ({error})."
            ),
        )
    finally:
        try:
            if os.path.isfile(probe_path):
                os.remove(probe_path)
        except OSError as error:
            logger.debug(f"Could not remove the capability probe file: {error}")
        if makes_its_own_folder:
            try:
                os.rmdir(folder)
            except OSError as error:
                logger.debug(f"Could not remove the capability probe folder: {error}")

    return ToolCapability(
        ready=True,
        identity=identity,
        encoder=chosen,
        reason=f"the recording tool '{tool_path}' is ready.",
    )
