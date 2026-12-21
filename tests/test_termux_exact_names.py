"""Exact username spelling on the staged phone cleanup entry point.

These tests run on Windows with disposable folders.  A case-sensitive test
folder (when Windows supports the per-folder attribute) stands in for the
phone's case-sensitive staging storage; a plain temporary folder stands in for
a case-insensitive destination.  Device evidence stays separate in ticket 08.
"""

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

from core import cleanup_engine, termux_entry, termux_recovery, termux_storage  # noqa: E402
from test_termux_recovery import (  # noqa: E402
    interrupt_after_done_mark_before_moves,
    make_clip,
    make_day,
    needs_real_tools,
    note_text,
    receipts_for,
    recovery_dest,
    run_day,
)


def enable_case_sensitive(path):
    """Ask Windows to treat *path*'s child names case-sensitively."""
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


def case_sensitive_day(tmp_path, **kwargs):
    home, staging, day, settings, admission, adapter = make_day(
        tmp_path, **kwargs
    )
    if not enable_case_sensitive(day):
        pytest.skip("Windows case-sensitive folders are not available here")
    return home, staging, day, settings, admission, adapter


def receipt_bytes(receipt):
    return Path(receipt.receipt_path).read_bytes()


@needs_real_tools
class TestCaseOnlyExternalRenameOnPhone:
    def test_case_only_renamed_final_is_a_discrepancy_even_when_old_spelling_opens(
        self, tmp_path, monkeypatch
    ):
        original_rename = termux_storage.LocalStorageOS.rename_noreplace
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        original = make_clip(
            day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4
        )
        interrupt_after_done_mark_before_moves(monkeypatch, day)
        first = run_day(day, settings, admission)
        assert first.exit_code == 1
        monkeypatch.setattr(
            termux_storage.LocalStorageOS, "rename_noreplace", original_rename
        )
        receipt = receipts_for(staging, day, adapter)[0]
        before_receipt = receipt_bytes(receipt)
        original_bytes = Path(original).read_bytes()
        final = day / "Alice_20260105_010203.mp4"
        final_bytes = final.read_bytes()
        # Case-only rename on a case-insensitive destination: the old spelling
        # still opens the same physical file.
        os.rename(str(final), str(day / "ALICE_20260105_010203.mp4"))
        renamed = day / "ALICE_20260105_010203.mp4"
        assert renamed.is_file()
        assert Path(str(final)).is_file()
        assert "FIXED     Alice_20260105_010203.mp4" in note_text(day)

        second = run_day(day, settings, admission)

        assert second.exit_code == 1
        assert renamed.read_bytes() == final_bytes
        assert Path(original).read_bytes() == original_bytes
        assert receipt_bytes(receipt) == before_receipt
        joined = " ".join(second.lines)
        assert "ALICE_20260105_010203.mp4" in joined
        assert "case" in joined.lower()
        note = note_text(day)
        assert "FIXED     Alice_20260105_010203.mp4" in note
        assert "FIXED     ALICE_20260105_010203.mp4" not in note
        assert "RECYCLED" not in note

    def test_case_sensitive_case_only_renamed_final_explains_unique_folded_match(
        self, tmp_path, monkeypatch
    ):
        original_rename = termux_storage.LocalStorageOS.rename_noreplace
        home, staging, day, settings, admission, adapter = case_sensitive_day(
            tmp_path
        )
        original = make_clip(
            day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4
        )
        interrupt_after_done_mark_before_moves(monkeypatch, day)
        first = run_day(day, settings, admission)
        assert first.exit_code == 1
        monkeypatch.setattr(
            termux_storage.LocalStorageOS, "rename_noreplace", original_rename
        )
        receipt = receipts_for(staging, day, adapter)[0]
        before_receipt = receipt_bytes(receipt)
        final = day / "Alice_20260105_010203.mp4"
        renamed = day / "alice_20260105_010203.mp4"
        os.rename(str(final), str(renamed))
        renamed_bytes = renamed.read_bytes()
        original_bytes = Path(original).read_bytes()

        second = run_day(day, settings, admission)

        assert second.exit_code == 1
        assert renamed.read_bytes() == renamed_bytes
        assert Path(original).read_bytes() == original_bytes
        assert receipt_bytes(receipt) == before_receipt
        joined = " ".join(second.lines)
        assert "alice_20260105_010203.mp4" in joined
        assert "case-only external rename is a discrepancy" in joined
        assert not Path(
            recovery_dest(staging, receipt, "Alice/Alice_20260105_010203.mp4")
        ).exists()
        note = note_text(day)
        assert "FIXED     Alice_20260105_010203.mp4" in note
        assert "FIXED     alice_20260105_010203.mp4" not in note
        assert "RECYCLED" not in note

    def test_case_only_renamed_original_holds_files_and_receipt(
        self, tmp_path, monkeypatch
    ):
        original_rename = termux_storage.LocalStorageOS.rename_noreplace
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        original = make_clip(
            day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4
        )
        interrupt_after_done_mark_before_moves(monkeypatch, day)
        first = run_day(day, settings, admission)
        assert first.exit_code == 1
        monkeypatch.setattr(
            termux_storage.LocalStorageOS, "rename_noreplace", original_rename
        )
        receipt = receipts_for(staging, day, adapter)[0]
        before_receipt = receipt_bytes(receipt)
        final = day / "Alice_20260105_010203.mp4"
        final_bytes = final.read_bytes()
        renamed = day / "Alice" / "ALICE_20260105_010203.mp4"
        os.rename(str(original), str(renamed))
        renamed_bytes = renamed.read_bytes()
        assert Path(original).exists()  # old spelling still opens the same file

        second = run_day(day, settings, admission)

        assert second.exit_code == 1
        assert renamed.read_bytes() == renamed_bytes
        assert final.read_bytes() == final_bytes
        assert receipt_bytes(receipt) == before_receipt
        joined = " ".join(second.lines)
        assert "ALICE_20260105_010203.mp4" in joined
        assert "case" in joined.lower()
        assert "RECYCLED" not in note_text(day)
        assert not Path(
            recovery_dest(staging, receipt, "Alice/Alice_20260105_010203.mp4")
        ).exists()


@needs_real_tools
class TestDistinctExactOwnersThroughEntry:
    def test_case_sensitive_entry_processes_both_exact_owners_with_separate_receipts(
        self, tmp_path
    ):
        home, staging, day, settings, admission, adapter = case_sensitive_day(
            tmp_path
        )
        upper = make_clip(
            day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4
        )
        lower = make_clip(
            day / "alice" / "alice_20260105_010304.mp4", seconds=0.4
        )
        upper_bytes = Path(upper).read_bytes()
        lower_bytes = Path(lower).read_bytes()

        report = run_day(day, settings, admission)

        assert report.exit_code == 0, report.lines
        upper_day = day / "Alice_20260105_010203.mp4"
        lower_day = day / "alice_20260105_010304.mp4"
        assert upper_day.is_file()
        assert lower_day.is_file()
        receipts = receipts_for(staging, day, adapter)
        assert len(receipts) == 2
        by_final = {receipt.final_relative: receipt for receipt in receipts}
        assert set(by_final) == {
            "Alice_20260105_010203.mp4",
            "alice_20260105_010304.mp4",
        }
        assert by_final["Alice_20260105_010203.mp4"].originals[0].relative_path == (
            "Alice/Alice_20260105_010203.mp4"
        )
        assert by_final["alice_20260105_010304.mp4"].originals[0].relative_path == (
            "alice/alice_20260105_010304.mp4"
        )
        assert not Path(upper).exists()
        assert not Path(lower).exists()
        upper_dest = recovery_dest(
            staging,
            by_final["Alice_20260105_010203.mp4"],
            "Alice/Alice_20260105_010203.mp4",
        )
        lower_dest = recovery_dest(
            staging,
            by_final["alice_20260105_010304.mp4"],
            "alice/alice_20260105_010304.mp4",
        )
        assert Path(upper_dest).read_bytes() == upper_bytes
        assert Path(lower_dest).read_bytes() == lower_bytes
        note = note_text(day)
        assert note.count("FIXED     Alice_20260105_010203.mp4") == 1
        assert note.count("FIXED     alice_20260105_010304.mp4") == 1
        assert note.count("COMPLETE") == 1
        before_note = (day / "cleanup-day.txt").read_bytes()
        before_receipts = {
            receipt.token: receipt_bytes(receipt) for receipt in receipts
        }

        second = run_day(day, settings, admission)

        assert second.exit_code == 0, second.lines
        assert any("already complete" in line.lower() for line in second.lines)
        assert (day / "cleanup-day.txt").read_bytes() == before_note
        after_receipts = {
            receipt.token: receipt_bytes(receipt)
            for receipt in receipts_for(staging, day, adapter)
        }
        assert after_receipts == before_receipts


@needs_real_tools
class TestCorrectedImportAndProof:
    def test_corrected_exact_import_needs_proof_of_same_saved_object_and_content(
        self, tmp_path, monkeypatch
    ):
        original_rename = termux_storage.LocalStorageOS.rename_noreplace
        home, staging, day, settings, admission, adapter = case_sensitive_day(
            tmp_path
        )
        original = make_clip(
            day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4
        )
        interrupt_after_done_mark_before_moves(monkeypatch, day)
        first = run_day(day, settings, admission)
        assert first.exit_code == 1
        monkeypatch.setattr(
            termux_storage.LocalStorageOS, "rename_noreplace", original_rename
        )
        receipt = receipts_for(staging, day, adapter)[0]
        before = day / "Alice_20260105_010203.mp4"
        renamed = day / "alice_20260105_010203.mp4"
        os.rename(str(before), str(renamed))
        renamed_bytes = renamed.read_bytes()

        # Explicit exact correction of both the imported note and receipt.
        note_path = day / "cleanup-day.txt"
        note_path.write_text(
            note_text(day).replace(
                "FIXED     Alice_20260105_010203.mp4",
                "FIXED     alice_20260105_010203.mp4",
            ),
            encoding="utf-8",
        )
        payload = json.loads(Path(receipt.receipt_path).read_text(encoding="utf-8"))
        good_payload = dict(payload)
        good_payload["final_relative"] = "alice_20260105_010203.mp4"
        Path(receipt.receipt_path).write_text(
            json.dumps(good_payload), encoding="utf-8"
        )

        second = run_day(day, settings, admission)

        assert second.exit_code == 0, second.lines
        assert renamed.read_bytes() == renamed_bytes
        assert not Path(original).exists()
        dest = recovery_dest(
            staging, receipt, "Alice/Alice_20260105_010203.mp4"
        )
        assert Path(dest).is_file()
        note = note_text(day)
        assert note.count("FIXED     alice_20260105_010203.mp4") == 1
        assert "FIXED     Alice_20260105_010203.mp4" not in note
        assert note.count("RECYCLED  Alice/Alice_20260105_010203.mp4") == 1
        assert note.count("COMPLETE") == 1

        # Same correction without trusted proof: a different physical file
        # with the same bytes cannot stand in for the saved output.
        other_tmp = tmp_path / "no-proof"
        other_tmp.mkdir()
        (
            home2,
            staging2,
            day2,
            settings2,
            admission2,
            adapter2,
        ) = case_sensitive_day(other_tmp)
        original2 = make_clip(
            day2 / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4
        )
        interrupt_after_done_mark_before_moves(monkeypatch, day2)
        first2 = run_day(day2, settings2, admission2)
        assert first2.exit_code == 1
        monkeypatch.setattr(
            termux_storage.LocalStorageOS, "rename_noreplace", original_rename
        )
        receipt2 = receipts_for(staging2, day2, adapter2)[0]
        final2 = day2 / "Alice_20260105_010203.mp4"
        bytes2 = final2.read_bytes()
        os.remove(str(final2))
        replacement = day2 / "alice_20260105_010203.mp4"
        replacement.write_bytes(bytes2)
        (day2 / "cleanup-day.txt").write_text(
            note_text(day2).replace(
                "FIXED     Alice_20260105_010203.mp4",
                "FIXED     alice_20260105_010203.mp4",
            ),
            encoding="utf-8",
        )
        payload2 = json.loads(
            Path(receipt2.receipt_path).read_text(encoding="utf-8")
        )
        payload2["final_relative"] = "alice_20260105_010203.mp4"
        Path(receipt2.receipt_path).write_text(
            json.dumps(payload2), encoding="utf-8"
        )

        refused = run_day(day2, settings2, admission2)

        assert refused.exit_code == 1
        assert replacement.read_bytes() == bytes2
        assert Path(original2).exists()
        assert Path(receipt2.receipt_path).is_file()
        assert "not the verified output" in " ".join(refused.lines)

    def test_old_receipt_without_original_content_hash_is_held_without_moving(
        self, tmp_path, monkeypatch
    ):
        original_rename = termux_storage.LocalStorageOS.rename_noreplace
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        original = make_clip(
            day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4
        )
        interrupt_after_done_mark_before_moves(monkeypatch, day)
        first = run_day(day, settings, admission)
        assert first.exit_code == 1
        monkeypatch.setattr(
            termux_storage.LocalStorageOS, "rename_noreplace", original_rename
        )
        receipt = receipts_for(staging, day, adapter)[0]
        payload = json.loads(Path(receipt.receipt_path).read_text(encoding="utf-8"))
        payload["originals"][0].pop("sha256")
        Path(receipt.receipt_path).write_text(
            json.dumps(payload), encoding="utf-8"
        )
        before_receipt = receipt_bytes(receipt)
        original_bytes = Path(original).read_bytes()
        final = day / "Alice_20260105_010203.mp4"
        final_bytes = final.read_bytes()

        refused = run_day(day, settings, admission)

        assert refused.exit_code == 1
        assert Path(original).read_bytes() == original_bytes
        assert final.read_bytes() == final_bytes
        assert receipt_bytes(receipt) == before_receipt
        joined = " ".join(refused.lines)
        assert "no longer the same physical file" in joined
        assert "content" in joined.lower()
        assert "RECYCLED" not in note_text(day)

    def test_original_content_change_with_same_physical_fields_is_refused(
        self, tmp_path, monkeypatch
    ):
        original_rename = termux_storage.LocalStorageOS.rename_noreplace
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        original = make_clip(
            day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4
        )
        interrupt_after_done_mark_before_moves(monkeypatch, day)
        first = run_day(day, settings, admission)
        assert first.exit_code == 1
        monkeypatch.setattr(
            termux_storage.LocalStorageOS, "rename_noreplace", original_rename
        )
        receipt = receipts_for(staging, day, adapter)[0]
        before_receipt = receipt_bytes(receipt)
        payload = json.loads(before_receipt.decode("utf-8"))
        recorded = payload["originals"][0]
        data = bytearray(Path(original).read_bytes())
        data[-1] ^= 0xFF
        Path(original).write_bytes(bytes(data))
        stat_before = os.stat(original)
        os.utime(
            original,
            ns=(stat_before.st_atime_ns, recorded["mtime_ns"]),
        )
        stat_after = os.stat(original)
        assert (stat_after.st_dev, stat_after.st_ino, stat_after.st_size) == (
            recorded["device"],
            recorded["inode"],
            recorded["size"],
        )
        assert stat_after.st_mtime_ns == recorded["mtime_ns"]

        refused = run_day(day, settings, admission)

        assert refused.exit_code == 1
        assert Path(original).read_bytes() == bytes(data)
        assert receipt_bytes(receipt) == before_receipt
        joined = " ".join(refused.lines)
        assert "no longer the same physical file" in joined
        assert "content" in joined.lower()
        assert not Path(
            recovery_dest(staging, receipt, "Alice/Alice_20260105_010203.mp4")
        ).exists()


@needs_real_tools
class TestCompetingReceiptClaims:
    def _interrupted_day(self, tmp_path, monkeypatch):
        original_rename = termux_storage.LocalStorageOS.rename_noreplace
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        make_clip(day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4)
        make_clip(day / "Bob" / "Bob_20260105_010203.mp4", seconds=0.4)
        interrupt_after_done_mark_before_moves(monkeypatch, day)
        first = run_day(day, settings, admission)
        assert first.exit_code == 1
        monkeypatch.setattr(
            termux_storage.LocalStorageOS, "rename_noreplace", original_rename
        )
        return home, staging, day, settings, admission, adapter

    def _copy_receipt(self, staging, receipt, token, changes):
        source_dir = termux_storage.recovery_receipt_dir(
            str(staging), receipt.token
        )
        dest_dir = termux_storage.recovery_receipt_dir(str(staging), token)
        shutil.copytree(source_dir, dest_dir)
        receipt_path = Path(dest_dir) / termux_recovery.RECEIPT_NAME
        payload = json.loads(receipt_path.read_text(encoding="utf-8"))
        payload["token"] = token
        payload.update(changes)
        receipt_path.write_text(json.dumps(payload), encoding="utf-8")
        return receipt_path

    def test_same_exact_claim_blocks_only_that_person_and_keeps_independent_work(
        self, tmp_path, monkeypatch
    ):
        home, staging, day, settings, admission, adapter = self._interrupted_day(
            tmp_path, monkeypatch
        )
        receipt = receipts_for(staging, day, adapter)[0]
        before_receipt = receipt_bytes(receipt)
        duplicate_path = self._copy_receipt(
            staging, receipt, "b" * 16, {}
        )
        before_duplicate = duplicate_path.read_bytes()
        alice_original = day / "Alice" / "Alice_20260105_010203.mp4"
        bob_original = day / "Bob" / "Bob_20260105_010203.mp4"
        alice_final = day / "Alice_20260105_010203.mp4"
        alice_bytes = alice_original.read_bytes()
        alice_final_bytes = alice_final.read_bytes()

        report = run_day(day, settings, admission)

        assert report.exit_code == 1
        assert alice_original.read_bytes() == alice_bytes
        assert alice_final.read_bytes() == alice_final_bytes
        assert receipt_bytes(receipt) == before_receipt
        assert duplicate_path.read_bytes() == before_duplicate
        assert "more than one recovery record claims the same exact" in " ".join(
            report.lines
        )
        # Bob's independent work finishes despite Alice's disputed claim.
        assert not bob_original.exists()
        assert (day / "Bob_20260105_010203.mp4").is_file()
        assert "FIXED     Bob_20260105_010203.mp4" in note_text(day)

    def test_same_physical_object_under_two_spellings_blocks_both_claims(
        self, tmp_path, monkeypatch
    ):
        home, staging, day, settings, admission, adapter = self._interrupted_day(
            tmp_path, monkeypatch
        )
        receipt = receipts_for(staging, day, adapter)[0]
        alice_original = day / "Alice" / "Alice_20260105_010203.mp4"
        alice_final = day / "Alice_20260105_010203.mp4"
        alice_bytes = alice_original.read_bytes()
        alice_final_bytes = alice_final.read_bytes()
        payload = json.loads(Path(receipt.receipt_path).read_text(encoding="utf-8"))
        original_entry = dict(payload["originals"][0])
        original_entry["relative_path"] = "AliceCopy/Alice_20260105_010203.mp4"
        original_entry["recovery_relative"] = (
            "AliceCopy/Alice_20260105_010203.mp4"
        )
        duplicate_path = self._copy_receipt(
            staging,
            receipt,
            "c" * 16,
            {
                "final_relative": "ALICE_20260105_010203.mp4",
                "folder_relative": "AliceCopy",
                "folder_destination": "empty-folders/AliceCopy",
                "originals": [original_entry],
            },
        )

        report = run_day(day, settings, admission)

        assert report.exit_code == 1
        assert alice_original.read_bytes() == alice_bytes
        assert alice_final.read_bytes() == alice_final_bytes
        assert Path(receipt.receipt_path).is_file()
        assert duplicate_path.is_file()
        assert "more than one recovery record claims the same exact" in " ".join(
            report.lines
        )
        note = note_text(day)
        assert "RECYCLED  Alice/Alice_20260105_010203.mp4" not in note
        assert not Path(
            recovery_dest(staging, receipt, "Alice/Alice_20260105_010203.mp4")
        ).exists()


@needs_real_tools
class TestDuplicateExactDoneMarks:
    def test_duplicate_exact_done_marks_still_block_recovery(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        original = make_clip(
            day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4
        )
        original_bytes = Path(original).read_bytes()
        text = (
            "FIXED     Alice_20260105_010203.mp4  single-clip, 0.4 seconds\n"
            "FIXED     Alice_20260105_010203.mp4  single-clip, 0.4 seconds\n"
        )
        (day / "cleanup-day.txt").write_text(text, encoding="utf-8")

        report = run_day(day, settings, admission)

        assert report.exit_code == 1
        assert Path(original).read_bytes() == original_bytes
        assert (day / "cleanup-day.txt").read_text(encoding="utf-8") == text
        assert not (day / "Alice_20260105_010203.mp4").exists()


@needs_real_tools
class TestInterruptedPublicationWithoutProof:
    def test_changed_staged_file_without_proof_is_preserved_and_not_rebuilt(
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
        monkeypatch.setattr(
            termux_storage.LocalStorageOS, "rename_noreplace", original_rename
        )
        receipt = receipts_for(staging, day, adapter)[0]
        before_receipt = receipt_bytes(receipt)
        temps = [
            path
            for path in (day / "Alice").iterdir()
            if path.name.startswith(".daycleanup-tmp-")
        ]
        assert temps
        temp = temps[0]
        changed = temp.read_bytes() + b"changed"
        temp.write_bytes(changed)

        second = run_day(day, settings, admission)

        assert second.exit_code == 1
        assert temp.read_bytes() == changed
        assert not Path(final_abs).exists()
        assert Path(original).is_file()
        assert receipt_bytes(receipt) == before_receipt
        assert "no longer the one that was verified" in " ".join(second.lines)


@needs_real_tools
class TestDestinationRulesSeparately:
    def test_case_sensitive_destination_keeps_older_wrong_case_file_and_builds_exact(
        self, tmp_path
    ):
        home, staging, day, settings, admission, adapter = case_sensitive_day(
            tmp_path, originals="keep"
        )
        older = day / "Adam_20260105_001010.mp4"
        older.write_bytes(b"older uppercase result")
        clip = make_clip(
            day / "adam" / "adam_20260105_180543.mp4", seconds=0.4
        )

        report = run_day(day, settings, admission)

        assert report.exit_code == 0, report.lines
        assert older.read_bytes() == b"older uppercase result"
        exact = day / "adam_20260105_180543.mp4"
        assert exact.is_file()
        assert Path(clip).is_file()
        note = note_text(day)
        assert "FIXED     adam_20260105_180543.mp4" in note
        assert "FIXED     Adam_20260105_001010.mp4" not in note
        assert "COMPLETE" in note

    def test_case_insensitive_destination_alias_stays_occupied_and_preserves_both(
        self, tmp_path
    ):
        home, staging, day, settings, admission, adapter = make_day(
            tmp_path, originals="keep"
        )
        older = day / "Adam_20260105_180543.mp4"
        older.write_bytes(b"older uppercase result")
        clip = make_clip(
            day / "adam" / "adam_20260105_180543.mp4", seconds=0.4
        )
        clip_bytes = Path(clip).read_bytes()

        report = run_day(day, settings, admission)

        assert report.exit_code == 1
        assert older.read_bytes() == b"older uppercase result"
        assert Path(clip).read_bytes() == clip_bytes
        names = sorted(entry.name for entry in day.iterdir())
        assert "Adam_20260105_180543.mp4" in names
        assert "adam_20260105_180543.mp4" not in names
        note = note_text(day)
        assert "FIXED     adam_20260105_180543.mp4" not in note
        assert "COMPLETE" not in note
        assert "adam_20260105_180543.mp4" in " ".join(report.lines)

