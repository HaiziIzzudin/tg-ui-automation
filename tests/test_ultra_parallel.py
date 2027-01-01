"""Deterministic command tests for ultra-parallel hardware inventory.

No real GPU discovery, FFmpeg process, Day Folder work, profile write or log
write is allowed in these tests. The inventory uses fake Windows inventories
through the entry program's discovery seam; everything else is real.
"""

import hashlib
import logging
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import daily_cleanup
from core import hardware_encoding as hw
from core import ultra_parallel as up
from core.cleanup_engine import EXIT_BAD_INPUT, EXIT_COMPLETE, EXIT_STOPPED


# ---------------------------------------------------------------------------
# Fake inventories
# ---------------------------------------------------------------------------

def dxgi(index, luid, description, vendor, device, software=False):
    return hw.DxgiAdapter(index, luid[0], luid[1], description, vendor, device, software)


def pnp(instance, luid, location="PCI bus 1, device 0, function 0"):
    return hw.PnpAdapter(instance, luid[0], luid[1], location)


def cuda(ordinal, luid, name="NVIDIA GeForce RTX 3050 Laptop GPU"):
    return hw.CudaDevice(ordinal, name, luid[0], luid[1], 1)


NVIDIA_ID = r"PCI\VEN_10DE&DEV_25A2\4&1&0&0009"
NVIDIA_ID_2 = r"PCI\VEN_10DE&DEV_25A2\4&2&0&0009"
AMD_ID = r"PCI\VEN_1002&DEV_1681\4&1&0&0041"
INTEL_ID = r"PCI\VEN_8086&DEV_46A3\4&2&0&0000"


def nvidia_inventory(
    *,
    ordinal=0,
    luid=(101, 0),
    dxgi_index=1,
    description="NVIDIA GeForce RTX 3050 Laptop GPU",
    instance=NVIDIA_ID,
    location="PCI bus 1, device 0, function 0",
    with_cuda=True,
):
    return hw.RawInventory(
        dxgi=(dxgi(dxgi_index, luid, description, 0x10DE, 0x25A2),),
        pnp=(pnp(instance, luid, location),),
        cuda=(cuda(ordinal, luid, description),) if with_cuda else (),
    )


def amd_inventory(
    *,
    luid=(201, 0),
    dxgi_index=0,
    description="AMD RadeonT 660M",
    instance=AMD_ID,
    location="PCI bus 6, device 0, function 0",
):
    return hw.RawInventory(
        dxgi=(dxgi(dxgi_index, luid, description, 0x1002, 0x1681),),
        pnp=(pnp(instance, luid, location),),
    )


def intel_inventory(
    *,
    luid=(301, 0),
    dxgi_index=2,
    description="Intel(R) Iris Xe Graphics",
    instance=INTEL_ID,
):
    return hw.RawInventory(
        dxgi=(dxgi(dxgi_index, luid, description, 0x8086, 0x46A3),),
        pnp=(pnp(instance, luid, "PCI bus 0, device 2, function 0"),),
    )


def combined(*inventories):
    return hw.RawInventory(
        dxgi=tuple(item for inv in inventories for item in inv.dxgi),
        pnp=tuple(item for inv in inventories for item in inv.pnp),
        cuda=tuple(item for inv in inventories for item in inv.cuda),
        problems=tuple(item for inv in inventories for item in inv.problems),
    )


def expected_adapter_key(identity):
    canonical = identity.strip().upper()
    return "pci-" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Test environment: forbid every side effect outside the fake inventory
# ---------------------------------------------------------------------------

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
    monkeypatch.setenv("CLEANUP_CAPACITY_ROOT", str(tmp_path / "capacity-profile"))
    monkeypatch.setenv("CLEANUP_GATE", "off")
    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    root.handlers = []
    yield log_path, tmp_path
    for handler in list(root.handlers):
        handler.close()
    root.handlers = saved_handlers
    root.setLevel(saved_level)


def use_inventory(monkeypatch, inventory):
    calls = []

    def discover():
        calls.append(True)
        return inventory

    monkeypatch.setattr(daily_cleanup, "ultra_discover_inventory", discover)
    return calls


def use_discovery_failure(monkeypatch, error):
    calls = []

    def discover():
        calls.append(True)
        raise error

    monkeypatch.setattr(daily_cleanup, "ultra_discover_inventory", discover)
    return calls


# ---------------------------------------------------------------------------
# Bare inventory
# ---------------------------------------------------------------------------

class TestBareInventory:
    def test_one_adapter_lists_keys_reasons_and_identification_only(
        self, monkeypatch, capsys
    ):
        inventory = nvidia_inventory()
        use_inventory(monkeypatch, inventory)

        code = daily_cleanup.main(["--ultra-parallel"])

        assert code == EXIT_COMPLETE
        out = capsys.readouterr().out
        key = expected_adapter_key(NVIDIA_ID)
        assert key in out
        assert "Identification only" in out
        assert "no cleanup started" in out
        assert "Measured capacity: not measured" in out
        assert "No Day Folder" in out
        assert f"{key}/hevc_nvenc/wide" in out
        assert f"{key}/h264_nvenc/square" in out
        assert "-gpu 0" in out
        assert "libx264" not in out
        assert "libx265" not in out

    def test_multiple_adapters_have_distinct_stable_keys(
        self, monkeypatch, capsys
    ):
        inventory = combined(amd_inventory(), nvidia_inventory(), intel_inventory())
        use_inventory(monkeypatch, inventory)

        assert daily_cleanup.main(["--ultra-parallel"]) == EXIT_COMPLETE

        out = capsys.readouterr().out
        amd_key = expected_adapter_key(AMD_ID)
        nv_key = expected_adapter_key(NVIDIA_ID)
        intel_key = expected_adapter_key(INTEL_ID)
        assert len({amd_key, nv_key, intel_key}) == 3
        for key, encoders in (
            (amd_key, ("hevc_amf", "h264_amf")),
            (nv_key, ("hevc_nvenc", "h264_nvenc")),
            (intel_key, ("hevc_qsv", "h264_qsv")),
        ):
            assert key in out
            for encoder in encoders:
                for box in ("wide", "portrait", "square"):
                    assert f"{key}/{encoder}/{box}" in out
        assert "d3d11va dx:0" in out
        assert "qsv child_device 2" in out
        assert "Identified 3 physical adapter(s)" in out

    def test_duplicate_display_names_are_separate_physical_adapters(
        self, monkeypatch, capsys
    ):
        first = nvidia_inventory(
            ordinal=0,
            luid=(101, 0),
            dxgi_index=1,
            instance=NVIDIA_ID,
            location="PCI bus 1, device 0, function 0",
        )
        second = nvidia_inventory(
            ordinal=1,
            luid=(102, 0),
            dxgi_index=2,
            instance=NVIDIA_ID_2,
            location="PCI bus 2, device 0, function 0",
        )
        use_inventory(monkeypatch, combined(first, second))

        assert daily_cleanup.main(["--ultra-parallel"]) == EXIT_COMPLETE

        out = capsys.readouterr().out
        key1 = expected_adapter_key(NVIDIA_ID)
        key2 = expected_adapter_key(NVIDIA_ID_2)
        assert key1 != key2
        assert key1 in out and key2 in out
        assert "display name shared" in out
        assert f"{key1}/hevc_nvenc/wide" in out
        assert f"{key2}/hevc_nvenc/wide" in out
        assert "-gpu 0" in out and "-gpu 1" in out

    def test_aliases_unsupported_and_software_devices_are_skipped(
        self, monkeypatch, capsys
    ):
        inventory = hw.RawInventory(
            dxgi=(
                dxgi(0, (201, 0), "AMD RadeonT 660M", 0x1002, 0x1681),
                dxgi(1, (1, 0), "Microsoft Basic Render Driver", 0x1414, 0x8C, True),
                dxgi(2, (202, 0), "AMD RadeonT 660M", 0x1002, 0x1681),
                dxgi(3, (203, 0), "AMD RadeonT 660M", 0x1002, 0x1681),
                dxgi(4, (204, 0), "Mystery GPU", 0x1234, 0x5678),
            ),
            pnp=(
                pnp(AMD_ID, (201, 0), "PCI bus 6, device 0, function 0"),
                pnp(r"ROOT\DISPLAY\0000", (203, 0), ""),
                pnp(r"PCI\VEN_1234&DEV_5678\4&9&0", (204, 0), ""),
            ),
        )
        use_inventory(monkeypatch, inventory)

        assert daily_cleanup.main(["--ultra-parallel"]) == EXIT_COMPLETE

        out = capsys.readouterr().out
        amd_key = expected_adapter_key(AMD_ID)
        assert f"{amd_key}/hevc_amf/wide" in out
        assert "display-only alias" in out
        assert "already counted once" in out
        assert "software renderer" in out
        assert "not a supported hardware encoder family" in out
        assert "virtual or non-PCI adapter" not in out

    def test_no_eligible_adapter_is_a_successful_hold(
        self, monkeypatch, capsys
    ):
        inventory = hw.RawInventory(
            dxgi=(
                dxgi(0, (1, 0), "Microsoft Basic Render Driver", 0x1414, 0x8C, True),
            ),
            pnp=(pnp(r"PCI\VEN_1414&DEV_008C\4&1", (1, 0)),),
        )
        use_inventory(monkeypatch, inventory)

        code = daily_cleanup.main(["--ultra-parallel"])

        assert code == EXIT_COMPLETE
        out = capsys.readouterr().out
        assert "No eligible hardware target" in out
        assert "Hold" in out
        assert "not measured" in out
        assert "no cleanup started" in out
        assert "software renderer" in out

    def test_unavailable_discovery_exits_one_and_says_nothing_touched(
        self, monkeypatch, capsys
    ):
        use_discovery_failure(monkeypatch, RuntimeError("DXGI enumeration failed"))
        code = daily_cleanup.main(["--ultra-parallel"])
        assert code == EXIT_STOPPED
        out = capsys.readouterr().out
        assert "DXGI enumeration failed" in out
        assert "No Day Folder" in out
        assert "no cleanup started" in out
        assert "Identification only" in out

    def test_discovery_problems_exit_one(self, monkeypatch, capsys):
        use_inventory(
            monkeypatch,
            hw.RawInventory(problems=("device discovery failed: access denied",)),
        )
        assert daily_cleanup.main(["--ultra-parallel"]) == EXIT_STOPPED
        out = capsys.readouterr().out
        assert "access denied" in out
        assert "no cleanup started" in out

    def test_ambiguous_pnp_luid_binding_is_skipped_not_guessed(
        self, monkeypatch, capsys
    ):
        # Two different physical Windows devices report the same LUID: the
        # adapter identity cannot be chosen safely.
        first_id = r"PCI\VEN_1002&DEV_1681\4&1&0&0041"
        second_id = r"PCI\VEN_1002&DEV_1681\4&2&0&0041"
        inventory = hw.RawInventory(
            dxgi=(dxgi(0, (201, 0), "AMD RadeonT 660M", 0x1002, 0x1681),),
            pnp=(
                pnp(first_id, (201, 0), "PCI bus 6"),
                pnp(second_id, (201, 0), "PCI bus 7"),
            ),
        )
        use_inventory(monkeypatch, inventory)

        assert daily_cleanup.main(["--ultra-parallel"]) == EXIT_COMPLETE
        out = capsys.readouterr().out
        assert "ambiguous binding" in out
        assert "LUID" in out
        assert "hevc_amf" not in out
        assert "No eligible hardware target" in out

    def test_ambiguous_cuda_binding_is_skipped_not_guessed(
        self, monkeypatch, capsys
    ):
        luid = (101, 0)
        inventory = hw.RawInventory(
            dxgi=(dxgi(1, luid, "NVIDIA GeForce RTX 3050 Laptop GPU", 0x10DE, 0x25A2),),
            pnp=(pnp(NVIDIA_ID, luid),),
            cuda=(
                cuda(0, luid),
                cuda(1, luid),
            ),
        )
        use_inventory(monkeypatch, inventory)

        assert daily_cleanup.main(["--ultra-parallel"]) == EXIT_COMPLETE
        out = capsys.readouterr().out
        assert "ambiguous binding" in out
        assert "CUDA" in out
        assert "hevc_nvenc" not in out
        assert "No eligible hardware target" in out

    def test_nvenc_without_positive_cuda_match_is_skipped(
        self, monkeypatch, capsys
    ):
        use_inventory(monkeypatch, nvidia_inventory(with_cuda=False))
        assert daily_cleanup.main(["--ultra-parallel"]) == EXIT_COMPLETE
        out = capsys.readouterr().out
        assert "NVENC requires a positively matched CUDA device" in out
        assert "hevc_nvenc" not in out
        assert "No eligible hardware target" in out

    def test_no_profile_log_or_day_files_are_created(
        self, monkeypatch, capsys, no_side_effects
    ):
        log_path, tmp_path = no_side_effects
        use_inventory(monkeypatch, nvidia_inventory())

        assert daily_cleanup.main(["--ultra-parallel"]) == EXIT_COMPLETE

        assert not log_path.exists()
        assert not (tmp_path / "capacity-profile").exists()
        capsys.readouterr()


# ---------------------------------------------------------------------------
# Argument routing and rejection before day access
# ---------------------------------------------------------------------------

class TestUltraArguments:
    @pytest.mark.parametrize(
        "argv",
        [
            ["--ultra-parallel", "D:\\Recordings\\Clips-20260105"],
            ["--ultra-parallel", str(Path("Clips-20260105"))],
            ["--ultra-parallel", "--capacity-profile", "default"],
            ["--ultra-parallel", "--trial", "pci-" + "a" * 64 + "/hevc_nvenc/wide=1"],
            ["--ultra-parallel", "--hardware-only"],
            ["--ultra-parallel", "--check"],
            ["--ultra-parallel", "--check-cleanup"],
            ["--ultra-parallel", "--encoder", "hevc_nvenc"],
            ["--ultra-parallel", "--encoder=hevc_nvenc"],
            ["--ultra-parallel", "--merge-leftovers"],
            ["--ultra-parallel", "--measure-capacity", "--merge-leftovers"],
            ["--ultra-parallel", "--process", "--merge-leftovers"],
            ["--ultra-parallel", "--process", "--merge-leftovers", "--merge-leftovers", "a"],
            ["--ultra-parallel", "--process", "--merge-leftovers=yes", "a"],
            ["--ultra-parallel", "--measure-capacity", "--review-capacity"],
            ["--ultra-parallel", "--process", "a", "--measure-capacity"],
            ["--ultra-parallel", "--process"],
            ["--ultra-parallel", "--process", "a", "b"],
            ["--ultra-parallel", "--measure-capacity", "--measure-capacity"],
            ["--ultra-parallel", "--process", "--process", "a"],
            ["--ultra-parallel", "--measure-capacity", "--capacity-profile", "default", "--capacity-profile", "default"],
            ["--ultra-parallel", "--ultra-parallel"],
            ["--ultra-parallel", "--capacity-profile", "Upper"],
            ["--ultra-parallel", "--capacity-profile", "-bad"],
            ["--ultra-parallel", "--measure-capacity", "--review-capacity", "--capacity-profile", "x"],
            ["--ultra-parallel", "--review-capacity", "--capacity-profile", "Upper"],
            ["--ultra-parallel", "--approve-capacity"],
            ["--ultra-parallel", "--approve-capacity", "abc"],
            ["--ultra-parallel", "--approve-capacity", "A" * 64],
            ["--ultra-parallel", "--approve-capacity", "a" * 64, "D:\\Recordings\\Clips-20260105"],
            ["--ultra-parallel", "--approve-capacity", "a" * 64, "--approve-capacity", "b" * 64],
            ["--ultra-parallel", "--review-capacity", "--trial", "pci-" + "a" * 64 + "/hevc_nvenc/wide=1"],
            ["--ultra-parallel", "--measure-capacity", "--trial", "bad=1"],
            ["--ultra-parallel", "--measure-capacity", "--trial", "pci-" + "a" * 64 + "/libx264/wide=1"],
            ["--ultra-parallel", "--measure-capacity", "--trial", "pci-" + "a" * 64 + "/hevc_nvenc/nope=1"],
            ["--ultra-parallel", "--measure-capacity", "--trial", "pci-" + "a" * 64 + "/hevc_nvenc/wide=0"],
            ["--ultra-parallel", "--measure-capacity", "--trial", "pci-" + "a" * 64 + "/hevc_nvenc/wide=129"],
            ["--ultra-parallel", "--measure-capacity", "--trial", "pci-" + "a" * 64 + "/hevc_nvenc/wide=01"],
            ["--ultra-parallel", "--measure-capacity", "--trial", "pci-" + "a" * 64 + "/hevc_nvenc/wide=1", "--trial", "pci-" + "a" * 64 + "/hevc_nvenc/wide=2"],
            ["--ultra-parallel", "--measure-capacity", "--trial", "pci-" + "a" * 64 + "/hevc_nvenc/wide=120", "--trial", "pci-" + "a" * 64 + "/hevc_nvenc/portrait=9"],
            ["--ultra-parallel", "--nonsense"],
            ["--measure-capacity"],
            ["--review-capacity"],
            ["--approve-capacity", "a" * 64],
            ["--process", "D:\\Recordings\\Clips-20260105"],
            ["--capacity-profile", "default"],
            ["--trial", "pci-" + "a" * 64 + "/hevc_nvenc/wide=1"],
        ],
    )
    def test_malformed_or_incompatible_new_mode_is_code_two_before_probe(
        self, monkeypatch, argv, capsys
    ):
        calls = use_inventory(monkeypatch, nvidia_inventory())
        assert daily_cleanup.main(argv) == EXIT_BAD_INPUT
        assert calls == []
        captured = capsys.readouterr()
        assert (captured.out + captured.err).strip()
        assert not (Path(os.environ["CLEANUP_CAPACITY_ROOT"])).exists()

    def test_inventory_refuses_existing_day_folder_without_touching_it(
        self, monkeypatch, tmp_path, capsys
    ):
        day = tmp_path / "Clips-20260105"
        day.mkdir()
        clip = day / "Alif_260105_231500.mp4"
        clip.write_bytes(b"keep")
        calls = use_inventory(monkeypatch, nvidia_inventory())

        assert daily_cleanup.main(["--ultra-parallel", str(day)]) == EXIT_BAD_INPUT
        assert calls == []
        assert clip.read_bytes() == b"keep"
        assert sorted(p.name for p in day.iterdir()) == ["Alif_260105_231500.mp4"]
        capsys.readouterr()

    def test_help_works_without_probing_or_writing(
        self, monkeypatch, capsys, no_side_effects
    ):
        log_path, tmp_path = no_side_effects
        calls = use_discovery_failure(monkeypatch, AssertionError("must not probe"))

        with pytest.raises(SystemExit) as stopped:
            daily_cleanup.main(["--help"])
        assert stopped.value.code == 0
        legacy_help = capsys.readouterr().out
        assert "--ultra-parallel" in legacy_help
        assert "--measure-capacity" in legacy_help

        assert daily_cleanup.main(["--ultra-parallel", "--help"]) == EXIT_COMPLETE
        ultra_help = capsys.readouterr().out
        assert "--ultra-parallel" in ultra_help
        assert "--process" in ultra_help
        assert "--process --merge-leftovers DAY_FOLDER" in ultra_help
        assert "daily_cleanup.py --ultra-parallel" in ultra_help
        assert calls == []
        assert not log_path.exists()
        assert not (tmp_path / "capacity-profile").exists()

    def test_process_without_approval_does_not_touch_day_or_probe(
        self, monkeypatch, tmp_path, capsys
    ):
        day = tmp_path / "Clips-20260105"
        day.mkdir()
        calls = use_inventory(monkeypatch, nvidia_inventory())

        assert (
            daily_cleanup.main(["--ultra-parallel", "--process", str(day)])
            == EXIT_STOPPED
        )
        out = capsys.readouterr().out
        assert "capacity" in out.lower()
        assert "no day folder was checked" in out.lower()
        assert "no cleanup started" in out.lower()
        assert calls == []
        assert list(day.iterdir()) == []

    def test_measure_and_trial_parser_accepts_valid_shape(self):
        key = "pci-" + "a" * 64 + "/hevc_nvenc/wide=2"
        request = up.parse_ultra_command(
            ["--ultra-parallel", "--measure-capacity", "--capacity-profile", "work-1", "--trial", key]
        )
        assert request.action == "measure"
        assert request.profile == "work-1"
        assert request.trials == (("pci-" + "a" * 64 + "/hevc_nvenc/wide", 2),)

    def test_process_accepts_merge_leftovers_switch(self):
        request = up.parse_ultra_command(
            [
                "--ultra-parallel",
                "--process",
                "--merge-leftovers",
                "D:\\Videos\\Clips-20260105",
            ]
        )
        assert request.action == "process"
        assert request.day_folder == "D:\\Videos\\Clips-20260105"
        assert request.merge_leftovers is True

    def test_merge_leftovers_is_accepted_only_with_process(self):
        with pytest.raises(up.UltraCommandError, match="only with --process"):
            up.parse_ultra_command(
                [
                    "--ultra-parallel",
                    "--merge-leftovers",
                    "D:\\Videos\\Clips-20260105",
                ]
            )
        with pytest.raises(up.UltraCommandError, match="only with --process"):
            up.parse_ultra_command(
                ["--ultra-parallel", "--measure-capacity", "--merge-leftovers"]
            )
        with pytest.raises(up.UltraCommandError, match="was repeated"):
            up.parse_ultra_command(
                [
                    "--ultra-parallel",
                    "--process",
                    "--merge-leftovers",
                    "--merge-leftovers",
                    "D:\\Videos\\Clips-20260105",
                ]
            )
