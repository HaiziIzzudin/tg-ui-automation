"""Ticket 02: presented-picture intervals for reordered Windows originals.

The authored MP4s are generated in each test's own temporary folder from
synthetic ffmpeg sources and authored timing tables. No private media, names or
logs are used here.
"""
import shutil
import struct
import subprocess
import sys
from fractions import Fraction
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

from core import bounded_capture
from core import cleanup_checks
from core import cleanup_engine

from test_bounded_cleanup import FakeProcess
from test_cleanup_engine import (
    DAY_FOLDER_NAME,
    EXIT_COMPLETE,
    EXIT_STOPPED,
    FakeClock,
    FakeRecordingTool,
    make_engine,
    note_lines,
    write_clip,
)

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
needs_real_tools = pytest.mark.skipif(
    FFMPEG is None or FFPROBE is None,
    reason="the real media tools are not installed",
)

# The authored MP4 is twelve pictures with genuine B-frame decode reordering.
# Its authored decode steps include a 1-tick step and a 1,024-tick hold; its
# authored sorted presentation starts have a held picture (1,024 ticks) and
# uneven 511/513 edges. The picture edit maps media time by -184 picture ticks
# and starts at positive movie time 328 ticks.
AUTHORED_DECODE_STEPS = [
    512, 512, 1024, 1, 2047, 512, 512, 512, 512, 512, 512, 512,
]
AUTHORED_STARTS = [512, 1024, 1536, 2560, 3071, 3584, 4096, 4608, 5120, 5632, 6144, 7680]
AUTHORED_MOVIE_STARTS = [328, 840, 1352, 2376, 2887, 3400, 3912, 4424, 4936, 5448, 5960, 7496]
AUTHORED_LEADING_EMPTY = 328
AUTHORED_MEDIA_TIME = 512
AUTHORED_EDIT_END = 8008
AUTHORED_MEDIA_TIMESCALE = 15360
AUTHORED_MOVIE_TIMESCALE = 384000


# ---------------------------------------------------------------------------
# Small independent MP4 box builder/writer for authored test fixtures
# ---------------------------------------------------------------------------

def _box(kind, payload):
    return struct.pack(">I4s", len(payload) + 8, kind) + payload


def _full_box(version=0, flags=0):
    return struct.pack(">I", (version << 24) | flags)


def _parse_boxes(data, start=0, end=None):
    end = len(data) if end is None else end
    position = start
    found = []
    while position + 8 <= end:
        size, kind = struct.unpack(">I4s", data[position:position + 8])
        header = 8
        if size == 1:
            size = struct.unpack(">Q", data[position + 8:position + 16])[0]
            header = 16
        elif size == 0:
            size = end - position
        if size < header or position + size > end:
            raise ValueError("bad fixture box")
        found.append([kind, data[position + header:position + size]])
        position += size
    return found


_CONTAINERS = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"edts"}


def _serialize(boxes):
    return b"".join(_box(kind, payload) for kind, payload in boxes)


def _edit_path(payload, path, replacement):
    boxes = _parse_boxes(payload)
    out = []
    for kind, body in boxes:
        if kind == path[0]:
            if len(path) == 1:
                out.append([kind, replacement])
                continue
            out.append([kind, _edit_path(body, path[1:], replacement)])
        else:
            out.append([kind, body])
    return _serialize(out)


def _stts_payload(steps):
    entries = []
    for delta in steps:
        if entries and entries[-1][1] == delta:
            entries[-1] = (entries[-1][0] + 1, delta)
        else:
            entries.append((1, delta))
    return _stts_runs_payload(entries)


def _stts_runs_payload(entries):
    body = _full_box() + struct.pack(">I", len(entries))
    for count, delta in entries:
        body += struct.pack(">II", count, delta)
    return body


def _ctts_payload(offsets, version=None):
    if version is None:
        version = 1 if any(offset < 0 for offset in offsets) else 0
    body = _full_box(version) + struct.pack(">I", len(offsets))
    fmt = ">II" if version == 0 else ">Ii"
    for offset in offsets:
        body += struct.pack(fmt, 1, offset)
    return body


def _elst_payload(entries):
    body = _full_box() + struct.pack(">I", len(entries))
    for entry in entries:
        duration, media_time = entry[0], entry[1]
        rate_integer = entry[2] if len(entry) > 2 else 1
        rate_fraction = entry[3] if len(entry) > 3 else 0
        body += struct.pack(">IiHH", duration, media_time, rate_integer, rate_fraction)
    return body


def _timing_only_mp4(
    *,
    steps=AUTHORED_DECODE_STEPS,
    offsets=None,
    edits=None,
    media_timescale=AUTHORED_MEDIA_TIMESCALE,
    movie_timescale=AUTHORED_MOVIE_TIMESCALE,
    stts_payload=None,
    ctts_payload=None,
    elst_payload=None,
    extra_video_track=False,
    fragmented=False,
    include_edts=True,
):
    if offsets is None:
        offsets = _authored_offsets()
    if edits is None:
        movie_edit_duration = (
            (AUTHORED_EDIT_END - AUTHORED_LEADING_EMPTY)
            * movie_timescale
            // media_timescale
        )
        edits = [
            (8200 * movie_timescale // AUTHORED_MOVIE_TIMESCALE, -1),
            (movie_edit_duration, AUTHORED_MEDIA_TIME),
        ]
    total_duration = AUTHORED_EDIT_END - AUTHORED_LEADING_EMPTY
    mvhd = bytearray(100)
    struct.pack_into(">I", mvhd, 12, movie_timescale)
    struct.pack_into(">I", mvhd, 16, 0)
    mdhd = (
        _full_box()
        + struct.pack(">II", 0, 0)
        + struct.pack(">II", media_timescale, total_duration)
        + struct.pack(">HH", 0, 0)
    )
    hdlr = _full_box() + struct.pack(">I", 0) + b"vide" + b"\x00" * 12 + b"\x00"
    stts = stts_payload if stts_payload is not None else _stts_payload(steps)
    ctts = ctts_payload if ctts_payload is not None else _ctts_payload(offsets)
    stbl_parts = [_box(b"stts", stts), _box(b"ctts", ctts)]
    stbl = _box(b"stbl", b"".join(stbl_parts))
    minf = _box(b"minf", stbl)
    mdia = _box(b"mdia", _box(b"mdhd", mdhd) + _box(b"hdlr", hdlr) + minf)
    elst = elst_payload if elst_payload is not None else _elst_payload(edits)
    edts = _box(b"edts", _box(b"elst", elst))
    trak = _box(b"trak", (edts if include_edts else b"") + mdia)
    moov_body = _box(b"mvhd", bytes(mvhd)) + trak
    if extra_video_track:
        moov_body += trak
    if fragmented:
        moov_body += _box(b"mvex", b"")
    ftyp = _box(b"ftyp", b"isom" + struct.pack(">I", 0) + b"isomiso2")
    data = _box(b"moov", moov_body)
    if fragmented:
        data += _box(b"moof", b"")
    return ftyp + data


def _authored_offsets():
    # Decode-order composition placement matching the rank order of the
    # generated H.264 B-frame stream: decode sample -> presentation rank.
    rank = [0, 3, 1, 2, 6, 4, 5, 9, 7, 8, 11, 10]
    decode_starts = []
    cursor = 0
    for delta in AUTHORED_DECODE_STEPS:
        decode_starts.append(cursor)
        cursor += delta
    return [
        AUTHORED_STARTS[rank[index]] - decode_starts[index]
        for index in range(len(AUTHORED_DECODE_STEPS))
    ]


def _real_authored_mp4(path):
    """Encode a tiny real H.264/AAC MP4, then author its sample tables."""
    generated = path.with_suffix(".source.mp4")
    command = [
        FFMPEG, "-hide_banner", "-nostdin", "-v", "error", "-y",
        "-f", "lavfi", "-i", "testsrc=size=160x120:rate=30",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
        "-shortest", "-frames:v", str(len(AUTHORED_DECODE_STEPS)), "-t", "0.4",
        "-c:v", "libx264", "-preset", "medium", "-bf", "2",
        "-x264-params", "bframes=2:b-adapt=0", "-g", "12", "-keyint_min", "12",
        "-sc_threshold", "0", "-pix_fmt", "yuv420p", "-c:a", "aac", "-ar", "48000",
        str(generated),
    ]
    completed = subprocess.run(
        command, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if completed.returncode != 0:
        pytest.skip("ffmpeg could not build the authored fixture")
    probe = subprocess.run(
        [
            FFPROBE, "-v", "error", "-select_streams", "v:0",
            "-show_entries", "packet=pts", "-of", "csv=p=0", str(generated),
        ],
        capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    original_pts = [
        int(piece.strip().strip(","))
        for piece in probe.stdout.split()
        if piece.strip().strip(",")
    ]
    if len(original_pts) != len(AUTHORED_DECODE_STEPS):
        pytest.skip("the generated fixture had an unexpected picture count")
    order = sorted(range(len(original_pts)), key=lambda index: original_pts[index])
    rank = [0] * len(original_pts)
    for presentation_rank, decode_index in enumerate(order):
        rank[decode_index] = presentation_rank
    steps = AUTHORED_DECODE_STEPS
    decode_starts = []
    cursor = 0
    for delta in steps:
        decode_starts.append(cursor)
        cursor += delta
    composition = [AUTHORED_STARTS[rank[index]] for index in range(len(steps))]
    offsets = [
        composition[index] - decode_starts[index] for index in range(len(steps))
    ]
    movie_edit_duration = (
        (AUTHORED_EDIT_END - AUTHORED_LEADING_EMPTY)
        * AUTHORED_MOVIE_TIMESCALE
        // AUTHORED_MEDIA_TIMESCALE
    )
    edits = [
        (8200, -1),
        (movie_edit_duration, AUTHORED_MEDIA_TIME),
    ]
    data = generated.read_bytes()
    boxes = _parse_boxes(data)
    moov_index = next(i for i, (kind, _) in enumerate(boxes) if kind == b"moov")
    moov = _parse_boxes(boxes[moov_index][1])
    for index, (kind, body) in enumerate(moov):
        if kind == b"mvhd":
            changed = bytearray(body)
            struct.pack_into(">I", changed, 12, AUTHORED_MOVIE_TIMESCALE)
            struct.pack_into(">I", changed, 16, 8200 + movie_edit_duration)
            moov[index] = [kind, bytes(changed)]
        if kind != b"trak":
            continue
        trak_boxes = _parse_boxes(body)
        mdia = next(payload for kind, payload in trak_boxes if kind == b"mdia")
        mdia_boxes = _parse_boxes(mdia)
        hdlr = next(payload for kind, payload in mdia_boxes if kind == b"hdlr")
        if hdlr[8:12] != b"vide":
            continue
        trak_payload = body
        mdhd = next(payload for kind, payload in mdia_boxes if kind == b"mdhd")
        changed = bytearray(mdhd)
        struct.pack_into(">I", changed, 12, AUTHORED_MEDIA_TIMESCALE)
        struct.pack_into(
            ">I", changed, 16, AUTHORED_EDIT_END - AUTHORED_LEADING_EMPTY
        )
        trak_payload = _edit_path(
            trak_payload, [b"mdia", b"mdhd"], bytes(changed)
        )
        trak_payload = _edit_path(
            trak_payload, [b"edts", b"elst"], _elst_payload(edits)
        )
        trak_payload = _edit_path(
            trak_payload, [b"mdia", b"minf", b"stbl", b"stts"],
            _stts_payload(steps),
        )
        trak_payload = _edit_path(
            trak_payload, [b"mdia", b"minf", b"stbl", b"ctts"],
            _ctts_payload(offsets),
        )
        moov[index] = [b"trak", trak_payload]
    boxes[moov_index] = [b"moov", _serialize(moov)]
    path.write_bytes(_serialize(boxes))
    try:
        generated.unlink()
    except OSError:
        pass
    return path


@needs_real_tools
def test_authored_reordered_mp4_refuses_old_intervals_and_proves_presented_onset(tmp_path):
    from core import source_mp4_timing

    media = _real_authored_mp4(tmp_path / "authored.mp4")
    header_command = cleanup_engine.build_source_header_command("ffmpeg", str(media))
    packet_command = cleanup_engine.build_source_packets_command("ffmpeg", str(media))
    audio_command = cleanup_engine.build_source_audio_packets_command("ffmpeg", str(media))
    frame_command = cleanup_engine.build_source_picture_frames_command("ffmpeg", str(media))

    header_outcome = bounded_capture.run_bounded_command(
        header_command, reducer=cleanup_engine.reducer_for_command(header_command)
    )
    packet_outcome = bounded_capture.run_bounded_command(
        packet_command, reducer=cleanup_engine.reducer_for_command(packet_command)
    )
    audio_outcome = bounded_capture.run_bounded_command(
        audio_command, reducer=cleanup_engine.reducer_for_command(audio_command)
    )
    frame_outcome = bounded_capture.run_bounded_command(
        frame_command, reducer=cleanup_engine.reducer_for_command(frame_command)
    )
    assert header_outcome.return_code == 0
    assert packet_outcome.return_code == 0
    assert audio_outcome.return_code == 0
    assert frame_outcome.return_code == 0

    header = cleanup_engine.source_header_from_outcome(header_outcome)
    packets = cleanup_engine.source_packets_from_outcome(packet_outcome)
    audio_packets = cleanup_engine.source_packets_from_outcome(audio_outcome)
    refused = cleanup_checks.build_source_timing(header, packets, audio_packets)
    assert not refused.usable
    assert refused.refusal is cleanup_checks.SourceTimingRefusal.PICTURE_INTERVAL_NOT_TILING
    assert refused.may_use_presentation_proof is True
    assert "gap" in refused.problem or "overlap" in refused.problem

    timeline = source_mp4_timing.read_picture_presentation_timeline(
        str(media), header.video_time_base
    )
    assert timeline.picture_count == 12
    assert timeline.first_start_ticks == AUTHORED_MOVIE_STARTS[0]
    assert timeline.last_start_ticks == AUTHORED_MOVIE_STARTS[-1]
    assert timeline.edit_end_ticks == AUTHORED_EDIT_END
    assert timeline.leading_empty_ticks == AUTHORED_LEADING_EMPTY
    assert timeline.total_duration_ticks == AUTHORED_EDIT_END - AUTHORED_MOVIE_STARTS[0]
    # Independent expected intervals from authored starts and declared edit end.
    expected_intervals = [
        (AUTHORED_MOVIE_STARTS[index], AUTHORED_MOVIE_STARTS[index + 1])
        for index in range(len(AUTHORED_MOVIE_STARTS) - 1)
    ] + [(AUTHORED_MOVIE_STARTS[-1], AUTHORED_EDIT_END)]
    assert expected_intervals[3] == (2376, 2887)
    assert expected_intervals[-1] == (7496, 8008)

    frames = cleanup_engine.source_picture_frames_from_outcome(frame_outcome)
    assert frames.count == timeline.picture_count
    assert frames.first_pts == AUTHORED_MOVIE_STARTS[0]
    assert frames.last_pts == AUTHORED_MOVIE_STARTS[-1]
    assert frames.sequence_digest == timeline.sequence_digest

    corrected_packets = cleanup_engine.presentation_packets_evidence(timeline)
    accepted = cleanup_checks.build_source_timing(
        header, corrected_packets, audio_packets,
        allow_small_picture_glitch=True,
    )
    assert accepted.usable, accepted.problem
    assert accepted.refusal is None
    assert accepted.may_use_presentation_proof is False
    assert accepted.picture_count == packets.count == 12
    assert accepted.picture_start == Fraction(AUTHORED_MOVIE_STARTS[0], AUTHORED_MEDIA_TIMESCALE)
    assert accepted.picture_end == Fraction(AUTHORED_EDIT_END, AUTHORED_MEDIA_TIMESCALE)
    assert accepted.picture_span == Fraction(
        AUTHORED_EDIT_END - AUTHORED_MOVIE_STARTS[0], AUTHORED_MEDIA_TIMESCALE
    )
    assert accepted.sound_start == (
        Fraction(audio_packets.min_start_ticks) * header.audio_time_base
    )
    assert accepted.sound_end == (
        Fraction(audio_packets.max_end_ticks) * header.audio_time_base
    )

def _authored_packets_seconds():
    rank = [0, 3, 1, 2, 6, 4, 5, 9, 7, 8, 11, 10]
    decode_starts = []
    cursor = 0
    for delta in AUTHORED_DECODE_STEPS:
        decode_starts.append(cursor)
        cursor += delta
    packets = []
    for index, step in enumerate(AUTHORED_DECODE_STEPS):
        movie_start = (
            AUTHORED_STARTS[rank[index]]
            + AUTHORED_LEADING_EMPTY
            - AUTHORED_MEDIA_TIME
        )
        packets.append(
            (
                Fraction(movie_start, AUTHORED_MEDIA_TIMESCALE),
                Fraction(step, AUTHORED_MEDIA_TIMESCALE),
            )
        )
    return packets


def _route_knob(presented_frames=None):
    return {
        "duration": Fraction(AUTHORED_EDIT_END, AUTHORED_MEDIA_TIMESCALE),
        "start_time": 0,
        "video_time_base": (1, AUTHORED_MEDIA_TIMESCALE),
        "video_start_time": Fraction(AUTHORED_MOVIE_STARTS[0], AUTHORED_MEDIA_TIMESCALE),
        "video_duration": Fraction(
            AUTHORED_EDIT_END - AUTHORED_MOVIE_STARTS[0], AUTHORED_MEDIA_TIMESCALE
        ),
        "audio": (0, Fraction(AUTHORED_EDIT_END, AUTHORED_MEDIA_TIMESCALE)),
        "packets": _authored_packets_seconds(),
        "presented_frames": (
            list(AUTHORED_MOVIE_STARTS)
            if presented_frames is None
            else list(presented_frames)
        ),
    }


# ---------------------------------------------------------------------------
# Bounded MP4 timing reader controls (no real decoder needed)
# ---------------------------------------------------------------------------

def test_mp4_reader_accepts_leading_empty_edit_and_preserves_signed_origin(tmp_path):
    from core import source_mp4_timing

    media = tmp_path / "authored.mp4"
    media.write_bytes(_timing_only_mp4())
    timeline = source_mp4_timing.read_picture_presentation_timeline(
        str(media), Fraction(1, AUTHORED_MEDIA_TIMESCALE)
    )
    assert timeline.picture_count == 12
    assert timeline.first_start_ticks == AUTHORED_MOVIE_STARTS[0]
    assert timeline.last_start_ticks == AUTHORED_MOVIE_STARTS[-1]
    assert timeline.edit_end_ticks == AUTHORED_EDIT_END
    assert timeline.leading_empty_ticks == AUTHORED_LEADING_EMPTY
    assert timeline.media_time_ticks == AUTHORED_MEDIA_TIME
    assert timeline.total_duration_ticks == (
        AUTHORED_EDIT_END - AUTHORED_MOVIE_STARTS[0]
    )


def test_mp4_reader_accepts_a_single_media_edit_without_leading_empty(tmp_path):
    from core import source_mp4_timing

    movie_duration = (AUTHORED_EDIT_END - AUTHORED_MOVIE_STARTS[0]) * 25
    edits = [(movie_duration, AUTHORED_MEDIA_TIME)]
    media = tmp_path / "single-edit.mp4"
    media.write_bytes(_timing_only_mp4(edits=edits))
    timeline = source_mp4_timing.read_picture_presentation_timeline(
        str(media), Fraction(1, AUTHORED_MEDIA_TIMESCALE)
    )
    assert timeline.leading_empty_ticks == 0
    assert timeline.first_start_ticks == 0
    assert timeline.edit_end_ticks == AUTHORED_EDIT_END - AUTHORED_LEADING_EMPTY


@pytest.mark.parametrize(
    "kwargs",
    [
        pytest.param(
            {"edits": [(166400, 512), (1000, -1)]},
            id="interior-empty-edit",
        ),
        pytest.param(
            {"edits": [(8200, -1), (166400, 512), (1000, -1)]},
            id="trailing-empty-edit",
        ),
        pytest.param(
            {
                "steps": [512, 512],
                "offsets": [512, 0],
                "edits": [(8200, -1), (12800, 512)],
            },
            id="duplicate-table-starts",
        ),
        pytest.param(
            {"edits": [(8200, -1), (166400 + 25 * 512, 512)]},
            id="final-end-past-media",
        ),
        pytest.param({"include_edts": False}, id="missing-edit-list"),
        pytest.param(
            {"edits": [(8200, -1, 2, 0), (166400, 512)]},
            id="edit-rate-not-one",
        ),
        pytest.param({"extra_video_track": True}, id="ambiguous-picture-track"),
        pytest.param({"fragmented": True}, id="fragmented-mp4"),
    ],
)
def test_mp4_reader_refuses_unsupported_or_contradictory_edit_and_track_evidence(
    tmp_path, kwargs
):
    from core import source_mp4_timing

    media = tmp_path / "refused.mp4"
    media.write_bytes(_timing_only_mp4(**kwargs))
    with pytest.raises(source_mp4_timing.PresentationTimelineRefused):
        source_mp4_timing.read_picture_presentation_timeline(
            str(media), Fraction(1, AUTHORED_MEDIA_TIMESCALE)
        )


def test_mp4_reader_refuses_truncated_over_limit_and_wrong_time_base(tmp_path):
    from core import source_mp4_timing

    good = _timing_only_mp4()
    truncated = tmp_path / "truncated.mp4"
    truncated.write_bytes(good[:-40])
    with pytest.raises(source_mp4_timing.PresentationTimelineRefused):
        source_mp4_timing.read_picture_presentation_timeline(
            str(truncated), Fraction(1, AUTHORED_MEDIA_TIMESCALE)
        )

    over_limit = tmp_path / "over-limit.mp4"
    over_limit.write_bytes(
        _timing_only_mp4(
            stts_payload=_stts_runs_payload(
                [(source_mp4_timing.MAX_PICTURE_SAMPLES + 1, 512)]
            )
        )
    )
    with pytest.raises(source_mp4_timing.PresentationTimelineRefused) as error:
        source_mp4_timing.read_picture_presentation_timeline(
            str(over_limit), Fraction(1, AUTHORED_MEDIA_TIMESCALE)
        )
    assert "limit" in str(error.value)

    with pytest.raises(source_mp4_timing.PresentationTimelineRefused):
        source_mp4_timing.read_picture_presentation_timeline(
            str(tmp_path / "missing.mp4"), Fraction(1, AUTHORED_MEDIA_TIMESCALE)
        )
    valid = tmp_path / "valid.mp4"
    valid.write_bytes(good)
    with pytest.raises(source_mp4_timing.PresentationTimelineRefused):
        source_mp4_timing.read_picture_presentation_timeline(
            str(valid), Fraction(1, 1000)
        )


def test_picture_frame_reducer_matches_exact_order_and_refuses_duplicates_or_cuts():
    lines = "".join(
        f"frame|pts={start}|best_effort_timestamp={start}\n"
        for start in AUTHORED_MOVIE_STARTS
    )
    facts = cleanup_engine.parse_source_picture_frames(lines)
    assert facts.count == 12
    assert facts.first_pts == AUTHORED_MOVIE_STARTS[0]
    assert facts.last_pts == AUTHORED_MOVIE_STARTS[-1]
    assert not facts.unsafe
    assert facts.sequence_digest

    duplicate = lines + (
        f"frame|pts={AUTHORED_MOVIE_STARTS[-1]}|"
        f"best_effort_timestamp={AUTHORED_MOVIE_STARTS[-1]}\n"
    )
    assert cleanup_engine.parse_source_picture_frames(duplicate).unsafe

    mismatch = lines.replace(
        f"best_effort_timestamp={AUTHORED_MOVIE_STARTS[0]}",
        "best_effort_timestamp=99999",
        1,
    )
    assert cleanup_engine.parse_source_picture_frames(mismatch).unsafe

    reducer = cleanup_engine.SourcePictureFramesReducer()
    reducer.record(f"frame|pts={AUTHORED_MOVIE_STARTS[0]}|best_effort_timestamp={AUTHORED_MOVIE_STARTS[0]}", False)
    reducer.record(f"frame|pts={AUTHORED_MOVIE_STARTS[1]}|best_effort_timestamp={AUTHORED_MOVIE_STARTS[1]}", True)
    assert reducer.facts().truncated and reducer.facts().unsafe

    command = cleanup_engine.build_source_picture_frames_command("ffmpeg", "a.mp4")
    outcome = bounded_capture.run_bounded_command(
        command,
        reducer=cleanup_engine.reducer_for_command(command),
        spawn=lambda _command: FakeProcess(
            [lines.encode()], error=OSError("pipe broke")
        ),
    )
    with pytest.raises(cleanup_engine.EvidenceUnavailable):
        cleanup_engine.source_picture_frames_from_outcome(outcome)


# ---------------------------------------------------------------------------
# Route-level admission and refusal through the normal Windows cleanup engine
# ---------------------------------------------------------------------------

def _authored_route(tmp_path):
    tool = FakeRecordingTool()
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    person = day_folder / "PersonA"
    person.mkdir()
    source = write_clip(
        person,
        "PersonA_260105_231500.mp4",
        tool,
        frames=12,
        seconds=0.4,
        content=_timing_only_mp4(),
    )
    tool.source_timings[str(source)] = _route_knob()
    return tool, day_folder, person, source


def test_normal_cleanup_accepts_authored_reordered_originals_through_presentation_proof(
    tmp_path,
):
    tool, day_folder, person, source = _authored_route(tmp_path)
    bin_folder = tmp_path / "recycle-bin"
    bin_folder.mkdir()

    result = make_engine(
        day_folder, tool, bin_folder, FakeClock()
    ).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert (day_folder / "PersonA_20260105_231500.mp4").is_file()
    assert not source.exists()
    assert (bin_folder / source.name).is_file()
    assert any(line.startswith("COMPLETE") for line in note_lines(day_folder))
    assert any(
        "-show_entries" in command
        and command[command.index("-show_entries") + 1].startswith("frame=")
        for command in tool.commands
    )


@pytest.mark.parametrize(
    ("content_kwargs", "presented_frames"),
    [
        pytest.param(
            {"edits": [(166400, 512), (1000, -1)]},
            None,
            id="interior-empty-edit",
        ),
        pytest.param(
            {
                "steps": [512, 512],
                "offsets": [512, 0],
                "edits": [(8200, -1), (12800, 512)],
            },
            None,
            id="duplicate-table-starts",
        ),
        pytest.param(
            {"edits": [(8200, -1), (166400 + 25 * 512, 512)]},
            None,
            id="unproved-final-end",
        ),
        pytest.param(
            {},
            AUTHORED_MOVIE_STARTS[:-1],
            id="missing-presented-picture",
        ),
        pytest.param(
            {},
            AUTHORED_MOVIE_STARTS[:-1] + [AUTHORED_MOVIE_STARTS[-2]],
            id="duplicate-presented-picture",
        ),
        pytest.param({"truncate_bytes": 40}, None, id="truncated-mp4-evidence"),
    ],
)
def test_refused_presentation_group_keeps_originals_and_publishes_nothing(
    tmp_path, content_kwargs, presented_frames
):
    tool = FakeRecordingTool()
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    person = day_folder / "PersonA"
    person.mkdir()
    content_kwargs = dict(content_kwargs)
    cut = content_kwargs.pop("truncate_bytes", 0)
    content = _timing_only_mp4(**content_kwargs)
    if cut:
        content = content[:-cut]
    source = write_clip(
        person,
        "PersonA_260105_231500.mp4",
        tool,
        frames=12,
        seconds=0.4,
        content=content,
    )
    tool.source_timings[str(source)] = _route_knob(presented_frames)
    bin_folder = tmp_path / "recycle-bin"
    bin_folder.mkdir()

    result = make_engine(
        day_folder, tool, bin_folder, FakeClock()
    ).run()

    assert result.exit_code == EXIT_STOPPED
    assert source.is_file()
    assert source.read_bytes() == content
    assert not list(day_folder.glob("PersonA_2026*.mp4"))
    assert list(bin_folder.iterdir()) == []
    notes = note_lines(day_folder)
    assert not any(
        line.startswith(("FIXED", "MERGED", "RECYCLED", "COMPLETE"))
        for line in notes
    )
    assert any(
        "source time could not be verified" in line
        for line in result.summary.unfinished
    )
