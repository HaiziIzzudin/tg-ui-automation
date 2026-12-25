"""Allowlisted Termux bundle, installer, guide and phone checklist checks."""

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

MANIFEST = ROOT / "termux" / "bundle-manifest.txt"
GUIDE = ROOT / "termux" / "README.md"
PHONE_CHECKLIST = ROOT / "termux" / "PHONE_VERIFICATION.md"

EXPECTED_CORE = {
    "core/__init__.py",
    "core/bounded_capture.py",
    "core/clip_names.py",
    "core/clip_normalizer.py",
    "core/cleanup_checks.py",
    "core/cleanup_engine.py",
    "core/config.py",
    "core/day_folders.py",
    "core/file_safety.py",
    "core/index_rebuild.py",
    "core/logging_setup.py",
    "core/paths.py",
    "core/platform_entry.py",
    "core/policy_settings.py",
    "core/streams_config.py",
    "core/termux_day.py",
    "core/termux_entry.py",
    "core/termux_imported.py",
    "core/termux_logging.py",
    "core/termux_media.py",
    "core/termux_process.py",
    "core/termux_recovery.py",
    "core/termux_repair.py",
    "core/termux_reports.py",
    "core/termux_settings.py",
    "core/termux_storage.py",
    "core/termux_toolchain.py",
    "core/test_seam.py",
    "core/tool_outcome.py",
    "core/tool_watchdog.py",
}
EXPECTED_BUNDLE = (
    EXPECTED_CORE
    | {
        "daily_cleanup.py",
        "termux/README.md",
        "tools/untrunc/test-reference.mp4",
        "tools/untrunc/test-broken.mp4",
    }
)

FORBIDDEN_NAMES = {
    "main.py",
    "record_streams.py",
    "move_old_recordings.py",
    "sort_legacy_participant_recordings.py",
    "core/recorder.py",
    "core/recording_identity.py",
    "core/recording_claims.py",
    "core/recovery_ledger.py",
    "core/recording_policy.py",
    "ffmpeg_cmd.ps1",
    "requirements.txt",
    "example.env",
    "example.schedule.json",
    ".env",
    "schedule.json",
    "cleanup.log",
    "telegram_monitor.log",
    "record_streams.log",
    "LOGIN.md",
}
FORBIDDEN_SUFFIXES = (".exe", ".dll", ".ps1", ".env", ".log")


def load_bundle_module():
    path = ROOT / "termux" / "bundle.py"
    if not path.is_file():
        pytest.fail("the Termux bundle builder is missing")
    spec = importlib.util.spec_from_file_location("termux_bundle_for_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def manifest_paths():
    if not MANIFEST.is_file():
        pytest.fail("the Termux bundle manifest is missing")
    entries = []
    for raw in MANIFEST.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        entries.append(line)
    return entries


def run_android(code, *args, cwd, env, timeout=120):
    script = "import runpy, sys\nsys.platform = 'android'\n" + code
    return subprocess.run(
        [sys.executable, "-S", "-c", script, *args],
        cwd=str(cwd),
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


class TestAllowlistedManifest:
    def test_manifest_is_an_allowlisted_cleanup_only_bundle(self):
        paths = manifest_paths()
        assert paths, "the manifest is empty"
        assert len(paths) == len(set(paths)), "duplicate manifest entries"
        assert set(paths) == EXPECTED_BUNDLE

        for relative in paths:
            assert "\\" not in relative, relative
            assert not relative.startswith("/"), relative
            parts = relative.split("/")
            assert ".." not in parts and "" not in parts, relative
            assert relative not in FORBIDDEN_NAMES, relative
            assert not relative.casefold().endswith(FORBIDDEN_SUFFIXES), relative
            source = ROOT / relative
            assert source.is_file(), f"missing from checkout: {relative}"
            assert not source.is_symlink(), f"symlink in bundle: {relative}"

    def test_only_the_two_synthetic_repair_fixtures_ship_from_tools(self):
        paths = manifest_paths()
        tool_paths = [path for path in paths if path.startswith("tools/")]
        assert set(tool_paths) == {
            "tools/untrunc/test-reference.mp4",
            "tools/untrunc/test-broken.mp4",
        }
        for relative in tool_paths:
            data = (ROOT / relative).read_bytes()
            assert len(data) > 1000, relative
            assert b"ftyp" in data[:64], relative

    def test_no_allowlisted_source_imports_third_party_packages_at_top_level(
        self,
    ):
        third_party = {
            "pyautogui",
            "pygetwindow",
            "psutil",
            "dotenv",
            "send2trash",
            "rotatescreen",
            "obsws_python",
        }
        for relative in manifest_paths():
            if not relative.endswith(".py"):
                continue
            text = (ROOT / relative).read_text(encoding="utf-8")
            # Only unindented module-level imports matter here. The Windows
            # branch inside daily_cleanup.py is indented and never runs on
            # Android; the standalone bundle tests prove that dynamically.
            top_level = "\n".join(
                line
                for line in text.splitlines()
                if line and not line[0].isspace()
            )
            for name in third_party:
                assert f"import {name}" not in top_level, (relative, name)
                assert f"from {name}" not in top_level, (relative, name)


class TestBundleBuilderAndInstall:
    def test_build_copies_only_the_manifest_files_and_compiles(self, tmp_path):
        bundle = load_bundle_module()
        destination = tmp_path / "bundle"
        copied = bundle.build_bundle(str(destination), checkout_root=str(ROOT))
        assert set(copied) == EXPECTED_BUNDLE
        found = {
            path.relative_to(destination).as_posix()
            for path in destination.rglob("*")
            if path.is_file()
        }
        assert found == EXPECTED_BUNDLE
        for relative in EXPECTED_BUNDLE:
            source = (ROOT / relative).read_bytes()
            assert (destination / relative).read_bytes() == source

    def test_install_into_a_fresh_private_folder_copies_the_allowlist(
        self, tmp_path
    ):
        bundle = load_bundle_module()
        destination = tmp_path / "installed"
        bundle.install_bundle(str(destination), checkout_root=str(ROOT))
        found = {
            path.relative_to(destination).as_posix()
            for path in destination.rglob("*")
            if path.is_file()
        }
        assert found == EXPECTED_BUNDLE

    def test_bad_manifest_entries_are_refused(self):
        bundle = load_bundle_module()
        for bad in ("../escape.py", "/absolute.py", "core\\reader.py", ""):
            with pytest.raises(bundle.BundleError):
                bundle.validate_manifest([bad])

    def test_missing_or_symlinked_source_is_refused(self, tmp_path):
        bundle = load_bundle_module()
        checkout = tmp_path / "checkout"
        checkout.mkdir()
        (checkout / "daily_cleanup.py").write_text("", encoding="utf-8")
        with pytest.raises(bundle.BundleError):
            bundle.validate_checkout(
                str(checkout), ["daily_cleanup.py", "core/missing.py"]
            )
        manifest = tmp_path / "manifest.txt"
        manifest.write_text("daily_cleanup.py\ncore/missing.py\n", encoding="utf-8")
        with pytest.raises(bundle.BundleError):
            bundle.build_bundle(
                str(tmp_path / "out"),
                checkout_root=str(checkout),
                manifest_path=str(manifest),
            )

    def test_installer_script_does_not_download_or_install_anything(self):
        installer = ROOT / "termux" / "install.sh"
        assert installer.is_file()
        text = installer.read_text(encoding="utf-8")
        for forbidden in (
            "curl",
            "wget",
            "pkg install",
            "pip install",
            "git clone",
            "http://",
            "https://",
        ):
            assert forbidden.casefold() not in text.casefold(), forbidden
        assert "bundle.py" in text
        assert "install" in text

        source = (ROOT / "termux" / "bundle.py").read_text(encoding="utf-8")
        for forbidden in (
            "urllib",
            "requests",
            "http.client",
            "socket",
            "subprocess",
            "curl",
            "wget",
            "pip install",
        ):
            assert forbidden.casefold() not in source.casefold(), forbidden


class TestBuiltBundleRunsStandalone:
    @pytest.fixture
    def installed(self, tmp_path):
        bundle = load_bundle_module()
        destination = tmp_path / "tg-ui-automation"
        bundle.install_bundle(str(destination), checkout_root=str(ROOT))
        home = tmp_path / "home"
        home.mkdir()
        env = dict(os.environ)
        env["HOME"] = str(home)
        env["USERPROFILE"] = str(home)
        env["PATH"] = ""
        outside = tmp_path / "outside cwd"
        outside.mkdir()
        return destination, home, env, outside

    def test_bundle_help_runs_on_android_without_settings_packages_or_tools(
        self, installed
    ):
        destination, home, env, outside = installed
        completed = run_android(
            "sys.path.insert(0, sys.argv[1])\n"
            "sys.argv = ['daily_cleanup.py', '--help']\n"
            "runpy.run_path(sys.path[0] + '/daily_cleanup.py', "
            "run_name='__main__')\n",
            str(destination),
            cwd=outside,
            env=env,
        )
        assert completed.returncode == 0, completed.stderr
        assert "--check" in completed.stdout
        assert "$HOME/tg-ui-automation/daily_cleanup.py" in completed.stdout
        assert "tg-ui-automation-staging" in completed.stdout
        assert "D:\\Recordings" not in completed.stdout
        assert "ModuleNotFoundError" not in completed.stderr
        assert not home.exists() or not any(home.iterdir())

    def test_bundle_readiness_fails_usefully_without_media_tools(
        self, installed
    ):
        destination, home, env, outside = installed
        completed = run_android(
            "sys.path.insert(0, sys.argv[1])\n"
            "sys.argv = ['daily_cleanup.py', '--check']\n"
            "runpy.run_path(sys.path[0] + '/daily_cleanup.py', "
            "run_name='__main__')\n",
            str(destination),
            cwd=outside,
            env=env,
        )
        assert completed.returncode == 1, completed.stdout + completed.stderr
        assert "Not ready to clean" in completed.stdout
        assert "Folder storage: not checked" in completed.stdout
        assert "ModuleNotFoundError" not in completed.stderr
        assert not (home / ".local").exists()

    def test_bundle_real_run_imports_only_bundled_modules_and_logs_privately(
        self, installed
    ):
        destination, home, env, outside = installed
        staging = home / "tg-ui-automation-staging"
        staging.mkdir(parents=True)
        day = staging / "Recordings-20260105"
        day.mkdir()
        script = (
            "sys.path.insert(0, sys.argv[1])\n"
            "sys.argv = ['daily_cleanup.py', sys.argv[2]]\n"
            "runpy.run_path(sys.path[0] + '/daily_cleanup.py', "
            "run_name='__main__')\n"
        )
        completed = run_android(
            script, str(destination), str(day), cwd=outside, env=env
        )
        assert completed.returncode == 1, completed.stdout + completed.stderr
        assert "Day unfinished" in completed.stdout
        assert "ModuleNotFoundError" not in completed.stderr
        logs = list(
            (
                home
                / ".local"
                / "state"
                / "tg-ui-automation"
                / "cleanup"
                / "logs"
            ).glob("cleanup-*.log")
        )
        assert len(logs) == 1
        assert day not in logs[0].parents
        assert not (day / "cleanup-day.txt").exists()

    def test_all_bundled_python_files_import_without_site_packages(
        self, installed
    ):
        destination, home, env, outside = installed
        relative_paths = [
            path
            for path in EXPECTED_BUNDLE
            if path.endswith(".py") and path != "daily_cleanup.py"
        ]
        code = (
            "import importlib, sys\n"
            "sys.platform = 'android'\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "names = [n[:-3].replace('/', '.') for n in sys.argv[2:]]\n"
            "for name in names:\n"
            "    if name == 'core.__init__':\n"
            "        name = 'core'\n"
            "    importlib.import_module(name)\n"
            "print('ok')\n"
        )
        completed = subprocess.run(
            [sys.executable, "-S", "-c", code, str(destination), *relative_paths],
            cwd=str(outside),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        assert completed.returncode == 0, completed.stderr
        assert completed.stdout.strip() == "ok"


class TestOperatorGuide:
    def test_guide_ships_in_bundle_and_covers_the_required_operator_steps(
        self,
    ):
        assert GUIDE.is_file()
        text = GUIDE.read_text(encoding="utf-8")
        required = [
            "pkg install python ffmpeg",
            "ffmpeg -version",
            "ffprobe -version",
            'python "$HOME/tg-ui-automation/daily_cleanup.py" --help',
            'python "$HOME/tg-ui-automation/daily_cleanup.py" --check',
            'mkdir -m 700 -p "$HOME/tg-ui-automation-staging"',
            'python "$HOME/tg-ui-automation/daily_cleanup.py" --check '
            '"$HOME/tg-ui-automation-staging/Recordings-20260105"',
            'python "$HOME/tg-ui-automation/daily_cleanup.py" '
            '"$HOME/tg-ui-automation-staging/Recordings-20260105"',
            "~/storage",
            "shared",
            "private",
            "recording has stopped",
            "Ready to clean",
            "Not ready to clean",
            "Folder storage: not checked",
            "Index rebuild: disabled",
            "busy",
            "CLEANUP_ORIGINALS",
            "move-to-recovery",
            "keep",
            "~/.config/tg-ui-automation/cleanup.json",
            "cleanup-day.txt",
            ".cleanup-recovery",
            "receipt.json",
            "empty-folders",
            "retry",
            "Do not delete",
            "Do not remove",
            "Rename",
            "retrieved",
            "without replacing",
            "recovery copy",
            "This command only runs on Windows. On Termux, only manual "
            "Daily Cleanup is supported.",
            "main.py",
            "exit code",
            "0",
            "1",
            "2",
            "PHONE_VERIFICATION.md",
            "Windows",
            "requirements.txt",
        ]
        for phrase in required:
            assert phrase in text, f"guide is missing: {phrase}"

    def test_guide_is_separate_from_the_windows_setup(self):
        text = GUIDE.read_text(encoding="utf-8")
        assert "Windows" in text
        assert "not" in text.casefold()
        root_readme = (ROOT / "README.md").read_text(encoding="utf-8")
        assert "termux/README.md" in root_readme

    def test_phone_checklist_lists_every_device_only_acceptance_item_and_owed_status(
        self,
    ):
        assert PHONE_CHECKLIST.is_file()
        text = PHONE_CHECKLIST.read_text(encoding="utf-8")
        lowered = text.casefold()
        assert "owed" in lowered or "unverified" in lowered
        phrases = [
            "generated",
            "default",
            "keep",
            "spaces",
            "unicode",
            "mixed",
            "rotated",
            "absent",
            "empty",
            "corrupt",
            "header duration",
            "no-replacement",
            "competing",
            "Ctrl+C",
            "killed",
            "child",
            "interruption",
            "retry",
            "retriev",
            "confidential",
        ]
        for phrase in phrases:
            assert phrase.casefold() in lowered, f"phone checklist is missing: {phrase}"
