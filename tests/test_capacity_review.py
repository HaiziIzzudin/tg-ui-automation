"""Deterministic tests for ultra-parallel capacity review and approval (07).

Every test uses fake inventories, fake environment identity, a scripted
benchmark backend and tmp_path.  No real GPU, FFmpeg process, Day Folder or
production profile is touched; the autouse fixture forbids day/log/engine paths.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import logging
import os
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import daily_cleanup
from core import capacity_measurement as cm
from core import capacity_profile as cp
from core import capacity_review as cr
from core import clip_normalizer
from core import hardware_encoding as hw
from core import ultra_parallel as up
from core.cleanup_engine import EXIT_BAD_INPUT, EXIT_COMPLETE, EXIT_STOPPED


# ---------------------------------------------------------------------------
# Fake inventories, environment and backend
# ---------------------------------------------------------------------------

def dxgi(index, luid, description, vendor, device):
    return hw.DxgiAdapter(index, luid[0], luid[1], description, vendor, device, False)


def pnp(instance, luid, location="PCI bus 1, device 0, function 0"):
    return hw.PnpAdapter(instance, luid[0], luid[1], location)


def cuda(ordinal, luid, name="NVIDIA GeForce RTX 3050 Laptop GPU"):
    return hw.CudaDevice(ordinal, name, luid[0], luid[1], 1)


NVIDIA_ID = r"PCI\VEN_10DE&DEV_25A2\4&1&0&0009"
NVIDIA_ID_2 = r"PCI\VEN_10DE&DEV_25A2\4&2&0&0009"


def nvidia_inventory(*, luid=(101, 0), dxgi_index=1, ordinal=0, instance=NVIDIA_ID):
    return hw.RawInventory(
        dxgi=(dxgi(dxgi_index, luid, "NVIDIA GeForce RTX 3050 Laptop GPU", 0x10DE, 0x25A2),),
        pnp=(pnp(instance, luid, "PCI bus 1, device 0, function 0"),),
        cuda=(cuda(ordinal, luid),),
    )


def combined(*inventories):
    return hw.RawInventory(
        dxgi=tuple(item for inv in inventories for item in inv.dxgi),
        pnp=tuple(item for inv in inventories for item in inv.pnp),
        cuda=tuple(item for inv in inventories for item in inv.cuda),
        problems=tuple(item for inv in inventories for item in inv.problems),
    )


def target_key_for(inventory, encoder_name="hevc_nvenc", box_name="wide"):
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


def good_progress(frames_per_second=600.0):
    finish_ms = int(cm.FIXTURE_PICTURE_COUNT / frames_per_second * 1000)
    samples = []
    for ms in range(0, finish_ms + 1, 1000):
        frames = min(cm.FIXTURE_PICTURE_COUNT, int(round(frames_per_second * ms / 1000.0)))
        samples.append((ms, frames))
    if samples[-1][0] != finish_ms:
        samples.append((finish_ms, cm.FIXTURE_PICTURE_COUNT))
    return tuple(samples)


class ScriptedBackend(cm.BenchmarkBackend):
    def __init__(self, *, rule=None):
        self.rule = rule
        self.calls = []

    def prepare_fixture(self, work_dir, variants, limits, deadline, stop_event):
        paths = {}
        for variant in variants:
            path = os.path.join(work_dir, f"fixture-{variant['name']}.mp4")
            Path(path).write_bytes(b"fixture")
            paths[variant["name"]] = path
        return cm.FixtureOutcome(True, paths)

    def run_repeat(self, jobs, repeat_index, work_dir, limits, deadline, stop_event):
        vector = {}
        for job in jobs:
            vector[job.target_key] = vector.get(job.target_key, 0) + 1
            Path(job.output_path).write_bytes(b"encoded")
        vector_key = tuple(sorted(vector.items()))
        self.calls.append((vector_key, repeat_index))
        if self.rule is not None:
            custom = self.rule(vector_key, repeat_index, jobs)
            if custom is not None:
                return custom
        workers = []
        for index, job in enumerate(jobs):
            samples = good_progress()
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
        for path in list(owned_paths) + [job for call in self.calls for job in ()]:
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
        return cm.CleanupOutcome(removed, (), ())

    def shutdown_and_confirm(self):
        return True, ""


@pytest.fixture(autouse=True)
def no_side_effects(tmp_path, monkeypatch):
    log_path = tmp_path / "cleanup.log"
    monkeypatch.setattr(daily_cleanup, "log_file_path", lambda: str(log_path))
    monkeypatch.setattr(
        daily_cleanup,
        "configure_logging",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("ultra-parallel routed after logging setup")
        ),
    )
    monkeypatch.setattr(
        daily_cleanup,
        "DayCleanup",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("ultra-parallel reached the cleanup engine")
        ),
    )
    monkeypatch.setattr(
        daily_cleanup,
        "is_day_folder",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("ultra-parallel checked a Day Folder")
        ),
    )
    monkeypatch.setattr(
        daily_cleanup,
        "day_folder_lease",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("ultra-parallel acquired a Day Folder lease")
        ),
    )
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local-app-data"))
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


class Machine:
    def __init__(self, inventory, *, driver_version="1.2.3", tool_digest=None,
                 tool_version="ffmpeg version 9.0-test", shared_domains=None):
        self.inventory = inventory
        self.driver_version = driver_version
        self.tool_digest = tool_digest or hashlib.sha256(b"fake-tool").hexdigest()
        self.tool_version = tool_version
        self.shared_domains = shared_domains or []
        self.ready = ready_resolution(inventory, boxes=("wide",), encoders=("hevc_nvenc",))
        self.probe_calls = []

    def environment(self, inventory, hardware_plan, targets, tool_path):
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
                "driver_version": self.driver_version,
                "luid": [int(adapter.luid_low), int(adapter.luid_high)],
                "dxgi_selector": int(adapter.primary_dxgi_index),
                "cuda_selector": cuda_selector,
            }
        return {
            "host_id": "test-host",
            "windows_build": "Windows 11 test build",
            "tool": {
                "path": tool_path,
                "version": self.tool_version,
                "digest": self.tool_digest,
            },
            "binding_revision": hw.BINDING_REVISION,
            "production_recipe_revision": hw.PRODUCTION_RECIPE_REVISION,
            "adapters": adapters,
            "shared_domains": self.shared_domains,
        }

    def resolver(self, inventory, hardware_plan, tool_path, limits):
        self.probe_calls.append(True)
        if callable(self.ready):
            return self.ready(inventory, hardware_plan, tool_path, limits)
        return self.ready


def configure_machine(monkeypatch, machine):
    monkeypatch.setattr(
        cm, "collect_environment", machine.environment
    )
    monkeypatch.setattr(
        cm, "resolve_ready_targets", machine.resolver
    )
    monkeypatch.setattr(
        cm, "default_backend_factory", lambda tool_path, limits: ScriptedBackend()
    )
    calls = []

    def discover():
        calls.append(True)
        return machine.inventory

    monkeypatch.setattr(daily_cleanup, "ultra_discover_inventory", discover)
    return calls


def measure(monkeypatch, capsys, machine):
    configure_machine(monkeypatch, machine)
    code = daily_cleanup.main(["--ultra-parallel", "--measure-capacity"])
    out = capsys.readouterr().out
    assert code == EXIT_COMPLETE
    match = re.search(r"Review ID: ([0-9a-f]{64})", out)
    assert match, out
    profile_dir = (
        Path(os.environ["LOCALAPPDATA"])
        / "TelegramAutomator"
        / "CleanupCapacity"
        / "default"
    )
    return profile_dir, match.group(1)


def edit_policy(profile_dir, mutate):
    path = profile_dir / "policy.json"
    policy = json.loads(path.read_text("utf-8"))
    mutate(policy)
    path.write_text(json.dumps(policy), encoding="utf-8")


def read_receipt(profile_dir):
    return json.loads((profile_dir / "approval.json").read_text("utf-8"))


# ---------------------------------------------------------------------------
# Read-only review and exact approval
# ---------------------------------------------------------------------------

class TestReviewAndApprove:
    def test_pending_review_shows_comparison_gaps_and_measurement_review_id_read_only(
        self, monkeypatch, capsys
    ):
        machine = Machine(nvidia_inventory())
        profile_dir, measured_id = measure(monkeypatch, capsys, machine)
        calls_before = list(machine.probe_calls)
        monkeypatch.setattr(
            cp, "RunToken",
            lambda: (_ for _ in ()).throw(AssertionError("review used run token")),
        )
        backend_calls = machine.probe_calls

        code = daily_cleanup.main(["--ultra-parallel", "--review-capacity"])

        assert code == EXIT_STOPPED
        out = capsys.readouterr().out
        assert "Ultra-parallel capacity review" in out
        assert "Read-only review" in out
        assert "Measured together" in out
        assert "Recommended (suggestion only" in out
        assert "Requested (operator-editable" in out
        assert "Uncovered adapter/Box recipes" in out
        assert "approval pending" in out
        assert "No Day Folder was checked" in out
        assert f"Review ID: {measured_id}" in out
        assert not (profile_dir / "approval.json").exists()
        assert machine.probe_calls == calls_before == backend_calls
        assert not (profile_dir / "approval.json").exists()

    def test_approve_exact_id_writes_receipt_atomically_then_review_is_ready(
        self, monkeypatch, capsys
    ):
        machine = Machine(nvidia_inventory())
        profile_dir, review_id = measure(monkeypatch, capsys, machine)
        monkeypatch.setattr(
            cp, "RunToken",
            lambda: (_ for _ in ()).throw(AssertionError("approve used run token")),
        )

        code = daily_cleanup.main(
            ["--ultra-parallel", "--approve-capacity", review_id]
        )
        out = capsys.readouterr().out
        assert code == EXIT_COMPLETE
        assert "Approval recorded" in out
        assert "No Day Folder was checked" in out
        assert "no cleanup started" in out.lower()
        receipt = read_receipt(profile_dir)
        assert set(receipt) == {
            "schema_version",
            "profile",
            "approved_utc",
            "measurement_id",
            "evidence_digest",
            "policy_digest",
            "review_id",
        }
        assert receipt["profile"] == "default"
        assert receipt["review_id"] == review_id
        policy = json.loads((profile_dir / "policy.json").read_text("utf-8"))
        assert receipt["measurement_id"] == policy["measurement_id"]
        assert receipt["evidence_digest"] == policy["evidence_digest"]
        assert receipt["policy_digest"] == cp.canonical_policy_digest(
            cp.normalize_policy(policy)
        )

        calls_before = len(machine.probe_calls)
        assert daily_cleanup.main(["--ultra-parallel", "--review-capacity"]) == EXIT_COMPLETE
        out = capsys.readouterr().out
        assert "Status: approved" in out
        assert "Ready:" in out
        assert len(machine.probe_calls) == calls_before

    def test_approve_mismatched_id_is_held_without_receipt(
        self, monkeypatch, capsys
    ):
        machine = Machine(nvidia_inventory())
        profile_dir, review_id = measure(monkeypatch, capsys, machine)
        wrong = "0" * 64 if review_id != "0" * 64 else "1" * 64

        code = daily_cleanup.main(["--ultra-parallel", "--approve-capacity", wrong])
        out = capsys.readouterr().out
        assert code == EXIT_STOPPED
        assert "does not match" in out
        assert "No Day Folder was checked" in out
        assert not (profile_dir / "approval.json").exists()

    def test_missing_profile_and_missing_evidence_are_holds(
        self, monkeypatch, capsys
    ):
        machine = Machine(nvidia_inventory())
        configure_machine(monkeypatch, machine)
        assert daily_cleanup.main(["--ultra-parallel", "--review-capacity"]) == EXIT_STOPPED
        out = capsys.readouterr().out
        assert "--measure-capacity" in out
        assert "No Day Folder" in out
        assert machine.probe_calls == []

        profile_dir, _ = measure(monkeypatch, capsys, machine)
        calls_before = list(machine.probe_calls)
        for path in profile_dir.glob("evidence-*.json"):
            path.unlink()
        assert daily_cleanup.main(["--ultra-parallel", "--review-capacity"]) == EXIT_STOPPED
        out = capsys.readouterr().out
        assert "missing" in out.lower()
        assert "malformed" not in out.lower()
        assert machine.probe_calls == calls_before

    def test_malformed_policy_evidence_or_receipt_is_code_two(
        self, monkeypatch, capsys
    ):
        machine = Machine(nvidia_inventory())
        profile_dir, review_id = measure(monkeypatch, capsys, machine)
        policy_path = profile_dir / "policy.json"
        good = policy_path.read_bytes()
        policy_path.write_bytes(b'{"schema_version":1,"schema_version":1}')
        assert daily_cleanup.main(["--ultra-parallel", "--review-capacity"]) == EXIT_BAD_INPUT
        out = capsys.readouterr().out
        assert "malformed managed profile" in out
        assert "No Day Folder was checked" in out
        policy_path.write_bytes(good)

        assert daily_cleanup.main(
            ["--ultra-parallel", "--approve-capacity", review_id]
        ) == EXIT_COMPLETE
        capsys.readouterr()
        (profile_dir / "approval.json").write_text("{broken", encoding="utf-8")
        assert daily_cleanup.main(["--ultra-parallel", "--review-capacity"]) == EXIT_BAD_INPUT
        out = capsys.readouterr().out
        assert "malformed managed profile" in out

    def test_inconsistent_target_key_in_evidence_is_rejected(
        self, monkeypatch, capsys
    ):
        machine = Machine(nvidia_inventory())
        profile_dir, _ = measure(monkeypatch, capsys, machine)
        evidence_file = next(profile_dir.glob("evidence-*.json"))
        evidence = json.loads(evidence_file.read_text("utf-8"))
        key = next(iter(evidence["targets"]))
        evidence["targets"][key]["adapter_key"] = "pci-" + "b" * 64
        raw = cp.canonical_json_bytes(evidence)
        evidence_file.write_bytes(raw)
        edit_policy(
            profile_dir,
            lambda policy: policy.__setitem__(
                "evidence_digest", hashlib.sha256(raw).hexdigest()
            ),
        )
        assert daily_cleanup.main(["--ultra-parallel", "--review-capacity"]) == EXIT_BAD_INPUT
        out = capsys.readouterr().out
        assert "malformed managed profile" in out

    def test_zero_policy_and_out_of_envelope_request_hold_without_review_id(
        self, monkeypatch, capsys
    ):
        machine = Machine(nvidia_inventory())
        profile_dir, _ = measure(monkeypatch, capsys, machine)
        key = target_key_for(nvidia_inventory())
        adapter = key.split("/")[0]

        def zero(policy):
            policy["requested"] = {
                "total_slots": 0,
                "adapter_slots": {adapter: 0},
                "target_slots": {key: 0},
            }

        edit_policy(profile_dir, zero)
        code = daily_cleanup.main(["--ultra-parallel", "--review-capacity"])
        out = capsys.readouterr().out
        assert code == EXIT_STOPPED
        assert "all zero" in out
        assert "Review ID:" not in out
        assert "No Day Folder was checked" in out

        def above_envelope(policy):
            policy["requested"] = {
                "total_slots": 3,
                "adapter_slots": {adapter: 3},
                "target_slots": {key: 3},
            }

        edit_policy(profile_dir, above_envelope)
        code = daily_cleanup.main(["--ultra-parallel", "--review-capacity"])
        out = capsys.readouterr().out
        assert code == EXIT_STOPPED
        assert "jointly covered" in out
        assert "Review ID:" not in out
        assert "total_slots=3" in out
        assert daily_cleanup.main(
            ["--ultra-parallel", "--approve-capacity", "a" * 64]
        ) == EXIT_STOPPED
        capsys.readouterr()
        assert not (profile_dir / "approval.json").exists()

    def test_cap_conflict_is_malformed_code_two_not_clamped(
        self, monkeypatch, capsys
    ):
        machine = Machine(nvidia_inventory())
        profile_dir, _ = measure(monkeypatch, capsys, machine)
        key = target_key_for(nvidia_inventory())
        adapter = key.split("/")[0]

        def conflict(policy):
            policy["requested"]["total_slots"] = 1
            policy["requested"]["adapter_slots"] = {adapter: 1}
            policy["requested"]["target_slots"] = {key: 2}

        edit_policy(profile_dir, conflict)
        assert daily_cleanup.main(["--ultra-parallel", "--review-capacity"]) == EXIT_BAD_INPUT
        out = capsys.readouterr().out
        assert "malformed managed profile" in out
        assert "target_slots." in out
        assert "adapter_slots." in out
        assert not (profile_dir / "approval.json").exists()

    def test_edit_invalidates_approval_and_cosmetic_edit_does_not(
        self, monkeypatch, capsys
    ):
        inventory = nvidia_inventory()
        machine = Machine(inventory)
        machine.ready = ready_resolution(
            inventory, boxes=("wide", "square"), encoders=("hevc_nvenc",)
        )
        profile_dir, _ = measure(monkeypatch, capsys, machine)
        key = target_key_for(inventory)
        square_key = target_key_for(inventory, box_name="square")
        adapter = key.split("/")[0]
        # Explicitly request two wide slots and zero square slots (square is known evidence).
        edit_policy(
            profile_dir,
            lambda policy: policy["requested"].update(
                {
                    "total_slots": 2,
                    "adapter_slots": {adapter: 2},
                    "target_slots": {key: 2, square_key: 0},
                }
            ),
        )
        assert daily_cleanup.main(["--ultra-parallel", "--review-capacity"]) == EXIT_STOPPED
        out = capsys.readouterr().out
        review_id = re.search(r"Review ID: ([0-9a-f]{64})", out).group(1)
        assert daily_cleanup.main(
            ["--ultra-parallel", "--approve-capacity", review_id]
        ) == EXIT_COMPLETE
        capsys.readouterr()

        # Cosmetic formatting and explicit zero entries keep the same canonical request.
        policy_path = profile_dir / "policy.json"
        policy = json.loads(policy_path.read_text("utf-8"))
        policy["requested"]["target_slots"][square_key] = 0
        policy_path.write_text(json.dumps(policy, indent=2), encoding="utf-8")
        assert daily_cleanup.main(["--ultra-parallel", "--review-capacity"]) == EXIT_COMPLETE
        capsys.readouterr()

        # Effective edit: lower every cap to 1. The old approval must be invalid.
        def lower(policy):
            policy["requested"] = {
                "total_slots": 1,
                "adapter_slots": {adapter: 1},
                "target_slots": {key: 1, square_key: 0},
            }

        edit_policy(profile_dir, lower)
        assert daily_cleanup.main(["--ultra-parallel", "--review-capacity"]) == EXIT_STOPPED
        out = capsys.readouterr().out
        assert "not valid for the current request" in out
        new_id = re.search(r"Review ID: ([0-9a-f]{64})", out).group(1)
        assert new_id != review_id
        assert daily_cleanup.main(
            ["--ultra-parallel", "--approve-capacity", review_id]
        ) == EXIT_STOPPED
        out = capsys.readouterr().out
        assert "does not match" in out
        assert daily_cleanup.main(
            ["--ultra-parallel", "--approve-capacity", new_id]
        ) == EXIT_COMPLETE
        capsys.readouterr()
        assert read_receipt(profile_dir)["review_id"] == new_id

    def test_stale_age_future_clock_and_changed_identities_hold_without_approval(
        self, monkeypatch, capsys
    ):
        machine = Machine(nvidia_inventory())
        profile_dir, review_id = measure(monkeypatch, capsys, machine)
        evidence_file = next(profile_dir.glob("evidence-*.json"))
        original_now = cm.default_now_utc()
        future = original_now + _dt.timedelta(days=31)
        monkeypatch.setattr(cm, "default_now_utc", lambda: future)
        assert daily_cleanup.main(["--ultra-parallel", "--review-capacity"]) == EXIT_STOPPED
        out = capsys.readouterr().out
        assert "older than 30 days" in out
        assert "Review ID:" not in out
        monkeypatch.setattr(cm, "default_now_utc", lambda: original_now - _dt.timedelta(minutes=10))
        assert daily_cleanup.main(["--ultra-parallel", "--review-capacity"]) == EXIT_STOPPED
        out = capsys.readouterr().out
        assert "earlier than evidence completion" in out
        monkeypatch.setattr(cm, "default_now_utc", lambda: original_now)
        capsys.readouterr()

        machine.tool_digest = hashlib.sha256(b"changed-tool").hexdigest()
        assert daily_cleanup.main(
            ["--ultra-parallel", "--approve-capacity", review_id]
        ) == EXIT_STOPPED
        out = capsys.readouterr().out
        assert "tool bytes or version changed" in out
        assert not (profile_dir / "approval.json").exists()
        machine.tool_digest = hashlib.sha256(b"fake-tool").hexdigest()

        machine.driver_version = "9.9.9"
        assert daily_cleanup.main(["--ultra-parallel", "--review-capacity"]) == EXIT_STOPPED
        out = capsys.readouterr().out
        assert "driver_version changed" in out
        assert "Review ID:" not in out
        machine.driver_version = "1.2.3"

        # Same hardware positively rebound to new LUID/ordinal/index is allowed.
        machine.inventory = nvidia_inventory(luid=(777, 0), dxgi_index=0, ordinal=3)
        machine.ready = ready_resolution(
            machine.inventory, boxes=("wide",), encoders=("hevc_nvenc",)
        )
        assert daily_cleanup.main(
            ["--ultra-parallel", "--approve-capacity", review_id]
        ) == EXIT_COMPLETE
        capsys.readouterr()
        assert read_receipt(profile_dir)["review_id"] == review_id

    def test_changed_recipe_identity_and_lost_binding_hold(
        self, monkeypatch, capsys
    ):
        machine = Machine(nvidia_inventory())
        profile_dir, review_id = measure(monkeypatch, capsys, machine)

        # Changed recipe digest for the requested target (evidence still internally valid).
        evidence_file = next(profile_dir.glob("evidence-*.json"))
        evidence = json.loads(evidence_file.read_text("utf-8"))
        key = next(iter(evidence["targets"]))
        evidence["targets"][key]["recipe_digest"] = "f" * 64
        raw = cp.canonical_json_bytes(evidence)
        evidence_file.write_bytes(raw)
        edit_policy(
            profile_dir,
            lambda policy: policy.__setitem__(
                "evidence_digest", hashlib.sha256(raw).hexdigest()
            ),
        )
        assert daily_cleanup.main(["--ultra-parallel", "--review-capacity"]) == EXIT_STOPPED
        out = capsys.readouterr().out
        assert "recipe identity" in out or "recipe" in out
        assert "Review ID:" not in out

        # Replace with a fresh measurement, then lose the physical adapter.
        profile_dir, review_id = measure(monkeypatch, capsys, machine)
        machine.inventory = nvidia_inventory(instance=NVIDIA_ID_2)
        assert daily_cleanup.main(["--ultra-parallel", "--review-capacity"]) == EXIT_STOPPED
        out = capsys.readouterr().out
        assert "lost physical binding" in out or "no longer identified" in out
        assert "Review ID:" not in out
        assert daily_cleanup.main(
            ["--ultra-parallel", "--approve-capacity", review_id]
        ) == EXIT_STOPPED
        capsys.readouterr()
        assert not (profile_dir / "approval.json").exists()

    def test_profile_lock_busy_holds_approval_without_writing(
        self, monkeypatch, capsys
    ):
        machine = Machine(nvidia_inventory())
        profile_dir, review_id = measure(monkeypatch, capsys, machine)
        holder = cp.ProfileLock(cp.profile_paths("default"))
        holder.acquire()
        try:
            code = daily_cleanup.main(
                ["--ultra-parallel", "--approve-capacity", review_id]
            )
        finally:
            holder.release()
        out = capsys.readouterr().out
        assert code == EXIT_STOPPED
        assert "busy" in out.lower()
        assert "No Day Folder was checked" in out
        assert not (profile_dir / "approval.json").exists()

    def test_busy_measurement_row_cannot_be_approved_as_capacity(
        self, monkeypatch, capsys
    ):
        inventory = nvidia_inventory()
        machine = Machine(inventory)
        key = target_key_for(inventory)

        def busy_pair(vector_key, repeat_index, jobs):
            if dict(vector_key) == {key: 2}:
                return cm.RepeatRun(
                    workers=[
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
                    ],
                    host_observations=None,
                )
            return None

        machine_resolution = ready_resolution(inventory, boxes=("wide",), encoders=("hevc_nvenc",))
        configure_machine(monkeypatch, machine)
        monkeypatch.setattr(
            cm, "default_backend_factory", lambda tool_path, limits: ScriptedBackend(rule=busy_pair)
        )
        code = daily_cleanup.main(["--ultra-parallel", "--measure-capacity"])
        out = capsys.readouterr().out
        assert code == EXIT_COMPLETE
        # Recommendation is only the single baseline; editing to 2 must refuse.
        profile_dir = (
            Path(os.environ["LOCALAPPDATA"])
            / "TelegramAutomator"
            / "CleanupCapacity"
            / "default"
        )
        adapter = key.split("/")[0]
        edit_policy(
            profile_dir,
            lambda policy: policy["requested"].update(
                {
                    "total_slots": 2,
                    "adapter_slots": {adapter: 2},
                    "target_slots": {key: 2},
                }
            ),
        )
        assert daily_cleanup.main(["--ultra-parallel", "--review-capacity"]) == EXIT_STOPPED
        out = capsys.readouterr().out
        assert "jointly covered" in out
        assert "Review ID:" not in out

    def test_new_evidence_refresh_invalidates_old_approval(
        self, monkeypatch, capsys
    ):
        machine = Machine(nvidia_inventory())
        profile_dir, review_id = measure(monkeypatch, capsys, machine)
        assert daily_cleanup.main(
            ["--ultra-parallel", "--approve-capacity", review_id]
        ) == EXIT_COMPLETE
        capsys.readouterr()
        # Refresh writes new evidence and removes/does not carry old approval.
        configure_machine(monkeypatch, machine)
        assert daily_cleanup.main(["--ultra-parallel", "--measure-capacity"]) == EXIT_COMPLETE
        capsys.readouterr()
        assert daily_cleanup.main(["--ultra-parallel", "--review-capacity"]) == EXIT_STOPPED
        out = capsys.readouterr().out
        assert "approval pending" in out or "absent" in out
        assert daily_cleanup.main(
            ["--ultra-parallel", "--approve-capacity", review_id]
        ) == EXIT_STOPPED
        capsys.readouterr()


# ---------------------------------------------------------------------------
# Approved snapshot for ticket 08
# ---------------------------------------------------------------------------

class TestApprovedSnapshot:
    def _approved(self, monkeypatch, capsys, machine):
        profile_dir, review_id = measure(monkeypatch, capsys, machine)
        assert daily_cleanup.main(
            ["--ultra-parallel", "--approve-capacity", review_id]
        ) == EXIT_COMPLETE
        capsys.readouterr()
        return profile_dir, review_id

    def test_snapshot_contains_exact_limits_fresh_targets_and_shared_domains(
        self, monkeypatch, capsys
    ):
        inventory = nvidia_inventory()
        key = target_key_for(inventory)
        adapter = key.split("/")[0]
        machine = Machine(
            inventory,
            shared_domains=[
                {
                    "name": "shared-video",
                    "target_keys": [key],
                    "ceiling": 2,
                    "source": "test-driver",
                    "source_version": "1",
                }
            ],
        )
        profile_dir, review_id = self._approved(monkeypatch, capsys, machine)
        calls_before = len(machine.probe_calls)
        snapshot = cr.build_approved_snapshot(discover=lambda: machine.inventory)
        assert len(machine.probe_calls) == calls_before + 1
        assert snapshot.profile == "default"
        assert snapshot.review_id == review_id
        assert snapshot.total_slots == 2
        assert dict(snapshot.adapter_slots) == {adapter: 2}
        assert dict(snapshot.target_slots) == {key: 2}
        assert snapshot.targets[key].selector == "-gpu 0" or snapshot.targets[key].selector
        assert snapshot.targets[key].recipe_digest == hw.production_recipe_digest(
            snapshot.targets[key].target
        )
        assert [domain["name"] for domain in snapshot.shared_domains] == ["shared-video"]
        assert snapshot.targets[key].rebound is False

    def test_snapshot_refuses_without_approval_and_never_probes(
        self, monkeypatch, capsys
    ):
        machine = Machine(nvidia_inventory())
        profile_dir, _ = measure(monkeypatch, capsys, machine)
        calls_before = list(machine.probe_calls)
        with pytest.raises(cp.CapacityHoldError) as error:
            cr.build_approved_snapshot(discover=lambda: machine.inventory)
        assert "not valid" in str(error.value) or "no approval" in str(error.value).lower()
        assert "no day folder" in str(error.value).lower()
        assert machine.probe_calls == calls_before

    def test_snapshot_fresh_binding_failure_holds_and_rebound_hardware_is_allowed(
        self, monkeypatch, capsys
    ):
        machine = Machine(nvidia_inventory())
        profile_dir, review_id = self._approved(monkeypatch, capsys, machine)

        # Rebound same adapter (new selector) works.
        machine.inventory = nvidia_inventory(luid=(999, 0), dxgi_index=0, ordinal=4)
        machine.ready = ready_resolution(
            machine.inventory, boxes=("wide",), encoders=("hevc_nvenc",)
        )
        snapshot = cr.build_approved_snapshot(discover=lambda: machine.inventory)
        key = target_key_for(machine.inventory)
        assert snapshot.targets[key].rebound is True
        assert snapshot.targets[key].selector == machine.ready.targets[key].binding.selector
        assert snapshot.targets[key].target.binding.selector == snapshot.targets[key].selector

        # Fresh proof missing -> hold, no fallback.
        machine.ready = cm.ReadyResolution(
            targets={},
            reasons={key: "serial one-job readiness did not pass"},
        )
        with pytest.raises(cp.CapacityHoldError) as error:
            cr.build_approved_snapshot(discover=lambda: machine.inventory)
        assert "Fresh binding proof failed" in str(error.value)
        assert "no day folder was checked" in str(error.value).lower()

    def test_snapshot_boundary_never_uses_rebound_other_hardware(
        self, monkeypatch, capsys
    ):
        machine = Machine(nvidia_inventory())
        profile_dir, _ = self._approved(monkeypatch, capsys, machine)
        # Return a target with a different physical adapter under the requested key.
        wanted_key = target_key_for(machine.inventory)
        other_inventory = nvidia_inventory(instance=NVIDIA_ID_2)
        other_key = target_key_for(other_inventory)
        other_target = ready_resolution(
            other_inventory, boxes=("wide",), encoders=("hevc_nvenc",)
        ).targets[other_key]
        machine.ready = cm.ReadyResolution(
            targets={wanted_key: other_target}, reasons={}
        )
        with pytest.raises(cp.CapacityHoldError) as error:
            cr.build_approved_snapshot(discover=lambda: machine.inventory)
        assert "did not positively rebind" in str(error.value)
        assert "no day folder was checked" in str(error.value).lower()

    def test_snapshot_detects_approval_for_old_request_after_edit(
        self, monkeypatch, capsys
    ):
        machine = Machine(nvidia_inventory())
        profile_dir, review_id = self._approved(monkeypatch, capsys, machine)
        key = target_key_for(nvidia_inventory())
        adapter = key.split("/")[0]
        edit_policy(
            profile_dir,
            lambda policy: policy["requested"].update(
                {
                    "total_slots": 1,
                    "adapter_slots": {adapter: 1},
                    "target_slots": {key: 1},
                }
            ),
        )
        calls_before = list(machine.probe_calls)
        with pytest.raises(cp.CapacityHoldError) as error:
            cr.build_approved_snapshot(discover=lambda: machine.inventory)
        assert "approval" in str(error.value).lower()
        assert machine.probe_calls == calls_before
