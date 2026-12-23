"""Read the Stream List and turn its reply into Listed Person entries.

The local bridge publishes one JSON array of whoever is streaming right now,
each item carrying a ``username`` and a ``stream`` address, and optionally a
``telegram_user_id``. This module does two things only: fetch that text, and
parse it into :class:`ListedStream` values. It holds no state, watches no clock,
starts no recording, and knows nothing about the Clips folder or the recorder
engine.

The parse half never raises for bad content. A reply that is not a list, or an
item that is missing a field, comes back as a plain-English problem string so
the caller can log it and carry on: a broken list is an ordinary outcome, not an
exception. Only :func:`fetch_stream_list_text` touches the network, and it
lets its own failure travel to the caller unchanged, because the caller owns
the logging and the decision to keep recording.
"""

import json
import urllib.request
from dataclasses import dataclass
from typing import List, Optional, Tuple

# The item keys the bridge sends and this module needs. Extra keys are ignored.
_USERNAME_KEY = "username"
_STREAM_KEY = "stream"
_TELEGRAM_USER_ID_KEY = "telegram_user_id"

# Publisher IDs are positive whole numbers up to 40 bits minus one.
MAX_TELEGRAM_USER_ID = 1099511627775


def is_canonical_telegram_user_id(value) -> bool:
    """Return True only for a canonical Publisher ID JSON string.

    A known ID is a JSON string of ASCII decimal digits from ``1`` through
    :data:`MAX_TELEGRAM_USER_ID`: no leading zeroes, whitespace, signs,
    non-ASCII digits or numeric JSON values. Anything else is malformed.
    """
    if not isinstance(value, str) or not value:
        return False
    if not value.isascii() or not value.isdigit():
        return False
    if value.startswith("0"):
        return False
    if len(value) > len(str(MAX_TELEGRAM_USER_ID)):
        return False
    return int(value) <= MAX_TELEGRAM_USER_ID


def canonical_telegram_user_id(value) -> Optional[str]:
    """Return *value* as canonical ID text, or None when it is not known-valid.

    This is the shared guard for callers that already accepted parsing: it
    never guesses an ID from a URL, a folder or an alias.
    """
    if not is_canonical_telegram_user_id(value):
        return None
    return str(value)


@dataclass(frozen=True)
class ListedStream:
    """One Listed Person as the Stream List described them.

    ``username`` is the display name exactly as sent, only trimmed; it stays
    the person's identity for the whole run. ``stream`` is the absolute address
    the recorder is pointed at. ``telegram_user_id`` is the validated canonical
    Publisher ID text when present, or ``None`` when the field was missing, null
    or not supplied by an old publisher. Both name and stream are never empty.
    """

    username: str
    stream: str
    telegram_user_id: Optional[str] = None


class ListedEntries(list):
    """The usable entries of one reply, carrying the reply's other facts.

    It behaves as the plain list callers already expect. The extra attributes
    let the farm keep exact-name state intact for rows that were skipped for a
    malformed ID or a conflicting ID assertion without advancing absence grace.
    """

    def __init__(
        self,
        entries=(),
        conflicting_usernames=(),
        malformed_usernames=(),
    ):
        super().__init__(entries)
        self.conflicting_usernames = tuple(conflicting_usernames)
        self.malformed_usernames = tuple(malformed_usernames)

    @property
    def conflicting_names(self) -> Tuple[str, ...]:
        return self.conflicting_usernames

    @property
    def malformed_names(self) -> Tuple[str, ...]:
        return self.malformed_usernames


def fetch_stream_list_text(address: str, timeout: float) -> str:
    """Fetch one Stream List reply at *address* and return it as text.

    This is the single place a network request is made. Tests replace this
    function so the rest of the program can run without a bridge. Failures are
    deliberately not caught: a timeout or a refused connection must reach the
    caller, which logs it and keeps every recording running.
    """
    with urllib.request.urlopen(address, timeout=timeout) as reply:
        return reply.read().decode("utf-8", errors="replace")


@dataclass(frozen=True)
class StreamListParse:
    """The result of decoding one Stream List reply a single time.

    ``is_array`` says whether the complete reply is a valid top-level JSON
    array. Only then are ``entries`` a roster the caller may reconcile; a
    malformed or non-array reply carries no entries and one problem. Problems
    name every skipped item, and a valid array with every item skipped is still
    a valid array. ``conflicting_usernames`` names exact usernames whose usable
    rows asserted two different known Publisher IDs; ``malformed_usernames``
    names exact usernames readable on an item made ineligible by a malformed ID.
    """

    is_array: bool
    entries: List[ListedStream]
    problems: List[str]
    conflicting_usernames: Tuple[str, ...] = ()
    malformed_usernames: Tuple[str, ...] = ()


def parse_stream_list_reply(text: str) -> StreamListParse:
    """Decode a Stream List reply once into validity, entries, and problems.

    The reply must be a JSON array; anything else gives no entries, no array,
    and exactly one problem saying what arrived instead. Items are kept in
    reply order and trimmed. An item is skipped, with a problem naming its
    position, when it is not an object, lacks a field, holds a non-string
    value, is blank, or carries a malformed ``telegram_user_id``. Exact repeats
    keep the first usable row and never fill a missing ID or replace an
    address; two usable rows asserting different known IDs hold that exact
    name. Case variants are separate people and stay separate. Nothing is
    merged or renamed. An empty array means nobody is streaming and gives no
    problems.

    This function never raises for bad content, and it does not log: the
    problems are returned so the caller can log them at the level it chooses.
    """
    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return StreamListParse(
            False, [], [_not_a_list_problem("text that is not JSON")]
        )

    if not isinstance(payload, list):
        return StreamListParse(False, [], [_not_a_list_problem(_describe(payload))])

    entries: List[ListedStream] = []
    problems: List[str] = []
    first_by_name = {}
    known_ids_by_name = {}
    conflicting: List[str] = []
    malformed: List[str] = []

    for position, item in enumerate(payload, start=1):
        entry, problem, readable_name, id_malformed = _parse_item(item, position)
        if problem is not None:
            problems.append(problem)
            if id_malformed and readable_name and readable_name not in malformed:
                malformed.append(readable_name)
            continue

        # Identity is the exact trimmed username, so only an exact repeat is
        # compared. "Qiqi" and "qiqi" are different people and both stay listed.
        username_key = entry.username
        if username_key in first_by_name:
            first = first_by_name[username_key]
            ids = known_ids_by_name.setdefault(username_key, set())
            if first.telegram_user_id is not None:
                ids.add(first.telegram_user_id)
            if entry.telegram_user_id is not None:
                ids.add(entry.telegram_user_id)
            if len(ids) > 1:
                if username_key not in conflicting:
                    conflicting.append(username_key)
                entries[:] = [
                    kept for kept in entries if kept.username != username_key
                ]
                problems.append(
                    "Stream List item %d was skipped: username %r has "
                    "conflicting telegram_user_id values in this reply."
                    % (position, username_key)
                )
            else:
                problems.append(
                    "Stream List item %d was skipped: username %r is already listed."
                    % (position, username_key)
                )
            continue

        first_by_name[username_key] = entry
        if entry.telegram_user_id is not None:
            known_ids_by_name[username_key] = {entry.telegram_user_id}
        entries.append(entry)

    result_entries = ListedEntries(
        entries,
        conflicting_usernames=conflicting,
        malformed_usernames=malformed,
    )
    return StreamListParse(
        True,
        result_entries,
        problems,
        conflicting_usernames=tuple(conflicting),
        malformed_usernames=tuple(malformed),
    )


def parse_stream_list(text: str) -> Tuple[List[ListedStream], List[str]]:
    """Parse a Stream List reply into entries plus one problem per skip.

    This wrapper keeps the original callers' two-value result while delegating
    to the one decode in :func:`parse_stream_list_reply`; callers that need to
    know whether the reply was a valid array use that function directly.
    """
    parsed = parse_stream_list_reply(text)
    return parsed.entries, parsed.problems


def _parse_item(
    item, position: int
) -> Tuple[Optional[ListedStream], Optional[str], Optional[str], bool]:
    """Return the entry for one reply *item*, its problem, and parsed facts.

    The third value is the exact readable username whenever it can be read, so
    a malformed ID row can keep that name's last good state. The fourth says
    whether this item was rejected specifically for a malformed Publisher ID.
    """
    if not isinstance(item, dict):
        return None, _item_problem(position, "it is not an object"), None, False

    readable_name: Optional[str] = None
    values = {}
    for key, label in (
        (_USERNAME_KEY, "username"),
        (_STREAM_KEY, "stream"),
        (_TELEGRAM_USER_ID_KEY, "telegram_user_id"),
    ):
        if key not in item:
            if key == _TELEGRAM_USER_ID_KEY:
                values[key] = None
                continue
            return None, _item_problem(position, "it has no %s" % label), readable_name, False

        value = item[key]
        if key == _TELEGRAM_USER_ID_KEY:
            if value is not None and not is_canonical_telegram_user_id(value):
                return (
                    None,
                    _item_problem(position, "its telegram_user_id is malformed"),
                    readable_name,
                    True,
                )
            values[key] = value
            continue

        if not isinstance(value, str):
            return (
                None,
                _item_problem(position, "its %s is not text" % label),
                readable_name,
                False,
            )
        if not value.strip():
            return (
                None,
                _item_problem(position, "its %s is blank" % label),
                readable_name,
                False,
            )
        if key == _USERNAME_KEY:
            readable_name = value.strip()
        values[key] = value

    return (
        ListedStream(
            username=values[_USERNAME_KEY].strip(),
            stream=values[_STREAM_KEY].strip(),
            telegram_user_id=values[_TELEGRAM_USER_ID_KEY],
        ),
        None,
        readable_name,
        False,
    )


def _describe(payload) -> str:
    """Name what the reply held, in words a log reader understands."""
    if payload is None:
        return "nothing (null)"
    if isinstance(payload, bool):
        return "a true/false value"
    if isinstance(payload, dict):
        return "a JSON object"
    if isinstance(payload, str):
        return "a JSON string"
    if isinstance(payload, (int, float)):
        return "a JSON number"
    return "an unexpected value"


def _not_a_list_problem(arrived: str) -> str:
    """One problem for a whole reply that is not a JSON array."""
    return "Stream List reply was not a JSON array; it was %s." % arrived


def _item_problem(position: int, reason: str) -> str:
    """One problem for a single item that had to be skipped."""
    return "Stream List item %d was skipped: %s." % (position, reason)
