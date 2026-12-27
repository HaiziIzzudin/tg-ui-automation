"""Ticket 18-08 checks for the hardware-only guide and live verification record."""

import json
from pathlib import Path

import pytest

import daily_cleanup

ROOT = Path(__file__).resolve().parent.parent
RECORD = ROOT / "docs" / "verification" / "18-cleanup-hardware-encoding-live.json"
RECORD_MD = ROOT / "docs" / "verification" / "18-cleanup-hardware-encoding-live.md"


def _windows_help():
    if not hasattr(daily_cleanup, "build_parser"):
        pytest.skip("Windows-only command help")
    parser = daily_cleanup.build_parser()
    return parser.format_help()


def test_windows_help_names_hardware_only_details():
    text = _windows_help()
    for phrase in (
        "--hardware-only",
        "--check",
        "--check-cleanup",
        "hevc_nvenc",
        "h264_nvenc",
        "hevc_amf",
        "h264_amf",
        "hevc_qsv",
        "h264_qsv",
        "libx264",
        "libx265",
        "code 2",
        "NVENC",
        "AMF",
        "QSV",
        "Software/virtual display adapters",
        "integrated (iGPU)",
        "One exact Clip group uses one proved device",
        "never mixes targets",
        "decode, filters, audio, copy",
        "Remove --hardware-only",
        "no environment default",
        "automatic cleanup never adds",
        "code 1",
        "Intel QSV hardware and identical-model physical GPU",
    ):
        assert phrase in text, phrase


def test_operator_guide_documents_hardware_only_cleanup():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    start = readme.index("### Step 3A - Use hardware-only cleanup")
    end = readme.index("### Step 4 - Satisfy the Processing Gate", start)
    section = readme[start:end]
    for phrase in (
        "--hardware-only",
        "--check-cleanup",
        "--check",
        "--encoder NAME",
        "hevc_nvenc",
        "h264_nvenc",
        "hevc_amf",
        "h264_amf",
        "hevc_qsv",
        "h264_qsv",
        "exit code `2`",
        "exit code `1`",
        "virtual/software display adapters",
        "integrated (iGPU",
        "never mixes targets",
        "Independent groups may run at the same time on different proved devices",
        "decoding, filters",
        "audio encoding",
        "joining copies",
        "every Original kept",
        "already completed group is never rebuilt",
        "Remove the flag to return to the usual cleanup behavior",
        "no environment default",
        "automatic cleanup never adds it",
        "Intel QSV hardware and pairs of identical-model physical GPUs",
        "18-cleanup-hardware-encoding-live.md",
    ):
        assert phrase in section, phrase


def test_live_verification_record_proves_two_real_adapters_overlapping():
    assert RECORD.is_file()
    assert RECORD_MD.is_file()
    record = json.loads(RECORD.read_text(encoding="utf-8"))
    machine = record["machine"]
    assert "\n".join(machine["ffmpeg_version"]).startswith("ffmpeg version")
    identities = {
        target["adapter"]["identity"] for target in record["proved_targets"]
    }
    assert len(identities) == 2
    adapters = " ".join(
        target["adapter"]["description"] for target in record["proved_targets"]
    )
    assert "NVIDIA" in adapters and "AMD" in adapters
    for key, expected_overlaps in (
        ("ordinary_two_adapter", True),
        ("nested_two_adapter", True),
    ):
        run = record["live_runs"][key]
        assert run["exit_code"] == 0
        assert run["encode_count"] > 0
        assert all(len(targets) == 1 for targets in run["group_targets"].values())
        adapter_ids = {e["adapter_identity"] for e in run["encodes"]}
        assert len(adapter_ids) == 2
        assert bool(run["cross_adapter_overlaps"]) is expected_overlaps
        assert all(
            o["overlap_seconds"] > 0
            and o["adapter_a"] != o["adapter_b"]
            for o in run["cross_adapter_overlaps"]
        )
        assert all(
            not str(codec).startswith("libx")
            for codec in run["observed_ffmpeg_video_codecs"]
        )
        assert run["staged_paths_observed"]
        assert run["final_names_observed"]
    nested = record["live_runs"]["nested_two_adapter"]
    assert all(
        "from 21 Clips" in line for line in nested["note_excerpt"] if line.startswith("MERGED")
    )


def test_live_verification_record_proves_copy_only_rerun_and_test_recycler():
    record = json.loads(RECORD.read_text(encoding="utf-8"))
    copy_only = record["live_runs"]["copy_only"]
    assert copy_only["exit_code"] == 0
    assert copy_only["encode_count"] == 0
    assert any(line.startswith("FIXED") for line in copy_only["note_excerpt"])
    ordinary = record["live_runs"]["ordinary_no_option"]
    assert ordinary["exit_code"] == 0
    assert any(line.startswith("MERGED") for line in ordinary["note_excerpt"])
    reruns = record["live_runs"]["reruns_completed"]
    assert reruns["ordinary_day_hardware_only"]["exit_code"] == 0
    assert reruns["ordinary_day_hardware_only"]["encode_count"] == 0
    assert reruns["ordinary_day_hardware_only"]["snapshot_unchanged"] is True
    recycler = record["live_runs"]["test_recycler_substitute"]
    assert recycler["exit_code"] == 0
    assert recycler["encode_count"] == 4
    assert len([x for x in recycler["recycle_calls"] if x.endswith(".mp4")]) == 4
    assert any(b["kind"] == "folder" for b in recycler["bin_entries"])
    assert all("Originals" not in name for name in recycler["remaining_files"])
    assert any("unverified" in gap.lower() or "Intel QSV" in gap for gap in record["unverified_combinations"])
