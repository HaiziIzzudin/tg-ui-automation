"""What a run says must match the day that is on disk.

The measured defect was a summary that spoke of "her day file" on a day whose
day file was never written. These tests hold every sentence the run prints and
writes to five rules:

* no summary names a day file that does not exist;
* one verdict per person — the people line and the unfinished list never
  disagree;
* a day that produced nothing is "settled", never "healed";
* "Run the cleanup again" appears only where a machine is at fault;
* dropped and rescued material is said in the client's language, and the
  healed-day footnote stays beside the accepted limit of every recording.

Everything is driven through the same fakes the engine's own tests use, so the
assertions read the real note block a human would open.
"""
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from core import cleanup_engine
from core.cleanup_engine import (
    BLACK_PICTURE_NOTE,
    EMPTY_CLIP_NOTE,
    EXIT_COMPLETE,
    EXIT_STOPPED,
    HEALED_FOOTNOTE,
    NOTE_BLACK,
    NOTE_EMPTY,
    SETTLED_DAY_NOTE,
)

from test_cleanup_engine import (
    DAY_FOLDER_NAME,
    FakeClock,
    FakeRecordingTool,
    REBUILD_WRITES_NOTHING,
    make_engine,
    note_lines,
    summary_block,
    summary_payloads,
    write_clip,
)
from test_empty_clips import write_empty_clip
from test_picture_rescue import write_voice_clip
from test_one_run_settles import builds_failing_runner

# The two final note sentences, spelled here so a wording test cannot pass by
# repeating the implementation's own constant.
EMPTY_SENTENCE = (
    "nothing was ever recorded in this Clip, so it was left out, and nothing is "
    "missing because of it"
)
BLACK_SENTENCE = (
    "no picture was ever recorded in this Clip, so the day file carries a black "
    "picture in its place"
)
# The footnote the healed block keeps beside the accepted limit.
HEALED_FOOTNOTE_SAID = (
    "A healed day file contains only the parts that could be read; the day "
    "note says how much is missing."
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


def lost_clip(folder, tool, name):
    """Write one Clip nothing can be read from: it ends as a LOST done mark."""
    path = write_clip(folder, name, tool)
    del tool.media[str(path)]
    tool.rebuilds[str(path)] = REBUILD_WRITES_NOTHING
    return path


def report_text(result, day_folder):
    """Return every sentence this run says, note block included, as one text."""
    return "\n".join(
        list(result.summary.report_lines())
        + list(result.messages)
        + [result.ending_line()]
        + summary_block(day_folder)
    )


def people_line(block):
    return next(line for line in block if line.startswith("People:"))


# ---------------------------------------------------------------------------
# A settled day is never called healed
# ---------------------------------------------------------------------------

class TestADayThatProducedNothingIsSettled:
    """No day file, every Original kept, and the run says exactly that."""

    def test_a_day_of_losses_is_settled_and_never_counted_as_healed(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        lost_clip(person, tool, "Alif_260105_231500.mp4")

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        block = summary_block(day_folder)
        assert "Healed days:    0" in block
        assert not [line for line in block if line.startswith("Healed:")]
        assert "Settled days:   1" in block
        settled = [line for line in block if line.startswith("Settled:")]
        assert len(settled) == 1
        assert settled[0].startswith("Settled:        Alif - ")
        assert "1 Clip could not be read at all" in settled[0]
        # The same plain sentence the note itself carries for the ending.
        assert SETTLED_DAY_NOTE in settled[0]
        # The machine line says the same thing: nothing was healed.
        assert "healed=0" in summary_payloads(day_folder)[0]
        assert "lost=1" in summary_payloads(day_folder)[0]

    def test_no_sentence_names_a_day_file_that_does_not_exist(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        lost_clip(person, tool, "Alif_260105_231500.mp4")

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        text = report_text(result, day_folder) + "\n" + "\n".join(
            note_lines(day_folder)
        )
        assert "her day file" not in text.lower()
        assert "day file does not contain" not in text.lower()
        assert not (day_folder / "Alif_20260105_231500.mp4").exists()

    def test_a_day_of_empty_clips_is_said_in_the_clients_words(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        stub = write_empty_clip(person, "Alif_260105_232000.mp4", tool)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        block = summary_block(day_folder)
        assert "Healed days:    0" in block
        assert "Settled days:   1" in block
        text = "\n".join(block)
        assert "nothing was ever recorded" in text
        assert "her day file" not in text.lower()
        assert stub.is_file()

    def test_a_settled_day_keeps_its_originals_and_says_so(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        broken = lost_clip(person, tool, "Alif_260105_231500.mp4")

        make_engine(day_folder, tool, bin_folder, clock).run()
        again = make_engine(day_folder, tool, bin_folder, clock).run()

        assert again.exit_code == EXIT_COMPLETE, again.reason
        block = summary_block(day_folder)
        settled = [line for line in block if line.startswith("Settled:")]
        assert len(settled) == 1
        # The Originals are kept where they lie, so the folder is not emptied.
        assert "the Originals are kept exactly where they lie" in settled[0]
        assert broken.is_file()
        # And the same person is not also called unfinished.
        assert again.summary.unfinished == ()
        assert "(all finished)" in people_line(block)

    def test_a_day_whose_file_cannot_be_built_never_speaks_of_one(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        lost_clip(person, tool, "Alif_260105_230000.mp4")
        write_clip(person, "Alif_260105_231000.mp4", tool)
        write_clip(person, "Alif_260105_232000.mp4", tool)

        result = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            runner=builds_failing_runner(tool),
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert not (day_folder / "Alif_20260105_230000.mp4").exists()
        # The build failed, so there is no day file to speak of: the person is
        # named as unfinished, and no sentence claims a day file for them.
        assert len(result.summary.unfinished) == 1
        assert result.summary.unfinished[0].startswith("Alif:")
        text = report_text(result, day_folder)
        assert "her day file" not in text.lower()
        # A failed build is a verdict about the work, not a machine fault, so the
        # run never asks for another one.
        assert "cleanup again" not in text.lower()
        assert "by hand" not in text.lower()


# ---------------------------------------------------------------------------
# One verdict per person
# ---------------------------------------------------------------------------

class TestOneVerdictPerPerson:
    """The people line counts exactly the people the unfinished list names."""

    def test_a_machine_fault_counts_the_person_it_names(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        growing = write_clip(person, "Alif_260105_231500.mp4", tool)
        clock.on_sleep.append(
            lambda: growing.write_bytes(growing.read_bytes() + b"x")
        )

        result = make_engine(
            day_folder, tool, bin_folder, clock, max_wait_seconds=60.0
        ).run()

        assert result.exit_code == EXIT_STOPPED
        block = summary_block(day_folder)
        line = people_line(block)
        stopped = int(re.search(r"(\d+) stopped", line).group(1))
        assert stopped == len(result.summary.unfinished) == 1
        assert "(all finished)" not in line

    def test_a_run_that_never_reached_a_person_does_not_call_them_stopped(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        result = make_engine(
            day_folder, tool, bin_folder, clock, free_bytes=0
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert result.summary.unfinished == ()
        line = result.summary.people_line()
        assert "stopped" not in line
        assert "(all finished)" not in line

    def test_a_settled_person_is_finished_and_not_unfinished(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_empty_clip(person, "Alif_260105_232000.mp4", tool)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.summary.unfinished == ()
        block = summary_block(day_folder)
        assert "(all finished)" in people_line(block)
        assert not [line for line in block if line.startswith("Unfinished:")]

    def test_a_settled_person_and_a_failed_person_are_two_verdicts(
        self, day_folder, tool, bin_folder, clock
    ):
        settled = day_folder / "Alif"
        settled.mkdir()
        write_empty_clip(settled, "Alif_260105_232000.mp4", tool)
        failed = day_folder / "Bilal"
        failed.mkdir()
        growing = write_clip(failed, "Bilal_260105_231500.mp4", tool)
        clock.on_sleep.append(
            lambda: growing.write_bytes(growing.read_bytes() + b"x")
        )

        result = make_engine(
            day_folder, tool, bin_folder, clock, max_wait_seconds=60.0
        ).run()

        assert result.exit_code == EXIT_STOPPED
        block = summary_block(day_folder)
        line = people_line(block)
        stopped = int(re.search(r"(\d+) stopped", line).group(1))
        assert stopped == len(result.summary.unfinished) == 1
        assert result.summary.unfinished[0].startswith("Bilal:")
        settled_lines = [item for item in block if item.startswith("Settled:")]
        assert len(settled_lines) == 1 and "Alif" in settled_lines[0]
        # No person goes to the bin of the report twice.
        assert not [item for item in block if item.startswith("Healed:")]


# ---------------------------------------------------------------------------
# "Run the cleanup again" is only for a machine fault
# ---------------------------------------------------------------------------

class TestARerunIsAskedOnlyForAMachineFault:
    def test_a_failed_build_does_not_ask_for_another_run(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_230000.mp4", tool)
        write_clip(person, "Alif_260105_231000.mp4", tool)

        result = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            runner=builds_failing_runner(tool),
        ).run()

        assert result.exit_code == EXIT_STOPPED
        line = result.summary.complete_line()
        assert "cleanup again" not in line.lower()
        assert "by hand" not in line.lower()
        # The fact is still said, and the person is still named.
        assert "Alif" in line

    def test_the_failed_build_sentence_does_not_promise_a_manual_run(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_230000.mp4", tool)
        write_clip(person, "Alif_260105_231000.mp4", tool)

        result = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            runner=builds_failing_runner(tool),
        ).run()

        said = " ".join(result.messages) + " " + " ".join(result.summary.unfinished)
        assert "run by hand" not in said.lower()
        assert "are exactly where they lie" in said

    def test_a_machine_fault_does_ask_for_another_run(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        result = make_engine(
            day_folder, tool, bin_folder, clock, free_bytes=0
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert "Run the cleanup again once the cause is fixed" in (
            result.summary.complete_line()
        )


# ---------------------------------------------------------------------------
# Dropped and rescued material, in the client's language
# ---------------------------------------------------------------------------

class TestDroppedAndRescuedMaterialIsSaidPlainly:
    def test_a_dropped_empty_clip_is_named_in_the_summary(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)
        write_empty_clip(person, "Alif_260105_232000.mp4", tool)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        block = summary_block(day_folder)
        left_out = [line for line in block if line.startswith("Left out:")]
        assert len(left_out) == 1
        assert left_out[0].startswith("Left out:       Alif - 1 Clip:")
        assert "nothing was ever recorded" in left_out[0]
        # A day file was built, so this is not a settled day, and a Clip that
        # held nothing is not healing.
        assert "Settled days:   0" in block
        assert "Healed days:    0" in block

    def test_a_pictureless_clip_is_reported_settled_and_retained(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        voice = write_voice_clip(person, "Alif_260105_231500.mp4", tool)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        block = summary_block(day_folder)
        assert "Healed days:    0" in block
        assert "Settled days:   1" in block
        settled = [line for line in block if line.startswith("Settled:")]
        assert len(settled) == 1
        assert "broken" in settled[0]
        assert "recycled" in settled[0]
        assert not voice.exists()
        assert (bin_folder / voice.name).is_file()
        assert "missing=0" in summary_payloads(day_folder)[-1]
        # The footnote and the accepted limit both stay.
        assert HEALED_FOOTNOTE_SAID in block
        assert HEALED_FOOTNOTE in block


# ---------------------------------------------------------------------------
# The two final note sentences
# ---------------------------------------------------------------------------

class TestTheFinalNoteSentences:
    def test_the_empty_sentence_says_left_out_and_nothing_missing(self):
        assert EMPTY_CLIP_NOTE == EMPTY_SENTENCE

    def test_the_black_sentence_says_the_day_file_carries_a_black_picture(self):
        assert BLACK_PICTURE_NOTE == BLACK_SENTENCE

    def test_each_sentence_is_written_once_per_clip(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)
        write_empty_clip(person, "Alif_260105_232000.mp4", tool)
        write_voice_clip(person, "Alif_260105_233000.mp4", tool)

        make_engine(day_folder, tool, bin_folder, clock).run()

        text = "\n".join(note_lines(day_folder))
        assert text.count(EMPTY_SENTENCE) == 1
        # Windows picture-first leaves out the sound-only Clip without a BLACK
        # line; its own pictureless sentence is written once.
        from core.cleanup_engine import PICTURELESS_CLIP_NOTE

        assert text.count(PICTURELESS_CLIP_NOTE) == 1
        assert not any(line.startswith(NOTE_BLACK) for line in note_lines(day_folder))
        assert any(line.startswith(NOTE_EMPTY) for line in note_lines(day_folder))
