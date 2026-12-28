"""Ticket 19-12: live-GPU verification helpers and operator guide checks.

These tests are deterministic.  Real GPU evidence lives in
``docs/verification/19-live-gpu-and-operator-guide.md`` and is produced by
``tools/verify_19_gpu_and_flow.py`` on disposable roots.
"""

from __future__ import annotations

import io
import json
import logging
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

import daily_cleanup
from core import capacity_profile as cp
from core import clip_normalizer
from core import capacity_measurement as cm
from core import ultra_process as proc
from core import ultra_parallel as up
from test_capacity_measurement import (
    combined,
    amd_inventory,
    nvidia_inventory,
    ready_resolution,
)
from test_ultra_process import FakeEnvironment, FakeToken, make_snapshot

ROOT = Path(__file__).resolve().parent.parent
RECORD_MD = ROOT / "docs" / "verification" / "19-live-gpu-and-operator-guide.md"
RECORD_JSON = ROOT / "docs" / "verification" / "19-live-gpu-and-operator-guide.json"


@pytest.fixture(autouse=True)
def quiet_logging(monkeypatch, tmp_path):
    log_path = tmp_path / "cleanup.log"
    monkeypatch.setattr(daily_cleanup, "log_file_path", lambda: str(log_path))
    monkeypatch.setenv("CLEANUP_GATE", "off")
    monkeypatch.setenv("CLEANUP_CAPACITY_ROOT", str(tmp_path / "capacity-profile"))
    root = logging.getLogger()
    saved = list(root.handlers)
    saved_level = root.level
    root.handlers = []
    yield log_path
    for handler in list(root.handlers):
        handler.close()
    root.handlers = saved
    root.setLevel(saved_level)


class _FakeStream(io.BytesIO):
    def close(self):
        # The drain thread closes its view; keep the bytes readable for the
        # assertion after run_repeat.
        pass


class _FakeProcess:
    def __init__(self, pid, lines, delay=0.05):
        self.pid = pid
        self.stdout = _FakeStream(lines)
        self.returncode = 0
        self._ready_at = time.monotonic() + delay

    def poll(self):
        return 0 if time.monotonic() >= self._ready_at else None

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.returncode = -9


class _FakeSupervisor:
    def __init__(self):
        self.spawned = 0

    def spawn(self, command, *, stdout=None, stderr=None, stdin=None, creationflags=None):
        index = self.spawned
        self.spawned += 1
        lines = (
            "[hevc_nvenc @ 0000] Loaded Nvenc version 13.1\n"
            "[hevc_nvenc @ 0000] [ GPU #0 - < NVIDIA GeForce RTX 3050 Laptop GPU > has Compute SM 8.6 ]\n"
            f"UNIQUE-CHILD-{index}\n"
            "frame= 10\n"
        ).encode("utf-8")
        return _FakeProcess(1000 + index, lines)

    def shutdown_and_confirm(self):
        return True, ""


def _nvenc_wide_jobs(tmp_path):
    inventory = combined(nvidia_inventory(1))
    resolution = ready_resolution(inventory, boxes=("wide",), encoders=("hevc_nvenc",))
    key, target = next(iter(resolution.targets.items()))
    jobs = []
    for index in range(2):
        output = tmp_path / f"out{index}.mp4"
        output.write_bytes(b"x")
        jobs.append(
            cm.TrialEncode(
                target_key=key,
                target=target,
                box="wide",
                source_path=str(tmp_path / "fixture-wide.mp4"),
                output_path=str(output),
            )
        )
    return jobs


class TestCapacityMeasurementLiveFixes:
    def test_fixture_command_uses_deterministic_supported_filters(self):
        variant = dict(cm.fixture_variants()[0])
        command = cm.build_fixture_command("ffmpeg", variant, "out.mp4")
        joined = " ".join(command)
        video_input = command[command.index("-i") + 1]
        assert "gradients=size=960x540:rate=30:duration=200" in video_input
        assert f":seed={cm.FIXTURE_SEED}" in video_input
        assert "testsrc2=size=960x540:rate=30:duration=200" in video_input
        assert "testsrc2=size=960x540:rate=30:duration=200:seed=" not in joined
        assert "blend=" in video_input
        assert "c0=0x112233" in video_input
        assert "-fflags +bitexact" in joined
        assert cm.GENERATOR_VERSION >= 2

    def test_run_repeat_keeps_each_child_diagnostic_separate(self, tmp_path):
        backend = cm.WindowsBenchmarkBackend("ffmpeg", cm.BenchmarkLimits())
        supervisor = _FakeSupervisor()
        backend._supervisor = supervisor
        jobs = _nvenc_wide_jobs(tmp_path)
        repeat = backend.run_repeat(
            jobs,
            0,
            str(tmp_path),
            cm.BenchmarkLimits(),
            time.monotonic() + 30,
            None,
        )
        assert len(repeat.workers) == 2
        assert all(worker.binding_passed for worker in repeat.workers)
        assert all(worker.outcome == "completed" for worker in repeat.workers)
        assert "UNIQUE-CHILD-0" in repeat.workers[0].diagnostic
        assert "UNIQUE-CHILD-1" in repeat.workers[1].diagnostic
        assert "UNIQUE-CHILD-1" not in repeat.workers[0].diagnostic


class TestDriverVersionEvidence:
    def test_driver_version_falls_back_to_class_key(self, monkeypatch):
        import winreg

        class _Key:
            def __init__(self, path):
                self.path = path

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_open(root, path):
            if "\\Enum\\" in path or "\\Control\\Class\\" in path:
                return _Key(path)
            raise OSError("missing")

        def fake_query(key, name):
            if "\\Enum\\" in key.path and name == "Driver":
                return (r"{4d36e968-e325-11ce-bfc1-08002be10318}\0001", 1)
            if "\\Control\\Class\\" in key.path and name == "DriverVersion":
                return ("32.0.21045.35002", 1)
            raise OSError("missing")

        monkeypatch.setattr(winreg, "OpenKey", fake_open)
        monkeypatch.setattr(winreg, "QueryValueEx", fake_query)
        driver_id, version = cm._windows_driver_fields(
            r"PCI\VEN_1002&DEV_1681\4&1&0&0041"
        )
        assert driver_id == r"{4d36e968-e325-11ce-bfc1-08002be10318}\0001"
        assert version == "32.0.21045.35002"


class TestUltraTargetAssignment:
    def _dual_snapshot(self):
        inventory = combined(amd_inventory(), nvidia_inventory(1))
        resolution = ready_resolution(
            inventory, boxes=("wide",), encoders=("hevc_amf", "hevc_nvenc")
        )
        targets = list(resolution.targets.values())
        adapters = {}
        slots = {}
        for target in targets:
            key = up.target_key(
                cp.adapter_key(target.adapter.identity),
                target.encoder.name,
                "wide",
            )
            slots[key] = 1
            adapters[cp.adapter_key(target.adapter.identity)] = 1
        return make_snapshot(
            targets,
            total_slots=2,
            adapter_slots=adapters,
            target_slots=slots,
        )

    def test_two_groups_latch_different_adapters_under_joint_plan(self):
        snapshot = self._dual_snapshot()
        boundary = proc.UltraRunBoundary(snapshot)
        first = boundary.assign_target_for_box("Ava", clip_normalizer.LANDSCAPE)
        second = boundary.assign_target_for_box("Ben", clip_normalizer.LANDSCAPE)
        assert first is not None and second is not None
        assert first[0] != second[0]
        assert first[1].adapter.identity != second[1].adapter.identity
        # Releasing a group frees its latch for the next waiting group.
        boundary.release_group("Ava")
        third = boundary.assign_target_for_box("Cara", clip_normalizer.LANDSCAPE)
        assert third is not None
        assert third[0] == first[0]

    def test_same_target_pair_plan_still_allows_two_groups_on_that_target(self):
        inventory = combined(nvidia_inventory(1))
        resolution = ready_resolution(inventory, boxes=("wide",), encoders=("hevc_nvenc",))
        key, target = next(iter(resolution.targets.items()))
        adapter = cp.adapter_key(target.adapter.identity)
        snapshot = make_snapshot(
            [target],
            total_slots=2,
            adapter_slots={adapter: 2},
            target_slots={key: 2},
        )
        boundary = proc.UltraRunBoundary(snapshot)
        first = boundary.assign_target_for_box("Ava", clip_normalizer.LANDSCAPE)
        second = boundary.assign_target_for_box("Ben", clip_normalizer.LANDSCAPE)
        assert first is not None and second is not None
        assert first[0] == second[0] == key
        assert boundary.video_headroom(key) == 0


class TestProcessLoggingBoundary:
    def test_process_configures_logging_after_snapshot_not_on_snapshot_failure(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            daily_cleanup, "configure_logging", lambda *a, **k: calls.append(True)
        )
        snapshot = self._single_snapshot()
        failing = FakeEnvironment(
            snapshot, fail_snapshot=cp.CapacityHoldError("not approved")
        )
        request = up.UltraRequest(action="process", day_folder="C:\\temp\\Clips-20260105")
        code = proc.run_process(request, emit=lambda _line: None, environment=failing)
        assert code == 1
        assert calls == []

        class StopsBeforeLease(FakeEnvironment):
            def validate_day_folder(self, path):
                return "not a Day Folder"

        env = StopsBeforeLease(snapshot)
        code = proc.run_process(request, emit=lambda _line: None, environment=env)
        assert code == 2
        assert calls == [True]
        assert env.lease_entered is False

    def _single_snapshot(self):
        from test_single_device_run import make_target

        target = make_target("hevc_nvenc")
        key = up.target_key(
            cp.adapter_key(target.adapter.identity), target.encoder.name, "wide"
        )
        adapter = cp.adapter_key(target.adapter.identity)
        return make_snapshot(
            [target],
            total_slots=1,
            adapter_slots={adapter: 1},
            target_slots={key: 1},
        )


class TestUltraParallelOperatorGuide:
    def test_readme_concise_section_covers_operator_flow(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        start = readme.index("### Step 3B - Use ultra-parallel hardware cleanup")
        end = readme.index("### Step 4 - Satisfy the Processing Gate", start)
        section = readme[start:end]
        for phrase in (
            "--ultra-parallel --help",
            "--ultra-parallel --measure-capacity",
            "--ultra-parallel --review-capacity",
            "--ultra-parallel --approve-capacity",
            "--ultra-parallel --process",
            "--capacity-profile",
            "--trial",
            "policy.json",
            "slots",
            "adapter_id",
            "picture",
            "calculated automatically",
            "identification gate",
            "Processing Gate",
            "does not disable the Processing Gate",
            "unsupported recipes",
            "busy",
            "pending disposal",
            "published; disposal pending",
            "ready without processing",
            "Identification only",
            "Remove `--ultra-parallel` to return to the old modes",
            "--hardware-only",
            "--merge-leftovers",
            "--encoder",
            "automatic cleanup",
            "never falls back",
            "no software",
            "docs/verification/19-live-gpu-and-operator-guide.md",
            "Intel QSV",
            "identical-model",
            "one bounded queue",
            "final name",
            "source order",
        ):
            assert phrase.lower() in section.lower(), phrase

    def test_full_guide_and_live_record_are_honest_about_results(self):
        assert RECORD_MD.is_file()
        assert RECORD_JSON.is_file()
        guide = RECORD_MD.read_text(encoding="utf-8")
        for phrase in (
            "Realistic `policy.json` edit",
            "Identification gate versus Processing Gate",
            "Return to the old modes",
            "Pending disposal",
            "Busy hardware and unsupported groups",
            "Intel QSV",
            "Identical-model physical GPU pairs",
            "unverified",
            "not a machine maximum",
            "source order",
            "Day Box",
            "effective limits",
            "actual peak",
            "staged",
            "final-name",
            "Refresh an out-of-date plan",
        ):
            assert phrase.lower() in guide.lower(), phrase
        evidence = json.loads(RECORD_JSON.read_text(encoding="utf-8"))
        assert evidence["deterministic_command_validation"]["status"] == "passed"
        assert evidence["inventory"]["exit_code"] == 0
        live = evidence["live_cases"]
        assert set(live) == {"pair_same_target", "joint_two_adapters"}
        for case in live.values():
            assert case["status"] in ("passed", "failed", "unverified")
            if case["status"] == "passed":
                checks = case["measurement_checks"]
                assert checks["explicit_binding_all_workers"] is True
                assert checks["genuine_overlapping_picture_progress"] is True
                assert checks["independent_full_output_proofs"] is True
                process = case["flow"]["process"]
                assert process["within_effective_limits"] is True
                assert process["actual_peak_video"] <= process["effective_limits"]["total_slots"]
                assert process["staging_scratch_dirs_observed"]
                assert process["staging_scratch_files_remaining"] == []
                assert process["early_publication"]["short_published_before_long_unfinished"] is True
                assert process["output_verification"]["status"] == "passed"
                for worker in checks["repeat_summaries"]:
                    for item in worker["workers"]:
                        assert item["binding_passed"] is True
                        assert item["positive_intervals_in_common_window"] >= 4
                        assert item["decoded_pictures"] == 6000
                        assert item["sound_proof_passed"] is True
        pair = live["pair_same_target"]
        joint = live["joint_two_adapters"]
        if pair["status"] == "passed":
            assert pair["measurement_checks"]["distinct_physical_adapters_covered"]
            assert pair["flow"]["process"]["same_target_overlaps"]
        if joint["status"] == "passed":
            assert len(joint["measurement_checks"]["distinct_physical_adapters_covered"]) >= 2
            assert joint["flow"]["process"]["cross_adapter_overlaps"]
        assert evidence.get("disposal", {}).get("kept") is False
        assert evidence.get("unverified") is not None
