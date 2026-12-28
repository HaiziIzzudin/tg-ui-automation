"""Ticket 19-11: contention, gate closure, replacement and safe restart."""

import os
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

import daily_cleanup
from core import capacity_profile as cp
from core import clip_normalizer
from core import hardware_encoding as hw
from core import recording_exclusion
from core import ultra_contention as uc
from core import ultra_parallel as up
from core import ultra_process as proc
from core import ultra_staging as staging
from core.cleanup_engine import EXIT_STOPPED, DayCleanup
from core.cleanup_gate import ProcessingGate
from core.test_seam import LegacyCommandOutcome
from test_cleanup_engine import FakeBin, FakeClock, note_lines
from test_hardware_encoding import amd_inventory, nvidia_inventory
from test_single_device_run import DAY_FOLDER_NAME, make_target, ready_index_check
from test_ultra_process import (
    FakeEnvironment,
    FakeSupervisor,
    add_clip,
    make_day,
    make_engine,
    make_snapshot,
    target_key_for,
)
from test_ultra_staging import ConcatAwareTool


def two_adapter_targets():
    nv = make_target("hevc_nvenc")
    amd = make_target("h264_amf", inventory=amd_inventory())
    return nv, amd


@pytest.fixture(autouse=True)
def quiet(monkeypatch, tmp_path):
    log_path = tmp_path / "cleanup.log"
    monkeypatch.setattr(daily_cleanup, "log_file_path", lambda: str(log_path))
    monkeypatch.setenv("CLEANUP_GATE", "off")
    monkeypatch.setenv("CLEANUP_CAPACITY_ROOT", str(tmp_path / "capacity-profile"))
    root = __import__("logging").getLogger()
    saved = list(root.handlers)
    saved_level = root.level
    root.handlers = []
    yield
    for handler in list(root.handlers):
        handler.close()
    root.handlers = saved
    root.setLevel(saved_level)


class TestContentionBoundary:
    def test_recognizes_real_and_fake_busy_shapes(self):
        for outcome in (
            LegacyCommandOutcome(1, "Cannot load nvcuda? device is busy"),
            RuntimeError("mfx_err_device_busy"),
            {"return_code": 1, "output": "out of sessions"},
            "session limit reached",
            _CountingOutcome(),
        ):
            info = uc.classify_outcome(outcome)
            assert info is not None
            assert info.kind == uc.BUSY
            assert info.contention is True
        assert uc.classify_outcome(LegacyCommandOutcome(0, "encoded ok")) is None
        proof = LegacyCommandOutcome(1, "picture proof mismatch")
        assert uc.classify_outcome(proof) is None

    def test_adapter_contention_freezes_only_that_adapter_until_drain_trial_and_keeps_lower_ceiling(self):
        nv, amd = two_adapter_targets()
        key_nv = target_key_for(nv)
        key_amd = target_key_for(amd)
        adapter_nv = cp.adapter_key(nv.adapter.identity)
        adapter_amd = cp.adapter_key(amd.adapter.identity)
        clock = FakeClock()
        boundary = proc.UltraRunBoundary(
            make_snapshot(
                [nv, amd],
                total_slots=4,
                adapter_slots={adapter_nv: 2, adapter_amd: 2},
                target_slots={key_nv: 2, key_amd: 2},
            ),
            clock=clock.monotonic,
        )
        first = boundary.try_grant("video", target_key=key_nv, group="A")
        second = boundary.try_grant("video", target_key=key_nv, group="A")
        other = boundary.try_grant("video", target_key=key_amd, group="B")
        assert first is not None and second is not None and other is not None
        # One healthy child keeps running while the other reports busy.
        completed = boundary.complete(
            first,
            outcome=LegacyCommandOutcome(1, "device is busy: out of sessions"),
        )
        assert completed.released is True
        assert boundary.adapter_limit(adapter_nv) == 1
        assert boundary.target_limit(key_nv) == 1
        snap = boundary.contention_snapshot()
        nv_domain = snap[f"adapter:{adapter_nv}"]
        assert nv_domain["state"] == "frozen"
        assert nv_domain["reduced_ceiling"] == 1
        # A fresh grant in the frozen adapter is refused; its healthy child is
        # not killed; the unrelated adapter and non-video work proceed.
        assert boundary.try_grant("video", target_key=key_nv, group="C") is None
        assert "frozen" in boundary.last_refusal
        assert boundary.try_grant("video", target_key=key_amd, group="C") is not None
        assert boundary.try_grant("non_video", group="C") is not None
        assert second.active is True and other.active is True
        # Cooldown elapsed but healthy child has not drained yet.
        clock.now += proc.ultra_contention.CONTENTION_COOLDOWN_SECONDS
        assert boundary.try_grant("video", target_key=key_nv, group="C") is None
        assert "drain" in boundary.last_refusal
        boundary.complete(second, outcome=LegacyCommandOutcome(0, "ok"))
        # Now exactly one counted trial is permitted.
        trial = boundary.try_grant("video", target_key=key_nv, group="C")
        assert trial is not None
        assert boundary.contention_snapshot()[f"adapter:{adapter_nv}"]["state"] == "trial"
        assert boundary.try_grant("video", target_key=key_nv, group="D") is None
        assert "trial" in boundary.last_refusal
        boundary.complete(trial, outcome=LegacyCommandOutcome(0, "ok"))
        domain = boundary.contention_snapshot()[f"adapter:{adapter_nv}"]
        assert domain["state"] == "open"
        assert boundary.adapter_limit(adapter_nv) == 1
        # Resume at the reduced ceiling, never at the original two.
        resumed = boundary.try_grant("video", target_key=key_nv, group="E")
        assert resumed is not None
        assert boundary.try_grant("video", target_key=key_nv, group="F") is None
        # A repeat refusal parks the domain for this invocation.
        boundary.complete(
            resumed, outcome=LegacyCommandOutcome(1, "device is busy")
        )
        assert boundary.adapter_limit(adapter_nv) == 0
        assert f"adapter:{adapter_nv}" in boundary.parked_domains
        assert boundary.try_grant("video", target_key=key_nv, group="G") is None
        assert "parked" in boundary.last_refusal

    def test_shared_domain_uses_one_combined_counter_and_one_trial(self):
        nv, amd = two_adapter_targets()
        key_nv = target_key_for(nv)
        key_amd = target_key_for(amd)
        adapter_nv = cp.adapter_key(nv.adapter.identity)
        adapter_amd = cp.adapter_key(amd.adapter.identity)
        clock = FakeClock()
        snapshot = make_snapshot(
            [nv, amd],
            total_slots=2,
            adapter_slots={adapter_nv: 1, adapter_amd: 1},
            target_slots={key_nv: 1, key_amd: 1},
            shared_domains=[
                {
                    "name": "shared-video",
                    "target_keys": [key_nv, key_amd],
                    "ceiling": 2,
                    "source": "driver",
                    "source_version": "1",
                }
            ],
        )
        boundary = proc.UltraRunBoundary(snapshot, clock=clock.monotonic)
        a = boundary.try_grant("video", target_key=key_nv, group="A")
        b = boundary.try_grant("video", target_key=key_amd, group="B")
        assert a is not None and b is not None
        boundary.complete(a, outcome=LegacyCommandOutcome(1, "device is busy"))
        shared = boundary.shared_domain_limits()[0]
        assert shared["ceiling"] == 1
        domain = boundary.contention_snapshot()["shared:shared-video"]
        assert domain["state"] == "frozen"
        # Both adapters in the one shared pool are blocked while draining.
        assert boundary.try_grant("video", target_key=key_nv) is None
        assert boundary.try_grant("video", target_key=key_amd) is None
        clock.now += proc.ultra_contention.CONTENTION_COOLDOWN_SECONDS
        # The healthy child in the same pool is still active (1 == reduced cap).
        assert boundary.try_grant("video", target_key=key_nv) is None
        boundary.complete(b, outcome=LegacyCommandOutcome(0, "ok"))
        trial = boundary.try_grant("video", target_key=key_nv)
        assert trial is not None
        # One trial for the whole pool, not one retry per adapter.
        assert boundary.try_grant("video", target_key=key_amd) is None
        assert "trial" in boundary.last_refusal
        boundary.complete(trial, outcome=LegacyCommandOutcome(0, "ok"))
        assert boundary.shared_domain_limits()[0]["ceiling"] == 1

    def test_unknown_domain_freezes_all_video_but_allows_nonvideo_and_parks_on_trial_failure(self):
        nv, amd = two_adapter_targets()
        key_nv = target_key_for(nv)
        key_amd = target_key_for(amd)
        adapter_nv = cp.adapter_key(nv.adapter.identity)
        adapter_amd = cp.adapter_key(amd.adapter.identity)
        clock = FakeClock()
        boundary = proc.UltraRunBoundary(
            make_snapshot(
                [nv, amd],
                total_slots=2,
                adapter_slots={adapter_nv: 1, adapter_amd: 1},
                target_slots={key_nv: 1, key_amd: 1},
            ),
            clock=clock.monotonic,
        )
        a = boundary.try_grant("video", target_key=key_nv)
        b = boundary.try_grant("video", target_key=key_amd)
        boundary.complete(
            a,
            outcome={
                "return_code": 1,
                "output": "resource is busy",
                "contention_scope": "unknown",
            },
        )
        assert boundary.total_video_cap == 1
        assert boundary.try_grant("video", target_key=key_nv) is None
        assert boundary.try_grant("video", target_key=key_amd) is None
        assert boundary.try_grant("non_video") is not None
        boundary.complete(b, outcome=LegacyCommandOutcome(0, "ok"))
        clock.now += proc.ultra_contention.CONTENTION_COOLDOWN_SECONDS
        trial = boundary.try_grant("video", target_key=key_nv)
        assert trial is not None
        boundary.complete(
            trial, outcome=LegacyCommandOutcome(1, "out of sessions")
        )
        assert boundary.total_video_cap == 0
        assert "video:all" in boundary.parked_domains

    def test_lost_binding_parks_domain_and_retry_excludes_unavailable_alternate(self):
        nv, nv_h264 = (
            make_target("hevc_nvenc"),
            make_target("h264_nvenc"),
        )
        key_hevc = target_key_for(nv)
        key_h264 = target_key_for(nv_h264)
        adapter = cp.adapter_key(nv.adapter.identity)
        boundary = proc.UltraRunBoundary(
            make_snapshot(
                [nv, nv_h264],
                total_slots=2,
                adapter_slots={adapter: 2},
                target_slots={key_hevc: 1, key_h264: 1},
            )
        )
        grant = boundary.try_grant("video", target_key=key_hevc)
        boundary.complete(
            grant,
            outcome=LegacyCommandOutcome(
                1, "hardware binding refused: device removed"
            ),
        )
        assert boundary.adapter_limit(adapter) == 0
        answer = boundary.retry_eligibility(
            "binding_lost", target_key=key_hevc
        )
        assert answer.eligible is False

    def test_replacement_policy_requires_approved_alternate_and_never_retries_proof_failures(self):
        nv, amd = two_adapter_targets()
        key_nv = target_key_for(nv)
        key_amd = target_key_for(amd)
        adapter_nv = cp.adapter_key(nv.adapter.identity)
        adapter_amd = cp.adapter_key(amd.adapter.identity)
        boundary = proc.UltraRunBoundary(
            make_snapshot(
                [nv, amd],
                total_slots=2,
                adapter_slots={adapter_nv: 1, adapter_amd: 1},
                target_slots={key_nv: 1, key_amd: 1},
            )
        )
        assert boundary.retry_eligibility(
            "hardware_busy", target_key=key_nv
        ).alternate_target_key == key_amd
        assert boundary.retry_eligibility(
            "proof_failed", target_key=key_nv
        ).eligible is False
        assert boundary.retry_eligibility(
            "join_failed", target_key=key_nv
        ).eligible is False
        assert boundary.retry_eligibility(
            "identity_changed", target_key=key_nv
        ).eligible is False
        assert boundary.retry_eligibility(
            "publication_failed", target_key=key_nv
        ).eligible is False
        # Park the other adapter domain: it is no longer a permitted route.
        grant = boundary.try_grant("video", target_key=key_amd)
        boundary.complete(
            grant, outcome=LegacyCommandOutcome(1, "hardware binding refused: lost")
        )
        assert boundary.retry_eligibility(
            "hardware_busy", target_key=key_nv
        ).eligible is False


class _CountingOutcome:
    def __init__(self):
        self.returncode = 2
        self.stderr = "device is busy by another application"


# ---------------------------------------------------------------------------
# Controlled full-run cases
# ---------------------------------------------------------------------------


def run_custom_day(
    tmp_path,
    tool,
    snapshot,
    *,
    runner_builder=None,
    shape_reader=None,
    gate_factory=None,
    external_stop=None,
):
    recording_exclusion.enroll_recording_root(str(tmp_path))
    boundary_holder = {}

    def engine_factory(day_folder, snap, boundary, env):
        boundary_holder["boundary"] = boundary
        runner = runner_builder(tool, boundary) if runner_builder else tool
        shape = shape_reader or tool.shape
        sup = FakeSupervisor()
        bin_box = FakeBin()
        engine = make_engine(
            day_folder,
            tool,
            runner,
            shape,
            snapshot.targets[sorted(snapshot.targets)[0]].target,
            boundary,
            sup,
            bin_box,
        )
        if gate_factory is not None:
            engine._gate = gate_factory(engine, boundary)
        return proc.EngineBundle(engine=engine, shutdown=lambda: (True, ""))
    env = FakeEnvironment(snapshot, engine_factory=engine_factory)
    if external_stop is not None:
        env.external_stop = external_stop
    request = up.UltraRequest(action="process", day_folder=str(tmp_path / DAY_FOLDER_NAME))
    lines = []
    code = proc.run_process(request, emit=lines.append, environment=env)
    return code, env, boundary_holder.get("boundary"), lines


class TestWholeGroupReplacementAndStops:
    def test_qualifying_busy_rebuilds_whole_group_once_on_another_approved_target(self, tmp_path):
        tool = ConcatAwareTool()
        nv, amd = two_adapter_targets()
        key_nv = target_key_for(nv)
        key_amd = target_key_for(amd)
        adapter_nv = cp.adapter_key(nv.adapter.identity)
        adapter_amd = cp.adapter_key(amd.adapter.identity)
        snapshot = make_snapshot(
            [nv, amd],
            total_slots=2,
            adapter_slots={adapter_nv: 1, adapter_amd: 1},
            target_slots={key_nv: 1, key_amd: 1},
        )
        folder, dirs = make_day(tmp_path)
        source = add_clip(dirs["Alif"], "Alif", tool, frames=300, seconds=10.0)
        # Force the single-Unit rebuild encode route.
        tool.shapes[str(source)] = clip_normalizer.PictureShape(640, 480)
        original = source.read_bytes()
        attempts = []

        class BusyFirstTarget:
            def shape(self, tool_path, path):
                return tool.shape(tool_path, path)

            def __call__(self, command):
                command = list(command)
                encoder = ""
                if "-c:v" in command:
                    encoder = command[command.index("-c:v") + 1]
                if encoder in ("hevc_nvenc", "h264_nvenc", "hevc_amf", "h264_amf"):
                    attempts.append(encoder)
                    if encoder == "hevc_nvenc":
                        return LegacyCommandOutcome(1, "out of sessions: device is busy")
                return tool(command)

        code, env, boundary, lines = run_custom_day(
            tmp_path,
            tool,
            snapshot,
            runner_builder=lambda _t, _b: BusyFirstTarget(),
            shape_reader=tool.shape,
        )
        assert code == 0, lines
        assert attempts[0] == "hevc_nvenc"
        assert "h264_amf" in attempts
        # No second attempt after the first one failed on the broken target.
        assert attempts.count("hevc_nvenc") == 1
        final = folder / "Alif_20260105_210000.mp4"
        assert final.is_file()
        assert not source.exists()
        assert original == b"clip bytes"
        assert "FIXED" in "\n".join(note_lines(folder))
        assert boundary.active_children == 0
        # Old attempt scratch is discarded; only committed result remains.
        scratch_roots = [
            item for item in folder.iterdir() if item.name.startswith(".daycleanup-tmp-ultra-")
        ]
        assert scratch_roots == []

    def test_busy_with_no_alternate_leaves_group_unfinished_and_keeps_originals(self, tmp_path):
        tool = ConcatAwareTool()
        target = make_target("hevc_nvenc")
        key = target_key_for(target)
        adapter = cp.adapter_key(target.adapter.identity)
        snapshot = make_snapshot(
            [target],
            total_slots=1,
            adapter_slots={adapter: 1},
            target_slots={key: 1},
        )
        folder, dirs = make_day(tmp_path)
        source = add_clip(dirs["Alif"], "Alif", tool, frames=300, seconds=10.0)
        original = source.read_bytes()
        tool.shapes[str(source)] = clip_normalizer.PictureShape(640, 480)
        calls = []

        class BusyTool:
            def shape(self, tool_path, path):
                return tool.shape(tool_path, path)

            def __call__(self, command):
                command = list(command)
                if "-c:v" in command and command[command.index("-c:v") + 1] not in ("copy",):
                    calls.append(command[command.index("-c:v") + 1])
                    return LegacyCommandOutcome(1, "device is busy")
                return tool(command)

        code, env, boundary, lines = run_custom_day(
            tmp_path,
            tool,
            snapshot,
            runner_builder=lambda _t, _b: BusyTool(),
            shape_reader=tool.shape,
        )
        assert code == EXIT_STOPPED, lines
        assert calls == ["hevc_nvenc"]
        assert source.exists() and source.read_bytes() == original
        assert not (folder / "Alif_20260105_210000.mp4").exists()
        assert boundary.active_children == 0
        assert "FIXED" not in "\n".join(note_lines(folder))

    def test_hard_reboot_handoff_during_staging_reaps_child_and_keeps_originals(self, tmp_path):
        tool = ConcatAwareTool()
        target = make_target("hevc_nvenc")
        key = target_key_for(target)
        adapter = cp.adapter_key(target.adapter.identity)
        snapshot = make_snapshot(
            [target],
            total_slots=1,
            adapter_slots={adapter: 1},
            target_slots={key: 1},
        )
        folder, dirs = make_day(tmp_path)
        source = add_clip(dirs["Alif"], "Alif", tool, frames=300, seconds=10.0)
        tool.shapes[str(source)] = clip_normalizer.PictureShape(640, 480)
        original = source.read_bytes()
        reboot = {"requested": False}
        child_exited = threading.Event()

        class RebootTool:
            def __init__(self, inner):
                self.inner = inner
                self.lock = threading.Lock()
                self.fired = False

            def shape(self, tool_path, path):
                with self.lock:
                    return self.inner.shape(tool_path, path)

            def __call__(self, command):
                command = list(command)
                encode = (
                    "-c:v" in command
                    and command[command.index("-c:v") + 1] not in ("copy",)
                )
                if encode and not self.fired:
                    self.fired = True
                    reboot["requested"] = True
                    try:
                        if self.boundary_requested():
                            return LegacyCommandOutcome(
                                1, "stopped for the planned reboot handoff"
                            )
                    finally:
                        child_exited.set()
                with self.lock:
                    return self.inner(command)

            def boundary_requested(self):
                return True

        def gate_factory(engine, boundary):
            return ProcessingGate(mode="off")

        code, env, boundary, lines = run_custom_day(
            tmp_path,
            tool,
            snapshot,
            runner_builder=lambda _t, b: RebootTool(tool),
            shape_reader=tool.shape,
            gate_factory=gate_factory,
            external_stop=lambda: reboot["requested"],
        )
        # A hard handoff stop while an encode is running must not publish; the
        # exhausted child is reaped and its permit released before returning.
        assert source.exists() and source.read_bytes() == original
        assert not (folder / "Alif_20260105_210000.mp4").exists()
        assert boundary.active_children == 0
        assert child_exited.is_set()
        assert code == EXIT_STOPPED, lines


class TestGateClosureAndRestart:
    def test_gate_closes_during_admitted_group_then_fresh_settling_before_next_admission(
        self, tmp_path
    ):
        tool = ConcatAwareTool()
        target = make_target("hevc_nvenc")
        snapshot = make_snapshot([target], total_slots=1)
        folder, dirs = make_day(tmp_path, people=("Alif", "Bilal"))
        first = add_clip(dirs["Alif"], "Alif", tool, frames=300, seconds=10.0)
        second = add_clip(dirs["Bilal"], "Bilal", tool, frames=300, seconds=10.0)
        clock = FakeClock()
        state = {"first_started": False, "first_finished": False}
        events = []

        class WatchTool:
            def __init__(self, inner):
                self.inner = inner
                self.lock = threading.Lock()

            def shape(self, tool_path, path):
                with self.lock:
                    return self.inner.shape(tool_path, path)

            def __call__(self, command):
                command = list(command)
                source = os.path.basename(command[command.index("-i") + 1]) if "-i" in command else ""
                if source.startswith("Alif_") and not state["first_started"]:
                    state["first_started"] = True
                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline:
                        gate = gate_box.get("gate")
                        if gate is not None and gate.state == "finishing then holding":
                            break
                        clock.now += 0.01
                        time.sleep(0.005)
                with self.lock:
                    result = self.inner(command)
                if source.startswith("Alif_"):
                    state["first_finished"] = True
                    events.append(("first-end", clock.now))
                if source.startswith("Bilal_"):
                    events.append(("second-start", clock.now))
                return result

        gate_box = {}

        def count_reader():
            if state["first_started"] and not state["first_finished"]:
                return 5
            return 0

        def gate_factory(engine, boundary):
            gate = ProcessingGate(
                mode="count",
                threshold=1,
                settle_seconds=5,
                poll_seconds=1,
                count_reader=count_reader,
                clock=clock.monotonic,
                sleep=clock.sleep,
                stop_requested=boundary.stop.stop_requested,
            )
            gate_box["gate"] = gate
            return gate

        def engine_factory(day_folder, snap, boundary, env):
            watched = WatchTool(tool)
            engine = DayCleanup(
                str(day_folder),
                tool_path="ffmpeg",
                runner=watched,
                rebuild_runner=watched,
                shape_reader=watched.shape,
                index_check=ready_index_check,
                recycle=FakeBin(),
                recycle_probe=lambda: None,
                free_space_bytes=lambda _folder: 10 ** 13,
                clock=clock.monotonic,
                sleep=clock.sleep,
                growth_check_seconds=0.0,
                wait_poll_seconds=0.0,
                disk_warn_bytes=1024 ** 2,
                disk_stop_bytes=1024,
                hardware_only=True,
                hardware_check=lambda: None,
                gate=gate_factory(engine=None, boundary=boundary),
                stop_requested=boundary.stop.stop_requested,
                process_supervisor=FakeSupervisor(),
                resource_ledger=boundary,
                resource_target_key=None,
                ultra_processor=proc.UltraDayProcessor(boundary),
            )
            return proc.EngineBundle(engine=engine, shutdown=lambda: (True, ""))
        recording_exclusion.enroll_recording_root(str(tmp_path))
        env = FakeEnvironment(snapshot, engine_factory=engine_factory)
        request = up.UltraRequest(action="process", day_folder=str(folder))
        lines = []
        code = proc.run_process(request, emit=lines.append, environment=env)
        assert code == 0, lines
        assert (folder / "Alif_20260105_210000.mp4").is_file()
        assert (folder / "Bilal_20260105_210000.mp4").is_file()
        # The gate turned hostile while Alif was admitted. Bilal could only
        # start after the admitted cohort drained AND a fresh settling stretch
        # elapsed (even though the gate reading had become light again).
        first_end = [at for name, at in events if name == "first-end"]
        second_start = [at for name, at in events if name == "second-start"]
        assert first_end and second_start
        assert second_start[0] - first_end[0] >= 5.0
        assert gate_box["gate"].state == "hold ended"

    def test_restart_never_trusts_half_built_units_and_sweeps_unreferenced_scratch(
        self, tmp_path
    ):
        tool = ConcatAwareTool()
        target = make_target("hevc_nvenc")
        snapshot = make_snapshot([target], total_slots=1)
        folder, dirs = make_day(tmp_path)
        source = add_clip(dirs["Alif"], "Alif", tool, frames=300, seconds=10.0)
        recording_exclusion.enroll_recording_root(str(tmp_path))
        # Simulate a crashed earlier run's owned scratch with a half-built Unit.
        stale = staging.AttemptScratch.create(
            str(folder),
            run_token="deadbeef",
            person="Alif",
            group_key="Alif|stale",
            attempt=1,
        )
        stale_unit = Path(stale.unit_dir(0, 0)) / ".daycleanup-tmp-stale-half-unit.mp4"
        stale_unit.write_bytes(b"half-built garbage")
        assert stale.root in str(stale_unit)

        code, env, boundary, lines = run_custom_day(tmp_path, tool, snapshot)
        assert code == 0, lines
        final = folder / "Alif_20260105_210000.mp4"
        assert final.is_file()
        assert final.read_bytes() != b"half-built garbage"
        assert not os.path.exists(stale.root)
        assert not source.exists()
        assert boundary.active_children == 0
