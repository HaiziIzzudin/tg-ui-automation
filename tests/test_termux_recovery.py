"""Receipt-backed Original disposition, recovery and interrupted-run retries."""

import dataclasses
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import cleanup_engine, termux_day, termux_entry, termux_recovery, termux_storage
from core.termux_settings import CleanupSettings


def _real_tools_available():
    return shutil.which("ffmpeg") and shutil.which("ffprobe")


needs_real_tools = pytest.mark.skipif(
    not _real_tools_available(), reason="real ffmpeg and ffprobe are not installed"
)


def _ffmpeg(*args):
    completed = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
    return completed


def make_clip(path, *, seconds=0.4, black=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    source = (
        f"color=c=black:s=1280x720:r=30:d={seconds}"
        if black
        else f"testsrc2=s=1280x720:r=30:d={seconds}"
    )
    sound = (
        f"anullsrc=r=48000:cl=stereo:d={seconds}"
        if black
        else f"sine=frequency=440:sample_rate=48000:duration={seconds}"
    )
    _ffmpeg(
        "-f", "lavfi", "-i", source,
        "-f", "lavfi", "-i", sound,
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
        "-profile:v", "high", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k",
        str(path),
    )
    return str(path)


def make_day(tmp_path, originals="move-to-recovery", **overrides):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    staging = home / "tg-ui-automation-staging"
    staging.mkdir(exist_ok=True)
    day = staging / "Recordings-20260105"
    day.mkdir(exist_ok=True)
    values = dict(
        log_level="INFO",
        ffmpeg_path=shutil.which("ffmpeg") or "ffmpeg",
        disk_warn_gb=10.0,
        disk_stop_gb=2.0,
        empty_clips="drop",
        thin_days="keep-going",
        pictureless_day_file="black",
        stray_day_file="adopt",
        leftover_originals="finish",
        staging_root=str(staging),
        originals=originals,
        untrunc_path=None,
    )
    values.update(overrides)
    settings = CleanupSettings(**values)
    adapter = termux_storage.LocalStorageOS()
    admission = termux_storage.TermuxFolderAdmission(
        settings,
        home=str(home),
        os_adapter=adapter,
        free_space_bytes=lambda folder: 100 * 1024 ** 3,
    )
    return home, staging, day, settings, admission, adapter


def run_day(day, settings, admission, **kwargs):
    kwargs.setdefault("sleep", lambda seconds: None)
    kwargs.setdefault("clock", lambda: 1000.0)
    return termux_entry.run_cleanup(
        str(day), settings, admission=admission, **kwargs
    )


def note_text(day):
    path = day / "cleanup-day.txt"
    return path.read_text(encoding="utf-8") if path.exists() else ""


def receipts_for(staging, day, adapter):
    return termux_recovery.day_receipts(
        str(staging), str(day), os_adapter=adapter
    )


def receipt_payload(receipt):
    return json.loads(Path(receipt.receipt_path).read_text(encoding="utf-8"))


def recovery_dest(staging, receipt, relative):
    return termux_storage.recovery_path_for(
        str(staging), relative, receipt.token
    )


def interrupt_after_done_mark_before_moves(monkeypatch, day):
    """Stop the run on the first recovery move, leaving the done mark written."""
    original = termux_storage.LocalStorageOS.rename_noreplace
    state = {"fired": False}

    def rename(self, source, destination):
        if (
            not state["fired"]
            and ".cleanup-recovery" in destination
            and "empty-folders" not in destination
            and ".daycleanup-probe-" not in destination
        ):
            state["fired"] = True
            raise KeyboardInterrupt()
        return original(self, source, destination)

    monkeypatch.setattr(
        termux_storage.LocalStorageOS, "rename_noreplace", rename
    )
    return state


@needs_real_tools
class TestReceiptAndPublicationOrder:
    def test_receipt_is_durable_before_publication_with_identity_proof_and_destinations(
        self, tmp_path
    ):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        original = make_clip(
            day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4
        )
        source_stat = Path(original).stat()
        source_bytes = Path(original).read_bytes()
        seen = {}

        class Inspect(termux_recovery.RecoveryDisposition):
            def before_publish(self, context):
                problem = super().before_publish(context)
                receipts = receipts_for(staging, day, adapter)
                seen["receipts"] = receipts
                seen["note"] = note_text(day)
                seen["final_exists"] = Path(context.final_path).exists()
                return problem

        disposition = Inspect(str(day), str(staging), os_adapter=adapter)
        report = run_day(day, settings, admission, disposition=disposition)
        assert report.exit_code == 0, report.lines
        assert len(seen["receipts"]) == 1
        receipt = seen["receipts"][0]
        assert "FIXED" not in seen["note"]
        assert seen["final_exists"] is False
        payload = receipt_payload(receipt)
        assert payload["final_relative"] == "Alice_20260105_010203.mp4"
        assert payload["record_kind"] == "FIXED"
        assert payload["proof"]["verified"] is True
        assert len(payload["proof"]["sha256"]) == 64
        assert payload["staged_identity"]["size"] > 0
        assert payload["originals"] == [
            {
                "relative_path": "Alice/Alice_20260105_010203.mp4",
                "device": source_stat.st_dev,
                "inode": source_stat.st_ino,
                "size": source_stat.st_size,
                "mtime_ns": source_stat.st_mtime_ns,
                "recovery_relative": "Alice/Alice_20260105_010203.mp4",
                "sha256": hashlib.sha256(source_bytes).hexdigest(),
            }
        ]
        dest = recovery_dest(staging, receipt, "Alice/Alice_20260105_010203.mp4")
        assert dest.startswith(str(staging))
        assert ".cleanup-recovery" in dest
        assert receipt.token in dest
        assert not dest.startswith(str(day))

    def test_final_file_and_completion_mark_are_synced_before_first_original_move(
        self, tmp_path, monkeypatch
    ):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        make_clip(day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4)
        final_path = os.path.abspath(str(day / "Alice_20260105_010203.mp4"))
        day_abs = os.path.abspath(str(day))
        synced_files = []
        synced_dirs = []
        move_observations = []
        original_sync_file = termux_day.TermuxFileOps.sync_file
        original_sync_dir = termux_day.TermuxFileOps.sync_dir
        original_rename = termux_storage.LocalStorageOS.rename_noreplace

        def sync_file(self, path):
            synced_files.append(os.path.abspath(path))
            return original_sync_file(self, path)

        def sync_dir(self, path):
            synced_dirs.append(os.path.abspath(path))
            return original_sync_dir(self, path)

        def rename(self, source, destination):
            if (
                ".cleanup-recovery" in destination
                and "empty-folders" not in destination
                and ".daycleanup-probe-" not in destination
            ):
                move_observations.append(
                    {
                        "final_exists": Path(final_path).exists(),
                        "final_synced": final_path in synced_files,
                        "day_synced": day_abs in synced_dirs,
                        "note": note_text(day),
                    }
                )
            return original_rename(self, source, destination)

        monkeypatch.setattr(termux_day.TermuxFileOps, "sync_file", sync_file)
        monkeypatch.setattr(termux_day.TermuxFileOps, "sync_dir", sync_dir)
        monkeypatch.setattr(
            termux_storage.LocalStorageOS, "rename_noreplace", rename
        )
        report = run_day(day, settings, admission)
        assert report.exit_code == 0, report.lines
        assert move_observations
        first = move_observations[0]
        assert first["final_exists"] is True
        assert first["final_synced"] is True
        assert first["day_synced"] is True
        assert "FIXED     Alice_20260105_010203.mp4" in first["note"]


@needs_real_tools
class TestMoveOriginalsAndFolder:
    def test_eligible_originals_move_and_empty_person_folder_moves_to_recovery(
        self, tmp_path
    ):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        original = make_clip(
            day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4
        )
        original_bytes = Path(original).read_bytes()
        report = run_day(day, settings, admission)
        assert report.exit_code == 0, report.lines
        receipts = receipts_for(staging, day, adapter)
        assert len(receipts) == 1
        receipt = receipts[0]
        relative = "Alice/Alice_20260105_010203.mp4"
        dest = recovery_dest(staging, receipt, relative)
        assert not Path(original).exists()
        assert Path(dest).read_bytes() == original_bytes
        assert not (day / "Alice").exists()
        folder_dest = os.path.join(
            termux_storage.recovery_receipt_dir(str(staging), receipt.token),
            "empty-folders",
            "Alice",
        )
        assert Path(folder_dest).is_dir()
        note = note_text(day)
        assert note.count(f"RECYCLED  {relative}") == 1
        assert note.count("COMPLETE") == 1
        text = "\n".join(report.lines)
        assert "moved to private recovery" in text
        assert receipt.token in text
        assert "recycle bin" not in text.lower()

    def test_empty_clip_is_eligible_after_the_day_is_verified(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        healthy = make_clip(
            day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4
        )
        empty = make_clip(
            day / "Alice" / "Alice_20260105_010304.mp4",
            seconds=1.0,
            black=True,
        )
        report = run_day(day, settings, admission)
        assert report.exit_code == 0, report.lines
        receipt = receipts_for(staging, day, adapter)[0]
        for relative in (
            "Alice/Alice_20260105_010203.mp4",
            "Alice/Alice_20260105_010304.mp4",
        ):
            dest = recovery_dest(staging, receipt, relative)
            assert Path(dest).is_file()
        assert not Path(healthy).exists()
        assert not Path(empty).exists()
        assert not (day / "Alice").exists()
        note = note_text(day)
        assert "EMPTY" in note
        assert note.count("RECYCLED") == 2

    def test_unknown_contents_and_their_person_folder_stay_in_place(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        original = make_clip(
            day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4
        )
        unknown = day / "Alice" / "notes.txt"
        unknown.write_text("leave me", encoding="utf-8")
        report = run_day(day, settings, admission)
        assert report.exit_code == 0, report.lines
        receipt = receipts_for(staging, day, adapter)[0]
        dest = recovery_dest(staging, receipt, "Alice/Alice_20260105_010203.mp4")
        assert not Path(original).exists()
        assert Path(dest).is_file()
        assert unknown.read_text(encoding="utf-8") == "leave me"
        assert (day / "Alice").is_dir()
        folder_dest = os.path.join(
            termux_storage.recovery_receipt_dir(str(staging), receipt.token),
            "empty-folders",
            "Alice",
        )
        assert not Path(folder_dest).exists()
        assert "UNREADABLE" in note_text(day)

    def test_settled_day_originals_stay_and_no_recovery_receipt_is_made(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        original = make_clip(
            day / "Alice" / "Alice_20260105_010203.mp4",
            seconds=1.0,
            black=True,
        )
        report = run_day(day, settings, admission)
        assert report.exit_code == 0, report.lines
        assert Path(original).is_file()
        assert receipts_for(staging, day, adapter) == ()
        assert "EMPTY" in note_text(day)
        assert "COMPLETE" in note_text(day)


@needs_real_tools
class TestInterruptedRuns:
    def test_interrupt_before_publication_cleans_owned_stage_and_rebuilds_once(
        self, tmp_path, monkeypatch
    ):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        original = make_clip(
            day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4
        )
        final_abs = os.path.abspath(str(day / "Alice_20260105_010203.mp4"))
        original_rename = termux_storage.LocalStorageOS.rename_noreplace
        state = {"fired": False}

        def rename(self, source, destination):
            if (
                not state["fired"]
                and os.path.abspath(destination) == final_abs
                and ".daycleanup-tmp-" in os.path.basename(source)
            ):
                state["fired"] = True
                raise KeyboardInterrupt()
            return original_rename(self, source, destination)

        monkeypatch.setattr(
            termux_storage.LocalStorageOS, "rename_noreplace", rename
        )
        first = run_day(day, settings, admission)
        assert first.exit_code == 1
        assert not Path(final_abs).exists()
        temps = [
            path
            for path in (day / "Alice").iterdir()
            if path.name.startswith(".daycleanup-tmp-")
        ]
        assert temps
        assert receipts_for(staging, day, adapter)

        monkeypatch.setattr(
            termux_storage.LocalStorageOS, "rename_noreplace", original_rename
        )
        second = run_day(day, settings, admission)
        assert second.exit_code == 0, second.lines
        assert Path(final_abs).is_file()
        assert len(list(day.glob("Alice_20260105_010203.mp4"))) == 1
        for path in temps:
            assert not path.exists()
        assert not Path(original).exists()
        note = note_text(day)
        assert note.count("FIXED     Alice_20260105_010203.mp4") == 1
        assert note.count("RECYCLED  Alice/Alice_20260105_010203.mp4") == 1
        assert note.count("COMPLETE") == 1

    def test_interrupt_between_publication_and_done_mark_recovers_missing_mark(
        self, tmp_path, monkeypatch
    ):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        make_clip(day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4)
        original_append = cleanup_engine.DayNote.append
        state = {"fired": False}

        def append(self, record):
            if (
                not state["fired"]
                and record.kind in (cleanup_engine.NOTE_FIXED, cleanup_engine.NOTE_MERGED)
            ):
                state["fired"] = True
                raise KeyboardInterrupt()
            return original_append(self, record)

        monkeypatch.setattr(cleanup_engine.DayNote, "append", append)
        first = run_day(day, settings, admission)
        assert first.exit_code == 1
        final = day / "Alice_20260105_010203.mp4"
        assert final.is_file()
        final_bytes = final.read_bytes()
        assert "FIXED" not in note_text(day)
        assert Path(day / "Alice" / "Alice_20260105_010203.mp4").is_file()

        monkeypatch.setattr(cleanup_engine.DayNote, "append", original_append)
        second = run_day(day, settings, admission)
        assert second.exit_code == 0, second.lines
        assert final.read_bytes() == final_bytes
        note = note_text(day)
        assert note.count("FIXED     Alice_20260105_010203.mp4") == 1
        assert note.count("RECYCLED  Alice/Alice_20260105_010203.mp4") == 1
        assert note.count("COMPLETE") == 1
        assert not (day / "Alice").exists()

    def test_interrupt_between_move_and_recorded_mark_recovers_mark_exactly_once(
        self, tmp_path, monkeypatch
    ):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        original = make_clip(
            day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4
        )
        original_bytes = Path(original).read_bytes()
        original_append = cleanup_engine.DayNote.append
        state = {"fired": False}

        def append(self, record):
            if not state["fired"] and record.kind == cleanup_engine.NOTE_RECYCLED:
                state["fired"] = True
                raise KeyboardInterrupt()
            return original_append(self, record)

        monkeypatch.setattr(cleanup_engine.DayNote, "append", append)
        first = run_day(day, settings, admission)
        assert first.exit_code == 1
        assert not Path(original).exists()
        assert "RECYCLED" not in note_text(day)
        receipt = receipts_for(staging, day, adapter)[0]
        dest = recovery_dest(staging, receipt, "Alice/Alice_20260105_010203.mp4")
        assert Path(dest).read_bytes() == original_bytes

        monkeypatch.setattr(cleanup_engine.DayNote, "append", original_append)
        second = run_day(day, settings, admission)
        assert second.exit_code == 0, second.lines
        note = note_text(day)
        assert note.count("RECYCLED  Alice/Alice_20260105_010203.mp4") == 1
        assert note.count("COMPLETE") == 1
        third = run_day(day, settings, admission)
        assert third.exit_code == 0, third.lines
        assert note_text(day).count(
            "RECYCLED  Alice/Alice_20260105_010203.mp4"
        ) == 1
        assert "already complete" in " ".join(third.lines).lower()
        assert note_text(day) == note

    def test_interrupt_halfway_through_moves_rerun_finishes_without_loss_or_duplicates(
        self, tmp_path, monkeypatch
    ):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        first_clip = make_clip(
            day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4
        )
        second_clip = make_clip(
            day / "Alice" / "Alice_20260105_010304.mp4", seconds=0.4
        )
        first_bytes = Path(first_clip).read_bytes()
        second_bytes = Path(second_clip).read_bytes()
        original_rename = termux_storage.LocalStorageOS.rename_noreplace
        state = {"recovery_moves": 0}

        def rename(self, source, destination):
            if (
                ".cleanup-recovery" in destination
                and "empty-folders" not in destination
                and ".daycleanup-probe-" not in destination
            ):
                state["recovery_moves"] += 1
                if state["recovery_moves"] == 2:
                    raise KeyboardInterrupt()
            return original_rename(self, source, destination)

        monkeypatch.setattr(
            termux_storage.LocalStorageOS, "rename_noreplace", rename
        )
        first = run_day(day, settings, admission)
        assert first.exit_code == 1
        receipt = receipts_for(staging, day, adapter)[0]
        first_dest = recovery_dest(
            staging, receipt, "Alice/Alice_20260105_010203.mp4"
        )
        second_dest = recovery_dest(
            staging, receipt, "Alice/Alice_20260105_010304.mp4"
        )
        assert Path(first_dest).read_bytes() == first_bytes
        assert not Path(first_clip).exists()
        assert Path(second_clip).exists()
        assert not Path(second_dest).exists()
        note = note_text(day)
        assert note.count("RECYCLED  Alice/Alice_20260105_010203.mp4") == 1
        assert "RECYCLED  Alice/Alice_20260105_010304.mp4" not in note

        monkeypatch.setattr(
            termux_storage.LocalStorageOS, "rename_noreplace", original_rename
        )
        second = run_day(day, settings, admission)
        assert second.exit_code == 0, second.lines
        assert Path(first_dest).read_bytes() == first_bytes
        assert Path(second_dest).read_bytes() == second_bytes
        assert not Path(first_clip).exists()
        assert not Path(second_clip).exists()
        assert not (day / "Alice").exists()
        note = note_text(day)
        assert note.count("RECYCLED  Alice/Alice_20260105_010203.mp4") == 1
        assert note.count("RECYCLED  Alice/Alice_20260105_010304.mp4") == 1
        assert note.count("COMPLETE") == 1
        assert len(receipts_for(staging, day, adapter)) == 1

    def test_failed_required_move_is_unfinished_and_reports_actual_locations(
        self, tmp_path, monkeypatch
    ):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        first_clip = make_clip(
            day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4
        )
        second_clip = make_clip(
            day / "Alice" / "Alice_20260105_010304.mp4", seconds=0.4
        )
        original_rename = termux_storage.LocalStorageOS.rename_noreplace
        state = {"recovery_moves": 0}

        def rename(self, source, destination):
            if (
                ".cleanup-recovery" in destination
                and "empty-folders" not in destination
                and ".daycleanup-probe-" not in destination
            ):
                state["recovery_moves"] += 1
                if state["recovery_moves"] == 2:
                    raise OSError("permission denied on the recovery folder")
            return original_rename(self, source, destination)

        monkeypatch.setattr(
            termux_storage.LocalStorageOS, "rename_noreplace", rename
        )
        first = run_day(day, settings, admission)
        assert first.exit_code == 1
        text = "\n".join(first.lines)
        receipt = receipts_for(staging, day, adapter)[0]
        first_dest = recovery_dest(
            staging, receipt, "Alice/Alice_20260105_010203.mp4"
        )
        second_dest = recovery_dest(
            staging, receipt, "Alice/Alice_20260105_010304.mp4"
        )
        assert "could not be moved to private recovery" in text
        assert Path(first_dest).exists()
        assert Path(second_clip).exists()
        assert not Path(second_dest).exists()
        assert str(staging) in text
        assert str(day / "Alice") in text
        assert "COMPLETE" not in note_text(day)
        assert Path(second_clip).exists()

        monkeypatch.setattr(
            termux_storage.LocalStorageOS, "rename_noreplace", original_rename
        )
        second = run_day(day, settings, admission)
        assert second.exit_code == 0, second.lines
        assert not Path(second_clip).exists()
        assert Path(second_dest).exists()
        assert note_text(day).count("RECYCLED") == 2
        assert note_text(day).count("COMPLETE") == 1


@needs_real_tools
class TestUncertainRecoveryStopsDisposition:
    def _interrupted_with_two_moves_pending(self, tmp_path, monkeypatch):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        make_clip(day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4)
        interrupt_after_done_mark_before_moves(monkeypatch, day)
        first = run_day(day, settings, admission)
        assert first.exit_code == 1
        receipt = receipts_for(staging, day, adapter)[0]
        original_rename = termux_storage.LocalStorageOS.rename_noreplace
        monkeypatch.setattr(
            termux_storage.LocalStorageOS, "rename_noreplace", original_rename
        )
        return home, staging, day, settings, admission, adapter, receipt

    def test_changed_final_output_stops_without_replacement(self, tmp_path, monkeypatch):
        home, staging, day, settings, admission, adapter, receipt = (
            self._interrupted_with_two_moves_pending(tmp_path, monkeypatch)
        )
        final = day / "Alice_20260105_010203.mp4"
        final.write_bytes(b"changed bytes")
        report = run_day(day, settings, admission)
        assert report.exit_code == 1
        assert "not the verified output" in " ".join(report.lines)
        assert final.read_bytes() == b"changed bytes"
        source = day / "Alice" / "Alice_20260105_010203.mp4"
        assert source.exists()
        dest = recovery_dest(staging, receipt, "Alice/Alice_20260105_010203.mp4")
        assert not Path(dest).exists()

    def test_missing_final_output_stops_without_rebuilding(self, tmp_path, monkeypatch):
        home, staging, day, settings, admission, adapter, receipt = (
            self._interrupted_with_two_moves_pending(tmp_path, monkeypatch)
        )
        final = day / "Alice_20260105_010203.mp4"
        final.unlink()
        report = run_day(day, settings, admission)
        assert report.exit_code == 1
        assert "missing from the top" in " ".join(report.lines)
        assert not final.exists()
        assert (day / "Alice" / "Alice_20260105_010203.mp4").exists()
        assert not Path(
            recovery_dest(staging, receipt, "Alice/Alice_20260105_010203.mp4")
        ).exists()

    def test_both_source_and_recovery_copy_present_stops(self, tmp_path, monkeypatch):
        home, staging, day, settings, admission, adapter, receipt = (
            self._interrupted_with_two_moves_pending(tmp_path, monkeypatch)
        )
        relative = "Alice/Alice_20260105_010203.mp4"
        source = day / relative
        dest = recovery_dest(staging, receipt, relative)
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, dest)
        report = run_day(day, settings, admission)
        assert report.exit_code == 1
        assert "both are present" in " ".join(report.lines)
        assert source.exists()
        assert Path(dest).exists()

    def test_neither_source_nor_recovery_copy_present_stops(self, tmp_path, monkeypatch):
        home, staging, day, settings, admission, adapter, receipt = (
            self._interrupted_with_two_moves_pending(tmp_path, monkeypatch)
        )
        relative = "Alice/Alice_20260105_010203.mp4"
        source = day / relative
        dest = recovery_dest(staging, receipt, relative)
        source.unlink()
        report = run_day(day, settings, admission)
        assert report.exit_code == 1
        assert "both are missing" in " ".join(report.lines)
        assert not source.exists()
        assert not Path(dest).exists()
        assert (day / "Alice_20260105_010203.mp4").exists()

    def test_wrong_source_identity_stops_without_moving(self, tmp_path, monkeypatch):
        home, staging, day, settings, admission, adapter, receipt = (
            self._interrupted_with_two_moves_pending(tmp_path, monkeypatch)
        )
        relative = "Alice/Alice_20260105_010203.mp4"
        source = day / relative
        source.write_bytes(b"a different file now")
        report = run_day(day, settings, admission)
        assert report.exit_code == 1
        assert "no longer the same physical file" in " ".join(report.lines)
        assert source.read_bytes() == b"a different file now"
        assert not Path(recovery_dest(staging, receipt, relative)).exists()

    def test_unverifiable_receipt_stops_without_replacement(self, tmp_path, monkeypatch):
        home, staging, day, settings, admission, adapter, receipt = (
            self._interrupted_with_two_moves_pending(tmp_path, monkeypatch)
        )
        Path(receipt.receipt_path).write_text("{not json", encoding="utf-8")
        source = day / "Alice" / "Alice_20260105_010203.mp4"
        report = run_day(day, settings, admission)
        assert report.exit_code == 1
        assert "recovery records could not be read safely" in " ".join(report.lines)
        assert source.exists()
        assert (day / "Alice_20260105_010203.mp4").exists()


@needs_real_tools
class TestKeepProspectiveAndRetrieval:
    def test_keep_is_prospective_and_cannot_undo_prior_moves(self, tmp_path, monkeypatch):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        first_clip = make_clip(
            day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4
        )
        second_clip = make_clip(
            day / "Alice" / "Alice_20260105_010304.mp4", seconds=0.4
        )
        original_rename = termux_storage.LocalStorageOS.rename_noreplace
        state = {"recovery_moves": 0}

        def rename(self, source, destination):
            if (
                ".cleanup-recovery" in destination
                and "empty-folders" not in destination
                and ".daycleanup-probe-" not in destination
            ):
                state["recovery_moves"] += 1
                if state["recovery_moves"] == 2:
                    raise KeyboardInterrupt()
            return original_rename(self, source, destination)

        monkeypatch.setattr(
            termux_storage.LocalStorageOS, "rename_noreplace", rename
        )
        first = run_day(day, settings, admission)
        assert first.exit_code == 1
        receipt = receipts_for(staging, day, adapter)[0]
        first_dest = recovery_dest(
            staging, receipt, "Alice/Alice_20260105_010203.mp4"
        )
        assert Path(first_dest).exists()
        assert Path(second_clip).exists()

        monkeypatch.setattr(
            termux_storage.LocalStorageOS, "rename_noreplace", original_rename
        )
        keep_settings = dataclasses.replace(settings, originals="keep")
        keep_admission = termux_storage.TermuxFolderAdmission(
            keep_settings,
            home=str(home),
            os_adapter=adapter,
            free_space_bytes=lambda folder: 100 * 1024 ** 3,
        )
        second = run_day(day, keep_settings, keep_admission)
        assert second.exit_code == 0, second.lines
        assert Path(first_dest).exists()
        assert not Path(first_clip).exists()
        assert Path(second_clip).exists()
        assert (day / "Alice").is_dir()
        note = note_text(day)
        assert note.count("RECYCLED  Alice/Alice_20260105_010203.mp4") == 1
        assert "RECYCLED  Alice/Alice_20260105_010304.mp4" not in note
        assert "COMPLETE" in note

        # Changing back resumes only the receipt-backed remaining work.
        third = run_day(day, settings, admission)
        assert third.exit_code == 0, third.lines
        assert not Path(second_clip).exists()
        assert not (day / "Alice").exists()
        note = note_text(day)
        assert note.count("RECYCLED  Alice/Alice_20260105_010304.mp4") == 1
        assert note.count("COMPLETE") == 1

    def test_recovered_original_is_copied_to_separate_path_without_overwriting(
        self, tmp_path
    ):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        original = make_clip(
            day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4
        )
        original_bytes = Path(original).read_bytes()
        report = run_day(day, settings, admission)
        assert report.exit_code == 0, report.lines
        receipt = receipts_for(staging, day, adapter)[0]
        relative = "Alice/Alice_20260105_010203.mp4"
        recovery_copy = recovery_dest(staging, receipt, relative)
        assert Path(recovery_copy).read_bytes() == original_bytes

        retrieved_dir = tmp_path / "retrieved"
        copied = termux_recovery.retrieve_original(
            str(staging),
            receipt.token,
            relative,
            str(retrieved_dir),
            os_adapter=adapter,
        )
        assert Path(copied).read_bytes() == original_bytes
        assert Path(recovery_copy).read_bytes() == original_bytes
        assert Path(copied) != Path(recovery_copy)
        Path(copied).write_bytes(b"sentinel")
        with pytest.raises(FileExistsError):
            termux_recovery.retrieve_original(
                str(staging),
                receipt.token,
                relative,
                str(retrieved_dir),
                os_adapter=adapter,
            )
        assert Path(copied).read_bytes() == b"sentinel"
        assert Path(recovery_copy).read_bytes() == original_bytes
        # Retention is permanent: a later run keeps the receipt and stored file.
        assert Path(receipt.receipt_path).is_file()
        assert Path(recovery_copy).is_file()
