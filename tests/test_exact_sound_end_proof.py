"""Ticket 04: exact presented endpoints and the read-only single-Clip proof.

The pure cases build bounded ffprobe header and packet facts directly. The
engine cases use the shared fake recording tool and temporary folders only; no
real recordings are opened or changed.
"""
import os
import sys
from fractions import Fraction
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

from core import cleanup_checks
from core import cleanup_engine
from core import test_seam
from core.cleanup_engine import (
    DAY_NOTE_NAME,
    EXIT_COMPLETE,
    EXIT_STOPPED,
    TEMP_PREFIX,
)

from test_cleanup_engine import (
    DAY_FOLDER_NAME,
    FakeClock,
    FakeRecordingTool,
    make_engine,
    note_lines,
    ready_index_check,
    snapshot,
    write_clip,
)


# ---------------------------------------------------------------------------
# Exact probe-fact builders
# ---------------------------------------------------------------------------

def _decimal(value):
    value = Fraction(value)
    sign = "-" if value < 0 else ""
    value = abs(value)
    denominator = value.denominator
    twos = fives = 0
    while denominator % 2 == 0:
        denominator //= 2
        twos += 1
    while denominator % 5 == 0:
        denominator //= 5
        fives += 1
    if denominator != 1:
        text = f"{float(value):.12f}".rstrip("0").rstrip(".")
        return sign + (text or "0")
    places = max(twos, fives)
    scaled = value.numerator * (10 ** places) // value.denominator
    digits = str(scaled).rjust(places + 1, "0")
    if places:
        digits = digits[:-places] + "." + digits[-places:]
    return sign + digits


def _header(
    *,
    start=0,
    duration=10,
    video_start=None,
    video_duration=10,
    video_tb=Fraction(1, 30_000),
    audio=(0, 10),
    audio_tb=Fraction(1, 48_000),
    sample_rate=48_000,
    missing_video_duration=False,
    missing_audio=False,
):
    start = Fraction(start)
    duration = Fraction(duration)
    video_start = start if video_start is None else Fraction(video_start)
    video_duration = Fraction(video_duration)
    lines = [
        "stream|index=0|codec_type=video|time_base=%d/%d|start_pts=%d|"
        "start_time=%s|duration_ts=%s|duration=%s"
        % (
            video_tb.numerator,
            video_tb.denominator,
            int(video_start / video_tb),
            _decimal(video_start),
            "N/A" if missing_video_duration else int(video_duration / video_tb),
            "N/A" if missing_video_duration else _decimal(video_duration),
        )
    ]
    if audio is not None and not missing_audio:
        audio_start, audio_duration = (Fraction(item) for item in audio)
        lines.append(
            "stream|index=1|codec_type=audio|sample_rate=%d|time_base=%d/%d|"
            "start_pts=%d|start_time=%s|duration_ts=%d|duration=%s"
            % (
                sample_rate,
                audio_tb.numerator,
                audio_tb.denominator,
                int(audio_start / audio_tb),
                _decimal(audio_start),
                int(audio_duration / audio_tb),
                _decimal(audio_duration),
            )
        )
    lines.append(
        "format|start_time=%s|duration=%s"
        % (_decimal(start), _decimal(duration))
    )
    return cleanup_engine.parse_source_header("\n".join(lines))


def _packets_from_ticks(intervals, time_base):
    lines = []
    for item in intervals:
        if len(item) == 2:
            pts, duration = item
            flags = ""
        else:
            pts, duration, flags = item
        lines.append(
            "packet|pts=%d|duration=%d%s"
            % (
                int(pts),
                int(duration),
                f"|flags={flags}" if flags else "",
            )
        )
    return cleanup_engine.parse_source_packets("\n".join(lines))


def _seconds_packets(intervals, time_base):
    return _packets_from_ticks(
        [
            (Fraction(pts) / time_base, Fraction(duration) / time_base)
            for pts, duration in intervals
        ],
        time_base,
    )


def _grid_ticks(count, time_base, start=0, rate=30):
    """Return (pts_ticks, duration_ticks) using rounded grid endpoints."""
    base = int(Fraction(start) / time_base)
    period = Fraction(1, rate) / time_base
    intervals = []
    for index in range(count):
        start_tick = base + int(round(index * period))
        end_tick = base + int(round((index + 1) * period))
        intervals.append((start_tick, end_tick - start_tick))
    return intervals


def _native_facts(
    *,
    count=300,
    seconds=10,
    audio_seconds=10,
    origin=0,
    time_base=Fraction(1, 30_000),
):
    seconds = Fraction(seconds)
    audio_seconds = Fraction(audio_seconds)
    origin = Fraction(origin)
    header = _header(
        start=origin,
        duration=max(seconds, audio_seconds),
        video_start=origin,
        video_duration=seconds,
        video_tb=time_base,
        audio=(origin, audio_seconds),
    )
    video = _packets_from_ticks(
        _grid_ticks(count, time_base, start=origin), time_base
    )
    audio = _seconds_packets([(origin, audio_seconds)], Fraction(1, 48_000))
    return header, video, audio


def _exact_available(difference_microseconds=0, route="native"):
    base = Fraction(10)
    return cleanup_checks.ExactEndpoints(
        available=True,
        route=route,
        picture_start=Fraction(0),
        picture_end=base,
        sound_start=Fraction(0),
        sound_end=base + Fraction(difference_microseconds, 1_000_000),
        picture_count=300,
    )


# ---------------------------------------------------------------------------
# Pure exact evidence
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "origin", [Fraction(100), Fraction(401, 4), Fraction(-3)]
)
def test_exact_builder_keeps_nonzero_and_negative_origins_exact(origin):
    header, video, audio = _native_facts(origin=origin)

    exact = cleanup_checks.build_exact_endpoints(header, video, audio, context=cleanup_checks.ExactProofContext(route=cleanup_checks.EXACT_ROUTE_NATIVE, decoded_picture_count=300, decoded_picture_seconds=10.0, decoded_sound_seconds=10.0))

    assert exact.available, exact.problem
    # Both streams keep the same one clock origin, and the signed difference
    # does not depend on zeroing either stream.
    assert exact.picture_start == origin
    assert exact.sound_start == origin
    assert exact.picture_end == origin + 10
    assert exact.sound_end == origin + 10
    assert exact.sound_samples == 480_000
    assert exact.difference_microseconds == 0


def test_exact_builder_applies_discards_priming_and_origins_once():
    # 29 pictures starting 0.011979 s into the movie, with the sound stream's
    # discarded priming packet before the movie origin.
    video_tb = Fraction(1, 15_360)
    header = cleanup_engine.parse_source_header(
        "\n".join([
            "stream|index=0|codec_type=video|time_base=1/15360|start_pts=184|"
            "start_time=0.011979|duration_ts=14848|duration=0.966667",
            "stream|index=1|codec_type=audio|sample_rate=48000|"
            "time_base=1/48000|start_pts=0|start_time=0|duration_ts=46080|"
            "duration=0.960000",
            "format|start_time=0|duration=0.978646",
        ])
    )
    video_intervals = [(184 + index * 512, 512) for index in range(29)]
    video = _packets_from_ticks(video_intervals, video_tb)
    audio_intervals = [(-1024, 1024, "KD_")] + [(index * 1024, 1024) for index in range(45)]
    audio = _packets_from_ticks(audio_intervals, Fraction(1, 48_000))

    exact = cleanup_checks.build_exact_endpoints(header, video, audio, context=cleanup_checks.ExactProofContext(route=cleanup_checks.EXACT_ROUTE_NATIVE, decoded_picture_count=29, decoded_picture_seconds=14848 / 15_360, decoded_sound_seconds=0.96))

    assert exact.available, exact.problem
    # The origin is already in the packet ticks: adding the header start again
    # would move the picture end a second time.
    assert exact.picture_start == Fraction(184, 15_360)
    assert exact.picture_end == Fraction(15032, 15_360)
    assert exact.sound_start == 0
    assert exact.sound_end == Fraction(46_080, 48_000)
    assert exact.picture_count == 29
    assert exact.sound_samples == 46_080


def test_exact_builder_accepts_the_one_period_progress_end_of_a_real_clip():
    # A real recorder Clip starts its picture stream at 0.021354 s and its
    # decoder progress end reports one whole picture period past the
    # stream-relative span. The exact packet intervals and frame count agree,
    # so the one-period progress end must be accepted while any in-between
    # drift still holds.
    header, video, audio = _native_facts()
    period = Fraction(1, 30)
    context = cleanup_checks.ExactProofContext(
        route=cleanup_checks.EXACT_ROUTE_NATIVE,
        decoded_picture_count=300,
        decoded_picture_seconds=float(Fraction(10) + period),
        decoded_sound_seconds=10.0,
    )
    exact = cleanup_checks.build_exact_endpoints(
        header, video, audio, context=context
    )
    assert exact.available, exact.problem

    in_between = cleanup_checks.ExactProofContext(
        route=cleanup_checks.EXACT_ROUTE_NATIVE,
        decoded_picture_count=300,
        decoded_picture_seconds=10.0 + float(period) / 2,
        decoded_sound_seconds=10.0,
    )
    assert not cleanup_checks.build_exact_endpoints(
        header, video, audio, context=in_between
    ).available


def test_exact_builder_rejects_missing_and_contradictory_evidence():
    header, video, audio = _native_facts()

    missing_duration = _header(
        start=0, duration=10, video_start=0, video_duration=10, audio=(0, 10)
    )
    # A container declaration of N/A is parsed as absent, never guessed.
    missing_duration = cleanup_engine.parse_source_header(
        "\n".join([
            "stream|index=0|codec_type=video|time_base=1/30000|start_pts=0|"
            "start_time=0|duration_ts=300000|duration=10",
            "stream|index=1|codec_type=audio|sample_rate=48000|"
            "time_base=1/48000|start_pts=0|start_time=0|duration_ts=480000|"
            "duration=10",
            "format|start_time=0|duration=N/A",
        ])
    )
    assert not cleanup_checks.build_exact_endpoints(missing_duration, video, audio, context=cleanup_checks.ExactProofContext(decoded_picture_count=300)).available

    malformed = cleanup_engine.parse_source_packets(
        "packet|pts=0|duration=N/A\n"
    )
    assert not cleanup_checks.build_exact_endpoints(
        header, malformed, audio
    ).available

    gap = _packets_from_ticks(
        [(0, 1000), (2000, 1000)] + _grid_ticks(298, Fraction(1, 30_000), start=Fraction(3000, 30_000)),
        Fraction(1, 30_000),
    )
    assert not cleanup_checks.build_exact_endpoints(
        header, gap, audio
    ).available

    missing_stream_duration = _header(
        start=0,
        duration=10,
        video_start=0,
        video_duration=10,
        audio=(0, 10),
        missing_video_duration=True,
    )
    assert "final duration" in cleanup_checks.build_exact_endpoints(
        missing_stream_duration, video, audio
    ).problem

    assert not cleanup_checks.build_exact_endpoints(header, video, audio, context=cleanup_checks.ExactProofContext(decoded_picture_count=299, decoded_picture_seconds=10.0, decoded_sound_seconds=10.0)).available

    assert not cleanup_checks.build_exact_endpoints(header, video, audio, context=cleanup_checks.ExactProofContext(decoded_picture_count=300, decoded_picture_seconds=10.0 + 0.001, decoded_sound_seconds=10.0)).available

    assert not cleanup_checks.build_exact_endpoints(header, video, audio, context=cleanup_checks.ExactProofContext(decoded_picture_count=300, decoded_picture_seconds=10.0, decoded_sound_seconds=9.999)).available

    sound_only_header = _header(audio=None)
    assert not cleanup_checks.build_exact_endpoints(
        sound_only_header, video, None
    ).available


def test_adopted_retimed_proof_uses_admitted_counts_and_holds_without_them():
    tool = FakeRecordingTool()
    path = r"Z:\\adopted-retimed.mp4"
    tool.media[path] = (300, 10.0)
    tool.converted[path] = 300
    admitted = cleanup_checks.AdmittedExactBasis(
        native_count=250,
        converted_count=300,
        converted_count_proved=True,
        coverage_seconds=10.0,
    )
    proof = cleanup_checks.prove_day_file(
        "ffmpeg",
        path,
        (cleanup_checks.PieceVerdict(pictures=300),),
        tool,
        expected_name=os.path.basename(path),
        merged=False,
        require_exact=True,
        admitted=admitted,
    )
    assert proof.passed, proof.reason
    exact = proof.verdict.measurement.exact
    assert exact.available, exact.problem
    assert exact.route == cleanup_checks.EXACT_ROUTE_RETIMED

    missing = cleanup_checks.AdmittedExactBasis(
        native_count=250,
        converted_count=None,
        converted_count_proved=False,
        coverage_seconds=10.0,
    )
    held = cleanup_checks.prove_day_file(
        "ffmpeg",
        path,
        (cleanup_checks.PieceVerdict(pictures=300),),
        tool,
        expected_name=os.path.basename(path),
        merged=False,
        require_exact=True,
        admitted=missing,
    )
    assert not held.passed
    assert "admitted input" in held.reason


def test_exact_builder_does_not_let_header_duration_shorten_sound_end_across_band_edge():
    # The presented sound packets end at 10.050001 s, 50,001 us late (outside
    # the accepted limit) while the header declares 10.050000 s, 1 us shorter.
    # The header must not clamp the real endpoint onto the pass edge.
    header = _header(
        start=0,
        duration=Fraction(10_050_001, 1_000_000),
        video_start=0,
        video_duration=10,
        audio=(0, Fraction(10_050_000, 1_000_000)),
        audio_tb=Fraction(1, 1_000_000),
    )
    video = _packets_from_ticks(
        _grid_ticks(300, Fraction(1, 30_000)), Fraction(1, 30_000)
    )
    audio = _packets_from_ticks(
        [(0, 10_050_001)], Fraction(1, 1_000_000)
    )
    exact = cleanup_checks.build_exact_endpoints(
        header,
        video,
        audio,
        context=cleanup_checks.ExactProofContext(
            route=cleanup_checks.EXACT_ROUTE_NATIVE,
            decoded_picture_count=300,
            decoded_picture_seconds=10.0,
            decoded_sound_seconds=Fraction(10_050_001, 1_000_000),
        ),
    )
    assert exact.available, exact.problem
    assert exact.picture_end == Fraction(10)
    assert exact.sound_end == Fraction(10_050_001, 1_000_000)
    assert exact.difference_microseconds == 50_001
    ok, _reason, _note = cleanup_checks.judge_exact_sound_end(
        exact, early_microseconds=0
    )
    assert not ok


def test_exact_builder_does_not_let_header_duration_clamp_or_extend_picture_end():
    header = _header(
        start=0,
        duration=10,
        video_start=0,
        video_duration=Fraction(9_975, 1_000),
        video_tb=Fraction(1, 30_000),
        audio=(0, 10),
    )
    video = _packets_from_ticks(
        _grid_ticks(300, Fraction(1, 30_000)), Fraction(1, 30_000)
    )
    audio = _seconds_packets([(0, 10)], Fraction(1, 48_000))
    exact = cleanup_checks.build_exact_endpoints(
        header,
        video,
        audio,
        context=cleanup_checks.ExactProofContext(
            decoded_picture_count=300,
            decoded_picture_seconds=10.0,
            decoded_sound_seconds=10.0,
        ),
    )
    assert exact.available, exact.problem
    assert exact.picture_end == Fraction(10)
    assert exact.sound_end == Fraction(10)
    assert exact.difference_microseconds == 0


def test_exact_retimed_grid_allows_quantization_and_retains_count_guard():
    count = 300
    time_base = Fraction(1, 1000)
    header = _header(
        start=0,
        duration=10,
        video_start=0,
        video_duration=10,
        video_tb=time_base,
        audio=(0, 10),
    )
    video = _packets_from_ticks(_grid_ticks(count, time_base), time_base)
    audio = _seconds_packets([(0, 10)], Fraction(1, 48_000))

    exact = cleanup_checks.build_exact_endpoints(header, video, audio, context=cleanup_checks.ExactProofContext(route=cleanup_checks.EXACT_ROUTE_RETIMED, decoded_picture_count=count, decoded_picture_seconds=10.0, decoded_sound_seconds=10.0, accepted_picture_count=count, original_native_count=255, original_converted_count=306, original_coverage_seconds=10.2))

    assert exact.available, exact.problem
    # Ticks at 1/1000 cannot spell 1/30 exactly; 33/34 tiling is accepted.
    assert video.min_duration_ticks == 33
    assert video.max_duration_ticks == 34
    assert exact.difference_microseconds == 0

    # Arbitrary per-frame intervals are refused even when they tile, keep the
    # count and total span: one 20 ms interval balanced by a 48 ms interval.
    uneven_count = 60
    uneven_header = _header(
        start=0,
        duration=2,
        video_start=0,
        video_duration=2,
        video_tb=time_base,
        audio=(0, 2),
    )
    uneven_audio = _seconds_packets([(0, 2)], Fraction(1, 48_000))
    uneven_ticks = list(_grid_ticks(uneven_count, time_base))
    first_pts, first_dur = uneven_ticks[0]
    second_pts, second_dur = uneven_ticks[1]
    uneven_ticks[0] = (first_pts, 20)
    uneven_ticks[1] = (second_pts, second_dur + first_dur - 20)
    uneven = _packets_from_ticks(uneven_ticks, time_base)
    assert not cleanup_checks.build_exact_endpoints(uneven_header, uneven, uneven_audio, context=cleanup_checks.ExactProofContext(route=cleanup_checks.EXACT_ROUTE_RETIMED, decoded_picture_count=uneven_count, decoded_picture_seconds=2.0, decoded_sound_seconds=2.0, accepted_picture_count=uneven_count, original_native_count=50, original_converted_count=60, original_coverage_seconds=2.0)).available

    # A short last interval is not a complete final picture period.
    short_last = _grid_ticks(count, time_base)
    pts, duration = short_last[-1]
    short_last[-1] = (pts, duration - 10)
    short_video = _packets_from_ticks(short_last, time_base)
    assert not cleanup_checks.build_exact_endpoints(header, short_video, audio, context=cleanup_checks.ExactProofContext(route=cleanup_checks.EXACT_ROUTE_RETIMED, decoded_picture_count=count, decoded_picture_seconds=10.0, decoded_sound_seconds=10.0, accepted_picture_count=count, original_native_count=255, original_converted_count=306, original_coverage_seconds=10.2)).available

    # Missing admitted-input counts, missing copy count, and an unexplained
    # copy count all hold the proof.
    assert not cleanup_checks.build_exact_endpoints(header, video, audio, context=cleanup_checks.ExactProofContext(route=cleanup_checks.EXACT_ROUTE_RETIMED, decoded_picture_count=count, accepted_picture_count=count)).available
    assert not cleanup_checks.build_exact_endpoints(header, video, audio, context=cleanup_checks.ExactProofContext(route=cleanup_checks.EXACT_ROUTE_RETIMED, decoded_picture_count=count, accepted_picture_count=None, original_native_count=255, original_converted_count=306, original_coverage_seconds=10.2)).available
    assert not cleanup_checks.build_exact_endpoints(header, video, audio, context=cleanup_checks.ExactProofContext(route=cleanup_checks.EXACT_ROUTE_RETIMED, decoded_picture_count=count, accepted_picture_count=count, original_native_count=400, original_converted_count=450, original_coverage_seconds=15.0)).available


def test_exact_retimed_count_allows_conversion_rounding_only_after_rate_change():
    count = 303
    time_base = Fraction(1, 30_000)
    seconds = Fraction(count, 30)
    header = _header(
        start=0,
        duration=seconds,
        video_start=0,
        video_duration=seconds,
        video_tb=time_base,
        audio=(0, seconds),
    )
    video = _packets_from_ticks(_grid_ticks(count, time_base), time_base)
    audio = _seconds_packets([(0, seconds)], Fraction(1, 48_000))
    converted_context = cleanup_checks.ExactProofContext(
        route=cleanup_checks.EXACT_ROUTE_RETIMED,
        decoded_picture_count=count,
        decoded_picture_seconds=float(seconds),
        decoded_sound_seconds=float(seconds),
        accepted_picture_count=count,
        original_native_count=250,
        original_converted_count=300,
        original_coverage_seconds=10.0,
    )
    converted = cleanup_checks.build_exact_endpoints(
        header, video, audio, context=converted_context
    )
    assert converted.available, converted.problem

    # A source already at 30 fps earns no conversion-rounding allowance.
    same_rate_context = cleanup_checks.ExactProofContext(
        route=cleanup_checks.EXACT_ROUTE_RETIMED,
        decoded_picture_count=count,
        decoded_picture_seconds=float(seconds),
        decoded_sound_seconds=float(seconds),
        accepted_picture_count=count,
        original_native_count=300,
        original_converted_count=300,
        original_coverage_seconds=10.0,
    )
    same_rate = cleanup_checks.build_exact_endpoints(
        header, video, audio, context=same_rate_context
    )
    assert not same_rate.available
    assert "not explained" in same_rate.problem


def test_exact_retimed_accepts_vfr_packet_count_inside_accepted_grid():
    count = 303
    time_base = Fraction(1, 15_360)
    seconds = Fraction(count, 30)
    header = _header(
        start=0,
        duration=seconds,
        video_start=0,
        video_duration=seconds,
        video_tb=time_base,
        audio=(0, seconds),
    )
    ticks = _grid_ticks(count, time_base)
    pts, duration = ticks[9]
    next_pts, next_duration = ticks[10]
    ticks[9] = (pts, duration + next_duration)
    del ticks[10]
    video = _packets_from_ticks(ticks, time_base)
    audio = _seconds_packets([(0, seconds)], Fraction(1, 48_000))
    context = cleanup_checks.ExactProofContext(
        route=cleanup_checks.EXACT_ROUTE_RETIMED,
        decoded_picture_count=count - 1,
        decoded_picture_seconds=float(seconds),
        decoded_sound_seconds=float(seconds),
        accepted_picture_count=count,
        original_native_count=250,
        original_converted_count=300,
        original_coverage_seconds=10.0,
    )
    exact = cleanup_checks.build_exact_endpoints(
        header, video, audio, context=context
    )
    assert exact.available, exact.problem
    assert exact.picture_end == seconds


def test_exact_joined_accepts_progress_end_rounded_to_the_day_grid():
    count = 300
    time_base = Fraction(1, 30_000)
    seconds = Fraction(10)
    start = Fraction(1, 20)
    header = _header(
        start=0,
        duration=start + seconds,
        video_start=start,
        video_duration=seconds,
        video_tb=time_base,
        audio=(0, start + seconds),
    )
    video = _packets_from_ticks(
        _grid_ticks(count, time_base, start=start), time_base
    )
    audio = _seconds_packets(
        [(0, start + seconds)], Fraction(1, 48_000)
    )
    rounded_progress_end = Fraction(302, 30)
    context = cleanup_checks.ExactProofContext(
        route=cleanup_checks.EXACT_ROUTE_JOINED,
        decoded_picture_count=count,
        decoded_picture_seconds=float(rounded_progress_end),
        decoded_sound_seconds=float(start + seconds),
        accepted_picture_count=count,
    )
    exact = cleanup_checks.build_exact_endpoints(
        header, video, audio, context=context
    )
    assert exact.available, exact.problem
    assert exact.picture_end == start + seconds


def test_exact_signed_bands_and_half_microsecond_ties_to_even():
    # Native F4 and single D4 allow no early sound end.
    ok, reason, note = cleanup_checks.judge_exact_sound_end(
        _exact_available(0), early_microseconds=0
    )
    assert ok and note == ""
    assert not cleanup_checks.judge_exact_sound_end(
        _exact_available(-1), early_microseconds=0
    )[0]

    # Late end: quiet through 21,333, noted through 50,000, fails above.
    assert cleanup_checks.judge_exact_sound_end(
        _exact_available(21_333), early_microseconds=0
    )[2] == ""
    noted = cleanup_checks.judge_exact_sound_end(
        _exact_available(21_334), early_microseconds=0
    )
    assert noted[0] and noted[2]
    flagged = cleanup_checks.judge_exact_sound_end(
        _exact_available(50_000), early_microseconds=0
    )
    assert flagged[0] and flagged[2]
    assert not cleanup_checks.judge_exact_sound_end(
        _exact_available(50_001), early_microseconds=0
    )[0]

    # Re-timed F4 and joined D4 early band is inclusive at 33,334 us.
    assert cleanup_checks.judge_exact_sound_end(
        _exact_available(-33_334), early_microseconds=33_334
    )[0]
    assert not cleanup_checks.judge_exact_sound_end(
        _exact_available(-33_335), early_microseconds=33_334
    )[0]

    # Ties round the signed difference once, ties to even.
    assert cleanup_checks.judge_exact_sound_end(
        _exact_available(Fraction(1, 2)), early_microseconds=0
    )[0]
    # -0.5 us rounds to 0 (even), so it does not fail the no-early band.
    assert cleanup_checks.judge_exact_sound_end(
        _exact_available(Fraction(-1, 2)), early_microseconds=0
    )[0]
    # -1.5 us rounds to -2 (even), which fails the no-early band.
    assert not cleanup_checks.judge_exact_sound_end(
        _exact_available(Fraction(-3, 2)), early_microseconds=0
    )[0]
    # 21,333.5 us rounds to 21,334, crossing from quiet to noted.
    assert cleanup_checks.judge_exact_sound_end(
        _exact_available(Fraction(42_667, 2)),
        early_microseconds=0,
    )[2] != ""
    # -33,334.5 us rounds to -33,334 (even), inside the re-timed band.
    assert cleanup_checks.judge_exact_sound_end(
        _exact_available(Fraction(-66_669, 2)),
        early_microseconds=33_334,
    )[0]
    # -33,335.5 us rounds to -33,336, outside it.
    assert not cleanup_checks.judge_exact_sound_end(
        _exact_available(Fraction(-66_671, 2)),
        early_microseconds=33_334,
    )[0]

    # The ordinary comparator also subtracts before rounding once.
    assert cleanup_checks.judge_sound_end(10.0000005, 10.0) == (True, "", "")


def test_24ms_early_retimed_copy_passes_f4_but_fails_single_d4():
    count = 4316
    seconds = Fraction(count, 30)
    sound_seconds = seconds - Fraction(24, 1000)
    header = _header(
        start=0,
        duration=seconds,
        video_start=0,
        video_duration=seconds,
        video_tb=Fraction(1, 15_360),
        audio=(0, sound_seconds),
    )
    video = _packets_from_ticks(
        _grid_ticks(count, Fraction(1, 15_360)), Fraction(1, 15_360)
    )
    audio = _seconds_packets([(0, sound_seconds)], Fraction(1, 48_000))
    exact = cleanup_checks.build_exact_endpoints(header, video, audio, context=cleanup_checks.ExactProofContext(route=cleanup_checks.EXACT_ROUTE_RETIMED, decoded_picture_count=count, decoded_picture_seconds=float(seconds), decoded_sound_seconds=float(sound_seconds), accepted_picture_count=count, original_native_count=count, original_converted_count=count, original_coverage_seconds=float(seconds)))
    assert exact.available, exact.problem
    assert exact.difference_microseconds == -24_000

    copy = cleanup_checks.UnitMeasurement(
        pictures=count,
        recording_seconds=float(seconds),
        own_pictures=count,
        sound_seconds=float(sound_seconds),
        retimed=True,
        exact=exact,
    )
    original = cleanup_checks.UnitMeasurement(
        pictures=count,
        recording_seconds=float(seconds),
        own_pictures=count,
        sound_seconds=float(seconds),
    )
    measured_copy = cleanup_checks.CopyMeasurement(
        copy=copy,
        original=original,
        day_name="day.mp4",
        read_name="day.mp4",
        picture_copied=False,
    )
    fixed = cleanup_checks.check_fixed_copy(measured_copy)
    assert fixed.passed, fixed.reason
    assert "F4" not in fixed.failures

    day = cleanup_checks.DayMeasurement(
        pictures=count,
        file_seconds=float(sound_seconds),
        picture_end_seconds=float(seconds),
        pieces=(cleanup_checks.PieceVerdict(pictures=count),),
        groups_joined=1,
        recorded_seconds=float(seconds),
        kept_seconds=float(seconds),
        read_name="day.mp4",
        final_name="day.mp4",
        merged=False,
        exact=exact,
        native_pictures=count,
    )
    day_verdict = cleanup_checks.check_day_file(day)
    assert "D4" in day_verdict.failures
    assert "before its pictures" in day_verdict.reason


def test_exact_refusal_holds_instead_of_authorizing_the_old_rewrite():
    copy = _copy_measurement_with_exact(difference_microseconds=-1_000)
    verdict = cleanup_checks.check_fixed_copy(copy)
    assert verdict.failed == "F4"
    decision = cleanup_checks.sound_rewrite_decision(
        verdict, stage="Fixed Copy check"
    )
    assert not decision.rewrite_allowed
    assert "sample-addressed" in decision.reason
    assert decision.target_seconds is None

    unavailable = cleanup_checks.UnitMeasurement(
        pictures=300,
        recording_seconds=10.0,
        own_pictures=300,
        sound_seconds=10.0,
        exact=cleanup_checks.ExactEndpoints(
            available=False, problem="packet timing was incomplete", route="native"
        ),
    )
    unavailable_copy = cleanup_checks.CopyMeasurement(
        copy=unavailable,
        original=cleanup_checks.UnitMeasurement(
            pictures=300,
            recording_seconds=10.0,
            own_pictures=300,
            sound_seconds=10.0,
        ),
        day_name="day.mp4",
        read_name="day.mp4",
        picture_copied=True,
    )
    unavailable_verdict = cleanup_checks.check_fixed_copy(unavailable_copy)
    unavailable_decision = cleanup_checks.sound_rewrite_decision(
        unavailable_verdict, stage="Fixed Copy check"
    )
    assert unavailable_decision.unavailable
    assert not unavailable_decision.rewrite_allowed


def _copy_measurement_with_exact(
    difference_microseconds=0, *, route="native", picture_copied=True
):
    original = cleanup_checks.UnitMeasurement(
        pictures=300,
        recording_seconds=10.0,
        own_pictures=300,
        sound_seconds=10.0,
    )
    copy = cleanup_checks.UnitMeasurement(
        pictures=300,
        recording_seconds=10.0,
        own_pictures=300,
        sound_seconds=10.0,
        retimed=not picture_copied,
        exact=_exact_available(difference_microseconds, route=route),
    )
    return cleanup_checks.CopyMeasurement(
        copy=copy,
        original=original,
        day_name="day.mp4",
        read_name="day.mp4",
        picture_copied=picture_copied,
    )


def test_joined_exact_builder_holds_internal_gap_and_overlap_with_equal_counts_and_endpoints():
    count = 60
    time_base = Fraction(1, 30_000)
    header = _header(
        start=0,
        duration=2,
        video_start=0,
        video_duration=2,
        video_tb=time_base,
        audio=(0, 2),
    )
    grid = _grid_ticks(count, time_base)
    clean_video = _packets_from_ticks(grid, time_base)
    clean_audio = _seconds_packets([(0, 2)], Fraction(1, 48_000))
    common = cleanup_checks.ExactProofContext(
        route=cleanup_checks.EXACT_ROUTE_JOINED,
        decoded_picture_count=count,
        decoded_picture_seconds=2.0,
        decoded_sound_seconds=2.0,
        accepted_picture_count=count,
    )
    clean = cleanup_checks.build_exact_endpoints(
        header, clean_video, clean_audio, context=common
    )
    assert clean.available, clean.problem

    # Picture intervals: one frame starts 500 ticks early, overlapping its
    # predecessor, and leaves a 500-tick gap before the next. Count and final
    # endpoint are unchanged.
    bad_picture = list(grid)
    pts, duration = bad_picture[20]
    bad_picture[20] = (pts - 500, duration)
    damaged_video = _packets_from_ticks(bad_picture, time_base)
    picture_exact = cleanup_checks.build_exact_endpoints(
        header, damaged_video, clean_audio, context=common
    )
    assert not picture_exact.available
    assert "gap" in picture_exact.problem or "overlap" in picture_exact.problem

    # Sound intervals: the same equal-count, equal-endpoint overlap and gap
    # must also hold on the sound stream alone.
    audio_ticks = [(index * 24_000, 24_000) for index in range(4)]
    clean_audio_ticks = _packets_from_ticks(audio_ticks, Fraction(1, 48_000))
    good_audio = cleanup_checks.build_exact_endpoints(
        header, clean_video, clean_audio_ticks, context=common
    )
    assert good_audio.available, good_audio.problem
    bad_audio_ticks = list(audio_ticks)
    pts, duration = bad_audio_ticks[2]
    bad_audio_ticks[2] = (pts - 4_800, duration)
    damaged_audio = _packets_from_ticks(
        bad_audio_ticks, Fraction(1, 48_000)
    )
    sound_exact = cleanup_checks.build_exact_endpoints(
        header, clean_video, damaged_audio, context=common
    )
    assert not sound_exact.available
    assert "gap" in sound_exact.problem or "overlap" in sound_exact.problem


def test_joined_exact_d4_uses_joined_band_and_keeps_d3_and_all_reasons():
    def joined_day(difference_us, file_seconds=10.0):
        return cleanup_checks.DayMeasurement(
            pictures=300,
            file_seconds=file_seconds,
            picture_end_seconds=10.0,
            pieces=(cleanup_checks.PieceVerdict(pictures=300),),
            groups_joined=1,
            recorded_seconds=10.0,
            kept_seconds=10.0,
            read_name="day.mp4",
            final_name="day.mp4",
            merged=True,
            exact=_exact_available(difference_us, route="joined"),
            native_pictures=300,
        )

    assert cleanup_checks.check_day_file(
        joined_day(-33_334)
    ).passed
    assert "D4" in cleanup_checks.check_day_file(joined_day(-33_335)).failures

    # D3 stays failed while the exact joined D4 passes; both deciding reasons
    # remain in the aggregate verdict.
    verdict = cleanup_checks.check_day_file(
        joined_day(0, file_seconds=9.8)
    )
    assert "D3" in verdict.failures
    assert "D4" not in verdict.failures
    assert len(verdict.reasons) == len(verdict.failures)
    assert "seconds long where its" in verdict.reasons[0]

    # When both fail, both rows and both sentences are kept.
    both = cleanup_checks.check_day_file(
        joined_day(-50_000, file_seconds=9.8)
    )
    assert set(both.failures) >= {"D3", "D4"}
    assert len(both.reasons) == len(both.failures)


def test_exact_sound_pass_does_not_clear_another_failing_required_row():
    day = cleanup_checks.DayMeasurement(
        pictures=300,
        file_seconds=10.0,
        picture_end_seconds=10.0,
        pieces=(cleanup_checks.PieceVerdict(pictures=300),),
        groups_joined=1,
        recorded_seconds=10.0,
        kept_seconds=10.0,
        read_name="day.mp4",
        final_name="day.mp4",
        merged=False,
        exact=_exact_available(0),
        frame=cleanup_checks.clip_normalizer.PictureShape(320, 240),
        day_box=cleanup_checks.clip_normalizer.PictureShape(1280, 720),
        native_pictures=300,
    )
    verdict = cleanup_checks.check_day_file(day)
    assert not verdict.passed
    assert "D8" in verdict.failures
    assert "D4" not in verdict.failures


# ---------------------------------------------------------------------------
# Engine: proof-only pass, final name, adoption and fast path
# ---------------------------------------------------------------------------

def _copy_runner(tool, *, on_write=None, fail_packet_path=None):
    real = tool.__call__
    writes = []

    def runner(command):
        if (
            fail_packet_path is not None
            and "-show_entries" in command
            and "packet=" in command[command.index("-show_entries") + 1]
            and command[-1] == str(fail_packet_path)
        ):
            return test_seam.LegacyCommandOutcome(1, "packet read failed")
        outcome = real(command)
        if (
            outcome.return_code == 0
            and "-c:v" in command
            and command[command.index("-c:v") + 1] == "copy"
            and "-y" in command
        ):
            writes.append(list(command))
            if on_write is not None:
                on_write(command[-1], writes)
        return outcome

    runner.writes = writes
    return runner


def _proof_only_setting(tool, output):
    # Ordinary presentation offsets see the negative sound start and refuse
    # 12 ms early; exact packet presentation clips the priming once and passes
    # both ends at 10.0 s on the same bytes.
    tool.source_timings[str(output)] = {
        "start_time": 0,
        "duration": 10,
        "video_start_time": 0,
        "video_duration": 10,
        "audio": (-0.012, 10.012),
    }


def _single_day(tmp_path):
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    person = day_folder / "Alif"
    person.mkdir()
    bin_folder = tmp_path / "recycle-bin"
    bin_folder.mkdir()
    return day_folder, person, bin_folder


def test_exact_proof_only_pass_keeps_same_bytes_and_proves_final_name(
    tmp_path, caplog
):
    day_folder, person, bin_folder = _single_day(tmp_path)
    tool = FakeRecordingTool()
    source = write_clip(
        person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
    )
    runner = _copy_runner(
        tool, on_write=lambda output, writes: _proof_only_setting(tool, output)
    )
    caplog.set_level("INFO", logger="core.cleanup_engine")

    result = make_engine(
        day_folder, tool, bin_folder, FakeClock(), runner=runner
    ).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    final = day_folder / "Alif_20260105_231500.mp4"
    assert final.is_file()
    assert final.read_bytes() == b"fixed copy"
    assert len(runner.writes) == 1
    assert not source.exists()
    assert (bin_folder / source.name).is_file()
    fixed = [line for line in note_lines(day_folder) if line.startswith("FIXED")]
    assert len(fixed) == 1
    assert (
        "sound end proved on the exact native presentation timeline without a rewrite"
        in fixed[0]
    )
    assert "old refusal was not confirmed" in caplog.text
    assert "rewritten once" not in caplog.text
    # The exact packet probes ran on the staged bytes and again at the final name.
    exact_targets = {
        command[-1]
        for command in tool.commands
        if "-show_entries" in command
        and "packet=" in command[command.index("-show_entries") + 1]
    }
    assert any(TEMP_PREFIX in target for target in exact_targets)
    assert str(final) in exact_targets


def test_healthy_ordinary_pass_has_no_added_exact_packet_scan(tmp_path):
    day_folder, person, bin_folder = _single_day(tmp_path)
    tool = FakeRecordingTool()
    write_clip(person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0)

    result = make_engine(
        day_folder, tool, bin_folder, FakeClock()
    ).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    final_name = "Alif_20260105_231500.mp4"
    output_probes = [
        command
        for command in tool.commands
        if "-show_entries" in command
        and "packet=" in command[command.index("-show_entries") + 1]
        and (
            TEMP_PREFIX in str(command[-1])
            or os.path.basename(str(command[-1])) == final_name
        )
    ]
    assert output_probes == []
    fixed = [line for line in note_lines(day_folder) if line.startswith("FIXED")]
    assert len(fixed) == 1
    assert "exact" not in fixed[0]


def test_final_name_exact_failure_rolls_back_and_keeps_originals(tmp_path, caplog):
    day_folder, person, bin_folder = _single_day(tmp_path)
    tool = FakeRecordingTool()
    source = write_clip(
        person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
    )
    final = day_folder / "Alif_20260105_231500.mp4"
    runner = _copy_runner(
        tool,
        on_write=lambda output, writes: _proof_only_setting(tool, output),
        fail_packet_path=final,
    )
    before = snapshot(day_folder)
    caplog.set_level("INFO", logger="core.cleanup_engine")

    result = make_engine(
        day_folder, tool, bin_folder, FakeClock(), runner=runner
    ).run()

    assert result.exit_code == EXIT_STOPPED
    assert not final.exists()
    assert source.read_bytes() == b"clip bytes"
    assert list(bin_folder.iterdir()) == []
    assert not any(
        line.startswith(("FIXED", "MERGED", "RECYCLED", "LOST", "EMPTY"))
        for line in note_lines(day_folder)
    )
    assert "exact" in caplog.text
    assert "unavailable" in caplog.text
    assert "no sound rewrite was attempted" in caplog.text or (
        "targeted rewrite" not in caplog.text
    )
    assert len(runner.writes) == 1
    assert set(snapshot(day_folder)) - set(before) <= {
        DAY_NOTE_NAME,
        *[name for name in snapshot(day_folder) if TEMP_PREFIX in name],
    }


def test_unrecorded_adoption_requires_fresh_exact_d4_at_final_name(tmp_path):
    day_folder, person, bin_folder = _single_day(tmp_path)
    tool = FakeRecordingTool()
    name = "Alif_260105_231500.mp4"
    write_clip(person, name, tool, frames=300, seconds=10.0)
    stray = day_folder / "Alif_20260105_231500.mp4"
    stray.write_bytes(b"day file bytes")
    tool.media[str(stray)] = (300, 10.0)
    tool.converted[str(stray)] = 300

    result = make_engine(
        day_folder, tool, bin_folder, FakeClock()
    ).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert stray.is_file()
    probes = [
        command
        for command in tool.commands
        if "-show_entries" in command
        and "packet=" in command[command.index("-show_entries") + 1]
        and command[-1] == str(stray)
    ]
    assert probes


def test_ordinary_pass_exact_fail_unrecorded_output_stays_held_across_reruns(
    tmp_path, caplog
):
    day_folder, person, bin_folder = _single_day(tmp_path)
    tool = FakeRecordingTool()
    name = "Alif_260105_231500.mp4"
    source = write_clip(person, name, tool, frames=300, seconds=10.0)
    stray = day_folder / "Alif_20260105_231500.mp4"
    stray.write_bytes(b"day file bytes")
    tool.media[str(stray)] = (300, 10.0)
    tool.converted[str(stray)] = 300
    runner = _copy_runner(tool, fail_packet_path=stray)
    caplog.set_level("INFO", logger="core.cleanup_engine")

    first = make_engine(
        day_folder, tool, bin_folder, FakeClock(), runner=runner
    ).run()
    second = make_engine(
        day_folder, tool, bin_folder, FakeClock(), runner=runner
    ).run()

    assert first.exit_code == EXIT_STOPPED
    assert second.exit_code == EXIT_STOPPED
    assert stray.read_bytes() == b"day file bytes"
    assert source.read_bytes() == b"clip bytes"
    assert list(bin_folder.iterdir()) == []
    assert not any(
        line.startswith(("FIXED", "MERGED", "RECYCLED", "LOST", "EMPTY"))
        for line in note_lines(day_folder)
    )
    assert "exact" in caplog.text
    assert "unavailable" in caplog.text


def test_proved_out_of_band_mismatch_holds_without_any_rewrite(tmp_path, caplog):
    day_folder, person, bin_folder = _single_day(tmp_path)
    tool = FakeRecordingTool()
    source = write_clip(
        person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
    )

    def out_of_band(output, writes):
        tool.sound_ends[str(output)] = 9.95
        tool.source_timings[str(output)] = {
            "start_time": 0,
            "duration": 10,
            "video_start_time": 0,
            "video_duration": 10,
            "audio": (0, 9.95),
        }

    runner = _copy_runner(tool, on_write=out_of_band)
    caplog.set_level("INFO", logger="core.cleanup_engine")

    result = make_engine(
        day_folder, tool, bin_folder, FakeClock(), runner=runner
    ).run()

    assert result.exit_code == EXIT_STOPPED
    assert len(runner.writes) == 1
    assert source.read_bytes() == b"clip bytes"
    assert not (day_folder / "Alif_20260105_231500.mp4").exists()
    assert list(bin_folder.iterdir()) == []
    assert "already matches the baseline's effective sound plan" in caplog.text
    assert "no sound rewrite was attempted" in caplog.text
    assert "rewritten once" not in caplog.text
