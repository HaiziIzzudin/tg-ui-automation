"""Tests for ticket 18-02: safe per-run reboot handoff and owned tool lifetime.

No real reboot is requested. Folder pair, checkpoint/guard and tool lifetime
tests use disposable folders; the parent-death case runs real short-lived Python
processes in a temporary folder.
"""

from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import daily_cleanup
from core import handoff
from core import cleanup_engine
from core import cleanup_stop
from core.cleanup_engine import (
    EXIT_STOPPED,
    DayCleanup,
    HandoffStopRequested,
    MutationGuardDenied,
)
from core.cleanup_gate import ProcessingGate
from core.tool_supervisor import ToolSupervisor


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    monkeypatch.setenv("TGUI_HANDOFF_STATE_DIR", str(tmp_path / "handoff"))
    monkeypatch.setenv("CLEANUP_GATE", "off")


# ---------------------------------------------------------------------------
# Per-invocation checkpoint and force eligibility
# ---------------------------------------------------------------------------


class TestPerRunBookkeeping:
    def test_two_day_folders_keep_independent_checkpoints_and_eligibility(self, tmp_path):
        folder_a = tmp_path / "Clips-20260105"
        folder_b = tmp_path / "Clips-20260106"
        folder_a.mkdir()
        folder_b.mkdir()
        identity_a = handoff.ProcessIdentity(8101, 100.5, "python.exe")
        identity_b = handoff.ProcessIdentity(8202, 200.5, "python.exe")

        assert handoff.record_worker_checkpoint(
            "daily_cleanup",
            safe=True,
            identity=identity_a,
            phase="boundary",
            day_folder=str(folder_a),
        )
        assert handoff.record_worker_checkpoint(
            "daily_cleanup",
            safe=False,
            identity=identity_b,
            phase="mutation",
            detail="publishing in the other day",
            day_folder=str(folder_b),
        )

        payload_a, problem_a = handoff.read_worker_checkpoint(
            "daily_cleanup", identity=identity_a
        )
        payload_b, problem_b = handoff.read_worker_checkpoint(
            "daily_cleanup", identity=identity_b
        )
        assert problem_a == "" and payload_a["pid"] == 8101
        assert payload_a["safe"] is True
        assert problem_b == "" and payload_b["pid"] == 8202
        assert payload_b["safe"] is False
        assert payload_b["phase"] == "mutation"

        with handoff.worker_force_eligibility(
            "daily_cleanup", identity_a, day_folder=str(folder_a)
        ) as (eligible, reason):
            assert eligible, reason
        with handoff.worker_force_eligibility(
            "daily_cleanup", identity_b, day_folder=str(folder_b)
        ) as (eligible, reason):
            assert not eligible
            assert "boundary" in reason
        with handoff.worker_force_eligibility(
            "daily_cleanup", identity_a, day_folder=str(folder_b)
        ) as (eligible, reason):
            assert not eligible
            assert "different Day Folder" in reason

        # A relative/case alias of the same physical folder still matches.
        alias_a = os.path.join(str(tmp_path), ".", "clips-20260105")
        with handoff.worker_force_eligibility(
            "daily_cleanup", identity_a, day_folder=alias_a
        ) as (eligible, reason):
            assert eligible, reason

    def test_one_runs_guard_does_not_block_another_runs_force_eligibility(
        self, tmp_path
    ):
        folder_a = tmp_path / "Clips-20260105"
        folder_b = tmp_path / "Clips-20260106"
        folder_a.mkdir()
        folder_b.mkdir()
        identity_a = handoff.ProcessIdentity(8301, 300.5, "python.exe")
        identity_b = handoff.ProcessIdentity(8402, 400.5, "python.exe")
        handoff.record_worker_checkpoint(
            "daily_cleanup",
            safe=True,
            identity=identity_a,
            phase="boundary",
            day_folder=str(folder_a),
        )
        with handoff.worker_mutation_guard(
            "daily_cleanup",
            "publishing B",
            identity=identity_b,
            day_folder=str(folder_b),
        ) as permitted:
            assert permitted is True
            with handoff.worker_force_eligibility(
                "daily_cleanup", identity_a, day_folder=str(folder_a)
            ) as (eligible, reason):
                assert eligible, reason
            with handoff.worker_force_eligibility(
                "daily_cleanup", identity_b, day_folder=str(folder_b)
            ) as (eligible, _reason):
                assert not eligible
        # B's own boundary is safe again after its guarded step ends.
        with handoff.worker_force_eligibility(
            "daily_cleanup", identity_b, day_folder=str(folder_b)
        ) as (eligible, reason):
            assert eligible, reason

    def test_safe_stop_ack_is_bound_to_process_and_day_folder(self, tmp_path):
        folder_a = tmp_path / "Clips-20260105"
        folder_b = tmp_path / "Clips-20260106"
        identity_a = handoff.ProcessIdentity(8501, 500.5, "python.exe")
        identity_b = handoff.ProcessIdentity(8502, 501.5, "python.exe")
        assert handoff.write_safe_stop_ack(
            "daily_cleanup", identity_a, day_folder=str(folder_a)
        )
        assert handoff.write_safe_stop_ack(
            "daily_cleanup", identity_b, day_folder=str(folder_b)
        )
        assert handoff.read_safe_stop_ack(
            8501, 500.5, program="daily_cleanup", day_folder=str(folder_a)
        )
        assert handoff.read_safe_stop_ack(
            8502, 501.5, program="daily_cleanup", day_folder=str(folder_b)
        )
        assert not handoff.read_safe_stop_ack(
            8501, 500.5, program="daily_cleanup", day_folder=str(folder_b)
        )
        assert not handoff.read_safe_stop_ack(
            8501, 999.0, program="daily_cleanup", day_folder=str(folder_a)
        )


# ---------------------------------------------------------------------------
# Mutation guard denial and protected-write boundary
# ---------------------------------------------------------------------------


class TestGuardAndBoundary:
    def test_denied_worker_guard_reports_false_and_never_claims_safe(self, tmp_path, monkeypatch):
        monkeypatch.setattr(handoff, "_acquire_worker_lock", lambda fd, timeout: False)
        identity = handoff.ProcessIdentity(8601, 600.5, "python.exe")
        entered = False
        with handoff.worker_mutation_guard(
            "daily_cleanup",
            "publishing",
            identity=identity,
            day_folder=str(tmp_path),
        ) as permitted:
            assert permitted is False
            entered = True
            payload, problem = handoff.read_worker_checkpoint(
                "daily_cleanup", identity=identity
            )
            assert problem == ""
            assert payload["safe"] is False
            assert payload["phase"] == "guard_denied"
        assert entered
        payload, _ = handoff.read_worker_checkpoint(
            "daily_cleanup", identity=identity
        )
        assert payload["safe"] is False

    def test_denied_guard_does_not_permit_the_write(self, tmp_path):
        day_folder = tmp_path / "Clips-20260105"
        day_folder.mkdir()

        def denied_guard(detail):
            @contextmanager
            def guard():
                yield False

            return guard()

        engine = DayCleanup(str(day_folder), mutation_guard=denied_guard)
        wrote = []
        with pytest.raises(MutationGuardDenied):
            with engine._guard_mutation("publishing a day file"):
                wrote.append("write happened")
        assert wrote == []

    def test_stop_during_protected_mutation_reaches_safe_boundary(self, tmp_path):
        from test_cleanup_engine import (
            FakeClock,
            FakeRecordingTool,
            make_engine,
            write_clip,
        )

        day_folder = tmp_path / "Clips-20260105"
        day_folder.mkdir()
        tool = FakeRecordingTool()
        clock = FakeClock()
        bin_folder = tmp_path / "bin"
        bin_folder.mkdir()
        alice_folder = day_folder / "Alice"
        bob_folder = day_folder / "Bob"
        alice_folder.mkdir()
        bob_folder.mkdir()
        alice = write_clip(
            alice_folder, "Alice_260105_230000.mp4", tool, frames=300, seconds=10.0
        )
        bob = write_clip(
            bob_folder, "Bob_260105_233000.mp4", tool, frames=300, seconds=10.0
        )

        engine = make_engine(day_folder, tool, bin_folder, clock)
        state = {"stop": False}

        def guard(detail):
            @contextmanager
            def manager():
                if "publishing" in detail:
                    state["stop"] = True
                yield True

            return manager()

        engine._mutation_callback = guard
        engine._stop_requested = lambda: state["stop"]
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        assert (day_folder / "Alice_20260105_230000.mp4").is_file()
        assert not alice.exists()
        assert bob.is_file()
        assert bob_folder.is_dir()
        note = (day_folder / cleanup_engine.DAY_NOTE_NAME).read_text(encoding="utf-8")
        assert "COMPLETE" not in note

    def test_stop_before_dispatch_launches_no_tool_and_changes_nothing(self, tmp_path):
        day_folder = tmp_path / "Clips-20260105"
        day_folder.mkdir()
        person = day_folder / "Alice"
        person.mkdir()
        clip = person / "Alice_260105_230000.mp4"
        clip.write_bytes(b"original bytes")
        before = sorted(day_folder.rglob("*"))

        class NoSpawnSupervisor:
            def spawn(self, *args, **kwargs):
                raise AssertionError("no tool may start after stop")

            def shutdown_and_confirm(self):
                return True, ""

        engine = DayCleanup(
            str(day_folder),
            process_supervisor=NoSpawnSupervisor(),
            stop_requested=lambda: True,
            capability_probe=lambda: (_ for _ in ()).throw(
                AssertionError("no probe may run after stop")
            ),
        )
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        assert "before any work or tool dispatch" in result.reason
        assert sorted(day_folder.rglob("*")) == before
        assert clip.read_bytes() == b"original bytes"

    def test_stop_blocks_a_new_publication_but_not_an_already_entered_one(self, tmp_path):
        day_folder = tmp_path / "Clips-20260105"
        day_folder.mkdir()

        class FakeSupervisor:
            def spawn(self, *args, **kwargs):
                raise AssertionError("no tool spawn")

        state = {"stop": False}

        def guarded(detail):
            @contextmanager
            def manager():
                yield True

            return manager()

        engine = DayCleanup(
            str(day_folder),
            process_supervisor=FakeSupervisor(),
            stop_requested=lambda: state["stop"],
            mutation_guard=guarded,
        )
        from core import recording_exclusion

        scope = recording_exclusion.acquire_finish_scope(
            str(day_folder), "Alice", [], include_person_folder=False
        )
        engine._active_recording_exclusion = scope
        wrote = []
        state["stop"] = True
        with pytest.raises(HandoffStopRequested):
            with engine._guard_mutation("publishing a day file or disposing Originals"):
                wrote.append("new publication")
        assert wrote == []

        state["stop"] = False
        with engine._guard_mutation("publishing a day file or disposing Originals"):
            state["stop"] = True
            wrote.append("already entered")
        assert wrote == ["already entered"]

        # The stop's own note summary is still allowed through.
        with engine._guard_mutation("writing the day note"):
            wrote.append("stop summary")
        assert wrote == ["already entered", "stop summary"]
        scope.release()

    def test_stop_during_gate_hold_returns_without_work(self, tmp_path):
        day_folder = tmp_path / "Clips-20260105"
        day_folder.mkdir()
        person = day_folder / "Alice"
        person.mkdir()
        clip = person / "Alice_260105_230000.mp4"
        clip.write_bytes(b"original bytes")
        before = sorted(day_folder.rglob("*"))

        clock = {"now": 0.0}

        def sleep(seconds):
            clock["now"] += seconds

        def count_reader():
            return 5

        def stop():
            return clock["now"] >= 2.0

        gate = ProcessingGate(
            mode="count",
            threshold=1,
            settle_seconds=0,
            poll_seconds=1,
            count_reader=count_reader,
            clock=lambda: clock["now"],
            sleep=sleep,
            stop_requested=stop,
        )

        class NoSpawnSupervisor:
            def spawn(self, *args, **kwargs):
                raise AssertionError("no tool may start while gate holds")

        engine = DayCleanup(
            str(day_folder),
            gate=gate,
            process_supervisor=NoSpawnSupervisor(),
            stop_requested=stop,
        )
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        assert "Processing Gate" in result.reason
        assert sorted(day_folder.rglob("*")) == before
        assert clip.read_bytes() == b"original bytes"


# ---------------------------------------------------------------------------
# Safe-stop acknowledgment and tool shutdown
# ---------------------------------------------------------------------------


class TestAcknowledgmentAndToolShutdown:
    def test_acknowledgment_waits_for_tool_shutdown_and_refuses_uncertainty(
        self, tmp_path, monkeypatch
    ):
        day_folder = tmp_path / "Clips-20260105"
        day_folder.mkdir()
        events = []

        class FakeSupervisor:
            def __init__(self, result):
                self.result = result

            def shutdown_and_confirm(self):
                events.append("shutdown")
                return self.result

        monkeypatch.setattr(
            handoff,
            "write_safe_stop_ack",
            lambda *args, **kwargs: events.append("ack") or True,
        )
        identity = handoff.ProcessIdentity(8701, 700.5, "python.exe")

        refused = cleanup_stop.CleanupStopBoundary(
            "daily_cleanup",
            str(day_folder),
            identity=identity,
            supervisor=FakeSupervisor((False, "a child still runs")),
        )
        assert refused.mark_durable_boundary(True)
        ok, reason = refused.acknowledge_safe_stop()
        assert not ok
        assert "child still runs" in reason
        assert "ack" not in events

        events.clear()
        uncertain = cleanup_stop.CleanupStopBoundary(
            "daily_cleanup",
            str(day_folder),
            identity=identity,
            supervisor=FakeSupervisor((True, "")),
        )
        ok, reason = uncertain.acknowledge_safe_stop()
        assert not ok
        assert "durable boundary" in reason
        assert events == []

        allowed = cleanup_stop.CleanupStopBoundary(
            "daily_cleanup",
            str(day_folder),
            identity=identity,
            supervisor=FakeSupervisor((True, "")),
        )
        assert allowed.mark_durable_boundary(True)
        # First shutdown was called by mark? mark only writes the checkpoint.
        events.clear()
        ok, reason = allowed.acknowledge_safe_stop()
        assert ok, reason
        assert events == ["shutdown", "ack"]
        assert allowed.acknowledged

    def test_run_hand_run_does_not_ack_when_tool_shutdown_is_uncertain(
        self, tmp_path, monkeypatch
    ):
        day_folder = tmp_path / "Clips-20260105"
        day_folder.mkdir()

        class FakeEngine:
            def __init__(self, *args, **kwargs):
                self.stop_requested = kwargs["stop_requested"]

            def run(self):
                handoff.HandoffStateStore().update(
                    lambda _current: handoff.new_state(
                        "preparing", boot_identity="boot-A"
                    )
                )
                assert self.stop_requested() is True
                return cleanup_engine.DayResult(
                    exit_code=EXIT_STOPPED,
                    summary=None,
                    messages=(),
                    reason="stopped safely",
                )

        class UncertainSupervisor:
            def spawn(self, *args, **kwargs):
                raise AssertionError("no spawn")

            def shutdown_and_confirm(self):
                return False, "a child tool still runs"

        def build_boundary(program, day_folder_text, **kwargs):
            return original_boundary(
                program,
                day_folder_text,
                supervisor=UncertainSupervisor(),
                **{k: v for k, v in kwargs.items() if k != "supervisor"},
            )

        original_boundary = daily_cleanup.cleanup_stop.CleanupStopBoundary
        monkeypatch.setattr(daily_cleanup, "cleanup_stop", cleanup_stop)
        monkeypatch.setattr(
            daily_cleanup.cleanup_stop,
            "CleanupStopBoundary",
            build_boundary,
        )
        monkeypatch.setattr(daily_cleanup, "DayCleanup", FakeEngine)
        monkeypatch.setattr(daily_cleanup, "print_result", lambda result: None)
        monkeypatch.setattr(
            daily_cleanup,
            "config",
            type(
                "FakeConfig",
                (),
                {
                    "Config": lambda self=None: type(
                        "C",
                        (),
                        {
                            "cleanup_gate": "off",
                            "cleanup_gate_count": 2,
                            "cleanup_gate_settle_seconds": 0,
                            "cleanup_gate_poll_seconds": 1,
                            "empty_clips": "drop",
                            "pictureless_day_file": "black",
                            "thin_days": "keep-going",
                            "stray_day_file": "adopt",
                            "leftover_originals": "finish",
                        },
                    )()
                },
            )(),
        )
        monkeypatch.setattr(
            daily_cleanup,
            "disk_rule_from_settings",
            lambda: type(
                "R", (), {"ignore": True, "warn_bytes": 0, "stop_bytes": 0}
            )(),
        )
        monkeypatch.setattr(daily_cleanup, "tool_path_from_settings", lambda: "ffmpeg")
        monkeypatch.setattr(
            daily_cleanup, "untrunc_path_from_settings", lambda: "untrunc"
        )

        code = daily_cleanup.run_hand_run(str(day_folder))

        assert code == EXIT_STOPPED
        assert not handoff.read_safe_stop_ack(
            os.getpid(),
            (handoff.current_process_identity() or handoff.ProcessIdentity(None)).create_time,
            program="daily_cleanup",
            day_folder=str(day_folder),
        )

    def test_tool_supervisor_stops_and_confirms_live_child(self, tmp_path):
        marker = tmp_path / "started.txt"
        child_script = (
            "import pathlib, time; "
            f"pathlib.Path(r'{marker}').write_text('started'); "
            "time.sleep(60)"
        )
        supervisor = ToolSupervisor()
        child = supervisor.spawn([sys.executable, "-c", child_script])
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and not marker.exists():
            time.sleep(0.05)
        assert marker.exists()
        assert child.poll() is None

        ok, reason = supervisor.shutdown_and_confirm()

        assert ok, reason
        assert child.poll() is not None
        with pytest.raises(OSError):
            supervisor.spawn([sys.executable, "-c", "pass"])

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows job object test")
    def test_parent_death_ends_live_child_tool(self, tmp_path):
        repo_root = Path(__file__).resolve().parent.parent
        marker = tmp_path / "child-alive.txt"
        child_pid_file = tmp_path / "child.pid"
        parent_script = tmp_path / "parent.py"
        marker_repr = repr(str(marker))
        child_code = (
            "import pathlib, time; "
            f"pathlib.Path({marker_repr}).write_text('alive'); "
            "time.sleep(60)"
        )
        parent_script.write_text(
            "\n".join(
                [
                    "import pathlib, sys, time",
                    f"sys.path.insert(0, {str(repo_root)!r})",
                    "from core.tool_supervisor import ToolSupervisor",
                    "supervisor = ToolSupervisor()",
                    f"child_code = {child_code!r}",
                    "child = supervisor.spawn([sys.executable, '-c', child_code])",
                    f"pathlib.Path({str(child_pid_file)!r}).write_text(str(child.pid))",
                    "time.sleep(60)",
                ]
            ),
            encoding="utf-8",
        )
        parent = subprocess.Popen(
            [sys.executable, str(parent_script)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline and not child_pid_file.exists():
                if parent.poll() is not None:
                    pytest.fail("parent helper exited before starting its child")
                time.sleep(0.05)
            assert child_pid_file.exists()
            child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
            import psutil

            child = psutil.Process(child_pid)
            assert child.is_running()
            parent.kill()
            parent.wait(timeout=10)
            deadline = time.monotonic() + 10.0
            alive = True
            while time.monotonic() < deadline:
                try:
                    child = psutil.Process(child_pid)
                    if not child.is_running() or child.status() == psutil.STATUS_ZOMBIE:
                        alive = False
                        break
                except psutil.NoSuchProcess:
                    alive = False
                    break
                time.sleep(0.05)
            assert not alive, f"child tool {child_pid} survived its parent's death"
        finally:
            if parent.poll() is None:
                parent.kill()


# ---------------------------------------------------------------------------
# Wiring and entry seam
# ---------------------------------------------------------------------------


class TestWiringAndEntry:
    def test_engine_wires_supervisor_into_bounded_watch_and_shape_tools(
        self, tmp_path, monkeypatch
    ):
        day_folder = tmp_path / "Clips-20260105"
        day_folder.mkdir()
        fake_spawn = object()

        class FakeSupervisor:
            spawn = staticmethod(fake_spawn)

        engine = DayCleanup(str(day_folder), process_supervisor=FakeSupervisor())

        captured = {}

        def fake_bounded(command, reducer=None, spawn=None):
            captured["bounded_spawn"] = spawn
            return "bounded"

        monkeypatch.setattr(
            cleanup_engine.bounded_capture, "run_bounded_command", fake_bounded
        )
        assert engine._run(["ffmpeg"]) == "bounded"
        assert captured["bounded_spawn"] is fake_spawn

        def fake_watched(command, **kwargs):
            captured["watch_spawn"] = kwargs.get("spawn")
            return "watched"

        monkeypatch.setattr(
            cleanup_engine.tool_watchdog, "run_watched_command", fake_watched
        )
        assert engine._run_watched(["ffmpeg"]) == "watched"
        assert captured["watch_spawn"] is fake_spawn

        def fake_shape(tool, path, *, spawn=None):
            captured["shape_spawn"] = spawn
            return "shape"

        monkeypatch.setattr(
            cleanup_engine.clip_normalizer, "read_picture_shape", fake_shape
        )
        assert engine._read_shape("ffmpeg", str(day_folder / "x.mp4")) == "shape"
        assert callable(captured["shape_spawn"])

    def test_stop_recheck_runs_after_folder_lease(self, tmp_path, monkeypatch):
        day_folder = tmp_path / "Clips-20260105"
        day_folder.mkdir()
        constructed = []

        class FakeEngine:
            def __init__(self, *args, **kwargs):
                constructed.append(kwargs)

            def run(self):
                raise AssertionError("no engine may run after post-lease stop")

        @contextmanager
        def lease(path):
            handoff.HandoffStateStore().update(
                lambda _current: handoff.new_state(
                    "preparing", boot_identity="boot-A"
                )
            )
            yield

        monkeypatch.setattr(daily_cleanup, "day_folder_lease", lease)
        monkeypatch.setattr(daily_cleanup, "DayCleanup", FakeEngine)

        code = daily_cleanup.run_hand_run(str(day_folder))

        assert code == EXIT_STOPPED
        assert constructed == []
