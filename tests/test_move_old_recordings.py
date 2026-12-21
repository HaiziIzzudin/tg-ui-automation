"""Tests for the one-off move of old recordings into Day Folders.

Every test builds a real temporary folder tree with tiny dummy files, because
the whole job is disk work: what a Clash means, what is removed afterwards, and
what the note says. File contents are chosen only so sizes match or differ; no
video is ever played.

The recording guard is the one place a fake is used: sizes are read through an
injected callable, so a file can be made to grow without a recorder.
"""
import datetime
import json
import logging
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import move_old_recordings
from move_old_recordings import (
    NAME_CLASH,
    NOT_A_CLIP,
    PATH_TOO_LONG,
    REPORT_FILENAME,
    find_case_collisions,
    move_recordings,
)


def write_file(path, content=b"\x00\x01\x02"):
    """Write *path* with *content*, creating its folders first."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def quiet_run(save_folder, prefix="Clips", **options):
    """Run the move with the growth pause removed, so tests stay fast."""
    options.setdefault("pause", lambda seconds: None)
    return move_recordings(str(save_folder), prefix, **options)


class TestTheDayComesFromTheName:
    """No Schedule is replayed; the date in the name is the day."""

    def test_a_screen_clip_lands_at_its_days_top_level(self, tmp_path):
        old = tmp_path / "old"
        write_file(old / "20240101_120000.mp4")

        quiet_run(old)

        assert (old / "Clips-20240101" / "20240101_120000.mp4").is_file()
        assert not (old / "20240101_120000.mp4").exists()

    def test_a_two_digit_year_expands_to_twenty_hundreds(self, tmp_path):
        old = tmp_path / "old"
        write_file(old / "Alif" / "Alif_240102_130000.mp4")

        quiet_run(old)

        assert (old / "Clips-20240102" / "Alif" / "Alif_240102_130000.mp4").is_file()

    def test_a_four_digit_person_clip_keeps_its_four_digit_day(self, tmp_path):
        old = tmp_path / "old"
        write_file(old / "Alif" / "Alif_20240103_130000.mp4")

        quiet_run(old)

        assert (old / "Clips-20240103" / "Alif" / "Alif_20240103_130000.mp4").is_file()

    def test_a_night_clock_does_not_move_the_day_to_the_next_one(self, tmp_path):
        # Without a past Schedule the name is all there is: 23:50 on the 1st
        # stays on the 1st, and 00:10 on the 2nd is the 2nd.
        old = tmp_path / "old"
        write_file(old / "20240101_235000.mp4")
        write_file(old / "20240102_001000.mp4")

        quiet_run(old)

        assert (old / "Clips-20240101" / "20240101_235000.mp4").is_file()
        assert (old / "Clips-20240102" / "20240102_001000.mp4").is_file()


class TestWhereThingsGo:
    """Screen Clips at the top level, Person Clips one level down, split by date."""

    def test_an_old_person_folder_is_split_per_date(self, tmp_path):
        old = tmp_path / "old"
        write_file(old / "Alif" / "Alif_240101_100000.mp4", b"a")
        write_file(old / "Alif" / "Alif_240102_100000.mp4", b"bb")

        quiet_run(old)

        assert (old / "Clips-20240101" / "Alif" / "Alif_240101_100000.mp4").is_file()
        assert (old / "Clips-20240102" / "Alif" / "Alif_240102_100000.mp4").is_file()
        assert not (old / "Alif").exists()

    def test_a_nameless_clip_inside_a_person_folder_goes_to_the_day_top(self, tmp_path):
        old = tmp_path / "old"
        write_file(old / "Alif" / "20240101_120000.mp4")

        quiet_run(old)

        assert (old / "Clips-20240101" / "20240101_120000.mp4").is_file()
        assert not (old / "Clips-20240101" / "Alif").exists()

    def test_a_non_clip_stays_put_and_is_listed(self, tmp_path):
        old = tmp_path / "old"
        marker = write_file(old / "marker.txt", b"mine")
        log = write_file(old / "old.log", b"lines")

        outcome = quiet_run(old)

        assert marker.read_bytes() == b"mine"
        assert log.read_bytes() == b"lines"
        reasons = dict((name, reason) for name, reason in outcome.left)
        assert reasons["marker.txt"] == NOT_A_CLIP
        assert reasons["old.log"] == NOT_A_CLIP

    def test_a_non_clip_inside_a_person_folder_stays_and_keeps_it(self, tmp_path):
        old = tmp_path / "old"
        write_file(old / "Alif" / "Alif_240101_100000.mp4")
        note = write_file(old / "Alif" / "readme.txt", b"keep")

        quiet_run(old)

        assert note.is_file()
        assert (old / "Alif").is_dir()

    def test_a_file_that_fits_no_shape_is_left_and_reported(self, tmp_path):
        old = tmp_path / "old"
        odd = write_file(old / "strange.mp4", b"?")

        outcome = quiet_run(old)

        assert odd.is_file()
        assert ("strange.mp4", NOT_A_CLIP) in outcome.left


class TestClashes:
    """The clash rules, and the one rule the whole safety story rests on."""

    def test_a_same_name_and_size_target_without_a_record_keeps_the_source(self, tmp_path):
        old = tmp_path / "old"
        target = write_file(old / "Clips-20240101" / "20240101_120000.mp4", b"same")
        source = write_file(old / "20240101_120000.mp4", b"same")

        outcome = quiet_run(old)

        assert outcome.already_moved == []
        assert outcome.moved == []
        assert target.read_bytes() == b"same"
        assert source.read_bytes() == b"same"
        assert any(name == "20240101_120000.mp4" for name, _ in outcome.left)

    def test_same_name_and_size_but_different_bytes_keeps_the_source(self, tmp_path):
        old = tmp_path / "old"
        target = write_file(old / "Clips-20240101" / "20240101_120000.mp4", b"one")
        source = write_file(old / "20240101_120000.mp4", b"two")

        outcome = quiet_run(old)

        assert target.read_bytes() == b"one"
        assert source.read_bytes() == b"two"
        assert outcome.moved == []
        assert outcome.already_moved == []
        assert ("20240101_120000.mp4", NAME_CLASH) in outcome.left

    def test_an_existing_wrong_case_person_folder_is_held_but_safe_moves_continue(
        self, tmp_path
    ):
        old = tmp_path / "old"
        wrong_case_parent = old / "Clips-20240101" / "Alice"
        wrong_case_parent.mkdir(parents=True)
        alice_source = write_file(
            old / "alice" / "alice_240101_100000.mp4", b"alice payload"
        )
        bob_source = write_file(
            old / "Bob" / "Bob_240101_100000.mp4", b"bob payload"
        )

        outcome = quiet_run(old)

        assert alice_source.is_file()
        assert not (wrong_case_parent / "alice_240101_100000.mp4").exists()
        assert any(name == os.path.join("alice", "alice_240101_100000.mp4") for name, _ in outcome.left)
        assert (old / "Clips-20240101" / "Bob" / "Bob_240101_100000.mp4").read_bytes() == b"bob payload"
        assert not bob_source.exists()
        assert ("Bob" + os.sep + "Bob_240101_100000.mp4", os.path.join("Clips-20240101", "Bob", "Bob_240101_100000.mp4")) in outcome.moved

    def test_a_target_reached_through_a_different_filename_spelling_is_held(
        self, tmp_path
    ):
        old = tmp_path / "old"
        existing = write_file(
            old / "Clips-20240101" / "20240101_120000.MP4", b"existing"
        )
        source = write_file(old / "20240101_120000.mp4", b"incoming")

        outcome = quiet_run(old)

        assert existing.read_bytes() == b"existing"
        assert source.is_file()
        assert outcome.moved == []
        assert any(name == "20240101_120000.mp4" for name, _ in outcome.left)

    def test_the_same_name_at_another_size_is_two_different_clips(self, tmp_path):
        old = tmp_path / "old"
        write_file(old / "Clips-20240101" / "20240101_120000.mp4", b"one")
        incoming = write_file(old / "20240101_120000.mp4", b"two different")

        outcome = quiet_run(old)

        assert incoming.is_file()
        assert ("20240101_120000.mp4", NAME_CLASH) in outcome.left
        # Neither file was overwritten.
        assert (old / "Clips-20240101" / "20240101_120000.mp4").read_bytes() == b"one"

    def test_the_source_is_not_removed_when_the_copy_fails(
        self, tmp_path, monkeypatch
    ):
        # Across disks the move is a copy. If the copy fails part way, the
        # source must stay, no target may appear, and the owned staging goes.
        old = tmp_path / "old"
        source = write_file(old / "20240101_120000.mp4", b"payload")
        target = old / "Clips-20240101" / "20240101_120000.mp4"

        def refuse_the_first_rename(from_path, to_path):
            if os.path.abspath(from_path) == os.path.abspath(str(source)):
                raise OSError("simulated a different disk")
            raise AssertionError("the failed copy must not publish anything")

        real_write = os.write
        writes = {"count": 0}

        def failing_write(fd, data):
            writes["count"] += 1
            if writes["count"] == 1:
                real_write(fd, bytes(data[:2]))
                raise OSError("simulated a full disk")
            return real_write(fd, data)

        monkeypatch.setattr(os, "rename", refuse_the_first_rename)
        monkeypatch.setattr(os, "write", failing_write)

        outcome = quiet_run(old)

        assert source.read_bytes() == b"payload"
        assert not target.exists()
        assert outcome.moved == []
        assert any(name == "20240101_120000.mp4" for name, _ in outcome.left)
        assert not any(
            path.name.startswith(move_old_recordings.TEMP_NAME_PREFIX)
            for path in (old / "Clips-20240101").iterdir()
        )

    def test_a_second_run_says_everything_is_already_moved(self, tmp_path):
        old = tmp_path / "old"
        write_file(old / "20240101_120000.mp4")
        write_file(old / "Alif" / "Alif_240101_100000.mp4")

        first = quiet_run(old)
        second = quiet_run(old)

        assert len(first.moved) == 2
        assert second.moved == []
        assert second.already_moved == []
        # The report note left by the first run is not a stray file to the
        # second one.
        assert second.left == []


class TestTheRecordingGuard:
    """A still-growing file refuses the whole run; no process scan decides it."""

    def test_a_growing_clip_refuses_the_run_and_touches_nothing(self, tmp_path):
        old = tmp_path / "old"
        growing = write_file(old / "20240101_120000.mp4", b"a")
        settled = write_file(old / "20240102_120000.mp4", b"b")

        state = {"paused": False}

        def fake_pause(seconds):
            state["paused"] = True

        def size_reader(path):
            if path == str(growing) and state["paused"]:
                return os.path.getsize(path) + 10
            return os.path.getsize(path)

        outcome = move_recordings(
            str(old), "Clips", pause=fake_pause, size_reader=size_reader
        )

        assert outcome.exit_code == 1
        assert growing.is_file()
        assert settled.is_file()
        assert not (old / "Clips-20240101").exists()
        assert not (old / REPORT_FILENAME).exists()

    def test_a_growing_clip_inside_a_day_folder_also_refuses_the_run(self, tmp_path):
        # The automator writes into Day Folders now, so a file growing there
        # is proof of a live run just as an old Clip is.
        old = tmp_path / "old"
        growing = write_file(old / "Clips-20240105" / "20240105_080000.mp4", b"a")
        write_file(old / "20240101_120000.mp4")

        state = {"paused": False}

        def fake_pause(seconds):
            state["paused"] = True

        def size_reader(path):
            if state["paused"] and path == str(growing):
                return os.path.getsize(path) + 10
            return os.path.getsize(path)

        outcome = move_recordings(
            str(old), "Clips", pause=fake_pause, size_reader=size_reader
        )

        assert outcome.exit_code == 1
        assert "Clips-20240105" in outcome.notes[0]
        assert (old / "20240101_120000.mp4").is_file()

    def test_a_file_that_grows_after_the_guard_is_skipped_not_moved(self, tmp_path):
        # The guard's two reads can pass and a file can still start growing
        # again a moment later. The per-file check before the move catches it.
        old = tmp_path / "old"
        clip = write_file(old / "20240101_120000.mp4", b"started")

        state = {"paused": False}

        def fake_pause(seconds):
            state["paused"] = True

        def size_reader(path):
            size = os.path.getsize(path)
            if state["paused"] and path == str(clip):
                return size + 5
            return size

        move_recordings(str(old), "Clips", pause=fake_pause, size_reader=size_reader)

        assert clip.is_file()
        assert not (old / "Clips-20240101").exists()

    def test_the_guard_is_sizes_not_a_process_scan(self):
        # Neither the program nor its helpers look at the process table; the
        # refusal above is the only guard there is.
        for forbidden in ("subprocess", "psutil", "tasklist"):
            assert forbidden not in move_old_recordings.__dict__


class TestDayFolderReuse:
    """A folder already ending in the date is reused, whatever its prefix."""

    def test_an_old_prefix_edit_does_not_make_a_second_folder(self, tmp_path):
        old = tmp_path / "old"
        write_file(old / "OldName-20240101" / "20240101_115959.mp4", b"early")
        write_file(old / "20240101_120000.mp4", b"new")

        quiet_run(old, prefix="NewName")

        day = old / "OldName-20240101"
        assert (day / "20240101_115959.mp4").is_file()
        assert (day / "20240101_120000.mp4").is_file()
        assert not (old / "NewName-20240101").exists()

    def test_the_prefix_names_a_fresh_day_folder(self, tmp_path):
        old = tmp_path / "old"
        write_file(old / "20240101_120000.mp4")

        quiet_run(old, prefix="NewName")

        assert (old / "NewName-20240101" / "20240101_120000.mp4").is_file()

    def test_two_folders_ending_in_one_date_are_noted_and_only_one_is_used(
        self, tmp_path
    ):
        old = tmp_path / "old"
        write_file(old / "A-20240101" / "20240101_110000.mp4", b"a")
        write_file(old / "B-20240101" / "20240101_110001.mp4", b"b")
        write_file(old / "20240101_120000.mp4", b"c")

        outcome = quiet_run(old, prefix="A")

        assert (old / "A-20240101" / "20240101_120000.mp4").is_file()
        assert (old / "B-20240101" / "20240101_110001.mp4").is_file()
        assert any("more than one Day Folder" in note for note in outcome.notes)

    def test_a_folder_that_does_not_end_in_the_date_is_a_person_folder(self, tmp_path):
        old = tmp_path / "old"
        write_file(old / "Alif" / "Alif_240101_100000.mp4")

        quiet_run(old)

        assert (old / "Clips-20240101" / "Alif" / "Alif_240101_100000.mp4").is_file()


class TestTroubleHeadedOff:
    """Long paths and letter-case collisions are reported, never fatal."""

    def test_an_over_long_target_is_skipped_and_reported(self, tmp_path):
        old = tmp_path / "old"
        clip = write_file(old / "Alif" / "Alif_240101_100000.mp4")

        outcome = quiet_run(old, path_length_limit=30)

        assert outcome.exit_code == 0
        assert clip.is_file()
        assert ("Alif/Alif_240101_100000.mp4", PATH_TOO_LONG) in [
            (name.replace(os.sep, "/"), reason) for name, reason in outcome.left
        ]

    def test_two_person_folders_differing_only_in_case_are_reported(self):
        assert find_case_collisions(["alif", "Alif", "Bob"]) == [("Alif", "alif")]

    def test_person_folders_with_no_collision_are_silent(self):
        assert find_case_collisions(["Alif", "Bob"]) == []

    def test_distinguishable_straße_and_strasse_folders_are_not_a_collision(self):
        assert find_case_collisions(["Straße", "Strasse"]) == []

    def test_straße_and_strasse_old_person_folders_move_independently(self, tmp_path):
        old = tmp_path / "old"
        first = write_file(old / "Straße" / "Straße_240101_100000.mp4")
        second = write_file(old / "Strasse" / "Strasse_240101_110000.mp4")

        outcome = quiet_run(old)

        assert outcome.exit_code == 0
        assert not first.exists()
        assert not second.exists()
        assert (old / "Clips-20240101" / "Straße" / "Straße_240101_100000.mp4").is_file()
        assert (old / "Clips-20240101" / "Strasse" / "Strasse_240101_110000.mp4").is_file()
        assert not any("differ only by letter case" in note for note in outcome.notes)

    def test_a_case_collision_reaches_the_report_note(self):
        notes = move_old_recordings._case_collision_notes(["alif", "Alif"])

        note = move_old_recordings.build_report(
            move_old_recordings.MoveOutcome(exit_code=0, notes=notes),
            datetime.datetime(2024, 1, 1, 1, 0, 0),
            datetime.datetime(2024, 1, 1, 1, 1, 0),
        )

        assert "'Alif' and 'alif'" in note
        assert "share one folder on Windows" in note


class TestAfterwards:
    """The old folder is kept, emptied of Clips, with a short note."""

    def test_the_note_counts_moved_and_left_behind(self, tmp_path):
        old = tmp_path / "old"
        write_file(old / "20240101_120000.mp4")
        write_file(old / "marker.txt")

        outcome = quiet_run(old)
        note = (old / REPORT_FILENAME).read_text(encoding="utf-8")

        assert outcome.exit_code == 0
        assert "MOVED     20240101_120000.mp4 -> Clips-20240101" in note
        assert "LEFT      marker.txt" in note
        assert "SUMMARY   moved=1 already_moved=0 left_behind=1" in note
        assert "FINISHED" in note

    def test_the_old_folder_stays_with_what_is_not_a_clip(self, tmp_path):
        old = tmp_path / "old"
        write_file(old / "20240101_120000.mp4")
        marker = write_file(old / "marker.txt")

        quiet_run(old)

        assert old.is_dir()
        assert marker.is_file()

    def test_a_refused_run_writes_no_note(self, tmp_path):
        old = tmp_path / "old"
        growing = write_file(old / "20240101_120000.mp4")

        state = {"paused": False}

        def fake_pause(seconds):
            state["paused"] = True

        def size_reader(path):
            if state["paused"] and path == str(growing):
                return os.path.getsize(path) + 1
            return os.path.getsize(path)

        move_recordings(str(old), "Clips", pause=fake_pause, size_reader=size_reader)

        assert not (old / REPORT_FILENAME).exists()

    def test_a_missing_folder_is_bad_input_and_touches_nothing(self, tmp_path):
        outcome = quiet_run(tmp_path / "nowhere")

        assert outcome.exit_code == 2
        assert not (tmp_path / "nowhere").exists()


class TestInterruptionSafety:
    """A copy across disks goes through a temporary name, and leftovers are swept."""

    def test_a_failed_rename_falls_back_to_a_copy(self, tmp_path, monkeypatch):
        old = tmp_path / "old"
        source = write_file(old / "20240101_120000.mp4", b"payload")

        real_rename = os.rename
        calls = {"count": 0}

        def flaky_rename(from_path, to_path):
            calls["count"] += 1
            if calls["count"] == 1:
                raise OSError("simulated a different disk")
            return real_rename(from_path, to_path)

        monkeypatch.setattr(os, "rename", flaky_rename)

        outcome = quiet_run(old)

        target = old / "Clips-20240101" / "20240101_120000.mp4"
        assert target.read_bytes() == b"payload"
        assert not source.exists()
        assert outcome.moved == [
            (
                "20240101_120000.mp4",
                os.path.join("Clips-20240101", "20240101_120000.mp4"),
            )
        ]
        # No temporary file is left behind.
        assert not any(
            name.startswith(move_old_recordings.TEMP_NAME_PREFIX)
            for name in os.listdir(old / "Clips-20240101")
        )

    def test_an_unrecorded_temporary_name_is_not_deleted(self, tmp_path):
        old = tmp_path / "old"
        leftover = write_file(
            old
            / "Clips-20240101"
            / (move_old_recordings.TEMP_NAME_PREFIX + "half.mp4"),
            b"half",
        )
        write_file(old / "20240101_120000.mp4")

        quiet_run(old)

        assert leftover.read_bytes() == b"half"
        assert (old / "Clips-20240101" / "20240101_120000.mp4").is_file()


class TestRetryAndOperationRecords:
    """A record proves only the exact operation this tool started."""

    def test_interruption_after_publication_before_source_removal_resumes(
        self, tmp_path, monkeypatch
    ):
        old = tmp_path / "old"
        source = write_file(old / "20240101_120000.mp4", b"payload")
        target = old / "Clips-20240101" / "20240101_120000.mp4"
        real_remove = os.remove
        real_rename = os.rename
        state = {"crash": True, "rename_count": 0}

        def cross_disk_then_copy(from_path, to_path):
            if (
                state["rename_count"] == 0
                and os.path.abspath(from_path) == os.path.abspath(str(source))
                and os.path.abspath(to_path) == os.path.abspath(str(target))
            ):
                state["rename_count"] = 1
                raise OSError("simulated a different disk")
            return real_rename(from_path, to_path)

        def crash_on_source_remove(path):
            if state["crash"] and os.path.abspath(path) == os.path.abspath(str(source)):
                state["crash"] = False
                raise SystemExit("simulated crash before source removal")
            return real_remove(path)

        monkeypatch.setattr(os, "rename", cross_disk_then_copy)
        monkeypatch.setattr(os, "remove", crash_on_source_remove)

        with pytest.raises(SystemExit):
            quiet_run(old)

        assert target.read_bytes() == b"payload"
        assert source.is_file()

        second = quiet_run(old)

        assert target.read_bytes() == b"payload"
        assert not source.exists()
        assert second.moved == []
        assert second.already_moved == ["20240101_120000.mp4"]
        assert second.left == []

    def test_interruption_after_same_volume_rename_is_proved_on_retry(
        self, tmp_path, monkeypatch
    ):
        old = tmp_path / "old"
        source = write_file(old / "20240101_120000.mp4", b"payload")
        target = old / "Clips-20240101" / "20240101_120000.mp4"
        real_rename = os.rename
        state = {"crash": True}

        def crash_after_rename(from_path, to_path):
            result = real_rename(from_path, to_path)
            if (
                state["crash"]
                and os.path.abspath(from_path) == os.path.abspath(str(source))
                and os.path.abspath(to_path) == os.path.abspath(str(target))
            ):
                state["crash"] = False
                raise SystemExit("simulated crash after rename")
            return result

        monkeypatch.setattr(os, "rename", crash_after_rename)

        with pytest.raises(SystemExit):
            quiet_run(old)

        assert not source.exists()
        assert target.read_bytes() == b"payload"

        second = quiet_run(old)

        assert target.read_bytes() == b"payload"
        assert second.moved == []
        assert second.already_moved == ["20240101_120000.mp4"]
        assert second.left == []

    def test_interruption_before_publication_keeps_record_and_retry_finishes(
        self, tmp_path, monkeypatch
    ):
        old = tmp_path / "old"
        source = write_file(old / "20240101_120000.mp4", b"payload")
        target = old / "Clips-20240101" / "20240101_120000.mp4"
        real_rename = os.rename
        calls = {"count": 0}

        def flaky_rename(from_path, to_path):
            calls["count"] += 1
            if calls["count"] == 1:
                raise OSError("simulated a different disk")
            if calls["count"] == 2:
                raise SystemExit("simulated crash before publication")
            return real_rename(from_path, to_path)

        monkeypatch.setattr(os, "rename", flaky_rename)

        with pytest.raises(SystemExit):
            quiet_run(old)

        assert source.read_bytes() == b"payload"
        assert not target.exists()
        staging = [
            path
            for path in (old / "Clips-20240101").iterdir()
            if path.name.startswith(move_old_recordings.TEMP_NAME_PREFIX)
        ]
        assert len(staging) == 1

        records = list((old / move_old_recordings.STATE_DIRNAME).glob("*.json"))
        assert len(records) == 1
        record = json.loads(records[0].read_text(encoding="utf-8"))
        assert record["source"] == str(source)
        assert record["target"] == str(target)
        assert record["source_identity"]["size"] == 7
        assert record["source_identity"]["sha256"]
        assert record["staged_path"] == str(staging[0])
        assert record["staged_identity"]["sha256"]

        monkeypatch.setattr(os, "rename", real_rename)
        second = quiet_run(old)

        assert target.read_bytes() == b"payload"
        assert not source.exists()
        assert second.moved == [
            (
                "20240101_120000.mp4",
                os.path.join("Clips-20240101", "20240101_120000.mp4"),
            )
        ]
        assert not any(
            path.name.startswith(move_old_recordings.TEMP_NAME_PREFIX)
            for path in (old / "Clips-20240101").iterdir()
        )

    def test_interruption_after_source_removal_before_completion_record_resumes(
        self, tmp_path, monkeypatch
    ):
        old = tmp_path / "old"
        source = write_file(old / "20240101_120000.mp4", b"payload")
        target = old / "Clips-20240101" / "20240101_120000.mp4"
        real_remove = os.remove
        real_rename = os.rename
        state = {"rename_count": 0}

        def cross_disk_then_copy(from_path, to_path):
            if (
                state["rename_count"] == 0
                and os.path.abspath(from_path) == os.path.abspath(str(source))
                and os.path.abspath(to_path) == os.path.abspath(str(target))
            ):
                state["rename_count"] = 1
                raise OSError("simulated a different disk")
            return real_rename(from_path, to_path)

        def remove_then_crash(path):
            real_remove(path)
            if os.path.abspath(path) == os.path.abspath(str(source)):
                raise SystemExit("simulated crash after source removal")
            return None

        monkeypatch.setattr(os, "rename", cross_disk_then_copy)
        monkeypatch.setattr(os, "remove", remove_then_crash)

        with pytest.raises(SystemExit):
            quiet_run(old)

        assert not source.exists()
        assert target.read_bytes() == b"payload"

        monkeypatch.setattr(os, "remove", real_remove)
        second = quiet_run(old)

        assert target.read_bytes() == b"payload"
        assert second.moved == []
        assert second.already_moved == ["20240101_120000.mp4"]
        assert second.left == []

    def test_a_replaced_source_is_not_removed_on_retry(self, tmp_path, monkeypatch):
        old = tmp_path / "old"
        source = write_file(old / "20240101_120000.mp4", b"payload")
        target = old / "Clips-20240101" / "20240101_120000.mp4"
        real_remove = os.remove
        real_rename = os.rename
        state = {"crash": True, "rename_count": 0}

        def cross_disk_then_copy(from_path, to_path):
            if (
                state["rename_count"] == 0
                and os.path.abspath(from_path) == os.path.abspath(str(source))
                and os.path.abspath(to_path) == os.path.abspath(str(target))
            ):
                state["rename_count"] = 1
                raise OSError("simulated a different disk")
            return real_rename(from_path, to_path)

        def crash_on_source_remove(path):
            if state["crash"] and os.path.abspath(path) == os.path.abspath(str(source)):
                state["crash"] = False
                raise SystemExit("crash")
            return real_remove(path)

        monkeypatch.setattr(os, "rename", cross_disk_then_copy)
        monkeypatch.setattr(os, "remove", crash_on_source_remove)
        with pytest.raises(SystemExit):
            quiet_run(old)

        source.write_bytes(b"changed")
        second = quiet_run(old)

        assert target.read_bytes() == b"payload"
        assert source.read_bytes() == b"changed"
        assert second.moved == []
        assert any(name == "20240101_120000.mp4" for name, _ in second.left)

    def test_a_replaced_destination_is_not_overwritten_or_used_to_remove_source(
        self, tmp_path, monkeypatch
    ):
        old = tmp_path / "old"
        source = write_file(old / "20240101_120000.mp4", b"payload")
        target = old / "Clips-20240101" / "20240101_120000.mp4"
        real_remove = os.remove
        real_rename = os.rename
        state = {"crash": True, "rename_count": 0}

        def cross_disk_then_copy(from_path, to_path):
            if (
                state["rename_count"] == 0
                and os.path.abspath(from_path) == os.path.abspath(str(source))
                and os.path.abspath(to_path) == os.path.abspath(str(target))
            ):
                state["rename_count"] = 1
                raise OSError("simulated a different disk")
            return real_rename(from_path, to_path)

        def crash_on_source_remove(path):
            if state["crash"] and os.path.abspath(path) == os.path.abspath(str(source)):
                state["crash"] = False
                raise SystemExit("crash")
            return real_remove(path)

        monkeypatch.setattr(os, "rename", cross_disk_then_copy)
        monkeypatch.setattr(os, "remove", crash_on_source_remove)
        with pytest.raises(SystemExit):
            quiet_run(old)

        target.write_bytes(b"TAMPER!")
        second = quiet_run(old)

        assert target.read_bytes() == b"TAMPER!"
        assert source.read_bytes() == b"payload"
        assert second.moved == []
        assert any(name == "20240101_120000.mp4" for name, _ in second.left)

    def test_a_late_occupant_for_the_target_keeps_both_files(
        self, tmp_path, monkeypatch
    ):
        old = tmp_path / "old"
        source = write_file(old / "20240101_120000.mp4", b"payload")
        target = old / "Clips-20240101" / "20240101_120000.mp4"
        real_rename = os.rename
        state = {"raced": False}

        def race_for_target(from_path, to_path):
            if (
                not state["raced"]
                and os.path.abspath(from_path) == os.path.abspath(str(source))
                and os.path.abspath(to_path) == os.path.abspath(str(target))
            ):
                state["raced"] = True
                write_file(target, b"occupy!")
            return real_rename(from_path, to_path)

        monkeypatch.setattr(os, "rename", race_for_target)

        outcome = quiet_run(old)

        assert target.read_bytes() == b"occupy!"
        assert source.read_bytes() == b"payload"
        assert outcome.moved == []
        assert ("20240101_120000.mp4", NAME_CLASH) in outcome.left
        assert not any(
            path.name.startswith(move_old_recordings.TEMP_NAME_PREFIX)
            for path in (old / "Clips-20240101").iterdir()
        )

    def test_interruption_during_copy_cleans_partial_staging_on_retry(
        self, tmp_path, monkeypatch
    ):
        old = tmp_path / "old"
        source = write_file(old / "20240101_120000.mp4", b"payload")
        target = old / "Clips-20240101" / "20240101_120000.mp4"
        real_rename = os.rename
        real_write = os.write
        state = {"rename_count": 0, "write_count": 0}

        def cross_disk_then_copy(from_path, to_path):
            if (
                state["rename_count"] == 0
                and os.path.abspath(from_path) == os.path.abspath(str(source))
                and os.path.abspath(to_path) == os.path.abspath(str(target))
            ):
                state["rename_count"] = 1
                raise OSError("simulated a different disk")
            return real_rename(from_path, to_path)

        def crash_after_partial_write(fd, data):
            state["write_count"] += 1
            if state["write_count"] == 1:
                real_write(fd, bytes(data[:2]))
                raise SystemExit("simulated crash while staging")
            return real_write(fd, data)

        monkeypatch.setattr(os, "rename", cross_disk_then_copy)
        monkeypatch.setattr(os, "write", crash_after_partial_write)
        with pytest.raises(SystemExit):
            quiet_run(old)

        assert source.read_bytes() == b"payload"
        assert not target.exists()
        staging = [
            path
            for path in (old / "Clips-20240101").iterdir()
            if path.name.startswith(move_old_recordings.TEMP_NAME_PREFIX)
        ]
        assert len(staging) == 1

        monkeypatch.setattr(os, "rename", real_rename)
        monkeypatch.setattr(os, "write", real_write)
        second = quiet_run(old)

        assert target.read_bytes() == b"payload"
        assert not source.exists()
        assert second.moved == [
            (
                "20240101_120000.mp4",
                os.path.join("Clips-20240101", "20240101_120000.mp4"),
            )
        ]
        assert not any(
            path.name.startswith(move_old_recordings.TEMP_NAME_PREFIX)
            for path in (old / "Clips-20240101").iterdir()
        )

    def test_a_replaced_staging_file_is_preserved_and_blocks_retry(
        self, tmp_path, monkeypatch
    ):
        old = tmp_path / "old"
        source = write_file(old / "20240101_120000.mp4", b"payload")
        target = old / "Clips-20240101" / "20240101_120000.mp4"
        real_rename = os.rename
        calls = {"count": 0}

        def flaky_rename(from_path, to_path):
            calls["count"] += 1
            if calls["count"] == 1:
                raise OSError("simulated a different disk")
            if calls["count"] == 2:
                raise SystemExit("simulated crash before publication")
            return real_rename(from_path, to_path)

        monkeypatch.setattr(os, "rename", flaky_rename)
        with pytest.raises(SystemExit):
            quiet_run(old)

        staging = next(
            path
            for path in (old / "Clips-20240101").iterdir()
            if path.name.startswith(move_old_recordings.TEMP_NAME_PREFIX)
        )
        staging.write_bytes(b"tampered")

        monkeypatch.setattr(os, "rename", real_rename)
        second = quiet_run(old)

        assert staging.read_bytes() == b"tampered"
        assert source.read_bytes() == b"payload"
        assert not target.exists()
        assert second.moved == []
        assert any(name == "20240101_120000.mp4" for name, _ in second.left)


class TestNoClockOrScheduleIsReplayed:
    """The move never asks the clock or the Schedule for a day."""

    def test_a_clip_is_filed_by_its_name_even_when_the_clock_says_otherwise(
        self, tmp_path
    ):
        old = tmp_path / "old"
        write_file(old / "20200105_090000.mp4")

        quiet_run(old, now=lambda: datetime.datetime(2030, 12, 31, 23, 59))

        assert (old / "Clips-20200105" / "20200105_090000.mp4").is_file()


class TestTheMoveKeepsOneLoggingStory:
    """The move's log follows the same rule as the cleanup's."""

    @pytest.fixture(autouse=True)
    def quiet_root_logger(self):
        """Give each test a bare root logger, and put the real one back after.

        The logging setup adds handlers to the root logger, so the test runner's
        own capture has to be set aside while a test changes it. Restoring it is
        what keeps a later test file's log capture working.
        """
        root = logging.getLogger()
        saved_handlers = list(root.handlers)
        saved_level = root.level
        for handler in list(root.handlers):
            handler.close()
        root.handlers = []
        yield
        for handler in list(root.handlers):
            handler.flush()
            handler.close()
        root.handlers = saved_handlers
        root.setLevel(saved_level)

    def test_the_cap_and_the_kept_copies_match_the_cleanup(self):
        assert (
            move_old_recordings.LOG_MAX_BYTES
            == move_old_recordings.logging_setup.DEFAULT_MAX_BYTES
        )
        assert (
            move_old_recordings.LOG_BACKUPS
            == move_old_recordings.logging_setup.DEFAULT_BACKUP_COUNT
        )

    def test_the_line_format_is_the_shared_one(self):
        assert move_old_recordings.logging_setup.LOG_FORMAT == (
            "%(asctime)s [%(levelname)s] %(message)s"
        )

    def test_the_log_rotates_instead_of_growing_without_limit(
        self, tmp_path, monkeypatch
    ):
        log_path = tmp_path / "logs" / "move_old_recordings.log"
        monkeypatch.setattr(
            move_old_recordings,
            "configure_logging",
            lambda: move_old_recordings.logging_setup.configure_logging(
                str(log_path),
                level=logging.INFO,
                tag="move_old_recordings_test",
                max_bytes=4_000,
                backup_count=5,
            ),
        )

        move_old_recordings.configure_logging()
        for index in range(200):
            logging.getLogger("rotation").info("x" * 200 + str(index))

        assert log_path.is_file()
        assert log_path.stat().st_size <= 4_000
        kept = list((tmp_path / "logs").glob("move_old_recordings.log.*"))
        assert kept, "rotating the log must keep at least one copy"
        assert len(kept) <= 5

    def test_a_second_setup_does_not_double_every_line(self, tmp_path):
        log_path = tmp_path / "logs" / "move_old_recordings.log"

        move_old_recordings.logging_setup.configure_logging(
            str(log_path), tag="move_old_recordings_twice"
        )
        move_old_recordings.logging_setup.configure_logging(
            str(log_path), tag="move_old_recordings_twice"
        )

        root = logging.getLogger()
        count = sum(
            1
            for handler in root.handlers
            if getattr(handler, "_log_setup_tag", None)
            == "move_old_recordings_twice"
        )
        assert count == 2  # one file handler and one console handler
