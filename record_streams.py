"""Run the List Recorder: one List Recording per person on the Stream List.

This is the second program described in ADR-0005. It is not a mode of the
automator and shares nothing with it but the Clips folder and the log level. On
a timer it reads the Stream List and, for every Listed Person on it, keeps one
recorder engine running. A person appearing starts a recording, a person
disappearing stops theirs (after the Absence Grace), and a stream that cannot be
started or reconnected is given up on after the Retry Limit. Several people
record at once and none of them can disturb another.

The cycle is the only interesting part and it is deliberately pure-ish: the
caller supplies the moment and the parsed reply, so nothing here reads the
clock, opens a socket, or spawns a child on its own. ``main`` owns those
boundaries. The only help the cycle takes from the machine is the Clips folder's
free space, and a test replaces that too.

Recording faults never end the program: a failed start, a broken reply, an
engine that throws are all logged and the next cycle carries on. The one fatal
case is a missing recorder program at startup, which ``main`` checks once.
Ctrl+C closes every open Clip so it stays playable, then the program exits.
"""

import sys

if sys.platform != "win32":
    _REFUSAL = (
        "This command only runs on Windows. On Termux, only manual Daily "
        "Cleanup is supported."
    )
    if __name__ == "__main__":
        print(_REFUSAL, file=sys.stderr)
        raise SystemExit(1)
    raise ImportError(_REFUSAL)

import ctypes
import datetime
import logging
import os
import shutil
import signal
import sys
import time
from typing import List, Optional

from dotenv import load_dotenv

from core.recorder import (
    STATUS_DISK_STOP,
    STATUS_GAVE_UP,
    STATUS_STOPPED,
    Recorder,
    RecorderSettings,
    classify_free_space,
    ffmpeg_available,
)
from core.schedule import (
    SCHEDULE_FILENAME,
    Schedule,
    ScheduleError,
    load_schedule,
    recording_day,
)
from core import handoff
from core import recording_exclusion
from core import terminal_color
from core.recording_claims import RecordingClaimBook
from core.recording_policy import (
    POLICY_OFF_CHECK,
    PolicyCheck,
    PolicyRuntime,
    build_policy_source,
)
from core.stream_list import (
    ListedStream,
    canonical_telegram_user_id,
    fetch_stream_list_text,
    parse_stream_list_reply,
)
from core.streams_config import StreamsSettings, clean_name, load_streams_settings

logger = logging.getLogger(__name__)

# Prepare the Windows console before any handler or helper binds its streams.
terminal_color.prepare_console()

# The Schedule file, one fixed name next to this program, the same file the
# automator reads. Its absence means the Recording Day is the plain calendar
# date. The List Recorder reads it only to answer which day a Clip belongs to;
# it never uses it to decide when recording runs.
DEFAULT_SCHEDULE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), SCHEDULE_FILENAME
)

# How many replies in a row a Listed Person may be missing before their
# recording stops. One missing reply is not proof that they left.
ABSENCE_GRACE = 2

# A run of unreadable replies warns on the first one and then every tenth, so a
# long outage stays visible in the log without a warning line on every poll.
LIST_FAILURE_WARNING_EVERY = 10

BYTES_PER_GB = 1024 ** 3

# The program's own log file, next to this file. The automator's log is never
# touched.
LOG_FILENAME = "record_streams.log"

# One Stream List request is never given more than ten seconds, and never less
# than one, whatever the poll interval says.
LIST_REQUEST_TIMEOUT_MAX = 10.0
LIST_REQUEST_TIMEOUT_MIN = 1.0


def build_engine_settings(
    settings: StreamsSettings,
    stream_url: str,
    person_name: str = "",
    recording_day_rule=None,
    stream_username: str = "",
    telegram_user_id: Optional[str] = None,
    recording_identity_enabled: bool = True,
    launch_admission=None,
    exclusion_admission=None,
) -> RecorderSettings:
    """Return the engine settings for one Listed Person.

    *person_name* is that person's Clean Name. Their Clips go into a folder of
    their own inside the day's Day Folder, named
    ``<Clips folder>\\<Day Folder>\\<Clean Name>\\``, and their name leads every
    Clip as ``<Clean Name>_``. An empty name keeps the Day Folder's top level,
    which holds screen Clips and nameless Clips.

    *recording_day_rule* answers "which Recording Day does this moment belong
    to?". The List Recorder passes the Schedule's own answer once it holds a
    Schedule; with none, the engine falls back to the plain calendar date.
    *stream_username* is the exact Stream List username that owns the folder.
    """
    prefix = person_name + "_" if person_name else ""
    return RecorderSettings(
        stream_url=stream_url,
        output_dir=settings.output_dir,
        clip_seconds=settings.clip_seconds,
        reconnect_seconds=settings.reconnect_seconds,
        ffmpeg_path=settings.ffmpeg_path,
        folder_prefix=settings.folder_prefix,
        person_name=person_name,
        clip_name_prefix=prefix,
        recording_day_rule=recording_day_rule,
        retry_limit=settings.retry_limit,
        retry_reset_seconds=settings.retry_reset_seconds,
        stream_username=stream_username,
        telegram_user_id=telegram_user_id,
        recording_identity_enabled=recording_identity_enabled,
        launch_admission=launch_admission,
        exclusion_admission=exclusion_admission,
    )


def nearest_existing_folder(folder: str) -> str:
    """Return *folder*, or its nearest ancestor that exists right now."""
    current = os.path.abspath(folder)
    while not os.path.exists(current):
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return current


def free_bytes_on_disk(folder: str) -> int:
    """Return the free bytes on the drive that holds *folder*.

    The Clips folder may not exist yet (the engine creates it on the first
    start), so its nearest existing parent is measured instead. A failed read
    is left to the caller's guard: it must not end the program.
    """
    return shutil.disk_usage(nearest_existing_folder(folder)).free


def list_request_timeout(poll_seconds: float) -> float:
    """Return how long one Stream List request may take.

    The poll interval caps the wait so one slow request cannot push the next
    cycle far behind; ten seconds is the ceiling and one second the floor.
    """
    return max(LIST_REQUEST_TIMEOUT_MIN, min(poll_seconds, LIST_REQUEST_TIMEOUT_MAX))


class _Person:
    """One Listed Person and the state the farm keeps for them.

    ``next_attempt`` is the earliest moment a first start may be retried;
    ``None`` means "due now". A person is identified by their exact trimmed
    username; everything logged and written uses the Clean Name claimed for
    them and their own letter case is preserved.
    """

    def __init__(
        self,
        username: str,
        person_name: str,
        stream_url: str,
        recorder,
        telegram_user_id: Optional[str] = None,
    ) -> None:
        self.username = username
        self.clean_name = person_name
        self.stream_url = stream_url
        self.telegram_user_id = telegram_user_id
        self.recorder = recorder
        self.misses = 0
        self.failed_starts = 0
        self.next_attempt: Optional[datetime.datetime] = None
        self.given_up = False
        # Policy and closure state, kept separately from liveness and the
        # Retry Limit: a policy hold never touches attempt counts.
        self.membership_confirmed = False
        self.policy_excluded = False
        self.policy_awaiting_membership = False
        self.policy_stopped = False
        self.closure_pending = False
        self.closure_warned = False
        self.conflict_closing = False
        self.conflict_warned = False


class ListRecorderFarm:
    """Keeps one List Recording per Listed Person, driven by the Stream List.

    The caller feeds one reply per cycle through :meth:`cycle`; the farm
    reconciles its people against that reply, supervises the running engines,
    retries a first start that failed, and watches free space. Every heavy
    boundary is injected: *recorder_factory* builds an engine from a
    :class:`RecorderSettings`, and *free_space_bytes* answers the free bytes of
    the Clips folder. The defaults are the real engine and the real disk, so the
    program needs no arguments; tests pass fakes and never spawn a child or
    touch a disk.
    """

    def __init__(
        self,
        settings,
        recorder_factory=None,
        free_space_bytes=None,
        recording_day_rule=None,
        claim_book=None,
        policy_runtime=None,
        policy_source=None,
        policy_clock=None,
        work_blocked=None,
    ):
        self._settings: StreamsSettings = settings
        if recorder_factory is None:
            self._recorder_factory = Recorder
        else:
            self._recorder_factory = recorder_factory
        if free_space_bytes is None:
            self._free_space_bytes = free_bytes_on_disk
        else:
            self._free_space_bytes = free_space_bytes
        # The answer to "which Recording Day does this moment belong to?". The
        # recorder asks it once per start, never inside a Clip, and a Clip that
        # is already open keeps the day it began with.
        self._recording_day_rule = recording_day_rule
        if claim_book is None:
            self._claim_book = RecordingClaimBook(
                settings.output_dir, settings.folder_prefix
            )
        else:
            self._claim_book = claim_book

        # People keyed by their exact trimmed username: case variants are
        # separate people with their own recording and retry state.
        self._people = {}
        # Exact Clean Names in use by live people, so a genuine sanitation
        # clash gets its _2, _3, ... in arrival order.
        self._taken_names = set()
        # People currently held by disk ownership or a claim conflict, keyed
        # by exact username, with the last reason reported.
        self._held = {}
        # Exact usernames held by conflicting Publisher IDs for the same
        # name in one reply. Survives unreadable replies until a later usable
        # unambiguous row for that exact name arrives.
        self._conflict_held = {}
        # Replies in a row that could not be read, for the log noise control.
        self._list_failures = 0
        # Disk guard memory: the latch that blocks starts, and the last level
        # seen, so the low-space warning is written once per crossing.
        self._disk_latched = False
        self._disk_level: Optional[str] = None
        # The last announced number of running recordings.
        self._running_count = 0
        # Live policy runtime.  Off creates none and reads no policy or cache.
        self._policy_runtime = None
        self._owns_policy_runtime = False
        policy_settings = getattr(settings, "policy", None)
        if policy_runtime is not None:
            self._policy_runtime = policy_runtime
        elif policy_settings is not None and policy_settings.enabled:
            clock = policy_clock or (lambda: time.monotonic())
            source = policy_source
            if source is None:
                source = build_policy_source(policy_settings, clock=clock)
            runtime = PolicyRuntime(policy_settings, source=source, clock=clock)
            runtime.start()
            self._policy_runtime = runtime
            self._owns_policy_runtime = True
        # Safe per-person hold messages already announced, so repeated cycles
        # stay quiet until the reason changes or the hold clears.
        self._policy_hold_messages = {}
        # Optional guard for a planned Windows reboot handoff: while True, no
        # new List Recording starts or reconnects.
        self._work_blocked = work_blocked

    # ------------------------------------------------------------------
    # Public surface
    # ------------------------------------------------------------------

    def cycle(
        self, moment: datetime.datetime, entries: Optional[List[ListedStream]]
    ) -> None:
        """Bring every List Recording in line with one Stream List reply.

        *entries* is the parsed reply; ``None`` means the reply could not be
        read, which stops nothing and is not a missed reply. Every fault is
        logged and swallowed: no recording problem ends the program.
        """
        try:
            self._run_cycle(moment, entries)
        except Exception as error:
            logger.error(f"Unexpected problem in this Stream List cycle: {error}")

    def stop_all(self) -> None:
        """Stop every List Recording so every open Clip is closed and plays.

        This is the way out of the program (Ctrl+C, or the tests' end). Each
        stop is guarded on its own, so one stubborn child cannot keep the
        others open.
        """
        for person in self._people.values():
            self._stop_person(person)
        if self._policy_runtime is not None:
            try:
                self._policy_runtime.stop()
            except Exception as error:
                logger.debug(f"Could not stop the recording policy refresher: {error}")

    # ------------------------------------------------------------------
    # The cycle
    # ------------------------------------------------------------------

    def _run_cycle(self, moment, entries) -> None:
        """Run the steps of one cycle in the order the ticket names them."""
        if self._work_blocked is not None:
            try:
                if self._work_blocked():
                    return
            except Exception:
                pass
        if self._guard_disk():
            # Latched and still below the warning level, or just entered the
            # stop level: nothing may start or reconnect.
            return

        if entries is None:
            self._log_unreadable_reply()
            self._retry_conflict_closures()
            self._apply_policy(moment, usable_reply=False)
            self._supervise_all(moment)
            self._announce_running_count()
            return

        self._log_reply_recovered()
        self._reconcile(moment, entries)
        self._apply_policy(moment, usable_reply=True)
        self._supervise_all(moment)
        self._retry_failed_starts(moment)
        self._announce_running_count()

    # ------------------------------------------------------------------
    # Live recording policy
    # ------------------------------------------------------------------

    def _policy_check(self, username, telegram_user_id) -> PolicyCheck:
        if self._policy_runtime is None:
            return POLICY_OFF_CHECK
        return self._policy_runtime.check(username, telegram_user_id)

    def _admit_person(self, person: _Person) -> Optional[str]:
        """Return a safe hold reason for a real launch, or None to allow it."""
        if self._work_blocked is not None:
            try:
                if self._work_blocked():
                    return "a planned Windows reboot handoff is in progress"
            except Exception:
                pass
        check = self._policy_check(person.username, person.telegram_user_id)
        if check.excluded:
            return check.reason or "excluded by the recording policy"
        if not check.allowed:
            return check.reason or "the recording policy is not usable"
        if person.closure_pending:
            return "waiting for the previous recording to exit"
        if person.policy_awaiting_membership and not person.membership_confirmed:
            return "waiting for a usable Stream List reply to confirm membership"
        return None

    def _launch_admission_for(self, person: _Person):
        def check():
            return self._admit_person(person)

        return check

    def _note_policy_hold(
        self, username: str, display_name: str, reason: Optional[str]
    ) -> None:
        """Log a person's policy hold once, and once when it clears."""
        previous = self._policy_hold_messages.get(username)
        if reason:
            if previous == reason:
                return
            self._policy_hold_messages[username] = reason
            logger.warning(
                f"Recording for {display_name} is held by the recording "
                f"policy: {reason}."
            )
            return
        if previous is not None:
            self._policy_hold_messages.pop(username, None)
            logger.info(
                f"The recording policy hold for {display_name} has cleared."
            )

    def _is_running(self, person: _Person) -> bool:
        try:
            return bool(person.recorder.is_running())
        except Exception:
            return False

    def _ensure_policy_closed(self, person: _Person) -> bool:
        """Close a policy-excluded child and confirm exit before replacement."""
        running = self._is_running(person)
        if not running and not person.closure_pending:
            return True
        if not running and person.closure_pending:
            person.closure_pending = False
            person.closure_warned = False
            return True
        closed = self._stop_person(person)
        if running:
            # A stopped running child must not be mistaken by engine supervise
            # for a dropped child that wants an automatic reconnect.
            person.policy_stopped = True
        if closed and not self._is_running(person):
            person.closure_pending = False
            person.closure_warned = False
            return True
        person.closure_pending = True
        if not person.closure_warned:
            person.closure_warned = True
            logger.warning(
                f"Could not confirm that the List Recording for "
                f"{person.clean_name} has stopped after a policy exclusion; "
                f"no replacement will start until its exit is confirmed."
            )
        return False

    def _apply_policy(self, moment, usable_reply: bool) -> None:
        """Apply accepted rules to every tracked person on every cycle."""
        runtime = self._policy_runtime
        if runtime is None:
            return
        try:
            runtime.maintain()
        except Exception:
            pass
        for person in list(self._people.values()):
            if person.conflict_closing:
                continue
            try:
                check = self._policy_check(person.username, person.telegram_user_id)
            except Exception as error:
                logger.error(
                    f"Could not evaluate the recording policy for "
                    f"{person.clean_name} ({type(error).__name__}); holding starts."
                )
                continue

            if check.excluded:
                was_excluded = person.policy_excluded
                person.policy_excluded = True
                person.policy_awaiting_membership = True
                person.membership_confirmed = False
                self._note_policy_hold(
                    person.username, person.clean_name, check.reason or "excluded"
                )
                if (
                    not was_excluded
                    and self._is_running(person)
                ):
                    logger.info(
                        f"The recording policy excludes {person.clean_name}; "
                        f"closing their List Recording through its normal stop path."
                    )
                self._ensure_policy_closed(person)
                continue

            if not check.allowed:
                # Unavailable, cold, invalid or expired policy holds new
                # children but does not stop an allowed running child.  An
                # exclusion was handled above and stays effective.
                self._note_policy_hold(
                    person.username, person.clean_name, check.reason or "policy unavailable"
                )
                if person.closure_pending:
                    self._ensure_policy_closed(person)
                continue

            if person.policy_awaiting_membership:
                if usable_reply and person.membership_confirmed:
                    person.policy_awaiting_membership = False
                else:
                    self._note_policy_hold(
                        person.username,
                        person.clean_name,
                        "waiting for a usable Stream List reply to confirm membership",
                    )
                    if person.closure_pending:
                        self._ensure_policy_closed(person)
                    continue

            if person.closure_pending:
                self._ensure_policy_closed(person)
                if person.closure_pending:
                    continue

            person.policy_excluded = False
            # policy_stopped stays set until a fresh child starts, so engine
            # supervise cannot mistake the policy stop for an ordinary drop.
            self._note_policy_hold(person.username, person.clean_name, None)

    # ------------------------------------------------------------------
    # Disk guard
    # ------------------------------------------------------------------

    def _guard_disk(self) -> bool:
        """Read free space and act on it; True means starts are blocked now."""
        if self._settings.ignore_disk_constraints:
            return False
        free_bytes = self._free_space_bytes(self._settings.output_dir)
        warn_bytes = int(self._settings.disk_warn_gb * BYTES_PER_GB)
        stop_bytes = int(self._settings.disk_stop_gb * BYTES_PER_GB)
        level = classify_free_space(free_bytes, warn_bytes, stop_bytes)

        if self._disk_latched:
            if level != "ok":
                return True
            logger.info(
                "Free space is back at the warning level; resuming List Recordings."
            )
            self._disk_latched = False
            self._disk_level = level
            self._reset_after_disk_stop()
            return False

        if level == "stop":
            self._disk_level = level
            self._enter_disk_stop(free_bytes)
            return True

        if level == "warn" and self._disk_level != "warn":
            logger.warning(
                f"Low disk space: only {_gigabytes(free_bytes)} GB free on "
                f"'{self._settings.output_dir}'. List Recordings stop below "
                f"{self._settings.disk_stop_gb:g} GB."
            )

        self._disk_level = level
        return False

    def _enter_disk_stop(self, free_bytes: int) -> None:
        """Stop every recording once, latch the guard, and say why."""
        logger.error(
            f"Disk space is critically low ({_gigabytes(free_bytes)} GB free on "
            f"'{self._settings.output_dir}'); stopping every List Recording so the "
            f"disk never fills. No Clip is deleted."
        )
        self._disk_latched = True
        for person in self._people.values():
            try:
                person.recorder.stop_for_disk()
            except Exception as error:
                logger.error(
                    f"Could not stop the List Recording for "
                    f"{person.clean_name}: {error}"
                )
        self._announce_running_count()

    def _reset_after_disk_stop(self) -> None:
        """Give every person a fresh run once space is back.

        The disk was not their fault, so a Given Up person and a person still
        waiting to retry both start over. Their files and folder are untouched.
        """
        for person in self._people.values():
            person.given_up = False
            person.failed_starts = 0
            person.next_attempt = None

    # ------------------------------------------------------------------
    # The reply
    # ------------------------------------------------------------------

    def _log_unreadable_reply(self) -> None:
        """Warn about an unreadable reply, then keep quiet about the repeats.

        The first failure of a run is a warning; the rest are debug, except
        every tenth, so an outage that lasts minutes is still visible in the
        log without one warning per poll.
        """
        self._list_failures += 1
        if self._list_failures == 1:
            logger.warning(
                "The Stream List could not be read; every List Recording keeps running."
            )
            return
        if self._list_failures % LIST_FAILURE_WARNING_EVERY == 0:
            logger.warning(
                f"The Stream List still could not be read "
                f"({self._list_failures} times in a row); every List Recording "
                f"keeps running."
            )
            return
        logger.debug(
            f"The Stream List could not be read ({self._list_failures} times in a "
            f"row); every List Recording keeps running."
        )

    def _log_reply_recovered(self) -> None:
        """Say once that the Stream List answers again, after a failure."""
        if self._list_failures == 0:
            return
        self._list_failures = 0
        logger.info("The Stream List is answering again.")

    # ------------------------------------------------------------------
    # Reconciling people against the reply
    # ------------------------------------------------------------------

    def _recording_day_for(self, moment) -> datetime.date:
        if self._recording_day_rule is None:
            return moment.date()
        return self._recording_day_rule(moment)

    def _hold_person(self, username: str, reason: str) -> None:
        reason = reason or f"Recording for {username!r} is held by a recording conflict."
        if self._held.get(username) == reason:
            return
        self._held[username] = reason
        logger.warning(reason)

    def _reply_holds(self, entries):
        """Return conflict and malformed exact usernames for one reply."""
        conflicts = set(getattr(entries, "conflicting_usernames", ()) or ())
        malformed = set(getattr(entries, "malformed_usernames", ()) or ())
        first_ids = {}
        asserted = {}
        for entry in entries:
            key = entry.username
            raw = getattr(entry, "telegram_user_id", None)
            if raw not in (None, ""):
                if canonical_telegram_user_id(raw) is None:
                    malformed.add(key)
                else:
                    if key in first_ids:
                        ids = asserted.setdefault(key, set())
                        first_id = first_ids[key]
                        if first_id is not None:
                            ids.add(first_id)
                        ids.add(raw)
                        if len(ids) > 1:
                            conflicts.add(key)
                    else:
                        first_ids[key] = raw
                        asserted[key] = {raw}
            elif key not in first_ids:
                first_ids[key] = None
        return conflicts, malformed

    def _hold_conflict(self, username: str, reason: str) -> None:
        if self._conflict_held.get(username) == reason:
            return
        self._conflict_held[username] = reason
        logger.warning(reason)

    def _identity_claim_problem(
        self, recording_day, username: str, telegram_user_id: Optional[str]
    ) -> Optional[str]:
        if telegram_user_id is None:
            return None
        reserve = getattr(self._claim_book, "reserve_identity", None)
        if reserve is None:
            return None
        try:
            result = reserve(recording_day, username, telegram_user_id)
        except Exception as error:
            return (
                f"Could not check the Publisher ID for {username!r}: {error}"
            )
        if getattr(result, "ok", False):
            return None
        return getattr(result, "reason", "") or (
            f"The Publisher ID for {username!r} conflicts with an earlier "
            f"recording on {recording_day}; starts are held."
        )

    def _close_conflicted_person(
        self, key: str, person: _Person
    ) -> bool:
        """Close one conflicted child and keep its name until exit is confirmed."""
        person.conflict_closing = True
        person.policy_stopped = True
        closed = self._stop_person(person)
        if closed and not self._is_running(person):
            person.conflict_closing = False
            person.closure_pending = False
            person.closure_warned = False
            self._people.pop(key, None)
            self._taken_names.discard(person.clean_name)
            return True
        person.closure_pending = True
        if not person.conflict_warned:
            person.conflict_warned = True
            logger.warning(
                f"Could not confirm that the List Recording for "
                f"{person.clean_name} has stopped after an identity conflict; "
                f"no replacement will start until its exit is confirmed, and "
                f"the stop will be retried."
            )
        return False

    def _drop_conflicted_person(self, key: str, reason: str) -> None:
        self._hold_conflict(key, reason)
        person = self._people.get(key)
        if person is not None:
            self._close_conflicted_person(key, person)

    def _retry_conflict_closures(self) -> None:
        for key in list(self._people):
            person = self._people.get(key)
            if person is not None and person.conflict_closing:
                self._close_conflicted_person(key, person)

    def _reconcile(self, moment, entries) -> None:
        """Start, update, and forget people so they match one reply."""
        conflict_names, malformed_names = self._reply_holds(entries)
        entry_names = {entry.username for entry in entries}
        malformed_only = malformed_names - entry_names
        # A hand-built list entry with a malformed ID is also ineligible and
        # protects that exact name from absence, just like a parsed one.
        for entry in entries:
            raw = getattr(entry, "telegram_user_id", None)
            if raw not in (None, "") and canonical_telegram_user_id(raw) is None:
                malformed_only.add(entry.username)

        for key in sorted(conflict_names):
            reason = (
                f"The Stream List has conflicting Publisher IDs for "
                f"{key!r}; that exact name is held and any active recording is "
                "closed."
            )
            self._drop_conflicted_person(key, reason)

        # A usable reply replaces the previous confirmation; policy-stopped
        # people need a fresh usable reply containing them before a new child.
        for person in self._people.values():
            person.membership_confirmed = False

        present = set(entry_names) | set(malformed_only) | set(conflict_names)
        seen = set()
        for entry in entries:
            key = entry.username
            if key in conflict_names or key in malformed_only:
                continue
            if key in seen:
                # The parser drops exact duplicates already; a hand-built list
                # might still carry one, and the first entry is the person.
                # Case variants are different people and both stay.
                logger.debug(
                    f"Duplicate Stream List entry for {entry.username!r} ignored."
                )
                continue
            seen.add(key)
            if key in self._conflict_held:
                self._conflict_held.pop(key, None)
                logger.info(
                    f"The Stream List entry for {key!r} is unambiguous again; "
                    "clearing its identity conflict hold."
                )
            person = self._people.get(key)
            if person is not None and person.conflict_closing:
                # The conflict hold cleared on this usable row, but the old
                # child must still exit before a replacement may start.
                if not self._close_conflicted_person(key, person):
                    continue
                person = None
            if person is None:
                self._add_person(key, entry, moment)
            else:
                self._update_person(person, entry, moment)

        missing = [key for key in self._people if key not in present]
        for key in missing:
            self._miss_person(key)
        for username in list(self._held):
            if username not in present:
                self._held.pop(username, None)

    def _add_person(self, key: str, entry: ListedStream, moment) -> None:
        """Claim one person's folder/name, create their recorder and start it."""
        recording_day = self._recording_day_for(moment)
        raw_id = getattr(entry, "telegram_user_id", None)
        if raw_id in (None, ""):
            telegram_user_id = None
        else:
            telegram_user_id = canonical_telegram_user_id(raw_id)
            if telegram_user_id is None:
                return
        policy_check = self._policy_check(entry.username, telegram_user_id)
        if policy_check.excluded or not policy_check.allowed:
            reason = policy_check.reason or "the recording policy is not usable"
            self._note_policy_hold(entry.username, entry.username, reason)
            return
        self._note_policy_hold(entry.username, entry.username, None)
        exclusion_admission = None
        try:
            lookup = self._claim_book.lookup(recording_day, entry.username)
            if getattr(lookup, "status", None) == "incomplete":
                self._hold_person(
                    entry.username,
                    getattr(lookup, "reason", "")
                    or f"The recording claim for {entry.username!r} is incomplete; held.",
                )
                return
            if getattr(lookup, "status", None) == "valid" and lookup.claim is not None:
                person_name = lookup.claim.clean_name
            else:
                taken = set(self._taken_names)
                taken.update(self._claim_book.claimed_clean_names(recording_day))
                person_name = clean_name(entry.username, taken)
            if isinstance(self._claim_book, RecordingClaimBook):
                admission = recording_exclusion.acquire_writer_scope(
                    self._settings.output_dir,
                    self._settings.folder_prefix,
                    recording_day,
                    person_name,
                )
                try:
                    folder_path = os.path.join(
                        admission.day_folder, person_name
                    )
                    if os.path.isdir(folder_path):
                        admission.add_folder(folder_path)
                        prepared = self._claim_book.prepare(
                            recording_day, entry.username, person_name
                        )
                    else:
                        with admission.topology():
                            prepared = self._claim_book.prepare(
                                recording_day, entry.username, person_name
                            )
                        if prepared.ok and prepared.claim is not None:
                            admission.add_folder(prepared.claim.folder_path)
                    if prepared.ok and prepared.claim is not None:
                        actual_name = prepared.claim.clean_name
                        if actual_name != person_name:
                            admission.release()
                            admission = recording_exclusion.acquire_writer_scope(
                                self._settings.output_dir,
                                self._settings.folder_prefix,
                                recording_day,
                                actual_name,
                            )
                            admission.add_folder(prepared.claim.folder_path)
                        problem = admission.verify()
                        if problem:
                            raise recording_exclusion.RecordingExclusionBusy(
                                problem
                            )
                        exclusion_admission = admission
                    else:
                        admission.release()
                except BaseException:
                    admission.release()
                    raise
            else:
                prepared = self._claim_book.prepare(
                    recording_day, entry.username, person_name
                )
            if not prepared.ok or prepared.claim is None:
                self._hold_person(
                    entry.username,
                    prepared.reason
                    or f"The recording path for {entry.username!r} is held.",
                )
                return
            person_name = prepared.claim.clean_name
        except recording_exclusion.RecordingExclusionUnavailable as error:
            self._hold_person(
                entry.username,
                f"The recording for {person_name!r} is waiting for a safe "
                f"recording finish: {error}",
            )
            return
        except Exception as error:
            if exclusion_admission is not None:
                exclusion_admission.release()
            self._hold_person(
                entry.username,
                f"Could not check recording claims for {entry.username!r}: {error}",
            )
            return

        identity_problem = self._identity_claim_problem(
            recording_day, entry.username, telegram_user_id
        )
        if identity_problem is not None:
            if exclusion_admission is not None:
                exclusion_admission.release()
            self._hold_person(entry.username, identity_problem)
            return

        if exclusion_admission is not None and self._recorder_factory is not Recorder:
            # A test or alternate engine cannot own kernel handles; the farm
            # still held the admission through its own early preparation.
            exclusion_admission.release()
            exclusion_admission = None
        self._held.pop(entry.username, None)
        person = _Person(
            entry.username,
            person_name,
            entry.stream,
            None,
            telegram_user_id,
        )
        person.membership_confirmed = True
        try:
            person.recorder = self._make_recorder(
                person,
                entry.stream,
                telegram_user_id,
                exclusion_admission=exclusion_admission,
            )
        except BaseException:
            if exclusion_admission is not None:
                exclusion_admission.release()
            raise
        exclusion_admission = None
        self._taken_names.add(person_name)
        self._people[key] = person
        self._start_person(person, moment)

    def _make_recorder(
        self,
        person: _Person,
        stream_url: str,
        telegram_user_id: Optional[str],
        *,
        exclusion_admission=None,
    ):
        return self._recorder_factory(
            build_engine_settings(
                self._settings,
                stream_url,
                person.clean_name,
                self._recording_day_rule,
                person.username,
                telegram_user_id,
                True,
                self._launch_admission_for(person),
                exclusion_admission=exclusion_admission,
            )
        )

    def _update_person(self, person: _Person, entry: ListedStream, moment) -> None:
        """Bring one known person in line with their current entry."""
        raw_id = getattr(entry, "telegram_user_id", None)
        if raw_id in (None, ""):
            telegram_user_id = None
        else:
            telegram_user_id = canonical_telegram_user_id(raw_id)
            if telegram_user_id is None:
                # A malformed hand-built row is ineligible and does not change
                # the last good state or its Absence Grace.
                return
        person.membership_confirmed = True
        if person.stream_url != entry.stream:
            self._replace_address(person, entry, telegram_user_id, moment)
            return
        if person.telegram_user_id != telegram_user_id:
            self._change_identity(person, entry, telegram_user_id, moment)
            return

        # They are on the list, so the Absence Grace starts over. A Given Up
        # person gets no action and no line: the engine already said it once.
        person.misses = 0

    def _replace_address(
        self,
        person: _Person,
        entry: ListedStream,
        telegram_user_id: Optional[str],
        moment,
    ) -> None:
        """Close the old child and start a fresh recorder on the new address."""
        recording_day = self._recording_day_for(moment)
        identity_problem = self._identity_claim_problem(
            recording_day, person.username, telegram_user_id
        )
        if identity_problem is not None:
            self._drop_conflicted_person(person.username, identity_problem)
            return
        logger.info(
            f"The stream address for {person.clean_name} changed; closing the old "
            f"Clip and starting a new recording."
        )
        self._stop_person(person)
        if self._is_running(person):
            person.closure_pending = True
            logger.warning(
                f"The old List Recording for {person.clean_name} is still "
                f"running after an address change; replacement is held until "
                f"its exit is confirmed."
            )
            return
        person.closure_pending = False
        person.closure_warned = False
        person.recorder = self._make_recorder(
            person, entry.stream, telegram_user_id
        )
        person.stream_url = entry.stream
        person.telegram_user_id = telegram_user_id
        person.misses = 0
        policy_check = self._policy_check(person.username, telegram_user_id)
        if policy_check.excluded or not policy_check.allowed:
            reason = policy_check.reason or "the recording policy is not usable"
            self._note_policy_hold(person.username, person.clean_name, reason)
            if policy_check.excluded:
                person.policy_excluded = True
                person.policy_awaiting_membership = True
                person.membership_confirmed = False
            return
        self._note_policy_hold(person.username, person.clean_name, None)
        person.policy_excluded = False
        person.policy_awaiting_membership = False
        person.policy_stopped = False
        person.failed_starts = 0
        person.next_attempt = None
        person.given_up = False
        self._start_person(person, moment)

    def _identity_change_hold(
        self, person: _Person, telegram_user_id: Optional[str]
    ) -> Optional[str]:
        """Return a safe hold reason when a new identity observation is blocked."""
        if self._work_blocked is not None:
            try:
                if self._work_blocked():
                    return "a planned Windows reboot handoff is in progress"
            except Exception:
                pass
        check = self._policy_check(person.username, telegram_user_id)
        if check.excluded or not check.allowed:
            return check.reason or "the recording policy is not usable"
        if person.closure_pending:
            if self._is_running(person):
                self._stop_person(person)
            if self._is_running(person):
                return "waiting for the previous recording to exit"
            person.closure_pending = False
            person.closure_warned = False
        return None

    def _change_identity(
        self,
        person: _Person,
        entry: ListedStream,
        telegram_user_id: Optional[str],
        moment,
    ) -> None:
        """Close the old child and start a new observation for a changed ID."""
        recording_day = self._recording_day_for(moment)
        identity_problem = self._identity_claim_problem(
            recording_day, person.username, telegram_user_id
        )
        if identity_problem is not None:
            self._drop_conflicted_person(person.username, identity_problem)
            return
        hold = self._identity_change_hold(person, telegram_user_id)
        if hold is not None:
            # Starts are held: keep the old child and its frozen identity, and
            # do not record a metadata-only identity change.
            person.misses = 0
            self._note_policy_hold(person.username, person.clean_name, hold)
            return
        self._note_policy_hold(person.username, person.clean_name, None)
        if person.given_up:
            # A presence-only change never resets an exhausted Retry Limit.
            person.misses = 0
            person.telegram_user_id = telegram_user_id
            return
        logger.info(
            f"The Publisher ID for {person.clean_name} changed; closing "
            "the old Clip and starting a new observation."
        )
        self._stop_person(person)
        if self._is_running(person):
            person.closure_pending = True
            logger.warning(
                f"The old List Recording for {person.clean_name} is still "
                f"running after an identity change; replacement is held until "
                f"its exit is confirmed."
            )
            return
        person.closure_pending = False
        person.closure_warned = False
        person.recorder = self._make_recorder(
            person, entry.stream, telegram_user_id
        )
        person.stream_url = entry.stream
        person.telegram_user_id = telegram_user_id
        person.misses = 0
        policy_check = self._policy_check(person.username, telegram_user_id)
        if policy_check.excluded or not policy_check.allowed:
            reason = policy_check.reason or "the recording policy is not usable"
            self._note_policy_hold(person.username, person.clean_name, reason)
            if policy_check.excluded:
                person.policy_excluded = True
                person.policy_awaiting_membership = True
                person.membership_confirmed = False
            return
        self._note_policy_hold(person.username, person.clean_name, None)
        person.policy_excluded = False
        person.policy_awaiting_membership = False
        person.policy_stopped = False
        if person.next_attempt is None or moment >= person.next_attempt:
            self._start_person(person, moment)

    def _miss_person(self, key: str) -> None:
        """Count one missing reply and stop the person at the Absence Grace."""
        person = self._people[key]
        person.misses += 1
        if person.conflict_closing:
            # A conflicting child stays tracked until its exit is confirmed
            # even if the name is absent from usable replies.
            self._close_conflicted_person(key, person)
            return
        if person.misses < ABSENCE_GRACE:
            logger.debug(
                f"{person.clean_name} was missing from the Stream List once; "
                f"still recording."
            )
            return

        logger.info(
            f"{person.clean_name} left the Stream List; closing their List Recording."
        )
        self._stop_person(person)
        # Forget them so a return later starts a fresh recording. Their durable
        # claim for the day stays in the bookkeeping and is never transferred.
        self._people.pop(key, None)
        self._taken_names.discard(person.clean_name)

    def _stop_person(self, person: _Person) -> bool:
        """Stop one recording, keeping a broken engine from escaping.

        Returns True only when no child is still running afterwards, so a
        policy exclusion can suppress replacement until exit is confirmed.
        """
        try:
            person.recorder.stop()
        except Exception as error:
            logger.error(
                f"Could not stop the List Recording for {person.clean_name}: {error}"
            )
            return False
        return not self._is_running(person)

    # ------------------------------------------------------------------
    # Supervision and first-start retries
    # ------------------------------------------------------------------

    def _supervise_all(self, moment) -> None:
        """Let every engine reconnect, and note the ones that gave up."""
        for person in self._people.values():
            if person.given_up:
                # Nothing left to ask; the engine's line was written once.
                continue
            if (
                person.policy_excluded
                or person.policy_awaiting_membership
                or person.policy_stopped
                or person.closure_pending
                or person.conflict_closing
            ):
                # A policy-excluded or awaiting-confirmation entry is started
                # only by the farm's own reconciliation, never by engine
                # reconnects, and a pending closure suppresses replacement.
                continue
            try:
                person.recorder.supervise(moment)
                if person.recorder.status() == STATUS_GAVE_UP:
                    person.given_up = True
                    logger.debug(
                        f"{person.clean_name} has given up after the Retry Limit; "
                        f"leaving them alone while they stay listed."
                    )
            except Exception as error:
                logger.error(
                    f"Could not supervise the List Recording for "
                    f"{person.clean_name}: {error}"
                )

    def _retry_failed_starts(self, moment) -> None:
        """Retry a first start that never took, once its wait has passed.

        Only a recorder that reports ``stopped`` or ``disk-stop`` is retried.
        A recorder that reports ``waiting-to-retry`` is already being
        reconnected by the engine after its own wait, and starting it here
        would cut that wait short.
        """
        for person in self._people.values():
            if person.given_up:
                continue
            if (
                person.policy_excluded
                or person.policy_awaiting_membership
                or person.closure_pending
                or person.conflict_closing
            ):
                continue
            if self._policy_runtime is not None:
                check = self._policy_check(
                    person.username, person.telegram_user_id
                )
                if check.excluded or not check.allowed:
                    continue
            try:
                status = person.recorder.status()
            except Exception as error:
                logger.error(
                    f"Could not read the state of the List Recording for "
                    f"{person.clean_name}: {error}"
                )
                continue
            if status not in (STATUS_STOPPED, STATUS_DISK_STOP):
                continue
            if person.next_attempt is not None and moment < person.next_attempt:
                continue
            self._start_person(person, moment)

    def _start_person(self, person: _Person, moment) -> bool:
        """Start one recording, count a failure, and report whether it ran."""
        hold = self._admit_person(person)
        if hold is not None:
            self._note_policy_hold(person.username, person.clean_name, hold)
            return False
        try:
            started = person.recorder.start(moment)
        except Exception as error:
            logger.error(
                f"Could not start the List Recording for {person.clean_name}: {error}"
            )
            started = False

        if started:
            person.failed_starts = 0
            person.next_attempt = None
            person.policy_excluded = False
            person.policy_stopped = False
            self._note_policy_hold(person.username, person.clean_name, None)
            logger.info(f"List Recording started for {person.clean_name}.")
            return True

        if getattr(person.recorder, "last_launch_held", False):
            # A last-instant policy hold after a slow Stream Check is not a
            # failed attempt: neither consume nor reset retry attempts.
            reason = (
                getattr(person.recorder, "last_launch_hold_reason", None)
                or "the recording policy is not usable"
            )
            self._note_policy_hold(person.username, person.clean_name, reason)
            return False

        person.failed_starts += 1
        if person.failed_starts >= self._settings.retry_limit:
            person.given_up = True
            person.next_attempt = None
            # One line, here where the limit is reached: later cycles stay
            # quiet about this person.
            logger.warning(
                f"{person.clean_name} could not start recording after "
                f"{person.failed_starts} attempt(s), the Retry Limit; giving up "
                f"while they stay on the Stream List."
            )
            return False

        person.next_attempt = moment + datetime.timedelta(
            seconds=self._settings.reconnect_seconds
        )
        logger.warning(
            f"Could not start the List Recording for {person.clean_name} "
            f"(attempt {person.failed_starts} of {self._settings.retry_limit}); "
            f"trying again in {self._settings.reconnect_seconds:g} seconds."
        )
        return False

    # ------------------------------------------------------------------
    # The running count
    # ------------------------------------------------------------------

    def _announce_running_count(self) -> None:
        """Log the number of running recordings, but only when it changes."""
        running = 0
        for person in self._people.values():
            try:
                if person.recorder.is_running():
                    running += 1
            except Exception as error:
                logger.debug(
                    f"Could not tell whether {person.clean_name} is recording: {error}"
                )

        if running == self._running_count:
            return
        self._running_count = running
        if running == 0:
            logger.info("No List Recordings are running now.")
        elif running == 1:
            logger.info("One person is recording.")
        else:
            logger.info(f"{running} people are recording.")


# ---------------------------------------------------------------------------
# The program
# ---------------------------------------------------------------------------

def configure_logging(level_name: str) -> None:
    """Send log lines to the console and to ``record_streams.log``.

    Mirrors the automator's setup: the same line format, a file next to this
    program, and UTF-8 both ways, so a non-Latin Clean Name survives. The
    console is reconfigured to UTF-8 here for the same reason. The automator's
    own log file is never opened.
    """
    log_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), LOG_FILENAME)

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    terminal_color.prepare_console()
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    file_handler.setFormatter(formatter)
    console_handler = terminal_color.make_console_handler(sys.stderr, formatter)
    logging.basicConfig(
        level=getattr(logging, level_name, logging.INFO),
        handlers=[file_handler, console_handler],
    )


def read_list_entries(
    address: str, timeout: float
) -> Optional[List[ListedStream]]:
    """Read one Stream List reply and return its people, or None if unreadable.

    "Unreadable" covers both a request that could not be made (the bridge is
    down, refused the connection, or was too slow) and a reply that is not a
    JSON array. Both prove nothing about who is streaming, so both reach the
    caller as None: every recording keeps running, and the caller writes the
    one warning and the recovery line. The reply is decoded once; that same
    parse says whether it was a valid array. Problems with single items are
    logged at debug, and the rest of that reply is still handled.
    """
    try:
        text = fetch_stream_list_text(address, timeout)
    except Exception as error:
        # The reason matters to whoever reads the log, but the caller owns the
        # visible wording, so this stays a debug note.
        logger.debug(f"Could not read the Stream List at '{address}': {error}")
        return None

    parsed = parse_stream_list_reply(text)
    for problem in parsed.problems:
        logger.debug(problem)
    if not parsed.is_array:
        return None
    return parsed.entries


def install_stop_signal() -> None:
    """Make the console's stop signal run the same shutdown as Ctrl+C.

    The automator, when it owns this program, asks it to stop by sending the
    console's stop signal to its process group. Two handlers are installed so
    that ask always lands on the ordinary Ctrl+C path, whose one shutdown
    closes every open Clip and exits with code 0:

    * the console control handler below, because Windows delivers that signal
      as a console event rather than a Python signal, and
    * ``SIGBREAK``, for a real Ctrl+Break typed into a console.

    A program started by hand is unaffected.
    """
    _install_console_stop_handler()

    if not hasattr(signal, "SIGBREAK"):
        return
    try:
        signal.signal(signal.SIGBREAK, _stop_like_ctrl_c)
    except (ValueError, OSError) as error:
        logger.debug(f"Could not install the stop signal handler: {error}")


# Windows console control events. A break event is the one the automator sends.
_CTRL_C_EVENT = 0
_CTRL_BREAK_EVENT = 1

# The registered console handler; Windows calls it on another thread, so it
# must be kept alive for the whole run.
_console_handler = None


def _install_console_stop_handler() -> None:
    """Register the handler that turns the console stop event into Ctrl+C.

    The callback runs on a thread Windows owns, where raising would go
    nowhere; it asks the main thread for ``SIGINT`` instead, which is exactly
    how a real Ctrl+C arrives. Any failure is a debug note: the program keeps
    recording, and a stop the signal cannot end is still terminated by the
    automator.
    """
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    except Exception as error:
        logger.debug(f"Could not reach the console control interface: {error}")
        return
    _register_console_stop_handler(kernel32)


def _register_console_stop_handler(kernel32) -> None:
    """Register the callback with *kernel32*; kept separate so it can be tested."""
    global _console_handler
    try:
        handler_type = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_uint)

        def _handle(event):
            if event in (_CTRL_C_EVENT, _CTRL_BREAK_EVENT):
                signal.raise_signal(signal.SIGINT)
                return True
            return False

        _console_handler = handler_type(_handle)
        kernel32.SetConsoleCtrlHandler(_console_handler, True)
    except Exception as error:
        logger.debug(f"Could not install the console stop handler: {error}")


def _stop_like_ctrl_c(signum, frame) -> None:
    """Turn the console's stop signal into the Ctrl+C path."""
    raise KeyboardInterrupt


def main() -> int:
    """Run the List Recorder until the user stops it.

    Returns the exit code: 1 when the recorder program is missing (nothing
    could ever be recorded), 0 after Ctrl+C or the automator's stop signal has
    closed every Clip. Every other fault is logged and the loop carries on.

    The Schedule file is read here only to answer which Recording Day a Clip
    belongs to. A broken edit keeps the last good Schedule, and a missing file
    means the plain calendar date; neither ever refuses recording.
    """
    load_dotenv()
    settings = load_streams_settings()
    configure_logging(settings.log_level)
    install_stop_signal()
    _log_startup(settings)

    if handoff.handoff_blocks_new_work("record_streams"):
        logger.warning(
            "A planned Windows reboot handoff is in progress; refusing to start "
            "a new List Recorder."
        )
        return 1

    if not ffmpeg_available(build_engine_settings(settings, "")):
        logger.error(
            f"The recorder program '{settings.ffmpeg_path}' was not found, so "
            f"nothing could be recorded. Set STREAMS_FFMPEG_PATH to the recorder "
            f"program."
        )
        return 1

    schedule = load_day_schedule()
    farm = ListRecorderFarm(
        settings,
        recording_day_rule=lambda moment: recording_day(schedule, moment),
    )
    # Keep the constructor backward compatible for test/alternate farms, while
    # a real farm still refuses new starts during a planned reboot handoff.
    try:
        farm._work_blocked = lambda: handoff.handoff_blocks_new_work(
            "record_streams"
        )
    except Exception:
        pass
    timeout = list_request_timeout(settings.poll_seconds)

    try:
        while True:
            if handoff.handoff_stop_requested("record_streams"):
                logger.info(
                    "A planned Windows reboot handoff was requested; closing "
                    "every List Recording safely before stopping."
                )
                farm.stop_all()
                handoff.write_safe_stop_ack("record_streams")
                return 0
            started = time.monotonic()
            try:
                schedule = load_day_schedule(schedule)
                entries = read_list_entries(settings.list_url, timeout)
                farm.cycle(datetime.datetime.now(), entries)
            except Exception as error:
                logger.error(
                    f"Unexpected problem while reading the Stream List: {error}"
                )
            _sleep_rest_of_poll(settings.poll_seconds, started)
    except KeyboardInterrupt:
        logger.info(
            "The user stopped the List Recorder; closing every List Recording."
        )
        farm.stop_all()
        if handoff.handoff_requested():
            handoff.write_safe_stop_ack("record_streams")
        return 0


def load_day_schedule(previous=None) -> Optional[Schedule]:
    """Read the Schedule file for the Recording Day answer, or keep the last one.

    Three outcomes, the same ones the automator's own loop uses: a missing file
    means no Schedule and the plain calendar date; a valid file replaces the
    old one; a broken edit keeps *previous* and is logged once. The day rule is
    asked again at every recording start, so a fixed edit applies from the next
    start while a Clip already open keeps the day it began with.
    """
    try:
        return load_schedule(DEFAULT_SCHEDULE_PATH)
    except ScheduleError as error:
        logger.error(f"Invalid schedule file '{DEFAULT_SCHEDULE_PATH}': {error}")
        logger.error("Keeping the last good schedule. Fix the file to apply the change.")
        return previous


def _log_startup(settings: StreamsSettings) -> None:
    """Log the values the user needs to confirm the program is set up right."""
    logger.info(f"Stream List address: {settings.list_url}")
    logger.info(
        f"Clips folder: {settings.output_dir} (each Listed Person records into a "
        f"folder of their own inside it)"
    )
    logger.info(
        f"Poll interval: {settings.poll_seconds:g} seconds; Clip length: "
        f"{settings.clip_seconds} seconds; Retry Limit: {settings.retry_limit}."
    )
    policy_settings = getattr(settings, "policy", None)
    if policy_settings is not None and not policy_settings.enabled:
        logger.info("Recording policy mode: off.")


def _sleep_rest_of_poll(poll_seconds: float, started: float) -> None:
    """Sleep the part of the poll interval the list work did not use."""
    remaining = poll_seconds - (time.monotonic() - started)
    if remaining > 0:
        time.sleep(remaining)


def _gigabytes(free_bytes: int) -> str:
    """Format a byte count as gigabytes for a log line."""
    return f"{free_bytes / BYTES_PER_GB:.1f}"


if __name__ == "__main__":
    sys.exit(main())
