"""A ladder operation without a usable answer leaves its Clip undecided.

These tests drive the Windows ladder through the engine's fakes and inject a
vanished tool, an unclassified exit, an interrupted output and a failed rescue
read. Each fault must keep the Original, write a retryable ``ATTEMPT`` and no
``LOST`` / ``EMPTY`` / completion mark, and let an unaffected person finish.
"""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from core import bounded_capture
from core import cleanup_engine
from core import test_seam
from core.cleanup_engine import (
    ATTEMPT_REASON,
    EXIT_COMPLETE,
    EXIT_STOPPED,
    NOTE_ATTEMPT,
    NOTE_EMPTY,
    NOTE_LOST,
    TEMP_PREFIX,
)

from test_cleanup_engine import (
    DAY_FOLDER_NAME,
    SOUND_CORRUPT,
    FakeClock,
    FakeRecordingTool,
    make_engine,
    note_lines,
    write_clip,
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


def note_kinds(day_folder, kind):
    return [line for line in note_lines(day_folder) if line.startswith(kind)]


def is_picture_decode(command):
    return (
        "-progress" in command
        and "-map" in command
        and "0:v:0" in command
        and "-vf" not in command
        and "-vn" not in command
        and "-err_detect" not in command
        and "blackdetect" not in " ".join(command)
    )


def is_tolerant_read(command):
    return "-err_detect" in command


def is_cut(command):
    return "-f" in command and command[command.index("-f") + 1] == "segment"


def is_piece_picture_read(command):
    if not is_picture_decode(command):
        return False
    if "-i" not in command:
        return False
    source = os.path.basename(command[command.index("-i") + 1])
    return source.startswith(TEMP_PREFIX + "piece-")


def damage(tool, path, *, readable=10.0, pieces=None):
    path = str(path)
    tool.damaged_clips.add(path)
    tool.prefixes[path] = readable
    tool.declared[path] = media_seconds(tool, path)
    tool.cut_plan[path] = list(pieces or [(150, 5.0)])
    return path


def media_seconds(tool, path):
    facts = tool.media.get(str(path))
    return facts[1] if facts else 10.0


def assert_undecided(day_folder, clip):
    assert note_kinds(day_folder, NOTE_LOST) == []
    assert note_kinds(day_folder, NOTE_EMPTY) == []
    assert note_kinds(day_folder, "SALVAGED") == []
    assert note_kinds(day_folder, "REBUILT") == []
    attempts = note_kinds(day_folder, NOTE_ATTEMPT)
    assert attempts
    assert any(
        clip.name in line and ATTEMPT_REASON in line for line in attempts
    )
    assert clip.is_file()
    assert not any(
        name.name.startswith(TEMP_PREFIX) for name in clip.parent.iterdir()
    )


class TestUnclassifiedExit:
    def test_an_unclassified_health_read_keeps_the_clip_undecided(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        clip = write_clip(person, "Alif_260105_231500.mp4", tool)
        real = tool.__call__

        def runner(command):
            if is_picture_decode(command):
                return test_seam.LegacyCommandOutcome(7, "tool crashed oddly")
            return real(command)

        result = make_engine(
            day_folder, tool, bin_folder, clock, runner=runner
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert_undecided(day_folder, clip)
        detail = result.summary.unfinished[0]
        assert "picture decode" in detail
        assert "unrecognized status 7" in detail

        # The tool answers normally on a later run: the day finishes once.
        healthy = make_engine(day_folder, tool, bin_folder, clock).run()
        assert healthy.exit_code == EXIT_COMPLETE, healthy.reason
        assert (day_folder / "Alif_20260105_231500.mp4").is_file()

    def test_an_unclassified_tolerant_read_leaves_the_clip_undecided(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        clip = write_clip(person, "Alif_260105_231500.mp4", tool)
        damage(tool, clip)
        real = tool.__call__

        def runner(command):
            if is_tolerant_read(command):
                return test_seam.LegacyCommandOutcome(7, "tool crashed oddly")
            return real(command)

        result = make_engine(
            day_folder, tool, bin_folder, clock, runner=runner
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert_undecided(day_folder, clip)
        detail = result.summary.unfinished[0]
        assert "tolerant read" in detail
        assert "unrecognized status 7" in detail

    def test_an_unclassified_cut_leaves_the_clip_undecided(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        clip = write_clip(person, "Alif_260105_231500.mp4", tool)
        damage(tool, clip)
        real = tool.__call__

        def runner(command):
            if is_cut(command):
                return test_seam.LegacyCommandOutcome(7, "segmenter crashed")
            return real(command)

        result = make_engine(
            day_folder, tool, bin_folder, clock, runner=runner
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert_undecided(day_folder, clip)
        detail = result.summary.unfinished[0]
        assert "cut of" in detail
        assert "unrecognized status 7" in detail

    def test_an_unclassified_piece_check_leaves_the_clip_undecided(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        clip = write_clip(person, "Alif_260105_231500.mp4", tool)
        damage(tool, clip)
        real = tool.__call__

        def runner(command):
            if is_piece_picture_read(command):
                return test_seam.LegacyCommandOutcome(7, "piece decode crashed")
            return real(command)

        result = make_engine(
            day_folder, tool, bin_folder, clock, runner=runner
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert_undecided(day_folder, clip)
        assert "picture decode" in result.summary.unfinished[0]


class TestLaunchAndIncompleteFaults:
    def test_a_vanished_tool_at_the_tolerant_read_keeps_everything(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        clip = write_clip(person, "Alif_260105_231500.mp4", tool)
        damage(tool, clip)
        real = tool.__call__

        def runner(command):
            if is_tolerant_read(command):
                raise OSError("the tool vanished")
            return real(command)

        result = make_engine(
            day_folder, tool, bin_folder, clock, runner=runner
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert_undecided(day_folder, clip)
        assert "tolerant read" in result.summary.unfinished[0]

    def test_a_vanished_tool_at_the_cut_keeps_everything(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        clip = write_clip(person, "Alif_260105_231500.mp4", tool)
        damage(tool, clip)
        real = tool.__call__

        def runner(command):
            if is_cut(command):
                raise OSError("the tool vanished")
            return real(command)

        result = make_engine(
            day_folder, tool, bin_folder, clock, runner=runner
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert_undecided(day_folder, clip)
        assert "cut of" in result.summary.unfinished[0]

    def test_interrupted_output_on_the_health_read_is_a_fault(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        clip = write_clip(person, "Alif_260105_231500.mp4", tool)
        real = tool.__call__

        def runner(command):
            if is_picture_decode(command):
                return bounded_capture.CapturedOutcome(
                    return_code=0,
                    feed_complete=False,
                    diagnostic="frame=300\n",
                    diagnostic_truncated=False,
                    read_error="pipe broke",
                    facts=None,
                    stats=None,
                )
            return real(command)

        result = make_engine(
            day_folder, tool, bin_folder, clock, runner=runner
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert_undecided(day_folder, clip)
        assert "not complete" in result.summary.unfinished[0]

    def test_a_failed_required_rescue_read_does_not_become_empty_or_lost(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        clip = write_clip(person, "Alif_260105_231500.mp4", tool)
        tool.media[str(clip)] = (0, 10.0)
        tool.pictureless.add(str(clip))
        tool.peaks[str(clip)] = -20.0
        real = tool.__call__

        def runner(command):
            if (
                "-i" in command
                and "-progress" not in command
                and command[-1] != "-"
            ):
                raise OSError("the tool died reading the header")
            return real(command)

        result = make_engine(
            day_folder, tool, bin_folder, clock, runner=runner
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert_undecided(day_folder, clip)
        assert not any("color=c=black" in " ".join(c) for c in tool.commands)


class _RepairBase:
    def check_readiness(self):
        return cleanup_engine.Readiness(
            ready=True, lines=("Index rebuild: ready.",), problem=""
        )

    def can_rebuild(self):
        return True


class TestUnavailableRebuildAnswer:
    def test_a_rebuild_with_incomplete_output_leaves_the_clip_undecided(
        self, day_folder, tool, bin_folder, clock
    ):
        from core import index_rebuild

        person = day_folder / "Alif"
        person.mkdir()
        clip = write_clip(person, "Alif_260105_231500.mp4", tool)
        del tool.media[str(clip)]
        reference = write_clip(
            person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0
        )

        class CutShortRepair(_RepairBase):
            def rebuild(self, reference_path, broken_path, output_path):
                return index_rebuild.RebuildAttempt(
                    started=True, wrote=False, feed_complete=False
                )

        result = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            repair=CutShortRepair(),
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert_undecided(day_folder, clip)
        assert "index rebuild" in result.summary.unfinished[0]
        assert reference.is_file()

    def test_a_rebuild_that_raises_keeps_the_clip_undecided(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        clip = write_clip(person, "Alif_260105_231500.mp4", tool)
        del tool.media[str(clip)]
        write_clip(
            person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0
        )

        class VanishingRepair(_RepairBase):
            def rebuild(self, reference_path, broken_path, output_path):
                raise OSError("repair tool vanished")

        result = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            repair=VanishingRepair(),
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert_undecided(day_folder, clip)
        assert "index rebuild" in result.summary.unfinished[0]


class TestOtherPeopleCarryOn:
    def test_an_unaffected_person_finishes_while_one_clip_is_undecided(
        self, day_folder, tool, bin_folder, clock
    ):
        alif = day_folder / "Alif"
        alif.mkdir()
        hurt = write_clip(alif, "Alif_260105_231500.mp4", tool)
        damage(tool, hurt)
        bilal = day_folder / "Bilal"
        bilal.mkdir()
        write_clip(bilal, "Bilal_260105_230000.mp4", tool)
        real = tool.__call__

        def runner(command):
            if is_tolerant_read(command) and str(hurt) in command:
                return test_seam.LegacyCommandOutcome(11, "odd exit")
            return real(command)

        result = make_engine(
            day_folder, tool, bin_folder, clock, runner=runner
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert note_kinds(day_folder, NOTE_LOST) == []
        assert note_kinds(day_folder, NOTE_EMPTY) == []
        assert hurt.is_file()
        assert (day_folder / "Bilal_20260105_230000.mp4").is_file()
        assert len(result.summary.unfinished) == 1
        assert result.summary.unfinished[0].startswith("Alif:")
