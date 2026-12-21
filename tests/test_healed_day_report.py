"""Tests for what a healed day says: the note, the summary and the log.

Everything here is driven through the same fakes the engine's own tests use:
a scripted recording tool, a folder that collects what would have gone to the
recycle bin, a fixed drive and a clock that only moves when the code sleeps.

A healed day is made from one of two shapes:

* a damaged Clip cut into clean pieces, which leaves Missing Time behind;
* a Clip nothing could be read from, which ends ``LOST`` and stays on disk.

The numbers the report must carry are read back from the day note in every
case, so a second run over the same folder reports the whole day and not only
its own work.
"""
import datetime
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from core import cleanup_engine
from core.cleanup_engine import (
    DAY_NOTE_NAME,
    EXIT_COMPLETE,
    DayNote,
    DaySummary,
    NoteError,
    TEMP_PREFIX,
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
from test_healing_ladder import damage, note_kinds

# The note's kinds, spelled here so a wording test cannot pass by reading the
# implementation's own constant for the line it is checking.
SALVAGED_LINE = "SALVAGED"
LOST_LINE = "LOST"
REBUILT_LINE = "REBUILT"
# A spelling of the rebuilt kind that does not come from the engine's constants.
NOTE_REBUILT_KIND = "REBUILT"

# The one footnote sentence the healed report adds, word for word.
HEALED_FOOTNOTE = (
    "A healed day file contains only the parts that could be read; the day "
    "note says how much is missing."
)
# The sentence the existing footnote keeps, which healing must never contradict.
ACCEPTED_LIMIT_SAID = (
    "A Clip always ends where the recorder died; nothing after that moment "
    "exists. A short Clip means the recorder stopped, not that the cleanup lost "
    "something."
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


def salvaged(folder, tool, name, *, readable, declared):
    """Write one Clip that opens and is rotten, and script its cut and Missing Time.

    *readable* is how much of it the tolerant read reaches and *declared* is what
    its own header says it recorded, so the difference is the Missing Time the
    report must name. The cut keeps the whole readable stretch as one clean
    piece, which is the simple shape this ticket's wording needs.
    """
    path = write_clip(
        folder, name, tool, frames=int(declared * 30), seconds=declared
    )
    damage(
        tool,
        path,
        readable=readable,
        declared=declared,
        pieces=[(int(readable * 30), readable)],
    )
    return path


def lost(folder, tool, name):
    """Write one Clip nothing can be read from: it ends as a LOST done mark."""
    path = write_clip(folder, name, tool)
    del tool.media[str(path)]
    tool.rebuilds[str(path)] = REBUILD_WRITES_NOTHING
    return path


def first_day_video(day_folder):
    """Return the one Clip-shaped file at the top of the Day Folder, or fail."""
    found = [
        path
        for path in Path(day_folder).iterdir()
        if path.is_file()
        and path.suffix == ".mp4"
        and not path.name.startswith(TEMP_PREFIX)
    ]
    assert len(found) == 1, found
    return found[0]


# ---------------------------------------------------------------------------
# The summary machine line
# ---------------------------------------------------------------------------

class TestTheSummaryMachineLine:
    """The four counts land after complete=, in the order the design pins."""

    def test_the_worked_line_of_the_design_parses(self):
        # The exact worked line of section 2.10, built by hand from its numbers.
        summary = DaySummary(
            day=datetime.date(2026, 11, 6),
            people=812,
            fixed=96,
            merged=703,
            recycled=799,
            skipped=3,
            screen_clips=0,
            complete=False,
            healed=41,
            missing_seconds=1847.0,
            lost=3,
            promoted=799,
        )

        assert summary.payload() == (
            "day=2026-11-06 people=812 fixed=96 merged=703 recycled=799 "
            "skipped=3 screen-clips=0 complete=no healed=41 missing=1847 lost=3 "
            "promoted=799"
        )

    def test_a_real_healed_day_carries_the_four_counts(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        salvaged(person, tool, "Alif_260105_231500.mp4", readable=72.0, declared=144.0)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        payload = summary_payloads(day_folder)[0]
        # Added after complete=, in this order, and with the real counts: one
        # person healed, 1 m 12 s missing, nothing lost, one day file at the top.
        assert payload.endswith(
            "complete=yes healed=1 missing=72 lost=0 promoted=1"
        )


# ---------------------------------------------------------------------------
# The sentences a human reads
# ---------------------------------------------------------------------------

class TestTheSentences:
    """Healed days, the person's own line, the top count and the footnote."""

    def test_a_healed_day_says_how_many_clips_and_how_much_time(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        salvaged(person, tool, "Alif_260105_231500.mp4", readable=72.0, declared=144.0)

        make_engine(day_folder, tool, bin_folder, clock).run()

        block = summary_block(day_folder)
        assert "Healed days:    1" in block
        assert (
            "Healed:         Alif - 1 Clip was damaged; 1 m 12 s is missing from "
            "her day file"
        ) in block
        assert "Day files at the top: 1" in block
        # The footnote gains one sentence, and the old one stays beside it.
        assert HEALED_FOOTNOTE in block
        assert ACCEPTED_LIMIT_SAID in block

    def test_a_clean_day_says_no_healed_line(self, day_folder, tool, bin_folder, clock):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        make_engine(day_folder, tool, bin_folder, clock).run()

        block = summary_block(day_folder)
        assert "Healed days:    0" in block
        assert not [line for line in block if line.startswith("Healed:")]
        assert "Day files at the top: 1" in block

    def test_a_lost_clip_grows_the_sentence_by_one_clause(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_225000.mp4", tool)
        lost(person, tool, "Alif_260105_231500.mp4")

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        block = summary_block(day_folder)
        # A Clip nothing could be read from is lost, not damaged: the two are
        # counted apart, so the sentence only carries the loss.
        assert (
            "Healed:         Alif - nothing is missing from her day file; 1 Clip "
            "could not be read at all, so her day file does not contain it"
        ) in block
        payload = summary_payloads(day_folder)[0]
        assert payload.endswith(
            "complete=yes healed=1 missing=0 lost=1 promoted=1"
        )


# ---------------------------------------------------------------------------
# Healed days are never unfinished
# ---------------------------------------------------------------------------

class TestAHealedDayIsNeverUnfinished:
    """Nobody this run finished is listed as unfinished, healed or not."""

    def test_the_pass_or_fail_line_counts_only_people_this_run_did_not_finish(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        salvaged(person, tool, "Alif_260105_231500.mp4", readable=72.0, declared=144.0)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert result.summary.unfinished == ()
        block = summary_block(day_folder)
        assert "Day complete:   yes" in block
        assert not [line for line in block if line.startswith("Unfinished:")]
        assert "People:         1 (all finished)" in block


# ---------------------------------------------------------------------------
# The note reader
# ---------------------------------------------------------------------------

class TestTheNoteReader:
    """The three healing kinds are read back in the release that writes them."""

    def test_the_three_kinds_load_from_a_hand_written_note(self, tmp_path):
        folder = tmp_path / DAY_FOLDER_NAME
        folder.mkdir()
        (folder / DAY_NOTE_NAME).write_text(
            "REBUILT   Alif/a.mp4  its picture index was rebuilt from another "
            "Clip of the same recording\n"
            "SALVAGED  Alif/b.mp4  only the readable parts could be kept; 1 m 12 s "
            "of it is missing\n"
            "LOST      Alif/c.mp4  nothing in it could be read, so it was left "
            "untouched and the day file does not contain it\n",
            encoding="utf-8",
        )

        note = DayNote.load(str(folder))

        assert note.count(NOTE_REBUILT_KIND) == 1
        assert note.count(SALVAGED_LINE) == 1
        assert note.count(LOST_LINE) == 1
        # All three are done marks: a later run never retries those Clips.
        assert {"Alif/a.mp4", "Alif/b.mp4", "Alif/c.mp4"} <= note.handled_paths()
        assert "alif/a.mp4" not in note.handled_paths()

    def test_an_unknown_kind_still_makes_the_note_unreadable(self, tmp_path):
        folder = tmp_path / DAY_FOLDER_NAME
        folder.mkdir()
        (folder / DAY_NOTE_NAME).write_text("HEALED    Alif/a.mp4  no\n", encoding="utf-8")

        with pytest.raises(NoteError):
            DayNote.load(str(folder))


# ---------------------------------------------------------------------------
# A resumed run reports the whole day
# ---------------------------------------------------------------------------

class TestAResumedRunReportsTheWholeDay:
    """The healing counts are read from the note, not counted per run."""

    def test_a_second_run_re_reads_every_healed_person(self, day_folder, tool, bin_folder, clock):
        alif = day_folder / "Alif"
        alif.mkdir()
        salvaged(alif, tool, "Alif_260105_231500.mp4", readable=72.0, declared=144.0)
        bilal = day_folder / "Bilal"
        bilal.mkdir()
        salvaged(bilal, tool, "Bilal_260105_231500.mp4", readable=90.0, declared=120.0)

        first = make_engine(day_folder, tool, bin_folder, clock).run()
        assert first.exit_code == EXIT_COMPLETE, first.reason

        again = make_engine(day_folder, tool, bin_folder, clock)
        second = again.run()

        assert second.exit_code == EXIT_COMPLETE, second.reason
        # 1 m 12 s for Alif and 30 s for Bilal, both read back from the note.
        assert second.summary.healed == 2
        assert second.summary.missing_seconds == 102.0
        assert second.summary.lost == 0
        assert second.summary.promoted == 2
        block = summary_block(day_folder)
        assert "Healed days:    2" in block
        assert (
            "Healed:         Bilal - 1 Clip was damaged; 30 s is missing from her "
            "day file"
        ) in block


# ---------------------------------------------------------------------------
# The log
# ---------------------------------------------------------------------------

class TestTheLog:
    """Plain lines as each rung lands, plus the day's own line."""

    def test_a_healed_day_ends_with_its_own_line(
        self, day_folder, tool, bin_folder, clock, caplog
    ):
        person = day_folder / "Alif"
        person.mkdir()
        salvaged(person, tool, "Alif_260105_231500.mp4", readable=72.0, declared=144.0)

        caplog.set_level("INFO", logger="core.cleanup_engine")
        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        said = [record.getMessage() for record in caplog.records]
        assert "Alif: day file written, healed - 1 m 12 s missing" in said

    def test_a_clean_day_says_no_healed_line(
        self, day_folder, tool, bin_folder, clock, caplog
    ):
        person = day_folder / "Alif"
        person.mkdir()
        write_clip(person, "Alif_260105_231500.mp4", tool)

        caplog.set_level("INFO", logger="core.cleanup_engine")
        make_engine(day_folder, tool, bin_folder, clock).run()

        said = [record.getMessage() for record in caplog.records]
        assert not [line for line in said if "day file written" in line]

    def test_a_healed_day_that_lost_nothing_says_so(
        self, day_folder, tool, bin_folder, clock, caplog
    ):
        # A Clip cut into clean pieces that kept every part of its declared
        # length: the day was healed and nothing is missing from it.
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        damage(tool, source, readable=10.0, declared=10.0, pieces=[(300, 10.0)])

        caplog.set_level("INFO", logger="core.cleanup_engine")
        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        said = [record.getMessage() for record in caplog.records]
        assert "Alif: day file written, healed - nothing is missing" in said
        assert (
            "Healed:         Alif - 1 Clip was damaged; nothing is missing from "
            "her day file"
        ) in summary_block(day_folder)

    def test_nothing_a_person_reads_carries_a_path_or_a_flag(
        self, day_folder, tool, bin_folder, clock, caplog
    ):
        person = day_folder / "Alif"
        person.mkdir()
        salvaged(person, tool, "Alif_260105_231500.mp4", readable=72.0, declared=144.0)

        caplog.set_level("DEBUG", logger="core.cleanup_engine")
        result = make_engine(day_folder, tool, bin_folder, clock).run()

        read = "\n".join(
            [record.getMessage() for record in caplog.records]
            + note_lines(day_folder)
            + list(result.summary.report_lines())
            + list(result.messages)
        )
        for forbidden in (
            str(day_folder),
            os.path.dirname(str(day_folder)),
            "-err_detect",
            ".exe",
            "exit code",
        ):
            assert forbidden not in read, f"a person read '{forbidden}'"


# ---------------------------------------------------------------------------
# The honesty rule
# ---------------------------------------------------------------------------

class TestTheRecordingStoppedHere:
    """A tail the recorder's own death explains is never Missing Time."""

    def test_a_short_tail_is_named_as_the_recording_stopping(
        self, day_folder, tool, bin_folder, clock, caplog
    ):
        # The first Clip is damaged in the middle: 1 m 12 s of it is Missing
        # Time. The last Clip is healthy and its own header declares ten
        # seconds while its pictures end at five: the recorder died there, and
        # nothing after that moment ever existed, so none of it is missing.
        person = day_folder / "Alif"
        person.mkdir()
        salvaged(person, tool, "Alif_260105_231500.mp4", readable=72.0, declared=144.0)
        short = write_clip(
            person, "Alif_260105_233000.mp4", tool, frames=150, seconds=5.0
        )
        tool.declared[str(short)] = 10.0

        caplog.set_level("INFO", logger="core.cleanup_engine")
        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        # The five seconds the recorder never wrote are not Missing Time.
        assert result.summary.missing_seconds == 72.0
        assert "missing=72" in summary_payloads(day_folder)[0]
        said = [record.getMessage() for record in caplog.records]
        assert (
            'Alif: "Alif_260105_233000.mp4": the recording stopped here, so '
            "nothing after that moment is missing from the day file"
        ) in said
        # The old footnote stays true under healing.
        assert ACCEPTED_LIMIT_SAID in summary_block(day_folder)


# ---------------------------------------------------------------------------
# The day file's name
# ---------------------------------------------------------------------------

class TestTheNameNeverChanges:
    """Only the note and the log say a day was healed; the name never does."""

    def test_a_healed_day_file_keeps_the_usual_name(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        salvaged(person, tool, "Alif_260105_231500.mp4", readable=72.0, declared=144.0)

        make_engine(day_folder, tool, bin_folder, clock).run()

        day_file = first_day_video(day_folder)
        assert day_file.name == "Alif_20260105_231500.mp4"
        # The marks that say it was healed live in the note, never in the name.
        assert note_kinds(day_folder, SALVAGED_LINE) != []
