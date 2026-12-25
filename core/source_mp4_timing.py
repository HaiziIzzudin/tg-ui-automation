"""Bounded proof of presented picture intervals from ordinary MP4 timing.

This reader is used only at the Windows healthy-Original source-time boundary
when the strict packet-interval proof refuses. It reads only the movie and
selected picture track's timing metadata (never sample payloads), verifies the
decode-step table, composition offsets, a single continuous rate-1 media edit
with at most a leading empty edit, and reduces the mapped presentation starts
to one fixed-size sequence digest. It refuses ambiguous tracks, incomplete or
over-limit tables, duplicate starts, and unproved edit endings rather than
inventing coverage.
"""
import hashlib
import os
import struct
from dataclasses import dataclass
from fractions import Fraction
from typing import List, Optional, Sequence, Tuple

MAX_MOOV_BYTES = 4 * 1024 * 1024
MAX_TOP_LEVEL_BOXES = 1024
MAX_TRACKS = 64
MAX_TIMING_ENTRIES = 65536
MAX_PICTURE_SAMPLES = 100_000


class PresentationTimelineRefused(ValueError):
    """The file's picture timing does not meet the supported ordinary case."""


@dataclass(frozen=True)
class PicturePresentationTimeline:
    """Exact presented picture onset facts in the picture stream's time base."""

    picture_count: int
    first_start_ticks: int
    last_start_ticks: int
    edit_end_ticks: int
    total_duration_ticks: int
    leading_empty_ticks: int
    media_time_ticks: int
    movie_timescale: int
    media_timescale: int
    sequence_digest: str


def _refuse(reason: str):
    raise PresentationTimelineRefused(reason)


def _read_exact(handle, size: int) -> bytes:
    data = handle.read(size)
    if len(data) != size:
        _refuse("the MP4 timing metadata ended early")
    return data


def _parse_children(payload: bytes, what: str) -> List[Tuple[bytes, bytes]]:
    position = 0
    length = len(payload)
    found: List[Tuple[bytes, bytes]] = []
    while position < length:
        if position + 8 > length:
            _refuse(f"the MP4 {what} box ended inside its header")
        size, kind = struct.unpack(">I4s", payload[position:position + 8])
        header = 8
        if size == 1:
            if position + 16 > length:
                _refuse(f"the MP4 {what} box ended inside its large header")
            size = struct.unpack(">Q", payload[position + 8:position + 16])[0]
            header = 16
        elif size == 0:
            size = length - position
        if size < header or position + size > length:
            _refuse(f"the MP4 {what} box was truncated")
        found.append((kind, payload[position + header:position + size]))
        position += size
    return found


def _only(boxes: Sequence[Tuple[bytes, bytes]], kind: bytes, what: str) -> bytes:
    matches = [payload for box_kind, payload in boxes if box_kind == kind]
    if len(matches) != 1:
        _refuse(f"the picture track's {what} was missing or ambiguous")
    return matches[0]


def _top_level_boxes(handle, file_size: int):
    position = 0
    seen = 0
    while position < file_size:
        if seen >= MAX_TOP_LEVEL_BOXES:
            _refuse("the MP4 held more top-level boxes than the read limit")
        seen += 1
        if position + 8 > file_size:
            _refuse("the MP4 ended inside a top-level box header")
        handle.seek(position)
        header = _read_exact(handle, 8)
        size, kind = struct.unpack(">I4s", header)
        header_size = 8
        if size == 1:
            size = struct.unpack(">Q", _read_exact(handle, 8))[0]
            header_size = 16
        elif size == 0:
            size = file_size - position
        if size < header_size or position + size > file_size:
            _refuse("an MP4 top-level box was truncated")
        yield position, header_size, size, kind
        position += size


def _parse_mvhd(payload: bytes) -> Tuple[int, int]:
    if len(payload) < 20:
        _refuse("the MP4 movie header was truncated")
    version = payload[0]
    if version == 0:
        timescale = struct.unpack(">I", payload[12:16])[0]
        duration = struct.unpack(">I", payload[16:20])[0]
    elif version == 1:
        if len(payload) < 32:
            _refuse("the MP4 movie header was truncated")
        timescale = struct.unpack(">I", payload[20:24])[0]
        duration = struct.unpack(">Q", payload[24:32])[0]
    else:
        _refuse("the MP4 movie header version was unsupported")
    if timescale <= 0:
        _refuse("the MP4 movie timescale was invalid")
    return timescale, duration


def _parse_mdhd(payload: bytes) -> Tuple[int, int]:
    if len(payload) < 20:
        _refuse("the picture track header was truncated")
    version = payload[0]
    if version == 0:
        timescale = struct.unpack(">I", payload[12:16])[0]
        duration = struct.unpack(">I", payload[16:20])[0]
    elif version == 1:
        if len(payload) < 32:
            _refuse("the picture track header was truncated")
        timescale = struct.unpack(">I", payload[20:24])[0]
        duration = struct.unpack(">Q", payload[24:32])[0]
    else:
        _refuse("the picture track header version was unsupported")
    if timescale <= 0:
        _refuse("the picture track timescale was invalid")
    return timescale, duration


def _parse_elst(payload: bytes):
    if len(payload) < 8:
        _refuse("the picture edit list was truncated")
    version = payload[0]
    count = struct.unpack(">I", payload[4:8])[0]
    if count <= 0:
        _refuse("the picture track declared no media edit")
    if count > 2:
        _refuse("the picture edit list held more than one media edit")
    if version == 0:
        entry_size = 12
    elif version == 1:
        entry_size = 20
    else:
        _refuse("the picture edit list version was unsupported")
    required = 8 + count * entry_size
    if len(payload) < required:
        _refuse("the picture edit list was truncated")
    if len(payload) != required:
        _refuse("the picture edit list had unexpected trailing bytes")

    entries = []
    position = 8
    for _ in range(count):
        if version == 0:
            duration, media_time, rate_integer, rate_fraction = struct.unpack(
                ">IiHH", payload[position:position + 12]
            )
        else:
            duration, media_time, rate_integer, rate_fraction = struct.unpack(
                ">QqHH", payload[position:position + 20]
            )
        position += entry_size
        if duration <= 0:
            _refuse("the picture edit list held a non-positive segment duration")
        if rate_integer != 1 or rate_fraction != 0:
            _refuse("the picture edit list rate was not exactly one")
        entries.append((duration, media_time))

    if len(entries) == 1:
        media_time = entries[0][1]
        if media_time < 0:
            _refuse("the picture track held only an empty edit")
        return 0, media_time, entries[0][0]

    leading_duration, leading_media_time = entries[0]
    media_duration, media_time = entries[1]
    if leading_media_time != -1:
        _refuse("the picture track's first edit was not a declared leading empty edit")
    if media_time < 0:
        _refuse("the picture track held an interior or trailing empty edit")
    return leading_duration, media_time, media_duration


def _parse_stts(payload: bytes) -> Tuple[List[Tuple[int, int]], int]:
    if len(payload) < 8:
        _refuse("the picture decode-step table was truncated")
    if payload[0] != 0:
        _refuse("the picture decode-step table version was unsupported")
    count = struct.unpack(">I", payload[4:8])[0]
    if count <= 0:
        _refuse("the picture decode-step table was empty")
    if count > MAX_TIMING_ENTRIES:
        _refuse("the picture decode-step table exceeded the read limit")
    required = 8 + count * 8
    if len(payload) < required:
        _refuse("the picture decode-step table was truncated")
    if len(payload) != required:
        _refuse("the picture decode-step table had unexpected trailing bytes")
    runs: List[Tuple[int, int]] = []
    total = 0
    position = 8
    for _ in range(count):
        samples, delta = struct.unpack(">II", payload[position:position + 8])
        position += 8
        if samples <= 0 or delta <= 0:
            _refuse("the picture decode-step table held a non-positive entry")
        total += samples
        if total > MAX_PICTURE_SAMPLES:
            _refuse("the picture decode-step table exceeded the picture limit")
        runs.append((samples, delta))
    return runs, total


def _parse_ctts(payload: bytes, expected_samples: int) -> Tuple[List[Tuple[int, int]], int]:
    if len(payload) < 8:
        _refuse("the picture composition table was truncated")
    version = payload[0]
    if version not in (0, 1):
        _refuse("the picture composition table version was unsupported")
    count = struct.unpack(">I", payload[4:8])[0]
    if count <= 0:
        _refuse("the picture composition table was empty")
    if count > MAX_TIMING_ENTRIES:
        _refuse("the picture composition table exceeded the read limit")
    required = 8 + count * 8
    if len(payload) < required:
        _refuse("the picture composition table was truncated")
    if len(payload) != required:
        _refuse("the picture composition table had unexpected trailing bytes")
    runs: List[Tuple[int, int]] = []
    total = 0
    position = 8
    for _ in range(count):
        if version == 0:
            samples, offset = struct.unpack(">II", payload[position:position + 8])
        else:
            samples, offset = struct.unpack(">Ii", payload[position:position + 8])
        position += 8
        if samples <= 0:
            _refuse("the picture composition table held a non-positive entry")
        total += samples
        if total > expected_samples:
            _refuse("the picture composition table held more samples than pictures")
        runs.append((samples, offset))
    if total != expected_samples:
        _refuse("the picture composition table did not match the decode-step table")
    return runs, version


def _parse_stsz(payload: bytes) -> Optional[int]:
    if len(payload) < 12:
        _refuse("the picture sample size table was truncated")
    if payload[0] != 0:
        _refuse("the picture sample size table version was unsupported")
    return struct.unpack(">I", payload[8:12])[0]


def _sample_pairs(
    stts_runs: Sequence[Tuple[int, int]],
    ctts_runs: Optional[Sequence[Tuple[int, int]]],
) -> List[Tuple[int, int]]:
    """Return (composition_start, decode_duration) per sample in decode order."""
    pairs: List[Tuple[int, int]] = []
    decode_cursor = 0
    if ctts_runs is None:
        for samples, delta in stts_runs:
            for _ in range(samples):
                pairs.append((decode_cursor, delta))
                decode_cursor += delta
        return pairs
    ctts_index = 0
    ctts_remaining, offset = ctts_runs[0]
    for samples, delta in stts_runs:
        for _ in range(samples):
            while ctts_remaining == 0:
                ctts_index += 1
                ctts_remaining, offset = ctts_runs[ctts_index]
            pairs.append((decode_cursor + offset, delta))
            decode_cursor += delta
            ctts_remaining -= 1
    return pairs


def _sequence_digest(starts: Sequence[int]) -> str:
    digest = hashlib.blake2b(digest_size=16)
    for start in starts:
        digest.update(f"{start}\n".encode("utf-8"))
    return digest.hexdigest()


def read_picture_presentation_timeline(
    path: str, video_time_base: Optional[Fraction]
) -> PicturePresentationTimeline:
    """Return the independently proved presentation timeline for one MP4.

    *video_time_base* must be the selected picture stream's time base reported
    by the source header probe. The returned ticks are on that same clock.
    """
    try:
        file_size = os.path.getsize(path)
    except OSError as error:
        _refuse(f"the MP4 could not be read ({error})")
    if file_size <= 0:
        _refuse("the MP4 was empty")

    moov_payload = None
    with open(path, "rb") as handle:
        for position, header_size, size, kind in _top_level_boxes(handle, file_size):
            if kind in (b"moof",):
                _refuse("fragmented MP4 timing is not supported")
            if kind != b"moov":
                continue
            if moov_payload is not None:
                _refuse("the MP4 held more than one movie box")
            if size - header_size > MAX_MOOV_BYTES:
                _refuse("the MP4 movie box exceeded the bounded read limit")
            handle.seek(position + header_size)
            moov_payload = _read_exact(handle, size - header_size)
    if moov_payload is None:
        _refuse("the MP4 held no movie box")

    moov_boxes = _parse_children(moov_payload, "movie")
    if any(kind == b"mvex" for kind, _ in moov_boxes):
        _refuse("fragmented MP4 timing is not supported")
    if sum(1 for kind, _ in moov_boxes if kind == b"mvhd") != 1:
        _refuse("the MP4 movie header was missing or ambiguous")
    movie_timescale, _movie_duration = _parse_mvhd(
        _only(moov_boxes, b"mvhd", "movie header")
    )

    tracks = [payload for kind, payload in moov_boxes if kind == b"trak"]
    if len(tracks) > MAX_TRACKS:
        _refuse("the MP4 held more tracks than the read limit")
    video_tracks = []
    for track in tracks:
        track_boxes = _parse_children(track, "track")
        if not any(kind == b"mdia" for kind, _ in track_boxes):
            continue
        mdia_boxes = _parse_children(
            _only(track_boxes, b"mdia", "media box"), "media"
        )
        hdlr_boxes = [payload for kind, payload in mdia_boxes if kind == b"hdlr"]
        if len(hdlr_boxes) != 1:
            continue
        hdlr = hdlr_boxes[0]
        if len(hdlr) >= 12 and hdlr[8:12] == b"vide":
            video_tracks.append(track_boxes)
    if len(video_tracks) != 1:
        _refuse("the MP4 did not hold exactly one unambiguous picture track")

    track_boxes = video_tracks[0]
    mdia_boxes = _parse_children(
        _only(track_boxes, b"mdia", "media box"), "media"
    )
    media_timescale, _media_duration = _parse_mdhd(
        _only(mdia_boxes, b"mdhd", "picture track header")
    )
    if video_time_base is None or Fraction(video_time_base) != Fraction(
        1, media_timescale
    ):
        _refuse("the picture stream time base did not match the track header")

    edts = _only(track_boxes, b"edts", "edit box")
    edts_boxes = _parse_children(edts, "edit")
    elst = _only(edts_boxes, b"elst", "edit list")
    leading_movie_ticks, media_time, media_edit_movie_ticks = _parse_elst(elst)

    minf = _only(mdia_boxes, b"minf", "media information box")
    minf_boxes = _parse_children(minf, "media information")
    stbl = _only(minf_boxes, b"stbl", "sample table box")
    stbl_boxes = _parse_children(stbl, "sample table")
    stts_runs, sample_count = _parse_stts(
        _only(stbl_boxes, b"stts", "decode-step table")
    )
    ctts_payloads = [payload for kind, payload in stbl_boxes if kind == b"ctts"]
    if len(ctts_payloads) > 1:
        _refuse("the picture composition table was ambiguous")
    if ctts_payloads:
        ctts_runs, _version = _parse_ctts(ctts_payloads[0], sample_count)
    else:
        ctts_runs = None
    stsz_payloads = [payload for kind, payload in stbl_boxes if kind == b"stsz"]
    if len(stsz_payloads) > 1:
        _refuse("the picture sample size table was ambiguous")
    if stsz_payloads and _parse_stsz(stsz_payloads[0]) != sample_count:
        _refuse("the picture sample size table did not match the timing tables")

    pairs = _sample_pairs(stts_runs, ctts_runs)
    if len(pairs) != sample_count or not pairs:
        _refuse("the picture timing tables held no complete picture run")
    if any(composition < media_time for composition, _duration in pairs):
        _refuse("the picture track held samples before its declared media edit")

    leading_video = Fraction(leading_movie_ticks * media_timescale, movie_timescale)
    edit_duration_video = Fraction(
        media_edit_movie_ticks * media_timescale, movie_timescale
    )
    if leading_video.denominator != 1 or edit_duration_video.denominator != 1:
        _refuse("the picture edit did not map to whole picture ticks")
    leading_ticks = int(leading_video)
    duration_ticks = int(edit_duration_video)
    media_edit_end = media_time + duration_ticks

    available_end = max(
        composition + duration for composition, duration in pairs
    )
    if media_edit_end > available_end:
        _refuse("the picture edit endpoint ran past the available picture media")

    ordered = sorted(pairs, key=lambda pair: pair[0])
    for index in range(1, len(ordered)):
        if ordered[index][0] == ordered[index - 1][0]:
            _refuse("the picture timing tables held duplicate presentation starts")
    mapped_starts = [
        leading_ticks + (composition - media_time)
        for composition, _duration in ordered
    ]
    edit_end_ticks = leading_ticks + duration_ticks
    if edit_end_ticks <= mapped_starts[-1]:
        _refuse("the picture edit endpoint did not extend past the last picture")
    total_ticks = edit_end_ticks - mapped_starts[0]
    if total_ticks <= 0:
        _refuse("the picture edit declared no positive presentation span")
    return PicturePresentationTimeline(
        picture_count=sample_count,
        first_start_ticks=mapped_starts[0],
        last_start_ticks=mapped_starts[-1],
        edit_end_ticks=edit_end_ticks,
        total_duration_ticks=total_ticks,
        leading_empty_ticks=leading_ticks,
        media_time_ticks=media_time,
        movie_timescale=movie_timescale,
        media_timescale=media_timescale,
        sequence_digest=_sequence_digest(mapped_starts),
    )
