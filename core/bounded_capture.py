"""Bounded capture of one ordinary tool command's merged output.

A tool's output is drained in fixed binary chunks, decoded incrementally as
UTF-8 with replacement, and split into records without ever holding the whole
output. Only fixed-size diagnostic samples are kept for the human; whatever a
caller needs to decide something is collected by a small purpose-specific
reducer as the records pass.

The limits are deliberately small and fixed per running command:

* raw read chunks: at most 8 KiB;
* assembled text per record: at most 16 KiB (the record keeps draining, but
  stops growing);
* raw diagnostic samples: at most 16 KiB total, split into an 8 KiB head and an
  8 KiB tail, with a visible truncation marker in the formatted excerpt.
"""

import codecs
import re
import subprocess
from dataclasses import dataclass
from typing import Any, Callable, Optional, Sequence

# Per running command budgets, in raw bytes and decoded text units.
MAX_CHUNK_BYTES = 8 * 1024
MAX_RECORD_CHARS = 16 * 1024
MAX_RECORD_BYTES = 16 * 1024
MAX_DIAGNOSTIC_HEAD_BYTES = 8 * 1024
MAX_DIAGNOSTIC_TAIL_BYTES = 8 * 1024
MAX_DIAGNOSTIC_TEXT_CHARS = 16 * 1024

TRUNCATION_MARKER = "[...output truncated...]"

# The boundaries Python's own line splitting recognizes, so a record read here
# is the same line the old text capture's consumers would have seen. CR/LF and
# lone CR are handled with the split CRLF rule in the decoder below.
_LINE_BREAK = re.compile("[\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029]")


@dataclass(frozen=True)
class CaptureLimits:
    """The fixed budgets one collector run uses."""

    chunk_bytes: int = MAX_CHUNK_BYTES
    record_chars: int = MAX_RECORD_CHARS
    record_bytes: int = MAX_RECORD_BYTES
    diagnostic_head_bytes: int = MAX_DIAGNOSTIC_HEAD_BYTES
    diagnostic_tail_bytes: int = MAX_DIAGNOSTIC_TAIL_BYTES
    diagnostic_text_chars: int = MAX_DIAGNOSTIC_TEXT_CHARS


DEFAULT_LIMITS = CaptureLimits()


def bounded_text(text: str, limit: int = MAX_DIAGNOSTIC_TEXT_CHARS) -> str:
    """Return *text* cut to *limit* characters with a visible marker in the middle."""
    if len(text) <= limit:
        return text
    if limit <= len(TRUNCATION_MARKER):
        return TRUNCATION_MARKER[:limit]
    keep = limit - len(TRUNCATION_MARKER)
    head = (keep + 1) // 2
    tail = keep - head
    return text[:head] + TRUNCATION_MARKER + (text[-tail:] if tail else "")


@dataclass(frozen=True)
class CollectorStats:
    """What one collector held, for the per-command limit checks."""

    bytes_drained: int
    records: int
    oversized_records: int
    max_chunk_bytes: int
    max_record_chars: int
    max_record_bytes: int
    diagnostic_head_bytes: int
    diagnostic_tail_bytes: int
    diagnostic_text_chars: int
    peak_retained_bytes: int


class BoundedCollector:
    """Folds fixed binary chunks into bounded records and a bounded excerpt."""

    def __init__(
        self,
        *,
        limits: CaptureLimits = DEFAULT_LIMITS,
        reducer: Optional[Any] = None,
    ) -> None:
        self._limits = limits
        self._reducer = reducer
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._record_parts = []
        self._record_chars = 0
        self._record_bytes = 0
        self._record_truncated = False
        self._skip_lf = False
        self._head = bytearray()
        self._tail = bytearray()
        self._raw_seen = 0
        self._finished = False
        self._diagnostic_cache: Optional[str] = None
        self._diagnostic_truncated = False
        self._records = 0
        self._oversized_records = 0
        self._max_chunk_bytes = 0
        self._max_record_chars = 0
        self._max_record_bytes = 0
        self._peak_retained_bytes = 0

    def _note_peak(self, extra: int = 0) -> None:
        # Head and tail raw samples, the record being assembled, any extra
        # simultaneous copy (a raw chunk or the joined record), and the
        # incremental decoder's 3-byte carry.
        retained = (
            len(self._head)
            + len(self._tail)
            + self._record_bytes
            + extra
            + 3
        )
        if retained > self._peak_retained_bytes:
            self._peak_retained_bytes = retained

    # -- raw diagnostic samples ------------------------------------------------

    @property
    def _head_budget(self) -> int:
        return self._limits.diagnostic_head_bytes

    @property
    def _tail_budget(self) -> int:
        return self._limits.diagnostic_tail_bytes

    def _keep_diagnostic(self, chunk: bytes) -> None:
        self._raw_seen += len(chunk)
        room = self._head_budget - len(self._head)
        if room > 0:
            take = chunk[:room]
            self._head += take
            chunk = chunk[room:]
        if not chunk or self._tail_budget <= 0:
            return
        if len(chunk) >= self._tail_budget:
            self._tail = bytearray(chunk[-self._tail_budget:])
        else:
            self._tail += chunk
            if len(self._tail) > self._tail_budget:
                del self._tail[:len(self._tail) - self._tail_budget]

    def _format_diagnostic(self):
        limit = self._limits.diagnostic_text_chars
        raw_truncated = self._raw_seen > self._head_budget + self._tail_budget
        if raw_truncated:
            if limit <= len(TRUNCATION_MARKER):
                text = TRUNCATION_MARKER[:limit]
                self._note_formatted_peak(text)
                return text, True
            head_text = bytes(self._head).decode("utf-8", errors="replace")
            tail_text = bytes(self._tail).decode("utf-8", errors="replace")
            available = limit - len(TRUNCATION_MARKER)
            if len(head_text) > available:
                head_text = head_text[:available]
            tail_room = available - len(head_text)
            if len(tail_text) > tail_room:
                tail_text = tail_text[-tail_room:] if tail_room > 0 else ""
            text = head_text + TRUNCATION_MARKER + tail_text
            self._note_formatted_peak(text)
            return text, True
        raw = bytes(self._head) + bytes(self._tail)
        text = raw.decode("utf-8", errors="replace")
        if len(text) > limit:
            self._note_formatted_peak(text)
            return bounded_text(text, limit), True
        self._note_formatted_peak(text)
        return text, False

    def _note_formatted_peak(self, text: str) -> None:
        retained = len(self._head) + len(self._tail) + len(text)
        if retained > self._peak_retained_bytes:
            self._peak_retained_bytes = retained

    @property
    def diagnostic(self) -> str:
        """The formatted diagnostic excerpt, bounded and marked when cut."""
        if self._diagnostic_cache is None:
            text, truncated = self._format_diagnostic()
            self._diagnostic_cache = text
            self._diagnostic_truncated = truncated
        return self._diagnostic_cache

    @property
    def diagnostic_truncated(self) -> bool:
        _ = self.diagnostic
        return self._diagnostic_truncated

    @property
    def stats(self) -> CollectorStats:
        text = self.diagnostic
        return CollectorStats(
            bytes_drained=self._raw_seen,
            records=self._records,
            oversized_records=self._oversized_records,
            max_chunk_bytes=self._max_chunk_bytes,
            max_record_chars=self._max_record_chars,
            max_record_bytes=self._max_record_bytes,
            diagnostic_head_bytes=len(self._head),
            diagnostic_tail_bytes=len(self._tail),
            diagnostic_text_chars=len(text),
            peak_retained_bytes=self._peak_retained_bytes,
        )

    # -- decoded records -------------------------------------------------------

    def _append_record_text(self, text: str) -> None:
        if not text or self._record_truncated:
            return
        char_room = self._limits.record_chars - self._record_chars
        byte_room = self._limits.record_bytes - self._record_bytes
        if char_room <= 0 or byte_room <= 0:
            self._record_truncated = True
            return
        encoded = text.encode("utf-8", errors="replace")
        if len(text) > char_room or len(encoded) > byte_room:
            self._record_truncated = True
            if len(encoded) > byte_room:
                text = encoded[:byte_room].decode("utf-8", errors="ignore")
            if len(text) > char_room:
                text = text[:char_room]
        if not text:
            return
        self._record_parts.append(text)
        self._record_chars += len(text)
        self._record_bytes += len(text.encode("utf-8", errors="replace"))

    def _emit_record(self) -> None:
        text = "".join(self._record_parts)
        truncated = self._record_truncated
        # The parts and the joined text are alive together during the join.
        self._note_peak(self._record_bytes)
        self._records += 1
        if self._record_chars > self._max_record_chars:
            self._max_record_chars = self._record_chars
        if self._record_bytes > self._max_record_bytes:
            self._max_record_bytes = self._record_bytes
        if truncated:
            self._oversized_records += 1
        self._record_parts = []
        self._record_chars = 0
        self._record_bytes = 0
        self._record_truncated = False
        if self._reducer is not None:
            self._reducer.record(text, truncated)

    def _offer_stream(self, text: str) -> None:
        """Give the reducer the whole decoded stream, before any record cap.

        Purpose-specific reducers use this bounded hook to scan for literal
        markers across chunks and oversized records without keeping the text.
        """
        if not text or self._reducer is None:
            return
        stream = getattr(self._reducer, "stream", None)
        if stream is not None:
            stream(text)

    def _consume_text(self, text: str) -> None:
        position = 0
        length = len(text)
        while position < length:
            if self._skip_lf:
                self._skip_lf = False
                if text[position] == "\n":
                    position += 1
                    continue
            matched = _LINE_BREAK.search(text, position)
            if matched is None:
                self._append_record_text(text[position:])
                return
            delimiter = matched.start()
            if delimiter > position:
                self._append_record_text(text[position:delimiter])
            char = text[delimiter]
            self._emit_record()
            position = delimiter + 1
            if char == "\r":
                if position < length and text[position] == "\n":
                    position += 1
                elif position == length:
                    self._skip_lf = True

    def feed(self, chunk: bytes) -> None:
        """Drain one fixed-size raw chunk into records and the diagnostic sample."""
        if self._finished:
            raise RuntimeError("the collector is already finished")
        if not chunk:
            return
        chunk_size = max(1, self._limits.chunk_bytes)
        start = 0
        while start < len(chunk):
            piece = chunk[start:start + chunk_size]
            start += chunk_size
            if len(piece) > self._max_chunk_bytes:
                self._max_chunk_bytes = len(piece)
            self._keep_diagnostic(piece)
            self._note_peak(len(piece))
            decoded = self._decoder.decode(piece, final=False)
            self._offer_stream(decoded)
            self._consume_text(decoded)
            self._note_peak()

    def finish(self, *, complete: bool = True) -> None:
        """End the stream. A broken feed keeps only records that already ended."""
        if self._finished:
            return
        self._finished = True
        if complete:
            decoded = self._decoder.decode(b"", final=True)
            self._offer_stream(decoded)
            self._consume_text(decoded)
            if self._record_chars or self._record_truncated or self._record_parts:
                self._emit_record()
        else:
            self._record_parts = []
            self._record_chars = 0
            self._record_bytes = 0
            self._record_truncated = False


@dataclass(frozen=True)
class FirstNonBlankFacts:
    """The first nonblank record, separated from the sampled diagnostics."""

    text: str
    usable: bool
    truncated: bool


class FirstNonBlank:
    """Reducer for the tool's self-description: its first nonblank record.

    An oversized first nonblank record blocks the answer instead of letting a
    later line stand in for it: the lost tail might have been the real first
    record, so no later text can safely replace it.
    """

    def __init__(self) -> None:
        self._text = ""
        self._usable = False
        self._truncated = False
        self._decided = False

    def record(self, text: str, truncated: bool) -> None:
        if self._decided:
            return
        if truncated:
            self._truncated = True
            self._decided = True
            return
        stripped = text.strip()
        if not stripped:
            return
        self._text = stripped
        self._usable = True
        self._decided = True

    def facts(self) -> FirstNonBlankFacts:
        return FirstNonBlankFacts(
            text=self._text, usable=self._usable, truncated=self._truncated
        )


@dataclass(frozen=True)
class CapturedOutcome:
    """One finished or broken bounded command run."""

    return_code: int
    feed_complete: bool
    diagnostic: str
    diagnostic_truncated: bool
    read_error: str
    facts: Any
    stats: CollectorStats


def _start_process(command: Sequence[str]) -> subprocess.Popen:
    return subprocess.Popen(
        list(command),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _read_chunk(stream, size: int) -> bytes:
    read1 = getattr(stream, "read1", None)
    if read1 is not None:
        return read1(size)
    return stream.read(size)


def _close_stream(stream) -> None:
    if stream is None:
        return
    try:
        stream.close()
    except OSError:
        pass


def _stop_process(process) -> int:
    try:
        process.terminate()
    except Exception:
        pass
    wait = process.wait
    try:
        return wait(timeout=5)
    except TypeError:
        try:
            return wait()
        except Exception:
            return -1
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except Exception:
            pass
        try:
            return wait(timeout=5)
        except TypeError:
            try:
                return wait()
            except Exception:
                return -1
        except Exception:
            return -1
    except Exception:
        return -1


def run_bounded_command(
    command: Sequence[str],
    reducer: Optional[Any] = None,
    *,
    limits: CaptureLimits = DEFAULT_LIMITS,
    spawn: Optional[Callable[[Sequence[str]], Any]] = None,
) -> CapturedOutcome:
    """Run *command* and drain its merged output through bounded capture.

    The normal path always drains the stream to clean EOF before returning; it
    never falls back to collecting full text. A read error is reported in the
    outcome and never treated as a clean end of output.
    """
    process = (spawn or _start_process)(command)
    stream = getattr(process, "stdout", None)
    collector = BoundedCollector(limits=limits, reducer=reducer)
    feed_complete = True
    read_error = ""
    chunk_size = max(1, limits.chunk_bytes)
    try:
        try:
            if stream is not None:
                while True:
                    chunk = _read_chunk(stream, chunk_size)
                    if not chunk:
                        break
                    collector.feed(chunk)
        except (OSError, ValueError) as error:
            feed_complete = False
            read_error = bounded_text(str(error))
        collector.finish(complete=feed_complete)
    except BaseException:
        _close_stream(stream)
        _stop_process(process)
        raise
    _close_stream(stream)
    if feed_complete:
        return_code = process.wait()
    else:
        return_code = _stop_process(process)
    facts = reducer.facts() if reducer is not None else None
    return CapturedOutcome(
        return_code=return_code,
        feed_complete=feed_complete,
        diagnostic=collector.diagnostic,
        diagnostic_truncated=collector.diagnostic_truncated,
        read_error=read_error,
        facts=facts,
        stats=collector.stats,
    )
