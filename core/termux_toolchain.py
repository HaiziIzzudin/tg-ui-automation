"""Android Termux media tool resolution, proofs, local input rules and encoding.

This module owns the Android media boundary: resolve FFmpeg once and bind its
native FFprobe sibling, prove the toolchain on generated media in private
scratch, measure a picture's post-rotation shape without writing an image,
classify sound from stream evidence plus a strict decode, restrict inputs to
local MP4 files and verified concat lists, and pin the software H.264 encoder
for every Android encode.  It never falls back to another encoder mid-run.
"""

import datetime
import json
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from typing import Callable, Optional, Sequence, Tuple

from . import cleanup_engine
from . import clip_normalizer
from .termux_process import Deadlines


class InvalidMediaInput(cleanup_engine.MachineToolFault, ValueError):
    """A media input is not a local MP4 or a verified generated concat list."""


class MediaToolFault(cleanup_engine.MachineToolFault):
    """The media tool could not be started, timed out, or gave no usable answer."""


@dataclass(frozen=True)
class Toolchain:
    """The one resolved and bound media tool pair."""

    ffmpeg_path: str
    ffprobe_path: str
    version: str


@dataclass(frozen=True)
class ToolResolution:
    """Outcome of resolving and binding the tool pair."""

    ready: bool
    toolchain: Optional[Toolchain] = None
    lines: Tuple[str, ...] = ()
    problem: str = ""


# The Android launch profile pins this one rung.  It is the same software
# H.264 encoder object the Windows ladder uses as its last rung: High profile,
# yuv420p, medium preset and CRF 23.  No H.265 rung and no hardware rung is
# ever tried on Android.
PINNED_ENCODER = clip_normalizer.CPU_ENCODER

# One AAC frame at 48 kHz is 1024 samples.
AAC_FRAME_SECONDS = 1024 / clip_normalizer.TARGET_AUDIO_SAMPLE_RATE

AUDIO_ABSENT = "absent"
AUDIO_EMPTY = "empty"
AUDIO_HEALTHY = "healthy"
AUDIO_CORRUPT = "corrupt"


def _result_code(result) -> int:
    return int(getattr(result, "return_code", -1))


def _result_output(result) -> str:
    return str(getattr(result, "output", "") or "")


def _result_problem(result) -> str:
    return str(getattr(result, "problem", "") or "")


def _tool_command_result(
    runner,
    command: Sequence[str],
    *,
    lease=None,
    watch_progress=False,
    deadline_seconds=None,
):
    validate_media_command(command)
    try:
        return runner.run(
            list(command),
            lease=lease,
            deadline_seconds=deadline_seconds,
            watch_progress=watch_progress,
        )
    except cleanup_engine.ClipUnreadable:
        raise
    except Exception as error:
        raise MediaToolFault(str(error)) from error


# ---------------------------------------------------------------------------
# Tool resolution and binding
# ---------------------------------------------------------------------------

def _default_native_check(path: str) -> bool:
    """Return True when *path* is a native executable for this platform.

    On Termux a native tool is an ELF executable.  On the Windows development
    host a real PE tool and synthetic ELF test fixtures are both accepted so
    the generated-media tests can run there; scripts and unknown binaries are
    refused.
    """
    try:
        if not os.path.isfile(path):
            return False
        if os.name == "posix" and not os.access(path, os.X_OK):
            return False
        with open(path, "rb") as handle:
            magic = handle.read(4)
    except OSError:
        return False
    if magic.startswith(b"\x7fELF"):
        return True
    if os.name == "nt" and magic[:2] == b"MZ":
        return True
    return False


def _resolve_ffmpeg(setting: str, which: Callable[[str], Optional[str]]) -> Optional[str]:
    text = str(setting or "").strip()
    if not text:
        return None
    has_separator = os.path.isabs(text) or os.sep in text or (
        os.altsep is not None and os.altsep in text
    )
    if has_separator:
        if not os.path.isfile(text):
            return None
        return os.path.abspath(text)
    found = which(text)
    if not found or not os.path.isfile(found):
        return None
    return os.path.abspath(found)


def _ffprobe_sibling(ffmpeg_path: str) -> str:
    directory = os.path.dirname(ffmpeg_path)
    base = os.path.basename(ffmpeg_path)
    suffix = base[len("ffmpeg"):] if base.casefold().startswith("ffmpeg") else ""
    return os.path.join(directory, "ffprobe" + suffix)


_VERSION_PATTERN = re.compile(r"^(ffmpeg|ffprobe)\s+version\s+(\S+)")


def parse_suite_version(output: str, program: str) -> Optional[str]:
    """Return the suite version token from one ``-version`` first line."""
    for line in (output or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        matched = _VERSION_PATTERN.match(stripped.casefold())
        if matched is None:
            return None
        if matched.group(1) != program.casefold():
            return None
        return stripped.split()[2] if len(stripped.split()) >= 3 else None
    return None


def resolve_toolchain(
    ffmpeg_setting: str,
    *,
    runner,
    lease=None,
    which: Callable[[str], Optional[str]] = shutil.which,
    native_check: Optional[Callable[[str], bool]] = None,
) -> ToolResolution:
    """Resolve FFmpeg once and bind its native FFprobe sibling."""
    check_native = native_check or _default_native_check
    ffmpeg_path = _resolve_ffmpeg(ffmpeg_setting, which)
    if ffmpeg_path is None:
        return ToolResolution(
            ready=False,
            lines=(
                f"Media tools: not ready. FFmpeg was not found ('{ffmpeg_setting}'). "
                "Install FFmpeg, or point the cleanup's media tool setting at "
                "its executable.",
            ),
            problem=(
                f"FFmpeg was not found ('{ffmpeg_setting}'); nothing was changed"
            ),
        )
    if not check_native(ffmpeg_path):
        return ToolResolution(
            ready=False,
            lines=(
                f"Media tools: not ready. FFmpeg at '{ffmpeg_path}' is not a "
                "native executable.",
            ),
            problem=(
                f"FFmpeg at '{ffmpeg_path}' is not a usable native executable; "
                "nothing was changed"
            ),
        )

    ffprobe_path = _ffprobe_sibling(ffmpeg_path)
    if not os.path.isfile(ffprobe_path) or not check_native(ffprobe_path):
        return ToolResolution(
            ready=False,
            lines=(
                f"Media tools: not ready. FFprobe was not found as a native "
                f"executable beside FFmpeg at '{ffprobe_path}'.",
            ),
            problem=(
                "FFprobe is missing beside FFmpeg; install the matching FFmpeg "
                "package; nothing was changed"
            ),
        )

    ffmpeg_version_outcome = _tool_command_result(
        runner,
        [ffmpeg_path, "-hide_banner", "-version"],
        lease=lease,
    )
    if _result_problem(ffmpeg_version_outcome):
        return ToolResolution(
            ready=False,
            lines=(
                f"Media tools: not ready. FFmpeg at '{ffmpeg_path}' could not be "
                f"started: {_result_problem(ffmpeg_version_outcome)}",
            ),
            problem=(
                "FFmpeg could not be started; nothing was changed"
            ),
        )
    if _result_code(ffmpeg_version_outcome) != 0:
        return ToolResolution(
            ready=False,
            lines=(
                f"Media tools: not ready. FFmpeg at '{ffmpeg_path}' did not "
                f"answer its version check (status {_result_code(ffmpeg_version_outcome)}).",
            ),
            problem="FFmpeg is not usable; nothing was changed",
        )
    ffmpeg_version = parse_suite_version(
        _result_output(ffmpeg_version_outcome), "ffmpeg"
    )
    if not ffmpeg_version:
        return ToolResolution(
            ready=False,
            lines=(
                f"Media tools: not ready. FFmpeg at '{ffmpeg_path}' gave no "
                "recognizable suite version.",
            ),
            problem="FFmpeg gave no recognizable version; nothing was changed",
        )

    ffprobe_version_outcome = _tool_command_result(
        runner,
        [ffprobe_path, "-hide_banner", "-version"],
        lease=lease,
    )
    if _result_problem(ffprobe_version_outcome):
        return ToolResolution(
            ready=False,
            lines=(
                f"Media tools: not ready. FFprobe at '{ffprobe_path}' could not "
                f"be started: {_result_problem(ffprobe_version_outcome)}",
            ),
            problem="FFprobe could not be started; nothing was changed",
        )
    if _result_code(ffprobe_version_outcome) != 0:
        return ToolResolution(
            ready=False,
            lines=(
                f"Media tools: not ready. FFprobe at '{ffprobe_path}' did not "
                f"answer its version check (status {_result_code(ffprobe_version_outcome)}).",
            ),
            problem="FFprobe is not usable; nothing was changed",
        )
    ffprobe_version = parse_suite_version(
        _result_output(ffprobe_version_outcome), "ffprobe"
    )
    if not ffprobe_version:
        return ToolResolution(
            ready=False,
            lines=(
                f"Media tools: not ready. FFprobe at '{ffprobe_path}' gave no "
                "recognizable suite version.",
            ),
            problem="FFprobe gave no recognizable version; nothing was changed",
        )
    if ffmpeg_version != ffprobe_version:
        return ToolResolution(
            ready=False,
            lines=(
                f"Media tools: not ready. FFmpeg version {ffmpeg_version} and "
                f"FFprobe version {ffprobe_version} do not match.",
            ),
            problem=(
                "FFmpeg and FFprobe versions do not match; install one matching "
                "FFmpeg package; nothing was changed"
            ),
        )
    return ToolResolution(
        ready=True,
        toolchain=Toolchain(
            ffmpeg_path=ffmpeg_path,
            ffprobe_path=ffprobe_path,
            version=ffmpeg_version,
        ),
    )


# ---------------------------------------------------------------------------
# Local MP4 inputs and generated concat lists
# ---------------------------------------------------------------------------

_SCHEME_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_NAMED_PROTOCOL_PATTERN = re.compile(
    r"^(?:concat|subfile|pipe|file|http|https|rtsp|rtsps|rtmp|rtmps|udp|tcp|srt|"
    r"hls|mms|data|ftp|crypto):",
    re.IGNORECASE,
)
_DRIVE_PATTERN = re.compile(r"^[A-Za-z]:[\\/]")


def _reject_protocol_text(text: str) -> None:
    if not isinstance(text, str) or not text or "\x00" in text:
        raise InvalidMediaInput("the media input is not a usable local path")
    if any(ch in text for ch in ("\r", "\n")):
        raise InvalidMediaInput("the media input path contains a line break")
    if _DRIVE_PATTERN.match(text):
        return
    if _SCHEME_PATTERN.match(text) or _NAMED_PROTOCOL_PATTERN.match(text):
        raise InvalidMediaInput(
            f"the media input '{text}' is a remote protocol or playlist, not a local MP4"
        )


def validate_local_mp4(path: str) -> str:
    """Return the absolute path of one local MP4, or raise InvalidMediaInput.

    A URL, media protocol, or a playlist disguised with an MP4 name is refused.
    The file must be a regular file ending in ``.mp4`` whose first box is the
    ISO base media ``ftyp`` header.
    """
    _reject_protocol_text(path)
    absolute = os.path.abspath(str(path))
    if not os.path.isfile(absolute):
        raise InvalidMediaInput(f"the media input '{path}' is not an existing file")
    if os.path.splitext(absolute)[1].casefold() != ".mp4":
        raise InvalidMediaInput(
            f"the media input '{path}' is not an MP4 file by name"
        )
    try:
        with open(absolute, "rb") as handle:
            header = handle.read(12)
    except OSError as error:
        raise InvalidMediaInput(f"the media input '{path}' could not be read: {error}") from error
    if len(header) < 8 or header[4:8] != b"ftyp":
        raise InvalidMediaInput(
            f"the media input '{path}' is not a local MP4 container"
        )
    box_size = int.from_bytes(header[0:4], "big")
    if box_size != 0 and box_size < 8:
        raise InvalidMediaInput(
            f"the media input '{path}' has a malformed MP4 header"
        )
    return absolute


def _inside(path: str, root: str) -> bool:
    try:
        common = os.path.commonpath(
            [os.path.realpath(path), os.path.realpath(root)]
        )
    except ValueError:
        return False
    return os.path.normcase(common) == os.path.normcase(os.path.realpath(root))


_CONCAT_FILE_PATTERN = re.compile(r"^file\s+'([^']*)'\s*$")


def validate_concat_list(
    list_path: str,
    *,
    allowed_root: Optional[str] = None,
    allowed_paths: Optional[Sequence[str]] = None,
) -> Tuple[str, ...]:
    """Validate a generated concat list and every file it names.

    Only the generated ``ffconcat version 1.0`` header and ``file '...'``
    lines are accepted.  Every named file must be a local MP4 inside
    *allowed_root* or one of *allowed_paths*.  No other directive, remote URL
    or outside path is admitted.
    """
    if allowed_root is None and not allowed_paths:
        raise InvalidMediaInput(
            "a concat list needs a verified private work root or file list"
        )
    _reject_protocol_text(list_path)
    absolute_list = os.path.abspath(str(list_path))
    if not os.path.isfile(absolute_list):
        raise InvalidMediaInput(f"the concat list '{list_path}' does not exist")
    if allowed_root is not None and not _inside(absolute_list, allowed_root):
        raise InvalidMediaInput(
            "the concat list is outside the verified private work root"
        )
    try:
        with open(absolute_list, "r", encoding="utf-8") as handle:
            lines = handle.read().splitlines()
    except (OSError, UnicodeError) as error:
        raise InvalidMediaInput(f"the concat list could not be read: {error}") from error
    allowed = {
        os.path.normcase(os.path.realpath(str(item))) for item in (allowed_paths or ())
    }
    entries = []
    saw_header = False
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        if not saw_header and line == "ffconcat version 1.0":
            saw_header = True
            continue
        matched = _CONCAT_FILE_PATTERN.match(line)
        if matched is None:
            raise InvalidMediaInput(
                "the concat list holds a line that is not a generated file entry"
            )
        entry = matched.group(1)
        if not os.path.isabs(entry):
            entry = os.path.join(os.path.dirname(absolute_list), entry)
        entry_abs = validate_local_mp4(entry)
        if allowed_root is not None:
            if not _inside(entry_abs, allowed_root):
                raise InvalidMediaInput(
                    "the concat list names a file outside the verified work root"
                )
        elif os.path.normcase(os.path.realpath(entry_abs)) not in allowed:
            raise InvalidMediaInput(
                "the concat list names a file that is not verified private work"
            )
        entries.append(entry_abs)
    if not entries:
        raise InvalidMediaInput("the concat list names no media files")
    return tuple(entries)


def write_concat_list(
    list_path: str, files: Sequence[str], *, allowed_root: str
) -> str:
    """Write a generated concat list of verified local MP4 private work."""
    entries = []
    for item in files:
        entry = validate_local_mp4(item)
        if not _inside(entry, allowed_root):
            raise InvalidMediaInput(
                "a concat entry is outside the verified private work root"
            )
        entries.append(entry)
    if not entries:
        raise InvalidMediaInput("cannot write an empty concat list")
    if not _inside(list_path, allowed_root):
        raise InvalidMediaInput(
            "the concat list is outside the verified private work root"
        )
    with open(list_path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write("ffconcat version 1.0\n")
        for entry in entries:
            handle.write(f"file '{entry.replace(os.sep, '/')}'\n")
    return os.path.abspath(list_path)


def validate_media_command(
    command: Sequence[str],
    *,
    allowed_concat_root: Optional[str] = None,
    allowed_concat_paths: Optional[Sequence[str]] = None,
) -> None:
    """Check every input in one built media command before it may run."""
    args = [str(part) for part in command]
    index = 0
    while index < len(args):
        if args[index] != "-i":
            index += 1
            continue
        if index + 1 >= len(args):
            raise InvalidMediaInput("the media command has an input with no path")
        input_path = args[index + 1]
        input_format = None
        previous_input = index - 1
        while previous_input >= 0 and args[previous_input] != "-i":
            previous_input -= 1
        for back in range(index - 1, previous_input, -1):
            if args[back] == "-f" and back + 1 < index:
                input_format = args[back + 1]
                break
        if input_format == "lavfi":
            if not _generated_lavfi_source(input_path):
                raise InvalidMediaInput(
                    "the media command names an unexpected generated source"
                )
        elif input_format == "concat":
            validate_concat_list(
                input_path,
                allowed_root=allowed_concat_root,
                allowed_paths=allowed_concat_paths,
            )
        else:
            validate_local_mp4(input_path)
        index += 2


def _generated_lavfi_source(source: str) -> bool:
    text = str(source or "")
    return text.startswith(("color=", "anullsrc=")) and "\n" not in text


# ---------------------------------------------------------------------------
# Pinned software H.264 encoder
# ---------------------------------------------------------------------------

def prove_pinned_encoder(ffmpeg_path: str, runner, *, lease=None) -> clip_normalizer.Encoder:
    """Trial only the pinned software H.264 encoder; no fallback rung exists."""
    command = clip_normalizer.build_encoder_probe_command(
        ffmpeg_path, PINNED_ENCODER
    )
    result = _tool_command_result(runner, command, lease=lease)
    if _result_problem(result):
        raise MediaToolFault(
            f"the pinned H.264 encoder could not be tried: {_result_problem(result)}"
        )
    if _result_code(result) != 0:
        raise clip_normalizer.NoEncoderAvailable(
            "the software picture encoder failed its trial: "
            + _result_output(result).strip()
        )
    return PINNED_ENCODER


# ---------------------------------------------------------------------------
# Picture shape: bounded dimension-only probe, no image file
# ---------------------------------------------------------------------------

_SHOWINFO_SIZE_PATTERN = re.compile(r"\bs:(\d{2,5})x(\d{2,5})\b")


def build_shape_command(ffmpeg_path: str, path: str) -> list:
    """Return the dimension-only probe of the first decoded, rotated picture.

    One picture is decoded internally to the null sink with checksums off and
    only its dimensions are read back.  Nothing is written to disk.
    """
    return [
        ffmpeg_path,
        "-hide_banner",
        "-nostdin",
        "-v", "info",
        "-nostats",
        "-i", path,
        "-map", "0:v:0",
        "-frames:v", "1",
        "-vf", "showinfo=checksum=0",
        "-an",
        "-f", "null",
        "-",
    ]


def parse_showinfo_shape(output: str) -> Optional[clip_normalizer.PictureShape]:
    """Return the first picture size printed by showinfo, or ``None``."""
    for line in (output or "").splitlines():
        if "Parsed_showinfo" not in line and "showinfo" not in line.casefold():
            continue
        matched = _SHOWINFO_SIZE_PATTERN.search(line)
        if matched is None:
            continue
        width = int(matched.group(1))
        height = int(matched.group(2))
        if width > 0 and height > 0:
            return clip_normalizer.PictureShape(width=width, height=height)
    return None


def probe_picture_shape(
    ffmpeg_path: str, path: str, runner, *, lease=None
) -> Optional[clip_normalizer.PictureShape]:
    """Measure post-rotation dimensions without writing an image.

    A launch failure or timeout is a :class:`MediaToolFault` because it is a
    machine fault, never an unknown shape.  A picture the tool opened but
    could not yield dimensions from is a genuine unknown shape (``None``).
    """
    validate_local_mp4(path)
    result = _tool_command_result(
        runner, build_shape_command(ffmpeg_path, path), lease=lease
    )
    if _result_problem(result):
        raise MediaToolFault(
            "the picture shape probe could not finish: " + _result_problem(result)
        )
    return parse_showinfo_shape(_result_output(result))


# ---------------------------------------------------------------------------
# Sound: stream evidence plus strict decode
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class AudioFacts:
    """The four measured sound cases, from stream evidence and strict decode."""

    case: str
    seconds: float = 0.0
    has_stream: bool = False
    strict_decode: bool = False

    @property
    def usable(self) -> bool:
        return self.case == AUDIO_HEALTHY

    @property
    def needs_silence(self) -> bool:
        return self.case in (AUDIO_ABSENT, AUDIO_EMPTY)

    @property
    def broken(self) -> bool:
        return self.case == AUDIO_CORRUPT

    def as_reading(self) -> cleanup_engine.SoundReading:
        """Return the engine's three-field sound reading for this case."""
        if self.case == AUDIO_ABSENT:
            return cleanup_engine.SoundReading(
                decodes=False, seconds=0.0, absent_stream=True
            )
        if self.case == AUDIO_EMPTY:
            return cleanup_engine.SoundReading(
                decodes=True, seconds=0.0, absent_stream=False
            )
        if self.case == AUDIO_HEALTHY:
            return cleanup_engine.SoundReading(
                decodes=True, seconds=self.seconds, absent_stream=False
            )
        return cleanup_engine.SoundReading(
            decodes=False, seconds=self.seconds, absent_stream=False
        )


def build_stream_evidence_command(ffprobe_path: str, path: str) -> list:
    return [
        ffprobe_path,
        "-v", "error",
        "-select_streams", "a",
        "-show_entries", "stream=index,codec_type",
        "-of", "json",
        path,
    ]


def _parse_json_object(output: str, what: str) -> dict:
    """Find and parse the JSON object in a bounded tool report."""
    text = (output or "").strip()
    decoder = json.JSONDecoder()
    start = 0
    while True:
        index = text.find("{", start)
        if index < 0:
            break
        try:
            candidate, _end = decoder.raw_decode(text[index:])
        except ValueError:
            start = index + 1
            continue
        if isinstance(candidate, dict):
            return candidate
        start = index + 1
    raise MediaToolFault(f"{what} did not answer in a readable form")


def parse_audio_stream_evidence(output: str) -> bool:
    """Return True when the probe names at least one sound stream."""
    text = (output or "").strip()
    if not text:
        return False
    data = _parse_json_object(text, "the sound stream probe")
    streams = data.get("streams") if isinstance(data, dict) else None
    if not isinstance(streams, list):
        raise MediaToolFault("the sound stream probe held no stream list")
    return any(
        isinstance(stream, dict)
        and (
            stream.get("codec_type") == "audio"
            or ("codec_type" not in stream and "index" in stream)
        )
        for stream in streams
    )


def build_strict_audio_command(ffmpeg_path: str, path: str) -> list:
    """Decode only the first sound stream with the error detector armed."""
    return [
        ffmpeg_path,
        "-hide_banner",
        "-nostdin",
        "-v", "error",
        "-nostats",
        "-progress", "pipe:1",
        "-xerror",
        "-i", path,
        "-map", "0:a:0",
        "-vn",
        "-f", "null",
        "-",
    ]


def parse_decoded_audio_seconds(output: str) -> float:
    """Return the decoded sound end reported by the strict decode progress."""
    microseconds = None
    for line in (output or "").splitlines():
        key, separator, value = line.partition("=")
        if not separator:
            continue
        if key.strip() == "out_time_us" and value.strip().isdigit():
            microseconds = int(value.strip())
    return (microseconds or 0) / 1_000_000


_PROBE_SYSTEM_FAULT_MARKERS = (
    "permission denied",
    "operation not permitted",
    "no such file or directory",
    "input/output error",
    "too many open files",
)


def _probe_reports_system_fault(output: str) -> bool:
    """True when a probe failure names the machine, not the media bytes."""
    text = (output or "").casefold()
    return any(marker in text for marker in _PROBE_SYSTEM_FAULT_MARKERS)


def probe_audio(
    ffmpeg_path: str,
    ffprobe_path: str,
    path: str,
    runner,
    *,
    lease=None,
) -> AudioFacts:
    """Classify one Clip's sound from stream evidence and a strict decode."""
    validate_local_mp4(path)
    evidence = _tool_command_result(
        runner,
        build_stream_evidence_command(ffprobe_path, path),
        lease=lease,
    )
    if _result_problem(evidence):
        raise MediaToolFault(
            "the sound stream probe could not finish: " + _result_problem(evidence)
        )
    if _result_code(evidence) != 0:
        if _probe_reports_system_fault(_result_output(evidence)):
            raise MediaToolFault(
                "the sound stream probe could not read the file (status "
                f"{_result_code(evidence)})"
            )
        # The tool ran to completion and refused the media bytes themselves
        # (for example a missing index). That is a damaged Clip, never a
        # machine fault and never a proved absent sound stream.
        return AudioFacts(
            case=AUDIO_CORRUPT,
            seconds=0.0,
            has_stream=False,
            strict_decode=False,
        )
    has_stream = parse_audio_stream_evidence(_result_output(evidence))
    if not has_stream:
        return AudioFacts(case=AUDIO_ABSENT, seconds=0.0, has_stream=False)

    decoded = _tool_command_result(
        runner,
        build_strict_audio_command(ffmpeg_path, path),
        lease=lease,
        deadline_seconds=Deadlines().long_job_seconds,
    )
    if _result_problem(decoded):
        raise MediaToolFault(
            "the strict sound decode could not finish: " + _result_problem(decoded)
        )
    seconds = parse_decoded_audio_seconds(_result_output(decoded))
    if _result_code(decoded) == 0:
        if seconds > 0.0:
            return AudioFacts(
                case=AUDIO_HEALTHY,
                seconds=seconds,
                has_stream=True,
                strict_decode=True,
            )
        return AudioFacts(
            case=AUDIO_EMPTY,
            seconds=0.0,
            has_stream=True,
            strict_decode=True,
        )
    return AudioFacts(
        case=AUDIO_CORRUPT,
        seconds=seconds,
        has_stream=True,
        strict_decode=False,
    )


def build_timing_evidence(
    header,
    video_packets,
    audio_packets=None,
    *,
    allow_missing_declaration: bool = True,
):
    """Android source timing: exact packet evidence may replace a missing span.

    A segmented MP4 with no header duration is neither lost nor verified on
    that fact alone; its span comes from the exact packet timing, while any
    malformed or missing packet evidence still refuses the calculation.
    """
    from . import cleanup_checks

    return cleanup_checks.build_source_timing(
        header,
        video_packets,
        audio_packets,
        allow_missing_declaration=allow_missing_declaration,
    )


# ---------------------------------------------------------------------------
# Android media path: measure a Clip and build pinned commands
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ClipFacts:
    """What the Android media path measured for one Clip, without images."""

    frames: int
    seconds: float
    converted_frames: Optional[int]
    shape: Optional[clip_normalizer.PictureShape]
    audio: AudioFacts

    def as_decoded_facts(self) -> cleanup_engine.DecodedFacts:
        usable = self.audio.usable
        failed = self.audio.broken
        return cleanup_engine.DecodedFacts(
            frame_count=self.frames,
            seconds=self.seconds,
            converted_frames=self.converted_frames,
            has_usable_sound=usable,
            sound_decode_failed=failed,
            shape=self.shape,
        )


def measure_clip(
    ffmpeg_path: str,
    ffprobe_path: str,
    path: str,
    runner,
    *,
    lease=None,
) -> Optional[ClipFacts]:
    """Measure one local MP4 Clip without writing pictures.

    Picture timing comes from decode progress, never from a missing header
    duration.  Sound comes from stream evidence plus a strict decode.  A tool
    launch failure or timeout raises :class:`MediaToolFault`; a picture that
    genuinely cannot be decoded returns ``None``.
    """
    validate_local_mp4(path)
    picture = _tool_command_result(
        runner,
        cleanup_engine.build_decoded_facts_command(ffmpeg_path, path),
        lease=lease,
        deadline_seconds=Deadlines().long_job_seconds,
    )
    if _result_problem(picture):
        raise MediaToolFault(
            "the picture decode could not finish: " + _result_problem(picture)
        )
    picture_facts = cleanup_engine.parse_decoded_facts(_result_output(picture))
    if _result_code(picture) != 0 or picture_facts is None:
        return None

    converted = _tool_command_result(
        runner,
        cleanup_engine.build_converted_count_command(ffmpeg_path, path),
        lease=lease,
        deadline_seconds=Deadlines().long_job_seconds,
    )
    if _result_problem(converted):
        raise MediaToolFault(
            "the converted picture count could not finish: "
            + _result_problem(converted)
        )
    converted_frames = None
    if _result_code(converted) == 0:
        converted_facts = cleanup_engine.parse_decoded_facts(
            _result_output(converted)
        )
        if converted_facts is not None:
            converted_frames = converted_facts.frame_count

    audio = probe_audio(
        ffmpeg_path, ffprobe_path, path, runner, lease=lease
    )
    shape = probe_picture_shape(ffmpeg_path, path, runner, lease=lease)
    return ClipFacts(
        frames=picture_facts.frame_count,
        seconds=picture_facts.seconds,
        converted_frames=converted_frames,
        shape=shape,
        audio=audio,
    )


class AndroidMedia:
    """The Android media path bound to one resolved tool pair and runner."""

    def __init__(self, toolchain: Toolchain, runner, *, lease=None) -> None:
        self.toolchain = toolchain
        self.runner = runner
        self.lease = lease
        self._encoder: Optional[clip_normalizer.Encoder] = None

    def pinned_encoder(self) -> clip_normalizer.Encoder:
        if self._encoder is None:
            self._encoder = prove_pinned_encoder(
                self.toolchain.ffmpeg_path, self.runner, lease=self.lease
            )
        return self._encoder

    def shape_reader(self, tool_path: str, path: str):
        return probe_picture_shape(
            self.toolchain.ffmpeg_path, path, self.runner, lease=self.lease
        )

    def sound_reader(self, tool_path: str, path: str) -> cleanup_engine.SoundReading:
        return self.probe_audio(path).as_reading()

    def probe_audio(self, path: str) -> AudioFacts:
        return probe_audio(
            self.toolchain.ffmpeg_path,
            self.toolchain.ffprobe_path,
            path,
            self.runner,
            lease=self.lease,
        )

    def measure_clip(self, path: str) -> Optional[ClipFacts]:
        return measure_clip(
            self.toolchain.ffmpeg_path,
            self.toolchain.ffprobe_path,
            path,
            self.runner,
            lease=self.lease,
        )

    def normalize_command(self, source_path, output_path, creation_time, *, shape=None, box=None):
        validate_local_mp4(source_path)
        return clip_normalizer.build_normalize_command(
            source_path,
            output_path,
            creation_time,
            encoder=self.pinned_encoder(),
            tool_path=self.toolchain.ffmpeg_path,
            shape=shape,
            box=box,
        )

    def single_clip_command(
        self,
        source_path,
        output_path,
        creation_time,
        *,
        sound=None,
        shape=None,
        box=None,
    ):
        validate_local_mp4(source_path)
        return clip_normalizer.build_single_clip_command(
            source_path,
            output_path,
            creation_time,
            tool_path=self.toolchain.ffmpeg_path,
            sound=sound,
            shape=shape,
            encoder=self.pinned_encoder(),
            box=box,
        )

    def copy_command(self, source_path, output_path, creation_time, box, *, sound=None):
        validate_local_mp4(source_path)
        return clip_normalizer.build_copy_command(
            source_path,
            output_path,
            creation_time,
            box,
            encoder=self.pinned_encoder(),
            tool_path=self.toolchain.ffmpeg_path,
            sound=sound,
        )

    def black_picture_command(
        self, source_path, output_path, picture_seconds, creation_time, box,
        sound_seconds=None,
    ):
        validate_local_mp4(source_path)
        return clip_normalizer.build_black_picture_command(
            self.toolchain.ffmpeg_path,
            source_path,
            output_path,
            picture_seconds,
            creation_time,
            box,
            encoder=self.pinned_encoder(),
            sound_seconds=sound_seconds,
        )

    def capability_command(self, output_path):
        return clip_normalizer.build_capability_command(
            self.toolchain.ffmpeg_path, self.pinned_encoder(), output_path
        )

    def piece_cut_command(self, source_path, output_pattern):
        validate_local_mp4(source_path)
        return clip_normalizer.build_piece_cut_command(
            self.toolchain.ffmpeg_path, source_path, output_pattern
        )

    def silent_piece_command(self, source_path, output_path, picture_seconds):
        validate_local_mp4(source_path)
        return clip_normalizer.build_silent_piece_command(
            self.toolchain.ffmpeg_path, source_path, output_path, picture_seconds
        )

    def sound_only_command(
        self, source_path, output_path, picture_seconds, creation_time
    ):
        validate_local_mp4(source_path)
        return clip_normalizer.build_sound_only_command(
            source_path,
            output_path,
            picture_seconds,
            creation_time,
            tool_path=self.toolchain.ffmpeg_path,
        )

    def group_join_command(
        self, list_path, output_path, creation_time, *, allowed_root, allowed_paths=None
    ):
        validate_concat_list(
            list_path, allowed_root=allowed_root, allowed_paths=allowed_paths
        )
        return clip_normalizer.build_group_join_command(
            list_path,
            output_path,
            creation_time,
            self.toolchain.ffmpeg_path,
        )


# ---------------------------------------------------------------------------
# Readiness proof on generated media
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ToolchainReadiness:
    ready: bool
    lines: Tuple[str, ...] = ()
    problem: str = ""
    toolchain: Optional[Toolchain] = None


def _fail_readiness(lines, problem) -> ToolchainReadiness:
    return ToolchainReadiness(ready=False, lines=tuple(lines), problem=problem)


def _format_creation_time_present(raw_tag: Optional[str], moment: datetime.datetime) -> bool:
    if not raw_tag:
        return False
    expected_wall = clip_normalizer.format_creation_time(moment)
    for part in str(raw_tag).split(";"):
        if part.strip() == expected_wall:
            return True
    return expected_wall in str(raw_tag)


def _ffprobe_json_header(ffprobe_path: str, path: str, runner, lease) -> dict:
    command = [
        ffprobe_path,
        "-v", "error",
        "-show_entries",
        "format=format_name,duration,start_time:"
        "format_tags=creation_time:"
        "stream=index,codec_type,codec_name,profile,pix_fmt,width,height,"
        "r_frame_rate,sample_rate,channels,channel_layout,time_base,"
        "start_time,duration",
        "-of", "json",
        path,
    ]
    result = _tool_command_result(runner, command, lease=lease)
    if _result_problem(result):
        raise MediaToolFault(
            "the output header probe could not finish: " + _result_problem(result)
        )
    if _result_code(result) != 0:
        raise MediaToolFault(
            "the output header probe could not read the file (status "
            f"{_result_code(result)})"
        )
    return _parse_json_object(_result_output(result), "the output header probe")


def _validate_proof_header(data: dict, expected_moment: datetime.datetime) -> Optional[str]:
    fmt = data.get("format") if isinstance(data.get("format"), dict) else {}
    format_name = str(fmt.get("format_name", ""))
    if "mp4" not in format_name.split(","):
        return "the generated output is not an MP4 file"
    tags = fmt.get("tags") if isinstance(fmt.get("tags"), dict) else {}
    if not _format_creation_time_present(tags.get("creation_time"), expected_moment):
        return "the generated output did not keep its creation time"
    try:
        duration = float(str(fmt.get("duration", "")))
        start_time = float(str(fmt.get("start_time", "0")))
    except (TypeError, ValueError):
        return "the generated output has no readable timestamp"
    if duration <= 0.0 or abs(start_time) > 0.001:
        return "the generated output's timestamp did not read back correctly"
    streams = data.get("streams") if isinstance(data.get("streams"), list) else []
    video = next(
        (s for s in streams if isinstance(s, dict) and s.get("codec_type") == "video"),
        None,
    )
    audio = next(
        (s for s in streams if isinstance(s, dict) and s.get("codec_type") == "audio"),
        None,
    )
    if video is None or audio is None:
        return "the generated output is missing its picture or sound stream"
    if video.get("codec_name") != "h264":
        return f"the generated picture is not H.264 ({video.get('codec_name')})"
    if str(video.get("profile", "")).casefold() != "high":
        return f"the generated picture is not in the expected High profile ({video.get('profile')})"
    if video.get("pix_fmt") != clip_normalizer.TARGET_PIXEL_FORMAT:
        return f"the generated picture is not in the expected pixel format ({video.get('pix_fmt')})"
    if (
        video.get("width") != clip_normalizer.LONGEST_SIDE
        or video.get("height") != clip_normalizer.SHORTEST_SIDE
    ):
        return (
            "the generated picture size is not "
            f"{clip_normalizer.LONGEST_SIDE}x{clip_normalizer.SHORTEST_SIDE} "
            f"({video.get('width')}x{video.get('height')})"
        )
    if str(video.get("r_frame_rate")) != f"{clip_normalizer.TARGET_FRAME_RATE}/1":
        return f"the generated picture is not at the expected frame rate ({video.get('r_frame_rate')})"
    if audio.get("codec_name") != "aac":
        return f"the generated sound codec is not AAC ({audio.get('codec_name')})"
    if str(audio.get("sample_rate")) != str(clip_normalizer.TARGET_AUDIO_SAMPLE_RATE):
        return f"the generated sound rate is not 48 kHz ({audio.get('sample_rate')})"
    if int(audio.get("channels") or 0) != clip_normalizer.TARGET_AUDIO_CHANNELS:
        return f"the generated sound is not stereo ({audio.get('channels')})"
    return None


def _validate_packet_timing(toolchain: Toolchain, path: str, runner, lease) -> Optional[str]:
    header_result = _tool_command_result(
        runner,
        cleanup_engine.build_source_header_command(toolchain.ffmpeg_path, path),
        lease=lease,
    )
    if _result_problem(header_result):
        raise MediaToolFault(
            "the timing header probe could not finish: "
            + _result_problem(header_result)
        )
    if _result_code(header_result) != 0:
        return "the timing header probe could not read the generated output"
    header = cleanup_engine.parse_source_header(_result_output(header_result))
    if header.unsafe or not header.format_seen:
        return "the generated output's timing header was incomplete or malformed"
    if (
        header.container_start is None
        or header.container_duration is None
        or header.container_duration <= 0
    ):
        return "the generated output has no positive container timing"
    if not header.video_seen or not header.audio_seen:
        return "the generated output's timing header is missing a stream"
    if (
        header.video_time_base is None
        or header.video_time_base <= 0
        or header.audio_time_base is None
        or header.audio_time_base <= 0
    ):
        return "the generated output's stream time base is missing"

    video_result = _tool_command_result(
        runner,
        cleanup_engine.build_source_packets_command(toolchain.ffmpeg_path, path),
        lease=lease,
    )
    if _result_problem(video_result):
        raise MediaToolFault(
            "the picture packet probe could not finish: "
            + _result_problem(video_result)
        )
    if _result_code(video_result) != 0:
        return "the picture packet probe could not read the generated output"
    video_packets = cleanup_engine.parse_source_packets(_result_output(video_result))
    if (
        video_packets.unsafe
        or not video_packets.seen
        or video_packets.count <= 0
        or video_packets.gap_ticks
        or video_packets.overlap_ticks
        or video_packets.non_tiling
    ):
        return "the generated picture packet timing is not contiguous"

    audio_result = _tool_command_result(
        runner,
        cleanup_engine.build_source_audio_packets_command(
            toolchain.ffmpeg_path, path
        ),
        lease=lease,
    )
    if _result_problem(audio_result):
        raise MediaToolFault(
            "the sound packet probe could not finish: "
            + _result_problem(audio_result)
        )
    if _result_code(audio_result) != 0:
        return "the sound packet probe could not read the generated output"
    audio_packets = cleanup_engine.parse_source_packets(_result_output(audio_result))
    if (
        audio_packets.unsafe
        or not audio_packets.seen
        or audio_packets.count <= 0
        or audio_packets.gap_ticks
        or audio_packets.overlap_ticks
        or audio_packets.non_tiling
    ):
        return "the generated sound packet timing is not contiguous"

    if (
        video_packets.min_start_ticks is None
        or video_packets.max_end_ticks is None
        or audio_packets.min_start_ticks is None
        or audio_packets.max_end_ticks is None
    ):
        return "the generated packet timing endpoints were missing"
    video_end = video_packets.max_end_ticks * header.video_time_base
    audio_end = audio_packets.max_end_ticks * header.audio_time_base
    if abs(audio_end - video_end) > header.audio_time_base * 1024 + header.audio_time_base:
        return (
            "the generated sound packet end does not line up with its picture end "
            f"({float(audio_end):.6f} vs {float(video_end):.6f})"
        )
    container_end = header.container_start + header.container_duration
    media_end = max(video_end, audio_end)
    if abs(container_end - media_end) > header.video_time_base * 512:
        return "the generated container duration does not match its packet timing"
    return None


def prove_readiness(
    ffmpeg_setting: str,
    *,
    runner,
    lease=None,
    scratch_parent: Optional[str] = None,
    which: Callable[[str], Optional[str]] = shutil.which,
    native_check: Optional[Callable[[str], bool]] = None,
) -> ToolchainReadiness:
    """Prove the Android media toolchain with generated media in private scratch.

    No recording is scanned or changed.  Only this call's own generated files
    in its own temporary folder are used and removed.
    """
    resolution = resolve_toolchain(
        ffmpeg_setting,
        runner=runner,
        lease=lease,
        which=which,
        native_check=native_check,
    )
    if not resolution.ready:
        return ToolchainReadiness(
            ready=False,
            lines=resolution.lines,
            problem=resolution.problem,
        )
    toolchain = resolution.toolchain
    lines = [
        f"Media tools: FFmpeg at '{toolchain.ffmpeg_path}' (version {toolchain.version}).",
        f"Media tools: FFprobe at '{toolchain.ffprobe_path}' (version {toolchain.version}).",
    ]
    try:
        prove_pinned_encoder(toolchain.ffmpeg_path, runner, lease=lease)
    except MediaToolFault as error:
        return ToolchainReadiness(
            ready=False,
            lines=tuple(lines + [f"Media tools: not ready. {error}"]),
            problem="the media tools could not be started; nothing was changed",
            toolchain=toolchain,
        )
    except clip_normalizer.NoEncoderAvailable as error:
        return ToolchainReadiness(
            ready=False,
            lines=tuple(
                lines
                + [
                    f"Media tools: not ready. The software H.264 encoder failed: {error}"
                ]
            ),
            problem=(
                "the software H.264 encoder failed its trial; nothing was changed"
            ),
            toolchain=toolchain,
        )

    scratch = tempfile.mkdtemp(prefix="tg-cleanup-media-proof-", dir=scratch_parent)
    smoke_path = os.path.join(scratch, "proof.mp4")
    failed_problem = ""
    cleanup_problem = ""
    try:
        encode_command = clip_normalizer.build_capability_command(
            toolchain.ffmpeg_path, PINNED_ENCODER, smoke_path
        )
        encoded = _tool_command_result(
            runner, encode_command, lease=lease
        )
        if _result_problem(encoded):
            failed_problem = (
                "the generated test Clip could not be encoded: "
                + _result_problem(encoded)
            )
        elif _result_code(encoded) != 0 or not clip_normalizer.has_content(smoke_path):
            failed_problem = (
                "the generated test Clip was not written with software H.264/AAC "
                f"(status {_result_code(encoded)})"
            )
        else:
            try:
                validate_local_mp4(smoke_path)
                data = _ffprobe_json_header(
                    toolchain.ffprobe_path, smoke_path, runner, lease
                )
                header_problem = _validate_proof_header(
                    data, clip_normalizer.CAPABILITY_CREATION_TIME
                )
                container_duration = 0.0
                if not header_problem:
                    try:
                        container_duration = float(
                            str(data.get("format", {}).get("duration", ""))
                        )
                    except (TypeError, ValueError):
                        header_problem = (
                            "the generated output has no readable timestamp"
                        )
                if header_problem:
                    failed_problem = header_problem
                else:
                    timing_problem = _validate_packet_timing(
                        toolchain, smoke_path, runner, lease
                    )
                    if timing_problem:
                        failed_problem = timing_problem
                    else:
                        decoded = _tool_command_result(
                            runner,
                            cleanup_engine.build_decoded_facts_command(
                                toolchain.ffmpeg_path, smoke_path
                            ),
                            lease=lease,
                        )
                        if _result_problem(decoded):
                            failed_problem = (
                                "the generated test Clip could not be decoded: "
                                + _result_problem(decoded)
                            )
                        else:
                            facts = cleanup_engine.parse_decoded_facts(
                                _result_output(decoded)
                            )
                            if (
                                _result_code(decoded) != 0
                                or facts is None
                                or facts.frame_count <= 0
                                or facts.seconds <= 0.0
                            ):
                                failed_problem = (
                                    "the generated test Clip did not decode into pictures"
                                )
                            elif abs(facts.seconds - container_duration) > (
                                1.0 / clip_normalizer.TARGET_FRAME_RATE + 1e-6
                            ):
                                failed_problem = (
                                    "the generated test Clip's picture timestamp did "
                                    "not read back correctly"
                                )
                if not failed_problem:
                    audio = probe_audio(
                        toolchain.ffmpeg_path,
                        toolchain.ffprobe_path,
                        smoke_path,
                        runner,
                        lease=lease,
                    )
                    if not audio.usable:
                        failed_problem = (
                            "the generated test Clip's sound did not pass its "
                            f"strict decode ({audio.case})"
                        )
                    elif abs(audio.seconds - facts.seconds) > (
                        AAC_FRAME_SECONDS + 0.001
                    ):
                        failed_problem = (
                            "the generated test Clip's sound timestamp did not "
                            "read back correctly"
                        )
            except (InvalidMediaInput, MediaToolFault) as error:
                failed_problem = str(error)
            except Exception as error:  # a missing proof is never readiness
                failed_problem = f"the generated media proof failed: {error}"
    finally:
        try:
            shutil.rmtree(scratch)
        except OSError as error:
            cleanup_problem = (
                f"Media tools: temporary proof files could not be removed at "
                f"'{scratch}': {error}"
            )

    if cleanup_problem:
        return ToolchainReadiness(
            ready=False,
            lines=tuple(lines + [cleanup_problem]),
            problem="temporary proof files were left behind; nothing was changed",
            toolchain=toolchain,
        )
    if failed_problem:
        return ToolchainReadiness(
            ready=False,
            lines=tuple(lines + [f"Media tools: not ready. {failed_problem}"]),
            problem=failed_problem + "; nothing was changed",
            toolchain=toolchain,
        )
    lines.append(
        "Media tools: ready. Generated software H.264/AAC MP4 was encoded, "
        "decoded, and checked for stream headers, creation time and packet timing. "
        "No recording was scanned or changed."
    )
    return ToolchainReadiness(ready=True, lines=tuple(lines), toolchain=toolchain)
