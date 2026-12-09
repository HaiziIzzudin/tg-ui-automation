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

import cleanup_checks
import cleanup_engine
import clip_normalizer
from cleanup_engine import (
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
    SOUND_ABSENT,
    SOUND_CORRUPT,
    make_engine,
    note_lines,
    snapshot,
    write_clip,
)

# The note's kinds, named here so a wording test cannot pass by reading the
# implementation's own constant for the sentence it is checking.
SALVAGED_LINE = "SALVAGED"
LOST_LINE = "LOST"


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
        assert (person / "Alif_20260105_231500.mp4").is_file()

    def test_a_healthy_day_costs_the_same_measurements_as_before(
        self, day_folder, tool, bin_folder, clock
    ):
        # The health read is the Clip's own three decodes and nothing else, which
        # is exactly what a one-Clip day always paid for: three measurements of
        # the Clip, then the close and its check.
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        make_engine(day_folder, tool, bin_folder, clock).run()

        assert len(tool.commands) == 5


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
        assert (person / "Alif_20260105_231500.mp4").is_file()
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

        merging = tool.merge_commands()
        assert len(merging) == 1
        inputs = [
            merging[0][position + 1]
            for position, argument in enumerate(merging[0])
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
        assert (person / "Alif_20260105_231500.mp4").is_file()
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
    """A Clip that does not open is named, left where it lies, and never retried."""

    def test_a_clip_that_does_not_open_is_dropped_and_the_day_is_still_built(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        good = write_clip(person, "Alif_260105_230000.mp4", tool)
        broken = write_clip(person, "Alif_260105_233000.mp4", tool)
        del tool.media[str(broken)]
        tool.declared[str(broken)] = None

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        # The broken Clip is exactly where it lies, and the good one built the day.
        assert broken.is_file()
        assert not good.exists()
        lost = note_kinds(day_folder, LOST_LINE)
        assert len(lost) == 1
        assert "Alif/Alif_260105_233000.mp4" in lost[0]
        assert lost[0].endswith(
            "nothing in it could be read, so it was left untouched and the day "
            "file does not contain it"
        )
        # The day file holds the good Clip alone, so it took the one-Clip path.
        assert result.summary.fixed == 1

    def test_a_person_whose_clips_all_will_not_open_gives_up_without_a_day_file(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        broken = write_clip(person, "Alif_260105_233000.mp4", tool)
        del tool.media[str(broken)]
        before = snapshot(day_folder)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        # No day file, no mark, and every file exactly as it was: an empty day
        # file would look like a success and recycle the Original.
        assert snapshot(day_folder) == before
        assert result.summary.fixed == 0 and result.summary.merged == 0
        assert note_kinds(day_folder, LOST_LINE) == []
        assert note_kinds(day_folder, SALVAGED_LINE) == []
        assert len(result.summary.unfinished) == 1
        assert "nothing in Alif's Clips could be read" in result.summary.unfinished[0]

    def test_the_rebuild_seam_is_asked_after_the_read_and_before_the_cut(
        self, day_folder, tool, bin_folder, clock
    ):
        # The rung the index-rebuild ticket fills is asked exactly where the
        # ladder needs it. This test stands in for that ticket and proves the
        # seam: when it answers with a whole unit, no cut happens at all.
        person = day_folder / "Alif"
        person.mkdir()
        broken = write_clip(person, "Alif_260105_233000.mp4", tool)
        del tool.media[str(broken)]
        rebuilt = person / (TEMP_PREFIX + "rebuilt")
        rebuilt.write_bytes(b"rebuilt picture")
        tool.media[str(rebuilt)] = (300, 10.0)
        asked = []

        engine = make_engine(day_folder, tool, bin_folder, clock)

        def rebuild(person_name, path, name, relative, readable, scratch):
            asked.append((relative, readable, [list(c) for c in tool.commands]))
            return cleanup_engine.PreparedClip(
                path=str(rebuilt),
                name=name,
                facts=cleanup_engine.DecodedFacts(
                    frame_count=300, seconds=10.0, converted_frames=300
                ),
                origin=path,
            )

        engine._index_rebuild_rung = rebuild
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert len(asked) == 1
        # The rebuild was asked after the tolerant read had already run, and the
        # cut never happened because the rebuild answered first.
        assert any("-err_detect" in command for command in asked[0][2])
        assert cuts(tool) == []
        # The rebuilt file became the day, and the Original went to the bin.
        assert (person / "Alif_20260105_233000.mp4").is_file()
        assert not broken.exists()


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

    def test_a_tool_that_raises_on_every_rung_leaves_the_day_unfinished(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_231500.mp4", tool)
        tool.damaged_clips.add(str(source))

        def explode(command):
            if "-err_detect" in command or (
                "-f" in command and command[command.index("-f") + 1] == "segment"
            ):
                raise OSError("the tool vanished")
            return tool(command)

        result = make_engine(
            day_folder, tool, bin_folder, clock, runner=explode
        ).run()

        # Nothing raised out of the run, the Clip is untouched and the day is
        # reported unfinished with its own reason.
        assert result.exit_code == EXIT_STOPPED
        assert source.is_file()
        assert not list(person.glob(TEMP_PREFIX + "*"))
        assert note_kinds(day_folder, SALVAGED_LINE) == []
        assert note_kinds(day_folder, LOST_LINE) == []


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

        assert "alif/x.mp4" in note.handled_paths()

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

        caplog.set_level("INFO", logger="cleanup_engine")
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
                return clip_normalizer.CommandOutcome(1, "encoder failed")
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
