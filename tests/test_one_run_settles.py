"""Tests for one run settling a day (locked decision D3).

A verdict about bytes is final in the run that decides it: ``LOST`` and
``EMPTY`` are written there, ``ATTEMPT`` means only that a machine fault
stopped the work before anything was decided, and a day that produced no unit at
all is settled — finished, with no day file and every Original kept exactly
where it lies.

Every scenario is driven through the same fakes the engine's other tests use: the
tool is scripted, the folder and the day note are what the assertions read, and
no test starts a process.
"""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import cleanup_engine
import config
from cleanup_engine import (
    DAY_NOTE_NAME,
    EMPTY_CLIP_NOTE,
    EXIT_COMPLETE,
    EXIT_STOPPED,
    NOTE_ATTEMPT,
    NOTE_EMPTY,
    NOTE_LOST,
    SETTLED_DAY_NOTE,
    DayNote,
)

from test_cleanup_engine import (
    DAY_FOLDER_NAME,
    REBUILD_VANISHES,
    FakeClock,
    FakeRecordingTool,
    joins_the_day,
    make_engine,
    note_lines,
    snapshot,
    summary_payloads,
    write_clip,
)
from test_empty_clips import write_empty_clip
from test_picture_rescue import write_voice_clip

# The one sentence `ATTEMPT` carries, spelled here so a wording test cannot pass
# by reading the implementation's own constant for the sentence it checks.
MACHINE_FAULT_SENTENCE = (
    "a machine fault stopped the work before anything was decided; a later run "
    "may try again"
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


def damage(tool, path, *, readable, declared, pieces, damaged_pieces=()):
    """Script one damaged Clip: its readable stretch, its declared length, its cut."""
    path = str(path)
    tool.damaged_clips.add(path)
    tool.prefixes[path] = readable
    tool.declared[path] = declared
    tool.cut_plan[path] = list(pieces)
    tool.cut_damage[path] = set(damaged_pieces)
    return path


def note_kinds(day_folder, kind):
    """Return every note line of *kind*."""
    return [line for line in note_lines(day_folder) if line.startswith(kind)]


def every_word(day_folder):
    """Return the note's whole text, for "this sentence appears nowhere" checks."""
    return "\n".join(note_lines(day_folder))


def builds_failing_runner(tool):
    """Return a runner whose day-file joins fail, and whose other jobs succeed."""
    real = tool.__call__

    def refuse_the_join(command):
        if joins_the_day(command):
            return cleanup_engine.clip_normalizer.CommandOutcome(1, "encoder failed")
        return real(command)

    return refuse_the_join


# ---------------------------------------------------------------------------
# One run covers the whole day
# ---------------------------------------------------------------------------

class TestOneRunCoversTheWholeDay:
    """Healing, copies, join, checks, promotion, recycling, disposal — one run."""

    def test_a_day_is_copied_joined_promoted_and_recycled_in_the_same_run(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        first = write_clip(
            person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0
        )
        second = write_clip(
            person, "Alif_260105_231000.mp4", tool, frames=300, seconds=10.0
        )
        stub = write_empty_clip(person, "Alif_260105_232000.mp4", tool)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert result.summary.merged == 1
        assert result.summary.complete is True
        assert (day_folder / "Alif_20260105_230000.mp4").is_file()
        # The same run did the rest of the day: the Originals are in the bin, the
        # empty Clip with them, and the emptied folder is gone.
        for path in (first, second, stub):
            assert not path.exists()
            assert (bin_folder / path.name).is_file()
        assert not person.exists()
        assert len(note_kinds(day_folder, "MERGED")) == 1
        assert len(note_kinds(day_folder, NOTE_EMPTY)) == 1
        assert "cleanup again" not in every_word(day_folder)


# ---------------------------------------------------------------------------
# A thin day is still a day (live), or refused (the other answer)
# ---------------------------------------------------------------------------

class TestTheThinDaySwitch:
    """`keep-going` builds from what was kept and says how much that is."""

    def test_a_day_that_keeps_less_than_half_is_built_and_says_how_much(
        self, day_folder, tool, bin_folder, clock, caplog
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        # Ten seconds were recorded and four could be kept: below the old floor,
        # which is exactly the day this answer builds anyway.
        damage(tool, source, readable=4.0, declared=10.0, pieces=[(120, 4.0)])

        caplog.set_level("INFO", logger="cleanup_engine")
        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert (day_folder / "Alif_20260105_231500.mp4").is_file()
        assert not person.exists()
        # The day says how much of the recording it keeps.
        said = " ".join(record.getMessage() for record in caplog.records)
        assert "keeps 4 s of the 10 s recorded" in said
        assert "missing=6" in summary_payloads(day_folder)[-1]
        assert len(note_kinds(day_folder, "SALVAGED")) == 1

    def test_the_refuse_thin_answer_restores_the_half_the_span_rule(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        damage(tool, source, readable=4.0, declared=10.0, pieces=[(120, 4.0)])
        before = snapshot(person)

        result = make_engine(
            day_folder, tool, bin_folder, clock, thin_days="refuse-thin"
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert not (day_folder / "Alif_20260105_231500.mp4").exists()
        assert snapshot(person) == before
        assert note_kinds(day_folder, "SALVAGED") == []
        assert len(result.summary.unfinished) == 1
        assert "at least half" in result.summary.unfinished[0]

    def test_an_unknown_word_means_the_live_answer(self, day_folder, tool, clock):
        engine = make_engine(day_folder, tool, None, clock, thin_days="sometimes")

        assert engine.thin_days == "keep-going"


# ---------------------------------------------------------------------------
# A day with no unit at all is settled
# ---------------------------------------------------------------------------

class TestADayWithNoUnitIsSettled:
    """Finished, one plain line, no day file, every Original where it lies."""

    def test_a_day_of_empty_clips_is_settled(
        self, day_folder, tool, bin_folder, clock, caplog
    ):
        person = day_folder / "Alif"
        person.mkdir()
        stub = write_empty_clip(person, "Alif_260105_232000.mp4", tool)
        tail = write_empty_clip(
            person,
            "Alif_260105_232200.mp4",
            tool,
            frames=0,
            seconds=33.29,
            picture=False,
        )

        caplog.set_level("INFO", logger="cleanup_engine")
        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        # No day file can be built, and none was invented: the top of the folder
        # holds no day file, and both Empty Clips are named once.
        assert not list(day_folder.glob("Alif_2*.mp4"))
        assert result.summary.fixed == 0 and result.summary.merged == 0
        assert len(note_kinds(day_folder, NOTE_EMPTY)) == 2
        # The one plain line is in the run's own trail and in the summary block.
        assert any(
            SETTLED_DAY_NOTE in record.getMessage() for record in caplog.records
        )
        assert result.summary.settled == 1
        assert SETTLED_DAY_NOTE in result.summary.settled_days[0]
        # The person counts as finished and the run never asks for another one.
        assert "(all finished)" in " ".join(note_lines(day_folder))
        assert result.summary.unfinished == ()
        assert "cleanup again" not in every_word(day_folder)
        assert "cleanup again" not in result.ending_line()
        # Nothing was sent to the bin: the Originals stay exactly where they lie.
        assert stub.is_file() and tail.is_file()
        assert list(bin_folder.iterdir()) == []

    def test_a_day_nothing_could_be_read_from_is_settled_and_its_verdict_written(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        broken = write_clip(
            person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        del tool.media[str(broken)]

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        # The verdict is final in the run that decided it, and the day is done.
        lost = note_kinds(day_folder, NOTE_LOST)
        assert len(lost) == 1 and "Alif_260105_231500.mp4" in lost[0]
        assert result.summary.settled == 1
        assert result.summary.fixed == 0 and result.summary.merged == 0
        assert broken.is_file()
        assert list(bin_folder.iterdir()) == []
        assert "cleanup again" not in every_word(day_folder)

    def test_a_settled_day_is_never_run_again(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        stub = write_empty_clip(person, "Alif_260105_232000.mp4", tool)
        make_engine(day_folder, tool, bin_folder, clock).run()

        before = len(tool.commands)
        again = make_engine(day_folder, tool, bin_folder, clock).run()

        assert again.exit_code == EXIT_COMPLETE
        assert tool.commands[before:] == []
        # Settled is read from the Clips themselves, so a resumed run still says
        # it without any mark in the note.
        assert again.summary.settled == 1
        assert stub.is_file()

    def test_the_note_carries_no_settled_mark(
        self, day_folder, tool, bin_folder, clock
    ):
        # A settled sentence would outlive the day it described: a later real Clip
        # would then be reported as settled while a day file exists. The note keeps
        # only what was decided about the Clips.
        person = day_folder / "Alif"
        person.mkdir()
        write_empty_clip(person, "Alif_260105_232000.mp4", tool)
        make_engine(day_folder, tool, bin_folder, clock).run()

        kinds = {
            line.split(None, 1)[0]
            for line in note_lines(day_folder)
            if line.split(None, 1)
        }
        assert "SETTLED" not in kinds
        assert NOTE_EMPTY in kinds

    def test_a_later_real_day_is_never_reported_settled(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_empty_clip(person, "Alif_260105_230000.mp4", tool)
        first = make_engine(day_folder, tool, bin_folder, clock).run()
        assert first.summary.settled == 1

        write_clip(person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0)
        second = make_engine(day_folder, tool, bin_folder, clock).run()

        assert second.exit_code == EXIT_COMPLETE, second.reason
        assert (day_folder / "Alif_20260105_231500.mp4").is_file()
        # A day with a day file is never settled, whatever an earlier run said.
        assert second.summary.settled == 0
        assert second.summary.settled_days == ()
        assert SETTLED_DAY_NOTE not in "\n".join(second.summary.report_lines())


# ---------------------------------------------------------------------------
# A verdict about bytes is final in the run that decides it
# ---------------------------------------------------------------------------

class TestAVerdictIsFinalInItsOwnRun:
    """`LOST` and `EMPTY` are written there, whatever happens to the day after."""

    def test_a_lost_verdict_survives_a_day_whose_file_cannot_be_built(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        broken = write_clip(
            person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0
        )
        del tool.media[str(broken)]
        write_clip(person, "Alif_260105_231000.mp4", tool, frames=300, seconds=10.0)
        write_clip(person, "Alif_260105_232000.mp4", tool, frames=300, seconds=10.0)

        result = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            runner=builds_failing_runner(tool),
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert not (day_folder / "Alif_20260105_230000.mp4").exists()
        # The build failed, but the bytes were already judged: the verdict stands
        # and the Clip keeps its place.
        assert len(note_kinds(day_folder, NOTE_LOST)) == 1
        assert broken.is_file()

    def test_a_lost_clip_is_never_worked_again_on_a_later_run(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        broken = write_clip(
            person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0
        )
        del tool.media[str(broken)]
        write_clip(person, "Alif_260105_231000.mp4", tool, frames=300, seconds=10.0)
        write_clip(person, "Alif_260105_232000.mp4", tool, frames=300, seconds=10.0)
        make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            runner=builds_failing_runner(tool),
        ).run()

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert engine.ladder_steps(broken) == ()
        assert len(note_kinds(day_folder, NOTE_LOST)) == 1
        assert (day_folder / "Alif_20260105_231000.mp4").is_file()

    def test_an_empty_verdict_survives_a_day_whose_file_cannot_be_built(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0)
        write_clip(person, "Alif_260105_231000.mp4", tool, frames=300, seconds=10.0)
        stub = write_empty_clip(person, "Alif_260105_232000.mp4", tool)

        result = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            runner=builds_failing_runner(tool),
        ).run()

        assert result.exit_code == EXIT_STOPPED
        empty = note_kinds(day_folder, NOTE_EMPTY)
        assert len(empty) == 1 and EMPTY_CLIP_NOTE in empty[0]
        assert "Alif_260105_232000.mp4" in empty[0]
        assert stub.is_file()

    def test_an_empty_verdict_survives_a_rescue_that_fails_later_in_the_run(
        self, day_folder, tool, bin_folder, clock
    ):
        # The Empty Clip is decided at the health read; the rescue of another
        # Clip of the same person fails afterwards. The verdict already reached
        # must be written anyway, because it is final in the run that decided it.
        person = day_folder / "Alif"
        person.mkdir()
        stub = write_empty_clip(person, "Alif_260105_230000.mp4", tool)
        voice = write_voice_clip(person, "Alif_260105_231500.mp4", tool)
        real = tool.__call__

        def rescue_fails(command):
            if (
                "color=c=black" in " ".join(command)
                and command[-1] != "-"
            ):
                raise OSError("the recording tool could not be started")
            return real(command)

        result = make_engine(
            day_folder, tool, bin_folder, clock, runner=rescue_fails
        ).run()

        assert result.exit_code == EXIT_STOPPED
        empty = note_kinds(day_folder, NOTE_EMPTY)
        assert len(empty) == 1 and stub.name in empty[0]
        assert stub.is_file()
        assert voice.is_file()
        # The rescue raised, so no black picture is claimed for that Clip.
        assert note_kinds(day_folder, "BLACK") == []


    def test_an_empty_clips_original_is_recycled_by_the_run_that_builds_the_day(
        self, day_folder, tool, bin_folder, clock
    ):
        # The Empty Clip is named (and so marked done) in a run whose day file
        # never passes. A later run treats it as done, so the recycle has to come
        # from the note, or that Original is stranded forever and the folder can
        # never end empty.
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0)
        write_clip(person, "Alif_260105_231000.mp4", tool, frames=300, seconds=10.0)
        stub = write_empty_clip(person, "Alif_260105_232000.mp4", tool)

        failed = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            runner=builds_failing_runner(tool),
        ).run()
        assert failed.exit_code == EXIT_STOPPED
        assert len(note_kinds(day_folder, NOTE_EMPTY)) == 1
        assert stub.is_file()
        assert list(bin_folder.iterdir()) == []

        second = make_engine(day_folder, tool, bin_folder, clock).run()

        assert second.exit_code == EXIT_COMPLETE, second.reason
        assert (day_folder / "Alif_20260105_230000.mp4").is_file()
        # The stranded Empty Original went with the day's other Originals, and
        # the emptied folder followed it.
        assert (bin_folder / stub.name).is_file()
        assert not person.exists()


# ---------------------------------------------------------------------------
# ATTEMPT means one thing: a machine fault decided nothing
# ---------------------------------------------------------------------------

class TestAttemptMeansAMachineFault:
    """A fault may be retried without limit, and it writes no verdict."""

    def test_a_stopped_index_tool_writes_the_one_attempt_sentence(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_225000.mp4", tool, frames=300, seconds=10.0)
        broken = write_clip(
            person, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0
        )
        del tool.media[str(broken)]
        tool.rebuilds[str(broken)] = REBUILD_VANISHES

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        attempts = note_kinds(day_folder, NOTE_ATTEMPT)
        assert len(attempts) == 2
        assert all(MACHINE_FAULT_SENTENCE in line for line in attempts)
        # A fault decides nothing: no verdict about any Clip's bytes.
        for kind in (NOTE_LOST, NOTE_EMPTY, "SALVAGED", "REBUILT"):
            assert note_kinds(day_folder, kind) == []

    def test_a_machine_fault_may_be_retried_without_limit(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_225000.mp4", tool, frames=300, seconds=10.0)
        broken = write_clip(
            person, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0
        )
        del tool.media[str(broken)]
        tool.rebuilds[str(broken)] = REBUILD_VANISHES

        for _ in range(3):
            assert (
                make_engine(day_folder, tool, bin_folder, clock).run().exit_code
                == EXIT_STOPPED
            )

        # Three faults did not spend a lifetime: the note says the same one thing
        # about each Clip, and the fourth run finishes the day.
        attempts = note_kinds(day_folder, NOTE_ATTEMPT)
        assert len(attempts) == 2
        assert all("later run may try again" in line for line in attempts)

        tool.rebuilds[str(broken)] = (300, 10.0)
        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert (day_folder / "Alif_20260105_225000.mp4").is_file()

    def test_a_clip_still_recording_is_a_fault_and_not_a_verdict(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        growing = write_clip(person, "Alif_260105_100000.mp4", tool)
        clock.on_sleep.append(lambda: growing.write_bytes(growing.read_bytes() + b"x"))

        result = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            max_wait_seconds=60.0,
            wait_poll_seconds=15.0,
        ).run()

        assert result.exit_code == EXIT_STOPPED
        attempts = note_kinds(day_folder, NOTE_ATTEMPT)
        assert len(attempts) == 1 and MACHINE_FAULT_SENTENCE in attempts[0]
        assert note_kinds(day_folder, NOTE_LOST) == []
        assert growing.is_file()

        clock.on_sleep.clear()
        again = make_engine(day_folder, tool, bin_folder, clock).run()

        assert again.exit_code == EXIT_COMPLETE, again.reason
        assert (day_folder / "Alif_20260105_100000.mp4").is_file()


# ---------------------------------------------------------------------------
# The setting and the hand run
# ---------------------------------------------------------------------------

class TestTheThinDaysSetting:
    """`CLEANUP_THIN_DAYS` reads two answers and falls back with a warning."""

    def test_the_setting_reads_both_answers_and_falls_back_with_a_warning(
        self, caplog
    ):
        assert config.parse_thin_days("keep-going") == "keep-going"
        assert config.parse_thin_days("KEEP-GOING") == "keep-going"
        assert config.parse_thin_days("  refuse-thin ") == "refuse-thin"
        with caplog.at_level("WARNING"):
            assert config.parse_thin_days("sometimes") == "keep-going"
        assert any("CLEANUP_THIN_DAYS" in line for line in caplog.text.splitlines())

    def test_the_hand_run_hands_its_setting_to_the_engine(self, monkeypatch):
        import daily_cleanup

        monkeypatch.setenv("CLEANUP_THIN_DAYS", "refuse-thin")
        assert daily_cleanup.thin_days_from_settings() == "refuse-thin"
        monkeypatch.delenv("CLEANUP_THIN_DAYS")
        assert daily_cleanup.thin_days_from_settings() == "keep-going"
