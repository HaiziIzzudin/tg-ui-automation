"""Tickets 05: bounded Cleanup proof and healing evidence.

These tests drive the migrated reducers and runners through the same public
parsers and process boundaries Cleanup uses.  A fake process/stream is the only
process boundary touched here; no video tool is started.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from core import bounded_capture
from core import cleanup_engine
from core import cleanup_checks
from core import clip_normalizer
from core import test_seam


class FakeStream:
    def __init__(self, chunks, error=None):
        self.chunks = list(chunks)
        self.error = error
        self.closed = False

    def read(self, size=-1):
        if self.chunks:
            return self.chunks.pop(0)
        if self.error is not None:
            raise self.error
        return b""

    def read1(self, size=-1):
        return self.read(size)

    def close(self):
        self.closed = True


class FakeProcess:
    def __init__(self, chunks, return_code=0, error=None):
        self.stdout = FakeStream(chunks, error=error)
        self.return_code = return_code
        self.terminated = False
        self.killed = False
        self.waited = False

    def wait(self, timeout=None):
        self.waited = True
        return self.return_code

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True


def run_bounded(chunks, command, *, return_code=0, error=None):
    process = FakeProcess(chunks, return_code=return_code, error=error)
    outcome = bounded_capture.run_bounded_command(
        command,
        reducer=cleanup_engine.reducer_for_command(command),
        spawn=lambda ignored: process,
    )
    return outcome, process


def test_decode_facts_reducer_matches_parser_with_split_chunks_and_multibyte():
    command = cleanup_engine.build_decoded_facts_command("ffmpeg", "a.mp4")
    chunks = [
        b"fra",
        b"me=10\r\nout_time_us=1000000\r\n",
        b"frame=3",
        b"00\nout_time_us=10000000\nprogress=end\n",
    ]
    outcome, _ = run_bounded(chunks, command)
    assert outcome.feed_complete is True
    assert outcome.facts.frame == 300
    assert outcome.facts.out_time_us == 10_000_000
    assert cleanup_engine.parse_decoded_facts(
        "frame=10\r\nout_time_us=1000000\r\nframe=300\nout_time_us=10000000\nprogress=end\n"
    ).frame_count == 300


def test_sound_reading_facts_keep_absent_zero_and_broken_statuses():
    command = cleanup_engine.build_sound_facts_command("ffmpeg", "a.mp4")
    assert "-xerror" in command
    for chunks, status, expected in [
        ([b"out_time_us=N/A\nout_time_ms=N/A\nprogress=end\n"], 0, "absent"),
        ([b"out_time_us=0\nout_time_ms=N/A\nprogress=end\n"], 0, "absent"),
        ([b"out_time_us=5080000\n"], 69, "broken"),
        ([b"out_time_us=5080000\n"], -1094995529, "broken"),
        ([b"out_time_us=5080000\n"], 3199971767, "broken"),
        ([b"out_time_us=N/A\n"], -22, "absent"),
        ([b"out_time_us=1000000\n"], 0, "kept"),
    ]:
        outcome, _ = run_bounded(chunks, command, return_code=status)
        reading = cleanup_engine.sound_reading_from_outcome(outcome)
        if expected == "absent":
            assert reading.needs_silence and not reading.broken
        elif expected == "broken":
            assert reading.broken
        else:
            assert reading.usable
        assert reading == cleanup_engine.parse_sound_reading(
            b"".join(chunks).decode(), status
        )


def test_sound_peak_keeps_last_answer_and_negative_infinity():
    command = cleanup_engine.build_sound_peak_command("ffmpeg", "a.mp4")
    outcome, _ = run_bounded(
        [
            b"[Parsed_volumedetect_0] max_volume: -12.5 dB\n",
            b"noise\n",
            b"[Parsed_volumedetect_0] max_volume: -inf dB\n",
        ],
        command,
    )
    peak = cleanup_engine.sound_peak_from_outcome(outcome)
    assert peak == float("-inf")
    assert cleanup_engine.peak_says_silence(peak)


def test_picture_content_keeps_sum_pending_freeze_and_qualifying_end():
    command = cleanup_engine.build_picture_content_command("ffmpeg", "a.mp4")
    report = (
        b"frame=399\n"
        b"out_time_us=13300000\n"
        b"black_start:0 black_end:2.0 black_duration:2.0\n"
        b"black_start:3 black_end:13.266644 black_duration:11.266644\n"
        b"lavfi.freezedetect.freeze_start: 0.1\n"
        b"lavfi.freezedetect.freeze_end: 13.25\n"
    )
    outcome, _ = run_bounded(
        [report[index:index + 7] for index in range(0, len(report), 7)],
        command,
    )
    content = cleanup_engine.picture_content_from_outcome(outcome, 13.3)
    assert content.black_seconds == pytest.approx(13.266644)
    assert content.frozen_from_start is True
    # A freeze that ends early and then an unfinished freeze from late is not
    # frozen from the start.
    late = (
        "frame=399\nout_time_us=13300000\n"
        "lavfi.freezedetect.freeze_start: 0\n"
        "lavfi.freezedetect.freeze_end: 9.0\n"
        "lavfi.freezedetect.freeze_start: 5.0\n"
    ).encode()
    outcome2, _ = run_bounded([late], command)
    content2 = cleanup_engine.picture_content_from_outcome(outcome2, 13.3)
    assert content2.frozen_from_start is False
    unfinished = (
        "frame=399\nout_time_us=13300000\n"
        "lavfi.freezedetect.freeze_start: 0\n"
    ).encode()
    outcome3, _ = run_bounded([unfinished], command)
    assert cleanup_engine.picture_content_from_outcome(outcome3, 13.3).frozen_from_start is True


def test_header_facts_match_declared_span_stream_kinds_and_identity():
    command = cleanup_engine.build_declared_span_command("ffmpeg", "a.mp4")
    answer = (
        b"Input #0, mov, from 'clip.mp4':\n"
        b"  Duration: 00:01:12.50, start: 0.000000, bitrate: 100 kb/s\n"
        b"  Stream #0:0[0x1](und): Video: hevc (Main), yuv420p, 720x1280, 30 fps\n"
        b"  Stream #0:1[0x2](und): Audio: aac, 48000 Hz, stereo, fltp\n"
    )
    outcome, _ = run_bounded(
        [answer[i:i + 5] for i in range(0, len(answer), 5)], command
    )
    assert cleanup_engine.declared_span_from_outcome(outcome) == 72.5
    assert cleanup_engine.stream_kinds_from_outcome(outcome) == frozenset(
        {"Video", "Audio"}
    )
    identity = cleanup_engine.picture_identity_from_outcome(outcome)
    assert identity.frame == clip_normalizer.PORTRAIT
    assert identity.codec == clip_normalizer.FAMILY_H265


def test_disk_full_and_empty_sound_markers_found_after_diagnostic_sample():
    command = clip_normalizer.build_group_join_command(
        "list.txt", "out.mp4", cleanup_engine.datetime.datetime(2024, 1, 1), "ffmpeg"
    )
    noise = b"x" * 20_000 + b"\n"
    outcome, _ = run_bounded(
        [
            noise,
            b"middle noise\n",
            b"the drive said no space left on device\n",
        ],
        command,
        return_code=1,
    )
    failure = cleanup_engine.describe_tool_failure_outcome(outcome)
    assert "the drive ran out of room while writing" in failure.plain
    assert bounded_capture.TRUNCATION_MARKER in outcome.diagnostic
    empty_outcome, _ = run_bounded(
        [noise, b"error: Could not open encoder before EOF\n"],
        command,
        return_code=1,
    )
    empty_failure = cleanup_engine.describe_tool_failure_outcome(empty_outcome)
    assert "the sound track held no sound frames at all" in empty_failure.plain


def test_status_only_probes_keep_no_evidence_facts_but_cut_markers_keep_precedence():
    cut = clip_normalizer.build_piece_cut_command(
        "ffmpeg", "in.mp4", "piece-%03d.mp4"
    )
    cut_reducer = cleanup_engine.reducer_for_command(cut)
    assert isinstance(cut_reducer.facts(), cleanup_engine.FailureEvidence)
    outcome, _ = run_bounded(
        [
            b"no space left on device\n",
            b"Could not open encoder before EOF\n",
        ],
        cut,
        return_code=1,
    )
    failure = cleanup_engine.describe_tool_failure_outcome(outcome)
    assert "the drive ran out of room while writing" in failure.plain

    for command in (
        clip_normalizer.build_encoder_probe_command(
            "ffmpeg", clip_normalizer.ENCODER_LADDER[0]
        ),
        cleanup_engine.index_rebuild.build_rebuild_command(
            "untrunc.exe", "ref.mp4", "broken.mp4", "out.mp4"
        ),
    ):
        reducer = cleanup_engine.reducer_for_command(command)
        assert isinstance(reducer, cleanup_engine.StatusOnlyReducer)
        status_outcome, _ = run_bounded(
            [b"no space left on device\n"], command, return_code=1
        )
        assert status_outcome.facts is None
        assert bounded_capture.TRUNCATION_MARKER not in status_outcome.diagnostic
        assert cleanup_engine.outcome_diagnostic(status_outcome)


def test_markers_recognized_across_chunk_boundaries():
    command = clip_normalizer.build_group_join_command(
        "list.txt", "out.mp4", cleanup_engine.datetime.datetime(2024, 1, 1), "ffmpeg"
    )
    text = b"... then no space left on device happened"
    chunks = [bytes([byte]) for byte in text]
    outcome, _ = run_bounded(chunks, command, return_code=1)
    assert "the drive ran out of room while writing" in (
        cleanup_engine.describe_tool_failure_outcome(outcome).plain
    )


def test_incomplete_feed_is_unavailable_not_a_complete_default():
    command = cleanup_engine.build_decoded_facts_command("ffmpeg", "a.mp4")
    outcome, _ = run_bounded(
        [b"frame=300\nout_time_us=10000000\n"],
        command,
        return_code=0,
        error=OSError("pipe broke"),
    )
    assert outcome.feed_complete is False
    with pytest.raises(cleanup_engine.EvidenceUnavailable):
        cleanup_engine.decoded_facts_from_outcome(outcome)
    sound_command = cleanup_engine.build_sound_facts_command("ffmpeg", "a.mp4")
    incomplete_sound, _ = run_bounded(
        [b"out_time_us=N/A\n"],
        sound_command,
        return_code=0,
        error=OSError("pipe broke"),
    )
    with pytest.raises(cleanup_engine.EvidenceUnavailable):
        cleanup_engine.sound_reading_from_outcome(incomplete_sound)


def test_truncated_decision_bearing_record_is_unavailable_but_noise_is_not():
    command = cleanup_engine.build_decoded_facts_command("ffmpeg", "a.mp4")
    truncated = run_bounded(
        [b"frame=300" + b"x" * 20_000 + b"\n", b"frame=400\nout_time_us=1\n"],
        command,
    )[0]
    with pytest.raises(cleanup_engine.EvidenceUnavailable):
        cleanup_engine.decoded_facts_from_outcome(truncated)

    noisy = run_bounded(
        [b"z" * 100_000 + b"\nframe=300\nout_time_us=10000000\n"],
        command,
    )[0]
    facts = cleanup_engine.decoded_facts_from_outcome(noisy)
    assert facts.frame_count == 300


def test_unparseable_decision_record_is_unavailable_not_absent():
    sound = cleanup_engine.build_sound_facts_command("ffmpeg", "a.mp4")
    outcome, _ = run_bounded([b"out_time_us=not-a-number\n"], sound, return_code=0)
    with pytest.raises(cleanup_engine.EvidenceUnavailable):
        cleanup_engine.sound_reading_from_outcome(outcome)
    # N/A remains the valid absent answer; a log line that merely starts with a
    # progress-looking word is ignored just as the old parser ignored it.
    absent, _ = run_bounded([b"out_time_us=N/A\n"], sound, return_code=0)
    assert cleanup_engine.sound_reading_from_outcome(absent).needs_silence
    log_line, _ = run_bounded(
        [b"frame=   60 fps=0.0 time=00:00:02.00\nout_time_us=2000000\n"],
        cleanup_engine.build_decoded_facts_command("ffmpeg", "a.mp4"),
        return_code=0,
    )
    assert cleanup_engine.decoded_facts_from_outcome(log_line) is None


def test_measure_file_default_uses_bounded_capture_and_rejects_incomplete_feed(monkeypatch):
    seen = []
    original = bounded_capture.run_bounded_command

    def spy(command, reducer=None, **kwargs):
        seen.append((command, reducer))
        outcome = original(command, reducer=reducer, **kwargs)
        return outcome

    def fake_spawn(command):
        return FakeProcess(
            [
                b"  Stream #0:0[0x1](und): Video: h264 (High), yuv420p, 1280x720, 30 fps\n"
                b"frame=300\nout_time_us=10000000\nprogress=end\n"
                if "-vf" in command
                else b"frame=300\nout_time_us=10000000\nprogress=end\n"
                if "-vn" not in command
                else b"out_time_us=10000000\nprogress=end\n"
            ]
        )

    monkeypatch.setattr(bounded_capture, "run_bounded_command", spy)
    monkeypatch.setattr(bounded_capture, "_start_process", fake_spawn)
    monkeypatch.setattr(
        test_seam, "run_legacy_command", lambda command: (_ for _ in ()).throw(
            AssertionError("full text capture used")
        )
    )
    measured = cleanup_checks.measure_file("ffmpeg", "a.mp4")
    assert measured.pictures == 300
    # Two picture decodes, the sound decode, and the header read that puts
    # their ends on one presentation clock.
    assert len(seen) == 4

    def broken_spawn(command):
        return FakeProcess(
            [b"out_time_us=N/A\n"],
            error=OSError("sound pipe broke"),
        )

    monkeypatch.setattr(bounded_capture, "_start_process", broken_spawn)
    with pytest.raises(cleanup_engine.EvidenceUnavailable):
        cleanup_checks.measure_file("ffmpeg", "a.mp4")


# ---------------------------------------------------------------------------
# Watched runner: drain worker, heartbeat snapshots. bounded cleanup
# ---------------------------------------------------------------------------

import threading
import time

from core import tool_watchdog


def progress_line(seconds: float) -> bytes:
    return f"frame=1\nout_time_us={int(seconds * 1_000_000)}\nprogress=continue\n".encode()


class RepeatingStream:
    """Emits a fixed number of bytes without retaining them in the test."""

    def __init__(self, total: int, chunk_size: int = 8 * 1024):
        self.remaining = total
        self.chunk_size = chunk_size
        self.closed = False

    def read1(self, size=-1):
        if self.remaining <= 0:
            return b""
        take = min(self.remaining, self.chunk_size, size if size > 0 else self.chunk_size)
        self.remaining -= take
        return b"a" * take

    def close(self):
        self.closed = True


class BlockingStream:
    """Returns scripted chunks, then stays open until closed."""

    def __init__(self, chunks, gate=None):
        self.chunks = list(chunks)
        self.closed = False
        self.gate = gate

    def read1(self, size=-1):
        if self.chunks:
            return self.chunks.pop(0)
        while not self.closed:
            if self.gate is not None and self.gate.is_set():
                self.gate = None
                if self.chunks:
                    return self.chunks.pop(0)
            time.sleep(0.002)
        return b""

    def close(self):
        self.closed = True


class WorkerProcess:
    def __init__(self, chunks=None, stream=None, return_code=0, error=None):
        self.stdout = stream if stream is not None else FakeStream(
            chunks or [], error=error
        )
        self.return_code = return_code
        self.terminated = False
        self.killed = False
        self.waited = False

    def wait(self, timeout=None):
        self.waited = True
        return self.return_code

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True


def test_watched_worker_bounds_noisy_output_and_slow_gate_ticks():
    total = 2 * 1024 * 1024
    stream = RepeatingStream(total)
    process = WorkerProcess(stream=stream)
    outcome = tool_watchdog.run_watched_command(
        ["ffmpeg", "-i", "in.mp4", "out.mp4"],
        spawn=lambda command: process,
        clock=lambda: 0.0,
        poll_seconds=0.001,
        tick=lambda: time.sleep(0.02),
        reducer=cleanup_engine.FailureFactsReducer(),
    )
    assert outcome.feed_complete is True
    assert outcome.return_code == 0
    assert outcome.stats.bytes_drained == total
    assert outcome.stats.max_chunk_bytes <= bounded_capture.MAX_CHUNK_BYTES
    assert (
        outcome.stats.peak_retained_bytes
        <= bounded_capture.MAX_PEAK_RETAINED_BYTES
    )
    assert outcome.diagnostic_truncated is True
    assert len(outcome.diagnostic) <= bounded_capture.MAX_DIAGNOSTIC_TEXT_CHARS
    assert bounded_capture.TRUNCATION_MARKER in outcome.diagnostic
    assert stream.closed is True
    assert process.waited is True


def test_watched_worker_silence_after_progress_stops_child_and_reader():
    stream = BlockingStream([progress_line(1.0)])
    process = WorkerProcess(stream=stream)
    clock = {"now": 0.0}

    def tick():
        clock["now"] += 30.0

    with pytest.raises(tool_watchdog.ToolWentSilent) as stopped:
        tool_watchdog.run_watched_command(
            ["ffmpeg", "-i", "in.mp4", "out.mp4"],
            spawn=lambda command: process,
            clock=lambda: clock["now"],
            poll_seconds=0.002,
            tick=tick,
            window_seconds=120.0,
            reducer=cleanup_engine.FailureFactsReducer(),
        )
    assert process.terminated is True
    assert process.waited is True
    assert stream.closed is True
    assert "out_time_us" in stopped.value.output


def test_watched_worker_duplicate_and_backward_progress_is_silence():
    chunks = [progress_line(5.0), progress_line(5.0), progress_line(3.0)]
    stream = BlockingStream(chunks)
    process = WorkerProcess(stream=stream)
    clock = {"now": 0.0}

    with pytest.raises(tool_watchdog.ToolWentSilent):
        tool_watchdog.run_watched_command(
            ["ffmpeg", "-i", "in.mp4", "out.mp4"],
            spawn=lambda command: process,
            clock=lambda: (clock.__setitem__("now", clock["now"] + 30.0), clock["now"])[1],
            poll_seconds=0.002,
            tick=lambda: None,
            window_seconds=120.0,
            reducer=cleanup_engine.FailureFactsReducer(),
        )
    assert process.terminated is True
    assert stream.closed is True


class AdvancingStream:
    """Returns one heartbeat, waits for a gate, returns a second, then ends."""

    def __init__(self, gate):
        self.gate = gate
        self.stage = 0
        self.closed = False

    def read1(self, size=-1):
        if self.stage == 0:
            self.stage = 1
            return progress_line(1.0)
        if self.stage == 1:
            while not self.gate.is_set() and not self.closed:
                time.sleep(0.002)
            if self.closed:
                return b""
            self.stage = 2
            return progress_line(2.0)
        return b""

    def close(self):
        self.closed = True


def test_watched_worker_advancing_progress_is_not_silence():
    gate = threading.Event()
    stream = AdvancingStream(gate)
    process = WorkerProcess(stream=stream)
    clock = {"now": 0.0}
    ticks = {"count": 0}

    def tick():
        ticks["count"] += 1
        clock["now"] += 60.0
        if ticks["count"] == 2:
            gate.set()

    outcome = tool_watchdog.run_watched_command(
        ["ffmpeg", "-i", "in.mp4", "out.mp4"],
        spawn=lambda command: process,
        clock=lambda: clock["now"],
        poll_seconds=0.002,
        tick=tick,
        window_seconds=120.0,
        reducer=cleanup_engine.FailureFactsReducer(),
    )
    assert outcome.feed_complete is True
    assert outcome.return_code == 0


def test_watched_worker_completion_wins_at_the_silence_boundary():
    stream = FakeStream([progress_line(1.0)])
    process = WorkerProcess(stream=stream)
    clock = {"now": 0.0}

    def tick():
        clock["now"] += 1000.0

    outcome = tool_watchdog.run_watched_command(
        ["ffmpeg", "-i", "in.mp4", "out.mp4"],
        spawn=lambda command: process,
        clock=lambda: clock["now"],
        poll_seconds=0.001,
        tick=tick,
        window_seconds=120.0,
        reducer=cleanup_engine.FailureFactsReducer(),
    )
    assert outcome.feed_complete is True
    assert outcome.return_code == 0


def test_watched_worker_cancellation_and_reader_failure_are_separate():
    stream = BlockingStream([progress_line(1.0)])
    process = WorkerProcess(stream=stream)

    def cancel_tick():
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        tool_watchdog.run_watched_command(
            ["ffmpeg", "-i", "in.mp4", "out.mp4"],
            spawn=lambda command: process,
            clock=lambda: 0.0,
            poll_seconds=0.001,
            tick=cancel_tick,
            reducer=cleanup_engine.FailureFactsReducer(),
        )
    assert process.terminated is True
    assert stream.closed is True

    broken_stream = FakeStream([b"some output\n"], error=OSError("reader broke"))
    broken = WorkerProcess(stream=broken_stream)
    outcome = tool_watchdog.run_watched_command(
        ["ffmpeg", "-i", "in.mp4", "out.mp4"],
        spawn=lambda command: broken,
        clock=lambda: 0.0,
        poll_seconds=0.001,
        reducer=cleanup_engine.FailureFactsReducer(),
    )
    assert outcome.feed_complete is False
    assert "reader broke" in outcome.read_error
    assert broken.terminated is True
    assert broken_stream.closed is True


def test_watched_worker_progress_job_with_only_chatter_stops_at_the_window():
    stream = BlockingStream([b"chatter line\n", b"out_time_us=n/a\n"])
    process = WorkerProcess(stream=stream)
    clock = {"now": 0.0}

    def tick():
        clock["now"] += 30.0

    with pytest.raises(tool_watchdog.ToolWentSilent):
        tool_watchdog.run_watched_command(
            ["ffmpeg", "-i", "in.mp4", "out.mp4"],
            spawn=lambda command: process,
            clock=lambda: clock["now"],
            poll_seconds=0.002,
            tick=tick,
            window_seconds=120.0,
            reducer=cleanup_engine.FailureFactsReducer(),
            expect_progress=True,
        )
    assert process.terminated is True
    assert process.waited is True
    assert stream.closed is True


def test_watched_worker_short_complete_refusal_is_a_result():
    stream = FakeStream([b"cannot open the input\n"])
    process = WorkerProcess(stream=stream, return_code=1)
    clock = {"now": 0.0}

    def tick():
        clock["now"] += 30.0

    outcome = tool_watchdog.run_watched_command(
        ["ffmpeg", "-i", "in.mp4", "out.mp4"],
        spawn=lambda command: process,
        clock=lambda: clock["now"],
        poll_seconds=0.002,
        tick=tick,
        window_seconds=120.0,
        reducer=cleanup_engine.FailureFactsReducer(),
    )
    assert process.terminated is False
    assert outcome.return_code == 1
    assert "cannot open the input" in outcome.diagnostic


def test_watched_worker_returns_purpose_facts_and_rejects_incomplete_evidence():
    command = cleanup_engine.build_decoded_facts_command("ffmpeg", "a.mp4")
    answer = (
        b"  Stream #0:0[0x1](und): Video: h264 (High), yuv420p, 1280x720, 30 fps\n"
        b"frame=300\nout_time_us=10000000\nprogress=end\n"
    )
    process = WorkerProcess(stream=FakeStream([answer]))
    outcome = tool_watchdog.run_watched_command(
        command,
        spawn=lambda ignored: process,
        clock=lambda: 0.0,
        poll_seconds=0.001,
        window_seconds=120.0,
        reducer=cleanup_engine.reducer_for_command(command),
    )
    facts = cleanup_engine.decoded_facts_from_outcome(outcome)
    assert facts.frame_count == 300
    assert cleanup_engine.picture_identity_from_outcome(outcome).frame == (
        clip_normalizer.LANDSCAPE
    )
    broken = WorkerProcess(
        stream=FakeStream([b"frame=300\n"], error=OSError("pipe broke"))
    )
    incomplete = tool_watchdog.run_watched_command(
        command,
        spawn=lambda ignored: broken,
        clock=lambda: 0.0,
        poll_seconds=0.001,
        window_seconds=120.0,
        reducer=cleanup_engine.reducer_for_command(command),
    )
    with pytest.raises(cleanup_engine.EvidenceUnavailable):
        cleanup_engine.decoded_facts_from_outcome(incomplete)


# ---------------------------------------------------------------------------
# Engine parity: identical fixtures through legacy and bounded default runners
# ---------------------------------------------------------------------------

import os
import shutil

sys.path.insert(0, str(Path(__file__).parent))


class OutcomeStream:
    def __init__(self, data: bytes):
        self.data = data
        self.position = 0
        self.closed = False

    def read1(self, size=-1):
        if self.position >= len(self.data):
            return b""
        take = size if size and size > 0 else len(self.data)
        chunk = self.data[self.position:self.position + take]
        self.position += len(chunk)
        return chunk

    def read(self, size=-1):
        return self.read1(size)

    def close(self):
        self.closed = True


class OutcomeProcess:
    def __init__(self, return_code: int, text: str):
        self.stdout = OutcomeStream((text or "").encode("utf-8", errors="replace"))
        self.return_code = return_code
        self.terminated = False
        self.waited = False

    def wait(self, timeout=None):
        self.waited = True
        return self.return_code

    def terminate(self):
        self.terminated = True

    def kill(self):
        pass


def fake_spawn_for(tool, *, watched: bool):
    def spawn(command):
        command = list(command)
        if watched and command[1:4] == ["-nostats", "-progress", "pipe:1"]:
            command = [command[0], *command[4:]]
        if watched and command[1:3] == ["-progress", "pipe:1"]:
            # The watched runner adds a heartbeat to long writes; the fake
            # tool keeps seeing the write command its builder produced.
            command = [command[0], *command[3:]]
        outcome = tool(command)
        return OutcomeProcess(outcome.return_code, outcome.output)

    return spawn


def bounded_engine(day_folder, tool, bin_folder, clock, test_engine):
    from core import recording_exclusion

    root = recording_exclusion.recording_root_for_day_folder(str(day_folder))
    if not recording_exclusion.is_recording_root_enrolled(root):
        recording_exclusion.enroll_recording_root(root)
    return cleanup_engine.DayCleanup(
        str(day_folder),
        tool_path="ffmpeg",
        shape_reader=tool.shape,
        capability_probe=lambda: test_engine.Settings(),
        index_check=test_engine.ready_index_check,
        recycle=test_engine._bin_writer(bin_folder),
        recycle_probe=lambda: None,
        free_space_bytes=lambda folder: 10 ** 13,
        clock=clock.monotonic,
        sleep=clock.sleep,
        growth_check_seconds=0.0,
    )


def prepare_day(root, kind, test_engine, healing):
    from core import recording_exclusion

    if not recording_exclusion.is_recording_root_enrolled(str(root)):
        recording_exclusion.enroll_recording_root(str(root))
    day_folder = root / test_engine.DAY_FOLDER_NAME
    day_folder.mkdir()
    person = day_folder / "Alif"
    person.mkdir()
    tool = test_engine.FakeRecordingTool()
    if kind == "healthy":
        test_engine.write_clip(
            person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0
        )
        test_engine.write_clip(
            person, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0
        )
    elif kind == "damaged":
        hurt = test_engine.write_clip(
            person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        healing.damage(
            tool, hurt, readable=10.0, declared=10.0, pieces=[(150, 5.0), (150, 5.0)]
        )
    elif kind == "empty":
        import test_empty_clips as empty

        test_engine.write_clip(person, "Alif_260105_231500.mp4", tool)
        empty.write_empty_clip(person, "Alif_260105_232000.mp4", tool)
    else:
        clip = test_engine.write_clip(
            person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        tool.sounds[str(clip)] = test_engine.SOUND_ABSENT
    return day_folder, tool


@pytest.mark.parametrize("kind", ["healthy", "damaged", "soundless", "empty"])
def test_default_bounded_engine_matches_injected_legacy_runner(
    tmp_path, monkeypatch, kind
):
    import test_cleanup_engine as test_engine
    import test_healing_ladder as healing
    from core import bounded_capture as bc

    legacy_root = tmp_path / "legacy"
    bounded_root = tmp_path / "bounded"
    legacy_root.mkdir()
    bounded_root.mkdir()
    legacy_day, legacy_tool = prepare_day(legacy_root, kind, test_engine, healing)
    bounded_day, bounded_tool = prepare_day(bounded_root, kind, test_engine, healing)
    legacy_bin = tmp_path / "legacy-bin"
    bounded_bin = tmp_path / "bounded-bin"
    legacy_bin.mkdir()
    bounded_bin.mkdir()
    legacy_engine = test_engine.make_engine(
        legacy_day,
        legacy_tool,
        legacy_bin,
        test_engine.FakeClock(),
    )
    monkeypatch.setattr(
        bc, "_start_process", fake_spawn_for(bounded_tool, watched=False)
    )
    monkeypatch.setattr(
        tool_watchdog, "_start_process", fake_spawn_for(bounded_tool, watched=True)
    )
    bounded = bounded_engine(
        bounded_day,
        bounded_tool,
        bounded_bin,
        test_engine.FakeClock(),
        test_engine,
    )
    legacy_result = legacy_engine.run()
    bounded_result = bounded.run()

    assert bounded_result.exit_code == legacy_result.exit_code, bounded_result.reason
    assert bounded_result.summary.complete_line() == legacy_result.summary.complete_line()

    def stable(lines):
        return [
            line
            for line in lines
            if line.split(None, 1)
            and line.split(None, 1)[0] not in ("SUMMARY", "COMPLETE")
        ]

    assert stable(test_engine.note_lines(bounded_day)) == stable(
        test_engine.note_lines(legacy_day)
    )
    assert test_engine.summary_payloads(bounded_day) == test_engine.summary_payloads(
        legacy_day
    )
    assert sorted(os.listdir(bounded_day)) == sorted(os.listdir(legacy_day))
    assert sorted(os.listdir(bounded_bin)) == sorted(os.listdir(legacy_bin))
    assert sorted(os.listdir(bounded_bin / "Alif")) == sorted(
        os.listdir(legacy_bin / "Alif")
    ) if (bounded_bin / "Alif").exists() else not (legacy_bin / "Alif").exists()


# ---------------------------------------------------------------------------
# Extra engine parity: large counts, failures, resume and promotion order
# ---------------------------------------------------------------------------

import datetime


def _normalized_lines(lines, day_folder):
    import re

    root = str(Path(day_folder).parent)
    normalized = []
    for line in lines:
        line = line.replace(root, "<ROOT>")
        line = re.sub(r"\.daycleanup-tmp-[0-9a-f]{8}-", ".daycleanup-tmp-TOKEN-", line)
        normalized.append(line)
    return normalized


def _stable_note_lines(day_folder, test_engine):
    return _normalized_lines(
        [
            line
            for line in test_engine.note_lines(day_folder)
            if line.split(None, 1)
            and line.split(None, 1)[0] not in ("SUMMARY", "COMPLETE")
        ],
        day_folder,
    )


def _assert_parity(
    legacy_day,
    bounded_day,
    legacy_bin,
    bounded_bin,
    legacy_result,
    bounded_result,
    test_engine,
):
    assert bounded_result.exit_code == legacy_result.exit_code, bounded_result.reason
    assert (
        bounded_result.summary.complete_line()
        == legacy_result.summary.complete_line()
    )
    assert _stable_note_lines(bounded_day, test_engine) == _stable_note_lines(
        legacy_day, test_engine
    )
    assert _normalized_lines(
        test_engine.summary_payloads(bounded_day), bounded_day
    ) == _normalized_lines(test_engine.summary_payloads(legacy_day), legacy_day)
    assert sorted(os.listdir(bounded_day)) == sorted(os.listdir(legacy_day))
    assert sorted(os.listdir(bounded_bin)) == sorted(os.listdir(legacy_bin))


def _pair_roots(tmp_path):
    legacy_root = tmp_path / "legacy"
    bounded_root = tmp_path / "bounded"
    legacy_root.mkdir()
    bounded_root.mkdir()
    legacy_bin = tmp_path / "legacy-bin"
    bounded_bin = tmp_path / "bounded-bin"
    legacy_bin.mkdir()
    bounded_bin.mkdir()
    return legacy_root, bounded_root, legacy_bin, bounded_bin


def _day_and_person(root, test_engine):
    from core import recording_exclusion

    if not recording_exclusion.is_recording_root_enrolled(str(root)):
        recording_exclusion.enroll_recording_root(str(root))
    day_folder = root / test_engine.DAY_FOLDER_NAME
    day_folder.mkdir()
    person = day_folder / "Alif"
    person.mkdir()
    return day_folder, person


def test_default_bounded_large_count_day_matches_legacy_runner(
    tmp_path, monkeypatch
):
    import test_cleanup_engine as test_engine

    legacy_root, bounded_root, legacy_bin, bounded_bin = _pair_roots(tmp_path)
    legacy_day, legacy_person = _day_and_person(legacy_root, test_engine)
    bounded_day, bounded_person = _day_and_person(bounded_root, test_engine)
    legacy_tool = test_engine.FakeRecordingTool()
    bounded_tool = test_engine.FakeRecordingTool()
    for tool, person in (
        (legacy_tool, legacy_person),
        (bounded_tool, bounded_person),
    ):
        for index in range(cleanup_engine.MERGE_GROUP_MAX_CLIPS + 1):
            moment = datetime.datetime(2026, 1, 5, 21, 0, 0) + datetime.timedelta(
                minutes=2 * index
            )
            test_engine.write_clip(
                person,
                "Alif_260105_" + moment.strftime("%H%M%S") + ".mp4",
                tool,
                frames=90,
                seconds=3.0,
            )
    monkeypatch.setattr(
        bounded_capture,
        "_start_process",
        fake_spawn_for(bounded_tool, watched=False),
    )
    monkeypatch.setattr(
        tool_watchdog,
        "_start_process",
        fake_spawn_for(bounded_tool, watched=True),
    )
    legacy_engine = test_engine.make_engine(
        legacy_day, legacy_tool, legacy_bin, test_engine.FakeClock()
    )
    bounded = bounded_engine(
        bounded_day,
        bounded_tool,
        bounded_bin,
        test_engine.FakeClock(),
        test_engine,
    )

    legacy_result = legacy_engine.run()
    bounded_result = bounded.run()

    assert legacy_result.exit_code == cleanup_engine.EXIT_COMPLETE, legacy_result.reason
    _assert_parity(
        legacy_day,
        bounded_day,
        legacy_bin,
        bounded_bin,
        legacy_result,
        bounded_result,
        test_engine,
    )
    assert legacy_person.is_dir() is False
    assert bounded_person.is_dir() is False
    assert any(
        line.startswith("MERGED")
        for line in test_engine.note_lines(bounded_day)
    )
    assert len(
        [name for name in os.listdir(bounded_bin) if name.endswith(".mp4")]
    ) == cleanup_engine.MERGE_GROUP_MAX_CLIPS + 1


def _scripted_final_proof_tool(tool, final_path, *, unavailable=False):
    """Wrap *tool* so the proof at the final name fails once."""
    fired = {"done": False}
    final = str(final_path)

    def scripted(command):
        outcome = tool(command)
        if (
            not fired["done"]
            and "-progress" not in command
            and "-show_entries" not in command
            and outcome.return_code == 0
        ):
            if command and command[-1] != "-":
                tool.media[final] = (250, 10.0)
                tool.converted[final] = 250
                fired["done"] = True
                if unavailable:
                    # The final proof read reports an error status even though
                    # its output carries the picture count.
                    pass
        if unavailable and "-i" in command:
            try:
                source = command[command.index("-i") + 1]
            except ValueError:
                source = ""
            if source == final and "-progress" in command:
                return test_seam.LegacyCommandOutcome(1, outcome.output)
        return outcome

    return scripted


def _run_promotion_failure_pair(tmp_path, monkeypatch, *, unavailable=False):
    import test_cleanup_engine as test_engine

    legacy_root, bounded_root, legacy_bin, bounded_bin = _pair_roots(tmp_path)
    legacy_day, legacy_person = _day_and_person(legacy_root, test_engine)
    bounded_day, bounded_person = _day_and_person(bounded_root, test_engine)
    legacy_tool = test_engine.FakeRecordingTool()
    bounded_tool = test_engine.FakeRecordingTool()
    test_engine.write_clip(
        legacy_person, "Alif_260105_231500.mp4", legacy_tool
    )
    test_engine.write_clip(
        bounded_person, "Alif_260105_231500.mp4", bounded_tool
    )
    final_name = "Alif_20260105_231500.mp4"
    legacy_script = _scripted_final_proof_tool(
        legacy_tool, legacy_day / final_name, unavailable=unavailable
    )
    bounded_script = _scripted_final_proof_tool(
        bounded_tool, bounded_day / final_name, unavailable=unavailable
    )
    monkeypatch.setattr(
        bounded_capture,
        "_start_process",
        fake_spawn_for(bounded_script, watched=False),
    )
    monkeypatch.setattr(
        tool_watchdog,
        "_start_process",
        fake_spawn_for(bounded_script, watched=True),
    )
    legacy_engine = test_engine.make_engine(
        legacy_day,
        legacy_tool,
        legacy_bin,
        test_engine.FakeClock(),
        runner=legacy_script,
    )
    bounded = bounded_engine(
        bounded_day,
        bounded_tool,
        bounded_bin,
        test_engine.FakeClock(),
        test_engine,
    )
    return (
        test_engine,
        legacy_day,
        bounded_day,
        legacy_person,
        bounded_person,
        legacy_bin,
        bounded_bin,
        legacy_engine,
        bounded,
        legacy_script,
        bounded_script,
        legacy_tool,
        bounded_tool,
    )


def test_default_bounded_failed_final_name_proof_matches_legacy_runner(
    tmp_path, monkeypatch
):
    (
        test_engine,
        legacy_day,
        bounded_day,
        legacy_person,
        bounded_person,
        legacy_bin,
        bounded_bin,
        legacy_engine,
        bounded,
        _legacy_script,
        _bounded_script,
        _legacy_tool,
        _bounded_tool,
    ) = _run_promotion_failure_pair(tmp_path, monkeypatch)
    final_name = "Alif_20260105_231500.mp4"

    legacy_result = legacy_engine.run()
    bounded_result = bounded.run()

    assert legacy_result.exit_code == cleanup_engine.EXIT_STOPPED
    _assert_parity(
        legacy_day,
        bounded_day,
        legacy_bin,
        bounded_bin,
        legacy_result,
        bounded_result,
        test_engine,
    )
    for day, person, bin_folder in (
        (legacy_day, legacy_person, legacy_bin),
        (bounded_day, bounded_person, bounded_bin),
    ):
        assert not (day / final_name).exists()
        assert list(person.glob(".daycleanup-tmp-*" + final_name))
        assert (person / "Alif_260105_231500.mp4").read_bytes() == b"clip bytes"
        assert os.listdir(bin_folder) == []
        note = test_engine.note_lines(day)
        assert not any(
            line.startswith(("FIXED", "MERGED", "RECYCLED")) for line in note
        )


def test_default_bounded_originals_preserved_when_final_proof_unavailable(
    tmp_path, monkeypatch
):
    (
        test_engine,
        legacy_day,
        bounded_day,
        legacy_person,
        bounded_person,
        legacy_bin,
        bounded_bin,
        legacy_engine,
        bounded,
        _legacy_script,
        _bounded_script,
        _legacy_tool,
        _bounded_tool,
    ) = _run_promotion_failure_pair(
        tmp_path, monkeypatch, unavailable=True
    )
    final_name = "Alif_20260105_231500.mp4"

    legacy_result = legacy_engine.run()
    bounded_result = bounded.run()

    assert bounded_result.exit_code == cleanup_engine.EXIT_STOPPED
    _assert_parity(
        legacy_day,
        bounded_day,
        legacy_bin,
        bounded_bin,
        legacy_result,
        bounded_result,
        test_engine,
    )
    for day, person, bin_folder in (
        (legacy_day, legacy_person, legacy_bin),
        (bounded_day, bounded_person, bounded_bin),
    ):
        assert not (day / final_name).exists()
        assert (person / "Alif_260105_231500.mp4").read_bytes() == b"clip bytes"
        assert os.listdir(bin_folder) == []
        assert not any(
            line.startswith(("FIXED", "MERGED", "RECYCLED"))
            for line in test_engine.note_lines(day)
        )
        assert any(
            line.startswith("SKIPPED") and "could not be read as a day file" in line
            for line in test_engine.note_lines(day)
        )


def test_default_bounded_incomplete_final_proof_feed_preserves_originals(
    tmp_path, monkeypatch
):
    import test_cleanup_engine as test_engine

    root = tmp_path / "bounded"
    root.mkdir()
    bin_folder = tmp_path / "bin"
    bin_folder.mkdir()
    day, person = _day_and_person(root, test_engine)
    tool = test_engine.FakeRecordingTool()
    test_engine.write_clip(person, "Alif_260105_231500.mp4", tool)
    final_name = "Alif_20260105_231500.mp4"
    final_path = str(day / final_name)
    base_spawn = fake_spawn_for(tool, watched=True)

    def broken_final_proof(command):
        process = base_spawn(command)
        if "-i" in command:
            try:
                source = command[command.index("-i") + 1]
            except ValueError:
                source = ""
            if source == final_path and "-progress" in command:
                return FakeProcess(
                    [process.stdout.data],
                    return_code=process.return_code,
                    error=OSError("final proof pipe broke"),
                )
        return process

    monkeypatch.setattr(tool_watchdog, "_start_process", broken_final_proof)
    monkeypatch.setattr(
        bounded_capture, "_start_process", fake_spawn_for(tool, watched=False)
    )
    engine = bounded_engine(
        day, tool, bin_folder, test_engine.FakeClock(), test_engine
    )

    result = engine.run()

    assert result.exit_code == cleanup_engine.EXIT_STOPPED
    assert not (day / final_name).exists()
    assert (person / "Alif_260105_231500.mp4").read_bytes() == b"clip bytes"
    assert list(person.glob(".daycleanup-tmp-*" + final_name))
    assert os.listdir(bin_folder) == []
    assert not any(
        line.startswith(("FIXED", "MERGED", "RECYCLED"))
        for line in test_engine.note_lines(day)
    )
    assert any(
        line.startswith("SKIPPED") and "could not be read as a day file" in line
        for line in test_engine.note_lines(day)
    )


def test_default_bounded_interrupted_promotion_resumes_like_legacy(
    tmp_path, monkeypatch
):
    (
        test_engine,
        legacy_day,
        bounded_day,
        legacy_person,
        bounded_person,
        legacy_bin,
        bounded_bin,
        legacy_engine,
        bounded,
        legacy_script,
        bounded_script,
        legacy_tool,
        bounded_tool,
    ) = _run_promotion_failure_pair(tmp_path, monkeypatch)
    final_name = "Alif_20260105_231500.mp4"
    first_legacy = legacy_engine.run()
    first_bounded = bounded.run()
    assert first_legacy.exit_code == cleanup_engine.EXIT_STOPPED
    assert first_bounded.exit_code == cleanup_engine.EXIT_STOPPED
    _assert_parity(
        legacy_day,
        bounded_day,
        legacy_bin,
        bounded_bin,
        first_legacy,
        first_bounded,
        test_engine,
    )

    # The retry sees the same folder a real second run would see: the doubtful
    # file went back to its temporary name, the Original is still there, and
    # the final-name proof now answers honestly.
    for tool, day in ((legacy_tool, legacy_day), (bounded_tool, bounded_day)):
        tool.media.pop(str(day / final_name), None)
        tool.converted.pop(str(day / final_name), None)
    legacy_retry = test_engine.make_engine(
        legacy_day,
        legacy_tool,
        legacy_bin,
        test_engine.FakeClock(),
        runner=legacy_script,
    )
    bounded_retry = bounded_engine(
        bounded_day, bounded_tool, bounded_bin, test_engine.FakeClock(), test_engine
    )
    second_legacy = legacy_retry.run()
    second_bounded = bounded_retry.run()

    assert second_legacy.exit_code == cleanup_engine.EXIT_COMPLETE, second_legacy.reason
    _assert_parity(
        legacy_day,
        bounded_day,
        legacy_bin,
        bounded_bin,
        second_legacy,
        second_bounded,
        test_engine,
    )
    for day, person, bin_folder in (
        (legacy_day, legacy_person, legacy_bin),
        (bounded_day, bounded_person, bounded_bin),
    ):
        assert (day / final_name).is_file()
        assert (person / "Alif_260105_231500.mp4").exists() is False
        assert "Alif_260105_231500.mp4" in os.listdir(bin_folder)
        note = test_engine.note_lines(day)
        assert any(line.startswith("FIXED") for line in note)
        assert any(line.startswith("RECYCLED") for line in note)


def test_default_bounded_normal_promotion_proof_record_recycle_order_matches_legacy(
    tmp_path, monkeypatch
):
    import test_cleanup_engine as test_engine

    legacy_root, bounded_root, legacy_bin, bounded_bin = _pair_roots(tmp_path)
    legacy_day, legacy_person = _day_and_person(legacy_root, test_engine)
    bounded_day, bounded_person = _day_and_person(bounded_root, test_engine)
    legacy_tool = test_engine.FakeRecordingTool()
    bounded_tool = test_engine.FakeRecordingTool()
    test_engine.write_clip(legacy_person, "Alif_260105_231500.mp4", legacy_tool)
    test_engine.write_clip(bounded_person, "Alif_260105_231500.mp4", bounded_tool)
    final_name = "Alif_20260105_231500.mp4"

    def order_events(day_folder, tool, bin_folder):
        events = []
        final = day_folder / final_name
        original_call = tool.__call__

        def recording_tool(command):
            outcome = original_call(command)
            if "-i" in command and "-progress" in command:
                try:
                    source = command[command.index("-i") + 1]
                except ValueError:
                    source = ""
                if source == str(final):
                    events.append(
                        (
                            "final_proof",
                            final.is_file(),
                            not list(
                                (day_folder / "Alif").glob(
                                    ".daycleanup-tmp-*" + final_name
                                )
                            ),
                        )
                    )
            return outcome

        def recording_recycle(path):
            note = day_folder / cleanup_engine.DAY_NOTE_NAME
            lines = (
                note.read_text(encoding="utf-8").splitlines()
                if note.is_file()
                else []
            )
            done_marks = [
                line
                for line in lines
                if line.startswith(("FIXED", "MERGED"))
            ]
            events.append(("recycle", os.path.basename(path), bool(done_marks)))
            target = os.path.join(str(bin_folder), os.path.basename(path))
            if os.path.isdir(path):
                shutil.move(path, target)
            else:
                shutil.move(path, target)

        return recording_tool, recording_recycle, events

    legacy_tool_fn, legacy_recycle, legacy_events = order_events(
        legacy_day, legacy_tool, legacy_bin
    )
    bounded_tool_fn, bounded_recycle, bounded_events = order_events(
        bounded_day, bounded_tool, bounded_bin
    )
    monkeypatch.setattr(
        bounded_capture,
        "_start_process",
        fake_spawn_for(bounded_tool_fn, watched=False),
    )
    monkeypatch.setattr(
        tool_watchdog,
        "_start_process",
        fake_spawn_for(bounded_tool_fn, watched=True),
    )
    legacy_engine = test_engine.make_engine(
        legacy_day,
        legacy_tool,
        legacy_bin,
        test_engine.FakeClock(),
        runner=legacy_tool_fn,
        recycle=legacy_recycle,
    )
    bounded = cleanup_engine.DayCleanup(
        str(bounded_day),
        tool_path="ffmpeg",
        shape_reader=bounded_tool.shape,
        capability_probe=lambda: test_engine.Settings(),
        index_check=test_engine.ready_index_check,
        recycle=bounded_recycle,
        recycle_probe=lambda: None,
        free_space_bytes=lambda folder: 10 ** 13,
        clock=lambda: 0.0,
        sleep=lambda seconds: None,
        growth_check_seconds=0.0,
    )

    legacy_result = legacy_engine.run()
    bounded_result = bounded.run()

    assert legacy_result.exit_code == cleanup_engine.EXIT_COMPLETE
    _assert_parity(
        legacy_day,
        bounded_day,
        legacy_bin,
        bounded_bin,
        legacy_result,
        bounded_result,
        test_engine,
    )
    for day, events in ((legacy_day, legacy_events), (bounded_day, bounded_events)):
        first_recycle = next(
            index for index, event in enumerate(events) if event[0] == "recycle"
        )
        assert first_recycle > 0
        assert all(
            event == ("final_proof", True, True)
            for event in events[:first_recycle]
        )
        assert all(
            event[0] == "recycle" and event[2] is True
            for event in events[first_recycle:]
        )
        note = test_engine.note_lines(day)
        done_index = next(
            index
            for index, line in enumerate(note)
            if line.startswith(("FIXED", "MERGED"))
        )
        recycle_indexes = [
            index
            for index, line in enumerate(note)
            if line.startswith("RECYCLED")
        ]
        assert recycle_indexes
        assert done_index < min(recycle_indexes)


# ---------------------------------------------------------------------------
# Memory instrumentation: retained bytes and peak Python scratch
# ---------------------------------------------------------------------------

import tracemalloc


def _ordinary_peak(total: int, command):
    stream = RepeatingStream(total)
    process = WorkerProcess(stream=stream)
    tracemalloc.start()
    base = tracemalloc.get_traced_memory()[0]
    outcome = bounded_capture.run_bounded_command(
        command,
        reducer=cleanup_engine.reducer_for_command(command),
        spawn=lambda ignored: process,
    )
    _current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return outcome, peak - base


def _watched_peak(total: int, command):
    stream = RepeatingStream(total)
    process = WorkerProcess(stream=stream)
    tracemalloc.start()
    base = tracemalloc.get_traced_memory()[0]
    outcome = tool_watchdog.run_watched_command(
        command,
        spawn=lambda ignored: process,
        clock=lambda: 0.0,
        poll_seconds=0.001,
        reducer=cleanup_engine.reducer_for_command(command),
    )
    _current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return outcome, peak - base


@pytest.mark.parametrize("which", ["ordinary", "watched"])
def test_memory_does_not_scale_with_ten_times_output_or_long_noise(which):
    command = cleanup_engine.build_decoded_facts_command("ffmpeg", "a.mp4")
    run = _ordinary_peak if which == "ordinary" else _watched_peak
    small, small_peak = run(64 * 1024, command)
    large, large_peak = run(1024 * 1024, command)
    assert small.stats.bytes_drained == 64 * 1024
    assert large.stats.bytes_drained == 1024 * 1024
    for outcome in (small, large):
        assert outcome.stats.max_chunk_bytes <= bounded_capture.MAX_CHUNK_BYTES
        assert outcome.stats.max_record_chars <= bounded_capture.MAX_RECORD_CHARS
        assert outcome.stats.max_record_bytes <= bounded_capture.MAX_RECORD_BYTES
        assert (
        outcome.stats.peak_retained_bytes
        <= bounded_capture.MAX_PEAK_RETAINED_BYTES
    )
        assert outcome.diagnostic_truncated is True
        assert len(outcome.diagnostic) <= bounded_capture.MAX_DIAGNOSTIC_TEXT_CHARS
    assert large.stats.peak_retained_bytes <= small.stats.peak_retained_bytes + 4096
    # Peak Python scratch is bounded, not proportional to the megabyte of noise.
    assert large_peak <= small_peak + 128 * 1024


@pytest.mark.parametrize("which", ["ordinary", "watched"])
def test_failure_marker_at_end_of_oversized_delimiter_free_noise_stays_visible(which):
    command = clip_normalizer.build_group_join_command(
        "list.txt", "out.mp4", cleanup_engine.datetime.datetime(2024, 1, 1), "ffmpeg"
    )
    total = 512 * 1024
    stream = RepeatingStream(total)
    # A trailing marker after a delimiter-free burst; the stream adapter adds it
    # without the test retaining the whole output.
    original_read = stream.read1

    def read1(size=-1):
        chunk = original_read(size)
        if chunk:
            return chunk
        if not getattr(stream, "_marker_sent", False):
            stream._marker_sent = True
            return b"\nno space left on device\n"
        return b""

    stream.read1 = read1
    process = WorkerProcess(stream=stream, return_code=1)
    if which == "ordinary":
        outcome = bounded_capture.run_bounded_command(
            command,
            reducer=cleanup_engine.reducer_for_command(command),
            spawn=lambda ignored: process,
        )
    else:
        outcome = tool_watchdog.run_watched_command(
            command,
            spawn=lambda ignored: process,
            clock=lambda: 0.0,
            poll_seconds=0.001,
            reducer=cleanup_engine.reducer_for_command(command),
        )
    failure = cleanup_engine.describe_tool_failure_outcome(outcome)
    assert "the drive ran out of room while writing" in failure.plain
    assert bounded_capture.TRUNCATION_MARKER in outcome.diagnostic
