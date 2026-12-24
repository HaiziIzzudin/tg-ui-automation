"""Windows cleanup exact Clip-name groups, destination slots and folder closeout.

Every test drives the shared cleanup engine with the scripted recording tool, a
collecting recycle bin and a fake clock on disposable roots only.
"""
import datetime
import os
import shutil
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import cleanup_engine, recording_claims
from core.cleanup_engine import (
    DAY_NOTE_NAME,
    EXIT_COMPLETE,
    EXIT_STOPPED,
)
from test_cleanup_engine import (
    FakeClock,
    FakeRecordingTool,
    make_engine,
    note_lines,
    summary_block,
    summary_payloads,
    write_clip,
)


@pytest.fixture
def day_folder(tmp_path):
    folder = tmp_path / "Clips-20260105"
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


def note_kinds(day_folder, kind):
    return [line for line in note_lines(day_folder) if line.startswith(kind)]


def put_day_file(day_folder, tool, name, *, frames, seconds, content=b"day bytes"):
    path = Path(day_folder) / name
    path.write_bytes(content)
    tool.media[str(path)] = (frames, seconds)
    tool.converted[str(path)] = frames
    return path


def enable_case_sensitive(path):
    if os.name != "nt":
        return True
    completed = subprocess.run(
        ["fsutil", "file", "setCaseSensitiveInfo", str(path), "enable"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return completed.returncode == 0


class TestGroupInventoryAndOrder:
    def test_exact_group_spans_misnamed_folders_and_keeps_other_groups_apart(
        self, day_folder, tool, bin_folder, clock
    ):
        first_folder = day_folder / "Alice"
        first_folder.mkdir()
        second_folder = day_folder / "Elsewhere"
        second_folder.mkdir()
        first = write_clip(
            first_folder, "Alice_260105_230000.mp4", tool, frames=300, seconds=10.0
        )
        foreign = write_clip(
            first_folder, "alice_260105_233000.mp4", tool, frames=300, seconds=10.0
        )
        late = write_clip(
            second_folder, "Alice_260105_231000.mp4", tool, frames=150, seconds=5.0
        )
        other = write_clip(
            second_folder, "Bob_260105_234000.mp4", tool, frames=300, seconds=10.0
        )

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        merged = day_folder / "Alice_20260105_230000.mp4"
        assert merged.is_file()
        assert (day_folder / "alice_20260105_233000.mp4").is_file()
        assert (day_folder / "Bob_20260105_234000.mp4").is_file()
        for original in (first, foreign, late, other):
            assert not original.exists()
        assert not first_folder.exists()
        assert not second_folder.exists()
        assert bin_names(bin_folder) == sorted(
            [
                "Alice",
                "Elsewhere",
                first.name,
                foreign.name,
                late.name,
                other.name,
            ]
        )
        note = "\n".join(note_lines(day_folder))
        assert "MERGED    Alice_20260105_230000.mp4" in note
        assert "FIXED     alice_20260105_233000.mp4" in note
        assert "FIXED     Bob_20260105_234000.mp4" in note
        block = "\n".join(summary_block(day_folder))
        assert "Group:          Alice - new result" in block
        assert "Group:          alice - new result" in block
        assert "Group:          Bob - new result" in block
        assert "Folders recycled: 2" in block

    def test_next_day_named_clip_in_folder_is_processed_with_the_group(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alice"
        person.mkdir()
        good = write_clip(person, "Alice_260105_230000.mp4", tool)
        next_day = write_clip(
            person,
            "Alice_260106_230000.mp4",
            tool,
            content=b"other day bytes",
        )

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert (day_folder / "Alice_20260105_230000.mp4").is_file()
        assert not good.exists()
        assert not next_day.exists()
        assert not person.exists()
        assert not result.summary.pending_originals
        assert "Recording Day 2026-01-06" not in "\n".join(
            note_lines(day_folder)
        )

    def test_after_midnight_clip_from_same_session_joins_the_day(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alice"
        person.mkdir()
        evening = write_clip(person, "Alice_260105_230000.mp4", tool)
        after_midnight = write_clip(
            person, "Alice_260106_001500.mp4", tool
        )

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert not evening.exists()
        assert not after_midnight.exists()
        assert (day_folder / "Alice_20260105_230000.mp4").is_file()
        block = "\n".join(summary_block(day_folder))
        assert "Day complete:   yes" in block
        assert "Recording Day 2026-01-06" not in "\n".join(
            note_lines(day_folder)
        )

    def test_duplicate_same_start_and_basename_holds_the_group(
        self, day_folder, tool, bin_folder, clock
    ):
        one = day_folder / "One"
        two = day_folder / "Two"
        one.mkdir()
        two.mkdir()
        first = write_clip(one, "Alice_260105_230000.mp4", tool, content=b"one")
        second = write_clip(two, "Alice_260105_230000.mp4", tool, content=b"two")

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        assert first.read_bytes() == b"one"
        assert second.read_bytes() == b"two"
        assert not list(day_folder.glob("Alice_*.mp4"))
        assert bin_names(bin_folder) == []
        assert one.is_dir() and two.is_dir()
        block = "\n".join(summary_block(day_folder))
        assert "Alice - unfinished" in block
        assert "two Clips" in block or "ambiguous" in block
        assert any(
            "One/Alice_260105_230000.mp4" in item
            for item in result.summary.pending_originals
        )

    def test_linked_input_holds_its_group_without_touching_anything(
        self, day_folder, tool, bin_folder, clock, tmp_path
    ):
        person = day_folder / "Alice"
        person.mkdir()
        clip = write_clip(person, "Alice_260105_230000.mp4", tool)
        alias = tmp_path / "alias.mp4"
        try:
            os.link(clip, alias)
        except OSError:
            pytest.skip("hard links are not available here")

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        assert clip.is_file()
        assert not list(day_folder.glob("Alice_*.mp4"))
        assert bin_names(bin_folder) == []
        assert any(
            "link" in item or "alias" in item
            for item in result.summary.left_behind
        ) or "link" in "\n".join(summary_block(day_folder))

    def test_two_competing_unrecorded_results_hold_the_group(
        self, day_folder, tool, bin_folder, clock
    ):
        first = put_day_file(
            day_folder,
            tool,
            "Alice_20260105_230000.mp4",
            frames=300,
            seconds=10.0,
            content=b"first candidate",
        )
        second = put_day_file(
            day_folder,
            tool,
            "Alice_20260105_230500.mp4",
            frames=300,
            seconds=10.0,
            content=b"second candidate",
        )
        person = day_folder / "Alice"
        person.mkdir()
        clip = write_clip(person, "Alice_260105_230000.mp4", tool)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        assert first.read_bytes() == b"first candidate"
        assert second.read_bytes() == b"second candidate"
        assert clip.is_file()
        assert bin_names(bin_folder) == []
        assert not note_kinds(day_folder, "FIXED")
        assert not note_kinds(day_folder, "MERGED")

    def test_unrelated_files_and_screen_clips_keep_their_existing_handling(
        self, day_folder, tool, bin_folder, clock
    ):
        screen = write_clip(day_folder, "20260105_225900.mp4", tool)
        person = day_folder / "Alice"
        person.mkdir()
        clip = write_clip(person, "Alice_260105_230000.mp4", tool)
        unrelated = person / "notes.txt"
        unrelated.write_bytes(b"keep me")

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert (day_folder / "Alice_20260105_230000.mp4").is_file()
        assert not clip.exists()
        assert screen.is_file()
        assert unrelated.read_bytes() == b"keep me"
        assert person.is_dir()
        assert bin_names(bin_folder) == [clip.name]
        block = "\n".join(summary_block(day_folder))
        assert "screen Clips left untouched: 1" in block
        assert "Alice/notes.txt" in block


class TestExistingResultsAndAdoption:
    def test_exact_group_is_adopted_across_two_folders_after_full_proof(
        self, day_folder, tool, bin_folder, clock
    ):
        final = put_day_file(
            day_folder,
            tool,
            "Alice_20260105_230000.mp4",
            frames=450,
            seconds=15.0,
        )
        one = day_folder / "One"
        two = day_folder / "Two"
        one.mkdir()
        two.mkdir()
        first = write_clip(
            one, "Alice_260105_230000.mp4", tool, frames=300, seconds=10.0
        )
        second = write_clip(
            two, "Alice_260105_231000.mp4", tool, frames=150, seconds=5.0
        )

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert final.read_bytes() == b"day bytes"
        assert not first.exists()
        assert not second.exists()
        assert not one.exists()
        assert not two.exists()
        assert bin_names(bin_folder) == sorted(["One", "Two", first.name, second.name])
        assert "MERGED    Alice_20260105_230000.mp4" in "\n".join(
            note_lines(day_folder)
        )
        assert "adopted at the top of the day folder" in "\n".join(
            note_lines(day_folder)
        )

    def test_wrong_expected_name_does_not_adopt_and_keeps_everything(
        self, day_folder, tool, bin_folder, clock
    ):
        candidate = put_day_file(
            day_folder,
            tool,
            "Alice_20260105_230500.mp4",
            frames=300,
            seconds=10.0,
            content=b"wrong name candidate",
        )
        person = day_folder / "Alice"
        person.mkdir()
        clip = write_clip(person, "Alice_260105_230000.mp4", tool)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        assert candidate.read_bytes() == b"wrong name candidate"
        assert clip.is_file()
        assert bin_names(bin_folder) == []
        assert not note_kinds(day_folder, "FIXED")

    def test_added_clip_beside_a_recorded_result_stays_pending_without_rebuild(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alice"
        person.mkdir()
        write_clip(person, "Alice_260105_230000.mp4", tool, frames=300, seconds=10.0)
        assert (
            make_engine(day_folder, tool, bin_folder, clock).run().exit_code
            == EXIT_COMPLETE
        )
        final = day_folder / "Alice_20260105_230000.mp4"
        recorded = final.read_bytes()
        builds_before = len(tool.single_clip_commands())
        person.mkdir()
        late = write_clip(
            person, "Alice_260105_235900.mp4", tool, frames=90, seconds=3.0
        )

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert final.read_bytes() == recorded
        assert late.is_file()
        assert len(tool.single_clip_commands()) == builds_before
        assert len(note_kinds(day_folder, "FIXED")) == 1
        assert any(
            "Alice/Alice_260105_235900.mp4" in item
            for item in result.summary.pending_originals
        )
        assert "pending Originals kept" in "\n".join(summary_block(day_folder))

    def test_replaced_leftover_original_does_not_match_a_recorded_result(
        self, day_folder, tool, bin_folder, clock
    ):
        final = put_day_file(
            day_folder, tool, "Alice_20260105_230000.mp4", frames=300, seconds=10.0
        )
        (day_folder / DAY_NOTE_NAME).write_text(
            "FIXED     Alice_20260105_230000.mp4  single-clip, 10.0 seconds\n",
            encoding="utf-8",
        )
        person = day_folder / "Alice"
        person.mkdir()
        replaced = write_clip(
            person, "Alice_260105_230000.mp4", tool, frames=150, seconds=5.0
        )

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert final.read_bytes() == b"day bytes"
        assert replaced.is_file()
        assert bin_names(bin_folder) == []
        assert any(
            "Alice/Alice_260105_230000.mp4" in item
            for item in result.summary.pending_originals
        )


class TestDestinationSlots:
    def test_two_planned_results_that_share_one_physical_slot_hold_both(
        self, day_folder, tool, bin_folder, clock
    ):
        mix = day_folder / "Mix"
        mix.mkdir()
        if not enable_case_sensitive(mix):
            pytest.skip("Windows case-sensitive folders are not available here")
        upper = write_clip(mix, "Alice_260105_230000.mp4", tool)
        lower = write_clip(mix, "alice_260105_230000.mp4", tool)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        assert upper.is_file()
        assert lower.is_file()
        assert not list(day_folder.glob("Alice_20260105_230000.mp4"))
        assert not list(day_folder.glob("alice_20260105_230000.mp4"))
        assert bin_names(bin_folder) == []
        block = "\n".join(summary_block(day_folder))
        assert "Alice - unfinished" in block
        assert "alice - unfinished" in block
        assert "one destination slot" in block

    def test_late_case_alias_occupant_is_not_overwritten(
        self, day_folder, tool, bin_folder, clock, monkeypatch
    ):
        person = day_folder / "alif"
        person.mkdir()
        source = write_clip(person, "alif_260105_231500.mp4", tool)
        planned = day_folder / "alif_20260105_231500.mp4"
        alias = day_folder / "Alif_20260105_231500.mp4"
        real_lexists = os.path.lexists
        inserted = []

        def insert_late(path):
            if os.path.basename(str(path)) == planned.name and not inserted:
                alias.write_bytes(b"late alias occupant")
                inserted.append(True)
                return False
            return real_lexists(path)

        monkeypatch.setattr(cleanup_engine.os.path, "lexists", insert_late)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        assert inserted
        assert alias.read_bytes() == b"late alias occupant"
        assert source.is_file()
        assert "Alif_20260105_231500.mp4" in os.listdir(day_folder)
        assert "alif_20260105_231500.mp4" not in os.listdir(day_folder)
        assert bin_names(bin_folder) == []


class TestDispositionAndFolderCloseout:
    def test_partial_recycle_keeps_the_unmoved_original_and_the_folder(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alice"
        person.mkdir()
        first = write_clip(person, "Alice_260105_230000.mp4", tool, frames=300, seconds=10.0)
        refused = write_clip(
            person, "Alice_260105_231000.mp4", tool, frames=150, seconds=5.0
        )
        calls = []

        def recycle(path):
            calls.append(str(path))
            if os.path.abspath(path) == os.path.abspath(str(refused)):
                raise OSError("file is held open")
            shutil.move(str(path), os.path.join(str(bin_folder), os.path.basename(path)))

        result = make_engine(
            day_folder, tool, bin_folder, clock, recycle=recycle
        ).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert (day_folder / "Alice_20260105_230000.mp4").is_file()
        assert not first.exists()
        assert refused.is_file()
        assert person.is_dir()
        assert bin_names(bin_folder) == [first.name]
        assert any(
            "Alice/Alice_260105_231000.mp4" in item
            for item in result.summary.pending_originals
        )
        assert any(
            "could not be moved to the recycle bin" in line
            for line in note_lines(day_folder)
        )

    def test_hidden_entry_keeps_the_folder_and_is_reported(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alice"
        person.mkdir()
        clip = write_clip(person, "Alice_260105_230000.mp4", tool)
        hidden = person / ".hidden-marker"
        hidden.write_bytes(b"keep")

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert (day_folder / "Alice_20260105_230000.mp4").is_file()
        assert not clip.exists()
        assert hidden.read_bytes() == b"keep"
        assert person.is_dir()
        assert bin_names(bin_folder) == [clip.name]
        block = "\n".join(summary_block(day_folder))
        assert "still holds 1 entry" in block
        assert "Alice/.hidden-marker" in block

    def test_active_recording_claim_keeps_the_empty_folder(
        self, day_folder, tool, bin_folder, clock, tmp_path
    ):
        book = recording_claims.RecordingClaimBook(str(tmp_path), "Clips")
        day = datetime.date(2026, 1, 5)
        prepared = book.prepare(day, "Alice", "Alice")
        assert prepared.ok, prepared.reason
        person = day_folder / "Alice"
        clip = write_clip(person, "Alice_260105_230000.mp4", tool)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert (day_folder / "Alice_20260105_230000.mp4").is_file()
        assert not clip.exists()
        assert person.is_dir()
        assert bin_names(bin_folder) == [clip.name]
        block = "\n".join(summary_block(day_folder))
        assert "claimed for recording" in block

    def test_active_clip_reservation_keeps_the_empty_folder(
        self, day_folder, tool, bin_folder, clock, tmp_path
    ):
        book = recording_claims.RecordingClaimBook(str(tmp_path), "Clips")
        day = datetime.date(2026, 1, 5)
        person = day_folder / "Bob"
        person.mkdir()
        reserved = book.reserve_clip(
            day,
            str(person),
            "Bob_260105_230000.mp4",
            owner="live-run",
            username="Bob",
        )
        assert reserved.ok, reserved.reason
        clip = write_clip(person, "Bob_260105_230000.mp4", tool)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert (day_folder / "Bob_20260105_230000.mp4").is_file()
        assert not clip.exists()
        assert person.is_dir()
        assert bin_names(bin_folder) == [clip.name]
        block = "\n".join(summary_block(day_folder))
        assert "reserved Clip slot for recording" in block

    def test_replaced_folder_identity_keeps_the_folder(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alice"
        person.mkdir()
        clip = write_clip(person, "Alice_260105_230000.mp4", tool)
        engine = make_engine(day_folder, tool, bin_folder, clock)
        original_discover = engine._discover

        def discover_with_replaced_folder():
            layout = original_discover()
            key = next(iter(engine._folder_records))
            record = engine._folder_records[key]
            engine._folder_records[key] = replace(
                record, device=record.device + 1, inode=record.inode + 1
            )
            return layout

        engine._discover = discover_with_replaced_folder

        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert (day_folder / "Alice_20260105_230000.mp4").is_file()
        assert not clip.exists()
        assert person.is_dir()
        assert bin_names(bin_folder) == [clip.name]
        block = "\n".join(summary_block(day_folder))
        assert "not the same safe folder" in block

    def test_a_folder_serving_two_groups_is_revisited_once(
        self, day_folder, tool, bin_folder, clock
    ):
        mix = day_folder / "Mix"
        mix.mkdir()
        alice = write_clip(mix, "Alice_260105_230000.mp4", tool)
        bob = write_clip(mix, "Bob_260105_231000.mp4", tool)
        calls = []

        def recycle(path):
            calls.append(os.path.abspath(str(path)))
            shutil.move(str(path), os.path.join(str(bin_folder), os.path.basename(path)))

        result = make_engine(
            day_folder, tool, bin_folder, clock, recycle=recycle
        ).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert (day_folder / "Alice_20260105_230000.mp4").is_file()
        assert (day_folder / "Bob_20260105_231000.mp4").is_file()
        assert not alice.exists() and not bob.exists()
        assert not mix.exists()
        assert calls.count(os.path.abspath(str(mix))) == 1
        assert "Folders recycled: 1" in "\n".join(summary_block(day_folder))

    def test_repeat_run_reports_already_verified_result(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alice"
        person.mkdir()
        write_clip(person, "Alice_260105_230000.mp4", tool)
        first = make_engine(day_folder, tool, bin_folder, clock).run()
        assert first.exit_code == EXIT_COMPLETE, first.reason

        second = make_engine(day_folder, tool, bin_folder, clock).run()

        assert second.exit_code == EXIT_COMPLETE, second.reason
        assert any(
            item.startswith("Alice - already verified result")
            for item in second.summary.group_outcomes
        )
        assert "complete=yes" in summary_payloads(day_folder)[-1]

    @staticmethod
    def clear_bin(bin_folder):
        for path in Path(bin_folder).iterdir():
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()

    def test_complete_day_recycles_leftover_empty_folders_on_repeat_run(
        self, day_folder, tool, bin_folder, clock
    ):
        alice = day_folder / "Alice"
        alice.mkdir()
        write_clip(alice, "Alice_260105_230000.mp4", tool)
        first = make_engine(day_folder, tool, bin_folder, clock).run()
        assert first.exit_code == EXIT_COMPLETE, first.reason
        self.clear_bin(bin_folder)

        # Simulate an interrupted earlier run: the day file is complete and
        # recorded, but the emptied folder and a clip-less empty folder remain.
        alice.mkdir()
        ghost = day_folder / "Ghost"
        ghost.mkdir()

        second = make_engine(day_folder, tool, bin_folder, clock).run()

        assert second.exit_code == EXIT_COMPLETE, second.reason
        assert not alice.exists()
        assert not ghost.exists()
        assert "Alice" in bin_names(bin_folder)
        assert "Ghost" in bin_names(bin_folder)
        block = "\n".join(summary_block(day_folder))
        assert "Folders recycled: 2" in block
        assert "Alice - folder recycled" in block
        assert "Ghost - folder recycled" in block
        assert "complete=yes" in summary_payloads(day_folder)[-1]
        assert note_lines(day_folder)[-1].startswith("COMPLETE")
        assert any("leftover empty folders" in line for line in second.messages)

    def test_resumed_day_recycles_already_verified_persons_leftover_folder(
        self, day_folder, tool, bin_folder, clock
    ):
        alice = day_folder / "Alice"
        alice.mkdir()
        write_clip(alice, "Alice_260105_230000.mp4", tool)
        first = make_engine(day_folder, tool, bin_folder, clock).run()
        assert first.exit_code == EXIT_COMPLETE, first.reason
        self.clear_bin(bin_folder)

        alice.mkdir()
        bob = day_folder / "Bob"
        bob.mkdir()
        bob_clip = write_clip(bob, "Bob_260105_231000.mp4", tool)

        second = make_engine(day_folder, tool, bin_folder, clock).run()

        assert second.exit_code == EXIT_COMPLETE, second.reason
        assert not alice.exists()
        assert not bob.exists()
        assert not bob_clip.exists()
        assert bin_names(bin_folder) == sorted(
            ["Alice", "Bob", bob_clip.name]
        )
        assert any(
            item.startswith("Alice - already verified result")
            for item in second.summary.group_outcomes
        )
        assert "Folders recycled: 2" in "\n".join(summary_block(day_folder))

    def test_clip_less_empty_folder_is_recycled_with_a_normal_run(
        self, day_folder, tool, bin_folder, clock
    ):
        alice = day_folder / "Alice"
        alice.mkdir()
        clip = write_clip(alice, "Alice_260105_230000.mp4", tool)
        ghost = day_folder / "Ghost"
        ghost.mkdir()

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert not alice.exists()
        assert not ghost.exists()
        assert "Ghost" in bin_names(bin_folder)
        assert clip.name in bin_names(bin_folder)
        block = "\n".join(summary_block(day_folder))
        assert "Folders recycled: 2" in block
        assert "Ghost - folder recycled" in block

    def test_complete_day_rerun_sweeps_stale_temp_then_recycles_folder(
        self, day_folder, tool, bin_folder, clock
    ):
        alice = day_folder / "Alice"
        alice.mkdir()
        write_clip(alice, "Alice_260105_230000.mp4", tool)
        first = make_engine(day_folder, tool, bin_folder, clock).run()
        assert first.exit_code == EXIT_COMPLETE, first.reason
        self.clear_bin(bin_folder)

        alice.mkdir()
        leftover = (
            alice
            / ".daycleanup-tmp-copy-01-.daycleanup-tmp-deadbeef-Alice_20260105_230000.mp4"
        )
        leftover.write_bytes(b"stale working copy")
        old = time.time() - 7200.0
        os.utime(leftover, (old, old))

        second = make_engine(day_folder, tool, bin_folder, clock).run()

        assert second.exit_code == EXIT_COMPLETE, second.reason
        assert not leftover.exists()
        assert not alice.exists()
        assert "Alice" in bin_names(bin_folder)
        assert "Folders recycled: 1" in "\n".join(summary_block(day_folder))
        assert "complete=yes" in summary_payloads(day_folder)[-1]
