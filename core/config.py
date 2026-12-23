import os
import logging
import ctypes
import datetime
from typing import Tuple, List, Optional

from .paths import PROJECT_ROOT

logger = logging.getLogger(__name__)

_VALID_ROTATIONS = (0, 90, 180, 270)

_VALID_RECORD_MODES = ("off", "long-living", "follow-schedule")

# How the shared raise helper treats the front: quietly, or pulling Telegram
# forward over whatever the person is doing. Quiet is the default because a
# mouse click lands on the topmost window and needs no front at all.
_VALID_RAISE_MODES = ("quiet", "force")

# What the Daily Cleanup does with a Clip holding nothing that was ever recorded:
# `drop` leaves it out of the day, `keep` rides it into the day as it always did.
EMPTY_CLIPS_DROP = "drop"
EMPTY_CLIPS_KEEP = "keep"
_VALID_EMPTY_CLIPS = (EMPTY_CLIPS_DROP, EMPTY_CLIPS_KEEP)

DEFAULT_EMPTY_CLIPS = EMPTY_CLIPS_DROP

# What the Daily Cleanup does with a thin day — a day keeping less than half of
# its recorded span: `keep-going` builds it from what was kept, and `refuse-thin`
# is the half-the-span rule every earlier release had.
THIN_DAYS_KEEP = "keep-going"
THIN_DAYS_REFUSE = "refuse-thin"
_VALID_THIN_DAYS = (THIN_DAYS_KEEP, THIN_DAYS_REFUSE)

DEFAULT_THIN_DAYS = THIN_DAYS_KEEP

# What the Daily Cleanup delivers for a day whose Clips hold no picture at all:
# `black` builds a black picture under the real sound, `sound-only` delivers a
# file with sound and no picture.
PICTURELESS_BLACK = "black"
PICTURELESS_SOUND_ONLY = "sound-only"
_VALID_PICTURELESS_DAY_FILE = (PICTURELESS_BLACK, PICTURELESS_SOUND_ONLY)

DEFAULT_PICTURELESS_DAY_FILE = PICTURELESS_BLACK

# What the Daily Cleanup does with a day file at the top of a Day Folder that the
# day note does not name: `adopt` proves it against the Clips still in the folder
# and records it, `park-and-rebuild` moves it aside as scratch and builds the day
# again from the Originals.
STRAY_DAY_FILE_ADOPT = "adopt"
STRAY_DAY_FILE_PARK = "park-and-rebuild"
_VALID_STRAY_DAY_FILE = (STRAY_DAY_FILE_ADOPT, STRAY_DAY_FILE_PARK)

DEFAULT_STRAY_DAY_FILE = STRAY_DAY_FILE_ADOPT

# What the Daily Cleanup does with the Clips a crash left in a Person Folder after
# the day note recorded the day file: `finish` proves them against that file and
# recycles them when they add up, `report-only` says they are left where they are.
LEFTOVER_ORIGINALS_FINISH = "finish"
LEFTOVER_ORIGINALS_REPORT = "report-only"
_VALID_LEFTOVER_ORIGINALS = (
    LEFTOVER_ORIGINALS_FINISH,
    LEFTOVER_ORIGINALS_REPORT,
)

DEFAULT_LEFTOVER_ORIGINALS = LEFTOVER_ORIGINALS_FINISH

# What the Daily Cleanup does with the Original Clips after a verified day is
# published: `move-to-recovery` moves each eligible Original to private
# recovery, and `keep` leaves every Original and Person Folder in place.
ORIGINALS_MOVE = "move-to-recovery"
ORIGINALS_KEEP = "keep"
ORIGINALS_CHOICES = (ORIGINALS_MOVE, ORIGINALS_KEEP)

# The Processing Gate selector: which rule answers when the Daily Cleanup may
# process. `count` begins only while fewer recordings than the threshold run;
# `schedule` holds inside an Allowed Period; `off` holds nothing (the force path).
CLEANUP_GATE_COUNT = "count"
CLEANUP_GATE_SCHEDULE = "schedule"
CLEANUP_GATE_OFF = "off"
_VALID_CLEANUP_GATE = (
    CLEANUP_GATE_COUNT,
    CLEANUP_GATE_SCHEDULE,
    CLEANUP_GATE_OFF,
)

DEFAULT_CLEANUP_GATE = CLEANUP_GATE_COUNT
# Provisional: the owed crash picture will ground this number (§8).
DEFAULT_CLEANUP_GATE_COUNT = 2
DEFAULT_CLEANUP_GATE_SETTLE_SECONDS = 30
DEFAULT_CLEANUP_GATE_POLL_SECONDS = 30

LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")

_VALID_TRUE_WORDS = ("true", "1", "yes", "on")

_VALID_FALSE_WORDS = ("false", "0", "no", "off")

_MIN_PORT = 1

_MAX_PORT = 65535

# Default Clips folder: the absolute path to "Recordings" next to the program.
# Computed once at load time so the default is unambiguous and never joined
# onto anything later.
DEFAULT_RECORDINGS_DIR = os.path.join(PROJECT_ROOT, "Recordings")

# Default OBS program: the usual install folder on this machine. A copy of the
# settings file on another computer points BROADCAST_OBS_PATH at its own copy.
DEFAULT_OBS_PATH = r"C:\Program Files\obs-studio\bin\64bit\obs64.exe"

# Default Telegram program: the usual per-user install on Windows. Built with
# expanduser so it names the current user's own copy.
DEFAULT_TELEGRAM_PATH = os.path.expanduser(
    os.path.join("~", "AppData", "Roaming", "Telegram Desktop", "Telegram.exe")
)

# Default title of the first Telegram window (the Primary Window). A build
# whose window carries another name, such as a community fork, sets
# PRIMARY_WINDOW_TITLE in the settings file.
DEFAULT_PRIMARY_WINDOW_TITLE = "Telegram"

# Default clock time at which the Daily Cleanup is handed the day that just
# ended, used under Long-living and when there is no Schedule file. 04:00 sits
# after an overnight range that ends at 02:00, leaving the last crossing range
# time to close and any still-growing file time to settle.
DEFAULT_CLEANUP_TIME = datetime.time(4, 0)


def clamp_rotation(value: int) -> int:
    """Return *value* if it is a valid rotation, otherwise 0."""
    return value if value in _VALID_ROTATIONS else 0


def parse_resolution(value: str, default: Tuple[int, int]) -> Tuple[int, int]:
    """Parse a resolution string like '1920x1080' into (width, height)."""
    try:
        parts = value.lower().split('x')
        if len(parts) != 2:
            raise ValueError("Invalid format")
        width, height = int(parts[0]), int(parts[1])
        if width <= 0 or height <= 0:
            raise ValueError("Non-positive value")
        return (width, height)
    except (ValueError, AttributeError) as e:
        logger.warning(f"Invalid resolution '{value}': {e}. Using default {default}.")
        return default


def parse_position(value: str, default: Tuple[int, int]) -> Tuple[int, int]:
    """Parse a position string like '10,20' into (x, y)."""
    try:
        parts = value.split(',')
        if len(parts) != 2:
            raise ValueError("Invalid format")
        x, y = int(parts[0]), int(parts[1])
        return (x, y)
    except (ValueError, AttributeError) as e:
        logger.warning(f"Invalid position '{value}': {e}. Using default {default}.")
        return default


def parse_click_points(value: str, default: List[Tuple[int, int]]) -> List[Tuple[int, int]]:
    """Parse a click points string like '44,240;207,119;755,113' into a list of tuples."""
    if not value or not value.strip():
        logger.warning("Empty click points. Using default.")
        return default
    try:
        points = []
        for point_str in value.split(';'):
            point_str = point_str.strip()
            if not point_str:
                continue
            parts = point_str.split(',')
            if len(parts) != 2:
                raise ValueError(f"Invalid point format: '{point_str}'")
            x, y = int(parts[0]), int(parts[1])
            points.append((x, y))
        if not points:
            raise ValueError("No valid points")
        return points
    except (ValueError, AttributeError) as e:
        logger.warning(f"Invalid click points '{value}': {e}. Using default.")
        return default


def parse_int(value: str, default: int, setting_name: Optional[str] = None) -> int:
    """Parse an integer string, returning default if invalid or non-positive.

    *setting_name*, when given, is the name of the setting being read and is
    named in the warning along with the accepted values; without it the
    warning keeps its original wording.
    """
    try:
        i = int(value)
        if i <= 0:
            raise ValueError("Non-positive value")
        return i
    except (ValueError, AttributeError) as e:
        if setting_name:
            logger.warning(
                f"Invalid {setting_name} value '{value}': {e}. Accepted values "
                f"are a whole number, 1 or up. Using default {default}."
            )
        else:
            logger.warning(f"Invalid integer '{value}': {e}. Using default {default}.")
        return default


def parse_count(
    value: str, default: int, setting_name: Optional[str] = None
) -> int:
    """Parse a whole number where zero is a real answer, else return default.

    Used by the gate settings whose zero has a meaning (the always-hold
    threshold and the immediate settling stretch). Negative numbers, words,
    fractions and blank values warn once naming the setting (when given), the
    bad value and the accepted values, then fall back to *default*.
    """
    label = f"{setting_name} value" if setting_name else "count value"
    try:
        number = int(value.strip())
        if number < 0:
            raise ValueError("Negative value")
        return number
    except (ValueError, AttributeError) as e:
        logger.warning(
            f"Invalid {label} '{value}': {e}. Accepted values are a whole "
            f"number, 0 or up. Using default {default}."
        )
        return default


def parse_float(value: str, default: float) -> float:
    """Parse a float string, returning default if invalid or non-positive."""
    try:
        f = float(value)
        if f <= 0:
            raise ValueError("Non-positive value")
        return f
    except (ValueError, AttributeError) as e:
        logger.warning(f"Invalid float '{value}': {e}. Using default {default}.")
        return default


def parse_clock_time(
    value: str, default: "datetime.time", setting_name: Optional[str] = None
) -> "datetime.time":
    """Parse a clock time written ``HH:MM``, returning default if invalid.

    This is a time of day on the machine's own clock, used for the moment the
    Daily Cleanup is handed a finished day. A missing, empty, or out-of-range
    value warns once naming the setting, the bad value, and the default it
    falls back to. *setting_name*, when given, is the name of the setting being
    read and is named in the warning.
    """
    label = f"{setting_name} value" if setting_name else "clock time"
    try:
        hours_text, minutes_text = value.strip().split(":")
        hours, minutes = int(hours_text), int(minutes_text)
        if not (0 <= hours <= 23 and 0 <= minutes <= 59):
            raise ValueError("time out of range")
        return datetime.time(hours, minutes)
    except (ValueError, AttributeError) as e:
        logger.warning(
            f"Invalid {label} '{value}': {e}. Using default "
            f"{default.strftime('%H:%M')}."
        )
        return default


def parse_record_mode(value: str, default: str = "off") -> str:
    """Parse a recording mode, returning default if it is not a known mode."""
    try:
        mode = value.strip().lower()
    except AttributeError as e:
        logger.warning(f"Invalid recording mode '{value}': {e}. Using default {default}.")
        return default
    if mode not in _VALID_RECORD_MODES:
        accepted = ", ".join(f"'{m}'" for m in _VALID_RECORD_MODES)
        logger.warning(
            f"Invalid recording mode '{value}': accepted values are {accepted}. "
            f"Using default {default}."
        )
        return default
    return mode


def _parse_choice(
    value: str, default: str, setting: str, accepted: Tuple[str, ...]
) -> str:
    """Return one of *accepted*, or *default* with one plain warning.

    Every switch that names one of a few answers is read the same way: trimmed,
    case-insensitive, and an unknown or empty word warns once naming the setting
    and the accepted words before falling back to *default*. One parser serves
    them all, so a new switch cannot invent its own reading.
    """
    try:
        answer = value.strip().lower()
    except AttributeError as e:
        logger.warning(
            f"Invalid {setting} '{value}': {e}. Using default {default}."
        )
        return default
    if answer not in accepted:
        words = ", ".join(f"'{m}'" for m in accepted)
        logger.warning(
            f"Invalid {setting} '{value}': accepted values are {words}. "
            f"Using default {default}."
        )
        return default
    return answer


def parse_empty_clips(value: str, default: str = DEFAULT_EMPTY_CLIPS) -> str:
    """Parse what the Daily Cleanup does with a Clip that holds nothing.

    ``drop`` (the live answer) leaves such a Clip out of the day file; ``keep``
    is the behaviour every earlier release had and rides it into the day as a
    unit.
    """
    return _parse_choice(
        value, default, "CLEANUP_EMPTY_CLIPS", _VALID_EMPTY_CLIPS
    )


def parse_thin_days(value: str, default: str = DEFAULT_THIN_DAYS) -> str:
    """Parse what the Daily Cleanup does with a day keeping less than half.

    ``keep-going`` (the live answer) builds the day from whatever was kept and
    says how much that is; ``refuse-thin`` is the half-the-span rule every
    earlier release had, and leaves such a day unwritten.
    """
    return _parse_choice(value, default, "CLEANUP_THIN_DAYS", _VALID_THIN_DAYS)


def parse_pictureless_day_file(
    value: str, default: str = DEFAULT_PICTURELESS_DAY_FILE
) -> str:
    """Parse what the Daily Cleanup delivers for a day with no picture at all.

    ``black`` (the live answer) builds a black picture under the real sound;
    ``sound-only`` delivers the day as a file with sound and no picture.
    """
    return _parse_choice(
        value,
        default,
        "CLEANUP_PICTURELESS_DAY_FILE",
        _VALID_PICTURELESS_DAY_FILE,
    )


def parse_stray_day_file(
    value: str, default: str = DEFAULT_STRAY_DAY_FILE
) -> str:
    """Parse what the Daily Cleanup does with a day file the note does not name.

    ``adopt`` (the live answer) proves such a file against the Clips still in the
    Person Folder and records it as the day; ``park-and-rebuild`` moves it aside
    as scratch and builds the day again from the Originals.
    """
    return _parse_choice(
        value, default, "CLEANUP_STRAY_DAY_FILE", _VALID_STRAY_DAY_FILE
    )


def parse_leftover_originals(
    value: str, default: str = DEFAULT_LEFTOVER_ORIGINALS
) -> str:
    """Parse what the Daily Cleanup does with Clips left after the record.

    ``finish`` (the live answer) proves them against the day file already at the
    top of the Day Folder and recycles them, with the emptied folder disposed of,
    when they add up to it; ``report-only`` is the behaviour every earlier release
    had and touches nothing.
    """
    return _parse_choice(
        value, default, "CLEANUP_LEFTOVER_ORIGINALS", _VALID_LEFTOVER_ORIGINALS
    )


def parse_raise_mode(value: str, default: str = "quiet") -> str:
    """Parse the raise mode, returning default if it is not a known mode.

    ``quiet`` clicks without ever asking for the front; ``force`` pulls the
    window over whatever the person is doing first. An unknown word warns once
    naming the bad value and the accepted words, then falls back to *default*.
    """
    try:
        mode = value.strip().lower()
    except AttributeError as e:
        logger.warning(f"Invalid raise mode '{value}': {e}. Using default {default}.")
        return default
    if mode not in _VALID_RAISE_MODES:
        accepted = ", ".join(f"'{m}'" for m in _VALID_RAISE_MODES)
        logger.warning(
            f"Invalid raise mode '{value}': accepted values are {accepted}. "
            f"Using default {default}."
        )
        return default
    return mode


def parse_text(value: str, default: str, setting_name: Optional[str] = None) -> str:
    """Trim *value*, returning default if it is empty after trimming.

    *setting_name*, when given, is the name of the setting being read and is
    named in the warning; without it the warning keeps its original wording.
    """
    text = value.strip()
    if not text:
        label = f"{setting_name} value" if setting_name else "value"
        logger.warning(f"Empty {label}. Using default '{default}'.")
        return default
    return text


def parse_telegram_path(value: Optional[str], default: str) -> str:
    """Return the Telegram program file named by the settings.

    An absent value (``None``) is a line nobody wrote: the usual per-user
    install is used silently. A line that is present but blank is an entry
    someone cleared, so it warns once naming ``TELEGRAM_PATH`` and the default
    it falls back to. The absence test happens here, before parsing, so an
    absent line never earns that warning.
    """
    if value is None:
        return default
    return parse_text(value, default, "TELEGRAM_PATH")


def parse_primary_window_title(value: Optional[str], default: str) -> str:
    """Return the title that identifies the first Telegram window.

    An absent value (``None``) is a line nobody wrote: the usual title is used
    silently. A line that is present but blank is an entry someone cleared, so
    it warns once naming ``PRIMARY_WINDOW_TITLE`` and the default it falls back
    to. A community fork whose window carries another name sets this line.
    """
    if value is None:
        return default
    return parse_text(value, default, "PRIMARY_WINDOW_TITLE")


def parse_folder_prefix(value: Optional[str]) -> str:
    """Return the Day Folder prefix, where empty is a real answer.

    Every other setting warns when a line someone cleared is empty, because an
    empty value there is a mistake. This one is different: a cleared line means
    "no prefix", so the Day Folder is named by its date alone. Nothing warns.
    An absent line (``None``) is the same answer as an empty one.
    """
    if value is None:
        return ""
    return value.strip()


def parse_log_level(value: str, default: str = "INFO") -> str:
    """Parse a logging level name, case-insensitively.

    Accepts ``DEBUG``, ``INFO``, ``WARNING``, and ``ERROR``. Anything else
    warns once naming the setting and falls back to *default*.
    """
    try:
        level = value.strip().upper()
    except AttributeError as e:
        logger.warning(f"Invalid log level '{value}': {e}. Using default {default}.")
        return default
    if level not in LOG_LEVELS:
        accepted = ", ".join(LOG_LEVELS)
        logger.warning(
            f"Invalid log level '{value}': accepted values are {accepted}. "
            f"Using default {default}."
        )
        return default
    return level


def parse_recordings_dir(value: str, default: str) -> str:
    """Return the Clips folder, which must be an absolute path.

    An absolute value — a drive path such as ``D:\\Clips`` or a UNC path such
    as ``\\\\server\\share\\clips`` — is kept exactly as given. A relative
    value, or one that is empty after trimming, warns once naming the setting
    and falls back to *default* (itself an absolute path).
    """
    try:
        folder = value.strip()
    except AttributeError:
        folder = ""
    if folder and os.path.isabs(folder):
        return folder
    logger.warning(
        f"RECORDINGS_DIR must be an absolute path (got '{value}'). "
        f"Using default '{default}'."
    )
    return default


def parse_bool(value: str, default: bool, setting_name: Optional[str] = None) -> bool:
    """Parse an on/off switch, returning default if the word is not known.

    Accepts ``true``/``false``, ``1``/``0``, ``yes``/``no``, and ``on``/``off``,
    case-insensitively and with surrounding spaces. Anything else warns once
    naming the bad value and the accepted words, then falls back to *default*.

    *setting_name*, when given, is the name of the setting being read and is
    named in the warning; without it the warning keeps its original wording.
    """
    label = f"{setting_name} value" if setting_name else "switch value"
    try:
        word = value.strip().lower()
    except AttributeError as e:
        logger.warning(f"Invalid {label} '{value}': {e}. Using default {default}.")
        return default
    if word in _VALID_TRUE_WORDS:
        return True
    if word in _VALID_FALSE_WORDS:
        return False
    accepted = ", ".join(f"'{w}'" for w in _VALID_TRUE_WORDS + _VALID_FALSE_WORDS)
    logger.warning(
        f"Invalid {label} '{value}': accepted values are {accepted}. "
        f"Using default {default}."
    )
    return default


def parse_port(value: str, default: int) -> int:
    """Parse a network port, returning default if it is not 1 to 65535.

    Accepts an integer from 1 to 65535 inclusive. Text, a number outside that
    range, or a missing value warns once naming the bad value and the default,
    then falls back to *default*.
    """
    try:
        port = int(value)
    except (ValueError, TypeError, AttributeError) as e:
        logger.warning(f"Invalid port '{value}': {e}. Using default {default}.")
        return default
    if port < _MIN_PORT or port > _MAX_PORT:
        logger.warning(
            f"Invalid port '{value}': must be between {_MIN_PORT} and "
            f"{_MAX_PORT}. Using default {default}."
        )
        return default
    return port


def get_scale_factor() -> float:
    """Read the current system DPI scale factor (1.0 = 96 DPI, 1.5 = 144 DPI, etc.).

    Uses GetDpiForSystem() which returns the raw DPI value; dividing by 96
    yields the standard scale factor (1.0, 1.25, 1.5, 2.0, ...).

    Returns 1.0 on failure with a logged warning.
    """
    try:
        user32 = ctypes.windll.user32
        dpi = user32.GetDpiForSystem()
        return dpi / 96.0
    except Exception as e:
        logger.warning(f"Failed to read DPI scale factor: {e}. Assuming 1.0.")
        return 1.0


def parse_maximized(value: str, default: Tuple[int, int]) -> Optional[Tuple[int, int]]:
    """Parse a window size string; returns None if 'maximized', else parses as resolution."""
    if value.strip().lower() == "maximized":
        return None
    return parse_resolution(value, default)





class Config:
    """Centralized configuration loaded from environment variables with parsing and defaults."""

    def __init__(self):
        self.telegram_path = parse_telegram_path(
            os.getenv("TELEGRAM_PATH"),
            DEFAULT_TELEGRAM_PATH,
        )
        self.primary_window_title = parse_primary_window_title(
            os.getenv("PRIMARY_WINDOW_TITLE"),
            DEFAULT_PRIMARY_WINDOW_TITLE,
        )
        self.second_window_title = os.getenv("SECOND_WINDOW_TITLE", "secondWindowTitle")
        self.screen_resolution = parse_resolution(
            os.getenv("SCREEN_RESOLUTION", "1920x1080"),
            (1920, 1080),
        )
        self.screen_rotation = clamp_rotation(
            parse_int(
                os.getenv("SCREEN_ROTATION", "0"),
                0,
            )
        )
        # The Screen Fix Switch: on by default, because on is what every
        # existing setup already does. An absent or blank line is the same
        # answer — on — and says nothing; an unknown word warns once naming the
        # setting and falls back to on. It is read here, once; editing the line
        # mid-run changes nothing until a restart. The two numbers above are
        # read and validated either way: they still describe the screen.
        self.screen_fix_enabled = parse_bool(
            (os.getenv("SCREEN_FIX_ENABLED") or "").strip() or "true",
            True,
            "SCREEN_FIX_ENABLED",
        )
        self.click_points = parse_click_points(
            os.getenv("CLICK_POINTS", "44,240;207,119;755,113"),
            [(44, 240), (207, 119), (755, 113)],
        )
        self.second_window_size = parse_maximized(
            os.getenv("SECOND_WINDOW_SIZE", "1280x1032"),
            (1280, 1032),
        )
        self.second_window_pos = parse_position(
            os.getenv("SECOND_WINDOW_POS", "0,0"),
            (0, 0),
        )
        self.kill_cooldown_seconds = parse_int(
            os.getenv("KILL_COOLDOWN_SECONDS", "60"),
            60,
        )
        self.second_window_retry_limit = parse_int(
            os.getenv("SECOND_WINDOW_RETRY_LIMIT", "3"),
            3,
        )
        self.click_retry_interval = parse_float(
            os.getenv("CLICK_RETRY_INTERVAL", "3.0"),
            3.0,
        )
        self.click_delay_seconds = parse_float(
            os.getenv("CLICK_DELAY_SECONDS", "0.5"),
            0.5,
        )
        self.log_level = parse_log_level(
            os.getenv("LOG_LEVEL", "INFO"),
            "INFO",
        )
        self.recording_mode = parse_record_mode(
            os.getenv("RECORD_MODE", "off"),
            "off",
        )
        self.window_raise_mode = parse_raise_mode(
            os.getenv("WINDOW_RAISE_MODE", "quiet"),
            "quiet",
        )
        self.record_stream_url = os.getenv("RECORD_STREAM_URL", "").strip()
        self.record_list_enabled = parse_bool(
            os.getenv("RECORD_LIST_ENABLED", "false"),
            False,
            "RECORD_LIST_ENABLED",
        )
        self.recordings_dir = parse_recordings_dir(
            os.getenv("RECORDINGS_DIR", DEFAULT_RECORDINGS_DIR),
            DEFAULT_RECORDINGS_DIR,
        )
        # The Day Folder's lead. Empty is a real answer here — it means the
        # folder is named by its date alone — so this one never warns.
        self.folder_prefix = parse_folder_prefix(os.getenv("FOLDER_PREFIX"))
        self.record_clip_seconds = parse_int(
            os.getenv("RECORD_CLIP_SECONDS", "7200"),
            7200,
        )
        self.record_reconnect_seconds = parse_float(
            os.getenv("RECORD_RECONNECT_SECONDS", "5"),
            5.0,
        )
        self.record_ffmpeg_path = parse_text(
            os.getenv("RECORD_FFMPEG_PATH", "ffmpeg"),
            "ffmpeg",
        )
        self.record_disk_warn_gb = parse_float(
            os.getenv("RECORD_DISK_WARN_GB", "10"),
            10.0,
        )
        self.record_disk_stop_gb = parse_float(
            os.getenv("RECORD_DISK_STOP_GB", "2"),
            2.0,
        )
        if self.record_disk_stop_gb >= self.record_disk_warn_gb:
            logger.warning(
                f"RECORD_DISK_STOP_GB ({self.record_disk_stop_gb}) is not below "
                f"RECORD_DISK_WARN_GB ({self.record_disk_warn_gb}); using the "
                f"defaults 10 and 2."
            )
            self.record_disk_warn_gb = 10.0
            self.record_disk_stop_gb = 2.0
        self.ignore_disk_constraints = parse_bool(
            (os.getenv("IGNORE_DISK_CONSTRAINTS") or "").strip() or "false",
            False,
            "IGNORE_DISK_CONSTRAINTS",
        )
        # The clock time at which the Daily Cleanup is handed the day that just
        # ended, under Long-living and with no Schedule file. Read once at
        # startup; editing it mid-run is not picked up.
        self.cleanup_time = parse_clock_time(
            os.getenv("CLEANUP_TIME", "04:00"),
            DEFAULT_CLEANUP_TIME,
            "CLEANUP_TIME",
        )
        # What the Daily Cleanup does with a Clip that holds nothing that was ever
        # recorded. Read once at startup, like the cleanup time.
        self.empty_clips = parse_empty_clips(
            os.getenv("CLEANUP_EMPTY_CLIPS", DEFAULT_EMPTY_CLIPS),
            DEFAULT_EMPTY_CLIPS,
        )
        # What the Daily Cleanup does with a day keeping less than half of its
        # recorded span. Read once at startup, like the other cleanup settings.
        self.thin_days = parse_thin_days(
            os.getenv("CLEANUP_THIN_DAYS", DEFAULT_THIN_DAYS),
            DEFAULT_THIN_DAYS,
        )
        # What the Daily Cleanup delivers for a day whose Clips hold no picture.
        # Read once at startup, like the other cleanup settings.
        self.pictureless_day_file = parse_pictureless_day_file(
            os.getenv(
                "CLEANUP_PICTURELESS_DAY_FILE", DEFAULT_PICTURELESS_DAY_FILE
            ),
            DEFAULT_PICTURELESS_DAY_FILE,
        )
        # What the Daily Cleanup does with a day file at the top of a Day Folder
        # that the day note does not name. Read once at startup, like the cleanup
        # time.
        self.stray_day_file = parse_stray_day_file(
            os.getenv("CLEANUP_STRAY_DAY_FILE", DEFAULT_STRAY_DAY_FILE),
            DEFAULT_STRAY_DAY_FILE,
        )
        # What the Daily Cleanup does with the Clips a crash left in a Person
        # Folder after the day note recorded the day file. Read once at startup.
        self.leftover_originals = parse_leftover_originals(
            os.getenv("CLEANUP_LEFTOVER_ORIGINALS", DEFAULT_LEFTOVER_ORIGINALS),
            DEFAULT_LEFTOVER_ORIGINALS,
        )
        # The Processing Gate's four settings. Read once at startup; the
        # automator reads none of them. An absent line takes the default
        # silently; a blank or invalid line warns once and falls back.
        gate_selector = os.getenv("CLEANUP_GATE")
        self.cleanup_gate = (
            DEFAULT_CLEANUP_GATE
            if gate_selector is None
            else _parse_choice(
                gate_selector,
                DEFAULT_CLEANUP_GATE,
                "CLEANUP_GATE",
                _VALID_CLEANUP_GATE,
            )
        )
        gate_count = os.getenv("CLEANUP_GATE_COUNT")
        self.cleanup_gate_count = (
            DEFAULT_CLEANUP_GATE_COUNT
            if gate_count is None
            else parse_count(
                gate_count, DEFAULT_CLEANUP_GATE_COUNT, "CLEANUP_GATE_COUNT"
            )
        )
        gate_settle = os.getenv("CLEANUP_GATE_SETTLE_SECONDS")
        self.cleanup_gate_settle_seconds = (
            DEFAULT_CLEANUP_GATE_SETTLE_SECONDS
            if gate_settle is None
            else parse_count(
                gate_settle,
                DEFAULT_CLEANUP_GATE_SETTLE_SECONDS,
                "CLEANUP_GATE_SETTLE_SECONDS",
            )
        )
        gate_poll = os.getenv("CLEANUP_GATE_POLL_SECONDS")
        self.cleanup_gate_poll_seconds = (
            DEFAULT_CLEANUP_GATE_POLL_SECONDS
            if gate_poll is None
            else parse_int(
                gate_poll,
                DEFAULT_CLEANUP_GATE_POLL_SECONDS,
                "CLEANUP_GATE_POLL_SECONDS",
            )
        )
        self.broadcast_enabled = parse_bool(
            os.getenv("BROADCAST_ENABLED", "false"),
            False,
        )
        self.broadcast_obs_host = parse_text(
            os.getenv("BROADCAST_OBS_HOST", "127.0.0.1"),
            "127.0.0.1",
        )
        self.broadcast_obs_port = parse_port(
            os.getenv("BROADCAST_OBS_PORT", "4455"),
            4455,
        )
        # The OBS password is optional: an empty value is accepted without a
        # warning, because OBS itself then refuses the connection.
        self.broadcast_obs_password = os.getenv("BROADCAST_OBS_PASSWORD", "").strip()
        self.broadcast_obs_path = parse_text(
            os.getenv("BROADCAST_OBS_PATH", DEFAULT_OBS_PATH),
            DEFAULT_OBS_PATH,
        )
        # Planned Windows reboot settings. Read once here; only the long-running
        # Windows Automator acts on them. The full settings object keeps the
        # raw requested switch and any invalid-companion reason so the
        # Automator can report why reboot was disarmed for the run.
        from .planned_reboot import load_reboot_settings

        self.windows_reboot_settings = load_reboot_settings(
            os.environ, report_logger=logger
        )
        self.windows_reboot_enabled = self.windows_reboot_settings.enabled
        self.windows_reboot_after_days = self.windows_reboot_settings.after_days
        self.windows_reboot_window_start = (
            self.windows_reboot_settings.window_start
        )
        self.windows_reboot_allow_during_allowed_period = (
            self.windows_reboot_settings.allow_during_allowed_period
        )
        self.windows_reboot_force_hung_workers = (
            self.windows_reboot_settings.force_hung_workers
        )
        self.windows_reboot_invalid_reason = (
            self.windows_reboot_settings.invalid_reason
        )
        self.scale_factor: float = get_scale_factor()

    def refresh_scale_factor(self) -> float:
        """Re-read the DPI scale factor and store it. Returns the new value."""
        self.scale_factor = get_scale_factor()
        return self.scale_factor

    def get_expected_resolution(self) -> Tuple[int, int]:
        """Return the display size expected by the OS, accounting for rotation.

        When rotation is 90 or 270 the width/height are swapped relative to
        the configured (portrait) values so that the comparison against the
        actual GetSystemMetrics values is correct.
        """
        width, height = self.screen_resolution
        if self.screen_rotation in (90, 270):
            return (height, width)
        return (width, height)
