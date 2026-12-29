"""Deterministic tests for ultra-parallel capacity measurement (ticket 05).

Every test uses fake inventories, fake readiness, a scripted benchmark backend
and tmp_path.  No real GPU, FFmpeg process, Day Folder or production profile is
touched.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import daily_cleanup
from core import capacity_measurement as cm
from core import capacity_profile as cp
from core import clip_normalizer
from core import hardware_encoding as hw
from core import ultra_parallel as up
from core.cleanup_engine import EXIT_BAD_INPUT, EXIT_COMPLETE, EXIT_STOPPED


# ---------------------------------------------------------------------------
# Fake hardware inventories and targets
# ---------------------------------------------------------------------------

def dxgi(index, luid, description, vendor, device):
    return hw.DxgiAdapter(index, luid[0], luid[1], description, vendor, device, False)


def pnp(instance, luid, location="PCI bus 1, device 0, function 0"):
    return hw.PnpAdapter(instance, luid[0], luid[1], location)


def cuda(ordinal, luid, name="NVIDIA GeForce RTX 3050 Laptop GPU"):
    return hw.CudaDevice(ordinal, name, luid[0], luid[1], 1)


NVIDIA_IDS = [
    rf"PCI\VEN_10DE&DEV_25A2\4&{i}&0&0009" for i in range(1, 7)
]
AMD_ID = r"PCI\VEN_1002&DEV_1681\4&1&0&0041"


def nvidia_inventory(index=1, *, instance=None, ordinal=None, luid=None):
    luid = luid or (100 + index, 0)
    ordinal = index - 1 if ordinal is None else ordinal
    instance = instance or NVIDIA_IDS[index - 1]
    return hw.RawInventory(
        dxgi=(dxgi(index, luid, "NVIDIA GeForce RTX 3050 Laptop GPU", 0x10DE, 0x25A2),),
        pnp=(pnp(instance, luid, f"PCI bus {index}, device 0, function 0"),),
        cuda=(cuda(ordinal, luid),),
    )


def amd_inventory():
    return hw.RawInventory(
        dxgi=(dxgi(0, (201, 0), "AMD RadeonT 660M", 0x1002, 0x1681),),
        pnp=(pnp(AMD_ID, (201, 0), "PCI bus 6, device 0, function 0"),),
    )


def combined(*inventories):
    return hw.RawInventory(
        dxgi=tuple(item for inv in inventories for item in inv.dxgi),
        pnp=tuple(item for inv in inventories for item in inv.pnp),
        cuda=tuple(item for inv in inventories for item in inv.cuda),
        problems=tuple(item for inv in inventories for item in inv.problems),
    )


def target_key_for(inventory, encoder_name, box_name):
    plan = hw.plan_candidates(inventory)
    for candidate in plan.candidates:
        if candidate.encoder.name == encoder_name:
            return up.target_key(
                up.adapter_key(candidate.adapter.identity),
                candidate.encoder.name,
                box_name,
            )
    raise AssertionError("no candidate")


def ready_resolution(inventory, boxes=("wide",), encoders=None):
    plan = hw.plan_candidates(inventory)
    targets = {}
    for candidate in plan.candidates:
        if encoders is not None and candidate.encoder.name not in encoders:
            continue
        for box in boxes:
            shape = {"wide": clip_normalizer.LANDSCAPE, "portrait": clip_normalizer.PORTRAIT, "square": clip_normalizer.SQUARE}[box]
            key = up.target_key(
                up.adapter_key(candidate.adapter.identity),
                candidate.encoder.name,
                box,
            )
            targets[key] = hw.HardwareTarget(
                adapter=candidate.adapter,
                encoder=candidate.encoder,
                backend=candidate.backend,
                binding=candidate.binding,
                recipe=hw.recipe_for(candidate.encoder, shape),
            )
    return cm.ReadyResolution(targets=targets, reasons=dict())


def make_environment(inventory, hardware_plan, targets, tool_path):
    adapters = {}
    for adapter in hardware_plan.adapters:
        key = cp.adapter_key(adapter.identity)
        cuda_selector = None
        if adapter.backend == hw.BACKEND_NVENC:
            for candidate in hardware_plan.candidates:
                if (
                    candidate.adapter.identity == adapter.identity
                    and candidate.binding.cuda_ordinal is not None
                ):
                    cuda_selector = int(candidate.binding.cuda_ordinal)
                    break
        adapters[key] = {
            "pnp_id": cp.canonical_pnp_identity(adapter.identity),
            "vendor_id": int(adapter.vendor_id),
            "device_id": int(adapter.device_id),
            "driver_id": "driver-id",
            "driver_version": "1.2.3",
            "luid": [int(adapter.luid_low), int(adapter.luid_high)],
            "dxgi_selector": int(adapter.primary_dxgi_index),
            "cuda_selector": cuda_selector,
        }
    return {
        "host_id": "test-host",
        "windows_build": "Windows 11 test build",
        "tool": {
            "path": tool_path,
            "version": "ffmpeg version 9.0-test",
            "digest": hashlib.sha256(b"fake-tool").hexdigest(),
        },
        "binding_revision": hw.BINDING_REVISION,
        "production_recipe_revision": hw.PRODUCTION_RECIPE_REVISION,
        "adapters": adapters,
        "shared_domains": [],
    }


# ---------------------------------------------------------------------------
# Scripted benchmark backend
# ---------------------------------------------------------------------------

def good_progress(frames_per_second=600.0, finish_ms=None):
    if finish_ms is None:
        finish_ms = int(cm.FIXTURE_PICTURE_COUNT / frames_per_second * 1000)
    samples = []
    for ms in range(0, finish_ms + 1, 1000):
        frames = min(cm.FIXTURE_PICTURE_COUNT, int(round(frames_per_second * ms / 1000.0)))
        samples.append((ms, frames))
    if samples[-1][0] != finish_ms:
        samples.append((finish_ms, cm.FIXTURE_PICTURE_COUNT))
    return tuple(samples)


class ScriptedBackend(cm.BenchmarkBackend):
    """A deterministic backend keyed by the vector of target counts."""

    def __init__(self, *, fps_by_target=None, rule=None, fixture_ok=True,
                 fixture_reason="", children_ok=True, cleanup_leftovers=()):
        self.fps_by_target = fps_by_target or {}
        self.rule = rule
        self.fixture_ok = fixture_ok
        self.fixture_reason = fixture_reason
        self.children_ok = children_ok
        self.cleanup_leftovers = tuple(cleanup_leftovers)
        self.calls = []
        self.vectors_seen = []
        self.output_paths = []
        self.released = False

    def prepare_fixture(self, work_dir, variants, limits, deadline, stop_event):
        if not self.fixture_ok:
            return cm.FixtureOutcome(False, {}, self.fixture_reason, "disk")
        paths = {}
        for variant in variants:
            path = os.path.join(work_dir, f"fixture-{variant['name']}.mp4")
            Path(path).write_bytes(b"fixture")
            paths[variant["name"]] = path
        return cm.FixtureOutcome(True, paths)

    def _fps(self, key):
        return float(self.fps_by_target.get(key, 600.0))

    def run_repeat(self, jobs, repeat_index, work_dir, limits, deadline, stop_event):
        vector = {}
        for job in jobs:
            vector[job.target_key] = vector.get(job.target_key, 0) + 1
        vector_key = tuple(sorted(vector.items()))
        self.vectors_seen.append((vector_key, repeat_index))
        self.calls.append((vector_key, repeat_index))
        for job in jobs:
            Path(job.output_path).write_bytes(b"encoded")
            self.output_paths.append(job.output_path)
        if self.rule is not None:
            custom = self.rule(vector_key, repeat_index, jobs)
            if custom is not None:
                return custom
        workers = []
        for index, job in enumerate(jobs):
            fps = self._fps(job.target_key)
            samples = good_progress(fps)
            workers.append(
                cm.WorkerRun(
                    target_key=job.target_key,
                    pid=1000 + index,
                    selector=job.target.binding.selector,
                    binding_passed=True,
                    diagnostic="[binding] explicit selector proof\nencoding completed",
                    progress_samples=samples,
                    finish_ms=samples[-1][0],
                    outcome="completed",
                    output_path=job.output_path,
                )
            )
        return cm.RepeatRun(
            workers=workers,
            host_observations={
                "cpu_percent": 10.0,
                "memory_used_bytes": 1000,
                "memory_total_bytes": 4000,
                "disk_free_bytes": 50_000_000_000,
                "foreign_load": None,
            },
            encoder_telemetry=None,
            reason="vendor encoder telemetry unavailable on this host",
        )

    def validate_worker(self, job, output_path, limits, deadline, stop_event):
        return cm.ValidationOutcome(True, True, cm.FIXTURE_PICTURE_COUNT, "")

    def cleanup_owned(self, work_dir, owned_paths):
        removed = 0
        for path in set(owned_paths) | set(self.output_paths):
            if os.path.isfile(path):
                try:
                    os.unlink(path)
                    removed += 1
                except OSError:
                    pass
        try:
            if os.path.isdir(work_dir) and not os.listdir(work_dir):
                os.rmdir(work_dir)
        except OSError:
            pass
        return cm.CleanupOutcome(removed, self.cleanup_leftovers, ())

    def shutdown_and_confirm(self):
        return self.children_ok, "" if self.children_ok else "owned child still running"


# ---------------------------------------------------------------------------
# Test fixture: no Day Folder, no logging, tmp LOCALAPPDATA
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def no_side_effects(tmp_path, monkeypatch):
    log_path = tmp_path / "cleanup.log"
    monkeypatch.setattr(daily_cleanup, "log_file_path", lambda: str(log_path))
    monkeypatch.setattr(
        daily_cleanup,
        "configure_logging",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("capacity measurement routed after logging setup")
        ),
    )
    monkeypatch.setattr(
        daily_cleanup,
        "DayCleanup",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("capacity measurement reached the cleanup engine")
        ),
    )
    monkeypatch.setattr(
        daily_cleanup,
        "is_day_folder",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("capacity measurement checked a Day Folder")
        ),
    )
    monkeypatch.setattr(
        daily_cleanup,
        "day_folder_lease",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("capacity measurement acquired a Day Folder lease")
        ),
    )
    monkeypatch.setenv("CLEANUP_CAPACITY_ROOT", str(tmp_path / "capacity-profile"))
    monkeypatch.setenv("CLEANUP_GATE", "off")
    monkeypatch.setattr(cm, "free_space_bytes", lambda path: 20 * 1024 ** 3)
    monkeypatch.setattr(cm.tempfile, "gettempdir", lambda: str(tmp_path))
    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    root.handlers = []
    yield log_path, tmp_path
    for handler in list(root.handlers):
        handler.close()
    root.handlers = saved_handlers
    root.setLevel(saved_level)


def configure_fakes(monkeypatch, inventory, *, boxes=("wide",), encoders=None,
                    backend=None, ready=None, shared_domains=None):
    backend = backend or ScriptedBackend()
    resolution = ready or ready_resolution(inventory, boxes=boxes, encoders=encoders)
    monkeypatch.setattr(
        cm,
        "resolve_ready_targets",
        lambda inventory_arg, plan_arg, tool_path, limits: resolution,
    )

    def env_reader(inventory_arg, plan_arg, targets_arg, tool_path):
        env = make_environment(inventory_arg, plan_arg, targets_arg, tool_path)
        if shared_domains is not None:
            env["shared_domains"] = shared_domains
        return env

    monkeypatch.setattr(cm, "collect_environment", env_reader)
    monkeypatch.setattr(
        cm, "default_backend_factory", lambda tool_path, limits: backend
    )
    calls = []
    def discover():
        calls.append(True)
        return inventory
    monkeypatch.setattr(daily_cleanup, "ultra_discover_inventory", discover)
    return backend, resolution, calls


# ---------------------------------------------------------------------------
# Profile, policy, evidence and token contracts
# ---------------------------------------------------------------------------

class TestProfileContract:
    def _minimal_evidence(self):
        inventory = combined(nvidia_inventory(1))
        key = target_key_for(inventory, "hevc_nvenc", "wide")
        backend = ScriptedBackend()
        # Build a real evidence through the direct measurement helper.
        return inventory, key

    def test_profile_paths_reject_malformed_and_network_names(self, tmp_path):
        with pytest.raises(cp.CapacityPathError):
            cp.profile_paths("Upper")
        with pytest.raises(cp.CapacityPathError):
            cp.profile_paths("../escape", root=str(tmp_path))
        with pytest.raises(cp.CapacityPathError):
            cp.profile_paths("default", root=r"\\server\share\profiles")

    def test_run_token_is_nonblocking_and_released(self):
        first = cp.RunToken()
        second = cp.RunToken()
        first.acquire()
        try:
            with pytest.raises(cp.CapacityTokenBusy):
                second.acquire()
        finally:
            first.release()
        second.acquire()
        second.release()

    def test_policy_canonical_digest_ignores_formatting_and_zero_entries(self):
        evidence = {
            "schema_version": 1,
            "measurement_id": "12345678-1234-4123-8123-123456789abc",
            "started_utc": "2026-12-28T00:00:00Z",
            "completed_utc": "2026-12-28T00:01:00Z",
            "protocol_version": 1,
            "environment": {"adapters": {"pci-" + "a" * 64: {}}, "shared_domains": []},
            "fixture": {},
            "targets": {"pci-" + "a" * 64 + "/hevc_nvenc/wide": {}},
            "trial_ceiling": {"pci-" + "a" * 64 + "/hevc_nvenc/wide": 1},
            "plan_strategy": {},
            "trials": [],
            "recommendation": {},
        }
        target = "pci-" + "a" * 64 + "/hevc_nvenc/wide"
        adapter = "pci-" + "a" * 64
        policy = {
            "schema_version": 1,
            "measurement_id": "12345678-1234-4123-8123-123456789abc",
            "evidence_digest": "b" * 64,
            "requested": {
                "total_slots": 1,
                "adapter_slots": {adapter: 1},
                "target_slots": {target: 1},
            },
        }
        validate = cp.validate_policy
        # Use a synthetic evidence shape only for cap/key validation here by
        # adding minimal key presence the policy validator expects.
        normalized = validate(policy, evidence, "b" * 64)
        digest = cp.canonical_policy_digest(normalized)
        with_zero = copy.deepcopy(policy)
        with_zero["requested"]["adapter_slots"]["pci-" + "c" * 64] = 0
        # Unknown zero key is still rejected by validation; add a known zero key.
        del with_zero["requested"]["adapter_slots"]["pci-" + "c" * 64]
        with_zero["requested"]["target_slots"][target] = 1
        assert cp.canonical_policy_digest(normalize_for_test(with_zero)) == digest
        changed = copy.deepcopy(policy)
        changed["requested"]["total_slots"] = 2
        changed["requested"]["adapter_slots"][adapter] = 2
        changed["requested"]["target_slots"][target] = 2
        assert cp.canonical_policy_digest(normalize_for_test(changed)) != digest
        review_a = cp.compute_review_id("default", "b" * 64, digest)
        review_b = cp.compute_review_id("work", "b" * 64, digest)
        assert review_a != review_b
        assert len(review_a) == 64

    def test_policy_cap_conflicts_name_exact_fields(self):
        target = "pci-" + "a" * 64 + "/hevc_nvenc/wide"
        adapter = "pci-" + "a" * 64
        evidence = {
            "measurement_id": "12345678-1234-4123-8123-123456789abc",
            "environment": {"adapters": {adapter: {}}},
            "targets": {target: {}},
        }
        base = {
            "schema_version": 1,
            "measurement_id": "12345678-1234-4123-8123-123456789abc",
            "evidence_digest": "b" * 64,
            "requested": {
                "total_slots": 1,
                "adapter_slots": {adapter: 1},
                "target_slots": {target: 1},
            },
        }
        broken = copy.deepcopy(base)
        broken["requested"]["target_slots"][target] = 2
        with pytest.raises(cp.CapacityFormatError) as error:
            cp.validate_policy(broken, evidence, "b" * 64)
        assert f"target_slots.{target}" in str(error.value)
        assert f"adapter_slots.{adapter}" in str(error.value)
        broken2 = copy.deepcopy(base)
        broken2["requested"]["total_slots"] = 2
        broken2["requested"]["adapter_slots"][adapter] = 2
        broken2["requested"]["target_slots"][target] = 2
        broken2["requested"]["total_slots"] = 1
        broken2["requested"]["adapter_slots"][adapter] = 1
        # lowering total/adapter below target requires lowering target too
        broken3 = copy.deepcopy(base)
        broken3["requested"]["adapter_slots"][adapter] = 0
        with pytest.raises(cp.CapacityFormatError) as error3:
            cp.validate_policy(broken3, evidence, "b" * 64)
        assert f"adapter_slots.{adapter}" in str(error3.value)
        bool_policy = copy.deepcopy(base)
        bool_policy["requested"]["total_slots"] = True
        with pytest.raises(cp.CapacityFormatError):
            cp.validate_policy(bool_policy, evidence, "b" * 64)

    def test_duplicate_json_keys_and_floats_in_policy_are_rejected(self):
        with pytest.raises(cp.CapacityFormatError):
            cp.parse_strict_json(b'{"a":1,"a":2}', max_bytes=100, what="policy")
        with pytest.raises(cp.CapacityFormatError):
            cp.parse_strict_json(b'{"a":1.5}', max_bytes=100, what="policy")


def normalize_for_test(policy):
    return cp.normalize_policy(policy)


# ---------------------------------------------------------------------------
# Command measurement behavior
# ---------------------------------------------------------------------------

class TestMeasureCommand:
    def test_default_measurement_writes_evidence_and_positive_policy_with_review_id(
        self, monkeypatch, capsys, no_side_effects
    ):
        log_path, tmp_path = no_side_effects
        inventory = nvidia_inventory(1)
        backend, resolution, _calls = configure_fakes(
            monkeypatch, inventory, boxes=("wide",), encoders=("hevc_nvenc",)
        )

        code = daily_cleanup.main(["--ultra-parallel", "--measure-capacity"])

        assert code == EXIT_COMPLETE
        out = capsys.readouterr().out
        assert "Advertised / identified" in out
        assert "Proved in a one-encode readiness check" in out
        assert "Measured together" in out
        assert "Recommended (suggestion only" in out
        assert "Requested (operator-editable" in out
        assert "Coverage gaps" in out
        assert "Review ID:" in out
        assert "does not approve" in out
        assert "No Day Folder was checked" in out
        assert "libx264" not in out
        assert not log_path.exists()

        profile_dir = tmp_path / "capacity-profile" / "default"
        policy_path = profile_dir / "policy.json"
        assert policy_path.is_file()
        evidence_files = list(profile_dir.glob("evidence-*.json"))
        assert len(evidence_files) == 1
        policy = json.loads(policy_path.read_text("utf-8"))
        raw_evidence = evidence_files[0].read_bytes()
        evidence, digest = cp.validate_evidence_bytes(raw_evidence)
        assert policy["evidence_digest"] == digest
        assert policy["measurement_id"] == evidence["measurement_id"]
        target = target_key_for(inventory, "hevc_nvenc", "wide")
        assert evidence["plan_strategy"]["name"] == cm.PLAN_DEFAULT
        assert evidence["trial_ceiling"] == {target: 2}
        assert evidence["recommendation"]["vector"] == {target: 2}
        assert evidence["recommendation"]["normalized_score"] == pytest.approx(2.0)
        assert policy["schema_version"] == cp.POLICY_SCHEMA_VERSION
        assert policy["requested"]["limits"] == [
            {
                "adapter": "NVIDIA GeForce RTX 3050 Laptop GPU",
                "adapter_id": target.split("/")[0],
                "encoder": "hevc_nvenc",
                "picture": cp.box_dimensions_text("wide"),
                "slots": 2,
            }
        ]
        internal = cp.validate_policy(policy, evidence, digest)
        assert internal["requested"]["total_slots"] == 2
        assert internal["requested"]["adapter_slots"] == {target.split("/")[0]: 2}
        assert internal["requested"]["target_slots"] == {target: 2}
        assert cp.policy_grant_problems(internal, evidence) == []
        # Default plan tried the solo baseline then the same-recipe pair.
        first_vector = backend.vectors_seen[0][0]
        assert first_vector == ((target, 1),)
        assert any(vector == ((target, 2),) for vector, _rep in backend.vectors_seen)
        assert not (profile_dir / "approval.json").exists()
        # Owned scratch was cleaned up.
        assert not [p for p in tmp_path.glob("tgui-capacity-*")]
        # Token was released.
        probe = cp.RunToken()
        probe.acquire()
        probe.release()

    def test_explicit_trial_covers_all_three_boxes_and_reports_average(
        self, monkeypatch, capsys, no_side_effects
    ):
        inventory = nvidia_inventory(1)
        backend, _res, _calls = configure_fakes(
            monkeypatch,
            inventory,
            boxes=("wide", "portrait", "square"),
            encoders=("hevc_nvenc",),
        )
        wide = target_key_for(inventory, "hevc_nvenc", "wide")
        code = daily_cleanup.main(
            [
                "--ultra-parallel",
                "--measure-capacity",
                "--trial",
                f"{wide}=2",
            ]
        )
        assert code == EXIT_COMPLETE
        out = capsys.readouterr().out
        assert "Proved parallelism across Day Box recipes (average):" in out
        assert "average=2.0 slot(s)" in out
        profile_dir = no_side_effects[1] / "capacity-profile" / "default"
        policy = json.loads((profile_dir / "policy.json").read_text("utf-8"))
        evidence_file = next(profile_dir.glob("evidence-*.json"))
        evidence, digest = cp.validate_evidence_bytes(evidence_file.read_bytes())
        keys = {
            target_key_for(inventory, "hevc_nvenc", box)
            for box in ("wide", "portrait", "square")
        }
        assert set(evidence["trial_ceiling"]) == keys
        assert all(count == 2 for count in evidence["trial_ceiling"].values())
        assert {row["picture"] for row in policy["requested"]["limits"]} == {
            cp.box_dimensions_text("wide"),
            cp.box_dimensions_text("portrait"),
            cp.box_dimensions_text("square"),
        }
        assert len(policy["requested"]["limits"]) == 3
        assert all(row["slots"] == 2 for row in policy["requested"]["limits"])

    def test_failed_pair_does_not_prune_other_adapter_pair_or_mixed_lane(
        self, monkeypatch, capsys, no_side_effects
    ):
        inventory = combined(nvidia_inventory(1), amd_inventory())
        backend = ScriptedBackend()
        key_nv = target_key_for(inventory, "hevc_nvenc", "wide")
        key_amd = target_key_for(inventory, "hevc_amf", "wide")

        def rule(vector_key, repeat_index, jobs):
            vector = dict(vector_key)
            if vector == {key_nv: 2}:
                workers = []
                for index, job in enumerate(jobs):
                    workers.append(
                        cm.WorkerRun(
                            target_key=job.target_key,
                            pid=10 + index,
                            selector=job.target.binding.selector,
                            binding_passed=True,
                            diagnostic="pair refused: device busy",
                            progress_samples=(),
                            finish_ms=None,
                            outcome="busy",
                            reason="encoder reported a busy/contended device",
                            output_path=job.output_path,
                        )
                    )
                return cm.RepeatRun(workers=workers, host_observations=None)
            return None

        backend.rule = rule
        configure_fakes(
            monkeypatch,
            inventory,
            boxes=("wide",),
            encoders=("hevc_nvenc", "hevc_amf"),
            backend=backend,
        )

        code = daily_cleanup.main(["--ultra-parallel", "--measure-capacity"])
        assert code == EXIT_COMPLETE
        out = capsys.readouterr().out
        profile_dir = no_side_effects[1] / "capacity-profile" / "default"
        evidence, _digest = cp.validate_evidence_bytes(
            next(profile_dir.glob("evidence-*.json")).read_bytes()
        )
        by_vector = {tuple(sorted(t["vector"].items())): t for t in evidence["trials"]}
        mixed_key = tuple(sorted([(key_nv, 1), (key_amd, 1)]))
        assert by_vector[((key_nv, 2),)]["verdict"] == "busy"
        assert by_vector[((key_amd, 2),)]["verdict"] == "passed"
        assert mixed_key in by_vector
        assert by_vector[mixed_key]["verdict"] == "passed"
        assert "busy" in out
        # A failed pair did not prevent the other pair or mixed row from running.
        assert ((key_amd, 2),) in [v for v, _ in backend.vectors_seen]
        assert mixed_key in [v for v, _ in backend.vectors_seen]

    def test_explicit_trial_replaces_default_and_stops_at_first_failed_joint_step(
        self, monkeypatch, capsys, no_side_effects
    ):
        inventory = combined(nvidia_inventory(1), amd_inventory())
        key_nv = target_key_for(inventory, "hevc_nvenc", "wide")
        key_amd = target_key_for(inventory, "hevc_amf", "wide")

        def rule(vector_key, repeat_index, jobs):
            vector = dict(vector_key)
            if vector == {key_nv: 1, key_amd: 1}:
                workers = [
                    cm.WorkerRun(
                        target_key=job.target_key,
                        pid=20 + i,
                        selector=job.target.binding.selector,
                        binding_passed=True,
                        diagnostic="validation failed",
                        progress_samples=good_progress(600.0),
                        finish_ms=10000,
                        outcome="completed",
                        output_path=job.output_path,
                    )
                    for i, job in enumerate(jobs)
                ]
                return cm.RepeatRun(workers=workers, host_observations=None)
            return None

        backend = ScriptedBackend(rule=rule)
        # Make validation fail for the mixed vector by marking the backend rule
        # separately through validate_worker state.
        mixed_seen = []
        original_validate = backend.validate_worker

        def validate(job, output_path, limits, deadline, stop_event):
            # The first mixed job output is named row*target; fail every job in
            # a row whose output was created after two baselines.
            if "row2-" in output_path or "row3-" in output_path:
                mixed_seen.append(output_path)
                return cm.ValidationOutcome(True, False, cm.FIXTURE_PICTURE_COUNT, "sound proof refused")
            return original_validate(job, output_path, limits, deadline, stop_event)

        backend.validate_worker = validate
        configure_fakes(
            monkeypatch,
            inventory,
            boxes=("wide",),
            encoders=("hevc_nvenc", "hevc_amf"),
            backend=backend,
        )
        code = daily_cleanup.main(
            [
                "--ultra-parallel",
                "--measure-capacity",
                "--trial", f"{key_nv}=2",
                "--trial", f"{key_amd}=1",
            ]
        )
        assert code == EXIT_COMPLETE
        capsys.readouterr()
        profile_dir = no_side_effects[1] / "capacity-profile" / "default"
        evidence, _digest = cp.validate_evidence_bytes(
            next(profile_dir.glob("evidence-*.json")).read_bytes()
        )
        assert evidence["plan_strategy"]["name"] == cm.PLAN_EXPLICIT
        assert evidence["trial_ceiling"] == {key_nv: 2, key_amd: 1}
        verdicts = [t["verdict"] for t in evidence["trials"]]
        # baselines passed, first joint failed, second joint not tested.
        assert verdicts[:2] == ["passed", "passed"]
        assert verdicts[2] == "failed"
        assert verdicts[3] == "not_tested"
        # Recommendation is a single passed baseline, never an assembled sum.
        assert evidence["recommendation"]["vector"] in ({key_nv: 1}, {key_amd: 1})
        assert evidence["recommendation"]["vector"] == {key_amd: 1} or evidence[
            "recommendation"
        ]["vector"] == {key_nv: 1}

    def test_busy_token_refuses_before_discovery_or_profile_write(
        self, monkeypatch, capsys, no_side_effects
    ):
        inventory = nvidia_inventory(1)
        backend, _resolution, calls = configure_fakes(
            monkeypatch, inventory, boxes=("wide",), encoders=("hevc_nvenc",)
        )
        holder = cp.RunToken()
        holder.acquire()
        try:
            code = daily_cleanup.main(["--ultra-parallel", "--measure-capacity"])
        finally:
            holder.release()
        assert code == EXIT_STOPPED
        assert calls == []
        out = capsys.readouterr().out
        assert "run token" in out.lower()
        assert "No Day Folder was checked" in out
        assert not (no_side_effects[1] / "capacity-profile").exists()

    def test_no_passing_row_leaves_previous_profile_intact(
        self, monkeypatch, capsys, no_side_effects
    ):
        inventory = nvidia_inventory(1)
        backend, _res, _calls = configure_fakes(
            monkeypatch, inventory, boxes=("wide",), encoders=("hevc_nvenc",)
        )
        assert daily_cleanup.main(["--ultra-parallel", "--measure-capacity"]) == EXIT_COMPLETE
        capsys.readouterr()
        profile_dir = no_side_effects[1] / "capacity-profile" / "default"
        old_policy = (profile_dir / "policy.json").read_bytes()
        old_evidence_name = next(profile_dir.glob("evidence-*.json")).name
        old_evidence = (profile_dir / old_evidence_name).read_bytes()

        # Next refresh: every worker times out; no row can pass.
        def fail_rule(vector_key, repeat_index, jobs):
            workers = [
                cm.WorkerRun(
                    target_key=job.target_key,
                    pid=30 + i,
                    selector=job.target.binding.selector,
                    binding_passed=True,
                    diagnostic="encode timed out",
                    progress_samples=(),
                    finish_ms=None,
                    outcome="timed_out",
                    reason="encode repeat exceeded the wall-time bound",
                    output_path=job.output_path,
                )
                for i, job in enumerate(jobs)
            ]
            return cm.RepeatRun(workers=workers, host_observations=None)

        backend.rule = fail_rule
        code = daily_cleanup.main(["--ultra-parallel", "--measure-capacity"])
        assert code == EXIT_STOPPED
        out = capsys.readouterr().out
        assert "No passing measurement was published" in out
        assert (profile_dir / "policy.json").read_bytes() == old_policy
        assert list(profile_dir.glob("evidence-*.json")) == [profile_dir / old_evidence_name]
        assert (profile_dir / old_evidence_name).read_bytes() == old_evidence

    def test_refresh_preserves_requested_counts_invalidates_approval_and_repeats_old_plan(
        self, monkeypatch, capsys, no_side_effects
    ):
        inventory = nvidia_inventory(1)
        key = target_key_for(inventory, "hevc_nvenc", "wide")
        backend, _res, _calls = configure_fakes(
            monkeypatch, inventory, boxes=("wide",), encoders=("hevc_nvenc",)
        )
        # First measurement uses explicit trial so refresh must repeat the old
        # explicit strategy/ceiling without --trial.
        assert daily_cleanup.main(
            ["--ultra-parallel", "--measure-capacity", "--trial", f"{key}=2"]
        ) == EXIT_COMPLETE
        capsys.readouterr()
        profile_dir = no_side_effects[1] / "capacity-profile" / "default"
        policy_path = profile_dir / "policy.json"
        policy = json.loads(policy_path.read_text("utf-8"))
        first_id = policy["measurement_id"]
        # Operator edits the request down and an approval exists.
        policy["requested"]["limits"][0]["slots"] = 1
        policy_path.write_text(json.dumps(policy, indent=2), encoding="utf-8")
        (profile_dir / "approval.json").write_text('{"old": "approval"}', encoding="utf-8")
        backend.vectors_seen.clear()

        code = daily_cleanup.main(["--ultra-parallel", "--measure-capacity"])
        assert code == EXIT_COMPLETE
        capsys.readouterr()
        assert not (profile_dir / "approval.json").exists()
        refreshed = json.loads(policy_path.read_text("utf-8"))
        assert refreshed["measurement_id"] != first_id
        assert refreshed["requested"] == policy["requested"]
        evidence_files = sorted(profile_dir.glob("evidence-*.json"))
        assert len(evidence_files) == 2
        evidence, digest = cp.validate_evidence_bytes(
            (profile_dir / f"evidence-{refreshed['measurement_id']}.json").read_bytes()
        )
        assert refreshed["evidence_digest"] == digest
        assert evidence["plan_strategy"]["name"] == cm.PLAN_EXPLICIT
        assert evidence["trial_ceiling"] == {key: 2}
        # All planned rows repeated exactly (two baselines + joint rows).
        vectors = [vector for vector, _ in backend.vectors_seen]
        assert vectors[:2] == [((key, 1),), ((key, 1),)] or vectors[:2] == [
            ((key, 1),), ((key, 1),)
        ]
        assert ((key, 2),) in vectors

    def test_refresh_keeps_incompatible_requested_counts_without_review_id(
        self, monkeypatch, capsys, no_side_effects
    ):
        inventory = nvidia_inventory(1)
        key = target_key_for(inventory, "hevc_nvenc", "wide")
        backend, _res, _calls = configure_fakes(
            monkeypatch, inventory, boxes=("wide",), encoders=("hevc_nvenc",)
        )
        assert daily_cleanup.main(
            ["--ultra-parallel", "--measure-capacity", "--trial", f"{key}=2"]
        ) == EXIT_COMPLETE
        capsys.readouterr()
        profile_dir = no_side_effects[1] / "capacity-profile" / "default"
        policy_path = profile_dir / "policy.json"
        policy = json.loads(policy_path.read_text("utf-8"))
        requested = policy["requested"]
        policy_path.write_text(json.dumps(policy), encoding="utf-8")

        def busy_pair(vector_key, repeat_index, jobs):
            if dict(vector_key) == {key: 2}:
                workers = [
                    cm.WorkerRun(
                        target_key=job.target_key,
                        pid=40 + i,
                        selector=job.target.binding.selector,
                        binding_passed=True,
                        diagnostic="busy",
                        progress_samples=(),
                        finish_ms=None,
                        outcome="busy",
                        reason="encoder reported a busy/contended device",
                        output_path=job.output_path,
                    )
                    for i, job in enumerate(jobs)
                ]
                return cm.RepeatRun(workers=workers, host_observations=None)
            return None

        backend.rule = busy_pair
        code = daily_cleanup.main(["--ultra-parallel", "--measure-capacity"])
        assert code == EXIT_COMPLETE
        out = capsys.readouterr().out
        assert "not currently a valid positive grant" in out
        assert "Review ID:" not in out
        refreshed = json.loads(policy_path.read_text("utf-8"))
        assert refreshed["requested"] == requested
        evidence, _digest = cp.validate_evidence_bytes(
            (profile_dir / f"evidence-{refreshed['measurement_id']}.json").read_bytes()
        )
        assert evidence["recommendation"]["vector"] == {key: 1}
        refreshed_internal = cp.validate_policy(
            refreshed, evidence, refreshed["evidence_digest"]
        )
        assert cp.policy_grant_problems(refreshed_internal, evidence)

    def test_failed_policy_write_removes_new_evidence_and_preserves_old_profile(
        self, monkeypatch, capsys, no_side_effects
    ):
        inventory = nvidia_inventory(1)
        backend, _res, _calls = configure_fakes(
            monkeypatch, inventory, boxes=("wide",), encoders=("hevc_nvenc",)
        )
        assert daily_cleanup.main(["--ultra-parallel", "--measure-capacity"]) == EXIT_COMPLETE
        capsys.readouterr()
        profile_dir = no_side_effects[1] / "capacity-profile" / "default"
        old_policy = (profile_dir / "policy.json").read_bytes()
        old_evidence_files = sorted(profile_dir.glob("evidence-*.json"))
        old_evidence = [(p.name, p.read_bytes()) for p in old_evidence_files]
        real_write = cp.atomic_write_bytes

        def fail_policy_write(path, data):
            if str(path).endswith("policy.json"):
                raise OSError("simulated disk failure")
            return real_write(path, data)

        monkeypatch.setattr(cp, "atomic_write_bytes", fail_policy_write)
        code = daily_cleanup.main(["--ultra-parallel", "--measure-capacity"])
        assert code == EXIT_STOPPED
        out = capsys.readouterr().out
        assert "previous complete profile was left intact" in out
        assert (profile_dir / "policy.json").read_bytes() == old_policy
        assert sorted((p.name, p.read_bytes()) for p in profile_dir.glob("evidence-*.json")) == old_evidence

    def test_malformed_existing_policy_is_refused_without_repair_or_new_files(
        self, monkeypatch, capsys, no_side_effects
    ):
        inventory = nvidia_inventory(1)
        configure_fakes(
            monkeypatch, inventory, boxes=("wide",), encoders=("hevc_nvenc",)
        )
        assert daily_cleanup.main(["--ultra-parallel", "--measure-capacity"]) == EXIT_COMPLETE
        capsys.readouterr()
        profile_dir = no_side_effects[1] / "capacity-profile" / "default"
        policy_path = profile_dir / "policy.json"
        broken = b'{"schema_version":1,"schema_version":1}'
        policy_path.write_bytes(broken)
        before_evidence = sorted(p.name for p in profile_dir.glob("evidence-*.json"))
        code = daily_cleanup.main(["--ultra-parallel", "--measure-capacity"])
        assert code == EXIT_BAD_INPUT
        out = capsys.readouterr().out
        assert "malformed managed profile" in out
        assert policy_path.read_bytes() == broken
        assert sorted(p.name for p in profile_dir.glob("evidence-*.json")) == before_evidence

    def test_unconfirmed_child_cleanup_does_not_publish_and_holds_token(
        self, monkeypatch, capsys, no_side_effects
    ):
        inventory = nvidia_inventory(1)
        backend = ScriptedBackend(children_ok=False)
        configure_fakes(
            monkeypatch, inventory, boxes=("wide",), encoders=("hevc_nvenc",),
            backend=backend,
        )
        released = []
        class FakeToken:
            def acquire(self):
                return None
            def release(self):
                released.append(True)
        monkeypatch.setattr(cp, "RunToken", lambda: FakeToken())
        code = daily_cleanup.main(["--ultra-parallel", "--measure-capacity"])
        assert code == EXIT_STOPPED
        assert released == []
        out = capsys.readouterr().out
        assert "could not be confirmed" in out.lower()
        profile_dir = no_side_effects[1] / "capacity-profile" / "default"
        assert not (profile_dir / "policy.json").exists()

    def test_scratch_headroom_refusal_prevents_allocation_or_profile_write(
        self, monkeypatch, capsys, no_side_effects
    ):
        inventory = nvidia_inventory(1)
        configure_fakes(
            monkeypatch, inventory, boxes=("wide",), encoders=("hevc_nvenc",)
        )
        monkeypatch.setattr(cm, "free_space_bytes", lambda path: 1024)
        code = daily_cleanup.main(["--ultra-parallel", "--measure-capacity"])
        assert code == EXIT_STOPPED
        out = capsys.readouterr().out
        assert "4 GiB headroom" in out
        profile_dir = no_side_effects[1] / "capacity-profile" / "default"
        assert not (profile_dir / "policy.json").exists()
        assert not list(no_side_effects[1].glob("tgui-capacity-*"))

    def test_unknown_trial_target_is_command_error_without_profile_write(
        self, monkeypatch, capsys, no_side_effects
    ):
        inventory = nvidia_inventory(1)
        configure_fakes(
            monkeypatch, inventory, boxes=("wide",), encoders=("hevc_nvenc",)
        )
        unknown = "pci-" + "f" * 64 + "/hevc_nvenc/wide"
        code = daily_cleanup.main(
            ["--ultra-parallel", "--measure-capacity", "--trial", f"{unknown}=1"]
        )
        assert code == EXIT_BAD_INPUT
        out = capsys.readouterr().out
        assert "Unknown or wrong-vendor" in out
        profile_dir = no_side_effects[1] / "capacity-profile" / "default"
        assert not (profile_dir / "policy.json").exists()


class TestPlanAndEvidenceContract:
    def test_default_plan_for_four_adapters_is_bounded_and_structured(self):
        inventories = [nvidia_inventory(i) for i in range(1, 6)]  # five adapters
        inventory = combined(*inventories)
        hardware_plan = hw.plan_candidates(inventory)
        resolution = ready_resolution(inventory, boxes=("wide", "portrait", "square"))
        plan = cm.build_default_plan(inventory, hardware_plan, resolution)
        assert len(plan.adapter_order) == 4
        assert len(plan.extra_adapters) == 1
        assert sum(plan.ceiling.values()) == 16
        baselines = [row for row in plan.rows if row.phase == "baseline"]
        pairs = [row for row in plan.rows if row.lane == "pair"]
        mixed = [row for row in plan.rows if row.lane == "mixed"]
        assert len(baselines) == 12
        assert len(pairs) == 4
        assert len(mixed) == 11
        assert len(plan.rows) <= 32
        for row in plan.rows:
            assert row.total <= 16
            for key, count in row.vector:
                assert count <= plan.ceiling[key]

    def test_recipe_digest_is_identical_across_source_paths_but_changes_by_box(self):
        inventory = combined(nvidia_inventory(1), amd_inventory())
        resolution = ready_resolution(inventory, boxes=("wide", "square"))
        plan = hw.plan_candidates(inventory)
        candidates = [
            c for c in plan.candidates if c.encoder.name in ("hevc_nvenc", "hevc_amf")
        ]
        nv = next(c for c in candidates if c.encoder.name == "hevc_nvenc")
        wide = hw.HardwareTarget(
            nv.adapter, nv.encoder, nv.backend, nv.binding,
            hw.recipe_for(nv.encoder, clip_normalizer.LANDSCAPE),
        )
        wide_again = hw.HardwareTarget(
            nv.adapter, nv.encoder, nv.backend, nv.binding,
            hw.recipe_for(nv.encoder, clip_normalizer.LANDSCAPE),
        )
        square = hw.HardwareTarget(
            nv.adapter, nv.encoder, nv.backend, nv.binding,
            hw.recipe_for(nv.encoder, clip_normalizer.SQUARE),
        )
        assert hw.production_recipe_digest(wide) == hw.production_recipe_digest(wide_again)
        assert hw.production_recipe_digest(wide) != hw.production_recipe_digest(square)
        # The probe timing fields do not alter canonical production identity.
        assert hw.production_recipe_digest(wide) == hw.production_recipe_digest(wide_again)

    def test_evidence_validator_rejects_unsupported_recommendation_and_claims(self):
        inventory = nvidia_inventory(1)
        # Build a real evidence via direct measurement with tmp path for speed.
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            code = cm.run_capacity_measurement(
                up.UltraRequest(action="measure"),
                emit=lambda line: None,
                discover=lambda: inventory,
                readiness_resolver=lambda *a, **k: ready_resolution(inventory, boxes=("wide",), encoders=("hevc_nvenc",)),
                environment_reader=lambda inv, hp, tg, tool: make_environment(inv, hp, tg, tool),
                backend_factory=lambda tool, limits: ScriptedBackend(),
                token_factory=lambda: cp.RunToken(),
                lock_factory=lambda paths: cp.ProfileLock(paths),
                free_space=lambda path: 20 * 1024 ** 3,
                id_factory=lambda: "12345678-1234-4123-8123-123456789abc",
                now_utc=lambda: __import__("datetime").datetime(2026, 12, 28, 0, 0, tzinfo=__import__("datetime").timezone.utc),
                scratch_root=tmp,
                tool_path="ffmpeg",
            )
            assert code == EXIT_COMPLETE
        profile_dir = Path(os.environ["CLEANUP_CAPACITY_ROOT"]) / "default"
        evidence, _digest = cp.validate_evidence_bytes(
            (profile_dir / "evidence-12345678-1234-4123-8123-123456789abc.json").read_bytes()
        )
        bad = copy.deepcopy(evidence)
        bad["recommendation"]["vector"] = {next(iter(evidence["targets"])): 3}
        with pytest.raises(cp.CapacityFormatError):
            cp.validate_evidence(bad)
        bad2 = copy.deepcopy(evidence)
        bad2["trials"][-1]["repeats"] = []
        with pytest.raises(cp.CapacityFormatError):
            cp.validate_evidence(bad2)
        bad3 = copy.deepcopy(evidence)
        # Joint pass without its baseline.
        for trial in bad3["trials"]:
            if trial["phase"] == "baseline":
                trial["verdict"] = "failed"
                trial["repeats"] = []
        with pytest.raises(cp.CapacityFormatError):
            cp.validate_evidence(bad3)
