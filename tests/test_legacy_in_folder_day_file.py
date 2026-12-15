"""Tests for finished day files an older release left inside Person Folders.

Older releases wrote ``FIXED`` and ``MERGED`` with the person's folder in front
of the file name and left the finished day file there. Those records are still
done marks, and the file is the finished day, never an Original.

The current cleanup now gives them their proper home: the file moves to the top
of the Day Folder under its own name, its finished record is pointed at that new
home, and the emptied folder follows it to the recycle bin. When a finished day
file already sits at the top, the older in-folder copy goes to the bin as a
leftover instead of being mistaken for a stale Original.

Every test uses the same fakes as the engine's own tests: a scripted recording
tool, a recycle bin that is a folder, a fixed drive, and a clock that moves only
when the code sleeps.
"""
import os
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from core.cleanup_engine import (
    DAY_NOTE_NAME,
    EXIT_COMPLETE,
    EXIT_STOPPED,
)

from test_cleanup_engine import (
    DAY_FOLDER_NAME,
    FakeClock,
    FakeRecordingTool,
    make_engine,
    note_lines,
    only_reads,
    summary_payloads,
    write_clip,
)

FIXED_LINE = "FIXED"
MERGED_LINE = "MERGED"
RECYCLED_LINE = "RECYCLED"
SKIPPED_LINE = "SKIPPED"
PROMOTED_LINE = "PROMOTED"

DAY_FILE_NAME = "Alif_20260105_231500.mp4"
OTHER_OLD_NAME = "Alif_20260105_225900.mp4"
OLD_DETAIL = "single-clip, 10.0 seconds"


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


def write_note(day_folder, *lines):
    (day_folder / DAY_NOTE_NAME).write_text(
        "".join(line + "\n" for line in lines), encoding="utf-8"
    )


def note_kinds(day_folder, kind):
    return [line for line in note_lines(day_folder) if line.startswith(kind)]


def bin_names(bin_folder):
    return sorted(path.name for path in Path(bin_folder).iterdir())


def old_single_note(name=DAY_FILE_NAME, person="Alif"):
    return (
        f"FIXED     {person}/{name}  {OLD_DETAIL}",
        f"SILENCE   {person}/{name}  no sound was recorded, so its sound was "
        f"replaced by silence",
        f"RECYCLED  {person}/{name}",
    )


class TestAnOldInFolderDayFileIsPromoted:
    """A finished day left inside her folder moves to the top and the folder goes."""

    def test_old_single_clip_day_file_moves_to_the_top(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        legacy = person / DAY_FILE_NAME
        legacy.write_bytes(b"old finished day bytes")
        write_note(day_folder, *old_single_note())

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        top = day_folder / DAY_FILE_NAME
        assert top.is_file()
        assert top.read_bytes() == b"old finished day bytes"
        assert not person.exists()
        assert not legacy.exists()
        assert bin_names(bin_folder) == ["Alif"]
        # The old record now names the file at its real home, once.
        assert note_kinds(day_folder, FIXED_LINE) == [
            f"FIXED     {DAY_FILE_NAME}  {OLD_DETAIL}"
        ]
        # The file was only moved: nothing was rebuilt, re-encoded or removed.
        assert only_reads(tool.commands)
        assert any(
            line.startswith(PROMOTED_LINE)
            and DAY_FILE_NAME in line
            and "her folder is in the recycle bin" in line
            for line in note_lines(day_folder)
        )
        payload = summary_payloads(day_folder)[-1]
        assert "fixed=1" in payload
        assert "promoted=1" in payload
        assert "complete=yes" in payload

    def test_old_merged_day_file_moves_to_the_top(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        legacy = person / OTHER_OLD_NAME
        legacy.write_bytes(b"old merged day bytes")
        write_note(
            day_folder,
            f"RECYCLED  Alif/{OTHER_OLD_NAME}",
            f"RECYCLED  Alif/{DAY_FILE_NAME}",
            f"MERGED    Alif/{OTHER_OLD_NAME}  from 2 Clips, 20.0 seconds",
        )

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        top = day_folder / OTHER_OLD_NAME
        assert top.is_file()
        assert top.read_bytes() == b"old merged day bytes"
        assert not person.exists()
        assert bin_names(bin_folder) == ["Alif"]
        assert note_kinds(day_folder, MERGED_LINE) == [
            f"MERGED    {OTHER_OLD_NAME}  from 2 Clips, 20.0 seconds"
        ]
        payload = summary_payloads(day_folder)[-1]
        assert "merged=1" in payload
        assert "promoted=1" in payload

    def test_an_already_complete_day_reopens_to_finish_the_old_folder(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        legacy = person / DAY_FILE_NAME
        legacy.write_bytes(b"old finished day bytes")
        write_note(
            day_folder,
            *old_single_note(),
            "COMPLETE  2026-01-06T04:00:00",
        )

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert (day_folder / DAY_FILE_NAME).read_bytes() == b"old finished day bytes"
        assert not person.exists()
        assert bin_names(bin_folder) == ["Alif"]
        assert len(note_kinds(day_folder, "COMPLETE")) == 1
        assert "complete=yes" in summary_payloads(day_folder)[-1]

    def test_a_second_run_leaves_the_finished_day_alone(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        (person / DAY_FILE_NAME).write_bytes(b"old finished day bytes")
        write_note(day_folder, *old_single_note())
        first = make_engine(day_folder, tool, bin_folder, clock).run()
        assert first.exit_code == EXIT_COMPLETE, first.reason
        commands_before = len(tool.commands)

        second = make_engine(day_folder, tool, bin_folder, clock).run()

        assert second.exit_code == EXIT_COMPLETE, second.reason
        assert (day_folder / DAY_FILE_NAME).read_bytes() == b"old finished day bytes"
        assert only_reads(tool.commands[commands_before:])
        assert len(note_kinds(day_folder, FIXED_LINE)) == 1


class TestAnOldCopyBesideTheFinishedDay:
    """When the day file is already at the top, the old copy is the leftover."""

    def test_old_in_folder_day_file_goes_to_the_bin_not_the_top_copy(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        old = person / OTHER_OLD_NAME
        old.write_bytes(b"older day bytes")
        top = day_folder / DAY_FILE_NAME
        top.write_bytes(b"finished day bytes")
        write_note(
            day_folder,
            f"FIXED     {DAY_FILE_NAME}  {OLD_DETAIL}",
            f"FIXED     Alif/{OTHER_OLD_NAME}  from 2 Clips, 20.0 seconds",
            f"RECYCLED  Alif/{OTHER_OLD_NAME}",
        )

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert top.read_bytes() == b"finished day bytes"
        assert not old.exists()
        assert not person.exists()
        assert bin_names(bin_folder) == ["Alif", OTHER_OLD_NAME]
        assert (bin_folder / OTHER_OLD_NAME).read_bytes() == b"older day bytes"
        # It was cleared as an older finished day, never mislabelled as a stale
        # Original that merely came back.
        assert any(
            line.startswith(RECYCLED_LINE)
            and OTHER_OLD_NAME in line
            and "older finished day file" in line
            for line in note_lines(day_folder)
        )
        assert not any(
            "back in her folder after being recorded as handled" in line
            for line in note_lines(day_folder)
        )

    def test_a_refused_recycle_keeps_the_old_copy_and_the_folder(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        old = person / OTHER_OLD_NAME
        old.write_bytes(b"older day bytes")
        top = day_folder / DAY_FILE_NAME
        top.write_bytes(b"finished day bytes")
        write_note(
            day_folder,
            f"FIXED     {DAY_FILE_NAME}  {OLD_DETAIL}",
            f"FIXED     Alif/{OTHER_OLD_NAME}  from 2 Clips, 20.0 seconds",
            f"RECYCLED  Alif/{OTHER_OLD_NAME}",
        )

        def refuse_old(path):
            if path == str(old):
                raise OSError("the file is held open by another program")
            if os.path.isdir(path):
                shutil.rmtree(path)
            else:
                os.remove(path)

        result = make_engine(
            day_folder, tool, bin_folder, clock, recycle=refuse_old
        ).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert top.read_bytes() == b"finished day bytes"
        assert old.read_bytes() == b"older day bytes"
        assert person.is_dir()
        assert any(
            line.startswith(SKIPPED_LINE)
            and OTHER_OLD_NAME in line
            and "could not be moved to the recycle bin" in line
            for line in note_lines(day_folder)
        )


class TestAnOldDayFileThatCannotMove:
    """A name already taken is never overwritten and nothing is binned."""

    def test_a_taken_name_leaves_the_old_day_file_where_it_lies(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        legacy = person / DAY_FILE_NAME
        legacy.write_bytes(b"old finished day bytes")
        intruder = day_folder / DAY_FILE_NAME
        intruder.write_bytes(b"intruder bytes")
        write_note(day_folder, *old_single_note())

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        assert legacy.read_bytes() == b"old finished day bytes"
        assert intruder.read_bytes() == b"intruder bytes"
        assert person.is_dir()
        assert bin_names(bin_folder) == []
        assert any(
            line.startswith(SKIPPED_LINE)
            and "already taken at the top of the day folder" in line
            for line in note_lines(day_folder)
        )

        intruder.unlink()
        second = make_engine(day_folder, tool, bin_folder, clock).run()

        assert second.exit_code == EXIT_COMPLETE, second.reason
        assert (day_folder / DAY_FILE_NAME).read_bytes() == b"old finished day bytes"
        assert not person.exists()

    def test_report_only_touches_nothing(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        legacy = person / DAY_FILE_NAME
        legacy.write_bytes(b"old finished day bytes")
        write_note(day_folder, *old_single_note())

        result = make_engine(
            day_folder, tool, bin_folder, clock, leftover_originals="report-only"
        ).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert legacy.read_bytes() == b"old finished day bytes"
        assert person.is_dir()
        assert not (day_folder / DAY_FILE_NAME).exists()
        assert bin_names(bin_folder) == []
        assert only_reads(tool.commands)
