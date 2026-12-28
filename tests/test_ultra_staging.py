"""Ticket 19-03: independent Clip/Unit staging and immutable staged proof."""

import datetime
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

from core import cleanup_engine, clip_normalizer, promotion_record
from core import ultra_staging as staging
from core.cleanup_engine import (
    DAY_NOTE_NAME,
    NOTE_LOST,
    NOTE_PICTURELESS,
    NOTE_STUB,
    TEMP_PREFIX,
    DayCleanup,
    DayNote,
)
from test_cleanup_engine import FakeBin, FakeClock, FakeRecordingTool, write_clip
from test_single_device_run import make_target, ready_index_check


DAY_FOLDER_NAME = "Clips-20260105"
MOMENT = datetime.datetime(2026, 1, 5, 21, 0, 0)


class ConcatAwareTool(FakeRecordingTool):
    """FakeRecordingTool that reads the generated ffconcat quoting correctly."""

    def _listed(self, list_path):
        sources = []
        try:
            text = Path(list_path).read_text(encoding="utf-8")
        except OSError:
            return None
        for line in text.splitlines():
            if line.strip().startswith("file "):
                parsed = staging.parse_ffconcat_file_line(line)
                if parsed is not None:
                    sources.append(parsed.replace("/", os.sep))
        return sources


def make_day(tmp_path, name=DAY_FOLDER_NAME, people=("Alif",)):
    folder = tmp_path / name
    folder.mkdir(parents=True)
    people_dirs = {}
    for person in people:
        person_dir = folder / person
        person_dir.mkdir()
        people_dirs[person] = person_dir
    return folder, people_dirs


def make_coordinator(
    day_folder,
    tool,
    target,
    *,
    runner=None,
    shared_note=False,
):
    clock = FakeClock()
    engine = DayCleanup(
        str(day_folder),
        tool_path="ffmpeg",
        runner=runner or tool,
        rebuild_runner=runner or tool,
        shape_reader=tool.shape,
        index_check=ready_index_check,
        recycle=FakeBin(),
        recycle_probe=lambda: None,
        free_space_bytes=lambda _folder: 10 ** 13,
        clock=clock.monotonic,
        sleep=clock.sleep,
        growth_check_seconds=0.0,
        wait_poll_seconds=0.0,
        disk_warn_bytes=1024 ** 2,
        disk_stop_bytes=1024,
        hardware_only=True,
        hardware_target=target,
        scratch_token="abcd1234",
    )
    if shared_note:
        engine._note = DayNote(os.path.join(str(day_folder), DAY_NOTE_NAME))
        engine._note_start_count = 0
    return engine


def clip_name(person, minute=0, second=0):
    moment = MOMENT + datetime.timedelta(minutes=minute, seconds=second)
    return f"{person}_260105_{moment.strftime('%H%M%S')}.mp4"


def add_clip(person_dir, person, tool, minute=0, second=0, **kwargs):
    name = clip_name(person, minute, second)
    path = write_clip(person_dir, name, tool, **kwargs)
    return path


def assert_all_scratch_owned(root, keep=None):
    root = Path(root)
    assert root.is_dir()
    for path in root.rglob("*"):
        if path.is_file():
            assert path.name.startswith(TEMP_PREFIX), str(path)


def copy_commands(tool):
    return [command for command in tool.commands if "-filter_complex" in command]


def join_commands(tool):
    return [
        command
        for command in tool.commands
        if "-f" in command and command[command.index("-f") + 1] == "concat"
    ]


def test_single_unit_copied_route_stages_privately_without_shared_note(tmp_path):
    tool = ConcatAwareTool()
    target = make_target("hevc_nvenc")
    folder, dirs = make_day(tmp_path)
    source = add_clip(dirs["Alif"], "Alif", tool, frames=300, seconds=10.0)
    engine = make_coordinator(folder, tool, target, shared_note=True)
    original_bytes = source.read_bytes()
    before_note_exists = (folder / DAY_NOTE_NAME).exists()

    outcome = staging.stage_group_attempt(
        engine, "Alif", [str(source)], [str(dirs["Alif"])], target=target
    )

    assert outcome.result.handled is True
    assert outcome.staged is not None
    staged = outcome.staged
    assert staged.proof.route == "single"
    assert staged.proof.single is not None
    assert staged.proof.single.copied_picture is True
    assert staged.proof.join_partition is None
    assert os.path.isfile(staged.staged_path)
    assert staged.staged_path.startswith(outcome.scratch_root)
    assert staged.final_path == str(folder / "Alif_20260105_210000.mp4")
    assert not os.path.exists(staged.final_path)
    assert source.read_bytes() == original_bytes
    assert (folder / DAY_NOTE_NAME).exists() == before_note_exists
    if before_note_exists:
        assert not (folder / DAY_NOTE_NAME).read_text(encoding="utf-8")
    assert_all_scratch_owned(outcome.scratch_root)
    closing = [
        command
        for command in tool.commands
        if "-c:v" in command
        and command[command.index("-c:v") + 1] == "copy"
        and not join_commands(tool)
    ]
    assert any(command[-1] == staged.staged_path for command in closing)


def test_single_unit_rebuild_route_uses_the_one_bound_target(tmp_path):
    tool = ConcatAwareTool()
    target = make_target("hevc_nvenc")
    folder, dirs = make_day(tmp_path)
    source = add_clip(dirs["Alif"], "Alif", tool, frames=300, seconds=10.0)
    tool.shapes[str(source)] = clip_normalizer.PictureShape(640, 480)
    engine = make_coordinator(folder, tool, target, shared_note=True)

    outcome = staging.stage_group_attempt(
        engine, "Alif", [str(source)], [str(dirs["Alif"])], target=target
    )

    assert outcome.staged is not None
    assert outcome.staged.proof.single.copied_picture is False
    encodes = [
        command
        for command in tool.commands
        if "-c:v" in command
        and command[command.index("-c:v") + 1] == "hevc_nvenc"
    ]
    assert encodes
    assert any(command[-1] == outcome.staged.staged_path for command in encodes)
    assert outcome.target is target
    assert not (folder / "Alif_20260105_210000.mp4").exists()
    assert not (folder / DAY_NOTE_NAME).exists()


def test_multi_unit_joins_in_sealed_order_despite_reversed_completion(tmp_path):
    tool = ConcatAwareTool()
    target = make_target("hevc_nvenc")
    folder, dirs = make_day(tmp_path)
    clips = [
        add_clip(dirs["Alif"], "Alif", tool, minute=index * 2, frames=90, seconds=3.0)
        for index in range(3)
    ]
    engine = make_coordinator(folder, tool, target, shared_note=True)
    planned = staging.plan_stage_attempt(
        engine, "Alif", [str(path) for path in clips], [str(dirs["Alif"])],
        target=target,
    )
    surveys = [staging.survey_clip(ctx) for ctx in planned.contexts]
    choice = staging.choose_day_box(surveys)
    clip_results = [
        staging.heal_clip(ctx, survey, surveys, choice)
        for ctx, survey in zip(planned.contexts, surveys)
    ]
    sealed = staging.seal_units(clip_results)
    assert [unit.clip_ordinal for unit in sealed] == [0, 1, 2]
    final_path = staging.final_path_for_units(folder, "Alif", sealed)

    # Finish Unit copies in the reverse of their sealed order.
    completed = []
    for unit in reversed(sealed):
        result = staging.copy_unit(planned, unit, choice, final_path=final_path)
        assert result.ok, result.failure
        completed.append(result)
    assert [result.sealed.sealed_index for result in completed] == [2, 1, 0]

    outcome = staging.assemble_staged_group(
        planned, clip_results, choice, completed
    )

    assert outcome.result.handled is True
    assert outcome.staged is not None
    staged = outcome.staged
    assert [result.sealed.clip_ordinal for result in outcome.unit_results] == [0, 1, 2]
    assert staged.proof.route == "joined"
    partition = staged.proof.join_partition
    assert partition is not None
    assert not partition.nested
    assert len(partition.leaf_groups) == 1
    assert len(partition.leaf_groups[0]) == 3
    # The partition and joined contents follow sealed order, not completion order.
    expected_copies = [
        result.artifact_path
        for result in sorted(completed, key=lambda item: item.sealed.sealed_index)
    ]
    assert list(partition.leaf_groups[0]) == expected_copies
    assert [unit.sealed.clip_ordinal for unit in staged.unit_results] == [0, 1, 2]
    # Every copy is one single-input run on the one approved target; joins
    # never re-encode.
    copies = copy_commands(tool)
    assert len(copies) == 3
    assert all(command.count("-i") == 1 for command in copies)
    for command in copies:
        assert command[command.index("-c:v") + 1] == target.encoder.name
    joins = join_commands(tool)
    assert len(joins) == 1
    assert joins[0][joins[0].index("-c") + 1] == "copy"
    assert_all_scratch_owned(outcome.scratch_root)
    # Only the proved staged artifact survives after sealing.
    files = [
        path
        for path in Path(outcome.scratch_root).rglob("*")
        if path.is_file() and not path.name.startswith(staging.OWNER_MARKER_PREFIX)
    ]
    assert files == [Path(staged.staged_path)]


def test_day_box_is_chosen_from_the_complete_survey_for_every_clip(tmp_path):
    tool = ConcatAwareTool()
    target = make_target("hevc_nvenc", box=clip_normalizer.SQUARE)
    folder, dirs = make_day(tmp_path)
    first = add_clip(dirs["Alif"], "Alif", tool, minute=0, frames=90, seconds=3.0)
    second = add_clip(dirs["Alif"], "Alif", tool, minute=2, frames=90, seconds=3.0)
    tool.shapes[str(first)] = clip_normalizer.PictureShape(1280, 720)
    tool.shapes[str(second)] = clip_normalizer.PictureShape(720, 1280)
    engine = make_coordinator(folder, tool, target, shared_note=True)

    outcome = staging.stage_group_attempt(
        engine, "Alif", [str(first), str(second)], [str(dirs["Alif"])],
        target=target,
    )

    assert outcome.staged is not None
    assert outcome.staged.proof.day_box.width == outcome.staged.proof.day_box.height
    assert outcome.staged.proof.day_box.matches(clip_normalizer.SQUARE)
    # Both Fixed Copies used the one survey box, not a per-Clip shape.
    for command in copy_commands(tool):
        graph = command[command.index("-filter_complex") + 1]
        assert f"scale={clip_normalizer.SQUARE.width}:{clip_normalizer.SQUARE.height}" in graph
        assert "pad=" in graph


def test_failed_required_copy_proof_leaves_group_unfinished_without_dropping_unit(
    tmp_path,
):
    tool = ConcatAwareTool()
    target = make_target("hevc_nvenc")
    folder, dirs = make_day(tmp_path)
    good = add_clip(dirs["Alif"], "Alif", tool, minute=0, frames=90, seconds=3.0)
    bad = add_clip(dirs["Alif"], "Alif", tool, minute=2, frames=90, seconds=3.0)
    good_bytes = good.read_bytes()
    bad_bytes = bad.read_bytes()
    real = tool.__call__

    def corrupt_middle_copy(command):
        outcome = real(command)
        if "-filter_complex" in command and outcome.return_code == 0:
            source = command[command.index("-i") + 1]
            if os.path.basename(source) == bad.name:
                tool.media[command[-1]] = (1, 1 / 30)
                tool.converted[command[-1]] = 1
                tool.sound_ends[command[-1]] = 1 / 30
        return outcome

    engine = make_coordinator(
        folder, tool, target, runner=corrupt_middle_copy, shared_note=True
    )
    outcome = staging.stage_group_attempt(
        engine, "Alif", [str(good), str(bad)], [str(dirs["Alif"])],
        target=target,
    )

    assert outcome.result.handled is False
    assert outcome.staged is None
    assert not (folder / "Alif_20260105_210000.mp4").exists()
    assert good.read_bytes() == good_bytes
    assert bad.read_bytes() == bad_bytes
    assert not (folder / DAY_NOTE_NAME).exists()
    # The failed Unit remains in the immutable results rather than disappearing.
    assert len(outcome.unit_results) >= 1
    failed = [item for item in outcome.unit_results if item.failure is not None]
    assert failed and failed[0].sealed.clip_ordinal == 1
    assert "failed its check" in outcome.result.reason
    assert not Path(outcome.scratch_root).exists()


def test_nested_join_partition_and_paths_with_spaces_and_apostrophes(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(cleanup_engine, "MERGE_GROUP_MAX_CLIPS", 2)
    tool = ConcatAwareTool()
    target = make_target("hevc_nvenc")
    folder, dirs = make_day(tmp_path, name="O'Brien Clips Day")
    clips = [
        add_clip(dirs["Alif"], "Alif", tool, minute=index * 2, frames=90, seconds=3.0)
        for index in range(3)
    ]
    assert "'" in str(folder)
    engine = make_coordinator(folder, tool, target, shared_note=True)

    outcome = staging.stage_group_attempt(
        engine, "Alif", [str(path) for path in clips], [str(dirs["Alif"])],
        target=target,
    )

    assert outcome.staged is not None, outcome.result.reason
    partition = outcome.staged.proof.join_partition
    assert partition is not None
    assert partition.nested is True
    assert len(partition.leaf_groups) == 2
    assert [len(group) for group in partition.leaf_groups] == [2, 1]
    assert len(partition.group_files) == 2
    assert partition.final_inputs == partition.group_files
    joins = join_commands(tool)
    assert len(joins) == 3
    for command in joins:
        assert command[command.index("-c") + 1] == "copy"
    # The generated ffconcat lines round-trip the apostrophe paths.
    list_paths = [p for p in Path(outcome.scratch_root).glob("*.txt")]
    assert not list_paths  # disposable join lists were pruned after sealing
    final_path = staging.final_path_for_units(
        folder, "Alif", staging.seal_units(outcome.clip_results)
    )
    assert "'" in final_path
    os.replace(outcome.staged.staged_path, final_path)
    verifier = make_coordinator(folder, tool, target)
    assert outcome.staged.prove_final_name(final_path, verifier) is None


def test_fresh_final_proof_uses_immutable_facts_after_worker_is_gone(tmp_path):
    tool = ConcatAwareTool()
    target = make_target("hevc_nvenc")
    folder, dirs = make_day(tmp_path)
    clips = [
        add_clip(dirs["Alif"], "Alif", tool, minute=index * 2, frames=90, seconds=3.0)
        for index in range(2)
    ]
    engine = make_coordinator(folder, tool, target, shared_note=True)
    planned = staging.plan_stage_attempt(
        engine, "Alif", [str(path) for path in clips], [str(dirs["Alif"])],
        target=target,
    )
    outcome = staging.run_stage_attempt(planned)
    assert outcome.staged is not None
    staged = outcome.staged
    with pytest.raises(Exception):
        staged.proof.route = "changed"  # frozen immutable facts
    os.replace(staged.staged_path, staged.final_path)
    verifier = make_coordinator(folder, tool, target)
    assert staging.prove_final_name(staged.proof, staged.final_path, verifier) is None
    # The existing guarded-publisher StagedDay adapter also proves by fresh decode.
    adapted = staged.as_staged_day(verifier)
    assert adapted.prove_final(staged.final_path) is None
    # An early sound end on the final file is refused by the same fresh proof.
    tool.sounds[staged.final_path] = (0, 1_000_000)
    tool.sound_ends[staged.final_path] = 1.0
    sound_problem = staging.prove_final_name(
        staged.proof, staged.final_path, verifier
    )
    assert sound_problem and "sound" in sound_problem.lower()
    # Count tampering is also refused.
    tool.media[staged.final_path] = (1, 1 / 30)
    tool.converted[staged.final_path] = 1
    tool.sound_ends[staged.final_path] = 1 / 30
    problem = staging.prove_final_name(staged.proof, staged.final_path, verifier)
    assert problem and "1 pictures" in problem


def test_settled_no_file_rules_keep_originals_and_proof_facts(tmp_path):
    tool = ConcatAwareTool()
    target = make_target("hevc_nvenc")
    folder, dirs = make_day(tmp_path)
    stub = dirs["Alif"] / "Alif_260105_210000.mp4"
    stub.write_bytes(b"")
    engine = make_coordinator(folder, tool, target, shared_note=True)

    outcome = staging.stage_group_attempt(
        engine, "Alif", [str(stub)], [str(dirs["Alif"])], target=target
    )

    assert outcome.result.handled is True
    assert outcome.result.settled is True
    assert outcome.staged is None
    assert not (folder / "Alif_20260105_210000.mp4").exists()
    assert not (folder / DAY_NOTE_NAME).exists()
    assert stub.exists()
    assert any(record.kind == NOTE_STUB for record in outcome.records)
    assert outcome.settled_proofs and outcome.settled_proofs[0].kind == "zero"
    assert outcome.settled_originals == (str(stub),)
    assert not Path(outcome.scratch_root).exists()
    assert copy_commands(tool) == []
    assert join_commands(tool) == []


def test_audio_only_payload_is_omitted_without_inventing_a_picture_or_unit(tmp_path):
    tool = ConcatAwareTool()
    target = make_target("hevc_nvenc")
    folder, dirs = make_day(tmp_path)
    voice = add_clip(dirs["Alif"], "Alif", tool, frames=0, seconds=20.0)
    tool.pictureless.add(str(voice))
    tool.peaks[str(voice)] = -20.0
    engine = make_coordinator(folder, tool, target, shared_note=True)

    outcome = staging.stage_group_attempt(
        engine, "Alif", [str(voice)], [str(dirs["Alif"])], target=target
    )

    assert outcome.result.settled is True
    assert outcome.staged is None
    assert any(record.kind == NOTE_PICTURELESS for record in outcome.records)
    assert not any(
        "color=c=black" in " ".join(command) for command in tool.commands
    )
    assert outcome.unit_results == ()
    assert voice.exists()
    assert not (folder / DAY_NOTE_NAME).exists()


def test_unknown_payload_blocks_group_and_keeps_original_visible(tmp_path):
    tool = ConcatAwareTool()
    target = make_target("hevc_nvenc")
    folder, dirs = make_day(tmp_path)
    unknown = dirs["Alif"] / "Alif_260105_210000.mp4"
    # A 36-byte metadata-sized file whose body is not a provable stub.
    unknown.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"X" * 20)
    engine = make_coordinator(folder, tool, target, shared_note=True)

    outcome = staging.stage_group_attempt(
        engine, "Alif", [str(unknown)], [str(dirs["Alif"])], target=target
    )

    assert not outcome.staged
    assert unknown.exists()
    assert unknown.read_bytes() == b"\x00\x00\x00\x18ftypmp42" + b"X" * 20
    assert not any(record.kind == NOTE_STUB for record in outcome.records)
    # The unknown payload is not classified as a recyclable stub or omitted unit:
    # it gets the ordinary LOST verdict and stays where it lies.
    assert any(record.kind == NOTE_LOST for record in outcome.records)
    assert outcome.settled_originals == ()
    assert not (folder / DAY_NOTE_NAME).exists()


def test_scratch_is_disjoint_private_same_volume_and_discovery_ignores_only_it(
    tmp_path,
):
    tool = ConcatAwareTool()
    target = make_target("hevc_nvenc")
    folder, dirs = make_day(tmp_path)
    source = add_clip(dirs["Alif"], "Alif", tool, frames=300, seconds=10.0)
    unrelated = dirs["Alif"] / "notes.txt"
    unrelated.write_bytes(b"keep me visible")
    screen = folder / "20260105_210000.mp4"
    screen.write_bytes(b"screen clip")
    engine = make_coordinator(folder, tool, target, shared_note=True)

    first = staging.plan_stage_attempt(
        engine, "Alif", [str(source)], [str(dirs["Alif"])], attempt=1, target=target
    )
    second = staging.plan_stage_attempt(
        engine, "Alif", [str(source)], [str(dirs["Alif"])], attempt=2, target=target
    )
    assert first.scratch.root != second.scratch.root
    assert os.path.dirname(first.scratch.root) == str(folder)
    assert os.path.dirname(second.scratch.root) == str(folder)
    assert os.stat(first.scratch.root).st_dev == os.stat(folder).st_dev
    assert os.stat(second.scratch.root).st_dev == os.stat(folder).st_dev
    assert staging.is_owned_scratch_root(folder, first.scratch.root)
    assert not staging.is_owned_scratch_root(folder, second.scratch.root + "-fake")

    outcome1 = staging.run_stage_attempt(first)
    outcome2 = staging.run_stage_attempt(second)
    assert outcome1.staged is not None
    assert outcome2.staged is not None
    staged1 = outcome1.staged.staged_path
    staged2 = outcome2.staged.staged_path
    assert staged1 != staged2

    # Discovery ignores only the owned staging root: unrelated files and late
    # Originals in the source folder remain visible.
    layout = cleanup_engine.DayCleanup(
        str(folder),
        tool_path="ffmpeg",
        runner=tool,
        shape_reader=tool.shape,
        index_check=ready_index_check,
        hardware_only=True,
        hardware_target=target,
    )._discover()
    assert layout.people == ("Alif",)
    assert [os.path.basename(path) for path in layout.screen_clips] == [screen.name]
    assert any("notes.txt" in path for path in layout.strays)
    assert staging.staged_membership_problem(
        first.freeze, staged1, scratch=first.scratch
    ) is None
    late = dirs["Alif"] / "Alif_260105_230000.mp4"
    late.write_bytes(b"late original")
    problem = staging.staged_membership_problem(
        first.freeze, staged1, scratch=first.scratch
    )
    assert problem and "late Original" in problem
    late.unlink()
    late_unrelated = dirs["Alif"] / "another file.txt"
    late_unrelated.write_bytes(b"unrelated but visible")
    problem = staging.staged_membership_problem(
        first.freeze, staged1, scratch=first.scratch
    )
    assert problem and "late Original" in problem
    late_unrelated.unlink()

    # The promotion-record member scan skips every owned temp-named scratch
    # artifact and the staged file itself, so the result is publishable.
    record = promotion_record.bind_promotion_record(
        day_folder=str(folder),
        person="Alif",
        staged_path=staged1,
        final_path=outcome1.staged.final_path,
        originals=first.freeze.bindings,
        record_kind="FIXED",
        record_detail="single-clip, 10.0 seconds",
    )
    state = promotion_record.check_originals(record, str(folder))
    assert state.missing == ()
    assert state.mismatched == ()
    assert state.late == ()

    # One attempt cannot remove another attempt's artifacts.
    with pytest.raises(staging.ScratchOwnershipError):
        first.scratch.remove(staged2)
    assert os.path.isfile(staged2)
    outcome1.cleanup_scratch()
    assert not Path(outcome1.scratch_root).exists()
    assert os.path.isfile(staged2)
    verifier = make_coordinator(folder, tool, target)
    assert staging.prove_final_name(
        outcome2.staged.proof, staged2, verifier
    ) is None


def test_damaged_clip_keeps_the_existing_healing_ladder_order_and_local_pieces(
    tmp_path,
):
    tool = ConcatAwareTool()
    target = make_target("hevc_nvenc")
    folder, dirs = make_day(tmp_path)
    damaged = add_clip(dirs["Alif"], "Alif", tool, frames=300, seconds=10.0)
    tool.damaged_clips.add(str(damaged))
    tool.prefixes[str(damaged)] = 10.0
    tool.declared[str(damaged)] = 10.0
    tool.cut_plan[str(damaged)] = [(150, 5.0), (150, 5.0)]
    engine = make_coordinator(folder, tool, target, shared_note=True)
    planned = staging.plan_stage_attempt(
        engine, "Alif", [str(damaged)], [str(dirs["Alif"])], target=target
    )

    outcome = staging.run_stage_attempt(planned)

    # Two admitted pieces form a multi-Unit day, with the original untouched.
    assert outcome.staged is not None, outcome.result.reason
    assert len(outcome.unit_results) == 2
    assert all(unit.sealed.clip_ordinal == 0 for unit in outcome.unit_results)
    assert [unit.sealed.unit_ordinal for unit in outcome.unit_results] == [0, 1]
    assert damaged.exists()
    # The existing ladder order stayed R0, R1, R2 on the damaged Clip.
    assert planned.contexts[0].worker.ladder_steps(str(damaged)) == (
        cleanup_engine.RUNG_HEALTH_READ,
        cleanup_engine.RUNG_TOLERANT_READ,
        cleanup_engine.RUNG_CUT,
    )
    # The ladder's repaired/piece scratch never lands in the source folder.
    assert sorted(path.name for path in dirs["Alif"].iterdir()) == [damaged.name]
    assert outcome.staged.authorized_originals == (str(damaged),)


def test_byte_limit_also_drives_the_recorded_nested_partition(tmp_path, monkeypatch):
    # Each fake copy is ten bytes; a five-byte group cap forces one copy per
    # leaf group while still using the ordinary partition code.
    monkeypatch.setattr(cleanup_engine, "MERGE_GROUP_MAX_BYTES", 5)
    tool = ConcatAwareTool()
    target = make_target("hevc_nvenc")
    folder, dirs = make_day(tmp_path)
    clips = [
        add_clip(dirs["Alif"], "Alif", tool, minute=index * 2, frames=90, seconds=3.0)
        for index in range(2)
    ]
    engine = make_coordinator(folder, tool, target, shared_note=True)

    outcome = staging.stage_group_attempt(
        engine, "Alif", [str(path) for path in clips], [str(dirs["Alif"])],
        target=target,
    )

    assert outcome.staged is not None, outcome.result.reason
    partition = outcome.staged.proof.join_partition
    assert partition is not None and partition.nested is True
    assert [len(group) for group in partition.leaf_groups] == [1, 1]
    assert len(partition.group_files) == 2
    assert len(join_commands(tool)) == 3
