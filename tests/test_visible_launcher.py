"""Behavior of the visible foreground launcher on Windows.

Every test builds a disposable checkout with a controllable ``main.py`` and a
tiny stand-in virtual environment, then runs the real ``launch-automator.cmd``
through the Windows command host. No real Automator, service, task, or private
settings file is touched.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
LAUNCHER = ROOT / "launch-automator.cmd"

pytestmark = pytest.mark.skipif(
    sys.platform != "win32",
    reason="The visible launcher is a Windows batch file.",
)


FAKE_MAIN = r'''
import json
import os
import subprocess
import sys
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

helper_code = (
    "import json, os, sys; "
    "print(json.dumps({"
    "'executable': sys.executable, "
    "'value': os.environ.get('LAUNCHER_TEST_VALUE'), "
    "'only': os.environ.get('LAUNCHER_TEST_ONLY')"
    "}))"
)
helper = subprocess.run(
    [sys.executable, "-c", helper_code],
    capture_output=True,
    text=True,
    env=os.environ.copy(),
)
record = {
    "cwd": os.getcwd(),
    "executable": sys.executable,
    "argv": sys.argv[1:],
    "value": os.environ.get("LAUNCHER_TEST_VALUE"),
    "only": os.environ.get("LAUNCHER_TEST_ONLY"),
    "helper_executable": json.loads(helper.stdout)["executable"]
    if helper.returncode == 0 else None,
    "helper_value": json.loads(helper.stdout)["value"]
    if helper.returncode == 0 else None,
    "helper_only": json.loads(helper.stdout)["only"]
    if helper.returncode == 0 else None,
    "helper_returncode": helper.returncode,
}
Path(os.environ["LAUNCHER_TEST_RECORD"]).write_text(
    json.dumps(record), encoding="utf-8"
)
sys.exit(int(os.environ.get("LAUNCHER_TEST_EXIT", "0")))
'''


def make_fake_venv(folder: Path) -> Path:
    """Make a minimal working virtual environment folder without installing anything."""
    scripts = folder / "Scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    shutil.copy2(sys.executable, scripts / "python.exe")
    base = Path(sys.base_prefix)
    source_dir = Path(sys.executable).parent
    # When the test runner is not itself inside a virtual environment, the
    # copied base executable needs its DLLs beside it.
    for pattern in ("python3*.dll", "vcruntime140*.dll"):
        for dll in source_dir.glob(pattern):
            shutil.copy2(dll, scripts / dll.name)
    (folder / "pyvenv.cfg").write_text(
        f"home = {base}\ninclude-system-site-packages = true\n",
        encoding="utf-8",
    )
    return scripts / "python.exe"


def make_checkout(tmp_path: Path, name="checkout space") -> Path:
    checkout = tmp_path / name
    checkout.mkdir()
    shutil.copy2(LAUNCHER, checkout / "launch-automator.cmd")
    (checkout / "main.py").write_text(FAKE_MAIN, encoding="utf-8")
    return checkout


def run_launcher(launcher: Path, args=(), cwd=None, extra_env=None, timeout=30):
    """Run the batch file from *cwd* and capture its output and status."""
    env = os.environ.copy()
    for key in (
        "LAUNCHER_TEST_VALUE",
        "LAUNCHER_TEST_ONLY",
        "LAUNCHER_TEST_RECORD",
        "LAUNCHER_TEST_EXIT",
    ):
        env.pop(key, None)
    if extra_env:
        env.update(extra_env)
    comspec = env.get("COMSPEC", r"C:\Windows\System32\cmd.exe")
    inner = subprocess.list2cmdline([str(launcher), *args])
    command = f'"{comspec}" /d /c "{inner}"'
    return subprocess.run(
        command,
        cwd=str(cwd) if cwd else None,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def read_diagnostic(local_appdata: Path) -> str:
    path = local_appdata / "tg-ui-automation" / "launcher-startup.log"
    assert path.is_file(), "launcher startup diagnostic was not written"
    return path.read_text(encoding="utf-8", errors="replace")


def test_source_carries_no_detach_pause_or_pythonw():
    source = LAUNCHER.read_text(encoding="utf-8")
    lowered = source.lower()
    assert "pythonw" not in lowered
    assert "pause" not in lowered
    assert not any(
        line.strip().lower().startswith("start ")
        for line in source.splitlines()
    )


def test_default_interpreter_from_another_folder_with_spaces(tmp_path):
    checkout = make_checkout(tmp_path)
    python = make_fake_venv(checkout / ".venv")
    (checkout / ".env").write_text(
        "LAUNCHER_TEST_VALUE=from-dotenv\nLAUNCHER_TEST_ONLY=dotenv-only\n",
        encoding="utf-8",
    )
    record_path = tmp_path / "record.json"
    other = tmp_path / "some other folder"
    other.mkdir()
    local = tmp_path / "localappdata"

    result = run_launcher(
        checkout / "launch-automator.cmd",
        cwd=other,
        extra_env={
            "LOCALAPPDATA": str(local),
            "LAUNCHER_TEST_RECORD": str(record_path),
        },
    )

    assert result.returncode == 0, result.stderr
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert Path(record["cwd"]) == checkout
    assert Path(record["executable"]) == python
    assert Path(record["helper_executable"]) == python
    assert record["argv"] == []
    assert record["value"] == "from-dotenv"
    assert record["only"] == "dotenv-only"
    assert record["helper_value"] == "from-dotenv"
    assert record["helper_only"] == "dotenv-only"
    assert record["helper_returncode"] == 0
    diagnostic = read_diagnostic(local)
    assert str(checkout) in diagnostic
    assert str(python) in diagnostic


def test_custom_environment_folder_with_spaces_and_different_cwd(tmp_path):
    checkout = make_checkout(tmp_path, name="checkout with spaces")
    make_fake_venv(checkout / ".venv")
    custom = tmp_path / "my custom env"
    python = make_fake_venv(custom)
    record_path = tmp_path / "record.json"
    other = tmp_path / "elsewhere"
    other.mkdir()
    local = tmp_path / "localappdata"

    result = run_launcher(
        checkout / "launch-automator.cmd",
        args=(str(custom),),
        cwd=other,
        extra_env={
            "LOCALAPPDATA": str(local),
            "LAUNCHER_TEST_RECORD": str(record_path),
        },
    )

    assert result.returncode == 0, result.stderr
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert Path(record["cwd"]) == checkout
    assert Path(record["executable"]) == python
    assert Path(record["helper_executable"]) == python
    assert record["argv"] == []


def test_inherited_value_wins_over_checkout_dotenv(tmp_path):
    checkout = make_checkout(tmp_path)
    make_fake_venv(checkout / ".venv")
    (checkout / ".env").write_text(
        "LAUNCHER_TEST_VALUE=from-dotenv\nLAUNCHER_TEST_ONLY=dotenv-only\n",
        encoding="utf-8",
    )
    record_path = tmp_path / "record.json"
    local = tmp_path / "localappdata"
    secret = "do-not-print-this-secret-value"

    result = run_launcher(
        checkout / "launch-automator.cmd",
        extra_env={
            "LOCALAPPDATA": str(local),
            "LAUNCHER_TEST_RECORD": str(record_path),
            "LAUNCHER_TEST_VALUE": "from-inherited",
            "LAUNCHER_TEST_SECRET": secret,
        },
    )

    assert result.returncode == 0, result.stderr
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record["value"] == "from-inherited"
    assert record["only"] == "dotenv-only"
    assert record["helper_value"] == "from-inherited"
    assert record["helper_only"] == "dotenv-only"
    diagnostic = read_diagnostic(local)
    assert secret not in diagnostic
    assert secret not in result.stdout
    assert secret not in result.stderr


def test_child_exit_status_is_forwarded(tmp_path):
    checkout = make_checkout(tmp_path)
    make_fake_venv(checkout / ".venv")
    record_path = tmp_path / "record.json"
    local = tmp_path / "localappdata"

    result = run_launcher(
        checkout / "launch-automator.cmd",
        extra_env={
            "LOCALAPPDATA": str(local),
            "LAUNCHER_TEST_RECORD": str(record_path),
            "LAUNCHER_TEST_EXIT": "23",
        },
    )

    assert result.returncode == 23
    assert record_path.is_file()
    assert "exit" in read_diagnostic(local).lower()
    assert "23" in read_diagnostic(local)


def test_missing_default_interpreter_refuses_without_fallback(tmp_path):
    checkout = make_checkout(tmp_path)
    record_path = tmp_path / "record.json"
    local = tmp_path / "localappdata"

    result = run_launcher(
        checkout / "launch-automator.cmd",
        extra_env={
            "LOCALAPPDATA": str(local),
            "LAUNCHER_TEST_RECORD": str(record_path),
        },
    )

    assert result.returncode != 0
    output = result.stdout + result.stderr
    assert "not found" in output.lower()
    assert str(checkout / ".venv" / "Scripts" / "python.exe") in output
    assert not record_path.exists()
    diagnostic = read_diagnostic(local)
    assert "not found" in diagnostic.lower()
    assert str(checkout / ".venv" / "Scripts" / "python.exe") in diagnostic


def test_missing_custom_interpreter_refuses(tmp_path):
    checkout = make_checkout(tmp_path)
    make_fake_venv(checkout / ".venv")
    custom = tmp_path / "empty env"
    custom.mkdir()
    record_path = tmp_path / "record.json"
    local = tmp_path / "localappdata"

    result = run_launcher(
        checkout / "launch-automator.cmd",
        args=(str(custom),),
        extra_env={
            "LOCALAPPDATA": str(local),
            "LAUNCHER_TEST_RECORD": str(record_path),
        },
    )

    assert result.returncode != 0
    output = result.stdout + result.stderr
    assert "not found" in output.lower()
    assert str(custom / "Scripts" / "python.exe") in output
    assert not record_path.exists()


def test_unusable_interpreter_refuses_plainly(tmp_path):
    checkout = make_checkout(tmp_path)
    bad_env = tmp_path / "bad env"
    scripts = bad_env / "Scripts"
    scripts.mkdir(parents=True)
    (scripts / "python.exe").write_text("not a real program", encoding="utf-8")
    record_path = tmp_path / "record.json"
    local = tmp_path / "localappdata"

    result = run_launcher(
        checkout / "launch-automator.cmd",
        args=(str(bad_env),),
        extra_env={
            "LOCALAPPDATA": str(local),
            "LAUNCHER_TEST_RECORD": str(record_path),
        },
    )

    assert result.returncode != 0
    output = result.stdout + result.stderr
    assert "could not be started" in output.lower()
    assert str(scripts / "python.exe") in output
    assert "\x1b[" not in output
    assert not record_path.exists()
    assert "could not be started" in read_diagnostic(local).lower()


@pytest.mark.parametrize(
    "args",
    [
        ("relative-venv",),
        ("relative\\venv",),
        ("one", "two"),
    ],
)
def test_invalid_arguments_are_rejected(tmp_path, args):
    checkout = make_checkout(tmp_path)
    make_fake_venv(checkout / ".venv")
    record_path = tmp_path / "record.json"
    local = tmp_path / "localappdata"

    result = run_launcher(
        checkout / "launch-automator.cmd",
        args=args,
        extra_env={
            "LOCALAPPDATA": str(local),
            "LAUNCHER_TEST_RECORD": str(record_path),
        },
    )

    assert result.returncode != 0
    output = result.stdout + result.stderr
    assert "usage" in output.lower()
    assert not record_path.exists()
    diagnostic = read_diagnostic(local)
    assert "usage" in diagnostic.lower()
    assert str(checkout) in diagnostic
