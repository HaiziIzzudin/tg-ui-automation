"""Bounded private Android run logs."""
import logging
import logging.handlers
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import termux_logging


@pytest.fixture(autouse=True)
def clean_root_logger():
    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    root.handlers = []
    yield
    for handler in list(root.handlers):
        handler.close()
    root.handlers = saved_handlers
    root.setLevel(saved_level)


def test_log_lives_in_private_state_not_in_the_day_folder(tmp_path):
    day = tmp_path / "day"
    day.mkdir()
    path = termux_logging.configure_android_logging(home=tmp_path / "home")
    assert Path(path).is_file()
    assert not str(Path(path).resolve()).lower().startswith(
        str(day.resolve()).lower()
    )
    assert (tmp_path / "home" / ".local" / "state" / "tg-ui-automation" /
            "cleanup" / "logs") in Path(path).parents


def test_log_is_utf8_and_capped(tmp_path):
    path = termux_logging.configure_android_logging(
        home=tmp_path / "home", level=logging.INFO
    )
    logging.getLogger("termux_test").info("علياء Алиф")
    for handler in logging.getLogger().handlers:
        handler.flush()
    controls = [
        h for h in logging.getLogger().handlers
        if isinstance(h, logging.handlers.RotatingFileHandler)
    ]
    assert len(controls) == 1
    assert controls[0].maxBytes == termux_logging.MAX_LOG_BYTES
    assert controls[0].backupCount >= 0
    assert controls[0].encoding == "utf-8"
    assert "علياء Алиф" in Path(path).read_text(encoding="utf-8")


def test_invocation_log_names_are_unique(tmp_path):
    first = termux_logging.configure_android_logging(home=tmp_path / "h1")
    logging.getLogger().handlers.clear()
    second = termux_logging.configure_android_logging(home=tmp_path / "h1")
    assert first != second


def test_only_bounded_number_of_old_logs_kept(tmp_path):
    log_dir = Path(termux_logging.log_dir_for(tmp_path / "home"))
    log_dir.mkdir(parents=True)
    for index in range(termux_logging.MAX_LOG_FILES + 5):
        (log_dir / f"cleanup-old-{index:03d}.log").write_text("old")
    termux_logging.configure_android_logging(home=tmp_path / "home")
    kept = list(log_dir.glob("cleanup-*.log"))
    assert len(kept) <= termux_logging.MAX_LOG_FILES
