"""Ticket 06: bounded timing measurement and tool-failure behaviour.

These tests drive the bounded ffprobe header and packet reducers and the Daily
Cleanup engine through fake processes. Every measurement is generated in memory
or in the test's own temporary folder; no supplied or real media is used, and no
test accepts the full-text capture route on a default Cleanup path.
"""
import os
import sys
from fractions import Fraction
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

from core import bounded_capture
from core import cleanup_checks
from core import cleanup_engine
from core import test_seam
from core import tool_watchdog

from test_bounded_cleanup import FakeProcess, fake_spawn_for
from test_cleanup_engine import (
    EXIT_COMPLETE,
    EXIT_STOPPED,
    FakeDrive,
    make_engine,
)


HEADER_COMMAND = cleanup_engine.build_source_header_command("ffmpeg", "a.mp4")
PACKET_COMMAND = cleanup_engine.build_source_packets_command("ffmpeg", "a.mp4")

VALID_VIDEO = (
    "stream|index=0|codec_type=video|time_base=1/1000000|start_pts=0|"
    "start_time=0.000000|duration_ts=4100000|duration=4.100000"
)
VALID_AUDIO = (
    "stream|index=1|codec_type=audio|time_base=1/1000000|start_pts=0|"
    "start_time=0.000000|duration_ts=4100000|duration=4.100000"
)
VALID_FORMAT = "format|start_time=0.000000|duration=4.100000"


def header_bytes(video=VALID_VIDEO, audio=VALID_AUDIO, format_line=VALID_FORMAT, extras=()):
    lines = [video]
    if audio is not None:
        lines.append(audio)
    lines.extend(extras)
    lines.append(format_line)
    return ("\n".join(lines) + "\n").encode()


def run_source_probe(command, chunks=None, *, return_code=0, error=None, reducer=None):
    reducer = reducer or cleanup_engine.reducer_for_command(command)
    process = FakeProcess(chunks or [], return_code=return_code, error=error)
    outcome = bounded_capture.run_bounded_command(
        command, reducer=reducer, spawn=lambda _command: process
    )
    return outcome, process, reducer


def source_probe_kind(command):
    if "-show_entries" not in command:
        return None
    entries = command[command.index("-show_entries") + 1]
    return "packets" if "packet=" in entries else "header"


def source_probe_stream(command):
    if "-select_streams" not in command:
        return ""
    return command[command.index("-select_streams") + 1]


def valid_header_facts():
    return cleanup_engine.parse_source_header(header_bytes().decode())


def valid_packets_for_declared_span():
    return cleanup_engine.parse_source_packets(
        "packet|pts=0|duration=4100000\n"
    )


def valid_audio_packets_for_declared_span():
    return cleanup_engine.parse_source_packets(
        "packet|pts=0|duration=4100000\n"
    )


def packet_stream(prior_count, prior_ticks, held_ticks):
    lines = [
        f"packet|pts={index * prior_ticks}|duration={prior_ticks}\n"
        for index in range(prior_count)
    ]
    last_start = prior_count * prior_ticks
    lines.append(f"packet|pts={last_start}|duration={held_ticks}\n")
    return "".join(lines).encode()


# ---------------------------------------------------------------------------
# Bounded retained state and preserved final picture interval
# ---------------------------------------------------------------------------


def test_packet_reducer_is_bounded_for_substantially_more_records_and_keeps_interval():
    # 1,000 versus 25,000 earlier pictures share every relevant fact: same
    # time base, same first start, same last held picture (3.900000 s), and the
    # same declared container span and sound length (4.100000 s).
    def measure(prior_count):
        prior_ticks = 200_000 // prior_count
        data = packet_stream(prior_count, prior_ticks, 3_900_000)
        command = cleanup_engine.build_source_packets_command("ffmpeg", "a.mp4")
        reducer = cleanup_engine.reducer_for_command(command)
        process = FakeProcess([data])
        outcome = bounded_capture.run_bounded_command(
            command, reducer=reducer, spawn=lambda _command: process
        )
        return outcome, reducer, data

    small_out, small_reducer, small_data = measure(1_000)
    large_out, large_reducer, large_data = measure(25_000)

    assert small_out.feed_complete is True
    assert large_out.feed_complete is True
    assert large_out.stats.bytes_drained > small_out.stats.bytes_drained * 20
    assert large_out.stats.bytes_drained == len(large_data)
    assert small_out.stats.bytes_drained == len(small_data)
    assert large_out.stats.records == 25_001
    assert small_out.stats.records == 1_001
    for outcome in (small_out, large_out):
        assert outcome.stats.max_chunk_bytes <= bounded_capture.MAX_CHUNK_BYTES
        assert outcome.stats.max_record_chars <= bounded_capture.MAX_RECORD_CHARS
        assert outcome.stats.max_record_bytes <= bounded_capture.MAX_RECORD_BYTES
        assert (
            outcome.stats.peak_retained_bytes
            <= bounded_capture.MAX_PEAK_RETAINED_BYTES
        )
        assert len(outcome.diagnostic) <= bounded_capture.MAX_DIAGNOSTIC_TEXT_CHARS
        assert outcome.diagnostic_truncated is True
        assert bounded_capture.TRUNCATION_MARKER in outcome.diagnostic
        assert outcome.facts.unsafe is False
    assert small_reducer.retained_bytes() <= 2048
    assert large_reducer.retained_bytes() <= 2048
    assert large_reducer.retained_bytes() == small_reducer.retained_bytes()
    assert (
        large_out.stats.peak_retained_bytes
        <= small_out.stats.peak_retained_bytes + 4096
    )

    small = cleanup_engine.source_packets_from_outcome(small_out)
    large = cleanup_engine.source_packets_from_outcome(large_out)
    assert small.count == 1_001
    assert large.count == 25_001
    for facts in (small, large):
        assert facts.seen is True
        assert facts.min_start_ticks == 0
        assert facts.max_end_ticks == 4_100_000
        assert facts.total_duration_ticks == 4_100_000
        assert facts.gap_ticks == 0
        assert facts.overlap_ticks == 0
        assert facts.truncated is False
        assert facts.malformed is False

    header = valid_header_facts()
    audio = valid_audio_packets_for_declared_span()
    small_timing = cleanup_checks.build_source_timing(header, small, audio)
    large_timing = cleanup_checks.build_source_timing(header, large, audio)
    for timing in (small_timing, large_timing):
        assert timing.usable is True
        assert timing.declared == Fraction(41, 10)
        assert timing.picture_start == Fraction(0)
        assert timing.picture_end == Fraction(41, 10)
        assert timing.picture_span == Fraction(41, 10)
        assert timing.sound_only == Fraction(0)
        assert timing.dead_tail == Fraction(0)
        # The final held picture covers 0.200000 s to 4.100000 s: 3.900000 s.
        last_interval = timing.picture_end - Fraction(200_000, 1_000_000)
        assert last_interval == Fraction(39, 10)


def header_with_extra_streams(extra_count):
    lines = [VALID_VIDEO, VALID_AUDIO]
    for index in range(extra_count):
        lines.append(
            f"stream|index={index + 2}|codec_type=data|time_base=1/1000"
        )
    lines.append(VALID_FORMAT)
    return ("\n".join(lines) + "\n").encode()


def test_header_reducer_is_bounded_for_many_stream_records_and_keeps_timing():
    def measure(extra_count):
        data = header_with_extra_streams(extra_count)
        command = cleanup_engine.build_source_header_command("ffmpeg", "a.mp4")
        reducer = cleanup_engine.reducer_for_command(command)
        process = FakeProcess([data])
        outcome = bounded_capture.run_bounded_command(
            command, reducer=reducer, spawn=lambda _command: process
        )
        return outcome, reducer, data

    small_out, small_reducer, small_data = measure(1_000)
    large_out, large_reducer, large_data = measure(20_000)

    assert large_out.stats.bytes_drained > small_out.stats.bytes_drained * 10
    assert large_out.stats.bytes_drained == len(large_data)
    assert small_out.stats.bytes_drained == len(small_data)
    assert large_out.stats.records == 20_003
    for outcome in (small_out, large_out):
        assert (
            outcome.stats.peak_retained_bytes
            <= bounded_capture.MAX_PEAK_RETAINED_BYTES
        )
        assert len(outcome.diagnostic) <= bounded_capture.MAX_DIAGNOSTIC_TEXT_CHARS
        assert outcome.diagnostic_truncated is True
        assert bounded_capture.TRUNCATION_MARKER in outcome.diagnostic
    assert small_reducer.retained_bytes() <= 2048
    assert large_reducer.retained_bytes() <= 2048
    assert large_reducer.retained_bytes() == small_reducer.retained_bytes()
    assert (
        large_out.stats.peak_retained_bytes
        <= small_out.stats.peak_retained_bytes + 4096
    )

    small = cleanup_engine.source_header_from_outcome(small_out)
    large = cleanup_engine.source_header_from_outcome(large_out)
    assert large == small
    assert large.format_seen is True
    assert large.container_start == Fraction(0)
    assert large.container_duration == Fraction(41, 10)
    assert large.video_time_base == Fraction(1, 1_000_000)
    assert large.video_duration == Fraction(41, 10)
    assert large.audio_duration == Fraction(41, 10)
    assert large.unsafe is False
    timing = cleanup_checks.build_source_timing(
        large,
        valid_packets_for_declared_span(),
        valid_audio_packets_for_declared_span(),
    )
    assert timing.usable is True
    assert timing.picture_span == Fraction(41, 10)
    assert timing.dead_tail == Fraction(0)


# ---------------------------------------------------------------------------
# Malformed, incomplete, interrupted and truncated evidence
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_header",
    [
        pytest.param(
            header_bytes(extras=("format|half_a_field",)),
            id="malformed-field",
        ),
        pytest.param(
            header_bytes(format_line="format|start_time=0.000000|duration=oops"),
            id="bad-duration-value",
        ),
        pytest.param(
            header_bytes(extras=("mystery|key=value",)),
            id="unknown-section",
        ),
        pytest.param(
            header_bytes(
                video=(
                    "stream|index=0|codec_type=video|time_base=1/1000000|"
                    "start_pts=0|start_time=0.000000|duration_ts=-1|"
                    "duration=-0.000001"
                )
            ),
            id="negative-video-duration",
        ),
        pytest.param(
            header_bytes(extras=("stream|index=9|time_base=1/1000",)),
            id="missing-codec-type",
        ),
        pytest.param(
            header_bytes(
                video=(
                    "stream|index=0|codec_type=video|time_base=1/1000000|"
                    "start_time=oops"
                )
            ),
            id="bad-start-time",
        ),
    ],
)
def test_malformed_header_records_are_unavailable_not_zero_tail_or_success(bad_header):
    outcome, _process, _reducer = run_source_probe(HEADER_COMMAND, [bad_header])
    facts = outcome.facts
    assert facts.unsafe is True
    assert facts.malformed is True
    assert outcome.diagnostic
    with pytest.raises(cleanup_engine.EvidenceUnavailable):
        cleanup_engine.source_header_from_outcome(outcome)
    timing = cleanup_checks.build_source_timing(
        facts, valid_packets_for_declared_span()
    )
    assert timing.usable is False
    assert timing.problem
    assert timing.declared is None
    assert timing.picture_end is None


@pytest.mark.parametrize(
    "bad_packet",
    [
        pytest.param("packet|pts=oops|duration=1000\n", id="bad-pts"),
        pytest.param("packet|pts=0|duration=0\n", id="zero-duration"),
        pytest.param("packet|pts=0|duration=-5\n", id="negative-duration"),
        pytest.param("packet|pts=0\n", id="missing-duration"),
        pytest.param("packet|duration=1000\n", id="missing-pts"),
        pytest.param("packet|pts=0|duration\n", id="missing-equals"),
        pytest.param("mystery|pts=0|duration=1000\n", id="unknown-section"),
    ],
)
def test_malformed_packet_records_are_unavailable_not_zero_tail_or_success(
    bad_packet,
):
    data = ("packet|pts=0|duration=4100000\n" + bad_packet).encode()
    outcome, _process, _reducer = run_source_probe(PACKET_COMMAND, [data])
    facts = outcome.facts
    assert facts.unsafe is True
    assert facts.malformed is True
    with pytest.raises(cleanup_engine.EvidenceUnavailable):
        cleanup_engine.source_packets_from_outcome(outcome)
    timing = cleanup_checks.build_source_timing(
        valid_header_facts(), facts, valid_audio_packets_for_declared_span()
    )
    assert timing.usable is False
    assert timing.problem
    assert timing.declared is None
    assert timing.picture_end is None


def test_complete_looking_records_from_an_incomplete_feed_are_unavailable():
    header_outcome, _process, _reducer = run_source_probe(
        HEADER_COMMAND,
        [header_bytes()],
        return_code=0,
        error=OSError("source header pipe broke"),
    )
    assert header_outcome.feed_complete is False
    assert header_outcome.facts.unsafe is False
    with pytest.raises(cleanup_engine.EvidenceUnavailable):
        cleanup_engine.source_header_from_outcome(header_outcome)

    packet_outcome, _process, _reducer = run_source_probe(
        PACKET_COMMAND,
        [b"packet|pts=0|duration=4100000\n"],
        return_code=0,
        error=OSError("source packet pipe broke"),
    )
    assert packet_outcome.feed_complete is False
    assert packet_outcome.facts.unsafe is False
    with pytest.raises(cleanup_engine.EvidenceUnavailable):
        cleanup_engine.source_packets_from_outcome(packet_outcome)


def _oversized(prefix):
    return (
        prefix
        + b"pad="
        + b"x" * (bounded_capture.MAX_RECORD_CHARS + 1024)
        + b"\n"
    )


@pytest.mark.parametrize(
    ("command", "data", "expected_kind"),
    [
        pytest.param(
            HEADER_COMMAND,
            (
                (VALID_VIDEO + "\n" + VALID_AUDIO + "\n").encode()
                + _oversized(b"format|start_time=0.000000|duration=4.100000|")
            ),
            "header",
            id="header-required-format-record",
        ),
        pytest.param(
            HEADER_COMMAND,
            (
                header_bytes()
                + _oversized(
                    b"stream|index=9|codec_type=data|time_base=1/1000|"
                )
            ),
            "header",
            id="header-extra-stream-record",
        ),
        pytest.param(
            PACKET_COMMAND,
            _oversized(b"packet|pts=0|duration=4100000|"),
            "packets",
            id="packet-required-packet-record",
        ),
        pytest.param(
            PACKET_COMMAND,
            b"packet|pts=0|duration=4100000\n"
            + _oversized(b"format|start_time=0.000000|duration=4.100000|"),
            "packets",
            id="packet-extra-record",
        ),
    ],
)
def test_truncated_records_are_unsafe_and_cannot_silently_pass_proof(
    command, data, expected_kind
):
    outcome, _process, _reducer = run_source_probe(command, [data])
    facts = outcome.facts
    assert outcome.feed_complete is True
    assert outcome.diagnostic_truncated is True
    assert bounded_capture.TRUNCATION_MARKER in outcome.diagnostic
    assert facts.truncated is True
    assert facts.unsafe is True
    if expected_kind == "header":
        assert facts.malformed is False
        with pytest.raises(cleanup_engine.EvidenceUnavailable):
            cleanup_engine.source_header_from_outcome(outcome)
        timing = cleanup_checks.build_source_timing(
            facts,
            valid_packets_for_declared_span(),
            valid_audio_packets_for_declared_span(),
        )
    else:
        assert facts.malformed is False
        with pytest.raises(cleanup_engine.EvidenceUnavailable):
            cleanup_engine.source_packets_from_outcome(outcome)
        timing = cleanup_checks.build_source_timing(
            valid_header_facts(),
            facts,
            valid_audio_packets_for_declared_span(),
        )
    assert timing.usable is False
    assert timing.problem
    assert timing.declared is None
    assert timing.picture_end is None


# ---------------------------------------------------------------------------
# Default bounded engine: large packet feed and tool failures fail closed
# ---------------------------------------------------------------------------


def make_default_bounded_engine(
    day_folder,
    tool,
    bin_folder,
    clock,
    test_engine,
    *,
    free_space=None,
    disk_warn_bytes=cleanup_engine.DISK_WARN_BYTES,
    disk_stop_bytes=cleanup_engine.DISK_STOP_BYTES,
):
    return cleanup_engine.DayCleanup(
        str(day_folder),
        tool_path="ffmpeg",
        shape_reader=tool.shape,
        capability_probe=lambda: test_engine.Settings(),
        index_check=test_engine.ready_index_check,
        recycle=test_engine._bin_writer(bin_folder),
        recycle_probe=lambda: None,
        free_space_bytes=free_space or (lambda folder: 10 ** 13),
        clock=clock.monotonic,
        sleep=clock.sleep,
        growth_check_seconds=0.0,
        disk_warn_bytes=disk_warn_bytes,
        disk_stop_bytes=disk_stop_bytes,
    )


def one_clip_day(tmp_path, test_engine):
    day_folder = tmp_path / test_engine.DAY_FOLDER_NAME
    day_folder.mkdir()
    person = day_folder / "Alif"
    person.mkdir()
    tool = test_engine.FakeRecordingTool()
    clip = test_engine.write_clip(
        person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
    )
    return day_folder, person, clip, tool


def test_default_bounded_engine_passes_with_many_packet_records_and_bounded_evidence(
    tmp_path, monkeypatch
):
    import test_cleanup_engine as test_engine

    day_folder, _person, source, tool = one_clip_day(tmp_path, test_engine)
    bin_folder = tmp_path / "bin"
    bin_folder.mkdir()
    # 100,000 contiguous earlier packets of 61 ticks (6.100000 s) and one held
    # last picture of 3.900000 s: the same 10.000000 s declaration the fake tool
    # reports for the Clip.
    large_packets = packet_stream(100_000, 61, 3_900_000)
    assert len(large_packets) > 2 * 1024 * 1024

    base_spawn = fake_spawn_for(tool, watched=False)

    def spawn(command):
        if (
            source_probe_kind(command) == "packets"
            and source_probe_stream(command) == "v:0"
            and command[-1] == str(source)
        ):
            return FakeProcess([large_packets], return_code=0)
        return base_spawn(command)

    monkeypatch.setattr(bounded_capture, "_start_process", spawn)
    monkeypatch.setattr(
        tool_watchdog, "_start_process", fake_spawn_for(tool, watched=True)
    )
    outcomes = []
    original_run = bounded_capture.run_bounded_command

    def spy(command, **kwargs):
        outcome = original_run(command, **kwargs)
        outcomes.append((list(command), outcome))
        return outcome

    monkeypatch.setattr(bounded_capture, "run_bounded_command", spy)
    engine = make_default_bounded_engine(
        day_folder, tool, bin_folder, test_engine.FakeClock(), test_engine
    )

    result = engine.run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert (day_folder / "Alif_20260105_231500.mp4").is_file()
    assert source.exists() is False
    assert (bin_folder / source.name).is_file()

    packet_outcomes = [
        outcome
        for command, outcome in outcomes
        if source_probe_kind(command) == "packets"
    ]
    video_packet_outcomes = [
        outcome
        for command, outcome in outcomes
        if source_probe_kind(command) == "packets"
        and source_probe_stream(command) == "v:0"
    ]
    audio_packet_outcomes = [
        outcome
        for command, outcome in outcomes
        if source_probe_kind(command) == "packets"
        and source_probe_stream(command) == "a:0"
    ]
    header_outcomes = [
        outcome
        for command, outcome in outcomes
        if source_probe_kind(command) == "header"
    ]
    assert len(packet_outcomes) == 2
    assert len(video_packet_outcomes) == 1
    assert len(audio_packet_outcomes) == 1
    assert len(header_outcomes) == 1
    packet_outcome = video_packet_outcomes[0]
    assert packet_outcome.feed_complete is True
    assert packet_outcome.stats.bytes_drained == len(large_packets)
    assert packet_outcome.stats.records == 100_001
    assert (
        packet_outcome.stats.peak_retained_bytes
        <= bounded_capture.MAX_PEAK_RETAINED_BYTES
    )
    assert packet_outcome.stats.max_record_chars <= bounded_capture.MAX_RECORD_CHARS
    assert packet_outcome.diagnostic_truncated is True
    assert bounded_capture.TRUNCATION_MARKER in packet_outcome.diagnostic
    assert (
        len(packet_outcome.diagnostic)
        <= bounded_capture.MAX_DIAGNOSTIC_TEXT_CHARS
    )
    header = cleanup_engine.source_header_from_outcome(header_outcomes[0])
    packets = cleanup_engine.source_packets_from_outcome(packet_outcome)
    audio_packets = cleanup_engine.source_packets_from_outcome(
        audio_packet_outcomes[0]
    )
    timing = cleanup_checks.build_source_timing(header, packets, audio_packets)
    assert timing.usable is True
    assert timing.declared == Fraction(10)
    assert timing.picture_start == Fraction(0)
    assert timing.picture_end == Fraction(10)
    assert timing.picture_span == Fraction(10)
    assert timing.dead_tail == Fraction(0)
    assert timing.sound_only == Fraction(0)
    last_interval = timing.picture_end - Fraction(6_100_000, 1_000_000)
    assert last_interval == Fraction(39, 10)


@pytest.mark.parametrize("target", ["header", "packets"])
def test_default_bounded_engine_interrupted_probe_preserves_originals(
    tmp_path, monkeypatch, target
):
    import test_cleanup_engine as test_engine

    day_folder, person, source, tool = one_clip_day(tmp_path, test_engine)
    bin_folder = tmp_path / "bin"
    bin_folder.mkdir()
    base_spawn = fake_spawn_for(tool, watched=False)
    attempts = []

    def spawn(command):
        kind = source_probe_kind(command)
        if kind is not None:
            attempts.append((kind, command[-1]))
        base = base_spawn(command)
        if kind == target and command[-1] == str(source):
            return FakeProcess(
                [base.stdout.data],
                return_code=base.return_code,
                error=OSError("source probe pipe broke"),
            )
        return base

    monkeypatch.setattr(bounded_capture, "_start_process", spawn)
    monkeypatch.setattr(
        tool_watchdog, "_start_process", fake_spawn_for(tool, watched=True)
    )
    engine = make_default_bounded_engine(
        day_folder, tool, bin_folder, test_engine.FakeClock(), test_engine
    )

    result = engine.run()

    assert result.exit_code == EXIT_STOPPED
    assert source.is_file()
    assert source.read_bytes() == b"clip bytes"
    assert not list(day_folder.glob("Alif_2026*.mp4"))
    assert os.listdir(bin_folder) == []
    assert not list(person.glob(cleanup_engine.TEMP_PREFIX + "*"))
    note = test_engine.note_lines(day_folder)
    assert not any(
        line.startswith(("FIXED", "MERGED", "RECYCLED")) for line in note
    )
    assert any(
        "source time could not be verified" in line
        for line in result.summary.unfinished
    )
    target_attempts = [kind for kind, _path in attempts if kind == target]
    assert len(target_attempts) == 1
    if target == "header":
        assert not any(kind == "packets" for kind, _path in attempts)


@pytest.mark.parametrize("target", ["header", "packets"])
def test_default_bounded_engine_timed_out_probe_preserves_originals(
    tmp_path, monkeypatch, target
):
    import test_cleanup_engine as test_engine

    day_folder, person, source, tool = one_clip_day(tmp_path, test_engine)
    bin_folder = tmp_path / "bin"
    bin_folder.mkdir()
    attempts = []
    original_run = bounded_capture.run_bounded_command

    def timed(command, **kwargs):
        kind = source_probe_kind(command)
        if kind is not None:
            attempts.append((kind, command[-1]))
        if kind == target and command[-1] == str(source):
            raise TimeoutError("source probe timed out")
        return original_run(command, **kwargs)

    monkeypatch.setattr(bounded_capture, "run_bounded_command", timed)
    monkeypatch.setattr(bounded_capture, "_start_process", fake_spawn_for(tool, watched=False))
    monkeypatch.setattr(
        tool_watchdog, "_start_process", fake_spawn_for(tool, watched=True)
    )
    engine = make_default_bounded_engine(
        day_folder, tool, bin_folder, test_engine.FakeClock(), test_engine
    )

    result = engine.run()

    assert result.exit_code == EXIT_STOPPED
    assert source.is_file()
    assert source.read_bytes() == b"clip bytes"
    assert not list(day_folder.glob("Alif_2026*.mp4"))
    assert os.listdir(bin_folder) == []
    assert not list(person.glob(cleanup_engine.TEMP_PREFIX + "*"))
    note = test_engine.note_lines(day_folder)
    assert not any(
        line.startswith(("FIXED", "MERGED", "RECYCLED")) for line in note
    )
    assert any(
        "source time could not be verified" in line
        for line in result.summary.unfinished
    )
    target_attempts = [kind for kind, _path in attempts if kind == target]
    assert len(target_attempts) == 1
    if target == "header":
        assert not any(kind == "packets" for kind, _path in attempts)


# ---------------------------------------------------------------------------
# Disk refusal, cancellation, work and retry limits
# ---------------------------------------------------------------------------


def test_bounded_capture_cancellation_propagates_and_stops_the_child():
    command = cleanup_engine.build_source_packets_command("ffmpeg", "a.mp4")
    process = FakeProcess(
        [b"packet|pts=0|duration=4100000\n"],
        error=KeyboardInterrupt(),
    )
    with pytest.raises(KeyboardInterrupt):
        bounded_capture.run_bounded_command(
            command,
            reducer=cleanup_engine.reducer_for_command(command),
            spawn=lambda _command: process,
        )
    assert process.terminated is True
    assert process.stdout.closed is True


@pytest.mark.parametrize("target", ["header", "packets"])
def test_keyboard_interrupt_during_source_probe_propagates_without_retry_or_recycle(
    tmp_path, target
):
    import test_cleanup_engine as test_engine

    day_folder = tmp_path / test_engine.DAY_FOLDER_NAME
    day_folder.mkdir()
    person = day_folder / "Alif"
    person.mkdir()
    tool = test_engine.FakeRecordingTool()
    source = test_engine.write_clip(
        person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
    )
    bin_folder = tmp_path / "bin"
    bin_folder.mkdir()
    original = tool.__call__
    attempts = []

    def runner(command):
        kind = source_probe_kind(command)
        if kind is not None:
            attempts.append((kind, command[-1]))
        if kind == target and command[-1] == str(source):
            raise KeyboardInterrupt
        return original(command)

    engine = make_engine(
        day_folder, tool, bin_folder, test_engine.FakeClock(), runner=runner
    )

    with pytest.raises(KeyboardInterrupt):
        engine.run()

    assert source.is_file()
    assert source.read_bytes() == b"clip bytes"
    assert not list(day_folder.glob("Alif_2026*.mp4"))
    assert os.listdir(bin_folder) == []
    assert not list(person.glob(cleanup_engine.TEMP_PREFIX + "*"))
    note = test_engine.note_lines(day_folder)
    assert not any(
        line.startswith(("FIXED", "MERGED", "RECYCLED", "COMPLETE"))
        for line in note
    )
    target_attempts = [kind for kind, _path in attempts if kind == target]
    assert len(target_attempts) == 1
    if target == "header":
        assert not any(kind == "packets" for kind, _path in attempts)


def test_disk_refusal_before_work_runs_no_source_probe_or_write(tmp_path, monkeypatch):
    import test_cleanup_engine as test_engine

    day_folder, _person, source, tool = one_clip_day(tmp_path, test_engine)
    bin_folder = tmp_path / "bin"
    bin_folder.mkdir()
    spawned = []

    def refuse(command):
        spawned.append(list(command))
        raise AssertionError("no media command may run after a disk refusal")

    monkeypatch.setattr(bounded_capture, "_start_process", refuse)
    monkeypatch.setattr(tool_watchdog, "_start_process", refuse)
    engine = make_default_bounded_engine(
        day_folder,
        tool,
        bin_folder,
        test_engine.FakeClock(),
        test_engine,
        free_space=lambda folder: 0,
        disk_warn_bytes=1_000,
        disk_stop_bytes=100,
    )

    result = engine.run()

    assert result.exit_code == EXIT_STOPPED
    assert spawned == []
    assert source.is_file()
    assert source.read_bytes() == b"clip bytes"
    assert not list(day_folder.glob("Alif_2026*.mp4"))
    assert os.listdir(bin_folder) == []
    assert test_engine.note_lines(day_folder) == []


def test_source_timing_failure_still_stops_run_when_disk_falls_below_floor(
    tmp_path, monkeypatch
):
    import test_cleanup_engine as test_engine

    day_folder = tmp_path / test_engine.DAY_FOLDER_NAME
    day_folder.mkdir()
    alif = day_folder / "Alif"
    alif.mkdir()
    bilal = day_folder / "Bilal"
    bilal.mkdir()
    tool = test_engine.FakeRecordingTool()
    alif_clip = test_engine.write_clip(
        alif, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
    )
    bilal_clip = test_engine.write_clip(
        bilal, "Bilal_260105_231500.mp4", tool, frames=300, seconds=10.0
    )
    bin_folder = tmp_path / "bin"
    bin_folder.mkdir()
    drive = FakeDrive(10 ** 13)
    base_spawn = fake_spawn_for(tool, watched=False)
    attempts = []

    def spawn(command):
        kind = source_probe_kind(command)
        if kind is not None:
            attempts.append((kind, command[-1]))
        if kind == "packets" and command[-1] == str(alif_clip):
            drive.free = 5
            return FakeProcess(
                [b"packet|pts=bad|duration=1000\n"], return_code=0
            )
        return base_spawn(command)

    monkeypatch.setattr(bounded_capture, "_start_process", spawn)
    monkeypatch.setattr(
        tool_watchdog, "_start_process", fake_spawn_for(tool, watched=True)
    )
    engine = make_default_bounded_engine(
        day_folder,
        tool,
        bin_folder,
        test_engine.FakeClock(),
        test_engine,
        free_space=lambda folder: drive.free,
        disk_warn_bytes=1_000,
        disk_stop_bytes=100,
    )

    result = engine.run()

    assert result.exit_code == EXIT_STOPPED
    assert any("disk filled" in message for message in result.messages)
    assert alif_clip.is_file() and alif_clip.read_bytes() == b"clip bytes"
    assert bilal_clip.is_file() and bilal_clip.read_bytes() == b"clip bytes"
    assert not list(day_folder.glob("Alif_2026*.mp4"))
    assert not list(day_folder.glob("Bilal_2026*.mp4"))
    assert os.listdir(bin_folder) == []
    assert not list(alif.glob(cleanup_engine.TEMP_PREFIX + "*"))
    assert not list(bilal.glob(cleanup_engine.TEMP_PREFIX + "*"))
    note = test_engine.note_lines(day_folder)
    assert not any(
        line.startswith(("FIXED", "MERGED", "RECYCLED", "COMPLETE"))
        for line in note
    )
    assert not any(str(bilal_clip) in " ".join(map(str, c)) for c in tool.commands)
    alif_packet_attempts = [
        path for kind, path in attempts if kind == "packets" and path == str(alif_clip)
    ]
    assert len(alif_packet_attempts) == 1


def test_failed_source_timing_respects_existing_retry_limits_and_never_recycles(
    tmp_path,
):
    import test_cleanup_engine as test_engine

    day_folder = tmp_path / test_engine.DAY_FOLDER_NAME
    day_folder.mkdir()
    person = day_folder / "Alif"
    person.mkdir()
    tool = test_engine.FakeRecordingTool()
    first = test_engine.write_clip(
        person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0
    )
    second = test_engine.write_clip(
        person, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0
    )
    bin_folder = tmp_path / "bin"
    bin_folder.mkdir()
    original = tool.__call__
    probe_counts = {}

    def runner(command):
        kind = source_probe_kind(command)
        if kind is not None:
            key = (os.path.basename(command[-1]), kind)
            probe_counts[key] = probe_counts.get(key, 0) + 1
            if kind == "packets":
                return test_seam.LegacyCommandOutcome(
                    0, "packet|pts=bad|duration=1000\n"
                )
        return original(command)

    engine = make_engine(
        day_folder, tool, bin_folder, test_engine.FakeClock(), runner=runner
    )

    result = engine.run()

    assert result.exit_code == EXIT_STOPPED
    assert first.is_file() and first.read_bytes() == b"clip bytes"
    assert second.is_file() and second.read_bytes() == b"clip bytes"
    assert not list(day_folder.glob("Alif_2026*.mp4"))
    assert os.listdir(bin_folder) == []
    assert not list(person.glob(cleanup_engine.TEMP_PREFIX + "*"))
    note = test_engine.note_lines(day_folder)
    assert not any(
        line.startswith(("FIXED", "MERGED", "RECYCLED", "COMPLETE"))
        for line in note
    )
    assert any(
        "source time could not be verified" in line
        for line in result.summary.unfinished
    )
    for clip in (first, second):
        # The packet proof is attempted at most once per day build. The header
        # read is also the presentation-clock probe made once by the health read,
        # so it may run one more time than the build attempts.
        packets = probe_counts.get((clip.name, "packets"), 0)
        headers = probe_counts.get((clip.name, "header"), 0)
        assert 1 <= packets <= cleanup_engine.MAX_DAY_BUILDS
        assert 1 <= headers <= cleanup_engine.MAX_DAY_BUILDS + 1
    joins = [
        command
        for command in tool.commands
        if "-f" in command and command[command.index("-f") + 1] == "concat"
    ]
    assert 1 <= len(joins) <= cleanup_engine.MAX_DAY_BUILDS
    # The unavailable timing is not treated as damage: no healing path is tried.
    assert not any("-err_detect" in command for command in tool.commands)
    assert not any(
        "-f" in command and command[command.index("-f") + 1] == "segment"
        for command in tool.commands
    )
