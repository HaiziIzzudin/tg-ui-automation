"""Bounded private diagnostic logs for real Android cleanup runs.

Readiness is console-only and calls none of this. Each real run writes one
invocation-specific UTF-8 log under private app state, so concurrent runs
cannot rotate each other's file, and old invocation logs are pruned to a fixed
count.
"""

import datetime
import logging
import logging.handlers
import os
import sys
import uuid
from typing import Optional

from . import logging_setup

STATE_PARTS = (".local", "state", "tg-ui-automation", "cleanup")
LOG_DIR_NAME = "logs"
LOG_PREFIX = "cleanup-"
MAX_LOG_BYTES = 5 * 1024 * 1024
BACKUP_COUNT = 2
MAX_LOG_FILES = 20


def state_dir_for(home: str) -> str:
    return os.path.join(home, *STATE_PARTS)


def log_dir_for(home: str) -> str:
    return os.path.join(state_dir_for(home), LOG_DIR_NAME)


def level_for(name: str) -> int:
    return getattr(logging, str(name).upper(), logging.INFO)


def _new_log_path(log_dir: str, *, now=None, pid=None, token=None) -> str:
    moment = datetime.datetime.now(datetime.timezone.utc) if now is None else now
    stamp = moment.strftime("%Y%m%dT%H%M%SZ")
    process = os.getpid() if pid is None else pid
    unique = uuid.uuid4().hex[:8] if token is None else token
    return os.path.join(log_dir, f"{LOG_PREFIX}{stamp}-{process}-{unique}.log")


def _prune_old_logs(log_dir: str) -> None:
    try:
        names = [
            entry.name
            for entry in os.scandir(log_dir)
            if entry.is_file() and entry.name.startswith(LOG_PREFIX)
        ]
    except OSError:
        return
    if len(names) <= MAX_LOG_FILES:
        return
    paths = [os.path.join(log_dir, name) for name in names]
    paths.sort(key=lambda path: (os.path.getmtime(path), path))
    for path in paths[: len(paths) - MAX_LOG_FILES]:
        try:
            os.remove(path)
        except OSError:
            pass


def configure_android_logging(
    *,
    home: Optional[str] = None,
    level: int = logging.INFO,
    tag: str = "termux_daily_cleanup",
    now=None,
    pid=None,
    token=None,
) -> str:
    """Install one bounded private file logger and return its log path."""
    base = os.path.expanduser("~") if home is None else home
    folder = log_dir_for(base)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    path = _new_log_path(folder, now=now, pid=pid, token=token)
    root = logging.getLogger()
    root.setLevel(level)
    formatter = logging.Formatter(logging_setup.LOG_FORMAT)
    handler = logging.handlers.RotatingFileHandler(
        path,
        maxBytes=MAX_LOG_BYTES,
        backupCount=BACKUP_COUNT,
        encoding="utf-8",
    )
    handler.setFormatter(formatter)
    handler._log_setup_tag = tag
    root.addHandler(handler)
    _prune_old_logs(folder)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path
