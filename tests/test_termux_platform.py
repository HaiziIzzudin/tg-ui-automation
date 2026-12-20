"""Platform selection and the unsupported-command refusal boundary."""
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import platform_entry


class TestPlatformSelection:
    def test_native_android_is_android(self):
        assert platform_entry.select_platform("android") == platform_entry.ANDROID

    def test_windows_is_windows(self):
        assert platform_entry.select_platform("win32") == platform_entry.WINDOWS

    @pytest.mark.parametrize(
        "value", ["linux", "linux2", "cygwin", "darwin", "freebsd", "emscripten", ""]
    )
    def test_generic_linux_wsl_and_other_values_do_not_qualify(self, value):
        assert platform_entry.select_platform(value) == platform_entry.UNSUPPORTED

    def test_selection_uses_sys_platform_by_default(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "android")
        assert platform_entry.select_platform() == platform_entry.ANDROID
        monkeypatch.setattr(sys, "platform", "linux")
        assert platform_entry.select_platform() == platform_entry.UNSUPPORTED


    def test_manual_entry_uses_the_one_platform_owner(self):
        source = (ROOT / "daily_cleanup.py").read_text(encoding="utf-8")
        assert "from core import platform_entry" in source
        assert "def select_profile" not in source
        assert "UNSUPPORTED_MANUAL_REASON =" not in source
        assert "PLATFORM_WINDOWS =" not in source


class TestRefusalMessage:
    def test_message_names_windows_and_only_manual_cleanup(self):
        assert platform_entry.UNSUPPORTED_LAUNCHER_REASON == (
            "This command only runs on Windows. On Termux, only manual "
            "Daily Cleanup is supported."
        )


SUPPORTED_LAUNCHERS = (
    "main.py",
    "record_streams.py",
    "move_old_recordings.py",
    "sort_legacy_participant_recordings.py",
)
# sort_legacy_participant_recordings.py is not present in this checkout; the
# list covers every supported launcher present today and picks it up if added.
LAUNCHERS = [
    name
    for name in SUPPORTED_LAUNCHERS
    if (ROOT / name).exists()
]


def test_full_checkout_refusal_list_covers_all_present_supported_launchers():
    present = [
        name for name in SUPPORTED_LAUNCHERS if (ROOT / name).is_file()
    ]
    assert "main.py" in present
    assert "record_streams.py" in present
    assert "move_old_recordings.py" in present
    assert set(present) == set(LAUNCHERS)
FLAGS = ["--help", "--dry-run", "--check-obs", "--preview", "--apply", ""]


def _android_run(code: str, *args):
    script = (
        "import runpy, sys; sys.platform = 'android'; "
        + code
    )
    return subprocess.run(
        [sys.executable, "-S", "-c", script, *args],
        cwd=str(ROOT),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )


@pytest.mark.parametrize("launcher", LAUNCHERS)
@pytest.mark.parametrize("flag", FLAGS)
def test_direct_launch_refuses_on_android_before_any_work(launcher, flag):
    path = str(ROOT / launcher)
    args = [path] + ([flag] if flag else [])
    completed = _android_run(
        "runpy.run_path(sys.argv[1], run_name='__main__')", *args
    )
    assert completed.returncode == 1, completed.stderr
    assert completed.stdout == ""
    assert completed.stderr.strip() == platform_entry.UNSUPPORTED_LAUNCHER_REASON


@pytest.mark.parametrize("launcher", LAUNCHERS)
@pytest.mark.parametrize("flag", ["--help", "--dry-run", "--check-obs"])
def test_module_launch_refuses_on_android_before_any_work(launcher, flag):
    module = launcher[:-3]
    completed = _android_run(
        f"runpy.run_module({module!r}, run_name='__main__')", flag
    )
    assert completed.returncode == 1, completed.stderr
    assert completed.stdout == ""
    assert completed.stderr.strip() == platform_entry.UNSUPPORTED_LAUNCHER_REASON


@pytest.mark.parametrize("launcher", LAUNCHERS)
def test_direct_import_raises_the_stated_import_error_on_android(launcher):
    module = launcher[:-3]
    code = (
        "import runpy, sys; sys.platform = 'android'; "
        f"runpy.run_module({module!r})"
    )
    script = (
        "import importlib, sys; sys.platform = 'android'; "
        f"m = importlib.import_module({module!r})"
    )
    completed = subprocess.run(
        [sys.executable, "-S", "-c",
         "import sys; sys.platform='android'\n"
         f"try:\n import {module}\nexcept ImportError as e:\n"
         " print(str(e)); sys.exit(0)\n"
         "sys.exit(9)"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == platform_entry.UNSUPPORTED_LAUNCHER_REASON


@pytest.mark.parametrize("launcher", LAUNCHERS)
def test_refusal_from_copied_checkout_ignores_windows_settings_and_packages(
    launcher, tmp_path
):
    target = tmp_path / launcher
    target.write_text(
        (ROOT / launcher).read_text(encoding="utf-8"), encoding="utf-8"
    )
    (tmp_path / ".env").write_text(
        "CLEANUP_GATE=off\nBROADCAST_ENABLED=true\n", encoding="utf-8"
    )
    (tmp_path / "example.env").write_text(
        "CLEANUP_GATE=off\n", encoding="utf-8"
    )
    (tmp_path / "requirements.txt").write_text(
        "pyautogui\npsutil\nsend2trash\n", encoding="utf-8"
    )
    script = (
        "import runpy, sys; sys.platform = 'android'; "
        "sys.argv = [sys.argv[1], '--help']; "
        "runpy.run_path(sys.argv[0], run_name='__main__')"
    )
    completed = subprocess.run(
        [sys.executable, "-S", "-c", script, str(target)],
        cwd=str(tmp_path),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert completed.returncode == 1, completed.stderr
    assert completed.stdout == ""
    assert completed.stderr.strip() == platform_entry.UNSUPPORTED_LAUNCHER_REASON


def test_powershell_recorder_has_guard_before_the_recording_loop():
    text = (ROOT / "ffmpeg_cmd.ps1").read_text(encoding="utf-8")
    guard_at = text.find("Termux")
    loop_at = text.find("while ($true)")
    assert guard_at != -1
    assert loop_at != -1
    assert guard_at < loop_at
    assert "exit 1" in text[guard_at:loop_at]
