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

import os
import re
import sys
import time
import contextlib
import datetime
import subprocess
import shutil
import logging
import signal
import threading
import pyautogui
import pygetwindow as gw
import psutil
import ctypes
import rotatescreen
from dotenv import load_dotenv
from dataclasses import dataclass
from core.config import Config
from core.schedule import SCHEDULE_FILENAME, ScheduleError, load_schedule
from core import recorder
from core.recorder import (
    Recorder,
    RecorderSettings,
    classify_free_space,
    ffmpeg_available,
)
from core.broadcaster import BroadcastSettings, Broadcaster, check_report
from core import cleanup_trigger
from core import clip_normalizer
from core import day_folders
from core import handoff
from core import planned_reboot
from core import terminal_color
from core import window_raise
from core.window_raise import (
    NOT_ON_SCREEN,
    ensure_point_uncovered,
    raise_window,
    undo_topmost,
)

# Load environment variables from .env file
load_dotenv()
clip_normalizer.refresh_video_settings()

# ==============================================================================
# CONFIGURATION
# ==============================================================================
# The first Telegram window is found by the title named by PRIMARY_WINDOW_TITLE
# (default "Telegram"); a community fork whose window carries another name sets
# that line. See :func:`primary_window_title`.

MONITOR_INTERVAL = 3.0      # Seconds to wait between process checks
LAUNCH_TIMEOUT = 7.0        # Seconds to wait for Telegram to launch
ACTION_DELAY = 0.5          # Seconds to wait between window actions (resize/activate).
                            # The pause after each click comes from CLICK_DELAY_SECONDS.

# The fixed working size of the Primary Window, in 100%-scale pixels. It is not
# a setting: the Click Targets are measured against exactly this size, so the
# automator puts the window back to it after every launch or tray restore.
TELEGRAM_SIZE = (800, 600)

# In a dry run, only this many clicks of the Click Sequence are performed for
# real; the rest (starting with the third click, the one that opens the Target
# Window) are skipped.
DRY_RUN_CLICKS = 2

# Initialize config from environment variables
config = Config()

# One owner for the raise mode: the settings object built here is where the
# window helper reads it from, instead of parsing the same line a second time.
# The helper falls back to its own read only when nothing installs one, which is
# how a bare import of that module still answers for itself.
window_raise.settings_reader = lambda: config.window_raise_mode

# ==============================================================================
# LOGGING SETUP
# ==============================================================================
# Set up logging to both console and a file in the same directory as the script.
log_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "telegram_monitor.log")

# Optional schedule file, one fixed name next to the app (same directory as
# the log file). Its absence means the schedule feature is off.
DEFAULT_SCHEDULE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), SCHEDULE_FILENAME
)

# Prepare the Windows console before binding it to the logging handlers below.
terminal_color.prepare_console()

# Ensure stdout/stderr support UTF-8 (emoji in window titles, etc.)
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def log_level_value() -> int:
    """Return the logging level named by ``LOG_LEVEL``, defaulting to INFO.

    ``LOG_LEVEL`` is already validated when the settings load (anything else
    warns and falls back to ``INFO``); this only turns the name into the
    number the logging setup needs.
    """
    return getattr(logging, config.log_level, logging.INFO)


_log_formatter = logging.Formatter(
    '%(asctime)s [%(levelname)s] %(message)s'
)
_file_handler = logging.FileHandler(log_file, encoding="utf-8")
_file_handler.setFormatter(_log_formatter)
_console_handler = terminal_color.make_console_handler(
    sys.stderr, _log_formatter
)
logging.basicConfig(
    level=log_level_value(),
    handlers=[_file_handler, _console_handler],
)
logger = logging.getLogger(__name__)

# ==============================================================================
# COMMAND LINE
# ==============================================================================

def dry_run_requested(argv) -> bool:
    """Return True when ``--dry-run`` appears on the command line.

    The argument list is passed in (not read from ``sys.argv``) so tests can
    exercise it without touching the real command line.
    """
    return "--dry-run" in argv

# ==============================================================================
# STARTUP SCHEDULE VALIDATION
# ==============================================================================

def validate_schedule_at_startup(path=DEFAULT_SCHEDULE_PATH):
    """Load the schedule file at launch, or refuse to start when it is broken.

    Three outcomes:

    * no file at *path* → return ``None`` and run as before (24/7),
    * a valid file → return the parsed :class:`Schedule`,
    * a broken or empty file → log the fault and raise ``SystemExit`` so a
      typo can never silently turn into 24/7 running.

    This is the one and only place the automator exits on its own (ADR-0002).
    It performs no window, process, resolution, or rotation work.
    """
    try:
        schedule = load_schedule(path)
    except ScheduleError as error:
        logger.error(f"Invalid schedule file '{path}': {error}")
        logger.error(
            "Refusing to start. Fix the schedule file, or remove it to run 24/7."
        )
        raise SystemExit(1)

    if schedule is None:
        logger.debug(f"No schedule file at '{path}'; schedule feature is off.")
    else:
        logger.info(f"Schedule loaded from '{path}'.")
    return schedule


def load_live_schedule(previous, path=DEFAULT_SCHEDULE_PATH):
    """Re-read the schedule file for this monitor cycle.

    Three outcomes, matching :func:`load_schedule` but safe to call while the
    automator is running:

    * no file at *path* → return ``None`` (feature off; a deleted file means
      running 24/7 again),
    * a valid file → return the parsed :class:`Schedule`,
    * a broken file → log the fault loudly and return *previous* (the last
      good schedule). The automator never exits here (ADR-0002).

    The file is read on every cycle so an edit takes effect within one cycle.
    """
    try:
        return load_schedule(path)
    except ScheduleError as error:
        logger.error(f"Invalid schedule file '{path}': {error}")
        logger.error("Keeping the last good schedule. Fix the file to apply the change.")
        return previous

# ==============================================================================
# THE TELEGRAM PROGRAM AND THE CLIPS FOLDER
# ==============================================================================
# The Telegram program file is resolved once, at launch, from the settings;
# everything that finds, launches, or kills Telegram keys on that one resolved
# path. One cheap file-exists test per cycle refuses all window work while the
# file is missing, and speaks about it only when the answer changes.

def telegram_program_path() -> str:
    """Return the Telegram program file named by the settings."""
    return config.telegram_path


def telegram_process_name() -> str:
    """Return the Telegram program's file name, taken from the resolved path."""
    return os.path.basename(telegram_program_path())


def telegram_program_present() -> bool:
    """Return True when the resolved Telegram program is an existing file."""
    return os.path.isfile(telegram_program_path())


def log_startup_locations() -> None:
    """Name the Telegram program and the Clips folder once, at launch.

    Two lines, in this order, right after the DPI line and immediately before
    the Recording Mode line, on a real run and a rehearsal alike. Neither line
    has quotes and neither ends with a full stop.
    """
    logger.info(f"Telegram program: {telegram_program_path()}")
    logger.info(
        f"Clips folder: {resolve_recordings_dir()} "
        f"(each Listed Person records into a folder of their own inside it)"
    )


# Whether the last cycle found the program missing, so the log speaks once at
# the loss and once at the return instead of every three seconds.
_telegram_program_missing = False


def check_telegram_program() -> bool:
    """Return True when window work may run this cycle.

    One cheap file-exists test against the resolved path, done after the
    schedule gate and the launch guard and before any process check or window
    work. While the file is not an existing file the answer is False and every
    window action is refused; the screen fix, broadcasting, recording, and the
    List Recorder never read this path and carry on.

    The log speaks on change only: one error when the file goes missing,
    silence while it stays missing, one line when it comes back, and the error
    again at a later loss.
    """
    global _telegram_program_missing

    path = telegram_program_path()
    if not telegram_program_present():
        if not _telegram_program_missing:
            logger.error(
                f"The Telegram program '{path}' (TELEGRAM_PATH) was not found; "
                f"no Telegram or window work until it is back. Recording and "
                f"broadcasting are unaffected."
            )
            _telegram_program_missing = True
        return False

    if _telegram_program_missing:
        logger.info(f"The Telegram program '{path}' is back; window work resumes.")
        _telegram_program_missing = False
    return True


# ==============================================================================
# DPI AWARENESS
# ==============================================================================

def set_dpi_awareness():
    """Make the process DPI-aware so Windows reports real pixels.

    Tries Per-Monitor-V2 first (Windows 10 1703+), then falls back to
    system-aware (older Windows). Logs the outcome.
    """
    try:
        # Per-Monitor V2 (Windows 10 1703+)
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        ctypes.windll.shcore.SetProcessDpiAwarenessContext(-4)
        logger.info("DPI awareness set to Per-Monitor-V2.")
    except Exception:
        try:
            # System-aware fallback (Windows 8.1+)
            # DPI_AWARENESS_PER_MONITOR_AWARE = 2
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
            logger.info("DPI awareness set to System-Aware (fallback).")
        except Exception as e:
            logger.warning(f"Could not set DPI awareness: {e}. Coordinates may be virtualized.")

# ==============================================================================
# CORE FUNCTIONS
# ==============================================================================

def primary_window_title() -> str:
    """Return the title that identifies the first Telegram window.

    The title comes from ``PRIMARY_WINDOW_TITLE`` (default ``Telegram``), so a
    community fork whose window carries another name is found like the usual
    one.
    """
    return config.primary_window_title


def _pick_window(windows, title):
    """Pick the window whose title matches exactly, or None.

    pygetwindow matches a title case-insensitively anywhere in the window's
    text, so "Telegram" also finds unrelated windows that merely mention it;
    the exact match is kept and everything else is dropped. When the settings
    give no usable title at all (only a broken settings object does that), the
    first window the search returned is kept, as before this helper existed.
    """
    if not isinstance(title, str) or not title.strip():
        return windows[0] if windows else None
    wanted = title.strip().casefold()
    for window in windows:
        window_title = getattr(window, "title", None)
        if isinstance(window_title, str) and window_title.strip().casefold() == wanted:
            return window
    return None


def find_primary_window():
    """Return the Primary Window that is on screen, or None.

    Only on-screen windows are seen here. A window minimized to the tray is
    hidden, so pygetwindow does not list it; :func:`ensure_primary_window`
    finds and shows that one.
    """
    title = primary_window_title()
    try:
        windows = gw.getWindowsWithTitle(title)
    except Exception as error:
        logger.debug(f"Could not list windows to find '{title}': {error}")
        return None
    return _pick_window(windows, title)


# Window-list values used to tell the real application window apart from the
# helper windows Telegram keeps around (tool windows and owned windows).
_GWL_EXSTYLE = -20
_WS_EX_TOOLWINDOW = 0x00000080
_GW_OWNER = 4


def find_hidden_primary_window():
    """Return the window handle of a hidden Primary Window, or None.

    Telegram and its forks can minimize to the tray, which hides the window
    instead of minimizing it, and pygetwindow lists visible windows only. So
    the Windows window list is read directly here, and the configured title is
    matched exactly, as in the visible search. Tool windows and owned windows
    are skipped: only a real application window can be the Primary Window.
    """
    title = primary_window_title()
    if not isinstance(title, str) or not title.strip():
        return None
    wanted = title.strip().casefold()

    user32 = ctypes.windll.user32
    matches = []

    def visit(hwnd, _parameter):
        if user32.IsWindowVisible(hwnd):
            return True
        if user32.GetWindow(hwnd, _GW_OWNER) or (
            user32.GetWindowLongW(hwnd, _GWL_EXSTYLE) & _WS_EX_TOOLWINDOW
        ):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buffer = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buffer, length + 1)
        if buffer.value.strip().casefold() == wanted:
            matches.append(hwnd)
        return True

    try:
        callback = ctypes.WINFUNCTYPE(
            ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p
        )(visit)
        user32.EnumWindows(callback, None)
    except Exception as error:
        logger.debug(f"Could not look for a hidden '{title}' window: {error}")
        return None

    return matches[0] if matches else None


def show_window_from_tray(hwnd) -> bool:
    """Show a window the tray hid; True when it is now on screen.

    The showing itself belongs to the shared helper: it brings a hidden window
    back without moving or resizing it, and the answer is the helper's own -
    on screen, or not. The old foreground fight is gone from here: a background
    program is not given the front, and asking a second time was no escape
    hatch. Only visibility is wanted too, so a force run pulls Telegram to the
    front once, in the click run, rather than once per raise site.
    """
    if not raise_window(hwnd, want_focus=False).visible:
        logger.error(NOT_ON_SCREEN)
        return False
    return True


def ensure_primary_window():
    """Return ``(window, brought_back)`` for the Primary Window.

    ``window`` is the live window object, or ``None`` when no window with the
    configured title exists at all — not even in the tray. ``brought_back`` is
    ``True`` when the window was minimized or hidden in the tray and had to be
    brought back first, so the caller knows to restore its fixed size.

    Never raises: a window that cannot be found or shown is reported as absent.
    """
    window = find_primary_window()
    if window is not None:
        if getattr(window, "isMinimized", False) is not True:
            return window, False
        try:
            window.restore()
        except Exception as error:
            logger.debug(f"Could not restore the minimized window: {error}")
            return window, False
        logger.info("The Telegram window was minimized; restored it.")
        time.sleep(ACTION_DELAY)
        return window, True

    hwnd = find_hidden_primary_window()
    if hwnd is None or not show_window_from_tray(hwnd):
        return None, False
    logger.info(
        "The Telegram window was hidden in the tray; brought it back on screen."
    )
    time.sleep(ACTION_DELAY)
    # The window has just been shown; give it a moment to be listed.
    for _ in range(3):
        window = find_primary_window()
        if window is not None:
            return window, True
        time.sleep(0.2)
    return None, True


def resize_primary_window(window) -> bool:
    """Put the Primary Window at its fixed working size, then keep it visible.

    The size comes from ``TELEGRAM_SIZE`` and is not a setting: the Click
    Targets are measured against exactly this window, so every launch and every
    return from the tray restores it. The caller passes a window that is
    already on screen — :func:`ensure_primary_window` guarantees that. The
    Scale Factor is read fresh here. May raise; the caller treats that as a
    failed step.

    The window is raised by the shared helper, which follows the raise mode
    (quiet by default, so no focus is asked for). A refused front is one plain
    note from the helper and the size is still set. Only a window that cannot be
    put on screen at all fails the step, and it fails after the size is set, as
    it did before.
    """
    config.refresh_scale_factor()
    scale = config.scale_factor
    real_w = int(TELEGRAM_SIZE[0] * scale)
    real_h = int(TELEGRAM_SIZE[1] * scale)
    logger.info(
        f"Resizing Telegram: configured {TELEGRAM_SIZE[0]}x{TELEGRAM_SIZE[1]} "
        f"@ scale {scale} -> real {real_w}x{real_h}..."
    )
    window.resizeTo(real_w, real_h)
    # Only visibility is wanted here: the front belongs to the click run, which
    # asks for it once. Asking here too would tap the force keys twice per run.
    visible = raise_window(window, want_focus=False).visible
    time.sleep(ACTION_DELAY)
    if not visible:
        logger.error(NOT_ON_SCREEN)
        return False
    return True


def is_telegram_running() -> bool:
    """Check if the Telegram process is currently running.

    The process name is the file name of the resolved program path, so a copy
    with another name is found, restarted, and killed like the usual one.
    """
    process_name = telegram_process_name()
    for proc in psutil.process_iter(['name']):
        try:
            if proc.info['name'] and proc.info['name'].lower() == process_name.lower():
                return True
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            pass
    return False

def kill_telegram():
    """Terminate the Telegram process."""
    process_name = telegram_process_name()
    logger.info(f"Attempting to terminate {process_name}...")
    for proc in psutil.process_iter(['name']):
        try:
            if proc.info['name'] and proc.info['name'].lower() == process_name.lower():
                proc.terminate()
                proc.wait(timeout=5)
                logger.info(f"{process_name} terminated.")
                return True
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            pass
        except psutil.TimeoutExpired:
            logger.warning(f"{process_name} did not terminate in time, killing...")
            try:
                proc.kill()
            except:
                pass
    return False

def launch_telegram() -> bool:
    """Launch Telegram and wait for the window to appear."""
    path = telegram_program_path()
    logger.info(f"Launching Telegram from: {path}")
    try:
        subprocess.Popen(path)
    except Exception as e:
        logger.error(f"Failed to launch Telegram: {e}")
        return False

    # Wait for the process and window to register. The window may come up
    # hidden in the tray on a fork that remembers its last state, so the search
    # pulls it back on screen too.
    start_time = time.time()
    while time.time() - start_time < LAUNCH_TIMEOUT:
        window, _came_back = ensure_primary_window()
        if window is not None:
            logger.info("Telegram window found.")
            time.sleep(ACTION_DELAY) # Give UI a moment to fully render
            return True
        time.sleep(0.5)
        
    logger.error(f"Timeout: Telegram window did not appear after {LAUNCH_TIMEOUT} seconds.")
    return False

def perform_telegram_actions(dry_run: bool = False) -> bool:
    """Bring the Primary Window up, give it its fixed size, then click.

    A window minimized to the tray is brought back on screen first, then sized
    to the fixed ``TELEGRAM_SIZE`` the Click Targets are measured against.

    In a dry run the click sequence is limited to its first clicks (see
    :func:`perform_click_sequence`); the resize itself still happens.
    """
    target_win, _came_back = ensure_primary_window()
    if not target_win:
        logger.error("Could not find Telegram window for actions.")
        return False
        
    try:
        # 1. Resize Telegram (scale-compensated, fixed size). A window nobody can
        # see is a real failure: the clicks would land beside it, so the sequence
        # is not even started. The resizer says the plain sentence itself.
        if not resize_primary_window(target_win):
            return False
        
        # 2. Perform Clicks
        return perform_click_sequence(dry_run=dry_run)
    
    except Exception as e:
        logger.error(f"Error during Telegram actions: {e}")
        return False

def perform_click_sequence(dry_run: bool = False) -> bool:
    """Perform the click sequence on the Telegram window without resizing.

    Click targets are in 100%-scale pixel coordinates (from .env).  They are
    multiplied by the current DPI scale factor so that at 150% scaling the
    real pixel position is 1.5× the configured offset, landing on the same
    UI elements as at 100%.  The scale factor is read fresh at the start of
    each run.

    In a dry run only the first ``DRY_RUN_CLICKS`` clicks are performed for
    real; the rest (starting with the third click, the one that opens the
    Target Window) are skipped and the stop is logged.  Nothing else about
    the run changes.

    The pause after each click before the next one comes from the
    ``CLICK_DELAY_SECONDS`` setting (half a second by default); the pauses
    around the window work keep the fixed ``ACTION_DELAY``.

    The window may have been minimized to the tray, which hides it; it is
    brought back on screen first so the clicks land inside it.

    Raising the window is quiet and optional: Windows refuses the front to a
    program the person is not looking at, and that refusal is normal, so it is
    the shared helper's plain note and never the end of the run. A click lands
    on whatever window is topmost under the cursor, so only two things stop it:
    the window cannot be found at all, or it is not on screen and cannot be
    shown.

    A physical click also lands on whatever window is on top at that pixel, so
    every target is guarded right before its click: the pixel must lie inside the
    window and have Telegram on top of it. A point another window covers is
    uncovered by putting Telegram above the rest - which needs no front - and
    asked about again. A target that stays covered, or whose check cannot be
    answered at all, is the third real failure. Whatever the run achieves with
    the stacking is undone on every way out, and only a lift this run made is put
    back, so a pinned Telegram keeps the person's own choice.
    """
    target_win, _came_back = ensure_primary_window()
    
    if not target_win:
        logger.error("Could not find Telegram window for click sequence.")
        return False
    
    if not config.click_points:
        logger.warning("No click points configured. Skipping click sequence.")
        return True
    
    try:
        # Read the scale factor fresh for this click run
        config.refresh_scale_factor()
        scale = config.scale_factor
        logger.info(f"Click Sequence Scale Factor: {scale}")
        
        if not raise_window(target_win).visible:
            # Hidden or minimized and the show attempt did not bring it back;
            # clicking into a window nobody can see would land on whatever is
            # under that pixel instead.
            logger.error(NOT_ON_SCREEN)
            return False
        time.sleep(ACTION_DELAY)
        
        win_x, win_y = target_win.topleft
        logger.info(f"Telegram Window position: ({win_x}, {win_y})")
        
        for idx, (offset_x, offset_y) in enumerate(config.click_points):
            if dry_run and idx >= DRY_RUN_CLICKS:
                logger.info(
                    f"Dry run: stopping before click {idx + 1}/{len(config.click_points)} "
                    f"— that click would open the second window."
                )
                break
            real_x = win_x + offset_x * scale
            real_y = win_y + offset_y * scale
            logger.info(
                f"Action {idx+1}/{len(config.click_points)}: "
                f"Click target ({offset_x}, {offset_y}) * scale {scale} -> "
                f"real pixel ({real_x}, {real_y})"
            )

            # The coverer can arrive mid-sequence - the third click opens the
            # second window - so each pixel is asked about on its own turn
            # rather than once up front.
            if not ensure_point_uncovered(target_win, real_x, real_y):
                logger.error(
                    "A click target is covered by another window and could not be uncovered."
                )
                return False

            pyautogui.moveTo(real_x, real_y, duration=0.2)
            pyautogui.click()
            time.sleep(config.click_delay_seconds)

        return True
    except Exception as e:
        # The retry/recovery around a failed step reads the plain sentence; the
        # library's own words are kept for whoever debugs this run.
        logger.debug(f"The click sequence stopped with: {e}")
        logger.error("The click sequence hit an unexpected problem.")
        return False
    finally:
        # Every way out of the sequence, success or failure: the stacking is put
        # back, so the second window is never trapped behind Telegram.
        undo_topmost(target_win)

def setup_second_window() -> bool:
    """Find, resize, and move the secondary target window.

    The configured size and position are 100%-scale pixels, so both are
    multiplied by the current Scale Factor first. The size is then clamped
    against the screen as Windows reports it at that moment - already in the
    shape it is really in, Rotation included - so the Target Window is never
    made larger than the screen in front of it. The clamp only ever shrinks a
    size and never touches the screen; it names both pairs in one warning when
    it changes anything.
    """
    logger.info(f"Searching for secondary window: '{config.second_window_title}'...")
    windows = gw.getWindowsWithTitle(config.second_window_title)
    
    if not windows:
        logger.error(f"Secondary window ('{config.second_window_title}') not found. Ensure title is correct.")
        return False
        
    try:
        target_win = windows[0] # Assume the first matching window
        
        if target_win.isMinimized:
            target_win.restore()
            
        # If config.second_window_size is None, maximize the window
        if config.second_window_size is None:
            logger.info(f"Maximizing '{config.second_window_title}'...")
            target_win.maximize()
        else:
            sf = config.refresh_scale_factor()
            # The screen as Windows reports it right now, already turned to the
            # shape it is really in. No setting decides this, so a sideways
            # Rotation is never turned a second time here.
            screen_w, screen_h = read_screen_size()
            req_w, req_h = config.second_window_size
            real_w = int(req_w * sf)
            real_h = int(req_h * sf)
            logger.info(
                f"Target size: configured {req_w}x{req_h} @ scale {sf} -> real {real_w}x{real_h}"
            )
            clamped_w = min(real_w, screen_w)
            clamped_h = min(real_h, screen_h)
            if clamped_w != real_w or clamped_h != real_h:
                logger.warning(
                    f"Target size {real_w}x{real_h} is larger than the screen "
                    f"{screen_w}x{screen_h}; using {clamped_w}x{clamped_h}."
                )

            req_x, req_y = config.second_window_pos
            real_x = int(req_x * sf)
            real_y = int(req_y * sf)
            logger.info(
                f"Target position: configured ({req_x}, {req_y}) @ scale {sf} -> real ({real_x}, {real_y})"
            )
            logger.info(f"Moving '{config.second_window_title}' to ({real_x}, {real_y})...")
            target_win.moveTo(real_x, real_y)
            time.sleep(ACTION_DELAY)

            logger.info(f"Resizing '{config.second_window_title}' to {clamped_w}x{clamped_h}...")
            target_win.resizeTo(clamped_w, clamped_h)
        time.sleep(ACTION_DELAY)
        
        return True
    except Exception as e:
        logger.error(f"Error adjusting secondary window: {e}")
        return False

# Settle waits and retry budget for each screen-fix move, in today's order of
# magnitude: about a second after a turn, about two after the size call.
SCREEN_FIX_SETTLE_TURN_SECONDS = 1
SCREEN_FIX_SETTLE_SIZE_SECONDS = 2
SCREEN_FIX_MAX_ATTEMPTS = 2


def _attempt_screen_move(action, verify, settle_seconds, description) -> bool:
    """Run one screen move with verify-and-retry; True once verified.

    At most two attempts. Each attempt runs ``action``, waits
    ``settle_seconds`` for the screen to settle, then calls ``verify``; a
    verification that returns True ends the move early. An exception from the
    action or from the verification only fails that attempt — it is logged
    and the next attempt runs. Never raises.
    """
    for attempt in range(1, SCREEN_FIX_MAX_ATTEMPTS + 1):
        try:
            action()
        except Exception as e:
            logger.debug(
                f"Attempt {attempt}/{SCREEN_FIX_MAX_ATTEMPTS} of "
                f"{description} failed: {e}"
            )

        time.sleep(settle_seconds)

        try:
            if verify():
                return True
        except Exception as e:
            logger.debug(
                f"Read-back after attempt {attempt}/{SCREEN_FIX_MAX_ATTEMPTS} "
                f"of {description} failed: {e}"
            )

    return False


# ---------------------------------------------------------------------------
# The size move's decision core: the list, the choice, the verdict, the call
# ---------------------------------------------------------------------------
# Four plain pieces, each with no cycle around it: the tool's printed mode list
# becomes rows, a row is chosen from the configured size, the tool's answer is
# judged by its words, and one call becomes an argument list. None of them
# raises; an unreadable list or an unrecognised answer is a value.

# The three verdicts on the size tool's answer. Only its words say success —
# it exits 0 whether it worked or not.
SCREEN_MODE_ACCEPTED = "accepted"
SCREEN_MODE_REFUSED = "refused"
SCREEN_MODE_UNREADABLE = "unreadable"

_SCREEN_MODE_ACCEPTED_PREFIX = "Switched Display Mode"
_SCREEN_MODE_REFUSALS = (
    "Couldn't find a matching Display Mode.",
    "Unable to set Display Mode",
)

# Console colour and other ANSI escape sequences, as the tool emits them. They
# are stripped before any matching, so colouring can never change a verdict.
_CONSOLE_ESCAPE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])"
)

# One printed mode row: "1920 x 1200, 165hz, 32bit", optionally followed by a
# rotation marker (", Rotate90") and the current-mode mark ("*"). Spacing is
# tolerant; anything that is not this shape is simply not a row.
_SCREEN_MODE_ROW = re.compile(
    r"(?P<width>\d+)\s*[x×]\s*(?P<height>\d+)"
    r"\s*,?\s*(?P<refresh_rate>\d+)\s*hz"
    r"\s*,?\s*(?P<bit_depth>\d+)\s*bit"
    r"(?P<rest>[^\n]*)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ScreenMode:
    """One display mode as the size tool printed it.

    ``rotated`` says the row carries a rotation marker (``Rotate90`` and
    friends), so it is not a horizontal mode; ``current`` says the tool marked
    it as the mode the display holds now.
    """

    width: int
    height: int
    refresh_rate: int
    bit_depth: int
    rotated: bool = False
    current: bool = False


def _strip_console_escapes(text) -> str:
    """Remove console colour and other escape sequences from ``text``."""
    return _CONSOLE_ESCAPE.sub("", text or "")


def parse_screen_modes(text):
    """Read the size tool's full printed mode list into ``ScreenMode`` rows.

    One row per printed mode; monitor headers, the marked rows the tool prints
    in other sections, and any other prose are skipped. Never raises: a list
    that carries no mode row at all returns an empty list.
    """
    modes = []
    for line in _strip_console_escapes(text).splitlines():
        match = _SCREEN_MODE_ROW.search(line)
        if match is None:
            continue
        rest = match.group("rest")
        modes.append(
            ScreenMode(
                width=int(match.group("width")),
                height=int(match.group("height")),
                refresh_rate=int(match.group("refresh_rate")),
                bit_depth=int(match.group("bit_depth")),
                rotated="rotate" in rest.casefold(),
                current="*" in rest,
            )
        )
    return modes


def choose_screen_mode(modes, width, height):
    """Pick the one mode the size move should ask for, or ``None``.

    Only rows with the configured width and height and no rotation marker take
    part. 32-bit rows win over other depths (the highest depth wins when no
    row is 32-bit), and among equals the highest refresh rate wins.
    """
    candidates = [
        mode
        for mode in modes
        if mode.width == width and mode.height == height and not mode.rotated
    ]
    if not candidates:
        return None

    deepest_pool = [mode for mode in candidates if mode.bit_depth == 32] or candidates
    best_depth = max(mode.bit_depth for mode in deepest_pool)
    deepest = [mode for mode in deepest_pool if mode.bit_depth == best_depth]
    best_rate = max(mode.refresh_rate for mode in deepest)
    return next(mode for mode in deepest if mode.refresh_rate == best_rate)


def judge_screen_mode_answer(text):
    """Judge the size tool's answer text as accepted, refused or unreadable.

    Escape sequences are stripped before matching. Accepted is a line starting
    ``Switched Display Mode``; refused is ``Couldn't find a matching Display
    Mode.`` or ``Unable to set Display Mode``; anything else — including empty
    output — is unreadable, which is a warning, never a success. Never raises.
    """
    plain = _strip_console_escapes(text)

    for line in plain.splitlines():
        if line.strip().startswith(_SCREEN_MODE_ACCEPTED_PREFIX):
            return SCREEN_MODE_ACCEPTED

    folded = plain.casefold().replace("\u2019", "'")
    for sentence in _SCREEN_MODE_REFUSALS:
        if sentence.casefold() in folded:
            return SCREEN_MODE_REFUSED

    return SCREEN_MODE_UNREADABLE


def _screen_mode_arguments(width, height, refresh_rate=None, bit_depth=None):
    """The size call's own arguments, without the program's path."""
    arguments = ["SET", "-w", str(width), "-h", str(height)]
    if refresh_rate is not None:
        arguments += ["-f", str(refresh_rate)]
    if bit_depth is not None:
        arguments += ["-b", str(bit_depth)]
    arguments.append("-noprompt")
    return arguments


def screen_mode_command(program, width, height, refresh_rate=None, bit_depth=None):
    """Build the argument list for one size call, without running anything.

    The program is called directly: ``SET -w <width> -h <height>``, then
    ``-f <rate>`` and ``-b <depth>`` when a mode has been chosen, then
    ``-noprompt``. Never an orientation flag.
    """
    return [program] + _screen_mode_arguments(
        width, height, refresh_rate, bit_depth
    )


def set_screen_size(width, height, refresh_rate=None, bit_depth=None):
    """Ask the bundled resolution tool for exactly one mode; return its words.

    The program is called directly — never through a shell — with the size
    call's own arguments: ``SET -w <width> -h <height>``, the chosen refresh
    rate and bit depth when they are known, and ``-noprompt``. Never an
    orientation flag: the tool's orientation option is broken upstream, and
    Rotation is handled separately through the rotation library.

    The tool's output is captured as text and its exit code read; the two come
    back together as ``(text, exit_code)``. The exit status is never enforced —
    the tool exits 0 whether it succeeded or failed, so only its words say
    which, and a non-zero code means the program itself crashed. Reading is the
    caller's business; this function never raises on a non-zero code.
    """
    exe_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools", "SetResolution.exe")
    completed = subprocess.run(
        screen_mode_command(exe_path, width, height, refresh_rate, bit_depth),
        capture_output=True,
        text=True,
    )
    return completed.stdout, completed.returncode


def read_screen_mode_list():
    """Return the bundled size tool's full mode list, exactly as it printed it.

    One read-only run of the same program the size call uses, called directly
    and never through a shell: the list itself is the answer. A failure to
    start the program raises, like the size call; the caller decides what to do
    with an empty or unreadable list.
    """
    exe_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools", "SetResolution.exe")
    completed = subprocess.run(
        [exe_path, "LIST", "-la"],
        capture_output=True,
        text=True,
    )
    return completed.stdout


def read_screen_size():
    """Return the OS-reported primary screen size as ``(width, height)``."""
    user32 = ctypes.windll.user32
    return (user32.GetSystemMetrics(0), user32.GetSystemMetrics(1))


# ---------------------------------------------------------------------------
# The size move — shared by the per-cycle fix and the restore on the way out
# ---------------------------------------------------------------------------
# The screen is verified at Rotation 0 before this is called. The size is read
# from Windows first: when it is already the configured pair, no tool runs at
# all and the refresh rate the panel holds is left exactly as it is — the
# configuration names no rate, and a size-only call would silently drop it.
# Otherwise the tool's own mode list decides the one mode asked for, the tool's
# own words are judged (never its exit code), and the Windows read-back decides
# whether the move is done. A failure gets exactly one more attempt through the
# same step, list read included. Nothing raises.

# The one operator line about a size the main display does not offer is a
# warning on its first appearance in a run and debug afterwards, so the log
# cannot fill. Reset per process is enough.
_screen_mode_missing_reported = False

# A monitor row as the tool's list prints it: the monitor's number, then its
# name, with a "*" on the selected one and "(Main)" on the primary.
_SCREEN_MONITOR_HEADER = re.compile(r"^\d+\s+\S")

# The name used when the tool's list carries no monitor row at all.
_SCREEN_DISPLAY_UNKNOWN = "the Windows main display"


def screen_monitor_names(text):
    """The display names the tool printed, one per attached display.

    Returns ``(name, is_the_one_named)`` pairs. A line that carries a mode is
    never a monitor, and anything that is not a monitor row is skipped, so
    headers, prose and rubbish simply contribute nothing.
    """
    monitors = []
    for line in _strip_console_escapes(text).splitlines():
        candidate = line.strip()
        if not candidate or _SCREEN_MODE_ROW.search(candidate) is not None:
            continue
        if _SCREEN_MONITOR_HEADER.match(candidate) is None:
            continue

        name = candidate.split(None, 1)[1]
        selected = "*" in name
        name = name.replace("(Main)", "").replace("*", "").strip()
        if re.search(r"[A-Za-z]{2,}", name) is None:
            continue      # a bare size line is not a monitor
        monitors.append((name, selected))
    return monitors


def describe_screen_display(text):
    """The main display's name and how many displays the tool listed.

    The size tool always talks to the Windows main display, which its list
    prints as the selected monitor. A list with no monitor row falls back to a
    plain name and one display, so a missing header can never raise.
    """
    monitors = screen_monitor_names(text)
    if not monitors:
        return _SCREEN_DISPLAY_UNKNOWN, 1
    for name, selected in monitors:
        if selected:
            return name, len(monitors)
    return monitors[0][0], len(monitors)


def screen_no_mode_line(width, height, display_name, display_count):
    """The one operator line about a size the main display does not offer.

    The advice about making another display the main one appears only when
    more than one display is attached: choosing between displays is
    multi-monitor support, and out of scope here.
    """
    displays = "display" if display_count == 1 else "displays"
    line = (
        f"No {width}x{height} mode on the Windows main display "
        f"({display_name}; {display_count} {displays} attached)."
    )
    if display_count > 1:
        line += (
            " The Screen Fix only ever changes the main display. If the screen"
            " meant here is not the main display, make it the main display in"
            " Windows settings."
        )
    return line


def _screen_display_label(display_name):
    """How a failure line names the display the tool talks to."""
    if display_name == _SCREEN_DISPLAY_UNKNOWN:
        return display_name
    return f"{display_name} (Main)"


def _asked_for(width, height, mode, display_label, rotation):
    """The one sentence every failed attempt ends with."""
    return (
        f"Asked for {width}x{height} at {mode.refresh_rate}hz, "
        f"{mode.bit_depth}bit on {display_label} with the screen at "
        f"Rotation {rotation} deg."
    )


def _offered_rates(modes, width, height):
    """The rates the list offers at one size, e.g. ``60hz and 165hz``."""
    rates = sorted({
        mode.refresh_rate
        for mode in modes
        if mode.width == width and mode.height == height and not mode.rotated
    })
    spoken = [f"{rate}hz" for rate in rates]
    if len(spoken) <= 1:
        return "".join(spoken)
    return ", ".join(spoken[:-1]) + " and " + spoken[-1]


def _answer_sentence(text):
    """The tool's own accepted sentence, its line breaks folded to spaces."""
    lines = [line.strip() for line in _strip_console_escapes(text).splitlines()]
    for index, line in enumerate(lines):
        if line.startswith(_SCREEN_MODE_ACCEPTED_PREFIX):
            parts = [line]
            for follower in lines[index + 1:]:
                if not follower or _SCREEN_MODE_ROW.search(follower) is None:
                    break
                parts.append(follower)
            return " ".join(parts)
    return None


def _answer_summary(text):
    """The first thing the tool said, for a warning that quotes it."""
    for line in _strip_console_escapes(text).splitlines():
        if line.strip():
            return line.strip()
    return None


def _answer_reported_refresh_rate(text, width, height):
    """The rate the tool's own sentence names for the chosen size, or None."""
    for mode in parse_screen_modes(text):
        if (mode.width, mode.height) == (width, height) and not mode.rotated:
            return mode.refresh_rate
    return None


def _log_size_tool_output(text):
    """Mirror every line of the tool's own output at debug level, in order."""
    for line in _strip_console_escapes(text).splitlines():
        if line.strip():
            logger.debug(f"Size tool: {line.rstrip()}")


def _report_missing_screen_mode(width, height, display_name, display_count):
    """Say once per run that the main display offers no mode at the size."""
    global _screen_mode_missing_reported

    line = screen_no_mode_line(width, height, display_name, display_count)
    if _screen_mode_missing_reported:
        logger.debug(line)
    else:
        logger.warning(line)
        _screen_mode_missing_reported = True


def _run_size_move(width, height, rotation, set_size, read_size, read_mode_list) -> bool:
    """Set the size while the screen is at Rotation 0; True when it is done.

    The size is read from Windows first. When it already equals ``width`` and
    ``height`` the tool is not run at all and the refresh rate is left exactly
    as it is — the move is done. Otherwise one mode is chosen from the tool's
    own list (32-bit rows at the size, then the highest rate), asked for once,
    judged by the tool's words, and confirmed by the Windows read-back.

    Any failure — a refusal, an unreadable answer, a non-zero exit code, a
    read-back that disagrees — gets exactly one more attempt through the same
    step, including a fresh list read whose answer is used. A list with no
    usable mode ends the move with one warning, and the caller's final turn
    still runs. A refresh rate other than the one asked for is reported once
    as a warning and never corrected: the move still counts as done and the
    retry is not spent. Nothing raises, whatever the stand-ins do.
    """
    try:
        current_size = read_size()
    except Exception as error:
        logger.warning(
            f"Could not read the screen size at Rotation {rotation} deg: "
            f"{error}. Nothing is set this cycle."
        )
        return False

    if current_size == (width, height):
        logger.debug(
            f"Size tool not run: the screen is already {width}x{height} at "
            f"Rotation {rotation} deg; its refresh rate is left as it is."
        )
        return True

    for _attempt in range(1, SCREEN_FIX_MAX_ATTEMPTS + 1):
        try:
            mode_list = read_mode_list()
        except Exception as error:
            logger.debug(f"Reading the size tool's mode list failed: {error}")
            mode_list = None

        modes = parse_screen_modes(mode_list)
        if not modes:
            logger.warning(
                "Size tool returned no usable mode list; the size is left as "
                "it is and the check repeats next cycle."
            )
            return False

        display_name, display_count = describe_screen_display(mode_list)
        display_label = _screen_display_label(display_name)
        logger.info(f"Size tool mode list: {len(modes)} modes on {display_label}.")

        chosen = choose_screen_mode(modes, width, height)
        if chosen is None:
            _report_missing_screen_mode(width, height, display_name, display_count)
            return False

        logger.info(
            f"Size tool: {width}x{height} is offered at "
            f"{_offered_rates(modes, width, height)}; asking for "
            f"{chosen.refresh_rate}hz, {chosen.bit_depth}bit."
        )
        asked = _asked_for(width, height, chosen, display_label, rotation)

        try:
            answer, exit_code = set_size(
                width, height, chosen.refresh_rate, chosen.bit_depth
            )
        except Exception as error:
            logger.warning(f"Size tool could not be run: {error}. {asked}")
            continue

        time.sleep(SCREEN_FIX_SETTLE_SIZE_SECONDS)
        _log_size_tool_output(answer)
        called = " ".join(
            _screen_mode_arguments(
                width, height, chosen.refresh_rate, chosen.bit_depth
            )
        )
        logger.debug(f"Size tool: exit code {exit_code}, called {called}.")

        verdict = judge_screen_mode_answer(answer)
        if verdict == SCREEN_MODE_REFUSED:
            logger.warning(f"Size tool refused: {_answer_summary(answer)} {asked}")
            continue
        if verdict != SCREEN_MODE_ACCEPTED:
            said = _answer_summary(answer) or "it said nothing"
            logger.warning(f"Size tool gave an unrecognised answer: {said} {asked}")
            continue
        if exit_code != 0:
            logger.warning(
                f"Size tool exited with code {exit_code} while saying it had "
                f"switched the mode; the attempt counts as failed. {asked}"
            )
            continue

        try:
            settled = read_size()
        except Exception as error:
            logger.warning(
                f"Could not read the screen size back: {error}. {asked}"
            )
            continue

        if settled != (width, height):
            logger.warning(
                f"Size tool said the mode was set, but Windows reports "
                f"{settled[0]}x{settled[1]}. {asked}"
            )
            continue

        logger.info(f"Size tool said: {_answer_sentence(answer)}")
        reported = _answer_reported_refresh_rate(answer, width, height)
        if reported is not None and reported != chosen.refresh_rate:
            logger.warning(
                f"Size tool reported {reported}hz after being asked for "
                f"{chosen.refresh_rate}hz."
            )
        return True

    logger.warning(
        f"Could not set the screen to {width}x{height} at Rotation "
        f"{rotation} deg after {SCREEN_FIX_MAX_ATTEMPTS} attempts; will "
        f"retry next cycle."
    )
    return False


def ensure_correct_screen(expected_size, expected_rotation, display, set_screen_size, read_screen_size, read_mode_list) -> None:
    """Check the primary screen's Rotation and size and fix them when off.

    The whole screen fix lives here. It reads the current Rotation and the
    current size; when both already match the configuration it returns at
    once without touching the screen (no flicker), logging at debug level
    only. When either is off it warns and runs three moves in this fixed
    order:

    1. turn the screen to Rotation 0 (always issued, even as a no-op),
    2. run the size move at Rotation 0 — which skips the size tool when the
       size is already right there, and otherwise asks for one mode the tool's
       own list offers, never an orientation flag,
    3. turn the screen to the configured Rotation (always issued).

    Every move gets at most two attempts; after each attempt the screen is
    read back and a match ends the move early. A failed first turn stops the
    fix for this cycle: the size is never set on a sideways screen, and the
    mode list is not even read. A failed size move still lets the final turn
    run, so the screen is never left sideways. Nothing raises out of this
    function — the process never exits.

    ``expected_size`` is the configured ``(width, height)`` exactly as
    written. It is compared with the OS-reported size with width and height
    swapped when ``expected_rotation`` is 90 or 270 (the OS reports the
    rotated size); the swap is comparison-only — the size is always *set*
    from the configured pair as written, at Rotation 0.

    The four inputs are passed in, never reached for:

    * ``display`` — the rotation display (reads the Rotation, turns it; can
      refuse a turn, can fail a read);
    * ``set_screen_size`` — the size tool (``(width, height, rate, depth)``);
    * ``read_screen_size`` — the Windows size reading (the live pair, and it
      can fail);
    * ``read_mode_list`` — the mode-list reader, answering one full run of the
      size tool's list as printed text.
    """
    expected_width, expected_height = expected_size

    # Read the current state. When the screen cannot be read, leave it alone.
    try:
        current_rotation = display.current_orientation
        current_width, current_height = read_screen_size()
    except Exception as e:
        logger.warning(
            f"Could not read the current screen state: {e}. "
            f"Skipping the screen check this cycle."
        )
        return

    # The OS reports the size rotated with the screen at 90 and 270, so the
    # expected size is swapped for comparison only.
    if expected_rotation in (90, 270):
        expected_screen_size = (expected_height, expected_width)
    else:
        expected_screen_size = (expected_width, expected_height)

    rotation_correct = current_rotation == expected_rotation
    size_matches = (current_width, current_height) == expected_screen_size

    if rotation_correct and size_matches:
        logger.debug(
            f"Screen is correct (rotation {current_rotation} deg, "
            f"size {current_width}x{current_height})."
        )
        return

    # Only one of the two is named, and the Rotation comes first: at a wrong
    # Rotation Windows reports the pair turned with the screen, which says nothing
    # about the size at Rotation 0 — and the size move reads the size again there,
    # so warning about the turned pair would be a warning about nothing.
    if not rotation_correct:
        logger.warning(
            f"Rotation mismatch: current {current_rotation} deg, "
            f"expected {expected_rotation} deg. Fixing..."
        )
    elif not size_matches:
        logger.warning(
            f"Resolution mismatch: current {current_width}x{current_height}, "
            f"expected {expected_screen_size[0]}x{expected_screen_size[1]} "
            f"(rotation {expected_rotation}). Fixing..."
        )

    # Move 1: turn to Rotation 0. Issued even when already there, so every fix
    # takes the same known-good path and the size is never set sideways.
    if _attempt_screen_move(
        lambda: display.rotate_to(0),
        lambda: display.current_orientation == 0,
        SCREEN_FIX_SETTLE_TURN_SECONDS,
        "turning the screen to Rotation 0",
    ):
        logger.info("Rotation corrected to 0 deg.")
    else:
        logger.warning(
            "Could not turn the screen to Rotation 0; skipping the screen "
            "fix this cycle. Will retry next cycle."
        )
        return

    # Move 2: the size move, at Rotation 0 only. It reads the size first, so
    # a Rotation-only correction runs no tool at all. A failure here still
    # lets the final turn run.
    _run_size_move(
        expected_width,
        expected_height,
        0,
        set_screen_size,
        read_screen_size,
        read_mode_list,
    )

    # Move 3: turn to the configured Rotation. A failure leaves the next cycle
    # to retry; nothing raises.
    if _attempt_screen_move(
        lambda: display.rotate_to(expected_rotation),
        lambda: display.current_orientation == expected_rotation,
        SCREEN_FIX_SETTLE_TURN_SECONDS,
        f"turning the screen to Rotation {expected_rotation}",
    ):
        logger.info(f"Rotation corrected to {expected_rotation} deg.")
    else:
        logger.warning(
            f"Rotation still not {expected_rotation} deg after "
            f"{SCREEN_FIX_MAX_ATTEMPTS} attempts; will retry next cycle."
        )


# ==============================================================================
# THE SCREEN ON THE WAY OUT
# ==============================================================================
# The automator enforces one Rotation and one Resolution on this screen, and the
# user's own screen settings are the ones they chose before starting it. So the
# screen is read once, at launch, before the screen fix can change anything, and
# put back on the way out (Ctrl+C, or a rehearsal finishing). With the Screen
# Fix Switch off none of that happens: one read-only startup reading says
# whether the screen already matches, and nothing is changed or put back.
# Nothing here ever raises: a screen that cannot be read or set is logged and
# left alone.

# The screen as it was at launch: ``(rotation, width, height)``, with the width
# and height exactly as the OS reported them at that Rotation. ``None`` until the
# one reading at startup, and it stays ``None`` when that reading fails.
_screen_at_launch = None


def log_screen_fix_startup() -> None:
    """Say which way the Screen Fix Switch points, once, at startup.

    One line takes the place of the old Launch Arrangement line: right after
    the Recording Mode line and before the Broadcast line, so a rehearsal reads
    the same switches as a real run. ``--check-obs`` exits before it.

    On: the line names ``SCREEN_RESOLUTION`` and ``SCREEN_ROTATION``, and the
    launch reading follows through :func:`remember_screen_state` — unchanged,
    so what the run found can be put back when it ends.

    Off: the line says the screen is left alone, and the one startup reading
    below says whether this screen already matches the settings. Nothing is
    remembered, so nothing is put back.
    """
    if config.screen_fix_enabled:
        width, height = config.screen_resolution
        logger.info(
            f"Screen Fix switch: on. The screen is enforced at {width}x{height} "
            f"with Rotation {config.screen_rotation} deg, and put back the way "
            f"it was found when this run ends."
        )
        remember_screen_state()
        return

    logger.info(
        "Screen Fix switch: off. The screen is left exactly as it is: nothing "
        "is adjusted, and nothing is put back when this run ends."
    )
    report_unmanaged_screen()


def report_unmanaged_screen(display=None, read_size=None) -> None:
    """Read the screen once and name a mismatch with the settings, or nothing.

    The only screen access an off run has: one read, at startup, compared with
    ``SCREEN_RESOLUTION`` and ``SCREEN_ROTATION`` exactly as the Screen Fix
    compares them — width and height swapped when the configured Rotation is 90
    or 270, because that is how Windows reports the rotated pair.

    A screen that already matches says nothing: its switch line was the whole
    report. A screen that differs gets one line naming both pairs, once per
    run. A reading that fails prints nothing at all — the spec's promise, so
    this branch is deliberately silent rather than a warning.
    """
    try:
        if display is None:
            display = rotatescreen.get_primary_display()
        rotation = display.current_orientation
        read = read_size or read_screen_size
        width, height = read()
    except Exception:
        return

    settings_width, settings_height = config.screen_resolution
    if config.screen_rotation in (90, 270):
        expected = (settings_height, settings_width)
    else:
        expected = (settings_width, settings_height)

    if (width, height) == expected and rotation == config.screen_rotation:
        return

    logger.info(
        f"Screen Fix switch: off. This screen is {width}x{height} at Rotation "
        f"{rotation} deg; the settings say {settings_width}x{settings_height} "
        f"at Rotation {config.screen_rotation} deg. The screen is left as it "
        f"is."
    )


def remember_screen_state(display=None) -> None:
    """Read the screen's Rotation and size once, before anything changes them.

    Called at startup, after the DPI line and before the first monitor cycle
    (the screen fix runs inside that cycle), so what is read here is the user's
    own arrangement. Only the first call does any work; a later call is a quiet
    no-op, so a second launch never overwrites the original. Never raises.
    """
    global _screen_at_launch

    if not config.screen_fix_enabled:
        # Nothing is remembered while the switch is off, so nothing can be put
        # back on the way out — the restore would undo a Rotation the user set
        # during the run.
        logger.debug(
            "The Screen Fix switch is off; the screen at launch is not read."
        )
        return

    if _screen_at_launch is not None:
        return

    try:
        if display is None:
            display = rotatescreen.get_primary_display()
        rotation = display.current_orientation
        width, height = read_screen_size()
    except Exception as error:
        logger.warning(
            f"Could not read the screen at launch: {error}. "
            f"It will not be put back on the way out."
        )
        return

    _screen_at_launch = (rotation, width, height)
    logger.info(
        f"Screen at launch: rotation {rotation} deg, size {width}x{height}; "
        f"it will be put back when this run ends."
    )


def restore_screen_state(display=None, set_size=None, read_size=None, read_mode_list=None) -> None:
    """Put the screen back the way it was at launch. Never raises.

    Does nothing while the Screen Fix Switch is off — the run never touched the
    screen, so putting the launch arrangement back would undo a Rotation the
    user set during the run. Does nothing when the launch reading never
    happened, and nothing when the screen already matches it (no flicker at
    all). Otherwise the size goes back
    first and the Rotation last, for the reason recorded in ADR-0003: the size
    tool refuses to apply a size on a sideways screen, so the screen is turned
    to Rotation 0, the launch size is set there, and the launch Rotation is
    turned back on afterwards.

    The size is put back by the same size move the per-cycle fix uses, skip
    included: when the screen already holds the launch size at Rotation 0, no
    size tool runs and the refresh rate is left as it is, so putting the
    launch size back can no longer drop it. The launch reading stays Rotation +
    size — it never carries a refresh rate, because a missing or broken size
    tool must not be able to break the promise to put the screen back.

    The launch size is stored as the OS reported it, which is rotated at 90 and
    270, so it is swapped for the size move exactly as the fix swaps the
    configured pair. Every move keeps the fix's two-attempt, read-back rule.
    """
    if not config.screen_fix_enabled:
        # The whole point of the switch: a screen the automator never managed
        # is never touched on the way out, so a Rotation the user set during
        # the run survives.
        logger.debug("The Screen Fix switch is off; the screen is left as it is.")
        return

    if _screen_at_launch is None:
        logger.debug("No screen state was read at launch, so nothing is restored.")
        return

    rotation, width, height = _screen_at_launch
    set_size = set_size or set_screen_size
    read_size = read_size or read_screen_size
    read_mode_list = read_mode_list or read_screen_mode_list

    try:
        if display is None:
            display = rotatescreen.get_primary_display()
        current_rotation = display.current_orientation
        current_size = read_size()
    except Exception as error:
        logger.warning(f"Could not read the screen to put it back: {error}.")
        return

    size_is_right = current_size == (width, height)
    rotation_is_right = current_rotation == rotation

    if size_is_right and rotation_is_right:
        logger.debug(
            f"The screen is already as it was at launch (rotation "
            f"{current_rotation} deg, size {current_size[0]}x{current_size[1]})."
        )
        return

    # The OS reports the size rotated with the screen at 90 and 270, so the
    # stored pair is swapped back for the size move at Rotation 0.
    launch_size = (height, width) if rotation in (90, 270) else (width, height)

    restored = True

    if not _attempt_screen_move(
        lambda: display.rotate_to(0),
        lambda: display.current_orientation == 0,
        SCREEN_FIX_SETTLE_TURN_SECONDS,
        "turning the screen to Rotation 0 to put the size back",
    ):
        logger.warning(
            "Could not turn the screen to Rotation 0; leaving the size as "
            "it is."
        )
        restored = False
    elif not _run_size_move(
        launch_size[0],
        launch_size[1],
        0,
        set_size,
        read_size,
        read_mode_list,
    ):
        logger.warning(
            f"Could not set the Resolution back to "
            f"{launch_size[0]}x{launch_size[1]}."
        )
        restored = False

    # The turn back always runs, for the same reason the fix always issues its
    # final turn: the size move happens at Rotation 0, so the screen must be
    # turned again even when the Rotation was already right before. A failed
    # size move only means the size stays as it was.
    if not _attempt_screen_move(
        lambda: display.rotate_to(rotation),
        lambda: display.current_orientation == rotation,
        SCREEN_FIX_SETTLE_TURN_SECONDS,
        f"turning the screen back to Rotation {rotation}",
    ):
        logger.warning(f"Could not turn the screen back to Rotation {rotation}.")
        restored = False

    if restored:
        logger.info(
            f"Screen restored to its launch state (rotation {rotation} deg, "
            f"size {width}x{height})."
        )

# ==============================================================================
# RECORDING
# ==============================================================================
# Recording lives inside the automator: one recorder child, driven from the
# monitor cycle. It is independent of the windows — Recovery, Click Retry, and
# the screen fix never touch it. Recording faults are logged and never fail the
# window job.

# The one recorder child, kept at module level so it survives across monitor
# cycles. It is created on first use through :func:`get_recorder`, so tests can
# replace the accessor (or this module variable) with a fake instead of
# spawning a real recorder program.
_recorder = None

# Disk guard memory: whether a Disk Stop is in force, and the last free-space
# level seen, so the "low disk" warning is logged once per crossing into
# ``warn`` rather than every cycle.
_recording_disk_latched = False
_recording_disk_level = None


def get_recorder(settings) -> Recorder:
    """Return the module-level recorder, creating it on first use.

    The caller supplies the already-resolved settings the first time; later
    calls reuse the same recorder. Tests replace this function (or
    ``_recorder``) with a fake so no recorder program is ever spawned.
    """
    global _recorder
    if _recorder is None:
        _recorder = Recorder(settings)
    return _recorder


def resolve_recordings_dir() -> str:
    """Return the configured Clips folder as an absolute path.

    This is a thin accessor: the value is already absolute and validated when
    the settings load (a relative or empty value there falls back to the
    default), so it is returned exactly as configured — the program never
    joins a relative value onto its own folder.
    """
    return config.recordings_dir


def _build_recorder_settings(folder, schedule=None) -> RecorderSettings:
    """Collect the recording values into the recorder's settings object.

    *schedule* is the Schedule the automator currently holds, or ``None`` when
    there is no schedule file. Its own answer to "which day does this moment
    belong to?" is what files a screen Clip into its Day Folder; with no
    Schedule the plain calendar date is the day.
    """
    day_rule = schedule.recording_day if schedule is not None else None
    return RecorderSettings(
        stream_url=config.record_stream_url,
        output_dir=folder,
        clip_seconds=config.record_clip_seconds,
        reconnect_seconds=config.record_reconnect_seconds,
        ffmpeg_path=config.record_ffmpeg_path,
        folder_prefix=config.folder_prefix,
        recording_day_rule=day_rule,
    )


def _nearest_existing_folder(folder) -> str:
    """Return *folder*, or its nearest existing ancestor when it is missing."""
    current = os.path.abspath(folder)
    while not os.path.exists(current):
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return current


def _free_space_bytes(folder) -> int:
    """Return the free space in bytes on the drive that holds *folder*.

    The Clips folder may not exist yet, so the nearest existing parent is used
    for the disk reading.
    """
    return shutil.disk_usage(_nearest_existing_folder(folder)).free


def _free_gb(free_bytes: int) -> str:
    """Format a byte count as gigabytes for a log line."""
    return f"{free_bytes / (1024 ** 3):.1f}"


def _should_record(moment, schedule) -> bool:
    """Return True when the Recording Mode and the Schedule want recording now.

    The Broadcast Switch decides first: no broadcast, no outgoing stream, so
    there is nothing at ``RECORD_STREAM_URL`` to record and the automator
    records nothing at all. With the switch on, the Recording Mode answers as
    before — ``off`` never records; ``long-living`` always does and ignores the
    Schedule for *when* to record (so it keeps recording while the automator is
    in Suspend); and ``follow-schedule`` records when there is no Schedule file
    or when the moment is inside an Allowed Period.

    Long-living is not Schedule-blind altogether: the Schedule still answers
    *which Recording Day* a Clip belongs to, which is what files it into the
    right Day Folder (ADR-0010). That question is asked by the recorder at each
    start, not here.

    The List Recorder is never affected: it records one Listed Person's stream,
    not this screen's broadcast, and the automator keeps it alive whatever this
    switch says.
    """
    if not config.broadcast_enabled:
        return False
    mode = config.recording_mode
    if mode == "long-living":
        return True
    if mode == "follow-schedule":
        return schedule is None or schedule.is_allowed(moment)
    return False


def update_recording(moment, schedule, dry_run=False) -> None:
    """Bring recording in line with the mode, the Schedule, and free space.

    Called at the very top of every monitor cycle, before the schedule gate and
    before any early return, so Long-living keeps recording during Suspend.

    A dry run returns at once and never touches the recorder: the rehearsal is
    window work only.

    While recording is wanted the disk guard reads free space on the Clips
    folder drive, warns once per crossing into ``warn``, and stops the recorder
    once when it enters ``stop``. A Disk Stop suppresses starts and reconnects
    until free space is back at or above the warning level, then resumes with
    one log line. No Clip is ever deleted.

    A recorder that is already running is asked, each cycle, whether a new
    Recording Day has begun; only then does it close the open Clip and open one
    in the new Day Folder. That is how a Long-living run, which never issues a
    second explicit start, still moves its folder at midnight.
    """
    global _recorder, _recording_disk_latched, _recording_disk_level

    if dry_run:
        return

    try:
        if not _should_record(moment, schedule):
            # Mode off, or Follow-schedule outside its Allowed Period:
            # Recording Stop when it was running, and nothing started.
            if _recorder is not None and _recorder.is_running():
                _recorder.stop()
            _recorder = None
            _recording_disk_latched = False
            _recording_disk_level = None
            return

        folder = resolve_recordings_dir()
        settings = _build_recorder_settings(folder, schedule)
        if getattr(config, "ignore_disk_constraints", False) is True:
            _recording_disk_latched = False
            _recording_disk_level = None
        else:
            free_bytes = _free_space_bytes(folder)
            warn_bytes = int(config.record_disk_warn_gb * 1024 ** 3)
            stop_bytes = int(config.record_disk_stop_gb * 1024 ** 3)
            level = classify_free_space(free_bytes, warn_bytes, stop_bytes)

            if _recording_disk_latched:
                if level != "ok":
                    # Still below the warning level: keep suppressing starts and
                    # reconnects until the space is back.
                    return
                logger.info("Free space is back at the warning level; resuming recording.")
                _recording_disk_latched = False
            elif level == "stop":
                _recording_disk_latched = True
                _recording_disk_level = level
                logger.error(
                    f"Disk space is critically low ({_free_gb(free_bytes)} GB free on "
                    f"'{folder}'); stopping recording so the disk never fills. "
                    f"No Clip is deleted."
                )
                if _recorder is not None:
                    _recorder.stop_for_disk()
                    _recorder = None
                return
            elif level == "warn" and _recording_disk_level != "warn":
                logger.warning(
                    f"Low disk space: only {_free_gb(free_bytes)} GB free on "
                    f"'{folder}'. Recording stops below "
                    f"{config.record_disk_stop_gb:g} GB."
                )

            _recording_disk_level = level

        if _recorder is None:
            # First start (or a retry after a failed start): build the recorder
            # and start it. A failed start is logged and retried next cycle.
            recorder = get_recorder(settings)
            if not recorder.start(moment):
                _recorder = None
        else:
            # The Schedule is re-read every cycle, so a running recorder must be
            # told which Schedule it now belongs to: under Long-living the
            # recorder is never rebuilt, and without this an edit would only
            # apply after a restart. The day rule is swapped in place; a Clip
            # already open keeps the day it started with, because the latch is
            # only re-read at a start.
            _recorder.use_recording_day_rule(
                schedule.recording_day if schedule is not None else None
            )
            # A Long-living run never issues another explicit start, so the
            # Recording Day is asked here every cycle: only when it has moved
            # does the recorder close the open Clip and open one in the new Day
            # Folder. Doing nothing on the same day is what keeps a pending
            # reconnection and its Retry Limit count untouched.
            _recorder.begin_new_day_if_needed(moment)
            # Already in the recording phase: let the recorder reconnect a
            # dropped stream after the configured wait.
            _recorder.supervise(moment)
    except Exception as error:
        logger.error(f"Unexpected problem while updating recording: {error}")


def log_recording_startup() -> None:
    """Log the Recording Mode once and name any reason recording cannot run.

    A missing stream address or a missing recorder program logs an error. The
    automator never exits or refuses to start; the window job keeps running.

    While the Broadcast Switch is off there is no outgoing stream, so the
    address and the recorder program are not named as faults: one line says
    recording is held back by the switch, and nothing else.
    """
    mode = config.recording_mode
    logger.info(f"Recording mode: {mode}.")
    if mode == "off":
        return
    if getattr(config, "ignore_disk_constraints", False) is True:
        logger.warning(
            "Disk space constraints are ignored: recording will not stop for "
            "low free space."
        )

    if not config.broadcast_enabled:
        logger.info(
            f"Recording is held back while the Broadcast Switch is off: there is "
            f"no outgoing stream at RECORD_STREAM_URL to record."
        )
        return

    if not config.record_stream_url:
        logger.error(
            f"Recording mode is '{mode}' but RECORD_STREAM_URL is empty; "
            f"recording cannot start. The window job keeps running."
        )

    settings = _build_recorder_settings(resolve_recordings_dir())
    if not ffmpeg_available(settings):
        logger.error(
            f"Recording mode is '{mode}' but the recorder program "
            f"'{config.record_ffmpeg_path}' was not found; recording cannot "
            f"start. The window job keeps running."
        )


def stop_recording() -> None:
    """Stop the recorder gracefully when the user stops the automator.

    Called where the main loop notices Ctrl+C, so no orphan recorder child
    survives the exit.
    """
    if _recorder is not None:
        _recorder.stop()

# ==============================================================================
# BROADCASTING
# ==============================================================================
# Broadcasting lives inside the automator too: the whole screen is pushed out
# through OBS, driven from the monitor cycle. It shares nothing with recording
# and nothing with the windows — Recovery, Click Retry, and the screen fix never
# touch it. Broadcast faults are logged and never fail the window job.

# The one broadcaster, kept at module level so it survives across monitor
# cycles. It is created on first use through :func:`get_broadcaster`, so tests
# can replace the accessor (or this module variable) with a fake instead of
# talking to a real OBS.
_broadcaster = None


def get_broadcaster(settings) -> Broadcaster:
    """Return the module-level broadcaster, creating it on first use.

    The caller supplies the already-resolved settings the first time; later
    calls reuse the same broadcaster, so its Restart Budget and its last known
    stream state survive across monitor cycles. Tests replace this function (or
    ``_broadcaster``) with a fake so no OBS is ever opened.
    """
    global _broadcaster
    if _broadcaster is None:
        _broadcaster = Broadcaster(settings)
    return _broadcaster


def _build_broadcast_settings() -> BroadcastSettings:
    """Collect the broadcasting values into the broadcaster's settings object.

    The four tuning fields of ``BroadcastSettings`` keep their defaults: they
    are for tests, never for the user, so the settings file carries only the
    five values below.
    """
    return BroadcastSettings(
        enabled=config.broadcast_enabled,
        host=config.broadcast_obs_host,
        port=config.broadcast_obs_port,
        password=config.broadcast_obs_password,
        obs_path=config.broadcast_obs_path,
    )


def prepare_broadcast(dry_run=False) -> None:
    """Announce the Broadcast Switch once and open OBS when broadcasting is on.

    Called once, at startup, right after the recording line. Outside an Allowed
    Period OBS is still opened and left idle in the tray: the choice is "open
    once, when the automator starts". A rehearsal opens nothing. A fault inside
    the broadcaster is logged and the run carries on.
    """
    try:
        broadcaster = get_broadcaster(_build_broadcast_settings())
        broadcaster.prepare(dry_run)
    except Exception as error:
        logger.error(f"Unexpected problem while preparing broadcasting: {error}")


def update_broadcast(moment, schedule, dry_run=False) -> None:
    """Bring the stream in line with the clock, the Schedule, and the switch.

    Called every monitor cycle, immediately after the screen fix and before any
    Telegram work, so the picture is already settled when a stream starts. This
    is the only place a stream is started.

    A stream is wanted only when this is not a rehearsal, the Broadcast Switch
    is on, and there is no Schedule file or the moment is inside an Allowed
    Period. Nothing else influences it — not the Recording Mode, not the List
    Recorder, not the windows. A fault inside the broadcaster is logged and the
    cycle carries on.
    """
    try:
        wanted = (
            (not dry_run)
            and config.broadcast_enabled
            and (schedule is None or schedule.is_allowed(moment))
        )
        broadcaster = get_broadcaster(_build_broadcast_settings())
        broadcaster.update(moment, wanted)
    except Exception as error:
        logger.error(f"Unexpected problem while updating broadcasting: {error}")


def stop_broadcast() -> None:
    """Stop a live stream and close OBS, so nothing outlives the automator.

    Called where the cycle finds itself outside an Allowed Period (which also
    cleans up a stream left behind by a crashed run) and where the main loop
    notices Ctrl+C. Both the stream and OBS are stopped; OBS left running is a
    program nobody started and nobody is watching. Safe to call when no
    broadcaster was ever created. A fault inside the broadcaster is logged and
    the caller carries on.
    """
    if _broadcaster is None:
        return
    try:
        _broadcaster.stop()
    except Exception as error:
        logger.error(f"Unexpected problem while stopping broadcasting: {error}")


def check_obs_requested(argv) -> bool:
    """Return True when ``--check-obs`` appears on the command line.

    The argument list is passed in (not read from ``sys.argv``) for the same
    reason as :func:`dry_run_requested`: tests never touch the real command
    line.
    """
    return "--check-obs" in argv


def print_obs_check(schedule) -> int:
    """Report whether this machine is ready to broadcast, and return an exit code.

    Read-only on purpose: nothing is opened, started, or stopped, and no window,
    screen, or rotation is touched, so it is safe to run on a machine that is
    mid-shift. Six lines are written through logging, so they land on the
    console and in the log file like everything else:

    1. whether the Broadcast Switch is on,
    2. whether the OBS program file is there, whether a password is set (yes or
       no, never the value), whether OBS is running, and what OBS answers about
       the stream,
    3. whether broadcasting would be live at this moment, given the clock and
       the Schedule (no schedule file means always allowed).

    ``schedule`` is the loaded Schedule, or ``None`` when there is no schedule
    file. Returns ``0`` when OBS answered and ``1`` when it did not.
    """
    logger.info(
        f"Broadcast switch: {'on' if config.broadcast_enabled else 'off'}."
    )

    reached = False
    try:
        report_lines, reached = check_report(_build_broadcast_settings())
    except Exception as error:
        report_lines = []
        logger.error(f"Unexpected problem while checking OBS: {error}")
    for line in report_lines:
        logger.info(line)

    now = datetime.datetime.now()
    inside_period = schedule is None or schedule.is_allowed(now)
    if not config.broadcast_enabled:
        logger.info("Would be live now: no (the broadcast switch is off).")
    elif not inside_period:
        logger.info("Would be live now: no (the clock is outside every allowed period).")
    else:
        logger.info("Would be live now: yes (the switch is on and the clock is inside an allowed period).")

    return 0 if reached else 1

# ==============================================================================
# THE LIST RECORDER
# ==============================================================================
# The automator owns the List Recorder while the List Recorder Switch is on:
# it adopts a leftover copy at startup, starts one when none is running, keeps
# it alive, and stops it on the way out. Four events reach this log — a start,
# an adoption, a death with its restart, and a stop — and nothing while
# everything is steady. The helper's own chatter stays in its own log.
#
# With the switch off the automator takes no part at all: no scan, no adoption,
# no start, no restart, and no stop, not even on Ctrl+C. A rehearsal starts
# nothing either and still says which switch it is.

# The helper program sits next to the automator's own file; no setting names it.
LIST_RECORDER_PROGRAM = "record_streams.py"

# A death is followed by a fixed wait, then a restart, forever. The stop on the
# way out gives the helper the same ten seconds to close its open Clips.
LIST_RECORDER_RESTART_SECONDS = 10.0
LIST_RECORDER_STOP_GRACE_SECONDS = 10.0
LIST_RECORDER_KILL_GRACE_SECONDS = 3.0

# The one supervision object, kept at module level so it survives across monitor
# cycles. It stays ``None`` when the switch is off and in a rehearsal, so every
# helper function below is a quiet no-op there.
_list_recorder = None


def list_recorder_program_path() -> str:
    """Return the helper program file: record_streams.py next to this file."""
    return os.path.join(
        os.path.dirname(os.path.abspath(__file__)), LIST_RECORDER_PROGRAM
    )


def find_list_recorder_process():
    """Return a running List Recorder, or None. One process-table scan.

    The match is the helper program's file name inside the process's command
    line, the same way Telegram and OBS are already found by name. No pid file
    and no lock file: this also finds a copy the user started by hand.
    """
    program_name = os.path.basename(list_recorder_program_path()).lower()
    try:
        processes = psutil.process_iter(["name", "cmdline"])
    except Exception as error:
        logger.debug(f"Could not read the process table: {error}")
        return None

    for proc in processes:
        try:
            parts = proc.info.get("cmdline") or []
            for part in parts:
                if part and os.path.basename(part).lower() == program_name:
                    return proc
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    return None


def console_process_ids():
    """Return the process ids attached to this console, or None when unknown.

    The console stop signal only reaches processes on the automator's own
    console: a copy started by hand in another console cannot answer it. This
    is the one cheap question that tells the two apart, so the ask is never
    reported as delivered when it cannot arrive.
    """
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        ids = (ctypes.c_uint32 * 256)()
        count = kernel32.GetConsoleProcessList(ids, 256)
    except Exception as error:
        logger.debug(f"Could not read this console's processes: {error}")
        return None
    if not count:
        return None
    return set(ids[:count])


def launch_list_recorder_process(program_path=None, interpreter=None, has_console=None):
    """Start the helper: same interpreter, its own process group, no window.

    Its standard output and error are discarded, so its chatter never reaches
    the automator's console or log; its own log file is its record. When the
    automator has a console the helper shares it — a new process group keeps
    the user's Ctrl+C to the automator alone, and the stop signal the automator
    sends on the way out can reach the helper. Only when there is no console to
    share does the helper get the "no window" flag, so it never opens one.
    """
    command = [
        interpreter or sys.executable,
        program_path or list_recorder_program_path(),
    ]
    if has_console is None:
        has_console = console_process_ids() is not None
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    if not has_console:
        flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.Popen(
        command,
        creationflags=flags,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def send_console_stop_signal(pid) -> bool:
    """Ask the helper's process group to stop, the way Ctrl+C would ask it.

    The helper handles that signal by running its ordinary shutdown, which
    closes every open Clip and exits with code 0. Only a helper on this console
    can hear it; a copy started by hand in another console cannot, and reports
    False so the caller goes straight to terminate and kill, as the spec says.
    """
    stop_signal = getattr(signal, "CTRL_BREAK_EVENT", None)
    if stop_signal is None or pid is None:
        return False
    members = console_process_ids()
    if members is not None and pid not in members:
        logger.debug(
            "The List Recorder is not on this console; the stop signal cannot "
            "reach it."
        )
        return False
    try:
        os.kill(pid, stop_signal)
        return True
    except Exception as error:
        logger.debug(f"Could not ask the List Recorder to stop: {error}")
        return False


def job_object_protection_available() -> bool:
    """Return True when the engine ends recorder children with their program.

    The helper runs the same engine on this same machine, so the automator's
    own answer stands in for the helper's: where Windows refuses the job
    object, the forced kill has to say that recorders may still be running.
    """
    try:
        return bool(recorder.job_object_available())
    except Exception:
        return False



class ListRecorderSupervisor:
    """The one List Recorder the automator owns: adopt, start, restart, stop.

    A death is noticed from the handle kept at launch — the child's ``poll()``
    or the adopted process's own running state — never from a second
    process-table scan. A child the automator itself ended is not a death: the
    stop request is remembered before any wait begins.

    The seams (how to spawn, how to ask it to stop, the clock, the sleep) are
    injected so tests never start a real child.
    """

    POLL_INTERVAL_SECONDS = 0.1

    def __init__(
        self,
        program_path=None,
        interpreter=None,
        spawn=None,
        ask=None,
        clock=None,
        sleep=None,
        restart_seconds=LIST_RECORDER_RESTART_SECONDS,
        stop_grace_seconds=LIST_RECORDER_STOP_GRACE_SECONDS,
        kill_grace_seconds=LIST_RECORDER_KILL_GRACE_SECONDS,
    ):
        self.program_path = program_path or list_recorder_program_path()
        self.interpreter = interpreter or sys.executable
        self.restart_seconds = restart_seconds
        self.stop_grace_seconds = stop_grace_seconds
        self.kill_grace_seconds = kill_grace_seconds
        self._spawn = spawn or launch_list_recorder_process
        self._ask = ask or send_console_stop_signal
        self._clock = clock or time.monotonic
        self._sleep = sleep or time.sleep
        # The handle we keep: our own child, or an adopted process. Never both.
        self._child = None
        self._adopted = None
        self._child_identity = None
        self._adopted_identity = None
        # Set before any wait begins, so a child we ended is never a death.
        self._stop_requested = False
        self._restart_at = 0.0
        self._started_once = False
        self._death_warned = False

    # -- what we know ---------------------------------------------------

    def is_running(self) -> bool:
        """Return True while the helper we own is still there."""
        if self._adopted is not None:
            try:
                return bool(self._adopted.is_running())
            except Exception:
                return False
        if self._child is not None:
            return self._child.poll() is None
        return False

    def _pid(self):
        """Return the helper's process id, or None when nothing is known."""
        if self._adopted is not None:
            return getattr(self._adopted, "pid", None)
        if self._child is not None:
            return getattr(self._child, "pid", None)
        return None

    def _forget(self) -> None:
        self._child = None
        self._adopted = None
        self._child_identity = None
        self._adopted_identity = None

    def owned_identity(self):
        """Return the positive identity of the helper we own/adopted, or None."""
        if self._adopted is not None:
            return self._adopted_identity
        if self._child is not None:
            return self._child_identity
        return None

    def _tree_identities(self):
        """Capture helper descendants before sending any cooperative stop."""
        pid = self._pid()
        if pid is None:
            return [], ""
        return handoff.descendant_identities(pid)

    def is_adopted(self) -> bool:
        """Return True when the helper was already running before adoption."""
        return self._adopted is not None

    def forced_stop_interruption(self, descendants=()) -> dict:
        """Describe preserved List Recording work when the helper is forced."""
        return {
            "list_recorder": "owned List Recorder helper",
            "child_writers": len(tuple(descendants)),
            "open_clips": (
                "open List Clips may be incomplete and are preserved for "
                "normal recovery"
            ),
            "recording_identity": (
                "confirmed CSV events stay durable and the last complete CSV "
                "is retained; no CSV row is fabricated"
            ),
        }

    def finish_forced_stop(self) -> None:
        """Forget the handle only after a verified forced exit."""
        self._forget()

    def stop_cooperatively(self, timeout_seconds=90.0, clock=None, sleep=None) -> tuple:
        """Ask the helper to stop and verify positive exit + safe closure.

        No terminate or kill is used here. This is the planned-reboot clean
        stop: the console stop signal asks the helper to close its Clips, and
        the durable handoff state also tells a helper on another console to
        stop itself. Success requires the helper's exit code 0 (or a matching
        durable safe-stop acknowledgment for an adopted process) and proof that
        its captured descendants are gone.
        """
        clock = clock or self._clock
        sleep = sleep or self._sleep
        if not self.is_running():
            if self._adopted is None and self._child is None:
                return True, ""
            ok, reason = self._verify_cooperative_exit([], already=True)
            if ok:
                self._forget()
            else:
                self._forget()
            return ok, reason

        identities, problem = self._tree_identities()
        if identities is None:
            return False, problem
        identity = self.owned_identity()
        pid = self._pid()
        asked = False
        try:
            asked = bool(self._ask(pid))
        except Exception as error:
            logger.debug(f"Could not ask the List Recorder to stop: {error}")
        if not asked:
            logger.debug(
                "The List Recorder could not be asked through the console; "
                "waiting for it to observe the durable handoff state."
            )

        deadline = clock() + max(0.0, float(timeout_seconds))
        while self.is_running():
            if clock() >= deadline:
                return False, "the List Recorder did not stop within the cooperative budget"
            sleep(self.POLL_INTERVAL_SECONDS)

        ok, reason = self._verify_cooperative_exit(
            identities, already=False, identity=identity
        )
        if ok:
            self._forget()
        else:
            # The process is actually gone; forgetting the stale handle lets
            # ordinary work replace a proven exit without launching a duplicate.
            self._forget()
        return ok, reason

    def _verify_cooperative_exit(self, descendants, already=False, identity=None):
        if self._adopted is not None:
            pid = self._pid()
            ident = identity or self._adopted_identity
            create_time = getattr(ident, "create_time", None) if ident else None
            ack = (
                handoff.read_safe_stop_ack(pid, create_time, program="record_streams")
                if pid is not None
                else False
            )
            if not ack:
                # Some fake adopted objects expose a real exit status; accept
                # only a zero code.
                code = None
                poll = getattr(self._adopted, "poll", None)
                if callable(poll):
                    try:
                        code = poll()
                    except Exception:
                        code = None
                if code != 0:
                    return False, "the adopted List Recorder left no verified safe-closure acknowledgment"
            if ident is not None and getattr(ident, "create_time", None) is not None:
                gone, reason = handoff.identity_is_gone(ident)
                if not gone:
                    return False, reason
        elif self._child is not None:
            code = None
            try:
                code = self._child.poll()
            except Exception:
                code = None
            if code is None:
                return False, "the List Recorder child is still running"
            pid = self._pid()
            ident = identity or self._child_identity
            ack = False
            if pid is not None:
                create_time = (
                    getattr(ident, "create_time", None) if ident is not None else None
                )
                ack = handoff.read_safe_stop_ack(
                    pid, create_time, program="record_streams"
                )
            if code != 0 and not ack:
                return False, f"the List Recorder exited with code {code}"
            if ident is not None and getattr(ident, "create_time", None) is not None:
                gone, reason = handoff.identity_is_gone(ident)
                if not gone:
                    return False, reason
        if descendants:
            ok, reason = handoff.verify_identities_gone(descendants)
            if not ok:
                return False, f"a List Recorder child writer survived: {reason}"
        return True, ""

    # -- the small verbs ------------------------------------------------

    def adopt(self, process) -> None:
        """Take over an outside List Recorder found at startup, once."""
        self._adopted = process
        self._child = None
        self._adopted_identity = handoff.identity_from_process(process)
        # It is ours now, so a replacement after its death reads as a restart.
        self._started_once = True
        logger.info(
            "A List Recorder was already running; watching it instead of "
            "starting a second one."
        )

    def ensure_running(self) -> bool:
        """Keep the helper alive: notice a death, wait, then launch again.

        Called at the very top of every monitor cycle, before the recording
        update and the schedule gate, so Suspend and any Recording Mode leave
        the helper running. Returns True when a helper is running at the end.
        Never raises: a failed launch takes the death path.
        """
        if self._stop_requested:
            return False

        if self.is_running():
            return True

        if self._child is not None or self._adopted is not None:
            # It died while the switch still wants one.
            self._forget()
            self._restart_at = self._clock() + self.restart_seconds
            self._log_death()
            return False

        if self._clock() < self._restart_at:
            return False

        return self.start()

    def start(self) -> bool:
        """Launch the helper once. A failed launch is the death path."""
        try:
            child = self._spawn(self.program_path, self.interpreter)
        except Exception as error:
            self._child = None
            self._restart_at = self._clock() + self.restart_seconds
            self._log_death(error)
            return False

        self._child = child
        self._child_identity = handoff.identity_for_handle(child)
        self._adopted = None
        self._adopted_identity = None
        if self._started_once:
            logger.info("List Recorder restarted.")
        else:
            logger.info("List Recorder started.")
        self._started_once = True
        return True

    def _log_death(self, error=None) -> None:
        """Speak once per run at full volume; repeats stay at debug."""
        line = "List Recorder is no longer running; restarting it in 10 seconds."
        if self._death_warned:
            logger.debug(line)
        else:
            logger.warning(line)
            self._death_warned = True
        if error is not None:
            logger.debug(f"Could not start the List Recorder: {error}")

    # -- the way out ----------------------------------------------------

    def stop(self) -> None:
        """Ask the helper to stop, then terminate, then kill it.

        The ask is the console's own stop signal to its process group, with ten
        seconds to close every open Clip. Every step says what happened; a
        forced kill is not a lost Clip because the fragment flags leave every
        Clip playable. Never raises.
        """
        if self._stop_requested:
            return
        self._stop_requested = True

        if not self.is_running():
            self._forget()
            return

        pid = self._pid()
        asked = self._ask(pid)
        if asked and self._wait_for_exit(self.stop_grace_seconds):
            logger.info("List Recorder stopped; every open Clip is closed.")
            self._forget()
            return

        logger.info(
            "List Recorder did not stop within 10 seconds; terminating it — "
            "open Clips may be cut."
        )
        self._terminate()
        if self._wait_for_exit(self.kill_grace_seconds):
            self._forget()
            return

        logger.info("List Recorder still running; killing it.")
        self._kill()
        if not self._wait_for_exit(self.kill_grace_seconds):
            logger.debug("The List Recorder could not be killed.")
            self._forget()
            return

        if job_object_protection_available():
            logger.info("The List Recorder was killed; its recorders ended with it.")
        else:
            logger.info(
                "The List Recorder was killed; any List Recordings it owned may "
                "still be running."
            )
        self._forget()

    def _wait_for_exit(self, seconds) -> bool:
        """Wait up to *seconds* for the helper to leave; True when it left."""
        deadline = self._clock() + seconds
        while True:
            if not self.is_running():
                return True
            if self._clock() >= deadline:
                return False
            self._sleep(self.POLL_INTERVAL_SECONDS)

    def _terminate(self) -> None:
        try:
            if self._adopted is not None:
                self._adopted.terminate()
            elif self._child is not None:
                self._child.terminate()
        except Exception as error:
            logger.debug(f"Could not terminate the List Recorder: {error}")

    def _kill(self) -> None:
        try:
            if self._adopted is not None:
                self._adopted.kill()
            elif self._child is not None:
                self._child.kill()
        except Exception as error:
            logger.debug(f"Could not kill the List Recorder: {error}")


def log_list_recorder_startup() -> None:
    """Log the List Recorder Switch once, on every launch including a rehearsal."""
    logger.info(
        f"List Recorder switch: {'on' if config.record_list_enabled else 'off'}."
    )


def prepare_list_recorder(dry_run=False) -> None:
    """Take charge of the helper at startup, once, before anything is started.

    With the switch off the automator does not take part at all, and a rehearsal
    does nothing at all. Otherwise the process table is scanned once for a
    leftover copy: one found is adopted with one line; none found means nothing
    is started here, and the first cycle starts one.
    """
    global _list_recorder

    if _list_recorder is not None:
        return
    if dry_run or not config.record_list_enabled:
        return

    supervisor = ListRecorderSupervisor()
    _list_recorder = supervisor
    try:
        leftover = find_list_recorder_process()
        if leftover is not None:
            supervisor.adopt(leftover)
    except Exception as error:
        logger.debug(f"Could not look for a running List Recorder: {error}")


def keep_list_recorder_alive() -> None:
    """Keep the helper alive; called at the very top of every monitor cycle.

    A no-op with the switch off and in a rehearsal. A fault here is logged and
    the cycle carries on: the window job never waits on the helper.
    """
    supervisor = _list_recorder
    if supervisor is None:
        return
    try:
        supervisor.ensure_running()
    except Exception as error:
        logger.error(f"Unexpected problem while keeping the List Recorder alive: {error}")


def stop_list_recorder() -> None:
    """Stop the helper on the way out, before the automator's own recording.

    A no-op with the switch off and in a rehearsal, so a copy started by hand
    keeps running and the automator's quit leaves it alone. A fault here is
    logged and the quit carries on.
    """
    supervisor = _list_recorder
    if supervisor is None:
        return
    try:
        supervisor.stop()
    except Exception as error:
        logger.error(f"Unexpected problem while stopping the List Recorder: {error}")

# ==============================================================================
# THE DAILY CLEANUP
# ==============================================================================
# One finished Recording Day is handed to the cleanup program as a child
# process, and the automator never waits on it: merging a day of video would
# stall the monitor loop and delay the quit. The startup and the shutdown copy
# the List Recorder's own shape — the same interpreter, its own process group,
# no output, then the console stop signal, terminate, kill — so the two
# programs cannot drift apart on how a child is owned.
#
# A day is offered only when its Day Folder exists, so an empty day starts
# nothing. Exactly one day is offered per automatic run and nothing sweeps or
# retries an older unfinished day: a human running the cleanup by hand is the
# only recovery. Because of that deliberate choice, an automatic failure is one
# log line and nothing more — no pop-up, no next-start warning banner. A human
# who never opens the log learns of a failed day only from the unchanged day
# note inside the folder, which is missing its complete line.

# The cleanup program sits next to the automator's own file; no setting names
# it. The stop on the way out gives it the same ten seconds to close a file.
CLEANUP_PROGRAM = "daily_cleanup.py"
CLEANUP_STOP_GRACE_SECONDS = 10.0
CLEANUP_KILL_GRACE_SECONDS = 3.0

# The one trigger and the one child, kept at module level so they survive
# across monitor cycles. The trigger's memory is what makes an automatic run
# cover one day exactly once. Both stay ``None`` in a rehearsal, so a rehearsal
# never starts the cleanup.
_cleanup_trigger = None
_cleanup_child = None


def cleanup_program_path() -> str:
    """Return the cleanup program file: daily_cleanup.py next to this file."""
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), CLEANUP_PROGRAM)


def launch_cleanup_process(
    day_folder, program_path=None, interpreter=None, has_console=None
):
    """Start the cleanup for one Day Folder: same interpreter, own group, quiet.

    Its standard output and error are discarded, so its chatter never reaches
    the automator's console or log; its own rotating log is its record. The new
    process group keeps the user's Ctrl+C to the automator alone, and the stop
    signal sent on the way out reaches the child. Only when there is no console
    to share does the child get the "no window" flag, exactly as the List
    Recorder's launch does.
    """
    command = [
        interpreter or sys.executable,
        program_path or cleanup_program_path(),
        str(day_folder),
    ]
    if has_console is None:
        has_console = console_process_ids() is not None
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    if not has_console:
        flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.Popen(
        command,
        creationflags=flags,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


class CleanupChild:
    """The one Daily Cleanup child the automator owns. Started, never waited on.

    A start returns as soon as the process exists, so the monitor loop carries
    on. The exit is handled like the List Recorder's: the console's stop signal
    first, ten seconds to leave, then terminate, then kill. The seams (how to
    spawn, how to ask it to stop, the clock, the sleep) are injected so tests
    never start a real cleanup.
    """

    POLL_INTERVAL_SECONDS = 0.1

    def __init__(
        self,
        program_path=None,
        interpreter=None,
        spawn=None,
        ask=None,
        clock=None,
        sleep=None,
        stop_grace_seconds=CLEANUP_STOP_GRACE_SECONDS,
        kill_grace_seconds=CLEANUP_KILL_GRACE_SECONDS,
    ):
        self.program_path = program_path or cleanup_program_path()
        self.interpreter = interpreter or sys.executable
        self.stop_grace_seconds = stop_grace_seconds
        self.kill_grace_seconds = kill_grace_seconds
        self._spawn = spawn or launch_cleanup_process
        self._ask = ask or send_console_stop_signal
        self._clock = clock or time.monotonic
        self._sleep = sleep or time.sleep
        self._child = None
        self._child_identity = None
        self._stop_requested = False
        self._day_folder = None

    def is_running(self) -> bool:
        """Return True while the cleanup started here is still there."""
        if self._child is None:
            return False
        return self._child.poll() is None

    def owned_identity(self):
        return self._child_identity

    def forced_stop_interruption(self) -> dict:
        """Describe preserved cleanup work when a safe-boundary worker is forced."""
        return {
            "cleanup_day_folder": self._day_folder or "",
            "pending_status": "preserved in the Day Note",
            "originals": "preserved; no completion or recycle authority is created",
        }

    def finish_forced_stop(self) -> None:
        """Forget the handle only after a verified forced exit."""
        self._child = None
        self._child_identity = None

    def _verify_cleanup_exit(self, descendants=()) -> tuple:
        child = self._child
        if child is None:
            return True, ""
        try:
            code = child.poll()
        except Exception as error:
            return False, f"the Daily Cleanup exit could not be read ({error})"
        if code is None:
            return False, "the Daily Cleanup is still running"
        pid = getattr(child, "pid", None)
        ident = self._child_identity
        create_time = getattr(ident, "create_time", None) if ident else None
        ack = (
            handoff.read_safe_stop_ack(
                pid,
                create_time,
                program="daily_cleanup",
                day_folder=self._day_folder or "",
            )
            if pid is not None
            else False
        )
        if code != 0 and not ack:
            return False, f"the Daily Cleanup exited with code {code} and no safe-stop acknowledgment"
        if ident is not None and create_time is not None:
            gone, reason = handoff.identity_is_gone(ident)
            if not gone:
                return False, reason
        if descendants:
            gone, reason = handoff.verify_identities_gone(descendants)
            if not gone:
                return False, f"a Daily Cleanup child tool survived: {reason}"
        return True, ""

    def stop_cooperatively(self, timeout_seconds=90.0, clock=None, sleep=None) -> tuple:
        """Wait for the owned cleanup to save its checkpoint, acknowledge and exit.

        The durable handoff state tells the cleanup to stop at its next safe
        checkpoint, after finishing any publication or disposition already in
        flight. This method never signals, terminates, or kills it; success is
        a verified exit code 0 or matching durable acknowledgment with proof
        that the process and every owned child tool are gone.
        """
        if self._child is None:
            return True, ""
        descendants, tree_problem = handoff.descendant_identities(self._pid())
        if descendants is None:
            return (
                False,
                f"the Daily Cleanup's owned tools could not be checked ({tree_problem})",
            )
        if not self.is_running():
            ok, reason = self._verify_cleanup_exit(descendants)
            self._child = None
            self._child_identity = None
            return ok, reason
        clock = clock or self._clock
        sleep = sleep or self._sleep
        deadline = clock() + max(0.0, float(timeout_seconds))
        while self.is_running():
            if clock() >= deadline:
                return (
                    False,
                    "the Daily Cleanup did not stop within the cooperative budget",
                )
            sleep(self.POLL_INTERVAL_SECONDS)
        ok, reason = self._verify_cleanup_exit(descendants)
        self._child = None
        self._child_identity = None
        if ok:
            logger.info(
                "Daily Cleanup stopped safely for the reboot handoff; the day "
                "keeps its resumable status."
            )
        return ok, reason

    def _pid(self):
        return getattr(self._child, "pid", None) if self._child is not None else None

    def start(self, day_folder) -> bool:
        """Launch the cleanup for *day_folder* and return at once.

        A launch that fails is one log line: the day stays unfinished and a
        hand run is the only recovery.
        """
        if self._stop_requested:
            return False
        if self.is_running():
            logger.info(
                "A Daily Cleanup is still running; this day is left for a hand run."
            )
            return False
        try:
            self._child = self._spawn(
                str(day_folder), self.program_path, self.interpreter
            )
            self._child_identity = handoff.identity_for_handle(self._child)
            self._day_folder = str(day_folder)
        except Exception as error:
            self._child = None
            self._child_identity = None
            logger.error(
                f"Could not start the Daily Cleanup for '{day_folder}': {error}. "
                f"The day is left unfinished; run the cleanup by hand to recover it."
            )
            return False
        logger.info(
            f"Daily Cleanup started for '{day_folder}'. "
            f"The automator does not wait on it."
        )
        return True

    def stop(self) -> None:
        """Ask the cleanup to stop, then terminate, then kill it. Never raises."""
        if self._stop_requested:
            return
        self._stop_requested = True

        if not self.is_running():
            self._child = None
            self._child_identity = None
            return

        asked = self._ask(self._pid())
        if asked and self._wait_for_exit(self.stop_grace_seconds):
            logger.info(
                "Daily Cleanup stopped before it finished; the day is left "
                "unfinished and a hand run recovers it."
            )
            self._child = None
            self._child_identity = None
            return

        logger.info(
            "Daily Cleanup did not stop within 10 seconds; terminating it — the "
            "day is left unfinished and a hand run recovers it."
        )
        self._terminate()
        if self._wait_for_exit(self.kill_grace_seconds):
            self._child = None
            self._child_identity = None
            return

        logger.info("Daily Cleanup still running; killing it.")
        self._kill()
        if not self._wait_for_exit(self.kill_grace_seconds):
            logger.debug("The Daily Cleanup could not be killed.")
        self._child = None
        self._child_identity = None

    def _wait_for_exit(self, seconds) -> bool:
        """Wait up to *seconds* for the cleanup to leave; True when it left."""
        deadline = self._clock() + seconds
        while True:
            if not self.is_running():
                return True
            if self._clock() >= deadline:
                return False
            self._sleep(self.POLL_INTERVAL_SECONDS)

    def _terminate(self) -> None:
        try:
            self._child.terminate()
        except Exception as error:
            logger.debug(f"Could not terminate the Daily Cleanup: {error}")

    def _kill(self) -> None:
        try:
            self._child.kill()
        except Exception as error:
            logger.debug(f"Could not kill the Daily Cleanup: {error}")


def get_cleanup_trigger() -> "cleanup_trigger.CleanupTrigger":
    """Return the module-level trigger, creating it on first use.

    Kept for the whole run so its "which day was already handed over" memory
    survives across cycles. Tests replace it with a fake to drive the answer.
    """
    global _cleanup_trigger
    if _cleanup_trigger is None:
        _cleanup_trigger = cleanup_trigger.CleanupTrigger()
    return _cleanup_trigger


def get_cleanup_child() -> CleanupChild:
    """Return the module-level cleanup child, creating it on first use."""
    global _cleanup_child
    if _cleanup_child is None:
        _cleanup_child = CleanupChild()
    return _cleanup_child


def hand_off_finished_day(moment, schedule, dry_run=False) -> None:
    """Offer one finished Recording Day to the cleanup, at most once a day.

    The trigger decides whether this cycle is a hand-over moment and which day
    is finished; this function is the machine boundary around it. A day with no
    Day Folder starts nothing, because an empty day has nothing to clean and a
    missing folder is not an error. A fault never reaches the monitor loop.

    A rehearsal hands nothing over: the trigger is not even fed, so a dry run
    leaves both the memory and the folder exactly as it found them.
    """
    if dry_run:
        return

    try:
        trigger = get_cleanup_trigger()
        day = trigger.consider(
            moment,
            schedule,
            config.recording_mode,
            config.cleanup_time,
        )
        if day is None:
            return

        folder = day_folders.day_folder_path(
            resolve_recordings_dir(), config.folder_prefix, day
        )
        if not os.path.isdir(folder):
            # The day produced no folder: nothing to clean, and no fault. The
            # day is remembered as handed over, so the same day never fires a
            # second time later today.
            logger.debug(
                f"No Day Folder for {day} at '{folder}'; nothing to clean."
            )
            return

        get_cleanup_child().start(folder)
    except Exception as error:
        logger.error(f"Unexpected problem while handing a day to the cleanup: {error}")


def stop_cleanup() -> None:
    """Stop the cleanup on the way out, the same way the helper is stopped.

    A no-op when none was started, and a fault here is logged and the quit
    carries on. The cleanup could otherwise keep writing into a Day Folder
    after the automator has gone, with nothing left to report to.
    """
    child = _cleanup_child
    if child is None:
        return
    try:
        child.stop()
    except Exception as error:
        logger.error(f"Unexpected problem while stopping the Daily Cleanup: {error}")

# ==============================================================================
# PLANNED WINDOWS REBOOT
# ==============================================================================
# Off by default. Only the long-running Windows Automator checks it at runtime.
# The durable per-machine handoff document and positive process identities live
# in core.handoff; the pure timing/settings rules live in core.planned_reboot.
# This section is the machine boundary: it reconciles durable state, runs the
# bounded 90-second cooperative stop, writes each handoff phase durably, and
# makes the one normal Windows restart request (`shutdown.exe /r /t 0`) only
# after a verified stop. Tests replace the clock, boot identity, process table
# and restart runner; no real restart is ever issued in tests.

_REAL_DATETIME_MODULE = datetime
_reboot_clock_override = None
_reboot_runtime_state = {"config": None}


@dataclass(frozen=True)
class RestartRequestResult:
    """The result of the single Windows restart request attempt."""

    kind: str  # "accepted", "failed" (definite), or "uncertain"
    reason: str = ""
    exit_code: int = None


class _HandoffFailure(Exception):
    """A definite no-request preparation outcome with its phase and reason."""

    def __init__(self, phase: str, reason: str):
        super().__init__(reason)
        self.phase = phase
        self.reason = reason


def reboot_settings_from_config(cfg=None):
    """Return the one RebootSettings object for *cfg*, without re-reading env."""
    cfg = config if cfg is None else cfg
    raw = getattr(cfg, "windows_reboot_settings", None)
    if isinstance(raw, planned_reboot.RebootSettings):
        return raw
    enabled_attr = getattr(cfg, "windows_reboot_enabled", None)
    if enabled_attr is not True:
        return planned_reboot.RebootSettings(enabled=False)
    after = getattr(cfg, "windows_reboot_after_days", 1.0)
    try:
        after = float(after)
    except (TypeError, ValueError):
        after = 1.0
    window = getattr(cfg, "windows_reboot_window_start", datetime.time(5, 0))
    if isinstance(window, str):
        parsed, problem = planned_reboot.parse_window_start(window)
        window = parsed if not problem else datetime.time(5, 0)
    elif not isinstance(window, datetime.time):
        window = datetime.time(5, 0)
    allow = (
        getattr(cfg, "windows_reboot_allow_during_allowed_period", False) is True
    )
    force = getattr(cfg, "windows_reboot_force_hung_workers", True) is not False
    return planned_reboot.RebootSettings(
        enabled=True,
        after_days=after,
        window_start=window,
        allow_during_allowed_period=allow,
        force_hung_workers=force,
        requested_enabled=True,
    )


def _reboot_config_is_observable(cfg=None) -> bool:
    cfg = config if cfg is None else cfg
    if isinstance(
        getattr(cfg, "windows_reboot_settings", None),
        planned_reboot.RebootSettings,
    ):
        return True
    return isinstance(getattr(cfg, "windows_reboot_enabled", None), bool)


def _reboot_runtime():
    global _reboot_runtime_state
    cfg = config
    if _reboot_runtime_state.get("config") is not cfg:
        _reboot_runtime_state = {
            "config": cfg,
            "settings": reboot_settings_from_config(cfg),
            "disabled_for_run": False,
            "last_log_key": None,
            "unconfirmed_logged": set(),
        }
    return _reboot_runtime_state


def _format_moment(moment):
    if moment is None:
        return ""
    try:
        return moment.isoformat(timespec="seconds")
    except Exception:
        return str(moment)


def _reboot_log_state(key, level, message):
    runtime = _reboot_runtime()
    if runtime.get("last_log_key") == key:
        return
    runtime["last_log_key"] = key
    logger.log(level, message)


def reboot_boot_identity():
    """Return a stable identity for the current Windows boot, or None.

    Derived from the OS boot time, rounded to ten seconds so two processes on
    the same boot agree despite tiny clock jitter. A real Windows restart moves
    it; restarting the Automator does not.
    """
    try:
        boot_time = psutil.boot_time()
    except Exception as error:
        logger.debug(f"Could not read the Windows boot time: {error}")
        return None
    try:
        value = float(boot_time)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    return f"windows-boot-{int(round(value / 10.0)) * 10}"


def reboot_uptime_seconds(moment):
    """Return elapsed Windows uptime at *moment*, or None when unknown."""
    if moment is None:
        return None
    try:
        boot_time = float(psutil.boot_time())
    except Exception:
        return None
    if boot_time <= 0:
        return None
    try:
        elapsed = moment.timestamp() - boot_time
    except Exception:
        return None
    if elapsed < 0:
        return None
    return elapsed


def reboot_interactive() -> bool:
    """Return True in a visible interactive Windows session, not a service."""
    if sys.platform != "win32":
        return False
    try:
        kernel32 = ctypes.windll.kernel32
        user32 = ctypes.windll.user32
        session_id = ctypes.c_ulong(0)
        if not kernel32.ProcessIdToSessionId(
            os.getpid(), ctypes.byref(session_id)
        ):
            return False
        if session_id.value == 0:
            return False
        station = user32.GetProcessWindowStation()
        if not station:
            return False

        class _UserObjectFlags(ctypes.Structure):
            _fields_ = [
                ("fInherit", ctypes.c_int),
                ("fReserved", ctypes.c_int),
                ("dwFlags", ctypes.c_ulong),
            ]

        flags = _UserObjectFlags()
        needed = ctypes.c_ulong(0)
        if not user32.GetUserObjectInformationW(
            station,
            1,  # UOI_FLAGS
            ctypes.byref(flags),
            ctypes.sizeof(flags),
            ctypes.byref(needed),
        ):
            return False
        return bool(flags.dwFlags & 0x0001)  # WSF_VISIBLE
    except Exception as error:
        logger.debug(f"Could not check the interactive Windows session: {error}")
        return False


def _reboot_current_moment(default_moment, explicit):
    if _reboot_clock_override is not None:
        override = _reboot_clock_override
        return override() if callable(override) else override
    if not explicit:
        return datetime.datetime.now()
    if datetime is not _REAL_DATETIME_MODULE:
        try:
            return datetime.datetime.now()
        except Exception:
            pass
    return default_moment


def reboot_schedule_decision(moment, settings):
    """Read the live Schedule file and apply the reboot permission rule."""
    try:
        schedule = load_schedule(DEFAULT_SCHEDULE_PATH)
        valid = True
        problem = ""
    except ScheduleError as error:
        schedule = None
        valid = False
        problem = str(error)
    except Exception as error:
        schedule = None
        valid = False
        problem = f"could not be read ({error})"
    allowed, reason = planned_reboot.schedule_decides(
        moment,
        schedule,
        schedule_valid=valid,
        allow_during_allowed_period=settings.allow_during_allowed_period,
    )
    if not valid:
        reason = (
            "the current Schedule file is invalid or unreadable "
            f"({problem}), so a reboot is not allowed"
        )
    return valid, allowed, reason, schedule


def reboot_obs_running() -> bool:
    from core import broadcaster as broadcaster_module

    return bool(broadcaster_module.obs_running())


def reboot_run_restart_command():
    """Run the one normal non-forcing Windows restart request.

    Only ``shutdown.exe /r /t 0`` with no ``/f``, ``/g``, elevation attempt or
    positive timeout. The subprocess timeout bounds how long this call waits
    for an answer; it is not passed to ``shutdown.exe``.
    """
    try:
        completed = subprocess.run(
            ["shutdown.exe", "/r", "/t", "0"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except subprocess.TimeoutExpired:
        return RestartRequestResult(
            "uncertain",
            "the Windows restart command did not answer within 10 seconds",
        )
    except OSError as error:
        return RestartRequestResult(
            "failed",
            f"the Windows restart command could not be started ({error})",
        )
    except Exception as error:
        return RestartRequestResult(
            "uncertain",
            f"the Windows restart command result was ambiguous ({error})",
        )
    code = getattr(completed, "returncode", None)
    if code == 0:
        return RestartRequestResult("accepted", "", 0)
    detail = ""
    for text in (
        getattr(completed, "stderr", ""),
        getattr(completed, "stdout", ""),
    ):
        if text and str(text).strip():
            detail = " ".join(str(text).split())[:200]
            break
    reason = f"Windows refused the restart request (exit code {code})"
    if detail:
        reason += f": {detail}"
    return RestartRequestResult("failed", reason, code)


def log_reboot_startup() -> None:
    """Announce the planned reboot option once at startup on a real run."""
    if not _reboot_config_is_observable():
        return
    settings = _reboot_runtime()["settings"]
    if not settings.enabled:
        if settings.invalid_reason:
            logger.warning(
                "Planned Windows reboot: off "
                f"(disarmed for this run: {settings.invalid_reason})."
            )
        else:
            logger.info("Planned Windows reboot: off.")
        _reboot_runtime()["last_log_key"] = ("startup-off",)
        return
    logger.info(
        "Planned Windows reboot: armed; due after "
        f"{planned_reboot.format_after_days(settings)} day(s) of Windows "
        f"uptime; maintenance window(s) {planned_reboot.windows_text(settings)}; "
        "reboot during an Allowed Period: "
        f"{'allowed' if settings.allow_during_allowed_period else 'not allowed'}; "
        "hung worker fallback: "
        f"{'on (up to 30 more seconds)' if settings.force_hung_workers else 'off (clean stop required)'}."
    )
    _reboot_runtime()["last_log_key"] = ("startup-armed",)


# -- durable state transitions ------------------------------------------------


def _attempt_spent(state, boot_id) -> bool:
    if not state or not boot_id:
        return False
    if state.get("attempt_boot") == boot_id:
        return True
    return state.get("boot_identity") == boot_id and state.get("phase") in (
        PHASE_PREPARING,
        PHASE_SUBMITTING,
        PHASE_ACCEPTED,
        PHASE_FAILED,
        PHASE_CANCELED,
    )


PHASE_IDLE = handoff.PHASE_IDLE
PHASE_PREPARING = handoff.PHASE_PREPARING
PHASE_SUBMITTING = handoff.PHASE_SUBMITTING
PHASE_ACCEPTED = handoff.PHASE_ACCEPTED
PHASE_FAILED = handoff.PHASE_FAILED
PHASE_CANCELED = handoff.PHASE_CANCELED


def _preparing_payload(current, boot_id, moment):
    current = current or {}
    if current.get("attempt_boot") == boot_id:
        raise handoff.AttemptAlreadySpent(
            "this Windows boot's reboot attempt is already spent"
        )
    if (
        current.get("boot_identity") == boot_id
        and current.get("phase") in handoff.ACTIVE_PHASES
    ):
        raise handoff.AttemptAlreadySpent(
            "a reboot handoff is already active for this boot"
        )
    text = _format_moment(moment)
    return handoff.new_state(
        PHASE_PREPARING,
        boot_identity=boot_id,
        attempt_boot=boot_id,
        prepared_at=text,
        updated_at=text,
        previous_boot=current.get("boot_identity"),
    )


def _terminal_payload(current, boot_id, phase, reason, moment):
    current = current or {}
    text = _format_moment(moment)
    return handoff.new_state(
        phase,
        boot_identity=boot_id or current.get("boot_identity"),
        attempt_boot=current.get("attempt_boot") or boot_id,
        prepared_at=current.get("prepared_at"),
        submitted_at=current.get("submitted_at"),
        submitted_at_epoch=current.get("submitted_at_epoch"),
        updated_at=text,
        reason=reason,
        previous_boot=current.get("previous_boot"),
        forced_stops=current.get("forced_stops"),
        recovery=current.get("recovery"),
    )


def _append_forced_stop_payload(current, boot_id, record, recovery, moment):
    current = current or {}
    if current.get("phase") != PHASE_PREPARING:
        raise handoff.HandoffStateError(
            "the preparing phase is not durable; refusing to force-close a worker"
        )
    if boot_id and current.get("boot_identity") != boot_id:
        raise handoff.HandoffStateError(
            "the durable preparing phase belongs to another boot"
        )
    forced = list(current.get("forced_stops") or ())
    forced.append(dict(record))
    recoveries = list(current.get("recovery") or ())
    recoveries.append(dict(recovery))
    return handoff.new_state(
        PHASE_PREPARING,
        boot_identity=boot_id or current.get("boot_identity"),
        attempt_boot=current.get("attempt_boot") or boot_id,
        prepared_at=current.get("prepared_at"),
        submitted_at=current.get("submitted_at"),
        submitted_at_epoch=current.get("submitted_at_epoch"),
        updated_at=_format_moment(moment),
        reason=current.get("reason") or "",
        previous_boot=current.get("previous_boot"),
        forced_stops=forced,
        recovery=recoveries,
    )


def _submitting_payload(current, boot_id, moment):
    current = current or {}
    if current.get("phase") != PHASE_PREPARING:
        raise handoff.HandoffStateError(
            "the preparing phase is not durable; refusing to submit"
        )
    if boot_id and current.get("boot_identity") != boot_id:
        raise handoff.HandoffStateError(
            "the durable preparing phase belongs to another boot"
        )
    if current.get("submitted_at") is not None:
        raise handoff.AttemptAlreadySpent(
            "this Windows boot already submitted a restart request"
        )
    text = _format_moment(moment)
    try:
        epoch = float(moment.timestamp())
    except Exception:
        epoch = None
    return handoff.new_state(
        PHASE_SUBMITTING,
        boot_identity=boot_id or current.get("boot_identity"),
        attempt_boot=current.get("attempt_boot") or boot_id,
        prepared_at=current.get("prepared_at"),
        submitted_at=text,
        submitted_at_epoch=epoch,
        updated_at=text,
        reason="",
        previous_boot=current.get("previous_boot"),
        forced_stops=current.get("forced_stops"),
        recovery=current.get("recovery"),
    )


def _accepted_payload(current, boot_id, outcome, moment):
    current = current or {}
    if current.get("phase") != PHASE_SUBMITTING:
        raise handoff.HandoffStateError(
            "the submitting phase is not durable; keeping the hold"
        )
    return handoff.new_state(
        PHASE_ACCEPTED,
        boot_identity=boot_id or current.get("boot_identity"),
        attempt_boot=current.get("attempt_boot") or boot_id,
        prepared_at=current.get("prepared_at"),
        submitted_at=current.get("submitted_at"),
        submitted_at_epoch=current.get("submitted_at_epoch"),
        updated_at=_format_moment(moment),
        reason=outcome.reason or "request accepted by Windows",
        previous_boot=current.get("previous_boot"),
        forced_stops=current.get("forced_stops"),
        recovery=current.get("recovery"),
    )


def _uncertain_payload(current, boot_id, reason, moment):
    current = current or {}
    return handoff.new_state(
        PHASE_SUBMITTING,
        boot_identity=boot_id or current.get("boot_identity"),
        attempt_boot=current.get("attempt_boot") or boot_id,
        prepared_at=current.get("prepared_at"),
        submitted_at=current.get("submitted_at"),
        submitted_at_epoch=current.get("submitted_at_epoch"),
        updated_at=_format_moment(moment),
        reason=reason or "the restart request result was uncertain",
        previous_boot=current.get("previous_boot"),
        forced_stops=current.get("forced_stops"),
        recovery=current.get("recovery"),
    )


def _reboot_record_terminal(store, boot_id, phase, reason, moment):
    try:
        store.update(
            lambda current: _terminal_payload(
                current, boot_id, phase, reason, moment
            )
        )
        return True
    except Exception as error:
        logger.error(
            f"Planned Windows reboot: could not record the {phase} phase "
            f"({error}). The stale preparing phase still proves no restart "
            "was requested and will be reconciled."
        )
        return False


def _reboot_hold_message(reason: str) -> str:
    return (
        f"Planned Windows reboot: held; {reason}. Check Windows for a blocked "
        "restart, save any other work, and complete a controlled Windows "
        "restart. Do not delete the handoff state; ending the scheduled task "
        "does not cancel a Windows shutdown already requested."
    )


def _reboot_log_unconfirmed(state, moment):
    runtime = _reboot_runtime()
    epoch = state.get("submitted_at_epoch")
    if epoch is None or moment is None:
        return
    try:
        elapsed = moment.timestamp() - float(epoch)
    except Exception:
        return
    if elapsed < 120:
        return
    key = (
        "unconfirmed",
        state.get("boot_identity"),
        state.get("submitted_at_epoch"),
    )
    if key in runtime["unconfirmed_logged"]:
        return
    runtime["unconfirmed_logged"].add(key)
    logger.warning(
        "Planned Windows reboot: reboot unconfirmed; no new Windows boot has "
        "appeared 120 seconds after the restart request was submitted. Starts "
        "stay held with no reissue. Check Windows for a blocked restart, save "
        "any other work, and complete a controlled Windows restart. Do not "
        "delete the handoff state; ending the scheduled task does not cancel "
        "a Windows shutdown already requested."
    )


def _reboot_reconcile_state(store, settings, boot_id, moment):
    """Reconcile the durable document for this boot; return proceed or held."""
    read = store.read()
    if not read.exists:
        return "proceed", None
    if not read.ok:
        reason = (
            "the durable reboot handoff state cannot be read "
            f"({read.reason}) and a restart request may still be pending"
        )
        _reboot_log_state(("corrupt", read.reason), logging.WARNING,
                          _reboot_hold_message(reason))
        return "held", None
    state = read.state
    phase = state.get("phase")
    state_boot = state.get("boot_identity")

    if boot_id is not None and state_boot and state_boot != boot_id:
        # A genuinely different OS boot is the positive new-boot proof.
        text = _format_moment(moment)
        new_state = handoff.new_state(
            PHASE_IDLE,
            boot_identity=boot_id,
            attempt_boot=None,
            updated_at=text,
            reason="new Windows boot confirmed; previous hold cleared",
            previous_boot=state_boot,
            forced_stops=state.get("forced_stops"),
            recovery=state.get("recovery"),
        )
        try:
            store.update(lambda _current: new_state)
            logger.info(
                "Planned Windows reboot: new Windows boot confirmed; the "
                "previous hold is cleared and normal work resumes."
            )
            forced_stops = state.get("forced_stops") or ()
            if forced_stops:
                workers = ", ".join(
                    str(item.get("worker") or "worker")
                    for item in forced_stops
                    if isinstance(item, dict)
                )
                logger.warning(
                    "Planned Windows reboot: the previous boot had forced stop(s) "
                    f"({workers}); preserved partial Clips, CSV events and cleanup "
                    "pending work remain for normal recovery."
                )
            runtime = _reboot_runtime()
            runtime["last_log_key"] = ("new-boot", boot_id)
            return "proceed", new_state
        except Exception as error:
            if phase in handoff.REQUEST_POSSIBLE_PHASES:
                reason = (
                    "the new Windows boot was seen but the previous hold "
                    f"could not be cleared durably ({error})"
                )
                _reboot_log_state(
                    ("new-boot-write-failed", str(error)),
                    logging.WARNING,
                    _reboot_hold_message(reason),
                )
                return "held", state
            logger.warning(
                "Planned Windows reboot: new Windows boot seen; the stale "
                f"handoff state could not be rewritten ({error}). Normal work "
                "resumes."
            )
            return "proceed", state

    if phase == PHASE_PREPARING:
        # A preparing record proves the OS call was never made. Reconcile it
        # to canceled; the boot's attempt stays spent.
        reason = (
            "stale preparing record found; the Windows restart command was "
            "never submitted"
        )
        text = _format_moment(moment)
        try:
            store.update(
                lambda current: _terminal_payload(
                    current,
                    boot_id or (current or {}).get("boot_identity"),
                    PHASE_CANCELED,
                    reason,
                    moment,
                )
            )
        except Exception as error:
            logger.warning(
                "Planned Windows reboot: could not record the stale preparing "
                f"reconciliation ({error}); no restart was requested."
            )
        logger.warning(
            "Planned Windows reboot: reconciled a stale preparing record; no "
            "restart was requested. This boot's attempt remains spent and "
            "ordinary work resumes."
        )
        runtime = _reboot_runtime()
        runtime["last_log_key"] = ("stale-preparing", boot_id, text)
        return "proceed", state

    if phase in handoff.REQUEST_POSSIBLE_PHASES:
        reason = (
            "a Windows restart request may still be in flight from this boot "
            f"(phase {phase})"
        )
        _reboot_log_state(
            ("held", state_boot, phase, state.get("submitted_at_epoch")),
            logging.WARNING,
            _reboot_hold_message(reason),
        )
        _reboot_log_unconfirmed(state, moment)
        return "held", state

    if phase in (PHASE_FAILED, PHASE_CANCELED):
        return "proceed", state
    return "proceed", state


def reboot_startup_check(moment):
    """Reconcile durable state before any normal startup work."""
    settings = _reboot_runtime()["settings"]
    store = handoff.HandoffStateStore()
    boot_id = reboot_boot_identity()
    action, _state = _reboot_reconcile_state(store, settings, boot_id, moment)
    return action


# -- process ownership, stops, verification ----------------------------------


def _reboot_owned_pids():
    pids = set()
    if _recorder is not None:
        child = getattr(_recorder, "_child", None)
        pid = getattr(child, "pid", None)
        if pid is not None:
            pids.add(int(pid))
    if _list_recorder is not None:
        try:
            pid = _list_recorder._pid()
        except Exception:
            pid = None
        if pid is not None:
            pids.add(int(pid))
    if _cleanup_child is not None:
        child = getattr(_cleanup_child, "_child", None)
        pid = getattr(child, "pid", None)
        if pid is not None:
            pids.add(int(pid))
    return pids


def _reboot_preflight_ownership():
    scan = handoff.scan_supported_writers(_reboot_owned_pids())
    if not scan.ok:
        return False, scan.reason
    if scan.independent:
        names = ", ".join(sorted({name for name, _ident in scan.independent}))
        return False, f"an independent supported writer is running ({names})"
    sup = _list_recorder
    if isinstance(sup, ListRecorderSupervisor):
        try:
            running = sup.is_running()
        except Exception:
            running = False
        ident = sup.owned_identity()
        if (
            running
            and ident is not None
            and getattr(ident, "create_time", None) is None
        ):
            return (
                False,
                "the running List Recorder cannot be positively identified "
                "beyond its process id",
            )
    return True, ""


def _reboot_capture_worker_identities():
    identities = []
    rec = _recorder
    if isinstance(rec, Recorder):
        ident = getattr(rec, "_child_identity", None)
        if ident is not None and getattr(ident, "create_time", None) is not None:
            identities.append(ident)
        elif rec.is_running():
            child = getattr(rec, "_child", None)
            ident = handoff.identity_for_handle(child)
            if ident.create_time is None:
                return None, "the running recorder cannot be positively identified"
            identities.append(ident)
    sup = _list_recorder
    if isinstance(sup, ListRecorderSupervisor):
        ident = sup.owned_identity()
        if ident is not None and getattr(ident, "create_time", None) is not None:
            identities.append(ident)
        if sup.is_running():
            tree, problem = sup._tree_identities()
            if tree is None:
                return None, f"the List Recorder's child writers could not be accounted for: {problem}"
            identities.extend(tree)
    cleanup = _cleanup_child
    if isinstance(cleanup, CleanupChild):
        ident = getattr(cleanup, "_child_identity", None)
        if ident is not None and getattr(ident, "create_time", None) is not None:
            identities.append(ident)
        elif cleanup.is_running():
            child = getattr(cleanup, "_child", None)
            ident = handoff.identity_for_handle(child)
            if ident.create_time is None:
                return None, "the running Daily Cleanup cannot be positively identified"
            identities.append(ident)
        try:
            cleanup_running = cleanup.is_running()
        except Exception:
            cleanup_running = False
        if cleanup_running and ident is not None and ident.pid is not None:
            tree, problem = handoff.descendant_identities(ident.pid)
            if tree is None:
                return (
                    None,
                    "the Daily Cleanup's owned tools could not be accounted for: "
                    f"{problem}",
                )
            identities.extend(tree)
    for obs_identity in reboot_owned_obs_identities():
        if (
            getattr(obs_identity, "pid", None) is not None
            and getattr(obs_identity, "create_time", None) is not None
        ):
            identities.append(obs_identity)
    return identities, ""


def _reboot_stop_recording(deadline):
    rec = _recorder
    if rec is None:
        return True, ""
    if isinstance(rec, Recorder):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False, "the cooperative stop budget expired before the recorder stop"
        if not rec.is_running():
            rec.flush_identity()
            return True, ""
        ok = rec.stop_cooperatively(remaining)
        if not ok:
            return False, "the owned recorder did not stop cleanly"
        rec.flush_identity()
        return True, ""
    flush = getattr(rec, "flush_identity", None)
    try:
        running = rec.is_running() is True
    except Exception:
        running = True
    if not running:
        if callable(flush):
            try:
                flush()
            except Exception:
                pass
        return True, ""
    try:
        rec.stop()
    except Exception as error:
        return False, f"the recorder stop failed ({error})"
    try:
        if rec.is_running() is True:
            return False, "the owned recorder is still running"
    except Exception:
        return False, "the recorder stop could not be verified"
    if callable(flush):
        try:
            flush()
        except Exception:
            pass
    return True, ""


def _reboot_stop_list_recorder(deadline):
    sup = _list_recorder
    if sup is None:
        return True, ""
    if isinstance(sup, ListRecorderSupervisor):
        if not sup.is_running():
            return True, ""
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False, "the cooperative stop budget expired before the List Recorder stop"
        return sup.stop_cooperatively(
            remaining, clock=time.monotonic, sleep=time.sleep
        )
    try:
        running = sup.is_running() is True
    except Exception:
        running = True
    if not running:
        return True, ""
    try:
        sup.stop()
    except Exception as error:
        return False, f"the List Recorder stop failed ({error})"
    try:
        if sup.is_running() is True:
            return False, "the List Recorder is still running"
    except Exception:
        return False, "the List Recorder stop could not be verified"
    return True, ""


def _reboot_stop_cleanup(deadline):
    child = _cleanup_child
    if child is None:
        return True, ""
    if isinstance(child, CleanupChild):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False, "the cooperative stop budget expired before the Daily Cleanup stop"
        return child.stop_cooperatively(
            remaining, clock=time.monotonic, sleep=time.sleep
        )
    try:
        running = child.is_running() is True
    except Exception:
        running = True
    if not running:
        return True, ""
    try:
        child.stop()
    except Exception as error:
        return False, f"the Daily Cleanup stop failed ({error})"
    try:
        if child.is_running() is True:
            return False, "the Daily Cleanup is still running"
    except Exception:
        return False, "the Daily Cleanup stop could not be verified"
    return True, ""


def _reboot_stop_broadcast(deadline):
    broadcaster = _broadcaster
    if broadcaster is None:
        return True, ""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return False, "the cooperative stop budget expired before the broadcast stop"
    outcome = {}

    def run_stop():
        try:
            broadcaster.stop()
            outcome["ok"] = True
        except Exception as error:
            outcome["error"] = error

    worker = threading.Thread(
        target=run_stop, name="reboot-broadcast-stop", daemon=True
    )
    worker.start()
    worker.join(max(0.0, remaining))
    if worker.is_alive():
        return (
            False,
            "the broadcast stop did not finish within the cooperative stop budget",
        )
    if "error" in outcome:
        return False, f"the broadcast stop failed ({outcome['error']})"
    try:
        is_live = getattr(broadcaster, "is_live", None)
        if callable(is_live) and is_live() is True:
            return False, "the stream is still live after the broadcast stop"
    except Exception as error:
        return False, f"the stream stop could not be verified ({error})"
    try:
        if reboot_obs_running():
            return False, "OBS is still running after the broadcast stop"
    except Exception as error:
        return False, f"the OBS close could not be verified ({error})"
    return True, ""


def verify_launch_arrangement_restored(display=None, read_size=None):
    """Return True when the screen matches the launch arrangement."""
    if _screen_at_launch is None:
        return False
    rotation, width, height = _screen_at_launch
    try:
        if display is None:
            display = rotatescreen.get_primary_display()
        current_rotation = display.current_orientation
        current_size = (read_size or read_screen_size)()
    except Exception:
        return False
    return current_rotation == rotation and current_size == (width, height)


def _reboot_verify_screen():
    if getattr(config, "screen_fix_enabled", True) is False:
        return True, ""
    try:
        restore_screen_state()
    except Exception as error:
        return False, f"the screen restore failed ({error})"
    if not verify_launch_arrangement_restored():
        return False, "the screen does not match its launch arrangement after restore"
    return True, ""


def _reboot_verify_no_writers(captured):
    rec = _recorder
    if isinstance(rec, Recorder) and rec.is_running():
        return False, "the owned recorder is still running"
    if rec is not None and not isinstance(rec, Recorder):
        try:
            if rec.is_running() is True:
                return False, "the owned recorder is still running"
        except Exception:
            pass
    sup = _list_recorder
    if isinstance(sup, ListRecorderSupervisor) and sup.is_running():
        return False, "the List Recorder is still running"
    cleanup = _cleanup_child
    if isinstance(cleanup, CleanupChild) and cleanup.is_running():
        return False, "the Daily Cleanup is still running"
    if captured:
        gone, reason = handoff.verify_identities_gone(captured)
        if not gone:
            return False, f"an owned writer survived: {reason}"
    scan = handoff.scan_supported_writers(_reboot_owned_pids())
    if not scan.ok:
        return False, scan.reason
    if scan.independent:
        names = ", ".join(sorted({name for name, _ident in scan.independent}))
        return False, f"an independent supported writer is still running ({names})"
    return True, ""


def _reboot_mark_state_defer(key, level, message):
    _reboot_log_state(key, level, message)


def reboot_cycle_check(moment, explicit=False):
    """Run one reboot maintenance check inside a normal monitor cycle.

    Returns ``"proceed"`` for ordinary work or ``"held"`` when starts must stay
    held because a restart request may still be in flight.
    """
    runtime = _reboot_runtime()
    settings = runtime["settings"]
    store = handoff.HandoffStateStore()
    boot_id = reboot_boot_identity()
    action, state = _reboot_reconcile_state(store, settings, boot_id, moment)
    if action == "held":
        return "held"
    if not settings.enabled:
        return "proceed"
    if runtime["disabled_for_run"]:
        return "proceed"
    read = store.read()
    if read.exists and not read.ok:
        # The reconcile above already held this case; be conservative.
        _reboot_mark_state_defer(
            ("corrupt-after", read.reason),
            logging.WARNING,
            _reboot_hold_message(
                f"the durable reboot handoff state cannot be read ({read.reason})"
            ),
        )
        return "held"
    state = read.state if read.ok else state
    if boot_id is None:
        _reboot_mark_state_defer(
            ("no-boot",),
            logging.INFO,
            "Planned Windows reboot: armed; deferring because this Windows "
            "boot identity could not be determined.",
        )
        return "proceed"
    if _attempt_spent(state, boot_id):
        _reboot_mark_state_defer(
            ("spent", boot_id, (state or {}).get("phase")),
            logging.INFO,
            "Planned Windows reboot: held; this Windows boot's one reboot "
            f"attempt is already spent ({(state or {}).get('phase')}).",
        )
        return "proceed"
    uptime = reboot_uptime_seconds(moment)
    if uptime is None:
        _reboot_mark_state_defer(
            ("no-uptime",),
            logging.INFO,
            "Planned Windows reboot: armed; deferring because Windows uptime "
            "could not be determined.",
        )
        return "proceed"
    if not planned_reboot.is_due(settings, uptime):
        remaining_hours = max(
            0.0, planned_reboot.due_after_seconds(settings) - uptime
        ) / 3600.0
        _reboot_mark_state_defer(
            ("not-due",),
            logging.INFO,
            "Planned Windows reboot: armed; Windows uptime is below the "
            f"minimum of {planned_reboot.format_after_days(settings)} day(s) "
            f"(due in about {remaining_hours:.1f} hour(s)).",
        )
        return "proceed"
    if not planned_reboot.in_maintenance_window(moment, settings):
        _reboot_mark_state_defer(
            ("outside-window",),
            logging.INFO,
            "Planned Windows reboot: due, deferring because the local clock is "
            f"outside the maintenance window(s) "
            f"{planned_reboot.windows_text(settings)}; waiting for the next "
            "eligible window.",
        )
        return "proceed"
    _valid, allowed, reason, _schedule = reboot_schedule_decision(
        moment, settings
    )
    if not allowed:
        _reboot_mark_state_defer(
            ("schedule", reason),
            logging.INFO,
            f"Planned Windows reboot: due, deferring because {reason}.",
        )
        return "proceed"
    if not reboot_interactive():
        _reboot_mark_state_defer(
            ("not-interactive",),
            logging.WARNING,
            "Planned Windows reboot: due, deferring because this is not a "
            "visible interactive Windows run.",
        )
        return "proceed"
    ok, preflight_reason = _reboot_preflight_ownership()
    if not ok:
        _reboot_mark_state_defer(
            ("preflight", preflight_reason),
            logging.WARNING,
            "Planned Windows reboot: due, deferring because "
            f"{preflight_reason}.",
        )
        return "proceed"
    probe_ok, probe_reason = store.probe()
    if not probe_ok:
        _reboot_mark_state_defer(
            ("state-probe", probe_reason),
            logging.WARNING,
            "Planned Windows reboot: due, deferring because "
            f"{probe_reason}.",
        )
        return "proceed"
    return _reboot_attempt_handoff(moment, explicit, settings, boot_id, store)


_reboot_force_runtime = {}


def reboot_owned_obs_identities():
    """Return positive identities of OBS processes this Automator started."""
    broadcaster = _broadcaster
    if broadcaster is None:
        return ()
    getter = getattr(broadcaster, "owned_obs_identities", None)
    if callable(getter):
        try:
            return tuple(
                item
                for item in getter()
                if item is not None and getattr(item, "pid", None) is not None
            )
        except Exception:
            return ()
    raw = getattr(broadcaster, "_owned_obs_identities", ())
    return tuple(
        item
        for item in raw or ()
        if item is not None and getattr(item, "pid", None) is not None
    )


def _reboot_step_kind(step_label):
    text = str(step_label or "").lower()
    if "list recorder" in text:
        return "list_recorder"
    if "cleanup" in text:
        return "cleanup"
    if "broadcast" in text or "obs" in text:
        return "broadcast"
    if "recorder" in text:
        return "recorder"
    return ""


def _reboot_positive_identity(identity):
    if not isinstance(identity, handoff.ProcessIdentity):
        return None, "the worker has no positive process identity"
    if identity.pid is None:
        return None, "the worker has no process id"
    if identity.create_time is None:
        return None, "the worker cannot be positively identified beyond its process id"
    return identity, ""


def _reboot_recorder_identity(worker):
    if worker is None:
        return None, "no owned recorder is present"
    try:
        running = worker.is_running() is True
    except Exception:
        running = False
    if not running:
        return None, "the owned recorder is not running"
    identity = None
    if isinstance(worker, Recorder):
        identity = getattr(worker, "_child_identity", None)
        if identity is None:
            child = getattr(worker, "_child", None)
            if child is not None:
                identity = handoff.identity_for_handle(child)
    else:
        getter = getattr(worker, "owned_identity", None)
        if callable(getter):
            try:
                identity = getter()
            except Exception:
                identity = None
        if identity is None:
            identity = getattr(worker, "_child_identity", None)
    return _reboot_positive_identity(identity)


def _reboot_list_recorder_identity(worker):
    if worker is None:
        return None, "no owned List Recorder is present"
    if isinstance(worker, ListRecorderSupervisor) and worker.is_adopted():
        return (
            None,
            "the adopted List Recorder was not started by this Automator and "
            "cannot be force-closed; it must stop cooperatively",
        )
    if getattr(worker, "_adopted", None) is not None:
        return (
            None,
            "the adopted List Recorder cannot be force-closed; it must stop "
            "cooperatively",
        )
    try:
        running = worker.is_running() is True
    except Exception:
        running = False
    if not running:
        return None, "the owned List Recorder is not running"
    identity = None
    getter = getattr(worker, "owned_identity", None)
    if callable(getter):
        try:
            identity = getter()
        except Exception:
            identity = None
    if identity is None:
        identity = getattr(worker, "_child_identity", None)
    return _reboot_positive_identity(identity)


def _reboot_cleanup_identity(worker):
    if worker is None:
        return None, "no owned Daily Cleanup is present"
    try:
        running = worker.is_running() is True
    except Exception:
        running = False
    if not running:
        return None, "the owned Daily Cleanup is not running"
    identity = None
    getter = getattr(worker, "owned_identity", None)
    if callable(getter):
        try:
            identity = getter()
        except Exception:
            identity = None
    if identity is None:
        identity = getattr(worker, "_child_identity", None)
    return _reboot_positive_identity(identity)


def _reboot_capture_descendants(identity):
    if identity is None or identity.pid is None:
        return [], ""
    return handoff.descendant_identities(identity.pid)


def _reboot_force_record(
    kind, step_label, worker, identity, descendants, moment
):
    children = [item.as_dict() for item in descendants]
    identity_dict = identity.as_dict()
    if kind == "recorder":
        detail_getter = getattr(worker, "forced_stop_interruption", None)
        try:
            detail = detail_getter() if callable(detail_getter) else {}
        except Exception:
            detail = {}
        recovery_text = (
            "the interrupted Clip is preserved for normal recovery and may be "
            "incomplete; no clean close or CSV event is fabricated, and the "
            "last complete CSV and durable confirmed events are retained"
        )
    elif kind == "list_recorder":
        detail_getter = getattr(worker, "forced_stop_interruption", None)
        try:
            detail = (
                detail_getter(tuple(descendants))
                if callable(detail_getter)
                else {}
            )
        except Exception:
            detail = {}
        recovery_text = (
            "open List Clips may be incomplete and are preserved for normal "
            "recovery; confirmed CSV events stay durable and the last complete "
            "CSV is retained; no safe-stop acknowledgment or CSV row is "
            "fabricated"
        )
    elif kind == "cleanup":
        detail_getter = getattr(worker, "forced_stop_interruption", None)
        try:
            detail = detail_getter() if callable(detail_getter) else {}
        except Exception:
            detail = {}
        recovery_text = (
            "Daily Cleanup was force-closed only at a proved recoverable "
            "boundary; pending status and Originals are preserved and a hand "
            "run can recover the day; no Recording Day completion, new cleanup "
            "offer, or recycle authority is created"
        )
    else:
        detail = {"obs": "owned OBS process"}
        recovery_text = (
            "the owned OBS process was force-closed; no manually started or "
            "foreign OBS process is touched"
        )
    recovery = {
        "worker": step_label,
        "kind": kind,
        "identity": identity_dict,
        "children": children,
        "detail": detail,
        "work_needing_recovery": recovery_text,
    }
    record = {
        "worker": step_label,
        "kind": kind,
        "identity": identity_dict,
        "children": children,
        "forced_at": _format_moment(moment),
        "work_needing_recovery": recovery_text,
        "detail": detail,
    }
    return record, recovery


def _reboot_force_terminate(identities, deadline):
    """Terminate exact owned identities and verify each one actually left."""
    pending = []
    for identity in identities:
        status, reason = handoff.identity_status(identity)
        if status == "gone":
            continue
        if status != "live":
            return False, reason
        pending.append(identity)
    if not pending:
        return True, ""
    # Ask every exact process to stop first, then use the force call only for
    # something that is still positively live inside the bounded budget.
    for identity in reversed(pending):
        ok, reason = handoff.terminate_identity(identity, force=False)
        if not ok and reason != "gone":
            return False, f"{identity.describe()} could not be terminated: {reason}"

    grace_deadline = min(deadline, time.monotonic() + 1.0)
    while True:
        remaining = []
        for identity in pending:
            status, reason = handoff.identity_status(identity)
            if status == "gone":
                continue
            if status != "live":
                return False, reason
            remaining.append(identity)
        if not remaining:
            return True, ""
        if time.monotonic() >= grace_deadline:
            pending = remaining
            break
        time.sleep(0.1)

    for identity in reversed(pending):
        ok, reason = handoff.terminate_identity(identity, force=True)
        if not ok and reason != "gone":
            return False, f"{identity.describe()} could not be force-closed: {reason}"

    while True:
        remaining = []
        for identity in pending:
            status, reason = handoff.identity_status(identity)
            if status == "gone":
                continue
            if status != "live":
                return False, reason
            remaining.append(identity)
        if not remaining:
            return True, ""
        if time.monotonic() >= deadline:
            names = ", ".join(item.describe() for item in remaining[:3])
            return (
                False,
                f"the 30-second forced-stop budget expired with surviving owned "
                f"writer(s): {names}",
            )
        time.sleep(0.1)


def _reboot_clear_forced_worker(kind, worker, identity):
    if kind == "recorder":
        finisher = getattr(worker, "finish_forced_stop", None)
        if callable(finisher):
            finisher()
        else:
            for attr in ("_child", "_child_identity"):
                if hasattr(worker, attr):
                    try:
                        setattr(worker, attr, None)
                    except Exception:
                        pass
        if not isinstance(worker, Recorder) and hasattr(worker, "running"):
            try:
                setattr(worker, "running", False)
            except Exception:
                pass
    elif kind == "list_recorder":
        finisher = getattr(worker, "finish_forced_stop", None)
        if callable(finisher):
            finisher()
        if not isinstance(worker, ListRecorderSupervisor) and hasattr(
            worker, "running"
        ):
            try:
                setattr(worker, "running", False)
            except Exception:
                pass
    elif kind == "cleanup":
        finisher = getattr(worker, "finish_forced_stop", None)
        if callable(finisher):
            finisher()
        else:
            for attr in ("_child", "_child_identity"):
                if hasattr(worker, attr):
                    try:
                        setattr(worker, attr, None)
                    except Exception:
                        pass
        if not isinstance(worker, CleanupChild) and hasattr(worker, "running"):
            try:
                setattr(worker, "running", False)
            except Exception:
                pass
    elif kind == "broadcast":
        broadcaster = _broadcaster
        forget = getattr(broadcaster, "forget_owned_obs_identity", None)
        if callable(forget):
            try:
                forget(identity)
            except Exception:
                pass


def reboot_force_close_hung_workers(step_label, deadline):
    """Bounded, positively identified forced stop of one hung owned worker.

    Returns ``(forced, reason)``. This never kills a foreign, manually started,
    adopted, uncertain, or unproved worker, never fabricates a clean-close
    acknowledgment, and writes the interrupted work durably before any
    termination.
    """
    context = _reboot_force_runtime or {}
    store = context.get("store")
    boot_id = context.get("boot_id")
    moment = context.get("moment")
    settings = context.get("settings")
    if store is None:
        return False, "no reboot handoff context is active for a forced stop"
    if settings is not None and not settings.force_hung_workers:
        return (
            False,
            "WINDOWS_REBOOT_FORCE_HUNG_WORKERS is off, so a clean stop is required",
        )
    kind = _reboot_step_kind(step_label)
    if kind == "recorder":
        worker = _recorder
        identity, problem = _reboot_recorder_identity(worker)
    elif kind == "list_recorder":
        worker = _list_recorder
        identity, problem = _reboot_list_recorder_identity(worker)
    elif kind == "cleanup":
        worker = _cleanup_child
        identity, problem = _reboot_cleanup_identity(worker)
    elif kind == "broadcast":
        worker = _broadcaster
        identities = reboot_owned_obs_identities()
        live_owned = []
        for candidate in identities:
            checked, check_problem = _reboot_positive_identity(candidate)
            if checked is None:
                return False, check_problem
            status, _reason = handoff.identity_status(checked)
            if status == "unknown":
                return False, _reason
            if status != "gone":
                live_owned.append(checked)
        if not live_owned:
            return (
                False,
                "no positively owned OBS process remains that may be force-closed; "
                "a manually started or foreign OBS is never terminated",
            )
        identity = live_owned[0]
        problem = ""
    else:
        return False, f"unknown worker step '{step_label}'"
    if identity is None:
        return False, problem
    if time.monotonic() >= deadline:
        return False, "the 30-second forced-stop budget expired"
    status, status_reason = handoff.identity_status(identity)
    if status == "unknown":
        return False, f"ownership proof is unavailable: {status_reason}"

    def run_force():
        with contextlib.ExitStack() as stack:
            if kind == "cleanup":
                eligibility = stack.enter_context(
                    handoff.worker_force_eligibility(
                        "daily_cleanup",
                        identity,
                        day_folder=getattr(worker, "_day_folder", None),
                    )
                )
                eligible, eligibility_reason = eligibility
                if not eligible:
                    return False, eligibility_reason
            if status == "gone":
                descendants, tree_problem = _reboot_capture_descendants(identity)
                if descendants is None:
                    return False, tree_problem
                gone, gone_reason = handoff.verify_identities_gone(descendants)
                if not gone:
                    return False, f"an owned child writer survived: {gone_reason}"
                _reboot_clear_forced_worker(kind, worker, identity)
                return True, ""
            descendants, tree_problem = _reboot_capture_descendants(identity)
            if descendants is None:
                return False, tree_problem
            record, recovery = _reboot_force_record(
                kind, step_label, worker, identity, descendants, moment
            )
            try:
                store.update(
                    lambda current: _append_forced_stop_payload(
                        current, boot_id, record, recovery, moment
                    )
                )
            except Exception as error:
                return (
                    False,
                    "the interrupted work could not be recorded durably before "
                    f"termination ({error}); the worker was not force-closed",
                )
            # Recheck the exact process and its owned children after the
            # durable record and just before the first termination call.
            recheck, recheck_reason = handoff.identity_status(identity)
            if recheck == "unknown":
                return False, f"ownership proof became unavailable: {recheck_reason}"
            if recheck == "gone":
                gone, gone_reason = handoff.verify_identities_gone(descendants)
                if not gone:
                    return False, f"an owned child writer survived: {gone_reason}"
                _reboot_clear_forced_worker(kind, worker, identity)
                return True, ""
            later_descendants, later_problem = _reboot_capture_descendants(identity)
            if later_descendants is None:
                return False, later_problem
            known = {(item.pid, item.create_time) for item in descendants}
            combined = list(descendants)
            for child in later_descendants:
                key = (child.pid, child.create_time)
                if key not in known:
                    known.add(key)
                    combined.append(child)
            descendants = combined
            if kind == "recorder":
                preparer = getattr(worker, "prepare_forced_stop", None)
                if callable(preparer):
                    try:
                        preparer()
                    except Exception as error:
                        logger.warning(
                            "Planned Windows reboot: could not persist the "
                            f"recorder's interrupted attempt status ({error})."
                        )
            if time.monotonic() >= deadline:
                return False, "the 30-second forced-stop budget expired"
            targets = list(descendants) + [identity]
            ok, terminate_reason = _reboot_force_terminate(targets, deadline)
            if not ok:
                return False, terminate_reason
            _reboot_clear_forced_worker(kind, worker, identity)
            logger.warning(
                f"Planned Windows reboot: forced stop completed for {step_label} "
                f"({identity.describe()}); work needing recovery: "
                f"{recovery.get('work_needing_recovery', '')}."
            )
            return True, ""

    forced, reason = run_force()
    if forced:
        return True, ""
    logger.warning(
        f"Planned Windows reboot: forced stop of {step_label} was not used: "
        f"{reason}."
    )
    return False, reason


def _reboot_attempt_handoff(moment, explicit, settings, boot_id, store):
    runtime = _reboot_runtime()
    try:
        store.update(
            lambda current: _preparing_payload(current, boot_id, moment)
        )
    except handoff.AttemptAlreadySpent:
        _reboot_mark_state_defer(
            ("spent", boot_id),
            logging.INFO,
            "Planned Windows reboot: held; this Windows boot's one reboot "
            "attempt is already spent.",
        )
        return "proceed"
    except Exception as error:
        runtime["disabled_for_run"] = True
        runtime["last_log_key"] = ("preparing-write-failed",)
        logger.warning(
            "Planned Windows reboot: off for this run; the preparing phase "
            f"could not be recorded durably ({error}). No restart was "
            "requested and ordinary work continues."
        )
        return "proceed"

    text = _format_moment(moment)
    logger.info(
        f"Planned Windows reboot: preparing (phase preparing; local {text}; "
        f"boot {boot_id}). New work, launches and reconnects are blocked."
    )
    runtime["last_log_key"] = ("preparing", boot_id, text)
    deadline = time.monotonic() + 90.0
    _reboot_force_runtime.clear()
    _reboot_force_runtime.update(
        {
            "store": store,
            "boot_id": boot_id,
            "moment": moment,
            "settings": settings,
        }
    )
    try:
        ok, reason = _reboot_preflight_ownership()
        if not ok:
            raise _HandoffFailure("failed", reason)
        captured, problem = _reboot_capture_worker_identities()
        if captured is None:
            raise _HandoffFailure("failed", problem)
        steps = (
            ("recorder stop", _reboot_stop_recording),
            ("List Recorder stop", _reboot_stop_list_recorder),
            ("Daily Cleanup stop", _reboot_stop_cleanup),
            ("broadcast stop", _reboot_stop_broadcast),
        )
        failures = []
        for label, step in steps:
            if time.monotonic() >= deadline and not settings.force_hung_workers:
                raise _HandoffFailure(
                    "canceled",
                    "the 90-second cooperative stop budget expired",
                )
            ok, reason = step(deadline)
            if not ok:
                failures.append((label, reason))
        if failures and settings.force_hung_workers:
            # At most 30 more seconds after the cooperative stop failed.
            force_deadline = time.monotonic() + 30.0
            remaining_failures = []
            for label, reason in failures:
                forced, forced_reason = reboot_force_close_hung_workers(
                    label, force_deadline
                )
                if forced:
                    continue
                if forced_reason and forced_reason not in reason:
                    reason = f"{reason}; {forced_reason}"
                remaining_failures.append((label, reason))
            failures = remaining_failures
        if failures:
            message = "; ".join(
                f"{label} failed: {reason}" for label, reason in failures
            )
            raise _HandoffFailure("failed", message)
        ok, reason = _reboot_verify_no_writers(captured)
        if not ok:
            raise _HandoffFailure("failed", reason)
        ok, reason = _reboot_verify_screen()
        if not ok:
            raise _HandoffFailure("failed", reason)

        # Immediate recheck of clock/window, Schedule, boot identity, ownership
        # and every stop proof before crossing the durable submitting boundary.
        now = _reboot_current_moment(moment, explicit)
        current_boot = reboot_boot_identity()
        if current_boot is None or current_boot != boot_id:
            raise _HandoffFailure(
                "canceled",
                "the Windows boot identity changed or became unknown during "
                "preparation",
            )
        if not planned_reboot.in_maintenance_window(now, settings):
            raise _HandoffFailure(
                "canceled", "the maintenance window expired during preparation"
            )
        uptime = reboot_uptime_seconds(now)
        if uptime is None or not planned_reboot.is_due(settings, uptime):
            raise _HandoffFailure(
                "canceled",
                "Windows uptime could not be confirmed as due during preparation",
            )
        _valid, allowed, sched_reason, _schedule = reboot_schedule_decision(
            now, settings
        )
        if not allowed:
            raise _HandoffFailure(
                "canceled",
                f"the Schedule no longer permits a reboot: {sched_reason}",
            )
        ok, reason = _reboot_preflight_ownership()
        if not ok:
            raise _HandoffFailure("canceled", reason)
        ok, reason = _reboot_verify_no_writers(captured)
        if not ok:
            raise _HandoffFailure("canceled", reason)
        ok, reason = _reboot_verify_screen()
        if not ok:
            raise _HandoffFailure("failed", reason)
    except KeyboardInterrupt:
        _reboot_record_terminal(
            store,
            boot_id,
            PHASE_CANCELED,
            "canceled by user before the restart request was submitted",
            moment,
        )
        logger.info(
            "Planned Windows reboot: canceled by user before submission; "
            "using the normal stop. No restart was requested."
        )
        raise
    except _HandoffFailure as failure:
        _reboot_record_terminal(
            store, boot_id, failure.phase, failure.reason, moment
        )
        logger.warning(
            f"Planned Windows reboot: {failure.phase} before submission: "
            f"{failure.reason}. No restart was requested; ordinary work "
            "resumes from the observed state on this boot."
        )
        return "proceed"
    except Exception as error:
        _reboot_record_terminal(
            store, boot_id, PHASE_FAILED, f"preparation fault: {error}", moment
        )
        logger.error(
            f"Planned Windows reboot: preparation failed ({error}). No restart "
            "was requested; ordinary work resumes on this boot."
        )
        return "proceed"
    finally:
        _reboot_force_runtime.clear()

    submit_moment = _reboot_current_moment(moment, explicit)
    try:
        store.update(
            lambda current: _submitting_payload(
                current, boot_id, submit_moment
            )
        )
    except Exception as error:
        _reboot_record_terminal(
            store,
            boot_id,
            PHASE_FAILED,
            f"the submitting phase could not be recorded durably ({error})",
            submit_moment,
        )
        logger.error(
            "Planned Windows reboot: the submitting phase could not be written "
            "durably; no restart request was made. Ordinary work resumes."
        )
        return "proceed"

    submit_text = _format_moment(submit_moment)
    logger.info(
        "Planned Windows reboot: submitting `shutdown.exe /r /t 0` "
        f"(phase submitting; local {submit_text})."
    )
    try:
        outcome = reboot_run_restart_command()
    except Exception as error:
        outcome = RestartRequestResult(
            "uncertain",
            f"the Windows restart command result was ambiguous ({error})",
        )
    if outcome.kind == "accepted":
        try:
            store.update(
                lambda current: _accepted_payload(
                    current, boot_id, outcome, submit_moment
                )
            )
        except Exception as error:
            logger.warning(
                "Planned Windows reboot: Windows accepted the request but the "
                f"accepted phase could not be recorded ({error}); the durable "
                "submitting record still holds all affected starts."
            )
        logger.info(
            "Planned Windows reboot: request accepted by Windows (exit code 0); "
            "a zero exit acknowledges the request, not a completed restart. "
            "Waiting for the new Windows boot with starts held."
        )
        return "held"
    if outcome.kind == "failed":
        _reboot_record_terminal(
            store, boot_id, PHASE_FAILED, outcome.reason, submit_moment
        )
        logger.warning(
            "Planned Windows reboot: definite no-request result: "
            f"{outcome.reason}. Ordinary work resumes on this boot."
        )
        return "proceed"
    try:
        store.update(
            lambda current: _uncertain_payload(
                current, boot_id, outcome.reason, submit_moment
            )
        )
    except Exception as error:
        logger.warning(
            "Planned Windows reboot: the uncertain result could not be updated "
            f"({error}); the durable submitting record still holds starts."
        )
    logger.warning(
        "Planned Windows reboot: restart request result is uncertain: "
        f"{outcome.reason}. Starts stay held because Windows may still restart; "
        "no second request will be made."
    )
    return "held"


# ==============================================================================
# MAIN LOOP
# ==============================================================================

# Last scale factor logged by the monitor cycle. Kept at module level so the
# "only log when it changes" behaviour survives the move of the cycle body
# into a reusable function.
_last_scale_factor = None


def has_room_to_launch(schedule, moment) -> bool:
    """Return True when a launch started now still fits in the Allowed Period.

    The guard is off (always True) when there is no schedule. With a schedule,
    True means the period still covers ``moment`` plus ``LAUNCH_TIMEOUT``, so a
    Setup Sequence started now will not be followed by a Shutdown seconds
    later. The caller supplies ``moment``; this helper never reads the clock.
    """
    if schedule is None:
        return True
    return schedule.is_allowed(moment + datetime.timedelta(seconds=LAUNCH_TIMEOUT))


def run_monitor_cycle(schedule, moment=None, dry_run=False):
    """Run exactly one monitor cycle.

    A cycle is the smallest repeatable unit of work the monitor performs. It
    holds the schedule gate, the screen guard, and the window management. It
    never sleeps ``MONITOR_INTERVAL`` and never exits the process; the outer
    :func:`main` loop sleeps between cycles.

    The List Recorder is kept alive at the very top, beside the recording
    update, so Suspend, no Schedule file, and any Recording Mode leave it
    running and the window job never waits on it.

    Recording is updated next, before the schedule gate and every early return,
    so Long-living keeps recording while the automator is in Suspend. The
    recording decision is independent of the windows and of any window work
    that follows.

    Broadcasting is checked twice: the stream is stopped in the schedule gate's
    outside-the-period branch, before Telegram is shut down, and the stream is
    updated right after the screen fix, before any Telegram work. The gate ends
    the cycle, and the resolution may change in the same cycle a stream starts,
    so one call cannot sit in both places.

    The schedule gate sits just below the recording update, before the scale
    refresh, the screen guard, and any window work:

    * inside an Allowed Period → behave exactly as before,
    * outside every Allowed Period → perform a Shutdown when the Primary
      Window is running (the proven hard kill; the Target Window closes with
      it) and skip the rest of this cycle (Suspend).

    A launch guard sits just below the gate: inside an Allowed Period that ends
    within the launch window (``LAUNCH_TIMEOUT``) and with the Primary Window
    absent, the cycle waits quietly instead of starting a Setup Sequence it
    would have to tear down seconds later. The wait skips the screen guard and
    all window work; the next cycle re-checks the clock.

    The Telegram program file is checked just below the launch guard, before
    the process check. While the resolved path is not an existing file every
    window action is refused (the cycle returns after the screen fix and the
    stream update); the Shutdown above still runs, and recording and the List
    Recorder are untouched.

    ``moment`` is the local clock reading used by the gate. When it is
    ``None`` the current time is read here; the schedule checker itself never
    reads the clock.

    In a dry run (``dry_run=True``) the cycle runs the screen fix (unless the
    Screen Fix Switch is off), closes a running Primary Window for a fresh start
    (returning ``None`` so the next cycle relaunches it), and on a fresh start
    runs the setup up to the second click only. A finished rehearsal returns
    ``"rehearsed"``; a closed schedule gate returns ``"blocked"``. Normal
    operation always returns ``None``.
    """
    global _last_scale_factor

    explicit_moment = moment is not None
    if moment is None:
        moment = datetime.datetime.now()

    # The planned Windows reboot check runs before any normal work in a real
    # run. Rehearsals never check or request a reboot. A same-boot hold skips
    # every normal action and waits visibly for the operator or a new boot.
    if not dry_run:
        try:
            reboot_action = reboot_cycle_check(moment, explicit=explicit_moment)
        except KeyboardInterrupt:
            raise
        except Exception as error:
            logger.error(
                f"Unexpected problem while checking the planned Windows "
                f"reboot: {error}"
            )
            reboot_action = "proceed"
        if reboot_action == "held":
            return "held"

    # The List Recorder is kept alive at the very top of the cycle, beside the
    # recording update and before the schedule gate: Suspend, no Schedule file,
    # and any Recording Mode all leave it running.
    keep_list_recorder_alive()

    # Recording comes first, before the schedule gate and every early return:
    # Long-living must keep recording while the automator is in Suspend.
    update_recording(moment, schedule, dry_run)

    # The finished day is offered to the cleanup beside the recording update:
    # the gate below ends the cycle for a Follow-schedule period, so this is
    # where the moment "the clock just left the last Time Range" is still
    # visible. It never waits on the cleanup.
    hand_off_finished_day(moment, schedule, dry_run)

    # Schedule gate: Suspend (and Shutdown when needed) outside allowed hours.
    if schedule is not None and not schedule.is_allowed(moment):
        # The stream stops before Telegram does: the period is over, and this
        # also cleans up a stream left behind by a crashed run. The gate ends
        # the cycle, so the stop has to sit here and not after the screen fix.
        stop_broadcast()
        if is_telegram_running():
            logger.info("Outside the allowed period; shutting down Telegram.")
            kill_telegram()
        else:
            logger.debug("Outside the allowed period; Telegram is not running.")
        return "blocked" if dry_run else None

    # Launch guard: near the end of an Allowed Period, wait quietly rather than
    # launch Telegram only to shut it down seconds later. Only the launch (with
    # the Primary Window absent) is guarded; a running window is left alone.
    # ``telegram_running`` is remembered so the process check is not repeated.
    telegram_running = None
    if schedule is not None and not has_room_to_launch(schedule, moment):
        if not is_telegram_running():
            logger.info(
                "Allowed period ends within the launch window; waiting quietly "
                "instead of launching Telegram."
            )
            return
        telegram_running = True

    # The Telegram program file is checked here, after the gate and the launch
    # guard and before the process check: while it is missing, every window
    # action is refused. The screen fix and the stream below still run, and so
    # do recording and the List Recorder — none of them reads this path.
    window_work_allowed = check_telegram_program()

    # Re-read scale factor each cycle; only log when it changes
    config.refresh_scale_factor()
    if config.scale_factor != _last_scale_factor:
        logger.info(f"Scale Factor: {config.scale_factor}")
        _last_scale_factor = config.scale_factor

    # Fix the screen (Rotation and Resolution) before any window work. With the
    # Screen Fix switch off the screen is an Unmanaged Screen: it is not read,
    # not warned about, not turned, and no size tool runs.
    if config.screen_fix_enabled:
        ensure_correct_screen(
            config.screen_resolution,
            config.screen_rotation,
            rotatescreen.get_primary_display(),
            set_screen_size,
            read_screen_size,
            read_screen_mode_list,
        )

    # The stream is checked after the screen fix and before any Telegram work:
    # the resolution may have changed in this very cycle, and a live picture
    # should not jump. This is the only place a stream is started; both early
    # returns above (the gate and the launch guard) start nothing.
    update_broadcast(moment, schedule, dry_run)

    # A missing program refuses all window work, and the cycle ends here: no
    # process check follows, and nothing above this line is undone.
    if not window_work_allowed:
        return

    if telegram_running is None:
        telegram_running = is_telegram_running()

    if not telegram_running:
        logger.warning(f"Process {telegram_process_name()} not found. Initiating setup sequence...")

        # 1. Launch Telegram
        if not launch_telegram():
            logger.error("Failed to launch Telegram. Re-checking in next cycle.")
            return

        # 2. Automate Telegram window (resize, clicks)
        if not perform_telegram_actions(dry_run=dry_run):
            logger.error("Failed to complete Telegram actions. Re-checking in next cycle.")
            return

        if dry_run:
            logger.info(
                "Dry run: rehearsal finished — the first two clicks were performed; "
                "stopping before the third click and skipping all second-window work."
            )
            return "rehearsed"

        # 3. Setup Second Window
        if not setup_second_window():
            logger.warning("Secondary window not found after setup. Killing Telegram and waiting %d seconds before retry...", config.kill_cooldown_seconds)
            kill_telegram()
            time.sleep(config.kill_cooldown_seconds)
            return

        logger.info("Setup sequence completed successfully. Entering monitoring mode.")

    else:
        if dry_run:
            # A rehearsal needs a fresh start (the clicks only run then);
            # close the running Primary Window and try again next cycle.
            logger.info(
                "Dry run: Telegram is running; closing it for a fresh rehearsal."
            )
            kill_telegram()
            return

        # Telegram IS running. A window minimized to the tray is hidden, so
        # targeting it fails; bring it back on screen first.
        primary_window, restored = ensure_primary_window()
        if primary_window is None:
            # The window may be starting, or the app may be in a state where
            # Windows lists no window for it: the Click Retry below decides.
            logger.debug(
                "Telegram is running but its window is not on screen."
            )
        elif restored:
            # Back from the tray (or the taskbar): the Click Targets assume the
            # fixed working size, so put it back before any click can run.
            try:
                resize_primary_window(primary_window)
            except Exception as error:
                logger.warning(f"Could not resize the Telegram window: {error}")

        # Now we must verify the second window is also present.
        # If it's missing, re-run the Click Sequence up to the retry limit.
        windows = gw.getWindowsWithTitle(config.second_window_title)
        if not windows:
            logger.warning(f"Telegram is running but secondary window '{config.second_window_title}' is missing.")
            retry_count = 0
            while retry_count < config.second_window_retry_limit:
                logger.info(f"Click Retry attempt {retry_count + 1}/{config.second_window_retry_limit}")
                perform_click_sequence()
                time.sleep(config.click_retry_interval)
                windows = gw.getWindowsWithTitle(config.second_window_title)
                if windows:
                    logger.info(f"Target window found after {retry_count + 1} attempt(s).")
                    break
                retry_count += 1

            if not windows:
                logger.warning("Click Retry limit exhausted. Initiating Recovery...")
                kill_telegram()
                time.sleep(config.kill_cooldown_seconds)
                return
            else:
                # Window found after retry, apply size/position settings
                if not setup_second_window():
                    logger.warning("Failed to setup second window after click retry.")


def run_dry_run(schedule):
    """Run the rehearsal until it is done, then stop with a summary.

    One rehearsal per run: the screen fix runs for real (unless the Screen Fix
    Switch is off), Telegram is closed first when already running, then launched
    and resized, and the first two clicks are performed for real. The third
    click (the one that opens the Target Window) and every second-window action
    are skipped. Outside the allowed hours nothing is rehearsed. Telegram is
    left running.
    """
    logger.info(
        "Dry run: real actions until the second click; the third click and all "
        "second-window work are skipped."
    )

    while True:
        outcome = run_monitor_cycle(schedule, dry_run=True)

        if outcome == "rehearsed":
            logger.info(
                "Dry run complete: Telegram was launched and resized and the first "
                "two clicks were performed. Telegram is left running; the third "
                "click and the second window were skipped on purpose."
            )
            return

        if outcome == "blocked":
            logger.info(
                "Dry run: outside the allowed period; nothing was rehearsed."
            )
            return

        time.sleep(MONITOR_INTERVAL)


def main():
    logger.info("Starting Telegram Monitor Service...")
    schedule = validate_schedule_at_startup()

    # Verification only: report what OBS says, then leave. Logging is already
    # configured, so the report lands on the console and in the log file like
    # everything else. Nothing else runs — no DPI setup, no screen work, no
    # recording, no broadcaster, no Telegram — and given both flags the check
    # wins over the rehearsal.
    if check_obs_requested(sys.argv[1:]):
        raise SystemExit(print_obs_check(schedule))

    dry_run = dry_run_requested(sys.argv[1:])

    guard = None
    if not dry_run:
        guard = handoff.SingleInstanceGuard.acquire()
        if guard is None:
            logger.error(
                "Another Telegram Monitor Service is already running on this "
                "machine; refusing to start a second copy."
            )
            return 1
    try:
        return _run_automator(schedule, dry_run)
    finally:
        if guard is not None:
            guard.release()


def _run_automator(schedule, dry_run):
    set_dpi_awareness()
    log_startup_locations()
    log_recording_startup()
    if not dry_run:
        log_reboot_startup()
        # Before any normal startup work, honor a same-boot hold from an
        # accepted/uncertain restart request or reconcile a stale preparing
        # record. A true new boot clears the hold and lets normal startup run.
        while True:
            try:
                moment = _reboot_current_moment(datetime.datetime.now(), False)
                if reboot_startup_check(moment) == "proceed":
                    break
                time.sleep(MONITOR_INTERVAL)
            except KeyboardInterrupt:
                logger.info("Monitor Service stopped by user.")
                return 0

    # One line about the Screen Fix Switch, in place of the old Launch
    # Arrangement line. With the switch on it also reads the user's own screen
    # settings here, before the first monitor cycle and its screen fix, so the
    # way out can put them back exactly; with it off that reading never happens.
    log_screen_fix_startup()

    # Broadcasting announces the Broadcast Switch and opens OBS; the List
    # Recorder Switch line follows it, and both sit before the rehearsal branch
    # so a rehearsal reads the same switches as a real run.
    prepare_broadcast(dry_run)
    log_list_recorder_startup()
    prepare_list_recorder(dry_run)

    if dry_run:
        try:
            run_dry_run(schedule)
        except KeyboardInterrupt:
            logger.info("Dry run stopped by user.")
        finally:
            # A rehearsal runs the screen fix for real too, so the screen goes
            # back the way it was found on the way out — unless the Screen Fix
            # switch is off, when the run never touched the screen at all.
            if config.screen_fix_enabled:
                restore_screen_state()
        return

    while True:
        try:
            # Re-read the schedule every cycle so an edit applies within a cycle
            schedule = load_live_schedule(schedule)
            run_monitor_cycle(schedule)

            # Sleep until the next check
            time.sleep(MONITOR_INTERVAL)

        except KeyboardInterrupt:
            logger.info("Monitor Service stopped by user.")
            # The helper first: it may own several recorder children and may
            # need up to ten seconds, then the automator's own recording, then
            # the cleanup, then the stream and OBS. The screen goes back in
            # every case, even when a second Ctrl+C cuts the shutdown short:
            # the user asked for their machine back. With the Screen Fix switch
            # off the screen was never touched, so it is not put back either.
            try:
                stop_list_recorder()
                stop_recording()
                stop_cleanup()
                stop_broadcast()
            finally:
                if config.screen_fix_enabled:
                    restore_screen_state()
            break
        except Exception as e:
            logger.error(f"Unexpected error in main loop: {e}")
            time.sleep(MONITOR_INTERVAL)

if __name__ == "__main__":
    raise SystemExit(main() or 0)
