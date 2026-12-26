"""Builds every video command the pipeline uses, so one format is decided once.

Two jobs live here. First, one target format: the day's one **Day Box** in an
MP4 — wide (LONGEST_SIDE x SHORTEST_SIDE), portrait
(SHORTEST_SIDE x LONGEST_SIDE), or square (LONGEST_SIDE x LONGEST_SIDE) for a day
that mixes portrait and wide pictures or holds a shape nobody could read — 30
fixed frames per second, square pixels, and AAC at 192k, 48 kHz, stereo, loudness
treated. The two sides come from the ``LONGEST_SIDE`` and ``SHORTEST_SIDE``
environment variables and default to 1280 and 720. A day of one format is
**stretched** to fill its box (proportions not kept, the whole picture still on
screen); a square day is **fitted** at its true proportions with black bars. Every
command that re-encodes a picture is built
from the constants below, so no later step can re-invent a flag and drift away
from the format a merge depends on. Second, the choice of encoder: the ladder is
walked as two family blocks, H.265 first and the H.264 fallback only when every
H.265 rung failed its real trial, because being listed by the tool proves
nothing. On the machine this was written on ``hevc_qsv`` and ``h264_qsv`` are both
listed and both die at startup, while ``hevc_nvenc``, ``hevc_amf`` and
``libx265`` succeed.

The module deliberately owns no policy beyond that: it does not decide which
Clips to touch, where scratch files live, whether an output is good enough, or
when a day is finished. It reads no clock; a creation time is handed to every
builder by the caller. It never deletes or renames anything it did not create.
Every production Cleanup route drains through :mod:`core.bounded_capture`,
which keeps only bounded records and diagnostics; the explicit test-only legacy
outcome seam lives in :mod:`core.test_seam`, and tests may still inject a fake
runner explicitly so command shapes are checked without starting the video
tool.

Every command stamps ``creation_time`` explicitly. A plain re-encode drops it
silently, and a short-clip remux drops it unless the metadata is asked for by
hand, so the stamp is never left to a carry-over.
"""

import datetime
import logging
import math
import os
import re
import struct
import subprocess
import tempfile
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

from . import bounded_capture
from . import tool_outcome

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

    def matches(self, other: Optional["PictureShape"]) -> bool:
        """True when this picture has exactly *other*'s width and height.

        One owner for the question the one-Clip copy, the Fixed Copy check and the
        day's report all ask: is this picture the Day Box already? A pixel of
        difference is a different picture, because the copying join and the frame
        check both compare exact numbers.
        """
        return (
            other is not None
            and self.width == other.width
            and self.height == other.height
        )


# ---------------------------------------------------------------------------
# The target format
# ---------------------------------------------------------------------------
# These numbers are the whole point of the module: a person's day is assembled
# from one copy per Clip in this one box and then joined by copying, which is
# only safe when every file matches. The two sides are read from the environment
# (LONGEST_SIDE and SHORTEST_SIDE) and default to 1280 and 720. The box is chosen
# once per person-day from the shapes surveyed before anything is written (see
# :func:`pick_day_box`): wide when every counted picture is wide (or nothing was
# counted), portrait when every counted picture stands taller than it is wide,
# and square when the day mixes the two or holds a shape nobody could read. A
# square day takes the longest side for both. A day of one format is stretched
# to fill its box; a square day is fitted at its true proportions with black
# bars, the one day allowed to carry them.
DEFAULT_LONGEST_SIDE = 1280
DEFAULT_SHORTEST_SIDE = 720
LONGEST_SIDE_ENV = "LONGEST_SIDE"
SHORTEST_SIDE_ENV = "SHORTEST_SIDE"
LONGEST_SIDE = DEFAULT_LONGEST_SIDE
SHORTEST_SIDE = DEFAULT_SHORTEST_SIDE
TARGET_WIDTH = LONGEST_SIDE
TARGET_HEIGHT = SHORTEST_SIDE
TARGET_FRAME_RATE = 30
# The codec the day aims for. It is a wish, not a promise: a run that had to walk
# the H.264 fallback block writes H.264, and a lone Clip whose picture is already
# exactly the Day Box is copied untouched and keeps the recorder's own H.264.
TARGET_VIDEO_CODEC = "hevc"
TARGET_VIDEO_PROFILE = "high"
TARGET_HEVC_PROFILE = "main"
TARGET_CONTAINER = "mp4"
TARGET_AUDIO_CODEC = "aac"
TARGET_AUDIO_BITRATE = "192k"
TARGET_AUDIO_SAMPLE_RATE = 48000
TARGET_AUDIO_CHANNELS = 2

# The three boxes a person's day can be written in. Which one a day gets is
# decided once, by the survey, and never Clip by Clip: one person's day file has
# to land in one box, or the pictures cannot be joined.
LANDSCAPE = PictureShape(TARGET_WIDTH, TARGET_HEIGHT)
PORTRAIT = PictureShape(TARGET_HEIGHT, TARGET_WIDTH)
SQUARE = PictureShape(TARGET_WIDTH, TARGET_WIDTH)

# H.264 High profile is defined over 4:2:0 and 8 bits; the tool's own default
# pixel format for some sources is 4:4:4, and the encoder then refuses the
# profile with "high profile doesn't support 4:4:4". Naming the pixel format
# keeps the two consistent and makes every output match every other one.
TARGET_PIXEL_FORMAT = "yuv420p"

# Square pixels. An anamorphic source keeps its odd pixel shape through a scale
# unless it is squared afterwards, which is why this filter is not optional.
SQUARE_PIXEL_FILTER = "setsar=1"

# The two fitting modes one picture chain carries. They differ in exactly one
# step: the black padding after the scale. A day of one format is stretched (the
# scale fills the box exactly, proportions not kept, the whole picture still on
# screen); a square day is fitted (the scale keeps proportions, then black fills
# what is left). The mode is chosen once per person-day from the Day Box, never
# Clip by Clip.
FIT_AND_PAD = "fit-and-pad"
STRETCH = "stretch"


def fitting_mode(box: PictureShape) -> str:
    """Return the fitting mode a day in *box* is written with.

    The square is the only box that never crushes either orientation, so it is
    also the only box that carries black bars. Every other box belongs to a day
    of one format, which is stretched to fill it.
    """
    return FIT_AND_PAD if box.width == box.height else STRETCH


def picture_chain(box: PictureShape, *, fixed_pixel_format: bool = False) -> str:
    """Return the filters that put any picture inside *box*.

    One chain, two modes, and the box alone decides which:

    * **stretch** (a wide or portrait day): the scale fills the box exactly, so
      the picture is reshaped but every part of it is still on screen;
    * **fit-and-pad** (a square day): the scale keeps the picture's proportions
      inside the box and the pad fills whatever is left with black, centred.

    The square-pixel and 30-a-second steps run unchanged in both modes, because
    the copying join depends on them.

    *fixed_pixel_format* names the output pixel format before the rate filter.
    The Windows re-timed clock needs a stable format ahead of ``fps`` so a
    source whose size changes mid-Clip does not reinitialize the filter graph;
    older callers keep their exact chain.
    """
    if fitting_mode(box) == STRETCH:
        scale = f"scale={box.width}:{box.height}"
    else:
        scale = (
            f"scale={box.width}:{box.height}:force_original_aspect_ratio=decrease,"
            f"pad={box.width}:{box.height}:(ow-iw)/2:(oh-ih)/2"
        )
    pixel_format = f"format={TARGET_PIXEL_FORMAT}," if fixed_pixel_format else ""
    return (
        f"{scale},{pixel_format}{SQUARE_PIXEL_FILTER},fps={TARGET_FRAME_RATE},"
        "setpts=PTS-STARTPTS"
    )


def retimed_picture_chain(box: PictureShape) -> str:
    """Return the Windows re-timed picture chain for *box*.

    Its geometry and pixel format are normalised before the single 30 fps clock,
    and that clock is zeroed once at the end. The matching command keeps the
    picture graph alive with ``-reinit_filter:v:0 0`` before the input and lets
    the explicit ``fps`` filter's timestamps reach the writer unchanged.
    """
    return picture_chain(box, fixed_pixel_format=True)


def _retimed_write_command(
    inputs: Sequence[str],
    output_path: str,
    moment: str,
    box: PictureShape,
    encoder: "Encoder",
    sound: Optional["SoundFacts"],
    sound_index: int,
    *,
    movflags: str,
    map_metadata: bool = False,
    hardware_target=None,
) -> List[str]:
    """Build one Windows re-timed write from its owned input arguments."""
    _chosen, video_arguments = _target_arguments(hardware_target)
    if hardware_target is None:
        video_arguments = tuple(encoder.video_arguments())
    sound_filter = (
        sound_chain(sound)
        if sound is not None and sound.has_usable_sound
        else AUDIO_NORMALIZER
    )
    command = [
        *inputs,
        "-filter_complex",
        f"[0:v]{retimed_picture_chain(box)}[v]",
        "-map", "[v]",
        "-map", f"{sound_index}:a:0",
        "-af", sound_filter,
        *video_arguments,
        "-pix_fmt", TARGET_PIXEL_FORMAT,
        "-fps_mode", "passthrough",
        "-c:a", TARGET_AUDIO_CODEC,
        "-b:a", TARGET_AUDIO_BITRATE,
    ]
    if map_metadata:
        command.extend(["-map_metadata", "0"])
    command.extend(
        [
            "-movflags", movflags,
            "-metadata", f"creation_time={moment}",
            output_path,
        ]
    )
    return command


def box_for(shape: PictureShape) -> PictureShape:
    """Return the box a picture of *shape* stands in when nothing else is known.

    A portrait picture goes in the portrait box, anything else in the wide one.
    This is only the fallback for a caller that never surveyed a whole day: the
    day itself is always written in the one box :func:`pick_day_box` chose, so
    every picture of one day lands in the same frame.
    """
    return PORTRAIT if shape.portrait else LANDSCAPE


def pick_day_box(shapes: Optional[Sequence[Optional[PictureShape]]]) -> PictureShape:
    """Return the one box a whole person-day is written in.

    The rule, fixed by the survey and never re-decided Clip by Clip:

    * every counted picture is wide — or nothing at all was counted — gives the
      wide box, LONGEST_SIDE x SHORTEST_SIDE (the day with no picture of its own
      keeps the box every command produced before a shape could be read);
    * every counted picture is portrait gives the portrait box,
      SHORTEST_SIDE x LONGEST_SIDE;
    * a mixture (at least one portrait and at least one wide) gives the square,
      LONGEST_SIDE x LONGEST_SIDE;
    * any counted shape that could not be read gives the square too: an unknown
      shape widens, because the square is the only box that never crushes either
      orientation.

    A picture that is exactly square counts as wide, because the portrait test is
    "stands taller than it is wide" and nothing else. ``None`` entries are the
    shapes the survey could not read; a caller that never surveyed anything
    passes an empty list and gets the wide box.
    """
    counted = list(shapes or ())
    if not counted:
        return LANDSCAPE
    if any(shape is None for shape in counted):
        return SQUARE
    standing = [shape.portrait for shape in counted if shape is not None]
    if all(standing):
        return PORTRAIT
    if not any(standing):
        return LANDSCAPE
    return SQUARE


def _env_side(name: str, default: int) -> int:
    """Read one positive, even side length from *name*, or fall back to *default*."""
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning(
            f"{name} is not a whole number ('{raw}'); using its default {default}."
        )
        return default
    if value <= 0 or value % 2:
        logger.warning(
            f"{name} must be a positive even number ('{raw}'); using its default "
            f"{default}."
        )
        return default
    return value


def refresh_resolution() -> None:
    """Re-read LONGEST_SIDE and SHORTEST_SIDE from the environment and rebuild the boxes.

    Called at import and again after the settings file is loaded, so a value in
    ``.env`` reaches every command builder. An invalid value warns once and keeps
    its default; if the two are given backwards they are swapped with a warning.
    """
    global LONGEST_SIDE, SHORTEST_SIDE, TARGET_WIDTH, TARGET_HEIGHT
    global LANDSCAPE, PORTRAIT, SQUARE, PICTURE_NORMALIZER
    longest = _env_side(LONGEST_SIDE_ENV, DEFAULT_LONGEST_SIDE)
    shortest = _env_side(SHORTEST_SIDE_ENV, DEFAULT_SHORTEST_SIDE)
    if shortest > longest:
        logger.warning(
            f"{SHORTEST_SIDE_ENV} ({shortest}) is larger than {LONGEST_SIDE_ENV} "
            f"({longest}); the two sides were swapped."
        )
        longest, shortest = shortest, longest
    LONGEST_SIDE = longest
    SHORTEST_SIDE = shortest
    TARGET_WIDTH = longest
    TARGET_HEIGHT = shortest
    LANDSCAPE = PictureShape(longest, shortest)
    PORTRAIT = PictureShape(shortest, longest)
    SQUARE = PictureShape(longest, longest)
    PICTURE_NORMALIZER = picture_chain(LANDSCAPE)


refresh_resolution()

# The audio chain: the target sample rate first, then exactly two channels, then
# the loudness treatment the re-encode notes already used. The order matters:
# dynaudnorm measures a two-channel signal, not a mono one padded later.
AUDIO_NORMALIZER = (
    f"aresample={TARGET_AUDIO_SAMPLE_RATE},"
    f"aformat=channel_layouts=stereo,"
    f"dynaudnorm=f=10:g=3:m=35"
)
SOUND_GAP_FILL = "aresample=async=1"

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

# The two families, in the order the walk meets them. "H.265 first" means the run
# must not touch H.264 while any H.265 rung works: family before vendor, so there
# is no per-rung fallthrough.
FAMILY_H265 = "H.265"
FAMILY_H264 = "H.264"


@dataclass(frozen=True)
class Encoder:
    """One rung of the ladder: its family, its name, its rank and its words.

    ``family`` is the codec family the rung belongs to — :data:`FAMILY_H265` or
    :data:`FAMILY_H264` — and it is what the walk is ordered by. Each rung carries
    its exact option list, because the tool has no shared quality switch: a
    hardware rung runs at its maximum preset under the VIDEO_MAXRATE windowed
    ceiling (1000 kbps by default), and the processor rung keeps the visual
    quality number alone by default, deliberately uncapped.
    """

    name: str
    rank: int
    kind: str
    quality_arguments: Tuple[str, ...]
    family: str = FAMILY_H264

    def video_arguments(self) -> Tuple[str, ...]:
        """Return the whole video block: the encoder, then its quality words."""
        return ("-c:v", self.name) + self.quality_arguments


# The ceiling: a rate-control buffer window of about two seconds at the roof, not a
# per-frame cap. Measured: 30-second trials settled at or just under the roof on
# every spelling; a piece shorter than the window may legitimately sit above it,
# which is why no check may ever assert a bitrate or a file size. Both the target
# bitrate and the ceiling come from VIDEO_BITRATE and VIDEO_MAXRATE in the
# environment, defaulting to the old frozen words (800k roof-first target and
# 1000k ceiling, with a 2000k buffer).
DEFAULT_MAXRATE = "1000k"
VIDEO_BITRATE_ENV = "VIDEO_BITRATE"
VIDEO_MAXRATE_ENV = "VIDEO_MAXRATE"
_BITRATE_PATTERN = re.compile(r"^(\d+(?:\.\d+)?)([kKmMgG]?)$")
_BITRATE_MULTIPLIERS = {"": 1, "k": 1000, "m": 1000 ** 2, "g": 1000 ** 3}


def _bitrate_bits(text: str) -> int:
    """Return the bit rate *text* names in bits per second, or raise ValueError."""
    match = _BITRATE_PATTERN.match((text or "").strip())
    if match is None:
        raise ValueError("not a bitrate")
    value = float(match.group(1)) * _BITRATE_MULTIPLIERS[match.group(2).lower()]
    if value <= 0:
        raise ValueError("bitrate must be positive")
    return int(round(value))


def _format_bitrate(bits: int) -> str:
    """Return *bits* in the tool's usual k notation when it divides cleanly."""
    if bits % 1000 == 0:
        return f"{bits // 1000}k"
    return str(bits)


def _read_bitrate_env(name: str, default: Optional[str]):
    """Return ``(text, explicit)`` for one bitrate environment variable."""
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default, False
    try:
        _bitrate_bits(raw)
    except ValueError:
        shown = default if default is not None else "the encoder's own value"
        logger.warning(
            f"Invalid {name} '{raw}': use a positive number with an optional k, "
            f"M or G suffix; using {shown}."
        )
        return default, False
    return raw, True


_ladder_cache = {}


def refresh_video_rates() -> None:
    """Re-read VIDEO_BITRATE and VIDEO_MAXRATE and rebuild the encoder ladder.

    ``VIDEO_MAXRATE`` sets the ceiling and a buffer of twice its value;
    ``VIDEO_BITRATE`` sets the average target on every hardware rung. When they
    are absent the frozen words stay exactly as they were (NVIDIA quality mode,
    Intel/AMD at 80 % of the ceiling, processor rungs uncapped quality mode).
    Once either one is given, the processor rungs carry the same ceiling, and an
    explicit target replaces their quality number with the target bitrate.
    """
    global VIDEO_BITRATE, VIDEO_MAXRATE, VIDEO_MAXRATE_EXPLICIT
    global CEILING_MAXRATE, CEILING_BUFSIZE, ROOF_FIRST_BITRATE, _CEILING
    global ENCODER_LADDER, H265_LADDER, H264_LADDER, CPU_ENCODER

    bitrate, _ = _read_bitrate_env(VIDEO_BITRATE_ENV, None)
    maxrate, maxrate_explicit = _read_bitrate_env(
        VIDEO_MAXRATE_ENV, DEFAULT_MAXRATE
    )
    max_bits = _bitrate_bits(maxrate)
    if bitrate is not None:
        target_bits = _bitrate_bits(bitrate)
        if target_bits > max_bits:
            logger.warning(
                f"{VIDEO_BITRATE_ENV} ({bitrate}) is above "
                f"{VIDEO_MAXRATE_ENV} ({maxrate}); raising the maxrate to match."
            )
            maxrate = bitrate
            max_bits = target_bits
            maxrate_explicit = True

    bufsize = _format_bitrate(max_bits * 2)
    roof_first = _format_bitrate(int(round(max_bits * 0.8)))
    ceiling = ("-maxrate", maxrate, "-bufsize", bufsize)
    nvenc_bitrate = bitrate if bitrate is not None else "0"
    roof_first_bitrate = bitrate if bitrate is not None else roof_first
    capped_cpu = bitrate is not None or maxrate_explicit
    cache_key = (bitrate, maxrate, maxrate_explicit)
    ladder = _ladder_cache.get(cache_key)
    if ladder is None:
        def cpu_arguments(profile: str) -> Tuple[str, ...]:
            arguments = ["-preset", "medium"]
            if bitrate is None:
                arguments.extend(["-crf", "23"])
            else:
                arguments.extend(["-b:v", bitrate])
            if capped_cpu:
                arguments.extend(ceiling)
            arguments.extend(["-profile:v", profile])
            return tuple(arguments)

        ladder = (
            Encoder(
                name="hevc_nvenc",
                rank=1,
                kind="NVIDIA",
                family=FAMILY_H265,
                quality_arguments=(
                    "-preset", "p7",
                    "-tune", "hq",
                    "-rc", "vbr",
                    "-cq", "23",
                    "-b:v", nvenc_bitrate,
                    *ceiling,
                    "-profile:v", TARGET_HEVC_PROFILE,
                    "-spatial-aq", "1",
                ),
            ),
            Encoder(
                name="hevc_qsv",
                rank=2,
                kind="Intel",
                family=FAMILY_H265,
                quality_arguments=(
                    "-preset", "veryslow",
                    "-b:v", roof_first_bitrate,
                    *ceiling,
                    "-profile:v", TARGET_HEVC_PROFILE,
                ),
            ),
            Encoder(
                name="hevc_amf",
                rank=3,
                kind="AMD",
                family=FAMILY_H265,
                quality_arguments=(
                    "-quality", "high_quality",
                    "-rc", "vbr_peak",
                    "-b:v", roof_first_bitrate,
                    *ceiling,
                    "-profile:v", TARGET_HEVC_PROFILE,
                ),
            ),
            Encoder(
                name="libx265",
                rank=4,
                kind="CPU",
                family=FAMILY_H265,
                quality_arguments=cpu_arguments(TARGET_HEVC_PROFILE),
            ),
            Encoder(
                name="h264_nvenc",
                rank=5,
                kind="NVIDIA",
                family=FAMILY_H264,
                quality_arguments=(
                    "-preset", "p7",
                    "-tune", "hq",
                    "-rc", "vbr",
                    "-cq", "23",
                    "-b:v", nvenc_bitrate,
                    *ceiling,
                    "-profile:v", TARGET_VIDEO_PROFILE,
                    "-spatial-aq", "1",
                ),
            ),
            Encoder(
                name="h264_qsv",
                rank=6,
                kind="Intel",
                family=FAMILY_H264,
                quality_arguments=(
                    "-preset", "veryslow",
                    "-b:v", roof_first_bitrate,
                    *ceiling,
                    "-profile:v", TARGET_VIDEO_PROFILE,
                ),
            ),
            Encoder(
                name="h264_amf",
                rank=7,
                kind="AMD",
                family=FAMILY_H264,
                quality_arguments=(
                    "-quality", "high_quality",
                    "-rc", "vbr_peak",
                    "-b:v", roof_first_bitrate,
                    *ceiling,
                    "-profile:v", TARGET_VIDEO_PROFILE,
                ),
            ),
            Encoder(
                name="libx264",
                rank=8,
                kind="CPU",
                family=FAMILY_H264,
                quality_arguments=cpu_arguments(TARGET_VIDEO_PROFILE),
            ),
        )
        _ladder_cache[cache_key] = ladder

    VIDEO_BITRATE = bitrate
    VIDEO_MAXRATE = maxrate
    VIDEO_MAXRATE_EXPLICIT = maxrate_explicit
    CEILING_MAXRATE = maxrate
    CEILING_BUFSIZE = bufsize
    ROOF_FIRST_BITRATE = roof_first
    _CEILING = ceiling
    ENCODER_LADDER = ladder
    H265_LADDER = tuple(
        encoder for encoder in ENCODER_LADDER if encoder.family == FAMILY_H265
    )
    H264_LADDER = tuple(
        encoder for encoder in ENCODER_LADDER if encoder.family == FAMILY_H264
    )
    CPU_ENCODER = ENCODER_LADDER[-1]


refresh_video_rates()


def refresh_video_settings() -> None:
    """Refresh both picture size and encoder bitrate settings from the environment."""
    refresh_resolution()
    refresh_video_rates()


def encoder_family_words(encoder: Encoder) -> str:
    """Return the family as the reports say it: ``H.265`` or ``the H.264 fallback``.

    One owner for the two phrases, so the identity line, the readiness report and
    the Picture line can never drift apart on what a fallback is called.
    """
    if encoder.family == FAMILY_H265:
        return FAMILY_H265
    return "the H.264 fallback"


def encoder_identity(encoder: Encoder) -> str:
    """Return "H.265 on the NVIDIA encoder (hevc_nvenc)" and its fallback twin."""
    return f"{encoder_family_words(encoder)} on the {encoder.kind} encoder ({encoder.name})"


class NoEncoderAvailable(Exception):
    """Raised when even the software encoder failed its trial.

    That means the tool itself is broken or missing a build piece, not that this
    machine lacks a graphics card. The caller reports it and stops; there is no
    lower rung to fall back to.
    """


class HardwareBindingRefused(Exception):
    """A hardware-only writer was called without a usable proved target.

    The caller refuses before any process is launched.  No default or software
    encoder is ever chosen as a substitute.
    """


def _target_parts(target) -> Tuple[object, Tuple[str, ...], Tuple[str, ...], Tuple[str, ...]]:
    """Validate a proved hardware target and return its encoder and argument parts."""
    target_encoder = getattr(target, "encoder", None)
    initial = getattr(target, "init_arguments", None)
    output = getattr(target, "output_arguments", None)
    video = getattr(target, "video_arguments", None)
    if (
        target_encoder is None
        or getattr(target_encoder, "name", "")
        not in encoder_names()
        or not callable(initial)
        or not callable(output)
        or not callable(video)
    ):
        raise HardwareBindingRefused(
            "the hardware target does not carry an explicit encoder and binding"
        )
    recipe = getattr(target, "recipe", None)
    if recipe is not None and getattr(recipe, "encoder_name", target_encoder.name) != target_encoder.name:
        raise HardwareBindingRefused(
            "the hardware target's recipe names another encoder"
        )
    return (
        target_encoder,
        tuple(str(part) for part in initial()),
        tuple(str(part) for part in output()),
        tuple(str(part) for part in video()),
    )


def _writer_choice(
    encoder,
    hardware_target,
    tool_path: str,
    runner,
):
    """Return (chosen encoder, hardware target) or refuse a mismatched binding."""
    if hardware_target is None:
        return (encoder or choose_encoder(tool_path, runner)), None
    target_encoder, _initial, _output, _video = _target_parts(hardware_target)
    if encoder is not None:
        wanted = getattr(encoder, "name", "")
        if wanted != target_encoder.name:
            raise HardwareBindingRefused(
                f"the writer was given encoder '{wanted or encoder}' but its "
                f"hardware target is '{target_encoder.name}'"
            )
    return target_encoder, hardware_target


def _target_arguments(hardware_target) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    """Return (init arguments before inputs, video arguments in output scope)."""
    if hardware_target is None:
        return (), ()
    _target_encoder, initial, _output, video = _target_parts(hardware_target)
    return initial, video


def _require_target_box(hardware_target, box) -> None:
    """Refuse a hardware target that did not prove this command's Day Box."""
    if hardware_target is None or box is None:
        return
    recipe = getattr(hardware_target, "recipe", None)
    if recipe is None:
        return
    if (
        int(getattr(recipe, "box_width", -1)) != int(box.width)
        or int(getattr(recipe, "box_height", -1)) != int(box.height)
    ):
        raise HardwareBindingRefused(
            f"the hardware target proved a {getattr(recipe, 'box_width', '?')}x"
            f"{getattr(recipe, 'box_height', '?')} Day Box, not the "
            f"{box.width}x{box.height} box this command writes"
        )


# ---------------------------------------------------------------------------
# The one process boundary
# ---------------------------------------------------------------------------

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
    """Return *command* asking the tool for its progress report, when it has one.

    The report is the heartbeat the watchdog listens to, so a watched run needs
    it. This module builds every tool command, so the flags and the question of
    which executable accepts them are owned here and nowhere else: the watcher
    asks for the helper rather than knowing either. The probe tool has no
    progress report and refuses the options, so it is returned unchanged. A
    command whose builder already asked for its own report is left exactly as it
    is.
    """
    if not command or "-progress" in command:
        return list(command)
    executable = os.path.basename(str(command[0])).lower()
    if executable.startswith("ffprobe"):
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


def _run_status_only(command: Sequence[str]):
    """Drain one status-only tool command through bounded capture."""
    return bounded_capture.run_bounded_command(
        command, reducer=bounded_capture.StatusOnlyReducer()
    )


def probe_encoder(tool_path: str, encoder: Encoder, runner=None) -> bool:
    """Return True when *encoder* really encoded the trial frames.

    The exit status and a complete feed both count: a broken output read cannot
    be taken as proof that the encoder worked. A message from the tool is logged
    at debug, bounded and marked if it was cut, so a surprise can be read
    afterwards without turning a normal fall back into noise.
    """
    # The trial is status-only; draining it bounded keeps only the exit status,
    # a complete-feed answer and the bounded diagnostic for a debug line.
    run = runner or _run_status_only
    command = build_encoder_probe_command(tool_path, encoder)
    try:
        outcome = run(command)
    except OSError as error:
        logger.debug(
            f"Could not try the {encoder.kind} encoder: "
            f"{bounded_capture.bounded_text(str(error))}"
        )
        return False

    return_code = tool_outcome.outcome_return_code(outcome)
    complete = tool_outcome.outcome_feed_complete(outcome)
    if return_code == 0 and complete:
        return True

    suffix = ""
    if not complete:
        suffix = (
            " (output was incomplete: "
            f"{bounded_capture.bounded_text(tool_outcome.outcome_read_error(outcome))})"
        )
    logger.debug(
        f"The {encoder.kind} encoder ({encoder.name}) failed its trial with "
        f"status {return_code}{suffix}: "
        f"{bounded_capture.bounded_text(tool_outcome.outcome_diagnostic(outcome).strip())}"
    )
    return False


def encoder_by_name(name: str) -> Optional[Encoder]:
    """Return the ladder rung named *name*, or ``None`` when no such rung exists."""
    for encoder in ENCODER_LADDER:
        if encoder.name == name:
            return encoder
    return None


def encoder_names() -> Tuple[str, ...]:
    """Return every encoder name the ladder offers, in walk order."""
    return tuple(encoder.name for encoder in ENCODER_LADDER)


def choose_encoder(
    tool_path: str = DEFAULT_VIDEO_TOOL,
    runner=None,
    requested_name: Optional[str] = None,
) -> Encoder:
    """Return the first encoder whose real trial succeeded, and remember it.

    The ladder is walked as two family blocks: every H.265 rung is tried first, in
    today's vendor order, and only when every one of them failed does the walk
    move to the H.264 fallback block — again in vendor order. So a working H.265
    rung always wins over any H.264 rung, and the run never touches H.264 while
    H.265 is usable. Within a block a working graphics encoder is preferred over
    the processor.

    When *requested_name* is given, only that one rung is tried and nothing else
    takes its place: an unknown name or a failed trial raises
    :class:`NoEncoderAvailable`, so the caller can stop instead of quietly using
    another encoder.

    The answer is cached for the run, keyed on the tool path: a probe is never
    repeated per file, and every re-encode of the run — Fixed Copies, Built
    Pictures, the capability probe's short encode — uses that one remembered rung,
    so one run never mixes codecs. Raises :class:`NoEncoderAvailable` when every
    rung of both blocks failed, because then nothing in the pipeline can work.
    """
    if requested_name is not None:
        cache_key = (tool_path, requested_name)
        cached = _encoder_by_tool.get(cache_key)
        if cached is not None:
            return cached
        encoder = encoder_by_name(requested_name)
        if encoder is None:
            raise NoEncoderAvailable(
                f"The encoder '{requested_name}' is not available in this "
                "cleanup. Choose one of: "
                + ", ".join(encoder_names())
                + "."
            )
        if probe_encoder(tool_path, encoder, runner):
            logger.info(f"Video encoding uses {encoder_identity(encoder)}.")
            _encoder_by_tool[cache_key] = encoder
            return encoder
        raise NoEncoderAvailable(
            f"The encoder '{requested_name}' is not available on this machine: "
            f"it failed its trial with 3 frames. Choose another encoder from: "
            + ", ".join(encoder_names())
            + "."
        )

    cached = _encoder_by_tool.get(tool_path)
    if cached is not None:
        return cached

    for encoder in ENCODER_LADDER:
        if probe_encoder(tool_path, encoder, runner):
            logger.info(f"Video encoding uses {encoder_identity(encoder)}.")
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
    # The pad and cut are timed, but the source's decoded frame timestamps can
    # be compressed relative to their real sample count or hold holes. Fill
    # any hole between decoded timestamps with silence first, then rebuild the
    # chain's timestamps from its actual samples so the muxed sound ends at
    # the true sample boundary instead of a shorter progress-clock boundary.
    return (
        f"{AUDIO_NORMALIZER},{SOUND_GAP_FILL},"
        f"apad=whole_dur={target:.6f},"
        f"atrim=end={target:.6f},asetpts=STARTPTS+N/SR/TB"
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


def whole_frame_ceiling(picture_seconds: float) -> int:
    """Return the smallest whole day-rate picture count covering *picture_seconds*.

    A rescued sound that ends between two Day Box frames needs the picture to
    cover the whole real sound, never round down and cut its tail. Rounding the
    product first removes floating-point dust so an exact frame stays exact.
    """
    frames = int(math.ceil(round(picture_seconds * TARGET_FRAME_RATE, 6)))
    return max(1, frames)


def black_picture_pad_chain(target_seconds: float) -> str:
    """Return the sound chain that only pads a rescued sound with silence.

    It deliberately carries no ``atrim``: real rescued sound is never cut to
    make a check pass. The rounding tail is the only added material, so
    ``apad=whole_dur`` fills from the measured real end to the whole-frame end.
    """
    return f"{AUDIO_NORMALIZER},apad=whole_dur={target_seconds:.6f}"


def black_picture_input(picture_seconds: float, box: PictureShape) -> List[str]:
    """Return the synthetic input a black picture is built from.

    The box's own size, the day's rate, and a length on the day's own grid, so
    the picture this source yields is exactly the count the day will hold. The
    count is rounded up so the picture covers the whole real sound; it is the
    picture side's mirror of :func:`silent_sound_input`: a placeholder built at
    the length of the material it stands beside, never a cut of it.
    """
    frames = whole_frame_ceiling(picture_seconds)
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

    *box* is the day's one box, and its fitting mode follows from it. ``None``
    means the wide box, which is what every caller got before a day's box could
    be surveyed.
    """
    if sound is None:
        audio = f"[{index}:a]{AUDIO_NORMALIZER}[a{index}]"
    elif silent_input is None:
        audio = f"[{index}:a]{sound_chain(sound)}[a{index}]"
    else:
        audio = f"[{silent_input}:a]{AUDIO_NORMALIZER}[a{index}]"
    target = box or LANDSCAPE
    return f"[{index}:v]{picture_chain(target)}[v{index}];{audio}"


def build_normalize_command(
    source_path: str,
    output_path: str,
    creation_time: datetime.datetime,
    encoder: Optional[Encoder] = None,
    tool_path: str = DEFAULT_VIDEO_TOOL,
    runner=None,
    shape: Optional[PictureShape] = None,
    box: Optional[PictureShape] = None,
    hardware_target=None,
) -> List[str]:
    """Return the command that turns one Clip into the day's box.

    Any resolution and any frame rate come out at 30 frames per second, square
    pixels, in the day's one box. A day of one format is stretched to fill its
    box; a square day is fitted at its true proportions with black bars. The
    sound comes out as AAC 192k, 48 kHz, stereo, loudness treated. The picture is
    re-encoded, which is the accepted price of one uniform file per person-day.

    *box* is the Day Box the survey chose for this person's day; when it is
    omitted, the Clip's own orientation picks the box exactly as it did before a
    day could be surveyed.

    *encoder* is the rung chosen once per run; it is looked up when omitted. The
    creation time is stamped explicitly and the metadata is asked for by hand,
    because a re-encode drops it otherwise.  When *hardware_target* is given the
    encode is explicitly bound to it and the default chooser is never used.
    """
    chosen, hardware = _writer_choice(encoder, hardware_target, tool_path, runner)
    initial, video_arguments = _target_arguments(hardware)
    if hardware is None:
        video_arguments = tuple(chosen.video_arguments())
    moment = format_creation_time(creation_time)
    target = box or (box_for(shape) if shape is not None else LANDSCAPE)
    _require_target_box(hardware, target)
    chain = picture_chain(target)
    video = video_arguments
    return [
        tool_path,
        "-hide_banner",
        "-nostdin",
        "-v", "error",
        "-y",
        *initial,
        "-i", source_path,
        "-filter_complex",
        f"[0:v]{chain}[v];[0:a]{AUDIO_NORMALIZER}[a]",
        "-map", "[v]",
        "-map", "[a]",
        *video,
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
    box: Optional[PictureShape] = None,
    continuous_picture_clock: bool = False,
    hardware_target=None,
) -> List[str]:
    """Return the command that closes one Clip under the one-box rule.

    A day with one unit follows the same rule as every other day, so there are
    exactly two answers and the Day Box decides between them.

    **The picture is copied untouched** when the Clip's own picture already *is*
    the Day Box (LONGEST_SIDE x SHORTEST_SIDE on a wide day, reversed on a
    portrait day). Copying
    produces the box exactly, so a re-encode could only lose quality; this is the
    one place a picture is not re-encoded, and its codec stays the recorder's own
    H.264. Its frame rate is kept too. The remux itself is what closes the file:
    the tool writes a fresh index at the end, which is exactly the part a hard
    kill leaves missing. Only the sound is re-encoded and loudness treated.

    **Any other picture is re-encoded into the Day Box**, stretched on a
    one-format day or fitted with black bars on a square day, exactly like any
    Clip of a bigger day. That includes a picture whose shape could not be read:
    an exact-match copy cannot be proven from an unreadable shape, so it is
    re-encoded into the box the survey chose (which is the square, the bars mode).

    Only the first picture and the first sound stream are taken, so an extra
    stream inside a Clip can never change the result. ``faststart`` moves the
    index to the front of this finished file; it is not used on scratch files that
    are about to be concatenated, because it costs a second write.

    *sound* carries what this Clip's own decode proved. When it is omitted the
    copied command is exactly what it always was. When it is given:

    - a usable sound keeps ``0:a:0`` and gains a length-matched ``apad``, which
      is a byte-for-byte no-op on a healthy Clip (measured);
    - a sound that is not usable cannot be mapped at all, so a synthetic silent
      input sized to the picture is added and its sound is mapped instead. Both
      streams are named by position, so nothing is taken on trust.

    *shape* is this Clip's own picture shape, and *box* the day's one box: the
    copy answer needs both, and a shape nobody measured is never copied. Omitting
    *box* keeps the old fallback (the Clip's own orientation picks the box).
    """
    moment = format_creation_time(creation_time)
    if box is None:
        # The old fallback for a caller that never surveyed a day: the Clip's own
        # orientation picks the box, a wide picture is copied and a portrait one is
        # rebuilt into the portrait box.
        target = box_for(shape) if shape is not None else None
        copied = shape is not None and not shape.portrait
    else:
        target = box
        copied = (
            shape is not None
            and shape.matches(box)
        )
    if hardware_target is not None:
        target_encoder = getattr(hardware_target, "encoder", None)
        if encoder is not None and getattr(encoder, "name", "") != getattr(
            target_encoder, "name", ""
        ):
            raise HardwareBindingRefused(
                "the writer's encoder does not match its hardware target"
            )
        _target_parts(hardware_target)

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

    if target is not None and not copied:
        # The picture is not the Day Box, so it has to be rebuilt into it with the
        # day's one fitting mode. This is the same graph every copy of a bigger
        # day uses, which is what makes a one-Clip day look like any other day.
        chosen, hardware = _writer_choice(
            encoder, hardware_target, tool_path, runner
        )
        _require_target_box(hardware, target)
        initial, video_arguments = _target_arguments(hardware)
        if hardware is None:
            video_arguments = tuple(chosen.video_arguments())
        sound_index = 0
        if continuous_picture_clock:
            # Keep the picture graph alive through in-Clip size changes, isolate
            # the sound so an audio format change cannot restart it, and pass
            # the explicit fps filter's timestamps through unchanged.
            picture_input = list(common)
            position = picture_input.index("-i")
            if initial:
                picture_input[position:position] = list(initial)
                position = picture_input.index("-i")
            picture_input[position:position] = ["-reinit_filter:v:0", "0"]
            if sound is not None and not sound.has_usable_sound:
                picture_input = [*picture_input, *silent_sound_input(sound)]
                sound_index = 1
            return _retimed_write_command(
                picture_input,
                output_path,
                moment,
                target,
                chosen,
                sound,
                sound_index,
                movflags=FINISHED_METADATA_FLAGS,
                map_metadata=True,
                hardware_target=hardware,
            )
        if initial:
            position = common.index("-i")
            common = [*common[:position], *initial, *common[position:]]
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
            f"[0:v]{picture_chain(target)}[v];"
            f"[{sound_index}:a]{sound_filter}[a]",
            "-map", "[v]",
            "-map", "[a]",
            *video_arguments,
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


def build_sound_correction_command(
    picture_path: str,
    sound_source_path: str,
    output_path: str,
    creation_time: datetime.datetime,
    *,
    sample_boundary: int,
    origin_samples: int = 0,
    sample_rate: int = TARGET_AUDIO_SAMPLE_RATE,
    tool_path: str = DEFAULT_VIDEO_TOOL,
    fill_gaps: bool = False,
) -> List[str]:
    """Return the sample-addressed tail correction command.

    The staged picture is copied unchanged from *picture_path*; the sound is
    taken from the admitted Original *sound_source_path*, normalized once with
    the same chain the ordinary close uses, then cut and padded to the exact
    planned sample count. The boundary is applied in normalized samples, never
    as a movie timestamp: ``atrim=end_sample`` drops only samples whose start is
    at or beyond the planned end and ``apad=whole_len`` appends only the missing
    tail silence. ``asetpts`` then places the first normalized sample at the
    planned origin instead of relying on a muxer's default shift.

    When *fill_gaps* is on, the resampler first restores any hole between
    decoded sound timestamps with exact sample-count silence, so a recording
    that lost some sound packets still ends with its pictures.
    """
    moment = format_creation_time(creation_time)
    count = int(sample_boundary)
    origin = int(origin_samples)
    gap_fill = f",{SOUND_GAP_FILL}"
    chain = (
        f"[1:a:0]{AUDIO_NORMALIZER}{gap_fill},"
        f"atrim=start_sample=0:end_sample={count},"
        f"apad=whole_len={count},"
        f"asetpts=N/SR/TB+{origin}/({int(sample_rate)}*TB)[aud]"
    )
    return [
        tool_path,
        "-hide_banner",
        "-nostdin",
        "-v", "error",
        "-y",
        "-i", picture_path,
        "-i", sound_source_path,
        "-filter_complex", chain,
        "-map", "0:v:0",
        "-map", "[aud]",
        "-c:v", "copy",
        "-c:a", TARGET_AUDIO_CODEC,
        "-b:a", TARGET_AUDIO_BITRATE,
        "-map_metadata", "0",
        "-movflags", FINISHED_METADATA_FLAGS,
        "-metadata", f"creation_time={moment}",
        output_path,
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
    continuous_picture_clock: bool = False,
    hardware_target=None,
) -> List[str]:
    """Return the command that writes one Clip's own copy in the day's format.

    This is the graph the merge always used, with exactly one input: the picture
    is put into the day's one box with the day's one fitting mode (stretched on a
    one-format day, fitted with black bars on a square day) and laid on the day's
    30-a-second grid; the sound is loudness treated and cut where those pictures
    end. One Clip per run is the measured shape that finishes: the same graph fed
    two Clips was measured to stall on every pair of the example day's real Clips,
    while every one-Clip run finished in a few seconds.

    The single-input ``concat`` is kept exactly as the measured copy was written:
    it is a pass-through here, but the numbers were measured with it, so removing
    it would be a change nobody measured. The finished copies are joined later
    by the copying join, never by another filter graph.

    *box* is the day's one box and its fitting mode, both fixed before the first
    copy is written, so every copy matches every other one.

    *sound* carries what the Clip's own decode proved: a usable sound is padded
    and cut at the picture length; a silent or absent one is replaced by a
    synthetic silent input of that same length, so the sound encoder always
    receives frames. Omitting it builds the chain the old graph built, with no
    length matched to the picture.

    ``METADATA_FLAGS`` is used, not the finished file's flags: a copy is scratch,
    so it does not pay for ``faststart``. The creation time is stamped afresh
    because a re-encode drops it silently.
    """
    chosen, hardware = _writer_choice(
        encoder, hardware_target, tool_path, runner
    )
    _require_target_box(hardware, box)
    initial, video_arguments = _target_arguments(hardware)
    if hardware is None:
        video_arguments = tuple(chosen.video_arguments())
    moment = format_creation_time(creation_time)

    if continuous_picture_clock:
        # The picture graph stays alive through a mid-Clip size change; sound
        # is filtered in its own graph so an audio format change cannot restart
        # the picture clock. The explicit fps filter's times reach the writer
        # unchanged through passthrough frame sync.
        inputs: List[str] = ["-reinit_filter:v:0", "0", "-i", source_path]
        sound_index = 0
        if sound is not None and not sound.has_usable_sound:
            inputs.extend(silent_sound_input(sound))
            sound_index = 1
        return _retimed_write_command(
            [
                tool_path,
                "-hide_banner",
                "-nostdin",
                "-v", "error",
                "-y",
                *initial,
                *inputs,
            ],
            output_path,
            moment,
            box,
            chosen,
            sound,
            sound_index,
            movflags=METADATA_FLAGS,
            hardware_target=hardware,
        )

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
        *initial,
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
        *video_arguments,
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
    *,
    copyts: bool = False,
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

    When *copyts* is on, the demuxer keeps the copies' own presentation
    timestamps from zero instead of letting the muxer shift the first picture
    back by one sound frame. Only a Windows multi-group day opts in, on its
    group joins and its final group join, because nested Group File joins were
    measured to leave a seam gap or overlap without it. An ordinary Windows
    single-step join, Android and direct callers keep the unchanged command.
    """
    moment = format_creation_time(creation_time)
    return [
        tool_path,
        "-hide_banner",
        "-nostdin",
        "-v", "error",
        "-y",
        *(["-copyts"] if copyts else []),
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
    sound_seconds: Optional[float] = None,
    hardware_target=None,
) -> List[str]:
    """Return the command that builds a black picture under a Clip's real sound.

    This is the Picture Rescue: a Clip with real sound and no picture that can be
    kept enters the day with a black picture in its place. It is the exact mirror
    of :func:`build_silent_piece_command` - there, a clean picture is kept and
    silence stands in for the sound; here, the real sound is kept and a black
    picture stands in for the picture.

    The black picture is built in *box* (the day's own box, fixed after the
    survey), at the day's rate, and at the smallest whole-frame length that
    covers the kept sound, so real rescued sound is never cut. The sound chain
    only pads the added rounding tail with silence. *sound_seconds*, when given,
    retargets that pad to a proved picture end for a single targeted rewrite
    while the picture length stays the same. The picture matches the box
    exactly, so the day's fitting mode is invisible on it. The result is an
    ordinary unit: the caller checks it, and its copy joins the day like any
    other.
    """
    chosen, hardware = _writer_choice(
        encoder, hardware_target, tool_path, runner
    )
    _require_target_box(hardware, box)
    initial, video_arguments = _target_arguments(hardware)
    if hardware is None:
        video_arguments = tuple(chosen.video_arguments())
    moment = format_creation_time(creation_time)
    frames = whole_frame_ceiling(picture_seconds)
    length = frames / TARGET_FRAME_RATE
    target = length if sound_seconds is None else float(sound_seconds)
    return [
        tool_path,
        "-hide_banner",
        "-nostdin",
        "-v", "error",
        "-y",
        *initial,
        *black_picture_input(picture_seconds, box),
        "-i", source_path,
        "-filter_complex",
        f"[0:v]{picture_chain(box)}[v];[1:a]{black_picture_pad_chain(target)}[a]",
        "-map", "[v]",
        "-map", "[a]",
        *video_arguments,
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


def read_picture_shape(
    tool_path: str, source_path: str, *, spawn=None
) -> Optional[PictureShape]:
    """Measure *source_path*'s picture by writing one frame and reading its size.

    This is the only place the pipeline starts a process for its own picture
    bytes rather than a text answer, so the pipe is opened directly here and
    kept outside the text-capture change. A tool that cannot start, or writes
    nothing, gives ``None``: the caller decides what an unreadable picture means
    for its own kind of Clip. *spawn* lets the caller put the short tool under
    its owned lifetime and stop supervision.
    """
    command = list(build_picture_shape_command(tool_path, source_path))
    try:
        if spawn is not None:
            process = spawn(command)
            try:
                output, _ = process.communicate()
            except BaseException:
                try:
                    process.kill()
                except Exception:
                    pass
                raise
            return parse_picture_shape(output or b"")
        completed = subprocess.run(
            command,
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
    encoder: Optional[Encoder] = None,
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
    version_command = [tool_path, "-hide_banner", "-version"]
    try:
        if runner is None:
            identity_outcome = bounded_capture.run_bounded_command(
                version_command,
                reducer=bounded_capture.FirstNonBlank(),
            )
        else:
            identity_outcome = runner(version_command)
    except OSError as error:
        return ToolCapability(
            ready=False,
            identity="",
            encoder=None,
            reason=(
                f"the recording tool '{tool_path}' could not be started "
                f"({bounded_capture.bounded_text(str(error))})."
            ),
        )

    if runner is None:
        facts = identity_outcome.facts
        identity_text = facts.text if facts.usable else ""
    else:
        identity_text = _first_line(tool_outcome.outcome_diagnostic(identity_outcome))
    identity = _describe_tool_identity(identity_text)
    return_code = tool_outcome.outcome_return_code(identity_outcome)
    feed_complete = tool_outcome.outcome_feed_complete(identity_outcome)
    if return_code != 0 or not identity or not feed_complete:
        read_error = tool_outcome.outcome_read_error(identity_outcome)
        diagnostic = tool_outcome.outcome_diagnostic(identity_outcome).strip()
        if not feed_complete:
            logger.debug(
                f"The recording tool '{tool_path}' version output was "
                f"incomplete: {bounded_capture.bounded_text(read_error)}"
            )
        reason = (
            f"the recording tool '{tool_path}' did not identify itself "
            f"(status {return_code}"
        )
        if not feed_complete:
            reason += "; output was incomplete"
        reason += ")"
        detail = "; ".join(part for part in (read_error, diagnostic) if part)
        if detail:
            reason += f": {bounded_capture.bounded_text(detail)}"
        reason += "."
        return ToolCapability(
            ready=False,
            identity=identity,
            encoder=None,
            reason=reason,
        )

    run = (
        _run_status_only
        if runner is None
        else runner
    )
    if encoder is not None:
        chosen = encoder
    else:
        try:
            chosen = choose_encoder(tool_path, run)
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
        return_code = tool_outcome.outcome_return_code(outcome)
        feed_complete = tool_outcome.outcome_feed_complete(outcome)
        if return_code != 0 or not wrote_a_file or not feed_complete:
            status = f"status {return_code}"
            if not feed_complete:
                status += "; output was incomplete"
            detail = "; ".join(
                part
                for part in (
                    tool_outcome.outcome_read_error(outcome)
                    if not feed_complete
                    else "",
                    tool_outcome.outcome_diagnostic(outcome).strip(),
                )
                if part
            )
            bounded_detail = (
                f": {bounded_capture.bounded_text(detail)}" if detail else ""
            )
            return ToolCapability(
                ready=False,
                identity=identity,
                encoder=chosen,
                reason=(
                    f"the recording tool '{tool_path}' could not write a short "
                    f"test Clip with {encoder_identity(chosen)} ({status})"
                    f"{bounded_detail}."
                ),
            )
    except OSError as error:
        return ToolCapability(
            ready=False,
            identity=identity,
            encoder=chosen,
            reason=(
                f"the recording tool '{tool_path}' could not write its test "
                f"Clip ({bounded_capture.bounded_text(str(error))})."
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
        reason=(
            f"the recording tool '{tool_path}' is ready, using "
            f"{encoder_identity(chosen)}."
        ),
    )
