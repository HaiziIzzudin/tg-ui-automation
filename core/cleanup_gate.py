"""The Processing Gate: may the Daily Cleanup's processing begin and keep going?

This module owns the rule that answers the question, the gate's four states,
the settling stretch, the hourly still-holding line, and the words written into
the cleanup's own log.  It sits beside the entry program; the engine only sees
an injected boundary (``begin``, ``before_person``, ``person_started``,
``person_ended``, ``note_activity``) and stays Schedule-free and clock-free.

The facts are read fresh at every ask through :mod:`gate_facts`: the Count rule
asks the process table for live recorder children, and the Schedule rule asks
the shared Schedule file.  An unreadable answer is hostile and holds.
"""

import ctypes
import logging
import os
import signal
import time
from dataclasses import dataclass
from typing import Callable, Optional

from . import config
from . import gate_facts

logger = logging.getLogger(__name__)

# The selector's three lowercase words, sourced from the settings module alone.
GATE_COUNT = config.CLEANUP_GATE_COUNT
GATE_SCHEDULE = config.CLEANUP_GATE_SCHEDULE
GATE_OFF = config.CLEANUP_GATE_OFF
GATE_MODES = (GATE_COUNT, GATE_SCHEDULE, GATE_OFF)

# The gate's four states, named exactly as the spec names them.
STATE_HELD = "held"
STATE_OPENED = "opened"
STATE_FINISHING = "finishing then holding"
STATE_OPEN = "hold ended"

# The longest one real sleep lasts, so a stop signal is noticed inside the
# child's ten seconds even while the run holds for hours.
_STOP_SLICE_SECONDS = 0.5
# How long one still-holding step lasts.
_STILL_HOLDING_SECONDS = 3600.0


@dataclass(frozen=True)
class Reading:
    """One fresh answer from the facts: light, hostile or unreadable."""

    kind: str  # "light", "hostile" or "unreadable"
    rule: str = ""  # "count", "schedule" or "unreadable"
    count: Optional[int] = None

    @property
    def light(self) -> bool:
        return self.kind == "light"

    @property
    def unreadable(self) -> bool:
        return self.kind == "unreadable"


class ProcessingGate:
    """The one gate: one rule, four states, frozen words.

    The caller supplies the selector value and the three numbers from the
    settings, plus the boundaries (how to count recordings, how to read the
    Schedule file, the clock, the sleep and an optional stop check).  Nothing
    here reads the clock or the machine directly unless the defaults are used.
    """

    def __init__(
        self,
        mode: str = config.DEFAULT_CLEANUP_GATE,
        threshold: int = config.DEFAULT_CLEANUP_GATE_COUNT,
        settle_seconds: int = config.DEFAULT_CLEANUP_GATE_SETTLE_SECONDS,
        poll_seconds: int = config.DEFAULT_CLEANUP_GATE_POLL_SECONDS,
        *,
        count_reader: Optional[Callable[[], Optional[int]]] = None,
        schedule_facts: Optional[object] = None,
        schedule_path: Optional[str] = None,
        clock: Optional[Callable[[], float]] = None,
        sleep: Optional[Callable[[float], None]] = None,
        stop_requested: Optional[Callable[[], bool]] = None,
    ) -> None:
        self.mode = mode if mode in GATE_MODES else GATE_COUNT
        self.threshold = int(threshold)
        self.settle_seconds = int(settle_seconds)
        self.poll_seconds = max(1, int(poll_seconds))
        self._count_reader = count_reader or gate_facts.count_recordings
        if schedule_facts is None and self.mode == GATE_SCHEDULE:
            path = schedule_path or gate_facts.DEFAULT_SCHEDULE_PATH
            schedule_facts = gate_facts.ScheduleFacts(path)
        self._schedule_facts = schedule_facts
        self._clock = clock or time.monotonic
        self._sleep = sleep or time.sleep
        self._stop_requested = stop_requested or (lambda: False)

        self.state: Optional[str] = None
        self._started = False
        self._latest: Reading = Reading("hostile", "unreadable")
        self._next_ask = 0.0
        self._hold_started = 0.0
        self._next_hourly = 0.0
        self._settle_started = 0.0
        self._settle_deadline = 0.0
        self._current_person: Optional[str] = None
        self._working = False
        self._next_work_poll = 0.0
        self._hostile_reading: Optional[Reading] = None
        # Parallel admission keeps its own set of admitted groups. The ordinary
        # single Current Day File fields above stay untouched.
        self._parallel_active: set = set()

    # ------------------------------------------------------------------
    # The engine's boundary
    # ------------------------------------------------------------------

    def begin(self) -> bool:
        """Log the run's one start line, ask the first question and wait.

        Returns True when the processing may begin, False when a stop ended the
        wait.  The ``off`` path answers True at once and logs no other line.
        """
        try:
            return self._begin()
        except KeyboardInterrupt:
            return False
        except Exception as error:  # a gate fault holds, never raises
            logger.warning(f"The Processing Gate stopped waiting: {error}")
            return False

    def _begin(self) -> bool:
        if not self._started:
            self._started = True
            self._log_start()
        if self.mode == GATE_OFF:
            self.state = GATE_OFF
            return True
        reading = self._read()
        return self._handle_ask(reading)

    def before_person(self, person_name: str = "") -> bool:
        """Ask before one person's work; wait through a hold if needed."""
        try:
            return self._before_person(person_name)
        except KeyboardInterrupt:
            return False
        except Exception as error:  # a gate fault holds, never raises
            logger.warning(f"The Processing Gate stopped waiting: {error}")
            return False

    def _before_person(self, person_name: str = "") -> bool:
        if self.mode == GATE_OFF:
            return True
        now = self._clock()
        if self.state == STATE_OPEN:
            reading = self._read()
            if reading.light:
                return True
            self._enter_held(reading, now)
            return self._hold_until_open(after_ask=True)
        if self.state == STATE_HELD:
            # The hold landed after the previous person was finished.  This ask
            # point asks the facts fresh straight away.
            reading = self._read()
            if reading.light:
                self._enter_opened(now)
                return self._settle_until_open()
            self._latest = reading
            self._next_ask = now + self.poll_seconds
            return self._hold_until_open(after_ask=True)
        # Before the run's first step or while opened (normally unreachable
        # because begin() waits to completion).
        if self.state is None:
            return self.begin()
        if self.state == STATE_OPENED:
            return self._settle_until_open()
        return self._hold_until_open()

    def person_started(self, person_name: str) -> None:
        """Mark one person's Current Day File work as in hand."""
        if self.mode == GATE_OFF:
            return
        self._current_person = person_name
        self._working = True
        self._next_work_poll = self._clock() + self.poll_seconds

    def person_ended(self, person_name: str = "") -> None:
        """Mark the Current Day File work as finished; land the hold."""
        if self.mode == GATE_OFF:
            return
        if self._current_person is None:
            return
        now = self._clock()
        self._working = False
        if self.state == STATE_FINISHING:
            self.state = STATE_HELD
            self._latest = self._hostile_reading or self._latest
            self._log_held(self._latest)
            self._hold_started = now
            self._next_hourly = now + _STILL_HOLDING_SECONDS
            self._next_ask = now + self.poll_seconds
        self._current_person = None

    def note_activity(self) -> None:
        """Poll the facts while a Current Day File is in hand, when due."""
        try:
            self._note_activity()
        except Exception as error:
            logger.debug(f"The Processing Gate could not re-read its facts: {error}")

    # ------------------------------------------------------------------
    # Non-blocking admission for parallel hardware-only groups
    # ------------------------------------------------------------------

    def parallel_started(self, person_name: str) -> None:
        """Mark one admitted group as in hand on the parallel coordinator."""
        if self.mode == GATE_OFF:
            return
        self._parallel_active.add(person_name)

    def parallel_ended(self, person_name: str = "") -> None:
        """Mark one admitted group finished; land the hold once all drain."""
        if self.mode == GATE_OFF:
            return
        self._parallel_active.discard(person_name)
        if self.state == STATE_FINISHING and not self._parallel_active:
            now = self._clock()
            self.state = STATE_HELD
            self._latest = self._hostile_reading or self._latest
            self._log_held(self._latest)
            self._hold_started = now
            self._next_hourly = now + _STILL_HOLDING_SECONDS
            self._next_ask = now + self.poll_seconds

    def parallel_poll(self) -> None:
        """Sample the facts without blocking while groups build or settle."""
        try:
            self._parallel_poll()
        except Exception as error:
            logger.debug(f"The Processing Gate could not re-read its facts: {error}")

    def _parallel_poll(self) -> None:
        if self.mode == GATE_OFF or self.state is None:
            return
        now = self._clock()
        if self.state == STATE_FINISHING:
            if not self._parallel_active:
                self.state = STATE_HELD
                self._latest = self._hostile_reading or self._latest
                self._log_held(self._latest)
                self._hold_started = now
                self._next_hourly = now + _STILL_HOLDING_SECONDS
                self._next_ask = now + self.poll_seconds
                return
            if now < self._next_ask:
                return
            self._next_ask = now + self.poll_seconds
            reading = self._read()
            if not reading.light:
                self._hostile_reading = reading
                self._latest = reading
            # A light reading while draining earns no settling credit.
            return
        if self.state == STATE_HELD:
            if now < self._next_ask:
                return
            reading = self._read()
            self._latest = reading
            if reading.light:
                self._enter_opened(now)
            else:
                self._next_ask = now + self.poll_seconds
            return
        if self.state == STATE_OPENED:
            if now >= self._settle_deadline:
                reading = self._read()
                self._latest = reading
                now = self._clock()
                if not reading.light:
                    self._enter_held(reading, now)
                    return
                self._log_hold_ended()
                self.state = STATE_OPEN
                return
            if now >= self._next_ask:
                reading = self._read()
                self._latest = reading
                self._next_ask = now + self.poll_seconds
                if not reading.light:
                    self._enter_held(reading, now)
            return
        if self.state == STATE_OPEN:
            # Sample while builds are active; a hostile reading closes admission
            # and starts draining the already admitted groups.
            if now < self._next_ask:
                return
            self._next_ask = now + self.poll_seconds
            reading = self._read()
            self._latest = reading
            if not reading.light:
                self._enter_parallel_hostile(reading, now)

    def _enter_parallel_hostile(self, reading: Reading, now: float) -> None:
        self._hostile_reading = reading
        self._latest = reading
        if self._parallel_active:
            if self.state != STATE_FINISHING:
                self.state = STATE_FINISHING
                logger.info(
                    "The Processing Gate turned hostile: the admitted Current "
                    "Day Files are being finished first, then the processing holds."
                )
            self._next_ask = now + self.poll_seconds
        else:
            self._enter_held(reading, now)

    def parallel_try_admit(self) -> bool:
        """Answer non-blockingly whether one new group may be admitted now."""
        if self.mode == GATE_OFF:
            return True
        if self.state is None:
            return False
        if self.state != STATE_OPEN:
            return False
        now = self._clock()
        reading = self._read()
        self._latest = reading
        if reading.light:
            self._next_ask = now + self.poll_seconds
            return True
        self._enter_parallel_hostile(reading, now)
        return False

    def _note_activity(self) -> None:
        if self.mode == GATE_OFF or not self._working:
            return
        now = self._clock()
        if now < self._next_work_poll:
            return
        self._next_work_poll = now + self.poll_seconds
        reading = self._read()
        if self.state == STATE_FINISHING:
            # Repeated hostile polls fire nothing new; a light reading changes
            # nothing and earns no settling credit.
            return
        self._latest = reading
        if self.state == STATE_OPEN and not reading.light:
            self.state = STATE_FINISHING
            self._hostile_reading = reading
            self._log_finishing(self._current_person or "")
        # In STATE_FINISHING every reading is ignored: the frozen line fired
        # once, a light reading earns no settling credit, and the hold lands
        # when the person's work ends.

    # ------------------------------------------------------------------
    # State transitions and waits
    # ------------------------------------------------------------------

    def _handle_ask(self, reading: Reading) -> bool:
        now = self._clock()
        if reading.light:
            self._enter_opened(now)
            return self._settle_until_open()
        self._enter_held(reading, now)
        return self._hold_until_open(after_ask=True)

    def _enter_held(self, reading: Reading, now: float) -> None:
        self.state = STATE_HELD
        self._latest = reading
        self._log_held(reading)
        self._hold_started = now
        self._next_hourly = now + _STILL_HOLDING_SECONDS
        self._next_ask = now + self.poll_seconds

    def _enter_opened(self, now: float) -> None:
        self.state = STATE_OPENED
        self._log_opened()
        self._settle_started = now
        self._settle_deadline = now + self.settle_seconds
        self._next_ask = now + self.poll_seconds

    def _hold_until_open(self, after_ask: bool = False) -> bool:
        """Wait in the held state until a light reading opens the gate."""
        while True:
            now = self._clock()
            # One line an hour proves the run is waiting, not stuck.
            while now >= self._next_hourly:
                self._log_still_holding(self._latest)
                self._next_hourly += _STILL_HOLDING_SECONDS
            if self._stop():
                return False
            if now >= self._next_ask:
                reading = self._read()
                self._latest = reading
                self._next_ask = now + self.poll_seconds
                if reading.light:
                    self._enter_opened(now)
                    return self._settle_until_open()
                now = self._clock()
            wake = min(self._next_ask, self._next_hourly)
            self._sleep(self._chunk(now, wake))

    def _settle_until_open(self) -> bool:
        """Wait through the settling stretch; any hostile reading resets it."""
        if self.settle_seconds <= 0:
            self._log_hold_ended()
            self.state = STATE_OPEN
            return True
        while True:
            if self._stop():
                return False
            now = self._clock()
            if now >= self._settle_deadline:
                # A fresh read at the edge of the stretch: about to start work,
                # the answer must be light right now, not one poll ago.
                reading = self._read()
                self._latest = reading
                now = self._clock()
                if not reading.light:
                    self._enter_held(reading, now)
                    return self._hold_until_open(after_ask=True)
                self._log_hold_ended()
                self.state = STATE_OPEN
                return True
            if now >= self._next_ask:
                reading = self._read()
                self._latest = reading
                self._next_ask = now + self.poll_seconds
                if not reading.light:
                    self._enter_held(reading, now)
                    return self._hold_until_open(after_ask=True)
            wake = min(self._next_ask, self._settle_deadline)
            self._sleep(self._chunk(now, wake))

    def _chunk(self, now: float, wake: float) -> float:
        """Return the next short sleep step, never past *wake* or the slice."""
        remaining = wake - now
        if remaining <= 0:
            return _STOP_SLICE_SECONDS
        return min(remaining, _STOP_SLICE_SECONDS)

    def _stop(self) -> bool:
        try:
            return bool(self._stop_requested())
        except Exception:
            return False

    # ------------------------------------------------------------------
    # The facts
    # ------------------------------------------------------------------

    def _read(self) -> Reading:
        if self.mode == GATE_COUNT:
            try:
                count = self._count_reader()
            except Exception:
                return Reading("unreadable", "unreadable")
            if count is None:
                return Reading("unreadable", "unreadable")
            if count < self.threshold:
                return Reading("light", "count", count=count)
            return Reading("hostile", "count", count=count)
        if self.mode == GATE_SCHEDULE:
            try:
                inside = self._schedule_facts.inside_allowed_period()
            except Exception:
                return Reading("unreadable", "unreadable")
            if inside is None:
                return Reading("unreadable", "unreadable")
            if inside:
                return Reading("hostile", "schedule")
            return Reading("light", "schedule")
        return Reading("light", "")

    def _schedule_file_exists(self) -> bool:
        try:
            checker = getattr(self._schedule_facts, "file_exists", None)
            if checker is not None:
                return bool(checker())
            path = getattr(self._schedule_facts, "_path", None)
            if path:
                return os.path.isfile(path)
        except Exception:
            return False
        return True

    # ------------------------------------------------------------------
    # The frozen words (§5.1)
    # ------------------------------------------------------------------

    def _log_start(self) -> None:
        if self.mode == GATE_OFF:
            logger.info(
                "The Processing Gate is off: nothing is holding the processing."
            )
            return
        if self.mode == GATE_COUNT:
            logger.info(
                "The Processing Gate is on the Count rule: the processing only "
                f"runs while fewer than {self.threshold} recordings are running."
            )
            return
        if self.mode == GATE_SCHEDULE:
            if not self._schedule_file_exists():
                logger.info(
                    "There is no Schedule file, so the clock is inside an Allowed "
                    "Period all the time: the Processing Gate holds the processing "
                    "until the rule is changed."
                )
                return
            logger.info(
                "The Processing Gate is on the Schedule rule: the processing only "
                "runs while the clock is outside every Allowed Period."
            )

    def _log_held(self, reading: Reading) -> None:
        if reading.unreadable:
            logger.info(
                "The Processing Gate cannot read the facts it needs: the "
                "processing holds until it can."
            )
        elif reading.rule == "count":
            logger.info(
                "The Processing Gate is holding the processing: "
                f"{reading.count} recordings are running and it works only while "
                f"fewer than {self.threshold} are."
            )
        else:
            logger.info(
                "The Processing Gate is holding the processing: the clock is "
                "inside an Allowed Period."
            )

    def _log_finishing(self, name: str) -> None:
        logger.info(
            "The Processing Gate turned hostile: the Current Day File for "
            f"{name} is being finished first, then the processing holds."
        )

    def _log_opened(self) -> None:
        logger.info(
            "The Processing Gate is open again: the processing goes on in "
            f"{self.settle_seconds} seconds if the gate stays open."
        )

    def _log_hold_ended(self) -> None:
        logger.info(
            f"The Processing Gate stayed open for {self.settle_seconds} seconds: "
            "the processing is going on."
        )

    def _log_still_holding(self, reading: Reading) -> None:
        if reading.unreadable:
            logger.info(
                "The Processing Gate is still holding the processing: the facts "
                "still cannot be read."
            )
        elif reading.rule == "count":
            logger.info(
                "The Processing Gate is still holding the processing: "
                f"{reading.count} recordings are running."
            )
        else:
            logger.info(
                "The Processing Gate is still holding the processing: the clock "
                "is still inside an Allowed Period."
            )


# ----------------------------------------------------------------------
# The stop signal (the same shape the List Recorder uses)
# ----------------------------------------------------------------------

_CTRL_C_EVENT = 0
_CTRL_BREAK_EVENT = 1
_console_handler = None
_console_kernel32 = None
_saved_sigbreak_handler = None
_stop_signal_installed = False


def install_stop_signal() -> None:
    """Turn the console's stop signal into Ctrl+C so a wait ends cleanly."""
    global _stop_signal_installed, _console_kernel32, _saved_sigbreak_handler
    if _stop_signal_installed:
        return
    _stop_signal_installed = True
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handler_type = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_uint)

        def _handle(event):
            if event in (_CTRL_C_EVENT, _CTRL_BREAK_EVENT):
                signal.raise_signal(signal.SIGINT)
                return True
            return False

        global _console_handler
        _console_handler = handler_type(_handle)
        kernel32.SetConsoleCtrlHandler(_console_handler, True)
        _console_kernel32 = kernel32
    except Exception as error:
        logger.debug(f"Could not install the console stop handler: {error}")

    if not hasattr(signal, "SIGBREAK"):
        return
    try:
        _saved_sigbreak_handler = signal.getsignal(signal.SIGBREAK)
        signal.signal(signal.SIGBREAK, _stop_like_ctrl_c)
    except (ValueError, OSError) as error:
        logger.debug(f"Could not install the stop signal handler: {error}")


def remove_stop_signal() -> None:
    """Undo :func:`install_stop_signal`, restoring the previous handlers."""
    global _stop_signal_installed, _console_handler, _console_kernel32
    global _saved_sigbreak_handler
    if _console_handler is not None and _console_kernel32 is not None:
        try:
            _console_kernel32.SetConsoleCtrlHandler(_console_handler, False)
        except Exception as error:
            logger.debug(f"Could not remove the console stop handler: {error}")
    _console_handler = None
    _console_kernel32 = None
    if _saved_sigbreak_handler is not None and hasattr(signal, "SIGBREAK"):
        try:
            signal.signal(signal.SIGBREAK, _saved_sigbreak_handler)
        except (ValueError, OSError) as error:
            logger.debug(f"Could not restore the stop signal handler: {error}")
    _saved_sigbreak_handler = None
    _stop_signal_installed = False


def _stop_like_ctrl_c(signum, frame) -> None:
    raise KeyboardInterrupt
