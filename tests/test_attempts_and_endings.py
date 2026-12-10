"""Tests for the counts that make the ladder terminate, and the endings they report.

Three numbers keep one run finite: seven steps for one Clip's ladder, two builds
for one person's day file, and one pass over each Person Folder. This file drives
all three through the same fakes the engine's other tests use, plus the three
endings the ladder's own verdict lands — nothing admitted, less than half kept,
and a second build still wrong — and the fault that ends a day without being one
of them.
"""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import clip_normalizer
from cleanup_engine import (
    EXIT_COMPLETE,
    EXIT_STOPPED,
    TEMP_PREFIX,
    ClipSteps,
    DayNote,
    LadderExhausted,
)

from test_cleanup_engine import (
    DAY_FOLDER_NAME,
    REBUILD_VANISHES,
    REBUILD_WRITES_NOTHING,
    FakeClock,
    FakeRecordingTool,
    make_engine,
    note_lines,
    snapshot,
    summary_payloads,
    write_clip,
)

# The note's kinds, spelled here so a wording test cannot pass by reading the
# implementation's own constant for the sentence it is checking.
SALVAGED_LINE = "SALVAGED"
LOST_LINE = "LOST"
REBUILT_LINE = "REBUILT"

# One build of the day's own file, recognised by the name it is written under:
# the cleanup's temporary prefix and the day file's own shape.
def is_a_day_build(command):
    """True for a command that writes the day's file under its temporary name."""
    if not command or "-progress" in command:
        return False
    name = os.path.basename(command[-1])
    if not name.startswith(TEMP_PREFIX):
        return False
    rest = name[len(TEMP_PREFIX):]
    if rest.startswith(("piece-", "silent-", "rebuilt-", "group-", "copy-")):
        return False
    parts = rest.split("_")
    if len(parts) < 3:
        return False
    return parts[-1].endswith(".mp4") and parts[-2].isdigit() and parts[-1][:6].isdigit()


# ---------------------------------------------------------------------------
# Fakes and helpers
# ---------------------------------------------------------------------------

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


def damage(tool, path, *, readable, declared, pieces, damaged_pieces=(), sound=None):
    """Script one damaged Clip: its readable stretch, its declared length, its cut."""
    path = str(path)
    tool.damaged_clips.add(path)
    tool.prefixes[path] = readable
    tool.declared[path] = declared
    tool.cut_plan[path] = list(pieces)
    tool.cut_damage[path] = set(damaged_pieces)
    if sound is not None:
        tool.cut_sounds_all[path] = sound
    return path


def tolerant_reads(tool):
    """Return the tolerant reads the ladder ran, in order."""
    return [
        command
        for command in tool.commands
        if "-err_detect" in command and "-progress" in command
    ]


def cuts(tool):
    """Return the cuts into pieces the ladder ran, in order."""
    return [
        command
        for command in tool.commands
        if "-f" in command and command[command.index("-f") + 1] == "segment"
    ]


def day_builds(tool):
    """Return every command that wrote the person's day file, in order."""
    return [command for command in tool.commands if is_a_day_build(command)]


def note_kinds(day_folder, kind):
    """Return every note line of *kind*."""
    return [line for line in note_lines(day_folder) if line.startswith(kind)]


def scratch_files(folder):
    """Return every file of the ladder's own scratch under *folder*."""
    return sorted(
        path
        for path in Path(folder).rglob("*")
        if path.is_file() and path.name.startswith(TEMP_PREFIX)
    )


def sources_of(command):
    """Return the files one build command reads, for "same pieces twice" checks."""
    return [
        command[position + 1]
        for position, argument in enumerate(command)
        if argument == "-i" and not command[position + 1].startswith("anullsrc=")
    ]


def clip_steps_with_every_step_used(path):
    """Return a step counter that has already taken all seven steps."""
    steps = ClipSteps("Alif", os.path.basename(str(path)))
    for rung in ("R0", "R1", "R4", "R1", "R2", "R3", "R5"):
        steps.enter(rung)
    return steps


# ---------------------------------------------------------------------------
# The seven steps of one Clip's ladder
# ---------------------------------------------------------------------------

class TestTheStepCount:
    """Every rung at most once, R1 twice only after a rebuild, seven in all."""

    def test_every_rung_runs_once_and_the_seventh_step_is_the_last(self):
        # The worst Clip the design can describe: health read, tolerant read,
        # rebuild, the single return to the tolerant read, the cut, the damaged
        # piece, and the drop.
        steps = ClipSteps("Alif", "a.mp4")
        for rung in ("R0", "R1", "R4", "R1", "R2", "R3"):
            steps.enter(rung)

        assert steps.count == 6
        steps.enter("R5")
        assert steps.count == 7
        assert steps.rungs == ("R0", "R1", "R4", "R1", "R2", "R3", "R5")
        with pytest.raises(LadderExhausted):
            steps.enter("R5")

    def test_a_second_tolerant_read_is_allowed_only_after_a_rebuild(self):
        early = ClipSteps("Alif", "a.mp4")
        early.enter("R0")
        early.enter("R1")

        with pytest.raises(LadderExhausted):
            early.enter("R1")

        after_a_rebuild = ClipSteps("Alif", "b.mp4")
        for rung in ("R0", "R1", "R4", "R1"):
            after_a_rebuild.enter(rung)

        assert after_a_rebuild.count == 4
        with pytest.raises(LadderExhausted):
            after_a_rebuild.enter("R1")

    def test_no_rung_but_the_return_is_ever_entered_twice(self):
        for rung in ("R2", "R3", "R4", "R5"):
            first = ClipSteps("Alif", "b.mp4")
            first.enter("R0")
            first.enter("R1")
            first.enter(rung)
            with pytest.raises(LadderExhausted):
                first.enter(rung)

    def test_the_counter_names_each_step_as_it_is_entered(self, caplog):
        caplog.set_level("DEBUG", logger="cleanup_engine")
        steps = ClipSteps("Alif", "Alif 2026-11-06 09-12-03.mp4")

        steps.enter("R0")
        steps.enter("R1")

        said = [record.getMessage() for record in caplog.records]
        assert any(
            'Alif: "Alif 2026-11-06 09-12-03.mp4" ladder step 1 of 7' in line
            for line in said
        )
        assert any("ladder step 2 of 7" in line and "R1" in line for line in said)


class TestTheStepCountOnARealLadder:
    """The engine's own ladder reports the steps it really took, in order."""

    def test_a_rotten_rebuild_takes_its_six_steps_in_that_order(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_225000.mp4", tool, frames=300, seconds=10.0)
        broken = write_clip(
            person, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0
        )
        del tool.media[str(broken)]
        # The rebuild lands but is still rotten, so R1 is entered once more; its
        # readable five seconds are cut into one clean piece and one empty one, so
        # the damaged-piece rung is the sixth step.
        tool.rebuilds[str(broken)] = (150, 5.0)
        tool.rebuild_damage.add(str(broken))
        rebuilt_output = person / (TEMP_PREFIX + "rebuilt-" + broken.name)
        tool.prefixes[str(rebuilt_output)] = 5.0
        tool.cut_plan[str(rebuilt_output)] = [(150, 5.0), (0, 0.0)]
        tool.declared[str(rebuilt_output)] = 5.0

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert engine.ladder_steps(broken) == ("R0", "R1", "R4", "R1", "R2", "R3")
        assert len(tolerant_reads(tool)) == 2

    def test_a_clip_that_never_opens_ends_with_the_drop_as_its_last_step(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        broken = write_clip(
            person, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0
        )
        del tool.media[str(broken)]
        tool.rebuilds[str(broken)] = REBUILD_WRITES_NOTHING

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        assert engine.ladder_steps(broken) == ("R0", "R1", "R4", "R5")

    def test_a_healthy_clip_takes_one_step_and_never_enters_the_ladder(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_231500.mp4", tool)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert engine.ladder_steps(source) == ("R0",)
        assert tolerant_reads(tool) == []
        assert cuts(tool) == []


# ---------------------------------------------------------------------------
# One pass over each Person Folder
# ---------------------------------------------------------------------------

class TestOnePassPerPersonFolder:
    """A folder is walked once per run, so no ladder can restart itself."""

    def test_asking_for_the_same_person_twice_in_one_run_is_refused(
        self, day_folder, tool, bin_folder, clock, caplog
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_231500.mp4", tool)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        first = engine.run()
        assert first.exit_code == EXIT_COMPLETE, first.reason

        caplog.set_level("INFO", logger="cleanup_engine")
        before = len(tool.commands)
        again = engine.finish_person("Alif", [str(source)])

        assert again.handled is False
        assert "once" in again.reason
        # Nothing was read, cut or built a second time.
        assert tool.commands[before:] == []
        said = [record.getMessage() for record in caplog.records]
        assert any("walked once" in line for line in said)

    def test_a_ladder_that_runs_out_of_steps_leaves_the_day_unfinished(
        self, day_folder, tool, bin_folder, clock, caplog
    ):
        # The guard is enforced, not decorative: when a Clip arrives with every
        # step already spent, the ladder refuses the next one, the person's day
        # ends unfinished, and nothing is written off.
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        damage(tool, source, readable=5.0, declared=10.0, pieces=[(150, 5.0)])
        before = snapshot(person)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        spent = clip_steps_with_every_step_used(source)
        engine._steps_for = lambda path, person_name="": spent

        caplog.set_level("INFO", logger="cleanup_engine")
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        assert snapshot(person) == before
        assert scratch_files(day_folder) == []
        assert note_kinds(day_folder, SALVAGED_LINE) == []
        assert note_kinds(day_folder, LOST_LINE) == []
        assert len(result.summary.unfinished) == 1
        assert "ran out of steps" in result.summary.unfinished[0]
        said = " ".join(record.getMessage() for record in caplog.records)
        assert "ran out of steps" in said


# ---------------------------------------------------------------------------
# At most two builds for one person's day
# ---------------------------------------------------------------------------

class TestTwoBuildsPerDay:
    """R6 runs once; a failed build is rebuilt once from the same admitted pieces."""

    def test_a_failed_first_build_is_rebuilt_once_from_the_same_piece(
        self, day_folder, tool, bin_folder, clock, caplog
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        damage(tool, source, readable=5.0, declared=5.0, pieces=[(150, 5.0)])
        real = tool.__call__
        refused = []

        def fail_the_first_build(command):
            if is_a_day_build(command) and not refused:
                real(command)
                refused.append(list(command))
                return clip_normalizer.CommandOutcome(1, "encoder failed")
            return real(command)

        caplog.set_level("INFO", logger="cleanup_engine")
        result = make_engine(
            day_folder, tool, bin_folder, clock, runner=fail_the_first_build
        ).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        builds = day_builds(tool)
        assert len(builds) == 2
        # The same piece, twice: the rebuild never heals the Clip again, so the
        # Clip is read once and cut once.
        assert sources_of(builds[0]) == sources_of(builds[1])
        assert len(cuts(tool)) == 1
        assert len(tolerant_reads(tool)) == 1
        assert len(note_kinds(day_folder, SALVAGED_LINE)) == 1
        said = " ".join(record.getMessage() for record in caplog.records)
        assert "build 1 of 2" in said
        assert "second build" in said

    def test_a_second_failing_build_gives_up_and_changes_nothing(
        self, day_folder, tool, bin_folder, clock, caplog
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        damage(tool, source, readable=5.0, declared=5.0, pieces=[(150, 5.0)])
        real = tool.__call__

        def refuse_every_build(command):
            if is_a_day_build(command):
                real(command)
                return clip_normalizer.CommandOutcome(1, "encoder failed")
            return real(command)

        before = snapshot(person)
        caplog.set_level("INFO", logger="cleanup_engine")
        result = make_engine(
            day_folder, tool, bin_folder, clock, runner=refuse_every_build
        ).run()

        assert result.exit_code == EXIT_STOPPED
        # Exactly two builds: the day never gets a third, and no day file is left
        # under the day's real name.
        assert len(day_builds(tool)) == 2
        assert not (person / "Alif_20260105_231500.mp4").exists()
        # Every Original stays exactly where it lies and none of the ladder's
        # scratch survives the ending.
        assert snapshot(person) == before
        assert scratch_files(day_folder) == []
        assert note_kinds(day_folder, SALVAGED_LINE) == []
        assert note_kinds(day_folder, LOST_LINE) == []
        assert result.summary.fixed == 0 and result.summary.merged == 0
        assert len(result.summary.unfinished) == 1
        assert "Alif" in result.summary.unfinished[0]
        said = " ".join(record.getMessage() for record in caplog.records)
        assert "second build" in said and "still failed" in said
        # The note states why, and it never claims the day is complete. No file
        # the run wrote is left as an empty day file either.
        lines = note_lines(day_folder)
        assert any("complete=no" in line for line in lines)
        assert not any(line.startswith("COMPLETE") for line in lines)
        assert all(path.stat().st_size > 0 for path in person.iterdir())

    def test_a_failed_merge_is_rebuilt_once_from_the_same_pieces(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        first = write_clip(
            person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0
        )
        hurt = write_clip(
            person, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0
        )
        damage(
            tool,
            hurt,
            readable=10.0,
            declared=10.0,
            pieces=[(150, 5.0), (150, 5.0)],
            damaged_pieces={1},
        )
        real = tool.__call__
        refused = []

        def fail_the_first_merge(command):
            if is_a_day_build(command) and not refused:
                real(command)
                refused.append(list(command))
                return clip_normalizer.CommandOutcome(1, "encoder failed")
            return real(command)

        result = make_engine(
            day_folder, tool, bin_folder, clock, runner=fail_the_first_merge
        ).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert result.summary.merged == 1
        builds = day_builds(tool)
        assert len(builds) == 2
        # The piece a check threw out stays out of both builds, and the second
        # build holds exactly the pieces the first one did.
        assert sources_of(builds[0]) == sources_of(builds[1])
        dropped = person / (TEMP_PREFIX + "piece-001-" + hurt.name)
        for command in builds:
            assert str(dropped) not in command
        assert len(note_kinds(day_folder, SALVAGED_LINE)) == 1


# ---------------------------------------------------------------------------
# The coverage floor: a day that keeps less than half is given up
# ---------------------------------------------------------------------------

class TestTheCoverageFloor:
    """A day that keeps less than half of what was recorded is not a day."""

    def test_less_than_half_kept_gives_up_without_a_day_file(
        self, day_folder, tool, bin_folder, clock, caplog
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        # Ten seconds were recorded; the cut can keep four of them, and the rot
        # takes the rest. Four of ten is below the floor.
        damage(tool, source, readable=4.0, declared=10.0, pieces=[(120, 4.0)])
        before = snapshot(person)

        caplog.set_level("INFO", logger="cleanup_engine")
        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        assert not (person / "Alif_20260105_231500.mp4").exists()
        # Nothing else changed: no build was even tried, no mark, no scratch, and
        # the Original is exactly where it lies.
        assert day_builds(tool) == []
        assert snapshot(person) == before
        assert scratch_files(day_folder) == []
        assert note_kinds(day_folder, SALVAGED_LINE) == []
        assert note_kinds(day_folder, LOST_LINE) == []
        assert result.summary.fixed == 0 and result.summary.merged == 0
        assert len(result.summary.unfinished) == 1
        assert "at least half" in result.summary.unfinished[0]
        said = " ".join(record.getMessage() for record in caplog.records)
        assert "less than half" in said
        # The note is the one record that changes: it states why the day is
        # unfinished, and it never claims the day is complete.
        lines = note_lines(day_folder)
        assert any("at least half" in line for line in lines)
        assert any("complete=no" in line for line in lines)
        assert not any(line.startswith("COMPLETE") for line in lines)

    def test_half_kept_is_still_a_finished_day(
        self, day_folder, tool, bin_folder, clock
    ):
        # Exactly half is inside the floor: "at least half" is what the rule
        # says, and a day that crosses it is built and marked.
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        damage(tool, source, readable=5.0, declared=10.0, pieces=[(150, 5.0)])

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert (day_folder / "Alif_20260105_231500.mp4").is_file()
        assert len(note_kinds(day_folder, SALVAGED_LINE)) == 1

    def test_a_clip_that_declares_no_length_can_never_fail_the_floor(
        self, day_folder, tool, bin_folder, clock
    ):
        # A Clip whose header declares nothing has no recorded span to compare
        # against, so nothing is invented: its kept part is the whole span.
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        damage(tool, source, readable=2.0, declared=0.0, pieces=[(60, 2.0)])

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        salvaged = note_kinds(day_folder, SALVAGED_LINE)
        assert len(salvaged) == 1
        assert "no part of it is missing" in salvaged[0]


# ---------------------------------------------------------------------------
# Across runs: the marks decide, and a give-up is tried again only by a human
# ---------------------------------------------------------------------------

class TestAcrossRuns:
    """Two attempts exist because a crashed run leaves no mark, and marks end it."""

    def test_a_give_up_leaves_no_mark_and_a_later_run_heals_the_same_clip(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        damage(tool, source, readable=5.0, declared=5.0, pieces=[(150, 5.0)])
        real = tool.__call__

        def refuse_every_build(command):
            if is_a_day_build(command):
                real(command)
                return clip_normalizer.CommandOutcome(1, "encoder failed")
            return real(command)

        first = make_engine(
            day_folder, tool, bin_folder, clock, runner=refuse_every_build
        )
        assert first.run().exit_code == EXIT_STOPPED
        assert first.ladder_steps(source) == ("R0", "R1", "R2")
        # A give-up writes no done mark, so nothing is written off.
        assert note_kinds(day_folder, SALVAGED_LINE) == []
        assert note_kinds(day_folder, LOST_LINE) == []

        # A human starts the cleanup again: the same Clip is taken through the
        # ladder a second time and this time it ends with a mark.
        second = make_engine(day_folder, tool, bin_folder, clock)
        result = second.run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert second.ladder_steps(source) == ("R0", "R1", "R2")
        assert len(note_kinds(day_folder, SALVAGED_LINE)) == 1

        # The mark now ends the trying: a third run heals nothing at all.
        third = make_engine(day_folder, tool, bin_folder, clock)
        before = len(tool.commands)
        again = third.run()

        assert again.exit_code == EXIT_COMPLETE
        assert third.ladder_steps(source) == ()
        assert tool.commands[before:] == []

    def test_a_clip_that_is_marked_is_never_read_by_the_ladder_again(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_230000.mp4", tool)
        broken = write_clip(
            person, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0
        )
        del tool.media[str(broken)]
        tool.rebuilds[str(broken)] = REBUILD_WRITES_NOTHING
        make_engine(day_folder, tool, bin_folder, clock).run()

        assert len(note_kinds(day_folder, LOST_LINE)) == 1
        before = len(tool.commands)
        engine = make_engine(day_folder, tool, bin_folder, clock)
        engine.run()

        assert engine.ladder_steps(broken) == ()
        assert tool.commands[before:] == []


class TestTheLifetimeAttempts:
    """Two ladder attempts per Clip over its whole life, and a mark either way."""

    def test_a_give_up_writes_one_attempt_record_and_no_done_mark(
        self, day_folder, tool, bin_folder, clock
    ):
        # A day that gave up marks nothing done, so a later run is still free to
        # heal the Clip. It is not free forever: the note keeps one attempt line,
        # which is the run's own record that this Clip has had one of its two.
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        damage(tool, source, readable=5.0, declared=5.0, pieces=[(150, 5.0)])
        real = tool.__call__

        def refuse_every_build(command):
            if is_a_day_build(command):
                real(command)
                return clip_normalizer.CommandOutcome(1, "encoder failed")
            return real(command)

        result = make_engine(
            day_folder, tool, bin_folder, clock, runner=refuse_every_build
        ).run()

        assert result.exit_code == EXIT_STOPPED
        attempts = note_kinds(day_folder, "ATTEMPT")
        assert len(attempts) == 1
        assert "Alif/Alif_260105_231500.mp4" in attempts[0]
        assert note_kinds(day_folder, SALVAGED_LINE) == []
        assert note_kinds(day_folder, LOST_LINE) == []

        # The record round-trips, and it is not a done mark: the note still reads,
        # and the Clip it names is still waiting for a later run.
        note = DayNote.load(str(day_folder))
        assert note.count("ATTEMPT") == 1
        assert "alif/alif_260105_231500.mp4" not in note.handled_paths()

    def test_the_second_attempt_that_admits_nothing_ends_the_clip_lost(
        self, day_folder, tool, bin_folder, clock
    ):
        # The first run gives up on a Clip nothing could be read from. The second
        # run finds one attempt and no mark, so it is the final attempt: nothing
        # admitted means the Clip ends LOST, which is a done mark, and no third
        # attempt can ever happen.
        person = day_folder / "Alif"
        person.mkdir()
        broken = write_clip(
            person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        del tool.media[str(broken)]
        tool.rebuilds[str(broken)] = REBUILD_WRITES_NOTHING

        first = make_engine(day_folder, tool, bin_folder, clock)
        assert first.run().exit_code == EXIT_STOPPED
        assert len(note_kinds(day_folder, "ATTEMPT")) == 1
        assert note_kinds(day_folder, LOST_LINE) == []

        second = make_engine(day_folder, tool, bin_folder, clock)
        assert second.run().exit_code == EXIT_STOPPED
        lost = note_kinds(day_folder, LOST_LINE)
        assert len(lost) == 1
        assert "Alif/Alif_260105_231500.mp4" in lost[0]

        # The mark ends it: a third run asks the ladder nothing at all.
        third = make_engine(day_folder, tool, bin_folder, clock)
        before = len(tool.commands)
        third.run()

        assert third.ladder_steps(broken) == ()
        assert tool.commands[before:] == []

    def test_a_clip_the_first_attempt_healed_writes_no_attempt_record(
        self, day_folder, tool, bin_folder, clock
    ):
        # A mark is the whole record of an attempt: a run that lands SALVAGED or
        # REBUILT leaves no attempt line behind, so the note does not grow two
        # ways about the same Clip.
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        damage(tool, source, readable=5.0, declared=5.0, pieces=[(150, 5.0)])

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert note_kinds(day_folder, SALVAGED_LINE) != []
        assert note_kinds(day_folder, "ATTEMPT") == []

    def test_the_stopped_index_tool_spends_no_attempt(
        self, day_folder, tool, bin_folder, clock
    ):
        # A machine fault decides nothing about the Clips, so no mark may be
        # written under a broken tool and none of them spends a lifetime attempt.
        person = day_folder / "Alif"
        person.mkdir()
        # A healthy Clip sits beside it, so the reference search succeeds and the
        # rebuild really is attempted: that is what reaches the tool.
        write_clip(person, "Alif_260105_225000.mp4", tool)
        broken = write_clip(
            person, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0
        )
        del tool.media[str(broken)]
        tool.rebuilds[str(broken)] = REBUILD_VANISHES

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        assert note_kinds(day_folder, "ATTEMPT") == []
        assert note_kinds(day_folder, LOST_LINE) == []


# ---------------------------------------------------------------------------
# The fault that ends a day without being a give-up
# ---------------------------------------------------------------------------

class TestTheStoppedToolSpendsNothing:
    """The stopped index tool ends a day with the footprint and no counts."""

    def test_the_day_spends_no_build_and_no_mark_and_names_its_clips(
        self, day_folder, tool, bin_folder, clock
    ):
        alif = day_folder / "Alif"
        alif.mkdir()
        write_clip(alif, "Alif_260105_225000.mp4", tool, frames=300, seconds=10.0)
        broken = write_clip(
            alif, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0
        )
        del tool.media[str(broken)]
        # The program answered its startup check and can no longer be started.
        tool.rebuilds[str(broken)] = REBUILD_VANISHES
        bilal = day_folder / "Bilal"
        bilal.mkdir()
        write_clip(bilal, "Bilal_260105_231500.mp4", tool)
        before = snapshot(alif)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        # The stop comes at R4, before any build: the day's two builds are unspent.
        assert [
            command
            for command in day_builds(tool)
            if alif.name.casefold() in command[-1].casefold()
        ] == []
        # Nothing was healed, dropped or marked, and nothing was promoted.
        assert snapshot(alif) == before
        assert note_kinds(day_folder, LOST_LINE) == []
        assert note_kinds(day_folder, SALVAGED_LINE) == []
        assert note_kinds(day_folder, REBUILT_LINE) == []
        # Nothing at all was written or disposed of for Alif's day: no FIXED, no
        # MERGED, no RECYCLED line names one of their Clips.
        assert [
            line
            for line in note_lines(day_folder)
            if line.startswith(("FIXED", "MERGED", "RECYCLED"))
            and "Alif/" in line
        ] == []
        payload = summary_payloads(day_folder)[0]
        # Nothing was healed and nothing was lost; the one day file at the top is
        # Bilal's, whose day carried on.
        assert "healed=0" in payload
        assert "missing=0" in payload
        assert "lost=0" in payload
        assert "promoted=1" in payload
        # The person counts once, among the unfinished, and their Clips are named.
        assert len(result.summary.unfinished) == 1
        assert result.summary.unfinished[0].startswith("Alif:")
        assert any(item.startswith("Alif/") for item in result.summary.left_behind)
        # Every other person's day carried on.
        assert (day_folder / "Bilal_20260105_231500.mp4").is_file()
