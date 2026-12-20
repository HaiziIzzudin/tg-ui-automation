"""Private JSON settings for the manual Daily Cleanup on Termux.

One optional file, ``~/.config/tg-ui-automation/cleanup.json``, using the
existing cleanup setting names and defaults. The Windows ``.env`` is never
read and environment variables never overlay these values. Unknown keys and
malformed values are bad input and are reported, never silently defaulted.
"""

import json
import math
import os
from dataclasses import dataclass
from typing import Any, Optional

from . import config, streams_config

SETTINGS_FOLDER = os.path.join(".config", "tg-ui-automation")
SETTINGS_FILE_NAME = "cleanup.json"
DEFAULT_STAGING_NAME = "tg-ui-automation-staging"

ORIGINALS_MOVE = "move-to-recovery"
ORIGINALS_KEEP = "keep"
ORIGINALS_CHOICES = (ORIGINALS_MOVE, ORIGINALS_KEEP)

_CHOICE_FIELDS = {
    "CLEANUP_EMPTY_CLIPS": (
        "empty_clips",
        config.DEFAULT_EMPTY_CLIPS,
        (config.EMPTY_CLIPS_DROP, config.EMPTY_CLIPS_KEEP),
    ),
    "CLEANUP_THIN_DAYS": (
        "thin_days",
        config.DEFAULT_THIN_DAYS,
        (config.THIN_DAYS_KEEP, config.THIN_DAYS_REFUSE),
    ),
    "CLEANUP_PICTURELESS_DAY_FILE": (
        "pictureless_day_file",
        config.DEFAULT_PICTURELESS_DAY_FILE,
        (config.PICTURELESS_BLACK, config.PICTURELESS_SOUND_ONLY),
    ),
    "CLEANUP_STRAY_DAY_FILE": (
        "stray_day_file",
        config.DEFAULT_STRAY_DAY_FILE,
        (config.STRAY_DAY_FILE_ADOPT, config.STRAY_DAY_FILE_PARK),
    ),
    "CLEANUP_LEFTOVER_ORIGINALS": (
        "leftover_originals",
        config.DEFAULT_LEFTOVER_ORIGINALS,
        (config.LEFTOVER_ORIGINALS_FINISH, config.LEFTOVER_ORIGINALS_REPORT),
    ),
    "CLEANUP_ORIGINALS": (
        "originals",
        ORIGINALS_MOVE,
        ORIGINALS_CHOICES,
    ),
}

KNOWN_KEYS = frozenset(
    {
        "LOG_LEVEL",
        "STREAMS_FFMPEG_PATH",
        "STREAMS_DISK_WARN_GB",
        "STREAMS_DISK_STOP_GB",
        "CLEANUP_STAGING_ROOT",
        "STREAMS_UNTRUNC_PATH",
        *_CHOICE_FIELDS.keys(),
    }
)


class SettingsError(ValueError):
    """The cleanup settings file is malformed or names something unsupported."""


@dataclass(frozen=True)
class CleanupSettings:
    log_level: str
    ffmpeg_path: str
    disk_warn_gb: float
    disk_stop_gb: float
    empty_clips: str
    thin_days: str
    pictureless_day_file: str
    stray_day_file: str
    leftover_originals: str
    staging_root: str
    originals: str
    untrunc_path: Optional[str] = None

    @property
    def disk_warn_bytes(self) -> int:
        return int(self.disk_warn_gb * 1024 ** 3)

    @property
    def disk_stop_bytes(self) -> int:
        return int(self.disk_stop_gb * 1024 ** 3)


def home_directory() -> str:
    """Return the current user's home folder without reading project settings."""
    return os.path.expanduser("~")


def default_settings_path(home: Optional[str] = None) -> str:
    """Return the one optional private settings file path."""
    base = home_directory() if home is None else home
    return os.path.join(base, SETTINGS_FOLDER, SETTINGS_FILE_NAME)


def _expand_home(value: str, home: str) -> str:
    if value == "~":
        return os.path.normpath(home)
    if value.startswith("~/") or value.startswith("~\\"):
        return os.path.normpath(os.path.join(home, value[2:]))
    return os.path.normpath(value)


def _bad(setting: str, value: Any, fix: str) -> SettingsError:
    shown = json.dumps(value, ensure_ascii=False)
    return SettingsError(
        f"The cleanup setting {setting} has an unusable value {shown}. {fix}"
    )


def _string_setting(data, key, default):
    if key not in data:
        return default
    value = data[key]
    if not isinstance(value, str) or not value.strip():
        raise _bad(key, value, "Use a non-empty text value.")
    return value.strip()


def _choice_setting(data, key, field, default, choices):
    if key not in data:
        return default
    value = data[key]
    if not isinstance(value, str):
        raise _bad(key, value, "Use one of: " + ", ".join(choices) + ".")
    answer = value.strip().lower()
    if answer not in choices:
        raise _bad(key, value, "Use one of: " + ", ".join(choices) + ".")
    return answer


def _number_setting(data, key, default):
    if key not in data:
        return float(default)
    value = data[key]
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise _bad(key, value, "Use a number greater than zero.")
    return float(value)


def _staging_root_setting(data, home):
    default = os.path.join(home, DEFAULT_STAGING_NAME)
    if "CLEANUP_STAGING_ROOT" not in data:
        return os.path.normpath(default)
    value = data["CLEANUP_STAGING_ROOT"]
    if not isinstance(value, str) or not value.strip():
        raise _bad(
            "CLEANUP_STAGING_ROOT",
            value,
            "Use an absolute private folder path or one starting with ~/.",
        )
    text = value.strip()
    if not (text.startswith("~/") or text.startswith("~\\") or text == "~" or os.path.isabs(text)):
        raise _bad(
            "CLEANUP_STAGING_ROOT",
            value,
            "Use an absolute private folder path or one starting with ~/.",
        )
    return _expand_home(text, home)


def _untrunc_setting(data):
    if "STREAMS_UNTRUNC_PATH" not in data:
        return None
    value = data["STREAMS_UNTRUNC_PATH"]
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or not os.path.isabs(value.strip()):
        raise _bad(
            "STREAMS_UNTRUNC_PATH",
            value,
            "Remove the key to keep index repair disabled, or give an "
            "absolute path to a native executable.",
        )
    return value.strip()


def _log_level_setting(data):
    if "LOG_LEVEL" not in data:
        return streams_config.DEFAULT_LOG_LEVEL
    value = data["LOG_LEVEL"]
    if not isinstance(value, str):
        raise _bad(
            "LOG_LEVEL", value, "Use one of: " + ", ".join(config.LOG_LEVELS) + "."
        )
    answer = value.strip().upper()
    if answer not in config.LOG_LEVELS:
        raise _bad(
            "LOG_LEVEL", value, "Use one of: " + ", ".join(config.LOG_LEVELS) + "."
        )
    return answer


def parse_cleanup_settings(data: Any, *, home: Optional[str] = None) -> CleanupSettings:
    """Validate one decoded JSON object into settings, or raise SettingsError."""
    if not isinstance(data, dict):
        raise SettingsError(
            "The cleanup settings file must hold one JSON object of setting "
            "names and values."
        )
    unknown = sorted(str(key) for key in data if key not in KNOWN_KEYS)
    if unknown:
        raise SettingsError(
            "The cleanup settings file has unknown setting(s): "
            + ", ".join(unknown)
            + ". Remove them or fix the names."
        )
    base_home = home_directory() if home is None else home
    choices = {}
    for key, (field, default, accepted) in _CHOICE_FIELDS.items():
        choices[field] = _choice_setting(data, key, field, default, accepted)
    warn = _number_setting(
        data, "STREAMS_DISK_WARN_GB", streams_config.DEFAULT_DISK_WARN_GB
    )
    stop = _number_setting(
        data, "STREAMS_DISK_STOP_GB", streams_config.DEFAULT_DISK_STOP_GB
    )
    if stop >= warn:
        raise SettingsError(
            "The cleanup setting STREAMS_DISK_STOP_GB must be lower than "
            "STREAMS_DISK_WARN_GB. Lower the stop level or raise the warn level."
        )
    return CleanupSettings(
        log_level=_log_level_setting(data),
        ffmpeg_path=_string_setting(
            data, "STREAMS_FFMPEG_PATH", streams_config.DEFAULT_FFMPEG_PATH
        ),
        disk_warn_gb=warn,
        disk_stop_gb=stop,
        staging_root=_staging_root_setting(data, base_home),
        untrunc_path=_untrunc_setting(data),
        **choices,
    )


def load_cleanup_settings(
    path: Optional[str] = None, *, home: Optional[str] = None
) -> CleanupSettings:
    """Read the optional private settings file, using defaults when absent."""
    base_home = home_directory() if home is None else home
    settings_path = default_settings_path(base_home) if path is None else path
    if not os.path.exists(settings_path):
        return parse_cleanup_settings({}, home=base_home)
    if not os.path.isfile(settings_path):
        raise SettingsError(
            f"The cleanup settings path '{settings_path}' is not a file. "
            "Give a folder that does not exist or one regular cleanup.json file."
        )
    try:
        with open(settings_path, "r", encoding="utf-8") as handle:
            text = handle.read()
    except (OSError, UnicodeError) as error:
        raise SettingsError(
            f"The cleanup settings file '{settings_path}' could not be read: {error}"
        ) from error
    try:
        data = json.loads(text) if text.strip() else {}
    except json.JSONDecodeError as error:
        raise SettingsError(
            f"The cleanup settings file '{settings_path}' is not valid JSON: {error}"
        ) from error
    return parse_cleanup_settings(data, home=base_home)
