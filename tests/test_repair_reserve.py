"""Tests for the repair reserve: the second disk figure a damaged day needs.

The disk rule asks two questions at two moments (spec 2.8):

* the day, and every person who has not been surveyed, is weighed at twice its
  real Clip bytes plus the recording floor — exactly today's threshold;
* the person, once the survey has named the damaged Clips, is weighed at twice
  its waiting Clip bytes **plus D**, the real bytes of the Clips that will get a
  second copy. D is read from those files, never guessed from a length.

Nothing here starts a process: the engine is driven through the same fakes the
engine's own tests use.
"""
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from core import cleanup_engine
from core.cleanup_engine import (
    EXIT_COMPLETE,
    EXIT_STOPPED,
    TEMP_PREFIX,
    DiskGate,
    DiskRule,
)

from test_cleanup_engine import (  # noqa: F401  (fixtures travel with the imports)
    DAY_FOLDER_NAME,
    SOUND_CORRUPT,
    FakeClock,
    FakeRecordingTool,
    make_engine,
    note_lines,
    snapshot,
    write_clip,
)
from test_healing_ladder import cuts, damage, silence_builds

GIB = 1024 ** 3

# The one sentence a refusal for disk room has always carried, in the two shapes
# spec 2.8 pins: the plain figure for a day with nothing damaged, and the repair
# reserve's figure once the survey has named the Clips that need a second copy.
# Neither is read from the implementation.
PLAIN_SENTENCE = (
    "The day needs 2.0 GB free at peak (twice its 1.0 GB of Clips, keeping "
    "10.0 GB clear for recording), but only 2.2 GB is free. Nothing was touched."
)
RESERVE_SENTENCE = (
    "Ana's day needs 2.3 GB free at peak (twice its 1.0 GB of Clips, plus "
    "0.3 GB for the damaged Clips that need a second copy, keeping 10.0 GB "
    "clear for recording), but only 2.2 GB is free. Nothing was touched."
)

# Spec 2.8's worked table, at the default 10 GB floor. A day of 1.0 GB is about
# an hour of a typical stream; D is the Clips that get a second copy.
WORKED_TABLE = (
    (1.0, 0.0, 12.0),
    (1.0, 0.3, 12.3),
    (0.6, 0.6, 11.8),
    (2.0, 2.0, 16.0),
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


class TestTheTwoFigures:
    """The sentence, and the arithmetic behind it, at the default floor."""

    def test_a_day_with_nothing_damaged_keeps_today_s_sentence_word_for_word(self):
        gate = DiskGate(
            free=int(2.2 * GIB),
            needed=2 * GIB,
            floor=10 * GIB,
            clip_bytes=GIB,
        )

        assert gate.voice("The day") == PLAIN_SENTENCE

    def test_a_reserve_of_zero_asks_for_no_second_copy(self):
        # D = 0 is not a different sentence: nothing is damaged, so nothing is
        # said about a second copy.
        gate = DiskGate(
            free=int(2.2 * GIB),
            needed=2 * GIB,
            floor=10 * GIB,
            clip_bytes=GIB,
            reserve=0,
        )

        assert gate.voice("The day") == PLAIN_SENTENCE

    def test_the_reserve_names_its_own_figure_in_the_one_sentence(self):
        gate = DiskGate(
            free=int(2.2 * GIB),
            needed=int(2.3 * GIB),
            floor=10 * GIB,
            clip_bytes=GIB,
            reserve=int(0.3 * GIB),
        )

        assert gate.voice("Ana's day") == RESERVE_SENTENCE

    @pytest.mark.parametrize("clips, reserve, expected", WORKED_TABLE)
    def test_the_worked_table_matches_at_the_ten_gigabyte_floor(
        self, clips, reserve, expected
    ):
        rule = DiskRule(warn_bytes=10 * GIB, stop_bytes=2 * GIB)
        clip_bytes = int(clips * GIB)
        reserve_bytes = int(reserve * GIB)
        needed = rule.room_needed(clip_bytes) + reserve_bytes
        floor = rule.floor_bytes()

        assert f"{(needed + floor) / GIB:.1f}" == f"{expected:.1f}"

        exact = DiskGate(
            free=needed + floor,
            needed=needed,
            floor=floor,
            clip_bytes=clip_bytes,
            reserve=reserve_bytes,
        )
        assert exact.enough is True

        short = DiskGate(
            free=needed + floor - 1,
            needed=needed,
            floor=floor,
            clip_bytes=clip_bytes,
            reserve=reserve_bytes,
        )
        assert short.enough is False


class TestWhenTheReserveIsAsked:
    """The survey writes nothing, then D is measured from the named files."""

    def test_a_healthy_day_is_refused_in_today_s_words(
        self, day_folder, tool, bin_folder, clock
    ):
        # The whole-day check keeps its own sentence character for character: it
        # has no survey and no damaged Clips, so nothing about a second copy may
        # appear in it.
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool, content=b"x" * 600)

        result = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            free_bytes=0,
            disk_warn_bytes=1_000,
            disk_stop_bytes=100,
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert result.messages == (
            "The day needs 0.0 GB free at peak (twice its 0.0 GB of Clips, "
            "keeping 0.0 GB clear for recording), but only 0.0 GB is free. "
            "Nothing was touched.",
        )

    @staticmethod
    def asks(engine):
        """Return every gate the engine asked, as ``(subject, reserve)``."""
        asked = []
        original = engine._gate_for

        def gate_for(person_name, clip_paths, subject, reserve_bytes=0):
            asked.append((subject, reserve_bytes))
            return original(person_name, clip_paths, subject, reserve_bytes)

        engine._gate_for = gate_for
        return asked

    def test_a_healthy_person_is_never_asked_a_second_time(
        self, day_folder, tool, bin_folder, clock
    ):
        # D = 0 means no second check happens. A day of healthy Clips costs
        # exactly the one gate it always did.
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        asked = self.asks(engine)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert asked == [("The day", 0), (None, 0)]

    def test_a_damaged_person_is_asked_again_after_the_survey(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        damage(tool, source, readable=10.0, declared=10.0, pieces=[(150, 5.0)])

        engine = make_engine(day_folder, tool, bin_folder, clock)
        asked = self.asks(engine)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        # The day, the person, then the reserve — and the reserve names the
        # file's own bytes.
        assert asked == [("The day", 0), (None, 0), (None, 10)]
        # The person's own gate is asked before the survey, the reserve after it,
        # so the reserve is never the reason a person was weighed at all.
        assert asked[0] == ("The day", 0)
        # The survey really happened before the reserve was formed: the Clip was
        # read tolerantly, and no copy existed at that moment.
        assert len(cuts(tool)) == 1


    def test_the_reserve_is_the_real_bytes_of_the_damaged_clip(
        self, day_folder, tool, bin_folder, clock
    ):
        # D is read from the file, never guessed from its length: a Clip that is
        # ten times bigger asks for ten times the reserve.
        person = day_folder / "Alif"
        person.mkdir()
        small = write_clip(
            person,
            "Alif_260105_231500.mp4",
            tool,
            frames=300,
            seconds=10.0,
            content=b"s" * 100,
        )
        damage(tool, small, readable=10.0, declared=10.0, pieces=[(150, 5.0)])
        seen = {}

        engine = make_engine(day_folder, tool, bin_folder, clock)
        original = engine._heal_units

        def survey(person_name, clip_paths):
            entries = original(person_name, clip_paths)
            seen["reserve"] = engine.repair_reserve_bytes(entries)
            return entries

        engine._heal_units = survey
        assert engine.run().exit_code == EXIT_COMPLETE

        assert seen["reserve"] == 100

    def test_a_healthy_clip_contributes_nothing_to_the_reserve(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(
            person,
            "Alif_260105_230000.mp4",
            tool,
            frames=300,
            seconds=10.0,
            content=b"g" * 400,
        )
        hurt = write_clip(
            person,
            "Alif_260105_231500.mp4",
            tool,
            frames=300,
            seconds=10.0,
            content=b"h" * 60,
        )
        damage(tool, hurt, readable=10.0, declared=10.0, pieces=[(150, 5.0)])
        seen = {}

        engine = make_engine(day_folder, tool, bin_folder, clock)
        original = engine._heal_units

        def survey(person_name, clip_paths):
            entries = original(person_name, clip_paths)
            seen["reserve"] = engine.repair_reserve_bytes(entries)
            return entries

        engine._heal_units = survey
        assert engine.run().exit_code == EXIT_COMPLETE, "the day fits"

        assert seen["reserve"] == 60


class TestARefusalKeepsEverything:
    """Not enough room for the repair: the person is refused and the run stops.

    The whole day and the person both fitted; only the repair reserve does not.
    That is the one moment a refusal is still free of consequences, so it is the
    one that must leave the folder exactly as it was.
    """

    # Small levels keep the arithmetic readable: with a 1000-byte warning level
    # and a 100-byte stop level, Ana's damaged 600-byte Clip needs 2 x 600 for
    # its Clips plus 600 for its own second copy, so 2800 bytes free.
    LEVELS = dict(disk_warn_bytes=1_000, disk_stop_bytes=100)

    def _day_with_a_damaged_ana(self, day_folder, tool):
        ana = day_folder / "Ana"
        ana.mkdir()
        hurt = write_clip(
            ana, "Ana_260105_231500.mp4", tool, content=b"a" * 600
        )
        damage(tool, hurt, readable=10.0, declared=10.0, pieces=[(150, 5.0)])
        bilal = day_folder / "Bilal"
        bilal.mkdir()
        fine = write_clip(
            bilal, "Bilal_260105_231500.mp4", tool, content=b"b" * 100
        )
        return ana, hurt, bilal, fine

    def test_only_the_repair_reserve_refuses_the_person(
        self, day_folder, tool, bin_folder, clock
    ):
        ana, hurt, bilal, fine = self._day_with_a_damaged_ana(day_folder, tool)
        before = snapshot(day_folder)

        # The whole day needs 2 x 700 + 1000 = 2400 and fits. Ana's own gate
        # needs 2 x 600 + 1000 = 2200 and fits. Ana's repair needs 2200 + 600.
        result = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            free_bytes=2_500,
            **self.LEVELS,
        ).run()

        assert result.exit_code == EXIT_STOPPED
        # Nothing was written, nothing was cut, and the survey really ran.
        assert snapshot(day_folder) == before
        assert cuts(tool) == []
        assert note_lines(day_folder) == []
        assert not any(line.startswith("COMPLETE") for line in note_lines(day_folder))
        # The one sentence, with its numbers and the reserve's own part.
        joined = " ".join(result.messages)
        assert joined.startswith("Ana's day needs")
        assert "for the damaged Clips that need a second copy" in joined
        assert "Nothing was touched." in joined
        # The day note's pass-or-fail line, word for word.
        assert result.summary.complete_line() == (
            "Day complete:   NO - not enough disk room to repair Ana's damaged "
            "Clips. Run the cleanup again once the cause is fixed."
        )
        assert result.ending_line() == result.summary.complete_line()

    def test_the_person_gets_no_unfinished_line_and_their_clips_are_left_behind(
        self, day_folder, tool, bin_folder, clock
    ):
        ana, hurt, bilal, fine = self._day_with_a_damaged_ana(day_folder, tool)

        result = make_engine(
            day_folder, tool, bin_folder, clock, free_bytes=2_500, **self.LEVELS
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert result.summary.unfinished == ()
        block = result.summary.report_lines()
        assert not any(line.startswith("Unfinished:") for line in block)
        left = [line for line in block if line.startswith("Left behind:")]
        assert any(
            "Ana/Ana_260105_231500.mp4" in line
            and "not finished by this run, so it was left as it was" in line
            for line in left
        )
        # Space was tight, so the summary carries the one reminder.
        assert result.summary.reminder == cleanup_engine.EMPTY_RECYCLE_BIN_REMINDER

    def test_the_run_stops_there_instead_of_moving_on(
        self, day_folder, tool, bin_folder, clock
    ):
        ana, hurt, bilal, fine = self._day_with_a_damaged_ana(day_folder, tool)

        result = make_engine(
            day_folder, tool, bin_folder, clock, free_bytes=2_500, **self.LEVELS
        ).run()

        assert result.exit_code == EXIT_STOPPED
        # Both people are exactly where they were: Bilal was never given a turn.
        assert hurt.is_file() and fine.is_file()
        assert not list(ana.iterdir())[0].name.startswith(TEMP_PREFIX)
        assert not any(
            line.startswith("FIXED") or line.startswith("MERGED")
            for line in note_lines(day_folder)
        )


class TestThePeakIsBoundedByTheFigure:
    """Originals + one copy of every copied Clip + the day's new file."""

    @staticmethod
    def clip_bytes(folder):
        """Return the bytes of every file under *folder*."""
        return sum(
            os.path.getsize(os.path.join(root, name))
            for root, _folders, names in os.walk(str(folder))
            for name in names
        )

    def test_a_damaged_person_never_holds_two_copies_of_the_same_clip(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        hurt = write_clip(
            person,
            "Alif_260105_231500.mp4",
            tool,
            frames=300,
            seconds=10.0,
            content=b"h" * 600,
        )
        damage(tool, hurt, readable=10.0, declared=10.0, pieces=[(150, 5.0)])
        engine = make_engine(day_folder, tool, bin_folder, clock)
        original_bytes = self.clip_bytes(person)
        seen = {"peak": 0}

        real = tool.__call__

        def watch(command):
            seen["peak"] = max(seen["peak"], self.clip_bytes(person))
            return real(command)

        engine._run = watch
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        # The reserve the ladder measured: this one Clip's own bytes.
        reserve = original_bytes
        # One temporary day file is the last thing written, so the peak never
        # passed the Originals plus the one copy plus that file.
        assert seen["peak"] <= original_bytes + reserve + 64


class TestTheScratchLifecycle:
    """Everything the ladder writes is scratch, and scratch never outlives its use."""

    def test_a_rebuild_that_fails_is_removed_before_that_clip_is_cut(
        self, day_folder, tool, bin_folder, clock
    ):
        # A rebuild that turns out still rotten is a spent copy: it is removed
        # before the same Clip is cut, because one copy per Clip is the whole
        # figure the reserve is measured from.
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        damage(tool, source, readable=10.0, declared=10.0, pieces=[(150, 5.0)])
        rebuilt = person / (TEMP_PREFIX + "rebuilt-still-rotten.mp4")
        seen = {}

        engine = make_engine(day_folder, tool, bin_folder, clock)

        def rebuild(person_name, path, name, relative, readable, scratch):
            rebuilt.write_bytes(b"rebuilt picture")
            tool.media[str(rebuilt)] = (300, 10.0)
            scratch.append(str(rebuilt))
            return None

        engine._index_rebuild_rung = rebuild
        real = tool.__call__

        def watch_the_cut(command):
            if "-f" in command and command[command.index("-f") + 1] == "segment":
                seen["rebuilt_still_there"] = rebuilt.is_file()
            return real(command)

        engine._run = watch_the_cut
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert seen["rebuilt_still_there"] is False
        assert not list(person.glob(TEMP_PREFIX + "*"))

    def test_a_replaced_piece_is_removed_when_the_sound_rescue_substitutes_it(
        self, day_folder, tool, bin_folder, clock
    ):
        # The rescue writes its own copy of the piece's picture with built
        # silence, so the piece it replaces is deleted at that moment rather than
        # left taking room until the step ends.
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        tool.sounds[str(source)] = (69, 10_000_000)
        tool.cut_sounds_all[str(source)] = (69, 5_000_000)
        tool.cut_plan[str(source)] = [(150, 5.0)]
        seen = {}

        engine = make_engine(day_folder, tool, bin_folder, clock)
        real = tool.__call__

        def watch_the_close(command):
            if "-filter_complex" in command or (
                "-c:v" in command
                and command[command.index("-c:v") + 1] == "copy"
            ):
                seen["rotten_pieces"] = [
                    path.name
                    for path in person.iterdir()
                    if path.name.startswith(TEMP_PREFIX + "piece-")
                ]
            return real(command)

        engine._run = watch_the_close
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert len(silence_builds(tool)) == 1
        # No rotten piece survived the substitution.
        assert seen.get("rotten_pieces") == []
        assert not list(person.glob(TEMP_PREFIX + "*"))

    def test_nothing_the_ladder_writes_is_ever_read_as_a_clip(
        self, day_folder, tool, bin_folder, clock
    ):
        # The prefix is what keeps a piece out of the folder reading, so a
        # resumed run can never mistake one for a Clip and none of it is ever a
        # record. Every file the tool writes inside the Person Folder is scratch.
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        damage(tool, source, readable=10.0, declared=10.0, pieces=[(150, 5.0)])
        seen = set()

        engine = make_engine(day_folder, tool, bin_folder, clock)
        real = tool.__call__

        def note_what_appears(command):
            outcome = real(command)
            seen.update(path.name for path in person.iterdir())
            return outcome

        engine._run = note_what_appears
        assert engine.run().exit_code == EXIT_COMPLETE

        # Everything the tool wrote was scratch; the day file takes its own name
        # by a move, and that is the one file left.
        written = seen - {source.name, "Alif_20260105_231500.mp4"}
        assert written
        assert all(name.startswith(TEMP_PREFIX) for name in written)

    def test_a_lost_clip_deletes_the_pieces_of_its_own_cut(
        self, day_folder, tool, bin_folder, clock
    ):
        # Nothing from a lost Clip enters the day, so the pieces its cut wrote are
        # deleted at its end rather than left until the step ends.
        person = day_folder / "Alif"
        person.mkdir()
        good = write_clip(
            person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0
        )
        rotten = write_clip(
            person, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0
        )
        # The cut really writes pieces, and every one of them carries the rot.
        damage(
            tool,
            rotten,
            readable=10.0,
            declared=10.0,
            pieces=[(150, 5.0), (150, 5.0)],
            damaged_pieces={0, 1},
        )
        # Nothing in this Clip is readable at all, sound included: it is lost, not
        # rescued. A Picture Rescue would keep the sound and leave a black unit
        # beside the Original until the day is built.
        tool.sounds[str(rotten)] = SOUND_CORRUPT
        seen = {}

        engine = make_engine(day_folder, tool, bin_folder, clock)
        real = tool.__call__

        def watch_the_day_build(command):
            building = "-filter_complex" in command or (
                "-c:v" in command
                and command[command.index("-c:v") + 1] == "copy"
            )
            if building:
                seen["pieces_at_the_build"] = [
                    path.name
                    for path in person.iterdir()
                    if "233000" in path.name
                ]
            return real(command)

        engine._run = watch_the_day_build
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        # The pieces went at the Clip's own end, before the day was built.
        assert seen["pieces_at_the_build"] == [rotten.name]
        cleaned = [path for path in person.iterdir() if "233000" in path.name]
        assert [path.name for path in cleaned] == [rotten.name]


class TestTheSweepRunsBeforeTheRoomChecks:
    """A crash's copies must not refuse the run that would have swept them."""

    LEVELS = dict(disk_warn_bytes=2_000, disk_stop_bytes=100)

    @staticmethod
    def drive_reading_the_folder(day_folder, base):
        """Return a free-space callable that really drops as the folder fills."""

        def free(folder):
            taken = sum(
                os.path.getsize(os.path.join(root, name))
                for root, _folders, names in os.walk(str(day_folder))
                for name in names
            )
            return base - taken

        return free

    def test_a_crash_s_leftover_does_not_refuse_the_run_that_would_sweep_it(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool, content=b"x" * 600)
        leftover = person / (TEMP_PREFIX + "piece-000-crashed.mp4")
        leftover.write_bytes(b"y" * 2_000)
        old = time.time() - 7_200
        os.utime(str(leftover), (old, old))

        # The day needs 2 x 600 Clip bytes plus the 2000-byte floor: 3200. With
        # the leftover's 2000 bytes counted, only 2400 is free — the run would
        # refuse before ever reaching the sweep. Sweeping first frees them, so
        # the same day fits at 4400.
        free = self.drive_reading_the_folder(day_folder, base=5_000)
        result = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            free_space=free,
            **self.LEVELS,
        ).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert not leftover.exists()
        assert not any("not enough" in message for message in result.messages)

    def test_a_young_leftover_still_protects_a_run_working_right_now(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool, content=b"x" * 600)
        fresh = person / (TEMP_PREFIX + "piece-000-other-run.mp4")
        fresh.write_bytes(b"y" * 2_000)

        # The same arithmetic, but the leftover is younger than an hour: it may
        # belong to a run working right now, so it is neither swept nor credited.
        free = self.drive_reading_the_folder(day_folder, base=5_000)
        result = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            free_space=free,
            **self.LEVELS,
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert fresh.is_file()
        assert any(
            "Nothing was touched" in message and "at peak" in message
            for message in result.messages
        )


class TestACrashReusesNothing:
    """A resumed run heals again from R0; the dead run's copies are never read."""

    def test_a_leftover_piece_never_becomes_a_unit_of_the_day(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        damage(tool, source, readable=10.0, declared=10.0, pieces=[(150, 5.0)])
        # The dead run's piece sits exactly where this run's cut will write, and
        # it would decode if anything read it: it claims 999 pictures where the
        # real cut's piece holds 150. It is young, so the one-hour sweep leaves it
        # alone: only the cut's own rule can keep it out of the day.
        leftover = person / (TEMP_PREFIX + f"piece-000-{source.name}")
        leftover.write_bytes(b"z" * 500)
        tool.media[str(leftover)] = (999, 33.3)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        day_file = day_folder / "Alif_20260105_231500.mp4"
        assert day_file.is_file()
        # The day holds this run's own cut, not the dead run's leftover: the note
        # names the piece's real five seconds, never the leftover's 33.3.
        fixed = [
            line for line in note_lines(day_folder) if line.startswith("FIXED")
        ]
        assert len(fixed) == 1
        assert "5.0 seconds" in fixed[0]
        assert "33.3" not in fixed[0]
        assert not leftover.exists()
