"""Tests for the healing ladder: a damaged Clip is cut, salvaged or dropped.

The ladder lives in the engine and is driven through the same fakes the engine's
own tests use: a scripted recording tool, a folder that collects what would have
gone to the recycle bin, a fixed drive and a clock that only moves when the code
sleeps. Nothing here starts a process, so a rung is proved by the commands it
would have spoken and by what the folder and the day note hold afterwards.

A damaged Clip is scripted in three plain facts, because those are the three the
real tool answers:

* ``damaged_clips`` — the armed decode finishes with the damage detector's
  status: every picture it could read came out, and one could not;
* ``prefixes`` — where the tolerant read says the readable picture stops;
* ``declared`` — how long the container says it recorded, which is the figure
  Missing Time is measured against.

The cut itself is scripted as the pieces the segmenter really writes, so a test
can say exactly how much of a damaged Clip survived and which piece is rotten.
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from core import test_seam
from core import cleanup_checks
from core import cleanup_engine
from core import clip_normalizer
from core import index_rebuild
from core.cleanup_engine import (
    DAY_NOTE_NAME,
    EXIT_COMPLETE,
    EXIT_STOPPED,
    TEMP_PREFIX,
    DayCleanup,
    DayNote,
    NoteRecord,
)

from test_cleanup_engine import (
    DAY_FOLDER_NAME,
    FakeClock,
    FakeRecordingTool,
    REBUILD_VANISHES,
    REBUILD_WRITES_NOTHING,
    SOUND_ABSENT,
    SOUND_CORRUPT,
    make_engine,
    note_lines,
    snapshot,
    summary_payloads,
    write_clip,
)

# The note's kinds, named here so a wording test cannot pass by reading the
# implementation's own constant for the sentence it is checking.
SALVAGED_LINE = "SALVAGED"
LOST_LINE = "LOST"
REBUILT_LINE = "REBUILT"

# The five sentences R4 says per Clip, word for word from the design.
REBUILT_SAID = (
    'would not open; its picture index was rebuilt from a healthy Clip of the '
    'same recording'
)
NO_REFERENCE_SAID = (
    'would not open; there was no healthy Clip in this day to rebuild its index '
    'from'
)
REBUILD_KEPT_SAID = (
    'would not open; its index could not be rebuilt, so only the part that could '
    'be read was kept'
)
REBUILD_NOTHING_SAID = (
    'would not open; its index could not be rebuilt and nothing in it could be '
    'read, so the day file does not contain it'
)
REBUILD_TOOL_GONE_SAID = (
    'would not open; the index rebuild tool stopped answering, so her day was '
    'left unfinished'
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


def damage(tool, path, *, readable, declared, pieces, damaged_pieces=(), sound=None):
    """Script one damaged Clip: its readable stretch, its declared length, its cut.

    *pieces* is what the segmenter really writes, as ``(frames, seconds)`` per
    piece. *damaged_pieces* names the piece numbers whose picture contains the
    rot, and *sound* gives every piece the same rotten sound when a test wants the
    rescue instead of the drop.
    """
    path = str(path)
    tool.damaged_clips.add(path)
    tool.prefixes[path] = readable
    tool.declared[path] = declared
    tool.cut_plan[path] = list(pieces)
    tool.cut_damage[path] = set(damaged_pieces)
    if sound is not None:
        tool.cut_sounds_all[path] = sound
    return path


def ladder_commands(tool):
    """Return every command the ladder itself ran, in order."""
    return tolerant_reads(tool) + cuts(tool) + silence_builds(tool)


def tolerant_reads(tool):
    """Return the tolerant reads the ladder ran."""
    return [
        command
        for command in tool.commands
        if "-err_detect" in command and "-progress" in command
    ]


def cuts(tool):
    """Return the cuts the ladder ran."""
    return [
        command
        for command in tool.commands
        if "-f" in command and command[command.index("-f") + 1] == "segment"
    ]


def silence_builds(tool):
    """Return the sound rescues the ladder ran.

    A rescue is recognised by the name it writes, which carries the cleanup's own
    temporary prefix and a marker of its own. The plain silence fill of a Clip
    that never had sound is a different command and is never counted here.
    """
    return [
        command
        for command in tool.commands
        if "-f" in command
        and command[command.index("-f") + 1] == "lavfi"
        and os.path.basename(command[-1]).startswith(TEMP_PREFIX + "silent-")
    ]


def note_kinds(day_folder, kind):
    """Return every note line of *kind*."""
    return [line for line in note_lines(day_folder) if line.startswith(kind)]


# ---------------------------------------------------------------------------
# A healthy Clip never enters the ladder
# ---------------------------------------------------------------------------

class TestAHealthyClipCostsNothing:
    """R0 is the whole cost of a healthy Clip: no cut, no copy, no mark."""

    def test_a_healthy_one_clip_day_runs_no_rung_at_all(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert ladder_commands(tool) == []
        assert note_kinds(day_folder, SALVAGED_LINE) == []
        assert note_kinds(day_folder, LOST_LINE) == []
        assert (day_folder / "Alif_20260105_231500.mp4").is_file()

    def test_a_healthy_day_costs_the_same_measurements_plus_the_one_at_the_top(
        self, day_folder, tool, bin_folder, clock
    ):
        # The health read is the Clip's own three decodes, its presentation-offset
        # header read, plus the peak read that asks whether its sound holds
        # anything at all. What follows is the close, the day's own header read
        # for its accounting, and the two proofs of the copy: the Fixed Copy check
        # before the move and the same check at the top, each reading the copy's
        # picture, its conversion, its sound and its presentation offsets. One
        # more header read answers the Picture line with the frame and codec the
        # day file itself reports. The Original is never measured twice: the
        # health read's numbers answer for it.
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        make_engine(day_folder, tool, bin_folder, clock).run()

        assert len(tool.commands) == 18


# ---------------------------------------------------------------------------
# Family B: the Clip opens and is rotten in places
# ---------------------------------------------------------------------------

class TestAFamilyBClipIsCutAndSalvaged:
    """The readable prefix is cut into pieces, and only the damaged one is lost."""

    def test_the_worked_example_leaves_the_rest_and_names_the_missing_seconds(
        self, day_folder, tool, bin_folder, clock
    ):
        # Rot at 4.2 s in what was cut as a five-second piece: the piece holds 4.2
        # seconds of clean picture, so it enters as a 4.2-second Salvaged Piece
        # and 0.8 seconds of the Clip's declared five are Missing Time.
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person, "Alif_260105_231500.mp4", tool, frames=150, seconds=5.0
        )
        damage(
            tool,
            source,
            readable=4.2,
            declared=5.0,
            pieces=[(126, 4.2)],
        )

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        # The day is the Clip's own name, built from the salvaged piece.
        assert (day_folder / "Alif_20260105_231500.mp4").is_file()
        assert not source.exists()
        assert tolerant_reads(tool) != []
        assert len(cuts(tool)) == 1
        # Nothing of the ladder is left behind.
        assert not list(person.glob(TEMP_PREFIX + "*"))
        salvaged = note_kinds(day_folder, SALVAGED_LINE)
        assert len(salvaged) == 1
        assert "Alif/Alif_260105_231500.mp4" in salvaged[0]
        assert "only the readable parts could be kept" in salvaged[0]
        assert "0.8 s of it is missing" in salvaged[0]
        # The note is still the padded table it always was.
        assert salvaged[0] == (
            "SALVAGED  Alif/Alif_260105_231500.mp4  only the readable parts "
            "could be kept; 0.8 s of it is missing"
        )

    def test_one_damaged_original_becomes_a_several_piece_day(
        self, day_folder, tool, bin_folder, clock
    ):
        # Twelve seconds of a declared twelve are cut into three pieces; the
        # middle one carries the rot. The two clean pieces are two units, so the
        # day takes the merge path although there was only one Original Clip.
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person, "Alif_260105_231500.mp4", tool, frames=360, seconds=12.0
        )
        damage(
            tool,
            source,
            readable=12.0,
            declared=12.0,
            pieces=[(150, 5.0), (150, 5.0), (60, 2.0)],
            damaged_pieces={1},
        )

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert result.summary.merged == 1
        assert result.summary.fixed == 0
        merged = note_kinds(day_folder, "MERGED")
        assert len(merged) == 1
        assert "from 2 pieces" in merged[0]
        # The dropped piece is the whole of what is missing: 12 seconds were
        # declared, 5 + 2 are kept.
        salvaged = note_kinds(day_folder, SALVAGED_LINE)
        assert len(salvaged) == 1
        assert "5 s of it is missing" in salvaged[0]

    def test_the_merge_takes_the_salvaged_pieces_in_recording_order(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person, "Alif_260105_231500.mp4", tool, frames=360, seconds=12.0
        )
        damage(
            tool,
            source,
            readable=12.0,
            declared=12.0,
            pieces=[(150, 5.0), (150, 5.0), (60, 2.0)],
            damaged_pieces={1},
        )

        make_engine(day_folder, tool, bin_folder, clock).run()

        # Each admitted piece is written by its own copy run, in recording order.
        copies = tool.merge_commands()
        assert len(copies) == 2
        inputs = [
            copy[position + 1]
            for copy in copies
            for position, argument in enumerate(copy)
            if argument == "-i"
        ]
        names = [os.path.basename(path) for path in inputs]
        assert names[0].endswith("piece-000-" + source.name)
        assert names[1].endswith("piece-002-" + source.name)

    def test_a_piece_that_holds_nothing_is_dropped_and_its_seconds_are_missing(
        self, day_folder, tool, bin_folder, clock
    ):
        # A piece the copier wrote with no picture in it fails its own check
        # twice, so it is dropped whole and the day is built without it.
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        damage(
            tool,
            source,
            readable=10.0,
            declared=10.0,
            pieces=[(150, 5.0), (0, 0.0)],
        )

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert result.summary.fixed == 1
        salvaged = note_kinds(day_folder, SALVAGED_LINE)
        assert "5 s of it is missing" in salvaged[0]


# ---------------------------------------------------------------------------
# R3s: a clean picture with rotten sound
# ---------------------------------------------------------------------------

class TestTheSoundRescue:
    """A piece whose picture is clean and whose sound is rotten enters in silence."""

    def test_a_piece_with_rotten_sound_enters_with_built_silence(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        damage(
            tool,
            source,
            readable=10.0,
            declared=10.0,
            pieces=[(150, 5.0), (150, 5.0)],
            sound=SOUND_CORRUPT,
        )

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        rescue = silence_builds(tool)
        assert len(rescue) == 2
        # The silence is sized to the picture it replaces, never to the rotten
        # sound that was there.
        inputs = [
            rescue[0][position + 1]
            for position, argument in enumerate(rescue[0])
            if argument == "-i"
        ]
        assert inputs[-1] == "anullsrc=r=48000:cl=stereo:d=5.000000"
        # The picture is copied, so the rescue costs no quality.
        assert rescue[0][rescue[0].index("-c:v") + 1] == "copy"

    def test_the_note_declares_the_built_silence_against_the_clip(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        damage(
            tool,
            source,
            readable=10.0,
            declared=10.0,
            pieces=[(150, 5.0), (150, 5.0)],
            sound=SOUND_CORRUPT,
        )

        make_engine(day_folder, tool, bin_folder, clock).run()

        silence = note_kinds(day_folder, "SILENCE")
        assert len(silence) == 1
        # The record names the Clip, never one of the ladder's own scratch pieces.
        assert "Alif/Alif_260105_231500.mp4" in silence[0]
        assert cleanup_engine.BUILT_SILENCE_NOTE in silence[0]
        assert cleanup_engine.SILENCE_FILL_NOTE not in silence[0]
        # The Clip was cut, so it is also marked salvaged.
        assert len(note_kinds(day_folder, SALVAGED_LINE)) == 1

    def test_a_corrupt_sound_on_a_one_clip_day_is_healed_into_a_salvaged_day(
        self, day_folder, tool, bin_folder, clock
    ):
        # Today's refusal becomes the ladder's rescue: the one Clip's two pieces
        # carry silence, so the person's day is built instead of being left.
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_231500.mp4", tool)
        tool.sounds[str(source)] = SOUND_CORRUPT
        tool.cut_sounds_all[str(source)] = SOUND_CORRUPT

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert not source.exists()
        assert (day_folder / "Alif_20260105_231500.mp4").is_file()
        assert len(note_kinds(day_folder, "SILENCE")) == 1

    def test_a_sound_that_was_never_recorded_is_still_the_plain_fill(
        self, day_folder, tool, bin_folder, clock
    ):
        # A Clip with no sound stream is not damaged at all: its picture decoded
        # cleanly, so it never enters the ladder and keeps today's silence fill.
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        tool.sounds[str(source)] = SOUND_ABSENT

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert ladder_commands(tool) == []
        silence = note_kinds(day_folder, "SILENCE")
        assert len(silence) == 1
        assert cleanup_engine.SILENCE_FILL_NOTE in silence[0]


# ---------------------------------------------------------------------------
# R5: the Clip that cannot be read at all
# ---------------------------------------------------------------------------

class TestAFamilyAClipIsDroppedWhole:
    """A family-A Clip whose rebuild fails is named, left, and never retried."""

    def test_a_clip_that_does_not_open_is_dropped_and_the_day_is_still_built(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        good = write_clip(person, "Alif_260105_230000.mp4", tool)
        broken = write_clip(person, "Alif_260105_233000.mp4", tool)
        del tool.media[str(broken)]
        tool.declared[str(broken)] = None
        # The rebuild runs and produces nothing usable, so the ladder carries on
        # to the drop: this is the failed-rung route, which is what this test is.
        tool.rebuilds[str(broken)] = REBUILD_WRITES_NOTHING

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        # The broken Clip is exactly where it lies, and the good one built the day.
        assert broken.is_file()
        assert not good.exists()
        lost = note_kinds(day_folder, LOST_LINE)
        assert len(lost) == 1
        assert "Alif/Alif_260105_233000.mp4" in lost[0]
        assert lost[0].endswith(
            "nothing in it could be read, so it was left untouched and nothing "
            "of it is in the day"
        )
        # The day file holds the good Clip alone, so it took the one-Clip path.
        assert result.summary.fixed == 1

    def test_a_missing_reference_is_a_failed_rung_and_not_a_verdict(
        self, day_folder, tool, bin_folder, clock, caplog
    ):
        # Spec 2.5: "or no reference existed" is one of the failed-rung answers, so
        # the ladder carries on to the cut and the drop in its own rungs instead of
        # ending the Clip at R4. Nothing is readable here, so the drop is the
        # verdict: the Clip is marked lost in this run and the day, with no unit
        # left, is settled.
        person = day_folder / "Alif"
        person.mkdir()
        broken = write_clip(person, "Alif_260105_233000.mp4", tool)
        del tool.media[str(broken)]
        tool.rebuilds[str(broken)] = REBUILD_WRITES_NOTHING

        caplog.set_level("INFO", logger="core.cleanup_engine")
        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        said = " ".join(record.getMessage() for record in caplog.records)
        assert NO_REFERENCE_SAID in said
        assert "could not be salvaged; it is left untouched" in said
        assert engine.ladder_steps(broken) == ("R0", "R1", "R4", "R5")
        assert broken.is_file()

    def test_a_person_whose_clips_all_will_not_open_is_settled_without_a_day_file(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        broken = write_clip(person, "Alif_260105_233000.mp4", tool)
        del tool.media[str(broken)]
        before = snapshot(person)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        # Every Clip was settled, so no day file can be built — and that is a
        # finished day, not a give-up: the person counts as finished, the run
        # says so in one plain line, and no Original is touched.
        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert snapshot(person) == before
        assert any(line.startswith("COMPLETE") for line in note_lines(day_folder))
        assert any("complete=yes" in line for line in note_lines(day_folder))
        assert result.summary.fixed == 0 and result.summary.merged == 0
        assert result.summary.unfinished == ()
        assert note_kinds(day_folder, LOST_LINE) != []
        assert note_kinds(day_folder, SALVAGED_LINE) == []
        # Settled is read from the Clips the run decided, never written as a mark.
        assert result.summary.settled == 1
        assert not any(
            line.startswith("SETTLED") for line in note_lines(day_folder)
        )

    def test_the_rebuild_seam_is_asked_after_the_read_and_before_the_cut(
        self, day_folder, tool, bin_folder, clock
    ):
        # R4 sits exactly where the ladder needs it: after the tolerant read has
        # told the two damage diseases apart, and before any cut. This test proves
        # the order, with the rung answering "nothing usable".
        person = day_folder / "Alif"
        person.mkdir()
        broken = write_clip(person, "Alif_260105_233000.mp4", tool)
        del tool.media[str(broken)]
        asked = []

        engine = make_engine(day_folder, tool, bin_folder, clock)

        def rebuild(person_name, path, name, relative, readable, scratch, survey=()):
            asked.append((relative, readable, [list(c) for c in tool.commands]))
            return None

        engine._index_rebuild_rung = rebuild
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        # The rung was asked exactly once, after the tolerant read had already
        # run, and no cut was ever made of a Clip that does not open.
        assert len(asked) == 1
        assert any("-err_detect" in command for command in asked[0][2])
        assert cuts(tool) == []
        # Nothing of the ladder is left behind.
        assert not list(person.glob(TEMP_PREFIX + "*"))


# ---------------------------------------------------------------------------
# The guard rails: a Clip still being written, a screen Clip, a broken tool
# ---------------------------------------------------------------------------

class TestTheLadderNeverTouchesWhatItShouldNot:
    """The growth guard, the screen Clips and a broken tool all keep their rules."""

    def test_a_clip_still_being_written_is_waited_for_and_never_healed(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_231500.mp4", tool)
        damage(
            tool,
            source,
            readable=5.0,
            declared=10.0,
            pieces=[(150, 5.0)],
        )

        # The recorder keeps writing for the whole run, so the Clip never settles.
        def keep_growing():
            tool.media[str(source)] = (300, 10.0)
            with open(source, "ab") as handle:
                handle.write(b"more")

        engine = make_engine(
            day_folder, tool, bin_folder, clock, max_wait_seconds=30.0
        )
        clock.on_sleep.append(keep_growing)
        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        assert source.is_file()
        assert tolerant_reads(tool) == []
        assert cuts(tool) == []

    def test_a_screen_clip_at_the_top_is_never_healed(
        self, day_folder, tool, bin_folder, clock
    ):
        # A nameless Clip at the top level is a screen Clip: read, reported, never
        # touched, even when the recording tool cannot open it.
        screen = write_clip(day_folder, "20260105_230000.mp4", tool)
        del tool.media[str(screen)]

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert screen.is_file()
        assert tolerant_reads(tool) == []
        assert cuts(tool) == []
        assert result.summary.screen_clips == 1

    def test_a_tool_that_vanishes_during_the_ladder_leaves_the_clip_undecided(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_231500.mp4", tool)
        tool.damaged_clips.add(str(source))
        # Nothing in it is readable at all: its sound is corrupt too, so it is no
        # Picture Rescue — a rescue keeps real sound, and this Clip has none.
        tool.sounds[str(source)] = SOUND_CORRUPT

        def explode(command):
            if "-err_detect" in command or (
                "-f" in command and command[command.index("-f") + 1] == "segment"
            ):
                raise OSError("the tool vanished")
            return tool(command)

        result = make_engine(
            day_folder, tool, bin_folder, clock, runner=explode
        ).run()

        # A launch failure in a later rung decides nothing: the Clip stays
        # undecided, its Original stays put, and no loss mark is invented.
        assert result.exit_code == EXIT_STOPPED
        assert source.is_file()
        assert not list(person.glob(TEMP_PREFIX + "*"))
        assert note_kinds(day_folder, SALVAGED_LINE) == []
        assert note_kinds(day_folder, LOST_LINE) == []
        assert len(note_kinds(day_folder, "ATTEMPT")) == 1

        # Once the tool answers again, one healthy run finishes the day.
        healthy = make_engine(day_folder, tool, bin_folder, clock).run()
        assert healthy.exit_code == EXIT_COMPLETE, healthy.reason
        assert (day_folder / "Alif_20260105_231500.mp4").is_file()
        assert len(note_kinds(day_folder, "ATTEMPT")) == 1


# ---------------------------------------------------------------------------
# The done marks, and the note reader that must learn them
# ---------------------------------------------------------------------------

class TestTheHealingMarks:
    """SALVAGED and LOST are done marks, read back so a later run skips the Clip."""

    def test_the_note_reader_accepts_the_three_healing_kinds(self, tmp_path):
        path = tmp_path / DAY_NOTE_NAME
        path.write_text(
            "REBUILT   Alif/a.mp4  its picture index was rebuilt\n"
            "SALVAGED  Alif/b.mp4  only the readable parts could be kept; 1 m 12 s "
            "of it is missing\n"
            "LOST      Alif/c.mp4  nothing in it could be read\n",
            encoding="utf-8",
        )

        note = DayNote.load(str(tmp_path))

        assert note.count(cleanup_engine.NOTE_REBUILT) == 1
        assert note.count(cleanup_engine.NOTE_SALVAGED) == 1
        assert note.count(cleanup_engine.NOTE_LOST) == 1

    def test_all_three_healing_kinds_are_done_marks(self, tmp_path):
        note = DayNote(str(tmp_path / DAY_NOTE_NAME))
        for kind in (
            cleanup_engine.NOTE_REBUILT,
            cleanup_engine.NOTE_SALVAGED,
            cleanup_engine.NOTE_LOST,
        ):
            note.append(NoteRecord(kind, "Alif/x.mp4"))

        assert "Alif/x.mp4" in note.handled_paths()
        assert "alif/x.mp4" not in note.handled_paths()

    def test_a_salvaged_clip_is_never_healed_again(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        damage(
            tool,
            source,
            readable=5.0,
            declared=10.0,
            pieces=[(150, 5.0)],
        )
        make_engine(day_folder, tool, bin_folder, clock).run()

        # A second run finds the Clip marked and the folder finished: it asks the
        # ladder nothing, so no read and no cut may happen.
        before = len(tool.commands)
        second = make_engine(day_folder, tool, bin_folder, clock).run()

        assert second.exit_code == EXIT_COMPLETE
        assert [c for c in tool.commands[before:] if "-err_detect" in c] == []
        assert (
            [
                c
                for c in tool.commands[before:]
                if "-f" in c and c[c.index("-f") + 1] == "segment"
            ]
            == []
        )
        assert len(note_kinds(day_folder, SALVAGED_LINE)) == 1

    def test_a_lost_clip_is_never_healed_again(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        good = write_clip(person, "Alif_260105_230000.mp4", tool)
        broken = write_clip(person, "Alif_260105_233000.mp4", tool)
        del tool.media[str(broken)]
        # A rebuild that produces nothing usable, so the Clip really ends LOST.
        tool.rebuilds[str(broken)] = REBUILD_WRITES_NOTHING
        make_engine(day_folder, tool, bin_folder, clock).run()

        before = len(tool.commands)
        make_engine(day_folder, tool, bin_folder, clock).run()

        assert [c for c in tool.commands[before:] if "-err_detect" in c] == []
        assert broken.is_file()
        assert len(note_kinds(day_folder, LOST_LINE)) == 1


# ---------------------------------------------------------------------------
# One rung each, once per Clip
# ---------------------------------------------------------------------------

class TestTheRungsRunOnce:
    """Every rung is attempted at most once per Clip, and only on a damaged one."""

    def test_every_rung_that_lands_is_logged_as_it_happens(
        self, day_folder, tool, bin_folder, clock, caplog
    ):
        # The trail says what happened, in the order it happened: the damage was
        # found, the Clip could be read part of the way, it was cut, and the
        # pieces were judged. A crash mid-ladder must leave a log that is true up
        # to the last finished step, so nothing here is batched at the end.
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        damage(
            tool,
            source,
            readable=10.0,
            declared=10.0,
            pieces=[(150, 5.0), (150, 5.0)],
            sound=SOUND_CORRUPT,
        )

        caplog.set_level("INFO", logger="core.cleanup_engine")
        make_engine(day_folder, tool, bin_folder, clock).run()

        said = [record.getMessage() for record in caplog.records]
        damaged_at = next(
            index for index, line in enumerate(said) if "is damaged" in line
        )
        read_at = next(
            index for index, line in enumerate(said) if "opens and can be read" in line
        )
        cut_at = next(
            index for index, line in enumerate(said) if "was cut into 2 piece" in line
        )
        rescue_at = next(
            index for index, line in enumerate(said) if "has damaged sound" in line
        )
        assert damaged_at < read_at < cut_at < rescue_at


    def test_a_day_that_fails_writes_no_healing_mark_at_all(
        self, day_folder, tool, bin_folder, clock
    ):
        # The marks are done marks: writing one before the day file owns its name
        # would write off a Clip that no day ever used.
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        damage(
            tool,
            source,
            readable=10.0,
            declared=10.0,
            pieces=[(150, 5.0), (150, 5.0)],
        )
        real = tool.__call__

        def refuse_the_day(command):
            if "-filter_complex" in command:
                return test_seam.LegacyCommandOutcome(1, "encoder failed")
            return real(command)

        result = make_engine(
            day_folder, tool, bin_folder, clock, runner=refuse_the_day
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert source.is_file()
        assert note_kinds(day_folder, SALVAGED_LINE) == []
        assert note_kinds(day_folder, LOST_LINE) == []
        # Nothing of the ladder is left behind either.
        assert not list(person.glob(TEMP_PREFIX + "*"))

    def test_the_survey_finishes_before_the_first_copy_is_written(
        self, day_folder, tool, bin_folder, clock
    ):
        # The room a repair needs is asked about after the survey and before the
        # first copy exists, so a refusal there costs nothing. This test stands in
        # for the reserve's own ticket and proves the order: both read-only rungs
        # are done, nothing is on disk from the ladder, and the survey names the
        # Clips that will need a second copy.
        person = day_folder / "Alif"
        person.mkdir()
        good = write_clip(person, "Alif_260105_220000.mp4", tool)
        hurt = write_clip(person, "Alif_260105_230000.mp4", tool)
        damage(
            tool, hurt, readable=5.0, declared=10.0, pieces=[(150, 5.0)]
        )
        seen = {}

        engine = make_engine(day_folder, tool, bin_folder, clock)

        def reserve(person_name, survey):
            seen["cuts"] = cuts(tool)
            seen["files"] = sorted(path.name for path in person.iterdir())
            seen["damaged"] = [entry.relative for entry in survey if entry.damaged]
            seen["healthy"] = [entry.relative for entry in survey if not entry.damaged]
            return None

        engine._repair_room_problem = reserve
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert seen["cuts"] == []
        assert seen["files"] == [good.name, hurt.name]
        assert seen["damaged"] == ["Alif/Alif_260105_230000.mp4"]
        assert seen["healthy"] == ["Alif/Alif_260105_220000.mp4"]

    def test_a_piece_that_fails_is_measured_once_more_before_it_is_dropped(
        self, day_folder, tool, bin_folder, clock
    ):
        # The second reading is the one that decides: a fault is never forgiven,
        # and a good piece is never dropped over one bad reading. A piece that
        # fails both times is dropped whole.
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        damage(
            tool,
            source,
            readable=10.0,
            declared=10.0,
            pieces=[(150, 5.0), (0, 0.0)],
        )

        make_engine(day_folder, tool, bin_folder, clock).run()

        measured = [
            command
            for command in tool.commands
            if "piece-001-" in " ".join(command)
        ]
        # Three measurements make one reading (the picture, its count through the
        # day's conversion, and the sound), and a failed reading is taken again.
        assert len(measured) == 6

    def test_each_damaged_clip_is_read_once_and_cut_once(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        first = write_clip(
            person, "Alif_260105_230000.mp4", tool, frames=300, seconds=10.0
        )
        second = write_clip(
            person, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0
        )
        healthy = write_clip(
            person, "Alif_260105_235000.mp4", tool, frames=300, seconds=10.0
        )
        damage(
            tool, first, readable=10.0, declared=10.0, pieces=[(150, 5.0), (150, 5.0)]
        )
        damage(
            tool, second, readable=10.0, declared=10.0, pieces=[(150, 5.0), (150, 5.0)]
        )

        make_engine(day_folder, tool, bin_folder, clock).run()

        assert len(tolerant_reads(tool)) == 2
        assert len(cuts(tool)) == 2
        # The healthy Clip's name never appears in a rung's command.
        for command in output_commands(tool):
            assert os.path.basename(str(healthy)) not in command
        # Nothing was lost: every piece of both damaged Clips was clean, so the
        # marks say so rather than reading "0 s of it is missing".
        salvaged = note_kinds(day_folder, SALVAGED_LINE)
        assert len(salvaged) == 2
        assert all("no part of it is missing" in line for line in salvaged)


def output_commands(tool):
    """Return every command that names a file, for "was this Clip asked about"."""
    return [" ".join(command) for command in ladder_commands(tool)]


# ---------------------------------------------------------------------------
# R4: the index rebuild, its reference search and its three outcomes
# ---------------------------------------------------------------------------

REBUILD_OUTPUT_FLAG = "-dst"


def rebuilds(tool):
    """Return every rebuild of the index-rebuild program, in order."""
    return [
        command for command in tool.commands if REBUILD_OUTPUT_FLAG in command
    ]


def rebuild_command_for(tool, broken):
    """Return the one rebuild command naming *broken*, or fail."""
    matching = [command for command in rebuilds(tool) if command[-1] == str(broken)]
    assert len(matching) == 1, matching
    return matching[0]


def spoken(tool, source):
    """Return what a rebuild of *source* makes its output hold."""
    return tool.rebuilds.get(str(source))


def rebuild_into(tool, broken, frames=300, seconds=10.0):
    """Script the rebuild program: *broken* rebuilds into these numbers."""
    tool.rebuilds[str(broken)] = (frames, seconds)


class TestTheRebuiltIndex:
    """Family A is repaired against a healthy Clip, and only what it says is used."""

    def test_a_rebuilt_clip_is_admitted_whole_and_marked(
        self, day_folder, tool, bin_folder, clock, caplog
    ):
        # One Clip in the folder will not open; another healthy Clip of the same
        # recording is there to rebuild it against. The rebuild verifies, so the
        # Clip is admitted whole, as one unit, with the REBUILT done mark.
        alif = day_folder / "Alif"
        alif.mkdir()
        broken = write_clip(
            alif, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0
        )
        del tool.media[str(broken)]
        rebuild_into(tool, broken, frames=300, seconds=10.0)
        bilal = day_folder / "Bilal"
        bilal.mkdir()
        reference = write_clip(
            bilal, "Bilal_260105_225000.mp4", tool, frames=300, seconds=10.0
        )

        caplog.set_level("INFO", logger="core.cleanup_engine")
        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        # The day is the broken Clip's own name, and the rebuild was its one unit,
        # so the day took the one-Clip path: nothing was merged.
        assert (day_folder / "Alif_20260105_233000.mp4").is_file()
        assert not broken.exists()
        assert result.summary.merged == 0
        rebuilt = note_kinds(day_folder, REBUILT_LINE)
        assert len(rebuilt) == 1
        assert rebuilt[0] == (
            "REBUILT   Alif/Alif_260105_233000.mp4  its picture index was "
            "rebuilt from another Clip of the same recording"
        )
        said = " ".join(record.getMessage() for record in caplog.records)
        assert f'"{broken.name}" {REBUILT_SAID}' in said
        # The rebuild really ran, against the healthy Clip, and it wrote its own
        # file under the temporary name (the scratch rule).
        command = rebuild_command_for(tool, broken)
        assert command[-2] == str(reference)
        destination = command[command.index(REBUILD_OUTPUT_FLAG) + 1]
        assert os.path.basename(destination).startswith(TEMP_PREFIX)
        # Nothing of the ladder is left behind.
        assert not list(alif.glob(TEMP_PREFIX + "*"))

    def test_nothing_a_person_reads_carries_a_path_flag_or_exit_code(
        self, day_folder, tool, bin_folder, clock, caplog
    ):
        # Every word a person reads comes from the note, the console summary or
        # the log. None of them may name a folder, an executable, a command-line
        # flag or an exit code; only the readiness line names the program's path,
        # and only because it tells an operator how to fix an installation.
        alif = day_folder / "Alif"
        alif.mkdir()
        broken = write_clip(
            alif, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0
        )
        del tool.media[str(broken)]
        rebuild_into(tool, broken, frames=300, seconds=10.0)
        bilal = day_folder / "Bilal"
        bilal.mkdir()
        write_clip(bilal, "Bilal_260105_225000.mp4", tool, frames=300, seconds=10.0)

        caplog.set_level("DEBUG", logger="core.cleanup_engine")
        result = make_engine(day_folder, tool, bin_folder, clock).run()

        read = "\n".join(
            [record.getMessage() for record in caplog.records]
            + note_lines(day_folder)
            + list(result.summary.report_lines())
            + list(result.messages)
        )
        forbidden = [
            str(day_folder),
            os.path.dirname(str(day_folder)),
            "-dst",
            "-err_detect",
            ".exe",
            index_rebuild.PROGRAM_NAME,
            "exit code",
            "stderr",
            "stdout",
        ]
        for text in forbidden:
            assert text not in read, f"a person read '{text}'"
        # The one place a path is allowed is the readiness line that names what
        # the operator must fix, and that line is not part of a person's report.
        unhappy = index_rebuild.NOT_FOUND_SENTENCE.format(path=r"C:\nowhere\x.exe")
        assert r"C:\nowhere\x.exe" in unhappy
        assert r"C:\nowhere" not in read

    def test_the_reference_is_only_read_and_never_marked(
        self, day_folder, tool, bin_folder, clock
    ):
        # The reference is a healthy Clip of another person's day, so that day
        # recycles it like any Original. What must never happen is a healing mark
        # against it: it was read, and that is all R4 did with it.
        alif = day_folder / "Alif"
        alif.mkdir()
        broken = write_clip(
            alif, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0
        )
        del tool.media[str(broken)]
        rebuild_into(tool, broken, frames=300, seconds=10.0)
        bilal = day_folder / "Bilal"
        bilal.mkdir()
        reference = write_clip(
            bilal, "Bilal_260105_225000.mp4", tool, frames=300, seconds=10.0
        )
        before = reference.read_bytes()

        make_engine(day_folder, tool, bin_folder, clock).run()

        # Its bytes reach the recycle bin exactly as they were…
        recycled = bin_folder / reference.name
        assert recycled.is_file()
        assert recycled.read_bytes() == before
        # …and no healing mark names it: R4 never wrote a line about a reference.
        for line in note_lines(day_folder):
            for kind in (LOST_LINE, SALVAGED_LINE, REBUILT_LINE, "UNREADABLE"):
                if line.startswith(kind):
                    assert f"Bilal/{reference.name}" not in line

    def test_the_rebuild_carries_no_picture_re_encode(
        self, day_folder, tool, bin_folder, clock
    ):
        # The rebuild copies the picture bytes; the day's own closure then treats
        # the sound. So the rebuild command carries no encoder at all, and the
        # day file's picture is a copy (`-c:v copy`).
        alif = day_folder / "Alif"
        alif.mkdir()
        broken = write_clip(
            alif, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0
        )
        del tool.media[str(broken)]
        rebuild_into(tool, broken, frames=300, seconds=10.0)
        bilal = day_folder / "Bilal"
        bilal.mkdir()
        write_clip(bilal, "Bilal_260105_225000.mp4", tool, frames=300, seconds=10.0)

        make_engine(day_folder, tool, bin_folder, clock).run()

        command = rebuild_command_for(tool, broken)
        assert "-c:v" not in command
        assert "-c:a" not in command
        assert "-filter_complex" not in command
        # The one-Clip path copies the picture: the two closures (one per person,
        # since the rebuild emits a file of its own before them).
        closing = [
            command
            for command in tool.single_clip_commands()
            if not command[0].endswith("untrunc.exe")
        ]
        assert len(closing) == 2
        for one in closing:
            assert one[one.index("-c:v") + 1] == "copy"

    def test_a_rebuilt_clip_is_never_healed_again(
        self, day_folder, tool, bin_folder, clock
    ):
        alif = day_folder / "Alif"
        alif.mkdir()
        broken = write_clip(
            alif, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0
        )
        del tool.media[str(broken)]
        rebuild_into(tool, broken, frames=300, seconds=10.0)
        bilal = day_folder / "Bilal"
        bilal.mkdir()
        write_clip(bilal, "Bilal_260105_225000.mp4", tool, frames=300, seconds=10.0)
        make_engine(day_folder, tool, bin_folder, clock).run()

        # The REBUILT line is a done mark: the second run asks the ladder nothing
        # and starts no rebuild.
        before = len(tool.commands)
        second = make_engine(day_folder, tool, bin_folder, clock).run()

        assert second.exit_code == EXIT_COMPLETE
        assert [c for c in tool.commands[before:] if "-dst" in c] == []
        assert [c for c in tool.commands[before:] if "-err_detect" in c] == []
        assert len(note_kinds(day_folder, REBUILT_LINE)) == 1

    def test_the_reference_is_the_most_recent_healthy_clip_of_the_same_person(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        older = write_clip(person, "Alif_260105_210000.mp4", tool)
        newer = write_clip(person, "Alif_260105_220000.mp4", tool)
        broken = write_clip(person, "Alif_260105_233000.mp4", tool)
        del tool.media[str(broken)]
        rebuild_into(tool, broken, frames=300, seconds=10.0)

        make_engine(day_folder, tool, bin_folder, clock).run()

        command = rebuild_command_for(tool, broken)
        assert command[-2] == str(newer)
        assert command[-2] != str(older)
        # The broken Clip itself is never its own reference.
        assert command[-2] != str(broken)

    def test_a_healthy_clip_from_another_person_folder_is_used_when_none_is_here(
        self, day_folder, tool, bin_folder, clock
    ):
        # This is what lets a one-Clip day heal: the recorder's command line is
        # the same across Person Folders of one Day Folder.
        alif = day_folder / "Alif"
        alif.mkdir()
        broken = write_clip(alif, "Alif_260105_233000.mp4", tool)
        del tool.media[str(broken)]
        rebuild_into(tool, broken, frames=300, seconds=10.0)
        bilal = day_folder / "Bilal"
        bilal.mkdir()
        reference = write_clip(bilal, "Bilal_260105_231500.mp4", tool)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        command = rebuild_command_for(tool, broken)
        assert command[-2] == str(reference)
        assert len(note_kinds(day_folder, REBUILT_LINE)) == 1

    def test_a_reference_from_another_day_folder_is_never_used(
        self, day_folder, tool, bin_folder, clock
    ):
        # Settings can change between days, which is the documented failure mode,
        # so a Clip outside this Day Folder is never a reference. With no
        # reference at all the Clip is named and the ladder moves on.
        person = day_folder / "Alif"
        person.mkdir()
        broken = write_clip(person, "Alif_260105_233000.mp4", tool)
        del tool.media[str(broken)]
        rebuild_into(tool, broken, frames=300, seconds=10.0)
        elsewhere = day_folder.parent / "Clips-20260104"
        elsewhere.mkdir()
        write_clip(elsewhere, "Alif_260104_233000.mp4", tool)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert rebuilds(tool) == []
        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert broken.is_file()
        assert note_kinds(day_folder, LOST_LINE) != []

    def test_no_healthy_clip_in_the_day_is_said_plainly(
        self, day_folder, tool, bin_folder, clock, caplog
    ):
        person = day_folder / "Alif"
        person.mkdir()
        broken = write_clip(person, "Alif_260105_233000.mp4", tool)
        del tool.media[str(broken)]
        rebuild_into(tool, broken, frames=300, seconds=10.0)
        before = snapshot(person)

        caplog.set_level("INFO", logger="core.cleanup_engine")
        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        said = " ".join(record.getMessage() for record in caplog.records)
        assert f'"{broken.name}" {NO_REFERENCE_SAID}' in said
        # No rebuild was attempted without a reference. The drop is the Clip's
        # verdict, written in this run, and the day is settled.
        assert rebuilds(tool) == []
        # Every Clip is exactly where it lies; the only file that changed is the
        # note, which names the Clip lost and says why the day has no file.
        assert snapshot(person) == before
        assert note_kinds(day_folder, LOST_LINE) != []
        assert any(
            "complete=yes" in line for line in note_lines(day_folder)
        )

    def test_lost_adds_a_count_and_never_seconds(
        self, day_folder, tool, bin_folder, clock
    ):
        # A map-less Clip has no readable length, so inventing missing time would
        # break the honesty rule. The mark says only that nothing could be read.
        person = day_folder / "Alif"
        person.mkdir()
        good = write_clip(person, "Alif_260105_230000.mp4", tool)
        broken = write_clip(person, "Alif_260105_233000.mp4", tool)
        del tool.media[str(broken)]
        tool.declared[str(broken)] = None
        tool.rebuilds[str(broken)] = REBUILD_WRITES_NOTHING

        make_engine(day_folder, tool, bin_folder, clock).run()

        lost = note_kinds(day_folder, LOST_LINE)
        assert len(lost) == 1
        assert lost[0].endswith(
            "nothing in it could be read, so it was left untouched and nothing "
            "of it is in the day"
        )
        # No seconds anywhere on that line: a count, never a length.
        assert "s of it is missing" not in lost[0]
        assert not any("missing" in line for line in note_kinds(
            day_folder, SALVAGED_LINE
        ))


class TestAFailedRebuild:
    """A rung that ran and produced nothing usable is a failed rung, not a stop."""

    def test_a_rebuild_that_writes_nothing_falls_through_to_the_cut(
        self, day_folder, tool, bin_folder, clock, caplog
    ):
        person = day_folder / "Alif"
        person.mkdir()
        good = write_clip(person, "Alif_260105_230000.mp4", tool)
        broken = write_clip(person, "Alif_260105_233000.mp4", tool)
        del tool.media[str(broken)]
        tool.declared[str(broken)] = None
        tool.rebuilds[str(broken)] = REBUILD_WRITES_NOTHING

        caplog.set_level("INFO", logger="core.cleanup_engine")
        result = make_engine(day_folder, tool, bin_folder, clock).run()

        # The day still compiles from the good Clip, and the broken one is named.
        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert (day_folder / "Alif_20260105_230000.mp4").is_file()
        assert broken.is_file()
        assert len(note_kinds(day_folder, LOST_LINE)) == 1
        assert note_kinds(day_folder, REBUILT_LINE) == []
        said = " ".join(record.getMessage() for record in caplog.records)
        assert f'"{broken.name}" {REBUILD_NOTHING_SAID}' in said

    def test_a_rotten_rebuild_reenters_the_tolerant_read_exactly_once(
        self, day_folder, tool, bin_folder, clock, caplog
    ):
        # The rebuild produces a file that opens and can be read part of the way,
        # but not the whole width of the Clip. That re-enters R1 exactly once and
        # the ladder carries on at the cut: the readable part is kept and named.
        person = day_folder / "Alif"
        person.mkdir()
        reference = write_clip(
            person, "Alif_260105_225000.mp4", tool, frames=300, seconds=10.0
        )
        broken = write_clip(
            person, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0
        )
        del tool.media[str(broken)]
        rebuild_into(tool, broken, frames=150, seconds=5.0)
        tool.rebuild_damage.add(str(broken))
        # The rebuilt file's own tolerant read reaches five seconds of picture,
        # and its cut writes two pieces of it.
        rebuilt_output = person / (TEMP_PREFIX + "rebuilt-" + broken.name)
        tool.prefixes[str(rebuilt_output)] = 5.0
        tool.cut_plan[str(rebuilt_output)] = [(150, 5.0)]
        tool.declared[str(rebuilt_output)] = 10.0

        caplog.set_level("INFO", logger="core.cleanup_engine")
        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        said = " ".join(record.getMessage() for record in caplog.records)
        assert f'"{broken.name}" {REBUILD_KEPT_SAID}' in said
        # Exactly one tolerant read of the rebuilt file: the second R1.
        rebuilt_reads = [
            command
            for command in tolerant_reads(tool)
            if command[command.index("-i") + 1] == str(rebuilt_output)
        ]
        assert len(rebuilt_reads) == 1
        # The kept part is a Salvaged Piece, and the Clip is not marked rebuilt.
        salvaged = note_kinds(day_folder, SALVAGED_LINE)
        assert len(salvaged) == 1
        assert f"Alif/{broken.name}" in salvaged[0]
        assert note_kinds(day_folder, REBUILT_LINE) == []
        # Nothing of the ladder is left behind.
        assert not list(person.glob(TEMP_PREFIX + "*"))

    def test_a_rotten_rebuild_with_nothing_readable_is_dropped(
        self, day_folder, tool, bin_folder, clock, caplog
    ):
        person = day_folder / "Alif"
        person.mkdir()
        reference = write_clip(
            person, "Alif_260105_225000.mp4", tool, frames=300, seconds=10.0
        )
        broken = write_clip(
            person, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0
        )
        del tool.media[str(broken)]
        rebuild_into(tool, broken, frames=150, seconds=5.0)
        tool.rebuild_damage.add(str(broken))
        # The rebuilt file does not open on the tolerant read at all, so no part
        # of it can be kept: this is the failed rung with nothing readable.
        rebuilt_output = person / (TEMP_PREFIX + "rebuilt-" + broken.name)
        tool.tolerant_reads_return_nothing.add(str(rebuilt_output))

        caplog.set_level("INFO", logger="core.cleanup_engine")
        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert note_kinds(day_folder, LOST_LINE) != []
        said = " ".join(record.getMessage() for record in caplog.records)
        assert f'"{broken.name}" {REBUILD_NOTHING_SAID}' in said


class TestTheIndexToolStopsAnswering:
    """The narrow third row: it passed the check and then could not be started."""

    def test_that_one_persons_day_stops_and_the_others_carry_on(
        self, day_folder, tool, bin_folder, clock, caplog
    ):
        alif = day_folder / "Alif"
        alif.mkdir()
        reference = write_clip(
            alif, "Alif_260105_225000.mp4", tool, frames=300, seconds=10.0
        )
        broken = write_clip(
            alif, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0
        )
        del tool.media[str(broken)]
        tool.rebuilds[str(broken)] = REBUILD_VANISHES
        bilal = day_folder / "Bilal"
        bilal.mkdir()
        write_clip(bilal, "Bilal_260105_231500.mp4", tool)
        before = snapshot(alif)

        caplog.set_level("INFO", logger="core.cleanup_engine")
        result = make_engine(day_folder, tool, bin_folder, clock).run()

        # The run ends unfinished, and the day note says exactly why.
        assert result.exit_code == EXIT_STOPPED
        assert result.summary.complete is False
        assert result.summary.complete_line() == (
            "Day complete:   NO - the index rebuild tool stopped answering, so "
            "Alif's day was left unfinished. Run the cleanup by hand once it "
            "answers again."
        )
        # Nothing was decided about Alif's Clips: both are exactly where they
        # lay, and neither carries a done mark.
        assert snapshot(alif) == before
        assert broken.is_file() and reference.is_file()
        assert note_kinds(day_folder, LOST_LINE) == []
        assert note_kinds(day_folder, SALVAGED_LINE) == []
        assert note_kinds(day_folder, REBUILT_LINE) == []
        assert not list(alif.glob(TEMP_PREFIX + "*"))
        # Every other person's day carried on.
        assert (day_folder / "Bilal_20260105_231500.mp4").is_file()
        assert result.summary.fixed == 1
        # The person counts once, among the run's unfinished people, and is named
        # in the sentence a human reads.
        assert len(result.summary.unfinished) == 1
        assert result.summary.unfinished[0].startswith("Alif:")
        # Their Clips stayed in their folder, so the day names them as left behind.
        assert any(
            item.startswith("Alif/") for item in result.summary.left_behind
        )
        assert "complete=no" in summary_payloads(day_folder)[0]
        said = " ".join(record.getMessage() for record in caplog.records)
        assert f'"{broken.name}" {REBUILD_TOOL_GONE_SAID}' in said

    def test_the_ending_does_not_charge_a_lifetime_attempt_or_spend_a_build(
        self, day_folder, tool, bin_folder, clock
    ):
        # The stop comes before any build and before any mark, so a rerun is all
        # it takes once the tool answers again: the very same Clips heal.
        alif = day_folder / "Alif"
        alif.mkdir()
        reference = write_clip(
            alif, "Alif_260105_225000.mp4", tool, frames=300, seconds=10.0
        )
        broken = write_clip(
            alif, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0
        )
        del tool.media[str(broken)]
        tool.rebuilds[str(broken)] = REBUILD_VANISHES
        first = make_engine(day_folder, tool, bin_folder, clock).run()
        assert first.exit_code == EXIT_STOPPED

        # The tool answers again; the rerun heals the very same Clips.
        tool.rebuilds[str(broken)] = (300, 10.0)
        second = make_engine(day_folder, tool, bin_folder, clock).run()

        assert second.exit_code == EXIT_COMPLETE, second.reason
        # The rebuilt Clip and the healthy reference are both units of the day,
        # so the day takes the merged path under the first unit's own name.
        assert (day_folder / "Alif_20260105_225000.mp4").is_file()
        assert len(note_kinds(day_folder, REBUILT_LINE)) == 1


# ---------------------------------------------------------------------------
# One real damaged Clip, taken through the ladder by the real tool
# ---------------------------------------------------------------------------

needs_the_real_tool = pytest.mark.skipif(
    shutil.which("ffmpeg") is None,
    reason="ffmpeg is not on this machine's PATH; skipping the real salvage run.",
)


@needs_the_real_tool
def test_a_real_piece_is_judged_by_its_own_numbers(tmp_path):
    # The admission rule, against real files: a clean piece passes its own check
    # and a piece with rotten picture bytes fails it. The damaged-piece recipe is
    # the measured one (four thousand corrupt bytes in the middle of a two-second
    # Clip), and the armed decoder is what reports it.
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    clean = tmp_path / "piece-000-clean.mp4"
    rotten = tmp_path / (TEMP_PREFIX + "piece-001-rotten.mp4")
    write_a_real_clip(clean, seconds=2)
    write_a_real_clip(rotten, seconds=2)
    data = bytearray(Path(rotten).read_bytes())
    start = int(len(data) * 0.4)
    for index in range(start, min(start + 4000, len(data))):
        data[index] = 0xAB
    Path(rotten).write_bytes(bytes(data))

    engine = DayCleanup(str(day_folder), recycle=lambda path: None,
                        recycle_probe=lambda: None)

    good = engine._piece_numbers(str(clean))
    assert good is not None
    assert cleanup_checks.check_salvaged_piece(good).passed

    bad = engine._piece_numbers(str(rotten))
    assert bad is not None
    assert not cleanup_checks.check_salvaged_piece(bad).passed


def write_a_real_clip(path, seconds=2, rate=30):
    """Write a small real Clip with a picture and a sound, and no rot."""
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi",
            "-i", f"testsrc=size=320x240:rate={rate}:duration={seconds}",
            "-f", "lavfi",
            "-i", f"sine=frequency=440:sample_rate=44100:duration={seconds}",
            "-c:v", "libx264", "-preset", "ultrafast",
            "-c:a", "aac", "-shortest", str(path),
        ],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def strip_the_index(source, destination):
    """Copy *source* to *destination* without its top-level mp4 index.

    This is family A exactly: the picture bytes are copied and intact, and the
    `moov` atom that gives them a map is simply absent. Nothing can open it.
    """
    import struct

    data = Path(source).read_bytes()
    kept = bytearray()
    position = 0
    while position + 8 <= len(data):
        size = struct.unpack(">I", data[position:position + 4])[0]
        kind = data[position + 4:position + 8]
        if size == 1:
            size = struct.unpack(">Q", data[position + 8:position + 16])[0]
        elif size == 0:
            size = len(data) - position
        if kind != b"moov":
            kept += data[position:position + size]
        position += size
    Path(destination).write_bytes(bytes(kept))


needs_the_bundled_rebuild_program = pytest.mark.skipif(
    not os.path.isfile(index_rebuild.default_tool_path()),
    reason="the bundled index-rebuild program is not in this checkout",
)


@needs_the_real_tool
@needs_the_bundled_rebuild_program
def test_a_real_index_is_rebuilt_by_the_real_program(tmp_path):
    """Family A, end to end: the shipped program rebuilds a real broken Clip.

    The healthy reference and the broken copy hold the same two seconds of
    pictures and sound; only the index is missing. The startup check runs the
    shipped pair first, so a machine whose tool cannot work refuses here rather
    than writing anything off.
    """
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    alif = day_folder / "Alif"
    alif.mkdir()
    reference = alif / "Alif_260105_225000.mp4"
    broken = alif / "Alif_260105_233000.mp4"
    write_a_real_clip(reference, seconds=2)
    strip_the_index(reference, broken)
    assert broken.read_bytes() != reference.read_bytes()

    engine = DayCleanup(
        str(day_folder),
        recycle=lambda path: os.remove(path),
        recycle_probe=lambda: None,
        growth_check_seconds=0.1,
        wait_poll_seconds=0.1,
        disk_warn_bytes=1024 ** 2,
        disk_stop_bytes=1024,
    )
    result = engine.run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    # Two units (the rebuilt Clip and the healthy reference) became one file.
    assert (day_folder / "Alif_20260105_225000.mp4").is_file()
    assert not reference.exists() and not broken.exists()
    rebuilt = note_kinds(day_folder, REBUILT_LINE)
    assert len(rebuilt) == 1
    assert "Alif/Alif_260105_233000.mp4" in rebuilt[0]
    # Nothing of the ladder is left behind.
    assert not list(alif.glob(TEMP_PREFIX + "*"))
