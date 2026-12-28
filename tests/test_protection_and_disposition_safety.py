"""Protection of Originals and published day files through interruption and reruns.

Every test uses disposable temporary folders, the scripted recording tool, a
collecting recycle bin and the fake clock. No real recording is opened, moved or
recycled.
"""
import os
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from core import cleanup_engine
from core.cleanup_engine import (
    DAY_NOTE_NAME,
    EXIT_COMPLETE,
    EXIT_STOPPED,
    NOTE_EMPTY,
    TEMP_PREFIX,
)

from test_cleanup_engine import (
    DAY_FOLDER_NAME,
    FakeClock,
    FakeRecordingTool,
    make_engine,
    note_lines,
    summary_payloads,
    write_clip,
)
from test_exact_recovery import (
    receipt_payload,
    write_receipts,
)
from test_finish_leftover_originals import (
    DAY_FILE_NAME,
    CLIP_NAME,
    put_recorded_day_file,
)


@pytest.fixture
def day_folder(tmp_path):
    folder = tmp_path / DAY_FOLDER_NAME
    folder.mkdir()
    return folder


@pytest.fixture
def tool():
    return FakeRecordingTool()


@pytest.fixture
def bin_folder(tmp_path):
    folder = tmp_path / "recycle-bin"
    folder.mkdir()
    return folder


@pytest.fixture
def clock():
    return FakeClock()


def bin_names(bin_folder):
    return sorted(path.name for path in Path(bin_folder).iterdir())


def note_kinds(day_folder, kind):
    return [line for line in note_lines(day_folder) if line.startswith(kind)]


def note_text(day_folder):
    return "\n".join(note_lines(day_folder))


def test_a_changed_file_at_the_final_name_is_not_proved_recorded_or_rolled_back(
    day_folder, tool, bin_folder, clock
):
    person = day_folder / "Alif"
    person.mkdir()
    source = write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)
    final = day_folder / DAY_FILE_NAME
    real = tool.__call__
    replaced = []

    def runner(command):
        if (
            final.is_file()
            and not replaced
            and any(str(part) == str(final) for part in command)
        ):
            # Another program replaces the file at the final name after our
            # move but before the final proof. It even looks like the same day
            # to the media reader; physical identity still disagrees.
            replaced.append(str(final))
            final.write_bytes(b"replacement bytes")
            tool.media[str(final)] = (300, 10.0)
            tool.converted[str(final)] = 300
        return real(command)

    result = make_engine(
        day_folder, tool, bin_folder, clock, runner=runner
    ).run()

    assert result.exit_code == EXIT_STOPPED
    assert replaced
    assert final.read_bytes() == b"replacement bytes"
    assert source.read_bytes() == b"clip bytes"
    assert bin_names(bin_folder) == []
    assert note_kinds(day_folder, "FIXED") == []
    assert note_kinds(day_folder, "MERGED") == []
    assert note_kinds(day_folder, "RECYCLED") == []
    assert "not the file this run moved" in note_text(day_folder)


def test_missing_identity_of_the_built_file_stops_before_publication(
    monkeypatch, day_folder, tool, bin_folder, clock
):
    person = day_folder / "Alif"
    person.mkdir()
    source = write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)
    final = day_folder / DAY_FILE_NAME
    monkeypatch.setattr(cleanup_engine, "_quick_file_identity", lambda path: None)

    result = make_engine(day_folder, tool, bin_folder, clock).run()

    assert result.exit_code == EXIT_STOPPED
    assert not final.exists()
    assert source.read_bytes() == b"clip bytes"
    assert bin_names(bin_folder) == []
    assert note_kinds(day_folder, "FIXED") == []
    assert note_kinds(day_folder, "RECYCLED") == []
    assert "identity could not be read" in note_text(day_folder)


def test_missing_identity_at_the_final_name_blocks_rollback(
    monkeypatch, day_folder, tool, bin_folder, clock
):
    person = day_folder / "Alif"
    person.mkdir()
    source = write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)
    final = day_folder / DAY_FILE_NAME
    real_identity = cleanup_engine._quick_file_identity

    def final_identity_missing(path):
        if os.path.basename(str(path)) == final.name:
            return None
        return real_identity(path)

    monkeypatch.setattr(
        cleanup_engine, "_quick_file_identity", final_identity_missing
    )
    real = tool.__call__

    def failing_proof(command):
        outcome = real(command)
        if (
            final.is_file()
            and "-progress" not in command
            and "-show_entries" not in command
            and outcome.return_code == 0
        ):
            tool.media[str(final)] = (250, 10.0)
            tool.converted[str(final)] = 250
        return outcome

    result = make_engine(
        day_folder, tool, bin_folder, clock, runner=failing_proof
    ).run()

    assert result.exit_code == EXIT_STOPPED
    # Missing identity never authorizes moving unknown bytes back as scratch.
    assert final.read_bytes() == b"fixed copy"
    assert source.read_bytes() == b"clip bytes"
    assert bin_names(bin_folder) == []
    assert note_kinds(day_folder, "FIXED") == []
    assert note_kinds(day_folder, "RECYCLED") == []


def test_an_occupied_scratch_name_blocks_rollback(
    day_folder, tool, bin_folder, clock
):
    person = day_folder / "Alif"
    person.mkdir()
    source = write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)
    final = day_folder / DAY_FILE_NAME
    captured = []
    real = tool.__call__

    engine = make_engine(day_folder, tool, bin_folder, clock)
    original_temp = engine._day_temporary_path

    def remember_temp(folder, final_path):
        path = original_temp(folder, final_path)
        captured.append(path)
        return path

    engine._day_temporary_path = remember_temp

    def occupy_and_fail(command):
        if (
            final.is_file()
            and captured
            and any(str(part) == str(final) for part in command)
            and not Path(captured[0]).exists()
        ):
            Path(captured[0]).write_bytes(b"someone else's scratch")
            tool.media[str(final)] = (250, 10.0)
            tool.converted[str(final)] = 250
        return real(command)

    engine._run = occupy_and_fail
    engine._watch_run = occupy_and_fail
    result = engine.run()

    assert result.exit_code == EXIT_STOPPED
    assert final.read_bytes() == b"fixed copy"
    assert Path(captured[0]).read_bytes() == b"someone else's scratch"
    assert source.read_bytes() == b"clip bytes"
    assert bin_names(bin_folder) == []
    assert note_kinds(day_folder, "FIXED") == []


def test_interruption_after_the_move_before_recording_success_is_adopted_once(
    monkeypatch, day_folder, tool, bin_folder, clock
):
    person = day_folder / "Alif"
    person.mkdir()
    source = write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)
    final = day_folder / DAY_FILE_NAME
    original_append = cleanup_engine.DayNote.append
    state = {"fired": False}

    def interrupt_done_mark(self, record):
        if (
            not state["fired"]
            and record.kind == cleanup_engine.NOTE_FIXED
        ):
            state["fired"] = True
            raise KeyboardInterrupt()
        return original_append(self, record)

    monkeypatch.setattr(cleanup_engine.DayNote, "append", interrupt_done_mark)
    with pytest.raises(KeyboardInterrupt):
        make_engine(day_folder, tool, bin_folder, clock).run()

    assert final.is_file()
    assert final.read_bytes() == b"fixed copy"
    assert source.read_bytes() == b"clip bytes"
    assert bin_names(bin_folder) == []
    assert note_kinds(day_folder, "FIXED") == []

    monkeypatch.setattr(cleanup_engine.DayNote, "append", original_append)
    second = make_engine(day_folder, tool, bin_folder, clock).run()

    assert second.exit_code == EXIT_COMPLETE, second.reason
    assert final.read_bytes() == b"fixed copy"
    assert not source.exists()
    assert bin_names(bin_folder) == ["Alif", CLIP_NAME]
    assert len(note_kinds(day_folder, "FIXED")) == 1
    assert len(note_kinds(day_folder, "COMPLETE")) == 1
    assert len(note_kinds(day_folder, "RECYCLED")) == 1


def test_interruption_before_publication_keeps_originals_and_publishes_nothing(
    day_folder, tool, bin_folder, clock
):
    person = day_folder / "Alif"
    person.mkdir()
    source = write_clip(person, CLIP_NAME, tool, frames=300, seconds=10.0)
    final = day_folder / DAY_FILE_NAME
    real = tool.__call__

    def interrupt_build(command):
        if (
            "-progress" not in command
            and "-show_entries" not in command
            and command
            and os.path.basename(command[-1]).startswith(TEMP_PREFIX)
        ):
            raise KeyboardInterrupt()
        return real(command)

    with pytest.raises(KeyboardInterrupt):
        make_engine(
            day_folder, tool, bin_folder, clock, runner=interrupt_build
        ).run()

    assert not final.exists()
    assert source.read_bytes() == b"clip bytes"
    assert bin_names(bin_folder) == []
    assert note_kinds(day_folder, "FIXED") == []
    assert note_kinds(day_folder, "RECYCLED") == []


def test_a_partial_recycle_reports_confirmed_moves_and_keeps_the_remainder(
    day_folder, tool, bin_folder, clock
):
    person = day_folder / "Alif"
    person.mkdir()
    first = write_clip(
        person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0
    )
    stuck = write_clip(
        person, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0
    )

    def picky(path):
        if os.path.basename(str(path)) == stuck.name:
            raise OSError("the file is held open by another program")
        shutil.move(str(path), str(bin_folder / os.path.basename(str(path))))

    result = make_engine(
        day_folder, tool, bin_folder, clock, recycle=picky
    ).run()

    final = day_folder / "Alif_20260105_230000.mp4"
    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert final.read_bytes() == b"joined groups"
    assert stuck.read_bytes() == b"clip bytes"
    assert bin_names(bin_folder) == [first.name]
    recycled = note_kinds(day_folder, "RECYCLED")
    assert len(recycled) == 1 and first.name in recycled[0]
    assert any(
        line.startswith("SKIPPED")
        and stuck.name in line
        and "held open" in line
        for line in note_lines(day_folder)
    )

    rerun = make_engine(day_folder, tool, bin_folder, clock).run()
    assert rerun.exit_code == EXIT_COMPLETE, rerun.reason
    assert final.read_bytes() == b"joined groups"
    assert stuck.read_bytes() == b"clip bytes"
    assert bin_names(bin_folder) == [first.name]
    assert len(note_kinds(day_folder, "MERGED")) == 1
    assert len(note_kinds(day_folder, "FIXED")) == 0


def test_interrupted_partial_batch_without_note_marks_infers_no_move_and_keeps_subset(
    day_folder, tool, bin_folder, clock
):
    person = day_folder / "Alif"
    person.mkdir()
    first = write_clip(
        person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0
    )
    second = write_clip(
        person, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0
    )

    def interrupt_after_first_move(path):
        if os.path.basename(str(path)) == first.name:
            shutil.move(
                str(path), str(bin_folder / os.path.basename(str(path)))
            )
            raise KeyboardInterrupt()
        shutil.move(str(path), str(bin_folder / os.path.basename(str(path))))

    with pytest.raises(KeyboardInterrupt):
        make_engine(
            day_folder, tool, bin_folder, clock, recycle=interrupt_after_first_move
        ).run()

    final = day_folder / "Alif_20260105_230000.mp4"
    assert final.is_file()
    assert not first.exists()
    assert second.is_file()
    assert not any(
        line.startswith("RECYCLED") and first.name in line
        for line in note_lines(day_folder)
    )

    rerun = make_engine(day_folder, tool, bin_folder, clock).run()
    assert rerun.exit_code == EXIT_COMPLETE, rerun.reason
    assert final.read_bytes() == b"joined groups"
    assert second.read_bytes() == b"clip bytes"
    assert bin_names(bin_folder) == [first.name]
    assert len(note_kinds(day_folder, "MERGED")) == 1
    assert not any(
        line.startswith("RECYCLED") and first.name in line
        for line in note_lines(day_folder)
    )
    assert not any(
        line.startswith("RECYCLED") and second.name in line
        for line in note_lines(day_folder)
    )


def test_an_original_that_changes_after_selection_is_kept(
    day_folder, tool, bin_folder, clock, monkeypatch
):
    person = day_folder / "Alif"
    person.mkdir()
    first = write_clip(
        person,
        "Alif_260105_230000.mp4",
        tool,
        frames=300,
        seconds=10.0,
        content=b"first original contents",
    )
    second = write_clip(
        person,
        "Alif_260105_233000.mp4",
        tool,
        frames=300,
        seconds=10.0,
        content=b"second original content",
    )
    mutated = []
    real_identity = cleanup_engine.file_content_identity

    def recycle(path):
        if not mutated:
            mutated.append(str(second))

            def changed_identity(candidate):
                identity = real_identity(candidate)
                if (
                    Path(candidate) == second
                    and identity is not None
                    and isinstance(identity, dict)
                ):
                    identity = dict(identity)
                    if "sha256" in identity:
                        identity["sha256"] = "0" * 64
                return identity

            monkeypatch.setattr(
                cleanup_engine, "file_content_identity", changed_identity
            )
        shutil.move(str(path), str(bin_folder / os.path.basename(str(path))))

    result = make_engine(
        day_folder, tool, bin_folder, clock, recycle=recycle
    ).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert (bin_folder / first.name).is_file()
    assert second.read_bytes() == b"second original content"
    assert any(
        line.startswith("SKIPPED")
        and second.name in line
        and "changed after it was selected" in line
        for line in note_lines(day_folder)
    )
    assert not any(
        line.startswith("RECYCLED") and second.name in line
        for line in note_lines(day_folder)
    )


def test_old_empty_mark_with_a_same_path_replacement_is_kept(
    day_folder, tool, bin_folder, clock
):
    person = day_folder / "Alif"
    person.mkdir()
    replacement = write_clip(
        person,
        "Alif_260105_232000.mp4",
        tool,
        frames=300,
        seconds=10.0,
        content=b"real replacement clip",
    )
    write_clip(
        person,
        CLIP_NAME,
        tool,
        frames=300,
        seconds=10.0,
    )
    (day_folder / DAY_NOTE_NAME).write_text(
        f"{NOTE_EMPTY}  Alif/{replacement.name}  the Clip held nothing\n",
        encoding="utf-8",
    )

    result = make_engine(day_folder, tool, bin_folder, clock).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert (day_folder / DAY_FILE_NAME).is_file()
    assert replacement.read_bytes() == b"real replacement clip"
    assert bin_names(bin_folder) == [CLIP_NAME]
    assert person.is_dir()
    assert any(
        line.startswith("SKIPPED")
        and replacement.name in line
        and "could not be proved empty again" in line
        for line in note_lines(day_folder)
    )
    assert not any(
        line.startswith("RECYCLED") and replacement.name in line
        for line in note_lines(day_folder)
    )
    assert len(note_kinds(day_folder, "EMPTY")) == 1


def test_a_valid_recovery_record_disposes_its_same_name_stale_original(
    day_folder, tool, bin_folder, clock
):
    person = day_folder / "Alif"
    person.mkdir()
    source = write_clip(
        person, CLIP_NAME, tool, frames=300, seconds=10.0, content=b"old bytes"
    )
    put_recorded_day_file(day_folder, tool)
    with open(day_folder / "cleanup-day.txt", "a", encoding="utf-8") as note:
        note.write("RECYCLED  Alif/" + CLIP_NAME + "\n")
    write_receipts(
        day_folder,
        receipt_payload(
            day_folder,
            token="stale-same-name-token",
            person="Alif",
            final_name=DAY_FILE_NAME,
            originals=["Alif/" + CLIP_NAME],
        ),
    )

    result = make_engine(day_folder, tool, bin_folder, clock).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert not source.exists()
    assert not person.exists()
    assert bin_names(bin_folder) == ["Alif", CLIP_NAME]
    assert any(
        line.startswith("RECYCLED")
        and CLIP_NAME in line
        and "back in her folder" in line
        for line in note_lines(day_folder)
    )


def test_a_changed_same_name_stale_original_fails_a_recovery_record(
    day_folder, tool, bin_folder, clock
):
    person = day_folder / "Alif"
    person.mkdir()
    source = write_clip(
        person, CLIP_NAME, tool, frames=300, seconds=10.0, content=b"old bytes"
    )
    put_recorded_day_file(day_folder, tool)
    with open(day_folder / "cleanup-day.txt", "a", encoding="utf-8") as note:
        note.write("RECYCLED  Alif/" + CLIP_NAME + "\n")
    write_receipts(
        day_folder,
        receipt_payload(
            day_folder,
            token="changed-stale-token",
            person="Alif",
            final_name=DAY_FILE_NAME,
            originals=["Alif/" + CLIP_NAME],
        ),
    )
    info = os.stat(source)
    replacement = b"new bytes"
    assert len(replacement) == len(b"old bytes")
    source.write_bytes(replacement)
    os.utime(source, ns=(info.st_atime_ns, info.st_mtime_ns))

    result = make_engine(day_folder, tool, bin_folder, clock).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert source.read_bytes() == replacement
    assert bin_names(bin_folder) == []
    assert any(
        line.startswith("SKIPPED")
        and CLIP_NAME in line
        and "old record does not prove" in line
        for line in note_lines(day_folder)
    )
    assert not any(
        line.startswith("RECYCLED")
        and CLIP_NAME in line
        and "back in her folder" in line
        for line in note_lines(day_folder)
    )


def test_a_valid_recovery_record_refused_by_the_bin_reports_the_retained_file(
    day_folder, tool, bin_folder, clock
):
    person = day_folder / "Alif"
    person.mkdir()
    source = write_clip(
        person, CLIP_NAME, tool, frames=300, seconds=10.0, content=b"old bytes"
    )
    put_recorded_day_file(day_folder, tool)
    with open(day_folder / "cleanup-day.txt", "a", encoding="utf-8") as note:
        note.write("RECYCLED  Alif/" + CLIP_NAME + "\n")
    write_receipts(
        day_folder,
        receipt_payload(
            day_folder,
            token="refused-stale-token",
            person="Alif",
            final_name=DAY_FILE_NAME,
            originals=["Alif/" + CLIP_NAME],
        ),
    )

    def refuse(path):
        raise OSError("the file is held open by another program")

    result = make_engine(
        day_folder, tool, bin_folder, clock, recycle=refuse
    ).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert source.read_bytes() == b"old bytes"
    assert person.is_dir()
    assert bin_names(bin_folder) == []
    assert any(
        line.startswith("SKIPPED")
        and CLIP_NAME in line
        and "could not be moved to the recycle bin" in line
        for line in note_lines(day_folder)
    )


def test_an_eligible_timestamp_only_clip_still_builds_its_person_day(
    day_folder, tool, bin_folder, clock
):
    person = day_folder / "Alif"
    person.mkdir()
    clip = write_clip(
        person, "260105_231500.mp4", tool, frames=300, seconds=10.0
    )

    result = make_engine(day_folder, tool, bin_folder, clock).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    final = day_folder / DAY_FILE_NAME
    assert final.is_file()
    assert not clip.exists()
    assert not person.exists()
    assert bin_names(bin_folder) == sorted(["Alif", clip.name])
    assert note_kinds(day_folder, "FIXED") == [
        "FIXED     " + DAY_FILE_NAME + "  single-clip, 10.0 seconds"
    ]
