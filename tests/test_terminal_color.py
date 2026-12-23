"""Terminal color behavior across the supported Windows commands."""

import io
import logging
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import logging_setup
from core import terminal_color

GREEN = "\x1b[32m"
YELLOW = "\x1b[33m"
RED = "\x1b[31m"
RESET = "\x1b[0m"


class FakeStream(io.StringIO):
    def __init__(self, tty=True):
        super().__init__()
        self._tty = tty

    def isatty(self):
        return self._tty


class FakeOsStream:
    def __init__(self):
        self.writes = []

    def fileno(self):
        return 1

    def write(self, text):
        self.writes.append(text)

    def flush(self):
        pass

    def isatty(self):
        return True


@pytest.fixture
def bare_root_logger():
    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    for handler in list(root.handlers):
        handler.close()
    root.handlers = []
    root.setLevel(logging.NOTSET)
    yield root
    for handler in list(root.handlers):
        handler.flush()
        handler.close()
    root.handlers = saved_handlers
    root.setLevel(saved_level)


@pytest.fixture(autouse=True)
def clean_no_color(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("TERM", raising=False)


class TestCapabilityDetection:
    def test_tty_stream_is_colored_and_redirected_stream_is_plain(self):
        console = FakeStream(tty=True)
        redirected = FakeStream(tty=False)

        assert GREEN in terminal_color.colorize_text("Ready to clean.", console)
        assert "\x1b[" not in terminal_color.colorize_text(
            "Ready to clean.", redirected
        )
        assert "\x1b[" not in terminal_color.colorize_text(
            "Ready to clean.", None
        )

    def test_closed_stream_is_plain(self):
        stream = FakeStream(tty=True)
        stream.close()
        assert not terminal_color.supports_color(stream)
        assert "\x1b[" not in terminal_color.colorize_text(
            "Ready to clean.", stream
        )

    @pytest.mark.parametrize("value", ["1", "true", "anything"])
    def test_nonempty_no_color_disables_both_streams(self, monkeypatch, value):
        monkeypatch.setenv("NO_COLOR", value)
        out = FakeStream(tty=True)
        err = FakeStream(tty=True)
        assert "\x1b[" not in terminal_color.colorize_text("Ready.", out)
        assert "\x1b[" not in terminal_color.colorize_text(
            "Invalid input: bad", err
        )
        assert "\x1b[" not in terminal_color.colorize_log_line(
            "2024-01-01 [ERROR] Invalid input: bad", "ERROR", err
        )

    def test_empty_no_color_does_not_disable_color(self, monkeypatch):
        monkeypatch.setenv("NO_COLOR", "")
        assert GREEN in terminal_color.colorize_text(
            "Ready to clean.", FakeStream(tty=True)
        )

    def test_dumb_term_is_plain(self, monkeypatch):
        monkeypatch.setenv("TERM", "dumb")
        assert "\x1b[" not in terminal_color.colorize_text(
            "Ready to clean.", FakeStream(tty=True)
        )

    def test_status_labels_are_accented_and_reset_immediately(self):
        console = FakeStream(tty=True)
        assert terminal_color.colorize_text("Ready to clean.", console) == (
            GREEN + "Ready" + RESET + " to clean."
        )
        assert terminal_color.colorize_text(
            "Day complete:   yes.", console
        ) == GREEN + "Day complete:   yes" + RESET + "."
        assert terminal_color.colorize_text(
            "Held:  1 clip(s) not moved.", console
        ) == YELLOW + "Held" + RESET + ":  1 clip(s) not moved."
        assert terminal_color.colorize_text(
            "Blocked: nothing was moved.", console
        ) == RED + "Blocked:" + RESET + " nothing was moved."
        assert terminal_color.colorize_text(
            "Recording tool: not ready.", console
        ) == "Recording tool: " + RED + "not ready" + RESET + "."

    def test_ordinary_progress_and_debug_stay_plain(self):
        console = FakeStream(tty=True)
        for line in (
            "Starting Telegram Monitor Service...",
            "Poll interval: 5 seconds; Clip length: 900 seconds.",
            "Stream List address: http://127.0.0.1:8479/",
            "Day summary",
            "  Files fixed:    0",
        ):
            assert terminal_color.colorize_text(line, console) == line
        assert terminal_color.colorize_log_line(
            "2024-01-01 10:00:00,000 [INFO] Starting service.",
            "INFO",
            console,
        ) == "2024-01-01 10:00:00,000 [INFO] Starting service."
        assert terminal_color.colorize_log_line(
            "2024-01-01 10:00:00,000 [DEBUG] Poll finished.",
            "DEBUG",
            console,
        ) == "2024-01-01 10:00:00,000 [DEBUG] Poll finished."


class TestLoggingHandlers:
    def test_warning_and_error_level_labels_are_colored_on_console_only(
        self, tmp_path, monkeypatch, bare_root_logger
    ):
        console = FakeStream(tty=True)
        monkeypatch.setattr(sys, "stdout", console)
        log_path = tmp_path / "cleanup.log"
        logging_setup.configure_logging(
            str(log_path), level=logging.INFO, tag="color_test"
        )

        logging.getLogger("color").warning("Disk space is tight.")
        logging.getLogger("color").error("The day was refused.")
        logging.getLogger("color").info("Day complete:   yes.")

        output = console.getvalue()
        assert YELLOW + "[WARNING]" + RESET in output
        assert RED + "[ERROR]" + RESET in output
        assert GREEN + "Day complete:   yes" + RESET in output
        assert "[INFO]" in output and "\x1b[32m[INFO]" not in output

        written = log_path.read_text(encoding="utf-8")
        assert "\x1b" not in written
        assert "[WARNING]" in written and "[ERROR]" in written

    def test_redirected_console_writes_plain_console_and_plain_file(
        self, tmp_path, monkeypatch, bare_root_logger
    ):
        console = FakeStream(tty=False)
        monkeypatch.setattr(sys, "stdout", console)
        log_path = tmp_path / "cleanup.log"
        logging_setup.configure_logging(
            str(log_path), level=logging.INFO, tag="plain_test"
        )
        logging.getLogger("plain").warning("not ready")
        logging.getLogger("plain").error("Blocked: no input")

        assert "\x1b" not in console.getvalue()
        assert "\x1b" not in log_path.read_text(encoding="utf-8")

    def test_console_handler_keeps_record_message_plain(self):
        console = FakeStream(tty=True)
        handler = terminal_color.make_console_handler(
            console,
            logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"),
        )
        record = logging.LogRecord(
            "x",
            logging.ERROR,
            __file__,
            1,
            "Day complete:   NO",
            (),
            None,
        )
        rendered = handler.format(record)
        assert RED + "[ERROR]" + RESET in rendered
        assert RED + "Day complete:   NO" + RESET in rendered
        assert record.getMessage() == "Day complete:   NO"
        assert "\x1b" not in record.getMessage()

    def test_list_recorder_stderr_logging_colors_only_console(
        self, tmp_path, monkeypatch, bare_root_logger
    ):
        import record_streams

        console = FakeStream(tty=True)
        monkeypatch.setattr(record_streams.sys, "stderr", console)
        monkeypatch.setattr(
            record_streams, "LOG_FILENAME", str(tmp_path / "record.log")
        )
        root = logging.getLogger()
        for handler in list(root.handlers):
            handler.close()
        root.handlers = []
        root.setLevel(logging.NOTSET)
        record_streams.configure_logging("INFO")
        logging.getLogger("record_color").warning("Stream List is unreadable.")
        logging.getLogger("record_color").info("List Recording started for Alice.")

        output = console.getvalue()
        assert YELLOW + "[WARNING]" + RESET in output
        assert GREEN + "List Recording started" + RESET in output
        assert "\x1b" not in (
            tmp_path / "record.log"
        ).read_text(encoding="utf-8")

    def test_prepare_console_calls_colorama_before_use(self, monkeypatch):
        calls = []

        class FakeColorama:
            @staticmethod
            def just_fix_windows_console():
                calls.append("fixed")

        monkeypatch.setattr(terminal_color, "_colorama", FakeColorama)
        monkeypatch.setattr(terminal_color.sys, "platform", "win32")
        monkeypatch.setattr(terminal_color.sys, "stdout", FakeOsStream())
        monkeypatch.setattr(terminal_color.sys, "stderr", None)
        terminal_color.prepare_console()
        assert calls == ["fixed"]


class TestLegacySorterOutput:
    def test_invalid_input_is_red_on_console_and_plain_when_redirected(
        self, tmp_path
    ):
        import sort_legacy_participant_recordings as sorter

        missing = tmp_path / "missing"
        console_err = FakeStream(tty=True)
        plain_out = FakeStream(tty=False)
        code = sorter.main([str(missing)], stdout=plain_out, stderr=console_err)
        assert code == 2
        assert RED + "Invalid input:" + RESET in console_err.getvalue()
        assert "\x1b" not in plain_out.getvalue()

        plain_out = FakeStream(tty=False)
        plain_err = FakeStream(tty=False)
        code = sorter.main([str(missing)], stdout=plain_out, stderr=plain_err)
        assert code == 2
        assert "\x1b" not in plain_err.getvalue()

    def test_stdout_and_stderr_are_detected_independently(self, tmp_path):
        import sort_legacy_participant_recordings as sorter

        (tmp_path / "A_240101_120000.mp4").write_bytes(b"")
        tty_out = FakeStream(tty=True)
        plain_err = FakeStream(tty=False)
        code = sorter.main(
            [str(tmp_path)],
            stdin=io.StringIO("no\n"),
            stdout=tty_out,
            stderr=plain_err,
            interactive=True,
        )
        assert code == 0
        assert "\x1b[" in tty_out.getvalue()
        assert "\x1b" not in plain_err.getvalue()

    def test_approval_prompt_and_warning_stay_plain_when_status_is_colored(
        self, tmp_path
    ):
        import sort_legacy_participant_recordings as sorter

        (tmp_path / "A_240101_120000.mp4").write_bytes(b"")
        console = FakeStream(tty=True)
        code = sorter.main(
            [str(tmp_path)],
            stdin=io.StringIO("no\n"),
            stdout=console,
            stderr=FakeStream(tty=True),
            interactive=True,
        )
        output = console.getvalue()
        assert code == 0
        assert "\x1b[" in output  # the summary's labels are colored
        assert (
            "Before moving, stop any recorder or cleanup using either root. "
            "Keep the archive offline while files are being moved.\n"
        ) in output
        assert (
            "Move these 1 clips? Type MOVE to continue. Anything else cancels. "
        ) in output
        assert YELLOW + "Cancelled:" + RESET in output
        # The prompt itself appears exactly, without escape bytes.
        assert (
            "Move these 1 clips? Type MOVE to continue. Anything else cancels. "
            in output
        )

    def test_shared_renderer_has_no_escape_codes(self, tmp_path):
        from core.legacy_plan import build_plan
        from core.legacy_preview import render_summary

        plan = build_plan(
            source_root=str(tmp_path),
            output_root=str(tmp_path),
            gap_minutes=360,
            candidates=(),
            exclusions=(),
        )
        assert "\x1b" not in render_summary(plan, show_files=True)


class TestDailyCleanupOutput:
    def test_check_colors_ready_label_on_console_and_log_stays_plain(
        self, tmp_path, monkeypatch, bare_root_logger
    ):
        import daily_cleanup

        class FakeReadiness:
            ready = True
            lines = ("Recording tool: ready. ffmpeg is available.",)

        class FakeEngine:
            def __init__(self, *args, **kwargs):
                pass

            def check_readiness(self):
                return FakeReadiness()

        console = FakeStream(tty=True)
        monkeypatch.setattr(sys, "stdout", console)
        monkeypatch.setattr(
            daily_cleanup,
            "log_file_path",
            lambda: str(tmp_path / "cleanup.log"),
        )
        monkeypatch.setattr(daily_cleanup, "DayCleanup", FakeEngine)
        assert daily_cleanup.main(["--check"]) == 0
        output = console.getvalue()
        assert GREEN + "ready" + RESET in output
        assert GREEN + "Ready" + RESET in output
        assert "\x1b" not in (
            tmp_path / "cleanup.log"
        ).read_text(encoding="utf-8")

    def test_check_colors_not_ready_refusal_red(
        self, tmp_path, monkeypatch, bare_root_logger
    ):
        import daily_cleanup

        class FakeReadiness:
            ready = False
            lines = ("Recording tool: not ready. ffmpeg was not found.",)

        class FakeEngine:
            def __init__(self, *args, **kwargs):
                pass

            def check_readiness(self):
                return FakeReadiness()

        console = FakeStream(tty=True)
        monkeypatch.setattr(sys, "stdout", console)
        monkeypatch.setattr(
            daily_cleanup,
            "log_file_path",
            lambda: str(tmp_path / "cleanup.log"),
        )
        monkeypatch.setattr(daily_cleanup, "DayCleanup", FakeEngine)
        assert daily_cleanup.main(["--check"]) == 1
        output = console.getvalue()
        assert RED + "not ready" + RESET in output
        assert RED + "Not ready" + RESET in output

    def test_print_result_colors_complete_and_unfinished_endings(
        self, tmp_path, monkeypatch, bare_root_logger
    ):
        import daily_cleanup
        from core.cleanup_engine import DayResult, EXIT_COMPLETE, EXIT_STOPPED

        # ``not ready`` is red wherever it appears, including the ending reason.

        console = FakeStream(tty=True)
        monkeypatch.setattr(sys, "stdout", console)
        logging_setup.configure_logging(
            str(tmp_path / "cleanup.log"), level=logging.INFO, tag="daily_result"
        )
        daily_cleanup.print_result(
            DayResult(exit_code=EXIT_COMPLETE, summary=None)
        )
        daily_cleanup.print_result(
            DayResult(exit_code=EXIT_STOPPED, summary=None, reason="not ready")
        )
        output = console.getvalue()
        assert GREEN + "Day complete:   yes" + RESET in output
        assert RED + "Day complete:   NO" + RESET in output
        assert RED + "not ready" + RESET in output

    def test_outcome_direct_fallback_keeps_routing_and_colors_labels(
        self, monkeypatch
    ):
        import daily_cleanup

        class DisabledLogger:
            def info(self, message):
                pass

            def isEnabledFor(self, level):
                return False

        console = FakeStream(tty=True)
        monkeypatch.setattr(daily_cleanup, "logger", DisabledLogger())
        monkeypatch.setattr(sys, "stdout", console)
        daily_cleanup._outcome("Day complete:   yes.")
        assert console.getvalue() == GREEN + "Day complete:   yes" + RESET + ".\n"


class TestOldRecordingsMover:
    def test_help_stays_plain_even_on_a_console(self, monkeypatch):
        import move_old_recordings

        console = FakeStream(tty=True)
        monkeypatch.setattr(sys, "stdout", console)
        assert move_old_recordings.main(["--help"]) == 0
        text = console.getvalue()
        assert text.startswith("Usage: python move_old_recordings.py")
        assert "\x1b" not in text

    def test_success_summary_colored_but_report_and_log_stay_plain(
        self, tmp_path, monkeypatch, bare_root_logger
    ):
        import move_old_recordings

        old = tmp_path / "old"
        old.mkdir()
        (old / "20200105_090000.mp4").write_bytes(b"clip")
        console = FakeStream(tty=True)
        monkeypatch.setattr(sys, "stdout", console)
        log_path = tmp_path / "move.log"
        monkeypatch.setattr(
            move_old_recordings,
            "configure_logging",
            lambda: logging_setup.configure_logging(
                str(log_path), level=logging.INFO, tag="move_color_test"
            ),
        )
        assert move_old_recordings.main([str(old)]) == 0

        output = console.getvalue()
        assert GREEN + "Moved" + RESET in output
        report = (old / move_old_recordings.REPORT_FILENAME).read_text(
            encoding="utf-8"
        )
        assert "\x1b" not in report
        assert "\x1b" not in log_path.read_text(encoding="utf-8")
        assert "MOVED" in report


class TestAndroidAndHelpers:
    def test_terminal_module_imports_without_colorama_on_android(self):
        code = (
            "import sys\n"
            "sys.platform = 'android'\n"
            "import core.terminal_color as color\n"
            "assert not color.supports_color(sys.stdout)\n"
            "assert color.colorize_text('Ready to clean.', None) == 'Ready to clean.'\n"
            "print('ok')\n"
        )
        completed = subprocess.run(
            [sys.executable, "-S", "-c", code],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        assert completed.returncode == 0, completed.stderr
        assert completed.stdout == "ok\n"
        assert completed.stderr == ""
        assert "\x1b" not in completed.stdout

    def test_prepare_console_emits_nothing_when_redirected(self):
        completed = subprocess.run(
            [
                sys.executable,
                "-c",
                "from core import terminal_color; "
                "terminal_color.prepare_console()",
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        assert completed.returncode == 0, completed.stderr
        assert completed.stdout == ""
        assert completed.stderr == ""

    def test_redirected_legacy_sorter_script_has_no_escape_codes(self, tmp_path):
        (tmp_path / "A_240101_120000.mp4").write_bytes(b"")
        script = ROOT / "sort_legacy_participant_recordings.py"
        completed = subprocess.run(
            [sys.executable, str(script), "--preview", str(tmp_path)],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        assert completed.returncode == 0, completed.stderr
        assert "\x1b" not in completed.stdout
        assert "\x1b" not in completed.stderr
