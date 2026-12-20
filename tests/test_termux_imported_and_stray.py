"""Imported Windows notes, carried-over leftovers, legacy files and stray Day Files."""

import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import cleanup_engine, termux_recovery, termux_storage  # noqa: E402
from test_termux_recovery import (  # noqa: E402
    make_clip,
    make_day,
    needs_real_tools,
    note_text,
    receipts_for,
    run_day,
)


def day_file_bytes(day, name):
    return (day / name).read_bytes()


def recovery_files(staging):
    root = staging / termux_storage.RESERVED_RECOVERY_NAME
    if not root.exists():
        return []
    return sorted(path for path in root.rglob("*") if path.is_file())


class TestImportedWindowsNotes:
    @needs_real_tools
    def test_completed_windows_note_is_recognized_without_rewriting_it(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(
            tmp_path, originals="keep"
        )
        make_clip(day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4)
        first = run_day(day, settings, admission)
        assert first.exit_code == 0, first.lines
        # Make it a Windows-origin note: backslash paths and no COMPLETE rewrite.
        note_path = day / "cleanup-day.txt"
        lines = note_path.read_text(encoding="utf-8").splitlines()
        windows_lines = [
            line.replace("Alice/", "Alice\\") for line in lines if line
        ]
        windows_text = "\r\n".join(windows_lines) + "\r\n"
        note_path.write_bytes(windows_text.encode("utf-8"))
        before = note_path.read_bytes()
        before_day = day_file_bytes(day, "Alice_20260105_010203.mp4")
        before_original = Path(
            day / "Alice" / "Alice_20260105_010203.mp4"
        ).read_bytes()

        second = run_day(day, settings, admission)

        assert second.exit_code == 0, second.lines
        assert any("already complete" in line.lower() for line in second.lines)
        assert note_path.read_bytes() == before
        assert day_file_bytes(day, "Alice_20260105_010203.mp4") == before_day
        assert (
            Path(day / "Alice" / "Alice_20260105_010203.mp4").read_bytes()
            == before_original
        )

    def test_corrupt_encoded_note_stops_safely_and_keeps_progress(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        make_clip(day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4)
        note_path = day / "cleanup-day.txt"
        corrupt = b"FIXED     Alice_20260105_010203.mp4  single-clip\n\xff\xfe\n"
        note_path.write_bytes(corrupt)

        report = run_day(day, settings, admission)

        assert report.exit_code == 1
        assert note_path.read_bytes() == corrupt
        assert Path(day / "Alice" / "Alice_20260105_010203.mp4").exists()
        assert not (day / "Alice_20260105_010203.mp4").exists()

    def test_malformed_note_line_stops_safely(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        make_clip(day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4)
        note_path = day / "cleanup-day.txt"
        corrupt = "NOTAKIND  Alice/Alice_20260105_010203.mp4\n"
        note_path.write_text(corrupt, encoding="utf-8")

        report = run_day(day, settings, admission)

        assert report.exit_code == 1
        assert note_path.read_text(encoding="utf-8") == corrupt
        assert Path(day / "Alice" / "Alice_20260105_010203.mp4").exists()

    @pytest.mark.parametrize(
        "bad_path",
        [
            "..\\outside.mp4",
            "Alice\\..\\..\\outside.mp4",
            "C:\\Recordings\\Alice_20260105_010203.mp4",
            "\\\\server\\share\\Alice_20260105_010203.mp4",
        ],
    )
    def test_unsafe_windows_note_path_is_refused_without_reset(self, tmp_path, bad_path):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        original = make_clip(
            day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4
        )
        note_path = day / "cleanup-day.txt"
        text = f"RECYCLED  {bad_path}\n"
        note_path.write_text(text, encoding="utf-8")

        report = run_day(day, settings, admission)

        assert report.exit_code == 1
        assert note_path.read_text(encoding="utf-8") == text
        assert Path(original).exists()
        assert not (day / "Alice_20260105_010203.mp4").exists()

    def test_conflicting_done_marks_for_one_file_are_ambiguous(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        make_clip(day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4)
        top = day / "Alice_20260105_010203.mp4"
        top.write_bytes(b"top bytes")
        note_path = day / "cleanup-day.txt"
        text = (
            "FIXED     Alice_20260105_010203.mp4  single-clip, 0.4 seconds\n"
            "MERGED    Alice_20260105_010203.mp4  from 2 Clips, 0.4 seconds\n"
        )
        note_path.write_text(text, encoding="utf-8")

        report = run_day(day, settings, admission)

        assert report.exit_code == 1
        assert note_path.read_text(encoding="utf-8") == text
        assert top.read_bytes() == b"top bytes"
        assert Path(day / "Alice" / "Alice_20260105_010203.mp4").exists()


@needs_real_tools
class TestCarriedOverLeftovers:
    def _windows_note_day(self, tmp_path, *, with_recycled=True):
        home, staging, day, settings, admission, adapter = make_day(
            tmp_path, originals="keep"
        )
        original = make_clip(
            day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4
        )
        first = run_day(day, settings, admission)
        assert first.exit_code == 0, first.lines
        lines = [
            "FIXED     Alice_20260105_010203.mp4  single-clip, 0.4 seconds",
        ]
        if with_recycled:
            lines.append("RECYCLED  Alice\\Alice_20260105_010203.mp4")
        lines.append("COMPLETE  2026-01-06T04:00:00")
        (day / "cleanup-day.txt").write_text(
            "\n".join(lines) + "\n", encoding="utf-8"
        )
        move_settings = settings.__class__(
            **{**settings.__dict__, "originals": "move-to-recovery"}
        )
        move_admission = termux_storage.TermuxFolderAdmission(
            move_settings,
            home=str(home),
            os_adapter=adapter,
            free_space_bytes=lambda folder: 100 * 1024 ** 3,
        )
        return home, staging, day, move_settings, move_admission, adapter, original

    def test_finish_does_not_move_a_carried_over_windows_leftover(
        self, tmp_path
    ):
        (
            home,
            staging,
            day,
            settings,
            admission,
            adapter,
            original,
        ) = self._windows_note_day(tmp_path, with_recycled=False)
        original_bytes = Path(original).read_bytes()
        day_file = day / "Alice_20260105_010203.mp4"
        day_bytes = day_file.read_bytes()

        report = run_day(day, settings, admission)

        assert report.exit_code == 1
        assert Path(original).read_bytes() == original_bytes
        assert day_file.read_bytes() == day_bytes
        assert recovery_files(staging) == []
        assert receipts_for(staging, day, adapter) == ()
        assert "move" not in " ".join(report.lines).casefold() or (
            "not" in " ".join(report.lines).casefold()
            or "no " in " ".join(report.lines).casefold()
        )

    def test_finish_does_not_move_a_same_name_replacement_recorded_as_recycled(
        self, tmp_path
    ):
        (
            home,
            staging,
            day,
            settings,
            admission,
            adapter,
            original,
        ) = self._windows_note_day(tmp_path, with_recycled=True)
        original_bytes = Path(original).read_bytes()
        day_file = day / "Alice_20260105_010203.mp4"
        day_bytes = day_file.read_bytes()

        report = run_day(day, settings, admission)

        assert report.exit_code == 1
        assert Path(original).read_bytes() == original_bytes
        assert day_file.read_bytes() == day_bytes
        assert recovery_files(staging) == []
        assert receipts_for(staging, day, adapter) == ()

    @pytest.mark.parametrize("with_recycled", [False, True])
    def test_report_only_leaves_carried_over_leftovers_where_they_are(
        self, tmp_path, with_recycled
    ):
        (
            home,
            staging,
            day,
            settings,
            admission,
            adapter,
            original,
        ) = self._windows_note_day(tmp_path, with_recycled=with_recycled)
        report_settings = settings.__class__(
            **{**settings.__dict__, "leftover_originals": "report-only"}
        )
        report_admission = termux_storage.TermuxFolderAdmission(
            report_settings,
            home=str(home),
            os_adapter=adapter,
            free_space_bytes=lambda folder: 100 * 1024 ** 3,
        )
        original_bytes = Path(original).read_bytes()

        report = run_day(day, report_settings, report_admission)

        assert report.exit_code == 0, report.lines
        assert Path(original).read_bytes() == original_bytes
        assert recovery_files(staging) == []
        assert receipts_for(staging, day, adapter) == ()


@needs_real_tools
class TestLegacyInFolderDayFiles:
    def _make_legacy_day(self, tmp_path, *, occupied=False):
        home, staging, day, settings, admission, adapter = make_day(
            tmp_path, originals="keep"
        )
        source = make_clip(
            day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4
        )
        first = run_day(day, settings, admission)
        assert first.exit_code == 0, first.lines
        top = day / "Alice_20260105_010203.mp4"
        built_bytes = top.read_bytes()
        os.remove(top)
        os.remove(day / "cleanup-day.txt")
        legacy = day / "Alice" / "Alice_20260105_010203.mp4"
        legacy.write_bytes(built_bytes)
        intruder = None
        if occupied:
            intruder = top
            intruder.write_bytes(b"occupied by another result")
        (day / "cleanup-day.txt").write_text(
            "FIXED     Alice\\Alice_20260105_010203.mp4  single-clip, 0.4 seconds\n"
            "COMPLETE  2026-01-06T04:00:00\n",
            encoding="utf-8",
        )
        return (
            home,
            staging,
            day,
            settings,
            admission,
            adapter,
            legacy,
            top,
            intruder,
            built_bytes,
            source,
        )

    def test_unique_legacy_day_file_relocates_only_after_verified_publication(
        self, tmp_path
    ):
        (
            home,
            staging,
            day,
            settings,
            admission,
            adapter,
            legacy,
            top,
            intruder,
            built_bytes,
            source,
        ) = self._make_legacy_day(tmp_path)

        report = run_day(day, settings, admission)

        assert report.exit_code == 0, report.lines
        assert top.read_bytes() == built_bytes
        assert not legacy.exists()
        note = note_text(day)
        assert "FIXED     Alice_20260105_010203.mp4" in note
        assert "FIXED     Alice\\Alice_20260105_010203.mp4" not in note
        assert note.count("COMPLETE") == 1

    def test_occupied_legacy_target_preserves_both_files(self, tmp_path):
        (
            home,
            staging,
            day,
            settings,
            admission,
            adapter,
            legacy,
            top,
            intruder,
            built_bytes,
            source,
        ) = self._make_legacy_day(tmp_path, occupied=True)
        legacy_bytes = legacy.read_bytes()

        report = run_day(day, settings, admission)

        assert report.exit_code == 1
        assert top.read_bytes() == b"occupied by another result"
        assert legacy.read_bytes() == legacy_bytes == built_bytes
        assert recovery_files(staging) == []

    def test_unproved_legacy_file_is_not_relocated(self, tmp_path):
        (
            home,
            staging,
            day,
            settings,
            admission,
            adapter,
            legacy,
            top,
            intruder,
            built_bytes,
            source,
        ) = self._make_legacy_day(tmp_path)
        legacy.write_bytes(b"not playable media")

        report = run_day(day, settings, admission)

        assert report.exit_code == 1
        assert legacy.read_bytes() == b"not playable media"
        assert not top.exists()
        assert recovery_files(staging) == []


@needs_real_tools
class TestStrayDayFilesOnAndroid:
    def _prepared_day(self, tmp_path, *, stray_bytes=None):
        home, staging, day, settings, admission, adapter = make_day(
            tmp_path, originals="move-to-recovery"
        )
        make_clip(day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4)
        # Build a genuine finished day file in a second folder, then copy its
        # bytes in as the untracked result.
        builder_root = tmp_path / "builder"
        builder_root.mkdir()
        build_home, build_staging, build_day, build_settings, _, _ = make_day(
            builder_root, originals="keep"
        )
        make_clip(
            build_day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4
        )
        builder_admission = termux_storage.TermuxFolderAdmission(
            build_settings,
            home=str(build_home),
            os_adapter=termux_storage.LocalStorageOS(),
            free_space_bytes=lambda folder: 100 * 1024 ** 3,
        )
        built = run_day(build_day, build_settings, builder_admission)
        assert built.exit_code == 0, built.lines
        stray = day / "Alice_20260105_010203.mp4"
        if stray_bytes is None:
            stray.write_bytes((build_day / "Alice_20260105_010203.mp4").read_bytes())
        else:
            stray.write_bytes(stray_bytes)
        return home, staging, day, settings, admission, adapter, stray

    def test_default_adopt_accepts_a_proved_untracked_result_and_keeps_originals(
        self, tmp_path
    ):
        home, staging, day, settings, admission, adapter, stray = (
            self._prepared_day(tmp_path)
        )
        stray_bytes = stray.read_bytes()
        original = day / "Alice" / "Alice_20260105_010203.mp4"
        original_bytes = original.read_bytes()

        report = run_day(day, settings, admission)

        assert report.exit_code == 0, report.lines
        assert stray.read_bytes() == stray_bytes
        assert original.read_bytes() == original_bytes
        assert recovery_files(staging) == []
        assert receipts_for(staging, day, adapter) == ()
        joined = "\n".join(report.lines)
        assert "adopted" in joined.lower()
        assert "Original" in joined
        note = note_text(day)
        assert "FIXED     Alice_20260105_010203.mp4" in note
        assert "adopted at the top" in note
        assert "RECYCLED" not in note
        assert "COMPLETE" in note

        before_note = (day / "cleanup-day.txt").read_bytes()
        second = run_day(day, settings, admission)
        assert second.exit_code == 0, second.lines
        assert any("already complete" in line.lower() for line in second.lines)
        assert stray.read_bytes() == stray_bytes
        assert original.read_bytes() == original_bytes
        assert (day / "cleanup-day.txt").read_bytes() == before_note

    def test_unproved_collision_is_refused_and_both_are_preserved(self, tmp_path):
        home, staging, day, settings, admission, adapter, stray = (
            self._prepared_day(tmp_path, stray_bytes=b"occupied by someone else")
        )
        original = day / "Alice" / "Alice_20260105_010203.mp4"
        original_bytes = original.read_bytes()

        report = run_day(day, settings, admission)

        assert report.exit_code == 1
        assert stray.read_bytes() == b"occupied by someone else"
        assert original.read_bytes() == original_bytes
        assert recovery_files(staging) == []
        note = note_text(day)
        for mark in ("FIXED", "MERGED", "COMPLETE"):
            assert mark not in note

    def test_same_name_different_source_is_not_adopted(self, tmp_path):
        # Build a day file of a different length under the expected name.
        home, staging, day, settings, admission, adapter = make_day(
            tmp_path, originals="move-to-recovery"
        )
        make_clip(day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4)
        builder_root = tmp_path / "builder"
        builder_root.mkdir()
        build_home, build_staging, build_day, build_settings, _, _ = make_day(
            builder_root, originals="keep"
        )
        make_clip(
            build_day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.9
        )
        builder_admission = termux_storage.TermuxFolderAdmission(
            build_settings,
            home=str(build_home),
            os_adapter=termux_storage.LocalStorageOS(),
            free_space_bytes=lambda folder: 100 * 1024 ** 3,
        )
        built = run_day(build_day, build_settings, builder_admission)
        assert built.exit_code == 0, built.lines
        stray = day / "Alice_20260105_010203.mp4"
        stray.write_bytes((build_day / "Alice_20260105_010203.mp4").read_bytes())
        stray_bytes = stray.read_bytes()
        original = day / "Alice" / "Alice_20260105_010203.mp4"
        original_bytes = original.read_bytes()

        report = run_day(day, settings, admission)

        assert report.exit_code == 1
        assert stray.read_bytes() == stray_bytes
        assert original.read_bytes() == original_bytes
        assert recovery_files(staging) == []
        assert "COMPLETE" not in note_text(day)

    def test_park_and_rebuild_moves_the_untracked_result_to_private_recovery(
        self, tmp_path
    ):
        home, staging, day, settings, admission, adapter, stray = (
            self._prepared_day(tmp_path, stray_bytes=b"untracked result")
        )
        park_settings = settings.__class__(
            **{**settings.__dict__, "stray_day_file": "park-and-rebuild"}
        )
        park_admission = termux_storage.TermuxFolderAdmission(
            park_settings,
            home=str(home),
            os_adapter=adapter,
            free_space_bytes=lambda folder: 100 * 1024 ** 3,
        )

        report = run_day(day, park_settings, park_admission)

        assert report.exit_code == 0, report.lines
        recovered = [
            path
            for path in recovery_files(staging)
            if path.read_bytes() == b"untracked result"
        ]
        assert [path.name for path in recovered] == [stray.name]
        assert stray.read_bytes() != b"untracked result"
        assert "COMPLETE" in note_text(day)

    def test_failed_park_move_preserves_result_and_originals(self, tmp_path):
        home, staging, day, settings, admission, adapter, stray = (
            self._prepared_day(tmp_path, stray_bytes=b"untracked result")
        )
        park_settings = settings.__class__(
            **{**settings.__dict__, "stray_day_file": "park-and-rebuild"}
        )
        park_admission = termux_storage.TermuxFolderAdmission(
            park_settings,
            home=str(home),
            os_adapter=adapter,
            free_space_bytes=lambda folder: 100 * 1024 ** 3,
        )
        original = day / "Alice" / "Alice_20260105_010203.mp4"
        original_bytes = original.read_bytes()
        original_rename = termux_storage.LocalStorageOS.rename_noreplace

        def refuse_park(self, source, destination):
            if os.path.abspath(source) == os.path.abspath(str(stray)):
                raise OSError("the recovery folder refused the move")
            return original_rename(self, source, destination)

        from core import termux_storage as storage_module

        original_method = storage_module.LocalStorageOS.rename_noreplace
        storage_module.LocalStorageOS.rename_noreplace = refuse_park
        try:
            report = run_day(day, park_settings, park_admission)
        finally:
            storage_module.LocalStorageOS.rename_noreplace = original_method

        assert report.exit_code == 1
        assert stray.read_bytes() == b"untracked result"
        assert original.read_bytes() == original_bytes
        assert recovery_files(staging) == []

    def test_interrupted_rebuild_keeps_parked_result_and_originals(
        self, tmp_path, monkeypatch
    ):
        home, staging, day, settings, admission, adapter, stray = (
            self._prepared_day(tmp_path, stray_bytes=b"untracked result")
        )
        park_settings = settings.__class__(
            **{**settings.__dict__, "stray_day_file": "park-and-rebuild"}
        )
        park_admission = termux_storage.TermuxFolderAdmission(
            park_settings,
            home=str(home),
            os_adapter=adapter,
            free_space_bytes=lambda folder: 100 * 1024 ** 3,
        )
        original = day / "Alice" / "Alice_20260105_010203.mp4"
        original_bytes = original.read_bytes()

        def interrupt(self, path):
            raise KeyboardInterrupt()

        monkeypatch.setattr(cleanup_engine.DayCleanup, "_measured_unit", interrupt)
        report = run_day(day, park_settings, park_admission)

        assert report.exit_code == 1
        recovered = recovery_files(staging)
        assert [path.name for path in recovered] == [stray.name]
        assert recovered[0].read_bytes() == b"untracked result"
        assert not stray.exists()
        assert original.read_bytes() == original_bytes
        assert "COMPLETE" not in note_text(day)

    def test_park_and_rebuild_never_replaces_a_known_recorded_result(
        self, tmp_path
    ):
        home, staging, day, settings, admission, adapter, stray = (
            self._prepared_day(tmp_path, stray_bytes=b"untracked result")
        )
        # Replace the note with a Windows-origin note naming the top file.
        (day / "cleanup-day.txt").write_text(
            "FIXED     Alice_20260105_010203.mp4  single-clip, 0.4 seconds\n"
            "COMPLETE  2026-01-06T04:00:00\n",
            encoding="utf-8",
        )
        stray.write_bytes(b"known result bytes")
        park_settings = settings.__class__(
            **{**settings.__dict__, "stray_day_file": "park-and-rebuild"}
        )
        park_admission = termux_storage.TermuxFolderAdmission(
            park_settings,
            home=str(home),
            os_adapter=adapter,
            free_space_bytes=lambda folder: 100 * 1024 ** 3,
        )

        report = run_day(day, park_settings, park_admission)

        assert report.exit_code in (0, 1)
        assert stray.read_bytes() == b"known result bytes"
        assert recovery_files(staging) == []
        assert Path(day / "Alice" / "Alice_20260105_010203.mp4").exists()
