"""Tests for ticket 01: source-time accounting in Daily Cleanup.

These tests prove that a healthy Clip's accounted time comes from its own
container declaration and exact picture presentation intervals, including the
held last picture's full display interval. They also cover sound-only extensions,
genuine recorder-stop tails, missing/unavailable evidence, and the single-Clip
and merged paths.
"""
import shutil
import subprocess
import sys
from fractions import Fraction
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

from core import test_seam
from core import bounded_capture
from core import cleanup_checks
from core import cleanup_engine
from core import clip_normalizer

from test_cleanup_engine import (
    DAY_FOLDER_NAME,
    EXIT_COMPLETE,
    EXIT_STOPPED,
    REBUILD_WRITES_NOTHING,
    FakeClock,
    FakeRecordingTool,
    make_engine,
    note_lines,
    write_clip,
)
from test_bounded_cleanup import FakeProcess


def test_ffprobe_path_is_a_sibling_or_bare_name():
    assert cleanup_engine.resolve_ffprobe_path("ffmpeg") == "ffprobe"
    complete = cleanup_engine.resolve_ffprobe_path(r"C:\tools\ffmpeg.exe")
    assert complete == r"C:\tools\ffprobe.exe"


def test_header_and_packet_evidence_parse_exact_decimal_and_ticks():
    header_text = (
        "stream|index=0|codec_type=video|time_base=1/1000|start_pts=0|"
        "start_time=0.000000|duration_ts=32267|duration=32.267000\n"
        "stream|index=1|codec_type=audio|time_base=1/48000|start_pts=0|"
        "start_time=0.000000|duration_ts=1548960|duration=32.270000\n"
        "format|start_time=0.000000|duration=32.270000\n"
    )
    header = cleanup_engine.parse_source_header(header_text)
    assert header.format_seen
    assert header.container_start == Fraction(0)
    assert header.container_duration == Fraction(3227, 100)
    assert header.video_time_base == Fraction(1, 1000)
    assert header.video_start == Fraction(0)
    assert header.video_duration == Fraction(32267, 1000)
    assert header.audio_start == Fraction(0)
    assert header.audio_duration == Fraction(3227, 100)

    packets = cleanup_engine.parse_source_packets(
        "packet|pts=0|duration=28367\n"
        "packet|pts=28367|duration=3900\n"
    )
    assert packets.seen
    assert packets.count == 2
    assert packets.min_start_ticks == 0
    assert packets.max_end_ticks == 32267
    assert packets.total_duration_ticks == 32267
    assert packets.gap_ticks == 0
    assert packets.overlap_ticks == 0
    assert not packets.unsafe


def test_malformed_and_truncated_packet_records_are_unsafe_not_zero():
    malformed = cleanup_engine.parse_source_packets(
        "packet|pts=0|duration=1000\npacket|pts=oops|duration=1000\n"
    )
    assert malformed.unsafe
    assert malformed.malformed

    reducer = cleanup_engine.SourcePacketsReducer()
    reducer.record("packet|pts=0|duration=1000", False)
    reducer.record("packet|pts=1000|duration=1000", True)
    truncated = reducer.facts()
    assert truncated.unsafe
    assert truncated.truncated


def _header(start, duration, video_start=0, video_tb=(1, 1000), audio=None):
    """Return a SourceHeaderEvidence with exact Fractions."""
    lines = [
        "stream|index=0|codec_type=video|time_base=%d/%d|start_pts=%d|"
        "start_time=%s|duration_ts=%d|duration=%s"
        % (
            video_tb[0],
            video_tb[1],
            int(Fraction(video_start) / Fraction(video_tb[0], video_tb[1])),
            f"{float(video_start):.6f}",
            int(Fraction(duration) / Fraction(video_tb[0], video_tb[1])),
            f"{float(duration):.6f}",
        )
    ]
    if audio is not None:
        a_start, a_duration = audio
        lines.append(
            "stream|index=1|codec_type=audio|time_base=1/1000|start_pts=%d|"
            "start_time=%s|duration_ts=%d|duration=%s"
            % (
                int(Fraction(a_start) * 1000),
                f"{float(a_start):.6f}",
                int(Fraction(a_duration) * 1000),
                f"{float(a_duration):.6f}",
            )
        )
    lines.append(
        "format|start_time=%s|duration=%s"
        % (f"{float(start):.6f}", f"{float(duration):.6f}")
    )
    return cleanup_engine.parse_source_header("\n".join(lines))


def _packets(intervals, tb=(1, 1000)):
    """Return SourcePacketsEvidence from (pts_seconds, duration_seconds)."""
    lines = []
    for pts, duration in intervals:
        lines.append(
            "packet|pts=%d|duration=%d"
            % (
                int(Fraction(pts) / Fraction(tb[0], tb[1])),
                int(Fraction(duration) / Fraction(tb[0], tb[1])),
            )
        )
    return cleanup_engine.parse_source_packets("\n".join(lines))


def _audio_packets(intervals, tb=(1, 1000)):
    return _packets(intervals, tb=tb)


def test_held_last_picture_extends_source_coverage_to_its_full_interval():
    header = _header(
        0,
        Fraction(3227, 100),
        video_tb=(1, 30000),
        audio=(0, Fraction(3227, 100)),
    )
    packets = _packets(
        [(0, Fraction(28366667, 1000000)), (Fraction(28366667, 1000000), Fraction(39, 10))],
        tb=(1, 30000),
    )
    timing = cleanup_checks.build_source_timing(
        header, packets, _audio_packets([(0, Fraction(3227, 100))])
    )

    assert timing.usable
    assert timing.declared == Fraction(3227, 100)
    assert timing.picture_end == Fraction(968, 30)
    assert timing.picture_span == Fraction(968, 30)
    assert timing.sound_only == Fraction(1, 300)
    assert timing.dead_tail == 0


def test_sound_only_extension_and_recorder_stop_tail_are_separate():
    header = _header(0, 15, audio=(0, 12))
    packets = _packets([(0, 10)])
    timing = cleanup_checks.build_source_timing(
        header, packets, _audio_packets([(0, 12)])
    )

    assert timing.usable
    assert timing.sound_only == 2
    assert timing.dead_tail == 3


def test_missing_and_contradictory_source_timing_is_unusable():
    good_header = _header(0, 10, audio=(0, 10))
    good_packets = _packets([(0, 10)])
    good_audio = _audio_packets([(0, 10)])

    no_declaration = cleanup_engine.parse_source_header(
        "stream|index=0|codec_type=video|time_base=1/1000|start_pts=0|"
        "start_time=0.000000|duration_ts=10000|duration=10.000000\n"
        "format|start_time=0.000000|duration=N/A\n"
    )
    assert not cleanup_checks.build_source_timing(
        no_declaration, good_packets, good_audio
    ).usable
    assert not cleanup_checks.build_source_timing(
        good_header, cleanup_engine.parse_source_packets(""), good_audio
    ).usable

    gap = _packets([(0, 4), (5, 5)])
    assert not cleanup_checks.build_source_timing(
        good_header, gap, good_audio
    ).usable
    overlap = _packets([(0, 6), (4, 6)])
    assert not cleanup_checks.build_source_timing(
        good_header, overlap, good_audio
    ).usable


def test_canceling_picture_gap_and_overlap_is_rejected_as_non_tiling():
    # The durations total the same as the span, but an overlap (0-4 and 2-4)
    # cancels a gap (4-6). It is still contradictory presentation timing.
    timing = cleanup_checks.build_source_timing(
        _header(0, 8, audio=(0, 8)),
        _packets([(0, 4), (2, 2), (6, 2)]),
        _audio_packets([(0, 8)]),
    )
    assert not timing.usable
    assert "gap" in timing.problem
    assert "overlap" in timing.problem


def test_small_picture_tiling_glitch_is_only_allowed_for_day_accounting():
    header = _header(0, 1, audio=(0, 1))
    # Two matching small gap/overlap pairs cancel in total duration; the
    # parity mismatch is 0.08 s, inside the picture-time tolerance.
    packets = _packets(
        [(0, Fraction(1, 2)), (Fraction(46, 100), Fraction(4, 100)),
         (Fraction(54, 100), Fraction(46, 100))],
        tb=(1, 1000),
    )
    exact = cleanup_checks.build_source_timing(
        header, packets, _audio_packets([(0, 1)])
    )
    assert not exact.usable
    assert "gap" in exact.problem and "overlap" in exact.problem
    accounting = cleanup_checks.build_source_timing(
        header,
        packets,
        _audio_packets([(0, 1)]),
        allow_small_picture_glitch=True,
    )
    assert accounting.usable, accounting.problem
    assert accounting.picture_span == 1


def test_day_check_reports_source_time_unverified_as_d7_and_keeps_old_d7_wording():
    base = dict(
        pictures=300,
        file_seconds=10.0 + cleanup_checks.SOUND_FRAME_SECONDS,
        picture_end_seconds=10.0,
        pieces=(cleanup_checks.PieceVerdict(pictures=300),),
        groups_joined=1,
        recorded_seconds=10.0,
        kept_seconds=10.0,
        missing_seconds=0.0,
        dead_tail_seconds=0.0,
        read_name="a.mp4",
        final_name="a.mp4",
    )
    unverified = cleanup_checks.DayMeasurement(
        **base, source_time_problem="'a.mp4': the declared span was missing"
    )
    verdict = cleanup_checks.check_day_file(unverified)
    assert not verdict.passed
    assert verdict.failed == "D7"
    assert "source time could not be verified" in verdict.reason

    short = cleanup_checks.DayMeasurement(
        **{**base, "recorded_seconds": Fraction(17, 2), "kept_seconds": Fraction(10)}
    )
    verdict = cleanup_checks.check_day_file(short)
    assert not verdict.passed
    assert verdict.failed == "D7"
    assert "against the day's 8.50" in verdict.reason

    sound_only = cleanup_checks.DayMeasurement(
        **{**base, "recorded_seconds": Fraction(15), "sound_only_seconds": Fraction(5)}
    )
    verdict = cleanup_checks.check_day_file(sound_only)
    assert verdict.passed


def test_d7_accepts_sound_only_exclusion_and_reports_it_when_it_fails():
    day = cleanup_checks.DayMeasurement(
        pictures=300,
        file_seconds=10.0 + cleanup_checks.SOUND_FRAME_SECONDS,
        picture_end_seconds=10.0,
        pieces=(cleanup_checks.PieceVerdict(pictures=300),),
        groups_joined=1,
        recorded_seconds=15.0,
        kept_seconds=10.0,
        sound_only_seconds=2.0,
        missing_seconds=0.0,
        dead_tail_seconds=0.0,
        read_name="a.mp4",
        final_name="a.mp4",
    )
    verdict = cleanup_checks.check_day_file(day)
    assert not verdict.passed
    assert verdict.failed == "D7"
    assert "sound-only" in verdict.reason


def test_exact_multi_clip_allowance_both_sides_and_with_sound_only():
    pieces = tuple(cleanup_checks.PieceVerdict(pictures=300) for _ in range(3))

    def day(**fields):
        settings = dict(
            pictures=900,
            file_seconds=30.0 + cleanup_checks.SOUND_FRAME_SECONDS,
            picture_end_seconds=30.0,
            pieces=pieces,
            groups_joined=1,
            recorded_seconds=Fraction(30),
            kept_seconds=Fraction(30),
            missing_seconds=Fraction(0),
            dead_tail_seconds=Fraction(0),
            sound_only_seconds=Fraction(0),
            read_name="a.mp4",
            final_name="a.mp4",
        )
        settings.update(fields)
        return cleanup_checks.DayMeasurement(**settings)

    allowed = Fraction(3, 30)
    assert cleanup_checks.check_day_file(
        day(kept_seconds=Fraction(30) + allowed)
    ).passed
    assert not cleanup_checks.check_day_file(
        day(kept_seconds=Fraction(30) + allowed + Fraction(1, 1000))
    ).passed
    assert cleanup_checks.check_day_file(
        day(recorded_seconds=Fraction(35), sound_only_seconds=Fraction(5) + allowed)
    ).passed
    failed = cleanup_checks.check_day_file(
        day(
            recorded_seconds=Fraction(35),
            sound_only_seconds=Fraction(5) + allowed + Fraction(1, 1000),
        )
    )
    assert not failed.passed and failed.failed == "D7"


def test_shorter_or_absent_sound_never_shortens_picture_coverage():
    picture_end = 10
    for audio in ((0, 5), None):
        timing = cleanup_checks.build_source_timing(
            _header(0, 10, audio=audio),
            _packets([(0, 10)]),
            _audio_packets([audio]) if audio is not None else None,
        )
        assert timing.usable
        assert timing.picture_span == picture_end
        assert timing.sound_only == 0
        assert timing.dead_tail == 0


def test_nonzero_and_negative_starts_align_on_the_source_clock():
    shifted = cleanup_checks.build_source_timing(
        _header(100, 10, video_start=100, audio=(100, 10)),
        _packets([(100, 10)]),
        _audio_packets([(100, 10)]),
    )
    assert shifted.usable
    assert shifted.picture_span == 10
    assert shifted.sound_only == 0
    assert shifted.dead_tail == 0

    negative = cleanup_checks.build_source_timing(
        _header(-1, 10, video_start=-1, audio=(-1, 10)),
        _packets([(-1, 10)]),
        _audio_packets([(-1, 10)]),
    )
    assert negative.usable
    assert negative.picture_span == 10
    assert negative.sound_only == 0
    assert negative.dead_tail == 0


def test_bounded_source_reducers_are_fixed_size_and_stream_split_records():
    header_command = cleanup_engine.build_source_header_command("ffmpeg", "a.mp4")
    packet_command = cleanup_engine.build_source_packets_command("ffmpeg", "a.mp4")
    assert isinstance(
        cleanup_engine.reducer_for_command(header_command),
        cleanup_engine.SourceHeaderReducer,
    )
    assert isinstance(
        cleanup_engine.reducer_for_command(packet_command),
        cleanup_engine.SourcePacketsReducer,
    )

    header_text = (
        "stream|index=0|codec_type=video|time_base=1/1000|start_pts=0|"
        "start_time=0.000000|duration_ts=10000|duration=10.000000\n"
        "stream|index=1|codec_type=audio|time_base=1/1000|start_pts=0|"
        "start_time=0.000000|duration_ts=9000|duration=9.000000\n"
        "format|start_time=0.000000|duration=10.000000\n"
    ).encode()
    chunks = [header_text[index:index + 7] for index in range(0, len(header_text), 7)]
    outcome = bounded_capture.run_bounded_command(
        header_command,
        reducer=cleanup_engine.reducer_for_command(header_command),
        spawn=lambda _command: FakeProcess(chunks),
    )
    header = cleanup_engine.source_header_from_outcome(outcome)
    assert header.container_duration == Fraction(10)
    assert header.video_time_base == Fraction(1, 1000)
    assert header.audio_duration == Fraction(9)

    packet_bytes = (
        b"packet|pts=0|duration=4000\npacket|pts=4000|duration=6000\n"
    )
    packet_chunks = [
        packet_bytes[index:index + 5]
        for index in range(0, len(packet_bytes), 5)
    ]
    packet_reducer = cleanup_engine.reducer_for_command(packet_command)
    outcome = bounded_capture.run_bounded_command(
        packet_command,
        reducer=packet_reducer,
        spawn=lambda _command: FakeProcess(packet_chunks),
    )
    packets = cleanup_engine.source_packets_from_outcome(outcome)
    assert packets.seen and packets.count == 2
    assert packets.max_end_ticks == 10000
    assert packets.gap_ticks == 0 and packets.overlap_ticks == 0
    assert packet_reducer.retained_bytes() < 2048

    # A clipped or interrupted report is unsafe and refuses as unavailable,
    # never becoming a measured zero.
    # Out-of-order B-frame-like records still tile cleanly; a canceling
    # overlap/gap pair is marked non-tiling from the fixed-size summary.
    out_of_order = cleanup_engine.parse_source_packets(
        "packet|pts=4000|duration=4000\npacket|pts=0|duration=4000\n"
    )
    assert not out_of_order.non_tiling
    canceling = cleanup_engine.parse_source_packets(
        "packet|pts=0|duration=4000\n"
        "packet|pts=2000|duration=2000\n"
        "packet|pts=6000|duration=2000\n"
    )
    assert canceling.non_tiling
    assert canceling.gap_ticks == 0 and canceling.overlap_ticks == 0

    clipped = bounded_capture.run_bounded_command(
        packet_command,
        reducer=cleanup_engine.reducer_for_command(packet_command),
        spawn=lambda _command: FakeProcess(
            [b"packet|pts=0|duration=1000\n" + b"x" * 20_000 + b"\n"]
        ),
    )
    with pytest.raises(cleanup_engine.EvidenceUnavailable):
        cleanup_engine.source_packets_from_outcome(clipped)
    interrupted = bounded_capture.run_bounded_command(
        header_command,
        reducer=cleanup_engine.reducer_for_command(header_command),
        spawn=lambda _command: FakeProcess(
            [header_text[:40]], error=OSError("pipe broke")
        ),
    )
    with pytest.raises(cleanup_engine.EvidenceUnavailable):
        cleanup_engine.source_header_from_outcome(interrupted)


def test_out_of_order_presentation_intervals_tile_cleanly_through_the_builder():
    header = _header(0, 10, audio=(0, 10))
    packets = cleanup_engine.parse_source_packets(
        "packet|pts=5000|duration=5000|flags=___\n"
        "packet|pts=0|duration=5000|flags=___\n"
    )
    timing = cleanup_checks.build_source_timing(
        header, packets, _audio_packets([(0, 10)])
    )
    assert timing.usable
    assert timing.picture_start == 0
    assert timing.picture_end == 10
    assert timing.picture_span == 10
    assert timing.picture_count == 2


def test_edit_list_discarded_packets_are_not_presented_picture_coverage():
    header = _header(0, 10, audio=(0, 10))
    packets = cleanup_engine.parse_source_packets(
        "packet|pts=-2000|duration=2000|flags=KD_\n"
        "packet|pts=-1000|duration=1000|flags=_D_\n"
        "packet|pts=0|duration=5000|flags=___\n"
        "packet|pts=5000|duration=5000|flags=___\n"
    )
    timing = cleanup_checks.build_source_timing(
        header, packets, _audio_packets([(0, 10)])
    )
    assert timing.usable
    assert timing.picture_start == 0
    assert timing.picture_end == 10
    assert timing.picture_span == 10
    assert timing.picture_count == 2
    assert packets.count == 2


def test_edit_list_discarded_sound_packets_are_not_presented_sound_coverage():
    header = _header(0, 10, audio=(0, 10))
    audio = cleanup_engine.parse_source_packets(
        "packet|pts=-1000|duration=1000|flags=KD_\n"
        "packet|pts=0|duration=10000|flags=___\n"
    )
    timing = cleanup_checks.build_source_timing(
        header, _packets([(0, 10)]), audio
    )
    assert timing.usable
    assert timing.sound_start == 0
    assert timing.sound_end == 10
    assert timing.sound_only == 0
    assert timing.dead_tail == 0
    assert audio.count == 1


def test_discarded_packets_do_not_hide_a_real_gap_within_presented_pictures():
    header = _header(0, 10, audio=(0, 10))
    packets = cleanup_engine.parse_source_packets(
        "packet|pts=-2000|duration=2000|flags=_D_\n"
        "packet|pts=0|duration=4000|flags=___\n"
        "packet|pts=5000|duration=5000|flags=___\n"
    )
    timing = cleanup_checks.build_source_timing(
        header, packets, _audio_packets([(0, 10)])
    )
    assert not timing.usable
    assert "gap" in timing.problem


@pytest.fixture
def day_folder(tmp_path):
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


def test_a_healthy_merged_day_with_a_held_last_picture_passes(
    day_folder, tool, bin_folder, clock
):
    person = day_folder / "Alif"
    person.mkdir()
    long_clip = write_clip(
        person,
        "Alif_260105_230000.mp4",
        tool,
        frames=968,
        seconds=32.266667,
    )
    second = write_clip(
        person,
        "Alif_260105_233000.mp4",
        tool,
        frames=300,
        seconds=10.0,
    )
    tool.source_timings[str(long_clip)] = {
        "duration": Fraction(3227, 100),
        "video_time_base": (1, 30000),
        "packets": [
            (0, Fraction(851, 30)),
            (Fraction(851, 30), Fraction(39, 10)),
        ],
        "audio": (0, Fraction(3227, 100)),
    }

    result = make_engine(day_folder, tool, bin_folder, clock).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    day_file = day_folder / "Alif_20260105_230000.mp4"
    assert day_file.is_file()
    assert second.is_file() is False


def test_a_healthy_rebuilt_single_clip_passes(
    day_folder, tool, bin_folder, clock
):
    person = day_folder / "Alif"
    person.mkdir()
    source = write_clip(
        person,
        "Alif_260105_231500.mp4",
        tool,
        frames=255,
        seconds=10.2,
        converted=306,
    )
    tool.shapes[str(source)] = clip_normalizer.PictureShape(640, 480)

    result = make_engine(day_folder, tool, bin_folder, clock).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert (day_folder / "Alif_20260105_231500.mp4").is_file()


def test_a_copied_single_clip_keeps_its_native_source_picture_time(
    day_folder, tool, bin_folder, clock
):
    person = day_folder / "Alif"
    person.mkdir()
    source = write_clip(
        person,
        "Alif_260105_231500.mp4",
        tool,
        frames=300,
        seconds=10.0,
    )
    # The ordinary decode still says 10.0 s, while the source's own presented
    # pictures reach 10.2 s. The kept picture time must be the native 10.2 s,
    # not the 30-fps grid duration.
    tool.source_timings[str(source)] = {
        "duration": Fraction(102, 10),
        "video_time_base": (1, 1000),
        "packets": [(0, Fraction(102, 10))],
        "audio": (0, Fraction(102, 10)),
    }

    result = make_engine(day_folder, tool, bin_folder, clock).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert (day_folder / "Alif_20260105_231500.mp4").is_file()


def test_sound_only_extension_and_genuine_stop_are_both_accounted(
    day_folder, tool, bin_folder, clock
):
    person = day_folder / "Alif"
    person.mkdir()
    source = write_clip(
        person,
        "Alif_260105_231500.mp4",
        tool,
        frames=300,
        seconds=10.0,
    )
    tool.source_timings[str(source)] = {
        "duration": 15,
        "packets": [(0, 10)],
        "audio": (0, 12),
    }

    result = make_engine(day_folder, tool, bin_folder, clock).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason


def test_retimed_grid_extension_is_not_counted_twice_against_sound_only(
    day_folder, tool, bin_folder, clock
):
    # A Clip with a long sound-only tail and a tiny final picture packet: the
    # 30 fps grid extends the kept picture past its native end. That overlap
    # belongs to the kept picture, not to the sound-only tail left out.
    person = day_folder / "Alif"
    person.mkdir()
    source = write_clip(
        person,
        "Alif_260105_231500.mp4",
        tool,
        frames=41,
        seconds=14.699011,
        converted=448,
    )
    tool.shapes[str(source)] = clip_normalizer.PictureShape(640, 360)
    tool.source_timings[str(source)] = {
        "duration": 44.919667,
        "video_time_base": (1, 90000),
        "packets": [(0, 14.699011)],
        "audio": (0, 44.919667),
    }

    result = make_engine(day_folder, tool, bin_folder, clock).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert (day_folder / "Alif_20260105_231500.mp4").is_file()
    assert not source.exists()


def test_declaration_shorter_than_coverage_still_fails_d7_normally(
    day_folder, tool, bin_folder, clock
):
    person = day_folder / "Alif"
    person.mkdir()
    source = write_clip(
        person,
        "Alif_260105_231500.mp4",
        tool,
        frames=300,
        seconds=10.0,
    )
    tool.declared[str(source)] = 8.5

    result = make_engine(day_folder, tool, bin_folder, clock).run()

    assert result.exit_code == EXIT_STOPPED
    assert source.is_file()
    reason = result.summary.unfinished[0]
    assert "the day file's own numbers do not add up" in reason
    assert "against the day's 8.50" in reason
    assert not list(day_folder.glob("Alif_2026*.mp4"))


def test_edit_list_discarded_packets_pass_through_normal_cleanup(
    day_folder, tool, bin_folder, clock
):
    person = day_folder / "Alif"
    person.mkdir()
    source = write_clip(
        person,
        "Alif_260105_231500.mp4",
        tool,
        frames=300,
        seconds=10.0,
    )
    tool.source_timings[str(source)] = {
        "duration": 10,
        "video_time_base": (1, 1000),
        "packets": [(0, 10)],
        "audio": (0, 10),
    }
    original = tool.__call__

    def with_discarded_packet(command):
        outcome = original(command)
        if (
            "-show_entries" in command
            and command[command.index("-show_entries") + 1].startswith("packet=")
            and "-select_streams" in command
            and command[command.index("-select_streams") + 1] == "v:0"
            and command[-1] == str(source)
        ):
            return test_seam.LegacyCommandOutcome(
                0,
                "packet|pts=-1000|duration=1000|flags=KD_\n"
                + outcome.output,
            )
        return outcome

    result = make_engine(
        day_folder, tool, bin_folder, clock, runner=with_discarded_packet
    ).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert (day_folder / "Alif_20260105_231500.mp4").is_file()
    assert source.is_file() is False


def test_refused_source_gap_names_the_original_and_leaves_it_intact(
    day_folder, tool, bin_folder, clock
):
    person = day_folder / "Alif"
    person.mkdir()
    source = write_clip(
        person,
        "Alif_260105_231500.mp4",
        tool,
        frames=300,
        seconds=10.0,
    )
    tool.source_timings[str(source)] = {
        "duration": 10,
        "packets": [(0, 4), (5, 5)],
        "audio": (0, 10),
    }
    before = source.read_bytes()

    result = make_engine(day_folder, tool, bin_folder, clock).run()

    assert result.exit_code == EXIT_STOPPED
    assert source.is_file()
    assert source.read_bytes() == before
    assert not list(day_folder.glob("Alif_2026*.mp4"))
    assert not list(bin_folder.iterdir())
    unfinished = result.summary.unfinished[0]
    assert source.name in unfinished
    assert "source time could not be verified" in unfinished
    notes = note_lines(day_folder)
    assert not any(
        line.startswith(("LOST", "EMPTY")) for line in notes
    )


def test_material_source_discrepancy_fails_d7_without_promotion(
    day_folder, tool, bin_folder, clock
):
    person = day_folder / "Alif"
    person.mkdir()
    source = write_clip(
        person,
        "Alif_260105_231500.mp4",
        tool,
        frames=300,
        seconds=10.0,
    )
    tool.source_timings[str(source)] = {
        "duration": 10,
        "packets": [(0, 4), (5, 5)],
        "audio": (0, 10),
    }

    result = make_engine(day_folder, tool, bin_folder, clock).run()

    assert result.exit_code == EXIT_STOPPED
    assert source.is_file()
    assert "source time could not be verified" in result.summary.unfinished[0]
    assert not list(person.glob(cleanup_engine.TEMP_PREFIX + "*"))


@pytest.mark.parametrize("problem", ["failed", "timeout", "malformed"])
def test_unavailable_source_timing_is_not_healed_or_promoted(
    problem, day_folder, tool, bin_folder, clock
):
    person = day_folder / "Alif"
    person.mkdir()
    source = write_clip(
        person,
        "Alif_260105_231500.mp4",
        tool,
        frames=300,
        seconds=10.0,
    )

    def bad_probe(command, problem=problem):
        entries = (
            command[command.index("-show_entries") + 1]
            if "-show_entries" in command
            else ""
        )
        # Fail the packet proof that source-time verification needs; the header
        # read is also the presentation-clock probe, so leave it answering.
        if "packet=" not in entries:
            return tool(command)
        if problem == "failed":
            return test_seam.LegacyCommandOutcome(1, "probe failed")
        if problem == "timeout":
            raise TimeoutError("probe timed out")
        return test_seam.LegacyCommandOutcome(
            0, "packet|pts=bad|duration=1000\n"
        )

    result = make_engine(
        day_folder, tool, bin_folder, clock, runner=bad_probe
    ).run()

    assert result.exit_code == EXIT_STOPPED
    assert source.is_file()
    assert "source time could not be verified" in result.summary.unfinished[0]
    assert not list(day_folder.glob("Alif_2026*.mp4"))
    assert not any("-err_detect" in command for command in tool.commands)
    assert not any(
        "-f" in command and command[command.index("-f") + 1] == "segment"
        for command in tool.commands
    )
    assert not any("SALVAGED" in line for line in note_lines(day_folder))


def test_direct_picture_rescue_does_not_hide_healthy_time_disagreement(
    day_folder, tool, bin_folder, clock
):
    person = day_folder / "Alif"
    person.mkdir()
    healthy = write_clip(
        person,
        "Alif_260105_230000.mp4",
        tool,
        frames=300,
        seconds=10.0,
    )
    tool.declared[str(healthy)] = 8.5
    voice = write_clip(
        person,
        "Alif_260105_233000.mp4",
        tool,
        frames=0,
        seconds=10.0,
    )
    tool.pictureless.add(str(voice))
    tool.peaks[str(voice)] = -20.0

    result = make_engine(day_folder, tool, bin_folder, clock).run()

    assert result.exit_code == EXIT_STOPPED
    assert healthy.is_file()
    assert not list(day_folder.glob("Alif_2026*.mp4"))
    # Windows picture-first omits the voice-only Clip entirely, so the healthy
    # Clip's own 10.00 s picture span is compared with its 8.50 s declaration.
    assert "against the day's 8.50" in result.summary.unfinished[0]


def test_a_lost_clip_does_not_hide_another_healthy_clips_missing_proof(
    day_folder, tool, bin_folder, clock
):
    person = day_folder / "Alif"
    person.mkdir()
    healthy = write_clip(
        person,
        "Alif_260105_230000.mp4",
        tool,
        frames=300,
        seconds=10.0,
    )
    lost = write_clip(
        person,
        "Alif_260105_233000.mp4",
        tool,
        frames=300,
        seconds=10.0,
    )
    del tool.media[str(lost)]
    tool.source_timings[str(healthy)] = {
        "duration": 10,
        "packets": [],
        "audio": (0, 10),
    }
    original_call = tool.__call__

    def no_packets(command):
        if "-show_entries" in command:
            entries = command[command.index("-show_entries") + 1]
            if "packet=" in entries and command[-1] == str(healthy):
                return test_seam.LegacyCommandOutcome(0, "")
        return original_call(command)

    result = make_engine(
        day_folder, tool, bin_folder, clock, runner=no_packets
    ).run()

    assert result.exit_code == EXIT_STOPPED
    assert healthy.is_file()
    assert "source time could not be verified" in result.summary.unfinished[0]


def test_out_of_span_picture_timing_is_rejected_and_valid_shapes_stay_usable():
    header = _header(0, 10, audio=(0, 10))
    audio = _audio_packets([(0, 10)])

    before_origin = cleanup_checks.build_source_timing(
        header, _packets([(-1, 10)]), audio
    )
    assert not before_origin.usable
    assert "before" in before_origin.problem

    shifted_late = cleanup_checks.build_source_timing(
        header, _packets([(2, 10)]), audio
    )
    assert not shifted_late.usable
    assert "does not line up" in shifted_late.problem

    # Declaration shorter than coverage at the origin stays a numeric D7 case.
    shorter = cleanup_checks.build_source_timing(
        _header(0, 8, audio=(0, 10)),
        _packets([(0, 10)]),
        _audio_packets([(0, 10)]),
    )
    assert shorter.usable
    assert shorter.picture_span == 10
    assert shorter.sound_only == 0
    assert shorter.dead_tail == 0

    # A late start that ends at/before the declared end is a shortfall, not
    # a contradiction and not an invented tail.
    late = cleanup_checks.build_source_timing(
        _header(0, 10, audio=(2, 8)),
        _packets([(2, 8)]),
        _audio_packets([(2, 8)]),
    )
    assert late.usable
    assert late.picture_span == 8
    assert late.sound_only == 0
    assert late.dead_tail == 0


def test_sound_overrun_is_rejected_but_origin_short_declaration_stays_numeric():
    overrun = cleanup_checks.build_source_timing(
        _header(0, 10, audio=(0, 12)),
        _packets([(0, 10)]),
        _audio_packets([(0, 12)]),
    )
    assert not overrun.usable
    assert "sound timing runs past" in overrun.problem

    shorter = cleanup_checks.build_source_timing(
        _header(0, 8, audio=(0, 10)),
        _packets([(0, 10)]),
        _audio_packets([(0, 10)]),
    )
    assert shorter.usable
    assert shorter.picture_span == 10
    assert shorter.sound_only == 0
    assert shorter.dead_tail == 0


def test_ffprobe_bracketed_container_warnings_are_not_malformed_records():
    header_text = (
        "[mov,mp4,m4a,3gp,3g2,mj2 @ 0x1] stream 1, missing mandatory atoms, "
        "broken header\n"
        "stream|index=0|codec_type=video|time_base=1/1000|start_pts=0|"
        "start_time=0.000000|duration_ts=1000|duration=1.000000\n"
        "format|start_time=0.000000|duration=1.000000\n"
    )
    header = cleanup_engine.parse_source_header(header_text)
    assert not header.malformed
    assert header.format_seen
    packets = cleanup_engine.parse_source_packets(
        "[mov,mp4,m4a,3gp,3g2,mj2 @ 0x1] warning\n"
        "packet|pts=0|duration=1000\n"
    )
    assert not packets.malformed
    assert packets.count == 1


def test_aac_encoder_padding_past_declared_span_is_not_extra_sound():
    padding = Fraction(1024, 48000)
    timing = cleanup_checks.build_source_timing(
        _header(0, 10, audio=(0, 10)),
        _packets([(0, 10)]),
        _audio_packets([(0, 10 + padding)]),
    )
    assert timing.usable
    assert timing.picture_span == 10
    assert timing.sound_only == 0
    assert timing.dead_tail == 0


def test_android_source_timing_uses_packet_span_when_header_duration_is_missing(
    tmp_path,
):
    header_text = (
        "stream|index=0|codec_type=video|time_base=1/1000|start_pts=0|"
        "start_time=0.000000|duration_ts=10000|duration=10.000000\n"
        "stream|index=1|codec_type=audio|time_base=1/1000|start_pts=0|"
        "start_time=0.000000|duration_ts=10000|duration=10.000000\n"
        "format|start_time=0.000000|duration=N/A\n"
    )
    path = tmp_path / "source.mp4"
    path.write_bytes(b"x")

    def run_android():
        replies = [
            test_seam.LegacyCommandOutcome(0, header_text),
            test_seam.LegacyCommandOutcome(0, "packet|pts=0|duration=10000\n"),
            test_seam.LegacyCommandOutcome(0, "packet|pts=0|duration=10000\n"),
        ]
        engine = object.__new__(cleanup_engine.DayCleanup)
        engine._file_ops = object()
        engine._tool_path = "ffmpeg"
        engine._source_timings = {}
        engine._run = lambda _command: replies.pop(0)
        return engine._source_timing(str(path))

    timing = run_android()
    assert timing.usable
    assert timing.declared == Fraction(10)

    replies = [
        test_seam.LegacyCommandOutcome(0, header_text),
        test_seam.LegacyCommandOutcome(0, "packet|pts=0|duration=10000\n"),
        test_seam.LegacyCommandOutcome(0, "packet|pts=0|duration=10000\n"),
    ]
    windows = object.__new__(cleanup_engine.DayCleanup)
    windows._file_ops = None
    windows._tool_path = "ffmpeg"
    windows._source_timings = {}
    windows._run = lambda _command: replies.pop(0)
    assert not windows._source_timing(str(path)).usable


def test_independent_audio_packets_override_rounded_header_sound_duration():
    timing = cleanup_checks.build_source_timing(
        _header(0, 15, audio=(0, Fraction(21, 2))),
        _packets([(0, 10)]),
        _audio_packets([(0, 12)]),
    )
    assert timing.usable
    assert timing.sound_end == 12
    assert timing.sound_only == 2
    assert timing.dead_tail == 3


def test_audio_packet_timing_missing_bad_or_non_tiling_is_unavailable():
    header = _header(0, 10, audio=(0, 10))
    picture = _packets([(0, 10)])

    missing = cleanup_checks.build_source_timing(header, picture)
    assert not missing.usable
    assert "sound packet timing" in missing.problem

    empty = cleanup_checks.build_source_timing(
        header, picture, _audio_packets([])
    )
    assert not empty.usable
    android_empty = cleanup_checks.build_source_timing(
        header,
        picture,
        _audio_packets([]),
        allow_empty_sound_packets=True,
    )
    assert android_empty.usable
    assert android_empty.picture_end == 10
    assert android_empty.sound_end is None

    malformed = cleanup_engine.parse_source_packets(
        "packet|pts=bad|duration=1000\n"
    )
    assert not cleanup_checks.build_source_timing(
        header, picture, malformed
    ).usable

    canceling_audio = cleanup_checks.build_source_timing(
        _header(0, 8, audio=(0, 8)),
        _packets([(0, 8)]),
        _audio_packets([(0, 4), (2, 2), (6, 2)]),
    )
    assert not canceling_audio.usable
    assert "gap" in canceling_audio.problem
    assert "overlap" in canceling_audio.problem

    priming = cleanup_checks.build_source_timing(
        _header(0, 2, audio=(0, 2)),
        _packets([(0, 2)]),
        _audio_packets([(-0.1, 2.1)]),
    )
    assert priming.usable
    assert priming.sound_start == Fraction(-1, 10)
    assert priming.sound_end == 2
    assert priming.sound_only == 0
    assert priming.dead_tail == 0


def test_a_lost_sibling_does_not_hide_healthy_accounting_disagreement(
    day_folder, tool, bin_folder, clock
):
    person = day_folder / "Alif"
    person.mkdir()
    healthy = write_clip(
        person,
        "Alif_260105_230000.mp4",
        tool,
        frames=300,
        seconds=10.0,
    )
    tool.declared[str(healthy)] = 8.5
    lost = write_clip(
        person,
        "Alif_260105_233000.mp4",
        tool,
        frames=300,
        seconds=10.0,
    )
    del tool.media[str(lost)]
    tool.rebuilds[str(lost)] = REBUILD_WRITES_NOTHING

    result = make_engine(day_folder, tool, bin_folder, clock).run()

    assert result.exit_code == EXIT_STOPPED
    assert healthy.is_file() and lost.is_file()
    assert not list(day_folder.glob("Alif_2026*.mp4"))
    sentence = result.summary.unfinished[0]
    assert "own numbers do not add up" in sentence
    assert "against the day's 8.50" in sentence
    assert any(line.startswith("LOST") for line in note_lines(day_folder))


def test_a_balanced_day_with_a_lost_sibling_still_passes(
    day_folder, tool, bin_folder, clock
):
    person = day_folder / "Alif"
    person.mkdir()
    healthy = write_clip(
        person,
        "Alif_260105_230000.mp4",
        tool,
        frames=300,
        seconds=10.0,
    )
    lost = write_clip(
        person,
        "Alif_260105_233000.mp4",
        tool,
        frames=300,
        seconds=10.0,
    )
    del tool.media[str(lost)]
    tool.rebuilds[str(lost)] = REBUILD_WRITES_NOTHING

    result = make_engine(day_folder, tool, bin_folder, clock).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert (day_folder / "Alif_20260105_230000.mp4").is_file()
    assert lost.is_file()


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="no recording tool on this machine",
)
def test_real_ffprobe_source_timing_reads_a_generated_clip(tmp_path):
    clip = tmp_path / "clip.mp4"
    subprocess.run(
        [
            shutil.which("ffmpeg"),
            "-v", "error", "-y",
            "-f", "lavfi",
            "-i", "testsrc=size=160x90:rate=25:duration=2",
            "-f", "lavfi",
            "-i", "sine=frequency=440:sample_rate=48000:duration=2",
            "-c:v", "libx264", "-preset", "ultrafast",
            "-c:a", "aac", "-shortest",
            str(clip),
        ],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    header_command = cleanup_engine.build_source_header_command(
        shutil.which("ffmpeg"), str(clip)
    )
    packet_command = cleanup_engine.build_source_packets_command(
        shutil.which("ffmpeg"), str(clip)
    )
    audio_command = cleanup_engine.build_source_audio_packets_command(
        shutil.which("ffmpeg"), str(clip)
    )
    header_outcome = bounded_capture.run_bounded_command(
        header_command,
        reducer=cleanup_engine.reducer_for_command(header_command),
    )
    packet_outcome = bounded_capture.run_bounded_command(
        packet_command,
        reducer=cleanup_engine.reducer_for_command(packet_command),
    )
    audio_outcome = bounded_capture.run_bounded_command(
        audio_command,
        reducer=cleanup_engine.reducer_for_command(audio_command),
    )
    header = cleanup_engine.source_header_from_outcome(header_outcome)
    packets = cleanup_engine.source_packets_from_outcome(packet_outcome)
    audio_packets = cleanup_engine.source_packets_from_outcome(audio_outcome)
    timing = cleanup_checks.build_source_timing(header, packets, audio_packets)

    assert timing.usable
    assert Fraction(19, 10) <= timing.declared <= Fraction(21, 10)
    assert abs(timing.picture_seconds - 2.0) < 0.05
    assert timing.sound_only < Fraction(1, 10)
    assert timing.dead_tail < Fraction(1, 10)


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="no recording tool on this machine",
)
def test_real_ffprobe_ignores_edit_list_discarded_packets_and_b_frame_order(tmp_path):
    source = tmp_path / "source.mp4"
    trimmed = tmp_path / "trimmed.mp4"
    subprocess.run(
        [
            shutil.which("ffmpeg"),
            "-v", "error", "-y",
            "-f", "lavfi",
            "-i", "testsrc=size=160x90:rate=30:duration=2",
            "-f", "lavfi",
            "-i", "sine=frequency=440:sample_rate=48000:duration=2",
            "-c:v", "libx264", "-bf", "2", "-preset", "ultrafast",
            "-c:a", "aac", "-shortest",
            str(source),
        ],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    subprocess.run(
        [
            shutil.which("ffmpeg"),
            "-v", "error", "-y",
            "-ss", "0.5", "-i", str(source),
            "-c", "copy",
            str(trimmed),
        ],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    header_command = cleanup_engine.build_source_header_command(
        shutil.which("ffmpeg"), str(trimmed)
    )
    packet_command = cleanup_engine.build_source_packets_command(
        shutil.which("ffmpeg"), str(trimmed)
    )
    audio_command = cleanup_engine.build_source_audio_packets_command(
        shutil.which("ffmpeg"), str(trimmed)
    )
    header = cleanup_engine.source_header_from_outcome(
        bounded_capture.run_bounded_command(
            header_command, reducer=cleanup_engine.reducer_for_command(header_command)
        )
    )
    packets = cleanup_engine.source_packets_from_outcome(
        bounded_capture.run_bounded_command(
            packet_command, reducer=cleanup_engine.reducer_for_command(packet_command)
        )
    )
    audio_packets = cleanup_engine.source_packets_from_outcome(
        bounded_capture.run_bounded_command(
            audio_command, reducer=cleanup_engine.reducer_for_command(audio_command)
        )
    )
    timing = cleanup_checks.build_source_timing(header, packets, audio_packets)

    assert not packets.non_tiling
    assert packets.min_start_ticks >= 0
    assert timing.usable
    assert timing.picture_start == 0
    assert timing.picture_span > 0
    assert timing.picture_span <= timing.declared
    assert timing.sound_only == 0
    assert timing.dead_tail == 0
