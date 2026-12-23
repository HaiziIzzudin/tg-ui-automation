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

import datetime
import email.utils
import json
import math
import os
import re
import socket
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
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

GITHUB_API_ORIGIN = "https://api.github.com"
GITHUB_ACCEPT = "application/vnd.github.raw+json"
GITHUB_USER_AGENT = "tg-ui-automation-list-recorder"
_POLICY_CACHE_VERSION = 1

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
    retry_after: float = 0.0


def default_policy_cache_path(env=None) -> str:
    """Return the private default GitHub cache path for this account."""
    source = env if env is not None else os.environ
    local_app_data = (
        source.get("LOCALAPPDATA")
        or os.environ.get("LOCALAPPDATA")
        or os.path.join(os.path.expanduser("~"), "AppData", "Local")
    )
    return os.path.join(str(local_app_data), "tg-ui-automation", "stream-policy-cache.json")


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


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect so the bearer token is never sent elsewhere."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url, code, "redirects are not followed", headers, fp
        )


def _default_github_transport(url: str, headers: dict, timeout: float):
    """Issue one bare HTTPS GET with no redirects and no proxy forwarding."""
    request = urllib.request.Request(url, headers=headers, method="GET")
    opener = urllib.request.build_opener(
        _NoRedirectHandler(),
        urllib.request.ProxyHandler({}),
    )
    try:
        return opener.open(request, timeout=timeout)
    except urllib.error.HTTPError as error:
        # HTTPError is response-like (status, headers, read, close).
        return error


def _response_status(response) -> Optional[int]:
    for attribute in ("status", "code"):
        value = getattr(response, attribute, None)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    getcode = getattr(response, "getcode", None)
    if callable(getcode):
        try:
            value = getcode()
        except Exception:
            return None
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def _response_headers(response) -> dict:
    headers = getattr(response, "headers", None)
    if headers is None:
        getheaders = getattr(response, "getheaders", None)
        if callable(getheaders):
            try:
                headers = getheaders()
            except Exception:
                headers = None
    result = {}
    if headers is None:
        return result
    items = getattr(headers, "items", None)
    if callable(items):
        try:
            for name, value in items():
                result[str(name).lower()] = str(value)
            return result
        except Exception:
            return result
    if isinstance(headers, dict):
        for name, value in headers.items():
            result[str(name).lower()] = str(value)
    return result


def _close_response(response) -> None:
    close = getattr(response, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def _read_limited_body(response, max_bytes: int):
    reader = getattr(response, "read", None)
    if not callable(reader):
        return None, "invalid"
    try:
        data = reader(max_bytes + 1)
    except TypeError:
        try:
            data = reader()
        except Exception:
            return None, "invalid"
    except Exception:
        return None, "invalid"
    if isinstance(data, str):
        data = data.encode("utf-8")
    if not isinstance(data, (bytes, bytearray, memoryview)):
        return None, "invalid"
    data = bytes(data)
    if len(data) > max_bytes:
        return None, "too_large"
    return data, ""


def _safe_error_type(error: BaseException) -> str:
    name = type(error).__name__
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name or ""):
        return name
    return "error"


def _utc_from_wall(wall_clock: Callable[[], float]) -> datetime.datetime:
    value = wall_clock()
    if isinstance(value, datetime.datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=datetime.timezone.utc)
        return value.astimezone(datetime.timezone.utc)
    return datetime.datetime.fromtimestamp(
        float(value), tz=datetime.timezone.utc
    )


def _parse_utc_timestamp(value) -> datetime.datetime:
    if not isinstance(value, str) or not value or value.strip() != value:
        raise ValueError("timestamp is not text")
    text = value
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        raise ValueError("timestamp is not ISO 8601") from None
    if parsed.tzinfo is None:
        raise ValueError("timestamp has no UTC offset")
    if parsed.utcoffset() != datetime.timedelta(0):
        raise ValueError("timestamp is not UTC")
    return parsed.astimezone(datetime.timezone.utc)


def _format_utc_timestamp(value: datetime.datetime) -> str:
    return value.astimezone(datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"
    )


def _cache_pairs_without_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _safe_etag(value) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text or len(text) > 1024:
        return ""
    if any(ord(character) < 32 or ord(character) == 127 for character in text):
        return ""
    return text


class GitHubPolicySource:
    """Read one private policy file from GitHub with a validated private cache.

    The source is bounded: at most one request thread is in flight, the whole
    response is read under the configured deadline limit, redirects are never
    followed, and the bearer token stays only in the request header.  Errors,
    logs and cache entries never carry the token, response bodies or selector
    values.  The shared runtime owns cadence, ETag renewal, stale grace and
    admission decisions.
    """

    def __init__(
        self,
        policy_settings: PolicySettings,
        transport=None,
        clock: Optional[Callable[[], float]] = None,
        wall_clock: Optional[Callable[[], float]] = None,
    ):
        self.settings = policy_settings
        self._transport = transport or _default_github_transport
        self._clock = clock or (lambda: time.monotonic())
        self._wall_clock = wall_clock or (lambda: time.time())
        self._lock = threading.RLock()
        self._refresh_lock = threading.Lock()
        self._request_in_flight = False
        self._retry_not_before = 0.0
        self._snapshot_doc: Optional[PolicyDocument] = None
        self._snapshot_body = ""
        self._snapshot_etag = ""
        self._snapshot_source = None
        self._snapshot_confirmed_at: Optional[datetime.datetime] = None
        self._restore_slot = None
        self._startup_issue = ""
        self._cache_warning = ""
        if self.settings.valid and self.settings.source == POLICY_SOURCE_GITHUB:
            self._load_cache_on_start()

    # -- cache path / source identity ------------------------------------

    def _cache_path(self) -> str:
        return self.settings.cache_path or default_policy_cache_path()

    def _source_coordinates(self) -> dict:
        return {
            "owner": self.settings.github_owner,
            "repo": self.settings.github_repo,
            "path": self.settings.github_path,
            "ref": self.settings.github_ref,
            "api_version": self.settings.github_api_version,
        }

    def _source_matches(self, source) -> bool:
        expected = self._source_coordinates()
        if not isinstance(source, dict) or set(source.keys()) != set(expected.keys()):
            return False
        for key, value in expected.items():
            if source.get(key) != value:
                return False
        return True

    def _url(self) -> str:
        owner = urllib.parse.quote(self.settings.github_owner, safe="")
        repo = urllib.parse.quote(self.settings.github_repo, safe="")
        path = "/".join(
            urllib.parse.quote(part, safe="")
            for part in self.settings.github_path.split("/")
        )
        ref = urllib.parse.quote(self.settings.github_ref, safe="")
        return f"{GITHUB_API_ORIGIN}/repos/{owner}/{repo}/contents/{path}?ref={ref}"

    # -- startup restore -------------------------------------------------

    def take_restored_cache(self):
        with self._lock:
            slot = self._restore_slot
            self._restore_slot = None
            return slot

    def take_startup_issue(self) -> str:
        with self._lock:
            issue = self._startup_issue
            self._startup_issue = ""
            return issue

    def _load_cache_on_start(self) -> None:
        path = self._cache_path()
        read_limit = max(65536, int(self.settings.max_bytes) * 8 + 65536)
        try:
            with open(path, "rb") as handle:
                raw = handle.read(read_limit + 1)
        except FileNotFoundError:
            return
        except IsADirectoryError:
            self._startup_issue = "the cache path is not a file"
            return
        except OSError:
            self._startup_issue = "the cache file could not be read"
            return
        if len(raw) > read_limit:
            self._startup_issue = "the cache file is too large"
            return
        try:
            payload = json.loads(
                raw.decode("utf-8"),
                object_pairs_hook=_cache_pairs_without_duplicates,
                parse_constant=_reject_json_constant,
            )
        except (UnicodeDecodeError, ValueError, json.JSONDecodeError, RecursionError):
            self._startup_issue = "the cache is malformed"
            return
        expected_top = {"version", "source", "etag", "confirmed_at", "body"}
        if not isinstance(payload, dict) or set(payload.keys()) != expected_top:
            self._startup_issue = "the cache is malformed"
            return
        version = payload.get("version")
        if type(version) is not int or version != _POLICY_CACHE_VERSION:
            self._startup_issue = "the cache has an unsupported version"
            return
        source = payload.get("source")
        if not self._source_matches(source):
            self._startup_issue = "the cache belongs to a different source"
            return
        etag = payload.get("etag")
        if not isinstance(etag, str) or _safe_etag(etag) != etag:
            self._startup_issue = "the cache ETag is invalid"
            return
        try:
            confirmed_at = _parse_utc_timestamp(payload.get("confirmed_at"))
        except ValueError:
            self._startup_issue = "the cache confirmation time is invalid"
            return
        body_text = payload.get("body")
        if not isinstance(body_text, str):
            self._startup_issue = "the cache policy body is invalid"
            return
        body_bytes = body_text.encode("utf-8")
        try:
            document = parse_policy_document(body_bytes, self.settings.max_bytes)
        except PolicyDocumentError as error:
            self._startup_issue = f"the cache policy body is invalid ({error})"
            return
        now = _utc_from_wall(self._wall_clock)
        if confirmed_at > now:
            self._startup_issue = "the cache confirmation time is in the future"
            return
        age = (now - confirmed_at).total_seconds()
        if not math.isfinite(age) or age < 0:
            self._startup_issue = "the cache confirmation time is invalid"
            return
        if age >= float(self.settings.max_age_seconds):
            self._startup_issue = "the restored cache is expired"
            return
        with self._lock:
            self._snapshot_doc = document
            self._snapshot_body = body_text
            self._snapshot_etag = etag
            self._snapshot_source = dict(source)
            self._snapshot_confirmed_at = confirmed_at
            self._restore_slot = (
                document,
                age,
                "restored cache pending revalidation",
            )

    # -- cache write -----------------------------------------------------

    def _atomic_write_cache(
        self,
        document: PolicyDocument,
        body_text: str,
        etag: str,
        confirmed_at: datetime.datetime,
    ) -> None:
        payload = {
            "version": _POLICY_CACHE_VERSION,
            "source": self._source_coordinates(),
            "etag": etag,
            "confirmed_at": _format_utc_timestamp(confirmed_at),
            "body": body_text,
        }
        encoded = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        path = self._cache_path()
        directory = os.path.dirname(path) or "."
        os.makedirs(directory, exist_ok=True)
        file_descriptor, temporary = tempfile.mkstemp(
            prefix=".stream-policy-", suffix=".tmp", dir=directory
        )
        try:
            with os.fdopen(file_descriptor, "wb") as handle:
                handle.write(encoded)
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    pass
            os.replace(temporary, path)
        except BaseException:
            try:
                if os.path.exists(temporary):
                    os.remove(temporary)
            except OSError:
                pass
            raise

    def _write_cache_safely(
        self,
        document: PolicyDocument,
        body_text: str,
        etag: str,
        confirmed_at: datetime.datetime,
    ) -> None:
        try:
            self._atomic_write_cache(document, body_text, etag, confirmed_at)
        except Exception as error:
            reason = (
                "the GitHub policy cache could not be written "
                f"({_safe_error_type(error)})"
            )
            if self._cache_warning == reason:
                return
            self._cache_warning = reason
            _logger().warning(
                "Recording policy mode github: %s; the accepted policy is "
                "still used in memory.",
                reason,
            )
            return
        self._cache_warning = ""

    # -- retry delay parsing --------------------------------------------

    def _retry_delay(self, status: int, headers: dict) -> float:
        now = _utc_from_wall(self._wall_clock).timestamp()
        delay = 0.0
        retry_after = headers.get("retry-after", "").strip()
        if retry_after:
            seconds = None
            try:
                seconds = float(retry_after)
            except ValueError:
                try:
                    parsed = email.utils.parsedate_to_datetime(retry_after)
                    if parsed is not None:
                        if parsed.tzinfo is None:
                            parsed = parsed.replace(tzinfo=datetime.timezone.utc)
                        seconds = parsed.timestamp() - now
                except (TypeError, ValueError, OverflowError):
                    seconds = None
            if seconds is not None and math.isfinite(seconds) and seconds > 0:
                delay = max(delay, seconds)
        remaining = headers.get("x-ratelimit-remaining", "").strip()
        reset = headers.get("x-ratelimit-reset", "").strip()
        if reset and (remaining == "0" or status in (403, 429)):
            try:
                reset_time = float(reset)
            except ValueError:
                reset_time = None
            if reset_time is not None and math.isfinite(reset_time):
                reset_delay = reset_time - now
                if reset_delay > 0:
                    delay = max(delay, reset_delay)
        if not math.isfinite(delay) or delay < 0:
            return 0.0
        return delay

    def _is_rate_limited(self, status: int, headers: dict) -> bool:
        if status == 429:
            return True
        if status == 403:
            if headers.get("x-ratelimit-remaining", "").strip() == "0":
                return True
            if headers.get("retry-after", "").strip():
                return True
            if headers.get("x-ratelimit-reset", "").strip():
                return True
        return False

    def _set_retry_after(self, delay: float) -> None:
        if delay <= 0:
            return
        deadline = self._clock() + delay
        with self._lock:
            if deadline > self._retry_not_before:
                self._retry_not_before = deadline

    # -- bounded request -------------------------------------------------

    def _perform_request(
        self, url: str, headers: dict
    ) -> dict:
        response = None
        try:
            response = self._transport(url, headers, self.settings.timeout_seconds)
            status = _response_status(response)
            response_headers = _response_headers(response)
            if status == 200:
                body, error = _read_limited_body(
                    response, int(self.settings.max_bytes)
                )
                if error:
                    return {
                        "status": status,
                        "headers": response_headers,
                        "error": error,
                    }
                return {
                    "status": status,
                    "headers": response_headers,
                    "body": body,
                }
            return {"status": status, "headers": response_headers}
        except urllib.error.HTTPError as error:
            try:
                status_value = _response_status(error)
                header_values = _response_headers(error)
            finally:
                _close_response(error)
            return {"status": status_value, "headers": header_values}
        except Exception as error:
            return {
                "exception": _safe_error_type(error),
                "timeout": isinstance(error, (TimeoutError, socket.timeout)),
            }
        finally:
            if response is not None:
                _close_response(response)

    def _bounded_request(self, url: str, headers: dict) -> dict:
        holder = {}
        done = threading.Event()

        def worker():
            try:
                holder["raw"] = self._perform_request(url, headers)
            except BaseException as error:
                holder["raw"] = {
                    "exception": _safe_error_type(error),
                    "timeout": isinstance(error, (TimeoutError, socket.timeout)),
                }
            finally:
                with self._lock:
                    self._request_in_flight = False
                done.set()

        thread = threading.Thread(
            target=worker,
            name="recording-policy-github-request",
            daemon=True,
        )
        try:
            thread.start()
        except Exception as error:
            with self._lock:
                self._request_in_flight = False
            return {
                "exception": _safe_error_type(error),
                "timeout": False,
            }
        if not done.wait(float(self.settings.timeout_seconds)):
            return {"timeout": True}
        return holder.get(
            "raw", {"exception": "error", "timeout": False}
        )

    # -- refresh ---------------------------------------------------------

    def refresh(self) -> PolicyRefreshResult:
        with self._refresh_lock:
            return self._refresh_locked()

    def _refresh_locked(self) -> PolicyRefreshResult:
        if not self.settings.valid:
            return PolicyRefreshResult(
                False,
                reason=self.settings.error or "the GitHub policy settings are invalid",
            )
        if (
            not self.settings.github_owner
            or not self.settings.github_repo
            or not self.settings.github_path
            or not self.settings.github_ref
            or not self.settings.github_token
        ):
            return PolicyRefreshResult(
                False, reason="the GitHub policy settings are incomplete"
            )
        now_clock = self._clock()
        with self._lock:
            if self._retry_not_before > now_clock:
                remaining = self._retry_not_before - now_clock
                return PolicyRefreshResult(
                    False,
                    reason="waiting for the GitHub retry delay to pass",
                    retry_after=remaining,
                )
            if self._request_in_flight:
                return PolicyRefreshResult(
                    False,
                    reason="a GitHub policy request is already in flight",
                )
            coordinates = self._source_coordinates()
            headers = {
                "Accept": GITHUB_ACCEPT,
                "X-GitHub-Api-Version": self.settings.github_api_version,
                "Authorization": "Bearer " + self.settings.github_token,
                "User-Agent": GITHUB_USER_AGENT,
            }
            send_conditional = False
            if (
                self._snapshot_doc is not None
                and self._snapshot_etag
                and self._source_matches(self._snapshot_source)
                and self._snapshot_source == coordinates
            ):
                headers["If-None-Match"] = self._snapshot_etag
                send_conditional = True
            url = self._url()
            self._request_in_flight = True
        try:
            raw = self._bounded_request(url, headers)
        except Exception as error:
            with self._lock:
                self._request_in_flight = False
            return PolicyRefreshResult(
                False,
                reason=f"the GitHub policy request failed ({_safe_error_type(error)})",
            )
        if raw.get("timeout"):
            return PolicyRefreshResult(
                False, reason="the GitHub policy request timed out"
            )
        if "exception" in raw and raw.get("status") is None:
            return PolicyRefreshResult(
                False,
                reason=(
                    "the GitHub policy request failed "
                    f"({raw.get('exception') or 'error'})"
                ),
            )
        status = raw.get("status")
        if not isinstance(status, int) or isinstance(status, bool):
            return PolicyRefreshResult(
                False, reason="the GitHub policy response was invalid"
            )
        response_headers = raw.get("headers") or {}
        delay = self._retry_delay(status, response_headers)
        self._set_retry_after(delay)

        if status == 304:
            with self._lock:
                if (
                    not send_conditional
                    or self._snapshot_doc is None
                    or self._snapshot_body == ""
                    or not self._source_matches(self._snapshot_source)
                ):
                    return PolicyRefreshResult(
                        False,
                        reason=(
                            "GitHub returned not-modified without a matching "
                            "validated policy copy"
                        ),
                    )
                confirmed_at = _utc_from_wall(self._wall_clock)
                document = self._snapshot_doc
                body_text = self._snapshot_body
                etag = self._snapshot_etag
                self._snapshot_confirmed_at = confirmed_at
            self._write_cache_safely(document, body_text, etag, confirmed_at)
            return PolicyRefreshResult(
                True, not_modified=True, retry_after=delay
            )

        if 300 <= status < 400:
            return PolicyRefreshResult(
                False,
                reason="GitHub redirected the policy request; redirects are not followed",
            )
        if self._is_rate_limited(status, response_headers):
            return PolicyRefreshResult(
                False,
                reason="the GitHub API rate limit prevented the policy refresh",
                retry_after=delay,
            )
        if status == 200:
            if raw.get("error") == "too_large":
                return PolicyRefreshResult(
                    False,
                    reason="the policy document is too large",
                    retry_after=delay,
                )
            if raw.get("error"):
                return PolicyRefreshResult(
                    False,
                    reason="the GitHub response body could not be read",
                    retry_after=delay,
                )
            body = raw.get("body")
            if not isinstance(body, bytes):
                return PolicyRefreshResult(
                    False,
                    reason="the GitHub response had no body",
                    retry_after=delay,
                )
            if len(body) > int(self.settings.max_bytes):
                return PolicyRefreshResult(
                    False,
                    reason="the policy document is too large",
                    retry_after=delay,
                )
            try:
                document = parse_policy_document(
                    body, int(self.settings.max_bytes)
                )
            except PolicyDocumentError as error:
                return PolicyRefreshResult(
                    False, reason=str(error), retry_after=delay
                )
            try:
                body_text = body.decode("utf-8")
            except UnicodeDecodeError:
                return PolicyRefreshResult(
                    False,
                    reason="policy document is not valid UTF-8",
                    retry_after=delay,
                )
            etag = _safe_etag(response_headers.get("etag", ""))
            confirmed_at = _utc_from_wall(self._wall_clock)
            coordinates = self._source_coordinates()
            with self._lock:
                self._snapshot_doc = document
                self._snapshot_body = body_text
                self._snapshot_etag = etag
                self._snapshot_source = coordinates
                self._snapshot_confirmed_at = confirmed_at
            self._write_cache_safely(document, body_text, etag, confirmed_at)
            return PolicyRefreshResult(
                True, document=document, retry_after=delay
            )

        if status == 401:
            return PolicyRefreshResult(
                False,
                reason="GitHub rejected the policy request credentials (HTTP 401)",
                retry_after=delay,
            )
        if status == 403:
            return PolicyRefreshResult(
                False,
                reason="GitHub refused the policy request (HTTP 403)",
                retry_after=delay,
            )
        if status == 404:
            return PolicyRefreshResult(
                False,
                reason="the GitHub policy file was not found (HTTP 404)",
                retry_after=delay,
            )
        if 500 <= status < 600:
            return PolicyRefreshResult(
                False,
                reason=f"GitHub service error (HTTP {status})",
                retry_after=delay,
            )
        return PolicyRefreshResult(
            False,
            reason=f"GitHub returned HTTP {status}",
            retry_after=delay,
        )


class UnavailablePolicySource:
    """Placeholder source used when a mode has no implemented transport yet."""

    def __init__(self, reason: str):
        self._reason = reason

    def refresh(self) -> PolicyRefreshResult:
        return PolicyRefreshResult(False, reason=self._reason)


def build_policy_source(
    policy_settings: PolicySettings,
    transport=None,
    clock: Optional[Callable[[], float]] = None,
    wall_clock: Optional[Callable[[], float]] = None,
):
    """Build the policy source selected by *policy_settings*."""
    if policy_settings.source == POLICY_SOURCE_LOCAL:
        return LocalPolicySource(
            policy_settings.local_path, policy_settings.max_bytes
        )
    if policy_settings.source == POLICY_SOURCE_GITHUB:
        return GitHubPolicySource(
            policy_settings,
            transport=transport,
            clock=clock,
            wall_clock=wall_clock,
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
        self._restore_source_cache()

    def _restore_source_cache(self) -> None:
        source = self._source
        if (
            source is None
            or not self.settings.enabled
            or not self.settings.valid
        ):
            return
        slot = None
        issue = ""
        try:
            take_slot = getattr(source, "take_restored_cache", None)
            if callable(take_slot):
                slot = take_slot()
        except Exception:
            slot = None
        try:
            take_issue = getattr(source, "take_startup_issue", None)
            if callable(take_issue):
                issue = take_issue() or ""
        except Exception:
            issue = ""
        if slot:
            try:
                document, age, reason = slot
                self.restore_stale_document(document, age, reason)
            except Exception:
                pass
        if issue:
            logger = _logger()
            logger.warning(
                "Recording policy mode %s: GitHub policy cache was ignored "
                "(%s); new List Recordings are held until a valid policy is "
                "read.",
                self.settings.source,
                issue,
            )
            with self._lock:
                if self._document is None:
                    self._last_error = issue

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
            result = self._refresh_once(from_worker=True)
            elapsed = time.monotonic() - started
            retry_after = 0.0
            try:
                retry_after = float(getattr(result, "retry_after", 0.0) or 0.0)
            except (TypeError, ValueError):
                retry_after = 0.0
            if not math.isfinite(retry_after) or retry_after < 0:
                retry_after = 0.0
            delay = max(0.0, max(interval, retry_after) - elapsed)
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
