"""Settings and pure timing rules for the opt-in planned Windows reboot.

Only the long-running Windows Automator uses this module at runtime. It reads
its five settings once, then answers pure questions: is the maintenance window
open now, is Windows uptime due, and does the effective Schedule allow a reboot
at this moment? Nothing here reads a clock, a process table, or the Windows
restart program; the caller supplies the moment and integrates the handoff.
"""

from __future__ import annotations

import datetime
import logging
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Dict, Iterable, List, Mapping, Optional, Tuple

from .schedule import Schedule

logger = logging.getLogger(__name__)

DEFAULT_AFTER_DAYS = 1.0
DEFAULT_WINDOW_START = datetime.time(5, 0)
WINDOW_LENGTH_MINUTES = 30
SECOND_WINDOW_OFFSET_MINUTES = 12 * 60
SECONDS_PER_DAY = 24 * 60 * 60

_DECIMAL_DAYS_RE = re.compile(r"^(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)$")
_WINDOW_RE = re.compile(r"^([01][0-9]|2[0-3]):([0-5][0-9])$")

_VALID_TRUE_WORDS = ("true", "1", "yes", "on")
_VALID_FALSE_WORDS = ("false", "0", "no", "off")


@dataclass(frozen=True)
class RebootSettings:
    """The settings read once for one Automator run."""

    enabled: bool
    after_days: float = DEFAULT_AFTER_DAYS
    window_start: datetime.time = DEFAULT_WINDOW_START
    allow_during_allowed_period: bool = False
    force_hung_workers: bool = True
    requested_enabled: bool = False
    invalid_reason: str = ""


@dataclass(frozen=True)
class MaintenanceWindow:
    """One fixed 30-minute maintenance window in local wall-clock minutes."""

    start_minute: int = 0
    length_minutes: int = WINDOW_LENGTH_MINUTES

    def contains(self, moment: datetime.datetime) -> bool:
        seconds = (
            moment.hour * 3600
            + moment.minute * 60
            + moment.second
            + moment.microsecond / 1_000_000.0
        )
        start = self.start_minute * 60.0
        end = start + self.length_minutes * 60.0
        day = SECONDS_PER_DAY
        if end <= day:
            return start <= seconds < end
        return seconds >= start or seconds < (end - day)

    def describe(self) -> str:
        start_total = self.start_minute
        end_total = start_total + self.length_minutes
        start_day, start = divmod(start_total % (24 * 60), 24 * 60)
        end_day, end = divmod(end_total, 24 * 60)
        start_h, start_m = divmod(start, 60)
        end_h, end_m = divmod(end, 60)
        if end_day > start_day:
            return f"{start_h:02d}:{start_m:02d}-{end_h:02d}:{end_m:02d} next day"
        return f"{start_h:02d}:{start_m:02d}-{end_h:02d}:{end_m:02d}"


def _parse_bool_word(value: object) -> Optional[bool]:
    if not isinstance(value, str):
        return None
    word = value.strip().lower()
    if word in _VALID_TRUE_WORDS:
        return True
    if word in _VALID_FALSE_WORDS:
        return False
    return None


def _parse_after_days(value: str) -> Tuple[Optional[float], str]:
    text = value.strip()
    if not _DECIMAL_DAYS_RE.fullmatch(text):
        return None, (
            "WINDOWS_REBOOT_AFTER_DAYS must be a decimal number of days "
            "written with a decimal point, from 0.5 to 365 inclusive"
        )
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None, (
            "WINDOWS_REBOOT_AFTER_DAYS must be a decimal number of days "
            "written with a decimal point, from 0.5 to 365 inclusive"
        )
    if number < Decimal("0.5") or number > Decimal("365"):
        return None, (
            "WINDOWS_REBOOT_AFTER_DAYS must be between 0.5 and 365 days "
            "inclusive"
        )
    return float(number), ""


def parse_after_days(value: str) -> Tuple[Optional[float], str]:
    return _parse_after_days(value)


def _parse_window_start(value: str) -> Tuple[Optional[datetime.time], str]:
    match = _WINDOW_RE.fullmatch(value.strip())
    if match is None:
        return None, (
            "WINDOWS_REBOOT_WINDOW_START must be a local 24-hour HH:MM time"
        )
    return datetime.time(int(match.group(1)), int(match.group(2))), ""


def parse_window_start(value: str) -> Tuple[Optional[datetime.time], str]:
    return _parse_window_start(value)


def load_reboot_settings(
    environ: Optional[Mapping[str, str]] = None,
    *,
    report_logger: Optional[logging.Logger] = None,
) -> RebootSettings:
    """Read the five reboot settings once, applying the spec's invalid rules."""
    env = environ if environ is not None else {}
    log = report_logger or logger
    invalid_parts: List[str] = []

    raw_enabled = env.get("WINDOWS_REBOOT_ENABLED")
    requested_enabled = False
    if raw_enabled is None:
        enabled = False
    else:
        parsed = _parse_bool_word(raw_enabled)
        if parsed is None:
            enabled = False
            invalid_parts.append(
                "WINDOWS_REBOOT_ENABLED is not a recognised on/off word"
            )
        else:
            enabled = parsed
            requested_enabled = parsed

    after_days = DEFAULT_AFTER_DAYS
    window_start = DEFAULT_WINDOW_START
    allow_during = False
    force_hung = True

    if enabled:
        raw_after = env.get("WINDOWS_REBOOT_AFTER_DAYS")
        if raw_after is not None:
            value, problem = _parse_after_days(raw_after)
            if problem:
                invalid_parts.append(problem)
            else:
                after_days = value
        raw_window = env.get("WINDOWS_REBOOT_WINDOW_START")
        if raw_window is not None:
            value, problem = _parse_window_start(raw_window)
            if problem:
                invalid_parts.append(problem)
            else:
                window_start = value
        for key, default, target in (
            ("WINDOWS_REBOOT_ALLOW_DURING_ALLOWED_PERIOD", False, "allow"),
            ("WINDOWS_REBOOT_FORCE_HUNG_WORKERS", True, "force"),
        ):
            raw = env.get(key)
            value = default
            if raw is not None:
                parsed = _parse_bool_word(raw)
                if parsed is None:
                    invalid_parts.append(
                        f"{key} is not a recognised on/off word"
                    )
                else:
                    value = parsed
            if target == "allow":
                allow_during = value
            else:
                force_hung = value
    else:
        # Off means the companion values are unused; they still populate the
        # fields with their defaults or valid values without ever warning or
        # disarming anything.
        raw_after = env.get("WINDOWS_REBOOT_AFTER_DAYS")
        if raw_after is not None:
            value, problem = _parse_after_days(raw_after)
            if not problem:
                after_days = value
        raw_window = env.get("WINDOWS_REBOOT_WINDOW_START")
        if raw_window is not None:
            value, problem = _parse_window_start(raw_window)
            if not problem:
                window_start = value
        raw_allow = env.get("WINDOWS_REBOOT_ALLOW_DURING_ALLOWED_PERIOD")
        if raw_allow is not None:
            parsed = _parse_bool_word(raw_allow)
            if parsed is not None:
                allow_during = parsed
        raw_force = env.get("WINDOWS_REBOOT_FORCE_HUNG_WORKERS")
        if raw_force is not None:
            parsed = _parse_bool_word(raw_force)
            if parsed is not None:
                force_hung = parsed

    invalid_reason = ""
    if invalid_parts:
        invalid_reason = "; ".join(invalid_parts)
        if enabled:
            log.warning(
                f"Planned Windows reboot is disarmed for this run: "
                f"{invalid_reason}. Ordinary work continues."
            )
            enabled = False
        elif raw_enabled is not None and not requested_enabled:
            # The invalid switch itself still reports why it stayed off.
            log.warning(
                f"Invalid WINDOWS_REBOOT_ENABLED value '{raw_enabled}': "
                "using false (off)."
            )

    return RebootSettings(
        enabled=enabled,
        after_days=after_days,
        window_start=window_start,
        allow_during_allowed_period=allow_during,
        force_hung_workers=force_hung,
        requested_enabled=requested_enabled,
        invalid_reason=invalid_reason,
    )


def maintenance_windows(settings: RebootSettings) -> List[MaintenanceWindow]:
    """Return the one window, or two for intervals under one full day."""
    start_minute = settings.window_start.hour * 60 + settings.window_start.minute
    windows = [MaintenanceWindow(start_minute)]
    if settings.after_days < 1:
        windows.append(
            MaintenanceWindow(
                (start_minute + SECOND_WINDOW_OFFSET_MINUTES) % (24 * 60)
            )
        )
    return windows


def windows_text(settings: RebootSettings) -> str:
    return ", ".join(window.describe() for window in maintenance_windows(settings))


def in_maintenance_window(
    moment: datetime.datetime, settings: RebootSettings
) -> bool:
    return any(
        window.contains(moment) for window in maintenance_windows(settings)
    )


def due_after_seconds(settings: RebootSettings) -> float:
    return settings.after_days * SECONDS_PER_DAY


def is_due(settings: RebootSettings, uptime_seconds: float) -> bool:
    return uptime_seconds >= due_after_seconds(settings)


def format_after_days(settings: RebootSettings) -> str:
    value = settings.after_days
    if value == int(value):
        return str(int(value))
    return f"{value:g}"


def schedule_decides(
    moment: datetime.datetime,
    schedule: Optional[Schedule],
    *,
    schedule_valid: bool,
    allow_during_allowed_period: bool,
) -> Tuple[bool, str]:
    """Return whether the effective Schedule permits a reboot right now.

    A missing Schedule is valid and always allowed; because it counts as an
    allowed period it requires the inside-period opt-in. A broken/unreadable
    Schedule always vetoes, even when ordinary work is using the last good one.
    """
    if not schedule_valid:
        return (
            False,
            "the current Schedule file is invalid or unreadable, so a reboot "
            "is not allowed",
        )
    if schedule is None:
        if allow_during_allowed_period:
            return True, ""
        return (
            False,
            "no Schedule file exists, which counts as always allowed; set "
            "WINDOWS_REBOOT_ALLOW_DURING_ALLOWED_PERIOD=true to permit a "
            "reboot then",
        )
    if schedule.is_allowed(moment):
        if allow_during_allowed_period:
            return True, ""
        return (
            False,
            "the clock is inside an Allowed Period; set "
            "WINDOWS_REBOOT_ALLOW_DURING_ALLOWED_PERIOD=true to permit a "
            "reboot then",
        )
    return True, ""
