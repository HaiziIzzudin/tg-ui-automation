"""Default Cleanup startup against a controlled real child tool.

The child tool is a tiny Python program behind a Windows batch wrapper. It
answers the real version command, the encoder trials and the capability encode
exactly as the tool would, and records every argument list it received. This
drives the default process boundary, not an injected fake runner.
"""
import json
import logging
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from core import bounded_capture
from core import clip_normalizer
from core import index_rebuild
from core import test_seam
from core.bounded_capture import (
    MAX_CHUNK_BYTES,
    MAX_DIAGNOSTIC_HEAD_BYTES,
    MAX_DIAGNOSTIC_TAIL_BYTES,
    MAX_DIAGNOSTIC_TEXT_CHARS,
    MAX_RECORD_BYTES,
    MAX_RECORD_CHARS,
    TRUNCATION_MARKER,
)
from core.cleanup_engine import DayCleanup, EXIT_COMPLETE, EXIT_STOPPED
from core.clip_normalizer import probe_recording_tool
from core.test_seam import LegacyCommandOutcome as CommandOutcome


TOOL_SCRIPT = r'''
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
behavior = json.loads((HERE / "behavior.json").read_text(encoding="utf-8"))
args = sys.argv[1:]
with open(HERE / "commands.jsonl", "a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\n")

def emit(spec):
    if not spec:
        return 0
    if "raw_hex" in spec:
        data = bytes.fromhex(spec["raw_hex"])
    else:
        data = str(spec.get("text", "")).encode("utf-8")
    if data:
        out = sys.stdout.buffer
        out.write(data)
        out.flush()
    return int(spec.get("status", 0))

if "-version" in args:
    sys.exit(emit(behavior.get("version")))

if "-filter_complex" in args:
    spec = behavior.get("capability", {})
    mode = spec.get("write", "nonempty")
    if mode in ("nonempty", "empty"):
        payload = b"pretend clip" if mode == "nonempty" else b""
        Path(args[-1]).write_bytes(payload)
    sys.exit(emit(spec))

encoders = behavior.get("encoders", {})
for name in (
    "hevc_nvenc", "hevc_qsv", "hevc_amf", "libx265",
    "h264_nvenc", "h264_qsv", "h264_amf", "libx264",
):
    if name in args:
        sys.exit(emit(encoders.get(name, behavior.get("default_encoder"))))

sys.exit(emit({"status": 1, "text": "unexpected command"}))

'''


class ControlledTool:
    """A real child process that behaves like the recording tool."""

    def __init__(self, folder):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.script = self.folder / "tool_impl.py"
        self.script.write_text(TOOL_SCRIPT, encoding="utf-8")
        self.commands_path = self.folder / "commands.jsonl"
        wrapper = self.folder / "tool.cmd"
        wrapper.write_text(
            f'@echo off\r\n"{sys.executable}" "{self.script}" %*\r\n',
            encoding="utf-8",
        )
        self.path = str(wrapper)
        self.configure()

    def configure(
        self,
        *,
        version=None,
        encoders=None,
        default_encoder=None,
        capability=None,
    ):
        behavior = {
            "version": version if version is not None else {
                "status": 0,
                "text": "ffmpeg version 7.1-test Copyright Example\n",
            },
            "encoders": encoders or {},
            "default_encoder": default_encoder if default_encoder is not None else {
                "status": 1,
                "text": "no such encoder\n",
            },
            "capability": capability if capability is not None else {
                "status": 0,
                "text": "",
                "write": "nonempty",
            },
        }
        (self.folder / "behavior.json").write_text(
            json.dumps(behavior), encoding="utf-8"
        )

    def commands(self):
        if not self.commands_path.is_file():
            return []
        return [
            json.loads(line)
            for line in self.commands_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def clear_commands(self):
        if self.commands_path.exists():
            self.commands_path.unlink()


def ready_index_check():
    return index_rebuild.ToolCheck(
        ready=True,
        found=True,
        path=index_rebuild.default_tool_path(),
        sentence=index_rebuild.READY_SENTENCE,
    )


def make_cleanup(day_folder, tool_path):
    return DayCleanup(
        str(day_folder),
        tool_path=tool_path,
        index_check=ready_index_check,
        recycle=lambda path: None,
        recycle_probe=lambda: None,
        free_space_bytes=lambda folder: 10 ** 13,
        clock=lambda: 0.0,
        sleep=lambda seconds: None,
        growth_check_seconds=0.0,
        shape_reader=lambda tool_path, path: None,
    )


@pytest.fixture(autouse=True)
def fresh_encoder_cache():
    clip_normalizer.reset_encoder_cache()
    yield
    clip_normalizer.reset_encoder_cache()


@pytest.fixture
def day_folder(tmp_path):
    folder = tmp_path / "Clips-20260105"
    folder.mkdir()
    return folder


def test_default_startup_reaches_ready_with_encoder_fallback_and_real_file(tmp_path):
    tool = ControlledTool(tmp_path / "child")
    tool.configure(
        version={
            "status": 0,
            "text": "  ffmpeg version 7.1-test-\u00e9 Copyright Example  \r\nnext line\n",
        },
        encoders={
            **{
                encoder.name: {"status": 1, "text": f"{encoder.name} refused\n"}
                for encoder in clip_normalizer.H265_LADDER
            },
            "h264_nvenc": {"status": 0, "text": ""},
        },
        capability={"status": 0, "text": "encoded\n", "write": "nonempty"},
    )
    work_dir = tmp_path / "probe-work"
    work_dir.mkdir()
    unrelated = work_dir / "keep-me.txt"
    unrelated.write_text("not ours", encoding="utf-8")

    capability = probe_recording_tool(tool.path, str(work_dir))

    assert capability.ready is True
    assert capability.identity == "ffmpeg version 7.1-test-\u00e9"
    assert capability.encoder is clip_normalizer.H264_LADDER[0]
    assert (
        "the H.264 fallback on the NVIDIA encoder (h264_nvenc)"
        in capability.reason
    )
    assert os.listdir(work_dir) == ["keep-me.txt"]
    probe_file = str(work_dir / clip_normalizer.CAPABILITY_FILE_NAME)

    sent = tool.commands()
    expected = [
        ["-hide_banner", "-version"],
        *[
            clip_normalizer.build_encoder_probe_command(
                tool.path, encoder
            )[1:]
            for encoder in (
                *clip_normalizer.H265_LADDER,
                clip_normalizer.H264_LADDER[0],
            )
        ],
        clip_normalizer.build_capability_command(
            tool.path, clip_normalizer.H264_LADDER[0], probe_file
        )[1:],
    ]
    assert sent == expected


def test_normal_cleanup_startup_uses_the_default_bounded_probe(
    tmp_path, day_folder, monkeypatch
):
    tool = ControlledTool(tmp_path / "child")
    tool.configure(
        version={"status": 0, "text": "ffmpeg version 7.1-ready\n"},
        encoders={
            clip_normalizer.ENCODER_LADDER[0].name: {"status": 0, "text": ""},
        },
        capability={"status": 0, "text": "noisy ignored output\n", "write": "nonempty"},
    )
    owned = tmp_path / "owned-probe-folder"
    owned.mkdir()
    monkeypatch.setattr(tempfile, "mkdtemp", lambda prefix="": str(owned))
    engine = make_cleanup(day_folder, tool.path)

    readiness = engine.check_readiness()

    assert readiness.ready is True, readiness.lines
    assert readiness.lines[0].startswith("Recording tool: ready.")
    assert "H.265 on the NVIDIA encoder (hevc_nvenc)" in readiness.lines[0]
    assert not owned.exists()
    assert tool.commands()[0] == ["-hide_banner", "-version"]

    result = engine.run()
    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert day_folder.is_dir()
    assert not owned.exists()


def test_default_startup_refuses_when_no_encoder_works(tmp_path, caplog):
    tool = ControlledTool(tmp_path / "child")
    failures = {
        encoder.name: {"status": 1, "text": f"{encoder.name} failed\n"}
        for encoder in clip_normalizer.ENCODER_LADDER
    }
    failures["libx265"]["text"] = "fatal: " + ("z" * 50_000)
    tool.configure(
        version={"status": 0, "text": "ffmpeg version 7.1-fail\n"},
        encoders=failures,
    )
    with caplog.at_level(logging.DEBUG, logger="core.clip_normalizer"):
        capability = probe_recording_tool(tool.path, str(tmp_path / "work"))

    assert capability.ready is False
    assert capability.identity == "ffmpeg version 7.1-fail"
    assert "No video encoder worked on this machine" in capability.reason
    assert capability.reason.index("libx265") < capability.reason.index("h264_nvenc")
    assert not any(
        "-filter_complex" in command for command in tool.commands()
    )
    assert len(tool.commands()) == 1 + len(clip_normalizer.ENCODER_LADDER)
    debug_lines = [
        record.getMessage() for record in caplog.records
    ]
    noisy = [line for line in debug_lines if "libx265" in line and "fatal:" in line]
    assert noisy
    assert TRUNCATION_MARKER in noisy[0]
    assert len(noisy[0]) <= MAX_DIAGNOSTIC_TEXT_CHARS + 500


def test_default_startup_missing_tool_is_reported_and_changes_nothing(
    tmp_path, day_folder
):
    tool_path = str(tmp_path / "missing-tool.exe")
    engine = make_cleanup(day_folder, tool_path)

    readiness = engine.check_readiness()

    assert readiness.ready is False
    assert "could not be started" in readiness.lines[0]
    assert tool_path in readiness.lines[0]
    result = engine.run()
    assert result.exit_code == EXIT_STOPPED
    assert list(day_folder.iterdir()) == []


def test_default_startup_blank_identity_refuses_before_any_encoder_trial(tmp_path):
    tool = ControlledTool(tmp_path / "child")
    tool.configure(version={"status": 0, "text": "   \r\n\n"})

    capability = probe_recording_tool(tool.path, str(tmp_path / "work"))

    assert capability.ready is False
    assert capability.identity == ""
    assert "did not identify itself" in capability.reason
    assert "status 0" in capability.reason
    assert tool.commands() == [["-hide_banner", "-version"]]


def test_default_startup_oversized_first_identity_is_not_replaced(tmp_path):
    tool = ControlledTool(tmp_path / "child")
    tool.configure(
        version={
            "status": 0,
            "text": ("x" * 20_000) + "\nffmpeg version later\n",
        }
    )

    capability = probe_recording_tool(tool.path, str(tmp_path / "work"))

    assert capability.ready is False
    assert capability.identity == ""
    assert "did not identify itself" in capability.reason
    # The refusal keeps the bounded, marked diagnostic excerpt too.
    assert TRUNCATION_MARKER in capability.reason
    assert "x" * 100 in capability.reason
    assert len(capability.reason) <= MAX_DIAGNOSTIC_TEXT_CHARS + 500
    assert tool.commands() == [["-hide_banner", "-version"]]


@pytest.mark.parametrize(
    "capability_config,expect_in_reason",
    [
        (
            {"status": 1, "text": "encoder exploded\n", "write": "nonempty"},
            "encoder exploded",
        ),
        (
            {"status": 0, "text": "", "write": "empty"},
            "status 0",
        ),
        (
            {"status": 0, "text": "", "write": "missing"},
            "status 0",
        ),
    ],
)
def test_default_startup_failed_zero_or_missing_test_output_refuses_and_cleans_up(
    tmp_path, capability_config, expect_in_reason
):
    tool = ControlledTool(tmp_path / "child")
    tool.configure(
        version={"status": 0, "text": "ffmpeg version 7.1-bad-encode\n"},
        encoders={
            clip_normalizer.ENCODER_LADDER[0].name: {"status": 0, "text": ""},
        },
        capability=capability_config,
    )
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    unrelated = work_dir / "unrelated.bin"
    unrelated.write_bytes(b"keep")

    capability = probe_recording_tool(tool.path, str(work_dir))

    assert capability.ready is False
    assert capability.identity == "ffmpeg version 7.1-bad-encode"
    assert capability.encoder is clip_normalizer.ENCODER_LADDER[0]
    assert "could not write a short test Clip" in capability.reason
    assert "H.265 on the NVIDIA encoder (hevc_nvenc)" in capability.reason
    assert expect_in_reason in capability.reason
    assert os.listdir(work_dir) == ["unrelated.bin"]


def test_default_startup_failed_encode_with_huge_output_has_bounded_reason(tmp_path):
    tool = ControlledTool(tmp_path / "child")
    tool.configure(
        version={"status": 0, "text": "ffmpeg version 7.1-noisy\n"},
        encoders={
            clip_normalizer.ENCODER_LADDER[0].name: {"status": 0, "text": ""},
        },
        capability={
            "status": 1,
            "text": "q" * 300_000,
            "write": "nonempty",
        },
    )
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    (work_dir / "unrelated.txt").write_text("keep", encoding="utf-8")

    capability = probe_recording_tool(tool.path, str(work_dir))

    assert capability.ready is False
    assert "could not write a short test Clip" in capability.reason
    assert TRUNCATION_MARKER in capability.reason
    assert len(capability.reason) <= MAX_DIAGNOSTIC_TEXT_CHARS + 500
    assert os.listdir(work_dir) == ["unrelated.txt"]


class FailingStream:
    def __init__(self, chunks, error=None):
        self.chunks = list(chunks)
        self.error = error
        self.closed = False

    def read(self, size=-1):
        if self.chunks:
            return self.chunks.pop(0)
        if self.error is not None:
            raise self.error
        return b""

    def read1(self, size=-1):
        return self.read(size)

    def close(self):
        self.closed = True


class ScriptedProcess:
    def __init__(self, chunks, return_code=0, error=None):
        self.stdout = FailingStream(chunks, error=error)
        self.return_code = return_code
        self.terminated = False

    def wait(self, timeout=None):
        return self.return_code

    def terminate(self):
        self.terminated = True

    def kill(self):
        pass


def test_incomplete_version_output_cannot_become_ready(tmp_path, monkeypatch):
    spawned = []

    def spawn(command):
        spawned.append(command)
        return ScriptedProcess(
            [b"ffmpeg version 7.1\n"], error=OSError("version pipe broke")
        )

    monkeypatch.setattr(bounded_capture, "_start_process", spawn)
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    capability = probe_recording_tool("ffmpeg", str(work_dir))

    assert capability.ready is False
    assert "did not identify itself" in capability.reason
    assert "incomplete" in capability.reason
    assert "version pipe broke" in capability.reason
    assert len(spawned) == 1


def test_incomplete_encoder_probe_is_not_a_working_encoder(tmp_path, monkeypatch):
    spawned = []

    def spawn(command):
        spawned.append(list(command))
        if "-version" in command:
            return ScriptedProcess([b"ffmpeg version 7.1\n"], 0)
        name = next(
            encoder.name
            for encoder in clip_normalizer.ENCODER_LADDER
            if encoder.name in command
        )
        if name == clip_normalizer.ENCODER_LADDER[0].name:
            return ScriptedProcess(
                [], return_code=0, error=OSError("encoder pipe broke")
            )
        return ScriptedProcess([b"encoder refused\n"], return_code=1)

    monkeypatch.setattr(bounded_capture, "_start_process", spawn)
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    capability = probe_recording_tool("ffmpeg", str(work_dir))

    assert capability.ready is False
    assert "No video encoder worked on this machine" in capability.reason
    assert len(spawned) == 1 + len(clip_normalizer.ENCODER_LADDER)


def test_incomplete_capability_output_cannot_become_ready(tmp_path, monkeypatch):
    work_dir = tmp_path / "work"

    def spawn(command):
        if "-version" in command:
            return ScriptedProcess([b"ffmpeg version 7.1\n"], 0)
        if "-filter_complex" in command:
            Path(command[-1]).write_bytes(b"pretend clip")
            return ScriptedProcess(
                [b"partial"], return_code=0, error=OSError("encode pipe broke")
            )
        return ScriptedProcess([b""], return_code=0)

    monkeypatch.setattr(bounded_capture, "_start_process", spawn)
    capability = probe_recording_tool("ffmpeg", str(work_dir))

    assert capability.ready is False
    assert "could not write a short test Clip" in capability.reason
    assert "incomplete" in capability.reason
    assert "encode pipe broke" in capability.reason
    assert os.listdir(work_dir) == []


def test_growing_output_on_success_remains_bounded_per_command(tmp_path, monkeypatch):
    tool = ControlledTool(tmp_path / "child")
    huge = "a" * 200_000
    tool.configure(
        version={
            "status": 0,
            "text": "\r\n  ffmpeg version 9.9-noisy  Copyright Example\r\n"
            + huge,
        },
        encoders={
            clip_normalizer.ENCODER_LADDER[0].name: {
                "status": 0,
                "text": huge,
            },
        },
        capability={"status": 0, "text": huge, "write": "nonempty"},
    )
    outcomes = []
    original = bounded_capture.run_bounded_command

    def spy(command, reducer=None, **kwargs):
        outcome = original(command, reducer=reducer, **kwargs)
        outcomes.append(outcome)
        return outcome

    monkeypatch.setattr(bounded_capture, "run_bounded_command", spy)
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    capability = probe_recording_tool(tool.path, str(work_dir))

    assert capability.ready is True
    assert capability.identity == "ffmpeg version 9.9-noisy"
    assert len(outcomes) == 3
    for outcome in outcomes:
        assert outcome.feed_complete is True
        assert outcome.stats.max_chunk_bytes <= MAX_CHUNK_BYTES
        assert outcome.stats.max_record_chars <= MAX_RECORD_CHARS
        assert outcome.stats.max_record_bytes <= MAX_RECORD_BYTES
        assert outcome.stats.diagnostic_head_bytes <= MAX_DIAGNOSTIC_HEAD_BYTES
        assert outcome.stats.diagnostic_tail_bytes <= MAX_DIAGNOSTIC_TAIL_BYTES
        assert (
            outcome.stats.diagnostic_head_bytes
            + outcome.stats.diagnostic_tail_bytes
            <= MAX_DIAGNOSTIC_HEAD_BYTES + MAX_DIAGNOSTIC_TAIL_BYTES
        )
        assert len(outcome.diagnostic) <= MAX_DIAGNOSTIC_TEXT_CHARS
        assert (
            outcome.stats.peak_retained_bytes
            <= bounded_capture.MAX_PEAK_RETAINED_BYTES
        )
    assert len(capability.reason) < 500
    assert os.listdir(work_dir) == []


def test_default_bounded_preflight_matches_the_legacy_runner_choices_and_reasons(
    tmp_path,
):
    """Run the same child tool through the old text runner and the new route."""
    scenarios = [
        (
            "fallback",
            {
                "version": {"status": 0, "text": "ffmpeg version 7.1-parity Copyright x\n"},
                "encoders": {
                    **{
                        encoder.name: {"status": 1, "text": f"{encoder.name} no\n"}
                        for encoder in clip_normalizer.H265_LADDER
                    },
                    "h264_nvenc": {"status": 0, "text": ""},
                },
                "capability": {"status": 0, "text": "", "write": "nonempty"},
            },
        ),
        (
            "no-encoder",
            {
                "version": {"status": 0, "text": "ffmpeg version 7.1-none\n"},
                "encoders": {
                    encoder.name: {"status": 1, "text": "no\n"}
                    for encoder in clip_normalizer.ENCODER_LADDER
                },
            },
        ),
        (
            "failed-encode",
            {
                "version": {"status": 0, "text": "ffmpeg version 7.1-bad\n"},
                "encoders": {"hevc_nvenc": {"status": 0, "text": ""}},
                "capability": {
                    "status": 1,
                    "text": "encoder exploded here\n",
                    "write": "nonempty",
                },
            },
        ),
        (
            "zero-output",
            {
                "version": {"status": 0, "text": "ffmpeg version 7.1-zero\n"},
                "encoders": {"hevc_nvenc": {"status": 0, "text": ""}},
                "capability": {"status": 0, "text": "", "write": "empty"},
            },
        ),
        (
            "blank-identity",
            {
                "version": {"status": 0, "text": "\n  \n"},
            },
        ),
    ]

    def legacy_runner(command):
        completed = subprocess.run(
            list(command),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return CommandOutcome(
            return_code=completed.returncode,
            output=completed.stdout or "",
        )

    for name, behavior in scenarios:
        tool = ControlledTool(tmp_path / name)
        tool.configure(**behavior)
        legacy_dir = tmp_path / f"{name}-legacy"
        legacy_dir.mkdir()
        clip_normalizer.reset_encoder_cache()
        legacy = probe_recording_tool(tool.path, str(legacy_dir), legacy_runner)
        bounded_dir = tmp_path / f"{name}-bounded"
        bounded_dir.mkdir()
        clip_normalizer.reset_encoder_cache()
        bounded = probe_recording_tool(tool.path, str(bounded_dir))

        assert bounded.ready == legacy.ready, name
        assert bounded.identity == legacy.identity, name
        assert bounded.encoder == legacy.encoder, name
        assert bounded.reason == legacy.reason, name
        assert os.listdir(legacy_dir) == [], name
        assert os.listdir(bounded_dir) == [], name


def test_default_preflight_never_uses_the_unbounded_full_text_runner(
    tmp_path, monkeypatch
):
    tool = ControlledTool(tmp_path / "child")
    tool.configure(
        version={"status": 0, "text": "ffmpeg version 7.1-only-bounded\n"},
        encoders={"hevc_nvenc": {"status": 0, "text": ""}},
        capability={"status": 0, "text": "", "write": "nonempty"},
    )

    def forbidden(command):
        raise AssertionError("the default preflight used full text capture")

    monkeypatch.setattr(test_seam, "run_legacy_command", forbidden)
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    capability = probe_recording_tool(tool.path, str(work_dir))

    assert capability.ready is True
    assert capability.identity == "ffmpeg version 7.1-only-bounded"


def test_unmigrated_injected_runner_still_works_for_preflight(tmp_path):
    class LegacyRunner:
        def __init__(self):
            self.commands = []

        def __call__(self, command):
            self.commands.append(list(command))
            if "-version" in command:
                return CommandOutcome(0, "ffmpeg version legacy Copyright nobody\n")
            if command[-1] == "-":
                return CommandOutcome(1, "no encoder here\n")
            Path(command[-1]).write_bytes(b"legacy clip")
            return CommandOutcome(0, "legacy output\n")

    # Force the cache past the ladder so this test is about the injected seam.
    clip_normalizer._encoder_by_tool["legacy-tool"] = clip_normalizer.ENCODER_LADDER[0]
    runner = LegacyRunner()
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    capability = probe_recording_tool("legacy-tool", str(work_dir), runner)

    assert capability.ready is True
    assert capability.identity == "ffmpeg version legacy"
    assert capability.encoder is clip_normalizer.ENCODER_LADDER[0]
    assert len(runner.commands) == 2
    assert os.listdir(work_dir) == []
