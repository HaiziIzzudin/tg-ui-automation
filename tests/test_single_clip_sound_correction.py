"""Ticket 06: one sample-addressed single-Clip sound correction.

The pure cases build exact sample plans and replacement proofs over injected
facts. The engine cases use the shared fake recording tool and temporary
folders only. The feasibility gate at the bottom uses disposable generated
media through the real Windows entry with a substitute recycler; no real
recording or live Day Folder is touched.
"""
import os
import re
import shutil
import subprocess
import sys
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

from core import cleanup_checks
from core import cleanup_engine
from core import clip_normalizer
from core import test_seam
from core.cleanup_engine import (
    DAY_NOTE_NAME,
    EXIT_COMPLETE,
    EXIT_STOPPED,
    TEMP_PREFIX,
)
from core.clip_normalizer import PictureShape

from sound_correction_helpers import legacy_target_command as _legacy_target_command
from sound_correction_helpers import is_correction_command as _is_correction_command
from sound_correction_helpers import run_tool as _run_tool

from test_cleanup_engine import (
    DAY_FOLDER_NAME,
    FakeClock,
    FakeRecordingTool,
    make_engine,
    note_lines,
    ready_index_check,
    snapshot,
    write_clip,
)


# ---------------------------------------------------------------------------
# Pure sample planning
# ---------------------------------------------------------------------------

def _mapping(
    *,
    origin=Fraction(0),
    real_samples=96_000,
    sample_rate=48_000,
    available=True,
    problem="",
):
    return cleanup_checks.SoundSourceMapping(
        available=available,
        problem=problem,
        origin=Fraction(origin) if available else None,
        real_samples=real_samples,
        sample_rate=sample_rate,
        end=None,
    )


def _exact(
    *,
    picture_end=Fraction(10),
    sound_end=Fraction(10),
    sound_start=Fraction(0),
    picture_start=Fraction(0),
    route="native",
    available=True,
    picture_tb=Fraction(1, 30_000),
    sound_tb=Fraction(1, 48_000),
):
    return cleanup_checks.ExactEndpoints(
        available=available,
        problem="" if available else "unavailable",
        route=route,
        picture_start=picture_start if available else None,
        picture_end=picture_end if available else None,
        sound_start=sound_start if available else None,
        sound_end=sound_end if available else None,
        picture_count=300 if available else 0,
        picture_time_base=picture_tb if available else None,
        sound_time_base=sound_tb if available else None,
    )


def _corroboration_for(mapping, exact, *, source=None, baseline=None):
    if (
        not mapping.available
        or mapping.origin is None
        or exact is None
        or not exact.available
        or exact.sound_start is None
        or exact.sound_end is None
    ):
        return None
    start = max(exact.sound_start, mapping.origin)
    end = min(exact.sound_end, mapping.real_end)
    if end <= start:
        return None
    rate = mapping.sample_rate
    def ceil_sample(value):
        scaled = Fraction(value) * rate
        return -(-scaled.numerator // scaled.denominator)
    expected = ceil_sample(end - mapping.origin) - ceil_sample(
        start - mapping.origin
    )
    default = cleanup_checks.SoundOverlapObservation(
        available=True,
        samples=expected,
        rms_db=-20.0,
        peak_db=-16.0,
        zero_crossings_rate=0.018333,
    )
    return cleanup_checks.SoundCorroboration(
        source=source or default,
        baseline=baseline or default,
        expected_samples=expected,
    )


def _plan(mapping, picture_end, target, exact, **kwargs):
    if "corroboration" not in kwargs:
        kwargs["corroboration"] = _corroboration_for(mapping, exact)
    return cleanup_checks.build_sound_correction_plan(
        mapping, picture_end, target, exact, **kwargs
    )


def test_sample_boundary_exact_example_and_fractional_straddle():
    picture_end = Fraction(10_025, 1000)
    origin = Fraction(25, 1000)
    assert cleanup_checks.sound_sample_boundary(
        picture_end, origin, 48_000
    ) == 480_000
    assert cleanup_checks.sound_sample_boundary(Fraction(10), Fraction(10), 48_000) is None
    assert cleanup_checks.sound_sample_boundary(Fraction(9), Fraction(10), 48_000) is None

    # 10.0001 s at 48,000 samples/s is 480,004.8 samples: the ceiling keeps
    # sample 480,004 which starts before the picture end and straddles it.
    straddle_end = origin + Fraction(10_000_1, 10_000)
    boundary = cleanup_checks.sound_sample_boundary(straddle_end, origin, 48_000)
    assert boundary == 480_005
    assert origin + Fraction(boundary - 1, 48_000) < straddle_end
    assert origin + Fraction(boundary, 48_000) >= straddle_end
    straddle_plan = _plan(
        _mapping(origin=origin, real_samples=480_010),
        straddle_end,
        10.0,
        _exact(
            picture_end=straddle_end,
            sound_end=Fraction(10),
            sound_start=origin,
        ),
    )
    # The straddling sample (index 480,004) is the last kept real sample; only
    # real samples starting at or after the picture end are trimmed.
    assert straddle_plan.sample_boundary == 480_005
    assert straddle_plan.kept_real_samples == 480_005
    assert straddle_plan.trimmed_real_samples == 5
    assert straddle_plan.origin + Fraction(
        straddle_plan.kept_real_samples - 1, 48_000
    ) < straddle_end


def test_plan_short_sound_appends_only_missing_tail_silence():
    mapping = _mapping(real_samples=93_600)  # 1.95 s
    plan = _plan(
        mapping,
        Fraction(2),
        1.95,
        _exact(picture_end=Fraction(2), sound_end=Fraction(195, 100)),
    )
    assert plan.available and plan.safe_to_write, plan.problem
    assert plan.sample_boundary == 96_000
    assert plan.real_samples == 93_600
    assert plan.kept_real_samples == 93_600
    assert plan.trimmed_real_samples == 0
    assert plan.added_silence_samples == 2_400
    assert plan.baseline_boundary == 93_600
    assert plan.change_kind == "added_tail_silence"


def test_plan_overlong_sound_trims_only_samples_starting_at_or_after_picture_end():
    mapping = _mapping(real_samples=105_600)  # 2.2 s
    plan = _plan(
        mapping,
        Fraction(2),
        2.1,
        _exact(picture_end=Fraction(2), sound_end=Fraction(21, 10)),
    )
    assert plan.safe_to_write
    assert plan.sample_boundary == 96_000
    assert plan.kept_real_samples == 96_000
    assert plan.trimmed_real_samples == 9_600
    assert plan.baseline_boundary == 100_800
    assert plan.baseline_trimmed_real == 4_800
    assert plan.change_kind == "removed_tail"


def test_plan_retains_real_in_span_tail_samples_omitted_by_baseline():
    mapping = _mapping(real_samples=105_600)  # 2.2 s
    plan = _plan(
        mapping,
        Fraction(2),
        1.95,
        _exact(picture_end=Fraction(2), sound_end=Fraction(195, 100)),
    )
    assert plan.safe_to_write
    assert plan.sample_boundary == 96_000
    # Baseline trimmed everything after 1.95 s; the new plan keeps the real
    # samples from 1.95 s up to the picture end, not merely appends silence.
    assert plan.baseline_kept_real == 93_600
    assert plan.kept_real_samples == 96_000
    assert plan.change_kind == "retained_in_span_real"
    assert origin_kept_before_end(plan) is True


def origin_kept_before_end(plan):
    last = plan.origin + Fraction(plan.kept_real_samples - 1, plan.sample_rate)
    return last < plan.picture_end


def test_plan_nonzero_and_negative_origins_are_exact_or_held():
    origin = Fraction(25, 1000)
    positive = _plan(
        _mapping(origin=origin, real_samples=480_000),
        Fraction(10_025, 1000),
        10.0,
        _exact(
            picture_end=Fraction(10_025, 1000),
            sound_end=Fraction(10),
            sound_start=origin,
        ),
    )
    assert positive.sample_boundary == 480_000
    assert positive.origin_samples == 1200
    # The available writer cannot preserve a nonzero origin without default
    # mux shifting, so this route is held before any write is spent.
    assert not positive.safe_to_write
    assert positive.reason_kind == "unsupported_origin"

    negative = _plan(
        _mapping(origin=Fraction(-25, 1000), real_samples=480_000),
        Fraction(9_975, 1000),
        9.9,
        _exact(
            picture_end=Fraction(9_975, 1000),
            sound_end=Fraction(9_95, 100),
            sound_start=Fraction(0),
        ),
    )
    assert negative.sample_boundary == 480_000
    assert not negative.safe_to_write
    assert negative.reason_kind in ("unsupported_origin", "baseline_mismatch")


def test_plan_equivalent_plan_and_unresolved_baseline_hold():
    mapping = _mapping(real_samples=96_000)
    equivalent = _plan(
        mapping,
        Fraction(2),
        2.0,
        _exact(picture_end=Fraction(2), sound_end=Fraction(2)),
    )
    assert equivalent.available
    assert equivalent.changed is False
    assert not equivalent.safe_to_write
    assert equivalent.reason_kind == "equivalent_plan"
    assert "already matches" in equivalent.reason

    unresolved = _plan(
        mapping,
        Fraction(2),
        None,
        _exact(picture_end=Fraction(2), sound_end=Fraction(2)),
    )
    assert not unresolved.safe_to_write
    assert unresolved.reason_kind == "unresolved_baseline_plan"

    zero_target = _plan(
        mapping,
        Fraction(2),
        0.0,
        _exact(picture_end=Fraction(2), sound_end=Fraction(2)),
    )
    assert not zero_target.safe_to_write
    assert zero_target.reason_kind == "unresolved_baseline_plan"


def test_plan_actual_late_baseline_is_not_equivalent_and_trims_to_pictures():
    mapping = _mapping(real_samples=105_600)  # 2.2 s
    plan = _plan(
        mapping,
        Fraction(2),
        2.0,
        _exact(picture_end=Fraction(2), sound_end=Fraction(21, 10)),
    )
    assert plan.available and plan.safe_to_write, plan.problem
    assert plan.sample_boundary == 96_000
    assert plan.baseline_boundary == 100_800
    assert plan.baseline_trimmed_real == 4_800
    assert plan.trimmed_real_samples == 9_600
    assert plan.change_kind == "removed_tail"


def test_source_mapping_holds_interior_hole_overlap_bad_priming_and_count_mismatch():
    from test_exact_sound_end_proof import _header, _packets_from_ticks

    header = _header(start=0, duration=2, video_start=0, video_duration=2, audio=(0, 2))
    good_audio = _packets_from_ticks(
        [(0, 48_000), (48_000, 48_000)], Fraction(1, 48_000)
    )
    observed = cleanup_checks.NormalizedSoundObservation(
        available=True, samples=96_000
    )
    mapped = cleanup_checks.build_sound_source_mapping(header, good_audio, observed)
    assert mapped.available
    assert mapped.origin == 0
    assert mapped.real_samples == 96_000

    # A decoder may emit padding past the presented packet span (AAC priming
    # or a full final frame); the correction can trim that extra tail because
    # it starts after the proved picture end. Short coverage still holds.
    padded = cleanup_checks.build_sound_source_mapping(
        header,
        good_audio,
        cleanup_checks.NormalizedSoundObservation(available=True, samples=97_792),
    )
    assert padded.available, padded.problem
    assert padded.real_samples == 97_792
    assert not cleanup_checks.build_sound_source_mapping(
        header,
        good_audio,
        cleanup_checks.NormalizedSoundObservation(available=True, samples=95_998),
    ).available

    # Interior hole and overlap both refuse the contiguous sample range.
    hole = _packets_from_ticks(
        [(0, 48_000), (49_000, 47_000)], Fraction(1, 48_000)
    )
    overlap = _packets_from_ticks(
        [(0, 48_000), (47_000, 49_000)], Fraction(1, 48_000)
    )
    assert "contiguous" in cleanup_checks.build_sound_source_mapping(
        header, hole, observed
    ).problem
    assert "contiguous" in cleanup_checks.build_sound_source_mapping(
        header, overlap, observed
    ).problem

    # A mismatched observation, missing stream, or missing observed count holds.
    assert not cleanup_checks.build_sound_source_mapping(
        header,
        good_audio,
        cleanup_checks.NormalizedSoundObservation(available=True, samples=95_000),
    ).available
    assert not cleanup_checks.build_sound_source_mapping(
        header, good_audio, cleanup_checks.NormalizedSoundObservation(available=False)
    ).available
    no_audio = _header(start=0, duration=2, video_start=0, video_duration=2, audio=None)
    assert not cleanup_checks.build_sound_source_mapping(
        no_audio, good_audio, observed
    ).available

    # Discarded priming packets and a negative raw start count once on the
    # clipped movie timeline.
    priming_header = _header(
        start=0, duration=2, video_start=0, video_duration=2, audio=(0, 1)
    )
    priming = _packets_from_ticks(
        [
            (-1024, 1024, "KD_"),
            (0, 24_000),
            (24_000, 24_000),
        ],
        Fraction(1, 48_000),
    )
    priming_map = cleanup_checks.build_sound_source_mapping(
        priming_header,
        priming,
        cleanup_checks.NormalizedSoundObservation(available=True, samples=48_000),
    )
    assert priming_map.available, priming_map.problem
    assert priming_map.origin == 0
    assert priming_map.real_samples == 48_000


def test_plan_holds_unavailable_mapping_and_baseline_mismatch():
    unknown = _plan(
        _mapping(available=False, problem="unknown origin"),
        Fraction(2),
        1.95,
        _exact(),
    )
    assert not unknown.available
    assert unknown.reason_kind == "mapping_unavailable"

    mismatch = _plan(
        _mapping(origin=Fraction(25, 1000), real_samples=96_000),
        Fraction(10_025, 1000),
        9.9,
        _exact(
            picture_end=Fraction(10_025, 1000),
            sound_end=Fraction(10),
            sound_start=Fraction(0),
        ),
    )
    assert not mismatch.safe_to_write
    assert mismatch.reason_kind == "baseline_mismatch"

    no_overlap = _plan(
        _mapping(origin=0, real_samples=48_000),
        Fraction(100),
        99.5,
        _exact(
            picture_end=Fraction(100),
            sound_end=Fraction(2),
            sound_start=Fraction(2),
        ),
    )
    assert not no_overlap.safe_to_write
    assert no_overlap.reason_kind == "baseline_mismatch"

    no_baseline = _plan(
        _mapping(), Fraction(2), 1.95, None
    )
    assert not no_baseline.safe_to_write
    assert no_baseline.reason_kind == "baseline_mismatch"


def test_plan_requires_decoded_overlap_corroboration_coverage_and_content():
    mapping = _mapping(real_samples=96_000)
    exact = _exact(picture_end=Fraction(2), sound_end=Fraction(2))

    # Positive: matching decoded coverage and content admits the plan.
    positive = _plan(mapping, Fraction(2), 1.95, exact)
    assert positive.safe_to_write, positive.problem

    # Negative: no decoded observation at all holds.
    missing = cleanup_checks.build_sound_correction_plan(
        mapping, Fraction(2), 1.95, exact, corroboration=None
    )
    assert not missing.safe_to_write
    assert missing.reason_kind == "baseline_mismatch"
    assert "not verified" in missing.reason

    # Negative: decoded coverage shorter than the overlap holds.
    short = _corroboration_for(mapping, exact)
    short = cleanup_checks.SoundCorroboration(
        source=short.source,
        baseline=cleanup_checks.SoundOverlapObservation(
            available=True,
            samples=short.expected_samples - 4000,
            rms_db=-20.0,
            peak_db=-16.0,
            zero_crossings_rate=0.018333,
        ),
        expected_samples=short.expected_samples,
    )
    held_coverage = cleanup_checks.build_sound_correction_plan(
        mapping, Fraction(2), 1.95, exact, corroboration=short
    )
    assert not held_coverage.safe_to_write
    assert "coverage" in held_coverage.reason

    # Negative: same level but different decoded content (frequency) holds.
    other = cleanup_checks.SoundOverlapObservation(
        available=True,
        samples=short.expected_samples,
        rms_db=-20.0,
        peak_db=-16.0,
        zero_crossings_rate=0.036667,
    )
    held_content = cleanup_checks.build_sound_correction_plan(
        mapping,
        Fraction(2),
        1.95,
        exact,
        corroboration=cleanup_checks.SoundCorroboration(
            source=short.source,
            baseline=other,
            expected_samples=short.expected_samples,
        ),
    )
    assert not held_content.safe_to_write
    assert "content" in held_content.reason

    # Negative: decoded level disagrees beyond encoding tolerance.
    wrong_level = cleanup_checks.SoundOverlapObservation(
        available=True,
        samples=short.expected_samples,
        rms_db=-30.0,
        peak_db=-26.0,
        zero_crossings_rate=0.018333,
    )
    held_level = cleanup_checks.build_sound_correction_plan(
        mapping,
        Fraction(2),
        1.95,
        exact,
        corroboration=cleanup_checks.SoundCorroboration(
            source=short.source,
            baseline=wrong_level,
            expected_samples=short.expected_samples,
        ),
    )
    assert not held_level.safe_to_write
    assert "level" in held_level.reason


# ---------------------------------------------------------------------------
# Gate, replacement proof and reporting record
# ---------------------------------------------------------------------------

def _verdict(failures=(), reasons=()):
    return SimpleNamespace(
        failures=tuple(failures), failed=failures[0] if failures else "",
        reasons=tuple(reasons), passed=not failures,
    )


def test_gate_shares_one_budget_across_f4_and_d4_and_blocks_other_rows():
    exact = _exact()
    both = cleanup_checks.gate_sound_correction(
        _verdict(("F4",)), _verdict(("D4",)), exact=exact
    )
    assert both.allowed
    assert both.failed_check == "F4 and D4"

    # 24 ms early retimed copy: exact F4 passes, single D4 still refuses.
    only_d4 = cleanup_checks.gate_sound_correction(
        _verdict(()), _verdict(("D4",)), exact=exact
    )
    assert only_d4.allowed
    assert only_d4.failed_check == "D4"

    other_day = cleanup_checks.gate_sound_correction(
        _verdict(("F4",)), _verdict(("D8", "D4")), exact=exact
    )
    assert not other_day.allowed
    assert other_day.reason_kind == "other_required_row"
    assert other_day.failed_check == "D8"

    other_fixed = cleanup_checks.gate_sound_correction(
        _verdict(("F2", "F4")), _verdict(("D4",)), exact=exact
    )
    assert not other_fixed.allowed
    assert other_fixed.failed_check == "F2"

    for shape, usable, declared in [
        ("built", True, True),
        ("absent", True, False),
        ("broken", True, False),
        ("kept", False, False),
        ("kept", True, True),
    ]:
        blocked = cleanup_checks.gate_sound_correction(
            _verdict(("F4",)),
            _verdict(("D4",)),
            exact=exact,
            sound_shape=shape,
            sound_usable=usable,
            silence_declared=declared,
        )
        assert not blocked.allowed
        assert blocked.reason_kind == "sound_unusable"

    unavailable = cleanup_checks.gate_sound_correction(
        _verdict(("F4",)),
        _verdict(("D4",)),
        exact=_exact(available=False),
    )
    assert not unavailable.allowed
    assert unavailable.reason_kind == "proof_unavailable"


def _packets(digest="a", *, count=300, hashes=True):
    return SimpleNamespace(
        sequence_digest=digest,
        payload_hash_seen=hashes,
        count=count,
        unsafe=False,
    )


def test_replacement_picture_proof_rejects_same_count_drift_reorder_and_missing_hashes():
    base_exact = _exact(picture_end=Fraction(10))
    packets = _packets("same")
    assert cleanup_checks.check_replacement_picture(
        packets, _packets("same"), base_exact, _exact(picture_end=Fraction(10))
    ).ok
    # Same count, changed payload or reordered packets.
    reordered = cleanup_checks.check_replacement_picture(
        packets, _packets("different"), base_exact, _exact(picture_end=Fraction(10))
    )
    assert reordered.state == "mismatch"
    # Same count and digest but effective picture interval drifted.
    drift = cleanup_checks.check_replacement_picture(
        packets,
        _packets("same"),
        base_exact,
        _exact(picture_end=Fraction(10_005, 1000)),
    )
    assert drift.state == "mismatch"
    assert "intervals" in drift.problem
    # Missing payload hashes is unavailable proof, never a pass.
    no_hash = cleanup_checks.check_replacement_picture(
        packets, _packets("same", hashes=False), base_exact, _exact()
    )
    assert no_hash.state == "unavailable"
    wrong_count = cleanup_checks.check_replacement_picture(
        packets, _packets("same", count=299), base_exact, _exact()
    )
    assert wrong_count.state == "mismatch"


def test_replacement_sound_proof_rejects_wrong_origin_short_coverage_and_excess_tail():
    plan = _plan(
        _mapping(real_samples=93_600),
        Fraction(2),
        1.95,
        _exact(picture_end=Fraction(2), sound_end=Fraction(195, 100)),
    )
    good = _exact(picture_end=Fraction(2), sound_end=Fraction(2))
    assert cleanup_checks.check_replacement_sound(plan, good).ok
    shifted = _exact(
        picture_end=Fraction(2), sound_start=Fraction(1, 100), sound_end=Fraction(201, 100)
    )
    assert cleanup_checks.check_replacement_sound(plan, shifted).state == "mismatch"
    short = _exact(picture_end=Fraction(2), sound_end=Fraction(192, 100))
    assert cleanup_checks.check_replacement_sound(plan, short).state == "mismatch"
    long_tail = _exact(picture_end=Fraction(2), sound_end=Fraction(21, 10))
    assert cleanup_checks.check_replacement_sound(plan, long_tail).state == "mismatch"
    unavailable = cleanup_checks.check_replacement_sound(
        plan, _exact(available=False)
    )
    assert unavailable.state == "unavailable"


def test_correction_record_reports_all_deciding_fields():
    mapping = _mapping(real_samples=93_600)
    plan = _plan(
        mapping, Fraction(2), 1.95, _exact(picture_end=Fraction(2), sound_end=Fraction(195, 100))
    )
    record = cleanup_checks.correction_record_from_plan(
        plan,
        stage="Fixed Copy check",
        route="native",
        original_refusal="its sound ended early",
        baseline_exact=_exact(picture_end=Fraction(2), sound_end=Fraction(195, 100)),
        outcome="written_and_proved",
        after_exact=_exact(picture_end=Fraction(2), sound_end=Fraction(2)),
    )
    sentence = record.sentence()
    assert "stage=Fixed Copy check" in sentence
    assert "route=native" in sentence
    assert "before picture end=2.000000 s" in sentence
    assert "before sound end=1.950000 s" in sentence
    assert "after picture end=2.000000 s" in sentence
    assert "after sound end=2.000000 s" in sentence
    assert "sound origin=0.000000 s" in sentence
    assert "planned sample boundary=96000 at 48000/s" in sentence
    assert "trimmed real samples=0" in sentence
    assert "added silence samples=2400" in sentence
    assert "kept real samples=93600" in sentence
    assert "outcome=written_and_proved" in sentence


# ---------------------------------------------------------------------------
# Fake-writer engine controls
# ---------------------------------------------------------------------------


def _engine_with_legacy_baseline(
    day_folder,
    tool,
    bin_folder,
    clock,
    *,
    target,
    runner=None,
    free_space=None,
    **engine_kwargs,
):
    engine = make_engine(
        day_folder,
        tool,
        bin_folder,
        clock,
        runner=runner,
        free_space=free_space,
        **engine_kwargs,
    )
    original = engine._build_single_clip_command

    def legacy_build(source, output, moment, **kwargs):
        return _legacy_target_command(
            original(source, output, moment, **kwargs), target
        )

    engine._build_single_clip_command = legacy_build
    return engine


def _baseline_runner(
    tool,
    *,
    target,
    mutate_baseline=None,
    correction_action=None,
    fail_candidate_probe=False,
    fail_correction_write=False,
    actual_baseline_sound=None,
):
    target = float(target)
    actual_target = float(
        actual_baseline_sound if actual_baseline_sound is not None else target
    )
    real = tool.__call__
    state = {"candidate": None, "baseline_writes": 0, "correction_writes": 0}

    def runner(command):
        command = list(command)
        if (
            fail_correction_write
            and _is_correction_command(command)
        ):
            state["correction_writes"] += 1
            return test_seam.LegacyCommandOutcome(1, "the correction write failed")
        if (
            fail_candidate_probe
            and state["candidate"] is not None
            and "-show_entries" in command
            and "packet=" in command[command.index("-show_entries") + 1]
            and command[-1] == state["candidate"]
        ):
            return test_seam.LegacyCommandOutcome(1, "candidate packet read failed")
        outcome = real(command)
        if outcome.return_code != 0:
            return outcome
        if _is_correction_command(command):
            state["correction_writes"] += 1
            output = command[-1]
            state["candidate"] = output
            if correction_action is not None:
                correction_action(output, tool, command)
        elif (
            "-y" in command
            and any(TEMP_PREFIX in str(part) for part in command)
            and "-i" in command
        ):
            output = command[-1]
            state["baseline_writes"] += 1
            source = command[command.index("-i") + 1]
            facts = tool._lookup(tool.media, source)
            seconds = facts[1] if facts else target
            tool.sound_ends[output] = actual_target
            tool.source_timings[output] = {
                "start_time": 0,
                "duration": max(seconds, actual_target),
                "video_start_time": 0,
                "video_duration": seconds,
                "audio_start_time": 0,
                "audio_duration": actual_target,
                "audio": (0, actual_target),
            }
            if mutate_baseline is not None:
                mutate_baseline(output, tool, command)
        return outcome

    runner.state = state
    return runner


def _one_person(tmp_path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    person = day_folder / "Alif"
    person.mkdir()
    bin_folder = tmp_path / "recycle-bin"
    bin_folder.mkdir()
    return day_folder, person, bin_folder


def _clip_with_sound(tool, person, *, sound_seconds=10.0, shape=None):
    source = write_clip(
        person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
    )
    tool.sound_ends[str(source)] = sound_seconds
    tool.source_timings[str(source)] = {
        "start_time": 0,
        "duration": max(10.0, sound_seconds),
        "video_start_time": 0,
        "video_duration": 10.0,
        "audio_start_time": 0,
        "audio_duration": sound_seconds,
        "audio": (0, sound_seconds),
    }
    if shape is not None:
        tool.shapes[str(source)] = shape
    return source


def _assert_no_day_output(day_folder, source, bin_folder, content=b"clip bytes"):
    assert source.read_bytes() == content
    assert list(bin_folder.iterdir()) == []
    lines = note_lines(day_folder)
    assert not any(
        line.startswith(("FIXED", "MERGED", "RECYCLED", "LOST", "EMPTY"))
        for line in lines
    )


def test_fake_writer_corrects_genuine_short_sound_once_and_keeps_real_origin(tmp_path, caplog):
    day_folder, person, bin_folder = _one_person(tmp_path)
    tool = FakeRecordingTool()
    source = _clip_with_sound(tool, person, sound_seconds=9.9)
    runner = _baseline_runner(tool, target="9.900000")
    caplog.set_level("INFO", logger="core.cleanup_engine")

    result = _engine_with_legacy_baseline(
        day_folder, tool, bin_folder, FakeClock(), target="9.900000", runner=runner
    ).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert runner.state["baseline_writes"] == 1
    assert runner.state["correction_writes"] == 1
    final = day_folder / "Alif_20260105_231500.mp4"
    assert final.is_file()
    assert final.read_bytes() == b"corrected copy"
    assert not source.exists()
    assert (bin_folder / source.name).is_file()
    fixed = [line for line in note_lines(day_folder) if line.startswith("FIXED")]
    assert len(fixed) == 1
    assert "sound rewritten once" in fixed[0]
    assert "sample boundary 480000" in fixed[0]
    assert "0 real sample(s) trimmed, 4800 silence sample(s) added" in fixed[0]
    assert "added_tail_silence" not in fixed[0]
    assert "summary" not in fixed[0].lower()
    assert "missing=0" in "\n".join(note_lines(day_folder))
    assert "rewritten once" in caplog.text
    assert "written_and_proved" in caplog.text


def test_fake_writer_corrects_overlong_sound_and_retains_omitted_in_span_samples(tmp_path, caplog):
    day_folder, person, bin_folder = _one_person(tmp_path)
    tool = FakeRecordingTool()
    source = _clip_with_sound(tool, person, sound_seconds=10.2)
    runner = _baseline_runner(tool, target="9.900000")
    caplog.set_level("INFO", logger="core.cleanup_engine")

    result = _engine_with_legacy_baseline(
        day_folder, tool, bin_folder, FakeClock(), target="9.900000", runner=runner
    ).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert runner.state["baseline_writes"] == 1
    assert runner.state["correction_writes"] == 1
    fixed = [line for line in note_lines(day_folder) if line.startswith("FIXED")]
    assert "sound rewritten once" in fixed[0]
    assert "retains 4800 real sample" in caplog.text
    final = day_folder / "Alif_20260105_231500.mp4"
    assert final.is_file()


def test_fake_writer_equivalent_plan_holds_without_candidate_write(tmp_path, caplog):
    day_folder, person, bin_folder = _one_person(tmp_path)
    tool = FakeRecordingTool()
    source = _clip_with_sound(tool, person, sound_seconds=9.9)
    runner = _baseline_runner(
        tool, target="10.000000", actual_baseline_sound=9.9
    )
    caplog.set_level("INFO", logger="core.cleanup_engine")

    result = _engine_with_legacy_baseline(
        day_folder, tool, bin_folder, FakeClock(), target="10.000000", runner=runner
    ).run()

    assert result.exit_code == EXIT_STOPPED
    assert runner.state["baseline_writes"] == 1
    assert runner.state["correction_writes"] == 0
    assert "already matches the baseline's effective sound plan" in caplog.text
    _assert_no_day_output(day_folder, source, bin_folder)


def test_fake_writer_another_failing_row_blocks_write(tmp_path, caplog):
    day_folder, person, bin_folder = _one_person(tmp_path)
    tool = FakeRecordingTool()
    source = _clip_with_sound(tool, person, sound_seconds=9.9)

    def break_box(output, fake, command):
        fake.shapes[output] = PictureShape(640, 480)

    runner = _baseline_runner(
        tool, target="9.900000", mutate_baseline=break_box
    )
    caplog.set_level("INFO", logger="core.cleanup_engine")

    result = _engine_with_legacy_baseline(
        day_folder, tool, bin_folder, FakeClock(), target="9.900000", runner=runner
    ).run()

    assert result.exit_code == EXIT_STOPPED
    assert runner.state["baseline_writes"] == 1
    assert runner.state["correction_writes"] == 0
    assert "also failed F6" in caplog.text
    assert "no sound rewrite was attempted" in caplog.text
    _assert_no_day_output(day_folder, source, bin_folder)


def test_fake_writer_holds_when_baseline_decoded_sound_content_disagrees(tmp_path, caplog):
    day_folder, person, bin_folder = _one_person(tmp_path)
    tool = FakeRecordingTool()
    source = _clip_with_sound(tool, person, sound_seconds=9.9)

    def change_sound_content(output, fake, command):
        fake.sound_profiles[output] = "other_content"

    runner = _baseline_runner(
        tool, target="9.900000", mutate_baseline=change_sound_content
    )
    caplog.set_level("INFO", logger="core.cleanup_engine")

    result = _engine_with_legacy_baseline(
        day_folder, tool, bin_folder, FakeClock(), target="9.900000", runner=runner
    ).run()

    assert result.exit_code == EXIT_STOPPED
    assert runner.state["baseline_writes"] == 1
    assert runner.state["correction_writes"] == 0
    assert "decoded sound content" in caplog.text
    assert "held without writing a replacement" in caplog.text
    _assert_no_day_output(day_folder, source, bin_folder)


def test_fake_writer_failed_write_is_distinct_and_leaves_no_orphan(tmp_path, caplog):
    day_folder, person, bin_folder = _one_person(tmp_path)
    tool = FakeRecordingTool()
    source = _clip_with_sound(tool, person, sound_seconds=9.9)
    runner = _baseline_runner(
        tool, target="9.900000", fail_correction_write=True
    )
    caplog.set_level("INFO", logger="core.cleanup_engine")

    result = _engine_with_legacy_baseline(
        day_folder, tool, bin_folder, FakeClock(), target="9.900000", runner=runner
    ).run()

    assert result.exit_code == EXIT_STOPPED
    assert runner.state["correction_writes"] == 1
    assert "correction could not be written" in caplog.text
    assert "outcome=write_failed" in caplog.text
    assert not any(
        TEMP_PREFIX in path for path in snapshot(day_folder)
    )
    _assert_no_day_output(day_folder, source, bin_folder)


def test_fake_writer_unavailable_replacement_proof_is_distinct(tmp_path, caplog):
    day_folder, person, bin_folder = _one_person(tmp_path)
    tool = FakeRecordingTool()
    source = _clip_with_sound(tool, person, sound_seconds=9.9)
    runner = _baseline_runner(
        tool, target="9.900000", fail_candidate_probe=True
    )
    caplog.set_level("INFO", logger="core.cleanup_engine")

    result = _engine_with_legacy_baseline(
        day_folder, tool, bin_folder, FakeClock(), target="9.900000", runner=runner
    ).run()

    assert result.exit_code == EXIT_STOPPED
    assert runner.state["correction_writes"] == 1
    assert "replacement proof was unavailable" in caplog.text
    assert "outcome=proof_unavailable" in caplog.text
    assert not any(TEMP_PREFIX in path for path in snapshot(day_folder))
    _assert_no_day_output(day_folder, source, bin_folder)


def test_fake_writer_written_replacement_still_refused_is_distinct(tmp_path, caplog):
    day_folder, person, bin_folder = _one_person(tmp_path)
    tool = FakeRecordingTool()
    source = _clip_with_sound(tool, person, sound_seconds=9.9)

    def shorten_correction(output, fake, command):
        fake.sound_ends[output] = 9.95
        fake.source_timings[output] = {
            "start_time": 0,
            "duration": 10.0,
            "video_start_time": 0,
            "video_duration": 10.0,
            "audio_start_time": 0,
            "audio_duration": 9.95,
            "audio": (0, 9.95),
        }

    runner = _baseline_runner(
        tool, target="9.900000", correction_action=shorten_correction
    )
    caplog.set_level("INFO", logger="core.cleanup_engine")

    result = _engine_with_legacy_baseline(
        day_folder, tool, bin_folder, FakeClock(), target="9.900000", runner=runner
    ).run()

    assert result.exit_code == EXIT_STOPPED
    assert runner.state["correction_writes"] == 1
    assert "written sound correction still failed" in caplog.text
    assert "outcome=replacement_refused" in caplog.text
    assert not any(TEMP_PREFIX in path for path in snapshot(day_folder))
    _assert_no_day_output(day_folder, source, bin_folder)


def test_fake_writer_rejects_same_count_picture_drift_payload_change_and_wrong_sound_coverage(tmp_path):
    for mode in ("timing_drift", "payload_change", "sound_coverage"):
        case = tmp_path / mode
        case.mkdir()
        day_folder, person, bin_folder = _one_person(case)
        tool = FakeRecordingTool()
        source = _clip_with_sound(tool, person, sound_seconds=9.9)

        def mutate(output, fake, command, mode=mode):
            if mode == "timing_drift":
                fake.sound_ends[output] = 10.005
                fake.source_timings[output] = {
                    "start_time": 0,
                    "duration": 10.005,
                    "video_start_time": 0.005,
                    "video_duration": 10.0,
                    "picture_start_time": 0.005,
                    "audio_start_time": 0,
                    "audio_duration": 10.005,
                    "audio": (0, 10.005),
                }
            elif mode == "payload_change":
                fake.picture_ids[output] = "a different ordered picture payload"
            else:
                # Late 30 ms still passes the sound band (noted), but runs past
                # the planned tail beyond the one explained sound frame.
                fake.sound_ends[output] = 10.03
                fake.source_timings[output] = {
                    "start_time": 0,
                    "duration": 10.03,
                    "video_start_time": 0,
                    "video_duration": 10.0,
                    "audio_start_time": 0,
                    "audio_duration": 10.03,
                    "audio": (0, 10.03),
                }

        runner = _baseline_runner(
            tool, target="9.900000", correction_action=mutate
        )
        result = _engine_with_legacy_baseline(
            day_folder, tool, bin_folder, FakeClock(), target="9.900000", runner=runner
        ).run()
        assert result.exit_code == EXIT_STOPPED, mode
        assert runner.state["correction_writes"] == 1, mode
        expected_check = (
            "replacement sound coverage"
            if mode == "sound_coverage"
            else "replacement picture proof"
        )
        assert (
            f"failed check={expected_check}" in result.summary.unfinished[0]
        ), mode
        assert not any(TEMP_PREFIX in path for path in snapshot(day_folder))
        _assert_no_day_output(day_folder, source, bin_folder)


def test_fake_writer_disk_shortage_and_occupied_candidate_hold_without_write(tmp_path, caplog):
    # Disk shortage: free space is above the floor but not enough for the
    # simultaneously retained baseline and distinct replacement.
    day_folder, person, bin_folder = _one_person(tmp_path / "disk")
    tool = FakeRecordingTool()
    source = write_clip(
        person,
        "Alif_260105_231500.mp4",
        tool,
        frames=300,
        seconds=10.0,
        content=b"x" * 600,
    )
    tool.sound_ends[str(source)] = 9.9
    tool.source_timings[str(source)] = {
        "start_time": 0,
        "duration": 10.0,
        "video_start_time": 0,
        "video_duration": 10.0,
        "audio_start_time": 0,
        "audio_duration": 9.9,
        "audio": (0, 9.9),
    }

    def inflate_baseline(output, fake, command):
        Path(output).write_bytes(b"x" * 1000)

    runner = _baseline_runner(
        tool, target="9.900000", mutate_baseline=inflate_baseline
    )
    caplog.set_level("INFO", logger="core.cleanup_engine")
    result = _engine_with_legacy_baseline(
        day_folder,
        tool,
        bin_folder,
        FakeClock(),
        target="9.900000",
        runner=runner,
        free_space=lambda folder: 1400,
        disk_warn_bytes=100,
        disk_stop_bytes=10,
    ).run()
    assert result.exit_code == EXIT_STOPPED
    assert runner.state["correction_writes"] == 0
    assert "not enough free room" in caplog.text
    _assert_no_day_output(day_folder, source, bin_folder, content=b"x" * 600)

    # Occupied distinct candidate path: ownership hold, no write, and the
    # pre-existing file is not deleted as owned scratch.
    case = tmp_path / "occupied"
    case.mkdir()
    day_folder, person, bin_folder = _one_person(case)
    tool = FakeRecordingTool()
    source = _clip_with_sound(tool, person, sound_seconds=9.9)
    occupied_holder = {}

    def occupy(output, fake, command):
        base = os.path.basename(output)
        token_match = re.match(
            r"^" + re.escape(TEMP_PREFIX) + r"([0-9a-f]{8})-", base
        )
        assert token_match is not None
        token = token_match.group(1)
        candidate = os.path.join(
            os.path.dirname(output),
            f"{TEMP_PREFIX}{token}-sound-Alif_20260105_231500.mp4",
        )
        Path(candidate).write_bytes(b"someone else's file")
        occupied_holder["path"] = candidate

    runner = _baseline_runner(
        tool, target="9.900000", mutate_baseline=occupy
    )
    result = _engine_with_legacy_baseline(
        day_folder, tool, bin_folder, FakeClock(), target="9.900000", runner=runner
    ).run()
    assert result.exit_code == EXIT_STOPPED
    assert runner.state["correction_writes"] == 0
    assert Path(occupied_holder["path"]).read_bytes() == b"someone else's file"
    assert "reason_kind=ownership_hold" in result.summary.unfinished[0]
    _assert_no_day_output(day_folder, source, bin_folder)


def test_fake_retimed_24ms_early_d4_refusal_shares_one_correction_budget(
    tmp_path, caplog
):
    day_folder, person, bin_folder = _one_person(tmp_path)
    tool = FakeRecordingTool()
    source = _clip_with_sound(
        tool, person, sound_seconds=9.9, shape=PictureShape(320, 240)
    )

    def shorten_baseline(output, fake, command):
        # A 24 ms early end passes retimed F4 but fails single D4.
        fake.sound_ends[output] = 9.976
        knob = fake._lookup(fake.source_timings, output) or {}
        knob["audio_start_time"] = 0
        knob["audio_duration"] = 9.976
        knob["audio"] = (0, 9.976)
        fake.source_timings[output] = knob

    runner = _baseline_runner(
        tool, target="9.950000", mutate_baseline=shorten_baseline
    )
    caplog.set_level("INFO", logger="core.cleanup_engine")

    result = _engine_with_legacy_baseline(
        day_folder, tool, bin_folder, FakeClock(), target="9.950000", runner=runner
    ).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert runner.state["baseline_writes"] == 1
    assert runner.state["correction_writes"] == 1
    assert "route=retimed" in caplog.text
    assert "stage=single-file day check" in caplog.text
    assert "before sound end=9.976000 s" in caplog.text
    final = day_folder / "Alif_20260105_231500.mp4"
    assert final.is_file()
    fixed = [line for line in note_lines(day_folder) if line.startswith("FIXED")]
    assert "sound rewritten once" in fixed[0]


# ---------------------------------------------------------------------------
# Real generated-media feasibility gate (real tools, substitute recycler)
# ---------------------------------------------------------------------------

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
needs_media_tools = pytest.mark.skipif(
    FFMPEG is None or FFPROBE is None,
    reason="ffmpeg and ffprobe are not on PATH",
)



def _picture_hashes(path):
    completed = subprocess.run(
        [
            FFPROBE, "-v", "error", "-select_streams", "v:0",
            "-show_entries", "packet=pts,duration,flags,data_hash",
            "-show_data_hash", "md5", "-of", "compact", str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return completed.stdout.strip()


def _presented_ends(path):
    completed = subprocess.run(
        [
            FFPROBE, "-v", "error",
            "-show_entries", "format=start_time:stream=codec_type,start_time,duration",
            "-of", "compact=p=0:nk=0", str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    ends = {}
    origin = 0.0
    for line in completed.stdout.splitlines():
        fields = dict(part.split("=", 1) for part in line.split("|") if "=" in part)
        if line.startswith("format"):
            origin = float(fields.get("start_time", 0.0) or 0.0)
            continue
        kind = fields.get("codec_type")
        if kind in ("video", "audio"):
            start = float(fields.get("start_time", 0.0))
            duration = float(fields.get("duration", 0.0))
            ends[kind] = start + duration - origin
    return ends


def _audio_pcm(path):
    completed = subprocess.run(
        [
            FFMPEG, "-v", "error", "-i", str(path),
            "-map", "0:a:0", "-ac", "2", "-ar", "48000",
            "-f", "s16le", "-",
        ],
        check=True,
        capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    raw = completed.stdout
    samples = []
    for index in range(0, len(raw) - 3, 4):
        left = int.from_bytes(raw[index:index + 2], "little", signed=True)
        right = int.from_bytes(raw[index + 2:index + 4], "little", signed=True)
        samples.append((left + right) / 2)
    return samples


def _rms(samples):
    if not samples:
        return 0.0
    return (sum(value * value for value in samples) / len(samples)) ** 0.5


@needs_media_tools
@pytest.mark.parametrize(
    "name,audio_seconds,expect_trimmed,expect_added,expect_tail_audible",
    [
        ("short_tail", 1.95, 0, 2_400, False),
        ("overlong_tail", 2.2, 9_600, 0, True),
    ],
)
def test_generated_sound_correction_through_real_windows_entry(
    tmp_path,
    name,
    audio_seconds,
    expect_trimmed,
    expect_added,
    expect_tail_audible,
):
    case = tmp_path / name
    day_folder = case / DAY_FOLDER_NAME
    from core import recording_exclusion
    person = day_folder / "Alif"
    bin_folder = case / "recycle-bin"
    person.mkdir(parents=True)
    bin_folder.mkdir()
    recording_exclusion.enroll_recording_root(str(case))
    video = case / "video.mp4"
    audio = case / "audio.mp4"
    source = person / "Alif_260105_231500.mp4"
    _run_tool([
        FFMPEG, "-v", "error", "-y",
        "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=30:duration=2",
        "-frames:v", "60", "-c:v", "libx264", "-preset", "ultrafast",
        "-pix_fmt", "yuv420p", str(video),
    ])
    _run_tool([
        FFMPEG, "-v", "error", "-y",
        "-f", "lavfi", "-i",
        f"sine=frequency=440:sample_rate=48000:duration={audio_seconds}",
        "-c:a", "aac", str(audio),
    ])
    _run_tool([
        FFMPEG, "-v", "error", "-y",
        "-i", str(video), "-i", str(audio),
        "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "copy",
        str(source),
    ])
    baseline_picture = _picture_hashes(source)
    before_md5 = _picture_hashes(source)

    clip_normalizer.reset_encoder_cache()
    real_runner = cleanup_engine.run_bounded_cleanup_command
    commands = {"baseline": 0, "correction": 0}
    saved_baseline = case / "baseline-snapshot.mp4"

    def runner(command):
        outcome = real_runner(command)
        list_command = list(command)
        if (
            outcome_return := cleanup_engine.outcome_return_code(outcome)
        ) == 0:
            if any("apad=whole_len=" in str(part) for part in list_command):
                commands["correction"] += 1
            elif (
                "-y" in list_command
                and any(TEMP_PREFIX in str(part) for part in list_command)
                and "-i" in list_command
            ):
                commands["baseline"] += 1
                shutil.copyfile(list_command[-1], str(saved_baseline))
        return outcome

    def recycle(path):
        shutil.move(str(path), str(bin_folder / os.path.basename(str(path))))

    engine = cleanup_engine.DayCleanup(
        str(day_folder),
        index_check=ready_index_check,
        recycle=recycle,
        recycle_probe=lambda: None,
        free_space_bytes=lambda folder: 10 ** 12,
        growth_check_seconds=0.0,
        wait_poll_seconds=0.0,
        disk_warn_bytes=10 ** 6,
        disk_stop_bytes=1024,
        runner=runner,
    )
    # The current ordinary plan already pads/trims to its measured target for
    # a healthy generated Clip, so the historical wrong-target baseline is
    # induced at the build seam to obtain a genuinely refused baseline.
    original_build = engine._build_single_clip_command

    def legacy_build(source_path, output_path, moment, **kwargs):
        command = original_build(source_path, output_path, moment, **kwargs)
        return _legacy_target_command(command, "1.950000")

    engine._build_single_clip_command = legacy_build

    result = engine.run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert commands["baseline"] == 1
    assert commands["correction"] == 1
    final = day_folder / "Alif_20260105_231500.mp4"
    assert final.is_file()
    assert not source.exists()
    assert (bin_folder / source.name).is_file()
    # Picture payload order and timing are identical across the real baseline
    # and its real corrected replacement.
    assert _picture_hashes(saved_baseline) == _picture_hashes(final)
    assert _picture_hashes(final) == baseline_picture
    # The final file is proved again independently at its final name.
    final_exact = cleanup_checks.read_exact_endpoints(FFMPEG, str(final), context=cleanup_checks.ExactProofContext(route=cleanup_checks.EXACT_ROUTE_NATIVE, decoded_picture_count=60, decoded_picture_seconds=2.0, decoded_sound_seconds=_presented_ends(final)["audio"]))
    assert final_exact.available, final_exact.problem
    assert final_exact.picture_end == Fraction(2)
    ok, _, _ = cleanup_checks.judge_exact_sound_end(
        final_exact, early_microseconds=0
    )
    assert ok
    ends = _presented_ends(final)
    assert ends["audio"] == pytest.approx(2.0, abs=0.001)
    note = "\n".join(note_lines(day_folder))
    assert "sound rewritten once" in note
    assert f"{expect_trimmed} real sample(s) trimmed" in note
    assert f"{expect_added} silence sample(s) added" in note
    assert "missing=0" in note and "lost=0" in note
    # Real kept sound vs appended tail silence is checked on decoded samples.
    pcm = _audio_pcm(final)
    tail = pcm[int(1.965 * 48_000):int(1.995 * 48_000)]
    body = pcm[int(0.5 * 48_000):int(1.0 * 48_000)]
    assert _rms(body) > 1000.0
    if expect_tail_audible:
        assert _rms(tail) > _rms(body) * 0.1
    else:
        assert _rms(tail) < 50.0


@needs_media_tools
def test_generated_native_edit_proof_only_keeps_bytes_and_has_no_extra_write(tmp_path):
    day_folder = tmp_path / DAY_FOLDER_NAME
    person = day_folder / "Alif"
    bin_folder = tmp_path / "recycle-bin"
    person.mkdir(parents=True)
    bin_folder.mkdir()
    video = tmp_path / "v.mp4"
    audio = tmp_path / "a.mp4"
    source = person / "Alif_260105_231500.mp4"
    _run_tool([
        FFMPEG, "-v", "error", "-y",
        "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=30:duration=2",
        "-frames:v", "59", "-c:v", "libx264", "-preset", "ultrafast",
        "-pix_fmt", "yuv420p", str(video),
    ])
    _run_tool([
        FFMPEG, "-v", "error", "-y",
        "-f", "lavfi", "-i",
        "sine=frequency=440:sample_rate=48000:duration=1.978646",
        "-c:a", "aac", str(audio),
    ])
    _run_tool([
        FFMPEG, "-v", "error", "-y",
        "-itsoffset", "0.011979", "-i", str(video), "-i", str(audio),
        "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "copy",
        "-use_editlist", "1", str(source),
    ])
    source_picture = _picture_hashes(source)

    clip_normalizer.reset_encoder_cache()
    real_runner = cleanup_engine.run_bounded_cleanup_command
    writes = {"baseline": 0, "correction": 0}

    def runner(command):
        outcome = real_runner(command)
        list_command = list(command)
        if cleanup_engine.outcome_return_code(outcome) == 0:
            if any("apad=whole_len=" in str(part) for part in list_command):
                writes["correction"] += 1
            elif (
                "-y" in list_command
                and any(TEMP_PREFIX in str(part) for part in list_command)
                and "-i" in list_command
            ):
                writes["baseline"] += 1
        return outcome

    def recycle(path):
        shutil.move(str(path), str(bin_folder / os.path.basename(str(path))))

    engine = cleanup_engine.DayCleanup(
        str(day_folder),
        index_check=ready_index_check,
        recycle=recycle,
        recycle_probe=lambda: None,
        free_space_bytes=lambda folder: 10 ** 12,
        growth_check_seconds=0.0,
        wait_poll_seconds=0.0,
        disk_warn_bytes=10 ** 6,
        disk_stop_bytes=1024,
        runner=runner,
    )
    result = engine.run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert writes["baseline"] == 1
    assert writes["correction"] == 0
    final = day_folder / "Alif_20260105_231500.mp4"
    assert final.is_file()
    assert _picture_hashes(final) == source_picture
    fixed = [line for line in note_lines(day_folder) if line.startswith("FIXED")]
    assert "rewritten once" not in fixed[0]


@needs_media_tools
@pytest.mark.parametrize(
    "audio_seconds,expect_trimmed,expect_added,expect_tail_audible",
    [
        (1.95, 0, 2_400, False),
        (2.2, 9_600, 0, True),
    ],
)
def test_generated_retimed_sound_corrects_through_real_windows_entry(
    tmp_path,
    audio_seconds,
    expect_trimmed,
    expect_added,
    expect_tail_audible,
):
    day_folder = tmp_path / DAY_FOLDER_NAME
    person = day_folder / "Alif"
    bin_folder = tmp_path / "recycle-bin"
    person.mkdir(parents=True)
    bin_folder.mkdir()
    video = tmp_path / "v.mp4"
    audio = tmp_path / "a.mp4"
    source = person / "Alif_260105_231500.mp4"
    _run_tool([
        FFMPEG, "-v", "error", "-y",
        "-f", "lavfi", "-i", "testsrc=size=320x240:rate=30:duration=2",
        "-frames:v", "60", "-c:v", "libx264", "-preset", "ultrafast",
        "-pix_fmt", "yuv420p", str(video),
    ])
    _run_tool([
        FFMPEG, "-v", "error", "-y",
        "-f", "lavfi", "-i",
        f"sine=frequency=440:sample_rate=48000:duration={audio_seconds}",
        "-c:a", "aac", str(audio),
    ])
    _run_tool([
        FFMPEG, "-v", "error", "-y",
        "-i", str(video), "-i", str(audio),
        "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "copy",
        str(source),
    ])

    clip_normalizer.reset_encoder_cache()
    real_runner = cleanup_engine.run_bounded_cleanup_command
    writes = {"baseline": 0, "correction": 0}

    def runner(command):
        outcome = real_runner(command)
        list_command = list(command)
        if cleanup_engine.outcome_return_code(outcome) == 0:
            if any("apad=whole_len=" in str(part) for part in list_command):
                writes["correction"] += 1
            elif (
                "-y" in list_command
                and any(TEMP_PREFIX in str(part) for part in list_command)
                and "-i" in list_command
            ):
                writes["baseline"] += 1
        return outcome

    def recycle(path):
        shutil.move(str(path), str(bin_folder / os.path.basename(str(path))))

    engine = cleanup_engine.DayCleanup(
        str(day_folder),
        index_check=ready_index_check,
        recycle=recycle,
        recycle_probe=lambda: None,
        free_space_bytes=lambda folder: 10 ** 12,
        growth_check_seconds=0.0,
        wait_poll_seconds=0.0,
        disk_warn_bytes=10 ** 6,
        disk_stop_bytes=1024,
        runner=runner,
    )
    original_build = engine._build_single_clip_command

    def legacy_build(source_path, output_path, moment, **kwargs):
        command = original_build(source_path, output_path, moment, **kwargs)
        return _legacy_target_command(command, "1.950000")

    engine._build_single_clip_command = legacy_build
    result = engine.run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert writes["baseline"] == 1
    assert writes["correction"] == 1
    final = day_folder / "Alif_20260105_231500.mp4"
    assert final.is_file()
    assert not source.exists()
    # Re-timed final file has a full 30 fps picture grid and exact D4 band.
    final_exact = cleanup_checks.read_exact_endpoints(FFMPEG, str(final), context=cleanup_checks.ExactProofContext(route=cleanup_checks.EXACT_ROUTE_RETIMED, decoded_picture_count=60, decoded_picture_seconds=2.0, decoded_sound_seconds=_presented_ends(final)["audio"], accepted_picture_count=60, original_native_count=60, original_converted_count=60, original_coverage_seconds=2.0))
    assert final_exact.available, final_exact.problem
    ok, _, _ = cleanup_checks.judge_exact_sound_end(
        final_exact, early_microseconds=0
    )
    assert ok
    note = "\n".join(note_lines(day_folder))
    assert "sample boundary 96000" in note
    assert f"{expect_trimmed} real sample(s) trimmed" in note
    assert f"{expect_added} silence sample(s) added" in note
    assert "missing=0" in note and "lost=0" in note
    pcm = _audio_pcm(final)
    tail = pcm[int(1.965 * 48_000):int(1.995 * 48_000)]
    body = pcm[int(0.5 * 48_000):int(1.0 * 48_000)]
    assert _rms(body) > 1000.0
    if expect_tail_audible:
        assert _rms(tail) > _rms(body) * 0.1
    else:
        assert _rms(tail) < 50.0
