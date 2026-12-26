"""Tests for the shared Windows Day Folder lease.

These tests use real disposable Windows folders because the lease is keyed to
the opened directory's physical volume and file identity. Process tests use
real child Python processes so lock release on normal exit and abrupt death is
what Windows itself does, not what a fake says it does.
"""

import logging
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import folder_lease
import daily_cleanup
from core.cleanup_engine import EXIT_COMPLETE, EXIT_STOPPED

DAY_FOLDER_NAME = "Clips-20260105"


@pytest.fixture
def day_folder(tmp_path):
    folder = tmp_path / DAY_FOLDER_NAME
    folder.mkdir()
    return folder


@pytest.fixture(autouse=True)
def isolated_daily_cleanup(tmp_path, monkeypatch):
    """Keep cleanup logs and reboot handoff state inside the test folder."""
    monkeypatch.setattr(
        daily_cleanup,
        "log_file_path",
        lambda: str(tmp_path / "cleanup.log"),
    )
    monkeypatch.setenv("CLEANUP_GATE", "off")
    monkeypatch.setenv("TGUI_HANDOFF_STATE_DIR", str(tmp_path / "handoff"))
    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    root.handlers = []
    yield
    for handler in list(root.handlers):
        handler.close()
    root.handlers = saved_handlers
    root.setLevel(saved_level)


class TestFolderIdentity:
    def test_identity_is_local_for_a_real_temporary_folder(self, day_folder):
        identity = folder_lease.folder_identity(str(day_folder))
        assert identity.is_local is True
        assert identity.is_remote is False
        assert identity.volume_serial > 0
        assert identity.file_id > 0
        assert folder_lease.folder_identity(day_folder) == identity

    def test_aliases_of_one_folder_share_identity(self, tmp_path, monkeypatch):
        folder = tmp_path / DAY_FOLDER_NAME
        folder.mkdir()
        direct = folder_lease.folder_identity(str(folder))

        relative_alias = os.path.join(".", DAY_FOLDER_NAME)
        monkeypatch.chdir(tmp_path)
        assert folder_lease.folder_identity(relative_alias) == direct

        case_alias = str(folder).swapcase()
        assert folder_lease.folder_identity(case_alias) == direct

        junction = tmp_path / "junction-to-day"
        made = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junction), str(folder)],
            capture_output=True,
            text=True,
        )
        if made.returncode != 0:
            pytest.skip(f"could not create a junction: {made.stderr}")
        try:
            assert folder_lease.folder_identity(str(junction)) == direct
        finally:
            os.rmdir(junction)

    def test_two_physical_folders_have_distinct_identities(self, tmp_path):
        first = tmp_path / "Clips-20260105"
        second = tmp_path / "Clips-20260106"
        first.mkdir()
        second.mkdir()
        assert folder_lease.folder_identity(str(first)) != folder_lease.folder_identity(
            str(second)
        )

    def test_a_missing_path_or_a_file_is_refused(self, tmp_path):
        with pytest.raises(folder_lease.FolderLeaseRefused):
            folder_lease.folder_identity(str(tmp_path / "missing"))
        a_file = tmp_path / "a-file.txt"
        a_file.write_text("not a folder", encoding="utf-8")
        with pytest.raises(folder_lease.FolderLeaseRefused):
            folder_lease.folder_identity(str(a_file))


class TestFolderLease:
    def test_acquire_and_release_within_one_process(self, day_folder):
        lease = folder_lease.acquire_folder_lease(str(day_folder))
        try:
            assert lease.held is True
            with pytest.raises(folder_lease.FolderLeaseBusy) as busy:
                folder_lease.acquire_folder_lease(str(day_folder))
            assert "already running" in str(busy.value).lower()
        finally:
            lease.release()
        assert lease.held is False
        second = folder_lease.acquire_folder_lease(str(day_folder))
        second.release()

    def test_aliases_collide_with_the_same_lease(self, tmp_path):
        folder = tmp_path / DAY_FOLDER_NAME
        folder.mkdir()
        junction = tmp_path / "alias"
        made = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junction), str(folder)],
            capture_output=True,
            text=True,
        )
        if made.returncode != 0:
            pytest.skip(f"could not create a junction: {made.stderr}")
        try:
            lease = folder_lease.acquire_folder_lease(str(folder))
            try:
                for alias in (
                    str(junction),
                    str(folder).swapcase(),
                    os.path.join(str(tmp_path), ".", DAY_FOLDER_NAME),
                ):
                    with pytest.raises(folder_lease.FolderLeaseBusy):
                        folder_lease.acquire_folder_lease(alias)
            finally:
                lease.release()
        finally:
            os.rmdir(junction)

    def test_distinct_folders_do_not_collide(self, tmp_path):
        first = tmp_path / "Clips-20260105"
        second = tmp_path / "Clips-20260106"
        first.mkdir()
        second.mkdir()
        one = folder_lease.acquire_folder_lease(str(first))
        two = folder_lease.acquire_folder_lease(str(second))
        try:
            assert one.held and two.held
        finally:
            one.release()
            two.release()

    def test_lock_artifacts_stay_outside_the_day_folder(self, day_folder):
        before = sorted(day_folder.rglob("*"))
        lease = folder_lease.acquire_folder_lease(str(day_folder))
        try:
            assert sorted(day_folder.rglob("*")) == before
        finally:
            lease.release()

    def test_exclusion_failure_fails_closed(self, day_folder, monkeypatch):
        def refuse(_name):
            raise folder_lease.FolderLeaseRefused(
                "The Windows folder lease could not be established."
            )

        monkeypatch.setattr(folder_lease, "_create_lease_mutex", refuse)
        with pytest.raises(folder_lease.FolderLeaseRefused):
            folder_lease.acquire_folder_lease(str(day_folder))

    def test_remote_folder_can_be_refused_when_local_only_is_required(
        self, day_folder, monkeypatch
    ):
        remote = folder_lease.FolderIdentity(
            volume_serial=1,
            file_index_high=0,
            file_index_low=2,
            is_remote=True,
            is_local=False,
        )
        monkeypatch.setattr(folder_lease, "folder_identity", lambda _path: remote)
        with pytest.raises(folder_lease.FolderLeaseRefused) as refused:
            folder_lease.acquire_folder_lease(str(day_folder), require_local=True)
        assert "local" in str(refused.value).lower()

        # Without the hardware-only requirement the same folder still leases.
        lease = folder_lease.acquire_folder_lease(str(day_folder))
        lease.release()


class TestDailyCleanupEntry:
    def test_a_competing_run_reports_already_running_and_changes_nothing(
        self, day_folder, capsys
    ):
        marker = day_folder / "keep-me.txt"
        marker.write_text("unchanged", encoding="utf-8")
        before = sorted(str(path) for path in day_folder.rglob("*"))
        lease = folder_lease.acquire_folder_lease(str(day_folder))
        try:
            assert daily_cleanup.main([str(day_folder)]) == EXIT_STOPPED
        finally:
            lease.release()
        printed = capsys.readouterr()
        text = (printed.out + printed.err).lower()
        assert "already running" in text
        assert sorted(str(path) for path in day_folder.rglob("*")) == before
        assert marker.read_text(encoding="utf-8") == "unchanged"

    def test_readiness_check_takes_no_lease(self, day_folder, monkeypatch, capsys):
        class ReadyAnswer:
            ready = True
            lines = ()

        class ReadyEngine:
            def __init__(self, *args, **kwargs):
                pass

            def check_readiness(self):
                return ReadyAnswer()

        monkeypatch.setattr(daily_cleanup, "DayCleanup", ReadyEngine)
        lease = folder_lease.acquire_folder_lease(str(day_folder))
        try:
            assert daily_cleanup.main(["--check", str(day_folder)]) == EXIT_COMPLETE
        finally:
            lease.release()
        printed = capsys.readouterr()
        assert "already running" not in (printed.out + printed.err).lower()

    def test_reboot_refusal_happens_before_acquiring_the_lease(
        self, day_folder, monkeypatch
    ):
        monkeypatch.setattr(
            daily_cleanup.handoff, "handoff_blocks_new_work", lambda _program: True
        )

        def must_not_acquire(*args, **kwargs):
            raise AssertionError("the lease was acquired after reboot refusal")

        monkeypatch.setattr(
            daily_cleanup.folder_lease, "acquire_folder_lease", must_not_acquire
        )
        assert daily_cleanup.run_hand_run(str(day_folder)) == EXIT_STOPPED

    def test_lease_is_released_after_the_run(self, day_folder, monkeypatch):
        class Recorder:
            def __init__(self, *args, **kwargs):
                pass

            def run(self):
                from core.cleanup_engine import DayResult

                return DayResult(exit_code=EXIT_COMPLETE, summary=None)

        monkeypatch.setattr(daily_cleanup, "DayCleanup", Recorder)
        monkeypatch.setattr(daily_cleanup, "print_result", lambda _result: None)
        assert daily_cleanup.run_hand_run(str(day_folder)) == EXIT_COMPLETE
        lease = folder_lease.acquire_folder_lease(str(day_folder))
        lease.release()


HELPER_SCRIPT = r"""
import sys
sys.path.insert(0, sys.argv[1])
from core import folder_lease

action = sys.argv[2]
folder = sys.argv[3]
if action == "hold":
    lease = folder_lease.acquire_folder_lease(folder)
    print("ACQUIRED", flush=True)
    sys.stdin.readline()
    lease.release()
    print("RELEASED", flush=True)
elif action == "try":
    try:
        lease = folder_lease.acquire_folder_lease(folder)
    except folder_lease.FolderLeaseBusy:
        print("BUSY", flush=True)
        sys.exit(1)
    except folder_lease.FolderLeaseRefused:
        print("REFUSED", flush=True)
        sys.exit(2)
    print("ACQUIRED", flush=True)
    lease.release()
"""


def start_lease_holder(folder):
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            HELPER_SCRIPT,
            str(ROOT),
            "hold",
            str(folder),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    line = process.stdout.readline().strip()
    if line != "ACQUIRED":
        error = process.stderr.read()
        process.wait(timeout=10)
        raise AssertionError(
            f"lease helper did not acquire the folder: {line!r} {error!r}"
        )
    return process


def run_lease_attempt(folder):
    return subprocess.run(
        [
            sys.executable,
            "-c",
            HELPER_SCRIPT,
            str(ROOT),
            "try",
            str(folder),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )


class TestRealWindowsProcesses:
    def test_child_holds_and_parent_is_refused_including_alias(
        self, day_folder
    ):
        child = start_lease_holder(day_folder)
        try:
            with pytest.raises(folder_lease.FolderLeaseBusy):
                folder_lease.acquire_folder_lease(str(day_folder))
            with pytest.raises(folder_lease.FolderLeaseBusy):
                folder_lease.acquire_folder_lease(str(day_folder).swapcase())
        finally:
            child.stdin.write("\n")
            child.stdin.flush()
            assert child.stdout.readline().strip() == "RELEASED"
            assert child.wait(timeout=10) == 0
            child.stdin.close()
            child.stdout.close()
            child.stderr.close()
        lease = folder_lease.acquire_folder_lease(str(day_folder))
        lease.release()

    def test_abrupt_child_exit_releases_the_lease(self, day_folder):
        child = start_lease_holder(day_folder)
        try:
            with pytest.raises(folder_lease.FolderLeaseBusy):
                folder_lease.acquire_folder_lease(str(day_folder))
            child.kill()
            child.wait(timeout=10)
        finally:
            for stream in (child.stdin, child.stdout, child.stderr):
                try:
                    stream.close()
                except Exception:
                    pass
        deadline = time.monotonic() + 5.0
        while True:
            try:
                lease = folder_lease.acquire_folder_lease(str(day_folder))
                break
            except folder_lease.FolderLeaseBusy:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)
        lease.release()

    def test_parent_holds_and_second_process_reports_busy(self, day_folder):
        lease = folder_lease.acquire_folder_lease(str(day_folder))
        try:
            completed = run_lease_attempt(day_folder)
        finally:
            lease.release()
        assert completed.returncode == 1
        assert "BUSY" in completed.stdout

    def test_distinct_physical_folders_do_not_collide_across_processes(
        self, tmp_path
    ):
        first = tmp_path / "Clips-20260105"
        second = tmp_path / "Clips-20260106"
        first.mkdir()
        second.mkdir()
        child = start_lease_holder(first)
        try:
            lease = folder_lease.acquire_folder_lease(str(second))
            lease.release()
        finally:
            child.stdin.write("\n")
            child.stdin.flush()
            child.stdout.readline()
            child.wait(timeout=10)
            child.stdin.close()
            child.stdout.close()
            child.stderr.close()

    def test_automatic_launcher_child_is_refused_while_parent_holds(
        self, day_folder, tmp_path
    ):
        import main

        wrapper = tmp_path / "automatic_entry.py"
        wrapper.write_text(
            "import os, sys\n"
            f"sys.path.insert(0, {str(ROOT)!r})\n"
            "import daily_cleanup\n"
            "daily_cleanup.log_file_path = lambda: os.path.join(\n"
            "    os.path.dirname(os.path.abspath(__file__)), 'cleanup.log')\n"
            "sys.exit(daily_cleanup.main([sys.argv[1]]))\n",
            encoding="utf-8",
        )
        marker = day_folder / "keep.txt"
        marker.write_text("unchanged", encoding="utf-8")
        before = sorted(str(path) for path in day_folder.rglob("*"))
        lease = folder_lease.acquire_folder_lease(str(day_folder))
        try:
            child = main.launch_cleanup_process(
                str(day_folder),
                program_path=str(wrapper),
                interpreter=sys.executable,
                has_console=False,
            )
            assert child.wait(timeout=30) == 1
        finally:
            lease.release()
        assert sorted(str(path) for path in day_folder.rglob("*")) == before
        assert marker.read_text(encoding="utf-8") == "unchanged"
