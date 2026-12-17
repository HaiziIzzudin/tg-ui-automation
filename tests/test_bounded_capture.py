"""Tests for bounded command capture: fixed chunks, bounded records and diagnostics.

The collector stands in for reading a tool's merged output as one unbounded
string. These tests drive it directly through a fake process boundary, so every
chunk split, oversized record and read failure is chosen by the test.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from core import bounded_capture


class RecordingReducer:
    """Collects the records a collector emits, for assertions about boundaries."""

    def __init__(self):
        self.records = []
        self.truncated = []

    def record(self, text, truncated):
        self.records.append(text)
        self.truncated.append(truncated)

    def facts(self):
        return self.records


class FakeStream:
    """A binary stream that answers scripted chunks, then EOF or an error."""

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
    """A stand-in process with one stdout stream and a scripted exit status."""

    def __init__(self, stream, return_code=0):
        self.stdout = stream
        self.return_code = return_code
        self.waited = False
        self.terminated = False

    def wait(self, timeout=None):
        self.waited = True
        return self.return_code

    def terminate(self):
        self.terminated = True

    def kill(self):
        pass


def run_with(chunks, *, error=None, return_code=0, reducer=None, limits=None):
    stream = FakeStream(chunks, error=error)
    process = FakeProcess(stream, return_code=return_code)
    outcome = bounded_capture.run_bounded_command(
        ["tool"],
        reducer=reducer,
        limits=limits or bounded_capture.DEFAULT_LIMITS,
        spawn=lambda command: process,
    )
    return outcome, process, stream


def test_records_preserve_split_crlf_split_utf8_and_eof_without_newline():
    reducer = RecordingReducer()
    outcome, _, _ = run_with(
        [
            b"first\r",
            b"\nsecond-\xe2",
            b"\x82\xac\rthird",
            b" last",
            b"\xff",
        ],
        reducer=reducer,
    )

    assert outcome.feed_complete is True
    assert outcome.read_error == ""
    assert reducer.records == ["first", "second-\u20ac", "third last\ufffd"]
    assert all(truncated is False for truncated in reducer.truncated)


def test_records_follow_python_line_boundaries_including_unicode_splits():
    reducer = RecordingReducer()
    outcome, _, _ = run_with(
        ["alpha\u2028beta\x85gamma\vdelta\x0cepsilon".encode("utf-8")],
        reducer=reducer,
    )
    assert outcome.feed_complete is True
    assert reducer.records == ["alpha", "beta", "gamma", "delta", "epsilon"]


def test_clean_eof_and_read_error_are_different():
    clean, _, _ = run_with([b"ok\n"], reducer=RecordingReducer())
    assert clean.feed_complete is True
    assert clean.read_error == ""

    reducer = RecordingReducer()
    broken, process, stream = run_with(
        [b"partial\n", b"more"],
        error=OSError("pipe broke"),
        reducer=reducer,
    )
    assert broken.feed_complete is False
    assert "pipe broke" in broken.read_error
    assert process.terminated is True
    assert process.waited is True
    assert stream.closed is True
    # A broken feed never becomes a clean result: the first complete record is
    # kept, but the unfinished tail is not passed off as a complete record.
    assert reducer.records == ["partial"]


class MeasuringReducer:
    """Keeps only totals, so a huge test stream never grows the test's own memory."""

    def __init__(self):
        self.record_count = 0
        self.max_chars = 0
        self.oversized = 0
        self.last_line = ""
        self.first_line = ""
        self.total_chars = 0

    def record(self, text, truncated):
        self.record_count += 1
        self.max_chars = max(self.max_chars, len(text))
        self.total_chars += len(text)
        if truncated:
            self.oversized += 1
        if self.record_count == 1:
            self.first_line = text
        self.last_line = text

    def facts(self):
        return {
            "records": self.record_count,
            "max_chars": self.max_chars,
            "oversized": self.oversized,
            "first": self.first_line,
            "last": self.last_line,
            "total_chars": self.total_chars,
        }


def test_oversized_records_keep_draining_and_limits_hold():
    # One large delimiter-free record, then a normal record after it.
    chunks = [b"x" * 50_000, b"y" * 50_000, b"z" * 50_000, b"q" * 49_999]
    chunks.append(b"\nafter\n")
    total = sum(len(chunk) for chunk in chunks)
    stream = FakeStream(chunks)
    requested = []

    def record_read(size):
        requested.append(size)
        if stream.chunks:
            return stream.chunks.pop(0)
        return b""

    stream.read = record_read
    reducer = MeasuringReducer()
    process = FakeProcess(stream)
    outcome = bounded_capture.run_bounded_command(
        ["tool"], reducer=reducer, spawn=lambda command: process
    )

    assert outcome.feed_complete is True
    assert outcome.stats.bytes_drained == total
    assert all(size <= bounded_capture.MAX_CHUNK_BYTES for size in requested)
    assert outcome.stats.max_chunk_bytes <= bounded_capture.MAX_CHUNK_BYTES
    assert reducer.max_chars <= bounded_capture.MAX_RECORD_CHARS
    assert reducer.oversized == 1
    assert reducer.last_line == "after"
    assert outcome.stats.max_record_chars <= bounded_capture.MAX_RECORD_CHARS
    assert outcome.stats.max_record_bytes <= bounded_capture.MAX_RECORD_BYTES
    assert outcome.stats.diagnostic_head_bytes <= bounded_capture.MAX_DIAGNOSTIC_HEAD_BYTES
    assert outcome.stats.diagnostic_tail_bytes <= bounded_capture.MAX_DIAGNOSTIC_TAIL_BYTES
    assert (
        outcome.stats.diagnostic_head_bytes + outcome.stats.diagnostic_tail_bytes
        <= bounded_capture.MAX_DIAGNOSTIC_HEAD_BYTES
        + bounded_capture.MAX_DIAGNOSTIC_TAIL_BYTES
    )
    assert outcome.diagnostic_truncated is True
    assert bounded_capture.TRUNCATION_MARKER in outcome.diagnostic
    assert len(outcome.diagnostic) <= bounded_capture.MAX_DIAGNOSTIC_TEXT_CHARS
    assert (
        outcome.stats.peak_retained_bytes
        <= bounded_capture.MAX_PEAK_RETAINED_BYTES
    )


def test_growing_output_does_not_grow_retained_state():
    reducer = MeasuringReducer()
    chunks = [b"noise-" + b"a" * 1021 + b"\n" for _ in range(400)]
    outcome, _, _ = run_with(chunks, reducer=reducer)

    assert outcome.stats.bytes_drained == sum(len(chunk) for chunk in chunks)
    assert reducer.record_count == 400
    assert reducer.max_chars <= bounded_capture.MAX_RECORD_CHARS
    assert outcome.stats.max_chunk_bytes <= bounded_capture.MAX_CHUNK_BYTES
    assert outcome.diagnostic_truncated is True
    assert len(outcome.diagnostic) <= bounded_capture.MAX_DIAGNOSTIC_TEXT_CHARS
    assert outcome.diagnostic.startswith("noise-")
    assert (
        outcome.stats.peak_retained_bytes
        <= bounded_capture.MAX_PEAK_RETAINED_BYTES
    )


def test_multibyte_record_stays_within_char_and_byte_budgets():
    reducer = MeasuringReducer()
    outcome, _, _ = run_with(
        [("\u00e9" * 200_000).encode("utf-8")], reducer=reducer
    )
    assert reducer.record_count == 1
    assert reducer.max_chars <= bounded_capture.MAX_RECORD_CHARS
    assert reducer.oversized == 1
    assert outcome.stats.max_record_bytes <= bounded_capture.MAX_RECORD_BYTES
    assert len(reducer.first_line.encode("utf-8")) <= bounded_capture.MAX_RECORD_BYTES


def test_small_output_is_complete_and_unmarked():
    outcome, _, _ = run_with([b"first line\nsecond line\n"], reducer=MeasuringReducer())
    assert outcome.diagnostic == "first line\nsecond line\n"
    assert outcome.diagnostic_truncated is False
    assert bounded_capture.TRUNCATION_MARKER not in outcome.diagnostic


def test_peak_accounts_for_text_expansion_formatting_and_reducer_state():
    # Four-byte characters expand in Python's str storage; the peak must
    # reflect decoded copies, not only raw bytes.
    emoji = "\U0001f600" * 60_000
    expanded, _, _ = run_with(
        [emoji.encode("utf-8")], reducer=MeasuringReducer()
    )
    assert expanded.stats.bytes_drained == len(emoji.encode("utf-8"))
    assert expanded.stats.peak_retained_bytes > 64 * 1024
    assert (
        expanded.stats.peak_retained_bytes
        <= bounded_capture.MAX_PEAK_RETAINED_BYTES
    )

    # The first-identity reducer holds its own text, the record assembly holds
    # a joined copy, and formatting holds raw and decoded copies together.
    identity = bounded_capture.FirstNonBlank()
    stored, _, _ = run_with([b"x" * 16_000 + b"\n"], reducer=identity)
    assert identity.facts().text == "x" * 16_000
    assert stored.stats.peak_retained_bytes > 64 * 1024
    assert (
        stored.stats.peak_retained_bytes
        <= bounded_capture.MAX_PEAK_RETAINED_BYTES
    )

    # Formatting a diagnostic while a full record is still held and the reducer
    # already keeps an identity stays inside the documented worst-case bound.
    collector = bounded_capture.BoundedCollector(reducer=bounded_capture.FirstNonBlank())
    collector.feed(b"y" * 16_000 + b"\n")
    collector.feed(b"z" * 16_000)
    collector.feed(b"\xff" * 100_000)
    assert collector.diagnostic
    assert (
        collector.stats.peak_retained_bytes
        <= bounded_capture.MAX_PEAK_RETAINED_BYTES
    )


def test_diagnostic_truncates_at_the_byte_budget_with_a_visible_marker():
    boundary = b"a" * (
        bounded_capture.MAX_DIAGNOSTIC_HEAD_BYTES
        + bounded_capture.MAX_DIAGNOSTIC_TAIL_BYTES
    )
    fits, _, _ = run_with([boundary])
    assert fits.diagnostic_truncated is False
    assert bounded_capture.TRUNCATION_MARKER not in fits.diagnostic

    over, _, _ = run_with([boundary + b"tail"])
    assert over.diagnostic_truncated is True
    assert bounded_capture.TRUNCATION_MARKER in over.diagnostic
    assert len(over.diagnostic) <= bounded_capture.MAX_DIAGNOSTIC_TEXT_CHARS


def test_first_nonblank_identity_ignores_leading_blank_records():
    reducer = bounded_capture.FirstNonBlank()
    outcome = bounded_capture.run_bounded_command(
        ["tool"],
        reducer=reducer,
        spawn=lambda command: FakeProcess(
            FakeStream([b"\n   \n  ffmpeg version 1.2  \nCopyright someone\n"])
        ),
    )
    assert outcome.facts.text == "ffmpeg version 1.2"
    assert outcome.facts.usable is True


def test_first_nonblank_identity_is_kept_outside_the_diagnostic_sample():
    reducer = bounded_capture.FirstNonBlank()
    chunks = [b" \n" * 6000, b"ffmpeg version middle\n", b"trailing\n" * 2000]
    outcome, _, _ = run_with(chunks, reducer=reducer)
    assert outcome.facts.text == "ffmpeg version middle"
    assert outcome.facts.usable is True
    assert outcome.diagnostic_truncated is True
    assert "ffmpeg version middle" not in outcome.diagnostic


def test_oversized_first_identity_cannot_be_replaced_by_a_later_line():
    for prefix in (b"x" * 20_000, b" " * 20_000):
        reducer = bounded_capture.FirstNonBlank()
        outcome, _, _ = run_with(
            [prefix, b"\nffmpeg version later\n"], reducer=reducer
        )
        assert outcome.feed_complete is True
        assert outcome.facts.usable is False
        assert outcome.facts.text == ""


def test_unterminated_first_identity_at_clean_eof_is_recovered():
    reducer = bounded_capture.FirstNonBlank()
    outcome, _, _ = run_with([b"ffmpeg version at-eof"], reducer=reducer)
    assert outcome.feed_complete is True
    assert outcome.facts.usable is True
    assert outcome.facts.text == "ffmpeg version at-eof"


def test_incomplete_feed_marks_outcome_unfinished():
    reducer = bounded_capture.FirstNonBlank()
    outcome, _, _ = run_with(
        [b"ffmpeg version 1\n"], error=OSError("read failed"), reducer=reducer
    )
    assert outcome.feed_complete is False
    assert outcome.read_error != ""
    assert outcome.facts.text == "ffmpeg version 1"

