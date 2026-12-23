"""Windows Daily Cleanup recovery and historical-record rules.

These tests drive the normal cleanup engine through the same fake recording
tool, collecting recycle bin and fake clock as the engine's own tests, using
disposable folders only. They cover the exact-name recovery cases on top of the
Ticket 01 exact-name foundation:

* a failed final-name proof keeps Originals and a rollback never replaces or
  moves another entry that took the final slot;
* historical claims are respected only when positive contemporaneous evidence
  (a verifiable recovery record) binds the exact Original path, physical
  identity and content to the verified result, and only for those inputs;
* wrong-case finals, aliases and old nested results cannot authorize adoption,
  parking, relocation or note updates.
"""
import hashlib
import json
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
    TEMP_PREFIX,
)

from test_cleanup_engine import (
    DAY_FOLDER_NAME,
    FakeClock,
    FakeRecordingTool,
    make_engine,
    note_lines,
    only_reads,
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
    (Path(day_folder) / DAY_NOTE_NAME).write_text(
        "".join(line + "\n" for line in lines), encoding="utf-8"
    )


def note_kinds(day_folder, kind):
    return [line for line in note_lines(day_folder) if line.startswith(kind)]


RECOVERY_LEDGER_NAME = "cleanup-recovery.json"


def file_identity(path):
    """Return the physical and content identity a recovery record stores."""
    path = Path(path)
    data = path.read_bytes()
    info = os.stat(path)
    return {
        "device": int(info.st_dev),
        "inode": int(info.st_ino),
        "size": int(info.st_size),
        "mtime_ns": int(info.st_mtime_ns),
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def receipt_payload(
    day_folder,
    *,
    token,
    person,
    final_name,
    originals,
    record_kind="FIXED",
    record_detail="single-clip, 10.0 seconds",
):
    """Build one recovery record binding Originals to a verified result."""
    final_path = Path(day_folder) / final_name
    return {
        "token": token,
        "person": person,
        "final_relative": final_name,
        "record_kind": record_kind,
        "record_detail": record_detail,
        "final_identity": file_identity(final_path),
        "originals": [
            {"relative_path": relative, **file_identity(Path(day_folder) / relative)}
            for relative in originals
        ],
    }


def write_receipts(day_folder, *receipts):
    (Path(day_folder) / RECOVERY_LEDGER_NAME).write_text(
        json.dumps({"version": 1, "receipts": list(receipts)}, indent=2),
        encoding="utf-8",
    )


def put_day_file(day_folder, tool, name, *, frames, seconds, content=b"day file bytes"):
    path = Path(day_folder) / name
    path.write_bytes(content)
    tool.media[str(path)] = (frames, seconds)
    tool.converted[str(path)] = frames
    return path


class TestRollbackDoesNotTouchAnotherEntry:
    """A failed read-back rolls back only this run's own proved output."""

    def test_a_replacement_entry_at_the_final_name_is_left_alone(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        final = day_folder / "Alif_20260105_231500.mp4"
        replaced = []
        real = tool.__call__

        def runner(command):
            if final.is_file() and not replaced:
                # Another program replaces the final name just as this run
                # starts reading it back. The read-back then loses pictures.
                replaced.append(str(final))
                final.unlink()
                final.write_bytes(b"another entry bytes")
                tool.media[str(final)] = (250, 10.0)
                tool.converted[str(final)] = 250
            return real(command)

        result = make_engine(
            day_folder, tool, bin_folder, clock, runner=runner
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert replaced
        # The replacement still occupies the final slot; rollback must not move,
        # rename or replace it.
        assert final.is_file()
        assert final.read_bytes() == b"another entry bytes"
        assert source.read_bytes() == b"clip bytes"
        assert bin_names(bin_folder) == []
        assert note_kinds(day_folder, "FIXED") == []
        assert note_kinds(day_folder, "MERGED") == []


class TestHistoricalReceiptCoversSpecificOriginals:
    """Positive recovery evidence is honoured only for the inputs it binds."""

    def test_a_receipt_binding_one_wrong_case_original_disposes_only_that_input(
        self, day_folder, tool, bin_folder, clock
    ):
        final = put_day_file(
            day_folder,
            tool,
            "Alice_20260105_231500.mp4",
            frames=450,
            seconds=15.0,
        )
        alice = day_folder / "Alice"
        alice.mkdir()
        exact = write_clip(
            alice,
            "Alice_260105_231500.mp4",
            tool,
            frames=300,
            seconds=10.0,
            content=b"exact clip bytes",
        )
        wrong_case = write_clip(
            alice,
            "alice_260105_232000.mp4",
            tool,
            frames=150,
            seconds=5.0,
            content=b"wrong case clip bytes",
        )
        unrelated = write_clip(
            alice,
            "Bob_260105_233000.mp4",
            tool,
            frames=60,
            seconds=2.0,
            content=b"unrelated clip bytes",
        )
        write_note(
            day_folder,
            "MERGED    Alice_20260105_231500.mp4  from 2 Clips, 15.0 seconds",
        )
        write_receipts(
            day_folder,
            receipt_payload(
                day_folder,
                token="history-token",
                person="Alice",
                final_name=final.name,
                originals=["Alice/alice_260105_232000.mp4"],
                record_kind="MERGED",
                record_detail="from 2 Clips, 15.0 seconds",
            ),
        )
        ledger_before = (day_folder / RECOVERY_LEDGER_NAME).read_bytes()

        bilal = day_folder / "Bilal"
        bilal.mkdir()
        bilal_clip = write_clip(
            bilal, "Bilal_260105_234000.mp4", tool, frames=300, seconds=10.0
        )

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        # The verified result and the evidence are preserved unchanged.
        assert final.read_bytes() == b"day file bytes"
        assert (day_folder / RECOVERY_LEDGER_NAME).read_bytes() == ledger_before
        # The two Originals the day file proved and the receipt covered went to
        # the bin; the unrelated mismatch stayed exactly where it was.
        assert not exact.exists()
        assert not wrong_case.exists()
        assert unrelated.read_bytes() == b"unrelated clip bytes"
        assert alice.is_dir()
        assert bin_names(bin_folder) == sorted(
            ["Alice_260105_231500.mp4", "alice_260105_232000.mp4", "Bilal", bilal_clip.name]
        )
        assert "RECYCLED  Alice/alice_260105_232000.mp4" in note_lines(day_folder)
        assert "RECYCLED  Alice/Alice_260105_231500.mp4" in note_lines(day_folder)
        # The unrelated wrong-case context still finishes independently.
        assert (day_folder / "Bilal_20260105_234000.mp4").is_file()
        assert not bilal.exists()
        # Only the remaining mismatch is reported as left untouched.
        skipped = "\n".join(note_kinds(day_folder, "SKIPPED"))
        assert "Alice/Bob_260105_233000.mp4" in skipped
        assert "Alice/alice_260105_232000.mp4" not in skipped

    def _history_setup(self, day_folder, tool):
        final = put_day_file(
            day_folder,
            tool,
            "Alice_20260105_231500.mp4",
            frames=450,
            seconds=15.0,
        )
        alice = day_folder / "Alice"
        alice.mkdir()
        exact = write_clip(
            alice,
            "Alice_260105_231500.mp4",
            tool,
            frames=300,
            seconds=10.0,
            content=b"exact clip bytes",
        )
        wrong_case = write_clip(
            alice,
            "alice_260105_232000.mp4",
            tool,
            frames=150,
            seconds=5.0,
            content=b"wrong case clip bytes",
        )
        write_note(
            day_folder,
            "MERGED    Alice_20260105_231500.mp4  from 2 Clips, 15.0 seconds",
        )
        bilal = day_folder / "Bilal"
        bilal.mkdir()
        bilal_clip = write_clip(
            bilal, "Bilal_260105_234000.mp4", tool, frames=300, seconds=10.0
        )
        return final, alice, exact, wrong_case, bilal, bilal_clip

    def test_without_a_record_the_historical_wrong_case_original_is_held(
        self, day_folder, tool, bin_folder, clock
    ):
        final, alice, exact, wrong_case, bilal, bilal_clip = self._history_setup(
            day_folder, tool
        )

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        assert final.read_bytes() == b"day file bytes"
        assert exact.read_bytes() == b"exact clip bytes"
        assert wrong_case.read_bytes() == b"wrong case clip bytes"
        # The independent exact cohort still finishes.
        assert (day_folder / "Bilal_20260105_234000.mp4").is_file()
        assert not bilal.exists()
        # Only Bilal's own completed day went to the bin: nothing for Alice was
        # disposed of on a historical note's word.
        assert bin_names(bin_folder) == sorted(["Bilal", bilal_clip.name])
        assert "Alice/alice_260105_232000.mp4" in "\n".join(
            note_kinds(day_folder, "SKIPPED")
        )

    @pytest.mark.parametrize(
        "label",
        [
            "wrong_case_relative",
            "similar_time",
            "suffix",
            "wrong_size_and_hash",
            "missing_result",
            "wrong_person",
        ],
    )
    def test_an_imprecise_recovery_claim_proves_nothing(
        self, label, day_folder, tool, bin_folder, clock, caplog
    ):
        import logging

        final, alice, exact, wrong_case, bilal, bilal_clip = self._history_setup(
            day_folder, tool
        )
        receipt = receipt_payload(
            day_folder,
            token="imprecise-token",
            person="Alice",
            final_name=final.name,
            originals=["Alice/alice_260105_232000.mp4"],
            record_kind="MERGED",
            record_detail="from 2 Clips, 15.0 seconds",
        )
        entry = receipt["originals"][0]
        if label == "wrong_case_relative":
            entry["relative_path"] = "Alice/ALICE_260105_232000.mp4"
        elif label == "similar_time":
            entry["relative_path"] = "Alice/alice_260105_232001.mp4"
        elif label == "suffix":
            entry["relative_path"] = "Alice/alice_260105_232000_2.mp4"
        elif label == "wrong_size_and_hash":
            entry["size"] = int(entry["size"]) + 1
            entry["sha256"] = "0" * 64
        elif label == "missing_result":
            receipt["final_identity"]["sha256"] = "f" * 64
        elif label == "wrong_person":
            receipt["person"] = "alice"
        write_receipts(day_folder, receipt)

        with caplog.at_level(logging.WARNING):
            result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        assert final.read_bytes() == b"day file bytes"
        assert exact.read_bytes() == b"exact clip bytes"
        assert wrong_case.read_bytes() == b"wrong case clip bytes"
        assert bin_names(bin_folder) == sorted(["Bilal", bilal_clip.name])
        assert (day_folder / "Bilal_20260105_234000.mp4").is_file()
        skipped = "\n".join(note_kinds(day_folder, "SKIPPED"))
        assert "Alice/alice_260105_232000.mp4" in skipped
        if label != "wrong_person":
            assert "recovery record" in caplog.text

    def test_a_malformed_recovery_record_is_reported_and_proves_nothing(
        self, day_folder, tool, bin_folder, clock, caplog
    ):
        import logging

        final, alice, exact, wrong_case, bilal, bilal_clip = self._history_setup(
            day_folder, tool
        )
        (day_folder / RECOVERY_LEDGER_NAME).write_text(
            "{this is not json", encoding="utf-8"
        )

        with caplog.at_level(logging.WARNING):
            result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        assert final.read_bytes() == b"day file bytes"
        assert exact.read_bytes() == b"exact clip bytes"
        assert wrong_case.read_bytes() == b"wrong case clip bytes"
        assert bin_names(bin_folder) == sorted(["Bilal", bilal_clip.name])
        assert "recovery records were not usable" in caplog.text

    def test_competing_receipt_claims_for_one_original_are_ambiguous(
        self, day_folder, tool, bin_folder, clock
    ):
        final, alice, exact, wrong_case, bilal, bilal_clip = self._history_setup(
            day_folder, tool
        )
        first = receipt_payload(
            day_folder,
            token="token-one",
            person="Alice",
            final_name=final.name,
            originals=["Alice/alice_260105_232000.mp4"],
            record_kind="MERGED",
            record_detail="from 2 Clips, 15.0 seconds",
        )
        second = receipt_payload(
            day_folder,
            token="token-two",
            person="Alice",
            final_name=final.name,
            originals=["Alice/alice_260105_232000.mp4"],
            record_kind="MERGED",
            record_detail="from 2 Clips, 15.0 seconds",
        )
        write_receipts(day_folder, first, second)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        assert final.read_bytes() == b"day file bytes"
        assert exact.read_bytes() == b"exact clip bytes"
        assert wrong_case.read_bytes() == b"wrong case clip bytes"
        assert bin_names(bin_folder) == sorted(["Bilal", bilal_clip.name])
        skipped = "\n".join(note_kinds(day_folder, "SKIPPED"))
        assert "more than one recovery record claims this Original" in skipped

    def test_a_record_written_exactly_as_documented_proves_only_its_named_original(
        self, day_folder, tool, bin_folder, clock
    ):
        final, alice, exact, wrong_case, bilal, bilal_clip = self._history_setup(
            day_folder, tool
        )
        other_wrong_case = write_clip(
            alice,
            "alice_260105_232500.mp4",
            tool,
            frames=60,
            seconds=2.0,
            content=b"unnamed wrong case bytes",
        )
        # Exactly the fields documented in README.md, nothing else.
        documented_record = {
            "version": 1,
            "receipts": [
                {
                    "token": "documented-token",
                    "person": "Alice",
                    "final_relative": final.name,
                    "record_kind": "MERGED",
                    "final_identity": file_identity(final),
                    "originals": [
                        {
                            "relative_path": "Alice/alice_260105_232000.mp4",
                            **file_identity(wrong_case),
                        }
                    ],
                }
            ],
        }
        (day_folder / RECOVERY_LEDGER_NAME).write_text(
            json.dumps(documented_record, indent=2), encoding="utf-8"
        )
        ledger_before = (day_folder / RECOVERY_LEDGER_NAME).read_bytes()

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        assert final.read_bytes() == b"day file bytes"
        assert not wrong_case.exists()
        assert not exact.exists()
        assert other_wrong_case.read_bytes() == b"unnamed wrong case bytes"
        assert (day_folder / RECOVERY_LEDGER_NAME).read_bytes() == ledger_before
        # The independent person still finishes, and only the named Original
        # plus the exact cohort it finished with left Alice's folder.
        assert (day_folder / "Bilal_20260105_234000.mp4").is_file()
        assert bin_names(bin_folder) == sorted(
            ["Alice_260105_231500.mp4", "alice_260105_232000.mp4", "Bilal", bilal_clip.name]
        )
        skipped = "\n".join(note_kinds(day_folder, "SKIPPED"))
        assert "Alice/alice_260105_232500.mp4" in skipped
        assert "Alice/alice_260105_232000.mp4" not in skipped

    def test_equal_size_changed_content_at_the_same_path_proves_nothing(
        self, day_folder, tool, bin_folder, clock
    ):
        final, alice, exact, wrong_case, bilal, bilal_clip = self._history_setup(
            day_folder, tool
        )
        receipt = receipt_payload(
            day_folder,
            token="equal-size-token",
            person="Alice",
            final_name=final.name,
            originals=["Alice/alice_260105_232000.mp4"],
            record_kind="MERGED",
            record_detail="from 2 Clips, 15.0 seconds",
        )
        write_receipts(day_folder, receipt)
        original_info = os.stat(wrong_case)
        replacement = b"WRONG CASE CLIP BYTES"
        assert len(replacement) == len(b"wrong case clip bytes")
        wrong_case.write_bytes(replacement)
        os.utime(
            wrong_case,
            ns=(original_info.st_atime_ns, original_info.st_mtime_ns),
        )

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        assert final.read_bytes() == b"day file bytes"
        assert exact.read_bytes() == b"exact clip bytes"
        assert wrong_case.read_bytes() == replacement
        assert bin_names(bin_folder) == sorted(["Bilal", bilal_clip.name])
        skipped = "\n".join(note_kinds(day_folder, "SKIPPED"))
        assert "the file now on disk is not the recorded physical Original and content" in skipped


class TestInterruptionRecoveryControls:
    """Both crash sides keep working for the exact cohort only."""

    def test_a_verified_exact_result_published_before_the_note_is_adopted(
        self, day_folder, tool, bin_folder, clock
    ):
        final = put_day_file(
            day_folder,
            tool,
            "adam_20260105_180543.mp4",
            frames=300,
            seconds=10.0,
        )
        person = day_folder / "adam"
        person.mkdir()
        clip = write_clip(
            person, "adam_20260105_180543.mp4", tool, frames=300, seconds=10.0
        )

        result = make_engine(
            day_folder, tool, bin_folder, clock
        ).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert final.read_bytes() == b"day file bytes"
        assert not clip.exists()
        assert not person.exists()
        assert bin_names(bin_folder) == ["adam", clip.name]
        assert "FIXED     adam_20260105_180543.mp4" in "\n".join(
            note_kinds(day_folder, "FIXED")
        )

    def test_a_verified_exact_result_noted_before_recycling_is_finished(
        self, day_folder, tool, bin_folder, clock
    ):
        final = put_day_file(
            day_folder,
            tool,
            "adam_20260105_180543.mp4",
            frames=300,
            seconds=10.0,
        )
        person = day_folder / "adam"
        person.mkdir()
        clip = write_clip(
            person, "adam_20260105_180543.mp4", tool, frames=300, seconds=10.0
        )
        write_note(
            day_folder,
            "FIXED     adam_20260105_180543.mp4  single-clip, 10.0 seconds",
        )

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert final.read_bytes() == b"day file bytes"
        assert not clip.exists()
        assert not person.exists()
        assert bin_names(bin_folder) == ["adam", clip.name]

    def test_a_failed_final_name_proof_keeps_every_original(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        source = write_clip(
            person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        final = day_folder / "Alif_20260105_231500.mp4"
        real = tool.__call__

        def runner(command):
            if final.is_file():
                tool.media[str(final)] = (250, 10.0)
                tool.converted[str(final)] = 250
            return real(command)

        result = make_engine(
            day_folder, tool, bin_folder, clock, runner=runner
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert source.read_bytes() == b"clip bytes"
        assert not final.exists()
        assert bin_names(bin_folder) == []
        assert note_kinds(day_folder, "FIXED") == []


class TestStaleHandledWrongCaseNeedsEvidence:
    """A stale handled wrong-case Original is recycled only with a valid record."""

    def _setup(self, day_folder, tool):
        final = put_day_file(
            day_folder,
            tool,
            "Alice_20260105_231500.mp4",
            frames=300,
            seconds=10.0,
        )
        alice = day_folder / "Alice"
        alice.mkdir()
        claimed = write_clip(
            alice,
            "alice_260105_235900.mp4",
            tool,
            frames=60,
            seconds=2.0,
            content=b"historically handled bytes",
        )
        unclaimed = write_clip(
            alice,
            "Bob_260105_235930.mp4",
            tool,
            frames=60,
            seconds=2.0,
            content=b"never claimed bytes",
        )
        write_note(
            day_folder,
            "FIXED     Alice_20260105_231500.mp4  single-clip, 10.0 seconds",
            "RECYCLED  Alice/alice_260105_235900.mp4",
        )
        return final, alice, claimed, unclaimed

    def test_without_a_valid_record_the_old_row_disposes_nothing(
        self, day_folder, tool, bin_folder, clock
    ):
        final, alice, claimed, unclaimed = self._setup(day_folder, tool)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        assert final.read_bytes() == b"day file bytes"
        assert claimed.read_bytes() == b"historically handled bytes"
        assert unclaimed.read_bytes() == b"never claimed bytes"
        assert bin_names(bin_folder) == []

    def test_a_valid_record_disposes_only_its_own_original(
        self, day_folder, tool, bin_folder, clock
    ):
        final, alice, claimed, unclaimed = self._setup(day_folder, tool)
        write_receipts(
            day_folder,
            receipt_payload(
                day_folder,
                token="stale-token",
                person="Alice",
                final_name=final.name,
                originals=["Alice/alice_260105_235900.mp4"],
            ),
        )
        ledger_before = (day_folder / RECOVERY_LEDGER_NAME).read_bytes()

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        assert not claimed.exists()
        assert unclaimed.read_bytes() == b"never claimed bytes"
        assert alice.is_dir()
        assert bin_names(bin_folder) == ["alice_260105_235900.mp4"]
        assert final.read_bytes() == b"day file bytes"
        assert (day_folder / RECOVERY_LEDGER_NAME).read_bytes() == ledger_before
        skipped = "\n".join(note_kinds(day_folder, "SKIPPED"))
        assert "Alice/Bob_260105_235930.mp4" in skipped
        assert "Alice/alice_260105_235900.mp4" not in skipped


class TestRecoveryEvidenceNeverAuthorizesOtherMutations:
    """A recovery record is evidence about Originals, never adoption or parking."""

    @pytest.mark.parametrize("policy", ["adopt", "park-and-rebuild"])
    def test_a_wrong_case_final_alias_is_not_adopted_or_parked(
        self, policy, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alice"
        person.mkdir()
        clip = write_clip(
            person, "Alice_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        stray = put_day_file(
            day_folder,
            tool,
            "alice_20260105_231500.mp4",
            frames=300,
            seconds=10.0,
            content=b"wrong case final bytes",
        )
        write_receipts(
            day_folder,
            receipt_payload(
                day_folder,
                token="adoption-token",
                person="Alice",
                final_name=stray.name,
                originals=["Alice/Alice_260105_231500.mp4"],
            ),
        )
        ledger_before = (day_folder / RECOVERY_LEDGER_NAME).read_bytes()

        result = make_engine(
            day_folder, tool, bin_folder, clock, stray_day_file=policy
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert stray.read_bytes() == b"wrong case final bytes"
        assert clip.read_bytes() == b"clip bytes"
        assert bin_names(bin_folder) == []
        assert note_kinds(day_folder, "FIXED") == []
        assert note_kinds(day_folder, "MERGED") == []
        assert (day_folder / RECOVERY_LEDGER_NAME).read_bytes() == ledger_before
        assert not list(day_folder.glob(TEMP_PREFIX + "*"))

    def test_park_policy_leaves_an_unrelated_wrong_case_final_alone(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alice"
        person.mkdir()
        clip = write_clip(
            person, "Alice_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        unrelated = put_day_file(
            day_folder,
            tool,
            "alice_20260105_235900.mp4",
            frames=60,
            seconds=2.0,
            content=b"unrelated wrong case bytes",
        )

        result = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            stray_day_file="park-and-rebuild",
        ).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert (day_folder / "Alice_20260105_231500.mp4").is_file()
        assert unrelated.read_bytes() == b"unrelated wrong case bytes"
        assert bin_names(bin_folder) == ["Alice", clip.name]
        assert not list(day_folder.glob(TEMP_PREFIX + "alice*"))

    def test_a_recorded_wrong_case_final_cannot_finish_or_dispose_exact_person(
        self, day_folder, tool, bin_folder, clock
    ):
        recorded = put_day_file(
            day_folder,
            tool,
            "alice_20260105_231500.mp4",
            frames=300,
            seconds=10.0,
            content=b"recorded wrong case bytes",
        )
        person = day_folder / "Alice"
        person.mkdir()
        clip = write_clip(
            person, "Alice_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        write_note(
            day_folder,
            "FIXED     alice_20260105_231500.mp4  single-clip, 10.0 seconds",
        )

        first = make_engine(day_folder, tool, bin_folder, clock).run()
        second = make_engine(day_folder, tool, bin_folder, clock).run()

        assert first.exit_code == EXIT_STOPPED
        assert second.exit_code == EXIT_STOPPED
        assert recorded.read_bytes() == b"recorded wrong case bytes"
        assert clip.read_bytes() == b"clip bytes"
        assert bin_names(bin_folder) == []
        assert note_kinds(day_folder, "FIXED") == [
            "FIXED     alice_20260105_231500.mp4  single-clip, 10.0 seconds"
        ]

    def test_a_wrong_case_nested_record_is_not_relocated_or_rewritten(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        nested = person / "alif_20260105_231500.mp4"
        nested.write_bytes(b"nested wrong case bytes")
        write_note(
            day_folder,
            "FIXED     Alif/alif_20260105_231500.mp4  single-clip, 10.0 seconds",
        )
        write_receipts(
            day_folder,
            {
                "token": "nested-token",
                "person": "Alif",
                "final_relative": "Alif/alif_20260105_231500.mp4",
                "record_kind": "FIXED",
                "record_detail": "single-clip, 10.0 seconds",
                "final_identity": file_identity(nested),
                "originals": [],
            },
        )
        note_before = note_lines(day_folder)

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        assert nested.read_bytes() == b"nested wrong case bytes"
        assert not (day_folder / "alif_20260105_231500.mp4").exists()
        assert not (day_folder / "Alif_20260105_231500.mp4").exists()
        assert bin_names(bin_folder) == []
        assert note_kinds(day_folder, "FIXED") == [
            "FIXED     Alif/alif_20260105_231500.mp4  single-clip, 10.0 seconds"
        ]
        assert note_before[0] in note_lines(day_folder)

    def test_a_case_only_renamed_old_nested_result_is_not_relocated(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        nested = person / "alif_20260105_231500.mp4"
        nested.write_bytes(b"case renamed nested bytes")
        write_note(
            day_folder,
            "FIXED     Alif/Alif_20260105_231500.mp4  single-clip, 10.0 seconds",
        )

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        assert nested.read_bytes() == b"case renamed nested bytes"
        assert not (day_folder / "Alif_20260105_231500.mp4").exists()
        assert not (day_folder / "alif_20260105_231500.mp4").exists()
        assert bin_names(bin_folder) == []
        assert note_kinds(day_folder, "FIXED") == [
            "FIXED     Alif/Alif_20260105_231500.mp4  single-clip, 10.0 seconds"
        ]

    def test_an_occupied_case_alias_blocks_relocating_an_exact_nested_result(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        nested = person / "Alif_20260105_231500.mp4"
        nested.write_bytes(b"nested exact bytes")
        occupied = day_folder / "alif_20260105_231500.mp4"
        occupied.write_bytes(b"occupied alias bytes")
        write_note(
            day_folder,
            "FIXED     Alif/Alif_20260105_231500.mp4  single-clip, 10.0 seconds",
        )

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_STOPPED
        assert nested.read_bytes() == b"nested exact bytes"
        assert occupied.read_bytes() == b"occupied alias bytes"
        assert bin_names(bin_folder) == []
        assert note_kinds(day_folder, "FIXED") == [
            "FIXED     Alif/Alif_20260105_231500.mp4  single-clip, 10.0 seconds"
        ]

    def test_an_exact_old_nested_result_still_relocates_once(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        nested = person / "Alif_20260105_231500.mp4"
        nested.write_bytes(b"exact old nested bytes")
        write_note(
            day_folder,
            "FIXED     Alif/Alif_20260105_231500.mp4  single-clip, 10.0 seconds",
        )

        first = make_engine(day_folder, tool, bin_folder, clock).run()
        commands_before = len(tool.commands)
        second = make_engine(day_folder, tool, bin_folder, clock).run()

        assert first.exit_code == EXIT_COMPLETE, first.reason
        assert second.exit_code == EXIT_COMPLETE, second.reason
        top = day_folder / "Alif_20260105_231500.mp4"
        assert top.read_bytes() == b"exact old nested bytes"
        assert not person.exists()
        assert bin_names(bin_folder) == ["Alif"]
        assert note_kinds(day_folder, "FIXED") == [
            "FIXED     Alif_20260105_231500.mp4  single-clip, 10.0 seconds"
        ]
        assert only_reads(tool.commands[commands_before:])

    def test_a_later_batch_is_not_disposed_from_an_earlier_wrong_case_result(
        self, tmp_path, tool, bin_folder, clock
    ):
        day_folder = tmp_path / "Clips-20261210"
        day_folder.mkdir()
        old = put_day_file(
            day_folder,
            tool,
            "Adam_20261210_001010.mp4",
            frames=300,
            seconds=10.0,
            content=b"old uppercase bytes",
        )
        person = day_folder / "adam"
        person.mkdir()
        first_clip = write_clip(
            person,
            "adam_20261210_180543.mp4",
            tool,
            frames=300,
            seconds=10.0,
        )
        write_note(
            day_folder,
            "FIXED     Adam_20261210_001010.mp4  single-clip, 10.0 seconds",
        )

        first = make_engine(day_folder, tool, bin_folder, clock).run()
        assert first.exit_code == EXIT_COMPLETE, first.reason
        final = day_folder / "adam_20261210_180543.mp4"
        final_bytes = final.read_bytes()
        bin_before = bin_names(bin_folder)

        person.mkdir()
        later = write_clip(
            person,
            "adam_20261210_190543.mp4",
            tool,
            frames=150,
            seconds=5.0,
            content=b"later lowercase bytes",
        )
        second = make_engine(day_folder, tool, bin_folder, clock).run()
        third = make_engine(day_folder, tool, bin_folder, clock).run()

        assert second.exit_code == EXIT_COMPLETE, second.reason
        assert third.exit_code == EXIT_COMPLETE, third.reason
        assert final.read_bytes() == final_bytes
        assert old.read_bytes() == b"old uppercase bytes"
        assert later.read_bytes() == b"later lowercase bytes"
        assert bin_names(bin_folder) == bin_before
        assert first_clip.name not in [p.name for p in person.iterdir()]
        assert note_kinds(day_folder, "FIXED") == [
            "FIXED     Adam_20261210_001010.mp4  single-clip, 10.0 seconds",
            "FIXED     adam_20261210_180543.mp4  single-clip, 10.0 seconds",
        ]
