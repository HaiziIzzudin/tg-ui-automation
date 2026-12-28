"""Tests for the engine that cleans one Day Folder.

Every boundary is a fake: the recording tool is a scripted callable, the
capability probe answers on demand, the recycle bin is a folder that collects
what would have gone to it, free space is a fixed number, and the clock only
moves when the code asks to sleep. So no test starts a process, touches a real
recycle bin, or waits for real seconds.

The filesystems are real but tiny: one temporary folder per test, with a handful
of small files standing in for Clips. One test at the end starts the real tool
on a two-second synthetic Clip and skips with a clear message when the tool is
absent; it is the only test that spends time in a real encoder.
"""
import datetime
import hashlib
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fractions import Fraction

# Add the parent directory to sys.path so we can import cleanup_engine
sys.path.insert(0, str(Path(__file__).parent.parent))

from core import test_seam
from core import cleanup_engine
from core import cleanup_checks
from core import clip_normalizer
from core import index_rebuild
from core.cleanup_engine import (
    DAY_NOTE_NAME,
    EXIT_BAD_INPUT,
    EXIT_COMPLETE,
    EXIT_STOPPED,
    TEMP_PREFIX,
    DayCleanup,
    DayNote,
    NoteError,
    NoteRecord,
    day_file_name,
    parse_clip_name,
    parse_decoded_facts,
    recording_day_from_folder_name,
)

# 2026-01-05 is a Monday. The Day Folder's date and the Clips' dates match it,
# so a test that fails does so for the reason it names.
DAY = datetime.date(2026, 1, 5)
DAY_FOLDER_NAME = "Clips-20260105"

# The three ways the index-rebuild program can answer, as the fake scripts them.
# A Clip with no script rebuilds into the ten seconds its name promised.
REBUILD_WRITES_NOTHING = object()
REBUILD_VANISHES = object()


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class FakeClock:
    """A clock that only moves when something sleeps.

    Every sleeping call runs the hooks installed on it, which is how a test says
    "the recorder wrote another chunk while the cleanup was waiting".
    """

    def __init__(self):
        self.now = 0.0
        self.on_sleep = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        for hook in list(self.on_sleep):
            hook()


class FakeRecordingTool:
    """Stands in for the recording tool: records commands, writes fake files.

    ``media`` maps a path to the ``(frames, seconds)`` the picture decode will
    report for it: the pictures the file holds itself, and the end of its picture
    timeline. ``converted`` maps a path to what the day's own 30-frames-a-second
    conversion makes of that picture — the number the file will contribute to a
    day. It is set by hand and never computed here, because the conversion is a
    measurement the real tool makes, and a fake that guessed it would be
    restating the arithmetic under test.

    ``sounds`` maps a path to what its SOUND decode answers, as
    ``(return_code, microseconds)``. A Clip with no entry answers like a healthy
    one: the decode succeeds and yields ``sound_ends``, or its own length. The
    three broken shapes are spelled by :data:`SOUND_EMPTY`,
    :data:`SOUND_ABSENT` and :data:`SOUND_CORRUPT`, and each is the exact report
    the real tool was measured to print.

    ``sound_ends`` maps a written file to the length its sound decode reports:
    the day file's own length. A filter merge ends its sound at its pictures and
    a group join adds the encoder's final padding, exactly as the measured files
    did.

    ``shapes`` maps a path to the picture size the frame reading answers. A Clip
    with no entry is wide, which is what every Clip was written as before a shape
    was read, so no older test had to change.

    ``rebuilds`` scripts the index-rebuild program, keyed by the broken Clip it is
    asked to repair. A value is the ``(frames, seconds)`` the rebuilt file holds,
    or :data:`REBUILD_WRITES_NOTHING` for a program that runs and produces no
    file, or :data:`REBUILD_VANISHES` for one that can no longer be started at
    all. ``rebuild_references`` records the reference each rebuild was given, and
    ``rebuild_outputs`` the file it wrote.

    ``blackness`` maps a path to what its picture really shows, as
    ``(black_seconds, frozen_from_start)``. A Clip with no entry shows a picture
    that is not black and changes, which is what a real recording is.
    ``pictureless`` names the Clips whose header holds no picture stream at all.
    ``peaks`` maps a path to the loudest moment of its sound in dB; a Clip with
    no entry is a real recording's level.
    """

    def __init__(self):
        self.commands = []
        self.media = {}
        self.converted = {}
        self.sounds = {}
        self.sound_ends = {}
        self.shapes = {}
        # What a Clip holds that was ever recorded: how much of its picture is
        # black and whether it ever changed, whether it has a picture at all, and
        # how loud its sound gets.
        self.blackness = {}
        self.pictureless = set()
        self.peaks = {}
        # The codec word each file's header prints. A file with no entry is H.265,
        # which is what the live ladder picks when it can.
        self.codecs = {}
        # The damaged shapes the ladder meets. ``damaged_clips`` is a path whose
        # armed picture decode finishes with the damage detector's status: every
        # picture it could read came out, and its own status says one could not.
        # ``prefixes`` is where the tolerant read says the readable picture stops,
        # which is what the cut works inside. ``declared`` is what the container
        # says it recorded, which is the only honest figure for Missing Time.
        self.damaged_clips = set()
        self.prefixes = {}
        self.declared = {}
        # Exact source timing facts for healthy Clips, keyed by path. A Clip
        # without an entry answers the same defaults every older test expects:
        # declared span = declared override else media seconds, picture endpoint
        # = media seconds, contiguous picture interval, sound end = media
        # seconds. A knob may override start_time, duration, video_time_base,
        # video_start_time, video_duration, audio (None or (start, duration)),
        # audio_start_time, audio_duration, or packets=[(start, duration), ...].
        self.source_timings = {}
        # The cut is scripted per Clip: a list of ``(frames, seconds)`` the
        # segmenter really writes. Without a script the cut is derived from the
        # readable prefix, in five-second pieces, which is what the segmenter does
        # on a Clip whose keyframes are close together.
        self.cut_plan = {}
        self.cut_damage = {}
        self.cut_sounds = {}
        self.cut_sounds_all = {}
        # The index-rebuild program, scripted per broken Clip.
        self.rebuilds = {}
        self.rebuild_prefixes = {}
        self.rebuild_damage = set()
        # A file whose tolerant read answers nothing at all, even though its
        # ordinary read produced pictures: a rebuilt index that is still rotten
        # everywhere it matters.
        self.tolerant_reads_return_nothing = set()
        self.rebuild_references = {}
        self.rebuild_outputs = []
        # The identity of each file's picture payload sequence. A copying
        # command inherits its source's identity, so a reproduced picture keeps
        # the same ordered payload hashes.
        self.picture_ids = {}
        # What the read-only normalized sound observation answers, keyed by
        # source path. A missing entry answers the source's sound duration at
        # 48,000 samples a second.
        self.normalized_samples = {}
        self.normalized_failures = set()
        # The complete decoded source sound frame read (``ashowinfo``), keyed by
        # source path as a list of ``(pts_samples, nb_samples)`` or
        # ``(pts_samples, nb_samples, sample_rate)``. A missing entry derives a
        # contiguous frame run from the source sound duration.
        self.audio_frames = {}
        self.audio_frames_failures = set()
        # Decoded sound profile for the overlap corroboration probe, keyed by
        # path (inherited through writes like picture_ids). Missing = "tone".
        self.sound_profiles = {}

    def shape(self, tool_path, path):
        """Answer the picture's size the way one written frame would.

        A file this fake wrote answers the box its own command named, so a day
        file and a Fixed Copy measure the frame they were really written in. A
        path the test scripted answers that, and a Clip with no entry is wide,
        which is what every Clip was written as before a shape was read.
        """
        remembered = self._lookup(self.shapes, path)
        if remembered is not None:
            return remembered
        return clip_normalizer.LANDSCAPE

    def _is_pictureless(self, source):
        """True when the fake knows *source* holds no picture stream.

        The set is keyed by the name the file was written under, so a day file
        that was renamed at the top answers through the same temporary name its
        bytes were written as.
        """
        if str(source) in self.pictureless:
            return True
        table = {path: True for path in self.pictureless}
        return self._lookup(table, source) is True

    @staticmethod
    def _temporary_name(path):
        """Return the real name a temporary name stands for, or None.

        The engine writes the day file under the cleanup's temporary name inside
        the Person Folder and renames it to its real name at the top of the Day
        Folder. The fake remembers a file by the name it was written under, so a
        decode of the real name is answered by that temporary name's own facts:
        the rename moved the bytes, it did not change what they are. The
        temporary name carries a token unique to the run in front of the real
        name, so a lookup matches the ending, never the whole name. Only a
        temporary name is matched, never a plain base name, because an Original
        Clip can legitimately carry the same name as its day file.
        """
        name = os.path.basename(str(path))
        if name.startswith(cleanup_engine.TEMP_PREFIX):
            return None
        return name

    def _lookup(self, table, path):
        """Answer *path*'s entry in *table*, following a rename when needed."""
        key = str(path)
        if key in table:
            return table[key]
        wanted = self._temporary_name(key)
        if wanted is None:
            return None
        prefix = cleanup_engine.TEMP_PREFIX
        matches = []
        for stored, value in table.items():
            base = os.path.basename(stored)
            if not base.startswith(prefix):
                continue
            inner = base[len(prefix):]
            # A day file's temporary name is the run's own token, one dash, and
            # the real name; drop the token and compare the name exactly. A
            # sound-correction candidate carries one more ``sound-`` marker.
            token = re.match(r"^[0-9a-f]{8}-", inner)
            if token:
                inner = inner[token.end():]
            if inner.startswith("sound-"):
                inner = inner[len("sound-"):]
            if inner == wanted:
                matches.append(value)
        if matches:
            # The correction candidate is written after its retained baseline,
            # so the newest matching table entry is the live artifact.
            return matches[-1]
        return None

    def converted_count(self, path):
        """Return the pictures *path* contributes through the day's conversion."""
        converted = self._lookup(self.converted, path)
        if converted is not None:
            return converted
        facts = self._lookup(self.media, path)
        return facts[0] if facts else 0

    def __call__(self, command):
        command = list(command)
        self.commands.append(command)

        # The index-rebuild program is its own process and speaks its own
        # command line: a healthy reference, a broken Clip, and -dst.
        if index_rebuild.QUIET_FLAG in command and "-dst" in command:
            return self._rebuild(command)

        # The complete decoded source sound frame probe prints one ashowinfo
        # record per decoded source audio frame.
        if any("ashowinfo" in str(part) for part in command):
            return self._source_audio_frames_answer(command)

        # The decoded overlap corroboration probe asks astats for metrics over
        # a trimmed window; the normalized count probe asks only for a count.
        if any("astats=metadata=1:reset=0" in str(part) for part in command):
            if "-ac" in command:
                return self._sound_overlap_answer(command)
            return self._normalized_sound_answer(command)

        # The source timing probes are ffprobe commands with compact output.
        if "-show_entries" in command:
            entries = command[command.index("-show_entries") + 1]
            if "frame=" in entries:
                return self._source_picture_frames_answer(command)
            if "packet=" in entries:
                return self._source_packets_answer(command)
            return self._source_header_answer(command)

        # The content probes: the two questions the Empty Clip test asks about a
        # Clip's own picture and its own sound.
        if "blackdetect" in " ".join(command):
            return self._content_answer(command)
        if "volumedetect" in " ".join(command):
            return self._peak_answer(command)

        if "-progress" in command:
            return self._decode(command)

        # Asking a file for its own header: no output, so the tool prints the
        # facts and stops. The fake answers the declared length it was told.
        if self._asks_for_the_header(command):
            return self._header(command)

        # Cutting a damaged Clip into pieces. The pieces are written where the
        # pattern says, numbered from zero like the real segmenter.
        if self._cuts_pieces(command):
            return self._cut(command)

        # The encoder trial encodes a few frames to the null sink and writes no
        # file. Only its exit status is an answer.
        if command[-1] == "-":
            return test_seam.LegacyCommandOutcome(0, "")

        # A Picture Rescue builds a black picture from a synthetic source and
        # keeps the Clip's real sound. It is answered from the colour string
        # itself: the box, the rate and the length are all written there.
        if self._builds_a_black_picture(command):
            return self._black_picture(command)

        sources = self._sources_of(command)
        if sources is None:
            return test_seam.LegacyCommandOutcome(1, "cannot open the input")

        for source in sources:
            if self._lookup(self.media, source) is None:
                return test_seam.LegacyCommandOutcome(1, "cannot open the input")

        output = command[-1]
        correction = bool(
            any(
                "apad=whole_len=" in str(part)
                for part in command
            )
        )
        if correction:
            # The sample-addressed writer copies the baseline picture unchanged
            # and normalizes the admitted source sound once to the planned
            # sample count.
            content = b"corrected copy"
            frames, seconds = self._lookup(self.media, sources[0])
            self.sound_ends[output] = self._correction_sound_end(command, seconds)
            self.shapes[output] = self.shape(None, sources[0])
            self.codecs[output] = self._lookup(self.codecs, sources[0]) or "h264"
            converted = self.converted_count(sources[0])
            if len(sources) > 1:
                knob = self._lookup(self.source_timings, sources[0]) or {}
                origin = Fraction(str(knob.get("audio_start_time", 0)))
                self.source_timings[output] = {
                    "start_time": knob.get("start_time", 0),
                    "duration": max(seconds, float(self._correction_sound_end_spans(command, origin))),
                    "video_start_time": knob.get("video_start_time", 0),
                    "video_duration": knob.get("video_duration", seconds),
                    "audio_start_time": float(origin),
                    "audio_duration": float(self._correction_sound_end_spans(command, origin)),
                    "audio": (float(origin), float(self._correction_sound_end_spans(command, origin))),
                }
        elif "-c:v" in command and command[command.index("-c:v") + 1] == "copy":
            # A remux carries the picture and its timeline across untouched, and
            # the sound chain cuts the sound at that picture.
            content = b"fixed copy"
            frames, seconds = self._lookup(self.media, sources[0])
            self.sound_ends[output] = seconds
            self.shapes[output] = self.shape(None, sources[0])
            self.codecs[output] = self._lookup(self.codecs, sources[0]) or "h264"
            # A copied picture keeps its own frame rate, so its count through the
            # day's conversion is its own length at 30 a second.
            converted = int(round(seconds * clip_normalizer.TARGET_FRAME_RATE))
        elif "-filter_complex" in command:
            # The filter merge re-times every input through the conversion, so
            # the file holds exactly the sum of those counts, at 30 a second.
            content = b"merged picture"
            frames = sum(self.converted_count(source) for source in sources)
            seconds = frames / clip_normalizer.TARGET_FRAME_RATE
            self.sound_ends[output] = seconds
            box = self._written_box(command)
            if box is not None:
                self.shapes[output] = box
            self.codecs[output] = self._written_codec(command)
            converted = frames
        else:
            # The demuxer join copies the groups one after another, each starting
            # where the previous one ended, and adds one final sound frame.
            content = b"joined groups"
            frames = sum(self._lookup(self.media, source)[0] for source in sources)
            seconds = sum(self._lookup(self.media, source)[1] for source in sources)
            self.sound_ends[output] = seconds + SOUND_FRAME_SECONDS
            self.shapes[output] = self.shape(None, sources[0])
            self.codecs[output] = self._lookup(self.codecs, sources[0]) or "h264"
            converted = sum(self.converted_count(source) for source in sources)
            if all(self._is_pictureless(source) for source in sources):
                self.pictureless.add(str(output))
        Path(output).write_bytes(content)
        self.media[output] = (frames, seconds)
        self.converted[output] = converted
        if output not in self.picture_ids:
            inherited = self._lookup(self.picture_ids, sources[0])
            self.picture_ids[output] = inherited or str(sources[0])
        if output not in self.sound_profiles:
            inherited_profile = self._lookup(self.sound_profiles, sources[0])
            if inherited_profile is not None:
                self.sound_profiles[output] = inherited_profile
        if "-vn" in command:
            # The sound-only day writes no picture stream at all.
            self.pictureless.add(str(output))
        return test_seam.LegacyCommandOutcome(0, "")

    def _correction_sound_end_spans(self, command, origin):
        boundary = 0
        for part in command:
            text = str(part)
            if "end_sample=" in text:
                try:
                    boundary = int(text.split("end_sample=", 1)[1].split(",")[0].split("]")[0])
                except ValueError:
                    boundary = 0
        return Fraction(boundary, clip_normalizer.TARGET_AUDIO_SAMPLE_RATE) + origin

    def _correction_sound_end(self, command, seconds):
        knob_origin = Fraction(0)
        end = self._correction_sound_end_spans(command, knob_origin)
        return float(end)

    def _sound_overlap_answer(self, command):
        source = command[command.index("-i") + 1]
        samples = 0
        for part in command:
            text = str(part)
            if "atrim=start_sample=" in text:
                body = text.split("atrim=start_sample=", 1)[1]
                start_text, _, end_text = body.partition(":end_sample=")
                end_text = end_text.split(",", 1)[0]
                samples = max(0, int(end_text) - int(start_text))
            elif "atrim=start=" in text:
                body = text.split("atrim=start=", 1)[1]
                start_text, _, end_text = body.partition(":end=")
                end_text = end_text.split(",", 1)[0]
                samples = max(
                    0,
                    int(round((float(end_text) - float(start_text)) * 48_000)),
                )
        samples = int(samples)
        profile = self._lookup(self.sound_profiles, source) or "tone"
        if profile == "tone":
            rms, peak, rate = -20.0, -16.0, 0.018333
        elif profile == "other_content":
            rms, peak, rate = -20.0, -16.0, 0.036667
        elif profile == "silent":
            rms, peak, rate = -100.0, -100.0, 0.0
        elif profile == "different_level":
            rms, peak, rate = -30.0, -26.0, 0.018333
        else:
            rms, peak, rate = -20.0, -16.0, 0.018333
        return test_seam.LegacyCommandOutcome(
            0,
            f"RMS level dB: {rms:.6f}\n"
            f"Peak level dB: {peak:.6f}\n"
            f"Zero crossings rate: {rate:.6f}\n"
            f"Number of samples: {samples}\n",
        )

    def _source_audio_frames_answer(self, command):
        """Answer the complete decoded source sound frame read."""
        source = command[command.index("-i") + 1]
        if str(source) in self.audio_frames_failures:
            return test_seam.LegacyCommandOutcome(
                1, "decoded source sound read failed\n"
            )
        facts = self._lookup(self.media, source)
        if facts is None:
            return test_seam.LegacyCommandOutcome(
                1, f"{source}: No such file or directory\n"
            )
        knob = self._lookup(self.source_timings, source) or {}
        rate = int(knob.get("sample_rate", 48000))
        override = self._lookup(self.audio_frames, source)
        if override is not None:
            frames = list(override)
        elif "audio_frames" in knob:
            frames = list(knob["audio_frames"])
        else:
            if "audio" in knob:
                audio = knob["audio"]
                duration = Fraction(0) if audio is None else Fraction(str(audio[1]))
            else:
                sound_end = self._lookup(self.sound_ends, source)
                sound_seconds = (
                    sound_end if sound_end is not None else facts[1]
                )
                duration = Fraction(str(sound_seconds))
            total = int(duration * rate)
            start_seconds = knob.get("audio_start_time", knob.get("start_time", 0))
            cursor = int(Fraction(str(start_seconds)) * rate)
            frames = []
            remaining = total
            while remaining > 0:
                chunk = min(1024, remaining)
                frames.append((cursor, chunk))
                cursor += chunk
                remaining -= chunk
        lines = []
        for index, entry in enumerate(frames):
            if len(entry) == 3:
                pts, samples, frame_rate = entry
            else:
                pts, samples = entry
                frame_rate = rate
            lines.append(
                f"[Parsed_ashowinfo_0 @ 0000000000000000] n:{index} "
                f"pts:{int(pts)} pts_time:0 fmt:fltp channels:2 "
                f"chlayout:stereo rate:{int(frame_rate)} "
                f"nb_samples:{int(samples)} checksum:0\n"
            )
        return test_seam.LegacyCommandOutcome(0, "".join(lines))

    def _normalized_sound_answer(self, command):
        source = command[command.index("-i") + 1]
        if str(source) in self.normalized_failures:
            return test_seam.LegacyCommandOutcome(1, "normalized sound read failed\n")
        override = self._lookup(self.normalized_samples, source)
        if override is not None:
            samples = int(override)
        else:
            knob = self._lookup(self.source_timings, source) or {}
            if "audio" in knob and knob["audio"] is not None:
                duration = Fraction(str(knob["audio"][1]))
            else:
                sound_end = self._lookup(self.sound_ends, source)
                facts = self._lookup(self.media, source)
                duration = Fraction(str(
                    sound_end if sound_end is not None else (facts[1] if facts else 0)
                ))
            samples = int(duration * clip_normalizer.TARGET_AUDIO_SAMPLE_RATE)
        return test_seam.LegacyCommandOutcome(
            0, f"Number of samples: {samples}\n"
        )

    @staticmethod
    def _source_time_base(knob):
        value = knob.get("video_time_base", (1, 1_000_000))
        if isinstance(value, str):
            numerator, denominator = value.split("/")
            return Fraction(int(numerator), int(denominator))
        return Fraction(value[0], value[1])

    @staticmethod
    def _source_seconds(value):
        if isinstance(value, Fraction):
            return value
        return Fraction(str(value))

    def _source_header_answer(self, command):
        """Answer the exact ffprobe header probe from declared/media facts."""
        source = command[-1]
        facts = self._lookup(self.media, source)
        declared_override = self._lookup(self.declared, source)
        if facts is None and declared_override is None:
            return test_seam.LegacyCommandOutcome(
                1, f"{source}: No such file or directory\n"
            )
        media_seconds = Fraction(str(facts[1])) if facts else Fraction(0)
        sound_end_override = self._lookup(self.sound_ends, source)
        sound_seconds = (
            Fraction(str(sound_end_override))
            if sound_end_override is not None
            else media_seconds
        )
        if declared_override is not None:
            declared = Fraction(str(declared_override))
        else:
            declared = max(media_seconds, sound_seconds)
        knob = self._lookup(self.source_timings, source) or {}
        start = self._source_seconds(knob.get("start_time", 0))
        declared = self._source_seconds(knob.get("duration", declared))
        time_base = self._source_time_base(knob)
        video_start = self._source_seconds(knob.get("video_start_time", start))
        video_duration = self._source_seconds(
            knob.get("video_duration", media_seconds)
        )

        def stamp(seconds):
            return f"{float(seconds):.6f}"

        def ticks(seconds):
            return int(seconds / time_base)

        lines = [
            "stream|index=0|codec_type=video|time_base=%d/%d|start_pts=%d|"
            "start_time=%s|duration_ts=%d|duration=%s"
            % (
                time_base.numerator,
                time_base.denominator,
                ticks(video_start),
                stamp(video_start),
                ticks(video_duration),
                stamp(video_duration),
            )
        ]
        if "audio" in knob:
            audio = knob["audio"]
            if audio is not None:
                audio_start = self._source_seconds(audio[0])
                audio_duration = self._source_seconds(audio[1])
            else:
                audio_start = audio_duration = None
        else:
            if self._lookup(self.sounds, source) == SOUND_ABSENT:
                audio_start = audio_duration = None
            else:
                audio_start = self._source_seconds(
                    knob.get("audio_start_time", start)
                )
                audio_duration = self._source_seconds(
                    knob.get("audio_duration", sound_seconds)
                )
        if audio_start is not None:
            audio_base = Fraction(1, 1_000_000)
            lines.append(
                "stream|index=1|codec_type=audio|sample_rate=%d|"
                "time_base=1/1000000|"
                "start_pts=%d|start_time=%s|duration_ts=%d|duration=%s"
                % (
                    int(knob.get("sample_rate", 48000)),
                    int(audio_start / audio_base),
                    stamp(audio_start),
                    int(audio_duration / audio_base),
                    stamp(audio_duration),
                )
            )
        lines.append(
            "format|start_time=%s|duration=%s" % (stamp(start), stamp(declared))
        )
        return test_seam.LegacyCommandOutcome(0, "\n".join(lines) + "\n")

    def _source_packets_answer(self, command):
        """Answer the exact ffprobe picture or sound packet probe."""
        source = command[-1]
        facts = self._lookup(self.media, source)
        if facts is None:
            return test_seam.LegacyCommandOutcome(
                1, f"{source}: No such file or directory\n"
            )
        knob = self._lookup(self.source_timings, source) or {}
        audio_probe = (
            "-select_streams" in command
            and command[command.index("-select_streams") + 1] == "a:0"
        )
        if audio_probe:
            time_base = Fraction(1, 1_000_000)
            if "audio_packets" in knob:
                intervals = [
                    (self._source_seconds(pts), self._source_seconds(duration))
                    for pts, duration in knob["audio_packets"]
                ]
            elif "audio" in knob:
                audio = knob["audio"]
                if audio is None:
                    intervals = []
                else:
                    intervals = [
                        (
                            self._source_seconds(audio[0]),
                            self._source_seconds(audio[1]),
                        )
                    ]
            elif self._lookup(self.sounds, source) == SOUND_ABSENT:
                intervals = []
            else:
                sound_end_override = self._lookup(self.sound_ends, source)
                sound_seconds = (
                    sound_end_override
                    if sound_end_override is not None
                    else facts[1]
                )
                intervals = [
                    (
                        self._source_seconds(
                            knob.get("audio_start_time", knob.get("start_time", 0))
                        ),
                        self._source_seconds(
                            knob.get("audio_duration", sound_seconds)
                        ),
                    )
                ]
        else:
            time_base = self._source_time_base(knob)
            if "packets" in knob:
                intervals = [
                    (self._source_seconds(pts), self._source_seconds(duration))
                    for pts, duration in knob["packets"]
                ]
            else:
                start = self._source_seconds(
                    knob.get("picture_start_time", knob.get("start_time", 0))
                )
                frames, seconds = facts
                total_ticks = int(self._source_seconds(seconds) / time_base)
                start_ticks = int(start / time_base)
                if frames and frames > 0 and total_ticks >= frames:
                    # The default written file is a real picture sequence: one
                    # presented interval per picture, splitting any remainder
                    # deterministically so the span stays exact.
                    base_ticks, remainder = divmod(total_ticks, frames)
                    intervals = []
                    cursor = start_ticks
                    for index in range(frames):
                        duration_ticks = base_ticks + (1 if index < remainder else 0)
                        intervals.append(
                            (
                                Fraction(cursor) * time_base,
                                Fraction(duration_ticks) * time_base,
                            )
                        )
                        cursor += duration_ticks
                else:
                    intervals = [(start, self._source_seconds(facts[1]))]
        lines = []
        want_hash = "-show_data_hash" in command
        picture_id = self._lookup(self.picture_ids, source) or str(source)
        for index, (pts, duration) in enumerate(intervals):
            pts_ticks = int(pts / time_base)
            duration_ticks = int(duration / time_base)
            line = f"packet|pts={pts_ticks}|duration={duration_ticks}"
            if want_hash:
                digest = hashlib.md5(
                    f"{picture_id}|{index}|{pts_ticks}|{duration_ticks}".encode(
                        "utf-8"
                    )
                ).hexdigest()
                line += f"|data_hash=MD5:{digest}"
            lines.append(line + "\n")
        return test_seam.LegacyCommandOutcome(0, "".join(lines))

    def _source_picture_frames_answer(self, command):
        """Answer the decoded presented picture timestamp probe."""
        source = command[-1]
        facts = self._lookup(self.media, source)
        if facts is None:
            return test_seam.LegacyCommandOutcome(
                1, f"{source}: No such file or directory\n"
            )
        knob = self._lookup(self.source_timings, source) or {}
        if knob.get("frames_failure"):
            return test_seam.LegacyCommandOutcome(
                1, "decoded picture timing read failed\n"
            )
        frames = knob.get("presented_frames")
        if frames is None:
            return test_seam.LegacyCommandOutcome(0, "")
        lines = []
        for pts in frames:
            lines.append(
                f"frame|pts={int(pts)}|best_effort_timestamp={int(pts)}\n"
            )
        return test_seam.LegacyCommandOutcome(0, "".join(lines))

    @staticmethod
    def _asks_for_the_header(command):
        """True for the header read: one input, no output, nothing written."""
        return (
            "-i" in command
            and "-progress" not in command
            and "-y" not in command
            and command[-1] != "-"
        )

    # The box a written command names: ``scale=W:H`` in its picture chain. Every
    # writing command carries exactly one, so the fake can answer the frame a day
    # file or a copy was really written in.
    _SCALE = re.compile(r"scale=(\d+):(\d+)")

    def _written_box(self, command):
        """Return the picture box a writing command's own chain names."""
        matched = self._SCALE.search(" ".join(str(part) for part in command))
        if matched is None:
            return None
        return clip_normalizer.PictureShape(
            int(matched.group(1)), int(matched.group(2))
        )

    # The codec word the fake's header prints. A Clip the recorder wrote is H.264
    # unless a test says otherwise; a file this fake writes answers the codec of
    # the rung its own command named.
    DEFAULT_CODEC = "h264"

    @staticmethod
    def _written_codec(command):
        """Return the codec word a writing command's own encoder names."""
        for argument in command:
            if argument.startswith("hevc"):
                return "hevc"
            if argument.startswith("libx265"):
                return "hevc"
        return "h264"

    @staticmethod
    def _cuts_pieces(command):
        """True for the segmenting cut of a damaged Clip."""
        return "-f" in command and command[command.index("-f") + 1] == "segment"

    def _header(self, command):
        """Answer what the file's own header declares it recorded."""
        source = command[command.index("-i") + 1]
        seconds = self._lookup(self.declared, source)
        if seconds is None:
            facts = self._lookup(self.media, source)
            seconds = facts[1] if facts else None
        if seconds is None:
            return test_seam.LegacyCommandOutcome(
                1, f"{source}: Invalid data found when processing input\n"
            )
        # The tool prints the length as hours, minutes and seconds, so a Clip
        # longer than a minute reads the way the real header does. The stream
        # lines are printed too, because the header is also how a Clip's shapes
        # are seen: a Clip written with no picture stream says so here.
        hours, rest = divmod(seconds, 3600.0)
        minutes, rest = divmod(rest, 60.0)
        stamp = f"{int(hours):02d}:{int(minutes):02d}:{rest:05.2f}"
        streams = ""
        if not self._is_pictureless(source):
            shape = self.shape(None, source)
            codec = self._lookup(self.codecs, source) or self.DEFAULT_CODEC
            streams += (
                f"  Stream #0:0[0x1](und): Video: {codec} (High), yuv420p, "
                f"{shape.width}x{shape.height}, 30 fps\n"
            )
        sound = self.sounds.get(str(source))
        if sound is None or sound != SOUND_ABSENT:
            streams += (
                "  Stream #0:1[0x2](und): Audio: aac, 48000 Hz, stereo, fltp\n"
            )
        return test_seam.LegacyCommandOutcome(
            1,
            f"Input #0, mov, from '{source}':\n"
            f"  Duration: {stamp}, start: 0.000000, bitrate: 100 kb/s\n"
            f"{streams}"
            f"At least one output file must be specified\n",
        )

    def _content_answer(self, command):
        """Answer what the picture shows: its black stretches and its freezes.

        The real tool prints one line per black stretch and one per freeze, and
        nothing at all when the picture is neither black nor still. The answer
        also carries a progress report, which is how the caller knows the decode
        ran at all.
        """
        source = command[command.index("-i") + 1]
        facts = self._lookup(self.media, source)
        if facts is None or self._is_pictureless(source):
            return test_seam.LegacyCommandOutcome(
                1, f"Stream map '0:v:0' matches no streams.\n"
            )
        frames, seconds = facts
        answer = f"frame={frames}\nout_time_us={int(seconds * 1_000_000)}\n"
        black = self._lookup(self.blackness, source)
        if black is not None:
            black_seconds, frozen_from_start = black
            answer += (
                f"black_start:0 black_end:{black_seconds:.6f} "
                f"black_duration:{black_seconds:.6f}\n"
            )
            if frozen_from_start:
                answer += "lavfi.freezedetect.freeze_start: 0\n"
        return test_seam.LegacyCommandOutcome(0, answer)

    def _peak_answer(self, command):
        """Answer the loudest moment of the sound, the way ``volumedetect`` does."""
        source = command[command.index("-i") + 1]
        peak = self._lookup(self.peaks, source)
        if peak is None:
            peak = -20.0
        return test_seam.LegacyCommandOutcome(
            0,
            f"n_samples: 0\n"
            f"mean_volume: {peak:.1f} dB\n"
            f"max_volume: {peak:.1f} dB\n",
        )

    def _rebuild(self, command):
        """Answer one rebuild of the index-rebuild program.

        The script is keyed by the broken Clip's path, because that is what a test
        says something about: "this one rebuilds into ten seconds", "this one runs
        and writes nothing", "this one can no longer be started". The reference the
        program was handed is recorded, so a test can prove which Clip was chosen.
        """
        reference = command[-2]
        broken = command[-1]
        output = command[command.index("-dst") + 1]
        self.rebuild_references.setdefault(str(broken), []).append(str(reference))

        scripted = self.rebuilds.get(str(broken), REBUILD_WRITES_NOTHING)
        if scripted is REBUILD_VANISHES:
            raise OSError("the index rebuild tool vanished")
        if scripted is REBUILD_WRITES_NOTHING:
            return test_seam.LegacyCommandOutcome(1, "no moov atom found")

        frames, seconds = scripted
        Path(output).write_bytes(b"rebuilt picture")
        self.media[str(output)] = (frames, seconds)
        self.converted[str(output)] = frames
        self.shapes[str(output)] = self.shape(None, broken)
        self.rebuild_outputs.append(str(output))
        if str(broken) in self.rebuild_damage:
            self.damaged_clips.add(str(output))
        return test_seam.LegacyCommandOutcome(0, "Info: saving the fixed file")

    def _cut(self, command):
        """Write the pieces the segmenter would write, and teach them to the fake."""
        source = command[command.index("-i") + 1]
        pattern = command[-1]
        plan = self.cut_plan.get(str(source))
        if plan is None:
            plan = self._default_pieces(str(source))
        for index, (frames, seconds) in enumerate(plan):
            piece = pattern % index
            Path(piece).write_bytes(b"piece")
            self.media[piece] = (frames, seconds)
            self.converted[piece] = frames
            # A cut never changes a picture's size: a piece wears its Original's
            # shape, which is what the day's one box has to fit.
            self.shapes[piece] = self.shape(None, source)
            self.codecs[piece] = self._lookup(self.codecs, source) or "h264"
            if index in self.cut_damage.get(str(source), ()):
                self.damaged_clips.add(piece)
            sound = self.cut_sounds.get((str(source), index))
            if sound is None:
                sound = self.cut_sounds_all.get(str(source))
            if sound is not None:
                self.sounds[piece] = sound
        return test_seam.LegacyCommandOutcome(0, "")

    def _default_pieces(self, source):
        """Return the five-second pieces a cut of *source* really produces."""
        facts = self.media.get(source)
        prefix = self.prefixes.get(source)
        if prefix is None:
            prefix = facts[1] if facts else 0.0
        pieces = []
        start = 0.0
        while start < prefix:
            seconds = min(clip_normalizer.PIECE_SECONDS, prefix - start)
            pieces.append((int(round(seconds * clip_normalizer.TARGET_FRAME_RATE)), seconds))
            start += clip_normalizer.PIECE_SECONDS
        return pieces

    def _decode(self, command):
        """Answer a decode, telling the picture's question from the sound's.

        The sound decode is the one carrying ``-vn``; the picture decode is the
        one that asks for frames. They are separate processes on purpose, so the
        fake keeps them separate too. A picture decode carrying the day's own
        ``fps`` filter is the conversion's count, which is a different number
        from the pictures the source holds. A picture decode that skips errors is
        the tolerant read of a damaged Clip, which answers the readable prefix.
        """
        source = command[command.index("-i") + 1]
        if "-vn" in command:
            return self._sound_answer(source)

        if "-err_detect" in command:
            if str(source) in self.tolerant_reads_return_nothing:
                return test_seam.LegacyCommandOutcome(1, "moov atom not found")
            prefix = self._lookup(self.prefixes, source)
            facts = self._lookup(self.media, source)
            if facts is None:
                return test_seam.LegacyCommandOutcome(1, "moov atom not found")
            if prefix is None:
                prefix = facts[1]
            frames = int(round(prefix * clip_normalizer.TARGET_FRAME_RATE))
            return self._picture_answer(frames, prefix)

        facts = self._lookup(self.media, source)
        if facts is None:
            return test_seam.LegacyCommandOutcome(1, "cannot open the input")
        frames, seconds = facts
        stream = ""
        if "-vf" in command:
            frames = self.converted_count(source)
            # The tool prints the file's own stream line at the start of this very
            # decode, which is where the frame checks read the picture's size and
            # codec from.
            shape = self.shape(None, source)
            codec = self._lookup(self.codecs, source) or self.DEFAULT_CODEC
            stream = (
                f"  Stream #0:0[0x1](und): Video: {codec} (High), yuv420p, "
                f"{shape.width}x{shape.height}, 30 fps\n"
            )
        status = 69 if str(source) in self.damaged_clips else 0
        return self._picture_answer(frames, seconds, status, stream)

    @staticmethod
    def _picture_answer(frames, seconds, status=0, stream=""):
        """Return one picture decode's report, in the shape the tool prints."""
        return test_seam.LegacyCommandOutcome(
            status,
            f"{stream}"
            f"frame={frames}\nout_time_us={int(seconds * 1_000_000)}\n"
            f"progress=end\n",
        )

    def _sound_answer(self, source):
        """Return the sound decode's answer for *source*.

        An unrecorded shape answers healthy, which is what a Clip written by the
        ordinary helper is: its sound runs its own length and decodes cleanly.
        A file this fake wrote answers the length its own chain produced.
        """
        if source in self.sounds:
            return_code, microseconds = self.sounds[source]
        elif self._lookup(self.sound_ends, source) is not None:
            return_code = 0
            microseconds = int(self._lookup(self.sound_ends, source) * 1_000_000)
        else:
            facts = self._lookup(self.media, source)
            if facts is None:
                return test_seam.LegacyCommandOutcome(1, "cannot open the input")
            return_code, microseconds = 0, int(facts[1] * 1_000_000)

        if microseconds is None:
            time_line = "out_time_us=N/A\n"
            extra = "" if return_code == 0 else "Output file does not contain any stream\n"
        else:
            time_line = f"out_time_us={microseconds}\n"
            extra = ""
        return test_seam.LegacyCommandOutcome(
            return_code,
            f"{extra}{time_line}"
            f"out_time_ms=N/A\nprogress=end\n",
        )

    @staticmethod
    def _builds_a_black_picture(command):
        """True for the Picture Rescue's black-picture build."""
        text = " ".join(command)
        return (
            "color=c=black" in text
            and command[-1] != "-"
            and command.count("-i") == 2
        )

    def _black_picture(self, command):
        """Answer a black-picture build: its box, its rate and its length."""
        source = next(
            argument
            for argument in command
            if argument.startswith("color=c=black")
        )
        size = source.split("s=")[1].split(":")[0]
        width, height = (int(part) for part in size.split("x"))
        length = float(source.split("d=")[1].split(":")[0])
        frames = int(round(length * clip_normalizer.TARGET_FRAME_RATE))
        output = command[-1]
        Path(output).write_bytes(b"black picture")
        self.media[output] = (frames, length)
        self.converted[output] = frames
        self.sound_ends[output] = length
        self.shapes[output] = clip_normalizer.PictureShape(width, height)
        self.codecs[output] = self._written_codec(command)
        return test_seam.LegacyCommandOutcome(0, "")

    def _sources_of(self, command):
        """Return the inputs a command reads, following a concat list if any.

        A synthetic source (``anullsrc``, ``color``) is not a file and carries no
        picture of its own, so it is dropped here: it can neither be opened nor
        add frames, exactly as a real synthetic stream adds no picture to the
        output.
        """
        inputs = [
            command[position + 1]
            for position, argument in enumerate(command)
            if argument == "-i"
        ]
        inputs = [
            path
            for path in inputs
            if not path.startswith("anullsrc=") and not path.startswith("color=")
        ]
        if not inputs:
            return None
        if "concat" in command:
            return self._listed(inputs[-1])
        return inputs

    def _listed(self, list_path):
        """Return the files named by a concat list."""
        sources = []
        try:
            text = Path(list_path).read_text(encoding="utf-8")
        except OSError:
            return None
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("file '"):
                sources.append(stripped[len("file '"):-1].replace("/", os.sep))
        return sources

    def single_clip_commands(self):
        """Return the commands that close a Clip (everything but the reads).

        Asking a file for its own header, and asking it what its picture shows or
        how loud its sound gets, are reads: they write nothing, so they are told
        apart from the close here.
        """
        return [
            command
            for command in self.commands
            if "-progress" not in command
            and not self._asks_for_the_header(command)
            and not self._asks_for_content(command)
            and not self._asks_for_source(command)
        ]

    @staticmethod
    def _asks_for_content(command):
        """True for the two Empty Clip content probes, which read and write nothing."""
        joined = " ".join(command)
        return "volumedetect" in joined or "blackdetect" in joined

    @staticmethod
    def _asks_for_source(command):
        """True for the two ffprobe source-time reads, which write nothing."""
        return "-show_entries" in command

    def merge_commands(self):
        """Return the commands that write one unit's own copy.

        Every copy is a single-input filter graph in the day's box and format;
        the copies are joined afterwards by the copying join, so a command that
        mentions ``concat`` here is the measured single-input graph, not the old
        multi-input merge.
        """
        return [
            command
            for command in self.commands
            if "-filter_complex" in command
        ]

    def group_join_commands(self):
        """Return the commands that join files with the demuxer list."""
        return [
            command
            for command in self.commands
            if "-f" in command
            and command[command.index("-f") + 1] == "concat"
        ]


class FakeBin:
    """A recycle bin that is really just a folder beside the day."""
    def __init__(self):
        self.recycled = []

    def __call__(self, path: str) -> None:
        self.recycled.append(path)
        if os.path.isdir(path):
            shutil.rmtree(path)
        else:
            os.remove(path)


class FakeDrive:
    """Free space a test can raise or lower at a named moment.

    ``free`` is the number the engine reads; ``reads`` keeps every answer so a
    test can prove how many times the drive was asked. The bin is a real folder
    here, so a test can watch a recycled Original keep its bytes: the engine
    never counts the bin's room as free.
    """

    def __init__(self, free):
        self.free = free
        self.reads = []

    def __call__(self, folder: str) -> int:
        self.reads.append(self.free)
        return self.free


def tool_failing_close_when_full(tool, drive, free_when_full, only_for=None):
    """Wrap the fake tool so its first real write fills the drive and fails.

    The write puts a half-written file on disk, then the drive drops below its
    floor and the tool reports a failure, exactly as a real encoder does when
    the disk it writes to runs out mid-file. Every other command is answered by
    the ordinary fake, so the decode checks and the encoder trial still work.
    ``only_for`` limits the fill to commands writing into that folder, which is
    how a test lets one person finish before the next one hits the full drive.
    """
    original = tool.__call__

    def run(command):
        writing = (
            "-progress" not in command
            and "-show_entries" not in command
            and command[-1] != "-"
        )
        if writing and (only_for is None or os.path.dirname(command[-1]) == only_for):
            Path(command[-1]).write_bytes(b"half written")
            drive.free = free_when_full
            return test_seam.LegacyCommandOutcome(1, "no space left on device")
        return original(command)

    return run


class Settings:
    """One ready answer from the capability probe."""

    ready = True
    identity = "ffmpeg test build"
    encoder = None
    reason = "the recording tool 'ffmpeg' is ready."


def ready_index_check():
    """One ready answer from the index-rebuild startup check.

    The real check starts the bundled program and decodes its output, which is
    exactly what a unit test must not do. A test that cares about the check's own
    answers passes its own, and the tests of the program itself drive the real
    one; every other test only needs the line the report would carry.
    """
    return index_rebuild.ToolCheck(
        ready=True,
        found=True,
        path=index_rebuild.default_tool_path(),
        sentence=index_rebuild.READY_SENTENCE,
    )


def index_check_saying(sentence, *, ready=False, found=True):
    """Return an index-rebuild answer that prints *sentence*."""
    return lambda: index_rebuild.ToolCheck(
        ready=ready,
        found=found,
        path=index_rebuild.default_tool_path(),
        sentence=sentence,
    )


class NotReady:
    """One refusal from the capability probe."""

    ready = False
    identity = ""
    encoder = None
    reason = "the recording tool 'ffmpeg' could not be started."


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------

@pytest.fixture
def day_folder(tmp_path):
    """An empty Day Folder inside its own save folder."""
    folder = tmp_path / DAY_FOLDER_NAME
    folder.mkdir()
    return folder


@pytest.fixture
def tool():
    return FakeRecordingTool()


@pytest.fixture
def bin_folder(tmp_path):
    folder = tmp_path / "recycle-bin"
    folder.mkdir()
    return folder


@pytest.fixture
def clock():
    return FakeClock()


def enroll_recording_root_for(day_folder):
    """Bind the disposable recording root to the test machine authority."""
    from core import recording_exclusion

    if not day_folder:
        return
    root = recording_exclusion.recording_root_for_day_folder(str(day_folder))
    if os.path.isdir(root) and not recording_exclusion.is_recording_root_enrolled(
        root
    ):
        recording_exclusion.enroll_recording_root(root)


def make_engine(
    day_folder,
    tool,
    bin_folder,
    clock,
    *,
    capability=None,
    recycle_problem=None,
    recycle=None,
    free_bytes=10 ** 13,
    free_space=None,
    runner=None,
    max_wait_seconds=60.0,
    wait_poll_seconds=15.0,
    disk_warn_bytes=cleanup_engine.DISK_WARN_BYTES,
    disk_stop_bytes=cleanup_engine.DISK_STOP_BYTES,
    ignore_disk_constraints=False,
    untrunc_path=None,
    index_check=None,
    rebuild_runner=None,
    empty_clips="drop",
    pictureless_day_file="black",
    thin_days="keep-going",
    stray_day_file="adopt",
    leftover_originals="finish",
    merge_leftovers=False,
    requested_encoder=None,
    repair=None,
    hardware_only=False,
):
    """Build the engine with every boundary faked.

    ``growth_check_seconds`` is zero so a test never waits: the fake clock's
    sleep hooks still run, which is what makes a file "grow" during the check.
    ``free_space`` replaces the fixed ``free_bytes`` number when a test needs the
    drive to change between reads, as a mid-run fill does, and ``runner`` wraps
    the fake tool when a test needs a write to fail halfway. ``recycle`` replaces
    the bin that simply moves files when a test needs it to refuse.

    ``index_check`` answers the index-rebuild startup check, and is ready by
    default: the real one starts the bundled program, which no unit test may do.
    ``rebuild_runner`` is the process boundary the rebuild itself goes through, so
    a test scripts it through the same fake tool. ``empty_clips`` is the variant
    switch: ``drop`` (live) leaves a Clip that holds nothing out of the day, and
    ``keep`` rides it into the day file as it always did. ``pictureless_day_file``
    is the switch for a day whose Clips hold no picture at all: ``black`` (live)
    builds a black picture under the real sound, and ``sound-only`` delivers a
    file with sound and no picture. ``thin_days`` is the other one: ``keep-going``
    (live) builds a day that keeps less than half from what was kept, and
    ``refuse-thin`` is the old half-the-span rule. ``stray_day_file`` is the
    variant switch for a day file the note does not name: ``adopt`` (live) proves
    and records it, and ``park-and-rebuild`` moves it aside and builds the day
    again from the Originals. ``leftover_originals`` is the variant switch for the
    Clips a crash left after the record: ``finish`` (live) proves them against the
    day file at the top and recycles them, and ``report-only`` touches nothing.
    """
    enroll_recording_root_for(day_folder)
    reader = free_space if free_space is not None else (lambda folder: free_bytes)
    return DayCleanup(
        str(day_folder),
        tool_path="ffmpeg",
        runner=runner or tool,
        rebuild_runner=rebuild_runner or runner or tool,
        untrunc_path=untrunc_path,
        index_check=index_check or ready_index_check,
        # The fake tool answers the picture's size itself, so a test never starts a
        # real process for its bytes. An explicit shape on a Clip wins over the
        # source's own, which is how a test spells "this Clip is portrait".
        shape_reader=tool.shape,
        capability_probe=lambda: capability or Settings(),
        recycle=(
            recycle
            if recycle is not None
            else (FakeBin() if bin_folder is None else _bin_writer(bin_folder))
        ),
        recycle_probe=lambda: recycle_problem,
        free_space_bytes=reader,
        clock=clock.monotonic,
        sleep=clock.sleep,
        max_wait_seconds=max_wait_seconds,
        wait_poll_seconds=wait_poll_seconds,
        growth_check_seconds=0.0,
        disk_warn_bytes=disk_warn_bytes,
        disk_stop_bytes=disk_stop_bytes,
        ignore_disk_constraints=ignore_disk_constraints,
        empty_clips=empty_clips,
        pictureless_day_file=pictureless_day_file,
        thin_days=thin_days,
        stray_day_file=stray_day_file,
        leftover_originals=leftover_originals,
        merge_leftovers=merge_leftovers,
        requested_encoder=requested_encoder,
        repair=repair,
        hardware_only=hardware_only,
    )


def _bin_writer(bin_folder):
    """Return a recycle callable that moves the file into *bin_folder*."""

    def recycle(path: str) -> None:
        shutil.move(path, os.path.join(str(bin_folder), os.path.basename(path)))

    return recycle


def write_clip(
    folder,
    name,
    tool=None,
    frames=300,
    seconds=10.0,
    content=b"clip bytes",
    converted=None,
):
    """Write a tiny real file and, when asked, teach the fake tool its facts.

    *converted* is the number of pictures the day's own 30-frames-a-second
    conversion makes of this picture. A test states it because the real tool
    measures it; nothing here computes it.
    """
    path = Path(folder) / name
    path.write_bytes(content)
    if tool is not None:
        tool.media[str(path)] = (frames, seconds)
        if converted is not None:
            tool.converted[str(path)] = converted
    return path


def note_lines(day_folder):
    """Return the day note's lines, or an empty list when there is no note."""
    path = Path(day_folder) / DAY_NOTE_NAME
    if not path.is_file():
        return []
    return path.read_text(encoding="utf-8").splitlines()


def summary_payloads(day_folder):
    """Return the machine-readable payload of every SUMMARY line in the note.

    The note's summary is a block now: one ``key=value`` line followed by the
    sentences a human reads. Only the payload lines carry ``=``, so they are the
    ones a test counts when it asks whether the block doubled up.
    """
    return [
        line[len("SUMMARY   "):]
        for line in note_lines(day_folder)
        if line.startswith("SUMMARY") and line.startswith("SUMMARY   day=")
    ]


def summary_block(day_folder):
    """Return the summary sentences the note holds, in note order."""
    return [
        line[len("SUMMARY   "):]
        for line in note_lines(day_folder)
        if line.startswith("SUMMARY   ") and not line.startswith("SUMMARY   day=")
    ]


def joins_the_day(command):
    """True for the copying join that writes the day's own file.

    A long day writes group files first; those joins carry ``group-`` in their
    output name, so only the last join — the one whose output is the day file's
    temporary name — is the day itself.
    """
    return (
        "-f" in command
        and command[command.index("-f") + 1] == "concat"
        and "group-" not in os.path.basename(command[-1])
    )


def snapshot(folder):
    """Return every path and size under *folder*, for "nothing changed" checks."""
    found = {}
    for root, _folders, names in os.walk(str(folder)):
        for name in names:
            path = os.path.join(root, name)
            found[os.path.relpath(path, str(folder))] = os.path.getsize(path)
    return found


def only_reads(commands):
    """True when every command in *commands* reads and none of them writes.

    A run that finds nothing left to do may still read a finished day file — the
    Picture line names the frame and codec the file itself reports — but a read
    never carries the overwrite flag, so "no command here writes" is the honest
    form of "this run changed nothing".
    """
    return all("-y" not in command for command in commands)


# The three broken sound shapes, as the real tool's own sound-decode answer.
# Each was measured; the comment says which message the pair stands for.
#
# The decode succeeds and prints no time at all: a track recorded empty, and a
# Clip cut off before its sound arrived, both read exactly like this.
SOUND_EMPTY = (0, None)
# The map matches no stream at all, so the option parser refuses before any
# decoding happens. A Clip with no sound stream is still mergeable.
SOUND_ABSENT = (-22, None)
# The bytes are garbage: the decode runs most of the way and prints a plausible
# length, then fails. This is the shape padding kills the whole merge with.
SOUND_CORRUPT = (69, 5_080_000)
# The bytes are garbage and the tool gives up before any time comes out. The
# report looks exactly like an empty track; only the failing status says the
# difference, which is what makes the status the deciding fact.
SOUND_CORRUPT_AT_ONCE = (69, None)

# One sound (AAC) frame at 48 kHz: 1024 samples, 21.333 ms. A group join ends its
# sound on the encoder's own boundary, one frame past the last picture, which is
# the tail the measured day file carried.
SOUND_FRAME_SECONDS = 0.021333


def write_silent_clip(folder, name, tool=None, frames=150, seconds=5.0, converted=None):
    """Write a Clip whose picture is fine and whose sound produced nothing.

    This is the exact A_Life shape: the file declares a sound track, and behind
    that label there is no sound at all.
    """
    path = write_clip(
        folder,
        name,
        tool,
        frames=frames,
        seconds=seconds,
        converted=converted,
    )
    if tool is not None:
        tool.sounds[str(path)] = SOUND_EMPTY
    return path


# ---------------------------------------------------------------------------
# Clip names
# ---------------------------------------------------------------------------

class TestClipNames:
    """The two shapes the engine must read, and the day-file shape it writes."""

    def test_a_new_shape_names_the_person_the_day_and_the_clock(self):
        name = parse_clip_name("Alif_Naim_20260105_231500.mp4")
        assert name.person == "Alif_Naim"
        assert name.date == DAY
        assert name.time == datetime.time(23, 15, 0)

    def test_an_old_two_digit_year_is_expanded(self):
        name = parse_clip_name("Alif_260105_231500.mp4")
        assert name.date == DAY

    def test_a_top_level_clip_has_no_person(self):
        name = parse_clip_name("20260105_231500.mp4")
        assert name.person == ""

    def test_a_name_that_fits_neither_shape_is_not_a_clip(self):
        assert parse_clip_name("notes.txt") is None
        assert parse_clip_name("Alif_20260105.mp4") is None
        assert parse_clip_name("Alif_20261305_231500.mp4") is None

    def test_the_reading_of_a_name_is_the_one_the_one_off_move_also_uses(self):
        # One reader, not two: the cleanup and the move must never disagree
        # about which files are Clips.
        from core import clip_names

        assert cleanup_engine.parse_clip_name is clip_names.read_clip_name

    def test_a_name_containing_an_underscore_keeps_all_of_it(self):
        assert parse_clip_name("a_b_c_20260105_231500.mp4").person == "a_b_c"

    def test_the_day_file_keeps_the_clock_of_its_own_clip(self):
        clip = parse_clip_name("Alif_260105_231500.mp4")
        assert day_file_name("Alif", clip) == "Alif_20260105_231500.mp4"

    def test_the_day_folder_date_is_read_from_the_name(self):
        assert recording_day_from_folder_name("Clips-20260105") == DAY
        assert recording_day_from_folder_name("20260105") == DAY
        assert recording_day_from_folder_name("Clips-20260231") is None
        assert recording_day_from_folder_name("Clips") is None

    def test_a_progress_report_gives_the_frame_count_and_length(self):
        facts = parse_decoded_facts(
            "frame=10\nout_time_us=1000000\nframe=300\nout_time_us=10000000\n"
        )
        assert facts.frame_count == 300
        assert facts.seconds == 10.0

    def test_a_progress_report_without_frames_is_no_answer(self):
        assert parse_decoded_facts("progress=end\n") is None


# ---------------------------------------------------------------------------
# The day note
# ---------------------------------------------------------------------------

class TestDayNote:
    """The note's line shape, its resume rule, and its refusal to guess."""

    def test_each_record_is_one_line_in_the_shared_shape(self, tmp_path):
        note = DayNote(str(tmp_path / DAY_NOTE_NAME))
        note.append(NoteRecord(cleanup_engine.NOTE_FIXED, "Alif/x.mp4", "single-clip"))
        note.append(NoteRecord(cleanup_engine.NOTE_RECYCLED, "Alif/p.mp4"))
        note.append(NoteRecord(cleanup_engine.NOTE_SUMMARY, detail="day=2026-01-05"))
        note.append(NoteRecord(cleanup_engine.NOTE_COMPLETE, detail="2026-01-06T04:00:00"))

        lines = (tmp_path / DAY_NOTE_NAME).read_text(encoding="utf-8").splitlines()
        assert lines[0] == "FIXED     Alif/x.mp4  single-clip"
        assert lines[1] == "RECYCLED  Alif/p.mp4"
        assert lines[2] == "SUMMARY   day=2026-01-05"
        assert lines[3] == "COMPLETE  2026-01-06T04:00:00"

    def test_a_note_without_the_complete_line_is_unfinished(self, tmp_path):
        path = tmp_path / DAY_NOTE_NAME
        path.write_text("FIXED     Alif/x.mp4  single-clip\n", encoding="utf-8")
        assert DayNote.load(str(tmp_path)).complete is False

    def test_a_note_with_the_complete_line_is_finished(self, tmp_path):
        path = tmp_path / DAY_NOTE_NAME
        path.write_text("COMPLETE  2026-01-06T04:00:00\n", encoding="utf-8")
        assert DayNote.load(str(tmp_path)).complete is True

    def test_a_hand_edited_note_is_refused_not_guessed(self, tmp_path):
        path = tmp_path / DAY_NOTE_NAME
        path.write_text("what is this line\n", encoding="utf-8")
        with pytest.raises(NoteError):
            DayNote.load(str(tmp_path))

    def test_a_handled_file_is_remembered_with_its_exact_case(self, tmp_path):
        note = DayNote(str(tmp_path / DAY_NOTE_NAME))
        note.append(NoteRecord(cleanup_engine.NOTE_FIXED, "Alif/X.mp4"))
        assert "Alif/X.mp4" in note.handled_paths()
        assert "alif/x.mp4" not in note.handled_paths()

    def test_a_handled_file_normalizes_separators_without_folding_case(self, tmp_path):
        note = DayNote(str(tmp_path / DAY_NOTE_NAME))
        note.append(NoteRecord(cleanup_engine.NOTE_FIXED, "Alif\\X.mp4"))
        assert "Alif/X.mp4" in note.handled_paths()
        assert "alif/X.mp4" not in note.handled_paths()


# ---------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------

class TestPreflight:
    """Refuse before touching anything, with one message naming the setting."""

    def test_a_missing_recording_tool_stops_the_run_and_changes_nothing(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_20260105_100000.mp4", tool)
        before = snapshot(day_folder)

        engine = make_engine(day_folder, tool, bin_folder, clock, capability=NotReady())
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        assert snapshot(day_folder) == before
        assert note_lines(day_folder) == []
        assert "STREAMS_FFMPEG_PATH" in result.messages[0]
        assert any("recording tool" in message for message in result.messages)

    def test_a_missing_recycle_helper_stops_the_run_and_names_it(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_20260105_100000.mp4", tool)
        before = snapshot(day_folder)

        engine = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            recycle_problem=(
                "the recycle helper 'send2trash' cannot be loaded (not installed)."
            ),
        )
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        assert snapshot(day_folder) == before
        assert any("send2trash" in message for message in result.messages)

    def test_a_day_folder_that_refuses_a_probe_file_stops_the_run(
        self, day_folder, tool, bin_folder, clock
    ):
        # A folder where the probe name is already taken by a directory cannot
        # accept the probe file, which is this test's stand-in for a folder the
        # account may not write into.
        (day_folder / cleanup_engine.WRITE_PROBE_NAME).mkdir()

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        assert any("does not accept creating, renaming" in m for m in result.messages)

    def test_the_capability_of_the_tool_is_probed_not_its_version(
        self, day_folder, tool, bin_folder, clock
    ):
        asked = []

        def probe():
            asked.append(True)
            return Settings()

        enroll_recording_root_for(day_folder)

        engine = DayCleanup(

            str(day_folder),
            runner=tool,
            shape_reader=tool.shape,
            capability_probe=probe,
            index_check=ready_index_check,
            recycle=_bin_writer(bin_folder),
            recycle_probe=lambda: None,
            free_space_bytes=lambda folder: 10 ** 13,
            clock=clock.monotonic,
            sleep=clock.sleep,
            growth_check_seconds=0.0,
        )
        assert engine.check_readiness().ready is True
        assert asked == [True]

    def test_the_check_reports_readiness_without_changing_anything(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_20260105_100000.mp4", tool)
        before = snapshot(day_folder)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        readiness = engine.check_readiness()

        assert readiness.ready is True
        assert len(readiness.lines) == 4
        assert any(line.startswith("Index rebuild tool:") for line in readiness.lines)
        assert snapshot(day_folder) == before
        assert tool.commands == []
        assert note_lines(day_folder) == []

    def test_the_check_says_so_when_no_folder_was_given(
        self, tool, bin_folder, clock
    ):
        engine = DayCleanup(
            None,
            runner=tool,
            shape_reader=tool.shape,
            capability_probe=lambda: Settings(),
            index_check=ready_index_check,
            recycle=_bin_writer(bin_folder),
            recycle_probe=lambda: None,
            clock=clock.monotonic,
            sleep=clock.sleep,
            growth_check_seconds=0.0,
        )
        readiness = engine.check_readiness()

        assert readiness.ready is True
        assert any("not checked" in line for line in readiness.lines)

    def test_the_three_index_rebuild_lines_land_word_for_word(
        self, day_folder, tool, bin_folder, clock
    ):
        # The ready line, the not-found line (which names the path and the
        # setting) and the cannot-rebuild line are the whole readiness answer for
        # this rung, so each one is checked as a literal string.
        ready = make_engine(
            day_folder, tool, bin_folder, clock, index_check=ready_index_check
        )
        assert (
            "Index rebuild tool: ready. It rebuilt a test Clip from its test "
            "reference."
        ) in ready.check_readiness().lines

        missing = index_rebuild.NOT_FOUND_SENTENCE.format(
            path=r"C:\nowhere\untrunc.exe"
        )
        not_found = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            index_check=index_check_saying(missing, found=False),
        )
        readiness = not_found.check_readiness()
        assert readiness.ready is False
        assert missing in readiness.lines
        assert readiness.problem == (
            "the index rebuild tool is not ready (see the line above); nothing "
            "was changed"
        )

        cannot = index_rebuild.CANNOT_REBUILD_SENTENCE
        broken = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            index_check=index_check_saying(cannot),
        )
        readiness = broken.check_readiness()
        assert readiness.ready is False
        assert cannot in readiness.lines

    def test_a_failed_index_check_refuses_the_run_and_changes_nothing(
        self, day_folder, tool, bin_folder, clock
    ):
        # A broken installation must keep everything: nothing created, renamed,
        # recycled or marked, so one rerun after the fix is all it takes.
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_230000.mp4", tool)
        before = snapshot(day_folder)
        cannot = index_rebuild.CANNOT_REBUILD_SENTENCE

        engine = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            index_check=index_check_saying(cannot),
        )
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        assert snapshot(day_folder) == before
        assert note_lines(day_folder) == []
        assert cannot in result.messages
        assert result.reason == (
            "the index rebuild tool is not ready (see the line above); nothing "
            "was changed"
        )
        # The check runs before the write probe, so nothing was written in the
        # folder and no Clip was even read.
        assert not any(
            name.startswith(cleanup_engine.WRITE_PROBE_NAME)
            for name in os.listdir(day_folder)
        )
        assert tool.commands == []

        # The fix is one rerun: the same folder cleans normally afterwards, and
        # the finished day file sits at the top of its Day Folder.
        fixed = make_engine(day_folder, tool, bin_folder, clock)
        assert fixed.run().exit_code == EXIT_COMPLETE
        assert (day_folder / "Alif_20260105_230000.mp4").is_file()

    def test_a_setting_naming_a_full_path_is_used_as_given(
        self, tool, bin_folder, clock
    ):
        engine = DayCleanup(
            None,
            runner=tool,
            capability_probe=lambda: Settings(),
            index_check=ready_index_check,
            untrunc_path=r"D:\tools\untrunc\untrunc.exe",
            recycle=_bin_writer(bin_folder),
            recycle_probe=lambda: None,
            clock=clock.monotonic,
            sleep=clock.sleep,
            growth_check_seconds=0.0,
        )

    def test_the_index_check_runs_on_every_readiness_check_and_every_run(
        self, day_folder, tool, bin_folder, clock
    ):
        # Not once per installation: antivirus removing a video-parsing program is
        # a real event, so the check is asked again on every look at the machine.
        asked = []

        def answer():
            asked.append(True)
            return ready_index_check()

        engine = make_engine(
            day_folder, tool, bin_folder, clock, index_check=answer
        )
        engine.check_readiness()
        engine.check_readiness()
        assert len(asked) == 2

        engine.run()
        assert len(asked) == 3

    def test_an_absent_or_empty_setting_means_the_bundled_program(
        self, tool, bin_folder, clock
    ):
        for value in (None, "", "   "):
            engine = DayCleanup(
                None,
                runner=tool,
                capability_probe=lambda: Settings(),
                index_check=ready_index_check,
                untrunc_path=value,
                recycle=_bin_writer(bin_folder),
                recycle_probe=lambda: None,
                clock=clock.monotonic,
                sleep=clock.sleep,
                growth_check_seconds=0.0,
            )
            assert engine._untrunc_path == index_rebuild.default_tool_path()


# ---------------------------------------------------------------------------
# Still-growing files
# ---------------------------------------------------------------------------

class TestStillGrowing:
    """A growing file is never touched, and a recording person is waited for."""

    def test_a_growing_file_anywhere_but_a_person_folder_is_refused(
        self, day_folder, tool, bin_folder, clock
    ):
        growing = write_clip(day_folder, "20260105_100000.mp4", tool)
        clock.on_sleep.append(lambda: growing.write_bytes(growing.read_bytes() + b"x"))

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        assert any("still growing" in message for message in result.messages)
        assert note_lines(day_folder) == []
        # The record itself was never read, renamed, or removed.
        assert growing.is_file()
        assert tool.commands == []

    def test_a_person_who_is_still_recording_is_waited_for_then_handled(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        growing = write_clip(person, "Alif_260105_100000.mp4", tool)

        # The file grows during the first sleep, then settles: the person closes
        # the Clip and the cleanup carries on inside its own process.
        def grow_once():
            if not grow_once.done:
                grow_once.done = True
                growing.write_bytes(growing.read_bytes() + b"x")

        grow_once.done = False
        clock.on_sleep.append(grow_once)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        assert not growing.exists()
        assert (day_folder / "Alif_20260105_100000.mp4").is_file()
        assert not person.exists()

    def test_the_wait_is_bounded_and_leaves_the_day_unfinished(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        growing = write_clip(person, "Alif_260105_100000.mp4", tool)
        clock.on_sleep.append(lambda: growing.write_bytes(growing.read_bytes() + b"x"))

        engine = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            max_wait_seconds=60.0,
            wait_poll_seconds=15.0,
        )
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        # The bounded wait's own words are the person's reason, which the summary
        # block names once; the messages no longer repeat it.
        assert any(
            "still recording after 60 seconds" in line
            for line in result.summary.unfinished
        )
        assert "Day complete:   NO" in result.ending_line()
        # The run states why in the note, and nothing else changed: the Clip is
        # exactly where it was and no day file was written.
        lines = note_lines(day_folder)
        assert any(line.startswith("SUMMARY") and "complete=no" in line for line in lines)
        assert any("still recording after 60 seconds" in line for line in lines)
        assert not any(line.startswith("COMPLETE") for line in lines)
        assert growing.exists()
        # Four polls of fifteen seconds is the wait this run was given.
        assert clock.now == 60.0


# ---------------------------------------------------------------------------
# The single-Clip day
# ---------------------------------------------------------------------------

class TestSingleClipDay:
    """One Clip closes, gets the sound treatment, and keeps the day-file name."""

    def test_a_one_clip_day_ends_with_the_day_file_name(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_231500.mp4", tool)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        assert not source.exists()
        # The finished day file sits at the top of its Day Folder, and the folder
        # it was built in is in the bin.
        final = day_folder / "Alif_20260105_231500.mp4"
        assert final.is_file()
        assert not person.exists()
        assert result.summary.fixed == 1
        assert result.summary.recycled == 1
        assert result.summary.complete is True

    def test_a_clip_that_already_carries_the_day_file_name_is_still_replaced(
        self, day_folder, tool, bin_folder, clock
    ):
        # The recorder now writes four-digit years, so an Original can already
        # carry the day-file name. The Original is in the Person Folder and the
        # day file belongs at the top, so the two never collide: the Original
        # must still reach the recycle bin and the fixed copy must take its
        # place at the top.
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_20260105_231500.mp4", tool)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        assert (bin_folder / source.name).read_bytes() == b"clip bytes"
        final = day_folder / "Alif_20260105_231500.mp4"
        assert final.is_file()
        assert final.read_bytes() == b"fixed copy"

    def test_a_completed_day_stamps_its_complete_line_from_the_injected_clock(
        self, day_folder, tool, bin_folder
    ):
        # The COMPLETE line's timestamp is the one place a run records "when".
        # It comes from the injected wall clock, so a test never depends on the
        # machine's real time and the boundary stays where the module says it is.
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)
        frozen = datetime.datetime(2026, 1, 6, 4, 0, 0)
        engine = make_engine(day_folder, tool, bin_folder, FakeClock())
        engine._wall_clock = lambda: frozen

        engine.run()

        complete = [
            line for line in note_lines(day_folder) if line.startswith("COMPLETE")
        ]
        assert complete == ["COMPLETE  " + frozen.isoformat(timespec="seconds")]

    def test_the_picture_is_copied_and_only_the_sound_is_treated(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        engine.run()

        closing = tool.single_clip_commands()
        assert len(closing) == 1
        command = closing[0]
        assert command[command.index("-c:v") + 1] == "copy"
        assert "-af" in command
        # A healthy Clip keeps its own sound, which is padded up to the picture's
        # own length and cut there.
        assert command[command.index("-af") + 1] == (
            clip_normalizer.AUDIO_NORMALIZER
            + ",aresample=async=1"
            ",apad=whole_dur=10.000000,atrim=end=10.000000,"
            "asetpts=STARTPTS+N/SR/TB"
        )

    def test_the_output_is_written_under_a_temporary_name_and_verified(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        engine.run()

        closing = tool.single_clip_commands()[0]
        output = closing[-1]
        assert os.path.basename(output).startswith(TEMP_PREFIX)
        # The check reads the Original's picture, its count through the day's own
        # conversion, its sound once, and its presentation offsets once (four
        # commands), then the Fixed Copy twice: once under its temporary name
        # before the move and once at the top under the day file's real name. Each
        # of those reads the copy's picture, its conversion, its sound and its
        # presentation offsets, because the day's own sound rule is judged on the
        # file itself. Three source-time probes answer the day's accounting, one
        # peak read answers "does this Clip's sound hold anything at all?", and one
        # header read of the finished day file answers the Picture line.
        assert len(tool.commands) == 18

    def test_a_fixed_copy_that_loses_frames_keeps_the_original(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_231500.mp4", tool, frames=300)
        original_call = tool.__call__

        # Copy the facts wrongly after writing, as a broken join would. The
        # conversion follows the file it is asked about, so it loses the pictures
        # too: one file cannot hold 250 pictures and convert them into 300.
        def lose_frames(command):
            outcome = original_call(command)
            if (
                "-progress" not in command
                and "-show_entries" not in command
                and outcome.return_code == 0
            ):
                tool.media[command[-1]] = (250, 10.0)
                tool.converted[command[-1]] = 250
            return outcome

        enroll_recording_root_for(day_folder)

        engine = DayCleanup(

            str(day_folder),
            runner=lose_frames,
            shape_reader=tool.shape,
            capability_probe=lambda: Settings(),
            index_check=ready_index_check,
            recycle=_bin_writer(bin_folder),
            recycle_probe=lambda: None,
            free_space_bytes=lambda folder: 10 ** 13,
            clock=clock.monotonic,
            sleep=clock.sleep,
            growth_check_seconds=0.0,
        )
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        assert source.is_file()
        assert note_lines(day_folder)[0].startswith("UNREADABLE")
        # A copied picture is compared exactly, and the sentence says "frames":
        # the copy holds the Original's own pictures, so a difference is real.
        assert "the fixed copy has 250 frames where the Original has 300" in (
            note_lines(day_folder)[0]
        )
        assert not list(person.glob(TEMP_PREFIX + "*"))

    def test_a_fixed_copy_whose_picture_runs_longer_than_the_original_is_refused(
        self, day_folder, tool, bin_folder, clock
    ):
        # The copy's picture time is compared at the check's own band, 0.1
        # seconds, not at whatever allowance the step used to keep by hand: half
        # a second is a different picture, not the container's own rounding.
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_231500.mp4", tool)
        original_call = tool.__call__

        def stretch_the_copy(command):
            outcome = original_call(command)
            if "-c:v" in command and command[command.index("-c:v") + 1] == "copy":
                tool.media[command[-1]] = (300, 10.5)
                tool.sound_ends[command[-1]] = 10.5
            return outcome

        result = make_engine(
            day_folder, tool, bin_folder, clock, runner=stretch_the_copy
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert source.is_file()
        assert (
            "the fixed copy is 10.50 seconds long where the Original is 10.00"
            in result.summary.unfinished[0]
        )

    def test_a_fixed_copy_whose_sound_ends_before_its_pictures_is_refused(
        self, day_folder, tool, bin_folder, clock
    ):
        # F4: a file's sound never ends before its pictures. The old hand-rolled
        # comparison never looked at the sound at all, so this day used to pass.
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_231500.mp4", tool)
        original_call = tool.__call__

        def cut_the_sound_early(command):
            outcome = original_call(command)
            if "-c:v" in command and command[command.index("-c:v") + 1] == "copy":
                tool.sound_ends[command[-1]] = 9.9
            return outcome

        result = make_engine(
            day_folder, tool, bin_folder, clock, runner=cut_the_sound_early
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert source.is_file()
        assert "the fixed copy's sound does not end with its pictures" in (
            result.summary.unfinished[0]
        )
        assert "100.0 ms before its pictures do" in result.summary.unfinished[0]

    def test_a_day_whose_own_numbers_do_not_add_up_is_refused(
        self, day_folder, tool, bin_folder, clock
    ):
        # D7: a Clip whose own header declares eight and a half seconds while its
        # picture really runs ten does not add up, and no part of the day's
        # arithmetic may paper over the gap.
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        tool.declared[str(source)] = 8.5
        before = snapshot(day_folder)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        assert source.is_file()
        assert "the day file's own numbers do not add up" in (
            result.summary.unfinished[0]
        )
        assert "against the day's 8.50" in result.summary.unfinished[0]
        # Nothing but the note changed: no day file, no mark, every Original kept.
        assert set(snapshot(day_folder)) - set(before) == {DAY_NOTE_NAME}

    def test_a_failed_close_removes_only_the_half_written_output(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_231500.mp4", tool)

        def failing_close(command):
            if "-progress" not in command and "-show_entries" not in command:
                return test_seam.LegacyCommandOutcome(1, "encoder failed")
            return tool(command)

        enroll_recording_root_for(day_folder)

        engine = DayCleanup(

            str(day_folder),
            runner=failing_close,
            shape_reader=tool.shape,
            capability_probe=lambda: Settings(),
            index_check=ready_index_check,
            recycle=lambda path: (_ for _ in ()).throw(AssertionError("recycled")),
            recycle_probe=lambda: None,
            free_space_bytes=lambda folder: 10 ** 13,
            clock=clock.monotonic,
            sleep=clock.sleep,
            growth_check_seconds=0.0,
        )
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        assert source.is_file()
        assert not list(person.glob(TEMP_PREFIX + "*"))

    def test_a_person_with_several_clips_ends_with_one_merged_file(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        first = write_clip(person, "Alif_260105_230000.mp4", tool)
        second = write_clip(person, "Alif_260105_233000.mp4", tool)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        assert not first.exists() and not second.exists()
        # One Merged Clip for the day, at the top of its Day Folder, with the
        # folder it was built in now empty and in the bin.
        assert sorted(path.name for path in day_folder.glob("Alif_2026*.mp4")) == [
            "Alif_20260105_230000.mp4"
        ]
        assert not person.exists()
        assert result.summary.merged == 1
        assert result.summary.recycled == 2
        lines = note_lines(day_folder)
        assert any(line.startswith("MERGED") for line in lines)
        assert not any(line.startswith("RECYCLED  Alif/Alif_20260105") for line in lines)

    def test_a_clip_that_is_not_a_clip_name_is_left_alone(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        stray = person / "a note from me.txt"
        stray.write_text("hello", encoding="utf-8")

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        assert stray.is_file()
        assert any(line.startswith("UNREADABLE") for line in note_lines(day_folder))


# ---------------------------------------------------------------------------
# Repeat safety
# ---------------------------------------------------------------------------

class TestRepeatSafety:
    """A resumed folder continues where it stopped; a listed file is skipped."""

    def test_a_finished_day_is_not_cleaned_again(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        first = make_engine(day_folder, tool, bin_folder, clock).run()
        assert first.exit_code == EXIT_COMPLETE
        before = snapshot(day_folder)
        commands_before = len(tool.commands)

        second = make_engine(day_folder, tool, bin_folder, clock).run()

        assert second.exit_code == EXIT_COMPLETE
        assert snapshot(day_folder) == before
        # A finished day is read and nothing else: the only tool run a later pass
        # may make is the header read the Picture line needs, never a write.
        new_commands = tool.commands[commands_before:]
        assert all("-y" not in command for command in new_commands), new_commands

    def test_a_folder_without_the_complete_line_is_resumed_not_restarted(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        # The first run's own end state, minus the day-complete line: the day
        # file is there, the Original is gone, and the note says so.
        day_file = person / "Alif_20260105_231500.mp4"
        day_file.write_bytes(b"already fixed")
        tool.media[str(day_file)] = (300, 10.0)
        (day_folder / DAY_NOTE_NAME).write_text(
            "FIXED     Alif/Alif_20260105_231500.mp4  single-clip\n"
            "RECYCLED  Alif/Alif_260105_231500.mp4\n",
            encoding="utf-8",
        )
        person.joinpath("Alif_20260105_231500.mp4").rename(day_file) if False else None

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        # The older in-folder finished day file is moved to the top and the
        # emptied folder leaves; only the Picture line's header read may run.
        assert (day_folder / "Alif_20260105_231500.mp4").is_file()
        assert not person.exists()
        assert only_reads(tool.commands)
        lines = note_lines(day_folder)
        assert lines[-1].startswith("COMPLETE")
        assert sum(1 for line in lines if line.startswith("FIXED")) == 1

    def test_a_file_already_listed_is_skipped(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_20260105_231500.mp4", tool)
        (day_folder / DAY_NOTE_NAME).write_text(
            "FIXED     Alif/Alif_20260105_231500.mp4  single-clip\n"
            "RECYCLED  Alif/Alif_260105_231500.mp4\n"
            "COMPLETE  2026-01-06T04:00:00\n",
            encoding="utf-8",
        )

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        # The one Clip on disk is listed, so nothing is fixed a second time; the
        # older in-folder finished day file moves to the top and the folder goes.
        assert result.exit_code == EXIT_COMPLETE
        assert (day_folder / "Alif_20260105_231500.mp4").is_file()
        assert not person.exists()
        assert only_reads(tool.commands)
        assert sum(
            1 for line in note_lines(day_folder) if line.startswith("FIXED")
        ) == 1

    def test_a_late_clip_reopens_the_day_and_adds_one_more_file(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        # The earlier run finished the 22:59 Clip; a late 23:30 Clip closed
        # after the day was marked complete.
        write_clip(person, "Alif_260105_233000.mp4", tool)
        (day_folder / DAY_NOTE_NAME).write_text(
            "FIXED     Alif/Alif_20260105_225900.mp4  single-clip\n"
            "RECYCLED  Alif/Alif_260105_225900.mp4\n"
            "SUMMARY   day=2026-01-05 people=1 fixed=1 merged=0 recycled=1 skipped=0 screen-clips=0\n"
            "COMPLETE  2026-01-06T04:00:00\n",
            encoding="utf-8",
        )

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        assert len(tool.single_clip_commands()) == 1
        assert (day_folder / "Alif_20260105_233000.mp4").is_file()
        lines = note_lines(day_folder)
        assert sum(1 for line in lines if line.startswith("COMPLETE")) == 1
        assert lines[-1].startswith("COMPLETE")
        # The reopened day replaces the old summary block; one payload line
        # remains, and the block never doubles up.
        payloads = summary_payloads(day_folder)
        assert len(payloads) == 1
        assert "fixed=2" in payloads[0]

    def test_a_failed_fix_is_not_a_done_mark_so_a_later_run_retries_it(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_231500.mp4", tool)

        def failing_close(command):
            if "-progress" not in command and "-show_entries" not in command:
                return test_seam.LegacyCommandOutcome(1, "encoder failed")
            return tool(command)

        enroll_recording_root_for(day_folder)

        failing = DayCleanup(

            str(day_folder),
            runner=failing_close,
            shape_reader=tool.shape,
            capability_probe=lambda: Settings(),
            index_check=ready_index_check,
            recycle=_bin_writer(bin_folder),
            recycle_probe=lambda: None,
            free_space_bytes=lambda folder: 10 ** 13,
            clock=clock.monotonic,
            sleep=clock.sleep,
            growth_check_seconds=0.0,
        )
        assert failing.run().exit_code == EXIT_STOPPED
        assert source.is_file()

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE
        assert (day_folder / "Alif_20260105_231500.mp4").is_file()
        assert sum(
            1 for line in note_lines(day_folder) if line.startswith("UNREADABLE")
        ) == 1

    def test_a_leftover_scratch_from_a_dead_run_is_swept(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)
        leftover = person / (TEMP_PREFIX + "old.mp4")
        leftover.write_bytes(b"half written")
        old = time.time() - 7200
        os.utime(str(leftover), (old, old))

        engine = make_engine(day_folder, tool, bin_folder, clock)
        engine.run()

        assert not leftover.exists()

    def test_a_fresh_temporary_file_is_not_swept(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)
        fresh = person / (TEMP_PREFIX + "other-run.mp4")
        fresh.write_bytes(b"another run is writing this")

        engine = make_engine(day_folder, tool, bin_folder, clock)
        engine.run()

        assert fresh.is_file()


    def test_a_merged_person_marks_every_original_recycled_and_the_file_merged(
        self, day_folder, tool, bin_folder, clock
    ):
        # Every Original is a done mark, so a second run has nothing to pick up;
        # the Merged Clip is also a done mark, so it is never an input again.
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_230000.mp4", tool)
        write_clip(person, "Alif_260105_233000.mp4", tool)

        make_engine(day_folder, tool, bin_folder, clock).run()

        note = cleanup_engine.DayNote.load(str(day_folder))
        handled = note.handled_paths()
        assert "Alif/Alif_260105_230000.mp4" in handled
        assert "Alif/Alif_260105_233000.mp4" in handled
        # The day file's own record names the file where it sits: at the top, so
        # no folder is in front of it.
        assert "Alif_20260105_230000.mp4" in handled
        assert note.count(cleanup_engine.NOTE_MERGED) == 1
        assert note.count(cleanup_engine.NOTE_RECYCLED) == 2
        assert note.count(cleanup_engine.NOTE_SKIPPED) == 0


    def test_a_refused_run_leaves_a_finished_note_finished(
        self, day_folder, tool, bin_folder, clock
    ):
        # A growing screen Clip at the top level makes the run refuse before any
        # work, even though a person's Clip is waiting. A finished note must
        # survive that refusal word for word.
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_233000.mp4", tool)
        growing = write_clip(day_folder, "20260105_234000.mp4", tool)
        (day_folder / DAY_NOTE_NAME).write_text(
            "FIXED     Alif/Alif_20260105_225900.mp4  single-clip\n"
            "COMPLETE  2026-01-06T04:00:00\n",
            encoding="utf-8",
        )
        before = note_lines(day_folder)
        clock.on_sleep.append(
            lambda: growing.write_bytes(growing.read_bytes() + b"x")
        )

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        assert note_lines(day_folder) == before


# ---------------------------------------------------------------------------
# Screen Clips and the summary
# ---------------------------------------------------------------------------

class TestScreenClipsAndSummary:
    """Top-level Clips are counted once and never touched."""

    def test_screen_clips_get_one_count_line_and_are_left_alone(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)
        screen = write_clip(day_folder, "20260105_230000.mp4", tool)
        nameless = write_clip(day_folder, "260105_231000.mp4", tool)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        assert screen.is_file() and nameless.is_file()
        assert result.summary.screen_clips == 2
        assert not any(
            "-i" in command and str(screen) == command[command.index("-i") + 1]
            for command in tool.commands
        )

    def test_the_note_and_its_summary_are_never_counted_as_clips(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.summary.screen_clips == 0
        payloads = summary_payloads(day_folder)
        assert len(payloads) == 1
        assert "screen-clips=0" in payloads[0]

    def test_an_existing_note_is_not_counted_as_a_screen_clip(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)
        screen = write_clip(day_folder, "20260105_230000.mp4", tool)
        (day_folder / DAY_NOTE_NAME).write_text(
            "UNREADABLE  something.mp4 not a Clip\n", encoding="utf-8"
        )

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        # One real screen Clip at the top level; the note is not another.
        assert result.summary.screen_clips == 1
        assert screen.is_file()

    def test_no_process_is_scanned_for(self):
        # The recording guard is the note plus two size reads; a process scan is
        # deliberately absent, so this module must not reach for one.
        source = Path(cleanup_engine.__file__).read_text(encoding="utf-8")
        for word in ("psutil", "tasklist", "WMIC", "process_iter"):
            assert word not in source

    def test_the_summary_names_the_day_and_counts_what_happened(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        payload = result.summary.payload()
        assert "day=2026-01-05" in payload
        assert "people=1" in payload
        assert "fixed=1" in payload
        assert "recycled=1" in payload
        assert "screen-clips=0" in payload

    def test_the_person_folder_is_gone_and_the_day_file_is_at_the_top(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        engine.run()

        # The day file leaves the folder, and the folder leaves the day.
        assert not person.exists()
        assert sorted(path.name for path in day_folder.glob("Alif_*.mp4")) == [
            "Alif_20260105_231500.mp4"
        ]

    def test_an_empty_person_folder_is_recycled(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        assert not person.exists()
        assert (Path(bin_folder) / "Alif").is_dir()
        assert "Folders recycled: 1" in "\n".join(summary_block(day_folder))


# ---------------------------------------------------------------------------
# Reading the sound as well as the picture
# ---------------------------------------------------------------------------

class TestSoundFacts:
    """The readiness check records whether a Clip's sound can be kept."""

    def test_a_clip_with_sound_is_usable_and_needs_no_fill(self):
        reading = cleanup_engine.SoundReading(decodes=True, seconds=5.08)
        assert reading.usable is True
        assert reading.broken is False
        assert reading.needs_silence is False

    def test_a_track_that_decodes_to_nothing_needs_silence(self):
        reading = cleanup_engine.SoundReading(decodes=True, seconds=0.0)
        assert reading.usable is False
        assert reading.broken is False
        assert reading.needs_silence is True

    def test_a_clip_with_no_sound_stream_at_all_needs_silence(self):
        # The real tool refuses the option parser here (status -22) and prints
        # no time, which is the same "nothing came out" answer.
        reading = cleanup_engine.SoundReading(
            decodes=False, seconds=0.0, absent_stream=True
        )
        assert reading.usable is False
        assert reading.broken is False
        assert reading.needs_silence is True

    def test_garbage_sound_is_broken_not_a_fill_case(self):
        # The decode printed a plausible length and then failed. This is the
        # shape padding kills the whole merge with, so it must never be filled.
        reading = cleanup_engine.SoundReading(decodes=False, seconds=5.08)
        assert reading.usable is False
        assert reading.broken is True
        assert reading.needs_silence is False

    def test_garbage_that_fails_at_zero_seconds_is_broken_too(self):
        # No time came out, but the decode still failed over bytes that exist.
        # Only a missing stream may be filled, so this must be reported.
        reading = cleanup_engine.SoundReading(decodes=False, seconds=0.0)
        assert reading.usable is False
        assert reading.broken is True
        assert reading.needs_silence is False

    def test_the_no_such_stream_refusal_is_read_as_the_missing_stream_shape(self):
        # The sound command's optional map makes this the one refusal that means
        # "there was never anything here", and it is the only -22 that is filled.
        reading = cleanup_engine.parse_sound_reading("out_time_us=N/A\n", -22)
        assert reading.absent_stream is True
        assert reading.needs_silence is True
        assert reading.broken is False

    def test_the_sound_decode_report_is_read_from_its_time_line(self):
        report = "bitrate=N/A\nout_time_us=5080000\nout_time=N/A\nprogress=end\n"
        assert cleanup_engine.parse_sound_reading(report, 0) == (
            cleanup_engine.SoundReading(decodes=True, seconds=5.08)
        )

    def test_a_report_with_no_numeric_time_is_zero_seconds(self):
        report = "out_time_us=N/A\nout_time_ms=N/A\nprogress=end\n"
        assert cleanup_engine.parse_sound_reading(report, 0) == (
            cleanup_engine.SoundReading(decodes=True, seconds=0.0)
        )

    def test_the_sound_decode_is_its_own_process_on_the_first_sound_stream(self):
        command = cleanup_engine.build_sound_facts_command("ffmpeg", "a.mp4")
        assert "-vn" in command
        assert "0:a:0?" in command
        # The picture is never mapped, so its frames cannot answer for the sound.
        assert "0:v:0" not in command
        assert "-progress" in command
        assert command[-1] == "-"

    def test_the_picture_decode_still_asks_only_for_the_picture(self):
        command = cleanup_engine.build_decoded_facts_command("ffmpeg", "a.mp4")
        assert "0:v:0" in command
        assert "0:a:0" not in command

    def test_a_clip_with_sound_records_that_its_sound_is_usable(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        facts = engine._clip_facts(str(person / "Alif_260105_230000.mp4"))

        assert facts.frame_count == 300
        assert facts.has_usable_sound is True
        assert facts.sound_decode_failed is False
        assert facts.sound_needs_fill is False

    def test_a_clip_with_empty_sound_records_that_it_needs_a_fill(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_silent_clip(person, "Alif_260105_230000.mp4", tool)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        facts = engine._clip_facts(str(source))

        assert facts.frame_count == 150
        assert facts.has_usable_sound is False
        assert facts.sound_decode_failed is False
        assert facts.sound_needs_fill is True

    def test_a_clip_with_corrupt_sound_records_a_failed_decode(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_230000.mp4", tool)
        tool.sounds[str(source)] = SOUND_CORRUPT

        engine = make_engine(day_folder, tool, bin_folder, clock)
        facts = engine._clip_facts(str(source))

        assert facts.has_usable_sound is False
        assert facts.sound_decode_failed is True
        # A corrupt sound is reported, never filled.
        assert facts.sound_needs_fill is False

    def test_garbage_that_dies_before_any_time_is_still_broken(
        self, day_folder, tool, bin_folder, clock
    ):
        # Corrupt bytes that fail at once print no time, which is the same report
        # an empty track prints. Only the no-such-stream refusal means "nothing
        # was recorded"; every other failed decode is damaged sound, and padding
        # it was measured to kill the whole merge.
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_230000.mp4", tool)
        tool.sounds[str(source)] = SOUND_CORRUPT_AT_ONCE

        engine = make_engine(day_folder, tool, bin_folder, clock)
        facts = engine._clip_facts(str(source))

        assert facts.sound_decode_failed is True
        assert facts.sound_needs_fill is False

    def test_the_picture_count_is_the_days_own_conversion_never_the_sources_own(self):
        # A 25 fps Clip of 10.2 seconds holds 255 pictures and becomes 306 when
        # the day's own conversion writes it. Only the second number may enter
        # the claim, because that is what the day file really holds.
        facts = cleanup_engine.DecodedFacts(
            frame_count=255, seconds=10.2, converted_frames=306
        )

        assert facts.picture_count == 306
        assert facts.picture_length == 10.2
        assert facts.sound_facts().picture_seconds == 10.2

    def test_a_copied_picture_keeps_the_clips_own_length(self):
        # A copied picture is not re-timed, so its sound is matched to the length
        # its own decode reported, never to its count over 30.
        facts = cleanup_engine.DecodedFacts(
            frame_count=255, seconds=10.24, converted_frames=307
        )

        assert facts.picture_length == 307 / 30
        assert facts.copied_sound_facts().picture_seconds == 10.24

    def test_a_clip_whose_conversion_was_not_measured_counts_its_own_pictures(self):
        facts = cleanup_engine.DecodedFacts(frame_count=300, seconds=10.0)

        assert facts.picture_count == 300
        assert facts.sound_facts().picture_seconds == 10.0
        assert not facts.converted_count_proved
        assert facts.count_basis == cleanup_checks.COUNT_BASIS_NATIVE

    def test_a_measured_conversion_is_marked_as_a_proved_count_basis(self):
        facts = cleanup_engine.DecodedFacts(
            frame_count=255, seconds=10.2, converted_frames=306
        )

        assert facts.converted_count_proved
        assert facts.count_basis == cleanup_checks.COUNT_BASIS_CONVERTED
        assert facts.picture_count == 306

    def test_a_fallback_native_measurement_never_becomes_a_conversion_fact(self):
        measured = cleanup_checks.UnitMeasurement(
            pictures=196,
            recording_seconds=196 / 30,
            own_pictures=196,
            count_basis=cleanup_checks.COUNT_BASIS_NATIVE,
        )

        facts = cleanup_engine.DecodedFacts(
            frame_count=measured.native_pictures,
            seconds=measured.recording_seconds,
            converted_frames=measured.converted_pictures,
        )

        assert facts.frame_count == 196
        assert facts.converted_frames is None
        assert not facts.converted_count_proved

    def test_the_picture_count_is_asked_through_the_day_files_own_conversion(self):
        command = cleanup_engine.build_converted_count_command("ffmpeg", "a.mp4")

        assert command[command.index("-map") + 1] == "0:v:0"
        assert command[command.index("-vf") + 1] == (
            f"fps={clip_normalizer.TARGET_FRAME_RATE}"
        )
        # The picture alone is counted; the sound has its own decode.
        assert "0:a:0" not in command
        assert command[-1] == "-"

    def test_a_25_fps_clip_is_counted_through_the_conversion(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person,
            "Alif_260105_230000.mp4",
            tool,
            frames=255,
            seconds=10.2,
            converted=306,
        )

        engine = make_engine(day_folder, tool, bin_folder, clock)
        facts = engine._clip_facts(str(source))

        # Both numbers are kept, and each answers its own question: the file
        # holds 255 pictures, and the day it becomes holds 306.
        assert facts.frame_count == 255
        assert facts.picture_count == 306
        assert facts.picture_length == 10.2


# ---------------------------------------------------------------------------
# A portrait day stays portrait
# ---------------------------------------------------------------------------

class TestPortraitDays:
    """One Day Box per person, from the survey, and the pictures follow it.

    Orientation is decided from the shapes surveyed before anything is written:
    all portrait gives the portrait box, all wide gives the wide one, and a
    mixture gives the square. A day of one format is stretched to fill its box; a
    square day is fitted at its true proportions with black bars.
    """

    def test_a_portrait_clip_that_is_not_the_box_is_rebuilt_into_it(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_231500.mp4", tool)
        # A 3:4 picture is portrait, but it is not the portrait Day Box.
        tool.shapes[str(source)] = clip_normalizer.PictureShape(960, 1280)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        closing = [
            command for command in tool.commands
            if "-filter_complex" in command and "0:v" in " ".join(command)
        ]
        assert closing, "a picture that is not the box must be rebuilt, not copied"
        graph = closing[-1][closing[-1].index("-filter_complex") + 1]
        assert "scale=720:1280" in graph
        assert "pad=720:1280" not in graph, "a day of one format is stretched"

    def test_a_portrait_clip_that_is_exactly_the_box_is_copied_untouched(
        self, day_folder, tool, bin_folder, clock
    ):
        # The free quality win: 720x1280 on a portrait day is the box already, so
        # it is copied whole and keeps the recorder's own H.264.
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_231500.mp4", tool)
        tool.shapes[str(source)] = clip_normalizer.PORTRAIT

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        closing = [
            command for command in tool.commands
            if "-filter_complex" in command and "0:v" in " ".join(command)
        ]
        assert not closing, "an exact-match picture must be copied, not rebuilt"
        assert any(
            "-c:v" in command and command[command.index("-c:v") + 1] == "copy"
            for command in tool.commands
        )

    def test_a_wide_clip_that_is_exactly_the_box_is_copied_untouched(
        self, day_folder, tool, bin_folder, clock
    ):
        # The wide path is the one that already worked. A shape reading must not
        # make it re-encode anything.
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_231500.mp4", tool)
        tool.shapes[str(source)] = clip_normalizer.LANDSCAPE

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert any("copy" in command for command in tool.commands)

    def test_a_day_of_portrait_clips_merges_into_one_portrait_file(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        first = write_clip(person, "Alif_260105_230000.mp4", tool)
        second = write_clip(person, "Alif_260105_233000.mp4", tool)
        tool.shapes[str(first)] = clip_normalizer.PORTRAIT
        tool.shapes[str(second)] = clip_normalizer.PORTRAIT

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        copies = tool.merge_commands()
        assert len(copies) == 2
        for copy in copies:
            graph = copy[copy.index("-filter_complex") + 1]
            assert "scale=720:1280" in graph
            assert "scale=1280:720" not in graph

    def test_a_mixed_day_is_written_square_with_bars(
        self, day_folder, tool, bin_folder, clock
    ):
        # One person's day is one file, so one box. A day that mixes portrait and
        # wide takes the square, which is the only box that never crushes either
        # orientation, and every picture is fitted inside it at its true
        # proportions with black bars.
        person = day_folder / "Alif"
        person.mkdir()
        first = write_clip(person, "Alif_260105_230000.mp4", tool)
        second = write_clip(person, "Alif_260105_233000.mp4", tool)
        tool.shapes[str(first)] = clip_normalizer.PORTRAIT
        tool.shapes[str(second)] = clip_normalizer.LANDSCAPE

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        copies = tool.merge_commands()
        assert len(copies) == 2
        for copy in copies:
            graph = copy[copy.index("-filter_complex") + 1]
            assert "scale=1280:1280:force_original_aspect_ratio=decrease" in graph
            assert "pad=1280:1280" in graph

    def test_a_rebuilt_portrait_copy_is_checked_against_the_conversions_count(
        self, day_folder, tool, bin_folder, clock
    ):
        # A 25 fps portrait Clip of ten seconds holds 250 pictures and is written
        # as 300 through the day's conversion, so its rebuilt copy is compared
        # with 300: comparing it with the source's own 250 would refuse a good day.
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person,
            "Alif_260105_231500.mp4",
            tool,
            frames=250,
            seconds=10.0,
            converted=300,
        )
        tool.shapes[str(source)] = clip_normalizer.PictureShape(960, 1280)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason

    def test_a_rebuilt_portrait_copy_that_loses_pictures_is_refused(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person,
            "Alif_260105_231500.mp4",
            tool,
            frames=250,
            seconds=10.0,
            converted=300,
        )
        tool.shapes[str(source)] = clip_normalizer.PictureShape(960, 1280)
        original = tool.__call__

        def lose_pictures(command):
            outcome = original(command)
            if "-filter_complex" in command and outcome.return_code == 0:
                tool.media[command[-1]] = (290, 290 / 30)
                tool.converted[command[-1]] = 290
            return outcome

        result = make_engine(
            day_folder, tool, bin_folder, clock, runner=lose_pictures
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert (
            "the fixed copy has 290 pictures where the Original becomes 300 at 30 "
            "frames a second" in result.summary.unfinished[0]
        )

    def test_a_day_whose_shapes_cannot_be_read_finishes_in_the_square_box(
        self, day_folder, tool, bin_folder, clock
    ):
        # The frames could not be read. That is not a broken day — the pictures
        # decoded — so it is still finished, in the square: an unknown shape
        # widens, because the square is the only box that never crushes either
        # orientation. The day file must measure that box, or D8 refuses it.
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_230000.mp4", tool)
        second = write_clip(person, "Alif_260105_233000.mp4", tool)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        unreadable = {str(source), str(second)}

        def shape_of(tool_path, path):
            # Only the Clips' own frames are unreadable; the files the run writes
            # are measurable, which is the machine the checks must still serve.
            if str(path) in unreadable:
                return None
            return tool.shape(tool_path, path)

        engine._read_shape = shape_of
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert (day_folder / "Alif_20260105_230000.mp4").is_file()
        assert not source.exists() and not second.exists()
        copies = tool.merge_commands()
        assert copies, "the rebuilt pictures must be written"
        for copy in copies:
            graph = copy[copy.index("-filter_complex") + 1]
            assert "scale=1280:1280" in graph
            assert "pad=1280:1280" in graph

    def test_the_shape_reading_asks_for_one_frame_of_the_first_picture(self):
        command = clip_normalizer.build_picture_shape_command("ffmpeg", "clip.mp4")

        assert command[0] == "ffmpeg"
        assert command[command.index("-map") + 1] == "0:v:0"
        assert command[command.index("-frames:v") + 1] == "1"
        assert command[command.index("-vcodec") + 1] == "png"
        assert command[-1] == "-"

    def test_a_png_header_is_read_as_the_pictures_size(self):
        header = (
            b"\x89PNG\r\n\x1a\n"
            + b"\x00\x00\x00\x0dIHDR"
            + (1080).to_bytes(4, "big")
            + (1920).to_bytes(4, "big")
            + b"\x08\x06\x00\x00\x00"
        )
        shape = clip_normalizer.parse_picture_shape(header)
        assert shape == clip_normalizer.PictureShape(1080, 1920)
        assert shape.portrait is True

    def test_an_answer_that_is_not_a_frame_is_not_guessed_at(self):
        assert clip_normalizer.parse_picture_shape(b"") is None
        assert clip_normalizer.parse_picture_shape(b"ffmpeg: bad option\n") is None
        assert clip_normalizer.parse_picture_shape(
            b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
        ) is None


# ---------------------------------------------------------------------------
# Filling silence into a day
# ---------------------------------------------------------------------------

class TestSilenceFill:
    """A Clip with no sound still ends its person's day in one Merged Clip."""

    def test_a_silent_clip_does_not_stop_the_merge(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0)
        silent = write_silent_clip(person, "Alif_260105_233000.mp4", tool)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE
        assert not silent.exists()
        assert (day_folder / "Alif_20260105_230000.mp4").is_file()
        assert not person.exists()
        assert result.summary.merged == 1

    def test_the_merge_splices_in_a_sized_silence_for_the_silent_clip(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0)
        write_silent_clip(
            person, "Alif_260105_233000.mp4", tool, frames=150, seconds=5.0
        )

        make_engine(day_folder, tool, bin_folder, clock).run()

        copies = tool.merge_commands()
        assert len(copies) == 2
        silent_copy = next(
            command for command in copies if "anullsrc" in " ".join(command)
        )
        graph = silent_copy[silent_copy.index("-filter_complex") + 1]
        inputs = [
            silent_copy[position + 1]
            for position, argument in enumerate(silent_copy)
            if argument == "-i"
        ]
        # The silent Clip's own sound is never read; a fresh silent source sized
        # to its 150 frames (5 seconds) stands in for it. Sound filtering is
        # isolated from the picture graph so an audio change cannot restart it.
        assert "[0:a]" not in graph
        assert inputs[-1] == "anullsrc=r=48000:cl=stereo:d=5.000000"
        assert "[1:a]" not in graph
        assert silent_copy[silent_copy.index("-map") + 3] == "1:a:0"
        assert silent_copy[silent_copy.index("-af") + 1] == clip_normalizer.AUDIO_NORMALIZER
        # The healthy Clip keeps its own sound, padded up to its own picture and
        # cut there.
        healthy_copy = next(
            command for command in copies if "anullsrc" not in " ".join(command)
        )
        healthy_graph = healthy_copy[healthy_copy.index("-filter_complex") + 1]
        assert "[0:a]" not in healthy_graph
        assert healthy_copy[healthy_copy.index("-af") + 1].endswith(
            ",apad=whole_dur=10.000000,atrim=end=10.000000,"
            "asetpts=STARTPTS+N/SR/TB"
        )

    def test_the_merge_fills_a_25_fps_clip_to_its_real_picture_length(
        self, day_folder, tool, bin_folder, clock
    ):
        # A 25 fps Clip of ten seconds decodes to 250 pictures and becomes 300
        # through the day's conversion, so its silence must be ten seconds, not
        # 8.33. Both Clips are ten seconds of picture and each must get a
        # ten-second pad or fill.
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(
            person,
            "Alif_260105_230000.mp4",
            tool,
            frames=250,
            seconds=10.0,
            converted=300,
        )
        write_silent_clip(
            person,
            "Alif_260105_233000.mp4",
            tool,
            frames=250,
            seconds=10.0,
            converted=300,
        )

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        # The check agrees with the fill: both use the conversion's own count.
        assert result.exit_code == EXIT_COMPLETE
        copies = tool.merge_commands()
        silent_copy = next(
            command for command in copies if "anullsrc" in " ".join(command)
        )
        inputs = [
            silent_copy[position + 1]
            for position, argument in enumerate(silent_copy)
            if argument == "-i"
        ]
        # The silent Clip's fill is ten seconds too, not the source decode's
        # 8.33 seconds.
        assert inputs[-1] == "anullsrc=r=48000:cl=stereo:d=10.000000"
        # The healthy 25 fps Clip keeps its sound, padded up to the ten seconds
        # the picture will really last and cut there.
        healthy_copy = next(
            command for command in copies if "anullsrc" not in " ".join(command)
        )
        healthy_graph = healthy_copy[healthy_copy.index("-filter_complex") + 1]
        assert "[0:a]" not in healthy_graph
        assert healthy_copy[healthy_copy.index("-af") + 1].endswith(
            ",apad=whole_dur=10.000000,atrim=end=10.000000,"
            "asetpts=STARTPTS+N/SR/TB"
        )

    def test_the_note_names_the_silent_clip_and_says_what_was_done(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0)
        write_silent_clip(person, "Alif_260105_233000.mp4", tool)

        make_engine(day_folder, tool, bin_folder, clock).run()

        silence = [
            line for line in note_lines(day_folder) if line.startswith("SILENCE")
        ]
        assert len(silence) == 1
        assert "Alif/Alif_260105_233000.mp4" in silence[0]
        assert cleanup_engine.SILENCE_FILL_NOTE in silence[0]

    def test_a_day_where_every_clip_is_silent_still_finishes(
        self, day_folder, tool, bin_folder, clock
    ):
        # This is the recorded A_Life shape: every Clip handed the sound encoder
        # nothing. Each Clip's silence now supplies frames, so the day completes.
        person = day_folder / "A_Life"
        person.mkdir()
        write_silent_clip(
            person, "A_Life_260105_230000.mp4", tool, frames=300, seconds=10.0
        )
        write_silent_clip(
            person, "A_Life_260105_233000.mp4", tool, frames=300, seconds=10.0
        )

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE
        assert result.summary.merged == 1
        silence = [
            line for line in note_lines(day_folder) if line.startswith("SILENCE")
        ]
        assert len(silence) == 2

    def test_a_healthy_day_names_no_silence_fill_at_all(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_230000.mp4", tool)
        write_clip(person, "Alif_260105_233000.mp4", tool)

        make_engine(day_folder, tool, bin_folder, clock).run()

        assert not any(
            line.startswith("SILENCE") for line in note_lines(day_folder)
        )

    def test_a_corrupt_sound_is_rescued_with_built_silence_not_padded(
        self, day_folder, tool, bin_folder, clock
    ):
        # Padding corrupt sound was measured to kill a whole merge, so the rotten
        # bytes are never read: the Clip is cut, and each piece enters with
        # silence built at its own picture length. The note says so, and the day
        # is built instead of being left.
        person = day_folder / "Alif"
        person.mkdir()
        good = write_clip(person, "Alif_260105_230000.mp4", tool)
        corrupt = write_clip(person, "Alif_260105_233000.mp4", tool)
        tool.sounds[str(corrupt)] = SOUND_CORRUPT
        tool.cut_sounds_all[str(corrupt)] = SOUND_CORRUPT

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert not good.exists() and not corrupt.exists()
        assert tool.merge_commands() != []
        silence = [
            line for line in note_lines(day_folder) if line.startswith("SILENCE")
        ]
        assert any("Alif_260105_233000.mp4" in line for line in silence)
        assert any(cleanup_engine.BUILT_SILENCE_NOTE in line for line in silence)
        # The plain "no sound was recorded" fill is a different fact and is not
        # what happened here.
        assert not any(
            cleanup_engine.SILENCE_FILL_NOTE in line for line in silence
        )

    def test_garbage_that_dies_before_any_time_is_still_damaged_sound(
        self, day_folder, tool, bin_folder, clock
    ):
        # The report looks like an empty track, but the decode failed over bytes
        # that exist. That is damaged sound, not "nothing was recorded", so it is
        # rescued with built silence rather than filled as if it were empty.
        person = day_folder / "Alif"
        person.mkdir()
        good = write_clip(person, "Alif_260105_230000.mp4", tool)
        corrupt = write_clip(person, "Alif_260105_233000.mp4", tool)
        tool.sounds[str(corrupt)] = SOUND_CORRUPT_AT_ONCE
        tool.cut_sounds_all[str(corrupt)] = SOUND_CORRUPT_AT_ONCE

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert not corrupt.exists()
        silence = [
            line for line in note_lines(day_folder) if line.startswith("SILENCE")
        ]
        assert any(cleanup_engine.BUILT_SILENCE_NOTE in line for line in silence)
        assert not any(
            cleanup_engine.SILENCE_FILL_NOTE in line for line in silence
        )

    def test_a_clip_with_no_sound_stream_at_all_is_still_filled(
        self, day_folder, tool, bin_folder, clock
    ):
        # The refusal for a missing stream is the one failed decode that really
        # means "nothing was ever recorded", so it stays a fill case.
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0)
        absent = write_clip(person, "Alif_260105_233000.mp4", tool)
        tool.sounds[str(absent)] = SOUND_ABSENT

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE
        assert result.summary.merged == 1
        silence = [
            line for line in note_lines(day_folder) if line.startswith("SILENCE")
        ]
        assert len(silence) == 1
        assert "Alif_260105_233000.mp4" in silence[0]

    def test_a_clip_that_will_not_open_is_dropped_whole_not_filled(
        self, day_folder, tool, bin_folder, clock
    ):
        # No sound stream at all is a fill case; no picture at all is the one
        # disease nothing can be read from, so the Clip is dropped whole, left
        # exactly where it lies, and named in the note.
        person = day_folder / "Alif"
        person.mkdir()
        broken = write_clip(person, "Alif_260105_233000.mp4", tool)
        del tool.media[str(broken)]
        write_clip(person, "Alif_260105_230000.mp4", tool)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert broken.is_file()
        assert not any(
            line.startswith("SILENCE") for line in note_lines(day_folder)
        )
        assert any(
            line.startswith("LOST") and "Alif_260105_233000.mp4" in line
            for line in note_lines(day_folder)
        )


class TestSilenceFillOnAOneClipDay:
    """A single-Clip day fills its missing sound the same way."""

    def test_a_silent_one_clip_day_ends_with_a_complete_file(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_silent_clip(person, "Alif_260105_231500.mp4", tool)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE
        assert not source.exists()
        assert (day_folder / "Alif_20260105_231500.mp4").is_file()
        assert not person.exists()
        assert result.summary.fixed == 1

    def test_the_close_adds_a_sized_silence_and_maps_it(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_silent_clip(
            person, "Alif_260105_231500.mp4", tool, frames=150, seconds=5.0
        )

        make_engine(day_folder, tool, bin_folder, clock).run()

        command = tool.single_clip_commands()[0]
        inputs = [
            command[position + 1]
            for position, argument in enumerate(command)
            if argument == "-i"
        ]
        assert inputs[-1] == "anullsrc=r=48000:cl=stereo:d=5.000000"
        assert command[command.index("-c:v") + 1] == "copy"
        assert "1:a:0" in command
        assert command[command.index("-af") + 1] == clip_normalizer.AUDIO_NORMALIZER

    def test_a_25_fps_clip_is_filled_to_its_real_picture_length(
        self, day_folder, tool, bin_folder, clock
    ):
        # The source decodes to 250 frames but the normalizer writes 300, so the
        # fill must be 10 seconds. Using the source count would cut 1.67 seconds
        # off the sound of a ten-second picture.
        person = day_folder / "Alif"
        person.mkdir()
        write_silent_clip(
            person, "Alif_260105_231500.mp4", tool, frames=250, seconds=10.0
        )

        make_engine(day_folder, tool, bin_folder, clock).run()

        command = tool.single_clip_commands()[0]
        inputs = [
            command[position + 1]
            for position, argument in enumerate(command)
            if argument == "-i"
        ]
        assert inputs[-1] == "anullsrc=r=48000:cl=stereo:d=10.000000"

    def test_the_note_names_the_one_clip_whose_sound_was_filled(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_silent_clip(person, "Alif_260105_231500.mp4", tool)

        make_engine(day_folder, tool, bin_folder, clock).run()

        silence = [
            line for line in note_lines(day_folder) if line.startswith("SILENCE")
        ]
        assert len(silence) == 1
        assert "Alif/Alif_260105_231500.mp4" in silence[0]
        assert cleanup_engine.SILENCE_FILL_NOTE in silence[0]

    def test_a_healthy_one_clip_day_names_no_silence_fill(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        make_engine(day_folder, tool, bin_folder, clock).run()

        assert not any(
            line.startswith("SILENCE") for line in note_lines(day_folder)
        )

    def test_a_corrupt_sound_on_a_one_clip_day_is_healed_with_silence(
        self, day_folder, tool, bin_folder, clock
    ):
        # The one Clip's picture is clean, so its pieces enter with built silence
        # and the person's day is built rather than left unfinished.
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_231500.mp4", tool)
        tool.sounds[str(source)] = SOUND_CORRUPT
        tool.cut_sounds_all[str(source)] = SOUND_CORRUPT

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert not source.exists()
        assert any(
            line.startswith("SILENCE") and "sound would not decode" in line
            for line in note_lines(day_folder)
        )

    def test_a_one_clip_recycle_failure_leads_with_plain_words(
        self, day_folder, tool, bin_folder, clock
    ):
        # A raw exception is not a headline. The day file is finished and at the
        # top — the record was written before anything was recycled — and the
        # Original that would not go is named in plain words, with the exception's
        # own words as the detail, while its folder keeps it.
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_231500.mp4", tool)

        def refuse(path):
            raise OSError("the file is held open by another program")

        result = make_engine(
            day_folder, tool, bin_folder, clock, recycle=refuse
        ).run()

        assert result.exit_code == EXIT_COMPLETE
        assert source.is_file()
        assert (day_folder / "Alif_20260105_231500.mp4").is_file()
        left = [
            line
            for line in summary_block(day_folder)
            if line.startswith("Left behind:")
        ]
        assert any("could not be moved to the recycle bin" in line for line in left)
        assert any("the file is held open by another program" in line for line in left)
        assert not any("Traceback" in line for line in note_lines(day_folder))

    def test_the_silence_line_survives_a_reread_of_the_note(
        self, day_folder, tool, bin_folder, clock
    ):
        # A resumed run re-reads the note and must recognise its own line, so
        # the new kind has to round-trip through the note's parser unchanged.
        person = day_folder / "Alif"
        person.mkdir()
        write_silent_clip(person, "Alif_260105_231500.mp4", tool)

        make_engine(day_folder, tool, bin_folder, clock).run()

        note = DayNote.load(str(day_folder))
        silence = note.records(cleanup_engine.NOTE_SILENCE)
        assert len(silence) == 1
        assert silence[0].path == "Alif/Alif_260105_231500.mp4"
        assert silence[0].detail == cleanup_engine.SILENCE_FILL_NOTE

    def test_a_silence_line_is_a_report_and_not_a_done_mark(self, tmp_path):
        # A silence line names a file that still needs a later run's attention if
        # anything else failed, so it must never count as "this file is done".
        note = DayNote(str(tmp_path / DAY_NOTE_NAME))
        note.append(
            NoteRecord(
                cleanup_engine.NOTE_SILENCE,
                path="Alif/Alif_260105_231500.mp4",
                detail=cleanup_engine.SILENCE_FILL_NOTE,
            )
        )
        assert note.handled_paths() == set()


# ---------------------------------------------------------------------------
# The report: the summary block in the note
# ---------------------------------------------------------------------------

class TestTheSummaryBlock:
    """The note keeps a summary block a human and a script can both read."""

    def test_the_block_carries_every_item_the_ticket_lists(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)
        write_clip(day_folder, "20260105_230000.mp4", tool, frames=300)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()
        assert result.exit_code == EXIT_COMPLETE

        block = " ".join(summary_block(day_folder))
        assert "Day:            2026-01-05" in block
        assert "People:         1" in block
        assert "Files fixed:    1" in block
        assert "Files merged:   0" in block
        assert "Files recycled: 1" in block
        assert "Files skipped:  0" in block
        assert "screen Clips left untouched: 1" in block
        assert "Day complete:   yes" in block
        assert cleanup_engine.ACCEPTED_LIMIT in block

    def test_the_block_starts_with_one_machine_readable_payload_line(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        make_engine(day_folder, tool, bin_folder, clock).run()

        payloads = summary_payloads(day_folder)
        assert len(payloads) == 1
        payload = payloads[0]
        assert "day=2026-01-05" in payload
        assert "people=1" in payload
        assert "fixed=1" in payload
        assert "recycled=1" in payload
        assert "complete=yes" in payload

    def test_the_block_sits_before_the_complete_line_in_the_note(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        make_engine(day_folder, tool, bin_folder, clock).run()

        lines = note_lines(day_folder)
        last_summary = max(
            index for index, line in enumerate(lines) if line.startswith("SUMMARY")
        )
        complete = next(
            index for index, line in enumerate(lines) if line.startswith("COMPLETE")
        )
        assert last_summary < complete

    def test_a_skipped_merge_states_the_reason_in_the_block(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_230000.mp4", tool)
        write_clip(person, "Alif_260105_233000.mp4", tool)

        original = tool.__call__

        def lose_frames(command):
            outcome = original(command)
            if joins_the_day(command) and outcome.return_code == 0:
                tool.media[command[-1]] = (100, 5.0)
                tool.converted[command[-1]] = 100
            return outcome

        engine = make_engine(
            day_folder, tool, bin_folder, clock, runner=lose_frames
        )
        result = engine.run()
        assert result.exit_code == EXIT_STOPPED

        block = " ".join(summary_block(day_folder))
        assert "Files skipped:  1" in block
        # The reason is quoted, not summarised: a human sees what to look at.
        assert "pictures where the Clips it was built from have" in block
        assert "Day complete:   NO" in block

    def test_every_file_left_behind_is_named_with_its_reason(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        stray = person / "a note from me.txt"
        stray.write_text("hello", encoding="utf-8")
        write_clip(person, "Alif_260105_231500.mp4", tool)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        engine.run()

        block = summary_block(day_folder)
        left = [line for line in block if line.startswith("Left behind:")]
        assert any(
            "a note from me.txt" in line and "no Clip shape" in line for line in left
        )

    def test_a_finished_day_leaves_nothing_to_name(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        make_engine(day_folder, tool, bin_folder, clock).run()

        block = summary_block(day_folder)
        assert not any(line.startswith("Left behind:") for line in block)

    def test_a_tight_day_keeps_the_recycle_bin_reminder_in_the_block(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool, content=b"x" * 600)

        drive = FakeDrive(10 ** 13)
        original = tool.__call__

        def drain(command):
            outcome = original(command)
            if (
                "-progress" not in command
                and "-show_entries" not in command
                and command[-1] != "-"
            ):
                drive.free = 5
            return outcome

        engine = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            free_space=drive,
            runner=drain,
            disk_warn_bytes=1_000,
            disk_stop_bytes=100,
        )
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        block = " ".join(summary_block(day_folder))
        assert cleanup_engine.EMPTY_RECYCLE_BIN_REMINDER in block

    def test_a_roomy_day_keeps_no_reminder_in_the_block(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        make_engine(day_folder, tool, bin_folder, clock).run()

        block = " ".join(summary_block(day_folder))
        assert cleanup_engine.EMPTY_RECYCLE_BIN_REMINDER not in block

    def test_the_accepted_limit_is_stated_in_the_block(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        make_engine(day_folder, tool, bin_folder, clock).run()

        block = " ".join(summary_block(day_folder))
        assert "A Clip always ends where the recorder died" in block
        assert "nothing after that moment exists" in block

    def test_a_reopened_day_that_then_stops_keeps_one_honest_block(
        self, day_folder, tool, bin_folder, clock
    ):
        # A completed day, then a late Clip arrives and its close fails. The old
        # block went with the reopen, so the run must leave exactly one block,
        # saying the day is unfinished.
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_233000.mp4", tool)
        (day_folder / DAY_NOTE_NAME).write_text(
            "FIXED     Alif/Alif_20260105_225900.mp4  single-clip\n"
            "RECYCLED  Alif/Alif_260105_225900.mp4\n"
            "SUMMARY   day=2026-01-05 people=1 fixed=1 merged=0 recycled=1 skipped=0 screen-clips=0 complete=yes\n"
            "COMPLETE  2026-01-06T04:00:00\n",
            encoding="utf-8",
        )

        def failing_close(command):
            if "-progress" not in command and "-show_entries" not in command:
                return test_seam.LegacyCommandOutcome(1, "encoder failed")
            return tool(command)

        engine = make_engine(
            day_folder, tool, bin_folder, clock, runner=failing_close
        )
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        payloads = summary_payloads(day_folder)
        assert len(payloads) == 1
        assert "complete=no" in payloads[0]
        assert "fixed=1" in payloads[0]
        assert not any(
            line.startswith("COMPLETE") for line in note_lines(day_folder)
        )

    def test_the_screen_clip_count_is_on_the_blocks_count_line_only(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)
        write_clip(day_folder, "20260105_230000.mp4", tool)
        write_clip(day_folder, "260105_231000.mp4", tool)

        make_engine(day_folder, tool, bin_folder, clock).run()

        block = summary_block(day_folder)
        count_lines = [
            line for line in block if "screen Clips left untouched" in line
        ]
        assert count_lines == ["screen Clips left untouched: 2"]
        # Silence after the count: no per-file screen line anywhere in the note.
        note_text = " ".join(note_lines(day_folder))
        assert "20260105_230000.mp4" not in note_text
        assert "260105_231000.mp4" not in note_text

    def test_a_people_line_splits_finished_from_stopped(
        self, day_folder, tool, bin_folder, clock
    ):
        finished = day_folder / "Alif"
        finished.mkdir()
        write_clip(finished, "Alif_260105_231500.mp4", tool)
        stopped = day_folder / "Bilal"
        stopped.mkdir()
        growing = write_clip(stopped, "Bilal_260105_231500.mp4", tool)
        clock.on_sleep.append(
            lambda: growing.write_bytes(growing.read_bytes() + b"x")
        )

        engine = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            max_wait_seconds=60.0,
        )
        result = engine.run()
        assert result.exit_code == EXIT_STOPPED

        lines = [
            line
            for line in summary_block(day_folder)
            if line.startswith("People:")
        ]
        assert lines and "2 (1 finished, 1 stopped)" in lines[0]


class TestTheDayFolderHoldsNoLog:
    """Nothing but Clips, Person Folders, and the note lands in the Day Folder."""

    def test_a_full_run_adds_no_file_that_is_not_a_clip(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_230000.mp4", tool)
        write_clip(person, "Alif_260105_233000.mp4", tool)
        write_clip(day_folder, "20260105_230000.mp4", tool)
        stray = person / "a note from me.txt"
        stray.write_text("hello", encoding="utf-8")

        before = {
            os.path.relpath(os.path.join(root, name), str(day_folder))
            for root, _folders, names in os.walk(str(day_folder))
            for name in names
        }

        make_engine(day_folder, tool, bin_folder, clock).run()

        allowed = {
            DAY_NOTE_NAME,
            "20260105_230000.mp4",
            "Alif_20260105_230000.mp4",
            os.path.join("Alif", "a note from me.txt"),
        }
        after = {
            os.path.relpath(os.path.join(root, name), str(day_folder))
            for root, _folders, names in os.walk(str(day_folder))
            for name in names
        }
        assert after == allowed
        assert before - after <= {os.path.join("Alif", "Alif_260105_230000.mp4"),
                                  os.path.join("Alif", "Alif_260105_233000.mp4")}

    def test_no_file_the_run_wrote_carries_a_log_suffix(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        make_engine(day_folder, tool, bin_folder, clock).run()

        written = [
            os.path.join(root, name)
            for root, _folders, names in os.walk(str(day_folder))
            for name in names
        ]
        for path in written:
            assert not path.endswith(".log")
        assert (day_folder / DAY_NOTE_NAME).is_file()

    def test_the_start_of_the_day_says_nothing_about_screen_clips_by_name(
        self, day_folder, tool, bin_folder, clock, caplog
    ):
        import logging as logging_module

        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)
        write_clip(day_folder, "20260105_230000.mp4", tool)

        caplog.set_level(logging_module.INFO, logger=cleanup_engine.__name__)
        make_engine(day_folder, tool, bin_folder, clock).run()

        trail = "\n".join(record.getMessage() for record in caplog.records)
        assert "20260105_230000.mp4" not in trail
        assert "screen clips are never touched" in trail.lower()

    def test_the_trail_names_the_person_and_the_step_it_reached(
        self, day_folder, tool, bin_folder, clock, caplog
    ):
        import logging as logging_module

        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        caplog.set_level(logging_module.INFO, logger=cleanup_engine.__name__)
        make_engine(day_folder, tool, bin_folder, clock).run()

        trail = " ".join(record.getMessage() for record in caplog.records)
        assert "Cleaning the Day Folder of 2026-01-05" in trail
        assert "Alif: 1 Clip(s) to handle" in trail


class TestThePassOrFailEnding:
    """The console's last line and the note's line are the same words."""

    def test_a_finished_day_says_the_note_s_word(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.ending_line() == result.summary.complete_line() + "."
        assert "Day complete:   yes" in result.ending_line()

    def test_a_refused_day_says_the_note_s_word_and_its_cause(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool, content=b"x" * 600)

        result = make_engine(
            day_folder, tool, bin_folder, clock, free_bytes=0,
            disk_warn_bytes=1_000, disk_stop_bytes=100,
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert "Day complete:   NO" in result.ending_line()
        assert "not enough room for the whole day" in result.ending_line()
        assert "run the cleanup again" in result.ending_line().lower()


class TestDiskGate:
    """The per-person seam ticket 07 replaces is called before any person's work."""

    def test_the_gate_is_asked_before_a_person_is_touched(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_231500.mp4", tool)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        asked = []
        original = engine.person_disk_gate

        def gate(person_name, clip_paths):
            asked.append(person_name)
            return original(person_name, clip_paths)

        engine.person_disk_gate = gate
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        assert asked == ["Alif"]

    def test_a_gate_that_refuses_stops_before_the_person_is_touched(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_231500.mp4", tool)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        engine.person_disk_gate = lambda person_name, clip_paths: "no room"
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        assert source.is_file()
        assert tool.commands == []
        assert any("no room" in message for message in result.messages)


class TestDiskRule:
    """The rule itself: twice the real bytes, and the recording levels."""

    def test_the_room_needed_is_twice_the_clip_bytes(self):
        rule = cleanup_engine.DiskRule(warn_bytes=10, stop_bytes=2)
        assert rule.room_needed(0) == 0
        assert rule.room_needed(1_000) == 2_000
        assert rule.room_needed(4 * 1024 ** 3) == 8 * 1024 ** 3

    def test_the_floor_is_the_warning_level_when_it_is_the_higher_one(self):
        # Recording wins: the cleanup stops at the warning level, never using
        # the band between it and the stop level.
        rule = cleanup_engine.DiskRule(
            warn_bytes=10 * 1024 ** 3, stop_bytes=2 * 1024 ** 3
        )
        assert rule.floor_bytes() == 10 * 1024 ** 3

    def test_the_stop_level_still_wins_when_a_pairing_puts_it_higher(self):
        # The settings refuse this pairing, but the rule must never let work
        # push free space below the stop level even if the pair is broken.
        rule = cleanup_engine.DiskRule(warn_bytes=100, stop_bytes=1_000)
        assert rule.floor_bytes() == 1_000

    def test_a_gate_needs_both_the_room_and_the_floor_after_it(self):
        gate = cleanup_engine.DiskGate(
            free=2_999, needed=2_000, floor=1_000, clip_bytes=1_000
        )
        assert gate.enough is False

        exact = cleanup_engine.DiskGate(
            free=3_000, needed=2_000, floor=1_000, clip_bytes=1_000
        )
        assert exact.enough is True

    def test_the_voice_names_the_room_needed_the_clips_and_the_room_found(self):
        gate = cleanup_engine.DiskGate(
            free=5 * 1024 ** 3,
            needed=30 * 1024 ** 3,
            floor=10 * 1024 ** 3,
            clip_bytes=15 * 1024 ** 3,
        )
        sentence = gate.voice("Alif's day")
        assert "30.0 GB" in sentence
        assert "15.0 GB" in sentence
        assert "10.0 GB" in sentence
        assert "5.0 GB" in sentence
        assert "Nothing was touched" in sentence

    def test_a_gate_that_ignores_disk_constraints_is_always_enough(self):
        gate = cleanup_engine.DiskGate(
            free=0, needed=10_000, floor=1_000, clip_bytes=5_000, ignore=True
        )
        assert gate.enough is True

    def test_the_defaults_are_the_ten_gigabyte_warning_and_two_gigabyte_stop(self):
        rule = cleanup_engine.disk_rule_from_settings({})
        gib = 1024 ** 3
        assert rule.warn_bytes == 10 * gib
        assert rule.stop_bytes == 2 * gib
        assert rule.floor_bytes() == 10 * gib

    def test_the_levels_come_from_the_recording_settings(self):
        rule = cleanup_engine.disk_rule_from_settings(
            {"STREAMS_DISK_WARN_GB": "25", "STREAMS_DISK_STOP_GB": "5"}
        )
        gib = 1024 ** 3
        assert rule.warn_bytes == 25 * gib
        assert rule.stop_bytes == 5 * gib
        assert rule.floor_bytes() == 25 * gib

    def test_a_broken_pairing_falls_back_to_the_defaults(self):
        rule = cleanup_engine.disk_rule_from_settings(
            {"STREAMS_DISK_WARN_GB": "2", "STREAMS_DISK_STOP_GB": "10"}
        )
        gib = 1024 ** 3
        assert rule.warn_bytes == 10 * gib
        assert rule.stop_bytes == 2 * gib

    def test_the_ignore_switch_comes_from_the_same_environment(self):
        assert cleanup_engine.disk_rule_from_settings({}).ignore is False
        assert (
            cleanup_engine.disk_rule_from_settings(
                {"IGNORE_DISK_CONSTRAINTS": "true"}
            ).ignore
            is True
        )


class TestDiskPressureDuringRun:
    """The cleanup refuses a day it cannot afford and stops when the drive fills."""

    # Small levels keep the arithmetic in a test readable: with a 1000-byte
    # warning level and a 100-byte stop level, a 600-byte Clip needs 1200 for its
    # peak and 2200 free in total.
    LEVELS = dict(disk_warn_bytes=1_000, disk_stop_bytes=100)

    def test_the_gate_needs_twice_the_real_clip_bytes(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person, "Alif_260105_231500.mp4", tool, content=b"x" * 600
        )

        # 2 x 600 Clip bytes plus the 1000-byte warning floor is 2200.
        refused = make_engine(
            day_folder, tool, bin_folder, clock, free_bytes=2_199, **self.LEVELS
        ).run()
        assert refused.exit_code == EXIT_STOPPED
        assert source.is_file()
        assert tool.commands == []

        # One byte more and the same day fits.
        accepted = make_engine(
            day_folder, tool, bin_folder, clock, free_bytes=2_200, **self.LEVELS
        ).run()
        assert accepted.exit_code == EXIT_COMPLETE

    def test_the_real_sizes_are_weighed_not_the_clip_lengths(
        self, day_folder, tool, bin_folder, clock
    ):
        # Two Clips with the same length but very different byte counts: the gate
        # must follow the bytes, because that is what the drive feels.
        person = day_folder / "Alif"
        person.mkdir()
        small = write_clip(
            person,
            "Alif_260105_230000.mp4",
            tool,
            frames=300,
            seconds=10.0,
            content=b"s" * 100,
        )
        large = write_clip(
            person,
            "Alif_260105_233000.mp4",
            tool,
            frames=300,
            seconds=10.0,
            content=b"l" * 900,
        )

        # Peak is twice 1000 bytes; with the warning level that is 3000 free.
        engine = make_engine(
            day_folder, tool, bin_folder, clock, free_bytes=2_999, **self.LEVELS
        )
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        assert small.is_file() and large.is_file()
        assert tool.commands == []

    def test_the_whole_day_is_weighed_before_any_person_is_touched(
        self, day_folder, tool, bin_folder, clock
    ):
        alif = day_folder / "Alif"
        alif.mkdir()
        alif_clip = write_clip(alif, "Alif_260105_230000.mp4", tool)
        bilal = day_folder / "Bilal"
        bilal.mkdir()
        bilal_clip = write_clip(bilal, "Bilal_260105_230000.mp4", tool)

        # Enough for either person alone (2 x 10 + 1000 bytes) and one byte
        # short of both.
        engine = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            free_bytes=2 * 20 + 1_000 - 1,
            **self.LEVELS,
        )
        asked = []
        original = engine.person_disk_gate

        def gate(person_name, clip_paths):
            asked.append(person_name)
            return original(person_name, clip_paths)

        engine.person_disk_gate = gate
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        # The whole day was refused before any person's gate was asked.
        assert asked == []
        assert alif_clip.is_file() and bilal_clip.is_file()
        assert tool.commands == []
        assert any(message.startswith("The day") for message in result.messages)

    def test_ignoring_disk_constraints_lets_a_day_with_no_free_room_finish(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool, content=b"x" * 600)

        result = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            free_bytes=0,
            ignore_disk_constraints=True,
            **self.LEVELS,
        ).run()

        assert result.exit_code == EXIT_COMPLETE
        assert tool.commands

    def test_a_refused_day_changes_nothing_and_stays_unfinished(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool, content=b"x" * 600)
        before = snapshot(day_folder)

        engine = make_engine(
            day_folder, tool, bin_folder, clock, free_bytes=0, **self.LEVELS
        )
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        assert snapshot(day_folder) == before
        assert note_lines(day_folder) == []
        assert result.summary.complete is False
        assert not any(line.startswith("COMPLETE") for line in note_lines(day_folder))

    def test_the_cleanup_stops_at_the_warning_level_not_the_stop_level(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool, content=b"x" * 600)

        # 2 x 600 bytes of Clips, and 2199 bytes free. A 1000-byte warning level
        # refuses it; a 100-byte warning level would accept it, so the refusal
        # comes from recording's life-support band, not from the room alone.
        refused = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            free_bytes=2_199,
            disk_warn_bytes=1_000,
            disk_stop_bytes=100,
        ).run()
        assert refused.exit_code == EXIT_STOPPED
        assert tool.commands == []

        accepted = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            free_bytes=2_199,
            disk_warn_bytes=100,
            disk_stop_bytes=10,
        ).run()
        assert accepted.exit_code == EXIT_COMPLETE

    def test_the_run_never_pushes_free_space_below_the_stop_level(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool, content=b"x" * 600)

        # A broken pairing puts the stop level above the warning level; the run
        # must still refuse rather than cross the stop level.
        refused = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            free_bytes=2_199,
            disk_warn_bytes=100,
            disk_stop_bytes=1_000,
        ).run()
        assert refused.exit_code == EXIT_STOPPED
        assert tool.commands == []

        accepted = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            free_bytes=2_199,
            disk_warn_bytes=100,
            disk_stop_bytes=10,
        ).run()
        assert accepted.exit_code == EXIT_COMPLETE

    def test_space_that_fits_exactly_still_lets_the_day_finish(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool, content=b"x" * 600)

        engine = make_engine(
            day_folder, tool, bin_folder, clock, free_bytes=2_200, **self.LEVELS
        )
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        assert (day_folder / "Alif_20260105_231500.mp4").is_file()
        assert result.summary.reminder == ""

    def test_a_mid_run_fill_removes_only_the_half_written_output(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_231500.mp4", tool)

        drive = FakeDrive(10 ** 13)
        engine = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            free_space=drive,
            runner=tool_failing_close_when_full(tool, drive, free_when_full=5),
            **self.LEVELS,
        )
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        # The Original is kept; only the run's own half-written output is gone.
        assert source.is_file()
        assert not list(person.glob(TEMP_PREFIX + "*"))
        assert not (day_folder / "Alif_20260105_231500.mp4").exists()
        # The report names the person and the step it died at, in plain words:
        # the drive, not a raw status, is what a human reads first. The person's
        # own reason travels in the summary's unfinished line, printed once.
        unfinished = " ".join(result.summary.unfinished)
        assert "Alif" in unfinished
        assert "closing the Clip failed" in unfinished
        assert "the drive ran out of room while writing" in unfinished
        joined = " ".join(result.messages)
        assert "disk filled while finishing Alif's day" in joined

    def test_a_mid_run_fill_during_a_merge_keeps_every_original(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        first = write_clip(person, "Alif_260105_230000.mp4", tool)
        second = write_clip(person, "Alif_260105_233000.mp4", tool)

        drive = FakeDrive(10 ** 13)
        engine = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            free_space=drive,
            runner=tool_failing_close_when_full(tool, drive, free_when_full=5),
            **self.LEVELS,
        )
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        # Both Originals survive; only the half-written merge is gone.
        assert first.is_file() and second.is_file()
        assert not list(person.glob(TEMP_PREFIX + "*"))
        assert not any(
            line.startswith("RECYCLED") for line in note_lines(day_folder)
        )
        assert any("disk filled" in message for message in result.messages)

    def test_the_people_finished_before_the_fill_stay_finished(
        self, day_folder, tool, bin_folder, clock
    ):
        alif = day_folder / "Alif"
        alif.mkdir()
        alif_clip = write_clip(alif, "Alif_260105_231500.mp4", tool)
        bilal = day_folder / "Bilal"
        bilal.mkdir()
        bilal_clip = write_clip(bilal, "Bilal_260105_231500.mp4", tool)

        drive = FakeDrive(10 ** 13)
        engine = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            free_space=drive,
            runner=tool_failing_close_when_full(
                tool, drive, free_when_full=5, only_for=str(bilal)
            ),
            **self.LEVELS,
        )
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        # Alif's day really is done: the day file is there and the Original is
        # in the bin, not deleted.
        assert (day_folder / "Alif_20260105_231500.mp4").is_file()
        assert (bin_folder / alif_clip.name).is_file()
        note = note_lines(day_folder)
        assert any(line.startswith("FIXED") and "Alif_20260105" in line for line in note)
        assert any(line.startswith("RECYCLED") and "Alif/" in line for line in note)
        # Bilal was not touched and no half-written piece was left behind.
        assert bilal_clip.is_file()
        assert not list(bilal.glob(TEMP_PREFIX + "*"))
        assert not any(line.startswith("COMPLETE") for line in note)

    def test_each_person_is_rechecked_after_earlier_people_took_room(
        self, day_folder, tool, bin_folder, clock
    ):
        # The whole day fits at the start, and Alif fits. Alif's finished day
        # then takes room, so Bilal's own gate — not the whole-day one — is what
        # refuses him. Alif stays finished; Bilal stays untouched.
        alif = day_folder / "Alif"
        alif.mkdir()
        alif_clip = write_clip(
            alif, "Alif_260105_231500.mp4", tool, content=b"a" * 100
        )
        bilal = day_folder / "Bilal"
        bilal.mkdir()
        bilal_clip = write_clip(
            bilal, "Bilal_260105_231500.mp4", tool, content=b"b" * 400
        )

        # Start at exactly the whole day's need: 2 x 500 Clip bytes + 1000.
        drive = FakeDrive(2_000)
        original = tool.__call__

        def alif_eats_room(command):
            outcome = original(command)
            if (
                "-progress" not in command
                and "-show_entries" not in command
                and command[-1] != "-"
            ):
                drive.free = 1_700
            return outcome

        engine = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            free_space=drive,
            runner=alif_eats_room,
            **self.LEVELS,
        )
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        assert (day_folder / "Alif_20260105_231500.mp4").is_file()
        assert (bin_folder / alif_clip.name).is_file()
        assert bilal_clip.is_file()
        assert not list(bilal.glob(TEMP_PREFIX + "*"))
        assert any("Bilal's day" in message for message in result.messages)

    def test_a_drive_that_slides_below_the_floor_stops_before_the_next_person(
        self, day_folder, tool, bin_folder, clock
    ):
        # Alif's step writes more than the gate budgeted for: at the end of the
        # step the drive sits below the floor, even though Alif's own day passed
        # its check. The run stops; Bilal is never touched.
        alif = day_folder / "Alif"
        alif.mkdir()
        alif_clip = write_clip(alif, "Alif_260105_231500.mp4", tool)
        bilal = day_folder / "Bilal"
        bilal.mkdir()
        bilal_clip = write_clip(bilal, "Bilal_260105_231500.mp4", tool)

        drive = FakeDrive(10 ** 13)
        original = tool.__call__

        def drain(command):
            outcome = original(command)
            if (
                "-progress" not in command
                and "-show_entries" not in command
                and command[-1] != "-"
            ):
                drive.free = 5
            return outcome

        engine = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            free_space=drive,
            runner=drain,
            **self.LEVELS,
        )
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        # Alif stays finished, Bilal stays untouched, nothing is half-written.
        assert (day_folder / "Alif_20260105_231500.mp4").is_file()
        assert (bin_folder / alif_clip.name).is_file()
        assert bilal_clip.is_file()
        assert not list(bilal.glob(TEMP_PREFIX + "*"))
        assert any("disk filled" in message for message in result.messages)

    def test_the_summary_carries_the_empty_the_recycle_bin_reminder_when_tight(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool, content=b"x" * 600)

        engine = make_engine(
            day_folder, tool, bin_folder, clock, free_bytes=0, **self.LEVELS
        )
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        assert result.summary.reminder == cleanup_engine.EMPTY_RECYCLE_BIN_REMINDER
        assert "recycle bin" in result.summary.payload()

    def test_a_mid_run_fill_also_carries_the_reminder_in_the_summary(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        drive = FakeDrive(10 ** 13)
        engine = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            free_space=drive,
            runner=tool_failing_close_when_full(tool, drive, free_when_full=5),
            **self.LEVELS,
        )
        result = engine.run()

        assert result.summary.reminder == cleanup_engine.EMPTY_RECYCLE_BIN_REMINDER

    def test_a_roomy_run_carries_no_reminder_and_never_empties_the_bin(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_231500.mp4", tool)
        size = source.stat().st_size

        drive = FakeDrive(10 ** 13)
        engine = make_engine(day_folder, tool, bin_folder, clock, free_space=drive)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        assert result.summary.reminder == ""
        # The recycled Original still takes its bytes in the bin. The drive is
        # only ever read, never credited with the space recycling would return
        # if the bin were emptied.
        recycled = bin_folder / source.name
        assert recycled.is_file()
        assert recycled.stat().st_size == size
        assert drive.reads == [10 ** 13] * len(drive.reads)

    def test_a_tight_but_finished_day_keeps_the_reminder_in_the_note(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        drive = FakeDrive(10 ** 13)
        original = tool.__call__

        def drain(command):
            outcome = original(command)
            if (
                "-progress" not in command
                and "-show_entries" not in command
                and command[-1] != "-"
            ):
                drive.free = 5
            return outcome

        engine = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            free_space=drive,
            runner=drain,
            **self.LEVELS,
        )
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        assert result.summary.reminder == cleanup_engine.EMPTY_RECYCLE_BIN_REMINDER
        payloads = summary_payloads(day_folder)
        assert len(payloads) == 1
        assert "recycle bin" in payloads[0]
        assert any("recycle bin" in line for line in summary_block(day_folder))
        assert any(line.startswith("COMPLETE") for line in note_lines(day_folder))

    def test_the_cleanup_has_no_way_to_empty_the_recycle_bin(self):
        # The cleanup is never a space-maker. Anything that empties the bin, or
        # deletes a folder outright, would let a run destroy a record without a
        # human saying so. None of it may exist in this module.
        source = Path(cleanup_engine.__file__).read_text(encoding="utf-8")
        for word in (
            "SHEmptyRecycleBin",
            "empty_recycle",
            "winshell",
            "shutil.rmtree",
            "send2trash_empty",
        ):
            assert word not in source

    def test_a_person_partly_done_is_weighed_only_by_the_clips_still_pending(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        # The note says the first Clip is done; only the late Clip needs room.
        write_clip(
            person,
            "Alif_260105_233000.mp4",
            tool,
            content=b"x" * 600,
        )
        (person / "Alif_20260105_225900.mp4").write_bytes(b"already fixed")
        (day_folder / DAY_NOTE_NAME).write_text(
            "FIXED     Alif/Alif_20260105_225900.mp4  single-clip\n"
            "RECYCLED  Alif/Alif_260105_225900.mp4\n",
            encoding="utf-8",
        )

        # Room for the pending 600 bytes twice plus the floor, and no more.
        engine = make_engine(
            day_folder, tool, bin_folder, clock, free_bytes=2_200, **self.LEVELS
        )
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE


# ---------------------------------------------------------------------------
# Carrying on past a failed person
# ---------------------------------------------------------------------------

class TestKeepGoingPastAFailedPerson:
    """One person's failure is reported and skipped; the rest of the day goes on."""

    def _failed_person(self, day_folder, tool):
        """Make a person whose day a machine fault stops.

        A damaged Clip is healed rather than refused, and a day with nothing to
        build from is settled rather than failed, so the one way a person's step
        still ends here is a fault: the index-rebuild tool that passed its
        startup check can no longer be started, which stops the day with every
        Clip untouched. A healthy Clip sits beside the broken one, because the
        reference search must succeed before the tool is really asked.
        """
        person = day_folder / "A_Life"
        person.mkdir()
        good = write_clip(person, "A_Life_260105_230000.mp4", tool)
        broken = write_clip(person, "A_Life_260105_233000.mp4", tool)
        del tool.media[str(broken)]
        tool.rebuilds[str(broken)] = REBUILD_VANISHES
        return person, good, broken

    def _good_person(self, day_folder, tool, name, clock_part):
        person = day_folder / name
        person.mkdir()
        write_clip(person, f"{name}_260105_{clock_part}.mp4", tool)
        return person

    def test_a_failed_person_does_not_stop_the_people_after_it(
        self, day_folder, tool, bin_folder, clock
    ):
        failed, good, broken = self._failed_person(day_folder, tool)
        bilal = self._good_person(day_folder, tool, "Bilal", "231500")
        carol = self._good_person(day_folder, tool, "Carol", "232000")

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        # Both later people really finished, even though the first one failed.
        assert (day_folder / "Bilal_20260105_231500.mp4").is_file()
        assert (day_folder / "Carol_20260105_232000.mp4").is_file()
        # The failed person is left exactly as found: both Originals are still
        # there and no half-written piece was left behind.
        assert good.is_file() and broken.is_file()
        assert not list(failed.glob(TEMP_PREFIX + "*"))
        assert result.exit_code == EXIT_STOPPED

    def test_the_unfinished_day_names_the_failed_person_and_its_reason(
        self, day_folder, tool, bin_folder, clock
    ):
        self._failed_person(day_folder, tool)
        self._good_person(day_folder, tool, "Bilal", "231500")

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        assert result.summary.complete is False
        assert len(result.summary.unfinished) == 1
        sentence = result.summary.unfinished[0]
        assert sentence.startswith("A_Life:")
        assert "the index rebuild tool stopped answering" in sentence
        # The note keeps the same sentence, and says the day is not complete.
        block = " ".join(summary_block(day_folder))
        assert "Unfinished:     A_Life:" in block
        assert "Day complete:   NO" in block
        assert "A_Life's day was left unfinished" in block
        assert "complete=no" in summary_payloads(day_folder)[0]
        assert not any(
            line.startswith("COMPLETE") for line in note_lines(day_folder)
        )

    def test_a_rerun_skips_the_finished_people_and_retries_the_failed_one(
        self, day_folder, tool, bin_folder, clock
    ):
        self._failed_person(day_folder, tool)
        bilal = self._good_person(day_folder, tool, "Bilal", "231500")

        first = make_engine(day_folder, tool, bin_folder, clock).run()
        assert first.exit_code == EXIT_STOPPED

        # A later Clip arrives for a third person. The re-run must get past the
        # failed A_Life again to reach it, which is the whole point: it moves
        # forward rather than stalling on the same person.
        carol = self._good_person(day_folder, tool, "Carol", "235500")

        second = make_engine(day_folder, tool, bin_folder, clock).run()

        # Bilal is not redone: his day was a done mark from the first run.
        note = cleanup_engine.DayNote.load(str(day_folder))
        assert note.count(cleanup_engine.NOTE_FIXED) == 2
        assert (day_folder / "Bilal_20260105_231500.mp4").is_file()
        assert (day_folder / "Carol_20260105_235500.mp4").is_file()
        # The failed person was retried and is still named, not silently dropped.
        assert second.exit_code == EXIT_STOPPED
        assert len(second.summary.unfinished) == 1
        assert second.summary.unfinished[0].startswith("A_Life:")

    def test_a_drive_that_fills_below_its_floor_still_halts_the_run(
        self, day_folder, tool, bin_folder, clock
    ):
        # A person's step fails because the drive filled. That is the one
        # condition that still stops the whole run, so the next person is never
        # touched even though every other failure would have been skipped.
        alif = day_folder / "Alif"
        alif.mkdir()
        alif_clip = write_clip(alif, "Alif_260105_231500.mp4", tool)
        bilal = day_folder / "Bilal"
        bilal.mkdir()
        bilal_clip = write_clip(bilal, "Bilal_260105_231500.mp4", tool)

        drive = FakeDrive(10 ** 13)
        engine = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            free_space=drive,
            runner=tool_failing_close_when_full(
                tool, drive, free_when_full=5, only_for=str(alif)
            ),
        )
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        assert alif_clip.is_file() and bilal_clip.is_file()
        assert not list(bilal.glob(TEMP_PREFIX + "*"))
        assert any("disk filled" in message for message in result.messages)
        assert any("Alif" in message for message in result.summary.unfinished)


# ---------------------------------------------------------------------------
# Saying a failure in plain words
# ---------------------------------------------------------------------------

class TestPlainFailureWording:
    """A failed merge says what went wrong first, and keeps the raw words after.

    The raw exit status is never the headline: a human cannot act on a number.
    The status and the tool's own words stay in the same sentence, clearly
    marked as the detail, because they are what a fixer needs.
    """

    # The words the recording tool really prints when every Clip's sound
    # decodes to nothing. These are copied from the recorded A_Life failure.
    EMPTY_SOUND_NOISE = (
        "[aost#0:1/aac @ 0000021d1a0a8d80] [enc:aac @ 0000021d1a37ce80] "
        "Could not open encoder before EOF\n"
        "[out#0/mp4 @ 0000021d1a0b0d80] Nothing was written into output file, "
        "because at least one of its streams received no packets."
    )

    def _failing_merge(self, tool, status, words):
        """Wrap the fake tool so the day's copying join fails with *words*."""
        original = tool.__call__

        def run(command):
            if joins_the_day(command):
                Path(command[-1]).write_bytes(b"half written")
                return test_seam.LegacyCommandOutcome(status, words)
            return original(command)

        return run

    def test_an_empty_sound_merge_leads_with_the_sound_in_plain_words(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "A_Life"
        person.mkdir()
        write_clip(person, "A_Life_260105_230000.mp4", tool)
        write_clip(person, "A_Life_260105_233000.mp4", tool)

        result = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            runner=self._failing_merge(
                tool, 4294967274, self.EMPTY_SOUND_NOISE
            ),
        ).run()

        assert result.exit_code == EXIT_STOPPED
        line = result.summary.unfinished[0]
        # Skip the person's name, then read what the human is told.
        body = line.split(": ", 1)[1]
        sentence, _, detail = body.partition("(detail:")
        assert sentence.startswith("merging ")
        # Plain words, and correct for an empty track and for a cut-off Clip.
        assert "the sound track held no sound frames at all" in sentence
        assert "either because it was recorded empty" in sentence
        assert "or because the Clip was cut off" in sentence
        # The raw status is nowhere in the headline, so it can never be the first
        # thing a human reads; the sentence leads with what the cleanup was doing.
        assert "4294967274" not in sentence
        assert "status" not in sentence.casefold()
        assert not body.startswith("4294967274")
        # The raw status and the tool's words are kept, marked as the detail.
        assert "status 4294967274" in detail
        assert "Could not open encoder before EOF" in detail

        # The note itself keeps the same sentence it printed, and the note's own
        # line for the skipped day file also leads with the plain words.
        block = " ".join(summary_block(day_folder))
        assert "Unfinished:     A_Life: merging" in block
        skipped = [
            line for line in note_lines(day_folder)
            if line.startswith("SKIPPED")
        ]
        assert len(skipped) == 1
        assert " - detail: status 4294967274" in skipped[0]
        assert "the sound track held no sound frames at all" in skipped[0]

    def test_an_unrecognised_failure_still_leads_plainly_and_keeps_its_words(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "A_Life"
        person.mkdir()
        write_clip(person, "A_Life_260105_230000.mp4", tool)
        write_clip(person, "A_Life_260105_233000.mp4", tool)

        result = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            runner=self._failing_merge(tool, 1, "something new went wrong"),
        ).run()

        body = result.summary.unfinished[0].split(": ", 1)[1]
        sentence, _, detail = body.partition("(detail:")
        assert "the recording tool stopped with an error" in sentence
        assert "status" not in sentence.casefold()
        # Nothing the cleanup does not recognise is thrown away: the status and
        # the tool's own words both survive as the detail.
        assert "status 1" in detail
        assert "something new went wrong" in detail

    def test_a_merge_that_comes_out_the_wrong_length_says_so_in_plain_words(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "A_Life"
        person.mkdir()
        write_clip(person, "A_Life_260105_230000.mp4", tool)
        write_clip(person, "A_Life_260105_233000.mp4", tool)
        original = tool.__call__

        def stretch(command):
            outcome = original(command)
            if joins_the_day(command) and outcome.return_code == 0:
                tool.sound_ends[command[-1]] = 23.0
            return outcome

        result = make_engine(
            day_folder, tool, bin_folder, clock, runner=stretch
        ).run()

        body = result.summary.unfinished[0].split(": ", 1)[1]
        sentence, _, detail = body.partition("(detail:")
        assert sentence.startswith(
            "merging A_Life_20260105_230000.mp4 failed: the day file came out the "
            "wrong length"
        )
        # The numbers a fixer compares are still there, in the detail, and the
        # length is the file's own next to the pictures' length.
        assert "the day file is 23.00 seconds long" in detail
        assert "its pictures are 20.00" in detail

    def test_a_merge_that_loses_pictures_says_so_and_names_both_counts(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "A_Life"
        person.mkdir()
        write_clip(person, "A_Life_260105_230000.mp4", tool)
        write_clip(person, "A_Life_260105_233000.mp4", tool)
        original = tool.__call__

        def lose_pictures(command):
            outcome = original(command)
            if joins_the_day(command) and outcome.return_code == 0:
                tool.media[command[-1]] = (300, 10.0)
                tool.converted[command[-1]] = 300
            return outcome

        result = make_engine(
            day_folder, tool, bin_folder, clock, runner=lose_pictures
        ).run()

        body = result.summary.unfinished[0].split(": ", 1)[1]
        sentence, _, detail = body.partition("(detail:")
        assert sentence.startswith(
            "merging A_Life_20260105_230000.mp4 failed: the day file does not hold "
            "the pictures its Clips did"
        )
        assert "the day file has 300 pictures where the Clips it was built from " \
               "have 600" in detail
        # Neither the old framing nor the old allowance survives in the words.
        assert "frames" not in detail
        assert "0.5" not in detail

    def test_a_failed_close_also_leads_with_plain_words(
        self, day_folder, tool, bin_folder, clock
    ):
        # The single-Clip path shares the same failure wording, so a one-Clip day
        # teaches the same sentence as a merge and never shows a bare status.
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        def failing_close(command):
            if "-progress" not in command and "-show_entries" not in command:
                return test_seam.LegacyCommandOutcome(1, "encoder failed")
            return tool(command)

        result = make_engine(
            day_folder, tool, bin_folder, clock, runner=failing_close
        ).run()

        sentence = result.summary.unfinished[0]
        assert "closing the Clip failed: the recording tool stopped with an error" in sentence
        assert "status 1" in sentence
        assert "encoder failed" in sentence

    def test_a_wall_of_tool_noise_cannot_break_the_days_note(
        self, day_folder, tool, bin_folder, clock
    ):
        # A real tool prints many lines. The note is one line per record, so a
        # multi-line, very long message must be flattened and shortened and still
        # read back as the same detail; otherwise the note would fail to load and
        # no later run could resume.
        person = day_folder / "A_Life"
        person.mkdir()
        write_clip(person, "A_Life_260105_230000.mp4", tool)
        write_clip(person, "A_Life_260105_233000.mp4", tool)
        noise = "\n".join(
            f"[aost#0:1/aac @ 0x1] line {index} Could not open encoder before EOF"
            for index in range(60)
        )

        make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            runner=self._failing_merge(tool, 4294967274, noise),
        ).run()

        # Loading the note parses every line, so this proves the detail survived
        # as one line without a second double space that would split it.
        note = cleanup_engine.DayNote.load(str(day_folder))
        skipped = note.records(cleanup_engine.NOTE_SKIPPED)
        assert len(skipped) == 1
        assert "the sound track held no sound frames at all" in skipped[0].detail
        assert "status 4294967274" in skipped[0].detail
        assert "\n" not in skipped[0].detail
        assert "  " not in skipped[0].detail
        # The wall of noise was cut short, not copied whole into the note.
        assert " ..." in skipped[0].detail
        assert len(skipped[0].detail) < 700


# ---------------------------------------------------------------------------
# Bad input
# ---------------------------------------------------------------------------

class TestBadInput:
    """Code 2 means the argument never described a Day Folder."""

    def test_no_folder_is_bad_input(self):
        result = DayCleanup(None).run()
        assert result.exit_code == EXIT_BAD_INPUT

    def test_a_name_without_a_date_is_bad_input(self, tmp_path):
        folder = tmp_path / "not-a-day"
        folder.mkdir()
        result = DayCleanup(str(folder)).run()
        assert result.exit_code == EXIT_BAD_INPUT

    def test_a_missing_folder_is_bad_input(self, tmp_path):
        result = DayCleanup(str(tmp_path / "Clips-20260105")).run()
        assert result.exit_code == EXIT_BAD_INPUT


# ---------------------------------------------------------------------------
# The real tool, once
# ---------------------------------------------------------------------------

def _make_synthetic_clip(path, seconds=2):
    """Write a tiny real Clip with the project's own shape of streams."""
    result = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-nostdin",
            "-v", "error",
            "-y",
            "-f", "lavfi",
            "-i", f"testsrc=size=320x240:rate=25",
            "-f", "lavfi",
            "-i", "sine=frequency=440:sample_rate=48000",
            "-t", str(seconds),
            "-c:v", "libx264",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            str(path),
        ],
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return result.returncode == 0


# ---------------------------------------------------------------------------
# Reading a damaged Clip: the tolerant read, the declared span, the words
# ---------------------------------------------------------------------------

class TestTheLaddersOwnCommands:
    """The two readings a damaged Clip needs, and how their answers are worded."""

    def test_the_tolerant_read_skips_errors_and_counts_pictures(self):
        command = cleanup_engine.build_tolerant_read_command("ffmpeg", "clip.mp4")

        source = command.index("-i")
        # Both error-skipping flags are input options: they must be known before
        # the file is opened, or the job dies on the first rotten packet.
        assert command.index("-err_detect") < source
        assert command.index("-fflags") < source
        assert command[command.index("-err_detect") + 1] == "ignore_err"
        assert command[command.index("-fflags") + 1] == "+discardcorrupt"
        # Nothing is written, and the picture is what is counted.
        assert command[command.index("-map") + 1] == "0:v:0"
        assert command[-1] == "-"
        assert "-progress" in command

    def test_the_declared_span_is_asked_for_without_decoding_anything(self):
        command = cleanup_engine.build_declared_span_command("ffmpeg", "clip.mp4")

        # Only the input is named: no output, no progress report, and no log
        # level that would swallow the header line the duration lives in.
        assert command[-1] == "clip.mp4"
        assert command[command.index("-i") + 1] == "clip.mp4"
        assert "-progress" not in command
        assert "-y" not in command
        assert "error" not in command

    def test_a_declared_duration_is_read_from_the_headers_own_words(self):
        output = (
            "Input #0, mov, from 'clip.mp4':\n"
            "  Duration: 00:01:12.50, start: 0.000000, bitrate: 100 kb/s\n"
            "At least one output file must be specified\n"
        )

        assert cleanup_engine.parse_declared_span(output) == 72.5

    def test_a_header_with_no_duration_is_no_figure_at_all(self):
        # A recording whose index was never written says N/A, and a file that
        # cannot be opened says nothing. Neither may become an invented figure.
        assert cleanup_engine.parse_declared_span("Duration: N/A, bitrate: 0\n") is None
        assert cleanup_engine.parse_declared_span("moov atom not found\n") is None
        assert cleanup_engine.parse_declared_span("Duration: 00:00:00.00\n") is None

    def test_missing_time_is_said_the_way_a_person_says_it(self):
        assert cleanup_engine.spoken_seconds(0.8) == "0.8 s"
        assert cleanup_engine.spoken_seconds(12.0) == "12 s"
        assert cleanup_engine.spoken_seconds(72.0) == "1 m 12 s"
        assert cleanup_engine.spoken_seconds(120.0) == "2 m"
        assert cleanup_engine.spoken_seconds(-1.0) == "0 s"


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="no recording tool on this machine")
def test_a_real_synthetic_clip_goes_through_the_whole_single_clip_path(tmp_path):
    """The one real encode: a two-second Clip, closed and made the day's file."""
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    person = day_folder / "Alif"
    person.mkdir()
    source = person / "Alif_260105_231500.mp4"
    clip_normalizer.reset_encoder_cache()
    if not _make_synthetic_clip(source):
        pytest.skip("the recording tool could not write a synthetic Clip")

    bin_folder = tmp_path / "recycle-bin"
    bin_folder.mkdir()
    enroll_recording_root_for(day_folder)
    engine = DayCleanup(
        str(day_folder),
        index_check=ready_index_check,
        recycle=_bin_writer(bin_folder),
        recycle_probe=lambda: None,
        growth_check_seconds=0.2,
        wait_poll_seconds=0.2,
        # The real encode is checked for its picture, not for the machine's free
        # space, so the disk levels are pinned small enough to fit anywhere.
        disk_warn_bytes=1024 ** 2,
        disk_stop_bytes=1024,
    )
    result = engine.run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    final = day_folder / "Alif_20260105_231500.mp4"
    assert final.is_file()
    assert not source.exists()
    assert (bin_folder / source.name).is_file()
    assert not person.exists()
    assert any(line.startswith("COMPLETE") for line in note_lines(day_folder))
