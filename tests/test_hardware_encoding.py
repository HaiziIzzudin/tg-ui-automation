"""Deterministic tests for the Windows hardware-only readiness check.

The real GPU probes are replaced by a fake tool and fake Windows inventory;
the command-line entry, the readiness report, the policy and the probe
verification all run for real.
"""
import logging
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import daily_cleanup
from core import clip_normalizer
from core import hardware_encoding as hw
from core import index_rebuild
from core.cleanup_engine import EXIT_BAD_INPUT, EXIT_COMPLETE, EXIT_STOPPED


# ---------------------------------------------------------------------------
# Inventory helpers
# ---------------------------------------------------------------------------

def nvidia_inventory(
    *,
    ordinal: int = 0,
    luid: Tuple[int, int] = (101, 0),
    dxgi_index: int = 1,
    description: str = "NVIDIA GeForce RTX 3050 Laptop GPU",
    instance: str = r"PCI\VEN_10DE&DEV_25A2\4&1&0&0009",
    location: str = "PCI bus 1, device 0, function 0",
    cuda: bool = True,
    software: bool = False,
) -> hw.RawInventory:
    dxgi = hw.DxgiAdapter(
        dxgi_index, luid[0], luid[1], description, 0x10DE, 0x25A2, software
    )
    pnp = hw.PnpAdapter(instance, luid[0], luid[1], location)
    devices = (
        (hw.CudaDevice(ordinal, description, luid[0], luid[1], 1),)
        if cuda
        else ()
    )
    return hw.RawInventory(dxgi=(dxgi,), pnp=(pnp,), cuda=devices)


def amd_inventory(
    *,
    luids: Tuple[Tuple[int, int], ...] = ((201, 0),),
    dxgi_indices: Tuple[int, ...] = (0,),
    description: str = "AMD RadeonT 660M",
    instance: str = r"PCI\VEN_1002&DEV_1681\4&1&0&0041",
    location: str = "PCI bus 6, device 0, function 0",
    software: bool = False,
) -> hw.RawInventory:
    dxgis = tuple(
        hw.DxgiAdapter(index, luid[0], luid[1], description, 0x1002, 0x1681, software)
        for index, luid in zip(dxgi_indices, luids)
    )
    pnps = tuple(
        hw.PnpAdapter(instance, luid[0], luid[1], location)
        for luid in luids[:1]
    )
    return hw.RawInventory(dxgi=dxgis, pnp=pnps)


def intel_inventory(
    *,
    luid: Tuple[int, int] = (301, 0),
    dxgi_index: int = 2,
    description: str = "Intel(R) Iris Xe Graphics",
    instance: str = r"PCI\VEN_8086&DEV_46A3\4&2&0&0000",
) -> hw.RawInventory:
    return hw.RawInventory(
        dxgi=(hw.DxgiAdapter(dxgi_index, luid[0], luid[1], description, 0x8086, 0x46A3),),
        pnp=(hw.PnpAdapter(instance, luid[0], luid[1], "PCI bus 0, device 2, function 0"),),
    )


def combined_inventory(*inventories: hw.RawInventory) -> hw.RawInventory:
    return hw.RawInventory(
        dxgi=tuple(item for inv in inventories for item in inv.dxgi),
        pnp=tuple(item for inv in inventories for item in inv.pnp),
        cuda=tuple(item for inv in inventories for item in inv.cuda),
        problems=tuple(item for inv in inventories for item in inv.problems),
    )


# ---------------------------------------------------------------------------
# Fake recording tool
# ---------------------------------------------------------------------------

@dataclass
class EncodeSpec:
    status: int = 0
    output: Optional[str] = None
    timed_out: bool = False
    start_error: str = ""
    picture_frames: int = 6
    picture_status: int = 0
    sound_status: int = 0
    sound_us: int = 200000


def _selector_token(command) -> str:
    if "-gpu" in command:
        return f"-gpu {command[command.index('-gpu') + 1]}"
    if "-init_hw_device" in command:
        value = command[command.index("-init_hw_device") + 1]
        if value.startswith("d3d11va=dx:"):
            return f"d3d11va dx:{value.split('dx:', 1)[1]}"
        match = re.search(r"child_device=(\d+)", value)
        if match:
            return f"qsv child_device {match.group(1)}"
    return ""


def _default_binding_log(command) -> str:
    encoder = command[command.index("-c:v") + 1]
    token = _selector_token(command)
    if encoder.endswith("_nvenc"):
        ordinal = command[command.index("-gpu") + 1]
        return (
            f"[hevc_nvenc @ 0] 1 CUDA capable devices found\n"
            f"[hevc_nvenc @ 0] [ GPU #{ordinal} - < NVIDIA GeForce RTX 3050 Laptop GPU > has Compute SM 8.6 ]\n"
            f"[hevc_nvenc @ 0] supports NVENC\n"
        )
    if encoder.endswith("_amf"):
        index = token.split("dx:", 1)[1]
        return (
            f"[D3D11VA @ 0] Selecting d3d11va adapter {index}\n"
            f"[D3D11VA @ 0] Using device 1002:1681 (AMD RadeonT 660M).\n"
            f"[enc @ 0] Using device dx (type d3d11va) with {encoder} encoder.\n"
            f"[AMF @ 0] AMF initialisation succeeded via D3D11.\n"
        )
    if encoder.endswith("_qsv"):
        index = token.split()[-1]
        return (
            f"[D3D11VA @ 0] Selecting d3d11va adapter {index}\n"
            f"[D3D11VA @ 0] Using device 8086:46a3 (Intel(R) Iris Xe Graphics).\n"
            f"[QSV @ 0] Use Intel(R) oneVPL to create MFX session.\n"
        )
    return ""


class FakeTool:
    """Answers the version, encode and verify commands from scripted specs."""

    def __init__(self, scripts=None, version_status=0, version_output="ffmpeg version 9.0-test Copyright (c) test"):
        self.scripts: Dict[Tuple[str, str], List[EncodeSpec]] = {}
        for key, specs in (scripts or {}).items():
            self.scripts[key] = list(specs)
        self.version_status = version_status
        self.version_output = version_output
        self.calls: List[Tuple[List[str], float]] = []
        self.files: Dict[str, EncodeSpec] = {}
        self.encode_calls: List[List[str]] = []
        self.decode_calls: List[List[str]] = []

    def script(self, encoder: str, selector: str, *specs: EncodeSpec) -> None:
        self.scripts[(encoder, selector)] = list(specs)

    def runner(self, command, timeout):
        command = list(command)
        self.calls.append((command, timeout))
        if "-version" in command:
            return hw.CommandOutcome(
                self.version_status, self.version_output if self.version_status == 0 else ""
            )
        if "-filter_complex" in command:
            self.encode_calls.append(command)
            encoder = command[command.index("-c:v") + 1]
            key = (encoder, _selector_token(command))
            queue = self.scripts.get(key)
            spec = queue.pop(0) if queue else EncodeSpec()
            if isinstance(spec, list):
                spec = spec[0]
            if spec.timed_out:
                return hw.CommandOutcome(-1, "", feed_complete=False, timed_out=True)
            if spec.start_error:
                return hw.CommandOutcome(
                    -1, "", feed_complete=False, start_error=spec.start_error
                )
            if spec.status != 0:
                return hw.CommandOutcome(spec.status, spec.output or "encoder failed")
            output_path = command[-1]
            Path(output_path).write_bytes(b"fake-mp4")
            self.files[output_path] = spec
            text = spec.output if spec.output is not None else _default_binding_log(command)
            return hw.CommandOutcome(0, text)
        if "-progress" in command and "-i" in command:
            self.decode_calls.append(command)
            path = command[command.index("-i") + 1]
            spec = self.files.get(path, EncodeSpec())
            if "-map" in command and command[command.index("-map") + 1] == "0:v:0":
                if spec.picture_status != 0:
                    return hw.CommandOutcome(spec.picture_status, "decode error")
                return hw.CommandOutcome(
                    0, f"frame={spec.picture_frames}\nout_time_us=200000\nprogress=end\n"
                )
            if spec.sound_status != 0:
                return hw.CommandOutcome(spec.sound_status, "sound decode error")
            if spec.sound_us <= 0:
                return hw.CommandOutcome(0, "out_time_us=N/A\nprogress=end\n")
            return hw.CommandOutcome(
                0, f"out_time_us={spec.sound_us}\nprogress=end\n"
            )
        raise AssertionError(f"unexpected command: {command}")


class FakeClock:
    def __init__(self):
        self.sleeps: List[float] = []

    def sleep(self, seconds):
        self.sleeps.append(seconds)


def make_probe(
    inventory,
    tool: FakeTool,
    *,
    discover=None,
    clock=None,
    identity="tool|1",
    tmp_path=None,
):
    clock = clock or FakeClock()
    probe = hw.HardwareProbe(
        tool_path="ffmpeg",
        runner=tool.runner,
        discover=discover or (lambda: inventory),
        sleep=clock.sleep,
        executable_identity=lambda _path: identity,
        work_dir=str(tmp_path) if tmp_path is not None else None,
    )
    return probe, clock


# ---------------------------------------------------------------------------
# Policy and identity
# ---------------------------------------------------------------------------

class TestHardwarePolicy:
    def test_dxgi_aliases_of_one_physical_device_count_once(self):
        inventory = hw.RawInventory(
            dxgi=(
                hw.DxgiAdapter(0, 201, 0, "AMD RadeonT 660M", 0x1002, 0x1681),
                hw.DxgiAdapter(2, 202, 0, "AMD RadeonT 660M", 0x1002, 0x1681),
            ),
            pnp=(
                hw.PnpAdapter(r"PCI\VEN_1002&DEV_1681\4&1&0&0041", 201, 0, "PCI bus 6"),
                # Second LUID maps to the same PnP device in this synthetic alias case.
                hw.PnpAdapter(r"PCI\VEN_1002&DEV_1681\4&1&0&0041", 202, 0, "PCI bus 6"),
            ),
        )
        plan = hw.plan_candidates(inventory)
        assert len(plan.adapters) == 1
        assert plan.adapters[0].dxgi_indices == (0, 2)
        assert [(c.encoder.name, c.binding.selector) for c in plan.candidates] == [
            ("hevc_amf", "d3d11va dx:0"),
            ("h264_amf", "d3d11va dx:0"),
        ]
        assert any("counted once" in skip.reason for skip in plan.skips)

    def test_integrated_gpu_is_usable_and_display_alias_is_explained(self):
        inventory = hw.RawInventory(
            dxgi=(
                hw.DxgiAdapter(0, 201, 0, "NVIDIA GeForce RTX 3050 Laptop GPU", 0x10DE, 0x25A2),
                hw.DxgiAdapter(1, 202, 0, "AMD RadeonT 660M", 0x1002, 0x1681),
                hw.DxgiAdapter(2, 203, 0, "AMD RadeonT 660M", 0x1002, 0x1681),
            ),
            pnp=(
                hw.PnpAdapter(r"PCI\VEN_10DE&DEV_25A2\4&1&0&0009", 201, 0, "PCI bus 1"),
                hw.PnpAdapter(r"PCI\VEN_1002&DEV_1681\4&1&0&0041", 202, 0, "PCI bus 6"),
                hw.PnpAdapter(r"ROOT\DISPLAY\0000", 203, 0, ""),
            ),
            cuda=(hw.CudaDevice(0, "NVIDIA GeForce RTX 3050 Laptop GPU", 201, 0),),
        )
        plan = hw.plan_candidates(inventory)
        assert any("AMD RadeonT 660M" in a.description for a in plan.adapters)
        assert [c.encoder.name for c in plan.candidates if "AMD" in c.adapter.description] == [
            "hevc_amf",
            "h264_amf",
        ]
        text = "\n".join(skip.line() for skip in plan.skips)
        assert "display-only alias" in text
        assert "already counted once" in text
        assert "virtual or non-PCI adapter" not in text

    def test_positively_identified_identical_cards_are_two_targets(self):
        first = nvidia_inventory(
            ordinal=0,
            luid=(101, 0),
            dxgi_index=1,
            instance=r"PCI\VEN_10DE&DEV_25A2\4&1&0&0009",
            location="PCI bus 1, device 0, function 0",
        )
        second = nvidia_inventory(
            ordinal=1,
            luid=(102, 0),
            dxgi_index=2,
            instance=r"PCI\VEN_10DE&DEV_25A2\4&2&0&0009",
            location="PCI bus 2, device 0, function 0",
        )
        plan = hw.plan_candidates(combined_inventory(first, second))
        assert len(plan.adapters) == 2
        assert {c.binding.cuda_ordinal for c in plan.candidates} == {0, 1}
        assert {c.binding.selector for c in plan.candidates} == {"-gpu 0", "-gpu 1"}

    def test_software_virtual_unmatched_and_unproved_devices_are_excluded(self):
        inventory = hw.RawInventory(
            dxgi=(
                hw.DxgiAdapter(0, 1, 0, "Microsoft Basic Render Driver", 0x1414, 0x8C, True),
                hw.DxgiAdapter(1, 2, 0, "AMD RadeonT 660M", 0x1002, 0x1681),
                hw.DxgiAdapter(2, 3, 0, "Mystery GPU", 0x1234, 0x5678),
            ),
            pnp=(
                hw.PnpAdapter(r"ROOT\DISPLAY\0000", 2, 0, ""),
                hw.PnpAdapter(r"PCI\VEN_1234&DEV_5678\4&9&0", 3, 0, ""),
            ),
        )
        plan = hw.plan_candidates(inventory)
        assert plan.candidates == ()
        text = "\n".join(skip.line() for skip in plan.skips)
        assert "software renderer" in text
        assert "virtual or non-PCI" in text
        assert "not a supported hardware encoder family" in text
        assert "Media Foundation encoders" in text
        assert "Vulkan encoders" in text
        assert "VAAPI encoders" in text

    def test_unmatched_dxgi_luid_is_excluded(self):
        inventory = hw.RawInventory(
            dxgi=(hw.DxgiAdapter(0, 9, 0, "AMD RadeonT 660M", 0x1002, 0x1681),),
            pnp=(hw.PnpAdapter(r"PCI\VEN_1002&DEV_1681\4&1", 8, 0, ""),),
        )
        plan = hw.plan_candidates(inventory)
        assert plan.candidates == ()
        assert any("identity could not be matched" in skip.reason for skip in plan.skips)

    def test_nvenc_needs_a_positive_cuda_luid_mapping(self):
        inventory = nvidia_inventory(cuda=False)
        plan = hw.plan_candidates(inventory)
        assert plan.candidates == ()
        assert any("no CUDA device reported" in skip.reason for skip in plan.skips)

    def test_qsv_candidate_uses_hardware_session_and_no_dual_adapter(self):
        plan = hw.plan_candidates(intel_inventory())
        assert [c.encoder.name for c in plan.candidates] == ["hevc_qsv", "h264_qsv"]
        for candidate in plan.candidates:
            assert candidate.binding.init_arguments == (
                "-init_hw_device",
                "qsv=qs:hw,child_device=2,child_device_type=d3d11va",
            )
            assert candidate.binding.output_arguments == ("-dual_gfx", "0")
            assert candidate.binding.selector == "qsv child_device 2"

    def test_hardware_pin_filters_candidates_and_cpu_pin_is_rejected(self):
        inventory = combined_inventory(intel_inventory(), nvidia_inventory())
        plan = hw.plan_candidates(inventory, pin="h264_nvenc")
        assert [c.encoder.name for c in plan.candidates] == ["h264_nvenc"]
        assert hw.hardware_encoder_problem("h264_nvenc") is None
        assert "software encoder" in hw.hardware_encoder_problem("libx264")
        assert "software encoder" in hw.hardware_encoder_problem("libx265")
        assert "Unknown encoder" in hw.hardware_encoder_problem("made_up_enc")


# ---------------------------------------------------------------------------
# Probe construction, verification and caching
# ---------------------------------------------------------------------------

class TestHardwareProbe:
    def test_probe_command_carries_executable_explicit_binding_and_recipe(
        self, tmp_path
    ):
        inventory = nvidia_inventory()
        plan = hw.plan_candidates(inventory)
        candidate = plan.candidates[0]
        encoder = clip_normalizer.encoder_by_name("hevc_nvenc")
        recipe = hw.recipe_for(encoder, clip_normalizer.LANDSCAPE)
        command = hw.build_probe_command(
            r"C:\bin\ffmpeg.exe", candidate, recipe, str(tmp_path / "probe.mp4")
        )
        assert command[0] == r"C:\bin\ffmpeg.exe"
        video_at = command.index("-c:v")
        assert command[video_at + 1] == "hevc_nvenc"
        assert "-gpu" in command and command[command.index("-gpu") + 1] == "0"
        assert recipe.picture_chain in " ".join(command)
        assert clip_normalizer.AUDIO_NORMALIZER in " ".join(command)
        assert "-pix_fmt" in command
        assert "yuv420p" in command
        assert command[-1].endswith("probe.mp4")

        amf = hw.plan_candidates(amd_inventory()).candidates[0]
        amf_command = hw.build_probe_command("ffmpeg", amf, hw.recipe_for(amf.encoder), "x.mp4")
        init_at = amf_command.index("-init_hw_device")
        first_input = amf_command.index("-i")
        assert init_at < first_input
        assert amf_command[init_at + 1] == "d3d11va=dx:0"

    def test_successful_check_proves_both_codecs_on_both_adapters(self, tmp_path):
        inventory = combined_inventory(amd_inventory(), nvidia_inventory())
        tool = FakeTool()
        tool.script("hevc_amf", "d3d11va dx:0", EncodeSpec())
        tool.script("h264_amf", "d3d11va dx:0", EncodeSpec())
        tool.script("hevc_nvenc", "-gpu 0", EncodeSpec())
        tool.script("h264_nvenc", "-gpu 0", EncodeSpec())
        probe, clock = make_probe(inventory, tool, tmp_path=tmp_path)
        readiness = probe.check()
        assert readiness.ready is True
        assert readiness.tool_problem is False
        assert {(t.adapter.description, t.encoder.name) for t in readiness.targets} == {
            ("AMD RadeonT 660M", "hevc_amf"),
            ("AMD RadeonT 660M", "h264_amf"),
            ("NVIDIA GeForce RTX 3050 Laptop GPU", "hevc_nvenc"),
            ("NVIDIA GeForce RTX 3050 Laptop GPU", "h264_nvenc"),
        }
        assert len(tool.encode_calls) == 4
        assert all(timeout == hw.PROBE_TIMEOUT_SECONDS for _cmd, timeout in tool.calls)
        assert clock.sleeps == []
        report = "\n".join(readiness.report_lines())
        assert "Mode: hardware-only" in report
        assert "AMD RadeonT 660M" in report
        assert "hevc_amf" in report and "h264_nvenc" in report
        assert "Media Foundation encoders" in report

    def test_unproved_binding_is_rejected_even_when_encode_succeeds(self, tmp_path):
        inventory = nvidia_inventory()
        tool = FakeTool()
        bad_log = "[hevc_nvenc @ 0] Nvenc initialized successfully\n"
        tool.script("hevc_nvenc", "-gpu 0", EncodeSpec(output=bad_log))
        tool.script("h264_nvenc", "-gpu 0", EncodeSpec(output=bad_log))
        probe, _ = make_probe(inventory, tool, tmp_path=tmp_path)
        readiness = probe.check()
        assert readiness.ready is False
        assert readiness.targets == ()
        assert all("binding was not proved" in f.reason for f in readiness.failures)

    def test_wrong_adapter_in_log_is_rejected(self, tmp_path):
        inventory = amd_inventory()
        tool = FakeTool()
        wrong = (
            "[D3D11VA @ 0] Selecting d3d11va adapter 0\n"
            "[D3D11VA @ 0] Using device 10de:25a2 (NVIDIA GeForce RTX 3050 Laptop GPU).\n"
            "[enc @ 0] Using device dx (type d3d11va) with hevc_amf encoder.\n"
        )
        tool.script("hevc_amf", "d3d11va dx:0", EncodeSpec(output=wrong))
        tool.script("h264_amf", "d3d11va dx:0", EncodeSpec(output=wrong))
        probe, _ = make_probe(inventory, tool, tmp_path=tmp_path)
        readiness = probe.check()
        assert readiness.ready is False
        assert all("expected device 1002:1681" in f.reason for f in readiness.failures)

    def test_bad_output_frames_are_rejected(self, tmp_path):
        inventory = nvidia_inventory()
        tool = FakeTool()
        tool.script("hevc_nvenc", "-gpu 0", EncodeSpec(picture_frames=5))
        tool.script("h264_nvenc", "-gpu 0", EncodeSpec(picture_frames=5))
        probe, _ = make_probe(inventory, tool, tmp_path=tmp_path)
        readiness = probe.check()
        assert readiness.ready is False
        assert all("held 5 picture frames, expected 6" in f.reason for f in readiness.failures)

    @pytest.mark.parametrize(
        "spec, expected",
        [
            (EncodeSpec(picture_status=1), "did not decode cleanly"),
            (EncodeSpec(sound_us=0), "no decodable sound"),
            (EncodeSpec(sound_status=1), "did not decode sound cleanly"),
        ],
    )
    def test_bad_decode_or_sound_is_rejected(self, tmp_path, spec, expected):
        inventory = nvidia_inventory()
        tool = FakeTool()
        tool.script("hevc_nvenc", "-gpu 0", spec)
        tool.script("h264_nvenc", "-gpu 0", spec)
        probe, _ = make_probe(inventory, tool, tmp_path=tmp_path)
        readiness = probe.check()
        assert readiness.ready is False
        assert any(expected in f.reason for f in readiness.failures)

    def test_probe_timeout_is_bounded_and_reported(self, tmp_path):
        inventory = nvidia_inventory()
        tool = FakeTool()
        tool.script("hevc_nvenc", "-gpu 0", EncodeSpec(timed_out=True))
        tool.script("h264_nvenc", "-gpu 0", EncodeSpec(timed_out=True))
        probe, _ = make_probe(inventory, tool, tmp_path=tmp_path)
        readiness = probe.check()
        assert readiness.ready is False
        assert all("timed out after 30 seconds" in f.reason for f in readiness.failures)
        assert all(timeout == 30.0 for _cmd, timeout in tool.calls)

    def test_busy_target_gets_one_reprobe_after_fixed_cooldown(self, tmp_path):
        inventory = nvidia_inventory()
        tool = FakeTool()
        busy = EncodeSpec(status=1, output="device busy: MFX_ERR_DEVICE_BUSY")
        tool.script("hevc_nvenc", "-gpu 0", busy, EncodeSpec())
        probe, clock = make_probe(inventory, tool, tmp_path=tmp_path)
        readiness = probe.check(pin="hevc_nvenc")
        assert readiness.ready is True
        assert clock.sleeps == [30.0]
        hevc_calls = [
            cmd for cmd in tool.encode_calls if cmd[cmd.index("-c:v") + 1] == "hevc_nvenc"
        ]
        assert len(hevc_calls) == 2

    def test_always_busy_target_is_not_polled_forever(self, tmp_path):
        inventory = nvidia_inventory()
        tool = FakeTool()
        busy = EncodeSpec(status=1, output="device busy")
        tool.script("hevc_nvenc", "-gpu 0", busy, busy, busy)
        tool.script("h264_nvenc", "-gpu 0", busy, busy, busy)
        probe, clock = make_probe(inventory, tool, tmp_path=tmp_path)
        readiness = probe.check()
        assert readiness.ready is False
        assert clock.sleeps == [30.0]
        # Two codecs, one probe plus one re-probe each.
        assert len(tool.encode_calls) == 4
        assert all("still busy after one 30-second re-probe" in f.reason for f in readiness.failures)

    def test_busy_target_not_reprobed_when_another_target_proved(self, tmp_path):
        inventory = nvidia_inventory()
        tool = FakeTool()
        busy = EncodeSpec(status=1, output="device busy")
        tool.script("hevc_nvenc", "-gpu 0", busy)
        tool.script("h264_nvenc", "-gpu 0", EncodeSpec())
        probe, clock = make_probe(inventory, tool, tmp_path=tmp_path)
        readiness = probe.check()
        assert readiness.ready is True
        assert clock.sleeps == []
        assert any("no 30-second re-probe was needed" in f.reason for f in readiness.failures)

    def test_verdict_cache_is_keyed_by_adapter_executable_and_recipe(self, tmp_path):
        inventory = nvidia_inventory()
        tool = FakeTool()
        probe, _ = make_probe(inventory, tool, tmp_path=tmp_path, identity="tool|1")
        assert probe.check().ready is True
        first = len(tool.encode_calls)
        assert first == 2
        # Same invocation, same adapter, executable and recipe: reuse the verdict.
        assert probe.check().ready is True
        assert len(tool.encode_calls) == first
        # Changed recipe (square box) is not answered by the old verdict.
        assert probe.check(box=clip_normalizer.SQUARE).ready is True
        assert len(tool.encode_calls) == first + 2
        # Changed executable identity invalidates its verdicts.
        probe._executable_identity = lambda _path: "tool|2"
        assert probe.check().ready is True
        assert len(tool.encode_calls) == first + 4

    def test_lost_adapter_drops_the_cached_target_without_remapping(self, tmp_path):
        inventory = nvidia_inventory()
        tool = FakeTool()
        current = {"inventory": inventory}
        probe, _ = make_probe(inventory, tool, discover=lambda: current["inventory"], tmp_path=tmp_path)
        assert probe.check().ready is True
        current["inventory"] = hw.RawInventory()
        readiness = probe.check()
        assert readiness.ready is False
        assert readiness.targets == ()
        assert "No hardware encoder target is available" in readiness.problem

    def test_no_target_reports_actionable_failure_without_tool_fallback(self, tmp_path):
        inventory = nvidia_inventory()
        tool = FakeTool()
        failing = EncodeSpec(status=1, output="encoder failed: unsupported profile")
        tool.script("hevc_nvenc", "-gpu 0", failing)
        tool.script("h264_nvenc", "-gpu 0", failing)
        probe, _ = make_probe(inventory, tool, tmp_path=tmp_path)
        readiness = probe.check()
        assert readiness.ready is False
        assert "unsupported profile" in readiness.problem
        assert all("libx" not in " ".join(cmd) for cmd in tool.encode_calls)

    def test_unpinned_no_target_exits_one_through_the_entry(self, monkeypatch, capsys):
        patch_ordinary_checks(monkeypatch)
        inventory = amd_inventory()
        tool = FakeTool()
        failing = EncodeSpec(status=1, output="AMF encoder failed: unsupported profile")
        tool.script("hevc_amf", "d3d11va dx:0", failing)
        tool.script("h264_amf", "d3d11va dx:0", failing)
        probe = hw.HardwareProbe(
            tool_path="ffmpeg",
            runner=tool.runner,
            discover=lambda: inventory,
            sleep=lambda s: None,
            executable_identity=lambda _p: "tool|1",
        )
        monkeypatch.setattr(
            daily_cleanup, "hardware_probe", lambda tool_path: FakeProbe(probe.check())
        )
        assert daily_cleanup.main(["--check", "--hardware-only"]) == EXIT_STOPPED
        printed = capsys.readouterr().out
        assert "AMF encoder failed" in printed
        assert "No hardware encoder target passed" in printed

    def test_absent_tool_is_reported_as_tool_problem(self, tmp_path):
        inventory = nvidia_inventory()
        tool = FakeTool(version_status=1)
        probe, _ = make_probe(inventory, tool, tmp_path=tmp_path)
        readiness = probe.check()
        assert readiness.ready is False
        assert readiness.tool_problem is True
        assert "did not identify itself" in readiness.recording_reason
        assert tool.encode_calls == []

    def test_software_h265_preference_stays_ordinary_while_hardware_picks_h264(
        self, tmp_path
    ):
        # Ordinary chooser: only software H.265 works among H.265 rungs, and
        # software H.264 would work too; ordinary mode still picks libx265.
        clip_normalizer.reset_encoder_cache()
        try:
            from core.test_seam import LegacyCommandOutcome

            class OrdinaryRunner:
                def __call__(self, command):
                    encoder = command[command.index("-c:v") + 1]
                    ok = encoder in ("libx265", "h264_amf", "libx264")
                    return LegacyCommandOutcome(
                        return_code=0 if ok else 1, output=""
                    )

            chosen = clip_normalizer.choose_encoder("ffmpeg", OrdinaryRunner())
            assert chosen.name == "libx265"
        finally:
            clip_normalizer.reset_encoder_cache()

        # Hardware-only: software H.265 is never a candidate; proved H.264
        # hardware is enough.
        inventory = amd_inventory()
        tool = FakeTool()
        fail = EncodeSpec(status=1, output="codec failed")
        tool.script("hevc_amf", "d3d11va dx:0", fail)
        tool.script("h264_amf", "d3d11va dx:0", EncodeSpec())
        probe, _ = make_probe(inventory, tool, tmp_path=tmp_path)
        readiness = probe.check()
        assert readiness.ready is True
        assert [t.encoder.name for t in readiness.targets] == ["h264_amf"]
        assert all("libx" not in " ".join(cmd) for cmd in tool.encode_calls)


# ---------------------------------------------------------------------------
# Windows command / check entry
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def quiet_logging(tmp_path, monkeypatch):
    log_path = tmp_path / "logs" / "cleanup.log"
    monkeypatch.setattr(daily_cleanup, "log_file_path", lambda: str(log_path))
    monkeypatch.setenv("CLEANUP_GATE", "off")
    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    root.handlers = []
    yield
    for handler in list(root.handlers):
        handler.close()
    root.handlers = saved_handlers
    root.setLevel(saved_level)


def ready_index_check():
    return index_rebuild.ToolCheck(
        ready=True,
        found=True,
        path=index_rebuild.default_tool_path(),
        sentence=index_rebuild.READY_SENTENCE,
    )


def patch_ordinary_checks(monkeypatch):
    original = daily_cleanup.DayCleanup

    def build(*args, **kwargs):
        kwargs.setdefault("index_check", ready_index_check)
        kwargs.setdefault("recycle_probe", lambda: None)
        return original(*args, **kwargs)

    monkeypatch.setattr(daily_cleanup, "DayCleanup", build)


class FakeProbe:
    def __init__(self, readiness=None, error=None):
        self.readiness = readiness
        self.error = error
        self.pins: List[Optional[str]] = []

    def check(self, pin=None, box=None):
        self.pins.append(pin)
        if self.error is not None:
            raise self.error
        return self.readiness


def ready_readiness(pin=None):
    inventory = combined_inventory(amd_inventory(), nvidia_inventory())
    tool = FakeTool()
    if pin:
        plan = hw.plan_candidates(inventory, pin=pin)
        for candidate in plan.candidates:
            tool.script(candidate.encoder.name, candidate.binding.selector, EncodeSpec())
    else:
        tool.script("hevc_amf", "d3d11va dx:0", EncodeSpec())
        tool.script("h264_amf", "d3d11va dx:0", EncodeSpec())
        tool.script("hevc_nvenc", "-gpu 0", EncodeSpec())
        tool.script("h264_nvenc", "-gpu 0", EncodeSpec())
    probe, _ = make_probe(inventory, tool)
    return probe.check(pin=pin)


class TestHardwareCommandLine:
    def test_both_check_aliases_support_hardware_only_with_and_without_folder(
        self, tmp_path, monkeypatch, capsys
    ):
        patch_ordinary_checks(monkeypatch)
        monkeypatch.setattr(
            daily_cleanup,
            "hardware_probe",
            lambda tool_path: FakeProbe(ready_readiness()),
        )
        any_folder = tmp_path / "not-a-day"
        any_folder.mkdir()
        assert daily_cleanup.main(["--check", "--hardware-only"]) == EXIT_COMPLETE
        assert daily_cleanup.main(["--check-cleanup", "--hardware-only", str(any_folder)]) == EXIT_COMPLETE
        printed = capsys.readouterr().out
        assert "Mode: hardware-only" in printed
        assert "Hardware proved:" in printed
        assert "Write access: not checked" in printed
        assert "Recording tool: ready." in printed

    def test_bad_check_folder_is_bad_input(self, tmp_path, monkeypatch):
        patch_ordinary_checks(monkeypatch)
        fake = FakeProbe(ready_readiness())
        monkeypatch.setattr(daily_cleanup, "hardware_probe", lambda tool_path: fake)
        missing = tmp_path / "missing"
        assert (
            daily_cleanup.main(["--check", "--hardware-only", str(missing)])
            == EXIT_BAD_INPUT
        )
        assert fake.pins == []

    @pytest.mark.parametrize("pin", ["libx264", "libx265", "made_up_enc"])
    def test_cpu_or_unknown_pin_with_hardware_only_is_bad_input(
        self, monkeypatch, pin
    ):
        fake = FakeProbe(ready_readiness())
        monkeypatch.setattr(daily_cleanup, "hardware_probe", lambda tool_path: fake)
        assert daily_cleanup.main(["--check", "--hardware-only", "--encoder", pin]) == EXIT_BAD_INPUT
        assert daily_cleanup.main(["--hardware-only", "--encoder", pin, "Clips-20260105"]) == EXIT_BAD_INPUT
        assert fake.pins == []

    def test_cpu_pin_without_hardware_only_still_goes_through(
        self, tmp_path, monkeypatch
    ):
        patch_ordinary_checks(monkeypatch)
        captured = []
        original = daily_cleanup.DayCleanup

        def build(*args, **kwargs):
            captured.append(kwargs)
            kwargs.setdefault("capability_probe", lambda: type("C", (), {"ready": True, "reason": "ok"})())
            kwargs.setdefault("index_check", ready_index_check)
            kwargs.setdefault("recycle_probe", lambda: None)
            return original(*args, **kwargs)

        monkeypatch.setattr(daily_cleanup, "DayCleanup", build)
        folder = tmp_path / "Clips-20260105"
        folder.mkdir()
        assert daily_cleanup.main(["--check", "--encoder", "libx264", str(folder)]) == EXIT_COMPLETE
        assert captured[-1].get("requested_encoder") == "libx264"
        assert "hardware_check" not in captured[-1]

    def test_hardware_pin_filters_targets_and_unavailable_pin_exits_one(
        self, monkeypatch, capsys
    ):
        patch_ordinary_checks(monkeypatch)
        fake = FakeProbe(ready_readiness(pin="h264_amf"))
        monkeypatch.setattr(daily_cleanup, "hardware_probe", lambda tool_path: fake)
        assert (
            daily_cleanup.main(["--check", "--hardware-only", "--encoder", "h264_amf"])
            == EXIT_COMPLETE
        )
        assert fake.pins == ["h264_amf"]
        capsys.readouterr()

        # Only AMD adapters exist, so an exact NVIDIA pin has no usable device.
        inventory = amd_inventory()
        tool = FakeTool()
        probe = hw.HardwareProbe(
            tool_path="ffmpeg",
            runner=tool.runner,
            discover=lambda: inventory,
            sleep=lambda s: None,
            executable_identity=lambda _p: "tool|1",
        )
        fake = FakeProbe(probe.check(pin="hevc_nvenc"))
        monkeypatch.setattr(daily_cleanup, "hardware_probe", lambda tool_path: fake)
        assert (
            daily_cleanup.main(["--check", "--hardware-only", "--encoder", "hevc_nvenc"])
            == EXIT_STOPPED
        )
        printed = capsys.readouterr().out
        assert "hevc_nvenc" in printed
        assert "exact hardware encoder 'hevc_nvenc' is unavailable" in printed

    def test_reduced_log_level_still_shows_mode_and_failure(
        self, monkeypatch, capsys
    ):
        monkeypatch.setenv("LOG_LEVEL", "ERROR")
        patch_ordinary_checks(monkeypatch)
        factory = hw.HardwareProbe(
            tool_path="ffmpeg",
            runner=FakeTool(version_status=1).runner,
            discover=lambda: nvidia_inventory(),
            sleep=lambda s: None,
            executable_identity=lambda _p: "tool|1",
        )
        monkeypatch.setattr(
            daily_cleanup, "hardware_probe", lambda tool_path: FakeProbe(factory.check())
        )
        assert daily_cleanup.main(["--check", "--hardware-only"]) == EXIT_STOPPED
        printed = capsys.readouterr().out
        assert "Mode: hardware-only" in printed
        assert "STREAMS_FFMPEG_PATH" in printed
        assert "Not ready to clean" in printed

    def test_real_run_with_hardware_only_refuses_before_note_or_media_when_no_target(
        self, tmp_path, monkeypatch, capsys
    ):
        patch_ordinary_checks(monkeypatch)
        inventory = amd_inventory()
        tool = FakeTool()
        failing = EncodeSpec(status=1, output="AMF encoder failed: unsupported profile")
        tool.script("hevc_amf", "d3d11va dx:0", failing)
        tool.script("h264_amf", "d3d11va dx:0", failing)
        probe = hw.HardwareProbe(
            tool_path="ffmpeg",
            runner=tool.runner,
            discover=lambda: inventory,
            sleep=lambda _s: None,
            executable_identity=lambda _p: "tool|1",
        )
        monkeypatch.setattr(
            daily_cleanup, "hardware_probe", lambda tool_path: FakeProbe(probe.check())
        )
        folder = tmp_path / "Clips-20260105"
        folder.mkdir()
        clip_folder = folder / "Alif"
        clip_folder.mkdir()
        clip = clip_folder / "Alif_260105_231500.mp4"
        clip.write_bytes(b"clip bytes")

        assert daily_cleanup.main(["--hardware-only", str(folder)]) == EXIT_STOPPED
        printed = capsys.readouterr().out
        assert "Mode: hardware-only" in printed
        assert "Hardware failure:" in printed
        assert clip.read_bytes() == b"clip bytes"
        assert not (folder / "cleanup-day.txt").exists()
        assert sorted(path.name for path in folder.iterdir()) == ["Alif"]
        assert all("libx" not in " ".join(cmd) for cmd in tool.encode_calls)

        # Invalid input still wins with code 2.
        assert daily_cleanup.main(["--hardware-only", str(tmp_path / "missing")]) == EXIT_BAD_INPUT
        not_day = tmp_path / "not-a-day"
        not_day.mkdir()
        assert daily_cleanup.main(["--hardware-only", str(not_day)]) == EXIT_BAD_INPUT

    def test_hardware_check_does_not_enter_gate_or_touch_day_note_or_media(
        self, tmp_path, monkeypatch
    ):
        patch_ordinary_checks(monkeypatch)
        monkeypatch.setattr(
            daily_cleanup,
            "hardware_probe",
            lambda tool_path: FakeProbe(ready_readiness()),
        )

        class ExplodingGate:
            def __init__(self, *args, **kwargs):
                raise AssertionError("check must not create the Processing Gate")

        monkeypatch.setattr(daily_cleanup, "ProcessingGate", ExplodingGate)
        folder = tmp_path / "Clips-20260105"
        folder.mkdir()
        note = folder / "cleanup_day_note.json"
        note.write_text("[]", encoding="utf-8")
        clip_folder = folder / "Alif"
        clip_folder.mkdir()
        clip = clip_folder / "Alif_260105_231500.mp4"
        clip.write_bytes(b"clip bytes")

        assert daily_cleanup.main(["--check", "--hardware-only", str(folder)]) == EXIT_COMPLETE
        assert note.read_text(encoding="utf-8") == "[]"
        assert clip.read_bytes() == b"clip bytes"
        assert sorted(path.name for path in folder.iterdir()) == [
            "Alif",
            "cleanup_day_note.json",
        ]
