"""Settings and Clean Names for the List Recorder.

The List Recorder is a separate program (see ADR-0005). It reads the same
``.env`` file as the automator, but only three values are shared with it: the
Clips folder, the Day Folder prefix, and the log level. Every other value here
has its own setting and its own default.

This module is pure: text in, values out. It never records, never opens a
socket, and never reads the clock. ``.env`` is loaded by the program before the
settings are built, not here.
"""
import datetime
import logging
import math
import ntpath
import os
import re
from dataclasses import dataclass, field
from typing import List, Mapping, Optional

from . import config
from .paths import PROJECT_ROOT
from .recording_policy import (
    DEFAULT_POLICY_GITHUB_API_VERSION,
    DEFAULT_POLICY_MAX_AGE_SECONDS,
    DEFAULT_POLICY_MAX_BYTES,
    DEFAULT_POLICY_REFRESH_SECONDS,
    DEFAULT_POLICY_SOURCE,
    DEFAULT_POLICY_TIMEOUT_SECONDS,
    POLICY_SOURCE_GITHUB,
    POLICY_SOURCE_INVALID,
    POLICY_SOURCE_LOCAL,
    POLICY_SOURCE_OFF,
    VALID_POLICY_SOURCES,
    PolicySettings,
    default_policy_cache_path,
)

logger = logging.getLogger(__name__)

DEFAULT_LIST_URL = "http://127.0.0.1:8479/"
DEFAULT_POLL_SECONDS = 5.0
DEFAULT_CLIP_SECONDS = 900
DEFAULT_RECONNECT_SECONDS = 5.0
DEFAULT_RETRY_LIMIT = 2
DEFAULT_RETRY_RESET_SECONDS = 120.0
DEFAULT_FFMPEG_PATH = "ffmpeg"
DEFAULT_DISK_WARN_GB = 10.0
DEFAULT_DISK_STOP_GB = 2.0
DEFAULT_LOG_LEVEL = "INFO"

# The log level names the automator already accepts; kept in step with config.
_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")

# A Clean Name longer than this is cut, so a Clip name stays readable.
NAME_MAX_LENGTH = 40

# A display name with nothing usable left becomes this.
FALLBACK_NAME = "user"

# The characters Windows refuses in a file name.
_FORBIDDEN_CHARACTERS = '\\/:*?"<>|'

# Names Windows keeps for its own devices; a file may not use them as is.
_DEVICE_NAMES = frozenset(
    ["CON", "PRN", "AUX", "NUL"]
    + [f"COM{number}" for number in range(1, 10)]
    + [f"LPT{number}" for number in range(1, 10)]
)

_SPACE_RUN = re.compile(r"[ \t]+")
_UNDERSCORE_RUN = re.compile(r"_+")
# Trailing separators (underscores and dots) make Windows unhappy.
_TRAILING_SEPARATORS = re.compile(r"[_.]+$")


@dataclass(frozen=True)
class StreamsSettings:
    """One value object holding everything the List Recorder is told."""

    list_url: str
    poll_seconds: float
    output_dir: str
    clip_seconds: int
    reconnect_seconds: float
    retry_limit: int
    retry_reset_seconds: float
    ffmpeg_path: str
    disk_warn_gb: float
    disk_stop_gb: float
    log_level: str
    # The Day Folder's lead, shared with the automator. Empty is a real answer:
    # the folder is then named by its date alone.
    folder_prefix: str = ""
    # True bypasses every free-space guard (recording stops and cleanup gates).
    ignore_disk_constraints: bool = False
    # Live List Recording policy settings, read once at startup; defaults off.
    policy: PolicySettings = field(default_factory=PolicySettings)


def load_streams_settings(env: Optional[Mapping[str, str]] = None) -> StreamsSettings:
    """Build the List Recorder's settings from *env*.

    *env* is a mapping of setting names to text. ``None`` means the process
    environment, which is what the program passes in; the tests pass a plain
    dictionary instead, so a real ``.env`` is never needed to exercise them.
    Every value that is missing, blank, or unusable falls back to its default
    with one warning naming the setting.
    """
    if env is None:
        env = os.environ

    disk_warn_gb = _read_float(env, "STREAMS_DISK_WARN_GB", DEFAULT_DISK_WARN_GB)
    disk_stop_gb = _read_float(env, "STREAMS_DISK_STOP_GB", DEFAULT_DISK_STOP_GB)
    if disk_stop_gb >= disk_warn_gb:
        logger.warning(
            f"STREAMS_DISK_STOP_GB ({disk_stop_gb}) is not below "
            f"STREAMS_DISK_WARN_GB ({disk_warn_gb}); using the defaults "
            f"{DEFAULT_DISK_WARN_GB:g} and {DEFAULT_DISK_STOP_GB:g}."
        )
        disk_warn_gb = DEFAULT_DISK_WARN_GB
        disk_stop_gb = DEFAULT_DISK_STOP_GB

    return StreamsSettings(
        list_url=_read_text(env, "STREAMS_URL", DEFAULT_LIST_URL),
        poll_seconds=_read_float(env, "STREAMS_POLL_SECONDS", DEFAULT_POLL_SECONDS),
        output_dir=_read_recordings_dir(env),
        clip_seconds=_read_int(env, "STREAMS_CLIP_SECONDS", DEFAULT_CLIP_SECONDS),
        reconnect_seconds=_read_float(
            env, "STREAMS_RECONNECT_SECONDS", DEFAULT_RECONNECT_SECONDS
        ),
        retry_limit=_read_int(env, "STREAMS_RETRY_LIMIT", DEFAULT_RETRY_LIMIT),
        retry_reset_seconds=_read_float(
            env, "STREAMS_RETRY_RESET_SECONDS", DEFAULT_RETRY_RESET_SECONDS
        ),
        ffmpeg_path=_read_text(env, "STREAMS_FFMPEG_PATH", DEFAULT_FFMPEG_PATH),
        disk_warn_gb=disk_warn_gb,
        disk_stop_gb=disk_stop_gb,
        log_level=_read_log_level(env),
        folder_prefix=_read_folder_prefix(env),
        ignore_disk_constraints=config.parse_bool(
            (_read(env, "IGNORE_DISK_CONSTRAINTS") or "").strip() or "false",
            False,
            "IGNORE_DISK_CONSTRAINTS",
        ),
        policy=load_policy_settings(env),
    )


def load_policy_settings(env: Optional[Mapping[str, str]] = None) -> PolicySettings:
    """Read the live List Recording policy settings once at startup.

    In off mode no other policy setting is read or validated.  In enabled
    modes every applicable invalid value holds new List Recordings and the
    warning names the setting to fix, never its value, path, token or any
    selector.
    """
    if env is None:
        env = os.environ

    raw_source = env.get("STREAMS_POLICY_SOURCE")
    if raw_source is None:
        source = POLICY_SOURCE_OFF
    else:
        source = str(raw_source).strip()
        if source not in VALID_POLICY_SOURCES:
            message = (
                "STREAMS_POLICY_SOURCE is invalid; accepted values are off, "
                "local, and github. New List Recordings are held."
            )
            logger.warning(message)
            return PolicySettings(
                source=POLICY_SOURCE_INVALID,
                valid=False,
                error=message,
            )
    if source == POLICY_SOURCE_OFF:
        return PolicySettings(source=POLICY_SOURCE_OFF)

    invalid_messages: List[str] = []

    def invalid(key: str, rule: str) -> None:
        message = (
            f"{key} {rule}. New List Recordings are held until this setting "
            "is corrected."
        )
        logger.warning(message)
        invalid_messages.append(message)

    refresh_seconds = _policy_float_setting(
        env, "STREAMS_POLICY_REFRESH_SECONDS", DEFAULT_POLICY_REFRESH_SECONDS,
        invalid,
        lambda value: value >= 1.0,
        "must be a finite number of seconds, at least 1",
    )
    timeout_seconds = _policy_float_setting(
        env, "STREAMS_POLICY_TIMEOUT_SECONDS", DEFAULT_POLICY_TIMEOUT_SECONDS,
        invalid,
        lambda value: value >= 1.0 and value <= refresh_seconds,
        "must be a finite number of seconds, at least 1 and no more than STREAMS_POLICY_REFRESH_SECONDS",
    )
    max_age_seconds = _policy_float_setting(
        env, "STREAMS_POLICY_MAX_AGE_SECONDS", DEFAULT_POLICY_MAX_AGE_SECONDS,
        invalid,
        lambda value: value >= refresh_seconds + timeout_seconds,
        "must be a finite number of seconds, at least STREAMS_POLICY_REFRESH_SECONDS plus STREAMS_POLICY_TIMEOUT_SECONDS",
    )
    max_bytes = _policy_max_bytes_setting(env, invalid)

    local_path = ""
    github_owner = ""
    github_repo = ""
    github_path = ""
    github_ref = ""
    github_token = ""
    github_api_version = DEFAULT_POLICY_GITHUB_API_VERSION
    cache_path = ""

    if source == POLICY_SOURCE_LOCAL:
        local_path = _policy_local_path(env, invalid)
    elif source == POLICY_SOURCE_GITHUB:
        github_owner = _policy_github_component(
            env, "STREAMS_POLICY_GITHUB_OWNER", invalid
        )
        github_repo = _policy_github_component(
            env, "STREAMS_POLICY_GITHUB_REPO", invalid
        )
        github_path = _policy_github_repo_path(env, invalid)
        raw_ref = _policy_required_text(env, "STREAMS_POLICY_GITHUB_REF", invalid)
        if raw_ref:
            github_ref = raw_ref
        github_token = _policy_github_token(env, invalid)
        github_api_version = _policy_api_version(env, invalid)
        cache_path = _policy_cache_path(env, invalid)

    return PolicySettings(
        source=source,
        valid=not invalid_messages,
        error=" ".join(invalid_messages),
        local_path=local_path,
        github_owner=github_owner,
        github_repo=github_repo,
        github_path=github_path,
        github_ref=github_ref,
        github_token=github_token,
        github_api_version=github_api_version,
        cache_path=cache_path,
        refresh_seconds=refresh_seconds,
        timeout_seconds=timeout_seconds,
        max_age_seconds=max_age_seconds,
        max_bytes=max_bytes,
    )


def _policy_float_setting(
    env: Mapping[str, str],
    key: str,
    default: float,
    invalid,
    check,
    rule: str,
) -> float:
    if key not in env:
        return default
    raw = str(env.get(key)).strip()
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = float("nan")
    if not math.isfinite(value) or not check(value):
        invalid(key, rule)
        return default
    return value


def _policy_max_bytes_setting(env: Mapping[str, str], invalid) -> int:
    key = "STREAMS_POLICY_MAX_BYTES"
    if key not in env:
        return DEFAULT_POLICY_MAX_BYTES
    raw = str(env.get(key)).strip()
    if not re.fullmatch(r"[0-9]+", raw or ""):
        invalid(key, "must be a whole number from 1 to 1048576")
        return DEFAULT_POLICY_MAX_BYTES
    value = int(raw)
    if value < 1 or value > 1048576:
        invalid(key, "must be a whole number from 1 to 1048576")
        return DEFAULT_POLICY_MAX_BYTES
    return value


def _policy_local_path(env: Mapping[str, str], invalid) -> str:
    key = "STREAMS_POLICY_LOCAL_PATH"
    raw = env.get(key)
    if raw is None or not str(raw).strip():
        invalid(key, "is required in local mode and must be an absolute file path outside the repository")
        return ""
    path = str(raw).strip()
    if not ntpath.isabs(path):
        invalid(key, "must be an absolute Windows file path outside the repository")
        return ""
    if path.endswith("\\") or path.endswith("/"):
        invalid(key, "must name a file, not a folder")
        return ""
    if os.path.isdir(path):
        invalid(key, "must name a file, not a folder")
        return ""
    if _path_is_within_repo(path):
        invalid(key, "must be outside the repository")
        return ""
    return path


def _path_is_within_repo(path: str) -> bool:
    try:
        candidate = ntpath.normcase(ntpath.abspath(path))
        roots = [PROJECT_ROOT]
        parent = os.path.dirname(PROJECT_ROOT)
        if os.path.basename(parent) == ".worktrees":
            roots.append(os.path.dirname(parent))
        for root in roots:
            repo = ntpath.normcase(ntpath.abspath(root))
            if candidate == repo:
                return True
            if not repo.endswith("\\"):
                repo = repo + "\\"
            if candidate.startswith(repo):
                return True
        return False
    except (TypeError, ValueError):
        return True


def _policy_required_text(env: Mapping[str, str], key: str, invalid) -> str:
    raw = env.get(key)
    if raw is None or not str(raw).strip():
        invalid(key, "is required in GitHub mode")
        return ""
    return str(raw).strip()


def _policy_github_component(env: Mapping[str, str], key: str, invalid) -> str:
    text = _policy_required_text(env, key, invalid)
    if not text:
        return ""
    if (
        text in (".", "..")
        or "/" in text
        or "\\" in text
        or any(character.isspace() or ord(character) < 32 for character in text)
    ):
        invalid(key, "must be one path component")
        return ""
    return text


def _policy_github_token(env: Mapping[str, str], invalid) -> str:
    key = "STREAMS_POLICY_GITHUB_TOKEN"
    raw = env.get(key)
    if raw is None or not str(raw).strip():
        invalid(key, "is required in GitHub mode")
        return ""
    token = str(raw).strip()
    if any(character.isspace() or ord(character) < 32 for character in token):
        invalid(key, "must be one token with no whitespace or control characters")
        return ""
    return token


def _policy_github_repo_path(env: Mapping[str, str], invalid) -> str:
    key = "STREAMS_POLICY_GITHUB_PATH"
    text = _policy_required_text(env, key, invalid)
    if not text:
        return ""
    if "\\" in text or "\x00" in text:
        invalid(key, "must be a repository-relative path using / with no empty, . or .. components")
        return ""
    if text.startswith("/") or text.endswith("/"):
        invalid(key, "must be a repository-relative path using / with no empty, . or .. components")
        return ""
    components = text.split("/")
    if any(part in ("", ".", "..") for part in components):
        invalid(key, "must be a repository-relative path using / with no empty, . or .. components")
        return ""
    if any(any(ord(character) < 32 for character in part) for part in components):
        invalid(key, "must be a repository-relative path using / with no empty, . or .. components")
        return ""
    return text


def _policy_api_version(env: Mapping[str, str], invalid) -> str:
    key = "STREAMS_POLICY_GITHUB_API_VERSION"
    if key not in env:
        return DEFAULT_POLICY_GITHUB_API_VERSION
    text = str(env.get(key)).strip()
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text or ""):
        invalid(key, "must be an ISO version date such as 2026-03-10")
        return DEFAULT_POLICY_GITHUB_API_VERSION
    try:
        parsed = datetime.date.fromisoformat(text)
    except ValueError:
        invalid(key, "must be an ISO version date such as 2026-03-10")
        return DEFAULT_POLICY_GITHUB_API_VERSION
    if parsed.year < 2000:
        invalid(key, "must be an ISO version date such as 2026-03-10")
        return DEFAULT_POLICY_GITHUB_API_VERSION
    return text


def _policy_cache_path(env: Mapping[str, str], invalid) -> str:
    key = "STREAMS_POLICY_CACHE_PATH"
    raw = env.get(key)
    if raw is None:
        return default_policy_cache_path(env)
    if not str(raw).strip():
        invalid(key, "must be an absolute private local file path")
        return ""
    path = str(raw).strip()
    if not ntpath.isabs(path) or path.endswith("\\") or path.endswith("/"):
        invalid(key, "must be an absolute private local file path")
        return ""
    if os.path.isdir(path):
        invalid(key, "must be a file, not a folder")
        return ""
    if _path_is_within_repo(path):
        invalid(key, "must be outside the repository")
        return ""
    return path


def clean_name(raw: str, taken: set[str]) -> str:
    """Return *raw* as a name Windows accepts as a file name.

    Spaces become underscores, characters Windows refuses are replaced, and
    the result is cut to :data:`NAME_MAX_LENGTH` characters. A name with
    nothing usable left becomes ``user``. A name Windows reserves for one of
    its devices gets a trailing underscore.

    *taken* holds the exact Clean Names already given out in this run or
    already claimed for the day; when *raw* would produce the same sanitized
    base as one of them, ``_2``, ``_3``, and so on are appended to the full
    base until it does not clash. A difference in letter case alone is not a
    sanitation clash: the returned name keeps the person's own written spelling
    and the caller tracks the exact name in *taken*.
    """
    text = raw.strip()
    text = _SPACE_RUN.sub("_", text)
    text = _replace_forbidden(text)
    text = _UNDERSCORE_RUN.sub("_", text)
    text = _TRAILING_SEPARATORS.sub("", text).lstrip("_")
    text = text[:NAME_MAX_LENGTH]
    # The cut can end on a separator; removing it here keeps a second cleaning
    # of an already clean name from changing anything.
    text = _TRAILING_SEPARATORS.sub("", text)

    if not text:
        text = FALLBACK_NAME

    name = _device_safe(text)
    number = 2
    while name in taken:
        name = f"{text}_{number}"
        number += 1
    return name


def _read_text(env: Mapping[str, str], key: str, default: str) -> str:
    """Return the text stored under *key*, or *default* when it is blank."""
    raw = _read(env, key)
    if raw is None:
        return default
    if not raw:
        logger.warning(f"Empty {key}. Using default '{default}'.")
        return default
    return config.parse_text(raw, default)


def _read_float(env: Mapping[str, str], key: str, default: float) -> float:
    """Return the positive number stored under *key*, or *default*."""
    raw = _read(env, key)
    if raw is None:
        return default
    try:
        number = float(raw)
    except ValueError:
        number = 0.0
    if not math.isfinite(number) or number <= 0:
        logger.warning(
            f"Invalid {key} '{raw}': must be a positive number. "
            f"Using default {default}."
        )
        return default
    return config.parse_float(raw, default)


def _read_int(env: Mapping[str, str], key: str, default: int) -> int:
    """Return the positive whole number stored under *key*, or *default*."""
    raw = _read(env, key)
    if raw is None:
        return default
    try:
        number = int(raw)
    except ValueError:
        number = 0
    if number <= 0:
        logger.warning(
            f"Invalid {key} '{raw}': must be a positive whole number. "
            f"Using default {default}."
        )
        return default
    return config.parse_int(raw, default)


def _read_log_level(env: Mapping[str, str]) -> str:
    """Return the LOG_LEVEL name, or INFO when it is not one of the four."""
    raw = _read(env, "LOG_LEVEL")
    if raw is None:
        return DEFAULT_LOG_LEVEL
    if raw.upper() not in _LOG_LEVELS:
        accepted = ", ".join(_LOG_LEVELS)
        logger.warning(
            f"Invalid LOG_LEVEL '{raw}': accepted values are {accepted}. "
            f"Using default {DEFAULT_LOG_LEVEL}."
        )
        return DEFAULT_LOG_LEVEL
    return config.parse_log_level(raw, DEFAULT_LOG_LEVEL)


def _read_recordings_dir(env: Mapping[str, str]) -> str:
    """Return the absolute Clips folder, shared with the automator."""
    raw = env.get("RECORDINGS_DIR")
    if raw is None:
        return config.DEFAULT_RECORDINGS_DIR
    return config.parse_recordings_dir(raw, config.DEFAULT_RECORDINGS_DIR)


def _read_folder_prefix(env: Mapping[str, str]) -> str:
    """Return the Day Folder prefix, shared with the automator.

    This is the one setting where a cleared line is a real answer rather than a
    mistake: empty means the Day Folder is named by its date alone, so nothing
    warns. It is read once at startup, like every other setting.
    """
    return config.parse_folder_prefix(env.get("FOLDER_PREFIX"))


def _read(env: Mapping[str, str], key: str) -> Optional[str]:
    """Return the text stored under *key* in *env*, trimmed, or None if absent."""
    raw = env.get(key)
    if raw is None:
        return None
    return str(raw).strip()


def _replace_forbidden(text: str) -> str:
    """Return *text* with every character Windows refuses replaced by '_'."""
    characters = []
    for character in text:
        code = ord(character)
        if character in _FORBIDDEN_CHARACTERS or code < 32 or code == 127:
            characters.append("_")
        else:
            characters.append(character)
    return "".join(characters)


def _device_safe(name: str) -> str:
    """Return *name* with a trailing underscore when Windows reserves it."""
    if name.upper() in _DEVICE_NAMES:
        return name + "_"
    return name
