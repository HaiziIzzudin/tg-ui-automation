"""Ticket 18-05: finish a cleanup group on one proved hardware target.

The public Windows command is exercised through ``daily_cleanup.main`` for
copy-only, single re-encode, merged and nested-join cases.  The recording tool
is the deterministic fake so every command can be captured and inspected; the
hardware target is a proved target object with an explicit binding.  No test
starts a real GPU encode unless the separate live test at the end is explicitly
enabled.
"""

import logging
import os
import shutil
import subprocess
import sys
from fractions import Fraction
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

import daily_cleanup
import main as automator_main
from core import clip_normalizer
from core import cleanup_engine
from core import hardware_encoding as hw
from core import hardware_run
from core import index_rebuild
from core import promotion_record
from core.test_seam import LegacyCommandOutcome
from core.cleanup_engine import (
    DAY_NOTE_NAME,
    EXIT_BAD_INPUT,
    EXIT_COMPLETE,
    EXIT_STOPPED,
    TEMP_PREFIX,
    DayCleanup,
    DayNote,
    DayResult,
    Readiness,
)
from test_cleanup_engine import (
    FakeBin,
    FakeClock,
    FakeRecordingTool,
    Settings,
    note_lines,
    write_clip,
)
from test_hardware_encoding import (
    EncodeSpec,
    FakeProbe,
    FakeTool,
    amd_inventory,
    combined_inventory,
    intel_inventory,
    make_probe,
    nvidia_inventory,
    ready_index_check,
)


DAY_FOLDER_NAME = "Clips-20260105"
CLIP_NAME = "Alif_260105_231500.mp4"
DAY_FILE_NAME = "Alif_20260105_231500.mp4"


@pytest.fixture(autouse=True)
def quiet_logging(tmp_path, monkeypatch):
    from core import recording_exclusion

    if tmp_path.is_dir() and not recording_exclusion.is_recording_root_enrolled(
        str(tmp_path)
    ):
        recording_exclusion.enroll_recording_root(str(tmp_path))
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


def make_target(
    encoder_name="hevc_nvenc",
    *,
    inventory=None,
    description=None,
    box=None,
):
    inventory = inventory or nvidia_inventory(
        description=description or "NVIDIA GeForce RTX 3050 Laptop GPU"
    )
    plan = hw.plan_candidates(inventory, pin=encoder_name)
    candidates = [c for c in plan.candidates if c.encoder.name == encoder_name]
    assert candidates, f"{encoder_name} is not eligible in this inventory"
    candidate = candidates[0]
    return hw.HardwareTarget(
        adapter=candidate.adapter,
        encoder=candidate.encoder,
        backend=candidate.backend,
        binding=candidate.binding,
        recipe=hw.recipe_for(candidate.encoder, box or clip_normalizer.LANDSCAPE),
        tool_path="ffmpeg",
    )


def readiness_for(*targets, ready=True, problem=""):
    from core.hardware_encoding import HardwareReadiness

    if not targets:
        return HardwareReadiness(
            ready=False,
            targets=(),
            eligible=(),
            skips=(),
            failures=(),
            report=("Mode: hardware-only.", "Hardware failure: no target"),
            problem=problem or "No hardware encoder target is available.",
            recording_reason="no target",
            recording_ready=False,
        )
    return HardwareReadiness(
        ready=ready,
        targets=tuple(targets),
        eligible=(),
        skips=(),
        failures=(),
        report=("Mode: hardware-only.", "Hardware proved: fake"),
        problem=problem,
        recording_reason="ready",
        recording_ready=True,
    )


class PublicRun:
    """Install the fake boundaries around ``daily_cleanup.main``."""

    def __init__(
        self,
        monkeypatch,
        tool,
        *,
        readiness=None,
        probe=None,
        runner=None,
        shape_reader=None,
    ):
        self.monkeypatch = monkeypatch
        self.tool = tool
        self.runner = runner or tool
        self.shape_reader = shape_reader or tool.shape
        self.bin = FakeBin()
        self.clock = FakeClock()
        self.probe = probe or FakeProbe(readiness or readiness_for(make_target()))
        self.engine_kwargs = []
        self.monkeypatch.setattr(
            daily_cleanup, "hardware_probe", lambda _tool_path: self.probe
        )
        original = DayCleanup

        def build(*args, **kwargs):
            self.engine_kwargs.append(dict(kwargs))
            kwargs.setdefault("index_check", ready_index_check)
            kwargs.setdefault("recycle_probe", lambda: None)
            kwargs.setdefault("recycle", self.bin)
            kwargs.setdefault("runner", self.runner)
            kwargs.setdefault("shape_reader", self.shape_reader)
            kwargs.setdefault("clock", self.clock.monotonic)
            kwargs.setdefault("sleep", self.clock.sleep)
            kwargs.setdefault("growth_check_seconds", 0.0)
            kwargs.setdefault("wait_poll_seconds", 0.05)
            kwargs.setdefault("max_wait_seconds", 1.0)
            kwargs.setdefault("free_space_bytes", lambda _folder: 10 ** 13)
            kwargs.setdefault("disk_warn_bytes", 1024 ** 2)
            kwargs.setdefault("disk_stop_bytes", 1024)
            kwargs.setdefault("capability_probe", lambda: Settings())
            return original(*args, **kwargs)

        self.monkeypatch.setattr(daily_cleanup, "DayCleanup", build)

    def run(self, folder, *extra):
        return daily_cleanup.main(["--hardware-only", *extra, str(folder)])


def make_day(tmp_path):
    from test_cleanup_engine import enroll_recording_root_for

    folder = tmp_path / DAY_FOLDER_NAME
    folder.mkdir()
    person = folder / "Alif"
    person.mkdir()
    enroll_recording_root_for(folder)
    return folder, person


def video_commands(tool):
    return [cmd for cmd in tool.commands if "-c:v" in cmd]


def video_encodes(tool):
    found = []
    for command in video_commands(tool):
        encoder = command[command.index("-c:v") + 1]
        if encoder != "copy":
            found.append((encoder, command))
    return found


def assert_bound_commands(tool, target):
    """Prove every new video encode named the target and its binding."""
    encoder_name = target.encoder.name
    init = tuple(target.init_arguments())
    output = tuple(target.output_arguments())
    recipe = tuple(target.recipe.video_arguments)
    for command in tool.commands:
        joined = " ".join(str(part) for part in command)
        assert "libx264" not in joined and "libx265" not in joined, joined
        assert f"{encoder_name}" not in joined or "-c:v" in command, joined
    encodes = video_encodes(tool)
    for encoder, command in encodes:
        assert encoder == encoder_name, command
        first_input = command.index("-i") if "-i" in command else len(command)
        if init:
            assert all(part in command[:first_input] for part in init), command
            assert command.index(init[0]) < first_input
        for part in recipe:
            assert part in command, command
        for part in output:
            assert part in command, command
    return encodes


# ---------------------------------------------------------------------------
# Public run: copy-only, single re-encode, merged, nested join
# ---------------------------------------------------------------------------


def test_public_run_copy_only_never_encodes_video_and_keeps_target_ready(
    tmp_path, monkeypatch
):
    tool = FakeRecordingTool()
    target = make_target("hevc_nvenc")
    run = PublicRun(monkeypatch, tool, readiness=readiness_for(target))
    folder, person = make_day(tmp_path)
    source = write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)

    code = run.run(folder)

    assert code == EXIT_COMPLETE
    assert (folder / DAY_FILE_NAME).is_file()
    assert not source.exists()
    assert (person).exists() is False  # folder disposed after empty
    assert tool.commands and all("libx" not in " ".join(c) for c in tool.commands)
    assert video_encodes(tool) == []
    copies = [c for c in video_commands(tool) if c[c.index("-c:v") + 1] == "copy"]
    assert copies
    notes = note_lines(folder)
    assert any(line.startswith("FIXED") for line in notes)
    assert any(line.startswith("COMPLETE") for line in notes)
    assert promotion_record.read_promotion_ledger(str(folder))[0] == []


def test_public_run_single_reencode_passes_target_to_every_video_write(
    tmp_path, monkeypatch
):
    tool = FakeRecordingTool()
    target = make_target("hevc_nvenc")
    run = PublicRun(monkeypatch, tool, readiness=readiness_for(target))
    folder, person = make_day(tmp_path)
    source = write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)
    tool.shapes[str(source)] = clip_normalizer.PictureShape(640, 480)

    code = run.run(folder)

    assert code == EXIT_COMPLETE
    assert (folder / DAY_FILE_NAME).is_file()
    encodes = assert_bound_commands(tool, target)
    assert encodes, "the single re-encode should have encoded video"
    assert all(enc == "hevc_nvenc" for enc, _cmd in encodes)
    assert not source.exists()
    assert any(line.startswith("FIXED") for line in note_lines(folder))


def test_public_run_prefers_proved_h265_over_h264_when_both_idle(
    tmp_path, monkeypatch
):
    tool = FakeRecordingTool()
    inventory = nvidia_inventory()
    h264 = make_target("h264_nvenc", inventory=inventory)
    h265 = make_target("hevc_nvenc", inventory=inventory)
    # Put H.264 first in the proved list; selection still prefers idle H.265.
    readiness = readiness_for(h264, h265)
    run = PublicRun(monkeypatch, tool, readiness=readiness)
    folder, person = make_day(tmp_path)
    source = write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)
    tool.shapes[str(source)] = clip_normalizer.PictureShape(640, 480)

    code = run.run(folder)

    assert code == EXIT_COMPLETE
    encodes = assert_bound_commands(tool, h265)
    assert encodes and all(enc == "hevc_nvenc" for enc, _ in encodes)
    assert all("h264_nvenc" not in " ".join(cmd) for cmd in tool.commands)


def test_exact_pin_never_changes_encoder_name(tmp_path, monkeypatch):
    tool = FakeRecordingTool()
    target = make_target("h264_nvenc")
    run = PublicRun(monkeypatch, tool, readiness=readiness_for(target))
    folder, person = make_day(tmp_path)
    source = write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)
    tool.shapes[str(source)] = clip_normalizer.PictureShape(640, 480)

    code = run.run(folder, "--encoder", "h264_nvenc")

    assert code == EXIT_COMPLETE
    encodes = assert_bound_commands(tool, target)
    assert encodes and all(enc == "h264_nvenc" for enc, _ in encodes)


def test_unavailable_exact_pin_exits_one_without_using_other_hardware(
    tmp_path, monkeypatch, capsys
):
    tool = FakeRecordingTool()
    h265 = make_target("hevc_nvenc")
    run = PublicRun(monkeypatch, tool, readiness=readiness_for(h265))
    folder, person = make_day(tmp_path)
    source = write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)
    tool.shapes[str(source)] = clip_normalizer.PictureShape(640, 480)

    code = run.run(folder, "--encoder", "h264_nvenc")

    assert code == EXIT_STOPPED
    assert source.is_file()
    assert not (folder / DAY_FILE_NAME).exists()
    assert video_encodes(tool) == []
    assert not (folder / DAY_NOTE_NAME).exists()


def test_public_run_merged_day_binds_every_copy(tmp_path, monkeypatch):
    tool = FakeRecordingTool()
    target = make_target("hevc_nvenc")
    run = PublicRun(monkeypatch, tool, readiness=readiness_for(target))
    folder, person = make_day(tmp_path)
    first = write_clip(person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0)
    second = write_clip(person, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0)
    for path in (first, second):
        tool.shapes[str(path)] = clip_normalizer.PictureShape(640, 480)

    code = run.run(folder)

    assert code == EXIT_COMPLETE, code
    assert (folder / "Alif_20260105_230000.mp4").is_file()
    encodes = assert_bound_commands(tool, target)
    assert len(encodes) == 2
    assert all(enc == "hevc_nvenc" for enc, _ in encodes)
    assert len([c for c in tool.commands if "-f" in c and c[c.index("-f") + 1] == "concat"]) == 1
    assert any(line.startswith("MERGED") for line in note_lines(folder))


def test_public_run_nested_join_binds_every_copy(tmp_path, monkeypatch):
    tool = FakeRecordingTool()
    target = make_target("hevc_nvenc")
    run = PublicRun(monkeypatch, tool, readiness=readiness_for(target))
    folder, person = make_day(tmp_path)
    paths = [
        write_clip(
            person,
            f"Alif_260105_23{index}000.mp4",
            tool,
            frames=300,
            seconds=10.0,
        )
        for index in (0, 1, 2)
    ]
    for path in paths:
        tool.shapes[str(path)] = clip_normalizer.PictureShape(640, 480)
    monkeypatch.setattr(cleanup_engine, "MERGE_GROUP_MAX_CLIPS", 2)

    code = run.run(folder)

    assert code == EXIT_COMPLETE, code
    assert (folder / "Alif_20260105_230000.mp4").is_file()
    encodes = assert_bound_commands(tool, target)
    assert len(encodes) == 3
    joins = [c for c in tool.commands if "-f" in c and c[c.index("-f") + 1] == "concat"]
    assert len(joins) >= 3  # two group joins and one final join
    assert any(line.startswith("MERGED") for line in note_lines(folder))


class BoxAwareProbe:
    """Return the same proved binding with the recipe for the asked Day Box."""

    def __init__(self, target):
        self.target = target
        self.calls = []

    def check(self, pin=None, box=None):
        self.calls.append((pin, box))
        chosen_box = box or clip_normalizer.LANDSCAPE
        if not hw.target_box_matches(self.target, chosen_box):
            target = make_target(self.target.encoder.name, box=chosen_box)
        else:
            target = self.target
        return readiness_for(target)


def test_portrait_day_box_is_proved_for_the_same_binding_before_encoding(
    tmp_path, monkeypatch
):
    tool = FakeRecordingTool()
    base = make_target("hevc_nvenc")
    probe = BoxAwareProbe(base)
    run = PublicRun(monkeypatch, tool, probe=probe)
    folder, person = make_day(tmp_path)
    source = write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)
    tool.shapes[str(source)] = clip_normalizer.PictureShape(480, 640)

    code = run.run(folder)

    assert code == EXIT_COMPLETE, code
    assert probe.calls
    assert any(box == clip_normalizer.PORTRAIT for _pin, box in probe.calls)
    portrait = make_target("hevc_nvenc", box=clip_normalizer.PORTRAIT)
    encodes = assert_bound_commands(tool, portrait)
    assert encodes and all(enc == "hevc_nvenc" for enc, _ in encodes)


# ---------------------------------------------------------------------------
# Refusals and provider failures are operational, never source damage
# ---------------------------------------------------------------------------


def assert_group_unfinished_without_false_verdicts(folder, originals, bin_box):
    for path in originals:
        assert path.is_file()
    assert bin_box.recycled == []
    assert not list(folder.glob("Alif_2026*.mp4"))
    notes = note_lines(folder)
    for line in notes:
        assert not line.startswith(
            ("FIXED", "MERGED", "RECYCLED", "LOST", "EMPTY", "UNREADABLE", "COMPLETE")
        ), line
    assert not list(folder.rglob(TEMP_PREFIX + "*"))


def test_no_proved_target_refuses_even_a_copy_only_day(
    tmp_path, monkeypatch, capsys
):
    tool = FakeRecordingTool()
    run = PublicRun(monkeypatch, tool, readiness=readiness_for())
    folder, person = make_day(tmp_path)
    source = write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)

    code = run.run(folder)

    assert code == EXIT_STOPPED
    assert source.is_file() and source.read_bytes() == b"clip bytes"
    assert not (folder / DAY_NOTE_NAME).exists()
    assert tool.commands == []
    printed = capsys.readouterr().out
    assert "Hardware failure:" in printed


def test_hardware_readiness_runs_before_day_note_load(tmp_path, monkeypatch):
    tool = FakeRecordingTool()
    run = PublicRun(monkeypatch, tool, readiness=readiness_for())
    folder, person = make_day(tmp_path)
    write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)

    def must_not_load(_folder):
        raise AssertionError("the day note was read before hardware readiness")

    monkeypatch.setattr(DayNote, "load", classmethod(lambda cls, folder: must_not_load(folder)))
    assert run.run(folder) == EXIT_STOPPED


def test_missing_or_contradictory_source_timing_leaves_group_unfinished(
    tmp_path, monkeypatch
):
    tool = FakeRecordingTool()
    target = make_target("hevc_nvenc")
    run = PublicRun(monkeypatch, tool, readiness=readiness_for(target))
    folder, person = make_day(tmp_path)
    source = write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)
    tool.shapes[str(source)] = clip_normalizer.PictureShape(640, 480)
    tool.source_timings[str(source)] = {
        "duration": 10,
        "packets": [(0, 4), (5, 5)],
        "audio": (0, 10),
    }

    code = run.run(folder)

    assert code == EXIT_STOPPED
    assert_group_unfinished_without_false_verdicts(folder, (source,), run.bin)
    printed = []
    notes = "\n".join(note_lines(folder))
    assert "LOST" not in notes and "EMPTY" not in notes


def test_interior_join_timing_error_with_equal_counts_is_refused(
    tmp_path, monkeypatch
):
    tool = FakeRecordingTool()
    target = make_target("hevc_nvenc")
    folder, person = make_day(tmp_path)
    first = write_clip(person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0)
    second = write_clip(person, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0)
    for path in (first, second):
        tool.shapes[str(path)] = clip_normalizer.PictureShape(640, 480)

    def joins_the_final_day(command):
        if not ("-f" in command and command[command.index("-f") + 1] == "concat"):
            return False
        return "group-" not in os.path.basename(command[-1])

    def runner(command):
        outcome = tool(command)
        if joins_the_final_day(command) and outcome.return_code == 0:
            output = command[-1]
            # Same stored and recounted picture count, but eight frames of
            # presentation time added at the seam: D2 passes, timing fails.
            tool.media[output] = (600, 20.0 + 8 / 30)
            tool.converted[output] = 600
            tool.sound_ends[output] = 20.0 + 8 / 30 + 0.010
        return outcome

    run = PublicRun(monkeypatch, tool, readiness=readiness_for(target), runner=runner)
    code = run.run(folder)

    assert code == EXIT_STOPPED
    assert_group_unfinished_without_false_verdicts(folder, (first, second), run.bin)
    assert "wrong length" in "\n".join(note_lines(folder))
    assert_bound_commands(tool, target)


def test_unavailable_exact_sound_proof_refuses_without_rewrite_or_loss(
    tmp_path, monkeypatch
):
    tool = FakeRecordingTool()
    target = make_target("hevc_nvenc")
    folder, person = make_day(tmp_path)
    source = write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)
    # Copy-only shape keeps the picture untouched; corrupt the day file's sound
    # end so the routine check refuses and the exact proof is asked for, then
    # make that exact proof unavailable.

    def runner(command):
        if any("ashowinfo" in part or "astats=metadata=1" in part for part in command):
            return LegacyCommandOutcome(1, "exact proof unavailable")
        outcome = tool(command)
        if outcome.return_code != 0:
            return outcome
        if "-c:v" in command and command[command.index("-c:v") + 1] == "copy":
            output = command[-1]
            if DAY_FILE_NAME in os.path.basename(output):
                tool.sound_ends[output] = 10.5
        return outcome

    run = PublicRun(monkeypatch, tool, readiness=readiness_for(target), runner=runner)
    code = run.run(folder)

    assert code == EXIT_STOPPED
    assert_group_unfinished_without_false_verdicts(folder, (source,), run.bin)
    writes = video_commands(tool)
    assert len(writes) == 1
    assert writes[0][writes[0].index("-c:v") + 1] == "copy"


def test_original_changing_after_staging_refuses_publication(
    tmp_path, monkeypatch, capsys
):
    tool = FakeRecordingTool()
    target = make_target("hevc_nvenc")
    run = PublicRun(monkeypatch, tool, readiness=readiness_for(target))
    folder, person = make_day(tmp_path)
    source = write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)
    tool.shapes[str(source)] = clip_normalizer.PictureShape(640, 480)

    real_run_attempt = hardware_run.run_group_attempt

    def run_then_change(attempt):
        outcome = real_run_attempt(attempt)
        Path(attempt.clip_paths[0]).write_bytes(b"changed after staging")
        return outcome

    monkeypatch.setattr(hardware_run, "run_group_attempt", run_then_change)
    code = run.run(folder)

    assert code == EXIT_STOPPED
    assert source.is_file()
    assert source.read_bytes() == b"changed after staging"
    assert not (folder / DAY_FILE_NAME).exists()
    assert run.bin.recycled == []
    notes = note_lines(folder)
    assert not any(
        line.startswith(("FIXED", "MERGED", "RECYCLED", "LOST", "EMPTY", "COMPLETE"))
        for line in notes
    )
    assert not list(folder.rglob(TEMP_PREFIX + "*"))
    assert not list(folder.glob(DAY_FILE_NAME))


def test_late_original_appearing_after_staging_refuses_publication(
    tmp_path, monkeypatch
):
    tool = FakeRecordingTool()
    target = make_target("hevc_nvenc")
    run = PublicRun(monkeypatch, tool, readiness=readiness_for(target))
    folder, person = make_day(tmp_path)
    source = write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)

    real_run_attempt = hardware_run.run_group_attempt

    def run_then_add(attempt):
        outcome = real_run_attempt(attempt)
        late = Path(attempt.clip_paths[0]).parent / "Alif_260105_232000.mp4"
        late.write_bytes(b"late clip bytes")
        return outcome

    monkeypatch.setattr(hardware_run, "run_group_attempt", run_then_add)
    code = run.run(folder)

    assert code == EXIT_STOPPED
    assert source.is_file()
    late = person / "Alif_260105_232000.mp4"
    assert late.is_file() and late.read_bytes() == b"late clip bytes"
    assert not (folder / DAY_FILE_NAME).exists()
    assert run.bin.recycled == []
    assert not any(
        line.startswith(("FIXED", "MERGED", "RECYCLED", "LOST", "EMPTY", "COMPLETE"))
        for line in note_lines(folder)
    )


def test_late_hardware_refusal_with_working_software_encoders_present(
    tmp_path, monkeypatch
):
    tool = FakeRecordingTool()
    target = make_target("hevc_nvenc")
    folder, person = make_day(tmp_path)
    source = write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)
    tool.shapes[str(source)] = clip_normalizer.PictureShape(640, 480)

    def refusing_runner(command):
        if "-c:v" in command and command[command.index("-c:v") + 1] != "copy":
            return LegacyCommandOutcome(1, "No NVENC capable devices found")
        return tool(command)

    run = PublicRun(
        monkeypatch, tool, readiness=readiness_for(target), runner=refusing_runner
    )
    code = run.run(folder)

    assert code == EXIT_STOPPED
    assert_group_unfinished_without_false_verdicts(folder, (source,), run.bin)
    assert not any(
        "libx264" in " ".join(cmd) or "libx265" in " ".join(cmd)
        for cmd in tool.commands
    )
    assert_bound_commands(tool, target)


def test_known_preserved_original_is_not_mistaken_for_a_late_one(
    tmp_path, monkeypatch
):
    tool = FakeRecordingTool()
    target = make_target("hevc_nvenc")
    run = PublicRun(monkeypatch, tool, readiness=readiness_for(target))
    folder, person = make_day(tmp_path)
    healthy = write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)
    lost = person / "Alif_260105_232000.mp4"
    lost.write_bytes(b"unreadable clip bytes")

    code = run.run(folder)

    assert code == EXIT_COMPLETE, code
    assert (folder / DAY_FILE_NAME).is_file()
    assert healthy.exists() is False
    assert lost.is_file() and lost.read_bytes() == b"unreadable clip bytes"
    notes = note_lines(folder)
    assert any(line.startswith("FIXED") for line in notes)
    assert any(line.startswith("COMPLETE") for line in notes)
    assert (run.bin.recycled == [str(person / healthy.name)] or
            [os.path.basename(p) for p in run.bin.recycled] == [healthy.name])


def test_failure_after_another_person_published_preserves_completed_result(
    tmp_path, monkeypatch
):
    tool = FakeRecordingTool()
    target = make_target("hevc_nvenc")
    folder = tmp_path / DAY_FOLDER_NAME
    folder.mkdir()
    alif = folder / "Alif"
    alif.mkdir()
    bob = folder / "Bob"
    bob.mkdir()
    alif_clip = write_clip(alif, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0)
    bob_clip = write_clip(bob, "Bob_260105_231500.mp4", tool, frames=300, seconds=10.0)
    tool.shapes[str(bob_clip)] = clip_normalizer.PictureShape(640, 480)

    def bob_refuses(command):
        joined = " ".join(str(part) for part in command)
        if "Bob" in joined and "-c:v" in command and command[command.index("-c:v") + 1] != "copy":
            return LegacyCommandOutcome(1, "No NVENC capable devices found")
        return tool(command)

    run = PublicRun(
        monkeypatch, tool, readiness=readiness_for(target), runner=bob_refuses
    )
    code = run.run(folder)

    assert code == EXIT_STOPPED
    alif_final = folder / "Alif_20260105_231500.mp4"
    assert alif_final.is_file()
    assert not alif_clip.exists()
    assert bob_clip.is_file() and bob_clip.read_bytes() == b"clip bytes"
    assert not any(
        line.startswith(("LOST", "EMPTY", "COMPLETE"))
        for line in note_lines(folder)
    )
    notes = note_lines(folder)
    assert any(line.startswith("FIXED") and "Alif" in line for line in notes)
    assert not any(line.startswith("FIXED") and "Bob" in line for line in notes)


def test_completed_result_is_preserved_on_rerun(tmp_path, monkeypatch):
    tool = FakeRecordingTool()
    target = make_target("hevc_nvenc")
    run = PublicRun(monkeypatch, tool, readiness=readiness_for(target))
    folder, person = make_day(tmp_path)
    source = write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)
    tool.shapes[str(source)] = clip_normalizer.PictureShape(640, 480)
    assert run.run(folder) == EXIT_COMPLETE
    final = folder / DAY_FILE_NAME
    final_bytes = final.read_bytes()
    final_stat = final.stat()
    writes_after_first = len(video_commands(tool))
    commands_after_first = len(tool.commands)

    code = run.run(folder)

    assert code == EXIT_COMPLETE
    assert final.read_bytes() == final_bytes
    assert final.stat().st_mtime_ns == final_stat.st_mtime_ns
    # Nothing was rewritten or encoded again; only a read may have run.
    assert len(video_commands(tool)) == writes_after_first
    assert not any("-y" in cmd for cmd in tool.commands[commands_after_first:])
    assert note_lines(folder).count([l for l in note_lines(folder) if l.startswith("COMPLETE")][0]) == 1


# ---------------------------------------------------------------------------
# Wiring: lease, reboot, gate, help, ordinary behavior, automatic launch
# ---------------------------------------------------------------------------


def test_hardware_only_lease_requires_local_folder(tmp_path, monkeypatch):
    calls = []

    class Lease:
        def release(self):
            pass

    def acquire(path, require_local=False):
        calls.append((path, require_local))
        return Lease()

    monkeypatch.setattr(daily_cleanup.folder_lease, "acquire_folder_lease", acquire)
    monkeypatch.setattr(
        daily_cleanup, "_run_hand_run_under_lease", lambda *a, **kw: EXIT_COMPLETE
    )
    folder = tmp_path / DAY_FOLDER_NAME
    folder.mkdir()
    assert daily_cleanup.run_hand_run(str(folder), None, hardware_only=True) == EXIT_COMPLETE
    assert calls[-1][1] is True
    assert daily_cleanup.run_hand_run(str(folder), None) == EXIT_COMPLETE
    assert calls[-1][1] is False


def test_hardware_help_names_the_mode_and_no_saved_setting(capsys):
    parser = daily_cleanup.build_parser()
    parser.print_help()
    text = capsys.readouterr().out
    assert "--hardware-only" in text
    assert "proved physical GPU" in text
    assert "no software fallback" in text
    assert "no saved setting" in text


def test_ordinary_run_does_not_pass_hardware_arguments(tmp_path, monkeypatch):
    tool = FakeRecordingTool()
    run = PublicRun(monkeypatch, tool, readiness=readiness_for())
    monkeypatch.setattr(daily_cleanup, "hardware_probe", lambda _p: pytest.fail("ordinary run probed hardware"))
    folder, person = make_day(tmp_path)
    source = write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)
    # ordinary capability probe succeeds and its encoder trial uses fake tool
    monkeypatch.setattr(
        clip_normalizer,
        "probe_recording_tool",
        lambda *a, **kw: type("C", (), {"ready": True, "identity": "x", "encoder": None, "reason": "ready"})(),
    )
    code = daily_cleanup.main([str(folder)])
    assert code == EXIT_COMPLETE
    kwargs = run.engine_kwargs[-1]
    assert "hardware_only" not in kwargs
    assert "hardware_check" not in kwargs
    assert "hardware_pin" not in kwargs


def test_automatic_launch_never_adds_hardware_only(monkeypatch, tmp_path):
    captured = {}

    class FakeProcess:
        pass

    def fake_popen(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        return FakeProcess()

    monkeypatch.setattr(automator_main.subprocess, "Popen", fake_popen)
    folder = tmp_path / DAY_FOLDER_NAME
    folder.mkdir()
    automator_main.launch_cleanup_process(folder, program_path="daily_cleanup.py", interpreter="py", has_console=True)
    assert "--hardware-only" not in captured["command"]
    assert captured["command"][-1] == str(folder)


def test_contradictory_and_cpu_pins_are_bad_input(tmp_path, monkeypatch, capsys):
    fake = FakeProbe(readiness_for(make_target()))
    monkeypatch.setattr(daily_cleanup, "hardware_probe", lambda _p: fake)
    folder = tmp_path / DAY_FOLDER_NAME
    folder.mkdir()
    for pin in ("libx264", "libx265", "not_an_encoder"):
        assert daily_cleanup.main(["--hardware-only", "--encoder", pin, str(folder)]) == EXIT_BAD_INPUT
    assert fake.pins == []


# ---------------------------------------------------------------------------
# Builder binding audit and worker isolation seam
# ---------------------------------------------------------------------------


def test_every_video_builder_refuses_missing_or_mismatched_binding(tmp_path):
    target = make_target("hevc_nvenc")
    wrong = clip_normalizer.encoder_by_name("libx264")
    box = clip_normalizer.LANDSCAPE
    moment = clip_normalizer.CAPABILITY_CREATION_TIME
    builders = [
        lambda encoder, hardware: clip_normalizer.build_normalize_command(
            "in.mp4", "out.mp4", moment, encoder=encoder, hardware_target=hardware
        ),
        lambda encoder, hardware: clip_normalizer.build_single_clip_command(
            "in.mp4", "out.mp4", moment, encoder=encoder, box=box,
            shape=clip_normalizer.PictureShape(640, 480), hardware_target=hardware
        ),
        lambda encoder, hardware: clip_normalizer.build_copy_command(
            "in.mp4", "out.mp4", moment, box, encoder=encoder,
            hardware_target=hardware
        ),
        lambda encoder, hardware: clip_normalizer.build_black_picture_command(
            "ffmpeg", "in.mp4", "out.mp4", 10.0, moment, box,
            encoder=encoder, hardware_target=hardware
        ),
    ]
    for build in builders:
        command = build(target.encoder, target)
        assert "-c:v" in command
        assert command[command.index("-c:v") + 1] == "hevc_nvenc"
        for part in target.video_arguments():
            assert part in command
        with pytest.raises(clip_normalizer.HardwareBindingRefused):
            build(wrong, target)
        bad_target = object()
        with pytest.raises(clip_normalizer.HardwareBindingRefused):
            build(None, bad_target)
    with pytest.raises(clip_normalizer.HardwareBindingRefused):
        clip_normalizer.build_copy_command(
            "in.mp4", "out.mp4", moment, clip_normalizer.PORTRAIT,
            encoder=target.encoder, hardware_target=target
        )


def test_engine_refuses_unbound_or_mismatched_writer_before_spawning(tmp_path):
    tool = FakeRecordingTool()
    target = make_target("hevc_nvenc")
    folder, person = make_day(tmp_path)
    source = write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)
    engine = DayCleanup(
        str(folder),
        tool_path="ffmpeg",
        runner=tool,
        shape_reader=tool.shape,
        index_check=ready_index_check,
        recycle=FakeBin(),
        recycle_probe=lambda: None,
        free_space_bytes=lambda _f: 10 ** 13,
        disk_warn_bytes=1024 ** 2,
        disk_stop_bytes=1024,
        hardware_only=True,
        hardware_target=None,
    )
    box = clip_normalizer.LANDSCAPE
    with pytest.raises(clip_normalizer.HardwareBindingRefused):
        engine._build_copy_command(source, str(tmp_path / "out.mp4"), clip_normalizer.CAPABILITY_CREATION_TIME, box, encoder=None, sound=None)
    assert tool.commands == []

    engine._hardware_target = target
    wrong = clip_normalizer.encoder_by_name("libx264")
    with pytest.raises(clip_normalizer.HardwareBindingRefused):
        engine._build_copy_command(source, str(tmp_path / "out.mp4"), clip_normalizer.CAPABILITY_CREATION_TIME, box, encoder=wrong, sound=None)
    assert tool.commands == []

    black = engine._build_black_picture_command(
        source, str(tmp_path / "black.mp4"), 10.0,
        clip_normalizer.CAPABILITY_CREATION_TIME, box, None
    )
    assert "-init_hw_device" not in black
    assert black[black.index("-c:v") + 1] == "hevc_nvenc"
    assert "-gpu" in black and black[black.index("-gpu") + 1] == "0"


def test_staged_worker_does_not_publish_write_shared_note_or_dispose_originals(
    tmp_path, monkeypatch
):
    tool = FakeRecordingTool()
    target = make_target("hevc_nvenc")
    run = PublicRun(monkeypatch, tool, readiness=readiness_for(target))
    folder, person = make_day(tmp_path)
    source = write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)
    tool.shapes[str(source)] = clip_normalizer.PictureShape(640, 480)
    # Prepare a coordinator engine exactly as the public run does.
    coordinator = DayCleanup(
        str(folder),
        tool_path="ffmpeg",
        runner=tool,
        shape_reader=tool.shape,
        index_check=ready_index_check,
        recycle=run.bin,
        recycle_probe=lambda: None,
        free_space_bytes=lambda _f: 10 ** 13,
        disk_warn_bytes=1024 ** 2,
        disk_stop_bytes=1024,
        clock=run.clock.monotonic,
        sleep=run.clock.sleep,
        growth_check_seconds=0.0,
        hardware_only=True,
        hardware_target=target,
    )
    coordinator._note = DayNote(os.path.join(str(folder), DAY_NOTE_NAME))
    coordinator._note_start_count = 0
    coordinator._layout_day = cleanup_engine.recording_day_from_folder_name(folder.name)
    coordinator._folder_records = {}
    attempt = hardware_run.plan_group_attempt(
        coordinator, "Alif", [str(source)], [str(person)], attempt=1
    )
    outcome = hardware_run.run_group_attempt(attempt)
    try:
        assert outcome.result.handled is True
        assert outcome.staged is not None
        # Worker staged a file but published nothing, wrote no shared note,
        # and disposed of no Original.
        assert os.path.isfile(outcome.staged.staged_path)
        assert not (folder / DAY_FILE_NAME).exists()
        assert not (folder / DAY_NOTE_NAME).exists()
        assert source.is_file()
        assert run.bin.recycled == []
        assert not os.path.exists(attempt.note_dir)
    finally:
        if os.path.isfile(outcome.staged.staged_path):
            os.remove(outcome.staged.staged_path)

    second = hardware_run.plan_group_attempt(
        coordinator, "Alif", [str(source)], [str(person)], attempt=2
    )
    outcome2 = hardware_run.run_group_attempt(second)
    try:
        assert outcome2.staged is not None
        # Fresh attempt number gets a different scratch token and note folder.
        assert attempt.worker._run_token != second.worker._run_token
        assert attempt.note_dir != second.note_dir
    finally:
        if outcome2.staged and os.path.isfile(outcome2.staged.staged_path):
            os.remove(outcome2.staged.staged_path)
