"""Android cleanup startup seams and fail-closed reports."""
import logging
import sys
from dataclasses import dataclass, field
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import termux_media, termux_reports, termux_storage
from core.termux_settings import CleanupSettings


@pytest.fixture
def settings():
    return CleanupSettings(
        log_level="INFO",
        ffmpeg_path="ffmpeg",
        disk_warn_gb=10.0,
        disk_stop_gb=2.0,
        empty_clips="drop",
        thin_days="keep-going",
        pictureless_day_file="black",
        stray_day_file="adopt",
        leftover_originals="finish",
        staging_root="/home/user/tg-ui-automation-staging",
        originals="move-to-recovery",
        untrunc_path=None,
    )


class FakeLease:
    def __init__(self):
        self.released = 0
        self.fail = False

    def release(self):
        self.released += 1
        if self.fail:
            raise OSError("cannot release")


class FakeAdmission:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def admit(self, folder, *, for_run):
        self.calls.append((folder, for_run))
        return self.result


class FakeTools:
    def __init__(self, readiness, run_result=None):
        self.readiness = readiness
        self.run_result = run_result
        self.prove_calls = []
        self.run_calls = []

    def prove_ready(self, settings, *, lease=None):
        self.prove_calls.append(lease)
        return self.readiness

    def run(
        self,
        command,
        *,
        lease=None,
        deadline_seconds=None,
        watch_progress=False,
        reducer=None,
    ):
        self.run_calls.append((tuple(command), lease))
        return self.run_result


class TestFailClosedDefaults:
    def test_default_folder_admission_never_admits(self, tmp_path):
        result = termux_storage.default_folder_admission().admit(
            str(tmp_path), for_run=True
        )
        assert result.admitted is False
        assert result.lease is None
        assert result.reason

    def test_default_tool_readiness_refuses_a_missing_media_tool(self, settings):
        from dataclasses import replace

        missing = replace(settings, ffmpeg_path="ffmpeg-definitely-not-installed")
        readiness = termux_media.default_tool_runner().prove_ready(
            missing, lease=None
        )
        assert readiness.ready is False
        assert readiness.lines
        assert readiness.problem

    def test_default_tool_runner_is_the_owned_runner(self, settings):
        runner = termux_media.default_tool_runner()
        assert isinstance(runner, termux_media.OwnedToolRunner)


class TestCheckCleanup:
    def test_denied_folder_is_not_ready_and_tools_run_without_a_lease(
        self, tmp_path, settings
    ):
        admission = FakeAdmission(
            termux_storage.AdmissionResult(False, "not your folder")
        )
        tools = FakeTools(termux_media.ToolReadiness(True, ("ok",)))
        report = termux_entry_check(str(tmp_path), settings, admission, tools)
        assert report.ready is False
        assert report.exit_code == 1
        assert any("not your folder" in line for line in report.lines)
        assert tools.prove_calls == [None]
        assert admission.calls == [(str(tmp_path), False)]

    def test_admitted_folder_checks_tools_with_the_lease_and_releases_it(
        self, tmp_path, settings
    ):
        lease = FakeLease()
        admission = FakeAdmission(
            termux_storage.AdmissionResult(
                True, "storage ok", str(tmp_path), lease
            )
        )
        tools = FakeTools(
            termux_media.ToolReadiness(True, ("Media tools: ready.",), "")
        )
        report = termux_entry_check(str(tmp_path), settings, admission, tools)
        assert report.ready is True
        assert report.exit_code == 0
        assert lease.released == 1
        assert tools.prove_calls == [lease]
        assert "Media tools: ready." in report.lines

    def test_not_ready_tools_keep_the_check_not_ready(
        self, tmp_path, settings
    ):
        lease = FakeLease()
        admission = FakeAdmission(
            termux_storage.AdmissionResult(
                True, "storage ok", str(tmp_path), lease
            )
        )
        tools = FakeTools(
            termux_media.ToolReadiness(
                False, ("Media tools: missing.",), "the media tools are missing"
            )
        )
        report = termux_entry_check(str(tmp_path), settings, admission, tools)
        assert report.ready is False
        assert report.problem == "the media tools are missing"
        assert lease.released == 1

    def test_no_folder_skips_folder_admission_and_reports_unchecked(
        self, settings
    ):
        admission = FakeAdmission(
            termux_storage.AdmissionResult(True, "should not be used")
        )
        tools = FakeTools(
            termux_media.ToolReadiness(True, ("Media tools: ready.",), "")
        )
        report = termux_entry_check(None, settings, admission, tools)
        assert admission.calls == []
        assert report.ready is True
        assert any("not checked" in line for line in report.lines)

    def test_a_failed_release_makes_the_check_not_ready(
        self, tmp_path, settings
    ):
        lease = FakeLease()
        lease.fail = True
        admission = FakeAdmission(
            termux_storage.AdmissionResult(
                True, "storage ok", str(tmp_path), lease
            )
        )
        tools = FakeTools(
            termux_media.ToolReadiness(True, ("Media tools: ready.",), "")
        )
        report = termux_entry_check(str(tmp_path), settings, admission, tools)
        assert report.ready is False
        assert report.exit_code == 1


class TestRunCleanup:
    def test_denied_admission_reports_unfinished_and_asks_no_tools(
        self, tmp_path, settings
    ):
        admission = FakeAdmission(
            termux_storage.AdmissionResult(False, "not safe")
        )
        tools = FakeTools(termux_media.ToolReadiness(True, ("ok",)))
        report = termux_entry_run(str(tmp_path), settings, admission, tools)
        assert report.exit_code == 1
        assert report.complete is False
        assert any("not safe" in line for line in report.lines)
        assert tools.prove_calls == []
        assert admission.calls == [(str(tmp_path), True)]

    def test_not_ready_tools_stop_before_any_work(
        self, tmp_path, settings
    ):
        lease = FakeLease()
        admission = FakeAdmission(
            termux_storage.AdmissionResult(
                True, "storage ok", str(tmp_path), lease
            )
        )
        tools = FakeTools(
            termux_media.ToolReadiness(
                False, ("Media tools: missing.",), "the media tools are missing"
            )
        )
        report = termux_entry_run(str(tmp_path), settings, admission, tools)
        assert report.exit_code == 1
        assert lease.released == 1
        assert tools.run_calls == []

    def test_ready_handlers_still_fail_closed_until_the_engine_is_wired(
        self, tmp_path, settings
    ):
        lease = FakeLease()
        admission = FakeAdmission(
            termux_storage.AdmissionResult(
                True, "storage ok", str(tmp_path), lease
            )
        )
        tools = FakeTools(
            termux_media.ToolReadiness(True, ("Media tools: ready.",), "")
        )
        report = termux_entry_run(str(tmp_path), settings, admission, tools)
        assert report.exit_code == 1
        assert report.complete is False
        assert tools.run_calls == []
        assert lease.released == 1


def termux_entry_check(folder, settings, admission, tools):
    from core import termux_entry

    return termux_entry.check_cleanup(
        folder, settings, admission=admission, tools=tools
    )


def termux_entry_run(folder, settings, admission, tools):
    from core import termux_entry

    return termux_entry.run_cleanup(
        folder, settings, admission=admission, tools=tools
    )


class TestFolderInputRules:
    def test_real_run_accepts_only_an_existing_dated_day_folder(self, tmp_path):
        from core import termux_entry

        good = tmp_path / "Recordings-20260105"
        good.mkdir()
        plain = tmp_path / "20260105"
        plain.mkdir()
        bad_date = tmp_path / "Recordings-20261301"
        bad_date.mkdir()
        bad_name = tmp_path / "Recordings"
        bad_name.mkdir()
        assert termux_entry.run_folder_problem(str(good)) is None
        assert termux_entry.run_folder_problem(str(plain)) is None
        for path in (bad_date, bad_name, tmp_path / "missing"):
            problem = termux_entry.run_folder_problem(str(path))
            assert problem
        assert termux_entry.run_folder_problem(None)

    def test_readiness_folder_need_not_carry_a_date_but_must_exist(
        self, tmp_path
    ):
        from core import termux_entry

        folder = tmp_path / "some private folder"
        folder.mkdir()
        assert termux_entry.check_folder_problem(str(folder)) is None
        assert termux_entry.check_folder_problem(None) is None
        assert termux_entry.check_folder_problem(str(tmp_path / "missing"))


class TestReportObjects:
    def test_readiness_report_exit_and_ending(self):
        ready = termux_reports.ReadinessReport(True, ("x",), "")
        not_ready = termux_reports.ReadinessReport(False, ("x",), "bad")
        assert ready.exit_code == 0
        assert not_ready.exit_code == 1
        assert ready.ending
        assert not_ready.ending

    def test_run_report_completeness(self):
        assert termux_reports.RunReport(0, ("done",), "ok").complete
        assert not termux_reports.RunReport(1, ("no",), "bad").complete
