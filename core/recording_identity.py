"""Durable publisher-identity observations and the Day Folder CSV.

List Recording keeps exact usernames in charge of recording paths. Alongside
that ownership it records the Publisher ID as evidence in a
fixed CSV at the top of the actual Day Folder. This module owns that CSV, the
durable attempt/confirmed-event bookkeeping outside every Person Folder, and the
atomic publication of a complete snapshot.

All bookkeeping lives under the hidden ``.list_recorder_claims`` folder, beside
the day's claims, and every change is serialized by the same per-day claim lock.
Recording faults never raise out of this module: a failed lock, a bad
destination, or a publish fault is reported back as a plain-English result while
media recording carries on.
"""

import contextlib
import csv
import datetime
import io
import json
import logging
import os
import stat
import threading
import uuid
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from . import day_folders
from .file_safety import is_reparse_point
from .recording_claims import RecordingClaimBook
from .stream_list import is_canonical_telegram_user_id

logger = logging.getLogger(__name__)

IDENTITY_CSV_NAME = "recording-identity.csv"
IDENTITY_HEADER = (
    "recording_date",
    "started_at",
    "telegram_user_id",
    "username",
    "first_clip",
)

IDENTITY_FORMAT_VERSION = 1
IDENTITY_LOCK_WAIT_SECONDS = 5.0

_THREAD_LOCKS: Dict[str, threading.Lock] = {}
_THREAD_LOCKS_GUARD = threading.Lock()


def local_now() -> datetime.datetime:
    """Return the actual current local wall-clock time with its UTC offset."""
    return datetime.datetime.now().astimezone()


def format_started_at(moment: datetime.datetime) -> str:
    """Format a start instant as ISO 8601 with seconds, fractions and offset."""
    if moment.tzinfo is None:
        moment = moment.astimezone()
    return moment.isoformat(timespec="microseconds")


def _parse_started_at(text: str) -> Optional[datetime.datetime]:
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(datetime.timezone.utc)


def _event_sort_key(event: "IdentityEvent"):
    instant = _parse_started_at(event.started_at)
    if instant is None:
        instant = datetime.datetime.max.replace(tzinfo=datetime.timezone.utc)
    return (instant, event.first_clip)


def _row_sort_key(row: Sequence[str]):
    instant = _parse_started_at(row[1]) if len(row) > 1 else None
    if instant is None:
        instant = datetime.datetime.max.replace(tzinfo=datetime.timezone.utc)
    first_clip = row[4] if len(row) > 4 else ""
    return (instant, first_clip)


@dataclass(frozen=True)
class IdentityAttempt:
    """One frozen child attempt, bound to a stable event/attempt id."""

    attempt_id: str
    recording_day: datetime.date
    started_at: str
    telegram_user_id: str
    username: str
    day_folder: str


@dataclass(frozen=True)
class IdentityEvent:
    """One confirmed child output event, ready for the day CSV."""

    event_id: str
    recording_day: datetime.date
    started_at: str
    telegram_user_id: str
    username: str
    first_clip: str

    @property
    def recording_date(self) -> str:
        return self.recording_day.isoformat()

    def csv_row(self) -> List[str]:
        return [
            self.recording_date,
            self.started_at,
            self.telegram_user_id,
            self.username,
            self.first_clip,
        ]

    def payload(self) -> dict:
        return {
            "version": IDENTITY_FORMAT_VERSION,
            "event_id": self.event_id,
            "recording_date": self.recording_date,
            "started_at": self.started_at,
            "telegram_user_id": self.telegram_user_id,
            "username": self.username,
            "first_clip": self.first_clip,
        }


@dataclass(frozen=True)
class IdentityConfirmResult:
    """What happened when one confirmed output event was recorded."""

    event_durable: bool
    published: bool = False
    reason: str = ""


def render_identity_csv(rows: Sequence[Sequence[str]]) -> str:
    """Render the fixed header and *rows* with standard CSV quoting."""
    buffer = io.StringIO(newline="")
    writer = csv.writer(
        buffer,
        delimiter=",",
        quotechar='"',
        doublequote=True,
        quoting=csv.QUOTE_MINIMAL,
        lineterminator="\n",
    )
    writer.writerow(IDENTITY_HEADER)
    for row in rows:
        writer.writerow(list(row))
    return buffer.getvalue()


def _parse_existing_csv(text: str) -> Tuple[Optional[List[List[str]]], str]:
    try:
        rows = list(
            csv.reader(
                io.StringIO(text, newline=""),
                delimiter=",",
                quotechar='"',
                doublequote=True,
            )
        )
    except csv.Error as exc:
        return None, f"the existing CSV could not be read ({exc})"
    if not rows:
        return None, "the existing CSV is empty and has no header"
    header = tuple(rows[0])
    if header != IDENTITY_HEADER:
        return None, "the existing CSV header does not match the fixed header"
    accepted: List[List[str]] = []
    for number, row in enumerate(rows[1:], start=2):
        if len(row) != len(IDENTITY_HEADER):
            return None, f"the existing CSV row {number} does not have five columns"
        accepted.append(list(row))
    return accepted, ""


def _write_json_atomic(path: str, payload: dict) -> None:
    from . import atomic_json

    atomic_json.atomic_write_json(path, payload)


class RecordingIdentityBook:
    """The durable per-day identity observation book and CSV publisher."""

    def __init__(
        self,
        output_dir: str,
        folder_prefix: str = "",
        claim_book: Optional[RecordingClaimBook] = None,
    ):
        self._output_dir = os.path.abspath(output_dir)
        self._folder_prefix = folder_prefix or ""
        if claim_book is None:
            claim_book = RecordingClaimBook(output_dir, self._folder_prefix)
        self._claim_book = claim_book
        self._loaded_days = set()
        self._events_by_day: Dict[datetime.date, Dict[str, IdentityEvent]] = {}
        self._published_ids: Dict[datetime.date, set] = {}
        self._dirty_days = set()
        self._active_attempt_ids = set()

    # ------------------------------------------------------------------
    # Paths and locks
    # ------------------------------------------------------------------

    @property
    def claim_book(self) -> RecordingClaimBook:
        return self._claim_book

    def _day_dir(self, recording_day: datetime.date) -> str:
        return os.path.join(
            self._claim_book.root, self._claim_book.day_key(recording_day)
        )

    def _identity_dir(self, recording_day: datetime.date) -> str:
        return os.path.join(self._day_dir(recording_day), "identity")

    def _events_dir(self, recording_day: datetime.date) -> str:
        return os.path.join(self._identity_dir(recording_day), "events")

    def _attempts_dir(self, recording_day: datetime.date) -> str:
        return os.path.join(self._identity_dir(recording_day), "attempts")

    def _pending_path(self, recording_day: datetime.date) -> str:
        return os.path.join(self._identity_dir(recording_day), "publish-pending.json")

    def _published_path(self, recording_day: datetime.date) -> str:
        return os.path.join(self._identity_dir(recording_day), "published.json")

    def day_folder_path(self, recording_day: datetime.date) -> str:
        return os.path.abspath(
            day_folders.day_folder_path(
                self._output_dir, self._folder_prefix, recording_day
            )
        )

    def _ensure_bookkeeping_dirs(self, recording_day: datetime.date) -> None:
        os.makedirs(self._events_dir(recording_day), exist_ok=True)
        os.makedirs(self._attempts_dir(recording_day), exist_ok=True)

    @contextlib.contextmanager
    def _locked_day(self, recording_day: datetime.date):
        day_lock = getattr(self._claim_book, "_day_lock", None)
        if day_lock is not None:
            with day_lock(recording_day) as acquired:
                yield acquired
            return
        # Stand-in for an injected claim book in tests: still bound/thread safe.
        key = os.path.normcase(
            os.path.abspath(os.path.join(self._day_dir(recording_day), "lock"))
        )
        with _THREAD_LOCKS_GUARD:
            lock = _THREAD_LOCKS.setdefault(key, threading.Lock())
        acquired = lock.acquire(timeout=IDENTITY_LOCK_WAIT_SECONDS)
        try:
            yield acquired
        finally:
            if acquired:
                lock.release()

    # ------------------------------------------------------------------
    # Attempts
    # ------------------------------------------------------------------

    def begin_attempt(
        self,
        recording_day: datetime.date,
        username: str,
        telegram_user_id: Optional[str],
        started_at: str,
        day_folder: str,
    ) -> IdentityAttempt:
        """Create a stable durable attempt record before the child launches."""
        attempt_id = uuid.uuid4().hex
        attempt = IdentityAttempt(
            attempt_id=attempt_id,
            recording_day=recording_day,
            started_at=started_at,
            telegram_user_id=telegram_user_id or "",
            username=username,
            day_folder=day_folder,
        )
        self._active_attempt_ids.add(attempt_id)
        payload = {
            "version": IDENTITY_FORMAT_VERSION,
            "attempt_id": attempt_id,
            "recording_date": recording_day.isoformat(),
            "started_at": started_at,
            "telegram_user_id": attempt.telegram_user_id,
            "username": username,
            "day_folder": day_folder,
            "status": "pending",
            "first_clip": "",
        }
        try:
            os.makedirs(self._day_dir(recording_day), exist_ok=True)
            self._ensure_bookkeeping_dirs(recording_day)
            with self._locked_day(recording_day) as acquired:
                if not acquired:
                    logger.warning(
                        "The recording identity bookkeeping is busy; attempt "
                        f"{attempt_id} stays in memory only for now."
                    )
                    return attempt
                _write_json_atomic(
                    os.path.join(self._attempts_dir(recording_day), attempt_id + ".json"),
                    payload,
                )
        except OSError as exc:
            logger.warning(
                f"Could not save the recording attempt record for {username!r}: {exc}"
            )
        return attempt

    def mark_attempt_failed(self, attempt: IdentityAttempt) -> None:
        """Mark a launch that never spawned as failed, never unconfirmed."""
        self._active_attempt_ids.discard(attempt.attempt_id)
        path = os.path.join(
            self._attempts_dir(attempt.recording_day), attempt.attempt_id + ".json"
        )
        try:
            if not os.path.isfile(path):
                return
            with self._locked_day(attempt.recording_day) as acquired:
                if not acquired:
                    return
                with open(path, "r", encoding="utf-8") as handle:
                    payload = json.load(handle)
                if isinstance(payload, dict):
                    payload["status"] = "failed"
                    _write_json_atomic(path, payload)
        except (OSError, ValueError, json.JSONDecodeError):
            pass

    def finish_unconfirmed(self, attempt: IdentityAttempt) -> None:
        """Mark a child that produced no confirmed output as unconfirmed."""
        self._active_attempt_ids.discard(attempt.attempt_id)
        path = os.path.join(
            self._attempts_dir(attempt.recording_day), attempt.attempt_id + ".json"
        )
        event_path = os.path.join(
            self._events_dir(attempt.recording_day), attempt.attempt_id + ".json"
        )
        try:
            with self._locked_day(attempt.recording_day) as acquired:
                if not acquired:
                    return
                if os.path.isfile(event_path):
                    return
                if os.path.isfile(path):
                    try:
                        with open(path, "r", encoding="utf-8") as handle:
                            payload = json.load(handle)
                        if isinstance(payload, dict) and payload.get("status") == "pending":
                            payload["status"] = "unconfirmed"
                            _write_json_atomic(path, payload)
                    except (OSError, ValueError, json.JSONDecodeError):
                        pass
        except OSError:
            pass
        logger.info(
            f"The recording attempt for {attempt.username!r} ended without a "
            "confirmed Clip; it remains unconfirmed and adds no CSV row."
        )

    # ------------------------------------------------------------------
    # Confirmed output and CSV publication
    # ------------------------------------------------------------------

    def confirm_attempt(
        self, attempt: IdentityAttempt, first_clip: str
    ) -> IdentityConfirmResult:
        """Persist a confirmed output event once and publish the day snapshot."""
        event = IdentityEvent(
            event_id=attempt.attempt_id,
            recording_day=attempt.recording_day,
            started_at=attempt.started_at,
            telegram_user_id=attempt.telegram_user_id,
            username=attempt.username,
            first_clip=first_clip,
        )
        day = attempt.recording_day
        event_path = os.path.join(self._events_dir(day), event.event_id + ".json")
        attempt_path = os.path.join(
            self._attempts_dir(day), attempt.attempt_id + ".json"
        )
        try:
            os.makedirs(self._day_dir(day), exist_ok=True)
            self._ensure_bookkeeping_dirs(day)
            with self._locked_day(day) as acquired:
                if not acquired:
                    # The confirmed event is the durable evidence a short-lived
                    # child existed: save it under its own unique name now so the
                    # next locked reconciliation publishes it instead of losing it.
                    try:
                        _write_json_atomic(event_path, event.payload())
                    except OSError as exc:
                        return IdentityConfirmResult(
                            False,
                            False,
                            f"Could not save the confirmed event: {exc}",
                        )
                    self._active_attempt_ids.discard(attempt.attempt_id)
                    self._events_by_day.setdefault(day, {})[
                        event.event_id
                    ] = event
                    self._loaded_days.discard(day)
                    self._dirty_days.add(day)
                    logger.warning(
                        "The recording identity bookkeeping was busy; the "
                        f"confirmed event for {attempt.username!r} was saved "
                        "durably and publication will retry."
                    )
                    return IdentityConfirmResult(
                        True,
                        False,
                        "The recording identity bookkeeping is busy; the "
                        "confirmed event is saved and publication will retry.",
                    )
                try:
                    _write_json_atomic(event_path, event.payload())
                except OSError as exc:
                    return IdentityConfirmResult(
                        False, False, f"Could not save the confirmed event: {exc}"
                    )
                self._active_attempt_ids.discard(attempt.attempt_id)
                try:
                    self._update_attempt_confirmed_locked(
                        attempt_path, event.first_clip
                    )
                except OSError:
                    pass
                self._load_day_locked(day)
                self._events_by_day.setdefault(day, {})[event.event_id] = event
                self._dirty_days.add(day)
                published = self._flush_day_locked(day)
                return IdentityConfirmResult(
                    True,
                    published,
                    "" if published else "The CSV could not be published yet; retry is pending.",
                )
        except OSError as exc:
            return IdentityConfirmResult(
                False, False, f"Could not record the confirmed event: {exc}"
            )

    def _update_attempt_confirmed_locked(self, path: str, first_clip: str) -> None:
        if not os.path.isfile(path):
            return
        try:
            with open(path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, ValueError, json.JSONDecodeError):
            return
        if not isinstance(payload, dict):
            return
        payload["status"] = "confirmed"
        payload["first_clip"] = first_clip
        _write_json_atomic(path, payload)

    def reconcile_day(self, recording_day: datetime.date) -> bool:
        """Reconcile durable events/pending publication for one day, then retry."""
        identity_dir = self._identity_dir(recording_day)
        if not os.path.isdir(identity_dir):
            return True
        try:
            with self._locked_day(recording_day) as acquired:
                if not acquired:
                    return False
                self._load_day_locked(recording_day)
                if self._dirty_days or os.path.isfile(
                    self._pending_path(recording_day)
                ):
                    return self._flush_day_locked(recording_day)
                return True
        except OSError as exc:
            logger.warning(
                f"Could not reconcile the recording identity CSV for "
                f"{recording_day}: {exc}"
            )
            return False

    def retry_publish(self, recording_day: datetime.date) -> bool:
        """Retry a previously failed publication; no work when unchanged."""
        if recording_day not in self._dirty_days and not os.path.isfile(
            self._pending_path(recording_day)
        ):
            return True
        try:
            with self._locked_day(recording_day) as acquired:
                if not acquired:
                    return False
                self._load_day_locked(recording_day)
                return self._flush_day_locked(recording_day)
        except OSError as exc:
            logger.warning(
                f"Could not retry the recording identity CSV for "
                f"{recording_day}: {exc}"
            )
            return False

    def published_event_ids(self, recording_day: datetime.date) -> set:
        """Return event ids already published in this day's complete CSV."""
        self._load_if_possible(recording_day)
        return set(self._published_ids.get(recording_day, set()))

    def confirmed_events(self, recording_day: datetime.date) -> List[IdentityEvent]:
        """Return confirmed events for one day, in sorted CSV order."""
        self._load_if_possible(recording_day)
        events = list(self._events_by_day.get(recording_day, {}).values())
        events.sort(key=_event_sort_key)
        return events

    def _load_if_possible(self, recording_day: datetime.date) -> None:
        try:
            with self._locked_day(recording_day) as acquired:
                if acquired:
                    self._load_day_locked(recording_day)
        except OSError:
            pass

    # ------------------------------------------------------------------
    # Loading durable bookkeeping
    # ------------------------------------------------------------------

    def _load_day_locked(self, recording_day: datetime.date) -> None:
        if recording_day in self._loaded_days:
            return
        self._loaded_days.add(recording_day)
        events: Dict[str, IdentityEvent] = {}
        events_dir = self._events_dir(recording_day)
        if os.path.isdir(events_dir):
            try:
                names = sorted(os.listdir(events_dir))
            except OSError:
                names = []
            for name in names:
                if not name.endswith(".json"):
                    continue
                path = os.path.join(events_dir, name)
                try:
                    with open(path, "r", encoding="utf-8") as handle:
                        payload = json.load(handle)
                    event = self._event_from_payload(payload)
                except (OSError, ValueError, json.JSONDecodeError) as exc:
                    logger.warning(
                        f"The recording identity event '{path}' could not be read: {exc}"
                    )
                    continue
                if event is None:
                    logger.warning(
                        f"The recording identity event '{path}' is incomplete and was ignored."
                    )
                    continue
                events[event.event_id] = event
        self._events_by_day[recording_day] = events

        published_ids = set()
        published_path = self._published_path(recording_day)
        if os.path.isfile(published_path):
            try:
                with open(published_path, "r", encoding="utf-8") as handle:
                    payload = json.load(handle)
                ids = payload.get("published_event_ids") if isinstance(payload, dict) else None
                if (
                    isinstance(payload, dict)
                    and payload.get("version") == IDENTITY_FORMAT_VERSION
                    and isinstance(ids, list)
                    and all(isinstance(item, str) for item in ids)
                ):
                    published_ids = set(ids)
                else:
                    logger.warning(
                        f"The recording identity published state '{published_path}' "
                        "is incomplete; confirmed events will be reconciled from the CSV."
                    )
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                logger.warning(
                    f"The recording identity published state '{published_path}' "
                    f"could not be read: {exc}"
                )
        self._published_ids[recording_day] = published_ids
        self._report_interrupted_attempts_locked(recording_day)
        if os.path.isfile(self._pending_path(recording_day)) or any(
            event_id not in published_ids for event_id in events
        ):
            self._dirty_days.add(recording_day)

    def _report_interrupted_attempts_locked(
        self, recording_day: datetime.date
    ) -> None:
        attempts_dir = self._attempts_dir(recording_day)
        if not os.path.isdir(attempts_dir):
            return
        try:
            names = sorted(os.listdir(attempts_dir))
        except OSError:
            return
        for name in names:
            if not name.endswith(".json"):
                continue
            path = os.path.join(attempts_dir, name)
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    payload = json.load(handle)
            except (OSError, ValueError, json.JSONDecodeError):
                continue
            if not isinstance(payload, dict):
                continue
            if payload.get("status") != "pending":
                continue
            attempt_id = payload.get("attempt_id")
            if attempt_id in self._active_attempt_ids:
                continue
            if isinstance(attempt_id, str) and os.path.isfile(
                os.path.join(self._events_dir(recording_day), attempt_id + ".json")
            ):
                continue
            username = payload.get("username", "")
            logger.warning(
                f"A previous recording attempt for {username!r} on "
                f"{recording_day} has no confirmed output; it remains unconfirmed."
            )
            payload["status"] = "unconfirmed"
            try:
                _write_json_atomic(path, payload)
            except OSError:
                pass

    @staticmethod
    def _event_from_payload(payload) -> Optional[IdentityEvent]:
        if not isinstance(payload, dict):
            return None
        if payload.get("version") != IDENTITY_FORMAT_VERSION:
            return None
        event_id = payload.get("event_id")
        day_text = payload.get("recording_date")
        started_at = payload.get("started_at")
        user_id = payload.get("telegram_user_id")
        username = payload.get("username")
        first_clip = payload.get("first_clip")
        if not isinstance(event_id, str) or not event_id:
            return None
        if not isinstance(day_text, str):
            return None
        try:
            day = datetime.date.fromisoformat(day_text)
        except ValueError:
            return None
        if not isinstance(started_at, str) or _parse_started_at(started_at) is None:
            return None
        if not isinstance(user_id, str):
            return None
        if user_id != "" and not is_canonical_telegram_user_id(user_id):
            return None
        if not isinstance(username, str) or not username or username != username.strip():
            return None
        if (
            not isinstance(first_clip, str)
            or not first_clip
            or "\\" in first_clip
            or first_clip.startswith("/")
            or ".." in first_clip.split("/")
        ):
            return None
        return IdentityEvent(
            event_id=event_id,
            recording_day=day,
            started_at=started_at,
            telegram_user_id=user_id,
            username=username,
            first_clip=first_clip,
        )

    # ------------------------------------------------------------------
    # Atomic CSV publication
    # ------------------------------------------------------------------

    def _flush_day_locked(self, recording_day: datetime.date) -> bool:
        identity_dir = self._identity_dir(recording_day)
        if not os.path.isdir(identity_dir):
            return True
        pending_path = self._pending_path(recording_day)
        published_path = self._published_path(recording_day)
        published_ids = set(self._published_ids.get(recording_day, set()))

        pending = self._read_pending_locked(pending_path)
        if pending is not None:
            pending_ids = set(pending["event_ids"])
            if pending_ids and pending_ids <= published_ids:
                # The pending snapshot was already committed before a crash;
                # never replay a stale snapshot over newer data.
                try:
                    os.unlink(pending_path)
                except OSError:
                    pass
                pending = None
            else:
                ok, reason = self._publish_csv_locked(
                    recording_day, pending["csv_text"]
                )
                if not ok:
                    logger.warning(
                        f"Could not publish the recording identity CSV for "
                        f"{recording_day}: {reason}. The previous complete CSV "
                        "and confirmed events are kept for retry."
                    )
                    self._dirty_days.add(recording_day)
                    return False
                try:
                    _write_json_atomic(
                        published_path,
                        {
                            "version": IDENTITY_FORMAT_VERSION,
                            "published_event_ids": sorted(pending_ids),
                        },
                    )
                except OSError as exc:
                    logger.warning(
                        f"Could not save the recording identity published state: {exc}"
                    )
                    self._dirty_days.add(recording_day)
                    return False
                try:
                    os.unlink(pending_path)
                except OSError:
                    pass
                self._published_ids[recording_day] = pending_ids
                published_ids = pending_ids

        events = self._events_by_day.setdefault(recording_day, {})
        new_events = [
            event
            for event_id, event in events.items()
            if event_id not in published_ids
        ]
        if not new_events:
            self._dirty_days.discard(recording_day)
            return True

        accepted_rows, problem = self._read_existing_rows_locked(recording_day)
        if problem is not None:
            logger.warning(
                f"Could not publish the recording identity CSV for "
                f"{recording_day}: {problem}. The previous complete CSV and "
                "confirmed events are kept for retry."
            )
            self._dirty_days.add(recording_day)
            return False

        row_entries: List[Tuple[tuple, List[str]]] = [
            (_row_sort_key(row), row) for row in accepted_rows
        ]
        new_events.sort(key=_event_sort_key)
        for event in new_events:
            row = event.csv_row()
            row_entries.append((_row_sort_key(row), row))
        row_entries.sort(key=lambda item: item[0])
        csv_text = render_identity_csv([row for _key, row in row_entries])
        pending_ids = published_ids | {event.event_id for event in new_events}

        try:
            _write_json_atomic(
                pending_path,
                {
                    "version": IDENTITY_FORMAT_VERSION,
                    "event_ids": sorted(pending_ids),
                    "csv_text": csv_text,
                },
            )
        except OSError as exc:
            logger.warning(
                f"Could not prepare the recording identity CSV update for "
                f"{recording_day}: {exc}. The previous complete CSV and "
                "confirmed events are kept for retry."
            )
            self._dirty_days.add(recording_day)
            return False

        ok, reason = self._publish_csv_locked(recording_day, csv_text)
        if not ok:
            logger.warning(
                f"Could not publish the recording identity CSV for "
                f"{recording_day}: {reason}. The previous complete CSV and "
                "confirmed events are kept for retry."
            )
            self._dirty_days.add(recording_day)
            return False
        try:
            _write_json_atomic(
                published_path,
                {
                    "version": IDENTITY_FORMAT_VERSION,
                    "published_event_ids": sorted(pending_ids),
                },
            )
        except OSError as exc:
            logger.warning(
                f"Could not save the recording identity published state for "
                f"{recording_day}: {exc}. Retrying keeps the same snapshot."
            )
            self._dirty_days.add(recording_day)
            return False
        try:
            os.unlink(pending_path)
        except OSError:
            pass
        self._published_ids[recording_day] = pending_ids
        self._dirty_days.discard(recording_day)
        return True

    @staticmethod
    def _read_pending_locked(path: str) -> Optional[dict]:
        if not os.path.isfile(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            logger.warning(
                f"The recording identity pending update '{path}' could not be read: {exc}"
            )
            return None
        if (
            not isinstance(payload, dict)
            or payload.get("version") != IDENTITY_FORMAT_VERSION
            or not isinstance(payload.get("csv_text"), str)
            or not isinstance(payload.get("event_ids"), list)
            or not all(isinstance(item, str) for item in payload["event_ids"])
        ):
            logger.warning(
                f"The recording identity pending update '{path}' is incomplete and was ignored."
            )
            return None
        return payload

    def _destination_problem_locked(
        self, recording_day: datetime.date
    ) -> Optional[str]:
        expected_name = day_folders.day_folder_name(
            self._folder_prefix, recording_day
        )
        day_folder = self.day_folder_path(recording_day)
        parent = os.path.dirname(day_folder)
        try:
            parent_names = os.listdir(parent)
        except OSError as exc:
            return f"the Day Folder parent could not be read ({exc})"
        if expected_name not in parent_names:
            folded = [
                name
                for name in parent_names
                if os.path.normcase(name) == os.path.normcase(expected_name)
            ]
            if folded:
                return (
                    f"the Day Folder is spelled {folded[0]!r}, not {expected_name!r}"
                )
            return f"the Day Folder '{day_folder}' is missing"
        try:
            day_stat = os.lstat(day_folder)
        except OSError as exc:
            return f"the Day Folder could not be read ({exc})"
        if is_reparse_point(day_stat) or not stat.S_ISDIR(day_stat.st_mode):
            return f"the Day Folder '{day_folder}' is not a plain folder"
        try:
            claimed = self._claim_book.claimed_clean_names(recording_day)
        except OSError as exc:
            return f"the Day Folder ownership could not be checked ({exc})"
        if not claimed:
            return (
                f"the Day Folder '{day_folder}' is not owned by a List Recording claim"
            )

        try:
            names = os.listdir(day_folder)
        except OSError as exc:
            return f"the Day Folder could not be listed ({exc})"
        if IDENTITY_CSV_NAME in names:
            csv_path = os.path.join(day_folder, IDENTITY_CSV_NAME)
            try:
                csv_stat = os.lstat(csv_path)
            except OSError as exc:
                return f"the CSV destination could not be read ({exc})"
            if is_reparse_point(csv_stat):
                return f"the CSV destination '{csv_path}' is a link or redirect"
            if not stat.S_ISREG(csv_stat.st_mode):
                return f"the CSV destination '{csv_path}' is not a regular file"
        else:
            folded = [
                name
                for name in names
                if os.path.normcase(name) == os.path.normcase(IDENTITY_CSV_NAME)
            ]
            if folded:
                return (
                    f"the CSV destination is spelled {folded[0]!r}, not "
                    f"{IDENTITY_CSV_NAME!r}"
                )
        return None

    def _read_existing_rows_locked(
        self, recording_day: datetime.date
    ) -> Tuple[List[List[str]], Optional[str]]:
        problem = self._destination_problem_locked(recording_day)
        if problem is not None:
            return [], problem
        day_folder = self.day_folder_path(recording_day)
        csv_path = os.path.join(day_folder, IDENTITY_CSV_NAME)
        if not os.path.lexists(csv_path):
            return [], None
        try:
            with open(csv_path, "rb") as handle:
                raw = handle.read()
            text = raw.decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            return [], f"the existing CSV could not be read ({exc})"
        rows, problem = _parse_existing_csv(text)
        if problem:
            return [], problem
        return rows or [], None

    def _publish_csv_locked(
        self, recording_day: datetime.date, csv_text: str
    ) -> Tuple[bool, str]:
        problem = self._destination_problem_locked(recording_day)
        if problem is not None:
            return False, problem
        day_folder = self.day_folder_path(recording_day)
        csv_path = os.path.join(day_folder, IDENTITY_CSV_NAME)
        temp = os.path.join(day_folder, f".tmp-identity-{uuid.uuid4().hex}")
        data = csv_text.encode("utf-8")
        try:
            fd = os.open(
                temp,
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | getattr(os, "O_BINARY", 0),
                0o600,
            )
            try:
                os.write(fd, data)
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(temp, csv_path)
            return True, ""
        except OSError as exc:
            return False, str(exc)
        finally:
            if os.path.lexists(temp):
                try:
                    os.unlink(temp)
                except OSError:
                    pass
