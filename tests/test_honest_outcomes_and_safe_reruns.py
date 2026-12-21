"""Ticket 07: honest outcomes and safe reruns through the real cleanup entry.

Every test here runs the real command-line entry (``daily_cleanup.main``) on a
disposable, validly dated Day Folder whose name ends in ``-20261106``.  Only the
recording tool, the recycle call, the drive and the clock are injected, exactly
as the hand-run entry's own tests do.  No private sample media or log is used.
"""
import logging
import os
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

import daily_cleanup
from core import cleanup_engine
from core import clip_normalizer
from core import test_seam
from core.cleanup_engine import (
    DAY_NOTE_NAME,
    EXIT_COMPLETE,
    EXIT_STOPPED,
    TEMP_PREFIX,
)

from test_cleanup_engine import (
    FakeBin,
    FakeClock,
    FakeRecordingTool,
    note_lines,
    ready_index_check,
    summary_block,
    summary_payloads,
    write_clip,
)

DAY_FOLDER_NAME = "Clips-20261106"
ALIF_CLIP = "Alif_261106_231500.mp4"
ALIF_DAY_FILE = "Alif_20261106_231500.mp4"
BILAL_FIRST = "Bilal_261106_230000.mp4"
BILAL_SECOND = "Bilal_261106_230200.mp4"
BILAL_DAY_FILE = "Bilal_20261106_230000.mp4"


class Ready:
    ready = True
    identity = "ffmpeg test build"
    encoder = None
    reason = "the recording tool 'ffmpeg' is ready."


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture(autouse=True)
def quiet_entry_logging(tmp_path, monkeypatch):
    log_path = tmp_path / "logs" / "cleanup.log"
    monkeypatch.setattr(daily_cleanup, "log_file_path", lambda: str(log_path))
    monkeypatch.setenv("CLEANUP_GATE", "off")
    monkeypatch.setenv("STREAMS_DISK_WARN_GB", "0.002")
    monkeypatch.setenv("STREAMS_DISK_STOP_GB", "0.001")
    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    root.handlers = []
    yield
    for handler in list(root.handlers):
        handler.close()
    root.handlers = saved_handlers
    root.setLevel(saved_level)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def bin_folder(tmp_path):
    folder = tmp_path / "recycle-bin"
    folder.mkdir()
    return folder


def day_folder_for(tmp_path):
    folder = tmp_path / DAY_FOLDER_NAME
    folder.mkdir()
    return folder


def bin_writer(bin_folder):
    def recycle(path):
        shutil.move(str(path), str(bin_folder / os.path.basename(str(path))))

    return recycle


def drive_entry(
    monkeypatch,
    tool,
    bin_folder,
    clock,
    *,
    runner=None,
    recycle=None,
    event_log=None,
):
    """Point the real hand-run entry at a scripted tool and a folder bin."""
    original = daily_cleanup.DayCleanup
    active_runner = runner or tool
    active_recycle = recycle or bin_writer(bin_folder)

    def recycle_wrapper(path):
        active_recycle(path)

    def build(*args, **kwargs):
        kwargs.setdefault("runner", active_runner)
        kwargs.setdefault("rebuild_runner", active_runner)
        kwargs.setdefault("shape_reader", tool.shape)
        kwargs.setdefault("capability_probe", lambda: Ready())
        kwargs.setdefault("index_check", ready_index_check)
        kwargs.setdefault("recycle", recycle_wrapper)
        kwargs.setdefault("recycle_probe", lambda: None)
        kwargs.setdefault("free_space_bytes", lambda folder: 10 ** 13)
        kwargs.setdefault("clock", clock.monotonic)
        kwargs.setdefault("sleep", clock.sleep)
        kwargs.setdefault("growth_check_seconds", 0.0)
        return original(*args, **kwargs)

    monkeypatch.setattr(daily_cleanup, "DayCleanup", build)


def _atrim_target(command):
    import re

    for argument in command:
        matched = re.search(r"atrim=end=([0-9.]+)", str(argument))
        if matched:
            return float(matched.group(1))
    raise AssertionError("the copy command named no sound end")


def short_copy_runner(tool, source_name, state):
    """Make the named Clip's copies end 2 frames early while *state* is on."""
    real = tool.__call__
    writes = []
    joins = []
    events = []

    def runner(command):
        outcome = real(command)
        if (
            outcome.return_code == 0
            and "-f" in command
            and command[command.index("-f") + 1] == "concat"
        ):
            list_path = command[command.index("-i") + 1]
            text = Path(list_path).read_text(encoding="utf-8")
            joins.append(
                [
                    line.strip()[len("file '"):-1].replace("/", os.sep)
                    for line in text.splitlines()
                    if line.strip().startswith("file '")
                ]
            )
        if (
            outcome.return_code == 0
            and "-filter_complex" in command
            and "-i" in command
            and "-y" in command
            and any("atrim=end=" in str(part) for part in command)
        ):
            source = command[command.index("-i") + 1]
            if os.path.basename(source) == source_name:
                output = command[-1]
                writes.append(list(command))
                target = _atrim_target(command)
                if state["short"]:
                    tool.sound_ends[output] = target - 2 / 30
                else:
                    tool.sound_ends[output] = target
        return outcome

    runner.writes = writes
    runner.joins = joins
    runner.events = events
    return runner


def _mixed_setup(tmp_path, tool):
    day_folder = day_folder_for(tmp_path)
    alif = day_folder / "Alif"
    alif.mkdir()
    alif_clip = write_clip(
        alif, ALIF_CLIP, tool, frames=300, seconds=10.0
    )
    bilal = day_folder / "Bilal"
    bilal.mkdir()
    first = write_clip(
        bilal, BILAL_FIRST, tool, frames=176, seconds=176 / 30, converted=176
    )
    second = write_clip(
        bilal, BILAL_SECOND, tool, frames=100, seconds=100 / 30, converted=100
    )
    return day_folder, alif, alif_clip, bilal, first, second


def test_mixed_outcome_then_safe_rerun_through_real_entry(
    tmp_path, monkeypatch, clock, bin_folder, capsys
):
    tool = FakeRecordingTool()
    day_folder, alif, alif_clip, bilal, first, second = _mixed_setup(tmp_path, tool)
    alif_bytes = alif_clip.read_bytes()
    first_bytes, second_bytes = first.read_bytes(), second.read_bytes()
    state = {"short": True}
    runner = short_copy_runner(tool, first.name, state)
    drive_entry(monkeypatch, tool, bin_folder, clock, runner=runner)

    first_code = daily_cleanup.main([str(day_folder)])
    first_printed = capsys.readouterr().out

    assert first_code == EXIT_STOPPED
    assert (day_folder / ALIF_DAY_FILE).is_file()
    assert not (day_folder / BILAL_DAY_FILE).exists()
    assert alif_clip.exists() is False
    assert (bin_folder / ALIF_CLIP).read_bytes() == alif_bytes
    assert first.read_bytes() == first_bytes
    assert second.read_bytes() == second_bytes
    assert not list(bilal.glob(TEMP_PREFIX + "*"))
    assert len(runner.writes) == 1
    assert runner.joins == []
    lines = note_lines(day_folder)
    assert any(line.startswith("FIXED") and ALIF_DAY_FILE in line for line in lines)
    assert not any(
        line.startswith(("FIXED", "MERGED", "RECYCLED"))
        and "Bilal" in line
        for line in lines
    )
    assert not any(
        line.startswith(("LOST", "EMPTY")) and "Bilal" in line for line in lines
    )
    block = "\n".join(summary_block(day_folder))
    assert "Unfinished:     Bilal:" in block
    assert BILAL_FIRST in block or "Bilal_261106_230000.mp4" in block
    assert "Fixed Copy check" in block
    assert (
        "the proved sound-end mismatch was held without writing a replacement"
        in block
    )
    assert "no sound rewrite was attempted and the join was not built" in block
    assert "reason_kind=equivalent_plan" in block
    assert "stage=Fixed Copy check" in block
    assert "route=retimed" in block
    assert "before picture end=5.866666" in block
    assert "before sound end=5.800000" in block
    assert "failed check=F4" in block
    assert "after one targeted rewrite" not in block
    assert "pictures in previously verified copies: 0" in block
    assert "no earlier Fixed Copy passed" in block
    assert "the failed Clip's own picture count is 176" in block
    assert "People:         2 (1 finished, 1 stopped)" in block
    assert "Day complete:   NO" in block
    assert "Bilal:" in first_printed

    # Repair the formerly refused person and rerun.  The finished person's
    # output and disposition records must be preserved; the refused person must
    # be proved under the final name before recording and disposing.
    state["short"] = False
    alif_bytes_after = (day_folder / ALIF_DAY_FILE).read_bytes()
    events = []
    order_tool = tool.__call__

    def observing_runner(command):
        sources = [
            command[index + 1]
            for index, argument in enumerate(command)
            if argument == "-i"
        ]
        if "-progress" in command and any(
            os.path.basename(source) == BILAL_DAY_FILE
            and not source.startswith(("anullsrc=", "color="))
            for source in sources
        ):
            events.append(
                (
                    "final_proof",
                    (day_folder / BILAL_DAY_FILE).is_file(),
                    any(
                        line.startswith(("FIXED", "MERGED"))
                        and BILAL_DAY_FILE in line
                        for line in note_lines(day_folder)
                    ),
                )
            )
        return runner(command)

    def observing_recycle(path):
        events.append(
            (
                "recycle",
                os.path.basename(str(path)),
                (day_folder / BILAL_DAY_FILE).is_file(),
                any(
                    line.startswith(("FIXED", "MERGED"))
                    and BILAL_DAY_FILE in line
                    for line in note_lines(day_folder)
                ),
            )
        )
        bin_writer(bin_folder)(path)

    drive_entry(
        monkeypatch,
        tool,
        bin_folder,
        clock,
        runner=observing_runner,
        recycle=observing_recycle,
    )
    capsys.readouterr()
    second_code = daily_cleanup.main([str(day_folder)])
    second_printed = capsys.readouterr().out

    assert second_code == EXIT_COMPLETE, second_printed
    assert (day_folder / ALIF_DAY_FILE).read_bytes() == alif_bytes_after
    final = day_folder / BILAL_DAY_FILE
    assert final.is_file()
    assert not first.exists() and not second.exists()
    assert (bin_folder / first.name).read_bytes() == first_bytes
    assert (bin_folder / second.name).read_bytes() == second_bytes
    # Independently read the finished output's own measured numbers.
    assert tool._lookup(tool.media, str(final)) == (276, pytest.approx(276 / 30))
    assert tool._lookup(tool.converted, str(final)) == 276
    assert tool._lookup(tool.sound_ends, str(final)) == pytest.approx(
        276 / 30 + cleanup_engine.SOUND_FRAME_SECONDS
    )
    from core import cleanup_checks

    independent = cleanup_checks.measure_file(
        "ffmpeg", str(final), tool, shape_reader=tool.shape
    )
    assert independent is not None
    assert independent.pictures == 276
    assert independent.sound_seconds == pytest.approx(
        276 / 30 + cleanup_engine.SOUND_FRAME_SECONDS
    )
    # Proof under the final name happened before the success record and before
    # every recycle; the recycle saw both and carried the done mark.
    final_proofs = [event for event in events if event[0] == "final_proof"]
    assert final_proofs
    assert all(event[1] is True and event[2] is False for event in final_proofs)
    first_recycle = next(
        index for index, event in enumerate(events) if event[0] == "recycle"
    )
    assert all(event[0] == "final_proof" for event in events[:first_recycle])
    recycles = [event for event in events if event[0] == "recycle"]
    assert recycles
    assert all(event[2] is True and event[3] is True for event in recycles)
    # One accurate current verdict, totals consistent, stale summary replaced.
    lines = note_lines(day_folder)
    assert len([l for l in lines if l.startswith("FIXED") and "Alif" in l]) == 1
    assert len([l for l in lines if l.startswith("MERGED") and "Bilal" in l]) == 1
    assert len([l for l in lines if l.startswith("RECYCLED") and "Bilal/" in l]) == 2
    assert len(summary_payloads(day_folder)) == 1
    payload = summary_payloads(day_folder)[0]
    assert "complete=yes" in payload
    assert "fixed=1" in payload
    assert "merged=1" in payload
    assert "skipped=0" in payload
    assert "recycled=3" in payload
    assert "people=2" in payload
    block = "\n".join(summary_block(day_folder))
    assert "Unfinished:" not in block
    assert "Files skipped:  0" in block
    assert "Day complete:   yes" in block
    assert "People:         2 (all finished)" in block

    # A further retry after success produces no duplicate output or disposition.
    bin_before = sorted(path.name for path in bin_folder.iterdir())
    files_before = sorted(
        str(path.relative_to(day_folder))
        for path in day_folder.rglob("*")
        if path.is_file()
    )
    commands_before = len(tool.commands)
    drive_entry(monkeypatch, tool, bin_folder, clock, runner=tool)
    capsys.readouterr()
    third_code = daily_cleanup.main([str(day_folder)])
    assert third_code == EXIT_COMPLETE
    assert sorted(path.name for path in bin_folder.iterdir()) == bin_before
    assert (
        sorted(
            str(path.relative_to(day_folder))
            for path in day_folder.rglob("*")
            if path.is_file()
        )
        == files_before
    )
    assert all("-y" not in command for command in tool.commands[commands_before:])
    assert len(summary_payloads(day_folder)) == 1
    payload = summary_payloads(day_folder)[0]
    assert "complete=yes" in payload
    assert "fixed=1" in payload
    assert "merged=1" in payload
    assert "recycled=3" in payload


def write_old_note(day_folder, lines):
    """Write a compatible old day note from exact record lines."""
    (day_folder / DAY_NOTE_NAME).write_text(
        "".join(line + "\n" for line in lines), encoding="utf-8"
    )


def record_line(kind, path="", detail=""):
    if kind in ("SUMMARY", "COMPLETE"):
        return f"{kind:<10}{detail}"
    text = f"{kind:<10}{path}"
    if detail:
        text += f"  {detail}"
    return text


def test_failed_final_proof_keeps_originals_and_retry_finishes_once(
    tmp_path, monkeypatch, clock, bin_folder, capsys
):
    tool = FakeRecordingTool()
    day_folder = day_folder_for(tmp_path)
    alif = day_folder / "Alif"
    alif.mkdir()
    source = write_clip(alif, ALIF_CLIP, tool, frames=300, seconds=10.0)
    original_bytes = source.read_bytes()
    final = day_folder / ALIF_DAY_FILE
    # An old compatible note with a stale unfinished summary and an old refusal.
    write_old_note(
        day_folder,
        [
            record_line("SKIPPED", ALIF_DAY_FILE, "an older run could not finish it"),
            record_line(
                "SUMMARY",
                detail="day=2026-11-06 people=1 fixed=0 merged=0 recycled=0 "
                "skipped=1 screen-clips=0 complete=no healed=0 missing=0 lost=0 "
                "promoted=0",
            ),
            record_line("SUMMARY", detail="Day complete:   NO - Alif was left unfinished"),
        ],
    )
    state = {"bad": True}
    real = tool.__call__

    def final_proof_fails(command):
        outcome = real(command)
        if (
            state["bad"]
            and outcome.return_code == 0
            and "-progress" not in command
            and "-show_entries" not in command
        ):
            if command and command[-1] != "-":
                tool.media[str(final)] = (250, 10.0)
                tool.converted[str(final)] = 250
        return outcome

    drive_entry(monkeypatch, tool, bin_folder, clock, runner=final_proof_fails)
    capsys.readouterr()
    first_code = daily_cleanup.main([str(day_folder)])
    first_printed = capsys.readouterr().out

    assert first_code == EXIT_STOPPED
    assert not final.exists()
    assert source.read_bytes() == original_bytes
    scratch = list(alif.glob(TEMP_PREFIX + "*" + ALIF_DAY_FILE))
    assert scratch
    lines = note_lines(day_folder)
    assert not any(
        line.startswith(("FIXED", "MERGED", "RECYCLED", "LOST", "EMPTY"))
        for line in lines
    )
    block = "\n".join(summary_block(day_folder))
    assert "Unfinished:     Alif:" in block
    assert ALIF_CLIP in block or ALIF_DAY_FILE in block
    assert "could not be read back where it now sits" in block
    assert "250" in block and "300" in block
    assert "Fixed Copy check" in block or "single-file day check" in block
    assert "check F1 at the Fixed Copy check" in block
    assert "clock basis: presentation clock" in block
    assert scratch[0].name in block
    assert "Day complete:   NO" in block
    assert "cleanup again" not in block.lower()
    assert len(summary_payloads(day_folder)) == 1
    assert "complete=no" in summary_payloads(day_folder)[0]
    assert "Alif" in first_printed

    # Retry immediately after the proof now answers honestly: this run's result
    # is proved under the final name, recorded as done, and the Original is
    # disposed of once. The older failed scratch stays untouched for the
    # existing age-based sweep (it is never an Original and never recycled).
    state["bad"] = False
    tool.media.pop(str(final), None)
    tool.converted.pop(str(final), None)
    drive_entry(monkeypatch, tool, bin_folder, clock, runner=final_proof_fails)
    capsys.readouterr()
    second_code = daily_cleanup.main([str(day_folder)])
    second_printed = capsys.readouterr().out

    assert second_code == EXIT_COMPLETE, second_printed
    assert final.is_file()
    assert tool._lookup(tool.media, str(final)) == (300, 10.0)
    assert not source.exists()
    assert (bin_folder / ALIF_CLIP).read_bytes() == original_bytes
    assert alif.is_dir()
    assert scratch[0].is_file()
    lines = note_lines(day_folder)
    assert len([l for l in lines if l.startswith("FIXED") and ALIF_DAY_FILE in l]) == 1
    assert len([l for l in lines if l.startswith("RECYCLED") and ALIF_CLIP in l]) == 1
    assert len(summary_payloads(day_folder)) == 1
    payload = summary_payloads(day_folder)[0]
    assert "complete=yes" in payload
    assert "fixed=1" in payload
    assert "recycled=1" in payload
    block = "\n".join(summary_block(day_folder))
    assert "Day complete:   yes" in block
    assert "Unfinished:" not in block
    # No stale unfinished summary line remains in the note.
    assert not any(
        line.startswith("SUMMARY") and "complete=no" in line
        for line in note_lines(day_folder)
    )
    # A further retry changes nothing and writes nothing.
    before_files = sorted(str(p.relative_to(day_folder)) for p in day_folder.rglob("*"))
    commands_before = len(tool.commands)
    drive_entry(monkeypatch, tool, bin_folder, clock, runner=final_proof_fails)
    assert daily_cleanup.main([str(day_folder)]) == EXIT_COMPLETE
    assert sorted(str(p.relative_to(day_folder)) for p in day_folder.rglob("*")) == before_files
    assert all("-y" not in command for command in tool.commands[commands_before:])


def test_a_failed_rewrite_write_is_reported_as_a_write_failure_through_entry(
    tmp_path, monkeypatch, clock, bin_folder, capsys
):
    tool = FakeRecordingTool()
    day_folder, alif, alif_clip, bilal, first, second = _mixed_setup(tmp_path, tool)
    writes = {"count": 0, "corrections": 0}
    original_copy_command = clip_normalizer.build_copy_command

    def legacy_first_copy(
        source_path, output_path, creation_time, box, **kwargs
    ):
        if os.path.basename(source_path) == first.name and kwargs.get("sound"):
            sound = kwargs["sound"]
            kwargs["sound"] = clip_normalizer.SoundFacts(
                sound.picture_seconds - 2 / 30,
                sound.has_usable_sound,
            )
        return original_copy_command(
            source_path, output_path, creation_time, box, **kwargs
        )

    monkeypatch.setattr(
        clip_normalizer, "build_copy_command", legacy_first_copy
    )
    real = tool.__call__

    def rewrite_write_fails(command):
        if any("atrim=start_sample=" in str(part) for part in command):
            writes["corrections"] += 1
            return test_seam.LegacyCommandOutcome(1, "disk full")
        outcome = real(command)
        if (
            outcome.return_code == 0
            and "-filter_complex" in command
            and "-i" in command
            and "-y" in command
            and any("atrim=end=" in str(part) for part in command)
            and os.path.basename(command[command.index("-i") + 1]) == first.name
        ):
            writes["count"] += 1
            tool.sound_ends[command[-1]] = _atrim_target(command)
        return outcome

    drive_entry(monkeypatch, tool, bin_folder, clock, runner=rewrite_write_fails)
    code = daily_cleanup.main([str(day_folder)])
    assert code == EXIT_STOPPED
    assert files_unchanged(first, second)
    block = "\n".join(summary_block(day_folder))
    # The one changed sample plan ran once; its failed write was reported as a
    # write failure and no join followed.
    assert writes["count"] == 1
    assert writes["corrections"] == 1
    assert "could not be written" in block
    assert "outcome=write_failed" in block
    assert "stage=Fixed Copy check" in block
    assert "failed check=F4" in block
    assert "join was not built" in block
    assert "no sound rewrite was attempted" not in block
    assert "Fixed Copy check" in block
    assert BILAL_FIRST in block
    assert "no earlier Fixed Copy passed" in block
    assert not any(
        line.startswith(("FIXED", "MERGED", "RECYCLED"))
        and "Bilal" in line
        for line in note_lines(day_folder)
    )


def files_unchanged(first, second):
    return first.read_bytes() == b"clip bytes" and second.read_bytes() == b"clip bytes"


def test_an_unverified_existing_destination_is_never_overwritten(
    tmp_path, monkeypatch, clock, bin_folder, capsys
):
    tool = FakeRecordingTool()
    day_folder, alif, alif_clip, bilal, first, second = _mixed_setup(tmp_path, tool)
    destination = day_folder / BILAL_DAY_FILE
    destination.write_bytes(b"unverified merged bytes")
    real = tool.__call__

    def wrong_copy(command):
        outcome = real(command)
        if "-filter_complex" in command and outcome.return_code == 0:
            source = command[command.index("-i") + 1]
            if os.path.basename(source) == first.name:
                tool.media[command[-1]] = (179, 179 / 30)
                tool.converted[command[-1]] = 179
                tool.sound_ends[command[-1]] = 179 / 30
        return outcome

    drive_entry(monkeypatch, tool, bin_folder, clock, runner=wrong_copy)
    code = daily_cleanup.main([str(day_folder)])
    assert code == EXIT_STOPPED
    # Existing person file is not readable as this day: it must stay byte for byte.
    assert destination.read_bytes() == b"unverified merged bytes"
    assert first.read_bytes() == b"clip bytes"
    assert second.read_bytes() == b"clip bytes"
    assert not any(
        line.startswith(("FIXED", "MERGED", "RECYCLED"))
        and "Bilal" in line
        for line in note_lines(day_folder)
    )
    block = "\n".join(summary_block(day_folder))
    assert BILAL_DAY_FILE in block
    assert "Unfinished:     Bilal:" in block
    assert not any(
        line.startswith(("LOST", "EMPTY")) and "Bilal" in line
        for line in note_lines(day_folder)
    )
    assert not (bin_folder / first.name).exists()
    assert not (bin_folder / second.name).exists()
    # Rerunning while the unproved destination remains still never overwrites.
    drive_entry(monkeypatch, tool, bin_folder, clock, runner=wrong_copy)
    assert daily_cleanup.main([str(day_folder)]) == EXIT_STOPPED
    assert destination.read_bytes() == b"unverified merged bytes"


def test_interruption_before_the_done_record_adopts_proved_output_once(
    tmp_path, monkeypatch, clock, bin_folder, capsys
):
    tool = FakeRecordingTool()
    day_folder, alif, alif_clip, bilal, first, second = _mixed_setup(tmp_path, tool)
    # State after a crash between moving the proved file to the top and writing
    # its done mark: the destination holds the complete merged output, the
    # Originals are all still present, and the old note has only a stale refusal.
    destination = day_folder / BILAL_DAY_FILE
    destination.write_bytes(b"merged picture")
    tool.media[str(destination)] = (276, 276 / 30)
    tool.converted[str(destination)] = 276
    tool.sound_ends[str(destination)] = 276 / 30 + cleanup_engine.SOUND_FRAME_SECONDS
    tool.shapes[str(destination)] = tool.shape(None, str(first))
    tool.codecs[str(destination)] = "h264"
    write_old_note(
        day_folder,
        [
            record_line("SKIPPED", BILAL_DAY_FILE, "the earlier run failed its copy"),
            record_line(
                "SUMMARY",
                detail="day=2026-11-06 people=2 fixed=0 merged=0 recycled=0 "
                "skipped=1 screen-clips=0 complete=no healed=0 missing=0 lost=0 "
                "promoted=0",
            ),
        ],
    )
    drive_entry(monkeypatch, tool, bin_folder, clock)
    code = daily_cleanup.main([str(day_folder)])
    assert code == EXIT_COMPLETE
    assert destination.read_bytes() == b"merged picture"
    assert not first.exists() and not second.exists()
    assert (bin_folder / first.name).is_file()
    assert (bin_folder / second.name).is_file()
    lines = note_lines(day_folder)
    assert len([l for l in lines if l.startswith("MERGED") and BILAL_DAY_FILE in l]) == 1
    assert len([l for l in lines if l.startswith("RECYCLED") and "Bilal/" in l]) == 2
    assert len(summary_payloads(day_folder)) == 1
    payload = summary_payloads(day_folder)[0]
    assert "complete=yes" in payload
    assert "merged=1" in payload
    assert "skipped=0" in payload
    block = "\n".join(summary_block(day_folder))
    assert "Unfinished:" not in block
    assert "Day complete:   yes" in block


def _voice_clip(folder, name, tool, *, seconds=5.01):
    path = write_clip(folder, name, tool, frames=0, seconds=seconds)
    tool.pictureless.add(str(path))
    tool.peaks[str(path)] = -20.0
    return path


def _shorten_built(tool, *, every):
    real = tool.__call__
    builds = []

    def runner(command):
        outcome = real(command)
        if (
            outcome.return_code == 0
            and "color=c=black" in " ".join(command)
            and command[-1] != "-"
        ):
            builds.append(list(command))
            output = command[-1]
            if every or len(builds) == 1:
                tool.sound_ends[output] = tool.sound_ends[output] - 0.0007
        return outcome

    runner.builds = builds
    return runner


def test_failed_rescue_write_and_refused_rescue_output_differ_through_entry(
    tmp_path, monkeypatch, clock, bin_folder, capsys
):
    # A failed write is a write failure, not a refused check.
    tool = FakeRecordingTool()
    write_root = tmp_path / "write"
    write_root.mkdir()
    day_folder = day_folder_for(write_root)
    alif = day_folder / "Alif"
    alif.mkdir()
    voice = _voice_clip(alif, ALIF_CLIP, tool)
    real = tool.__call__

    def rescue_write_fails(command):
        if "color=c=black" in " ".join(command) and command[-1] != "-":
            return test_seam.LegacyCommandOutcome(1, "encoder failed")
        return real(command)

    drive_entry(monkeypatch, tool, bin_folder, clock, runner=rescue_write_fails)
    code = daily_cleanup.main([str(day_folder)])
    assert code == EXIT_STOPPED
    assert voice.read_bytes() == b"clip bytes"
    block = "\n".join(summary_block(day_folder))
    assert "could not be written" in block
    assert "refused its own check" not in block
    assert "Alif" in block and ALIF_CLIP in block
    assert "Built Picture" in block
    assert "Day complete:   NO" in block

    # A written but refused rescue is a refusal, not a write failure, and it
    # does not promise that another run alone will fix it.
    other = tmp_path / "refused"
    other.mkdir()
    tool2 = FakeRecordingTool()
    day2 = day_folder_for(other)
    alif2 = day2 / "Alif"
    alif2.mkdir()
    voice2 = _voice_clip(alif2, ALIF_CLIP, tool2)
    runner2 = _shorten_built(tool2, every=True)
    drive_entry(monkeypatch, tool2, bin_folder, clock, runner=runner2)
    capsys.readouterr()
    code2 = daily_cleanup.main([str(day2)])
    assert code2 == EXIT_STOPPED
    assert voice2.read_bytes() == b"clip bytes"
    block2 = "\n".join(summary_block(day2))
    assert "written but refused its own check" in block2
    assert "could not be written" not in block2
    assert "after one targeted rewrite" in block2
    assert "Built Picture" in block2
    assert "check U4 at the Built Picture check" in block2
    assert "clock basis: presentation clock" in block2
    assert "cleanup again" not in block2.lower()
    assert "cleanup again" not in capsys.readouterr().out.lower()


def test_an_old_lost_verdict_keeps_its_original_and_is_excluded(
    tmp_path, monkeypatch, clock, bin_folder, capsys
):
    tool = FakeRecordingTool()
    day_folder = day_folder_for(tmp_path)
    carol = day_folder / "Carol"
    carol.mkdir()
    good = write_clip(carol, "Carol_261106_230000.mp4", tool, frames=300, seconds=10.0)
    lost = write_clip(carol, "Carol_261106_233000.mp4", tool, frames=300, seconds=10.0)
    lost_bytes = lost.read_bytes()
    write_old_note(
        day_folder,
        [
            record_line(
                "LOST",
                "Carol/Carol_261106_233000.mp4",
                "nothing in it could be read, so it was left untouched and nothing "
                "of it is in the day",
            ),
            record_line(
                "SUMMARY",
                detail="day=2026-11-06 people=1 fixed=0 merged=0 recycled=0 "
                "skipped=0 screen-clips=0 complete=no healed=0 missing=0 lost=1 "
                "promoted=0",
            ),
        ],
    )
    drive_entry(monkeypatch, tool, bin_folder, clock)
    commands_before = len(tool.commands)
    code = daily_cleanup.main([str(day_folder)])
    assert code == EXIT_COMPLETE
    final = day_folder / "Carol_20261106_230000.mp4"
    assert final.is_file()
    assert tool._lookup(tool.media, str(final)) == (300, 10.0)
    # The LOST Original is kept byte for byte and never decoded again.
    assert lost.read_bytes() == lost_bytes
    assert not good.exists()
    assert (bin_folder / good.name).is_file()
    assert not (bin_folder / lost.name).exists()
    # No second LOST line and no retry activity on the lost Clip.
    lines = note_lines(day_folder)
    assert len([l for l in lines if l.startswith("LOST")]) == 1
    block = "\n".join(summary_block(day_folder))
    assert "Day complete:   yes" in block
    assert "lost=1" in summary_payloads(day_folder)[0]
    assert "could not be read at all" in block
    # Rerun after success still keeps the lost Original and does not retry it.
    commands_after = len(tool.commands)
    drive_entry(monkeypatch, tool, bin_folder, clock)
    assert daily_cleanup.main([str(day_folder)]) == EXIT_COMPLETE
    assert lost.read_bytes() == lost_bytes
    assert len([l for l in note_lines(day_folder) if l.startswith("LOST")]) == 1
    new_commands = tool.commands[commands_after:]
    assert all(
        not (str(lost) in command)
        for command in new_commands
    )
    assert commands_before <= commands_after


def test_unavailable_final_proof_is_reported_unavailable_not_refused(
    tmp_path, monkeypatch, clock, bin_folder, capsys
):
    tool = FakeRecordingTool()
    day_folder = day_folder_for(tmp_path)
    alif = day_folder / "Alif"
    alif.mkdir()
    source = write_clip(alif, ALIF_CLIP, tool, frames=300, seconds=10.0)
    final = day_folder / ALIF_DAY_FILE
    real = tool.__call__

    def final_proof_unavailable(command):
        sources = [
            command[index + 1]
            for index, argument in enumerate(command)
            if argument == "-i"
        ]
        if (
            "-progress" in command
            and any(os.path.basename(src) == ALIF_DAY_FILE for src in sources)
        ):
            return test_seam.LegacyCommandOutcome(1, "timing read failed")
        return real(command)

    drive_entry(monkeypatch, tool, bin_folder, clock, runner=final_proof_unavailable)
    code = daily_cleanup.main([str(day_folder)])
    assert code == EXIT_STOPPED
    assert not final.exists()
    assert source.read_bytes() == b"clip bytes"
    block = "\n".join(summary_block(day_folder))
    assert "Unfinished:     Alif:" in block
    assert "unavailable" in block
    assert "Fixed Copy check" in block
    assert "cleanup again" not in block.lower()
    assert "rewritten once" not in block.lower()
    assert not any(
        line.startswith(("FIXED", "MERGED", "RECYCLED", "LOST", "EMPTY"))
        for line in note_lines(day_folder)
    )


def test_genuine_lost_on_current_run_stays_retained_and_excluded(
    tmp_path, monkeypatch, clock, bin_folder, capsys
):
    tool = FakeRecordingTool()
    day_folder = day_folder_for(tmp_path)
    carol = day_folder / "Carol"
    carol.mkdir()
    good = write_clip(carol, "Carol_261106_230000.mp4", tool, frames=300, seconds=10.0)
    broken = write_clip(carol, "Carol_261106_233000.mp4", tool, frames=300, seconds=10.0)
    broken_bytes = broken.read_bytes()
    del tool.media[str(broken)]
    # Use the test fake's own "rebuild writes nothing" sentinel.
    from test_cleanup_engine import REBUILD_WRITES_NOTHING

    tool.rebuilds[str(broken)] = REBUILD_WRITES_NOTHING
    drive_entry(monkeypatch, tool, bin_folder, clock)
    code = daily_cleanup.main([str(day_folder)])
    assert code == EXIT_COMPLETE
    assert broken.read_bytes() == broken_bytes
    assert not good.exists()
    assert (bin_folder / good.name).is_file()
    lines = note_lines(day_folder)
    assert len([l for l in lines if l.startswith("LOST") and broken.name in l]) == 1
    assert not any(l.startswith("EMPTY") for l in lines)
    # Rerun excludes the lost Original from all work and writes no second verdict.
    commands_before = len(tool.commands)
    drive_entry(monkeypatch, tool, bin_folder, clock)
    assert daily_cleanup.main([str(day_folder)]) == EXIT_COMPLETE
    assert broken.read_bytes() == broken_bytes
    assert len([l for l in note_lines(day_folder) if l.startswith("LOST")]) == 1
    assert all(
        not any(not arg.startswith(("anullsrc=", "color=")) and str(broken) == arg for arg in command)
        for command in tool.commands[commands_before:]
    )


def test_successful_targeted_repair_is_named_through_real_entry(
    tmp_path, monkeypatch, clock, bin_folder, capsys
):
    from core import cleanup_checks

    tool = FakeRecordingTool()
    day_folder = day_folder_for(tmp_path)
    alif = day_folder / "Alif"
    alif.mkdir()
    source = write_clip(alif, ALIF_CLIP, tool, frames=300, seconds=10.0)
    real = tool.__call__
    writes = []

    def clock_artifact_first_close(command):
        outcome = real(command)
        if (
            outcome.return_code == 0
            and "-c:v" in command
            and command[command.index("-c:v") + 1] == "copy"
            and "-y" in command
        ):
            writes.append(list(command))
            # The legacy offset read sees a negative sound start and refuses the
            # copy 12 ms early. Exact packet presentation clips the priming once
            # and proves both presented ends at 10.0 s, so the same bytes pass.
            tool.source_timings[command[-1]] = {
                "start_time": 0,
                "duration": 10,
                "video_start_time": 0,
                "video_duration": 10,
                "audio": (-0.012, 10.012),
            }
        return outcome

    drive_entry(
        monkeypatch, tool, bin_folder, clock, runner=clock_artifact_first_close
    )
    capsys.readouterr()
    code = daily_cleanup.main([str(day_folder)])
    printed = capsys.readouterr().out
    assert code == EXIT_COMPLETE, printed
    assert len(writes) == 1
    final = day_folder / ALIF_DAY_FILE
    assert final.is_file()
    assert not source.exists()
    fixed = [l for l in note_lines(day_folder) if l.startswith("FIXED")]
    assert len(fixed) == 1
    assert (
        "sound end proved on the exact native presentation timeline without a rewrite"
        in fixed[0]
    )
    assert "without a rewrite" in printed
    assert "old refusal was not confirmed" in printed
    merged = cleanup_checks.measure_file("ffmpeg", str(final), tool, shape_reader=tool.shape)
    assert merged is not None
    assert merged.pictures == 300
    assert merged.sound_seconds == pytest.approx(10.0, abs=1e-3)


def drive_real_entry(monkeypatch, bin_folder, clock):
    """Point the real hand-run entry at the real tool, keeping the folder bin."""
    original = daily_cleanup.DayCleanup

    def build(*args, **kwargs):
        kwargs.setdefault("capability_probe", lambda: Ready())
        kwargs.setdefault("index_check", ready_index_check)
        kwargs.setdefault("recycle", bin_writer(bin_folder))
        kwargs.setdefault("recycle_probe", lambda: None)
        kwargs.setdefault("free_space_bytes", lambda folder: 10 ** 13)
        kwargs.setdefault("clock", clock.monotonic)
        kwargs.setdefault("sleep", clock.sleep)
        kwargs.setdefault("growth_check_seconds", 0.0)
        return original(*args, **kwargs)

    monkeypatch.setattr(daily_cleanup, "DayCleanup", build)


FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")


def _make_real_clip(path, frames, color):
    import subprocess

    subprocess.run(
        [
            FFMPEG, "-v", "error", "-y",
            "-f", "lavfi",
            "-i", f"color=c={color}:s=1280x720:r=30:d={frames / 30 + 0.2}",
            "-f", "lavfi", "-i",
            f"sine=frequency=440:sample_rate=48000:duration={frames / 30}",
            "-frames:v", str(frames),
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", str(path),
        ],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _probe_video_frames(path):
    import subprocess

    completed = subprocess.run(
        [
            FFPROBE, "-v", "error", "-count_frames",
            "-select_streams", "v:0",
            "-show_entries", "stream=nb_read_frames",
            "-of", "default=noprint_wrappers=1:nokey=1", str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return int(completed.stdout.strip())


@pytest.mark.skipif(
    FFMPEG is None or FFPROBE is None,
    reason="ffmpeg and ffprobe are not on PATH",
)
def test_generated_media_mixed_outcome_and_retry_through_real_entry(
    tmp_path, monkeypatch, clock, bin_folder, capsys
):
    from core import clip_normalizer

    day_folder = day_folder_for(tmp_path)
    alif = day_folder / "Alif"
    alif.mkdir()
    alif_clip = alif / ALIF_CLIP
    _make_real_clip(alif_clip, 15, "red")
    bilal = day_folder / "Bilal"
    bilal.mkdir()
    first = bilal / BILAL_FIRST
    second = bilal / BILAL_SECOND
    _make_real_clip(first, 15, "green")
    _make_real_clip(second, 15, "blue")
    alif_bytes, first_bytes, second_bytes = (
        alif_clip.read_bytes(),
        first.read_bytes(),
        second.read_bytes(),
    )
    # An existing unverified file at Bilal's final name blocks promotion.
    destination = day_folder / BILAL_DAY_FILE
    destination.write_bytes(b"not a verified merged clip")
    clip_normalizer.reset_encoder_cache()
    drive_real_entry(monkeypatch, bin_folder, clock)
    capsys.readouterr()
    first_code = daily_cleanup.main([str(day_folder)])
    assert first_code == EXIT_STOPPED
    assert (day_folder / ALIF_DAY_FILE).is_file()
    assert _probe_video_frames(day_folder / ALIF_DAY_FILE) == 15
    assert not alif_clip.exists()
    assert destination.read_bytes() == b"not a verified merged clip"
    assert first.read_bytes() == first_bytes
    assert second.read_bytes() == second_bytes
    block = "\n".join(summary_block(day_folder))
    assert "Unfinished:     Bilal:" in block
    assert BILAL_DAY_FILE in block
    assert "Day complete:   NO" in block
    assert not any(
        line.startswith(("FIXED", "MERGED", "RECYCLED"))
        and "Bilal" in line
        for line in note_lines(day_folder)
    )

    destination.unlink()
    drive_real_entry(monkeypatch, bin_folder, clock)
    capsys.readouterr()
    second_code = daily_cleanup.main([str(day_folder)])
    assert second_code == EXIT_COMPLETE
    final = day_folder / BILAL_DAY_FILE
    assert final.is_file()
    assert _probe_video_frames(final) == 30
    assert not first.exists() and not second.exists()
    assert (bin_folder / first.name).read_bytes() == first_bytes
    assert (bin_folder / second.name).read_bytes() == second_bytes
    assert (bin_folder / ALIF_CLIP).read_bytes() == alif_bytes
    lines = note_lines(day_folder)
    assert len([l for l in lines if l.startswith("MERGED") and BILAL_DAY_FILE in l]) == 1
    assert len([l for l in lines if l.startswith("RECYCLED") and "Bilal/" in l]) == 2
    block = "\n".join(summary_block(day_folder))
    assert "Day complete:   yes" in block
    assert "Unfinished:" not in block
    payload = summary_payloads(day_folder)[0]
    assert "complete=yes" in payload and "skipped=0" in payload
