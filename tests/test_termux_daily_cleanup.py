"""The manual Daily Cleanup entry on simulated native Android Termux."""
import importlib.util
import json
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def load_daily_cleanup(platform):
    saved = sys.platform
    sys.platform = platform
    try:
        spec = importlib.util.spec_from_file_location(
            "daily_cleanup_" + platform, ROOT / "daily_cleanup.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.platform = saved


@pytest.fixture
def android_entry(tmp_path, monkeypatch):
    module = load_daily_cleanup("android")
    home = tmp_path / "home"
    settings = home / ".config" / "tg-ui-automation" / "cleanup.json"
    monkeypatch.setattr(module, "settings_file_path", lambda: str(settings))
    monkeypatch.setattr(module, "home_directory", lambda: str(home))
    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    root.handlers = []
    yield module, home, settings
    for handler in list(root.handlers):
        handler.close()
    root.handlers = saved_handlers
    root.setLevel(saved_level)


def write_settings(settings_path, data):
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(json.dumps(data), encoding="utf-8")


def day_folder(tmp_path):
    folder = tmp_path / "Recordings-20260105"
    folder.mkdir()
    return folder


class TestAndroidImportAndHelp:
    def test_import_on_android_has_no_windows_imports_and_no_side_effects(
        self, tmp_path
    ):
        home = tmp_path / "home"
        env = dict(os.environ)
        env["HOME"] = str(home)
        env["USERPROFILE"] = str(home)
        code = (
            "import sys; sys.platform = 'android'\n"
            "import daily_cleanup\n"
            "blocked = ['dotenv', 'psutil', 'core.config', "
            "'core.cleanup_engine', 'core.cleanup_gate']\n"
            "bad = [name for name in blocked if name in sys.modules]\n"
            "assert not bad, bad\n"
            "print('ok')\n"
        )
        completed = subprocess.run(
            [sys.executable, "-S", "-c", code],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        assert completed.returncode == 0, completed.stderr
        assert completed.stdout.strip() == "ok"
        assert not home.exists()

    def test_help_works_without_settings_or_media_tools(
        self, android_entry, capsys
    ):
        module, home, settings = android_entry
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text("{broken json", encoding="utf-8")
        with pytest.raises(SystemExit) as stopped:
            module.main(["--help"])
        assert stopped.value.code == 0
        printed = capsys.readouterr().out
        assert "--check" in printed
        assert "--check-cleanup" in printed
        assert "$HOME/tg-ui-automation/daily_cleanup.py" in printed
        assert "tg-ui-automation-staging" in printed
        assert "YYYYMMDD" not in printed
        assert "D:\\Recordings" not in printed

    def test_direct_script_help_runs_with_no_third_party_packages(
        self, tmp_path
    ):
        env = dict(os.environ)
        env["HOME"] = str(tmp_path / "home")
        env["USERPROFILE"] = str(tmp_path / "home")
        env["PATH"] = ""
        script = (
            "import runpy, sys; sys.platform = 'android'; sys.argv = "
            f"['daily_cleanup.py', '--help']; "
            f"runpy.run_path({str(ROOT / 'daily_cleanup.py')!r}, run_name='__main__')"
        )
        completed = subprocess.run(
            [sys.executable, "-S", "-c", script],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        assert completed.returncode == 0, completed.stderr
        assert "--check" in completed.stdout
        assert not (tmp_path / "home").exists()

    def test_syntax_error_exits_two_before_reading_settings(
        self, android_entry, capsys
    ):
        module, home, settings = android_entry
        write_settings(settings, {"UNKNOWN_KEY": 1})
        with pytest.raises(SystemExit) as stopped:
            module.main(["--nonsense"])
        assert stopped.value.code == 2
        captured = capsys.readouterr()
        assert "UNKNOWN_KEY" not in captured.err
        assert not (home / ".local").exists()


class TestAndroidBadInputAndSettings:
    def test_malformed_settings_exit_two_and_name_the_setting(
        self, android_entry, tmp_path, capsys
    ):
        module, home, settings = android_entry
        write_settings(settings, {"CLEANUP_GATE": "off"})
        assert module.main(["--check"]) == 2
        captured = capsys.readouterr()
        assert "CLEANUP_GATE" in captured.err
        assert not (home / ".local").exists()

    def test_missing_nonexistent_and_non_day_folder_exit_two(
        self, android_entry, tmp_path, capsys
    ):
        module, home, settings = android_entry
        assert module.main([]) == 2
        assert module.main([str(tmp_path / "Recordings-20260105")]) == 2
        not_day = tmp_path / "Recordings-20261301"
        not_day.mkdir()
        assert module.main([str(not_day)]) == 2
        plain_not_day = tmp_path / "Recordings"
        plain_not_day.mkdir()
        assert module.main([str(plain_not_day)]) == 2
        assert not (home / ".local").exists()

    def test_readiness_missing_folder_is_bad_input_but_any_existing_is_accepted(
        self, android_entry, tmp_path, capsys
    ):
        module, home, settings = android_entry
        missing = tmp_path / "missing"
        assert module.main(["--check", str(missing)]) == 2
        any_folder = tmp_path / "not a date"
        any_folder.mkdir()
        assert module.main(["--check", str(any_folder)]) == 1
        assert module.main(["--check-cleanup", str(any_folder)]) == 1
        assert not (home / ".local").exists()


class TestAndroidFailClosed:
    def test_no_folder_readiness_is_not_ready_and_reports_unchecked(
        self, android_entry, capsys
    ):
        module, home, settings = android_entry
        write_settings(settings, {"STREAMS_FFMPEG_PATH": "ffmpeg-not-installed-xyz"})
        assert module.main(["--check"]) == 1
        printed = capsys.readouterr().out
        assert "not checked" in printed
        assert "Not ready to clean" in printed
        assert not (home / ".local").exists()

    def test_real_run_fails_closed_changes_nothing_and_logs_privately(
        self, android_entry, tmp_path, capsys
    ):
        module, home, settings = android_entry
        folder = day_folder(tmp_path)
        sentinel = folder / "keep.txt"
        sentinel.write_text("original", encoding="utf-8")
        assert module.main([str(folder)]) == 1
        printed = capsys.readouterr().out
        assert "Day unfinished" in printed
        assert [p.name for p in folder.iterdir()] == ["keep.txt"]
        assert sentinel.read_text(encoding="utf-8") == "original"
        logs = list(
            (home / ".local" / "state" / "tg-ui-automation" / "cleanup" /
             "logs").glob("cleanup-*.log")
        )
        assert len(logs) == 1
        assert folder not in logs[0].parents
        assert logs[0].read_text(encoding="utf-8")

    @pytest.mark.parametrize("spelling", ["--check", "--check-cleanup"])
    def test_both_readiness_spellings_are_console_only(
        self, android_entry, tmp_path, capsys, spelling
    ):
        module, home, settings = android_entry
        folder = day_folder(tmp_path)
        assert module.main([spelling, str(folder)]) == 1
        assert capsys.readouterr().out
        assert not (home / ".local").exists()

    def test_required_outcomes_stay_visible_at_error_level(
        self, android_entry, tmp_path, capsys
    ):
        module, home, settings = android_entry
        write_settings(
            settings,
            {"LOG_LEVEL": "ERROR", "STREAMS_FFMPEG_PATH": "ffmpeg-not-installed-xyz"},
        )
        folder = day_folder(tmp_path)
        assert module.main(["--check"]) == 1
        check_text = capsys.readouterr().out
        assert "Not ready to clean" in check_text
        assert module.main([str(folder)]) == 1
        run_text = capsys.readouterr().out
        assert "Day unfinished" in run_text


class TestUnsupportedPlatforms:
    def test_generic_linux_is_not_treated_as_android(self, tmp_path):
        env = dict(os.environ)
        env["HOME"] = str(tmp_path / "home")
        env["USERPROFILE"] = str(tmp_path / "home")
        script = (
            "import runpy, sys; sys.platform = 'linux'; sys.argv = "
            f"['daily_cleanup.py', '--help']; "
            f"runpy.run_path({str(ROOT / 'daily_cleanup.py')!r}, run_name='__main__')"
        )
        completed = subprocess.run(
            [sys.executable, "-S", "-c", script],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        assert completed.returncode == 1
        assert "--check" not in completed.stdout
        assert "Android Termux" in completed.stderr
        assert not (tmp_path / "home").exists()


class TestWindowsOutcomesVisible:
    def test_windows_outcome_lines_appear_at_error_level(
        self, tmp_path, monkeypatch, capsys
    ):
        import daily_cleanup

        log_path = tmp_path / "logs" / "cleanup.log"
        monkeypatch.setattr(daily_cleanup, "log_file_path", lambda: str(log_path))
        monkeypatch.setenv("CLEANUP_GATE", "off")
        monkeypatch.setenv("LOG_LEVEL", "ERROR")
        root = logging.getLogger()
        saved_handlers = list(root.handlers)
        saved_level = root.level
        root.handlers = []
        folder = tmp_path / "Recordings-20260105"
        folder.mkdir()
        try:
            class Ready:
                ready = True
                identity = "build"
                encoder = None
                reason = "ready"

            original = daily_cleanup.DayCleanup

            def build(*args, **kwargs):
                kwargs.setdefault("capability_probe", lambda: Ready())
                kwargs.setdefault(
                    "index_check",
                    lambda: type(
                        "C",
                        (),
                        {
                            "ready": True,
                            "found": True,
                            "path": "x",
                            "sentence": "Index rebuild tool: ready.",
                            "line": lambda self: self.sentence,
                        },
                    )(),
                )
                kwargs.setdefault("recycle_probe", lambda: None)
                return original(*args, **kwargs)

            monkeypatch.setattr(daily_cleanup, "DayCleanup", build)
            assert daily_cleanup.main(["--check", str(folder)]) == 0
            assert "Ready to clean." in capsys.readouterr().out
        finally:
            for handler in list(root.handlers):
                handler.close()
            root.handlers = saved_handlers
            root.setLevel(saved_level)
