"""Exact person spelling through the shared Windows Daily Cleanup.

A Person Folder's own spelling is the exact archive name for its Clips. A
differently cased day file at the top is another person's finished file, and an
unrelated wrong-case leftover neither finishes nor blocks an exact cohort.

Every test drives the normal cleanup engine with the scripted recording tool,
a collecting recycle bin and the fake clock, using disposable folders only.
The December 10 example also runs through the hand-run entry program.
"""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from core import cleanup_engine
from core.cleanup_engine import (
    DAY_NOTE_NAME,
    EXIT_COMPLETE,
    EXIT_STOPPED,
)
import daily_cleanup

from test_cleanup_engine import (
    DAY_FOLDER_NAME,
    FakeClock,
    FakeRecordingTool,
    Settings,
    make_engine,
    note_lines,
    ready_index_check,
    summary_payloads,
    write_clip,
)


@pytest.fixture
def day_folder(tmp_path):
    folder = tmp_path / DAY_FOLDER_NAME
    folder.mkdir()
    return folder


@pytest.fixture
def december_day_folder(tmp_path):
    folder = tmp_path / "Clips-20261210"
    folder.mkdir()
    return folder


@pytest.fixture
def tool():
    return FakeRecordingTool()


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def bin_folder(tmp_path):
    folder = tmp_path / "recycle-bin"
    folder.mkdir()
    return folder


def bin_names(bin_folder):
    return sorted(path.name for path in Path(bin_folder).iterdir())


def write_note(day_folder, *lines):
    (day_folder / DAY_NOTE_NAME).write_text(
        "".join(line + "\n" for line in lines), encoding="utf-8"
    )


def note_kinds(day_folder, kind):
    return [line for line in note_lines(day_folder) if line.startswith(kind)]


def run_hand_entry(day_folder, tool, bin_folder, clock, monkeypatch):
    """Run daily_cleanup.main with every machine boundary faked."""
    monkeypatch.setenv("STREAMS_DISK_WARN_GB", "0.002")
    monkeypatch.setenv("STREAMS_DISK_STOP_GB", "0.001")
    monkeypatch.setenv("CLEANUP_GATE", "off")
    monkeypatch.setattr(daily_cleanup, "configure_logging", lambda *a, **k: None)
    original = daily_cleanup.DayCleanup

    def build(*args, **kwargs):
        kwargs.setdefault("runner", tool)
        kwargs.setdefault("rebuild_runner", tool)
        kwargs.setdefault("shape_reader", tool.shape)
        kwargs.setdefault("capability_probe", lambda: Settings())
        kwargs.setdefault("index_check", ready_index_check)
        kwargs.setdefault("recycle", _bin_writer(bin_folder))
        kwargs.setdefault("recycle_probe", lambda: None)
        kwargs.setdefault("free_space_bytes", lambda folder: 10 ** 13)
        kwargs.setdefault("clock", clock.monotonic)
        kwargs.setdefault("sleep", clock.sleep)
        kwargs.setdefault("growth_check_seconds", 0.0)
        return original(*args, **kwargs)

    monkeypatch.setattr(daily_cleanup, "DayCleanup", build)
    return daily_cleanup.main([str(day_folder)])


def _bin_writer(bin_folder):
    def recycle(path: str) -> None:
        import shutil

        shutil.move(path, os.path.join(str(bin_folder), os.path.basename(path)))

    return recycle


class TestDecember10Example:
    """An uppercase Adam file cannot finish a lowercase adam folder."""

    def test_recorded_uppercase_adam_does_not_suppress_lowercase_adam(
        self, december_day_folder, tool, bin_folder, clock
    ):
        day_folder = december_day_folder
        old = write_clip(
            day_folder,
            "Adam_20261210_001010.mp4",
            tool,
            content=b"old adam bytes",
        )
        person = day_folder / "adam"
        person.mkdir()
        clip = write_clip(person, "adam_20261210_180543.mp4", tool)
        write_note(
            day_folder,
            "FIXED     Adam_20261210_001010.mp4  single-clip, 10.0 seconds",
            "SKIPPED   adam/adam_20261210_180543.mp4  left where it is, "
            "because her day file is already at the top of the day folder",
            "COMPLETE  2026-12-11T04:00:00",
        )

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        new = day_folder / "adam_20261210_180543.mp4"
        assert new.is_file()
        assert old.read_bytes() == b"old adam bytes"
        # Only the lowercase Original and its emptied folder went to the bin.
        assert bin_names(bin_folder) == ["adam", clip.name]
        assert any(
            line.startswith("FIXED") and "adam_20261210_180543.mp4" in line
            for line in note_lines(day_folder)
        )
        # The uppercase and lowercase people are counted apart.
        payload = summary_payloads(day_folder)[-1]
        assert "people=2" in payload
        assert "promoted=2" in payload

    def test_the_december10_example_runs_through_the_hand_entry(
        self, december_day_folder, tool, bin_folder, clock, monkeypatch
    ):
        day_folder = december_day_folder
        old = write_clip(
            day_folder,
            "Adam_20261210_001010.mp4",
            tool,
            content=b"old adam bytes",
        )
        person = day_folder / "adam"
        person.mkdir()
        clip = write_clip(person, "adam_20261210_180543.mp4", tool)
        write_note(
            day_folder,
            "FIXED     Adam_20261210_001010.mp4  single-clip, 10.0 seconds",
            "SKIPPED   adam/adam_20261210_180543.mp4  left where it is, "
            "because her day file is already at the top of the day folder",
            "COMPLETE  2026-12-11T04:00:00",
        )

        code = run_hand_entry(day_folder, tool, bin_folder, clock, monkeypatch)

        assert code == EXIT_COMPLETE
        assert (day_folder / "adam_20261210_180543.mp4").is_file()
        assert old.read_bytes() == b"old adam bytes"
        assert bin_names(bin_folder) == ["adam", clip.name]

    def test_unrelated_wrong_case_unrecorded_final_does_not_block_alice(
        self, day_folder, tool, bin_folder, clock
    ):
        stray = write_clip(
            day_folder,
            "alice_20260105_010204.mp4",
            tool,
            content=b"stray lowercase bytes",
        )
        person = day_folder / "Alice"
        person.mkdir()
        clip = write_clip(person, "Alice_260105_010203.mp4", tool)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert (day_folder / "Alice_20260105_010203.mp4").is_file()
        assert stray.read_bytes() == b"stray lowercase bytes"
        assert bin_names(bin_folder) == ["Alice", clip.name]

    def test_stale_promotion_skip_and_complete_do_not_suppress_lowercase_work(
        self, december_day_folder, tool, bin_folder, clock
    ):
        day_folder = december_day_folder
        old = write_clip(
            day_folder,
            "Adam_20261210_001010.mp4",
            tool,
            content=b"old adam bytes",
        )
        person = day_folder / "adam"
        person.mkdir()
        clip = write_clip(person, "adam_20261210_180543.mp4", tool)
        write_note(
            day_folder,
            "PROMOTED  Adam_20261210_001010.mp4  her day file is already at "
            "the top of the day folder.",
            "SKIPPED   adam/adam_20261210_180543.mp4  left where it is, "
            "because her day file is already at the top of the day folder",
            "COMPLETE  2026-12-11T04:00:00",
        )

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert (day_folder / "adam_20261210_180543.mp4").is_file()
        assert old.read_bytes() == b"old adam bytes"
        assert bin_names(bin_folder) == ["adam", clip.name]


class TestNamedMismatchInPersonFolder:
    """A matching Clip is handled; mismatched names stay and are reported."""

    def test_matching_clip_is_processed_and_mismatched_clips_stay_reported(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alice"
        person.mkdir()
        matching = write_clip(person, "Alice_260105_230000.mp4", tool)
        wrong_case = write_clip(person, "alice_260105_233000.mp4", tool)
        other = write_clip(person, "Bob_260105_234000.mp4", tool)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        assert (day_folder / "Alice_20260105_230000.mp4").is_file()
        assert not matching.exists()
        assert wrong_case.read_bytes() == b"clip bytes"
        assert other.read_bytes() == b"clip bytes"
        assert bin_names(bin_folder) == [matching.name]
        assert any("Alice" in line for line in result.summary.unfinished)
        note = "\n".join(note_lines(day_folder))
        assert "Alice/alice_260105_233000.mp4" in note
        assert "Alice/Bob_260105_234000.mp4" in note
        assert "not this folder's exact name" in note
        left = [
            line
            for line in note_lines(day_folder)
            if line.startswith("SUMMARY") and "Left behind:" in line
        ]
        assert any("Alice/alice_260105_233000.mp4" in line for line in left)
        assert any("Alice/Bob_260105_234000.mp4" in line for line in left)

    def test_a_folder_with_only_mismatched_names_is_held_without_a_build(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alice"
        person.mkdir()
        wrong_case = write_clip(person, "alice_260105_233000.mp4", tool)
        write_note(day_folder, "COMPLETE  2026-01-06T04:00:00")

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        assert wrong_case.read_bytes() == b"clip bytes"
        assert bin_names(bin_folder) == []
        assert not list(day_folder.glob("Alice_20260105_*.mp4"))
        assert "not this folder's exact name" in "\n".join(note_lines(day_folder))
        assert "complete=no" in summary_payloads(day_folder)[-1]


class TestExactPublicationAndConflict:
    """A final name is published without replacement and a conflict stays put."""

    def test_an_occupied_case_alias_keeps_both_the_occupant_and_originals(
        self, day_folder, tool, bin_folder, clock
    ):
        occupied = write_clip(
            day_folder,
            "Alice_20260105_010203.mp4",
            tool,
            content=b"existing alias bytes",
        )
        person = day_folder / "alice"
        person.mkdir()
        source = write_clip(person, "alice_260105_010203.mp4", tool)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        assert occupied.read_bytes() == b"existing alias bytes"
        assert source.read_bytes() == b"clip bytes"
        assert bin_names(bin_folder) == []
        report = "\n".join(result.summary.unfinished)
        assert "alice_20260105_010203.mp4" in report
        assert "alice_20260105_010203.mp4" in "\n".join(note_lines(day_folder))

    def test_safe_independent_cohort_finishes_beside_an_aliased_cohort(
        self, day_folder, tool, bin_folder, clock
    ):
        occupied = write_clip(
            day_folder,
            "Alice_20260105_010203.mp4",
            tool,
            content=b"existing alias bytes",
        )
        alice = day_folder / "alice"
        alice.mkdir()
        alice_source = write_clip(alice, "alice_260105_010203.mp4", tool)
        bilal = day_folder / "Bilal"
        bilal.mkdir()
        bilal_source = write_clip(bilal, "Bilal_260105_020000.mp4", tool)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        assert occupied.read_bytes() == b"existing alias bytes"
        assert alice_source.read_bytes() == b"clip bytes"
        assert (day_folder / "Bilal_20260105_020000.mp4").is_file()
        assert not bilal_source.exists()
        assert bin_names(bin_folder) == ["Bilal", bilal_source.name]

    def test_a_new_occupant_after_inspection_is_not_overwritten(
        self, day_folder, tool, bin_folder, clock, monkeypatch
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_231500.mp4", tool)
        final = day_folder / "Alif_20260105_231500.mp4"
        real_lexists = os.path.lexists
        inserted = []

        def insert_after_inspection(path):
            if os.path.basename(str(path)) == final.name and not inserted:
                final.write_bytes(b"late occupant bytes")
                inserted.append(str(path))
                return False
            return real_lexists(path)

        monkeypatch.setattr(cleanup_engine.os.path, "lexists", insert_after_inspection)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        assert inserted
        assert final.read_bytes() == b"late occupant bytes"
        assert source.read_bytes() == b"clip bytes"
        assert bin_names(bin_folder) == []
        assert "Alif_20260105_231500.mp4" in result.summary.unfinished[0]


class TestDayFileCheckName:
    """The day-file proof requires the exact expected name."""

    def test_a_differently_cased_name_does_not_pass_the_name_check(self):
        from core import cleanup_checks

        passing = cleanup_checks.CheckResult(passed=True)
        mismatch = cleanup_checks.DayFileProof(
            expected_name="adam_20260105_010203.mp4",
            day_file_name="Adam_20260105_010203.mp4",
            verdict=passing,
        )
        exact = cleanup_checks.DayFileProof(
            expected_name="adam_20260105_010203.mp4",
            day_file_name="adam_20260105_010203.mp4",
            verdict=passing,
        )

        assert mismatch.name_matches is False
        assert mismatch.passed is False
        assert "adam_20260105_010203.mp4" in mismatch.reason
        assert exact.name_matches is True
        assert exact.passed is True


class TestExactCompletionControl:
    """A matching exact-name finish stays finished on a repeat run."""

    def test_exact_name_completion_and_repeat_run(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(person, "Alif_260105_231500.mp4", tool)

        first = make_engine(day_folder, tool, bin_folder, clock).run()
        assert first.exit_code == EXIT_COMPLETE, first.reason
        final = day_folder / "Alif_20260105_231500.mp4"
        recorded = final.read_bytes()
        bin_before = bin_names(bin_folder)

        second = make_engine(day_folder, tool, bin_folder, clock).run()

        assert second.exit_code == EXIT_COMPLETE, second.reason
        assert final.read_bytes() == recorded
        assert bin_names(bin_folder) == bin_before
        assert len(note_kinds(day_folder, "FIXED")) == 1
        assert "complete=yes" in summary_payloads(day_folder)[-1]
