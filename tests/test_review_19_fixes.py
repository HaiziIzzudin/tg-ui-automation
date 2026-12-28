
"""Focused regressions from the 19-ultra-parallel-cleanup review."""

import datetime
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

from core import (
    capacity_profile as cp,
    cleanup_engine,
    clip_normalizer,
    hardware_encoding as hw,
    hardware_run,
    promotion_record,
    recording_exclusion,
    ultra_process as proc,
    ultra_staging,
)
from test_recording_exclusion import DAY, MOMENT, FakeChild, bind_recorder, recorder_for

_ORIGINAL_SHARE_PROBE = recording_exclusion._share_exposure_problem


def test_writer_scope_needs_no_enrollment(tmp_path):
    day_folder = recording_exclusion.day_folders.day_folder_path(
        str(tmp_path), "Clips", DAY
    )
    admission = recording_exclusion.acquire_writer_scope(
        str(tmp_path), "Clips", DAY, "Alice"
    )
    try:
        assert admission.day_folder == day_folder
        assert os.path.isdir(day_folder)
    finally:
        admission.scope.release()


def test_recorder_starts_without_enrollment_file(tmp_path, monkeypatch):
    child = FakeChild()
    bind_recorder(monkeypatch, child)
    writer = recorder_for(tmp_path)
    assert writer.start(MOMENT) is True
    assert writer.is_running() is True
    assert recording_exclusion.invalidate_recording_root(str(tmp_path)) is False
    writer.supervise(MOMENT)
    assert writer.is_running() is True


def test_share_enumeration_error_does_not_block_root_validation(tmp_path, monkeypatch):
    def broken():
        raise OSError("share enumeration denied")

    monkeypatch.setattr(recording_exclusion, "_enumerate_windows_shares", broken)
    problem = _ORIGINAL_SHARE_PROBE(str(tmp_path))
    assert problem and "could not be verified" in problem
    assert recording_exclusion.validate_recording_root(str(tmp_path))[
        "enrollment_disabled"
    ] is True


def test_hidden_share_probe_still_reports_exposure_but_validation_is_permissive(
    tmp_path, monkeypatch
):
    if os.name != "nt":
        pytest.skip("Windows share enumeration is Windows-only")
    monkeypatch.setattr(
        recording_exclusion,
        "_enumerate_windows_shares",
        lambda: (("Recordings$", str(tmp_path), 0x80000000),),
    )
    problem = _ORIGINAL_SHARE_PROBE(str(tmp_path / "Clips-20260105"))
    assert "Recordings$" in problem and "exposed" in problem
    assert recording_exclusion.validate_recording_root(str(tmp_path))[
        "enrollment_disabled"
    ] is True


# ---------------------------------------------------------------------------
# Finding 2: exact canonical production recipe/template coverage
# ---------------------------------------------------------------------------

def _boundary_for_box(box):
    from test_single_device_run import make_target
    from test_ultra_process import make_snapshot, target_key_for

    target = make_target("hevc_nvenc", box=box)
    snapshot = make_snapshot([target], total_slots=1)
    boundary = proc.UltraRunBoundary(snapshot)
    key = target_key_for(target)
    wrapped = boundary.wrap_tool_runner(
        lambda command: "ok",
        target_key_getter=lambda: key,
        group_getter=lambda: "Alif",
    )
    return target, wrapped


@pytest.mark.parametrize(
    "box",
    [
        clip_normalizer.LANDSCAPE,
        clip_normalizer.PORTRAIT,
        clip_normalizer.SQUARE,
    ],
)
def test_ordinary_wide_portrait_square_recipes_are_covered(box):
    target, wrapped = _boundary_for_box(box)
    moment = datetime.datetime(2026, 1, 5, 21, 0, 0)
    copy = clip_normalizer.build_copy_command(
        "in.mp4",
        "out.mp4",
        moment,
        box,
        tool_path="ffmpeg",
        sound=clip_normalizer.SoundFacts(10.0, True),
        hardware_target=target,
    )
    assert wrapped(copy) == "ok"
    single = clip_normalizer.build_single_clip_command(
        "in.mp4",
        "out.mp4",
        moment,
        tool_path="ffmpeg",
        sound=clip_normalizer.SoundFacts(10.0, True),
        shape=clip_normalizer.PictureShape(320, 240),
        box=box,
        hardware_target=target,
    )
    assert wrapped(single) == "ok"


def test_repair_rescue_and_alternate_sound_routes_are_refused():
    target, wrapped = _boundary_for_box(clip_normalizer.LANDSCAPE)
    moment = datetime.datetime(2026, 1, 5, 21, 0, 0)
    rescue = clip_normalizer.build_black_picture_command(
        "ffmpeg",
        "in.mp4",
        "out.mp4",
        10.0,
        moment,
        clip_normalizer.LANDSCAPE,
        hardware_target=target,
    )
    with pytest.raises(proc.UltraRecipeRefused):
        wrapped(rescue)
    silent_sound = clip_normalizer.build_copy_command(
        "in.mp4",
        "out.mp4",
        moment,
        clip_normalizer.LANDSCAPE,
        tool_path="ffmpeg",
        sound=clip_normalizer.SoundFacts(10.0, False),
        hardware_target=target,
    )
    with pytest.raises(proc.UltraRecipeRefused):
        wrapped(silent_sound)
    ordinary = clip_normalizer.build_copy_command(
        "in.mp4",
        "out.mp4",
        moment,
        clip_normalizer.LANDSCAPE,
        tool_path="ffmpeg",
        sound=clip_normalizer.SoundFacts(10.0, True),
        hardware_target=target,
    )
    altered_audio = list(ordinary)
    changed = [
        index
        for index, part in enumerate(altered_audio)
        if "dynaudnorm" in part
    ]
    assert changed
    altered_audio[changed[0]] = altered_audio[changed[0]].replace(
        "dynaudnorm=f=10:g=3:m=35", "dynaudnorm=f=5:g=2:m=20"
    )
    with pytest.raises(proc.UltraRecipeRefused):
        wrapped(altered_audio)
    altered_mux = list(ordinary)
    position = altered_mux.index("-movflags")
    altered_mux[position + 1] = "use_metadata_tags+empty_moov"
    with pytest.raises(proc.UltraRecipeRefused):
        wrapped(altered_mux)


# ---------------------------------------------------------------------------
# Finding 3: unconfirmed child cleanup keeps the run token held
# ---------------------------------------------------------------------------

def _dummy_result():
    class Result:
        exit_code = 0
        messages = ()
        reason = ""
        summary = None
        ending_line = ""

    return Result()


def test_unconfirmed_child_shutdown_keeps_processing_token_held():
    from test_single_device_run import make_day as make_day_for_test, make_target
    from test_ultra_process import FakeEnvironment, make_snapshot
    from core import ultra_parallel as up

    target = make_target("hevc_nvenc")
    snapshot = make_snapshot([target], total_slots=1)

    class Engine:
        def run(self):
            return _dummy_result()

    for shutdown in (
        lambda: (False, "owned child still alive"),
        lambda: (_ for _ in ()).throw(RuntimeError("shutdown failed")),
    ):
        env = FakeEnvironment(
            snapshot,
            engine_factory=lambda _folder, _sync, _boundary, _env, _shutdown=shutdown: proc.EngineBundle(
                engine=Engine(), shutdown=_shutdown
            ),
        )
        request = up.UltraRequest(action="process", day_folder=r"C:\Recordings\Clips-20260105")
        code = proc.run_process(request, emit=lambda _line: None, environment=env)
        assert code == proc.EXIT_HOLD
        assert env.token.acquired is True
        assert env.token.released is False


# ---------------------------------------------------------------------------
# Finding 4: unmappable join partitions hold instead of falling back
# ---------------------------------------------------------------------------

def test_engine_merge_proof_refuses_unmappable_join_partition():
    batch = type(
        "Batch",
        (),
        {"copies": ["C:/day/copy-01.mp4"], "measurements": [object()]},
    )()
    with pytest.raises(promotion_record.PromotionRecordError):
        cleanup_engine.DayCleanup._merge_proof_facts(
            object(),
            None,
            batch,
            [["C:/day/some-other-copy.mp4"]],
            None,
            None,
            exact_required=False,
            exact_route="",
            silenced=(),
        )
    with pytest.raises(promotion_record.PromotionRecordError):
        cleanup_engine.DayCleanup._merge_proof_facts(
            object(),
            None,
            batch,
            [],
            None,
            None,
            exact_required=False,
            exact_route="",
            silenced=(),
        )


def test_ultra_envelope_refuses_unmappable_join_partition():
    staged = type(
        "Staged",
        (),
        {
            "proof": type(
                "Proof",
                (),
                {
                    "route": "joined",
                    "multi": type(
                        "Multi",
                        (),
                        {
                            "healed": type(
                                "Healed", (), {"units": (), "clips": ()}
                            )(),
                            "measurements": (),
                            "partition": ultra_staging.JoinPartition(
                                leaf_groups=(("C:/day/unknown-copy.mp4",),),
                                group_files=(),
                                final_inputs=("C:/day/unknown-copy.mp4",),
                                nested=False,
                                groups_joined=1,
                            )
                        },
                    )(),
                },
            )(),
            "unit_results": (
                type("Unit", (), {"artifact_path": "C:/day/copy-01.mp4"})(),
            ),
        },
    )()
    engine = type("Engine", (), {"_day_folder": "C:/day"})()
    with pytest.raises(promotion_record.PromotionRecordError):
        proc._proof_envelope_for_staged(engine, staged)


# ---------------------------------------------------------------------------
# Finding 6: case aliases versus distinct case-sensitive siblings
# ---------------------------------------------------------------------------

def _enable_case_sensitive(folder):
    import subprocess

    result = subprocess.run(
        ["fsutil", "file", "setCaseSensitiveInfo", str(folder), "enable"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return result.returncode == 0


def test_case_alias_does_not_look_late_or_changed(tmp_path):
    day_folder = tmp_path / "Clips-20260105"
    person = day_folder / "Alice"
    person.mkdir(parents=True)
    clip = person / "Alice_260105_231500.mp4"
    clip.write_bytes(b"clip")
    alias_path = person / "ALICE_260105_231500.MP4"
    if os.path.normcase(str(alias_path)) != os.path.normcase(str(clip)):
        pytest.skip("filesystem is case-sensitive by default here")
    bindings = promotion_record.freeze_originals(
        str(day_folder), [str(alias_path)]
    )
    freeze = hardware_run.FrozenGroupOriginals(
        day_folder=str(day_folder),
        person="Alice",
        bindings=bindings,
        folders=(str(person),),
    )
    assert hardware_run._frozen_problem(freeze, str(clip)) == ""
    assert (
        promotion_record.match_frozen_binding(
            bindings, str(day_folder), "Alice/ALICE_260105_231500.MP4", str(alias_path)
        )
        is bindings[0]
    )


def test_case_sensitive_sibling_stays_distinct_and_is_late(tmp_path):
    day_folder = tmp_path / "Clips-20260105"
    day_folder.mkdir()
    if not _enable_case_sensitive(day_folder):
        pytest.skip("Windows case-sensitive folders are not available here")
    upper = day_folder / "Alice"
    lower = day_folder / "alice"
    upper.mkdir()
    lower.mkdir()
    clip = upper / "Alice_260105_231500.mp4"
    other = lower / "Alice_260105_231500.mp4"
    clip.write_bytes(b"upper")
    other.write_bytes(b"lower")
    bindings = promotion_record.freeze_originals(str(day_folder), [str(clip)])
    freeze = hardware_run.FrozenGroupOriginals(
        day_folder=str(day_folder),
        person="Alice",
        bindings=bindings,
        folders=(str(upper), str(lower)),
    )
    problem = hardware_run._frozen_problem(freeze, str(clip))
    assert problem and "late Original" in problem and "alice" in problem
    assert (
        promotion_record.match_frozen_binding(
            bindings, str(day_folder), "alice/Alice_260105_231500.mp4", str(other)
        )
        is None
    )


# ---------------------------------------------------------------------------
# Human-readable capacity policy and project-folder location
# ---------------------------------------------------------------------------

def test_default_capacity_root_is_in_project_folder(monkeypatch):
    monkeypatch.delenv("CLEANUP_CAPACITY_ROOT", raising=False)
    root = Path(cp.default_capacity_root())
    assert root.name == "cleanup-capacity"
    assert root.parent.name == "tg-ui-automation"


def test_human_policy_derives_total_and_adapter_and_accepts_any_output_ratio(
    monkeypatch,
):
    import json

    monkeypatch.setenv("LONGEST_SIDE", "1000")
    monkeypatch.setenv("SHORTEST_SIDE", "700")
    clip_normalizer.refresh_resolution()
    assert cp.box_dimensions_text("wide") == "1000x700"
    assert cp.box_dimensions_text("portrait") == "700x1000"
    assert cp.box_dimensions_text("square") == "1000x1000"
    adapter = "pci-" + "a" * 64
    other = "pci-" + "b" * 64
    key = f"{adapter}/hevc_nvenc/wide"
    evidence = {
        "measurement_id": "12345678-1234-4123-8123-123456789abc",
        "environment": {
            "adapters": {
                adapter: {"display_name": "NVIDIA Friendly Name"},
                other: {"display_name": "AMD Friendly Name"},
            }
        },
        "targets": {key: {}},
    }
    policy = {
        "schema_version": 2,
        "measurement_id": evidence["measurement_id"],
        "evidence_digest": "b" * 64,
        "requested": {
            "limits": [
                {
                    "adapter": "NVIDIA Friendly Name",
                    "adapter_id": adapter,
                    "encoder": "hevc_nvenc",
                    "picture": "1000x700",
                    "slots": 2,
                }
            ]
        },
    }
    internal = cp.validate_policy(policy, evidence, "b" * 64)
    assert internal["requested"]["total_slots"] == 2
    assert internal["requested"]["adapter_slots"] == {adapter: 2}
    assert internal["requested"]["target_slots"] == {key: 2}
    rendered = cp.policy_file_bytes(internal, evidence, "b" * 64)
    text = rendered.decode("utf-8")
    assert "\n  " in text and text.endswith("\n")
    parsed = json.loads(text)
    assert parsed["schema_version"] == 2
    assert "total_slots" not in text
    assert "adapter_slots" not in text
    assert "target_slots" not in text
    assert parsed["requested"]["limits"] == [
        {
            "adapter": "NVIDIA Friendly Name",
            "adapter_id": adapter,
            "encoder": "hevc_nvenc",
            "picture": "1000x700",
            "slots": 2,
        }
    ]


def test_policy_rejects_unknown_output_ratio_and_duplicate_rows():
    import json

    adapter = "pci-" + "a" * 64
    evidence = {
        "measurement_id": "12345678-1234-4123-8123-123456789abc",
        "environment": {"adapters": {adapter: {}}},
        "targets": {f"{adapter}/hevc_nvenc/wide": {}},
    }
    base = {
        "schema_version": 2,
        "measurement_id": evidence["measurement_id"],
        "evidence_digest": "b" * 64,
        "requested": {
            "limits": [
                {
                    "adapter": "NVIDIA",
                    "adapter_id": adapter,
                    "encoder": "hevc_nvenc",
                    "picture": cp.box_dimensions_text("wide"),
                    "slots": 1,
                }
            ]
        },
    }
    bad = json.loads(json.dumps(base))
    bad["requested"]["limits"][0]["picture"] = "1234x567"
    with pytest.raises(cp.CapacityFormatError):
        cp.validate_policy(bad, evidence, "b" * 64)
    dup = json.loads(json.dumps(base))
    dup["requested"]["limits"].append(dict(dup["requested"]["limits"][0]))
    with pytest.raises(cp.CapacityFormatError):
        cp.validate_policy(dup, evidence, "b" * 64)


def test_capacity_policy_accepts_up_to_128_slots():
    adapter = "pci-" + "a" * 64
    evidence = {
        "measurement_id": "12345678-1234-4123-8123-123456789abc",
        "environment": {"adapters": {adapter: {}}},
        "targets": {f"{adapter}/hevc_nvenc/wide": {}},
    }

    def policy(slots):
        return {
            "schema_version": 2,
            "measurement_id": evidence["measurement_id"],
            "evidence_digest": "b" * 64,
            "requested": {
                "limits": [
                    {
                        "adapter": "NVIDIA",
                        "adapter_id": adapter,
                        "encoder": "hevc_nvenc",
                        "picture": cp.box_dimensions_text("wide"),
                        "slots": slots,
                    }
                ]
            },
        }

    for count in (17, 18, 128):
        internal = cp.validate_policy(policy(count), evidence, "b" * 64)
        assert internal["requested"]["total_slots"] == count
    with pytest.raises(cp.CapacityFormatError):
        cp.validate_policy(policy(129), evidence, "b" * 64)


def test_trial_count_accepts_18_and_128_and_refuses_129():
    from core import ultra_parallel as up

    key = "pci-" + "a" * 64 + "/hevc_nvenc/wide"
    request = up.parse_ultra_command(
        ["--ultra-parallel", "--measure-capacity", "--trial", f"{key}=18"]
    )
    assert request.trials == ((key, 18),)
    request = up.parse_ultra_command(
        ["--ultra-parallel", "--measure-capacity", "--trial", f"{key}=128"]
    )
    assert request.trials == ((key, 128),)
    with pytest.raises(up.UltraCommandError):
        up.parse_ultra_command(
            ["--ultra-parallel", "--measure-capacity", "--trial", f"{key}=129"]
        )


def test_ultra_actions_use_env_picture_size_not_hardcoded_default(monkeypatch):
    import daily_cleanup
    from core import ultra_parallel as up

    monkeypatch.setenv("LONGEST_SIDE", "1000")
    monkeypatch.setenv("SHORTEST_SIDE", "700")
    seen = []

    def fake_run_action(request, *, discover=None):
        seen.append(
            (
                clip_normalizer.LANDSCAPE.width,
                clip_normalizer.LANDSCAPE.height,
                clip_normalizer.PORTRAIT.width,
                clip_normalizer.PORTRAIT.height,
                clip_normalizer.SQUARE.width,
                clip_normalizer.SQUARE.height,
            )
        )
        return 0

    monkeypatch.setattr(up, "run_action", fake_run_action)
    assert daily_cleanup.main(["--ultra-parallel"]) == 0
    assert seen == [(1000, 700, 700, 1000, 1000, 1000)]
