"""Tests for the Empty Clip: a Clip that holds nothing that was ever recorded.

An Empty Clip is a black picture that never changes over digital silence. It is
not damaged and it is not missing anything, so it never enters the healing
ladder. It yields no unit, it is named once in the day note, it contributes no
Missing Time, and its Original goes to the recycle bin with the day's other
Originals once the day file has passed.

The whole test is taken at the health read, in one of two ways:

* the picture is readable and at least 95 % of it is black and it is frozen from
  its first frame, and its sound is absent or peaks at or below -80 dB;
* the picture is not there at all (no picture stream), and its sound is empty
  in the same sense.

A Clip holding any real picture or any real sound is never named Empty. The
examples' real Clips have black tails and peaks of about -51 dB, and those are
nowhere near either bound.

The engine is driven through the same fakes the other engine tests use, so no
test starts a process: the picture's blackness and the sound's peak are scripted
facts, and the day note and the folder are what the assertions read.
"""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from core import cleanup_engine
from core import config
from core.cleanup_engine import (
    ATTEMPT_REASON,
    DAY_NOTE_NAME,
    EMPTY_CLIP_NOTE,
    EXIT_COMPLETE,
    EXIT_STOPPED,
    NOTE_ATTEMPT,
    NOTE_BLACK,
    NOTE_EMPTY,
    NOTE_FIXED,
    NOTE_LOST,
    NOTE_MERGED,
    DayNote,
)

from test_cleanup_engine import (
    DAY_FOLDER_NAME,
    FakeClock,
    FakeRecordingTool,
    SOUND_ABSENT,
    make_engine,
    note_lines,
    summary_payloads,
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


def write_empty_clip(
    folder,
    name,
    tool,
    *,
    frames=399,
    seconds=13.3,
    black_share=0.997,
    peak_db=-91.0,
    picture=True,
    frozen=True,
):
    """Write a Clip that holds nothing, and teach the fake tool what it holds.

    *black_share* is the part of the picture that is black, *peak_db* the
    loudest moment of its sound, and *picture* False writes the shape a Clip with
    no picture stream at all has: the ordinary picture read produces nothing.
    """
    path = write_clip(folder, name, tool, frames=frames, seconds=seconds)
    tool.media[str(path)] = (0 if not picture else frames, seconds)
    tool.blackness[str(path)] = (seconds * black_share, frozen)
    tool.peaks[str(path)] = peak_db
    if not picture:
        tool.pictureless.add(str(path))
    return path


def empty_lines(day_folder):
    """Return every EMPTY line the day note holds."""
    return [line for line in note_lines(day_folder) if line.startswith(NOTE_EMPTY)]


def black_lines(day_folder):
    """Return every BLACK line the day note holds."""
    return [
        line
        for line in note_lines(day_folder)
        if line.startswith(cleanup_engine.NOTE_BLACK)
    ]


# ---------------------------------------------------------------------------
# The two measured reads
# ---------------------------------------------------------------------------

class TestTheTwoContentReads:
    """The black-and-frozen read and the peak read are plain parsers."""

    def test_a_picture_report_is_read_as_its_black_time_and_its_freeze(self):
        report = (
            "frame=399\n"
            "out_time_us=13300000\n"
            "lavfi.freezedetect.freeze_start: 0\n"
            "black_start:0 black_end:13.266644 black_duration:13.266644\n"
        )

        content = cleanup_engine.parse_picture_content(report, 13.3)

        assert content == cleanup_engine.PictureContent(
            black_seconds=13.266644, frozen_from_start=True
        )

    def test_a_picture_that_never_spoke_is_no_answer_at_all(self):
        # A Clip whose picture cannot be decoded must never be called empty on
        # the strength of a missing answer.
        assert cleanup_engine.parse_picture_content("", 13.3) is None
        assert cleanup_engine.parse_picture_content(
            "Stream map '0:v:0' matches no streams.\n", 13.3
        ) is None

    def test_a_freeze_that_ends_before_the_picture_does_is_not_frozen(self):
        report = (
            "frame=399\n"
            "out_time_us=13300000\n"
            "lavfi.freezedetect.freeze_start: 0\n"
            "lavfi.freezedetect.freeze_end: 9.0\n"
            "black_start:0 black_end:13.266644 black_duration:13.266644\n"
        )

        content = cleanup_engine.parse_picture_content(report, 13.3)

        assert content is not None
        assert content.frozen_from_start is False

    def test_a_freeze_that_starts_late_is_not_frozen_from_the_first_frame(self):
        report = (
            "frame=399\n"
            "out_time_us=13300000\n"
            "lavfi.freezedetect.freeze_start: 5.0\n"
            "black_start:0 black_end:13.266644 black_duration:13.266644\n"
        )

        content = cleanup_engine.parse_picture_content(report, 13.3)

        assert content is not None
        assert content.frozen_from_start is False

    def test_the_black_share_is_taken_against_the_clips_own_length(self):
        all_black = cleanup_engine.PictureContent(
            black_seconds=13.3, frozen_from_start=True
        )
        just_over = cleanup_engine.PictureContent(
            black_seconds=13.3 * 0.951, frozen_from_start=True
        )
        just_under = cleanup_engine.PictureContent(
            black_seconds=13.3 * 0.949, frozen_from_start=True
        )

        assert all_black.holds_nothing(13.3) is True
        assert just_over.holds_nothing(13.3) is True
        assert just_under.holds_nothing(13.3) is False
        # A picture that changes is never empty, however black it is.
        assert (
            cleanup_engine.PictureContent(
                black_seconds=13.3, frozen_from_start=False
            ).holds_nothing(13.3)
            is False
        )

    def test_the_loudest_moment_is_read_in_decibels(self):
        report = (
            "[Parsed_volumedetect_0 @ 0x1] mean_volume: -81.3 dB\n"
            "[Parsed_volumedetect_0 @ 0x1] max_volume: -51.1 dB\n"
        )

        assert cleanup_engine.parse_sound_peak(report) == -51.1
        assert cleanup_engine.parse_sound_peak("") is None

    def test_a_peak_at_or_below_minus_eighty_is_silence(self):
        assert cleanup_engine.peak_says_silence(-91.0) is True
        assert cleanup_engine.peak_says_silence(-80.0) is True
        assert cleanup_engine.peak_says_silence(-79.9) is False
        assert cleanup_engine.peak_says_silence(-51.1) is False
        # A peak nobody measured is not silence: a Clip is never dropped on it.
        assert cleanup_engine.peak_says_silence(None) is False

    def test_the_header_says_whether_a_picture_stream_is_there_at_all(self):
        with_picture = (
            "  Stream #0:0[0x1](und): Video: h264 (High), yuv420p, 852x480\n"
            "  Stream #0:1[0x2](und): Audio: aac, 48000 Hz, stereo, fltp\n"
        )
        sound_only = "  Stream #0:0[0x1](und): Audio: aac, 48000 Hz, stereo, fltp\n"

        assert "Video" in cleanup_engine.parse_stream_kinds(with_picture)
        assert "Video" not in cleanup_engine.parse_stream_kinds(sound_only)
        assert cleanup_engine.parse_stream_kinds("") == frozenset()


# ---------------------------------------------------------------------------
# A Clip that holds nothing is named once and left out
# ---------------------------------------------------------------------------

class TestAnEmptyClipIsNamedAndDropped:
    """The nine stubs and the silent tail of the example day, in fake form."""

    def test_the_day_file_holds_only_the_real_clip_and_the_note_names_the_rest(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        real = write_clip(person, "Alif_260105_231500.mp4", tool, frames=300)
        stub = write_empty_clip(person, "Alif_260105_232000.mp4", tool)
        tail = write_empty_clip(
            person,
            "Alif_260105_232200.mp4",
            tool,
            frames=0,
            seconds=33.29,
            picture=False,
        )

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        lines = empty_lines(day_folder)
        assert len(lines) == 2
        assert all(EMPTY_CLIP_NOTE in line for line in lines)
        assert any(stub.name in line for line in lines)
        assert any(tail.name in line for line in lines)
        # The day file is the real Clip alone, under the real Clip's own name.
        final = day_folder / "Alif_20260105_231500.mp4"
        assert final.is_file()
        fixed = [line for line in note_lines(day_folder) if line.startswith("FIXED")]
        assert len(fixed) == 1
        assert "single-clip" in fixed[0]
        # Both Originals went to the bin with the day's other Originals, so the
        # Person Folder could be disposed of.
        assert (bin_folder / stub.name).is_file()
        assert (bin_folder / tail.name).is_file()
        assert not real.exists()
        assert not person.exists()

    def test_an_empty_clip_is_named_once_however_many_runs_read_the_day(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)
        write_empty_clip(person, "Alif_260105_232000.mp4", tool)

        make_engine(day_folder, tool, bin_folder, clock).run()
        before = len(empty_lines(day_folder))
        make_engine(day_folder, tool, bin_folder, clock).run()

        assert before == 1
        assert len(empty_lines(day_folder)) == 1

    def test_an_empty_clip_never_enters_the_healing_ladder(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)
        stub = write_empty_clip(person, "Alif_260105_232000.mp4", tool)
        tail = write_empty_clip(
            person,
            "Alif_260105_232200.mp4",
            tool,
            frames=0,
            seconds=33.29,
            picture=False,
        )

        engine = make_engine(day_folder, tool, bin_folder, clock)
        engine.run()

        # The health read is the only rung either Clip was taken through: no
        # tolerant read, no rebuild, no cut, no drop.
        assert engine.ladder_steps(stub) == ("R0",)
        assert engine.ladder_steps(tail) == ("R0",)

    def test_an_empty_clip_adds_no_missing_time_even_when_its_header_claims_some(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)
        stub = write_empty_clip(person, "Alif_260105_232000.mp4", tool)
        # A recorder that kept the file open through a reconnection storm says it
        # recorded a minute. Nothing was ever written behind that claim, and the
        # empty Clip contributes none of it as Missing Time.
        tool.declared[str(stub)] = 60.0

        engine = make_engine(day_folder, tool, bin_folder, clock)
        engine.run()

        payload = summary_payloads(day_folder)[-1]
        assert "missing=0" in payload
        assert "healed=0" in payload
        assert "lost=0" in payload

    def test_a_clip_already_marked_empty_is_never_read_again(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)
        stub = write_empty_clip(person, "Alif_260105_232000.mp4", tool)
        (day_folder / DAY_NOTE_NAME).write_text(
            f"{NOTE_EMPTY}  {person.name}/{stub.name}  {EMPTY_CLIP_NOTE}\n",
            encoding="utf-8",
        )

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        assert engine.ladder_steps(stub) == ()
        assert len(empty_lines(day_folder)) == 1


# ---------------------------------------------------------------------------
# A Clip that holds anything real is never Empty
# ---------------------------------------------------------------------------

class TestRealMaterialIsNeverEmpty:
    """The real Clips' black tails and quiet sound stay in the day file."""

    def test_a_real_clip_with_a_black_tail_keeps_its_place(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        tail = write_clip(
            person, "Alif_260105_231500.mp4", tool, frames=1220, seconds=40.666667
        )
        # Measured: black for its last 3.8 seconds of 40.7, sound peaking -51.1.
        tool.blackness[str(tail)] = (3.8, False)
        tool.peaks[str(tail)] = -51.1

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        assert empty_lines(day_folder) == []
        assert (day_folder / "Alif_20260105_231500.mp4").is_file()

    def test_a_black_frozen_picture_with_real_sound_is_kept(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        quiet = write_clip(person, "Alif_260105_231500.mp4", tool)
        tool.blackness[str(quiet)] = (13.2, True)
        # A picture that never changed, with a voice over it: something was
        # recorded, so the Clip is not empty and is not thrown away.
        tool.peaks[str(quiet)] = -20.0

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        assert empty_lines(day_folder) == []
        assert engine.ladder_steps(quiet) == ("R0",)
        assert (day_folder / "Alif_20260105_231500.mp4").is_file()

    def test_a_picture_that_changes_is_kept_however_black_it_is(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        flickering = write_clip(person, "Alif_260105_231500.mp4", tool)
        tool.blackness[str(flickering)] = (13.2, False)
        tool.peaks[str(flickering)] = -91.0

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        assert empty_lines(day_folder) == []
        assert (day_folder / "Alif_20260105_231500.mp4").is_file()

    def test_a_clip_with_no_picture_but_a_real_voice_is_not_empty(
        self, day_folder, tool, bin_folder, clock
    ):
        # `---_dot_dot_dot_---`'s shape: 67.6 seconds of live voice and no
        # picture. It is never Empty; Windows picture-first omits it and keeps
        # the exact Original, with no sound-only result and no black picture.
        person = day_folder / "Alif"
        person.mkdir()
        voice = write_empty_clip(
            person,
            "Alif_260105_231500.mp4",
            tool,
            frames=0,
            seconds=67.63,
            peak_db=-0.0,
            picture=False,
        )
        write_clip(person, "Alif_260105_233000.mp4", tool)

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert empty_lines(day_folder) == []
        assert engine.ladder_steps(voice) == ("R0",)
        assert black_lines(day_folder) == []
        assert not voice.exists()
        assert any(
            line.startswith(cleanup_engine.NOTE_PICTURELESS)
            for line in note_lines(day_folder)
        )
        assert "missing=0" in summary_payloads(day_folder)[-1]


# ---------------------------------------------------------------------------
# A machine fault is never a content verdict
# ---------------------------------------------------------------------------

def failing_on(tool, clip_name, *, header=False, picture=False, peak=False):
    """Return a runner that raises for one Clip's chosen readings.

    The raise stands for a machine fault: the recording tool could not be
    started, or it died, so the question was never answered. Every other reading
    is the fake tool's own.
    """
    real = tool.__call__

    def runner(command):
        command = list(command)
        text = " ".join(command)
        source = ""
        if "-i" in command:
            source = command[command.index("-i") + 1]
        same_clip = os.path.basename(str(source)) == clip_name
        header_read = (
            "-i" in command and "-progress" not in command and command[-1] != "-"
        )
        if same_clip and header and header_read:
            raise OSError("the recording tool could not be started")
        if same_clip and picture and "blackdetect" in text:
            raise OSError("the recording tool died while reading the picture")
        if same_clip and peak and "volumedetect" in text:
            raise OSError("the recording tool died while reading the sound")
        return real(command)

    return runner


class TestAMachineFaultIsNeverAContentVerdict:
    """A reading nobody could take decides nothing: no Empty, no rescue, no Lost."""

    def test_a_failed_stream_read_is_no_verdict_and_the_clip_is_kept(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        # A pictureless Clip over digital silence: the shape the Empty test would
        # have called Empty if a failed stream read counted as "no picture".
        clip = write_empty_clip(
            person,
            "Alif_260105_232000.mp4",
            tool,
            frames=0,
            seconds=33.29,
            picture=False,
        )

        result = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            runner=failing_on(tool, clip.name, header=True),
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert not empty_lines(day_folder)
        assert not [line for line in note_lines(day_folder)
                    if line.startswith(NOTE_LOST)]
        assert not black_lines(day_folder)
        assert not [line for line in note_lines(day_folder)
                    if line.startswith((NOTE_FIXED, NOTE_MERGED))]
        # It is a machine fault: unnamed for later, nothing marked done, file kept.
        attempts = [line for line in note_lines(day_folder)
                    if line.startswith(NOTE_ATTEMPT)]
        assert len(attempts) == 1 and ATTEMPT_REASON in attempts[0]
        assert clip.is_file()
        assert result.summary.unfinished

    def test_a_picture_voice_clip_is_never_rescued_on_a_failed_stream_read(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        clip = write_empty_clip(
            person,
            "Alif_260105_231500.mp4",
            tool,
            frames=0,
            seconds=67.63,
            peak_db=0.0,
            picture=False,
        )

        result = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            runner=failing_on(tool, clip.name, header=True),
        ).run()

        assert result.exit_code == EXIT_STOPPED
        # No black picture was invented for it: a rescue needs a real answer.
        assert not black_lines(day_folder)
        assert not [line for line in note_lines(day_folder)
                    if line.startswith((NOTE_EMPTY, NOTE_LOST))]
        assert clip.is_file()

    def test_a_failed_picture_probe_is_no_verdict_at_all(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        stub = write_empty_clip(person, "Alif_260105_232000.mp4", tool)

        result = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            runner=failing_on(tool, stub.name, picture=True),
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert not empty_lines(day_folder)
        assert not [line for line in note_lines(day_folder)
                    if line.startswith((NOTE_LOST, NOTE_BLACK))]
        assert stub.is_file()
        assert result.summary.unfinished

    def test_the_fault_decides_nothing_so_a_later_run_takes_the_clip(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        clip = write_empty_clip(
            person,
            "Alif_260105_232000.mp4",
            tool,
            frames=0,
            seconds=33.29,
            picture=False,
        )

        make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            runner=failing_on(tool, clip.name, header=True),
        ).run()
        # The machine answers again: the Clip is read and settled Empty, and the
        # day finishes as any all-empty day does.
        again = make_engine(day_folder, tool, bin_folder, clock).run()

        assert again.exit_code == EXIT_COMPLETE, again.reason
        assert len(empty_lines(day_folder)) == 1
        assert (
            len([line for line in note_lines(day_folder)
                 if line.startswith(NOTE_ATTEMPT)]) == 1
        )


# ---------------------------------------------------------------------------
# The switch
# ---------------------------------------------------------------------------

class TestTheEmptyClipsSwitch:
    """`keep` restores today's behaviour with no rebuild."""

    def test_keep_rides_the_empty_clip_into_the_day_file_as_it_always_did(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool, frames=300)
        stub = write_empty_clip(
            person, "Alif_260105_232000.mp4", tool, frames=300, seconds=10.0
        )

        engine = make_engine(
            day_folder, tool, bin_folder, clock, empty_clips="keep"
        )
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE
        assert empty_lines(day_folder) == []
        final = day_folder / "Alif_20260105_231500.mp4"
        assert final.is_file()
        # The stub is a unit of the day: the day is the merge of both Clips.
        merged = [line for line in note_lines(day_folder) if line.startswith("MERGED")]
        assert len(merged) == 1
        assert not stub.exists()

    def test_keep_asks_none_of_the_content_questions_at_all(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)
        write_empty_clip(person, "Alif_260105_232000.mp4", tool)

        make_engine(day_folder, tool, bin_folder, clock, empty_clips="keep").run()

        asked = " ".join(" ".join(command) for command in tool.commands)
        assert "blackdetect" not in asked
        assert "volumedetect" not in asked

    def test_an_unknown_word_means_the_live_answer(self, day_folder, tool, clock):
        engine = make_engine(
            day_folder, tool, None, clock, empty_clips="sometimes"
        )

        assert engine.empty_clips == "drop"


# ---------------------------------------------------------------------------
# The note kind and the setting
# ---------------------------------------------------------------------------

class TestTheEmptyKindAndTheSetting:
    """`EMPTY` is a done mark, written and read in the same release."""

    def test_the_note_reader_accepts_the_empty_kind_as_a_done_mark(self, tmp_path):
        note = tmp_path / DAY_NOTE_NAME
        note.write_text(
            f"{NOTE_EMPTY} Alif/Alif_260105_232000.mp4  {EMPTY_CLIP_NOTE}\n",
            encoding="utf-8",
        )

        loaded = DayNote.load(str(tmp_path))

        assert loaded.count(NOTE_EMPTY) == 1
        assert "Alif/Alif_260105_232000.mp4" in loaded.handled_paths()
        assert "alif/alif_260105_232000.mp4" not in loaded.handled_paths()

    def test_the_empty_kind_is_registered_wherever_kinds_are_listed(self):
        assert NOTE_EMPTY in cleanup_engine.NOTE_KINDS
        assert NOTE_EMPTY in cleanup_engine._DONE_KINDS

    def test_the_setting_reads_the_two_answers_and_falls_back_with_a_warning(
        self, caplog
    ):
        assert config.parse_empty_clips("drop") == "drop"
        assert config.parse_empty_clips("KEEP") == "keep"
        assert config.parse_empty_clips("  keep ") == "keep"
        with caplog.at_level("WARNING"):
            assert config.parse_empty_clips("sometimes") == "drop"
        assert any("CLEANUP_EMPTY_CLIPS" in line for line in caplog.text.splitlines())

    def test_the_hand_run_hands_its_setting_to_the_engine(self, monkeypatch):
        from core import config

        monkeypatch.setenv("CLEANUP_EMPTY_CLIPS", "keep")
        assert config.Config().empty_clips == "keep"
        monkeypatch.delenv("CLEANUP_EMPTY_CLIPS")
        assert config.Config().empty_clips == "drop"
