"""Reproducible verification for ticket 19-12: live GPU overlap and operator flow.

Run with the project's Windows Python:

    .\\.venv\\Scripts\\python.exe tools\\verify_19_gpu_and_flow.py \\
        --json docs\\verification\\19-live-gpu-and-operator-guide.json

The script always runs deterministic public-command validation first.  When
real hardware and FFmpeg are available it then runs, on disposable generated
media and disposable enrolled roots only:

* a two-session same-target capacity measurement on one physical adapter;
* the same flow edited, reviewed, approved and processed end to end;
* a jointly measured two-adapter capacity measurement, review, approval and
  end-to-end processing.

Findings are reported separately as passed, failed or unverified.  Missing
hardware is reported as unverified, never as passed.  Production capacity
profiles, logs, Day Folders and recordings are never touched.  Scratch media
and profiles stay under the temp folder; disposable enrolled roots use
``--root-base`` (default ``C:\\ProgramData``) because this machine publishes
the user profile through a Windows share.  Both are removed at the end unless
``--keep`` is given.  Recycle-bin entries created from disposable Originals
are outside the script's removal scope.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import capacity_profile as cp  # noqa: E402
from core import recording_exclusion  # noqa: E402

TEMP_ROOT = Path(
    os.environ.get("TEMP", r"C:\Users\user\AppData\Local\Temp")
) / "opencode"
CREATED_ROOTS = []

DAY_SUFFIX = "Clips-20260105"
DAY = "2026-01-05"
FIXTURE_PICTURES = 900  # capacity measurement protocol fixture (30 s)
ENCODERS = (
    "hevc_nvenc",
    "h264_nvenc",
    "hevc_amf",
    "h264_amf",
    "hevc_qsv",
    "h264_qsv",
)
TARGET_LINE = re.compile(
    r"^\s+(pci-[0-9a-f]{64}/(?:" + "|".join(ENCODERS) + r")/(?:wide|portrait|square))\s+\["
)
POLICY_LINE = re.compile(r"^Policy file:\s*(.+)$", re.M)
EVIDENCE_LINE = re.compile(r"^Evidence file:\s*(.+)$", re.M)
REVIEW_ID_LINE = re.compile(r"^Review ID:\s*([0-9a-f]{64})$", re.M)
POLICY_PATH_LINE = re.compile(r"Capacity profile:\s*(\S+)\s*$", re.M)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def run_command(args, *, env=None, cwd=ROOT, timeout=120.0):
    started = time.monotonic()
    completed = subprocess.run(
        [str(item) for item in args],
        cwd=str(cwd),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    return {
        "command": [str(item) for item in args],
        "exit_code": int(completed.returncode),
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "stdout": completed.stdout,
        "stderr": completed.stderr,
    }


def compact_command_result(result: dict, keep_lines: int = 40) -> dict:
    lines = result["stdout"].splitlines()
    return {
        "command": result["command"],
        "exit_code": result["exit_code"],
        "elapsed_seconds": result["elapsed_seconds"],
        "stdout_tail": "\n".join(lines[-keep_lines:]),
        "stderr_tail": "\n".join(result["stderr"].splitlines()[-keep_lines:]),
    }


def ffmpeg_info(ffmpeg: str) -> dict:
    if not ffmpeg or not os.path.isfile(ffmpeg):
        return {"path": ffmpeg or "", "version": [], "available": False}
    try:
        result = run_command([ffmpeg, "-version"], timeout=30)
    except Exception as error:
        return {
            "path": ffmpeg,
            "version": [],
            "available": False,
            "error": str(error),
        }
    lines = [line.strip() for line in result["stdout"].splitlines() if line.strip()]
    return {
        "path": ffmpeg,
        "version": lines[:3],
        "available": result["exit_code"] == 0 and bool(lines),
    }


def _python_env(scratch: Path) -> dict:
    env = dict(os.environ)
    env["CLEANUP_CAPACITY_ROOT"] = str(scratch / "capacity")
    env["TGUI_RECORDING_EXCLUSION_ROOT"] = str(scratch / "control-store")
    env["CLEANUP_GATE"] = "off"
    env["CLEANUP_GATE_SETTLE_SECONDS"] = "0"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _public(env: dict, *arguments: str, timeout: float = 120.0) -> dict:
    return run_command(
        [sys.executable, str(ROOT / "daily_cleanup.py"), *arguments],
        env=env,
        cwd=ROOT,
        timeout=timeout,
    )


# ---------------------------------------------------------------------------
# Deterministic public-command validation (no hardware, media or profile writes)
# ---------------------------------------------------------------------------

def deterministic_command_validation(scratch: Path, env: dict) -> dict:
    cases = {}

    def check(name, arguments, expected_code, *, expect_text=(), absent_text=()):
        before_local = (scratch / "capacity").exists()
        result = _public(env, *arguments, timeout=60)
        out = result["stdout"] + "\n" + result["stderr"]
        problems = []
        if result["exit_code"] != expected_code:
            problems.append(
                f"expected exit {expected_code}, got {result['exit_code']}"
            )
        for text in expect_text:
            if text not in out:
                problems.append(f"missing text: {text}")
        for text in absent_text:
            if text in out:
                problems.append(f"unexpected text: {text}")
        if not before_local and (scratch / "local").exists():
            problems.append("non-processing command created local profile data")
        cases[name] = {
            "status": "passed" if not problems else "failed",
            "problems": problems,
            "result": compact_command_result(result, keep_lines=18),
        }

    check(
        "help_examples_before_probe",
        ["--ultra-parallel", "--help"],
        0,
        expect_text=(
            "Examples:",
            "daily_cleanup.py --ultra-parallel",
            "daily_cleanup.py --ultra-parallel --measure-capacity",
            "daily_cleanup.py --ultra-parallel --review-capacity",
            "daily_cleanup.py --ultra-parallel --approve-capacity REVIEW_ID",
            "daily_cleanup.py --ultra-parallel --process DAY_FOLDER",
            "daily_cleanup.py --ultra-parallel --process --merge-leftovers DAY_FOLDER",
        ),
        absent_text=("Physical adapters identified",),
    )
    check(
        "incompatible_hardware_only",
        ["--ultra-parallel", "--hardware-only"],
        2,
        expect_text=("cannot be combined",),
    )
    check(
        "incompatible_check_alias",
        ["--ultra-parallel", "--check-cleanup"],
        2,
        expect_text=("cannot be combined",),
    )
    check(
        "merge_leftovers_requires_process",
        ["--ultra-parallel", "--merge-leftovers"],
        2,
        expect_text=("only with --process",),
    )
    check(
        "new_mode_flag_requires_ultra",
        ["--measure-capacity"],
        2,
        expect_text=("require --ultra-parallel",),
    )
    check(
        "actions_are_mutually_exclusive",
        ["--ultra-parallel", "--measure-capacity", "--review-capacity"],
        2,
        expect_text=("mutually exclusive",),
    )
    check(
        "day_folder_refused_for_review",
        ["--ultra-parallel", "--review-capacity", "D:\\Recordings\\Clips-20260105"],
        2,
        expect_text=("A Day Folder is not accepted",),
    )
    check(
        "process_requires_day_folder",
        ["--ultra-parallel", "--process"],
        2,
        expect_text=("requires exactly one Day Folder",),
    )
    check(
        "malformed_profile_name",
        ["--ultra-parallel", "--capacity-profile", "Bad Name"],
        2,
        expect_text=("Malformed capacity profile name",),
    )
    check(
        "malformed_trial_count",
        [
            "--ultra-parallel",
            "--measure-capacity",
            "--trial",
            "pci-" + "a" * 64 + "/hevc_nvenc/wide=0",
        ],
        2,
        expect_text=("Malformed --trial count",),
    )
    check(
        "malformed_review_id",
        ["--ultra-parallel", "--approve-capacity", "not-a-review-id"],
        2,
        expect_text=("Malformed review ID",),
    )
    check(
        "missing_profile_review_is_hold",
        ["--ultra-parallel", "--review-capacity", "--capacity-profile", "missing"],
        1,
        expect_text=("no capacity profile yet",),
    )
    check(
        "missing_profile_approval_is_hold",
        [
            "--ultra-parallel",
            "--approve-capacity",
            "0" * 64,
            "--capacity-profile",
            "missing",
        ],
        1,
        expect_text=("no capacity profile yet", "measure-capacity"),
    )
    check(
        "process_without_approval_refuses_before_day",
        ["--ultra-parallel", "--process", str(scratch / "no-such-day")],
        1,
        expect_text=("capacity identification did not pass", "No Day Folder was checked"),
    )
    passed = all(item["status"] == "passed" for item in cases.values())
    return {
        "status": "passed" if passed else "failed",
        "cases": cases,
    }


# ---------------------------------------------------------------------------
# Inventory parsing
# ---------------------------------------------------------------------------

def inventory_report(env: dict) -> dict:
    result = _public(env, "--ultra-parallel", timeout=180)
    controllers = []
    try:
        import psutil  # noqa: F401
    except Exception:
        pass
    targets = []
    for line in result["stdout"].splitlines():
        match = TARGET_LINE.match(line)
        if match:
            targets.append(match.group(1))
    by_adapter = {}
    for key in targets:
        adapter, encoder, box = key.split("/")
        by_adapter.setdefault(adapter, []).append((encoder, box, key))
    return {
        "exit_code": result["exit_code"],
        "elapsed_seconds": result["elapsed_seconds"],
        "command": result["command"],
        "stdout": result["stdout"],
        "stderr": result["stderr"],
        "targets": targets,
        "by_adapter": by_adapter,
    }


def preferred_wide_target(entries) -> str:
    for encoder in ("hevc_nvenc", "hevc_amf", "hevc_qsv", "h264_nvenc", "h264_amf", "h264_qsv"):
        for item_encoder, box, key in entries:
            if box == "wide" and item_encoder == encoder:
                return key
    return ""


# ---------------------------------------------------------------------------
# Measurement evidence checks (real overlapping picture progress, binding)
# ---------------------------------------------------------------------------

def _progress_summary(workers):
    rows = []
    starts = []
    ends = []
    samples_by_worker = []
    for worker in workers:
        samples = sorted(
            (int(ms), int(frames))
            for ms, frames in (worker.get("progress_samples") or [])
        )
        samples_by_worker.append(samples)
        positive = [ms for ms, frames in samples if frames > 0]
        rows.append(
            {
                "pid": worker.get("pid"),
                "selector": worker.get("selector"),
                "binding_passed": bool(worker.get("binding_passed")),
                "outcome": worker.get("outcome"),
                "first_positive_ms": min(positive) if positive else None,
                "last_sample_ms": samples[-1][0] if samples else None,
                "window_pictures": worker.get("window_pictures"),
                "decoded_pictures": worker.get("decoded_pictures"),
                "decode_passed": worker.get("decode_passed"),
                "sound_proof_passed": worker.get("sound_proof_passed"),
                "finish_ms": worker.get("finish_ms"),
            }
        )
        if positive:
            starts.append(min(positive))
        ends.append(samples[-1][0] if samples else 0)
    common_start = max(starts) if starts else 0
    common_end = min(ends) if ends else 0
    span = max(0, common_end - common_start)
    for index, samples in enumerate(samples_by_worker):
        counted = 0
        for previous, current in zip(samples, samples[1:]):
            if previous[0] < common_start:
                continue
            if current[0] > common_end:
                break
            if current[1] > previous[1]:
                counted += 1
        rows[index]["positive_intervals_in_common_window"] = counted
    return {
        "common_progress_start_ms": common_start,
        "common_progress_end_ms": common_end,
        "common_picture_progress_ms": span,
        "workers": rows,
    }


def _figure_expected_vector(evidence: dict) -> dict:
    return {
        str(key): int(value)
        for key, value in (evidence.get("recommendation") or {}).get("vector", {}).items()
    }


def _check_measurement_evidence(evidence: dict, expected_vector: dict) -> dict:
    checks = {}
    targets = evidence.get("targets", {})
    checks["positive_binding_rows"] = all(
        entry.get("readiness") == "ready" and bool(entry.get("selector"))
        for entry in targets.values()
    )
    matching = []
    for trial in evidence.get("trials", []):
        vector = {
            str(key): int(value)
            for key, value in (trial.get("vector") or {}).items()
            if int(value) > 0
        }
        if vector == expected_vector and trial.get("verdict") == "passed":
            matching.append(trial)
    checks["passed_trial_for_expected_vector"] = bool(matching)
    repeat_summaries = []
    overlapping = True
    independent_outputs = True
    if matching:
        trial = matching[0]
        for repeat in trial.get("repeats", []):
            summary = _progress_summary(repeat.get("workers", []))
            repeat_summaries.append(
                {
                    "window_start_ms": repeat.get("window_start_ms"),
                    "window_ms": repeat.get("window_ms"),
                    "worker_count": len(summary["workers"]),
                    **summary,
                }
            )
            if len(summary["workers"]) != sum(expected_vector.values()):
                overlapping = False
            if summary["common_picture_progress_ms"] < 5000:
                overlapping = False
            for worker in summary["workers"]:
                if not worker["binding_passed"]:
                    overlapping = False
                if worker.get("outcome") != "completed":
                    overlapping = False
                if worker.get("positive_intervals_in_common_window", 0) < 4:
                    overlapping = False
                if worker.get("decoded_pictures") != FIXTURE_PICTURES:
                    independent_outputs = False
                if worker.get("decode_passed") is not True:
                    independent_outputs = False
                if worker.get("sound_proof_passed") is not True:
                    independent_outputs = False
    else:
        overlapping = False
        independent_outputs = False
    checks["explicit_binding_all_workers"] = checks["positive_binding_rows"] and bool(matching) and all(
        worker["binding_passed"]
        for repeat in repeat_summaries
        for worker in repeat["workers"]
    )
    checks["genuine_overlapping_picture_progress"] = bool(overlapping)
    checks["independent_full_output_proofs"] = bool(independent_outputs)
    adapter_keys = {
        str(entry.get("adapter_key")) for entry in targets.values()
    }
    checks["distinct_physical_adapters_covered"] = sorted(adapter_keys)
    checks["target_encoders"] = sorted(
        {str(entry.get("encoder")) for entry in targets.values()}
    )
    checks["repeat_summaries"] = repeat_summaries
    checks["passed"] = all(
        checks[key] is True
        for key in (
            "positive_binding_rows",
            "passed_trial_for_expected_vector",
            "explicit_binding_all_workers",
            "genuine_overlapping_picture_progress",
            "independent_full_output_proofs",
        )
    )
    return checks


def _evidence_path_for(policy_path: str, policy: dict) -> str:
    directory = os.path.dirname(policy_path)
    evidence_file = os.path.join(
        directory, f"evidence-{policy['measurement_id']}.json"
    )
    return evidence_file


def _load_json(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


# ---------------------------------------------------------------------------
# Generated disposable media and independent output proofs
# ---------------------------------------------------------------------------

def generate_clips(ffmpeg: str, day_folder: Path) -> dict:
    """Create Ava (long, 3 ordered colour/sound clips), Ben (short), Cara copy."""
    specs = [
        ("Ava", "Ava_20260105_100000.mp4", 40, 960, 540, "0xE02020", 440),
        ("Ava", "Ava_20260105_100100.mp4", 40, 960, 540, "0x20C020", 660),
        ("Ava", "Ava_20260105_100200.mp4", 40, 960, 540, "0x2020E0", 880),
        ("Ben", "Ben_20260105_100500.mp4", 2, 960, 540, "0xE0C020", 520),
        ("Cara", "Cara_20260105_100600.mp4", 3, 1280, 720, "0xE0E0E0", 600),
    ]
    generated = []
    for person, name, seconds, width, height, colour, frequency in specs:
        person_dir = day_folder / person
        person_dir.mkdir(parents=True, exist_ok=True)
        output = person_dir / name
        command = [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c={colour}:size={width}x{height}:rate=30:duration={seconds}",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={frequency}:sample_rate=48000:duration={seconds}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "23",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "64k",
            str(output),
        ]
        completed = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        if completed.returncode != 0:
            raise RuntimeError(
                f"Could not generate disposable Clip {name}: {completed.stderr}"
            )
        generated.append(
            {
                "person": person,
                "name": name,
                "seconds": seconds,
                "pictures": seconds * 30,
                "width": width,
                "height": height,
                "colour": colour,
                "frequency": frequency,
            }
        )
    return {"clips": generated}


def _ffprobe_path(ffmpeg: str) -> str:
    folder = os.path.dirname(os.path.abspath(ffmpeg))
    for name in ("ffprobe.exe", "ffprobe"):
        candidate = os.path.join(folder, name)
        if os.path.isfile(candidate):
            return candidate
    return shutil.which("ffprobe") or "ffprobe"


def _decode_picture_count(ffmpeg: str, path: str) -> dict:
    command = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-v",
        "error",
        "-nostats",
        "-i",
        path,
        "-map",
        "0:v:0",
        "-progress",
        "pipe:1",
        "-f",
        "null",
        "-",
    ]
    result = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    frames = [
        int(match.group(1))
        for match in re.finditer(r"(?m)^frame=(\d+)$", result.stdout)
    ]
    return {
        "exit_code": result.returncode,
        "decoded_pictures": frames[-1] if frames else None,
        "stderr": result.stderr.strip()[:400],
    }


def _sound_proof(ffmpeg: str, path: str) -> dict:
    command = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-v",
        "info",
        "-nostats",
        "-i",
        path,
        "-map",
        "0:a:0",
        "-vn",
        "-af",
        "volumedetect",
        "-f",
        "null",
        "-",
    ]
    result = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    match = re.search(r"max_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", result.stderr)
    max_volume = float(match.group(1)) if match else None
    return {
        "exit_code": result.returncode,
        "max_volume_db": max_volume,
        "non_silent": bool(max_volume is not None and max_volume > -91.0),
    }


def _sample_pixel(ffmpeg: str, path: str, moment: float) -> list:
    command = [
        ffmpeg,
        "-v",
        "error",
        "-ss",
        str(moment),
        "-i",
        path,
        "-frames:v",
        "1",
        "-vf",
        "crop=1:1:640:360,format=rgb24",
        "-f",
        "rawvideo",
        "-",
    ]
    result = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=60,
    )
    if result.returncode != 0 or len(result.stdout) < 3:
        return []
    return list(result.stdout[:3])


def _colour_name(pixel) -> str:
    if len(pixel) < 3:
        return "unknown"
    red, green, blue = pixel[0], pixel[1], pixel[2]
    if min(red, green, blue) > 120 and max(red, green, blue) - min(red, green, blue) < 45:
        return "white"
    if red > 120 and green > 100 and blue < 100:
        return "yellow"
    if red > green + 60 and red > blue + 60:
        return "red"
    if green > red + 40 and green > blue + 40:
        return "green"
    if blue > red + 60 and blue > green + 60:
        return "blue"
    return "other"


def verify_final_outputs(ffmpeg: str, day_folder: Path) -> dict:
    ffprobe = _ffprobe_path(ffmpeg)
    expected = {
        "Ava_20260105_100000.mp4": {
            "video_codec": "hevc",
            "pictures": 3600,
            "seconds": 120.0,
            "order_samples": [(20, "red"), (60, "green"), (100, "blue")],
        },
        "Ben_20260105_100500.mp4": {
            "video_codec": "hevc",
            "pictures": 60,
            "seconds": 2.0,
            "order_samples": [(1, "yellow")],
        },
        "Cara_20260105_100600.mp4": {
            "video_codec": "h264",
            "pictures": 90,
            "seconds": 3.0,
            "order_samples": [(1.5, "white")],
        },
    }
    files = {}
    problems = []
    for name, spec in expected.items():
        path = day_folder / name
        entry = {"path_name": name, "present": path.is_file()}
        if not path.is_file():
            problems.append(f"missing final file {name}")
            files[name] = entry
            continue
        probe_cmd = [
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,codec_name,width,height,sample_rate,channels:format=duration",
            "-of",
            "json",
            str(path),
        ]
        probed = subprocess.run(
            probe_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        streams = []
        duration = None
        if probed.returncode == 0:
            try:
                payload = json.loads(probed.stdout)
                streams = payload.get("streams", [])
                duration = float(payload.get("format", {}).get("duration"))
            except Exception as error:
                problems.append(f"{name}: ffprobe parse failed ({error})")
        else:
            problems.append(f"{name}: ffprobe failed")
        video = next((item for item in streams if item.get("codec_type") == "video"), {})
        audio = next((item for item in streams if item.get("codec_type") == "audio"), {})
        decode = _decode_picture_count(ffmpeg, str(path))
        sound = _sound_proof(ffmpeg, str(path))
        pixels = []
        for moment, expected_colour in spec["order_samples"]:
            rgb = _sample_pixel(ffmpeg, str(path), moment)
            observed = _colour_name(rgb)
            pixels.append(
                {
                    "at_seconds": moment,
                    "rgb": rgb,
                    "observed": observed,
                    "expected": expected_colour,
                    "matches": observed == expected_colour,
                }
            )
        entry.update(
            {
                "video_codec": video.get("codec_name"),
                "width": video.get("width"),
                "height": video.get("height"),
                "audio_codec": audio.get("codec_name"),
                "sample_rate": audio.get("sample_rate"),
                "channels": audio.get("channels"),
                "duration_seconds": duration,
                "decoded_pictures": decode.get("decoded_pictures"),
                "decode_exit_code": decode.get("exit_code"),
                "sound": sound,
                "order_samples": pixels,
            }
        )
        if entry["video_codec"] != spec["video_codec"]:
            problems.append(f"{name}: video codec {entry['video_codec']} != {spec['video_codec']}")
        if (entry["width"], entry["height"]) != (1280, 720):
            problems.append(f"{name}: Day Box {entry['width']}x{entry['height']} != 1280x720")
        if entry["audio_codec"] != "aac" or int(entry["sample_rate"] or 0) != 48000 or int(entry["channels"] or 0) != 2:
            problems.append(f"{name}: sound layout is not aac 48000 stereo")
        if decode.get("exit_code") != 0 or decode.get("decoded_pictures") != spec["pictures"]:
            problems.append(
                f"{name}: decoded pictures {decode.get('decoded_pictures')} != {spec['pictures']}"
            )
        if not sound.get("non_silent"):
            problems.append(f"{name}: sound was silent or undecodable")
        if duration is None or abs(duration - spec["seconds"]) > 0.75:
            problems.append(f"{name}: duration {duration} != {spec['seconds']}")
        for sample in pixels:
            if not sample["matches"]:
                problems.append(
                    f"{name}: source order sample at {sample['at_seconds']}s was {sample['observed']}, expected {sample['expected']}"
                )
        files[name] = entry
    return {
        "status": "passed" if not problems else "failed",
        "problems": problems,
        "files": files,
    }


# ---------------------------------------------------------------------------
# Disposable enrolled live run with external process/publication monitoring
# ---------------------------------------------------------------------------

def _parse_encoders_from_cmdline(cmdline):
    for index, token in enumerate(cmdline):
        if token == "-c:v" and index + 1 < len(cmdline):
            return cmdline[index + 1]
    return None


_LOG_START = re.compile(
    r"\[INFO\] (?P<person>.+?): hardware encode started on .*? via .*? "
    r"\((?P<encoder>[a-z0-9_]+), .*? for (?P<path>.+?) at (?P<mono>[0-9.]+)\.$"
)
_LOG_END = re.compile(
    r"\[INFO\] (?P<person>.+?): hardware encode ended on .*? via .*? "
    r"\((?P<encoder>[a-z0-9_]+), .*?\) for (?P<path>.+?) at (?P<mono>[0-9.]+) "
    r"\(status (?P<status>-?\d+), (?P<duration>[0-9.]+)s\)\.$"
)


def _clip_basename(path: str) -> str:
    base = os.path.basename(str(path))
    match = re.search(r"([A-Za-z0-9' ]+_\d{8}_\d{6}\.mp4)$", base)
    return match.group(1) if match else base


def _parse_logged_encode_intervals(
    stdout: str, parent_started_monotonic: float
) -> list:
    """Read exact encode start/end monotonic times from the public log lines."""
    pending = {}
    logged = []
    for line in stdout.splitlines():
        started = _LOG_START.search(line)
        if started:
            key = (
                started.group("person"),
                started.group("encoder"),
                _clip_basename(started.group("path")),
            )
            pending.setdefault(key, []).append(float(started.group("mono")))
            continue
        ended = _LOG_END.search(line)
        if ended:
            key = (
                ended.group("person"),
                ended.group("encoder"),
                _clip_basename(ended.group("path")),
            )
            if not pending.get(key):
                continue
            start_mono = pending[key].pop(0)
            end_mono = float(ended.group("mono"))
            logged.append(
                {
                    "pid": None,
                    "person": ended.group("person"),
                    "encoder": ended.group("encoder"),
                    "source_basename": key[2],
                    "start_seconds": round(start_mono - parent_started_monotonic, 3),
                    "end_seconds": round(end_mono - parent_started_monotonic, 3),
                    "status": int(ended.group("status")),
                    "reported_duration_seconds": float(ended.group("duration")),
                    "source": "application encode log",
                }
            )
    return sorted(logged, key=lambda item: item["start_seconds"])


def run_live_process(
    ffmpeg: str,
    env: dict,
    profile: str,
    day_folder: Path,
    day_base: Path,
    evidence_targets: dict,
    limits: dict,
) -> dict:
    try:
        import psutil
    except Exception as error:
        return {
            "status": "unverified",
            "reason": f"process monitoring needs psutil ({error})",
            "command": [sys.executable, str(ROOT / "daily_cleanup.py"), "--ultra-parallel", "--process", "--capacity-profile", profile, str(day_folder)],
        }
    day_string = str(day_folder)
    command = [
        sys.executable,
        str(ROOT / "daily_cleanup.py"),
        "--ultra-parallel",
        "--process",
        "--capacity-profile",
        profile,
        day_string,
    ]
    active = {}
    intervals = []
    final_seen = {}
    scratch_files_seen = set()
    scratch_dirs_seen = set()
    note_lines_seen = {}
    note_path = day_folder / "cleanup-day.txt"
    started = time.monotonic()
    # Drain output to files while monitoring.  The public command mirrors its
    # rotating cleanup log to stdout, so an unread pipe could fill and block it.
    output_path = day_base / "process-stdout.txt"
    error_path = day_base / "process-stderr.txt"
    output_handle = open(output_path, "w", encoding="utf-8")
    error_handle = open(error_path, "w", encoding="utf-8")
    process = subprocess.Popen(
        command,
        cwd=str(ROOT),
        env=env,
        stdout=output_handle,
        stderr=error_handle,
        text=True,
        encoding="utf-8",
        errors="replace",
    )

    def elapsed():
        return round(time.monotonic() - started, 3)

    while process.poll() is None:
        now = time.monotonic()
        seen = set()
        for item in psutil.process_iter(["pid", "name", "cmdline"]):
            try:
                cmdline = item.info.get("cmdline") or []
                if not cmdline:
                    continue
                if "ffmpeg" not in os.path.basename(str(cmdline[0])).lower():
                    continue
                if not any(day_string.lower() in str(token).lower() for token in cmdline):
                    continue
                encoder = _parse_encoders_from_cmdline(cmdline)
                if encoder not in ENCODERS:
                    continue
                pid = item.pid
                seen.add(pid)
                if pid not in active:
                    source = next(
                        (
                            str(token)
                            for token in cmdline
                            if day_string.lower() in str(token).lower()
                        ),
                        "",
                    )
                    active[pid] = {
                        "pid": pid,
                        "encoder": encoder,
                        "source_basename": os.path.basename(source),
                        "start_seconds": elapsed(),
                    }
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        for pid, info in list(active.items()):
            if pid not in seen:
                info["end_seconds"] = elapsed()
                intervals.append(info)
                active.pop(pid)
        try:
            for name in os.listdir(day_folder):
                path = day_folder / name
                if (
                    path.is_file()
                    and name.endswith(".mp4")
                    and name not in final_seen
                ):
                    final_seen[name] = elapsed()
                if path.is_dir() and name.startswith(".daycleanup-tmp-"):
                    scratch_dirs_seen.add(name)
                    for root, _dirs, files in os.walk(path):
                        for filename in files:
                            scratch_files_seen.add(
                                os.path.relpath(
                                    os.path.join(root, filename), day_folder
                                )
                            )
        except OSError:
            pass
        if note_path.is_file():
            try:
                text = note_path.read_text(encoding="utf-8", errors="replace")
                for line in text.splitlines():
                    if line.startswith(
                        ("FIXED", "MERGED", "RECYCLED", "PROMOTED", "SUMMARY", "COMPLETE")
                    ) and line not in note_lines_seen:
                        note_lines_seen[line] = elapsed()
            except OSError:
                pass
        time.sleep(0.02)
    for pid, info in list(active.items()):
        info["end_seconds"] = elapsed()
        intervals.append(info)
        active.pop(pid)
    try:
        process.wait(timeout=30)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=10)
    output_handle.close()
    error_handle.close()
    stdout = output_path.read_text(encoding="utf-8", errors="replace")
    stderr = error_path.read_text(encoding="utf-8", errors="replace")
    total_elapsed = elapsed()
    monitored_intervals = [dict(item) for item in intervals]
    logged_intervals = _parse_logged_encode_intervals(stdout, started)
    if logged_intervals and monitored_intervals:
        first_log = min(item["start_seconds"] for item in logged_intervals)
        first_mon = min(item["start_seconds"] for item in monitored_intervals)
        if abs(first_log - first_mon) > 0.5:
            shift = first_mon - first_log
            for item in logged_intervals:
                item["start_seconds"] = round(item["start_seconds"] + shift, 3)
                item["end_seconds"] = round(item["end_seconds"] + shift, 3)
    # Exact application log intervals are used for peaks and overlap when
    # present; the external 20ms process monitor remains as corroboration.
    source_intervals = logged_intervals or monitored_intervals
    interval_source = (
        "application encode log" if logged_intervals else "external process monitor"
    )
    # map encoder to adapter using measurement evidence
    encoder_adapter = {}
    for key, meta in evidence_targets.items():
        encoder_adapter[str(meta.get("encoder"))] = str(meta.get("adapter_key"))
    for interval in source_intervals:
        interval["adapter_key"] = encoder_adapter.get(interval["encoder"], "unknown")
    # peaks via sweep
    points = []
    for interval in source_intervals:
        points.append((interval["start_seconds"], 1, interval))
        points.append((interval["end_seconds"], -1, interval))
    points.sort(key=lambda item: (item[0], item[1]))
    current_total = 0
    peak_total = 0
    peak_time = None
    current_by_adapter = {}
    peak_by_adapter = {}
    current_by_encoder = {}
    peak_by_encoder = {}
    for _moment, delta, interval in points:
        current_total += delta
        adapter = interval["adapter_key"]
        encoder = interval["encoder"]
        current_by_adapter[adapter] = current_by_adapter.get(adapter, 0) + delta
        current_by_encoder[encoder] = current_by_encoder.get(encoder, 0) + delta
        if current_total > peak_total:
            peak_total = current_total
            peak_time = _moment
        peak_by_adapter[adapter] = max(
            peak_by_adapter.get(adapter, 0), current_by_adapter[adapter]
        )
        peak_by_encoder[encoder] = max(
            peak_by_encoder.get(encoder, 0), current_by_encoder[encoder]
        )
    overlaps = []
    for index, first in enumerate(source_intervals):
        for second in source_intervals[index + 1 :]:
            low = max(first["start_seconds"], second["start_seconds"])
            high = min(first["end_seconds"], second["end_seconds"])
            if high - low > 0.05:
                overlaps.append(
                    {
                        "first_pid": first["pid"],
                        "second_pid": second["pid"],
                        "first_encoder": first["encoder"],
                        "second_encoder": second["encoder"],
                        "first_adapter": first["adapter_key"],
                        "second_adapter": second["adapter_key"],
                        "overlap_seconds": round(high - low, 3),
                        "same_target": first["encoder"] == second["encoder"],
                        "cross_adapter": first["adapter_key"] != second["adapter_key"],
                    }
                )
    same_target_overlaps = [
        item for item in overlaps if item["same_target"]
    ]
    cross_adapter_overlaps = [
        item for item in overlaps if item["cross_adapter"]
    ]
    outputs = verify_final_outputs(ffmpeg, day_folder)
    remaining = sorted(os.listdir(day_folder))
    remaining_scratch = [
        name for name in remaining if name.startswith(".daycleanup-tmp-")
    ]
    remaining_person_dirs = [
        name
        for name in remaining
        if (day_folder / name).is_dir()
    ]
    note_text = ""
    if note_path.is_file():
        note_text = note_path.read_text(encoding="utf-8", errors="replace")
    # early publication: Ben final name appears before Ava's last encode ends
    ava_intervals = [
        item
        for item in source_intervals
        if item["source_basename"].startswith("Ava_")
    ]
    ben_final_time = final_seen.get("Ben_20260105_100500.mp4")
    ava_last_encode_end = max(
        (item["end_seconds"] for item in ava_intervals), default=None
    )
    ava_final_time = final_seen.get("Ava_20260105_100000.mp4")
    short_before_long_final = bool(
        ben_final_time is not None
        and ava_final_time is not None
        and ben_final_time < ava_final_time
    )
    short_before_long_last_encode = bool(
        ben_final_time is not None
        and ava_last_encode_end is not None
        and ben_final_time < ava_last_encode_end
    )
    early_publication = short_before_long_final
    limits_ok = True
    problems = []
    if process.returncode != 0:
        problems.append(f"process exit code {process.returncode}")
    if peak_total > int(limits.get("total_slots", 0)):
        limits_ok = False
        problems.append(
            f"peak video encodes {peak_total} exceeded total limit {limits.get('total_slots')}"
        )
    for encoder, peak in peak_by_encoder.items():
        target_key = next(
            (
                key
                for key, meta in evidence_targets.items()
                if str(meta.get("encoder")) == encoder
            ),
            None,
        )
        allowed = int(limits.get("target_slots", {}).get(target_key, 0))
        if allowed and peak > allowed:
            limits_ok = False
            problems.append(
                f"peak on {encoder} ({peak}) exceeded target limit {allowed}"
            )
    for adapter, peak in peak_by_adapter.items():
        allowed = int(limits.get("adapter_slots", {}).get(adapter, 0))
        if allowed and peak > allowed:
            limits_ok = False
            problems.append(
                f"peak on adapter {adapter} ({peak}) exceeded adapter limit {allowed}"
            )
    if outputs["status"] != "passed":
        problems.extend(outputs["problems"])
    if not early_publication:
        problems.append(
            "short group did not publish its final name before the long group finished"
        )
    if not scratch_dirs_seen:
        problems.append("no owned staging scratch was observed")
    if remaining_scratch:
        problems.append("staging scratch remained after the run")
    if remaining_person_dirs:
        problems.append(
            "Original Person Folders remained after a complete run: "
            + ", ".join(remaining_person_dirs)
        )
    if "PROMOTED  Ben_20260105_100500.mp4" not in note_text:
        problems.append("Ben promotion was not recorded in the day note")
    if "from 3 Clips, 120.0 seconds" not in note_text:
        problems.append("Ava's 3-Clip join was not recorded in the day note")
    if "complete=yes" not in note_text:
        problems.append("day note did not record a complete summary")
    # verify that final names appeared after the last encode of the same group
    final_after_encode = {}
    for name, encode_prefix in (
        ("Ava_20260105_100000.mp4", "Ava_"),
        ("Ben_20260105_100500.mp4", "Ben_"),
        ("Cara_20260105_100600.mp4", "Cara_"),
    ):
        group_intervals = [
            item
            for item in source_intervals
            if item["source_basename"].startswith(encode_prefix)
        ]
        seen_at = final_seen.get(name)
        last_end = max(
            (item["end_seconds"] for item in group_intervals), default=None
        )
        final_after_encode[name] = {
            "final_seen_seconds": seen_at,
            "last_encode_end_seconds": last_end,
            "after_last_encode": bool(
                seen_at is not None and (last_end is None or seen_at >= last_end)
            ),
            "encode_count": len(group_intervals),
        }
        if seen_at is None:
            problems.append(f"final file {name} was not observed")
        elif last_end is not None and seen_at + 0.02 < last_end:
            problems.append(f"final file {name} appeared before its encode ended")
    return {
        "status": "passed" if not problems else "failed",
        "problems": problems,
        "command": command,
        "exit_code": process.returncode,
        "elapsed_seconds": total_elapsed,
        "stdout": stdout,
        "stderr": stderr,
        "effective_limits": limits,
        "actual_peak_video": peak_total,
        "actual_peak_at_seconds": peak_time,
        "actual_peak_by_adapter": peak_by_adapter,
        "actual_peak_by_encoder": peak_by_encoder,
        "within_effective_limits": limits_ok,
        "interval_source": interval_source,
        "encoder_intervals": sorted(
            source_intervals, key=lambda item: item["start_seconds"]
        ),
        "monitored_process_intervals": sorted(
            monitored_intervals, key=lambda item: item["start_seconds"]
        ),
        "same_target_overlaps": same_target_overlaps,
        "cross_adapter_overlaps": cross_adapter_overlaps,
        "final_name_first_seen_seconds": final_seen,
        "note_line_first_seen_seconds": note_lines_seen,
        "staging_scratch_dirs_observed": sorted(scratch_dirs_seen),
        "staging_scratch_files_observed_count": len(scratch_files_seen),
        "staging_scratch_files_remaining": remaining_scratch,
        "original_person_folders_remaining": remaining_person_dirs,
        "early_publication": {
            "short_group_final_seen_seconds": ben_final_time,
            "long_group_last_encode_end_seconds": ava_last_encode_end,
            "long_group_final_seen_seconds": ava_final_time,
            "short_published_before_long_unfinished": early_publication,
            "short_published_before_long_last_encode_end": short_before_long_last_encode,
        },
        "final_after_encode": final_after_encode,
        "output_verification": outputs,
        "day_note_excerpt": note_text.splitlines()[:30],
        "remaining_day_top_level": remaining,
    }


# ---------------------------------------------------------------------------
# Measurement / review / approval / process flows
# ---------------------------------------------------------------------------

def _review_approve(env: dict, profile: str) -> dict:
    review = _public(
        env, "--ultra-parallel", "--review-capacity", "--capacity-profile", profile
    )
    review_text = review["stdout"] + "\n" + review["stderr"]
    match = REVIEW_ID_LINE.search(review_text)
    review_id = match.group(1) if match else ""
    result = {
        "review": compact_command_result(review, keep_lines=30),
        "review_id": review_id,
        "review_pending_expected": review["exit_code"] == 1 and bool(review_id),
    }
    if not review_id:
        result["status"] = "failed"
        result["problems"] = ["review did not print a valid review ID"]
        return result
    approve = _public(
        env,
        "--ultra-parallel",
        "--approve-capacity",
        review_id,
        "--capacity-profile",
        profile,
    )
    approve_text = approve["stdout"] + "\n" + approve["stderr"]
    problems = []
    if approve["exit_code"] != 0:
        problems.append(f"approval exit code {approve['exit_code']}")
    if "approved" not in approve_text.lower():
        problems.append("approval confirmation was not printed")
    result["approval"] = compact_command_result(approve, keep_lines=25)
    result["problems"] = problems
    result["status"] = "passed" if not problems and result["review_pending_expected"] else "failed"
    return result


def _internal_requested(policy: dict) -> dict:
    targets = {}
    for row in policy["requested"]["limits"]:
        box = cp.box_name_for_picture(row["picture"])
        key = f"{row['adapter_id']}/{row['encoder']}/{box}"
        targets[key] = int(row["slots"])
    adapters = {}
    for key, slots in targets.items():
        adapter = key.split("/", 1)[0]
        adapters[adapter] = adapters.get(adapter, 0) + slots
    return {
        "total_slots": sum(targets.values()),
        "adapter_slots": adapters,
        "target_slots": targets,
    }


def _scripted_profile_edit(profile_dir: Path, expected_vector: dict) -> dict:
    policy_path = profile_dir / "policy.json"
    before = _load_json(str(policy_path))
    requested = dict(before["requested"])
    labels = {row["adapter_id"]: row["adapter"] for row in requested["limits"]}
    limits = []
    for key, count in expected_vector.items():
        adapter, encoder, box = key.split("/")
        limits.append(
            {
                "adapter": labels.get(adapter, adapter),
                "adapter_id": adapter,
                "encoder": encoder,
                "picture": cp.box_dimensions_text(box),
                "slots": int(count),
            }
        )
    edited_requested = {"limits": limits}
    after = dict(before)
    after["requested"] = edited_requested
    policy_path.write_text(json.dumps(after, indent=2) + "\n", encoding="utf-8")
    return {
        "policy_path": str(policy_path),
        "requested_before_edit": requested,
        "requested_after_edit": edited_requested,
    }


def _approval_limits_for(profile_dir: Path) -> dict:
    policy = _load_json(str(profile_dir / "policy.json"))
    return _internal_requested(policy)


def _process_flow(
    *,
    ffmpeg: str,
    env: dict,
    scratch: Path,
    root_base: Path,
    profile: str,
    profile_dir: Path,
    evidence: dict,
    base_name: str,
    day_name: str,
) -> dict:
    run_id = uuid.uuid4().hex[:8]
    base = root_base / f"{base_name}-{run_id}"
    day_folder = base / f"{day_name}-{DAY_SUFFIX}"
    try:
        os.makedirs(str(base), exist_ok=False)
    except OSError as error:
        return {
            "status": "unverified",
            "reason": f"disposable root could not be created under {root_base}: {error}",
            "root": str(base),
        }
    CREATED_ROOTS.append(str(base))
    try:
        try:
            recording_exclusion.enroll_recording_root(str(base))
        except recording_exclusion.RecordingExclusionUnavailable as error:
            return {
                "status": "unverified",
                "reason": f"disposable root was not enrolled: {error}",
                "root": str(base),
            }
        day_folder.mkdir(parents=True, exist_ok=False)
        generated = generate_clips(ffmpeg, day_folder)
        limits = _approval_limits_for(profile_dir)
        evidence_targets = evidence.get("targets", {})
        process = run_live_process(
            ffmpeg,
            env,
            profile,
            day_folder,
            base,
            evidence_targets,
            limits,
        )
        process["disposable_root"] = str(base)
        process["day_folder"] = str(day_folder)
        process["generated_clips"] = generated["clips"]
        return process
    finally:
        # Always remove the disposable root after the run when the caller
        # does not keep scratch roots; the caller handles --keep by copying
        # this path before cleanup only for small evidence files, not media.
        pass


def _edit_review_approve_process(
    *,
    ffmpeg: str,
    env: dict,
    scratch: Path,
    root_base: Path,
    profile: str,
    profile_dir: Path,
    evidence: dict,
    expected_vector: dict,
    base_name: str,
    day_name: str,
) -> dict:
    edit = _scripted_profile_edit(profile_dir, expected_vector)
    review_approve = _review_approve(env, profile)
    result = {
        "profile": profile,
        "policy_edit": edit,
        "review_and_approval": review_approve,
    }
    if review_approve.get("status") != "passed":
        result["status"] = "failed"
        return result
    process = _process_flow(
        ffmpeg=ffmpeg,
        env=env,
        scratch=scratch,
        root_base=root_base,
        profile=profile,
        profile_dir=profile_dir,
        evidence=evidence,
        base_name=base_name,
        day_name=day_name,
    )
    result["process"] = process
    if process.get("status") == "unverified":
        result["status"] = "unverified"
    elif process.get("status") == "passed":
        result["status"] = "passed"
    else:
        result["status"] = "failed"
    return result


def live_capacity_and_flow(
    ffmpeg: str,
    env: dict,
    scratch: Path,
    root_base: Path,
    inventory: dict,
) -> dict:
    results = {
        "pair_same_target": {"status": "unverified", "reason": "not run"},
        "joint_two_adapters": {"status": "unverified", "reason": "not run"},
    }
    if not ffmpeg or not os.path.isfile(ffmpeg):
        for key in results:
            results[key]["reason"] = "ffmpeg was not found"
        return results
    if inventory.get("exit_code") != 0 or not inventory.get("by_adapter"):
        for key in results:
            results[key]["reason"] = "no identified hardware targets"
        return results
    adapters = sorted(inventory["by_adapter"])
    # Pair: first adapter with an H.265 wide target (or any wide target).
    pair_target = ""
    pair_adapter = ""
    for adapter in adapters:
        target = preferred_wide_target(inventory["by_adapter"][adapter])
        if target:
            pair_target = target
            pair_adapter = adapter
            break
    if pair_target:
        results["pair_same_target"] = _run_measurement_case(
            ffmpeg=ffmpeg,
            env=env,
            scratch=scratch,
            root_base=root_base,
            profile="t12-pair",
            trials=[(pair_target, 2)],
            expected_vector={pair_target: 2},
            base_name="OpenCode 19-12 pair",
            day_name="verify 12-pair",
            expected_overlap="same_target",
            require_adapters=1,
        )
    else:
        results["pair_same_target"]["reason"] = "no wide target on any identified adapter"

    # Joint: two distinct physical adapters with wide targets.
    joint_targets = []
    for adapter in adapters:
        target = preferred_wide_target(inventory["by_adapter"][adapter])
        if target:
            joint_targets.append((adapter, target))
    if len(joint_targets) >= 2:
        (_, first_target), (_, second_target) = joint_targets[:2]
        results["joint_two_adapters"] = _run_measurement_case(
            ffmpeg=ffmpeg,
            env=env,
            scratch=scratch,
            root_base=root_base,
            profile="t12-joint",
            trials=[(first_target, 1), (second_target, 1)],
            expected_vector={first_target: 1, second_target: 1},
            base_name="OpenCode 19-12 O'Brien",
            day_name="verify 12-joint",
            expected_overlap="cross_adapter",
            require_adapters=2,
        )
    else:
        results["joint_two_adapters"]["reason"] = "fewer than two adapters had a wide target"
    return results


def _run_measurement_case(
    *,
    ffmpeg: str,
    env: dict,
    scratch: Path,
    root_base: Path,
    profile: str,
    trials,
    expected_vector: dict,
    base_name: str,
    day_name: str,
    expected_overlap: str,
    require_adapters: int,
) -> dict:
    measurement_arguments = [
        "--ultra-parallel",
        "--measure-capacity",
        "--capacity-profile",
        profile,
    ]
    for target, count in trials:
        measurement_arguments.extend(["--trial", f"{target}={count}"])
    measurement = _public(env, *measurement_arguments, timeout=1500)
    result = {
        "profile": profile,
        "measurement_command": measurement["command"],
        "measurement_exit_code": measurement["exit_code"],
        "measurement_elapsed_seconds": measurement["elapsed_seconds"],
        "measurement_stdout_tail": "\n".join(measurement["stdout"].splitlines()[-35:]),
        "measurement_stderr_tail": measurement["stderr"][-500:],
    }
    profile_dir = scratch / "capacity" / profile
    policy_path = profile_dir / "policy.json"
    result["profile_dir"] = str(profile_dir)
    if measurement["exit_code"] != 0 or not policy_path.is_file():
        result["status"] = "failed"
        result["problems"] = [
            "measurement did not publish a positive proposal (exit %s)"
            % measurement["exit_code"]
        ]
        return result
    policy = _load_json(str(policy_path))
    evidence_path = _evidence_path_for(str(policy_path), policy)
    evidence = _load_json(evidence_path)
    checks = _check_measurement_evidence(evidence, expected_vector)
    result["measurement_checks"] = checks
    result["measured_environment"] = {
        "host_id": evidence.get("environment", {}).get("host_id"),
        "windows_build": evidence.get("environment", {}).get("windows_build"),
        "tool": evidence.get("environment", {}).get("tool"),
        "adapters": evidence.get("environment", {}).get("adapters"),
        "fixture_generator": evidence.get("fixture", {}).get("generator_id"),
        "fixture_generator_version": evidence.get("fixture", {}).get("generator_version"),
        "recommendation": evidence.get("recommendation"),
        "trial_ceiling": evidence.get("trial_ceiling"),
        "plan_strategy_name": (evidence.get("plan_strategy") or {}).get("name"),
        "targets": evidence.get("targets"),
    }
    if require_adapters == 1:
        if len(checks["distinct_physical_adapters_covered"]) != 1:
            checks["passed"] = False
    else:
        if len(checks["distinct_physical_adapters_covered"]) < require_adapters:
            checks["passed"] = False
    if not checks["passed"]:
        result["status"] = "failed"
        result["problems"] = ["measurement evidence did not prove the expected overlap"]
        return result
    flow = _edit_review_approve_process(
        ffmpeg=ffmpeg,
        env=env,
        scratch=scratch,
        root_base=root_base,
        profile=profile,
        profile_dir=profile_dir,
        evidence=evidence,
        expected_vector=expected_vector,
        base_name=base_name,
        day_name=day_name,
    )
    result["flow"] = flow
    result["status"] = flow.get("status", "failed")
    process = flow.get("process") or {}
    if result["status"] == "passed":
        if expected_overlap == "same_target":
            if not process.get("same_target_overlaps"):
                result["status"] = "failed"
                result.setdefault("problems", []).append(
                    "no two-session same-target encode overlap was observed in the process run"
                )
        else:
            if not process.get("cross_adapter_overlaps"):
                result["status"] = "failed"
                result.setdefault("problems", []).append(
                    "no cross-adapter encode overlap was observed in the process run"
                )
    return result


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", default="", help="write JSON evidence here")
    parser.add_argument("--ffmpeg", default="")
    parser.add_argument(
        "--root-base",
        default=r"C:\ProgramData",
        help="parent for disposable unshared live roots",
    )
    parser.add_argument(
        "--deterministic-only",
        action="store_true",
        help="run command validation only; report live cases as unverified",
    )
    parser.add_argument("--keep", action="store_true", help="keep disposable roots and scratch")
    args = parser.parse_args(argv)

    ffmpeg = args.ffmpeg or shutil.which("ffmpeg") or ""
    run_id = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
    scratch = TEMP_ROOT / f"verify19-gpu-{run_id}"
    scratch.mkdir(parents=True, exist_ok=False)
    (scratch / "control-store").mkdir()
    (scratch / "temp").mkdir()
    env = _python_env(scratch)
    env["TEMP"] = str(scratch / "temp")
    os.environ["TGUI_RECORDING_EXCLUSION_ROOT"] = env["TGUI_RECORDING_EXCLUSION_ROOT"]
    evidence = {
        "ticket": "19-12 live GPU overlap and operator flow",
        "started_utc": utc_now(),
        "environment": {
            "platform": platform.platform(),
            "windows": platform.version(),
            "python": sys.version.splitlines()[0],
            "ffmpeg": ffmpeg_info(ffmpeg),
            "disposable_scratch": str(scratch),
            "disposable_root_base": str(args.root_base),
            "capacity_root_override": env["CLEANUP_CAPACITY_ROOT"],
            "gate_override": {
                "CLEANUP_GATE": env["CLEANUP_GATE"],
                "CLEANUP_GATE_SETTLE_SECONDS": env["CLEANUP_GATE_SETTLE_SECONDS"],
            },
            "note": (
                "CLEANUP_CAPACITY_ROOT, TEMP and the recording-exclusion control store "
                "were redirected to the disposable scratch folder. No production "
                "profile or recording root was used."
            ),
        },
        "deterministic_command_validation": {},
        "inventory": {},
        "live_cases": {},
        "unverified": [],
        "deterministic_tests": (
            "tests/test_ticket_12_live_and_guide.py plus the existing ultra "
            "and capacity suites; run separately with pytest."
        ),
    }
    try:
        evidence["deterministic_command_validation"] = deterministic_command_validation(
            scratch, env
        )
        inventory = inventory_report(env)
        evidence["inventory"] = inventory
        if args.deterministic_only:
            for case in ("pair_same_target", "joint_two_adapters"):
                evidence["live_cases"][case] = {
                    "status": "unverified",
                    "reason": "deterministic-only run requested",
                }
            evidence["unverified"].append("Live GPU measurement and flow were skipped (--deterministic-only).")
        elif not ffmpeg or not os.path.isfile(ffmpeg):
            for case in ("pair_same_target", "joint_two_adapters"):
                evidence["live_cases"][case] = {
                    "status": "unverified",
                    "reason": "ffmpeg was not found; pass --ffmpeg PATH",
                }
            evidence["unverified"].append("Live GPU cases were unverified because ffmpeg was not found.")
        else:
            evidence["live_cases"] = live_capacity_and_flow(
                ffmpeg, env, scratch, Path(args.root_base), inventory
            )
            for case, payload in evidence["live_cases"].items():
                if payload.get("status") != "passed":
                    evidence["unverified"].append(
                        f"{case}: {payload.get('reason') or '; '.join(payload.get('problems', [])) or payload.get('status')}"
                    )
        evidence["finished_utc"] = utc_now()
    except Exception as error:
        evidence["error"] = f"{type(error).__name__}: {error}"
        evidence["finished_utc"] = utc_now()
    finally:
        if not args.keep:
            for root in CREATED_ROOTS:
                shutil.rmtree(root, ignore_errors=True)
            shutil.rmtree(str(scratch), ignore_errors=True)
            evidence["disposal"] = {
                "scratch_removed": not scratch.exists(),
                "kept": False,
                "note": (
                    "Disposable roots created under root-base were removed after "
                    "each run; only the evidence files here remain. Disposable "
                    "Originals recycled during the process runs follow the normal "
                    "Windows recycle bin outside this script's removal scope."
                ),
            }
        else:
            evidence["disposal"] = {
                "scratch_removed": False,
                "kept": True,
                "scratch": str(scratch),
            }
    # Remove disposable roots that were created and left by the flow helper.
    for case in evidence.get("live_cases", {}).values():
        process = ((case.get("flow") or {}).get("process")) or {}
        root = process.get("disposable_root")
        if root and not args.keep and os.path.isdir(root):
            shutil.rmtree(root, ignore_errors=True)
        if root:
            case.setdefault("flow", {}).setdefault("process", {})["disposable_root_removed"] = (
                not os.path.isdir(root)
            )
    if args.keep:
        # Leave any roots recorded above in place only when explicitly asked.
        pass
    text = json.dumps(
        evidence,
        indent=2,
        sort_keys=True,
        default=lambda value: sorted(value) if isinstance(value, set) else str(value),
    )
    if args.json:
        target = Path(args.json)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "deterministic_command_validation": evidence["deterministic_command_validation"].get("status"),
                "inventory_exit": evidence["inventory"].get("exit_code"),
                "live_cases": {
                    key: value.get("status")
                    for key, value in evidence.get("live_cases", {}).items()
                },
                "error": evidence.get("error"),
                "json": args.json or "(not written)",
            },
            indent=2,
            sort_keys=True,
        )
    )
    if evidence.get("error"):
        return 1
    if evidence["deterministic_command_validation"].get("status") != "passed":
        return 1
    if any(
        value.get("status") == "failed"
        for value in evidence.get("live_cases", {}).values()
    ):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
