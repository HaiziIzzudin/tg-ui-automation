"""Ticket 19-04: guarded durable promotion records and exact recovery.

All fixtures are disposable temp folders.  Recovery tests prove that a
versioned record carries immutable proof facts and scopes, that recovery holds
the same recording exclusion, and that restarts never derive proof from the
remaining Originals, a stale worker, an adapter or a new encode.
"""

import contextlib
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from core import cleanup_checks, cleanup_engine, promotion_record, recording_exclusion
from core import clip_normalizer
from core.cleanup_engine import DAY_NOTE_NAME, EXIT_COMPLETE, EXIT_STOPPED
from test_cleanup_engine import (
    DAY_FOLDER_NAME,
    FakeClock,
    FakeRecordingTool,
    make_engine,
    note_lines,
    write_clip,
)

DAY_FILE_NAME = "Alif_20260105_231500.mp4"
CLIP_ONE = "Alif_260105_231500.mp4"
CLIP_TWO = "Alif_260105_232000.mp4"


@pytest.fixture(autouse=True)
def isolated_control_store(tmp_path_factory, tmp_path, monkeypatch):
    store = tmp_path_factory.mktemp("recording-control-store")
    monkeypatch.setenv(
        recording_exclusion.CONTROL_STORE_ENV,
        str(store),
    )
    monkeypatch.setattr(
        recording_exclusion, "_share_exposure_problem", lambda _path: ""
    )
    if tmp_path.is_dir():
        recording_exclusion.enroll_recording_root(str(tmp_path))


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
    path = person_folder / CLIP_ONE
    path.write_bytes(b"clip bytes")
    return path


def proof_payload(
    *,
    route="FIXED",
    pieces=(300,),
    partition=None,
    exact_required=False,
    exact_route="",
    day_box=None,
    accounting=None,
    admitted=None,
    clips=("Alif/Alif_260105_231500.mp4",),
):
    pieces = list(pieces)
    if partition is None:
        partition = [[index] for index in range(len(pieces))]
    accounting = accounting or {
        "recorded_seconds": 0.0,
        "kept_seconds": 0.0,
        "missing_seconds": 0.0,
        "dead_tail_seconds": 0.0,
        "sound_only_seconds": 0.0,
        "source_time_problem": "",
        "rounding_slack_seconds": "0",
    }
    if admitted is None:
        admitted = {
            "native_count": pieces[0] if pieces else None,
            "converted_count": pieces[0] if pieces else None,
            "converted_count_proved": True,
            "coverage_seconds": 10.0,
        }
    return {
        "rule_version": promotion_record.PROOF_RULE_VERSION,
        "route": route,
        "clip_order": list(clips),
        "unit_order": [
            {
                "index": index,
                "original": clips[min(index, len(clips) - 1)],
                "kind": "clip",
                "pictures": pictures,
                "native_pictures": pictures,
                "timing_seconds": pictures / 30.0,
                "sound": "kept",
            }
            for index, pictures in enumerate(pieces)
        ],
        "pieces": [
            {"pictures": pictures, "passed": True} for pictures in pieces
        ],
        "observed_sources": [
            {
                "relative_path": clips[min(index, len(clips) - 1)],
                "pictures": pictures,
                "native_pictures": pictures,
                "timing_seconds": pictures / 30.0,
                "sound": "kept",
            }
            for index, pictures in enumerate(pieces)
        ],
        "admitted_coverage": admitted,
        "picture_timing": {"day_box": day_box},
        "sound_end_facts": {"silenced": []},
        "exact_checks": {"required": exact_required, "route": exact_route},
        "day_box": day_box,
        "join_partition": partition,
        "groups_joined": len(partition),
        "accounting": accounting,
    }


def bind_guarded(
    day_folder,
    person_folder,
    staged,
    final_path,
    originals,
    *,
    proof=None,
    person="Alif",
    token="guarded-token",
    **kwargs,
):
    frozen = promotion_record.freeze_originals(
        str(day_folder), [str(path) for path in originals]
    )
    return promotion_record.bind_promotion_record(
        day_folder=str(day_folder),
        person=person,
        staged_path=str(staged),
        final_path=str(final_path),
        originals=frozen,
        record_kind=(proof or {}).get("route", "FIXED"),
        record_detail="single-clip, 10.0 seconds",
        token=token,
        group_name=person,
        source_folders=[str(person_folder)],
        closeout_folders=[str(person_folder)],
        proof=proof or proof_payload(),
        **kwargs,
    )


class FakeScope:
    def __init__(self, events=None, verify_problem=""):
        self.events = events if events is not None else []
        self.verify_problem = verify_problem

    def verify(self):
        self.events.append("verify")
        return self.verify_problem

    @contextlib.contextmanager
    def topology(self):
        self.events.append("topology")
        yield self

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def release(self):
        self.events.append("release")


class Harness:
    def __init__(self, day_folder):
        self.day_folder = str(day_folder)
        self.proof_calls = []
        self.proof_problem = None
        self.outcomes = []
        self.outcome_problem = None
        self.recycled = []
        self.recycle_problem = None
        self.folders = []
        self.guard_checks = []
        self.guard_problem = None
        self.prior_retired = []
        self.scopes_acquired = 0

    def prove(self, path, record):
        self.proof_calls.append((path, record.token))
        return self.proof_problem

    def outcome(self, record):
        if self.outcome_problem:
            raise RuntimeError(self.outcome_problem)
        self.outcomes.append(record.token)

    def recycle(self, path):
        if self.recycle_problem:
            raise OSError(self.recycle_problem)
        self.recycled.append(path)
        os.unlink(path)

    def dispose_folder(self, person, folder):
        self.folders.append((person, folder))

    def check_guards(self, action, record=None):
        self.guard_checks.append(action)
        return self.guard_problem

    def retire(self, record):
        self.prior_retired.append(record.token)

    def acquire(self, record):
        self.scopes_acquired += 1
        return FakeScope()


def reconcile(day_folder, harness, **kwargs):
    return promotion_record.reconcile_promotion_records(
        str(day_folder),
        hardware_only=kwargs.pop("hardware_only", False),
        done_paths=set(kwargs.pop("done", ())),
        recycled_paths=set(kwargs.pop("recycled", ())),
        prove_final=kwargs.pop("prove_final", harness.prove),
        record_outcome=kwargs.pop("record_outcome", harness.outcome),
        recycle=kwargs.pop("recycle", harness.recycle),
        dispose_folder=harness.dispose_folder,
        check_guards=kwargs.pop("check_guards", harness.check_guards),
        acquire_scope=kwargs.pop("acquire_scope", harness.acquire),
        retire_prior_note=harness.retire,
        **kwargs,
    )


def test_versioned_record_binds_scopes_roles_and_proof_and_roundtrips(
    day_folder, person_folder, staged, original
):
    prior = day_folder / DAY_FILE_NAME.replace("Alif_2026", "Alif_2026")
    prior.write_bytes(b"prior recorded result")
    prior_binding = promotion_record.freeze_originals(
        str(day_folder), [str(prior)]
    )[0]
    record = bind_guarded(
        day_folder,
        person_folder,
        staged,
        day_folder / DAY_FILE_NAME,
        [original],
        proof=proof_payload(day_box=[1280, 720], exact_required=True, exact_route="joined"),
        merge_roles={
            "prior_result": prior_binding.to_dict(),
            "prior_note": {
                "kind": "FIXED",
                "path": DAY_FILE_NAME,
                "detail": "earlier result",
            },
        },
    )

    assert record.record_version == promotion_record.PROMOTION_RECORD_VERSION == 2
    assert record.group_name == "Alif"
    assert record.source_folders and record.source_folders[0].relative_path == "Alif"
    assert record.closeout_folders
    assert record.proof is not None
    assert record.proof.rule_version == promotion_record.PROOF_RULE_VERSION
    assert record.proof.day_box == (1280, 720)
    assert record.proof.exact_checks == {"required": True, "route": "joined"}
    assert record.note_outcome["destination"] == DAY_FILE_NAME
    assert record.note_outcome["kind"] == "FIXED"
    assert record.merge_roles["prior_result"]["relative_path"] == DAY_FILE_NAME
    assert record.merge_roles["prior_note"]["kind"] == "FIXED"
    assert record.staged_relative in record.proof_artifacts
    assert record.final_identity == record.staged_identity

    promotion_record.append_promotion_record(str(day_folder), record)
    raw = json.loads(
        (day_folder / promotion_record.PROMOTION_LEDGER_NAME).read_text(
            encoding="utf-8"
        )
    )
    assert raw["version"] == 2
    assert raw["records"][0]["record_version"] == 2
    loaded, problem = promotion_record.read_promotion_ledger(str(day_folder))
    assert problem == ""
    assert loaded == [record]

    # A guarded record without immutable proof or folder scopes is refused.
    frozen = promotion_record.freeze_originals(str(day_folder), [str(original)])
    with pytest.raises(promotion_record.PromotionRecordError):
        promotion_record.bind_promotion_record(
            day_folder=str(day_folder),
            person="Alif",
            staged_path=str(staged),
            final_path=str(day_folder / DAY_FILE_NAME),
            originals=frozen,
            record_kind="FIXED",
            record_detail="single-clip",
            group_name="Alif",
        )


def test_legacy_ledger_version_one_still_reads(day_folder, staged, original):
    frozen = promotion_record.freeze_originals(str(day_folder), [str(original)])
    legacy = promotion_record.PromotionRecord(
        token="legacy",
        person="Alif",
        staged_relative=promotion_record._relative_to_day_folder(
            str(day_folder), str(staged)
        ),
        destination=DAY_FILE_NAME,
        staged_identity=promotion_record.file_content_identity(str(staged)),
        originals=frozen,
        record_kind="FIXED",
        record_detail="single-clip",
        day_folder_device=int(os.stat(day_folder).st_dev),
        day_folder_inode=int(os.stat(day_folder).st_ino),
    )
    (day_folder / promotion_record.PROMOTION_LEDGER_NAME).write_text(
        json.dumps({"version": 1, "records": [legacy.to_dict()]}),
        encoding="utf-8",
    )
    records, problem = promotion_record.read_promotion_ledger(str(day_folder))
    assert problem == ""
    assert records is not None and len(records) == 1
    assert records[0].record_version == 1
    assert records[0].proof is None


def test_publisher_writes_v2_and_holds_scope_topology_through_publication(
    day_folder, person_folder, staged, original
):
    events = []
    frozen = promotion_record.freeze_originals(str(day_folder), [str(original)])
    final = day_folder / DAY_FILE_NAME
    scope = FakeScope(events)
    proof = proof_payload()

    def move(source, destination):
        events.append("move")
        os.rename(source, destination)

    def prove(path, record):
        events.append("prove")
        assert record.record_version == 2
        assert record.proof is not None
        return None

    def outcome(record):
        events.append("outcome")

    def recycle(path):
        events.append("recycle")
        os.unlink(path)

    result = promotion_record.PromotionPublisher(
        str(day_folder),
        scope=scope,
        move_no_replace=move,
        prove_final=prove,
        record_outcome=outcome,
        recycle=recycle,
    ).publish(
        person="Alif",
        staged_path=str(staged),
        final_path=str(final),
        originals=frozen,
        record_kind="FIXED",
        record_detail="single-clip, 10.0 seconds",
        group_name="Alif",
        source_folders=[str(person_folder)],
        closeout_folders=[str(person_folder)],
        proof=proof,
    )

    assert result.status == "published", result.reason
    assert not result.disposal_pending
    assert final.is_file() and not staged.exists() and not original.exists()
    assert promotion_record.read_promotion_ledger(str(day_folder))[0] == []
    assert "verify" in events
    assert "topology" in events
    assert events.index("verify") < events.index("move") < events.index("prove")
    assert events.index("prove") < events.index("outcome") < events.index("recycle")


def test_publisher_failed_rollback_keeps_final_record_and_originals_when_scope_uncertain(
    day_folder, person_folder, staged, original
):
    frozen = promotion_record.freeze_originals(str(day_folder), [str(original)])
    final = day_folder / DAY_FILE_NAME
    scope = FakeScope()

    def outcome_fails(record):
        scope.verify_problem = "recording safety could not be verified because a lock closed"
        raise RuntimeError("durable note write failed")

    result = promotion_record.PromotionPublisher(
        str(day_folder),
        scope=scope,
        prove_final=lambda path, record: None,
        record_outcome=outcome_fails,
        recycle=lambda path: pytest.fail("must never recycle after failed rollback"),
    ).publish(
        person="Alif",
        staged_path=str(staged),
        final_path=str(final),
        originals=frozen,
        record_kind="FIXED",
        record_detail="single-clip, 10.0 seconds",
        group_name="Alif",
        source_folders=[str(person_folder)],
        closeout_folders=[str(person_folder)],
        proof=proof_payload(),
    )

    assert result.status == "failed"
    assert result.rolled_back is False
    assert result.outcome_recorded is False
    assert final.is_file() and not staged.exists()
    assert original.is_file()
    records, problem = promotion_record.read_promotion_ledger(str(day_folder))
    assert problem == "" and len(records) == 1


def test_publisher_rolls_back_owned_file_under_renewed_proof(
    day_folder, person_folder, staged, original
):
    frozen = promotion_record.freeze_originals(str(day_folder), [str(original)])
    final = day_folder / DAY_FILE_NAME
    scope = FakeScope()

    def outcome_fails(record):
        raise RuntimeError("durable note write failed")

    result = promotion_record.PromotionPublisher(
        str(day_folder),
        scope=scope,
        prove_final=lambda path, record: None,
        record_outcome=outcome_fails,
        recycle=lambda path: pytest.fail("must never recycle after failure"),
    ).publish(
        person="Alif",
        staged_path=str(staged),
        final_path=str(final),
        originals=frozen,
        record_kind="FIXED",
        record_detail="single-clip, 10.0 seconds",
        group_name="Alif",
        source_folders=[str(person_folder)],
        closeout_folders=[str(person_folder)],
        proof=proof_payload(),
    )

    assert result.status == "failed"
    assert result.rolled_back is True
    assert staged.is_file() and not final.exists()
    assert original.is_file()
    assert promotion_record.read_promotion_ledger(str(day_folder))[0] == []


def test_recovery_resumes_before_move_only_for_version_two_with_bound_proof(
    day_folder, person_folder, staged, original
):
    record = bind_guarded(
        day_folder,
        person_folder,
        staged,
        day_folder / DAY_FILE_NAME,
        [original],
    )
    promotion_record.append_promotion_record(str(day_folder), record)
    harness = Harness(day_folder)

    result = reconcile(day_folder, harness)

    assert result.handled_persons == ("Alif",), result.failed
    assert (day_folder / DAY_FILE_NAME).is_file()
    assert not staged.exists()
    assert harness.outcomes == [record.token]
    assert harness.recycled == [str(original)]
    assert promotion_record.read_promotion_ledger(str(day_folder))[0] == []


def test_recovery_holds_when_scope_is_unavailable_or_active_and_reports_distinct_reasons(
    day_folder, person_folder, staged, original
):
    record = bind_guarded(
        day_folder,
        person_folder,
        staged,
        day_folder / DAY_FILE_NAME,
        [original],
    )
    promotion_record.append_promotion_record(str(day_folder), record)
    final = day_folder / DAY_FILE_NAME
    os.rename(staged, final)

    class Blocked:
        def __init__(self, error):
            self.error = error

        def __enter__(self):
            raise self.error

        def __exit__(self, *_exc):
            return False

    active = recording_exclusion.RecordingExclusionBusy("busy")
    input_busy = recording_exclusion.RecordingInputBusy("open input")

    for error, words in (
        (active, "recorder is starting or still writing"),
        (input_busy, "input Clip is still open for writing"),
        (
            recording_exclusion.RecordingExclusionUnavailable("lock store missing"),
            "recording safety could not be verified",
        ),
    ):
        harness = Harness(day_folder)
        result = reconcile(
            day_folder,
            harness,
            acquire_scope=lambda record, error=error: Blocked(error),
        )
        assert result.failed
        assert harness.proof_calls == []
        assert harness.outcomes == []
        assert harness.recycled == []
        assert final.is_file() and original.is_file()
        reason = result.failed[0][1]
        assert words in reason
        assert "claimed for recording" not in reason
        assert "reserved Clip slot" not in reason
        assert len(promotion_record.read_promotion_ledger(str(day_folder))[0]) == 1


def test_recovery_after_record_uses_bound_proof_not_remaining_originals(
    day_folder, person_folder, staged, original
):
    tool = FakeRecordingTool()
    # Two Originals contributed 150 + 150 pictures.  The first was already
    # recycled before the interruption; only the second remains on disk.
    first = original
    second = person_folder / CLIP_TWO
    second.write_bytes(b"second clip bytes")
    final = day_folder / DAY_FILE_NAME
    staged.write_bytes(b"final day bytes")
    record = bind_guarded(
        day_folder,
        person_folder,
        staged,
        final,
        [first, second],
        token="guarded-token",
        proof=proof_payload(
            pieces=(150, 150),
            clips=("Alif/" + CLIP_ONE, "Alif/" + CLIP_TWO),
            day_box=[1280, 720],
        ),
    )
    tool.media[str(second)] = (150, 5.0)
    tool.media[str(final)] = (300, 10.0)
    tool.converted[str(final)] = 300
    os.rename(staged, final)
    first.unlink()
    promotion_record.append_promotion_record(str(day_folder), record)
    note = day_folder / DAY_NOTE_NAME
    note.write_text(
        f"{'FIXED':<10}{DAY_FILE_NAME}  single-clip, 10.0 seconds\n"
        f"{'RECYCLED':<10}Alif/{CLIP_ONE}\n",
        encoding="utf-8",
    )
    engine = make_engine(day_folder, tool, day_folder.parent / "bin", FakeClock())
    bin_folder = day_folder.parent / "bin"
    bin_folder.mkdir(exist_ok=True)

    result = engine.run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert final.is_file()
    assert not second.exists()
    assert (bin_folder / CLIP_TWO).is_file()
    assert promotion_record.read_promotion_ledger(str(day_folder))[0] == []


def test_recovery_after_success_reports_pending_disposal_and_retries_only_authorized(
    day_folder, person_folder, staged, original
):
    second = person_folder / CLIP_TWO
    second.write_bytes(b"second clip bytes")
    final = day_folder / DAY_FILE_NAME
    record = bind_guarded(
        day_folder,
        person_folder,
        staged,
        final,
        [original, second],
        proof=proof_payload(
            pieces=(150, 150),
            clips=("Alif/" + CLIP_ONE, "Alif/" + CLIP_TWO),
        ),
    )
    os.rename(staged, final)
    promotion_record.append_promotion_record(str(day_folder), record)
    (day_folder / DAY_NOTE_NAME).write_text(
        f"{'FIXED':<10}{DAY_FILE_NAME}  single-clip, 10.0 seconds\n",
        encoding="utf-8",
    )
    harness = Harness(day_folder)
    harness.recycle_problem = "recycle bin stuck"
    late = person_folder / "Alif_260105_232500.mp4"

    held = reconcile(day_folder, harness, done={DAY_FILE_NAME})

    assert held.failed and not held.handled_persons
    assert held.pending_disposal
    assert "published; disposal pending" in held.failed[0][1]
    assert "published; disposal pending" in held.pending_disposal[0][1]
    assert final.is_file() and original.is_file() and second.is_file()
    assert len(promotion_record.read_promotion_ledger(str(day_folder))[0]) == 1
    assert (day_folder / DAY_NOTE_NAME).read_text(encoding="utf-8").count("FIXED") == 1

    # A late Clip must block disposal rather than being recycled or replacing
    # the proved result.
    harness.recycle_problem = None
    late.write_bytes(b"late clip")
    blocked = reconcile(day_folder, harness, done={DAY_FILE_NAME})
    assert blocked.failed
    assert harness.recycled == []
    assert late.is_file() and original.is_file() and second.is_file()
    assert final.is_file()

    # Removing the late file lets the retry settle only the exact authorized
    # Originals; the proved result and note stand unchanged.
    late.unlink()
    harness.recycled.clear()
    settled = reconcile(day_folder, harness, done={DAY_FILE_NAME})
    assert settled.handled_persons == ("Alif",), settled.failed
    assert sorted(os.path.basename(path) for path in harness.recycled) == sorted(
        [CLIP_ONE, CLIP_TWO]
    )
    assert final.is_file() and not original.exists() and not second.exists()
    assert (day_folder / DAY_NOTE_NAME).read_text(encoding="utf-8").count("FIXED") == 1
    assert promotion_record.read_promotion_ledger(str(day_folder))[0] == []


def test_engine_proof_uses_bound_partition_and_day_box_not_remaining_count(
    day_folder, staged, original, monkeypatch
):
    record = bind_guarded(
        day_folder,
        day_folder / "Alif",
        staged,
        day_folder / DAY_FILE_NAME,
        [original],
        proof=proof_payload(
            route="MERGED",
            pieces=(100, 100, 100),
            partition=[[0], [1, 2]],
            day_box=[1280, 1280],
            exact_required=True,
            exact_route="joined",
            clips=("Alif/" + CLIP_ONE,),
            accounting={
                "recorded_seconds": 10.0,
                "kept_seconds": 10.0,
                "missing_seconds": 0.0,
                "dead_tail_seconds": 0.0,
                "sound_only_seconds": 0.0,
                "source_time_problem": "",
                "rounding_slack_seconds": "0",
            },
        ),
    )
    # No Originals remain on disk: the proof must come from the durable envelope.
    original.unlink()
    captured = {}

    def fake_prove(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs

        class Proof:
            passed = True
            reason = ""

        return Proof()

    monkeypatch.setattr(cleanup_checks, "prove_day_file", fake_prove)
    engine = make_engine(day_folder, FakeRecordingTool(), day_folder.parent / "bin", FakeClock())

    problem = engine._prove_promoted_record(str(day_folder / DAY_FILE_NAME), record)

    assert problem is None
    assert captured["kwargs"]["groups_joined"] == 2
    assert captured["kwargs"]["day_box"] == clip_normalizer.PictureShape(1280, 1280)
    assert captured["kwargs"]["require_exact"] is True
    assert captured["kwargs"]["exact_route"] == "joined"
    assert [piece.pictures for piece in captured["args"][2]] == [100, 100, 100]

    # A forged envelope whose partition does not cover the sealed units in order
    # is refused before any proof call.
    bad_proof = promotion_record.ProofEnvelope(
        rule_version=promotion_record.PROOF_RULE_VERSION,
        route="MERGED",
        clip_order=record.proof.clip_order,
        unit_order=record.proof.unit_order,
        pieces=record.proof.pieces,
        observed_sources=record.proof.observed_sources,
        admitted_coverage=record.proof.admitted_coverage,
        picture_timing=record.proof.picture_timing,
        sound_end_facts=record.proof.sound_end_facts,
        exact_checks=record.proof.exact_checks,
        day_box=record.proof.day_box,
        join_partition=((1,), (0, 2)),
        groups_joined=2,
        accounting=record.proof.accounting,
    )
    bad_record = promotion_record.PromotionRecord(
        **{
            **record.__dict__,
            "proof": bad_proof,
        }
    )
    captured.clear()
    problem = engine._prove_promoted_record(
        str(day_folder / DAY_FILE_NAME), bad_record
    )
    assert problem and "join partition" in problem
    assert captured == {}


def test_essential_proof_artifact_is_ledger_owned_until_reconciliation(
    day_folder, person_folder, staged, original
):
    record = bind_guarded(
        day_folder,
        person_folder,
        staged,
        day_folder / DAY_FILE_NAME,
        [original],
        proof_artifacts=["Alif/" + cleanup_engine.TEMP_PREFIX + "extra-proof.bin"],
    )
    extra = person_folder / (cleanup_engine.TEMP_PREFIX + "extra-proof.bin")
    extra.write_bytes(b"proof bytes")
    promotion_record.append_promotion_record(str(day_folder), record)
    stale = person_folder / (cleanup_engine.TEMP_PREFIX + "stale-other.bin")
    stale.write_bytes(b"stale")
    old = 1_000_000_000
    os.utime(staged, (old, old))
    os.utime(extra, (old, old))
    os.utime(stale, (old, old))
    engine = make_engine(
        day_folder, FakeRecordingTool(), day_folder.parent / "bin", FakeClock()
    )
    engine._wall_clock = lambda: type(
        "C", (), {"timestamp": staticmethod(lambda: old + 10_000)}
    )()

    removed = engine._sweep_leftovers()

    assert removed is True
    assert staged.is_file() and extra.is_file()
    assert not stale.exists()
    owned = promotion_record.ledger_owned_paths(str(day_folder))
    assert "Alif/" + staged.name in owned
    assert "Alif/" + extra.name in owned


def test_recovery_during_marking_holds_everything_and_later_retry_completes(
    day_folder, person_folder, staged, original
):
    record = bind_guarded(
        day_folder,
        person_folder,
        staged,
        day_folder / DAY_FILE_NAME,
        [original],
    )
    os.rename(staged, day_folder / DAY_FILE_NAME)
    promotion_record.append_promotion_record(str(day_folder), record)
    final = day_folder / DAY_FILE_NAME
    harness = Harness(day_folder)
    harness.outcome_problem = "interrupted while writing the day note"

    held = reconcile(day_folder, harness)

    assert held.failed and not held.handled_persons
    assert "durable completion record could not be written" in held.failed[0][1]
    assert final.is_file() and original.is_file()
    assert harness.recycled == []
    assert len(promotion_record.read_promotion_ledger(str(day_folder))[0]) == 1

    harness.outcome_problem = None
    retry = reconcile(day_folder, harness)

    assert retry.handled_persons == ("Alif",), retry.failed
    assert final.is_file() and not original.exists()
    assert promotion_record.read_promotion_ledger(str(day_folder))[0] == []


def test_older_record_holds_when_required_scope_cannot_be_acquired(
    day_folder, person_folder, staged, original
):
    tool = FakeRecordingTool()
    original.unlink()
    original.write_bytes(b"clip bytes")
    staged.write_bytes(b"final day bytes")
    record = promotion_record.bind_promotion_record(
        day_folder=str(day_folder),
        person="Alif",
        staged_path=str(staged),
        final_path=str(day_folder / DAY_FILE_NAME),
        originals=promotion_record.freeze_originals(
            str(day_folder), [str(original)]
        ),
        record_kind="FIXED",
        record_detail="single-clip, 10.0 seconds",
        token="legacy-scope-held",
    )
    final = day_folder / DAY_FILE_NAME
    os.rename(staged, final)
    tool.media[str(final)] = (300, 10.0)
    tool.converted[str(final)] = 300
    promotion_record.append_promotion_record(str(day_folder), record)
    bin_folder = day_folder.parent / "bin"
    bin_folder.mkdir()
    monkeypatch = pytest.MonkeyPatch()

    def busy(*args, **kwargs):
        raise recording_exclusion.RecordingExclusionBusy("recorder active")

    monkeypatch.setattr(
        recording_exclusion, "acquire_finish_scope", busy
    )
    try:
        result = make_engine(
            day_folder, tool, bin_folder, FakeClock(), hardware_only=False
        ).run()
    finally:
        monkeypatch.undo()

    assert result.exit_code == EXIT_STOPPED
    assert final.is_file() and original.is_file()
    assert not (bin_folder / CLIP_ONE).exists()
    assert len(promotion_record.read_promotion_ledger(str(day_folder))[0]) == 1


def test_ordinary_run_recovers_v2_record_without_ultra_profile(
    day_folder, person_folder, staged, original
):
    tool = FakeRecordingTool()
    original.unlink()
    original.write_bytes(b"clip bytes")
    record = bind_guarded(
        day_folder,
        person_folder,
        staged,
        day_folder / DAY_FILE_NAME,
        [original],
        proof=proof_payload(pieces=(300,)),
    )
    final = day_folder / DAY_FILE_NAME
    os.rename(staged, final)
    tool.media[str(final)] = (300, 10.0)
    tool.converted[str(final)] = 300
    promotion_record.append_promotion_record(str(day_folder), record)
    bin_folder = day_folder.parent / "bin"
    bin_folder.mkdir()

    result = make_engine(
        day_folder, tool, bin_folder, FakeClock(), hardware_only=False
    ).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert final.is_file()
    assert (bin_folder / CLIP_ONE).is_file()
    assert any(line.startswith("FIXED") for line in note_lines(day_folder))
    assert promotion_record.read_promotion_ledger(str(day_folder))[0] == []
