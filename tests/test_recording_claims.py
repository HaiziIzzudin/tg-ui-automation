"""Tests for durable List Recorder claims, Person Folder ownership and Clip names.

Every test uses a disposable temp folder. No real recording is started and no
network is touched.
"""
import datetime
import json
import os
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from core import day_folders
from core.recording_claims import RecordingClaimBook
from core import recorder
import record_streams
from core.stream_list import ListedStream
from core.streams_config import load_streams_settings

GB = 1024 ** 3

_DAY = datetime.date(2024, 1, 1)
_MONDAY = datetime.datetime(2024, 1, 1)


def at(seconds: int = 0) -> datetime.datetime:
    return _MONDAY + datetime.timedelta(seconds=seconds)


def book_for(tmp_path, folder_prefix=""):
    return RecordingClaimBook(str(tmp_path), folder_prefix)


def folder_for(tmp_path, day=_DAY, clean_name="Qiqi", prefix=""):
    return day_folders.clip_folder_path(str(tmp_path), prefix, day, clean_name)


class TestPrepareClaim:
    def test_first_prepare_creates_the_person_folder_and_a_durable_claim_outside_it(
        self, tmp_path
    ):
        book = book_for(tmp_path)

        result = book.prepare(_DAY, "Qiqi", "Qiqi")

        assert result.ok is True
        claim = result.claim
        assert claim.username == "Qiqi"
        assert claim.clean_name == "Qiqi"
        assert claim.recording_day == _DAY
        expected_folder = folder_for(tmp_path)
        assert claim.folder_path == expected_folder
        stat_result = os.stat(expected_folder)
        assert claim.folder_device == stat_result.st_dev
        assert claim.folder_inode == stat_result.st_ino
        # The claim record lives outside the recyclable Person Folder.
        assert list(Path(expected_folder).iterdir()) == []
        claim_files = list((tmp_path / ".list_recorder_claims").rglob("*.json"))
        assert claim_files
        assert all(
            not str(path).lower().startswith(expected_folder.lower() + os.sep)
            for path in claim_files
        )

    def test_a_restart_returns_the_same_valid_claim(self, tmp_path):
        book = book_for(tmp_path)
        first = book.prepare(_DAY, "Qiqi", "Qiqi").claim

        second = book.prepare(_DAY, "Qiqi", "Qiqi")

        assert second.ok is True
        assert second.claim == first

    def test_an_existing_claim_wins_over_a_new_requested_name(self, tmp_path):
        book = book_for(tmp_path)
        first = book.prepare(_DAY, "a b", "a_b").claim

        result = book.prepare(_DAY, "a b", "a_b_9")

        assert result.ok is True
        assert result.claim == first
        assert not os.path.exists(folder_for(tmp_path, clean_name="a_b_9"))

    def test_a_second_person_cannot_claim_the_same_folder_that_day(self, tmp_path):
        book = book_for(tmp_path)
        book.prepare(_DAY, "a b", "a_b")

        result = book.prepare(_DAY, "a_b", "a_b")

        assert result.ok is False
        assert "a b" in result.reason or "claimed" in result.reason.lower()
        assert os.path.isdir(folder_for(tmp_path, clean_name="a_b"))

    def test_a_different_clean_name_gets_its_own_folder(self, tmp_path):
        book = book_for(tmp_path)
        book.prepare(_DAY, "a b", "a_b")

        result = book.prepare(_DAY, "a_b", "a_b_2")

        assert result.ok is True
        assert result.claim.clean_name == "a_b_2"
        assert os.path.isdir(folder_for(tmp_path, clean_name="a_b_2"))

    def test_a_departed_person_keeps_their_slot_for_the_day(self, tmp_path):
        book = book_for(tmp_path)
        book.prepare(_DAY, "a b", "a_b")

        # The first person is gone; their claim still holds the slot.
        result = book.prepare(_DAY, "a_b", "a_b")

        assert result.ok is False

    def test_a_new_day_allocates_independently(self, tmp_path):
        book = book_for(tmp_path)
        book.prepare(_DAY, "a b", "a_b")

        result = book.prepare(
            datetime.date(2024, 1, 2), "a_b", "a_b"
        )

        assert result.ok is True
        assert result.claim.folder_path == folder_for(
            tmp_path, day=datetime.date(2024, 1, 2), clean_name="a_b"
        )

    def test_an_incomplete_claim_file_holds_that_person(self, tmp_path):
        book = book_for(tmp_path)
        book.prepare(_DAY, "Qiqi", "Qiqi")
        # Corrupt the one claim record.
        claim_file = next((tmp_path / ".list_recorder_claims").rglob("*.json"))
        claim_file.write_text('{"version": 1, "username": "Qiqi"', encoding="utf-8")

        result = book.prepare(_DAY, "Qiqi", "Qiqi")

        assert result.ok is False
        assert os.path.isdir(folder_for(tmp_path))

    def test_an_unclaimed_old_folder_is_held_and_not_adopted_or_renamed(self, tmp_path):
        folder = Path(folder_for(tmp_path))
        folder.mkdir(parents=True)
        (folder / "Qiqi_20240101_000001.mp4").write_text("old footage")
        book = book_for(tmp_path)

        result = book.prepare(_DAY, "Qiqi", "Qiqi")

        assert result.ok is False
        assert "Qiqi" in result.reason
        assert (folder / "Qiqi_20240101_000001.mp4").read_text() == "old footage"
        assert not os.path.exists(folder_for(tmp_path, clean_name="Qiqi_2"))
        assert list((tmp_path / ".list_recorder_claims").rglob("*.json")) == []

    def test_a_later_day_can_use_the_name_after_an_unclaimed_old_folder(self, tmp_path):
        old_folder = Path(folder_for(tmp_path))
        old_folder.mkdir(parents=True)
        book = book_for(tmp_path)

        assert book.prepare(_DAY, "Qiqi", "Qiqi").ok is False
        later = book.prepare(datetime.date(2024, 1, 2), "Qiqi", "Qiqi")

        assert later.ok is True

    def test_a_wrong_case_existing_folder_is_held_not_suffixed(self, tmp_path):
        book = book_for(tmp_path)
        original = book.prepare(_DAY, "Qiqi", "Qiqi").claim

        # A different exact username asks for its own case spelling.
        other_book = book_for(tmp_path)
        result = other_book.prepare(_DAY, "qiqi", "qiqi")

        assert result.ok is False
        assert "qiqi" in result.reason
        assert not os.path.exists(folder_for(tmp_path, clean_name="qiqi_2"))
        assert original.clean_name == "Qiqi"

    def test_a_replaced_folder_is_not_adopted(self, tmp_path):
        book = book_for(tmp_path)
        claim = book.prepare(_DAY, "Qiqi", "Qiqi").claim
        folder = Path(claim.folder_path)
        replacement = tmp_path / "old-folder"
        folder.rename(replacement)
        folder.mkdir()
        new_stat = os.stat(folder)
        # Ensure the replacement has a different physical identity when the
        # filesystem allows it.
        assert (new_stat.st_dev, new_stat.st_ino) != (
            claim.folder_device,
            claim.folder_inode,
        )

        result = book.prepare(_DAY, "Qiqi", "Qiqi")

        assert result.ok is False
        assert "identity" in result.reason.lower() or "replaced" in result.reason.lower()

    def test_a_recycled_folder_does_not_transfer_the_slot(self, tmp_path):
        book = book_for(tmp_path)
        first = book.prepare(_DAY, "Qiqi", "Qiqi").claim
        os.rmdir(first.folder_path)

        other = book.prepare(_DAY, "Other", "Qiqi")

        assert other.ok is False

    def test_the_same_person_returning_after_recycle_gets_their_claim(self, tmp_path):
        book = book_for(tmp_path)
        first = book.prepare(_DAY, "Qiqi", "Qiqi").claim
        os.rmdir(first.folder_path)

        result = book.prepare(_DAY, "Qiqi", "Qiqi")

        assert result.ok is True
        assert result.claim.username == "Qiqi"
        assert result.claim.clean_name == "Qiqi"
        assert os.path.isdir(result.claim.folder_path)
        stat_result = os.stat(result.claim.folder_path)
        assert (
            result.claim.folder_device,
            result.claim.folder_inode,
        ) == (stat_result.st_dev, stat_result.st_ino)

    def test_two_concurrent_writers_only_one_claims_the_slot(self, tmp_path):
        book = book_for(tmp_path)
        outcomes = []
        barrier = threading.Barrier(2)

        def try_claim(username):
            barrier.wait()
            outcomes.append((username, book.prepare(_DAY, username, "same")))

        threads = [
            threading.Thread(target=try_claim, args=(name,))
            for name in ("First", "Second")
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert len([result for _, result in outcomes if result.ok]) == 1
        assert len([result for _, result in outcomes if not result.ok]) == 1
        claim_files = list((tmp_path / ".list_recorder_claims").rglob("*.json"))
        assert len(claim_files) == 1

    def test_a_full_length_numbered_assignment_is_reused_without_recleaning(
        self, tmp_path
    ):
        book = book_for(tmp_path)
        base = "A" * 40
        book.prepare(_DAY, "a/b", base)
        numbered = book.prepare(_DAY, "a:b", base + "_2").claim

        restarted = book.prepare(_DAY, "a:b", base)

        assert restarted.ok is True
        assert restarted.claim == numbered
        assert restarted.claim.clean_name == base + "_2"

    def test_lookup_reports_valid_missing_and_incomplete(self, tmp_path):
        book = book_for(tmp_path)
        assert book.lookup(_DAY, "Qiqi").status == "missing"
        book.prepare(_DAY, "Qiqi", "Qiqi")
        lookup = book.lookup(_DAY, "Qiqi")
        assert lookup.status == "valid"
        assert lookup.claim.clean_name == "Qiqi"
        claim_file = next((tmp_path / ".list_recorder_claims").rglob("*.json"))
        claim_file.write_text("not json", encoding="utf-8")
        assert book.lookup(_DAY, "Qiqi").status == "incomplete"

    def test_claimed_clean_names_lists_only_valid_claims(self, tmp_path):
        book = book_for(tmp_path)
        book.prepare(_DAY, "a b", "a_b")
        book.prepare(_DAY, "x y", "x_y")

        assert book.claimed_clean_names(_DAY) == {"a_b", "x_y"}

    def test_verify_fails_after_folder_replacement(self, tmp_path):
        book = book_for(tmp_path)
        claim = book.prepare(_DAY, "Qiqi", "Qiqi").claim
        folder = Path(claim.folder_path)
        folder.rename(tmp_path / "old-folder")
        folder.mkdir()

        ok, reason = book.verify(claim)

        assert ok is False
        assert reason


class TestReserveClip:
    def test_a_new_clip_name_is_reserved_without_creating_a_file_in_the_folder(
        self, tmp_path
    ):
        book = book_for(tmp_path)
        book.prepare(_DAY, "Qiqi", "Qiqi")
        folder = folder_for(tmp_path)

        result = book.reserve_clip(
            _DAY, folder, "Qiqi_20240101_000000.mp4", owner="run-1", username="Qiqi"
        )

        assert result.ok is True
        assert list(Path(folder).iterdir()) == []

    def test_a_second_writer_cannot_reserve_the_same_clip_name(self, tmp_path):
        book = book_for(tmp_path)
        book.prepare(_DAY, "a b", "a_b")
        folder = folder_for(tmp_path, clean_name="a_b")
        name = "a_b_20240101_000000.mp4"
        book.reserve_clip(_DAY, folder, name, owner="run-1", username="a b")

        result = book.reserve_clip(_DAY, folder, name, owner="run-2", username="a_b")

        assert result.ok is False

    def test_the_same_run_may_reconnect_when_no_file_was_written_yet(self, tmp_path):
        book = book_for(tmp_path)
        book.prepare(_DAY, "Qiqi", "Qiqi")
        folder = folder_for(tmp_path)
        name = "Qiqi_20240101_000000.mp4"
        book.reserve_clip(_DAY, folder, name, owner="run-1", username="Qiqi")

        result = book.reserve_clip(_DAY, folder, name, owner="run-1", username="Qiqi")

        assert result.ok is True

    def test_existing_footage_is_never_overwritten_even_by_the_same_run(self, tmp_path):
        book = book_for(tmp_path)
        book.prepare(_DAY, "Qiqi", "Qiqi")
        folder = Path(folder_for(tmp_path))
        name = "Qiqi_20240101_000000.mp4"
        existing = folder / name
        existing.write_text("real footage")

        result = book.reserve_clip(_DAY, folder, name, owner="run-1", username="Qiqi")

        assert result.ok is False
        assert existing.read_text() == "real footage"

    def test_an_existing_unreserved_clip_is_held(self, tmp_path):
        book = book_for(tmp_path)
        book.prepare(_DAY, "Qiqi", "Qiqi")
        folder = Path(folder_for(tmp_path))
        name = "Qiqi_20240101_000000.mp4"
        existing = folder / name
        existing.write_text("old footage")

        result = book.reserve_clip(_DAY, folder, name, owner="run-1", username="Qiqi")

        assert result.ok is False
        assert existing.read_text() == "old footage"


class TestRecorderUsesClaims:
    @pytest.fixture(autouse=True)
    def fake_stream(self, monkeypatch):
        monkeypatch.setattr(recorder, "choose_live_start_index", lambda url: -3)

    def _settings(self, tmp_path, username="Qiqi", clean="Qiqi"):
        return recorder.RecorderSettings(
            stream_url="http://example.test/live.m3u8",
            output_dir=str(tmp_path),
            clip_seconds=60,
            reconnect_seconds=5.0,
            ffmpeg_path="ffmpeg",
            person_name=clean,
            clip_name_prefix=clean + "_",
            stream_username=username,
        )

    def test_a_listed_person_records_and_claims_their_folder(self, tmp_path, monkeypatch):
        class Child:
            stdin = None

            def poll(self):
                return None

        spawned = []
        monkeypatch.setattr(
            recorder.subprocess,
            "Popen",
            lambda command, **kwargs: spawned.append(command) or Child(),
        )
        rec = recorder.Recorder(self._settings(tmp_path))

        assert rec.start(at(0)) is True
        assert len(spawned) == 1
        book = book_for(tmp_path)
        assert book.lookup(_DAY, "Qiqi").claim.clean_name == "Qiqi"
        assert os.path.isdir(folder_for(tmp_path))

    def test_an_unclaimed_existing_folder_holds_only_that_person(
        self, tmp_path, monkeypatch
    ):
        folder = Path(folder_for(tmp_path, clean_name="Qiqi"))
        folder.mkdir(parents=True)
        (folder / "Qiqi_20240101_000001.mp4").write_text("old footage")
        spawned = []
        monkeypatch.setattr(
            recorder.subprocess,
            "Popen",
            lambda command, **kwargs: spawned.append(command),
        )
        held = recorder.Recorder(self._settings(tmp_path))
        other = recorder.Recorder(
            self._settings(tmp_path, username="Noww", clean="Noww")
        )

        assert held.start(at(0)) is False
        assert spawned == []
        assert (folder / "Qiqi_20240101_000001.mp4").read_text() == "old footage"
        assert other.start(at(0)) is True
        assert len(spawned) == 1

    def test_case_variants_do_not_take_over_each_other_on_windows(
        self, tmp_path, monkeypatch
    ):
        class Child:
            stdin = None

            def poll(self):
                return None

        spawned = []
        monkeypatch.setattr(
            recorder.subprocess,
            "Popen",
            lambda command, **kwargs: spawned.append(command) or Child(),
        )
        first = recorder.Recorder(self._settings(tmp_path, username="Qiqi", clean="Qiqi"))
        second = recorder.Recorder(self._settings(tmp_path, username="qiqi", clean="qiqi"))

        assert first.start(at(0)) is True
        assert second.start(at(0)) is False
        assert len(spawned) == 1
        assert os.path.isdir(folder_for(tmp_path, clean_name="Qiqi"))
        assert not os.path.exists(
            str(tmp_path / "20240101" / "qiqi")
        ) or os.path.samefile(
            folder_for(tmp_path, clean_name="Qiqi"),
            tmp_path / "20240101" / "qiqi",
        )

    def test_a_same_second_restart_cannot_overwrite_existing_footage(
        self, tmp_path, monkeypatch
    ):
        class Child:
            stdin = None

            def poll(self):
                return None

        spawned = []
        monkeypatch.setattr(
            recorder.subprocess,
            "Popen",
            lambda command, **kwargs: spawned.append(command) or Child(),
        )
        rec = recorder.Recorder(self._settings(tmp_path))
        assert rec.start(at(0)) is True
        rec.stop()
        folder = Path(folder_for(tmp_path))
        existing = folder / "Qiqi_20240101_000000.mp4"
        existing.write_text("kept footage")

        assert rec.start(at(0)) is False
        assert len(spawned) == 1
        assert existing.read_text() == "kept footage"
        assert rec.start(at(1)) is True
        assert len(spawned) == 2

    def test_a_replaced_folder_blocks_the_restart(self, tmp_path, monkeypatch):
        class Child:
            stdin = None

            def poll(self):
                return None

        monkeypatch.setattr(
            recorder.subprocess,
            "Popen",
            lambda command, **kwargs: Child(),
        )
        rec = recorder.Recorder(self._settings(tmp_path))
        assert rec.start(at(0)) is True
        rec.stop()
        folder = Path(folder_for(tmp_path))
        folder.rename(tmp_path / "moved")
        folder.mkdir()

        assert rec.start(at(60)) is False

    def test_case_variants_both_record_when_the_day_folder_keeps_names_case_sensitive(
        self, tmp_path, monkeypatch
    ):
        day_folder = tmp_path / "20240101"
        day_folder.mkdir()
        if os.name == "nt":
            import subprocess

            enabled = subprocess.run(
                [
                    "fsutil",
                    "file",
                    "setCaseSensitiveInfo",
                    str(day_folder),
                    "enable",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if enabled.returncode != 0:
                pytest.skip("Windows case-sensitive folders are not available here")

        class Child:
            stdin = None

            def poll(self):
                return None

        spawned = []
        monkeypatch.setattr(
            recorder.subprocess,
            "Popen",
            lambda command, **kwargs: spawned.append(command) or Child(),
        )
        upper = recorder.Recorder(
            self._settings(tmp_path, username="Alice", clean="Alice")
        )
        lower = recorder.Recorder(
            self._settings(tmp_path, username="alice", clean="alice")
        )

        assert upper.start(at(0)) is True
        assert lower.start(at(0)) is True
        assert len(spawned) == 2
        assert sorted(os.listdir(day_folder)) == ["Alice", "alice"]
        assert not os.path.samefile(
            day_folder / "Alice", day_folder / "alice"
        )
        book = book_for(tmp_path)
        assert book.lookup(_DAY, "Alice").claim.clean_name == "Alice"
        assert book.lookup(_DAY, "alice").claim.clean_name == "alice"


class TestFarmThroughRealRecorder:
    @pytest.fixture(autouse=True)
    def fake_boundaries(self, monkeypatch):
        monkeypatch.setattr(recorder, "choose_live_start_index", lambda url: -3)
        monkeypatch.setattr(recorder, "create_child_job", lambda: None)
        monkeypatch.setattr(
            recorder, "_children_job", recorder._ChildrenJobForRun()
        )

    def _settings(self, tmp_path):
        return load_streams_settings(
            {"RECORDINGS_DIR": str(tmp_path), "STREAMS_DISK_WARN_GB": "10",
             "STREAMS_DISK_STOP_GB": "2"}
        )

    def test_a_held_person_does_not_stop_unrelated_people_and_a_later_day_is_free(
        self, tmp_path, monkeypatch, caplog
    ):
        class Child:
            stdin = None
            stderr = None

            def __init__(self):
                self.alive = True

            def poll(self):
                return None if self.alive else 0

            def wait(self, timeout=None):
                self.alive = False
                return 0

        spawned = []

        def fake_popen(command, **kwargs):
            spawned.append(command)
            return Child()

        monkeypatch.setattr(recorder.subprocess, "Popen", fake_popen)
        blocked_folder = Path(folder_for(tmp_path, clean_name="Blocked"))
        blocked_folder.mkdir(parents=True)
        old_footage = blocked_folder / "Blocked_20240101_000001.mp4"
        old_footage.write_text("kept")
        settings = self._settings(tmp_path)
        farm = record_streams.ListRecorderFarm(
            settings,
            recorder_factory=recorder.Recorder,
            free_space_bytes=lambda folder: 50 * GB,
            recording_day_rule=lambda moment: moment.date(),
        )

        farm.cycle(
            at(0),
            [
                ListedStream("Blocked", "http://example.test/1.m3u8"),
                ListedStream("Clean", "http://example.test/2.m3u8"),
            ],
        )

        assert len(spawned) == 1
        assert "Clean_" in spawned[0][-1]
        assert old_footage.read_text() == "kept"
        assert os.path.isdir(folder_for(tmp_path, clean_name="Clean"))
        assert not any(
            name == "Blocked"
            for name in os.listdir(str(tmp_path / "20240101"))
        ) or (blocked_folder / "Blocked_20240101_000001.mp4").exists()

        # The unrelated person keeps recording; the held one stays held.
        farm.cycle(
            at(5),
            [
                ListedStream("Blocked", "http://example.test/1.m3u8"),
                ListedStream("Clean", "http://example.test/2.m3u8"),
            ],
        )
        assert len(spawned) == 1

        # A later day has a free destination for the held person too.
        next_day = at(0) + datetime.timedelta(days=1)
        farm.cycle(
            at(86400),
            [
                ListedStream("Blocked", "http://example.test/1.m3u8"),
                ListedStream("Clean", "http://example.test/2.m3u8"),
            ],
        )
        assert len(spawned) == 2
        assert os.path.isdir(
            folder_for(tmp_path, day=next_day.date(), clean_name="Blocked")
        )
        assert old_footage.read_text() == "kept"
        farm.stop_all()

    def test_a_case_variant_at_the_same_address_is_held_instead_of_taking_over(
        self, tmp_path, monkeypatch
    ):
        class Child:
            stdin = None
            stderr = None

            def __init__(self):
                self.alive = True

            def poll(self):
                return None if self.alive else 0

            def wait(self, timeout=None):
                self.alive = False
                return 0

        spawned = []

        def fake_popen(command, **kwargs):
            spawned.append(command)
            return Child()

        monkeypatch.setattr(recorder.subprocess, "Popen", fake_popen)
        settings = self._settings(tmp_path)
        farm = record_streams.ListRecorderFarm(
            settings,
            recorder_factory=recorder.Recorder,
            free_space_bytes=lambda folder: 50 * GB,
            recording_day_rule=lambda moment: moment.date(),
        )
        entries = [
            ListedStream("Qiqi", "http://example.test/same.m3u8"),
            ListedStream("qiqi", "http://example.test/same.m3u8"),
        ]

        farm.cycle(at(0), entries)

        assert len(spawned) == 1
        assert "Qiqi_" in spawned[0][-1]
        # The uppercase recorder is still the only one running.
        farm.cycle(at(5), entries)
        assert len(spawned) == 1
        farm.stop_all()
