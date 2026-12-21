"""Ticket 07: correct one proved constituent Fixed Copy sound mismatch once.

Only injected measurements and disposable generated media are used.  The tests
drive the several-Clip route through the real Windows entry with a substitute
recycler, checking that one constituent can receive the shared sample-addressed
correction, that only independently approved copies are joined in order, that
the joined output and its final name receive exact joined D4, and that every
refused, held or failed correction keeps Originals and builds no join.
"""
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

from core import cleanup_checks
from core import cleanup_engine
from core import clip_normalizer
from core import test_seam
from core.clip_normalizer import PictureShape
from core.cleanup_engine import (
    DAY_NOTE_NAME,
    EXIT_COMPLETE,
    EXIT_STOPPED,
    TEMP_PREFIX,
)

from test_cleanup_engine import (
    DAY_FOLDER_NAME,
    FakeRecordingTool,
    make_engine,
    note_lines,
    snapshot,
    write_clip,
)
from test_several_clip_sound_recovery import (
    Clock,
    _generate_clip,
    _frame_rgb,
    _no_day_marks,
    _presented_ends,
    ready_index_check,
)


@pytest.fixture
def clock():
    return Clock()


def _two_clip_day(tmp_path, tool):
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    person = day_folder / "Alif"
    person.mkdir()
    first = write_clip(
        person, "Alif_260105_230000.mp4", tool, frames=176,
        seconds=176 / 30, converted=176,
    )
    second = write_clip(
        person, "Alif_260105_230200.mp4", tool, frames=100,
        seconds=100 / 30, converted=100,
    )
    return day_folder, person, first, second


def _legacy_target_command(command, target):
    new = []
    for part in command:
        text = str(part)
        if "apad=whole_dur=" in text or "atrim=end=" in text:
            text = re.sub(
                r"apad=whole_dur=[0-9.]+",
                f"apad=whole_dur={target}",
                text,
            )
            text = re.sub(
                r"atrim=end=[0-9.]+", f"atrim=end={target}", text
            )
        new.append(text)
    return new


def _is_copy_command(command):
    return (
        "-filter_complex" in command
        and "-i" in command
        and "-y" in command
        and any("atrim=end=" in str(part) for part in command)
    )


def _is_correction_command(command):
    return any("atrim=start_sample=" in str(part) for part in command)


def _is_concat_command(command):
    return (
        "-f" in command and command[command.index("-f") + 1] == "concat"
    )


def _packet_probe_target(command):
    if (
        "-show_entries" in command
        and "packet=" in command[command.index("-show_entries") + 1]
    ):
        return str(command[-1])
    return None


def _joined_inputs(list_path):
    text = Path(list_path).read_text(encoding="utf-8")
    return [
        line.strip()[len("file '"):-1].replace("/", os.sep)
        for line in text.splitlines()
        if line.strip().startswith("file '")
    ]


def _constituent_runner(
    tool,
    *,
    legacy_source=None,
    legacy_target="5.800000",
    fail_correction_write=False,
    fail_candidate_probe=False,
    correction_action=None,
    mutate_baseline=None,
    fail_final_probe=None,
):
    real = tool.__call__
    state = {
        "copy_writes": [],
        "correction_writes": [],
        "failing_correction_writes": 0,
        "joins": [],
        "joined_inputs": [],
        "candidate": None,
        "baseline_copies": [],
    }

    def runner(command):
        command = list(command)
        probe_target = _packet_probe_target(command)
        if fail_candidate_probe and state["candidate"] is not None:
            if probe_target == state["candidate"]:
                return test_seam.LegacyCommandOutcome(
                    1, "candidate packet read failed"
                )
        if fail_final_probe is not None and probe_target == str(fail_final_probe):
            return test_seam.LegacyCommandOutcome(
                1, "final packet read failed"
            )

        if _is_correction_command(command):
            state["failing_correction_writes"] += 1
            if fail_correction_write:
                return test_seam.LegacyCommandOutcome(
                    1, "the correction write failed"
                )
            state["candidate"] = command[-1]

        is_legacy_copy = False
        if (
            legacy_source is not None
            and _is_copy_command(command)
            and os.path.basename(command[command.index("-i") + 1])
            == os.path.basename(str(legacy_source))
        ):
            # Only the baseline write uses the legacy target; the sound source
            # read by the sample writer is never touched.
            command = _legacy_target_command(command, legacy_target)
            is_legacy_copy = True

        outcome = real(command)
        if outcome.return_code != 0:
            return outcome
        if _is_copy_command(command):
            output = command[-1]
            state["copy_writes"].append(list(command))
            if is_legacy_copy:
                state["baseline_copies"].append(output)
                tool.sound_ends[output] = float(legacy_target)
                if mutate_baseline is not None:
                    mutate_baseline(output, tool, command)
        elif _is_correction_command(command):
            output = command[-1]
            state["correction_writes"].append(list(command))
            if correction_action is not None:
                correction_action(output, tool, command)
        elif _is_concat_command(command):
            state["joins"].append(list(command))
            if "group-" not in os.path.basename(command[-1]):
                state["joined_inputs"].append(
                    _joined_inputs(command[command.index("-i") + 1])
                )
        return outcome

    runner.state = state
    return runner


def _engine_with_legacy_first_copy(
    day_folder,
    tool,
    bin_box,
    clock,
    first,
    runner,
    *,
    legacy_target="5.800000",
    **engine_kwargs,
):
    engine = make_engine(
        day_folder,
        tool,
        bin_box,
        clock,
        runner=runner,
        index_check=ready_index_check,
        **engine_kwargs,
    )
    original_build = engine._build_copy_command

    def legacy_build(source, output, moment, box, *, encoder, sound):
        command = original_build(
            source, output, moment, box, encoder=encoder, sound=sound
        )
        if os.path.basename(source) == first.name:
            command = _legacy_target_command(command, legacy_target)
        return command

    engine._build_copy_command = legacy_build
    return engine


def _assert_no_disposal(day_folder, first, second, bin_box):
    assert first.read_bytes() == b"clip bytes"
    assert second.read_bytes() == b"clip bytes"
    assert list(bin_box.iterdir()) == []
    assert not (day_folder / "Alif_20260105_230000.mp4").exists()
    assert _no_day_marks(day_folder) == []


# ---------------------------------------------------------------------------
# Fake-writer controls: one successful constituent correction and its guards
# ---------------------------------------------------------------------------


def test_fake_writer_corrects_one_constituent_once_and_joins_with_exact_proof(
    tmp_path, clock, caplog
):
    tool = FakeRecordingTool()
    day_folder, person, first, second = _two_clip_day(tmp_path, tool)
    bin_box = tmp_path / "recycle-bin"
    bin_box.mkdir()
    runner = _constituent_runner(tool, legacy_source=first)
    caplog.set_level("INFO", logger="core.cleanup_engine")

    result = _engine_with_legacy_first_copy(
        day_folder, tool, bin_box, clock, first, runner
    ).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert len(runner.state["copy_writes"]) == 2
    assert len(runner.state["correction_writes"]) == 1
    assert len(runner.state["joins"]) == 1
    final = day_folder / "Alif_20260105_230000.mp4"
    assert final.is_file()
    # All originals went to the substitute recycler only after final proof.
    assert not first.exists() and not second.exists()
    assert (bin_box / first.name).is_file()
    assert (bin_box / second.name).is_file()
    # The correction copied the baseline picture payloads and sent the one
    # changed copy first into the join.
    joined = runner.state["joined_inputs"][0]
    listed_names = [os.path.basename(path) for path in joined]
    assert any("sound-copy-01" in name for name in listed_names)
    assert any("copy-02" in name for name in listed_names)
    merged = [
        line for line in note_lines(day_folder) if line.startswith("MERGED")
    ]
    assert len(merged) == 1
    assert "sound rewritten once" in merged[0]
    assert "sample boundary 281600" in merged[0]
    assert "at the Fixed Copy check" in merged[0]
    assert "written_and_proved" in caplog.text
    assert "stage=Fixed Copy check" in caplog.text
    assert "route=retimed" in caplog.text
    assert "before picture end=" in caplog.text
    assert "before sound end=" in caplog.text
    assert "sound origin=0.000000 s" in caplog.text
    assert "trimmed real samples=" in caplog.text
    assert "added silence samples=" in caplog.text
    assert "exact F4" in caplog.text
    assert "exact joined D4" in caplog.text
    # Exact joined proof ran on both the staged joined file and final name.
    packet_targets = [
        _packet_probe_target(command)
        for command in tool.commands
        if _packet_probe_target(command)
    ]
    assert any("Alif_20260105_230000.mp4" in os.path.basename(t) and TEMP_PREFIX in os.path.basename(t) for t in packet_targets)
    assert str(final) in packet_targets
    # Only one correction ever ran; no unchanged retry followed it.
    assert len(
        [
            command for command in tool.commands
            if _is_correction_command(command)
        ]
    ) == 1


def test_fake_writer_failed_constituent_correction_write_blocks_join_and_keeps_originals(
    tmp_path, clock, caplog
):
    tool = FakeRecordingTool()
    day_folder, person, first, second = _two_clip_day(tmp_path, tool)
    bin_box = tmp_path / "recycle-bin"
    bin_box.mkdir()
    runner = _constituent_runner(
        tool, legacy_source=first, fail_correction_write=True
    )
    caplog.set_level("INFO", logger="core.cleanup_engine")

    result = _engine_with_legacy_first_copy(
        day_folder, tool, bin_box, clock, first, runner
    ).run()

    assert result.exit_code == EXIT_STOPPED
    assert runner.state["failing_correction_writes"] == 1
    assert runner.state["joins"] == []
    _assert_no_disposal(day_folder, first, second, bin_box)
    assert not any(TEMP_PREFIX in path for path in snapshot(day_folder))
    unfinished = result.summary.unfinished[0]
    assert "Fixed Copy check" in unfinished
    assert "sample-addressed sound correction could not be written" in unfinished
    assert "outcome=write_failed" in unfinished
    assert "join was not built" in unfinished
    assert "joined day check" not in unfinished
    assert "failed check=F4" in unfinished
    # One failed person result, one skipped event line, not duplicated.
    assert len(result.summary.unfinished) == 1
    assert len([line for line in note_lines(day_folder) if line.startswith("SKIPPED")]) == 1


def test_fake_writer_unavailable_constituent_replacement_proof_blocks_join(
    tmp_path, clock, caplog
):
    tool = FakeRecordingTool()
    day_folder, person, first, second = _two_clip_day(tmp_path, tool)
    bin_box = tmp_path / "recycle-bin"
    bin_box.mkdir()
    runner = _constituent_runner(
        tool, legacy_source=first, fail_candidate_probe=True
    )
    caplog.set_level("INFO", logger="core.cleanup_engine")

    result = _engine_with_legacy_first_copy(
        day_folder, tool, bin_box, clock, first, runner
    ).run()

    assert result.exit_code == EXIT_STOPPED
    assert len(runner.state["correction_writes"]) == 1
    assert runner.state["joins"] == []
    _assert_no_disposal(day_folder, first, second, bin_box)
    assert not any(TEMP_PREFIX in path for path in snapshot(day_folder))
    unfinished = result.summary.unfinished[0]
    assert "replacement proof was unavailable" in unfinished
    assert "outcome=proof_unavailable" in unfinished
    assert "not joined" in unfinished
    assert "stage=Fixed Copy check" in unfinished
    assert "joined day check" not in unfinished


def test_fake_writer_still_refused_constituent_replacement_blocks_join(
    tmp_path, clock, caplog
):
    tool = FakeRecordingTool()
    day_folder, person, first, second = _two_clip_day(tmp_path, tool)
    bin_box = tmp_path / "recycle-bin"
    bin_box.mkdir()

    def keep_it_short(output, fake, command):
        fake.sound_ends[output] = 5.8
        knob = fake._lookup(fake.source_timings, output) or {}
        knob["audio_start_time"] = 0
        knob["audio_duration"] = 5.8
        knob["audio"] = (0, 5.8)
        fake.source_timings[output] = knob

    runner = _constituent_runner(
        tool, legacy_source=first, correction_action=keep_it_short
    )
    caplog.set_level("INFO", logger="core.cleanup_engine")

    result = _engine_with_legacy_first_copy(
        day_folder, tool, bin_box, clock, first, runner
    ).run()

    assert result.exit_code == EXIT_STOPPED
    assert len(runner.state["correction_writes"]) == 1
    assert runner.state["joins"] == []
    _assert_no_disposal(day_folder, first, second, bin_box)
    assert not any(TEMP_PREFIX in path for path in snapshot(day_folder))
    unfinished = result.summary.unfinished[0]
    assert "still failed its replacement proof" in unfinished
    assert "outcome=replacement_refused" in unfinished
    assert "failed check=F4" in unfinished
    assert "not joined" in unfinished
    assert "joined day check" not in unfinished


@pytest.mark.parametrize(
    "mode,expected_check",
    [
        ("timing_drift", "replacement picture proof"),
        ("payload_change", "replacement picture proof"),
        ("sound_coverage", "replacement sound coverage"),
    ],
)
def test_fake_writer_constituent_replacement_must_match_picture_and_sound_facts(
    tmp_path, clock, caplog, mode, expected_check
):
    case = tmp_path / mode
    case.mkdir()
    tool = FakeRecordingTool()
    day_folder, person, first, second = _two_clip_day(case, tool)
    bin_box = case / "recycle-bin"
    bin_box.mkdir()

    def mutate(output, fake, command):
        knob = fake._lookup(fake.source_timings, output) or {}
        if mode == "timing_drift":
            # The count and span stay the same; the whole movie origin moves
            # by 5 ms, so exact picture timing must reject it against the
            # baseline even though the count matches.
            duration = knob.get("audio_duration", 5.866667)
            knob["start_time"] = 0.005
            knob["video_start_time"] = 0.005
            knob["audio_start_time"] = 0.005
            knob["audio"] = (0.005, duration)
            fake.source_timings[output] = knob
        elif mode == "payload_change":
            fake.picture_ids[output] = "a different ordered picture payload"
        else:
            # A late 30 ms tail still passes retimed F4, but runs past the
            # planned tail beyond the one explained sound frame.
            fake.sound_ends[output] = 5.896667
            knob["duration"] = 5.896667
            knob["audio_start_time"] = 0
            knob["audio_duration"] = 5.896667
            knob["audio"] = (0, 5.896667)
            fake.source_timings[output] = knob

    runner = _constituent_runner(
        tool, legacy_source=first, correction_action=mutate
    )
    caplog.set_level("INFO", logger="core.cleanup_engine")

    result = _engine_with_legacy_first_copy(
        day_folder, tool, bin_box, clock, first, runner
    ).run()

    assert result.exit_code == EXIT_STOPPED, mode
    assert len(runner.state["correction_writes"]) == 1, mode
    assert runner.state["joins"] == [], mode
    _assert_no_disposal(day_folder, first, second, bin_box)
    assert not any(TEMP_PREFIX in path for path in snapshot(day_folder))
    assert f"failed check={expected_check}" in result.summary.unfinished[0], mode
    assert "stage=Fixed Copy check" in result.summary.unfinished[0], mode


def test_fake_writer_another_failing_constituent_row_blocks_write(
    tmp_path, clock, caplog
):
    tool = FakeRecordingTool()
    day_folder, person, first, second = _two_clip_day(tmp_path, tool)
    bin_box = tmp_path / "recycle-bin"
    bin_box.mkdir()

    def break_box(output, fake, command):
        fake.shapes[output] = PictureShape(640, 480)

    runner = _constituent_runner(
        tool, legacy_source=first, mutate_baseline=break_box
    )
    caplog.set_level("INFO", logger="core.cleanup_engine")

    result = _engine_with_legacy_first_copy(
        day_folder, tool, bin_box, clock, first, runner
    ).run()

    assert result.exit_code == EXIT_STOPPED
    assert len(runner.state["copy_writes"]) == 1
    assert runner.state["correction_writes"] == []
    assert runner.state["joins"] == []
    _assert_no_disposal(day_folder, first, second, bin_box)
    unfinished = result.summary.unfinished[0]
    assert "also failed F6" in unfinished
    assert "no sound rewrite was attempted" in unfinished
    assert "reason_kind=other_required_row" in unfinished
    assert "failed check=F6" in unfinished
    assert "joined day check" not in unfinished


def test_fake_writer_constituent_disk_shortage_and_occupied_candidate_hold(
    tmp_path, clock, caplog
):
    # Disk shortage: enough to stay above the floor, not enough for baseline
    # and replacement together.
    disk_case = tmp_path / "disk"
    disk_case.mkdir()
    tool = FakeRecordingTool()
    day_folder, person, first, second = _two_clip_day(disk_case, tool)
    # Make the day folder contain larger Originals? The baseline copy path is
    # sized through the copy bytes on disk; inflate baseline copies.
    bin_box = disk_case / "recycle-bin"
    bin_box.mkdir()

    def inflate(output, fake, command):
        Path(output).write_bytes(b"x" * 1000)

    runner = _constituent_runner(
        tool, legacy_source=first, mutate_baseline=inflate
    )
    caplog.set_level("INFO", logger="core.cleanup_engine")
    result = _engine_with_legacy_first_copy(
        day_folder,
        tool,
        bin_box,
        clock,
        first,
        runner,
        free_space=lambda folder: 1400,
        disk_warn_bytes=100,
        disk_stop_bytes=10,
    ).run()
    assert result.exit_code == EXIT_STOPPED
    assert runner.state["correction_writes"] == []
    assert runner.state["joins"] == []
    assert "not enough free room" in caplog.text
    assert "reason_kind=disk_hold" in result.summary.unfinished[0]
    assert first.is_file() and second.is_file()
    assert list(bin_box.iterdir()) == []

    # Occupied distinct replacement path: ownership hold, no write, the
    # pre-existing file is untouched and never swept as owned scratch.
    occ_case = tmp_path / "occupied"
    occ_case.mkdir()
    tool = FakeRecordingTool()
    day_folder, person, first, second = _two_clip_day(occ_case, tool)
    bin_box = occ_case / "recycle-bin"
    bin_box.mkdir()
    holder = {}

    # The baseline copy path is <prefix>copy-01-<temporary day base>; the
    # candidate adds sound-copy-01 before the inner day name.
    def occupy_baseline(output, fake, command):
        name = os.path.basename(output)
        token = re.search(
            re.escape(TEMP_PREFIX) + r"([0-9a-f]{8})-", name
        ).group(1)
        base = name.split("copy-01-", 1)[1]
        inner_prefix = f"{TEMP_PREFIX}{token}-"
        if base.startswith(inner_prefix):
            base = base[len(inner_prefix):]
        candidate = os.path.join(
            os.path.dirname(output),
            f"{TEMP_PREFIX}{token}-sound-copy-01-{base}",
        )
        Path(candidate).write_bytes(b"someone else's file")
        holder["path"] = candidate

    runner = _constituent_runner(
        tool, legacy_source=first, mutate_baseline=occupy_baseline
    )
    result = _engine_with_legacy_first_copy(
        day_folder, tool, bin_box, clock, first, runner
    ).run()
    assert result.exit_code == EXIT_STOPPED
    assert runner.state["correction_writes"] == []
    assert runner.state["joins"] == []
    assert Path(holder["path"]).read_bytes() == b"someone else's file"
    assert "reason_kind=ownership_hold" in result.summary.unfinished[0]
    assert first.is_file() and second.is_file()
    assert list(bin_box.iterdir()) == []


def test_fake_writer_corrected_constituent_final_name_failure_rolls_back_and_holds(
    tmp_path, clock, caplog
):
    tool = FakeRecordingTool()
    day_folder, person, first, second = _two_clip_day(tmp_path, tool)
    bin_box = tmp_path / "recycle-bin"
    bin_box.mkdir()
    final = day_folder / "Alif_20260105_230000.mp4"
    runner = _constituent_runner(
        tool, legacy_source=first, fail_final_probe=final
    )
    caplog.set_level("INFO", logger="core.cleanup_engine")

    result = _engine_with_legacy_first_copy(
        day_folder, tool, bin_box, clock, first, runner
    ).run()

    assert result.exit_code == EXIT_STOPPED
    assert len(runner.state["correction_writes"]) == 1
    assert len(runner.state["joins"]) == 1
    assert not final.exists()
    assert first.read_bytes() == b"clip bytes"
    assert second.read_bytes() == b"clip bytes"
    assert list(bin_box.iterdir()) == []
    assert _no_day_marks(day_folder) == []
    # Only the positively identified published file was rolled back to free
    # owned scratch inside the person's folder.
    assert list(person.glob(TEMP_PREFIX + "*" + final.name))
    assert "final-name join proof failed" in caplog.text
    assert "no join repair was attempted" in caplog.text
    assert "final-name replacement proof" not in caplog.text


# ---------------------------------------------------------------------------
# Real generated-media gate through the actual Windows entry
# ---------------------------------------------------------------------------

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
needs_media = pytest.mark.skipif(
    FFMPEG is None or FFPROBE is None,
    reason="ffmpeg and ffprobe are not on PATH",
)


class _ShortFirstCopyMedia:
    """Build normal commands except the first copy's sound target is short."""

    def __init__(self, shortfall):
        self.shortfall = shortfall
        self.copy_sources = []

    def copy_command(
        self, source_path, output_path, creation_time, box, *, sound=None
    ):
        self.copy_sources.append(source_path)
        if len(self.copy_sources) == 1 and sound is not None:
            sound = clip_normalizer.SoundFacts(
                sound.picture_seconds - self.shortfall,
                sound.has_usable_sound,
            )
        return clip_normalizer.build_copy_command(
            source_path,
            output_path,
            creation_time,
            box,
            tool_path="ffmpeg",
            sound=sound,
        )

    def group_join_command(
        self,
        list_path,
        output_path,
        creation_time,
        *,
        allowed_root=None,
        allowed_paths=None,
    ):
        return clip_normalizer.build_group_join_command(
            list_path, output_path, creation_time, "ffmpeg", copyts=True
        )


def _generated_day(tmp_path, frame_list, colors):
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    person = day_folder / "Alif"
    person.mkdir()
    clips = []
    for index, (frames, color) in enumerate(zip(frame_list, colors)):
        path = person / f"Alif_260105_23{index:02d}00.mp4"
        _generate_clip(path, frames, color)
        clips.append(path)
    return day_folder, person, clips


def _generated_engine(
    day_folder,
    bin_box,
    media,
    runner=None,
    *,
    recycle=None,
):
    return cleanup_engine.DayCleanup(
        str(day_folder),
        index_check=ready_index_check,
        recycle=recycle
        or (
            lambda path: shutil.move(
                str(path), str(bin_box / os.path.basename(str(path)))
            )
        ),
        recycle_probe=lambda: None,
        free_space_bytes=lambda folder: 10 ** 12,
        growth_check_seconds=0.0,
        wait_poll_seconds=0.0,
        disk_warn_bytes=10 ** 6,
        disk_stop_bytes=1024,
        media=media,
        runner=runner,
    )


@needs_media
@pytest.mark.parametrize("group_limit", [20, 2])
def test_generated_constituent_correction_multi_group_clean_join_exact_final(
    tmp_path, group_limit, monkeypatch
):
    if group_limit == 2:
        monkeypatch.setattr(cleanup_engine, "MERGE_GROUP_MAX_CLIPS", 2)
    day_folder, person, clips = _generated_day(
        tmp_path, [60, 60, 60], ["red", "green", "blue"]
    )
    bin_box = tmp_path / "recycle-bin"
    bin_box.mkdir()
    clip_normalizer.reset_encoder_cache()
    media = _ShortFirstCopyMedia(2 / 30)
    real_runner = cleanup_engine.run_bounded_cleanup_command
    commands = {"copy": 0, "correction": 0, "join": 0, "group_join": 0}
    saved_joined = tmp_path / "joined-snapshot.mp4"

    def runner(command):
        outcome = real_runner(command)
        parts = list(command)
        if cleanup_engine.outcome_return_code(outcome) == 0:
            if _is_correction_command(parts):
                commands["correction"] += 1
            elif _is_copy_command(parts):
                commands["copy"] += 1
            elif _is_concat_command(parts):
                output = parts[-1]
                if "group-" in os.path.basename(output):
                    commands["group_join"] += 1
                else:
                    commands["join"] += 1
                    shutil.copyfile(output, str(saved_joined))
        return outcome

    result = _generated_engine(
        day_folder, bin_box, media, runner=runner
    ).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    final = day_folder / "Alif_20260105_230000.mp4"
    assert final.is_file()
    assert commands["copy"] == 3
    assert commands["correction"] == 1
    assert commands["join"] == 1
    if group_limit == 2:
        assert commands["group_join"] == 2
    else:
        assert commands["group_join"] == 0
    for clip in clips:
        assert not clip.exists()
        assert (bin_box / clip.name).is_file()
    merged = [
        line for line in note_lines(day_folder) if line.startswith("MERGED")
    ]
    assert len(merged) == 1
    assert "sound rewritten once" in merged[0]
    assert "sample boundary 96000" in merged[0]
    assert "at the Fixed Copy check" in merged[0]
    assert any(
        "exact joined D4" in message for message in result.messages
    )
    assert any("written_and_proved" in message for message in result.messages)
    # Picture order survived the constituent correction and the join.
    first_pixel = _frame_rgb(final, 0)
    middle_pixel = _frame_rgb(final, 60)
    last_pixel = _frame_rgb(final, 179)
    assert first_pixel[0] > first_pixel[2]
    assert middle_pixel[1] > middle_pixel[0] and middle_pixel[1] > middle_pixel[2]
    assert last_pixel[2] > last_pixel[0]
    # Exact presented joined endpoints pass at the final name, and the saved
    # staged join has the same natural ends.
    ends = _presented_ends(final)
    exact = cleanup_checks.read_exact_endpoints(
        FFMPEG,
        str(final),
        route=cleanup_checks.EXACT_ROUTE_JOINED,
        decoded_picture_count=180,
        decoded_picture_seconds=6.0,
        decoded_sound_seconds=ends["audio"],
        accepted_picture_count=180,
    )
    assert exact.available, exact.problem
    ok, reason, _note = cleanup_checks.judge_exact_sound_end(
        exact, early_microseconds=33334
    )
    assert ok, reason
    assert saved_joined.is_file()


@needs_media
def test_generated_constituent_replacement_proof_failure_disposes_nothing(
    tmp_path,
):
    day_folder, person, clips = _generated_day(
        tmp_path, [60, 45], ["red", "blue"]
    )
    bin_box = tmp_path / "recycle-bin"
    bin_box.mkdir()
    clip_normalizer.reset_encoder_cache()
    media = _ShortFirstCopyMedia(2 / 30)
    first, second = clips
    real_runner = cleanup_engine.run_bounded_cleanup_command
    state = {"candidate": None, "corrections": 0, "joins": 0}

    def runner(command):
        parts = list(command)
        probe_target = _packet_probe_target(parts)
        if state["candidate"] is not None and probe_target == state["candidate"]:
            return test_seam.LegacyCommandOutcome(
                1, "candidate packet read failed"
            )
        if _is_correction_command(parts):
            state["candidate"] = parts[-1]
            state["corrections"] += 1
        outcome = real_runner(parts)
        if cleanup_engine.outcome_return_code(outcome) == 0 and _is_concat_command(parts):
            state["joins"] += 1
        return outcome

    result = _generated_engine(
        day_folder, bin_box, media, runner=runner
    ).run()

    assert result.exit_code == EXIT_STOPPED
    assert state["corrections"] == 1
    assert state["joins"] == 0
    assert first.is_file() and second.is_file()
    assert first.read_bytes() != b"" and second.read_bytes() != b""
    assert list(bin_box.iterdir()) == []
    assert not (day_folder / "Alif_20260105_230000.mp4").exists()
    assert _no_day_marks(day_folder) == []
    assert not any(
        TEMP_PREFIX in path for path in snapshot(day_folder)
    )
    unfinished = result.summary.unfinished[0]
    assert "replacement proof was unavailable" in unfinished
    assert "stage=Fixed Copy check" in unfinished
    assert "joined day check" not in unfinished


@needs_media
def test_generated_corrected_constituent_final_name_failure_disposes_nothing(
    tmp_path, caplog
):
    caplog.set_level("ERROR", logger="core.cleanup_engine")
    day_folder, person, clips = _generated_day(
        tmp_path, [60, 45], ["red", "blue"]
    )
    bin_box = tmp_path / "recycle-bin"
    bin_box.mkdir()
    clip_normalizer.reset_encoder_cache()
    media = _ShortFirstCopyMedia(2 / 30)
    first, second = clips
    final = day_folder / "Alif_20260105_230000.mp4"
    real_runner = cleanup_engine.run_bounded_cleanup_command
    state = {"corrections": 0, "joins": 0}

    def runner(command):
        parts = list(command)
        probe_target = _packet_probe_target(parts)
        if probe_target == str(final):
            return test_seam.LegacyCommandOutcome(
                1, "final packet read failed"
            )
        if _is_correction_command(parts):
            state["corrections"] += 1
        outcome = real_runner(parts)
        if cleanup_engine.outcome_return_code(outcome) == 0 and _is_concat_command(parts):
            if "group-" not in os.path.basename(parts[-1]):
                state["joins"] += 1
        return outcome

    result = _generated_engine(
        day_folder, bin_box, media, runner=runner
    ).run()

    assert result.exit_code == EXIT_STOPPED
    assert state["corrections"] == 1
    assert state["joins"] == 1
    assert not final.exists()
    assert first.is_file() and second.is_file()
    assert list(bin_box.iterdir()) == []
    assert _no_day_marks(day_folder) == []
    # The failed final entry was rolled back to free owned scratch only.
    assert list(person.glob(TEMP_PREFIX + "*" + final.name))
    assert "final-name join proof failed" in caplog.text
    assert "no join repair was attempted" in caplog.text
