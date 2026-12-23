"""Human-facing terminal accents for the supported Windows commands.

Color is an output concern and never belongs in a shared message, a log file, a
day note, a saved report, a CSV file or machine-readable output.  Everything in
this module therefore styles text only at the final step before a real console
receives it.  Each destination stream is asked separately whether it is an
interactive console, so redirecting one stream leaves the other one free to use
color.

The Windows package Colorama prepares the console once via
``just_fix_windows_console()``.  That call must happen before a logging handler
or any other code binds the console streams.  A nonempty ``NO_COLOR`` process
setting switches both streams back to plain text.  On every non-Windows
platform, and when Colorama is not installed, this module is a quiet plain-text
no-op.
"""

from __future__ import annotations

import logging
import os
import re
import sys

GREEN = "green"
YELLOW = "yellow"
RED = "red"

try:
    import colorama as _colorama
except Exception:  # pragma: no cover - Android and other non-Windows bundles
    _colorama = None

if _colorama is not None:
    from colorama import Fore, Style

    _CODES = {
        GREEN: Fore.GREEN,
        YELLOW: Fore.YELLOW,
        RED: Fore.RED,
    }
    _RESET = Style.RESET_ALL
else:  # pragma: no cover - only used on a Windows install missing Colorama
    _CODES = {}
    _RESET = ""


# Only status/severity labels are matched, never ordinary prose or paths.  Red
# rules come first so "not ready" wins over the bare word "ready" when both
# begin at different places, and ties prefer the earlier (more specific) rule.
_RULES = (
    (RED, re.compile(r"\bnot ready\b", re.IGNORECASE)),
    (RED, re.compile(r"^Invalid input:")),
    (RED, re.compile(r"^Could not plan\b")),
    (RED, re.compile(r"^Blocked:")),
    (RED, re.compile(r"^Day complete:\s+NO\b")),
    (RED, re.compile(r"^OBS program:\s+not found\b")),
    (RED, re.compile(r"^OBS stream:\s+could not be asked\b")),
    (RED, re.compile(r"\bis not a folder\b")),
    (RED, re.compile(r"^Error:")),
    (YELLOW, re.compile(r"^Held\b")),
    (YELLOW, re.compile(r"(?<= - )HELD$")),
    (YELLOW, re.compile(r"^held:")),
    (YELLOW, re.compile(r"(?<= )Held(?=:)")),
    (YELLOW, re.compile(r"^Partial preview:")),
    (YELLOW, re.compile(r"^Partial:")),
    (YELLOW, re.compile(r"^Warning:")),
    (YELLOW, re.compile(r"^WARNING\b")),
    (YELLOW, re.compile(r"^Stopped appearance:")),
    (YELLOW, re.compile(r"^Cancelled:")),
    (YELLOW, re.compile(r"^OBS password:\s+not set\b")),
    (YELLOW, re.compile(r"^OBS running:\s+no\b")),
    (YELLOW, re.compile(r"^Would be live now:\s+no\b")),
    (YELLOW, re.compile(r"^Unfinished:")),
    (YELLOW, re.compile(r"^Left behind:")),
    (YELLOW, re.compile(r"^Kept on purpose:")),
    (YELLOW, re.compile(r"\bis still growing\b")),
    (YELLOW, re.compile(r"\d+ file\(s\) left behind\.")),
    (GREEN, re.compile(r"^Ready\b")),
    (GREEN, re.compile(r"(?<=: )ready\b", re.IGNORECASE)),
    (GREEN, re.compile(r"^Day complete:\s+yes\b")),
    (GREEN, re.compile(r"^Done:")),
    (GREEN, re.compile(r"^Moved\b")),
    (GREEN, re.compile(r"^Sent folder to recycle bin:")),
    (GREEN, re.compile(r"^OBS program:\s+found\b")),
    (GREEN, re.compile(r"^OBS password:\s+set\b")),
    (GREEN, re.compile(r"^OBS running:\s+yes\b")),
    (GREEN, re.compile(r"^OBS stream:\s+(?:live|idle|reconnecting|unknown)\b")),
    (GREEN, re.compile(r"^Would be live now:\s+yes\b")),
    (GREEN, re.compile(r"\bcompleted successfully\b")),
    (GREEN, re.compile(r"^List Recording started\b")),
    (GREEN, re.compile(r"^List Recorder (?:started|restarted)\b")),
    (GREEN, re.compile(r"^The Stream List is answering again\.")),
    (GREEN, re.compile(r"^Dry run complete\b")),
)


def _has_os_stream(stream) -> bool:
    if stream is None:
        return False
    try:
        stream.fileno()
    except Exception:
        return False
    return True


def prepare_console() -> None:
    """Enable Windows console color before any console stream is bound.

    A process with no real console streams (for example a test capture object
    with no file descriptor) has nothing for Colorama to prepare, so the call
    is skipped instead of letting Colorama wrap the in-memory stream.
    """
    if sys.platform != "win32" or _colorama is None:
        return
    if not any(_has_os_stream(stream) for stream in (sys.stdout, sys.stderr)):
        return
    try:
        _colorama.just_fix_windows_console()
    except Exception:
        pass


def _unwrap(stream):
    """Return the stream underneath a Colorama old-console wrapper, if any."""
    if _colorama is not None and isinstance(stream, _colorama.ansitowin32.AnsiToWin32):
        return getattr(stream, "wrapped", stream)
    return stream


def supports_color(stream) -> bool:
    """Answer whether *stream* is an interactive Windows console allowed color."""
    if sys.platform != "win32" or _colorama is None:
        return False
    if os.environ.get("NO_COLOR", "") != "":
        return False
    if stream is None:
        return False
    target = _unwrap(stream)
    try:
        if getattr(target, "closed", False):
            return False
    except Exception:
        return False
    try:
        if not target.isatty():
            return False
    except Exception:
        return False
    if os.environ.get("TERM", "").strip().lower() == "dumb":
        return False
    return True


def style(text: str, color: str, stream) -> str:
    """Wrap *text* in one accent and reset immediately, when allowed."""
    if not text or not supports_color(stream):
        return text
    code = _CODES.get(color)
    if not code:
        return text
    return code + text + _RESET


def _colorize_body(body: str, stream) -> str:
    indent_length = len(body) - len(body.lstrip(" \t"))
    indent, body = body[:indent_length], body[indent_length:]
    pieces = []
    search = 0
    length = len(body)
    while search < length:
        best_match = None
        best_color = None
        for color, pattern in _RULES:
            match = pattern.search(body, search)
            if match is None:
                continue
            if best_match is None or match.start() < best_match.start():
                best_match = match
                best_color = color
        if best_match is None:
            pieces.append(body[search:])
            break
        if best_match.start() > search:
            pieces.append(body[search:best_match.start()])
        pieces.append(style(best_match.group(0), best_color, stream))
        search = best_match.end()
    return indent + "".join(pieces)


def colorize_text(text: str, stream) -> str:
    """Color status labels in plain human-facing text for *stream*."""
    if not text or not supports_color(stream) or "\x1b[" in text:
        return text
    pieces = []
    for line in text.splitlines(keepends=True):
        if line.endswith("\r\n"):
            body, ending = line[:-2], "\r\n"
        elif line.endswith("\n") or line.endswith("\r"):
            body, ending = line[:-1], line[-1]
        else:
            body, ending = line, ""
        pieces.append(_colorize_body(body, stream) + ending)
    return "".join(pieces)


def colorize_log_line(text: str, levelname: str, stream) -> str:
    """Color the log level label and any status label in a console log line."""
    if not text or not supports_color(stream):
        return text
    label = f"[{levelname}]"
    level_color = None
    if levelname in ("WARNING", "WARN"):
        level_color = YELLOW
    elif levelname in ("ERROR", "CRITICAL"):
        level_color = RED
    index = text.find(label)
    if index == -1:
        if level_color is not None:
            return style(text, level_color, stream)
        return colorize_text(text, stream)
    prefix = text[:index]
    colored_label = (
        style(label, level_color, stream) if level_color is not None else label
    )
    rest = text[index + len(label):]
    return prefix + colored_label + colorize_text(rest, stream)


class ColorConsoleHandler(logging.StreamHandler):
    """A StreamHandler that colors only labels on an interactive console."""

    def __init__(self, stream=None, formatter=None):
        super().__init__(stream)
        self._plain_formatter = formatter or logging.Formatter(
            "%(asctime)s [%(levelname)s] %(message)s"
        )
        self.setFormatter(self._plain_formatter)

    def format(self, record):
        text = self._plain_formatter.format(record)
        try:
            return colorize_log_line(text, record.levelname, self.stream)
        except Exception:
            return text


def make_console_handler(stream=None, formatter=None):
    """Return a console handler that stays plain when the stream is redirected."""
    return ColorConsoleHandler(stream, formatter)
