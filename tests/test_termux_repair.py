"""Termux optional index repair, local rescue and machine-fault behaviour."""

import os
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from core import cleanup_engine
from core import termux_entry
from core import termux_media
from core import termux_repair
from core.termux_settings import CleanupSettings

from test_cleanup_engine import (
    DAY_FOLDER_NAME,
    FakeClock,
    FakeRecordingTool,
    make_engine,
    note_lines,
    snapshot,
    write_clip,
)


def _note_kinds(day_folder, kind):
    return [line for line in note_lines(day_folder) if line.startswith(kind)]


def _broken_clip(person, name, tool, *, seconds=10.0):
    """Write a Clip that will not open but still declares its streams."""
    path = write_clip(person, name, tool, frames=300, seconds=seconds)
    tool.declared[str(path)] = seconds
    del tool.media[str(path)]
    return path


def _rebuild_commands(tool):
    return [
        command
        for command in tool.commands
        if "-dst" in command
    ]


def _settings(**overrides):
    values = dict(
        log_level="INFO",
        ffmpeg_path=shutil.which("ffmpeg") or "ffmpeg",
        disk_warn_gb=10.0,
        disk_stop_gb=2.0,
        empty_clips="drop",
        thin_days="keep-going",
        pictureless_day_file="black",
        stray_day_file="adopt",
        leftover_originals="finish",
        staging_root="/tmp/staging",
        originals="keep",
        untrunc_path=None,
    )
    values.update(overrides)
    return CleanupSettings(**values)


needs_real_tools = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
    reason="real ffmpeg and ffprobe are not installed",
)


def _write_fake_native_tool(path, *, mode="copy"):
    """Write a Python stand-in for a native index-rebuild executable."""
    source = f"""\
import os
import shutil
import sys
from pathlib import Path

args = sys.argv[1:]
mode = {mode!r}
if mode == "sleep":
    import time
    time.sleep(30)
if mode == "nothing":
    sys.exit(1)
if mode == "garbage":
    output = args[args.index("-dst") + 1]
    Path(output).write_bytes(b"not media")
    sys.exit(0)
# Copy the reference Clip to the requested output: a valid readable result.
output = args[args.index("-dst") + 1]
reference = args[-2]
Path(output).parent.mkdir(parents=True, exist_ok=True)
shutil.copyfile(reference, output)
"""
    path.write_text(source, encoding="utf-8")
    return str(path)


class ScriptToolRunner:
    """Run the fake native script through Python; use real tools otherwise."""

    def __init__(self, script_path, *, fail_tool_call=None):
        self.script_path = str(script_path)
        self.inner = termux_media.OwnedToolRunner()
        self.commands = []
        self.tool_calls = 0
        self.fail_tool_call = fail_tool_call

    def prove_ready(self, settings, *, lease=None):
        return self.inner.prove_ready(settings, lease=lease)

    def cancel(self):
        self.inner.cancel()

    def run(
        self,
        command,
        *,
        lease=None,
        deadline_seconds=None,
        watch_progress=False,
        reducer=None,
    ):
        command = list(command)
        self.commands.append(command)
        is_tool = bool(command) and os.path.abspath(
            command[0]
        ) == os.path.abspath(self.script_path)
        if is_tool:
            self.tool_calls += 1
            if self.fail_tool_call is not None and self.fail_tool_call(
                self.tool_calls
            ):
                return termux_media.ToolResult(
                    return_code=-1,
                    output="",
                    problem=termux_media.TOOL_TIMED_OUT_PROBLEM,
                )
            command = [sys.executable, self.script_path, *command[1:]]
        return self.inner.run(
            command,
            lease=lease,
            deadline_seconds=deadline_seconds,
            watch_progress=watch_progress,
            reducer=reducer,
        )


@needs_real_tools
class TestNativeRepairReadiness:
    def test_default_settings_choose_disabled_index_repair(self):
        runner = ScriptToolRunner("unused")
        repair = termux_repair.repair_for_settings(
            _settings(untrunc_path=None), tools=runner
        )
        assert isinstance(repair, termux_repair.DisabledIndexRepair)
        readiness = repair.check_readiness()
        assert readiness.ready is True
        assert readiness.rebuild_available is False
        assert "disabled" in " ".join(readiness.lines).casefold()
        assert repair.can_rebuild() is False
        assert runner.commands == []

    def test_configured_tool_must_be_an_absolute_existing_native_executable(
        self, tmp_path
    ):
        runner = ScriptToolRunner("unused")
        relative = termux_repair.NativeIndexRepair(
            "untrunc",
            video_tool=_settings().ffmpeg_path,
            tools=runner,
            native_check=lambda _path: True,
        )
        readiness = relative.check_readiness()
        assert readiness.ready is False
        assert readiness.rebuild_available is False
        assert "absolute" in " ".join(readiness.lines).casefold()
        assert relative.can_rebuild() is False

        missing = termux_repair.NativeIndexRepair(
            str(tmp_path / "missing-tool"),
            video_tool=_settings().ffmpeg_path,
            tools=runner,
            native_check=lambda _path: True,
        )
        not_found = missing.check_readiness()
        assert not_found.ready is False
        assert not_found.rebuild_available is False
        assert "not" in " ".join(not_found.lines).casefold()

        fake = tmp_path / "fake-tool.py"
        _write_fake_native_tool(fake)
        foreign = termux_repair.NativeIndexRepair(
            str(fake),
            video_tool=_settings().ffmpeg_path,
            tools=runner,
            native_check=lambda _path: False,
        )
        refused = foreign.check_readiness()
        assert refused.ready is False
        assert "native" in " ".join(refused.lines).casefold()
        assert foreign.can_rebuild() is False
        assert runner.commands == []

        windows_binary = tmp_path / "untrunc.exe"
        windows_binary.write_bytes(b"MZ" + b"\0" * 64)
        pe = termux_repair.NativeIndexRepair(
            str(windows_binary),
            video_tool=_settings().ffmpeg_path,
            tools=runner,
        )
        pe_readiness = pe.check_readiness()
        assert pe_readiness.ready is False
        assert "native" in " ".join(pe_readiness.lines).casefold()
        assert pe.can_rebuild() is False
        assert runner.commands == []

    def test_working_configured_tool_passes_real_fixture_repair_and_read_back(
        self, tmp_path
    ):
        script = _write_fake_native_tool(tmp_path / "native-untrunc.py")
        scratch_parent = tmp_path / "private-scratch"
        scratch_parent.mkdir()
        runner = ScriptToolRunner(script)
        repair = termux_repair.NativeIndexRepair(
            os.path.abspath(script),
            video_tool=_settings().ffmpeg_path,
            tools=runner,
            scratch_parent=str(scratch_parent),
            deadline_seconds=30.0,
            native_check=lambda _path: True,
        )
        assert repair.can_rebuild() is False

        readiness = repair.check_readiness()

        assert readiness.ready is True, readiness
        assert readiness.rebuild_available is True
        assert repair.can_rebuild() is True
        assert "ready" in " ".join(readiness.lines).casefold()
        # The bounded rebuild was really asked, and all proof scratch is gone.
        assert any("-dst" in command for command in runner.commands)
        assert list(scratch_parent.iterdir()) == []

    def test_requested_tool_that_fails_fixture_proof_fails_readiness(
        self, tmp_path
    ):
        for mode in ("nothing", "garbage"):
            script = _write_fake_native_tool(
                tmp_path / f"broken-{mode}.py", mode=mode
            )
            runner = ScriptToolRunner(script)
            repair = termux_repair.NativeIndexRepair(
                os.path.abspath(script),
                video_tool=_settings().ffmpeg_path,
                tools=runner,
                scratch_parent=str(tmp_path),
                deadline_seconds=30.0,
                native_check=lambda _path: True,
            )
            readiness = repair.check_readiness()
            assert readiness.ready is False, mode
            assert readiness.rebuild_available is False
            assert readiness.problem
            assert repair.can_rebuild() is False

    def test_requested_tool_that_times_out_fails_readiness(self, tmp_path):
        script = _write_fake_native_tool(tmp_path / "slow.py", mode="copy")

        class TimeoutRunner:
            def run(self, command, **kwargs):
                return termux_media.ToolResult(
                    return_code=-1,
                    output="",
                    problem=termux_media.TOOL_TIMED_OUT_PROBLEM,
                )

        repair = termux_repair.NativeIndexRepair(
            os.path.abspath(script),
            video_tool=_settings().ffmpeg_path,
            tools=TimeoutRunner(),
            scratch_parent=str(tmp_path),
            deadline_seconds=1.0,
            native_check=lambda _path: True,
        )
        readiness = repair.check_readiness()
        assert readiness.ready is False
        assert readiness.rebuild_available is False
        assert repair.can_rebuild() is False
        assert list(tmp_path.iterdir()) == [Path(script)]

    def test_runtime_launch_timeout_and_disappearing_tool_are_machine_faults(
        self, tmp_path
    ):
        script = _write_fake_native_tool(tmp_path / "native-untrunc.py")
        reference = tmp_path / "reference.mp4"
        reference.write_bytes(b"fixture")
        broken = tmp_path / "broken.mp4"
        broken.write_bytes(b"broken")
        output = tmp_path / "out.mp4"

        class LaunchFaultRunner(ScriptToolRunner):
            def __init__(self, script_path, problem):
                super().__init__(script_path)
                self.problem = problem
                self.fail_after_proof = False

            def run(self, command, **kwargs):
                if self.fail_after_proof and str(command[0]).endswith(
                    "native-untrunc.py"
                ):
                    return termux_media.ToolResult(
                        return_code=-1, output="", problem=self.problem
                    )
                return super().run(command, **kwargs)

        for problem in (
            termux_media.TOOL_TIMED_OUT_PROBLEM,
            termux_media.TOOL_LAUNCH_FAILED_PROBLEM,
        ):
            runner = LaunchFaultRunner(script, problem)
            repair = termux_repair.NativeIndexRepair(
                os.path.abspath(script),
                video_tool=_settings().ffmpeg_path,
                tools=runner,
                scratch_parent=str(tmp_path),
                deadline_seconds=30.0,
                native_check=lambda _path: True,
            )
            assert repair.check_readiness().ready is True
            runner.fail_after_proof = True
            attempt = repair.rebuild(str(reference), str(broken), str(output))
            assert attempt.started is False
            assert attempt.wrote is False

        # A tool that passes its proof and then disappears is the same fault.
        disappearing = tmp_path / "will-vanish.py"
        _write_fake_native_tool(disappearing)
        runner = ScriptToolRunner(disappearing)
        repair = termux_repair.NativeIndexRepair(
            os.path.abspath(disappearing),
            video_tool=_settings().ffmpeg_path,
            tools=runner,
            scratch_parent=str(tmp_path),
            deadline_seconds=30.0,
            native_check=lambda _path: True,
        )
        assert repair.check_readiness().ready is True
        disappearing.unlink()
        attempt = repair.rebuild(str(reference), str(broken), str(output))
        assert attempt.started is False
        assert attempt.wrote is False


@needs_real_tools
class TestEntryRepairWiring:
    def test_configured_working_tool_passes_entry_readiness(
        self, tmp_path, monkeypatch
    ):
        from test_termux_day import make_day

        script = _write_fake_native_tool(tmp_path / "native-untrunc.py")
        home, staging, day, settings, admission, adapter = make_day(
            tmp_path, untrunc_path=os.path.abspath(script)
        )
        monkeypatch.setattr(termux_repair, "_default_native_check", lambda _p: True)
        runner = ScriptToolRunner(script)
        report = termux_entry.check_cleanup(
            None, settings, admission=admission, tools=runner
        )
        assert report.ready is True, report.lines
        assert any(
            "Index rebuild: ready" in line for line in report.lines
        )
        assert any("-dst" in command for command in runner.commands)

    def test_configured_broken_tool_fails_entry_readiness(
        self, tmp_path, monkeypatch
    ):
        from test_termux_day import make_day

        script = _write_fake_native_tool(
            tmp_path / "broken-untrunc.py", mode="nothing"
        )
        home, staging, day, settings, admission, adapter = make_day(
            tmp_path, untrunc_path=os.path.abspath(script)
        )
        monkeypatch.setattr(termux_repair, "_default_native_check", lambda _p: True)
        runner = ScriptToolRunner(script)
        report = termux_entry.check_cleanup(
            None, settings, admission=admission, tools=runner
        )
        assert report.ready is False
        assert report.exit_code == 1
        assert any(
            "Index rebuild: not ready" in line for line in report.lines
        )
        assert report.problem

    def test_configured_broken_tool_refuses_a_real_run_before_changes(
        self, tmp_path, monkeypatch
    ):
        from test_termux_day import make_day, note_text, run_day

        script = _write_fake_native_tool(
            tmp_path / "broken-untrunc.py", mode="nothing"
        )
        home, staging, day, settings, admission, adapter = make_day(
            tmp_path, untrunc_path=os.path.abspath(script)
        )
        person = day / "Alif"
        person.mkdir()
        original = person / "Alif_20260105_225000.mp4"
        original.write_bytes(
            (Path(__file__).parent.parent / "tools" / "untrunc" / "test-reference.mp4").read_bytes()
        )
        before = original.read_bytes()
        monkeypatch.setattr(termux_repair, "_default_native_check", lambda _p: True)
        report = run_day(
            day, settings, admission, tools=ScriptToolRunner(script)
        )
        assert report.exit_code == 1
        assert original.read_bytes() == before
        assert note_text(day) == ""
        assert sorted(p.name for p in person.iterdir()) == [original.name]


@needs_real_tools
class TestWorkingAndInterruptedRepairRun:
    def _fixture_day(self, tmp_path, script, *, fail_tool_call=None):
        from test_termux_day import make_day

        home, staging, day, settings, admission, adapter = make_day(
            tmp_path, untrunc_path=os.path.abspath(script)
        )
        person = day / "Alif"
        person.mkdir()
        reference = person / "Alif_20260105_225000.mp4"
        reference.write_bytes(
            (Path(__file__).parent.parent / "tools" / "untrunc" / "test-reference.mp4").read_bytes()
        )
        broken = person / "Alif_20260105_233000.mp4"
        broken.write_bytes(
            (Path(__file__).parent.parent / "tools" / "untrunc" / "test-broken.mp4").read_bytes()
        )
        runner = ScriptToolRunner(script, fail_tool_call=fail_tool_call)
        return day, settings, admission, runner, reference, broken

    def test_enabling_working_native_tool_repairs_fixture_using_same_person_reference(
        self, tmp_path, monkeypatch
    ):
        from dataclasses import replace

        from test_termux_day import note_text, run_day

        script = _write_fake_native_tool(tmp_path / "native-untrunc.py")
        monkeypatch.setattr(termux_repair, "_default_native_check", lambda _p: True)
        day, settings, admission, runner, reference, broken = self._fixture_day(
            tmp_path, script
        )
        # Disabled by default: the broken Clip is left unfinished with no
        # permanent verdict, and the healthy reference is not built into a day.
        disabled = run_day(
            day,
            replace(settings, untrunc_path=None),
            admission,
            tools=runner,
        )
        assert disabled.exit_code == 1
        disabled_note = note_text(day)
        for mark in ("REBUILT", "LOST", "EMPTY", "FIXED", "MERGED", "COMPLETE"):
            assert mark not in disabled_note
        assert broken.exists()
        assert reference.exists()

        # Enabling a proved tool revisits the Clip and uses the same-person
        # healthy reference in the existing reference order.
        report = run_day(day, settings, admission, tools=runner)
        assert report.exit_code == 0, report.lines
        note = note_text(day)
        assert "REBUILT" in note
        assert "COMPLETE" in note
        assert broken.exists()
        assert reference.exists()
        runtime = [
            command
            for command in runner.commands
            if command and os.path.abspath(command[0]) == os.path.abspath(script)
            and command[-1].endswith(broken.name)
        ]
        assert len(runtime) == 1
        assert os.path.abspath(runtime[0][-2]) == os.path.abspath(str(reference))

    def test_timeout_during_repair_is_retryable_and_rerun_revisits_clip(
        self, tmp_path, monkeypatch
    ):
        from test_termux_day import note_text, run_day

        script = _write_fake_native_tool(tmp_path / "native-untrunc.py")
        monkeypatch.setattr(termux_repair, "_default_native_check", lambda _p: True)
        # Call 1 is the readiness fixture proof; call 2 is the runtime rebuild.
        day, settings, admission, runner, reference, broken = self._fixture_day(
            tmp_path, script, fail_tool_call=lambda call: call == 2
        )
        first = run_day(day, settings, admission, tools=runner)
        assert first.exit_code == 1
        note = note_text(day)
        for mark in ("REBUILT", "LOST", "EMPTY", "FIXED", "MERGED", "COMPLETE"):
            assert mark not in note
        assert broken.exists()
        assert reference.exists()

        second = run_day(day, settings, admission, tools=runner)
        assert second.exit_code == 0, second.lines
        note = note_text(day)
        assert note.count("REBUILT") == 1
        assert "COMPLETE" in note
        assert broken.exists()


class TestDisabledIndexRepairInTheLadder:
    def test_disabled_rebuild_still_builds_a_local_sound_rescue(
        self, tmp_path
    ):
        day_folder = tmp_path / DAY_FOLDER_NAME
        day_folder.mkdir()
        tool = FakeRecordingTool()
        clock = FakeClock()
        bin_folder = tmp_path / "bin"
        bin_folder.mkdir()
        person = day_folder / "Alif"
        person.mkdir()
        broken = _broken_clip(person, "Alif_260105_233000.mp4", tool)
        # The index is gone, but the sound decodes cleanly for five seconds.
        tool.sounds[str(broken)] = (0, 5_000_000)

        engine = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            repair=termux_repair.DisabledIndexRepair(),
        )
        # Android/local sound rescue is kept: attach the Android file adapter
        # for this run so the Windows picture-first omission rule does not apply.
        from core import termux_day, termux_storage

        engine._file_ops = termux_day.TermuxFileOps(termux_storage.LocalStorageOS())
        result = engine.run()

        assert result.exit_code == cleanup_engine.EXIT_COMPLETE, result.reason
        assert (day_folder / "Alif_20260105_233000.mp4").is_file()
        assert _rebuild_commands(tool) == []
        assert _note_kinds(day_folder, "LOST") == []
        assert _note_kinds(day_folder, "EMPTY") == []
        assert any(
            "color=c=black" in " ".join(command) for command in tool.commands
        )

    def test_disabled_rebuild_leaves_a_no_sound_clip_unfinished_without_verdict(
        self, tmp_path
    ):
        day_folder = tmp_path / DAY_FOLDER_NAME
        day_folder.mkdir()
        tool = FakeRecordingTool()
        clock = FakeClock()
        bin_folder = tmp_path / "bin"
        bin_folder.mkdir()
        person = day_folder / "Alif"
        person.mkdir()
        broken = _broken_clip(person, "Alif_260105_233000.mp4", tool)
        before = snapshot(person)

        result = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            repair=termux_repair.DisabledIndexRepair(),
        ).run()

        assert result.exit_code == cleanup_engine.EXIT_STOPPED
        assert result.summary.complete is False
        assert snapshot(person) == before
        assert broken.is_file()
        assert _note_kinds(day_folder, "LOST") == []
        assert _note_kinds(day_folder, "EMPTY") == []
        assert _note_kinds(day_folder, "COMPLETE") == []
        assert _note_kinds(day_folder, "FIXED") == []
        assert _note_kinds(day_folder, "MERGED") == []
        assert _rebuild_commands(tool) == []
        read = " ".join(
            list(result.messages)
            + list(result.summary.report_lines())
            + [result.reason]
        )
        assert "index repair" in read.casefold()

    def test_disabled_rebuild_still_cuts_and_salvages_a_rotten_clip(
        self, tmp_path
    ):
        day_folder = tmp_path / DAY_FOLDER_NAME
        day_folder.mkdir()
        tool = FakeRecordingTool()
        clock = FakeClock()
        bin_folder = tmp_path / "bin"
        bin_folder.mkdir()
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0
        )
        tool.damaged_clips.add(str(source))
        tool.prefixes[str(source)] = 5.0
        tool.declared[str(source)] = 10.0
        # The segmenter's first five seconds are clean and enter the day.
        tool.cut_plan[str(source)] = [(150, 5.0)]

        result = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            repair=termux_repair.DisabledIndexRepair(),
        ).run()

        assert result.exit_code == cleanup_engine.EXIT_COMPLETE, result.reason
        assert _rebuild_commands(tool) == []
        assert len(_note_kinds(day_folder, "SALVAGED")) == 1
        assert _note_kinds(day_folder, "LOST") == []
        assert _note_kinds(day_folder, "EMPTY") == []
        assert (bin_folder / source.name).is_file()
