"""Ticket 07: picture-first Windows sound proof and one correction.

The pure cases use exact probe facts and injected observations. The engine
cases use the shared fake recording tool and disposable temporary folders; the
last generated-media control uses a real tool only on a synthetic file. No
real recording, archive or private setting is touched.
"""
import os
import re
import shutil
import subprocess
import sys
from fractions import Fraction
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

from core import cleanup_checks
from core import cleanup_engine
from core import clip_normalizer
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
from test_exact_sound_end_proof import _header, _packets_from_ticks
from test_single_clip_sound_correction import (
    _assert_no_day_output,
    _baseline_runner,
    _clip_with_sound,
    _engine_with_legacy_baseline,
    _is_correction_command,
    _one_person,
)


# ---------------------------------------------------------------------------
# Probe-fact builders
# ---------------------------------------------------------------------------

def _frames_from_entries(entries):
    lines = []
    for index, entry in enumerate(entries):
        if len(entry) == 3:
            pts, samples, rate = entry
        else:
            pts, samples = entry
            rate = 48_000
        lines.append(
            f"[Parsed_ashowinfo_0 @ 0] n:{index} pts:{int(pts)} "
            f"pts_time:0 fmt:fltp channels:2 chlayout:stereo "
            f"rate:{int(rate)} nb_samples:{int(samples)} checksum:0"
        )
    evidence = cleanup_engine.parse_source_audio_frames("\n".join(lines))
    return cleanup_checks.DecodedSoundFrames(
        available=not evidence.malformed,
        problem="malformed" if evidence.malformed else "",
        seen=evidence.seen,
        frame_count=evidence.frame_count,
        total_samples=evidence.total_samples,
        sample_rate=evidence.sample_rate,
        first_start=evidence.first_start,
        end=evidence.end,
        total_duration=evidence.total_duration,
        gap=evidence.gap,
        overlap=evidence.overlap,
        max_gap=evidence.max_gap,
        max_overlap=evidence.max_overlap,
        mixed_rate=evidence.mixed_rate,
        out_of_order=evidence.out_of_order,
        gaps=evidence.gaps,
        gaps_truncated=evidence.gaps_truncated,
        overlaps=evidence.overlaps,
        overlaps_truncated=evidence.overlaps_truncated,
        unsafe=evidence.unsafe,
    )


def _contiguous_frames(total_samples, *, rate=48_000, start_sample=0):
    entries = []
    cursor = int(start_sample)
    remaining = int(total_samples)
    while remaining > 0:
        chunk = min(1024, remaining)
        entries.append((cursor, chunk, rate))
        cursor += chunk
        remaining -= chunk
    return _frames_from_entries(entries)


def _audio_packets(start, duration, *, tb=Fraction(1, 1_000_000)):
    return _packets_from_ticks(
        [(Fraction(start) / tb, Fraction(duration) / tb)], tb
    )


def _observation(samples, rate=48_000):
    return cleanup_checks.NormalizedSoundObservation(
        available=True, samples=int(samples), sample_rate=rate
    )


# ---------------------------------------------------------------------------
# Exact bands: no widened early or late limits
# ---------------------------------------------------------------------------

def test_exact_bands_round_once_and_never_widen_early_or_late_limits():
    # Rounding once to integer microseconds, ties to even.
    base = Fraction(10)
    half = Fraction(1, 2_000_000)
    assert cleanup_checks.ExactEndpoints(
        available=True,
        picture_end=base,
        sound_end=base + half,
    ).difference_microseconds == 0
    assert cleanup_checks.ExactEndpoints(
        available=True,
        picture_end=base,
        sound_end=base + 3 * half,
    ).difference_microseconds == 2

    # Native F4 and single-file D4 allow no early end at all.
    assert cleanup_checks.judge_sound_end(10.0, 10.0)[0]
    assert not cleanup_checks.judge_sound_end(9.999999, 10.0)[0]

    # Re-timed F4 / joined D4 allow up to 33,334 us early, no more.
    early = float(cleanup_checks.COPY_SOUND_EARLY_SECONDS)
    assert cleanup_checks.judge_sound_end(
        10.0 - 0.033334, 10.0, early
    )[0]
    assert not cleanup_checks.judge_sound_end(
        10.0 - 0.033335, 10.0, early
    )[0]

    # Late end passes quietly through 21,333 us, notes through 50,000 us,
    # fails above 50,000 us.
    quiet = cleanup_checks.judge_sound_end(10.021333, 10.0)
    assert quiet[0] and quiet[2] == ""
    noted = cleanup_checks.judge_sound_end(10.021334, 10.0)
    assert noted[0] and "21.3 ms" in noted[2]
    noted_50ms = cleanup_checks.judge_sound_end(10.050000, 10.0)
    assert noted_50ms[0] and noted_50ms[2]
    failed = cleanup_checks.judge_sound_end(10.050001, 10.0)
    assert not failed[0] and "past the accepted limit" in failed[1]


# ---------------------------------------------------------------------------
# Pure fallback proof: both failure families and negative controls
# ---------------------------------------------------------------------------

def test_fallback_proves_disputed_tail_beyond_picture_and_false_declared_span():
    # Family 1 numeric replay: decoded coverage is short of the packet timing
    # span only because the presented packets claim a tail beyond picture end.
    header = _header(
        start=0,
        duration=Fraction(10_002, 1000),
        video_start=0,
        video_duration=10,
        audio=(0, Fraction(10_002, 1000)),
        audio_tb=Fraction(1, 1_000_000),
    )
    packets = _audio_packets(0, Fraction(10_002, 1000))
    observation = _observation(480_000)
    ordinary = cleanup_checks.build_sound_source_mapping(
        header, packets, observation
    )
    assert not ordinary.available
    assert ordinary.refusal_kind == cleanup_checks.MAPPING_REFUSAL_DECODED_COVERAGE
    mapping = cleanup_checks.build_sound_source_fallback_mapping(
        header,
        packets,
        observation,
        _contiguous_frames(480_000),
        failure_kind=ordinary.refusal_kind,
        original_problem=ordinary.problem,
        picture_end=Fraction(10),
    )
    assert mapping.available, mapping.problem
    assert mapping.origin == 0
    assert mapping.real_samples == 480_000
    assert mapping.evidence_route == cleanup_checks.MAPPING_ROUTE_SOURCE_RANGE
    assert mapping.explanation_kind == "disputed_tail_beyond_picture"
    assert "complete decoded frames" in mapping.explanation
    assert "normalized sample read" in mapping.explanation

    # Family 2 numeric replay: the packets and decoded frames prove a short
    # contiguous run whose true end contradicts the declared final duration.
    header = _header(
        start=0,
        duration=10,
        video_start=0,
        video_duration=10,
        audio=(0, 10),
        audio_tb=Fraction(1, 1_000_000),
    )
    packets = _audio_packets(0, Fraction(95, 10))
    observation = _observation(456_000)
    ordinary = cleanup_checks.build_sound_source_mapping(
        header, packets, observation
    )
    assert ordinary.refusal_kind == cleanup_checks.MAPPING_REFUSAL_PACKET_BOUNDARY
    mapping = cleanup_checks.build_sound_source_fallback_mapping(
        header,
        packets,
        observation,
        _contiguous_frames(456_000),
        failure_kind=ordinary.refusal_kind,
        original_problem=ordinary.problem,
        picture_end=Fraction(10),
    )
    assert mapping.available, mapping.problem
    assert mapping.real_samples == 456_000
    assert mapping.explanation_kind == "declared_boundary_contradicted"
    assert "declared" in mapping.explanation


def test_fallback_reconciles_rate_conversion_rounding_and_pre_origin_once():
    # 44.1 kHz source: 441,000 decoded samples convert exactly to 480,000 at
    # the normalizer's 48 kHz rate. A coarse 1 ms packet span overstates the
    # normalized target by 48 samples; the complete frame read explains it as
    # time-base rounding without sliding the origin.
    header = _header(
        start=0,
        duration=10,
        video_start=0,
        video_duration=10,
        audio=(0, 10),
        audio_tb=Fraction(1, 1000),
        sample_rate=44_100,
    )
    packets = _packets_from_ticks(
        [(0, 10_001)], Fraction(1, 1000)
    )
    observation = _observation(480_000)
    ordinary = cleanup_checks.build_sound_source_mapping(
        header, packets, observation
    )
    assert ordinary.refusal_kind == cleanup_checks.MAPPING_REFUSAL_DECODED_COVERAGE
    mapping = cleanup_checks.build_sound_source_fallback_mapping(
        header,
        packets,
        observation,
        _contiguous_frames(441_000, rate=44_100),
        failure_kind=ordinary.refusal_kind,
        original_problem=ordinary.problem,
        picture_end=Fraction(10),
    )
    assert mapping.available, mapping.problem
    assert mapping.origin == 0
    assert mapping.real_samples == 480_000
    assert mapping.explanation_kind == "packet_time_base_rounding"
    assert "rate conversion" in mapping.explanation

    # Leading pre-origin priming samples before the movie origin are dropped
    # once; the normalized read may either already be clipped or include them,
    # and both reconcile to the same 1 s kept run from origin zero.
    header = _header(
        start=0,
        duration=1,
        video_start=0,
        video_duration=1,
        audio=(0, 1),
        audio_tb=Fraction(1, 48_000),
    )
    frames = _contiguous_frames(52_800, start_sample=-4_800)
    packets = _audio_packets(0, 1, tb=Fraction(1, 48_000))
    for samples in (48_000, 52_800):
        mapping = cleanup_checks.build_sound_source_fallback_mapping(
            header,
            packets,
            _observation(samples),
            frames,
            failure_kind=cleanup_checks.MAPPING_REFUSAL_DECODED_COVERAGE,
            picture_end=Fraction(1),
        )
        assert mapping.available, mapping.problem
        assert mapping.origin == 0
        assert mapping.real_samples == 48_000
        assert (
            "movie origin" in mapping.explanation
            or "common movie timeline" in mapping.explanation
        )

    # A nonzero common origin is preserved exactly once.
    header = _header(
        start=2,
        duration=1,
        video_start=2,
        video_duration=1,
        audio=(2, 1),
        audio_tb=Fraction(1, 48_000),
    )
    packets = _audio_packets(2, 1, tb=Fraction(1, 48_000))
    mapping = cleanup_checks.build_sound_source_fallback_mapping(
        header,
        packets,
        _observation(48_000),
        _contiguous_frames(48_000, start_sample=96_000),
        failure_kind=cleanup_checks.MAPPING_REFUSAL_DECODED_COVERAGE,
        picture_end=Fraction(3),
    )
    assert mapping.available, mapping.problem
    assert mapping.origin == 2
    assert mapping.real_samples == 48_000
    plan = cleanup_checks.build_sound_correction_plan(
        mapping,
        Fraction(3),
        2.5,
        cleanup_checks.ExactEndpoints(
            available=True,
            picture_end=Fraction(3),
            sound_end=Fraction(3),
            sound_start=Fraction(2),
        ),
        corroboration=cleanup_checks.SoundCorroboration(
            source=cleanup_checks.SoundOverlapObservation(
                available=True,
                samples=48_000,
                rms_db=-20.0,
                peak_db=-16.0,
                zero_crossings_rate=0.018,
            ),
            baseline=cleanup_checks.SoundOverlapObservation(
                available=True,
                samples=48_000,
                rms_db=-20.0,
                peak_db=-16.0,
                zero_crossings_rate=0.018,
            ),
            expected_samples=48_000,
        ),
    )
    assert not plan.safe_to_write
    assert plan.reason_kind == "unsupported_origin"


def test_fallback_holds_on_holes_shortfall_contradictions_and_missing_end():
    header = _header(
        start=0,
        duration=10,
        video_start=0,
        video_duration=10,
        audio=(0, 10),
        audio_tb=Fraction(1, 1_000_000),
    )
    packets = _audio_packets(0, 10)

    def held(observation, frames, **kwargs):
        kwargs.setdefault("picture_end", Fraction(10))
        mapping = cleanup_checks.build_sound_source_fallback_mapping(
            header,
            packets,
            observation,
            frames,
            failure_kind=cleanup_checks.MAPPING_REFUSAL_DECODED_COVERAGE,
            **kwargs,
        )
        assert not mapping.available
        return mapping

    # A sound shorter than its pictures is accepted: the missing tail is filled
    # with silence by the sample correction writer.
    result = cleanup_checks.build_sound_source_fallback_mapping(
        header,
        packets,
        _observation(456_000),
        _contiguous_frames(456_000),
        failure_kind=cleanup_checks.MAPPING_REFUSAL_DECODED_COVERAGE,
        picture_end=Fraction(10),
    )
    assert result.available
    assert result.real_samples == 456_000
    assert result.explanation_kind == "sound_shorter_than_picture_filled"
    assert "filled with silence" in result.explanation
    assert result.refusal_kind == cleanup_checks.MAPPING_REFUSAL_DECODED_COVERAGE
    assert result.fallback_attempted

    # Without a proved picture end a disputed tail cannot be limited.
    mapping = cleanup_checks.build_sound_source_fallback_mapping(
        header,
        packets,
        _observation(456_000),
        _contiguous_frames(456_000),
        failure_kind=cleanup_checks.MAPPING_REFUSAL_DECODED_COVERAGE,
        picture_end=None,
    )
    assert not mapping.available
    assert "cannot be limited" in mapping.problem

    # A genuine internal decoded frame hole is proved exactly and accepted; the
    # missing sample slots are filled with silence.
    hole = _frames_from_entries(_hole_entries(477_952, gap_at=2, gap=2048))
    mapping = cleanup_checks.build_sound_source_fallback_mapping(
        header,
        packets,
        _observation(477_952),
        hole,
        failure_kind=cleanup_checks.MAPPING_REFUSAL_DECODED_COVERAGE,
        picture_end=Fraction(10),
    )
    assert mapping.available
    assert mapping.real_samples == 477_952
    assert len(mapping.gaps) == 1
    assert mapping.gaps[0][1] - mapping.gaps[0][0] == Fraction(2048, 48_000)
    assert "internal hole" in mapping.explanation
    assert "filled with silence" in mapping.explanation

    # A timestamp overlap inside otherwise complete frames is accepted and
    # resolved on the timed sample timeline while holes are still filled.
    overlap_entries = _contiguous_entries(480_000)
    for index in range(2, len(overlap_entries)):
        pts, chunk, rate = overlap_entries[index]
        overlap_entries[index] = (pts - 831, chunk, rate)
    overlap_frames = _frames_from_entries(overlap_entries)
    mapping = cleanup_checks.build_sound_source_fallback_mapping(
        header,
        packets,
        _observation(480_000),
        overlap_frames,
        failure_kind=cleanup_checks.MAPPING_REFUSAL_DECODED_COVERAGE,
        picture_end=Fraction(10),
    )
    assert mapping.available
    assert mapping.real_samples == 480_000
    assert len(mapping.overlaps) == 1
    assert "overlap" in mapping.explanation

    # Independent normalized sample read must agree after conversion.
    result = held(_observation(470_000), _contiguous_frames(480_000))
    assert "does not cover the complete decoded source frame run" in result.problem

    # Decoded frames that run past packets beyond the accounted final frame are
    # a contradictory effective timing, not permission to pad.
    result = held(
        _observation(484_800),
        _contiguous_frames(484_800),
        picture_end=Fraction(10),
    )
    assert "contradictory" in result.problem

    # A non-contiguous presented packet run is never rescued by the fallback.
    holes = _packets_from_ticks(
        [(0, 48_000), (49_000, 48_000)], Fraction(1, 48_000)
    )
    mapping = cleanup_checks.build_sound_source_fallback_mapping(
        header,
        holes,
        _observation(96_000),
        _contiguous_frames(96_000),
        failure_kind=cleanup_checks.MAPPING_REFUSAL_DECODED_COVERAGE,
        picture_end=Fraction(2),
    )
    assert not mapping.available
    assert "hole or overlap" in mapping.problem

    # A missing declared duration is not a packet/declaration boundary proof.
    missing = cleanup_engine.parse_source_header(
        "\n".join([
            "stream|index=0|codec_type=video|time_base=1/30000|start_pts=0|"
            "start_time=0|duration_ts=300000|duration=10",
            "stream|index=1|codec_type=audio|sample_rate=48000|"
            "time_base=1/1000000|start_pts=0|start_time=0|duration_ts=N/A|"
            "duration=N/A",
            "format|start_time=0|duration=10",
        ])
    )
    ordinary = cleanup_checks.build_sound_source_mapping(
        missing, packets, _observation(480_000)
    )
    assert ordinary.refusal_kind == cleanup_checks.MAPPING_REFUSAL_MISSING_EVIDENCE
    # An ineligible refusal is never recomputed by the fallback.
    mapping = cleanup_checks.build_sound_source_fallback_mapping(
        missing,
        packets,
        _observation(480_000),
        _contiguous_frames(480_000),
        failure_kind=ordinary.refusal_kind,
        picture_end=Fraction(10),
    )
    assert not mapping.available
    assert "not on decoded sample coverage or a packet/declaration boundary" in mapping.problem


# ---------------------------------------------------------------------------
# Fake-tool engine controls
# ---------------------------------------------------------------------------

def _install_fallback_short_source(
    tool,
    source,
    *,
    picture_samples=480_000,
    packet_seconds=Fraction(10_002, 1000),
    reported_packet_samples=480_096,
    frame_entries=None,
    normalized_samples=480_000,
    rate=48_000,
):
    """Script one Original's ordinary source-mapping refusal and fallback facts."""
    sound_end = float(reported_packet_samples / rate)
    tool.sound_ends[str(source)] = sound_end
    tool.source_timings[str(source)] = {
        "start_time": 0,
        "duration": max(10.0, float(packet_seconds)),
        "video_start_time": 0,
        "video_duration": 10.0,
        "audio_start_time": 0,
        "audio_duration": float(packet_seconds),
        "audio": (0, float(packet_seconds)),
        "sample_rate": rate,
    }
    tool.normalized_samples[str(source)] = int(normalized_samples)
    if frame_entries is None:
        tool.audio_frames[str(source)] = _contiguous_entries(
            picture_samples, rate=rate
        )
    else:
        tool.audio_frames[str(source)] = frame_entries


def _contiguous_entries(total_samples, *, rate=48_000, start_sample=0):
    entries = []
    cursor = int(start_sample)
    remaining = int(total_samples)
    while remaining > 0:
        chunk = min(1024, remaining)
        entries.append((cursor, chunk, rate))
        cursor += chunk
        remaining -= chunk
    return entries


def _hole_entries(total_samples, *, gap_at, gap, rate=48_000):
    entries = _contiguous_entries(total_samples, rate=rate)
    for index in range(gap_at, len(entries)):
        pts, chunk, frame_rate = entries[index]
        entries[index] = (pts + int(gap), chunk, frame_rate)
    return entries


def test_fake_writer_fallback_corrects_short_and_excess_tails_once_with_report(
    tmp_path, caplog
):
    # Family A positive: disputed packet tail beyond picture end; baseline old
    # target was early, so one proved replacement retains the real in-span tail.
    day_folder, person, bin_folder = _one_person(tmp_path / "short")
    tool = FakeRecordingTool()
    source = _clip_with_sound(tool, person, sound_seconds=10.0)
    _install_fallback_short_source(tool, source)
    runner = _baseline_runner(tool, target="9.900000")
    caplog.set_level("INFO", logger="core.cleanup_engine")

    result = _engine_with_legacy_baseline(
        day_folder, tool, bin_folder, FakeClock(), target="9.900000", runner=runner
    ).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert runner.state["baseline_writes"] == 1
    assert runner.state["correction_writes"] == 1
    final = day_folder / "Alif_20260105_231500.mp4"
    assert final.is_file()
    assert not source.exists() and (bin_folder / source.name).is_file()
    frames_reads = [
        command
        for command in tool.commands
        if any("ashowinfo" in str(part) for part in command)
        and str(source) in command
    ]
    assert len(frames_reads) == 1
    assert "mapping=source_range" in caplog.text
    assert "refusal_cause=decoded_sample_coverage" in caplog.text
    assert f"source={source}" in caplog.text
    assert f"final={final}" in caplog.text
    assert "explanation=" in caplog.text
    assert "disputed" in caplog.text
    assert "outcome=written_and_proved" in caplog.text
    assert "sample boundary=480000" in caplog.text
    fixed = [line for line in note_lines(day_folder) if line.startswith("FIXED")]
    assert len(fixed) == 1 and "sound rewritten once" in fixed[0]

    # Excess tail positive: the real source sound runs past picture end; one
    # replacement trims exactly the tail beyond the proved picture end.
    case = tmp_path / "excess"
    day_folder, person, bin_folder = _one_person(case)
    tool = FakeRecordingTool()
    source = _clip_with_sound(tool, person, sound_seconds=10.2)
    _install_fallback_short_source(
        tool,
        source,
        picture_samples=489_600,
        packet_seconds=Fraction(10_202, 1000),
        reported_packet_samples=489_696,
        normalized_samples=489_600,
    )
    runner = _baseline_runner(tool, target="10.100000")
    caplog.clear()
    result = _engine_with_legacy_baseline(
        day_folder, tool, bin_folder, FakeClock(), target="10.100000", runner=runner
    ).run()
    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert runner.state["correction_writes"] == 1
    assert "sample boundary=480000" in caplog.text
    assert "trimmed real samples=9600" in caplog.text
    assert "added silence samples=0" in caplog.text
    assert "mapping=source_range" in caplog.text


def test_fake_writer_fallback_false_declared_span_pads_only_proved_short_tail(
    tmp_path, caplog
):
    day_folder, person, bin_folder = _one_person(tmp_path)
    tool = FakeRecordingTool()
    source = _clip_with_sound(tool, person, sound_seconds=9.5)
    tool.sound_ends[str(source)] = 9.5
    tool.source_timings[str(source)] = {
        "start_time": 0,
        "duration": 10.0,
        "video_start_time": 0,
        "video_duration": 10.0,
        "audio_start_time": 0,
        "audio_duration": 10.0,
        "audio": (0, 10.0),
        # The presented packets really stop at 9.5 s; the stream/formats
        # declaration still says 10.0 s.
        "audio_packets": [(0, 9.5)],
    }
    tool.normalized_samples[str(source)] = 456_000
    tool.audio_frames[str(source)] = _contiguous_entries(456_000)
    runner = _baseline_runner(tool, target="9.500000")
    caplog.set_level("INFO", logger="core.cleanup_engine")

    result = _engine_with_legacy_baseline(
        day_folder, tool, bin_folder, FakeClock(), target="9.500000", runner=runner
    ).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert runner.state["correction_writes"] == 1
    assert "sample boundary=480000" in caplog.text
    assert "added silence samples=24000" in caplog.text
    assert "trimmed real samples=0" in caplog.text
    assert "refusal_cause=packet_declaration_boundary" in caplog.text
    assert "declared" in caplog.text


def test_fake_writer_fallback_fills_internal_hole_with_silence(
    tmp_path, caplog
):
    day_folder, person, bin_folder = _one_person(tmp_path / "holefill")
    tool = FakeRecordingTool()
    source = _clip_with_sound(tool, person, sound_seconds=10.0)
    entries = _hole_entries(477_952, gap_at=2, gap=2048)
    _install_fallback_short_source(
        tool,
        source,
        reported_packet_samples=480_000,
        packet_seconds=Fraction(10),
        frame_entries=entries,
        normalized_samples=477_952,
    )
    runner = _baseline_runner(tool, target="9.900000")
    caplog.set_level("INFO", logger="core.cleanup_engine")
    result = _engine_with_legacy_baseline(
        day_folder, tool, bin_folder, FakeClock(), target="9.900000", runner=runner
    ).run()
    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert runner.state["correction_writes"] == 1
    assert "filled_internal_silence" in caplog.text or "fills 2048" in caplog.text
    assert "internal hole" in caplog.text
    assert "filled with silence" in caplog.text
    assert any(
        "aresample=async=1" in str(part)
        for command in tool.commands
        for part in command
    )


def test_fake_writer_fallback_holds_negatives_without_write(tmp_path, caplog):
    def make_case(name):
        return _one_person(tmp_path / name)

    # 1. Complete decoded read tool failure holds without a write.
    day_folder, person, bin_folder = make_case("tool")
    tool = FakeRecordingTool()
    source = _clip_with_sound(tool, person, sound_seconds=10.0)
    _install_fallback_short_source(tool, source)
    tool.audio_frames_failures.add(str(source))
    runner = _baseline_runner(tool, target="9.900000")
    caplog.clear()
    result = _engine_with_legacy_baseline(
        day_folder, tool, bin_folder, FakeClock(), target="9.900000", runner=runner
    ).run()
    assert result.exit_code == EXIT_STOPPED
    assert runner.state["correction_writes"] == 0
    assert "decoded source sound read failed" in caplog.text
    _assert_no_day_output(day_folder, source, bin_folder)

    # 3. Independent normalized read disagrees with decoded frames: hold.
    day_folder, person, bin_folder = make_case("normalized")
    tool = FakeRecordingTool()
    source = _clip_with_sound(tool, person, sound_seconds=10.0)
    _install_fallback_short_source(
        tool, source, normalized_samples=470_000
    )
    runner = _baseline_runner(tool, target="9.900000")
    caplog.clear()
    result = _engine_with_legacy_baseline(
        day_folder, tool, bin_folder, FakeClock(), target="9.900000", runner=runner
    ).run()
    assert result.exit_code == EXIT_STOPPED
    assert runner.state["correction_writes"] == 0
    assert "does not cover the complete decoded source frame run" in caplog.text
    _assert_no_day_output(day_folder, source, bin_folder)

    # 4. Baseline sound content that fails overlap corroboration holds.
    day_folder, person, bin_folder = make_case("overlap")
    tool = FakeRecordingTool()
    source = _clip_with_sound(tool, person, sound_seconds=10.0)
    _install_fallback_short_source(tool, source)

    def change_content(output, fake, command):
        fake.sound_profiles[output] = "other_content"

    runner = _baseline_runner(
        tool, target="9.900000", mutate_baseline=change_content
    )
    caplog.clear()
    result = _engine_with_legacy_baseline(
        day_folder, tool, bin_folder, FakeClock(), target="9.900000", runner=runner
    ).run()
    assert result.exit_code == EXIT_STOPPED
    assert runner.state["correction_writes"] == 0
    assert "decoded sound content" in caplog.text
    _assert_no_day_output(day_folder, source, bin_folder)


def test_fake_writer_fallback_equivalent_plan_and_failed_writes_end_budget_once(
    tmp_path, caplog
):
    # Equivalent plan: new boundary already matches the baseline's target.
    day_folder, person, bin_folder = _one_person(tmp_path / "equivalent")
    tool = FakeRecordingTool()
    source = _clip_with_sound(tool, person, sound_seconds=10.0)
    _install_fallback_short_source(tool, source)
    runner = _baseline_runner(
        tool, target="10.000000", actual_baseline_sound=9.99
    )
    caplog.set_level("INFO", logger="core.cleanup_engine")
    result = _engine_with_legacy_baseline(
        day_folder, tool, bin_folder, FakeClock(), target="10.000000", runner=runner
    ).run()
    assert result.exit_code == EXIT_STOPPED
    assert runner.state["baseline_writes"] == 1
    assert runner.state["correction_writes"] == 0
    assert "already matches the baseline's effective sound plan" in caplog.text
    assert "mapping=source_range" in caplog.text
    assert "refusal_cause=decoded_sample_coverage" in caplog.text
    _assert_no_day_output(day_folder, source, bin_folder)

    # Failed write: one write attempt, no second try, no orphan.
    day_folder, person, bin_folder = _one_person(tmp_path / "writefail")
    tool = FakeRecordingTool()
    source = _clip_with_sound(tool, person, sound_seconds=10.0)
    _install_fallback_short_source(tool, source)
    runner = _baseline_runner(
        tool, target="9.900000", fail_correction_write=True
    )
    caplog.clear()
    result = _engine_with_legacy_baseline(
        day_folder, tool, bin_folder, FakeClock(), target="9.900000", runner=runner
    ).run()
    assert result.exit_code == EXIT_STOPPED
    assert runner.state["correction_writes"] == 1
    assert "outcome=write_failed" in caplog.text
    assert "mapping=source_range" in caplog.text
    assert not any(TEMP_PREFIX in path for path in snapshot(day_folder))
    _assert_no_day_output(day_folder, source, bin_folder)

    # Failed replacement proof: one write attempt, no second try, no orphan.
    day_folder, person, bin_folder = _one_person(tmp_path / "prooffail")
    tool = FakeRecordingTool()
    source = _clip_with_sound(tool, person, sound_seconds=10.0)
    _install_fallback_short_source(tool, source)
    runner = _baseline_runner(
        tool, target="9.900000", fail_candidate_probe=True
    )
    caplog.clear()
    result = _engine_with_legacy_baseline(
        day_folder, tool, bin_folder, FakeClock(), target="9.900000", runner=runner
    ).run()
    assert result.exit_code == EXIT_STOPPED
    assert runner.state["correction_writes"] == 1
    assert "outcome=proof_unavailable" in caplog.text
    assert not any(TEMP_PREFIX in path for path in snapshot(day_folder))
    _assert_no_day_output(day_folder, source, bin_folder)


def test_fake_writer_fallback_rejects_same_count_picture_change_and_final_rollback(
    tmp_path, caplog
):
    # Same-count picture payload change in the replacement fails the
    # independent ordered-picture proof and earns no second write.
    day_folder, person, bin_folder = _one_person(tmp_path / "picture")
    tool = FakeRecordingTool()
    source = _clip_with_sound(tool, person, sound_seconds=10.0)
    _install_fallback_short_source(tool, source)

    def change_payload(output, fake, command):
        fake.picture_ids[output] = "a different ordered picture payload"

    runner = _baseline_runner(
        tool, target="9.900000", correction_action=change_payload
    )
    caplog.set_level("INFO", logger="core.cleanup_engine")
    result = _engine_with_legacy_baseline(
        day_folder, tool, bin_folder, FakeClock(), target="9.900000", runner=runner
    ).run()
    assert result.exit_code == EXIT_STOPPED
    assert runner.state["correction_writes"] == 1
    assert "failed check=replacement picture proof" in result.summary.unfinished[0]
    assert "outcome=replacement_refused" in caplog.text
    _assert_no_day_output(day_folder, source, bin_folder)

    # Final-name proof failure rolls back only this run's output and disposes
    # nothing; the Original stays exactly where it lies.
    day_folder, person, bin_folder = _one_person(tmp_path / "final")
    tool = FakeRecordingTool()
    source = _clip_with_sound(tool, person, sound_seconds=10.0)
    _install_fallback_short_source(tool, source)
    base_runner = _baseline_runner(tool, target="9.900000")
    final_name = "Alif_20260105_231500.mp4"

    def fail_final(command):
        command = list(command)
        if (
            "-show_entries" in command
            and "packet=" in command[command.index("-show_entries") + 1]
            and "-show_data_hash" in command
            and os.path.basename(str(command[-1])) == final_name
        ):
            return test_seam.LegacyCommandOutcome(1, "final sequence read failed")
        return base_runner(command)

    caplog.clear()
    result = _engine_with_legacy_baseline(
        day_folder, tool, bin_folder, FakeClock(), target="9.900000", runner=fail_final
    ).run()
    assert result.exit_code == EXIT_STOPPED
    assert base_runner.state["correction_writes"] == 1
    assert source.read_bytes() == b"clip bytes"
    assert not (day_folder / final_name).exists()
    assert list(bin_folder.iterdir()) == []
    # The rolled-back scratch returns inside the person folder under its
    # temporary name; nothing is left at the top level or disposed of.
    assert not any(TEMP_PREFIX in name for name in os.listdir(day_folder))


def test_fallback_work_is_bounded_and_unrelated_group_still_finishes(
    tmp_path, caplog
):
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    held_person = day_folder / "Broken"
    held_person.mkdir()
    good_person = day_folder / "Good"
    good_person.mkdir()
    bin_folder = tmp_path / "recycle-bin"
    bin_folder.mkdir()
    tool = FakeRecordingTool()

    held_source = write_clip(
        held_person,
        "Broken_260105_231500.mp4",
        tool,
        frames=300,
        seconds=10.0,
    )
    # Ordinary coverage refuses, and the complete decoded read fails, so this
    # person must stay held.
    _install_fallback_short_source(tool, held_source)
    tool.audio_frames_failures.add(str(held_source))
    good_source = write_clip(
        good_person,
        "Good_260105_231500.mp4",
        tool,
        frames=300,
        seconds=10.0,
    )
    tool.sound_ends[str(good_source)] = 10.0
    tool.source_timings[str(good_source)] = {
        "start_time": 0,
        "duration": 10.0,
        "video_start_time": 0,
        "video_duration": 10.0,
        "audio_start_time": 0,
        "audio_duration": 10.0,
        "audio": (0, 10.0),
    }
    caplog.set_level("INFO", logger="core.cleanup_engine")
    real = tool.__call__

    def shorten_held_baseline(command):
        outcome = real(command)
        if (
            outcome.return_code == 0
            and "-c:v" in command
            and command[command.index("-c:v") + 1] == "copy"
            and "-y" in command
            and str(held_source) in command
        ):
            output = command[-1]
            tool.sound_ends[output] = 9.9
        return outcome

    result = make_engine(
        day_folder, tool, bin_folder, FakeClock(), runner=shorten_held_baseline
    ).run()

    assert result.exit_code == EXIT_STOPPED
    # The unrelated safe person finished and was disposed of normally.
    assert (day_folder / "Good_20260105_231500.mp4").is_file()
    assert not good_source.exists()
    assert (bin_folder / good_source.name).is_file()
    # The held person kept its Original, and only one complete decoded read was
    # attempted for it; the healthy person triggered no fallback read.
    assert held_source.read_bytes() == b"clip bytes"
    assert not (day_folder / "Broken_20260105_231500.mp4").exists()
    frames_reads = [
        command
        for command in tool.commands
        if any("ashowinfo" in str(part) for part in command)
    ]
    assert len(frames_reads) == 1
    assert str(held_source) in frames_reads[0]
    assert not any(str(good_source) in command for command in frames_reads)
    assert "decoded source sound read failed" in caplog.text


def _constituent_fallback_tools():
    from test_constituent_sound_correction import (
        _assert_no_disposal,
        _constituent_runner,
        _engine_with_legacy_first_copy,
        _two_clip_day,
    )

    return (
        _two_clip_day,
        _constituent_runner,
        _engine_with_legacy_first_copy,
        _assert_no_disposal,
    )


def test_fake_constituent_fallback_correction_joins_and_verifies_final_name(
    tmp_path, caplog
):
    (
        _two_clip_day,
        _constituent_runner,
        _engine_with_legacy_first_copy,
        _assert_no_disposal,
    ) = _constituent_fallback_tools()
    tool = FakeRecordingTool()
    day_folder, person, first, second = _two_clip_day(tmp_path, tool)
    bin_box = tmp_path / "recycle-bin"
    bin_box.mkdir()
    # First Clip's complete decoded run covers the 176-picture retimed span
    # exactly, while presented packets claim a tiny disputed tail past it.
    picture_seconds = Fraction(176, 30)
    tool.source_timings[str(first)] = {
        "start_time": 0,
        "duration": float(picture_seconds) + 0.001,
        "video_start_time": 0,
        "video_duration": float(picture_seconds),
        "audio_start_time": 0,
        "audio_duration": float(picture_seconds) + 0.001,
        "audio": (0, float(picture_seconds) + 0.001),
    }
    tool.sound_ends[str(first)] = float(picture_seconds) + 0.001
    tool.normalized_samples[str(first)] = 281_600
    tool.audio_frames[str(first)] = _contiguous_entries(281_600)
    runner = _constituent_runner(tool, legacy_source=first)
    caplog.set_level("INFO", logger="core.cleanup_engine")

    result = _engine_with_legacy_first_copy(
        day_folder, tool, bin_box, FakeClock(), first, runner
    ).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert len(runner.state["correction_writes"]) == 1
    assert len(runner.state["joins"]) == 1
    assert (day_folder / "Alif_20260105_230000.mp4").is_file()
    assert not first.exists() and not second.exists()
    merged = [line for line in note_lines(day_folder) if line.startswith("MERGED")]
    assert len(merged) == 1 and "sound rewritten once" in merged[0]
    assert "mapping=source_range" in caplog.text
    assert "refusal_cause=decoded_sample_coverage" in caplog.text
    assert "exact joined D4" in caplog.text


def test_fake_refused_fallback_constituent_blocks_join_and_keeps_earlier_copy_diagnostic(
    tmp_path, caplog
):
    (
        _two_clip_day,
        _constituent_runner,
        _engine_with_legacy_first_copy,
        _assert_no_disposal,
    ) = _constituent_fallback_tools()
    tool = FakeRecordingTool()
    day_folder, person, first, second = _two_clip_day(tmp_path, tool)
    bin_box = tmp_path / "recycle-bin"
    bin_box.mkdir()
    # The second constituent's ordinary mapping refuses on coverage, and its
    # complete decoded read fails, so it is held. The first constituent's
    # verified copy is diagnostic only and no join is built.
    picture_seconds = Fraction(100, 30)
    tool.source_timings[str(second)] = {
        "start_time": 0,
        "duration": float(picture_seconds) + 0.001,
        "video_start_time": 0,
        "video_duration": float(picture_seconds),
        "audio_start_time": 0,
        "audio_duration": float(picture_seconds) + 0.001,
        "audio": (0, float(picture_seconds) + 0.001),
    }
    tool.sound_ends[str(second)] = float(picture_seconds) + 0.001
    tool.normalized_samples[str(second)] = 160_000
    tool.audio_frames_failures.add(str(second))
    runner = _constituent_runner(tool, legacy_source=second)
    caplog.set_level("INFO", logger="core.cleanup_engine")

    result = _engine_with_legacy_first_copy(
        day_folder, tool, bin_box, FakeClock(), second, runner
    ).run()

    assert result.exit_code == EXIT_STOPPED
    assert len(runner.state["correction_writes"]) == 0
    assert runner.state["joins"] == []
    assert len(runner.state["copy_writes"]) == 2
    assert "decoded source sound read failed" in caplog.text
    _assert_no_disposal(day_folder, first, second, bin_box)


FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
needs_media_tools = pytest.mark.skipif(
    FFMPEG is None or FFPROBE is None,
    reason="ffmpeg and ffprobe are not on PATH",
)


def _run(command):
    subprocess.run(
        command,
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


@needs_media_tools
def test_generated_source_frames_read_proves_contiguous_decoded_run(tmp_path):
    # Disposable generated media proves the complete selected-stream decode
    # read (ashowinfo + bounded reducer) produces a contiguous source run and
    # exact sample count, independent of the packet/declaration header.
    source = tmp_path / "generated.mp4"
    _run([
        FFMPEG, "-v", "error", "-y",
        "-f", "lavfi", "-i", "testsrc=size=320x240:rate=30:duration=2",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=1.5",
        "-frames:v", "60", "-c:v", "libx264", "-preset", "ultrafast",
        "-pix_fmt", "yuv420p", "-c:a", "aac", str(source),
    ])
    outcome = cleanup_engine.run_bounded_cleanup_command(
        cleanup_engine.build_source_audio_frames_command(FFMPEG, str(source))
    )
    assert cleanup_engine.outcome_return_code(outcome) == 0
    facts = cleanup_engine.source_audio_frames_from_outcome(outcome)
    assert facts.seen and facts.frame_count > 0
    assert facts.sample_rate == 44_100
    assert facts.total_samples == 66_150
    assert facts.first_start == 0
    assert facts.gap == 0 and facts.max_gap == 0
    assert facts.overlap == 0 and facts.max_overlap == 0
    assert facts.end == Fraction(66_150, 44_100)
