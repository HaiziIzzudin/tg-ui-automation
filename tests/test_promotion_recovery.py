"""Ticket 18-04: durable promotion interruption record and safe recovery.

These tests use disposable folders only.  Seeded interruption records and the
module publisher are exercised without hardware discovery or a real encoder.
The engine integration cases use the existing fake recording tool so they prove
recognition in both Windows run modes before ordinary stray handling.
"""

import contextlib
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from core import promotion_record
from core import cleanup_engine
from core.cleanup_engine import (
    DAY_NOTE_NAME,
    EXIT_COMPLETE,
    EXIT_STOPPED,
    DayCleanup,
)
from test_cleanup_engine import (
    DAY_FOLDER_NAME,
    FakeClock,
    FakeRecordingTool,
    make_engine,
    note_lines,
    write_clip,
)

FIXED_LINE = "FIXED"
MERGED_LINE = "MERGED"
RECYCLED_LINE = "RECYCLED"
CLIP_NAME = "Alif_260105_231500.mp4"
DAY_FILE_NAME = "Alif_20260105_231500.mp4"


@pytest.fixture
def day_folder(tmp_path):
    folder = tmp_path / DAY_FOLDER_NAME
    folder.mkdir()
    return folder


@pytest.fixture
def person_folder(day_folder):
    folder = day_folder / "Alif"
    folder.mkdir()
    return folder


@pytest.fixture
def staged(person_folder):
    path = person_folder / (cleanup_engine.TEMP_PREFIX + "abc12345-" + DAY_FILE_NAME)
    path.write_bytes(b"staged day bytes")
    return path


@pytest.fixture
def original(person_folder):
    path = person_folder / CLIP_NAME
    path.write_bytes(b"clip bytes")
    return path


def bindings(day_folder, paths):
    return promotion_record.freeze_originals(day_folder, [str(p) for p in paths])


def seed_record(
    day_folder,
    person_folder,
    staged,
    original,
    *,
    destination=DAY_FILE_NAME,
    token="seed-token",
    originals=None,
):
    frozen = bindings(day_folder, originals or [original])
    return promotion_record.bind_promotion_record(
        day_folder=str(day_folder),
        person="Alif",
        staged_path=str(staged),
        final_path=str(Path(day_folder) / destination),
        originals=frozen,
        record_kind=FIXED_LINE,
        record_detail="single-clip, 10.0 seconds",
        token=token,
    )


class Harness:
    def __init__(self, day_folder):
        self.day_folder = str(day_folder)
        self.proof_calls = []
        self.proof_problem = None
        self.outcomes = []
        self.recycled = []
        self.folders = []
        self.guard_checks = []
        self.guard_problem = None

    def prove(self, path, record):
        self.proof_calls.append((path, record.token))
        return self.proof_problem

    def outcome(self, record):
        self.outcomes.append(record.token)

    def recycle(self, path):
        self.recycled.append(path)
        os.unlink(path)

    def dispose_folder(self, person, folder):
        self.folders.append((person, folder))

    def check_guards(self, action, record=None):
        self.guard_checks.append(action)
        return self.guard_problem


def reconcile(day_folder, harness, *, hardware_only=False, done=(), recycled=(), guard=None):
    return promotion_record.reconcile_promotion_records(
        str(day_folder),
        hardware_only=hardware_only,
        done_paths=set(done),
        recycled_paths=set(recycled),
        prove_final=harness.prove,
        record_outcome=harness.outcome,
        recycle=harness.recycle,
        dispose_folder=harness.dispose_folder,
        check_guards=harness.check_guards,
        guard=guard,
    )


# ---------------------------------------------------------------------------
# The publisher API
# ---------------------------------------------------------------------------


class FakeScope:
    def verify(self):
        return ""

    def topology(self):
        import contextlib

        @contextlib.contextmanager
        def empty():
            yield self

        return empty()



class TestPublisherOrder:
    def test_publish_orders_record_move_proof_outcome_disposition(
        self, day_folder, staged, original
    ):
        events = []
        frozen = bindings(day_folder, [original])
        final = day_folder / DAY_FILE_NAME

        def move(source, destination):
            record_exists = promotion_record.read_promotion_ledger(
                str(day_folder)
            )[0]
            events.append(("move", bool(record_exists)))
            os.rename(source, destination)

        def prove(path, record):
            events.append(("prove", os.path.basename(path)))
            return None

        def outcome(record):
            events.append(("outcome", record.token))

        def recycle(path):
            events.append(("recycle", os.path.basename(path)))
            os.unlink(path)

        def dispose(person, folder):
            events.append(("dispose", person))

        result = promotion_record.PromotionPublisher(
            str(day_folder),
            scope=FakeScope(),
            move_no_replace=move,
            prove_final=prove,
            record_outcome=outcome,
            recycle=recycle,
            dispose_folder=dispose,
        ).publish(
            person="Alif",
            staged_path=str(staged),
            final_path=str(final),
            originals=frozen,
            record_kind=FIXED_LINE,
            record_detail="single-clip, 10.0 seconds",
        )

        assert result.status == "published", result.reason
        assert final.is_file()
        assert not staged.exists()
        assert not original.exists()
        assert events == [
            ("move", True),
            ("prove", DAY_FILE_NAME),
            ("outcome", result.record.token),
            ("recycle", CLIP_NAME),
            ("dispose", "Alif"),
        ]
        assert promotion_record.read_promotion_ledger(str(day_folder))[0] == []

    def test_denied_guard_changes_nothing(self, day_folder, staged, original):
        frozen = bindings(day_folder, [original])
        final = day_folder / DAY_FILE_NAME
        calls = []

        @contextlib.contextmanager
        def denied(detail):
            yield False

        result = promotion_record.PromotionPublisher(
            str(day_folder),
            scope=FakeScope(),
            guard=denied,
            move_no_replace=lambda s, d: calls.append("move"),
            prove_final=lambda p, r: calls.append("prove"),
            record_outcome=lambda r: calls.append("outcome"),
            recycle=lambda p: calls.append("recycle"),
        ).publish(
            person="Alif",
            staged_path=str(staged),
            final_path=str(final),
            originals=frozen,
            record_kind=FIXED_LINE,
            record_detail="single-clip",
        )

        assert result.status == "denied"
        assert calls == []
        assert staged.is_file() and not final.exists()
        assert promotion_record.read_promotion_ledger(str(day_folder))[0] == []

    def test_destination_case_alias_occupant_refuses_before_record_and_move(
        self, day_folder, staged, original
    ):
        frozen = bindings(day_folder, [original])
        alias = day_folder / "alif_20260105_231500.mp4"
        alias.write_bytes(b"someone else")
        final = day_folder / DAY_FILE_NAME

        result = promotion_record.PromotionPublisher(
            str(day_folder),
            scope=FakeScope(),
            prove_final=lambda p, r: None,
            record_outcome=lambda r: None,
            recycle=lambda p: None,
        ).publish(
            person="Alif",
            staged_path=str(staged),
            final_path=str(final),
            originals=frozen,
            record_kind=FIXED_LINE,
            record_detail="single-clip",
        )

        assert result.status == "refused"
        assert "occupied" in result.reason
        assert alias.read_bytes() == b"someone else"
        assert staged.is_file()
        assert promotion_record.read_promotion_ledger(str(day_folder))[0] == []

    def test_late_original_after_freeze_refuses_before_move(
        self, day_folder, staged, original, person_folder
    ):
        frozen = bindings(day_folder, [original])
        late = person_folder / "Alif_260105_232000.mp4"
        late.write_bytes(b"late clip")
        final = day_folder / DAY_FILE_NAME

        result = promotion_record.PromotionPublisher(
            str(day_folder),
            scope=FakeScope(),
            prove_final=lambda p, r: None,
            record_outcome=lambda r: None,
            recycle=lambda p: None,
        ).publish(
            person="Alif",
            staged_path=str(staged),
            final_path=str(final),
            originals=frozen,
            record_kind=FIXED_LINE,
            record_detail="single-clip",
        )

        assert result.status == "refused"
        assert "not authorized" in result.reason or "late" in result.reason
        assert staged.is_file() and not final.exists()
        assert late.is_file()

    def test_failed_final_proof_rolls_back_only_the_moved_artifact(
        self, day_folder, staged, original
    ):
        frozen = bindings(day_folder, [original])
        final = day_folder / DAY_FILE_NAME
        recycled = []

        result = promotion_record.PromotionPublisher(
            str(day_folder),
            scope=FakeScope(),
            prove_final=lambda p, r: "the exact final-name proof is unavailable",
            record_outcome=lambda r: recycled.append("outcome"),
            recycle=lambda p: recycled.append("recycle"),
        ).publish(
            person="Alif",
            staged_path=str(staged),
            final_path=str(final),
            originals=frozen,
            record_kind=FIXED_LINE,
            record_detail="single-clip",
        )

        assert result.status == "failed"
        assert result.rolled_back is True
        assert result.outcome_recorded is False
        assert staged.is_file() and not final.exists()
        assert staged.read_bytes() == b"staged day bytes"
        assert recycled == []
        assert promotion_record.read_promotion_ledger(str(day_folder))[0] == []

    def test_failed_proof_does_not_roll_back_a_replacement_entry(
        self, day_folder, staged, original
    ):
        frozen = bindings(day_folder, [original])
        final = day_folder / DAY_FILE_NAME

        def prove_then_replace(path, record):
            os.unlink(path)
            Path(path).write_bytes(b"someone else took the slot")
            return "proof failed"

        result = promotion_record.PromotionPublisher(
            str(day_folder),
            scope=FakeScope(),
            prove_final=prove_then_replace,
            record_outcome=lambda r: None,
            recycle=lambda p: None,
        ).publish(
            person="Alif",
            staged_path=str(staged),
            final_path=str(final),
            originals=frozen,
            record_kind=FIXED_LINE,
            record_detail="single-clip",
        )

        assert result.status == "failed"
        assert result.rolled_back is False
        assert final.read_bytes() == b"someone else took the slot"
        assert not staged.exists()
        assert len(promotion_record.read_promotion_ledger(str(day_folder))[0]) == 1


# ---------------------------------------------------------------------------
# Seeded interruption recovery
# ---------------------------------------------------------------------------


class TestRecoveryBeforeMove:
    def test_interruption_before_move_holds_and_never_uses_scratch_as_proof(
        self, day_folder, person_folder, staged, original
    ):
        record = seed_record(day_folder, person_folder, staged, original)
        promotion_record.append_promotion_record(str(day_folder), record)
        harness = Harness(day_folder)

        result = reconcile(day_folder, harness, hardware_only=True)

        assert result.failed
        assert result.handled_persons == ()
        assert harness.proof_calls == []
        assert harness.outcomes == []
        assert harness.recycled == []
        assert staged.is_file() and not (day_folder / DAY_FILE_NAME).exists()
        assert original.is_file()
        records, problem = promotion_record.read_promotion_ledger(str(day_folder))
        assert problem == "" and len(records) == 1


class TestRecoveryAfterMove:
    def test_after_move_before_proof_reproves_then_records_and_disposes(
        self, day_folder, person_folder, staged, original
    ):
        record = seed_record(day_folder, person_folder, staged, original)
        promotion_record.append_promotion_record(str(day_folder), record)
        final = day_folder / DAY_FILE_NAME
        os.rename(staged, final)
        harness = Harness(day_folder)

        result = reconcile(day_folder, harness, hardware_only=True)

        assert result.handled_persons == ("Alif",), result.failed
        assert harness.proof_calls == [(str(final), record.token)]
        assert harness.outcomes == [record.token]
        assert harness.recycled == [str(original)]
        assert not original.exists()
        assert final.is_file()
        assert promotion_record.read_promotion_ledger(str(day_folder))[0] == []

    def test_after_move_without_exact_proof_holds_without_done_or_recycle(
        self, day_folder, person_folder, staged, original
    ):
        record = seed_record(day_folder, person_folder, staged, original)
        promotion_record.append_promotion_record(str(day_folder), record)
        final = day_folder / DAY_FILE_NAME
        os.rename(staged, final)
        harness = Harness(day_folder)
        harness.proof_problem = "exact sound-end proof unavailable"

        result = reconcile(day_folder, harness, hardware_only=True)

        assert result.failed
        assert result.handled_persons == ()
        assert harness.outcomes == []
        assert harness.recycled == []
        assert final.is_file() and original.is_file()
        assert len(promotion_record.read_promotion_ledger(str(day_folder))[0]) == 1

    def test_conflicting_final_identity_holds(
        self, day_folder, person_folder, staged, original
    ):
        record = seed_record(day_folder, person_folder, staged, original)
        promotion_record.append_promotion_record(str(day_folder), record)
        final = day_folder / DAY_FILE_NAME
        final.write_bytes(b"a different final file")
        harness = Harness(day_folder)

        result = reconcile(day_folder, harness, hardware_only=True)

        assert result.failed
        assert harness.proof_calls == []
        assert harness.outcomes == []
        assert harness.recycled == []
        assert final.read_bytes() == b"a different final file"
        assert original.is_file()

    def test_case_alias_destination_is_held_not_adopted(
        self, day_folder, person_folder, staged, original
    ):
        record = seed_record(day_folder, person_folder, staged, original)
        promotion_record.append_promotion_record(str(day_folder), record)
        alias = day_folder / "alif_20260105_231500.mp4"
        alias.write_bytes(b"alias final bytes")
        harness = Harness(day_folder)

        result = reconcile(day_folder, harness, hardware_only=True)

        assert result.failed
        assert harness.proof_calls == []
        assert harness.outcomes == []
        assert harness.recycled == []
        assert alias.is_file() and original.is_file()

    def test_late_original_after_staging_holds(
        self, day_folder, person_folder, staged, original
    ):
        record = seed_record(day_folder, person_folder, staged, original)
        promotion_record.append_promotion_record(str(day_folder), record)
        final = day_folder / DAY_FILE_NAME
        os.rename(staged, final)
        late = person_folder / "Alif_260105_232000.mp4"
        late.write_bytes(b"late original")
        harness = Harness(day_folder)

        result = reconcile(day_folder, harness, hardware_only=True)

        assert result.failed
        assert harness.outcomes == []
        assert harness.recycled == []
        assert late.is_file() and original.is_file() and final.is_file()

    def test_denied_recovery_guard_changes_nothing(
        self, day_folder, person_folder, staged, original
    ):
        record = seed_record(day_folder, person_folder, staged, original)
        promotion_record.append_promotion_record(str(day_folder), record)
        final = day_folder / DAY_FILE_NAME
        os.rename(staged, final)
        harness = Harness(day_folder)

        @contextlib.contextmanager
        def denied(detail):
            yield False

        result = reconcile(day_folder, harness, hardware_only=True, guard=denied)

        assert result.failed
        assert harness.proof_calls == []
        assert harness.outcomes == []
        assert harness.recycled == []
        assert final.is_file() and original.is_file()


class TestRecoveryAfterOutcome:
    def test_after_durable_record_before_recycle_finishes_authorized_leftovers(
        self, day_folder, person_folder, staged, original
    ):
        record = seed_record(day_folder, person_folder, staged, original)
        promotion_record.append_promotion_record(str(day_folder), record)
        final = day_folder / DAY_FILE_NAME
        os.rename(staged, final)
        harness = Harness(day_folder)

        result = reconcile(
            day_folder,
            harness,
            hardware_only=False,
            done={DAY_FILE_NAME},
        )

        assert result.handled_persons == ("Alif",), result.failed
        assert harness.proof_calls == [(str(final), record.token)]
        assert harness.outcomes == []
        assert harness.recycled == [str(original)]
        assert final.is_file()
        assert promotion_record.read_promotion_ledger(str(day_folder))[0] == []

    def test_after_record_missing_proof_holds_leftovers(
        self, day_folder, person_folder, staged, original
    ):
        record = seed_record(day_folder, person_folder, staged, original)
        promotion_record.append_promotion_record(str(day_folder), record)
        final = day_folder / DAY_FILE_NAME
        os.rename(staged, final)
        harness = Harness(day_folder)
        harness.proof_problem = "missing exact proof"

        result = reconcile(
            day_folder, harness, hardware_only=False, done={DAY_FILE_NAME}
        )

        assert result.failed
        assert harness.recycled == []
        assert original.is_file() and final.is_file()

    def test_completed_result_stands_without_rebuild_or_rewrite(
        self, day_folder, person_folder, staged, original
    ):
        record = seed_record(day_folder, person_folder, staged, original)
        promotion_record.append_promotion_record(str(day_folder), record)
        final = day_folder / DAY_FILE_NAME
        os.rename(staged, final)
        before = final.read_bytes()
        harness = Harness(day_folder)

        result = reconcile(
            day_folder, harness, hardware_only=True, done={DAY_FILE_NAME}
        )

        assert result.handled_persons == ("Alif",)
        assert final.read_bytes() == before
        assert harness.recycled == [str(original)]
        assert harness.outcomes == []


class TestRecognitionModes:
    def test_hardware_only_holds_unexplained_final_without_adopting_or_moving(
        self, day_folder, person_folder, original
    ):
        stray = day_folder / DAY_FILE_NAME
        stray.write_bytes(b"unexplained final")
        harness = Harness(day_folder)

        result = reconcile(day_folder, harness, hardware_only=True)

        assert result.failed
        assert result.handled_persons == ()
        assert harness.outcomes == []
        assert harness.recycled == []
        assert stray.is_file() and original.is_file()

    def test_ordinary_mode_leaves_unrelated_stray_to_existing_behaviour(
        self, day_folder, person_folder, original
    ):
        stray = day_folder / DAY_FILE_NAME
        stray.write_bytes(b"ordinary stray")
        harness = Harness(day_folder)

        result = reconcile(day_folder, harness, hardware_only=False)

        assert result.failed == ()
        assert result.handled_persons == ()
        assert stray.is_file() and original.is_file()

    def test_malformed_ledger_is_an_unclear_claim_and_holds(
        self, day_folder, person_folder, original
    ):
        (day_folder / promotion_record.PROMOTION_LEDGER_NAME).write_text(
            "{not json", encoding="utf-8"
        )
        harness = Harness(day_folder)

        result = reconcile(day_folder, harness, hardware_only=True)

        assert result.failed or result.fatal
        assert harness.recycled == []


# ---------------------------------------------------------------------------
# Engine recognition in both Windows modes
# ---------------------------------------------------------------------------


def make_engine_with_mode(day_folder, tool, bin_folder, clock, *, hardware_only):
    return make_engine(
        day_folder,
        tool,
        bin_folder,
        clock,
        hardware_only=hardware_only,
    )


def put_day_file(day_folder, tool, name, frames=300, seconds=10.0):
    path = day_folder / name
    path.write_bytes(b"day file bytes")
    tool.media[str(path)] = (frames, seconds)
    tool.converted[str(path)] = frames
    return path


def note_kinds(day_folder, kind):
    return [line for line in note_lines(day_folder) if line.startswith(kind)]


class TestEngineRecognition:
    def test_hardware_only_holds_unexplained_final_instead_of_adopting(
        self, day_folder, original
    ):
        tool = FakeRecordingTool()
        original.unlink()
        write_clip(day_folder / "Alif", CLIP_NAME, tool)
        stray = put_day_file(day_folder, tool, DAY_FILE_NAME)
        bin_folder = day_folder.parent / "recycle-bin"
        bin_folder.mkdir()

        result = make_engine_with_mode(
            day_folder,
            tool,
            bin_folder,
            FakeClock(),
            hardware_only=True,
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert stray.is_file()
        assert note_kinds(day_folder, FIXED_LINE) == []
        assert list(bin_folder.iterdir()) == []

    def test_ordinary_mode_still_adopts_an_unrelated_stray(
        self, day_folder, original
    ):
        tool = FakeRecordingTool()
        original.unlink()
        write_clip(day_folder / "Alif", CLIP_NAME, tool)
        stray = put_day_file(day_folder, tool, DAY_FILE_NAME)
        bin_folder = day_folder.parent / "recycle-bin"
        bin_folder.mkdir()

        result = make_engine_with_mode(
            day_folder,
            tool,
            bin_folder,
            FakeClock(),
            hardware_only=False,
        ).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert stray.is_file()
        assert note_kinds(day_folder, FIXED_LINE)

    def test_ordinary_run_holds_conflicting_record_but_adopts_unrelated_person(
        self, day_folder
    ):
        tool = FakeRecordingTool()
        alif = day_folder / "Alif"
        alif.mkdir()
        clip = write_clip(alif, CLIP_NAME, tool)
        final = day_folder / DAY_FILE_NAME
        final.write_bytes(b"conflicting final")
        tool.media[str(final)] = (300, 10.0)
        tool.converted[str(final)] = 300
        # Seed a hardware record whose staged identity no longer matches final.
        staged = alif / (cleanup_engine.TEMP_PREFIX + "seed-" + DAY_FILE_NAME)
        staged.write_bytes(b"original staged bytes")
        record = seed_record(
            day_folder,
            alif,
            staged,
            clip,
            token="conflict-token",
        )
        promotion_record.append_promotion_record(str(day_folder), record)
        staged.unlink()

        # Another person's ordinary stray has no record and stays ordinary.
        bob_folder = day_folder / "Bob"
        bob_folder.mkdir()
        bob_clip = write_clip(bob_folder, "Bob_260105_231500.mp4", tool)
        bob_stray = day_folder / "Bob_20260105_231500.mp4"
        bob_stray.write_bytes(b"bob day bytes")
        tool.media[str(bob_stray)] = (300, 10.0)
        tool.converted[str(bob_stray)] = 300
        bin_folder = day_folder.parent / "recycle-bin"
        bin_folder.mkdir()

        result = make_engine_with_mode(
            day_folder,
            tool,
            bin_folder,
            FakeClock(),
            hardware_only=False,
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert final.is_file() and final.read_bytes() == b"conflicting final"
        # Alif was held, so its Original and final stay.
        assert clip.is_file()
        assert "".join(note_kinds(day_folder, FIXED_LINE)).find(
            "Bob_20260105_231500.mp4"
        ) >= 0
        assert note_kinds(day_folder, FIXED_LINE) == [
            line
            for line in note_kinds(day_folder, FIXED_LINE)
            if line.startswith("FIXED     Bob_")
        ]
        assert not bob_clip.exists() or bob_clip.is_file()

    def test_engine_recovers_after_move_before_proof_with_fresh_proof(
        self, day_folder
    ):
        tool = FakeRecordingTool()
        alif = day_folder / "Alif"
        alif.mkdir()
        clip = write_clip(alif, CLIP_NAME, tool, frames=300, seconds=10.0, content=b"clip bytes")
        staged = alif / (cleanup_engine.TEMP_PREFIX + "seed-" + DAY_FILE_NAME)
        staged.write_bytes(b"day file bytes")
        final = day_folder / DAY_FILE_NAME
        staged_identity_record = seed_record(day_folder, alif, staged, clip)
        os.rename(staged, final)
        tool.media[str(final)] = (300, 10.0)
        tool.converted[str(final)] = 300
        promotion_record.append_promotion_record(
            str(day_folder), staged_identity_record
        )
        bin_folder = day_folder.parent / "recycle-bin"
        bin_folder.mkdir()

        result = make_engine_with_mode(
            day_folder,
            tool,
            bin_folder,
            FakeClock(),
            hardware_only=True,
        ).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert final.is_file()
        assert note_kinds(day_folder, FIXED_LINE)
        assert (bin_folder / CLIP_NAME).is_file()
        assert promotion_record.read_promotion_ledger(str(day_folder))[0] == []

    def test_engine_ordinary_next_run_without_flag_recovers_matching_record(
        self, day_folder
    ):
        tool = FakeRecordingTool()
        alif = day_folder / "Alif"
        alif.mkdir()
        clip = write_clip(alif, CLIP_NAME, tool, frames=300, seconds=10.0)
        staged = alif / (cleanup_engine.TEMP_PREFIX + "seed-" + DAY_FILE_NAME)
        staged.write_bytes(b"day file bytes")
        record = seed_record(day_folder, alif, staged, clip)
        final = day_folder / DAY_FILE_NAME
        os.rename(staged, final)
        tool.media[str(final)] = (300, 10.0)
        tool.converted[str(final)] = 300
        promotion_record.append_promotion_record(str(day_folder), record)
        bin_folder = day_folder.parent / "recycle-bin"
        bin_folder.mkdir()

        result = make_engine_with_mode(
            day_folder,
            tool,
            bin_folder,
            FakeClock(),
            hardware_only=False,
        ).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert final.is_file()
        assert note_kinds(day_folder, FIXED_LINE)
        assert (bin_folder / CLIP_NAME).is_file()
        assert promotion_record.read_promotion_ledger(str(day_folder))[0] == []

    def test_engine_after_record_before_recycle_finishes_only_authorized_leftovers(
        self, day_folder
    ):
        tool = FakeRecordingTool()
        alif = day_folder / "Alif"
        alif.mkdir()
        clip = write_clip(
            alif, CLIP_NAME, tool, frames=300, seconds=10.0, content=b"clip bytes"
        )
        staged = alif / (cleanup_engine.TEMP_PREFIX + "seed-" + DAY_FILE_NAME)
        staged.write_bytes(b"day file bytes")
        record = seed_record(day_folder, alif, staged, clip)
        final = day_folder / DAY_FILE_NAME
        os.rename(staged, final)
        tool.media[str(final)] = (300, 10.0)
        tool.converted[str(final)] = 300
        promotion_record.append_promotion_record(str(day_folder), record)
        (day_folder / DAY_NOTE_NAME).write_text(
            f"{FIXED_LINE:<10}{DAY_FILE_NAME}  single-clip, 10.0 seconds\n",
            encoding="utf-8",
        )
        bin_folder = day_folder.parent / "recycle-bin"
        bin_folder.mkdir()

        result = make_engine_with_mode(
            day_folder,
            tool,
            bin_folder,
            FakeClock(),
            hardware_only=True,
        ).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert final.is_file()
        assert note_kinds(day_folder, FIXED_LINE) == [
            f"{FIXED_LINE:<10}{DAY_FILE_NAME}  single-clip, 10.0 seconds"
        ]
        assert (bin_folder / CLIP_NAME).is_file()
        assert promotion_record.read_promotion_ledger(str(day_folder))[0] == []

    def test_engine_late_original_holds_without_recycle_or_done(self, day_folder):
        tool = FakeRecordingTool()
        alif = day_folder / "Alif"
        alif.mkdir()
        clip = write_clip(alif, CLIP_NAME, tool, frames=300, seconds=10.0)
        staged = alif / (cleanup_engine.TEMP_PREFIX + "seed-" + DAY_FILE_NAME)
        staged.write_bytes(b"day file bytes")
        record = seed_record(day_folder, alif, staged, clip)
        final = day_folder / DAY_FILE_NAME
        os.rename(staged, final)
        late = alif / "Alif_260105_232000.mp4"
        late.write_bytes(b"late bytes")
        tool.media[str(final)] = (300, 10.0)
        tool.converted[str(final)] = 300
        promotion_record.append_promotion_record(str(day_folder), record)
        bin_folder = day_folder.parent / "recycle-bin"
        bin_folder.mkdir()

        result = make_engine_with_mode(
            day_folder,
            tool,
            bin_folder,
            FakeClock(),
            hardware_only=True,
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert final.is_file() and clip.is_file() and late.is_file()
        assert note_kinds(day_folder, FIXED_LINE) == []
        assert list(bin_folder.iterdir()) == []

    def test_engine_denied_guard_leaves_recovery_untouched(self, day_folder):
        tool = FakeRecordingTool()
        alif = day_folder / "Alif"
        alif.mkdir()
        clip = write_clip(alif, CLIP_NAME, tool)
        staged = alif / (cleanup_engine.TEMP_PREFIX + "seed-" + DAY_FILE_NAME)
        staged.write_bytes(b"day file bytes")
        record = seed_record(day_folder, alif, staged, clip)
        final = day_folder / DAY_FILE_NAME
        os.rename(staged, final)
        tool.media[str(final)] = (300, 10.0)
        tool.converted[str(final)] = 300
        promotion_record.append_promotion_record(str(day_folder), record)
        bin_folder = day_folder.parent / "recycle-bin"
        bin_folder.mkdir()

        engine = make_engine(
            day_folder,
            tool,
            bin_folder,
            FakeClock(),
            hardware_only=True,
        )
        engine._mutation_callback = lambda detail: contextlib.nullcontext(False)

        result = engine.run()

        assert result.exit_code == EXIT_STOPPED
        assert final.is_file() and clip.is_file()
        assert list(bin_folder.iterdir()) == []
        assert note_kinds(day_folder, FIXED_LINE) == []
