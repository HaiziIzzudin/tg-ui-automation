"""Shared live List Recording policy: document rules, freshness, and local reads.

One validated UTF-8 JSON document (version 1) lists allow and deny selectors for
exact publisher usernames and canonical Telegram account IDs.  Deny always wins;
otherwise an empty allow side admits everyone, and a nonempty allow side needs
one matching selector.  Username selectors are whole-string, case-sensitive
globs where only ``*``, ``?`` and backslash escapes have meaning.

This module owns the common contract both policy sources share: validation,
matching, freshness/expiry, safe diagnostics, and the background refresh
schedule with at most one read in flight.  The local file source lives here;
the GitHub transport and private cache layer on top of the same
:class:`PolicyRefreshResult` contract later, without changing the matcher or
the admission rules used by the List Recorder.
"""

from __future__ import annotations

import json
import math
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Tuple

from .stream_list import is_canonical_telegram_user_id

# ---------------------------------------------------------------------------
# Settings defaults (defined here so the runtime and settings loader agree)
# ---------------------------------------------------------------------------

DEFAULT_POLICY_SOURCE = "off"
DEFAULT_POLICY_REFRESH_SECONDS = 30.0
DEFAULT_POLICY_TIMEOUT_SECONDS = 5.0
DEFAULT_POLICY_MAX_AGE_SECONDS = 900.0
DEFAULT_POLICY_MAX_BYTES = 65536
DEFAULT_POLICY_GITHUB_API_VERSION = "2026-03-10"

POLICY_SOURCE_OFF = "off"
POLICY_SOURCE_LOCAL = "local"
POLICY_SOURCE_GITHUB = "github"
POLICY_SOURCE_INVALID = "invalid"

VALID_POLICY_SOURCES = (
    POLICY_SOURCE_OFF,
    POLICY_SOURCE_LOCAL,
    POLICY_SOURCE_GITHUB,
)

_POLICY_REASONS = {
    "deny": "excluded by a deny rule",
    "no_allow_match": "not matched by the allow rules",
    "expired": "the last valid policy is expired",
    "cold": "no usable policy has been accepted yet",
    "invalid": "the recording policy settings are invalid",
    "off": "",
}


@dataclass(frozen=True)
class PolicySettings:
    """Policy settings read once at List Recorder startup.

    ``source`` is one of ``off``, ``local``, ``github`` or ``invalid`` when
    the setting itself was blank/unknown.  ``valid`` is False for invalid
    applicable settings; ``error`` then names the settings to fix without
    carrying raw values, selectors, paths or credentials.  Unused
    source-specific fields stay at empty/default values.
    """

    source: str = POLICY_SOURCE_OFF
    valid: bool = True
    error: str = ""
    local_path: str = ""
    github_owner: str = ""
    github_repo: str = ""
    github_path: str = ""
    github_ref: str = ""
    github_token: str = field(default="", repr=False)
    github_api_version: str = DEFAULT_POLICY_GITHUB_API_VERSION
    cache_path: str = ""
    refresh_seconds: float = DEFAULT_POLICY_REFRESH_SECONDS
    timeout_seconds: float = DEFAULT_POLICY_TIMEOUT_SECONDS
    max_age_seconds: float = DEFAULT_POLICY_MAX_AGE_SECONDS
    max_bytes: int = DEFAULT_POLICY_MAX_BYTES

    @property
    def enabled(self) -> bool:
        return self.source != POLICY_SOURCE_OFF


# ---------------------------------------------------------------------------
# Document validation and matching
# ---------------------------------------------------------------------------

class PolicyDocumentError(ValueError):
    """The policy document was rejected as a whole.

    Messages are safe to log: they never include the raw body, selector
    values, IDs or credentials.
    """


@dataclass(frozen=True)
class PolicyDecision:
    """Result of applying one valid policy document to one listed person."""

    allowed: bool
    reason: str = ""
    denied_by: str = ""


def _tokens_for_username_selector(selector: str) -> Tuple[Tuple[str, str], ...]:
    """Validate one username selector and return its match tokens.

    Only ``*``, ``?`` and backslash escaping ``*``, ``?`` or ``\\`` are
    special.  Every other character, including brackets, is literal.  A
    dangling or unsupported escape fails validation.  The selector must be a
    nonempty string that is already trimmed.
    """
    if not isinstance(selector, str) or selector == "":
        raise PolicyDocumentError("username selector must be nonempty text")
    if selector.strip() != selector:
        raise PolicyDocumentError("username selector must already be trimmed")
    tokens: List[Tuple[str, str]] = []
    index = 0
    length = len(selector)
    while index < length:
        character = selector[index]
        if character == "\\":
            if index + 1 >= length:
                raise PolicyDocumentError("username selector has a dangling escape")
            escaped = selector[index + 1]
            if escaped not in ("*", "?", "\\"):
                raise PolicyDocumentError("username selector has an unsupported escape")
            tokens.append(("lit", escaped))
            index += 2
            continue
        if character == "*":
            tokens.append(("star", ""))
        elif character == "?":
            tokens.append(("one", ""))
        else:
            tokens.append(("lit", character))
        index += 1
    return tuple(tokens)


def _match_username_tokens(
    tokens: Tuple[Tuple[str, str], ...], username: str
) -> bool:
    """Match *username* against validated *tokens* across its entire length.

    Iterative wildcard matching: ``*`` can absorb any run of characters while
    each ``?`` consumes exactly one Unicode character.  Case is significant.
    """
    token_index = 0
    text_index = 0
    star_token = -1
    star_text = 0
    token_count = len(tokens)
    text_length = len(username)
    while text_index < text_length:
        if token_index < token_count:
            kind, value = tokens[token_index]
            if kind == "lit" and username[text_index] == value:
                token_index += 1
                text_index += 1
                continue
            if kind == "one":
                token_index += 1
                text_index += 1
                continue
            if kind == "star":
                star_token = token_index
                star_text = text_index
                token_index += 1
                continue
        if star_token != -1:
            star_text += 1
            text_index = star_text
            token_index = star_token + 1
            continue
        return False
    while token_index < token_count and tokens[token_index][0] == "star":
        token_index += 1
    return token_index == token_count


def _unique(items: List[str]) -> Tuple[str, ...]:
    seen = set()
    result = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return tuple(result)


def _reject_json_constant(value: str):
    raise PolicyDocumentError("policy document is not valid JSON")


def _pairs_without_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise PolicyDocumentError("policy document has a duplicate key")
        result[key] = value
    return result


@dataclass(frozen=True)
class PolicyDocument:
    """One validated version-1 policy document.

    Selector tuples are collapsed (first occurrence order) and retain their
    original validated text.  Matching is whole-selector against the exact
    trimmed publisher username (case-sensitive) and the exact canonical
    account ID; an unknown ID never matches an ID selector.
    """

    allow_usernames: Tuple[str, ...] = ()
    allow_telegram_user_ids: Tuple[str, ...] = ()
    deny_usernames: Tuple[str, ...] = ()
    deny_telegram_user_ids: Tuple[str, ...] = ()

    def matches_username(self, selector: str, username: str) -> bool:
        """Return True when *selector* matches the whole *username*."""
        return _match_username_tokens(
            _tokens_for_username_selector(selector), username
        )

    def evaluate(
        self, username: Optional[str], telegram_user_id: Optional[str]
    ) -> PolicyDecision:
        """Apply deny-first precedence for one exact name and optional ID."""
        name = username if isinstance(username, str) else ""
        known_id = None
        if is_canonical_telegram_user_id(telegram_user_id):
            known_id = telegram_user_id

        for selector in self.deny_usernames:
            if _match_username_tokens(
                _tokens_for_username_selector(selector), name
            ):
                return PolicyDecision(False, _POLICY_REASONS["deny"], "deny")
        if known_id is not None and known_id in self.deny_telegram_user_ids:
            return PolicyDecision(False, _POLICY_REASONS["deny"], "deny")

        if not self.allow_usernames and not self.allow_telegram_user_ids:
            return PolicyDecision(True)
        for selector in self.allow_usernames:
            if _match_username_tokens(
                _tokens_for_username_selector(selector), name
            ):
                return PolicyDecision(True)
        if known_id is not None and known_id in self.allow_telegram_user_ids:
            return PolicyDecision(True)
        return PolicyDecision(
            False, _POLICY_REASONS["no_allow_match"], "allow"
        )


def _validate_rule_section(payload, section_name: str):
    if not isinstance(payload, dict):
        raise PolicyDocumentError(
            f"policy {section_name} section must be a JSON object"
        )
    expected = {"usernames", "telegram_user_ids"}
    if set(payload.keys()) != expected:
        raise PolicyDocumentError(
            f"policy {section_name} section must have exactly usernames and "
            "telegram_user_ids"
        )
    usernames = payload["usernames"]
    ids = payload["telegram_user_ids"]
    if not isinstance(usernames, list) or not isinstance(ids, list):
        raise PolicyDocumentError(
            f"policy {section_name} rule lists must be arrays of strings"
        )
    validated_names: List[str] = []
    for selector in usernames:
        if not isinstance(selector, str):
            raise PolicyDocumentError(
                f"policy {section_name} usernames must be strings"
            )
        _tokens_for_username_selector(selector)
        validated_names.append(selector)
    validated_ids: List[str] = []
    for selector in ids:
        if not isinstance(selector, str):
            raise PolicyDocumentError(
                f"policy {section_name} telegram_user_ids must be strings"
            )
        if not is_canonical_telegram_user_id(selector):
            raise PolicyDocumentError(
                f"policy {section_name} telegram_user_id selector is not a "
                "canonical account ID"
            )
        validated_ids.append(selector)
    return _unique(validated_names), _unique(validated_ids)


def parse_policy_document(
    data, max_bytes: int = DEFAULT_POLICY_MAX_BYTES
) -> PolicyDocument:
    """Validate one complete policy document from bytes (or text).

    The byte limit is checked on the actual bytes before parsing.  Duplicate
    keys, extra/missing keys, wrong types, unsupported versions and invalid
    selectors reject the whole document.  Errors are safe to log.
    """
    if isinstance(data, str):
        raw = data.encode("utf-8")
    elif isinstance(data, (bytes, bytearray, memoryview)):
        raw = bytes(data)
    else:
        raise PolicyDocumentError("policy document must be bytes or text")
    if len(raw) > max_bytes:
        raise PolicyDocumentError("policy document is too large")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise PolicyDocumentError("policy document is not valid UTF-8") from None
    try:
        payload = json.loads(
            text,
            object_pairs_hook=_pairs_without_duplicates,
            parse_constant=_reject_json_constant,
        )
    except PolicyDocumentError:
        raise
    except (json.JSONDecodeError, ValueError, RecursionError):
        raise PolicyDocumentError("policy document is not valid JSON") from None

    if not isinstance(payload, dict):
        raise PolicyDocumentError("policy document must be a JSON object")
    expected = {"version", "allow", "deny"}
    if set(payload.keys()) != expected:
        raise PolicyDocumentError(
            "policy document must have exactly version, allow, and deny"
        )
    version = payload["version"]
    if type(version) is not int or version != 1:
        raise PolicyDocumentError("policy version must be the integer 1")
    allow_names, allow_ids = _validate_rule_section(payload["allow"], "allow")
    deny_names, deny_ids = _validate_rule_section(payload["deny"], "deny")
    return PolicyDocument(
        allow_usernames=allow_names,
        allow_telegram_user_ids=allow_ids,
        deny_usernames=deny_names,
        deny_telegram_user_ids=deny_ids,
    )


# ---------------------------------------------------------------------------
# Safe diagnostics helpers
# ---------------------------------------------------------------------------

def _format_age(age: Optional[float]) -> str:
    if age is None:
        return "unknown"
    return f"{age:.1f}"


# ---------------------------------------------------------------------------
# Refresh results and local file source
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PolicyRefreshResult:
    """Outcome of one bounded policy source refresh.

    ``ok=True`` carries a validated document, or ``not_modified=True`` to
    confirm an already-held matching copy (GitHub 304).  ``ok=False`` carries
    only a safe reason: never a body, selector, token, raw ID or raw network
    error body.
    """

    ok: bool
    document: Optional[PolicyDocument] = None
    not_modified: bool = False
    reason: str = ""


class LocalPolicySource:
    """Read and validate one explicit local policy file on every refresh."""

    def __init__(self, path: str, max_bytes: int):
        self._path = path
        self._max_bytes = max_bytes

    @property
    def path(self) -> str:
        return self._path

    def refresh(self) -> PolicyRefreshResult:
        try:
            with open(self._path, "rb") as handle:
                data = handle.read(self._max_bytes + 1)
        except FileNotFoundError:
            return PolicyRefreshResult(
                False, reason="the local policy file was not found"
            )
        except IsADirectoryError:
            return PolicyRefreshResult(
                False, reason="the local policy path is not a file"
            )
        except OSError as error:
            detail = error.strerror or "an input/output error"
            return PolicyRefreshResult(
                False, reason=f"the local policy file could not be read ({detail})"
            )
        if len(data) > self._max_bytes:
            return PolicyRefreshResult(
                False, reason="the policy document is too large"
            )
        try:
            document = parse_policy_document(data, self._max_bytes)
        except PolicyDocumentError as error:
            return PolicyRefreshResult(False, reason=str(error))
        return PolicyRefreshResult(True, document=document)


class UnavailablePolicySource:
    """Placeholder source used when a mode has no implemented transport yet."""

    def __init__(self, reason: str):
        self._reason = reason

    def refresh(self) -> PolicyRefreshResult:
        return PolicyRefreshResult(False, reason=self._reason)


def build_policy_source(policy_settings: PolicySettings):
    """Build the source for *policy_settings*; GitHub is added by its ticket."""
    if policy_settings.source == POLICY_SOURCE_LOCAL:
        return LocalPolicySource(
            policy_settings.local_path, policy_settings.max_bytes
        )
    if policy_settings.source == POLICY_SOURCE_GITHUB:
        return UnavailablePolicySource(
            "the GitHub policy source is not available in this build"
        )
    return None


# ---------------------------------------------------------------------------
# Admission state and shared runtime
# ---------------------------------------------------------------------------

POLICY_STATE_OFF = "off"
POLICY_STATE_INVALID = "invalid"
POLICY_STATE_COLD = "cold"
POLICY_STATE_FRESH = "fresh"
POLICY_STATE_STALE = "stale"
POLICY_STATE_EXPIRED = "expired"


@dataclass(frozen=True)
class PolicyCheck:
    """One atomic policy answer for one listed person at one moment.

    ``allowed`` governs every new child launch.  ``excluded`` is True when the
    last valid document excludes this person, even after expiry, so an
    accepted exclusion can never turn into an allow merely because the source
    became unavailable.  ``reason`` is always safe to log.
    """

    enabled: bool
    allowed: bool
    excluded: bool
    state: str
    reason: str = ""
    age: Optional[float] = None


POLICY_OFF_CHECK = PolicyCheck(
    enabled=False,
    allowed=True,
    excluded=False,
    state=POLICY_STATE_OFF,
)


class PolicyRuntime:
    """Holds the latest accepted policy and refreshes it on a bounded cadence.

    The background worker performs at most one source refresh at a time and
    never blocks normal supervision or shutdown: stopping sets an event, joins
    briefly, and leaves a slow daemon read to end on its own.  Freshness age is
    measured with a monotonic clock from the last valid confirmation, not from
    the latest error.
    """

    def __init__(
        self,
        policy_settings: PolicySettings,
        source=None,
        clock: Optional[Callable[[], float]] = None,
        auto_log_mode: bool = True,
    ):
        self.settings = policy_settings
        self._source = source
        self._clock = clock or (lambda: time.monotonic())
        self._lock = threading.RLock()
        self._refresh_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._document: Optional[PolicyDocument] = None
        self._last_valid_at: Optional[float] = None
        self._stale = False
        self._last_error = ""
        self._failure_logged = False
        self._last_logged_reason = ""
        self._expired_logged = False
        self._accepted_once = False
        self._mode_logged = False
        if auto_log_mode:
            self._log_mode()

    # -- diagnostics -----------------------------------------------------

    def log_mode(self) -> None:
        self._log_mode()

    def _log_mode(self) -> None:
        if self._mode_logged:
            return
        self._mode_logged = True
        logger = _logger()
        if not self.settings.valid:
            logger.error(
                "Recording policy mode %s: invalid settings (%s); new List "
                "Recordings are held.",
                self.settings.source,
                self.settings.error or "invalid configuration",
            )
            return
        logger.info("Recording policy mode: %s.", self.settings.source)

    def _log_accepted(self, changed: bool, recovered: bool) -> None:
        logger = _logger()
        age = _format_age(0.0)
        if recovered:
            logger.info(
                "Recording policy mode %s: valid policy recovered; freshness "
                "renewed (age %ss).",
                self.settings.source,
                age,
            )
            return
        if changed and self._accepted_once:
            logger.info(
                "Recording policy mode %s: changed policy accepted; freshness "
                "renewed (age %ss).",
                self.settings.source,
                age,
            )
            return
        if not self._accepted_once:
            logger.info(
                "Recording policy mode %s: valid policy accepted; new "
                "recordings are fresh (age %ss).",
                self.settings.source,
                age,
            )

    def _record_failure(self, reason: str, now: float) -> None:
        safe_reason = reason or "policy refresh failed"
        with self._lock:
            self._last_error = safe_reason
            had_document = self._document is not None
            self._stale = had_document
            age = self._age_locked(now)
            logger = _logger()
            if self._failure_logged and not had_document:
                return
            if self._failure_logged and had_document and self._last_logged_reason == safe_reason:
                return
            self._failure_logged = True
            self._last_logged_reason = safe_reason
            if had_document:
                logger.warning(
                    "Recording policy mode %s: refresh rejected (%s); using the "
                    "last valid policy within the grace period (age %ss of "
                    "MAX_AGE %gs).",
                    self.settings.source,
                    safe_reason,
                    _format_age(age),
                    self.settings.max_age_seconds,
                )
            else:
                logger.warning(
                    "Recording policy mode %s: refresh rejected (%s); no usable "
                    "policy yet, so new List Recordings are held.",
                    self.settings.source,
                    safe_reason,
                )

    # -- freshness -------------------------------------------------------

    def _age_locked(self, now: Optional[float] = None) -> Optional[float]:
        if self._last_valid_at is None:
            return None
        if now is None:
            now = self._clock()
        age = now - self._last_valid_at
        if age < 0:
            # Defensive: a backwards clock must never extend the grace period.
            return float(self.settings.max_age_seconds)
        return age

    def _state_locked(self, age: Optional[float]) -> str:
        if not self.settings.valid:
            return POLICY_STATE_INVALID
        if self._document is None:
            return POLICY_STATE_COLD
        if age is None or age >= self.settings.max_age_seconds:
            return POLICY_STATE_EXPIRED
        if self._stale:
            return POLICY_STATE_STALE
        return POLICY_STATE_FRESH

    def _maybe_log_expired(self, state: str, age: Optional[float]) -> None:
        if state != POLICY_STATE_EXPIRED:
            return
        if self._expired_logged:
            return
        self._expired_logged = True
        _logger().warning(
            "Recording policy mode %s: the last valid policy is expired "
            "(age %ss >= MAX_AGE %gs); new List Recordings are held.",
            self.settings.source,
            _format_age(age),
            self.settings.max_age_seconds,
        )

    # -- background refresh ---------------------------------------------

    def start(self) -> None:
        if not self.settings.enabled:
            return
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            if not self.settings.valid:
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._refresh_loop,
                name="recording-policy-refresh",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            # Never wait on a slow network/file read during graceful stop.
            thread.join(timeout=0.1)

    def _refresh_loop(self) -> None:
        interval = float(self.settings.refresh_seconds)
        while not self._stop_event.is_set():
            started = time.monotonic()
            self._refresh_once(from_worker=True)
            elapsed = time.monotonic() - started
            delay = max(0.0, interval - elapsed)
            if delay <= 0:
                continue
            self._stop_event.wait(delay)

    def refresh_now(self) -> PolicyRefreshResult:
        """Run one complete source refresh, at most one at a time."""
        return self._refresh_once(from_worker=False)

    def _refresh_once(self, from_worker: bool) -> PolicyRefreshResult:
        if not self.settings.enabled:
            return PolicyRefreshResult(False, reason="recording policy is off")
        if not self.settings.valid:
            return PolicyRefreshResult(
                False, reason=self.settings.error or "invalid policy settings"
            )
        if self._source is None:
            result = PolicyRefreshResult(
                False, reason="no policy source is configured"
            )
            self._record_failure(result.reason, self._clock())
            return result
        with self._refresh_lock:
            try:
                result = self._source.refresh()
            except Exception as error:  # never expose raw error text
                result = PolicyRefreshResult(
                    False,
                    reason=f"policy refresh failed ({type(error).__name__})",
                )
        if from_worker and self._stop_event.is_set():
            return result
        self._apply_result(result, self._clock())
        return result

    def _apply_result(
        self, result: PolicyRefreshResult, now: Optional[float] = None
    ) -> None:
        if now is None:
            now = self._clock()
        if not isinstance(result, PolicyRefreshResult):
            self._record_failure("policy refresh returned an invalid result", now)
            return
        if not result.ok:
            self._record_failure(result.reason, now)
            return
        with self._lock:
            if result.not_modified:
                if self._document is None:
                    self._record_failure(
                        "received a not-modified reply without a valid policy",
                        now,
                    )
                    return
                changed = False
                document = self._document
            else:
                if result.document is None:
                    self._record_failure(
                        "policy refresh returned no policy document", now
                    )
                    return
                changed = self._document != result.document
                document = result.document
            recovered = self._failure_logged or self._stale or self._expired_logged
            self._document = document
            self._last_valid_at = now
            self._accepted_once = True
            self._log_accepted(changed, recovered)
            self._stale = False
            self._last_error = ""
            self._expired_logged = False
            self._failure_logged = False
            self._last_logged_reason = ""

    # -- direct state operations (also used by tests and the GitHub layer) --

    def accept_document(
        self, document: PolicyDocument, at: Optional[float] = None
    ) -> None:
        """Install one already-validated document as freshly confirmed."""
        if not isinstance(document, PolicyDocument):
            raise TypeError("document must be a PolicyDocument")
        self._apply_result(
            PolicyRefreshResult(True, document=document),
            self._clock() if at is None else at,
        )

    def mark_failure(self, reason: str, at: Optional[float] = None) -> None:
        """Record a rejected refresh without replacing the last valid copy."""
        self._record_failure(
            reason, self._clock() if at is None else at
        )

    def restore_stale_document(
        self,
        document: PolicyDocument,
        age_seconds: float = 0.0,
        reason: str = "restored cache pending revalidation",
    ) -> None:
        """Load a previously persisted valid copy as stale, pending a refresh.

        The source layer (GitHub cache) validates the cache and computes its
        elapsed confirmation age; this common layer only seeds the monotonic
        clock and refuses invalid or future ages.
        """
        if not isinstance(document, PolicyDocument):
            raise TypeError("document must be a PolicyDocument")
        if not math.isfinite(age_seconds) or age_seconds < 0:
            raise ValueError("age_seconds must be a finite non-negative number")
        now = self._clock()
        with self._lock:
            self._document = document
            self._last_valid_at = now - age_seconds
            self._stale = True
            self._last_error = reason
            self._expired_logged = False
            self._accepted_once = True
            self._failure_logged = False
            self._last_logged_reason = ""
            _logger().warning(
                "Recording policy mode %s: restored cache pending "
                "revalidation (%s); using the last valid policy within the "
                "grace period (age %ss of MAX_AGE %gs).",
                self.settings.source,
                reason,
                _format_age(age_seconds),
                self.settings.max_age_seconds,
            )

    def maintain(self) -> PolicyCheck:
        """Log expiry transitions even when no person is evaluated this cycle."""
        now = self._clock()
        with self._lock:
            age = self._age_locked(now)
            state = self._state_locked(age)
            self._maybe_log_expired(state, age)
        return POLICY_OFF_CHECK if not self.settings.enabled else PolicyCheck(
            enabled=True,
            allowed=state in (POLICY_STATE_FRESH, POLICY_STATE_STALE),
            excluded=False,
            state=state,
            reason="",
            age=age,
        )

    def check(
        self, username: Optional[str], telegram_user_id: Optional[str]
    ) -> PolicyCheck:
        """Return the atomic admission answer for one person right now."""
        if not self.settings.enabled:
            return POLICY_OFF_CHECK
        now = self._clock()
        with self._lock:
            if not self.settings.valid:
                state = POLICY_STATE_INVALID
                age = None
                reason = self.settings.error or _POLICY_REASONS["invalid"]
                return PolicyCheck(
                    enabled=True,
                    allowed=False,
                    excluded=False,
                    state=state,
                    reason=reason,
                    age=age,
                )
            age = self._age_locked(now)
            state = self._state_locked(age)
            self._maybe_log_expired(state, age)
            document = self._document
            if document is None:
                reason = _POLICY_REASONS["cold"]
                if self._last_error:
                    reason = f"{reason} ({self._last_error})"
                return PolicyCheck(
                    enabled=True,
                    allowed=False,
                    excluded=False,
                    state=state,
                    reason=reason,
                    age=age,
                )
            decision = document.evaluate(username, telegram_user_id)
            expired = state == POLICY_STATE_EXPIRED
            allowed = decision.allowed and not expired
            if decision.allowed and expired:
                reason = _POLICY_REASONS["expired"]
            else:
                reason = decision.reason
            return PolicyCheck(
                enabled=True,
                allowed=allowed,
                excluded=not decision.allowed,
                state=state,
                reason=reason,
                age=age,
            )


def _logger():
    import logging

    return logging.getLogger(__name__)
